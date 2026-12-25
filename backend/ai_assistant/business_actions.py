"""DingTalk drafts for the 26 business sub-actions the web agent can run.

The person confirms in chat from the summary alone, so this module writes it from
the payload that will run (never from model text): unlisted fields are refused,
targets are looked up by id, and anything too long is refused instead of cut.
A draft is bound to the DingTalk conversation that asked for it.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, urlencode
import uuid

from . import action_outcomes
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
}
_STAGES = {"modeling": "建模", "pricing": "定价", "image": "图片", "video": "视频", "listing": "上架",
           "stocking": "备货", "review": "复盘"}


def _bad(message: str) -> AiError:
    return AiError(message, "invalid_request", 400)


def _show(value: object) -> str:
    if value is True:
        return "是"
    if value is False:
        return "否"
    if value is None or value == "":
        return "（空）"
    if isinstance(value, str):
        return value.replace("\n", " ⏎ ")
    if isinstance(value, (int, float)):
        return str(value)
    return canonical(value)


def _fields(values: dict[str, Any]) -> str:
    return "\n".join(f"  {_LABELS.get(key, key)}：{_show(value)}" for key, value in values.items())


def _text(payload: dict[str, Any], key: str, maximum: int = 200) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise _bad(f"请提供 {key}（不超过 {maximum} 字）")
    return value.strip()


def _quantity(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10_000_000:
        raise _bad(f"{label}计划数量必须是 1–10,000,000 的整数")
    return value


def _plan_ids(payload: dict[str, Any], *, single: bool = True) -> list[str]:
    values = [payload["planId"]] if single and payload.get("planId") else payload.get("planIds")
    if single and payload.get("planId") and payload.get("planIds"):
        raise _bad("planId 和 planIds 只能提供一个")
    if not isinstance(values, list) or not values:
        raise _bad("请提供备货计划 ID")
    if len(values) > MAX_PLANS:
        raise _bad(f"钉钉一张草稿最多 {MAX_PLANS} 条备货计划，请分批下达")
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v) for v in values):
        raise _bad("备货计划 ID 无效")
    if len(set(values)) != len(values):
        raise _bad("备货计划 ID 重复")
    return values


def _read(principal, base: str, path: str, query: str = "") -> dict[str, Any]:
    from . import system_actions

    try:
        return system_actions._signed_get_json(
            base, path, query, principal, timeout=8,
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


def _plan_lines(plan_ids: list[str], principal) -> tuple[list[str], int]:
    from . import system_actions

    lines, total = [], 0
    for plan_id in plan_ids:
        plan = _item(_read(principal, system_actions._inventory_reader_base(),
                           "/api/inventory/replenishment", urlencode({"id": plan_id})))
        total += int(plan.get("plannedQuantity") or 0)
        lines.append(
            f"  {plan.get('productCode')} {str(plan.get('productName') or '')[:24]}｜{plan.get('warehouse')}"
            f"｜{plan.get('plannedQuantity')} 件｜现状态 {plan.get('status')}"
        )
    return lines, total


_ROW_FIELDS = ("buyer", "operatorName", "department", "planType", "orderDate", "expectedArrivalDate",
               "expectedConsumptionDays", "requiresInspection", "notes")


def _creation_rows(action: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows exactly as they will be written, defaults and overrides resolved."""
    from . import system_actions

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
    if len(items) > MAX_PLANS:
        raise _bad(f"钉钉一张草稿最多 {MAX_PLANS} 个品项，请分批下达或到网页操作")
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
        lines.append(f"  {row['productCode']}｜{row['warehouse']}｜{row['plannedQuantity']} 件{detail}")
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


def _inventory(action: str, payload: dict[str, Any], principal) -> list[str]:
    if action in {"batch_create_plans", "create_single_plan"}:
        return _creation_lines(action, payload)
    if action == "update_plan_status":
        status = str(payload.get("status") or "")
        if status not in {"draft", "confirmed", "completed", "cancelled"}:
            raise _bad("status 必须是 draft/confirmed/completed/cancelled")
        ids = _plan_ids(payload)
        rows, total = _plan_lines(ids, principal)
        lines = [f"对象：{len(ids)} 条备货计划，共 {total} 件", *rows]
        label = {"draft": "草稿", "confirmed": "已确认", "completed": "已完成", "cancelled": "已取消"}[status]
        lines.append(f"影响：状态改为「{label}」")
        if payload.get("plannedQuantity") is not None:
            if len(ids) != 1:
                raise _bad("改数量一次只能改一条备货计划")
            lines.append(f"影响：计划数量改为 {_quantity(payload['plannedQuantity'], '')} 件")
        return lines
    if action in {"sync_plan_to_dingtalk", "notify_replenishment_group"}:
        ids = _plan_ids(payload, single=action == "sync_plan_to_dingtalk")
        rows, total = _plan_lines(ids, principal)
        lines = [f"对象：{len(ids)} 条备货计划，共 {total} 件", *rows]
        if action == "sync_plan_to_dingtalk":
            lines.append("影响：逐条写入或更新钉钉备货计划表")
            return lines
        group = str(payload.get("targetGroupName") or APPROVED_GROUP_NAME).strip()
        robot = str(payload.get("robotName") or APPROVED_ROBOT_NAME).strip()
        if group != APPROVED_GROUP_NAME or robot != APPROVED_ROBOT_NAME:
            raise _bad(f"备货群消息只允许由“{APPROVED_ROBOT_NAME}”发到“{APPROVED_GROUP_NAME}”")
        lines.append(f"影响：会由机器人「{robot}」向钉钉群「{group}」发消息并@采购员（发出后不能撤回）")
        return lines
    if action == "update_guangdong_item":
        code = _text(payload, "productCode")
        shown = {"生产周期天数": payload.get("leadDays"), "安全缓冲天数": payload.get("bufferDays"),
                 "运营": payload.get("operatorName"), "采购": payload.get("buyer"),
                 "风险标记": payload.get("risk"), "风险原因": payload.get("riskReason")}
        return [f"对象：广东仓监控型号 {code}", *[f"  {key}：{_show(value)}" for key, value in shown.items()],
                "影响：整体覆盖该型号的 6 项手工设置，上面显示（空）的项会被清掉"]
    if action == "update_guangdong_supplier":
        supplier = _text(payload, "supplier", 512)
        buffer = payload.get("bufferDays", 7)
        return [f"对象：广东仓监控供应商 {supplier}", f"  生产周期天数：{_show(payload.get('leadDays'))}",
                f"  安全缓冲天数：{_show(buffer)}", "影响：该供应商下型号的补货周期按此计算"]
    if action == "update_guangdong_category_rules":
        categories = payload.get("supplementCategories")
        if not isinstance(categories, list) or not all(isinstance(v, str) for v in categories):
            raise _bad("supplementCategories 必须是品类名称列表")
        return [f"新的补充品类（{len(categories)} 个）：{'、'.join(categories) or '（清空）'}",
                "影响：整体替换原有补充品类列表"]
    if action == "update_guangdong_watchlist":
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
            raise _bad("请提供监控清单 rows")
        if len(rows) > MAX_ROWS:
            raise _bad(f"钉钉一张草稿最多 {MAX_ROWS} 行监控清单，请分批下达或到网页导入")
        return [f"数量：{len(rows)} 行", *[f"  {_show(row)}" for row in rows], "影响：按这些行新增或更新监控清单"]
    settings = payload.get("settings")
    if not isinstance(settings, dict) or not settings:
        raise _bad("请提供 settings")
    return ["要改的设置：", _fields(settings), "影响：改动库存补货运营参数，只改列出的项"]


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
    if action == "create_work_plan":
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
    if action in {"create_work_plan", "update_work_plan"}:
        shown.update({key: _TASK_FALLBACKS[key] for key in blank & set(_TASK_FALLBACKS)})
    elif action in {"create_work_template", "update_work_template"} and "category" in blank:
        shown["category"] = "工作计划"
    return shown


def _workflow(action: str, payload: dict[str, Any], data: dict[str, Any], principal) -> list[str]:
    from . import system_actions

    base = system_actions._workflow_reader_base
    lines: list[str] = []
    if action in {"update_work_plan", "add_task_comment", "add_task_reminder"}:
        task_id = _text(payload, "taskId", 128)
        item = _item(_read(principal, base(), "/api/workflow/tasks", urlencode({"id": task_id})))
        lines.append(f"对象：工作计划「{_name(item)}」（{task_id}）")
    elif action == "update_operation_record":
        record_id = _text(payload, "recordId", 128)
        item = _item(_read(principal, base(), f"/api/workflow/operations-records/{quote(record_id, safe='')}"))
        lines.append(f"对象：运营记录「{_name(item)}」（{record_id}）")
    elif action in {"update_launch_project", "update_launch_stage"}:
        try:
            project_id = str(uuid.UUID(_text(payload, "projectId", 64)))
        except ValueError as error:
            raise _bad("projectId 必须是项目 UUID") from error
        item = _item(_read(principal, base(), f"/api/workflow/launch-projects/{project_id}"))
        lines.append(f"对象：上新项目「{_name(item)}」（{project_id}）")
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
    lines += ["内容：", _fields(_effective(action, data))]
    effect = {
        "create_work_plan": "新增一条工作计划", "update_work_plan": "按上述字段修改该工作计划",
        "add_task_comment": "在该工作计划下新增评论", "add_task_reminder": "给该工作计划新增提醒",
        "create_inventory_work_item": "为已确认的备货计划新建采购执行事项",
        "create_operation_record": "新增一条运营记录", "update_operation_record": "按上述字段修改该运营记录",
        "create_launch_project": "新增一个上新项目", "update_launch_project": "按上述字段修改该项目",
        "update_launch_stage": "按上述字段更新该阶段",
    }[action]
    return [*lines, f"影响：{effect}"]


def _auxiliary(action: str, payload: dict[str, Any], data: dict[str, Any], principal) -> list[str]:
    from . import system_actions

    base = system_actions._workflow_reader_base
    lines: list[str] = []
    if action == "update_product_line":
        try:
            line_id = str(uuid.UUID(_text(payload, "lineId", 64)))
        except ValueError as error:
            raise _bad("lineId 必须是产品线 UUID") from error
        item = _listed(_read(principal, base(), "/api/workflow/new-product-lines"), line_id)
        lines.append(f"对象：产品线「{_name(item)}」（{line_id}）")
        if "productImageUrl" in data and item.get("productImageFileName"):
            lines.append(f"同时清掉已上传的产品图：{_show(item['productImageFileName'])}")
    elif action == "update_work_template":
        template_id = _text(payload, "templateId", 128)
        item = _listed(_read(principal, base(), "/api/workflow/templates", "includeInactive=true"), template_id)
        lines.append(f"对象：工作模板「{_name(item)}」（{template_id}）")
    lines += ["内容：", _fields(_effective(action, data))]
    effect = {
        "update_cs_auto_analysis_settings": "改变客服记录是否自动做 AI 分析",
        "update_new_product_weekly_report_config": "改变新品周报的配置",
        "create_product_line": "新增一条产品线", "update_product_line": "按上述字段修改该产品线",
        "create_work_template": "新增一个工作模板", "update_work_template": "按上述字段修改该模板",
    }[action]
    return [*lines, f"影响：{effect}"]


def describe(action_kind: str, payload: object, principal) -> tuple[str, str, dict[str, Any]]:
    """Validate one DingTalk request and return (title, summary, payload that will run)."""
    if not isinstance(payload, dict):
        raise _bad("草稿载荷必须为对象")
    action = str(payload.get("subAction") or "")
    if action not in _KIND_ACTIONS.get(action_kind, ()):
        raise _bad(f"不支持的动作：{action or '（空）'}")
    clean = {
        key: value for key, value in payload.items()
        if key not in {"title", "summary", "subAction", "sourceConversationId"} and value is not None
    }
    unknown = sorted(set(clean) - _ALLOWED[action])
    if unknown:
        raise _bad(f"{_TITLES[action]}不支持字段：{'、'.join(unknown)}")
    if action_kind == "inventory_plan_action":
        lines = _inventory(action, clean, principal)
    else:
        data = clean.get("data")
        if not isinstance(data, dict) or not data:
            raise _bad("请在 data 里提供要提交的字段")
        lines = (_workflow if action_kind == "workflow_operation_action" else _auxiliary)(action, clean, data, principal)
    summary = "\n".join(lines)
    if len(summary) > MAX_SUMMARY:
        raise _bad("内容太长，钉钉里放不下完整摘要；请分批下达或到网页操作")
    return _TITLES[action], summary, {"subAction": action, **clean}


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
        others.filter(id__in=replaced).update(status="rejected", error_message="已被内容相同的新草稿取代")
        row.summary = action_outcomes.with_warning(row.summary, action_outcomes.repeat_warning(
            row.owner_email, row.action_kind, payload, exclude_id=row.id))
        row.save(update_fields=["payload_json", "payload_digest", "summary", "updated_at"])


def bound_to(row, conversation_id: str) -> bool:
    try:
        payload = json.loads(row.payload_json or "{}")
    except ValueError:
        return False
    return bool(conversation_id) and isinstance(payload, dict) and payload.get("sourceConversationId") == conversation_id
