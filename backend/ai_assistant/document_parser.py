"""Lock-free, bounded document parser shared by Chat attachments, Project Files and Knowledge RAG.

Supports PDF, DOCX, XLSX, CSV/TSV, TXT/MD/JSON/YAML/LOG using Python stdlib only
(with optional pypdf enhancement for PDF when installed). Enforces strict byte,
entry, compression-ratio and XXE/DOCTYPE limits so untrusted user documents
never exhaust memory or execute external entities.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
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
MAX_SHEETS = 12
DEFAULT_MAX_CHARS = 24000
DEFAULT_MAX_ROWS_PER_SHEET = 60
DEFAULT_MAX_COLS = 24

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
_DOCTYPE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_COL_REF_RE = re.compile(r"^([A-Za-z]+)")


def _clean_text(value: str) -> str:
    return _CONTROL_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))


def _safe_filename(raw_name: str, fallback: str = "document") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (raw_name or "").strip())
    cleaned = cleaned.strip(". ")
    return (cleaned or fallback)[:120]


def _decode_text_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _safe_zip_open(raw: bytes) -> zipfile.ZipFile:
    if not raw.startswith(b"PK\x03\x04"):
        raise AiError("文件内容不是有效的 Office OpenXML 压缩包", "invalid_document", 400)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), "r")
    except zipfile.BadZipFile as error:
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
        if info.file_size < 0 or info.file_size > MAX_XML_MEMBER_BYTES:
            if not name.startswith("word/media/") and not name.startswith("xl/media/"):
                zf.close()
                raise AiError("文档单节解压体积超过安全上限", "payload_too_large", 413)
        total_uncompressed += max(0, info.file_size)
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            zf.close()
            raise AiError("文档解压后总大小超过安全上限（防压缩炸弹拦截）", "payload_too_large", 413)
    return zf


def _parse_safe_xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML_MEMBER_BYTES:
        raise AiError("文档 XML 内容超过安全上限", "payload_too_large", 413)
    if _DOCTYPE_RE.search(data[:4096]):
        raise AiError("文档包含不支持的 XML 实体声明", "invalid_document", 400)
    try:
        return ET.fromstring(data)
    except ET.ParseError as error:
        raise AiError("文档 XML 结构损坏，无法解析", "invalid_document", 400) from error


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


def _parse_docx(raw: bytes, *, max_chars: int) -> dict[str, Any]:
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    sections: list[dict[str, Any]] = []
    current_heading = "正文"
    current_lines: list[str] = []
    paragraph_count = 0
    table_count = 0

    def flush_section():
        nonlocal current_lines
        body = "\n".join(line for line in current_lines if line.strip()).strip()
        if body:
            sections.append({"heading": current_heading, "page": None, "text": body})
        current_lines = []

    with _safe_zip_open(raw) as zf:
        if "word/document.xml" not in zf.namelist():
            raise AiError("DOCX 缺少 word/document.xml 正文", "invalid_document", 400)
        root = _parse_safe_xml(zf.read("word/document.xml"))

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


def _col_letters_to_index(ref: str) -> int:
    match = _COL_REF_RE.match(ref or "")
    if not match:
        return -1
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_xlsx(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

    sections: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_rows = 0
    truncated = False

    with _safe_zip_open(raw) as zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise AiError("XLSX 缺少 xl/workbook.xml", "invalid_document", 400)

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _parse_safe_xml(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{MAIN_NS}si"):
                shared_strings.append(_clean_text("".join(t.text or "" for t in si.iter(f"{MAIN_NS}t"))))

        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = _parse_safe_xml(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root.findall(f"{PKG_REL_NS}Relationship"):
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    rels_map[rid] = target if target.startswith("xl/") else f"xl/{target}"

        wb_root = _parse_safe_xml(zf.read("xl/workbook.xml"))
        sheet_nodes = wb_root.findall(f".//{MAIN_NS}sheet")
        sheet_total = len(sheet_nodes)
        if sheet_total > MAX_SHEETS:
            warnings.append(f"工作簿共 {sheet_total} 个工作表，仅预览前 {MAX_SHEETS} 个。")
            truncated = True

        for sheet_idx, sheet_el in enumerate(sheet_nodes[:MAX_SHEETS], start=1):
            sheet_name = _clean_text(sheet_el.attrib.get("name") or f"Sheet{sheet_idx}").strip()
            rid = sheet_el.attrib.get(f"{REL_NS}id", "")
            target = rels_map.get(rid) or f"xl/worksheets/sheet{sheet_idx}.xml"
            if target not in names:
                continue
            ws_root = _parse_safe_xml(zf.read(target))
            row_els = ws_root.findall(f".//{MAIN_NS}sheetData/{MAIN_NS}row")
            sheet_row_count = len(row_els)
            total_rows += sheet_row_count

            preview_rows: list[list[str]] = []
            max_col_seen = 0
            for r_el in row_els[: max_rows_per_sheet + 1]:
                row_vals: list[str] = []
                for c_el in r_el.findall(f"{MAIN_NS}c"):
                    col_idx = _col_letters_to_index(c_el.attrib.get("r", ""))
                    if col_idx < 0:
                        col_idx = len(row_vals)
                    if col_idx >= DEFAULT_MAX_COLS:
                        truncated = True
                        continue
                    while len(row_vals) <= col_idx:
                        row_vals.append("")
                    cell_type = c_el.attrib.get("t", "")
                    val_str = ""
                    if cell_type == "s":
                        v_el = c_el.find(f"{MAIN_NS}v")
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            s_idx = int(v_el.text)
                            if 0 <= s_idx < len(shared_strings):
                                val_str = shared_strings[s_idx]
                    elif cell_type == "inlineStr":
                        val_str = _clean_text("".join(t.text or "" for t in c_el.iter(f"{MAIN_NS}t")))
                    elif cell_type == "b":
                        v_el = c_el.find(f"{MAIN_NS}v")
                        val_str = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                    else:
                        v_el = c_el.find(f"{MAIN_NS}v")
                        if v_el is not None and v_el.text is not None:
                            val_str = _clean_text(v_el.text)
                    row_vals[col_idx] = val_str.strip()
                if any(row_vals):
                    max_col_seen = max(max_col_seen, len(row_vals))
                    preview_rows.append(row_vals)

            if sheet_row_count > max_rows_per_sheet + 1:
                truncated = True
            header = preview_rows[0] if preview_rows else []
            data_rows = preview_rows[1: max_rows_per_sheet + 1] if len(preview_rows) > 1 else []
            meta_line = f"工作表「{sheet_name}」：共 {sheet_row_count} 行 × {max_col_seen} 列（预览前 {len(data_rows)} 行数据）"
            table_md = _md_table(header, data_rows) if preview_rows else "（空表）"
            sections.append({
                "heading": sheet_name,
                "page": sheet_idx,
                "text": f"{meta_line}\n{table_md}",
            })

    full_text = "\n\n".join(f"## {sec['heading']}\n{sec['text']}" for sec in sections).strip()
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（表格预览已按字符上限截断，严禁将预览行求和充当全表汇总）"
        truncated = True
    if truncated:
        warnings.append("表格仅截取前段预览行用于快速问答；如需全量聚合计算或出表，请点「转入智能体分析」。")
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": sheet_total,
        "rowCount": total_rows,
        "summary": f"{sheet_total}个工作表 · 共{total_rows}行",
        "warnings": warnings,
    }


def _parse_csv(raw: bytes, *, file_name: str, max_chars: int, max_rows: int) -> dict[str, Any]:
    decoded = _clean_text(_decode_text_bytes(raw))
    delimiter = "\t" if file_name.lower().endswith(".tsv") else ","
    reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
    all_rows = 0
    preview: list[list[str]] = []
    truncated = False
    for row in reader:
        all_rows += 1
        if len(preview) < max_rows + 1:
            if len(row) > DEFAULT_MAX_COLS:
                truncated = True
            preview.append([cell.strip() for cell in row[:DEFAULT_MAX_COLS]])
    if all_rows > max_rows + 1:
        truncated = True
    header = preview[0] if preview else []
    data_rows = preview[1:] if len(preview) > 1 else []
    meta = f"表格文件：共 {all_rows} 行（含表头），当前预览 {len(data_rows)} 行数据"
    body = f"{meta}\n{_md_table(header, data_rows)}" if preview else "（空表格）"
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n…（表格预览已截断，不可将预览求和当全量）"
        truncated = True
    warnings = ["CSV 仅截取前段预览；如需全量透视或汇总，请转入智能体。"] if truncated else []
    return {
        "sections": [{"heading": "表格数据", "page": 1, "text": body}],
        "text": body,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": 1,
        "rowCount": all_rows,
        "summary": f"1个表 · 共{all_rows}行",
        "warnings": warnings,
    }


def _decode_pdf_literal(raw_bytes: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw_bytes)
    while i < n:
        ch = raw_bytes[i]
        if ch == 92 and i + 1 < n:  # backslash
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


def _extract_pdf_text_from_stream(stream_bytes: bytes) -> str:
    tokens: list[str] = []
    # Match TJ arrays or Tj literal/hex strings inside BT..ET blocks.
    for block in re.findall(rb"BT(.*?)ET", stream_bytes, flags=re.S):
        for match in re.finditer(rb"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]+>", block):
            tok = match.group(0)
            if tok.startswith(b"("):
                s = _decode_pdf_literal(tok[1:-1])
            else:
                hex_clean = re.sub(rb"\s+", b"", tok[1:-1])
                if len(hex_clean) % 2 == 1:
                    hex_clean += b"0"
                try:
                    raw_tok = bytes.fromhex(hex_clean.decode("ascii"))
                except ValueError:
                    continue
                if raw_tok.startswith(b"\xfe\xff"):
                    s = raw_tok[2:].decode("utf-16-be", errors="ignore")
                elif len(raw_tok) >= 2 and len(raw_tok) % 2 == 0 and raw_tok[0] in (0x00, 0x4E, 0x4F, 0x50, 0x51, 0x52, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x60, 0x61, 0x62, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F, 0x70, 0x71, 0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F, 0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90, 0x91, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0x9B, 0x9C, 0x9D, 0x9E, 0x9F, 0xFF):
                    s = raw_tok.decode("utf-16-be", errors="ignore")
                else:
                    s = raw_tok.decode("latin-1", errors="ignore")
            s = _clean_text(s)
            if s:
                tokens.append(s)
    return " ".join(tokens).strip()


def _parse_pdf(raw: bytes, *, max_chars: int) -> dict[str, Any]:
    if not raw.startswith(b"%PDF-"):
        raise AiError("文件内容不是有效的 PDF 文档", "invalid_document", 400)
    warnings: list[str] = []
    sections: list[dict[str, Any]] = []
    page_count = 0
    truncated = False

    # Prefer pypdf if installed in the Python environment.
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            raise AiError("该 PDF 已加密受密码保护，无法直接解析", "invalid_document", 400)
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            truncated = True
            warnings.append(f"PDF 共 {page_count} 页，仅解析前 {MAX_PDF_PAGES} 页。")
        for idx, page in enumerate(reader.pages[:MAX_PDF_PAGES], start=1):
            page_text = _clean_text(page.extract_text() or "").strip()
            if page_text:
                sections.append({"heading": f"第 {idx} 页", "page": idx, "text": page_text})
    except ImportError:
        if re.search(rb"/Encrypt\b", raw[:65536]):
            raise AiError("该 PDF 已加密受密码保护，无法直接解析", "invalid_document", 400)
        page_matches = re.findall(rb"/Type\s*/Page\b(?!s)", raw)
        page_count = max(len(page_matches), 1)
        extracted_streams: list[str] = []
        decompressed_budget = 0
        for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, flags=re.S):
            stream_data = match.group(1)
            # Check header right before 'stream' for FlateDecode
            header_slice = raw[max(0, match.start() - 256): match.start()]
            payload = stream_data
            if b"/FlateDecode" in header_slice:
                try:
                    decomp = zlib.decompressobj()
                    payload = decomp.decompress(stream_data, 2 * 1024 * 1024)
                    decompressed_budget += len(payload)
                    if decompressed_budget > MAX_ZIP_UNCOMPRESSED_BYTES:
                        truncated = True
                        break
                except zlib.error:
                    continue
            text_chunk = _extract_pdf_text_from_stream(payload)
            if text_chunk:
                extracted_streams.append(text_chunk)
            if len(extracted_streams) >= MAX_PDF_PAGES:
                truncated = True
                break
        for idx, chunk in enumerate(extracted_streams, start=1):
            sections.append({"heading": f"第 {idx} 段/页", "page": idx, "text": chunk})

    full_text = "\n\n".join(f"### {sec['heading']}\n{sec['text']}" for sec in sections).strip()
    if not full_text:
        warnings.append("未能从该 PDF 提取到可检索文本（可能是扫描图片版或特殊字体编码），建议截图直接识图或转入智能体处理。")
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（PDF 较长，已按字符上限截断）"
        truncated = True
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": page_count,
        "sheetCount": None,
        "rowCount": None,
        "summary": f"{page_count}页 · {len(full_text)}字" if full_text else f"{page_count}页（无内嵌文本）",
        "warnings": warnings,
    }


def _parse_plain_text(raw: bytes, *, file_name: str, max_chars: int) -> dict[str, Any]:
    decoded = _clean_text(_decode_text_bytes(raw)).strip()
    warnings: list[str] = []
    if file_name.lower().endswith(".json"):
        try:
            parsed = json.loads(decoded)
            decoded = json.dumps(parsed, ensure_ascii=False, indent=2)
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


def _parse_html_table_xls(decoded: str, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    tables = re.findall(r"<table\b[^>]*>(.*?)</table>", decoded, flags=re.IGNORECASE | re.DOTALL)
    sections: list[dict[str, Any]] = []
    parts: list[str] = []
    total_rows = 0
    truncated = False
    for idx, tbl_html in enumerate(tables[:MAX_SHEETS], 1):
        tr_list = re.findall(r"<tr\b[^>]*>(.*?)</tr>", tbl_html, flags=re.IGNORECASE | re.DOTALL)
        parsed_rows: list[list[str]] = []
        for tr in tr_list:
            cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, flags=re.IGNORECASE | re.DOTALL)
            row = [
                _clean_text(html.unescape(re.sub(r"<[^>]+>", "", c))).strip()
                for c in cells[:DEFAULT_MAX_COLS]
            ]
            if any(row):
                parsed_rows.append(row)
        if not parsed_rows:
            continue
        total_rows += len(parsed_rows)
        if len(parsed_rows) > max_rows_per_sheet + 1:
            truncated = True
        head = parsed_rows[0]
        body = parsed_rows[1 : max_rows_per_sheet + 1]
        md = _md_table(head, body)
        title = f"工作表 {idx}"
        sections.append({"heading": title, "page": None, "text": md})
        parts.append(f"### {title}（共 {len(parsed_rows)} 行）\n{md}")
    full_text = "\n\n".join(parts).strip()
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（表格内容较长，已截断）"
        truncated = True
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": len(sections),
        "rowCount": total_rows,
        "summary": f"{len(sections)}个工作表 · 共{total_rows}行（HTML-XLS）",
        "warnings": ["文件为 HTML 格式导出 .xls，已按表格解析。"],
    }


def _parse_spreadsheetml_xls(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    root = _parse_safe_xml(raw)
    ns_strip = lambda tag: tag.split("}", 1)[-1]
    sections: list[dict[str, Any]] = []
    parts: list[str] = []
    total_rows = 0
    truncated = False
    for elem in root.iter():
        if ns_strip(elem.tag) != "Worksheet":
            continue
        if len(sections) >= MAX_SHEETS:
            truncated = True
            break
        name = next((v for k, v in elem.attrib.items() if ns_strip(k) == "Name"), f"Sheet{len(sections) + 1}")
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
                        while len(row) < target and len(row) < DEFAULT_MAX_COLS:
                            row.append("")
                    val = "".join(t.text or "" for t in cell.iter() if ns_strip(t.tag) == "Data")
                    if len(row) < DEFAULT_MAX_COLS:
                        row.append(_clean_text(val).strip())
                if any(row):
                    rows_out.append(row)
        if not rows_out:
            continue
        total_rows += len(rows_out)
        if len(rows_out) > max_rows_per_sheet + 1:
            truncated = True
        md = _md_table(rows_out[0], rows_out[1 : max_rows_per_sheet + 1])
        sections.append({"heading": name, "page": None, "text": md})
        parts.append(f"### {name}（共 {len(rows_out)} 行）\n{md}")
    full_text = "\n\n".join(parts).strip()
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（表格内容较长，已截断）"
        truncated = True
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": len(sections),
        "rowCount": total_rows,
        "summary": f"{len(sections)}个工作表 · 共{total_rows}行（XML-XLS）",
        "warnings": [],
    }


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


def _parse_biff8_xls(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    stream = _ole2_extract_workbook_stream(raw)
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
            sheets_meta.append((sname.strip() or f"Sheet{len(sheets_meta) + 1}", bof_off))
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
                rt_runs = struct.unpack("<H", read_bytes_raw(2))[0] if (flags & 0x08) else 0
                ext_len = struct.unpack("<I", read_bytes_raw(4))[0] if (flags & 0x04) else 0
                chars: list[str] = []
                rem = cch
                while rem > 0 and ci < len(chunks):
                    if co >= len(chunks[ci]):
                        ci += 1
                        co = 0
                        if ci >= len(chunks):
                            break
                        # CONTINUE boundary carries a 1-byte encoding flag
                        is_utf16 = bool(chunks[ci][0] & 0x01)
                        co = 1
                    bpc = 2 if is_utf16 else 1
                    avail_chars = (len(chunks[ci]) - co) // bpc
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

    sections: list[dict[str, Any]] = []
    parts: list[str] = []
    total_rows = 0
    truncated = False
    for sname, bof_off in sheets_meta[:MAX_SHEETS]:
        grid: dict[int, dict[int, str]] = {}
        last_formula_rc: tuple[int, int] | None = None
        for rec_id, data, _ in iter_records(stream, bof_off):
            if rec_id == 0x000A:  # EOF
                break
            if rec_id == 0x00FD and len(data) >= 10:  # LABELSST
                r, c, _, idx = struct.unpack_from("<HHHI", data, 0)
                if c < DEFAULT_MAX_COLS and idx < len(sst):
                    grid.setdefault(r, {})[c] = sst[idx]
            elif rec_id == 0x0204 and len(data) >= 8:  # LABEL
                r, c, _, slen = struct.unpack_from("<HHHH", data, 0)
                if c < DEFAULT_MAX_COLS:
                    flags = data[8] if len(data) > 8 else 0
                    val = (
                        data[9 : 9 + slen * 2].decode("utf-16le", errors="replace")
                        if (flags & 0x01)
                        else data[9 : 9 + slen].decode("latin1", errors="replace")
                    )
                    grid.setdefault(r, {})[c] = _clean_text(val).strip()
            elif rec_id == 0x0203 and len(data) >= 14:  # NUMBER
                r, c, _, num = struct.unpack_from("<HHHd", data, 0)
                if c < DEFAULT_MAX_COLS:
                    sval = str(int(round(num))) if abs(num - round(num)) < 1e-9 else f"{num:.4f}".rstrip("0").rstrip(".")
                    grid.setdefault(r, {})[c] = sval
            elif rec_id == 0x027E and len(data) >= 10:  # RK
                r, c, _, rk = struct.unpack_from("<HHHI", data, 0)
                if c < DEFAULT_MAX_COLS:
                    grid.setdefault(r, {})[c] = _decode_biff_rk(rk)
            elif rec_id == 0x00BD and len(data) >= 6:  # MULRK
                r, c_first = struct.unpack_from("<HH", data, 0)
                c_last = struct.unpack_from("<H", data, len(data) - 2)[0]
                offset = 4
                for c in range(c_first, min(c_last + 1, DEFAULT_MAX_COLS)):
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
                    if c < DEFAULT_MAX_COLS:
                        sval = str(int(round(num))) if abs(num - round(num)) < 1e-9 else f"{num:.4f}".rstrip("0").rstrip(".")
                        grid.setdefault(r, {})[c] = sval
            elif rec_id == 0x0207 and last_formula_rc and len(data) >= 3:  # STRING (formula result)
                slen, flags = struct.unpack_from("<HB", data, 0)
                r, c = last_formula_rc
                last_formula_rc = None
                if c < DEFAULT_MAX_COLS:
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
        if not rows_out:
            continue
        total_rows += len(rows_out)
        if len(rows_out) > max_rows_per_sheet + 1:
            truncated = True
        md = _md_table(rows_out[0], rows_out[1 : max_rows_per_sheet + 1])
        sections.append({"heading": sname, "page": None, "text": md})
        parts.append(f"### {sname}（共 {len(rows_out)} 行）\n{md}")

    full_text = "\n\n".join(parts).strip()
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n…（表格内容较长，已截断）"
        truncated = True
    return {
        "sections": sections,
        "text": full_text,
        "truncated": truncated,
        "pageCount": None,
        "sheetCount": len(sections),
        "rowCount": total_rows,
        "summary": f"{len(sections)}个工作表 · 共{total_rows}行（BIFF8-XLS）",
        "warnings": [],
    }


def _parse_xls(raw: bytes, *, max_chars: int, max_rows_per_sheet: int) -> dict[str, Any]:
    if raw.startswith(b"PK\x03\x04"):
        return _parse_xlsx(raw, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return _parse_biff8_xls(raw, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
    head_sample = _decode_text_bytes(raw[:4096]).lstrip()
    if "<Workbook" in head_sample or "schemas-microsoft-com:office:spreadsheet" in head_sample:
        return _parse_spreadsheetml_xls(raw, max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
    if re.search(r"<(?:html|table|tr)\b", head_sample, re.IGNORECASE):
        return _parse_html_table_xls(_decode_text_bytes(raw), max_chars=max_chars, max_rows_per_sheet=max_rows_per_sheet)
    raise AiError("不支持的旧版 .xls 文件格式或已加密", "invalid_document", 400)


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

    return {
        "name": safe_name,
        "kind": kind,
        "mimeType": resolved_mime,
        "sizeBytes": len(raw),
        "sha256": sha,
        **parsed,
    }
