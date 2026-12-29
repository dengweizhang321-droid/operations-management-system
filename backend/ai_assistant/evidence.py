"""Unforgeable server-side #E1..#En evidence minting and live re-authorized evidence lookup.

Security invariants:
- Evidence items are minted exclusively from succeeded tool execution results.
- Viewing or exporting message evidence ALWAYS re-verifies live principal ownership,
  non-expired ephemeral conversation status, scope compatibility against AiConversationScopes,
  and live can_view_cost.
- Cost/margin/profit/break-even/settlement/inventory-value/supplier/purchase-price metrics,
  columns, row-descriptor entries (e.g. columnsSummary), and nested dict/JSON-string payloads
  are stripped completely when can_view_cost is False, aligned with sales.cost_visibility.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from django.utils import timezone
from sales.cost_visibility import is_cost_field_key

from . import models as m
from .document_parser import strip_null_bytes
from .policy import (
    AiError,
    current_principal,
    fields,
    identifier,
    scope_covers,
)

MAX_EVIDENCE_ITEMS = 12
MAX_SAMPLE_ROWS = 10
MAX_SAMPLE_COLS = 30
MAX_CELL_CHARS = 160
MAX_METRICS_PER_ITEM = 16

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_EVIDENCE_ID_RE = re.compile(r"^#?[Ee]([1-9]\d{0,2})$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

_GENERIC_COMPUTE_SUMMARY_KEYS = frozenset({
    "count",
    "sum",
    "mean",
    "min",
    "minRow",
    "minCell",
    "max",
    "maxRow",
    "maxCell",
    "nunique",
    "formulaCellCount",
    "uncachedFormulaCount",
})
_STRUCTURAL_META_KEYS = frozenset({
    "totalRows",
    "totalDataRows",
    "matchedRows",
    "chunkCount",
    "version",
    "pageCount",
    "sheetCount",
    "rowCount",
})

_COST_EN_TOKENS = frozenset({
    "cost",
    "costs",
    "cogs",
    "profit",
    "profits",
    "margin",
    "margins",
    "wholesale",
    "supplier",
    "suppliers",
    "breakeven",
})
_COST_EN_PAIRS = frozenset({
    ("break", "even"),
    ("purchase", "price"),
    ("purchase", "amount"),
    ("purchase", "cost"),
    ("settlement", "price"),
    ("settlement", "amount"),
    ("inventory", "value"),
    ("stock", "value"),
    ("supply", "price"),
    ("supplier", "price"),
    ("factory", "price"),
    ("buying", "price"),
    ("net", "income"),
    ("gross", "margin"),
    ("gross", "profit"),
    ("small", "margin"),
    ("large", "margin"),
    ("unit", "cost"),
})
_COST_ZH_SUBSTRINGS = (
    "成本",
    "毛利",
    "毛利率",
    "大毛利",
    "小毛利",
    "保本",
    "保本roi",
    "保本投产",
    "结算价",
    "结算单价",
    "结算金额",
    "货值",
    "库存货值",
    "库存金额",
    "供应商",
    "供货商",
    "采购价",
    "采购单价",
    "采购额",
    "采购金额",
    "供货价",
    "进价",
    "进货价",
    "出厂价",
    "拿货价",
    "底价",
    "利润",
    "净利",
    "盈亏",
)

_ROW_DESCRIPTOR_KEYS = frozenset({
    "column",
    "field",
    "metric",
    "label",
    "name",
    "key",
    "title",
    "指标",
    "列名",
    "项目",
    "字段",
})

_SOURCE_LABELS = {
    "get_data_freshness": "数据水位核对",
    "get_sales_summary": "销售汇总",
    "get_sales_by_category": "品类销售明细",
    "get_sales_by_product": "商品销售明细",
    "get_sales_by_shop": "店铺销售明细",
    "get_inventory_health": "库存健康",
    "get_inventory_page_data": "库存专题明细",
    "get_netshop_performance": "网店经营表现",
    "get_jd_promotion_diagnostic": "京东推广诊断",
    "get_market_overview": "市场行业概览",
    "get_finance_summary": "财务费用与盈亏",
    "get_customer_service_summary": "客服接待与转化",
    "query_system_dataset": "系统数据集查询",
    "run_pandas_analysis": "隔离容器分析",
    "inspect_chat_attachment": "对话附件深读",
    "search_product_knowledge": "产品知识库检索",
}

_FILTER_ARG_KEYS = (
    "shopName",
    "shop",
    "platform",
    "channel",
    "warehouse",
    "category",
    "brand",
    "sku",
    "skuId",
    "spuId",
    "productCode",
    "dataset",
    "sheet",
    "fileName",
    "action",
)


def is_cost_sensitive_key(name: str) -> bool:
    """Detect English/Chinese cost, margin, profit, break-even, settlement, inventory-value, and supplier keys."""
    if not isinstance(name, str) or not name.strip():
        return False
    bounded = name.replace("\x00", "").strip()[:120]
    if is_cost_field_key(bounded):
        return True
    lowered = bounded.lower()
    for zh in _COST_ZH_SUBSTRINGS:
        if zh in lowered:
            return True
    spaced = _ACRONYM_BOUNDARY_RE.sub(r"\1 \2", bounded)
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", spaced).lower()
    tokens = [t for t in _TOKEN_SPLIT_RE.split(spaced) if t]
    if not tokens:
        return False
    token_set = set(tokens)
    if token_set & _COST_EN_TOKENS:
        return True
    for a, b in _COST_EN_PAIRS:
        if a in token_set and b in token_set:
            return True
    return False


def _clean_str(value: Any, limit: int = MAX_CELL_CHARS) -> str:
    if value is None:
        return ""
    s = str(value).replace("\x00", "")
    return _CONTROL_RE.sub(" ", s).strip()[:limit]


def _clean_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clean_str(value, MAX_CELL_CHARS)
    return _clean_str(json.dumps(strip_null_bytes(value), ensure_ascii=False), MAX_CELL_CHARS)


def _compute_period_days(start_str: str | None, end_str: str | None) -> int | None:
    if not isinstance(start_str, str) or not isinstance(end_str, str):
        return None
    m1 = _ISO_DATE_RE.fullmatch(start_str.strip()[:10])
    m2 = _ISO_DATE_RE.fullmatch(end_str.strip()[:10])
    if not m1 or not m2:
        return None
    try:
        d1 = date(int(m1.group(1)), int(m1.group(2)), int(m1.group(3)))
        d2 = date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
        delta = (d2 - d1).days + 1
        return delta if 1 <= delta <= 3660 else None
    except ValueError:
        return None


def _extract_period(arguments: dict[str, Any], result: dict[str, Any], data: dict[str, Any]) -> dict[str, Any] | None:
    for container in (data.get("period"), result.get("period"), data, result, arguments):
        if not isinstance(container, dict):
            continue
        start = container.get("startDate") or container.get("start_date") or container.get("fromDate")
        end = container.get("endDate") or container.get("end_date") or container.get("toDate")
        if isinstance(start, str) and start.strip() or isinstance(end, str) and end.strip():
            s_val = _clean_str(start, 32) if start else None
            e_val = _clean_str(end, 32) if end else None
            days = container.get("days") if type(container.get("days")) is int else _compute_period_days(s_val, e_val)
            return {"startDate": s_val, "endDate": e_val, "days": days}
    return None


def _extract_metrics(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_pool: dict[str, Any] = {}
    for container_key in ("summary", "totals", "overview", "metrics"):
        sub = data.get(container_key)
        if isinstance(sub, dict):
            for k, v in sub.items():
                if isinstance(k, str) and (v is None or isinstance(v, (int, float, str))):
                    raw_pool[k] = v
                elif isinstance(k, str) and isinstance(v, dict):
                    for mk in ("count", "sum", "mean", "min", "max", "maxCell", "minCell", "nunique"):
                        if mk in v and v[mk] is not None:
                            raw_pool[f"{k}.{mk}"] = v[mk]
    has_column_scoped_metrics = (
        isinstance(data.get("metrics"), dict)
        and any(isinstance(v, dict) for v in data["metrics"].values())
    ) or isinstance(data.get("columnsSummary"), list)
    for k, v in data.items():
        if k in {"items", "rows", "groups", "records", "pagination", "warnings", "columns", "columnsSummary"}:
            continue
        if has_column_scoped_metrics and k in _GENERIC_COMPUTE_SUMMARY_KEYS:
            continue
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
            raw_pool.setdefault(k, v)

    def first_num(*keys: str) -> tuple[str | None, int | float | None]:
        for k in keys:
            v = raw_pool.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return k, v
        return None, None

    sales_k, sales_v = first_num("netSalesCents", "allocatedAmountCents", "netSales", "净销售额", "销售额")
    qty_k, qty_v = first_num("netQuantity", "quantity", "salesQuantity", "净销量", "销量")
    gross_qty_k, gross_qty_v = first_num("grossQuantity", "positiveQuantity", "正向销量")
    refund_qty_k, refund_qty_v = first_num("refundQuantity", "returnQuantity", "退货量")
    gp_k, gp_v = first_num("grossProfitCents", "grossProfit", "毛利额", "大毛利额")
    spend_k, spend_v = first_num("spend", "spendCents", "adSpend", "花费", "推广花费")
    gmv_k, gmv_v = first_num("gmv", "gmvCents", "adGmv", "推广成交", "推广成交额")

    metrics: list[dict[str, Any]] = []
    for key, val in list(raw_pool.items())[:MAX_METRICS_PER_ITEM]:
        if val is None or isinstance(val, bool):
            continue
        clean_key = _clean_str(key, 80)
        entry: dict[str, Any] = {
            "key": clean_key,
            "label": clean_key,
            "value": _clean_scalar(val),
            "isCostSensitive": is_cost_sensitive_key(clean_key),
        }
        kl = clean_key.lower()
        if any(tok in kl for tok in ("grossmargin", "gross_margin", "marginbps", "margin_bps")) or "毛利率" in clean_key:
            entry["isCostSensitive"] = True
            if gp_k and sales_k:
                entry["numeratorLabel"] = gp_k
                entry["numeratorValue"] = gp_v
                entry["denominatorLabel"] = sales_k
                entry["denominatorValue"] = sales_v
                entry["formulaNote"] = "总分子 ÷ 总分母"
        elif any(tok in kl for tok in ("returnrate", "return_rate", "refundrate", "refund_rate")) or "退货率" in clean_key:
            denom_k, denom_v = (gross_qty_k, gross_qty_v) if gross_qty_k else (qty_k, qty_v)
            if refund_qty_k and denom_k:
                entry["numeratorLabel"] = refund_qty_k
                entry["numeratorValue"] = refund_qty_v
                entry["denominatorLabel"] = denom_k
                entry["denominatorValue"] = denom_v
                entry["formulaNote"] = "总分子 ÷ 总分母"
        elif any(tok in kl for tok in ("avgprice", "unitprice", "客单价")) and sales_k and qty_k:
            entry["numeratorLabel"] = sales_k
            entry["numeratorValue"] = sales_v
            entry["denominatorLabel"] = qty_k
            entry["denominatorValue"] = qty_v
            entry["formulaNote"] = "总分子 ÷ 总分母"
        elif kl == "roi" and gmv_k and spend_k:
            entry["numeratorLabel"] = gmv_k
            entry["numeratorValue"] = gmv_v
            entry["denominatorLabel"] = spend_k
            entry["denominatorValue"] = spend_v
            entry["formulaNote"] = "总分子 ÷ 总分母"
        metrics.append(entry)
    return metrics


def _extract_sample_rows(data: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    raw_list: list[Any] = []
    for key in ("items", "rows", "groups", "records", "columnsSummary"):
        candidate = data.get(key)
        if isinstance(candidate, list) and candidate:
            raw_list = candidate
            break
    columns: list[str] = []
    col_seen: set[str] = set()
    sample_rows: list[dict[str, Any]] = []
    for item in raw_list[:MAX_SAMPLE_ROWS]:
        if not isinstance(item, dict):
            continue
        clean_row: dict[str, Any] = {}
        for k, v in list(item.items())[:MAX_SAMPLE_COLS]:
            if not isinstance(k, str):
                continue
            ck = _clean_str(k, 80)
            if not ck:
                continue
            if ck not in col_seen and len(columns) < MAX_SAMPLE_COLS:
                col_seen.add(ck)
                columns.append(ck)
            if ck in col_seen:
                clean_row[ck] = _clean_scalar(v)
        if clean_row:
            sample_rows.append(clean_row)
    return columns, sample_rows


def _is_cost_descriptor_row(row: dict[str, Any]) -> bool:
    """Detect rows like {'column': '货品成本', 'sum': 60000} where cost name lives in a descriptor value."""
    for k, v in row.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if k.strip().lower() in _ROW_DESCRIPTOR_KEYS and is_cost_sensitive_key(v):
            return True
    return False


def _redact_nested_value(value: Any, *, _depth: int = 0) -> tuple[Any, bool]:
    """Recursively strip cost-sensitive keys from nested dicts, lists, and JSON-encoded strings."""
    if _depth > 8:
        return "[已按成本权限脱敏]", True
    if isinstance(value, dict):
        if _is_cost_descriptor_row(value):
            return None, True
        out: dict[str, Any] = {}
        redacted = False
        for k, v in value.items():
            if is_cost_sensitive_key(str(k)):
                redacted = True
                continue
            clean_v, sub_red = _redact_nested_value(v, _depth=_depth + 1)
            if sub_red:
                redacted = True
            out[k] = clean_v
        return out, redacted
    if isinstance(value, list):
        out_list: list[Any] = []
        redacted = False
        for elem in value:
            if isinstance(elem, dict) and _is_cost_descriptor_row(elem):
                redacted = True
                continue
            clean_e, sub_red = _redact_nested_value(elem, _depth=_depth + 1)
            if sub_red:
                redacted = True
            out_list.append(clean_e)
        return out_list, redacted
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped[0] in "{[":
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError, RecursionError):
                # Truncated or malformed JSON-like string containing cost keywords -> redact safely
                window = stripped[:4096]
                window_lower = window.lower()
                if any(zh in window_lower for zh in _COST_ZH_SUBSTRINGS):
                    return "[已按成本权限脱敏]", True
                for cand in re.findall(r'"([^"\\]{1,120})"', window):
                    if is_cost_sensitive_key(cand):
                        return "[已按成本权限脱敏]", True
                for cand in re.findall(r"[A-Za-z_][A-Za-z0-9_\- ]{1,60}", window):
                    if is_cost_sensitive_key(cand):
                        return "[已按成本权限脱敏]", True
                return value, False
            if isinstance(parsed, (dict, list)):
                clean_parsed, sub_red = _redact_nested_value(parsed, _depth=_depth + 1)
                if sub_red:
                    return json.dumps(clean_parsed, ensure_ascii=False, separators=(",", ":")), True
                return value, False
    return value, False


def _redact_evidence_item(item: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Strip every cost/margin/profit/break-even/supplier/inventory-value metric, column, filter, and cell."""
    had_redaction = False
    cleaned = dict(item)

    raw_metrics = item.get("metrics") or []
    safe_metrics: list[dict[str, Any]] = []
    for metric in raw_metrics:
        if not isinstance(metric, dict):
            continue
        sensitive = (
            bool(metric.get("isCostSensitive"))
            or is_cost_sensitive_key(str(metric.get("key") or ""))
            or is_cost_sensitive_key(str(metric.get("label") or ""))
            or is_cost_sensitive_key(str(metric.get("numeratorLabel") or ""))
            or is_cost_sensitive_key(str(metric.get("denominatorLabel") or ""))
        )
        if sensitive:
            had_redaction = True
            continue
        # Only redact dynamic value fields so schema key "isCostSensitive": False is preserved untouched.
        metric_copy = dict(metric)
        for val_field in ("value", "numeratorValue", "denominatorValue"):
            if val_field in metric_copy:
                clean_v, sub_red = _redact_nested_value(metric_copy[val_field])
                if sub_red:
                    had_redaction = True
                metric_copy[val_field] = clean_v
        safe_metrics.append(metric_copy)

    raw_cols = item.get("columns") or []
    safe_cols: list[str] = []
    for col in raw_cols:
        if is_cost_sensitive_key(str(col)):
            had_redaction = True
            continue
        safe_cols.append(col)
    cleaned["columns"] = safe_cols

    raw_rows = item.get("sampleRows") or []
    safe_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        if _is_cost_descriptor_row(row):
            had_redaction = True
            continue
        new_row: dict[str, Any] = {}
        for k, v in row.items():
            if is_cost_sensitive_key(str(k)):
                had_redaction = True
                continue
            clean_v, sub_red = _redact_nested_value(v)
            if sub_red:
                had_redaction = True
            new_row[k] = clean_v
        safe_rows.append(new_row)
    cleaned["sampleRows"] = safe_rows

    raw_filters = item.get("filtersApplied")
    if isinstance(raw_filters, dict):
        safe_filters: dict[str, Any] = {}
        for k, v in raw_filters.items():
            if is_cost_sensitive_key(str(k)):
                had_redaction = True
                continue
            clean_v, sub_red = _redact_nested_value(v)
            if sub_red:
                had_redaction = True
            safe_filters[k] = clean_v
        cleaned["filtersApplied"] = safe_filters

    # Safety net: if any cost column/metric was stripped and only unprefixed generic compute keys remain,
    # strip those generic summary keys so historical single-column cost compute metrics can never leak.
    if had_redaction and safe_metrics:
        has_named_non_generic = any(
            str(m_item.get("key") or "") not in (_GENERIC_COMPUTE_SUMMARY_KEYS | _STRUCTURAL_META_KEYS)
            for m_item in safe_metrics
        )
        if not has_named_non_generic:
            safe_metrics = [
                m_item for m_item in safe_metrics
                if str(m_item.get("key") or "") not in _GENERIC_COMPUTE_SUMMARY_KEYS
            ]
    cleaned["metrics"] = safe_metrics

    return cleaned, had_redaction


def mint_evidence_items(tool_traces: list[dict[str, Any]], *, can_view_cost: bool) -> list[dict[str, Any]]:
    """Construct server-verified #E1..#En evidence records solely from succeeded tool results."""
    if not isinstance(tool_traces, list):
        return []
    items: list[dict[str, Any]] = []
    for trace in tool_traces:
        if len(items) >= MAX_EVIDENCE_ITEMS:
            break
        if not isinstance(trace, dict) or trace.get("status") != "succeeded":
            continue
        tool_name = _clean_str(trace.get("toolName") or trace.get("name") or "", 80)
        if not tool_name:
            continue
        raw_result = trace.get("result")
        if raw_result is None:
            raw_result = trace.get("data")
        result_dict = raw_result if isinstance(raw_result, dict) else {}
        data_dict = result_dict.get("data") if isinstance(result_dict.get("data"), dict) else result_dict
        arguments = trace.get("arguments") if isinstance(trace.get("arguments"), dict) else {}

        source_obj = result_dict.get("source") if isinstance(result_dict.get("source"), dict) else {}
        source_domain = _clean_str(
            source_obj.get("domain")
            or trace.get("sourceDomain")
            or (tool_name.split("_")[1] if "_" in tool_name else tool_name),
            60,
        )
        source_revision = (
            result_dict.get("sourceRevision")
            or data_dict.get("sourceRevision")
            or trace.get("sourceRevision")
        )
        data_cutoff = (
            result_dict.get("dataCutoffDate")
            or data_dict.get("dataCutoffDate")
            or result_dict.get("asOf")
            or trace.get("dataCutoffDate")
        )
        filters_applied = {
            k: _clean_scalar(arguments[k])
            for k in _FILTER_ARG_KEYS
            if k in arguments and arguments[k] not in (None, "", [])
        }
        metrics = _extract_metrics(data_dict)
        columns, sample_rows = _extract_sample_rows(data_dict)
        ev_id = f"#E{len(items) + 1}"
        item: dict[str, Any] = {
            "evidenceId": ev_id,
            "toolName": tool_name,
            "sourceLabel": _SOURCE_LABELS.get(tool_name, tool_name),
            "sourceDomain": source_domain,
            "sourceRevision": _clean_str(source_revision, 80) if source_revision else None,
            "dataCutoffDate": _clean_str(data_cutoff, 40) if data_cutoff else None,
            "period": _extract_period(arguments, result_dict, data_dict),
            "filtersApplied": filters_applied,
            "metrics": metrics,
            "columns": columns,
            "sampleRows": sample_rows,
        }
        item = strip_null_bytes(item)
        if not can_view_cost:
            item, _ = _redact_evidence_item(item)
        items.append(item)
    return items


def _normalize_evidence_id(raw_value: Any) -> str:
    if not isinstance(raw_value, str):
        raise AiError("evidenceId 格式无效", "invalid_request", 400)
    match = _EVIDENCE_ID_RE.fullmatch(raw_value.strip())
    if not match:
        raise AiError("evidenceId 必须为 #E1 / E1 格式", "invalid_request", 400)
    return f"#E{int(match.group(1))}"


def _parse_can_view_cost_param(params: dict[str, Any]) -> bool | None:
    if "canViewCost" not in params:
        return None
    raw = params["canViewCost"]
    if not isinstance(raw, str):
        raise AiError("canViewCost 参数无效", "invalid_request", 400)
    norm = raw.strip().lower()
    if norm == "":
        return None
    if norm in {"0", "false"}:
        return False
    if norm in {"1", "true"}:
        return True
    raise AiError("canViewCost 参数仅接受 true / false / 1 / 0", "invalid_request", 400)


def get_message_evidence(principal, message_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """Re-verify owner, ephemeral expiry, scope, and live can_view_cost before returning evidence."""
    caller_can_view_cost = bool(getattr(principal, "can_view_cost", True))
    principal = current_principal(principal)
    msg_id = identifier(message_id, "messageId")
    fields(params, {"evidenceId", "canViewCost"})

    msg = m.AiConversationMessages.objects.filter(id=msg_id, role="assistant").first()
    if msg is None:
        raise AiError("消息不存在或暂无可核对的原始依据", "not_found", 404)

    conv = m.AiConversations.objects.filter(id=msg.conversation_id).first()
    if conv is None or conv.created_by.lower() != principal.email.lower():
        raise AiError("无权查看他人对话的原始依据", "access_denied", 403)
    if conv.ephemeral_expires_at is not None and conv.ephemeral_expires_at <= timezone.now():
        raise AiError("临时对话已过期并失效", "not_found", 404)

    conv_scope = m.AiConversationScopes.objects.filter(conversation_id=conv.id).first()
    stored_scope = conv_scope.scope_json if conv_scope is not None else "null"
    if not scope_covers(principal.scope, stored_scope):
        raise AiError(
            "当前账号店铺权限已变更，无法查看超出授权范围的历史证据明细",
            "access_denied",
            403,
        )

    param_flag = _parse_can_view_cost_param(params)
    can_view_cost = (
        caller_can_view_cost
        and bool(getattr(principal, "can_view_cost", True))
        and (param_flag is not False)
    )

    try:
        execution = json.loads(msg.execution_json or "{}")
        if not isinstance(execution, dict):
            execution = {}
    except (ValueError, TypeError):
        execution = {}

    raw_items = execution.get("evidenceItems")
    if not isinstance(raw_items, list) or not raw_items:
        raw_steps = execution.get("toolSteps")
        if isinstance(raw_steps, list) and raw_steps:
            raw_items = mint_evidence_items(raw_steps, can_view_cost=can_view_cost)
        else:
            raw_items = []

    target_ev_id = _normalize_evidence_id(params["evidenceId"]) if params.get("evidenceId") else None

    final_items: list[dict[str, Any]] = []
    any_redacted = False
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        item = strip_null_bytes(raw_item)
        if target_ev_id is not None and item.get("evidenceId") != target_ev_id:
            continue
        if not can_view_cost:
            item, redacted = _redact_evidence_item(item)
            if redacted:
                any_redacted = True
        final_items.append(item)

    cost_redacted = (not can_view_cost) or any_redacted
    redaction_notice = (
        "当前账号无成本查看权限，已自动隐藏并拦截成本、毛利额、毛利率、保本及货值相关列。"
        if cost_redacted
        else ""
    )
    return {
        "messageId": msg.id,
        "conversationId": conv.id,
        "canViewCost": can_view_cost,
        "costRedacted": cost_redacted,
        "redactionNotice": redaction_notice,
        "items": final_items,
    }
