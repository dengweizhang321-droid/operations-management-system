"""Signed loopback client for the local AI browser service
(tools/mac/ai_browser_bridge.mjs). Same signature scheme as dws_bridge.py.

Never uses a system proxy, never follows a redirect, caps the response size,
and never puts the secret, a URL or a transport exception's text into an error.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request

from .dws_bridge import sign_request, validate_loopback_url
from .policy import AiError, canonical

TIMEOUT_SECONDS = 25
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MINIMUM_SECRET_CHARS = 32
# code -> (HTTP status, default user-facing text). Any other code the service
# might send is reported as browser_unavailable.
ERRORS = {
    "invalid_request": (400, "浏览器请求无效"),
    "invalid_signature": (403, "浏览器服务鉴权失败"),
    "browser_url_blocked": (403, "该网址不允许在 AI 浏览器中打开"),
    "browser_tab_not_found": (404, "浏览器标签页不存在或已关闭"),
    "browser_disabled": (409, "AI 浏览器已关闭"),
    "browser_busy": (409, "浏览器正在被另一个对话使用"),
    "browser_step_limit": (409, "本轮浏览器操作步数已达上限"),
    "browser_page_failed": (502, "网页打开或读取失败"),
    "browser_unavailable": (502, "AI 浏览器暂时不可用"),
    "browser_timeout": (504, "浏览器操作超时"),
    "browser_action_forbidden": (403, "这一步需要你自己操作"),
    "browser_element_changed": (409, "页面已变化，最后一步没有执行"),
    "browser_proposal_expired": (410, "这次操作已过期，没有执行"),
    "browser_result_unknown": (504, "操作结果不确定，请先在 AI 浏览器里核对"),
}


class BrowserBusy(AiError):
    def __init__(self, message, holder, operation_id):
        super().__init__(message, "browser_busy", 409)
        self.holder, self.operation_id = holder, operation_id


def _error(code, message=None):
    status, default = ERRORS[code]
    return AiError(message or default, code, status)


def _configuration():
    url = os.environ.get("TERUISI_AI_BROWSER_URL", "").strip()
    secret = os.environ.get("TERUISI_AI_BROWSER_SECRET", "").strip()
    if not url or len(secret) < MINIMUM_SECRET_CHARS:
        raise _error("browser_unavailable", "AI 浏览器尚未配置")
    try:
        return validate_loopback_url(url), secret
    except (AiError, ValueError):
        raise _error("browser_unavailable", "AI 浏览器地址配置无效") from None


def configured():
    try:
        _configuration()
    except AiError:
        return False
    return True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _read_bounded(response, deadline):
    chunks, size = [], 0
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError()
        chunk = response.read1(64 * 1024)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise _error("browser_unavailable", "浏览器服务返回内容超过上限")
        chunks.append(chunk)


def _service_error(raw):
    """Turn the service's {ok:false, error:{...}} body into an AiError."""
    try:
        body = json.loads(raw.decode("utf-8"))
        detail = body["error"]
        code, message = detail["code"], detail.get("message")
        if code not in ERRORS:
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return _error("browser_unavailable")
    message = message[:300] if isinstance(message, str) and message.strip() else None
    if message:
        message = message.encode("utf-8", "replace").decode("utf-8")
    if code == "browser_action_forbidden":
        error = _error(code, message)
        # Untrusted; pi_browser validates it before it reaches a notice.
        host = detail.get("host")
        error.host = host if isinstance(host, str) and len(host) <= 253 else ""
        return error
    if code != "browser_busy":
        return _error(code, message)
    holder = detail.get("holder", body.get("holder"))
    operation_id = detail.get("operationId", body.get("operationId"))
    return BrowserBusy(message or ERRORS[code][1],
        holder if isinstance(holder, str) and 0 < len(holder) <= 200 else "",
        operation_id if isinstance(operation_id, str) and 0 < len(operation_id) <= 200 else "")


def call(command, params, *, holder, operation_id, timeout=TIMEOUT_SECONDS):
    """Run one service command and return its `result` object."""
    base, secret = _configuration()
    body = canonical({"command": command, "params": params, "holder": holder, "operationId": operation_id}).encode("utf-8")
    if len(body) > MAX_REQUEST_BYTES:
        raise _error("invalid_request", "浏览器请求超过上限")
    timestamp = str(int(time.time()))
    request = urllib.request.Request(base + "/v1/browser", data=body, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8",
        "X-Teruisi-Timestamp": timestamp,
        "X-Teruisi-Signature": sign_request(secret, timestamp, body),
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    deadline = time.monotonic() + timeout
    try:
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.status != 200:
                    raise _error("browser_unavailable")
                raw = _read_bounded(response, deadline)
        except urllib.error.HTTPError as error:
            with error:
                raise _service_error(error.read(64 * 1024)) from None
    except TimeoutError:
        raise _error("browser_timeout") from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise _error("browser_timeout") from None
        raise _error("browser_unavailable", "无法连接 AI 浏览器服务") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise _error("browser_unavailable", "无法连接 AI 浏览器服务") from None
    try:
        value = json.loads(raw.decode("utf-8"))
        result = value["result"]
        if value["ok"] is not True or not isinstance(result, dict):
            raise ValueError()
    except (ValueError, KeyError, TypeError, RecursionError):
        raise _error("browser_unavailable", "浏览器服务返回的内容无法识别") from None
    return result
