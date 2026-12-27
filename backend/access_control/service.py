from __future__ import annotations

from datetime import datetime, timezone as datetime_timezone
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import os

from .models import (
    AccessControlDataRevision,
    AccessControlWriteAuthority,
    AccessRole,
    AppUser,
    LoginIdentity,
    PermissionAuditEvent,
    StaffProfile,
    StaffSession,
)
from .page_catalog import JOB_LABELS, NO_COST_JOBS, STORE_PAGES
from .policy import (
    HEX_64_RE,
    ROLE_CATALOG,
    ROLE_CODES,
    USER_STATUSES,
    PolicyError,
    normalize_display_name,
    normalize_email,
    normalize_scope,
    scope_covers,
    sha256_json,
)
from .store_scope import StoreScopeError, resolve_store


BOOTSTRAP_ADMIN_EMAIL = "dengweizhang321@gmail.com"
ZERO_DIGEST = "0" * 64
PROFILE_FIELDS = ("jobLabel", "pages", "canViewCost")
IDENTITY_FIELDS = ("dingtalkCorpId", "dingtalkStaffId", "botEnabled")
BOT_ALLOWED_ROLES = ("analyst", "operator", "admin")
EMPTY_SCOPE = {"warehouses": [], "channels": [], "platforms": []}


class AccessControlError(Exception):
    def __init__(self, message: str, *, code: str = "invalid_request", status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def user_state(user: AppUser) -> dict[str, Any]:
    if user.role_id not in ROLE_CODES or user.status not in USER_STATUSES:
        raise AccessControlError("权限用户状态与固定契约不一致", code="service_unavailable", status=503)
    try:
        scope = normalize_scope(user.scope)
    except PolicyError as error:
        raise AccessControlError("权限用户数据范围与固定契约不一致", code="service_unavailable", status=503) from error
    return {
        "email": user.email,
        "displayName": user.display_name,
        "role": user.role_id,
        "status": user.status,
        "scope": scope,
        "version": user.version,
        "createdAt": user.created_at.astimezone(datetime_timezone.utc).isoformat(),
        "updatedAt": user.updated_at.astimezone(datetime_timezone.utc).isoformat(),
        # Only store-bound accounts carry grants; other records stay as before.
        **(_profile_state(user) if _is_store_scope(scope) else {}),
        **_identity_state(user),
    }


def _identity_state(user: AppUser) -> dict[str, Any]:
    identity = LoginIdentity.objects.filter(user_id=user.email).first()
    if identity is None:
        return {}
    return {
        "dingtalkCorpId": identity.corp_id,
        "dingtalkStaffId": identity.staff_id,
        "botEnabled": identity.bot_enabled is True,
        "dingtalkLinked": True,
    }


def _requested_identity(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if "dingtalkCorpId" in payload:
        corp_id = payload["dingtalkCorpId"]
        if not isinstance(corp_id, str) or len(corp_id.strip()) > 128:
            raise AccessControlError("钉钉组织 ID 无效")
        result["dingtalkCorpId"] = corp_id.strip()
    if "dingtalkStaffId" in payload:
        staff_id = payload["dingtalkStaffId"]
        if not isinstance(staff_id, str) or len(staff_id.strip()) > 128:
            raise AccessControlError("钉钉工号无效")
        result["dingtalkStaffId"] = staff_id.strip()
    if "botEnabled" in payload:
        if not isinstance(payload["botEnabled"], bool):
            raise AccessControlError("钉钉机器人开关只能是开或关")
        result["botEnabled"] = payload["botEnabled"]
    return result


def _validate_and_merge_identity(values: dict[str, Any], user_email: str, existing: LoginIdentity | None) -> dict[str, Any] | None:
    req = values.get("identity") or {}
    if not req and existing is None:
        return None
    staff_id = req["dingtalkStaffId"] if "dingtalkStaffId" in req else (existing.staff_id if existing else "")
    corp_id = req["dingtalkCorpId"] if "dingtalkCorpId" in req else (existing.corp_id if existing else os.getenv("TERUISI_DINGTALK_LOGIN_CORP_ID", "").strip())
    bot_enabled = req["botEnabled"] if "botEnabled" in req else (existing.bot_enabled if existing else False)
    if bot_enabled:
        if values["role"] not in BOT_ALLOWED_ROLES or _is_store_scope(values["scope"]):
            if existing and existing.bot_enabled and "botEnabled" not in req:
                raise AccessControlError("请先关闭钉钉机器人开关，再降为查看者或绑定店铺")
            raise AccessControlError("查看者或店铺账号不能开启钉钉机器人")
        if not staff_id:
            raise AccessControlError("开启钉钉机器人前必须先填写钉钉工号")
    if not staff_id:
        return None
    if not corp_id:
        raise AccessControlError("绑定钉钉工号时必须配置组织 ID（corpId）")
    clash = LoginIdentity.objects.filter(corp_id=corp_id, staff_id=staff_id).exclude(user_id=user_email).exists()
    if clash:
        raise AccessControlError("这个钉钉工号已经绑定了其他账号", code="conflict", status=409)
    return {"corp_id": corp_id, "staff_id": staff_id, "bot_enabled": bot_enabled}


def _save_identity(user_email: str, merged: dict[str, Any] | None, *, explicit_clear: bool, actor_email: str, now: datetime) -> None:
    if merged is None:
        if explicit_clear:
            LoginIdentity.objects.filter(user_id=user_email).delete()
        return
    existing = LoginIdentity.objects.filter(user_id=user_email).first()
    if existing is None:
        LoginIdentity.objects.create(
            user_id=user_email, provider="dingtalk", corp_id=merged["corp_id"],
            staff_id=merged["staff_id"], bot_enabled=merged["bot_enabled"],
            status="active", updated_at=now, updated_by=actor_email,
        )
    else:
        changed_person = existing.corp_id != merged["corp_id"] or existing.staff_id != merged["staff_id"]
        existing.corp_id = merged["corp_id"]
        existing.staff_id = merged["staff_id"]
        existing.bot_enabled = merged["bot_enabled"]
        existing.status = "active"
        if changed_person:
            existing.union_id = None
        existing.updated_at = now
        existing.updated_by = actor_email
        existing.save()


def _is_store_scope(scope: dict[str, list[str]] | None) -> bool:
    return scope is not None and "stores" in scope


def _profile_state(user: AppUser) -> dict[str, Any]:
    # ``resolve_user`` joins the grants into the statement that read the account.
    # Every other caller reads them fresh, leaving nothing cached on the object,
    # so a state taken after a save never shows the grants from before it.
    if AppUser.staff_profile.is_cached(user):
        profile = getattr(user, "staff_profile", None)
    else:
        profile = StaffProfile.objects.filter(user_id=user.email).first()
    if profile is None:
        return {"jobLabel": "", "pages": [], "canViewCost": False}
    return {
        "jobLabel": profile.job_label,
        "pages": [page for page in STORE_PAGES if page in profile.pages],
        "canViewCost": profile.can_view_cost is True,
    }


def _requested_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """Validated grant fields that the request actually carries."""
    result: dict[str, Any] = {}
    if "jobLabel" in payload:
        if payload["jobLabel"] not in ("", *JOB_LABELS):
            raise AccessControlError("岗位只能是店长、推广、客服或留空")
        result["jobLabel"] = payload["jobLabel"]
    if "pages" in payload:
        pages = payload["pages"]
        if not isinstance(pages, list) or any(page not in STORE_PAGES for page in pages):
            raise AccessControlError("页面编号不在可授权的页面目录里")
        result["pages"] = [page for page in STORE_PAGES if page in pages]
    if "canViewCost" in payload:
        if not isinstance(payload["canViewCost"], bool):
            raise AccessControlError("成本权限只能是开或关")
        result["canViewCost"] = payload["canViewCost"]
    return result


def _check_store_binding(values: dict[str, Any], already_bound: list[str]) -> None:
    scope = values["scope"]
    if not _is_store_scope(scope):
        if values["profile"]:
            raise AccessControlError("岗位、页面和成本权限只用于绑定了店铺的账号")
        return
    if values["role"] != "viewer":
        raise AccessControlError("绑定店铺的账号只能是查看者")
    try:
        # Stores bound earlier stay, so an account whose store was since disabled can still be edited.
        for store_key in scope["stores"]:
            if store_key not in already_bound:
                resolve_store(store_key)
    except StoreScopeError as error:
        raise AccessControlError(str(error)) from error


def _apply_store_binding_rule(current: dict[str, list[str]] | None, values: dict[str, Any]) -> None:
    """A store binding ends only when a request says so, and never into no limit."""
    requested = values["scope"]
    if values["unbind_stores"]:
        if not _is_store_scope(current):
            raise AccessControlError("这个账号没有绑定店铺，无需解除")
        if _is_store_scope(requested):
            raise AccessControlError("解除店铺绑定时不能同时填写店铺")
        if values["status"] != "disabled":
            raise AccessControlError("解除店铺绑定时必须同时停用账号")
        if requested is None:
            raise AccessControlError("解除店铺绑定时不能改成不限制")
    elif _is_store_scope(current) and not _is_store_scope(requested):
        # The existing management page knows only the three older dimensions and
        # sends them empty for a store account: keep the binding.
        if requested != EMPTY_SCOPE:
            raise AccessControlError("这个账号绑定了店铺，不能直接改成其他范围。要改范围，须在停用账号的同时解除店铺绑定")
        values["scope"] = current


def _grants_after(values: dict[str, Any], before: dict[str, Any]) -> dict[str, Any] | None:
    """What the grants will be once this request is saved; None when none are stored."""
    empty = {"jobLabel": "", "pages": [], "canViewCost": False}
    if _is_store_scope(values["scope"]):
        grants = {key: before.get(key, default) for key, default in empty.items()}
        grants.update(values["profile"])
        # Judged on the result, so changing only the job cannot leave cost switched on.
        if grants["jobLabel"] in NO_COST_JOBS and grants["canViewCost"]:
            raise AccessControlError("推广和客服不能看成本")
        return grants
    # Unbound: a later binding starts again from nothing.
    return empty if _is_store_scope(before.get("scope")) else None


def _save_profile(email: str, grants: dict[str, Any] | None, *, actor_email: str, now: Any) -> None:
    if grants is None:
        return
    StaffProfile.objects.update_or_create(user_id=email, defaults={
        "job_label": grants["jobLabel"], "pages": grants["pages"],
        "can_view_cost": grants["canViewCost"], "updated_at": now, "updated_by": actor_email,
    })


def role_state(role: AccessRole) -> dict[str, Any]:
    return {
        "code": role.code,
        "label": role.label,
        "description": role.description,
        "rank": role.rank,
        "permissions": role.permissions,
        "version": role.version,
    }


def audit_state(event: PermissionAuditEvent) -> dict[str, Any]:
    return {
        "sequence": event.sequence,
        "eventId": str(event.event_id),
        "requestId": event.request_id,
        "actorEmail": event.actor_email,
        "actorRole": event.actor_role,
        "targetEmail": event.target_email,
        "action": event.action,
        "before": event.before_state,
        "after": event.after_state,
        "reason": event.reason,
        "source": event.source,
        "occurredAt": event.occurred_at.isoformat(),
    }


def domain_snapshot() -> list[dict[str, Any]]:
    return [user_state(row) for row in AppUser.objects.order_by("email")]


def current_revision() -> AccessControlDataRevision:
    revision = AccessControlDataRevision.objects.filter(domain="access-control").first()
    if revision is None or revision.revision < 1 or not HEX_64_RE.fullmatch(revision.source_digest):
        raise AccessControlError("权限数据版本不可用", code="service_unavailable", status=503)
    return revision


def revision_header() -> str:
    row = current_revision()
    return f"{row.revision}:{row.source_digest[:12]}"


def _bump_revision() -> AccessControlDataRevision:
    digest = sha256_json(domain_snapshot())
    revision = AccessControlDataRevision.objects.select_for_update().get(domain="access-control")
    revision.revision += 1
    revision.source_digest = digest
    revision.save(update_fields=["revision", "source_digest", "updated_at"])
    return revision


def resolve_user(email_input: object) -> AppUser:
    try:
        email = normalize_email(email_input)
    except PolicyError as error:
        raise AccessControlError(str(error)) from error
    user = AppUser.objects.select_related("role").filter(email=email).first()
    if user is not None and isinstance(user.scope, dict) and "stores" in user.scope:
        # Read again with the grants in one statement: two reads could pair the old
        # stores with the new grants when a rebinding lands between them. Other
        # accounts never touch the grants table.
        user = AppUser.objects.select_related("role", "staff_profile").filter(email=email).first()
    if user is None or user.status != "active" or user.role_id not in ROLE_CODES:
        raise AccessControlError("当前账号未获得智能管理系统访问权限", code="access_denied", status=403)
    user_state(user)
    return user


def resolve_background_user(email_input: object, scope_input: object) -> dict[str, Any]:
    user = resolve_user(email_input)
    if user.role_id not in {"analyst", "operator", "admin"}:
        raise AccessControlError("任务发起账号已停用或不再具备 Agent 执行角色", code="access_denied", status=403)
    snapshot = normalize_scope(scope_input)
    current = normalize_scope(user.scope)
    if not scope_covers(current, snapshot):
        raise AccessControlError("任务发起账号的当前数据范围不再覆盖创建快照", code="access_denied", status=403)
    result = user_state(user)
    result["scope"] = snapshot
    return result


def list_roles() -> list[dict[str, Any]]:
    roles = list(AccessRole.objects.order_by("rank"))
    if [role.code for role in roles] != list(ROLE_CATALOG):
        raise AccessControlError("角色目录与固定权限契约不一致", code="service_unavailable", status=503)
    for role in roles:
        expected = ROLE_CATALOG[role.code]
        if role.permissions != expected["permissions"] or role.rank != expected["rank"]:
            raise AccessControlError("角色目录与固定权限契约不一致", code="service_unavailable", status=503)
    return [role_state(role) for role in roles]


def list_users(*, page: int, page_size: int, query: str = "", status: str = "", role: str = "") -> dict[str, Any]:
    rows = AppUser.objects.select_related("role").order_by("email")
    if query:
        rows = rows.filter(Q(email__icontains=query) | Q(display_name__icontains=query))
    if status:
        if status not in USER_STATUSES:
            raise AccessControlError("用户状态筛选无效")
        rows = rows.filter(status=status)
    if role:
        if role not in ROLE_CODES:
            raise AccessControlError("角色筛选无效")
        rows = rows.filter(role_id=role)
    total = rows.count()
    offset = (page - 1) * page_size
    items = [user_state(row) for row in rows[offset:offset + page_size]]
    return {"items": items, "page": page, "pageSize": page_size, "total": total, "returned": len(items), "truncated": offset + len(items) < total}


def list_audits(*, page: int, page_size: int, target_email: str = "", action: str = "") -> dict[str, Any]:
    rows = PermissionAuditEvent.objects.order_by("-sequence")
    if target_email:
        try:
            rows = rows.filter(target_email=normalize_email(target_email))
        except PolicyError as error:
            raise AccessControlError(str(error)) from error
    if action:
        if len(action) > 64 or not action.replace("_", "").isalnum():
            raise AccessControlError("审计动作筛选无效")
        rows = rows.filter(action=action)
    total = rows.count()
    offset = (page - 1) * page_size
    items = [audit_state(row) for row in rows[offset:offset + page_size]]
    return {"items": items, "page": page, "pageSize": page_size, "total": total, "returned": len(items), "truncated": offset + len(items) < total}


def _validated_mutation(payload: dict[str, Any], *, creating: bool) -> dict[str, Any]:
    allowed = {"email", "displayName", "role", "status", "scope", "expectedVersion", "reason", *PROFILE_FIELDS, *IDENTITY_FIELDS}
    if not creating:
        allowed.add("unbindStores")
    if set(payload) - allowed:
        raise AccessControlError("用户权限请求包含未知字段")
    # A missing range must never read as null, which means unrestricted.
    if "scope" not in payload:
        raise AccessControlError("必须明确填写数据范围（scope）；只有明确传 null 才表示不限范围")
    if not isinstance(payload.get("unbindStores", False), bool):
        raise AccessControlError("unbindStores 只能是 true 或 false")
    try:
        result = {
            "email": normalize_email(payload.get("email")),
            "display_name": normalize_display_name(payload.get("displayName")),
            "role": payload.get("role") if isinstance(payload.get("role"), str) else "",
            "status": payload.get("status") if isinstance(payload.get("status"), str) else "",
            "scope": normalize_scope(payload["scope"]),
            "reason": payload.get("reason", "").strip() if isinstance(payload.get("reason", ""), str) else "",
            "profile": _requested_profile(payload),
            "identity": _requested_identity(payload),
            "unbind_stores": payload.get("unbindStores", False),
        }
    except PolicyError as error:
        raise AccessControlError(str(error)) from error
    if result["role"] not in ROLE_CODES:
        raise AccessControlError("用户角色无效")
    if result["email"] == "local-admin@teruisi.local":
        raise AccessControlError("本地直连身份为保留的边缘操作者，不能登记为登录账号")
    if result["status"] not in USER_STATUSES:
        raise AccessControlError("用户状态无效")
    if not result["reason"] or len(result["reason"]) > 200:
        raise AccessControlError("权限变更必须填写 1 到 200 个字符的原因")
    if not creating:
        expected = payload.get("expectedVersion")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
            raise AccessControlError("expectedVersion 无效")
        result["expected_version"] = expected
    return result


def _assert_admin_invariant(target_email: str, role: str, status: str, scope: object) -> None:
    if target_email == BOOTSTRAP_ADMIN_EMAIL and (role != "admin" or status != "active" or scope is not None):
        raise AccessControlError("系统引导管理员必须保持启用、管理员角色和无限制数据范围", code="conflict", status=409)
    if role == "admin" and status == "active" and scope is None:
        return
    remaining = AppUser.objects.filter(role_id="admin", status="active", scope__isnull=True).exclude(email=target_email).exists()
    if not remaining:
        raise AccessControlError("必须至少保留一个启用且数据范围不受限的管理员", code="conflict", status=409)


def create_user(payload: dict[str, Any], *, actor_email: str, actor_role: str, request_id: str) -> dict[str, Any]:
    values = _validated_mutation(payload, creating=True)
    _check_store_binding(values, [])
    with transaction.atomic():
        AccessControlDataRevision.objects.select_for_update().get(domain="access-control")
        if AppUser.objects.filter(email=values["email"]).exists():
            raise AccessControlError("用户已存在", code="conflict", status=409)
        grants = _grants_after(values, {})
        merged_identity = _validate_and_merge_identity(values, values["email"], None)
        now = timezone.now()
        user = AppUser.objects.create(
            email=values["email"], display_name=values["display_name"], role_id=values["role"],
            status=values["status"], scope=values["scope"], created_at=now, updated_at=now,
        )
        _save_profile(user.email, grants, actor_email=actor_email, now=now)
        _save_identity(user.email, merged_identity, explicit_clear=False, actor_email=actor_email, now=now)
        after = user_state(user)
        PermissionAuditEvent.objects.create(
            request_id=request_id, actor_email=actor_email, actor_role=actor_role,
            target_email=user.email, action="user_created", before_state=None, after_state=after,
            before_digest=ZERO_DIGEST, after_digest=sha256_json(after), reason=values["reason"],
            occurred_at=now,
        )
        revision = _bump_revision()
        return {"ok": True, "user": after, "revision": f"{revision.revision}:{revision.source_digest[:12]}"}


def update_user(target_email: str, payload: dict[str, Any], *, actor_email: str, actor_role: str, request_id: str) -> dict[str, Any]:
    values = _validated_mutation({**payload, "email": target_email}, creating=False)
    with transaction.atomic():
        AccessControlDataRevision.objects.select_for_update().get(domain="access-control")
        user = AppUser.objects.select_for_update(of=("self",)).select_related("role").filter(email=values["email"]).first()
        if user is None:
            raise AccessControlError("用户不存在", code="not_found", status=404)
        if user.version != values["expected_version"]:
            raise AccessControlError("用户权限已被其他管理员修改，请刷新后重试", code="version_conflict", status=409)
        before = user_state(user)
        _apply_store_binding_rule(before["scope"], values)
        _check_store_binding(values, before["scope"]["stores"] if _is_store_scope(before["scope"]) else [])
        _assert_admin_invariant(user.email, values["role"], values["status"], values["scope"])
        grants = _grants_after(values, before)
        existing_identity = LoginIdentity.objects.filter(user_id=user.email).first()
        merged_identity = _validate_and_merge_identity(values, user.email, existing_identity)
        identity_changed = (
            ("dingtalkStaffId" in values["identity"] and values["identity"]["dingtalkStaffId"] != (existing_identity.staff_id if existing_identity else ""))
            or ("dingtalkCorpId" in values["identity"] and values["identity"]["dingtalkCorpId"] != (existing_identity.corp_id if existing_identity else ""))
            or ("botEnabled" in values["identity"] and values["identity"]["botEnabled"] != (existing_identity.bot_enabled if existing_identity else False))
        )
        if (
            user.display_name == values["display_name"]
            and user.role_id == values["role"]
            and user.status == values["status"]
            and user.scope == values["scope"]
            and all(before.get(key) == value for key, value in values["profile"].items())
            and not identity_changed
        ):
            raise AccessControlError("用户权限没有变化")
        user.display_name = values["display_name"]
        user.role_id = values["role"]
        user.status = values["status"]
        user.scope = values["scope"]
        user.version += 1
        user.updated_at = timezone.now()
        user.save()
        _save_profile(user.email, grants, actor_email=actor_email, now=user.updated_at)
        explicit_clear = "dingtalkStaffId" in values["identity"] and values["identity"]["dingtalkStaffId"] == ""
        _save_identity(user.email, merged_identity, explicit_clear=explicit_clear, actor_email=actor_email, now=user.updated_at)
        # Disabling, changing store/pages/cost/role, or updating identity revokes all active sessions immediately.
        StaffSession.objects.filter(user_id=user.email, revoked_at__isnull=True).update(
            revoked_at=user.updated_at, revoke_reason="permissions_updated",
        )
        after = user_state(user)
        PermissionAuditEvent.objects.create(
            request_id=request_id, actor_email=actor_email, actor_role=actor_role,
            target_email=user.email, action="user_permissions_updated", before_state=before,
            after_state=after, before_digest=sha256_json(before), after_digest=sha256_json(after),
            reason=values["reason"], occurred_at=user.updated_at,
        )
        revision = _bump_revision()
        return {"ok": True, "user": after, "revision": f"{revision.revision}:{revision.source_digest[:12]}"}
