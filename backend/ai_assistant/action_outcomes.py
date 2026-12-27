"""What happened to a confirmed action: done, not done, or unknown.

An unknown outcome is stored as status "failed" with receipt {"outcome": "unknown"}
and is never run again. Confirming such a draft (or one still "confirmed") only asks
the inventory writer what it recorded for the original request ids.
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
import re
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from .policy import AiError, canonical, digest, mutation

logger = logging.getLogger(__name__)

RESULT_UNKNOWN_CODE = "action_result_unknown"
# A process that died mid-run leaves "confirmed" behind; after this it is unknown.
STALE_CONFIRMED = timedelta(minutes=10)
_SINGLE_STEP_SUFFIX = {
    "batch_create_plans": "inv-batch",
    "create_single_plan": "inv-single",
    "notify_replenishment_group": "inv-grp-send",
    "update_guangdong_item": "gd-item",
    "update_guangdong_supplier": "gd-sup",
    "update_guangdong_category_rules": "gd-cat",
    "update_guangdong_watchlist": "gd-watch",
    "update_inventory_settings": "inv-set",
}
_PER_PLAN_SUFFIX = {"update_plan_status": "inv-upd", "sync_plan_to_dingtalk": "inv-dt"}


def mark_unknown(error: AiError) -> AiError:
    error.outcome_unknown = True
    return error


def is_unknown(error: BaseException) -> bool:
    """Only an AiError that does not say otherwise proves nothing ran."""
    if not isinstance(error, AiError):
        return True
    return bool(getattr(error, "outcome_unknown", False)) or error.code in {RESULT_UNKNOWN_CODE, "delivery_unknown"}


def _payload(row) -> dict[str, Any]:
    try:
        value = json.loads(row.payload_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# Both restock creations order goods: a retry may switch from one to the other.
_PLAN_CREATIONS = ("batch_create_plans", "create_single_plan")
# What a creation writes when the field is left out.
_PLAN_DEFAULTS = {"status": "confirmed", "planType": "常规", "requiresInspection": False}
_PEOPLE_FIELDS = {
    "dingtalk_mail_draft": ("to", "cc"), "dingtalk_calendar_draft": ("with",),
    "dingtalk_todo_draft": ("assignTo",),
}
# Here the title is what gets written; elsewhere it is only the model's name for the action.
_TITLE_IS_CONTENT = frozenset({
    "dingtalk_calendar_draft", "dingtalk_todo_draft", "dingtalk_reminder_draft", "dingtalk_doc_draft",
    "dingtalk_sheet_draft", "system_knowledge_ingest_draft",
})


def action_family(payload: dict[str, Any]) -> str:
    sub_action = str(payload.get("subAction") or "")
    return "create_plans" if sub_action in _PLAN_CREATIONS else sub_action


def sets_a_value(action_kind: str, payload: dict[str, Any]) -> bool:
    """A state or switch change, which may rightly run again later (on, off, on). The rest add or send."""
    if action_kind == "system_config_update_draft":
        return str(payload.get("target") or "") in {"dingtalk_colleagues", "dingtalk_schedule", "default_model"}
    return action_kind == "dingtalk_calendar_reschedule_draft" or str(payload.get("subAction") or "").startswith("update_")


def content_digest(action_kind: str, payload: dict[str, Any]) -> str:
    """Identity of what would be written: wording, confirmation flags and plan remarks do not count."""
    # A draft written from the system summary holds merged values; what was asked is the comparable part.
    basis = payload.get("basis")
    if isinstance(basis, dict) and isinstance(basis.get("request"), dict):
        payload = {key: value for key, value in basis["request"].items() if value is not None}
    ignored = {"sourceConversationId", "acknowledgeStale", "allowRepeat", "skipFreshnessCheck", "title", "summary",
               # What the model calls the group or person; the message goes by the id.
               "targetLabel"}
    if action_kind in _TITLE_IS_CONTENT:
        ignored.discard("title")
    content = {key: value for key, value in payload.items() if key not in ignored}
    if action_kind == "inventory_plan_action":
        content = _inventory_content(content)
    for key in _PEOPLE_FIELDS.get(action_kind, ()):
        if key in content:
            content[key] = _people(content[key])
    return digest({"actionKind": action_kind, "payload": content})


def _people(value: Any) -> list[str]:
    """Who gets it, however the list was typed. Only for telling repeats apart; sending uses the text."""
    names = re.split(r"[,;，；、]", str(value or ""))
    return sorted({name.strip().casefold() for name in names if name.strip()})


def _inventory_content(content: dict[str, Any]) -> dict[str, Any]:
    """One spelling per inventory write: the order of a list, the product's name, one plan or a batch of one."""
    sub_action = content.get("subAction")
    if sub_action in _PLAN_CREATIONS or sub_action == "submit_replenishment":
        shared = {key: value for key, value in content.items() if key not in {"subAction", "items"}}
        items = content.get("items") if isinstance(content.get("items"), list) else [{}]
        # 建计划并提交审批是另一件事，只是明细按同一套写法比。
        content = {"subAction": "create_plans" if sub_action in _PLAN_CREATIONS else sub_action, "items": [
            {
                key: value
                for key, value in {**shared, **{k: v for k, v in item.items() if v not in (None, "")}}.items()
                if key not in {"notes", "productName"} and value not in (None, "")
                and not (key in _PLAN_DEFAULTS and value == _PLAN_DEFAULTS[key])
            } if isinstance(item, dict) else item
            for item in items
        ]}
    elif content.get("planId") and not content.get("planIds"):
        content = {**content, "planIds": [content["planId"]]}
        del content["planId"]
    return {
        key: sorted(value, key=canonical) if isinstance(value, list) else value
        for key, value in content.items() if key != "productName"
    }


def row_content_digest(row) -> str:
    return content_digest(row.action_kind, _payload(row))


def row_family(row) -> str:
    return action_family(_payload(row))


def repeat_warning(owner_email: str, action_kind: str, payload: dict[str, Any], *, exclude_id: str = "") -> str:
    """Warning line when the same content ran within the last hour or is still unresolved."""
    from .project_models import AiConfirmedActionDraft

    content = content_digest(action_kind, payload)
    recent = timezone.now() - timedelta(hours=1)
    candidates = AiConfirmedActionDraft.objects.filter(
        Q(status__in=["executed", "confirmed"], created_at__gte=recent)
        | Q(status="failed", receipt_json__contains='"outcome":"unknown"'),
        owner_email=owner_email, action_kind=action_kind,
    ).exclude(id=exclude_id).order_by("-created_at")[:200]
    prior = next((row for row in candidates if row_content_digest(row) == content), None)
    if prior is None:
        return ""
    when = prior.created_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
    state = "已执行过" if prior.status == "executed" else "结果还不确定"
    return f"⚠️ 内容相同的操作在 {when} {state}，请先核对；确认会再执行一次。"


def with_warning(summary: str, warning: str, *, limit: int | None = 2000) -> str:
    """Add a warning under any that already lead the summary."""
    if not warning:
        return summary
    lines = summary.split("\n") if summary else []
    at = 0
    while at < len(lines) and lines[at].startswith("⚠️"):
        at += 1
    return "\n".join([*lines[:at], warning, *lines[at:]])[:limit]


def stored_outcome(row) -> str:
    try:
        value = json.loads(row.receipt_json or "{}")
    except ValueError:
        return ""
    return str(value.get("outcome") or "") if isinstance(value, dict) else ""


def needs_reconciliation(row) -> bool:
    return row.status == "confirmed" or (row.status == "failed" and stored_outcome(row) == "unknown")


def _is_stale(row) -> bool:
    return (row.status == "confirmed" and row.confirmed_at is not None
            and timezone.now() - row.confirmed_at > STALE_CONFIRMED)


def close_stale_confirmed() -> int:
    """A run killed midway may never be asked about again: end it as unknown.

    Browser cards have their own end states and are left alone.
    """
    from .project_models import AiConfirmedActionDraft

    rows = list(
        AiConfirmedActionDraft.objects.filter(
            status="confirmed", confirmed_at__lt=timezone.now() - STALE_CONFIRMED,
        ).exclude(action_kind="browser_action_draft").order_by("confirmed_at")[:50]
    )
    if not rows:
        return 0
    closed = 0
    with mutation():
        for row in rows:
            closed += AiConfirmedActionDraft.objects.filter(id=row.id, status="confirmed").update(
                status="failed",
                error_message=_unknown_message(row, "执行中断，没有留下结果"),
                receipt_json=canonical({"outcome": "unknown"}),
                updated_at=timezone.now(),
            )
    return closed


def receipt_ids(row) -> list[str]:
    """Inventory writer request ids this draft used; empty when it cannot be queried."""
    from .system_actions import _sub_request_id

    if row.action_kind == "replenishment_dispatch_draft":
        return [f"ai-draft-{row.id[:100]}"]
    if row.action_kind != "inventory_plan_action":
        return []
    payload = _payload(row)
    sub_action = str(payload.get("subAction") or "")
    base = f"ai-act-{row.id[:96]}"
    if sub_action in _PER_PLAN_SUFFIX:
        plan_ids = payload.get("planIds")
        count = 1 if payload.get("planId") else len(plan_ids) if isinstance(plan_ids, list) else 0
        return [_sub_request_id(base, f"{_PER_PLAN_SUFFIX[sub_action]}-{index}") for index in range(min(count, 50))]
    suffix = _SINGLE_STEP_SUFFIX.get(sub_action)
    return [_sub_request_id(base, suffix)] if suffix else []


def can_look_up(row) -> bool:
    """回同一个确认码能不能只查不做：库存写入服务留着回执，或按来源标识查得到备货提交。"""
    return bool(receipt_ids(row)) or _payload(row).get("subAction") == "submit_replenishment"


def _unknown_message(row, detail: str) -> str:
    hint = (
        f"稍后在钉钉回复“确认 {row.confirm_code}”可查询实际结果（只查询，不会重做）。"
        if row.confirm_code and can_look_up(row) else ""
    )
    return f"结果不确定：请先到系统里核对，不要直接重做。{hint}原因：{detail}"[:500]


def _store(row, status: str, *, error_message: str = "", receipt: dict[str, Any] | None = None) -> None:
    now = timezone.now()
    row.status, row.error_message, row.updated_at = status, error_message[:500], now
    update_fields = ["status", "error_message", "updated_at"]
    if receipt is not None:
        row.receipt_json = canonical(receipt)
        update_fields.append("receipt_json")
    if status == "executed":
        row.executed_at = now
        update_fields.append("executed_at")
    with mutation():
        row.save(update_fields=update_fields)


def record_failure(row, error: BaseException, *, extra: dict[str, Any] | None = None) -> AiError:
    """Store a failed run on the draft and return the error to raise."""
    if not is_unknown(error):
        _store(row, "failed", error_message=str(error), receipt=dict(extra) if extra else None)
        return error
    if isinstance(error, AiError):
        detail, code = str(error), error.code
    else:
        # The exception text may carry request details; keep only its type.
        logger.error("confirmed action %s failed unexpectedly: %s", row.action_kind, type(error).__name__)
        detail, code = f"执行过程中出现内部错误（{type(error).__name__}）", RESULT_UNKNOWN_CODE
    message = _unknown_message(row, detail)
    _store(row, "failed", error_message=message, receipt={**(extra or {}), "outcome": "unknown"})
    return mark_unknown(AiError(message, code, 503))


def _query_receipts(ids: list[str], principal) -> dict[str, Any]:
    from . import system_actions

    result = system_actions._signed_get_json(
        system_actions._inventory_writer_base(),
        "/api/inventory/replenishment/write-receipt",
        urlencode([("requestId", request_id) for request_id in ids]),
        principal,
        timeout=15,
        error_code="inventory_receipt_read_failed",
        service_label="库存写入服务",
    )
    receipts = result.get("receipts")
    return receipts if isinstance(receipts, dict) else {}


def _reconcile_submission(row, principal) -> None:
    """建计划和登记是一个事务：按来源标识查得到就是做了，过了时限还查不到就是没做。"""
    from . import replenishment_actions

    try:
        found = replenishment_actions.status(row.id, principal)
    except AiError as error:
        raise mark_unknown(AiError(
            _unknown_message(row, f"暂时查不到库存服务的记录：{error}"), RESULT_UNKNOWN_CODE, 503)) from error
    if found.get("found"):
        _store(row, "executed", receipt={
            "channel": "inventory_writer_hmac", "actionKind": row.action_kind,
            "confirmedBy": principal.email.lower(), "reconciled": True,
            "result": {"ok": True, "subAction": "submit_replenishment"},
        })
        return
    if row.confirmed_at and timezone.now() - row.confirmed_at > STALE_CONFIRMED:
        message = "库存服务没有这次提交的记录，没有建计划；请重新下指令"
        _store(row, "failed", error_message=message, receipt={"outcome": "failed"})
        raise AiError(message, "action_failed", 409)
    raise mark_unknown(AiError(
        _unknown_message(row, "库存服务还没有这次提交的记录"), RESULT_UNKNOWN_CODE, 503))


def reconcile(row, principal) -> None:
    """Find out what an unfinished draft did, without running anything.

    Returns after storing "executed"; raises AiError while it is failed or unknown.
    """
    # First, so that a receipt stuck at "processing" cannot keep the draft open forever.
    if _is_stale(row):
        _store(row, "failed", error_message=_unknown_message(row, "执行中断，没有留下结果"), receipt={"outcome": "unknown"})
    if _payload(row).get("subAction") == "submit_replenishment":
        _reconcile_submission(row, principal)
        return
    ids = receipt_ids(row)
    detail = "这类操作无法自动查询结果"
    if ids:
        try:
            found = _query_receipts(ids, principal)
        except AiError as error:
            detail = f"暂时查不到库存服务的记录：{error}"
        else:
            entries = [found.get(request_id) or {} for request_id in ids]
            done = [
                entry for entry in entries
                if entry.get("status") == "completed" and int(entry.get("responseStatus") or 0) < 400
            ]
            if len(done) == len(ids):
                responses = [entry.get("response") for entry in done]
                _store(row, "executed", receipt={
                    "channel": "inventory_writer_hmac",
                    "actionKind": row.action_kind,
                    "confirmedBy": principal.email.lower(),
                    "reconciled": True,
                    "result": responses[0] if len(responses) == 1 else {"results": responses},
                })
                return
            progress = f"（{len(done)}/{len(ids)} 步已完成）" if len(ids) > 1 else ""
            if any(entry.get("status") == "processing" for entry in entries):
                raise mark_unknown(AiError(
                    f"库存服务仍记录这次请求在执行中{progress}，请稍后再查，不要直接重做",
                    RESULT_UNKNOWN_CODE, 503,
                ))
            if any(entry.get("status") == "failed" for entry in entries):
                message = f"库存服务记录这次请求执行失败{progress}，可能已有部分写入，请先到系统里核对后再重新生成草稿"
                _store(row, "failed", error_message=message, receipt={"outcome": "failed"})
                raise AiError(message, "action_failed", 409)
            detail = f"库存服务还没有这次请求的完整记录{progress}"
    if row.status == "confirmed":
        detail = f"这张草稿正在执行或刚刚中断；{detail}"
    raise mark_unknown(AiError(_unknown_message(row, detail), RESULT_UNKNOWN_CODE, 503))


def _count(value: object) -> int:
    return len(value) if isinstance(value, list) else 0


def _failure_text(failures: list[dict[str, Any]], labels: dict[str, str]) -> str:
    shown = [
        f"{item.get('name') or labels.get(str(item.get('planId')), str(item.get('planId')))}：{str(item.get('error') or '未知原因')[:120]}"
        for item in failures[:5]
    ]
    more = f"；另有 {len(failures) - 5} 条" if len(failures) > 5 else ""
    return "；".join(shown) + more


def _group_text(group: dict[str, Any]) -> str:
    name = group.get("targetGroupName") or "备货群"
    status = str(group.get("status") or "")
    if group.get("ok") is False:
        state = "结果不确定，请到群里核对" if status == "uncertain" else "未发出"
        return f"群通知（{name}）：{state}。{str(group.get('error') or '')[:200]}".rstrip("。")
    state = {"delivered": "已发送", "already_delivered": "此前已发送，没有重复发送", "dry_run": "仅预演未发送"}.get(status, status or "已提交")
    return f"群通知（{name}）：{state}"


def shortfall(receipt: object) -> str:
    """What an accepted run left undone, or "": a receipt stored as executed does not say it all worked."""
    bridge = receipt.get("bridgeResult") if isinstance(receipt, dict) else None
    if isinstance(bridge, dict):
        inner = bridge.get("result")
        if bridge.get("missed"):
            return str(bridge["missed"])[:200]
        failed = bridge.get("ok") is False or (isinstance(inner, dict) and inner.get("ok") is False)
        return "钉钉返回没有成功" if failed else ""
    result = receipt.get("result") if isinstance(receipt, dict) else None
    if not isinstance(result, dict):
        return ""

    def missed_rows(key: str) -> int:
        return len([item for item in result.get(key) or [] if isinstance(item, dict) and item.get("ok") is not True])

    missed: list[str] = []
    if result.get("failures") and missed_rows("failures"):
        missed.append(f"{missed_rows('failures')} 条失败或结果不确定")
    if result.get("dingtalkSync") and missed_rows("dingtalkSync"):
        missed.append(f"钉钉表同步失败 {missed_rows('dingtalkSync')} 条")
    group = result.get("groupNotification")
    if not isinstance(group, dict) and result.get("targetGroupName"):
        group = result.get("result")
    if isinstance(group, dict) and group.get("ok") is False:
        missed.append("群通知结果不确定" if group.get("status") == "uncertain" else "群通知没有发出")
    if result.get("pending"):
        missed.append("图片还在排队或生成中，现在还没有结果")
    if not missed and result.get("ok") is False:
        missed.append("写入方报告没有成功")
    return "；".join(missed)


def row_shortfall(row) -> str:
    if row.status != "executed":
        return ""
    try:
        return shortfall(json.loads(row.receipt_json or "{}"))
    except ValueError:
        return ""


def result_summary(receipt: object) -> str:
    """A short Chinese account of a stored receipt for the chat reply."""
    if not isinstance(receipt, dict):
        return ""
    result = receipt.get("result")
    if not isinstance(result, dict):
        return ""
    lines: list[str] = []
    if result.get("subAction") == "create_inventory_work_item" and isinstance(result.get("result"), dict):
        task = result["result"].get("task") if isinstance(result["result"].get("task"), dict) else {}
        if result["result"].get("created") is False:
            lines.append(f"已经有了，没有新建：这条备货计划已有未完成的执行事项「{task.get('title')}」（{task.get('status')}）")
        elif result["result"].get("created") is True:
            lines.append(f"已新建采购执行事项「{task.get('title')}」")
    if "committedCount" in result:
        lines.append(f"备货计划已确认 {result.get('committedCount')} 条")
        synced = [item for item in result.get("dingtalkSync") or [] if isinstance(item, dict)]
        if synced:
            failures = [item for item in synced if item.get("ok") is False]
            lines.append(f"钉钉表同步：成功 {len(synced) - len(failures)} 条，失败 {len(failures)} 条")
            if failures:
                labels = {
                    str(plan.get("id")): str(plan.get("productCode"))
                    for plan in result.get("plans") or [] if isinstance(plan, dict)
                }
                lines.append("同步失败：" + _failure_text(failures, labels))
        if isinstance(result.get("groupNotification"), dict):
            lines.append(_group_text(result["groupNotification"]))
            if result["groupNotification"].get("unnotifiedNote"):
                lines.append(str(result["groupNotification"]["unnotifiedNote"]))
    if "importedCount" in result:
        lines.append(
            f"已新建备货计划 {result.get('importedCount')} 条（已确认 {result.get('confirmedCount', 0)}，草稿 {result.get('draftCount', 0)}）"
        )
    if result.get("planId"):
        lines.append(f"备货计划 ID：{result['planId']}")
    if "updatedCount" in result:
        lines.append(f"已更新 {result.get('updatedCount')} 条备货计划状态为 {result.get('status')}")
    if "syncedCount" in result:
        lines.append(f"已同步钉钉 {result.get('syncedCount')} 条")
    if _count(result.get("failures")):
        items = [item for item in result["failures"] if isinstance(item, dict)]
        for label, wanted in (("失败", False), ("结果不确定", True)):
            group = [item for item in items if (item.get("outcome") == "unknown") is wanted]
            if group:
                lines.append(f"{label} {len(group)} 条：" + _failure_text(group, {}))
    if result.get("targetGroupName") and isinstance(result.get("result"), dict):
        lines.append(_group_text({**result["result"], "targetGroupName": result["targetGroupName"]}))
    if result.get("taskId"):
        lines.append(f"工作计划 ID：{result['taskId']}")
    if result.get("recordId"):
        lines.append(f"运营记录 ID：{result['recordId']}")
    if result.get("projectId"):
        lines.append(f"上新项目 ID：{result['projectId']}")
    return "\n".join(lines)
