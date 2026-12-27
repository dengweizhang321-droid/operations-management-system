"""Executive-grade DingTalk Markdown formatter & high-DPI chart card renderer.

Turns AI answers into leadership-ready DingTalk briefings:
1. Extracts optional ```analysis ... ``` JSON blocks (and falls back to parsing
   numeric Markdown pipe tables) so raw JSON / raw `|---|---|` pipes never leak.
2. Applies server-controlled executive typography, icons, and DingTalk-safe
   `<font color="#HEX">` hierarchy (strictly escaping all model-emitted HTML first).
3. Renders crisp Retina PNG visual cards (KPI strip + SVG bar/trend chart +
   aligned summary table) via Mac Chrome headless when quantitative breakdown
   or trend data is present; uses clean styled text-only Markdown otherwise.
"""
from __future__ import annotations

import html as html_lib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import threading
from typing import Any
import zlib

from .policy import AiError, text as validate_text

MAC_CHROME_BIN = os.environ.get(
    "TERUISI_DINGTALK_CHROME",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)
_CHROME_RENDER_MAX_CONCURRENCY = 2
_CHROME_RENDER_SEMAPHORE = threading.BoundedSemaphore(_CHROME_RENDER_MAX_CONCURRENCY)
_CHROME_RENDER_ACQUIRE_TIMEOUT_SECONDS = 25.0

_ANALYSIS_FENCE_RE = re.compile(r"```analysis\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")

# Aligned with TERUISI Web AI Chat Option A palette (app/ai-codex-analysis.css & .tsx):
# Forest-sage brand hierarchy + Chinese financial red-up (#C43424) / green-down (#0A7B58).
_COLOR_NAVY = "#1B4332"      # Deep forest brand headline
_COLOR_SECTION = "#2D6A4F"   # Forest sage section title
_COLOR_KPI = "#147363"       # Brand emerald KPI accent
_COLOR_UP = "#C43424"        # Chinese red-up (增长 / 上升 / 提升)
_COLOR_DOWN = "#0A7B58"      # Chinese green-down (下降 / 减少 / 微降)
_COLOR_MUTED = "#667C75"     # Muted sage footnote

_METRIC_ACCENTS = (
    ("#396149", "rgba(57, 97, 73, 0.06)"),    # 销售/净额
    ("#2d8a7e", "rgba(45, 138, 126, 0.06)"),  # 毛利额/订单/销量
    ("#c97a32", "rgba(201, 122, 50, 0.06)"),  # 退货/退款/异常
    ("#7c6bb8", "rgba(124, 107, 184, 0.06)"), # 毛利率/费率/ROI
)


def _metric_accent(label: str, idx: int) -> tuple[str, str]:
    if re.search(r"退货|退款|售后|异常|取消", label):
        return _METRIC_ACCENTS[2]
    if re.search(r"毛利率|利润率|费率|roi|转化", label, re.IGNORECASE):
        return _METRIC_ACCENTS[3]
    if re.search(r"毛利|销量|件数|数量|订单|单量", label):
        return _METRIC_ACCENTS[1]
    if re.search(r"销售|营收|金额|成交|收入", label):
        return _METRIC_ACCENTS[0]
    return _METRIC_ACCENTS[idx % len(_METRIC_ACCENTS)]

_EXISTING_ICON_RE = re.compile(
    r"^[\u2600-\u27BF\U0001F300-\U0001FAFF]"
)


def _pick_headline_icon(title: str) -> str:
    if _EXISTING_ICON_RE.match(title.strip()):
        return ""
    rules = (
        (r"未完成|失败|拒绝|不允许|已取消|异常|预警|风险|下滑|亏损|积压", "⚠️ "),
        (r"已确认|已执行|完成|成功", "✅ "),
        (r"待确认|确认码", "🔐 "),
        (r"库存|周转|库龄|备货|入仓|发货", "📦 "),
        (r"推广|投放|ROI|京准通|直通车|花费", "📣 "),
        (r"财务|利润|毛利|费用|税费|消费券", "💰 "),
        (r"日程|会议|待办|提醒|审批|邮件", "📋 "),
        (r"文档|周报|月报|报告|听记|文件", "📄 "),
        (r"销售|ERP|净额|GMV|成交|订单|平台|店铺|品类", "📊 "),
    )
    for pattern, icon in rules:
        if re.search(pattern, title, re.IGNORECASE):
            return icon
    return "📌 "


def _pick_section_icon(heading: str) -> str:
    if _EXISTING_ICON_RE.match(heading.strip()):
        return ""
    rules = (
        (r"核心|指标|总览|概览|摘要|结论", "📌 "),
        (r"对比|同比|环比|趋势|变化", "📈 "),
        (r"平台|店铺|分布|排行|TOP|品类|结构|明细", "🏆 "),
        (r"异常|风险|预警|问题|下滑|积压|退货", "⚠️ "),
        (r"建议|动作|下一步|方案|待办|跟进", "💡 "),
        (r"待确认|确认", "🔐 "),
        (r"来源|口径|说明|备注", "📎 "),
    )
    for pattern, icon in rules:
        if re.search(pattern, heading, re.IGNORECASE):
            return icon
    return "🔹 "


def _parse_number(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace(",", "")
    if not s:
        return None
    m = _NUM_RE.search(s)
    if not m:
        return None
    try:
        val = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    if "万" in s:
        val *= 10000.0
    return val


def _extract_analysis_fence(raw_text: str) -> tuple[str, dict[str, Any] | None]:
    found: dict[str, Any] | None = None

    def _replace(match: re.Match[str]) -> str:
        nonlocal found
        if found is None:
            try:
                parsed = json.loads(match.group(1).strip())
                if isinstance(parsed, dict):
                    found = parsed
            except ValueError:
                pass
        return ""

    cleaned = _ANALYSIS_FENCE_RE.sub(_replace, raw_text).strip()
    return cleaned, found


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _convert_pipe_tables(lines: list[str]) -> tuple[list[str], dict[str, Any] | None]:
    """Convert Markdown pipe tables into executive bullets and capture first numeric table for charting."""
    out: list[str] = []
    fallback_table: dict[str, Any] | None = None
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and "|" in lines[i]
            and _MD_TABLE_SEP_RE.match(lines[i + 1])
        ):
            headers = _split_pipe_row(lines[i])
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = _split_pipe_row(lines[i])
                if cells and any(c for c in cells):
                    rows.append(cells)
                i += 1
            if headers and rows:
                # Capture first quantitative table (at least 2 rows with a numeric column)
                if fallback_table is None and len(rows) >= 2:
                    num_col = -1
                    for col_idx in range(1, len(headers)):
                        vals = [_parse_number(r[col_idx]) for r in rows if col_idx < len(r)]
                        if sum(v is not None for v in vals) >= 2:
                            num_col = col_idx
                            break
                    if num_col >= 1:
                        fallback_table = {
                            "headers": headers,
                            "rows": rows[:15],
                            "valueCol": num_col,
                        }
                # Convert to clean executive bullet rows
                for r in rows[:20]:
                    lead = r[0] if r else ""
                    details = []
                    for idx in range(1, min(len(headers), len(r))):
                        cell = r[idx]
                        if not cell or cell == "-":
                            continue
                        hdr = headers[idx]
                        # Compact unit suffix if header has "(元)" etc.
                        unit_m = re.search(r"[（(]([^）)]+)[）)]", hdr)
                        hdr_clean = re.sub(r"[（(][^）)]+[）)]", "", hdr).strip()
                        if unit_m and unit_m.group(1) not in cell and _NUM_RE.fullmatch(cell.replace(",", "")):
                            cell_disp = f"{cell} {unit_m.group(1)}"
                        else:
                            cell_disp = cell
                        if idx == 1:
                            details.append(f"**{cell_disp}**")
                        else:
                            details.append(f"{hdr_clean} {cell_disp}")
                    joined = " ｜ ".join(details)
                    out.append(f"- **{lead}**：{joined}" if joined else f"- **{lead}**")
                continue
        out.append(lines[i])
        i += 1
    return out, fallback_table


def _sanitize_untrusted_text(raw: str) -> str:
    """Remove model-controlled images/links and escape any raw HTML tags before server styling."""
    s = raw.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"(?:https?://|www\.)\S+", "[链接未外发]", s, flags=re.IGNORECASE)
    s = s.replace("@", "＠")
    # Preserve leading blockquote `> ` only; escape all other `<` and `>`
    safe_lines = []
    for line in s.split("\n"):
        if re.match(r"^\s*>\s+", line):
            rest = re.sub(r"^\s*>\s+", "", line)
            safe_lines.append("> " + rest.replace("<", "＜").replace(">", "＞"))
        else:
            safe_lines.append(line.replace("<", "＜").replace(">", "＞"))
    return "\n".join(safe_lines)


def _colorize_inline(line: str) -> str:
    """Apply executive semantic colors to metrics and YoY/MoM deltas on an already-escaped line."""
    # Normalize unicode minus (U+2212) to ASCII hyphen so delta matching is consistent
    line = line.replace("−", "-")
    # Positive deltas (green)
    line = re.sub(
        r"((?:同比|环比)?(?:增长|上升|提升|增加|增)\s*[+]?\d[\d,]*(?:\.\d+)?(?:\s*(?:pp|个百分点|[万元%件单笔]))?|\+\d[\d,]*(?:\.\d+)?(?:\s*(?:pp|%))?)",
        rf'<font color="{_COLOR_UP}">**\1**</font>',
        line,
    )
    # Negative deltas & alerts (red)
    line = re.sub(
        r"((?:同比|环比)?(?:微降|微跌|下降|减少|下滑|回落|降低|亏损|降)\s*[-]?\d[\d,]*(?:\.\d+)?(?:\s*(?:pp|个百分点|[万元%件单笔]))?|(?<![0-9A-Za-z])-\d[\d,]*(?:\.\d+)?(?:\s*(?:pp|%))?)",
        rf'<font color="{_COLOR_DOWN}">**\1**</font>',
        line,
    )
    # Highlight bolded numeric KPI values (teal), skipping ones already wrapped in <font>
    # and skipping bare numeric platform/brand labels like `**1688**` without a unit/decimal/comma.
    def _teal_kpi(match: re.Match[str]) -> str:
        inner = match.group(1)
        if not re.search(r"\d", inner):
            return match.group(0)
        if not re.search(r"[万元%件单笔.,]", inner):
            return match.group(0)
        if re.search(r"[+-]\d|增长|下降|下滑|减少|增加|上升", inner):
            return match.group(0)
        return f'<font color="{_COLOR_KPI}">**{inner}**</font>'

    # Split on existing <font ...>...</font> spans so we never nest <font> tags
    parts = re.split(r"(<font\s+color=\"#[0-9A-Fa-f]{6}\">.*?</font>)", line)
    for idx in range(0, len(parts), 2):
        parts[idx] = re.sub(r"\*\*([^*]{1,48})\*\*", _teal_kpi, parts[idx])
    return "".join(parts)


def _format_wan(val: float) -> tuple[str, str]:
    if abs(val) >= 10000:
        return f"{val / 10000:,.2f}", "万元"
    return f"{val:,.2f}", "元"


def _extract_bullet_breakdown(lines: list[str]) -> dict[str, Any] | None:
    """Fallback: extract platform/shop/category breakdown bullets like `- **天猫**：197,679.12 元（占比 44.7%）`."""
    # Only scan after a breakdown-like heading, or consecutive matching entity-amount bullets (>= 3 items)
    known_entities = ("天猫", "京东", "拼多多", "1688", "抖音", "淘宝", "快手", "唯品会", "小红书", "线下", "旗舰店", "专卖店", "自营")
    in_breakdown_sec = False
    collected: list[list[str]] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if re.match(r"^(?:#{1,4}\s+|\*\*).*(?:平台|店铺|分布|排行|TOP|品类|渠道|结构)", s):
            in_breakdown_sec = True
            collected = []
            continue
        if re.match(r"^(?:#{1,4}\s+|\*\*[^*]{2,20}\*\*$)", s):
            if len(collected) >= 2:
                break
            in_breakdown_sec = False
            continue
        m_b = re.match(r"^[-*•]\s*\*{0,2}([^：:*]{1,24})\*{0,2}[：:]\s*(.+)$", s)
        if not m_b:
            continue
        label = m_b.group(1).strip()
        rest = m_b.group(2).strip()
        # Skip KPI summary bullets (净销售额/订单数/件均价/大毛利率/退款率/大毛利额)
        if any(k in label for k in ("净销售", "销售金额", "订单", "件均", "毛利", "退货", "退款", "同比", "环比", "数据", "来源", "总计", "合计")):
            continue
        if not in_breakdown_sec and not any(ent in label for ent in known_entities):
            continue
        m_amt = re.search(r"([\d,]+(?:\.\d+)?)\s*(万元|元)", rest)
        if not m_amt:
            continue
        amt_str = m_amt.group(1) + m_amt.group(2)
        m_pct = re.search(r"(?:占比\s*)?([\d.]+%)", rest)
        pct_str = m_pct.group(1) if m_pct else ""
        collected.append([label, amt_str, pct_str])
    if len(collected) >= 2:
        has_pct = any(r[2] for r in collected)
        headers = ["维度", "金额", "占比"] if has_pct else ["维度", "金额"]
        rows = [r if has_pct else r[:2] for r in collected[:10]]
        return {"headers": headers, "rows": rows, "valueCol": 1}
    return None


def _build_fallback_analysis(title: str, raw_text: str, table: dict[str, Any] | None = None) -> dict[str, Any]:
    points: list[dict[str, Any]] = []
    val_hdr = "核心指标"
    unit = ""
    table_obj: dict[str, Any] | None = None
    if table:
        headers = table["headers"]
        rows = table["rows"]
        val_col = table["valueCol"]
        val_hdr = headers[val_col]
        unit_m = re.search(r"[（(]([^）)]+)[）)]", val_hdr)
        unit = unit_m.group(1) if unit_m else ""
        for r in rows[:10]:
            if val_col >= len(r):
                continue
            num = _parse_number(r[val_col])
            if num is None:
                continue
            label = str(r[0]).strip()[:18]
            extra = ""
            if len(r) > val_col + 1 and r[val_col + 1].strip():
                extra = r[val_col + 1].strip()
            points.append({"label": label, "value": num, "extra": extra})
        table_obj = {"headers": headers[:6], "rows": [r[:6] for r in rows[:10]]}

    norm_text = raw_text.replace("−", "-")

    # Extract YoY / MoM for the primary metric (handles both 同比增长 and 较去年同日增长 / 较前一日减少（-1.2%）)
    yoy_str = ""
    m_yoy = re.search(r"(?:同比|较去年同[日期月年])[^\n]{0,20}?(增长|上升|提升|增|下降|减少|下滑|微降|降)\s*([+-]?[\d.]+%)", norm_text)
    if m_yoy:
        up = m_yoy.group(1) in ("增长", "上升", "提升", "增")
        pct = m_yoy.group(2).lstrip("+-")
        yoy_str = f"同比 {'+' if up else '-'}{pct}"
    else:
        m_yoy_p = re.search(r"(?:同比|较去年同[日期月年])[^\n]{0,36}?[（(]([+-][\d.]+%)[）)]", norm_text)
        if m_yoy_p:
            yoy_str = f"同比 {m_yoy_p.group(1)}"

    mom_str = ""
    # Stay within the same clause (stop before `较去年` / `同比` / newline) so YoY is never misread as MoM
    m_mom_clause = re.search(r"(?:较前(?:一日|日|一天|期)|环比)([^\n；;。]{0,42})", norm_text)
    if m_mom_clause:
        clause = re.split(r"较去年|同比", m_mom_clause.group(1))[0]
        m_mp = re.search(r"[（(]([+-]?[\d.]+%)[）)]", clause)
        m_mw = re.search(r"(增长|上升|提升|下降|减少|下滑|微降|降)\s*([\d.]+%)", clause)
        if m_mw:
            up = m_mw.group(1) in ("增长", "上升", "提升")
            mom_str = f"环比 {'+' if up else '-'}{m_mw.group(2)}"
        elif m_mp:
            pct_val = m_mp.group(1)
            if pct_val[0] not in "+-":
                pct_val = ("-" if re.search(r"减少|下降|下滑|微降", clause) else "+") + pct_val
            mom_str = f"环比 {pct_val}"

    # Build rich 4-KPI executive strip: 净销售额 / 大毛利额 / 退货(款)率 / 大毛利率
    metrics: list[dict[str, Any]] = []

    # 1. 净销售额 (with YoY + MoM right below the hero figure)
    m_net = re.search(r"净销售额[^\d]{0,12}([\d,]+(?:\.\d+)?)\s*(万元|元)", norm_text)
    if m_net:
        net_val_raw = _parse_number(m_net.group(1) + m_net.group(2))
        val_disp, unit_disp = _format_wan(net_val_raw) if net_val_raw is not None else (m_net.group(1), m_net.group(2))
        metrics.append({
            "label": "净销售额",
            "value": val_disp,
            "unit": unit_disp,
            "yoy": yoy_str,
            "mom": mom_str,
        })

    # 2. 大毛利额 (explicit 大毛利额 / 订单毛利, or derived from 分摊后金额 - 货品成本)
    m_gp = re.search(r"(?:大毛利额|订单毛利)[^\d]{0,12}([\d,]+(?:\.\d+)?)\s*(万元|元)", norm_text)
    m_cost = re.search(r"货品成本[^\d]{0,10}([\d,]+(?:\.\d+)?)\s*(万元|元)?", norm_text)
    cost_sub = ""
    if m_cost:
        c_num = _parse_number(m_cost.group(1) + (m_cost.group(2) or "元"))
        if c_num is not None:
            cv, cu = _format_wan(c_num)
            cost_sub = f"货品成本 {cv}{cu}"
    if m_gp:
        gp_num = _parse_number(m_gp.group(1) + m_gp.group(2))
        gv, gu = _format_wan(gp_num) if gp_num is not None else (m_gp.group(1), m_gp.group(2))
        metrics.append({
            "label": "大毛利额",
            "value": gv,
            "unit": gu,
            "sub": cost_sub or "分摊后净额 - 货品成本",
        })

    # 3. 退货率 (explicit 退货率/退款率, or computed from 退款额 ÷ 正向销售金额)
    m_ret_rate = re.search(r"(退货率|退款率)[^\d]{0,10}([\d.]+%)", norm_text)
    m_refund = re.search(r"退款(?:金额|额)?[^\d]{0,10}([\d,]+(?:\.\d+)?)\s*(万元|元)", norm_text)
    m_pos = re.search(r"正向销售(?:金额|额)?[^\d]{0,10}([\d,]+(?:\.\d+)?)\s*(万元|元)", norm_text)
    refund_sub = ""
    if m_refund:
        r_num = _parse_number(m_refund.group(1) + m_refund.group(2))
        if r_num is not None:
            rv, ru = _format_wan(r_num)
            refund_sub = f"退款 {rv}{ru}"
    if m_ret_rate:
        metrics.append({
            "label": m_ret_rate.group(1),
            "value": m_ret_rate.group(2).rstrip("%"),
            "unit": "%",
            "sub": refund_sub,
        })
    elif m_refund and m_pos:
        r_num = _parse_number(m_refund.group(1) + m_refund.group(2))
        p_num = _parse_number(m_pos.group(1) + m_pos.group(2))
        if r_num is not None and p_num and p_num > 0:
            rate_pct = f"{(r_num / p_num) * 100:.2f}"
            metrics.append({
                "label": "退货率（金额）",
                "value": rate_pct,
                "unit": "%",
                "sub": refund_sub,
            })

    # 4. 大毛利率 (with order count / ASP as harmonious secondary caption)
    m_gm = re.search(r"大毛利率[^\d]{0,10}([\d.]+%)", norm_text)
    m_ord = re.search(r"订单数[^\d]{0,10}([\d,]+)\s*单", norm_text)
    m_asp = re.search(r"件均价[^\d]{0,10}([\d,]+(?:\.\d+)?)\s*元", norm_text)
    gm_sub_parts = []
    if m_ord:
        gm_sub_parts.append(f"{m_ord.group(1)}单")
    if m_asp:
        gm_sub_parts.append(f"件均 {m_asp.group(1)}元")
    if m_gm:
        metrics.append({
            "label": "大毛利率",
            "value": m_gm.group(1).rstrip("%"),
            "unit": "%",
            "sub": " · ".join(gm_sub_parts),
        })

    m_src = re.search(r"(?:数据源|来源)[：:]\s*([^）)\n]{2,80})", norm_text)
    source = m_src.group(1).strip() if m_src else "智能管理系统"
    m_date = re.search(r"截止\s*(20\d\d-\d\d-\d\d)|\b(20\d\d-\d\d-\d\d)\b", norm_text)
    as_of = (m_date.group(1) or m_date.group(2)) if m_date else ""

    # Build concise factual executive summary lines strictly from numbers present in raw_text
    summary_lines: list[str] = []
    if metrics:
        s1 = f"本期{metrics[0]['label']} **{metrics[0]['value']}{metrics[0]['unit']}**"
        sub_kpis = [f"{m_k['label']} **{m_k['value']}{m_k['unit']}**" for m_k in metrics[1:]]
        if sub_kpis:
            s1 += "（" + "，".join(sub_kpis) + "）"
        cmp_parts = [p for p in (yoy_str, mom_str) if p]
        if cmp_parts:
            s1 += "，" + "，".join(cmp_parts)
        summary_lines.append(s1 + "。")
    if len(points) >= 2:
        p0, p1 = points[0], points[1]
        pct0 = _parse_number(p0.get("extra")) if "%" in str(p0.get("extra", "")) else None
        pct1 = _parse_number(p1.get("extra")) if "%" in str(p1.get("extra", "")) else None
        if pct0 is not None and pct1 is not None:
            summary_lines.append(
                f"核心结构：{p0['label']}（{p0['extra']}）与 {p1['label']}（{p1['extra']}）合计占比 **{pct0 + pct1:.1f}%**，为主要基本盘。"
            )
    elif m_ord or m_pos:
        parts_s2 = []
        if m_pos:
            pn = _parse_number(m_pos.group(1) + m_pos.group(2))
            if pn is not None:
                pv, pu = _format_wan(pn)
                parts_s2.append(f"正向销售 {pv}{pu}")
        if refund_sub:
            parts_s2.append(refund_sub)
        if m_ord:
            parts_s2.append(f"订单 {m_ord.group(1)} 单")
        if m_asp:
            parts_s2.append(f"件均价 {m_asp.group(1)} 元")
        if parts_s2:
            summary_lines.append("经营明细：" + "，".join(parts_s2) + "。")
    for raw_ln in norm_text.splitlines():
        st = raw_ln.strip()
        if re.match(r"^(?:单店最高|最高单店|重点关注|建议|总结|核心结论)", st):
            clean_st = re.sub(r"需要看.{0,24}(?:继续问|下钻).*$", "", st).strip()
            if clean_st:
                summary_lines.append(clean_st)
                break

    out: dict[str, Any] = {
        "metrics": metrics[:4],
        "summary": summary_lines[:3],
        "source": source,
        "asOf": as_of,
        "headline": title,
    }
    if len(points) >= 2:
        out["chart"] = {
            "type": "rank",
            "title": re.sub(r"[（(][^）)]+[）)]", "", val_hdr).strip() + "分布",
            "unit": unit,
            "points": points,
        }
    if table_obj:
        out["table"] = table_obj
    return out


def _point_label(p: dict[str, Any]) -> str:
    for key in ("label", "name", "platform", "shop", "shopName", "category", "channel", "title", "date", "key", "dimension"):
        val = p.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:18]
    return ""


def _point_value(p: dict[str, Any]) -> float | None:
    for key in ("value", "amount", "netSales", "sales", "gmv", "count", "val"):
        if key in p and p[key] is not None:
            num = _parse_number(p[key])
            if num is not None:
                return num
    return None


def _point_extra(p: dict[str, Any]) -> str:
    for key in ("extra", "share", "ratio", "percent", "change"):
        val = p.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if key in ("share", "ratio", "percent") and 0 < abs(val) < 1.0:
                return f"{val * 100:.1f}%"
            return f"{val:g}%"
        s = str(val).strip()
        if s:
            if key in ("share", "ratio") and re.fullmatch(r"0?\.\d+", s):
                return f"{float(s) * 100:.1f}%"
            return s
    return ""


def _normalize_metric_value(label: str, raw_val: Any, unit_s: str, raw_text: str = "") -> tuple[str, str]:
    if raw_val is None:
        return "-", unit_s
    s_raw = str(raw_val).strip().replace("−", "-")
    if not s_raw:
        return "-", unit_s
    # Extract embedded trailing unit if unit_s is empty
    if not unit_s:
        m_u = re.match(r"^([+-]?[\d,]+(?:\.\d+)?)\s*(万元|亿元|元|%|单|件|笔|pp)$", s_raw)
        if m_u:
            s_raw, unit_s = m_u.group(1), m_u.group(2)
    is_rate = (unit_s == "%") or any(k in label for k in ("率", "占比", "比重"))
    is_money = (unit_s in ("元", "¥", "￥")) or (
        not unit_s and any(k in label for k in ("额", "毛利", "成本", "销售", "GMV", "退款", "收入", "花费"))
    )
    num = _parse_number(s_raw)
    if num is None:
        return s_raw, unit_s

    if is_rate:
        unit_out = "%"
        # Detect decimal ratio passed by LLM (e.g. 0.0915 -> 9.15%, 0.476 -> 47.60%)
        if 0 < abs(num) < 1.0 and "%" not in str(raw_val):
            scaled = num * 100.0
            dec_part = s_raw.split(".", 1)[1] if "." in s_raw else ""
            raw_explicit = bool(raw_text and re.search(rf"(?<!\d){re.escape(s_raw)}\s*%", raw_text))
            scaled_seen = bool(
                raw_text
                and (f"{scaled:.1f}%" in raw_text or f"{scaled:.2f}%" in raw_text)
            )
            if not raw_explicit and (scaled_seen or abs(num) >= 0.01 or len(dec_part) >= 3):
                return f"{scaled:.2f}", unit_out
        return f"{num:.2f}", unit_out

    if is_money and unit_s in ("元", "¥", "￥", ""):
        if abs(num) >= 10000:
            return f"{num / 10000:,.2f}", "万元"
        return f"{num:,.2f}", "元"

    if unit_s == "万元":
        return f"{num:,.2f}", "万元"
    if abs(num - round(num)) < 1e-6:
        return f"{int(round(num)):,}", unit_s
    return f"{num:,.2f}", unit_s


def _normalize_delta_value(prefix: str, raw_delta: Any, *, is_rate_metric: bool) -> str:
    if raw_delta is None:
        return ""
    if isinstance(raw_delta, (int, float)) and not isinstance(raw_delta, bool):
        v = float(raw_delta)
        if abs(v) < 1e-9:
            return f"{prefix} 0.0%"
        sign = "+" if v > 0 else ""
        if is_rate_metric and abs(v) < 1.0:
            return f"{prefix} {sign}{v * 100:.2f}pp"
        if abs(v) < 10.0:
            return f"{prefix} {sign}{v * 100:.1f}%"
        return f"{prefix} {sign}{v:.1f}%"

    s = str(raw_delta).strip().replace("−", "-")
    if not s:
        return ""
    # Handle bare numeric string like "0.2043", "-0.0121", "0.004", "-0.044"
    m_bare = re.fullmatch(r"(?:同比|环比)?\s*([+-]?\d+(?:\.\d+)?)", s)
    if m_bare:
        v = float(m_bare.group(1))
        if abs(v) < 1e-9:
            return f"{prefix} 0.0%"
        sign = "+" if v > 0 else ""
        if is_rate_metric and abs(v) < 1.0:
            return f"{prefix} {sign}{v * 100:.2f}pp"
        if abs(v) < 10.0:
            return f"{prefix} {sign}{v * 100:.1f}%"
        return f"{prefix} {sign}{v:.1f}%"

    # Already formatted string (e.g. "+20.4%", "同比 +0.40pp", "-1.2%")
    if prefix not in s and "同比" not in s and "环比" not in s:
        if re.match(r"^\d", s):
            s = "+" + s
        return f"{prefix} {s}"
    return s


def _analysis_has_chart(analysis: dict[str, Any] | None) -> bool:
    """True when the reply warrants an executive visual briefing card (chart >= 2 pts OR >= 2 structured KPIs)."""
    if not isinstance(analysis, dict):
        return False
    chart = analysis.get("chart")
    if isinstance(chart, dict):
        pts = chart.get("points")
        if isinstance(pts, list):
            valid = [p for p in pts if isinstance(p, dict) and _point_value(p) is not None]
            if len(valid) >= 2:
                return True
    metrics = analysis.get("metrics")
    if isinstance(metrics, list):
        valid_m = [m for m in metrics if isinstance(m, dict) and m.get("label") and m.get("value") not in (None, "")]
        if len(valid_m) >= 2:
            return True
    return False


def format_executive_markdown(raw_reply: str) -> dict[str, Any]:
    """Convert raw assistant reply into executive DingTalk Markdown + optional chart spec."""
    validated = validate_text(raw_reply, "回复", 48000)
    body_no_fence, analysis = _extract_analysis_fence(validated)
    safe = _sanitize_untrusted_text(body_no_fence)
    raw_lines = safe.split("\n")
    lines, fallback_table = _convert_pipe_tables(raw_lines)

    formatted_lines: list[str] = []
    headline_title = "志高助手经营汇报"
    headline_done = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if formatted_lines and formatted_lines[-1] != "":
                formatted_lines.append("")
            continue

        # Detect footnote / data-source line
        if re.match(r"^(?:数据源|来源|口径说明|口径|注|备注|统计口径)[：:]", stripped):
            formatted_lines.append(f'> <font color="{_COLOR_MUTED}">📎 {stripped}</font>')
            continue

        # First non-empty line -> Executive Title Banner
        if not headline_done:
            headline_done = True
            clean_h = re.sub(r"^#{1,4}\s+", "", stripped)
            clean_h = clean_h.replace("**", "").rstrip("。.！! ").strip()
            # Separate trailing parenthetical note if present on headline
            m_paren = re.match(r"^(.+?)\s*[（(]([^）)]{2,40})[）)]\s*$", clean_h)
            main_t = clean_h
            sub_note = ""
            if m_paren and len(m_paren.group(1)) >= 8:
                main_t = m_paren.group(1).strip()
                sub_note = m_paren.group(2).strip()
            headline_title = main_t[:80]
            icon = _pick_headline_icon(main_t)
            formatted_lines.append(f'### <font color="{_COLOR_NAVY}">{icon}{main_t}</font>')
            if sub_note:
                formatted_lines.append(f'> <font color="{_COLOR_MUTED}">{sub_note}</font>')
            continue

        # Section headers: `## ...`, `### ...`, `#### ...`, or standalone `**核心数据**` (with optional note)
        m_md_h = re.match(r"^#{1,4}\s+(.+)$", stripped)
        m_bold_h = re.match(r"^\*\*([^*]{2,26})\*\*(?:\s*[（(]([^）)]{2,80})[）)])?[:：]?\s*$", stripped)
        if m_md_h or m_bold_h:
            if m_md_h:
                sec_title = m_md_h.group(1).strip()
                sec_note = ""
            else:
                sec_title = m_bold_h.group(1).strip()
                sec_note = (m_bold_h.group(2) or "").strip()
            sec_icon = _pick_section_icon(sec_title)
            if formatted_lines and formatted_lines[-1] != "---":
                formatted_lines.append("")
                formatted_lines.append("---")
            formatted_lines.append(f'#### <font color="{_COLOR_SECTION}">{sec_icon}{sec_title}</font>')
            if sec_note:
                formatted_lines.append(f'> <font color="{_COLOR_MUTED}">{sec_note}</font>')
            continue

        # Pending confirmation header block from dingtalk.py
        if stripped.startswith("【待确认动作"):
            formatted_lines.append("")
            formatted_lines.append("---")
            formatted_lines.append(f'#### <font color="{_COLOR_NAVY}">🔐 {stripped.strip("【】")}</font>')
            continue

        # Blockquote line
        if stripped.startswith("> "):
            inner = _colorize_inline(stripped[2:].strip())
            formatted_lines.append(f"> {inner}")
            continue

        # Bullet or numbered list
        if re.match(r"^[-*•]\s+", stripped):
            item_body = re.sub(r"^[-*•]\s+", "", stripped)
            formatted_lines.append("- " + _colorize_inline(item_body))
            continue

        if re.match(r"^\d+[.、]\s+", stripped):
            formatted_lines.append(_colorize_inline(stripped))
            continue

        # Regular paragraph (highlight bottom-line takeaway nicely)
        formatted_lines.append(_colorize_inline(stripped))

    if analysis is None:
        inferred_table = fallback_table or _extract_bullet_breakdown(raw_lines)
        candidate = _build_fallback_analysis(headline_title, body_no_fence, inferred_table)
        if _analysis_has_chart(candidate):
            analysis = candidate
    else:
        inferred_table = fallback_table or _extract_bullet_breakdown(raw_lines)
        if inferred_table is not None and "table" not in analysis:
            analysis["table"] = {
                "headers": inferred_table["headers"][:6],
                "rows": [r[:6] for r in inferred_table["rows"][:10]],
            }
        # Preserve raw body text reference for accurate ratio-vs-percent disambiguation
        analysis["_rawText"] = body_no_fence
        # Auto-enrich generic source/asOf from reply prose when model omitted them
        if not analysis.get("asOf"):
            m_d = re.search(r"截止\s*(20\d\d-\d\d-\d\d)|\b(20\d\d-\d\d-\d\d)\b", body_no_fence)
            if m_d:
                analysis["asOf"] = m_d.group(1) or m_d.group(2)
        if not analysis.get("source") or str(analysis.get("source")).strip() in {"智能管理系统", "运营管理系统"}:
            m_s = re.search(r"(?:数据源|来源)[：:]\s*([^）)\n]{2,60})", body_no_fence)
            if m_s:
                analysis["source"] = m_s.group(1).strip()

    # Also ensure the DingTalk Markdown message text itself opens with 「📝 核心总结」
    # right below the headline whenever summary takeaways exist and aren't already a section.
    if isinstance(analysis, dict):
        raw_sum = analysis.get("summary")
        sum_lines = (
            [str(x).strip() for x in raw_sum if str(x).strip()][:3]
            if isinstance(raw_sum, list)
            else [ln.strip() for ln in str(raw_sum or "").splitlines() if ln.strip()][:3]
        )
        if sum_lines and not re.search(r"(?:核心总结|核心结论|文字总结)", "\n".join(formatted_lines)):
            sum_block = [
                "",
                "---",
                f'#### <font color="{_COLOR_SECTION}">📝 核心总结</font>',
                *["- " + _colorize_inline(ln) for ln in sum_lines],
            ]
            # Insert right after headline (and optional headline sub-note quote)
            insert_at = 1
            if len(formatted_lines) > 1 and formatted_lines[1].startswith("> "):
                insert_at = 2
            formatted_lines = formatted_lines[:insert_at] + sum_block + formatted_lines[insert_at:]

    markdown_text = "\n".join(formatted_lines).strip()

    # Keep safely within DingTalk sampleMarkdown limits (5000 chars / 20KB, reserve ~400 bytes for image tag)
    if len(markdown_text) > 4200 or len(markdown_text.encode("utf-8")) > 16000:
        clipped = markdown_text[:3900]
        while len(clipped.encode("utf-8")) > 15200:
            clipped = clipped[:-100]
        # Avoid cutting inside an open <font ...> tag
        last_open = clipped.rfind("<font")
        last_close = clipped.rfind("</font>")
        if last_open > last_close:
            clipped = clipped[:last_open]
        markdown_text = clipped.rstrip() + f'\n\n> <font color="{_COLOR_MUTED}">（汇报内容较长已精简，如需细分明细可继续提问）</font>'

    concise_markdown = ""
    if _analysis_has_chart(analysis):
        raw_sum = analysis.get("summary") if isinstance(analysis, dict) else None
        sum_lines = (
            [str(x).strip() for x in raw_sum if str(x).strip()][:3]
            if isinstance(raw_sum, list)
            else [ln.strip() for ln in str(raw_sum or "").splitlines() if ln.strip()][:3]
        )
        # If model provided ```analysis without explicit `summary`, take up to 3 concise body bullets
        if not sum_lines:
            for fl in formatted_lines[1:]:
                st = fl.strip()
                if st.startswith("- ") and len(st) <= 180:
                    sum_lines.append(st[2:])
                if len(sum_lines) >= 3:
                    break
        icon = _pick_headline_icon(headline_title)
        c_lines = [f'### <font color="{_COLOR_NAVY}">{icon}{headline_title}</font>']
        if sum_lines:
            c_lines.append("")
            c_lines.append(f'#### <font color="{_COLOR_SECTION}">📝 核心总结</font>')
            for ln in sum_lines:
                c_lines.append("- " + (_colorize_inline(ln) if "<font" not in ln else ln))
        src = str(analysis.get("source") or "智能管理系统")
        as_of = str(analysis.get("asOf") or "")
        meta_txt = f"数据源：{src}" + (f" · 截止 {as_of}" if as_of and as_of not in src else "")
        c_lines.append("")
        c_lines.append(f'> <font color="{_COLOR_MUTED}">📎 {meta_txt}（完整分布与明细见下方快报图）</font>')
        # Preserve any pending confirmation code block so L1 admin never misses `确认 XXXX`
        pending_idx = next((idx for idx, fl in enumerate(formatted_lines) if "待确认动作" in fl), None)
        if pending_idx is not None:
            c_lines.append("")
            c_lines.append("---")
            c_lines.extend(formatted_lines[pending_idx:])
        concise_markdown = "\n".join(c_lines).strip()

    return {
        "title": headline_title,
        "markdown": markdown_text,
        "conciseMarkdown": concise_markdown or markdown_text,
        "analysis": analysis if _analysis_has_chart(analysis) else None,
        "hasChart": _analysis_has_chart(analysis),
    }


def _fmt_num(val: float, unit: str = "") -> str:
    if abs(val) >= 10000 and unit in ("元", ""):
        return f"{val / 10000:,.2f}万"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}{unit}"
    return f"{val:,.2f}{unit}"


def _build_svg_rank_chart(points: list[dict[str, Any]], unit: str) -> str:
    items = []
    for idx_p, p in enumerate(points[:10], start=1):
        if not isinstance(p, dict):
            continue
        v = _point_value(p)
        if v is not None:
            lbl = _point_label(p) or f"项目{idx_p}"
            items.append((lbl, v, _point_extra(p)))
    if not items:
        return ""
    max_v = max((abs(v) for _, v, _ in items), default=1.0) or 1.0
    row_h = 38
    top_pad = 10
    height = top_pad + len(items) * row_h + 12
    max_lbl_len = max((len(lbl) for lbl, _, _ in items), default=4)
    label_x = min(176, max(82, max_lbl_len * 15 + 22))
    bar_x = label_x + 14
    bar_max_w = 880 - bar_x - 190
    rows_svg = []
    palette = ["#396149", "#2d8a7e", "#4d8c6e", "#6fa589", "#8fbca4", "#a9c8b7", "#a9c8b7", "#a9c8b7", "#a9c8b7", "#a9c8b7"]
    for idx, (lbl, val, extra) in enumerate(items):
        y = top_pad + idx * row_h
        w = max(8.0, (max(val, 0.0) / max_v) * bar_max_w)
        fill = palette[idx % len(palette)]
        val_txt = _fmt_num(val, unit)
        suffix = f" ({extra})" if extra else ""
        rows_svg.append(
            f'<text x="{label_x}" y="{y + 21}" text-anchor="end" font-size="14" font-weight="600" fill="#1b3127">{html_lib.escape(lbl)}</text>'
            f'<rect x="{bar_x}" y="{y + 6}" width="{bar_max_w}" height="22" rx="6" fill="#f4f8f6"/>'
            f'<rect x="{bar_x}" y="{y + 6}" width="{w:.1f}" height="22" rx="6" fill="{fill}"/>'
            f'<text x="{bar_x + w + 10:.1f}" y="{y + 21}" font-size="13.5" font-weight="700" fill="#162920">{html_lib.escape(val_txt + suffix)}</text>'
        )
    return f'<svg viewBox="0 0 880 {height}" width="100%" height="{height}" xmlns="http://www.w3.org/2000/svg">{"".join(rows_svg)}</svg>'


def _build_svg_trend_chart(points: list[dict[str, Any]], unit: str) -> str:
    items = []
    for idx_p, p in enumerate(points[:31], start=1):
        if not isinstance(p, dict):
            continue
        v = _point_value(p)
        if v is not None:
            prev = _parse_number(p.get("previous"))
            items.append(((_point_label(p) or f"D{idx_p}")[:12], v, prev))
    if len(items) < 2:
        return ""
    w_total, h_total = 880, 260
    pad_l, pad_r, pad_t, pad_b = 72, 28, 26, 44
    plot_w = w_total - pad_l - pad_r
    plot_h = h_total - pad_t - pad_b
    all_vals = [v for _, v, _ in items] + [pr for _, _, pr in items if pr is not None]
    min_v = min(0.0, min(all_vals))
    max_v = max(all_vals) * 1.12 or 1.0
    span = (max_v - min_v) or 1.0

    def xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (idx / max(len(items) - 1, 1)) * plot_w
        y = pad_t + plot_h - ((val - min_v) / span) * plot_h
        return x, y

    grid = []
    for step in range(5):
        gv = min_v + (span * step / 4)
        gy = pad_t + plot_h - (step / 4) * plot_h
        grid.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w_total - pad_r}" y2="{gy:.1f}" stroke="#dae7df" stroke-dasharray="4 4"/>'
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" font-size="11.5" fill="#667c75">{html_lib.escape(_fmt_num(gv, unit))}</text>'
        )

    cur_pts = [xy(i, v) for i, (_, v, _) in enumerate(items)]
    cur_path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(cur_pts))
    area_path = f"{cur_path} L{cur_pts[-1][0]:.1f},{pad_t + plot_h:.1f} L{cur_pts[0][0]:.1f},{pad_t + plot_h:.1f} Z"

    prev_svg = ""
    prev_coords = [xy(i, pr) for i, (_, _, pr) in enumerate(items) if pr is not None]
    if len(prev_coords) >= 2:
        p_path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(prev_coords))
        prev_svg = f'<path d="{p_path}" fill="none" stroke="#8aa798" stroke-width="2" stroke-dasharray="6 4"/>'

    dots = []
    step_lbl = max(1, len(items) // 8)
    for i, ((lbl, val, _), (x, y)) in enumerate(zip(items, cur_pts)):
        dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="#147363" stroke="#FFFFFF" stroke-width="2"/>')
        if len(items) <= 10 or i % step_lbl == 0 or i == len(items) - 1:
            dots.append(f'<text x="{x:.1f}" y="{h_total - 14}" text-anchor="middle" font-size="11.5" fill="#41574e">{html_lib.escape(lbl)}</text>')
        if len(items) <= 8:
            dots.append(f'<text x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle" font-size="11.5" font-weight="600" fill="#162920">{html_lib.escape(_fmt_num(val, unit))}</text>')

    return (
        f'<svg viewBox="0 0 {w_total} {h_total}" width="100%" height="{h_total}" xmlns="http://www.w3.org/2000/svg">'
        f'<defs><linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="#147363" stop-opacity="0.22"/><stop offset="100%" stop-color="#147363" stop-opacity="0.02"/>'
        f'</linearGradient></defs>'
        f'{"".join(grid)}'
        f'<path d="{area_path}" fill="url(#areaGrad)"/>'
        f'{prev_svg}'
        f'<path d="{cur_path}" fill="none" stroke="#147363" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
        f'{"".join(dots)}'
        f'</svg>'
    )


def build_executive_card_html(title: str, analysis: dict[str, Any]) -> tuple[str, int]:
    """Build standalone executive briefing card HTML + estimated pixel height."""
    metrics = analysis.get("metrics") if isinstance(analysis.get("metrics"), list) else []
    chart = analysis.get("chart") if isinstance(analysis.get("chart"), dict) else {}
    points = chart.get("points") if isinstance(chart.get("points"), list) else []
    chart_type = str(chart.get("type") or "rank").lower()
    chart_title = str(chart.get("title") or "核心数据拆解")
    unit = str(chart.get("unit") or "")
    source = str(analysis.get("source") or "智能管理系统")
    as_of = str(analysis.get("asOf") or "")
    table = analysis.get("table") if isinstance(analysis.get("table"), dict) else None

    raw_text_ctx = str(analysis.get("_rawText") or "")

    def _delta_pill(text_val: str) -> str:
        t = text_val.strip()
        if not t:
            return ""
        is_up = "+" in t or "增长" in t or "上升" in t or "提升" in t
        is_down = "-" in t or "下降" in t or "下滑" in t or "微降" in t
        cls = "cx-change up" if is_up else "cx-change down" if is_down else "cx-change"
        m_pre = re.match(r"^(同比|环比|变化)\s*(.+)$", t)
        if m_pre:
            pre = html_lib.escape(m_pre.group(1))
            rest = m_pre.group(2).strip()
            arrow = "↑ " if is_up and "↑" not in rest else "↓ " if is_down and "↓" not in rest else ""
            return f'<span class="{cls}"><em>{pre}</em><b>{arrow}{html_lib.escape(rest)}</b></span>'
        return f'<span class="{cls}"><b>{html_lib.escape(t)}</b></span>'

    metric_cards = []
    for idx_m, m_item in enumerate(metrics[:4]):
        if not isinstance(m_item, dict):
            continue
        raw_lbl = str(m_item.get("label") or "")
        lbl = html_lib.escape(raw_lbl)
        accent_color, accent_tint = _metric_accent(raw_lbl, idx_m)
        unit_s = str(m_item.get("unit") or "").strip()
        is_rate_m = (unit_s == "%") or any(k in raw_lbl for k in ("率", "占比", "比重"))
        norm_v, norm_u = _normalize_metric_value(raw_lbl, m_item.get("value"), unit_s, raw_text_ctx)
        unit_html = f'<span class="kpi-unit">{html_lib.escape(norm_u)}</span>' if norm_u else ""
        val_html = f"{html_lib.escape(norm_v)}{unit_html}"

        yoy_s = _normalize_delta_value("同比", m_item.get("yoy"), is_rate_metric=is_rate_m)
        mom_s = _normalize_delta_value("环比", m_item.get("mom"), is_rate_metric=is_rate_m)
        chg_raw = m_item.get("change")
        sub_s = str(m_item.get("sub") or "").strip()

        deltas = []
        if yoy_s:
            deltas.append(_delta_pill(yoy_s))
        if mom_s:
            deltas.append(_delta_pill(mom_s))
        if not deltas and chg_raw not in (None, ""):
            if isinstance(chg_raw, (int, float)):
                deltas.append(_delta_pill(_normalize_delta_value("同比", chg_raw, is_rate_metric=is_rate_m)))
            else:
                for part in re.split(r"[·/|｜,，]+", str(chg_raw)):
                    if part.strip():
                        p_norm = _normalize_delta_value("变化", part.strip(), is_rate_metric=is_rate_m)
                        deltas.append(_delta_pill(p_norm))

        if deltas:
            footer_html = f'<div class="kpi-sub-bar">{"".join(deltas)}</div>'
        elif sub_s:
            footer_html = f'<div class="kpi-sub-bar"><span class="kpi-sub-note">{html_lib.escape(sub_s)}</span></div>'
        else:
            footer_html = '<div class="kpi-sub-bar"><span class="kpi-sub-note">&nbsp;</span></div>'

        metric_cards.append(
            f'<div class="kpi-card" style="--cx-accent:{accent_color};--cx-accent-tint:{accent_tint};">'
            f'<div class="kpi-head"><i class="kpi-dot"></i><div class="kpi-lbl">{lbl}</div></div>'
            f'<div class="kpi-val">{val_html}</div>'
            f'{footer_html}'
            f'</div>'
        )

    summary_raw = analysis.get("summary")
    summary_items: list[str] = []
    if isinstance(summary_raw, list):
        summary_items = [str(x).strip() for x in summary_raw if str(x).strip()][:3]
    elif isinstance(summary_raw, str) and summary_raw.strip():
        summary_items = [ln.strip() for ln in summary_raw.splitlines() if ln.strip()][:3]

    summary_html = ""
    if summary_items:
        def _style_summary_line(s: str) -> str:
            esc = html_lib.escape(s.replace("**", "").replace("−", "-"))
            esc = re.sub(
                r"(同比\s*\+[\d.]+(?:%|pp)|环比\s*\+[\d.]+(?:%|pp)|(?:同比|环比)?(?:增长|提升|上升|增)\s*[\d.]+(?:%|pp))",
                r'<strong class="txt-up">\1</strong>',
                esc,
            )
            esc = re.sub(
                r"(同比\s*-[\d.]+(?:%|pp)|环比\s*-[\d.]+(?:%|pp)|(?:同比|环比)?(?:微降|微跌|下降|下滑|减少)\s*[\d.]+(?:%|pp))",
                r'<strong class="txt-down">\1</strong>',
                esc,
            )
            return f"<li>{esc}</li>"

        lis = "".join(_style_summary_line(item) for item in summary_items)
        summary_html = f'<div class="summary-box"><div class="summary-title">核心结论总结</div><ul>{lis}</ul></div>'

    svg_html = _build_svg_trend_chart(points, unit) if chart_type == "trend" else _build_svg_rank_chart(points, unit)

    table_html = ""
    table_rows_count = 0
    if table and isinstance(table.get("headers"), list) and isinstance(table.get("rows"), list) and table["rows"]:
        table_rows_count = min(len(table["rows"]), 10)
        ths = "".join(f"<th>{html_lib.escape(str(h))}</th>" for h in table["headers"][:6])
        trs = []
        for r in table["rows"][:10]:
            tds = []
            for idx, cell in enumerate(r[:6]):
                cls = ' class="num"' if idx > 0 else ' class="lbl"'
                tds.append(f"<td{cls}>{html_lib.escape(str(cell))}</td>")
            trs.append(f"<tr>{''.join(tds)}</tr>")
        table_html = f'<div class="section-title">明细数据</div><table><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table>'

    # Calculate exact snug window height so screenshot has zero excessive blank space
    est_h = 115  # header + outer padding
    if metric_cards:
        est_h += 132
    if summary_items:
        est_h += 56 + len(summary_items) * 26
    if svg_html:
        est_h += 60 + (268 if chart_type == "trend" else (22 + min(len(points), 10) * 38))
    if table_rows_count:
        est_h += 76 + table_rows_count * 36
    est_h += 62  # footer
    est_h = max(380, min(est_h, 1750))

    meta_line = f"数据来源：{source}" + (f" · 截止 {as_of}" if as_of and as_of not in source else "")
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  font-family: "SF Pro Display", "PingFang SC", -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif;
  background: #f4f8f6;
  color: #162920;
  width: 960px;
  padding: 20px;
}}
.card {{
  background: #ffffff;
  border-radius: 16px;
  overflow: hidden;
  box-shadow: 0 6px 24px rgba(22, 49, 36, 0.07);
  border: 1px solid #dae7df;
}}
.header {{
  background: linear-gradient(135deg, #1b3127 0%, #2a4f3d 56%, #396149 100%);
  color: #ffffff;
  padding: 20px 26px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
}}
.header h1 {{ font-size: 19.5px; font-weight: 700; letter-spacing: 0.2px; line-height: 1.38; }}
.header .sub {{ font-size: 12.5px; color: #cde0d6; margin-top: 5px; }}
.badge {{
  background: rgba(255, 255, 255, 0.14);
  border: 1px solid rgba(255, 255, 255, 0.26);
  color: #f4f8f6;
  font-size: 12px;
  font-weight: 600;
  padding: 5px 12px;
  border-radius: 999px;
  white-space: nowrap;
  flex-shrink: 0;
}}
.body {{ padding: 20px 26px 16px; }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat({max(1, min(len(metric_cards), 4))}, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}}
.kpi-card {{
  position: relative;
  overflow: hidden;
  background: linear-gradient(180deg, var(--cx-accent-tint, rgba(57, 97, 73, 0.06)) 0%, #ffffff 44%);
  border: 1px solid #e2ebe6;
  border-radius: 13px;
  padding: 15px 15px 12px;
  box-shadow: 0 2px 8px rgba(22, 49, 36, 0.035);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}}
.kpi-card::before {{
  content: "";
  position: absolute;
  top: 0; left: 0; right: 0;
  height: 3px;
  background: var(--cx-accent, #396149);
  opacity: 0.92;
}}
.kpi-head {{ display: flex; align-items: center; gap: 7px; }}
.kpi-dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--cx-accent, #396149); flex-shrink: 0; }}
.kpi-lbl {{ font-size: 13px; color: #41574e; font-weight: 600; }}
.kpi-val {{ font-size: 25px; font-weight: 700; color: #162920; margin: 10px 0 11px; line-height: 1.12; letter-spacing: -0.025em; font-variant-numeric: tabular-nums; display: flex; align-items: baseline; gap: 3px; }}
.kpi-unit {{ font-size: 13px; font-weight: 500; color: #72867d; letter-spacing: 0; }}
.kpi-sub-bar {{
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin: 0 -15px -12px;
  padding: 8px 15px;
  background: #f8fbf9;
  border-top: 1px solid #ecf2ee;
}}
.cx-change {{ display: inline-flex; align-items: baseline; gap: 3px; font-size: 11.5px; white-space: nowrap; font-variant-numeric: tabular-nums; }}
.cx-change em {{ font-style: normal; color: #7d9088; font-weight: 400; font-size: 11px; }}
.cx-change b {{ font-weight: 600; color: #41574e; }}
.cx-change.up, .cx-change.up b {{ color: #c43424; }}
.cx-change.down, .cx-change.down b {{ color: #0a7b58; }}
.kpi-sub-note {{ font-size: 11.5px; color: #667c75; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.summary-box {{
  background: #f4f8f6;
  border: 1px solid #dae7df;
  border-left: 4px solid #147363;
  border-radius: 10px;
  padding: 12px 16px;
  margin-bottom: 18px;
}}
.summary-title {{
  font-size: 13px;
  font-weight: 700;
  color: #1b3127;
  margin-bottom: 6px;
  letter-spacing: 0.3px;
}}
.summary-box ul {{
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  color: #263d33;
  line-height: 1.65;
}}
.summary-box li {{ margin-bottom: 2px; }}
.summary-box li:last-child {{ margin-bottom: 0; }}
.txt-up {{ color: #c43424; font-weight: 700; }}
.txt-down {{ color: #0a7b58; font-weight: 700; }}
.section-title {{
  font-size: 14.5px;
  font-weight: 700;
  color: #1b3127;
  margin: 4px 0 10px;
  padding-left: 10px;
  border-left: 4px solid #396149;
}}
.chart-box {{ margin-bottom: 14px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; border: 1px solid #dae7df; border-radius: 10px; overflow: hidden; }}
th {{ background: #f4f8f6; color: #41574e; font-weight: 650; padding: 9px 11px; text-align: right; border-bottom: 1px solid #dae7df; }}
th:first-child {{ text-align: left; }}
td {{ padding: 8.5px 11px; border-bottom: 1px solid #ecf2ee; font-variant-numeric: tabular-nums; }}
td.lbl {{ font-weight: 600; color: #1b3127; text-align: left; }}
td.num {{ text-align: right; color: #263d33; }}
tr:nth-child(even) td {{ background: #f8fbf9; }}
.footer {{
  background: #f8fbf9;
  border-top: 1px solid #e2ebe6;
  padding: 11px 26px;
  font-size: 12px;
  color: #667c75;
  display: flex;
  justify-content: space-between;
}}
</style>
</head>
<body>
<div class="card">
  <div class="header">
    <div>
      <h1>{html_lib.escape(title)}</h1>
      <div class="sub">{html_lib.escape(meta_line)}</div>
    </div>
    <div class="badge">志高助手 · 经营快报</div>
  </div>
  <div class="body">
    {f'<div class="kpi-grid">{"".join(metric_cards)}</div>' if metric_cards else ''}
    {summary_html}
    {f'<div class="section-title">{html_lib.escape(chart_title)}</div><div class="chart-box">{svg_html}</div>' if svg_html else ''}
    {table_html}
  </div>
  <div class="footer">
    <span>{html_lib.escape(meta_line)}</span>
    <span>由智能管理系统自动生成 · 仅供内部经营决策</span>
  </div>
</div>
</body>
</html>"""
    return doc, est_h


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _crop_png_bottom_bytes(raw: bytes, bg_rgb: tuple[int, int, int] = (244, 248, 246), pad_px: int = 40) -> bytes:
    """Pure-stdlib exact top-left PNG crop to (width, last_non_bg_row + pad_px). Never clips or offsets."""
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw
    pos = 8
    width = height = bit_depth = color_type = 0
    idats: list[bytes] = []
    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        data = raw[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(data) >= 13:
            width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
        elif ctype == b"IDAT":
            idats.append(data)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6) or width <= 0 or height <= 0:
        return raw
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    try:
        decomp = zlib.decompress(b"".join(idats))
    except zlib.error:
        return raw
    if len(decomp) < height * (stride + 1):
        return raw

    prev = bytearray(stride)
    rows: list[bytes] = []
    offset = 0
    for _ in range(height):
        ftype = decomp[offset]
        offset += 1
        cur = bytearray(decomp[offset : offset + stride])
        offset += stride
        if ftype == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + _paeth(left, up, up_left)) & 0xFF
        rows.append(bytes(cur))
        prev = cur

    br, bg, bb = bg_rgb
    step = max(1, bpp * 6)
    last_y = height - 1
    for y in range(height - 1, -1, -1):
        row = rows[y]
        found = False
        for i in range(0, stride - bpp + 1, step):
            if abs(row[i] - br) > 6 or abs(row[i + 1] - bg) > 6 or abs(row[i + 2] - bb) > 6:
                found = True
                break
        if found:
            last_y = y
            break

    target_h = min(height, max(320, last_y + 1 + pad_px))
    if target_h >= height - 16:
        return raw

    ihdr = struct.pack(">IIBBBBB", width, target_h, 8, color_type, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + rows[y] for y in range(target_h))
    compressed = zlib.compress(raw_scanlines, level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def render_executive_chart_png(title: str, analysis: dict[str, Any] | None) -> bytes | None:
    """Render Retina PNG chart card via Mac Chrome headless with exact bottom auto-crop (zero clipping)."""
    if not _analysis_has_chart(analysis):
        return None
    if not os.path.isfile(MAC_CHROME_BIN) or not os.access(MAC_CHROME_BIN, os.X_OK):
        return None
    html_str, est_h = build_executive_card_html(title, analysis)
    # Render onto a generous tall viewport so wrapped titles/tables NEVER clip,
    # then auto-crop tightly from top-left (0,0) to exact card bottom + 20px margin (40px @ 2x).
    canvas_h = max(est_h + 600, 2200)
    if not _CHROME_RENDER_SEMAPHORE.acquire(timeout=_CHROME_RENDER_ACQUIRE_TIMEOUT_SECONDS):
        return None
    try:
        # A helper process of Chrome may still be writing into the profile when it has exited.
        with tempfile.TemporaryDirectory(prefix="teruisi-dt-chart-", ignore_cleanup_errors=True) as tmpdir:
            html_path = Path(tmpdir) / "card.html"
            png_path = Path(tmpdir) / "card.png"
            html_path.write_text(html_str, encoding="utf-8")
            proc = subprocess.run(
                [
                    MAC_CHROME_BIN,
                    "--headless=new",
                    # Never the user's daily profile. The mock keychain goes only with a throwaway one.
                    f"--user-data-dir={Path(tmpdir) / 'profile'}",
                    "--use-mock-keychain",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--hide-scrollbars",
                    "--force-device-scale-factor=2",
                    f"--window-size=960,{canvas_h}",
                    f"--screenshot={png_path}",
                    html_path.as_uri(),
                ],
                capture_output=True,
                timeout=18,
                check=False,
            )
            if proc.returncode == 0 and png_path.is_file():
                raw = _crop_png_bottom_bytes(png_path.read_bytes(), pad_px=40)
                if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) <= 6 * 1024 * 1024:
                    return raw
    finally:
        _CHROME_RENDER_SEMAPHORE.release()
    return None
