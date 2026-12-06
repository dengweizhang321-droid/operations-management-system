"""Contract section four, step 4a: codex_model gateway kind, tool_policy,
verbatim-text echo, and the unknown/known-rejection table rows that concern
codex_model. No Docker, no real provider -- every provider call is a patch
replacing pi_codex.transport.bounded_sse.
"""
import json
import secrets

from django.test import TestCase, override_settings
from unittest.mock import patch

from . import pi_codex, pi_gateway as gateway, pi_service as service
from . import test_pi_runtime as runtime_fixture
from .codex_stream import RawResponsesStream
from .model_capabilities import MAX_PROVIDER_BYTES
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, digest, mutation


def sse(event):
    return ("data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n").encode()


def message_item(text):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def added(index, item_type="message"):
    item = message_item("") if item_type == "message" else {"type": item_type}
    return {"type": "response.output_item.added", "output_index": index, "item": item}


def delta(index, text, kind="response.output_text.delta"):
    return {"type": kind, "output_index": index, "delta": text}


def done(index, text, item_type="message"):
    item = message_item(text) if item_type == "message" else {"type": item_type}
    return {"type": "response.output_item.done", "output_index": index, "item": item}


def completed(usage=None, response_id="resp-fixture"):
    return {"type": "response.completed", "response": {"id": response_id, "status": "completed",
        "output": [], "usage": usage or {}}}


MCP_CATALOG = {"get_data_freshness", "describe_system_datasets"}


class ToolPolicyTests(TestCase):
    """tool_policy() is a pure function; no fixtures or DB rows are needed,
    but plain TestCase (rather than SimpleTestCase) keeps this class
    consistent with every other class in this module without needing a
    second base import."""
    def test_empty_tools_allowed(self):
        pi_codex.tool_policy([], MCP_CATALOG)

    def test_builtin_function_tools_allowed(self):
        tools = [{"type": "function", "name": name} for name in pi_codex.CODEX_BUILTIN_TOOLS]
        pi_codex.tool_policy(tools, MCP_CATALOG)

    def test_unknown_function_name_rejected(self):
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "function", "name": "shell"}], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_hosted_and_custom_tool_types_rejected(self):
        for kind in ("web_search", "custom", "local_shell", "image_generation", "tool_search"):
            with self.subTest(kind=kind), self.assertRaises(AiError) as caught:
                pi_codex.tool_policy([{"type": kind, "name": "x"}], MCP_CATALOG)
            self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_single_teruisi_namespace_with_cataloged_inner_tools_allowed(self):
        pi_codex.tool_policy([{"type": "namespace", "name": "mcp__teruisi", "tools": [
            {"type": "function", "name": "get_data_freshness"},
            {"type": "function", "name": "describe_system_datasets"},
        ]}], MCP_CATALOG)

    def test_second_namespace_rejected(self):
        one = {"type": "namespace", "name": "mcp__teruisi", "tools": [{"type": "function", "name": "get_data_freshness"}]}
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([one, dict(one)], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_multi_agent_v1_namespace_rejected(self):
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": []}], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_namespace_inner_tool_outside_catalog_rejects_whole_request(self):
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "namespace", "name": "mcp__teruisi", "tools": [
                {"type": "function", "name": "get_data_freshness"},
                {"type": "function", "name": "not_in_catalog"},
            ]}], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_namespace_inner_non_function_type_rejects_whole_request(self):
        with self.assertRaises(AiError):
            pi_codex.tool_policy([{"type": "namespace", "name": "mcp__teruisi", "tools": [
                {"type": "namespace", "name": "get_data_freshness"},
            ]}], MCP_CATALOG)

    def test_too_many_tools_rejected(self):
        tools = [{"type": "function", "name": "exec_command"} for _ in range(129)]
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy(tools, MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_not_a_list_rejected(self):
        with self.assertRaises(AiError):
            pi_codex.tool_policy("not-a-list", MCP_CATALOG)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexModelRelayTests(runtime_fixture.PiRuntimeTests):
    def setUp(self):
        super().setUp()
        # _placeholder_mcp_catalog() calls pi_gateway.catalog(principal),
        # which (with no operation) only ever needs the pi_agent-surface
        # readonly list -- the same call test_pi_runtime.py's own tests
        # already patch this same way (e.g. PiRuntimeTests.test_stop_
        # during_model_catalog_prevents_provider_call_without_unknown's
        # `patch.object(gateway, "catalog", ...)`) rather than patching
        # transport.catalog itself, since the real edge() call needs
        # TERUISI_DJANGO_AI_EDGE_BASE_URL configured and this module's
        # tests are not testing catalog() itself.
        patcher = patch.object(gateway, "catalog", return_value=([], [
            {"name": "get_data_freshness"}, {"name": "describe_system_datasets"}]))
        patcher.start()
        self.addCleanup(patcher.stop)
        # pi_gateway.execute()'s "model"/"codex_model" branch always encrypts
        # the cached response (contract 4.1: "codex_model 的缓存响应与 model
        # 一样加密保存") -- every test in this class that reaches a completed
        # dispatch needs a real-shaped key, exactly like test_pi_runtime.py's
        # own encrypted-cache tests (e.g. test_model_dispatch_precedes_post_
        # and_completed_round_replays_private_cache) already set up.
        key_patcher = patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-codex-model-relay-test-key-0123456789"})
        key_patcher.start()
        self.addCleanup(key_patcher.stop)

    def responses_model(self):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])

    def codex_request(self, op, token, *, body=None, **kwargs):
        default_body = {"model": "operation-model", "input": [{"role": "user", "content": "hi"}],
            "instructions": "base instructions", "store": False}
        return self.request(op, token, kind="codex_model", body=body if body is not None else default_body, **kwargs)

    def running_codex(self, **kwargs):
        self.responses_model()
        return self.running(**kwargs)

    # -- model entry gating -------------------------------------------------

    def test_non_responses_model_is_known_rejection_not_freeze(self):
        op, token = self.running()  # self.model still chat_completions (default)
        payload = self.codex_request(op, token)
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_model_unsupported")
        self.assertEqual(result["status"], 400)
        dispatch = PiDispatch.objects.get(operation=op, kind="codex_model")
        self.assertEqual(dispatch.status, "completed")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        self.assertEqual(PiSession.objects.get(pk=op.session_id).status, "running")

    def test_body_missing_instructions_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_model").status, "completed")

    def test_previous_response_id_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "previous_response_id": "resp-1"})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_background_true_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "background": True})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_conversation_field_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "conversation": "conv-1"})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_prompt_field_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "prompt": {"id": "p-1"}})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_unknown_field_outside_whitelist_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "some_future_field": "value"})
        with patch.object(pi_codex.transport, "bounded_sse") as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(send.called)
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_store_true_from_codex_is_forced_false(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": True,
            "instructions": "x"})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertIs(send.call_args.args[1]["store"], False)

    def test_service_tier_default_is_allowed_and_normalized_to_auto(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "service_tier": "auto"})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(send.call_args.args[1]["service_tier"], "auto")

    def test_service_tier_non_auto_value_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "service_tier": "priority"})
        with patch.object(pi_codex.transport, "bounded_sse") as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(send.called)
        self.assertEqual(result["json"]["error"], "pi_codex_body_rejected")

    def test_metadata_and_user_are_dropped_not_forwarded(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "metadata": {"secret": "value"}, "user": "end-user-id"})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        sent_body = send.call_args.args[1]
        self.assertNotIn("metadata", sent_body)
        self.assertNotIn("user", sent_body)

    def test_max_output_tokens_above_model_limit_is_clamped(self):
        op, token = self.running_codex()
        self.model.max_tokens = 4096
        self.model.save(update_fields=["max_tokens"])
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "max_output_tokens": 999999})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(send.call_args.args[1]["max_output_tokens"], 4096)

    def test_max_output_tokens_within_model_limit_is_untouched(self):
        op, token = self.running_codex()
        self.model.max_tokens = 4096
        self.model.save(update_fields=["max_tokens"])
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "max_output_tokens": 2048})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(send.call_args.args[1]["max_output_tokens"], 2048)

    def test_disallowed_tool_is_known_rejection_and_provider_never_called(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "tools": [{"type": "web_search"}]})
        with patch.object(pi_codex.transport, "bounded_sse") as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(send.called)
        self.assertEqual(result["json"]["error"], "pi_codex_tool_rejected")
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_model").status, "completed")

    # -- body rewrite ---------------------------------------------------

    def test_body_rewrite_only_touches_model_and_stream_and_appends_rules(self):
        op, token = self.running_codex()
        original = {"model": "operation-model", "input": [{"role": "user", "content": "hi"}],
            "instructions": "base instructions", "store": False, "tool_choice": "auto",
            "parallel_tool_calls": False, "reasoning": {"effort": "low"}, "include": ["reasoning.encrypted_content"],
            "prompt_cache_key": "fixture-key"}
        payload = self.codex_request(op, token, body=original)
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            gateway.execute(payload, secrets.token_hex(16))
        sent_body = send.call_args.args[1]
        self.assertEqual(sent_body["model"], self.model.model_name)
        self.assertIs(sent_body["stream"], True)
        self.assertEqual(sent_body["instructions"], "base instructions\n" + gateway.PI_REPORTING_RULES)
        for key in ("input", "store", "tool_choice", "parallel_tool_calls", "reasoning", "include", "prompt_cache_key"):
            self.assertEqual(sent_body[key], original[key])

    def test_pi_reporting_rules_shared_object_and_pi_system_unchanged(self):
        # Regression: Pi's transcript() must keep emitting the exact same
        # text it always has -- pulling it into a constant must not change
        # one byte of what Pi's own system prompt contains, and both call
        # sites must reference the very same object (not two separately
        # typed copies that could drift).
        self.assertIs(pi_codex.pi_gateway.PI_REPORTING_RULES, gateway.PI_REPORTING_RULES)
        _, system = gateway.transcript({"messages": [{"role": "user", "content": "测试"}]}, self.model)
        self.assertTrue(system.endswith(gateway.PI_REPORTING_RULES))
        self.assertIn("默认使用简体中文", gateway.PI_REPORTING_RULES)
        self.assertIn("人民币分", gateway.PI_REPORTING_RULES)
        self.assertIn("Asia/Shanghai", gateway.PI_REPORTING_RULES)
        self.assertIn("市场TOP覆盖不能称为完整行业大盘", gateway.PI_REPORTING_RULES)

    def test_oversized_body_is_unknown_not_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "store": False,
            "instructions": "x", "input": [{"role": "user", "content": "y" * (MAX_PROVIDER_BYTES + 1000)}]})
        with self.assertRaises(AiError):
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    # -- usage and cost ---------------------------------------------------

    def test_usage_and_cache_tokens_are_priced_and_recorded(self):
        op, token = self.running_codex()
        self.model.generation_options_json = canonical({"openaiApiMode": "responses",
            "pricing": {"currency": "CNY", "inputPerMillion": 10, "outputPerMillion": 20,
                        "cachedInputPerMillion": 1, "cacheWritePerMillion": None}})
        self.model.save(update_fields=["generation_options_json"])
        payload = self.codex_request(op, token)
        usage = {"input_tokens": 1000, "output_tokens": 500, "input_tokens_details": {"cached_tokens": 200}}
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [{"event": "response.completed", "data": {}}],
                "usage": usage, "id": "resp-usage"}):
            gateway.execute(payload, secrets.token_hex(16))
        dispatch = PiDispatch.objects.get(operation=op, kind="codex_model")
        self.assertEqual(dispatch.status, "completed")
        self.assertEqual(dispatch.provider_request_id, "resp-usage")
        recorded = json.loads(dispatch.usage_json)
        self.assertEqual(recorded["input_tokens"], 1000)
        self.assertIn("costExactCents", recorded)
        self.assertIn("priceVersion", recorded)
        # 800 non-cached @10/M + 200 cached @1/M + 500 output @20/M, in cents:
        expected = (800*10/1_000_000*100) + (200*1/1_000_000*100) + (500*20/1_000_000*100)
        self.assertAlmostEqual(recorded["costExactCents"], expected, places=4)

    # -- streaming terminals -----------------------------------------------

    def test_stream_without_terminal_event_is_unknown_and_freezes(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token)
        def never_terminates(url, body, headers, *, timeout, collector):
            collector.feed(sse(added(0)))
            collector.feed(sse(delta(0, "partial")))
            return collector.finish()  # raises: self.done is False
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=never_terminates):
            with self.assertRaises(AiError):
                gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_model").status, "unknown")

    def test_response_failed_is_known_and_does_not_freeze(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token)
        def failed(url, body, headers, *, timeout, collector):
            collector.feed(sse({"type": "response.failed", "response": {"id": "r", "status": "failed"}}))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=failed):
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_model").status, "completed")
        self.assertNotEqual(PiSession.objects.get(pk=op.session_id).status, "unknown")
        events = [e["event"] for e in result["events"]]
        self.assertIn("response.failed", events)

    def test_response_failed_with_usage_is_still_billed(self):
        # First-review fix: a response.failed can still carry a real
        # response.usage (tokens were generated before the provider failed
        # the turn, e.g. a post-hoc content-policy failure) -- that usage
        # must still be priced and recorded, not silently discarded.
        op, token = self.running_codex()
        self.model.generation_options_json = canonical({"openaiApiMode": "responses",
            "pricing": {"currency": "CNY", "inputPerMillion": 10, "outputPerMillion": 20,
                        "cachedInputPerMillion": 1, "cacheWritePerMillion": None}})
        self.model.save(update_fields=["generation_options_json"])
        payload = self.codex_request(op, token)
        usage = {"input_tokens": 100, "output_tokens": 50, "input_tokens_details": {"cached_tokens": 0}}
        def failed(url, body, headers, *, timeout, collector):
            collector.feed(sse({"type": "response.failed",
                "response": {"id": "r-failed-usage", "status": "failed", "usage": usage}}))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=failed):
            gateway.execute(payload, secrets.token_hex(16))
        dispatch = PiDispatch.objects.get(operation=op, kind="codex_model")
        self.assertEqual(dispatch.status, "completed")
        self.assertEqual(dispatch.provider_request_id, "r-failed-usage")
        recorded = json.loads(dispatch.usage_json)
        self.assertEqual(recorded["input_tokens"], 100)
        self.assertIn("costExactCents", recorded)

    def test_disconnect_mid_dispatch_is_unknown_and_freezes_the_session(self):
        # A genuinely unknown provider outcome (mid-flight disconnect) always
        # freezes the whole operation/session (pi_gateway.freeze(), the same
        # path every existing Pi `model` kind already takes) -- contract
        # 4.4's "不换 requestId 重发" is therefore enforced at a wider gate
        # than the dispatch row alone: once frozen, pi_gateway.execute()'s
        # own capability()+principal_for() check at the very top rejects
        # *any* further payload against this operation (access_denied), a
        # fortiori a replay of the same requestId. This mirrors the existing
        # Pi-kind regression test_pi_runtime.test_model_unknown_post_is_not_
        # repeated, which likewise only asserts AiError on the retry (not a
        # specific code) and a single provider call.
        op, token = self.running_codex()
        payload = self.codex_request(op, token)
        def disconnect(url, body, headers, *, timeout, collector):
            raise OSError("synthetic disconnect")
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=disconnect) as send:
            with self.assertRaises(AiError):
                gateway.execute(payload, secrets.token_hex(16))
            with self.assertRaises(AiError) as second:
                gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(second.exception.code, "access_denied")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_model").status, "unknown")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_same_request_id_replay_against_a_still_live_operation_returns_409(self):
        # Contract 4.4's own "同一 requestId 再次到来 -> 返回缓存；digest 不同
        # 则 409" row, isolated from freeze: a dispatch can be "unknown" while
        # the operation itself is still running (e.g. a narrower failure that
        # does not reach pi_gateway.freeze() at all, or simply a race between
        # two concurrent callers sharing one requestId before the first one's
        # outcome is known) -- the one case this test constructs directly
        # (bypassing the real provider path) rather than relying on the
        # genuinely-unknown-outcome path above, which always freezes first.
        op, token = self.running_codex()
        payload = self.codex_request(op, token)
        binding = gateway.digest({key: value for key, value in payload.items() if key != "capability"})
        with mutation():
            PiDispatch.objects.create(id="codex-already-unknown", operation=op, kind="codex_model",
                request_id=payload["requestId"], request_digest=binding, status="unknown")
        with self.assertRaises(AiError) as second:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(second.exception.code, "pi_dispatch_unknown")
        self.assertEqual(second.exception.status, 409)

    def test_same_operation_cannot_run_model_and_codex_model_concurrently(self):
        op, token = self.running_codex()
        with mutation():
            PiDispatch.objects.create(id="model-in-flight", operation=op, kind="model",
                request_id="other-round", request_digest="a"*64, status="sent")
        payload = self.codex_request(op, token, requestId="second-round")
        with self.assertRaises(AiError) as caught:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(caught.exception.code, "pi_dispatch_active")

    def test_codex_model_dispatch_blocks_a_second_model_kind_dispatch(self):
        op, token = self.running_codex()
        with mutation():
            PiDispatch.objects.create(id="codex-in-flight", operation=op, kind="codex_model",
                request_id="other-round", request_digest="a"*64, status="sent")
        payload = self.request(op, token, kind="model", requestId="second-round",
            messages=[{"role": "user", "content": "x"}], tools=[])
        with self.assertRaises(AiError) as caught:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(caught.exception.code, "pi_dispatch_active")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class RawResponsesStreamTests(runtime_fixture.PiRuntimeTests):
    def op(self):
        op, _ = self.running()
        return op

    def feed_all(self, stream, events):
        for event in events:
            stream.feed(sse(event))

    def test_deltas_throttled_and_offsets_continuous(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-1")
        with patch("ai_assistant.pi_public_text.monotonic", return_value=100):
            self.feed_all(stream, [added(0), delta(0, "甲"), delta(0, "乙")])
        self.feed_all(stream, [done(0, "甲乙"), completed()])
        result = stream.finish()
        self.assertTrue(result["events"])
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        chunks = [e["data"] for e in items if e["type"] == "provider_text_delta"]
        self.assertEqual([(c["offset"], c["text"]) for c in chunks], [(0, "甲"), (1, "乙")])
        self.assertEqual([c["messageId"] for c in chunks], ["req-1:0", "req-1:0"])
        ends = [e["data"] for e in items if e["type"] == "provider_text_end"]
        self.assertEqual(ends[-1]["messageId"], "req-1:0")
        self.assertEqual(ends[-1]["finalDigest"], digest("甲乙"))

    def test_two_message_items_get_two_message_ids(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-2")
        self.feed_all(stream, [added(0), delta(0, "commentary"), done(0, "commentary"),
                                added(1), delta(1, "final"), done(1, "final"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        ends = [e["data"]["messageId"] for e in items if e["type"] == "provider_text_end"]
        self.assertEqual(ends, ["req-2:0", "req-2:1"])

    def test_item_done_final_digest_matches_concatenated_fragments(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-3")
        self.feed_all(stream, [added(0), delta(0, "a"), delta(0, "b"), delta(0, "c"), done(0, "abc"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "provider_text_end"][-1]
        self.assertEqual(end["finalDigest"], digest("abc"))

    def test_delta_without_preceding_item_is_unknown(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-4")
        with self.assertRaises(AiError) as caught:
            stream.feed(sse(delta(0, "stray")))
        self.assertEqual(caught.exception.diagnostics["reason"], "responses_delta_without_item")

    def test_user_stop_mid_dispatch_raises_canceled(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-5")
        stream.feed(sse(added(0)))
        service.abort(op.session_id, {"clientRequestId": "stop-mid-codex"}, self.owner)
        with self.assertRaises(AiError) as caught:
            stream.feed(sse(delta(0, "甲")))
        self.assertEqual(caught.exception.code, "pi_canceled_during_dispatch")

    def test_mid_stream_disconnect_keeps_partial_delta_without_end(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-6")
        self.feed_all(stream, [added(0), delta(0, "partial")])
        with self.assertRaises(AiError):
            stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertTrue(any(e["type"] == "provider_text_delta" for e in items))
        self.assertFalse(any(e["type"] == "provider_text_end" for e in items))

    def test_refusal_delta_echoed_like_text(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-7")
        self.feed_all(stream, [added(0), delta(0, "no", kind="response.refusal.delta"), done(0, "no"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        chunks = [e["data"]["text"] for e in items if e["type"] == "provider_text_delta"]
        self.assertEqual(chunks, ["no"])

    def test_reasoning_item_never_creates_public_text(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-8")
        self.feed_all(stream, [added(0, item_type="reasoning"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse(any(e["type"] in ("provider_text_delta", "provider_text_end") for e in items))

    def test_oversized_total_text_rejected(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-9")
        stream.feed(sse(added(0)))
        from .model_capabilities import MAX_REPLY_CHARACTERS
        with self.assertRaises(AiError) as caught:
            stream.feed(sse(delta(0, "x" * (MAX_REPLY_CHARACTERS + 1))))
        self.assertEqual(caught.exception.code, "response_too_large")

    def test_assistant_message_binds_to_provider_text_end_afterwards(self):
        from .pi_public_text import record_runner_answer
        op = self.op()
        stream = RawResponsesStream(op, "req-10")
        self.feed_all(stream, [added(0), delta(0, "最终答案"), done(0, "最终答案"), completed()])
        stream.finish()
        with mutation():
            op.session.refresh_from_db()
            record_runner_answer(op.session, op, "最终答案")
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        answer = [e for e in items if e["type"] == "assistant_message"][0]
        self.assertEqual(answer["data"]["messageId"], "req-10:0")

    # -- first-review fixes: finish() flushes still-open items, duplicate
    # output_item.added is treated as unknown -------------------------------

    def test_finish_flushes_message_item_that_never_got_output_item_done(self):
        # A terminal event (here response.failed) can arrive while a
        # message item is still open -- finish() must still close it out so
        # a provider_text_end exists to bind the eventual assistant_message
        # against, instead of leaving the last batch of already-echoed text
        # with no end marker at all.
        op = self.op()
        stream = RawResponsesStream(op, "req-11")
        self.feed_all(stream, [added(0), delta(0, "剩"), delta(0, "余"),
            {"type": "response.failed", "response": {"id": "r", "status": "failed"}}])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        chunks = [e["data"]["text"] for e in items if e["type"] == "provider_text_delta"]
        self.assertEqual(chunks, ["剩", "余"])
        ends = [e["data"] for e in items if e["type"] == "provider_text_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["messageId"], "req-11:0")
        self.assertEqual(ends[0]["finalDigest"], digest("剩余"))

    def test_finish_flushes_multiple_still_open_items(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-12")
        self.feed_all(stream, [added(0), delta(0, "甲"), added(1), delta(1, "乙"),
            {"type": "response.failed", "response": {"id": "r", "status": "failed"}}])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        ends = {e["data"]["messageId"]: e["data"]["finalDigest"] for e in items if e["type"] == "provider_text_end"}
        self.assertEqual(ends, {"req-12:0": digest("甲"), "req-12:1": digest("乙")})

    def test_finish_does_not_reflush_an_item_already_closed_by_output_item_done(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-13")
        self.feed_all(stream, [added(0), delta(0, "完整"), done(0, "完整"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        ends = [e["data"] for e in items if e["type"] == "provider_text_end"]
        self.assertEqual(len(ends), 1)

    def test_duplicate_output_item_added_same_index_is_unknown(self):
        op = self.op()
        stream = RawResponsesStream(op, "req-14")
        stream.feed(sse(added(0)))
        with self.assertRaises(AiError) as caught:
            stream.feed(sse(added(0)))
        self.assertEqual(caught.exception.diagnostics["reason"], "responses_duplicate_output_item")

    def test_duplicate_output_item_added_does_not_orphan_first_items_fragments(self):
        # The first item's already-collected delta must not be silently
        # discarded by the duplicate add -- it stays queryable as evidence
        # even though the stream itself is now unknown.
        op = self.op()
        stream = RawResponsesStream(op, "req-15")
        stream.feed(sse(added(0)))
        stream.feed(sse(delta(0, "部分")))
        with self.assertRaises(AiError):
            stream.feed(sse(added(0)))
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        chunks = [e["data"]["text"] for e in items if e["type"] == "provider_text_delta"]
        self.assertEqual(chunks, ["部分"])
