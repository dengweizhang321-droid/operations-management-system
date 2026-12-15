"""Read-only presentation of confirmed category results during an incomplete turn."""
from datetime import date
import json
import re

from django.db.models.functions import Substr

from .codex_dataset import aggregate
from .pi_models import PiBusinessAction, PiDispatch
from .policy import canonical

_TOOL = "get_sales_category_analysis"
_MAX_RECEIPT = 65536


def _day(value):
    return isinstance(value, str) and len(value) == 10 and date.fromisoformat(value).isoformat() == value


def _integer(value):
    return type(value) is int and abs(value) <= 2**53 - 1


def _summary(data):
    filters, period, basis = data["filtersApplied"], data["range"], data["metricBasis"]
    categories = filters["categories"]
    # Never conflate a discovery request, a filtered subset or a top-N row
    # with the complete summary for the selected category.
    if (not isinstance(categories, list) or len(categories) != 1 or not isinstance(categories[0], str)
            or not re.fullmatch(r"[\w ·（）()\-]{1,64}", categories[0]) or not categories[0].strip()
            or any(filters.get(k) for k in ("brands", "productQueries", "productCodes", "outlets", "platforms", "channels"))
            or type(data["totalMatched"]) is not int or data["totalMatched"] != 1 or data.get("status") in ("clarify", "no_records")
            or period["timezone"] != "Asia/Shanghai" or basis["currencyScale"] != 100
            or basis["status"] not in ("observed", "date_not_covered")):
        return
    start, end, cutoff = period["startDate"], period["endDate"], data["dataCutoffDate"]
    if not all(_day(day) for day in (start, end, cutoff)) or not start <= cutoff <= end:
        return
    totals = data["summary"]
    if (not all(_integer(totals[k]) for k in ("lineCount", "netSalesCents", "netQuantity"))
            or totals["lineCount"] <= 0):
        return
    ratios = aggregate(totals, "所选期间")
    return {"category": categories[0], "start": start, "end": end, "asOf": cutoff,
            "netSalesCents": totals["netSalesCents"], "netQuantity": totals["netQuantity"],
            "grossMarginRate": ratios.get("grossMarginRate", {}).get("value"),
            "refundRate": ratios.get("refundRate", {}).get("value"),
            "partial": cutoff < end or basis["status"] != "observed"}


def _receipt(raw):
    if len(raw) > _MAX_RECEIPT:
        return
    try:
        reply = json.loads(raw)["json"]
        content = reply["content"]
        if reply["isError"] is not False or len(content) != 1 or content[0]["type"] != "text":
            return
        result = json.loads(content[0]["text"])
        if result["ok"] is not True or result["toolName"] != _TOOL:
            return
        summary = _summary(result["data"])
        if summary:
            return canonical({"content": content, "structured_content": None}), summary
    except (KeyError, IndexError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        # A malformed or truncated receipt cannot block the event stream.
        return


def receipts(session):
    # Called only inside the authorized event read, at most once per page.
    # Exclude provider, file and runner payloads. Never re-run a tool on read.
    rows = (PiDispatch.objects.filter(operation_id=session.active_operation_id,
            operation__session_id=session.id, operation__generation=session.generation,
            operation__epoch=session.epoch, kind="codex_mcp", status="completed", error_code="")
            .order_by("-created_at").annotate(raw=Substr("response_json", 1, _MAX_RECEIPT+1))
            .values_list("raw", flat=True)[:32])
    return [pair for raw in rows if (pair := _receipt(raw))]


def matches_event(data, candidates):
    args, result = data.get("arguments"), data.get("result")
    if not isinstance(args, dict) or not isinstance(result, dict):
        return
    truncated = result.get("truncated") is True
    preview = result.get("preview") if truncated else canonical(result)
    if not isinstance(preview, str) or not preview:
        return
    matches = []
    for encoded, row in candidates:
        if (args.get("categories") != [row["category"]] or args.get("startDate") != row["start"]
                or args.get("endDate") != row["end"]):
            continue
        if truncated:
            if len(preview) != 2000 or result.get("originalLength") != len(encoded) or not encoded.startswith(preview):
                continue
        elif encoded != preview:
            continue
        matches.append(row)
    if matches and all(row == matches[0] for row in matches):
        return matches[0]


def eligible(session, row, data):
    return (session.status in ("running", "unknown") and session.active_operation_id
            and row.operation_id == session.active_operation_id and row.event_type == "tool_end"
            and data.get("name") == "system_tool" and data.get("tool") == _TOOL
            and data.get("status") == "completed" and data.get("server") == "teruisi")


def can_continue(session, operation):
    # Only a handoff into an empty draft. Never clear the unresolved dispatch.
    if (session.status != "unknown" or operation.status != "unknown" or operation.error_code != "provider_error"
            or session.active_operation_id != operation.id or session.epoch != operation.epoch
            or session.generation != operation.generation):
        return False
    calls = PiDispatch.objects.filter(operation=operation)
    return (calls.filter(kind="control:freeze", status="completed", response_json=canonical({"status": "disposed"})).exists()
            and calls.filter(kind="codex_model", status="unknown", error_code="provider_error").exists()
            and not calls.filter(status__in=["prepared", "sent", "unknown"]).exclude(
                kind="codex_model", status="unknown", error_code="provider_error").exists()
            and not PiBusinessAction.objects.filter(parent_operation=operation).exists())
