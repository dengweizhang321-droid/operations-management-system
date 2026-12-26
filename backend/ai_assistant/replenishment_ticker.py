"""定时进程里敲库存写入服务的那一下。

定时进程用的是 AI 库角色，写不了库存表；实际的读写、同步和发群都在库存写入服务里做。
功能开关关着时一次请求都不发。
"""
from __future__ import annotations

from collections.abc import Callable
import logging
import time

from inventory.replenishment_table import switches
from sales.auth import Principal
from teruisi_backend.automation_drain import AdmissionClosed, protected_activity

from .system_actions import _inventory_writer_base, _signed_request_json


PATH = "/api/inventory/replenishment/submissions"
SYSTEM = Principal("ai-scheduler@teruisi.internal", "AI scheduler", "operator", None)
IDLE_SECONDS = 60
# 一步里最慢的是出图加两次上传；超过这个时间对方仍在做，靠它自己的租约防重。
CALL_TIMEOUT = 300
logger = logging.getLogger(__name__)


def tick_once(post: Callable[..., dict] = _signed_request_json) -> float:
    """返回几秒后再来。任何失败都只记日志：下一次会从库里的状态接着走。"""
    try:
        if not switches()["enabled"]:
            return IDLE_SECONDS
        with protected_activity(background=True):  # 发布时等这一下做完
            result = post(
                "POST", _inventory_writer_base(), PATH, SYSTEM, payload={"action": "tick"},
                timeout=CALL_TIMEOUT, error_code="replenishment_tick_failed", service_label="库存写入服务",
            )
        return max(1.0, min(float(result.get("retryAfter", IDLE_SECONDS)), IDLE_SECONDS))
    except AdmissionClosed:
        return IDLE_SECONDS
    except Exception:
        logger.warning("replenishment_tick_failed", exc_info=True)
        return IDLE_SECONDS


def run_forever(sleep: Callable[[float], None] = time.sleep) -> None:
    while True:
        sleep(tick_once())
