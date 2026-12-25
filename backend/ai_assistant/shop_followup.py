"""单店异常跟进已停用（回退版）。

模式名保留：旧代码不认识 ``shop_followup``，会把已建好的任务当成 AI 问数任务，让模型按任务
提示词写一段发到群里。这里只记一次“已停用”，不检查、不发送。
"""
from __future__ import annotations

MODE = "shop_followup"


def run_schedule(row, run, principal, channel_guard, session):
    return "shop_followup_disabled", {"mode": MODE, "disabled": True}, "", None, {}


def settle(receipt: dict, principal) -> None:
    return None
