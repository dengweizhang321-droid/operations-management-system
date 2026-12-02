from __future__ import annotations

from unittest.mock import patch

from django.core.cache import cache
from django.test import TransactionTestCase
from django.utils.encoding import iri_to_uri

from .factories import TEST_SECRET, install_fixture, signed_headers


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class SalesDetailDrilldownTests(TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        install_fixture()

    def get(self, url: str):
        url = iri_to_uri(url)
        return self.client.get(url, headers=signed_headers(url))

    def test_shop_detail_returns_aligned_daily_series_and_category_split(self) -> None:
        response = self.get("/api/sales/shop-detail?startDate=2026-08-01&endDate=2026-08-02&targetPlatform=京东&targetShop=京东一店")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["current"]["netSalesCents"], 13_000)
        self.assertEqual([row["date"] for row in payload["daily"]], ["2026-08-01", "2026-08-02"])
        self.assertEqual([row["netSalesCents"] for row in payload["daily"]], [10_000, 3_000])
        self.assertEqual([row["date"] for row in payload["previousDaily"]], ["2026-07-01", "2026-07-02"])
        self.assertEqual({row["category"]: row["netSalesCents"] for row in payload["categories"]}, {"饮水设备": 8_000, "制冰设备": 5_000})
        self.assertEqual(payload["categories"][0]["category"], "饮水设备")
        self.assertFalse(payload["pagination"]["truncated"])

    def test_shop_detail_isolates_platform_plus_shop_and_validates_target(self) -> None:
        other = self.get("/api/sales/shop-detail?startDate=2026-08-01&endDate=2026-08-02&targetPlatform=京东&targetShop=京东二店").json()
        self.assertEqual(other["current"]["netSalesCents"], 1_000)
        missing = self.get("/api/sales/shop-detail?startDate=2026-08-01&endDate=2026-08-02&targetPlatform=京东")
        self.assertEqual(missing.status_code, 400)
        too_long = self.get("/api/sales/shop-detail?startDate=2025-01-01&endDate=2026-08-02&targetPlatform=京东&targetShop=京东一店")
        self.assertEqual(too_long.status_code, 400)

    def test_category_detail_keeps_existing_fields_and_adds_trend(self) -> None:
        payload = self.get("/api/sales/category-analysis/detail?startDate=2026-08-01&endDate=2026-08-02&category=饮水设备").json()
        self.assertEqual(payload["totals"], {"netSalesCents": 8_000, "platformCount": 1, "shopCount": 1})
        self.assertEqual([row["netSalesCents"] for row in payload["detail"]["daily"]], [10_000, -2_000])
        shop = payload["platforms"][0]["shops"][0]
        self.assertEqual([row["netSalesCents"] for row in shop["daily"]], [10_000, -2_000])
        self.assertFalse(payload["shopTrendMeta"]["truncated"])

    def test_named_range_uses_the_page_comparison_rule(self) -> None:
        url = "/api/sales/shop-detail?range=last7&startDate=2026-08-10&endDate=2026-08-16&targetPlatform=京东&targetShop=京东一店"
        payload = self.get(url).json()
        self.assertEqual(payload["comparisonPeriods"]["previous"], {"startDate": "2026-08-03", "endDate": "2026-08-09"})
        custom = self.get(url.replace("range=last7&", "")).json()
        self.assertNotEqual(custom["comparisonPeriods"]["previous"]["startDate"], "2026-08-03")

    def test_summary_mini_trend_is_opt_in(self) -> None:
        plain = self.get("/api/sales/summary?range=custom&startDate=2026-08-01&endDate=2026-08-02").json()
        self.assertNotIn("daily", plain["outlets"][0])
        self.assertNotIn("outletTrend", plain)

    def test_summary_outlets_carry_bounded_mini_trend(self) -> None:
        payload = self.get("/api/sales/summary?range=custom&startDate=2026-08-01&endDate=2026-08-02&includeOutletTrend=1").json()
        first = payload["outlets"][0]
        self.assertEqual([row["netSalesCents"] for row in first["daily"]], [10_000, 3_000])
        self.assertEqual(payload["outletTrend"]["returned"], len(payload["outlets"]))
