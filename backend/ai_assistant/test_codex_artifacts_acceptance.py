"""Synthetic Codex V2 service checks. Only the Runner and converter are simulated."""
import base64
from datetime import timedelta
import hashlib
import os
import tempfile
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from access_control.models import AppUser

from . import codex_artifacts as files, codex_history, pi_service, tests as domain
from .pi_models import CodexArtifact, CodexPart, PiFile, PiOperation, PiSession
from .policy import AiError, canonical, digest, mutation, uid


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def piece(raw):
    return {"base64": base64.b64encode(raw).decode(), "sha256": sha(raw)}


def manifest(raw, name="合成.txt"):
    return {"fileName": name, "mimeType": "text/plain", "sizeBytes": len(raw), "sha256": sha(raw)}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexArtifactAcceptanceTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.enterContext(patch.dict(os.environ, TERUISI_CODEX_ARTIFACT_WRITE="true"))
        os.environ.pop("TERUISI_CODEX_PREVIEW_HEARTBEAT", None)
        sid, oid = uid("sess"), uid("op")
        with mutation():
            self.session = PiSession.objects.create(
                id=sid, owner_email=self.owner.email, client_request_id=sid, request_digest=digest(sid),
                actor_role=self.owner.role, scope_json=canonical(self.owner.scope), selection_json="null",
                active_operation_id=oid, status="running", operation_seq=1,
            )
            self.op = PiOperation.objects.create(
                id=oid, session=self.session, client_request_id=oid, request_digest=digest(oid),
                epoch=1, generation=1, seq=1, actor_role=self.owner.role, scope_json=self.session.scope_json,
                payload_json=canonical({"engine": "codex", "fileIds": [], "artifactProtocol": 2}),
                status="running",
            )

    def reserve(self, raw=b"x", **extra):
        data = {**manifest(raw), "clientRequestId": uid("request"), **extra}
        return files.reserve(self.session.pk, data, self.owner)["transferId"]

    def stage(self, raw=b"x"):
        key = self.reserve(raw)
        files.add_part(key, 0, piece(raw), self.owner)
        self.assertEqual(files.seal(key, self.owner)["file"]["validationStatus"], "pending")
        return key

    def validate(self, key, raw=b"x", **options):
        claimed, token, _, body = files.claim_validation()
        self.assertEqual((claimed, sha(body)), (key, sha(raw)))
        opts = {"valid": True, "preview": None, "mime": "", "reason": "", **options}
        self.assertFalse(files.finish_validation(key, "bad-token", **opts))
        self.assertTrue(files.finish_validation(key, token, **opts))
        self.assertFalse(files.finish_validation(key, token, **opts))

    def content(self, key, **params):
        return pi_service.download(key, self.owner, content=True, params=params)

    def verify_download(self, key, raw, **params):
        combined = hashlib.sha256()
        for index in range((len(raw) + files.PART - 1) // files.PART):
            result = self.content(key, part=str(index), **params)
            part = base64.b64decode(result["base64"], validate=True)
            self.assertEqual((result["part"], result["partSha256"], result["sizeBytes"]),
                             (index, sha(part), len(raw)))
            self.assertEqual(part, raw[index*files.PART:(index+1)*files.PART])
            combined.update(part)
        self.assertEqual(combined.hexdigest(), result["sha256"])

    def test_20_mib_input_runner_output_and_read_after_write_disabled(self):
        raw = b"".join(bytes([i + 65]) * files.PART for i in range(40))
        self.assertEqual(len(raw), 20 * files.MIB)
        key = self.reserve(raw)
        for i in reversed(range(40)):
            files.add_part(key, i, piece(raw[i*files.PART:(i+1)*files.PART]), self.owner)
        self.assertEqual(files.status(key, self.owner)["received"], list(range(40)))
        files.seal(key, self.owner)
        with self.assertRaises(AiError):
            self.content(key)
        self.validate(key, raw)
        sent = hashlib.sha256()
        output = raw[::-1]
        metadata = manifest(output, "结果.txt")

        def runner(operation, request):
            self.assertEqual(operation.pk, self.op.pk)
            action = request["action"]
            if action == "quota":
                return {"capacity": True}
            if action == "ack":
                self.assertEqual(request["files"], [metadata["sha256"]])
                return {"ack": True}
            pos = request["part"] * files.PART
            reply = {"part": request["part"], "sha256": request["sha256"]}
            if action == "write_part":
                sent.update(base64.b64decode(request["base64"], validate=True))
            else:
                self.assertEqual(action, "read_part")
                reply["base64"] = base64.b64encode(output[pos:pos+files.PART]).decode()
            return reply

        self.op.payload_json = canonical({"engine": "codex", "fileIds": [key], "artifactProtocol": 2})
        with patch.object(files, "_command", runner), tempfile.TemporaryFile() as staging:
            summary = files.send_inputs(self.op, [key])
            self.assertEqual(summary[0]["sha256"], sent.hexdigest())
            self.assertNotIn("base64", summary[0])
            rows = files.stage_outputs(self.op, [metadata], staging)
            with mutation():
                self.session.refresh_from_db()
                files.publish_outputs(rows, self.session, staging)
            files.acknowledge(self.op, [metadata["sha256"]])
        out = rows[0].pk
        with self.assertRaises(AiError):
            self.content(out)
        preview = b"p" * (files.PART + 1)
        self.validate(out, output, preview=preview, mime="text/plain")
        os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = "false"
        with self.assertRaises(AiError):
            self.reserve()
        self.assertFalse(pi_service.detail(self.session.pk, self.owner)["artifactWrite"])
        self.verify_download(key, raw)
        self.verify_download(out, output)
        self.verify_download(out, preview, preview="1")

    def test_invalid_upload_identity_mime_and_limits_do_not_reserve(self):
        for change in [{"fileName": name} for name in (
                "../文档.txt", "a\0.txt", "a\n.txt", "a.txt\r", "a.txt ", "a\u007f.txt",
                "a\u202etxt.txt", "a.xlsm", "中"*85 + ".txt")] + [
                {"mimeType": "image/png"}, {"sizeBytes": True}, {"sizeBytes": 0},
                {"sizeBytes": files.MAX_FILE + 1}, {"sha256": "invalid"}]:
            with self.subTest(change=change), self.assertRaises(AiError):
                self.reserve(**change)
        self.assertFalse(CodexArtifact.objects.exists())

    def test_bad_parts_missing_parts_and_digest_mismatch(self):
        key = self.reserve(b"a" * files.PART + b"b")
        for index, data in [(0, piece(b"a")), (1, piece(b"bc")), (2, piece(b"b")),
                            (1, {**piece(b"b"), "base64": "!"}), (1, {**piece(b"b"), "sha256": sha(b"c")})]:
            with self.subTest(index=index), self.assertRaises(AiError):
                files.add_part(key, index, data, self.owner)
        files.add_part(key, 1, piece(b"b"), self.owner)
        with self.assertRaises(AiError):
            files.seal(key, self.owner)
        files.add_part(key, 0, piece(b"c" * files.PART), self.owner)
        with self.assertRaises(AiError):
            files.seal(key, self.owner)
        self.assertIsNone(files.claim_validation())
        self.assertEqual(codex_history.listing(self.session.pk, {}, self.owner)["items"], [])

    def test_205_mixed_files_at_same_timestamp_are_searchable_outside_recent_window(self):
        now = timezone.now()
        old, new = [], []
        for i in range(205):
            key = f"{'pi-file' if i % 2 else 'codex-art'}-{i:03}"
            meta = dict(id=key, session=self.session, owner_email=self.owner.email, scope_json=self.session.scope_json,
                        client_request_id=key, request_digest=digest(key), generation=1, created_at=now,
                        size_bytes=1, sha256=sha(b"x"), file_name=f"条目-{i:03}.txt",
                        mime_type="text/plain", direction="input")
            if i % 2:
                old.append(PiFile(**meta, payload=b"x", operation=self.op if i == 1 else None))
            else:
                new.append(CodexArtifact(**meta, validation_status="passed", operation=self.op if i == 0 else None))
        with mutation():
            PiFile.objects.bulk_create(old)
            CodexArtifact.objects.bulk_create(new)
            CodexPart.objects.bulk_create([files._piece(row, 0, b"x") for row in new])
        with CaptureQueriesContext(connection) as log:
            recent = pi_service.detail(self.session.pk, self.owner)["files"]
            cursor, all_ids = "", []
            for count in (100, 100, 5):
                page = codex_history.listing(self.session.pk, {"cursor": cursor, "limit": "100"}, self.owner)
                self.assertEqual(len(page["items"]), count)
                cursor = page["nextCursor"]
                all_ids.extend(item["id"] for item in page["items"])
            found = codex_history.listing(self.session.pk, {"q": "条目-000", "format": ".TXT"}, self.owner)
        self.assertFalse(any('"payload"' in q["sql"] or '"ai_codex_parts"' in q["sql"] for q in log))
        self.assertIsNone(cursor)
        self.assertEqual(all_ids, sorted((row.pk for row in old + new), reverse=True))
        self.assertEqual([item["id"] for item in recent], all_ids[:100])
        self.assertEqual([item["id"] for item in found["items"]], [all_ids[-1]])
        self.verify_download(all_ids[-1], b"x")
        params = {"operationId": self.op.pk}
        pair = codex_history.listing(self.session.pk, params, self.owner)
        self.assertEqual([item["id"] for item in pair["items"]], [old[0].pk, new[0].pk])
        narrowed = codex_history.listing(self.session.pk, dict(params, limit=1), self.owner)
        with self.assertRaises(AiError):
            codex_history.listing(self.session.pk, {"cursor": narrowed["nextCursor"]}, self.owner)

    def test_expiry_releases_only_incomplete_uploads(self):
        key = self.reserve()
        files.add_part(key, 0, piece(b"x"), self.owner)
        sealed = self.stage()
        with mutation():
            CodexArtifact.objects.filter(pk=key).update(expires_at=timezone.now() - timedelta(days=1))
        with self.assertRaises(AiError):
            files.status(key, self.owner)
        self.reserve()
        self.assertFalse(CodexArtifact.objects.filter(pk=key).exists())
        self.assertFalse(CodexPart.objects.filter(artifact_id=key).exists())
        self.validate(sealed)

    def test_delivery_waits_for_all_outputs_and_same_original_can_retry_once_per_attempt(self):
        with mutation():
            self.op.status = "succeeded"
            self.op.save(update_fields=["status"])
            self.session.status, self.session.active_operation_id = "idle", ""
            self.session.save(update_fields=["status", "active_operation_id"])
            for name in ("a.xlsx", "b.docx"):
                row = CodexArtifact.objects.create(
                    id=uid("codex-art"), session=self.session, operation=self.op, owner_email=self.owner.email,
                    client_request_id=uid("req"), request_digest=sha(b"x"), generation=1, file_name=name,
                    scope_json=self.session.scope_json, mime_type=files.MIME[name.split(".")[1]],
                    size_bytes=1, sha256=sha(b"x"), direction="output", validation_status="pending",
                    preview_status="pending", manifest_json='{"sourcePath":null}')
                files._piece(row, 0, b"x").save(force_insert=True)

        def delivery():
            detail = pi_service.detail(self.session.pk, self.owner)
            state = detail["operations"][0].get("deliveryStatus")
            listed = pi_service.listing({}, self.owner)
            label = next(s for s in listed["items"] if s["id"] == self.session.pk)["latestOperationStatus"]
            self.assertEqual(label, state or "succeeded")
            return state

        self.assertEqual(delivery(), "file_pending")
        key, token, _, _ = files.claim_validation()
        with mutation():
            CodexArtifact.objects.filter(pk=key).update(preview_lease_until=timezone.now()-timedelta(seconds=1))
        next_id, other_token, _, _ = files.claim_validation()
        files.finish_validation(next_id, other_token, valid=True, preview=b"%PDF-test",
                                mime="application/pdf", count=2, reason="")
        self.assertEqual(delivery(), "file_failed")
        payload = {"sha256": sha(b"x"), "attempt": 0}
        with self.assertRaises(AiError):
            files.revalidate(key, payload, self.other)
        with self.assertRaises(AiError):
            files.revalidate(key, dict(payload, sha256=sha(b"wrong")), self.owner)
        with self.assertRaises(AiError):
            files.revalidate(next_id, payload, self.owner)
        with self.assertRaises(AiError):
            self.content(key)
        with mutation():
            self.session.status = "unknown"
            self.session.save(update_fields=["status"])
        with patch.object(files, "_command", side_effect=AssertionError("no Runner")):
            for _ in range(2):
                self.assertEqual(files.revalidate(key, payload, self.owner)["file"]["validationStatus"], "pending")
            self.assertEqual(delivery(), "file_pending")
            self.assertFalse(files.finish_validation(key, token, valid=True, mime="", preview=None, reason=""))
            self.validate(key, count=3, mime="application/json", preview=b'{"sheets":[]}')
        self.assertIsNone(delivery())
        current = CodexArtifact.objects.get(pk=key)
        self.assertEqual(current.manifest_json, '{"sourcePath":null}')
        self.assertEqual(current.validation_retries, 1)
        self.assertEqual(files.file_record(current)["manifest"]["previewCount"], 3)
        self.assertEqual(files.revalidate(key, payload, self.owner)["file"]["validationStatus"], "passed")
        self.assertIsNone(files.claim_validation())
        self.verify_download(key, b"x")
        self.assertEqual(PiSession.objects.get(pk=self.session.pk).status, "unknown")

    def test_invalid_file_cannot_retry_and_template_metadata_does_not_mutate_manifest(self):
        key = self.stage()
        self.validate(key, valid=False, reason="格式、内容或资源限制校验未通过")
        with self.assertRaises(AiError):
            files.revalidate(key, {"sha256": sha(b"x"), "attempt": 0}, self.owner)
        key = self.reserve(fileName="report.html", mimeType="text/html")
        files.add_part(key, 0, piece(b"x"), self.owner)
        original = files.seal(key, self.owner)["file"]["manifest"]
        self.validate(key, count="report")
        row = CodexArtifact.objects.get(pk=key)
        self.assertEqual(row.manifest_json, canonical(original))
        self.assertTrue(files.file_record(row)["manifest"]["reportTemplate"])

    def test_validation_queue_bound_and_timeout(self):
        keys = [self.stage() for _ in range(8)]
        with self.assertRaises(AiError) as full:
            self.reserve()
        self.assertEqual(full.exception.status, 429)
        key, token, *_ = files.claim_validation()
        self.assertIsNone(files.claim_validation())
        stale = timezone.now() - timedelta(minutes=5)
        with mutation():
            CodexArtifact.objects.filter(pk=key).update(preview_lease_until=stale)
            CodexArtifact.objects.exclude(pk=key).update(expires_at=stale)
        self.assertFalse(files.finish_validation(key, token, valid=True, preview=None, mime="", reason=""))
        self.assertIsNone(files.claim_validation())
        self.assertEqual(CodexArtifact.objects.filter(pk__in=keys, validation_status="failed").count(), 8)
        with self.assertRaises(AiError):
            self.content(key)
        self.stage()

    def test_scope_change_during_validation_blocks_bytes_and_late_preview(self):
        first = self.stage()
        self.validate(first, preview=b"x", mime="text/plain")
        second = self.stage()
        key, token, *_ = files.claim_validation()
        self.assertEqual(key, second)
        with self.assertRaises(AiError):
            pi_service.download(first, self.other, content=True)
        AppUser.objects.filter(pk=self.owner.email).update(
            scope={"warehouses": ["B"], "platforms": ["京东"], "channels": []})
        self.assertTrue(files.finish_validation(key, token, valid=True, preview=b"x", mime="text/plain", reason=""))
        self.assertEqual(CodexArtifact.objects.get(pk=key).validation_status, "failed")
        self.assertFalse(CodexPart.objects.filter(artifact_id=key, purpose="preview").exists())
        for params in ({}, {"preview": "1"}):
            with self.assertRaises(AiError):
                self.content(first, **params)
        with self.assertRaises(AiError):
            codex_history.listing(self.session.pk, {}, self.owner)

    def test_disabled_write_replays_legacy_without_bypassing_validation(self):
        data = dict(clientRequestId="before", fileName="old.txt", mimeType="text/plain", base64="eA==")
        os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = "false"
        old = pi_service.upload(self.session.pk, data, self.owner)["file"]
        os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = "true"
        self.assertEqual(pi_service.upload(self.session.pk, data, self.owner)["file"], old)
        data["clientRequestId"] = "after"
        new = pi_service.upload(self.session.pk, data, self.owner)["file"]
        self.assertEqual(new["validationStatus"], "pending")
        self.validate(new["id"], valid=False, reason="校验拒绝")
        os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = "false"
        with self.assertRaises(AiError):
            pi_service.upload(self.session.pk, data, self.owner)
        with self.assertRaises(AiError):
            self.content(new["id"])
        self.assertEqual(self.content(old["id"])["base64"], "eA==")
        self.assertEqual(PiFile.objects.count(), 1)

    def test_workspace_refusal_and_corrupt_output_before_publish(self):
        with patch.object(files, "_command", return_value={"capacity": False}):
            with self.assertRaises(AiError) as error:
                files.send_inputs(self.op, [])
            self.assertEqual(error.exception.code, "workspace_capacity")
        item = manifest(b"original")
        reply = {"part": 0, "sha256": item["sha256"], "base64": piece(b"modified")["base64"]}
        with patch.object(files, "_command", return_value=reply), tempfile.TemporaryFile() as spool:
            with self.assertRaises(AiError) as error:
                files.stage_outputs(self.op, [item], spool)
            self.assertEqual(error.exception.status, 503)
        self.assertFalse(CodexArtifact.objects.exists())

    def test_round_limits_include_inputs_and_previews_have_separate_cap(self):
        key = self.stage()
        self.validate(key)
        self.op.payload_json = canonical({"engine": "codex", "fileIds": [key]})
        files._round(self.session, self.op, 50 * files.MIB - 1, 20)
        for size, count in ((50 * files.MIB, 1), (1, 21)):
            with self.assertRaises(AiError) as error:
                files._round(self.session, self.op, size, count)
            self.assertEqual(error.exception.status, 413)
        key = self.stage()
        self.validate(key, preview=b"x" * (10 * files.MIB + 1), mime="text/plain")
        row = CodexArtifact.objects.get(pk=key)
        self.assertEqual((row.preview_status, row.preview_size), ("failed", 0))
        self.verify_download(key, b"x")
        with self.assertRaises(AiError):
            self.content(key, preview="1")
