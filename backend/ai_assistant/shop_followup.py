"""定时任务模式 ``shop_followup``：交运营事务做检查，新问题时让 AI 补两三句话，发出后回执。

取数、判定、记账都在 ``workflow``。模型只看到“哪一项上升或下降”，看不到任何数字；返回内容
任何一条不合规就整段换成固定模板。没有要发的内容时不调用模型。
"""
from __future__ import annotations

import json
import logging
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
# 方向说反了会直接误导人，黑名单堵不全：AI 只能从下面的固定句子里挑，改一个字都用模板。
PHRASES = {
    "visitors": {"down": ("访客下降了", "访客比上周少"), "up": ("访客上升了", "访客比上周多"),
                 "flat": ("访客和上周差不多", "访客基本持平")},
    "conversion": {"down": ("转化率下降了", "转化率比上周低"), "up": ("转化率上升了", "转化率比上周高"),
                   "flat": ("转化率和上周差不多", "转化率基本持平")},
    "promotion": {"down": ("推广花费下降了", "推广花费比上周少"), "up": ("推广花费上升了", "推广花费比上周多"),
                  "flat": ("推广花费和上周差不多", "推广花费基本持平")},
    "products": {"down": ("有商品比上周少卖",), "flat": ("没有商品比上周少卖",)},
}
ADVICE = {"visitors": "先看流量入口", "conversion": "先看详情页和价格", "promotion": "先看推广计划",
          "products": "先看下面的商品"}
FLAT_ADVICE = "暂时不用优先看"
SYSTEM_PROMPT = (
    "facts 里是系统已经算好的几项指标和它们比上一周期的方向（up 上升、down 下降、flat 持平）。"
    "请挑最值得先看的两到四项，每项一句。每项的 options 是这一项允许的全部句子，"
    "text 必须原样照抄其中一句，不得改字、增减或自己写。"
    "只输出 JSON，不要代码块："
    '{"digest": 原样抄 facts 的 digest, "points": [{"factId": facts 里的编号, "trend": 该项的方向, "text": 一句话}]}'
)


def options(fact: dict) -> list[str]:
    heads = PHRASES.get(fact["factId"], {}).get(fact["trend"], ())
    if not heads:
        return []
    tail = FLAT_ADVICE if fact["trend"] == "flat" else ADVICE[fact["factId"]]
    return [*heads, *(f"{head}，{tail}" for head in heads)]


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
        sentence = sentence.strip().removesuffix("。")
        if sentence not in options(fact):
            return ""
        used.add(point["factId"])
        sentences.append(sentence + "。")
    return "".join(sentences)


def narrate(row, run, principal, channel_guard, session, narration: dict) -> str:
    facts = {**narration, "facts": [{**fact, "options": options(fact)} for fact in narration["facts"]]}
    try:
        with transport.request_budget(SUMMARY_SECONDS):
            answer = chat.answer(
                {"clientRequestId": "ding-scheduled-" + run.id, "message": "请按要求概括这次的指标方向。",
                 "modelId": row.model_id or None, "conversationId": session.conversation_id,
                 "workspaceModule": "ai", "title": "志高助手 · 单店异常跟进"},
                principal, run.id, dingtalk_session=session, channel_guard=channel_guard,
                channel_time=run.scheduled_at, is_scheduled=True,
                scheduled_analysis={"facts": facts, "systemPrompt": SYSTEM_PROMPT})
        return render_summary(narration, answer.get("reply") or "")
    except Exception:
        logger.warning("shop followup summary unavailable; using the template", exc_info=True)
        return ""


def _deliveries(run) -> list[dict]:
    """What the schedule table finally recorded for recent runs of this mode."""
    rows = m.AiDingTalkScheduleRun.objects.filter(
        schedule__execution_mode=MODE, scheduled_at__gte=timezone.now() - timedelta(days=8),
        status__in=("sent", "failed", "denied", "unknown"),
    ).exclude(pk=run.id).order_by("-scheduled_at").values_list("id", "status", "delivery_status")[:200]
    # 进程在取数或写小结时中断，执行记“结果不明”，但投递还没开始，肯定没发出。
    return [{"runId": run_id, "status": "failed" if (status, delivery) == ("unknown", "not_required") else status}
            for run_id, status, delivery in rows]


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
