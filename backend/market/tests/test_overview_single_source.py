"""The overview adds rows up, so one month must not count daily boards and the month board together."""
from __future__ import annotations

from django.test import TestCase

from market.models import MarketRankingEntry
from market.query import overview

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
