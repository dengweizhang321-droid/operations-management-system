"""Only the short, signed read is allowed to reserve a writer slot."""
from threading import BoundedSemaphore
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from . import codex_stream, pi_service
from .policy import AiError


class SubscriptionBudgetTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(email="viewer@example.invalid")
        self.page = {"hasMore": False, "session": {
            "engine": "codex", "activeOperationId": "active", "status": "running"}}
        self.enterContext(patch.object(codex_stream, "_leases", {}))
        self.slots = self.enterContext(patch.object(codex_stream, "_event_reads", BoundedSemaphore(3)))
        self.read = self.enterContext(patch.object(pi_service, "events", return_value=self.page))

    def request(self, session="one", key="a"):
        return codex_stream.events(session, {"streamKey": key * 36, "after": "4"}, self.user)

    def test_one_tab_per_session_and_expiry(self):
        with patch.object(codex_stream, "monotonic", return_value=11):
            self.request()
            self.request()
            self.read.assert_called_with("one", {"after": "4"}, self.user)
            with self.assertRaises(AiError) as denied:
                self.request(key="b")
            self.assertEqual(denied.exception.status, 429)
            for i in range(7):
                self.request(str(i))
            with self.assertRaises(AiError) as full:
                self.request("ninth")
            self.assertEqual(full.exception.status, 429)
        with patch.object(codex_stream, "monotonic", return_value=13):
            self.request(key="b")
            self.assertEqual(len(codex_stream._leases), 1)

    def test_busy_does_not_hold_a_thread_or_block_polling(self):
        with self.slots, self.slots, self.slots:
            with self.assertRaises(AiError) as full:
                self.request()
            self.assertEqual(full.exception.status, 429)
            self.read.assert_not_called()
            self.assertEqual(codex_stream.events("one", {"after":"4"}, self.user), self.page)
        self.request()

    def test_end_error_and_freeze_release_reservations(self):
        self.request()
        self.page["session"]["activeOperationId"] = ""
        self.request()
        self.assertFalse(codex_stream._leases)
        self.page["session"]["status"] = "frozen"
        with self.assertRaises(AiError) as frozen:
            self.request()
        self.assertEqual(frozen.exception.status, 403)
        self.assertFalse(codex_stream._leases)
        self.read.side_effect = AiError("denied", "access_denied", 403)
        with self.assertRaises(AiError):
            self.request()
        self.assertFalse(codex_stream._leases)
