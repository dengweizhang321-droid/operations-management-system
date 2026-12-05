"""New capability_probes mode: real per-level thinking/reasoning requests."""
import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from . import capability_probes as probes, chat, models as m, provider, transport, tests as support
from .policy import AiError, canonical, mutation
from .provider_contract import InvalidProviderResponse


def leveled_model(levels_format="reasoning_effort"):
    return m.AiModels.objects.create(
        id="thinking-model", name="thinking", protocol="openai_compatible", model_type="text",
        model_name="fixture", base_url="https://api.openai.com/v1", api_key_encrypted="encrypted-fixture",
        api_key_suffix="ture", status="enabled",
        generation_options_json=canonical({"reasoningFormat": levels_format}),
    )


def ok_response(reasoning_tokens=None):
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    if reasoning_tokens is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return {"text": "5", "calls": [], "frame": {"role": "assistant", "content": "5"},
            "usage": usage, "stopReason": "stop", "truncated": False, "providerRequestId": "fixture"}


def closing_audit_status(request_id):
    """The one terminal audit entry _thinking_levels_probe()/run() writes for the whole probe run.

    Each level writes its own "started" row via chat.audit() before its
    request; those are per-level progress markers, not the run's outcome.
    """
    return list(m.AiToolAuditLogs.objects.filter(request_id=request_id, tool_name="model_probe")
        .exclude(status="started").values_list("status", flat=True))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ThinkingLevelProbeTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call
    setUp = support.AiDomainTests.setUp

    def test_runs_one_request_per_supported_level_in_order_and_records_reasoning_tokens(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        responses = [ok_response(reasoning_tokens=i * 100) for i in range(len(levels))]
        with patch.object(provider, "turn", side_effect=responses) as turn:
            result = probes.run(self.model, support.ADMIN, "thinking-levels-1", "thinking_levels")
        self.assertTrue(result["ok"])
        self.assertEqual(turn.call_count, len(levels))
        recorded_levels = [entry["level"] for entry in result["thinkingLevels"]["levels"]]
        self.assertEqual(recorded_levels, levels)
        for entry in result["thinkingLevels"]["levels"]:
            self.assertEqual(entry["status"], "ok")
            self.assertIn("durationMs", entry)
        self.assertEqual([entry["reasoningTokens"] for entry in result["thinkingLevels"]["levels"]],
                          [i * 100 for i in range(len(levels))])
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])
        self.assertFalse(result["thinkingLevels"]["stoppedEarly"])
        self.assertNotIn("aborted", result["thinkingLevels"])
        # Each call used a short probe prompt that needs real reasoning
        # (review point 6), not a one-shot "reply with a digit" that any
        # model could pass without thinking at all.
        prompt = turn.call_args_list[0].args[1][0]["content"]
        self.assertEqual(prompt, probes.THINKING_PROBE_PROMPT)
        # A completed-to-the-end probe audits as succeeded, not stopped_unknown.
        self.assertEqual(closing_audit_status("thinking-levels-1"), ["succeeded"])

    def test_identical_reasoning_tokens_across_levels_are_flagged_suspected_ignored(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        with patch.object(provider, "turn", side_effect=[ok_response(reasoning_tokens=50) for _ in levels]):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-flat", "thinking_levels")
        self.assertTrue(result["thinkingLevels"]["suspectedIgnored"])
        self.assertIn("suspectedIgnoredReason", result["thinkingLevels"])

    def test_only_lowest_and_highest_measured_level_are_compared(self):
        # Review point 6: a non-monotonic MIDDLE level must not trigger the
        # flag on its own -- only comparing the lowest and highest measured
        # levels. Here the middle dips below the lowest level, but the
        # highest level still clears it, so this must NOT be flagged.
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        tokens = [100, 90, 10, 50, 80, 150, 200]  # low[2]=10 dips below off[0]=100, but max[6]=200 > off[0]=100.
        with patch.object(provider, "turn", side_effect=[ok_response(reasoning_tokens=t) for t in tokens]):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-middle-dip", "thinking_levels")
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])

    def test_highest_not_exceeding_lowest_is_flagged_even_with_varied_middle(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        tokens = [100, 50, 200, 30, 150, 10, 90]  # max[6]=90 <= off[0]=100, regardless of the middle swings.
        with patch.object(provider, "turn", side_effect=[ok_response(reasoning_tokens=t) for t in tokens]):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-flat-ends", "thinking_levels")
        self.assertTrue(result["thinkingLevels"]["suspectedIgnored"])

    def test_strictly_increasing_reasoning_tokens_are_not_flagged(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        increasing = [ok_response(reasoning_tokens=i * 1000) for i in range(len(levels))]
        with patch.object(provider, "turn", side_effect=increasing):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-increasing", "thinking_levels")
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])

    def test_fewer_than_two_measured_levels_cannot_be_flagged(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        # Only the first level reports a usable reasoning-token count; the
        # rest report None (provider didn't include usage detail).
        responses = [ok_response(reasoning_tokens=50)] + [ok_response(reasoning_tokens=None) for _ in levels[1:]]
        with patch.object(provider, "turn", side_effect=responses):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-one-measured", "thinking_levels")
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])

    def test_known_rejection_at_one_level_continues_to_remaining_levels(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        responses = [ok_response(reasoning_tokens=i) if i != 2 else transport.ProviderHttpError(400, b"{}")
                     for i in range(len(levels))]
        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(provider, "turn", side_effect=side_effect) as turn:
            result = probes.run(self.model, support.ADMIN, "thinking-levels-reject", "thinking_levels")
        self.assertEqual(turn.call_count, len(levels))
        self.assertFalse(result["thinkingLevels"]["stoppedEarly"])
        rejected = result["thinkingLevels"]["levels"][2]
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["httpStatus"], 400)
        self.assertEqual(closing_audit_status("thinking-levels-reject"), ["succeeded"])

    def test_reasoning_only_output_limit_is_truncated_not_rejected(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        exhausted = provider.EmptyProviderResponse(truncated=True, finish_reason="length", has_reasoning=True, usage={})
        responses = [ok_response(reasoning_tokens=10 + i) if i != len(levels) - 1 else exhausted
                     for i in range(len(levels))]

        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(provider, "turn", side_effect=side_effect):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-output-limit", "thinking_levels")
        last = result["thinkingLevels"]["levels"][-1]
        self.assertEqual(last["status"], "truncated")
        self.assertTrue(last["truncated"])
        self.assertEqual(last["errorCode"], "provider_output_limit")
        self.assertFalse(result["thinkingLevels"]["stoppedEarly"])
        # The truncated top level must not make the highest-vs-lowest
        # comparison look like "ignored": the next measured level is used.
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])

    def test_unknown_outcome_stops_remaining_levels_without_further_requests(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        unknown = transport.ProviderTransportError(stage="response_body", reason="timeout", request_started=True)
        responses = [ok_response(reasoning_tokens=1), ok_response(reasoning_tokens=2), unknown]
        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(provider, "turn", side_effect=side_effect) as turn:
            result = probes.run(self.model, support.ADMIN, "thinking-levels-unknown", "thinking_levels")
        self.assertEqual(turn.call_count, 3)
        self.assertTrue(result["thinkingLevels"]["stoppedEarly"])
        self.assertEqual(len(result["thinkingLevels"]["levels"]), 3)
        self.assertEqual(result["thinkingLevels"]["levels"][2]["status"], "error")
        # Review point 5: an unknown-outcome stop is not a clean pass --
        # the closing audit must say so, not "succeeded".
        self.assertEqual(closing_audit_status("thinking-levels-unknown"), ["stopped_unknown"])

    def test_stored_under_its_own_key_without_touching_other_four_probe_results(self):
        self.model = leveled_model()
        with patch.object(provider, "probe", return_value="ok"):
            probes.run(self.model, support.ADMIN, "thinking-levels-before", "connection")
        self.model.refresh_from_db()
        before_record = probes.record(self.model)
        with patch.object(provider, "turn", return_value=ok_response(reasoning_tokens=1)):
            probes.run(self.model, support.ADMIN, "thinking-levels-after", "thinking_levels")
        self.model.refresh_from_db()
        after_record = probes.record(self.model)
        self.assertEqual(before_record["connection"], after_record["connection"])
        stored = json.loads(self.model.last_test_result)
        self.assertIn("thinkingLevels", stored)
        self.assertNotIn("thinkingLevels", before_record)

    def test_model_version_change_between_levels_does_not_attach_results_to_the_new_version(self):
        # Review point 1 (second round): the NEW version's row was never
        # actually exercised by this probe run -- attaching the completed
        # levels' evidence to it as last_test_result would misrepresent it
        # as tested. The completed levels must survive only in the audit
        # log (as a summary), and the row's last_test_result must be
        # whatever it already was (untouched by this run).
        self.model = leveled_model()
        with patch.object(provider, "turn", return_value=ok_response(reasoning_tokens=9)):
            probes.run(self.model, support.ADMIN, "thinking-levels-baseline", "connection")
        self.model.refresh_from_db()
        last_test_result_before = self.model.last_test_result
        call_count = []
        def change_after_first(*args, **kwargs):
            call_count.append(1)
            if len(call_count) == 1:
                m.AiModels.objects.filter(id=self.model.id).update(version=self.model.version + 1)
            return ok_response(reasoning_tokens=len(call_count))
        with patch.object(provider, "turn", side_effect=change_after_first) as turn:
            result = probes.run(self.model, support.ADMIN, "thinking-levels-version", "thinking_levels")
        self.assertEqual(turn.call_count, 1)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["thinkingLevels"]["levels"]), 1)
        self.assertEqual(result["thinkingLevels"]["levels"][0]["status"], "ok")
        self.assertEqual(result["thinkingLevels"]["aborted"], "model_version_changed")
        self.assertFalse(result["thinkingLevels"]["saved"])
        self.assertIn("未保存", result["message"])
        # The new-version row's last_test_result is exactly what it was
        # before this probe ran -- untouched, not overwritten with this
        # run's evidence.
        self.model.refresh_from_db()
        self.assertEqual(self.model.last_test_result, last_test_result_before)
        stored = json.loads(self.model.last_test_result)
        self.assertNotIn("thinkingLevels", stored)
        self.assertEqual(stored["connection"]["status"], "passed")
        # The completed level's evidence (level, status, token count)
        # survives only in the closing audit entry.
        self.assertEqual(closing_audit_status("thinking-levels-version"), ["stopped_unknown"])
        closing = m.AiToolAuditLogs.objects.filter(request_id="thinking-levels-version", tool_name="model_probe").exclude(status="started").get()
        # The summary lives in arguments_json, not a result payload --
        # AiToolAuditLogs has no column that stores `result` verbatim
        # (chat.audit() only ever stores digest(result)), so this is the
        # only place the completed-level evidence is actually recoverable.
        closing_arguments = json.loads(closing.arguments_json)
        self.assertEqual(closing_arguments["aborted"], "model_version_changed")
        self.assertEqual(len(closing_arguments["completedLevels"]), 1)
        self.assertEqual(closing_arguments["completedLevels"][0]["status"], "ok")
        # Named reasoningCount, not reasoningTokens: chat.audit()'s redact()
        # blanks any key matching /token/i to guard real secrets, which
        # would otherwise erase this harmless count too.
        self.assertEqual(closing_arguments["completedLevels"][0]["reasoningCount"], 1)

    def test_non_admin_cannot_dispatch_thinking_levels_probe(self):
        self.model = leveled_model()
        response = self.call("/api/ai/models", {"action": "test", "id": self.model.id, "testMode": "thinking_levels"})
        self.assertEqual(response.status_code, 403)

    def test_http_route_reaches_the_new_probe_mode(self):
        self.model = leveled_model()
        with patch.object(provider, "turn", return_value=ok_response(reasoning_tokens=1)):
            response = self.call("/api/ai/models", {"action": "test", "id": self.model.id, "testMode": "thinking_levels"},
                                  principal=support.ADMIN)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        self.assertIn("thinkingLevels", response.json())

    def test_disabled_model_can_be_probed_but_not_used_at_runtime(self):
        # A new configuration is usually saved disabled until it has been
        # tested; the admin probe must still reach it.
        from . import configuration
        self.model = leveled_model()
        self.model.status = "disabled"
        self.model.save(update_fields=["status"])
        with patch.object(provider, "turn", return_value=ok_response()):
            response = self.call("/api/ai/models", {"action": "test", "id": self.model.id, "testMode": "connection"},
                                 principal=support.ADMIN)
        self.assertEqual(response.status_code, 200, response.content)
        with self.assertRaises(AiError) as caught:
            configuration.resolve_model(self.model.id)
        self.assertEqual(caught.exception.code, "not_found")

    def test_model_list_surfaces_current_result_and_hides_stale_one(self):
        from . import configuration
        self.model = leveled_model()
        with patch.object(provider, "turn", return_value=ok_response(reasoning_tokens=7)):
            probes.run(self.model, support.ADMIN, "thinking-levels-list", "thinking_levels")
        self.model.refresh_from_db()
        record = configuration.model_record(self.model)
        self.assertIn("thinkingLevelsProbe", record)
        self.assertEqual(record["thinkingLevelsProbe"]["levels"][0]["reasoningTokens"], 7)
        # A config edit bumps version, invalidating the fingerprint: the
        # stale result must not be surfaced as current.
        self.model.version += 1
        self.model.save(update_fields=["version"])
        stale_record = configuration.model_record(self.model)
        self.assertNotIn("thinkingLevelsProbe", stale_record)

    def test_max_tokens_is_flat_2048_for_non_budget_formats_not_a_tiny_shrinking_constant(self):
        # Review point 2: the removed THINKING_PROBE_MAX_TOKENS=64 collapsed
        # every non-anthropic_budget level to the same tiny cap, suppressing
        # the very difference between levels the probe exists to detect.
        # The replacement is flat (same for every level) and large enough
        # (2048) to let a higher level actually use more of it.
        self.model = leveled_model()
        self.model.max_tokens = 65536
        self.model.save(update_fields=["max_tokens"])
        seen_max_tokens = []
        def capture(leveled_model_arg, *args, **kwargs):
            seen_max_tokens.append(leveled_model_arg.max_tokens)
            return ok_response(reasoning_tokens=1)
        with patch.object(provider, "turn", side_effect=capture):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-max-tokens", "thinking_levels")
        self.assertTrue(seen_max_tokens)
        self.assertTrue(all(value == 2048 for value in seen_max_tokens))
        self.assertTrue(all(value < self.model.max_tokens for value in seen_max_tokens))
        # Review point 2: the actual max_tokens used is recorded per level.
        self.assertTrue(all(entry["maxTokens"] == 2048 for entry in result["thinkingLevels"]["levels"]))

    def test_max_tokens_is_capped_at_the_models_own_configured_value_when_smaller(self):
        self.model = leveled_model()
        self.model.max_tokens = 500  # Smaller than the flat 2048 cap.
        self.model.save(update_fields=["max_tokens"])
        seen_max_tokens = []
        def capture(leveled_model_arg, *args, **kwargs):
            seen_max_tokens.append(leveled_model_arg.max_tokens)
            return ok_response(reasoning_tokens=1)
        with patch.object(provider, "turn", side_effect=capture):
            probes.run(self.model, support.ADMIN, "thinking-levels-small-max-tokens", "thinking_levels")
        self.assertTrue(all(value == 500 for value in seen_max_tokens))

    def test_truncated_level_is_marked_and_excluded_from_suspected_ignored(self):
        # Review point 2: a level cut off by its own max_tokens cap before
        # finishing is not a trustworthy read on how much it actually
        # thinks -- it must be flagged truncated and excluded from the
        # suspectedIgnored comparison, not measured as a low value.
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        def truncated_response(reasoning_tokens):
            response = ok_response(reasoning_tokens=reasoning_tokens)
            response["truncated"] = True
            return response
        # "off" (the lowest level) is truncated with a tiny reported count;
        # without exclusion this would make every other, much higher level
        # look fine by comparison, or conversely a truncated HIGH level
        # could wrongly look like "didn't think more". Here the truncated
        # level is the lowest and reports an artificially low count; the
        # real (non-truncated) lowest-vs-highest comparison must use "minimal"
        # vs "max" instead and correctly find them increasing.
        responses = [truncated_response(1)] + [ok_response(reasoning_tokens=(i + 1) * 100) for i in range(len(levels) - 1)]
        with patch.object(provider, "turn", side_effect=responses):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-truncated", "thinking_levels")
        off_entry = result["thinkingLevels"]["levels"][0]
        self.assertTrue(off_entry["truncated"])
        self.assertFalse(result["thinkingLevels"]["suspectedIgnored"])

    def test_anthropic_budget_level_keeps_enough_room_for_its_own_thinking_budget(self):
        # The probe's max_tokens cap must never fall at or below the
        # thinking budget effective_model() picks for a given level, or the
        # request body becomes internally inconsistent.
        self.model = m.AiModels.objects.create(
            id="thinking-model-anthropic", name="thinking-anthropic", protocol="anthropic", model_type="text",
            model_name="fixture", base_url="https://api.openai.com/v1", api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture", status="enabled", max_tokens=65536,
            generation_options_json=canonical({"reasoningFormat": "anthropic_budget", "temperatureMode": "default", "thinkingBudgetTokens": 4096}),
        )
        seen = []
        def capture(leveled_model_arg, *args, **kwargs):
            import json as _json
            cfg = _json.loads(leveled_model_arg.generation_options_json)
            seen.append((cfg.get("reasoningFormat"), cfg.get("thinkingBudgetTokens"), leveled_model_arg.max_tokens))
            return ok_response(reasoning_tokens=1)
        with patch.object(provider, "turn", side_effect=capture):
            probes.run(self.model, support.ADMIN, "thinking-levels-anthropic-budget", "thinking_levels")
        self.assertTrue(seen)
        for reasoning_format, budget, max_tokens in seen:
            # thinkingBudgetTokens is only a live reservation when this
            # level actually kept anthropic_budget mode -- "off" switches
            # back to "default" and leaves a stale thinkingBudgetTokens
            # value in cfg that is irrelevant to this invariant.
            if reasoning_format == "anthropic_budget":
                self.assertGreater(max_tokens, budget)
                # Review point 2: anthropic_budget keeps its existing rule
                # exactly -- the budget plus the fixed reply margin, capped
                # at the model's own max_tokens.
                self.assertEqual(max_tokens, min(self.model.max_tokens, budget + probes.THINKING_PROBE_BUDGET_REPLY_MARGIN))
