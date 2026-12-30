"""Host-side 127.0.0.1:5794 loopback HMAC-SHA256 client for local work traces & ledger archiving.

Security boundaries:
- Strictly restricted to L1 unscoped admin principal (`dws_bridge.require_l1_admin`).
- Refuses any non-loopback target URL (`dws_bridge.validate_loopback_url`).
- Secret resolution: prefers `TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE` via `O_RDONLY | O_NOFOLLOW`
  + `fstat` verifying regular file, current UID, `(st_mode & 0o077) == 0` (e.g. `0600`/`0400`),
  `<= 4096` bytes, and `>= 16` chars, falling back to `TERUISI_WORK_TRACE_BRIDGE_SECRET`
  (aligned with `tools/mac/work_trace_local_bridge.py`).
- Signs every POST request with `dws_bridge.sign_request` (`timestamp + "\\n" + canonical_body`).
- `health_probe()` is unauthenticated GET `<url>/health`, catches all exceptions, and never raises.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
from typing import Any

from . import dws_bridge
from .policy import AiError, _MCP_SERVICE_EMAIL_RE, canonical

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_SECRET_FILE_BYTES = 4096
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def require_human_l1_admin(principal) -> None:
    """Enforce L1 unscoped admin AND reject MCP machine service principals."""
    dws_bridge.require_l1_admin(principal)
    email_lower = str(getattr(principal, "email", "") or "").strip().lower()
    if _MCP_SERVICE_EMAIL_RE.fullmatch(email_lower) or (
        email_lower.startswith("mcp-") and email_lower.endswith("@service.teruisi.local")
    ):
        raise AiError("MCP 服务主体禁止访问个人工作痕迹能力", "access_denied", 403)


def _load_secret() -> str:
    secret_file = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE", "").strip()
    if secret_file:
        try:
            fd = os.open(secret_file, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            fd = -1
        if fd >= 0:
            try:
                st = os.fstat(fd)
                if (
                    stat.S_ISREG(st.st_mode)
                    and st.st_uid == os.getuid()
                    and (st.st_mode & 0o077) == 0
                    and 16 <= st.st_size <= _MAX_SECRET_FILE_BYTES
                ):
                    raw = os.read(fd, _MAX_SECRET_FILE_BYTES + 1)
                    if len(raw) <= _MAX_SECRET_FILE_BYTES:
                        val = raw.decode("utf-8", errors="strict").strip()
                        if len(val) >= 16:
                            return val
            except (OSError, UnicodeDecodeError):
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    env_secret = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_SECRET", "").strip()
    if len(env_secret) >= 16:
        return env_secret
    return ""


def _resolve_base_url() -> str:
    raw = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_URL", "").strip()
    if not raw:
        raise AiError(
            "本机工作痕迹桥未启用（未配置 TERUISI_WORK_TRACE_BRIDGE_URL）",
            "work_trace_bridge_disabled",
            503,
        )
    return dws_bridge.validate_loopback_url(raw)


def _http_open(req: urllib.request.Request, *, timeout: float):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def health_probe(timeout: float = 2.5) -> dict[str, Any]:
    """Unauthenticated GET <url>/health probe; catches all errors and never raises."""
    raw_url = os.environ.get("TERUISI_WORK_TRACE_BRIDGE_URL", "").strip()
    if not raw_url:
        return {
            "configured": False,
            "reachable": False,
            "ok": False,
            "tccStatus": {},
            "codeDigest": "",
            "error": "unconfigured",
        }
    try:
        base_url = dws_bridge.validate_loopback_url(raw_url)
    except Exception as err:
        return {
            "configured": False,
            "reachable": False,
            "ok": False,
            "tccStatus": {},
            "codeDigest": "",
            "error": (str(err).strip() or type(err).__name__)[:200],
        }

    has_secret = bool(_load_secret())
    req = urllib.request.Request(
        f"{base_url}/health",
        method="GET",
        headers={"Accept": "application/json"},
    )
    try:
        bounded_timeout = max(0.2, min(float(timeout), 10.0))
        with _http_open(req, timeout=bounded_timeout) as resp:
            raw = resp.read(256 * 1024)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            return {
                "configured": has_secret,
                "reachable": True,
                "ok": False,
                "tccStatus": {},
                "codeDigest": "",
                "error": "invalid_health_payload",
            }
        tcc_status = parsed.get("tccStatus") if isinstance(parsed.get("tccStatus"), dict) else {}
        code_digest = str(parsed.get("codeDigest") or "")
        body_ok = parsed.get("ok") is True
        err_text = ""
        if not has_secret:
            err_text = "secret_unconfigured"
        elif not body_ok:
            err_text = str(parsed.get("error") or "unhealthy")[:200]
        return {
            "configured": has_secret,
            "reachable": True,
            "ok": bool(body_ok and has_secret),
            "tccStatus": tcc_status,
            "codeDigest": code_digest,
            "error": err_text,
        }
    except Exception as err:
        return {
            "configured": has_secret,
            "reachable": False,
            "ok": False,
            "tccStatus": {},
            "codeDigest": "",
            "error": f"{type(err).__name__}: {err}"[:200],
        }


def _signed_post(path: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    base_url = _resolve_base_url()
    secret = _load_secret()
    if len(secret) < 16:
        raise AiError(
            "本机工作痕迹桥签名密钥未配置或权限不合规（需 0600 常规文件且 >= 16 字符）",
            "work_trace_bridge_unconfigured",
            503,
        )
    body_bytes = canonical(payload or {}).encode("utf-8")
    ts = str(int(time.time()))
    sig = dws_bridge.sign_request(secret, ts, body_bytes)
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Teruisi-Timestamp": ts,
            "X-Teruisi-Signature": sig,
        },
    )
    try:
        with _http_open(req, timeout=max(0.5, float(timeout))) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise AiError("本机工作痕迹桥返回非 JSON 对象", "work_trace_bridge_error", 502)
        return parsed
    except urllib.error.HTTPError as err:
        detail = err.read(4096).decode("utf-8", errors="replace")
        try:
            parsed_err = json.loads(detail)
            err_msg = str(parsed_err.get("message") or parsed_err.get("error") or detail[:240])
            err_code = str(parsed_err.get("error") or "")
        except ValueError:
            err_msg = detail[:240]
            err_code = ""
        if err.code in (400, 403, 404, 409, 413, 422):
            code = err_code if err_code == "tcc_permission_denied" else "work_trace_request_rejected"
            raise AiError(f"本机工作痕迹桥拒绝请求（{err.code}）：{err_msg}", code, err.code) from err
        raise AiError(f"本机工作痕迹桥返回错误（{err.code}）：{err_msg}", "work_trace_bridge_error", 502) from err
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        raise AiError(f"无法连接本机工作痕迹桥：{err}", "work_trace_bridge_unreachable", 503) from err


def collect_local_traces(params: dict[str, Any], principal, *, timeout: float = 22.0) -> dict[str, Any]:
    """Signed POST <url>/v1/collect for local files, Chrome profiles, and outer repo git commits."""
    require_human_l1_admin(principal)
    if not isinstance(params, dict):
        raise AiError("本机工作痕迹采集参数必须为对象", "invalid_request", 400)
    return _signed_post("/v1/collect", params, timeout=timeout)


def archive_markdown(business_date: str, markdown: str, principal, *, timeout: float = 15.0) -> dict[str, Any]:
    """Signed POST <url>/v1/archive-markdown to atomically save daily trace ledger on host."""
    require_human_l1_admin(principal)
    bdate = str(business_date or "").strip()
    if not _DATE_ONLY_RE.fullmatch(bdate):
        raise AiError("business_date 必须为 YYYY-MM-DD", "invalid_request", 400)
    if not isinstance(markdown, str) or not markdown.strip():
        raise AiError("归档台账 Markdown 内容不能为空", "invalid_request", 400)
    return _signed_post(
        "/v1/archive-markdown",
        {"businessDate": bdate, "markdown": markdown},
        timeout=timeout,
    )
