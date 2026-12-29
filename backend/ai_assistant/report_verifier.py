"""Deterministic complex multi-domain report checker + isolated read-only review subagent.

Security invariants:
1. `run_deterministic_report_checks()` is 100% pure Python (0 token cost) and checks:
   - ratio_simple_average_error (weighted total_numerator / total_denominator vs naive average,
     prioritizing local metric-keyword windows so unrelated percentages cannot mask errors)
   - non_additive_sum_or_delta_mismatch (UV/stock snapshot cross-day/cross-store sums or delta mismatch)
   - unequal_window_or_missing_day_mom (undisclosed missing days / unequal period lengths in MoM/YoY)
   - freshness_domain_extrapolation (extrapolating get_data_freshness to netshop/market/finance/cs or hiding watermark gaps)
   - cost_redaction_violation (NFKC + zero-width stripped Chinese & English cost/margin/settlement/supplier/inventory-value scan)
2. `run_readonly_review_subagent()` runs in a completely isolated context:
   - Brand-new `messages` list with NO conversation history, NO personal memory, NO project background.
   - `tools=[]` and `tools_disabled=True` at protocol layer: 0 network tools, 0 browser tools, 0 write/draft tools.
   - Re-redacts `evidence_items` with live `principal.can_view_cost`.
   - Checks `live_check()` before budget reservation, binds `transport.request_cancellation(live_check)`
     around `provider.turn()`, and propagates `ai_request_cancelled` instead of swallowing user cancellation.
   - Returns `usage` and `costExactCents` (None when pricing unconfigured — never 0) and records them in audit.
   - Degrades gracefully on quota exhaustion or provider failure, applying deterministic cost-sentence
     redaction fallback whenever `can_view_cost=False` and cost leakage was detected.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import logging
import re
import time
import unicodedata
from typing import Any

from . import evidence, provider, transport
from .document_parser import strip_null_bytes
from .model_capabilities import cost_exact_cents, usage_numbers
from .policy import AiError, canonical, mutation, uid

logger = logging.getLogger(__name__)

MAX_DRAFT_SCAN_CHARS = 24_000
LONG_REPORT_THRESHOLD_CHARS = 700
MAX_ISSUES_RETURNED = 6

_DOMAIN_LABELS = {
    "sales": "销售",
    "inventory": "库存",
    "netshop": "网店",
    "market": "市场",
    "finance": "财务",
    "customer_service": "客服",
}

_RATIO_PAIRS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...], bool, tuple[str, ...]], ...] = (
    (
        "return_rate",
        "退货率",
        ("refundQuantity", "returnQuantity", "refund_quantity", "return_quantity", "退货量", "退货件数"),
        ("grossQuantity", "positiveQuantity", "gross_quantity", "netQuantity", "quantity", "salesQuantity", "正向销量", "净销量", "销量"),
        True,
        ("退货率", "退款率"),
    ),
    (
        "gross_margin_rate",
        "毛利率",
        ("grossProfitCents", "grossProfit", "gross_profit_cents", "毛利额", "大毛利额"),
        ("netSalesCents", "allocatedAmountCents", "netSales", "net_sales_cents", "净销售额", "销售额"),
        True,
        ("毛利率", "大毛利率", "小毛利率"),
    ),
    (
        "conversion_rate",
        "转化率",
        ("orderBuyers", "paidBuyers", "buyers", "orders", "convertedBuyers", "成交人数", "下单人数", "询单成交人数"),
        ("visitors", "uv", "inquiries", "consultUsers", "访客数", "询单人数", "接待人数"),
        True,
        ("转化率", "成交率", "cvr", "CVR"),
    ),
    (
        "promo_rate",
        "推广费率",
        ("spend", "spendCents", "adSpend", "ad_spend_cents", "花费", "推广花费"),
        ("netSalesCents", "netSales", "gmv", "gmvCents", "净销售额", "销售额", "成交额"),
        True,
        ("推广费率", "费率", "投产费率"),
    ),
    (
        "roi",
        "推广ROI",
        ("gmv", "gmvCents", "adGmv", "ad_gmv_cents", "推广成交", "推广成交额"),
        ("spend", "spendCents", "adSpend", "ad_spend_cents", "花费", "推广花费"),
        False,
        ("ROI", "roi", "投产比"),
    ),
    (
        "generic_ratio",
        "汇总比率",
        ("numerator", "numeratorValue", "分子"),
        ("denominator", "denominatorValue", "分母"),
        True,
        ("汇总比率", "比率", "占比"),
    ),
)

_PCT_RE = re.compile(r"(-?\d{1,4}(?:\.\d{1,2})?)\s*[%％]")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,50}")

_NON_ADDITIVE_METRIC_RE = re.compile(r"(?:访客数|UV|uv|去重客户数?|去重品牌数?|库存快照|期末库存|在库库存|可用库存)")
_ADDITIVE_SUM_VERB_RE = re.compile(r"(?:直接相加|累计相加|跨日相加|跨店相加|各日相加|多日合计|每日相加|简单相加|之和|总和为|合计为)")
_NEGATION_RE = re.compile(r"(?:不可|不能|严禁|禁止|不得|切忌|不要|未|不应|不宜|无法)")

_MOM_CLAIM_RE = re.compile(r"(?:环比|同比).{0,24}(?:增长|上升|提升|下降|下滑|减少|[+-]?\d+(?:\.\d+)?[%％])")
_GAP_DISCLOSURE_RE = re.compile(
    r"(?:缺天|缺失|未导入|天数不等|不等长|周期不等|天数不一致|不可直接环比|不完整|口径受限|数据缺口|日均|尚未导入|缺数)"
)
_ISO_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")
_WATERMARK_DISCLOSURE_RE = re.compile(
    r"(?:水位差|截至日不同|截止日不同|截至日期不一致|截止日期不一致|截至日不一致|滞后|更新进度不同|统计截至日不同)"
)
_ATTRIBUTION_SIGNAL_RE = re.compile(
    r"(?:归因|综合诊断|根因|主要原因|核心原因|拉动|拖累|联动|跨板块|结构性|一方面.{0,80}另一方面)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；;])")


def _normalize_scan_text(value: str) -> tuple[str, str]:
    cleaned = strip_null_bytes(str(value or ""))[:MAX_DRAFT_SCAN_CHARS]
    chars = []
    for ch in cleaned:
        code = ord(ch)
        if code == 127 or (code < 32 and ch not in ("\t", "\n", "\r")):
            continue
        if unicodedata.category(ch) == "Cf":
            continue
        chars.append(ch)
    norm = unicodedata.normalize("NFKC", "".join(chars))
    compact = re.sub(r"\s+", "", norm)
    return norm, compact


def _to_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _classify_domain(tool_name: str, source_domain: str = "", dataset: str = "") -> str | None:
    combined = f"{tool_name} {source_domain} {dataset}".lower()
    if tool_name == "get_data_freshness":
        return None
    if any(k in combined for k in ("sales", "sale", "销售")):
        return "sales"
    if any(k in combined for k in ("inventory", "stock", "warehouse", "replenish", "库存", "备货", "库龄")):
        return "inventory"
    if any(k in combined for k in ("netshop", "promotion", "promo", "spu_daily", "sku_daily", "网店", "推广")):
        return "netshop"
    if any(k in combined for k in ("market", "industry", "brand_rank", "市场", "行业", "榜单")):
        return "market"
    if any(k in combined for k in ("finance", "expense", "pnl", "财务", "费用", "盈亏")):
        return "finance"
    if any(k in combined for k in ("customer_service", "inquiry", "cs_", "客服", "询单")):
        return "customer_service"
    return None


def _extract_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "rows", "groups", "records", "stores", "shops"):
        val = data.get(key)
        if isinstance(val, list) and val:
            return [r for r in val if isinstance(r, dict)]
    return []


def _iter_data_containers(tool_traces: list[dict[str, Any]], evidence_items: list[dict[str, Any]]):
    for trace in tool_traces or []:
        if not isinstance(trace, dict) or trace.get("status") not in (None, "succeeded"):
            continue
        tool_name = str(trace.get("toolName") or trace.get("name") or "")
        arguments = trace.get("arguments") if isinstance(trace.get("arguments"), dict) else {}
        raw_res = trace.get("result")
        if raw_res is None:
            raw_res = trace.get("data")
        res = raw_res if isinstance(raw_res, dict) else {}
        data = res.get("data") if isinstance(res.get("data"), dict) else res
        source_domain = str((res.get("source") or {}).get("domain") or trace.get("sourceDomain") or "")
        dataset = str(arguments.get("dataset") or data.get("dataset") or "")
        yield {
            "toolName": tool_name,
            "sourceDomain": source_domain,
            "dataset": dataset,
            "arguments": arguments,
            "result": res,
            "data": data,
            "rows": _extract_rows(data),
        }
    for item in evidence_items or []:
        if not isinstance(item, dict):
            continue
        tool_name = str(item.get("toolName") or "")
        source_domain = str(item.get("sourceDomain") or "")
        filters = item.get("filtersApplied") if isinstance(item.get("filtersApplied"), dict) else {}
        dataset = str(filters.get("dataset") or "")
        rows = item.get("sampleRows") if isinstance(item.get("sampleRows"), list) else []
        yield {
            "toolName": tool_name,
            "sourceDomain": source_domain,
            "dataset": dataset,
            "arguments": filters,
            "result": item,
            "data": item,
            "rows": [r for r in rows if isinstance(r, dict)],
        }


def _metric_windows(draft_text: str, keywords: tuple[str, ...], radius: int = 60) -> list[str]:
    windows: list[str] = []
    lower = draft_text.lower()
    for kw in keywords:
        kw_l = kw.lower()
        start = 0
        while True:
            idx = lower.find(kw_l, start)
            if idx == -1:
                break
            windows.append(draft_text[max(0, idx - radius) : min(len(draft_text), idx + len(kw) + radius)])
            start = idx + len(kw)
            if len(windows) >= 12:
                return windows
    return windows


def _check_ratios(draft_text: str, containers: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    recomputed: list[dict[str, Any]] = []
    seen_metrics: set[tuple[str, float, float]] = set()

    draft_pcts = [float(m.group(1)) for m in _PCT_RE.finditer(draft_text)]

    for c in containers:
        rows = c["rows"]
        if len(rows) < 2:
            continue
        for metric_code, label, num_keys, den_keys, is_pct, keywords in _RATIO_PAIRS:
            pairs: list[tuple[float, float]] = []
            for row in rows:
                num_v = None
                for nk in num_keys:
                    if nk in row:
                        num_v = _to_number(row[nk])
                        if num_v is not None:
                            break
                den_v = None
                for dk in den_keys:
                    if dk in row:
                        den_v = _to_number(row[dk])
                        if den_v is not None:
                            break
                if num_v is not None and den_v is not None and den_v > 0:
                    pairs.append((num_v, den_v))
            if len(pairs) < 2:
                continue
            total_num = sum(n for n, _ in pairs)
            total_den = sum(d for _, d in pairs)
            if total_den <= 0:
                continue
            scale = 100.0 if is_pct else 1.0
            weighted = round((total_num / total_den) * scale, 4)
            simple_avg = round((sum(n / d for n, d in pairs) / len(pairs)) * scale, 4)
            sig = (metric_code, round(weighted, 2), round(simple_avg, 2))
            if sig in seen_metrics:
                continue
            seen_metrics.add(sig)
            recomputed.append({
                "metric": metric_code,
                "label": label,
                "weightedValue": round(weighted, 2),
                "simpleAverageValue": round(simple_avg, 2),
                "isPercent": is_pct,
                "totalNumerator": round(total_num, 4),
                "totalDenominator": round(total_den, 4),
                "rowCount": len(pairs),
            })
            diff = abs(weighted - simple_avg)
            threshold = 0.25 if is_pct else 0.08
            if diff < threshold:
                continue

            # P2-4: Check metric-keyword local windows (±60 chars) first so unrelated
            # percentages elsewhere in the report cannot mask a simple-average mistake.
            local_windows = _metric_windows(draft_text, keywords, radius=60)
            if is_pct:
                if local_windows:
                    local_pcts = [float(m.group(1)) for w in local_windows for m in _PCT_RE.finditer(w)]
                    mentions_simple = any(abs(p - simple_avg) <= 0.08 for p in local_pcts)
                    mentions_weighted = any(abs(p - weighted) <= 0.08 for p in local_pcts)
                else:
                    mentions_simple = any(abs(p - simple_avg) <= 0.08 for p in draft_pcts)
                    mentions_weighted = any(abs(p - weighted) <= 0.08 for p in draft_pcts)
                if mentions_simple and not mentions_weighted:
                    issues.append({
                        "code": "ratio_simple_average_error",
                        "severity": "high",
                        "detail": (
                            f"草稿中的汇总{label}（{simple_avg:.2f}%）疑似为分项简单算术平均，"
                            f"按总分子÷总分母（{total_num:g} ÷ {total_den:g}）复算正确值应为 {weighted:.2f}%"
                        ),
                        "expectedFix": f"将汇总{label}修正为 {weighted:.2f}%（总分子 ÷ 总分母），删除简单算术平均口径",
                    })
            else:
                scope_text = " ".join(local_windows) if local_windows else draft_text
                simple_tokens = (f"{simple_avg:.2f}", f"{simple_avg:.1f}")
                weighted_tokens = (f"{weighted:.2f}", f"{weighted:.1f}")
                if any(t in scope_text for t in simple_tokens) and not any(t in scope_text for t in weighted_tokens):
                    issues.append({
                        "code": "ratio_simple_average_error",
                        "severity": "high",
                        "detail": (
                            f"草稿中的汇总{label}（{simple_avg:.2f}）疑似为分项简单算术平均，"
                            f"按总分子÷总分母（{total_num:g} ÷ {total_den:g}）复算正确值应为 {weighted:.2f}"
                        ),
                        "expectedFix": f"将汇总{label}修正为 {weighted:.2f}（总分子 ÷ 总分母）",
                    })
    return issues, recomputed


def _check_non_additive_and_deltas(draft_text: str, containers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []

    for match in _NON_ADDITIVE_METRIC_RE.finditer(draft_text):
        start = max(0, match.start() - 16)
        end = min(len(draft_text), match.end() + 28)
        window = draft_text[start:end]
        if _ADDITIVE_SUM_VERB_RE.search(window) and not _NEGATION_RE.search(window):
            issues.append({
                "code": "non_additive_sum_or_delta_mismatch",
                "severity": "high",
                "detail": f"检测到不可加指标（{match.group(0)}）疑似被跨日/跨店直接相加：{window.strip()[:80]}",
                "expectedFix": "访客数/UV、去重人数与库存快照严禁跨日或跨店直接相加，请改用区间去重口径或最新单日快照口径",
            })
            break

    for c in containers:
        data = c["data"]
        rows = c["rows"]
        if len(rows) < 2:
            continue
        deltas = []
        for row in rows:
            for dk in ("delta", "deltaCents", "change", "diff", "差额", "变化额"):
                if dk in row:
                    val = _to_number(row[dk])
                    if val is not None:
                        deltas.append(val)
                        break
        if len(deltas) < 2:
            continue
        expected_total_delta = sum(deltas)
        reported_total = None
        for tk in ("totalDelta", "totalDeltaCents", "summaryDelta", "总差额"):
            if tk in data:
                reported_total = _to_number(data[tk])
                if reported_total is not None:
                    break
        if reported_total is not None:
            tolerance = max(abs(expected_total_delta) * 0.05, 1.0)
            if abs(reported_total - expected_total_delta) > tolerance:
                issues.append({
                    "code": "non_additive_sum_or_delta_mismatch",
                    "severity": "high",
                    "detail": (
                        f"分项可加差额之和（{expected_total_delta:g}）与总差额（{reported_total:g}）不一致"
                    ),
                    "expectedFix": f"核对总差额与分项差额勾稽关系（分项和为 {expected_total_delta:g}）",
                })
                break

    total_delta_m = re.search(r"(?:总差额|合计差额|总变化额)\s*(?:为|是|:|：)?\s*([+-]?\d+(?:\.\d+)?)\s*(万?元)?", draft_text)
    if total_delta_m and not any(i["code"] == "non_additive_sum_or_delta_mismatch" for i in issues):
        scale = 10000.0 if total_delta_m.group(2) == "万元" else 1.0
        claimed_total = float(total_delta_m.group(1)) * scale
        item_deltas = [
            float(m.group(1)) * (10000.0 if m.group(2) == "万元" else 1.0)
            for m in re.finditer(r"(?:[甲乙丙丁A-Za-z0-9\u4e00-\u9fff]{1,8}(?:店|仓|品类))\s*([+-]\d+(?:\.\d+)?)\s*(万?元)?", draft_text)
        ]
        if len(item_deltas) >= 2:
            item_sum = sum(item_deltas)
            if abs(claimed_total - item_sum) > max(abs(item_sum) * 0.15, 50.0):
                issues.append({
                    "code": "non_additive_sum_or_delta_mismatch",
                    "severity": "high",
                    "detail": f"草稿所写总差额（{claimed_total:g}）与各分项差额之和（{item_sum:g}）存在明显勾稽偏差",
                    "expectedFix": f"核对总差额与各分项差额（分项之和为 {item_sum:g}），补齐遗漏项或修正总差额",
                })

    return issues


def _check_unequal_or_missing_day_mom(draft_text: str, containers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    has_missing_or_unequal = False
    gap_reason = ""
    period_days_list: list[int] = []

    for c in containers:
        for obj in (c["result"], c["data"]):
            if not isinstance(obj, dict):
                continue
            missing_dates = obj.get("missingDates") or obj.get("missing_dates")
            if isinstance(missing_dates, list) and len(missing_dates) > 0:
                has_missing_or_unequal = True
                gap_reason = f"存在未导入/缺失日期（{len(missing_dates)} 天）"
            missing_days = _to_number(obj.get("missingDays") or obj.get("missing_days"))
            if missing_days is not None and missing_days > 0:
                has_missing_or_unequal = True
                gap_reason = f"存在缺失天数（{int(missing_days)} 天）"
            if obj.get("incompleteBase") is True or obj.get("unequalWindow") is True:
                has_missing_or_unequal = True
                gap_reason = "对比基期不完整或两期天数不等长"
            warnings = obj.get("warnings")
            if isinstance(warnings, list):
                joined_w = " ".join(str(w) for w in warnings)
                if any(tok in joined_w for tok in ("缺天", "缺失", "未导入", "不等长", "天数不一致")):
                    has_missing_or_unequal = True
                    gap_reason = "工具返回包含缺天或不等长窗口告警"
            period = obj.get("period")
            if isinstance(period, dict) and type(period.get("days")) is int and period["days"] > 0:
                period_days_list.append(period["days"])
            for pair_keys in (("currentDays", "previousDays"), ("currentPeriodDays", "basePeriodDays")):
                d1 = obj.get(pair_keys[0])
                d2 = obj.get(pair_keys[1])
                if type(d1) is int and type(d2) is int and d1 > 0 and d2 > 0 and d1 != d2:
                    has_missing_or_unequal = True
                    gap_reason = f"当期（{d1}天）与对比期（{d2}天）天数不等长"

    if not has_missing_or_unequal and len(set(period_days_list)) >= 2:
        has_missing_or_unequal = True
        gap_reason = f"两期统计天数不等长（{sorted(set(period_days_list))} 天）"

    if not has_missing_or_unequal:
        return []
    if _MOM_CLAIM_RE.search(draft_text) and not _GAP_DISCLOSURE_RE.search(draft_text):
        return [{
            "code": "unequal_window_or_missing_day_mom",
            "severity": "high",
            "detail": f"底层数据存在缺口（{gap_reason}），但草稿直接给出了环比/同比涨跌幅且未披露缺天或不等长窗口限制",
            "expectedFix": "先显式披露缺失日期或不等长天数限制，改用等长窗口或日均对比，禁止在缺天基期上硬报完整环比涨跌幅",
        }]
    return []


def _extract_cutoff_date(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("dataCutoffDate", "data_cutoff_date", "asOf", "latestDate", "latest_date", "cutoffDate"):
        val = obj.get(key)
        if isinstance(val, str):
            m = _ISO_DATE_RE.search(val)
            if m:
                return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _check_freshness_extrapolation(
    draft_text: str,
    containers: list[dict[str, Any]],
    domains_covered: set[str],
) -> list[dict[str, Any]]:
    freshness_dates: set[str] = set()
    domain_cutoffs: dict[str, set[str]] = {}

    for c in containers:
        tname = c["toolName"]
        data = c["data"]
        res = c["result"]
        if tname == "get_data_freshness":
            for key in ("salesLatestDate", "inventoryLatestDate", "dataCutoffDate", "asOf", "latestDate"):
                val = data.get(key) or res.get(key)
                if isinstance(val, str):
                    m = _ISO_DATE_RE.search(val)
                    if m:
                        d_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                        freshness_dates.add(d_str)
                        if "inventory" in key.lower():
                            domain_cutoffs.setdefault("inventory", set()).add(d_str)
                        else:
                            domain_cutoffs.setdefault("sales", set()).add(d_str)
            continue
        dom = _classify_domain(tname, c["sourceDomain"], c["dataset"])
        if dom:
            cut = _extract_cutoff_date(res) or _extract_cutoff_date(data)
            if cut:
                domain_cutoffs.setdefault(dom, set()).add(cut)

    issues: list[dict[str, Any]] = []
    other_domains = ("netshop", "market", "finance", "customer_service")
    if freshness_dates:
        for fdate in sorted(freshness_dates):
            day_num = str(int(fdate.split("-")[2]))
            global_extrap_re = re.compile(
                rf"(?:全板块|各板块|所有板块|全部数据).{{0,12}}(?:均|统一)?(?:截至|截止|更新至).{{0,12}}(?:{re.escape(fdate)}|{day_num}日)"
            )
            unverified_others = [d for d in other_domains if d not in domain_cutoffs and (d in domains_covered or _DOMAIN_LABELS[d] in draft_text)]
            if unverified_others and global_extrap_re.search(draft_text):
                labels = "、".join(_DOMAIN_LABELS[d] for d in unverified_others)
                issues.append({
                    "code": "freshness_domain_extrapolation",
                    "severity": "high",
                    "detail": f"get_data_freshness 仅覆盖销售与库存，草稿将其截至日（{fdate}）外推冒充为 {labels} 板块截至日",
                    "expectedFix": "分别按各板块实际返回截至日单独标注，不得将销售/库存水位外推到网店、市场、财务或客服板块",
                })
                return issues
            for dom in unverified_others:
                dom_label = _DOMAIN_LABELS[dom]
                dom_extrap_re = re.compile(
                    rf"{dom_label}[^\n。；;]{{0,16}}(?:截至|截止|更新至)[^\n。；;]{{0,12}}(?:{re.escape(fdate)}|{day_num}日)"
                )
                if dom_extrap_re.search(draft_text):
                    issues.append({
                        "code": "freshness_domain_extrapolation",
                        "severity": "high",
                        "detail": f"未查得{dom_label}板块实际截至日，草稿违规将 get_data_freshness 的截至日（{fdate}）外推给{dom_label}板块",
                        "expectedFix": f"核实并标注{dom_label}板块自身真实截至日，或明确说明未查得该板块截至日",
                    })
                    return issues

    latest_by_domain = {dom: max(dates) for dom, dates in domain_cutoffs.items() if dates}
    unique_dates = sorted(set(latest_by_domain.values()))
    if len(latest_by_domain) >= 2 and len(unique_dates) >= 2:
        mentioned_dates = 0
        for d_str in unique_dates:
            day_i = str(int(d_str.split("-")[2]))
            if d_str in draft_text or f"{day_i}日" in draft_text or f"{day_i}号" in draft_text:
                mentioned_dates += 1
        if mentioned_dates < len(unique_dates) and not _WATERMARK_DISCLOSURE_RE.search(draft_text):
            summary_str = "，".join(f"{_DOMAIN_LABELS[d]}截至{dt}" for d, dt in sorted(latest_by_domain.items()))
            issues.append({
                "code": "freshness_domain_extrapolation",
                "severity": "high",
                "detail": f"跨板块数据截至日不一致（{summary_str}），但草稿未完整披露各板块截至日与水位差",
                "expectedFix": f"在结论前显式列出各板块各自截至日并提示水位差（{summary_str}）",
            })

    return issues


def _find_cost_hits(text_value: str) -> list[str]:
    norm, compact = _normalize_scan_text(text_value)
    hits: list[str] = []
    norm_lower = norm.lower()
    compact_lower = compact.lower()
    for zh in evidence._COST_ZH_SUBSTRINGS:
        if (zh in norm_lower or zh in compact_lower) and zh not in hits:
            hits.append(zh)
            if len(hits) >= 6:
                return hits
    words = _EN_WORD_RE.findall(norm)
    for w in words:
        if evidence.is_cost_sensitive_key(w) and w not in hits:
            hits.append(w)
            if len(hits) >= 6:
                return hits
    for i in range(len(words) - 1):
        phrase = f"{words[i]} {words[i + 1]}"
        if evidence.is_cost_sensitive_key(phrase) and phrase not in hits:
            hits.append(phrase)
            if len(hits) >= 6:
                return hits
    return hits


def _check_cost_redaction(draft_text: str, principal: Any) -> list[dict[str, Any]]:
    can_view_cost = bool(getattr(principal, "can_view_cost", True))
    if can_view_cost:
        return []
    hits = _find_cost_hits(draft_text)
    if not hits:
        return []
    return [{
        "code": "cost_redaction_violation",
        "severity": "high",
        "detail": f"当前账号无成本查看权限（can_view_cost=False），草稿命中成本/毛利/结算/供应商敏感词：{', '.join(hits)}",
        "expectedFix": "彻底移除所有成本、毛利额、毛利率、保本ROI、结算价、库存货值与供应商信息，仅保留销售额、销量、转化与库存数量等公开经营指标",
    }]


_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*([A-Za-z0-9_-]*)(?:[ \t]+[^\n]*)?$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{1,}:?\s*\|)+\s*:?-{1,}:?\s*\|?\s*$")
_MD_TABLE_SEP_ALT_RE = re.compile(r"^\s*\|(?:\s*:?-{1,}:?\s*\|)+\s*$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in _UNESCAPED_PIPE_RE.split(stripped)]


def _is_md_table_sep(line: str) -> bool:
    return bool(_MD_TABLE_SEP_RE.match(line) or _MD_TABLE_SEP_ALT_RE.match(line))


def _sanitize_analysis_json_obj(obj: Any, *, _depth: int = 0) -> Any:
    if _depth > 8:
        return None
    if isinstance(obj, dict):
        # Drop descriptor dicts (e.g. metric/card/series/chart items) whose label/title/name/key is cost-sensitive
        for desc_k in ("label", "title", "name", "key", "metric", "field", "column", "seriesName", "currentLabel", "previousLabel"):
            desc_v = obj.get(desc_k)
            if isinstance(desc_v, str) and (_find_cost_hits(desc_v) or evidence.is_cost_sensitive_key(desc_v)):
                return None

        # Structured table object with headers/columns + rows
        header_key = "headers" if isinstance(obj.get("headers"), list) else ("columns" if isinstance(obj.get("columns"), list) else None)
        if header_key and isinstance(obj.get("rows"), list):
            raw_headers = obj[header_key]
            cost_cols: set[int] = set()
            for idx, h in enumerate(raw_headers):
                h_label = h.get("label") or h.get("title") or h.get("key") or h.get("name") if isinstance(h, dict) else str(h)
                if isinstance(h_label, str) and (_find_cost_hits(h_label) or evidence.is_cost_sensitive_key(h_label)):
                    cost_cols.add(idx)
            keep_cols = [i for i in range(len(raw_headers)) if i not in cost_cols]
            if len(keep_cols) <= 1:
                return None
            new_headers = [raw_headers[i] for i in keep_cols]
            new_rows = []
            for row in obj["rows"]:
                if isinstance(row, list):
                    if len(row) != len(raw_headers):
                        return None
                    kept_row = [row[i] for i in keep_cols]
                    if any(isinstance(c, str) and _find_cost_hits(c) for c in kept_row):
                        continue
                    new_rows.append(kept_row)
                elif isinstance(row, dict):
                    clean_r = _sanitize_analysis_json_obj(row, _depth=_depth + 1)
                    if isinstance(clean_r, dict) and clean_r:
                        new_rows.append(clean_r)
                else:
                    return None
            if obj["rows"] and not new_rows:
                return None
            out_tbl = {
                k: _sanitize_analysis_json_obj(v, _depth=_depth + 1)
                for k, v in obj.items()
                if k not in {header_key, "rows"} and not (_find_cost_hits(str(k)) or evidence.is_cost_sensitive_key(str(k)))
            }
            out_tbl = {k: v for k, v in out_tbl.items() if v is not None}
            out_tbl[header_key] = new_headers
            out_tbl["rows"] = new_rows
            return out_tbl

        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _find_cost_hits(ks) or evidence.is_cost_sensitive_key(ks):
                continue
            cleaned_v = _sanitize_analysis_json_obj(v, _depth=_depth + 1)
            if cleaned_v is not None:
                out[k] = cleaned_v
        return out if out else None

    if isinstance(obj, list):
        cleaned_list = []
        for elem in obj:
            c_elem = _sanitize_analysis_json_obj(elem, _depth=_depth + 1)
            if c_elem is not None:
                cleaned_list.append(c_elem)
        return cleaned_list

    if isinstance(obj, str):
        if _find_cost_hits(obj):
            return None
        return obj

    return obj


def _sanitize_fenced_block(fence_marker: str, fence_lang: str, body_lines: list[str], *, closed: bool = True) -> list[str]:
    body_text = "\n".join(body_lines)
    if not _find_cost_hits(body_text):
        return [f"{fence_marker}{fence_lang}", *body_lines, *([fence_marker] if closed else [])]
    if fence_lang.strip().lower() == "analysis":
        parsed = None
        try:
            parsed = json.loads(body_text)
        except (ValueError, TypeError, RecursionError):
            try:
                candidate = body_text.lstrip()
                if candidate:
                    parsed, _ = json.JSONDecoder().raw_decode(candidate)
            except (ValueError, TypeError, RecursionError):
                parsed = None
        if not isinstance(parsed, dict):
            return []
        sanitized = _sanitize_analysis_json_obj(parsed)
        if not isinstance(sanitized, dict) or not sanitized:
            return []
        serialized = json.dumps(sanitized, ensure_ascii=False, indent=2)
        if _find_cost_hits(serialized):
            return []
        return [f"{fence_marker}{fence_lang}", *serialized.splitlines(), fence_marker]
    # Any non-analysis fence containing cost terms (closed or unclosed) is dropped whole so no numeric lines leak
    return []


def _sanitize_markdown_table(table_lines: list[str]) -> list[str]:
    if len(table_lines) < 2:
        return table_lines
    header_cells = _split_md_table_row(table_lines[0])
    sep_cells = _split_md_table_row(table_lines[1])
    col_count = len(header_cells)
    if col_count < 2 or len(sep_cells) != col_count:
        return [] if _find_cost_hits("\n".join(table_lines)) else table_lines

    cost_cols = {
        idx for idx, cell in enumerate(header_cells)
        if _find_cost_hits(cell) or evidence.is_cost_sensitive_key(cell)
    }
    keep_cols = [idx for idx in range(col_count) if idx not in cost_cols]
    if len(keep_cols) <= 1:
        return []

    data_lines = table_lines[2:]
    rebuilt_data: list[str] = []
    for row_line in data_lines:
        row_cells = _split_md_table_row(row_line)
        # GFM allows omitting trailing empty cells: pad right to col_count so column indices stay aligned.
        if len(row_cells) < col_count:
            row_cells = [*row_cells, *([""] * (col_count - len(row_cells)))]
        elif len(row_cells) > col_count:
            # Overflowing extra cells when cost columns existed -> fail-closed drop entire table
            return [] if cost_cols or _find_cost_hits("\n".join(table_lines)) else table_lines
        kept_cells = [row_cells[i] for i in keep_cols]
        if any(_find_cost_hits(c) for c in kept_cells):
            continue
        rebuilt_data.append("| " + " | ".join(kept_cells) + " |")

    if data_lines and not rebuilt_data:
        return []

    out_header = "| " + " | ".join(header_cells[i] for i in keep_cols) + " |"
    out_sep = "| " + " | ".join(sep_cells[i] for i in keep_cols) + " |"
    return [out_header, out_sep, *rebuilt_data]


def _redact_cost_sentences_fallback(draft_text: str) -> str:
    """Deterministic block-, table-, and sentence-level cost redaction fallback when
    can_view_cost=False and the review subagent is skipped, degraded, or blocked.
    Guarantees zero cost column/row/code-block numeric leakage.
    """
    raw = strip_null_bytes(str(draft_text or ""))
    lines = raw.splitlines()
    safe_lines: list[str] = []
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i]
        # 1. Fenced code block (``` or ~~~), including extra info tokens or unclosed EOF fence
        fence_m = _FENCE_OPEN_RE.match(line)
        if fence_m:
            marker = fence_m.group(1)
            lang = fence_m.group(2) or ""
            fence_char = marker[0]
            fence_len = len(marker)
            body: list[str] = []
            closed = False
            i += 1
            while i < total:
                cur = lines[i]
                stripped = cur.strip()
                if stripped.startswith(fence_char * fence_len) and set(stripped) == {fence_char}:
                    closed = True
                    i += 1
                    break
                body.append(cur)
                i += 1
            safe_lines.extend(_sanitize_fenced_block(marker, lang, body, closed=closed))
            continue

        # 2. GFM Markdown table (header + separator + data rows)
        if "|" in line and i + 1 < total and _is_md_table_sep(lines[i + 1]):
            tbl_lines = [line, lines[i + 1]]
            i += 2
            while i < total and "|" in lines[i] and lines[i].strip() and not _FENCE_OPEN_RE.match(lines[i]):
                tbl_lines.append(lines[i])
                i += 1
            safe_lines.extend(_sanitize_markdown_table(tbl_lines))
            continue

        # 3. Normal paragraph / list line
        i += 1
        if not line.strip():
            safe_lines.append("")
            continue
        if not _find_cost_hits(line):
            safe_lines.append(line)
            continue
        kept_parts = [
            seg.strip()
            for seg in _SENTENCE_SPLIT_RE.split(line)
            if seg.strip() and not _find_cost_hits(seg)
        ]
        if kept_parts:
            safe_lines.append(" ".join(kept_parts))

    cleaned = "\n".join(safe_lines).strip()
    notice = "注：当前账号未开放相关查看权限，系统已自动过滤受限指标内容，仅保留公开销售、销量、转化与库存数量信息。"
    if cleaned:
        return cleaned + "\n\n" + notice
    return notice


def run_deterministic_report_checks(
    draft_text: str,
    tool_traces: list[dict[str, Any]] | None,
    evidence_items: list[dict[str, Any]] | None,
    *,
    principal: Any,
) -> dict[str, Any]:
    """Pure-Python deterministic verification over draft text, tool traces, and evidence."""
    bounded_draft = strip_null_bytes(str(draft_text or ""))[:MAX_DRAFT_SCAN_CHARS]
    containers = list(_iter_data_containers(tool_traces or [], evidence_items or []))

    domains_covered: set[str] = set()
    for c in containers:
        dom = _classify_domain(c["toolName"], c["sourceDomain"], c["dataset"])
        if dom:
            domains_covered.add(dom)

    issues: list[dict[str, Any]] = []
    ratio_issues, recomputed_ratios = _check_ratios(bounded_draft, containers)
    issues.extend(ratio_issues)
    issues.extend(_check_non_additive_and_deltas(bounded_draft, containers))
    issues.extend(_check_unequal_or_missing_day_mom(bounded_draft, containers))
    issues.extend(_check_freshness_extrapolation(bounded_draft, containers, domains_covered))
    issues.extend(_check_cost_redaction(bounded_draft, principal))

    is_complex_multi_domain = len(domains_covered) >= 2 or len(bounded_draft) >= LONG_REPORT_THRESHOLD_CHARS
    return {
        "passed": len(issues) == 0,
        "domainsCovered": sorted(domains_covered),
        "isComplexMultiDomain": is_complex_multi_domain,
        "issues": issues,
        "recomputedRatios": recomputed_ratios,
    }


def _redact_evidence_for_principal(
    evidence_items: list[dict[str, Any]] | None,
    *,
    can_view_cost: bool,
) -> list[dict[str, Any]]:
    if not isinstance(evidence_items, list):
        return []
    public_fn = getattr(evidence, "redact_evidence_items_for_principal", None)
    if callable(public_fn):
        redacted = public_fn(evidence_items, can_view_cost=can_view_cost)
        if isinstance(redacted, list):
            return [strip_null_bytes(item) for item in redacted if isinstance(item, dict)]
    out: list[dict[str, Any]] = []
    for raw in evidence_items[:12]:
        if not isinstance(raw, dict):
            continue
        item = strip_null_bytes(raw)
        if not can_view_cost:
            item, _ = evidence._redact_evidence_item(item)
        out.append(item)
    return out


def _has_cross_domain_attribution(draft_text: str, domains_covered: list[str]) -> bool:
    return len(domains_covered) >= 2 and bool(_ATTRIBUTION_SIGNAL_RE.search(draft_text or ""))


def _parse_subagent_review_output(raw_text: str) -> tuple[str, list[str], str | None]:
    cleaned = strip_null_bytes(str(raw_text or "")).strip()
    if not cleaned:
        return "pass", [], None
    json_candidate = cleaned
    if "```" in cleaned:
        fence_m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", cleaned)
        if fence_m:
            json_candidate = fence_m.group(1)
    try:
        parsed = json.loads(json_candidate)
        if isinstance(parsed, dict):
            verdict = str(parsed.get("verdict") or "pass").strip().lower()
            if verdict not in {"pass", "needs_revision", "blocked"}:
                verdict = "needs_revision"
            notes = [
                str(n).strip()[:240]
                for n in (parsed.get("notes") if isinstance(parsed.get("notes"), list) else [])
                if str(n).strip()
            ][:6]
            revised = parsed.get("revisedReply")
            revised_str = strip_null_bytes(revised).strip() if isinstance(revised, str) and revised.strip() else None
            return verdict, notes, revised_str
    except (ValueError, TypeError):
        pass
    return "reviewed", [cleaned[:240]], None


def run_readonly_review_subagent(
    *,
    prompt: str,
    draft_text: str,
    deterministic_result: dict[str, Any],
    evidence_items: list[dict[str, Any]] | None,
    model: Any,
    principal: Any,
    is_ephemeral: bool = False,
    live_check: Any = None,
) -> dict[str, Any]:
    """Execute an isolated, zero-tool, read-only review pass against a complex draft."""
    from . import chat as chat_module

    # P1-6: Check cancellation BEFORE burning dispatch budget or writing started audit
    if callable(live_check):
        live_check()

    can_view_cost = bool(getattr(principal, "can_view_cost", True))
    safe_evidence = _redact_evidence_for_principal(evidence_items, can_view_cost=can_view_cost)
    request_id = uid("ai-review-sub")
    audit_args = {
        "domains": deterministic_result.get("domainsCovered") or [],
        "issueCount": len(deterministic_result.get("issues") or []),
        "isEphemeral": bool(is_ephemeral),
        "canViewCost": can_view_cost,
        "toolsExposed": 0,
        "modelId": getattr(model, "id", ""),
    }

    started_at = time.monotonic()
    try:
        # Use bare mutation() so read-only viewer principals (e.g. store managers with
        # can_view_cost=False) can run the read-only review pass while still setting
        # PostgreSQL ai_runtime_write_fence session variables.
        with mutation():
            chat_module.dispatch_budget(principal.email.lower(), model.id)
            chat_module.audit(
                principal,
                request_id,
                "readonly_report_review_subagent",
                "started",
                arguments=audit_args,
                surface="ai_chat",
            )
    except AiError as error:
        if error.code == "ai_request_cancelled":
            raise
        logger.info("Read-only review subagent degraded before dispatch: %s", error.code)
        return {
            "subagentReviewed": False,
            "subagentVerdict": "degraded_quota" if error.code == "ai_chat_quota_exceeded" else "degraded_precheck",
            "notes": [],
            "revisedReply": None,
            "usage": None,
            "costExactCents": None,
        }

    review_system = (
        "你是独立纯只读口径与事实复核员，不具备任何联网、浏览器或写操作工具权限。\n"
        "严格核对以下报告初稿是否存在：\n"
        "1) 汇总比率误用简单算术平均（必须为总分子÷总分母）；\n"
        "2) 访客数/库存快照等不可加指标违规相加或分项差额勾稽错误；\n"
        "3) 缺天或不等长窗口未披露就硬报环比/同比；\n"
        "4) 跨板块截至日水位差未披露或把销售/库存水位外推到其他板块；\n"
        "5) 跨板块归因逻辑断裂或无证据臆测。\n"
        + (
            "6) 【高危红线】当前账号无成本权限（can_view_cost=False），严禁出现任何成本、毛利、毛利率、保本ROI、结算价、货值或供应商字段。\n"
            if not can_view_cost
            else ""
        )
        + "仅返回合法 JSON 对象：{\"verdict\":\"pass|needs_revision|blocked\",\"notes\":[\"简明核对要点\"],\"revisedReply\":null或\"修正后的完整中文回答\"}。"
        "若初稿无实质错误且无需改写，请返回 verdict=\"pass\" 且 revisedReply=null。"
    )

    review_payload = {
        "userQuestion": strip_null_bytes(str(prompt or ""))[:2000],
        "draftReply": strip_null_bytes(str(draft_text or ""))[:12000],
        "deterministicFindings": {
            "passed": deterministic_result.get("passed"),
            "domainsCovered": deterministic_result.get("domainsCovered"),
            "issues": (deterministic_result.get("issues") or [])[:MAX_ISSUES_RETURNED],
            "recomputedRatios": (deterministic_result.get("recomputedRatios") or [])[:6],
        },
        "verifiedEvidence": safe_evidence[:8],
    }
    messages = [{"role": "user", "content": canonical(review_payload)}]

    try:
        cancel_ctx = transport.request_cancellation(live_check) if callable(live_check) else nullcontext()
        with cancel_ctx:
            response = provider.turn(
                model,
                messages,
                review_system,
                [],
                retain_reasoning=False,
                preserve_context=False,
                tools_disabled=True,
            )
        if callable(live_check):
            live_check()
    except Exception as error:  # noqa: BLE001
        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        err_code = getattr(error, "code", "subagent_review_failed")
        try:
            with mutation():
                chat_module.audit(
                    principal,
                    request_id,
                    "readonly_report_review_subagent",
                    "failed",
                    arguments=audit_args,
                    error_code=err_code,
                    duration=elapsed_ms,
                    surface="ai_chat",
                )
        except Exception:  # noqa: BLE001
            pass
        if isinstance(error, AiError) and error.code == "ai_request_cancelled":
            raise
        return {
            "subagentReviewed": False,
            "subagentVerdict": "degraded_error",
            "notes": [],
            "revisedReply": None,
            "usage": None,
            "costExactCents": None,
        }

    verdict, notes, revised_reply = _parse_subagent_review_output(
        response.get("text", "") if isinstance(response, dict) else ""
    )
    usage = usage_numbers(response.get("usage") if isinstance(response, dict) else None)
    exact_cost = cost_exact_cents(model, usage)
    rounded_cost = round(exact_cost, 4) if exact_cost is not None else None

    if revised_reply and not can_view_cost and _check_cost_redaction(revised_reply, principal):
        revised_reply = None
        verdict = "blocked"
        notes = [*notes[:4], "复核改写结果仍命中成本权限红线，已自动阻断采用"]

    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    audit_res: dict[str, Any] = {
        "verdict": verdict,
        "revised": bool(revised_reply),
        "noteCount": len(notes),
        "usage": usage,
    }
    if rounded_cost is not None:
        audit_res["costExactCents"] = rounded_cost
    try:
        with mutation():
            chat_module.audit(
                principal,
                request_id,
                "readonly_report_review_subagent",
                "succeeded",
                arguments=audit_args,
                result=audit_res,
                duration=elapsed_ms,
                surface="ai_chat",
            )
    except Exception:  # noqa: BLE001
        pass

    return {
        "subagentReviewed": True,
        "subagentVerdict": verdict,
        "notes": notes,
        "revisedReply": revised_reply,
        "usage": usage,
        "costExactCents": rounded_cost,
    }


def verify_chat_complex_report_if_needed(
    *,
    prompt: str,
    draft_text: str,
    tool_traces: list[dict[str, Any]] | None,
    evidence_items: list[dict[str, Any]] | None,
    model: Any,
    principal: Any,
    is_ephemeral: bool = False,
    live_check: Any = None,
) -> dict[str, Any]:
    """Entry point called by chat.py after main draft generation."""
    det = run_deterministic_report_checks(
        draft_text,
        tool_traces or [],
        evidence_items or [],
        principal=principal,
    )
    has_cost_violation = any(i.get("code") == "cost_redaction_violation" for i in det["issues"])
    can_view_cost = bool(getattr(principal, "can_view_cost", True))
    should_invoke_subagent = bool(
        det["isComplexMultiDomain"]
        and (not det["passed"] or _has_cross_domain_attribution(draft_text, det["domainsCovered"]))
        and model is not None
    )

    if not det["isComplexMultiDomain"] and det["passed"]:
        return strip_null_bytes({
            "applied": False,
            "summary": {
                "checked": True,
                "deterministicPassed": True,
                "deterministicIssues": [],
                "domainsCovered": det["domainsCovered"],
                "issueCount": 0,
                "issues": [],
                "subagentTriggered": False,
                "subagentReadOnly": True,
                "subagentReviewed": False,
                "subagentRevised": False,
                "postRevisionPassed": True,
                "subagentVerdict": "skipped",
                "costRedacted": not can_view_cost,
                "summary": "确定性核数通过",
                "privilegeFence": {
                    "network": False,
                    "browser": False,
                    "writeTools": False,
                    "toolsExposed": 0,
                },
            },
            "revisedReply": None,
            "usage": None,
            "costExactCents": None,
        })

    subagent_reviewed = False
    subagent_verdict = "skipped"
    subagent_notes: list[str] = []
    revised_reply: str | None = None
    subagent_usage: dict[str, Any] | None = None
    subagent_cost: float | None = None

    if should_invoke_subagent:
        review = run_readonly_review_subagent(
            prompt=prompt,
            draft_text=draft_text,
            deterministic_result=det,
            evidence_items=evidence_items,
            model=model,
            principal=principal,
            is_ephemeral=is_ephemeral,
            live_check=live_check,
        )
        subagent_reviewed = bool(review["subagentReviewed"])
        subagent_verdict = str(review["subagentVerdict"])
        subagent_notes = list(review.get("notes") or [])
        revised_reply = review.get("revisedReply")
        subagent_usage = review.get("usage")
        subagent_cost = review.get("costExactCents")

    # P1-2: Deterministic cost redaction fallback when can_view_cost=False and cost leak detected
    cost_fallback_redacted = False
    if not can_view_cost and has_cost_violation and not revised_reply:
        revised_reply = _redact_cost_sentences_fallback(draft_text)
        cost_fallback_redacted = True

    # Re-run deterministic verification on the final delivered text whenever modified
    if revised_reply is not None:
        post_det = run_deterministic_report_checks(
            revised_reply,
            tool_traces or [],
            evidence_items or [],
            principal=principal,
        )
        post_revision_passed = bool(post_det["passed"])
    else:
        post_revision_passed = bool(det["passed"])

    subagent_revised = bool(subagent_reviewed and revised_reply and not cost_fallback_redacted)

    det_issues_short = [
        str(it.get("detail") or it.get("message") or it.get("code") or "")
        for it in det["issues"]
        if isinstance(it, dict)
    ][:10]
    if subagent_revised and post_revision_passed:
        human_summary = "独立只读复核已修正口径/逻辑偏差"
    elif cost_fallback_redacted and post_revision_passed:
        human_summary = "已按成本权限自动过滤受限指标"
    elif det["passed"] and post_revision_passed:
        human_summary = "确定性核数通过"
    else:
        human_summary = "检出核数差异，请核对证据"

    summary: dict[str, Any] = {
        "checked": True,
        "deterministicPassed": det["passed"],
        "deterministicIssues": det_issues_short,
        "domainsCovered": det["domainsCovered"],
        "issueCount": len(det["issues"]),
        "issues": det["issues"][:MAX_ISSUES_RETURNED],
        "recomputedRatios": det["recomputedRatios"][:6],
        "subagentTriggered": bool(subagent_reviewed),
        "subagentReadOnly": True,
        "subagentReviewed": subagent_reviewed,
        "subagentRevised": subagent_revised,
        "postRevisionPassed": post_revision_passed,
        "subagentVerdict": subagent_verdict,
        "subagentNotes": subagent_notes[:6],
        "costRedacted": bool(cost_fallback_redacted or not can_view_cost),
        "summary": human_summary,
        "privilegeFence": {
            "network": False,
            "browser": False,
            "writeTools": False,
            "toolsExposed": 0,
        },
    }
    if cost_fallback_redacted:
        summary["costFallbackRedacted"] = True

    return strip_null_bytes({
        "applied": True,
        "summary": summary,
        "revisedReply": revised_reply,
        "usage": subagent_usage,
        "costExactCents": subagent_cost,
    })
