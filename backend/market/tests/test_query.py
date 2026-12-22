from __future__ import annotations

from datetime import date

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from market.errors import MarketApiError
from market.models import MarketRankingEntry
from market.query import _own_sales_metrics, _sales_metrics
from market.tests.factories import netshop_row
from sales.auth import Principal


PRINCIPAL = Principal(
    email="market-query-test@example.test",
    display_name="Market query test",
    role="analyst",
    scope=None,
)


class MarketSalesMetricsTests(SimpleTestCase):
    @staticmethod
    def rows(count: int) -> list[MarketRankingEntry]:
        return [
            MarketRankingEntry(id=index + 1, sku_code=f"SKU-{index:04d}")
            for index in range(count)
        ]

    def test_chunks_products_and_long_date_ranges_with_one_revision(self) -> None:
        calls: list[dict[str, object]] = []

        def loader(principal: Principal, request: dict[str, object]):
            self.assertIs(principal, PRINCIPAL)
            self.assertLessEqual(len(request["productCodes"]), 1_000)
            start = request["startDate"]
            end = request["endDate"]
            self.assertIsInstance(start, str)
            self.assertIsInstance(end, str)
            self.assertLessEqual((date.fromisoformat(end) - date.fromisoformat(start)).days, 730)
            calls.append(request)
            return (
                {
                    "rows": [
                        {
                            "productCode": product_code,
                            "owned": product_code == "SKU-0000",
                            "ownSalesCents": 1,
                        }
                        for product_code in request["productCodes"]
                    ]
                },
                "11:7",
            )

        metrics, revision = _sales_metrics(
            PRINCIPAL,
            self.rows(1_001),
            {"startDate": "2020-01-01", "endDate": "2024-12-31"},
            loader,
        )

        self.assertEqual(len(calls), 6)
        self.assertEqual(revision, "11:7")
        self.assertEqual(metrics["SKU-0000"], {"owned": True, "ownSalesCents": 3})
        self.assertEqual(metrics["SKU-1000"], {"owned": False, "ownSalesCents": 3})

    def test_fails_closed_when_chunk_revisions_drift(self) -> None:
        calls = 0

        def loader(_principal: Principal, request: dict[str, object]):
            nonlocal calls
            calls += 1
            return (
                {
                    "rows": [
                        {
                            "productCode": product_code,
                            "owned": False,
                            "ownSalesCents": 0,
                        }
                        for product_code in request["productCodes"]
                    ]
                },
                f"{calls}:7",
            )

        with self.assertRaises(MarketApiError) as raised:
            _sales_metrics(
                PRINCIPAL,
                self.rows(1_001),
                {"startDate": None, "endDate": None},
                loader,
            )
        self.assertEqual(raised.exception.status, 503)


class MarketOwnSalesMetricsTests(TestCase):
    def test_uses_date_bounded_own_sales_series_and_preserves_inclusive_ranges(self) -> None:
        for business_date, amount in (
            ("2026-07-31", 90_000),
            ("2026-08-01", 1_000),
            ("2026-08-01", 500),
            ("2026-08-15", 2_000),
            ("2026-09-01", 80_000),
        ):
            netshop_row(sku_id="SKU-1", product_code="P-1", business_date=business_date,
                        transaction_amount_cents=amount)
        rows = [
            MarketRankingEntry(
                id=101,
                period_start="2026-08-01",
                period_end="2026-08-31",
                ranking_dimension="SKU",
                sku_code="SKU-1",
                gmv_cents=100,
            ),
            MarketRankingEntry(
                id=102,
                period_start="2026-08-15",
                period_end="2026-08-15",
                ranking_dimension="SKU",
                sku_code="SKU-1",
                gmv_cents=200,
            ),
        ]

        with CaptureQueriesContext(connection) as queries:
            effective, owned = _own_sales_metrics(rows)

        self.assertEqual(effective, {101: 3_500, 102: 2_000})
        self.assertEqual(owned, {101, 102})
        metric_sql = next(
            item["sql"]
            for item in queries.captured_queries
            if "netshop_rows" in item["sql"] and "business_date" in item["sql"]
        )
        self.assertIn("business_date", metric_sql)
        self.assertIn("2026-08-01", metric_sql)
        self.assertIn("2026-08-31", metric_sql)
