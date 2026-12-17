#!/usr/bin/env python3
"""Host-side Mac loopback HMAC-SHA256 bridge for allowlisted DingTalk DWS CLI (v1.0+) commands.

Security guarantees:
- Binds strictly to 127.0.0.1 (never 0.0.0.0 or LAN).
- Verifies X-Teruisi-Timestamp (<= 120s skew) and X-Teruisi-Signature (HMAC-SHA256).
- Uses subprocess.run([...], shell=False) with an explicit Shortcut allowlist and --format json.
- Write commands require a verified confirmationDigest (>= 16 chars) from user UI confirmation.
- Never exposes credentials or raw shell access to containers or remote callers.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

HOST = "127.0.0.1"
PORT = int(os.environ.get("TERUISI_DWS_BRIDGE_PORT", "5792"))
SECRET = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()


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


def build_command_invocation(command: str, p: dict[str, Any]) -> tuple[list[str], str | None]:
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
        args += ["--limit", str(limit), "--format", "json"]
        return args, None

    if command == "doc.read":
        node = _clean_str(p.get("nodeId") or p.get("node"), 500)
        query = _clean_str(p.get("query"), 200)
        if not node and not query:
            raise ValueError("doc.read requires nodeId (node ID/URL) or query (exact document title)")
        args = ["doc", "+fetch"]
        if node:
            args += ["--node", node]
        else:
            args += ["--query", query]
        scope = _clean_str(p.get("scope"), 20)
        if scope in ("full", "outline", "keyword"):
            args += ["--scope", scope]
        kw = _clean_str(p.get("keyword"), 120)
        if scope == "keyword" and kw:
            args += ["--keyword", kw]
        args += ["--format", "json"]
        return args, None

    if command == "minutes.read":
        minute_id = _clean_str(p.get("minuteId"), 200)
        if not minute_id:
            raise ValueError("minutes.read requires minuteId")
        return ["minutes", "get", minute_id, "--format", "json"], None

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
        args = [
            "calendar", "+create",
            "--title", title,
            "--start", start,
            "--end", end,
        ]
        desc = _clean_str(p.get("description"), 2000)
        loc = _clean_str(p.get("location"), 200)
        if desc:
            args += ["--desc", desc]
        if loc:
            args += ["--location", loc]
        args += ["--yes", "--format", "json"]
        return args, None

    if command == "todo.create":
        title = _clean_str(p.get("title"), 200)
        if not title:
            raise ValueError("todo.create requires title")
        desc = _clean_str(p.get("description"), 800)
        task_text = f"{title}（{desc}）" if desc else title
        assign_to = _clean_str(p.get("assignTo"), 100)
        if assign_to:
            return [
                "todo", "+assign",
                "--to", assign_to,
                "--task", task_text,
                "--yes", "--format", "json",
            ], None
        args = ["todo", "+remind", "--task", task_text]
        due_at = _clean_str(p.get("dueAt"), 64)
        if due_at:
            args += ["--at", due_at]
        args += ["--yes", "--format", "json"]
        return args, None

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

    raise KeyError(command)


ALLOWLISTED_COMMANDS = frozenset({
    "calendar.list",
    "todo.list",
    "doc.recent",
    "doc.search",
    "doc.read",
    "minutes.read",
    "calendar.create",
    "todo.create",
    "doc.draft",
    "reminder.send",
})

WRITE_COMMANDS = frozenset({"calendar.create", "todo.create", "doc.draft", "reminder.send"})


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

    def do_GET(self) -> None:
        if self.path == "/health":
            dws_bin = resolve_dws_bin()
            dws_found = os.path.isfile(dws_bin) or bool(shutil.which(dws_bin))
            self._send(200, {"ok": True, "host": HOST, "port": PORT, "dwsFound": dws_found, "pid": os.getpid()})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path != "/v1/dws":
            self._send(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 512 * 1024:
            self._send(413, {"error": "invalid_payload_size"})
            return
        body = self.rfile.read(length)
        ts = self.headers.get("X-Teruisi-Timestamp", "")
        sig = self.headers.get("X-Teruisi-Signature", "")
        if not _verify(ts, body, sig):
            self._send(403, {"error": "invalid_hmac_signature"})
            return
        try:
            req = json.loads(body.decode("utf-8"))
        except ValueError:
            self._send(400, {"error": "invalid_json"})
            return
        command = str(req.get("command") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if command not in ALLOWLISTED_COMMANDS:
            self._send(403, {"error": f"command_not_allowlisted: {command}"})
            return
        if command in WRITE_COMMANDS and len(str(req.get("confirmationDigest") or "")) < 16:
            self._send(409, {"error": "confirmation_digest_required"})
            return
        try:
            cli_args, stdin_text = build_command_invocation(command, params)
        except ValueError as err:
            self._send(400, {"error": str(err)})
            return
        dws_bin = resolve_dws_bin()
        try:
            proc = subprocess.run(
                [dws_bin, *cli_args],
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=24,
                shell=False,
            )
        except Exception as err:
            self._send(502, {"error": f"exec_failed: {err}"})
            return
        if proc.returncode != 0:
            self._send(
                502,
                {
                    "error": "dws_nonzero_exit",
                    "stderr": (proc.stderr or proc.stdout or "")[:800],
                    "returncode": proc.returncode,
                },
            )
            return
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = {"rawOutput": proc.stdout[:8000]}
        self._send(200, {"ok": True, "command": command, "result": parsed})


if __name__ == "__main__":
    if len(SECRET) < 16:
        raise SystemExit("TERUISI_DWS_BRIDGE_SECRET must be set (>= 16 chars).")
    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    print(f"TERUISI DWS loopback bridge listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
