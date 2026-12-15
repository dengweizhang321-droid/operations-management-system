"""Single-use, offline container entry point. Never import into the API process."""
import csv
import hashlib
from html.parser import HTMLParser
import io
import json
import os
import re
import stat
import subprocess
import sys
import unicodedata
import zipfile
from pathlib import Path

from defusedxml import ElementTree as xml
from PIL import Image
import pikepdf

MIB = 1024 * 1024
OFFICE = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
BLOCKED = {"bin", "exe", "dll", "com", "cmd", "bat", "ps1", "scr", "js", "vbs", "docm", "xlsm", "pptm"}
MAX_PREVIEW = 10 * MIB
ROOTS = {"docx": "document", "xlsx": "workbook", "pptx": "presentation"}


class PreviewTooLarge(Exception):
    """Only raised after a successful format check."""


class PreviewUnavailable(Exception):
    """The original already passed the package and content policy."""


def require(condition):
    if not condition:
        raise ValueError("invalid_document")


class OfflineHTML(HTMLParser):
    """Require a standalone document. This is NOT a script sandbox.

    The application displays source or extracts plain report data only.
    Never pass the original markup to a live browser document.
    """
    def __init__(self):
        super().__init__()
        self.opened = self.closed = False
        self.style = False

    def handle_starttag(self, tag, attrs):
        require(tag not in {"iframe", "frame", "object", "embed", "base", "form", "applet", "link"})
        if tag == "html":
            require(not self.opened)
            self.opened = True
        if tag == "style":
            self.style = True
        for name, value in attrs:
            name = name.rsplit(":", 1)[-1]
            value = value or ""
            require(name not in {"srcdoc", "srcset", "ping", "action", "formaction", "manifest"})
            if name == "http-equiv":
                require(value.strip().lower() != "refresh")
            if name in {"src", "href", "poster", "background", "data"}:
                require(value.startswith("#") or
                        (tag in {"img", "image"} and re.match(r"(?i)^data:image/(png|jpeg|webp);base64,", value)))
            if name == "style":
                self.css(value)

    def handle_endtag(self, tag):
        if tag == "html":
            require(self.opened and not self.closed)
            self.closed = True
        if tag == "style":
            self.style = False

    def handle_data(self, data):
        if self.style:
            self.css(data)

    @staticmethod
    def css(data):
        require(not re.search(r"""(?i)@import|url\s*\(\s*['"]?\s*(?:[a-z]+:|//)""", data))


# Bind structural changes to the validated preview, never unzip in a web
# process. Only fixed category names, counts and group hashes leave the sandbox.
def _package_group(key):
    if key == "xl/styles.xml" or key.startswith("xl/theme/"):
        return "styles"
    if key.startswith("xl/charts/"):
        return "charts"
    if key.startswith("xl/drawings/"):
        return "drawings"
    if key.startswith("xl/media/"):
        return "media"
    if key.startswith("xl/worksheets/") and key.endswith(".xml"):
        return "worksheets"


class Budget:
    def __init__(self):
        self.entries = self.total = self.pixels = 0

    def image(self, raw, extension):
        with Image.open(io.BytesIO(raw)) as image:
            require(image.format == {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}[extension])
            require(getattr(image, "n_frames", 1) == 1)
            self.pixels += image.width * image.height
            require(self.pixels <= 40_000_000)
            image.load()

    def archive(self, raw, extension):
        office = extension in OFFICE
        require(raw.startswith(b"PK\x03\x04"))
        seen, members, listing = set(), {}, []
        groups = {k: [] for k in ("styles", "charts", "drawings", "media", "worksheets")}
        linked = main_parsed = False
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.entries += len(archive.infolist())
            require(0 < self.entries <= 2000)
            for item in archive.infolist():
                name = unicodedata.normalize("NFKC", item.filename).rstrip("/")
                key = name.casefold()
                require(key not in seen and name and not re.search(r"[\\:\x00-\x1f]", name)
                        and all(t not in {"", ".", ".."} for t in name.split("/")))
                seen.add(key)
                require(not item.flag_bits & 1 and not stat.S_ISLNK(item.external_attr >> 16))
                if item.is_dir():
                    continue
                require(item.file_size <= max(item.compress_size, 1) * 100)
                self.total += item.file_size
                require(self.total <= 100 * MIB)
                payload = archive.read(item)
                require(len(payload) == item.file_size)
                if extension == "xlsx" and (group := _package_group(key)):
                    groups[group].append((key, hashlib.sha256(payload).hexdigest()))
                ext = key.rsplit(".", 1)[-1]
                if extension == "pptx" and re.fullmatch(r"ppt/embeddings/microsoft_excel_sheet[0-9]+\.xlsx", key):
                    # Native PowerPoint charts contain a single-level workbook.
                    self.archive(payload, "xlsx")
                    continue
                require(ext not in BLOCKED and "vbaproject" not in key and "embeddings/" not in key)
                if not office:
                    require(len(name) <= 512)
                    listing.append([name, len(payload), ext, hashlib.sha256(payload).hexdigest()])
                    require(ext != "zip")
                    inspect_file(payload, ext, self, embedded=True)
                    continue
                require(not zipfile.is_zipfile(io.BytesIO(payload)))
                if ext in {"png", "jpg", "jpeg", "webp"}:
                    self.image(payload, ext)
                elif ext in {"xml", "rels"}:
                    node = xml.fromstring(payload, forbid_dtd=True, forbid_entities=True, forbid_external=True)
                    if name == OFFICE[extension]:
                        require(node.tag.rsplit("}", 1)[-1] == ROOTS[extension])
                        required = {"docx": "body", "xlsx": "sheets", "pptx": "sldIdLst"}[extension]
                        require(any(part.tag.rsplit("}", 1)[-1] == required for part in node))
                        main_parsed = True
                    for child in node.iter():
                        tag = child.tag.rsplit("}", 1)[-1]
                        require(tag not in {"include", "oleObject", "externalLink", "externalReferences", "altChunk"})
                        if tag == "Relationship":
                            target = child.get("Target", "")
                            if name == "_rels/.rels" and child.get("Type", "").endswith("/officeDocument"):
                                require(not linked and target.lstrip("/") == OFFICE[extension])
                                linked = True
                            require(child.get("TargetMode", "Internal").lower() == "internal"
                                    and not re.search(r"^[a-zA-Z]+:|^//|\\", target))
                            require(not re.search("vba|oleobject|externallink|attachedtemplate", child.get("Type", ""), re.I))
                        if tag == "Override":
                            content = child.get("ContentType", "").lower()
                            require("macroenabled" not in content and "vba" not in content)
                            members[child.get("PartName", "")] = content
                        if tag in {"instrText", "fldSimple"}:
                            instruction = child.text or " ".join(child.attrib.values())
                            require(not re.search(r"(?i)\b(?:DDE(?:AUTO)?|INCLUDETEXT|INCLUDEPICTURE|LINK)\b", instruction))
                        if tag in {"f", "definedName", "formula1", "formula2"}:
                            require(not re.search(r"(?i)WEBSERVICE|HYPERLINK|DDE|RTD\s*\(|\|", child.text or ""))
                else:
                    raise ValueError("unsupported_office_part")
        if not office:
            require(listing)
            return listing
        if office:
            main = OFFICE[extension]
            family = {"docx": "wordprocessingml", "xlsx": "spreadsheetml", "pptx": "presentationml"}[extension]
            require(linked and main_parsed and {main, "_rels/.rels", "[content_types].xml"} <= seen)
            suffix = {"docx": "document", "pptx": "presentation", "xlsx": "sheet"}[extension]
            require(members.get("/" + main) ==
                    f"application/vnd.openxmlformats-officedocument.{family}.{suffix}.main+xml")
            if extension == "xlsx":
                require(any(re.fullmatch(r"xl/worksheets/[^/]+[.]xml", entry) for entry in seen))
                return {k: [len(rows), hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()]
                        for k, rows in groups.items()}
            if extension == "pptx":
                require(any(re.fullmatch(r"ppt/slides/slide[0-9]+[.]xml", entry) for entry in seen))


def check_pdf(raw):
    require(raw.startswith(b"%PDF-"))
    with pikepdf.open(io.BytesIO(raw), attempt_recovery=False) as pdf:
        require(not pdf.is_encrypted and 0 < len(pdf.pages) <= 1000)
        forbidden = {"/JavaScript", "/JS", "/Launch", "/OpenAction", "/AA", "/EmbeddedFiles",
                     "/EmbeddedFile", "/RichMedia", "/XFA", "/URI", "/GoToR", "/SubmitForm", "/ImportData"}
        for obj in pdf.objects:
            if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
                require(not forbidden.intersection(obj.keys()) and str(obj.get("/S")) not in forbidden
                        and str(obj.get("/Type")) not in forbidden)
        return len(pdf.pages)


def sheet_view(raw, groups=None, counts=None):
    import openpyxl
    # Parse only after the bounded package and relationship checks above.
    workbook = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    formulas = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    try:
        require(0 < len(workbook.worksheets) <= 128)
        if counts is not None:
            counts["sheets"] = len(workbook.worksheets)
        # Keep just one rendered sheet in memory. Repeated references to
        # long shared strings can inflate a small workbook past the PDF/JSON
        # budget well before the last sheet.
        preview = bytearray(b'{"sheets":[')
        for index, sheet in enumerate(workbook.worksheets):
            rows = []
            clipped = False

            def display(value):
                nonlocal clipped
                text = str(value)
                if len(text) > 1024:
                    clipped = True
                    return text[:1023] + "…"
                return text
            for record in sheet.iter_rows(max_row=min(sheet.max_row or 201, 201),
                                          max_col=min(sheet.max_column or 41, 41), values_only=True):
                row = []
                for value in record[:40]:
                    if value is None or isinstance(value, (float, int)) and not isinstance(value, bool):
                        row.append(value)
                    else:
                        row.append(display(value))
                rows.append(row)
            expressions = {}
            for cells in formulas[sheet.title].iter_rows(max_row=200, max_col=40):
                for cell in cells:
                    if cell.data_type == "f":
                        # Newer openpyxl versions wrap array formulas as
                        # objects. Do not silently turn them into blank cells.
                        value = cell.value if isinstance(cell.value, str) else getattr(cell.value, "text", None)
                        expressions[cell.coordinate] = display(value or "特殊公式，请在原件中查看")
                        if not value:
                            clipped = True
                        if cell.row <= len(rows) and cell.column <= len(rows[cell.row - 1]):
                            if rows[cell.row - 1][cell.column - 1] is None:
                                rows[cell.row - 1][cell.column - 1] = "无缓存值，需重算"
            view = {"name": sheet.title, "rows": rows[:200], "formulas": expressions,
                    "truncated": clipped or len(rows) > 200 or (sheet.max_column or 41) > 40}
            if index:
                preview.extend(b",")
            elif groups:
                # First sheet only, so old consumers still see a sheets-only root.
                view["packageV1"] = groups
            preview.extend(json.dumps(view, ensure_ascii=False, allow_nan=False).encode())
            if len(preview) + 2 > MAX_PREVIEW:
                raise PreviewTooLarge
        preview.extend(b"]}")
        return bytes(preview)
    finally:
        formulas.close()
        workbook.close()


def render_office(raw, ext, groups=None, counts=None):
    if ext == "xlsx":
        return "application/json", sheet_view(raw, groups, counts)
    path = Path("/tmp") / ("source." + ext)
    path.write_bytes(raw)
    subprocess.run(["/usr/bin/libreoffice", "-env:UserInstallation=file:///tmp/lo", "--headless",
                    "--norestore", "--nodefault", "--convert-to", "pdf", "--outdir", "/tmp", str(path)],
                   check=True, timeout=60, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    preview = path.with_suffix(".pdf")
    require(preview.is_file() and not preview.is_symlink())
    if preview.stat().st_size > MAX_PREVIEW:
        raise PreviewTooLarge
    pdf = preview.read_bytes()
    pages = check_pdf(pdf)
    if counts is not None:
        counts["pages"] = pages
    return "application/pdf", pdf


def inspect_file(raw, ext, budget, embedded=False, counts=None):
    require(0 < len(raw) <= 20 * MIB)
    if ext in OFFICE or ext == "zip":
        listing = budget.archive(raw, ext)
        if ext == "zip":
            rows = [["文件名", "大小（字节）", "格式", "SHA-256"], *listing]
            return "application/json", json.dumps({"sheets": [{"name": "压缩包清单", "rows": rows,
                    "truncated": False}]}, ensure_ascii=False).encode()
        if not embedded:
            try:
                return render_office(raw, ext, listing, counts)
            except PreviewTooLarge:
                raise
            except Exception as error:
                raise PreviewUnavailable from error
    elif ext in {"png", "jpg", "jpeg", "webp"}:
        budget.image(raw, ext)
    elif ext == "pdf":
        pages = check_pdf(raw)
        if counts is not None:
            counts["pages"] = pages
    elif ext in {"html", "htm", "txt", "md", "csv", "tsv", "json"}:
        text = raw.decode("utf-8-sig")
        require("\0" not in text)
        if ext == "json":
            json.loads(text, parse_constant=lambda _: require(False))
        elif ext in {"csv", "tsv"}:
            reader = csv.reader(io.StringIO(text, newline=""), delimiter="," if ext == "csv" else "\t", strict=True)
            width = len(next(reader))
            require(0 < width <= 4096 and all(len(row) == width for row in reader if row))
        elif ext in {"html", "htm"}:
            parser = OfflineHTML()
            parser.feed(text)
            parser.close()
            require(parser.opened and parser.closed)
            # A display hint for our report template, never a trust decision.
            if (counts is not None and text.startswith('<!doctype html><html lang="zh-CN"><meta charset="utf-8">')
                    and text.count('<script type="application/json" id="codex-report-v1">') == 1
                    and '<input id="query"' in text and '<button id="save">' in text
                    and '<script>const cells=' in text and text.endswith("</script></html>")):
                counts["report"] = 1
    else:
        raise ValueError("unsupported_type")
    return "", b""


def main():
    try:
        extension = sys.stdin.buffer.readline(12).strip().decode("ascii")
        counts = {}
        mime, data = inspect_file(sys.stdin.buffer.read(20 * MIB + 1), extension, Budget(), counts=counts)
        if len(data) > MAX_PREVIEW:
            raise PreviewTooLarge
        header = b"OK " + mime.encode("ascii")
        if counts and os.getenv("CODEX_PREVIEW_COUNTS") == "1":
            key, value = next(iter(counts.items()))
            header += f" {key}={value}".encode("ascii")
        sys.stdout.buffer.write(header + b"\n" + data)
    except PreviewUnavailable:
        sys.stdout.buffer.write(b"PREVIEW_FAILED\n")
    except PreviewTooLarge:
        sys.stdout.buffer.write(b"PREVIEW_LIMIT\n")
    except Exception:
        sys.stdout.buffer.write(b"REJECT\n")


if __name__ == "__main__":
    main()
