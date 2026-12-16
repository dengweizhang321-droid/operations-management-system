"""Batch 3 backend governance & performance tests."""
import base64
import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from access_control.models import AccessRole, AppUser
from inventory import consumers as inventory_consumers
from inventory.errors import InventoryApiError
from sales.auth import Principal

from . import (
    chat,
    dingtalk_bot_credentials,
    dingtalk_transport,
    dispatch_limits,
    health,
    knowledge,
    models as m,
    pi_codex,
    pi_gateway,
    pi_native,
    pi_service,
    pi_worker,
    report_library,
    transport,
    views,
)
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, digest, uid


class HealthCheckOptimizationTests(SimpleTestCase):
    def setUp(self):
        health.clear_static_contract_cache()

    def tearDown(self):
        health.clear_static_contract_cache()

    def test_static_contract_cache_reuses_within_ttl_and_invalidates_on_migration_change(self):
        migration_state = [(42, "hash-a")]
        migration_sqls = []

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                self._sql = sql
                if "django_migrations" in sql:
                    migration_sqls.append(sql)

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
            self.assertTrue(migration_sqls)
            for sql in migration_sqls:
                self.assertIn("COUNT(name)", sql)
                self.assertNotIn("MAX(id)", sql)
            migration_state[0] = (43, "hash-b")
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
        with patch.dict(os.environ, {"PI_WORKER_MAX_CONCURRENT_OPERATIONS": "not-an-int"}):
            with self.assertRaises(SystemExit):
                pi_worker.concurrency_limit()

    def test_socket_cancel_poll_interval_reduced_db_load(self):
        self.assertEqual(transport._CANCEL_WATCH_INTERVAL_SECONDS, 0.75)

    def test_lightweight_write_excludes_external_http_actions(self):
        rf = RequestFactory()
        req_profile_test = rf.post("/internal/ai/space/profiles", data=json.dumps({"action": "test"}), content_type="application/json")
        req_profile_save = rf.post("/internal/ai/space/profiles", data=json.dumps({"action": "create"}), content_type="application/json")
        req_channel_send = rf.post("/internal/ai/channels", data=json.dumps({"action": "send"}), content_type="application/json")
        req_channel_test = rf.post("/internal/ai/channels", data=json.dumps({"action": "test"}), content_type="application/json")
        req_channel_save = rf.post("/internal/ai/channels", data=json.dumps({"action": "create"}), content_type="application/json")
        self.assertFalse(views._is_lightweight_write(req_profile_test, "space/profiles"))
        self.assertTrue(views._is_lightweight_write(req_profile_save, "space/profiles"))
        self.assertFalse(views._is_lightweight_write(req_channel_send, "channels"))
        self.assertFalse(views._is_lightweight_write(req_channel_test, "channels"))
        self.assertTrue(views._is_lightweight_write(req_channel_save, "channels"))

    def test_inventory_consumer_rejects_offset_limit_page_overflow(self):
        with self.assertRaises(InventoryApiError):
            inventory_consumers.validate_consumer_request({
                "operation": "inventory_health",
                "warehouse": None,
                "category": None,
                "status": None,
                "query": None,
                "limit": 10,
                "offset": 100_000,
            })
        valid = inventory_consumers.validate_consumer_request({
            "operation": "inventory_health",
            "warehouse": None,
            "category": None,
            "status": None,
            "query": None,
            "limit": 20,
            "offset": 100_000,
        })
        self.assertEqual(valid["offset"], 100_000)

    def test_knowledge_fit_context_block_handles_non_verbatim_oversized_entry(self):
        long_content = ("无关前缀信息" * 800) + "核心关键毛利率计算口径说明" + ("后续补充文本" * 800)
        entry = SimpleNamespace(
            id="k-oversized",
            source_ref="doc/gross-margin",
            title="毛利计算规范",
            content=long_content,
            tags_json="[]",
            updated_at=timezone.now(),
        )
        # Query does NOT appear verbatim in content, forcing _fit_context_block to match via _terms(query)
        fitted = knowledge._fit_context_block(entry, "核算 毛利率 口径", 600)
        self.assertIsNotNone(fitted)
        self.assertLessEqual(len(fitted), 600)
        self.assertIn("毛利率", fitted)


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

    def test_dingtalk_keychain_decrypt_retries_once_on_invalid_tag(self):
        old_key = b"\x11" * 32
        new_key = b"\x22" * 32
        nonce = b"\x33" * 12
        config = {
            "profile": "default",
            "corpId": "dingcorp123",
            "unifiedAppId": "app-id-1",
            "robotCode": "robot-1",
            "robotName": "测试机器人",
        }
        aad = canonical(dingtalk_bot_credentials.identity(config)).encode("utf-8")
        plaintext = canonical({
            "identity": dingtalk_bot_credentials.identity(config),
            "appKey": "robot-1",
            "appSecret": "sec-1",
        }).encode("utf-8")
        ciphertext = AESGCM(new_key).encrypt(nonce, plaintext, aad)
        envelope = {
            "version": 1,
            "backend": "macos_keychain_aes256gcm",
            "nonceBase64": base64.b64encode(nonce).decode("ascii"),
            "ciphertextBase64": base64.b64encode(ciphertext).decode("ascii"),
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            cred_path = Path(tmpdir).resolve() / "bot-creds.json"
            cred_path.write_text(json.dumps(envelope), encoding="utf-8")
            # Prime cache with stale old_key; rotation returns new_key after InvalidTag clears cache.
            with patch.dict(os.environ, {"TERUISI_DINGTALK_BOT_CREDENTIALS": str(cred_path)}), \
                    patch.object(dingtalk_bot_credentials.sys, "platform", "darwin"), \
                    patch.object(dingtalk_bot_credentials, "_mac_master_key", side_effect=[old_key, new_key]) as key_mock:
                app_key, app_secret = dingtalk_bot_credentials.read_credentials(config)
                self.assertEqual((app_key, app_secret), ("robot-1", "sec-1"))
                self.assertEqual(key_mock.call_count, 2)

    def test_dingtalk_token_auth_error_detection(self):
        err_401 = dingtalk_transport.DingTalkDeliveryError(
            "unauthorized", "dingtalk_send_rejected", 503, {"transport": {"httpStatus": 401}},
        )
        err_code = dingtalk_transport.DingTalkDeliveryError(
            "bad token", "dingtalk_send_rejected", 503, {"platformCode": "InvalidAccessToken"},
        )
        err_provider = transport.ProviderHttpError(401)
        err_other = dingtalk_transport.DingTalkDeliveryError(
            "rate limit", "dingtalk_send_rejected", 503, {"transport": {"httpStatus": 429}},
        )
        self.assertTrue(dingtalk_transport._is_token_auth_error(error=err_401))
        self.assertTrue(dingtalk_transport._is_token_auth_error(error=err_code))
        self.assertTrue(dingtalk_transport._is_token_auth_error(error=err_provider))
        self.assertTrue(dingtalk_transport._is_token_auth_error(reply={"errcode": 40014}))
        self.assertFalse(dingtalk_transport._is_token_auth_error(error=err_other))
        self.assertFalse(dingtalk_transport._is_token_auth_error(reply={"errcode": 0}))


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

            # pi_worker.bridge catches ai_chat_quota_exceeded and replies via gateway_response without raising/freezing.
            dispatched = []
            with patch.object(pi_worker, "runner_dispatch", side_effect=lambda *a, **kw: dispatched.append((a, kw))):
                pi_worker.bridge(op, {"pendingGatewayRequests": [payload]}, engine="pi")
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0][0][1], "gateway_response")
            self.assertEqual(dispatched[0][0][2]["response"], {"error": "ai_chat_quota_exceeded"})

            # New prompt() call is also gated cleanly by dispatch_budget with 429.
            sess_new = pi_service.create_session({"clientRequestId": uid("sess"), "engine": "pi"}, self.admin)["session"]
            with self.assertRaises(AiError) as prompt_caught:
                pi_service.prompt(
                    sess_new["id"],
                    {"clientRequestId": uid("prompt"), "message": "超额提问", "modelId": self.model.id},
                    self.admin,
                )
            self.assertEqual((prompt_caught.exception.code, prompt_caught.exception.status), ("ai_chat_quota_exceeded", 429))

    def test_pi_prompt_idempotent_replay_succeeds_even_after_skill_removed_or_quota_exhausted(self):
        lib = report_library.snapshot()
        default_skill_id = lib["config"]["skills"][0]["id"]
        sess = pi_service.create_session({"clientRequestId": uid("sess"), "engine": "codex"}, self.admin)["session"]
        req_id = uid("prompt-replay")
        body = {"clientRequestId": req_id, "message": f"/skill:{default_skill_id} 复盘", "modelId": self.model.id}
        first = pi_service.prompt(sess["id"], body, self.admin)
        # Simulate skill validation failure + zero quota; idempotent replay MUST still succeed!
        with patch.object(report_library, "validate_skill_mentions", side_effect=AiError("skill disabled", "invalid_request", 400)), \
                patch.dict(os.environ, {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "1"}):
            replayed = pi_service.prompt(sess["id"], body, self.admin)
        self.assertEqual(replayed["operation"]["id"], first["operation"]["id"])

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

    def test_chat_visual_analysis_prompt_enabled_only_for_web_chat_never_dingtalk(self):
        captured_systems = []

        def fake_turn(model, frames, system, tools, **kwargs):
            captured_systems.append(system)
            return {
                "text": "测试回复",
                "calls": [],
                "frame": {"role": "assistant", "content": "测试回复"},
                "usage": {},
                "stop_reason": "stop",
            }

        with patch.object(chat.transport, "catalog", return_value=[]), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            chat.answer(
                {"clientRequestId": uid("web-chat"), "message": "查一下最近7天销售趋势", "modelId": self.model.id},
                self.admin,
                uid("req-web"),
            )
        self.assertEqual(len(captured_systems), 1)
        self.assertIn("```analysis", captured_systems[0])

        # DingTalk session must NEVER receive web-only ```analysis visual block instructions.
        captured_systems.clear()
        dt_session = m.AiDingTalkSession.objects.create(
            id="session-dt-visual-iso",
            config_digest="a" * 64,
            corp_id="fixture",
            robot_code="fixture",
            sender_id="staff-1",
            conversation_type="2",
            external_conversation_id="cid-test",
            owner_email=self.admin.email,
        )
        freshness_tool = {
            "name": "get_data_freshness",
            "title": "数据水位",
            "description": "水位",
            "inputSchema": {"type": "object", "properties": {}},
            "execution": {"maxCallsPerRequest": 3},
        }
        with patch.object(chat.transport, "catalog", return_value=[freshness_tool]), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {}}), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            chat.answer(
                {
                    "clientRequestId": uid("dt-chat"),
                    "message": "查一下最近7天销售趋势",
                    "modelId": self.model.id,
                    "workspaceModule": "ai",
                    "conversationId": dt_session.conversation_id,
                },
                self.admin,
                uid("req-dt"),
                dingtalk_session=dt_session,
                channel_guard=lambda: None,
            )
        self.assertEqual(len(captured_systems), 1)
        self.assertNotIn("```analysis", captured_systems[0])

        # Pi default agent model gateway also injects ```analysis visual reporting instructions.
        pi_op = self._create_pi_op(engine="pi", message="分析最近7天销售和退款日趋势")
        pi_captured = []

        def fake_pi_turn(model, frames, system, tools, **kwargs):
            pi_captured.append(system)
            return {
                "text": "Pi回复",
                "calls": [],
                "frame": {"role": "assistant", "content": "Pi回复"},
                "usage": {},
                "stop_reason": "stop",
            }

        token = pi_worker.gateway_capability(pi_op)["capability"]
        gw_payload = {
            **pi_worker.identity(pi_op),
            "kind": "model",
            "requestId": "pi-visual-check",
            "capability": token,
            "messages": [{"role": "user", "content": "分析最近7天销售和退款日趋势"}],
            "tools": [],
            "admission": pi_native.admission(pi_op),
        }
        with patch.dict(os.environ, {"AI_SECRET_ENCRYPTION_KEY": "a1b2c3d4e5f60718293a4b5c6d7e8f90" * 2}), \
                patch.object(pi_gateway, "catalog", return_value=(None, [])), \
                patch.object(pi_gateway.provider, "turn", side_effect=fake_pi_turn):
            pi_gateway.execute(gw_payload, "m" * 32)
        self.assertEqual(len(pi_captured), 1)
        self.assertIn("```analysis", pi_captured[0])


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class AuditFixesRegressionTests(TestCase):
    def setUp(self):
        self.admin = Principal("admin@example.invalid", "管理员", "admin", None)
        self.other_user = Principal("other@example.invalid", "同事", "analyst", None)
        now = timezone.now()
        admin_role, _ = AccessRole.objects.get_or_create(
            code="admin", defaults={"label": "管理员", "description": "admin", "rank": 1, "permissions": []},
        )
        analyst_role, _ = AccessRole.objects.get_or_create(
            code="analyst", defaults={"label": "分析员", "description": "analyst", "rank": 2, "permissions": []},
        )
        AppUser.objects.update_or_create(
            email=self.admin.email,
            defaults={"display_name": "管理员", "role": admin_role, "status": "active", "created_at": now, "updated_at": now},
        )
        AppUser.objects.update_or_create(
            email=self.other_user.email,
            defaults={"display_name": "同事", "role": analyst_role, "status": "active", "created_at": now, "updated_at": now},
        )
        m.AiDataRevision.objects.get_or_create(domain="ai-assistant", defaults={"revision": 1})
        m.AiWriteAuthority.objects.get_or_create(
            id=1, defaults={"authority_epoch": 1, "cutover_id": "test-cutover"},
        )
        self.model = m.AiModels.objects.create(
            id="audit-fix-model",
            name="审计测试模型",
            protocol="openai_compatible",
            model_type="text",
            model_name="gpt-4.1",
            base_url="https://api.openai.com/v1",
            api_key_encrypted="enc",
            api_key_suffix="1234",
            status="enabled",
            is_default_text_model=1,
            max_tokens=1024,
            generation_options_json=json.dumps({
                "contextWindowTokens": 4096,
                "pricing": {"inputPerMillionCents": 100, "outputPerMillionCents": 200, "currency": "CNY"},
            }),
        )

    def test_fit_context_never_drops_active_user_turn_after_round_notice(self):
        from . import chat, model_capabilities

        # Single live turn with a large tool result + trailing round notice must NOT
        # treat the round notice as a new user turn and slice away the real question.
        transcript = [
            {"role": "user", "content": "请分析12月店铺销售排名"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_sales", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 10000},
        ]
        transcript = chat._append_round_notice(transcript, "本轮只生成最终回答，不再调用工具。")
        with self.assertRaises(AiError) as ctx:
            model_capabilities.fit_context(self.model, transcript, "system", [])
        self.assertEqual(ctx.exception.code, "ai_context_budget_exceeded")

        # When older historical turns exist, fit_context drops only the older turns
        # and keeps the current user turn + tool result + round notice intact.
        with_history = [
            {"role": "user", "content": "历史旧问题 " + ("旧" * 3000)},
            {"role": "assistant", "content": "历史旧回答"},
            {"role": "user", "content": "当前真实问题"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_sales", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"rows":[1,2,3]}'},
        ]
        with_history = chat._append_round_notice(with_history, "剩余调用提示")
        fitted, info = model_capabilities.fit_context(self.model, with_history, "system", [])
        self.assertEqual(fitted[0]["content"], "当前真实问题")
        self.assertEqual(fitted[-1]["content"], "剩余调用提示")
        self.assertGreater(info["droppedMessages"], 0)

    def test_model_cost_summary_normalizes_raw_pi_dispatch_usage_tokens(self):
        from . import model_cost_summary, pi_models as pm

        session = pm.PiSession.objects.create(
            id="pi-cost-sess", owner_email=self.admin.email, actor_role="admin", scope_json="null",
            client_request_id="sess-cost", request_digest="d", status="idle", epoch=1, generation=1,
        )
        op = pm.PiOperation.objects.create(
            id="pi-cost-op", session=session, seq=1, epoch=1, generation=1, actor_role="admin",
            client_request_id="req-cost", request_digest="d", kind="prompt",
            status="succeeded", model_id=self.model.id, model_version=self.model.version,
            payload_json="{}",
        )
        pm.PiDispatch.objects.create(
            id="pi-cost-disp", operation=op, kind="codex_model", request_id="r1", request_digest="d",
            status="completed",
            usage_json=json.dumps({
                "input_tokens": 1200,
                "output_tokens": 350,
                "input_tokens_details": {"cached_tokens": 400},
                "costExactCents": 1.25,
            }),
        )
        summary = model_cost_summary.summary(self.admin, days=30)
        item = next(row for row in summary["items"] if row["modelId"] == self.model.id)
        self.assertEqual(item["inputTokens"], 1200)
        self.assertEqual(item["outputTokens"], 350)
        self.assertEqual(item["cachedInputTokens"], 400)

    def test_knowledge_skips_malformed_allowed_roles_json_without_crashing(self):
        from . import knowledge

        m.AiKnowledgeEntries.objects.create(
            id="k-bad", source_type="business_metric", source_ref="doc/bad", content_digest="d-bad",
            title="坏角色数据", content="销售口径说明", tags_json="[]",
            allowed_roles_json="{broken-json", status="active",
        )
        m.AiKnowledgeEntries.objects.create(
            id="k-good", source_type="business_metric", source_ref="doc/good", content_digest="d-good",
            title="销售口径说明", content="销售口径说明详情", tags_json='["销售"]',
            allowed_roles_json='["admin","analyst"]', status="active",
        )
        result = knowledge.search("销售口径说明", self.admin)
        self.assertEqual([item["id"] for item in result["items"]], ["k-good"])

    def test_mcp_service_principal_allows_readonly_and_audit_only_blocks_writes(self):
        from .policy import current_principal

        mcp = Principal("mcp-0123456789abcdef01234567@service.teruisi.local", "MCP", "admin", None)
        self.assertEqual(current_principal(mcp, write=False).email, mcp.email)
        with self.assertRaises(AiError):
            current_principal(mcp, write=True)
        with self.assertRaises(AiError):
            current_principal(mcp, write=False, background=True)

    def test_admin_personal_conversations_are_owner_isolated(self):
        from . import chat

        other_conv = m.AiConversations.objects.create(
            id="other-private", title="同事私有对话", created_by=self.other_user.email,
        )
        m.AiConversationScopes.objects.create(conversation=other_conv, scope_json="null")
        admin_ids = [row["id"] for row in chat.listing({}, self.admin)["items"]]
        self.assertNotIn("other-private", admin_ids)

    def test_stale_chat_receipt_does_not_block_model_config_and_active_pi_op_does(self):
        from datetime import timedelta
        from . import configuration, pi_models as pm

        stale_time = timezone.now() - timedelta(hours=2)
        m.AiChatRequestReceipts.objects.create(
            id="rcpt-stale", owner_email=self.admin.email, client_request_id="stale-1",
            request_digest="d", status="dispatched", model_id=self.model.id,
            admitted_at=stale_time, updated_at=stale_time,
        )
        self.assertFalse(configuration.model_has_active_execution([self.model.id]))

        session = pm.PiSession.objects.create(
            id="pi-lock-sess", owner_email=self.admin.email, actor_role="admin", scope_json="null",
            client_request_id="sess-lock", request_digest="d", status="running", epoch=1, generation=1,
        )
        pm.PiOperation.objects.create(
            id="pi-lock-op", session=session, seq=1, epoch=1, generation=1, actor_role="admin",
            client_request_id="req-lock", request_digest="d", kind="prompt",
            status="running", model_id=self.model.id, model_version=self.model.version,
            payload_json="{}",
        )
        self.assertTrue(configuration.model_has_active_execution([self.model.id]))

    def test_empty_string_tool_arguments_accepted_for_zero_arg_tools(self):
        from .provider_stream import ProviderStream

        stream = ProviderStream("anthropic", lambda _: None)
        events = [
            {"type": "message_start", "message": {"id": "m1", "role": "assistant", "content": [], "usage": {}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "tu1", "name": "get_data_freshness", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": ""}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {}},
            {"type": "message_stop"},
        ]
        for ev in events:
            stream.feed(("data: " + json.dumps(ev) + "\n\n").encode())
        finished = stream.finish()
        self.assertEqual(finished["content"][0]["input"], {})
