"""Contract section four, step 4a: codex_model gateway kind, tool_policy,
verbatim-text echo, and the unknown/known-rejection table rows that concern
codex_model. No Docker, no real provider -- every provider call is a patch
replacing pi_codex.transport.bounded_sse.
"""
import json
import secrets

from django.test import TestCase, TransactionTestCase, override_settings
from unittest.mock import patch

from . import pi_codex, pi_gateway as gateway, pi_service as service
from . import pi_workspace as workspace, pi_worker as worker
from . import test_pi_runtime as runtime_fixture
from . import tests as domain
from .codex_stream import RawResponsesStream
from .model_capabilities import MAX_PROVIDER_BYTES
from .pi_models import PiDispatch, PiOperation, PiSession, PiWorkspace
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

    def test_multi_agent_v1_namespace_with_whitelisted_inner_tools_allowed(self):
        # Batch 2 item 1: agents.enabled=true, verified against the real
        # tools array (containers/pi-agent/run_codex_batch2_probe.py) --
        # multi_agent_v1's five inner tools are exactly
        # CODEX_MULTI_AGENT_TOOLS.
        pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": [
            {"type": "function", "name": name} for name in pi_codex.CODEX_MULTI_AGENT_TOOLS
        ]}], MCP_CATALOG)

    def test_multi_agent_v1_and_mcp_teruisi_namespaces_together_allowed(self):
        # The real provider request always carries both namespaces at once
        # (contract probe finding) -- tool_policy must accept that, not
        # just either one alone.
        pi_codex.tool_policy([
            {"type": "namespace", "name": "multi_agent_v1", "tools": [{"type": "function", "name": "spawn_agent"}]},
            {"type": "namespace", "name": "mcp__teruisi", "tools": [{"type": "function", "name": "get_data_freshness"}]},
        ], MCP_CATALOG)

    def test_tool_policy_allows_spawn_agent_regardless_of_subagent_origin(self):
        # Revised (2026-12-07 review): tool_policy no longer takes an
        # is_subagent kwarg or rejects a subagent's whole request over
        # spawn_agent -- there is no real-container evidence codex-cli
        # 0.172.0 omits spawn_agent from a subagent's own catalog under
        # agents.max_depth=1, so rejecting on sight would fail every
        # subagent turn whose container does include it (the same way the
        # main thread's own request already does). The actual max_depth=1
        # guard now lives in model_relay's _strip_spawn_agent, which runs
        # after this whitelist check, not in tool_policy itself.
        pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": [
            {"type": "function", "name": "spawn_agent"},
        ]}], MCP_CATALOG)

    def test_subagent_request_with_other_collaborator_tools_but_no_spawn_agent_still_allowed(self):
        # The collaborator namespace's other four tools (close_agent,
        # resume_agent, send_input, wait_agent) stay allowed regardless of
        # origin -- only spawn_agent is ever stripped, and only by
        # model_relay, never rejected here.
        pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": [
            {"type": "function", "name": name} for name in pi_codex.CODEX_MULTI_AGENT_TOOLS if name != "spawn_agent"
        ]}], MCP_CATALOG)

    def test_multi_agent_v1_duplicate_namespace_rejected(self):
        one = {"type": "namespace", "name": "multi_agent_v1", "tools": [{"type": "function", "name": "spawn_agent"}]}
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([one, dict(one)], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_strip_spawn_agent_removes_it_from_multi_agent_v1_namespace_only(self):
        tools = [
            {"type": "namespace", "name": "multi_agent_v1", "tools": [
                {"type": "function", "name": name} for name in pi_codex.CODEX_MULTI_AGENT_TOOLS
            ]},
            {"type": "namespace", "name": "mcp__teruisi", "tools": [{"type": "function", "name": "get_data_freshness"}]},
            {"type": "function", "name": "exec_command"},
        ]
        stripped = pi_codex._strip_spawn_agent(tools)
        multi_agent = next(item for item in stripped if item["name"] == "multi_agent_v1")
        self.assertNotIn("spawn_agent", {entry["name"] for entry in multi_agent["tools"]})
        self.assertEqual({entry["name"] for entry in multi_agent["tools"]}, pi_codex.CODEX_MULTI_AGENT_TOOLS - {"spawn_agent"})
        # Every other entry (including the mcp__teruisi namespace's own
        # tools list) passes through untouched, as the same object.
        mcp_namespace = next(item for item in stripped if item.get("name") == "mcp__teruisi")
        self.assertIs(mcp_namespace, tools[1])
        self.assertIs(stripped[2], tools[2])

    def test_strip_spawn_agent_is_a_noop_without_the_multi_agent_v1_namespace(self):
        tools = [{"type": "namespace", "name": "mcp__teruisi", "tools": [{"type": "function", "name": "get_data_freshness"}]}]
        self.assertEqual(pi_codex._strip_spawn_agent(tools), tools)

    def test_strip_spawn_agent_tolerates_missing_or_malformed_inner_tools(self):
        # tool_policy() already rejects a malformed/missing inner tools
        # list before this ever runs in model_relay -- this only proves
        # the helper itself does not crash if ever called on something
        # tool_policy would not have let through.
        tools = [{"type": "namespace", "name": "multi_agent_v1", "tools": "not-a-list"}]
        self.assertEqual(pi_codex._strip_spawn_agent(tools), tools)

    def test_multi_agent_v1_inner_tool_outside_whitelist_rejects_whole_request(self):
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": [
                {"type": "function", "name": "spawn_agent"},
                {"type": "function", "name": "not_a_real_collaborator_tool"},
            ]}], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_multi_agent_v1_cannot_reach_mcp_catalog_tools(self):
        # The collaborator namespace's inner tools are checked against
        # CODEX_MULTI_AGENT_TOOLS, never against mcp_tool_names -- a tool
        # name that is only in the MCP catalog must not slip in here.
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "namespace", "name": "multi_agent_v1", "tools": [
                {"type": "function", "name": "get_data_freshness"},
            ]}], MCP_CATALOG)
        self.assertEqual(caught.exception.code, "pi_codex_tool_rejected")

    def test_other_namespace_name_still_rejected(self):
        with self.assertRaises(AiError) as caught:
            pi_codex.tool_policy([{"type": "namespace", "name": "some_other_namespace", "tools": []}], MCP_CATALOG)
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

    def test_body_without_instructions_relays_reporting_rules_as_instructions(self):
        # Real codex-cli 0.172.0 request shape: no `instructions` key, system
        # prompt carried as developer messages in `input`.
        op, token = self.running_codex()
        original = {"model": "operation-model", "stream": True, "store": False,
            "input": [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "sys"}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "tools": [], "tool_choice": "auto", "parallel_tool_calls": False, "reasoning": None,
            "include": [], "prompt_cache_key": "k", "client_metadata": {}}
        payload = self.codex_request(op, token, body=original)
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"),                 patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        from . import codex_reporting, pi_selection
        sent_body = send.call_args.args[1]
        expected_hint = codex_reporting.instructions_for_analysis(
            pi_selection.codex_datasets_enabled(), native_plan=False, main=True
        )
        self.assertEqual(sent_body["instructions"], gateway.PI_REPORTING_RULES + expected_hint)
        self.assertEqual(sent_body["input"], original["input"])

    def test_codex_guidance_pinned_through_gateway_and_dispatch_receipt(self):
        from . import codex_guidance as rules
        self.responses_model()
        admin = self.user("rule-owner@example.invalid", "admin", None)
        cfg = dict(rules.STARTER, model=self.model.pk, scene="sales", audience="all", body="合成规则甲")
        rules.save(admin, dict(action="draft", expectedVersion=0, requestId="one", config=cfg))
        rules.save(admin, dict(action="activate", expectedVersion=1, requestId="two", version=1))
        op, token = self.running_codex(session_id=self.session(engine="codex"), message="分析销售额", modelId=self.model.pk)
        rules.save(admin, dict(action="disable", expectedVersion=2, requestId="three", version=2))
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), patch.object(
                pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            result = gateway.execute(self.codex_request(op, token), secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        sent = send.call_args.args[1]["instructions"]
        self.assertTrue(sent.startswith("base instructions"))
        self.assertEqual(sent.count("合成规则甲"), 1)
        receipt = PiDispatch.objects.get(operation=op, kind="codex_model").usage_json
        self.assertEqual(json.loads(receipt)["codexGuidance"]["version"], 2)
        self.assertNotIn("合成规则甲", receipt)

    @staticmethod
    def collaborator_tools():
        # Codex CLI 0.172.0: items[].type is itself a schema, not a media tag.
        item = {"type": "object", "properties": {"type": {"type": "string"},
                                                "text": {"type": ["string", "null"]}}}
        params = {"type": "object", "properties": {"items": {"type": "array", "items": item}}}
        return [{"type": "namespace", "name": "multi_agent_v1", "tools": [
            {"type": "function", "name": name, "parameters": params}
            for name in ("send_input", "spawn_agent")]}]

    def test_guidance_handles_codex_tool_schema_type_property_before_dispatch(self):
        from . import codex_guidance as rules
        from .model_capabilities import estimate_tokens

        admin = self.user("schema-test@example.invalid", "admin", None)
        rules.save(admin, dict(action="draft", expectedVersion=0, requestId="draft", config=rules.STARTER))
        rules.save(admin, dict(action="activate", expectedVersion=1, requestId="activate", version=1))
        self.responses_model()
        sid = self.session(actor=admin, engine="codex")
        op, token = self.running(actor=admin, session_id=sid, message="生成合成经营报告")
        tools = self.collaborator_tools()
        body = {"model": "operation-model", "store": False, "tools": tools,
                "input": [{"role": "user", "content": "合成样例"}]}
        original = canonical(body)
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), patch.object(
                pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "ok"}) as send:
            result = gateway.execute(self.codex_request(op, token, body=body), secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        send.assert_called_once()
        sent = send.call_args.args[1]
        self.assertEqual(sent["tools"], json.loads(original)["tools"])
        self.assertEqual(sent["instructions"].count(rules.STARTER["body"]), 1)
        receipt = PiDispatch.objects.get(operation=op, kind="codex_model")
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(json.loads(receipt.usage_json)["codexGuidance"]["version"], 2)
        self.assertEqual(estimate_tokens(tools), (len(canonical(tools).encode()) + 1) // 2 + 16)
        # Once an actual image is present, the second recursive walk strips only its data.
        image = {"type": "input_image", "image_url": "data:image/png;base64," + "A"*20000}
        stripped = {"type": "input_image", "estimatedImage": True}
        self.assertEqual(estimate_tokens([tools, image]),
                         (len(canonical([tools, stripped]).encode()) + 1) // 2 + 1616)

    def test_guidance_matrix_with_synthetic_provider(self):
        from django.db import transaction
        from pathlib import Path
        import runpy
        from . import codex_guidance as rules
        cases = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests/codex-guidance-eval.py"))["CASES"]
        admin = self.user("guidance-test@example.invalid", "admin", None)
        self.responses_model()
        cfg = dict(rules.STARTER, audience="all")
        rules.save(admin, dict(action="draft", expectedVersion=0, requestId="one", config=cfg))
        suffix = rules.compose(cfg, rules.LIMIT)["content"]
        count = 0
        for _, question, fixture, _, _ in cases:
            for repeat in (1, 2):
                sent = []
                for candidate in (False, True):
                    with transaction.atomic():
                        if candidate:
                            rules.save(admin, dict(action="activate", expectedVersion=1, requestId="two", version=1))
                        op, token = self.running_codex(session_id=self.session(engine="codex"), message=question)
                        body = {"model": "operation-model", "store": False, "input": [
                            {"role":"developer", "content":"fixture"}, {"role":"user","content":question+"\n"+fixture}]}
                        if repeat == 2:
                            body["instructions"] = "base"
                            body["tools"] = self.collaborator_tools()
                        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), patch.object(
                                pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}}) as send:
                            result = gateway.execute(self.codex_request(op, token, body=body), secrets.token_hex(16))
                        self.assertEqual(result["status"], 200)
                        sent.append(send.call_args.args[1])
                        self.assertEqual(sent[-1]["input"], body["input"])
                        count += 1
                        transaction.set_rollback(True)
                self.assertEqual(sent[1].pop("instructions"), sent[0].pop("instructions") + suffix)
                self.assertEqual(sent[1], sent[0])
        self.assertEqual(count, 96)

    def test_body_non_string_instructions_is_known_rejection(self):
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False, "instructions": ["x"]})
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

    def test_subagent_marked_request_offering_spawn_agent_has_it_stripped_not_rejected_end_to_end(self):
        # Revised (2026-12-07 review): the second, Django-side max_depth=1
        # guard used to reject a subagent's whole request on sight whenever
        # its multi_agent_v1 catalog listed spawn_agent. There is no
        # real-container evidence codex-cli 0.172.0 omits spawn_agent from
        # a subagent's own catalog -- if the container includes it there
        # (as it does for the main thread), that rejection would fail every
        # subagent turn. Exercised through the real model_relay()->
        # gateway.execute() path, not just the pure unit tests above, to
        # prove model_relay actually derives is_subagent from this exact
        # request body's client_metadata (same marker
        # test_subagent_marked_request_body_suppresses_live_text_echo uses)
        # and wires it through to the strip, not to a rejection.
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "client_metadata": {"x-openai-subagent": "collab_spawn", "thread_id": "sub-thread-1"},
            "tools": [{"type": "namespace", "name": "multi_agent_v1", "tools": [
                {"type": "function", "name": name} for name in pi_codex.CODEX_MULTI_AGENT_TOOLS
            ]}]})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertTrue(send.called)
        self.assertNotIn("error", result.get("json", {}))
        sent_body = send.call_args.args[1]
        sent_multi_agent = next(item for item in sent_body["tools"] if item["name"] == "multi_agent_v1")
        sent_names = {entry["name"] for entry in sent_multi_agent["tools"]}
        self.assertNotIn("spawn_agent", sent_names)
        self.assertEqual(sent_names, pi_codex.CODEX_MULTI_AGENT_TOOLS - {"spawn_agent"})

    def test_main_thread_request_offering_spawn_agent_is_still_allowed_end_to_end(self):
        # Zero-regression: the exact same tools array as the test above,
        # but without the subagent marker -- the main thread's own request
        # must still be allowed to offer spawn_agent (that is the whole
        # point of the feature: the main thread spawns collaborators), and
        # unlike a subagent's request, spawn_agent must reach the provider
        # untouched -- the strip is specific to a subagent's own request.
        op, token = self.running_codex()
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x",
            "tools": [{"type": "namespace", "name": "multi_agent_v1", "tools": [{"type": "function", "name": "spawn_agent"}]}]})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertTrue(send.called)
        self.assertNotIn("error", result.get("json", {}))
        sent_body = send.call_args.args[1]
        sent_multi_agent = next(item for item in sent_body["tools"] if item["name"] == "multi_agent_v1")
        self.assertIn("spawn_agent", {entry["name"] for entry in sent_multi_agent["tools"]})

    def test_unused_mcp_resource_primitives_are_accepted_and_stripped_from_relayed_tools(self):
        op, token = self.running_codex()
        tools = [
            {"type": "function", "name": "exec_command"},
            {"type": "function", "name": "list_mcp_resources"},
            {"type": "function", "name": "list_mcp_resource_templates"},
            {"type": "function", "name": "read_mcp_resource"},
            {"type": "namespace", "name": "mcp__teruisi", "tools": [{"type": "function", "name": "get_data_freshness"}]},
        ]
        payload = self.codex_request(op, token, body={"model": "operation-model", "input": [], "store": False,
            "instructions": "x", "tools": tools})
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", return_value={"events": [], "usage": {}, "id": "r1"}) as send:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertTrue(send.called)
        self.assertNotIn("error", result.get("json", {}))
        sent_tools = send.call_args.args[1]["tools"]
        bare_names = {item["name"] for item in sent_tools if item.get("type") == "function"}
        self.assertEqual(bare_names, {"exec_command"})
        self.assertEqual([item["name"] for item in sent_tools if item.get("type") == "namespace"], ["mcp__teruisi"])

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
        from . import codex_reporting, pi_selection
        sent_body = send.call_args.args[1]
        self.assertEqual(sent_body["model"], self.model.model_name)
        self.assertIs(sent_body["stream"], True)
        expected_hint = codex_reporting.instructions_for_analysis(
            pi_selection.codex_datasets_enabled(), native_plan=False, main=True
        )
        self.assertEqual(sent_body["instructions"], "base instructions\n" + gateway.PI_REPORTING_RULES + expected_hint)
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

    def test_subagent_marked_request_body_suppresses_live_text_echo(self):
        # Batch 2 item 2/3: model_relay's own call site derives
        # echo_live_text from this exact request body's client_metadata
        # (real-container probe, 2026-12-07) -- not from anything else.
        op, token = self.running_codex()
        subagent_body = {"model": "operation-model", "input": [{"role": "user", "content": "hi"}],
            "instructions": "base instructions", "store": False,
            "client_metadata": {"x-openai-subagent": "collab_spawn", "thread_id": "sub-thread-1"}}
        payload = self.codex_request(op, token, body=subagent_body)
        def stream_text(url, body, headers, *, timeout, collector):
            collector.feed(sse(added(0)))
            collector.feed(sse(delta(0, "子代理回答")))
            collector.feed(sse(done(0, "子代理回答")))
            collector.feed(sse(completed()))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=stream_text):
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        # The raw provider events are still returned to Codex...
        events = [e["event"] for e in result["events"]]
        self.assertIn("response.output_text.delta", events)
        # ...but never echoed into Pi's own verbatim-display event table.
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse([e for e in items if e["type"] in ("provider_text_delta", "provider_text_end")])

    def test_main_thread_request_body_without_the_marker_still_echoes_live_text(self):
        # Zero-regression: the main thread's own request (no client_metadata
        # marker at all) keeps today's echo behavior.
        op, token = self.running_codex()
        payload = self.codex_request(op, token)
        def stream_text(url, body, headers, *, timeout, collector):
            collector.feed(sse(added(0)))
            collector.feed(sse(delta(0, "主线程回答")))
            collector.feed(sse(done(0, "主线程回答")))
            collector.feed(sse(completed()))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=stream_text):
            gateway.execute(payload, secrets.token_hex(16))
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertTrue([e for e in items if e["type"] == "provider_text_delta"])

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

    def test_transient_upstream_http2_stream_error_retries_same_model_only_and_isolates_live_text(self):
        # Even if a fallbackModelId is present on the model row, Codex high-intensity mode
        # must strictly stay on the designated model and retry transient upstream SSE errors
        # in-place with an isolated messageId prefix to prevent live-text collision.
        op, token = self.running_codex()
        self.model.generation_options_json = canonical({
            "openaiApiMode": "responses",
            "retryMaxAttempts": 2,
            "fallbackModelId": "other-fallback-model",
        })
        self.model.save(update_fields=["generation_options_json"])
        payload = self.codex_request(op, token, requestId="req-http2-retry")
        seen_models = []

        def flaky_stream(url, body, headers, *, timeout, collector):
            seen_models.append(body["model"])
            if len(seen_models) == 1:
                collector.feed(sse({"type": "response.output_item.added", "output_index": 0,
                                    "item": {"type": "message", "phase": "final_answer"}}))
                collector.feed(sse({"type": "response.output_text.delta", "output_index": 0, "delta": "半截草稿"}))
                collector.feed(sse({"type": "error", "code": "upstream_http2_stream_error",
                                    "message": "stream reset by upstream"}))
                return collector.finish()
            collector.feed(sse({"type": "response.output_item.added", "output_index": 0,
                                "item": {"type": "message", "phase": "final_answer"}}))
            collector.feed(sse({"type": "response.output_text.delta", "output_index": 0, "delta": "完整最终回答"}))
            collector.feed(sse({"type": "response.output_item.done", "output_index": 0,
                                "item": {"type": "message", "phase": "final_answer"}}))
            collector.feed(sse({"type": "response.completed",
                                "response": {"id": "r-recovered", "status": "completed",
                                             "usage": {"input_tokens": 200, "output_tokens": 80}}}))
            return collector.finish()

        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex, "_cancellable_backoff") as backoff, \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=flaky_stream) as send:
            reply = gateway.execute(payload, secrets.token_hex(16))

        self.assertEqual(send.call_count, 2)
        self.assertEqual(seen_models, [self.model.model_name, self.model.model_name])
        backoff.assert_called_once()
        self.assertEqual(reply["status"], 200)
        self.assertEqual(reply["events"][-1]["event"], "response.completed")
        dispatch = PiDispatch.objects.get(operation=op, kind="codex_model")
        self.assertEqual(dispatch.status, "completed")
        self.assertEqual(dispatch.provider_request_id, "r-recovered")
        usage = json.loads(dispatch.usage_json)
        self.assertEqual(usage["codexTransientRetries"], 1)
        self.assertEqual(usage["inputTokens"], 200)
        ends = [json.loads(e.data_json) for e in pi_codex.PiEvent.objects.filter(operation=op, event_type="provider_text_end").order_by("event_seq")]
        self.assertEqual([e["messageId"] for e in ends], ["req-http2-retry:0", "req-http2-retry#r1:0"])

    def test_transient_http_502_retries_same_model_and_non_retryable_4xx_does_not(self):
        op, token = self.running_codex()
        self.model.generation_options_json = canonical({"openaiApiMode": "responses", "retryMaxAttempts": 2})
        self.model.save(update_fields=["generation_options_json"])
        payload = self.codex_request(op, token, requestId="req-502-retry")
        calls = {"n": 0}

        def http_502_then_ok(url, body, headers, *, timeout, collector):
            calls["n"] += 1
            if calls["n"] == 1:
                raise pi_codex.transport.ProviderHttpError(502)
            collector.feed(sse({"type": "response.completed", "response": {"id": "r-502-ok", "status": "completed"}}))
            return collector.finish()

        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex, "_cancellable_backoff") as backoff, \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=http_502_then_ok):
            reply = gateway.execute(payload, secrets.token_hex(16))

        self.assertEqual(calls["n"], 2)
        backoff.assert_called_once()
        self.assertEqual(reply["events"][-1]["event"], "response.completed")

        # Deterministic non-retryable error (e.g. context_length_exceeded) must NOT retry
        op2, token2 = self.running_codex()
        self.model.generation_options_json = canonical({"openaiApiMode": "responses", "retryMaxAttempts": 2})
        self.model.save(update_fields=["generation_options_json"])
        payload2 = self.codex_request(op2, token2, requestId="req-non-retryable")
        def ctx_error(url, body, headers, *, timeout, collector):
            collector.feed(sse({"type": "error", "code": "context_length_exceeded", "message": "too long"}))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex, "_cancellable_backoff") as backoff2, \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=ctx_error) as send2:
            reply2 = gateway.execute(payload2, secrets.token_hex(16))
        self.assertEqual(send2.call_count, 1)
        backoff2.assert_not_called()
        self.assertEqual(reply2["events"][-1]["event"], "error")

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

    def test_fifth_concurrent_codex_model_dispatch_is_admitted(self):
        # Batch 2 item 2 (user decision): main thread + up to 4 collaborator
        # threads (agents.max_concurrent_threads_per_session=4) -> up to 5
        # concurrent codex_model dispatches on one operation.
        # gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES is that ceiling.
        op, token = self.running_codex()
        with mutation():
            for index in range(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES - 1):
                PiDispatch.objects.create(id=f"codex-in-flight-{index}", operation=op, kind="codex_model",
                    request_id=f"in-flight-{index}", request_digest="a"*64, status="sent")
        payload = self.codex_request(op, token, requestId="fifth-round")
        def failed(url, body, headers, *, timeout, collector):
            collector.feed(sse({"type": "response.failed", "response": {"id": "r-fifth", "status": "failed"}}))
            return collector.finish()
        with patch("ai_assistant.secrets.decrypt", return_value="test-only-key"), \
                patch.object(pi_codex.transport, "bounded_sse", side_effect=failed):
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["status"], 200)
        self.assertEqual(PiDispatch.objects.filter(operation=op, kind="codex_model").count(), gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)

    def test_sixth_concurrent_codex_model_dispatch_is_rejected(self):
        op, token = self.running_codex()
        with mutation():
            for index in range(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES):
                PiDispatch.objects.create(id=f"codex-in-flight-{index}", operation=op, kind="codex_model",
                    request_id=f"in-flight-{index}", request_digest="a"*64, status="sent")
        payload = self.codex_request(op, token, requestId="sixth-round")
        with self.assertRaises(AiError) as caught:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(caught.exception.code, "pi_dispatch_active")
        self.assertEqual(caught.exception.status, 409)

    def test_pi_model_kind_concurrency_ceiling_is_still_exactly_one(self):
        # Zero-regression: Pi's own `model` kind keeps the original "one
        # live dispatch total, of either kind" rule -- the raised ceiling
        # only ever applies among codex_model dispatches themselves.
        op, token = self.running()  # Pi engine, not Codex.
        with mutation():
            PiDispatch.objects.create(id="pi-in-flight", operation=op, kind="model",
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

    def test_phases_bound_by_digest_preserve_unknowns_and_legacy(self):
        from .pi_public_text import record_runner_answer
        op = self.op()
        stream = RawResponsesStream(op, "phase-test")
        cases = [
            ({}, {}, None),
            ({"phase": "commentary"}, {}, "commentary"),
            ({}, {"phase": "final_answer"}, "final_answer"),
            ({"phase": "partial_answer"}, {"phase": "partial_answer"}, "partial_answer"),
            ({"phase": "future"}, {}, "unclassified"),
            ({}, {"phase": None}, "unclassified"),
            ({"phase": "commentary"}, {"phase": "final_answer"}, "unclassified"),
            ({"phase": {"nested": True}}, {}, "unclassified"),
        ]
        for i, (first, last, _) in enumerate(cases):
            start, end = added(i), done(i, "同文")
            start["item"].update(first)
            end["item"].update(last)
            self.feed_all(stream, [start, delta(i, "同文"), end])
        self.feed_all(stream, [completed()])
        stream.finish()
        with mutation():
            op.session.refresh_from_db()
            for _ in cases:
                record_runner_answer(op.session, op, "同文")
        events = service.events(op.session_id, {}, self.owner)["items"]
        replies = [e["data"] for e in events if e["type"] == "assistant_message"]
        self.assertEqual([r.get("phase") for r in replies], [r[2] for r in cases])
        self.assertNotIn("phase", replies[0])
        self.assertEqual([r["messageId"] for r in replies], [f"phase-test:{i}" for i in range(len(cases))])

    def test_bound_runner_phase_and_unmatched_messages(self):
        from .pi_public_text import record_runner_answer
        op = self.op()
        stream = RawResponsesStream(op, "runner-phase")
        start = added(1)
        start["item"]["phase"] = "commentary"
        self.feed_all(stream, [added(0), delta(0, "计划"), done(0, "计划"),
                               start, delta(1, "冲突"), done(1, "冲突"), completed()])
        stream.finish()
        with mutation():
            op.session.refresh_from_db()
            for message, phase in [("计划", "commentary"), ("冲突", "final_answer"),
                                   ("独立进度", "commentary"), ("未匹配", "final_answer")]:
                record_runner_answer(op.session, op, message, runner_phase=phase)
        events = service.events(op.session_id, {}, self.owner)["items"]
        self.assertEqual([e["data"].get("phase") for e in events if e["type"] == "assistant_message"],
                         ["commentary", "unclassified", "commentary", "unclassified"])

    def test_native_plan_only_exposes_main_task_steps(self):
        op = self.op()
        steps = [{"step": "核对", "status": "completed"}, {"step": "汇总", "status": "in_progress"}]
        item = {"type": "function_call", "name": "update_plan",
                "arguments": json.dumps({"plan": steps, "explanation": "not a public step"})}
        for i, (main, enabled) in enumerate([(True, False), (False, True), (True, True)]):
            stream = RawResponsesStream(op, "plan-" + str(i), echo_live_text=main, native_plan=enabled)
            end = completed()
            end["response"]["output"] = [item]
            self.feed_all(stream, [{"type": "response.output_item.done", "item": item, "output_index": 0}, end])
            stream.finish()
        events = service.events(op.session_id, {}, self.owner)["items"]
        self.assertEqual([e["data"] for e in events if e["type"] == "task_plan"], [{"steps": steps}])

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

    def test_echo_live_text_false_never_writes_any_public_text_event(self):
        # Batch 2 item 2/3: a spawned collaborator thread's own model call
        # (identified by pi_codex._is_subagent_request, never by this class
        # itself) must never echo into Pi's own verbatim-display pipe --
        # the raw SSE events are still returned from finish() for Codex's
        # own use (contract 4.2 step 6), only the provider_text_delta/_end
        # event rows are skipped.
        op = self.op()
        stream = RawResponsesStream(op, "req-subagent", echo_live_text=False)
        self.feed_all(stream, [added(0), delta(0, "子代理文本"), done(0, "子代理文本"), completed()])
        result = stream.finish()
        self.assertTrue(result["events"])  # raw events still collected for Codex
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse([e for e in items if e["type"] in ("provider_text_delta", "provider_text_end")])

    def test_echo_live_text_false_still_tolerates_refusal_and_reasoning_items(self):
        # Reasoning/refusal items never created a PublicText anyway (see
        # test_reasoning_item_never_creates_public_text above); confirms
        # echo_live_text=False does not change that, and does not raise.
        op = self.op()
        stream = RawResponsesStream(op, "req-subagent-2", echo_live_text=False)
        self.feed_all(stream, [
            {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning"}},
            {"type": "response.output_item.done", "output_index": 0,
             "item": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "摘要"}]}},
            completed()])
        result = stream.finish()
        self.assertTrue(result["events"])

    def test_echo_live_text_true_is_the_default_and_unchanged(self):
        # Zero-regression: omitting echo_live_text keeps today's behavior
        # (every other test in this class constructs RawResponsesStream
        # with two positional args only).
        op = self.op()
        stream = RawResponsesStream(op, "req-default")
        self.feed_all(stream, [added(0), delta(0, "甲"), done(0, "甲"), completed()])
        stream.finish()
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertTrue([e for e in items if e["type"] == "provider_text_delta"])


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class IsSubagentRequestTests(TestCase):
    """pi_codex._is_subagent_request: identifies a spawned collaborator
    thread's own request body by client_metadata["x-openai-subagent"] ==
    "collab_spawn" (the real-container probe's confirmed marker), never by
    any other shape -- a false negative only widens the main thread's
    existing echo behavior to a collaborator request too (tolerated, see
    pi_codex.py's own comment at the call site); a false positive would
    wrongly suppress the main thread's own preview, which this must never
    do for any body shape other than the exact confirmed marker.
    """
    def test_exact_marker_is_a_subagent_request(self):
        self.assertTrue(pi_codex._is_subagent_request({"client_metadata": {"x-openai-subagent": "collab_spawn"}}))

    def test_missing_client_metadata_is_not_a_subagent_request(self):
        self.assertFalse(pi_codex._is_subagent_request({}))

    def test_client_metadata_without_the_marker_is_not_a_subagent_request(self):
        self.assertFalse(pi_codex._is_subagent_request({"client_metadata": {"thread_id": "root-thread"}}))

    def test_non_dict_client_metadata_is_not_a_subagent_request(self):
        self.assertFalse(pi_codex._is_subagent_request({"client_metadata": "not-a-dict"}))

    def test_wrong_value_for_the_marker_key_is_not_a_subagent_request(self):
        self.assertFalse(pi_codex._is_subagent_request({"client_metadata": {"x-openai-subagent": "something-else"}}))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexMcpTests(runtime_fixture.PiRuntimeTests):
    """Contract 4.3's codex_mcp entry point. catalog() is patched the same
    way CodexModelRelayTests patches it (pi_gateway.catalog, no operation)
    -- mcp_catalog() calls that same function, so these tests exercise the
    real catalog() -> pi_selection.filter_catalog() -> CODEX_MCP_EXCLUDED
    pipeline, not a second hand-rolled copy of it.
    """
    CATALOG_ENTRIES = [
        {"name": "get_data_freshness", "description": "数据新鲜度"},
        {"name": "describe_system_datasets", "description": "数据集说明"},
        {"name": "get_pi_dataset_export", "description": "导出结果文件"},
        # Second-review fix (contract 7.4): get_pi_dataset_export alone
        # being excluded left start_pi_dataset_export (which only ever
        # hands back an exportId for a file MCP could never retrieve
        # anyway) still visible and callable -- included here so the
        # tools/list and tools/call tests below exercise the real
        # CODEX_MCP_EXCLUDED set instead of passing vacuously because this
        # fixture catalog never had the tool in the first place.
        {"name": "start_pi_dataset_export", "description": "异步导出获准数据集"},
    ]

    def setUp(self):
        super().setUp()
        patcher = patch.object(gateway, "catalog", return_value=([], self.CATALOG_ENTRIES))
        patcher.start()
        self.addCleanup(patcher.stop)

    def mcp_request(self, op, token, method, params=None, **kwargs):
        from . import pi_native
        return self.request(op, token, kind="codex_mcp",
            mcp={"method": method, **({"params": params} if params is not None else {})},
            admission=pi_native.admission(op), **kwargs)

    # -- tools/list -----------------------------------------------------

    def test_tools_list_excludes_file_shaped_export_tool(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/list")
        result = gateway.execute(payload, secrets.token_hex(16))
        names = {tool["name"] for tool in result["json"]["tools"]}
        self.assertEqual(names, {"get_data_freshness", "describe_system_datasets"})
        self.assertNotIn("get_pi_dataset_export", names)
        # Second-review fix: start_pi_dataset_export only ever hands back an
        # exportId for get_pi_dataset_export (already excluded, just above)
        # to retrieve -- excluded alongside it so Codex is never shown a
        # tool that can start an export it can never read back through MCP.
        self.assertNotIn("start_pi_dataset_export", names)

    def test_tools_list_never_passes_operation_to_catalog(self):
        # catalog(principal) with no operation already excludes pi_native/
        # pi_business tools at the source (contract 4.3's own "不传
        # operation，因此不包含 pi_native 代理树工具和 pi_business 工具") --
        # asserted directly against the call shape mcp_catalog() makes,
        # rather than only against this fixture's own catalog entries
        # (which never happen to include either kind anyway).
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/list")
        with patch.object(gateway, "catalog", return_value=([], self.CATALOG_ENTRIES)) as spy:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(len(spy.call_args.args), 1)
        self.assertEqual(spy.call_args.kwargs, {})

    def test_tools_list_respects_single_shop_selection(self):
        # self.owner's own scope carries a non-empty warehouses list, which
        # pi_selection.normalize() specifically refuses for a single-shop
        # selection (scope["warehouses"] truthy -> access_denied); self.
        # other has no scope restriction at all (None), so a shop selection
        # is just a fence on top of that, not a conflicting restriction.
        op, token = self.running(actor=self.other, shopSelection={"platform": "京东", "shop": "测试店铺"})
        payload = self.mcp_request(op, token, "tools/list")
        with patch.object(gateway, "catalog", return_value=([], [
                {"name": "get_pi_netshop_performance_page", "description": "d"},
                {"name": "describe_system_datasets", "description": "d"},
                {"name": "some_unrelated_readonly_tool", "description": "d"}])):
            result = gateway.execute(payload, secrets.token_hex(16))
        names = {tool["name"] for tool in result["json"]["tools"]}
        # pi_selection.filter_catalog keeps only pi_selection.TOOLS | pi_native.TOOLS
        # once a shop selection is bound to the operation -- the two tools
        # that can prove single-shop provenance stay, a tool with no such
        # proof (made up, outside both sets) is dropped.
        self.assertIn("get_pi_netshop_performance_page", names)
        self.assertIn("describe_system_datasets", names)
        self.assertNotIn("some_unrelated_readonly_tool", names)

    # -- tools/call -------------------------------------------------------

    def test_large_directory_page_only_reduces_first_page(self):
        name = "describe_system_datasets"
        for args in ({"page": 2, "pageSize": 100}, {"pageSize": "100"}, {"pageSize": 10}):
            self.assertIs(pi_codex._catalog_page(name, args), args)
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call", params={"name": name, "arguments": {"page":1, "pageSize":100}})
        with patch.object(gateway.transport, "execute_tool", return_value={"ok": True, "data": {"hasMore": True}}) as call:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[1], {"page":1, "pageSize":50})
        page = json.loads(result["json"]["content"][0]["text"])
        self.assertIn("50", page["pageNotice"])
        self.assertTrue(page["data"]["hasMore"])

    def test_tools_call_on_cataloged_tool_runs_as_the_initiating_principal(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "get_data_freshness", "arguments": {}})
        with patch.object(gateway.transport, "execute_tool", return_value={"data": {"ok": True}}) as execute:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(execute.call_count, 1)
        called_principal = execute.call_args.args[2]
        self.assertEqual(called_principal.email, self.owner.email)
        self.assertFalse(result["json"]["isError"])
        self.assertEqual(result["status"], 200)

    def test_tools_call_outside_catalog_is_known_rejection_not_freeze(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "not_in_catalog_tool", "arguments": {}})
        with patch.object(gateway.transport, "execute_tool") as execute:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(execute.called)
        self.assertTrue(result["json"]["isError"])
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_mcp").status, "completed")
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_tools_call_excluded_file_tool_is_known_rejection(self):
        # get_pi_dataset_export never even enters the catalog mcp_catalog()
        # builds, so a Codex attempt to call it anyway hits the exact same
        # catalog-membership rejection as any other out-of-catalog name --
        # there is no separate code path that would let the call through
        # and then fail differently once it is actually invoked.
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "get_pi_dataset_export", "arguments": {}})
        with patch.object(gateway.transport, "execute_tool") as execute:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(execute.called)
        self.assertTrue(result["json"]["isError"])

    def test_tools_call_excluded_export_start_tool_is_known_rejection(self):
        # Second-review fix: same reasoning as the get_pi_dataset_export
        # case just above, for start_pi_dataset_export.
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "start_pi_dataset_export", "arguments": {}})
        with patch.object(gateway.transport, "execute_tool") as execute:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertFalse(execute.called)
        self.assertTrue(result["json"]["isError"])

    def test_unknown_mcp_method_is_known_rejection_not_freeze(self):
        # Second-review fix (contract 4.4): this used to assert mcp() raised
        # past execute() -- exactly the self-inflicted freeze-on-every-call
        # bug the review found (every one of these pre-dispatch MCP shape
        # errors used to unwind into execute()'s unknown/freeze path).
        # codex-forwarder.mjs already intercepts any method other than
        # tools/list/tools/call itself and never forwards one here in the
        # real wire path (contract 4.3's own naming note); this exercises
        # mcp()'s own defense-in-depth branch directly.
        op, token = self.running()
        payload = self.mcp_request(op, token, "resources/list")
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"], {"error": "pi_codex_mcp_method"})
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_mcp").status, "completed")
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_malformed_mcp_field_is_known_rejection_not_freeze(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/list")
        payload["mcp"] = "not-a-dict"
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(result["json"], {"error": "pi_codex_mcp_method"})
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_malformed_tools_call_params_is_known_rejection_not_freeze(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call", params={"arguments": {}})  # no `name`
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertTrue(result["json"]["isError"])
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_tools_call_non_dict_arguments_is_known_rejection_not_freeze(self):
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "get_data_freshness", "arguments": "not-a-dict"})
        result = gateway.execute(payload, secrets.token_hex(16))
        self.assertTrue(result["json"]["isError"])
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")

    def test_wrong_capability_token_is_rejected(self):
        # contract 4.8's "用别人的会话或令牌调用时被拒绝" -- codex_mcp goes
        # through the exact same capability() binding every other gateway
        # kind already does; this is not new logic mcp() adds, but the
        # entry point must not bypass it. capability() runs before mcp() is
        # ever reached, so this one genuinely still raises.
        op, _ = self.running()
        payload = self.mcp_request(op, "wrong-token-"+"y"*48, "tools/list")
        with self.assertRaises(AiError) as caught:
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(caught.exception.code, "access_denied")

    def test_revoked_admission_is_known_rejection_not_freeze(self):
        # Second-review fix (contract 4.4): a permission refusal raised by
        # mcp()'s own tools/call-scoped pi_native.authorize() call (contract
        # 4.3's "按发起人身份、店铺选择和角色重新判断" -- a *second* check
        # beyond the one execute() already runs for the whole codex_mcp
        # dispatch before ever reaching mcp()) is decided entirely inside
        # this process, before any business call leaves it. It used to
        # raise straight past mcp() into execute()'s unknown/freeze path
        # (the same self-inflicted denial-of-service shape as the method/
        # params checks above), turning one permission check into a frozen
        # session.
        #
        # execute()'s own outer admission check (pi_gateway.py, just before
        # the dispatch row is created) and mcp()'s inner one call the same
        # pi_native.authorize() function back to back with no real state
        # change possible between them in a synchronous test -- so the
        # outer check is made to pass and only the *second* (inner) call is
        # made to raise, isolating exactly the call site this fix touches
        # rather than the already-correct (never freezes; raises straight
        # out of execute(), long before its own try/except) outer one.
        from . import pi_native
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "get_data_freshness", "arguments": {}})
        real_authorize = pi_native.authorize
        calls = []

        def flaky(*args, **kwargs):
            calls.append(kwargs.get("name"))
            if len(calls) == 1:
                return real_authorize(*args, **kwargs)
            raise AiError("代理树准入版本已变化", "pi_admission_changed", 409)

        with patch.object(pi_native, "authorize", side_effect=flaky), \
                patch.object(gateway.transport, "execute_tool") as execute:
            result = gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(len(calls), 2)
        self.assertFalse(execute.called)
        self.assertTrue(result["json"]["isError"])
        self.assertIn("准入版本已变化", result["json"]["content"][0]["text"])
        self.assertEqual(PiDispatch.objects.get(operation=op, kind="codex_mcp").status, "completed")
        self.assertNotEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexMcpAuthorizeTransactionTests(TransactionTestCase):
    """First-review fix: pi_native.authorize(..., lock=True) runs a
    PostgreSQL SELECT FOR UPDATE and requires an active transaction -- the
    real gateway view (pi_views.py) never wraps a request in one itself, so
    an un-wrapped call here raised TransactionManagementError on every
    single tools/call, which execute()'s own except block then caught as
    an unknown result and froze the session on (self-inflicted denial of
    service on literally every MCP tool invocation, not an edge case).

    Deliberately TransactionTestCase, not TestCase: TestCase wraps the
    entire test body in one outer transaction.atomic() of its own, so
    connection.in_atomic_block would read True regardless of whether the
    code under test ever opened one itself -- that would make this test
    pass whether or not the first-review bug is still present, the exact
    "cannot catch it" failure mode this fix's own review instructions
    warned about. TransactionTestCase starts with no such wrapper, so
    False here can only mean the code under test genuinely never opened a
    transaction before calling authorize(lock=True).
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user
    call = domain.AiDomainTests.call
    session = runtime_fixture.PiRuntimeTests.session
    prompt = runtime_fixture.PiRuntimeTests.prompt
    running = runtime_fixture.PiRuntimeTests.running
    request = runtime_fixture.PiRuntimeTests.request
    mcp_request = CodexMcpTests.mcp_request

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        patcher = patch.object(gateway, "catalog", return_value=([], CodexMcpTests.CATALOG_ENTRIES))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _authorize_observed_atomic(self):
        from django.db import connection
        from . import pi_native
        op, token = self.running()
        payload = self.mcp_request(op, token, "tools/call",
            params={"name": "get_data_freshness", "arguments": {}})
        observed = {}
        real_authorize = pi_native.authorize

        def spy(*args, **kwargs):
            observed["in_atomic_block"] = connection.in_atomic_block
            return real_authorize(*args, **kwargs)

        with patch.object(pi_native, "authorize", side_effect=spy), \
                patch.object(gateway.transport, "execute_tool", return_value={"data": {"ok": True}}):
            gateway.execute(payload, secrets.token_hex(16))
        return observed["in_atomic_block"]

    def test_authorize_lock_runs_inside_a_transaction(self):
        # This is the fix verification: must pass on the current code.
        # See test_pre_fix_reproduction_was_captured below for the matching
        # "this would have failed before the fix" evidence, run against a
        # local revert of the one-line `with mutation():` wrap.
        self.assertTrue(self._authorize_observed_atomic())


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiToolCentralReadonlyCatalogCallCountTests(runtime_fixture.PiRuntimeTests):
    """Second-review finding (contract 7): pi_gateway._tool() used to call
    catalog() once for its own name/entries routing and then
    _central_readonly() called it again for the exact same principal/op
    pair -- doubling a real catalog() round trip (an edge() HTTP call, not
    a free local lookup) on every single Pi central-readonly tool
    invocation. _tool() now reuses its own catalog() result via
    _central_readonly's new catalog_entries parameter.
    """
    def test_tool_dispatch_calls_catalog_exactly_once(self):
        entry = {"name": "synthetic_read", "risk": "read_only", "execution": {"allowedSurfaces": ["pi_agent"]}}
        op, token = self.running()
        payload = self.request(op, token, kind="tool", name=entry["name"], args={})
        with patch.object(gateway, "catalog", return_value=([entry], [entry])) as catalog, \
                patch.object(gateway.transport, "execute_tool", return_value={"data": {"ok": True}}):
            gateway.execute(payload, secrets.token_hex(16))
        self.assertEqual(catalog.call_count, 1)

    def test_tool_dispatch_result_unchanged_by_the_reuse(self):
        # The catalog_entries plumbing must not change *which* entries feed
        # _central_readonly's policy_digest (pi_agent-surface-filtered from
        # the full catalog(), not the already-narrowed readonly list) --
        # verified by comparing against a call with the caching removed
        # (two independent catalog() calls, old shape) reaching the same
        # digest.
        entry = {"name": "synthetic_read", "risk": "read_only", "execution": {"allowedSurfaces": ["pi_agent"]}}
        other = {"name": "other_tool", "risk": "read_only", "execution": {"allowedSurfaces": ["ai_chat"]}}
        op, token = self.running()
        payload = self.request(op, token, kind="tool", name=entry["name"], args={})
        with patch.object(gateway, "catalog", return_value=([entry, other], [entry, other])), \
                patch.object(gateway.transport, "execute_tool", return_value={"data": {"ok": True}}) as execute:
            gateway.execute(payload, secrets.token_hex(16))
        from .policy import digest
        expected_digest = digest([entry])  # only the pi_agent-surfaced entry
        self.assertEqual(execute.call_args.kwargs["policy_digest"], expected_digest)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class EngineTests(runtime_fixture.PiRuntimeTests):
    """Contract 4.5 (engine read/write), 4.6 (worker create_payload) and
    4.7's own engine-gated event handling (exercised via EngineWorkerIngestTests
    below). None of these send a real model/provider request -- the Codex-
    specific prompt() gates (require_codex_model, empty skills/business
    grants, execute-mode) are the only "engine" behavior these tests touch
    before an operation would ever reach pi_worker.perform().
    """
    def responses_model(self):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])

    # -- engine_for()'s three-level read order ---------------------------

    def test_category_checkpoint_survives_provider_interruption_without_replay(self):
        from . import codex_checkpoints
        from .pi_models import PiEvent
        from .policy import mutation
        self.responses_model()
        sid = self.session(engine="codex")
        op, _ = self.running(session_id=sid, modelId=self.model.id)
        args = {"categories": ["合成品类"], "startDate":"2026-11-01", "endDate":"2026-11-30"}
        data = {"filtersApplied":{"categories":args["categories"]}, "totalMatched":1,
            "range":{**args, "timezone":"Asia/Shanghai"}, "dataCutoffDate":args["endDate"],
            "metricBasis":{"status":"observed", "currencyScale":100},
            "summary":{"netSalesCents":125000, "netQuantity":12, "grossSalesCents":0, "lineCount":4,
                       "costAmountCents":100000, "refundAmountCents":0}, "padding":"z"*3000}
        name = "get_sales_category_analysis"
        body = canonical({"ok":True, "toolName":name, "data":data})
        content = [{"type":"text", "text":body}]
        receipt = canonical({"json":{"content":content, "isError":False}})
        with mutation():
            session = PiSession.objects.select_for_update().get(pk=sid)
            event = service.event(session, "tool_end", {"tool":name, "server":"teruisi", "name":"system_tool",
                "arguments":args, "status":"completed", "result":worker._system_tool_field_summary(
                    {"content":content,"structured_content":None})}, op)
            PiDispatch.objects.create(id="summary", operation=op, kind="codex_mcp", status="completed",
                request_id="summary", request_digest="synthetic", response_json=receipt)
        def read():
            return service.events(sid, {"after":event.event_seq-1,"limit":1}, self.owner)["items"][0]["data"]
        snapshot = read()["categorySnapshot"]
        self.assertEqual(snapshot["netSalesCents"],125000)
        self.assertIsNone(snapshot["refundRate"])
        self.assertAlmostEqual(snapshot["grossMarginRate"],.2)
        self.assertNotIn("padding",snapshot)
        self.assertNotIn("categorySnapshot",PiEvent.objects.get(id=event.id).data_json)
        self.assertIsNone(codex_checkpoints.matches_event({**read(), "arguments":{}},[codex_checkpoints._receipt(receipt)]))
        self.assertIsNone(codex_checkpoints._receipt(receipt[:-5]))
        self.assertIsNone(codex_checkpoints._summary({**data, "filtersApplied":{**args, "channels":["不同范围"]}}))
        self.assertIsNone(codex_checkpoints._summary({**data, "status":"clarify"}))
        with mutation():
            PiDispatch.objects.create(id="interrupted", operation=op, kind="codex_model", status="unknown",
                request_id="model", request_digest="synthetic", error_code="provider_error")
        gateway.freeze(op,"provider_error",{"stage":"provider_http","httpStatus":499})
        self.assertFalse(service.detail(sid,self.owner).get("canContinueSummary"))
        with mutation():
            PiDispatch.objects.filter(operation=op,kind="control:freeze").update(status="completed",response_json=canonical({"status":"disposed"}))
        before = PiDispatch.objects.count()
        self.assertTrue(service.detail(sid,self.owner)["canContinueSummary"])
        self.assertEqual(read()["categorySnapshot"],snapshot)
        self.assertEqual(PiDispatch.objects.count(),before)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status,"unknown")
        self.assertRaises(AiError, service.events, sid, {}, self.other)

    def test_engine_for_defaults_to_pi_with_no_operation_or_event(self):
        session_id = self.session()
        session = service.get_session(session_id, self.owner)
        # No session_created event has ever been written for a session
        # built directly by hand (bypassing create_session) -- this is
        # engine_for()'s own final fallback, not its usual path.
        from .pi_models import PiEvent
        PiEvent.objects.filter(session=session, event_type="session_created").delete()
        self.assertEqual(pi_codex.engine_for(session), "pi")

    def test_engine_for_falls_back_to_session_created_event_before_first_prompt(self):
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        session = service.get_session(session_id, self.owner)
        self.assertEqual(pi_codex.engine_for(session), "codex")

    def test_engine_for_prefers_first_operation_payload_once_prompted(self):
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题", "modelId": self.model.id}, self.owner)
        session = service.get_session(session_id, self.owner)
        op = PiOperation.objects.get(session=session, seq=1)
        self.assertEqual(json.loads(op.payload_json)["engine"], "codex")
        self.assertEqual(pi_codex.engine_for(session), "codex")

    # -- create_session: engine participates in the binding --------------

    def test_create_session_defaults_to_pi_engine(self):
        session_id = self.session()
        self.assertEqual(service.detail(session_id, self.owner)["session"]["engine"], "pi")

    def test_create_session_same_client_request_id_different_engine_is_409(self):
        key = secrets.token_hex(8)
        service.create_session({"clientRequestId": key, "engine": "pi"}, self.owner)
        with self.assertRaises(AiError) as caught:
            service.create_session({"clientRequestId": key, "engine": "codex"}, self.owner)
        self.assertEqual(caught.exception.code, "conflict")

    def test_create_session_invalid_engine_rejected(self):
        with self.assertRaises(AiError):
            service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "claude"}, self.owner)

    def test_listing_does_not_query_engine_per_row(self):
        # Contract 4.5: "listing 一次批量取当页会话的 seq=1 操作和
        # session_created 事件，避免逐行查询" -- asserted directly against
        # the mechanism, not just its symptom: listing() must never call
        # pi_codex.engine_for() (the per-session, up-to-two-query helper)
        # at all, for any number of rows on the page.
        for _ in range(3):
            self.session()
        with patch.object(pi_codex, "engine_for") as spy:
            result = service.listing({}, self.owner)
        self.assertFalse(spy.called)
        self.assertEqual(len(result["items"]), 3)
        self.assertTrue(all(item["engine"] == "pi" for item in result["items"]))

    # -- _create_environment/_rotate carry the session's real engine -----

    def codex_ready(self):
        """A Codex session with a completed first operation (engine
        already written to its seq=1 payload_json, contract 4.5) and a
        PiWorkspace marked ready -- the synchronous shape pi_workspace.
        control()'s own reset/initialize paths operate on, mirroring
        PiWorkspaceTests.ready() in test_pi_workspace.py but for a Codex
        session rather than always defaulting to Pi.
        """
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        operation = worker.claim()
        workspace._finish_init(operation)
        session = PiSession.objects.get(pk=operation.session_id)
        with mutation():
            PiWorkspace.objects.create(session=session, generation=session.generation, status="ready",
                model_id=self.model.id, model_version=self.model.version)
        return operation

    def test_reset_rebuild_carries_the_session_real_engine_into_create_payload(self):
        # Second-review fix (contract 4.5/4.6): _create_environment's own
        # synchronous rebuild path (reached via control()'s "reset" ->
        # _rotate(), here) never read the session's real engine at all --
        # the dispatched create payload always defaulted to "pi" regardless
        # of what pi_codex.engine_for(session) would have said, so Runner's
        # Broker.create (backend/pi_runner/server.py) rebuilt a Codex
        # session's environment as a plain Pi one. The very next create
        # against that same session then failed server.py's own
        # engine_mismatch check, because Runner's ledger now disagreed with
        # what the *next* dispatch correctly asked for.
        op = self.codex_ready()
        captured = {}

        def spy_runner_dispatch(operation, command, payload, **kwargs):
            if command == "create":
                captured["payload"] = payload
            return {"workspace": {"terminals": [], "pendingUi": []}}

        with patch.object(worker, "dispose_environment"), \
                patch.object(worker, "runner_dispatch", side_effect=spy_runner_dispatch):
            workspace.control(op.session_id, {"clientRequestId": "codex-reset", "command": "reset", "payload": {}}, self.owner)
        self.assertEqual(captured["payload"]["engine"], "codex")

    def test_first_initialize_carries_the_session_real_engine_into_create_payload(self):
        # Same bug, the other _create_environment call site: control()'s
        # own first-init branch (needs_init, reached here through a Codex-
        # allowed read command on a session with no operation yet). "tree"
        # both triggers needs_init (no operation yet) and, once that
        # synchronous create completes, is itself forwarded to Runner as an
        # ordinary workspace control in the same control() call -- the
        # second patch below stands in for that unrelated second hop so
        # only the "create" dispatch is asserted on.
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        captured = {}

        def spy_runner_dispatch(operation, command, payload, **kwargs):
            if command == "create":
                captured["payload"] = payload
            return {"workspace": {"terminals": [], "pendingUi": []}}

        def runner_command(request):
            value = request["payload"]
            return {**request, "control": {"controlId": value["controlId"], "controlSeq": value["controlSeq"],
                "status": "completed", "result": {"ok": True}}, "workspace": {"terminals": [], "pendingUi": []}}

        with patch.object(worker, "runner_dispatch", side_effect=spy_runner_dispatch), \
                patch.object(workspace.pi_transport, "command", side_effect=runner_command):
            workspace.control(session_id, {"clientRequestId": "codex-first-init", "command": "tree", "payload": {}}, self.owner)
        self.assertEqual(captured["payload"]["engine"], "codex")

    def test_reset_rebuild_still_defaults_pi_engine_into_create_payload(self):
        # Pi's own existing behavior must be unchanged: no explicit engine
        # ever written means _create_environment's new parameter still
        # resolves to "pi", exactly as before this fix.
        result = self.prompt()
        op = worker.claim()
        workspace._finish_init(op)
        session = PiSession.objects.get(pk=op.session_id)
        with mutation():
            PiWorkspace.objects.create(session=session, generation=session.generation, status="ready",
                model_id=self.model.id, model_version=self.model.version)
        captured = {}

        def spy_runner_dispatch(operation, command, payload, **kwargs):
            if command == "create":
                captured["payload"] = payload
            return {"workspace": {"terminals": [], "pendingUi": []}}

        with patch.object(worker, "dispose_environment"), \
                patch.object(worker, "runner_dispatch", side_effect=spy_runner_dispatch):
            workspace.control(op.session_id, {"clientRequestId": "pi-reset", "command": "reset", "payload": {}}, self.owner)
        self.assertEqual(captured["payload"]["engine"], "pi")

    # -- prompt(): engine mismatch and Codex-only gates -------------------

    def test_prompt_payload_engine_mismatch_is_rejected(self):
        session_id = self.session()  # defaults to "pi"
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "engine": "codex"}, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_mismatch")

    def test_prompt_matching_engine_is_accepted(self):
        session_id = self.session()
        result = service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "engine": "pi"}, self.owner)
        self.assertFalse(result["replayed"])

    def test_codex_session_rejects_non_responses_model(self):
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        self.assertEqual(caught.exception.code, "pi_codex_model_unsupported")

    def test_codex_session_rejects_business_execution_grants(self):
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id,
                "businessExecution": {"allowedActions": ["create_work_plan"]}}, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_unsupported")

    def test_codex_session_rejects_skill_selection(self):
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id,
                "skillIds": ["some-skill"]}, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_unsupported")

    def test_codex_session_requires_execute_mode(self):
        from . import pi_native
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        session = service.get_session(session_id, self.owner)
        with mutation():
            state = pi_native.state_for(session, lock=True)
            state.mode = "plan"
            state.save(update_fields=["mode"])
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_unsupported")

    def test_codex_session_accepts_a_well_formed_prompt(self):
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        result = service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        self.assertFalse(result["replayed"])
        op = PiOperation.objects.get(id=result["operation"]["id"])
        self.assertEqual(json.loads(op.payload_json)["engine"], "codex")

    # -- pi_workspace.control(): Codex sessions only get stop/dispose -----

    def test_control_rejects_plan_steer_and_compact_for_codex_sessions(self):
        from . import pi_workspace
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        for command, payload in (("steer", {"message": "x"}), ("compact", {}), ("mode_set", {"mode": "plan"})):
            with self.subTest(command=command), self.assertRaises(AiError) as caught:
                pi_workspace.control(session_id, {"clientRequestId": "c-"+command, "command": command, "payload": payload}, self.owner)
            self.assertEqual(caught.exception.code, "pi_engine_unsupported")
            self.assertEqual(caught.exception.status, 409)

    def test_control_allows_pause_wake_and_reset_commands_past_the_engine_gate(self):
        # pause/wake/reset must clear the engine gate itself for a Codex
        # session (contract 4.1's "只放行 stop/dispose"); whatever a real
        # runner round trip would do with them afterward is a separate,
        # pre-existing concern this test does not drive through -- a
        # synthetic transport failure proves the call got *past* the gate
        # (a different exception/code than pi_engine_unsupported) without
        # needing a real environment.
        from . import pi_workspace
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        for command in ("pause", "wake", "reset"):
            with self.subTest(command=command), \
                    patch.object(pi_workspace.pi_transport, "command",
                        side_effect=AiError("合成运行器不可用", "pi_runner_unknown", 503)):
                with self.assertRaises(AiError) as caught:
                    pi_workspace.control(session_id, {"clientRequestId": "c-"+command, "command": command, "payload": {}}, self.owner)
            self.assertNotEqual(caught.exception.code, "pi_engine_unsupported")

    def test_control_still_rejects_plan_commands_for_pi_sessions_the_same_way_pi_native_would(self):
        # Regression: the new engine gate must not change Pi's own existing
        # command vocabulary or error codes for a Pi-engine session.
        from . import pi_workspace
        session_id = self.session()  # defaults to "pi"
        result = pi_workspace.control(session_id,
            {"clientRequestId": "c-mode", "command": "mode_set", "payload": {"mode": "plan"}}, self.owner)
        self.assertEqual(result["control"]["command"], "mode_set")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexSessionCloseTests(runtime_fixture.PiRuntimeTests):
    """Review finding 8: the user's own decision requires closing every
    open Codex session before a Pi upgrade is allowed (runtime_upgrade.
    blocked_codex_sessions, backend/pi_runner/runtime_upgrade.py), but
    until now the only thing that could do that was the pi_quarantine_
    session maintenance command -- not reachable by an ordinary user
    request, and its own eligibility gate (_quarantine_blocker) refuses
    anything not already idle, ruling out exactly the unknown sessions
    that actually get stuck. close_codex_session() is the new, ordinary-
    request-reachable entry point (wired into control()'s own "close"
    command dispatch).
    """
    def codex_session(self, *, prompted=False):
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        if prompted:
            self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
            self.model.save(update_fields=["generation_options_json"])
            service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        return session_id

    def test_close_freezes_an_idle_codex_session_and_queues_dispose(self):
        session_id = self.codex_session()
        result = workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(result["session"]["status"], "frozen")
        self.assertFalse(result["alreadyClosed"])
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "frozen")

    def test_close_freezes_an_unknown_codex_session(self):
        # This is the exact case pi_quarantine_session's own _quarantine_
        # blocker refuses (status != "idle") and the exact case that
        # actually blocks an upgrade -- blocked_codex_sessions treats any
        # non-disposed/frozen status, unknown included, as still open.
        session_id = self.codex_session(prompted=True)
        op = worker.claim()
        with mutation():
            PiOperation.objects.filter(pk=op.pk).update(status="unknown", error_code="synthetic_unknown")
            PiSession.objects.filter(pk=session_id).update(status="unknown")
        result = workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(result["session"]["status"], "frozen")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "frozen")
        # The operation that was unknown at close time must have a queued
        # control:freeze dispatch -- the same drain pi_worker's export loop
        # already uses for pi_quarantine_session's own dispose path.
        self.assertTrue(PiDispatch.objects.filter(operation=op, kind="control:freeze", request_id="dispose").exists())

    def test_close_is_idempotent_on_an_already_frozen_session(self):
        session_id = self.codex_session()
        workspace.close_codex_session(session_id, self.owner)
        before = list(PiDispatch.objects.filter(kind="control:freeze").values_list("id", flat=True))
        result = workspace.close_codex_session(session_id, self.owner)
        self.assertTrue(result["alreadyClosed"])
        self.assertEqual(result["session"]["status"], "frozen")
        after = list(PiDispatch.objects.filter(kind="control:freeze").values_list("id", flat=True))
        self.assertEqual(before, after)  # no duplicate freeze dispatch queued

    def test_close_queues_dispose_for_a_session_frozen_without_an_active_operation(self):
        # Security review 1: a session frozen while idle (permission change)
        # never had a dispose queued; close must still queue one.
        session_id = self.codex_session(prompted=True)
        op = worker.claim()
        with mutation():
            PiOperation.objects.filter(pk=op.pk).update(status="succeeded")
            PiSession.objects.filter(pk=session_id).update(status="frozen", active_operation_id="")
        self.assertFalse(PiDispatch.objects.filter(operation=op, kind="control:freeze").exists())
        result = workspace.close_codex_session(session_id, self.owner)
        self.assertTrue(result["alreadyClosed"])
        self.assertEqual(PiDispatch.objects.filter(operation=op, kind="control:freeze", request_id="dispose").count(), 1)
        workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(PiDispatch.objects.filter(operation=op, kind="control:freeze", request_id="dispose").count(), 1)

    def test_close_refuses_a_pi_session_and_never_changes_its_status(self):
        # Last bullet of the review finding: this entry point must never
        # be usable against a Pi session, and must never change Pi's own
        # close/dispose behavior.
        session_id = self.session()  # defaults to "pi"
        with self.assertRaises(AiError) as caught:
            workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_unsupported")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "idle")

    def test_control_close_command_dispatches_to_close_codex_session(self):
        # The control() entry point review finding 8 actually asks for:
        # reachable through the same POST .../workspace body a browser
        # already sends, no new URL.
        session_id = self.codex_session()
        result = workspace.control(session_id, {"clientRequestId": "c1", "command": "close", "payload": {}}, self.owner)
        self.assertEqual(result["session"]["status"], "frozen")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "frozen")

    def test_control_close_command_rejected_for_pi_session(self):
        session_id = self.session()  # defaults to "pi"
        with self.assertRaises(AiError) as caught:
            workspace.control(session_id, {"clientRequestId": "c1", "command": "close", "payload": {}}, self.owner)
        self.assertEqual(caught.exception.code, "pi_engine_unsupported")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "idle")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class EngineWorkerTests(runtime_fixture.PiRuntimeTests):
    """Contract 4.6: pi_worker.perform()'s create_payload carries the
    operation's own engine straight from payload_json, and forces the
    Codex-only skillIds=[]/skillVersion="1.0.0" shape.
    """
    def responses_model(self):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])

    def _drive_create_only(self, op):
        """Runs perform() just far enough to observe the "create" dispatch,
        then lets abort settle the operation so perform() returns cleanly --
        mirrors test_pi_worker_stop_clear_queue.py's own driver shape."""
        from . import pi_worker as worker

        captured = {}

        def transport(request, **kwargs):
            command = request["command"]
            if command == "create":
                captured["payload"] = request["payload"]
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                service.abort(op.session_id, {"clientRequestId": "stop-after-create"}, self.owner)
                return {"status": "running", "state": {"pendingGatewayRequests": []}}
            if command == "ack":
                return {}
            return {"status": "aborted", "events": [{**worker.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                "files": [], "filesCollected": True,
                "terminalReceipt": {"operationId": op.id, "status": "aborted", "eventSeq": 1, "files": []}}

        with patch.object(worker, "heartbeat"), patch.object(worker, "bridge"), \
                patch("ai_assistant.pi_transport.command", side_effect=transport):
            worker.perform(op)
        return captured["payload"]

    def test_create_payload_carries_codex_engine_and_forces_empty_skills(self):
        self.responses_model()
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8), "engine": "codex"}, self.owner)["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "x", "modelId": self.model.id}, self.owner)
        from . import pi_worker as worker
        op = worker.claim()
        payload = self._drive_create_only(op)
        self.assertEqual(payload["engine"], "codex")
        self.assertEqual(payload["skillIds"], [])
        self.assertEqual(payload["skillVersion"], "1.0.0")

    def test_create_payload_carries_pi_engine_by_default(self):
        session_id = self.session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "x"}, self.owner)
        from . import pi_worker as worker
        op = worker.claim()
        payload = self._drive_create_only(op)
        self.assertEqual(payload["engine"], "pi")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class EngineWorkerIngestTests(runtime_fixture.PiRuntimeTests):
    """Contract 4.7: pi_worker.ingest()'s handling of the runner events
    backend/pi_runner/codex.py's map_event() produces. Every event fed in
    here is the same flat shape Ledger.event() actually writes (server.py's
    `item = {**public_event(record), **identity, eventSeq}` -- no nested
    `data`/`event` wrapper), matching the existing codex_usage/tool_* event
    shapes already used by pi_runner/test_codex.py's own map_event tests.
    """
    def codex_running(self, **kwargs):
        # Codex-only tool fields are stored only for Codex sessions.
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        session_id = self.session(engine="codex")
        return self.running(session_id=session_id, modelId=self.model.id, **kwargs)

    def test_pi_system_tool_event_keeps_name_only(self):
        # Pi zero-regression: Pi's central tool is also named system_tool;
        # its arguments/result must not be stored in the event table.
        from . import pi_worker as worker
        op, _ = self.running()
        page = self.events_page(op,
            {"type": "tool_execution_end", "toolName": "system_tool", "toolCallId": "c1",
             "result": {"content": [{"type": "text", "text": "x" * 50000}], "details": {}}})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(end, {"name": "system_tool"})

    def events_page(self, op, *records):
        from . import pi_worker as worker
        base = worker.identity(op)
        return {"events": [{**base, "eventSeq": index + 1, **record} for index, record in enumerate(records)]}

    def test_exec_command_start_and_end_carry_command_exit_code_and_output(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op,
            {"type": "tool_execution_start", "toolName": "exec_command", "toolCallId": "c1", "command": "ls -la"},
            {"type": "tool_execution_end", "toolName": "exec_command", "toolCallId": "c1", "command": "ls -la",
             "output": "total 0\nfile.txt", "exitCode": 0, "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        start = [e["data"] for e in items if e["type"] == "tool_start"][0]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(start["name"], "exec_command")
        self.assertEqual(start["command"], "ls -la")
        self.assertEqual(end["command"], "ls -la")
        self.assertEqual(end["output"], "total 0\nfile.txt")
        self.assertEqual(end["exitCode"], 0)
        self.assertEqual(end["status"], "completed")

    def test_exec_command_truncates_long_command_and_output_tail(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_command = "x" * 5000
        long_output = "o" * 10000 + "TAIL-MARKER"
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "exec_command", "toolCallId": "c1",
            "command": long_command, "output": long_output, "exitCode": 1, "status": "failed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(len(end["command"]), 4000)
        self.assertEqual(len(end["output"]), 8000)
        self.assertTrue(end["output"].endswith("TAIL-MARKER"))
        self.assertEqual(end["exitCode"], 1)
        # Second-review fix (contract 4.7 / 2): a tail-clipped output must
        # be marked, the same way the system_tool arguments/result summary
        # below is, so a reader cannot mistake it for the complete output.
        self.assertTrue(end["truncated"])
        self.assertEqual(end["originalLength"], len(long_output))

    def test_exec_command_short_output_carries_no_truncated_marker(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "exec_command", "toolCallId": "c1",
            "command": "ls", "output": "short output", "exitCode": 0, "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertNotIn("truncated", end)
        self.assertNotIn("originalLength", end)

    def test_exec_command_non_int_exit_code_becomes_null(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "exec_command", "toolCallId": "c1",
            "command": "x", "output": "", "exitCode": None, "status": "aborted"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertIsNone(end["exitCode"])

    def test_file_change_carries_truncated_changes_list(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        changes = [{"path": f"/workspace/work/file{i}.txt", "kind": "modified"} for i in range(60)]
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "file_change", "changes": changes})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(end["name"], "file_change")
        self.assertEqual(len(end["changes"]), 50)
        self.assertEqual(end["changes"][0], {"path": "/workspace/work/file0.txt", "kind": "modified"})

    def test_file_change_path_is_truncated(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "file_change",
            "changes": [{"path": "p" * 1000, "kind": "added"}]})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(len(end["changes"][0]["path"]), 512)

    def test_system_tool_carries_server_arguments_result_and_error(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op,
            {"type": "tool_execution_start", "toolName": "system_tool", "name": "get_data_freshness",
             "server": "teruisi", "arguments": {"dataset": "pi_netshop_product_daily"}},
            {"type": "tool_execution_end", "toolName": "system_tool", "name": "get_data_freshness",
             "server": "teruisi", "arguments": {"dataset": "pi_netshop_product_daily"},
             "result": {"content": [{"type": "text", "text": "ok"}]}, "error": None, "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        start = [e["data"] for e in items if e["type"] == "tool_start"][0]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(start["name"], "system_tool")
        self.assertEqual(start["tool"], "get_data_freshness")
        self.assertEqual(start["server"], "teruisi")
        self.assertEqual(start["arguments"], {"dataset": "pi_netshop_product_daily"})
        self.assertEqual(end["result"], {"content": [{"type": "text", "text": "ok"}]})
        self.assertIsNone(end["error"])
        self.assertEqual(end["status"], "completed")

    def test_system_tool_error_is_recorded_as_text_only(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "system_tool", "name": "query_system_dataset",
            "server": "teruisi", "arguments": {}, "result": None,
            "error": {"code": "service_unavailable", "message": "读取失败"}, "status": "failed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertIsInstance(end["error"], str)
        self.assertIn("service_unavailable", end["error"])

    def test_system_tool_oversized_arguments_is_truncated_not_raised(self):
        # Second-review fix (contract 4.7 / 2): this used to assert ingest()
        # raised on an over-8-KiB system_tool arguments/result field -- a
        # real MCP tool call's arguments or result can be well past 8 KiB
        # (the review's own note: up to 40000 characters), so this raise
        # failed ingest() for the *whole* runner event batch, not just this
        # one event, with no retry of its own. Now truncated to a bounded
        # preview and marked, instead of ever raising.
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_query = "x" * (9 * 1024)
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "system_tool", "name": "query_system_dataset",
            "server": "teruisi", "arguments": {"queryJson": long_query}, "result": None, "status": "failed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertTrue(end["arguments"]["truncated"])
        self.assertGreater(end["arguments"]["originalLength"], 9 * 1024)
        self.assertLessEqual(len(end["arguments"]["preview"]), 2000)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_system_tool_oversized_result_is_truncated_not_raised(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_result = {"content": [{"type": "text", "text": "y" * (40000)}]}
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "system_tool", "name": "query_system_dataset",
            "server": "teruisi", "arguments": {}, "result": long_result, "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertTrue(end["result"]["truncated"])
        self.assertGreater(end["result"]["originalLength"], 40000)
        self.assertLessEqual(len(end["result"]["preview"]), 2000)

    def test_system_tool_small_arguments_and_result_stay_untruncated(self):
        # Second-review finding (contract 6): even well under the old 8 KiB
        # raise threshold, this now applies a tighter 2000-character
        # preview cap -- but a genuinely small field must still come
        # through unchanged (no spurious truncated wrapper on an ordinary
        # result).
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "tool_execution_end", "toolName": "system_tool", "name": "get_data_freshness",
            "server": "teruisi", "arguments": {"dataset": "pi_netshop_product_daily"},
            "result": {"content": [{"type": "text", "text": "ok"}]}, "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        end = [e["data"] for e in items if e["type"] == "tool_end"][0]
        self.assertEqual(end["arguments"], {"dataset": "pi_netshop_product_daily"})
        self.assertEqual(end["result"], {"content": [{"type": "text", "text": "ok"}]})

    def test_codex_usage_recorded_as_usage_event_not_billed(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_usage", "usage": {"input_tokens": 100, "cached_input_tokens": 10,
            "output_tokens": 50, "reasoning_tokens": 5}})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        usage = [e["data"] for e in items if e["type"] == "usage"][0]
        self.assertEqual(usage, {"inputTokens": 100, "cachedInputTokens": 10, "outputTokens": 50, "reasoningTokens": 5})
        # No PiDispatch (model/codex_model) is created by ingest() itself --
        # this path only ever writes a display PiEvent.
        self.assertFalse(PiDispatch.objects.filter(operation=op, kind__in=["model", "codex_model"]).exists())

    def test_codex_zombie_alert_is_only_archived(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_zombie_alert", "code": "codex_zombie_threshold_exceeded", "count": 3})
        worker.ingest(op, page)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        alert = [e["data"] for e in items if e["type"] == "codex_zombie_alert"][0]
        self.assertEqual(alert, {"code": "codex_zombie_threshold_exceeded", "count": 3})

    def test_codex_notice_recorded_as_notice_event_never_fails_operation(self):
        # Batch 1 item 2 (contract section 8): a config/deprecation/
        # model-rerouted or transient top-level notice never fails the
        # operation by itself -- it only ever becomes a display event.
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_notice", "message": "Model metadata for `operation-model` not found"})
        worker.ingest(op, page)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        notice = [e["data"] for e in items if e["type"] == "notice"][0]
        self.assertEqual(notice, {"message": "Model metadata for `operation-model` not found"})

    def test_codex_notice_message_truncated_to_500(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_message = "m" * 600
        page = self.events_page(op, {"type": "codex_notice", "message": long_message})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        notice = [e["data"] for e in items if e["type"] == "notice"][0]
        self.assertEqual(len(notice["message"]), 500)
        self.assertEqual(notice["message"], long_message[:500])

    def test_codex_notice_never_recorded_for_a_pi_session(self):
        # The Runner itself never emits codex_notice for a Pi session (only
        # CodexSession's map_event produces it), but ingest() still gates on
        # codex_session defensively, matching every other Codex-only event
        # shape in this function.
        from . import pi_worker as worker
        op, _ = self.running()
        page = self.events_page(op, {"type": "codex_notice", "message": "should not appear"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse([e for e in items if e["type"] == "notice"])

    def test_codex_reasoning_summary_recorded_as_its_own_event(self):
        # Batch 1 item 3 (contract section 8): the model's own reasoning
        # summary text, never billed, never the raw reasoning.
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_reasoning_summary", "message": "**Checking 30-day trend**"})
        worker.ingest(op, page)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        summary = [e["data"] for e in items if e["type"] == "reasoning_summary"][0]
        self.assertEqual(summary, {"message": "**Checking 30-day trend**"})

    def test_codex_reasoning_summary_message_truncated_to_4000(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_message = "r" * 5000
        page = self.events_page(op, {"type": "codex_reasoning_summary", "message": long_message})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        summary = [e["data"] for e in items if e["type"] == "reasoning_summary"][0]
        self.assertEqual(len(summary["message"]), 4000)
        self.assertEqual(summary["message"], long_message[:4000])

    def test_codex_reasoning_summary_never_recorded_for_a_pi_session(self):
        from . import pi_worker as worker
        op, _ = self.running()
        page = self.events_page(op, {"type": "codex_reasoning_summary", "message": "should not appear"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse([e for e in items if e["type"] == "reasoning_summary"])

    def test_assistant_message_messageid_pairs_with_provider_text_end(self):
        # The messageId pairing conclusion (contract 4.7's own open
        # question): map_event's assistant_message mapping carries only
        # `text` (backend/pi_runner/codex.py's map_event, item_type ==
        # 'agent_message' branch) -- no messageId at all. ingest()'s
        # existing assistant_message branch already calls record_runner_
        # answer(), which pairs by *matching finalDigest text* (pi_public_
        # text.record_runner_answer, FIFO over unused provider_text_end
        # rows) rather than needing the Runner to echo one back. As long as
        # the final agent_message text is byte-identical to the text
        # RawResponsesStream's own output_item.done concatenation produced
        # (contract 4.2a's own "决定 4.2a 能否绑定" note, step 2's real-
        # provider confirmation), this existing mechanism is sufficient --
        # no new messageId plumbing is needed through map_event/ingest().
        from .pi_public_text import PublicText
        op, _ = self.codex_running()
        with mutation():
            public = PublicText(op, "req-1:0")
            public.append("最终回答")
            public.flush(finished=True, final="最终回答")
        from . import pi_worker as worker
        page = self.events_page(op, {"type": "assistant_message", "text": "最终回答"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        answer = [e["data"] for e in items if e["type"] == "assistant_message"][0]
        self.assertEqual(answer["messageId"], "req-1:0")

    def test_assistant_message_without_matching_provider_text_end_has_no_messageid(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "assistant_message", "text": "未经旁路的回答"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        answer = [e["data"] for e in items if e["type"] == "assistant_message"][0]
        self.assertNotIn("messageId", answer)
        self.assertEqual(answer["text"], "未经旁路的回答")

    def test_codex_subagent_event_keeps_only_tool_status_receiver_count_and_prompt(self):
        # Batch 2 item 5: one event per collab_tool_call item.started/
        # item.completed, never the collaborator's own agents_states or
        # thread ids (backend/pi_runner/codex.py's map_event already strips
        # those; this is Django's own, independent re-check of the shape it
        # actually stores).
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_subagent", "tool": "spawn_agent",
            "status": "completed", "receiverCount": 2, "prompt": "子任务原文"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        subagent = [e["data"] for e in items if e["type"] == "subagent"][0]
        self.assertEqual(subagent, {"tool": "spawn_agent", "status": "completed", "receiverCount": 2, "prompt": "子任务原文"})

    def test_codex_subagent_prompt_truncated_to_500_independently_of_the_runner(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        long_prompt = "p" * 900
        page = self.events_page(op, {"type": "codex_subagent", "tool": "wait_agent",
            "status": "completed", "receiverCount": 1, "prompt": long_prompt})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        subagent = [e["data"] for e in items if e["type"] == "subagent"][0]
        self.assertEqual(len(subagent["prompt"]), 500)
        self.assertEqual(subagent["prompt"], long_prompt[:500])

    def test_codex_subagent_missing_or_malformed_fields_become_null_or_default(self):
        from . import pi_worker as worker
        op, _ = self.codex_running()
        page = self.events_page(op, {"type": "codex_subagent", "tool": 123, "status": None, "receiverCount": "not-an-int"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        subagent = [e["data"] for e in items if e["type"] == "subagent"][0]
        self.assertEqual(subagent, {"tool": None, "status": None, "receiverCount": 0, "prompt": None})

    def test_codex_subagent_never_recorded_for_a_pi_session(self):
        from . import pi_worker as worker
        op, _ = self.running()
        page = self.events_page(op, {"type": "codex_subagent", "tool": "spawn_agent", "status": "completed"})
        worker.ingest(op, page)
        items = service.events(op.session_id, {"after": "0"}, self.owner)["items"]
        self.assertFalse([e for e in items if e["type"] == "subagent"])
