"""用文件里的逐日金额重放单店异常跟进的销售规则（不连数据库，和线上同一套函数）。

输入：``{"jd": [{"date", "amountCents"}], "erp": [{"date", "amountCents"}]}``。
``jd`` 是网店成交额（京东取交易概况，天猫店放商品支付金额按天相加的数）；``erp`` 是吉客云正向发货额，
须包含去年同期。
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError

from workflow import shop_followup_config, shop_followup_rules as rules


def load_series(rows: list) -> dict:
    return {date.fromisoformat(row["date"]): {"date": row["date"], "amountCents": int(row["amountCents"])}
            for row in rows}


def replay(kind: str, data: dict, start: date, end: date, config: dict, use_calendar: bool,
           list_only: bool = False) -> list[dict]:
    drop, recovery = config["rules"]["dropPercent"], config["rules"]["recoveryDays"]
    segments, current, last = [], None, None
    day = start
    while day <= end:
        result = rules.window(kind, data, day, drop)
        if current is None:
            key = "mom" if kind == "sales_mom" else "yoy"
            blocked = list_only or use_calendar and shop_followup_config.calendar_skips(config["calendar"], day)[key]
            if result["state"] == "done" and result["met"] and not blocked:
                current = {"opened": day.isoformat(), "dropBp": result["dropBp"], "closed": None}
                last = day
        else:
            outcome = rules.walk(kind, data, last, day, drop, recovery)
            last = outcome["lastJudged"] or last
            if outcome["recoveredOn"]:
                segments.append({**current, "closed": outcome["recoveredOn"].isoformat()})
                current = None
        day += timedelta(days=1)
    return segments + ([current] if current else [])


class Command(BaseCommand):
    help = "重放单店异常跟进的销售下滑规则"
    requires_system_checks: list = []

    def add_arguments(self, parser):
        parser.add_argument("--input", required=True)
        parser.add_argument("--from", dest="start", default="2026-07-14")
        parser.add_argument("--to", dest="end", default="2026-12-24")
        parser.add_argument("--store", default="", help="按这家店的 listOnly 配置回测")

    def handle(self, *args, **options):
        try:
            with open(options["input"], encoding="utf-8") as handle:
                payload = json.load(handle)
            start, end = date.fromisoformat(options["start"]), date.fromisoformat(options["end"])
            jd, erp = load_series(payload.get("jd") or []), load_series(payload.get("erp") or [])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CommandError(f"输入无法读取：{error}") from error
        config = shop_followup_config.load()
        data = {"jd": jd, "erp": erp, "erpPrevious": erp}
        shop = next((item for item in config["shops"] if item["storeKey"] == options["store"]), None)
        if options["store"] and not shop:
            raise CommandError(f"配置里没有启用的店铺 {options['store']}")
        if shop and "configError" in shop:
            raise CommandError(f"这家店配置写错：{shop['configError']}")
        list_only = set(shop["listOnly"]) if shop else set()
        for kind, label in (("sales_mom", "环比"), ("sales_yoy", "同比")):
            for use_calendar in (False, True):
                segments = replay(kind, data, start, end, config, use_calendar, kind in list_only)
                self.stdout.write(f"{label}{'（用日期表）' if use_calendar else '（不用日期表）'}：{len(segments)} 段")
                for item in segments:
                    self.stdout.write(f"  数据日 {item['opened']} 起，跌 {item['dropBp'] / 100:.0f}%，"
                                      f"{'结案 ' + item['closed'] if item['closed'] else '未结案'}")
