"""Confirmation drafts for the 26 business sub-actions the web agent can run.

The person confirms from the summary alone (in chat or on the web card), so this module writes it from
the payload that will run (never from model text): unlisted fields are refused,
targets are looked up by id, and anything too long is refused instead of cut.
A draft is bound to the DingTalk conversation that asked for it.
Confirming reads everything again first: if it no longer gives the same summary
and payload, nothing runs.
"""
from __future__ import annotations

import copy
from contextvars import ContextVar
import json
import re
from typing import Any
import unicodedata
from urllib.parse import quote, urlencode
import uuid

from . import action_outcomes, replenishment_actions
from .policy import AiError, canonical, digest, mutation
from .project_models import AiConfirmedActionDraft

BUSINESS_KINDS = frozenset({"inventory_plan_action", "workflow_operation_action", "auxiliary_config_action"})
DRAFT_TOOL_NAMES = frozenset({
    "prepare_inventory_plan_action_draft",
    "prepare_workflow_operation_action_draft",
    "prepare_auxiliary_config_action_draft",
})
MAX_PLANS = 20
MAX_ROWS = 30
MAX_SUMMARY = 1800
# A chat message holds less than a page card, which takes what the writers accept.
_CHAT_LIMITS = {"plans": MAX_PLANS, "sync": MAX_PLANS, "items": MAX_PLANS, "rows": MAX_ROWS, "summary": MAX_SUMMARY}
_CARD_LIMITS = {"plans": 50, "sync": 20, "items": 200, "rows": 500, "summary": 40_000}
_limits: ContextVar[dict[str, int]] = ContextVar("business_draft_limits", default=_CHAT_LIMITS)
APPROVED_GROUP_NAME = "志高/特睿思备货计划群"
APPROVED_ROBOT_NAME = "志高助手"

_PLAN_COMMON = ("buyer", "operatorName", "department", "planType", "orderDate", "expectedArrivalDate",
                "expectedConsumptionDays", "status", "requiresInspection", "notes", "warehouse")
_ITEM_KEYS = {"productCode", "plannedQuantity", *_PLAN_COMMON}
_ALLOWED = {
    "batch_create_plans": {"items", "acknowledgeStale", *_PLAN_COMMON},
    "create_single_plan": {"productCode", "plannedQuantity", "acknowledgeStale", *_PLAN_COMMON},
    "update_plan_status": {"planId", "planIds", "status", "plannedQuantity"},
    "sync_plan_to_dingtalk": {"planId", "planIds"},
    "notify_replenishment_group": {"planIds", "targetGroupName", "robotName"},
    "submit_replenishment": {"items", "acknowledgeStale", "allowRepeat", *_PLAN_COMMON},
    "replenishment_followup": {"step", "approvalId"},
    "update_guangdong_item": {"productCode", "leadDays", "bufferDays", "operatorName", "buyer", "risk", "riskReason"},
    "update_guangdong_supplier": {"supplier", "leadDays", "bufferDays"},
    "update_guangdong_category_rules": {"supplementCategories"},
    "update_guangdong_watchlist": {"rows"},
    "update_inventory_settings": {"settings"},
    "create_work_plan": {"data"},
    "update_work_plan": {"taskId", "data"},
    "add_task_comment": {"taskId", "data"},
    "add_task_reminder": {"taskId", "data"},
    "create_inventory_work_item": {"data"},
    "create_operation_record": {"data"},
    "update_operation_record": {"recordId", "data"},
    "create_launch_project": {"data"},
    "update_launch_project": {"projectId", "data"},
    "update_launch_stage": {"projectId", "stageKey", "data"},
    "update_cs_auto_analysis_settings": {"data"},
    "update_new_product_weekly_report_config": {"data"},
    "create_product_line": {"data"},
    "update_product_line": {"lineId", "data"},
    "create_work_template": {"data"},
    "update_work_template": {"templateId", "data"},
}
_KIND_ACTIONS = {
    "inventory_plan_action": (
        "batch_create_plans", "create_single_plan", "update_plan_status", "sync_plan_to_dingtalk",
        "notify_replenishment_group", "update_guangdong_item", "update_guangdong_supplier",
        "update_guangdong_category_rules", "update_guangdong_watchlist", "update_inventory_settings",
        "submit_replenishment", "replenishment_followup",
    ),
    "workflow_operation_action": (
        "create_work_plan", "update_work_plan", "add_task_comment", "add_task_reminder",
        "create_inventory_work_item", "create_operation_record", "update_operation_record",
        "create_launch_project", "update_launch_project", "update_launch_stage",
    ),
    "auxiliary_config_action": (
        "update_cs_auto_analysis_settings", "update_new_product_weekly_report_config",
        "create_product_line", "update_product_line", "create_work_template", "update_work_template",
    ),
}
_TITLES = {
    "batch_create_plans": "批量新建备货计划",
    "create_single_plan": "新建备货计划",
    "update_plan_status": "修改备货计划状态",
    "sync_plan_to_dingtalk": "备货计划同步到钉钉表",
    "notify_replenishment_group": "发备货群通知",
    "submit_replenishment": "新建备货计划并提交审批",
    "replenishment_followup": "备货审批后续处理",
    "update_guangdong_item": "修改广东仓监控型号设置",
    "update_guangdong_supplier": "修改广东仓监控供应商周期",
    "update_guangdong_category_rules": "修改广东仓监控补充品类",
    "update_guangdong_watchlist": "更新广东仓监控清单",
    "update_inventory_settings": "修改库存补货运营设置",
    "create_work_plan": "新建工作计划",
    "update_work_plan": "修改工作计划",
    "add_task_comment": "给工作计划添加评论",
    "add_task_reminder": "给工作计划添加提醒",
    "create_inventory_work_item": "备货计划转采购执行事项",
    "create_operation_record": "新建运营记录",
    "update_operation_record": "修改运营记录",
    "create_launch_project": "新建上新项目",
    "update_launch_project": "修改上新项目",
    "update_launch_stage": "修改上新阶段进度",
    "update_cs_auto_analysis_settings": "修改客服自动分析开关",
    "update_new_product_weekly_report_config": "修改新品周报配置",
    "create_product_line": "新建产品线",
    "update_product_line": "修改产品线",
    "create_work_template": "新建工作模板",
    "update_work_template": "修改工作模板",
}
_LABELS = {
    "title": "标题", "name": "名称", "workContent": "工作内容", "content": "内容", "category": "类别",
    "owner": "负责人", "shopName": "店铺", "startDate": "开始日期", "due": "截止日期", "dueAt": "截止时间",
    "status": "状态", "priority": "优先级", "notes": "备注", "note": "备注", "platform": "平台",
    "channel": "渠道", "occurredAt": "发生时间", "buyer": "采购", "operatorName": "运营",
    "department": "部门", "planType": "备货类型", "orderDate": "下单日期", "warehouse": "仓库",
    "expectedArrivalDate": "预计到货日", "expectedConsumptionDays": "预计消耗天数",
    "requiresInspection": "需验货", "expectedVersion": "当前版本号", "description": "说明",
    "remindAt": "提醒时间", "autoAnalysisEnabled": "自动分析", "backlogEnabled": "积压补跑",
    "lifecycleStatus": "项目状态", "source": "来源", "active": "启用",
    "startOffsetDays": "开始偏移天数", "dueOffsetDays": "截止偏移天数",
    "entityId": "业务标识", "entityType": "对象类型", "label": "对象名称",
    "codes": "产品代码", "matchTerms": "匹配词", "targets": "目标店铺",
}
_STAGES = {"modeling": "建模", "pricing": "定价", "image": "图片", "video": "视频", "listing": "上架",
           "stocking": "备货", "review": "复盘"}


def _bad(message: str) -> AiError:
    return AiError(message, "invalid_request", 400)


# Characters that DingTalk would render instead of showing: tags, links, images, emphasis.
_MARKUP = str.maketrans("<>[]*#`~@", "＜＞［］＊＃｀～＠")


# Default-ignorable characters and blank fillers: they are in the text but draw nothing.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u2800"
    "\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d159\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff]"
)
# Combining marks that belong to no script: besides ordinary accents they strike through, underline or enclose.
_OVERLAY_BLOCKS = ((0x0300, 0x036F), (0x0483, 0x0489), (0x1AB0, 0x1AFF), (0x1DC0, 0x1DFF), (0x20D0, 0x20FF),
                   (0xFE20, 0xFE2F))
_ACCENTS = frozenset(range(0x0300, 0x030D)) | {0x030F, 0x0311, 0x031B, 0x0323, 0x0327, 0x0328}


def _visible(value: str) -> str:
    """Keep what a reader sees: letters with their normal marks, punctuation and whole emoji."""
    kept: list[str] = []
    base, marks = "", 0
    for index, char in enumerate(value):
        category, code = unicodedata.category(char), ord(char)
        previous = kept[-1] if kept else ""
        if char == "\ufe0f":  # asks for the emoji form of the character before it
            if previous and (unicodedata.category(previous) == "So" or previous.isdigit()):
                kept.append(char)
        elif char == "\u200d":  # joins emoji into one
            if (previous and (previous == "\ufe0f" or unicodedata.category(previous) in {"So", "Sk"})
                    and unicodedata.category(value[index + 1:index + 2] or " ") == "So"):
                kept.append(char)
        elif char != "\n" and (category in {"Cc", "Cf", "Cs"} or _INVISIBLE.match(char)):
            continue
        elif category.startswith("M"):
            accented = code in _ACCENTS and base.isalpha() and (ord(base) < 0x0530 or 0x1E00 <= ord(base) < 0x2000)
            keycap = code == 0x20E3 and base.isdigit()
            if (accented or keycap or not any(low <= code <= high for low, high in _OVERLAY_BLOCKS)) and marks < 3:
                kept.append(char)
                marks += 1
        else:
            kept.append(char)
            base, marks = char, 0
    return "".join(kept)


def _clean(value: str) -> str:
    """Make outside text harmless in the summary while keeping all of it visible.

    It cannot add a line, hide characters, style itself or become a link.
    """
    lines = _visible("".join(
        "\n" if char in "\r\n\u0085\u2028\u2029" else " " if char == "\t" else char
        for char in value.replace("\r\n", "\n")
    ))
    # A run of blanks (full-width and no-break ones too) could wrap the text onto a line of its own.
    shown = re.sub(r"\s{2,}", " ", lines.replace("\n", " ⏎ ")).translate(_MARKUP).replace("://", "：//")
    return re.sub(r"(?i)\bwww\.", "www．", shown)


def _show(value: object) -> str:
    if value is True:
        return "是"
    if value is False:
        return "否"
    if value is None or value == "":
        return "（空）"
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, (int, float)):
        return str(value)
    return _clean(canonical(value))


def _fields(values: dict[str, Any]) -> str:
    return "\n".join(f"  {_LABELS.get(key) or _clean(str(key))}：{_show(value)}" for key, value in values.items())


def _text(payload: dict[str, Any], key: str, maximum: int = 200) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise _bad(f"请提供 {key}（不超过 {maximum} 字）")
    return value.strip()


def _quantity(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10_000_000:
        raise _bad(f"{label}计划数量必须是 1–10,000,000 的整数")
    return value


def _plan_ids(payload: dict[str, Any], *, single: bool = True, limit: str = "plans") -> list[str]:
    values = [payload["planId"]] if single and payload.get("planId") else payload.get("planIds")
    if single and payload.get("planId") and payload.get("planIds"):
        raise _bad("planId 和 planIds 只能提供一个")
    if not isinstance(values, list) or not values:
        raise _bad("请提供备货计划 ID")
    if len(values) > _limits.get()[limit]:
        raise _bad(f"一张草稿最多 {_limits.get()[limit]} 条备货计划，请分批下达")
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v) for v in values):
        raise _bad("备货计划 ID 无效")
    if len(set(values)) != len(values):
        raise _bad("备货计划 ID 重复")
    return values


def _read(principal, base: str, path: str, query: str = "", *, timeout: int = 8) -> dict[str, Any]:
    from . import system_actions

    try:
        return system_actions._signed_get_json(
            base, path, query, principal, timeout=timeout,
            error_code="business_target_read_failed", service_label="业务读取服务",
        )
    except AiError as error:
        if error.status == 404:
            raise _bad("找不到要操作的对象，请核对 ID 后重新下达") from error
        raise AiError(f"暂时读不到要操作的对象，没有生成草稿：{error}", error.code, error.status) from error


def _item(result: dict[str, Any]) -> dict[str, Any]:
    item = result.get("item")
    if not isinstance(item, dict):
        raise _bad("找不到要操作的对象，请核对 ID 后重新下达")
    return item


def _listed(result: dict[str, Any], identifier: str) -> dict[str, Any]:
    for item in result.get("items") or []:
        if isinstance(item, dict) and str(item.get("id")) == identifier:
            return item
    raise _bad("找不到要操作的对象，请核对 ID 后重新下达")


def _name(item: dict[str, Any]) -> str:
    return str(item.get("name") or item.get("title") or item.get("productName") or item.get("id") or "")


def _plan_lines(
    plan_ids: list[str], principal, pins: dict[str, Any] | None, *, submitted: list[str] | None = None,
) -> tuple[list[str], int]:
    from . import system_actions

    lines, total = [], 0
    for plan_id in plan_ids:
        plan = _item(_read(principal, system_actions._inventory_reader_base(),
                           "/api/inventory/replenishment", urlencode({"id": plan_id})))
        total += int(plan.get("plannedQuantity") or 0)
        if submitted is not None and plan.get("submittedApproval"):
            submitted.append(
                f"注意：{_show(plan.get('productCode'))} {_show(str(plan.get('productName') or '')[:24])} "
                f"已随 {_show(plan['submittedApproval'])} 提交审批，改了这里，审批单不会变")
        if pins is not None:
            pins.setdefault("plans", {})[plan_id] = {
                "status": plan.get("status"), "plannedQuantity": plan.get("plannedQuantity")}
            pins.setdefault("names", {})[plan_id] = (
                f"{plan.get('productCode') or plan_id} {str(plan.get('productName') or '')[:24]}".strip())
        lines.append(
            f"  {_show(plan.get('productCode'))} {_show(str(plan.get('productName') or '')[:24])}"
            f"｜{_show(plan.get('warehouse'))}｜{_show(plan.get('plannedQuantity'))} 件｜现状态 {_show(plan.get('status'))}"
        )
    return lines, total


_ROW_FIELDS = ("buyer", "operatorName", "department", "planType", "orderDate", "expectedArrivalDate",
               "expectedConsumptionDays", "requiresInspection", "notes")


def _creation_rows(action: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows exactly as they will be written, defaults and overrides resolved."""
    from . import system_actions

    if action == replenishment_actions.SUBMIT:
        rows, _, _ = replenishment_actions.prepare_submit_rows(payload)
        return rows
    if action == "create_single_plan":
        _text(payload, "warehouse", 100)
        _text(payload, "productCode", 100)
        _quantity(payload.get("plannedQuantity"), "")
        body = system_actions.single_plan_body(payload)
        warehouse, code = body["key"].split("\x1f")
        return [{**{key: body.get(key) for key in _ROW_FIELDS}, "productCode": code, "warehouse": warehouse,
                 "plannedQuantity": body["plannedQuantity"], "status": body["status"]}]
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise _bad("请提供备货明细 items")
    if len(items) > _limits.get()["items"]:
        raise _bad(f"一张草稿最多 {_limits.get()['items']} 个品项，请分批下达或到页面操作")
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or set(item) - _ITEM_KEYS:
            raise _bad(f"第 {index} 条备货明细含有无法识别的字段")
        code = _text(item, "productCode", 100)
        _quantity(item.get("plannedQuantity"), f"{code} ")
        if not (item.get("warehouse") or payload.get("warehouse")):
            raise _bad(f"{code} 缺少入库仓库")
    return system_actions.batch_plan_rows(payload)


def _creation_lines(action: str, payload: dict[str, Any]) -> list[str]:
    rows = _creation_rows(action, payload)
    supplied = {key for source in [payload, *(payload.get("items") or [])]
                for key, value in source.items() if value not in (None, "")}
    shown = [key for key in _ROW_FIELDS
             if key in supplied or any(row.get(key) not in (None, "") for row in rows)]
    common = [key for key in shown if len({canonical(row.get(key)) for row in rows}) == 1]
    drafts = sum(1 for row in rows if row["status"] == "draft")
    mixed = 0 < drafts < len(rows)
    lines = [f"数量：{len(rows)} 个品项，共 {sum(row['plannedQuantity'] for row in rows)} 件"]
    for row in rows:
        detail = "".join(f"｜{_LABELS.get(key, key)} {_show(row.get(key))}" for key in shown if key not in common)
        if mixed:
            detail += "｜草稿" if row["status"] == "draft" else "｜已确认"
        lines.append(f"  {_show(row['productCode'])}｜{_show(row['warehouse'])}｜{row['plannedQuantity']} 件{detail}")
    if common:
        lines.append("每条相同：" + "；".join(f"{_LABELS.get(key, key)} {_show(rows[0].get(key))}" for key in common))
    if mixed:
        state = f"已确认 {len(rows) - drafts} 条，会占用在途数量；草稿 {drafts} 条"
    else:
        state = "草稿" if drafts else "已确认，会占用在途数量"
    lines.append(f"影响：在系统里新建备货计划（{state}）")
    if drafts:
        lines.append("注意：同一库存批次里同仓同货号已有草稿时，会改那条草稿，不另建")
    return lines


# The writers below replace a whole record or list. What the user did not mention is read
# first and sent back unchanged, so a short request cannot wipe or remove anything.

_MONITOR_FIELDS = (
    ("leadDays", "leadDaysOverride", "生产周期天数"), ("bufferDays", "bufferDaysOverride", "安全缓冲天数"),
    ("operatorName", "operatorNameOverride", "运营"), ("buyer", "buyerOverride", "采购"),
    ("risk", "riskOverride", "风险标记"), ("riskReason", "riskReasonOverride", "风险原因"),
)


def _inventory_read(principal, path: str, query: str = "", *, timeout: int = 8) -> dict[str, Any]:
    from . import system_actions

    return _read(principal, system_actions._inventory_reader_base(), path, query, timeout=timeout)


def _change(label: str, old: object, new: object) -> str:
    return f"  {label}：{_show(new)}" + ("（不变）" if old == new else f"（原：{_show(old)}）")


def _merge_monitor_item(payload: dict[str, Any], principal) -> list[str]:
    code = _text(payload, "productCode")
    result = _inventory_read(principal, "/api/inventory/guangdong-monitor",
                             urlencode({"q": code[:100], "pageSize": 100}), timeout=20)
    current = next((row for row in result.get("items") or []
                    if isinstance(row, dict) and row.get("productCode") == code), None)
    if current is None:
        raise _bad("型号不在启用中的广东仓监控清单里；停用的型号请到页面修改")
    lines, changed = [f"对象：广东仓监控型号 {_show(code)}"], False
    for key, stored, label in _MONITOR_FIELDS:
        old = current.get(stored)
        if key not in ("leadDays", "bufferDays"):
            old = old or ""
        payload.setdefault(key, old)
        changed = changed or payload[key] != old
        lines.append(_change(label, old, payload[key]))
    if not changed:
        raise _bad("没有要改的内容")
    if (payload["leadDays"] is None) != (payload["bufferDays"] is None):
        raise _bad("生产周期和安全缓冲天数要一起给")
    if bool(payload["risk"]) != bool(payload["riskReason"]):
        raise _bad("风险标记和风险原因要一起填写或一起清空")
    return [*lines, "影响：只改上面与原值不同的项"]


def _merge_supplier(payload: dict[str, Any], principal) -> list[str]:
    supplier = _text(payload, "supplier", 512)
    result = _inventory_read(principal, "/api/inventory/guangdong-monitor/suppliers")
    current = next((row for row in result.get("items") or []
                    if isinstance(row, dict) and row.get("supplier") == supplier), None)
    if current is None:
        raise _bad("供应商不在当前广东仓监控清单里")
    lines = [f"对象：广东仓监控供应商 {_show(supplier)}"]
    for key, label in (("leadDays", "生产周期天数"), ("bufferDays", "安全缓冲天数")):
        payload.setdefault(key, current.get(key))
        lines.append(_change(label, current.get(key), payload[key]))
    if payload["leadDays"] is None:
        raise _bad("这个供应商还没有生产周期，请给出生产周期天数")
    return [*lines, "影响：该供应商下型号的补货周期按此计算"]


def _added_terms(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _bad(f"{label} 必须是非空文字列表")
    return list(dict.fromkeys(item.strip() for item in value))


def _merge_categories(payload: dict[str, Any], principal) -> list[str]:
    given = _added_terms(payload.get("supplementCategories"), "supplementCategories")
    result = _inventory_read(principal, "/api/inventory/guangdong-monitor/category-rules")
    current = [item for item in result.get("supplementCategories") or [] if isinstance(item, str)]
    added = [item for item in given if item not in current]
    if not added:
        raise _bad("没有可新增的补充品类；要移除品类请到页面操作")
    payload["supplementCategories"] = sorted({*current, *added})
    return [f"新增补充品类：{_show('、'.join(added))}",
            f"保留原有（{len(current)} 个）：{_show('、'.join(current)) if current else '无'}",
            "影响：只新增，不移除原有品类；要移除请到页面操作"]


def _merge_watchlist(payload: dict[str, Any], principal) -> list[str]:
    from . import system_actions

    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise _bad("请提供监控清单 rows")
    if len(rows) > _limits.get()["rows"]:
        raise _bad(f"一张草稿最多 {_limits.get()['rows']} 行监控清单，请分批下达或到页面导入")
    try:
        # The writer's own preview resolves names to codes and returns the current values.
        preview = system_actions._signed_request_json(
            "POST", system_actions._inventory_reader_base(), "/api/inventory/guangdong-monitor/preview",
            principal, payload={"rows": rows}, timeout=20,
            error_code="business_target_read_failed", service_label="库存读取服务",
        )
    except AiError as error:
        raise AiError(f"暂时读不到现有清单，没有生成草稿：{error}", error.code, error.status) from error
    if not preview.get("valid"):
        errors = [str(item.get("error") or "") for item in preview.get("errors") or [] if isinstance(item, dict)]
        raise _bad("监控清单校验未通过：" + "；".join(errors[:3]))
    final, lines, changed = [], [], False
    for item in preview.get("items") or []:
        given: dict[str, Any] = {}
        for row in rows:
            token = next((str(row[key]).strip() for key in ("productInput", "productCode", "productName")
                          if isinstance(row.get(key), str) and row[key].strip()), "")
            if token == item.get("inputText"):
                given.update({key: row[key] for key in ("active", "notes") if key in row})
        before = item.get("before") or None
        active = given["active"] if "active" in given else (before["active"] if before else True)
        notes = given["notes"].strip() if "notes" in given else (before["notes"] if before else "")
        final.append({"productCode": item["productCode"], "active": active, "notes": notes})
        same = bool(before) and (before["active"], before["notes"]) == (active, notes)
        changed = changed or not same
        state = "启用" if active else "停用"
        if before and before["active"] != active:
            state += f"（原：{'启用' if before['active'] else '停用'}）"
        remark = f"备注：{_show(notes)}"
        if before and before["notes"] != notes:
            remark += f"（原：{_show(before['notes'])}）"
        kind = "不变" if same else ("修改" if before else "新增")
        lines.append(f"  {_show(item['productCode'])} {_show(str(item.get('productName') or '')[:20])}"
                     f"｜{kind}｜{state}｜{remark}")
    if not changed:
        raise _bad("清单没有任何变化")
    payload["rows"] = final
    return [f"数量：{len(final)} 个型号", *lines,
            "影响：按这些行新增或更新监控清单；没提到的启用状态和备注保持原样"]


def _inventory(action: str, payload: dict[str, Any], principal, pins: dict[str, Any] | None) -> list[str]:
    if pins is not None and action.startswith("update_guangdong"):
        # Read before the values below, so any later change makes the writer refuse.
        pins["version"] = _inventory_read(
            principal, "/api/inventory/guangdong-monitor/watchlist", timeout=20).get("version")
    if action in {"batch_create_plans", "create_single_plan"}:
        return _creation_lines(action, payload)
    if action == replenishment_actions.SUBMIT:
        return replenishment_actions.submit_lines(payload, principal, pins)
    if action == replenishment_actions.FOLLOWUP:
        return replenishment_actions.followup_lines(payload, principal)
    if action == "update_plan_status":
        status = str(payload.get("status") or "")
        if status not in {"draft", "confirmed", "completed", "cancelled"}:
            raise _bad("status 必须是 draft/confirmed/completed/cancelled")
        ids = _plan_ids(payload)
        submitted: list[str] = []
        rows, total = _plan_lines(ids, principal, pins, submitted=submitted)
        lines = [f"对象：{len(ids)} 条备货计划，共 {total} 件", *rows, *submitted]
        label = {"draft": "草稿", "confirmed": "已确认", "completed": "已完成", "cancelled": "已取消"}[status]
        lines.append(f"影响：状态改为「{label}」")
        if payload.get("plannedQuantity") is not None:
            if len(ids) != 1:
                raise _bad("改数量一次只能改一条备货计划")
            lines.append(f"影响：计划数量改为 {_quantity(payload['plannedQuantity'], '')} 件")
        return lines
    if action in {"sync_plan_to_dingtalk", "notify_replenishment_group"}:
        sync = action == "sync_plan_to_dingtalk"
        ids = _plan_ids(payload, single=sync, limit="sync" if sync else "plans")
        rows, total = _plan_lines(ids, principal, pins)
        lines = [f"对象：{len(ids)} 条备货计划，共 {total} 件", *rows]
        if action == "sync_plan_to_dingtalk":
            lines.append("影响：逐条写入或更新钉钉备货计划表")
            return lines
        group = str(payload.get("targetGroupName") or APPROVED_GROUP_NAME).strip()
        robot = str(payload.get("robotName") or APPROVED_ROBOT_NAME).strip()
        if group != APPROVED_GROUP_NAME or robot != APPROVED_ROBOT_NAME:
            raise _bad(f"备货群消息只允许由“{APPROVED_ROBOT_NAME}”发到“{APPROVED_GROUP_NAME}”")
        lines.append("影响：确认后立即执行，先把这些计划写入钉钉备货表，"
                     f"再由机器人「{robot}」向钉钉群「{group}」发消息并@采购员（发出后不能撤回）")
        return lines
    if action == "update_guangdong_item":
        return _merge_monitor_item(payload, principal)
    if action == "update_guangdong_supplier":
        return _merge_supplier(payload, principal)
    if action == "update_guangdong_category_rules":
        return _merge_categories(payload, principal)
    if action == "update_guangdong_watchlist":
        return _merge_watchlist(payload, principal)
    settings = payload.get("settings")
    if not isinstance(settings, dict) or not settings:
        raise _bad("请提供 settings")
    return ["要改的设置：", _fields(settings), "影响：改动库存补货运营参数，只改列出的项"]


_TARGET_KEYS = ("platform", "shopName", "channel", "listingSku", "listingUrl", "status")


def _same_version(data: dict[str, Any], item: dict[str, Any]) -> None:
    """A merge is only right against the version it was read from; the writer rechecks it."""
    if data.get("expectedVersion") not in (None, item.get("version")):
        raise _bad("内容已经有新版本，请重新查询后再下达")
    data["expectedVersion"] = item.get("version")


def _shop(row: dict[str, Any]) -> str:
    return f"{_show(row['platform'])}/{_show(row['shopName'])}"


def _merge_targets(data: dict[str, Any], item: dict[str, Any]) -> list[str]:
    given = data.pop("targets")
    if not isinstance(given, list) or not given or not all(
            isinstance(row, dict) and set(row) <= set(_TARGET_KEYS)
            and all(isinstance(value, str) for value in row.values())
            and str(row.get("platform") or "").strip() and str(row.get("shopName") or "").strip()
            for row in given):
        raise _bad("targets 里每个店铺都要有 platform 和 shopName，且不能有其他字段")
    _same_version(data, item)
    merged = {(row["platform"], row["shopName"]): {key: row.get(key) or "" for key in _TARGET_KEYS}
              for row in item.get("targets") or []}
    lines, touched = [], set()
    for row in given:
        identity = (row["platform"].strip(), row["shopName"].strip())
        old = merged.get(identity)
        new = {**(old or {"channel": "", "listingSku": "", "listingUrl": "", "status": "pending"}), **row,
               "platform": identity[0], "shopName": identity[1]}
        merged[identity] = new
        touched.add(identity)
        if old is None:
            detail = "；".join(f"{key} {_show(new[key])}" for key in _TARGET_KEYS[2:] if new[key])
            lines.append(f"  新增店铺 {_shop(new)}（{detail}）")
        else:
            detail = "；".join(f"{key} {_show(old[key])}→{_show(new[key])}"
                              for key in _TARGET_KEYS[2:] if old[key] != new[key])
            lines.append(f"  店铺 {_shop(new)}：{detail or '不变'}")
    if len(merged) > 20:
        raise _bad("一个项目最多 20 个目标店铺")
    kept = [_shop(row) for identity, row in merged.items() if identity not in touched]
    lines.append(f"  其余店铺保留不动：{'、'.join(kept) if kept else '无'}（目前只能新增店铺，这里和页面都不能移除）")
    data["targets"] = list(merged.values())
    return lines


def _merge_line_lists(data: dict[str, Any], item: dict[str, Any]) -> list[str]:
    _same_version(data, item)
    lines = []
    if "matchTerms" in data:
        given = _added_terms(data["matchTerms"], "matchTerms")
        current = list(item.get("matchTerms") or [])
        added = [term for term in given if term not in current]
        data["matchTerms"] = [*current, *added]
        lines.append(f"  新增匹配词：{_show('、'.join(added)) if added else '无'}；"
                     f"保留原有：{_show('、'.join(current)) if current else '无'}")
    if "codes" in data:
        rows = data["codes"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise _bad("codes 必须是 {productCode} 列表")
        given = _added_terms([row.get("productCode") for row in rows], "codes")
        current = [row["productCode"] for row in item.get("codes") or [] if row.get("active")]
        added = [code for code in given if code not in current]
        data["codes"] = [{"productCode": code} for code in [*current, *added]]
        lines.append(f"  新增代码：{_show('、'.join(added)) if added else '无'}；保留原有代码 {len(current)} 个")
    lines.append("  这里只新增匹配词和代码，不移除；要移除请到页面操作")
    return lines


def _merge_switches(data: dict[str, Any]) -> list[str]:
    from . import customer_service_auto_analysis_settings as settings

    current = settings._snapshot()
    _same_version(data, current)
    lines = []
    for key in ("autoAnalysisEnabled", "backlogEnabled"):
        data.setdefault(key, current[key])
        lines.append(_change(_LABELS[key], current[key], data[key]))
    return lines


_WEEKDAYS = "一二三四五六日"


def _report_schedule(data: dict[str, Any], principal) -> list[str]:
    """Where and when the weekly report will go once the change is saved."""
    from . import system_actions

    current = _read(principal, system_actions._workflow_reader_base(),
                    "/api/workflow/new-product-weekly-report-config").get("config")
    if not isinstance(current, dict):
        raise _bad("暂时读不到周报现有配置，没有生成草稿")
    _same_version(data, current)
    after = {key: data.get(key, current.get(key))
             for key in ("enabled", "targetGroupName", "robotName", "sendWeekday", "sendLocalTime")}
    day = after["sendWeekday"]
    if isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6:
        raise _bad("sendWeekday 必须是 0（周一）到 6（周日）")
    old_day = current.get("sendWeekday")
    lines = [
        _change("周报状态", "启用" if current.get("enabled") else "停用", "启用" if after["enabled"] else "停用"),
        _change("目标群", current.get("targetGroupName"), after["targetGroupName"]),
        _change("机器人", current.get("robotName"), after["robotName"]),
        _change("发送时间（北京时间）", f"每周{_WEEKDAYS[old_day]} {current.get('sendLocalTime')}",
                f"每周{_WEEKDAYS[day]} {after['sendLocalTime']}"),
    ]
    if after["enabled"]:
        lines.append(f"影响：之后每周{_WEEKDAYS[day]} {_show(after['sendLocalTime'])} 自动向群"
                     f"「{_show(after['targetGroupName'])}」发上一周的新品周报，发出后不能撤回")
    else:
        lines.append("影响：停用后不再自动发新品周报")
    return lines


def _work_item_plan(data: dict[str, Any], principal) -> str:
    """A work item is made from a confirmed plan that exists, named the way the page names it."""
    from . import system_actions

    reference = str(data.get("entityId") or "").strip().removeprefix("replenishment-plan:")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reference):
        raise _bad("data.entityId 请填备货计划 ID")
    plan = _item(_read(principal, system_actions._inventory_reader_base(),
                       "/api/inventory/replenishment", urlencode({"id": reference})))
    if plan.get("status") != "confirmed":
        state = {"draft": "草稿", "completed": "已完成", "cancelled": "已取消"}.get(plan.get("status"), "未知状态")
        raise _bad(f"这条备货计划现在是{state}，只有已确认的计划才能转为采购执行事项")
    name = str(plan.get("productName") or plan.get("productCode") or "")
    data["entityId"] = f"replenishment-plan:{plan.get('id')}"
    data["entityType"] = "product"
    data["label"] = f"{name} · {plan.get('warehouse')} · {plan.get('plannedQuantity')} 件"[:240]
    data.setdefault("title", f"[采购备货] {name}"[:160])
    data.setdefault("category", "库存补货")
    data.setdefault("workContent", f"供应商：{plan.get('supplier') or '供应商待补充'}\n"
                                   f"入仓仓库：{plan.get('warehouse')}\n计划数量：{plan.get('plannedQuantity')}")
    return (f"对象：备货计划 {_show(plan.get('productCode'))} {_show(name[:40])}｜{_show(plan.get('warehouse'))}"
            f"｜{plan.get('plannedQuantity')} 件｜已确认")


_TASK_FALLBACKS = {"title": "未命名工作项", "workContent": "未填写工作内容", "category": "工作计划",
                   "owner": "未指定跟进人", "shopName": "未关联店铺"}


def _has_null(value: object) -> bool:
    if isinstance(value, dict):
        return any(_has_null(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_null(item) for item in value)
    return value is None


def _effective(action: str, data: dict[str, Any]) -> dict[str, Any]:
    """What the writing service will store: the values it fills in are shown too."""
    if _has_null(data):
        raise _bad("data 里不要传 null：不改的字段请不要传")
    shown = dict(data)
    if action in {"create_work_plan", "create_inventory_work_item"}:
        shown = {**_TASK_FALLBACKS, "startDate": "待排期", "due": "待排期", "status": "待开始",
                 "priority": "normal", **data}
    elif action == "create_operation_record":
        shown = {"status": "正常" if data.get("type") == "inspection" else "待回复", "priority": "normal", **data}
    elif action == "create_launch_project":
        shown = {"lifecycleStatus": "active", "priority": "normal", "source": "manual", **data}
        if isinstance(data.get("targets"), list):
            shown["targets"] = [{"status": "pending", **item} if isinstance(item, dict) else item
                                for item in data["targets"]]
    elif action == "create_work_template":
        shown = {"category": "工作计划", "priority": "normal", "active": True,
                 "startOffsetDays": 0, "dueOffsetDays": 0, **data}
    elif action == "create_product_line":
        shown = {"active": True, **data}
    blank = {key for key, value in shown.items() if isinstance(value, str) and not value.strip()}
    if action in {"create_work_plan", "update_work_plan", "create_inventory_work_item"}:
        shown.update({key: _TASK_FALLBACKS[key] for key in blank & set(_TASK_FALLBACKS)})
    elif action in {"create_work_template", "update_work_template"} and "category" in blank:
        shown["category"] = "工作计划"
    return shown


def _workflow(action: str, payload: dict[str, Any], data: dict[str, Any], principal) -> list[str]:
    from . import system_actions

    base = system_actions._workflow_reader_base
    lines: list[str] = []
    if action == "create_inventory_work_item":
        lines.append(_work_item_plan(data, principal))
    elif action in {"update_work_plan", "add_task_comment", "add_task_reminder"}:
        task_id = _text(payload, "taskId", 128)
        item = _item(_read(principal, base(), "/api/workflow/tasks", urlencode({"id": task_id})))
        lines.append(f"对象：工作计划「{_show(_name(item))}」（{_show(task_id)}）")
    elif action == "update_operation_record":
        record_id = _text(payload, "recordId", 128)
        item = _item(_read(principal, base(), f"/api/workflow/operations-records/{quote(record_id, safe='')}"))
        lines.append(f"对象：运营记录「{_show(_name(item))}」（{_show(record_id)}）")
    elif action in {"update_launch_project", "update_launch_stage"}:
        try:
            project_id = str(uuid.UUID(_text(payload, "projectId", 64)))
        except ValueError as error:
            raise _bad("projectId 必须是项目 UUID") from error
        item = _item(_read(principal, base(), f"/api/workflow/launch-projects/{project_id}"))
        lines.append(f"对象：上新项目「{_show(_name(item))}」（{_show(project_id)}）")
        if action == "update_launch_stage":
            stage = str(payload.get("stageKey") or "")
            if stage not in _STAGES:
                raise _bad("stageKey 必须是 " + "/".join(_STAGES))
            lines.append(f"阶段：{_STAGES[stage]}")
            current = next((row for row in item.get("stages") or []
                            if isinstance(row, dict) and row.get("stageKey") == stage), {})
            # The writer drops an old blocker once the stage is not blocked.
            if (current.get("blocker") and "blocker" not in data
                    and data.get("status", current.get("status")) != "blocked"):
                lines.append(f"同时清空原阻塞原因：{_show(current['blocker'])}")
    merged: list[str] = []
    if action == "update_launch_project" and "targets" in data:
        merged = ["目标店铺：", *_merge_targets(data, item)]
    shown = _effective(action, data)
    if merged:
        shown.pop("targets", None)
    lines += ["内容：", _fields(shown), *merged]
    effect = {
        "create_work_plan": "新增一条工作计划", "update_work_plan": "按上述字段修改该工作计划",
        "add_task_comment": "在该工作计划下新增评论", "add_task_reminder": "给该工作计划新增提醒",
        "create_inventory_work_item": "为这条备货计划新建采购执行事项；它已有未完成事项时不会新建",
        "create_operation_record": "新增一条运营记录", "update_operation_record": "按上述字段修改该运营记录",
        "create_launch_project": "新增一个上新项目", "update_launch_project": "按上述字段修改该项目",
        "update_launch_stage": "按上述字段更新该阶段",
    }[action]
    return [*lines, f"影响：{effect}"]


def _auxiliary(action: str, payload: dict[str, Any], data: dict[str, Any], principal) -> list[str]:
    from . import system_actions

    if action == "update_new_product_weekly_report_config":
        unknown = sorted(set(data) - {"enabled", "targetGroupName", "robotName", "sendWeekday",
                                      "sendLocalTime", "expectedVersion"})
        if unknown or _has_null(data):
            raise _bad(f"周报配置不支持字段或空值：{'、'.join(unknown) or 'null'}")
        return _report_schedule(data, principal)

    base = system_actions._workflow_reader_base
    lines: list[str] = []
    if action == "update_product_line":
        try:
            line_id = str(uuid.UUID(_text(payload, "lineId", 64)))
        except ValueError as error:
            raise _bad("lineId 必须是产品线 UUID") from error
        item = _listed(_read(principal, base(), "/api/workflow/new-product-lines"), line_id)
        lines.append(f"对象：产品线「{_show(_name(item))}」（{_show(line_id)}）")
        if "productImageUrl" in data and item.get("productImageFileName"):
            lines.append(f"同时清掉已上传的产品图：{_show(item['productImageFileName'])}")
    elif action == "update_work_template":
        template_id = _text(payload, "templateId", 128)
        item = _listed(_read(principal, base(), "/api/workflow/templates", "includeInactive=true"), template_id)
        lines.append(f"对象：工作模板「{_show(_name(item))}」（{_show(template_id)}）")
    merged: list[str] = []
    hidden: tuple[str, ...] = ()
    if action == "update_cs_auto_analysis_settings":
        merged, hidden = _merge_switches(data), ("autoAnalysisEnabled", "backlogEnabled")
    elif action == "update_product_line" and ("codes" in data or "matchTerms" in data):
        merged, hidden = _merge_line_lists(data, item), ("codes", "matchTerms")
    shown = {key: value for key, value in _effective(action, data).items() if key not in hidden}
    lines += ["内容：", _fields(shown), *merged]
    effect = {
        "update_cs_auto_analysis_settings": "改变客服记录是否自动做 AI 分析",
        "create_product_line": "新增一条产品线", "update_product_line": "按上述字段修改该产品线",
        "create_work_template": "新增一个工作模板", "update_work_template": "按上述字段修改该模板",
    }[action]
    return [*lines, f"影响：{effect}"]


# Actions on one record; anything not named here or counted below needs the confirm code.
_ONE_RECORD = {"create_single_plan", "update_guangdong_item",
               "create_work_template", "update_work_template", *_KIND_ACTIONS["workflow_operation_action"]}


def why_code_only(payload: dict[str, Any]) -> str:
    """Why a chat may not run this on a bare 「确认」, or "" for a single ordinary change."""
    action = str(payload.get("subAction") or "")
    if action in replenishment_actions.ACTIONS:
        return replenishment_actions.why_code_only(payload)
    if action == "notify_replenishment_group":
        return "它会发群消息"
    if action == "update_new_product_weekly_report_config":
        return "它会影响群消息"
    if action == "update_cs_auto_analysis_settings":
        return "它开关客服自动分析，影响之后的自动运行"
    if payload.get("acknowledgeStale"):
        return "这是按过期库存建单"
    if action in {"update_guangdong_supplier", "update_guangdong_category_rules", "update_inventory_settings"}:
        return "它一次影响多个货品，按批量操作处理"
    if action in _ONE_RECORD:
        return ""
    data = payload.get("data") or {}
    if action in {"create_product_line", "update_product_line"}:
        single = max(len(data.get("codes") or []), len(data.get("matchTerms") or [])) <= 1
    elif action in {"batch_create_plans", "update_guangdong_watchlist"}:
        single = len(payload.get("items" if action == "batch_create_plans" else "rows") or []) == 1
    elif action in {"update_plan_status", "sync_plan_to_dingtalk"}:
        single = bool(payload.get("planId")) or len(payload.get("planIds") or []) == 1
    else:
        return "这类操作要带确认码"
    return "" if single else "这是批量操作"


def describe(action_kind: str, payload: object, principal, *, web: bool = False,
             pins: dict[str, Any] | None = None) -> tuple[str, str, dict[str, Any]]:
    """Validate one request and return (title, summary, payload that will run)."""
    if web and isinstance(payload, dict) and payload.get("subAction") in replenishment_actions.ACTIONS:
        raise _bad(replenishment_actions.PRIVATE_ONLY)
    token = _limits.set(_CARD_LIMITS if web else _CHAT_LIMITS)
    try:
        return _describe(action_kind, payload, principal, pins)
    finally:
        _limits.reset(token)


def _describe(action_kind: str, payload: object, principal,
              pins: dict[str, Any] | None) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise _bad("草稿载荷必须为对象")
    action = str(payload.get("subAction") or "")
    if action not in _KIND_ACTIONS.get(action_kind, ()):
        raise _bad(f"不支持的动作：{action or '（空）'}")
    clean = {
        key: copy.deepcopy(value) for key, value in payload.items()
        if key not in {"title", "summary", "subAction", "sourceConversationId"} and value is not None
    }
    unknown = sorted(set(clean) - _ALLOWED[action])
    if unknown:
        raise _bad(f"{_TITLES[action]}不支持字段：{'、'.join(unknown)}")
    if action_kind == "inventory_plan_action":
        lines = _inventory(action, clean, principal, pins)
    else:
        data = clean.get("data")
        if not isinstance(data, dict) or not data:
            raise _bad("请在 data 里提供要提交的字段")
        lines = (_workflow if action_kind == "workflow_operation_action" else _auxiliary)(action, clean, data, principal)
    # What it does comes first, so a long card does not bury it under its rows.
    summary = "\n".join(sorted(lines, key=lambda line: not line.startswith("影响：")))
    if len(summary) > _limits.get()["summary"]:
        raise _bad("内容太长，放不下完整摘要；请分批下达或到页面操作")
    return _TITLES[action], summary, {"subAction": action, **clean}


def _difference(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What moved in the values to be written, for a change the summary only counts."""
    old, new = ({**payload, **(payload.get("data") or {})} for payload in (before, after))
    lines = []
    for key in sorted(set(old) | set(new)):
        was, now = old.get(key), new.get(key)
        if key in {"data", "expectedVersion"} or canonical(was) == canonical(now):
            continue
        label = _LABELS.get(key) or _clean(key)
        if isinstance(was, list) and isinstance(now, list):
            gone, added = (
                "、".join(str(item.get("productCode") or canonical(item)) if isinstance(item, dict) else str(item)
                         for item in one if item not in other)
                for one, other in ((was, now), (now, was))
            )
            parts = [f"{word} {_show(text)}" for word, text in (("少了", gone), ("多了", added)) if text]
            lines.append(f"{label}：{'，'.join(parts) or '顺序变了'}")
        else:
            lines.append(f"{label}：{_show(was)} → {_show(now)}")
    return lines


def has_basis(payload: dict[str, Any]) -> bool:
    """Whether the draft was written by ``describe`` and can be checked again."""
    basis = payload.get("basis")
    return isinstance(basis, dict) and isinstance(basis.get("request"), dict) and isinstance(basis.get("summary"), str)


def changes_since_draft(action_kind: str, payload: dict[str, Any], principal,
                        pins: dict[str, Any] | None = None) -> str:
    """Read everything again just before running; empty means the approved draft still holds.

    Writers that replace whole records would otherwise put the draft-time values back.
    Call it outside the write lock: it reads other services.
    """
    if not has_basis(payload):
        return ""
    basis = payload["basis"]
    check_pins = pins if pins is not None else {}
    frozen_date = (
        str(payload.get("orderDate") or "").strip()
        if action_kind == "inventory_plan_action"
        and payload.get("subAction") == replenishment_actions.SUBMIT
        else ""
    )
    if frozen_date:
        check_pins["_frozenOrderDate"] = frozen_date
    try:
        _title, summary, current = describe(
            action_kind, basis["request"], principal, web=basis.get("web") is True, pins=check_pins)
    except AiError as error:
        # Only a rejection of the values themselves retires the draft. A busy or unreachable
        # service (409 during an import included) keeps it; nothing has run either way.
        if error.status != 400:
            raise AiError(f"暂时读不到现值（可能正在导入库存），本次没有执行，草稿还在，请稍后再确认：{error}",
                          "current_value_unreadable", 409) from error
        return str(error)
    finally:
        if frozen_date:
            check_pins.pop("_frozenOrderDate", None)
    approved = {key: value for key, value in payload.items() if key not in {"basis", "sourceConversationId"}}
    before, after = basis["summary"].split("\n"), summary.split("\n")
    # Line order follows key order, which storing the request does not keep.
    if sorted(before) == sorted(after) and canonical(current) == canonical(approved):
        return ""
    lines = ([f"草稿时：{line.strip()}" for line in before if line not in after]
             + [f"现在：{line.strip()}" for line in after if line not in before])
    # A version number tells the reader nothing by itself.
    lines = [line for line in lines if _LABELS["expectedVersion"] not in line]
    # Product codes are the one list the summary only counts, so their change is spelled out.
    fields = _difference(approved, current)
    lines += [line for line in fields if line.startswith(_LABELS["codes"])]
    lines = lines or fields or ["内容已经有了新版本（改动的部分不在摘要里），请重新查询"]
    shown = "\n".join(lines[:20])[:1200]
    return shown + ("\n（还有更多变化，请重新查询）" if len(lines) > 20 else "")


def ai_note(title: str, summary: str) -> str:
    """The model's own wording, kept on the web card only as a labelled remark."""
    words = "｜".join(dict.fromkeys(part.strip() for part in (title, summary) if part and part.strip()))
    return f"附注（AI 填写，系统未核对，以上面的系统摘要为准）：{_clean(words)[:400]}" if words else ""


REPLACED_DRAFT = "已被内容相同的新草稿取代"


def bind_conversation(draft_id: str, conversation_id: str, principal) -> None:
    """Tie a fresh draft to the DingTalk conversation that asked for it (server side only)."""
    with mutation(principal):
        row = AiConfirmedActionDraft.objects.filter(
            id=draft_id, owner_email=principal.email.lower(), status="draft",
            source_channel="dingtalk", action_kind__in=BUSINESS_KINDS,
        ).first()
        if row is None or not conversation_id:
            return
        payload = json.loads(row.payload_json)
        if payload.get("sourceConversationId"):
            return
        payload["sourceConversationId"] = conversation_id
        row.payload_json = canonical(payload)
        row.payload_digest = digest({"actionKind": row.action_kind, "title": row.title, "payload": payload})
        content = action_outcomes.content_digest(row.action_kind, payload)
        others = AiConfirmedActionDraft.objects.filter(
            owner_email=row.owner_email, action_kind=row.action_kind,
        ).exclude(id=row.id)
        # One live code per request with the same content, so it cannot be run twice.
        replaced = [other.id for other in others.filter(status="draft")[:200]
                    if action_outcomes.row_content_digest(other) == content]
        others.filter(id__in=replaced).update(status="rejected", error_message=REPLACED_DRAFT)
        if replaced and payload.get("subAction") in replenishment_actions.ACTIONS:
            row.summary = action_outcomes.with_warning(
                row.summary, "⚠️ 刚才那张内容相同的已作废，以这张为准", limit=None)
        row.summary = action_outcomes.with_warning(row.summary, action_outcomes.repeat_warning(
            row.owner_email, row.action_kind, payload, exclude_id=row.id), limit=None)
        row.save(update_fields=["payload_json", "payload_digest", "summary", "updated_at"])


def bound_to(row, conversation_id: str) -> bool:
    try:
        payload = json.loads(row.payload_json or "{}")
    except ValueError:
        return False
    return bool(conversation_id) and isinstance(payload, dict) and payload.get("sourceConversationId") == conversation_id
