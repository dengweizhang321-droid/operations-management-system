"""DingTalk QR login, 12-hour non-sliding staff sessions, revocation, and access events.

Raw state, nonce, session token, authorization code, and DingTalk user access token
are NEVER persisted in the database or written to logs.
"""

from __future__ import annotations

from datetime import timedelta, timezone as datetime_timezone
import hashlib
import hmac
import json
import os
import secrets
from typing import Any
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from django.db import transaction
from django.utils import timezone

from .models import AccessEvent, AppUser, LoginIdentity, LoginState, StaffSession
from .service import AccessControlError, user_state
from .store_scope import StoreScopeError, resolve_principal_stores

LOGIN_STATE_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(hours=12)
PAGE_VIEW_DEDUPE_WINDOW = timedelta(minutes=10)
ACCESS_EVENT_RETENTION_DAYS = 180
PUBLIC_DENY_MESSAGE = "没有访问权限，请联系管理员"
DINGTALK_AUTH_URL = "https://login.dingtalk.com/oauth2/auth"
DINGTALK_USER_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/userAccessToken"
DINGTALK_USER_ME_URL = "https://api.dingtalk.com/v1.0/contact/users/me"
DINGTALK_APP_TOKEN_URL = "https://oapi.dingtalk.com/gettoken"
DINGTALK_BY_UNIONID_URL = "https://oapi.dingtalk.com/topapi/user/getbyunionid"
_HTTP_OPENER = build_opener(ProxyHandler({}))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def mask_staff_id(staff_id: str) -> str:
    if not staff_id:
        return ""
    return f"****{staff_id[-4:]}" if len(staff_id) > 4 else f"****{staff_id}"


def _login_config() -> dict[str, str]:
    cfg = {
        "client_id": os.getenv("TERUISI_DINGTALK_LOGIN_APP_KEY", "").strip(),
        "client_secret": os.getenv("TERUISI_DINGTALK_LOGIN_APP_SECRET", "").strip(),
        "corp_id": os.getenv("TERUISI_DINGTALK_LOGIN_CORP_ID", "").strip(),
        "redirect_uri": os.getenv("TERUISI_DINGTALK_LOGIN_REDIRECT_URI", "").strip(),
    }
    if not all(cfg.values()):
        raise AccessControlError("登录暂时不可用", code="login_unavailable", status=503)
    return cfg


def _http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
               payload: dict[str, Any] | None = None, timeout: int = 8) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with _HTTP_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(65_536)
        parsed = json.loads(raw.decode("utf-8"))
    except (URLError, TimeoutError, OSError, ValueError) as error:
        raise AccessControlError("登录暂时不可用", code="login_unavailable", status=503) from error
    if not isinstance(parsed, dict):
        raise AccessControlError("登录暂时不可用", code="login_unavailable", status=503)
    return parsed


class DingTalkLoginClient:
    """Minimal official DingTalk OAuth/identity client (mockable in tests)."""

    def __init__(self, config: dict[str, str] | None = None) -> None:
        self.config = config or _login_config()

    def exchange_code_for_identity(self, code: str) -> dict[str, str]:
        token_resp = _http_json(
            DINGTALK_USER_TOKEN_URL,
            method="POST",
            payload={
                "clientId": self.config["client_id"],
                "clientSecret": self.config["client_secret"],
                "code": code,
                "grantType": "authorization_code",
            },
        )
        user_token = str(token_resp.get("accessToken") or "").strip()
        if not user_token:
            raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
        # Immediately discard user_token after fetching /users/me; never stored or logged.
        me = _http_json(DINGTALK_USER_ME_URL, headers={"x-acs-dingtalk-access-token": user_token})
        corp_id = str(token_resp.get("corpId") or me.get("corpId") or "").strip()
        union_id = str(me.get("unionId") or "").strip()
        if not union_id or not corp_id:
            raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)

        app_token_url = f"{DINGTALK_APP_TOKEN_URL}?{urlencode({'appkey': self.config['client_id'], 'appsecret': self.config['client_secret']})}"
        app_resp = _http_json(app_token_url)
        app_token = str(app_resp.get("access_token") or "").strip()
        if app_resp.get("errcode") not in (0, None) or not app_token:
            raise AccessControlError("登录暂时不可用", code="login_unavailable", status=503)

        by_union = _http_json(
            f"{DINGTALK_BY_UNIONID_URL}?{urlencode({'access_token': app_token})}",
            method="POST",
            payload={"unionid": union_id},
        )
        if by_union.get("errcode") != 0:
            raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
        result = by_union.get("result") or {}
        if type(result.get("contact_type")) is not int or result.get("contact_type") != 0:
            # External contact is strictly denied (strict int check avoids False == 0).
            raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
        staff_id = str(result.get("userid") or "").strip()
        if not staff_id:
            raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
        return {"corp_id": corp_id, "union_id": union_id, "staff_id": staff_id}


def record_event(*, event_type: str, user_email: str = "", display_name: str = "",
                 staff_id: str = "", reason: str = "", page: str = "",
                 store_keys: list[str] | None = None, ip: str = "",
                 dedupe_page_view: bool = False) -> AccessEvent | None:
    now = timezone.now()
    if dedupe_page_view and event_type == "page_view" and user_email and page:
        cutoff = now - PAGE_VIEW_DEDUPE_WINDOW
        exists = AccessEvent.objects.filter(
            event_type="page_view", user_email=user_email, page=page, occurred_at__gte=cutoff,
        ).exists()
        if exists:
            return None
    return AccessEvent.objects.create(
        user_email=user_email[:320],
        display_name_snapshot=display_name[:200],
        staff_id=mask_staff_id(staff_id),
        event_type=event_type[:32],
        reason=reason[:120],
        page=page[:64],
        store_keys=list(store_keys or []),
        ip=ip[:64],
        occurred_at=now,
    )


def start_login(*, source_ip: str = "", config: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = config or _login_config()
    now = timezone.now()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    expires_at = now + LOGIN_STATE_TTL
    LoginState.objects.create(
        state_hash=sha256_text(state),
        nonce_hash=sha256_text(nonce),
        source_ip=source_ip[:64],
        created_at=now,
        expires_at=expires_at,
    )
    params = urlencode({
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "client_id": cfg["client_id"],
        "scope": "openid corpid",
        "state": state,
        "prompt": "consent",
    })
    return {
        "authorizeUrl": f"{DINGTALK_AUTH_URL}?{params}",
        "nonce": nonce,
        "expiresAt": expires_at.astimezone(datetime_timezone.utc).isoformat(),
    }


def complete_login(*, code: str, state: str, nonce: str, source_ip: str = "",
                   user_agent: str = "", client: DingTalkLoginClient | None = None,
                   expected_corp_id: str | None = None) -> dict[str, Any]:
    if not code or not state or not nonce:
        record_event(event_type="login_failed", reason="missing_callback_params", ip=source_ip)
        raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
    now = timezone.now()
    state_hash = sha256_text(state)
    nonce_hash = sha256_text(nonce)
    # Mark used_at and commit BEFORE calling DingTalk external HTTP APIs.
    failure_event: dict[str, Any] | None = None
    with transaction.atomic():
        row = LoginState.objects.select_for_update().filter(state_hash=state_hash).first()
        if (
            row is None
            or row.used_at is not None
            or row.expires_at <= now
            or not hmac.compare_digest(row.nonce_hash, nonce_hash)
        ):
            failure_event = {"event_type": "login_failed", "reason": "invalid_or_replayed_state", "ip": source_ip}
        else:
            row.used_at = now
            row.save(update_fields=["used_at"])
    if failure_event is not None:
        record_event(**failure_event)
        raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)

    dt_client = client or DingTalkLoginClient()
    corp_expected = expected_corp_id if expected_corp_id is not None else dt_client.config["corp_id"]
    try:
        identity_info = dt_client.exchange_code_for_identity(code)
    except AccessControlError as error:
        if error.status >= 500:
            record_event(event_type="login_failed", reason="dingtalk_unavailable", ip=source_ip)
        else:
            record_event(event_type="login_failed", reason="dingtalk_identity_rejected", ip=source_ip)
        raise

    corp_id = identity_info["corp_id"]
    union_id = identity_info["union_id"]
    staff_id = identity_info["staff_id"]
    if corp_id != corp_expected:
        record_event(event_type="login_failed", staff_id=staff_id, reason="corp_mismatch", ip=source_ip)
        raise AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)

    deny_error: AccessControlError | None = None
    session_result: dict[str, Any] | None = None
    with transaction.atomic():
        binding = (
            LoginIdentity.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(provider="dingtalk", corp_id=corp_id, staff_id=staff_id)
            .first()
        )
        if binding is None or binding.status != "active":
            failure_event = {"event_type": "login_failed", "staff_id": staff_id, "reason": "unbound_or_disabled_identity", "ip": source_ip}
            deny_error = AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
        else:
            user = binding.user
            stores = user.scope.get("stores") if isinstance(user.scope, dict) else None
            if user.status != "active":
                failure_event = {"event_type": "login_failed", "user_email": user.email, "display_name": user.display_name,
                                 "staff_id": staff_id, "reason": "user_disabled", "ip": source_ip}
                deny_error = AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
            # First-edition staff entry only allows store-bound viewers; admins cannot log in here.
            elif user.role_id != "viewer" or not isinstance(stores, list) or not stores:
                failure_event = {"event_type": "login_failed", "user_email": user.email, "display_name": user.display_name,
                                 "staff_id": staff_id, "reason": "not_store_viewer", "ip": source_ip}
                deny_error = AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
            elif binding.union_id and binding.union_id != union_id:
                failure_event = {"event_type": "login_failed", "user_email": user.email, "display_name": user.display_name,
                                 "staff_id": staff_id, "reason": "union_id_mismatch", "ip": source_ip}
                deny_error = AccessControlError(PUBLIC_DENY_MESSAGE, code="access_denied", status=403)
            else:
                if not binding.union_id:
                    binding.union_id = union_id
                    binding.updated_at = now
                    binding.save(update_fields=["union_id", "updated_at"])
                try:
                    resolve_principal_stores(stores)
                except StoreScopeError:
                    failure_event = {"event_type": "login_failed", "user_email": user.email, "display_name": user.display_name,
                                     "staff_id": staff_id, "store_keys": stores, "reason": "all_stores_disabled", "ip": source_ip}
                    deny_error = AccessControlError("你负责的店已停用，请联系管理员", code="access_denied", status=403)
                else:
                    raw_token = secrets.token_urlsafe(32)
                    expires_at = now + SESSION_TTL
                    StaffSession.objects.create(
                        token_hash=sha256_text(raw_token),
                        user=user,
                        user_version=user.version,
                        created_at=now,
                        expires_at=expires_at,
                        ip=source_ip[:64],
                        user_agent=(user_agent or "")[:300],
                    )
                    record_event(
                        event_type="login_ok", user_email=user.email, display_name=user.display_name,
                        staff_id=staff_id, store_keys=stores, ip=source_ip,
                    )
                    session_result = {
                        "sessionToken": raw_token,
                        "expiresAt": expires_at.astimezone(datetime_timezone.utc).isoformat(),
                        "user": user_state(user),
                    }
    if deny_error is not None:
        if failure_event is not None:
            record_event(**failure_event)
        raise deny_error
    assert session_result is not None
    return session_result


def resolve_session(raw_token: str) -> dict[str, Any]:
    if not raw_token or len(raw_token) > 256:
        raise AccessControlError("请先使用钉钉扫码登录", code="authentication_required", status=401)
    now = timezone.now()
    session = (
        StaffSession.objects.select_related("user", "user__staff_profile")
        .filter(token_hash=sha256_text(raw_token))
        .first()
    )
    if (
        session is None
        or session.revoked_at is not None
        or session.expires_at <= now
    ):
        raise AccessControlError("登录已失效，请重新扫码登录", code="authentication_required", status=401)
    user = session.user
    if user.status != "active" or user.version != session.user_version:
        raise AccessControlError("登录已失效，请重新扫码登录", code="authentication_required", status=401)
    stores = user.scope.get("stores") if isinstance(user.scope, dict) else None
    if user.role_id != "viewer" or not isinstance(stores, list) or not stores:
        raise AccessControlError("登录已失效，请重新扫码登录", code="authentication_required", status=401)
    return {
        "user": user_state(user),
        "expiresAt": session.expires_at.astimezone(datetime_timezone.utc).isoformat(),
    }


def revoke_session(raw_token: str, *, reason: str = "logout", ip: str = "") -> bool:
    if not raw_token:
        return False
    now = timezone.now()
    session = StaffSession.objects.select_related("user").filter(
        token_hash=sha256_text(raw_token), revoked_at__isnull=True,
    ).first()
    if session is None:
        return False
    session.revoked_at = now
    session.revoke_reason = reason[:64]
    session.save(update_fields=["revoked_at", "revoke_reason"])
    record_event(
        event_type="logout" if reason == "logout" else "session_revoked",
        user_email=session.user.email,
        display_name=session.user.display_name,
        reason=reason,
        ip=ip,
    )
    return True


def revoke_all_user_sessions(email: str, *, reason: str = "admin_revoke", record: bool = True) -> int:
    now = timezone.now()
    count = StaffSession.objects.filter(user_id=email, revoked_at__isnull=True).update(
        revoked_at=now, revoke_reason=reason[:64],
    )
    if record and count:
        user = AppUser.objects.filter(email=email).first()
        record_event(
            event_type="session_revoked",
            user_email=email,
            display_name=user.display_name if user else "",
            reason=reason,
        )
    return count


def list_access_events(*, page: int, page_size: int, user_email: str = "", event_type: str = "") -> dict[str, Any]:
    rows = AccessEvent.objects.order_by("-occurred_at", "-id")
    if user_email:
        rows = rows.filter(user_email=user_email.strip().lower())
    if event_type:
        rows = rows.filter(event_type=event_type.strip())
    total = rows.count()
    offset = (page - 1) * page_size
    items = [
        {
            "id": row.id,
            "userEmail": row.user_email,
            "displayName": row.display_name_snapshot,
            "staffIdMasked": row.staff_id,
            "eventType": row.event_type,
            "reason": row.reason,
            "page": row.page,
            "storeKeys": row.store_keys,
            "ip": row.ip,
            "occurredAt": row.occurred_at.astimezone(datetime_timezone.utc).isoformat(),
        }
        for row in rows[offset:offset + page_size]
    ]
    return {
        "items": items, "page": page, "pageSize": page_size, "total": total,
        "returned": len(items), "truncated": offset + len(items) < total,
    }


def purge_old_access_events(days: int = ACCESS_EVENT_RETENTION_DAYS) -> int:
    cutoff = timezone.now() - timedelta(days=days)
    deleted, _ = AccessEvent.objects.filter(occurred_at__lt=cutoff).delete()
    return deleted
