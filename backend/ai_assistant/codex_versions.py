"""Compare immutable metadata and bounded, stored JSON previews only."""
import hashlib
import json
import math
import re
from string import ascii_uppercase

from . import codex_artifacts as artifacts
from .pi_models import CodexArtifact, PiOperation
from .policy import AiError

# The converter writes at most 200 × 40 values per sheet. The web reader
# enforces its own lower total budgets, regardless of the converter result.
MAX_BYTES = 1024 * 1024
MAX_CELLS = 32000
MAX_DETAILS = 40
MAX_TEXT = 160
COLUMNS = (*ascii_uppercase, *("A" + label for label in ascii_uppercase[:14]))
ADDRESS = re.compile(r"(?:[A-Z]|A[A-N])(?:[1-9]|[1-9][0-9]|1[0-9]{2}|200)")


def _hidden():
    return AiError("没有可访问的父版本", "not_found", 404)


def _parent(child, session):
    # Never accept a parent ID from the browser. Replay the immutable
    # operation's explicit input list and confirm the stored lineage proof.
    if child.direction != "output" or not child.parent_id or not child.operation_id:
        raise _hidden()
    if child.validation_status != "passed":
        raise AiError("当前文件尚未通过校验，不能比较", "conflict", 409)
    raw = PiOperation.objects.filter(pk=child.operation_id, session=session, kind="prompt",
        actor_role=session.actor_role, generation=session.generation, epoch=session.epoch,
        scope_json=session.scope_json).values_list("payload_json", flat=True).first()
    if not raw:
        raise _hidden()
    payload = json.loads(raw)
    proof = json.loads(child.manifest_json)
    if (payload.get("engine") != "codex" or payload.get("artifactProtocol") != 2
            or proof.get("versionBasis") != "explicit_input_same_name"):
        raise _hidden()
    try:
        sources = artifacts.input_rows(session, json.loads(session.scope_json), payload.get("fileIds"),
                                       codex=True, v2=True)
    except AiError as exc:
        raise _hidden() from exc
    parent = artifacts.unique_parent(sources, child.file_name)
    if (not parent or child.parent_id != parent.pk or parent.pk == child.pk
            or parent.operation_id == child.operation_id or parent.sha256 != proof.get("parentSha256")
            or child.version != getattr(parent, "version", 1) + 1):
        raise _hidden()
    return parent


def _require(value):
    if not value:
        raise ValueError("invalid_stored_preview")


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _preview(row, session, principal):
    parts = artifacts.authorized_parts(row, session, principal, preview=True).order_by("ordinal")
    data = bytearray()
    for i, part in enumerate(parts[:MAX_BYTES // artifacts.PART + 1]):
        raw = bytes(part.payload)
        _require(part.ordinal == i and 0 < len(raw) == min(artifacts.PART, row.preview_size - len(data))
                 and hashlib.sha256(raw).hexdigest() == part.sha256)
        data.extend(raw)
    _require(len(data) == row.preview_size and hashlib.sha256(data).hexdigest() == row.preview_sha256)
    # Bound even a malformed stored preview before constructing Python objects.
    _require(data.count(b"[") + data.count(b"{") <= 16000 and data.count(b",") <= 100000)
    document = json.loads(data.decode("utf-8"), object_pairs_hook=_object)
    _require(isinstance(document, dict) and set(document) == {"sheets"})
    sheets = document["sheets"]
    _require(isinstance(sheets, list) and 1 <= len(sheets) <= 128)
    result = {}
    for sheet in sheets:
        _require(isinstance(sheet, dict))
        name, rows, formulas = sheet["name"], sheet["rows"], sheet["formulas"]
        _require(isinstance(name, str) and 0 < len(name) <= 64 and name.encode() and name not in result)
        _require(isinstance(rows, list) and len(rows) <= 200 and isinstance(sheet["truncated"], bool))
        _require(isinstance(formulas, dict) and len(formulas) <= 8000)
        for key, formula in formulas.items():
            _require(ADDRESS.fullmatch(key) and isinstance(formula, str) and 0 < len(formula) <= 1024)
            formula.encode()
        for record in rows:
            _require(isinstance(record, list) and len(record) <= 40)
            for value in record:
                _require(value is None or type(value) in (int, float) and math.isfinite(value)
                         or isinstance(value, str) and len(value) <= 1024)
                if isinstance(value, str):
                    value.encode()
        result[name] = sheet
    return result


def _show(value, summary):
    text = "（空白）" if value is None else str(value)
    if len(text) > MAX_TEXT:
        summary["truncated"] = True
        return text[:MAX_TEXT] + "…"
    return text


def _cells(sheet):
    cells = {COLUMNS[j] + str(i): value for i, row in enumerate(sheet["rows"], 1)
             for j, value in enumerate(row) if value is not None}
    return {**dict.fromkeys(sheet["formulas"]), **cells}


_PACKAGE = {"styles": "样式与主题", "charts": "图表", "drawings": "绘图与锚点", "media": "图片与媒体",
            "worksheets": "工作表 XML"}


def _package(sheets):
    parts = next(iter(sheets.values()), {}).get("packageV1")
    if not isinstance(parts, dict) or set(parts) != set(_PACKAGE):
        return None
    for item in parts.values():
        if (not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int
                or not 0 <= item[0] <= 2000 or not isinstance(item[1], str)
                or not re.fullmatch("[0-9a-f]{64}", item[1])):
            return None
    return parts


def _compare_sheets(result, previous, current):
    limits = result["limitations"]
    result.update(kind="xlsx", changedCells=0,
                  addedSheets=[k for k in current if k not in previous],
                  removedSheets=[k for k in previous if k not in current])
    left_parts, right_parts = _package(previous), _package(current)
    if left_parts and right_parts:
        result["packageChanges"] = [
            {"label": label, "before": left_parts[key][0], "after": right_parts[key][0]}
            for key, label in _PACKAGE.items() if left_parts[key] != right_parts[key]
        ]
        limits.append("部件按文件名及内容摘要比较，数量未变时内容也可能变化。工作表 XML 含预览范围外的数据及格式。")
    else:
        limits.append("至少一版缺少结构摘要，未比较样式、图表及图片。")
    limits.append("仅比较同名工作表的预览值与公式，新增或移除的工作表单列。未核实最终渲染及分页。")
    limits.append("公式使用保存的缓存值，不重新计算。预览中的长文本与公式可能只保留前 1024 字符。")
    if any(s["truncated"] for s in (*previous.values(), *current.values())):
        result["truncated"] = True
        limits.append("源预览不完整，每张表最多包含前 200 行和 40 列。")
    visited = 0
    for name, after in current.items():
        if name not in previous:
            continue
        before = previous[name]
        left, right = _cells(before), _cells(after)
        for address in dict.fromkeys((*left, *right)):
            if visited == MAX_CELLS:
                result["truncated"] = True
                limits.append("已达到 32000 个单元格的比较上限。")
                return
            visited += 1
            old, new = left.get(address), right.get(address)
            a, b = before["formulas"].get(address), after["formulas"].get(address)
            if any(isinstance(value, str) and len(value) == 1024 for value in (old, new, a, b)):
                result["truncated"] = True
            if old == new and a == b:
                continue
            result["changedCells"] += 1
            if len(result["cells"]) == MAX_DETAILS:
                result["truncated"] = True
                continue
            item = {"sheet": name, "cell": address, "before": _show(old, result), "after": _show(new, result)}
            if a is not None:
                item["beforeFormula"] = _show(a, result)
            if b is not None:
                item["afterFormula"] = _show(b, result)
            result["cells"].append(item)


def _summary(parent, child, session, principal):
    limits = []
    result = dict(kind="metadata", contentChanged=parent.sha256 != child.sha256,
                  sizeDelta=child.size_bytes - parent.size_bytes, changedCells=None, cells=[],
                  addedSheets=[], removedSheets=[], truncated=False, limitations=limits)
    if not isinstance(parent, CodexArtifact):
        limits.append("旧版本只有元数据可供比较，未读取原件。")
    elif not all(r.mime_type == artifacts.MIME["xlsx"] and r.preview_status == "ready"
                 and r.preview_mime == "application/json" for r in (parent, child)):
        limits.append("缺少可比较的表格预览，仅核对文件摘要和字节数。" if child.mime_type == artifacts.MIME["xlsx"]
                      else "自动比较覆盖文件摘要和字节数，内容与版式需另行核对。")
    elif not all(0 < r.preview_size <= MAX_BYTES for r in (parent, child)):
        result["truncated"] = True
        limits.append("预览超出单份 1 MiB 的比较上限，无法核实单元格。")
    else:
        try:
            before, after = (_preview(row, session, principal) for row in (parent, child))
        except (ValueError, TypeError, OverflowError, KeyError, RecursionError):
            limits.append("预览不完整或校验未通过，无法核实单元格。")
        else:
            _compare_sheets(result, before, after)
            if result["truncated"]:
                limits.append("统计仅覆盖已核对范围，最多列出 40 项差异，每个值最多显示 160 字符。")
    return result


def compare(file_id, principal):
    child, session = artifacts._authorized(file_id, principal)
    parent = _parent(child, session)
    changes = _summary(parent, child, session, principal)
    # Recheck ownership, principal and generation after the bounded reads.
    live = artifacts._session(session.pk, principal)
    if live.generation != session.generation or live.epoch != session.epoch:
        raise _hidden()
    return {"file": artifacts.file_record(child), "parent": {"version": 1, **artifacts.file_record(parent)},
            "changes": changes}
