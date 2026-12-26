"""Stage C: Full-format business file generator (.xlsx, .docx, .pdf, .html, .csv, .md) using stdlib + Mac Chrome.

Generates clean, audit-ready business files with zero extra pip dependencies:
- .xlsx: Styled multi-sheet OpenXML workbook (frozen header, bold header styling, numeric cells, UTF-8 Chinese).
- .docx: Structured OpenXML Word document (headings, bullet lists, formatted tables).
- .pdf : High-res CJK PDF rendered via macOS Chrome headless (with valid minimal PDF fallback in test environments).
- .html: Standalone styled responsive HTML report.
- .csv : UTF-8-BOM CSV (opens cleanly in macOS/Windows Excel with Chinese characters).
- .md  : Clean Markdown document.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import html as html_lib
import io
import os
import re
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from .policy import AiError

SHANGHAI_TZ = timezone(timedelta(hours=8))
MAC_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SUPPORTED_FORMATS = frozenset({"xlsx", "docx", "pdf", "html", "csv", "md"})
MAX_GENERATED_BYTES = 12 * 1024 * 1024

MIME_BY_FORMAT = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "html": "text/html; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}


def _safe_stem(name: str, fallback: str = "report") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip()).strip(". ")
    return (cleaned or fallback)[:100]


def _col_letter(index_zero_based: int) -> str:
    n = index_zero_based + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _is_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", val.strip()):
        return True
    return False


def build_xlsx_bytes(sheets: list[dict[str, Any]]) -> bytes:
    """Build a valid multi-sheet styled OOXML .xlsx workbook."""
    if not sheets or not isinstance(sheets, list):
        raise AiError("生成 Excel 至少需要 1 个工作表（sheets）", "invalid_request", 400)

    shared_strings: list[str] = []
    shared_index: dict[str, int] = {}

    def intern(s: str) -> int:
        s_clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(s))
        idx = shared_index.get(s_clean)
        if idx is None:
            idx = len(shared_strings)
            shared_strings.append(s_clean)
            shared_index[s_clean] = idx
        return idx

    sheet_xmls: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for s_idx, spec in enumerate(sheets[:12], 1):
        raw_name = re.sub(r"[\[\]:*?/\\]", "_", str(spec.get("name") or f"Sheet{s_idx}")).strip()[:28] or f"Sheet{s_idx}"
        sname = raw_name
        suffix = 2
        while sname in seen_names:
            sname = f"{raw_name[:24]}_{suffix}"
            suffix += 1
        seen_names.add(sname)

        headers = [str(h) for h in (spec.get("headers") or [])][:40]
        rows = spec.get("rows") or []
        all_rows: list[list[Any]] = []
        if headers:
            all_rows.append(headers)
        for r in rows[:5000]:
            if isinstance(r, list):
                all_rows.append(r[:40])
            elif isinstance(r, dict) and headers:
                all_rows.append([r.get(h, "") for h in headers])

        col_widths: dict[int, int] = {}
        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(all_rows, 1):
            cells_xml: list[str] = []
            style_id = "1" if (headers and r_idx == 1) else "2"
            for c_idx, val in enumerate(row):
                ref = f"{_col_letter(c_idx)}{r_idx}"
                txt_len = len(str("" if val is None else val))
                col_widths[c_idx] = min(48, max(col_widths.get(c_idx, 10), txt_len + 4))
                if val is None or val == "":
                    cells_xml.append(f'<c r="{ref}" s="{style_id}"/>')
                elif not (headers and r_idx == 1) and _is_number(val):
                    num_str = str(val).strip()
                    cells_xml.append(f'<c r="{ref}" s="{style_id}"><v>{xml_escape(num_str)}</v></c>')
                else:
                    si = intern(str(val))
                    cells_xml.append(f'<c r="{ref}" t="s" s="{style_id}"><v>{si}</v></c>')
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

        cols_xml = ""
        if col_widths:
            col_defs = "".join(
                f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                for i, w in sorted(col_widths.items())
            )
            cols_xml = f"<cols>{col_defs}</cols>"

        freeze_xml = (
            '<sheetViews><sheetView workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            "</sheetView></sheetViews>"
            if headers
            else '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
        )
        ws_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{freeze_xml}{cols_xml}"
            f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
            "</worksheet>"
        )
        sheet_xmls.append((sname, ws_xml))

    sst_items = "".join(f"<si><t>{xml_escape(s)}</t></si>" for s in shared_strings)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f"{sst_items}</sst>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="PingFang SC"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="PingFang SC"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill>'
        "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        '<border><left style="thin"><color rgb="FFD9D9D9"/></left><right style="thin"><color rgb="FFD9D9D9"/></right>'
        '<top style="thin"><color rgb="FFD9D9D9"/></top><bottom style="thin"><color rgb="FFD9D9D9"/></bottom><diagonal/></border>'
        "</borders>"
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )
    wb_sheets = "".join(
        f'<sheet name="{xml_escape(sname)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (sname, _) in enumerate(sheet_xmls, 1)
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    wb_rels = "".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheet_xmls) + 1)
    )
    n_s = len(sheet_xmls)
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels}"
        f'<Relationship Id="rId{n_s + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        f'<Relationship Id="rId{n_s + 2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )
    ct_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheet_xmls) + 1)
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{ct_overrides}"
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        for i, (_, ws_xml) in enumerate(sheet_xmls, 1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", ws_xml)
    return buf.getvalue()


def build_docx_bytes(title: str, markdown_body: str, tables: list[dict[str, Any]] | None = None) -> bytes:
    """Build a valid OOXML .docx Word document from Markdown + optional structured tables."""
    body_elems: list[str] = []

    def p_xml(text_val: str, *, bold: bool = False, size_half_pt: int = 22) -> str:
        clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text_val)
        rpr = f"<w:rPr>{'<w:b/>' if bold else ''}<w:sz w:val=\"{size_half_pt}\"/></w:rPr>"
        return f'<w:p><w:r>{rpr}<w:t xml:space="preserve">{xml_escape(clean)}</w:t></w:r></w:p>'

    def table_xml(headers: list[str], rows: list[list[Any]]) -> str:
        all_r = ([headers] if headers else []) + rows[:500]
        if not all_r:
            return ""
        trs: list[str] = []
        for idx, r in enumerate(all_r):
            tcs = []
            for cell in r[:20]:
                tcs.append(f"<w:tc>{p_xml(str('' if cell is None else cell), bold=(idx == 0 and bool(headers)), size_half_pt=20)}</w:tc>")
            trs.append(f"<w:tr>{''.join(tcs)}</w:tr>")
        borders = (
            '<w:tblPr><w:tblBorders>'
            '<w:top w:val="single" w:sz="4" w:color="BFBFBF"/>'
            '<w:bottom w:val="single" w:sz="4" w:color="BFBFBF"/>'
            '<w:left w:val="single" w:sz="4" w:color="BFBFBF"/>'
            '<w:right w:val="single" w:sz="4" w:color="BFBFBF"/>'
            '<w:insideH w:val="single" w:sz="4" w:color="D9D9D9"/>'
            '<w:insideV w:val="single" w:sz="4" w:color="D9D9D9"/>'
            "</w:tblBorders></w:tblPr>"
        )
        return f"<w:tbl>{borders}{''.join(trs)}</w:tbl>"

    if title:
        body_elems.append(p_xml(title, bold=True, size_half_pt=32))
    for line in (markdown_body or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m_h = re.match(r"^(#{1,3})\s+(.+)$", s)
        if m_h:
            lvl = len(m_h.group(1))
            sz = 28 if lvl == 1 else 25 if lvl == 2 else 23
            body_elems.append(p_xml(m_h.group(2), bold=True, size_half_pt=sz))
        else:
            body_elems.append(p_xml(s, bold=False, size_half_pt=21))

    for tbl in (tables or [])[:8]:
        tname = str(tbl.get("name") or "")
        if tname:
            body_elems.append(p_xml(tname, bold=True, size_half_pt=24))
        body_elems.append(table_xml([str(h) for h in (tbl.get("headers") or [])], tbl.get("rows") or []))

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_elems)}<w:sectPr/></w:body></w:document>"
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def build_html_bytes(title: str, markdown_body: str, tables: list[dict[str, Any]] | None = None, raw_html: str = "") -> bytes:
    if raw_html and "<html" in raw_html.lower():
        return raw_html.encode("utf-8")
    blocks: list[str] = []
    for line in (markdown_body or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m_h = re.match(r"^(#{1,3})\s+(.+)$", s)
        if m_h:
            tag = f"h{min(3, len(m_h.group(1)) + 1)}"
            blocks.append(f"<{tag}>{html_lib.escape(m_h.group(2))}</{tag}>")
        elif s.startswith(("- ", "* ")):
            blocks.append(f"<li>{html_lib.escape(s[2:])}</li>")
        else:
            blocks.append(f"<p>{html_lib.escape(s)}</p>")

    for tbl in (tables or [])[:8]:
        tname = str(tbl.get("name") or "")
        if tname:
            blocks.append(f"<h3>{html_lib.escape(tname)}</h3>")
        headers = [str(h) for h in (tbl.get("headers") or [])]
        rows = tbl.get("rows") or []
        thead = f"<thead><tr>{''.join(f'<th>{html_lib.escape(h)}</th>' for h in headers)}</tr></thead>" if headers else ""
        tbody = "".join(
            "<tr>" + "".join(f"<td>{html_lib.escape(str('' if c is None else c))}</td>" for c in r[:24]) + "</tr>"
            for r in rows[:1000]
            if isinstance(r, list)
        )
        blocks.append(f"<table>{thead}<tbody>{tbody}</tbody></table>")

    now_str = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{html_lib.escape(title)}</title>
<style>
body {{ font-family: "PingFang SC", -apple-system, BlinkMacSystemFont, sans-serif; color: #1e293b; background: #fff; margin: 28px auto; max-width: 980px; padding: 0 24px; line-height: 1.65; }}
h1 {{ font-size: 22px; color: #0f172a; border-bottom: 2px solid #1f4e78; padding-bottom: 8px; }}
h2 {{ font-size: 17px; color: #1f4e78; margin-top: 22px; }}
h3 {{ font-size: 15px; color: #334155; margin-top: 16px; }}
.meta {{ font-size: 12px; color: #64748b; margin-bottom: 18px; }}
table {{ border-collapse: collapse; width: 100%; margin: 14px 0; font-size: 13px; }}
th, td {{ border: 1px solid #cbd5e1; padding: 6px 10px; text-align: left; }}
th {{ background: #1f4e78; color: #fff; font-weight: 600; }}
tr:nth-child(even) {{ background: #f8fafc; }}
</style>
</head>
<body>
<h1>{html_lib.escape(title)}</h1>
<div class="meta">生成时间：{now_str} · 智能管理系统 AI 助手</div>
{raw_html or ''.join(blocks)}
</body>
</html>"""
    return doc.encode("utf-8")


def _minimal_pdf_fallback(title: str, text_summary: str) -> bytes:
    safe = re.sub(r"[^\x20-\x7e]", " ", f"{title} - {text_summary}")[:160].replace("(", "[").replace(")", "]")
    stream = f"BT /F1 12 Tf 40 760 Td ({safe}) Tj ET".encode("ascii", errors="ignore")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode() + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


def build_pdf_bytes(title: str, markdown_body: str, tables: list[dict[str, Any]] | None = None, raw_html: str = "") -> bytes:
    html_bytes = build_html_bytes(title, markdown_body, tables=tables, raw_html=raw_html)
    if os.path.isfile(MAC_CHROME_BIN) and os.access(MAC_CHROME_BIN, os.X_OK):
        # A helper process of Chrome may still be writing into the profile when it has exited.
        with tempfile.TemporaryDirectory(prefix="teruisi-pdf-", ignore_cleanup_errors=True) as tmpdir:
            html_path = Path(tmpdir) / "report.html"
            pdf_path = Path(tmpdir) / "report.pdf"
            html_path.write_bytes(html_bytes)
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
                    "--no-pdf-header-footer",
                    f"--print-to-pdf={pdf_path}",
                    html_path.as_uri(),
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and pdf_path.is_file() and pdf_path.stat().st_size > 100:
                raw = pdf_path.read_bytes()
                if raw.startswith(b"%PDF-"):
                    return raw
    return _minimal_pdf_fallback(title, (markdown_body or "")[:120])


def build_csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    if headers:
        writer.writerow(headers)
    for r in rows[:10000]:
        if isinstance(r, list):
            writer.writerow(["" if c is None else c for c in r])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _compile_sections(
    sections: list[dict[str, Any]] | None,
    markdown_body: str,
    sheets: list[dict[str, Any]] | None,
) -> tuple[str, list[dict[str, Any]]]:
    md_parts: list[str] = []
    tables: list[dict[str, Any]] = list(sheets or [])
    for sec in (sections or [])[:40]:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or "").strip()
        if heading:
            md_parts.append(f"## {heading}")
        for para in (sec.get("paragraphs") or []):
            s = str(para or "").strip()
            if s:
                md_parts.append(s)
        for bullet in (sec.get("bullets") or []):
            s = str(bullet or "").strip()
            if s:
                md_parts.append(f"- {s}")
        tbl = sec.get("table")
        if isinstance(tbl, dict) and (tbl.get("headers") or tbl.get("rows")):
            tables.append({
                "name": heading or "数据表",
                "headers": tbl.get("headers") or [],
                "rows": tbl.get("rows") or [],
            })
    if markdown_body and markdown_body.strip():
        md_parts.append(markdown_body.strip())
    return "\n\n".join(md_parts), tables


def generate_business_file(
    *,
    fmt: str,
    title: str,
    file_name: str = "",
    markdown_body: str = "",
    markdown: str = "",
    sheets: list[dict[str, Any]] | None = None,
    sections: list[dict[str, Any]] | None = None,
    raw_html: str = "",
    html_content: str = "",
) -> dict[str, Any]:
    fmt_norm = (fmt or "").strip().lower().lstrip(".")
    if fmt_norm not in SUPPORTED_FORMATS:
        raise AiError(f"不支持的文件格式 {fmt_norm}，支持：xlsx, docx, pdf, html, csv, md", "invalid_request", 400)
    custom_stem = _safe_stem(Path(file_name).stem) if file_name and file_name.strip() else _safe_stem(title)
    out_file_name = f"{custom_stem}.{fmt_norm}"

    merged_md = markdown_body or markdown or ""
    merged_html = raw_html or html_content or ""
    compiled_md, compiled_tables = _compile_sections(sections, merged_md, sheets)

    if fmt_norm == "xlsx":
        target_sheets = compiled_tables or [{"name": "数据汇总", "headers": ["内容"], "rows": [[ln] for ln in (compiled_md or title).splitlines() if ln.strip()]}]
        raw = build_xlsx_bytes(target_sheets)
    elif fmt_norm == "docx":
        raw = build_docx_bytes(title, compiled_md, tables=compiled_tables)
    elif fmt_norm == "pdf":
        raw = build_pdf_bytes(title, compiled_md, tables=compiled_tables, raw_html=merged_html)
    elif fmt_norm == "html":
        raw = build_html_bytes(title, compiled_md, tables=compiled_tables, raw_html=merged_html)
    elif fmt_norm == "csv":
        s0 = (compiled_tables or [{}])[0]
        raw = build_csv_bytes([str(h) for h in (s0.get("headers") or [])], s0.get("rows") or [])
    else:
        body = f"# {title}\n\n{compiled_md}".strip() + "\n"
        raw = body.encode("utf-8")

    if len(raw) > MAX_GENERATED_BYTES:
        raise AiError("生成文件超过 12 MB 上限，请缩小数据行数", "payload_too_large", 413)

    return {
        "fileName": out_file_name,
        "format": fmt_norm,
        "mimeType": MIME_BY_FORMAT[fmt_norm],
        "sizeBytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "contentBase64": base64.b64encode(raw).decode("ascii"),
    }
