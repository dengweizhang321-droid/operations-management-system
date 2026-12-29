"""Lock-free, bounded document parser shared by Chat attachments, Project Files and Knowledge RAG.

Supports PDF, DOCX, XLSX, CSV/TSV, TXT/MD/JSON/YAML/LOG using Python stdlib only
(with optional pypdf enhancement for PDF when installed). Enforces strict actual
decompressed byte, entry, pixel, and XXE/DOCTYPE limits with linear O(N) parsers
so untrusted user documents never exhaust memory, trigger ReDoS, or execute entities.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .policy import AiError

CHAT_DOCUMENT_MAX_COUNT = 3
CHAT_DOCUMENT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB per file in Chat
CHAT_DOCUMENT_TOTAL_BYTES = 4 * 1024 * 1024  # 4 MiB total per Chat turn
PARSER_HARD_MAX_BYTES = 20 * 1024 * 1024  # 20 MiB ceiling for RAG / Project Files
MAX_ZIP_ENTRIES = 250
MAX_ZIP_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_XML_MEMBER_BYTES = 8 * 1024 * 1024
MAX_PDF_PAGES = 120
MAX_PDF_OBJECTS = 8000
MAX_PDF_STREAM_SCAN_BYTES = 2 * 1024 * 1024
MAX_PDF_BT_BLOCKS = 4000
MAX_SHEETS = 12
MAX_WORKBOOK_ROWS_PER_SHEET = 50_000
MAX_WORKBOOK_COLS = 128
DEFAULT_MAX_CHARS = 24000
DEFAULT_MAX_ROWS_PER_SHEET = 60
DEFAULT_MAX_COLS = 24
MAX_UNCACHED_FORMULA_SAMPLES = 30
MAX_PDF_IMAGE_PIXELS = 25_000_000
MAX_PDF_IMAGE_PIXELS_BYTES = 32 * 1024 * 1024

_EXTENSION_KIND = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".xls": ("xls", "application/vnd.ms-excel"),
    ".csv": ("csv", "text/csv"),
    ".tsv": ("csv", "text/tab-separated-values"),
    ".txt": ("text", "text/plain"),
    ".md": ("text", "text/markdown"),
    ".markdown": ("text", "text/markdown"),
    ".json": ("text", "application/json"),
    ".yaml": ("text", "application/x-yaml"),
    ".yml": ("text", "application/x-yaml"),
    ".log": ("text", "text/plain"),
}

_MIME_KIND = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel": "xls",
    "text/csv": "csv",
    "application/csv": "csv",
    "text/tab-separated-values": "csv",
    "text/plain": "text",
    "text/markdown": "text",
    "application/json": "text",
    "application/x-yaml": "text",
    "text/yaml": "text",
}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DOCTYPE_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_DOCTYPE_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_COL_REF_RE = re.compile(r"^([A-Za-z]+)")
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,4})([1-9]\d{0,6})$")
_PDF_OBJ_RE = re.compile(rb"(?:^|[\r\n\s])(\d{1,7})\s+(\d{1,4})\s+obj\b")
_PDF_REF_RE = re.compile(rb"(\d{1,7})\s+\d{1,4}\s+R\b")


def strip_null_bytes(value: Any, *, _depth: int = 0) -> Any:
    """Recursively strip NUL (\\x00) characters from strings/dicts/lists for PG jsonb safety."""
    if _depth > 24:
        return None
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) else k): strip_null_bytes(v, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [strip_null_bytes(v, _depth=_depth + 1) for v in value]
    if isinstance(value, tuple):
        return [strip_null_bytes(v, _depth=_depth + 1) for v in value]
    return value


def storage_doc_kind(kind: str) -> str:
    """Map parser kind to AiChatAttachment.doc_kind CheckConstraint domain."""
    if kind in {"xlsx", "xls", "csv", "spreadsheet"}:
        return "spreadsheet"
    if kind == "pdf":
        return "pdf"
    if kind == "docx":
        return "docx"
    return "text"


def _clean_text(value: str) -> str:
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    return _CONTROL_RE.sub("", value.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n"))


def _safe_filename(raw_name: str, fallback: str = "document") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (raw_name or "").replace("\x00", "").strip())
    cleaned = cleaned.strip(". ")
    return (cleaned or fallback)[:120]


def _decode_text_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(encoding).replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").replace("\x00", "")


def _safe_zip_open(raw: bytes) -> zipfile.ZipFile:
    if not raw.startswith(b"PK\x03\x04"):
        raise AiError("文件内容不是有效的 Office OpenXML 压缩包", "invalid_document", 400)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), "r")
    except (zipfile.BadZipFile, OSError, EOFError, struct.error) as error:
        raise AiError("文档压缩结构损坏，无法解析", "invalid_document", 400) from error
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        zf.close()
        raise AiError("文档内部条目数超过安全上限，请拆分后上传", "payload_too_large", 413)
    total_uncompressed = 0
    for info in infos:
        name = info.filename
        if name.startswith("/") or ".." in Path(name).parts:
            zf.close()
            raise AiError("文档包含不安全的相对路径", "invalid_document", 400)
        if info.flag_bits & 0x1:
            zf.close()
            raise AiError("文档已加密受密码保护，无法直接解析", "invalid_document", 400)
        if info.file_size < 0 or info.file_size > MAX_XML_MEMBER_BYTES:
            if not name.startswith("word/media/") and not name.startswith("xl/media/"):
                zf.close()
                raise AiError("文档单节解压体积超过安全上限", "payload_too_large", 413)
        total_uncompressed += max(0, info.file_size)
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            zf.close()
            raise AiError("文档解压后总大小超过安全上限（防压缩炸弹拦截）", "payload_too_large", 413)
    return zf


def _safe_zip_read(
    zf: zipfile.ZipFile,
    member: str,
    *,
    max_member_bytes: int = MAX_XML_MEMBER_BYTES,
    budget: list[int] | None = None,
) -> bytes:
    """Stream-read a ZIP member counting ACTUAL decompressed bytes (never trusting ZIP header file_size)."""
    out = bytearray()
    try:
        with zf.open(member, "r") as fp:
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > max_member_bytes:
                    raise AiError("文档单节实际解压体积超过安全上限（防压缩炸弹拦截）", "payload_too_large", 413)
                if budget is not None:
                    budget[0] += len(chunk)
                    if budget[0] > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise AiError("文档实际解压总大小超过安全上限（防压缩炸弹拦截）", "payload_too_large", 413)
    except AiError:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, OSError, KeyError) as error:
        raise AiError("文档压缩内容损坏或受密码保护，无法解析", "invalid_document", 400) from error
    return bytes(out)


def _parse_safe_xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML_MEMBER_BYTES:
        raise AiError("文档 XML 内容超过安全上限", "payload_too_large", 413)
    if _DOCTYPE_RE.search(data):
        raise AiError("拒绝包含 DOCTYPE 或外部实体的 XML", "invalid_document", 400)
    # Catch UTF-16 / UTF-32 (including BOM-less UTF-16-BE) DOCTYPE/ENTITY declarations
    if (
        data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00"))
        or b"\x00" in data
    ):
        if _DOCTYPE_RE.search(data.replace(b"\x00", b"")):
            raise AiError("拒绝包含 DOCTYPE 或外部实体的 XML", "invalid_document", 400)
        for enc in ("utf-32", "utf-16", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            try:
                probe_text = data.decode(enc)
            except UnicodeDecodeError:
                continue
            if _DOCTYPE_TEXT_RE.search(probe_text):
                raise AiError("拒绝包含 DOCTYPE 或外部实体的 XML", "invalid_document", 400)

    def _reject_doctype(*_args: Any) -> None:
        raise AiError("拒绝包含 DOCTYPE 或外部实体的 XML", "invalid_document", 400)

    def _reject_entity(*_args: Any) -> None:
        raise AiError("拒绝包含实体声明的 XML", "invalid_document", 400)

    try:
        from xml.parsers import expat as _expat

        expat_guard = _expat.ParserCreate()
        expat_guard.StartDoctypeDeclHandler = _reject_doctype
        expat_guard.EntityDeclHandler = _reject_entity
        expat_guard.Parse(data, True)
    except AiError:
        raise
    except Exception as error:
        raise AiError("文档 XML 格式损坏，无法解析", "invalid_document", 400) from error

    try:
        return ET.fromstring(data)
    except AiError:
        raise
    except ET.ParseError as error:
        raise AiError("文档 XML 结构损坏，无法解析", "invalid_document", 400) from error


def col_index_to_letters(idx_0based: int) -> str:
    """Convert 0-based column index to Excel column letters (0->A, 25->Z, 26->AA)."""
    n = max(0, int(idx_0based)) + 1
    out: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _col_letters_to_index(ref: str) -> int:
    match = _COL_REF_RE.match(ref or "")
    if not match:
        return -1
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_cell_ref(ref: str, fallback_row: int, fallback_col_0based: int) -> tuple[int, int, str]:
    """Return (row_1based, col_0based, canonical_coord)."""
    m_ref = _CELL_REF_RE.fullmatch((ref or "").strip())
    if m_ref:
        letters = m_ref.group(1).upper()
        row_num = int(m_ref.group(2))
        col_0 = _col_letters_to_index(letters)
        return row_num, col_0, f"{letters}{row_num}"
    col_0 = max(0, fallback_col_0based)
    letters = col_index_to_letters(col_0)
    row_num = max(1, fallback_row)
    return row_num, col_0, f"{letters}{row_num}"


def _md_table(headers: list[str], rows: list[list[str]], max_cell_chars: int = 80) -> str:
    if not headers and not rows:
        return ""
    col_count = max(len(headers), max((len(r) for r in rows), default=0))
    if col_count == 0:
        return ""

    def norm_cell(val: Any) -> str:
        s = _clean_text("" if val is None else str(val)).replace("\n", " ").replace("|", "\\|").strip()
        if len(s) > max_cell_chars:
            s = s[: max_cell_chars - 1] + "…"
        return s

    head = [norm_cell(headers[i] if i < len(headers) else f"列{i + 1}") for i in range(col_count)]
    lines = [
        "| " + " | ".join(head) + " |",
        "| " + " | ".join(["---"] * col_count) + " |",
    ]
    for row in rows:
        cells = [norm_cell(row[i] if i < len(row) else "") for i in range(col_count)]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _format_spreadsheet_boundary(
    sheet_total: int,
    summary: dict[str, Any],
    preview_shown: int,
    first_truncated_row: int | None,
) -> str:
    name = summary["name"]
    total_rows = summary["totalRows"]
    data_rows = summary["dataRows"]
    total_cols = summary["totalCols"]
    preview_row_cap = summary["previewRowCap"]
    preview_col_cap = summary["previewColCap"]
    truncated_rows = summary["truncatedRows"]
    truncated_cols = summary["truncatedCols"]
    formula_count = summary["formulaCellCount"]
    uncached_count = summary["uncachedFormulaCount"]
    uncached_cells = summary["uncachedFormulaCells"]

    header_rows = 1 if total_rows > 0 else 0
    parts = [
        f"【结构与预览边界】共 {sheet_total} 张工作表；工作表《{name}》共 {total_rows} 行（表头 {header_rows} 行 + 数据 {data_rows} 行）× {total_cols} 列；"
    ]
    if truncated_rows > 0:
        row_hint = f"，第 {first_truncated_row} 行起未在预览展示" if first_truncated_row else ""
        parts.append(
            f"下方仅预览前 {preview_shown} 行数据（已截断末尾 {truncated_rows} 行{row_hint}）。"
        )
    else:
        parts.append(f"下方已预览全部 {preview_shown} 行数据。")
    if truncated_cols > 0:
        parts.append(f"预览仅展示前 {preview_col_cap} 列（已截断右侧 {truncated_cols} 列）。")
    if formula_count > 0:
        f_note = f"本表含公式单元格 {formula_count} 个"
        if uncached_count > 0:
            sample = "、".join(uncached_cells[:5])
            f_note += f"，其中 {uncached_count} 个无缓存值公式（如 {sample}），Excel 原件未保存其计算结果"
        parts.append(f_note + "。")
    if truncated_rows > 0 or truncated_cols > 0 or formula_count > 0:
        parts.append(
            f"警告：凡需计算全表合计、均值、最大/最小值、分组汇总、筛选或查看第 {preview_row_cap} 行之后单元格/公式，"
            f"严禁拿前 {preview_row_cap} 行预览手算冒充全表结果，必须调用 inspect_chat_attachment 工具做全表精确计算！"
        )
    return "".join(parts)


def _normalize_headers(raw_headers: list[str], total_cols: int) -> list[str]:
    headers: list[str] = []
    seen: dict[str, int] = {}
    width = max(len(raw_headers), total_cols)
    for idx in range(width):
        base = _clean_text(raw_headers[idx] if idx < len(raw_headers) else "").strip()
        if not base:
            base = f"列{idx + 1}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        headers.append(base if count == 1 else f"{base}_{count}")
    return headers


def _build_sheet_structure(
    *,
    name: str,
    sheet_index: int,
    raw_rows: list[dict[str, Any]],
    total_cols: int,
    formula_cell_count: int,
    uncached_formula_count: int,
    uncached_formula_cells: list[str],
    preview_row_cap: int,
    preview_col_cap: int,
) -> dict[str, Any]:
    total_rows = len(raw_rows)
    data_rows = max(0, total_rows - 1)
    header_row = raw_rows[0] if raw_rows else None
    header_row_number = header_row["rowNumber"] if header_row else 1
    raw_header_vals: list[str] = [""] * total_cols
    if header_row:
        for cell in header_row["cells"]:
            c0 = cell["col"] - 1
            if 0 <= c0 < total_cols:
                raw_header_vals[c0] = cell["displayValue"]
    headers = _normalize_headers(raw_header_vals, total_cols)
    truncated_rows = max(0, data_rows - preview_row_cap)
    truncated_cols = max(0, total_cols - preview_col_cap)
    summary = {
        "name": _clean_text(name).strip() or f"Sheet{sheet_index}",
        "sheetIndex": sheet_index,
        "totalRows": total_rows,
        "dataRows": data_rows,
        "totalCols": total_cols,
        "headerRowNumber": header_row_number,
        "headers": headers,
        "previewRowCap": preview_row_cap,
        "previewColCap": preview_col_cap,
        "truncatedRows": truncated_rows,
        "truncatedCols": truncated_cols,
        "formulaCellCount": formula_cell_count,
        "uncachedFormulaCount": uncached_formula_count,
        "uncachedFormulaCells": uncached_formula_cells[:MAX_UNCACHED_FORMULA_SAMPLES],
    }
    return {
        "summary": summary,
        "rows": raw_rows,
    }


def _extract_xlsx_workbook(
    raw: bytes,
    *,
    preview_row_cap: int = DEFAULT_MAX_ROWS_PER_SHEET,
    preview_col_cap: int = DEFAULT_MAX_COLS,
) -> dict[str, Any]:
    MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

    sheets: list[dict[str, Any]] = []
    warnings: list[str] = []
    sheet_total = 0
    zip_budget = [0]

    with _safe_zip_open(raw) as zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise AiError("XLSX 缺少 xl/workbook.xml", "invalid_document", 400)

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _parse_safe_xml(_safe_zip_read(zf, "xl/sharedStrings.xml", budget=zip_budget))
            for si in ss_root.findall(f"{MAIN_NS}si"):
                shared_strings.append(_clean_text("".join(t.text or "" for t in si.iter(f"{MAIN_NS}t"))))

        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = _parse_safe_xml(_safe_zip_read(zf, "xl/_rels/workbook.xml.rels", budget=zip_budget))
            for rel in rels_root.findall(f"{PKG_REL_NS}Relationship"):
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    rels_map[rid] = target if target.startswith("xl/") else f"xl/{target}"

        wb_root = _parse_safe_xml(_safe_zip_read(zf, "xl/workbook.xml", budget=zip_budget))
        sheet_nodes = wb_root.findall(f".//{MAIN_NS}sheet")
        sheet_total = len(sheet_nodes)
        if sheet_total > MAX_SHEETS:
            warnings.append(f"工作簿共 {sheet_total} 个工作表，仅解析前 {MAX_SHEETS} 个。")

        for sheet_idx, sheet_el in enumerate(sheet_nodes[:MAX_SHEETS], start=1):
            sheet_name = _clean_text(sheet_el.attrib.get("name") or f"Sheet{sheet_idx}").strip()
            rid = sheet_el.attrib.get(f"{REL_NS}id", "")
            target = rels_map.get(rid) or f"xl/worksheets/sheet{sheet_idx}.xml"
            if target not in names:
                continue
            ws_root = _parse_safe_xml(_safe_zip_read(zf, target, budget=zip_budget))
            row_els = ws_root.findall(f".//{MAIN_NS}sheetData/{MAIN_NS}row")
            if len(row_els) > MAX_WORKBOOK_ROWS_PER_SHEET:
                warnings.append(f"工作表《{sheet_name}》超过 {MAX_WORKBOOK_ROWS_PER_SHEET} 行上限，仅解析前 {MAX_WORKBOOK_ROWS_PER_SHEET} 行。")

            parsed_rows: list[dict[str, Any]] = []
            max_col_seen = 0
            formula_cell_count = 0
            uncached_formula_count = 0
            uncached_formula_cells: list[str] = []

            for seq_row_num, r_el in enumerate(row_els[:MAX_WORKBOOK_ROWS_PER_SHEET], start=1):
                r_attr = r_el.attrib.get("r", "")
                row_num = int(r_attr) if r_attr.isdigit() and int(r_attr) >= 1 else seq_row_num
                row_cells: list[dict[str, Any]] = []
                next_col_0 = 0
                row_has_content = False

                for c_el in r_el.findall(f"{MAIN_NS}c"):
                    _, col_0, coord = _parse_cell_ref(c_el.attrib.get("r", ""), row_num, next_col_0)
                    next_col_0 = col_0 + 1
                    if col_0 >= MAX_WORKBOOK_COLS:
                        continue
                    cell_type = c_el.attrib.get("t", "")
                    f_el = c_el.find(f"{MAIN_NS}f")
                    v_el = c_el.find(f"{MAIN_NS}v")
                    formula: str | None = None
                    if f_el is not None:
                        raw_f = _clean_text(f_el.text or "").strip()
                        if raw_f:
                            formula = "=" + raw_f.lstrip("=")
                        elif f_el.attrib.get("t") == "shared":
                            formula = "=(shared)"
                        else:
                            formula = "="

                    val_str = ""
                    has_value_node = False
                    if cell_type == "s":
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            s_idx = int(v_el.text)
                            if 0 <= s_idx < len(shared_strings):
                                val_str = shared_strings[s_idx]
                                has_value_node = True
                    elif cell_type == "inlineStr":
                        val_str = _clean_text("".join(t.text or "" for t in c_el.iter(f"{MAIN_NS}t")))
                        has_value_node = bool(val_str)
                    elif cell_type == "b":
                        if v_el is not None and v_el.text is not None:
                            val_str = "TRUE" if v_el.text == "1" else "FALSE"
                            has_value_node = True
                    else:
                        if v_el is not None and v_el.text is not None and v_el.text != "":
                            val_str = _clean_text(v_el.text)
                            has_value_node = True

                    val_str = val_str.strip()
                    has_cached_value = True
                    if formula is not None:
                        formula_cell_count += 1
                        if not has_value_node:
                            has_cached_value = False
                            uncached_formula_count += 1
                            if len(uncached_formula_cells) < MAX_UNCACHED_FORMULA_SAMPLES:
                                uncached_formula_cells.append(coord)

                    if val_str != "" or formula is not None:
                        row_has_content = True
                        max_col_seen = max(max_col_seen, col_0 + 1)
                        row_cells.append({
                            "col": col_0 + 1,
                            "colLetter": col_index_to_letters(col_0),
                            "coord": coord,
                            "displayValue": val_str,
                            "formula": formula,
                            "hasCachedValue": has_cached_value,
                            "valueType": "formula" if formula is not None else (cell_type or "n"),
                        })

                if row_has_content:
                    parsed_rows.append({"rowNumber": row_num, "cells": row_cells})

            sheets.append(
                _build_sheet_structure(
                    name=sheet_name,
                    sheet_index=sheet_idx,
                    raw_rows=parsed_rows,
                    total_cols=max_col_seen,
                    formula_cell_count=formula_cell_count,
                    uncached_formula_count=uncached_formula_count,
                    uncached_formula_cells=uncached_formula_cells,
                    preview_row_cap=preview_row_cap,
                    preview_col_cap=preview_col_cap,
                )
            )

    return {"sheetTotal": sheet_total, "sheets": sheets, "warnings": warnings}


def _grid_rows_to_sheet(
    *,
    name: str,
    sheet_index: int,
    rows_grid: list[list[str]],
    preview_row_cap: int,
    preview_col_cap: int,
) -> dict[str, Any]:
    parsed_rows: list[dict[str, Any]] = []
    max_col = 0
    for r_num, row_vals in enumerate(rows_grid[:MAX_WORKBOOK_ROWS_PER_SHEET], start=1):
        cells: list[dict[str, Any]] = []
        row_has = False
        for c0, raw_val in enumerate(row_vals[:MAX_WORKBOOK_COLS]):
            val = _clean_text(raw_val).strip()
            if val != "":
                row_has = True
                max_col = max(max_col, c0 + 1)
                col_letter = col_index_to_letters(c0)
                cells.append({
                    "col": c0 + 1,
                    "colLetter": col_letter,
                    "coord": f"{col_letter}{r_num}",
                    "displayValue": val,
                    "formula": None,
                    "hasCachedValue": True,
                    "valueType": "s",
                })
        if row_has:
            parsed_rows.append({"rowNumber": r_num, "cells": cells})
    return _build_sheet_structure(
        name=name,
        sheet_index=sheet_index,
        raw_rows=parsed_rows,
        total_cols=max_col,
        formula_cell_count=0,
        uncached_formula_count=0,
        uncached_formula_cells=[],
        preview_row_cap=preview_row_cap,
        preview_col_cap=preview_col_cap,
    )


def _extract_csv_workbook(
    raw: bytes,
    *,
    file_name: str,
    preview_row_cap: int = DEFAULT_MAX_ROWS_PER_SHEET,
    preview_col_cap: int = DEFAULT_MAX_COLS,
) -> dict[str, Any]:
    decoded = _clean_text(_decode_text_bytes(raw))
    delimiter = "\t" if file_name.lower().endswith(".tsv") else ","
    reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
    rows_grid: list[list[str]] = []
    warnings: list[str] = []
    try:
        for row in reader:
            if len(rows_grid) >= MAX_WORKBOOK_ROWS_PER_SHEET:
                warnings.append(f"CSV 超过 {MAX_WORKBOOK_ROWS_PER_SHEET} 行上限，仅解析前 {MAX_WORKBOOK_ROWS_PER_SHEET} 行。")
                break
            if any(cell.strip() for cell in row):
                rows_grid.append(row[:MAX_WORKBOOK_COLS])
    except csv.Error as error:
        raise AiError("CSV/TSV 格式异常或单格内容超长，无法解析", "invalid_document", 400) from error
    sheet = _grid_rows_to_sheet(
        name="表格数据",
        sheet_index=1,
        rows_grid=rows_grid,
        preview_row_cap=preview_row_cap,
        preview_col_cap=preview_col_cap,
    )
    return {"sheetTotal": 1, "sheets": [sheet], "warnings": warnings}


class _HtmlTableExtractor(HTMLParser):
    """Linear O(N) stdlib HTML table extractor for legacy HTML-exported .xls files (zero ReDoS)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._table_depth = 0
        self._current_table: list[list[str]] | None = None
        self._current_row: list[str] | None = None
        self._in_cell = False
        self._cell_parts: list[str] = []
        self._cell_len = 0

    def _flush_cell(self) -> None:
        if self._in_cell:
            self._in_cell = False
            if self._current_row is not None:
                self._current_row.append(_clean_text("".join(self._cell_parts)).strip())
            self._cell_parts = []
            self._cell_len = 0

    def _flush_row(self) -> None:
        self._flush_cell()
        if self._current_row is not None:
            if self._current_table is not None and any(self._current_row):
                self._current_table.append(self._current_row)
            self._current_row = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "table":
            self._table_depth += 1
            if self._table_depth == 1 and len(self.tables) < MAX_SHEETS:
                self._current_table = []
        elif t == "tr" and self._current_table is not None:
            self._flush_row()
            if len(self._current_table) < MAX_WORKBOOK_ROWS_PER_SHEET:
                self._current_row = []
            else:
                self._current_row = None
        elif t in ("td", "th") and self._current_row is not None:
            self._flush_cell()
            if len(self._current_row) < MAX_WORKBOOK_COLS:
                self._in_cell = True
                self._cell_parts = []
                self._cell_len = 0

    def handle_data(self, data: str) -> None:
        if self._in_cell and self._cell_len < 4096:
            take = data[: 4096 - self._cell_len]
            self._cell_parts.append(take)
            self._cell_len += len(take)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th"):
            self._flush_cell()
        elif t == "tr":
            self._flush_row()
        elif t == "table" and self._table_depth > 0:
            if self._table_depth == 1 and self._current_table is not None:
                self._flush_row()
                if self._current_table:
                    self.tables.append(self._current_table)
                self._current_table = None
            self._table_depth -= 1

    def finalize(self) -> None:
        self._flush_row()
        if self._current_table is not None and self._current_table and len(self.tables) < MAX_SHEETS:
            self.tables.append(self._current_table)
            self._current_table = None


def _extract_html_xls_workbook(
    decoded: str,
    *,
    preview_row_cap: int,
    preview_col_cap: int,
) -> dict[str, Any]:
    parser = _HtmlTableExtractor()
    try:
        parser.feed(decoded)
        parser.close()
        parser.finalize()
    except Exception as error:
        raise AiError("HTML 格式 .xls 表格结构损坏，无法解析", "invalid_document", 400) from error
    sheets: list[dict[str, Any]] = []
    for idx, parsed_rows in enumerate(parser.tables[:MAX_SHEETS], start=1):
        sheets.append(
            _grid_rows_to_sheet(
                name=f"工作表 {idx}",
                sheet_index=idx,
                rows_grid=parsed_rows,
                preview_row_cap=preview_row_cap,
                preview_col_cap=preview_col_cap,
            )
        )
    return {
        "sheetTotal": len(sheets),
        "sheets": sheets,
        "warnings": ["文件为 HTML 格式导出 .xls，已按表格解析。"],
    }


def _extract_spreadsheetml_xls_workbook(
    raw: bytes,
    *,
    preview_row_cap: int,
    preview_col_cap: int,
) -> dict[str, Any]:
    root = _parse_safe_xml(raw)
    ns_strip = lambda tag: tag.split("}", 1)[-1]
    sheets: list[dict[str, Any]] = []
    for elem in root.iter():
        if ns_strip(elem.tag) != "Worksheet":
            continue
        if len(sheets) >= MAX_SHEETS:
            break
        name = next((v for k, v in elem.attrib.items() if ns_strip(k) == "Name"), f"Sheet{len(sheets) + 1}")
        rows_out: list[list[str]] = []
        for child in elem.iter():
            if ns_strip(child.tag) == "Row":
                row: list[str] = []
                for cell in child:
                    if ns_strip(cell.tag) != "Cell":
                        continue
                    idx_attr = next((v for k, v in cell.attrib.items() if ns_strip(k) == "Index"), None)
                    if idx_attr and idx_attr.isdigit():
                        target = int(idx_attr) - 1
                        while len(row) < target and len(row) < MAX_WORKBOOK_COLS:
                            row.append("")
                    val = "".join(t.text or "" for t in cell.iter() if ns_strip(t.tag) == "Data")
                    if len(row) < MAX_WORKBOOK_COLS:
                        row.append(_clean_text(val).strip())
                if any(row):
                    rows_out.append(row)
        if rows_out:
            sheets.append(
                _grid_rows_to_sheet(
                    name=name,
                    sheet_index=len(sheets) + 1,
                    rows_grid=rows_out,
                    preview_row_cap=preview_row_cap,
                    preview_col_cap=preview_col_cap,
                )
            )
    return {"sheetTotal": len(sheets), "sheets": sheets, "warnings": []}


def _ole2_extract_workbook_stream(raw: bytes) -> bytes | None:
    if len(raw) < 512 or not raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return None
    sec_shift = struct.unpack_from("<H", raw, 30)[0]
    if sec_shift not in (9, 12):
        return None
    sec_size = 1 << sec_shift
    first_dir_sec = struct.unpack_from("<i", raw, 48)[0]
    difat = list(struct.unpack_from("<109i", raw, 76))
    fat: list[int] = []
    for sec_id in difat:
        if sec_id < 0:
            continue
        off = 512 + sec_id * sec_size
        if off + sec_size > len(raw):
            break
        fat.extend(struct.unpack_from(f"<{sec_size // 4}i", raw, off))

    def read_chain(start_sec: int, max_bytes: int = MAX_XML_MEMBER_BYTES) -> bytes:
        out = bytearray()
        cur = start_sec
        seen: set[int] = set()
        while 0 <= cur < len(fat) and cur not in seen and len(out) < max_bytes:
            seen.add(cur)
            off = 512 + cur * sec_size
            if off + sec_size > len(raw):
                break
            out.extend(raw[off : off + sec_size])
            cur = fat[cur]
        return bytes(out)

    dir_bytes = read_chain(first_dir_sec, 512 * 1024)
    for pos in range(0, len(dir_bytes) - 127, 128):
        entry = dir_bytes[pos : pos + 128]
        name_len = struct.unpack_from("<H", entry, 64)[0]
        if not 2 <= name_len <= 64:
            continue
        name = entry[: name_len - 2].decode("utf-16le", errors="ignore").lower()
        if name in ("workbook", "book"):
            start_sec = struct.unpack_from("<i", entry, 116)[0]
            size = struct.unpack_from("<I", entry, 120)[0]
            if start_sec >= 0 and size > 0:
                return read_chain(start_sec, min(size + sec_size, MAX_XML_MEMBER_BYTES))[:size]
    return None


def _decode_biff_rk(rk: int) -> str:
    is_div100 = bool(rk & 0x01)
    is_int = bool(rk & 0x02)
    if is_int:
        val = float(rk >> 2 if rk < 0x80000000 else -((0x100000000 - rk) >> 2))
    else:
        val = struct.unpack("<d", b"\x00\x00\x00\x00" + struct.pack("<I", rk & 0xFFFFFFFC))[0]
    if is_div100:
        val /= 100.0
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _extract_biff8_xls_workbook(
    raw: bytes,
    *,
    preview_row_cap: int,
    preview_col_cap: int,
) -> dict[str, Any]:
    try:
        stream = _ole2_extract_workbook_stream(raw)
    except (struct.error, IndexError, ValueError) as error:
        raise AiError("旧版 .xls 文件结构损坏，无法解析", "invalid_document", 400) from error
    if not stream:
        raise AiError("无法从旧版 .xls 文件中定位工作簿数据流", "invalid_document", 400)

    def iter_records(buf: bytes, start: int = 0):
        pos = start
        n = len(buf)
        while pos + 4 <= n:
            rec_id, rec_len = struct.unpack_from("<HH", buf, pos)
            pos += 4
            if pos + rec_len > n:
                break
            yield rec_id, buf[pos : pos + rec_len], pos - 4
            pos += rec_len

    sst: list[str] = []
    sheets_meta: list[tuple[str, int]] = []
    pos = 0
    n = len(stream)
    try:
        while pos + 4 <= n:
            rec_id, rec_len = struct.unpack_from("<HH", stream, pos)
            pos += 4
            if pos + rec_len > n:
                break
            rec_data = stream[pos : pos + rec_len]
            pos += rec_len
            if rec_id == 0x0085 and len(rec_data) >= 8:  # BOUNDSHEET
                bof_off = struct.unpack_from("<I", rec_data, 0)[0]
                slen = rec_data[6]
                flags = rec_data[7]
                if flags & 0x01:
                    sname = rec_data[8 : 8 + slen * 2].decode("utf-16le", errors="replace")
                else:
                    sname = rec_data[8 : 8 + slen].decode("latin1", errors="replace")
                sheets_meta.append((_clean_text(sname).strip() or f"Sheet{len(sheets_meta) + 1}", bof_off))
            elif rec_id == 0x00FC and len(rec_data) >= 8:  # SST (+ CONTINUE)
                chunks = [rec_data]
                while pos + 4 <= n:
                    nid, nlen = struct.unpack_from("<HH", stream, pos)
                    if nid != 0x003C or pos + 4 + nlen > n:
                        break
                    chunks.append(stream[pos + 4 : pos + 4 + nlen])
                    pos += 4 + nlen
                total_unique = struct.unpack_from("<I", chunks[0], 4)[0]
                ci, co = 0, 8

                def read_bytes_raw(cnt: int) -> bytes:
                    nonlocal ci, co
                    out = bytearray()
                    while len(out) < cnt and ci < len(chunks):
                        avail = len(chunks[ci]) - co
                        take = min(cnt - len(out), avail)
                        out.extend(chunks[ci][co : co + take])
                        co += take
                        if co >= len(chunks[ci]):
                            ci += 1
                            co = 0
                    return bytes(out)

                for _ in range(min(total_unique, 50_000)):
                    hdr = read_bytes_raw(3)
                    if len(hdr) < 3:
                        break
                    cch, flags = struct.unpack("<HB", hdr)
                    is_utf16 = bool(flags & 0x01)
                    rt_runs_b = read_bytes_raw(2) if (flags & 0x08) else b""
                    rt_runs = struct.unpack("<H", rt_runs_b)[0] if len(rt_runs_b) == 2 else 0
                    ext_len_b = read_bytes_raw(4) if (flags & 0x04) else b""
                    ext_len = struct.unpack("<I", ext_len_b)[0] if len(ext_len_b) == 4 else 0
                    chars: list[str] = []
                    rem = cch
                    while rem > 0 and ci < len(chunks):
                        if co >= len(chunks[ci]):
                            ci += 1
                            co = 0
                            if ci >= len(chunks):
                                break
                            is_utf16 = bool(chunks[ci][0] & 0x01)
                            co = 1
                        bpc = 2 if is_utf16 else 1
                        avail_chars = (len(chunks[ci]) - co) // bpc
                        if avail_chars <= 0:
                            ci += 1
                            co = 0
                            continue
                        take = min(rem, avail_chars)
                        seg = chunks[ci][co : co + take * bpc]
                        co += take * bpc
                        chars.append(seg.decode("utf-16le" if is_utf16 else "latin1", errors="replace"))
                        rem -= take
                    if rt_runs:
                        read_bytes_raw(rt_runs * 4)
                    if ext_len:
                        read_bytes_raw(ext_len)
                    sst.append(_clean_text("".join(chars)).strip())
            elif rec_id == 0x000A:  # EOF of workbook globals
                break

        sheets: list[dict[str, Any]] = []
        for sname, bof_off in sheets_meta[:MAX_SHEETS]:
            grid: dict[int, dict[int, str]] = {}
            last_formula_rc: tuple[int, int] | None = None
            for rec_id, data, _ in iter_records(stream, bof_off):
                if rec_id == 0x000A:  # EOF
                    break
                if rec_id == 0x00FD and len(data) >= 10:  # LABELSST
                    r, c, _, idx = struct.unpack_from("<HHHI", data, 0)
                    if c < MAX_WORKBOOK_COLS and idx < len(sst):
                        grid.setdefault(r, {})[c] = sst[idx]
                elif rec_id == 0x0204 and len(data) >= 8:  # LABEL
                    r, c, _, slen = struct.unpack_from("<HHHH", data, 0)
                    if c < MAX_WORKBOOK_COLS:
                        flags = data[8] if len(data) > 8 else 0
                        val = (
                            data[9 : 9 + slen * 2].decode("utf-16le", errors="replace")
                            if (flags & 0x01)
                            else data[9 : 9 + slen].decode("latin1", errors="replace")
                        )
                        grid.setdefault(r, {})[c] = _clean_text(val).strip()
                elif rec_id == 0x0203 and len(data) >= 14:  # NUMBER
                    r, c, _, num = struct.unpack_from("<HHHd", data, 0)
                    if c < MAX_WORKBOOK_COLS:
                        sval = str(int(round(num))) if abs(num - round(num)) < 1e-9 else f"{num:.4f}".rstrip("0").rstrip(".")
                        grid.setdefault(r, {})[c] = sval
                elif rec_id == 0x027E and len(data) >= 10:  # RK
                    r, c, _, rk = struct.unpack_from("<HHHI", data, 0)
                    if c < MAX_WORKBOOK_COLS:
                        grid.setdefault(r, {})[c] = _decode_biff_rk(rk)
                elif rec_id == 0x00BD and len(data) >= 6:  # MULRK
                    r, c_first = struct.unpack_from("<HH", data, 0)
                    c_last = struct.unpack_from("<H", data, len(data) - 2)[0]
                    offset = 4
                    for c in range(c_first, min(c_last + 1, MAX_WORKBOOK_COLS)):
                        if offset + 6 > len(data) - 2:
                            break
                        _, rk = struct.unpack_from("<HI", data, offset)
                        grid.setdefault(r, {})[c] = _decode_biff_rk(rk)
                        offset += 6
                elif rec_id == 0x0006 and len(data) >= 14:  # FORMULA cached value
                    r, c = struct.unpack_from("<HH", data, 0)
                    if data[12:14] == b"\xff\xff":
                        if data[6] == 0:
                            last_formula_rc = (r, c)
                    else:
                        num = struct.unpack_from("<d", data, 6)[0]
                        if c < MAX_WORKBOOK_COLS:
                            sval = str(int(round(num))) if abs(num - round(num)) < 1e-9 else f"{num:.4f}".rstrip("0").rstrip(".")
                            grid.setdefault(r, {})[c] = sval
                elif rec_id == 0x0207 and last_formula_rc and len(data) >= 3:  # STRING (formula result)
                    slen, flags = struct.unpack_from("<HB", data, 0)
                    r, c = last_formula_rc
                    last_formula_rc = None
                    if c < MAX_WORKBOOK_COLS:
                        val = (
                            data[3 : 3 + slen * 2].decode("utf-16le", errors="replace")
                            if (flags & 0x01)
                            else data[3 : 3 + slen].decode("latin1", errors="replace")
                        )
                        grid.setdefault(r, {})[c] = _clean_text(val).strip()
            if not grid:
                continue
            sorted_r = sorted(grid.keys())
            max_col = max((max(row.keys()) for row in grid.values() if row), default=0)
            rows_out = [[grid[r].get(c, "") for c in range(max_col + 1)] for r in sorted_r]
            rows_out = [row for row in rows_out if any(row)]
            if rows_out:
                sheets.append(
                    _grid_rows_to_sheet(
                        name=sname,
                        sheet_index=len(sheets) + 1,
                        rows_grid=rows_out,
                        preview_row_cap=preview_row_cap,
                        preview_col_cap=preview_col_cap,
                    )
                )
    except (struct.error, IndexError, ValueError) as error:
        raise AiError("旧版 .xls 文件记录损坏或截断，无法解析", "invalid_document", 400) from error
    return {"sheetTotal": len(sheets), "sheets": sheets, "warnings": []}


def extract_spreadsheet_workbook(
    raw: bytes,
    *,
    file_name: str,
    mime_type: str = "",
    preview_row_cap: int = DEFAULT_MAX_ROWS_PER_SHEET,
    preview_col_cap: int = DEFAULT_MAX_COLS,
) -> dict[str, Any]:
    """Extract full spreadsheet workbook rows, coordinates, cached values and formulas."""
    kind, _ = detect_document_kind(file_name, mime_type)
    if kind == "xlsx":
        return _extract_xlsx_workbook(raw, preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
    if kind == "csv":
        return _extract_csv_workbook(raw, file_name=file_name, preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
    if kind == "xls":
        if raw.startswith(b"PK\x03\x04"):
            return _extract_xlsx_workbook(raw, preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
        if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return _extract_biff8_xls_workbook(raw, preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
        head_sample = _decode_text_bytes(raw[:4096]).lstrip()
        if "<Workbook" in head_sample or "schemas-microsoft-com:office:spreadsheet" in head_sample:
            return _extract_spreadsheetml_xls_workbook(raw, preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
        if re.search(r"<(?:html|table|tr)\b", head_sample, re.IGNORECASE):
            return _extract_html_xls_workbook(_decode_text_bytes(raw), preview_row_cap=preview_row_cap, preview_col_cap=preview_col_cap)
        raise AiError("不支持的旧版 .xls 文件格式或已加密", "invalid_document", 400)
    raise AiError("当前文件不是电子表格类型", "invalid_document", 400)


def _render_workbook_preview(
    workbook: dict[str, Any],
    *,
    max_chars: int,
    max_rows_per_sheet: int,
    summary_suffix: str = "",
) -> dict[str, Any]:
    sheet_total = workbook["sheetTotal"]
    sheets = workbook["sheets"]
    warnings = list(workbook.get("warnings") or [])
    sections: list[dict[str, Any]] = []
    sheet_summaries: list[dict[str, Any]] = []
    total_rows = 0
    truncated = sheet_total > MAX_SHEETS

    for sheet in sheets:
        summary = sheet["summary"]
        sheet_summaries.append(summary)
        rows = sheet["rows"]
        total_rows += summary["totalRows"]
        if summary["truncatedRows"] > 0 or summary["truncatedCols"] > 0:
            truncated = True
        col_cap = min(summary["totalCols"], DEFAULT_MAX_COLS)
        header_vals = summary["headers"][:col_cap]
        data_row_objs = rows[1:] if len(rows) > 1 else []
        preview_row_objs = data_row_objs[:max_rows_per_sheet]
        first_truncated_row = (
            data_row_objs[max_rows_per_sheet]["rowNumber"]
            if len(data_row_objs) > max_rows_per_sheet
            else None
        )
        preview_grid: list[list[str]] = []
        for row_obj in preview_row_objs:
            vals = [""] * col_cap
            for cell in row_obj["cells"]:
                c0 = cell["col"] - 1
                if 0 <= c0 < col_cap:
                    if cell["formula"] and not cell["hasCachedValue"]:
                        vals[c0] = f"[无缓存公式:{cell['formula']}]"
                    else:
                        vals[c0] = cell["displayValue"]
            preview_grid.append(vals)

        boundary_line = _format_spreadsheet_boundary(
            sheet_total,
            summary,
            len(preview_grid),
            first_truncated_row,
        )
        table_md = _md_table(header_vals, preview_grid) if rows else "（空表）"
        sections.append({
            "heading": summary["name"],
            "page": summary["sheetIndex"],
            "text": f"{boundary_line}\n{table_md}",
        })

    full_text = "\n\n".join(f"## {sec['heading']}\n{sec['text']}" for sec in sections).strip()
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（表格预览已按字符上限截断，严禁将预览行求和充当全表汇总，请调用 inspect_chat_attachment 做全表计算）"
        truncated = True
    if truncated:
        warnings.append("表格预览已按行列上限截断；如需全表汇总、极值、分组或查看截断后行与公式，请调用 inspect_chat_attachment 工具。")
    summary_label = f"{sheet_total}个工作表 · 共{total_rows}行"
    if summary_suffix:
        summary_label += f"（{summary_suffix}）"
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": sheet_total,
        "rowCount": total_rows,
        "sheetSummaries": sheet_summaries,
        "summary": summary_label,
        "warnings": warnings,
    }


def _parse_docx(raw: bytes, *, max_chars: int) -> dict[str, Any]:
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    sections: list[dict[str, Any]] = []
    current_heading = "正文"
    current_lines: list[str] = []
    paragraph_count = 0
    table_count = 0
    zip_budget = [0]

    def flush_section():
        nonlocal current_lines
        body = "\n".join(line for line in current_lines if line.strip()).strip()
        if body:
            sections.append({"heading": current_heading, "page": None, "text": body})
        current_lines = []

    with _safe_zip_open(raw) as zf:
        if "word/document.xml" not in zf.namelist():
            raise AiError("DOCX 缺少 word/document.xml 正文", "invalid_document", 400)
        root = _parse_safe_xml(_safe_zip_read(zf, "word/document.xml", budget=zip_budget))

    body_el = root.find(f"{W_NS}body")
    if body_el is None:
        return {"sections": [], "text": "", "truncated": False, "summary": "空文档", "warnings": ["未检测到 Word 正文内容"]}

    for child in body_el:
        tag = child.tag
        if tag == f"{W_NS}p":
            texts = []
            for node in child.iter():
                if node.tag == f"{W_NS}t" and node.text:
                    texts.append(node.text)
                elif node.tag == f"{W_NS}tab":
                    texts.append("\t")
                elif node.tag in {f"{W_NS}br", f"{W_NS}cr"}:
                    texts.append("\n")
            line = _clean_text("".join(texts)).strip()
            if not line:
                continue
            paragraph_count += 1
            style_el = child.find(f"{W_NS}pPr/{W_NS}pStyle")
            style_val = (style_el.attrib.get(f"{W_NS}val", "") if style_el is not None else "").lower()
            is_heading = (
                style_val.startswith("heading")
                or style_val.startswith("title")
                or "标题" in style_val
                or re.fullmatch(r"[1-6]", style_val) is not None
            )
            if is_heading and len(line) <= 120:
                flush_section()
                current_heading = line
            else:
                current_lines.append(line)
        elif tag == f"{W_NS}tbl":
            table_rows: list[list[str]] = []
            for tr in child.findall(f"{W_NS}tr"):
                row_cells = []
                for tc in tr.findall(f"{W_NS}tc"):
                    cell_text = "".join(t.text or "" for t in tc.iter(f"{W_NS}t"))
                    row_cells.append(_clean_text(cell_text).strip())
                if any(row_cells):
                    table_rows.append(row_cells[:DEFAULT_MAX_COLS])
                if len(table_rows) >= 80:
                    break
            if table_rows:
                table_count += 1
                header = table_rows[0]
                data_rows = table_rows[1:] if len(table_rows) > 1 else []
                current_lines.append(_md_table(header, data_rows))
    flush_section()

    chunks: list[str] = []
    for sec in sections:
        chunks.append(f"## {sec['heading']}\n{sec['text']}" if sec["heading"] != "正文" else sec["text"])
    full_text = "\n\n".join(chunks).strip()
    truncated = len(full_text) > max_chars
    if truncated:
        full_text = full_text[:max_chars].rstrip() + "\n…（文档较长，已按字符上限截断）"
    summary_parts = [f"{paragraph_count}段"]
    if table_count:
        summary_parts.append(f"{table_count}个表格")
    summary_parts.append(f"{len(full_text)}字")
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": None,
        "rowCount": None,
        "summary": " · ".join(summary_parts),
        "warnings": ["文档内容超过单次直读上限，已截取前段正文。如需全文深度处理请转入智能体。"] if truncated else [],
    }


def _parse_xlsx(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    wb = _extract_xlsx_workbook(raw, preview_row_cap=max_rows_per_sheet, preview_col_cap=DEFAULT_MAX_COLS)
    return _render_workbook_preview(wb, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)


def _parse_csv(raw: bytes, *, file_name: str, max_chars: int, max_rows: int) -> dict[str, Any]:
    wb = _extract_csv_workbook(raw, file_name=file_name, preview_row_cap=max_rows, preview_col_cap=DEFAULT_MAX_COLS)
    return _render_workbook_preview(wb, max_chars=max_chars, max_rows_per_sheet=max_rows)


def _parse_xls(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    suffix = ""
    if raw.startswith(b"PK\x03\x04"):
        wb = _extract_xlsx_workbook(raw, preview_row_cap=max_rows_per_sheet, preview_col_cap=DEFAULT_MAX_COLS)
    elif raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        wb = _extract_biff8_xls_workbook(raw, preview_row_cap=max_rows_per_sheet, preview_col_cap=DEFAULT_MAX_COLS)
        suffix = "BIFF8-XLS"
    else:
        head_sample = _decode_text_bytes(raw[:4096]).lstrip()
        if "<Workbook" in head_sample or "schemas-microsoft-com:office:spreadsheet" in head_sample:
            wb = _extract_spreadsheetml_xls_workbook(raw, preview_row_cap=max_rows_per_sheet, preview_col_cap=DEFAULT_MAX_COLS)
            suffix = "XML-XLS"
        elif re.search(r"<(?:html|table|tr)\b", head_sample, re.IGNORECASE):
            wb = _extract_html_xls_workbook(_decode_text_bytes(raw), preview_row_cap=max_rows_per_sheet, preview_col_cap=DEFAULT_MAX_COLS)
            suffix = "HTML-XLS"
        else:
            raise AiError("不支持的旧版 .xls 文件格式或已加密", "invalid_document", 400)
    return _render_workbook_preview(wb, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet, summary_suffix=suffix)


def _decode_pdf_literal(raw_bytes: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw_bytes)
    while i < n:
        ch = raw_bytes[i]
        if ch == 92 and i + 1 < n:
            nxt = raw_bytes[i + 1]
            escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12, 40: 40, 41: 41, 92: 92}
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:
                oct_digits = bytes([nxt])
                j = i + 2
                while j < min(n, i + 4) and 48 <= raw_bytes[j] <= 55:
                    oct_digits += bytes([raw_bytes[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
                continue
            if nxt in (10, 13):
                i += 2
                continue
            out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    data = bytes(out)
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="ignore")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="ignore")


_HEX_ASCII_BYTES = frozenset(b"0123456789abcdefABCDEF \t\r\n")


def _extract_pdf_text_from_stream(stream_bytes: bytes) -> str:
    """Strictly linear O(N) byte scanner for PDF BT..ET literal & hex strings (zero ReDoS)."""
    tokens: list[str] = []
    bounded = stream_bytes[:MAX_PDF_STREAM_SCAN_BYTES]
    pos = 0
    n = len(bounded)
    block_count = 0
    while pos < n and block_count < MAX_PDF_BT_BLOCKS:
        bt = bounded.find(b"BT", pos)
        if bt < 0:
            break
        et = bounded.find(b"ET", bt + 2)
        if et < 0:
            break
        block_count += 1
        block_end = min(et, bt + 2 + 512 * 1024)
        i = bt + 2
        while i < block_end:
            ch = bounded[i]
            if ch == 40:  # '(' literal string with backslash escapes & balanced parens
                depth = 1
                j = i + 1
                while j < block_end and depth > 0:
                    b = bounded[j]
                    if b == 92:  # '\\'
                        j += 2
                        continue
                    if b == 40:  # '('
                        depth += 1
                    elif b == 41:  # ')'
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                if depth == 0:
                    s = _clean_text(_decode_pdf_literal(bounded[i + 1 : j]))
                    if s:
                        tokens.append(s)
                    i = j + 1
                else:
                    # Unclosed '(' -> stop scanning this block in O(N) without rescanning
                    break
            elif ch == 60:  # '<' hex string (skip '<<' dict markers)
                if i + 1 < block_end and bounded[i + 1] == 60:
                    i += 2
                    continue
                j = i + 1
                hex_buf = bytearray()
                valid_hex = True
                while j < block_end and bounded[j] != 62:  # '>'
                    b = bounded[j]
                    if b in _HEX_ASCII_BYTES:
                        if b not in (32, 9, 13, 10):
                            hex_buf.append(b)
                    else:
                        valid_hex = False
                        break
                    j += 1
                if valid_hex and j < block_end and bounded[j] == 62 and hex_buf:
                    if len(hex_buf) % 2 == 1:
                        hex_buf.append(ord("0"))
                    try:
                        raw_tok = bytes.fromhex(hex_buf.decode("ascii"))
                    except ValueError:
                        raw_tok = b""
                    if raw_tok:
                        if raw_tok.startswith(b"\xfe\xff"):
                            s = raw_tok[2:].decode("utf-16-be", errors="ignore")
                        elif len(raw_tok) >= 2 and len(raw_tok) % 2 == 0 and (
                            raw_tok[0] == 0x00 or 0x4E <= raw_tok[0] <= 0x9F or raw_tok[0] == 0xFF
                        ):
                            s = raw_tok.decode("utf-16-be", errors="ignore")
                        else:
                            s = raw_tok.decode("latin-1", errors="ignore")
                        s = _clean_text(s)
                        if s:
                            tokens.append(s)
                    i = j + 1
                else:
                    i = j + 1
            else:
                i += 1
        pos = et + 2
    return " ".join(tokens).strip()


def _extract_pdf_dict_block(data: bytes, start_pos: int) -> bytes:
    """Linear O(n) scanner for a balanced PDF << ... >> dictionary starting at or after start_pos."""
    open_idx = data.find(b"<<", start_pos)
    if open_idx < 0:
        return b""
    depth = 0
    i = open_idx
    n = len(data)
    while i + 1 < n:
        pair = data[i : i + 2]
        if pair == b"<<":
            depth += 1
            i += 2
            continue
        if pair == b">>":
            depth -= 1
            i += 2
            if depth == 0:
                return data[open_idx:i]
            continue
        i += 1
    return data[open_idx:]


def _split_pdf_object_stream(obj_body: bytes) -> tuple[bytes, bytes | None]:
    """Return (dict_header_bytes, raw_stream_bytes_or_none) in O(n) time."""
    s_idx = obj_body.find(b"stream")
    if s_idx < 0:
        return obj_body, None
    header = obj_body[:s_idx]
    stream_start = s_idx + 6
    if stream_start < len(obj_body) and obj_body[stream_start : stream_start + 2] == b"\r\n":
        stream_start += 2
    elif stream_start < len(obj_body) and obj_body[stream_start : stream_start + 1] in (b"\n", b"\r"):
        stream_start += 1
    e_idx = obj_body.rfind(b"endstream", stream_start)
    if e_idx < 0:
        return header, None
    stream_data = obj_body[stream_start:e_idx]
    if stream_data.endswith(b"\r\n"):
        stream_data = stream_data[:-2]
    elif stream_data.endswith(b"\n") or stream_data.endswith(b"\r"):
        stream_data = stream_data[:-1]
    return header, stream_data


def _parse_pdf_objects_stdlib(raw: bytes) -> dict[int, bytes]:
    objects: dict[int, bytes] = {}
    count = 0
    for m_obj in _PDF_OBJ_RE.finditer(raw):
        if count >= MAX_PDF_OBJECTS:
            break
        obj_num = int(m_obj.group(1))
        body_start = m_obj.end()
        end_idx = raw.find(b"endobj", body_start)
        if end_idx < 0:
            continue
        objects[obj_num] = raw[body_start:end_idx]
        count += 1
    return objects


def _resolve_pdf_page_order(objects: dict[int, bytes]) -> list[int]:
    """Resolve /Type /Page object numbers in logical order."""
    page_objs: list[int] = []
    seen: set[int] = set()

    pages_roots: list[int] = []
    for num, body in objects.items():
        header, _ = _split_pdf_object_stream(body)
        if re.search(rb"/Type\s*/Pages\b", header) and not re.search(rb"/Parent\s+\d+\s+\d+\s+R", header):
            pages_roots.append(num)

    def walk(node_num: int, depth: int = 0) -> None:
        if depth > 16 or node_num in seen or len(page_objs) >= MAX_PDF_PAGES + 1:
            return
        body = objects.get(node_num)
        if not body:
            return
        header, _ = _split_pdf_object_stream(body)
        if re.search(rb"/Type\s*/Page\b(?!s)", header):
            seen.add(node_num)
            page_objs.append(node_num)
            return
        kids_pos = header.find(b"/Kids")
        if kids_pos >= 0:
            br_start = header.find(b"[", kids_pos)
            br_end = header.find(b"]", br_start) if br_start >= 0 else -1
            if br_start >= 0 and br_end > br_start:
                for ref_m in _PDF_REF_RE.finditer(header[br_start:br_end]):
                    walk(int(ref_m.group(1)), depth + 1)

    for root_num in pages_roots:
        walk(root_num)

    if not page_objs:
        for num, body in objects.items():
            header, _ = _split_pdf_object_stream(body)
            if re.search(rb"/Type\s*/Page\b(?!s)", header):
                page_objs.append(num)
    return page_objs


def _page_xobject_image_refs(page_header: bytes, objects: dict[int, bytes]) -> list[int]:
    """Find all /Subtype /Image XObject object numbers referenced by a PDF page."""
    res_block = b""
    res_pos = page_header.find(b"/Resources")
    if res_pos >= 0:
        after_res = page_header[res_pos + len(b"/Resources") :].lstrip()
        ref_m = _PDF_REF_RE.match(after_res)
        if ref_m:
            res_body = objects.get(int(ref_m.group(1)), b"")
            res_block, _ = _split_pdf_object_stream(res_body)
        elif after_res.startswith(b"<<"):
            res_block = _extract_pdf_dict_block(after_res, 0)
    if not res_block:
        return []
    xobj_block = b""
    xobj_pos = res_block.find(b"/XObject")
    if xobj_pos >= 0:
        after_xobj = res_block[xobj_pos + len(b"/XObject") :].lstrip()
        ref_m = _PDF_REF_RE.match(after_xobj)
        if ref_m:
            xobj_body = objects.get(int(ref_m.group(1)), b"")
            xobj_block, _ = _split_pdf_object_stream(xobj_body)
        elif after_xobj.startswith(b"<<"):
            xobj_block = _extract_pdf_dict_block(after_xobj, 0)
    if not xobj_block:
        return []
    img_refs: list[int] = []
    seen: set[int] = set()
    for ref_m in _PDF_REF_RE.finditer(xobj_block):
        obj_num = int(ref_m.group(1))
        if obj_num in seen:
            continue
        body = objects.get(obj_num)
        if not body:
            continue
        header, _ = _split_pdf_object_stream(body)
        if re.search(rb"/Subtype\s*/Image\b", header):
            seen.add(obj_num)
            img_refs.append(obj_num)
    return img_refs


def _page_content_stream_refs(page_header: bytes) -> list[int]:
    pos = page_header.find(b"/Contents")
    if pos < 0:
        return []
    after = page_header[pos + len(b"/Contents") :].lstrip()
    if after.startswith(b"["):
        end_br = after.find(b"]")
        slice_bytes = after[1:end_br] if end_br > 0 else after[1:256]
        return [int(m.group(1)) for m in _PDF_REF_RE.finditer(slice_bytes)]
    ref_m = _PDF_REF_RE.match(after)
    return [int(ref_m.group(1))] if ref_m else []


def _encode_png(width: int, height: int, color_type: int, raw_pixels: bytes, channels: int) -> bytes:
    stride = width * channels
    expected = stride * height
    if len(raw_pixels) < expected:
        raise AiError("PDF 图像像素流不完整，无法还原图片", "invalid_document", 400)
    scanlines = bytearray()
    for y in range(height):
        scanlines.append(0)
        start = y * stride
        scanlines.extend(raw_pixels[start : start + stride])

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(scanlines))) + chunk(b"IEND", b"")


def _extract_image_from_xobject_stdlib(obj_body: bytes, *, max_image_bytes: int, name: str) -> dict[str, Any]:
    header, stream_data = _split_pdf_object_stream(obj_body)
    if stream_data is None:
        raise AiError("PDF 图像对象缺少数据流", "invalid_document", 400)
    w_m = re.search(rb"/Width\s+(\d+)", header)
    h_m = re.search(rb"/Height\s+(\d+)", header)
    width = int(w_m.group(1)) if w_m else 0
    height = int(h_m.group(1)) if h_m else 0
    bpc_m = re.search(rb"/BitsPerComponent\s+(\d+)", header)
    bpc = int(bpc_m.group(1)) if bpc_m else 8

    if width > 0 and height > 0 and width * height > MAX_PDF_IMAGE_PIXELS:
        raise AiError("PDF 页面图像分辨率超过安全上限（防解压炸弹拦截）", "payload_too_large", 413)

    if stream_data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(stream_data) > max_image_bytes:
            raise AiError("PDF 内嵌图片大小超过安全上限", "payload_too_large", 413)
        return {
            "name": name,
            "mimeType": "image/png",
            "bytes": stream_data,
            "base64": base64.b64encode(stream_data).decode("ascii"),
            "width": width,
            "height": height,
        }

    if b"/DCTDecode" in header or stream_data.startswith(b"\xff\xd8"):
        if len(stream_data) > max_image_bytes:
            raise AiError("PDF 内嵌 JPEG 图片大小超过安全上限", "payload_too_large", 413)
        return {
            "name": name,
            "mimeType": "image/jpeg",
            "bytes": stream_data,
            "base64": base64.b64encode(stream_data).decode("ascii"),
            "width": width,
            "height": height,
        }

    if width <= 0 or height <= 0 or width > 10000 or height > 10000:
        raise AiError("PDF 内嵌图像尺寸无效或超出安全上限", "invalid_document", 400)
    if b"/DeviceGray" in header:
        channels, color_type = 1, 0
    elif b"/DeviceRGB" in header or b"/ICCBased" in header:
        channels, color_type = 3, 2
    else:
        raise AiError("该 PDF 页面图像色彩空间暂不支持直接提取，建议另存为图片上传", "unsupported_document_type", 400)
    if bpc != 8:
        raise AiError("该 PDF 页面图像位深暂不支持直接提取，建议另存为图片上传", "unsupported_document_type", 400)
    if width * height * channels > min(MAX_PDF_IMAGE_PIXELS_BYTES, max_image_bytes * 4):
        raise AiError("PDF 页面图像分辨率超过安全上限（防解压炸弹拦截）", "payload_too_large", 413)

    if b"/FlateDecode" in header:
        try:
            decomp = zlib.decompressobj()
            raw_pixels = decomp.decompress(stream_data, MAX_PDF_IMAGE_PIXELS_BYTES + 1)
            if len(raw_pixels) > MAX_PDF_IMAGE_PIXELS_BYTES or decomp.unconsumed_tail:
                raise AiError("PDF 页面图像解压体积超过安全上限", "payload_too_large", 413)
        except zlib.error as error:
            raise AiError("PDF 页面图像数据流损坏，无法解压", "invalid_document", 400) from error
    elif re.search(rb"/Filter\b", header):
        raise AiError("该 PDF 页面图像压缩编码暂不支持直接提取，建议截图或另存图片上传", "unsupported_document_type", 400)
    else:
        raw_pixels = stream_data

    png_bytes = _encode_png(width, height, color_type, raw_pixels, channels)
    if len(png_bytes) > max_image_bytes:
        raise AiError("PDF 页面转换后图片体积超过安全上限", "payload_too_large", 413)
    return {
        "name": name,
        "mimeType": "image/png",
        "bytes": png_bytes,
        "base64": base64.b64encode(png_bytes).decode("ascii"),
        "width": width,
        "height": height,
    }


def extract_pdf_page_info(raw: bytes) -> dict[str, Any]:
    """Extract per-page text, char counts, embedded image counts, and scanned/chart page indexes."""
    if not raw.startswith(b"%PDF-"):
        raise AiError("文件内容不是有效的 PDF 文档", "invalid_document", 400)
    warnings: list[str] = []
    pages: list[dict[str, Any]] = []
    page_count = 0
    truncated = False

    try:
        from pypdf import PdfReader  # type: ignore

        try:
            reader = PdfReader(io.BytesIO(raw))
            if reader.is_encrypted:
                raise AiError("该 PDF 已加密受密码保护，无法直接解析", "invalid_document", 400)
            page_count = len(reader.pages)
        except AiError:
            raise
        except Exception as error:
            raise AiError("PDF 文件结构损坏或格式受限，无法解析", "invalid_document", 400) from error

        if page_count > MAX_PDF_PAGES:
            truncated = True
            warnings.append(f"PDF 共 {page_count} 页，仅解析前 {MAX_PDF_PAGES} 页。")
        for idx, page in enumerate(reader.pages[:MAX_PDF_PAGES], start=1):
            try:
                page_text = _clean_text(page.extract_text() or "").strip()
            except Exception:
                page_text = ""
            img_count = 0
            try:
                resources = page.get("/Resources")
                if resources is not None:
                    resources = resources.get_object() if hasattr(resources, "get_object") else resources
                    xobj = resources.get("/XObject") if hasattr(resources, "get") else None
                    if xobj is not None:
                        xobj = xobj.get_object() if hasattr(xobj, "get_object") else xobj
                        for obj_ref in xobj.values():
                            obj = obj_ref.get_object() if hasattr(obj_ref, "get_object") else obj_ref
                            if getattr(obj, "get", lambda *_: None)("/Subtype") == "/Image":
                                img_count += 1
            except Exception:
                img_count = 0
            char_count = len(page_text)
            pages.append({
                "pageNumber": idx,
                "text": page_text,
                "charCount": char_count,
                "imageCount": img_count,
                "isScanned": char_count < 30 and img_count > 0,
                "hasImage": img_count > 0,
            })
    except ImportError:
        if re.search(rb"/Encrypt\b", raw[:65536] + b"\n" + raw[-65536:]):
            raise AiError("该 PDF 已加密受密码保护，无法直接解析", "invalid_document", 400)
        objects = _parse_pdf_objects_stdlib(raw)
        page_obj_nums = _resolve_pdf_page_order(objects)
        page_count = max(len(page_obj_nums), 1)
        if page_count > MAX_PDF_PAGES:
            truncated = True
            warnings.append(f"PDF 共 {page_count} 页，仅解析前 {MAX_PDF_PAGES} 页。")
        decompressed_budget = 0

        def decode_stream_obj(obj_num: int) -> str:
            nonlocal decompressed_budget, truncated
            body = objects.get(obj_num)
            if not body:
                return ""
            hdr, sdata = _split_pdf_object_stream(body)
            if sdata is None or re.search(rb"/Subtype\s*/Image\b", hdr):
                return ""
            payload = sdata
            if b"/FlateDecode" in hdr:
                try:
                    decomp = zlib.decompressobj()
                    payload = decomp.decompress(sdata, MAX_PDF_STREAM_SCAN_BYTES)
                    decompressed_budget += len(payload)
                    if decompressed_budget > MAX_ZIP_UNCOMPRESSED_BYTES:
                        truncated = True
                        return ""
                except zlib.error:
                    return ""
            return _extract_pdf_text_from_stream(payload)

        any_linked_contents = any(
            bool(_page_content_stream_refs(_split_pdf_object_stream(objects[num])[0]))
            for num in page_obj_nums[:MAX_PDF_PAGES]
        )
        any_linked_images = any(
            bool(_page_xobject_image_refs(_split_pdf_object_stream(objects[num])[0], objects))
            for num in page_obj_nums[:MAX_PDF_PAGES]
        )

        if any_linked_contents or any_linked_images:
            for idx, num in enumerate(page_obj_nums[:MAX_PDF_PAGES], start=1):
                hdr, _ = _split_pdf_object_stream(objects[num])
                content_refs = _page_content_stream_refs(hdr)
                page_texts = [decode_stream_obj(ref) for ref in content_refs]
                page_text = "\n".join(t for t in page_texts if t).strip()
                img_refs = _page_xobject_image_refs(hdr, objects)
                char_count = len(page_text)
                pages.append({
                    "pageNumber": idx,
                    "text": page_text,
                    "charCount": char_count,
                    "imageCount": len(img_refs),
                    "isScanned": char_count < 30 and len(img_refs) > 0,
                    "hasImage": len(img_refs) > 0,
                })
        else:
            extracted_streams: list[str] = []
            orphan_images = 0
            for num, body in objects.items():
                hdr, sdata = _split_pdf_object_stream(body)
                if sdata is None:
                    continue
                if re.search(rb"/Subtype\s*/Image\b", hdr):
                    orphan_images += 1
                    continue
                text_chunk = decode_stream_obj(num)
                if text_chunk:
                    extracted_streams.append(text_chunk)
            total_slots = max(page_count, len(extracted_streams))
            for idx in range(1, min(total_slots, MAX_PDF_PAGES) + 1):
                page_text = extracted_streams[idx - 1] if idx - 1 < len(extracted_streams) else ""
                img_cnt = orphan_images if idx == 1 else 0
                char_count = len(page_text)
                pages.append({
                    "pageNumber": idx,
                    "text": page_text,
                    "charCount": char_count,
                    "imageCount": img_cnt,
                    "isScanned": char_count < 30 and img_cnt > 0,
                    "hasImage": img_cnt > 0,
                })

    scanned_pages = [p["pageNumber"] for p in pages if p["isScanned"]]
    chart_or_image_pages = [p["pageNumber"] for p in pages if p["hasImage"]]
    scanned_or_chart_pages = sorted(set(scanned_pages) | set(chart_or_image_pages))
    return {
        "pageCount": page_count,
        "pages": pages,
        "scannedPages": scanned_pages,
        "chartOrImagePages": chart_or_image_pages,
        "scannedOrChartPages": scanned_or_chart_pages,
        "truncated": truncated,
        "warnings": warnings,
    }


def extract_pdf_page_images(
    raw_bytes: bytes,
    page_number: int,
    *,
    max_images: int = 2,
    max_image_bytes: int = 4 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Safely extract embedded raster images from a specific 1-based PDF page with bomb guards."""
    if not raw_bytes.startswith(b"%PDF-"):
        raise AiError("文件内容不是有效的 PDF 文档", "invalid_document", 400)
    if type(page_number) is not int or page_number < 1 or page_number > MAX_PDF_PAGES:
        raise AiError(f"页码必须在 1 到 {MAX_PDF_PAGES} 之间", "invalid_request", 400)
    max_images = max(1, min(4, int(max_images)))

    try:
        from pypdf import PdfReader  # type: ignore

        try:
            reader = PdfReader(io.BytesIO(raw_bytes))
            if reader.is_encrypted:
                raise AiError("该 PDF 已加密受密码保护，无法提取图像", "invalid_document", 400)
            if page_number > len(reader.pages):
                raise AiError(f"页码超出范围：该 PDF 共 {len(reader.pages)} 页", "invalid_request", 400)
            page = reader.pages[page_number - 1]
        except AiError:
            raise
        except Exception as error:
            raise AiError("PDF 结构损坏，无法提取页面图像", "invalid_document", 400) from error

        # Bounded XObject inspection BEFORE decompressing any image stream
        extracted: list[dict[str, Any]] = []
        try:
            resources = page.get("/Resources")
            if resources is not None:
                resources = resources.get_object() if hasattr(resources, "get_object") else resources
                xobj = resources.get("/XObject") if hasattr(resources, "get") else None
                if xobj is not None:
                    xobj = xobj.get_object() if hasattr(xobj, "get_object") else xobj
                    for idx, (xname, obj_ref) in enumerate(list(xobj.items()), start=1):
                        if len(extracted) >= max_images:
                            break
                        obj = obj_ref.get_object() if hasattr(obj_ref, "get_object") else obj_ref
                        if getattr(obj, "get", lambda *_: None)("/Subtype") != "/Image":
                            continue
                        w = int(obj.get("/Width") or 0)
                        h = int(obj.get("/Height") or 0)
                        if w > 0 and h > 0 and w * h > MAX_PDF_IMAGE_PIXELS:
                            raise AiError("PDF 页面图像分辨率超过安全上限（防解压炸弹拦截）", "payload_too_large", 413)
                        raw_stream = getattr(obj, "_data", None)
                        if not isinstance(raw_stream, (bytes, bytearray)):
                            raise AiError("PDF 页面图像对象缺少原始数据流", "invalid_document", 400)
                        if len(raw_stream) > max_image_bytes * 2:
                            raise AiError("PDF 页面图像原始数据流超过安全上限", "payload_too_large", 413)
                        raw_filter = obj.get("/Filter")
                        if raw_filter is not None and hasattr(raw_filter, "get_object"):
                            raw_filter = raw_filter.get_object()
                        if raw_filter is None:
                            flt_name = ""
                        elif isinstance(raw_filter, (str, bytes)):
                            flt_name = raw_filter.decode("latin-1", errors="ignore") if isinstance(raw_filter, bytes) else raw_filter
                        elif hasattr(raw_filter, "__len__") and hasattr(raw_filter, "__getitem__"):
                            if len(raw_filter) == 0:
                                flt_name = ""
                            elif len(raw_filter) == 1:
                                first_flt = raw_filter[0]
                                if hasattr(first_flt, "get_object"):
                                    first_flt = first_flt.get_object()
                                flt_name = str(first_flt)
                            else:
                                raise AiError("PDF 图像压缩滤镜不受支持", "unsupported_document_type", 400)
                        else:
                            flt_name = str(raw_filter)

                        if flt_name == "/DCTDecode":
                            data = bytes(raw_stream)
                            if len(data) > max_image_bytes:
                                raise AiError("PDF 内嵌 JPEG 图片大小超过安全上限", "payload_too_large", 413)
                            extracted.append({
                                "name": _safe_filename(str(xname).lstrip("/") or f"page-{page_number}-img-{idx}"),
                                "mimeType": "image/jpeg",
                                "bytes": data,
                                "base64": base64.b64encode(data).decode("ascii"),
                                "width": w,
                                "height": h,
                            })
                            continue
                        if flt_name == "/FlateDecode":
                            decomp = zlib.decompressobj()
                            data = decomp.decompress(bytes(raw_stream), MAX_PDF_IMAGE_PIXELS_BYTES + 1)
                            if len(data) > MAX_PDF_IMAGE_PIXELS_BYTES or decomp.unconsumed_tail:
                                raise AiError("PDF 页面图像解压体积超过安全上限（防解压炸弹拦截）", "payload_too_large", 413)
                        elif flt_name == "":
                            data = bytes(raw_stream)
                            if len(data) > MAX_PDF_IMAGE_PIXELS_BYTES:
                                raise AiError("PDF 页面图像体积超过安全上限", "payload_too_large", 413)
                        else:
                            raise AiError("PDF 图像压缩滤镜不受支持", "unsupported_document_type", 400)
                        if data.startswith(b"\x89PNG\r\n\x1a\n"):
                            mime = "image/png"
                        elif data.startswith(b"\xff\xd8"):
                            mime = "image/jpeg"
                        else:
                            cs = str(obj.get("/ColorSpace") or "")
                            bpc = int(obj.get("/BitsPerComponent") or 8)
                            if w > 0 and h > 0 and bpc == 8 and ("DeviceRGB" in cs or "DeviceGray" in cs):
                                ch, ctype = (1, 0) if "DeviceGray" in cs else (3, 2)
                                data = _encode_png(w, h, ctype, data, ch)
                                mime = "image/png"
                            else:
                                try:
                                    from PIL import Image  # type: ignore

                                    Image.MAX_IMAGE_PIXELS = MAX_PDF_IMAGE_PIXELS
                                    im = Image.open(io.BytesIO(data))
                                    if im.width * im.height > MAX_PDF_IMAGE_PIXELS:
                                        raise AiError("PDF 页面图像分辨率超过安全上限", "payload_too_large", 413)
                                    out_buf = io.BytesIO()
                                    im.save(out_buf, format="PNG")
                                    data = out_buf.getvalue()
                                    mime = "image/png"
                                except AiError:
                                    raise
                                except Exception as error:
                                    raise AiError("该 PDF 页面图像格式需另存为 PNG/JPEG 后识图", "unsupported_document_type", 400) from error
                        if len(data) > max_image_bytes:
                            raise AiError("PDF 页面图像大小超过安全上限", "payload_too_large", 413)
                        extracted.append({
                            "name": _safe_filename(str(xname).lstrip("/") or f"page-{page_number}-img-{idx}"),
                            "mimeType": mime,
                            "bytes": data,
                            "base64": base64.b64encode(data).decode("ascii"),
                            "width": w,
                            "height": h,
                        })
        except AiError:
            raise
        except Exception as error:
            raise AiError("PDF 页面图像结构损坏，无法提取", "invalid_document", 400) from error
        return extracted
    except ImportError:
        if re.search(rb"/Encrypt\b", raw_bytes[:65536] + b"\n" + raw_bytes[-65536:]):
            raise AiError("该 PDF 已加密受密码保护，无法提取图像", "invalid_document", 400)
        objects = _parse_pdf_objects_stdlib(raw_bytes)
        page_obj_nums = _resolve_pdf_page_order(objects)
        page_count = max(len(page_obj_nums), 1)
        if page_number > page_count:
            raise AiError(f"页码超出范围：该 PDF 共 {page_count} 页", "invalid_request", 400)

        img_obj_nums: list[int] = []
        if page_obj_nums:
            hdr, _ = _split_pdf_object_stream(objects[page_obj_nums[page_number - 1]])
            img_obj_nums = _page_xobject_image_refs(hdr, objects)
        if not img_obj_nums and page_number == 1:
            any_linked = any(
                bool(_page_xobject_image_refs(_split_pdf_object_stream(objects[n])[0], objects))
                for n in page_obj_nums
            )
            if not any_linked:
                for num, body in objects.items():
                    hdr, _ = _split_pdf_object_stream(body)
                    if re.search(rb"/Subtype\s*/Image\b", hdr):
                        img_obj_nums.append(num)

        extracted_stdlib: list[dict[str, Any]] = []
        for idx, obj_num in enumerate(img_obj_nums[:max_images], start=1):
            extracted_stdlib.append(
                _extract_image_from_xobject_stdlib(
                    objects[obj_num],
                    max_image_bytes=max_image_bytes,
                    name=f"page-{page_number}-img-{idx}",
                )
            )
        return extracted_stdlib


def _parse_pdf(raw: bytes, *, max_chars: int) -> dict[str, Any]:
    info = extract_pdf_page_info(raw)
    page_count = info["pageCount"]
    warnings = list(info["warnings"])
    truncated = bool(info["truncated"])
    sections: list[dict[str, Any]] = []

    for p in info["pages"]:
        page_num = p["pageNumber"]
        page_text = p["text"]
        img_count = p["imageCount"]
        char_count = p["charCount"]
        parts: list[str] = []
        if page_text:
            parts.append(page_text)
        if img_count > 0:
            parts.append(
                f"[第 {page_num} 页含内嵌图像/扫描内容（提取文字 {char_count} 字，图像 {img_count} 张），"
                f'如需读取图中数字/文字可调用 inspect_chat_attachment(action="pdf_page_vision", pageNumber={page_num})]'
            )
        if parts:
            sections.append({"heading": f"第 {page_num} 页", "page": page_num, "text": "\n".join(parts)})

    full_text = "\n\n".join(f"### {sec['heading']}\n{sec['text']}" for sec in sections).strip()
    if info["scannedPages"]:
        warnings.append(
            f"检测到扫描/图片页（第 {', '.join(str(p) for p in info['scannedPages'][:10])} 页），可调用 inspect_chat_attachment(action=\"pdf_page_vision\") 按页识图。"
        )
    elif not full_text:
        warnings.append("未能从该 PDF 提取到可检索文本（可能是扫描图片版或特殊字体编码），建议调用按页识图或截图直接识图。")
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（PDF 较长，已按字符上限截断）"
        truncated = True
    summary_parts = [f"{page_count}页"]
    if info["scannedOrChartPages"]:
        summary_parts.append(f"含图/扫描页{len(info['scannedOrChartPages'])}页")
    if full_text:
        summary_parts.append(f"{len(full_text)}字")
    else:
        summary_parts.append("无内嵌文本")
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": page_count,
        "sheetCount": None,
        "rowCount": None,
        "scannedPages": info["scannedPages"],
        "chartOrImagePages": info["chartOrImagePages"],
        "scannedOrChartPages": info["scannedOrChartPages"],
        "pdfPages": [
            {
                "pageNumber": p["pageNumber"],
                "charCount": p["charCount"],
                "imageCount": p["imageCount"],
                "isScanned": p["isScanned"],
                "hasImage": p["hasImage"],
            }
            for p in info["pages"]
        ],
        "summary": " · ".join(summary_parts),
        "warnings": warnings,
    }


def _parse_plain_text(raw: bytes, *, file_name: str, max_chars: int) -> dict[str, Any]:
    decoded = _clean_text(_decode_text_bytes(raw)).strip()
    warnings: list[str] = []
    if file_name.lower().endswith(".json"):
        try:
            parsed = json.loads(decoded)
            decoded = json.dumps(strip_null_bytes(parsed), ensure_ascii=False, indent=2)
        except ValueError:
            warnings.append("JSON 格式不完整，已按纯文本读取。")

    sections: list[dict[str, Any]] = []
    current_heading = "正文"
    buf: list[str] = []
    for line in decoded.splitlines():
        m_head = re.match(r"^(#{1,6})\s+(.+)$", line.strip())
        if m_head:
            body = "\n".join(buf).strip()
            if body:
                sections.append({"heading": current_heading, "page": None, "text": body})
            current_heading = m_head.group(2).strip()[:120]
            buf = []
        else:
            buf.append(line)
    tail = "\n".join(buf).strip()
    if tail:
        sections.append({"heading": current_heading, "page": None, "text": tail})

    truncated = len(decoded) > max_chars
    out_text = decoded[:max_chars].rstrip() + "\n…（文本较长，已截断）" if truncated else decoded
    if truncated:
        warnings.append("文本长度超过单次直读上限，已截取前段。")
    line_count = len(decoded.splitlines()) if decoded else 0
    return {
        "sections": sections,
        "text": out_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": None,
        "rowCount": line_count,
        "summary": f"{line_count}行 · {len(out_text)}字",
        "warnings": warnings,
    }


def detect_document_kind(file_name: str, mime_type: str = "") -> tuple[str, str]:
    ext = Path(file_name or "").suffix.lower()
    if ext in _EXTENSION_KIND:
        return _EXTENSION_KIND[ext]
    norm_mime = (mime_type or "").split(";")[0].strip().lower()
    if norm_mime in _MIME_KIND:
        return _MIME_KIND[norm_mime], norm_mime
    raise AiError(
        "暂不支持该文档格式；Chat 直读支持 PDF、DOCX、XLSX/XLS、CSV/TSV、TXT/MD/JSON/YAML。",
        "unsupported_document_type",
        400,
    )


def parse_document(
    raw_bytes: bytes,
    *,
    file_name: str,
    mime_type: str = "",
    max_bytes: int = PARSER_HARD_MAX_BYTES,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_rows_per_sheet: int = DEFAULT_MAX_ROWS_PER_SHEET,
) -> dict[str, Any]:
    """Parse an uploaded document safely without touching DB or holding locks."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise AiError("文档内容不能为空", "invalid_document", 400)
    raw = bytes(raw_bytes)
    if len(raw) > max_bytes:
        raise AiError(f"单个文档大小超过 {max_bytes // (1024 * 1024)} MiB 上限", "payload_too_large", 413)
    safe_name = _safe_filename(file_name)
    kind, resolved_mime = detect_document_kind(safe_name, mime_type)
    sha = hashlib.sha256(raw).hexdigest()

    try:
        if kind == "docx":
            parsed = _parse_docx(raw, max_chars=max_chars)
        elif kind == "xlsx":
            parsed = _parse_xlsx(raw, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
        elif kind == "xls":
            parsed = _parse_xls(raw, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
        elif kind == "csv":
            parsed = _parse_csv(raw, file_name=safe_name, max_chars=max_chars, max_rows=max_rows_per_sheet)
        elif kind == "pdf":
            parsed = _parse_pdf(raw, max_chars=max_chars)
        else:
            parsed = _parse_plain_text(raw, file_name=safe_name, max_chars=max_chars)
    except AiError:
        raise
    except (zipfile.BadZipFile, zlib.error, csv.Error, struct.error, IndexError, EOFError, RuntimeError, ET.ParseError) as error:
        raise AiError("文档损坏、加密或格式异常，无法解析", "invalid_document", 400) from error

    return strip_null_bytes({
        "name": safe_name,
        "kind": kind,
        "docKind": storage_doc_kind(kind),
        "mimeType": resolved_mime,
        "sizeBytes": len(raw),
        "sha256": sha,
        **parsed,
    })


def _extract_item_bytes(item: dict[str, Any], *, max_bytes: int) -> tuple[bytes, str, str]:
    if not isinstance(item, dict):
        raise AiError("文档附件项格式无效", "invalid_document", 400)
    raw_name = item.get("name") or item.get("fileName") or "document.txt"
    if not isinstance(raw_name, str):
        raise AiError("文档名称必须是字符串", "invalid_document", 400)
    mime_type = str(item.get("mimeType") or "")[:120]
    raw_bytes = item.get("rawBytes")
    if raw_bytes is None:
        raw_bytes = item.get("bytes")
    if isinstance(raw_bytes, (bytes, bytearray)):
        raw = bytes(raw_bytes)
    else:
        encoded = item.get("base64")
        max_b64 = (max_bytes + 2) // 3 * 4
        if not isinstance(encoded, str) or not encoded:
            raise AiError("文档内容不能为空", "invalid_document", 400)
        if len(encoded) > max_b64:
            raise AiError(f"单个文档大小超过 {max_bytes // (1024 * 1024)} MiB 上限", "payload_too_large", 413)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as error:
            raise AiError("文档内容不是有效的 base64 编码", "invalid_document", 400) from error
    if not 0 < len(raw) <= max_bytes:
        raise AiError(f"单个文档大小超过 {max_bytes // (1024 * 1024)} MiB 上限", "payload_too_large", 413)
    return raw, raw_name, mime_type


def parse_attachment_detailed(
    item: dict[str, Any],
    *,
    max_bytes: int = CHAT_DOCUMENT_MAX_BYTES,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_rows_per_sheet: int = DEFAULT_MAX_ROWS_PER_SHEET,
) -> dict[str, Any]:
    """Parse one attachment item and produce both preview text and compact storage metadata."""
    raw, raw_name, mime_type = _extract_item_bytes(item, max_bytes=max_bytes)
    parsed = parse_document(
        raw,
        file_name=raw_name,
        mime_type=mime_type,
        max_bytes=max_bytes,
        max_chars=max_chars,
        max_rows_per_sheet=max_rows_per_sheet,
    )
    storage_summary: dict[str, Any] = {
        "summary": parsed.get("summary", ""),
        "truncated": bool(parsed.get("truncated")),
        "docKind": parsed["docKind"],
        "parserKind": parsed["kind"],
    }
    if parsed["docKind"] == "spreadsheet":
        storage_summary["sheetCount"] = parsed.get("sheetCount") or 0
        storage_summary["rowCount"] = parsed.get("rowCount") or 0
        storage_summary["sheets"] = [
            {
                "name": s["name"],
                "totalRows": s["totalRows"],
                "dataRows": s["dataRows"],
                "totalCols": s["totalCols"],
                "headers": s["headers"][:DEFAULT_MAX_COLS],
                "previewRowCap": s["previewRowCap"],
                "previewColCap": s["previewColCap"],
                "truncatedRows": s["truncatedRows"],
                "truncatedCols": s["truncatedCols"],
                "formulaCellCount": s["formulaCellCount"],
                "uncachedFormulaCount": s["uncachedFormulaCount"],
                "uncachedFormulaCells": s["uncachedFormulaCells"][:15],
            }
            for s in (parsed.get("sheetSummaries") or [])[:MAX_SHEETS]
        ]
    elif parsed["docKind"] == "pdf":
        storage_summary["pageCount"] = parsed.get("pageCount") or 0
        storage_summary["scannedPages"] = (parsed.get("scannedPages") or [])[:30]
        storage_summary["chartOrImagePages"] = (parsed.get("chartOrImagePages") or [])[:30]
        storage_summary["scannedOrChartPages"] = (parsed.get("scannedOrChartPages") or [])[:30]
    else:
        storage_summary["rowCount"] = parsed.get("rowCount")
        storage_summary["sectionCount"] = len(parsed.get("sections") or [])

    parsed["storageSummary"] = strip_null_bytes(storage_summary)
    return parsed


def parse_single_attachment(
    item: dict[str, Any],
    *,
    max_bytes: int = CHAT_DOCUMENT_MAX_BYTES,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_rows_per_sheet: int = DEFAULT_MAX_ROWS_PER_SHEET,
) -> dict[str, Any]:
    """Backwards-compatible single-attachment parser."""
    return parse_attachment_detailed(
        item,
        max_bytes=max_bytes,
        max_chars=max_chars,
        max_rows_per_sheet=max_rows_per_sheet,
    )


def parse_attachments(
    raw_files: list[dict[str, Any]],
    *,
    max_count: int = CHAT_DOCUMENT_MAX_COUNT,
    max_bytes: int = CHAT_DOCUMENT_MAX_BYTES,
    max_total_bytes: int = CHAT_DOCUMENT_TOTAL_BYTES,
    max_rows_per_sheet: int = DEFAULT_MAX_ROWS_PER_SHEET,
) -> list[dict[str, Any]]:
    """Backwards-compatible multi-attachment parser."""
    if not raw_files:
        return []
    if not isinstance(raw_files, list):
        raise AiError("文档附件格式无效", "invalid_document", 400)
    if len(raw_files) > max_count:
        raise AiError(f"单条消息最多附带 {max_count} 份文档", "invalid_document", 400)
    per_doc_char_cap = max(8000, DEFAULT_MAX_CHARS // len(raw_files))
    out: list[dict[str, Any]] = []
    total_bytes = 0
    for item in raw_files:
        parsed = parse_attachment_detailed(
            item,
            max_bytes=max_bytes,
            max_chars=per_doc_char_cap,
            max_rows_per_sheet=max_rows_per_sheet,
        )
        total_bytes += parsed["sizeBytes"]
        if total_bytes > max_total_bytes:
            raise AiError(f"单条消息文档总大小超过 {max_total_bytes // (1024 * 1024)} MiB 上限", "payload_too_large", 413)
        out.append(parsed)
    return out
