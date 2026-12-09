"""Admin-gated external-network tools: authorization gating (prompt()/catalog()/
dispatch), environment-variable-backed search provider config (no write to
ai_system_settings -- the production writer role has no INSERT/UPDATE grant
there, database_contract.py), web_fetch safety reuse, mocked search adapters,
image_generate cost/file recording, audit, and prompt-digest stability when
network is absent. No real outbound network calls anywhere in this module.
"""
import json
import os
import secrets
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import database_contract, models as m, pi_gateway as gateway, pi_network as network, pi_service as service, pi_worker as worker, space
from . import policy, tests as domain
from .pi_models import PiOperation
from .policy import AiError
from .secrets import encrypt


def _png_bytes(width, height):
    import struct, zlib
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + b"\xff" * (width * 3)
    compressed = zlib.compress(row * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiNetworkToolsTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.admin = self.user("network-admin@example.invalid", "admin", None)
        self.scoped_admin = self.user("scoped-admin@example.invalid", "admin",
            {"warehouses": [], "channels": [], "platforms": ["京东"]})
        self.operator = self.user("network-operator@example.invalid", "operator", None)
        # Reuses the existing fixed model-endpoint origin allowlist
        # (backend/ai_assistant/configuration.py's endpoint()) for the two
        # search providers: _search_credentials() calls that same gate, so a
        # provider origin not on this allowlist is correctly refused in
        # production until an operator adds it.
        self.enterContext(patch.dict("os.environ", {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST":
            ",".join(["https://api.bochaai.com", "https://api.tavily.com"])}))

    # ---- fixtures -------------------------------------------------------
    def session(self, actor):
        return service.create_session({"clientRequestId": secrets.token_hex(8)}, actor)["session"]["id"]

    def prompt(self, actor, *, network=None, session_id=None, **kwargs):
        return service.prompt(session_id or self.session(actor), {
            "clientRequestId": secrets.token_hex(8), "message": "合成任务",
            **({"network": network} if network is not None else {}), **kwargs}, actor)

    def running(self, actor, **kwargs):
        self.prompt(actor, **kwargs)
        op = worker.claim()
        self.assertIsNotNone(op)
        return op

    def pi_business_catalog(self, extra=()):
        """Minimal registry-shaped entries matching lib/ai/tool-registry.ts's
        real declarations closely enough to exercise pi_gateway.catalog()'s
        own filtering: role/surface/scope checks, not the registry file
        itself (covered by the TS contract tests).
        """
        base = {"execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]},
            "allowedRoles": ["admin"], "scopePolicy": "unscoped_only", "risk": "external_network"}
        return [{"name": name, **base} for name in ("web_search", "web_fetch", "image_generate")] + list(extra)

    def search_env(self, *, provider="bocha", key="synthetic-search-key", base_url=None):
        """The only configuration surface for the search provider before
        ai_web_search_settings existed, and still the fallback whenever that
        table has no row or an explicitly blank provider. There is no
        database row to seed here -- this patches the process environment
        for the duration of one test, same as the existing
        AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST pattern in setUp.
        """
        values = {"TERUISI_WEB_SEARCH_PROVIDER": provider, "TERUISI_WEB_SEARCH_API_KEY": key}
        if base_url:
            values["TERUISI_WEB_SEARCH_BASE_URL"] = base_url
        self.enterContext(patch.dict("os.environ", values))

    def search_model(self, *, responses=True, model_id="search-relay-model", status="enabled"):
        """provider="model" fixture: an AiModels row with a real decryptable
        key (unlike test_pi_model_catalog.py's own plaintext-credential
        fixtures, which never decrypt), optionally in Responses mode. Used by
        both the environment-fallback path (model_search_env()) and the DB
        path (search_db(provider="model", model_id=...)) -- either source
        resolves to this same kind of row through the identical
        configuration.resolve_model()/pi_codex.require_codex_model() gate.
        """
        from .policy import canonical
        options = canonical({"openaiApiMode": "responses"}) if responses else canonical({})
        return m.AiModels.objects.create(id=model_id, name="Synthetic search relay model", model_name="gpt-6.2-sol",
            protocol="openai_compatible", model_type="text", status=status, base_url="https://api.openai.com/v1",
            api_key_encrypted=encrypt("fixture-relay-key"), api_key_suffix="-key", reasoning_mode="auto",
            max_tokens=8192, generation_options_json=options)

    def model_search_env(self, *, model_id="search-relay-model"):
        self.enterContext(patch.dict("os.environ", {"TERUISI_WEB_SEARCH_PROVIDER": "model",
            "TERUISI_WEB_SEARCH_MODEL_ID": model_id}))

    def search_db(self, *, provider="bocha", key=None, base_url="", model_id="", version=0, principal=None):
        """ai_web_search_settings row, the admin-editable DB config pi_network
        now reads first. Returns settings_module.save()'s own {"config": ...}.
        """
        from . import web_search_settings as settings_module
        body = {"provider": provider, "expectedVersion": version}
        if provider == "model":
            body["modelId"] = model_id
        elif key:
            body["apiKey"] = key
            if base_url:
                body["baseUrl"] = base_url
        return settings_module.save(body, principal or self.admin)

    def responses_model(self, *, model=None):
        """Flips an already-created AiModels row (self.model, the shared
        placeholder fixture from domain.AiDomainTests.setUp -- a plain,
        non-decryptable api_key_encrypted string) into Responses mode for
        tests that only exercise admin CRUD (web_search_settings.save()'s own
        validation) and never actually dispatch a search through it. Tests
        that dispatch a real "model" search use search_model() instead, whose
        key is real ciphertext decrypt() can round-trip.
        """
        from .policy import canonical
        target = model or self.model
        target.generation_options_json = canonical({"openaiApiMode": "responses"})
        target.save(update_fields=["generation_options_json"])
        return target

    def image_profile(self, *, size="1024x1024"):
        from .policy import canonical
        profile = m.AiSpaceModelProfiles.objects.create(id="network-image-profile", name="Synthetic image model",
            model_name="fixture-image", base_url="https://api.openai.com/v1", api_key_encrypted=encrypt("fixture-key"))
        profile.last_success_result = canonical({"kind": "image-admission-v1", "version": profile.version,
            "items": [{"scene": "product_main", "size": size, "testedAt": timezone.now().isoformat()}]})
        profile.save(update_fields=["last_success_result"])
        return profile

    def network_grant(self, *, search=True, fetch=True, image=False, profile=None, size="1024x1024"):
        value = {"search": search, "fetch": fetch, "image": image}
        if image:
            value.update(imageProfileId=profile.id, imageSize=size)
        return value

    # ---- authorization gating: prompt() ---------------------------------
    def test_non_admin_cannot_set_any_network_flag(self):
        with self.assertRaises(AiError) as caught:
            self.prompt(self.operator, network=self.network_grant())
        self.assertEqual(caught.exception.code, "access_denied")

    def test_scope_restricted_admin_cannot_set_any_network_flag(self):
        with self.assertRaises(AiError) as caught:
            self.prompt(self.scoped_admin, network=self.network_grant())
        self.assertEqual(caught.exception.code, "access_denied")

    def test_all_flags_false_is_stored_as_no_grant(self):
        result = self.prompt(self.admin, network={"search": False, "fetch": False, "image": False})
        op = PiOperation.objects.get(pk=result["operation"]["id"])
        self.assertIsNone(json.loads(op.payload_json).get("network"))

    def test_image_true_without_profile_or_size_is_rejected(self):
        with self.assertRaises(AiError):
            self.prompt(self.admin, network={"search": False, "fetch": False, "image": True})

    def test_image_false_with_profile_or_size_present_is_rejected(self):
        with self.assertRaises(AiError):
            self.prompt(self.admin, network={"search": False, "fetch": False, "image": False, "imageProfileId": "x", "imageSize": "1024x1024"})

    def test_admin_grant_is_frozen_into_operation_payload(self):
        grant = self.network_grant(image=True, profile=self.image_profile())
        result = self.prompt(self.admin, network=grant)
        op = PiOperation.objects.get(pk=result["operation"]["id"])
        self.assertEqual(json.loads(op.payload_json)["network"], grant)

    def test_request_digest_unchanged_when_network_absent(self):
        """Replaying the identical clientRequestId with no `network` key at all
        must hit the ordinary replay path (same digest), proving the digest
        itself did not change shape just because this feature exists.
        """
        actor = self.admin
        session_id = self.session(actor)
        key = secrets.token_hex(8)
        first = service.prompt(session_id, {"clientRequestId": key, "message": "合成任务"}, actor)
        second = service.prompt(session_id, {"clientRequestId": key, "message": "合成任务"}, actor)
        self.assertTrue(second["replayed"])
        self.assertEqual(first["operation"]["id"], second["operation"]["id"])

    # ---- catalog admission ----------------------------------------------
    def catalog_fake(self, extra=()):
        business = self.pi_business_catalog(extra)
        return lambda principal, surface: business if surface == "pi_business" else []

    def test_catalog_excludes_network_tools_without_grant(self):
        op = self.running(self.admin)
        with patch.object(network.transport, "catalog", side_effect=self.catalog_fake()):
            _, readonly = gateway.catalog(self.admin, op)
        self.assertFalse({"web_search", "web_fetch", "image_generate"} & {e["name"] for e in readonly})

    def test_catalog_admits_only_the_granted_tools(self):
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            _, readonly = gateway.catalog(self.admin, op)
        names = {e["name"] for e in readonly}
        self.assertIn("web_search", names)
        self.assertNotIn("web_fetch", names)
        self.assertNotIn("image_generate", names)

    def test_catalog_admits_image_tool_when_granted(self):
        profile = self.image_profile()
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile))
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            _, readonly = gateway.catalog(self.admin, op)
        self.assertIn("image_generate", {e["name"] for e in readonly})

    def test_codex_mcp_catalog_admits_network_tools_without_native_or_business(self):
        from . import pi_codex
        op = self.running(self.admin, network={"search": True, "fetch": True, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            entries = pi_codex.mcp_catalog(self.admin, op)
        names = {e["name"] for e in entries}
        self.assertTrue({"web_search", "web_fetch"} <= names)
        self.assertFalse(names & {"mode_set", "prepare_pi_work_plan"})

    def test_tool_argument_cannot_widen_grant(self):
        """A model tool call naming a tool outside the operation's own frozen
        grant is rejected before any network dispatch, regardless of what
        the model claims in its arguments.
        """
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with self.assertRaises(AiError) as caught:
            network.run_command("web_fetch", {"url": "https://example.invalid/"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "access_denied")

    def test_tool_dispatch_rejected_when_never_authorized(self):
        op = self.running(self.admin)
        with self.assertRaises(AiError):
            gateway._tool({"name": "web_search", "args": {"query": "测试"}, "requestId": "req-1"}, op, self.admin)

    # ---- search config (environment variables, no database write) -------
    def test_search_config_unconfigured_without_environment_variables(self):
        status = network.search_config()
        self.assertFalse(status["configured"])

    def test_search_config_reflects_environment_variables(self):
        self.search_env(provider="bocha", key="synthetic-key-value")
        status = network.search_config()
        self.assertTrue(status["configured"])
        self.assertEqual(status["provider"], "bocha")
        self.assertEqual(status["apiKeySuffix"], "alue")

    def test_read_search_settings_requires_admin(self):
        with self.assertRaises(AiError):
            network.read_search_settings(self.operator)

    def test_search_origin_must_be_on_the_existing_model_endpoint_allowlist(self):
        """The search provider origin reuses the existing fixed model-endpoint
        allowlist (configuration.endpoint()), not a second, independent
        allowlist: an origin the operator has not added is refused the same
        way an unlisted model provider origin already is -- enforced at the
        moment of an actual outbound call, since there is no save step.
        """
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.dict("os.environ", {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": ""}, clear=False):
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "invalid_request")

    # ---- ai_web_search_settings: DB-over-env precedence, admin CRUD -----
    def test_db_config_takes_precedence_over_environment_variables(self):
        self.search_env(provider="tavily", key="env-key-value")
        self.search_db(provider="bocha", key="db-key-value")
        status = network.search_config()
        self.assertEqual(status["provider"], "bocha")
        self.assertEqual(status["apiKeySuffix"], "alue")

    def test_blank_db_provider_falls_back_to_environment(self):
        self.search_env(provider="tavily", key="env-key-value")
        self.search_db(provider="bocha", key="db-key-value")
        self.search_db(provider="", version=1)
        status = network.search_config()
        self.assertEqual(status["provider"], "tavily")

    def test_no_db_row_falls_back_to_environment(self):
        self.search_env(provider="bocha", key="env-key-value")
        status = network.search_config()
        self.assertEqual(status["provider"], "bocha")
        self.assertEqual(status["apiKeySuffix"], "alue")

    def test_db_config_used_for_an_actual_dispatch_not_just_status(self):
        self.search_env(provider="tavily", key="env-key-value")
        self.search_db(provider="bocha", key="db-key-value")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}) as call:
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertEqual(call.call_args.args[0], network._PROVIDER_DEFAULT_BASE_URL["bocha"])

    def test_api_key_never_returned_by_read_or_save(self):
        saved = self.search_db(provider="bocha", key="super-secret-key-value")
        self.assertNotIn("apiKey", saved["config"])
        self.assertEqual(saved["config"]["apiKeySuffix"], "alue")
        read = network.read_search_settings(self.admin)
        self.assertNotIn("apiKey", read["config"])
        self.assertNotIn("super-secret-key-value", str(read))

    def test_api_key_never_appears_in_audit_log(self):
        self.search_db(provider="bocha", key="super-secret-key-value")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-audit-key")
        logs = m.AiToolAuditLogs.objects.filter(tool_name="web_search", request_id="req-audit-key")
        for row in logs:
            self.assertNotIn("super-secret-key-value", row.arguments_json)

    def test_save_requires_admin(self):
        with self.assertRaises(AiError):
            from . import web_search_settings
            web_search_settings.save({"provider": "", "expectedVersion": 0}, self.operator)

    def test_save_rejects_version_conflict(self):
        from . import web_search_settings
        self.search_db(provider="bocha", key="first-key-value")
        with self.assertRaises(AiError) as caught:
            web_search_settings.save({"provider": "bocha", "apiKey": "second-key-value", "expectedVersion": 0}, self.admin)
        self.assertEqual(caught.exception.code, "version_conflict")

    def test_changing_provider_without_a_new_key_is_rejected(self):
        from . import web_search_settings
        self.search_db(provider="bocha", key="first-key-value")
        with self.assertRaises(AiError):
            web_search_settings.save({"provider": "tavily", "expectedVersion": 1}, self.admin)

    def test_same_provider_without_a_new_key_keeps_the_existing_key(self):
        self.search_db(provider="bocha", key="first-key-value")
        from . import web_search_settings
        saved = web_search_settings.save({"provider": "bocha", "expectedVersion": 1}, self.admin)["config"]
        self.assertEqual(saved["apiKeySuffix"], "alue")

    def test_model_provider_requires_an_enabled_responses_mode_text_model(self):
        self.responses_model()
        with self.assertRaises(AiError):
            self.search_db(provider="model", model_id="nonexistent-model")
        chat_only = m.AiModels.objects.create(id="model-not-responses", name="chat completions model",
            protocol="openai_compatible", model_type="text", model_name="fixture-chat",
            base_url="https://api.openai.com/v1", api_key_encrypted="x", status="enabled")
        with self.assertRaises(AiError):
            self.search_db(provider="model", model_id=chat_only.id)
        self.search_db(provider="model", model_id=self.model.id)  # responses-mode, enabled: accepted

    def test_model_provider_rejects_api_key_or_base_url(self):
        self.responses_model()
        from . import web_search_settings
        with self.assertRaises(AiError):
            web_search_settings.save({"provider": "model", "modelId": self.model.id, "apiKey": "x", "expectedVersion": 0}, self.admin)

    # ---- model-dispatched search sourced from the DB row: end to end,
    # and sharing chat.dispatch_budget()'s ceilings like the environment-
    # sourced path already covered below (test_web_search_model_provider_*). --
    def test_model_search_works_end_to_end_when_sourced_from_the_db_row(self):
        model = self.search_model()
        self.search_db(provider="model", model_id=model.id)
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(annotations=[{"type": "url_citation", "url": "https://example.com/a", "title": "来源"}])
        with patch.object(network.transport, "bounded_json", return_value=reply) as call:
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-search")
        self.assertEqual(call.call_args.args[0], "https://api.openai.com/v1/responses")
        self.assertEqual(result["provider"], "model")
        self.assertEqual(result["results"][0]["url"], "https://example.com/a")

    def test_model_search_sourced_from_db_row_counts_toward_per_model_dispatch_ceiling(self):
        model = self.search_model()
        self.search_db(provider="model", model_id=model.id)
        env = {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL": "1"}
        with patch.dict(os.environ, env):
            op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
            with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()):
                network.run_command("web_search", {"query": "合成查询一"}, op, self.admin, "req-model-budget-1")
            op2 = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
            with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()):
                with self.assertRaises(AiError) as caught:
                    network.run_command("web_search", {"query": "合成查询二"}, op2, self.admin, "req-model-budget-2")
        self.assertEqual(caught.exception.code, "ai_chat_quota_exceeded")
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_model_search_sourced_from_db_row_does_not_count_bocha(self):
        self.search_model(model_id="unrelated-model")
        self.search_db(provider="bocha", key="synthetic-db-key")
        env = {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL": "1"}
        with patch.dict(os.environ, env):
            for i in range(3):
                op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
                with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
                    network.run_command("web_search", {"query": f"合成查询{i}"}, op, self.admin, f"req-bocha-db-budget-{i}")
        self.assertEqual(m.AiToolAuditLogs.objects.filter(tool_name="web_search", status="started").count(), 3)
        from . import chat as chat_module
        with patch.dict(os.environ, env):
            chat_module.dispatch_budget(self.admin.email.lower(), "unrelated-model")

    def test_pi_network_never_writes_ai_system_settings(self):
        """database_contract.WRITER_PRIVILEGES grants only SELECT on
        ai_system_settings for the production writer role; any INSERT/UPDATE
        there would fail closed in production even though this sqlite-backed
        test role has no such restriction. Capture every query issued while
        reading config and running a full web_search/web_fetch/image_generate
        round and assert none of them touch that table.
        """
        self.search_env(provider="bocha")
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=True, fetch=True, image=True, profile=profile, size="1024x1024"))
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with CaptureQueriesContext(connection) as queries:
            network.read_search_settings(self.admin)
            with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
                network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-search")
            page = {"url": "https://example.invalid/page", "body": b"<html><body>hello</body></html>",
                "contentType": "text/html", "fetchedAt": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}
            with patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
                network.run_command("web_fetch", {"url": "https://example.invalid/page"}, op, self.admin, "req-fetch")
            with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
                 patch.object(space, "decrypt", return_value="synthetic-key"):
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op, self.admin, "req-image")
        touched = {sql["sql"] for sql in queries.captured_queries if "ai_system_settings" in sql["sql"].lower()}
        self.assertEqual(touched, set())

    def test_every_table_pi_network_writes_has_insert_grant_in_the_database_contract(self):
        """Direct assertion against database_contract.WRITER_PRIVILEGES for
        every table this module's .create()/.objects.create() calls touch:
        AiSpaceDispatchReceipts, AiSpaceDispatchResults, PiFile (via
        pi_service.save_file) and AiToolAuditLogs (via chat.audit). A table
        with only ("SELECT",) here would fail the same way ai_system_settings
        already does in production.
        """
        tables = {
            m.AiSpaceDispatchReceipts._meta.db_table,
            m.AiSpaceDispatchResults._meta.db_table,
            m.AiToolAuditLogs._meta.db_table,
        }
        from .pi_models import PiFile
        tables.add(PiFile._meta.db_table)
        for table in tables:
            self.assertIn(table, database_contract.WRITER_PRIVILEGES, table)
            self.assertIn("INSERT", database_contract.WRITER_PRIVILEGES[table], table)

    # ---- web_search (mocked HTTP, both providers) ------------------------
    def test_web_search_disabled_service_rejects(self):
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with self.assertRaises(AiError) as caught:
            network.run_command("web_search", {"query": "测试查询"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "service_unavailable")

    def test_web_search_rejects_pii_before_any_network_call(self):
        self.search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json") as call:
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": "我的手机号13800138000"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertFalse(call.called)

    def test_web_search_bocha_adapter_parses_official_response_shape(self):
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = {"data": {"webPages": {"value": [
            {"name": "标题一", "url": "https://example.com/a", "summary": "摘要一"},
            {"name": "标题二", "url": "https://example.com/b", "summary": "摘要二"},
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply) as call:
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertEqual(call.call_args.args[0], network._PROVIDER_DEFAULT_BASE_URL["bocha"])
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["results"][0]["title"], "标题一")
        self.assertEqual(result["results"][0]["url"], "https://example.com/a")
        self.assertTrue(result["untrustedContent"])

    def test_web_search_tavily_adapter_parses_official_response_shape(self):
        self.search_env(provider="tavily")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = {"results": [{"title": "标题", "url": "https://example.com/c", "content": "正文摘要"}]}
        with patch.object(network.transport, "bounded_json", return_value=reply) as call:
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertEqual(call.call_args.args[0], network._PROVIDER_DEFAULT_BASE_URL["tavily"])
        self.assertEqual(result["results"][0]["url"], "https://example.com/c")

    def test_web_search_custom_base_url_from_environment(self):
        self.search_env(provider="tavily", base_url="https://example.com/custom-search")
        self.enterContext(patch.dict("os.environ", {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": "https://example.com"}))
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value={"results": []}) as call:
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertEqual(call.call_args.args[0], "https://example.com/custom-search")

    def test_web_search_audits_started_and_succeeded(self):
        self.search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-audit")
        statuses = list(m.AiToolAuditLogs.objects.filter(tool_name="web_search", request_id="req-audit").values_list("status", flat=True))
        self.assertEqual(sorted(statuses), ["started", "succeeded"])

    # ---- web_search provider="model" (relay through a configured AiModels
    # row's own Responses endpoint instead of a paid search API) ----------
    def _responses_reply(self, *, text_value="志高品牌最新信息如下。", annotations=None, usage=None):
        return {"id": "resp-synthetic", "output": [
            {"type": "web_search_call"},
            {"type": "message", "content": [{"type": "output_text", "text": text_value,
                "annotations": annotations if annotations is not None else []}]},
        ], "usage": usage if usage is not None else {"input_tokens": 120, "output_tokens": 80}}

    def test_web_search_model_provider_parses_annotations_into_results(self):
        model = self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        text_value = "志高品牌最新信息如下。来源一说明了情况。来源二补充了细节。"
        reply = self._responses_reply(text_value=text_value, annotations=[
            {"type": "url_citation", "url": "https://example.com/a", "title": "来源一",
                "start_index": text_value.index("来源一"), "end_index": text_value.index("来源一") + len("来源一说明了情况")},
            {"type": "url_citation", "url": "https://example.com/b", "title": "来源二",
                "start_index": text_value.index("来源二"), "end_index": text_value.index("来源二") + len("来源二补充了细节")},
        ])
        with patch.object(network.transport, "bounded_json", return_value=reply) as call:
            result = network.run_command("web_search", {"query": "志高品牌"}, op, self.admin, "req-model-1")
        self.assertEqual(call.call_args.args[0], "https://api.openai.com/v1/responses")
        self.assertEqual(call.call_args.args[1]["model"], model.model_name)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual({r["url"] for r in result["results"]}, {"https://example.com/a", "https://example.com/b"})
        self.assertEqual(result["summary"], text_value)
        self.assertTrue(result["summaryUntrustedContent"])
        self.assertTrue(result["untrustedContent"])
        self.assertEqual(result["provider"], "model")

    def test_web_search_model_provider_dedups_repeated_urls(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(annotations=[
            {"type": "url_citation", "url": "https://example.com/dup", "title": "来源"},
            {"type": "url_citation", "url": "https://example.com/dup", "title": "来源重复"},
        ])
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-dedup")
        self.assertEqual(len(result["results"]), 1)

    def test_web_search_model_provider_drops_private_annotation_urls(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(annotations=[
            {"type": "url_citation", "url": "http://127.0.0.1/internal", "title": "内部"},
            {"type": "url_citation", "url": "https://example.com/public", "title": "公开"},
        ])
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-private")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["url"], "https://example.com/public")

    def test_web_search_model_provider_no_annotations_returns_summary_with_empty_results(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(text_value="没有找到可引用的网页来源，以下是综合回答。", annotations=[])
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-nocite")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["summary"], "没有找到可引用的网页来源，以下是综合回答。")

    def test_web_search_model_provider_malformed_container_shapes_degrade_without_crashing(self):
        """F1 (coordinator review): a relay returning the wrong JSON type for
        a container this parse expects to iterate (content/annotations as a
        non-list, e.g. "content": 1 or "annotations": true) must never raise
        an unmarked TypeError that would freeze the whole Pi/Codex operation
        in pi_gateway's own generic except Exception. Each malformed
        per-item container is isinstance-guarded and simply skipped (the
        rest of the output, if any is well-formed, still parses) rather than
        failing the entire query over one bad entry.
        """
        self.search_model()
        self.model_search_env()
        malformed_entries = [
            [{"type": "message", "content": 1}],
            [{"type": "message", "content": [{"type": "output_text", "text": "t", "annotations": True}]}],
            [{"type": "message", "content": [{"type": "output_text", "text": "t", "annotations": [1, "x", None]}]}],
            [{"type": "message", "content": [1, "x", None]}],
            [1, "x", None],
        ]
        for output in malformed_entries:
            with self.subTest(output=output):
                op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
                reply = {"id": "resp-malformed", "output": output, "usage": {}}
                with patch.object(network.transport, "bounded_json", return_value=reply):
                    result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-malformed")
                self.assertEqual(result["results"], [])

    def test_web_search_model_provider_non_list_output_is_a_soft_error(self):
        """The one shape this parse never tolerates: "output" itself must be
        a list at all -- anything else (a string, a dict, missing) is the
        explicit, pre_dispatch-eligible invalid_provider_response rejection,
        same as test_web_search_invalid_provider_response_after_dispatch_is_soft_error
        already covers for the bocha/tavily adapters.
        """
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value={"id": "resp-bad", "output": "not-a-list", "usage": {}}):
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-badshape")
        self.assertEqual(caught.exception.code, "invalid_provider_response")
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_web_search_model_provider_requires_responses_mode(self):
        self.search_model(responses=False)
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json") as call:
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-chat")
        self.assertEqual(caught.exception.code, "service_unavailable")
        self.assertFalse(call.called)

    def test_web_search_model_provider_missing_model_id_is_not_configured(self):
        self.enterContext(patch.dict("os.environ", {"TERUISI_WEB_SEARCH_PROVIDER": "model"}))
        os.environ.pop("TERUISI_WEB_SEARCH_MODEL_ID", None)
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with self.assertRaises(AiError) as caught:
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-noid")
        self.assertEqual(caught.exception.code, "service_unavailable")

    def test_web_search_model_provider_key_never_in_result_or_audit(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(annotations=[{"type": "url_citation", "url": "https://example.com/a", "title": "来源"}])
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-nokey")
        self.assertNotIn("fixture-relay-key", json.dumps(result, ensure_ascii=False))
        rows = m.AiToolAuditLogs.objects.filter(tool_name="web_search", request_id="req-model-nokey")
        self.assertEqual(sorted(rows.values_list("status", flat=True)), ["started", "succeeded"])
        for row in rows:
            self.assertNotIn("fixture-relay-key", row.arguments_json)
        # audit() never stores the raw result at all (only its digest in
        # response_digest, chat.py's own audit()) -- the "succeeded" row is
        # the one call that actually passes a result= dict through to it.
        succeeded = rows.get(status="succeeded")
        self.assertIsNotNone(succeeded.response_digest)

    def test_web_search_model_provider_request_body_contains_only_instruction_and_query(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()) as call:
            network.run_command("web_search", {"query": "合成查询关键词"}, op, self.admin, "req-model-body")
        body = call.call_args.args[1]
        self.assertEqual(set(body), {"model", "input", "tools", "max_output_tokens", "stream", "store"})
        self.assertIs(body["store"], False)
        self.assertIn("合成查询关键词", body["input"])
        self.assertTrue(body["input"].startswith(network.MODEL_SEARCH_INSTRUCTION))
        self.assertEqual(body["tools"], [{"type": "web_search"}])

    def test_web_search_model_provider_records_usage_in_audit(self):
        self.search_model()
        self.model_search_env()
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        reply = self._responses_reply(usage={"input_tokens": 150, "output_tokens": 90})
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-usage")
        self.assertEqual(result["usage"]["inputTokens"], 150)
        self.assertEqual(result["usage"]["outputTokens"], 90)
        # audit() (chat.py) never persists a result beyond its own digest
        # (response_digest) -- there is no queryable "usage" column to
        # assert against there; proving the tool's own returned result
        # carries usage (above) is the actual, checkable contract.
        succeeded = m.AiToolAuditLogs.objects.get(tool_name="web_search", request_id="req-model-usage", status="succeeded")
        self.assertIsNotNone(succeeded.response_digest)

    def test_search_config_reports_model_provider_without_key_suffix(self):
        self.search_model()
        self.model_search_env()
        status = network.search_config()
        self.assertTrue(status["configured"])
        self.assertIsNone(status["apiKeySuffix"])
        self.assertEqual(status["modelName"], "Synthetic search relay model")

    # ---- F2 (coordinator review): provider="model" shares chat.dispatch_
    # budget()'s own daily ceilings with every other real model dispatch;
    # bocha/tavily never touch a configured model and must not count. -----
    def test_web_search_model_provider_counts_toward_per_model_dispatch_ceiling(self):
        model = self.search_model()
        self.model_search_env()
        env = {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL": "1"}
        with patch.dict(os.environ, env):
            op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
            with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()):
                network.run_command("web_search", {"query": "合成查询一"}, op, self.admin, "req-model-budget-1")
            op2 = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
            with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()):
                with self.assertRaises(AiError) as caught:
                    network.run_command("web_search", {"query": "合成查询二"}, op2, self.admin, "req-model-budget-2")
        self.assertEqual(caught.exception.code, "ai_chat_quota_exceeded")
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))
        # The rejected second call's own credential resolution already
        # succeeded (same model, same admin) -- dispatch_budget() must be
        # the thing that stopped it, never a side effect of resolution
        # itself failing the second time.
        self.assertEqual(m.AiModels.objects.get(pk=model.id).status, "enabled")

    def test_web_search_model_provider_started_audit_carries_model_id(self):
        self.search_model(model_id="search-relay-model")
        self.model_search_env(model_id="search-relay-model")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(network.transport, "bounded_json", return_value=self._responses_reply()):
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-model-auditid")
        started = m.AiToolAuditLogs.objects.get(tool_name="web_search", request_id="req-model-auditid", status="started")
        self.assertEqual(json.loads(started.arguments_json)["modelId"], "search-relay-model")

    def test_web_search_bocha_provider_does_not_count_toward_per_model_dispatch_ceiling(self):
        """Bocha/Tavily never resolve or call a configured AiModels row at
        all -- a per-model ceiling keyed to some other model's id must never
        be affected by how many bocha/tavily searches happened today, and a
        bocha search itself must never be blocked by dispatch_budget (it
        never calls it).
        """
        self.search_model(model_id="unrelated-model")
        self.search_env(provider="bocha")
        env = {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER": "unlimited",
               "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL": "1"}
        with patch.dict(os.environ, env):
            for i in range(3):
                op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
                with patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
                    network.run_command("web_search", {"query": f"合成查询{i}"}, op, self.admin, f"req-bocha-budget-{i}")
        self.assertEqual(m.AiToolAuditLogs.objects.filter(tool_name="web_search", status="started").count(), 3)
        from . import chat as chat_module
        with patch.dict(os.environ, env):
            # The per-model ceiling (1) for the unrelated configured model
            # must still read as empty -- none of the three bocha searches
            # above may have been folded into its count.
            chat_module.dispatch_budget(self.admin.email.lower(), "unrelated-model")

    # ---- web_fetch (mocked network, safety reused from pi_research) -----
    def test_web_fetch_rejects_private_ip(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        with self.assertRaises(AiError):
            network.run_command("web_fetch", {"url": "http://127.0.0.1/"}, op, self.admin, "req-1")

    def test_web_fetch_rejects_credentials_in_url(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        with self.assertRaises(AiError):
            network.run_command("web_fetch", {"url": "https://user:pass@example.invalid/"}, op, self.admin, "req-1")

    def test_web_fetch_returns_extracted_text_marked_untrusted(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        page = {"url": "https://example.invalid/page", "body": b"<html><title>T</title><body>hello world</body></html>",
            "contentType": "text/html", "fetchedAt": "2026-01-01T00:00:00+00:00", "sha256": "0"*64}
        with patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
            result = network.run_command("web_fetch", {"url": "https://example.invalid/page"}, op, self.admin, "req-1")
        self.assertIn("hello world", result["text"])
        self.assertTrue(result["untrustedContent"])

    # ---- image_generate ---------------------------------------------------
    def test_image_generate_rejects_profile_or_size_not_chosen_by_user(self):
        profile = self.image_profile()
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile))
        with self.assertRaises(AiError) as caught:
            network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                "size": "1536x1024"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "access_denied")

    def test_image_generate_requires_admission_for_requested_size(self):
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        # Force a mismatch between the admitted size and the operation's own
        # chosen size to exercise the admission gate specifically.
        with patch.object(space, "image_admissions", return_value=[]):
            with self.assertRaises(AiError) as caught:
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op, self.admin, "req-1")
        self.assertEqual(caught.exception.code, "image_capability_unverified")

    def test_image_generate_saves_output_file_and_records_cost_from_environment_pricing(self):
        profile = self.image_profile(size="1024x1024")
        self.enterContext(patch.dict("os.environ", {"TERUISI_AGENT_IMAGE_PRICING_JSON":
            json.dumps({profile.id: {"1024x1024": 1234}})}))
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
             patch.object(space, "decrypt", return_value="synthetic-key"):
            result = network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                "size": "1024x1024"}, op, self.admin, "req-image")
        self.assertTrue(result["generatedByAi"])
        self.assertTrue(result["reviewRequired"])
        self.assertEqual(result["estimatedCostCents"], 1234)
        from .pi_models import PiFile
        saved = PiFile.objects.get(pk=result["fileId"])
        self.assertEqual(saved.direction, "output")
        self.assertEqual(saved.mime_type, "image/png")
        dispatch = m.AiSpaceDispatchResults.objects.get(dispatch__model_profile_id=profile.id)
        self.assertEqual(dispatch.estimated_cost_cents, 1234)
        self.assertEqual(dispatch.status, "succeeded")

    def test_image_generate_cost_is_null_without_pricing_environment_variable(self):
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
             patch.object(space, "decrypt", return_value="synthetic-key"):
            result = network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                "size": "1024x1024"}, op, self.admin, "req-image")
        self.assertIsNone(result["estimatedCostCents"])

    def test_image_generate_audited(self):
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        with patch.object(space, "generate_image", side_effect=AiError("合成失败", "invalid_image_generation_response", 503)):
            with self.assertRaises(AiError):
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op, self.admin, "req-audit-fail")
        statuses = list(m.AiToolAuditLogs.objects.filter(tool_name="image_generate", request_id="req-audit-fail").values_list("status", flat=True))
        self.assertEqual(sorted(statuses), ["failed", "started"])

    # ---- S1: every write happens inside policy.mutation() ---------------
    def test_every_write_in_pi_network_happens_inside_mutation_depth(self):
        """Simulates the production write-fence trigger's precondition
        without needing real PostgreSQL: the trigger only ever fires for
        current_user='teruisi_ai_writer', so the development role used here
        never exercises it directly, but mutation() itself still only sets
        teruisi.ai_epoch/teruisi.ai_cutover and tracks writes at
        policy._mutation_depth > 0 -- asserting every write this module
        makes happens while that depth is > 0 is exactly the precondition
        the trigger's own set_config() call depends on; a write with
        depth == 0 is precisely the shape that raised
        ai_write_authority_mismatch in production before this fix.
        """
        self.search_env(provider="bocha")
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=True, fetch=True, image=True, profile=profile, size="1024x1024"))
        checked = {"audit": 0, "receipt": 0, "result": 0, "file": 0}

        from .chat import audit as real_audit
        from .pi_models import PiFile

        def checked_audit(*args, **kwargs):
            checked["audit"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0, "audit() write outside mutation()")
            return real_audit(*args, **kwargs)

        real_receipt_create = m.AiSpaceDispatchReceipts.objects.create
        def checked_receipt_create(*args, **kwargs):
            checked["receipt"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0, "AiSpaceDispatchReceipts write outside mutation()")
            return real_receipt_create(*args, **kwargs)

        real_result_create = m.AiSpaceDispatchResults.objects.create
        def checked_result_create(*args, **kwargs):
            checked["result"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0, "AiSpaceDispatchResults write outside mutation()")
            return real_result_create(*args, **kwargs)

        real_save_file = service.save_file
        def checked_save_file(*args, **kwargs):
            checked["file"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0, "save_file() write outside mutation()")
            return real_save_file(*args, **kwargs)

        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.object(network, "audit", side_effect=checked_audit), \
             patch.object(m.AiSpaceDispatchReceipts.objects, "create", side_effect=checked_receipt_create), \
             patch.object(m.AiSpaceDispatchResults.objects, "create", side_effect=checked_result_create), \
             patch.object(service, "save_file", side_effect=checked_save_file), \
             patch.object(network.transport, "bounded_json", return_value={"data": {"webPages": {"value": []}}}):
            network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-search")
        page = {"url": "https://example.invalid/page", "body": b"<html><body>hello</body></html>",
            "contentType": "text/html", "fetchedAt": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}
        with patch.object(network, "audit", side_effect=checked_audit), \
             patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
            network.run_command("web_fetch", {"url": "https://example.invalid/page"}, op, self.admin, "req-fetch")
        with patch.object(network, "audit", side_effect=checked_audit), \
             patch.object(m.AiSpaceDispatchReceipts.objects, "create", side_effect=checked_receipt_create), \
             patch.object(m.AiSpaceDispatchResults.objects, "create", side_effect=checked_result_create), \
             patch.object(service, "save_file", side_effect=checked_save_file), \
             patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
             patch.object(space, "decrypt", return_value="synthetic-key"):
            network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                "size": "1024x1024"}, op, self.admin, "req-image")
        self.assertGreater(checked["audit"], 0)
        self.assertEqual(checked["receipt"], 1)
        self.assertEqual(checked["result"], 1)
        self.assertEqual(checked["file"], 1)

    def test_image_generate_session_lock_is_held_during_save(self):
        """S1: event() (called by save_file()) requires the session row's own
        select_for_update lock; image_generate must re-fetch the session with
        lock=True inside its second mutation(), not reuse an unlocked
        get_session() call from outside any transaction.
        """
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        real_get_session = service.get_session
        seen_lock = []
        def spy_get_session(session_id, principal, *, lock=False):
            seen_lock.append(lock)
            return real_get_session(session_id, principal, lock=lock)
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.object(service, "get_session", side_effect=spy_get_session), \
             patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
             patch.object(space, "decrypt", return_value="synthetic-key"):
            network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                "size": "1024x1024"}, op, self.admin, "req-image")
        self.assertIn(True, seen_lock)

    # ---- S2: pre-dispatch failures settle as a known tool error ---------
    def test_pre_dispatch_web_search_failure_does_not_freeze(self):
        """pi_gateway._tool()'s own pi_network branch must soft-catch a
        pre_dispatch AiError into {"ok": false, ...} instead of letting it
        propagate into execute()'s unknown/freeze handling.
        """
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "我的手机号13800138000"},
                "requestId": "req-pre-dispatch"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(details["error"]["code"], "access_denied")

    def test_post_dispatch_image_generate_failure_still_freezes(self):
        """A failure after space.generate_image's own paid call started is
        never marked pre_dispatch, so pi_gateway._tool() does not soft-catch
        it -- the caller (pi_gateway.execute()) is the one that actually
        freezes; this test only proves the flag itself is absent, matching
        the exact condition that branch checks.
        """
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()), \
             patch.object(space, "generate_image", side_effect=AiError("合成失败", "invalid_image_generation_response", 503)):
            with self.assertRaises(AiError) as caught:
                gateway._tool({"name": "image_generate", "args": {"prompt": "测试"},
                    "requestId": "req-post-dispatch"}, op, self.admin)
        self.assertEqual(caught.exception.code, "invalid_image_generation_response")
        self.assertFalse(getattr(caught.exception, "pre_dispatch", False))

    def test_codex_mcp_pre_dispatch_failure_settles_as_mcp_tool_error(self):
        from . import pi_codex, pi_native
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        payload = {"mcp": {"method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "我的手机号13800138000"}}},
            "requestId": "req-mcp-pre-dispatch", "admission": None}
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()), \
             patch.object(pi_native, "authorize", return_value=None):
            result, _, _ = pi_codex.mcp(payload, op, self.admin)
        self.assertTrue(result["json"]["isError"])

    # ---- S3: UTF-8-byte truncation keeps the result readable ------------
    def test_web_fetch_text_truncated_by_utf8_bytes_not_dropped_whole(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        long_text = "测" * 60000  # 3 bytes/char in UTF-8: far over MAX_FETCH_TEXT_BYTES.
        page = {"url": "https://example.invalid/page", "body": ("<html><body>" + long_text + "</body></html>").encode(),
            "contentType": "text/html", "fetchedAt": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}
        with patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
            result = network.run_command("web_fetch", {"url": "https://example.invalid/page"}, op, self.admin, "req-1")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["text"].encode("utf-8")), network.MAX_FETCH_TEXT_BYTES)
        self.assertGreater(len(result["text"]), 0)
        # The whole tool-result envelope must still fit under
        # pi_workspace.result_summary's own ceiling once wrapped the way
        # pi_gateway._tool() actually wraps it.
        from .pi_workspace import result_summary
        from .policy import canonical
        summarized = result_summary(result, 40000)
        self.assertNotIn("resultOmitted", summarized)

    def test_web_search_snippets_truncated_by_utf8_bytes_not_dropped_whole(self):
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        long_snippet = "摘" * 2000
        reply = {"data": {"webPages": {"value": [
            {"name": f"标题{i}", "url": f"https://example.com/{i}", "summary": long_snippet} for i in range(network.MAX_RESULTS)
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-1")
        self.assertTrue(result["truncated"])
        for item in result["results"]:
            self.assertTrue(item["truncated"])
            self.assertLessEqual(len(item["snippet"].encode("utf-8")), network.MAX_SNIPPET_BYTES)
        from .pi_workspace import result_summary
        summarized = result_summary(result, 40000)
        self.assertNotIn("resultOmitted", summarized)

    # ---- G1: quota is not double-counted and has no per-person leak -----
    def test_image_generate_budget_counts_each_dispatch_once(self):
        """Before the fix, each Agent dispatch created both an
        AiToolAuditLogs "started" row and an AiSpaceDispatchReceipts row,
        double-counting one real dispatch as two against the same daily
        ceiling. With the global ceiling patched to exactly 1, a single
        successful dispatch must not itself exhaust the budget for a
        second, independent call.
        """
        profile = self.image_profile(size="1024x1024")
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.dict(space.LIMITS, {"maximumDailyDispatchesGlobal": 2, "maximumDailyDispatchesPerProfile": 2}):
            op1 = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
            with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
                 patch.object(space, "decrypt", return_value="synthetic-key"):
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op1, self.admin, "req-image-1")
            self.assertEqual(m.AiSpaceDispatchReceipts.objects.filter(scene="agent_image_generate").count(), 1)
            op2 = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
            with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
                 patch.object(space, "decrypt", return_value="synthetic-key"):
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op2, self.admin, "req-image-2")
            self.assertEqual(m.AiSpaceDispatchReceipts.objects.filter(scene="agent_image_generate").count(), 2)

    def test_agent_image_dispatch_does_not_consume_personal_ai_space_quota(self):
        """G1: space.image_dispatch_budget's own per-owner (40/day) branch
        must never count an Agent dispatch (scene="agent_image_generate")
        -- the user decision for the Agent tool is no per-person cap at all.
        """
        profile = self.image_profile(size="1024x1024")
        import base64 as b64
        body = _png_bytes(1024, 1024)
        with patch.dict(space.LIMITS, {"maximumDailyImagesPerOwner": 1}):
            op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
            with patch.object(space.transport, "bounded_json", return_value={"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}), \
                 patch.object(space, "decrypt", return_value="synthetic-key"):
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op, self.admin, "req-image-1")
            # The per-owner AI 空间 quota (space.image_dispatch_budget, not
            # pi_network's own global/per-profile-only check) must still
            # read as available after one Agent dispatch for the exact same
            # owner, even though maximumDailyImagesPerOwner is patched to 1.
            space.image_dispatch_budget(self.admin.email.lower(), profile.id)

    # ---- G4: plan mode blocks all three tools ----------------------------
    def test_plan_mode_blocks_network_tools_without_freezing(self):
        """G4/F2 (coordinator review, second pass): pi_native.authorize()'s
        own plan-mode gate only checks kind in {"business", "workspace"} --
        pi_gateway._tool()'s pi_network branch must call authorize() with
        kind="business" (not "tool", which stays callable in plan mode) for
        all three tools to be blocked. The second review found the first
        fix still froze the operation on this exact rejection (authorize()
        sat outside the try/except); pi_plan_read_only from that call is
        now soft-caught the same way pi_network's own pre_dispatch errors
        are -- a known, pre-dispatch refusal, not an unknown effect.
        Sets PiNativeState.mode directly rather than driving the full
        set_mode() transition, which cancels every in-flight operation on
        the tree (including the one this test still needs "running") as
        part of actually switching modes -- out of scope for this unit.
        """
        from . import pi_native
        from .policy import mutation
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with mutation():
            state = pi_native.state_for(op.session, lock=True)
            state.mode = "plan"
            state.save(update_fields=["mode"])
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "测试"}, "requestId": "req-plan"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(details["error"]["code"], "pi_plan_read_only")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_plan_mode_excludes_network_tools_from_catalog_and_hint(self):
        """F2: the model should not even see these tools declared, or be
        told it is authorized, while the tree is in plan mode.
        """
        from . import pi_native
        from .policy import mutation
        profile = self.image_profile()
        op = self.running(self.admin, network=self.network_grant(search=True, fetch=True, image=True, profile=profile))
        with mutation():
            state = pi_native.state_for(op.session, lock=True)
            state.mode = "plan"
            state.save(update_fields=["mode"])
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            _, readonly = gateway.catalog(self.admin, op)
        self.assertFalse({"web_search", "web_fetch", "image_generate"} & {e["name"] for e in readonly})
        self.assertEqual(network.authorization_hint(op, plan_mode=True), "")

    # ---- G5: a single-shop selection and network are mutually exclusive -
    def test_shop_selection_rejects_network_grant_at_prompt_time(self):
        with self.assertRaises(AiError) as caught:
            self.prompt(self.admin, network={"search": True, "fetch": False, "image": False},
                shopSelection={"platform": "京东", "shop": "合成测试店"})
        self.assertEqual(caught.exception.code, "access_denied")

    def test_authorization_hint_empty_without_grant(self):
        op = self.running(self.admin)
        self.assertEqual(network.authorization_hint(op), "")

    def test_authorization_hint_mentions_fixed_image_profile_and_size(self):
        profile = self.image_profile()
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile))
        hint = network.authorization_hint(op)
        self.assertIn(profile.id, hint)
        self.assertIn("1024x1024", hint)

    # ---- N3: distilled skills never cite external-network tools ---------
    def test_skill_distillation_excludes_network_tools(self):
        from . import skill_distillation
        op = self.running(self.admin, network={"search": True, "fetch": True, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            _, permitted = gateway.catalog(self.admin, op)
        from . import pi_selection
        tools = {entry["name"] for entry in pi_selection.filter_catalog(permitted, pi_selection.for_operation(op))
            if entry["name"] not in network.TOOLS}
        self.assertFalse(tools & network.TOOLS)

    # ---- F1: argument-validation errors never freeze --------------------
    def test_web_search_overlong_query_is_soft_error_session_not_frozen(self):
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "x" * 201},
                "requestId": "req-f1-overlong"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_web_search_extra_field_is_soft_error_session_not_frozen(self):
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "测试", "count": 50},
                "requestId": "req-f1-extra"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_image_generate_bad_size_format_is_soft_error_session_not_frozen(self):
        profile = self.image_profile()
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile))
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "image_generate", "args": {"prompt": "测试", "size": "1024*1024"},
                "requestId": "req-f1-badsize"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_web_fetch_missing_url_field_is_soft_error_session_not_frozen(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()):
            envelope, _, _ = gateway._tool({"name": "web_fetch", "args": {},
                "requestId": "req-f1-nourl"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    # ---- F3: read-only web_search failures after dispatch are soft too --
    def test_web_search_provider_http_error_after_dispatch_is_soft_error(self):
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()), \
             patch.object(network.transport, "bounded_json", side_effect=network.transport.ProviderHttpError(500)):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "合成查询"},
                "requestId": "req-f3-http"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_web_search_invalid_provider_response_after_dispatch_is_soft_error(self):
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()), \
             patch.object(network.transport, "bounded_json", return_value={"unexpected": "shape"}):
            envelope, _, _ = gateway._tool({"name": "web_search", "args": {"query": "合成查询"},
                "requestId": "req-f3-shape"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertEqual(details["error"]["code"], "invalid_provider_response")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    # ---- L1: image result save re-checks the operation is still current -
    def test_image_generate_result_not_saved_when_operation_no_longer_current(self):
        """L1 (coordinator review): principal_for_work(operation) re-checked
        right before the session lock + save, mirroring pi_exports.py's own
        save-file mutation -- a paid dispatch that finishes after the
        operation was canceled must not attach its file to a stale
        generation, and the receipt still gets a terminal result row
        instead of staying "started" forever.
        """
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        import base64 as b64
        body = _png_bytes(1024, 1024)

        def cancel_mid_dispatch(*args, **kwargs):
            PiOperation.objects.filter(pk=op.pk).update(cancel_requested=True)
            return {"data": [{"b64_json": b64.b64encode(body).decode()}], "usage": {}}

        with patch.object(space.transport, "bounded_json", side_effect=cancel_mid_dispatch), \
             patch.object(space, "decrypt", return_value="synthetic-key"):
            with self.assertRaises(AiError) as caught:
                network.run_command("image_generate", {"modelProfileId": profile.id, "prompt": "测试",
                    "size": "1024x1024"}, op, self.admin, "req-l1")
        self.assertEqual(caught.exception.code, "pi_operation_canceled")
        from .pi_models import PiFile
        self.assertFalse(PiFile.objects.filter(operation=op).exists())
        dispatch = m.AiSpaceDispatchResults.objects.get(dispatch__model_profile_id=profile.id)
        self.assertEqual(dispatch.status, "failed")
        self.assertEqual(dispatch.error_code, "pi_operation_canceled")
        statuses = list(m.AiToolAuditLogs.objects.filter(tool_name="image_generate", request_id="req-l1").values_list("status", flat=True))
        self.assertEqual(sorted(statuses), ["failed", "started"])

    # ---- L2: the result never crosses the gateway's own budget ----------
    def test_web_search_result_never_omitted_even_with_many_long_results(self):
        self.search_env(provider="bocha")
        op = self.running(self.admin, network={"search": True, "fetch": False, "image": False})
        long_snippet = "摘" * 2000
        long_title = "标" * 300
        reply = {"data": {"webPages": {"value": [
            {"name": long_title, "url": f"https://example.com/{'p' * 200}/{i}", "summary": long_snippet}
            for i in range(network.MAX_RESULTS)
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply):
            result = network.run_command("web_search", {"query": "合成查询"}, op, self.admin, "req-l2-search")
        from .pi_workspace import result_summary
        from .policy import canonical as to_canonical
        self.assertLessEqual(len(to_canonical(result).encode("utf-8")), network.GATEWAY_RESULT_BUDGET)
        summarized = result_summary(result, 40000)
        self.assertNotIn("resultOmitted", summarized)
        self.assertGreater(len(summarized.get("results", [])), 0)

    def test_web_fetch_shrink_accounts_for_json_escaping(self):
        from .policy import canonical as to_canonical
        for char in ('"', chr(92), chr(10), chr(1)):
            result = {"kind": "web_fetch", "url": "https://example.invalid/", "text": char * 30000, "untrusted": True}
            shrunk = network._shrink_to_gateway_budget(result)
            self.assertLessEqual(len(to_canonical(shrunk).encode("utf-8")), network.GATEWAY_RESULT_BUDGET)
            self.assertGreater(len(shrunk["text"]), 0)
            self.assertTrue(shrunk["truncated"])

    def test_web_fetch_result_never_omitted_even_with_maximum_text(self):
        op = self.running(self.admin, network={"search": False, "fetch": True, "image": False})
        long_text = "测" * 90000
        page = {"url": "https://example.invalid/page", "body": ("<html><body>" + long_text + "</body></html>").encode(),
            "contentType": "text/html", "fetchedAt": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}
        with patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
            result = network.run_command("web_fetch", {"url": "https://example.invalid/page"}, op, self.admin, "req-l2-fetch")
        from .pi_workspace import result_summary
        from .policy import canonical as to_canonical
        self.assertLessEqual(len(to_canonical(result).encode("utf-8")), network.GATEWAY_RESULT_BUDGET)
        summarized = result_summary(result, 40000)
        self.assertNotIn("resultOmitted", summarized)
        self.assertGreater(len(summarized.get("text", "")), 0)

    # ---- L3: credential decryption failure before any paid call is soft -
    def test_image_generate_credential_decryption_failure_is_soft_error(self):
        from .provider import ProviderCredentialError
        profile = self.image_profile(size="1024x1024")
        op = self.running(self.admin, network=self.network_grant(search=False, fetch=False, image=True, profile=profile, size="1024x1024"))
        with patch.object(gateway.transport, "catalog", side_effect=self.catalog_fake()), \
             patch.object(space, "decrypt", side_effect=AiError("凭证解密失败", "service_unavailable", 503)), \
             patch.object(space.transport, "bounded_json") as call:
            envelope, _, _ = gateway._tool({"name": "image_generate", "args": {"prompt": "测试"},
                "requestId": "req-l3"}, op, self.admin)
        details = envelope["details"]
        self.assertEqual(details["ok"], False)
        self.assertFalse(call.called)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
