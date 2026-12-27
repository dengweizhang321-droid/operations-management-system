"""Verification of the edge-authenticated principal envelope.

The edge and Django share only an internal HMAC secret. User-controlled role or
scope headers are ignored unless the complete request envelope verifies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any

from django.http import HttpRequest


ROLES = {"viewer", "analyst", "operator", "admin"}
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
HEX_64_RE = re.compile(r"^[a-f0-9]{64}$")
STORE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# The only key name besides the default one: the separate staff entry.
STAFF_KEY_NAME = "staff"


class PrincipalEnvelopeError(Exception):
    def __init__(self, message: str, *, status: int = 401, code: str = "authentication_required") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Principal:
    email: str
    display_name: str
    role: str
    scope: dict[str, list[str]] | None
    # Only meaningful for store-bound accounts; every other account keeps the defaults.
    pages: tuple[str, ...] = ()
    can_view_cost: bool = True

    @property
    def store_keys(self) -> tuple[str, ...]:
        return tuple(self.scope.get("stores", ())) if self.scope else ()


def principal_claims(principal: Principal) -> dict[str, Any]:
    """Envelope body for forwarding one identity to another Django service."""
    claims: dict[str, Any] = {
        "email": principal.email,
        "displayName": principal.display_name,
        "role": principal.role,
        "scope": principal.scope,
    }
    if principal.store_keys:
        claims["pages"] = list(principal.pages)
        claims["canViewCost"] = principal.can_view_cost
    return claims


def _required_header(request: HttpRequest, name: str) -> str:
    value = request.headers.get(name, "").strip()
    if not value:
        raise PrincipalEnvelopeError("缺少内部身份签名")
    return value


def _decode_principal(encoded: str) -> Principal:
    if len(encoded) > 16_384:
        raise PrincipalEnvelopeError("身份信封超出安全上限")
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        value: Any = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PrincipalEnvelopeError("身份信封格式无效") from error
    if not isinstance(value, dict):
        raise PrincipalEnvelopeError("身份信封格式无效")
    email = value.get("email")
    display_name = value.get("displayName")
    role = value.get("role")
    if "scope" not in value:
        raise PrincipalEnvelopeError("身份数据范围缺失", status=403, code="access_denied")
    scope = value.get("scope")
    if not isinstance(email, str) or not email.strip() or len(email) > 320:
        raise PrincipalEnvelopeError("身份邮箱无效")
    if not isinstance(display_name, str) or len(display_name) > 200:
        raise PrincipalEnvelopeError("身份名称无效")
    if role not in ROLES:
        raise PrincipalEnvelopeError("身份角色无效", status=403, code="access_denied")
    pages: tuple[str, ...] = ()
    can_view_cost = True
    if scope is not None:
        dimensions = {"warehouses", "channels", "platforms"}
        if not isinstance(scope, dict) or set(scope) not in (dimensions, dimensions | {"stores"}):
            raise PrincipalEnvelopeError("身份数据范围无效", status=403, code="access_denied")
        normalized: dict[str, list[str]] = {}
        for key in ("warehouses", "channels", "platforms"):
            items = scope.get(key)
            if not isinstance(items, list) or len(items) > 500:
                raise PrincipalEnvelopeError("身份数据范围无效", status=403, code="access_denied")
            if any(not isinstance(item, str) or not item.strip() or len(item) > 100 for item in items):
                raise PrincipalEnvelopeError("身份数据范围无效", status=403, code="access_denied")
            normalized[key] = list(dict.fromkeys(item.strip() for item in items))
        if "stores" in scope:
            stores = scope["stores"]
            if (
                role != "viewer" or any(normalized.values())
                or not isinstance(stores, list) or not 1 <= len(stores) <= 50
                or any(not isinstance(item, str) or not STORE_KEY_RE.fullmatch(item) for item in stores)
            ):
                raise PrincipalEnvelopeError("身份数据范围无效", status=403, code="access_denied")
            # Fixed canonical 4-key order so actor_fence never drifts on key order.
            normalized = {
                "channels": [],
                "platforms": [],
                "stores": list(dict.fromkeys(stores)),
                "warehouses": [],
            }
            # A missing grant means none, never all.
            granted = value.get("pages")
            pages = tuple(item for item in granted if isinstance(item, str)) if isinstance(granted, list) else ()
            can_view_cost = value.get("canViewCost") is True
        scope = normalized
    return Principal(
        email=email.strip(), display_name=display_name, role=role, scope=scope,
        pages=pages, can_view_cost=can_view_cost,
    )


def _signing_secret(request: HttpRequest) -> tuple[str, bool]:
    """Return the key the request claims to be signed with, and whether it is the staff key."""
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise PrincipalEnvelopeError("Django 内部签名密钥未安全配置", status=503, code="service_unavailable")
    key_name = request.headers.get("X-Teruisi-Key")
    if key_name is None:
        return secret, False
    if key_name != STAFF_KEY_NAME:
        raise PrincipalEnvelopeError("内部身份签名无效")
    staff_secret = os.getenv("TERUISI_DJANGO_STAFF_SECRET", "")
    if len(staff_secret.encode("utf-8")) < 32 or staff_secret == secret:
        raise PrincipalEnvelopeError("员工入口签名未启用", status=503, code="service_unavailable")
    return staff_secret, True


def _require_store_page(principal: Principal, store_page: str | tuple[str, ...] | None) -> None:
    """Store-bound accounts reach only endpoints that name one of their granted pages."""
    if store_page is None:
        raise PrincipalEnvelopeError("当前账号只能访问已开放的本店页面", status=403, code="access_denied")
    allowed = (store_page,) if isinstance(store_page, str) else tuple(store_page)
    if not any(page in principal.pages for page in allowed):
        raise PrincipalEnvelopeError("当前账号只能访问已开放的本店页面", status=403, code="access_denied")
    # Imported here: the mapping reaches netshop, which imports this module.
    from access_control.store_scope import StoreScopeError, resolve_principal_stores

    try:
        resolve_principal_stores(principal.store_keys)
    except StoreScopeError as error:
        raise PrincipalEnvelopeError(str(error), status=403, code="access_denied") from error


def verify_principal(request: HttpRequest, *, store_page: str | tuple[str, ...] | None = None) -> Principal:
    """Verify the signed identity.

    ``store_page`` is how an endpoint opens itself to store-bound accounts; such an
    endpoint must also limit its own queries to the stores returned by
    ``resolve_principal_stores(principal.store_keys)``. ``store_keys`` itself is
    the binding and still lists stores disabled since. Without ``store_page`` every
    store-bound account is refused.
    """
    secret, staff = _signing_secret(request)
    principal_b64 = _required_header(request, "X-Teruisi-Principal")
    timestamp_text = _required_header(request, "X-Teruisi-Timestamp")
    request_id = _required_header(request, "X-Teruisi-Request-Id")
    body_digest = _required_header(request, "X-Teruisi-Content-SHA256").lower()
    signature = _required_header(request, "X-Teruisi-Signature")
    if not REQUEST_ID_RE.fullmatch(request_id):
        raise PrincipalEnvelopeError("请求标识无效")
    if not HEX_64_RE.fullmatch(body_digest):
        raise PrincipalEnvelopeError("请求摘要无效")
    try:
        timestamp = int(timestamp_text)
    except ValueError as error:
        raise PrincipalEnvelopeError("签名时间无效") from error
    try:
        configured_maximum_age = int(os.getenv("TERUISI_DJANGO_SIGNATURE_MAX_AGE_SECONDS", "60"))
    except ValueError as error:
        raise PrincipalEnvelopeError(
            "Django 内部签名时限配置无效", status=503, code="service_unavailable"
        ) from error
    maximum_age = max(1, min(300, configured_maximum_age))
    if abs(int(time.time()) - timestamp) > maximum_age:
        raise PrincipalEnvelopeError("内部身份签名已过期")
    actual_body_digest = hashlib.sha256(request.body).hexdigest()
    if not hmac.compare_digest(actual_body_digest, body_digest):
        raise PrincipalEnvelopeError("请求正文摘要不匹配")
    canonical = "\n".join(
        [
            "v1",
            timestamp_text,
            request_id,
            request.method.upper(),
            request.path,
            request.META.get("QUERY_STRING", ""),
            body_digest,
            principal_b64,
        ]
    )
    expected = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    supplied = signature[3:].lower() if signature.startswith("v1=") else ""
    if not HEX_64_RE.fullmatch(supplied) or not hmac.compare_digest(expected, supplied):
        raise PrincipalEnvelopeError("内部身份签名无效")
    principal = _decode_principal(principal_b64)
    if staff and (principal.role != "viewer" or not principal.store_keys):
        raise PrincipalEnvelopeError("员工入口只接受本店只读身份", status=403, code="access_denied")
    if principal.store_keys:
        _require_store_page(principal, store_page)
    return principal


def verify_service_signature(request: HttpRequest) -> bool:
    """Verify HMAC signature only (no identity claims) for pre-auth login/session endpoints.

    Returns True when signed with the separate staff-entry key, False with the main key.
    """
    secret, staff = _signing_secret(request)
    principal_b64 = request.headers.get("X-Teruisi-Principal", "").strip()
    timestamp_text = _required_header(request, "X-Teruisi-Timestamp")
    request_id = _required_header(request, "X-Teruisi-Request-Id")
    body_digest = _required_header(request, "X-Teruisi-Content-SHA256").lower()
    signature = _required_header(request, "X-Teruisi-Signature")
    if not REQUEST_ID_RE.fullmatch(request_id) or not HEX_64_RE.fullmatch(body_digest):
        raise PrincipalEnvelopeError("内部请求标识或摘要无效")
    try:
        timestamp = int(timestamp_text)
    except ValueError as error:
        raise PrincipalEnvelopeError("签名时间无效") from error
    try:
        configured_maximum_age = int(os.getenv("TERUISI_DJANGO_SIGNATURE_MAX_AGE_SECONDS", "60"))
    except ValueError as error:
        raise PrincipalEnvelopeError(
            "Django 内部签名时限配置无效", status=503, code="service_unavailable"
        ) from error
    maximum_age = max(1, min(300, configured_maximum_age))
    if abs(int(time.time()) - timestamp) > maximum_age:
        raise PrincipalEnvelopeError("内部身份签名已过期")
    actual_body_digest = hashlib.sha256(request.body).hexdigest()
    if not hmac.compare_digest(actual_body_digest, body_digest):
        raise PrincipalEnvelopeError("请求正文摘要不匹配")
    canonical = "\n".join(
        [
            "v1",
            timestamp_text,
            request_id,
            request.method.upper(),
            request.path,
            request.META.get("QUERY_STRING", ""),
            body_digest,
            principal_b64,
        ]
    )
    expected = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    supplied = signature[3:].lower() if signature.startswith("v1=") else ""
    if not HEX_64_RE.fullmatch(supplied) or not hmac.compare_digest(expected, supplied):
        raise PrincipalEnvelopeError("内部身份签名无效")
    return staff
