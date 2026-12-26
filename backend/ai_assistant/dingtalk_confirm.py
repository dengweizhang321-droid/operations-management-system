"""Replying 「确认」 or 「取消」 without a code, in a private chat.

One word runs a draft only when nothing about it can be mistaken: it is the only thing waiting,
it changes one thing, the word was typed, and the summary with that offer is the last message the
robot sent this person before they sent it. Anything else needs the confirm code, as before.
"""
from __future__ import annotations

from datetime import timedelta
import json
import re

from django.db.models import Q
from django.utils import timezone

from . import business_actions, dingtalk_display, models as m
from .policy import AiError
from .project_models import AiConfirmedActionDraft

WORDS = ("确认", "取消")
_SENTENCE_END = "。．.！!～~"  # Not a question mark: 「确认？」 is asking.
# A reply takes longer than this to read and type; it also covers small clock differences.
_READ_MARGIN = timedelta(seconds=2)
_IN_PROGRESS = ("queued", "running", "ready", "sending")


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


def _why_not(row, session) -> str:
    """What about the draft itself rules out a one-word reply."""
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
    pushed = m.AiDingTalkScheduleRun.objects.filter(
        Q(completed_at__gt=last.updated_at) | Q(delivery_status="running"),
        schedule__sender_id=session.sender_id,
    ).exclude(schedule__target_type="group").exclude(status="denied")
    return "这条摘要之后我又发过定时消息" if pushed.exists() else ""


def refusal_reply(word: str, reason: str, rows: list, prefix: str) -> str:
    lines = [f"这次没有{'执行' if word == '确认' else '取消'}：{reason}。"]
    if rows:
        lines.append("待确认的有：")
        for row in rows:
            web_only = "，只能在网页上确认" if row.action_kind == "browser_action_draft" else ""
            lines.append(f"- {row.title}（确认码 {row.confirm_code}{web_only}）")
        lines.append(f"回复「{prefix}确认 XXXX」执行，「{prefix}取消 XXXX」放弃。")
    return "\n".join(lines)
