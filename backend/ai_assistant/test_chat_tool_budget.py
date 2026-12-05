"""Chat must finish from available evidence without bypassing tool admission."""
from copy import deepcopy
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from . import chat, models as m, provider, transport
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

    def _lead_in_tool_call(self, lead_text, name="get_data_freshness"):
        """A single assistant turn that both comments and calls a tool --
        provider.turn()'s own response shape, bypassing wire-format fixtures
        so the lead-in text and the tool call can be set independently."""
        return {"text": lead_text, "calls": [{"id": "fixture-call", "name": name, "arguments": {}}],
                "frame": {"role": "assistant", "content": lead_text}, "usage": {}, "truncated": False}

    def test_web_session_final_round_lead_in_text_appears_once(self):
        # The regression: lead_segments already captures this round's text
        # (chat.py's append before the tool loop); the final_turn salvage
        # branch must not pass response["text"] to _finalize_from_text again,
        # or the text is duplicated in the reply.
        self.model.max_tool_rounds = 1
        self.model.save()
        with patch.object(transport, "catalog", return_value=self.entries), \
             patch.object(provider, "turn", side_effect=[self._lead_in_tool_call("我先查一下水位。")]) as turn:
            answer = chat.answer({"clientRequestId": "web-dup", "message": "查询"}, self.owner, "web-dup")
        self.assertEqual(turn.call_count, 1)
        self.assertEqual(answer["outcome"], "answered")
        self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
        self.assertEqual(answer["reply"].count("我先查一下水位。"), 1)

    def test_web_session_final_round_text_salvaged_when_lead_segments_cap_full(self):
        # lead_segments caps at 4 entries (chat.py's `len(lead_segments) < 4`
        # guard); once full, a later round's text is never appended there, so
        # the final_turn salvage must use response["text"] directly instead
        # of silently dropping it.
        self.model.max_tool_rounds = 5
        self.model.save()
        self.entries[0]["execution"]["maxCallsPerRequest"] = 10
        responses = [self._lead_in_tool_call(f"第{i}轮说明。") for i in range(1, 6)]
        with patch.object(transport, "catalog", return_value=self.entries), \
             patch.object(transport, "execute_tool", return_value={"ok": True, "data": {"through": "2026-09-09"}}), \
             patch.object(provider, "turn", side_effect=responses) as turn:
            answer = chat.answer({"clientRequestId": "web-cap", "message": "查询"}, self.owner, "web-cap")
        self.assertEqual(turn.call_count, 5)
        self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
        # The first 4 rounds' text landed in lead_segments; the 5th (final)
        # round's text was never appended there (cap already full) and must
        # still show up, exactly once, salvaged directly.
        for i in range(1, 5):
            self.assertEqual(answer["reply"].count(f"第{i}轮说明。"), 1)
        self.assertEqual(answer["reply"].count("第5轮说明。"), 1)

    def test_web_session_final_round_no_text_anywhere_uses_fallback(self):
        # No lead-in text this round and lead_segments is empty: nothing to
        # salvage, so the generic fallback message is used instead of an
        # empty reply (which the text() validator would reject).
        self.model.max_tool_rounds = 1
        self.model.save()
        with patch.object(transport, "catalog", return_value=self.entries), \
             patch.object(provider, "turn", side_effect=[self._lead_in_tool_call("")]) as turn:
            answer = chat.answer({"clientRequestId": "web-empty", "message": "查询"}, self.owner, "web-empty")
        self.assertEqual(turn.call_count, 1)
        self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
        self.assertEqual(answer["reply"], "查询已达上限，模型未生成可用的文字回答，请缩小问题范围后重试。")

    def _dingtalk_session(self, client_id):
        session = m.AiDingTalkSession.objects.create(
            id="session-" + client_id, config_digest="a" * 64, corp_id="fixture", robot_code="fixture",
            sender_id="fixture", conversation_type="1", external_conversation_id="fixture",
            owner_email=self.owner.email)
        guard = MagicMock()
        body = {"clientRequestId": client_id, "modelId": self.model.id, "conversationId": None,
                "workspaceModule": "ai", "message": "查询"}
        return session, guard, body

    def test_dingtalk_session_final_round_lead_in_text_appears_once(self):
        # DingTalk never appends to lead_segments (chat.py's append is gated
        # on dingtalk_session is None), so the final_turn salvage must use
        # response["text"] directly -- and only once, not duplicated with
        # anything else.
        self.model.max_tool_rounds = 1
        self.model.save()
        session, guard, body = self._dingtalk_session("dingtalk-dup")

        def execute(name, *args, **kwargs):
            return {"ok": True, "data": {"through": "2026-09-09"}}

        with patch.object(transport, "catalog", return_value=self.entries), \
             patch.object(transport, "execute_tool", side_effect=execute), \
             patch.object(provider, "turn", side_effect=[self._lead_in_tool_call("钉钉也先查一下。")]) as turn:
            answer = chat.answer(body, self.owner, "dingtalk-dup", dingtalk_session=session, channel_guard=guard)
        self.assertEqual(turn.call_count, 1)
        self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
        self.assertEqual(answer["reply"].count("钉钉也先查一下。"), 1)

    def test_dingtalk_session_final_round_no_text_uses_fallback(self):
        self.model.max_tool_rounds = 1
        self.model.save()
        session, guard, body = self._dingtalk_session("dingtalk-empty")

        def execute(name, *args, **kwargs):
            return {"ok": True, "data": {"through": "2026-09-09"}}

        with patch.object(transport, "catalog", return_value=self.entries), \
             patch.object(transport, "execute_tool", side_effect=execute), \
             patch.object(provider, "turn", side_effect=[self._lead_in_tool_call("")]) as turn:
            answer = chat.answer(body, self.owner, "dingtalk-empty", dingtalk_session=session, channel_guard=guard)
        self.assertEqual(turn.call_count, 1)
        self.assertTrue(answer["execution"]["finalTurnCallsIgnored"])
        self.assertEqual(answer["reply"], "查询已达上限，模型未生成可用的文字回答，请缩小问题范围后重试。")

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


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatSkillMentionTests(TestCase):
    """B5: `/skill:<id>` lets a Chat message name a report-library skill
    directly instead of relying on keyword auto-matching."""

    user = support.AiDomainTests.user
    run_chat = ChatToolBudgetTests.run_chat

    def setUp(self):
        support.AiDomainTests.setUp(self)
        self.entries = deepcopy(support.CATALOG)
        # Review finding 2: a named skill must still satisfy its domains
        # against the account's actual tool domains. get_data_freshness alone
        # (CATALOG's only fixture tool) is deliberately domain-less, so give
        # this account a netshop- and inventory-domain tool too, the same way
        # a real analyst/operator/admin account would have one.
        self.entries.append({**support.CATALOG[0], "name": "get_netshop_performance", "title": "网店表现"})
        self.entries.append({**support.CATALOG[0], "name": "get_inventory_health", "title": "库存健康"})

    def test_named_skill_is_applied_and_prefix_stripped_from_history(self):
        responses = [wire("openai_compatible", answer="已按网店经营诊断方法完成回答。")]
        patches = self.run_chat(responses)
        with patches[0], patches[1], patches[2], patches[3] as http:
            result = chat.answer(
                {"clientRequestId": "skill-hit", "message": "/skill:shop-diagnosis 请复盘本周店铺表现"},
                self.owner, "skill-hit",
            )
        self.assertEqual(result["outcome"], "answered")
        self.assertEqual(result["execution"]["skills"]["skills"], [{"id": "shop-diagnosis", "name": "网店经营诊断"}])
        user_message = m.AiConversationMessages.objects.get(conversation_id=result["conversationId"], role="user")
        self.assertEqual(user_message.content, "请复盘本周店铺表现")
        self.assertNotIn("/skill:", canonical(http.call_args_list[0].args[1]["messages"]))

    def test_multiple_named_skills_all_applied(self):
        responses = [wire("openai_compatible", answer="已综合两项方法完成回答。")]
        patches = self.run_chat(responses)
        with patches[0], patches[1], patches[2], patches[3]:
            result = chat.answer(
                {"clientRequestId": "skill-multi", "message": "/skill:shop-diagnosis /skill:inventory-diagnosis 综合看看店铺和库存"},
                self.owner, "skill-multi",
            )
        self.assertEqual(result["outcome"], "answered")
        self.assertEqual(
            {s["id"] for s in result["execution"]["skills"]["skills"]},
            {"shop-diagnosis", "inventory-diagnosis"},
        )

    def test_unknown_skill_mention_errors_without_dispatching(self):
        # An unknown/disabled/out-of-domain id depends on mutable library
        # state, so it is checked after the replay receipt lookup -- but
        # before the new receipt, user message and daily quota are written,
        # so a rejected mention leaves no conversation trace or quota use.
        patches = self.run_chat([])
        with patches[0], patches[1], patches[2], patches[3] as http:
            with self.assertRaises(AiError) as caught:
                chat.answer(
                    {"clientRequestId": "skill-unknown", "message": "/skill:not-a-real-skill 问题"},
                    self.owner, "skill-unknown",
                )
            self.assertEqual(caught.exception.code, "invalid_request")
            self.assertEqual(http.call_count, 0)
        self.assertFalse(m.AiChatRequestReceipts.objects.filter(client_request_id="skill-unknown").exists())
        self.assertFalse(m.AiConversationMessages.objects.filter(content__contains="问题").exists())

    def test_out_of_domain_skill_mention_errors(self):
        # Review finding 2: a named skill bypassing keyword matching must not
        # also bypass the domain check -- only tools the account actually has
        # authorize a skill whose domains those tools cover.
        self.entries[:] = [support.CATALOG[0]]  # drop the netshop/inventory tools added in setUp
        patches = self.run_chat([])
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(AiError) as caught:
                chat.answer(
                    {"clientRequestId": "skill-out-of-domain", "message": "/skill:shop-diagnosis 问题"},
                    self.owner, "skill-out-of-domain",
                )
            self.assertEqual(caught.exception.code, "invalid_request")
            self.assertIn("业务领域", str(caught.exception))

    def test_disabled_skill_mention_errors(self):
        from . import report_library
        item = deepcopy(report_library.DEFAULTS["skills"][0])
        item["enabled"] = False
        report_library.save({"kind": "skills", "item": item, "expectedVersion": 0}, self.user("skill-admin@example.invalid", "admin", None))
        patches = self.run_chat([])
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(AiError) as caught:
                chat.answer(
                    {"clientRequestId": "skill-disabled", "message": "/skill:shop-diagnosis 问题"},
                    self.owner, "skill-disabled",
                )
            self.assertEqual(caught.exception.code, "invalid_request")

    def test_replaying_same_client_id_with_different_mention_is_conflict(self):
        # Review finding 1 (digest): the stripped /skill: prefix is otherwise
        # invisible to the request digest (it only ever sees the remaining
        # question), so a retry under the same clientRequestId that adds,
        # removes or changes a mention over the same remaining text must be
        # treated as a different message, not replayed or silently reused.
        patches = self.run_chat([wire("openai_compatible", answer="已按网店经营诊断方法完成回答。")])
        with patches[0], patches[1], patches[2], patches[3]:
            chat.answer(
                {"clientRequestId": "skill-replay-digest", "message": "/skill:shop-diagnosis 问题"},
                self.owner, "skill-replay-digest",
            )
        with self.assertRaises(AiError) as caught:
            chat.answer({"clientRequestId": "skill-replay-digest", "message": "问题"}, self.owner, "replay-no-prefix")
        self.assertEqual(caught.exception.code, "conflict")
        with self.assertRaises(AiError) as caught:
            chat.answer(
                {"clientRequestId": "skill-replay-digest", "message": "/skill:inventory-diagnosis 问题"},
                self.owner, "replay-different-prefix",
            )
        self.assertEqual(caught.exception.code, "conflict")

    def test_replaying_succeeded_request_ignores_skill_disabled_afterward(self):
        # Review finding 1 (replay ordering): once a request has already
        # succeeded, replaying the exact same clientRequestId must return the
        # stored result unconditionally -- a skill being disabled afterward
        # must never turn an already-succeeded replay into a 400.
        from . import report_library
        body = {"clientRequestId": "skill-replay-success", "message": "/skill:shop-diagnosis 问题"}
        patches = self.run_chat([wire("openai_compatible", answer="已按网店经营诊断方法完成回答。")])
        with patches[0], patches[1], patches[2], patches[3]:
            first = chat.answer(body, self.owner, "skill-replay-success")
        item = deepcopy(report_library.DEFAULTS["skills"][0])
        item["enabled"] = False
        report_library.save({"kind": "skills", "item": item, "expectedVersion": 0}, self.user("skill-admin@example.invalid", "admin", None))
        replay = chat.answer(body, self.owner, "replay-after-disable")
        self.assertEqual(replay, first)

    def test_empty_question_after_skill_mention_errors(self):
        patches = self.run_chat([])
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(AiError) as caught:
                chat.answer(
                    {"clientRequestId": "skill-empty", "message": "/skill:shop-diagnosis"},
                    self.owner, "skill-empty",
                )
            self.assertEqual(caught.exception.code, "invalid_request")
            self.assertIn("请在技能后输入问题", str(caught.exception))

    def test_skill_mention_does_not_collide_with_help_or_new_shortcuts(self):
        with patch.object(chat.transport, "catalog", return_value=self.entries):
            result = chat.answer({"clientRequestId": "shortcut-help", "message": "/help"}, self.owner, "shortcut-help")
            self.assertEqual(result["outcome"], "help")
            result = chat.answer({"clientRequestId": "shortcut-new", "message": "/new"}, self.owner, "shortcut-new")
            self.assertEqual(result["outcome"], "context_reset")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatGuidanceWideningTests(TestCase):
    """A tool call that widens guidance domains mid-turn must reach the next round."""
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        sales = deepcopy(support.CATALOG[0])
        sales["name"], sales["title"], sales["description"] = "get_sales_summary", "销售汇总", "只读销售汇总"
        self.entries = [deepcopy(support.CATALOG[0]), sales]

    def test_widened_domain_rule_body_is_sent_as_trailing_notice(self):
        for protocol in ["openai_compatible", "anthropic"]:
            with self.subTest(protocol=protocol):
                self.model.protocol = protocol
                self.model.save(update_fields=["protocol"])
                replies = iter([wire(protocol, "get_sales_summary", {}), wire(protocol, answer="已结合销售口径回答。")])

                def answer_fixture(*args, **kwargs):
                    chat.transport.commit_provider_send()
                    return next(replies)

                with patch.object(chat.transport, "catalog", return_value=self.entries), \
                        patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {}}), \
                        patch.object(provider, "decrypt", return_value="isolated-fixture-key"), \
                        patch.object(provider, "bounded_json", side_effect=answer_fixture) as http:
                    answer = chat.answer({"clientRequestId": "widen-" + protocol, "message": "看一下库存"},
                                         self.owner, "widen-" + protocol)
                self.assertEqual(answer["outcome"], "answered")
                self.assertEqual(http.call_count, 2)
                first, second = (call.args[1] for call in http.call_args_list)
                # The sales rule was not selected by the question; its body only
                # arrives after the sales tool ran, as a trailing message.
                self.assertNotIn("净销售额保留负退款", canonical(first))
                self.assertIn("净销售额保留负退款", canonical(second))
                self.assertEqual(first.get("system"), second.get("system"))
                self.assertEqual(first.get("tools"), second.get("tools"))
