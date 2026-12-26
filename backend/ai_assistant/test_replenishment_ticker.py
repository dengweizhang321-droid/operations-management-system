from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from ai_assistant import replenishment_ticker as ticker


class TickerTests(SimpleTestCase):
    def run_once(self, enabled, post):
        with patch.object(ticker, "switches", return_value={"enabled": enabled, "systemLaunch": False}):
            return ticker.tick_once(post)

    def test_switched_off_sends_nothing(self):
        self.assertEqual(self.run_once(False, lambda *a, **k: self.fail("不该调用")), 60)

    def test_one_signed_call_and_its_hint(self):
        calls = []

        def post(*args, **kwargs):
            calls.append((args, kwargs))
            return {"retryAfter": 5}

        self.assertEqual(self.run_once(True, post), 5)
        (args, kwargs), = calls
        self.assertEqual((args[0], args[2], args[3].role, args[3].scope),
                         ("POST", "/api/inventory/replenishment/submissions", "operator", None))
        self.assertEqual(kwargs["payload"], {"action": "tick"})

    def test_a_failed_call_backs_off_and_does_not_raise(self):
        def post(*args, **kwargs):
            raise RuntimeError("服务没起来")

        with self.assertLogs(ticker.logger, "WARNING"):
            self.assertEqual(self.run_once(True, post), 60)
