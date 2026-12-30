#!/usr/bin/env python3
"""Host-side Mac loopback HMAC-SHA256 bridge for allowlisted DingTalk DWS CLI (v1.0.72+) commands.

Security guarantees:
- Binds strictly to 127.0.0.1 (never 0.0.0.0 or LAN).
- Verifies X-Teruisi-Timestamp (<= 120s skew) and X-Teruisi-Signature (HMAC-SHA256).
- Uses subprocess.run([...], shell=False) with an explicit Shortcut allowlist and --format json.
- Never exposes personal chat outbound messaging (`chat +dm` / `chat +send-to-group`); all outbound
  chat replies strictly use the enterprise 「志高助手」 robot channel.
- Write commands require a verified confirmationDigest (>= 16 chars) from user confirmation.
- Supports smart 6-format document reading (adoc, axls, able, dlink, and Drive files .xlsx/.xls/
  .docx/.pdf/.csv/.md via isolated temporary download + built-in document_parser).
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

HOST = "127.0.0.1"
PORT = int(os.environ.get("TERUISI_DWS_BRIDGE_PORT", "5792"))
SECRET = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()
SHANGHAI_TZ = timezone(timedelta(hours=8))
MAX_DRIVE_DOWNLOAD_BYTES = 16 * 1024 * 1024
MAX_DRIVE_UPLOAD_BYTES = 20 * 1024 * 1024
PARSEABLE_FILE_EXTS = frozenset({"xlsx", "xls", "docx", "pdf", "csv", "tsv", "md", "markdown", "txt", "json", "yaml", "yml"})
_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,200}$")
CODE_DIGEST = hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()

# Allow importing backend/ai_assistant/document_parser.py without full Django startup.
_BACKEND_DIR = str(Path(__file__).resolve().parents[2] / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)


def resolve_dws_bin() -> str:
    explicit = os.environ.get("TERUISI_DWS_BIN", "").strip()
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        return explicit
    found = shutil.which("dws")
    if found:
        return found
    for candidate in (
        Path.home() / ".local/bin/dws",
        Path("/opt/homebrew/bin/dws"),
        Path("/usr/local/bin/dws"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return "dws"


def _clamp_int(val: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


def _clean_str(val: Any, max_len: int = 2000) -> str:
    s = str(val if val is not None else "").strip()
    return s[:max_len]


_SAFE_NODE_ID_RE = re.compile(r"^[A-Za-z0-9._:=+-]{1,240}$")
_ALIDOCS_NODE_URL_RE = re.compile(
    r"^https?://alidocs\.dingtalk\.com/i/nodes/([A-Za-z0-9._:=+-]{1,240})(?:[/?#].*)?$",
    re.IGNORECASE,
)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _extract_alidocs_node_id(raw_value: Any) -> str:
    text = _clean_str(raw_value, 500)
    match = _ALIDOCS_NODE_URL_RE.fullmatch(text)
    if match:
        return match.group(1)
    return text


def _validate_node_id(raw_value: Any) -> str:
    node_id = _clean_str(raw_value, 240)
    if (
        not node_id
        or node_id.startswith("-")
        or ".." in node_id
        or "/" in node_id
        or "\\" in node_id
        or not _SAFE_NODE_ID_RE.fullmatch(node_id)
    ):
        raise ValueError("invalid_node_id")
    return node_id


def _resolve_group_param(p: dict[str, Any]) -> str:
    return _clean_str(p.get("group") or p.get("conversationId") or p.get("cid") or p.get("groupName"), 256)


def _parse_shanghai_datetime(raw: str, *, end_of_day: bool = False) -> datetime | None:
    text = _clean_str(raw, 64)
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            d = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return None
        if end_of_day:
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=SHANGHAI_TZ)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ)


def _normalize_oa_epoch_ms(raw: str, *, default_dt: datetime, end_of_day: bool = False) -> str:
    text = _clean_str(raw, 64)
    if not text:
        return str(int(default_dt.timestamp() * 1000))
    if text.isdigit():
        num = int(text)
        return str(num if num > 10**11 else num * 1000)
    dt = _parse_shanghai_datetime(text, end_of_day=end_of_day)
    if dt is not None:
        return str(int(dt.timestamp() * 1000))
    return str(int(default_dt.timestamp() * 1000))


def _normalize_oa_date(raw: str) -> str:
    text = _clean_str(raw, 64)
    if not text:
        return ""
    if _DATE_ONLY_RE.fullmatch(text):
        return text
    if text.isdigit():
        iso = _ms_to_iso(text)
        if iso:
            return iso[:10]
    dt = _parse_shanghai_datetime(text, end_of_day=False)
    if dt is not None:
        return dt.strftime("%Y-%m-%d")
    return text


def _ms_to_iso(ts_ms: Any) -> str | None:
    try:
        n = int(ts_ms)
        if n <= 0:
            return None
        if n > 10**11:
            return datetime.fromtimestamp(n / 1000.0, tz=SHANGHAI_TZ).isoformat()
        return datetime.fromtimestamp(n, tz=SHANGHAI_TZ).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _resolve_dws_profile() -> str:
    explicit = os.environ.get("TERUISI_DWS_PROFILE", "").strip()
    if explicit:
        if not explicit.startswith("-") and _SAFE_PROFILE_RE.fullmatch(explicit):
            return explicit
        return ""
    cfg_candidates: list[Path] = []
    cfg_env = os.environ.get("TERUISI_DINGTALK_CONFIG_PATH", "").strip()
    if cfg_env:
        cfg_candidates.append(Path(cfg_env))
    runtime_env = os.environ.get("TERUISI_MAC_RUNTIME", "").strip()
    if runtime_env:
        rt_path = Path(runtime_env)
        cfg_candidates.append(rt_path.parent / "pg" / "dingtalk-ask.json")
        cfg_candidates.append(rt_path.parent.parent / "PostgreSQL" / "dingtalk-ask.json")
    for cand in cfg_candidates:
        try:
            if not cand.is_file() or cand.is_symlink() or cand.stat().st_size > 256 * 1024:
                continue
            raw = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            prof = str(raw.get("profile") or raw.get("dwsProfile") or "").strip()
            if prof and not prof.startswith("-") and _SAFE_PROFILE_RE.fullmatch(prof):
                return prof
    return ""


def _run_dws(cli_args: list[str], *, stdin_text: str | None = None, cwd: str | None = None, timeout: int = 28) -> tuple[int, Any, str]:
    dws_bin = resolve_dws_bin()
    full_args = list(cli_args)
    profile = _resolve_dws_profile()
    if profile and "--profile" not in full_args:
        full_args.extend(["--profile", profile])
    proc = subprocess.run(
        [dws_bin, *full_args],
        input=stdin_text,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )
    parsed: Any = None
    if proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = {"rawOutput": proc.stdout[:12000]}
    err_text = (proc.stderr or proc.stdout or "")[:1000]
    return proc.returncode, parsed, err_text


def _parse_local_document(raw_bytes: bytes, file_name: str) -> dict[str, Any]:
    # Lightweight standalone load of document_parser without Django ORM dependency.
    import importlib.util
    if "ai_assistant.policy" not in sys.modules:
        import types
        pkg = types.ModuleType("ai_assistant")
        pkg.__path__ = [os.path.join(_BACKEND_DIR, "ai_assistant")]
        sys.modules.setdefault("ai_assistant", pkg)
        pol = types.ModuleType("ai_assistant.policy")

        class AiError(Exception):
            def __init__(self, message, code="invalid_request", status=400):
                super().__init__(message)
                self.code = code
                self.status = status

        pol.AiError = AiError
        sys.modules["ai_assistant.policy"] = pol
    from ai_assistant.document_parser import parse_document
    return parse_document(raw_bytes, file_name=file_name, max_bytes=MAX_DRIVE_DOWNLOAD_BYTES, max_chars=28000, max_rows_per_sheet=80)


def _extract_node_meta(inspect_payload: Any) -> dict[str, Any]:
    if not isinstance(inspect_payload, dict):
        return {}
    d1 = inspect_payload.get("data")
    if isinstance(d1, dict):
        d2 = d1.get("data")
        if isinstance(d2, dict) and isinstance(d2.get("file"), dict):
            return d2["file"]
        if isinstance(d1.get("file"), dict):
            return d1["file"]
    if isinstance(inspect_payload.get("file"), dict):
        return inspect_payload["file"]
    return {}


def _inspect_node(node_id: str) -> dict[str, Any]:
    rc, parsed, _ = _run_dws(["drive", "+inspect", "--node", node_id, "--format", "json"], timeout=12)
    if rc != 0:
        return {}
    return _extract_node_meta(parsed)


def _resolve_dlink(node_id: str, max_hops: int = 3) -> tuple[str, dict[str, Any]]:
    visited: set[str] = set()
    cur = node_id
    meta: dict[str, Any] = {}
    for _ in range(max_hops):
        if not cur or cur in visited:
            break
        visited.add(cur)
        meta = _inspect_node(cur)
        ext = str(meta.get("extension") or "").lower()
        if ext != "dlink":
            return cur, meta
        rc, info, _ = _run_dws(["doc", "info", "--node", cur, "--format", "json"], timeout=12)
        if rc != 0 or not isinstance(info, dict):
            break
        src = (info.get("result") or info.get("data") or info).get("linkSourceInfo")
        target = src.get("nodeId") if isinstance(src, dict) else None
        if not isinstance(target, str) or not target.strip():
            break
        cur = target.strip()
    return cur, meta


def _enrich_search_results(payload: Any, max_inspect: int = 8) -> Any:
    if not isinstance(payload, dict):
        return payload
    candidates = None
    for key in ("documents", "items", "files"):
        if isinstance(payload.get(key), list):
            candidates = payload[key]
            break
    if candidates is None and isinstance(payload.get("data"), dict):
        inner = payload["data"]
        for key in ("documents", "items", "files"):
            if isinstance(inner.get(key), list):
                candidates = inner[key]
                break
        if candidates is None and isinstance(inner.get("data"), dict):
            for key in ("documents", "items", "files"):
                if isinstance(inner["data"].get(key), list):
                    candidates = inner["data"][key]
                    break
    if not candidates:
        return payload

    targets = [
        item for item in candidates[:max_inspect]
        if isinstance(item, dict) and item.get("nodeId") and not item.get("modifyTime")
    ]
    if not targets:
        return payload

    def fetch_one(nid: str) -> tuple[str, dict[str, Any]]:
        return nid, _inspect_node(nid)

    enriched: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for nid, meta in pool.map(lambda it: fetch_one(str(it["nodeId"])), targets):
            if meta:
                enriched[nid] = meta

    for item in targets:
        meta = enriched.get(str(item["nodeId"]))
        if not meta:
            continue
        if meta.get("modifyTime"):
            item["modifyTime"] = meta["modifyTime"]
            item["modifyTimeIso"] = _ms_to_iso(meta["modifyTime"])
        if meta.get("createTime"):
            item["createTimeIso"] = _ms_to_iso(meta["createTime"])
        if meta.get("extension"):
            item["extension"] = meta["extension"]
        if meta.get("type"):
            item["fileType"] = meta["type"]
        if meta.get("fileSize") is not None:
            item["fileSize"] = meta["fileSize"]
        if meta.get("docUrl"):
            item["docUrl"] = meta["docUrl"]
    return payload


def _read_sheet_node(node_id: str, meta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rc, listed, err = _run_dws(["sheet", "list", "--node", node_id, "--format", "json"], timeout=15)
    if rc != 0:
        return 422, {"ok": False, "nonRetryable": True, "error": "sheet_list_failed", "message": err[:400]}
    raw_sheets = []
    if isinstance(listed, dict):
        raw_sheets = listed.get("sheets") or (listed.get("data") or {}).get("sheets") or listed.get("result") or []
    if not isinstance(raw_sheets, list):
        raw_sheets = []
    parts: list[str] = []
    sheet_summaries: list[dict[str, Any]] = []
    for sheet in raw_sheets[:4]:
        if not isinstance(sheet, dict):
            continue
        sid = str(sheet.get("id") or sheet.get("sheetId") or "").strip()
        sname = str(sheet.get("name") or sheet.get("title") or sid or "Sheet")
        if not sid:
            continue
        r_rc, r_data, _ = _run_dws(
            ["sheet", "range", "read", "--node", node_id, "--sheet-id", sid, "--range", "A1:Z60", "--format", "json"],
            timeout=18,
        )
        if r_rc != 0 or not isinstance(r_data, dict):
            sheet_summaries.append({"name": sname, "sheetId": sid, "error": "range_read_failed"})
            continue
        cells = r_data.get("cells") or (r_data.get("data") or {}).get("cells") or []
        rows_txt: list[list[str]] = []
        for row in cells[:60]:
            if not isinstance(row, list):
                continue
            vals = [str((c.get("value") if isinstance(c, dict) else c) or "").replace("\n", " ").replace("|", "\\|").strip()[:80] for c in row[:24]]
            if any(vals):
                rows_txt.append(vals)
        sheet_summaries.append({"name": sname, "sheetId": sid, "rowsRead": len(rows_txt), "hasMore": bool(r_data.get("hasMore"))})
        if rows_txt:
            col_n = max(len(r) for r in rows_txt)
            head = [rows_txt[0][i] if i < len(rows_txt[0]) else f"列{i+1}" for i in range(col_n)]
            lines = [f"| {' | '.join(head)} |", f"| {' | '.join(['---'] * col_n)} |"]
            for body_r in rows_txt[1:]:
                padded = [body_r[i] if i < len(body_r) else "" for i in range(col_n)]
                lines.append(f"| {' | '.join(padded)} |")
            parts.append(f"### 工作表：{sname}\n" + "\n".join(lines))
    return 200, {
        "ok": True,
        "command": "doc.read",
        "result": {
            "nodeId": node_id,
            "name": meta.get("name") or node_id,
            "docFormat": "axls",
            "modifyTimeIso": _ms_to_iso(meta.get("modifyTime")),
            "sheets": sheet_summaries,
            "text": "\n\n".join(parts)[:28000] or "（在线电子表格暂无可读单元格内容）",
        },
    }


def _read_aitable_node(node_id: str, meta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    rc, tables_res, err = _run_dws(["aitable", "+table-list", "--base-id", node_id, "--format", "json"], timeout=18)
    if rc != 0:
        return 422, {"ok": False, "nonRetryable": True, "error": "aitable_read_failed", "message": err[:400]}
    tables = []
    if isinstance(tables_res, dict):
        d = tables_res.get("data") if isinstance(tables_res.get("data"), dict) else tables_res
        tables = d.get("tables") or d.get("items") or []
    out_tables: list[dict[str, Any]] = []
    for tbl in (tables if isinstance(tables, list) else [])[:3]:
        if not isinstance(tbl, dict):
            continue
        tid = str(tbl.get("id") or tbl.get("tableId") or "").strip()
        tname = str(tbl.get("name") or tid)
        if not tid:
            continue
        q_rc, q_res, _ = _run_dws(
            ["aitable", "+record-query", "--base-id", node_id, "--table-id", tid, "--limit", "30", "--format", "json"],
            timeout=18,
        )
        out_tables.append({
            "tableId": tid,
            "name": tname,
            "queryOk": q_rc == 0,
            "data": q_res if q_rc == 0 else None,
        })
    return 200, {
        "ok": True,
        "command": "doc.read",
        "result": {
            "nodeId": node_id,
            "name": meta.get("name") or node_id,
            "docFormat": "able",
            "modifyTimeIso": _ms_to_iso(meta.get("modifyTime")),
            "tables": out_tables,
        },
    }


def _read_drive_file_node(node_id: str, meta: dict[str, Any], ext: str) -> tuple[int, dict[str, Any]]:
    file_size = int(meta.get("fileSize") or 0)
    if file_size > MAX_DRIVE_DOWNLOAD_BYTES:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "file_too_large",
            "message": f"钉盘文件 {meta.get('name')} 大小超过 16 MB 直读上限（{file_size} bytes）",
        }
    orig_name = str(meta.get("name") or f"file.{ext}")
    if not orig_name.lower().endswith(f".{ext}"):
        orig_name = f"{orig_name}.{ext}"
    safe_local_name = f"downloaded.{ext}"
    with tempfile.TemporaryDirectory(prefix="teruisi-dws-read-") as tmpdir:
        rc, _, err = _run_dws(
            ["drive", "+download", "--node", node_id, "--output", safe_local_name, "--format", "json"],
            cwd=tmpdir,
            timeout=30,
        )
        local_path = os.path.join(tmpdir, safe_local_name)
        if rc != 0 or not os.path.isfile(local_path):
            return 422, {
                "ok": False,
                "nonRetryable": True,
                "error": "drive_download_failed",
                "message": f"下载钉盘文件失败：{err[:300]}",
            }
        raw = Path(local_path).read_bytes()
    try:
        parsed = _parse_local_document(raw, orig_name)
    except Exception as parse_err:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "document_parse_failed",
            "message": f"解析钉盘文件 {orig_name} 失败：{parse_err}",
        }
    return 200, {
        "ok": True,
        "command": "doc.read",
        "result": {
            "nodeId": node_id,
            "name": orig_name,
            "docFormat": ext,
            "fileSize": len(raw),
            "modifyTimeIso": _ms_to_iso(meta.get("modifyTime")),
            "docUrl": meta.get("docUrl") or "",
            "summary": parsed.get("summary"),
            "sheetCount": parsed.get("sheetCount"),
            "rowCount": parsed.get("rowCount"),
            "truncated": parsed.get("truncated"),
            "warnings": parsed.get("warnings"),
            "text": parsed.get("text"),
        },
    }


def _handle_smart_doc_read(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    raw_node = _clean_str(p.get("nodeId") or p.get("node") or p.get("docId") or p.get("url"), 500)
    node = _extract_alidocs_node_id(raw_node) if raw_node else ""
    query = _clean_str(p.get("query"), 200)
    scope = _clean_str(p.get("scope"), 20)
    kw = _clean_str(p.get("keyword"), 120)
    if not node and not query:
        return 422, {"ok": False, "nonRetryable": True, "error": "missing_target", "message": "doc.read 必须提供 nodeId 或 query"}

    # If user passed only a query title, attempt doc +fetch --query first, or inspect resolved node
    if not node:
        args = ["doc", "+fetch", "--query", query]
        if scope in ("full", "outline", "keyword"):
            args += ["--scope", scope]
        if scope == "keyword" and kw:
            args += ["--keyword", kw]
        args += ["--format", "json"]
        rc, parsed, err = _run_dws(args, timeout=24)
        if rc == 0:
            return 200, {"ok": True, "command": "doc.read", "result": parsed}
        return 422, {"ok": False, "nonRetryable": True, "error": "doc_fetch_failed", "message": f"按标题读取失败（可能为钉盘 Excel/Word/PDF 或多候选，请先 doc.search 获取 nodeId）：{err[:300]}"}

    try:
        validated_node = _validate_node_id(node)
    except ValueError:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_node_id", "message": "nodeId 包含非法字符、路径穿越片段或以连字符开头"}

    resolved_id, meta = _resolve_dlink(validated_node)
    try:
        resolved_id = _validate_node_id(resolved_id)
    except ValueError:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_node_id", "message": "解析后的 nodeId 非法"}
    ext = str(meta.get("extension") or "").lower()
    node_type = str(meta.get("type") or "").upper()

    if ext == "axls":
        return _read_sheet_node(resolved_id, meta)
    if ext == "able":
        return _read_aitable_node(resolved_id, meta)
    if node_type == "FILE" and ext in PARSEABLE_FILE_EXTS:
        return _read_drive_file_node(resolved_id, meta, ext)
    if node_type == "FILE" and ext and ext != "adoc":
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "unsupported_file_extension",
            "message": f"节点 {meta.get('name') or resolved_id} 类型为 .{ext}，暂不支持直接解析正文。",
            "file": meta,
        }

    args = ["doc", "+fetch", "--node", resolved_id]
    if scope in ("full", "outline", "keyword"):
        args += ["--scope", scope]
    if scope == "keyword" and kw:
        args += ["--keyword", kw]
    args += ["--format", "json"]
    rc, parsed, err = _run_dws(args, timeout=24)
    if rc == 0:
        return 200, {"ok": True, "command": "doc.read", "result": parsed}
    return 422, {
        "ok": False,
        "nonRetryable": True,
        "error": "doc_read_failed",
        "message": f"读取文档节点失败（type={node_type or 'unknown'}, ext={ext or 'unknown'}）：{err[:360]}",
    }


def _handle_drive_archive_file(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    file_name = _clean_str(p.get("fileName"), 180)
    content_b64 = _clean_str(p.get("contentBase64"), 24 * 1024 * 1024)
    folder_name = _clean_str(p.get("folderName"), 80) or f"AI生成归档-{datetime.now(SHANGHAI_TZ).strftime('%Y-%m')}"
    target_folder = _clean_str(p.get("folderId"), 160)
    if not file_name or not content_b64:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_params", "message": "drive.archive_file 必须提供 fileName 和 contentBase64"}
    try:
        raw = base64.b64decode(content_b64, validate=True)
    except ValueError:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_base64", "message": "contentBase64 解码失败"}
    if not 0 < len(raw) <= MAX_DRIVE_DOWNLOAD_BYTES:
        return 422, {"ok": False, "nonRetryable": True, "error": "file_too_large", "message": "归档文件必须小于 16 MB"}

    safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", file_name).strip(". ") or "report.bin"
    if not target_folder:
        # Look for existing archive folder or create it in root
        rc_s, s_res, _ = _run_dws(["drive", "+search", "--query", folder_name, "--limit", "5", "--format", "json"], timeout=15)
        if rc_s == 0 and isinstance(s_res, dict):
            d = s_res.get("data") if isinstance(s_res.get("data"), dict) else s_res
            items = d.get("items") or (d.get("data") or {}).get("items") or []
            for it in items:
                if isinstance(it, dict) and str(it.get("type") or "").upper() == "FOLDER" and it.get("name") == folder_name:
                    target_folder = str(it.get("nodeId") or "")
                    break
        if not target_folder:
            rc_c, c_res, _ = _run_dws(["drive", "+create-folder", "--name", folder_name, "--format", "json"], timeout=15)
            if rc_c == 0 and isinstance(c_res, dict):
                d = c_res.get("data") if isinstance(c_res.get("data"), dict) else c_res
                folder_obj = d.get("folder") or d.get("data") or d
                if isinstance(folder_obj, dict):
                    target_folder = str(folder_obj.get("nodeId") or folder_obj.get("fileId") or "")

    with tempfile.TemporaryDirectory(prefix="teruisi-dws-upload-") as tmpdir:
        local_path = os.path.join(tmpdir, safe_name)
        Path(local_path).write_bytes(raw)
        up_args = ["drive", "upload", "--file", safe_name, "--file-name", safe_name]
        if target_folder:
            up_args += ["--folder", target_folder]
        up_args += ["--yes", "--format", "json"]
        rc_u, u_res, err = _run_dws(up_args, cwd=tmpdir, timeout=40)
    if rc_u != 0:
        return 502, {"ok": False, "error": "drive_upload_failed", "message": err[:400]}
    return 200, {"ok": True, "command": "drive.archive_file", "result": {"folderName": folder_name, "folderId": target_folder, "upload": u_res}}


def build_command_invocation(command: str, p: dict[str, Any]) -> tuple[list[str], str | None]:
    # --- Docs / Drive / Wiki ---
    if command == "doc.recent":
        limit = _clamp_int(p.get("limit"), 15, 1, 20)
        args = ["drive", "+recent", "--limit", str(limit)]
        op_type = _clean_str(p.get("operateType"), 4)
        if op_type in ("0", "1"):
            args += ["--operate-type", op_type]
        args += ["--format", "json"]
        return args, None

    if command == "doc.search":
        query = _clean_str(p.get("query"), 200)
        limit = _clamp_int(p.get("limit"), 10, 1, 30)
        args = ["doc", "+search"]
        if query:
            args += ["--query", query]
        cursor = _clean_str(p.get("cursor"), 400)
        if cursor:
            args += ["--cursor", cursor]
        args += ["--limit", str(limit), "--format", "json"]
        return args, None

    if command == "drive.search":
        query = _clean_str(p.get("query"), 200)
        if not query:
            raise ValueError("drive.search requires query")
        limit = _clamp_int(p.get("limit"), 15, 1, 30)
        args = ["drive", "+search", "--query", query, "--limit", str(limit)]
        cursor = _clean_str(p.get("cursor"), 400)
        if cursor:
            args += ["--cursor", cursor]
        args += ["--format", "json"]
        return args, None

    if command == "drive.list":
        limit = _clamp_int(p.get("limit"), 20, 1, 50)
        args = ["drive", "+list", "--limit", str(limit)]
        folder_raw = _clean_str(p.get("folderId") or p.get("folder") or p.get("nodeId"), 200)
        if folder_raw:
            folder = _validate_node_id(folder_raw)
            args += ["--folder", folder]
        cursor = _clean_str(p.get("cursor"), 400)
        if cursor:
            args += ["--cursor", cursor]
        args += ["--format", "json"]
        return args, None

    if command == "wiki.list":
        space_type = _clean_str(p.get("spaceType") or "orgSpace", 20)
        if space_type not in ("orgSpace", "mySpace"):
            space_type = "orgSpace"
        limit = _clamp_int(p.get("limit"), 20, 1, 50)
        return ["wiki", "space", "list", "--type", space_type, "--limit", str(limit), "--format", "json"], None

    # --- Chat / Group history (READ-ONLY) ---
    if command == "chat.recent":
        limit = _clamp_int(p.get("limit"), 15, 1, 50)
        args = ["chat", "+recent-conversations", "--limit", str(limit)]
        start = _clean_str(p.get("start"), 64)
        if start:
            args += ["--start", start]
        args += ["--format", "json"]
        return args, None

    if command == "chat.messages":
        group = _resolve_group_param(p)
        chat_query = _clean_str(p.get("chatQuery") or p.get("query"), 200)
        if not group and not chat_query:
            raise ValueError("chat.messages requires group (conversationId/name) or chatQuery")
        limit = _clamp_int(p.get("limit"), 30, 1, 100)
        args = ["chat", "+chat-messages", "--no-reactions", "--limit", str(limit)]
        if group:
            args += ["--group", group]
        else:
            args += ["--chat-query", chat_query]
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        if start:
            args += ["--start", start]
        if end:
            args += ["--end", end]
        args += ["--format", "json"]
        return args, None

    if command == "chat.search":
        query = _clean_str(p.get("query"), 200)
        limit = _clamp_int(p.get("limit"), 20, 1, 50)
        args = ["chat", "+search-msg", "--limit", str(limit)]
        if query:
            args += ["--query", query]
        group = _resolve_group_param(p)
        if group:
            args += ["--group", group]
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        if start:
            args += ["--start", start]
        if end:
            args += ["--end", end]
        args += ["--format", "json"]
        return args, None

    if command == "chat.at_me":
        days = _clamp_int(p.get("days"), 7, 1, 30)
        limit = _clamp_int(p.get("limit"), 20, 1, 50)
        args = ["chat", "+at-me", "--days", str(days), "--limit", str(limit), "--no-reactions"]
        group = _resolve_group_param(p)
        if group:
            args += ["--group", group]
        args += ["--format", "json"]
        return args, None

    if command == "chat.unread":
        count = _clamp_int(p.get("limit") or p.get("count"), 20, 1, 50)
        return ["chat", "+unread-chats", "--count", str(count), "--format", "json"], None

    # --- Calendar / Todo / Minutes ---
    if command == "calendar.list":
        preset = _clean_str(p.get("preset"), 20).lower()
        if preset == "today":
            return ["calendar", "+today", "--format", "json"], None
        if preset == "week":
            return ["calendar", "+week", "--format", "json"], None
        args = ["calendar", "+agenda"]
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        if start:
            args += ["--start", start]
        if end:
            args += ["--end", end]
        limit = _clamp_int(p.get("limit"), 30, 1, 100)
        args += ["--limit", str(limit), "--format", "json"]
        return args, None

    if command == "calendar.free_slots":
        if p.get("inDays") is not None and str(p.get("inDays")).strip() != "":
            in_days = _clamp_int(p.get("inDays"), 0, 0, 30)
        else:
            date_raw = _clean_str(p.get("date"), 32)
            target_dt = _parse_shanghai_datetime(date_raw, end_of_day=False) if date_raw else None
            if target_dt is not None:
                delta_days = (target_dt.date() - datetime.now(SHANGHAI_TZ).date()).days
                in_days = max(0, min(30, delta_days))
            else:
                in_days = 0
        args = ["calendar", "+free-slots", "--in-days", str(in_days)]
        fr = _clean_str(p.get("fromHour"), 10)
        to = _clean_str(p.get("toHour"), 10)
        if fr:
            args += ["--from", fr]
        if to:
            args += ["--to", to]
        args += ["--format", "json"]
        return args, None

    if command == "calendar.conflicts":
        in_days = _clamp_int(p.get("inDays"), 0, 0, 30)
        return ["calendar", "+conflicts", "--in-days", str(in_days), "--format", "json"], None

    if command == "calendar.get":
        event_id = _clean_str(p.get("eventId"), 200)
        if not event_id:
            raise ValueError("calendar.get requires eventId")
        return ["calendar", "+get", "--event", event_id, "--format", "json"], None

    if command == "todo.get":
        task_id = _clean_str(p.get("taskId"), 200)
        if not task_id:
            raise ValueError("todo.get requires taskId")
        return ["todo", "+get", "--task-id", task_id, "--format", "json"], None

    if command == "todo.list":
        query = _clean_str(p.get("query"), 200)
        if query:
            return ["todo", "+search", "--query", query, "--format", "json"], None
        args = ["todo", "+get-my-tasks"]
        status = _clean_str(p.get("status"), 10).lower()
        if status in ("true", "false"):
            args += ["--status", status]
        size = _clamp_int(p.get("limit") or p.get("size"), 20, 1, 20)
        args += ["--size", str(size), "--format", "json"]
        return args, None

    if command == "minutes.latest":
        args = ["minutes", "+latest"]
        kw = _clean_str(p.get("query") or p.get("keyword"), 120)
        if kw:
            args += ["--keyword", kw]
        args += ["--format", "json"]
        return args, None

    if command == "minutes.search":
        query = _clean_str(p.get("query"), 200)
        limit = _clamp_int(p.get("limit"), 15, 1, 50)
        args = ["minutes", "+search", "--limit", str(limit)]
        if query:
            args += ["--query", query]
        args += ["--format", "json"]
        return args, None

    if command == "minutes.read":
        minute_id = _clean_str(p.get("minuteId") or p.get("id"), 200)
        if not minute_id:
            raise ValueError("minutes.read requires minuteId")
        return ["minutes", "+detail", "--id", minute_id, "--format", "json"], None

    # --- OA Approvals & Work Reports ---
    if command == "oa.list":
        scope = _clean_str(p.get("oaScope") or p.get("box") or "pending", 20).lower()
        sub = {
            "pending": "+list-pending",
            "submitted": "+list-submitted",
            "cc": "+list-cc",
            "executed": "+list-executed",
        }.get(scope, "+list-pending")
        max_limit = 50 if sub == "+list-pending" else 20
        limit = _clamp_int(p.get("limit"), 20, 1, max_limit)
        now = datetime.now(SHANGHAI_TZ)
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        args = ["oa", sub]
        if sub != "+list-pending":
            page = _clamp_int(p.get("page"), 1, 1, 50)
            args += ["--page", str(page)]
        args += ["--limit", str(limit)]
        if sub == "+list-pending":
            start_ms = _normalize_oa_epoch_ms(start, default_dt=now - timedelta(days=90), end_of_day=False)
            end_ms = _normalize_oa_epoch_ms(end, default_dt=now, end_of_day=True)
            args += ["--start", start_ms, "--end", end_ms]
        else:
            start_date = _normalize_oa_date(start)
            end_date = _normalize_oa_date(end)
            use_finish = scope == "executed" and (
                p.get("finishTime") is True
                or str(p.get("finishTime") or "").lower() in ("true", "1")
                or _clean_str(p.get("dateField"), 20).lower() == "finish"
            )
            from_flag = "--finish-time-from" if use_finish else "--create-time-from"
            to_flag = "--finish-time-to" if use_finish else "--create-time-to"
            if start_date:
                args += [from_flag, start_date]
            if end_date:
                args += [to_flag, end_date]
        args += ["--format", "json"]
        return args, None

    if command == "oa.detail":
        inst_id = _clean_str(p.get("instanceId"), 200)
        if not inst_id:
            raise ValueError("oa.detail requires instanceId")
        return ["oa", "approval", "detail", "--instance-id", inst_id, "--format", "json"], None

    if command == "report.list":
        box = _clean_str(p.get("box") or "inbox", 20).lower()
        sub = "+outbox-list" if box == "outbox" else "+inbox-list"
        size = _clamp_int(p.get("limit") or p.get("size"), 20, 1, 20)
        now = datetime.now(SHANGHAI_TZ)
        raw_start = _clean_str(p.get("start"), 64)
        raw_end = _clean_str(p.get("end"), 64)
        end_dt = _parse_shanghai_datetime(raw_end, end_of_day=True) if raw_end else now.replace(
            hour=23, minute=59, second=59, microsecond=0,
        )
        if end_dt is None:
            end_dt = now.replace(hour=23, minute=59, second=59, microsecond=0)
        start_dt = _parse_shanghai_datetime(raw_start, end_of_day=False) if raw_start else (
            end_dt - timedelta(days=14)
        ).replace(hour=0, minute=0, second=0, microsecond=0)
        if start_dt is None:
            start_dt = (end_dt - timedelta(days=14)).replace(hour=0, minute=0, second=0, microsecond=0)
        if start_dt >= end_dt:
            start_dt = (end_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if (end_dt - start_dt) > timedelta(days=19):
            start_dt = end_dt - timedelta(days=19)
        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        args = ["report", sub, "--size", str(size), "--start", start_iso, "--end", end_iso, "--format", "json"]
        return args, None

    if command == "report.latest":
        args = ["report", "+report-latest"]
        kw = _clean_str(p.get("query") or p.get("keyword"), 120)
        if kw:
            args += ["--keyword", kw]
        args += ["--format", "json"]
        return args, None

    # --- Mail & Contacts ---
    if command == "mail.list":
        box = _clean_str(p.get("box"), 20).lower()
        unread_only = (
            p.get("unreadOnly") is True
            or str(p.get("unreadOnly") or "").lower() in ("true", "1")
            or box == "unread"
        )
        limit = _clamp_int(p.get("limit"), 15, 1, 30)
        if unread_only:
            return ["mail", "+unread-mail", "--size", str(limit), "--format", "json"], None
        return ["mail", "+recent-mail", "--limit", str(limit), "--format", "json"], None

    if command == "mail.search":
        query = _clean_str(p.get("query"), 200)
        if not query:
            raise ValueError("mail.search requires query")
        size = _clamp_int(p.get("limit") or p.get("size"), 15, 1, 30)
        return ["mail", "+search-mail", "--query", query, "--size", str(size), "--format", "json"], None

    if command == "mail.read":
        msg_id = _clean_str(p.get("messageId") or p.get("id"), 200)
        if not msg_id:
            raise ValueError("mail.read requires messageId")
        args = ["mail", "+message", "--id", msg_id]
        email = _clean_str(p.get("email"), 200)
        if email:
            args += ["--email", email]
        args += ["--format", "json"]
        return args, None

    if command == "contact.search_person":
        query = _clean_str(p.get("query"), 120)
        if not query:
            raise ValueError("contact.search_person requires query")
        return ["aisearch", "+search-person", "--query", query, "--format", "json"], None

    if command == "contact.dept_members":
        dept = _clean_str(p.get("dept") or p.get("deptId") or p.get("query"), 120)
        if not dept:
            raise ValueError("contact.dept_members requires dept")
        if dept.isascii() and dept.isdigit() and int(dept) > 0:
            return ["contact", "+list-dept-members", "--depts", dept, "--format", "json"], None
        return ["contact", "+dept-members", "--dept", dept, "--format", "json"], None

    if command == "contact.by_mobile":
        mobile = _clean_str(p.get("mobile"), 30)
        if not mobile:
            raise ValueError("contact.by_mobile requires mobile")
        return ["contact", "+by-mobile", "--mobile", mobile, "--format", "json"], None

    # --- Confirmed WRITE commands ---
    if command == "calendar.create":
        title = _clean_str(p.get("title"), 200)
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        if not title or not start or not end:
            raise ValueError("calendar.create requires title, start (ISO8601), and end (ISO8601)")
        with_names = _clean_str(p.get("with"), 300)
        if with_names:
            return [
                "calendar", "+book",
                "--title", title,
                "--start", start,
                "--end", end,
                "--with", with_names,
                "--yes", "--format", "json",
            ], None
        args = ["calendar", "+create", "--title", title, "--start", start, "--end", end]
        desc = _clean_str(p.get("description"), 2000)
        loc = _clean_str(p.get("location"), 200)
        if desc:
            args += ["--desc", desc]
        if loc:
            args += ["--location", loc]
        args += ["--yes", "--format", "json"]
        return args, None

    if command == "calendar.reschedule":
        event_id = _clean_str(p.get("eventId") or p.get("event"), 200)
        start = _clean_str(p.get("start"), 64)
        end = _clean_str(p.get("end"), 64)
        if not event_id or not start or not end:
            raise ValueError("calendar.reschedule requires eventId, start, end")
        return ["calendar", "+reschedule", "--event", event_id, "--start", start, "--end", end, "--yes", "--format", "json"], None

    if command == "calendar.cancel":
        event_id = _clean_str(p.get("eventId") or p.get("event"), 200)
        if not event_id:
            raise ValueError("calendar.cancel requires eventId")
        return ["calendar", "+cancel-event", "--event", event_id, "--yes", "--format", "json"], None

    if command == "todo.create":
        title = _clean_str(p.get("title"), 200)
        if not title:
            raise ValueError("todo.create requires title")
        desc = _clean_str(p.get("description"), 1000)
        task_text = f"{title}（{desc}）" if desc else title
        assign_to = _clean_str(p.get("assignTo"), 100)
        due_at = _clean_str(p.get("dueAt"), 64)
        if assign_to:
            args = ["todo", "+assign", "--to", assign_to, "--task", task_text]
            if due_at:
                args += ["--due", due_at]
            return args + ["--yes", "--format", "json"], None
        args = ["todo", "+remind", "--task", task_text]
        if due_at:
            args += ["--at", due_at]
        args += ["--yes", "--format", "json"]
        return args, None

    if command == "todo.complete":
        task_id = _clean_str(p.get("taskId"), 200)
        if not task_id:
            raise ValueError("todo.complete requires taskId")
        return ["todo", "+complete", "--task-id", task_id, "--yes", "--format", "json"], None

    if command == "doc.draft":
        title = _clean_str(p.get("title"), 200)
        if not title:
            raise ValueError("doc.draft requires title")
        content = _clean_str(p.get("content"), 20000) or f"# {title}\n"
        args = ["doc", "+create", "--name", title, "--content", "-", "--doc-format", "markdown"]
        folder = _clean_str(p.get("folder"), 160)
        workspace = _clean_str(p.get("workspace"), 160)
        if folder:
            args += ["--folder", folder]
        elif workspace:
            args += ["--workspace", workspace]
        args += ["--format", "json"]
        return args, content

    if command == "sheet.create":
        name = _clean_str(p.get("title") or p.get("name"), 200)
        if not name:
            raise ValueError("sheet.create requires title")
        values = p.get("values")
        if not isinstance(values, list) or not values:
            headers, rows = p.get("headers"), p.get("rows")
            values = ([headers] if headers else []) + (rows if isinstance(rows, list) else [])
        if not values:
            raise ValueError("sheet.create requires headers or rows")
        args = ["sheet", "create-with-data", "--name", name, "--values", json.dumps(values, ensure_ascii=False)]
        folder = _clean_str(p.get("folder"), 160)
        workspace = _clean_str(p.get("workspace"), 160)
        if folder:
            args += ["--folder", folder]
        elif workspace:
            args += ["--workspace", workspace]
        args += ["--format", "json"]
        return args, None

    if command == "aitable.upsert":
        base_id = _clean_str(p.get("baseId"), 160)
        table_id = _clean_str(p.get("tableId"), 160)
        records = p.get("records")
        if not base_id or not table_id or not isinstance(records, list) or not records:
            raise ValueError("aitable.upsert requires baseId, tableId, and records array")
        return [
            "aitable", "+record-upsert",
            "--base-id", base_id,
            "--table-id", table_id,
            "--records", json.dumps(records, ensure_ascii=False),
            "--yes", "--format", "json",
        ], None

    if command == "reminder.send":
        title = _clean_str(p.get("title"), 200)
        if not title:
            raise ValueError("reminder.send requires title")
        msg = _clean_str(p.get("message"), 800)
        task_text = f"[提醒] {title}：{msg}" if msg else f"[提醒] {title}"
        args = ["todo", "+remind", "--task", task_text]
        due_at = _clean_str(p.get("dueAt"), 64)
        if due_at:
            args += ["--at", due_at]
        args += ["--yes", "--format", "json"]
        return args, None

    if command in ("oa.approve", "oa.reject"):
        inst_id = _clean_str(p.get("instanceId"), 200)
        task_id = _clean_str(p.get("taskId"), 200)
        if not inst_id or not task_id:
            raise ValueError(f"{command} requires instanceId and taskId")
        verb = "approve" if command == "oa.approve" else "reject"
        args = ["oa", "approval", verb, "--instance-id", inst_id, "--task-id", task_id]
        remark = _clean_str(p.get("remark"), 500)
        if remark:
            args += ["--remark", remark]
        args += ["--format", "json"]
        return args, None

    if command == "doc.read":
        raw_node = _clean_str(p.get("nodeId") or p.get("node") or p.get("docId") or p.get("url"), 500)
        node_id = _extract_alidocs_node_id(raw_node) if raw_node else ""
        query = _clean_str(p.get("query") or p.get("title"), 200)
        scope = _clean_str(p.get("scope") or "full", 20).lower()
        if scope not in ("full", "outline", "keyword"):
            scope = "full"
        if node_id:
            validated_node = _validate_node_id(node_id)
            args = ["doc", "+fetch", "--node", validated_node, "--scope", scope]
        elif query:
            args = ["doc", "+fetch", "--query", query, "--scope", scope]
        else:
            raise ValueError("doc.read requires nodeId/url or query")
        if scope == "keyword":
            kw = _clean_str(p.get("keyword") or p.get("query"), 120)
            if kw:
                args += ["--keyword", kw]
        args += ["--format", "json"]
        return args, None

    if command == "mail.send":
        to = _clean_str(p.get("to"), 500)
        subject = _clean_str(p.get("subject") or p.get("title"), 200)
        content = _clean_str(p.get("content"), 20000)
        if not to or not subject or not content:
            raise ValueError("mail.send requires to, subject, and content")
        args = ["mail", "message", "send", "--to", to, "--subject", subject, "--content", content]
        cc = _clean_str(p.get("cc"), 500)
        if cc:
            args += ["--cc", cc]
        args += ["--format", "json"]
        return args, None

    raise KeyError(command)


def _first_value(node: Any, key: str) -> str:
    queue = [node]
    while queue:
        current = queue.pop(0)
        if isinstance(current, dict):
            if isinstance(current.get(key), str) and current[key].strip():
                return current[key].strip()
            queue.extend(current.values())
        elif isinstance(current, list):
            queue.extend(current)
    return ""


def follow_up(command: str, params: dict[str, Any], parsed: Any) -> tuple[list[str] | None, str] | None:
    """A second step for what the first command cannot take: (args, what is lost if it fails).

    Booking by attendee names has no flag for the place or the notes.
    """
    if command != "calendar.create" or not _clean_str(params.get("with"), 300):
        return None
    changes, lost = [], []
    for key, flag, label, limit in (("location", "--location", "地点", 200), ("description", "--desc", "说明", 2000)):
        value = _clean_str(params.get(key), limit)
        if value:
            changes += [flag, value]
            lost.append(label)
    if not changes:
        return None
    note = f"日程已创建并邀请了参会人，但{'和'.join(lost)}没有写上，请到钉钉里补上"
    event_id = _first_value(parsed, "eventId") or _first_value(parsed, "id")
    args = ["calendar", "+update", "--event", event_id, *changes, "--yes", "--format", "json"] if event_id else None
    return args, note


_DEFAULT_TRACE_EXCLUDE_GROUPS = ("志高项目报数群",)
_DEFAULT_TRACE_PROJECT_GROUPS = (
    "运营部",
    "志高项目组",
    "志高项目价格问题处理群",
    "天猫志高品牌组",
    "【天猫渠道】-店长客服日常沟通群",
    "京东志高品牌组",
    "【京东-抖音渠道】-店长客服日常售前售后沟通群",
    "京东仓入仓/差异对接群",
    "拼多多志高品牌组",
    "【拼多多渠道】-店长客服沟通群",
    "京东/拼多多安德安装对接",
)
_STOCK_PLAN_GROUP_NAME = "志高/特睿思备货计划群"
_TRACE_BOT_MARKER = "志高助手"
_DIRECT_BOT_TITLE_MARKERS = ("助手", "机器人", "通知", "小秘书")
_DIRECT_BOT_EXACT_TITLES = frozenset({"志高助手", "钉钉管理助手"})


def _extract_list_from_dws(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    containers: list[dict[str, Any]] = [payload]
    for k in ("result", "data"):
        v = payload.get(k)
        if isinstance(v, dict):
            containers.append(v)
            for k2 in ("result", "data"):
                v2 = v.get(k2)
                if isinstance(v2, dict):
                    containers.append(v2)
        elif isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    for container in containers:
        for key in candidate_keys:
            val = container.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _parse_any_timestamp_seconds(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        n = float(val)
        if n <= 0:
            return None
        return n / 1000.0 if n > 10**11 else n
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit():
        n = float(int(s))
        return n / 1000.0 if n > 10**11 else n
    dt = _parse_shanghai_datetime(s, end_of_day=False)
    return dt.timestamp() if dt is not None else None


def _ts_to_shanghai_iso(val: Any) -> str | None:
    ts = _parse_any_timestamp_seconds(val)
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=SHANGHAI_TZ).isoformat(timespec="seconds")
    except (OSError, ValueError, OverflowError):
        return None


def _extract_self_identity_full(payload: Any) -> tuple[str, str, str]:
    """Extract (user_id, open_dingtalk_id, self_name) in memory only; never returned directly to callers."""
    if not isinstance(payload, (dict, list)):
        return "", "", ""
    containers: list[dict[str, Any]] = []
    queue: list[tuple[Any, int]] = [(payload, 0)]
    while queue:
        node, depth = queue.pop(0)
        if depth > 4:
            continue
        if isinstance(node, list):
            for elem in node[:5]:
                if isinstance(elem, (dict, list)):
                    queue.append((elem, depth + 1))
            continue
        if not isinstance(node, dict):
            continue
        containers.append(node)
        for k in ("result", "data", "user", "orgEmployeeModel", "employee", "profile"):
            v = node.get(k)
            if isinstance(v, (dict, list)):
                queue.append((v, depth + 1))
    user_id = ""
    open_dingtalk_id = ""
    self_name = ""
    for c in containers:
        if not user_id:
            for id_key in ("userId", "userid", "orgUserId", "staffId", "id"):
                cand = _clean_str(c.get(id_key), 128)
                if cand:
                    user_id = cand
                    break
        if not open_dingtalk_id:
            for oid_key in ("openDingTalkId", "open_dingtalk_id", "openId", "openid"):
                cand = _clean_str(c.get(oid_key), 128)
                if cand:
                    open_dingtalk_id = cand
                    break
        if not self_name:
            for name_key in ("orgUserName", "name", "nick", "displayName", "userName"):
                cand = _clean_str(c.get(name_key), 128)
                if cand:
                    self_name = cand
                    break
    return user_id, open_dingtalk_id, self_name


def _extract_self_identity(payload: Any) -> tuple[str, str]:
    """Backward-compatible helper returning (open_dingtalk_id or user_id, self_name)."""
    user_id, open_dingtalk_id, self_name = _extract_self_identity_full(payload)
    return (open_dingtalk_id or user_id), self_name


def _msg_sender_id(msg: dict[str, Any]) -> str:
    for key in ("senderId", "senderOpenId", "openSenderId"):
        val = _clean_str(msg.get(key), 128)
        if val:
            return val
    sender = msg.get("sender") or msg.get("from")
    if isinstance(sender, dict):
        for key in ("openDingTalkId", "senderId", "id", "userId"):
            val = _clean_str(sender.get(key), 128)
            if val:
                return val
    return ""


def _is_bot_direct_title(title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return True
    if t in _DIRECT_BOT_EXACT_TITLES:
        return True
    return any(marker in t for marker in _DIRECT_BOT_TITLE_MARKERS)


def _msg_group_name(msg: dict[str, Any]) -> str:
    for key in ("groupName", "chatName", "conversationTitle", "chatTitle", "title", "group"):
        val = _clean_str(msg.get(key), 200)
        if val:
            return val
    chat_obj = msg.get("chat") or msg.get("conversation")
    if isinstance(chat_obj, dict):
        for key in ("title", "name", "groupName"):
            val = _clean_str(chat_obj.get(key), 200)
            if val:
                return val
    return ""


def _msg_sender_name(msg: dict[str, Any]) -> str:
    for key in ("senderName", "senderNick", "fromName", "authorName"):
        val = _clean_str(msg.get(key), 120)
        if val:
            return val
    sender = msg.get("sender") or msg.get("from")
    if isinstance(sender, dict):
        for key in ("name", "nick", "displayName"):
            val = _clean_str(sender.get(key), 120)
            if val:
                return val
    elif isinstance(sender, str):
        return _clean_str(sender, 120)
    return ""


def _msg_text_body(msg: dict[str, Any], max_len: int = 240) -> str:
    for key in ("text", "content", "msgContent", "summary", "body", "message", "msgText"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    inner = parsed.get("text") or parsed.get("content") or parsed.get("title") or parsed.get("fileName")
                    if isinstance(inner, str) and inner.strip():
                        return " ".join(inner.split())[:max_len]
            return " ".join(s.split())[:max_len]
        if isinstance(val, dict):
            inner = val.get("text") or val.get("content") or val.get("title") or val.get("fileName")
            if isinstance(inner, str) and inner.strip():
                return " ".join(inner.split())[:max_len]
    return ""


def _msg_explicit_file_name(msg: dict[str, Any]) -> str:
    """Extract only explicit file-attachment names; never fall back to plain text body."""
    for key in ("fileName", "filename"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return _sanitize_file_name(val, "")
    for nested_key in ("file", "attachment"):
        nested = msg.get(nested_key)
        if isinstance(nested, dict):
            for key in ("fileName", "filename", "name", "title"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return _sanitize_file_name(val, "")
    content = msg.get("content")
    if isinstance(content, str) and content.strip().startswith("{"):
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("fileName", "filename"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    return _sanitize_file_name(val, "")
    elif isinstance(content, dict):
        for key in ("fileName", "filename"):
            val = content.get(key)
            if isinstance(val, str) and val.strip():
                return _sanitize_file_name(val, "")
    return ""


def _msg_file_name(msg: dict[str, Any]) -> str:
    for key in ("fileName", "filename", "name", "title"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return _sanitize_file_name(val, "")
    for nested_key in ("file", "content", "attachment"):
        nested = msg.get(nested_key)
        if isinstance(nested, dict):
            for key in ("fileName", "filename", "name", "title"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return _sanitize_file_name(val, "")
    body = _msg_text_body(msg, max_len=180)
    return _sanitize_file_name(body, "") if body else ""


def _is_excluded_group(name: str, exclude_set: set[str]) -> bool:
    if not name or not exclude_set:
        return False
    return name in exclude_set or any(ex in name for ex in exclude_set if ex)


_PII_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PII_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PII_SECRET_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*|\b(?:sk|ghp|gho|AIza)[-_A-Za-z0-9]{12,}\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b)",
    re.IGNORECASE,
)


_TRACE_KV_SECRET_RE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|token|ticket|session(?:id)?)\s*[:=]\s*['\"]?[^\s,;\"']{6,}['\"]?"
)
_TRACE_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")


def _scrub_trace_text(val: Any, max_len: int = 240) -> str:
    text = " ".join(str(val if val is not None else "").split()).strip()
    if not text:
        return ""
    text = _PII_SECRET_RE.sub("[REDACTED]", text)
    text = _TRACE_KV_SECRET_RE.sub("[REDACTED]", text)
    text = _TRACE_AWS_KEY_RE.sub("[REDACTED]", text)
    text = _PII_EMAIL_RE.sub("[EMAIL]", text)
    text = _PII_MOBILE_RE.sub("[PHONE]", text)
    return text[:max_len]


def _is_bot_sender(sender_name: str, msg: dict[str, Any] | None = None) -> bool:
    if sender_name and _TRACE_BOT_MARKER in sender_name:
        return True
    if isinstance(msg, dict):
        if msg.get("isRobot") is True or msg.get("isBot") is True:
            return True
        st = str(msg.get("senderType") or msg.get("userType") or msg.get("senderRole") or "").strip().lower()
        if st in ("bot", "robot", "app", "system"):
            return True
        sender_obj = msg.get("sender")
        if isinstance(sender_obj, dict):
            if sender_obj.get("isRobot") is True or sender_obj.get("isBot") is True:
                return True
            sub_t = str(sender_obj.get("type") or sender_obj.get("senderType") or "").strip().lower()
            if sub_t in ("bot", "robot", "app", "system"):
                return True
    return False


def _in_time_window(raw_ts: Any, start_ts: float, end_ts: float) -> bool:
    ts = _parse_any_timestamp_seconds(raw_ts)
    if ts is None:
        return True
    return start_ts <= ts < end_ts


def _project_oa_item(item: dict[str, Any]) -> dict[str, Any]:
    originator = item.get("originator")
    orig_name = _clean_str(
        item.get("originatorName")
        or (originator.get("name") if isinstance(originator, dict) else ""),
        60,
    )
    return {
        "instanceId": _clean_str(item.get("instanceId") or item.get("processInstanceId") or item.get("id"), 120),
        "title": _scrub_trace_text(item.get("title") or item.get("subject") or item.get("processName"), 160),
        "processName": _scrub_trace_text(item.get("processName") or item.get("bizType"), 100),
        "status": _clean_str(item.get("status") or item.get("state"), 40),
        "result": _clean_str(item.get("result") or item.get("approvalResult"), 40),
        "createTimeIso": _ts_to_shanghai_iso(item.get("createTime") or item.get("createdAt")),
        "finishTimeIso": _ts_to_shanghai_iso(item.get("finishTime") or item.get("completedAt") or item.get("updateTime")),
        "originatorName": orig_name,
    }


def _project_calendar_item(item: dict[str, Any]) -> dict[str, Any]:
    start_obj = item.get("start")
    end_obj = item.get("end")
    start_raw = (
        start_obj.get("dateTime") or start_obj.get("date")
        if isinstance(start_obj, dict)
        else (item.get("startTime") or start_obj)
    )
    end_raw = (
        end_obj.get("dateTime") or end_obj.get("date")
        if isinstance(end_obj, dict)
        else (item.get("endTime") or end_obj)
    )
    attendees = item.get("attendees")
    loc = item.get("location")
    loc_str = loc.get("displayName") if isinstance(loc, dict) else loc
    return {
        "eventId": _clean_str(item.get("id") or item.get("eventId"), 120),
        "summary": _scrub_trace_text(item.get("summary") or item.get("title") or item.get("subject"), 160),
        "startIso": _ts_to_shanghai_iso(start_raw),
        "endIso": _ts_to_shanghai_iso(end_raw),
        "location": _scrub_trace_text(loc_str, 100),
        "status": _clean_str(item.get("status"), 32),
        "attendeeCount": len(attendees) if isinstance(attendees, list) else None,
    }


def _project_todo_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "taskId": _clean_str(item.get("id") or item.get("taskId"), 120),
        "subject": _scrub_trace_text(item.get("subject") or item.get("title") or item.get("description"), 180),
        "done": bool(item.get("done") is True or str(item.get("status") or "").lower() in ("true", "done", "completed")),
        "dueTimeIso": _ts_to_shanghai_iso(item.get("dueTime") or item.get("dueAt")),
        "createdTimeIso": _ts_to_shanghai_iso(item.get("createdTime") or item.get("createTime")),
        "priority": item.get("priority") if isinstance(item.get("priority"), (int, str)) else None,
    }


def _project_report_item(item: dict[str, Any]) -> dict[str, Any]:
    summary_raw = item.get("summary") or item.get("title") or item.get("remark")
    if not summary_raw and isinstance(item.get("contents"), list):
        parts = []
        for c in item["contents"][:4]:
            if isinstance(c, dict):
                k = str(c.get("key") or "").strip()
                v = str(c.get("value") or "").strip()
                if v:
                    parts.append(f"{k}:{v}" if k else v)
        summary_raw = " | ".join(parts)
    return {
        "reportId": _clean_str(item.get("reportId") or item.get("id"), 120),
        "templateName": _scrub_trace_text(item.get("templateName") or item.get("title"), 80),
        "createTimeIso": _ts_to_shanghai_iso(item.get("createTime") or item.get("create_time") or item.get("createdAt")),
        "summary": _scrub_trace_text(summary_raw, 240),
    }


def _handle_trace_dingtalk_daily(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    now = datetime.now(SHANGHAI_TZ)
    default_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    start_date = _clean_str(p.get("startDate"), 32) or default_date
    end_date = _clean_str(p.get("endDate"), 32) or start_date
    if not _DATE_ONLY_RE.fullmatch(start_date) or not _DATE_ONLY_RE.fullmatch(end_date):
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date",
            "message": "startDate 与 endDate 必须为 YYYY-MM-DD 格式",
        }
    try:
        start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date",
            "message": "startDate 或 endDate 不是合法日历日期",
        }
    span_days = (end_d - start_d).days + 1
    if span_days < 1 or span_days > 7:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date_range",
            "message": "trace.dingtalk_daily 日期跨度必须在 1~7 天内且 endDate >= startDate",
        }

    budget_seconds = _clamp_int(p.get("budgetSeconds"), 18, 6, 60)
    raw_exclude = p.get("excludeGroups")
    exclude_groups = (
        [_clean_str(x, 120) for x in raw_exclude if _clean_str(x, 120)]
        if isinstance(raw_exclude, list)
        else list(_DEFAULT_TRACE_EXCLUDE_GROUPS)
    )
    exclude_set = set(exclude_groups)
    raw_project = p.get("projectGroups")
    project_groups = (
        [_clean_str(x, 120) for x in raw_project if _clean_str(x, 120)]
        if isinstance(raw_project, list)
        else list(_DEFAULT_TRACE_PROJECT_GROUPS)
    )

    next_day = (end_d + timedelta(days=1)).strftime("%Y-%m-%d")
    start_iso = f"{start_date}T00:00:00+08:00"
    end_iso = f"{next_day}T00:00:00+08:00"
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=SHANGHAI_TZ).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=SHANGHAI_TZ).timestamp() + 86400.0

    started_at = time.monotonic()
    deadline = started_at + float(budget_seconds)
    warnings: list[str] = []
    warnings_lock = threading.Lock()
    section_status: dict[str, str] = {}

    self_lock = threading.Lock()
    self_ready = threading.Event()
    self_info: dict[str, Any] = {"userId": "", "openId": "", "name": "", "resolved": False}

    conv_lock = threading.Lock()
    conv_ready = threading.Event()
    conv_state: dict[str, Any] = {"status": "", "directTargets": []}

    def _add_warning(msg: str) -> None:
        with warnings_lock:
            warnings.append(msg)

    def _remaining_timeout(cap: int = 12) -> int:
        rem = deadline - time.monotonic()
        if rem < 0.8:
            return 0
        return max(1, min(cap, int(rem)))

    def _run_bounded(label: str, args: list[str], cap: int = 12, *, retry_transient: bool = False) -> tuple[str, Any]:
        attempts = 2 if retry_transient else 1
        for attempt in range(attempts):
            t = _remaining_timeout(cap)
            if t <= 0:
                _add_warning(f"{label}: budget_exhausted")
                return "timeout", None
            try:
                rc, parsed, err = _run_dws(args, timeout=t)
            except subprocess.TimeoutExpired:
                _add_warning(f"{label}: timeout({t}s)")
                return "timeout", None
            except Exception as exc:
                _add_warning(f"{label}: {type(exc).__name__}")
                return "error", None
            if rc == 0:
                return "ok", parsed
            err_low = (err or "").lower()
            is_transient = any(
                marker in err_low
                for marker in ("retryable", "internal server error", "page_read_failed", "too many requests")
            )
            if attempt + 1 < attempts and is_transient and _remaining_timeout(cap) >= 3:
                time.sleep(0.3)
                continue
            _add_warning(f"{label}: dws_rc_{rc} ({err[:120]})")
            return "error", None
        return "error", None

    def task_sent_messages() -> tuple[str, dict[str, Any]]:
        # Resolve self identity inside this task so other tasks start immediately in parallel.
        self_user_id, self_open_id, self_name = "", "", ""
        try:
            self_st, self_payload = _run_bounded("self", ["contact", "user", "get-self", "--format", "json"], cap=8)
            if self_st == "ok":
                self_user_id, self_open_id, self_name = _extract_self_identity_full(self_payload)
        finally:
            with self_lock:
                self_info["userId"] = self_user_id
                self_info["openId"] = self_open_id
                self_info["name"] = self_name
                self_info["resolved"] = bool(self_open_id or self_user_id)
            self_ready.set()

        sender_query_id = self_open_id or self_user_id
        if not sender_query_id:
            _add_warning("self: unable_to_resolve_self_id")
            return "skipped", {"selfResolved": False, "items": []}
        st, data = _run_bounded(
            "sentMessages",
            [
                "chat", "+search-msg",
                "--senders", sender_query_id,
                "--start", start_iso,
                "--end", end_iso,
                "--no-reactions",
                "--page-all",
                "--page-limit", "4",
                "--format", "json",
            ],
        )
        if st != "ok":
            return st, {"selfResolved": True, "items": []}
        items = _extract_list_from_dws(data, ("messages", "items", "list", "records"))
        self_ids = {x for x in (self_open_id, self_user_id) if x}
        cleaned: list[dict[str, Any]] = []
        for m in items:
            # Guard against DWS returning other senders when filtering by sender.
            msg_sid = _msg_sender_id(m)
            if self_ids and msg_sid and msg_sid not in self_ids:
                continue
            gname = _msg_group_name(m)
            sname = _msg_sender_name(m)
            raw_t = m.get("createAt") or m.get("createTime") or m.get("sendTime") or m.get("timestamp") or m.get("time")
            if _is_excluded_group(gname, exclude_set) or _is_bot_sender(sname, m):
                continue
            if not _in_time_window(raw_t, start_ts, end_ts):
                continue
            cleaned.append({
                "sentAt": _ts_to_shanghai_iso(raw_t),
                "groupName": gname,
                "messageType": _clean_str(m.get("msgType") or m.get("messageType") or m.get("type") or "text", 32),
                "text": _scrub_trace_text(_msg_text_body(m, 240), 240),
                "_cid": _clean_str(m.get("conversationId") or m.get("cid"), 200),
            })
        return "ok", {"selfResolved": True, "items": cleaned[:100]}

    def task_chat_files() -> tuple[str, list[dict[str, Any]]]:
        st, data = _run_bounded(
            "chatFiles",
            [
                "chat", "+search-msg",
                "--message-type", "file",
                "--start", start_iso,
                "--end", end_iso,
                "--no-reactions",
                "--page-all",
                "--page-limit", "3",
                "--format", "json",
            ],
        )
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("messages", "items", "list", "files"))
        cleaned: list[dict[str, Any]] = []
        for m in items:
            gname = _msg_group_name(m)
            sname = _msg_sender_name(m)
            raw_t = m.get("createAt") or m.get("createTime") or m.get("sendTime") or m.get("timestamp") or m.get("time")
            if _is_excluded_group(gname, exclude_set) or _is_bot_sender(sname, m):
                continue
            if not _in_time_window(raw_t, start_ts, end_ts):
                continue
            fname = _msg_file_name(m)
            if not fname:
                continue
            cleaned.append({
                "fileName": fname,
                "sentAt": _ts_to_shanghai_iso(raw_t),
                "groupName": gname,
                "senderName": sname,
                "_cid": _clean_str(m.get("conversationId") or m.get("cid"), 200),
            })
        return "ok", cleaned[:80]

    def task_conversations() -> tuple[str, dict[str, Any]]:
        st = "error"
        direct_targets: list[dict[str, str]] = []
        try:
            page_limit = "25" if budget_seconds > 22 else "6"
            conv_cap = 22 if budget_seconds > 22 else 12
            st, data = _run_bounded(
                "conversations",
                [
                    "chat", "+recent-conversations",
                    "--start", start_iso,
                    "--end", end_iso,
                    "--limit", "100",
                    "--page-limit", page_limit,
                    "--page-delay", "0",
                    "--format", "json",
                ],
                cap=conv_cap,
            )
            if st != "ok":
                return st, {"items": [], "cidMap": {}}
            raw_convs = _extract_list_from_dws(data, ("conversations", "chats", "items", "list"))
            convs: list[dict[str, Any]] = []
            cid_map: dict[str, str] = {}
            for c in raw_convs:
                title = _clean_str(c.get("title") or c.get("name") or c.get("groupName") or "", 200)
                cid = _clean_str(c.get("conversationId") or c.get("cid") or "", 200)
                conv_type = _clean_str(c.get("type") or c.get("chatType") or "", 32)
                if cid and title:
                    cid_map[cid] = title
                if cid and conv_type.lower() in ("direct", "single", "dm"):
                    direct_targets.append({"cid": cid, "title": title})
                if _is_excluded_group(title, exclude_set):
                    continue
                convs.append({
                    "title": title,
                    "type": conv_type,
                    "lastActiveAt": _ts_to_shanghai_iso(
                        c.get("latestMessageTime")
                        or c.get("lastMessageTime")
                        or c.get("lastActiveTime")
                        or c.get("updateTime")
                        or c.get("modifyTime")
                    ),
                    "messageCount": c.get("messageCount") if isinstance(c.get("messageCount"), int) else None,
                })
            return "ok", {"items": convs[:50], "cidMap": cid_map}
        finally:
            with conv_lock:
                conv_state["status"] = st
                conv_state["directTargets"] = direct_targets
            conv_ready.set()

    def task_project_groups() -> tuple[str, list[dict[str, Any]]]:
        # Query configured projectGroups directly so noisy groups never crowd them out.
        target_groups = [g for g in project_groups if g and not _is_excluded_group(g, exclude_set)]
        if not target_groups:
            return "ok", []
        max_groups = 12 if budget_seconds >= 16 else 4
        truncated_groups = len(target_groups) > max_groups
        selected_groups = target_groups[:max_groups]
        if truncated_groups:
            _add_warning(f"projectGroupMessages: truncated_groups({len(selected_groups)}/{len(target_groups)})")

        def _fetch_one_group(gname: str) -> tuple[str, dict[str, Any]]:
            if _remaining_timeout(12) <= 0:
                _add_warning(f"projectGroup:{gname}: budget_exhausted")
                return "timeout", {"groupName": gname, "status": "timeout", "messages": []}
            gst, gdata = _run_bounded(
                f"projectGroup:{gname}",
                [
                    "chat", "+chat-messages",
                    "--group", gname,
                    "--start", start_iso,
                    "--end", end_iso,
                    "--no-reactions",
                    "--limit", "40",
                    "--format", "json",
                ],
            )
            if gst != "ok":
                return gst, {"groupName": gname, "status": gst, "messages": []}
            raw_msgs = _extract_list_from_dws(gdata, ("messages", "items", "list"))
            msgs: list[dict[str, Any]] = []
            for m in raw_msgs:
                sname = _msg_sender_name(m)
                raw_t = m.get("createAt") or m.get("createTime") or m.get("sendTime") or m.get("timestamp") or m.get("time")
                if _is_bot_sender(sname, m):
                    continue
                if not _in_time_window(raw_t, start_ts, end_ts):
                    continue
                raw_full = _msg_text_body(m, 2000)
                body = _scrub_trace_text(raw_full, 240)
                if not body:
                    continue
                msgs.append({
                    "sentAt": _ts_to_shanghai_iso(raw_t),
                    "senderName": sname,
                    "text": body,
                    "_rawText": raw_full,
                    "_isAtMe": bool(m.get("isAtMe") is True),
                })
            return "ok", {"groupName": gname, "status": "ok", "messages": msgs[:40]}

        proj_results: list[dict[str, Any]] = []
        statuses: list[str] = []
        gpool = ThreadPoolExecutor(max_workers=min(6, len(selected_groups)))
        try:
            futs = [(g, gpool.submit(_fetch_one_group, g)) for g in selected_groups]
            rem = max(0.2, deadline - time.monotonic())
            done_futs, _ = futures_wait([f for _, f in futs], timeout=rem)
            for gname, fut in futs:
                if fut in done_futs:
                    try:
                        gst, entry = fut.result(timeout=0)
                        statuses.append(gst)
                        proj_results.append(entry)
                    except Exception as exc:
                        statuses.append("error")
                        _add_warning(f"projectGroup:{gname}: {type(exc).__name__}")
                        proj_results.append({"groupName": gname, "status": "error", "messages": []})
                else:
                    fut.cancel()
                    statuses.append("timeout")
                    _add_warning(f"projectGroup:{gname}: budget_timeout")
                    proj_results.append({"groupName": gname, "status": "timeout", "messages": []})
        finally:
            gpool.shutdown(wait=False, cancel_futures=True)

        if all(s == "ok" for s in statuses):
            overall = "degraded" if truncated_groups else "ok"
        elif any(s == "ok" for s in statuses):
            overall = "degraded"
        else:
            overall = statuses[0]
        return overall, proj_results

    def task_stock_plan_messages() -> tuple[str, list[dict[str, Any]]]:
        # Dedicated stock plan group: NEVER filter bot messages (志高助手 / 特能干 push stock plans).
        st, data = _run_bounded(
            "stockPlanMessages",
            [
                "chat", "+chat-messages",
                "--group", _STOCK_PLAN_GROUP_NAME,
                "--start", start_iso,
                "--end", end_iso,
                "--no-reactions",
                "--limit", "50",
                "--format", "json",
            ],
        )
        if st != "ok":
            return st, []
        raw_msgs = _extract_list_from_dws(data, ("messages", "items", "list"))
        msgs: list[dict[str, Any]] = []
        for m in raw_msgs:
            sname = _msg_sender_name(m)
            raw_t = m.get("createAt") or m.get("createTime") or m.get("sendTime") or m.get("timestamp") or m.get("time")
            if not _in_time_window(raw_t, start_ts, end_ts):
                continue
            body = _scrub_trace_text(_msg_text_body(m, 400), 400)
            if not body:
                continue
            msgs.append({
                "sentAt": _ts_to_shanghai_iso(raw_t),
                "senderName": sname,
                "text": body,
            })
        return "ok", msgs[:40]

    def task_direct_messages() -> tuple[str, list[dict[str, Any]]]:
        wait_conv = min(23.0 if budget_seconds > 22 else 13.0, max(0.1, deadline - time.monotonic() - 0.5))
        if not conv_ready.wait(timeout=wait_conv):
            _add_warning("directMessages: conversations_wait_timeout")
            return "timeout", []
        wait_self = min(5.0, max(0.1, deadline - time.monotonic() - 0.5))
        self_ready.wait(timeout=wait_self)

        with conv_lock:
            c_status = str(conv_state.get("status") or "")
            raw_targets = list(conv_state.get("directTargets") or [])
        if c_status != "ok":
            return ("skipped" if not c_status else c_status), []

        with self_lock:
            s_uid = str(self_info.get("userId") or "")
            s_oid = str(self_info.get("openId") or "")
            s_name = str(self_info.get("name") or "")
        self_ids = {x for x in (s_oid, s_uid) if x}

        max_peers = 20 if budget_seconds > 22 else 8
        seen_cids: set[str] = set()
        selected_targets: list[tuple[str, str, bool]] = []
        peer_count = 0
        total_eligible_peers = 0
        truncated_peers = False
        self_count = 0
        for t in raw_targets:
            cid = str(t.get("cid") or "").strip()
            title = str(t.get("title") or "").strip()
            if not cid or cid in seen_cids:
                continue
            if _is_bot_direct_title(title) or _is_excluded_group(title, exclude_set):
                continue
            seen_cids.add(cid)
            is_self_tx = bool(s_name and title == s_name)
            if is_self_tx:
                if self_count >= 1:
                    continue
                self_count += 1
                selected_targets.append((cid, title, True))
            else:
                total_eligible_peers += 1
                if peer_count >= max_peers:
                    truncated_peers = True
                    continue
                peer_count += 1
                selected_targets.append((cid, title, False))
        if truncated_peers:
            _add_warning(f"directMessages: truncated_peers({peer_count}/{total_eligible_peers})")

        if not selected_targets:
            return "ok", []

        def _fetch_one_direct(cid: str, peer_name: str, is_self_tx: bool) -> tuple[str, dict[str, Any] | None]:
            safe_label = f"directChat:{peer_name[:40]}"
            if _remaining_timeout(10) <= 0:
                _add_warning(f"{safe_label}: budget_exhausted")
                return "timeout", None
            dst, ddata = _run_bounded(
                safe_label,
                [
                    "chat", "+chat-messages",
                    "--group", cid,
                    "--start", start_iso,
                    "--end", end_iso,
                    "--no-reactions",
                    "--limit", "30",
                    "--format", "json",
                ],
                cap=10,
            )
            if dst != "ok":
                return dst, None
            raw_msgs = _extract_list_from_dws(ddata, ("messages", "items", "list"))
            dedup_seen: set[tuple[Any, ...]] = set()
            msgs_out: list[dict[str, Any]] = []
            sent_count = 0
            received_count = 0
            for m in raw_msgs:
                sname = _msg_sender_name(m)
                raw_t = m.get("createAt") or m.get("createTime") or m.get("sendTime") or m.get("timestamp") or m.get("time")
                if _is_bot_sender(sname, m):
                    continue
                if not _in_time_window(raw_t, start_ts, end_ts):
                    continue
                msg_type = _clean_str(m.get("msgType") or m.get("messageType") or m.get("type") or "text", 32)
                if is_self_tx:
                    fname = _msg_explicit_file_name(m)
                    body = _scrub_trace_text(fname, 80) if fname else "[本人自传消息]"
                else:
                    body = _scrub_trace_text(_msg_text_body(m, 240), 240)
                    if not body:
                        fname = _msg_file_name(m)
                        if fname:
                            body = _scrub_trace_text(f"[文件] {fname}", 240)
                if not body:
                    continue

                msg_sid = _msg_sender_id(m)
                if msg_sid and self_ids:
                    is_sent = msg_sid in self_ids
                elif s_name and sname:
                    is_sent = (sname == s_name)
                else:
                    is_sent = False
                direction = "sent" if is_sent else "received"
                sent_iso = _ts_to_shanghai_iso(raw_t)
                dedup_key = (sent_iso, direction, sname, msg_type, body)
                if dedup_key in dedup_seen:
                    continue
                dedup_seen.add(dedup_key)
                if is_sent:
                    sent_count += 1
                else:
                    received_count += 1
                if len(msgs_out) < 15:
                    msgs_out.append({
                        "sentAt": sent_iso,
                        "direction": direction,
                        "senderName": _scrub_trace_text(sname, 120),
                        "messageType": msg_type,
                        "text": body,
                    })
            return "ok", {
                "peerName": _scrub_trace_text(peer_name, 120),
                "isSelfTransfer": is_self_tx,
                "repliedByMe": sent_count > 0,
                "receivedCount": received_count,
                "sentCount": sent_count,
                "messages": msgs_out,
            }

        dm_results: list[dict[str, Any]] = []
        statuses: list[str] = []
        dpool = ThreadPoolExecutor(max_workers=min(4, len(selected_targets)))
        try:
            futs = [
                (peer_name, dpool.submit(_fetch_one_direct, cid, peer_name, is_self_tx))
                for cid, peer_name, is_self_tx in selected_targets
            ]
            rem = max(0.2, deadline - time.monotonic())
            done_futs, _ = futures_wait([f for _, f in futs], timeout=rem)
            for peer_name, fut in futs:
                if fut in done_futs:
                    try:
                        dst, entry = fut.result(timeout=0)
                        statuses.append(dst)
                        if entry is not None:
                            dm_results.append(entry)
                    except Exception as exc:
                        statuses.append("error")
                        _add_warning(f"directChat:{peer_name[:40]}: {type(exc).__name__}")
                else:
                    fut.cancel()
                    statuses.append("timeout")
                    _add_warning(f"directChat:{peer_name[:40]}: budget_timeout")
        finally:
            dpool.shutdown(wait=False, cancel_futures=True)

        if all(s == "ok" for s in statuses):
            overall = "degraded" if truncated_peers else "ok"
        elif any(s == "ok" for s in statuses):
            overall = "degraded"
        else:
            overall = statuses[0]
        return overall, dm_results

    def task_drive_recent() -> tuple[str, dict[str, Any]]:
        edited: list[dict[str, Any]] = []
        viewed: list[dict[str, Any]] = []
        statuses: list[str] = []
        for idx, (op_type, label, target_list) in enumerate((("1", "driveEdited", edited), ("0", "driveViewed", viewed))):
            if idx > 0 and (deadline - time.monotonic()) >= 4.0:
                time.sleep(0.6)
            st, data = _run_bounded(
                label,
                ["drive", "+recent", "--operate-type", op_type, "--limit", "20", "--format", "json"],
                retry_transient=True,
            )
            statuses.append(st)
            if st != "ok":
                continue
            items = _extract_drive_items(data)
            for it in items:
                raw_t = (
                    it.get("modifyTime")
                    or it.get("updateTime")
                    or it.get("operateTime")
                    or it.get("accessTime")
                    or it.get("lastAccessTime")
                    if op_type == "1"
                    else it.get("accessTime")
                    or it.get("lastAccessTime")
                    or it.get("operateTime")
                    or it.get("modifyTime")
                )
                ts = _parse_any_timestamp_seconds(raw_t)
                if ts is None or not (start_ts <= ts < end_ts):
                    continue
                target_list.append({
                    "nodeId": _clean_str(it.get("nodeId") or it.get("fileId") or "", 120),
                    "name": _scrub_trace_text(it.get("name") or "", 200),
                    "extension": _clean_str(it.get("extension") or "", 24),
                    "timeIso": _ts_to_shanghai_iso(raw_t),
                })
        overall = "ok" if all(s == "ok" for s in statuses) else ("degraded" if any(s == "ok" for s in statuses) else statuses[0])
        return overall, {"edited": edited, "viewed": viewed}

    def task_oa_submitted() -> tuple[str, list[dict[str, Any]]]:
        st, data = _run_bounded(
            "oaSubmitted",
            [
                "oa", "+list-submitted",
                "--create-time-from", start_date,
                "--create-time-to", end_date,
                "--page", "1",
                "--limit", "20",
                "--format", "json",
            ],
            retry_transient=True,
        )
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("items", "list", "records", "instances"))[:20]
        return "ok", [_project_oa_item(it) for it in items]

    def task_oa_executed() -> tuple[str, list[dict[str, Any]]]:
        st, data = _run_bounded(
            "oaExecuted",
            [
                "oa", "+list-executed",
                "--finish-time-from", start_date,
                "--finish-time-to", end_date,
                "--page", "1",
                "--limit", "20",
                "--format", "json",
            ],
            retry_transient=True,
        )
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("items", "list", "records", "instances"))[:20]
        return "ok", [_project_oa_item(it) for it in items]

    def task_calendar() -> tuple[str, list[dict[str, Any]]]:
        st, data = _run_bounded(
            "calendar",
            ["calendar", "+agenda", "--start", start_iso, "--end", end_iso, "--limit", "30", "--format", "json"],
        )
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("events", "items", "list"))[:30]
        return "ok", [_project_calendar_item(it) for it in items]

    def task_todos() -> tuple[str, list[dict[str, Any]]]:
        st, data = _run_bounded("todos", ["todo", "+get-my-tasks", "--size", "20", "--format", "json"])
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("tasks", "todoCards", "items", "list"))[:20]
        return "ok", [_project_todo_item(it) for it in items]

    def task_recent_reports() -> tuple[str, list[dict[str, Any]]]:
        rep_start_d = start_d - timedelta(days=3)
        if (end_d - rep_start_d).days > 19:
            rep_start_d = end_d - timedelta(days=19)
        st, data = _run_bounded(
            "recentReports",
            [
                "report", "+outbox-list",
                "--size", "10",
                "--start", f"{rep_start_d.strftime('%Y-%m-%d')}T00:00:00+08:00",
                "--end", f"{end_date}T23:59:59+08:00",
                "--format", "json",
            ],
        )
        if st != "ok":
            return st, []
        items = _extract_list_from_dws(data, ("reports", "dataList", "items", "list"))[:10]
        return "ok", [_project_report_item(it) for it in items]

    pool = ThreadPoolExecutor(max_workers=12)
    try:
        future_map = {
            "sentMessages": pool.submit(task_sent_messages),
            "chatFiles": pool.submit(task_chat_files),
            "conversations": pool.submit(task_conversations),
            "projectGroupMessages": pool.submit(task_project_groups),
            "stockPlanMessages": pool.submit(task_stock_plan_messages),
            "directMessages": pool.submit(task_direct_messages),
            "driveRecent": pool.submit(task_drive_recent),
            "oaSubmitted": pool.submit(task_oa_submitted),
            "oaExecuted": pool.submit(task_oa_executed),
            "calendar": pool.submit(task_calendar),
            "todos": pool.submit(task_todos),
            "recentReports": pool.submit(task_recent_reports),
        }
        wait_timeout = max(0.2, deadline - time.monotonic())
        done, _not_done = futures_wait(list(future_map.values()), timeout=wait_timeout)
        results: dict[str, Any] = {}
        for key, fut in future_map.items():
            if fut in done:
                try:
                    st, val = fut.result(timeout=0)
                    section_status[key] = st
                    results[key] = val
                except Exception as exc:
                    section_status[key] = "error"
                    _add_warning(f"{key}: {type(exc).__name__}")
            else:
                fut.cancel()
                section_status[key] = "timeout"
                _add_warning(f"{key}: budget_timeout")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    with self_lock:
        resolved_self_name = str(self_info.get("name") or "")

    sent_block = results.get("sentMessages") if isinstance(results.get("sentMessages"), dict) else {}
    conv_block = results.get("conversations") if isinstance(results.get("conversations"), dict) else {}
    cid_map = conv_block.get("cidMap") if isinstance(conv_block.get("cidMap"), dict) else {}
    drive_block = results.get("driveRecent") if isinstance(results.get("driveRecent"), dict) else {}

    def _enrich_and_filter_group(
        raw_items: list[dict[str, Any]],
        cap_n: int,
        *,
        redact_self_transfer: bool = False,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in raw_items:
            cid = item.pop("_cid", "")
            gname = item.get("groupName") or ""
            if not gname and cid and cid in cid_map:
                gname = cid_map[cid]
                item["groupName"] = gname
            if _is_excluded_group(gname, exclude_set):
                continue
            if (
                redact_self_transfer
                and resolved_self_name
                and gname == resolved_self_name
                and str(item.get("messageType") or "").strip().lower() != "file"
            ):
                item["text"] = "[本人自传消息]"
            out.append(item)
            if len(out) >= cap_n:
                break
        return out

    sent_items = _enrich_and_filter_group(list(sent_block.get("items") or []), 80, redact_self_transfer=True)
    chat_file_items = _enrich_and_filter_group(list(results.get("chatFiles") or []), 60)

    proj_groups_clean: list[dict[str, Any]] = []
    for grp in (results.get("projectGroupMessages") or []):
        if not isinstance(grp, dict):
            continue
        clean_msgs: list[dict[str, Any]] = []
        for msg in (grp.get("messages") or []):
            if not isinstance(msg, dict):
                continue
            raw_txt = str(msg.pop("_rawText", "") or msg.get("text") or "")
            is_at = bool(msg.pop("_isAtMe", False))
            msg["mentionsMe"] = bool(is_at or (resolved_self_name and f"@{resolved_self_name}" in raw_txt))
            clean_msgs.append(msg)
        proj_groups_clean.append({
            "groupName": grp.get("groupName") or "",
            "status": grp.get("status") or "ok",
            "messages": clean_msgs,
        })

    with warnings_lock:
        warnings_snapshot = list(warnings)

    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    return 200, {
        "ok": True,
        "command": "trace.dingtalk_daily",
        "result": {
            "startDate": start_date,
            "endDate": end_date,
            "selfResolved": bool(sent_block.get("selfResolved")),
            "budgetSeconds": budget_seconds,
            "elapsedMs": elapsed_ms,
            "sectionStatus": section_status,
            "warnings": warnings_snapshot,
            "sentMessages": sent_items,
            "chatFiles": chat_file_items,
            "conversations": conv_block.get("items") or [],
            "projectGroupMessages": proj_groups_clean,
            "stockPlanMessages": results.get("stockPlanMessages") or [],
            "directMessages": results.get("directMessages") or [],
            "driveRecent": {
                "edited": drive_block.get("edited") or [],
                "viewed": drive_block.get("viewed") or [],
            },
            "oa": {
                "submitted": results.get("oaSubmitted") or [],
                "executed": results.get("oaExecuted") or [],
            },
            "calendar": results.get("calendar") or [],
            "todos": results.get("todos") or [],
            "recentReports": results.get("recentReports") or [],
        },
    }


def _extract_mentions_containers(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Return (conversation_entries, flat_messages, pagination_incomplete)."""
    incomplete = False
    conv_entries: list[dict[str, Any]] = []
    flat_msgs: list[dict[str, Any]] = []
    if isinstance(payload, list):
        flat_msgs = [x for x in payload if isinstance(x, dict)]
        return conv_entries, flat_msgs, incomplete
    if not isinstance(payload, dict):
        return conv_entries, flat_msgs, incomplete

    containers: list[dict[str, Any]] = [payload]
    for k in ("result", "data"):
        v = payload.get(k)
        if isinstance(v, dict):
            containers.append(v)
            for k2 in ("result", "data"):
                v2 = v.get(k2)
                if isinstance(v2, dict):
                    containers.append(v2)

    for c in containers:
        if (
            c.get("success") is False
            or c.get("hasMore") is True
            or c.get("complete") is False
            or c.get("truncated") is True
            or c.get("sourceExhausted") is False
        ):
            incomplete = True
        paging = c.get("paging")
        if isinstance(paging, dict) and (
            paging.get("truncated") is True
            or paging.get("hasMore") is True
            or paging.get("sourceExhausted") is False
        ):
            incomplete = True

    for c in containers:
        for key in ("conversationMessagesList", "conversations"):
            val = c.get(key)
            if isinstance(val, list):
                conv_entries = [x for x in val if isinstance(x, dict)]
                return conv_entries, flat_msgs, incomplete

    for c in containers:
        for key in ("messages", "items", "list"):
            val = c.get(key)
            if isinstance(val, list):
                flat_msgs = [x for x in val if isinstance(x, dict)]
                return conv_entries, flat_msgs, incomplete

    return conv_entries, flat_msgs, incomplete


def _handle_trace_dingtalk_mentions(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    now = datetime.now(SHANGHAI_TZ)
    default_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    start_date = _clean_str(p.get("startDate"), 32) or default_date
    end_date = _clean_str(p.get("endDate"), 32) or start_date
    if not _DATE_ONLY_RE.fullmatch(start_date) or not _DATE_ONLY_RE.fullmatch(end_date):
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date",
            "message": "startDate 与 endDate 必须为 YYYY-MM-DD 格式",
        }
    try:
        start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date",
            "message": "startDate 或 endDate 不是合法日历日期",
        }
    span_days = (end_d - start_d).days + 1
    if span_days < 1 or span_days > 7:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_date_range",
            "message": "trace.dingtalk_mentions 日期跨度必须在 1~7 天内且 endDate >= startDate",
        }

    budget_seconds = _clamp_int(p.get("budgetSeconds"), 35, 10, 60)
    next_day = (end_d + timedelta(days=1)).strftime("%Y-%m-%d")
    start_iso = f"{start_date}T00:00:00+08:00"
    end_iso = f"{next_day}T00:00:00+08:00"
    start_ts = datetime(start_d.year, start_d.month, start_d.day, tzinfo=SHANGHAI_TZ).timestamp()
    end_ts = datetime(end_d.year, end_d.month, end_d.day, tzinfo=SHANGHAI_TZ).timestamp() + 86400.0

    started_at = time.monotonic()
    deadline = started_at + float(budget_seconds)
    warnings: list[str] = []

    cli_args = [
        "chat", "message", "list-mentions",
        "--start", start_iso,
        "--end", end_iso,
        "--limit", "50",
        "--cursor", "0",
        "--page-all",
        "--page-limit", "20",
        "--page-delay", "150",
        "--format", "json",
    ]
    call_timeout = max(5, min(budget_seconds, 55))
    try:
        rc, parsed, err = _run_dws(cli_args, timeout=call_timeout)
    except subprocess.TimeoutExpired:
        warnings.append(f"list_mentions: timeout({call_timeout}s)")
        return 200, {
            "ok": True,
            "command": "trace.dingtalk_mentions",
            "result": {
                "startDate": start_date,
                "endDate": end_date,
                "complete": False,
                "error": f"list-mentions 超时（{call_timeout}s）",
                "scannedCount": 0,
                "skippedSingleChat": 0,
                "skippedOutOfWindow": 0,
                "mentions": [],
                "warnings": warnings,
            },
        }
    except Exception as exc:
        warnings.append(f"list_mentions: {type(exc).__name__}")
        return 200, {
            "ok": True,
            "command": "trace.dingtalk_mentions",
            "result": {
                "startDate": start_date,
                "endDate": end_date,
                "complete": False,
                "error": f"list-mentions 调用异常：{type(exc).__name__}",
                "scannedCount": 0,
                "skippedSingleChat": 0,
                "skippedOutOfWindow": 0,
                "mentions": [],
                "warnings": warnings,
            },
        }

    if rc != 0:
        warnings.append(f"list_mentions: dws_rc_{rc}")
        return 200, {
            "ok": True,
            "command": "trace.dingtalk_mentions",
            "result": {
                "startDate": start_date,
                "endDate": end_date,
                "complete": False,
                "error": f"list-mentions 返回非零退出码 {rc}：{err[:160]}",
                "scannedCount": 0,
                "skippedSingleChat": 0,
                "skippedOutOfWindow": 0,
                "mentions": [],
                "warnings": warnings,
            },
        }

    conv_entries, flat_msgs, pagination_incomplete = _extract_mentions_containers(parsed)
    complete = not pagination_incomplete
    error_msg = ""
    if pagination_incomplete:
        warnings.append("mentions_pagination_incomplete")
        error_msg = "list-mentions 返回不完整（success=false、分页截断或 hasMore=true / sourceExhausted=false）"

    scanned_count = 0
    skipped_single_chat = 0
    skipped_out_of_window = 0
    missing_open_msg_id_count = 0
    seen_open_msg_ids: set[str] = set()
    kept: list[dict[str, Any]] = []

    def _is_single_chat_flag(obj: dict[str, Any]) -> bool | None:
        if "singleChat" in obj:
            val = obj.get("singleChat")
            if isinstance(val, bool):
                return val
            s = str(val or "").strip().lower()
            if s in ("true", "1"):
                return True
            if s in ("false", "0"):
                return False
            return True
        if "isSingleChat" in obj:
            val = obj.get("isSingleChat")
            return bool(val)
        ctype = str(obj.get("chatType") or obj.get("conversationType") or obj.get("type") or "").strip().lower()
        if ctype in ("single", "direct", "dm", "p2p"):
            return True
        if ctype in ("group", "chat"):
            return False
        return None

    def _process_group_msg(m: dict[str, Any], default_group_name: str, default_cid: str) -> None:
        nonlocal scanned_count, skipped_single_chat, skipped_out_of_window, missing_open_msg_id_count, complete, error_msg
        scanned_count += 1
        msg_single = _is_single_chat_flag(m)
        if msg_single is True:
            skipped_single_chat += 1
            return
        raw_t = m.get("createTime") or m.get("createAt") or m.get("sendTime") or m.get("timestamp") or m.get("time")
        ts = _parse_any_timestamp_seconds(raw_t)
        if ts is None or not (start_ts <= ts < end_ts):
            skipped_out_of_window += 1
            return
        open_msg_id = _clean_str(m.get("openMessageId"), 200)
        if not open_msg_id:
            missing_open_msg_id_count += 1
            complete = False
            if "missing_open_message_id" not in warnings:
                warnings.append("missing_open_message_id")
            error_msg = f"存在 {missing_open_msg_id_count} 条群聊 @我 消息缺失 openMessageId，已失败关闭拒绝归档"
            return
        if open_msg_id in seen_open_msg_ids:
            return
        seen_open_msg_ids.add(open_msg_id)
        gname = _msg_group_name(m) or default_group_name
        cid = _clean_str(m.get("openConversationId") or m.get("conversationId") or m.get("cid") or default_cid, 200)
        sname = _msg_sender_name(m)
        kept.append({
            "openMessageId": open_msg_id,
            "groupName": _scrub_trace_text(gname, 200),
            "senderName": _scrub_trace_text(sname, 120),
            "sentAt": _ts_to_shanghai_iso(raw_t),
            "text": _scrub_trace_text(_msg_text_body(m, 500), 500),
            "_cid": cid,
        })

    if conv_entries:
        for conv in conv_entries:
            conv_msgs = conv.get("messages")
            msg_list = [x for x in conv_msgs if isinstance(x, dict)] if isinstance(conv_msgs, list) else []
            conv_single = _is_single_chat_flag(conv)
            if conv_single is not False:
                # Strictly retain only group chats (singleChat is False); drop single chats.
                n_skip = len(msg_list) if msg_list else 1
                scanned_count += n_skip
                skipped_single_chat += n_skip
                continue
            conv_title = _clean_str(
                conv.get("conversationTitle") or conv.get("groupName") or conv.get("title") or conv.get("name"),
                200,
            )
            conv_cid = _clean_str(conv.get("openConversationId") or conv.get("conversationId") or conv.get("cid"), 200)
            for m in msg_list:
                _process_group_msg(m, conv_title, conv_cid)
    else:
        for m in flat_msgs:
            msg_single = _is_single_chat_flag(m)
            if msg_single is not False:
                scanned_count += 1
                skipped_single_chat += 1
                continue
            _process_group_msg(m, "", "")

    # Enrich missing groupName from recent-conversations if any kept item has _cid but blank groupName.
    need_enrich = any((not item["groupName"]) and item.get("_cid") for item in kept)
    if need_enrich and missing_open_msg_id_count == 0 and (deadline - time.monotonic()) >= 3.0:
        try:
            rem_t = max(2, min(10, int(deadline - time.monotonic())))
            c_rc, c_data, _ = _run_dws(
                [
                    "chat", "+recent-conversations",
                    "--start", start_iso,
                    "--end", end_iso,
                    "--limit", "50",
                    "--page-limit", "2",
                    "--format", "json",
                ],
                timeout=rem_t,
            )
            if c_rc == 0:
                cid_map: dict[str, str] = {}
                for c in _extract_list_from_dws(c_data, ("conversations", "chats", "items", "list")):
                    cid = _clean_str(c.get("conversationId") or c.get("openConversationId") or c.get("cid"), 200)
                    title = _clean_str(c.get("title") or c.get("name") or c.get("groupName"), 200)
                    if cid and title:
                        cid_map[cid] = _scrub_trace_text(title, 200)
                for item in kept:
                    if not item["groupName"] and item.get("_cid") in cid_map:
                        item["groupName"] = cid_map[item["_cid"]]
        except Exception:
            warnings.append("conversations_enrich_failed")

    for item in kept:
        item.pop("_cid", None)

    result_payload: dict[str, Any] = {
        "startDate": start_date,
        "endDate": end_date,
        "complete": complete,
        "scannedCount": scanned_count,
        "skippedSingleChat": skipped_single_chat,
        "skippedOutOfWindow": skipped_out_of_window,
        "mentions": [] if missing_open_msg_id_count > 0 else kept,
        "warnings": warnings,
    }
    if error_msg:
        result_payload["error"] = error_msg

    return 200, {
        "ok": True,
        "command": "trace.dingtalk_mentions",
        "result": result_payload,
    }


def execute_command(command: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Run one allowlisted command and return (HTTP status, response body)."""
    if command == "trace.dingtalk_daily":
        return _handle_trace_dingtalk_daily(params)
    if command == "trace.dingtalk_mentions":
        return _handle_trace_dingtalk_mentions(params)
    if command == "doc.read":
        return _handle_smart_doc_read(params)
    if command == "drive.archive_file":
        return _handle_drive_archive_file(params)
    try:
        cli_args, stdin_text = build_command_invocation(command, params)
    except ValueError as err:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_params", "message": str(err)}
    try:
        rc, parsed, err_text = _run_dws(cli_args, stdin_text=stdin_text, timeout=30)
    except Exception as err:
        return 502, {"error": f"exec_failed: {err}"}
    if rc != 0:
        # Distinguish deterministic validation/permission errors (422) from transient faults (502)
        err_obj = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
        cat = str(err_obj.get("category") or err_obj.get("type") or "").lower()
        http_status = 422 if cat in ("validation", "permission", "not_found", "auth") else 502
        msg = str(err_obj.get("message") or err_text[:400])
        return http_status, {"ok": False, "error": "dws_nonzero_exit", "message": msg, "returncode": rc}
    if command in ("doc.search", "drive.search"):
        parsed = _enrich_search_results(parsed, max_inspect=8)
    body: dict[str, Any] = {"ok": True, "command": command, "result": parsed}
    step = follow_up(command, params, parsed)
    if step:
        args, lost = step
        done = False
        if args:
            try:
                # The caller waits 45 seconds for both steps.
                done = _run_dws(args, timeout=12)[0] == 0
            except Exception:
                done = False
        if not done:
            body["missed"] = lost
    return 200, body


ALLOWLISTED_COMMANDS = frozenset({
    "doc.recent", "doc.search", "drive.search", "drive.list", "doc.read", "wiki.list",
    "chat.recent", "chat.messages", "chat.search", "chat.at_me", "chat.unread",
    "calendar.list", "calendar.free_slots", "calendar.conflicts", "calendar.get", "todo.get",
    "todo.list",
    "minutes.latest", "minutes.search", "minutes.read",
    "oa.list", "oa.detail", "report.list", "report.latest",
    "mail.list", "mail.search", "mail.read",
    "contact.search_person", "contact.dept_members", "contact.by_mobile",
    "trace.dingtalk_daily", "trace.dingtalk_mentions",
    "calendar.create", "calendar.reschedule", "calendar.cancel",
    "todo.create", "todo.complete",
    "doc.draft", "sheet.create", "aitable.upsert", "drive.archive_file",
    "reminder.send", "oa.approve", "oa.reject", "mail.send",
})

WRITE_COMMANDS = frozenset({
    "calendar.create", "calendar.reschedule", "calendar.cancel",
    "todo.create", "todo.complete",
    "doc.draft", "sheet.create", "aitable.upsert", "drive.archive_file",
    "reminder.send", "oa.approve", "oa.reject", "mail.send",
})


def _sanitize_file_name(raw_name: Any, fallback: str = "downloaded.bin") -> str:
    base = str(raw_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", base).strip(". ")
    if not cleaned or ".." in cleaned:
        return fallback
    return cleaned[:180]


def _extract_drive_items(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    candidates = None
    for container in (
        payload,
        payload.get("data") if isinstance(payload.get("data"), dict) else None,
        (payload.get("data") or {}).get("data")
        if isinstance(payload.get("data"), dict) and isinstance((payload.get("data") or {}).get("data"), dict)
        else None,
    ):
        if not isinstance(container, dict):
            continue
        for key in ("items", "files", "documents"):
            if isinstance(container.get(key), list):
                candidates = container[key]
                break
        if candidates is not None:
            break
    if not candidates:
        return []
    out: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if entry.get("modifyTime") and not entry.get("modifyTimeIso"):
            entry["modifyTimeIso"] = _ms_to_iso(entry["modifyTime"])
        if entry.get("createTime") and not entry.get("createTimeIso"):
            entry["createTimeIso"] = _ms_to_iso(entry["createTime"])
        out.append(entry)
    return out


def _handle_drive_list_endpoint(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    limit = _clamp_int(p.get("limit"), 20, 1, 50)
    folder_raw = p.get("folderId") if p.get("folderId") is not None else (
        p.get("folder") if p.get("folder") is not None else p.get("nodeId")
    )
    folder = ""
    if folder_raw is not None and str(folder_raw).strip():
        try:
            folder = _validate_node_id(folder_raw)
        except ValueError:
            return 422, {"ok": False, "nonRetryable": True, "error": "invalid_folder_id", "message": "folderId 包含非法字符或路径穿越片段"}
    query = _clean_str(p.get("query"), 200)
    cursor = _clean_str(p.get("cursor"), 400)
    if "\x00" in query or "\x00" in cursor:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_params", "message": "查询参数包含非法字符"}

    if query and not folder:
        args = ["drive", "+search", "--query", query, "--limit", str(limit)]
        if cursor:
            args += ["--cursor", cursor]
        args += ["--format", "json"]
    else:
        args = ["drive", "+list", "--limit", str(limit)]
        if folder:
            args += ["--folder", folder]
        if cursor:
            args += ["--cursor", cursor]
        args += ["--format", "json"]
    try:
        rc, parsed, err_text = _run_dws(args, timeout=25)
    except Exception as err:
        return 502, {"ok": False, "error": f"exec_failed: {err}"}
    if rc != 0:
        err_obj = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
        cat = str(err_obj.get("category") or err_obj.get("type") or "").lower()
        http_status = 422 if cat in ("validation", "permission", "not_found", "auth") else 502
        msg = str(err_obj.get("message") or err_text[:400])
        return http_status, {"ok": False, "error": "dws_nonzero_exit", "message": msg, "returncode": rc}
    items = _extract_drive_items(parsed)
    return 200, {"ok": True, "command": "drive.list", "items": items, "result": parsed}


def _handle_drive_download_endpoint(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        node_id = _validate_node_id(p.get("nodeId") or p.get("node"))
    except ValueError:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_node_id", "message": "nodeId 缺失或包含非法路径字符"}

    max_bytes = _clamp_int(p.get("maxBytes"), MAX_DRIVE_DOWNLOAD_BYTES, 1, MAX_DRIVE_DOWNLOAD_BYTES)
    resolved_id, meta = _resolve_dlink(node_id)
    try:
        resolved_id = _validate_node_id(resolved_id)
    except ValueError:
        return 422, {"ok": False, "nonRetryable": True, "error": "invalid_node_id", "message": "解析后的 nodeId 非法"}

    meta_size = int(meta.get("fileSize") or 0) if isinstance(meta, dict) and str(meta.get("fileSize") or "").isdigit() else 0
    if meta_size > max_bytes:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "file_too_large",
            "message": f"钉盘文件大小 ({meta_size} bytes) 超过上限 ({max_bytes} bytes)",
        }

    ext = re.sub(r"[^a-z0-9]", "", str((meta or {}).get("extension") or "").lower())[:12]
    hint_name = _sanitize_file_name((meta or {}).get("name") or p.get("fileName") or (f"{resolved_id}.{ext}" if ext else f"{resolved_id}.bin"))
    if not ext and "." in hint_name:
        ext = re.sub(r"[^a-z0-9]", "", hint_name.rsplit(".", 1)[-1].lower())[:12]
    if ext and not hint_name.lower().endswith(f".{ext}"):
        hint_name = f"{hint_name}.{ext}"
    safe_local_name = f"downloaded.{ext}" if ext else "downloaded.bin"

    with tempfile.TemporaryDirectory(prefix="teruisi-dws-dl-") as tmpdir:
        tmp_root = os.path.realpath(tmpdir)
        local_path = os.path.realpath(os.path.join(tmp_root, safe_local_name))
        if not local_path.startswith(tmp_root + os.sep):
            return 422, {"ok": False, "nonRetryable": True, "error": "unsafe_path", "message": "下载路径越界"}
        try:
            rc, parsed, err = _run_dws(
                ["drive", "+download", "--node", resolved_id, "--output", safe_local_name, "--format", "json"],
                cwd=tmpdir,
                timeout=30,
            )
        except Exception as exc:
            return 502, {"ok": False, "error": f"exec_failed: {exc}"}
        if rc != 0 or not os.path.isfile(local_path) or os.path.islink(local_path):
            err_obj = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
            msg = str(err_obj.get("message") or err[:300] or "下载钉盘文件失败")
            return 422, {
                "ok": False,
                "nonRetryable": True,
                "error": "drive_download_failed",
                "message": msg,
            }
        raw = Path(local_path).read_bytes()

    if len(raw) == 0:
        return 422, {"ok": False, "nonRetryable": True, "error": "empty_file", "message": "下载的钉盘文件为空"}
    if len(raw) > max_bytes:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "file_too_large",
            "message": f"下载文件实际大小 ({len(raw)} bytes) 超过上限 ({max_bytes} bytes)",
        }

    digest = hashlib.sha256(raw).hexdigest()
    return 200, {
        "ok": True,
        "command": "drive.download",
        "result": {
            "nodeId": resolved_id,
            "name": hint_name,
            "extension": ext,
            "fileSize": len(raw),
            "sha256": digest,
            "modifyTimeIso": _ms_to_iso((meta or {}).get("modifyTime")),
            "contentBase64": base64.b64encode(raw).decode("ascii"),
        },
    }


def _handle_drive_upload_endpoint(p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    raw_file_name = _clean_str(p.get("fileName"), 200)
    safe_name = _sanitize_file_name(raw_file_name, "")
    content_b64 = _clean_str(p.get("contentBase64"), 30 * 1024 * 1024)
    if not safe_name or not content_b64:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_params",
            "message": "/drive/upload 必须提供有效的 fileName 和 contentBase64",
        }
    folder_raw = p.get("folderId") if p.get("folderId") is not None else p.get("folder")
    folder = ""
    if folder_raw is not None and str(folder_raw).strip():
        try:
            folder = _validate_node_id(folder_raw)
        except ValueError:
            return 422, {
                "ok": False,
                "nonRetryable": True,
                "error": "invalid_folder_id",
                "message": "folderId 包含非法字符、路径穿越片段或以连字符开头",
            }
    try:
        raw = base64.b64decode(content_b64, validate=True)
    except ValueError:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "invalid_base64",
            "message": "contentBase64 解码失败",
        }
    if not 0 < len(raw) <= MAX_DRIVE_UPLOAD_BYTES:
        return 422, {
            "ok": False,
            "nonRetryable": True,
            "error": "file_too_large",
            "message": f"上传文件必须非空且不超过 {MAX_DRIVE_UPLOAD_BYTES} bytes",
        }

    ext = re.sub(r"[^a-z0-9]", "", safe_name.rsplit(".", 1)[-1].lower())[:12] if "." in safe_name else "bin"
    safe_local_name = f"upload_payload.{ext or 'bin'}"
    with tempfile.TemporaryDirectory(prefix="teruisi-dws-up-") as tmpdir:
        tmp_root = os.path.realpath(tmpdir)
        local_path = os.path.realpath(os.path.join(tmp_root, safe_local_name))
        if not local_path.startswith(tmp_root + os.sep) or os.path.islink(local_path):
            return 422, {"ok": False, "nonRetryable": True, "error": "unsafe_path", "message": "上传临时路径越界"}
        Path(local_path).write_bytes(raw)
        up_args = ["drive", "upload", "--file", local_path, "--file-name", safe_name]
        if folder:
            up_args.extend(["--folder", folder])
        up_args.extend(["--format", "json"])
        try:
            rc, parsed, err = _run_dws(up_args, cwd=tmpdir, timeout=60)
        except Exception as exc:
            return 502, {"ok": False, "error": f"exec_failed: {exc}"}

    if rc != 0:
        err_obj = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
        cat = str(err_obj.get("category") or err_obj.get("type") or "").lower()
        http_status = 422 if cat in ("validation", "permission", "not_found", "auth") else 502
        msg = str(err_obj.get("message") or err[:400] or "上传钉盘文件失败")
        return http_status, {"ok": False, "error": "drive_upload_failed", "message": msg, "returncode": rc}

    receipt = parsed if isinstance(parsed, dict) else {"raw": parsed}
    return 200, {
        "ok": True,
        "command": "drive.upload",
        "fileName": safe_name,
        "folderId": folder or None,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "fileSize": len(raw),
        "result": receipt,
    }


def _verify(ts: str, body: bytes, sig: str) -> bool:
    if not SECRET or len(SECRET) < 16:
        return False
    try:
        t = int(ts)
    except ValueError:
        return False
    if abs(int(time.time()) - t) > 120:
        return False
    expected = hmac.new(SECRET.encode("utf-8"), ts.encode("utf-8") + b"\n" + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (sig or "").strip().lower())


class BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_authenticated_json(self) -> dict[str, Any] | None:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            self._send(400, {"error": "invalid_content_length"})
            return None
        if length <= 0 or length > 30 * 1024 * 1024:
            self._send(413, {"error": "invalid_payload_size"})
            return None
        body = self.rfile.read(length)
        ts = self.headers.get("X-Teruisi-Timestamp", "")
        sig = self.headers.get("X-Teruisi-Signature", "")
        if not _verify(ts, body, sig):
            self._send(403, {"error": "invalid_hmac_signature"})
            return None
        try:
            req = json.loads(body.decode("utf-8"))
        except ValueError:
            self._send(400, {"error": "invalid_json"})
            return None
        if not isinstance(req, dict):
            self._send(400, {"error": "invalid_json"})
            return None
        return req

    def do_GET(self) -> None:
        if self.path == "/health":
            dws_bin = resolve_dws_bin()
            dws_found = os.path.isfile(dws_bin) or bool(shutil.which(dws_bin))
            self._send(
                200,
                {
                    "ok": True,
                    "host": HOST,
                    "port": PORT,
                    "dwsFound": dws_found,
                    "pid": os.getpid(),
                    "codeDigest": CODE_DIGEST,
                    "profileConfigured": bool(_resolve_dws_profile()),
                    "driveEndpoints": ["/drive/list", "/drive/download", "/drive/upload"],
                },
            )
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path not in ("/v1/dws", "/drive/list", "/drive/download", "/drive/upload"):
            self._send(404, {"error": "not_found"})
            return
        req = self._read_authenticated_json()
        if req is None:
            return
        if self.path == "/drive/list":
            params = req.get("params") if isinstance(req.get("params"), dict) else req
            status, payload = _handle_drive_list_endpoint(params)
            self._send(status, payload)
            return
        if self.path == "/drive/download":
            params = req.get("params") if isinstance(req.get("params"), dict) else req
            status, payload = _handle_drive_download_endpoint(params)
            self._send(status, payload)
            return
        if self.path == "/drive/upload":
            params = req.get("params") if isinstance(req.get("params"), dict) else req
            status, payload = _handle_drive_upload_endpoint(params)
            self._send(status, payload)
            return
        command = str(req.get("command") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if command not in ALLOWLISTED_COMMANDS:
            self._send(403, {"error": f"command_not_allowlisted: {command}"})
            return
        if command in WRITE_COMMANDS and len(str(req.get("confirmationDigest") or "")) < 16:
            self._send(409, {"error": "confirmation_digest_required"})
            return

        if command == "doc.read":
            status, payload = _handle_smart_doc_read(params)
            self._send(status, payload)
            return
        if command == "drive.archive_file":
            status, payload = _handle_drive_archive_file(params)
            self._send(status, payload)
            return
        if command == "trace.dingtalk_daily":
            status, payload = _handle_trace_dingtalk_daily(params)
            self._send(status, payload)
            return
        if command == "trace.dingtalk_mentions":
            status, payload = _handle_trace_dingtalk_mentions(params)
            self._send(status, payload)
            return

        self._send(*execute_command(command, params))


if __name__ == "__main__":
    if len(SECRET) < 16:
        raise SystemExit("TERUISI_DWS_BRIDGE_SECRET must be set (>= 16 chars).")
    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    print(f"TERUISI DWS loopback bridge listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
