"""定时任务模式 ``shop_followup``：交运营事务做检查，新问题时让 AI 补两三句话，发出后回执。

取数、判定、记账都在 ``workflow``。模型只看到“哪一项上升或下降”，看不到任何数字；返回内容
任何一条不合规就整段换成固定模板。没有要发的内容时不调用模型。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from . import chat, dingtalk, models as m, system_actions, transport
from .policy import AiError

logger = logging.getLogger(__name__)

MODE = "shop_followup"
SHANGHAI = ZoneInfo("Asia/Shanghai")
SUMMARY_SLOT = "{{小结}}"
SUMMARY_SECONDS = 90
CHECK_TIMEOUT = 120
BANNED_WORDS = ("导致", "造成", "因为", "由于", "所以", "原因是", "说明了", "必然", "肯定")
DOWN_WORDS, UP_WORDS = ("少", "降", "跌", "低"), ("多", "升", "涨", "高")
# 与 schedule_monitor.render 一致：禁止数字（含中文数字表达）、链接和提及。
NUMBER_OR_LINK_RE = re.compile(
    r"[0-9０-９]|https?://|www\.|@|[<>]|百分之|千分之|半(?:数|台|件|个|天|日|周|月|年)|"
    r"[零〇一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟]{2,}|"
    r"[零〇一二三四五六七八九十两](?:台|件|个|天|日|周|月|年|元|分|成|倍|%|％)|点[零〇一二三四五六七八九]", re.I)
SYSTEM_PROMPT = (
    "facts 里是系统已经算好的几项指标和它们比上一周期的方向（up 上升、down 下降、flat 持平）。"
    "请挑最值得先看的几项写两到四句中文，每句只说一项、不超过 60 字。"
    "不得出现任何数字，不得推断因果（不要用导致、造成、因为、由于、所以、原因是、说明了、必然、肯定）。"
    "只输出 JSON，不要代码块："
    '{"digest": 原样抄 facts 的 digest, "points": [{"factId": facts 里的编号, "trend": 该项的方向, "text": 一句话}]}'
)


def render_summary(narration: dict, reply: str) -> str:
    """The joined sentences, or "" when the reply breaks any rule."""
    try:
        parsed = json.loads(reply)
    except (ValueError, TypeError):
        return ""
    if not isinstance(parsed, dict) or set(parsed) != {"digest", "points"} or parsed["digest"] != narration["digest"]:
        return ""
    points = parsed["points"]
    facts = {item["factId"]: item for item in narration["facts"]}
    if not isinstance(points, list) or not 2 <= len(points) <= 4:
        return ""
    used, sentences = set(), []
    for point in points:
        if not isinstance(point, dict) or set(point) != {"factId", "trend", "text"}:
            return ""
        fact, sentence = facts.get(point["factId"]), point["text"]
        if (not fact or point["factId"] in used or fact["state"] != "ok" or point["trend"] != fact["trend"]
                or not isinstance(sentence, str)):
            return ""
        sentence = sentence.strip()
        if not sentence or len(sentence) > 60 or NUMBER_OR_LINK_RE.search(sentence):
            return ""
        if any(word in sentence for word in BANNED_WORDS):
            return ""
        # “差不多、最多、最少”不是在说方向。
        wording = re.sub(r"差不多|最多|最少", "", sentence)
        if any(word in wording for word in DOWN_WORDS) and fact["trend"] != "down":
            return ""
        if any(word in wording for word in UP_WORDS) and fact["trend"] != "up":
            return ""
        used.add(point["factId"])
        sentences.append(sentence if sentence.endswith(("。", "！", "？")) else sentence + "。")
    return "".join(sentences)


def narrate(row, run, principal, channel_guard, session, narration: dict) -> str:
    try:
        with transport.request_budget(SUMMARY_SECONDS):
            answer = chat.answer(
                {"clientRequestId": "ding-scheduled-" + run.id, "message": "请按要求概括这次的指标方向。",
                 "modelId": row.model_id or None, "conversationId": session.conversation_id,
                 "workspaceModule": "ai", "title": "志高助手 · 单店异常跟进"},
                principal, run.id, dingtalk_session=session, channel_guard=channel_guard,
                channel_time=run.scheduled_at, is_scheduled=True,
                scheduled_analysis={"facts": narration, "systemPrompt": SYSTEM_PROMPT})
        return render_summary(narration, answer.get("reply") or "")
    except Exception:
        logger.warning("shop followup summary unavailable; using the template", exc_info=True)
        return ""


def _deliveries(run) -> list[dict]:
    """What the schedule table finally recorded for recent runs of this mode."""
    rows = m.AiDingTalkScheduleRun.objects.filter(
        schedule__execution_mode=MODE, scheduled_at__gte=timezone.now() - timedelta(days=8),
        status__in=("sent", "failed", "denied", "unknown"),
    ).exclude(pk=run.id).order_by("-scheduled_at").values_list("id", "status")[:200]
    return [{"runId": run_id, "status": status} for run_id, status in rows]


def _post(path: str, body: dict, principal, request_id: str) -> dict:
    return system_actions._signed_post_json(
        system_actions._workflow_writer_base(), path, body, principal, request_id=request_id,
        timeout=CHECK_TIMEOUT, error_code="shop_followup_failed", service_label="运营事务写入服务")


def run_schedule(row, run, principal, channel_guard, session):
    """Return ``(no_op_code, facts, content, attachment, extra_meta)`` like other deterministic modes."""
    scheduled = run.scheduled_at.astimezone(SHANGHAI)
    result = _post("/api/workflow/shop-followup/check",
                   {"runId": run.id, "scheduledAt": scheduled.isoformat(), "deliveries": _deliveries(run)},
                   principal, f"shop-followup-check-{run.id}")
    channel_guard()
    facts = {"mode": MODE, "scheduledAt": scheduled.isoformat(), "noticeCount": result.get("noticeCount"),
             "stores": result.get("stores")}
    if not result.get("noticeCount"):
        return "schedule_no_alerts", facts, "", None, {}
    message, receipt = result["text"], {"runId": run.id, "summary": None}
    extra = {"postDeliveryCommit": (MODE, receipt)}
    if SUMMARY_SLOT in message:
        narration = result.get("narration")
        summary = narrate(row, run, principal, channel_guard, session, narration) if narration else ""
        # 模型调用失败后任务可能已停、群可能已撤，先复核再决定是否照发。
        channel_guard()
        facts["aiSummary"] = bool(summary)
        line = f"小结（AI 写）：{summary}" if summary else f"小结：{result['fallbackSummary']}"
        if summary and result.get("summaryIssueId"):
            # 发出去之后随回执存到那条问题上，页面展开时能看到同一段话。
            receipt["summary"] = {"issueId": result["summaryIssueId"], "text": summary[:400]}
        message = message.replace(SUMMARY_SLOT, line)
        extra["analysisStage"] = ("succeeded", "") if summary else ("not_required", "ai_unavailable_template")
    return None, facts, dingtalk.plain_reply(message, truncate=True), None, extra


def settle(receipt: dict, principal) -> None:
    """Called only after the channel accepted the message; the next run reconciles if this fails."""
    run_id = receipt["runId"]
    try:
        _post("/api/workflow/shop-followup/settle", {**receipt, "outcome": "sent"}, principal,
              f"shop-followup-settle-{run_id}")
    except AiError:
        logger.warning("shop followup settle failed; the next run reconciles", exc_info=True)
