"""Step 6-2 & 6-4: Persistent execution guardrails, emergency stop, quotas & low-risk whitelist.

Design invariants:
- 0 new database migrations: stores immutable versioned guardrail snapshots in
  `ai_execution_guidance` (production AI writer has `SELECT, INSERT` grant;
  `ai_system_settings` is SELECT-only in production and MUST NOT be written).
- All automatic execution and low-risk auto-approve switches default to OFF/safe.
- Daily quota counts and per-operation write limits are computed directly from
  the persistent `AiConfirmedActionDraft` (and `TaskRun` for unified tasks) ledgers,
  never from process-local memory counters.
- High-risk actions (inventory plans, replenishment, dingtalk outbound, mail, OA,
  system config, finance/netshop/jzt/browser, purchase sheet group notify) are
  permanently hard-excluded from `6-4` low-risk auto-approval in code, even if a
  database snapshot JSON is manually tampered with.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, time as dt_time, timedelta
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

from django.db import connection
from django.db.models import Q
from django.utils import timezone

from . import models as m
from .chat import audit
from .policy import AiError, canonical, current_principal, digest, fields, mutation, text, uid
from .project_models import AiConfirmedActionDraft

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
GUARDRAILS_PREFIX = "exec-guardrails:v:"
VERSION_WIDTH = 8

BLOCKED_BY_EMERGENCY_STOP = "blocked_by_emergency_stop"
BLOCKED_BY_QUOTA = "blocked_by_quota"

DEFAULT_MAX_WRITES_PER_OPERATION = 10
MIN_MAX_WRITES_PER_OPERATION = 1
MAX_MAX_WRITES_PER_OPERATION = 50
MAX_DAILY_COUNT_LIMIT = 5000
MAX_QUANTITY_LIMIT = 1_000_000

QUOTA_CATEGORIES = (
    "inventory_plan",
    "dingtalk_outbound",
    "oa_approval",
    "system_ops",
    "workflow_ops",
    "domain_write",
    "task_executor",
)

DEFAULT_DAILY_QUOTAS: dict[str, dict[str, int]] = {
    "inventory_plan": {"dailyCountLimit": 20, "maxQuantityPerRun": 500, "maxDailyQuantity": 2000},
    "dingtalk_outbound": {"dailyCountLimit": 30, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
    "oa_approval": {"dailyCountLimit": 10, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
    "system_ops": {"dailyCountLimit": 30, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
    "workflow_ops": {"dailyCountLimit": 50, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
    "domain_write": {"dailyCountLimit": 20, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
    "task_executor": {"dailyCountLimit": 50, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
}

ACTION_KIND_TO_CATEGORY: dict[str, str] = {
    "inventory_plan_action": "inventory_plan",
    "replenishment_dispatch_draft": "inventory_plan",
    "replenishment_draft": "inventory_plan",
    "dingtalk_bot_notify_draft": "dingtalk_outbound",
    "dingtalk_mail_draft": "dingtalk_outbound",
    "dingtalk_reminder_draft": "dingtalk_outbound",
    "dingtalk_oa_approve_draft": "oa_approval",
    "dingtalk_oa_reject_draft": "oa_approval",
    "system_autoimport_trigger_draft": "system_ops",
    "system_space_image_draft": "system_ops",
    "system_knowledge_ingest_draft": "system_ops",
    "system_config_update_draft": "system_ops",
    "auxiliary_config_action": "system_ops",
    "workflow_operation_action": "workflow_ops",
    "dingtalk_calendar_draft": "workflow_ops",
    "dingtalk_calendar_reschedule_draft": "workflow_ops",
    "dingtalk_calendar_cancel_draft": "workflow_ops",
    "dingtalk_todo_draft": "workflow_ops",
    "dingtalk_todo_complete_draft": "workflow_ops",
    "dingtalk_doc_draft": "workflow_ops",
    "dingtalk_sheet_draft": "workflow_ops",
    "dingtalk_aitable_upsert_draft": "workflow_ops",
    "dingtalk_drive_archive_draft": "workflow_ops",
    "finance_workbook_import_draft": "domain_write",
    "netshop_exclusion_draft": "domain_write",
    "jzt_negative_keyword_draft": "domain_write",
    "jd_promotion_adjustment_draft": "domain_write",
    "browser_action_draft": "domain_write",
    "unified_task_run": "task_executor",
}

# 6-4: Immutable code-level low-risk allowlist.
# Only idempotent / zero-fund / zero-outbound / zero-plan-mutation / zero-config-change actions.
LOW_RISK_ALLOWED_KEYS = frozenset({
    "system_autoimport_trigger_draft",
    "workflow_operation_action:add_task_comment",
    "workflow_operation_action:add_task_reminder",
})

# 6-4: Permanent code-level hard-exclude blacklist.
# Even if manually injected into DB config JSON, these can NEVER be auto-approved.
PERMANENT_NO_AUTO_APPROVE_KINDS = frozenset({
    "inventory_plan_action",
    "replenishment_dispatch_draft",
    "replenishment_draft",
    "finance_workbook_import_draft",
    "netshop_exclusion_draft",
    "jzt_negative_keyword_draft",
    "jd_promotion_adjustment_draft",
    "browser_action_draft",
    "dingtalk_bot_notify_draft",
    "dingtalk_mail_draft",
    "dingtalk_reminder_draft",
    "dingtalk_oa_approve_draft",
    "dingtalk_oa_reject_draft",
    "dingtalk_calendar_cancel_draft",
    "system_config_update_draft",
    "auxiliary_config_action",
    "purchase_sheet_group_notify",
})

PERMANENT_NO_AUTO_APPROVE_SUBACTIONS = frozenset({
    "batch_create_plans",
    "create_single_plan",
    "update_plan_status",
    "sync_plan_to_dingtalk",
    "notify_replenishment_group",
    "submit_replenishment",
    "replenishment_followup",
    "update_guangdong_item",
    "update_guangdong_supplier",
    "update_guangdong_category_rules",
    "update_guangdong_watchlist",
    "update_inventory_settings",
    "send_purchase_sheet_group",
})

PERMANENT_NO_AUTO_APPROVE_PURPOSES = frozenset({
    "purchase_sheet_group_notify",
})

COUNTED_DRAFT_STATUSES = ("confirmed", "executed")
COUNTED_TASK_RUN_STATUSES = ("leased", "delegated", "succeeded", "unknown")


def require_l1_admin(principal, *, write: bool = False) -> None:
    current_principal(principal, admin=True, write=write)
    if getattr(principal, "scope", None) is not None:
        raise AiError("执行护栏与急停开关仅允许无数据范围限制的超级管理员操作", "access_denied", 403)


def default_config() -> dict[str, Any]:
    return {
        "emergencyStop": False,
        "emergencyStopReason": "",
        "emergencyStopBy": "",
        "emergencyStopAt": None,
        "lowRiskAutoApproveEnabled": False,
        "lowRiskAllowlist": [],
        "maxWritesPerOperation": DEFAULT_MAX_WRITES_PER_OPERATION,
        "dailyQuotas": deepcopy(DEFAULT_DAILY_QUOTAS),
        "version": 0,
        "updatedBy": "系统默认",
        "updatedAt": None,
        "previousDigest": "",
    }


def _revision_key(version: int) -> str:
    return f"{GUARDRAILS_PREFIX}{version:0{VERSION_WIDTH}d}"


def _parse_version_from_key(entity_id: str) -> int:
    raw = entity_id.removeprefix(GUARDRAILS_PREFIX)
    return int(raw) if raw.isdigit() else 0


def _sanitize_quotas(raw: Any) -> dict[str, dict[str, int]]:
    out = deepcopy(DEFAULT_DAILY_QUOTAS)
    if not isinstance(raw, dict):
        return out
    for cat in QUOTA_CATEGORIES:
        item = raw.get(cat)
        if not isinstance(item, dict):
            continue
        for key, upper in (
            ("dailyCountLimit", MAX_DAILY_COUNT_LIMIT),
            ("maxQuantityPerRun", MAX_QUANTITY_LIMIT),
            ("maxDailyQuantity", MAX_QUANTITY_LIMIT),
        ):
            val = item.get(key)
            if type(val) is int and 0 <= val <= upper:
                out[cat][key] = val
    return out


def _normalize_stored_snapshot(row: m.AiExecutionGuidance) -> dict[str, Any]:
    cfg = default_config()
    try:
        parsed = json.loads(row.snapshot_json or "{}")
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    cfg["emergencyStop"] = bool(parsed.get("emergencyStop"))
    cfg["emergencyStopReason"] = str(parsed.get("emergencyStopReason") or "")[:300]
    cfg["emergencyStopBy"] = str(parsed.get("emergencyStopBy") or "")[:320]
    cfg["emergencyStopAt"] = parsed.get("emergencyStopAt") if isinstance(parsed.get("emergencyStopAt"), str) else None
    cfg["lowRiskAutoApproveEnabled"] = bool(parsed.get("lowRiskAutoApproveEnabled"))
    raw_allow = parsed.get("lowRiskAllowlist")
    if isinstance(raw_allow, list):
        # Preserve only valid strings for inspection, never trust unvetted entries at runtime.
        cfg["lowRiskAllowlist"] = [str(item).strip() for item in raw_allow if isinstance(item, str) and item.strip()]
    max_writes = parsed.get("maxWritesPerOperation")
    if type(max_writes) is int and MIN_MAX_WRITES_PER_OPERATION <= max_writes <= MAX_MAX_WRITES_PER_OPERATION:
        cfg["maxWritesPerOperation"] = max_writes
    cfg["dailyQuotas"] = _sanitize_quotas(parsed.get("dailyQuotas"))
    ver = parsed.get("version")
    cfg["version"] = ver if type(ver) is int and ver >= 1 else _parse_version_from_key(row.entity_id)
    cfg["updatedBy"] = str(parsed.get("updatedBy") or "")[:320]
    cfg["updatedAt"] = parsed.get("updatedAt") if isinstance(parsed.get("updatedAt"), str) else row.created_at.isoformat()
    cfg["previousDigest"] = str(parsed.get("previousDigest") or "")[:64]
    return cfg


def current_config() -> dict[str, Any]:
    row = (
        m.AiExecutionGuidance.objects.filter(entity_id__startswith=GUARDRAILS_PREFIX)
        .order_by("-entity_id")
        .first()
    )
    if row is None:
        return default_config()
    return _normalize_stored_snapshot(row)


def action_category(action_kind: str, payload: dict[str, Any] | None = None) -> str:
    payload = payload or {}
    if payload.get("purpose") == "purchase_sheet_group_notify":
        return "dingtalk_outbound"
    if payload.get("subAction") == "send_purchase_sheet_group":
        return "dingtalk_outbound"
    return ACTION_KIND_TO_CATEGORY.get(str(action_kind or "").strip(), "domain_write")


def _positive_int(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    return 0


def extract_quantity(action_kind: str, payload: dict[str, Any] | None = None) -> int:
    """Compute item quantity for quota enforcement without guessing strings/booleans."""
    if not isinstance(payload, dict):
        return 0
    # Unwrap basis.request when nested by business_actions.describe()
    source = payload
    basis = payload.get("basis")
    if (
        not payload.get("items")
        and isinstance(basis, dict)
        and isinstance(basis.get("request"), dict)
    ):
        source = basis["request"]
    if action_kind in {"inventory_plan_action", "replenishment_dispatch_draft", "replenishment_draft"}:
        items = source.get("items")
        if isinstance(items, list) and items:
            total = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                total += (
                    _positive_int(item.get("plannedQuantity"))
                    or _positive_int(item.get("quantity"))
                    or _positive_int(item.get("suggestedQuantity"))
                )
            if total > 0:
                return total
        return (
            _positive_int(source.get("totalQuantity"))
            or _positive_int(source.get("plannedQuantity"))
            or _positive_int(source.get("quantity"))
        )
    return 0


def low_risk_action_key(action_kind: str, payload: dict[str, Any] | None = None) -> str:
    kind = str(action_kind or "").strip()
    sub = str((payload or {}).get("subAction") or "").strip()
    return f"{kind}:{sub}" if sub else kind


def is_permanently_excluded(action_kind: str, payload: dict[str, Any] | None = None) -> bool:
    """Hard code-level blacklist; immune to tampered DB config."""
    kind = str(action_kind or "").strip()
    data = payload if isinstance(payload, dict) else {}
    sub = str(data.get("subAction") or "").strip()
    purpose = str(data.get("purpose") or "").strip()
    key = low_risk_action_key(kind, data)
    if (
        kind in PERMANENT_NO_AUTO_APPROVE_KINDS
        or key in PERMANENT_NO_AUTO_APPROVE_KINDS
        or sub in PERMANENT_NO_AUTO_APPROVE_SUBACTIONS
        or purpose in PERMANENT_NO_AUTO_APPROVE_PURPOSES
    ):
        return True
    if kind not in LOW_RISK_ALLOWED_KEYS and key not in LOW_RISK_ALLOWED_KEYS:
        return True
    return False


def effective_low_risk_allowlist(config: dict[str, Any] | None = None) -> list[str]:
    cfg = config if config is not None else current_config()
    raw = cfg.get("lowRiskAllowlist") or []
    return sorted({
        item for item in raw
        if isinstance(item, str)
        and item in LOW_RISK_ALLOWED_KEYS
        and item not in PERMANENT_NO_AUTO_APPROVE_KINDS
    })


def is_low_risk_auto_approved(
    action_kind: str,
    payload: dict[str, Any] | None = None,
    *,
    config: dict[str, Any] | None = None,
) -> bool:
    """True only when master switch is ON, action is NOT excluded, AND in both allowlists."""
    cfg = config if config is not None else current_config()
    if cfg.get("lowRiskAutoApproveEnabled") is not True:
        return False
    if is_permanently_excluded(action_kind, payload):
        return False
    kind = str(action_kind or "").strip()
    key = low_risk_action_key(kind, payload)
    allowed = set(effective_low_risk_allowlist(cfg))
    return (key in allowed) or (kind in allowed)


def _shanghai_day_bounds(now: datetime | None = None) -> tuple[str, datetime, datetime]:
    ref = (now or timezone.now()).astimezone(SHANGHAI_TZ)
    start_local = datetime.combine(ref.date(), dt_time.min, tzinfo=SHANGHAI_TZ)
    end_local = start_local + timedelta(days=1)
    return ref.date().isoformat(), start_local, end_local


def _counted_drafts_queryset(start_at: datetime, end_at: datetime):
    return AiConfirmedActionDraft.objects.filter(
        created_at__gte=start_at,
        created_at__lt=end_at,
    ).filter(
        Q(status__in=COUNTED_DRAFT_STATUSES)
        | (Q(status="failed") & Q(receipt_json__contains='"outcome":"unknown"'))
    )


def usage_today(*, now: datetime | None = None, exclude_run_id: str = "") -> dict[str, Any]:
    business_date, start_at, end_at = _shanghai_day_bounds(now)
    by_category: dict[str, dict[str, int]] = {
        cat: {"count": 0, "quantity": 0} for cat in QUOTA_CATEGORIES
    }
    rows = _counted_drafts_queryset(start_at, end_at).only(
        "action_kind", "payload_json", "receipt_json", "status"
    )
    for row in rows.iterator():
        try:
            payload = json.loads(row.payload_json or "{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        cat = action_category(row.action_kind, payload)
        by_category[cat]["count"] += 1
        by_category[cat]["quantity"] += extract_quantity(row.action_kind, payload)

    from .task_models import TaskRun
    task_qs = TaskRun.objects.filter(
        updated_at__gte=start_at,
        updated_at__lt=end_at,
        status__in=COUNTED_TASK_RUN_STATUSES,
    )
    if exclude_run_id:
        task_qs = task_qs.exclude(pk=exclude_run_id)
    by_category["task_executor"]["count"] += task_qs.count()

    return {"businessDate": business_date, "timezone": "Asia/Shanghai", "categories": by_category}


def operation_write_count(operation_id: str) -> int:
    op_id = str(operation_id or "").strip()
    if not op_id:
        return 0
    marker = f'"operationId":"{op_id}"'
    return (
        AiConfirmedActionDraft.objects.filter(receipt_json__contains=marker)
        .filter(
            Q(status__in=COUNTED_DRAFT_STATUSES)
            | (Q(status="failed") & Q(receipt_json__contains='"outcome":"unknown"'))
        )
        .count()
    )


def _record_audit(
    principal,
    request_id: str,
    name: str,
    status: str,
    *,
    arguments: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    surface: str = "execution_guardrails",
) -> None:
    if principal is None:
        return
    req_id = (request_id or uid("guard")).strip()[:120]
    try:
        if connection.in_atomic_block:
            audit(
                principal,
                req_id,
                name,
                status,
                arguments=arguments,
                result=result,
                error_code=error_code,
                surface=surface,
            )
        else:
            with mutation(principal):
                audit(
                    principal,
                    req_id,
                    name,
                    status,
                    arguments=arguments,
                    result=result,
                    error_code=error_code,
                    surface=surface,
                )
    except Exception as err:
        logger.warning("guardrail_audit_write_failed tool=%s error=%s", name, type(err).__name__)


def _block_error(message: str, code: str, status: int) -> AiError:
    err = AiError(message, code, status)
    err.pre_dispatch = True
    return err


def check_emergency_stop(
    *,
    principal=None,
    action_kind: str = "",
    request_id: str = "",
    source: str = "auto",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = config if config is not None else current_config()
    if cfg.get("emergencyStop") is True:
        reason = str(cfg.get("emergencyStopReason") or "管理员未填写具体原因").strip()
        msg = f"一键急停已开启，已拦截自动执行（{source}）：{reason}"
        _record_audit(
            principal,
            request_id,
            "execution_guardrails.emergency_stop",
            "failed",
            arguments={"actionKind": action_kind, "source": source},
            error_code=BLOCKED_BY_EMERGENCY_STOP,
        )
        raise _block_error(msg, BLOCKED_BY_EMERGENCY_STOP, 423)
    return cfg


def check_operation_write_limit(
    operation_id: str,
    *,
    principal=None,
    action_kind: str = "",
    request_id: str = "",
    config: dict[str, Any] | None = None,
) -> int:
    cfg = config if config is not None else current_config()
    limit = int(cfg.get("maxWritesPerOperation") or DEFAULT_MAX_WRITES_PER_OPERATION)
    used = operation_write_count(operation_id)
    if used >= limit:
        msg = f"本轮写操作次数已达硬上限（已执行/占用 {used} 次，上限 {limit} 次），已拦截继续自动写入"
        _record_audit(
            principal,
            request_id,
            "execution_guardrails.operation_limit",
            "failed",
            arguments={"actionKind": action_kind, "operationId": operation_id, "used": used, "limit": limit},
            error_code=BLOCKED_BY_QUOTA,
        )
        raise _block_error(msg, BLOCKED_BY_QUOTA, 429)
    return used


def check_quota(
    action_kind: str,
    payload: dict[str, Any] | None = None,
    *,
    principal=None,
    request_id: str = "",
    source: str = "auto",
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
    exclude_run_id: str = "",
) -> dict[str, Any]:
    cfg = config if config is not None else current_config()
    cat = action_category(action_kind, payload)
    limits = cfg["dailyQuotas"].get(cat) or DEFAULT_DAILY_QUOTAS["domain_write"]
    qty = extract_quantity(action_kind, payload)
    today = usage_today(now=now, exclude_run_id=exclude_run_id)
    used = today["categories"].get(cat, {"count": 0, "quantity": 0})

    max_count = int(limits.get("dailyCountLimit") or 0)
    if max_count >= 0 and used["count"] >= max_count:
        msg = f"动作大类 {cat} 今日执行次数已达额度上限（已用 {used['count']} 次，上限 {max_count} 次），已拦截"
        _record_audit(
            principal,
            request_id,
            "execution_guardrails.daily_quota",
            "failed",
            arguments={"actionKind": action_kind, "category": cat, "source": source, "usedCount": used["count"], "limitCount": max_count},
            error_code=BLOCKED_BY_QUOTA,
        )
        raise _block_error(msg, BLOCKED_BY_QUOTA, 429)

    max_per_run = int(limits.get("maxQuantityPerRun") or 0)
    if max_per_run > 0 and qty > max_per_run:
        msg = f"动作大类 {cat} 单次件数超出上限（本次 {qty} 件，单次上限 {max_per_run} 件），已拦截"
        _record_audit(
            principal,
            request_id,
            "execution_guardrails.run_quantity_quota",
            "failed",
            arguments={"actionKind": action_kind, "category": cat, "source": source, "quantity": qty, "maxQuantityPerRun": max_per_run},
            error_code=BLOCKED_BY_QUOTA,
        )
        raise _block_error(msg, BLOCKED_BY_QUOTA, 429)

    max_daily_qty = int(limits.get("maxDailyQuantity") or 0)
    if max_daily_qty > 0 and used["quantity"] + qty > max_daily_qty:
        msg = f"动作大类 {cat} 今日累计件数超出上限（已用 {used['quantity']} 件，本次 {qty} 件，每日上限 {max_daily_qty} 件），已拦截"
        _record_audit(
            principal,
            request_id,
            "execution_guardrails.daily_quantity_quota",
            "failed",
            arguments={
                "actionKind": action_kind,
                "category": cat,
                "source": source,
                "usedQuantity": used["quantity"],
                "quantity": qty,
                "maxDailyQuantity": max_daily_qty,
            },
            error_code=BLOCKED_BY_QUOTA,
        )
        raise _block_error(msg, BLOCKED_BY_QUOTA, 429)

    return {"category": cat, "quantity": qty, "used": used, "limits": limits, "businessDate": today["businessDate"]}


def guard_automated_action(
    action_kind: str,
    payload: dict[str, Any] | None = None,
    *,
    principal=None,
    operation_id: str = "",
    request_id: str = "",
    source: str = "auto",
    now: datetime | None = None,
    exclude_run_id: str = "",
) -> dict[str, Any]:
    """Run all Step 6-2 guardrails in strict order: emergency stop -> per-turn cap -> daily quota."""
    cfg = check_emergency_stop(
        principal=principal,
        action_kind=action_kind,
        request_id=request_id,
        source=source,
    )
    op_used = 0
    if operation_id:
        op_used = check_operation_write_limit(
            operation_id,
            principal=principal,
            action_kind=action_kind,
            request_id=request_id,
            config=cfg,
        )
    quota = check_quota(
        action_kind,
        payload,
        principal=principal,
        request_id=request_id,
        source=source,
        config=cfg,
        now=now,
        exclude_run_id=exclude_run_id,
    )
    return {"config": cfg, "operationWritesUsed": op_used, "quota": quota}


def public_summary() -> dict[str, Any]:
    cfg = current_config()
    return {
        "emergencyStop": cfg["emergencyStop"],
        "emergencyStopReason": cfg["emergencyStopReason"],
        "lowRiskAutoApproveEnabled": cfg["lowRiskAutoApproveEnabled"],
        "effectiveLowRiskAllowlist": effective_low_risk_allowlist(cfg),
        "maxWritesPerOperation": cfg["maxWritesPerOperation"],
        "version": cfg["version"],
    }


def read_settings(principal) -> dict[str, Any]:
    require_l1_admin(principal, write=False)
    cfg = current_config()
    return {
        "config": {
            **cfg,
            "effectiveLowRiskAllowlist": effective_low_risk_allowlist(cfg),
        },
        "usage": usage_today(),
        "allowedLowRiskKeys": sorted(LOW_RISK_ALLOWED_KEYS),
        "permanentNoAutoApproveKinds": sorted(PERMANENT_NO_AUTO_APPROVE_KINDS),
        "permanentNoAutoApproveSubActions": sorted(PERMANENT_NO_AUTO_APPROVE_SUBACTIONS),
    }


def _validate_update_allowlist(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise AiError("lowRiskAllowlist 必须为字符串数组", "invalid_request", 400)
    cleaned: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise AiError("lowRiskAllowlist 条目必须为字符串", "invalid_request", 400)
        item = raw.strip()
        if not item:
            continue
        if item in PERMANENT_NO_AUTO_APPROVE_KINDS or item in PERMANENT_NO_AUTO_APPROVE_SUBACTIONS or item in PERMANENT_NO_AUTO_APPROVE_PURPOSES:
            raise AiError(f"高风险动作 {item} 永久禁止加入免确认白名单", "forbidden", 403)
        if item not in LOW_RISK_ALLOWED_KEYS:
            raise AiError(f"动作 {item} 不在代码允许的低风险白名单范围内", "forbidden", 403)
        if item not in cleaned:
            cleaned.append(item)
    return sorted(cleaned)


def _validate_update_quotas(raw: Any, base: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        raise AiError("dailyQuotas 必须为对象", "invalid_request", 400)
    unknown_cats = set(raw) - set(QUOTA_CATEGORIES)
    if unknown_cats:
        raise AiError(f"包含未知动作大类：{sorted(unknown_cats)[0]}", "invalid_request", 400)
    out = deepcopy(base)
    for cat, item in raw.items():
        if not isinstance(item, dict):
            raise AiError(f"动作大类 {cat} 的额度配置必须为对象", "invalid_request", 400)
        unknown_fields = set(item) - {"dailyCountLimit", "maxQuantityPerRun", "maxDailyQuantity"}
        if unknown_fields:
            raise AiError(f"动作大类 {cat} 包含未知字段：{sorted(unknown_fields)[0]}", "invalid_request", 400)
        for key, upper in (
            ("dailyCountLimit", MAX_DAILY_COUNT_LIMIT),
            ("maxQuantityPerRun", MAX_QUANTITY_LIMIT),
            ("maxDailyQuantity", MAX_QUANTITY_LIMIT),
        ):
            if key not in item:
                continue
            val = item[key]
            if type(val) is not int or not 0 <= val <= upper:
                raise AiError(f"{cat}.{key} 必须是 0 到 {upper} 的整数", "invalid_request", 400)
            out[cat][key] = val
    return out


def save_settings(body: dict[str, Any], principal, *, request_id: str = "") -> dict[str, Any]:
    require_l1_admin(principal, write=True)
    fields(
        body,
        {
            "action",
            "expectedVersion",
            "emergencyStop",
            "emergencyStopReason",
            "lowRiskAutoApproveEnabled",
            "lowRiskAllowlist",
            "maxWritesPerOperation",
            "dailyQuotas",
        },
        {"expectedVersion"},
    )
    expected = body["expectedVersion"]
    if type(expected) is not int or expected < 0:
        raise AiError("expectedVersion 必须为非负整数", "invalid_request", 400)
    action = str(body.get("action") or "update").strip()
    if action not in {"update", "emergency_stop", "resume"}:
        raise AiError("不支持的护栏操作", "invalid_request", 400)

    with mutation(principal):
        require_l1_admin(principal, write=True)
        prev = current_config()
        if prev["version"] != expected:
            raise AiError("执行护栏配置已被其他人修改，请重新加载后保存", "version_conflict", 409)

        now_iso = timezone.now().isoformat()
        actor = principal.email.lower()
        nxt = deepcopy(prev)
        nxt["version"] = prev["version"] + 1
        nxt["updatedBy"] = actor
        nxt["updatedAt"] = now_iso
        nxt["previousDigest"] = digest(prev)

        if action == "emergency_stop":
            reason = text(str(body.get("emergencyStopReason") or "管理员手动开启一键急停"), "emergencyStopReason", 300)
            nxt["emergencyStop"] = True
            nxt["emergencyStopReason"] = reason
            nxt["emergencyStopBy"] = actor
            nxt["emergencyStopAt"] = now_iso
        elif action == "resume":
            nxt["emergencyStop"] = False
            nxt["emergencyStopReason"] = text(str(body.get("emergencyStopReason") or ""), "emergencyStopReason", 300, empty=True)
            nxt["emergencyStopBy"] = actor
            nxt["emergencyStopAt"] = now_iso
        else:
            if "emergencyStop" in body:
                if type(body["emergencyStop"]) is not bool:
                    raise AiError("emergencyStop 必须是布尔值", "invalid_request", 400)
                nxt["emergencyStop"] = body["emergencyStop"]
                nxt["emergencyStopBy"] = actor
                nxt["emergencyStopAt"] = now_iso
            if "emergencyStopReason" in body:
                nxt["emergencyStopReason"] = text(str(body["emergencyStopReason"] or ""), "emergencyStopReason", 300, empty=True)
            if "lowRiskAutoApproveEnabled" in body:
                if type(body["lowRiskAutoApproveEnabled"]) is not bool:
                    raise AiError("lowRiskAutoApproveEnabled 必须是布尔值", "invalid_request", 400)
                nxt["lowRiskAutoApproveEnabled"] = body["lowRiskAutoApproveEnabled"]
            if "lowRiskAllowlist" in body:
                nxt["lowRiskAllowlist"] = _validate_update_allowlist(body["lowRiskAllowlist"])
            if "maxWritesPerOperation" in body:
                val = body["maxWritesPerOperation"]
                if type(val) is not int or not MIN_MAX_WRITES_PER_OPERATION <= val <= MAX_MAX_WRITES_PER_OPERATION:
                    raise AiError(
                        f"maxWritesPerOperation 必须是 {MIN_MAX_WRITES_PER_OPERATION} 到 {MAX_MAX_WRITES_PER_OPERATION} 的整数",
                        "invalid_request",
                        400,
                    )
                nxt["maxWritesPerOperation"] = val
            if "dailyQuotas" in body:
                nxt["dailyQuotas"] = _validate_update_quotas(body["dailyQuotas"], prev["dailyQuotas"])

        snapshot_json = canonical(nxt)
        if len(snapshot_json.encode("utf-8")) > 65536:
            raise AiError("执行护栏配置快照超过 64 KiB 上限", "payload_too_large", 413)
        m.AiExecutionGuidance.objects.create(
            entity_id=_revision_key(nxt["version"]),
            snapshot_json=snapshot_json,
            created_at=timezone.now(),
        )
        audit(
            principal,
            (request_id or uid("guard-cfg"))[:120],
            f"execution_guardrails.{action}",
            "succeeded",
            arguments={
                "version": nxt["version"],
                "emergencyStop": nxt["emergencyStop"],
                "lowRiskAutoApproveEnabled": nxt["lowRiskAutoApproveEnabled"],
                "lowRiskAllowlist": nxt["lowRiskAllowlist"],
                "maxWritesPerOperation": nxt["maxWritesPerOperation"],
            },
            result={"version": nxt["version"]},
            surface="ai_admin",
        )
    return read_settings(principal)
