"""Model-visible compaction for central read-only tool results (Pi + Codex, phase 1).

`model_view(tool_name, result)` runs only against the already-produced, already
-audited business tool result (the exact dict `pi_gateway._central_readonly`
also stores byte-identical into `details`). It never validates, repairs or
relaxes that result; it only builds a smaller but *lossless* tree for the one
place the model actually reads: `content[0].text`. Nothing here changes a
number, drops a null field or reorders business meaning -- every transform
below has a decoder, and `test_tool_result_view.py` round-trips each one back
to the original before asserting on the compacted shape.

Call sites (phase 1): `pi_gateway._central_readonly` builds `content[0].text`
from this module's output instead of `canonical(result)` directly; `details`
stays `result`, untouched, so paging (`pi_exports`), the gateway extension's
file detection (`details.data.file`) and `pi_codex.mcp`'s `isError` check
(`result["details"].get("ok")`) all keep reading the original structure.
`pi_codex.mcp`'s `tools/call` path reuses `_central_readonly` directly, so it
is covered without any change of its own.
"""
import re
from datetime import date, timedelta

from .policy import canonical

_DAY = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

# One fragment per transform, assembled in `model_view` only for the
# transforms that actually fired this call -- a tiny result that only
# triggered rule 4, say, must not pay for the other four rules' wording too.
_VIEW_NOTE_HEADER = "本结果经服务端无损精简以降低体积，原始字段未丢失也未改值："
_VIEW_NOTE_PARTS = {
    "rows": ("若某数组的每个元素都是对象且共享完全相同的键集合（至少5个元素），已改写为"
        "{\"columns\":[字段名...],\"rows\":[[按columns顺序取值]...]}，行序不变，可逐行按columns还原为原对象"),
    "dates": ("严格升序的日期字符串（YYYY-MM-DD，至少3个）数组已改写为连续区间字符串列表，"
        "如[\"2026-09-01~2026-09-30\",\"2026-10-03\"]，\"~\"表示含首尾的连续日期，单日直接写该日期，可无损展开为原列表"),
    "fieldAvailability": "网店字段fieldAvailability只保留了不完整的字段（complete为true且reasonCode为null的字段已省略，省略=该字段完整）",
    "salesSummaryChannels": "本结果channels与platforms完全相同，channels已写成{\"sameAs\":\"platforms\"}，取platforms的值即可",
    "datasetEndpoints": "每项已省略可由id推出的queryEndpoint/schemaEndpoint（查询恒用dataset参数而非URL）",
}

_ROWS_MIN = 5
_DATES_MIN = 3


def _is_date(value):
    if not (isinstance(value, str) and _DAY.match(value)):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _ascending_unique_dates(values):
    if len(values) < _DATES_MIN or not all(_is_date(v) for v in values):
        return False
    return all(values[i - 1] < values[i] for i in range(1, len(values)))


def _date_ranges(values):
    """Consecutive calendar days (ascending, unique, already validated) merged
    into inclusive range strings: a single day stays as itself, a run becomes
    "start~end"."""
    out = []
    start = prev = date.fromisoformat(values[0])
    for text in values[1:]:
        current = date.fromisoformat(text)
        if current == prev + timedelta(days=1):
            prev = current
            continue
        out.append(start.isoformat() if start == prev else f"{start.isoformat()}~{prev.isoformat()}")
        start = prev = current
    out.append(start.isoformat() if start == prev else f"{start.isoformat()}~{prev.isoformat()}")
    return out


def compact_dates(values):
    """Ascending ISO date list -> compact range-string list, only when that is
    strictly shorter once encoded. Returns `(compacted_list_or_none, applied)`."""
    if not _ascending_unique_dates(values):
        return None, False
    ranges = _date_ranges(values)
    if len(canonical(ranges)) < len(canonical(list(values))):
        return ranges, True
    return None, False


def expand_date_ranges(ranges):
    """Inverse of `compact_dates`'s range-string form; used only by tests to
    prove losslessness."""
    out = []
    for text in ranges:
        start_text, _, end_text = text.partition("~")
        end_text = end_text or start_text
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
        current = start
        while current <= end:
            out.append(current.isoformat())
            current += timedelta(days=1)
    return out


def _rows_columns(items):
    """Array of >=5 dict objects sharing one exact key set -> columns/rows.
    Key order follows the first row. Returns `(table_or_none, applied)`; a
    single mismatched key set (missing, extra, or a non-dict element) leaves
    the array untouched so this never drops a field silently."""
    if len(items) < _ROWS_MIN or not all(isinstance(item, dict) for item in items):
        return None, False
    columns = list(items[0].keys())
    key_set = set(columns)
    if not all(set(item.keys()) == key_set for item in items):
        return None, False
    rows = [[item.get(column) for column in columns] for item in items]
    table = {"columns": columns, "rows": rows}
    if len(canonical(table)) < len(canonical(items)):
        return table, True
    return None, False


def expand_rows_columns(table):
    """Inverse of `_rows_columns`; used only by tests to prove losslessness."""
    columns = table["columns"]
    return [dict(zip(columns, row)) for row in table["rows"]]


def _compact_field_availability(value):
    """netshop row `fieldAvailability`: {alias: {complete, reasonCode}, ...}.
    Drop only entries that are exactly {"complete": true, "reasonCode": None}
    -- a dict shaped any other way (extra keys, non-dict child, missing
    reasonCode key) is left alone for that entry so nothing is silently lost.
    An entry with every field complete collapses to {}."""
    if not isinstance(value, dict) or not value:
        return value, False
    kept = {}
    changed = False
    for alias, availability in value.items():
        if (isinstance(availability, dict) and set(availability) == {"complete", "reasonCode"}
                and availability.get("complete") is True and availability.get("reasonCode") is None):
            changed = True
            continue
        kept[alias] = availability
    return kept, changed


def _walk(node, *, applied):
    """Recurse the full tree applying transforms 1-3 everywhere they match;
    the caller applies 4-5 separately since those are shaped by one specific
    tool's own field names, not a generic structural pattern."""
    if isinstance(node, dict):
        out = {}
        for key, child in node.items():
            if key == "fieldAvailability":
                compacted, changed = _compact_field_availability(child)
                if changed:
                    applied["fieldAvailability"] = True
                out[key] = compacted
                continue
            out[key] = _walk(child, applied=applied)
        return out
    if isinstance(node, list):
        if all(isinstance(item, str) for item in node) and node:
            compacted, changed = compact_dates(node)
            if changed:
                applied["dates"] = True
                return compacted
        # Recurse into each element first (e.g. shrink a row's own
        # fieldAvailability) so the columns/rows check below sees the already
        # -compacted cell values, not the raw ones -- otherwise a matched
        # table would freeze every cell at its pre-compaction size.
        walked = [_walk(item, applied=applied) for item in node]
        table, changed = _rows_columns(walked)
        if changed:
            applied["rows"] = True
            return table
        return walked
    return node


def _apply_sales_summary_same_as_platforms(data, applied):
    if not isinstance(data, dict) or "channels" not in data or "platforms" not in data:
        return data
    if data["channels"] == data["platforms"]:
        applied["salesSummaryChannels"] = True
        return {**data, "channels": {"sameAs": "platforms"}}
    return data


def _apply_dataset_endpoints(data, applied):
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return data
    changed = False
    items = []
    for item in data["items"]:
        if (isinstance(item, dict) and isinstance(item.get("id"), str)
                and item.get("queryEndpoint") == f"/api/ai/datasets/{item['id']}/query"
                and item.get("schemaEndpoint") == f"/api/ai/datasets/{item['id']}"):
            changed = True
            items.append({key: value for key, value in item.items() if key not in {"queryEndpoint", "schemaEndpoint"}})
        else:
            items.append(item)
    if not changed:
        return data
    applied["datasetEndpoints"] = True
    return {**data, "items": items}


def model_view(tool_name, result):
    """Build the model-visible view of a central read-only tool result.

    Returns `(text, applied)`: `text` is what `content[0].text` should carry
    (already JSON-encoded via the same `canonical()` the uncompacted path
    used); `applied` is True only when at least one transform actually fired
    and made the encoded text strictly shorter than the original -- the
    original, uncompacted text is returned whenever compaction does not help,
    per spec ("若精简文本不会更小则使用原文本").
    """
    original_text = canonical(result)
    if not isinstance(result, dict):
        return original_text, False
    applied = {}
    data = result.get("data")
    if tool_name == "get_sales_summary":
        data = _apply_sales_summary_same_as_platforms(data, applied)
    elif tool_name == "describe_system_datasets":
        data = _apply_dataset_endpoints(data, applied)
    data = _walk(data, applied=applied)
    if not applied:
        return original_text, False
    order = ("rows", "dates", "fieldAvailability", "salesSummaryChannels", "datasetEndpoints")
    note = _VIEW_NOTE_HEADER + "；".join(_VIEW_NOTE_PARTS[key] for key in order if key in applied) + "。"
    view = {**result, "data": data, "_view": note}
    compacted_text = canonical(view)
    if len(compacted_text) >= len(original_text):
        return original_text, False
    return compacted_text, True
