"""The overview adds rows up, so one month must not count daily boards and the month board together."""
from __future__ import annotations

from django.test import TestCase

from market.admin import comparison
from market.import_service import _refresh_derived
from market.models import MarketRankingEntry, MarketSkuGmvTotal
from market.query import COMMERCIAL_DIRECT_DRINKING_PROFILE, item_trend, overview

from .test_query import PRINCIPAL


def sales(_principal, request):
    return {"rows": [{"productCode": code, "owned": False, "ownSalesCents": 0}
                     for code in request["productCodes"]]}, "11:7"


class OverviewSingleSourceTests(TestCase):
    def entry(self, start, end, gmv, code="sku", **values):
        values = {"natural_key": str(MarketRankingEntry.objects.count()), "source_row_number": 1,
                  "period_start": start, "period_end": end, "category": "净水", "scope": "pop",
                  "price_band_filter": "全部", "sku_code": code, "ranking_dimension": "SKU", "rank": 1,
                  "gmv_cents": gmv, "quantity": 1, "last_import_batch_id": "fixture", **values}
        return MarketRankingEntry.objects.create(**values)

    def days(self, month, last, gmv=100, **values):
        for day in range(1, last + 1):
            self.entry(f"{month}-{day:02}", f"{month}-{day:02}", gmv, **values)

    def report(self, start="2026-11-01", end="2026-11-30", **filters):
        return overview(PRINCIPAL, {"operation": "overview", "view": "full", "page": 1, "pageSize": 10,
                                    "filters": {"startDate": start, "endDate": end, **filters}}, sales_loader=sales)

    def gmv(self, *args, **filters):
        return self.report(*args, **filters)["summary"]["gmvCents"]

    def test_complete_daily_month_ignores_the_month_board_everywhere(self):
        self.days("2026-11", 30)
        before = self.report()
        self.entry("2026-11-01", "2026-11-30", 3500)
        after = self.report()
        for part in ("summary", "trend", "priceBandSummary", "priceBandTrend", "brandAnalysis",
                     "subcategorySummary", "industryReport", "pagination"):
            self.assertEqual(after[part], before[part], part)
        self.assertEqual(after["summary"]["gmvCents"], 3000)
        self.assertEqual(self.gmv(None, None), 3000)

    def test_month_with_missing_days_uses_the_month_board_alone(self):
        self.days("2026-11", 29)
        self.entry("2026-11-01", "2026-11-30", 3500)
        self.assertEqual(self.gmv(), 3500)
        self.assertEqual(self.gmv(None, None), 3500)

    def test_part_of_a_month_never_adds_the_whole_month(self):
        self.days("2026-11", 30)
        self.entry("2026-11-01", "2026-11-30", 3500)
        self.assertEqual(self.gmv("2026-11-01", "2026-11-15"), 1500)
        self.assertEqual(self.gmv("2026-11-16", "2026-11-30"), 1500)

    def test_each_month_and_board_is_decided_on_its_own(self):
        self.days("2026-11", 30)
        self.entry("2026-11-01", "2026-11-30", 3500)
        self.days("2026-10", 2)
        self.entry("2026-10-01", "2026-10-31", 5000)
        self.days("2026-11", 3, category="洗碗机")
        self.entry("2026-11-01", "2026-11-30", 900, category="洗碗机")
        self.days("2026-11", 4, scope="self")
        report = self.report("2026-10-01")
        self.assertEqual({row["period"]: row["gmv_cents"] for row in report["trend"]},
                         {"2026-10": 5000, "2026-11": 3000 + 900 + 400})

    def test_filters_do_not_change_which_source_a_month_uses(self):
        self.days("2026-11", 30)
        self.entry("2026-11-05", "2026-11-05", 70, code="rare", brand="少见品牌")
        self.entry("2026-11-01", "2026-11-30", 3500)
        self.entry("2026-11-01", "2026-11-30", 80, code="rare", brand="少见品牌")
        self.assertEqual(self.gmv(brands=["少见品牌"]), 70)
        self.assertEqual(self.gmv(query="rare"), 70)

    def test_month_board_alone_and_rolling_ranges_stay_as_before(self):
        self.entry("2026-09-01", "2026-09-30", 4000)
        self.entry("2026-08-15", "2026-08-31", 600)
        self.assertEqual(self.gmv("2026-08-01", "2026-09-30"), 4600)

    def sku_total(self, code="sku"):
        _refresh_derived([], "batch", "", removed_sku_codes={code})
        row = MarketSkuGmvTotal.objects.filter(sku_code=code).first()
        return row.gmv_total_cents if row else 0

    def compare(self, code="sku"):
        identity = {"category": "净水", "scope": "pop", "rankingDimension": "SKU"}
        items = comparison({"selections": [{**identity, "skuCode": code}, {**identity, "skuCode": "other"}]})["items"]
        return next(item for item in items if item["skuCode"] == code)

    def test_sku_total_and_comparison_count_a_month_once(self):
        self.entry("2026-10-31", "2026-10-31", 7, code="other")
        self.days("2026-11", 30, visitors=2, rank=9)
        self.entry("2026-11-01", "2026-11-30", 3500, quantity=50, visitors=90, rank=4)
        self.assertEqual(self.sku_total(), 3000)
        item = self.compare()
        self.assertEqual((item["gmvCents"], item["quantity"], item["visitors"], item["bestRank"]), (3000, 30, 60, 4))

    def test_sku_missing_some_days_uses_its_month_row_once(self):
        self.entry("2026-10-31", "2026-10-31", 7, code="other")
        self.days("2026-11", 3)
        self.entry("2026-11-01", "2026-11-30", 3500, quantity=50)
        self.entry("2026-12-01", "2026-12-01", 40)
        self.assertEqual(self.sku_total(), 3540)
        self.assertEqual((self.compare()["gmvCents"], self.compare()["quantity"]), (3540, 51))

    def test_sku_without_a_month_row_keeps_its_days_and_other_boards_are_separate(self):
        self.days("2026-11", 3)
        self.entry("2026-11-01", "2026-11-30", 900, code="other")
        self.entry("2026-11-01", "2026-11-30", 500, scope="self")
        self.assertEqual(self.sku_total(), 300 + 500)

    def test_trend_shows_days_or_the_month_not_both(self):
        self.days("2026-11", 3)
        self.entry("2026-11-01", "2026-11-30", 3500)
        self.entry("2026-10-01", "2026-10-31", 5000)
        trend = item_trend({"operation": "trend", "skuCode": "sku", "category": "净水", "scope": "pop",
                            "rankingDimension": "SKU"})
        self.assertEqual([row["gmvCents"] for row in trend["items"]], [100, 100, 100, 5000])
        self.assertEqual(trend["totalMonths"], 2)

    def ranking(self, start, end, **filters):
        return overview(PRINCIPAL, {"operation": "overview", "view": "ranking", "page": 1, "pageSize": 50,
                                    "filters": {"startDate": start, "endDate": end, **filters}}, sales_loader=sales)

    def test_ranking_list_never_mixes_the_month_board_into_daily_rows(self):
        self.days("2026-11", 29, rank=5)
        before = self.ranking("2026-11-01", "2026-11-30")
        self.entry("2026-11-01", "2026-11-30", 3500, rank=1)
        for categories in ([], ["净水"]):
            after = self.ranking("2026-11-01", "2026-11-30", categories=categories)
            self.assertEqual(after["items"], before["items"])
            self.assertEqual(after["pagination"], before["pagination"])
        self.assertEqual(self.ranking("2026-11-20", "2026-11-20")["pagination"]["total"], 1)
        self.assertEqual(self.ranking(None, None)["pagination"]["total"], 29)

    def test_ranking_list_still_shows_a_month_board_without_daily_rows(self):
        self.entry("2025-12-01", "2025-12-31", 4000)
        self.entry("2026-01-01", "2026-01-31", 4100)
        self.days("2026-01", 2, category="洗碗机")
        self.assertEqual(self.ranking("2025-12-01", "2026-01-31")["pagination"]["total"], 4)
        self.assertEqual(self.ranking("2026-01-10", "2026-01-20")["pagination"]["total"], 1)

    def test_report_title_follows_the_selected_categories(self):
        profile = COMMERCIAL_DIRECT_DRINKING_PROFILE
        for filters, title in (
            ({}, "京东市场行业汇报（全部类目）"),
            ({"categories": ["洗碗机"]}, "京东洗碗机行业汇报"),
            ({"categories": ["洗碗机", "净水"]}, "京东洗碗机、净水行业汇报"),
            ({"categories": ["洗碗机", "净水", "切菜机"]}, "京东市场行业汇报（3 个类目）"),
            ({"categories": [profile["category"]]}, "京东商用净饮水设备行业汇报"),
            ({"categories": [profile["category"]], "subcategories": profile["coreSubcategories"]}, "京东商用直饮机行业汇报"),
        ):
            self.assertEqual(self.report(**filters)["industryReport"]["definition"]["title"], title)
