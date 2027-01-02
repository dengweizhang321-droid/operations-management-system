"""Administrator-defined Shanghai schedules; no missed-slot replay or ambiguous resend."""
import base64
import json
import logging
import os
from pathlib import Path
import re
from datetime import datetime, time as dt_time, timedelta, timezone as utc
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

from django.conf import settings
from django.utils import timezone
from sales.auth import Principal

from . import action_drafts, chat, daily_work_trace, dingtalk, dingtalk_mention_archive, dingtalk_settings, dws_bridge, jzt_advice_push, models as m, reports, scheduled_page_capture, schedule_monitor, shop_followup, system_actions, transport, work_trace_bridge
from .configuration import resolve_model
from .dingtalk_transport import DingTalkDeliveryError
from .model_capabilities import options as generation_options
from .provider_contract import PROVIDER_ADAPTER_VERSION
from .policy import AiError, current_principal, fields, identifier, integer, mutation, text, uid, digest, canonical
from .schedule_core import DEFAULT_PHASES, IN_PROGRESS_STATUSES, LiveRunGuard, claim_slot, is_missed_window, recover_interrupted_runs

SHANGHAI = ZoneInfo("Asia/Shanghai")
# A model's own time limit defaults to days, which suits a live chat that a
# person can stop. Nobody watches a scheduled run: a dead connection held the
# whole queue for hours on 2026-12-19. The slowest delivered run took 328 s; an
# on-time run may start 5 minutes late, and its queued sibling expires after 20.
ANALYSIS_LIMIT_SECONDS = 12 * 60

DAILY_WORK_TRACE_MODE = "daily_work_trace"
DINGTALK_MENTION_ARCHIVE_MODE = dingtalk_mention_archive.MENTION_ARCHIVE_MODE
PRIVATE_PERSONAL_MODES = (DAILY_WORK_TRACE_MODE, DINGTALK_MENTION_ARCHIVE_MODE)
VALID_DELIVERY_CHANNELS = ("dingtalk", "ai_chat", "both")
DETERMINISTIC_EXECUTION_MODES = (
    "ops_daily_gap_reconcile",
    "ops_jackyun_link_check",
    "market_benchmark_sentinel",
    "daily_sales_report",
    "netshop_weekly_report",
    "cs_weekly_insights",
    "finance_drive_poll",
    "inventory_replenishment_summary",
    "jzt_daily_patrol",
    "shop_followup",
)
VALID_EXECUTION_MODES = (
    "open_analysis",
    "guangdong_monitor",
    DAILY_WORK_TRACE_MODE,
    DINGTALK_MENTION_ARCHIVE_MODE,
    *DETERMINISTIC_EXECUTION_MODES,
)
APPROVED_WORKFLOW_ROBOT_NAME = "志高助手"
DEFAULT_APPROVED_WORKFLOW_GROUP = "测试群聊"


def _approved_workflow_group_names() -> tuple[str, ...]:
    raw = os.getenv("TERUISI_DINGTALK_ALLOWED_GROUPS", "").strip()
    if raw:
        groups = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
        if groups:
            return groups
    if getattr(settings, "MAC_DEPLOYED", False):
        return ()
    return (DEFAULT_APPROVED_WORKFLOW_GROUP,)


def _validate_deterministic_group_binding(target_type: str, target_id: str, config: dict, *, require_enabled_group: bool = False) -> None:
    """Rule 75 enforcement: deterministic workflow schedules must bind to approved group(s)
    (e.g. '测试群聊') and exact robot '志高助手', never falling back to personal DM."""
    if target_type != "group":
        raise AiError("工作流巡检与自动播报任务必须投递到已批准的钉钉群，禁止配置为个人单聊", "access_denied", 403)
    if config.get("robotName") != APPROVED_WORKFLOW_ROBOT_NAME:
        raise AiError(f"工作流巡检与自动播报任务的机器人名称必须精确等于“{APPROVED_WORKFLOW_ROBOT_NAME}”", "access_denied", 403)
    matched = next(
        (
            g
            for g in (config.get("groups") or [])
            if isinstance(g, dict) and g.get("id") == target_id and (not require_enabled_group or g.get("enabled") is True)
        ),
        None,
    )
    allowed_names = _approved_workflow_group_names()
    if not matched or str(matched.get("name") or "").strip() not in allowed_names:
        allowed_label = "、".join(allowed_names) if allowed_names else DEFAULT_APPROVED_WORKFLOW_GROUP
        raise AiError(
            f"工作流巡检与自动播报任务仅允许投递到已批准群聊（{allowed_label}），禁止发送到未批准群",
            "access_denied",
            403,
        )


def next_slot(cadence, hour, minute, day, after):
    local = after.astimezone(SHANGHAI)
    for offset in range(0, 33):
        date = local.date() + timedelta(days=offset)
        if cadence == "weekly" and date.isoweekday() != day:
            continue
        if cadence == "monthly" and date.day != day:
            continue
        candidate = datetime(date.year, date.month, date.day, hour, minute, tzinfo=SHANGHAI)
        if candidate > local:
            return candidate.astimezone(utc.utc)
    raise AiError("无法计算下次执行时间")


def _clamp_utf8_bytes(value: str, max_bytes: int = 15800) -> str:
    raw = str(value or "")
    if max_bytes <= 0:
        return ""
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    suffix = "…" if max_bytes >= 3 else ""
    limit = max(0, max_bytes - len(suffix.encode("utf-8")))
    cut = encoded[:limit]
    while cut:
        try:
            return cut.decode("utf-8") + suffix
        except UnicodeDecodeError:
            cut = cut[:-1]
    return suffix if len(suffix.encode("utf-8")) <= max_bytes else ""


def record(row):
    return {"id": row.id, "name": row.name, "prompt": row.prompt,
        "ownerEmail": row.owner_email,
        "contentType": row.content_type, "sourceRef": row.source_ref,
        "modelId": row.model_id, "executionMode": row.execution_mode,
        "deliveryChannel": row.delivery_channel, "thinkingLevel": row.thinking_level,
        "cadence": row.cadence, "hour": row.hour, "minute": row.minute, "day": row.day,
        "targetType": row.target_type, "targetId": row.target_id, "senderId": row.sender_id,
        "enabled": row.enabled, "version": row.version,
        "nextRunAt": row.next_run_at.isoformat() if row.next_run_at else None,
        "lastRunAt": row.last_run_at.isoformat() if row.last_run_at else None}


def _resolve_work_trace_sender_principal(sender: str):
    """Resolve `sender` staffId via adopted DingTalk settings (config file or access_control directory)."""
    settings_row = m.AiDingTalkSettings.objects.filter(pk=1).first()
    if not settings_row:
        raise AiError("钉钉配置尚未采用，无法核验个人工作痕迹任务的执行账号身份", "access_denied", 403)
    config_path = os.environ.get("TERUISI_DINGTALK_CONFIG_PATH")
    if config_path and not Path(config_path).is_file():
        config_path = None
    if not config_path:
        runtime_dir = os.environ.get("TERUISI_MAC_RUNTIME")
        if runtime_dir:
            rt = Path(runtime_dir)
            for candidate in (
                rt.parents[2] / "PostgreSQL" / "dingtalk-ask.json" if len(rt.parents) >= 3 else rt.parent / "PostgreSQL" / "dingtalk-ask.json",
                rt.parent / "pg" / "dingtalk-ask.json",
            ):
                if candidate.is_file():
                    config_path = str(candidate)
                    break
    if config_path:
        cfg = dingtalk_settings.effective(dingtalk.load_config(config_path))
        if dingtalk.use_account_directory(cfg):
            return dingtalk.lookup_bot_principal_from_accounts(cfg["corpId"], sender)
        binding = next((b for b in cfg.get("bindings") or [] if b.get("senderId") == sender), None)
        if binding is None:
            return None
        return Principal(binding["ownerEmail"], binding["ownerEmail"], binding["role"], binding["scope"])
    try:
        identity = json.loads(settings_row.identity_json or "{}")
    except ValueError:
        identity = {}
    corp_id = str(identity.get("corpId") or "").strip()
    if not corp_id:
        return None
    return dingtalk.lookup_bot_principal_from_accounts(corp_id, sender)


def _verify_work_trace_sender_binding(sender: str, principal) -> None:
    dws_bridge.require_l1_admin(principal)
    bound = _resolve_work_trace_sender_principal(sender)
    if bound is None:
        raise AiError("执行账号 staffId 未绑定到当前超级管理员，禁止配置个人工作痕迹任务", "access_denied", 403)
    if (
        getattr(bound, "role", None) != "admin"
        or getattr(bound, "scope", None) is not None
        or str(getattr(bound, "email", "")).lower() != principal.email.lower()
    ):
        raise AiError("个人工作痕迹任务的执行账号必须绑定当前无范围超级管理员本人，禁止冒绑他人 staffId", "access_denied", 403)


def listing(principal):
    current_principal(principal, admin=True)
    items = list(m.AiDingTalkSchedule.objects.order_by("-updated_at")[:100])
    ids = [item.id for item in items]
    runs = m.AiDingTalkScheduleRun.objects.filter(schedule_id__in=ids).order_by("-created_at")[:100]
    return {"items": [record(item) for item in items], "runs": [
        {"id": run.id, "scheduleId": run.schedule_id, "scheduledAt": run.scheduled_at.isoformat(),
         "status": run.status, "errorCode": run.error_code, "completedAt": run.completed_at.isoformat() if run.completed_at else None}
        | {"dataStatus": run.data_status, "analysisStatus": run.analysis_status,
           "deliveryStatus": run.delivery_status, "stages": json.loads(run.stage_details_json),
           "modelSnapshot": json.loads(run.model_snapshot_json),
           "conversationId": run.conversation_id}
        for run in runs], "workTraceBridge": work_trace_bridge.health_probe(timeout=2.5)}


_BENIGN_SCHEDULE_ALERT_CODES = frozenset({
    "schedule_no_alerts",
    "waiting_completeness",
    "no_pending_mentions",
})

_ALLOWED_DELIVERY_OUTCOMES = frozenset({
    "preparing",
    "in_flight",
    "not_sent",
    "rejected",
    "unknown",
    "accepted",
})


def _delivery_observation(run) -> tuple[str, int | None]:
    try:
        details = json.loads(run.stage_details_json or "{}")
    except (ValueError, TypeError):
        return "", None
    if not isinstance(details, dict):
        return "", None
    delivery = details.get("delivery")
    if not isinstance(delivery, dict):
        return "", None
    obs = delivery.get("observation")
    if not isinstance(obs, dict):
        return "", None
    raw_outcome = str(obs.get("outcome") or "").strip()
    outcome = raw_outcome if raw_outcome in _ALLOWED_DELIVERY_OUTCOMES else ""
    transport_info = obs.get("transport")
    http_status = None
    if isinstance(transport_info, dict):
        raw_status = transport_info.get("httpStatus")
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            http_status = raw_status
    return outcome, http_status


def _is_abnormal_schedule_run(run) -> bool:
    code = (run.error_code or "").strip()
    if code in _BENIGN_SCHEDULE_ALERT_CODES and run.delivery_status not in {"failed", "unknown"}:
        return False
    return (
        run.status in {"failed", "denied", "unknown"}
        or run.delivery_status in {"failed", "unknown"}
        or code == "missed_window"
    )


def _classify_alert_category(run, delivery_outcome: str) -> str:
    code = (run.error_code or "").strip()
    if code == "missed_window":
        return "missed_window"
    if (
        delivery_outcome == "rejected"
        or code == "dingtalk_send_rejected"
        or (run.status == "denied" and code != "missed_window")
    ):
        return "rejected"
    if (
        run.status == "unknown"
        or run.delivery_status == "unknown"
        or delivery_outcome == "unknown"
    ):
        return "unknown"
    return "failed"


def delivery_alerts(principal):
    """Read-only summary of recent DingTalk schedule delivery anomalies (last 48h).
    Runs on ai_reader; enforces operator/admin unscoped access and personal-mode
    isolation, and never exposes target_id, sender_id, owner_email, tokens,
    webhooks, or raw message bodies."""
    if principal is None or principal.role not in {"operator", "admin"} or principal.scope is not None:
        raise AiError("无权读取定时推送异常提醒", "access_denied", 403)
    current = current_principal(principal)
    if current.role not in {"operator", "admin"} or current.scope is not None:
        raise AiError("无权读取定时推送异常提醒", "access_denied", 403)

    now = timezone.now()
    local_now = now.astimezone(SHANGHAI)
    cutoff = now - timedelta(hours=48)
    caller_email = current.email.lower()

    runs = list(
        m.AiDingTalkScheduleRun.objects.select_related("schedule")
        .filter(scheduled_at__gte=cutoff)
        .order_by("-scheduled_at", "-created_at", "-id")[:501]
    )
    truncated = len(runs) > 500
    runs = runs[:500]

    all_active_alerts: list[dict[str, object]] = []
    recent_failures: list[dict[str, object]] = []
    seen_schedules: set[str] = set()
    for run in runs:
        schedule = run.schedule
        if schedule.execution_mode in PRIVATE_PERSONAL_MODES and schedule.owner_email.lower() != caller_email:
            continue
        if (
            run.status in {"queued", "running", "ready", "sending"}
            or (run.error_code or "").strip() == "waiting_completeness"
        ):
            continue
        is_latest = schedule.id not in seen_schedules
        if is_latest:
            seen_schedules.add(schedule.id)
        if not _is_abnormal_schedule_run(run):
            continue
        delivery_outcome, http_status = _delivery_observation(run)
        category = _classify_alert_category(run, delivery_outcome)
        item: dict[str, object] = {
            "runId": run.id,
            "scheduleId": schedule.id,
            "scheduleName": schedule.name,
            "executionMode": schedule.execution_mode,
            "deliveryChannel": schedule.delivery_channel,
            "scheduledAt": run.scheduled_at.astimezone(SHANGHAI).isoformat(),
            "status": run.status,
            "deliveryStatus": run.delivery_status,
            "deliveryOutcome": delivery_outcome,
            "category": category,
            "errorCode": run.error_code or "",
            "httpStatus": http_status,
        }
        if len(recent_failures) < 20:
            recent_failures.append(item)
        if is_latest and schedule.enabled:
            all_active_alerts.append(item)

    counts = {
        "total": len(all_active_alerts),
        "rejected": sum(1 for item in all_active_alerts if item["category"] == "rejected"),
        "missedWindow": sum(1 for item in all_active_alerts if item["category"] == "missed_window"),
        "failed": sum(1 for item in all_active_alerts if item["category"] == "failed"),
        "unknown": sum(1 for item in all_active_alerts if item["category"] == "unknown"),
    }
    return {
        "checkedAt": local_now.isoformat(),
        "date": local_now.date().isoformat(),
        "activeAlerts": all_active_alerts[:20],
        "recentFailures": recent_failures,
        "counts": counts,
        "truncated": truncated,
    }


def save(body, principal):
    current_principal(principal, admin=True)
    required = {"name", "prompt", "cadence", "hour", "minute", "day", "targetType", "targetId", "senderId", "enabled"}
    fields(body, required | {"id", "expectedVersion", "contentType", "sourceRef", "modelId", "executionMode", "thinkingLevel", "deliveryChannel"}, required)
    name = text(body["name"], "名称", 100)
    content_type = body.get("contentType", "text")
    source_ref = body.get("sourceRef", "")
    mode = body.get("executionMode", "open_analysis")
    if mode not in VALID_EXECUTION_MODES or (mode != "open_analysis" and content_type != "text"):
        raise AiError("执行模式无效")
    delivery_channel = body.get("deliveryChannel", "dingtalk")
    if not isinstance(delivery_channel, str) or delivery_channel not in VALID_DELIVERY_CHANNELS:
        raise AiError("投递渠道无效")
    model_id = body.get("modelId", "")
    if not isinstance(model_id, str) or (content_type != "text" and model_id):
        raise AiError("模型绑定无效")
    thinking_level = body.get("thinkingLevel", "")
    if not isinstance(thinking_level, str) or (content_type != "text" and thinking_level):
        raise AiError("思考强度无效")
    if not isinstance(content_type, str):
        raise AiError("投递内容类型无效")
    if content_type == "text":
        prompt = text(body["prompt"], "执行内容", 4000)
        if source_ref != "":
            raise AiError("文本任务不能指定文件或页面")
    elif content_type in {"screenshot", "report_file"}:
        if not isinstance(source_ref, str):
            raise AiError("媒体来源无效")
        prompt = text(body["prompt"], "附带文案", 4000, empty=True)
        if content_type == "report_file" and prompt:
            raise AiError("文件任务不执行 AI 指令")
        source_ref = identifier(source_ref) if content_type == "report_file" else source_ref
        if content_type == "screenshot" and source_ref not in scheduled_page_capture.PAGES:
            raise AiError("截图页面不在允许列表")
    else:
        raise AiError("投递内容类型无效")
    cadence = body["cadence"]
    if cadence not in ("daily", "weekly", "monthly"):
        raise AiError("周期无效")
    hour, minute, day = (integer(body[k], k, *bounds) for k, bounds in
        (("hour", (0, 23)), ("minute", (0, 59)), ("day", (1, 28))))
    if cadence == "weekly" and day > 7:
        raise AiError("星期必须在 1–7 之间")
    if body["targetType"] not in ("group", "person") or type(body["enabled"]) is not bool:
        raise AiError("目标或开关无效")
    target = dingtalk.opaque(body["targetId"], "目标 ID", 256)
    sender = dingtalk.opaque(body["senderId"], "执行账号 staffId")
    if mode in DETERMINISTIC_EXECUTION_MODES and body["targetType"] != "group":
        raise AiError("工作流巡检与自动播报任务必须投递到已批准的钉钉群，禁止配置为个人单聊", "access_denied", 403)
    if body["targetType"] == "person" and target != sender:
        raise AiError("个人投递只允许执行账号本人", "access_denied", 403)
    now = timezone.now()
    with mutation(principal):
        if "id" in body:
            row = m.AiDingTalkSchedule.objects.select_for_update().filter(pk=identifier(body["id"])).first()
            if not row:
                raise AiError("任务不存在", "not_found", 404)
            if row.execution_mode in PRIVATE_PERSONAL_MODES and row.owner_email.lower() != principal.email.lower():
                raise AiError("个人工作痕迹与 @我 归档定时任务仅允许创建人本人修改", "access_denied", 403)
            if integer(body.get("expectedVersion"), "expectedVersion") != row.version:
                raise AiError("任务已被修改，请刷新", "version_conflict", 409)
            row.version += 1
        else:
            if "expectedVersion" in body or m.AiDingTalkSchedule.objects.count() >= 100:
                raise AiError("任务数量已达上限或版本无效")
            row = m.AiDingTalkSchedule(id=uid("ding-schedule"), owner_email=principal.email.lower())
        # A dependency revocation cannot prevent stopping its existing task.
        if content_type == "report_file" and (body["enabled"] or (row.content_type, row.source_ref) != (content_type, source_ref)):
            report = reports.get(source_ref, principal)
            if report.workflow.status != "completed" or report.workflow.dry_run:
                raise AiError("报告尚未完成复核，不能定时投递", "conflict", 409)
        # Old clients may omit these fields when editing an existing task.
        # An explicit empty binding means resolve the default at each run.
        if "modelId" not in body and row.pk and row.model_id and content_type == "text":
            model_id = row.model_id
        if "executionMode" not in body and content_type == "text":
            mode = row.execution_mode
        if "thinkingLevel" not in body and row.pk and content_type == "text":
            thinking_level = row.thinking_level
        if "deliveryChannel" not in body and row.pk:
            delivery_channel = row.delivery_channel
        if (content_type != "text" or mode in DETERMINISTIC_EXECUTION_MODES) and delivery_channel != "dingtalk":
            raise AiError("非文本或确定性工作流定时任务仅支持钉钉投递渠道")
        if mode in PRIVATE_PERSONAL_MODES:
            work_trace_bridge.require_human_l1_admin(principal)
            if row.pk and row.owner_email.lower() != principal.email.lower():
                raise AiError("不能将他人创建的定时任务修改为个人工作痕迹或 @我 归档任务", "access_denied", 403)
            if body["targetType"] != "person" or target != sender:
                raise AiError("个人工作痕迹与 @我 归档任务仅允许投递给执行账号本人单聊", "access_denied", 403)
            if (
                body["enabled"]
                or not row.pk
                or row.sender_id != sender
                or row.execution_mode != mode
            ):
                _verify_work_trace_sender_binding(sender, principal)
        if mode in DETERMINISTIC_EXECUTION_MODES and body["targetType"] != "group":
            raise AiError("工作流巡检与自动播报任务必须投递到已批准的钉钉群，禁止配置为个人单聊", "access_denied", 403)
        if body["targetType"] == "group" and (
            body["enabled"]
            or (row.target_type, row.target_id) != ("group", target)
            or (mode in DETERMINISTIC_EXECUTION_MODES and row.execution_mode != mode)
        ):
            config = dingtalk_settings.read(principal)["config"]
            if not config["configured"] or not config["enabled"] or target not in {g["id"] for g in config["groups"] if g["enabled"]}:
                raise AiError("目标群尚未批准并启用", "access_denied", 403)
            if mode in DETERMINISTIC_EXECUTION_MODES:
                _validate_deterministic_group_binding("group", target, config, require_enabled_group=True)
        elif mode in DETERMINISTIC_EXECUTION_MODES and not row.pk:
            config = dingtalk_settings.read(principal)["config"]
            _validate_deterministic_group_binding("group", target, config, require_enabled_group=False)
        if model_id and (body["enabled"] or row.model_id != model_id):
            resolve_model(model_id)
        # A dependency revocation cannot prevent stopping its existing task:
        # only check when the task will actually run (enabled) or the bound
        # model/level is changing, never on a bare disable or an old client
        # that omits the field.
        if thinking_level and (body["enabled"] or row.model_id != model_id or row.thinking_level != thinking_level):
            # Validated against the model this task will actually run on (the
            # explicit binding, or the default resolved fresh at each run),
            # the same supported-level check chat.py's own thinkingLevel path
            # uses (thinking_levels_for_model).
            from .pi_native import thinking_levels_for_model
            if thinking_level not in thinking_levels_for_model(resolve_model(model_id or None)):
                raise AiError("当前模型不支持该思考强度")
        row.name, row.prompt, row.cadence = name, prompt, cadence
        row.content_type, row.source_ref = content_type, source_ref
        row.model_id, row.execution_mode, row.delivery_channel, row.thinking_level = model_id, mode, delivery_channel, thinking_level
        row.hour, row.minute, row.day = hour, minute, day
        row.target_type, row.target_id, row.sender_id = body["targetType"], target, sender
        row.enabled, row.updated_at = body["enabled"], now
        row.next_run_at = next_slot(cadence, hour, minute, day, now) if row.enabled else None
        row.save()
    return {"item": record(row)}


def run_now(body, principal):
    current_principal(principal, admin=True)
    fields(body, {"id", "expectedVersion"}, {"id", "expectedVersion"})
    with mutation(principal):
        row = m.AiDingTalkSchedule.objects.select_for_update().filter(pk=identifier(body["id"])).first()
        if not row or not row.enabled:
            raise AiError("任务未启用或不存在", "not_found", 404)
        if row.execution_mode in PRIVATE_PERSONAL_MODES and row.owner_email.lower() != principal.email.lower():
            raise AiError("个人工作痕迹与 @我 归档定时任务仅允许创建人本人立即执行", "access_denied", 403)
        if row.version != integer(body["expectedVersion"], "expectedVersion"):
            raise AiError("任务版本已变化", "version_conflict", 409)
        if m.AiDingTalkScheduleRun.objects.filter(schedule=row, status__in=["queued"] + list(IN_PROGRESS_STATUSES)).exists():
            raise AiError("任务已有待执行项", "conflict", 409)
        scheduled_at = timezone.now()
        previous = m.AiDingTalkScheduleRun.objects.filter(schedule=row).order_by("-scheduled_at").values_list("scheduled_at", flat=True).first()
        if previous and scheduled_at <= previous:
            scheduled_at = previous + timedelta(microseconds=1)
        run = m.AiDingTalkScheduleRun.objects.create(id=uid("ding-run"), schedule=row,
            schedule_version=row.version, scheduled_at=scheduled_at, status="queued")
    return {"id": run.id, "status": run.status}


def recover_interrupted():
    with mutation():
        stuck = m.AiDingTalkScheduleRun.objects.select_for_update().filter(status__in=IN_PROGRESS_STATUSES)
        for run in stuck:
            delivery = json.loads(run.stage_details_json).get("delivery", {}).get("observation", {})
            if run.status == "ready" and run.delivery_status == "running" and delivery.get("outcome") == "preparing":
                # This version only enters sending under the final wire fence.
                stage(run, "delivery", "failed", "dingtalk_preparation_interrupted",
                      observation={"stage": "preparation", "outcome": "not_sent"})
                run.status, run.error_code, run.completed_at = "failed", "dingtalk_preparation_interrupted", timezone.now()
                run.save(update_fields=["status", "error_code", "completed_at"])
            else:
                recover_interrupted_runs((run,), stage)


def stage(run, phase, status, code="", *, observation=None):
    details = json.loads(run.stage_details_json)
    item = details.setdefault(phase, {})
    stamp = timezone.now().isoformat()
    if status == "running":
        item.setdefault("startedAt", stamp)
    else:
        item["completedAt"] = stamp
    item["errorCode"] = code
    if observation is not None:
        item["observation"] = observation
    elif phase == "delivery" and status == "unknown" and "observation" in item:
        item["observation"]["outcome"] = "unknown"
    setattr(run, phase + "_status", status)
    run.stage_details_json = canonical(details)
    with mutation():
        run.save(update_fields=[phase + "_status", "stage_details_json"])


def model_snapshot(model):
    cfg = generation_options(model)
    return {"id": model.id, "name": model.name, "modelName": model.model_name,
        "version": model.version, "protocol": model.protocol, "adapterVersion": PROVIDER_ADAPTER_VERSION,
        "configurationDigest": digest([model.id, model.version, model.model_name, model.protocol,
            model.base_url, model.max_tokens, model.max_tool_rounds, model.max_total_tool_calls,
            model.reasoning_mode, model.temperature_milli, cfg]),
        "maxTokens": model.max_tokens, "maxToolRounds": model.max_tool_rounds,
        "maxTotalToolCalls": model.max_total_tool_calls, "taskTimeoutMs": cfg["taskTimeoutMs"],
        "contextWindowTokens": cfg["contextWindowTokens"]}


def _accepted_delivery(receipt):
    sha = receipt.get("receiptSha256") if isinstance(receipt, dict) else None
    if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or receipt.get("platform") != "dingtalk" or receipt.get("state") != "accepted"):
        raise AiError("未取得可确认的钉钉平台受理回执", "delivery_unknown", 503)
    return {**receipt.get("delivery", {}), "stage": "receipt", "outcome": "accepted",
            "receiptSha256": sha, "recipientObservation": "unavailable"}


def _deliver_to_ai_chat(row, run, principal, title: str, content: str, model_id: str | None) -> str:
    """Create a native web AiConversations thread (no AiDingTalkSession link) and bind run.conversation_id."""
    with mutation(principal):
        locked_run = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
        if locked_run.conversation_id:
            run.conversation_id = locked_run.conversation_id
            return locked_run.conversation_id
        now = timezone.now()
        clean_title = (str(title or row.name or "定时任务结果").strip() or "定时任务结果")[:120]
        local_slot = run.scheduled_at.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")
        trigger_text = f"【定时任务自动触发】{row.name}（计划时间：{local_slot} 上海）"
        conv = m.AiConversations.objects.create(
            id=uid("ai-conversation"),
            title=clean_title,
            model_id=(model_id or None),
            created_by=row.owner_email.lower(),
            created_at=now,
            updated_at=now,
        )
        m.AiConversationScopes.objects.create(
            conversation=conv,
            scope_json=canonical(principal.scope),
        )
        m.AiConversationWorkspace.objects.create(
            conversation=conv,
            module_key="ai",
            last_opened_at=now,
        )
        m.AiConversationMessages.objects.create(
            id=uid("ai-msg"),
            ordinal=1,
            conversation_id=conv.id,
            role="user",
            content=trigger_text,
            message_kind="message",
            execution_json="{}",
            created_at=now,
        )
        m.AiConversationMessages.objects.create(
            id=uid("ai-msg"),
            ordinal=2,
            conversation_id=conv.id,
            role="assistant",
            content=content,
            message_kind="message",
            execution_json=canonical({
                "scheduledRunId": run.id,
                "scheduleId": row.id,
                "executionMode": row.execution_mode,
            }),
            created_at=now,
        )
        locked_run.conversation_id = conv.id
        locked_run.save(update_fields=["conversation_id"])
        run.conversation_id = conv.id
        return conv.id


_SUMMARY_LIMIT = 12000


def _create_schedule_draft(
    *,
    action_kind: str,
    title: str,
    summary: str,
    payload: dict,
    principal,
) -> dict:
    from .project_models import AiConfirmedActionDraft

    clean_title = str(title)[:200]
    try:
        normalized_payload = action_drafts._validate_kind_payload(action_kind, payload)
        expected_digest = digest({"actionKind": action_kind, "title": clean_title, "payload": normalized_payload})
        existing = (
            AiConfirmedActionDraft.objects.filter(
                action_kind=action_kind,
                payload_digest=expected_digest,
                status="draft",
                expires_at__gt=timezone.now(),
            )
            .order_by("-created_at")
            .first()
        )
        if existing is not None:
            return action_drafts.draft_record(existing)
    except AiError:
        pass
    created = action_drafts.create_draft(
        {
            "actionKind": action_kind,
            "title": clean_title,
            "summary": str(summary)[:_SUMMARY_LIMIT],
            "payload": payload,
            "sourceChannel": "dingtalk",
        },
        principal,
        summary_limit=_SUMMARY_LIMIT,
    )
    return created["item"]


def _format_draft_confirm_block(draft_item: dict) -> list[str]:
    code = draft_item.get("confirmCode") or ""
    return [
        f"· 【{draft_item['title']}】（确认码：{code}）",
        f"  {draft_item.get('summary') or ''}".strip(),
        f"  群内请回复「@志高助手 确认 {code}」（私聊直接回复「确认 {code}」）；取消请回复「@志高助手 取消 {code}」。",
    ]


# plain_reply cuts a reply longer than 3000 characters down to its first 2900.
_VISIBLE_REPLY_CHARS = 2900
_CUT_NOTE = "…（内容过长，这里只显示开头）"
_NO_CODE_NOTE = "内容太长，钉钉里放不下全文，这里不给确认码。请在 15 分钟内到网页 AI 助手的待确认动作里看完全文再确认。"
# Only the task's creator sees the draft on the web, so a group is told whom it is for. Not longer
# than the note it replaces: the push has already been sized.
_GROUP_NO_CODE_NOTE = "内容太长，钉钉里放不下全文，这里不给确认码。请任务创建人 15 分钟内到网页待确认动作里看全文再确认。"


def _shortened(value: str, room: int) -> str:
    if len(value) <= room:
        return value
    head = value[:max(0, room - len(_CUT_NOTE))]
    line_end = head.rfind("\n")
    return (head[:line_end] if line_end > len(head) // 2 else head) + _CUT_NOTE


def _compose_push(before: list[str], drafts: list[dict], after: list[str] = (), heading: str = "") -> str:
    """A scheduled message sized so that plain_reply never cuts it.

    A draft appears whole, summary and code, or without a code. Only plain
    information is ever shortened, and it says so.
    """
    head_text = dingtalk.defuse("\n".join(before))
    tail_text = dingtalk.defuse("\n".join(after))
    heading = dingtalk.defuse(heading)
    blocks = [dingtalk.defuse(f"· 【{d['title']}】{_NO_CODE_NOTE}") for d in drafts]
    withheld = []
    used = len(heading) + sum(len(block) + 1 for block in blocks)
    for index, draft in enumerate(drafts):
        whole = dingtalk.defuse("\n".join(_format_draft_confirm_block(draft)))
        extra = len(whole) - len(blocks[index])
        # Room is kept for the notes of the shortened information around the drafts.
        # A draft found again may have been left without a code last time.
        if draft.get("confirmCode") != "" and used + extra <= _VISIBLE_REPLY_CHARS - 4 * len(_CUT_NOTE):
            blocks[index], used = whole, used + extra
        else:
            withheld.append(index)
    action_drafts.withhold_codes(drafts[index].get("id") for index in withheld)
    room = _VISIBLE_REPLY_CHARS - used - 4
    tail_text = _shortened(tail_text, max(len(_CUT_NOTE), room))
    room -= len(tail_text)
    head_text = _shortened(head_text, max(len(_CUT_NOTE), room))
    room -= len(head_text)
    for index in withheld:
        summary = dingtalk.defuse(str(drafts[index].get("summary") or ""))
        if summary and room > len(_CUT_NOTE) + 80:
            shown = _shortened(summary, room // len(withheld) - 1)
            blocks[index] += "\n" + shown
            room -= len(shown) + 1
    return "\n".join(part for part in (head_text, heading, *blocks, tail_text) if part)


def _with_answer_drafts(content: str, answer: dict, principal) -> str:
    """Cards for the drafts a scheduled analysis prepared: the model is given no code to pass on."""
    from .project_models import AiConfirmedActionDraft

    rows = AiConfirmedActionDraft.objects.filter(
        id__in=answer.get("draftIds") or [], owner_email=principal.email.lower(), status="draft",
    ).order_by("created_at")
    drafts = [action_drafts.draft_record(row) for row in rows]
    return _compose_push([content], drafts) if drafts else content


def _withhold_run_codes(principal, session, run, draft_ids=None, shown: str = "") -> None:
    """Drafts this run made whose code its message does not carry were never given one."""
    dingtalk._withhold_unshown_codes(principal.email, session.external_conversation_id, run.created_at,
                                     draft_ids, shown, run_id=run.id)


def _split_finance_candidates(header: str, candidates: list[dict]) -> tuple[list[dict], list[str]]:
    """(candidates to draft, file names to handle on the data import page).

    Confirming a draft that carries a removal token deletes data, so it gets a
    confirm code only when its whole removal list is inside the visible part of
    the reply. Such drafts go first; the rest keep their order behind them.
    """
    removing = [c for c in candidates if c["payload"].get("confirmRemovalToken")]
    names = [str(c.get("fileName") or "workbook.xlsx") for c in removing]
    used = len(header) + len(_finance_import_page_line(names)) + 1
    shown, deferred = [], []
    for cand, name in zip(removing, names):
        block = _format_draft_confirm_block({
            "title": str(cand.get("title") or f"钉盘财报导入确认：{name}")[:200],
            "summary": str(cand.get("summary") or ""),
            "confirmCode": "XXXXXXXX",
        })
        size = len("\n".join(block)) + 1
        if used + size <= _VISIBLE_REPLY_CHARS:
            used += size
            shown.append(cand)
        else:
            deferred.append(name)
    return shown + [c for c in candidates if not c["payload"].get("confirmRemovalToken")], deferred


def _finance_import_page_line(names: list[str]) -> str:
    files = "、".join(f"《{name}》" for name in names)
    return (
        f"以下 {len(names)} 份比系统已有数据少，名单在这条消息里显示不全，不能在钉钉确认，"
        f"请到数据导入页上传核对：{files}"
    )


_SAFE_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9._:=+-]{1,160}$")
_WEEKLY_DRIVE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_WEEKLY_LOCAL_PATH_PREFIXES = (
    "/tmp/",
    "/var/",
    "/private/",
    "/users/",
    "/home/",
    "/opt/",
    "/etc/",
    "/library/",
    "/volumes/",
    "/system/",
)
_WEEKLY_DRIVE_FORBIDDEN_TOKENS = (
    "http://",
    "https://",
    "http:",
    "https:",
    "?",
    "&",
    "signature",
    "token",
    "accesskey",
    "expires",
    "credential",
    "secret",
    "x-oss-",
)
_WEEKLY_DRIVE_PATH_EXTRA_FORBIDDEN_TOKENS = ("://", "file:")
_WEEKLY_DRIVE_PATH_FORBIDDEN_PREFIXES = ("//", "#", "~/")
_WEEKLY_LOCAL_TEMP_MARKERS = ("teruisi-netshop-weekly-", "teruisi-dws-up-", "teruisi-dws-upload-")


def _sanitize_weekly_drive_id(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        value = str(value)
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate or candidate.startswith("-") or ".." in candidate:
        return ""
    if not _SAFE_DRIVE_ID_RE.fullmatch(candidate):
        return ""
    if re.search(r"=[^=]", candidate):
        return ""
    lowered = candidate.lower()
    if any(tok in lowered for tok in _WEEKLY_DRIVE_FORBIDDEN_TOKENS):
        return ""
    return candidate


def _sanitize_weekly_drive_folder_path(value: object) -> str:
    if not isinstance(value, str):
        return ""
    candidate = _WEEKLY_DRIVE_CTRL_RE.sub("", value).strip()
    if not candidate or "\n" in candidate or "\r" in candidate or "\t" in candidate:
        return ""
    if candidate.startswith(_WEEKLY_DRIVE_PATH_FORBIDDEN_PREFIXES):
        return ""
    if "\\" in candidate or ".." in candidate or re.match(r"^[A-Za-z]:[/\\]", candidate):
        return ""
    lowered = candidate.lower()
    if any(lowered.startswith(prefix) or lowered == prefix.rstrip("/") for prefix in _WEEKLY_LOCAL_PATH_PREFIXES):
        return ""
    if any(marker in lowered for marker in _WEEKLY_LOCAL_TEMP_MARKERS):
        return ""
    if any(tok in lowered for tok in (*_WEEKLY_DRIVE_FORBIDDEN_TOKENS, *_WEEKLY_DRIVE_PATH_EXTRA_FORBIDDEN_TOKENS)):
        return ""
    return candidate[:160]


def _extract_safe_weekly_drive_archive(
    source: object,
    *,
    requested_folder_id: str | None = None,
) -> dict[str, str]:
    layers: list[dict] = []
    seen: set[int] = set()
    if isinstance(source, dict):
        queue: list[tuple[dict, int]] = [(source, 0)]
        while queue:
            current, depth = queue.pop(0)
            obj_id = id(current)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            layers.append(current)
            if depth >= 6:
                continue
            for sub_key in ("receipt", "result", "data", "entry", "dentry", "node", "file", "upload", "folder"):
                sub_val = current.get(sub_key)
                if isinstance(sub_val, dict) and id(sub_val) not in seen:
                    queue.append((sub_val, depth + 1))

    def _pick(keys: tuple[str, ...], sanitizer) -> str:
        for key in keys:
            for layer in layers:
                if key in layer:
                    cleaned = sanitizer(layer.get(key))
                    if cleaned:
                        return cleaned
        return ""

    node_id = _pick(("nodeId", "dentryId", "fileId", "dentryUuid", "id"), _sanitize_weekly_drive_id)
    folder_id = _pick(("folderId", "parentId", "parentDentryId", "dirId"), _sanitize_weekly_drive_id)
    if not folder_id and requested_folder_id is not None:
        folder_id = _sanitize_weekly_drive_id(requested_folder_id)
    space_id = _pick(("spaceId", "driveSpaceId"), _sanitize_weekly_drive_id)
    folder_path = _pick(
        ("folderPath", "directoryPath", "parentPath", "dirPath", "spacePath", "folderName", "parentName"),
        _sanitize_weekly_drive_folder_path,
    )

    base_label = folder_path or ("指定钉盘目录" if folder_id else "钉盘默认归档目录")
    id_parts: list[str] = []
    if folder_id:
        id_parts.append(f"目录ID: {folder_id}")
    if node_id:
        id_parts.append(f"节点ID: {node_id}")
    if space_id:
        id_parts.append(f"空间ID: {space_id}")
    display_text = f"{base_label}（{' | '.join(id_parts)}）" if id_parts else base_label
    return {
        "folderPath": folder_path,
        "folderId": folder_id,
        "nodeId": node_id,
        "spaceId": space_id,
        "displayText": display_text,
    }


def _extract_netshop_weekly_report_payload(prompt_text: str) -> dict:
    cleaned = (prompt_text or "").strip()
    m_folder = re.search(r"(?<![A-Za-z0-9_])folderId\s*[:=：]\s*([^\s,，;；。\)）\]】\"'\n]+)", cleaned, re.I)
    if m_folder:
        safe_id = _sanitize_weekly_drive_id(m_folder.group(1))
        if safe_id:
            return {"folderId": safe_id}
    env_folder = _sanitize_weekly_drive_id(os.environ.get("TERUISI_NETSHOP_WEEKLY_DRIVE_FOLDER_ID", ""))
    if env_folder:
        return {"folderId": env_folder}
    return {}


def _extract_finance_poll_payload(prompt_text: str) -> dict:
    out: dict = {}
    cleaned = (prompt_text or "").strip()
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                for key in ("folderId", "query", "maxFiles"):
                    if parsed.get(key) not in (None, ""):
                        out[key] = parsed[key]
        except ValueError:
            pass
    if "folderId" not in out:
        m_folder = re.search(r"(?:folderId|目录ID)\s*[:=：]\s*([A-Za-z0-9._:=+-]{1,200})", cleaned, re.I)
        if m_folder:
            out["folderId"] = m_folder.group(1).strip()
    if "query" not in out:
        m_query = re.search(r"(?:query|关键词)\s*[:=：]\s*([^\s,，;；\n]{1,100})", cleaned, re.I)
        if m_query:
            out["query"] = m_query.group(1).strip()
    if not out.get("folderId"):
        env_folder = os.environ.get("TERUISI_FINANCE_DRIVE_FOLDER_ID", "").strip()
        if env_folder:
            out["folderId"] = env_folder
    if not out.get("folderId") and not out.get("query"):
        out["query"] = os.environ.get("TERUISI_FINANCE_DRIVE_QUERY", "").strip() or "财报"
    return out


def _collect_exclusion_drafts_from_scan(scan_res: dict, local_date, principal) -> list[dict]:
    created_drafts: list[dict] = []
    if not isinstance(scan_res, dict):
        return created_drafts
    raw_drafts = scan_res.get("drafts")
    if isinstance(raw_drafts, list):
        for cand in raw_drafts[:10]:
            if not isinstance(cand, dict):
                continue
            payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else (cand if cand.get("exclusions") else None)
            if not isinstance(payload, dict):
                continue
            created_drafts.append(
                _create_schedule_draft(
                    action_kind="netshop_exclusion_draft",
                    title=str(cand.get("title") or f"网店异常单剔除确认（{local_date.isoformat()}）"),
                    summary=str(cand.get("summary") or "检测到吉客云特殊标记或刷刷仓异常订单"),
                    payload=payload,
                    principal=principal,
                )
            )
        return created_drafts

    single_draft = scan_res.get("draft")
    if isinstance(single_draft, dict) and isinstance(single_draft.get("payload"), dict):
        created_drafts.append(
            _create_schedule_draft(
                action_kind="netshop_exclusion_draft",
                title=str(single_draft.get("title") or f"网店异常单剔除确认（{local_date.isoformat()}）"),
                summary=str(single_draft.get("summary") or "检测到吉客云特殊标记或刷刷仓异常订单"),
                payload=single_draft["payload"],
                principal=principal,
            )
        )
        return created_drafts

    candidates = scan_res.get("candidates")
    if isinstance(candidates, list) and candidates:
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for item in candidates[:50]:
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "").strip()
            shop = str(item.get("shopName") or item.get("shop_name") or "").strip()
            bdate = str(item.get("businessDate") or item.get("business_date") or "").strip()
            if not (plat and shop and bdate):
                continue
            grouped.setdefault((plat, shop, bdate), []).append({
                "platform": plat,
                "shopName": shop,
                "businessDate": bdate,
                "codeType": str(item.get("codeType") or item.get("code_type") or "sku"),
                "code": str(item.get("code") or ""),
                "salesDeductCents": int(item.get("salesDeductCents") or item.get("sales_deduct_cents") or 0),
                "qtyDeduct": int(item.get("qtyDeduct") or item.get("qty_deduct") or 0),
                "uvDeduct": int(item.get("uvDeduct") or item.get("uv_deduct") or 0),
                "buyersDeduct": int(item.get("buyersDeduct") or item.get("buyers_deduct") or 0),
                "adSpendDeductCents": int(item.get("adSpendDeductCents") or item.get("ad_spend_deduct_cents") or 0),
                "triggerSource": str(item.get("triggerSource") or item.get("trigger_source") or "jackyun_flag"),
                "note": str(item.get("note") or ""),
            })
        for (plat, shop, bdate), items in list(grouped.items())[:10]:
            total_yuan = sum(i["salesDeductCents"] for i in items) / 100.0
            created_drafts.append(
                _create_schedule_draft(
                    action_kind="netshop_exclusion_draft",
                    title=f"网店异常单剔除确认 · {shop}（{bdate}）",
                    summary=f"吉客云标记/刷刷仓异常候选 {len(items)} 条，拟冲减销售额 ¥{total_yuan:,.2f}",
                    payload={"exclusions": items},
                    principal=principal,
                )
            )
    return created_drafts


def _run_deterministic_schedule(row, run, principal, channel_guard, session=None):
    """Execute a deterministic Stage 2/3 schedule mode without invoking any LLM."""
    mode = row.execution_mode
    local_now = run.scheduled_at.astimezone(SHANGHAI)
    local_date = local_now.date()

    if mode == "ops_daily_gap_reconcile":
        res = system_actions.run_ops_daily_gap_reconcile(
            {"date": local_date.isoformat(), "dryRun": True, "commitDigest": False},
            principal,
        )
        channel_guard()
        facts = {
            "mode": mode,
            "date": res.get("date"),
            "status": res.get("status"),
            "shouldNotify": bool(res.get("shouldNotify")),
            "gapDigest": res.get("gapDigest"),
            "counts": res.get("counts"),
        }
        # One line goes out every day, also with no gap or the same gap as last time, so
        # a silent noon means the computer or a service is down. The digest is still
        # committed only for a result that was not reported before.
        text = str(res.get("dailyText") or res.get("digestText") or "")
        if not text:
            return "schedule_no_alerts", facts, "", None, {}
        extra = {}
        if res.get("shouldNotify"):
            commit_body: dict = {"date": local_date.isoformat(), "dryRun": False, "commitDigest": True}
            if isinstance(res.get("gapDigest"), str) and res["gapDigest"].strip():
                commit_body["ackDigest"] = res["gapDigest"].strip()
                if isinstance(res.get("counts"), dict):
                    commit_body["counts"] = res["counts"]
            extra = {"postDeliveryCommit": ("ops_daily_gap_reconcile", commit_body)}
        return None, facts, dingtalk.plain_reply(text, truncate=True), None, extra

    if mode == "ops_jackyun_link_check":
        res = system_actions.run_ops_jackyun_link_check(
            {"date": local_date.isoformat(), "dryRun": True, "commitDigest": False},
            principal,
        )
        channel_guard()
        yesterday = (local_date - timedelta(days=1)).isoformat()
        excl_drafts: list[dict] = []
        excl_scan_error: str | None = None
        try:
            scan_res = system_actions.scan_netshop_exclusions(
                {"startDate": yesterday, "endDate": yesterday, "createActionDrafts": False},
                principal,
            )
            excl_drafts = _collect_exclusion_drafts_from_scan(scan_res, local_date - timedelta(days=1), principal)
        except Exception as exc:
            excl_scan_error = (str(exc).strip() or type(exc).__name__)[:200]
            logger.warning(
                "ops_jackyun_link_check netshop exclusion scan failed for %s: %s",
                yesterday,
                excl_scan_error,
            )
            excl_drafts = []
        facts = {
            "mode": mode,
            "date": res.get("date"),
            "status": res.get("status"),
            "shouldNotify": bool(res.get("shouldNotify")) or bool(excl_drafts) or bool(excl_scan_error),
            "digestHash": res.get("digestHash"),
            "counts": res.get("counts"),
            "createdDraftIds": [d["id"] for d in excl_drafts],
            **({"exclusionScanWarning": excl_scan_error} if excl_scan_error else {}),
        }
        if not res.get("shouldNotify") and not excl_drafts and not excl_scan_error:
            return "schedule_no_alerts", facts, "", None, {}
        digest_parts = [str(res["digestText"])] if res.get("shouldNotify") and res.get("digestText") else []
        heading = f"【网店异常订单自动扫描 · {yesterday}】发现待确认剔除草稿 {len(excl_drafts)} 份" if excl_drafts else ""
        warnings = [
            f"【网店异常订单自动扫描告警 · {yesterday}】扫描异常：{excl_scan_error}（请人工复核网店写入服务或稍后重试）"
        ] if excl_scan_error else []
        extra = {}
        if res.get("shouldNotify"):
            commit_body = {"date": local_date.isoformat(), "dryRun": False, "commitDigest": True}
            if isinstance(res.get("digestHash"), str) and res["digestHash"].strip():
                commit_body["ackDigest"] = res["digestHash"].strip()
                counts_dict = res.get("counts") if isinstance(res.get("counts"), dict) else {}
                commit_body["issueCount"] = sum(int(v) for v in counts_dict.values() if type(v) is int and v >= 0)
            extra = {"postDeliveryCommit": ("ops_jackyun_link_check", commit_body)}
        content = _compose_push(digest_parts, excl_drafts, warnings, heading)
        return None, facts, dingtalk.plain_reply(content, truncate=True), None, extra

    if mode == "market_benchmark_sentinel":
        res = system_actions.run_market_benchmark_sentinel(principal)
        channel_guard()
        facts = {
            "mode": mode,
            "asOfDate": res.get("asOfDate"),
            "groupsScanned": res.get("groupsScanned"),
            "anomalyCount": res.get("anomalyCount"),
            "insufficientCount": res.get("insufficientCount"),
        }
        # 数据不够没比也要说，否则会以为没有变化。
        if not int(res.get("anomalyCount") or 0) and not int(res.get("insufficientCount") or 0):
            return "schedule_no_alerts", facts, "", None, {}
        return None, facts, dingtalk.plain_reply(str(res.get("digest") or ""), truncate=True), None, {}

    if mode == "daily_sales_report":
        now_sh = timezone.now().astimezone(SHANGHAI)
        deadline_sh = datetime.combine(now_sh.date(), dt_time(12, 30), tzinfo=SHANGHAI)
        force_due_to_deadline = (deadline_sh - now_sh).total_seconds() < 60
        report_date = local_date - timedelta(days=1)
        req_payload: dict = {"date": report_date.isoformat()}
        if force_due_to_deadline:
            req_payload["force"] = True
        res = system_actions.run_daily_sales_report(req_payload, principal)
        channel_guard()
        facts = {
            "mode": mode,
            "date": res.get("date"),
            "status": res.get("status"),
            "completeness": res.get("completeness"),
            "missingSources": res.get("missingSources") or [],
            "forcedAtDeadline": force_due_to_deadline,
        }
        if res.get("status") == "waiting":
            deadline_str = str((res.get("readiness") or {}).get("deadline") or "12:30")
            return "waiting_completeness", facts, "", None, {"deadline": deadline_str}
        png_b64 = res.get("pngBase64")
        if isinstance(png_b64, str) and png_b64:
            try:
                png_bytes = base64.b64decode(png_b64, validate=True)
            except Exception as err:
                raise AiError("销售额日报返回的 PNG 图片编码无效", "daily_sales_report_invalid_png", 502) from err
        elif isinstance(res.get("png"), (bytes, bytearray)):
            png_bytes = bytes(res["png"])
        else:
            raise AiError("销售额日报未返回有效 PNG 图片数据", "daily_sales_report_invalid_png", 502)
        missing_labels = (res.get("readiness") or {}).get("missingLabels") or []
        warn = f"\n（缺数提示：{'、'.join(str(x) for x in missing_labels)}）" if missing_labels else ""
        caption = dingtalk.plain_reply(f"【自品牌项目组 销售额日报表 · {res['date']}】{warn}", truncate=True)
        attachment = (png_bytes, f"销售额日报-{res['date']}.png", "image")
        return None, facts, caption, attachment, {}

    if mode == "netshop_weekly_report":
        weekly_req = _extract_netshop_weekly_report_payload(row.prompt)
        res = system_actions.run_netshop_weekly_report(weekly_req, principal)
        channel_guard()
        meta = res.get("meta") or {}
        requested_folder_id = weekly_req.get("folderId")
        raw_archive = res.get("driveArchive")
        raw_upload = res.get("driveUpload")
        if isinstance(raw_archive, dict):
            safe_archive = _extract_safe_weekly_drive_archive(raw_archive, requested_folder_id=requested_folder_id)
        elif isinstance(raw_upload, dict):
            safe_archive = _extract_safe_weekly_drive_archive(raw_upload, requested_folder_id=requested_folder_id)
        else:
            safe_archive = _extract_safe_weekly_drive_archive({}, requested_folder_id=requested_folder_id)
        archive_display = safe_archive.get("displayText") or "钉盘默认归档目录"
        facts = {
            "mode": mode,
            "status": res.get("status"),
            "filename": res.get("filename"),
            "sizeBytes": res.get("sizeBytes"),
            "sha256": res.get("sha256"),
            "driveArchive": safe_archive,
        }
        lines = [
            f"【网店周会 Excel 归档 · {meta.get('endDate', local_date.isoformat())}】",
            f"范围：{meta.get('scopeLabel', '全店')} | 覆盖周数：{meta.get('weeks', 0)}",
            f"文件：{res.get('filename')}（{res.get('sizeBytes', 0)} 字节）",
            f"钉盘归档：{archive_display}",
            f"SHA-256：{str(res.get('sha256') or '')[:16]}",
        ]
        return None, facts, dingtalk.plain_reply("\n".join(lines), truncate=True), None, {}

    if mode == "cs_weekly_insights":
        res = system_actions.run_cs_weekly_insights(principal)
        channel_guard()
        facts = {
            "mode": mode,
            "weekStart": res.get("weekStart"),
            "weekEnd": res.get("weekEnd"),
            "excludedCount": res.get("excludedCount"),
            "summary": res.get("summary"),
        }
        return None, facts, dingtalk.plain_reply(str(res.get("markdown") or ""), truncate=True), None, {}

    if mode == "finance_drive_poll":
        poll_req = _extract_finance_poll_payload(row.prompt)
        res = system_actions.poll_finance_drive(poll_req, principal)
        channel_guard()
        candidates = res.get("drafts") or []
        rejected = res.get("rejectedFiles") or []
        created_drafts = []
        candidates = [c for c in candidates if isinstance(c, dict) and isinstance(c.get("payload"), dict)]
        # Header with the counts at their widest, only to measure its length.
        candidates, deferred = _split_finance_candidates(
            f"【钉盘财报轮询预检 · {local_date.isoformat()}】发现待确认 99 份，预检未通过 99 份",
            candidates,
        )
        for cand in candidates:
            created_drafts.append(
                _create_schedule_draft(
                    action_kind="finance_workbook_import_draft",
                    title=str(cand.get("title") or f"钉盘财报导入确认：{cand.get('fileName') or 'workbook.xlsx'}"),
                    summary=str(cand.get("summary") or ""),
                    payload=cand["payload"],
                    principal=principal,
                )
            )
        facts = {
            "mode": mode,
            "polledCount": res.get("polledCount", 0),
            "skippedSeenCount": res.get("skippedSeenCount", 0),
            "createdDraftIds": [d["id"] for d in created_drafts],
            "rejectedCount": len(rejected),
        }
        if not created_drafts and not rejected and not deferred:
            return "schedule_no_alerts", facts, "", None, {}
        lines = [f"【钉盘财报轮询预检 · {local_date.isoformat()}】发现待确认 {len(created_drafts)} 份，预检未通过 {len(rejected)} 份"]
        if deferred:
            lines.append(_finance_import_page_line(deferred))
        rejections = [f"· 预检拒绝：{rej.get('fileName')}（{rej.get('errors')}）" for rej in rejected[:5]]
        content = _compose_push(lines, created_drafts, rejections)
        return None, facts, dingtalk.plain_reply(content, truncate=True), None, {}

    if mode == "inventory_replenishment_summary":
        res = system_actions.fetch_replenishment_summary({"asOfDate": local_date.isoformat()}, principal)
        channel_guard()
        draft_item = None
        if not res.get("locked") and res.get("canDispatch") and res.get("items"):
            summary_text = str(res.get("summaryText") or "")
            draft_item = _create_schedule_draft(
                action_kind="replenishment_dispatch_draft",
                title=f"09:15 自营全仓备货派单确认（{res.get('asOfDate', local_date.isoformat())}）",
                summary=summary_text,
                payload={
                    "asOfDate": res["asOfDate"],
                    "items": res["items"],
                    "payloadSha256": res["payloadSha256"],
                    "expectedSha256": res["payloadSha256"],
                },
                principal=principal,
            )
        facts = {
            "mode": mode,
            "asOfDate": res.get("asOfDate"),
            "locked": bool(res.get("locked")),
            "canDispatch": bool(res.get("canDispatch")),
            "totals": res.get("totals"),
            "draftId": draft_item["id"] if draft_item else None,
        }
        if draft_item:
            # The draft's summary is the whole summary text, so the card carries it.
            return None, facts, dingtalk.plain_reply(_compose_push([], [draft_item]), truncate=True), None, {}
        summary_text = str(res.get("summaryText") or "").strip()
        if not summary_text:
            return "schedule_no_alerts", facts, "", None, {}
        return None, facts, dingtalk.plain_reply(summary_text, truncate=True), None, {}

    if mode == "jzt_daily_patrol":
        res = system_actions.run_jzt_patrol({"asOf": local_date.isoformat()}, principal)
        advice = jzt_advice_push.monday_section(principal, local_date)
        channel_guard()
        runs = res.get("runs") or []
        created_drafts = []
        run_lines = []
        for r in runs:
            if not isinstance(r, dict):
                continue
            shop = r.get("shopName") or ""
            status = r.get("status") or ""
            is_dry = bool(r.get("dryRun"))
            neg_draft = r.get("negativeDraft")
            blocked_cnt = len(r.get("blockedProtectedTerms") or [])
            fuse_info = r.get("fuse") or {}
            roi_info = r.get("matureRoi") or {}
            roi_val = roi_info.get("maturedRoi")
            roi_txt = f"{float(roi_val):.2f}" if roi_val is not None else "未知"
            run_lines.append(
                f"· {shop}：状态={status}（{'影子模式' if is_dry else '实盘模式'}）"
                f" | 成熟ROI={roi_txt} | 熔断="
                f"{'是' if fuse_info.get('fused') else '本应熔断（试算未生效）' if fuse_info.get('wouldFuse') else '否'}"
                f" | 保护词拦截={blocked_cnt}"
            )
            if not is_dry and status == "pending_confirm" and isinstance(neg_draft, dict) and isinstance(neg_draft.get("payload"), dict):
                draft_item = _create_schedule_draft(
                    action_kind="jzt_negative_keyword_draft",
                    title=str(neg_draft.get("title") or f"京准通否词工单草稿 · {shop}"),
                    summary=str(neg_draft.get("summary") or ""),
                    payload=neg_draft["payload"],
                    principal=principal,
                )
                created_drafts.append(draft_item)
        facts = {
            "mode": mode,
            "patrolDate": res.get("patrolDate"),
            "runCount": res.get("runCount", len(runs)),
            "createdDraftIds": [d["id"] for d in created_drafts],
        }
        if not runs and not advice:
            return "schedule_no_alerts", facts, "", None, {}
        lines = [f"【京准通每日巡检 · {res.get('patrolDate', local_date.isoformat())}】共巡检 {len(runs)} 店", *run_lines] if runs else []
        after = [("\n" + advice) if (lines or created_drafts) else advice] if advice else ()
        content = _compose_push(lines, created_drafts, after=after)
        return None, facts, dingtalk.plain_reply(content, truncate=True), None, {}

    if mode == shop_followup.MODE:
        return shop_followup.run_schedule(row, run, principal, channel_guard, session)

    raise AiError(f"不支持的定时执行模式：{mode}", "invalid_request", 400)


def _admit_due_schedules(now):
    """Claim all schedules due at `now` in one transaction so same-minute siblings
    are admitted on time instead of starving past the 5-minute window behind an earlier slow run."""
    due_rows = list(
        m.AiDingTalkSchedule.objects.select_for_update()
        .filter(enabled=True, next_run_at__lte=now)
        .order_by("next_run_at", "id")[:100]
    )
    admitted_denied = False
    for row in due_rows:
        slot = row.next_run_at
        row.next_run_at = next_slot(row.cadence, row.hour, row.minute, row.day, now)
        row.save(update_fields=["next_run_at"])
        if is_missed_window(now, slot, timedelta(minutes=5)):
            skipped, created = claim_slot(
                m.AiDingTalkScheduleRun.objects,
                owner_field="schedule",
                owner_value=row,
                slot_field="scheduled_at",
                slot_value=slot,
                defaults={
                    "id": uid("ding-run"),
                    "schedule_version": row.version,
                    "status": "denied",
                    "error_code": "missed_window",
                    "completed_at": now,
                },
            )
            if created:
                for phase in DEFAULT_PHASES:
                    stage(skipped, phase, "not_required", "missed_window")
            admitted_denied = True
        else:
            claim_slot(
                m.AiDingTalkScheduleRun.objects,
                owner_field="schedule",
                owner_value=row,
                slot_field="scheduled_at",
                slot_value=slot,
                defaults={
                    "id": uid("ding-run"),
                    "schedule_version": row.version,
                    "status": "queued",
                    "created_at": now,
                },
            )
    return admitted_denied


def step(config_reader, sender, media_sender=None, *, min_dispatch_interval_seconds=0):
    """Called by the singleton Stream receiver; a slot is never replayed after dispatch."""
    if not config_reader()["enabled"]:
        return False
    with mutation():
        now = timezone.now()
        admitted_denied = _admit_due_schedules(now)
        run = m.AiDingTalkScheduleRun.objects.select_for_update().filter(status="queued").order_by("created_at", "id").first()
        if run:
            admitted_on_time = (
                run.created_at is not None
                and not is_missed_window(run.created_at, run.scheduled_at, timedelta(minutes=5))
            )
            # An on-time sibling queued alongside another same-minute task gets up to 20 min
            # to start; late-created or overdue runs keep the strict 5-minute no-backlog cutoff.
            window = timedelta(minutes=20) if admitted_on_time else timedelta(minutes=5)
            if is_missed_window(now, run.scheduled_at, window):
                run.status, run.error_code, run.completed_at = "denied", "missed_window", now
                run.save(update_fields=["status", "error_code", "completed_at"])
                for phase in DEFAULT_PHASES:
                    stage(run, phase, "not_required", "missed_window")
                return True
            if min_dispatch_interval_seconds > 0:
                recent = (
                    m.AiDingTalkScheduleRun.objects.filter(
                        status__in=("sent", "failed", "unknown"),
                        completed_at__isnull=False,
                    )
                    .order_by("-completed_at")
                    .first()
                )
                if recent is not None:
                    elapsed = (now - recent.completed_at).total_seconds()
                    remaining_window = (run.scheduled_at + window - now).total_seconds()
                    # Space back-to-back same-minute schedules politely so they do not
                    # hit DingTalk API or the default model within the same second,
                    # while never risking a missed-window cutoff.
                    if 0 <= elapsed < min_dispatch_interval_seconds and remaining_window > min_dispatch_interval_seconds + 60:
                        return False
            run.status = "running"
            run.save(update_fields=["status"])
        else:
            return admitted_denied
    row = run.schedule
    version, target = run.schedule_version, (row.target_type, row.target_id, row.sender_id, row.delivery_channel)
    def live():
        row.refresh_from_db()
        if not row.enabled or row.version != version or (row.target_type, row.target_id, row.sender_id, row.delivery_channel) != target:
            raise AiError("任务配置已变化", "access_denied", 403)
        current_principal(Principal(row.owner_email, row.owner_email, "admin", None), admin=True, background=True)
        config = config_reader()
        if row.target_type == "group" and row.target_id not in {g["id"] for g in config["groups"]}:
            raise AiError("目标群已撤销", "access_denied", 403)
        if row.execution_mode in PRIVATE_PERSONAL_MODES and (row.target_type != "person" or row.target_id != row.sender_id):
            raise AiError("个人工作痕迹与 @我 归档任务仅允许投递给执行账号本人单聊", "access_denied", 403)
        if row.execution_mode in DETERMINISTIC_EXECUTION_MODES:
            _validate_deterministic_group_binding(row.target_type, row.target_id, config)
        return config, dingtalk.principal_for(config, row.sender_id)
    active_phase = None
    bound_model = None
    snapshot = None
    facts = None
    trace_facts = None
    mention_facts = None
    ai_chat_content = ""
    ai_chat_title = f"{row.name}（{run.scheduled_at.astimezone(SHANGHAI).strftime('%Y-%m-%d')}）"
    post_delivery_commit = None
    principal = session = None
    try:
        config, principal = live()
        if (row.content_type != "text" or row.execution_mode in PRIVATE_PERSONAL_MODES) and (
            principal.email.lower() != row.owner_email.lower() or principal.role != "admin" or principal.scope is not None
        ):
            raise AiError("媒体或个人工作痕迹与 @我 归档任务只允许创建管理员本人无范围限制的绑定账号执行", "access_denied", 403)
        if row.execution_mode in PRIVATE_PERSONAL_MODES:
            work_trace_bridge.require_human_l1_admin(principal)
        session_key = digest(["schedule", config, row.id, version, run.id, row.sender_id, row.target_type, row.target_id, principal.email, principal.scope])
        with mutation(principal):
            session, _ = m.AiDingTalkSession.objects.get_or_create(pk=session_key, defaults={
                "config_digest": digest(config), "corp_id": config["corpId"], "robot_code": config["robotCode"],
                "sender_id": row.sender_id, "conversation_type": "2" if row.target_type == "group" else "1",
                "external_conversation_id": row.target_id, "owner_email": principal.email,
                "scope_json": canonical(principal.scope)})
        live_run = LiveRunGuard(m.AiDingTalkScheduleRun.objects, run.id)
        def channel_guard():
            live()
            live_run.check()
            if bound_model is not None and model_snapshot(resolve_model(bound_model.id)) != snapshot:
                raise AiError("本次绑定的模型配置已变化", "schedule_model_changed", 409)
            return dingtalk.guard(session, config_reader())
        if row.content_type == "text":
            if row.execution_mode in DETERMINISTIC_EXECUTION_MODES:
                active_phase = "data"
                stage(run, "data", "running")
                no_op_code, det_facts, content, attachment, extra_meta = _run_deterministic_schedule(
                    row, run, principal, channel_guard, session
                )
                post_delivery_commit = extra_meta.get("postDeliveryCommit")
                channel_guard()
                with mutation(principal):
                    run.facts_json = canonical(det_facts)
                    run.save(update_fields=["facts_json"])
                stage(run, "data", "succeeded")
                if no_op_code:
                    channel_guard()
                    with mutation(principal):
                        locked_task = m.AiDingTalkSchedule.objects.select_for_update().get(pk=row.id)
                        locked_run = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
                        if not locked_task.enabled or locked_task.version != version or locked_run.status != "running":
                            raise AiError("任务或执行槽已变化", "access_denied", 403)
                        stage(run, "analysis", "not_required", no_op_code)
                        stage(run, "delivery", "not_required", no_op_code)
                        run.status, run.error_code, run.completed_at = "denied", no_op_code, timezone.now()
                        run.save(update_fields=["status", "error_code", "completed_at"])
                        if no_op_code == "waiting_completeness":
                            now_utc = timezone.now()
                            now_sh = now_utc.astimezone(SHANGHAI)
                            hh, mm = (int(x) for x in str(extra_meta.get("deadline") or "12:30").split(":"))
                            deadline_utc = datetime.combine(
                                now_sh.date(), dt_time(hh, mm), tzinfo=SHANGHAI
                            ).astimezone(utc.utc)
                            if now_utc >= deadline_utc - timedelta(seconds=60):
                                retry_at = now_utc + timedelta(seconds=5)
                            else:
                                retry_at = min(now_utc + timedelta(minutes=15), deadline_utc)
                            if locked_task.next_run_at is None or locked_task.next_run_at > retry_at:
                                locked_task.next_run_at = retry_at
                                locked_task.save(update_fields=["next_run_at"])
                        else:
                            locked_task.last_run_at = run.scheduled_at
                            locked_task.save(update_fields=["last_run_at"])
                    return True
                stage(run, "analysis", *extra_meta.get("analysisStage", ("not_required", "deterministic_execution")))
            else:
                bound_model = resolve_model(row.model_id or None)
                snapshot = model_snapshot(bound_model)
                with mutation(principal):
                    run.model_snapshot_json = canonical(snapshot)
                    run.save(update_fields=["model_snapshot_json"])
                channel_guard()
                analysis_args, late_only = {}, ""
                if row.execution_mode == "guangdong_monitor":
                    active_phase = "data"
                    stage(run, "data", "running")
                    business_date = run.scheduled_at.astimezone(SHANGHAI).date().isoformat()
                    facts = schedule_monitor.collect(principal, run.id, business_date, channel_guard)
                    channel_guard()
                    with mutation(principal):
                        run.facts_json = canonical(facts)
                        run.save(update_fields=["facts_json"])
                    stage(run, "data", "succeeded")
                    # 晚到提醒由程序拼，不进事实包和提示词。
                    channel_guard()
                    late = schedule_monitor.collect_late(principal, business_date)
                    if late is None:
                        stage(run, "data", "succeeded", "schedule_late_unavailable")
                    if not schedule_monitor.alerts(facts):
                        has_unseen = bool(schedule_monitor.unseen_arrivals(facts))
                        if has_unseen:
                            late_part = (
                                schedule_monitor.LATE_READ_FAILED if late is None
                                else schedule_monitor.render_late(late, schedule_monitor.MAX_CONTENT_LENGTH // 2)
                            )
                            unseen_limit = schedule_monitor.MAX_CONTENT_LENGTH - (len(late_part) + 1 if late_part else 0)
                            unseen_part = schedule_monitor.render_unseen(facts, unseen_limit, has_alerts=False)
                            late_only = "\n".join(part for part in (unseen_part, late_part) if part)
                        else:
                            late_only = (schedule_monitor.NO_ALERTS_LATE_UNREAD if late is None
                                         else schedule_monitor.render_late(late, schedule_monitor.MAX_CONTENT_LENGTH))
                    if not schedule_monitor.alerts(facts) and not late_only:
                        # Existing terminal denied state represents this explicit
                        # no-op; never claim a message was sent or call the model.
                        channel_guard()
                        with mutation(principal):
                            locked_task = m.AiDingTalkSchedule.objects.select_for_update().get(pk=row.id)
                            locked_run = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
                            if not locked_task.enabled or locked_task.version != version or locked_run.status != "running":
                                raise AiError("任务或执行槽已变化", "access_denied", 403)
                            stage(run, "analysis", "not_required", "schedule_no_alerts")
                            stage(run, "delivery", "not_required", "schedule_no_alerts")
                            run.status, run.error_code, run.completed_at = "denied", "schedule_no_alerts", timezone.now()
                            run.save(update_fields=["status", "error_code", "completed_at"])
                            locked_task.last_run_at = run.scheduled_at
                            locked_task.save(update_fields=["last_run_at"])
                        return True
                    analysis_args["scheduled_analysis"] = {"facts": facts, "systemPrompt": schedule_monitor.SYSTEM_PROMPT}
                elif row.execution_mode == DAILY_WORK_TRACE_MODE:
                    active_phase = "data"
                    stage(run, "data", "running")
                    business_date = (run.scheduled_at.astimezone(SHANGHAI).date() - timedelta(days=1)).isoformat()
                    trace_facts = daily_work_trace.collect_work_traces(
                        principal,
                        start_date=business_date,
                        end_date=business_date,
                        include_doc_snippets=True,
                        budget_seconds=60,
                        mode="scheduled",
                    )
                    channel_guard()
                    with mutation(principal):
                        run.facts_json = canonical(trace_facts)
                        run.save(update_fields=["facts_json"])
                    if trace_facts.get("allExternalSourcesFailed"):
                        raise AiError("钉钉、电脑文件与浏览器三路来源均不可用，未生成空白日志草稿", "work_trace_sources_unavailable", 503)
                    stage(run, "data", "succeeded")
                    ai_chat_title = f"{row.name}（{business_date}）"
                    analysis_args["scheduled_analysis"] = {
                        "facts": trace_facts,
                        "systemPrompt": daily_work_trace.WORK_TRACE_SYSTEM_PROMPT,
                    }
                elif row.execution_mode == DINGTALK_MENTION_ARCHIVE_MODE:
                    active_phase = "data"
                    stage(run, "data", "running")
                    mention_bdate = (run.scheduled_at.astimezone(SHANGHAI).date() - timedelta(days=1)).isoformat()
                    mention_facts = dingtalk_mention_archive.collect_mention_candidates(
                        principal,
                        business_date=mention_bdate,
                        budget_seconds=40,
                    )
                    channel_guard()
                    with mutation(principal):
                        run.facts_json = canonical(dingtalk_mention_archive.redact_facts_for_storage(mention_facts))
                        run.save(update_fields=["facts_json"])
                    stage(run, "data", "succeeded")
                    ai_chat_title = f"{row.name}（{mention_bdate}）"
                    if mention_facts.get("pendingMentions"):
                        analysis_args["scheduled_analysis"] = {
                            "facts": dingtalk_mention_archive.build_llm_facts(mention_facts),
                            "systemPrompt": dingtalk_mention_archive.MENTION_ARCHIVE_SYSTEM_PROMPT,
                        }
                else:
                    stage(run, "data", "not_required", "data_within_open_analysis")
                if late_only:
                    # 没有库存预警，只发晚到那一段（或“没读到”）：不调用模型。
                    stage(run, "analysis", "not_required")
                    content = late_only
                    ai_chat_content = late_only
                elif row.execution_mode == DINGTALK_MENTION_ARCHIVE_MODE and not (mention_facts or {}).get("pendingMentions"):
                    stage(run, "analysis", "not_required", "no_pending_mentions")
                    zero_exec = {
                        "businessDate": str((mention_facts or {}).get("businessDate") or ""),
                        "created": [],
                        "createdCount": 0,
                        "verifiedCount": 0,
                        "skippedCount": 0,
                        "mergedCount": 0,
                        "alreadyExistingAdded": 0,
                        "failed": [],
                        "failedCount": 0,
                    }
                    ai_chat_content = dingtalk_mention_archive.render_archive_report(mention_facts, zero_exec, for_dingtalk=False)
                    content = dingtalk_mention_archive.render_archive_report(mention_facts, zero_exec, for_dingtalk=True)
                else:
                    active_phase = "analysis"
                    stage(run, "analysis", "running")
                    with transport.request_budget(ANALYSIS_LIMIT_SECONDS):
                        answer = chat.answer({"clientRequestId": "ding-scheduled-" + run.id, "message": row.prompt,
                            "modelId": bound_model.id,
                            "conversationId": session.conversation_id, "workspaceModule": "ai", "title": "志高助手 · 定时任务"},
                            principal, run.id, dingtalk_session=session, channel_guard=channel_guard, channel_time=run.scheduled_at,
                            scheduled_thinking_level=row.thinking_level, is_scheduled=True, **analysis_args)
                    if row.thinking_level:
                        # Record requested + effective alongside the existing model
                        # config fingerprint; channel_guard keeps comparing against
                        # the in-memory snapshot captured before this call, so this
                        # update cannot affect that fencing.
                        with mutation(principal):
                            run.refresh_from_db(fields=["model_snapshot_json"])
                            run.model_snapshot_json = canonical({**json.loads(run.model_snapshot_json),
                                "requestedThinkingLevel": row.thinking_level,
                                "effectiveThinkingLevel": (answer.get("scheduledThinkingLevel") or {}).get("effective")})
                            run.save(update_fields=["model_snapshot_json"])
                    if row.execution_mode == "guangdong_monitor":
                        content = dingtalk.plain_reply(schedule_monitor.render(facts, answer["reply"], schedule_monitor.late_room(late)), truncate=False)
                        content = schedule_monitor.with_extras(content, facts, late)
                        ai_chat_content = content
                        _withhold_run_codes(principal, session, run, answer.get("draftIds"))
                    elif row.execution_mode == DAILY_WORK_TRACE_MODE:
                        channel_guard()
                        full_md = daily_work_trace.render_archive_markdown(trace_facts, answer["reply"])
                        bdate = str(
                            trace_facts.get("endDate")
                            or trace_facts.get("startDate")
                            or (run.scheduled_at.astimezone(SHANGHAI).date() - timedelta(days=1)).isoformat()
                        )
                        try:
                            archive_result = work_trace_bridge.archive_markdown(bdate, full_md, principal)
                        except Exception as archive_err:
                            archive_result = {"ok": False, "error": (str(archive_err).strip() or type(archive_err).__name__)[:200]}
                        ai_chat_content = daily_work_trace.render_ai_chat_reply(
                            trace_facts,
                            answer["reply"],
                            archive_result=archive_result,
                        )
                        content = dingtalk.plain_reply(
                            daily_work_trace.render_dingtalk_reply(
                                trace_facts,
                                answer["reply"],
                                archive_result=archive_result,
                                ai_chat_delivered=(row.delivery_channel == "both"),
                            ),
                            truncate=True,
                        )
                        _withhold_run_codes(principal, session, run, answer.get("draftIds"))
                    elif row.execution_mode == DINGTALK_MENTION_ARCHIVE_MODE:
                        channel_guard()
                        exec_result = dingtalk_mention_archive.execute_archive_decisions(
                            mention_facts,
                            answer["reply"],
                            principal,
                            request_id=run.id,
                        )
                        with mutation(principal):
                            run.facts_json = canonical(
                                dingtalk_mention_archive.redact_facts_for_storage(mention_facts, exec_result)
                            )
                            run.save(update_fields=["facts_json"])
                        _withhold_run_codes(principal, session, run, answer.get("draftIds"))
                        if exec_result.get("failed"):
                            first_err = str((exec_result["failed"][0] or {}).get("error") or "写入或回查失败")[:160]
                            raise AiError(
                                f"钉钉 @我 事项归档存在 {exec_result['failedCount']} 条写入或回查失败：{first_err}",
                                "mention_archive_write_failed",
                                502,
                            )
                        ai_chat_content = dingtalk_mention_archive.render_archive_report(
                            mention_facts, exec_result, for_dingtalk=False
                        )
                        content = dingtalk_mention_archive.render_archive_report(
                            mention_facts, exec_result, for_dingtalk=True
                        )
                    else:
                        full_open = _with_answer_drafts(answer["reply"], answer, principal)
                        ai_chat_content = full_open
                        content = dingtalk.plain_reply(full_open)
                        _withhold_run_codes(principal, session, run, answer.get("draftIds"), content)
                    stage(run, "analysis", "succeeded")
                attachment = None
        elif row.content_type == "screenshot":
            active_phase = "data"
            stage(run, "data", "running")
            content = row.prompt
            attachment = (scheduled_page_capture.capture(row.source_ref, row.owner_email),
                          "系统页面-" + row.source_ref.replace(":", "-") + ".png", "image")
            stage(run, "data", "succeeded")
            stage(run, "analysis", "not_required")
        else:
            active_phase = "data"
            stage(run, "data", "running")
            content = ""
            result = reports.download(row.source_ref, {"format": "xlsx"}, principal)
            attachment = (base64.b64decode(result["base64"], validate=True), "报告-" + run.id + ".xlsx", "file")
            stage(run, "data", "succeeded")
            stage(run, "analysis", "not_required")
        active_phase = "delivery"
        channel_guard()
        if row.target_type == "group":
            content = content.replace(_NO_CODE_NOTE, _GROUP_NO_CODE_NOTE)
        if not ai_chat_content:
            ai_chat_content = content
        raw_stored_content = ai_chat_content if row.delivery_channel == "ai_chat" else content
        stored_content = (
            raw_stored_content
            if len(raw_stored_content.encode("utf-8")) <= 16000
            else _clamp_utf8_bytes(raw_stored_content, 15800)
        )
        with mutation(principal):
            ready = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
            if ready.status != "running":
                raise AiError("执行槽状态已变化", "access_denied", 403)
            ready.status, ready.content_text = "ready", stored_content
            ready.save(update_fields=["status", "content_text"])
            stage(ready, "delivery", "running", observation={"stage": "preparation", "outcome": "preparing"})

        def delivery_guard():
            channel_guard()
            if row.execution_mode == "guangdong_monitor" and facts:
                current = schedule_monitor.collect(principal, run.id, facts["businessDate"], channel_guard, verify=True)
                if current != facts:
                    raise AiError("来源在分析后变化，本次未投递", "schedule_source_changed", 409)
                channel_guard()
            # Serialize the final reservation against editing/stopping the task.
            # Once committed, the caller may be writing bytes. A later stop
            # fences future work without undoing this attempt or its receipt.
            with mutation(principal):
                task = m.AiDingTalkSchedule.objects.select_for_update().get(pk=row.id)
                locked = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
                if not task.enabled or task.version != version or locked.status != "ready":
                    raise AiError("任务或执行槽已变化", "access_denied", 403)
                locked.status = "sending"
                locked.save(update_fields=["status"])
                stage(locked, "delivery", "running", observation={"stage": "send_request", "outcome": "in_flight"})

        target_model_id = bound_model.id if bound_model is not None else (row.model_id or None)
        if row.delivery_channel == "ai_chat":
            delivery_guard()
            conv_id = _deliver_to_ai_chat(row, run, principal, ai_chat_title, ai_chat_content, target_model_id)
            observation = {"stage": "ai_chat", "outcome": "accepted", "conversationId": conv_id}
        else:
            if attachment is None:
                receipt = sender(session, content, before_send=delivery_guard)
            elif media_sender is None:
                raise AiError("机器人媒体投递器不可用", "channel_unavailable", 503)
            elif content:
                receipt = media_sender(session, *attachment, content, before_send=delivery_guard)
            else:
                receipt = media_sender(session, *attachment, before_send=delivery_guard)
            observation = _accepted_delivery(receipt)
            if row.delivery_channel == "both":
                try:
                    conv_id = _deliver_to_ai_chat(row, run, principal, ai_chat_title, ai_chat_content, target_model_id)
                    observation["aiChatDelivered"] = True
                    observation["conversationId"] = conv_id
                except Exception as ai_chat_err:
                    logger.warning("schedule_both_ai_chat_failed run_id=%s error=%s", run.id, type(ai_chat_err).__name__)
                    observation["aiChatDelivered"] = False
                    observation["aiChatError"] = (str(ai_chat_err).strip() or type(ai_chat_err).__name__)[:200]
        with mutation():
            task = m.AiDingTalkSchedule.objects.select_for_update().get(pk=row.id)
            locked = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
            if locked.status != "sending":
                raise AiError("执行槽没有有效的投递预留", "delivery_unknown", 503)
            stage(locked, "delivery", "succeeded", observation=observation)
            locked.status, locked.completed_at = "sent", timezone.now()
            locked.save(update_fields=["status", "completed_at"])
            if task.last_run_at is None or task.last_run_at < run.scheduled_at:
                task.last_run_at = run.scheduled_at
                task.save(update_fields=["last_run_at"])
        if post_delivery_commit:
            commit_mode, commit_payload = post_delivery_commit
            try:
                if commit_mode == "ops_daily_gap_reconcile":
                    system_actions.run_ops_daily_gap_reconcile(commit_payload, principal)
                elif commit_mode == "ops_jackyun_link_check":
                    system_actions.run_ops_jackyun_link_check(commit_payload, principal)
                elif commit_mode == shop_followup.MODE:
                    shop_followup.settle(commit_payload, principal)
            except Exception:
                pass
    except Exception as error:
        with mutation():
            locked = m.AiDingTalkScheduleRun.objects.select_for_update().get(pk=run.id)
            if locked.status not in IN_PROGRESS_STATUSES:
                return True
            known = isinstance(error, AiError)
            code = error.code if known else "execution_result_unknown"
            if isinstance(error, DingTalkDeliveryError):
                observation = dict(error.delivery)
                unknown = observation["outcome"] == "unknown"
            else:
                if active_phase == "delivery":
                    unknown = locked.status == "sending" or code == "delivery_unknown"
                    if not known and not unknown:
                        code = "dingtalk_send_unavailable"
                else:
                    if row.execution_mode == "netshop_weekly_report" and system_actions.is_unknown(error):
                        unknown = True
                        code = "execution_result_unknown"
                    else:
                        unknown = not known or code in ("delivery_unknown", "ai_chat_result_unknown")
                observation = {"stage": "send_request" if unknown else "preparation", "outcome": "unknown" if unknown else "not_sent"}
            if locked.conversation_id:
                if observation.get("outcome") == "not_sent":
                    observation["outcome"] = "unknown"
                    if active_phase == "delivery":
                        unknown = True
                observation["aiChatDelivered"] = True
                observation["conversationId"] = locked.conversation_id
            if active_phase:
                stage(locked, active_phase, "unknown" if unknown else "failed", code,
                      observation=observation if active_phase == "delivery" else None)
            for phase in DEFAULT_PHASES:
                if getattr(locked, phase + "_status") == "pending":
                    stage(locked, phase, "not_required", "prior_stage_unknown" if unknown else "prior_stage_failed")
            locked.status = "unknown" if unknown else "denied" if known and error.status == 403 else "failed"
            locked.error_code, locked.completed_at = code, timezone.now()
            locked.save(update_fields=["status", "error_code", "completed_at"])
        if active_phase != "delivery" and session is not None:
            # Failed before anything went out. A lost delivery keeps its codes: it may have arrived.
            try:
                _withhold_run_codes(principal, session, run)
            except Exception as failure:
                logger.warning("dingtalk_code_withhold_failed error=%s", type(failure).__name__)
    return True
