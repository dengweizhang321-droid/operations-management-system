"""Tests for 1-A market comparability, source_selection, analysis, and config alignment."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
import uuid

from django.test import SimpleTestCase, TestCase

from market.analysis import compare_market_periods, read_page
from market.comparability import Board, ZERO_BASE, align, board, comparison, coverage
from market.models import MarketDataRevision, MarketRankingEntry
from market.source_selection import resolve_category_month_source, resolve_comparable_month_sources
from sales.auth import Principal


class ComparabilityUnitTests(SimpleTestCase):
    def test_board_inference_and_coverage_grouping(self) -> None:
        daily = board({
            "category": "商用净水设备",
            "period_start": "2026-11-01",
            "period_end": "2026-11-01",
            "scope": "pop",
            "price_band_filter": "全部",
        })
        month = board({
            "category": "商用净水设备",
            "period_start": "2026-11-01",
            "period_end": "2026-11-30",
            "scope": "self",
            "price_band_filter": "全部",
        })
        rolling = board({
            "category": "商用洗碗机",
            "period_start": "2026-11-01",
            "period_end": "2026-11-15",
            "scope": "pop",
            "price_band_filter": "全部",
        })
        self.assertEqual(daily.source, "daily")
        self.assertEqual(month.source, "month")
        self.assertEqual(rolling.source, "rolling")

        cov = coverage([daily, month, rolling], {"商用净水设备": "商用净水设备", "商用洗碗机": "商用洗碗机"})
        self.assertEqual(cov["sources"], ["daily", "month", "rolling"])
        self.assertEqual(cov["scopes"], ["pop", "self"])
        self.assertEqual(cov["covered_from"], "2026-11-01")
        self.assertEqual(cov["covered_to"], "2026-11-30")

    def test_rejects_daily_vs_month_and_pop_vs_self_mixes(self) -> None:
        owners = {"商用净水设备": "商用净水设备"}
        cur_daily = [Board("商用净水设备", date(2026, 11, 1), date(2026, 11, 1), False, "pop", "全部")]
        base_month = [Board("商用净水设备", date(2026, 10, 1), date(2026, 10, 31), True, "pop", "全部")]
        match_granularity = align(
            cur_daily, base_month, owners, date(2026, 11, 1), date(2026, 10, 1), monthly=True, kind="mom", max_dropped=0.25
        )
        res_granularity = comparison(
            match_granularity, owners, "mom", {"gmv_wan": 100.0}, {"gmv_wan": 90.0}, ("gmv_wan",)
        )
        self.assertFalse(res_granularity["comparable"])
        self.assertEqual(res_granularity["reason"], "两期无可比交集")
        self.assertEqual(res_granularity["excluded"], {"来源或粒度不同": ["商用净水设备"]})
        self.assertIn("来源或粒度不同", res_granularity["note"])

        base_self = [Board("商用净水设备", date(2026, 10, 1), date(2026, 10, 1), False, "self", "全部")]
        match_scope = align(
            cur_daily, base_self, owners, date(2026, 11, 1), date(2026, 10, 1), monthly=True, kind="mom", max_dropped=0.25
        )
        res_scope = comparison(
            match_scope, owners, "mom", {"gmv_wan": 100.0}, {"gmv_wan": 90.0}, ("gmv_wan",)
        )
        self.assertFalse(res_scope["comparable"])
        self.assertEqual(res_scope["excluded"], {"经营模式不同": ["商用净水设备"]})
        self.assertIn("经营模式不同", res_scope["note"])

    def test_max_dropped_threshold_and_zero_base_and_leap_day(self) -> None:
        owners = {"A": "A", "B": "B", "C": "C", "D": "D"}
        cur = [
            Board(cat, date(2026, 11, 1), date(2026, 11, 1), False, "pop", "全部")
            for cat in ("A", "B", "C", "D")
        ]
        base_three = [
            Board(cat, date(2026, 10, 1), date(2026, 10, 1), False, "pop", "全部")
            for cat in ("A", "B", "C")
        ]
        match_ok = align(cur, base_three, owners, date(2026, 11, 1), date(2026, 10, 1), monthly=True, kind="mom", max_dropped=0.25)
        res_ok = comparison(match_ok, owners, "mom", {"gmv_wan": 80.0}, {"gmv_wan": 60.0}, ("gmv_wan",))
        self.assertTrue(res_ok["comparable"])
        self.assertEqual(res_ok["excluded"], {"类目缺榜": ["D"]})
        self.assertIn("只比 3 个类目的对应榜期", res_ok["note"])

        base_two = base_three[:2]
        match_drop = align(cur, base_two, owners, date(2026, 11, 1), date(2026, 10, 1), monthly=True, kind="mom", max_dropped=0.25)
        self.assertEqual(match_drop["reason"], "排除类目超过 25%")

        res_zero = comparison(match_ok, owners, "mom", {"gmv_wan": 80.0}, {"gmv_wan": 0.0}, ("gmv_wan",))
        self.assertFalse(res_zero["comparable"])
        self.assertEqual(res_zero["reason"], ZERO_BASE)

        leap_cur = [Board("A", date(2024, 2, 29), date(2024, 2, 29), False, "pop", "全部")]
        leap_base = [Board("A", date(2023, 2, 28), date(2023, 2, 28), False, "pop", "全部")]
        leap_match = align(leap_cur, leap_base, {"A": "A"}, date(2024, 2, 29), date(2023, 2, 28), monthly=False, kind="yoy", max_dropped=0.25)
        self.assertEqual(len(leap_match["current"]), 1)
        self.assertIsNone(leap_match["reason"])

    def test_market_daily_config_covers_pop_and_self_and_monthly_window(self) -> None:
        config_path = Path(__file__).resolve().parents[2] / "config" / "jd-market-ranking-daily.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(len(cfg["categories"]), 7)
        self.assertEqual(cfg["scope"], "pop")
        self.assertEqual(cfg["scopes"], ["pop", "self"])
        self.assertEqual(cfg["selfMaxLookbackDays"], 30)
        self.assertEqual(cfg["monthlyWholeBoardDays"], [2, 3, 4, 5])

    def test_single_category_1_day_vs_30_days_is_not_comparable_and_full_months_30_vs_31_are_comparable(self) -> None:
        owners = {"商用洗碗机": "商用洗碗机"}
        cur_one = [Board("商用洗碗机", date(2026, 11, 1), date(2026, 11, 1), False, "pop", "全部")]
        base_thirty = [
            Board("商用洗碗机", date(2026, 10, day), date(2026, 10, day), False, "pop", "全部")
            for day in range(2, 32)
        ]
        m = align(cur_one, base_thirty, owners, date(2026, 11, 1), date(2026, 10, 2), monthly=False, kind="mom", max_dropped=0.25)
        res = comparison(m, owners, "mom", {"gmv_wan": 1.0}, {"gmv_wan": 1.0}, ("gmv_wan",))
        self.assertFalse(res["comparable"])
        self.assertIn("缺天不可比", res["reason"])
        self.assertIn("缺天不可比", res["note"])

        # Monthly daily_sum comparing full 30-day November vs full 31-day October must be comparable without dropping day 31
        nov_full = [
            Board("商用净水设备", date(2026, 11, day), date(2026, 11, day), False, "pop", "全部")
            for day in range(1, 31)
        ]
        oct_full = [
            Board("商用净水设备", date(2026, 10, day), date(2026, 10, day), False, "pop", "全部")
            for day in range(1, 32)
        ]
        m_full = align(
            nov_full,
            oct_full,
            {"商用净水设备": "商用净水设备"},
            date(2026, 11, 1),
            date(2026, 10, 1),
            monthly=True,
            kind="mom",
            max_dropped=0.25,
        )
        res_full = comparison(
            m_full, {"商用净水设备": "商用净水设备"}, "mom", {"gmv_wan": 300.0}, {"gmv_wan": 310.0}, ("gmv_wan",)
        )
        self.assertTrue(res_full["comparable"])
        self.assertEqual(res_full["excluded"], {})
        self.assertEqual(len(m_full["current"]), 30)
        self.assertEqual(len(m_full["base"]), 31)


class MarketSourceSelectionAndAnalysisComparabilityTests(TestCase):
    def setUp(self) -> None:
        self.admin = Principal("admin@example.test", "Admin", "admin", None)
        MarketDataRevision.objects.update_or_create(
            domain="market", defaults={"revision": 1, "source_digest": "a" * 64}
        )

    def _seed(self, category: str, scope: str, start: str, end: str, *, gmv_low: int = 100, gmv_high: int = 200) -> MarketRankingEntry:
        return MarketRankingEntry.objects.create(
            natural_key=str(uuid.uuid4()),
            source_row_number=1,
            period_start=start,
            period_end=end,
            category=category,
            scope=scope,
            ranking_dimension="SKU",
            price_band_filter="全部",
            sku_code=f"SKU-{uuid.uuid4().hex[:8]}",
            product_name="测试商品",
            brand="测试品牌",
            rank=1,
            gmv_cents=gmv_low,
            gmv_low_cents=gmv_low,
            gmv_high_cents=gmv_high,
            last_import_batch_id="batch-1",
        )

    def test_source_selection_blocks_daily_vs_month_and_pop_vs_self(self) -> None:
        # 2026-04 has 30 days: complete daily coverage in pop and self
        for day in range(1, 31):
            d = f"2026-04-{day:02d}"
            self._seed("商用净水设备", "pop", d, d)
            self._seed("商用净水设备", "self", d, d)
        # 2026-03 has only an official monthly whole-board snapshot in pop
        self._seed("商用净水设备", "pop", "2026-03-01", "2026-03-31")

        single = resolve_category_month_source("商用净水设备", "pop", "SKU", "2026-03")
        self.assertEqual(single["source"], "monthly_top_snapshot")
        self.assertEqual(single["boardGranularity"], "month")

        mixed_granularity = resolve_comparable_month_sources(
            ["商用净水设备"], "pop", "SKU", "2026-04", "2026-03", kind="mom"
        )
        self.assertFalse(mixed_granularity["comparable"])
        self.assertEqual(mixed_granularity["excluded"], {"来源或粒度不同": ["商用净水设备"]})

        # 2026-06 has complete daily coverage (30 days) in pop -> comparable with 2026-04 (30 days) pop, NOT with 2026-04 self
        for day in range(1, 31):
            d = f"2026-06-{day:02d}"
            self._seed("商用净水设备", "pop", d, d)

        ok_same_scope = resolve_comparable_month_sources(
            ["商用净水设备"], "pop", "SKU", "2026-06", "2026-04", kind="mom", cur_totals={"gmv_wan": 12.0}, base_totals={"gmv_wan": 10.0}
        )
        self.assertTrue(ok_same_scope["comparable"])
        self.assertIsNone(ok_same_scope["reason"])

        mixed_scope = resolve_comparable_month_sources(
            ["商用净水设备"], "pop", "SKU", "2026-06", "2026-04", kind="mom", base_scope="self"
        )
        self.assertFalse(mixed_scope["comparable"])
        self.assertEqual(mixed_scope["excluded"], {"经营模式不同": ["商用净水设备"]})

    def test_analysis_read_page_and_compare_market_periods_enforce_comparability(self) -> None:
        cur_entry = self._seed("商用洗碗机", "pop", "2026-09-01", "2026-09-01", gmv_low=200, gmv_high=300)
        # Previous window only has a monthly whole-board (no daily entry on 2026-08-31)
        month_entry = self._seed("商用洗碗机", "pop", "2026-08-01", "2026-08-31", gmv_low=5000, gmv_high=6000)
        self_entry = self._seed("商用洗碗机", "self", "2026-08-31", "2026-08-31", gmv_low=150, gmv_high=250)

        prev_page = read_page(
            self.admin,
            {
                "operation": "analysis_records",
                "platform": "京东",
                "category": "商用洗碗机",
                "scope": "pop",
                "priceBandFilter": "全部",
                "rankingDimension": "SKU",
                "startDate": "2026-09-01",
                "endDate": "2026-09-01",
                "window": "previous",
            },
        )
        self.assertFalse(prev_page["comparability"]["comparable"])
        self.assertEqual(prev_page["comparability"]["excluded"], {"来源或粒度不同": ["商用洗碗机"]})

        self.assertFalse(
            compare_market_periods(
                [cur_entry], [month_entry], start="2026-09-01", base_start="2026-08-01", monthly=True
            )["comparable"]
        )
        self.assertFalse(
            compare_market_periods(
                [cur_entry], [self_entry], start="2026-09-01", base_start="2026-08-31", monthly=False
            )["comparable"]
        )

    def test_analysis_read_page_clips_comparison_totals_to_aligned_window_and_flags_1_vs_30_days(self) -> None:
        # Current 30-day window (2026-11-01..2026-11-30) has ONLY 1 covered day (1,000,000 cents = 1.00 万元)
        self._seed("商用炒菜机", "pop", "2026-11-01", "2026-11-01", gmv_low=1_000_000, gmv_high=1_200_000)
        # Previous 30-day window (2026-10-02..2026-10-31) has ALL 30 days (1,000,000 cents each = 30.00 万元 unclipped)
        for day in range(2, 32):
            d = f"2026-10-{day:02d}"
            self._seed("商用炒菜机", "pop", d, d, gmv_low=1_000_000, gmv_high=1_200_000)

        page = read_page(
            self.admin,
            {
                "operation": "analysis_records",
                "platform": "京东",
                "category": "商用炒菜机",
                "scope": "pop",
                "priceBandFilter": "全部",
                "rankingDimension": "SKU",
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "window": "current",
            },
        )
        cmp_info = page["comparability"]
        self.assertFalse(cmp_info["comparable"])
        self.assertIn("缺天不可比", cmp_info["reason"])
        # Aligned intersection is 1 day (2026-11-01 vs 2026-10-02): base gmv_wan must be 1.0, NEVER unclipped 30.0!
        self.assertAlmostEqual(cmp_info["current"]["gmv_wan"], 1.0)
        self.assertAlmostEqual(cmp_info["base"]["gmv_wan"], 1.0)

        # Full 30-day Nov vs full 31-day Oct via resolve_comparable_month_sources
        for day in range(1, 31):
            self._seed("商用切菜机", "pop", f"2026-11-{day:02d}", f"2026-11-{day:02d}")
        for day in range(1, 32):
            self._seed("商用切菜机", "pop", f"2026-10-{day:02d}", f"2026-10-{day:02d}")
        month_cmp = resolve_comparable_month_sources(
            ["商用切菜机"],
            "pop",
            "SKU",
            "2026-11",
            "2026-10",
            kind="mom",
            cur_totals={"gmv_wan": 30.0},
            base_totals={"gmv_wan": 31.0},
        )
        self.assertTrue(month_cmp["comparable"])
        self.assertEqual(month_cmp["excluded"], {})
