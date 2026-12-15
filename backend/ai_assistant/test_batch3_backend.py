"""Batch 3 backend governance & performance tests."""
import base64
import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from sales.auth import Principal

from . import (
    chat,
    dingtalk_bot_credentials,
    dingtalk_transport,
    dispatch_limits,
    health,
    models as m,
    pi_codex,
    pi_gateway,
    pi_native,
    pi_service,
    pi_worker,
    report_library,
    transport,
)
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, digest, uid


class HealthCheckOptimizationTests(SimpleTestCase):
    def setUp(self):
        health.clear_static_contract_cache()

    def tearDown(self):
        health.clear_static_contract_cache()

    def test_static_contract_cache_reuses_within_ttl_and_invalidates_on_migration_change(self):
        migration_state = [(42, 42)]

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                self._sql = sql

            def fetchone(self):
                if "pg_auth_members" in self._sql:
                    return None
                if "pg_roles" in self._sql:
                    return ("teruisi_ai_writer", False, False, False, False, False)
                if "SHOW transaction_read_only" in self._sql:
                    return ("off",)
                if "has_schema_privilege" in self._sql:
                    return (False, False)
                if "django_migrations" in self._sql:
                    return migration_state[0]
                return None

        fake_conn = SimpleNamespace(vendor="postgresql", cursor=lambda: FakeCursor())
        fake_auth = SimpleNamespace(
            status="postgres",
            authority_epoch=1,
            cutover_id="cutover-1",
            migration_verify_run_id="run-1",
        )
        fake_rev = SimpleNamespace(revision=3, source_digest="a" * 64)
        fake_run = SimpleNamespace(
            source_snapshot_digest="a" * 64,
            target_snapshot_digest="a" * 64,
            source_counts={"x": 1},
            target_counts={"x": 1},
        )

        with override_settings(
            DJANGO_PROCESS_ROLE="ai_writer",
            DJANGO_ENVIRONMENT="production",
            AI_WRITE_AUTHORITY_EPOCH="1",
            AI_WRITE_CUTOVER_ID="cutover-1",
        ), patch.object(health, "connection", fake_conn), \
                patch.object(health.transaction, "atomic", return_value=FakeCursor()), \
                patch.object(health.AiWriteAuthority.objects, "get", return_value=fake_auth), \
                patch.object(health.AiDataRevision.objects, "get", return_value=fake_rev), \
                patch.object(health.AiMigrationRun.objects, "get", return_value=fake_run), \
                patch.object(health, "_verify_static_contract") as verify_static:
            first = health.check()
            second = health.check()
            self.assertEqual(first["status"], "ready")
            self.assertEqual(second["status"], "ready")
            self.assertEqual(verify_static.call_count, 1)

            # New migration invalidates the cached static verification immediately.
            migration_state[0] = (43, 43)
            health.check()
            self.assertEqual(verify_static.call_count, 2)

            # force_full bypasses cache even with identical fingerprint.
            health.check(force_full=True)
            self.assertEqual(verify_static.call_count, 3)

    def test_verify_static_contract_uses_batched_privilege_and_column_queries(self):
        executed = []

        class BatchCursor:
            def execute(self, sql, params=None):
                executed.append((sql, params))
                self._sql = sql

            def fetchall(self):
                if "CROSS JOIN unnest" in self._sql:
                    # Trigger an immediate controlled mismatch to verify the batched SQL path ran
                    return [("ai_models", "TRUNCATE", True)]
                return []

        with self.assertRaisesRegex(ValueError, "privileges differ"):
            health._verify_static_contract(BatchCursor(), writer=True)
        self.assertEqual(len(executed), 1)
        self.assertIn("CROSS JOIN unnest", executed[0][0])


class PiWorkerAndTransportTuningTests(SimpleTestCase):
    def test_pi_worker_concurrency_limit_bounds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PI_WORKER_MAX_CONCURRENT_OPERATIONS", None)
            self.assertEqual(pi_worker.concurrency_limit(), 4)
        with patch.dict(os.environ, {"PI_WORKER_MAX_CONCURRENT_OPERATIONS": "6"}):
            self.assertEqual(pi_worker.concurrency_limit(), 6)
        with patch.dict(os.environ, {"PI_WORKER_MAX_CONCURRENT_OPERATIONS": "0"}):
            with self.assertRaises(SystemExit):
                pi_worker.concurrency_limit()

    def test_socket_cancel_poll_interval_reduced_db_load(self):
        self.assertEqual(transport._CANCEL_WATCH_INTERVAL_SECONDS, 0.75)


class DingTalkCacheOptimizationTests(SimpleTestCase):
    def setUp(self):
        dingtalk_bot_credentials.clear_key_cache()
        dingtalk_transport.clear_token_cache()

    def tearDown(self):
        dingtalk_bot_credentials.clear_key_cache()
        dingtalk_transport.clear_token_cache()

    def test_macos_keychain_master_key_cached_in_process(self):
        key_bytes = b"\x11" * 32
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=base64.b64encode(key_bytes).decode("ascii"), stderr=""
        )
        with patch.object(dingtalk_bot_credentials.subprocess, "run", return_value=completed) as run_mock:
            first = dingtalk_bot_credentials._mac_master_key(create_if_missing=False)
            second = dingtalk_bot_credentials._mac_master_key(create_if_missing=False)
            self.assertEqual(first, key_bytes)
            self.assertEqual(second, key_bytes)
            self.assertEqual(run_mock.call_count, 1)

            dingtalk_bot_credentials.clear_key_cache()
            third = dingtalk_bot_credentials._mac_master_key(create_if_missing=False)
            self.assertEqual(third, key_bytes)
            self.assertEqual(run_mock.call_count, 2)

    def test_dingtalk_token_cached_when_expire_in_present_and_cleared_on_401(self):
        with patch.object(
            dingtalk_transport,
            "_request_json",
            return_value={"accessToken": "tok-live-1", "expireIn": 7200},
        ) as req_mock:
            t1 = dingtalk_transport._fetch_token("bot-key", "bot-secret")
            t2 = dingtalk_transport._fetch_token("bot-key", "bot-secret")
            self.assertEqual(t1, "tok-live-1")
            self.assertEqual(t2, "tok-live-1")
            self.assertEqual(req_mock.call_count, 1)

            # Different secret does not collide in cache.
            dingtalk_transport._fetch_token("bot-key", "other-secret")
            self.assertEqual(req_mock.call_count, 2)

            dingtalk_transport.invalidate_token("bot-key", "bot-secret")
            dingtalk_transport._fetch_token("bot-key", "bot-secret")
            self.assertEqual(req_mock.call_count, 3)

    def test_dingtalk_token_not_cached_without_expire_in(self):
        with patch.object(
            dingtalk_transport,
            "_request_json",
            return_value={"accessToken": "tok-no-ttl"},
        ) as req_mock:
            dingtalk_transport._fetch_token("bot-key", "bot-secret")
            dingtalk_transport._fetch_token("bot-key", "bot-secret")
            self.assertEqual(req_mock.call_count, 2)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class UnifiedDispatchBudgetAndSkillBridgeTests(TestCase):
    def setUp(self):
        from . import tests as domain
        self.user = domain.AiDomainTests.user.__get__(self, UnifiedDispatchBudgetAndSkillBridgeTests)
        domain.AiDomainTests.setUp(self)
        dispatch_limits._warned.clear()
        self.admin = self.user("batch3-admin@example.invalid", "admin", None)
        self.model.generation_options_json = canonical({"openaiApiMode": "responses", "taskTimeoutMs": 60000})
        self.model.save(update_fields=["generation_options_json"])

    def _create_pi_op(self, engine="pi", message="普通提问"):
        session = pi_service.create_session(
            {"clientRequestId": uid("sess"), "engine": engine},
            self.admin,
        )["session"]
        pi_service.prompt(
            session["id"],
            {"clientRequestId": uid("prompt"), "message": message, "modelId": self.model.id},
            self.admin,
        )
        return pi_worker.claim()

    def test_pi_and_codex_dispatches_count_in_unified_budget_and_gate_before_freeze(self):
        op = self._create_pi_op(engine="pi", message="分析库存")
        PiDispatch.objects.create(
            id=uid("pi-disp"),
            operation=op,
            kind="model",
            request_id="already-used",
            request_digest=digest({"x": 1}),
            status="completed",
        )
        # Global limit = 1 should already be exhausted by the 1 PiDispatch row.
        with patch.dict(os.environ, {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "1"}):
            with self.assertRaises(AiError) as caught:
                chat.dispatch_budget(self.admin.email.lower(), self.model.id)
            self.assertEqual((caught.exception.code, caught.exception.status), ("ai_chat_quota_exceeded", 429))

            # Hitting quota through pi_gateway.execute rejects with 429 WITHOUT freezing the session!
            token = pi_worker.gateway_capability(op)["capability"]
            payload = {
                **pi_worker.identity(op),
                "kind": "model",
                "requestId": "quota-blocked-round",
                "capability": token,
                "messages": [{"role": "user", "content": "test"}],
                "tools": [],
                "admission": pi_native.admission(op),
            }
            with self.assertRaises(AiError) as gw_caught:
                pi_gateway.execute(payload, "n" * 32)
            self.assertEqual((gw_caught.exception.code, gw_caught.exception.status), ("ai_chat_quota_exceeded", 429))
            op.refresh_from_db()
            session = PiSession.objects.get(pk=op.session_id)
            self.assertEqual(op.status, "running")
            self.assertNotEqual(session.status, "unknown")
            self.assertFalse(
                PiDispatch.objects.filter(operation=op, request_id="quota-blocked-round").exists()
            )

    def test_report_library_skill_mention_flows_into_pi_and_codex_main_thread(self):
        # Seed a real report_library revision with default skills (including shop-diagnosis).
        lib = report_library.snapshot()
        default_skill_id = lib["config"]["skills"][0]["id"]

        # 1. Invalid skill mention fails fast at prompt() time.
        sess_bad = pi_service.create_session({"clientRequestId": uid("sess"), "engine": "codex"}, self.admin)["session"]
        with self.assertRaises(AiError):
            pi_service.prompt(
                sess_bad["id"],
                {"clientRequestId": uid("prompt"), "message": "/skill:nonexistent-method 请分析", "modelId": self.model.id},
                self.admin,
            )

        # 2. Valid /skill:<id> mention in Codex session is stored and injected into main thread only.
        op = self._create_pi_op(engine="codex", message=f"/skill:{default_skill_id} 复盘本周店铺转化")
        stored = json.loads(op.payload_json)
        self.assertEqual(stored.get("librarySkillIds"), [default_skill_id])

        captured = {}

        def fake_sse(url, body, headers, timeout, collector):
            captured["instructions"] = body["instructions"]
            return {"events": [], "usage": {}, "id": "resp-1"}

        with patch.object(pi_codex, "mcp_catalog", return_value=[]), \
                patch.object(pi_native, "authorize", return_value=None), \
                patch("ai_assistant.secrets.decrypt", return_value="sk-test"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=fake_sse):
            pi_codex.model_relay(
                {"requestId": "req-main", "admission": pi_native.admission(op), "body": {"input": []}},
                op,
                self.admin,
            )
            self.assertIn("本次任务采用的方法（文字指导，不授权新工具、脚本或外部操作）", captured["instructions"])
            self.assertIn(default_skill_id, captured["instructions"])

            # Subagent request must NOT receive the main-thread library skill injection.
            captured.clear()
            pi_codex.model_relay(
                {
                    "requestId": "req-sub",
                    "admission": pi_native.admission(op),
                    "body": {"input": [], "client_metadata": {"x-openai-subagent": "collab_spawn"}},
                },
                op,
                self.admin,
            )
            self.assertNotIn("本次任务采用的方法", captured["instructions"])
