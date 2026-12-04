"""Chat must finish from available evidence without bypassing tool admission."""
from copy import deepcopy
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import chat, models as m, provider
from .policy import AiError, canonical, digest
from .test_dataset_chat import wire
from . import tests as support


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatToolBudgetTests(TestCase):
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        self.entries = deepcopy(support.CATALOG)
        self.entries[0]["execution"]["maxCallsPerRequest"] = 2

    def run_chat(self, responses, execute=None, request="budget"):
        replies = iter(responses)

        def answer_fixture(*args, **kwargs):
            chat.transport.commit_provider_send()
            value = next(replies)
            if isinstance(value, BaseException):
                raise value
            return value

        return (
            patch.object(chat.transport, "catalog", return_value=self.entries),
            patch.object(chat.transport, "execute_tool", side_effect=execute or (lambda *args, **kwargs: {"ok": True, "data": {"through": "2026-09-09"}})),
            patch.object(provider, "decrypt", return_value="isolated-fixture-key"),
            patch.object(provider, "bounded_json", side_effect=answer_fixture),
        )

    def test_parameter_failure_then_success_then_exhausted_tool_still_answers(self):
        for protocol in ["openai_compatible", "anthropic"]:
            with self.subTest(protocol=protocol):
                self.model.protocol = protocol
                self.model.save(update_fields=["protocol"])
                responses = [wire(protocol, "get_data_freshness", {}) for _ in range(3)]
                responses.append(wire(protocol, answer="已获得数据截止日期；其余范围未查询。"))
                attempts = iter([
                    {"ok": False, "error": {"code": "invalid_tool_arguments"}},
                    {"ok": True, "data": {"through": "2026-09-09"}},
                ])
                patches = self.run_chat(responses, lambda *a, **kw: next(attempts))
                with patches[0], patches[1] as source, patches[2], patches[3] as http:
                    body = {"clientRequestId": protocol, "message": "分析库存"}
                    answer = chat.answer(body, self.owner, protocol)
                    self.assertEqual(answer["outcome"], "answered")
                    self.assertEqual(source.call_count, 2)
                    self.assertEqual(http.call_count, 4)
                    bodies = [call.args[1] for call in http.call_args_list]
                    # A1: tools/system stay byte-identical across all four
                    # rounds (stable cache prefix) -- the per-tool
                    # remaining-calls hint moves to a trailing message instead
                    # of the tool description, and a single tool's own
                    # exhaustion (not an aggregate/final-turn limit) no longer
                    # forces the round to finish_only or clears offered_tools.
                    self.assertEqual(canonical(bodies[0]["tools"]), canonical(bodies[1]["tools"]))
                    self.assertEqual(canonical(bodies[0]["tools"]), canonical(bodies[2]["tools"]))
                    self.assertEqual(canonical(bodies[0]["tools"]), canonical(bodies[3]["tools"]))
                    self.assertNotIn("剩余最多", canonical(bodies[0]["tools"]))
                    self.assertIn("get_data_freshness 2 次", canonical(bodies[0]["messages"]))
                    self.assertIn("get_data_freshness 1 次", canonical(bodies[1]["messages"]))
                    self.assertIn("tool_limit_exceeded", canonical(bodies[3]["messages"]))
                    self.assertIn("2026-09-09", canonical(bodies[3]["messages"]))
                    self.assertEqual(source.call_args.kwargs["policy_digest"], digest(self.entries))
                    self.assertEqual(chat.answer(body, self.owner, "replay"), answer)
                    self.assertEqual(http.call_count, 4)
                denied = m.AiToolAuditLogs.objects.get(request_id=protocol, status="denied")
                self.assertEqual(denied.error_code, "tool_limit_exceeded")
                self.assertEqual(denied.provider_call_id, "fixture-call")

    def test_total_limit_and_final_round_never_execute_extra_calls(self):
        for reason in ["total", "rounds"]:
            with self.subTest(reason=reason):
                self.model.max_total_tool_calls = 1 if reason == "total" else 12
                self.model.max_tool_rounds = 6 if reason == "total" else 2
                self.model.save()
                responses = [wire("openai_compatible", "get_data_freshness", {}),
                             wire("openai_compatible", answer="按已有数据回答。")]
                patches = self.run_chat(responses)
                with patches[0], patches[1] as source, patches[2], patches[3] as http:
                    answer = chat.answer({"clientRequestId": reason, "message": "查询"}, self.owner, reason)
                    self.assertEqual(answer["outcome"], "answered")
                    self.assertEqual(source.call_count, 1)
                    # A1: the final round still offers the registry's tool
                    # list (stable prefix). openai_compatible sends no
                    # tool_choice (some providers 400 on it); the model simply
                    # cooperates here, hits tool_limit_exceeded's message
                    # instruction, and answers in text on its own.
                    final_body = http.call_args.args[1]
                    self.assertIn("tools", final_body)
                    self.assertNotIn("tool_choice", final_body)
                    self.assertIn("只生成最终回答", canonical(final_body))

    def test_batch_only_admits_calls_within_total_budget(self):
        self.model.max_total_tool_calls = 1
        self.model.save()
        batch = wire("openai_compatible", "get_data_freshness", {})
        calls = batch["choices"][0]["message"]["tool_calls"]
        calls.append({**deepcopy(calls[0]), "id": "second-call"})
        patches = self.run_chat([batch, wire("openai_compatible", answer="只读取了一次水位。")])
        with patches[0], patches[1] as source, patches[2], patches[3] as http:
            chat.answer({"clientRequestId": "batch", "message": "查询"}, self.owner, "batch")
            self.assertEqual(source.call_count, 1)
            self.assertEqual(sum(frame["role"] == "tool" for frame in http.call_args.args[1]["messages"]), 2)
        self.assertEqual(m.AiToolAuditLogs.objects.get(status="denied").provider_call_id, "second-call")

    def test_exhausted_tool_does_not_end_round_while_system_and_tools_stay_stable(self):
        # A1: a single tool hitting its own maxCallsPerRequest must not force
        # finish_only or shrink the offered tool list -- the provider must see
        # byte-identical tools/system on every round of the turn (the
        # Anthropic cache prefix in provider.py:162-183 depends on this), and
        # the model must still be able to call a *different* tool afterward.
        second = deepcopy(self.entries[0])
        second["name"] = second["title"] = "get_other_tool"
        self.entries.append(second)
        for protocol in ["openai_compatible", "anthropic"]:
            with self.subTest(protocol=protocol):
                self.model.protocol = protocol
                self.model.save(update_fields=["protocol"])
                responses = [
                    wire(protocol, "get_data_freshness", {}),
                    wire(protocol, "get_data_freshness", {}),
                    # Third round: the model tries the exhausted tool again
                    # (gets tool_limit_exceeded) *and* a fresh tool in the same
                    # batch -- proving the round did not end early and the
                    # second tool is still usable.
                    {"id": "fixture-provider", "choices": [{"message": {
                        "role": "assistant", "content": None, "tool_calls": [
                            {"id": "exhausted-call", "type": "function",
                             "function": {"name": "get_data_freshness", "arguments": "{}"}},
                            {"id": "other-call", "type": "function",
                             "function": {"name": "get_other_tool", "arguments": "{}"}},
                        ],
                    }}]} if protocol == "openai_compatible" else {
                        "id": "fixture-provider", "content": [
                            {"type": "tool_use", "id": "exhausted-call", "name": "get_data_freshness", "input": {}},
                            {"type": "tool_use", "id": "other-call", "name": "get_other_tool", "input": {}},
                        ],
                    },
                    wire(protocol, answer="已结合两项结果回答。"),
                ]
                patches = self.run_chat(responses)
                with patches[0], patches[1] as source, patches[2], patches[3] as http:
                    answer = chat.answer({"clientRequestId": f"stable-{protocol}", "message": "查询"}, self.owner, f"stable-{protocol}")
                    self.assertEqual(answer["outcome"], "answered")
                    # Round 3 still ran a real tool call (get_other_tool) --
                    # the exhausted get_data_freshness call did not abort the
                    # round -- and round 4 produced the final answer.
                    self.assertEqual(http.call_count, 4)
                    bodies = [call.args[1] for call in http.call_args_list]
                    for later in bodies[1:]:
                        self.assertEqual(canonical(bodies[0]["tools"]), canonical(later["tools"]))
                    system_key = "system" if protocol == "anthropic" else None
                    if system_key:
                        for later in bodies[1:]:
                            self.assertEqual(canonical(bodies[0][system_key]), canonical(later[system_key]))
                    else:
                        for later in bodies[1:]:
                            self.assertEqual(bodies[0]["messages"][0], later["messages"][0])
                self.assertEqual(
                    m.AiToolAuditLogs.objects.filter(request_id=f"stable-{protocol}", status="denied",
                                                      error_code="tool_limit_exceeded").count(), 1)

    def test_same_tool_and_error_code_streak_halts_the_turn(self):
        # A2: the same (tool name, error code) failing SAME_ERROR_STREAK_LIMIT
        # times in a row stops the turn (finish_only) and the final answer's
        # provider request carries an explanation naming the tool and error.
        self.entries[0]["execution"]["maxCallsPerRequest"] = 10
        self.model.max_total_tool_calls = 10
        self.model.max_tool_rounds = 10
        self.model.save()
        self.assertEqual(chat.SAME_ERROR_STREAK_LIMIT, 3)
        responses = [wire("openai_compatible", "get_data_freshness", {}) for _ in range(3)]
        responses.append(wire("openai_compatible", answer="已在此工具连续失败后给出结论。"))
        patches = self.run_chat(responses, lambda *a, **kw: {"ok": False, "error": {"code": "source_unavailable"}})
        with patches[0], patches[1] as source, patches[2], patches[3] as http:
            answer = chat.answer({"clientRequestId": "same-error", "message": "查询"}, self.owner, "same-error")
            self.assertEqual(answer["outcome"], "answered")
            self.assertEqual(source.call_count, 3)
            # A 4th round was dispatched (the forced final answer); it must not
            # offer tools-as-callable in a way that lets a 4th failing attempt
            # happen, and must explain where the streak stopped.
            self.assertEqual(http.call_count, 4)
            last_messages = canonical(http.call_args.args[1]["messages"])
            self.assertIn("get_data_freshness", last_messages)
            self.assertIn("source_unavailable", last_messages)
            self.assertIn("连续", last_messages)
            self.assertEqual(chat.answer({"clientRequestId": "same-error", "message": "查询"}, self.owner, "replay"), answer)
            self.assertEqual(http.call_count, 4)

    def test_same_tool_error_streak_resets_on_success(self):
        # A2: a success for the tool resets its error-code counters, so two
        # failures, one success, then two more of the same failure must not
        # trip the streak (only reaches 2 in a row, never 3).
        self.entries[0]["execution"]["maxCallsPerRequest"] = 10
        self.model.max_total_tool_calls = 10
        self.model.max_tool_rounds = 10
        self.model.save()
        attempts = iter([
            {"ok": False, "error": {"code": "source_unavailable"}},
            {"ok": False, "error": {"code": "source_unavailable"}},
            {"ok": True, "data": {"through": "2026-09-09"}},
            {"ok": False, "error": {"code": "source_unavailable"}},
            {"ok": False, "error": {"code": "source_unavailable"}},
        ])
        responses = [wire("openai_compatible", "get_data_freshness", {}) for _ in range(5)]
        responses.append(wire("openai_compatible", answer="已多次重试后回答。"))
        patches = self.run_chat(responses, lambda *a, **kw: next(attempts))
        with patches[0], patches[1] as source, patches[2], patches[3] as http:
            answer = chat.answer({"clientRequestId": "reset-streak", "message": "查询"}, self.owner, "reset-streak")
            self.assertEqual(answer["outcome"], "answered")
            self.assertEqual(source.call_count, 5)
            # Every round offered the tool again -- the streak never tripped,
            # so this is a normal (non-forced) final answer round.
            self.assertEqual(http.call_count, 6)
            self.assertIn("tools", http.call_args.args[1])

    def test_unknown_tool_remains_denied_and_is_audited(self):
        patches = self.run_chat([wire("openai_compatible", "unregistered_write", {})])
        with patches[0], patches[1] as source, patches[2], patches[3]:
            with self.assertRaises(AiError) as error:
                chat.answer({"clientRequestId": "denied", "message": "查询"}, self.owner, "denied")
            self.assertEqual((error.exception.code, error.exception.status), ("ai_chat_not_dispatched", 403))
            self.assertEqual(error.exception.__cause__.code, "access_denied")
            source.assert_not_called()
        self.assertFalse(m.AiConversationMessages.objects.filter(role="assistant").exists())
        self.assertEqual(m.AiToolAuditLogs.objects.get(status="denied").error_code, "access_denied")

    def test_rejection_audit_failure_closes_without_final_provider_call(self):
        self.entries[0]["execution"]["maxCallsPerRequest"] = 1
        patches = self.run_chat([wire("openai_compatible", "get_data_freshness", {})] * 2)
        real_audit = chat.audit
        def broken_audit(*args, **kwargs):
            if args[3] == "denied":
                raise AiError("audit unavailable", "service_unavailable", 503)
            return real_audit(*args, **kwargs)
        with patches[0], patches[1] as source, patches[2], patches[3] as http, patch.object(chat, "audit", side_effect=broken_audit):
            with self.assertRaises(AiError):
                chat.answer({"clientRequestId": "audit-fail", "message": "查询"}, self.owner, "audit-fail")
            self.assertEqual(source.call_count, 1)
            self.assertEqual(http.call_count, 2)
        self.assertFalse(m.AiConversationMessages.objects.filter(role="assistant").exists())

    def test_stubborn_model_on_final_round_salvages_instead_of_409(self):
        # A model that still returns a tool call on the configured last round
        # (ordinal == max_tool_rounds) must not blow the for-else "model tool
        # rounds exceeded" 409: every further round would hit the same
        # final_turn rejection, so the turn finishes gracefully instead, and
        # execution records that this round's calls were ignored.
        # anthropic sends tool_choice={"type":"none"} (a stable, documented
        # Anthropic value); openai_compatible sends no tool_choice at all
        # (some OpenAI-compatible-shaped providers, e.g. GLM, 400 on an
        # unrecognized value, and there is no same-ordinal retry path --
        # AiChatProviderDispatches has a UniqueConstraint on
        # (receipt, dispatch_ordinal)) -- so it relies solely on this
        # salvage-and-finish behavior.
        for protocol, expected_tool_choice in [("openai_compatible", None), ("anthropic", {"type": "none"})]:
            with self.subTest(protocol=protocol):
                self.model.protocol = protocol
                self.model.max_tool_rounds = 2
                self.model.save()
                responses = [wire(protocol, "get_data_freshness", {})] * 2
                patches = self.run_chat(responses)
                with patches[0], patches[1] as source, patches[2], patches[3] as http:
                    answer = chat.answer({"clientRequestId": f"stubborn-{protocol}", "message": "查询"}, self.owner, f"stubborn-{protocol}")
                    self.assertEqual(answer["outcome"], "answered")
                    self.assertEqual(source.call_count, 1)
                    self.assertEqual(http.call_count, 2)
                    final_body = http.call_args.args[1]
                    if expected_tool_choice is None:
                        self.assertNotIn("tool_choice", final_body)
                    else:
                        self.assertEqual(final_body["tool_choice"], expected_tool_choice)
                    self.assertIn("tools", final_body)
                self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
                self.assertIn("查询已达上限，模型未生成可用的文字回答，请缩小问题范围后重试。", answer["reply"])
                self.assertEqual(
                    m.AiToolAuditLogs.objects.get(request_id=f"stubborn-{protocol}", status="denied",
                                                   error_code="tool_limit_exceeded").provider_call_id,
                    "fixture-call")

    def test_glm_tool_turn_preserves_reasoning_only_in_live_transcript(self):
        self.model.model_name = "glm-5.2"
        self.model.save()
        first = wire("openai_compatible", "get_data_freshness", {})
        first["choices"][0]["message"]["reasoning_content"] = "private-reasoning-fixture"
        patches = self.run_chat([first, wire("openai_compatible", answer="查询已完成。")])
        with patches[0], patches[1], patches[2], patches[3] as http:
            result = chat.answer({"clientRequestId": "reasoning", "message": "查询"}, self.owner, "reasoning")
            frames = http.call_args.args[1]["messages"]
            self.assertEqual(frames[2]["reasoning_content"], "private-reasoning-fixture")
            self.assertEqual(frames[3]["role"], "tool")
        self.assertNotIn("private-reasoning-fixture", canonical(result))
        self.assertFalse(m.AiConversationMessages.objects.filter(content__contains="private-reasoning-fixture").exists())
        self.assertFalse(m.AiToolAuditLogs.objects.filter(arguments_json__contains="private-reasoning-fixture").exists())

    def test_completed_empty_glm_response_gets_one_direct_finalization_and_replay_is_read_only(self):
        self.model.model_name = "glm-5.2"
        self.model.save()
        empty = {"choices": [{"finish_reason": "length", "message": {"content": "  ", "reasoning_content": "private-thought"}}],
                 "usage": {"completion_tokens": 4096}}
        patches = self.run_chat([wire("openai_compatible", "get_data_freshness", {}), empty,
                                 wire("openai_compatible", answer="已取得水位，其余数据未查询。")])
        body = {"clientRequestId": "empty-finalize", "message": "查询"}
        with patches[0], patches[1] as source, patches[2], patches[3] as http:
            result = chat.answer(body, self.owner, "empty-finalize")
            self.assertEqual(http.call_count, 3)
            self.assertEqual(source.call_count, 1)
            self.assertNotIn("thinking", http.call_args.args[1])
            # A1: this finalization round still offers the stable tool list;
            # the execution side (not an empty offered_tools list) is what
            # stops the model from spending another call.
            self.assertIn("tools", http.call_args.args[1])
            self.assertIn("2026-09-09", canonical(http.call_args.args[1]["messages"]))
            self.assertNotIn("private-thought", canonical(http.call_args.args[1]))
            self.assertEqual(chat.answer(body, self.owner, "replay"), result)
            self.assertEqual(http.call_count, 3)
        failed = m.AiToolAuditLogs.objects.get(status="failed")
        self.assertEqual(failed.error_code, "provider_output_limit")
        self.assertIn('"completionUnits":4096', failed.arguments_json)
        self.assertIn('"hasReasoning":true', failed.arguments_json)
        self.assertEqual(m.AiChatProviderDispatches.objects.count(), 3)
        self.model.refresh_from_db()
        self.assertEqual(self.model.reasoning_mode, "auto")

    def test_empty_finalization_never_repeats_or_exceeds_rounds(self):
        empty = {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}
        for rounds, expected in [(1, 1), (6, 2)]:
            self.model.model_name = "glm-5.2"
            self.model.max_tool_rounds = rounds
            self.model.save()
            patches = self.run_chat([empty, empty])
            with patches[0], patches[1] as source, patches[2], patches[3] as http:
                with self.assertRaises(AiError) as caught:
                    chat.answer({"clientRequestId": f"empty-{rounds}", "message": "查询"}, self.owner, f"empty-{rounds}")
                self.assertEqual((caught.exception.code, caught.exception.status), ("ai_chat_not_dispatched", 503))
                self.assertEqual(caught.exception.__cause__.code, "provider_empty_response")
                self.assertEqual(http.call_count, expected)
                source.assert_not_called()
        self.assertFalse(m.AiConversationMessages.objects.filter(role="assistant").exists())

    def test_time_budget_reserves_direct_answer_without_changing_model_config(self):
        self.model.model_name = "glm-5.2"
        self.model.timeout_ms = 120000
        self.model.save()
        patches = self.run_chat([wire("openai_compatible", "get_data_freshness", {}),
                                 wire("openai_compatible", answer="按已取得数据回答。")])
        with patches[0], patches[1] as source, patches[2], patches[3] as http, patch.object(chat.transport, "remaining_budget", side_effect=[260, 15]):
            chat.answer({"clientRequestId": "time-finalize", "message": "查询"}, self.owner, "time-finalize")
            self.assertEqual(source.call_count, 1)
            # A1: tools stay offered on the time-budget final round too.
            self.assertIn("tools", http.call_args.args[1])
            self.assertIn("只生成最终回答", canonical(http.call_args.args[1]))
            self.assertNotIn("thinking", http.call_args.args[1])

    def test_network_unknown_invalid_json_and_filter_finish_are_never_replayed(self):
        self.model.model_name = "glm-5.2"
        self.model.save()
        failures = [AiError("timeout", "provider_timeout", 503), AiError("json", "invalid_provider_response", 503),
                    {"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]}]
        for i, failure in enumerate(failures):
            patches = self.run_chat([failure])
            with patches[0], patches[1] as source, patches[2], patches[3] as http:
                with self.assertRaises(AiError):
                    chat.answer({"clientRequestId": f"no-retry-{i}", "message": "查询"}, self.owner, f"no-retry-{i}")
                self.assertEqual(http.call_count, 1)
                source.assert_not_called()

    def test_finalization_still_checks_paid_quota_and_audit(self):
        self.model.model_name = "glm-5.2"
        self.model.save()
        empty = {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
        patches = self.run_chat([empty, wire("openai_compatible", answer="不应调用")])
        with patches[0], patches[1], patches[2], patches[3] as http, patch.object(chat, "dispatch_budget", side_effect=[None, None, AiError("quota", "ai_chat_quota_exceeded", 429)]):
            with self.assertRaises(AiError) as caught:
                chat.answer({"clientRequestId": "quota-finalize", "message": "查询"}, self.owner, "quota-finalize")
            self.assertEqual(caught.exception.code, "ai_chat_quota_exceeded")
            self.assertEqual(http.call_count, 1)
        self.assertFalse(m.AiConversationMessages.objects.filter(role="assistant").exists())

    def test_finalization_is_closed_on_failed_audit_or_insufficient_time(self):
        self.model.model_name = "glm-5.2"
        self.model.save()
        empty = {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
        for gate in ("audit", "time"):
            real_audit = chat.audit
            def checked_audit(*args, **kwargs):
                if gate == "audit" and args[3] == "failed":
                    raise AiError("audit unavailable", "service_unavailable", 503)
                return real_audit(*args, **kwargs)
            patches = self.run_chat([empty])
            with patches[0], patches[1], patches[2], patches[3] as http, patch.object(chat, "audit", side_effect=checked_audit), patch.object(chat.transport, "remaining_budget", side_effect=[260, 14]):
                with self.assertRaises(AiError):
                    chat.answer({"clientRequestId": f"closed-{gate}", "message": "查询"}, self.owner, f"closed-{gate}")
                self.assertEqual(http.call_count, 1)

    def test_unknown_finish_reason_does_not_trigger_finalization(self):
        empty = {"choices": [{"finish_reason": "unknown", "message": {"content": ""}}]}
        patches = self.run_chat([empty])
        with patches[0], patches[1], patches[2], patches[3] as http:
            with self.assertRaises(AiError):
                chat.answer({"clientRequestId": "other-provider", "message": "查询"}, self.owner, "other-provider")
            self.assertEqual(http.call_count, 1)
            self.assertNotIn("thinking", http.call_args.args[1])
