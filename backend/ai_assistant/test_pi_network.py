"""Admin-gated external-network tools: authorization gating (prompt()/catalog()/
dispatch), environment-variable-backed search provider config (no write to
ai_system_settings -- the production writer role has no INSERT/UPDATE grant
there, database_contract.py), web_fetch safety reuse, mocked search adapters,
image_generate cost/file recording, audit, and prompt-digest stability when
network is absent. No real outbound network calls anywhere in this module.
"""
import json
import secrets
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import database_contract, models as m, pi_gateway as gateway, pi_network as network, pi_service as service, pi_worker as worker, space
from . import tests as domain
from .pi_models import PiOperation
from .policy import AiError
from .secrets import encrypt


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
        """The only configuration surface for the search provider in
        production: environment variables, read fresh by pi_network at call
        time. There is no database row to seed -- this patches the process
        environment for the duration of one test, same as the existing
        AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST pattern in setUp.
        """
        values = {"TERUISI_WEB_SEARCH_PROVIDER": provider, "TERUISI_WEB_SEARCH_API_KEY": key}
        if base_url:
            values["TERUISI_WEB_SEARCH_BASE_URL"] = base_url
        self.enterContext(patch.dict("os.environ", values))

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
        import struct
        import zlib

        def png_bytes(width, height):
            def chunk(kind, data):
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
            row = b"\x00" + b"\xff" * (width * 3)
            compressed = zlib.compress(row * height)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")
        body = png_bytes(1024, 1024)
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
        import struct, zlib

        def png_bytes(width, height):
            def chunk(kind, data):
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
            row = b"\x00" + b"\xff" * (width * 3)
            compressed = zlib.compress(row * height)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")

        import base64 as b64
        body = png_bytes(1024, 1024)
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
        import struct, zlib

        def png_bytes(width, height):
            def chunk(kind, data):
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
            row = b"\x00" + b"\xff" * (width * 3)
            compressed = zlib.compress(row * height)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")

        import base64 as b64
        body = png_bytes(1024, 1024)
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
