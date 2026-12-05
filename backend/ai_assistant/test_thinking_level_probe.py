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
    return {"text": "1", "calls": [], "frame": {"role": "assistant", "content": "1"},
            "usage": usage, "stopReason": "stop", "truncated": False, "providerRequestId": "fixture"}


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
        # Each call used a short probe prompt, not a real business question.
        prompt = turn.call_args_list[0].args[1][0]["content"]
        self.assertEqual(prompt, probes.THINKING_PROBE_PROMPT)

    def test_identical_reasoning_tokens_across_levels_are_flagged_suspected_ignored(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        with patch.object(provider, "turn", side_effect=[ok_response(reasoning_tokens=50) for _ in levels]):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-flat", "thinking_levels")
        self.assertTrue(result["thinkingLevels"]["suspectedIgnored"])
        self.assertIn("suspectedIgnoredReason", result["thinkingLevels"])

    def test_non_increasing_reasoning_tokens_are_flagged_suspected_ignored(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        decreasing = [ok_response(reasoning_tokens=1000 - i * 10) for i in range(len(levels))]
        with patch.object(provider, "turn", side_effect=decreasing):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-decreasing", "thinking_levels")
        self.assertTrue(result["thinkingLevels"]["suspectedIgnored"])

    def test_strictly_increasing_reasoning_tokens_are_not_flagged(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        increasing = [ok_response(reasoning_tokens=i * 1000) for i in range(len(levels))]
        with patch.object(provider, "turn", side_effect=increasing):
            result = probes.run(self.model, support.ADMIN, "thinking-levels-increasing", "thinking_levels")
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

    def test_model_version_change_between_levels_stops_with_known_error(self):
        self.model = leveled_model()
        levels = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        def change_then_respond(*args, **kwargs):
            m.AiModels.objects.filter(id=self.model.id).update(version=self.model.version + 1)
            return ok_response(reasoning_tokens=1)
        with patch.object(provider, "turn", side_effect=change_then_respond) as turn:
            with self.assertRaises(AiError) as caught:
                probes.run(self.model, support.ADMIN, "thinking-levels-version", "thinking_levels")
        self.assertEqual(caught.exception.code, "model_version_changed")
        # The first level's own request already completed (and changed the
        # version as a side effect); the version check at the start of the
        # second level's iteration is what raises, before a second request.
        self.assertEqual(turn.call_count, 1)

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
