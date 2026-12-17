"""Phase 4-B: Confirmed Business & DWS Action Draft Cards (preview -> SHA-256 digest bind -> confirm -> idempotent receipt)."""
from __future__ import annotations

import json
from typing import Any

from django.utils import timezone

from . import dws_bridge
from .policy import (
    AiError,
    authorize_owner,
    canonical,
    choice,
    current_principal,
    digest,
    fields,
    identifier,
    owned,
    text,
    uid,
)
from .project_models import ACTION_DRAFT_KINDS, AiConfirmedActionDraft

DWS_KIND_TO_COMMAND = {
    "dingtalk_calendar_draft": "calendar.create",
    "dingtalk_todo_draft": "todo.create",
    "dingtalk_doc_draft": "doc.draft",
    "dingtalk_reminder_draft": "reminder.send",
}

RISK_BY_KIND = {
    "dingtalk_calendar_draft": "medium",
    "dingtalk_todo_draft": "low",
    "dingtalk_doc_draft": "low",
    "dingtalk_reminder_draft": "medium",
    "jd_promotion_adjustment_draft": "high",
    "replenishment_draft": "high",
}


def draft_record(row: AiConfirmedActionDraft) -> dict[str, Any]:
    try:
        payload = json.loads(row.payload_json or "{}")
    except ValueError:
        payload = {}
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
        "riskLevel": row.risk_level,
        "status": row.status,
        "receipt": receipt,
        "errorMessage": row.error_message,
        "confirmedAt": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "executedAt": row.executed_at.isoformat() if row.executed_at else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _validate_kind_payload(action_kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AiError("草稿载荷必须为对象", "invalid_request", 400)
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
        title = text(str(payload.get("title") or ""), "title", 200)
        start = text(str(payload.get("start") or ""), "start", 64)
        end = text(str(payload.get("end") or ""), "end", 64)
        out: dict[str, Any] = {"title": title, "start": start, "end": end}
        if payload.get("description"):
            out["description"] = text(str(payload["description"]), "description", 2000, empty=True)
        if payload.get("location"):
            out["location"] = text(str(payload["location"]), "location", 200, empty=True)
        if payload.get("with"):
            out["with"] = text(str(payload["with"]), "with", 300, empty=True)
        return out
    if action_kind == "dingtalk_todo_draft":
        title = text(str(payload.get("title") or ""), "title", 200)
        out = {"title": title}
        if payload.get("description"):
            out["description"] = text(str(payload["description"]), "description", 1000, empty=True)
        if payload.get("dueAt"):
            out["dueAt"] = text(str(payload["dueAt"]), "dueAt", 64, empty=True)
        if payload.get("assignTo"):
            out["assignTo"] = text(str(payload["assignTo"]), "assignTo", 100, empty=True)
        return out
    if action_kind == "dingtalk_doc_draft":
        title = text(str(payload.get("title") or ""), "title", 200)
        out = {"title": title}
        if payload.get("content") is not None:
            out["content"] = text(str(payload.get("content") or ""), "content", 20000, empty=True)
        if payload.get("folder"):
            out["folder"] = text(str(payload["folder"]), "folder", 160, empty=True)
        elif payload.get("workspace"):
            out["workspace"] = text(str(payload["workspace"]), "workspace", 160, empty=True)
        return out
    if action_kind in DWS_KIND_TO_COMMAND:
        title = text(str(payload.get("title") or ""), "title", 200)
        out = dict(payload)
        out["title"] = title
        return out
    return payload


def create_draft(body: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(body, {"action", "actionKind", "title", "summary", "payload", "projectId"}, {"actionKind", "title", "payload"})
    action_kind = choice(body["actionKind"], list(ACTION_DRAFT_KINDS), "actionKind")
    title = text(body["title"], "title", 200)
    summary = text(body.get("summary", ""), "summary", 800, empty=True)
    project_id = identifier(body["projectId"], "projectId") if body.get("projectId") else None
    clean_payload = _validate_kind_payload(action_kind, body["payload"])
    payload_json = canonical(clean_payload)
    payload_digest = digest({"actionKind": action_kind, "title": title, "payload": clean_payload})
    now = timezone.now()
    row = AiConfirmedActionDraft.objects.create(
        id=uid("ai-act-draft"),
        owner_email=principal.email.lower(),
        project_id=project_id,
        action_kind=action_kind,
        title=title,
        summary=summary,
        payload_json=payload_json,
        payload_digest=payload_digest,
        risk_level=RISK_BY_KIND[action_kind],
        status="draft",
        created_at=now,
        updated_at=now,
    )
    return {"item": draft_record(row)}


def confirm_and_execute(body: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(body, {"action", "id", "expectedDigest"}, {"action", "id", "expectedDigest"})
    row = AiConfirmedActionDraft.objects.filter(id=identifier(body["id"], "id")).first()
    if not row:
        raise AiError("确认草稿不存在", "not_found", 404)
    authorize_owner(row, principal)
    if row.status == "executed":
        return {"item": draft_record(row), "replayed": True}
    if row.status != "draft":
        raise AiError(f"当前状态 {row.status} 不允许再次确认执行", "conflict", 409)
    if str(body["expectedDigest"]) != row.payload_digest:
        raise AiError("草稿内容摘要不匹配，请刷新核对后再确认", "digest_mismatch", 409)

    now = timezone.now()
    row.status = "confirmed"
    row.confirmed_at = now
    row.updated_at = now
    row.save(update_fields=["status", "confirmed_at", "updated_at"])

    payload = json.loads(row.payload_json or "{}")
    try:
        if row.action_kind in DWS_KIND_TO_COMMAND:
            cmd = DWS_KIND_TO_COMMAND[row.action_kind]
            bridge_res = dws_bridge.execute_confirmed_write(cmd, payload, row.payload_digest, principal)
            receipt = {"channel": "dws_loopback_bridge", "command": cmd, "bridgeResult": bridge_res}
        elif row.action_kind == "jd_promotion_adjustment_draft":
            receipt = {
                "channel": "jd_promotion_confirmed_export",
                "shop": payload.get("shop", ""),
                "adjustmentCount": len(payload.get("adjustments") or []),
                "note": "已人工确认并锁定京准通调整清单，可按回执直接操作或导出执行（系统不自动篡改京准通投放账户）。",
                "confirmedBy": principal.email.lower(),
            }
        else:
            receipt = {
                "channel": "business_confirmed_receipt",
                "actionKind": row.action_kind,
                "confirmedBy": principal.email.lower(),
            }
        done_at = timezone.now()
        row.status = "executed"
        row.receipt_json = canonical(receipt)
        row.executed_at = done_at
        row.updated_at = done_at
        row.save(update_fields=["status", "receipt_json", "executed_at", "updated_at"])
    except AiError as err:
        row.status = "failed"
        row.error_message = str(err)[:500]
        row.updated_at = timezone.now()
        row.save(update_fields=["status", "error_message", "updated_at"])
        raise
    return {"item": draft_record(row), "replayed": False}


def reject_draft(body: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(body, {"action", "id", "reason"}, {"action", "id"})
    row = AiConfirmedActionDraft.objects.filter(id=identifier(body["id"], "id")).first()
    if not row:
        raise AiError("确认草稿不存在", "not_found", 404)
    authorize_owner(row, principal)
    if row.status == "executed":
        raise AiError("已执行的草稿不可拒绝", "conflict", 409)
    row.status = "rejected"
    row.error_message = text(body.get("reason", ""), "reason", 300, empty=True)
    row.updated_at = timezone.now()
    row.save(update_fields=["status", "error_message", "updated_at"])
    return {"item": draft_record(row)}


def handle_get(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False)
    if params.get("action") == "dws_readonly":
        fields(params, {"action", "command", "params"}, {"action", "command"})
        raw_params = params.get("params") or "{}"
        try:
            parsed_params = json.loads(raw_params) if isinstance(raw_params, str) else raw_params
        except ValueError as err:
            raise AiError("DWS 查询参数必须为有效 JSON 对象", "invalid_request", 400) from err
        if not isinstance(parsed_params, dict):
            raise AiError("DWS 查询参数必须为 JSON 对象", "invalid_request", 400)
        return dws_bridge.call_readonly(str(params["command"]), parsed_params, principal)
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
    if action == "dws_readonly":
        current_principal(principal, write=False)
        fields(payload, {"action", "command", "params"}, {"action", "command"})
        return dws_bridge.call_readonly(str(payload["command"]), payload.get("params") or {}, principal)
    raise AiError("不支持的业务草稿操作", "invalid_request", 400)
