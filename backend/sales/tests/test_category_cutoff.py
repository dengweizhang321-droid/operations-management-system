from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TransactionTestCase
from django.utils.encoding import iri_to_uri

from sales import calculation_cache
from sales.models import SalesOrderLine

from .factories import TEST_SECRET, install_fixture, make_line, signed_headers


TODAY = "2026-08-20"
CUTOFF = "2026-08-19"


def _days(start: str, end: str) -> list[str]:
    first = date.fromisoformat(start)
    return [(first + timedelta(days=n)).isoformat() for n in range((date.fromisoformat(end) - first).days + 1)]


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
@patch("sales.summary._today", return_value=TODAY)
class CategoryCutoffTests(TransactionTestCase):
    """Imports stop at yesterday: equal daily sales must compare as 0%, not as a drop."""

    def setUp(self) -> None:
        cache.clear()
        calculation_cache.clear()  # test databases repeat the same revision numbers
        install_fixture()
        SalesOrderLine.objects.all().delete()
        days = _days("2025-08-01", "2025-08-31") + _days("2026-07-01", CUTOFF)
        lines = [self._line(n, day, "京东") for n, day in enumerate(days, start=1)]
        SalesOrderLine.objects.bulk_create(lines)

    def _line(self, identifier: int, day: str, platform: str):
        return make_line(
            identifier, f"D{identifier}", platform=platform, shop_name=f"{platform}一店",
            product_code="X-UNMAPPED", product_name="未映射商品", category="直饮机",
            ship_time=f"{day} 10:00:00", line_ship_time=f"{day} 10:00:00",
        )

    def _get(self, url: str, scope=None, status: int = 200):
        url = iri_to_uri(url)
        response = self.client.get(url, headers=signed_headers(url, scope=scope))
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def _category(self, range_name: str | None, start: str, end: str, *, path: str = "", scope=None, status: int = 200):
        suffix = f"&range={range_name}" if range_name else ""
        return self._get(f"/api/sales/category-analysis{path}?startDate={start}&endDate={end}{suffix}", scope, status)

    def _period(self, payload, key: str = "effectiveRange"):
        return payload[key]["startDate"], payload[key]["endDate"]

    def test_month_to_date_is_compared_over_imported_days_only(self, _today) -> None:
        unaligned = self._category("all", "2026-08-01", TODAY)
        self.assertLess(unaligned["ranking"][0]["weekOverWeekRate"], 0)
        self.assertLess(unaligned["ranking"][0]["yearOverYearRate"], 0)
        self.assertFalse(unaligned["periodAdjustedToDataCutoff"])

        payload = self._category("month", "2026-08-01", TODAY)
        self.assertTrue(payload["periodAdjustedToDataCutoff"])
        self.assertEqual(self._period(payload, "range"), ("2026-08-01", TODAY))
        self.assertEqual(self._period(payload), ("2026-08-01", CUTOFF))
        week = payload["comparisonPeriods"]["weekOverWeek"]
        self.assertEqual(week["current"], {"startDate": "2026-08-13", "endDate": CUTOFF})
        self.assertEqual(week["previous"], {"startDate": "2026-08-06", "endDate": "2026-08-12"})
        self.assertEqual(payload["comparisonPeriods"]["yearAgo"], {"startDate": "2025-08-01", "endDate": "2025-08-19"})
        row = payload["ranking"][0]
        self.assertEqual(row["currentWeekNetSalesCents"], 70_000)
        self.assertEqual(row["previousWeekNetSalesCents"], 70_000)
        self.assertEqual(row["netSalesCents"], 190_000)
        self.assertEqual(row["yearAgoNetSalesCents"], 190_000)
        self.assertEqual((row["weekOverWeekRate"], row["yearOverYearRate"]), (0, 0))

        summary = self._get("/api/sales/summary?range=month")
        self.assertEqual((summary["startDate"], summary["endDate"]), self._period(payload))
        self.assertEqual(summary["current"]["netSalesCents"], payload["summary"]["netSalesCents"])

    def test_missing_range_is_custom_and_rolling_ranges_move_their_start(self, _today) -> None:
        custom = self._category(None, "2026-08-14", TODAY)
        self.assertEqual(self._period(custom), ("2026-08-14", CUTOFF))
        rolling = self._category("last7", "2026-08-14", TODAY)
        self.assertEqual(self._period(rolling), ("2026-08-13", CUTOFF))
        self.assertEqual(rolling["summary"]["netSalesCents"], 70_000)
        self.assertEqual(
            self._get("/api/sales/summary?range=last7")["current"]["netSalesCents"],
            rolling["summary"]["netSalesCents"],
        )

    def test_period_is_kept_when_the_cutoff_does_not_fall_short_inside_it(self, _today) -> None:
        for start, end in (("2026-08-01", CUTOFF), ("2026-08-01", "2026-08-10"), (TODAY, "2026-08-25")):
            with self.subTest(start=start, end=end):
                payload = self._category("custom", start, end)
                self.assertFalse(payload["periodAdjustedToDataCutoff"])
                self.assertEqual(self._period(payload), (start, end))

    def test_scoped_principal_uses_its_own_cutoff(self, _today) -> None:
        SalesOrderLine.objects.filter(business_date__gt="2026-08-17").delete()
        self._line(9_001, CUTOFF, "天猫").save(force_insert=True)
        scope = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        for path in ("", "/subdivisions"):
            with self.subTest(path=path):
                payload = self._category("month", "2026-08-01", TODAY, path=path, scope=scope)
                self.assertEqual(self._period(payload), ("2026-08-01", "2026-08-17"))
                self.assertEqual(self._period(self._category("month", "2026-08-01", TODAY, path=path)), ("2026-08-01", CUTOFF))

    def test_subdivisions_are_aligned_the_same_way(self, _today) -> None:
        payload = self._category("month", "2026-08-01", TODAY, path="/subdivisions")
        self.assertTrue(payload["periodAdjustedToDataCutoff"])
        self.assertEqual(self._period(payload, "range"), ("2026-08-01", TODAY))
        self.assertEqual(self._period(payload), ("2026-08-01", CUTOFF))
        row = payload["unclassified"]
        self.assertEqual(row["netSalesCents"], 190_000)
        self.assertEqual((row["weekOverWeekRate"], row["yearOverYearRate"]), (0, 0))

    def test_unknown_range_is_rejected(self, _today) -> None:
        for path in ("", "/subdivisions"):
            with self.subTest(path=path):
                payload = self._category("fortnight", "2026-08-01", TODAY, path=path, status=400)
                self.assertEqual(payload["code"], "invalid_request")
