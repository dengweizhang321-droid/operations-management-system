"""周一巡检消息后面接的“每周推广建议”。

这里只读 ``config/jzt-advice.json`` 里的推送开关和店名；建议正文走 workflow 的签名接口。
``pushEnabled`` 是总开关，用户同意发群消息之前保持 ``false``。京准通成交会不会事后补记还没核对，
核对完之前群里最多发一句提醒：配置写成 ``full`` 也按 ``notice`` 发。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from . import system_actions

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "jzt-advice.json"
WHERE = "“网店分析 → 推广分析”"
FAILED_LINE = f"本周推广建议没算出来，可在{WHERE}重试"
BACKFILL_CHECKED = False


def load_push() -> tuple[str, list[str]]:
    """``(off|notice|full, 店名)``；读不出、写错或没开，一律当 ``off``。"""
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if config["pushEnabled"] is not True or config["pushMode"] not in ("notice", "full"):
            return "off", []
        names = [str(shop["shopName"]) for shop in config["shops"]]
        mode = config["pushMode"] if BACKFILL_CHECKED else "notice"
        return (mode, names) if names else ("off", [])
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("jzt advice push config unreadable", exc_info=True)
        return "off", []


def notice_text(shop_names: list[str]) -> str:
    """群消息默认只提醒：不算建议，不带数字、条数和商品名。"""
    return (f"【每周推广建议】\n{'、'.join(shop_names)}的本周推广建议可以看了。\n"
            f"在{WHERE}里点“查看本周建议”。\n只是建议，系统不会改京准通。")


def monday_section(principal, local_date) -> str:
    """不是周一或没开推送时为空；读取失败也只返回一句话，不能让巡检失败。"""
    if local_date.weekday() != 0:
        return ""
    mode, names = load_push()
    if mode == "off":
        return ""
    if mode == "notice":
        return notice_text(names)
    try:
        return str(system_actions.read_jzt_advice(principal, local_date.isoformat())["text"])
    except Exception:
        logger.warning("weekly promotion advice read failed", exc_info=True)
        return FAILED_LINE
