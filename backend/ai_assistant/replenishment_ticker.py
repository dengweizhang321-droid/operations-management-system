"""定时进程里敲库存写入服务的那一下。

定时进程用的是 AI 库角色，写不了库存表；实际的读写、同步和发群都在库存写入服务里做。
功能开关关着时一次请求都不发。
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import time

from django.db import close_old_connections

from inventory.replenishment_table import switches
from sales.auth import Principal
from teruisi_backend.automation_drain import AdmissionClosed, protected_activity

from .replenishment_actions import PATH, queue_notice
from .system_actions import _inventory_writer_base, _signed_request_json


SYSTEM = Principal("ai-scheduler@teruisi.internal", "AI scheduler", "operator", None)
IDLE_SECONDS = 60
# 一步里最慢的是出图加两次上传；超过这个时间对方仍在做，靠它自己的租约防重。
CALL_TIMEOUT = 300
logger = logging.getLogger(__name__)


def _deliver(post: Callable[..., dict], notices: list, config_reader: Callable[[], dict]) -> None:
    """把结果排进发给确认人的队列；排进去了才回执，没排进去下次再来。"""
    config = config_reader()
    for notice in notices:
        if queue_notice(notice, config):
            post("POST", _inventory_writer_base(), PATH, SYSTEM,
                 payload={"action": "ack", "submissionId": notice["submissionId"], "seq": notice["seq"]},
                 timeout=30, error_code="replenishment_tick_failed", service_label="库存写入服务")


def tick_once(post: Callable[..., dict] = _signed_request_json,
              config_reader: Callable[[], dict] | None = None) -> float:
    """返回几秒后再来。任何失败都只记日志：下一次会从库里的状态接着走。"""
    try:
        if not switches()["enabled"]:
            return IDLE_SECONDS
        with protected_activity(background=True):  # 发布时等这一下做完
            result = post(
                "POST", _inventory_writer_base(), PATH, SYSTEM, payload={"action": "tick"},
                timeout=CALL_TIMEOUT, error_code="replenishment_tick_failed", service_label="库存写入服务",
            )
            if config_reader is not None and result.get("notices"):
                _deliver(post, result["notices"], config_reader)
        return max(1.0, min(float(result.get("retryAfter", IDLE_SECONDS)), IDLE_SECONDS))
    except AdmissionClosed:
        return IDLE_SECONDS
    except Exception:
        logger.warning("replenishment_tick_failed", exc_info=True)
        return IDLE_SECONDS


def run_forever(config_reader: Callable[[], dict] | None = None,
                sleep: Callable[[float], None] = time.sleep) -> None:
    while True:
        close_old_connections()  # 这个线程自己的数据库连接
        sleep(tick_once(config_reader=config_reader))
