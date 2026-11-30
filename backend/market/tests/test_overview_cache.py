from __future__ import annotations

from threading import Barrier, Thread
from unittest.mock import patch

from django.test import SimpleTestCase

from market.overview_cache import MarketOverviewCache, cached_market_overview
from sales.auth import Principal


class MarketOverviewCacheTests(SimpleTestCase):
    def test_single_flight_and_revision_invalidation(self):
        store = MarketOverviewCache(capacity=8, ttl=60.0)
        calls = 0
        barrier = Barrier(2)

        def loader():
            nonlocal calls
            calls += 1
            return {"ok": True, "calls": calls}

        results = []

        def worker():
            barrier.wait()
            results.append(store.read(("k", "rev1"), loader, lambda: None))

        threads = [Thread(target=worker), Thread(target=worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], {"ok": True, "calls": 1})
        self.assertEqual(results[1], {"ok": True, "calls": 1})

        # 新 revision 必须重新计算
        next_val = store.read(("k", "rev2"), loader, lambda: None)
        self.assertEqual(calls, 2)
        self.assertEqual(next_val, {"ok": True, "calls": 2})

    def test_bypass_when_sales_probe_unavailable(self):
        principal = Principal("tester@example.com", "Tester", "admin", None)
        calls = 0

        def loader():
            nonlocal calls
            calls += 1
            return {"salesRevision": "1:1", "n": calls}

        with (
            patch("market.overview_cache._can_use_cache", return_value=True),
            patch("market.overview_cache._probe_sales_revision", return_value=None),
        ):
            r1 = cached_market_overview(principal, {"view": "ranking"}, loader)
            r2 = cached_market_overview(principal, {"view": "ranking"}, loader)

        self.assertEqual(calls, 2)
        self.assertEqual(r1["n"], 1)
        self.assertEqual(r2["n"], 2)
