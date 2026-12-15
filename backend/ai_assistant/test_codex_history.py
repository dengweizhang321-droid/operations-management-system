"""Synthetic file history fixtures. No model, runner or external services."""
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import codex_history, pi_service, tests as domain
from .pi_models import PiFile, PiSession
from .policy import AiError, canonical, digest, mutation


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexHistoryTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.session = self.create_session("first")
        self.now = timezone.now()

    def create_session(self, key, engine="codex"):
        return pi_service.create_session(
            {"clientRequestId": key, "engine": engine}, self.owner
        )["session"]["id"]

    def file(self, key, **changes):
        attrs = dict(
            id=key, client_request_id=key, session_id=self.session, owner_email=self.owner.email,
            generation=1, scope_json=canonical(self.owner.scope), size_bytes=1, payload=b"x",
            request_digest=digest(key), sha256=digest("x"), file_name="报表.XLSX",
            mime_type="application/octet-stream", created_at=self.now,
        )
        return PiFile(**{**attrs, **changes})

    def insert(self, *files):
        with mutation():
            PiFile.objects.bulk_create(files)

    def page(self, **params):
        return codex_history.listing(self.session, params, self.owner)

    def test_paging_across_timestamp_ties_and_new_arrivals_skips_payload(self):
        keys = [f"f-{i:03}" for i in range(105)]
        self.insert(*(self.file(k) for k in keys), self.file("z", created_at=self.now - timedelta(seconds=1)))
        first = self.page(limit="100")
        self.assertEqual(len(first["items"]), 100)
        self.insert(self.file("new", created_at=self.now + timedelta(seconds=1)))
        with CaptureQueriesContext(connection) as log:
            tail = self.page(cursor=first["nextCursor"])
        selects = [q["sql"] for q in log if 'FROM "ai_pi_files"' in q["sql"]]
        self.assertEqual(len(selects), 1)
        self.assertNotIn('"payload"', selects[0])
        self.assertIn("LIMIT 51", selects[0])
        self.assertIsNone(tail["nextCursor"])
        self.assertEqual([r["id"] for r in first["items"] + tail["items"]], keys[::-1] + ["z"])

    def test_filters_apply_before_limit_and_keep_all_directions(self):
        selected = self.file("c", direction="export", manifest_json='{"complete":true}')
        self.insert(self.file("a"), self.file("b", direction="output"), selected,
                    self.file("d", file_name="月报表.xlsx.zip"), self.file("e", file_name="其他.xlsx"))
        first = self.page(q=" 报表 ", format=".xlsx", limit=1)
        self.assertEqual(first["items"], [pi_service.file_record(selected)])
        tail = self.page(q="报表", format="XLSX", cursor=first["nextCursor"])
        self.assertEqual([r["direction"] for r in tail["items"]], ["output", "input"])

    def test_scope_owner_generation_and_codex_only(self):
        other = self.create_session("other")
        pi = self.create_session("pi", engine="pi")
        self.insert(self.file("allowed"), self.file("new", generation=2),
                    self.file("owner", owner_email=self.other.email), self.file("outside", scope_json="null"),
                    self.file("other", session_id=other))
        self.assertEqual([r["id"] for r in self.page()["items"]], ["allowed"])
        for key, actor in [(self.session, self.other), (pi, self.owner)]:
            with self.assertRaises(AiError) as denied:
                codex_history.listing(key, {}, actor)
            self.assertEqual(denied.exception.status, 404)

    def test_cursor_cannot_cross_sessions_filters_or_generations(self):
        self.insert(self.file("a"), self.file("b"))
        cursor = self.page(limit=1)["nextCursor"]
        for sid, params in [(self.create_session("other"), {}), (self.session, {"q": "报表"}),
                            (self.session, {"format": "xlsx"}), (self.session, {"cursor": cursor + "x"})]:
            with self.assertRaises(AiError) as stale:
                codex_history.listing(sid, {"cursor": cursor, **params}, self.owner)
            self.assertEqual(stale.exception.status, 409)
        before = pi_service.get_session(self.session, self.owner)
        with mutation():
            PiSession.objects.filter(pk=self.session).update(generation=2, epoch=2)
        with self.assertRaises(AiError) as stale:
            self.page(cursor=cursor)
        self.assertEqual(stale.exception.status, 409)
        with patch.object(pi_service, "get_session", return_value=before):
            self.assertEqual(self.page()["items"], [])

    def test_frozen_hidden_except_authorized_retirement(self):
        self.insert(self.file("a"))
        with mutation():
            PiSession.objects.filter(pk=self.session).update(status="frozen")
        with self.assertRaises(AiError) as hidden:
            self.page()
        self.assertEqual(hidden.exception.status, 404)
        with mutation():
            pi_service.event(PiSession.objects.get(pk=self.session), "environment_retired", {})
        self.assertEqual(self.page()["items"][0]["id"], "a")

    def test_bounds_and_unknown_fields(self):
        for params in ({"limit": 0}, {"limit": "101"}, {"format": "xlsx.zip"}, {"q": "x"*161},
                       {"cursor": "x"*513}, {"cursor": []}, {"offset": 50}):
            with self.subTest(params=params), self.assertRaises(AiError):
                self.page(**params)
