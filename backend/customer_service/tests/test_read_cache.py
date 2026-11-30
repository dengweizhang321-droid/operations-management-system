from __future__ import annotations

from threading import Barrier, Thread
from unittest.mock import patch

from django.test import SimpleTestCase

from customer_service.read_cache import CustomerServiceReadCache, cached_customer_service_read
from sales.auth import Principal


class CustomerServiceReadCacheTests(SimpleTestCase):
    def test_single_flight_and_revision_invalidation(self):
        store = CustomerServiceReadCache(capacity=8, ttl=60.0)
        calls = 0
        barrier = Barrier(2)

        def loader():
            nonlocal calls
            calls += 1
            return {"items": [calls]}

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
        self.assertEqual(results, [{"items": [1]}, {"items": [1]}])

        # 新版本立即失效并重新加载
        next_val = store.read(("k", "rev2"), loader, lambda: None)
        self.assertEqual(calls, 2)
        self.assertEqual(next_val, {"items": [2]})

    def test_cached_read_respects_revision_change(self):
        principal = Principal("tester@example.com", "Tester", "admin", None)
        rev = ["1:aaaaaaaaaaaa"]
        calls = 0

        def loader():
            nonlocal calls
            calls += 1
            return {"items": [], "count": calls}

        with (
            patch("customer_service.read_cache.can_use_cache", return_value=True),
            patch("customer_service.read_cache.revision_value", side_effect=lambda: rev[0]),
        ):
            p1, r1 = cached_customer_service_read("conversations", principal, {"page": 1}, loader)
            p2, r2 = cached_customer_service_read("conversations", principal, {"page": 1}, loader)
            rev[0] = "2:bbbbbbbbbbbb"
            p3, r3 = cached_customer_service_read("conversations", principal, {"page": 1}, loader)

        self.assertEqual(calls, 2)
        self.assertEqual((p1["count"], r1), (1, "1:aaaaaaaaaaaa"))
        self.assertEqual((p2["count"], r2), (1, "1:aaaaaaaaaaaa"))
        self.assertEqual((p3["count"], r3), (2, "2:bbbbbbbbbbbb"))
