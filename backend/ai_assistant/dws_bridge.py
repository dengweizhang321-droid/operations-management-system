"""Phase 4-B: Host-side 127.0.0.1 loopback HMAC-SHA256 DingTalk DWS bridge client.

Security boundaries:
- Refuses any non-loopback target URL (only 127.0.0.1 / localhost allowed).
- Signs every request with HMAC-SHA256 over `timestamp + "\\n" + canonical_body`.
- Strict tiered allowlist:
  - READONLY_COMMANDS: direct read-only calls (`calendar.list`, `todo.list`, `doc.read`, `minutes.read`).
  - WRITE_CONFIRM_COMMANDS: strictly gated behind a verified user confirmation digest (`todo.create`, `doc.draft`, `reminder.send`).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from .policy import AiError, canonical

READONLY_COMMANDS = frozenset({
    "calendar.list",
    "todo.list",
    "doc.recent",
    "doc.search",
    "doc.read",
    "minutes.read",
})

WRITE_CONFIRM_COMMANDS = frozenset({
    "calendar.create",
    "todo.create",
    "doc.draft",
    "reminder.send",
})

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_loopback_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise AiError("宿主机 DWS 桥未启用（未配置 TERUISI_DWS_BRIDGE_URL）", "dws_bridge_disabled", 503)
    parsed = urlparse(raw)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ALLOWED_LOOPBACK_HOSTS:
        raise AiError("DWS 桥仅允许绑定本机回环地址 http://127.0.0.1 或 http://localhost", "unsafe_bridge_url", 400)
    return raw.rstrip("/")


def sign_request(secret: str, timestamp: str, body_bytes: bytes) -> str:
    if not secret or len(secret) < 16:
        raise AiError("DWS 桥签名密钥未配置或长度不足（至少 16 字节）", "dws_bridge_unconfigured", 503)
    msg = timestamp.encode("utf-8") + b"\n" + body_bytes
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_signature(secret: str, timestamp: str, body_bytes: bytes, signature: str, *, max_skew_seconds: int = 120) -> bool:
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > max_skew_seconds:
        return False
    expected = sign_request(secret, timestamp, body_bytes)
    return hmac.compare_digest(expected, signature.strip().lower())


def bridge_status() -> dict[str, Any]:
    url = os.environ.get("TERUISI_DWS_BRIDGE_URL", "").strip()
    secret = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()
    configured = bool(url and len(secret) >= 16)
    valid_loopback = False
    if url:
        try:
            validate_loopback_url(url)
            valid_loopback = True
        except AiError:
            valid_loopback = False
    return {
        "configured": configured and valid_loopback,
        "loopbackValid": valid_loopback,
        "readonlyCommands": sorted(READONLY_COMMANDS),
        "writeConfirmCommands": sorted(WRITE_CONFIRM_COMMANDS),
    }


def _dispatch(command: str, params: dict[str, Any], *, actor_email: str, confirmation_digest: str = "") -> dict[str, Any]:
    base_url = validate_loopback_url(os.environ.get("TERUISI_DWS_BRIDGE_URL", ""))
    secret = os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "").strip()
    payload = {
        "command": command,
        "params": params or {},
        "actorEmail": actor_email,
        "confirmationDigest": confirmation_digest,
    }
    body_bytes = canonical(payload).encode("utf-8")
    ts = str(int(time.time()))
    sig = sign_request(secret, ts, body_bytes)
    req = urllib.request.Request(
        f"{base_url}/v1/dws",
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Teruisi-Timestamp": ts,
            "X-Teruisi-Signature": sig,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read(2 * 1024 * 1024)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read(4096).decode("utf-8", errors="replace")
        raise AiError(f"宿主机 DWS 桥返回错误 ({err.code}): {detail[:200]}", "dws_bridge_error", 502) from err
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        raise AiError(f"无法连接宿主机 DWS 桥：{err}", "dws_bridge_unreachable", 503) from err


def call_readonly(command: str, params: dict[str, Any], principal) -> dict[str, Any]:
    if command not in READONLY_COMMANDS:
        raise AiError(f"命令 {command} 不在只读白名单中", "forbidden_command", 403)
    return _dispatch(command, params, actor_email=principal.email.lower())


def execute_confirmed_write(command: str, params: dict[str, Any], confirmation_digest: str, principal) -> dict[str, Any]:
    if command not in WRITE_CONFIRM_COMMANDS:
        raise AiError(f"命令 {command} 不在受控写操作白名单中", "forbidden_command", 403)
    if not confirmation_digest or len(confirmation_digest) < 16:
        raise AiError("写操作必须绑定人工确认摘要（confirmationDigest）", "confirmation_required", 409)
    return _dispatch(
        command,
        params,
        actor_email=principal.email.lower(),
        confirmation_digest=confirmation_digest,
    )
