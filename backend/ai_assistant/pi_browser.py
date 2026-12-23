"""Look-only browser tools (open / read / screenshot / tabs) for a Pi or Codex
operation, plus the admin settings endpoint of the local AI browser service.

Authorization is the operation's own frozen network grant (`browser: true`,
see pi_network.validate_network_grant). Nothing here clicks or types.

Every command in this batch only reads public pages, so ANY failure is a
known result: the raised AiError carries pre_dispatch=True and the operation
never freezes on it (pi_gateway._tool / pi_codex.mcp). PiWorkCanceled still
propagates. Every write happens inside policy.mutation(); the service is
always called outside it.

Tool events only carry the tool name, so what the page has to know about a
result is written as an existing `notice` session event {code, host, message}
on the current operation (contract 3.5) -- host name only, never a URL, title
or page text.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from urllib.parse import urlsplit

from . import browser_bridge, models as m
from .chat import audit
from .policy import AiError, boolean, canonical, choice, current_principal, digest, fields, mutation, text, uid

logger = logging.getLogger(__name__)

TOOLS = {"browser_open", "browser_read", "browser_screenshot", "browser_tabs"}
# Must equal maxCallsPerRequest in lib/ai/tool-registry.ts. The registry value
# is not enforced for gateway-dispatched tools, so it is enforced here, per
# tool and per operation, by counting this operation's "started" audit rows.
MAX_CALLS_PER_OPERATION = 24
# One tool call, including the single busy retry, must stay below Codex's 45 s
# MCP tool_timeout_sec.
TOTAL_TIMEOUT_SECONDS = 40
GATEWAY_RESULT_BUDGET = 36_000
MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
READ_ACTIONS = ("none", "scroll_down", "scroll_up", "top", "bottom", "back", "reload")
MAX_OFFSET = 100_000_000
BUSY_MESSAGE = "浏览器正在被另一个对话使用"
# An "unknown" operation is frozen and can no longer drive the browser.
IN_PROGRESS = ("queued", "running", "canceling")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# A plain public DNS name: ASCII labels and a top label that starts with a
# letter, so no port, path, credentials or IP literal in any spelling.
_HOST_NAME = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_INTERNAL_HOST = re.compile(r"(?:\A|\.)(?:localhost|local|lan|internal|home\.arpa|test)\Z")
NOTICES = {
    "browser_needs_login": "{host} 需要登录",
    "browser_needs_verification": "{host} 要求验证",
    "browser_busy": BUSY_MESSAGE,
    "browser_url_blocked": "这个网址不允许 AI 打开",
}
# Said once per operation and host; the other two are written every time.
_ONCE = {"browser_needs_login", "browser_needs_verification"}


def _invalid_response():
    return AiError("浏览器服务返回的内容无法识别", "browser_page_failed", 502)


def utf16_length(value):
    """The Node service counts offsets in UTF-16 code units."""
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _clean(value):
    # json.loads already joined valid pairs, so any surrogate left is a lone
    # half. U+FFFD is one UTF-16 unit, so offsets stay aligned.
    return "".join("\ufffd" if "\ud800" <= char <= "\udfff" else char for char in value)


def _string(value, maximum):
    if not isinstance(value, str):
        raise _invalid_response()
    return _clean(value[:maximum])


def _integer(value, minimum, maximum=MAX_OFFSET):
    if type(value) is not int or not minimum <= value <= maximum:
        raise _invalid_response()
    return value


def _flag(value):
    if type(value) is not bool:
        raise _invalid_response()
    return value


def _tab_id(value):
    if not isinstance(value, str) or not 0 < len(value) <= 200:
        raise _invalid_response()
    return _clean(value)


def _arguments(name, args):
    """(service command, params, audit action, requested url or None)."""
    if name == "browser_open":
        fields(args, {"url"}, {"url"})
        url = text(args["url"], "url", 4096)
        return "open", {"url": url}, "open", url
    if name == "browser_read":
        fields(args, {"tabId", "action", "offset"}, {"tabId"})
        params = {"tabId": text(args["tabId"], "tabId", 200)}
        action = "none"
        if "action" in args:
            action = params["action"] = choice(args["action"], READ_ACTIONS, "action")
        if "offset" in args:
            offset = args["offset"]
            if type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
                raise AiError("offset 无效")
            params["offset"] = offset
        return "read", params, "read:" + action, None
    if name == "browser_screenshot":
        fields(args, {"tabId"}, {"tabId"})
        return "screenshot", {"tabId": text(args["tabId"], "tabId", 200)}, "screenshot", None
    fields(args, {"action", "tabId"}, {"action"})
    action = choice(args["action"], ("list", "close"), "action")
    params = {"action": action}
    if action == "close":
        params["tabId"] = text(args.get("tabId"), "tabId", 200)
    return "tabs", params, "tabs:" + action, None


def _audit_arguments(action, url=None, characters=0):
    value = {"action": action, "characters": characters}
    if url:
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        value.update(host=_clean(host[:240]), urlDigest=digest(_clean(url)))
    return value


def _public_host(value):
    """The `host` of POST show: strict, lower-cased, ASCII (punycode) only."""
    host = value.lower() if isinstance(value, str) and value.isascii() else ""
    if not _HOST_NAME.fullmatch(host) or _INTERNAL_HOST.search(host):
        raise AiError("网站名无效")
    return host


def _notice_host(url):
    """Host name of a URL for a notice, or "" when there is no plain one."""
    try:
        # The browser reads a backslash in an http URL as a slash.
        parts = urlsplit((url or "").replace("\\", "/"))
        if "@" in parts.netloc:
            return ""
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return ""
    return host if re.fullmatch(r"[a-z0-9._:-]{1,253}", host) else ""


def _notice(operation, principal, code, url):
    """Inside the caller's mutation(). Nothing is written for an operation that
    is stopped or no longer the session's current one.
    """
    from . import pi_service as service
    from .pi_models import PiEvent, PiOperation
    if not PiOperation.objects.filter(pk=operation.pk, status="running", cancel_requested=False,
            session__active_operation_id=operation.id, session__generation=operation.generation).exists():
        return
    host = _notice_host(url)
    data = {"code": code, "host": host, "message": NOTICES[code].format(host=host).strip()}
    session = service.get_session(operation.session_id, principal, lock=True)
    if code in _ONCE and PiEvent.objects.filter(operation=operation, event_type="notice", data_json=canonical(data)).exists():
        return
    service.event(session, "notice", data, operation)


def _envelope(kind, extra):
    from .pi_network import UNTRUSTED_NOTICE
    return {"schemaVersion": 1, "kind": kind, **extra, "untrustedContent": True, "notice": UNTRUSTED_NOTICE}


def _size(value):
    return len(canonical(value).encode("utf-8"))


def _page(raw):
    """Validate a PAGE result, drop unknown keys, and shorten the text to the
    gateway budget with nextOffset pointing at the first unit not returned.
    """
    offset = _integer(raw.get("offset"), 0)
    value = raw.get("text")
    if not isinstance(value, str):
        raise _invalid_response()
    next_offset = raw.get("nextOffset")
    if next_offset is not None:
        _integer(next_offset, offset + 1)
    # The service may cut its own slice in the middle of a surrogate pair.
    # Leave that half for the next read instead of losing the character.
    if next_offset is not None and value and "\ud800" <= value[-1] <= "\udbff":
        value = value[:-1]
        next_offset = offset + utf16_length(value)
    value = _clean(value)
    result = _envelope("browser_page", {
        "tabId": _tab_id(raw.get("tabId")), "url": _string(raw.get("url"), 2048), "title": _string(raw.get("title"), 300),
        "text": value, "offset": offset, "nextOffset": next_offset,
        "totalCharacters": _integer(raw.get("totalCharacters"), 0),
        "needsLogin": _flag(raw.get("needsLogin")), "needsVerification": _flag(raw.get("needsVerification")),
        "truncated": next_offset is not None})
    if _size(result) <= GATEWAY_RESULT_BUDGET:
        return result

    def cut(length):
        kept = value[:length]
        return {**result, "text": kept, "nextOffset": offset + utf16_length(kept), "truncated": True}

    low, high = 0, len(value)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(cut(middle)) <= GATEWAY_RESULT_BUDGET:
            low = middle
        else:
            high = middle - 1
    return cut(low)


def _tabs(raw):
    values = raw.get("tabs")
    if not isinstance(values, list):
        raise _invalid_response()
    tabs = []
    for item in values[:10]:
        if not isinstance(item, dict):
            raise _invalid_response()
        tabs.append({"tabId": _tab_id(item.get("tabId")), "url": _string(item.get("url"), 800),
            "title": _string(item.get("title"), 200)})
    return _envelope("browser_tabs", {"tabs": tabs})


def _screenshot(raw):
    encoded = raw.get("dataBase64")
    if raw.get("mimeType") != "image/png" or not isinstance(encoded, str) or len(encoded) > (MAX_SCREENSHOT_BYTES + 2) // 3 * 4:
        raise _invalid_response()
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise _invalid_response() from None
    if len(data) > MAX_SCREENSHOT_BYTES or not data.startswith(_PNG_MAGIC):
        raise _invalid_response()
    meta = {"tabId": _tab_id(raw.get("tabId")), "url": _string(raw.get("url"), 2048), "title": _string(raw.get("title"), 300),
        "width": _integer(raw.get("width"), 1, 20_000), "height": _integer(raw.get("height"), 1, 20_000)}
    return data, meta


def _in_progress(operation_id):
    from .pi_models import PiOperation
    return PiOperation.objects.filter(id=operation_id, status__in=IN_PROGRESS).exists()


def _dispatch(command, params, operation):
    """One command, plus a single takeover-and-retry when the current holder's
    operation is no longer running. All calls share one time budget.
    """
    from . import pi_service as service
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS

    def call(name, values, holder, operation_id):
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise AiError("浏览器操作超时", "browser_timeout", 504)
        return browser_bridge.call(name, values, holder=holder, operation_id=operation_id,
            timeout=min(browser_bridge.TIMEOUT_SECONDS, remaining))

    try:
        return call(command, params, operation.session_id, operation.id)
    except browser_bridge.BrowserBusy as busy:
        if not busy.holder or not busy.operation_id or _in_progress(busy.operation_id):
            raise AiError(BUSY_MESSAGE, "browser_busy", 409) from None
        call("release", {}, busy.holder, busy.operation_id)
        service.principal_for_work(operation)
        try:
            return call(command, params, operation.session_id, operation.id)
        except browser_bridge.BrowserBusy:
            raise AiError(BUSY_MESSAGE, "browser_busy", 409) from None


def _record(principal, request_id, operation, name, status, arguments, *, result=None, error_code=None):
    audit(principal, request_id, name, status, arguments=arguments, result=result, error_code=error_code,
        invocation_id=operation.id, surface="pi_business")


def _execute(name, args, operation, principal, request_id):
    from . import pi_network, pi_service as service
    if not pi_network.authorized(operation)["browser"] or principal.role != "admin" or principal.scope is not None:
        raise AiError("本轮未授权使用浏览器", "access_denied", 403)
    command, params, action, url = _arguments(name, args)
    started = _audit_arguments(action, url)
    with mutation(principal):
        used = m.AiToolAuditLogs.objects.filter(invocation_id=operation.id, tool_name=name, status="started").count()
        if used >= MAX_CALLS_PER_OPERATION:
            raise AiError("本轮该浏览器工具调用次数已达上限", "tool_limit_exceeded", 429)
        _record(principal, request_id, operation, name, "started", started)
    try:
        raw = _dispatch(command, params, operation)
        service.principal_for_work(operation)
        if command == "screenshot":
            data, meta = _screenshot(raw)
            file_name = f"browser-screenshot-{uid('img')[-12:]}.png"
            with mutation(principal):
                service.principal_for_work(operation)
                session = service.get_session(operation.session_id, principal, lock=True)
                saved = service.save_file(session, operation, uid("pi-file-req"), file_name, "image/png", data,
                    direction="output", manifest={"source": "browser_screenshot", "untrustedContent": True,
                        "width": meta["width"], "height": meta["height"]})
                _record(principal, request_id, operation, name, "succeeded", _audit_arguments(action, meta["url"]),
                    result={"fileId": saved.id})
            return _envelope("browser_screenshot", {**meta, "fileId": saved.id, "fileName": file_name})
        result = _tabs(raw) if command == "tabs" else _page(raw)
        characters = utf16_length(result.get("text", ""))
        needed = ("browser_needs_login" if result.get("needsLogin") else
            "browser_needs_verification" if result.get("needsVerification") else None)
        with mutation():
            _record(principal, request_id, operation, name, "succeeded",
                _audit_arguments(action, result.get("url"), characters))
            if needed:
                # A stop that arrived meanwhile ends here, before any notice.
                service.principal_for_work(operation)
                _notice(operation, principal, needed, url or result["url"])
        return result
    except Exception as error:
        code = getattr(error, "code", "browser_unavailable")
        with mutation():
            _record(principal, request_id, operation, name, "failed", started, error_code=code)
            if code in ("browser_busy", "browser_url_blocked"):
                _notice(operation, principal, code, url)
        raise


def run_command(name, args, operation, principal, request_id):
    from . import pi_service as service
    # Outside the try: a revoked or frozen operation keeps its normal handling.
    service.principal_for_work(operation)
    try:
        return _execute(name, args, operation, principal, request_id)
    except service.PiWorkCanceled:
        raise
    except AiError as error:
        error.pre_dispatch = True
        raise
    except Exception as error:
        # Type name only: exception text could carry a URL or page content.
        logger.error("AI browser tool %s failed: %s", name, type(error).__name__)
        raise AiError("浏览器操作未完成", "browser_unavailable", 502, pre_dispatch=True) from None


def _status(raw):
    return {"configured": True, "reachable": True, "enabled": _flag(raw.get("enabled")),
        "running": _flag(raw.get("running")), "busy": _flag(raw.get("busy"))}


def _unreachable(configured):
    return {"configured": configured, "reachable": False, "enabled": False, "running": False, "busy": False}


def _service_call(command, params, request_id):
    return browser_bridge.call(command, params, holder="settings", operation_id=request_id)


def read_settings(principal):
    current_principal(principal, admin=True)
    if not browser_bridge.configured():
        return _unreachable(False)
    try:
        return _status(_service_call("status", {}, uid("browser-settings")))
    except AiError:
        return _unreachable(True)


def update_settings(payload, principal, request_id, method):
    """PATCH {enabled} / POST {action:"show", host?}. Always returns (body, status):
    a failure completes the write receipt instead of leaving it "processing".
    """
    try:
        current_principal(principal, admin=True)
        if method == "PATCH":
            fields(payload, {"enabled"}, {"enabled"})
            boolean(payload["enabled"], "enabled")
            command, params = "set_enabled", {"enabled": payload["enabled"]}
            action = "enable" if payload["enabled"] else "disable"
        else:
            fields(payload, {"action", "host"}, {"action"})
            choice(payload["action"], ("show",), "action")
            command, params, action = "show", {}, "show"
            if "host" in payload:
                params["host"] = _public_host(payload["host"])
        arguments = {"action": action, **({"host": params["host"]} if "host" in params else {})}
        with mutation(principal):
            audit(principal, request_id, "browser_settings", "started", arguments=arguments, surface="ai_admin")
        try:
            raw = _service_call(command, params, request_id)
            # "show" has no status result of its own.
            result = _status(raw if command == "set_enabled" else _service_call("status", {}, request_id))
        except AiError as error:
            with mutation():
                audit(principal, request_id, "browser_settings", "failed", arguments=arguments,
                    error_code=error.code, surface="ai_admin")
            raise
        with mutation():
            audit(principal, request_id, "browser_settings", "succeeded", arguments=arguments, surface="ai_admin")
        return result, 200
    except AiError as error:
        # The Worker relays only a fixed set of statuses.
        status = error.status if error.status in {400, 403, 404, 409, 413, 429} and error.code != "invalid_signature" else 503
        return {"error": str(error), "code": error.code}, status
    except Exception as error:
        logger.error("AI browser settings failed: %s", type(error).__name__)
        return {"error": "浏览器设置未完成", "code": "browser_unavailable"}, 503
