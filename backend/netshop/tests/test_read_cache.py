from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.test import SimpleTestCase

from netshop.read_cache import NetshopReadCache, cache, cached_netshop_read
from sales.auth import Principal


class NetshopReadCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_single_flight_and_cross_key_non_blocking(self):
        local = NetshopReadCache(capacity=4, maximum_bytes=4096, ttl=60.0)
        local.read("warm", lambda: {"rows": [1]}, lambda: None)

        calls = []
        started, release = Event(), Event()

        def slow_cold():
            calls.append(1)
            started.set()
            self.assertTrue(release.wait(2))
            return {"rows": [2]}

        with ThreadPoolExecutor(max_workers=4) as pool:
            f1 = pool.submit(local.read, "cold-a", slow_cold, lambda: None)
            self.assertTrue(started.wait(2))
            f2 = pool.submit(local.read, "cold-a", slow_cold, lambda: None)
            self.assertEqual(local.read("warm", lambda: self.fail("warm must hit"), lambda: None), {"rows": [1]})
            self.assertEqual(local.read("cold-b", lambda: {"rows": [3]}, lambda: None), {"rows": [3]})
            release.set()
            self.assertEqual(f1.result(2), {"rows": [2]})
            self.assertEqual(f2.result(2), {"rows": [2]})
        self.assertEqual(len(calls), 1)

    def test_principal_scope_revision_and_transaction_isolation(self):
        principal = Principal("a@example.test", "A", "admin", None)
        calls = []

        def load():
            calls.append(1)
            return {"count": len(calls)}

        with patch("netshop.read_cache.connection") as conn:
            conn.in_atomic_block = False
            conn.get_autocommit.return_value = True
            conn.settings_dict = {"NAME": "db-netshop"}

            self.assertEqual(cached_netshop_read("product-insights", principal, {"page": 1}, "r1", load, lambda: None), {"count": 1})
            self.assertEqual(cached_netshop_read("product-insights", principal, {"page": 1}, "r1", load, lambda: None), {"count": 1})
            self.assertEqual(len(calls), 1)

            cached_netshop_read("product-insights", principal, {"page": 2}, "r1", load, lambda: None)
            cached_netshop_read("product-insights", principal, {"page": 1}, "r2", load, lambda: None)
            cached_netshop_read("product-insights", Principal("b@example.test", "B", "admin", None), {"page": 1}, "r1", load, lambda: None)
            self.assertEqual(len(calls), 4)

            conn.in_atomic_block = True
            cached_netshop_read("product-insights", principal, {"page": 1}, "r1", load, lambda: None)
            cached_netshop_read("product-insights", principal, {"page": 1}, "r1", load, lambda: None)
            self.assertEqual(len(calls), 6)
