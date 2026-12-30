"""单店异常跟进：用编造的小样本核对规则、通知状态和接口；不碰任何真实数据。"""
from __future__ import annotations

import json
import urllib.error
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from netshop import shop_followup_facts as netshop_facts
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow
from sales import shop_followup_facts as sales_facts
from sales.models import SalesImportBatch
from sales.tests.factories import TEST_SECRET, make_line, signed_headers
from workflow import shop_followup_config, shop_followup_page, shop_followup_reads, shop_followup_rules as rules
from workflow import shop_followup_service as service, shop_followup_text as text
from workflow.management.commands.shop_followup_backtest import load_series, replay
from workflow.models import (
    ShopFollowupCheck,
    ShopFollowupIssue,
    ShopFollowupNotice,
    WorkflowOperationsWriteAuthority,
)

STORE = "jd-maidehao-operator1"


def falling(day: date) -> int:
    """每天降 4%，任意一天的环比都约 -25%。"""
    return int(1_000_000 * 0.96 ** (day - date(2026, 8, 1)).days)


def flat(_day: date) -> int:
    return 1_000_000


def dip(day: date) -> int:
    """8-13 至 8-19 少三成，之后恢复。"""
    return 700_000 if date(2026, 8, 13) <= day <= date(2026, 8, 19) else 1_000_000


REAL_LOAD = shop_followup_config.load


def only(*keys: str):
    """让配置里只剩这几家店（顺序照配置）。"""
    def load():
        config = REAL_LOAD()
        return {**config, "shops": [shop for shop in config["shops"] if shop["storeKey"] in keys]}
    return patch("workflow.shop_followup_config.load", load)


def make_facts(check_date: date, jd=flat, erp=flat, erp_previous=flat, available=50, stock_date=None) -> dict:
    data_date = check_date - timedelta(days=1)

    def done(day: date) -> str:
        return f"{(day + timedelta(days=1)).isoformat()}T10:00:00+08:00"

    days = [data_date - timedelta(days=offset) for offset in range(20, -1, -1)]
    previous_end = data_date.replace(year=data_date.year - 1)
    netshop = {
        "overview": [{"date": d.isoformat(), "amountCents": jd(d), "visitors": jd(d) // 1000,
                      "buyers": jd(d) // 50_000, "completedAt": done(d), "batchId": "b"} for d in days],
        "promotion": [{"date": d.isoformat(), "spendCents": 10_000} for d in days[-14:]],
        "skuDays": [d.isoformat() for d in days], "masterSnapshotDate": data_date.isoformat(),
        "skus": [
            {"skuId": "s1", "productName": "切片机", "merchantCode": "A", "priceCents": 218_000, "productStatus": "上架",
             "amount30Cents": 200_000, "amountCurrentCents": 10_000, "amountPreviousCents": 90_000},
            {"skuId": "s2", "productName": "绞肉机", "merchantCode": "B", "priceCents": 99_000, "productStatus": "下架",
             "amount30Cents": 100_000, "amountCurrentCents": 50_000, "amountPreviousCents": 40_000},
            {"skuId": "s3", "productName": "配件", "merchantCode": None, "priceCents": 100, "productStatus": "",
             "amount30Cents": 700_000, "amountCurrentCents": 1, "amountPreviousCents": 1},
        ],
    }
    sales = {
        "current": [{"date": d.isoformat(), "positiveCents": erp(d), "completedAt": done(d)} for d in days[-14:]],
        "previousYear": [{"date": (previous_end - timedelta(days=offset)).isoformat(),
                          "positiveCents": erp_previous(previous_end - timedelta(days=offset)),
                          "completedAt": done(previous_end - timedelta(days=offset))} for offset in range(13, -1, -1)],
        "topOrders": [{"date": data_date.isoformat(), "amountCents": 1_200_000, "productName": "切片机"}],
        "topOrdersPreviousYear": [],
    }
    inventory = {
        "sync": {"inventoryAsOf": (stock_date or check_date).isoformat()}, "version": "1", "sourceSnapshot": "x",
        "items": [
            {"productCode": "A", "productName": "切片机 A", "availableQuantity": available, "autoRisk": "healthy",
             "riskOverride": "", "turnoverDays": 30.0, "leadDays": 90},
            {"productCode": "B", "productName": "绞肉机 B", "availableQuantity": 5, "autoRisk": "urgent",
             "riskOverride": "", "replenishmentPlanStatus": "confirmed", "replenishmentQuantity": 200},
        ],
    }
    return {"netshop": netshop, "sales": sales, "inventory": inventory, "competitors": {"groups": []}}


class RuleTests(SimpleTestCase):
    def test_threshold_is_inclusive_and_missing_day_is_not_zero(self):
        end = date(2026, 8, 19)
        for current, met in ((800, True), (801, False)):
            data = {"jd": load_series([{"date": (end - timedelta(days=i)).isoformat(),
                                        "amountCents": current if i < 7 else 1000} for i in range(14)])}
            self.assertEqual(rules.window("sales_mom", data, end, 20)["met"], met)
        data["jd"].pop(end - timedelta(days=9))
        result = rules.window("sales_mom", data, end, 20)
        self.assertEqual((result["state"], result["met"]), ("missing", False))
        self.assertIn("8 月 10 日", result["missing"][0])

    def test_data_imported_before_the_day_ended_does_not_count(self):
        rows = [{"date": "2026-08-19", "amountCents": 1, "completedAt": "2026-08-19T15:59:00+00:00"},
                {"date": "2026-08-18", "amountCents": 1, "completedAt": "2026-08-18T16:00:00+00:00"}]
        self.assertEqual(list(rules.series(rows, "amountCents")), [date(2026, 8, 18)])

    def test_last_year_window_counts_back_from_the_same_month_day(self):
        data = {"erp": {}, "erpPrevious": load_series(
            [{"date": (date(2027, 2, 28) - timedelta(days=i)).isoformat(), "amountCents": 1000} for i in range(7)])}
        data["erp"] = load_series(
            [{"date": (date(2028, 2, 29) - timedelta(days=i)).isoformat(), "amountCents": 700} for i in range(7)])
        result = rules.window("sales_yoy", data, date(2028, 2, 29), 20)
        self.assertEqual((result["state"], result["previousStart"], result["previousEnd"], result["met"]),
                         ("done", "2027-02-22", "2027-02-28", True))

    def test_two_quiet_shipping_days_while_jd_still_sells_are_missing_not_a_drop(self):
        day = date(2026, 8, 19)

        def yoy(jd, quiet=2):
            facts = make_facts(day + timedelta(days=1), jd=jd, erp=lambda d: 0 if (day - d).days < quiet else 1_000_000)
            return rules.window("sales_yoy", rules.sales_series(facts), day, 20)

        renamed = yoy(flat)
        self.assertEqual((renamed["state"], renamed["met"]), ("missing", False))
        self.assertEqual(renamed["missing"], ["吉客云近几天没有这家店的发货，请核对店名"])
        self.assertEqual(yoy(flat, quiet=1)["state"], "done")
        # 订单少的店：京东近 3 天里有一天确实没成交，空两天发货照常比。
        self.assertEqual(yoy(lambda d: 0 if (day - d).days == 2 else 1_000_000)["state"], "done")
        # 京东的数没到时分不清，不判断。
        unsure = make_facts(day + timedelta(days=1), erp=lambda d: 0 if (day - d).days < 2 else 1_000_000)
        unsure["netshop"] = None
        self.assertEqual(rules.window("sales_yoy", rules.sales_series(unsure), day, 20)["state"], "missing")

    def test_four_shops_resolve_with_distinct_names(self):
        shops = shop_followup_config.load()["shops"]
        self.assertEqual([shop["storeKey"] for shop in shops],
                         [STORE, "jd-chudian-weizhang", "jd-yiyong-director", "jd-cuizhiwang-dengweizhang"])
        self.assertEqual(len({shop["shopName"] for shop in shops}), 4)
        self.assertEqual(len({(shop["erpShopName"], shop["erpChannel"]) for shop in shops}), 4)
        self.assertEqual([shop["hasPromotion"] for shop in shops], [True, False, True, False])
        self.assertEqual([shop["listOnly"] for shop in shops], [[], [], [], ["sales_mom"]])

    def test_tmall_shops_are_off_by_default_and_bad_config_is_refused(self):
        read = shop_followup_config._read

        def with_files(change):
            def fake(name):
                value = read(name)
                change(name, value)
                return value
            return patch("workflow.shop_followup_config._read", fake)

        keys = ["tmall-yiyong", "tmall-lili", "tmall-cuizhiwang"]

        def enable(name, value):
            if name == "shop-followup.json":
                for item in value["shops"]:
                    item["enabled"] = True

        with with_files(enable):
            tmall = [shop for shop in shop_followup_config.load()["shops"] if shop["platform"] == "天猫"]
        self.assertEqual([shop["storeKey"] for shop in tmall], keys)
        self.assertEqual([shop["shopName"] for shop in tmall],
                         ["天猫-志高亿用专卖店", "天猫-志高丽力专卖店", "天猫-志高炊之王专卖店"])
        self.assertTrue(all(shop["hasPromotion"] and not shop["listOnly"] for shop in tmall))

        def disabled_account(name, value):
            enable(name, value)
            if name == "tmall-store-accounts.json":
                next(row for row in value["stores"] if row["storeKey"] == "tmall-lili")["enabled"] = False

        def broken() -> dict:
            return {shop["storeKey"]: shop for shop in shop_followup_config.load()["shops"] if "configError" in shop}

        with with_files(disabled_account):
            self.assertEqual([(key, shop["shopName"], shop["platform"]) for key, shop in broken().items()],
                             [("tmall-lili", "天猫-志高丽力专卖店", "天猫")])
            self.assertIn("在账号文件里已停用", broken()["tmall-lili"]["configError"])
            self.assertEqual(len(shop_followup_config.load()["shops"]), 7)

        def twice(name, value):
            if name == "tmall-store-accounts.json":
                value["stores"].append({"storeKey": STORE, "platform": "天猫", "shopName": "天猫-重名"})

        with with_files(twice):  # 只有用到这个店铺键的那家报错。
            self.assertEqual(list(broken()), [STORE])
            self.assertIn("出现了两次", broken()[STORE]["configError"])

        def misspelled(name, value):
            if name == "shop-followup.json":
                value["shops"][0]["storeKey"] = "jd-拼错了"
                value["shops"][1]["erpChannel"] = ""
                value["shops"][2]["listOnly"] = [{"a": 1}]
                value["shops"].append(dict(value["shops"][3]))

        with with_files(misspelled):
            found = broken()
            self.assertEqual([shop["configError"].split(" ", 2)[2] for shop in found.values()],
                             ["不在店铺账号文件里", "缺少吉客云店名或渠道名",
                              "的 listOnly 只能写 sales_mom、sales_yoy、stock_out", "在跟进配置里写了两次"])
            self.assertEqual(found["jd-拼错了"]["shopName"], "志高切肉机旗舰店（志高迈德豪）")

        def shared(change):
            def apply(name, value):
                if name == "shop-followup.json":
                    change(value)
            return apply

        for change in (lambda value: value["rules"].pop("dropPercent"),
                       lambda value: value["rules"].update(retryTime="晚上"),
                       lambda value: value["calendar"]["promotions"][0].pop("days"),
                       lambda value: value.update(shops=["x"])):
            with with_files(shared(change)), self.assertRaises(shop_followup_config.FollowupConfigError):
                shop_followup_config.load()

    def test_broken_account_file_only_stops_the_shops_listed_in_it(self):
        read = shop_followup_config._read

        def fake(name):
            if name == "tmall-store-accounts.json":
                raise shop_followup_config.FollowupConfigError(f"配置文件 {name} 读不出来")
            value = json.loads(json.dumps(read(name)))
            for item in value.get("shops") or []:
                item["enabled"] = True
            return value

        with patch("workflow.shop_followup_config._read", fake):
            shops = shop_followup_config.load()["shops"]
        self.assertEqual([shop["platform"] for shop in shops if "configError" not in shop], ["京东"] * 4)
        self.assertEqual({(shop["platform"], shop["configError"]) for shop in shops if "configError" in shop},
                         {("天猫", "配置文件 tmall-store-accounts.json 读不出来")})

    def test_new_year_fallback_blocks_only_the_week_on_week_comparison(self):
        calendar = shop_followup_config.load()["calendar"]
        for day, blocked in ((date(2026, 12, 31), False), (date(2027, 1, 1), True), (date(2027, 1, 7), True),
                             (date(2027, 1, 8), False)):
            skips = shop_followup_config.calendar_skips(calendar, day)
            self.assertEqual("元旦回落期" in skips["mom"], blocked, day)
            self.assertNotIn("元旦回落期", skips["yoy"])

    def test_calendar(self):
        calendar = shop_followup_config.load()["calendar"]
        national = shop_followup_config.calendar_skips(calendar, date(2026, 10, 6))
        self.assertTrue(national["mom"] and not national["yoy"])
        self.assertTrue(shop_followup_config.calendar_skips(calendar, date(2026, 11, 24))["mom"])
        self.assertFalse(shop_followup_config.calendar_skips(calendar, date(2026, 11, 25))["mom"])
        # 2027-03-01 对照 2026-03-01，落在 2026 年春节段。
        self.assertTrue(shop_followup_config.calendar_skips(calendar, date(2027, 3, 1))["yoy"])
        self.assertTrue(shop_followup_config.calendar_skips(calendar, date(2028, 1, 1))["warnings"])

    def test_stock_verdicts(self):
        confirmed = {"replenishmentPlanStatus": "confirmed", "replenishmentQuantity": 5}
        self.assertEqual(rules.stock_verdict({"availableQuantity": 0, **confirmed}), "no_stock")
        self.assertEqual(rules.stock_verdict({"availableQuantity": 3, "autoRisk": "urgent", **confirmed}), "planned")
        self.assertEqual(rules.stock_verdict({"availableQuantity": 3, "autoRisk": "urgent",
                                              "replenishmentPlanStatus": "draft", "replenishmentQuantity": 5}), "urgent")
        self.assertEqual(rules.stock_verdict({"availableQuantity": 3, "autoRisk": "healthy", "riskOverride": "urgent"}),
                         "urgent")
        self.assertEqual(rules.stock_verdict({"availableQuantity": None}), "unknown")

    def test_product_data_two_days_late_counts_as_missing(self):
        day = date(2026, 8, 20)
        for late, state in ((1, "done"), (2, "missing")):
            facts = make_facts(day)
            facts["netshop"]["skuDays"] = facts["netshop"]["skuDays"][:-late]
            self.assertEqual(rules.stock_window(facts, day, day - timedelta(days=1), set())["state"], state, late)

    def test_backtest_replay_opens_once_and_closes_after_two_clear_days(self):
        data = {"jd": load_series([{"date": (date(2026, 8, 1) + timedelta(days=i)).isoformat(),
                                    "amountCents": dip(date(2026, 8, 1) + timedelta(days=i))} for i in range(31)])}
        segments = replay("sales_mom", data, date(2026, 8, 14), date(2026, 8, 31), shop_followup_config.load(), True)
        self.assertEqual([(item["opened"], item["closed"]) for item in segments], [("2026-08-17", "2026-08-22")])

    def test_products_are_not_compared_when_a_sku_day_is_missing(self):
        day = date(2026, 8, 20)
        facts = make_facts(day)
        facts["netshop"]["skuDays"].remove("2026-08-19")
        cause = next(item for item in rules.build_causes("sales_mom", facts, date(2026, 8, 19), {})
                     if item["id"] == "products")
        self.assertEqual((cause["state"], cause["note"], cause["lines"]),
                         ("missing", "商品数据缺 8 月 19 日，没比", []))

    def test_a_fall_outside_the_top_ten_sellers_is_still_reported(self):
        facts = make_facts(date(2026, 8, 20))
        facts["netshop"]["skus"] = [
            {"skuId": str(i), "productName": f"商品{i}", "merchantCode": None, "priceCents": 100, "productStatus": "",
             "amount30Cents": 1_000_000 - i, "amountCurrentCents": 100_000,
             "amountPreviousCents": 900_000 if i == 11 else 100_000} for i in range(1, 15)]
        cause = next(item for item in rules.build_causes("sales_mom", facts, date(2026, 8, 19), {})
                     if item["id"] == "products")
        self.assertEqual([line.split("，")[0] for line in cause["lines"]], ["商品11 少 8,000 元"])

    def test_summary_follows_the_size_of_each_change(self):
        def cause(identifier, label, change, state="ok"):
            trend = "down" if change.startswith("降") else "up" if change.startswith("升") else "flat"
            return {"id": identifier, "label": label, "state": state, "trend": trend, "changeText": change}

        causes = [cause("visitors", "访客", "降 7%"), cause("conversion", "转化率", "降 2%") | {"trend": "flat"},
                  cause("promotion", "推广花费", "降 24%")]
        self.assertEqual(text.summary_text("sales_mom", causes),
                         "变化最大的是推广花费，降 24%，先看推广计划；其次是访客，降 7%。")
        rising = [cause("visitors", "访客", "升 30%"), cause("conversion", "转化率", "降 8%"),
                  cause("promotion", "推广花费", "升 20%")]
        self.assertEqual(text.summary_text("sales_yoy", rising),
                         "和前 7 天比，变化最大的是访客，升 30%；下降的还有转化率，降 8%，先看详情页和价格。")
        no_promotion = [cause("visitors", "访客", "持平"), cause("conversion", "转化率", "持平"),
                        cause("promotion", "推广花费", "", state="missing")]
        self.assertEqual(text.summary_text("sales_mom", no_promotion), "访客、转化率都没有明显变化，请看商品明细。")

    def test_summary_names_new_ad_spend_and_a_falling_basket(self):
        day = date(2026, 8, 19)

        def built(spend_before=10_000, cheaper=1, visitors_now=1000):
            facts = make_facts(day + timedelta(days=1))
            for row in facts["netshop"]["overview"]:
                if (day - date.fromisoformat(row["date"])).days < 7:  # 成交人数不变、金额少了就是客单价跌。
                    row["amountCents"], row["visitors"] = row["amountCents"] // cheaper, visitors_now
            for row in facts["netshop"]["promotion"]:
                if (day - date.fromisoformat(row["date"])).days >= 7:
                    row["spendCents"] = spend_before
            return rules.build_causes("sales_mom", facts, day, {})

        self.assertEqual(text.summary_text("sales_mom", built(spend_before=0)),
                         "推广花费前 7 天是 0，近 7 天 700 元；访客、转化率、客单价都没有明显变化，请看商品明细。")
        self.assertEqual(text.summary_text("sales_mom", built(spend_before=0, visitors_now=700)),
                         "变化最大的是转化率，升 43%；其次是访客，降 30%，先看流量入口；"
                         "推广花费前 7 天是 0，近 7 天 700 元。")
        causes = built(cheaper=2)
        self.assertEqual(text.summary_text("sales_mom", causes), "变化最大的是客单价，降 50%，先看卖了哪些低价货。")
        self.assertIn("客单价降 50%", text._short_causes(causes))
        self.assertIn("推广花费从 0 到 700 元", text._short_causes(built(spend_before=0)))
        self.assertNotIn("客单价", text._short_causes(built()))


class FlowTests(TestCase):
    def setUp(self):
        self.enterContext(only(STORE))

    def run_check(self, day: date, hour=13, sent=True, late=False, **facts):
        run_id = f"run-{uuid4()}"
        scheduled = datetime(day.year, day.month, day.day, hour, tzinfo=service.SHANGHAI)
        source = make_facts(day, **facts)
        if late:  # 京东交易概况前一天的数还没到。
            source["netshop"]["overview"].pop()
        result = service.check(run_id, scheduled, [], {STORE: source})
        if sent:
            service.settle(run_id)
        return run_id, result

    def test_open_once_remind_on_day_seven_then_stay_quiet(self):
        start = date(2026, 8, 20)
        _run, first = self.run_check(start, jd=falling)
        self.assertEqual(first["noticeCount"], 1)
        self.assertIn("比前 7 天少卖", first["text"])
        self.assertIn("小结：变化最大的是访客，降 25%，先看流量入口", first["text"])
        self.assertNotIn("AI", first["text"])
        self.assertIn("约占本店近 30 天销售额 30%", first["text"])
        self.assertIn("另有 1 个已有备货计划", first["text"])
        issue = ShopFollowupIssue.objects.get()
        self.assertIsNotNone(issue.notified_at)
        self.assertEqual(self.run_check(start, hour=18, jd=falling)[1]["noticeCount"], 0)
        sent = [self.run_check(start + timedelta(days=i), jd=falling)[1] for i in range(1, 10)]
        self.assertEqual([item["noticeCount"] for item in sent], [0, 0, 0, 0, 0, 1, 0, 0, 0])
        self.assertIn("已经第 7 天", sent[5]["text"])
        self.assertEqual(ShopFollowupIssue.objects.count(), 1)

    def test_recovery_needs_two_new_clear_days_and_a_gap_changes_nothing(self):
        start = date(2026, 8, 20)
        self.run_check(start, jd=dip)
        self.run_check(start + timedelta(days=1), jd=dip)
        self.run_check(start + timedelta(days=2), jd=dip)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "open")
        self.run_check(start + timedelta(days=2), hour=18, jd=dip)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "open")
        _run, closed = self.run_check(start + timedelta(days=3), jd=dip)
        issue = ShopFollowupIssue.objects.get()
        self.assertEqual(issue.status, "recovered")
        self.assertIn("已恢复，结案", closed["text"])
        self.assertIsNotNone(issue.recovery_notified_at)

    def test_reimported_data_that_no_longer_meets_the_rule_is_corrected(self):
        start = date(2026, 8, 20)
        self.run_check(start, jd=dip)
        _run, result = self.run_check(start + timedelta(days=1), jd=flat)
        issue = ShopFollowupIssue.objects.get()
        self.assertEqual(issue.status, "corrected")
        self.assertIn("这个问题撤销", result["text"])
        self.assertNotIn("pendingCorrection", issue.evidence)
        self.assertEqual(self.run_check(start + timedelta(days=2), jd=flat)[1]["noticeCount"], 0)

    def test_correction_waits_for_the_data_of_the_day(self):
        start = date(2026, 8, 20)
        self.run_check(start, jd=dip)
        _run, noon = self.run_check(start + timedelta(days=1), jd=flat, late=True)
        self.assertEqual((noon["noticeCount"], ShopFollowupIssue.objects.get().status), (0, "open"))
        _run, evening = self.run_check(start + timedelta(days=1), hour=18, jd=flat)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "corrected")
        self.assertIn("这个问题撤销", evening["text"])

    def test_check_record_keeps_the_data_revisions(self):
        day = date(2026, 8, 20)
        source = make_facts(day)
        source["netshop"]["revision"], source["sales"]["revision"] = "77", "88"
        service.check("run-revision", datetime(2026, 8, 20, 13, tzinfo=service.SHANGHAI), [], {STORE: source})
        result = ShopFollowupCheck.objects.get().result
        self.assertEqual((result["sales_mom"]["revision"], result["sales_yoy"]["revision"],
                          result["stock_out"]["netshopRevision"], result["stock_out"]["version"]), ("77", "88", "77", "1"))

    def test_skipped_days_are_replayed(self):
        start = date(2026, 8, 20)
        self.run_check(start, jd=dip)
        self.run_check(start + timedelta(days=5), jd=dip)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "recovered")

    def test_catch_up_that_recovered_and_fell_again_opens_the_new_issue_at_once(self):
        def sales(day):
            if date(2026, 8, 13) <= day <= date(2026, 8, 19):
                return 700_000
            return 100_000 if day >= date(2026, 8, 24) else 1_000_000

        self.run_check(date(2026, 8, 20), jd=sales)
        _run, caught_up = self.run_check(date(2026, 8, 28), jd=sales)
        self.assertEqual(list(ShopFollowupIssue.objects.order_by("first_found_date").values_list(
            "status", "first_found_date")), [("recovered", date(2026, 8, 20)), ("open", date(2026, 8, 28))])
        self.assertEqual(caught_up["noticeCount"], 1)
        self.assertIn("发现 1 个新问题", caught_up["text"])
        later = [self.run_check(date(2026, 8, 28) + timedelta(days=i), jd=flat)[1]["text"] for i in (10, 11)]
        self.assertEqual("".join(later).count("已恢复，结案"), 1)

    def test_undelivered_is_resent_and_unknown_is_repeated_once(self):
        start = date(2026, 8, 20)
        run_id, _result = self.run_check(start, jd=falling, sent=False)
        self.assertIsNone(ShopFollowupIssue.objects.get().notified_at)
        service.reconcile([{"runId": run_id, "status": "failed"}])
        second, again = self.run_check(start + timedelta(days=1), jd=falling, sent=False)
        self.assertEqual(again["noticeCount"], 1)
        service.reconcile([{"runId": second, "status": "unknown"}])
        third, repeated = self.run_check(start + timedelta(days=2), jd=falling, sent=False)
        self.assertIn("上次消息可能没送到", repeated["text"])
        service.reconcile([{"runId": third, "status": "unknown"}])
        self.assertEqual(self.run_check(start + timedelta(days=3), jd=falling)[1]["noticeCount"], 0)
        # 发出成功但回执丢了：下次按执行表的结果更正。
        service.reconcile([{"runId": third, "status": "sent"}])
        self.assertIsNotNone(ShopFollowupIssue.objects.get().notified_at)

    def test_resuming_a_never_delivered_issue_keeps_it_unsent(self):
        start = date(2026, 8, 20)
        run_id, _result = self.run_check(start, jd=falling, sent=False)
        service.reconcile([{"runId": run_id, "status": "failed"}])
        issue = ShopFollowupIssue.objects.get()
        service.ignore(issue.id, issue.version, "先放一放", "ops@example.test")
        issue.refresh_from_db()
        self.assertEqual(service.resume(issue.id, issue.version, "ops@example.test")["noticeLabel"], "待发")
        _run, again = self.run_check(start + timedelta(days=1), jd=falling)
        self.assertIn("发现 1 个新问题", again["text"])

    def test_first_notice_already_saying_no_stock_is_not_followed_by_a_worse_notice(self):
        day = date(2026, 8, 20)
        source = make_facts(day)
        source["inventory"]["items"][0]["autoRisk"] = "urgent"
        service.check("run-urgent", datetime(2026, 8, 20, 13, tzinfo=service.SHANGHAI), [], {STORE: source})
        service.reconcile([{"runId": "run-urgent", "status": "failed"}])
        _run, first = self.run_check(day + timedelta(days=1), available=0)
        self.assertIn("无库存可用", first["text"])
        self.assertEqual(self.run_check(day + timedelta(days=1), hour=18, available=0)[1]["noticeCount"], 0)

    def test_resend_waits_for_the_data_of_that_day(self):
        start = date(2026, 8, 20)
        for outcome in ("failed", "unknown"):
            ShopFollowupNotice.objects.all().delete()
            ShopFollowupIssue.objects.all().delete()
            ShopFollowupCheck.objects.all().delete()
            run_id, _result = self.run_check(start, jd=falling, sent=False)
            service.reconcile([{"runId": run_id, "status": outcome}])
            _run, waiting = self.run_check(start + timedelta(days=1), jd=falling, late=True)
            self.assertEqual(waiting["noticeCount"], 0, outcome)
            _run, again = self.run_check(start + timedelta(days=1), hour=14, jd=falling)
            self.assertIn("数据到 8 月 20 日", again["text"])
            self.assertEqual(again["noticeCount"], 1, outcome)

    def test_unsent_first_notice_is_not_resent_once_the_rule_stops_matching(self):
        start = date(2026, 8, 20)
        run_id, _result = self.run_check(start, jd=dip, sent=False)
        service.reconcile([{"runId": run_id, "status": "failed"}])
        _run, later = self.run_check(start + timedelta(days=2), jd=dip)
        self.assertEqual(later["noticeCount"], 0)

    def test_stock_opens_without_plan_and_closes_on_second_normal_snapshot(self):
        start = date(2026, 8, 20)
        _run, first = self.run_check(start, available=0)
        self.assertIn("无库存可用", first["text"])
        self.assertNotIn("小结", first["text"])
        self.assertEqual(list(ShopFollowupIssue.objects.values_list("object_key", flat=True)), ["A"])
        self.run_check(start + timedelta(days=1), available=40)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "open")
        _run, closed = self.run_check(start + timedelta(days=2), available=40)
        issue = ShopFollowupIssue.objects.get()
        self.assertEqual((issue.status, issue.close_reason), ("recovered", "库存恢复"))
        self.assertIn("缺货问题 A 切片机 A已恢复，结案。库存恢复，从发现到结案 3 天。", closed["text"])
        closed_page = service.overview(STORE, "closed", 1, 20)["issues"][0]
        self.assertEqual((closed_page["latest"], closed_page["latestDate"]), ("已恢复", "库存恢复"))
        self.assertTrue(
            any(line.endswith("结案：库存恢复") for line in closed_page["history"]),
            closed_page["history"],
        )

    def test_stock_closed_by_replenishment_plan_shows_planned_wording_not_recovered(self):
        start = date(2026, 8, 20)
        _run, first = self.run_check(start, available=0)
        self.assertIn("无库存可用", first["text"])
        planned_item = {
            "availableQuantity": 5,
            "autoRisk": "urgent",
            "replenishmentPlanStatus": "confirmed",
            "replenishmentQuantity": 120,
        }
        self.stock_check(start + timedelta(days=1), **planned_item)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "open")
        closed = self.stock_check(start + timedelta(days=2), **planned_item)
        issue = ShopFollowupIssue.objects.get()
        self.assertEqual((issue.status, issue.close_reason), ("recovered", "已有备货计划"))
        self.assertIn(
            "缺货问题 A 切片机 A已安排备货，结案。已有备货计划（实际到货以库存恢复为准），从发现到结案 3 天。",
            closed["text"],
        )
        self.assertNotIn("已恢复，结案", closed["text"])
        closed_page = service.overview(STORE, "closed", 1, 20)["issues"][0]
        self.assertEqual(
            (closed_page["latest"], closed_page["latestDate"]),
            ("已安排备货", "已有备货计划（实际到货以库存恢复为准）"),
        )
        self.assertTrue(
            any(
                line.endswith("结案：已安排备货，已有备货计划（实际到货以库存恢复为准）")
                for line in closed_page["history"]
            ),
            closed_page["history"],
        )

    def test_ignored_issue_with_planned_reason_stays_ignored_not_planned(self):
        start = date(2026, 8, 20)
        self.run_check(start, available=0)
        issue = ShopFollowupIssue.objects.get()
        service.ignore(issue.id, issue.version, "已有备货计划", "ops@example.test")
        self.run_check(start + timedelta(days=1), available=40)
        self.run_check(start + timedelta(days=2), available=40)
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.close_reason), ("ignored", "已有备货计划"))
        closed_page = service.overview(STORE, "closed", 1, 20)["issues"][0]
        self.assertEqual((closed_page["latest"], closed_page["latestDate"]), ("已忽略", "已有备货计划"))
        self.assertNotIn("已安排备货", text.closed_block(issue, 3)[0])

    def stock_check(self, day, hour=13, **item):
        source = make_facts(day)
        source["inventory"]["items"][0].update(item)
        run_id = f"run-{uuid4()}"
        result = service.check(run_id, datetime(day.year, day.month, day.day, hour, tzinfo=service.SHANGHAI), [],
                               {STORE: source})
        service.settle(run_id)
        return result

    NO_LEAD = {"autoRisk": "unknown", "leadDays": None, "outbound30dQuantity": 30}

    def test_unjudgeable_stock_does_not_recover_and_does_not_leave_the_day_incomplete(self):
        start = date(2026, 8, 20)
        self.stock_check(start, autoRisk="urgent")
        for offset in (1, 2, 3):
            self.stock_check(start + timedelta(days=offset), **self.NO_LEAD)
        self.assertEqual(ShopFollowupIssue.objects.get().status, "open")

        day = start + timedelta(days=4)
        noon = self.stock_check(day, availableQuantity=None)
        self.assertEqual((noon["noticeCount"], noon["stores"][0]["complete"]), (0, True))
        evening = self.stock_check(day, hour=18, availableQuantity=None)
        self.assertIn("A 切片机 A 没有可用库存数，判断不了缺不缺货", evening["text"])
        row = ShopFollowupCheck.objects.get(run_date=day)
        self.assertEqual((row.complete, row.result["stock_out"]["coverage"]["matchedSkuCount"]), (True, 1))

    def test_a_renamed_erp_shop_is_reported_for_checking_and_opens_nothing(self):
        day = date(2026, 8, 20)
        renamed = lambda d: 0 if (day - d).days <= 2 else 1_000_000
        _run, noon = self.run_check(day, erp=renamed)
        self.assertEqual((noon["noticeCount"], ShopFollowupIssue.objects.count()), (0, 0))
        _run, evening = self.run_check(day, hour=18, erp=renamed)
        self.assertIn("吉客云近几天没有这家店的发货，请核对店名", evening["text"])
        self.assertNotIn("少卖", evening["text"])
        self.assertEqual(ShopFollowupIssue.objects.count(), 0)

    def test_an_unjudgeable_item_is_announced_once(self):
        start = date(2026, 8, 20)
        texts = [self.stock_check(start + timedelta(days=offset), hour, **self.NO_LEAD)["text"]
                 for offset in range(10) for hour in (13, 18)]
        sent = [value for value in texts if value]
        self.assertEqual(len(sent), 1)
        self.assertIn("A 切片机 A 没填生产周期，判断不了紧不紧急。请到广东仓监控补上", sent[0])
        self.assertNotIn("有数据没到", sent[0])
        row = service.overview(STORE, "open", 1, 20)["today"]["rows"][2]
        self.assertIn("1 个货品判断不了，请到广东仓监控补资料：A（没填生产周期）", row["text"])
        self.assertEqual(row["tag"]["label"], "部分判断不了")

    def test_a_different_reason_is_announced_again_but_the_same_one_is_not(self):
        start = date(2026, 8, 20)
        no_stock_number = {"availableQuantity": None}
        steps = [no_stock_number, self.NO_LEAD, no_stock_number, self.NO_LEAD]
        texts = [self.stock_check(start + timedelta(days=offset), 18, **item)["text"]
                 for offset, item in enumerate(steps)]
        self.assertIn("没有可用库存数，判断不了缺不缺货", texts[0])
        self.assertIn("没填生产周期，判断不了紧不紧急", texts[1])
        self.assertEqual(texts[2:], ["", ""])

    def test_unsent_unknown_notice_is_sent_again_and_other_missing_is_still_reported(self):
        def evening(day, sources_sales=True):
            source = make_facts(day)
            source["inventory"]["items"][0].update(self.NO_LEAD)
            if not sources_sales:
                source["sales"] = None
            run_id = f"run-{uuid4()}"
            result = service.check(run_id, datetime(day.year, day.month, day.day, 18, tzinfo=service.SHANGHAI), [],
                                   {STORE: source})
            return run_id, result["text"]

        run_id, first = evening(date(2026, 8, 20))
        self.assertIn("没填生产周期", first)
        service.reconcile([{"runId": run_id, "status": "failed"}])
        _run, second = evening(date(2026, 8, 21), sources_sales=False)
        self.assertIn("没填生产周期", second)
        self.assertIn("吉客云发货读取失败", second)

    def test_a_confirmed_plan_needs_no_lead_time(self):
        plan = {"replenishmentPlanStatus": "confirmed", "replenishmentQuantity": 3}
        self.assertEqual(rules.stock_verdict({"availableQuantity": 1, **self.NO_LEAD, **plan}), "planned")
        day = date(2026, 8, 20)
        result = self.stock_check(day, hour=18, **self.NO_LEAD, **plan)
        self.assertEqual(result["noticeCount"], 0)

    def test_unjudgeable_stock_is_judged_again_later_and_zero_sales_is_normal(self):
        day = date(2026, 8, 20)
        self.stock_check(day, autoRisk="unknown", outbound30dQuantity=None)
        self.stock_check(day, hour=18, autoRisk="urgent")
        self.assertEqual(ShopFollowupIssue.objects.get().object_key, "A")
        self.assertEqual(rules.stock_verdict(
            {"availableQuantity": 3, "autoRisk": "unknown", "leadDays": 90, "outbound30dQuantity": 0}), "normal")

    def test_manually_healthy_items_are_not_judged_and_close_as_out_of_scope(self):
        start = date(2026, 8, 20)
        first = self.stock_check(start, availableQuantity=0, riskOverride="healthy")
        self.assertEqual((first["noticeCount"], ShopFollowupIssue.objects.count()), (0, 0))
        row = service.overview(STORE, "open", 1, 20)["today"]["rows"][2]
        self.assertIn("另有 1 个人工标为健康，不判断：A", row["text"])

        self.stock_check(start + timedelta(days=1), availableQuantity=0)
        closed = self.stock_check(start + timedelta(days=2), availableQuantity=0, riskOverride="healthy")
        issue = ShopFollowupIssue.objects.get()
        self.assertEqual((issue.status, issue.close_reason), ("out_of_scope", "清单里人工标为库存健康，不再判断"))
        self.assertIn("清单里人工标为库存健康，不再判断。", closed["text"])
        self.assertNotIn("已恢复", closed["text"])

    def test_list_only_shows_the_numbers_without_opening_an_issue(self):
        def load():
            config = REAL_LOAD()
            return {**config, "shops": [{**config["shops"][0], "listOnly": ["sales_mom", "stock_out"]}]}

        with patch("workflow.shop_followup_config.load", load):
            _run, result = self.run_check(date(2026, 8, 20), jd=falling, available=0)
            rows = service.overview(STORE, "open", 1, 20)["today"]["rows"]
        self.assertEqual((result["noticeCount"], ShopFollowupIssue.objects.count()), (0, 0))
        self.assertEqual([(row["tag"]["label"]) for row in rows], ["只列数字", "正常", "只列数字"])
        self.assertIn("少 25%。这家店这一项只列数字，不开新问题", rows[0]["text"])

    def test_missing_data_is_only_announced_by_the_evening_run(self):
        start = date(2026, 8, 20)
        _run, noon = self.run_check(start, stock_date=start - timedelta(days=1))
        self.assertEqual(noon["noticeCount"], 0)
        _run, evening = self.run_check(start, hour=18, stock_date=start - timedelta(days=1))
        self.assertEqual(evening["noticeCount"], 1)
        self.assertIn("缺 8 月 20 日库存快照", evening["text"])
        self.assertEqual(ShopFollowupIssue.objects.count(), 0)

    def test_evening_missing_message_does_not_deny_the_noon_finding(self):
        start = date(2026, 8, 20)
        source = make_facts(start, available=0)
        source["sales"] = None
        for hour in (13, 18):
            run_id = f"run-{uuid4()}"
            result = service.check(run_id, datetime(start.year, start.month, start.day, hour, tzinfo=service.SHANGHAI),
                                   [], {STORE: source})
            service.settle(run_id)
        self.assertIn("环比、缺货已查。", result["text"])
        self.assertNotIn("没有新问题", result["text"])

    def test_ignored_issue_that_clears_later_shows_in_recently_closed(self):
        start = date(2026, 8, 20)
        self.run_check(start, available=0)
        issue = ShopFollowupIssue.objects.get()
        service.ignore(issue.id, issue.version, "等下一批", "ops@example.test")
        ShopFollowupIssue.objects.update(closed_at=timezone.now() - timedelta(days=20))
        self.run_check(start + timedelta(days=1))
        self.run_check(start + timedelta(days=2))
        closed = service.overview(STORE, "closed", 1, 20)["issues"]
        self.assertEqual([(item["status"], item["ignoreReason"]) for item in closed], [("ignored", "等下一批")])

    def test_yoy_reports_once_then_weekly(self):
        start = date(2026, 8, 20)
        low = lambda _day: 700_000
        _run, first = self.run_check(start, erp=low)
        self.assertIn("比去年同期少卖 30%", first["text"])
        self.assertIn("按发货额计算", first["text"])
        texts = [self.run_check(start + timedelta(days=i), erp=low)[1]["text"] for i in range(1, 9)]
        self.assertEqual([bool(value) for value in texts], [False, False, False, True, False, False, False, False])
        self.assertIn("同比问题还在", texts[3])  # 2026-08-24 周一

    def test_ignored_issue_stays_quiet_and_is_not_reopened(self):
        start = date(2026, 8, 20)
        self.run_check(start, jd=falling)
        issue = ShopFollowupIssue.objects.get()
        service.ignore(issue.id, issue.version, "已知在清仓", "ops@example.test")
        for offset in range(1, 9):
            self.assertEqual(self.run_check(start + timedelta(days=offset), jd=falling)[1]["noticeCount"], 0)
        self.assertEqual(ShopFollowupIssue.objects.count(), 1)


def rival(kind="up", sku="c1", **extra):
    return {"kind": kind, "skuCode": sku, "role": "competitor", "name": f"对手{sku}", "brand": "",
            "rankBefore": 47, "rankNow": 18, "gmvChangePct": 62, **extra}


def rival_group(group_id=1, own=("s1",), **extra):
    return {"groupId": group_id, "name": "切肉机", "state": "done", "note": "", "ownSkus": list(own),
            "memberCount": 7, "notComparable": [], "changes": [], "newcomers": [], **extra}


class CompetitorCauseTests(SimpleTestCase):
    def cause(self, groups, platform="京东", **facts):
        base = {"platform": platform, "competitors": None if groups is None else {"groups": groups},
                "netshop": {"skus": [{"skuId": "s1", "amount30Cents": 100}, {"skuId": "s2", "amount30Cents": 900}]}}
        cause = rules._competitor_cause({**base, **facts})
        return cause["state"], cause["note"]

    def test_the_five_wordings(self):
        changes = [rival(sku=f"c{n}") for n in range(1, 5)]
        state, note = self.cause([rival_group(changes=changes)])
        self.assertEqual(state, "ok")
        self.assertTrue(note.startswith("4 个竞品变强：对手c1 名次 47→18，销额约 +62%；对手c2"), note)
        self.assertTrue(note.endswith("；…"), note)
        self.assertNotIn("对手c4", note)
        self.assertEqual(self.cause([rival_group()]), ("ok", "6 个竞品都没有明显变化"))
        self.assertEqual(self.cause([rival_group(state="insufficient", note="京东榜单只到 8 月 1 日")]),
                         ("missing", "这周没比，京东榜单只到 8 月 1 日"))
        self.assertEqual(self.cause([rival_group(own=("other",))]), ("unavailable", "还没给这家店选竞品，查不了"))
        self.assertEqual(self.cause([]), ("unavailable", "还没给这家店选竞品，查不了"))
        self.assertEqual(self.cause(None), ("missing", "市场榜单没读到"))

    def test_a_paused_group_is_not_read_as_no_competitors_chosen(self):
        def paused(groups=(), skus=("s1",), **facts):
            return self.cause([], competitors={"groups": list(groups), "pausedOwnSkus": list(skus)}, **facts)

        self.assertEqual(paused(), ("unavailable", "对标组已暂停，没比"))
        self.assertEqual(paused([rival_group(own=("other",))]), ("unavailable", "对标组已暂停，没比"))
        self.assertEqual(paused(skus=("other",)), ("unavailable", "还没给这家店选竞品，查不了"))
        self.assertEqual(paused(netshop=None), ("missing", "商品数据没读到，没对上对标组"))
        # 同时有开着的组时用开着的。
        self.assertEqual(paused([rival_group()]), ("ok", "6 个竞品都没有明显变化"))

    def test_skipped_weaker_and_new_opponents_are_not_called_unchanged(self):
        skipped = [{"skuCode": "c1", "reason": "本期只上榜 4 天"}, {"skuCode": "c2", "reason": "本期没上榜"}]
        self.assertEqual(self.cause([rival_group(notComparable=skipped)]),
                         ("ok", "4 个竞品都没有明显变化（另有 2 个没比）"))
        self.assertEqual(self.cause([rival_group(memberCount=3, notComparable=skipped)]),
                         ("missing", "对标组里没有能比的竞品"))
        self.assertEqual(self.cause([rival_group(changes=[rival("down"), rival("dropped", "c2")])]),
                         ("ok", "没有竞品变强，2 个变弱"))
        newcomer = {"skuCode": "n1", "name": "新机", "brand": "甲", "bestRank": 9, "topDays": 4}
        self.assertEqual(self.cause([rival_group(newcomers=[newcomer])]),
                         ("ok", "新冒出来 1 个对手：甲 新机（最高第 9 名）"))

    def test_the_group_with_the_best_selling_own_product_is_used(self):
        groups = [rival_group(1, ("s1",)), rival_group(2, ("s2",), memberCount=3)]
        self.assertEqual(self.cause(groups), ("ok", "2 个竞品都没有明显变化"))
        self.assertEqual(self.cause(groups, platform="天猫"), ("unavailable", "还没给这家店选竞品，查不了"))
        self.assertEqual(self.cause(groups, netshop=None), ("missing", "商品数据没读到，没对上对标组"))

    def test_the_line_reads_the_same_in_the_message(self):
        cause = rules._competitor_cause({"platform": "京东", "competitors": {"groups": [rival_group()]},
                                         "netshop": {"skus": [{"skuId": "s1", "amount30Cents": 1}]}})
        self.assertEqual(text.cause_lines([cause], True), ["· 竞品：6 个竞品都没有明显变化"])

    def test_the_market_read_failing_does_not_stop_the_check(self):
        def fake(domain, _path, query, _principal, _deadline):
            if domain == "market":
                self.assertEqual(query, {"action": "sentinel", "asOfDate": "2026-08-20"})
                raise urllib.error.URLError("down")
            return {"version": "1", "items": [], "pagination": {"totalPages": 1}}

        shop = {"storeKey": "a", "platform": "京东", "shopName": "店", "erpShopName": "店", "erpChannel": "京东"}
        with patch.object(shop_followup_reads, "_signed_get", fake), self.assertLogs(shop_followup_reads.logger):
            facts = shop_followup_reads.read_all([shop], date(2026, 8, 19), 3, None)["a"]
        self.assertIsNone(facts["competitors"])
        self.assertIsNotNone(facts["netshop"])


class InventoryReadTests(SimpleTestCase):
    def test_conflict_between_pages_restarts_the_whole_round(self):
        calls = []

        def fake(_domain, _path, query, _principal, _deadline):
            calls.append(query["page"])
            if len(calls) == 2:
                raise urllib.error.HTTPError("u", 409, "changed", {}, None)
            return {"version": "1", "sourceSnapshot": "s", "items": [], "pagination": {"totalPages": 2}, "sync": {}}

        with patch.object(shop_followup_reads, "_signed_get", fake):
            self.assertEqual(shop_followup_reads.inventory(None, 0)["version"], "1")
        self.assertEqual(calls, [1, 2, 1, 2])

@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class ZeroSalesTests(TestCase):
    """没成交记 0；对不上、店名填错仍按缺数。"""

    def test_a_jd_day_without_orders_is_zero_only_when_product_data_agrees(self):
        _batch("overview", "jd_shop_overview", "trade_overview", "店")
        _batch("sku", "jd_sku_daily", "sku_daily", "店")
        column, gone = {"成交金额": None}, {"成交额": None}
        # 8-20 概况那份没有这一列，8-21 商品那份没有（接口改字段名时只有它认得出），8-22 两份都没有。
        overviews = {"2026-08-17": column, "2026-08-18": column, "2026-08-19": column,
                     "2026-08-20": gone, "2026-08-21": column, "2026-08-22": gone}
        for day, raw in overviews.items():
            _row(f"o{day}", "overview", "jd_shop_overview", "trade_overview", "店", business_date=day, raw_json=raw,
                 metrics_json={"visitors": 30, "transactionAmountCents": None, "transactionCustomers": None})
        for day, amount, raw in (("2026-08-17", 0, column), ("2026-08-18", 9000, column), ("2026-08-20", 0, column),
                                 ("2026-08-21", 0, gone), ("2026-08-22", 0, gone)):
            _row(f"s{day}", "sku", "jd_sku_daily", "sku_daily", "店", business_date=day, sku_id="1",
                 transaction_amount_cents=amount, raw_json=raw)
        days = {row["date"]: row for row in netshop_facts._overview("店", "2026-08-17", "2026-08-22")}
        self.assertEqual((days["2026-08-17"]["amountCents"], days["2026-08-17"]["buyers"]), (0, 0))
        self.assertIsNone(days["2026-08-18"]["amountCents"])  # 商品有成交、概况没有：对不上。
        self.assertIsNone(days["2026-08-19"]["amountCents"])  # 商品日数据还没到。
        for day in ("2026-08-20", "2026-08-21", "2026-08-22"):  # 有一份认不出“成交金额”列，就不能记 0。
            self.assertIsNone(days[day]["amountCents"], day)

    def test_a_shop_day_without_shipments_is_zero_and_a_wrong_name_is_not(self):
        SalesImportBatch.objects.create(
            id="batch-1", source="test", file_name="s.xlsx", file_size_bytes=1, file_hash="f" * 64,
            sheet_name="s", status="completed", created_at="2026-08-20T02:00:00+00:00",
            completed_at="2026-08-20T02:00:00+00:00")
        make_line(1, "a", shop_name="店甲", channel="京东-店甲", ship_time="2026-08-18 10:00:00").save()
        make_line(2, "b", shop_name="店乙", channel="京东-店乙", ship_time="2026-08-19 10:00:00").save()
        facts = sales_facts.read_facts("京东", "店甲", "京东-店甲", date(2026, 8, 19), 3)
        self.assertTrue(facts["shopFound"])
        self.assertEqual([(row["date"], row["positiveCents"]) for row in facts["current"]],
                         [("2026-08-18", 10_000), ("2026-08-19", 0)])  # 8-17 全公司都没有数据，仍算缺。
        self.assertEqual(facts["current"][1]["completedAt"], "2026-08-20T02:00:00+00:00")

        wrong = sales_facts.read_facts("京东", "店甲（旧名）", "京东-店甲", date(2026, 8, 19), 3)
        self.assertEqual((wrong["shopFound"], wrong["current"]), (False, []))
        result = rules.window("sales_yoy", rules.sales_series({"netshop": None, "sales": wrong}), date(2026, 8, 19), 20)
        self.assertEqual((result["state"], result["missing"]), ("missing", ["吉客云里没找到这家店"]))


SHOPS = (STORE, "jd-chudian-weizhang", "jd-yiyong-director", "jd-cuizhiwang-dengweizhang")
NAMES = ("志高切肉机旗舰店", "志高商用厨电旗舰店", "志高商用设备旗舰店", "志高商用洗碗机旗舰店")


def four_shops(day: date, codes: dict, jd=flat, erp=flat, in_stock=()) -> dict:
    """``codes``: ``{storeKey: [货品编码]}``；清单里这些货都没库存（``in_stock`` 里的只是紧急），库存数据四家共用。"""
    sources = {}
    items = [{"productCode": code, "productName": f"货品 {code}", "availableQuantity": 67 if code in in_stock else 0,
              "autoRisk": "urgent",
              "riskOverride": "", "turnoverDays": 0.0, "leadDays": 90}
             for code in sorted({code for values in codes.values() for code in values})]
    for key in SHOPS:
        facts = make_facts(day, jd=jd, erp=erp)
        facts["netshop"]["skus"] += [
            {"skuId": code, "productName": f"货品 {code}", "merchantCode": code, "priceCents": 100, "productStatus": "",
             "amount30Cents": 1000, "amountCurrentCents": 1, "amountPreviousCents": 1} for code in codes.get(key, [])]
        facts["inventory"] = {**facts["inventory"], "items": items}
        sources[key] = facts
    return sources


class FourShopTests(TestCase):
    DAY = date(2026, 8, 20)

    def setUp(self):
        self.enterContext(only(*SHOPS))

    def run_four(self, sources, day=None, hour=13):
        day, run_id = day or self.DAY, f"run-{uuid4()}"
        result = service.check(run_id, datetime(day.year, day.month, day.day, hour, tzinfo=service.SHANGHAI), [], sources)
        service.settle(run_id)
        return result

    def found(self):
        return set(ShopFollowupIssue.objects.values_list("store_key", "kind", "object_key"))

    def test_everything_at_once_stays_whole_and_the_rest_goes_next_time(self):
        codes = {key: [f"ZG-SHOP{n}-{i:03d}" for i in range(15)] for n, key in enumerate(SHOPS)}
        urgent = {code for values in codes.values() for code in values[2:]}  # 每家 2 个无库存、13 个紧急。
        sources = four_shops(self.DAY, codes, jd=falling, erp=lambda _day: 700_000, in_stock=urgent)
        first = self.run_four(sources)
        self.assertLessEqual(len(first["text"]), 2800)
        self.assertTrue(first["text"].startswith("【问题跟进】4 家京东店\n"), first["text"][:80])
        self.assertIn("条没放下，下次检查时发。", first["text"])
        self.assertTrue(first["text"].endswith("问题跟进"), "消息不能被截断")
        self.assertIn("小结：", first["text"])
        self.assertEqual(first["text"].count("小结："), 1)
        # 洗碗机店环比只列数字，其余三家环比、四家同比、每家 15 个缺货。
        self.assertEqual(len(self.found()), 3 + 4 + 60)
        unsent = ShopFollowupIssue.objects.filter(notified_at__isnull=True)
        self.assertTrue(unsent.exists())
        self.assertFalse(ShopFollowupNotice.objects.filter(issue__in=unsent).exists())
        # 无库存和销售下滑更急，挤掉的只能是紧急补货。
        self.assertEqual({(issue.kind, issue.evidence["verdict"]) for issue in unsent}, {("stock_out", "urgent")})
        for hour in range(14, 18):
            self.run_four(sources, hour=hour)
        self.assertFalse(ShopFollowupIssue.objects.filter(notified_at__isnull=True).exists())

    def test_one_item_in_two_shops_is_written_once_and_recorded_for_both(self):
        codes = {STORE: ["ZG-SAME"], SHOPS[1]: ["ZG-SAME"]}
        result = self.run_four(four_shops(self.DAY, codes))
        self.assertEqual(result["text"].count("无库存可用"), 1)
        self.assertIn("涉及：切肉机、厨电", result["text"])
        self.assertIn("发现 1 个新问题", result["text"])
        self.assertIn("没有新情况：志高商用设备旗舰店、志高商用洗碗机旗舰店", result["text"])
        self.assertEqual(ShopFollowupNotice.objects.count(), 2)
        self.assertFalse(ShopFollowupIssue.objects.filter(notified_at__isnull=True).exists())
        # SKU 数和成交额是两家加起来的，不是只写第一家的。
        one = ShopFollowupIssue.objects.get(store_key=STORE).evidence
        other = ShopFollowupIssue.objects.get(store_key=SHOPS[1]).evidence
        total = rules.money(one["amount30Cents"] + other["amount30Cents"])
        line = f"2 家合计涉及 {one['skuCount'] + other['skuCount']} 个 SKU，近 30 天成交 {total}"
        self.assertIn(line, result["text"])
        self.assertEqual(result["text"].count("近 30 天成交"), 1)

    def test_the_seventh_day_reminder_of_a_shared_item_also_adds_up(self):
        sources = four_shops(self.DAY, {STORE: ["ZG-SAME"], SHOPS[1]: ["ZG-SAME"]})
        self.run_four(sources)
        later = self.DAY + timedelta(days=6)
        result = self.run_four(four_shops(later, {STORE: ["ZG-SAME"], SHOPS[1]: ["ZG-SAME"]}), day=later)
        self.assertIn("已经第 7 天", result["text"])
        self.assertIn("2 家合计涉及", result["text"])

    def test_one_failing_shop_does_not_take_the_others_down_and_is_named(self):
        bad, name = SHOPS[1], NAMES[1]
        codes = {key: [f"ZG-SHOP{n}"] for n, key in enumerate(SHOPS)}
        self.run_four(four_shops(self.DAY, codes, jd=falling))
        baseline = {item for item in self.found() if item[0] != bad}
        real_evaluate, real_short = service._evaluate_shop, text.first_short

        def evaluate(shop, *args):
            if shop["storeKey"] == bad:
                raise RuntimeError("judge")
            return real_evaluate(shop, *args)

        def short(issue):
            if issue.store_key == bad:
                raise RuntimeError("write")
            return real_short(issue)

        def timeout(sources):
            sources[bad] = {**sources[bad], "netshop": None, "sales": None}
            return sources

        for label, target, replacement, expected in (
                ("读取超时", None, None, f"{name}没查环比、同比、缺货："),
                ("判断报错", "workflow.shop_followup_service._evaluate_shop", evaluate, f"{name}：检查出错，今天没结果"),
                ("写字报错", "workflow.shop_followup_text.first_short", short, f"{name}：检查出错，今天没结果")):
            for model in (ShopFollowupNotice, ShopFollowupIssue, ShopFollowupCheck):
                model.objects.all().delete()
            sources = four_shops(self.DAY, codes, jd=falling)
            context = patch(target, replacement) if target else patch("workflow.shop_followup_reads.TOTAL_SECONDS", 100)
            if not target:
                sources = timeout(sources)
            with context:
                noon = self.run_four(sources)
                evening = self.run_four(sources, hour=18)
            self.assertEqual({item for item in self.found() if item[0] != bad}, baseline, label)
            self.assertFalse(ShopFollowupIssue.objects.exclude(store_key=bad).filter(notified_at__isnull=True).exists())
            self.assertNotIn("检查出错", noon["text"], label)
            self.assertIn(f"还没查完（18:00 再查）：{name}", noon["text"], label)
            self.assertIn(expected, evening["text"], label)
            page = service.overview(bad, "open", 1, 20)["today"]
            self.assertEqual({row["tag"]["label"] for row in page["rows"]}, {"缺数"}, label)
            if target:
                self.assertIn("检查程序出错", page["rows"][0]["text"], label)
                self.assertFalse(ShopFollowupIssue.objects.filter(store_key=bad).exists(), label)

    def test_every_shop_failing_fails_the_noon_run_and_is_said_in_the_evening(self):
        sources = four_shops(self.DAY, {key: [] for key in SHOPS})
        with patch("workflow.shop_followup_service._evaluate_shop", side_effect=RuntimeError("judge")):
            # 接口那层的事务会整次回退，这里照样包一层。
            with self.assertRaisesMessage(RuntimeError, "judge"), transaction.atomic():
                self.run_four(sources)
            self.assertFalse(ShopFollowupCheck.objects.exists())
            evening = self.run_four(sources, hour=18)
        self.assertEqual(evening["noticeCount"], 4)
        for name in NAMES:
            self.assertIn(f"{name}：检查出错，今天没结果", evening["text"])
        self.assertEqual(ShopFollowupCheck.objects.count(), 4)
        page = service.overview(STORE, "open", 1, 20)["today"]
        self.assertIn("检查程序出错", page["rows"][0]["text"])

    def test_counts_add_up_across_shops(self):
        codes = {key: [f"ZG-SHOP{n}"] for n, key in enumerate(SHOPS)}
        self.run_four(four_shops(self.DAY, codes))
        first, second, *_rest = ShopFollowupIssue.objects.order_by("store_key")
        service.feedback(first.id, first.version, "useful", "ops")
        service.feedback(second.id, second.version, "useless", "ops")
        page = service.overview(first.store_key, "open", 1, 20)
        self.assertEqual({store["openCount"] for store in page["stores"]}, {1})
        self.assertEqual(page["allStoresStats"], {
            "shops": 4, "useful": 1, "useless": 1, "unmarked": 2, "allTime": {"useful": 1, "useless": 1}})
        self.assertEqual(page["feedbackStats"], {"useful": 1, "useless": 0, "unmarked": 0})

    def test_the_same_gap_in_every_shop_is_one_line(self):
        sources = four_shops(self.DAY, {})
        for facts in sources.values():
            facts["inventory"] = None
        evening = self.run_four(sources, hour=18)
        self.assertIn("4 家都没查缺货：广东仓监控读取失败", evening["text"])
        self.assertEqual(evening["text"].count("广东仓监控读取失败"), 1)
        self.assertEqual(ShopFollowupNotice.objects.filter(purpose="missing").count(), 4)


TMALL_SHOP = "tmall-yiyong"
TMALL_NAME = "天猫-志高亿用专卖店"


def with_tmall(*keys: str):
    """把配置里默认关着的天猫店打开，只留 ``keys``。"""
    read = shop_followup_config._read

    def fake(name):
        value = read(name)
        if name == "shop-followup.json":
            value["shops"] = [{**item, "enabled": True} for item in value["shops"] if item["storeKey"] in keys]
        return value

    return patch("workflow.shop_followup_config._read", fake)


def tmall_facts(day: date, available=0, **kwargs) -> dict:
    facts = make_facts(day, **kwargs)
    netshop = facts["netshop"]
    netshop["overviewLabel"] = "天猫商品支付合计"
    netshop["skus"] = [
        {"skuId": spu, "productName": name, "merchantCode": None, "priceCents": 218_000, "productStatus": None,
         "isService": service_link, "amount30Cents": 100_000, "amountCurrentCents": 10_000,
         "amountPreviousCents": before}
        for spu, name, service_link, before in (("1", "商用开水器", False, 50_000), ("2", "补差价链接", True, 90_000))]
    facts["sales"] |= {
        "shopFound": True, "dataCutoffDate": (day - timedelta(days=1)).isoformat(),
        "products": [{"productCode": "A", "productName": "开水器 A", "positiveCents30": 100_000},
                     {"productCode": "Z", "productName": "清单外", "positiveCents30": 900_000}],
    }
    facts["inventory"]["items"][0]["availableQuantity"] = available
    return facts


class NoDataYetTextTests(SimpleTestCase):
    def test_a_shop_with_no_product_data_at_all_reads_as_a_sentence(self):
        day = date(2026, 8, 20)
        facts = make_facts(day)
        facts["netshop"] |= {"skus": [], "skuDays": []}
        self.assertEqual(rules.stock_window(facts, day, date(2026, 8, 19), set())["missing"], ["还没有京东商品成交数据"])
        tmall = {**tmall_facts(day), "platform": "天猫"}
        tmall["sales"]["dataCutoffDate"] = None
        self.assertEqual(rules.stock_window(tmall, day, date(2026, 8, 19), set())["missing"], ["还没有吉客云发货数据"])


class TmallServiceLinkTests(SimpleTestCase):
    def test_make_up_links_are_told_from_ordinary_titles(self):
        for name in ("补差价链接", "补差价专拍", "运费补差", "邮费专拍", "补运费 补邮费", "差价专用链接", "安装差价",
                     "售后链接", "售后专拍 配件", "运费链接", "偏远地区运费", "补拍链接", "定制补款", "邮费",
                     "直播间专拍补差价链接", "买贵退差价 补运费专拍", "偏远地区另补运费链接", "偏远地区运费另补专拍",
                     "大客户补差价"):
            self.assertTrue(netshop_facts._is_service(name), name)
        for name in ("商用开水器 免运费", "净水器 包邮 送运费险", "洗碗机 售后无忧 全国联保", "包邮包安装 无需补差价",
                     "切肉机 30天价保 买贵退差价", "厨房冰箱 全国包售后", "开水器 免邮费 不补差价", "无差价 绞肉机",
                     "运费险赠送 制冰机", "商用电磁炉 差价补偿", "开水器 买贵补差价", "和面机 降价补差",
                     "消毒柜 降价补差价", "冰柜 买贵双倍补差", "价保618补差 蒸饭柜", "绞肉机 双倍差价", "源头工厂 不赚差价",
                     "无中间商赚差价 汤桶", "直播间专拍 商用电磁炉", "大客户专拍 四门冰箱", "制冰机 偏远地区运费到付",
                     "开水器 偏远地区另补运费", "洗地机 偏远地区运费另议"):
            self.assertFalse(netshop_facts._is_service(name), name)


class TmallFlowTests(TestCase):
    DAY = date(2026, 8, 20)

    def run_check(self, sources, hour=13, day=None):
        day, run_id = day or self.DAY, f"run-{uuid4()}"
        result = service.check(run_id, datetime(day.year, day.month, day.day, hour, tzinfo=service.SHANGHAI), [],
                               sources)
        service.settle(run_id)
        return result

    def test_message_and_page_use_tmall_sources_and_never_say_jd(self):
        with with_tmall(TMALL_SHOP):
            sent = self.run_check({TMALL_SHOP: tmall_facts(self.DAY, jd=falling, erp=lambda _d: 700_000)})["text"]
            page = service.overview("", "open", 1, 20)
        self.assertTrue(sent.startswith(f"【问题跟进】{TMALL_NAME}\n"), sent)
        for part in ("（天猫商品支付合计）", "· 商品访客：", "（按商品相加，有重复）", "· 购买率（估）：",
                     "；按商品相加算的，只看涨跌", "近 30 天发货 1,000 元", "占这家店近 30 天发货额 10%", "商用开水器 少 400 元"):
            self.assertIn(part, sent)
        for part in ("京东", "客单价", "补差", "库存没查", "广东仓可用 0，挂牌价"):
            self.assertNotIn(part, sent)
        shown = json.dumps(page, ensure_ascii=False)
        self.assertNotIn("京东", shown)
        self.assertIn("按天猫商品支付合计计算", shown)
        self.assertIn("个货品，约占本店近 30 天发货额 10%", shown)
        stock = ShopFollowupIssue.objects.get(kind="stock_out")
        self.assertEqual((stock.object_key, stock.platform, stock.evidence["basis"]), ("A", "天猫", "shipment"))
        self.assertNotIn("skuCount", stock.evidence)

    def test_a_product_gone_from_the_on_sale_list_is_said_to_be_possibly_off_sale(self):
        facts = tmall_facts(self.DAY, jd=falling, erp=lambda _d: 700_000)
        facts["netshop"]["skus"][0] |= {"priceCents": None, "offSale": True}
        with with_tmall(TMALL_SHOP):
            sent = self.run_check({TMALL_SHOP: facts})["text"]
            shown = json.dumps(service.overview("", "open", 1, 20), ensure_ascii=False)
        for text_shown in (sent, shown):
            self.assertIn("商用开水器 少 400 元，不在最新在售清单里，可能已下架", text_shown)
            self.assertNotIn("挂牌价无数据", text_shown)

    def test_short_wording_still_says_the_counts_are_added_up(self):
        with with_tmall(TMALL_SHOP):
            self.run_check({TMALL_SHOP: tmall_facts(self.DAY, jd=falling)})
        issue = ShopFollowupIssue.objects.get(kind="sales_mom")
        self.assertIn("和前 7 天比（访客、购买率按商品相加）：商品访客", text.first_short(issue)[1])

    def test_unread_shipments_are_said_once(self):
        with with_tmall(TMALL_SHOP, "tmall-lili"):
            sent = self.run_check({TMALL_SHOP: tmall_facts(self.DAY, jd=falling),
                                   "tmall-lili": {**tmall_facts(self.DAY), "sales": None}}, hour=18)["text"]
        self.assertIn("天猫-志高丽力专卖店没查同比、缺货：吉客云发货读取失败\n", sent)

    def test_missing_day_and_unread_shipments_are_not_zero(self):
        facts = tmall_facts(self.DAY, jd=falling)
        facts["netshop"]["overview"].pop(-3)
        result = rules.window("sales_mom", rules.sales_series({**facts, "platform": "天猫"}), date(2026, 8, 19), 20)
        self.assertEqual(result["state"], "missing")
        self.assertTrue(result["missing"][0].startswith("天猫商品支付合计缺 "), result["missing"])
        self.assertEqual(
            rules.window("sales_mom", rules.sales_series({"netshop": None, "platform": "天猫"}), self.DAY, 20)["missing"],
            ["天猫商品支付合计读取失败"])

        def stock(change):
            facts = {**tmall_facts(self.DAY), "platform": "天猫"}
            change(facts)
            return rules.stock_window(facts, self.DAY, date(2026, 8, 19), set())

        self.assertEqual(stock(lambda f: f.update(sales=None))["missing"], ["吉客云发货读取失败"])
        self.assertEqual(stock(lambda f: f["sales"].pop("products"))["missing"], ["吉客云发货读取失败"])
        self.assertEqual(stock(lambda f: f["sales"].update(shopFound=False))["missing"], ["吉客云里没找到这家店"])
        self.assertEqual(stock(lambda f: f["sales"].update(dataCutoffDate="2026-08-17"))["missing"],
                         ["吉客云发货数据只到 2026-08-17"])
        self.assertEqual(stock(lambda f: f["sales"].update(products=[]))["missing"],
                         ["吉客云近 30 天没有这家店的发货，请核对店名"])
        # 缺货只看发货货品，网店商品数据读不到不影响。
        self.assertEqual(stock(lambda f: f.update(netshop=None))["state"], "done")

    def test_platforms_share_one_message_but_keep_their_own_stock_lines(self):
        keys = (STORE, TMALL_SHOP, "tmall-lili")
        jd = make_facts(self.DAY, available=0)
        sources = {STORE: jd, TMALL_SHOP: tmall_facts(self.DAY), "tmall-lili": tmall_facts(self.DAY)}
        with with_tmall(*keys):
            sent = self.run_check(sources)["text"]
        self.assertTrue(sent.startswith("【问题跟进】3 家店\n"), sent)
        self.assertEqual(sent.count("A 切片机 A 无库存可用"), 2, sent)  # 京东一条，两家天猫合一条。
        self.assertIn("2 家合计近 30 天发货 2,000 元", sent)
        self.assertIn("涉及 1 个 SKU，近 30 天成交 2,000 元", sent)
        self.assertIn("涉及：天猫亿用、天猫丽力", sent)
        jd_part = sent.split(TMALL_NAME)[0]
        self.assertNotIn("发货额", jd_part.split("A 切片机 A")[0])


def disabled_accounts(*keys: str):
    """四家京东店里，把 ``keys`` 在账号文件里写成停用。"""
    read = shop_followup_config._read

    def fake(name):
        value = json.loads(json.dumps(read(name)))
        for row in value.get("stores") or []:
            if row.get("storeKey") in keys:
                row["enabled"] = False
        return value

    return patch("workflow.shop_followup_config._read", fake)


class ConfigErrorFlowTests(TestCase):
    DAY = date(2026, 8, 20)

    def run_check(self, sources, hour=13):
        run_id = f"run-{uuid4()}"
        result = service.check(run_id, datetime(2026, 8, 20, hour, tzinfo=service.SHANGHAI), [], sources)
        service.settle(run_id)
        return result

    def sources(self):
        return four_shops(self.DAY, {key: [f"ZG-SHOP{n}"] for n, key in enumerate(SHOPS)}, jd=falling)

    def others(self, bad):
        return (set(ShopFollowupIssue.objects.exclude(store_key=bad).values_list("store_key", "kind", "object_key")),
                {row.store_key: {kind: row.result[kind]["state"] for kind in service.KIND_LABELS}
                 for row in ShopFollowupCheck.objects.exclude(store_key=bad)})

    def test_one_misconfigured_shop_is_named_at_once_and_the_others_carry_on(self):
        bad, name = SHOPS[1], NAMES[1]
        self.run_check(self.sources())
        baseline = self.others(bad)
        for model in (ShopFollowupNotice, ShopFollowupIssue, ShopFollowupCheck):
            model.objects.all().delete()

        with disabled_accounts(bad):
            noon = self.run_check(self.sources())
            evening = self.run_check(self.sources(), hour=18)
            page = service.overview(bad, "open", 1, 20)
        self.assertEqual(self.others(bad), baseline)
        line = f"{name}：配置写错，今天没查。店铺 {bad} 在账号文件里已停用，不能在这里打开"
        self.assertEqual(noon["text"].count(line), 1, noon["text"])
        self.assertNotIn(f"还没查完（18:00 再查）：{name}", noon["text"])
        self.assertNotIn("配置写错，今天没查", evening["text"])  # 原因只专门说一次。
        self.assertFalse(ShopFollowupIssue.objects.filter(store_key=bad).exists())
        self.assertEqual({row["tag"]["label"] for row in page["today"]["rows"]}, {"缺数"})
        self.assertIn(f"配置写错：店铺 {bad} 在账号文件里已停用", page["today"]["rows"][0]["text"])
        self.assertEqual(page["warnings"],
                         [f"{name} 配置写错，没有检查：店铺 {bad} 在账号文件里已停用，不能在这里打开"])

    def test_a_config_broken_after_noon_keeps_the_noon_result(self):
        bad, name = SHOPS[1], NAMES[1]
        self.run_check(self.sources())
        with disabled_accounts(bad):
            evening = self.run_check(self.sources(), hour=18)
        self.assertIn(f"{name}：配置写错，复查没做，上次查到的结果保留。", evening["text"])
        row = ShopFollowupCheck.objects.get(store_key=bad)
        self.assertEqual(row.result["sales_mom"]["state"], "done")

    def test_every_shop_misconfigured_still_sends_a_message(self):
        with disabled_accounts(*SHOPS):
            result = self.run_check({})
        self.assertEqual(result["noticeCount"], 4)
        self.assertEqual(result["text"].count("配置写错，今天没查"), 4)
        self.assertNotIn("日期表需要补填", result["text"])

    def test_a_single_misconfigured_shop_says_why(self):
        read = shop_followup_config._read

        def fake(name):
            value = json.loads(json.dumps(read(name)))
            if name == "shop-followup.json":
                value["shops"] = [{**value["shops"][0], "erpChannel": ""}]
            return value

        with patch("workflow.shop_followup_config._read", fake):
            result = self.run_check({})
        self.assertIn(f"配置写错，今天没查。店铺 {STORE} 缺少吉客云店名或渠道名", result["text"])
        self.assertNotIn("日期表需要补填", result["text"])

    def test_unusable_shared_config_is_said_in_the_message(self):
        error = shop_followup_config.FollowupConfigError("配置文件 shop-followup.json 读不出来")
        with patch("workflow.shop_followup_config.load", side_effect=error):
            result = self.run_check({})
        self.assertEqual(result["noticeCount"], 1)
        self.assertIn("今天没有检查任何店", result["text"])
        self.assertIn("配置写错：配置文件 shop-followup.json 读不出来", result["text"])

    def test_one_reason_is_spelled_out_once_a_week_and_named_in_other_messages(self):
        bad, name = SHOPS[1], NAMES[1]
        line = f"{name}：配置写错，"

        def check(day, hour=13, jd=flat):
            run_id = f"run-{uuid4()}"
            sources = four_shops(day, {key: [] for key in SHOPS}, jd=jd)
            result = service.check(run_id, datetime(day.year, day.month, day.day, hour, tzinfo=service.SHANGHAI),
                                   [], sources)
            service.settle(run_id)
            return result["text"]

        monday = date(2026, 8, 17)
        with disabled_accounts(bad):
            self.assertIn(line, check(monday))
            self.assertEqual(check(monday, hour=18), "")
            self.assertEqual(check(monday + timedelta(days=1)), "")  # 没有别的事就不为它发消息。
            other = check(monday + timedelta(days=2), jd=falling)  # 别的店有事时带一行。
            self.assertIn(f"配置写错，没查：{name}", other)
            self.assertNotIn(line, other)
            self.assertNotIn(f"还没查完（18:00 再查）：{name}", other)
            self.assertIn(line, check(monday + timedelta(days=7)))

        read = shop_followup_config._read

        def another_reason(file):
            value = json.loads(json.dumps(read(file)))
            if file == "shop-followup.json":
                value["shops"][1]["erpChannel"] = ""
            return value

        with patch("workflow.shop_followup_config._read", another_reason):
            self.assertIn(f"{line}今天没查。店铺 {bad} 缺少吉客云店名或渠道名", check(monday + timedelta(days=8)))

    def test_when_no_shop_can_be_checked_the_reason_is_said_every_day(self):
        def check(day, hour=13):
            run_id = f"run-{uuid4()}"
            result = service.check(run_id, datetime(2026, 8, day, hour, tzinfo=service.SHANGHAI), [], {})
            service.settle(run_id)
            return result["text"].count("配置写错，今天没查")

        with disabled_accounts(*SHOPS):
            self.assertEqual(check(17), 4)
            self.assertEqual(check(17, 18), 0)  # 当天说过了。
            self.assertEqual(check(18), 4)

    def test_unusable_shared_config_is_said_once_a_day_unless_the_reason_changes(self):
        def check(day, hour, reason="读不出来", sent=True):
            run_id = f"run-{uuid4()}"
            error = shop_followup_config.FollowupConfigError(reason)
            with patch("workflow.shop_followup_config.load", side_effect=error):
                result = service.check(run_id, datetime(2026, 8, day, hour, tzinfo=service.SHANGHAI), [], {})
            if sent:
                service.settle(run_id)
            else:
                service.reconcile([{"runId": run_id, "status": "failed"}])
            return result["noticeCount"]

        self.assertEqual(check(20, 13, sent=False), 1)
        self.assertEqual(check(20, 18), 1)  # 没发出去的补发。
        self.assertEqual(check(20, 19), 0)
        self.assertEqual(check(20, 20, reason="rules 写错了"), 1)
        self.assertEqual(check(21, 13), 1)


class ShopDifferenceTextTests(SimpleTestCase):
    def test_a_shop_without_promotion_data_never_says_it_did_not_arrive(self):
        facts = {**make_facts(date(2026, 8, 20), jd=falling), "hasPromotion": False}
        facts["netshop"]["promotion"] = []
        causes = rules.build_causes("sales_mom", facts, date(2026, 8, 19), {})
        promotion = next(cause for cause in causes if cause["id"] == "promotion")
        self.assertEqual((promotion["state"], promotion["note"]), ("missing", "没有数据"))
        self.assertIn("· 推广花费：没有数据", text.cause_lines(causes, True))
        self.assertNotIn("推广", text.summary_text("sales_mom", causes))

    def test_nothing_on_the_watch_list_means_not_checked(self):
        day = date(2026, 8, 20)
        facts = make_facts(day)
        facts["inventory"]["items"] = []
        stock = rules.stock_window(facts, day, day - timedelta(days=1), set())
        self.assertEqual(stock["state"], "not_covered")
        line, tag = shop_followup_page._stock_row(stock, False)
        self.assertEqual((line, tag["label"]), ("在卖的货都不在广东仓监控清单里，缺货没查", "没查"))

    def test_last_year_too_small_to_compare(self):
        row = {"state": "done", "current": 6_000_000, "previous": 92_800, "dropBp": -614_300, "met": False}
        line, tag = shop_followup_page._sales_row("sales_yoy", row, False)
        self.assertIn("去年同期只有 928 元，差得太多，不比", line)
        self.assertNotIn("%", line)
        self.assertEqual(tag["label"], "没法比")
        empty = {"state": "not_comparable", "current": 6_000_000, "previous": 0}
        self.assertIn("去年同期没有发货，没法比", shop_followup_page._sales_row("sales_yoy", empty, False)[0])


class ReadBudgetTests(SimpleTestCase):
    def test_a_slow_shop_only_uses_its_own_share_of_the_time(self):
        clock, limits = [0.0], []

        def netshop(shop, _as_of, _principal, deadline):
            limits.append((shop["storeKey"], deadline - clock[0]))
            if shop["storeKey"] == "a":
                clock[0] = deadline  # 第一家把自己的时间用光。
                raise TimeoutError
            return {}

        with patch.object(shop_followup_reads.time, "monotonic", lambda: clock[0]), \
                patch.object(shop_followup_reads, "netshop", netshop), \
                patch.object(shop_followup_reads, "sales", lambda *_args: {}), \
                patch.object(shop_followup_reads, "inventory", lambda *_args: {}):
            facts = shop_followup_reads.read_all([{"storeKey": key} for key in "abcd"], date(2026, 8, 19), 3, None)
        self.assertIsNone(facts["a"]["netshop"])
        self.assertEqual(facts["b"]["netshop"], {})
        self.assertEqual(limits, [("a", 25.0), ("b", 25.0), ("c", 37.5), ("d", 75.0)])


class PageTextTests(SimpleTestCase):
    def test_missing_and_calendar_rows(self):
        day = date(2026, 11, 20)
        missing = rules.window("sales_mom", rules.sales_series(
            {"netshop": {"overview": make_facts(day)["netshop"]["overview"][:-1]}, "sales": None}),
            day - timedelta(days=1), 20)
        line, tag = shop_followup_page._sales_row("sales_mom", missing, False)
        self.assertEqual((tag["label"], missing["latestDate"]), ("缺数", "2026-11-18"))
        self.assertIn("京东交易概况缺 11 月 19 日，没有判断", line)
        dropped = {"state": "done", "current": 700_000, "previous": 1_000_000, "dropBp": 3000, "met": True,
                   "skipped": ["双11 回落期"]}
        line, tag = shop_followup_page._sales_row("sales_mom", dropped, False)
        self.assertEqual(tag["label"], "大促回落期（只列数字）")
        self.assertTrue(line.endswith("少 30%。双11 回落期，只列数字，不开新问题"), line)
        self.assertEqual(shop_followup_page._sales_row("sales_mom", dropped, True)[1]["label"], "有问题")


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class ApiTests(TestCase):
    def setUp(self):
        self.enterContext(only(STORE))
        WorkflowOperationsWriteAuthority.objects.filter(id=1).update(status="postgres")

    def post(self, url, payload, request_id, role="admin"):
        body = json.dumps(payload, ensure_ascii=False).encode()
        return self.client.post(url, data=body, content_type="application/json; charset=utf-8",
                                headers=signed_headers(url, method="POST", body=body, request_id=request_id, role=role))

    def test_check_settle_read_and_ignore(self):
        payload = {"runId": "run-1", "scheduledAt": "2026-08-20T13:00:00+08:00", "deliveries": []}
        with patch("workflow.shop_followup_reads.read_all",
                   return_value={STORE: make_facts(date(2026, 8, 20), jd=falling)}):
            first = self.post("/api/workflow/shop-followup/check", payload, "shop-followup-check-run-1")
            replay_response = self.post("/api/workflow/shop-followup/check", payload, "shop-followup-check-run-1")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(replay_response.json(), first.json())
        self.assertEqual(ShopFollowupNotice.objects.count(), 1)
        settled = self.post("/api/workflow/shop-followup/settle", {"runId": "run-1", "outcome": "sent"}, "settle-1")
        self.assertEqual(settled.json(), {"sent": 1})

        url = "/api/workflow/shop-followup?view=open"
        read = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(read.status_code, 200, read.content)
        item = read.json()["issues"][0]
        self.assertEqual((item["notice"], read.json()["today"]["complete"]), ("sent", True))

        rows = read.json()["today"]["rows"]
        self.assertEqual([row["label"] for row in rows], ["比前 7 天", "比去年同期", "缺货"])
        self.assertEqual(rows[0]["tag"]["label"], "有问题")
        self.assertIn("只查监控清单内的 2 个 SKU", rows[2]["text"])
        self.assertEqual((item["title"], item["noticeLabel"], read.json()["openCount"]), ("比前 7 天少卖", "已发", 1))
        self.assertIn("竞品：还没给这家店选竞品，查不了", item["unknown"])
        self.assertTrue(item["history"][0].endswith(f"发现，首次：{item['first']}"))
        limited = self.client.get(url, headers=signed_headers(url, role="operator", scope={"platforms": ["京东"]}))
        self.assertEqual(limited.status_code, 403)

        mark = f"/api/workflow/shop-followup/issues/{item['id']}/feedback"
        marked = self.post(mark, {"version": item["version"], "value": "useful"}, "f-1")
        self.assertEqual(marked.status_code, 200, marked.content)
        self.assertTrue(marked.json()["markNote"].startswith("Test Admin "), marked.json()["markNote"])
        item = {**item, "version": marked.json()["version"]}

        action = f"/api/workflow/shop-followup/issues/{item['id']}/ignore"
        denied = self.post(action, {"version": item["version"], "reason": "清仓中"}, "i-0", role="viewer")
        self.assertEqual(denied.status_code, 403)
        stale = self.post(action, {"version": item["version"] - 1, "reason": "清仓中"}, "i-1")
        self.assertEqual(stale.status_code, 409)
        done = self.post(action, {"version": item["version"], "reason": "清仓中"}, "i-2")
        self.assertEqual((done.status_code, done.json()["status"]), (200, "ignored"))


def _batch(batch_id: str, source: str, dataset: str, shop_name: str, platform="京东",
           completed_at="2026-08-20T02:00:00.000Z", **extra):
    NetshopImportBatch.objects.create(
        id=batch_id, source=source, dataset=dataset, platform=platform, shop_name=shop_name, file_name="t.xlsx",
        file_size_bytes=1, file_hash=batch_id, raw_file_hash="h", content_hash="h", scope_key=batch_id,
        status="completed", created_at="2026-08-20T02:00:00.000Z", completed_at=completed_at,
        **extra)


def _row(key: str, batch_id: str, source: str, dataset: str, shop_name: str, platform="京东", **extra):
    NetshopRow.objects.create(
        source_row_key=key, source_row_hash=key, first_import_batch_id=batch_id, last_import_batch_id=batch_id,
        source_row_number=1, source=source, dataset=dataset, platform=platform, shop_name=shop_name,
        created_at="2026-08-20", updated_at="2026-08-20", **extra)


class TmallReadTests(TestCase):
    """天猫没有全店概况：按商品相加；缺天不补 0，整天为空的字段是 None。"""

    SHOP = "天猫-店"

    def add(self, key, day, spu, amount, visitors=10, buyers=1, name="商用开水器", batch="daily"):
        _row(key, batch, "tmall_product_daily", "spu_daily", self.SHOP, "天猫", business_date=day, spu_id=spu,
             product_name=name, transaction_amount_cents=amount or 0, visitors=visitors or 0,
             transaction_customers=buyers or 0,
             metrics_json={"transactionAmountCents": amount, "visitors": visitors, "transactionCustomers": buyers})

    def test_days_are_summed_over_products_and_gaps_stay_gaps(self):
        _batch("daily", "tmall_product_daily", "spu_daily", self.SHOP, "天猫")
        _batch("late", "tmall_product_daily", "spu_daily", self.SHOP, "天猫", "2026-08-21T02:00:00.000Z")
        _batch("old", "tmall_product_master", "product_master", self.SHOP, "天猫", snapshot_date="2026-08-01")
        _batch("master", "tmall_product_master", "product_master", self.SHOP, "天猫", snapshot_date="2026-08-19")
        self.add("a1", "2026-08-17", "1", 5000)
        self.add("a2", "2026-08-17", "2", 3000, visitors=None, buyers=None, name="补差价链接", batch="late")
        self.add("b1", "2026-08-19", "1", None, visitors=None, buyers=2)  # 整天没有金额和访客。
        self.add("EXCL|1", "2026-08-17", "1", -1000, visitors=-1, buyers=-1)
        self.add("EXCL|2", "2026-08-19", "1", -1000, visitors=-1, buyers=-1)
        _row("m0", "old", "tmall_product_master", "product_master", self.SHOP, "天猫", spu_id="1",
             product_name="旧名字", metrics_json={"itemPriceCents": 1})
        _row("m1", "master", "tmall_product_master", "product_master", self.SHOP, "天猫", spu_id="1",
             product_name="开水器 60 升", metrics_json={"itemPriceCents": 218_000}, raw_json={})
        NetshopDataRevision.objects.get_or_create(domain="netshop", defaults={"revision": 0, "source_digest": "0" * 64})
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest="1" * 64)

        facts = netshop_facts.read_facts("天猫", self.SHOP, date(2026, 8, 19))
        self.assertEqual(facts["overviewLabel"], "天猫商品支付合计")
        first, last = facts["overview"]  # 8-18 没有行，不返回。
        self.assertEqual((first["date"], first["amountCents"], first["visitors"], first["buyers"], first["exclCents"]),
                         ("2026-08-17", 7000, 9, 0, -1000))
        self.assertEqual(first["completedAt"], "2026-08-21T02:00:00.000Z")
        self.assertEqual((last["date"], last["amountCents"], last["visitors"], last["buyers"]),
                         ("2026-08-19", None, None, 1))
        self.assertEqual(facts["skuDays"], ["2026-08-17", "2026-08-19"])
        self.assertEqual(facts["masterSnapshotDate"], "2026-08-19")
        main, extra = facts["skus"]
        self.assertEqual(
            (main["skuId"], main["productName"], main["merchantCode"], main["priceCents"], main["productStatus"],
             main["isService"], main["amount30Cents"]),
            ("1", "开水器 60 升", None, 218_000, None, False, 3000))
        self.assertEqual((extra["productName"], extra["priceCents"], extra["isService"]), ("补差价链接", None, True))
        self.assertEqual((main["offSale"], extra["offSale"]), (False, True))
        # 京东的返回不多字段。
        self.assertNotIn("overviewLabel", netshop_facts.read_facts("京东", "店", date(2026, 8, 19)))

    def test_shipped_products_are_listed_only_when_asked(self):
        SalesImportBatch.objects.create(
            id="batch-1", source="test", file_name="s.xlsx", file_size_bytes=1, file_hash="f" * 64,
            sheet_name="s", status="completed", created_at="2026-08-20T02:00:00+00:00",
            completed_at="2026-08-20T02:00:00+00:00")
        shop = {"shop_name": "店甲", "channel": "天猫-店甲", "platform": "天猫"}
        for number, (key, code, day) in enumerate((("a", "A", "2026-08-19"), ("b", "A", "2026-07-21"),
                                                   ("c", "B", "2026-07-20")), start=1):  # 7-20 在 30 天以外。
            make_line(number, key, product_code=code, ship_time=f"{day} 10:00:00", **shop).save()

        query = {"platform": "天猫", "shopName": "店甲", "channel": "天猫-店甲", "asOf": "2026-08-19", "top": 3}
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}):
            def read(**extra):
                path = "/api/sales/shop-followup-facts?" + urlencode({**query, **extra})
                return self.client.get(path, headers=signed_headers(path, role="admin"))

            plain, listed = read(), read(products=1)
            self.assertEqual(read(products=0).status_code, 400)
        self.assertEqual((plain.status_code, listed.status_code), (200, 200), listed.content)
        self.assertNotIn("products", plain.json())
        self.assertEqual([(item["productCode"], item["positiveCents30"]) for item in listed.json()["products"]],
                         [("A", 20_000)])
        self.assertEqual({**listed.json(), "products": None}, {**plain.json(), "products": None})

    def test_the_platform_is_required(self):
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}):
            for extra, status in (({}, 400), ({"platform": "拼多多"}, 400), ({"platform": "天猫"}, 200)):
                path = "/api/netshop/shop-followup-facts?" + urlencode({"shopName": "x", "asOf": "2026-08-19", **extra})
                response = self.client.get(path, headers=signed_headers(path, role="admin"))
                self.assertEqual(response.status_code, status, (extra, response.content))


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class SignedReadTests(TestCase):
    """三个来源走真实接口和签名；只把网络换成测试客户端。"""

    def test_reads_return_the_fields_the_rules_use(self):
        shop = shop_followup_config.load()["shops"][0]
        name = shop["shopName"]
        _batch("overview", "jd_shop_overview", "trade_overview", name)
        _batch("sku", "jd_sku_daily", "sku_daily", name)
        _batch("master", "jd_product_master", "product_master", name, snapshot_date="2026-08-19")
        _row("o1", "overview", "jd_shop_overview", "trade_overview", name, business_date="2026-08-19",
             metrics_json={"transactionAmountCents": 9000, "visitors": 30, "transactionCustomers": 3})
        _row("s1", "sku", "jd_sku_daily", "sku_daily", name, business_date="2026-08-19", sku_id="100",
             transaction_amount_cents=9000)
        _row("EXCL|1", "sku", "jd_sku_daily", "sku_daily", name, business_date="2026-08-19", sku_id="100",
             transaction_amount_cents=-1000)
        _row("m1", "master", "jd_product_master", "product_master", name, sku_id="100", price_cents=500,
             product_name="切片机", raw_json={"SKU商家编码": "A", "商品状态": "上架"})
        # PostgreSQL 要求写网店来源行的事务在写完后推进版本号。
        NetshopDataRevision.objects.get_or_create(domain="netshop", defaults={"revision": 0, "source_digest": "0" * 64})
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest="1" * 64)
        SalesImportBatch.objects.create(
            id="batch-1", source="test", file_name="s.xlsx", file_size_bytes=1, file_hash="f" * 64,
            sheet_name="s", status="completed", created_at="2026-08-20T02:00:00+00:00",
            completed_at="2026-08-20T02:00:00+00:00")
        make_line(1, "a", shop_name=shop["erpShopName"], channel=shop["erpChannel"],
                  ship_time="2026-08-19 10:00:00").save()

        def open_url(request, timeout=None):
            split = urlsplit(request.full_url)
            headers = {key: value for key, value in request.header_items()}
            response = self.client.get(f"{split.path}?{split.query}", headers=headers)
            self.assertEqual(response.status_code, 200, (split.path, response.content))

            class Body:
                def __enter__(inner):
                    return inner

                def __exit__(inner, *_exc):
                    return False

                def read(inner, _limit=None):
                    return response.content

            return Body()

        principal = SimpleNamespace(email="ops@example.test", display_name="Ops", role="admin", scope=None)
        with patch("workflow.shop_followup_reads.urllib.request.urlopen", open_url):
            facts = shop_followup_reads.read_all([shop], date(2026, 8, 19), 3, principal)[shop["storeKey"]]
        overview = facts["netshop"]["overview"][0]
        self.assertEqual((overview["amountCents"], overview["exclCents"]), (8000, -1000))
        sku = facts["netshop"]["skus"][0]
        self.assertEqual((sku["merchantCode"], sku["priceCents"], sku["amount30Cents"]), ("A", 500, 8000))
        self.assertEqual(facts["sales"]["current"][0]["positiveCents"], 10_000)
        self.assertEqual(rules.sales_series(facts)["erp"][date(2026, 8, 19)]["amountCents"], 10_000)
        self.assertNotIn("orderNo", json.dumps(facts["sales"]["topOrders"]))
        self.assertEqual(facts["inventory"]["items"], [])

    def test_jd_shop_followup_reads_shangjia_sku_field(self):
        from netshop import shop_followup_facts
        shop = shop_followup_config.load()["shops"][0]
        name = shop["shopName"]
        _batch("sku2", "jd_sku_daily", "sku_daily", name)
        _batch("master2", "jd_product_master", "product_master", name, snapshot_date="2026-08-20")
        _row("s2", "sku2", "jd_sku_daily", "sku_daily", name, business_date="2026-08-19", sku_id="200",
             transaction_amount_cents=5000)
        _row("s3", "sku2", "jd_sku_daily", "sku_daily", name, business_date="2026-08-19", sku_id="201",
             transaction_amount_cents=3000)
        _row("m2", "master2", "jd_product_master", "product_master", name, sku_id="200", price_cents=800,
             product_name="切片机POP", raw_json={"商家SKU": "ZG-GJ-801-005", "商品状态": "上架"})
        _row("m3", "master2", "jd_product_master", "product_master", name, sku_id="201", price_cents=900,
             product_name="切片机空码", raw_json={"商家SKU": "--", "商品状态": "上架"})
        NetshopDataRevision.objects.get_or_create(domain="netshop", defaults={"revision": 0, "source_digest": "0" * 64})
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest="2" * 64)

        facts = shop_followup_facts.read_facts("京东", name, date(2026, 8, 19))
        by_sku = {item["skuId"]: item["merchantCode"] for item in facts["skus"]}
        self.assertEqual(by_sku["200"], "ZG-GJ-801-005")
        self.assertIsNone(by_sku["201"])
