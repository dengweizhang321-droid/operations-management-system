#!/usr/bin/env python3
"""Host-side Mac loopback HMAC-SHA256 bridge for allowlisted DingTalk DWS CLI commands.

Security guarantees:
- Binds strictly to 127.0.0.1 (never 0.0.0.0 or LAN).
- Verifies X-Teruisi-Timestamp (<= 120s skew) and X-Teruisi-Signature (HMAC-SHA256).
- Uses subprocess.run([...], shell=False) with an explicit command allowlist.
- Never exposes credentials or raw shell access to containers or remote callers.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(os.environ.get("TERUISI_DWS_BRIDGE_PORT", "5792"))
SECRET = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()
DWS_BIN = os.environ.get("TERUISI_DWS_BIN") or shutil.which("dws") or "dws"

COMMAND_ARGS_BUILDERS = {
    "calendar.list": lambda p: ["calendar", "event", "list", "--output", "json"],
    "todo.list": lambda p: ["todo", "task", "list", "--output", "json"],
    "doc.read": lambda p: ["doc", "read", str(p.get("nodeId", "")), "--output", "json"],
    "minutes.read": lambda p: ["minutes", "get", str(p.get("minuteId", "")), "--output", "json"],
    "todo.create": lambda p: [
        "todo", "task", "create",
        "--title", str(p.get("title", "")),
        "--description", str(p.get("description", "")),
        "--output", "json",
    ],
    "doc.draft": lambda p: [
        "doc", "create",
        "--title", str(p.get("title", "")),
        "--output", "json",
    ],
    "reminder.send": lambda p: [
        "todo", "task", "create",
        "--title", f"[提醒] {str(p.get('title', ''))}",
        "--description", str(p.get("message", "")),
        "--output", "json",
    ],
}

WRITE_COMMANDS = {"todo.create", "doc.draft", "reminder.send"}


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
    def _send(self, status: int, payload: dict):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True, "host": HOST, "port": PORT, "dwsFound": bool(shutil.which(DWS_BIN))})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):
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
        if command not in COMMAND_ARGS_BUILDERS:
            self._send(403, {"error": f"command_not_allowlisted: {command}"})
            return
        if command in WRITE_COMMANDS and len(str(req.get("confirmationDigest") or "")) < 16:
            self._send(409, {"error": "confirmation_digest_required"})
            return
        args = [DWS_BIN] + COMMAND_ARGS_BUILDERS[command](params)
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=20, shell=False)
        except Exception as err:
            self._send(502, {"error": f"exec_failed: {err}"})
            return
        if proc.returncode != 0:
            self._send(502, {"error": "dws_nonzero_exit", "stderr": proc.stderr[:600], "returncode": proc.returncode})
            return
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = {"rawOutput": proc.stdout[:4000]}
        self._send(200, {"ok": True, "command": command, "result": parsed})


if __name__ == "__main__":
    if len(SECRET) < 16:
        raise SystemExit("TERUISI_DWS_BRIDGE_SECRET must be set (>= 16 chars).")
    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    print(f"TERUISI DWS loopback bridge listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()
