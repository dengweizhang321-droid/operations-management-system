"""What a confirm card says will happen, written by the server from the stored payload.

Mail, approvals, bot messages, cancelled events and system switches used to show
only the model's title, so the person confirming could not see the recipient,
the approval or the switch.
"""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any
from zoneinfo import ZoneInfo

from . import dws_bridge, models as m
from .business_actions import _clean
from .policy import AiError, canonical

OA_KINDS = frozenset({"dingtalk_oa_approve_draft", "dingtalk_oa_reject_draft"})
# Writing these cards reads DingTalk first, so no write lock may be held around it.
READING_KINDS = OA_KINDS | {
    "dingtalk_calendar_cancel_draft", "dingtalk_calendar_reschedule_draft", "dingtalk_todo_complete_draft",
}
CARD_KINDS = READING_KINDS | {
    "dingtalk_mail_draft", "dingtalk_bot_notify_draft", "system_config_update_draft", "dingtalk_drive_archive_draft",
}

_ADDRESSES = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+(?:\s*[,;，；]\s*[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)*")


def _title(words: str) -> str:
    return words if len(words) <= 80 else f"{words[:79]}…"


def _addresses(value: str) -> str:
    """Real addresses are shown as they are; anything else is made harmless."""
    return value.strip() if _ADDRESSES.fullmatch(value.strip()) else _clean(value)


def _level(node: Any, *keys: str) -> dict:
    """The shallowest object holding any of these keys: the thing asked for, not what hangs under it."""
    queue = [node]
    while queue:
        current = queue.pop(0)
        if isinstance(current, dict):
            if any(key in current for key in keys):
                return current
            queue.extend(current.values())
        elif isinstance(current, list):
            queue.extend(current)
    return {}


def _find(node: Any, *keys: str) -> Any:
    """The first non-empty value under any of these keys, shallowest first."""
    queue = [node]
    while queue:
        current = queue.pop(0)
        if isinstance(current, dict):
            for key in keys:
                if current.get(key) not in (None, "", [], {}):
                    return current[key]
            queue.extend(current.values())
        elif isinstance(current, list):
            queue.extend(current)
    return None


def _read(command: str, params: dict[str, Any], principal, what: str) -> Any:
    try:
        result = dws_bridge.call_readonly(command, params, principal).get("result")
    except AiError as error:
        raise AiError(f"读不到{what}，没有生成草稿：{error}", "card_source_unavailable", 409) from error
    refused = dws_bridge.refusal_in(result)
    if refused is not None:
        raise AiError(f"读不到{what}，没有生成草稿：钉钉返回没有成功{'：' + refused if refused else ''}",
                      "card_source_unavailable", 409)
    if dws_bridge.unreadable(result):
        raise AiError(f"读不到{what}，没有生成草稿：钉钉返回的内容看不懂。", "card_source_unavailable", 409)
    body = result.get("result", result.get("data", result)) if isinstance(result, dict) else result
    if not body:
        raise AiError(f"钉钉里查不到{what}，没有生成草稿。请先核对 ID。", "card_source_unavailable", 409)
    return result


def _time(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("dateTime") or value.get("date") or ""
    if isinstance(value, int) and value > 10**11:
        value = datetime.fromtimestamp(value / 1000, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    return _clean(str(value or "（未读到）"))


def _mail(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    content = payload["content"]
    return f"发送邮件给 {_addresses(payload['to'])}", [
        "确认后立即用钉钉邮箱发出，发出后收不回。",
        f"收件人：{_addresses(payload['to'])}",
        f"抄送：{_addresses(payload['cc']) if payload.get('cc') else '（无）'}",
        f"主题：{_clean(payload['subject'])}",
        f"正文（全文共 {len(content)} 字）：{_clean(content)}",
    ]


# Approval instances and their tasks that take no further decision.
_OVER = frozenset({"COMPLETED", "TERMINATED", "CANCELED", "CANCELLED", "FINISHED"})


def _approval(action_kind: str, payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    verb = "同意" if action_kind == "dingtalk_oa_approve_draft" else "拒绝"
    found = _read("oa.detail", {"instanceId": payload["instanceId"]}, principal, "这张审批单")
    name = _find(found, "title", "processInstanceTitle")
    lines = [f"确认后立即{verb}这张审批单，不能撤回。"]
    form = _find(found, "formComponentValues", "formValueVOS", "formValues")
    fields = [item for item in form if isinstance(item, dict)] if isinstance(form, list) else []
    if name:
        lines.append(f"审批单：{_clean(str(name))}")
        starter = _find(found, "originatorUserName", "originatorName", "originatorUserId")
        if starter:
            lines.append(f"发起人：{_clean(str(starter))}")
        for item in fields:
            value = item.get("value")
            if value in (None, "", "null"):
                continue
            label = _clean(str(item.get("name") or item.get("label") or "字段"))
            lines.append(f"  {label}：{_clean(value if isinstance(value, str) else canonical(value))}")
    if not name or not fields:
        # An unrecognised shape is shown as read: never an approval nobody can identify.
        lines.append(f"钉钉返回的内容：{_clean(canonical(found))[:1500]}")
    lines += [f"审批实例 ID：{_clean(payload['instanceId'])}", f"任务 ID：{_clean(payload['taskId'])}",
              f"审批意见：{_clean(payload.get('remark') or '') or '（空）'}"]
    instance = _level(found, "formComponentValues", "formValueVOS", "formValues", "tasks")
    state = str(instance.get("status") or "").upper()
    warnings = []
    if state:
        lines.append(f"当前状态：{_clean(state)}")
    if state in _OVER:
        warnings.append(f"⚠️ 这张审批单现在的状态是 {_clean(state)}，可能已经处理完了。")
    listed = instance.get("tasks")
    tasks = {str(item.get("taskId") or item.get("id") or ""): item
             for item in (listed if isinstance(listed, list) else []) if isinstance(item, dict)}
    tasks.pop("", None)
    if tasks:
        task = tasks.get(payload["taskId"])
        if task is None:
            warnings.append("⚠️ 任务 ID 不在这张审批单里，请先核对。")
        elif str(task.get("status") or "").upper() in _OVER:
            warnings.append(f"⚠️ 这个任务现在的状态是 {_clean(str(task['status']).upper())}，可能已经处理过了。")
    return f"{verb}审批：{_clean(str(name or payload['instanceId']))}", warnings + lines


def _bot(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    from . import action_drafts
    target = payload["targetId"]
    try:
        config = action_drafts._default_dingtalk_config_reader()()
    except (AiError, OSError, ValueError):
        config = {}
    if payload["targetKind"] == "group":
        name = next((g.get("name") for g in config.get("groups") or [] if g.get("id") == target), "")
        who = f"群「{_clean(name)}」" if name else "一个系统里查不到名称的群（确认时会被拒绝）"
    else:
        email = next((b.get("ownerEmail") for b in config.get("bindings") or [] if b.get("senderId") == target), "")
        name = ""
        if email:
            from access_control.models import AppUser
            user = AppUser.objects.filter(email=email).first()
            name = (user.display_name if user else "") or email
        who = f"个人「{_clean(name)}」" if name else "一个系统里查不到是谁的钉钉账号"
    content = payload["content"]
    return f"机器人通知发给{who}", [
        "确认后由企业机器人立即发出。",
        f"发给：{who}（ID：{_clean(target)}）",
        *([] if name else ["请先核对这个 ID 是否就是要通知的人或群。"]),
        f"消息（全文共 {len(content)} 字）：{_clean(content)}",
    ]


def _recurrence_note(found: Any) -> str:
    """A recurring event's id stands for the series, so the card must say what may be affected."""
    if _find(found, "recurrence"):
        return "⚠️ 这是重复日程，会影响整个系列。"
    if _find(found, "seriesMasterId"):
        return "⚠️ 这是重复日程中的一次。"
    return "没有读到重复规则；如果它是重复日程，可能影响整个系列。"


def _event(payload: dict[str, Any], principal) -> tuple[str, str, list[str]]:
    """Name (or the raw answer when it has none), the recurrence note, and lines describing it now."""
    found = _read("calendar.get", {"eventId": payload["eventId"]}, principal, "这个日程")
    note = _recurrence_note(found)
    # Only the event's own name: an attendee also has a "title", their job.
    event = _level(found, "start", "startTime", "eventId")
    name = event.get("summary") or event.get("title")
    if not name:
        return "", note, [f"钉钉返回的内容：{_clean(canonical(found))[:1500]}"]
    people = _find(found, "attendees", "participants")
    names = [str(p.get("displayName") or p.get("name") or "") for p in people if isinstance(p, dict)] \
        if isinstance(people, list) else []
    when = f"{_time(_find(found, 'start', 'startTime'))} 至 {_time(_find(found, 'end', 'endTime'))}"
    return str(name), note, [
        f"日程：{_clean(str(name))}",
        f"原时间：{when}",
        f"参与人：{_clean('、'.join(n for n in names if n)) or '（未读到）'}",
    ]


def _cancel(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    name, note, lines = _event(payload, principal)
    return f"取消日程：{_clean(name or payload['eventId'])}", [
        note, "确认后取消这个日程。", *lines, f"日程 ID：{_clean(payload['eventId'])}"]


def _reschedule(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    name, note, lines = _event(payload, principal)
    return f"改期日程：{_clean(name or payload['eventId'])}", [
        note, "确认后把这个日程改到新时间。", *lines,
        f"改为：{_time(payload['start'])} 至 {_time(payload['end'])}",
        f"日程 ID：{_clean(payload['eventId'])}"]


def _complete_todo(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    found = _read("todo.get", {"taskId": payload["taskId"]}, principal, "这条待办")
    name = _find(found, "subject", "title")
    lines = ["确认后把这条待办标记为已完成。"]
    if name:
        lines.append(f"待办：{_clean(str(name))}")
        due = _find(found, "dueTime", "dueDate", "due")
        lines.append(f"截止时间：{_time(due) if due else '（未设置或未读到）'}")
    else:
        lines.append(f"钉钉返回的内容：{_clean(canonical(found))[:1500]}")
    lines.append(f"待办 ID：{_clean(payload['taskId'])}")
    return f"完成待办：{_clean(str(name or payload['taskId']))}", lines


def _switch(value: object) -> str:
    return "开启" if value else "关闭"


def _config(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    target = payload["target"]
    if target == "dingtalk_colleagues":
        row = m.AiDingTalkSettings.objects.filter(pk=1).first()
        if row is None:
            raise AiError("钉钉设置尚未初始化", "not_configured", 409)
        new = payload["allowAllColleagues"]
        return f"系统开关：{_switch(new)}全体同事问答", [
            "开关：钉钉机器人是否回答全体同事（没有绑定账号的同事只能问公开产品知识）",
            f"现在：{_switch(row.allow_all_colleagues)} → 确认后：{_switch(new)}",
        ]
    if target == "dingtalk_schedule":
        row = m.AiDingTalkSchedule.objects.filter(id=payload["scheduleId"]).first()
        if row is None:
            raise AiError("指定的钉钉定时任务不存在", "not_found", 404)
        new = payload["enabled"]
        return f"系统开关：{_switch(new)}定时任务「{_clean(row.name)}」", [
            f"开关：钉钉定时任务「{_clean(row.name)}」",
            f"现在：{_switch(row.enabled)} → 确认后：{_switch(new)}",
        ]
    if target == "default_model":
        row = m.AiModels.objects.filter(id=payload["modelId"]).first()
        if row is None:
            raise AiError("指定的模型不存在", "not_found", 404)
        current = m.AiModels.objects.filter(is_default_text_model=1).first()
        return f"默认对话模型改为「{_clean(row.name)}」", [
            "开关：系统默认对话模型（影响之后的 AI 对话）",
            f"现在：{_clean(current.name) if current else '（未设置）'} → 确认后：{_clean(row.name)}",
        ]
    kind = "备货计划备注" if target == "replenishment_plan_note" else "细分类目映射备注"
    return f"记录一条{kind}", [
        "只在这张草稿的回执里记下备注，不修改任何数据、开关或备货计划。",
        f"备注：{_clean(str(payload.get('note') or '')) or '（空）'}",
    ]


def _archive(payload: dict[str, Any], principal) -> tuple[str, list[str]]:
    from . import action_drafts
    meta, _raw = action_drafts.load_generated_file(payload["generatedFileId"], principal)
    name = _clean(meta["fileName"])
    return f"归档到钉盘：{name}", [
        "确认后把这个文件上传到钉盘；不确认就不写入钉盘。",
        f"文件：{name}（{max(1, round(meta['sizeBytes'] / 1024))} KB）",
        f"钉盘目录：{_clean(payload['folderName'])}",
    ]


def describe(action_kind: str, payload: dict[str, Any], principal) -> tuple[str, str]:
    """(title, summary) of what confirming this payload will do."""
    if action_kind in OA_KINDS:
        title, lines = _approval(action_kind, payload, principal)
    else:
        title, lines = {
            "dingtalk_mail_draft": _mail,
            "dingtalk_bot_notify_draft": _bot,
            "dingtalk_calendar_cancel_draft": _cancel,
            "dingtalk_calendar_reschedule_draft": _reschedule,
            "dingtalk_todo_complete_draft": _complete_todo,
            "system_config_update_draft": _config,
            "dingtalk_drive_archive_draft": _archive,
        }[action_kind](payload, principal)
    return _title(title), "\n".join(lines)


def check_switch(payload: dict[str, Any]) -> None:
    """A switch takes a real true/false: bool("false") would turn it on, a missing value off."""
    target = payload["target"]
    key = {"dingtalk_colleagues": "allowAllColleagues", "dingtalk_schedule": "enabled"}.get(target)
    if key and type(payload.get(key)) is not bool:
        raise AiError(f"系统开关草稿的 {key} 必须是 true 或 false", "invalid_request", 400)
    needed = {"dingtalk_schedule": "scheduleId", "default_model": "modelId"}.get(target)
    if needed and not str(payload.get(needed) or "").strip():
        raise AiError(f"系统开关草稿缺少 {needed}", "invalid_request", 400)
