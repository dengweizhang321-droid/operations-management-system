"""Phase 4-B & Full DingTalk Integration: Host-side 127.0.0.1 loopback HMAC-SHA256 DWS bridge client.

Security boundaries:
- Refuses any non-loopback target URL (only 127.0.0.1 / localhost allowed).
- Signs every request with HMAC-SHA256 over `timestamp + "\\n" + canonical_body`.
- Strictly restricted to L1 unscoped admin principal (never callable by L2/L3 colleagues).
- Never exposes personal chat send (`dws chat +dm` / `+send-to-group`); all outbound chat replies
  strictly use the enterprise 「志高助手」 robot identity.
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

from .action_outcomes import mark_unknown
from .policy import AiError, canonical

READONLY_COMMANDS = frozenset({
    # Docs / Drive / Sheets / AITable / Wiki
    "doc.recent",
    "doc.search",
    "drive.search",
    "drive.list",
    "doc.read",
    "wiki.list",
    # Chat / Group history (read-only)
    "chat.recent",
    "chat.messages",
    "chat.search",
    "chat.at_me",
    "chat.unread",
    # Calendar / Todo / Minutes
    "calendar.list",
    "calendar.free_slots",
    "calendar.conflicts",
    "todo.list",
    "todo.get",
    "minutes.latest",
    "minutes.search",
    "minutes.read",
    # OA approvals & Work Reports
    "oa.list",
    "oa.detail",
    "calendar.get",
    "report.list",
    "report.latest",
    # Mail & Contacts
    "mail.list",
    "mail.search",
    "mail.read",
    "contact.search_person",
    "contact.dept_members",
    "contact.by_mobile",
    # Daily work trace aggregation (read-only)
    "trace.dingtalk_daily",
    "trace.dingtalk_mentions",
})

WRITE_CONFIRM_COMMANDS = frozenset({
    "calendar.create",
    "calendar.reschedule",
    "calendar.cancel",
    "todo.create",
    "todo.complete",
    "doc.draft",
    "sheet.create",
    "aitable.upsert",
    "drive.archive_file",
    "reminder.send",
    "oa.approve",
    "oa.reject",
    "mail.send",
})

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def require_l1_admin(principal) -> None:
    if getattr(principal, "role", None) != "admin" or getattr(principal, "scope", None) is not None:
        raise AiError("仅无数据范围限制的超级管理员可访问宿主机钉钉 DWS 桥", "forbidden", 403)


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


def _dispatch(
    command: str,
    params: dict[str, Any],
    *,
    actor_email: str,
    confirmation_digest: str = "",
    timeout: float = 45.0,
) -> dict[str, Any]:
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
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    bounded_timeout = max(1.0, float(timeout))
    try:
        with opener.open(req, timeout=bounded_timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read(4096).decode("utf-8", errors="replace")
        try:
            parsed_err = json.loads(detail)
            err_msg = str(parsed_err.get("message") or parsed_err.get("error") or detail[:240])
        except ValueError:
            err_msg = detail[:240]
        if err.code in (400, 403, 404, 409, 413, 422):
            raise AiError(f"钉钉指令未执行（{err.code}）：{err_msg}", "dws_request_rejected", err.code) from err
        raise mark_unknown(AiError(f"宿主机 DWS 桥返回错误 ({err.code}): {err_msg}", "dws_bridge_error", 502)) from err
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        failure = AiError(f"无法连接宿主机 DWS 桥：{err}", "dws_bridge_unreachable", 503)
        # Only a refused connection proves a write command never reached the bridge.
        refused = isinstance(err, urllib.error.URLError) and isinstance(err.reason, ConnectionRefusedError)
        raise (failure if refused else mark_unknown(failure)) from err


def refusal_in(answer: Any) -> str | None:
    """DingTalk's own words when its answer says it did not happen, else None. dws may still exit 0."""
    if not isinstance(answer, dict):
        return None
    # "upload" is where the bridge puts what dws answered for an archived file.
    for node in (answer, answer.get("result"), answer.get("data"), answer.get("upload")):
        if not isinstance(node, dict):
            continue
        code = node.get("errcode")
        if node.get("success") in (False, "false") or node.get("ok") is False or (code not in (None, "") and str(code) != "0"):
            error = node.get("error")
            words = (node.get("errorMsg") or node.get("errmsg") or node.get("message")
                     or (error.get("message") if isinstance(error, dict) else error) or "")
            return " ".join(str(words).split())[:100]
    return None


def unreadable(answer: Any) -> bool:
    """Nothing printed, or output that was not JSON: it says neither yes nor no."""
    if isinstance(answer, dict) and "upload" in answer:
        answer = answer["upload"]
    return answer is None or (isinstance(answer, dict) and set(answer) == {"rawOutput"})


def partly_failed(answer: Any) -> bool:
    """A batch write (AI table records) may exit 0 and still name what it did not write."""
    if not isinstance(answer, dict):
        return False
    return any(
        isinstance(node, dict) and (str(node.get("failedCount") or 0) != "0" or bool(node.get("failures")))
        for node in (answer, answer.get("result"), answer.get("data")))


def check_write_answer(response: Any) -> None:
    """A write counts as done only when what DingTalk answered does not say otherwise."""
    if not isinstance(response, dict) or "result" not in response:
        return
    words = refusal_in(response["result"])
    if words is not None:
        raise AiError(f"钉钉返回没有成功{'：' + words if words else ''}", "dws_write_rejected", 409)
    if unreadable(response["result"]):
        raise mark_unknown(AiError("钉钉返回的内容看不懂，不知道有没有成功", "dws_write_unreadable", 502))
    if partly_failed(response["result"]):
        # Some of it may be there: calling it failed invites writing the rest twice.
        raise mark_unknown(AiError("钉钉返回有部分没有写入，请到钉钉里核对", "dws_write_partial", 502))


def call_readonly(command: str, params: dict[str, Any], principal, *, timeout: float = 45.0) -> dict[str, Any]:
    require_l1_admin(principal)
    if command in ("trace.dingtalk_daily", "trace.dingtalk_mentions"):
        from . import work_trace_bridge
        work_trace_bridge.require_human_l1_admin(principal)
    if command not in READONLY_COMMANDS:
        raise AiError(f"命令 {command} 不在只读白名单中", "forbidden_command", 403)
    return _dispatch(command, params, actor_email=principal.email.lower(), timeout=timeout)


def execute_confirmed_write(command: str, params: dict[str, Any], confirmation_digest: str, principal) -> dict[str, Any]:
    require_l1_admin(principal)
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
