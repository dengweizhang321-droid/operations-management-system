from __future__ import annotations

import json
import urllib.error
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from django.test import SimpleTestCase, TestCase

from finance.models import FinanceLine, FinanceMonth
from netshop.tests.test_jzt_advice_facts import ad, batch, bump_revision, row, sku
from sales.tests.factories import TEST_SECRET, signed_headers
from workflow import jzt_advice

AS_OF = date(2026, 12, 28)
CONFIG = jzt_advice.load_config()
VALUES = CONFIG["rules"]
CUT, EQUIPMENT = (shop["shopName"] for shop in CONFIG["shops"])
LINE = {"low": 7.2, "high": 9.9, "months": ["2026-09", "2026-10", "2026-11"], "note": "", "state": "ok"}
NO_LINE = {"low": None, "high": None, "months": [], "note": "财报只到 8 月，没算保本线", "state": "missing"}
LOSING = {**NO_LINE, "note": "这家店不算推广也在亏，没有保本线", "state": "losing"}


def month_metrics(margin, returns, variable, other, net=1_000_000_00):
    """按“毛利率、退货率、推广以外销售费用率、其他费用率”造一个月的财报指标。"""
    gross = 10_000_000_00
    return {
        "grossSalesCents": gross, "returnAmountCents": -round(gross * returns), "netSalesCents": net,
        "grossProfitCents": round(net * margin), "sellingExpenseCents": round(net * (variable + 0.1)),
        "promotionExpenseCents": round(net * 0.1), "otherExpenseCents": round(net * other),
    }


def three(metrics, months=("2026-09", "2026-10", "2026-11")):
    return [(month, metrics) for month in months]


def product(spu="P1", spend=100_000, gmv=0, orders=0, recent=5_000, on_sale=True, codes=("A",), name="切菜机",
            days=30, price=100_000):
    return {
        "spuId": spu, "productName": name, "skuCount": 1, "merchantCodes": list(codes), "codeMissing": False,
        "onSale": on_sale, "spendCents": spend, "gmvCents": gmv, "orders": orders, "recentSpendCents": recent,
        "spendDays": days, "minPriceCents": price,
    }


def stock_item(code="A", available=100, risk="normal", turnover=30, **extra):
    return {"productCode": code, "productName": f"货品{code}", "availableQuantity": available, "autoRisk": risk,
            "turnoverDays": turnover, "leadDays": 10, "outbound30dQuantity": 30, "riskOverride": None,
            "replenishmentPlanStatus": None, **extra}


def stock(*items, day="2026-12-28"):
    return jzt_advice.stock_view({"sync": {"inventoryAsOf": day}, "items": list(items)}, AS_OF)


def facts(products=(), missing=(), recent_missing=(), master="2026-12-28", unassigned=0, next_day=29):
    return {
        "window": {"start": "2026-11-14", "end": "2026-12-13", "missingDays": list(missing)},
        "recent": {"start": "2026-12-21", "end": "2026-12-27", "missingDays": list(recent_missing)},
        "masterSnapshotDate": master, "products": list(products), "nextDayDates": next_day,
        "unassigned": {"spendCents": unassigned, "gmvCents": 0, "orders": 0, "recentSpendCents": 0,
                       "unmappedSkuCount": 0, "unmappedSpendCents": 0},
    }


class BreakevenTests(SimpleTestCase):
    def line(self, months):
        return jzt_advice.breakeven(months, VALUES, AS_OF)

    def test_three_months_are_summed_and_match_the_design_figures(self):
        cut = self.line(three(month_metrics(0.468, 0.174, 0.301, 0.045)))
        equipment = self.line(three(month_metrics(0.471, 0.141, 0.301, 0.045)))
        self.assertEqual((cut["low"], cut["high"], cut["state"], cut["note"]), (7.2, 9.9, "ok", ""))
        self.assertEqual((equipment["low"], equipment["high"]), (6.8, 9.3))
        self.assertEqual(cut["months"], ["2026-09", "2026-10", "2026-11"])
        # 合计算，不是各月比率的平均：大月的毛利率说了算。
        uneven = self.line([("2026-09", month_metrics(0.6, 0.1, 0.2, 0.01, net=9_000_000_00)),
                            ("2026-10", month_metrics(0.4, 0.1, 0.2, 0.01, net=500_000_00)),
                            ("2026-11", month_metrics(0.4, 0.1, 0.2, 0.01, net=500_000_00))])
        self.assertEqual(uneven["low"], round(1 / (0.9 * 0.38), 1))

    def test_no_line_is_guessed_when_the_finance_data_cannot_support_one(self):
        good = month_metrics(0.468, 0.174, 0.301, 0.045)
        for months, note in (
                (None, "财报读取失败，没算保本线"),
                (three(None), "财报里没有这家店最近几个月的数，没算保本线"),
                (three(good, ("2026-06", "2026-07", "2026-08")), "财报只到 8 月，没算保本线"),
                ([("2026-09", None), ("2026-10", good), ("2026-11", good)], "这家店的财报不足 3 个月，没算保本线"),
        ):
            line = self.line(months)
            self.assertEqual((line["low"], line["high"], line["state"], line["note"]), (None, None, "missing", note))
        # 9 月距 12 月正好 3 个月，还能用。
        self.assertEqual(self.line(three(good, ("2026-07", "2026-08", "2026-09")))["state"], "ok")

    def test_a_month_missing_a_cost_row_gives_no_line(self):
        # 财报接口把缺的行当成 0：照算的话保本线会偏低或偏高，结论能反过来。
        good = month_metrics(0.468, 0.174, 0.301, 0.045)
        for field, label in (("sellingExpenseCents", "销售费用"), ("promotionExpenseCents", "推广费"),
                             ("otherExpenseCents", "其他费用"), ("returnAmountCents", "退货额")):
            line = self.line([("2026-09", good), ("2026-10", good), ("2026-11", {**good, field: 0})])
            self.assertEqual((line["low"], line["high"], line["state"], line["note"]),
                             (None, None, "missing", f"财报缺 11 月的{label}，数据不足，没算保本线"))
        line = self.line([("2026-09", {**good, "otherExpenseCents": 0}), ("2026-10", good),
                          ("2026-11", {**good, "sellingExpenseCents": 0, "promotionExpenseCents": 0})])
        self.assertEqual(line["note"], "财报缺 9 月的其他费用；11 月的销售费用、推广费，数据不足，没算保本线")

    def test_losing_before_promotion_and_no_room_for_other_costs(self):
        losing = self.line(three(month_metrics(0.3, 0.1, 0.35, 0.02)))
        self.assertEqual((losing["low"], losing["state"]), (None, "losing"))
        thin = self.line(three(month_metrics(0.35, 0.1, 0.3, 0.08)))
        self.assertEqual((thin["high"], thin["state"]), (None, "ok"))
        self.assertEqual(thin["low"], round(1 / (0.9 * 0.05), 1))
        self.assertIn("不建议加", thin["note"])


class ClassifyTests(SimpleTestCase):
    def kind(self, item, code="normal", line=LINE, average=5_000):
        verdict = jzt_advice.classify(item, code, average, line, VALUES)
        return None if verdict is None else verdict[0]

    def test_first_matching_rule_wins(self):
        losing = product(spend=100_000, gmv=310_000, orders=9)
        self.assertEqual(jzt_advice.classify(losing, "normal", 5_000, LINE, VALUES), ("reduce", "ROI 3.1，保本要 7.2"))
        self.assertEqual(jzt_advice.classify(losing, "hold", 5_000, LINE, VALUES),
                         ("stock_hold", "快断货，补货到之前先别加；推广也在亏（ROI 3.1，保本要 7.2）"))
        self.assertEqual(jzt_advice.classify(product(spend=84_600), "normal", 5_000, LINE, VALUES),
                         ("reduce", "花了 846 元，没有成交"))
        self.assertEqual(self.kind(product(spend=100_000, gmv=720_000, orders=9)), "unclear")  # 等于低线不减。
        self.assertEqual(self.kind(product(spend=29_999, gmv=30_000, orders=1)), "unclear")
        self.assertEqual(self.kind(product(spend=19_999, gmv=30_000, orders=1)), None)
        self.assertEqual(self.kind(product(spend=20_000, gmv=237_600, orders=5)), "add")  # 11.9 ≥ 9.9 × 1.2。
        self.assertEqual(self.kind(product(spend=20_000, gmv=235_000, orders=5)), "unclear")
        self.assertEqual(jzt_advice.classify(product(spend=20_000, gmv=400_000, orders=4), "normal", 5_000, LINE,
                                             VALUES), ("unclear", "单数不到 5，看不准"))

    def test_zero_orders_needs_both_floors(self):
        self.assertEqual(self.kind(product(spend=20_000), average=6_666), "reduce")
        self.assertEqual(self.kind(product(spend=20_000), average=6_700), "unclear")  # 不到平均每单花费 3 倍。
        self.assertEqual(self.kind(product(spend=20_000), average=None), "reduce")
        self.assertEqual(self.kind(product(spend=19_999), average=None), None)

    def test_inactive_products_are_not_told_to_change(self):
        stopped = product(spend=100_000, gmv=310_000, orders=9, recent=1_999)
        self.assertEqual(self.kind(stopped), "unclear")
        self.assertEqual(self.kind(stopped, "hold"), "unclear")

    def test_add_is_only_written_as_stocked_when_stock_is_normal(self):
        strong = product(spend=20_000, gmv=400_000, orders=9)
        self.assertEqual(self.kind(strong, "hold"), "stock_hold")
        for code, reason in (("normal", "ROI 高出保本线不少，库存也够"), ("unknown", "库存没查到，加之前先看库存"),
                             ("unread", "库存没读到，加之前先看库存")):
            self.assertEqual(jzt_advice.classify(strong, code, 5_000, LINE, VALUES), ("add", reason))
        self.assertNotEqual(self.kind(product(spend=20_000, gmv=400_000, orders=9, on_sale=False)), "add")

    def test_off_shelf_product_that_still_spends(self):
        gone = product(spend=1_000, on_sale=False, recent=2_000)
        self.assertEqual(jzt_advice.classify(gone, "hold", 5_000, LINE, VALUES), ("reduce", "已下架，还在花钱"))
        self.assertEqual(self.kind(gone, line=NO_LINE), "reduce")
        self.assertIsNone(self.kind(gone, line=LOSING))

    def test_without_a_line_only_zero_orders_and_stock_holds_remain(self):
        self.assertEqual(self.kind(product(spend=20_000), line=NO_LINE), "reduce")
        self.assertEqual(self.kind(product(spend=100_000, gmv=10_000, orders=1), line=NO_LINE), None)
        self.assertEqual(self.kind(product(spend=20_000, gmv=900_000, orders=9), line=NO_LINE), None)
        self.assertEqual(self.kind(product(spend=20_000, gmv=900_000, orders=9), "hold", line=NO_LINE), "stock_hold")
        # 不算推广也在亏的店：减和加都不出。
        self.assertEqual(self.kind(product(spend=20_000), line=LOSING), None)
        self.assertEqual(self.kind(product(spend=20_000), "hold", line=LOSING), "stock_hold")

    def test_a_product_with_few_spend_days_is_not_judged(self):
        few = "数据不足，先不判断（30 天里只有 2 天花过钱）"
        for item in (product(spend=24_000, days=2),                                  # 没成交。
                     product(spend=32_000, gmv=38_400, orders=1, days=2),            # ROI 1.2。
                     product(spend=24_000, gmv=319_200, orders=6, days=2)):          # ROI 13.3。
            self.assertEqual(jzt_advice.classify(item, "normal", 4_000, LINE, VALUES), ("unclear", few))
        self.assertEqual(self.kind(product(spend=32_000, gmv=38_400, orders=1, days=6)), "unclear")
        self.assertEqual(self.kind(product(spend=32_000, gmv=38_400, orders=1, days=7)), "reduce")
        self.assertEqual(self.kind(product(spend=20_000, gmv=237_600, orders=5, days=7)), "add")
        # 快断货照样提醒先别加，但不顺带下“推广在亏”的结论。
        self.assertEqual(jzt_advice.classify(product(spend=100_000, gmv=310_000, orders=9, days=2), "hold", 5_000,
                                             LINE, VALUES), ("stock_hold", "快断货，补货到之前先别加"))
        # 不够金额门槛的照旧不列；已下架还在花钱不看天数。
        self.assertIsNone(self.kind(product(spend=19_999, days=2)))
        self.assertEqual(self.kind(product(spend=1_000, on_sale=False, days=1)), "reduce")

    def test_losing_needs_room_for_late_orders(self):
        def verdict(item, code="normal", line=LINE):
            return jzt_advice.classify(item, code, 5_000, line, VALUES)

        watch = ("unclear", "ROI 5.0，低于保本线 7.2，可能在亏，先观察")
        self.assertEqual(verdict(product(spend=100_000, gmv=500_000, orders=9)), watch)
        # ROI 4.5 乘 1.6 正好是 7.2，不算“仍低于”；4.4 才减。
        self.assertEqual(verdict(product(spend=100_000, gmv=450_000, orders=9))[0], "unclear")
        self.assertEqual(verdict(product(spend=100_000, gmv=440_000, orders=9)), ("reduce", "ROI 4.4，保本要 7.2"))
        # 乘 1.6 不够，但再多一单就过线：单数少的先观察。
        self.assertEqual(verdict(product(spend=30_000, gmv=120_000, orders=1))[0], "unclear")
        self.assertEqual(verdict(product(spend=100_000, gmv=500_000, orders=9), "hold"),
                         ("stock_hold", "快断货，补货到之前先别加"))

    def test_zero_orders_also_needs_a_fifth_of_the_lowest_price(self):
        def verdict(item, code="normal", line=LINE):
            return jzt_advice.classify(item, code, 5_000, line, VALUES)

        cheap = product(spend=21_100, price=209_900)
        short = ("unclear", "没有成交，花费还不到最低售价的 20%，可能在亏，先观察")
        self.assertEqual(verdict(cheap), short)
        self.assertEqual(verdict(product(spend=41_979, price=209_900)), short)
        self.assertEqual(verdict(product(spend=41_980, price=209_900)), ("reduce", "花了 420 元，没有成交"))
        self.assertEqual(verdict(product(spend=90_000, price=None)),
                         ("unclear", "没有成交，查不到售价，可能在亏，先观察"))
        self.assertEqual(verdict(cheap, "hold"), ("stock_hold", "快断货，补货到之前先别加"))
        # 没有保本线时这些商品也不能直接消失；本来就亏的店仍只列快断货的。
        self.assertEqual(verdict(cheap, line=NO_LINE), short)
        self.assertIsNone(verdict(cheap, line=LOSING))

    def test_missing_recent_days_are_not_read_as_hardly_spending(self):
        def verdict(item, gap, line=LINE):
            return jzt_advice.classify(item, "normal", 5_000, line, VALUES, gap)

        idle = product(spend=100_000, gmv=100_000, orders=9, recent=0)
        self.assertEqual(verdict(idle, 2), ("unclear", "近 7 天几乎没花，先不动"))
        self.assertEqual(verdict(idle, 3), ("unclear", "近 7 天缺 3 天数据，看不准"))
        self.assertEqual(verdict(product(spend=100_000, recent=0), 6),
                         ("unclear", "没有成交，近 7 天缺 6 天数据，看不准"))
        self.assertEqual(verdict(product(spend=100_000, recent=0, on_sale=False), 6),
                         ("unclear", "已下架，近 7 天缺 6 天数据，看不准"))
        # 有数的几天已经花够了的，照常判断。
        self.assertEqual(verdict(product(spend=100_000, gmv=100_000, orders=9), 6)[0], "reduce")
        report = jzt_advice.shop_report(
            CUT, facts([idle], recent_missing=[f"2026-12-{day}" for day in range(10, 16)]), LINE, stock(), VALUES)
        self.assertEqual([item["reason"] for item in report["items"]], ["近 7 天缺 6 天数据，看不准"])

    def test_sales_without_an_order_line_are_not_called_no_sales(self):
        def verdict(item, code="normal", line=LINE):
            return jzt_advice.classify(item, code, 5_000, line, VALUES)

        odd = product(spend=100_000, gmv=500_000, orders=0)
        watch = ("unclear", "有成交额，成交单却是 0，看不准")
        self.assertEqual(verdict(odd), watch)
        self.assertEqual(verdict(odd, line=NO_LINE), watch)
        self.assertEqual(verdict(odd, "hold"), ("stock_hold", "快断货，补货到之前先别加"))

    def test_without_a_high_line_nothing_is_added(self):
        line = {**LINE, "high": None}
        self.assertEqual(self.kind(product(spend=20_000, gmv=900_000, orders=9), line=line), "unclear")
        self.assertEqual(self.kind(product(spend=100_000, gmv=10_000, orders=1), line=line), "reduce")


class StockTests(SimpleTestCase):
    def of(self, codes, view, missing=False):
        return jzt_advice.stock_of({**product(codes=codes), "codeMissing": missing}, view)

    def test_unknown_is_never_normal(self):
        view = stock(stock_item("A"), stock_item("N", leadDays=None, risk="unknown"))
        self.assertEqual(self.of(("A",), view), ("normal", "正常"))
        for codes in (("A", "B"), ("N",), ()):
            self.assertEqual(self.of(codes, view)[0], "unknown", codes)
        self.assertEqual(self.of(("A",), view, missing=True)[0], "unknown")

    def test_each_short_state_holds_and_names_the_code(self):
        view = stock(stock_item("A"), stock_item("U", available=12, risk="urgent", turnover=6),
                     stock_item("Z", available=0, risk="urgent"),
                     stock_item("P", available=3, risk="urgent", replenishmentPlanStatus="confirmed",
                                replenishmentQuantity=50))
        self.assertEqual(self.of(("U",), view), ("hold", "可用 12 台，够卖 6 天"))
        self.assertEqual(self.of(("A", "U"), view), ("hold", "货品U 可用 12 台，够卖 6 天"))
        self.assertEqual(self.of(("Z",), view), ("hold", "没货了（可用 0）"))
        self.assertEqual(self.of(("P",), view)[0], "hold")
        self.assertEqual(self.of(("U", "Z", "P"), view)[1][-8:], " 等 3 个规格")

    def test_a_warning_or_an_empty_shelf_is_never_stocked_enough(self):
        view = stock(stock_item("W", available=8, risk="warning", turnover=12),
                     stock_item("H", available=0, risk="no_stock", turnover=0, riskOverride="healthy"),
                     stock_item("U", available=3, risk="urgent", turnover=1, riskOverride="healthy"),
                     stock_item("M", available=50, riskOverride="warning"),
                     stock_item("E", available=None, riskOverride="healthy"),
                     stock_item("OK", available=80, riskOverride="healthy"))
        for code in ("W", "H", "U", "M"):
            self.assertEqual(self.of((code,), view)[0], "hold", code)
        self.assertEqual(self.of(("W",), view)[1], "可用 8 台，够卖 12 天")
        self.assertEqual(self.of(("H",), view)[1], "没货了（可用 0）")
        self.assertEqual(self.of(("E",), view)[0], "unknown")
        self.assertEqual(self.of(("OK",), view), ("normal", "正常"))

    def test_old_or_missing_inventory_is_unread(self):
        self.assertFalse(stock(stock_item("A"), day="2026-12-26")["usable"])
        self.assertTrue(stock(stock_item("A"), day="2026-12-27")["usable"])
        self.assertEqual(self.of(("A",), jzt_advice.stock_view(None, AS_OF))[0], "unread")


class ReportTests(SimpleTestCase):
    def report(self, data, line=LINE, view=None, name=CUT):
        return jzt_advice.shop_report(name, data, line, view or stock(stock_item("A")), VALUES)

    def test_not_enough_promotion_data_gives_no_advice(self):
        strong = [product(spend=20_000, gmv=400_000, orders=9)]
        three_days = ["2026-12-03", "2026-12-04", "2026-12-05"]
        for data, reason in (
                (None, "京准通数据读取失败"),
                (facts(strong, missing=three_days + ["2026-12-07"]),
                 "京准通数据缺 4 天（12 月 3 日–5 日、12 月 7 日）"),
                (facts(strong, recent_missing=[f"2026-12-{day}" for day in range(21, 28)]), "近 7 天没有京准通数据"),
                (facts(strong, master=None), "缺京东商品主数据"),
        ):
            report = self.report(data)
            self.assertEqual((report["state"], report["items"], report["total"]), ("missing", [], None))
            self.assertIn(reason, report["notes"][0])
        report = self.report(facts(strong, missing=three_days, recent_missing=["2026-12-27"]))
        self.assertEqual((report["state"], len(report["items"])), ("done", 1))
        self.assertIn("30 天里缺 12 月 3 日–5 日的京准通数据", "".join(report["notes"]))
        self.assertIn("近 7 天花费缺 12 月 27 日。", report["notes"])

    def test_totals_include_unassigned_spend_and_say_so_above_a_fifth(self):
        report = self.report(facts([product(spend=80_000, gmv=800_000, orders=9)], unassigned=20_000))
        self.assertEqual(report["total"], {"spendCents": 100_000, "orders": 9, "roi": 8.0})
        self.assertEqual(report["unassigned"]["note"], "")
        report = self.report(facts([product(spend=10_000)], unassigned=12_130_00))
        self.assertIn("有 12,130 元（99%）京东没有分到具体商品", report["unassigned"]["note"])

    def test_finance_or_inventory_gaps_make_the_shop_partial(self):
        report = self.report(facts([product(spend=20_000, gmv=400_000, orders=9)]),
                             view=jzt_advice.stock_view(None, AS_OF))
        self.assertEqual((report["state"], report["missing"]), ("partial", ["广东仓库存没读到"]))
        self.assertEqual(report["items"][0]["reason"], "库存没读到，加之前先看库存")
        report = self.report(facts([product(spend=20_000)]), line=NO_LINE)
        self.assertEqual(report["state"], "partial")
        self.assertIn("这周只列没成交的和快断货的", report["notes"][0])
        self.assertNotRegex(json.dumps(report["breakeven"], ensure_ascii=False), r"25|4\.0")


class MessageTests(SimpleTestCase):
    def reports(self, count=9, name="商用切菜机 多功能切丁切粒款式"):
        items = [product(f"R{index}", spend=50_000, gmv=150_000, orders=3, name=f"{name}{index}")
                 for index in range(count)]
        items += [product(f"A{index}", spend=20_000, gmv=400_000, orders=9, name=f"加{index}{name}")
                  for index in range(count)]
        items.append(product("H", spend=40_000, gmv=900_000, orders=9, codes=("U",), name="绞切两用机"))
        view = stock(stock_item("A"), stock_item("U", available=12, risk="urgent", turnover=6))
        return [jzt_advice.shop_report(CUT, facts(items), LINE, view, VALUES),
                jzt_advice.shop_report(EQUIPMENT, facts(), LINE, view, VALUES)]

    def test_full_text_lists_each_group_and_the_footer(self):
        text = jzt_advice.message(self.reports(), jzt_advice.peak_note(facts()["window"]), VALUES["messageTop"])
        self.assertTrue(text.startswith("【每周推广建议】只是建议，系统不会改京准通\n\n" + CUT), text)
        self.assertRegex(text, r"11 月 14 日–12 月 13 日花 [\d,]+ 元，ROI [\d.]+。保本要 7.2，算上管理等费用要 9.9。")
        self.assertIn("建议减（9 个，30 天共花 4,500 元）", text)
        self.assertIn("还有 6 个，在“网店分析 → 推广分析”看。\n先看搜索词", text)
        self.assertIn("先别加（快断货）\n· 绞切两用机：广东仓可用 12 台，够卖 6 天", text)
        self.assertIn("可以考虑加（9 个）", text)
        self.assertIn(f"{EQUIPMENT}\n", text)
        self.assertIn("这周没有要调整的。", text)
        self.assertTrue(text.endswith(
            "保本线用 9–11 月财报的全店平均算，单个商品会有高低。这里看的是 11 月 14 日–12 月 13 日，"
            "其中 29 天的数据是第二天取的，之后补上的成交没算进来，ROI 可能偏低。这 30 天含双 12，ROI 会比平时高。"),
            text[-160:])
        self.assertNotRegex(text, "成熟|算全")

    def test_the_footer_names_each_shop_when_the_next_day_counts_differ(self):
        reports = [jzt_advice.shop_report(name, facts(next_day=days), LINE, stock(), VALUES)
                   for name, days in ((CUT, 29), (EQUIPMENT, 28))]
        self.assertIn(f"这里看的是 11 月 14 日–12 月 13 日，{CUT} 29 天、{EQUIPMENT} 28 天的数据是第二天取的，",
                      jzt_advice.message(reports, "", VALUES["messageTop"]))
        reports = [jzt_advice.shop_report(CUT, facts(next_day=0), LINE, stock(), VALUES)]
        text = jzt_advice.message(reports, "", VALUES["messageTop"])
        self.assertTrue(text.endswith("这里看的是 11 月 14 日–12 月 13 日。"), text[-80:])

    def test_a_long_text_lists_fewer_products_but_keeps_every_count(self):
        reports = self.reports(count=40)
        with patch("workflow.jzt_advice.MESSAGE_LIMIT", 300):
            text = jzt_advice.message(reports, "", VALUES["messageTop"])
        self.assertEqual(sum(1 for line in text.splitlines() if line.startswith("· ")), 3)  # 减、缺货、加各 1 个。
        self.assertIn("还有 39 个", text)

    def test_peak_note_only_for_windows_with_a_promotion(self):
        self.assertEqual(jzt_advice.peak_note({"start": "2026-11-11", "end": "2026-12-10"}),
                         "这 30 天含双 11，ROI 会比平时高。")
        self.assertEqual(jzt_advice.peak_note({"start": "2026-07-01", "end": "2026-07-30"}), "")

    def test_a_wrong_config_is_refused(self):
        for change in ({"shops": []},
                       {"rules": {**VALUES, "windowDays": 14}}, {"rules": {**VALUES, "addMinOrders": "5"}}):
            with patch("workflow.jzt_advice._read", return_value={**CONFIG, **change}):
                with self.assertRaises(jzt_advice.AdviceConfigError, msg=change):
                    jzt_advice.load_config()


def signed_get(client, path, role="admin", scope=None):
    return client.get(path, headers=signed_headers(path, role=role, scope=scope))


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class AccessTests(TestCase):
    PATH = "/api/workflow/jzt-advice?" + urlencode({"asOf": AS_OF.isoformat()})
    ACCESS = "/api/workflow/jzt-advice/access"

    def test_restricted_accounts_are_refused_before_anything_is_read(self):
        scope = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        with patch("workflow.shop_followup_reads._signed_get") as read:
            response = signed_get(self.client, self.PATH, role="operator", scope=scope)
            gate = signed_get(self.client, self.ACCESS, role="operator", scope=scope)
        self.assertEqual((response.status_code, response.json()["code"]), (403, "cost_access_denied"))
        self.assertEqual(gate.json(), {"allowed": False, "shops": []})
        self.assertNotRegex(response.content.decode(), "旗舰店|保本|spuId")
        read.assert_not_called()

    def test_accounts_without_cost_permission_are_refused_once_identity_carries_it(self):
        blind = SimpleNamespace(email="a@example.test", display_name="A", role="operator", scope=None,
                                can_view_cost=False)
        with patch("workflow.jzt_advice_views._principal", return_value=blind), \
                patch("workflow.shop_followup_reads._signed_get") as read:
            response = self.client.get(self.PATH)
            gate = self.client.get(self.ACCESS)
        self.assertEqual((response.status_code, gate.json()), (403, {"allowed": False, "shops": []}))
        read.assert_not_called()

    def test_access_names_the_shops_without_reading_any_data(self):
        with patch("workflow.shop_followup_reads._signed_get") as read:
            response = signed_get(self.client, self.ACCESS, role="viewer")
        self.assertEqual((response.json()["allowed"], response.json()["shops"]), (True, [CUT, EQUIPMENT]))
        other = response.json()["otherShops"]
        self.assertTrue(other and not set(other) & {CUT, EQUIPMENT}, other)
        # 网页代理只认带数据版本的成功响应。
        self.assertRegex(response["X-Workflow-Data-Revision"], r"^\d+:[a-f0-9]{12}$")
        read.assert_not_called()

    def test_bad_conditions_and_unsigned_calls_are_refused(self):
        self.assertEqual(self.client.get(self.PATH).status_code, 401)
        for extra in ({"shopName": "别的店"}, {"asOf": "昨天"}, {"page": "1"}):
            path = "/api/workflow/jzt-advice?" + urlencode(extra)
            self.assertEqual(signed_get(self.client, path).status_code, 400, extra)

    def test_a_broken_config_is_reported(self):
        with patch("workflow.jzt_advice._read", return_value={}):
            response = signed_get(self.client, self.ACCESS)
        self.assertEqual((response.status_code, response.json()["code"]), (503, "config_invalid"))


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class SignedAdviceTests(TestCase):
    """京准通、财报、库存走真实接口和签名；只把网络换成测试客户端。"""

    def setUp(self):
        batch("ad", "jd_promotion", "ad", CUT)
        batch("master", "jd_product_master", "product_master", CUT, snapshot_date="2026-12-28")
        row("m1", "master", "jd_product_master", "product_master", CUT, sku_id="100", spu_id="P1",
            product_name="切菜机", raw_json={"SKU商家编码": "A", "商品状态": "上架"})
        for day in range(30):
            ad_day = date.fromordinal(date(2026, 11, 14).toordinal() + day).isoformat()
            ad(f"w{day}", ad_day, "100", 2_000, 6_000, 1, shop_name=CUT)
        for day in range(21, 28):
            ad(f"r{day}", f"2026-12-{day}", "100", 1_000, shop_name=CUT)
        bump_revision()
        metrics = month_metrics(0.468, 0.174, 0.301, 0.045)
        keys = (("gross_sales", "grossSalesCents"), ("return_amount", "returnAmountCents"),
                ("net_sales", "netSalesCents"), ("gross_profit", "grossProfitCents"),
                ("selling_expense_total", "sellingExpenseCents"), ("other_expense_total", "otherExpenseCents"))
        group, finance_name = json.loads(CONFIG["shops"][0]["financeShop"])
        for month in ("2026-09", "2026-10", "2026-11"):
            FinanceMonth.objects.create(
                month=month, batch_id=month, sheet_name="s", business_name="b", source_file_name="f.xlsx",
                status="completed", imported_at="2026-12-01T00:00:00.000Z")
            lines = [("summary", key, key, metrics[field]) for key, field in keys]
            lines.append(("kingdee", "", "销售费用_推广费用_京准通", metrics["promotionExpenseCents"]))
            for section, metric, subject, amount in lines:
                FinanceLine.objects.create(
                    month=month, section=section, metric_key=metric, subject_name=subject,
                    scope_key=f"{group}/{finance_name}", scope_type="shop", scope_name=finance_name,
                    group_name=group, value_type="amount", amount_cents=amount,
                    created_at="2026-12-01T00:00:00.000Z")
        self.paths: list[str] = []

    def open_url(self, request, timeout=None):
        split = urlsplit(request.full_url)
        self.paths.append(split.path)
        response = self.client.get(f"{split.path}?{split.query}", headers=dict(request.header_items()))
        if response.status_code != 200:
            raise urllib.error.HTTPError(request.full_url, response.status_code, "failed", {}, None)

        class Body:
            def __enter__(inner):
                return inner

            def __exit__(inner, *_exc):
                return False

            def read(inner, _limit=None):
                return response.content

        return Body()

    def test_the_three_sources_give_the_advice(self):
        path = "/api/workflow/jzt-advice?" + urlencode({"asOf": AS_OF.isoformat(), "shopName": CUT})
        with patch("workflow.shop_followup_reads.urllib.request.urlopen", self.open_url):
            response = signed_get(self.client, path, role="viewer")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("X-Workflow-Data-Revision", response)
        result = response.json()
        self.assertEqual(len(result["shops"]), 1)
        shop = result["shops"][0]
        self.assertEqual((shop["breakeven"]["low"], shop["breakeven"]["high"]), (7.2, 9.9))
        self.assertEqual(shop["total"], {"spendCents": 60_000, "orders": 30, "roi": 3.0})
        item = shop["items"][0]
        self.assertEqual((item["kind"], item["spuId"], item["roi"], item["recentSpendCents"]),
                         ("reduce", "P1", 3.0, 7_000))
        # 测试库里没有库存快照。
        self.assertEqual((shop["state"], item["stock"]), ("partial", "unread"))
        self.assertIn("建议减（1 个，30 天共花 600 元）", result["text"])
        self.assertEqual(sorted(set(self.paths)), [
            "/api/finance/analysis", "/api/inventory/guangdong-monitor", "/api/netshop/jzt-advice-facts"])

    def test_one_shop_failing_does_not_stop_the_other(self):
        def jzt_facts(shop_name, as_of, principal, deadline):
            if shop_name == EQUIPMENT:
                raise TimeoutError("timeout")
            return facts([product(spend=100_000, gmv=310_000, orders=9)])

        principal = SimpleNamespace(email="a@example.test", display_name="A", role="admin", scope=None)
        with patch("workflow.shop_followup_reads.jzt_facts", jzt_facts), \
                patch("workflow.shop_followup_reads.urllib.request.urlopen", self.open_url):
            cut, equipment = jzt_advice.advise([], AS_OF, principal)["shops"]
        self.assertEqual((cut["shopName"], cut["items"][0]["kind"]), (CUT, "reduce"))
        self.assertEqual((equipment["state"], equipment["notes"]),
                         ("missing", ["京准通数据读取失败，这家店这周不出建议。"]))

    def test_a_shop_missing_from_the_finance_report_gets_no_line(self):
        principal = SimpleNamespace(email="a@example.test", display_name="A", role="admin", scope=None)
        with patch("workflow.shop_followup_reads.jzt_facts",
                   return_value=facts([product(spend=100_000, gmv=310_000, orders=9)])), \
                patch("workflow.shop_followup_reads.urllib.request.urlopen", self.open_url):
            shop = jzt_advice.advise([EQUIPMENT], AS_OF, principal)["shops"][0]
        self.assertEqual(shop["breakeven"]["note"], "财报里没有这家店最近几个月的数，没算保本线")
        self.assertIn("/api/finance/analysis", self.paths)

    def test_finance_failure_leaves_no_guessed_line(self):
        principal = SimpleNamespace(email="a@example.test", display_name="A", role="admin", scope=None)
        with patch("workflow.shop_followup_reads.finance", side_effect=TimeoutError("timeout")), \
                patch("workflow.shop_followup_reads.urllib.request.urlopen", self.open_url):
            shop = jzt_advice.advise([CUT], AS_OF, principal)["shops"][0]
        self.assertEqual((shop["breakeven"]["low"], shop["breakeven"]["note"]), (None, "财报读取失败，没算保本线"))
        self.assertEqual(shop["state"], "partial")
