"""定时任务模式 ``shop_followup``：交运营事务做检查，有要说的就发，发出后回执。

取数、判定、记账和消息文字都在 ``workflow``，不调用模型。
"""
from __future__ import annotations

import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from . import dingtalk, models as m, system_actions
from .policy import AiError

logger = logging.getLogger(__name__)

MODE = "shop_followup"
SHANGHAI = ZoneInfo("Asia/Shanghai")
CHECK_TIMEOUT = 120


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
    extra = {"postDeliveryCommit": (MODE, {"runId": run.id})}
    return None, facts, dingtalk.plain_reply(result["text"], truncate=False), None, extra


def settle(receipt: dict, principal) -> None:
    """Called only after the channel accepted the message; the next run reconciles if this fails."""
    run_id = receipt["runId"]
    try:
        _post("/api/workflow/shop-followup/settle", {**receipt, "outcome": "sent"}, principal,
              f"shop-followup-settle-{run_id}")
    except AiError:
        logger.warning("shop followup settle failed; the next run reconciles", exc_info=True)
