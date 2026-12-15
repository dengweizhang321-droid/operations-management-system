"""CurrentUser DPAPI (Windows) or Login Keychain AES-256-GCM (macOS) credentials, bound to approved app identity."""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pandas_runner.key_file import dpapi
from .dingtalk_settings import identity
from .policy import AiError, canonical

MAC_KEYCHAIN_SERVICE = "com.teruisi.dingtalk-bot-master-key"
MAC_KEYCHAIN_ACCOUNT = "default"
MAC_SECURITY_BIN = "/usr/bin/security"
MAC_KEYCHAIN_CACHE_TTL_SECONDS = 600
_MAC_KEY_CACHE_LOCK = threading.Lock()
_MAC_KEY_CACHE = {}


def clear_key_cache():
    with _MAC_KEY_CACHE_LOCK:
        _MAC_KEY_CACHE.clear()


def checked_path(name, *, existing=True):
    path = Path(name)
    if not name or not path.is_absolute():
        raise ValueError("invalid_path")
    for item in (path, *path.parents):
        if item.is_symlink() or item.is_junction():
            raise ValueError("reparse_path")
    if existing:
        stat = path.stat()
        if not path.is_file() or stat.st_nlink != 1 or not 0 < stat.st_size <= 65536:
            raise ValueError("invalid_file")
    return path


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _mac_master_key(*, create_if_missing=False):
    cache_key = (MAC_KEYCHAIN_SERVICE, MAC_KEYCHAIN_ACCOUNT)
    now = time.monotonic()
    with _MAC_KEY_CACHE_LOCK:
        cached = _MAC_KEY_CACHE.get(cache_key)
        if cached is not None and now < cached[1]:
            return cached[0]
    completed = subprocess.run(
        [MAC_SECURITY_BIN, "find-generic-password", "-s", MAC_KEYCHAIN_SERVICE, "-a", MAC_KEYCHAIN_ACCOUNT, "-w"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if completed.returncode == 0:
        raw = base64.b64decode(completed.stdout.strip(), validate=True)
        if len(raw) != 32:
            raise ValueError("invalid_master_key")
        with _MAC_KEY_CACHE_LOCK:
            _MAC_KEY_CACHE[cache_key] = (raw, time.monotonic() + MAC_KEYCHAIN_CACHE_TTL_SECONDS)
        return raw
    if not create_if_missing:
        raise ValueError("master_key_missing")
    generated = secrets.token_bytes(32)
    encoded = base64.b64encode(generated).decode("ascii")
    added = subprocess.run(
        [MAC_SECURITY_BIN, "add-generic-password", "-s", MAC_KEYCHAIN_SERVICE, "-a", MAC_KEYCHAIN_ACCOUNT, "-w", encoded],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if added.returncode != 0:
        # Handle concurrent first-time creation safely by re-reading once.
        retry = subprocess.run(
            [MAC_SECURITY_BIN, "find-generic-password", "-s", MAC_KEYCHAIN_SERVICE, "-a", MAC_KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if retry.returncode != 0:
            raise ValueError("keychain_write_failed")
        raw = base64.b64decode(retry.stdout.strip(), validate=True)
        if len(raw) != 32:
            raise ValueError("invalid_master_key")
        with _MAC_KEY_CACHE_LOCK:
            _MAC_KEY_CACHE[cache_key] = (raw, time.monotonic() + MAC_KEYCHAIN_CACHE_TTL_SECONDS)
        return raw
    with _MAC_KEY_CACHE_LOCK:
        _MAC_KEY_CACHE[cache_key] = (generated, time.monotonic() + MAC_KEYCHAIN_CACHE_TTL_SECONDS)
    return generated


def _validate_payload(payload, config):
    if (set(payload) != {"identity", "appKey", "appSecret"} or payload["identity"] != identity(config)
            or payload["appKey"] != config["robotCode"] or not isinstance(payload["appSecret"], str)
            or not 1 <= len(payload["appSecret"]) <= 4096):
        raise ValueError("identity_mismatch")
    return payload["appKey"], payload["appSecret"]


def read_credentials(config):
    try:
        path = checked_path(os.environ.get("TERUISI_DINGTALK_BOT_CREDENTIALS", ""))
        outer = json.loads(path.read_bytes(), object_pairs_hook=unique)
        if os.name == "nt":
            if set(outer) != {"version", "payloadDpapiBase64"} or type(outer["version"]) is not int or outer["version"] != 1:
                raise ValueError("invalid_envelope")
            raw_plain = dpapi(base64.b64decode(outer["payloadDpapiBase64"], validate=True))
        elif sys.platform == "darwin":
            if (set(outer) != {"version", "backend", "nonceBase64", "ciphertextBase64"}
                    or type(outer["version"]) is not int or outer["version"] != 1
                    or outer["backend"] != "macos_keychain_aes256gcm"):
                raise ValueError("invalid_envelope")
            nonce = base64.b64decode(outer["nonceBase64"], validate=True)
            ciphertext = base64.b64decode(outer["ciphertextBase64"], validate=True)
            if len(nonce) != 12 or len(ciphertext) < 17:
                raise ValueError("invalid_cipher_params")
            aad = canonical(identity(config)).encode("utf-8")
            try:
                raw_plain = AESGCM(_mac_master_key(create_if_missing=False)).decrypt(nonce, ciphertext, aad)
            except InvalidTag:
                clear_key_cache()
                raw_plain = AESGCM(_mac_master_key(create_if_missing=False)).decrypt(nonce, ciphertext, aad)
        else:
            raise ValueError("unsupported_platform")
        payload = json.loads(raw_plain, object_pairs_hook=unique)
        return _validate_payload(payload, config)
    except Exception:
        # Never fall back to personal DWS login or expose DPAPI/Keychain/platform payloads.
        raise AiError("企业机器人凭据未配置、已损坏或身份不匹配", "bot_credentials_unavailable", 503) from None


def write_bound_envelope(config, destination, key, secret):
    """Write create-only encrypted credentials bound to config identity."""
    if os.name != "nt" and sys.platform != "darwin":
        raise AiError("企业机器人凭据仅支持 Windows DPAPI 或 macOS 钥匙串")
    try:
        path = checked_path(destination, existing=False)
    except ValueError:
        raise AiError("企业机器人凭据路径无效", "bot_credentials_unavailable", 503) from None
    if path.exists():
        raise AiError("企业机器人凭据已存在；拒绝覆盖")
    try:
        _validate_payload({"identity": identity(config), "appKey": key, "appSecret": secret}, config)
    except ValueError:
        raise AiError("应用凭据身份核验失败", "access_denied", 403) from None
    plain = canonical({"identity": identity(config), "appKey": key, "appSecret": secret}).encode("utf-8")
    if os.name == "nt":
        protected = dpapi(plain, protect=True)
        envelope = canonical({"version": 1, "payloadDpapiBase64": base64.b64encode(protected).decode("ascii")}).encode("utf-8")
    else:
        nonce = secrets.token_bytes(12)
        aad = canonical(identity(config)).encode("utf-8")
        ciphertext = AESGCM(_mac_master_key(create_if_missing=True)).encrypt(nonce, plain, aad)
        envelope = canonical({
            "version": 1,
            "backend": "macos_keychain_aes256gcm",
            "nonceBase64": base64.b64encode(nonce).decode("ascii"),
            "ciphertextBase64": base64.b64encode(ciphertext).decode("ascii"),
        }).encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(envelope)
        stream.flush()
        os.fsync(stream.fileno())


def provision(config, destination):
    """Explicit operator-only, create-only adoption; no credential rotation or sending."""
    from . import dingtalk_provision
    if os.name != "nt" and sys.platform != "darwin":
        raise AiError("企业机器人凭据仅支持 Windows DPAPI 或 macOS 钥匙串")
    try:
        path = checked_path(destination, existing=False)
    except ValueError:
        raise AiError("企业机器人凭据路径无效", "bot_credentials_unavailable", 503) from None
    if path.exists():
        raise AiError("企业机器人凭据已存在；拒绝覆盖")
    key, secret = dingtalk_provision.credentials(config)
    write_bound_envelope(config, str(path), key, secret)
