"""Step 6-3: Stage a high-risk confirmation draft to send a purchase sheet to an approved group.

Security invariants:
- Reuses existing `dingtalk_bot_notify_draft` (0 DB migrations, no new `action_kind` constraint).
- Marks `payload.purpose = "purchase_sheet_group_notify"`, which is PERMANENTLY excluded from
  `6-4` low-risk auto-approve and `pi_full_auto` direct execution.
- Always requires a human 4-char confirmation code; never sends directly to DingTalk.
- Respects `6-2` emergency stop & daily quota when called from automated pipelines.
"""
from __future__ import annotations

from typing import Any

from . import action_drafts, execution_guardrails
from .policy import AiError, current_principal, text

PURCHASE_SHEET_PURPOSE = "purchase_sheet_group_notify"


def stage_purchase_sheet_group_draft(
    sheet: dict[str, Any],
    *,
    target_group_id: str,
    target_group_name: str = "",
    title: str = "",
    principal,
    source_channel: str = "web",
    automated: bool = False,
    request_id: str = "",
    config_reader=None,
) -> dict[str, Any]:
    current_principal(principal, write=True)
    if not isinstance(sheet, dict):
        raise AiError("采购清单数据无效", "invalid_request", 400)
    group_id = text(str(target_group_id or "").strip(), "targetGroupId", 256)
    group_label = text(str(target_group_name or "").strip(), "targetGroupName", 120, empty=True)
    content = text(str(sheet.get("text") or "").strip(), "content", 6000)

    summary_meta = sheet.get("summary") if isinstance(sheet.get("summary"), dict) else {}
    total_qty = int(summary_meta.get("totalQuantity") or 0)
    supplier_count = int(summary_meta.get("supplierCount") or 0)
    item_count = int(summary_meta.get("itemCount") or 0)
    draft_title = text(
        title or f"采购清单发群确认（{supplier_count} 家供应商 / {item_count} 个型号 / {total_qty} 件）",
        "title",
        200,
    )

    payload: dict[str, Any] = {
        "targetKind": "group",
        "targetId": group_id,
        "targetLabel": group_label,
        "content": content,
        "purpose": PURCHASE_SHEET_PURPOSE,
        "totalQuantity": total_qty,
        "supplierCount": supplier_count,
        "itemCount": item_count,
        "generatedDate": str(sheet.get("generatedDate") or ""),
        "suppressed": bool(sheet.get("suppressed")),
    }

    if automated:
        execution_guardrails.guard_automated_action(
            "dingtalk_bot_notify_draft",
            payload,
            principal=principal,
            request_id=request_id,
            source="purchase_sheet_auto_draft",
        )

    # Fail-closed: always validate target group against approved DingTalk group policy.
    reader = config_reader or action_drafts._default_dingtalk_config_reader()
    cfg = reader()
    approved = {
        str(g.get("id")): str(g.get("name") or "")
        for g in (cfg.get("groups") or [])
        if isinstance(g, dict) and g.get("id")
    }
    if group_id not in approved:
        raise AiError("目标钉钉群未在已批准群白名单内，拒绝生成采购清单发群草稿", "access_denied", 403)
    if not group_label:
        group_label = approved[group_id]
        payload["targetLabel"] = group_label

    res = action_drafts.create_draft(
        {
            "actionKind": "dingtalk_bot_notify_draft",
            "title": draft_title,
            "summary": content[:800],
            "payload": payload,
            "sourceChannel": source_channel,
        },
        principal,
    )
    item = res["item"]
    return {
        "ok": True,
        "mode": "draft_confirmation_required",
        "autoExecuted": False,
        "purpose": PURCHASE_SHEET_PURPOSE,
        "draftId": item["id"],
        "confirmCode": item.get("confirmCode") or "",
        "item": item,
        "message": (
            f"已生成采购清单发群待确认草稿（确认码 {item.get('confirmCode') or ''}，15 分钟内有效）。"
            "采购清单发群属于高风险动作，永久排除出免确认白名单，需人工确认后才会发出。"
        ),
    }
