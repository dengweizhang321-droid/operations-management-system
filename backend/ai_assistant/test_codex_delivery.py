"""Synthetic fixtures for V2 acceptance 05, 09, 11, 16 and 20."""
import base64
import hashlib
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import codex_artifacts as files, pi_service, tests as domain
from .pi_models import PiFile, PiSession, CodexArtifact, PiOperation
from .policy import AiError, canonical


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DeliveryTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        sid = pi_service.create_session({"clientRequestId": "history", "engine": "codex"}, self.owner)["session"]["id"]
        self.session = PiSession.objects.get(pk=sid)
        env = patch.dict(os.environ, TERUISI_CODEX_ARTIFACT_WRITE="true", TERUISI_CODEX_PREVIEW_HEARTBEAT="")
        env.start()
        self.addCleanup(env.stop)

    def test_205_mixed_files_at_same_timestamp_and_newer_insert(self):
        now = timezone.now()
        def make(i):
            data = dict(client_request_id=f"item-{i}", session=self.session, generation=self.session.generation,
                        owner_email=self.owner.email, scope_json=self.session.scope_json, direction="input",
                        mime_type="text/plain", sha256=hashlib.sha256(b"a").hexdigest(), size_bytes=1,
                        file_name=f"资料{i}." + ("md" if i % 2 else "txt"), created_at=now)
            if i % 2:
                return PiFile(id=f"pi-file-{i:04}", payload=b"a", **data)
            return CodexArtifact(id=f"codex-art-{i:04}", validation_status="passed", **data)
        rows = [make(i) for i in range(205)]
        for model in (PiFile, CodexArtifact):
            model.objects.bulk_create([row for row in rows if isinstance(row, model)])
        result, query = [], {"limit": 100}
        for i, expected in enumerate((100, 100, 5)):
            with CaptureQueriesContext(connection) as ctx:
                page = files.page(self.session, self.owner, query)
            for sql in ctx.captured_queries:
                self.assertNotIn('"payload"', sql["sql"])
            self.assertEqual(len(page["items"]), expected)
            result.extend(row["id"] for row in page["items"])
            if i == 0:
                late = make(205)
                late.created_at = timezone.now()
                late.save()
            query["cursor"] = page["nextCursor"]
        self.assertIsNone(query["cursor"])
        self.assertEqual(result, sorted((r.id for r in rows), reverse=True))
        self.assertEqual(len(files.page(self.session, self.owner, {"q":"资料20", "format":"txt"})["items"]), 4)
        self.assertEqual(files.page(self.session, self.owner, {"limit":1})["items"][0]["id"], late.id)

    def test_resume_scoped_read_and_rollback(self):
        raw = b"v" * files.PART + b"x"
        meta = dict(fileName="测试.txt", clientRequestId="first", mimeType="text/plain",
                    sizeBytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        key = files.reserve(self.session.id, meta, self.owner)["transferId"]
        for i, chunk in [(1, raw[-1:]), (0, raw[:-1])]:
            payload = dict(base64=base64.b64encode(chunk).decode(), sha256=hashlib.sha256(chunk).hexdigest())
            with self.assertRaises(AiError):
                files.add_part(key, i, dict(payload, sha256="0"*64), self.owner)
            files.add_part(key, i, payload, self.owner)
            if i:
                self.assertEqual(files.reserve(self.session.id, meta, self.owner)["received"], [1])
                with self.assertRaises(AiError):
                    files.seal(key, self.owner)
        files.seal(key, self.owner)
        with self.assertRaises(AiError):
            files.download(key, self.owner, True, {})
        aid, token, _, content = files.claim_validation()
        self.assertEqual(content, raw)
        self.assertTrue(files.finish_validation(aid, token, valid=True, preview=None, mime="", reason=""))
        with patch.dict(os.environ, TERUISI_CODEX_ARTIFACT_WRITE="false"):
            actual = b"".join(base64.b64decode(files.download(key, self.owner, True, {"part": part})["base64"])
                              for part in (0, 1))
            self.assertEqual(actual, raw)
            with self.assertRaises(AiError):
                files.reserve(self.session.id, meta, self.owner)
            with self.assertRaises(AiError):
                files.download(key, self.other, True, {})
            self.session.generation += 1
            self.session.save(update_fields=["generation"])
            with self.assertRaises(AiError):
                files.download(key, self.owner, True, {})

    def test_size_and_derived_limits(self):
        self.assertEqual(files._size(files.MAX_FILE), 20 * files.MIB)
        with self.assertRaises(AiError):
            files._size(files.MAX_FILE + 1)
        op = PiOperation(session=self.session, id="op", epoch=1, generation=1, seq=1,
                         actor_role=self.owner.role, payload_json='{"fileIds":[]}')
        op.save()
        files._round(self.session, op, 50 * files.MIB, 20)
        for size, count in [(50 * files.MIB + 1, 1), (21, 21)]:
            with self.assertRaises(AiError):
                files._round(self.session, op, size, count)
        for i, size in enumerate([files.MAX_DERIVED, 1]):
            row = CodexArtifact.objects.create(id=f"codex-art-{i}", client_request_id=f"f{i}",
                operation=op, session=self.session, generation=1, owner_email=self.owner.email,
                scope_json=self.session.scope_json, direction="output", size_bytes=1, file_name="test.xlsx",
                validation_status="processing", preview_token="test", preview_status="pending",
                preview_lease_until=timezone.now()+timezone.timedelta(minutes=1))
            self.assertTrue(files.finish_validation(row.id, "test", valid=True, preview=b"x" * size,
                                                    mime="application/json", reason=""))
            row.refresh_from_db()
            self.assertEqual(row.validation_status, "passed")
            self.assertEqual(row.preview_status, "ready" if i == 0 else "failed")

    def test_consumer_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"ready"
            with patch.dict(os.environ, TERUISI_CODEX_PREVIEW_HEARTBEAT=str(path), TERUISI_CODEX_PREVIEW_IMAGE="verified"):
                with self.assertRaises(AiError):
                    files.require_converter()
                files.mark_ready(path, "wrong")
                with self.assertRaises(AiError):
                    files.require_converter()
                files.mark_ready(path, "verified")
                files.require_converter()
                os.utime(path, (1, 1))
                with self.assertRaises(AiError):
                    files.require_converter()
