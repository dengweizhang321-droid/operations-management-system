"""The single, non-retrying transport to the loopback PiRunner."""
import hashlib
import hmac
import http.client
import json
import os
import re
import time
import uuid
from pathlib import Path
from django.conf import settings

from .policy import AiError, canonical

PATH = "/v1/command"
from pandas_runner.native_isolation import native_port
PORT = native_port(8123)
MAX_RESPONSE = 13 * 1024 * 1024


class NativeImageUpgradeRequired(AiError):
    """The signed Runner refused before starting a legacy container."""
    def __init__(self):
        super().__init__("此保留环境需要先升级原生能力镜像，历史与文件已保留", "workspace_native_image_upgrade_required", 409)


class CompactCreateRejected(AiError):
    def __init__(self):
        self.reason = "skill_update_while_busy"
        super().__init__("原环境仍有活动，压缩尚未派发", "pi_compact_create_rejected", 409)


class SessionLimitRejected(AiError):
    """The current signed create was rejected before creating an environment."""
    def __init__(self):
        super().__init__("Pi 环境名额已满，本次环境创建未执行", "pi_session_limit", 409)


class DisposeSessionUnavailable(AiError):
    """Review fix round 4 (F1/F2 residual, backend-driven pre-warm): a
    `dispose` command the Runner rejected with 'session_unavailable' --
    no session currently exists there for this operation's workspace_key.
    Only ever raised for command=="dispose" (never "create", which keeps
    its own, differently-scoped SessionCreatingRejected for the identical
    Runner-side error string).

    pi_worker._resolve_stuck_prewarm_cleanup_dispose is the one caller
    that catches this on purpose, narrowly scoped to an environment:
    prewarm operation whose own idle-cleanup dispose previously ended
    "unknown" -- for that one shape, "no session" is equivalent to
    "already disposed" (a prewarm environment never carries user data:
    last_seq==0, no imported files), so that caller alone treats it as
    success.

    Review fix round 5 (R2): every other dispose() caller (e.g.
    pi_workspace._rotate's own real scope-change dispose, pi_worker's own
    freeze/export-loop cleanup paths) does NOT catch this specially and
    sees it propagate as a plain AiError failure -- for those callers this
    is a genuine, unexplained loss of an environment the caller expected
    to still exist, not a benign no-op. The message is deliberately
    neutral (matching dispose_environment's own existing "停止结果未知"
    wording for the same failure class, pi_worker.py) so it never reads
    as "success"/"already handled" outside the one narrow retry path that
    actually treats it that way -- round 4's original wording ("视为已
    清理", "treated as cleaned up") was misleading for every other caller.
    """
    def __init__(self):
        super().__init__("旧 Pi 环境停止结果未知", "pi_dispose_session_unavailable", 503)


class SessionCreatingRejected(AiError):
    """Review suggestion (backend-driven pre-warm): the Runner's own
    create() rejected a real (non-prewarm) create with 'session_unavailable'
    because this exact workspace_key's own prewarm create was still
    'creating' and this call's 45s wait (server.py's own prewarm_done.wait)
    timed out before it finished. A real, transient, retryable condition --
    the environment this call wanted may well exist moments later -- never
    the same as a genuinely unknown Runner outcome, so it must not freeze
    the session (pi_worker.runner_dispatch's own known-rejection branch,
    same shape as SessionLimitRejected/NativeImageUpgradeRequired, keeps
    this out of the generic "unknown" except branch) or need an image
    upgrade (pi_worker.fail_before_prompt's own needsImageUpgrade branch is
    scoped to NativeImageUpgradeRequired's own code specifically, not any
    non-capacity rejection, so this one does not trip it).
    """
    def __init__(self):
        super().__init__("原预热环境仍在创建，请稍后重试本轮", "pi_session_creating", 409)


def secret():
    path = os.getenv("PI_RUNNER_HMAC_KEY_FILE", "")
    if path:
        from pandas_runner.key_file import read_key
        try:
            if not Path(path).is_absolute():
                raise ValueError("absolute_key_path_required")
            key = read_key(path)
            if not 32 <= len(key) <= 128:
                raise ValueError("key_size")
            return key
        except (OSError, ValueError, TypeError) as error:
            raise AiError("PiRunner 独立密钥文件无效", "service_unavailable", 503) from error
    if settings.DJANGO_ENVIRONMENT == "production":
        raise AiError("生产 PiRunner 必须使用独立 DPAPI 密钥文件", "service_unavailable", 503)
    value = os.getenv("PI_RUNNER_HMAC_SECRET", "")
    if not 32 <= len(value.encode()) <= 512:
        raise AiError("PiRunner 独立签名未配置", "service_unavailable", 503)
    return value.encode()


def signature(key, stamp, nonce, raw, direction="request"):
    message = "\n".join(("pi-runner-v1", direction, "POST", PATH, stamp, nonce, hashlib.sha256(raw).hexdigest()))
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def command(value):
    # HTTPConnection has no proxy/redirect/retry facility. Exact loopback only.
    raw = canonical(value).encode()
    if len(raw) > 12 * 1024 * 1024:
        raise AiError("PiRunner 输入超过传输限额", "payload_too_large", 413)
    stamp, nonce, key = str(int(time.time())), uuid.uuid4().hex, secret()
    timeout = {"create": 60, "prompt": 45, "abort": 45, "dispose": 30, "skills": 45, "workspace": 60}.get(value.get("command"), 15)
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    try:
        conn.request("POST", PATH, raw, {"Content-Type": "application/json", "X-Timestamp": stamp,
            "X-Nonce": nonce, "X-Signature": signature(key, stamp, nonce, raw)})
        reply = conn.getresponse()
        body = reply.read(MAX_RESPONSE + 1)
        if (len(body) > MAX_RESPONSE
                or reply.getheader("Content-Type", "").split(";")[0] != "application/json"
                or not hmac.compare_digest(reply.getheader("X-Signature", ""), signature(key, stamp, nonce, body, "response"))):
            raise AiError("PiRunner 响应未知，禁止重发", "pi_runner_unknown", 503)
        if reply.status == 400 and body == b'{"error":"session_limit"}' and value.get("command") == "create":
            raise SessionLimitRejected()
        if reply.status == 400 and body == b'{"error":"session_creating"}' and value.get("command") == "create":
            raise SessionCreatingRejected()
        if reply.status == 400 and body == b'{"error":"session_unavailable"}' and value.get("command") == "dispose":
            raise DisposeSessionUnavailable()
        result = json.loads(body)
        if (reply.status == 400 and result == {"error":"skill_update_while_busy"}
                and value.get("command") == "create" and isinstance(value.get("payload", {}).get("compactControlId"), str)):
            raise CompactCreateRejected()
        if reply.status == 400 and result == {"error": "workspace_native_image_upgrade_required"} and (
                value.get("command") == "create" or value.get("command") == "workspace" and value.get("payload", {}).get("command") == "wake"):
            raise NativeImageUpgradeRequired()
        if reply.status != 200 or not isinstance(result, dict):
            raise AiError("PiRunner 响应未知，禁止重发", "pi_runner_unknown", 503)
        for field in ("operationId", "ownerId", "conversationId", "epoch", "generation", "seq"):
            if result.get(field) != value[field]:
                raise AiError("PiRunner 响应身份不匹配", "pi_runner_unknown", 503)
        return result
    except (OSError, ValueError, TypeError, http.client.HTTPException) as error:
        raise AiError("PiRunner 响应未知，禁止重发", "pi_runner_unknown", 503) from error
    finally:
        conn.close()


def verify_gateway(request):
    if request.method != "POST" or request.path != "/api/ai/pi/gateway" or request.content_type != "application/json":
        raise AiError("Pi 网关路径或方法无效", "access_denied", 403)
    stamp, nonce = request.headers.get("X-Pi-Timestamp", ""), request.headers.get("X-Pi-Nonce", "")
    if not re.fullmatch(r"[0-9]{1,12}", stamp) or abs(time.time() - int(stamp)) > 60 or not re.fullmatch(r"[a-f0-9]{32}", nonce):
        raise AiError("Pi 网关签名已过期或无效", "access_denied", 403)
    raw = request.body
    if len(raw) > 8 * 1024 * 1024:
        raise AiError("Pi 网关输入超限", "payload_too_large", 413)
    message = "\n".join(("pi-gateway-v1", "runner-to-django", "POST", request.path, stamp, nonce, hashlib.sha256(raw).hexdigest()))
    expected = hmac.new(secret(), message.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("X-Pi-Signature", "")):
        raise AiError("Pi 网关签名无效", "access_denied", 403)
    return nonce
