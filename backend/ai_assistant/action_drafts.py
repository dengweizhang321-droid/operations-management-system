"""Phase 4-B & Full DingTalk Integration: Confirmed Business, DWS & System Action Drafts.

Supports:
- `browser_action_draft` (AI browser): made only by pi_browser, confirmed only by
  its owner on the web, never by code, DingTalk, schedules or full_auto
- SHA-256 payload digest binding + 4-char unambiguous `confirm_code` (for direct in-DingTalk `确认 XXXX` / `取消 XXXX`)
- 15-minute expiry (`expires_at`) on pending drafts
- Strict L1 unscoped admin enforcement on all DWS writes, proactive bot notifications, and system operations
- Stage C file generation (`generate_file`) with an optional DingTalk Drive `/AI生成归档-YYYY-MM/` archive draft
- Stage D 5791 autoimport status inspection (`autoimport_status`)
"""
from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.utils import timezone

from . import action_cards, action_outcomes, business_actions, replenishment_actions
from . import daily_work_trace, dingtalk, dingtalk_settings, dingtalk_transport, dws_bridge, file_generator, system_actions, work_trace_bridge
from .policy import (
    AiError,
    authorize_owner,
    canonical,
    choice,
    current_principal,
    digest,
    fields,
    identifier,
    mutation,
    owned,
    text,
    uid,
)
from .project_models import ACTION_DRAFT_KINDS, AiConfirmedActionDraft

logger = logging.getLogger(__name__)

DWS_KIND_TO_COMMAND = {
    "dingtalk_calendar_draft": "calendar.create",
    "dingtalk_calendar_reschedule_draft": "calendar.reschedule",
    "dingtalk_calendar_cancel_draft": "calendar.cancel",
    "dingtalk_todo_draft": "todo.create",
    "dingtalk_todo_complete_draft": "todo.complete",
    "dingtalk_doc_draft": "doc.draft",
    "dingtalk_sheet_draft": "sheet.create",
    "dingtalk_aitable_upsert_draft": "aitable.upsert",
    "dingtalk_drive_archive_draft": "drive.archive_file",
    "dingtalk_reminder_draft": "reminder.send",
    "dingtalk_oa_approve_draft": "oa.approve",
    "dingtalk_oa_reject_draft": "oa.reject",
    "dingtalk_mail_draft": "mail.send",
}

L1_ADMIN_ONLY_KINDS = frozenset(DWS_KIND_TO_COMMAND.keys()) | frozenset({
    "dingtalk_bot_notify_draft",
    "system_autoimport_trigger_draft",
    "system_space_image_draft",
    "system_knowledge_ingest_draft",
    "system_config_update_draft",
    "finance_workbook_import_draft",
    "inventory_plan_action",
    "workflow_operation_action",
    "auxiliary_config_action",
})

DOMAIN_DISPATCH_KINDS = frozenset({
    "finance_workbook_import_draft",
    "replenishment_dispatch_draft",
    "netshop_exclusion_draft",
    "jzt_negative_keyword_draft",
})

UNSCOPED_OPERATOR_OR_ADMIN_KINDS = frozenset({
    "replenishment_dispatch_draft",
    "netshop_exclusion_draft",
    "jzt_negative_keyword_draft",
})

BROWSER_DRAFT_KIND = "browser_action_draft"

RISK_BY_KIND = {
    "dingtalk_calendar_draft": "medium",
    "dingtalk_calendar_reschedule_draft": "medium",
    "dingtalk_calendar_cancel_draft": "high",
    "dingtalk_todo_draft": "low",
    "dingtalk_todo_complete_draft": "low",
    "dingtalk_doc_draft": "low",
    "dingtalk_sheet_draft": "low",
    "dingtalk_aitable_upsert_draft": "medium",
    "dingtalk_drive_archive_draft": "low",
    "dingtalk_reminder_draft": "medium",
    "dingtalk_bot_notify_draft": "medium",
    "dingtalk_oa_approve_draft": "high",
    "dingtalk_oa_reject_draft": "high",
    "dingtalk_mail_draft": "high",
    "system_autoimport_trigger_draft": "medium",
    "system_space_image_draft": "low",
    "system_knowledge_ingest_draft": "low",
    "system_config_update_draft": "high",
    "inventory_plan_action": "medium",
    "workflow_operation_action": "low",
    "auxiliary_config_action": "low",
    "jd_promotion_adjustment_draft": "high",
    "replenishment_draft": "high",
    "finance_workbook_import_draft": "high",
    "replenishment_dispatch_draft": "high",
    "netshop_exclusion_draft": "high",
    "jzt_negative_keyword_draft": "high",
    BROWSER_DRAFT_KIND: "high",
}

_CONFIRM_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
DRAFT_TTL_MINUTES = 15
BROWSER_DRAFT_TTL_MINUTES = 5
BROWSER_RESULT_UNKNOWN = "结果不确定，请先在 AI 浏览器里核对，不要直接重做"
# The service states that nothing was executed for these. Anything else from
# `perform` (timeout, lost connection, unreadable reply ...) is unknown.
_BROWSER_NOT_EXECUTED = frozenset({
    "browser_element_changed", "browser_proposal_expired", "browser_action_forbidden", "browser_busy",
    "browser_url_blocked", "browser_tab_not_found", "browser_step_limit", "invalid_request", "invalid_signature",
    # Switched off before the last step; after it the service answers with an outcome instead.
    "browser_disabled",
})


def withhold_codes(draft_ids) -> None:
    """No DingTalk message carried these codes: the drafts can only be confirmed on the web page."""
    wanted = [str(item) for item in draft_ids if item]
    if not wanted:
        return
    with mutation():
        AiConfirmedActionDraft.objects.filter(id__in=wanted, status="draft").update(confirm_code="")


def _generate_confirm_code(owner_email: str) -> str:
    active_codes = set(
        AiConfirmedActionDraft.objects.filter(
            status="draft",
        ).values_list("confirm_code", flat=True)
    ) | set(
        AiConfirmedActionDraft.objects.filter(
            owner_email=owner_email.lower(),
        )
        .order_by("-created_at")[:40]
        .values_list("confirm_code", flat=True)
    )
    for _ in range(40):
        code = "".join(secrets.choice(_CONFIRM_ALPHABET) for _ in range(4))
        if code not in active_codes:
            return code
    return "".join(secrets.choice(_CONFIRM_ALPHABET) for _ in range(6))


def _default_dingtalk_config_reader():
    config_path = os.environ.get("TERUISI_DINGTALK_CONFIG_PATH")
    if not config_path:
        runtime_dir = os.environ.get("TERUISI_MAC_RUNTIME")
        if runtime_dir:
            candidate = Path(runtime_dir).parent / "pg" / "dingtalk-ask.json"
            if candidate.is_file():
                config_path = str(candidate)
    if not config_path:
        raise AiError("当前进程未配置钉钉机器人配置文件路径（TERUISI_DINGTALK_CONFIG_PATH）", "not_configured", 503)
    return lambda: dingtalk_settings.effective(dingtalk.load_config(config_path))


def draft_record(row: AiConfirmedActionDraft) -> dict[str, Any]:
    try:
        payload = json.loads(row.payload_json or "{}")
    except ValueError:
        payload = {}
    if row.action_kind in business_actions.BUSINESS_KINDS and isinstance(payload, dict):
        # A second copy of the request and summary, only for the check at confirm time (which reads the row).
        payload.pop("basis", None)
    try:
        receipt = json.loads(row.receipt_json or "{}")
    except ValueError:
        receipt = {}
    return {
        "id": row.id,
        "ownerEmail": row.owner_email,
        "projectId": row.project_id,
        "actionKind": row.action_kind,
        "title": row.title,
        "summary": row.summary,
        "payload": payload,
        "payloadDigest": row.payload_digest,
        "confirmCode": row.confirm_code or "",
        "sourceChannel": row.source_channel or "web",
        "expiresAt": row.expires_at.isoformat() if row.expires_at else None,
        "riskLevel": row.risk_level,
        "status": row.status,
        "receipt": receipt,
        "shortfall": action_outcomes.shortfall(receipt) if row.status == "executed" else "",
        "errorMessage": row.error_message,
        "confirmedAt": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "executedAt": row.executed_at.isoformat() if row.executed_at else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def refuse_ignored(action_kind: str, payload: Any, title: str) -> None:
    """An argument the write does not take is refused, not accepted and then dropped."""
    if not isinstance(payload, dict):
        return
    if action_kind == "dingtalk_calendar_reschedule_draft":
        # The tools copy the draft's own title into the payload; anything else there is a new name.
        name = str(payload.get("title") or "").strip()
        if name and name != str(title).strip():
            raise AiError("改期日程只能改时间，不支持改名称。要改名称请到钉钉日历里改；只改时间请去掉 payload 里的 title。",
                          "invalid_request", 400)
    if action_kind == "dingtalk_aitable_upsert_draft" and payload.get("keyField"):
        raise AiError("AI 表格写入不支持 keyField（按某一列匹配已有记录）。去掉它再试，记录按 records 原样写入。",
                      "invalid_request", 400)


def _validate_kind_payload(action_kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AiError("草稿载荷必须为对象", "invalid_request", 400)
    if action_kind == BROWSER_DRAFT_KIND:
        # The one gate create_draft, pi_full_auto and dingtalk_schedules share.
        raise AiError("网页操作确认只能由 AI 浏览器工具生成", "access_denied", 403)
    if action_kind == "jd_promotion_adjustment_draft":
        items = payload.get("adjustments")
        if not isinstance(items, list) or not items or len(items) > 50:
            raise AiError("京准通推广调整草稿必须提供 1-50 条调整建议（adjustments）", "invalid_request", 400)
        normalized = []
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise AiError(f"第 {idx} 条调整建议格式无效", "invalid_request", 400)
            op_type = choice(
                str(item.get("actionType") or ""),
                ["bid_adjust", "budget_adjust", "add_keyword", "negative_keyword", "pause_sku"],
                "actionType",
            )
            normalized.append({
                "sku": text(str(item.get("sku") or ""), "sku", 120, empty=True),
                "campaign": text(str(item.get("campaign") or ""), "campaign", 160, empty=True),
                "actionType": op_type,
                "currentValue": text(str(item.get("currentValue") or ""), "currentValue", 120, empty=True),
                "suggestedValue": text(str(item.get("suggestedValue") or ""), "suggestedValue", 120),
                "reason": text(str(item.get("reason") or ""), "reason", 300),
            })
        return {
            "shop": text(str(payload.get("shop") or ""), "shop", 120),
            "platform": text(str(payload.get("platform") or "京东"), "platform", 60),
            "adjustments": normalized,
            "executionMode": "manual_export_receipt",
        }
    if action_kind == "dingtalk_calendar_draft":
        out: dict[str, Any] = {
            "title": text(str(payload.get("title") or ""), "title", 200),
            "start": text(str(payload.get("start") or ""), "start", 64),
            "end": text(str(payload.get("end") or ""), "end", 64),
        }
        for k, limit in (("description", 2000), ("location", 200), ("with", 300)):
            if payload.get(k):
                out[k] = text(str(payload[k]), k, limit, empty=True)
        return out
    if action_kind == "dingtalk_calendar_reschedule_draft":
        # Only the time changes: see refuse_ignored for a new name.
        return {
            "eventId": text(str(payload.get("eventId") or ""), "eventId", 200),
            "start": text(str(payload.get("start") or ""), "start", 64),
            "end": text(str(payload.get("end") or ""), "end", 64),
        }
    if action_kind == "dingtalk_calendar_cancel_draft":
        return {"eventId": text(str(payload.get("eventId") or ""), "eventId", 200)}
    if action_kind == "dingtalk_todo_draft":
        out = {"title": text(str(payload.get("title") or ""), "title", 200)}
        for k, limit in (("description", 1000), ("dueAt", 64), ("assignTo", 100)):
            if payload.get(k):
                out[k] = text(str(payload[k]), k, limit, empty=True)
        return out
    if action_kind == "dingtalk_todo_complete_draft":
        return {"taskId": text(str(payload.get("taskId") or ""), "taskId", 200)}
    if action_kind == "dingtalk_doc_draft":
        out = {"title": text(str(payload.get("title") or ""), "title", 200)}
        if payload.get("content") is not None:
            out["content"] = text(str(payload.get("content") or ""), "content", 20000, empty=True)
        if payload.get("folder"):
            out["folder"] = text(str(payload["folder"]), "folder", 160, empty=True)
        elif payload.get("workspace"):
            out["workspace"] = text(str(payload["workspace"]), "workspace", 160, empty=True)
        return out
    if action_kind == "dingtalk_sheet_draft":
        out = {"title": text(str(payload.get("title") or ""), "title", 200)}
        if payload.get("sheetName"):
            out["sheetName"] = text(str(payload["sheetName"]), "sheetName", 60, empty=True)
        headers = payload.get("headers") or []
        rows = payload.get("rows") or payload.get("values") or []
        if not isinstance(headers, list) or not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
            raise AiError("在线表格草稿的 headers 和 rows 必须为数组", "invalid_request", 400)
        if not headers and not rows:
            raise AiError("在线表格草稿必须提供 headers 或 rows", "invalid_request", 400)
        # Refused, never cut: a shortened sheet would read as the whole one.
        if len(rows) > 500 or any(len(r) > 60 for r in [headers, *rows]):
            raise AiError("在线表格草稿最多 500 行、60 列，请分次生成", "payload_too_large", 413)
        out["headers"] = ["" if h is None else text(str(h), "headers", 120, empty=True) for h in headers]
        out["rows"] = [["" if c is None else text(str(c), "rows", 500, empty=True) for c in r] for r in rows]
        return out
    if action_kind == "dingtalk_aitable_upsert_draft":
        base_id = text(str(payload.get("baseId") or ""), "baseId", 160)
        table_id = text(str(payload.get("tableId") or ""), "tableId", 160)
        records = payload.get("records")
        if not isinstance(records, list) or not records or len(records) > 100:
            raise AiError("AI 表格写入草稿必须包含 1-100 条 records", "invalid_request", 400)
        out = {"baseId": base_id, "tableId": table_id, "records": records}
        return out
    if action_kind == "dingtalk_drive_archive_draft":
        # A reference to the generated file, never its bytes: drafts are listed on the web.
        month = timezone.now().astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        return {
            "generatedFileId": identifier(payload.get("generatedFileId"), "generatedFileId"),
            "fileName": text(str(payload.get("fileName") or ""), "fileName", 200),
            "sha256": text(str(payload.get("sha256") or ""), "sha256", 64),
            "folderName": text(str(payload.get("folderName") or ""), "folderName", 120, empty=True)
            or f"AI生成归档-{month}",
        }
    if action_kind == "dingtalk_oa_approve_draft" or action_kind == "dingtalk_oa_reject_draft":
        out = {
            "instanceId": text(str(payload.get("instanceId") or ""), "instanceId", 200),
            "taskId": text(str(payload.get("taskId") or ""), "taskId", 200),
        }
        if payload.get("remark"):
            out["remark"] = text(str(payload["remark"]), "remark", 500, empty=True)
        return out
    if action_kind == "dingtalk_mail_draft":
        out = {
            "to": text(str(payload.get("to") or ""), "to", 300),
            "subject": text(str(payload.get("subject") or ""), "subject", 200),
            "content": text(str(payload.get("content") or ""), "content", 20000),
        }
        if payload.get("cc"):
            out["cc"] = text(str(payload["cc"]), "cc", 300, empty=True)
        return out
    if action_kind == "dingtalk_bot_notify_draft":
        target_kind = choice(str(payload.get("targetKind") or ""), ["staff", "group"], "targetKind")
        out = {
            "targetKind": target_kind,
            "targetId": text(str(payload.get("targetId") or ""), "targetId", 256),
            "targetLabel": text(str(payload.get("targetLabel") or ""), "targetLabel", 120, empty=True),
            "content": text(str(payload.get("content") or ""), "content", 6000),
        }
        if payload.get("purpose") == "purchase_sheet_group_notify":
            out["purpose"] = "purchase_sheet_group_notify"
            for key in ("totalQuantity", "supplierCount", "itemCount"):
                val = payload.get(key)
                if type(val) is int and val >= 0:
                    out[key] = val
            if payload.get("generatedDate"):
                out["generatedDate"] = text(str(payload["generatedDate"]), "generatedDate", 32, empty=True)
            if type(payload.get("suppressed")) is bool:
                out["suppressed"] = payload["suppressed"]
        return out
    if action_kind == "system_autoimport_trigger_draft":
        out = {}
        if payload.get("logicalRunId"):
            out["logicalRunId"] = text(str(payload["logicalRunId"]), "logicalRunId", 64)
        if payload.get("ruleKey"):
            out["ruleKey"] = text(str(payload["ruleKey"]), "ruleKey", 120)
        if not out:
            raise AiError("重新排队自动导入草稿必须提供 logicalRunId 或 ruleKey", "invalid_request", 400)
        return out
    if action_kind == "system_space_image_draft":
        return {
            "scene": choice(str(payload.get("scene") or "product_main"), ["product_main", "detail_selling_point", "campaign_visual", "buyer_show_draft"], "scene"),
            "productName": text(str(payload.get("productName") or payload.get("title") or ""), "productName", 200),
            "brand": text(str(payload.get("brand") or ""), "brand", 100, empty=True),
            "sku": text(str(payload.get("sku") or ""), "sku", 120, empty=True),
            "sellingPoints": text(str(payload.get("sellingPoints") or ""), "sellingPoints", 800, empty=True),
            "additionalInstructions": text(str(payload.get("additionalInstructions") or ""), "additionalInstructions", 800, empty=True),
        }
    if action_kind == "system_knowledge_ingest_draft":
        return {
            "title": text(str(payload.get("title") or ""), "title", 180),
            "category": text(str(payload.get("category") or "产品知识"), "category", 80, empty=True),
            "fileName": text(str(payload.get("fileName") or f"{payload.get('title') or '知识文档'}.md"), "fileName", 160),
            "content": text(str(payload.get("content") or ""), "content", 120000),
        }
    if action_kind == "system_config_update_draft":
        target = choice(
            str(payload.get("target") or ""),
            ["dingtalk_colleagues", "dingtalk_schedule", "default_model", "replenishment_plan_note", "subdivision_mapping_note"],
            "target",
        )
        out = dict(payload)
        out["target"] = target
        action_cards.check_switch(out)
        return out
    if action_kind == "finance_workbook_import_draft":
        workbook_kind = choice(str(payload.get("workbookKind") or ""), ["monthly_finance", "shipping_rate"], "workbookKind")
        raw_hash = str(payload.get("rawFileHash") or payload.get("fileDigest") or "").strip().lower()
        if len(raw_hash) != 64 or any(c not in "0123456789abcdef" for c in raw_hash):
            raise AiError("财报导入草稿缺少有效的 64 位 SHA-256 摘要（rawFileHash）", "invalid_request", 400)
        if not isinstance(payload.get("normalizedPayload"), dict) and not str(payload.get("nodeId") or "").strip():
            raise AiError("财报导入草稿必须提供 normalizedPayload 或 nodeId", "invalid_request", 400)
        out = dict(payload)
        out["workbookKind"] = workbook_kind
        out["rawFileHash"] = raw_hash
        return out
    if action_kind == "replenishment_dispatch_draft":
        unknown = set(payload) - system_actions._REPLENISHMENT_DISPATCH_ALLOWED_KEYS
        if unknown:
            raise AiError(f"备货派单草稿包含未授权字段：{sorted(unknown)[0]}", "invalid_request", 400)
        plan_ids = payload.get("planIds")
        items = payload.get("items")
        has_plans = isinstance(plan_ids, list) and len(plan_ids) > 0
        has_items = isinstance(items, list) and len(items) > 0
        if not has_plans and not has_items:
            raise AiError("备货派单草稿必须提供非空的 planIds 或 items", "invalid_request", 400)
        if "skipFreshnessCheck" in payload and type(payload["skipFreshnessCheck"]) is not bool:
            raise AiError("skipFreshnessCheck 必须是布尔值", "invalid_request", 400)
        if payload.get("payloadSha256") and payload.get("expectedSha256") and str(payload["payloadSha256"]) != str(payload["expectedSha256"]):
            raise AiError("备货派单草稿摘要不一致", "digest_mismatch", 409)
        return dict(payload)
    if action_kind == "netshop_exclusion_draft":
        if payload.get("action") == "revert":
            if payload.get("exclusionId") is None and payload.get("id") is None:
                raise AiError("撤销剔除草稿必须提供 exclusionId", "invalid_request", 400)
            return dict(payload)
        raw_items = payload.get("exclusions") if isinstance(payload.get("exclusions"), list) else [payload]
        if not raw_items:
            raise AiError("网店剔除草稿必须包含至少一条剔除明细", "invalid_request", 400)
        forbidden = ("aov_spike", "order_amount_spike", "客单突刺", "客单价突刺", "客单异常")
        for idx, item in enumerate(raw_items, 1):
            if not isinstance(item, dict):
                raise AiError(f"第 {idx} 条剔除明细格式无效", "invalid_request", 400)
            for k in ("triggerSource", "trigger_source", "signalType", "signal_type", "autoRule", "reason"):
                val = str(item.get(k) or "").strip().lower()
                if any(tok in val for tok in forbidden):
                    raise AiError("严禁按客单价突刺触发剔除", "forbidden_exclusion_trigger", 422)
            text(str(item.get("platform") or ""), "platform", 32)
            text(str(item.get("shopName") or item.get("shop_name") or ""), "shopName", 100)
            text(str(item.get("businessDate") or item.get("business_date") or ""), "businessDate", 10)
            text(str(item.get("code") or ""), "code", 200)
            text(str(item.get("triggerSource") or item.get("trigger_source") or ""), "triggerSource", 32)
        return dict(payload)
    if action_kind == "jzt_negative_keyword_draft":
        if not str(payload.get("shopName") or payload.get("shop_name") or "").strip() and not payload.get("configId") and not payload.get("config_id"):
            raise AiError("京准通否词草稿必须提供 shopName 或 configId", "invalid_request", 400)
        action_name = str(payload.get("action") or "confirm_negative_draft").strip()
        if action_name not in {"confirm_negative_draft", "apply_negatives", "live_dispatch", "verify_negatives", "reset_fuse"}:
            raise AiError("京准通草稿 action 无效", "invalid_request", 400)
        if action_name in {"confirm_negative_draft", "apply_negatives", "live_dispatch"}:
            has_items = isinstance(payload.get("items"), list) and len(payload["items"]) > 0
            has_tickets = isinstance(payload.get("ticketIds"), list) and len(payload["ticketIds"]) > 0
            if not has_items and not has_tickets:
                raise AiError("京准通否词草稿必须提供 items 或 ticketIds", "invalid_request", 400)
        return dict(payload)
    if action_kind == "inventory_plan_action":
        sub_action = choice(
            str(payload.get("subAction") or ""),
            [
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
            ],
            "subAction",
        )
        if sub_action == "batch_create_plans" and isinstance(payload.get("items"), list) and len(payload["items"]) > 200:
            raise AiError("批量新建备货计划最多 200 条 items 明细", "invalid_request", 400)
        out = dict(payload)
        out["subAction"] = sub_action
        return out
    if action_kind == "workflow_operation_action":
        sub_action = choice(
            str(payload.get("subAction") or ""),
            [
                "create_work_plan",
                "update_work_plan",
                "add_task_comment",
                "add_task_reminder",
                "create_inventory_work_item",
                "create_operation_record",
                "update_operation_record",
                "create_launch_project",
                "update_launch_project",
                "update_launch_stage",
            ],
            "subAction",
        )
        out = dict(payload)
        out["subAction"] = sub_action
        return out
    if action_kind == "auxiliary_config_action":
        sub_action = choice(
            str(payload.get("subAction") or ""),
            [
                "update_cs_auto_analysis_settings",
                "update_new_product_weekly_report_config",
                "create_product_line",
                "update_product_line",
                "create_work_template",
                "update_work_template",
            ],
            "subAction",
        )
        out = dict(payload)
        out["subAction"] = sub_action
        return out
    if action_kind in DWS_KIND_TO_COMMAND:
        title = text(str(payload.get("title") or ""), "title", 200)
        out = dict(payload)
        out["title"] = title
        return out
    return payload


def stale_stock_warning(action_kind: str, payload: dict[str, Any], principal) -> str:
    """First line of a draft that switches the stale-stock check off: which day the stock is from."""
    if action_kind == "inventory_plan_action" and payload.get("acknowledgeStale") is True:
        path, query = "/api/inventory/overview", "view=overview&page=1&pageSize=1"
    elif action_kind == "replenishment_dispatch_draft" and payload.get("skipFreshnessCheck") is True:
        # Against today, as the dispatch gate judges it, whatever date the draft names.
        path, query = "/api/inventory/replenishment/summary", ""
    else:
        return ""
    unreadable = "⚠️ 本单忽略库存过期检查，库存数据日期没能读到，请先到库存页核对；确认后仍按现有数据下单。"
    try:
        data = system_actions._signed_get_json(
            system_actions._inventory_reader_base(), path, query, principal,
            timeout=8, error_code="inventory_freshness_read_failed", service_label="库存读取服务",
        )
    except AiError:
        return unreadable
    if action_kind == "inventory_plan_action":
        sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
        day = sync.get("inventoryAsOf")
        if not day:
            return unreadable
        if sync.get("inventoryStale"):
            return f"⚠️ 库存数据是 {day} 的，已过期；确认后仍按这份数据建单。"
        return f"⚠️ 本单设置了忽略过期检查（当前库存数据日期 {day}）。"
    snapshots = data.get("snapshots") if isinstance(data.get("snapshots"), dict) else {}
    names = {"own_stock": "吉客云分仓", "tmall_warehouse": "天猫仓", "jd_warehouse": "京东仓"}
    stale = [
        f"{names.get(key, key)} {info.get('snapshotDate') or '无数据'}"
        for key, info in snapshots.items()
        if isinstance(info, dict) and info.get("required") and not info.get("fresh")
    ]
    if stale:
        return f"⚠️ 库存数据已过期（{'、'.join(stale)}）；确认后仍按这些数据下单。"
    return "⚠️ 本单设置了忽略过期检查（当前各仓库存数据未过期）。"


def reads_before_saving(body: dict[str, Any]) -> bool:
    """Creating this draft asks another service first, so no write lock may be held around it."""
    inner = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    return (inner.get("acknowledgeStale") is True or inner.get("skipFreshnessCheck") is True
            or body.get("actionKind") in business_actions.BUSINESS_KINDS | action_cards.READING_KINDS)


def create_draft(body: dict[str, Any], principal, *, stock_warning: str | None = None,
                 described: tuple[str, str, dict[str, Any]] | None = None, summary_limit: int = 800) -> dict[str, Any]:
    """A caller that holds the write lock reads ``stock_warning`` and ``described`` before taking it."""
    current_principal(principal, write=True)
    fields(
        body,
        {"action", "actionKind", "title", "summary", "payload", "projectId", "sourceChannel"},
        {"actionKind", "title", "payload"},
    )
    action_kind = choice(body["actionKind"], list(ACTION_DRAFT_KINDS), "actionKind")
    if action_kind in L1_ADMIN_ONLY_KINDS:
        dws_bridge.require_l1_admin(principal)
    elif action_kind in UNSCOPED_OPERATOR_OR_ADMIN_KINDS:
        system_actions.require_unscoped_operator_or_admin(principal, "创建该业务确认草稿")
    title = text(body["title"], "title", 200)
    # A schedule's summary is what the person approves, so its pushes may store all of it.
    summary = text(body.get("summary", ""), "summary", summary_limit, empty=True)
    project_id = identifier(body["projectId"], "projectId") if body.get("projectId") else None
    source_channel = choice(str(body.get("sourceChannel") or "web"), ["web", "dingtalk"], "sourceChannel")
    requested = body["payload"]
    note = ""
    if action_kind in business_actions.BUSINESS_KINDS:
        # Chat or web card, the person confirms from what they read: the server writes it, not the model.
        web = source_channel == "web"
        if web:
            note = business_actions.ai_note(title, summary)
        if not web:
            requested = replenishment_actions.drop_unsaid_repeat(requested, principal)
        title, summary, payload = described or business_actions.describe(action_kind, requested, principal, web=web)
        # What it was written from, so that confirming can tell whether anything moved.
        requested = {**payload, "basis": {"request": requested, "summary": summary, "web": web}}
    refuse_ignored(action_kind, requested, title)
    clean_payload = _validate_kind_payload(action_kind, requested)
    if action_kind in action_cards.CARD_KINDS:
        if source_channel == "web":
            note = business_actions.ai_note(title, summary)
        title, summary = described[:2] if described else action_cards.describe(action_kind, clean_payload, principal)
    server_written = action_kind in business_actions.BUSINESS_KINDS | action_cards.CARD_KINDS
    if source_channel == "web":
        # DingTalk business drafts get the same line when bound to their conversation.
        summary = action_outcomes.with_warning(
            summary, action_outcomes.repeat_warning(principal.email.lower(), action_kind, clean_payload),
            limit=None if server_written else max(2000, summary_limit))
    warning = stale_stock_warning(action_kind, clean_payload, principal) if stock_warning is None else stock_warning
    if warning:
        # The person confirming must see it first. A system summary is never cut.
        summary = f"{warning}\n{summary}"
        if not server_written:
            summary = summary[:max(2000, summary_limit)]
    if note:
        summary = f"{summary}\n{note}"
    payload_json = canonical(clean_payload)
    payload_digest = digest({"actionKind": action_kind, "title": title, "payload": clean_payload})
    with mutation(principal):
        now = timezone.now()
        confirm_code = _generate_confirm_code(principal.email)
        risk_level = (
            "high"
            if clean_payload.get("purpose") == "purchase_sheet_group_notify"
            else RISK_BY_KIND[action_kind]
        )
        row = AiConfirmedActionDraft.objects.create(
            id=uid("ai-act-draft"),
            owner_email=principal.email.lower(),
            project_id=project_id,
            action_kind=action_kind,
            title=title,
            summary=summary,
            payload_json=payload_json,
            payload_digest=payload_digest,
            confirm_code=confirm_code,
            source_channel=source_channel,
            expires_at=now + timedelta(minutes=DRAFT_TTL_MINUTES),
            risk_level=risk_level,
            status="draft",
            created_at=now,
            updated_at=now,
        )
    return {"item": draft_record(row)}


def create_browser_draft(principal, payload: dict[str, Any], title: str) -> AiConfirmedActionDraft:
    """Only pi_browser calls this, inside its own mutation(). The new card
    replaces the conversation's older pending ones (the service already dropped
    their proposals).
    """
    now = timezone.now()
    AiConfirmedActionDraft.objects.filter(
        action_kind=BROWSER_DRAFT_KIND, status="draft", owner_email=principal.email.lower(),
        payload_json__contains=canonical({"sessionId": payload["sessionId"]})[1:-1],
    ).update(status="rejected", error_message="已被新的操作替代", updated_at=now)
    return AiConfirmedActionDraft.objects.create(
        id=uid("ai-act-draft"),
        owner_email=principal.email.lower(),
        action_kind=BROWSER_DRAFT_KIND,
        title=title,
        summary=f"AI 浏览器：{payload['host']}，{len(payload['steps'])} 步操作",
        payload_json=canonical(payload),
        payload_digest=digest({"actionKind": BROWSER_DRAFT_KIND, "title": title, "payload": payload}),
        confirm_code="",
        source_channel="web",
        expires_at=now + timedelta(minutes=BROWSER_DRAFT_TTL_MINUTES),
        risk_level=RISK_BY_KIND[BROWSER_DRAFT_KIND],
        status="draft",
        created_at=now,
        updated_at=now,
    )


def _authorize_draft_actor(
    row: AiConfirmedActionDraft,
    principal,
    *,
    action_label: str = "操作该确认草稿",
    conversation_type: str = "",
    conversation_id: str = "",
    config_reader=None,
) -> None:
    if row.action_kind == BROWSER_DRAFT_KIND:
        # Owner only, whatever conversation the request claims to come from.
        dws_bridge.require_l1_admin(principal)
        authorize_owner(row, principal)
        return
    if row.action_kind in L1_ADMIN_ONLY_KINDS:
        dws_bridge.require_l1_admin(principal)
    elif row.action_kind in UNSCOPED_OPERATOR_OR_ADMIN_KINDS:
        system_actions.require_unscoped_operator_or_admin(principal, action_label)

    # A business command given in DingTalk is only answered where it was given,
    # so a group draft cannot be confirmed from a private chat or the reverse.
    if (row.action_kind in business_actions.BUSINESS_KINDS and row.source_channel == "dingtalk"
            and conversation_type and not business_actions.bound_to(row, conversation_id)):
        raise AiError("这张草稿只能在发起它的钉钉会话里确认或取消", "access_denied", 403)

    # A business action is its requester's alone, even inside the same group.
    if row.action_kind in business_actions.BUSINESS_KINDS and row.owner_email.lower() != principal.email.lower():
        raise AiError("这张草稿只能由发起它的本人确认或取消", "access_denied", 403)

    if row.owner_email.lower() == principal.email.lower():
        authorize_owner(row, principal)
        return

    # Only allow another authorized unscoped actor in the SAME approved DingTalk group
    # to confirm/reject a DingTalk-sourced draft explicitly bound to that group
    # (Web calls with empty conversation_type/conversation_id and 1:1 DMs ALWAYS require owner).
    if (
        row.source_channel != "dingtalk"
        or getattr(principal, "scope", None) is not None
        or conversation_type != "2"
        or not conversation_id
    ):
        authorize_owner(row, principal)
        return
    if row.action_kind in UNSCOPED_OPERATOR_OR_ADMIN_KINDS:
        if getattr(principal, "role", None) not in {"operator", "admin"}:
            raise AiError(f"仅无数据范围限制的运营人员或管理员可{action_label}", "forbidden", 403)
    else:
        if getattr(principal, "role", None) != "admin":
            raise AiError(f"仅无数据范围限制的超级管理员可{action_label}", "forbidden", 403)

    reader = config_reader or _default_dingtalk_config_reader()
    cfg = reader()
    allowed_group_ids = {g["id"] for g in (cfg.get("groups") or []) if isinstance(g, dict) and g.get("id")}
    if conversation_id not in allowed_group_ids:
        raise AiError("当前钉钉群未获批准，无法确认或取消草稿", "access_denied", 403)

    from . import models as ai_models

    sched_run = (
        ai_models.AiDingTalkScheduleRun.objects.select_related("schedule")
        .filter(schedule__target_type="group", facts_json__contains=row.id)
        .order_by("-created_at")
        .first()
    )
    if sched_run is not None:
        if sched_run.schedule.target_id != conversation_id:
            raise AiError("该确认码归属其他钉钉群定时任务，禁止跨群确认或取消", "access_denied", 403)
        return

    try:
        payload_obj = json.loads(row.payload_json or "{}")
    except ValueError:
        payload_obj = {}
    source_conv_id = (
        str(payload_obj.get("sourceConversationId") or payload_obj.get("source_conversation_id") or "").strip()
        if isinstance(payload_obj, dict)
        else ""
    )
    if source_conv_id:
        if source_conv_id != conversation_id:
            raise AiError("该确认码归属其他钉钉群，禁止跨群确认或取消", "access_denied", 403)
        return

    raise AiError("他人发起的非群定时任务草稿仅允许发起人本人确认或取消", "access_denied", 403)


def _extract_reconciliation_deliveries(
    result_payload: dict[str, Any],
    owner_email: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Save reconciliation XLSX base64 blobs as generated files for DingTalk delivery
    and strip large `contentBase64` fields before persisting `receipt_json` in PostgreSQL."""
    deliveries: list[dict[str, Any]] = []

    def _sanitize(node: Any) -> Any:
        if isinstance(node, list):
            return [_sanitize(item) for item in node]
        if not isinstance(node, dict):
            return node
        b64 = node.get("contentBase64")
        if isinstance(b64, str) and b64 and (node.get("fileName") or node.get("mimeType")):
            raw = base64.b64decode(b64)
            sha = str(node.get("sha256") or hashlib.sha256(raw).hexdigest())
            fname = str(node.get("fileName") or "核销工作簿.xlsx")
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "xlsx"
            mime = str(
                node.get("mimeType")
                or "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            stored = save_generated_file(
                {
                    "fileName": fname,
                    "format": ext,
                    "mimeType": mime,
                    "contentBase64": b64,
                    "sha256": sha,
                },
                owner_email,
            )
            deliveries.append(
                {
                    "source": "generated_file",
                    "fileId": stored["fileId"],
                    "fileName": stored["fileName"],
                    "mimeType": mime,
                    "sha256": sha,
                    "sizeBytes": stored["sizeBytes"],
                    "kind": stored["kind"],
                }
            )
            cleaned = {k: _sanitize(v) for k, v in node.items() if k != "contentBase64"}
            cleaned["generatedFileId"] = stored["fileId"]
            return cleaned
        return {
            k: (f"<omitted:{len(v)} chars>" if k == "contentBase64" and isinstance(v, str) and len(v) > 256 else _sanitize(v))
            for k, v in node.items()
        }

    sanitized = _sanitize(result_payload)
    return (sanitized if isinstance(sanitized, dict) else result_payload), deliveries


def _bridge_params(action_kind: str, payload: dict[str, Any], principal) -> dict[str, Any]:
    if action_kind != "dingtalk_drive_archive_draft":
        return payload
    try:
        meta, raw = load_generated_file(payload["generatedFileId"], principal)
        if meta["sha256"] != payload["sha256"]:
            raise AiError("文件内容已经变化，请重新生成", "integrity_error", 409)
    except AiError as err:
        err.pre_dispatch = True
        raise
    return {"fileName": payload["fileName"], "folderName": payload["folderName"],
            "contentBase64": base64.b64encode(raw).decode("ascii")}


def dispatch_action_payload(
    action_kind: str,
    payload: dict[str, Any],
    payload_digest: str,
    principal,
    *,
    draft_id: str = "",
    config_reader=None,
    pins: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Execute a validated action payload against its owning service/bridge.

    Safe to call outside a DB transaction/mutation lock (network/loopback HTTP I/O).
    Returns (receipt_dict, optional_delivery_attachment).
    """
    delivery_attachment = None
    confirmed_by = principal.email.lower()
    req_id = f"ai-act-{draft_id[:96]}" if draft_id else None
    if action_kind in DWS_KIND_TO_COMMAND:
        cmd = DWS_KIND_TO_COMMAND[action_kind]
        bridge_res = dws_bridge.execute_confirmed_write(
            cmd, _bridge_params(action_kind, payload, principal), payload_digest, principal)
        dws_bridge.check_write_answer(bridge_res)
        receipt = {
            "channel": "dws_loopback_bridge",
            "command": cmd,
            "confirmedBy": confirmed_by,
            "bridgeResult": bridge_res,
        }
    elif action_kind in DOMAIN_DISPATCH_KINDS:
        res = system_actions.dispatch_confirmed_domain_action(
            action_kind,
            payload,
            payload_digest,
            principal,
            draft_id=draft_id,
        )
        receipt = {
            "channel": "domain_writer_hmac",
            "actionKind": action_kind,
            "confirmedBy": confirmed_by,
            "result": res,
        }
    elif action_kind == "inventory_plan_action":
        res = system_actions.execute_inventory_plan_action(payload, principal, request_id=req_id, pins=pins)
        receipt = {"channel": "inventory_writer_hmac", "actionKind": action_kind, "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "workflow_operation_action":
        res = system_actions.execute_workflow_operation_action(payload, principal, request_id=req_id)
        receipt = {"channel": "workflow_writer_hmac", "actionKind": action_kind, "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "auxiliary_config_action":
        res = system_actions.execute_auxiliary_config_action(payload, principal, request_id=req_id)
        receipt = {"channel": "auxiliary_config_writer", "actionKind": action_kind, "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "dingtalk_bot_notify_draft":
        reader = config_reader or _default_dingtalk_config_reader()
        notify_res = dingtalk_transport.send_proactive_bot_message(
            reader,
            target_kind=payload["targetKind"],
            target_id=payload["targetId"],
            content=payload["content"],
        )
        receipt = {"channel": "dingtalk_enterprise_bot", "confirmedBy": confirmed_by, "botResult": notify_res}
    elif action_kind == "system_autoimport_trigger_draft":
        res = system_actions.trigger_autoimport(payload, principal)
        receipt = {"channel": "system_autoimport_requeue", "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "system_space_image_draft":
        res = system_actions.run_space_image_generation(payload, principal)
        delivery_attachment = res.pop("delivery", None)
        receipt = {"channel": "system_ai_space", "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "system_knowledge_ingest_draft":
        res = system_actions.ingest_knowledge_document(payload, principal)
        receipt = {"channel": "system_knowledge_rag", "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "system_config_update_draft":
        res = system_actions.apply_system_config_update(payload, principal)
        receipt = {"channel": "system_config_update", "confirmedBy": confirmed_by, "result": res}
    elif action_kind == "jd_promotion_adjustment_draft":
        receipt = {
            "channel": "jd_promotion_confirmed_export",
            "shop": payload.get("shop", ""),
            "adjustmentCount": len(payload.get("adjustments") or []),
            "note": "已人工确认并锁定京准通调整清单，可按回执直接操作或导出执行（系统不自动篡改京准通投放账户）。",
            "confirmedBy": confirmed_by,
        }
    else:
        receipt = {
            "channel": "business_confirmed_receipt",
            "actionKind": action_kind,
            "confirmedBy": confirmed_by,
        }
    return receipt, delivery_attachment


def confirm_and_execute(
    body: dict[str, Any],
    principal,
    *,
    config_reader=None,
    conversation_type: str = "",
    conversation_id: str = "",
    claim_check=None,
) -> dict[str, Any]:
    """``claim_check`` raises to stop the run; it is asked under the same lock that claims the draft."""
    current_principal(principal, write=True)
    fields(body, {"action", "id", "expectedDigest"}, {"action", "id", "expectedDigest"})
    row = AiConfirmedActionDraft.objects.filter(id=identifier(body["id"], "id")).first()
    if not row:
        raise AiError("确认草稿不存在", "not_found", 404)
    _authorize_draft_actor(
        row,
        principal,
        action_label="确认执行该业务动作",
        conversation_type=conversation_type,
        conversation_id=conversation_id,
        config_reader=config_reader,
    )
    if row.action_kind == BROWSER_DRAFT_KIND:
        # confirm_browser() is the only way: it stores a failure instead of
        # raising, and must not run inside a transaction.
        raise AiError("网页操作只能在网页的确认卡上确认", "access_denied", 403)
    if row.status == "executed":
        return {"item": draft_record(row), "replayed": True}
    if action_outcomes.needs_reconciliation(row):
        # Only asks what the first run did; raises while that is still not known.
        action_outcomes.reconcile(row, principal)
        return {"item": draft_record(row), "replayed": True, "reconciled": True}
    if row.status != "draft":
        if (row.status == "rejected" and row.error_message == business_actions.REPLACED_DRAFT
                and json.loads(row.payload_json or "{}").get("subAction") in replenishment_actions.ACTIONS):
            raise AiError("这张已被新的取代，请用新的确认码", "conflict", 409)
        raise AiError(f"当前状态 {row.status} 不允许再次确认执行", "conflict", 409)
    now = timezone.now()
    if row.expires_at and now > row.expires_at:
        raise AiError("该确认草稿已超过 15 分钟有效期，请重新发起后再确认", "draft_expired", 410)
    if str(body["expectedDigest"]) != row.payload_digest:
        raise AiError("草稿内容摘要不匹配，请刷新核对后再确认", "digest_mismatch", 409)

    payload = json.loads(row.payload_json or "{}")
    if digest({"actionKind": row.action_kind, "title": row.title, "payload": payload}) != row.payload_digest:
        raise AiError("草稿载荷完整性校验失败，请重新生成后再确认", "digest_mismatch", 409)

    pins: dict[str, Any] = {}
    if row.action_kind in business_actions.BUSINESS_KINDS:
        if payload.get("subAction") in replenishment_actions.ACTIONS:
            pins["confirmerUserId"] = replenishment_actions.confirmer_for(
                row, principal, conversation_type, conversation_id)
        message = ""
        if not business_actions.has_basis(payload):
            # Made before the system wrote the summaries: its wording is the model's and nothing can be compared.
            message = "这张草稿是升级前生成的，内容没有经过系统核对。本次没有执行，请重新下达指令。"
        elif changed := business_actions.changes_since_draft(row.action_kind, payload, principal, pins):
            message = f"内容刚被改过，请重新下指令。本次没有执行。\n{changed}"
        if message:
            with mutation(principal):
                AiConfirmedActionDraft.objects.filter(id=row.id, status="draft").update(
                    status="rejected", error_message=message, updated_at=now)
            raise AiError(message, "conflict", 409)

    with mutation(principal):
        if claim_check is not None:
            claim_check()
        updated = AiConfirmedActionDraft.objects.filter(
            id=row.id,
            status="draft",
        ).update(status="confirmed", confirmed_at=now, updated_at=now)
    if updated != 1:
        row.refresh_from_db()
        if row.status == "executed":
            return {"item": draft_record(row), "replayed": True}
        raise AiError("草稿正在执行或状态已变更，禁止重复确认", "conflict", 409)
    row.status = "confirmed"
    row.confirmed_at = now
    row.updated_at = now

    delivery_attachment = None
    delivery_attachments: list[dict[str, Any]] = []
    confirmed_by = principal.email.lower()
    try:
        receipt, delivery_attachment = dispatch_action_payload(
            row.action_kind,
            payload,
            row.payload_digest,
            principal,
            draft_id=row.id,
            config_reader=config_reader,
            pins=pins,
        )
        if row.action_kind in DOMAIN_DISPATCH_KINDS and isinstance(receipt.get("result"), dict):
            clean_res, delivery_attachments = _extract_reconciliation_deliveries(
                receipt["result"],
                confirmed_by,
            )
            receipt["result"] = clean_res
        done_at = timezone.now()
        row.status = "executed"
        row.receipt_json = canonical(receipt)
        row.executed_at = done_at
        row.updated_at = done_at
        with mutation():
            row.save(update_fields=["status", "receipt_json", "executed_at", "updated_at"])
    except Exception as err:
        raise action_outcomes.record_failure(row, err) from err
    out: dict[str, Any] = {"item": draft_record(row), "replayed": False}
    if delivery_attachment:
        out["delivery"] = delivery_attachment
    if delivery_attachments:
        out["deliveries"] = delivery_attachments
    return out


def is_browser_confirm(payload: dict[str, Any]) -> bool:
    return (payload.get("action") == "confirm" and isinstance(payload.get("id"), str)
        and AiConfirmedActionDraft.objects.filter(id=payload["id"], action_kind=BROWSER_DRAFT_KIND).exists())


def _claim_browser_draft(body: dict[str, Any], principal):
    """Inside mutation(). Returns (row, payload, replayed)."""
    from . import pi_retirement, pi_service
    from .pi_models import PiOperation
    fields(body, {"action", "id", "expectedDigest"}, {"action", "id", "expectedDigest"})
    row = AiConfirmedActionDraft.objects.select_for_update().filter(
        id=identifier(body["id"], "id"), action_kind=BROWSER_DRAFT_KIND).first()
    if not row:
        raise AiError("确认草稿不存在", "not_found", 404)
    _authorize_draft_actor(row, principal)
    if row.status == "executed":
        return row, {}, True
    # 503 = "it may have run"; the page reads any 4xx as "nothing was executed".
    if row.status == "confirmed":
        raise AiError("这张卡正在执行，结果还不确定，请稍后在 AI 浏览器里核对", "conflict", 503)
    if row.status == "failed" and row.error_message == BROWSER_RESULT_UNKNOWN:
        raise AiError(BROWSER_RESULT_UNKNOWN, "browser_result_unknown", 503)
    if row.status != "draft":
        raise AiError(f"当前状态 {row.status} 不允许再次确认执行", "conflict", 409)
    now = timezone.now()
    if now >= row.expires_at:
        raise AiError(f"该确认草稿已超过 {BROWSER_DRAFT_TTL_MINUTES} 分钟有效期，请让 AI 重新操作", "draft_expired", 410)
    payload = json.loads(row.payload_json)
    if (str(body["expectedDigest"]) != row.payload_digest
            or digest({"actionKind": row.action_kind, "title": row.title, "payload": payload}) != row.payload_digest):
        raise AiError("草稿内容摘要不匹配，请刷新核对后再确认", "digest_mismatch", 409)
    session = pi_service.get_session(payload["sessionId"], principal, lock=True)
    if session.status == "frozen" or pi_retirement.is_retired(session):
        raise AiError("原对话环境已隔离或退役，不能执行", "access_denied", 403)
    if not PiOperation.objects.filter(id=payload["operationId"], session=session).exists():
        raise AiError("确认草稿与原对话不一致", "access_denied", 403)
    if AiConfirmedActionDraft.objects.filter(id=row.id, status="draft").update(
            status="confirmed", confirmed_at=now, updated_at=now) != 1:
        raise AiError("草稿正在执行或状态已变更，禁止重复确认", "conflict", 409)
    row.status, row.confirmed_at, row.updated_at = "confirmed", now, now
    return row, payload, False


def confirm_browser(body: dict[str, Any], principal, request_id: str) -> tuple[dict[str, Any], int]:
    """Web confirmation of one browser card: claim it, run it outside any
    transaction, store what happened. Always returns (body, status) and never
    raises for a failed run, so the stored failure is not rolled back. A 4xx
    status promises that nothing was executed; an unknown result is 503.
    """
    from . import browser_bridge, pi_browser
    from .chat import audit
    # The Worker relays only a fixed set of statuses; 410 (expired) is not one.
    relayed = lambda error: 409 if error.status == 410 else error.status if error.status in {400, 403, 404, 409, 413, 429} else 503
    try:
        current_principal(principal, write=True, admin=True)
        dws_bridge.require_l1_admin(principal)
        if not browser_bridge.configured():
            raise AiError("AI 浏览器尚未配置", "browser_unavailable", 502)
        with mutation(principal):
            row, payload, replayed = _claim_browser_draft(body, principal)
    except AiError as error:
        return {"error": str(error), "code": error.code}, relayed(error)
    if replayed:
        return {"item": draft_record(row), "replayed": True}, 200

    code, message, reply, receipt = "", "", "", {}
    try:
        receipt = {"channel": "ai_browser", **pi_browser.perform(payload)}
    except Exception as error:
        code = getattr(error, "code", "browser_result_unknown")
        if code in _BROWSER_NOT_EXECUTED:
            reply, message = str(error), f"未执行：{error}"[:500]
        else:
            code, message, reply = "browser_result_unknown", BROWSER_RESULT_UNKNOWN, BROWSER_RESULT_UNKNOWN
    now = timezone.now()
    row.status = "failed" if code else "executed"
    row.error_message, row.receipt_json = message, canonical(receipt)
    row.executed_at, row.updated_at = None if code else now, now
    host = receipt.get("host", payload["host"])
    arguments = {"action": "perform", "host": host, "steps": [step["action"] for step in payload["steps"]],
        "count": len(payload["steps"]), "level": "confirm"}
    with mutation():
        row.save(update_fields=["status", "error_message", "receipt_json", "executed_at", "updated_at"])
    try:
        # Separate, so that nothing here can undo the stored result.
        with mutation():
            audit(principal, request_id, "browser_confirm", "failed" if code else "succeeded", arguments=arguments,
                error_code=code or None, invocation_id=payload["operationId"], surface="pi_business")
            pi_browser.card_notice(payload, row.owner_email, "browser_action_failed" if code else "browser_action_done")
    except Exception as error:
        logger.error("AI browser confirmation record failed: %s", type(error).__name__)
    if code:
        return ({"error": reply, "code": code, "item": draft_record(row)},
            503 if code == "browser_result_unknown" else 409)
    return {"item": draft_record(row), "replayed": False}, 200


def _lookup_by_confirm_code(
    principal,
    norm_code: str,
    *,
    conversation_type: str = "",
) -> AiConfirmedActionDraft | None:
    by_code = AiConfirmedActionDraft.objects.exclude(action_kind=BROWSER_DRAFT_KIND)
    own_qs = by_code.filter(
        owner_email=principal.email.lower(),
        confirm_code=norm_code,
    )
    own_active = own_qs.filter(status="draft").order_by("-created_at").first()
    if own_active is not None:
        return own_active

    can_lookup_group = (
        getattr(principal, "scope", None) is None
        and getattr(principal, "role", None) in {"operator", "admin"}
        and conversation_type == "2"
    )
    if can_lookup_group:
        group_active = (
            by_code.filter(
                source_channel="dingtalk",
                confirm_code=norm_code,
                status="draft",
            )
            .order_by("-created_at")
            .first()
        )
        if group_active is not None:
            return group_active

    own_any = own_qs.order_by("-created_at").first()
    if own_any is not None:
        return own_any

    if can_lookup_group:
        return (
            by_code.filter(
                source_channel="dingtalk",
                confirm_code=norm_code,
            )
            .order_by("-created_at")
            .first()
        )
    return None


def confirm_by_code(
    code: str,
    principal,
    *,
    config_reader=None,
    conversation_type: str = "",
    conversation_id: str = "",
    claim_check=None,
) -> dict[str, Any]:
    """Confirm and execute a pending action draft using its short 4-char confirmation code (in-DingTalk loop)."""
    current_principal(principal, write=True)
    norm_code = (code or "").strip().upper()
    if not norm_code or len(norm_code) > 12:
        raise AiError("确认码格式无效", "invalid_request", 400)
    row = _lookup_by_confirm_code(principal, norm_code, conversation_type=conversation_type)
    if not row:
        raise AiError(f"未找到确认码 {norm_code} 对应的待确认草稿", "not_found", 404)
    return confirm_and_execute(
        {"action": "confirm", "id": row.id, "expectedDigest": row.payload_digest},
        principal,
        config_reader=config_reader,
        conversation_type=conversation_type,
        conversation_id=conversation_id,
        claim_check=claim_check,
    )


def reject_draft(
    body: dict[str, Any],
    principal,
    *,
    conversation_type: str = "",
    conversation_id: str = "",
    config_reader=None,
) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(body, {"action", "id", "reason"}, {"action", "id"})
    row = AiConfirmedActionDraft.objects.filter(id=identifier(body["id"], "id")).first()
    if not row:
        raise AiError("确认草稿不存在", "not_found", 404)
    _authorize_draft_actor(
        row,
        principal,
        action_label="驳回或取消该确认草稿",
        conversation_type=conversation_type,
        conversation_id=conversation_id,
        config_reader=config_reader,
    )
    reason = text(body.get("reason", ""), "reason", 300, empty=True)
    now = timezone.now()
    updated = AiConfirmedActionDraft.objects.filter(
        id=row.id,
        status="draft",
    ).update(status="rejected", error_message=reason, updated_at=now)
    if updated != 1:
        row.refresh_from_db()
        if row.status == "executed":
            raise AiError("已执行的草稿不可拒绝", "conflict", 409)
        raise AiError(f"当前状态 {row.status} 不允许拒绝或取消草稿", "conflict", 409)
    row.status = "rejected"
    row.error_message = reason
    row.updated_at = now
    if row.action_kind == BROWSER_DRAFT_KIND:
        from . import pi_browser
        with mutation():
            pi_browser.card_notice(json.loads(row.payload_json), row.owner_email, "browser_action_rejected")
    return {"item": draft_record(row)}


def reject_by_code(
    code: str,
    principal,
    reason: str = "钉钉对话内取消",
    *,
    config_reader=None,
    conversation_type: str = "",
    conversation_id: str = "",
) -> dict[str, Any]:
    current_principal(principal, write=True)
    norm_code = (code or "").strip().upper()
    if not norm_code or len(norm_code) > 12:
        raise AiError("确认码格式无效", "invalid_request", 400)
    row = _lookup_by_confirm_code(principal, norm_code, conversation_type=conversation_type)
    if not row:
        raise AiError(f"未找到确认码 {norm_code} 对应的草稿", "not_found", 404)
    return reject_draft(
        {"action": "reject", "id": row.id, "reason": reason},
        principal,
        conversation_type=conversation_type,
        conversation_id=conversation_id,
        config_reader=config_reader,
    )


def _generated_file_dir() -> Path:
    runtime_dir = os.environ.get("TERUISI_MAC_RUNTIME")
    base = Path(runtime_dir) / "ai-generated" if runtime_dir else Path(tempfile.gettempdir()) / "teruisi-ai-generated"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def _prune_generated_files(directory: Path, *, max_age_seconds: int = 7200) -> None:
    cutoff = time.time() - max_age_seconds
    try:
        for entry in directory.iterdir():
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def save_generated_file(generated: dict[str, Any], owner_email: str) -> dict[str, Any]:
    """Persist generated file bytes safely outside PostgreSQL/LLM context and return lightweight metadata."""
    directory = _generated_file_dir()
    _prune_generated_files(directory)
    file_id = uid("ai-file")
    raw = base64.b64decode(generated["contentBase64"])
    meta = {
        "fileId": file_id,
        "ownerEmail": owner_email.lower(),
        "fileName": generated["fileName"],
        "format": generated["format"],
        "mimeType": generated["mimeType"],
        "sizeBytes": len(raw),
        "sha256": generated["sha256"],
        "kind": "image" if generated["format"] == "png" else "file",
        "createdAt": timezone.now().isoformat(),
    }
    (directory / f"{file_id}.bin").write_bytes(raw)
    (directory / f"{file_id}.json").write_text(canonical(meta), encoding="utf-8")
    return meta


def load_generated_file(file_id: str, principal) -> tuple[dict[str, Any], bytes]:
    fid = identifier(file_id, "fileId")
    directory = _generated_file_dir()
    meta_path = directory / f"{fid}.json"
    bin_path = directory / f"{fid}.bin"
    if not meta_path.is_file() or not bin_path.is_file():
        raise AiError("生成的文件不存在或已过期，请重新生成", "not_found", 404)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("ownerEmail", "").lower() != principal.email.lower():
        raise AiError("无权读取他人生成的文件", "forbidden", 403)
    raw = bin_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
        raise AiError("文件完整性校验失败", "integrity_error", 500)
    return meta, raw


def generate_file_action(payload: dict[str, Any], principal) -> dict[str, Any]:
    """Stage C: L1-admin business file generation (.xlsx/.docx/.pdf/.html/.csv/.md) + optional Drive archive."""
    current_principal(principal, write=True)
    dws_bridge.require_l1_admin(principal)
    fields(
        payload,
        {"action", "format", "title", "fileName", "sheets", "sections", "markdown", "html", "autoArchive", "folderName",
         "sourceChannel"},
        {"format", "title"},
    )
    generated = file_generator.generate_business_file(
        fmt=str(payload["format"]),
        title=text(str(payload["title"]), "title", 180),
        file_name=str(payload.get("fileName") or ""),
        sheets=payload.get("sheets"),
        sections=payload.get("sections"),
        markdown=str(payload.get("markdown") or ""),
        html_content=str(payload.get("html") or ""),
    )
    stored_meta = save_generated_file(generated, principal.email)
    result: dict[str, Any] = {"ok": True, "file": stored_meta, "archive": None}
    if payload.get("autoArchive") is True:
        # Writing to the drive takes the person's confirmation; the file itself is returned either way.
        try:
            draft = create_draft({
                "actionKind": "dingtalk_drive_archive_draft", "title": "归档到钉盘",
                "payload": {"generatedFileId": stored_meta["fileId"], "fileName": stored_meta["fileName"],
                            "sha256": stored_meta["sha256"], "folderName": str(payload.get("folderName") or "")},
                "sourceChannel": payload.get("sourceChannel") or "web",
            }, principal)["item"]
            result["draftId"] = draft["id"]
            result["archive"] = {"pending": True, "message": "归档草稿已生成，还没有写入钉盘；本人确认后才写。"}
        except AiError as err:
            result["archive"] = {"ok": False, "error": str(err)}
    return result


def handle_get(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False)
    if params.get("action") == "dws_readonly":
        fields(params, {"action", "command", "params"}, {"action", "command"})
        cmd = str(params["command"])
        if cmd in ("trace.dingtalk_daily", "trace.dingtalk_mentions"):
            raise AiError("请使用专用工作痕迹接口读取个人工作痕迹", "access_denied", 403)
        raw_params = params.get("params") or "{}"
        try:
            parsed_params = json.loads(raw_params) if isinstance(raw_params, str) else raw_params
        except ValueError as err:
            raise AiError("DWS 查询参数必须为有效 JSON 对象", "invalid_request", 400) from err
        if not isinstance(parsed_params, dict):
            raise AiError("DWS 查询参数必须为 JSON 对象", "invalid_request", 400)
        return dws_bridge.call_readonly(cmd, parsed_params, principal)
    if params.get("action") == "work_traces":
        work_trace_bridge.require_human_l1_admin(principal)
        fields(params, {"action", "startDate", "endDate", "includeDocSnippets"}, {"action"})
        raw_inc = params.get("includeDocSnippets")
        if raw_inc in (None, ""):
            include_doc_snippets = True
        elif isinstance(raw_inc, bool):
            include_doc_snippets = raw_inc
        elif str(raw_inc).strip().lower() in ("true", "1", "yes"):
            include_doc_snippets = True
        elif str(raw_inc).strip().lower() in ("false", "0", "no"):
            include_doc_snippets = False
        else:
            raise AiError("includeDocSnippets 参数无效", "invalid_request", 400)
        start_d = str(params["startDate"]).strip() if params.get("startDate") else None
        end_d = str(params["endDate"]).strip() if params.get("endDate") else None
        return daily_work_trace.collect_work_traces(
            principal,
            start_date=start_d or None,
            end_date=end_d or None,
            include_doc_snippets=include_doc_snippets,
            budget_seconds=20,
            mode="interactive",
        )
    if params.get("action") == "work_trace_health":
        work_trace_bridge.require_human_l1_admin(principal)
        fields(params, {"action"}, {"action"})
        return work_trace_bridge.health_probe()
    if params.get("action") == "autoimport_status":
        fields(params, {"action"}, {"action"})
        return system_actions.read_autoimport_status(principal)
    if params.get("action") == "download_file":
        fields(params, {"action", "fileId"}, {"action", "fileId"})
        meta, raw = load_generated_file(str(params["fileId"]), principal)
        return {
            "ok": True,
            "file": {**meta, "contentBase64": base64.b64encode(raw).decode("ascii")},
        }
    fields(params, {"status", "projectId"})
    qs = owned(AiConfirmedActionDraft.objects.all(), principal)
    if params.get("status"):
        qs = qs.filter(status=choice(params["status"], ["draft", "confirmed", "executed", "rejected", "failed"], "status"))
    if params.get("projectId"):
        qs = qs.filter(project_id=identifier(params["projectId"], "projectId"))
    rows = list(qs.order_by("-created_at")[:100])
    return {
        "items": [draft_record(r) for r in rows],
        "bridgeStatus": dws_bridge.bridge_status(),
    }


def handle_post(payload: dict[str, Any], principal) -> dict[str, Any]:
    action = payload.get("action") or "create"
    if action == "create":
        return create_draft(payload, principal)
    if action == "confirm":
        return confirm_and_execute(payload, principal)
    if action == "reject":
        return reject_draft(payload, principal)
    if action == "generate_file":
        return generate_file_action(payload, principal)
    if action == "dws_readonly":
        current_principal(principal, write=False)
        fields(payload, {"action", "command", "params"}, {"action", "command"})
        cmd = str(payload["command"])
        if cmd in ("trace.dingtalk_daily", "trace.dingtalk_mentions"):
            raise AiError("请使用专用工作痕迹接口读取个人工作痕迹", "access_denied", 403)
        return dws_bridge.call_readonly(cmd, payload.get("params") or {}, principal)
    raise AiError("不支持的业务草稿操作", "invalid_request", 400)
