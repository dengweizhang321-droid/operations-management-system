from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.test import SimpleTestCase

from bi.cache import BiReadCache, cached_goal_actuals, cached_sales_projection, goal_cache, sales_cache
from sales.auth import Principal


class BiReadCacheTests(SimpleTestCase):
    def setUp(self):
        sales_cache.clear()
        goal_cache.clear()

    def tearDown(self):
        sales_cache.clear()
        goal_cache.clear()

    def test_single_flight_and_cross_key_non_blocking(self):
        local = BiReadCache(capacity=4, maximum_bytes=4096, ttl=60.0)
        local.read("warm", lambda: {"v": 1}, lambda: None)

        calls = []
        started, release = Event(), Event()

        def slow_cold():
            calls.append(1)
            started.set()
            self.assertTrue(release.wait(2))
            return {"v": 2}

        with ThreadPoolExecutor(max_workers=4) as pool:
            f1 = pool.submit(local.read, "cold-a", slow_cold, lambda: None)
            self.assertTrue(started.wait(2))
            f2 = pool.submit(local.read, "cold-a", slow_cold, lambda: None)
            # Warm hit and distinct key must not block behind cold-a.
            self.assertEqual(local.read("warm", lambda: self.fail("warm must hit"), lambda: None), {"v": 1})
            self.assertEqual(local.read("cold-b", lambda: {"v": 3}, lambda: None), {"v": 3})
            release.set()
            self.assertEqual(f1.result(2), {"v": 2})
            self.assertEqual(f2.result(2), {"v": 2})
        self.assertEqual(len(calls), 1)

    def test_principal_scope_revision_and_transaction_isolation(self):
        options = {"range": "month", "startDate": None, "endDate": None, "platform": "", "shop": ""}
        principal = Principal("a@example.test", "A", "admin", None)
        calls = []

        def load():
            calls.append(1)
            return {"ok": len(calls)}

        with patch("bi.cache.connection") as conn:
            conn.in_atomic_block = False
            conn.get_autocommit.return_value = True
            conn.settings_dict = {"NAME": "db-a"}

            self.assertEqual(cached_sales_projection(principal, options, "1:1", load, lambda: None), {"ok": 1})
            self.assertEqual(cached_sales_projection(principal, options, "1:1", load, lambda: None), {"ok": 1})
            self.assertEqual(len(calls), 1)

            # Different revision, principal, or scope must miss.
            cached_sales_projection(principal, options, "1:2", load, lambda: None)
            cached_sales_projection(Principal("b@example.test", "B", "admin", None), options, "1:1", load, lambda: None)
            cached_sales_projection(principal, {**options, "platform": "京东"}, "1:1", load, lambda: None)
            self.assertEqual(len(calls), 4)

            # Inside atomic transaction: always bypass cache.
            conn.in_atomic_block = True
            cached_sales_projection(principal, options, "1:1", load, lambda: None)
            cached_sales_projection(principal, options, "1:1", load, lambda: None)
            self.assertEqual(len(calls), 6)

    def test_goal_actuals_cache_reuses_across_range_switches_and_invalidates_on_revision(self):
        principal = Principal("a@example.test", "A", "admin", None)
        windows = {"annual": {"startDate": "2026-01-01", "endDate": "2026-11-28", "endExclusive": "2026-11-29", "days": 332}}
        calls = []

        def load():
            calls.append(1)
            return {"annual": {"netSalesCents": 100 * len(calls)}, "shops": []}

        with patch("bi.cache.connection") as conn:
            conn.in_atomic_block = False
            conn.get_autocommit.return_value = True
            conn.settings_dict = {"NAME": "db-a"}

            r1 = cached_goal_actuals(principal, {"range": "month", "platform": "", "shop": ""}, windows, "1:1", load, lambda: None)
            r2 = cached_goal_actuals(principal, {"range": "last7", "platform": "", "shop": ""}, windows, "1:1", load, lambda: None)
            self.assertEqual(r1, r2)
            self.assertEqual(len(calls), 1)

            # Revision change or platform filter must invalidate.
            cached_goal_actuals(principal, {"range": "month", "platform": "", "shop": ""}, windows, "1:2", load, lambda: None)
            cached_goal_actuals(principal, {"range": "month", "platform": "京东", "shop": ""}, windows, "1:1", load, lambda: None)
            self.assertEqual(len(calls), 3)

    def test_merge_windows_coalesces_overlapping_goal_intervals(self):
        from bi.cockpit_sales import _merge_windows

        merged = _merge_windows({
            "annual": {"startDate": "2026-01-01", "endExclusive": "2026-11-29"},
            "month": {"startDate": "2026-11-01", "endExclusive": "2026-11-29"},
            "annualPrevious": {"startDate": "2026-01-01", "endExclusive": "2026-11-01"},
            "annualYearAgo": {"startDate": "2025-01-01", "endExclusive": "2025-11-29"},
            "monthYearAgo": {"startDate": "2025-11-01", "endExclusive": "2025-11-29"},
            "empty": {"startDate": "2026-01-01", "endExclusive": "2026-01-01"},
        })
        self.assertEqual(merged, [["2025-01-01", "2025-11-29"], ["2026-01-01", "2026-11-29"]])
