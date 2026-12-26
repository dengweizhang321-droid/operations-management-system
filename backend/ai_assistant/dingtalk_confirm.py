"""Replying 「确认」 or 「取消」 without a code, in a private chat.

One word runs a draft only when nothing about it can be mistaken: it is the only thing waiting,
it changes one thing, the word was typed, and the summary with that offer is the last message the
robot sent this person before they sent it. Anything else needs the confirm code, as before.

The robot also writes to people outside the chat replies (scheduled pushes, bot notices, report
deliveries, needs-human alerts), so each of those is looked up too. When one cannot be read, the
code is required.
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import re

from django.db.models import Q
from django.utils import timezone

from . import action_outcomes, business_actions, dingtalk_display, models as m, replenishment_actions
from .pi_models import PiBusinessAudit
from .policy import AiError
from .project_models import AiConfirmedActionDraft

WORDS = ("确认", "取消")
_SENTENCE_END = "。．.！!～~"  # Not a question mark: 「确认？」 is asking.
# A reply takes longer than this to read and type; it also covers small clock differences.
_READ_MARGIN = timedelta(seconds=2)
_IN_PROGRESS = ("queued", "running", "ready", "sending")
# Past this a send that never reported back is taken to be over.
_IN_FLIGHT = timedelta(minutes=10)
# The alert record is written before its send; dws is given 25 seconds.
_ALERT_SEND = timedelta(seconds=60)
# How far back a message that carried a draft's code is looked for.
_CODE_SEARCH = timedelta(hours=1)
# How long after a draft is closed the word still gets the system's own answer.
_EXPIRED_NOTE = timedelta(minutes=30)
_CLOSED_NOTE = timedelta(minutes=15)

logger = logging.getLogger(__name__)


class Refused(AiError):
    pass


def bare_word(prompt: str) -> str:
    word = re.sub(r"\s+", "", prompt or "").rstrip(_SENTENCE_END)
    return word if word in WORDS else ""


def listable(session, owner_email: str) -> list:
    """This person's live drafts that a reply in this chat could mean, oldest first."""
    group = session.conversation_type == "2"
    rows = AiConfirmedActionDraft.objects.filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
        owner_email=owner_email.lower(), status="draft",
    ).order_by("created_at")
    found = []
    for row in rows:
        here = business_actions.bound_to(row, session.external_conversation_id)
        # A business command is only answered where it was given.
        elsewhere = (row.action_kind in business_actions.BUSINESS_KINDS
                     and row.source_channel == "dingtalk" and not here)
        # A group only gets to see what was asked for in that group.
        if (here if group else not elsewhere):
            found.append(row)
    return found


def code_was_sent(row, statuses: tuple[str, ...] = ("sent",)) -> bool:
    """Whether a reply or scheduled push that went out carried this draft's code."""
    if not row.confirm_code:
        return False
    marker, since = f"确认 {row.confirm_code}", row.created_at - _CODE_SEARCH
    return (m.AiDingTalkReceipt.objects.filter(
        status__in=statuses, updated_at__gte=since, reply__contains=marker).exists()
        or m.AiDingTalkScheduleRun.objects.filter(
            status__in=statuses, created_at__gte=since, content_text__contains=marker).exists())


def _elsewhere(row, web: str, chat_only: str) -> str:
    """没有确认码可用时怎么办：备货提交和后续处理只能在钉钉私聊确认，网页上处理不了。"""
    payload = json.loads(row.payload_json or "{}")
    return chat_only if payload.get("subAction") in replenishment_actions.ACTIONS else web


def _why_not(row, session) -> str:
    """What about the draft itself rules out a one-word reply."""
    if not row.confirm_code and row.action_kind != "browser_action_draft":
        return f"这条草稿的全文钉钉里放不下，没给确认码，{_elsewhere(row, '要到网页上处理', '要重新下指令')}"
    if row.action_kind not in business_actions.BUSINESS_KINDS:
        return "这是审批、发邮件这类非业务动作"
    if row.source_channel != "dingtalk" or not business_actions.bound_to(row, session.external_conversation_id):
        return "这条不是在这个私聊里下达的"
    reason = business_actions.why_code_only(json.loads(row.payload_json or "{}"))
    if reason:
        return reason
    return "摘要开头有提醒（过期库存或刚做过相同操作）" if row.summary.startswith("⚠️") else ""


def offers_one_word(row, session, owner_email: str) -> bool:
    """Whether the summary being written may say 直接回复「确认」."""
    return (session.conversation_type == "1" and not _why_not(row, session)
            and [item.id for item in listable(session, owner_email)] == [row.id])


def refusal(receipt, session, rows: list) -> str:
    """Why this word must not run the draft, or "" when it may."""
    if session.conversation_type != "1":
        return "群聊里要带确认码"
    if receipt.attachments_json != "[]":
        return "语音、引用回复或带附件的消息要带确认码"
    if len(rows) != 1:
        return f"现在有 {len(rows)} 条待确认" if rows else "这条草稿刚刚已经不在待确认里了"
    reason = _why_not(rows[0], session)
    if reason:
        return reason
    chat = m.AiDingTalkReceipt.objects.filter(
        session__sender_id=session.sender_id, session__conversation_type="1",
        session__external_conversation_id=session.external_conversation_id,
    ).exclude(pk=receipt.pk)
    # receipt.created_at is when the person sent the word.
    seen_by = receipt.created_at - _READ_MARGIN
    if chat.filter(Q(status__in=_IN_PROGRESS) | Q(updated_at__gt=seen_by),
                   created_at__lte=receipt.created_at).exists():
        return "你发出这句话时还有指令在处理，或回复刚刚发出"
    offer = dingtalk_display.business_block(rows[0], "", True).strip()
    last = chat.filter(updated_at__lte=seen_by).exclude(status__in=_IN_PROGRESS).order_by("-updated_at").first()
    if last is None or last.status != "sent" or offer not in last.reply:
        if chat.filter(status="sent", updated_at__lte=seen_by, reply__contains=offer).exists():
            return "这条摘要之后我又发过别的消息"
        return "这条草稿的完整摘要和“直接回复确认”的提示没有成功发到这里"
    return _said_since(session, last.updated_at - _READ_MARGIN)


def _pushed_since(session, moment) -> bool:
    """Scheduled pushes to this person."""
    return m.AiDingTalkScheduleRun.objects.filter(
        Q(completed_at__gt=moment) | Q(delivery_status="running"),
        schedule__sender_id=session.sender_id,
    ).exclude(schedule__target_type="group").exclude(status="denied").exists()


def _notified_since(session, moment) -> bool:
    """Bot notices to this person, whoever confirmed them: sent, failed, uncertain or still going."""
    rows = AiConfirmedActionDraft.objects.filter(
        Q(updated_at__gt=moment) | Q(status="confirmed", confirmed_at__gt=timezone.now() - _IN_FLIGHT),
        action_kind="dingtalk_bot_notify_draft", confirmed_at__isnull=False,
    )
    for row in rows:
        payload = json.loads(row.payload_json)
        if payload["targetKind"] == "staff" and payload["targetId"].strip() == session.sender_id:
            return True
    return False


def _reported_since(session, moment) -> bool:
    """Reports this person had delivered from the web. A private one only goes to its requester."""
    audits = PiBusinessAudit.objects.filter(
        event_type__startswith="report_delivery_", action__owner_email=session.owner_email.lower())
    if audits.filter(created_at__gt=moment).exists():
        return True
    # Dispatched with no receipt yet: the upload may still be on its way.
    recent = audits.filter(created_at__gt=timezone.now() - _IN_FLIGHT)
    return any(
        recent.filter(event_type=f"report_delivery_{part}_dispatch").exclude(
            action_id__in=audits.filter(event_type=f"report_delivery_{part}_receipt").values("action_id"),
        ).exists()
        for part in ("body", "attachment")
    )


def _alerted_since(session, moment) -> bool:
    """tools/needs-human-alert-mac.mjs keeps one file per alert it sends, beside the runtime."""
    base = os.getenv("TERUISI_MAC_SUPPORT_DIR", "").strip() or Path.home() / "Library/Application Support/TeruisiMac"
    if not Path(base).is_dir():
        raise FileNotFoundError("support directory")
    after = (moment - _ALERT_SEND).timestamp()
    try:
        with os.scandir(Path(base) / "needs-human-alert") as entries:
            return any(entry.name.endswith(".json") and entry.stat().st_mtime > after for entry in entries)
    except FileNotFoundError:
        return False  # No alert has ever been sent from this machine.


def _said_since(session, moment) -> str:
    """Why the summary may no longer be the last thing the robot said to this person, or ""."""
    try:
        for kind, said in (("定时消息", _pushed_since), ("通知", _notified_since),
                           ("报告", _reported_since), ("人工处理提醒", _alerted_since)):
            if said(session, moment):
                return f"这条摘要之后我又发过{kind}"
    except Exception as error:
        logger.warning("dingtalk_quick_confirm_lookup_failed error=%s", type(error).__name__)
        return "暂时查不到这条摘要之后我有没有发过别的消息"
    return ""


def closed_note(word: str, session, owner_email: str) -> str:
    """Nothing is waiting: what became of the draft the word was probably meant for, or "".

    Said by the system, so the model can never answer as if something had just run."""
    now = timezone.now()
    group = session.conversation_type == "2"
    latest = None
    for row in AiConfirmedActionDraft.objects.filter(
        Q(updated_at__gt=now - _CLOSED_NOTE) | Q(expires_at__gt=now - _EXPIRED_NOTE),
        owner_email=owner_email.lower(), source_channel="dingtalk",
    ):
        here = business_actions.bound_to(row, session.external_conversation_id)
        if not here and (group or row.action_kind in business_actions.BUSINESS_KINDS):
            continue
        if row.confirmed_at:
            moment, state = row.confirmed_at, "handled" if row.confirmed_at > now - _CLOSED_NOTE else ""
        elif row.expires_at and row.expires_at <= now:
            moment, state = row.expires_at, "expired" if row.expires_at > now - _EXPIRED_NOTE else ""
        else:
            moment, state = row.updated_at, "dropped" if row.status == "rejected" else ""
        if state and (latest is None or moment > latest[0]):
            latest = (moment, state, row)
    if latest is None:
        return ""
    _, state, row = latest
    verb = "执行" if word == "确认" else "取消"
    if state == "handled" and action_outcomes.stored_outcome(row) == "unknown":
        # It may well have run: never called a failure, or it gets ordered twice.
        prefix = "@志高助手 " if group else ""
        # Only an action whose writer keeps receipts can be looked up.
        lookup = (f"回复「{prefix}确认 {row.confirm_code}」可以查询结果。"
                  if row.confirm_code and action_outcomes.can_look_up(row) else "")
        return f"⚠️ 上一条「{row.title}」的结果还不确定，请先核对，不要重做；{lookup}".rstrip("；")
    if state == "handled":
        missed = action_outcomes.row_shortfall(row)
        state = f"部分完成，{missed}" if missed else dingtalk_display.status_name(row.status)
        return (f"⚠️ 这次没有{verb}：上一条「{row.title}」刚才已经确认过了"
                f"（状态：{state}），不会再处理一次。")
    if state == "expired":
        return f"⚠️ 这次没有{verb}：上一条「{row.title}」已过期，没有执行。需要的话请重新下指令。"
    icon = "⚠️" if word == "确认" else "📌"
    return f"{icon} 这次没有{verb}：上一条「{row.title}」已经取消或作废，没有执行。需要的话请重新下指令。"


def refusal_reply(word: str, reason: str, rows: list, prefix: str) -> str:
    # The mark is given here: a headline without one gets a tick for words like 「成功」.
    lines = [f"⚠️ 这次没有{'执行' if word == '确认' else '取消'}：{reason}。"]
    if rows:
        lines.append("待确认的有：")
        answerable = False
        for row in rows:
            if row.action_kind == "browser_action_draft":
                how = "只能在网页上确认"
            elif code_was_sent(row):
                how, answerable = f"确认码 {row.confirm_code}", True
            elif row.confirm_code:
                how = f"确认码没有成功发到钉钉，{_elsewhere(row, '请到网页看完全文再确认', '请重新下指令')}"
            else:
                how = f"没给确认码，{_elsewhere(row, '请到网页看完全文再确认', '请重新下指令')}"
            lines.append(f"- {row.title}（{how}）")
        if answerable:
            lines.append(f"回复「{prefix}确认 XXXX」执行，「{prefix}取消 XXXX」放弃。")
    return "\n".join(lines)
