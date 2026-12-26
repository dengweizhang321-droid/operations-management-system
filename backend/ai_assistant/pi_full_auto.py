"""Session-level full-auto execution authorization & governed business action runner.

Design contract:
- Only unscoped administrators (`role == "admin"` and `scope is None`) in non-single-shop,
  non-plan sessions may enable session-level `executionAuthorization = "full_auto"`.
- Toggling once in the composer persists `"executionAuthorization": "full_auto"` on the
  session's `PiWorkspace.state_json` so every subsequent turn and queued follow-up in that
  session inherits it automatically, while new sessions default safely to `"execute"`.
- Underlying raw business fact tables (sales orders, finance ledgers, netshop daily/promo
  rows, ERP product master, inventory stock/age/inbound snapshots, market ranking snapshots,
  raw customer-service chats, access-control roles, secrets and audit ledgers) are NEVER
  modifiable through any tool here.
- All writes respect `policy.mutation()` fencing (two-phase: DB precheck/claim inside
  `mutation()`, loopback HTTP writer/bridge outside any lock, DB receipt/audit/event inside
  a second `mutation()`).
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
from typing import Any

from django.db.models import Q
from django.utils import timezone

from . import action_cards, action_drafts, action_outcomes, business_actions, dws_bridge, execution_guardrails, pi_service as service
from . import replenishment_actions
from .chat import audit
from .pi_models import PiOperation, PiSession, PiWorkspace
from .policy import AiError, canonical, choice, current_principal, digest, mutation, text, uid
from .project_models import AiConfirmedActionDraft

logger = logging.getLogger(__name__)

EXECUTION_AUTHORIZATION_MODES = ("execute", "full_auto")

INVENTORY_PLAN_TOOL_NAME = "execute_inventory_plan_action"
WORKFLOW_OPERATION_TOOL_NAME = "execute_workflow_operation_action"
AUXILIARY_CONFIG_TOOL_NAME = "execute_auxiliary_config_action"
DINGTALK_DRAFT_TOOL_NAME = "prepare_dingtalk_action_draft"

BUSINESS_WRITE_TOOLS = frozenset({
    INVENTORY_PLAN_TOOL_NAME,
    WORKFLOW_OPERATION_TOOL_NAME,
    AUXILIARY_CONFIG_TOOL_NAME,
})
TOOLS = BUSINESS_WRITE_TOOLS | frozenset({DINGTALK_DRAFT_TOOL_NAME})

_FULL_AUTO_EXCLUDED_DRAFT_KINDS = frozenset(action_drafts.DOMAIN_DISPATCH_KINDS) | frozenset({
    "jd_promotion_adjustment_draft",
    "replenishment_draft",
    action_drafts.BROWSER_DRAFT_KIND,
})

FULL_AUTO_ALLOWED_DRAFT_KINDS = frozenset(
    kind for kind in action_drafts.ACTION_DRAFT_KINDS if kind not in _FULL_AUTO_EXCLUDED_DRAFT_KINDS
)

_DINGTALK_FLAT_PAYLOAD_KEYS = (
    "start", "end", "eventId", "taskId", "instanceId", "remark", "location", "with",
    "dueAt", "assignTo", "description", "content", "message", "to", "cc", "subject",
    "targetKind", "targetId", "targetLabel", "logicalRunId", "ruleKey", "scene",
    "productName", "brand", "sku", "sellingPoints", "additionalInstructions",
    "category", "fileName", "target", "allowAllColleagues", "scheduleId", "enabled",
    "modelId", "note", "folder", "workspace", "sheetName", "headers", "rows",
    "baseId", "tableId", "records", "keyField",
)


def _is_l1_admin(principal) -> bool:
    return bool(principal and getattr(principal, "role", None) == "admin" and getattr(principal, "scope", None) is None)


def validate_authorization_mode(value: Any, principal, *, shop_selection=None) -> str:
    if value is None:
        return "execute"
    if not isinstance(value, str) or value not in EXECUTION_AUTHORIZATION_MODES:
        raise AiError("执行授权档位无效，仅支持 execute 或 full_auto", "invalid_request", 400)
    if value == "full_auto":
        if not _is_l1_admin(principal):
            raise AiError("全程自动授权仅允许无数据范围限制的超级管理员开启", "access_denied", 403)
        if shop_selection is not None:
            raise AiError("限定单店铺的会话不支持全程自动授权", "access_denied", 403)
    return value


def _parse_state(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def session_authorization(session, *, workspace_state: str | None = None) -> str:
    raw = workspace_state
    if raw is None:
        raw = PiWorkspace.objects.filter(session=session).values_list("state_json", flat=True).first()
    value = _parse_state(raw).get("executionAuthorization")
    return "full_auto" if value == "full_auto" else "execute"


def set_session_authorization(session: PiSession, mode: str, principal) -> str:
    """Persist session-level executionAuthorization inside an active `mutation(principal)` lock."""
    selection = json.loads(session.selection_json or "null")
    validated = validate_authorization_mode(mode, principal, shop_selection=selection)
    if session.status == "frozen":
        raise AiError("已隔离会话不能变更执行授权", "conflict", 409)
    if validated == "full_auto":
        from . import pi_native
        if pi_native.state_for(session).mode != "execute":
            raise AiError("计划模式不支持全程自动授权，请先切换到执行模式", "pi_plan_read_only", 403)
    workspace, _ = PiWorkspace.objects.select_for_update().get_or_create(
        session=session,
        defaults={"generation": session.generation, "state_json": "{}"},
    )
    state = _parse_state(workspace.state_json)
    previous = "full_auto" if state.get("executionAuthorization") == "full_auto" else "execute"
    state["executionAuthorization"] = validated
    workspace.state_json = canonical(state)
    workspace.updated_at = timezone.now()
    workspace.save(update_fields=["state_json", "updated_at"])
    if previous != validated:
        service.event(
            session,
            "authorization_changed",
            {"executionAuthorization": validated, "previous": previous},
        )
    return validated


def is_operation_full_auto(operation: PiOperation, principal=None) -> bool:
    if operation is None:
        return False
    try:
        payload = json.loads(operation.payload_json or "{}")
    except ValueError:
        return False
    if payload.get("fullAuto") is not True:
        return False
    if payload.get("shopSelection") is not None:
        return False
    if json.loads(operation.scope_json or "null") is not None:
        return False
    if principal is not None and not _is_l1_admin(principal):
        return False
    return True


def authorization_hint(operation: PiOperation, principal, *, plan_mode: bool = False) -> str:
    if plan_mode or not _is_l1_admin(principal):
        return ""
    try:
        payload = json.loads(operation.payload_json or "{}")
    except ValueError:
        payload = {}
    if payload.get("shopSelection") is not None:
        return ""
    if is_operation_full_auto(operation, principal):
        return (
            "\n【当前会话授权：全程自动授权（免确认直写 · 本会话持续生效）】"
            "超级管理员已为本会话开启全程自动授权。你可以直接调用以下受控业务与协同工具一步落库并返回真实单号/回执："
            "1) execute_inventory_plan_action（批量/单条新建备货计划、调整或流转备货状态、同步钉钉备货单、向备货计划群发送通知并@采购员、维护广东入仓监控型号/供应商/品类规则/观察名单与库存运营设置）；"
            "2) execute_workflow_operation_action（新建/更新运营工作计划、评论、提醒、备货转采购执行事项、日常巡店/评价记录、新品立项及七阶段进度）；"
            "3) execute_auxiliary_config_action（客服自动分析设置、新品周报配置、产品线、工作模板）；"
            "4) prepare_dingtalk_action_draft（钉钉日程/待办/文档/表格/AI多维表/企业机器人通知/邮件/OA审批，以及 5791 自动抓数补跑、AI空间生图、产品知识库入库、系统开关）。"
            "【底层事实数据不可更改红线】销售订单底表、财务账单底表、网店日数据/推广底表、ERP货品主档、各仓实时库存/库龄/入仓原始快照、市场榜单采集快照、客服原始聊天记录、账号权限密钥与审计账本均为永久只读底层数据，严禁修改或宣称修改；若用户要求改写实时库存或销售额数字，必须明确说明受底层数据只读红线保护，并仅可建议触发 5791 正规抓数同步最新官方数据。"
        )
    return (
        "\n【当前会话授权：授权内自动执行（默认安全档）】"
        "当前模式下系统业务写入工具未开放直通（仅钉钉/系统运维草稿工具 prepare_dingtalk_action_draft 可生成待确认草稿卡）。"
        "如果用户要求直接在系统创建或修改备货计划、运营工作计划、广东仓监控配置或免确认执行钉钉协同动作，"
        "请清晰告知用户：只需在对话底栏点击权限按钮切换为【全程自动授权】（切换一次当前会话全程生效），即可直接为你自动落库。"
    )


def _normalize_tool_call(name: str, args: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    if not isinstance(args, dict):
        err = AiError("工具参数必须为 JSON 对象", "invalid_request", 400)
        err.pre_dispatch = True
        raise err

    if name == INVENTORY_PLAN_TOOL_NAME:
        sub_action = str(args.get("subAction") or "").strip()
        title = text(str(args.get("title") or f"库存备货与监控操作：{sub_action}"), "title", 200)
        summary = text(str(args.get("summary") or ""), "summary", 600, empty=True)
        payload = {k: v for k, v in args.items() if k not in {"title", "summary"} and v is not None}
        if not summary:
            if sub_action == "batch_create_plans" and isinstance(payload.get("items"), list):
                total_qty = sum(int(i.get("plannedQuantity") or 0) for i in payload["items"] if isinstance(i, dict) and isinstance(i.get("plannedQuantity"), int))
                wh = str(payload.get("warehouse") or (payload["items"][0].get("warehouse") if payload["items"] and isinstance(payload["items"][0], dict) else "") or "")
                buyer = str(payload.get("buyer") or "")
                summary = f"批量创建备货计划：{wh} · {len(payload['items'])} 个品项 / 共 {total_qty} 件" + (f" · 采购员 {buyer}" if buyer else "")
            else:
                summary = title
        return "inventory_plan_action", title, summary[:600], payload

    if name == WORKFLOW_OPERATION_TOOL_NAME:
        sub_action = str(args.get("subAction") or "").strip()
        title = text(str(args.get("title") or f"运营事务操作：{sub_action}"), "title", 200)
        summary = text(str(args.get("summary") or title), "summary", 600, empty=True)
        payload = {k: v for k, v in args.items() if k not in {"title", "summary"} and v is not None}
        return "workflow_operation_action", title, summary[:600], payload

    if name == AUXILIARY_CONFIG_TOOL_NAME:
        sub_action = str(args.get("subAction") or "").strip()
        title = text(str(args.get("title") or f"辅助配置操作：{sub_action}"), "title", 200)
        summary = text(str(args.get("summary") or title), "summary", 600, empty=True)
        payload = {k: v for k, v in args.items() if k not in {"title", "summary"} and v is not None}
        return "auxiliary_config_action", title, summary[:600], payload

    if name == DINGTALK_DRAFT_TOOL_NAME:
        action_kind = str(args.get("actionKind") or "").strip()
        title = text(str(args.get("title") or ""), "title", 200)
        summary = text(str(args.get("summary") or ""), "summary", 600, empty=True)
        nested = args.get("payload")
        payload = dict(nested) if isinstance(nested, dict) else {}
        if "title" not in payload:
            payload["title"] = title
        for key in _DINGTALK_FLAT_PAYLOAD_KEYS:
            if args.get(key) is not None and key not in payload:
                payload[key] = args[key]
        return action_kind, title, summary[:600], payload

    err = AiError(f"未登记的受控动作工具：{name}", "not_found", 404)
    err.pre_dispatch = True
    raise err


def _extract_receipt_summary(action_kind: str, payload: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    res = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    out: dict[str, Any] = {
        "channel": receipt.get("channel") or "",
        "subAction": payload.get("subAction") or action_kind,
    }
    if isinstance(res.get("objectUrl"), str) and res["objectUrl"].startswith("/"):
        out["objectUrl"] = res["objectUrl"]
    for key in (
        "importedCount", "confirmedCount", "draftCount", "totalQuantity", "warehouse", "buyer",
        "planId", "planIds", "updatedCount", "syncedCount", "taskId", "recordId", "projectId",
        "stageKey", "logicalRunId", "jobId", "targetGroupName", "planCount",
    ):
        if res.get(key) is not None:
            val = res[key]
            if isinstance(val, list):
                out[key] = val[:20]
            else:
                out[key] = val
    if isinstance(res.get("items"), list):
        out["itemsPreview"] = res["items"][:20]
    if receipt.get("command"):
        out["command"] = receipt["command"]
    return out


def run_command(name: str, args: dict[str, Any], operation: PiOperation, principal, request_id: str) -> dict[str, Any]:
    """Execute or stage a governed write tool call for a Pi/Codex operation."""
    if not _is_l1_admin(principal):
        err = AiError("该写操作工具仅限无数据范围限制的超级管理员使用", "access_denied", 403)
        err.pre_dispatch = True
        raise err
    from . import pi_selection
    if pi_selection.for_operation(operation) is not None:
        err = AiError("限定单店铺的环境不支持跨领域写入操作", "access_denied", 403)
        err.pre_dispatch = True
        raise err

    try:
        action_kind, title, summary, raw_payload = _normalize_tool_call(name, args)
        choice(action_kind, list(action_drafts.ACTION_DRAFT_KINDS), "actionKind")
        if action_kind not in FULL_AUTO_ALLOWED_DRAFT_KINDS:
            raise AiError(
                f"领域高风险动作 {action_kind} 必须通过 4 位确认码草稿人工确认执行，不能通过全程自动授权（full_auto）直通执行",
                "access_denied",
                403,
            )
        dws_bridge.require_l1_admin(principal)
        action_drafts.refuse_ignored(action_kind, raw_payload, title)
        clean_payload = action_drafts._validate_kind_payload(action_kind, raw_payload)
    except AiError as err:
        err.pre_dispatch = True
        raise

    payload_json = canonical(clean_payload)
    payload_digest = digest({"actionKind": action_kind, "title": title, "payload": clean_payload})
    full_auto = is_operation_full_auto(operation, principal)
    owner_email = principal.email.lower()
    started = timezone.now()

    # Step 6-2: Emergency stop hard-blocks ALL automatic execution and auto-triggered drafts immediately.
    execution_guardrails.check_emergency_stop(
        principal=principal,
        action_kind=action_kind,
        request_id=request_id,
        source="pi_full_auto" if full_auto else "pi_auto_trigger",
    )

    # Ordering on out-of-date stock takes a person: the model setting the flag is not consent.
    ignores_stale = clean_payload.get("acknowledgeStale") is True or clean_payload.get("skipFreshnessCheck") is True
    # 发审批、发群收不回，采购清单发群草稿永久禁止免确认：全程授权也要本人输确认码。
    needs_code = (
        clean_payload.get("subAction") in replenishment_actions.ACTIONS
        or clean_payload.get("purpose") == "purchase_sheet_group_notify"
    )
    # Step 6-4: Optional low-risk whitelist auto-approval (default OFF; hard-excludes high-risk actions in code).
    low_risk_auto = (
        not full_auto
        and not ignores_stale
        and not needs_code
        and execution_guardrails.is_low_risk_auto_approved(action_kind, clean_payload)
    )
    if (not full_auto and not low_risk_auto) or ignores_stale or needs_code:
        # Read before the lock: it is the one row every AI write waits on.
        stock_warning = action_drafts.stale_stock_warning(action_kind, clean_payload, principal)
        described = None
        if action_kind in business_actions.BUSINESS_KINDS | action_cards.CARD_KINDS:
            try:
                described = (
                    business_actions.describe(action_kind, clean_payload, principal, web=True)
                    if action_kind in business_actions.BUSINESS_KINDS
                    else action_cards.describe(action_kind, clean_payload, principal)
                )
            except AiError as err:
                err.pre_dispatch = True
                raise
        with mutation(principal):
            draft_res = action_drafts.create_draft(
                {
                    "actionKind": action_kind,
                    "title": title,
                    "summary": summary,
                    "payload": clean_payload,
                    "sourceChannel": "web",
                },
                principal,
                stock_warning=stock_warning,
                described=described,
            )
            item = draft_res["item"]
            audit(
                principal,
                operation.id,
                name,
                "succeeded",
                arguments={"actionKind": action_kind, "subAction": clean_payload.get("subAction"), "mode": "draft"},
                result={"draftId": item["id"], "confirmCode": item.get("confirmCode")},
                provider_call_id=request_id,
                duration=0,
                surface="pi_business",
            )
        confirm_code = item.get("confirmCode") or ""
        next_step = (
            "本单要求忽略库存过期检查，全程自动授权也必须由用户点击【确认执行】。请把过期情况告诉用户。"
            if ignores_stale else
            "请告知用户在对话上方点击【确认执行】，或在底栏切换为【全程自动授权】以在本会话内免确认直通执行。"
        )
        return {
            "ok": True,
            "mode": "draft_confirmation_required",
            "autoExecuted": False,
            "draftId": item["id"],
            "confirmCode": confirm_code,
            "actionKind": action_kind,
            "title": item.get("title") or title,
            "summary": item.get("summary") or summary,
            "message": f"已生成待确认动作草稿（确认码 {confirm_code}，15 分钟内有效，尚未直接落库）。{next_step}",
        }

    # Step 6-2: Hard guardrails before claiming ledger row (emergency stop -> per-turn cap A10 -> daily count & qty quota).
    execution_guardrails.guard_automated_action(
        action_kind,
        clean_payload,
        principal=principal,
        operation_id=operation.id,
        request_id=request_id,
        source="low_risk_auto_approve" if low_risk_auto else "pi_full_auto",
    )

    # Full-auto / low-risk auto-approve path: Phase 1 (inside mutation) — idempotency check + reserve confirmed ledger row
    exec_mode = "low_risk_auto_approve" if low_risk_auto else "full_auto"
    with mutation(principal):
        # By what would be written, not by its wording: a retry after a timeout renames it.
        content = action_outcomes.content_digest(action_kind, clean_payload)
        ran = AiConfirmedActionDraft.objects.filter(
            owner_email=owner_email,
            action_kind=action_kind,
            status="executed",
            receipt_json__contains=f'"operationId":"{operation.id}"',
        ).order_by("-created_at")[:200]
        sets_value = action_outcomes.sets_a_value(action_kind, clean_payload)
        # A value is already at its target only if nothing of this kind was written since.
        existing = next((row for row in ran[:1 if sets_value else 200]
                         if action_outcomes.row_content_digest(row) == content), None)
        if existing is not None:
            rec = action_drafts.draft_record(existing)
            return {
                "ok": True,
                "mode": "full_auto",
                "autoExecuted": True,
                "replayed": True,
                "draftId": rec["id"],
                "actionKind": rec["actionKind"],
                "title": rec["title"],
                "summary": rec["summary"],
                "receipt": rec["receipt"],
                "complete": not rec["shortfall"],
                "message": (f"已经是这个状态：本轮刚执行过「{rec['title']}」，这次没有重复写入。" if sets_value
                            else f"本轮已执行过内容相同的动作「{rec['title']}」，这次没有重复写入。")
                + (f"上次没有全部成功：{rec['shortfall']}。" if rec["shortfall"] else "")
                + ("" if sets_value else "用户确实要再建一份时，请他在新消息里说明。"),
            }
        now = timezone.now()
        # A write still running or with an unknown result is never started again, however it
        # is worded: the same content at any age, or the same kind of action in this turn.
        family = action_outcomes.action_family(clean_payload)
        pending = AiConfirmedActionDraft.objects.filter(
            Q(status="confirmed") | Q(status="failed", receipt_json__contains='"outcome":"unknown"'),
            owner_email=owner_email,
            action_kind=action_kind,
        ).order_by("-created_at")[:200]
        unfinished = next((
            row for row in pending
            if action_outcomes.row_content_digest(row) == content
            or (f'"operationId":"{operation.id}"' in row.receipt_json and action_outcomes.row_family(row) == family)
        ), None)
        if unfinished is not None:
            return {
                "ok": False,
                "mode": "full_auto",
                "autoExecuted": False,
                "draftId": unfinished.id,
                "actionKind": action_kind,
                "error": {
                    "code": action_outcomes.RESULT_UNKNOWN_CODE,
                    "message": "相同动作正在执行或结果还不确定，本次没有执行。请先到系统里核对；"
                    "确需再做一次，请关闭全程授权后用确认卡执行。" + unfinished.error_message,
                },
            }
        confirm_code = action_drafts._generate_confirm_code(owner_email)
        row = AiConfirmedActionDraft.objects.create(
            id=uid("ai-act-draft"),
            owner_email=owner_email,
            project_id=None,
            action_kind=action_kind,
            title=title,
            summary=summary,
            payload_json=payload_json,
            payload_digest=payload_digest,
            confirm_code=confirm_code,
            source_channel="web",
            expires_at=now + timedelta(minutes=action_drafts.DRAFT_TTL_MINUTES),
            risk_level=action_drafts.RISK_BY_KIND.get(action_kind, "medium"),
            status="confirmed",
            receipt_json=canonical({
                "operationId": operation.id,
                "requestId": request_id,
                "executionMode": exec_mode,
                "lowRiskAutoApproved": bool(low_risk_auto),
            }),
            confirmed_at=now,
            created_at=now,
            updated_at=now,
        )
        draft_id = row.id

    # Phase 2 (outside mutation lock) — call owning domain writer or DWS bridge
    try:
        receipt, _delivery = action_drafts.dispatch_action_payload(
            action_kind,
            clean_payload,
            payload_digest,
            principal,
            draft_id=draft_id,
        )
    except Exception as error:
        failure = action_outcomes.record_failure(
            AiConfirmedActionDraft.objects.get(id=draft_id), error, extra={"operationId": operation.id},
        )
        elapsed_ms = int((timezone.now() - started).total_seconds() * 1000)
        with mutation(principal):
            audit(
                principal,
                operation.id,
                name,
                "failed",
                arguments={"actionKind": action_kind, "subAction": clean_payload.get("subAction"), "mode": exec_mode},
                provider_call_id=request_id,
                error_code=failure.code,
                duration=elapsed_ms,
                surface="pi_business",
            )
        return {
            "ok": False,
            "mode": exec_mode,
            "autoExecuted": False,
            "draftId": draft_id,
            "actionKind": action_kind,
            "error": {"code": failure.code, "message": str(failure)},
        }

    # Phase 3 (inside mutation) — commit receipt, audit & live chat receipt event
    receipt_with_meta = {
        **receipt,
        "autoConfirmed": True,
        "lowRiskAutoApproved": bool(low_risk_auto),
        "executionMode": exec_mode,
        "operationId": operation.id,
        "requestId": request_id,
    }
    receipt_summary = _extract_receipt_summary(action_kind, clean_payload, receipt_with_meta)
    missed = action_outcomes.shortfall(receipt_with_meta)
    if missed:
        receipt_summary["shortfall"] = missed
    elapsed_ms = int((timezone.now() - started).total_seconds() * 1000)
    # The write has happened: record that first, so a failing audit or chat event
    # cannot leave the draft looking unfinished.
    with mutation(principal):
        done_at = timezone.now()
        AiConfirmedActionDraft.objects.filter(id=draft_id).update(
            status="executed",
            receipt_json=canonical(receipt_with_meta),
            executed_at=done_at,
            updated_at=done_at,
        )
    try:
        with mutation(principal):
            audit(
                principal,
                operation.id,
                name,
                "succeeded",
                arguments={"actionKind": action_kind, "subAction": clean_payload.get("subAction"), "mode": exec_mode},
                result={"draftId": draft_id, **receipt_summary},
                provider_call_id=request_id,
                duration=elapsed_ms,
                surface="pi_business",
            )
            session = PiSession.objects.select_for_update().get(pk=operation.session_id)
            service.event(
                session,
                "auto_action_executed",
                {
                    "draftId": draft_id,
                    "actionKind": action_kind,
                    "subAction": clean_payload.get("subAction") or action_kind,
                    "title": title,
                    "summary": summary,
                    "payloadDigest": payload_digest[:12],
                    "objectUrl": receipt_summary.get("objectUrl", ""),
                    "receiptSummary": receipt_summary,
                    "executedAt": done_at.isoformat(),
                },
                operation,
            )
    except Exception as error:
        logger.error("full_auto_record_failed draft=%s error=%s", draft_id, type(error).__name__)

    mode_label = "低风险自动执行" if low_risk_auto else "全程自动授权"
    message = (
        f"已按当前会话【{mode_label}】处理「{title}」，但没有全部成功：{missed}。"
        "请如实告诉用户哪些没有成功；不要自行重试，先核对。"
        if missed else
        f"已按当前会话【{mode_label}】直接落库执行成功：「{title}」。请向用户准确汇报回执中的单号、数量及链接。"
    )
    return {
        "ok": True,
        "complete": not missed,
        "mode": exec_mode,
        "autoExecuted": True,
        "lowRiskAutoApproved": bool(low_risk_auto),
        "replayed": False,
        "draftId": draft_id,
        "actionKind": action_kind,
        "title": title,
        "summary": summary,
        "objectUrl": receipt_summary.get("objectUrl", ""),
        "receipt": receipt_with_meta,
        "message": message,
    }
