"""How system-written text reads in DingTalk. Display only: stored summaries and web cards stay as they are.

DingTalk's Markdown joins single newlines into one line and reads a four-space indent as a code block,
so every line becomes its own paragraph and indentation is kept with full-width spaces.
Coded values are named the way the pages name them; anything unrecognised is shown as it is.
"""
from __future__ import annotations

import json
import re

_PLAN_STATUS = {"draft": "草稿", "confirmed": "已确认", "completed": "已完成", "cancelled": "已取消"}
_STAGE_STATUS = {"not_started": "未开始", "in_progress": "进行中", "blocked": "受阻", "not_applicable": "不适用"}
_TARGET_STATUS = {"pending": "待准备", "ready": "可上架", "listed": "已上架", "paused": "暂停"}
_PLAN_TYPES = {"daily": "日常补货", "new_product": "新品首单"}
_VALUES = {
    "状态": {**_PLAN_STATUS, **_STAGE_STATUS, **_TARGET_STATUS},
    "项目状态": {"active": "正常推进", "paused": "暂停", "cancelled": "取消"},
    "优先级": {"high": "紧急", "normal": "普通", "low": "低"},
    "来源": {"manual": "手动录入", "system": "系统", "import": "导入", "integration": "系统对接"},
    "对象类型": {"shop": "店铺", "product": "商品", "campaign": "活动", "order": "订单", "report": "报表",
             "url": "链接"},
    "类型": {"inspection": "巡店检查", "review": "评价维护"},
    "备货类型": _PLAN_TYPES,
    "风险标记": {"no_stock": "无库存可用", "urgent": "紧急补货", "warning": "补货预警", "stale": "低周转",
             "unknown": "积压风险", "healthy": "库存健康"},
}
# Field names the summaries print as the writer spells them.
_KEYS = {
    "type": "类型", "productCode": "货品编码", "productName": "产品名称", "supplierName": "供应商", "brand": "品牌",
    "erpProductCode": "ERP 货品编码", "skuCode": "SKU 编码", "spuCode": "SPU 编码", "shopPlan": "店铺规划",
    "proposedBy": "提出人", "proposedDate": "提出日期", "targetLaunchDate": "目标上架日",
    "plannedDueDate": "计划完成日", "productImageUrl": "产品图链接", "monitoringStartDate": "监控起始日",
    "recommendedPriceCents": "建议价（分）", "approvedPriceCents": "核定价（分）",
    "estimatedGrossMarginBps": "预估毛利率（基点）", "weeklySalesTargetCents": "周销售额目标（分）",
    "weeklyUnitTarget": "周销量目标", "blocker": "阻塞原因", "evidenceLabel": "凭证名称", "evidenceUrl": "凭证链接",
    "sourceRef": "来源单号", "referenceCode": "参考编号", "url": "链接", "stages": "阶段",
    "targetDays": "目标库存天数", "criticalDays": "低库存预警线", "slowDays": "低周转判定", "stagnantDays": "呆滞判定天数",
    "autoReplenishment": "自动生成补货建议", "inventoryAlert": "库存异常提醒", "allowNegativeInventory": "允许负库存",
    "shopName": "店铺", "platform": "平台", "channel": "渠道", "listingSku": "链接 SKU", "listingUrl": "商品链接",
    "status": "状态", "stageKey": "阶段", "supplementCategories": "补充品类",
}
_STAGES = {"modeling": "建模", "pricing": "分析定价", "image": "图片", "video": "视频", "listing": "上架",
           "stocking": "备货", "review": "上新复盘"}
# What people typed: never rewritten.
_FREE_TEXT = {"标题", "名称", "内容", "工作内容", "说明", "备注", "风险原因", "阻塞原因"}
_LISTS = {"目标店铺", "产品代码", "匹配词", "阶段"}
_KINDS = {
    "dingtalk_calendar_draft": "钉钉日程草稿", "dingtalk_calendar_reschedule_draft": "钉钉日程改期",
    "dingtalk_calendar_cancel_draft": "取消钉钉日程", "dingtalk_todo_draft": "钉钉待办草稿",
    "dingtalk_todo_complete_draft": "完成钉钉待办", "dingtalk_doc_draft": "钉钉文档草稿",
    "dingtalk_sheet_draft": "钉钉在线表格", "dingtalk_aitable_upsert_draft": "钉钉 AI 表格写入",
    "dingtalk_drive_archive_draft": "钉盘文件归档", "dingtalk_reminder_draft": "钉钉提醒草稿",
    "dingtalk_bot_notify_draft": "志高助手机器人通知", "dingtalk_oa_approve_draft": "OA 审批同意",
    "dingtalk_oa_reject_draft": "OA 审批拒绝", "dingtalk_mail_draft": "钉钉发送邮件",
    "system_autoimport_trigger_draft": "重新排队自动导入", "system_space_image_draft": "AI 空间生成图片",
    "system_knowledge_ingest_draft": "产品知识库入库", "system_config_update_draft": "系统配置更新",
    "inventory_plan_action": "库存备货与监控操作", "workflow_operation_action": "运营事务与工作计划",
    "auxiliary_config_action": "系统辅助配置", "jd_promotion_adjustment_draft": "京准通推广调整建议草稿",
    "replenishment_draft": "备货建议草稿", "replenishment_dispatch_draft": "备货分发草稿",
}
_DRAFT_STATUS = {"draft": "待确认", "confirmed": "执行结果待核对", "executed": "已执行", "rejected": "已取消",
                 "failed": "执行失败"}

_FIELD = re.compile(r"^([^：｜（\s]{1,30})：(.*)$")
_WAS = re.compile(r"^(.*?)(（不变）|（原：(.*)）)?$")


def kind_name(kind: str) -> str:
    return _KINDS.get(kind, kind)


def status_name(status: str) -> str:
    return _DRAFT_STATUS.get(status, status)


def paragraphs(message: str) -> str:
    """The last step for a finished message: nothing left for DingTalk to join."""
    return "\n\n".join(line for line in message.split("\n") if line.strip())


def _heading(row) -> tuple[str, str]:
    """A stale-stock warning goes above the title; returns (heading, remaining summary)."""
    first, _, rest = (row.summary or "").partition("\n")
    if first.startswith("⚠️"):
        return f"{first}\n【待确认：{row.title}】", rest
    return f"【待确认：{row.title}】", row.summary


def business_block(row, prefix: str, one_word: bool) -> str:
    """One business draft as it appears at the end of a reply, with how to answer it."""
    code = row.confirm_code
    if one_word:
        how = (f"直接回复「确认」执行，「取消」放弃（也可回复「确认 {code}」「取消 {code}」；"
               "只能由发起人本人回复，15 分钟内有效）。")
    else:
        how = (f"回复「{prefix}确认 {code}」执行，「{prefix}取消 {code}」放弃"
               "（只能由发起人本人回复，15 分钟内有效）。")
    return f"\n\n{chat_lines(chr(10).join(_heading(row)))}\n\n**{how}**"


def chat_lines(text: str) -> str:
    """One paragraph per line, with coded values named."""
    found = []
    for line in text.split("\n"):
        body = line.lstrip(" ")
        if body.strip():
            found.append("　" * ((len(line) - len(body) + 1) // 2) + _reading(body))
    return "\n\n".join(found)


def _reading(line: str) -> str:
    for prefix in ("草稿时：", "现在："):
        if line.startswith(prefix):
            return prefix + _reading(line[len(prefix):])
    field = _FIELD.match(line)
    if field:
        label, value = _KEYS.get(field[1], field[1]), field[2]
        if label in _FREE_TEXT:
            return f"{label}：{value}"
        if label in _LISTS and value.startswith("［") and value.endswith("］"):
            return f"{label}：{_listed(label, value)}"
        if label in _VALUES:
            main, mark, old = _WAS.match(value).groups()
            names = _VALUES[label]
            if old is not None:
                mark = f"（原：{names.get(old, old)}）"
            return f"{label}：{names.get(main, main)}{mark or ''}"
        line = f"{label}：{value}"
    if line.startswith(("新增店铺 ", "店铺 ")):
        line = re.sub(r"(?<=[（；：])(channel|listingSku|listingUrl|status) ", lambda m: _KEYS[m[1]] + " ", line)
        line = re.sub(r"(?<=状态 )[a-z_]+|(?<=→)[a-z_]+", lambda m: _TARGET_STATUS.get(m[0], m[0]), line)
    line = re.sub(r"(?<=｜现状态 )[a-z_]+$", lambda m: _PLAN_STATUS.get(m[0], m[0]), line)
    line = re.sub(r"(?<=备货类型 )[a-z_]+(?=｜|；|$)", lambda m: _PLAN_TYPES.get(m[0], m[0]), line)
    # The inventory writer's own refusals and receipts carry the codes.
    line = re.sub(r"(?<=不能将)[a-z_]+(?=状态的备货计划)|(?<=状态的备货计划更新为)[a-z_]+|(?<=备货计划状态为 )[a-z_]+",
                  lambda m: _PLAN_STATUS.get(m[0], m[0]), line)
    return line


def _listed(label: str, value: str) -> str:
    """A list the summary prints as JSON, read out item by item; left alone if it is not one."""
    try:
        items = json.loads(f"[{value[1:-1]}]")
    except ValueError:
        return value
    if not all(isinstance(item, (str, dict)) for item in items):
        return value
    shown = []
    for item in items:
        if isinstance(item, str):
            shown.append(item)
            continue
        rest = dict(item)
        if label == "目标店铺":
            head = f"{rest.pop('platform', '')}/{rest.pop('shopName', '')}"
        elif label == "阶段":
            stage = str(rest.pop("stageKey", ""))
            head = _STAGES.get(stage, stage)
        else:
            head = str(rest.pop("productCode", ""))
        detail = "；".join(
            f"{_KEYS.get(key, key)} {_VALUES['状态'].get(str(text), text) if key == 'status' else text}"
            for key, text in rest.items() if text not in ("", None))
        shown.append(f"{head}（{detail}）" if detail else head)
    # Decoding brings escaped characters back: keep every item on this one line.
    return "、".join(" ".join(str(item).split()) for item in shown) or "（空）"
