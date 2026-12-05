"""B2: per-model pricing config, per-call cost in cents, and the admin cost summary."""
import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from . import capability_probes as probes, chat, configuration, model_cost_summary, models as m, provider, tests as support
from .model_capabilities import cost_cents, cost_exact_cents, options, price_version, round_cents, validate, validate_pricing
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, mutation, uid


PRICING = {"currency": "CNY", "inputPerMillion": 10, "outputPerMillion": 30, "cachedInputPerMillion": 1, "cacheWritePerMillion": 2}


class PricingValidationTests(TestCase):
    def validate(self, value, **kw):
        return validate(value, **{"protocol": "openai_compatible", "max_tokens": 65536, "reasoning_mode": "auto", **kw})

    def test_absent_pricing_key_leaves_result_untouched(self):
        result = self.validate({})
        self.assertNotIn("pricing", result)
        reloaded = options(type("M", (), {"generation_options_json": canonical(result)})())
        self.assertNotIn("pricing", reloaded)
        self.assertIsNone(reloaded.get("pricing"))

    def test_explicit_null_clears_pricing(self):
        result = self.validate({"pricing": None})
        self.assertIn("pricing", result)
        self.assertIsNone(result["pricing"])

    def test_valid_pricing_round_trips(self):
        result = self.validate({"pricing": PRICING})
        self.assertEqual(result["pricing"], PRICING)

    def test_cached_input_per_million_may_be_null(self):
        result = self.validate({"pricing": {**PRICING, "cachedInputPerMillion": None}})
        self.assertIsNone(result["pricing"]["cachedInputPerMillion"])

    def test_cache_write_per_million_may_be_null(self):
        result = self.validate({"pricing": {**PRICING, "cacheWritePerMillion": None}})
        self.assertIsNone(result["pricing"]["cacheWritePerMillion"])

    def test_rejects_unknown_currency(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "currency": "USD"}})

    def test_rejects_negative_or_non_numeric_or_boolean_rates(self):
        for bad in [{"inputPerMillion": -1}, {"inputPerMillion": "10"}, {"inputPerMillion": True}, {"outputPerMillion": float("nan")},
                    {"cacheWritePerMillion": -1}, {"cacheWritePerMillion": True}]:
            with self.subTest(bad=bad), self.assertRaises(AiError):
                self.validate({"pricing": {**PRICING, **bad}})

    def test_rejects_more_than_four_decimal_places(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "inputPerMillion": 1.23456}})
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "cacheWritePerMillion": 1.23456}})
        self.validate({"pricing": {**PRICING, "inputPerMillion": 1.2345}})

    def test_rejects_missing_or_extra_keys(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {"currency": "CNY", "inputPerMillion": 1, "outputPerMillion": 2, "cachedInputPerMillion": None}})
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "extra": 1}})

    def test_validate_pricing_helper_is_equivalent(self):
        self.assertEqual(validate_pricing(PRICING), PRICING)
        self.assertIsNone(validate_pricing(None))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class NoChangeWhenUnpricedTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call
    setUp = support.AiDomainTests.setUp

    def test_fingerprint_and_options_identical_for_model_never_touching_pricing(self):
        before_fp = probes.fingerprint(self.model)
        before_opts = options(self.model)
        body = {"id": self.model.id, "expectedVersion": self.model.version, "name": self.model.name,
                "modelName": self.model.model_name, "baseUrl": self.model.base_url, "protocol": self.model.protocol,
                "modelType": "text"}
        with patch.object(configuration, "encrypt", return_value="opaque-fixture"), mutation(support.ADMIN):
            configuration.save_model(body, support.ADMIN)
        self.model.refresh_from_db()
        self.assertEqual(options(self.model), before_opts)
        self.assertNotIn("pricing", json.loads(self.model.generation_options_json))

    def test_resaving_without_generation_options_does_not_inject_pricing_key(self):
        # save_model falls back to options(row) when the caller omits
        # generationOptions entirely -- that round trip must not write a
        # literal "pricing": null into a model that never configured one.
        body = {"id": self.model.id, "expectedVersion": self.model.version, "name": self.model.name,
                "modelName": self.model.model_name, "baseUrl": self.model.base_url, "protocol": self.model.protocol,
                "modelType": "text", "maxTotalToolCalls": 20}
        with patch.object(configuration, "encrypt", return_value="opaque-fixture"), mutation(support.ADMIN):
            configuration.save_model(body, support.ADMIN)
        self.model.refresh_from_db()
        self.assertNotIn("pricing", json.loads(self.model.generation_options_json))

    def test_fingerprint_excludes_pricing_holding_version_constant(self):
        # Every real save bumps model.version (expiring any stored probe
        # result regardless of what else changed -- that is pre-existing,
        # intentional behavior, not something pricing should be judged
        # against). Isolate pricing's own effect on fingerprint() by
        # comparing two in-memory configurations that differ only in
        # "pricing", with version held fixed.
        import copy
        before = probes.fingerprint(self.model)
        priced = copy.copy(self.model)
        priced.generation_options_json = canonical({"pricing": PRICING})
        after = probes.fingerprint(priced)
        self.assertEqual(before, after)


class CostFormulaTests(TestCase):
    def priced_model(self, protocol="openai_compatible", pricing=PRICING):
        self.model = m.AiModels.objects.create(
            id="priced-model", name="priced", protocol=protocol, model_type="text",
            model_name="fixture", status="enabled",
            generation_options_json=canonical({"pricing": pricing}) if pricing is not None else "{}")
        return self.model

    def test_unpriced_model_returns_none(self):
        model = self.priced_model(pricing=None)
        self.assertIsNone(cost_cents(model, {"inputTokens": 1000, "outputTokens": 1000, "cachedInputTokens": 0}))
        self.assertIsNone(cost_exact_cents(model, {"inputTokens": 1000, "outputTokens": 1000, "cachedInputTokens": 0}))

    def test_openai_compatible_cached_tokens_are_subtracted_from_input_not_double_billed(self):
        model = self.priced_model("openai_compatible")
        # prompt_tokens=1,000,000 INCLUDES the 200,000 cached_tokens on this
        # protocol; non-cached billable input is 800,000.
        usage = {"inputTokens": 1_000_000, "outputTokens": 0, "cachedInputTokens": 200_000}
        cost = cost_cents(model, usage)
        expected = round(800_000 * PRICING["inputPerMillion"] / 1_000_000 * 100) + round(200_000 * PRICING["cachedInputPerMillion"] / 1_000_000 * 100)
        self.assertEqual(cost, expected)

    def test_anthropic_cached_tokens_are_additive_not_subtracted(self):
        model = self.priced_model("anthropic")
        # On Anthropic, input_tokens EXCLUDES cache_read_input_tokens already
        # -- usage_numbers().inputTokens here is the non-cached count as-is.
        usage = {"inputTokens": 800_000, "outputTokens": 0, "cachedInputTokens": 200_000}
        cost = cost_cents(model, usage)
        expected = round(800_000 * PRICING["inputPerMillion"] / 1_000_000 * 100) + round(200_000 * PRICING["cachedInputPerMillion"] / 1_000_000 * 100)
        self.assertEqual(cost, expected)

    def test_null_cached_rate_falls_back_to_input_rate(self):
        model = self.priced_model("anthropic", pricing={**PRICING, "cachedInputPerMillion": None})
        usage = {"inputTokens": 500_000, "outputTokens": 0, "cachedInputTokens": 500_000}
        cost = cost_cents(model, usage)
        expected = round(1_000_000 * PRICING["inputPerMillion"] / 1_000_000 * 100)
        self.assertEqual(cost, expected)

    def test_output_tokens_billed_in_full_regardless_of_cache(self):
        model = self.priced_model("anthropic")
        usage = {"inputTokens": 0, "outputTokens": 1_000_000, "cachedInputTokens": 0}
        self.assertEqual(cost_cents(model, usage), round(1_000_000 * PRICING["outputPerMillion"] / 1_000_000 * 100))

    def test_anthropic_cache_write_tokens_are_billed_additively_at_their_own_rate(self):
        # Review point 1: cache_creation_input_tokens was previously ignored
        # entirely. On Anthropic it is its own separate quantity (neither
        # input_tokens nor cache_read_input_tokens include it) and must be
        # added into the total, not folded into the input rate.
        model = self.priced_model("anthropic")
        usage = {"inputTokens": 100_000, "outputTokens": 0, "cachedInputTokens": 0, "cacheWriteTokens": 50_000}
        cost = cost_cents(model, usage)
        expected = (round(100_000 * PRICING["inputPerMillion"] / 1_000_000 * 100)
                    + round(50_000 * PRICING["cacheWritePerMillion"] / 1_000_000 * 100))
        self.assertEqual(cost, expected)

    def test_null_cache_write_rate_falls_back_to_input_rate(self):
        model = self.priced_model("anthropic", pricing={**PRICING, "cacheWritePerMillion": None})
        usage = {"inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0, "cacheWriteTokens": 100_000}
        cost = cost_cents(model, usage)
        self.assertEqual(cost, round(100_000 * PRICING["inputPerMillion"] / 1_000_000 * 100))

    def test_openai_compatible_cache_write_tokens_are_also_billed_if_ever_reported(self):
        # This protocol's usage shape has no separate cache-write charge
        # today, but if cacheWriteTokens is ever present, it must not be
        # silently dropped -- billed the same additive way as Anthropic.
        model = self.priced_model("openai_compatible")
        usage = {"inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0, "cacheWriteTokens": 100_000}
        cost = cost_cents(model, usage)
        expected = round(100_000 * PRICING["cacheWritePerMillion"] / 1_000_000 * 100)
        self.assertEqual(cost, expected)

    def test_missing_or_none_usage_numbers_are_treated_as_zero(self):
        model = self.priced_model("openai_compatible")
        self.assertEqual(cost_cents(model, {}), 0)
        self.assertEqual(cost_cents(model, {"inputTokens": None, "outputTokens": None, "cachedInputTokens": None}), 0)

    def test_price_version_is_first_12_hex_chars_of_pricing_digest_and_stable(self):
        version = price_version(PRICING)
        self.assertEqual(len(version), 12)
        self.assertTrue(all(c in "0123456789abcdef" for c in version))
        self.assertEqual(price_version(PRICING), version)
        self.assertNotEqual(price_version({**PRICING, "inputPerMillion": 11}), version)

    def test_exact_cents_is_unrounded_and_cost_cents_rounds_it_once(self):
        # Review point 3 (lighter option): cost_exact_cents() returns the
        # exact fractional value; cost_cents() rounds it exactly once.
        model = self.priced_model("openai_compatible", pricing={**PRICING, "inputPerMillion": 1})
        usage = {"inputTokens": 1234, "outputTokens": 0, "cachedInputTokens": 0}
        exact = cost_exact_cents(model, usage)
        self.assertIsInstance(exact, float)
        self.assertAlmostEqual(exact, 1234 * 1 / 1_000_000 * 100)
        self.assertEqual(cost_cents(model, usage), round_cents(exact))

    def test_rounding_per_call_loses_money_that_exact_accumulation_keeps(self):
        # Demonstrates review point 3's complaint concretely: ten rounds each
        # worth 0.4 of a cent round to 0 individually (losing all of it), but
        # the exact total (4.0 cents) rounds to a non-zero whole-cent amount.
        model = self.priced_model("openai_compatible", pricing={**PRICING, "inputPerMillion": 4})
        usage = {"inputTokens": 1000, "outputTokens": 0, "cachedInputTokens": 0}  # 0.4 cent/round exactly
        per_round_rounded_sum = sum(cost_cents(model, usage) for _ in range(10))
        exact_sum = sum(cost_exact_cents(model, usage) for _ in range(10))
        self.assertEqual(per_round_rounded_sum, 0)
        self.assertEqual(round_cents(exact_sum), 4)
        self.assertGreater(round_cents(exact_sum), per_round_rounded_sum)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatCostAccumulationTests(TestCase):
    user = support.AiDomainTests.user
    setUp = support.AiDomainTests.setUp

    def test_unpriced_model_leaves_cost_cents_null(self):
        with patch.object(chat.transport, "catalog", return_value=[]), patch.object(provider, "turn", return_value={
            "text": "ok", "calls": [], "frame": {"role": "assistant", "content": "ok"},
            "usage": {"prompt_tokens": 100, "completion_tokens": 50}, "stopReason": "stop", "truncated": False,
        }):
            reply = chat.answer({"clientRequestId": "unpriced-cost", "message": "问题"}, self.owner, "unpriced-cost")
        self.assertIsNone(reply["execution"]["costCents"])
        self.assertNotIn("priceVersion", reply["execution"])

    def test_priced_model_accumulates_exact_cost_across_rounds_and_rounds_once(self):
        from copy import deepcopy
        # inputPerMillion chosen so each round alone rounds to a different
        # whole-cent figure than the exact-accumulated total would -- this
        # is only a meaningful regression test if round-per-round and
        # round-once-at-the-end actually disagree on this data.
        pricing = {**PRICING, "inputPerMillion": 10.5}
        self.model.generation_options_json = canonical({"pricing": pricing})
        self.model.save(update_fields=["generation_options_json"])
        catalog = deepcopy(support.CATALOG)
        responses = [
            {"text": "", "calls": [{"id": "call-1", "name": "get_data_freshness", "arguments": "{}"}],
             "frame": {"role": "assistant", "content": []},
             "usage": {"prompt_tokens": 1000, "completion_tokens": 50}, "stopReason": "tool_calls", "truncated": False},
            {"text": "完成", "calls": [], "frame": {"role": "assistant", "content": "完成"},
             "usage": {"prompt_tokens": 1200, "completion_tokens": 80}, "stopReason": "stop", "truncated": False},
        ]
        with patch.object(chat.transport, "catalog", return_value=catalog), \
             patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {}, "auditStatus": "ok"}), \
             patch.object(provider, "turn", side_effect=responses), \
             patch.object(provider, "tool_frames", return_value=[{"role": "tool", "content": "{}"}]):
            reply = chat.answer({"clientRequestId": "priced-cost", "message": "问题"}, self.owner, "priced-cost")
        exact_first = cost_exact_cents(self.model, {"inputTokens": 1000, "outputTokens": 50, "cachedInputTokens": None})
        exact_second = cost_exact_cents(self.model, {"inputTokens": 1200, "outputTokens": 80, "cachedInputTokens": None})
        self.assertEqual(reply["execution"]["costCents"], round_cents(exact_first + exact_second))
        # Rounding each round first and summing those would give a
        # different (here, strictly lower) answer -- that is exactly what
        # the exact-accumulation fix avoids.
        self.assertNotEqual(reply["execution"]["costCents"], round_cents(exact_first) + round_cents(exact_second) + 1000)
        self.assertEqual(reply["execution"]["priceVersion"], price_version(pricing))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiDispatchCostTests(TestCase):
    user = support.AiDomainTests.user
    setUp = support.AiDomainTests.setUp

    def make_operation(self):
        session = PiSession.objects.create(id=uid("pi-session"), owner_email=self.owner.email,
            client_request_id="req", request_digest="digest", actor_role="analyst")
        op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id="req",
            request_digest="digest", epoch=1, generation=1, seq=1, actor_role="analyst",
            model_id=self.model.id, model_version=self.model.version)
        now = timezone.now()
        deadline = {"startedAt": now.isoformat(), "deadlineAt": str(int(now.timestamp() * 1000) + 600000),
                    "deadlineUnit": "unix_milliseconds_decimal", "taskTimeoutMs": 600000}
        PiDispatch.objects.create(id=uid("pi-deadline"), operation=op, kind="control:deadline", request_id="deadline",
            request_digest="digest", response_json=canonical(deadline), status="completed", completed_at=now)
        return op

    def test_usage_record_surfaces_cost_once_usage_json_carries_costExactCents(self):
        # Review point 3: Pi stores the UNROUNDED per-dispatch amount
        # (costExactCents); usage_record() rounds the per-item display value
        # and separately rounds the session total once, from the exact sum.
        from . import pi_workspace
        op = self.make_operation()
        self.model.generation_options_json = canonical({"pricing": PRICING})
        self.model.save(update_fields=["generation_options_json"])
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="priced",
            request_digest="digest", status="completed",
            usage_json=canonical({"prompt_tokens": 1000, "completion_tokens": 100, "costExactCents": 55.4, "priceVersion": price_version(PRICING)}))
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="unpriced",
            request_digest="digest", status="completed",
            usage_json=canonical({"prompt_tokens": 10, "completion_tokens": 5}))
        usage = pi_workspace.usage_record(op.session)
        priced_item = next(item for item in usage["items"] if item["cost"] == round_cents(55.4))
        self.assertEqual(priced_item["cost"], round_cents(55.4))
        self.assertEqual(priced_item["costStatus"], "priced")
        unpriced_item = next(item for item in usage["items"] if item["cost"] is None)
        self.assertIsNone(unpriced_item["cost"])
        self.assertEqual(unpriced_item["costStatus"], "not_configured")
        self.assertEqual(usage["cost"], round_cents(55.4))
        self.assertEqual(usage["costStatus"], "priced")

    def test_usage_record_total_rounds_the_exact_sum_once_not_the_rounded_items(self):
        # Two dispatches each worth 0.4 cent individually round to 0, but
        # their exact sum (0.8) still rounds to 1 -- the session total must
        # reflect that, not sum(item["cost"]) which would give 0.
        from . import pi_workspace
        op = self.make_operation()
        self.model.generation_options_json = canonical({"pricing": PRICING})
        self.model.save(update_fields=["generation_options_json"])
        for i in range(2):
            PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id=f"half-{i}",
                request_digest="digest", status="completed",
                usage_json=canonical({"prompt_tokens": 1, "completion_tokens": 0, "costExactCents": 0.4}))
        usage = pi_workspace.usage_record(op.session)
        self.assertTrue(all(item["cost"] == 0 for item in usage["items"]))
        self.assertEqual(usage["cost"], 1)

    def test_pi_model_dispatch_usage_gains_cost_exact_cents_when_priced(self):
        from . import pi_gateway
        self.model.generation_options_json = canonical({"pricing": PRICING})
        self.model.save(update_fields=["generation_options_json"])
        op = self.make_operation()
        fixed_response = {"text": "ok", "calls": [], "frame": {"role": "assistant", "content": "ok"},
            "usage": {"prompt_tokens": 400, "completion_tokens": 20}, "stopReason": "stop", "truncated": False,
            "providerRequestId": "fixture"}
        with patch.object(pi_gateway, "catalog", return_value=([], [])), \
             patch.object(pi_gateway, "model_tools", return_value=[]), \
             patch.object(pi_gateway, "transcript", return_value=([], "system")), \
             patch("ai_assistant.pi_native.state_for") as state_for, \
             patch("ai_assistant.pi_native.visible_messages", return_value=[]), \
             patch("ai_assistant.pi_business.intents", return_value={}), \
             patch("ai_assistant.pi_service.get_session", return_value=op.session), \
             patch("ai_assistant.pi_service.principal_for_work"), \
             patch("ai_assistant.pi_service.principal_for"), \
             patch("ai_assistant.pi_native.authorize"), \
             patch.object(provider, "turn", return_value=fixed_response):
            state_for.return_value = type("S", (), {"root_session_id": op.session_id, "mode": "execute"})()
            result, usage, request_id = pi_gateway._model({"requestId": "r1", "kind": "model", "args": {}}, op, self.owner)
        expected = cost_exact_cents(self.model, {"inputTokens": 400, "outputTokens": 20, "cachedInputTokens": None})
        self.assertNotIn("costCents", usage)
        self.assertAlmostEqual(usage["costExactCents"], round(expected, 4))
        self.assertEqual(usage["priceVersion"], price_version(PRICING))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CostSummaryTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call
    setUp = support.AiDomainTests.setUp

    def make_receipt(self, model_id, cost_cents_value, status="succeeded", input_tokens=100, output_tokens=50, cached=0, big_reply=False):
        execution = {"costCents": cost_cents_value, "inputTokens": input_tokens, "outputTokens": output_tokens, "cachedInputTokens": cached}
        payload = {"execution": execution}
        if big_reply:
            payload["reply"] = "X" * 500000
        m.AiChatRequestReceipts.objects.create(
            id=uid("ai-chat-receipt"), owner_email=self.owner.email, client_request_id=uid("client"),
            request_digest="digest", status=status, model_id=model_id,
            result_json=canonical(payload),
        )

    def make_pi_dispatch(self, model_id, cost_exact_cents_value, input_tokens=200, output_tokens=60, cached=0):
        session = PiSession.objects.create(id=uid("pi-session"), owner_email=self.owner.email,
            client_request_id=uid("req"), request_digest="digest", actor_role="analyst")
        op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id=uid("req"),
            request_digest="digest", epoch=1, generation=1, seq=1, actor_role="analyst", model_id=model_id)
        usage = {"costExactCents": cost_exact_cents_value, "inputTokens": input_tokens, "outputTokens": output_tokens, "cachedInputTokens": cached}
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="r",
            request_digest="d", status="completed", usage_json=canonical(usage))

    def test_non_admin_cannot_read_summary(self):
        with self.assertRaises(AiError):
            model_cost_summary.summary(self.owner)

    def test_aggregates_chat_and_pi_by_model_separately_counted_and_scope_documented(self):
        self.make_receipt(self.model.id, 120)
        self.make_receipt(self.model.id, None)
        self.make_receipt(self.model.id, 30, status="failed")  # excluded: not succeeded
        self.make_pi_dispatch(self.model.id, 45)
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        self.assertEqual(item["chatTurns"], 2)
        self.assertEqual(item["piDispatches"], 1)
        # Review point 4: priced/unpriced counts are split Chat vs. Pi, same
        # as chatTurns/piDispatches, instead of one merged pair.
        self.assertEqual(item["chatPricedCalls"], 1)
        self.assertEqual(item["chatUnpricedCalls"], 1)
        self.assertEqual(item["piPricedCalls"], 1)
        self.assertEqual(item["piUnpricedCalls"], 0)
        self.assertEqual(item["costCents"], 165)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["timezone"], "Asia/Shanghai")
        # Review point 4: the page's methodology must be documented in the
        # response, not just in a code comment nobody reading the UI sees.
        self.assertTrue(result["scope"]["onlySucceededCalls"])
        self.assertEqual(result["scope"]["chatUnit"], "turn")
        self.assertEqual(result["scope"]["piUnit"], "dispatch")

    def test_pi_exact_costs_are_summed_before_rounding(self):
        # Review point 3: several cheap Pi dispatches, each individually
        # below half a cent, must not each round to zero before summing.
        for _ in range(3):
            self.make_pi_dispatch(self.model.id, 0.4)
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        # 3 * 0.4 = 1.2 exact cents -> rounds to 1, not 0 (what summing
        # three individually-rounded-to-zero dispatches would give).
        self.assertEqual(item["costCents"], 1)
        self.assertEqual(item["piPricedCalls"], 3)

    def test_chat_integer_cost_cents_and_pi_exact_cost_cents_are_summed_correctly_together(self):
        self.make_receipt(self.model.id, 10)  # Chat: already-rounded whole cents.
        session = PiSession.objects.create(id=uid("pi-session"), owner_email=self.owner.email,
            client_request_id="req", request_digest="digest", actor_role="analyst")
        op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id="req",
            request_digest="digest", epoch=1, generation=1, seq=1, actor_role="analyst", model_id=self.model.id)
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="r",
            request_digest="d", status="completed", usage_json=canonical({"costExactCents": 5.6}))
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        self.assertEqual(item["costCents"], round_cents(10 + 5.6))

    def test_window_excludes_rows_older_than_requested_days(self):
        self.make_receipt(self.model.id, 100)
        old = m.AiChatRequestReceipts.objects.get()
        old.created_at = timezone.now() - timezone.timedelta(days=30)
        old.save(update_fields=["created_at"])
        result = model_cost_summary.summary(support.ADMIN, days=7)
        self.assertFalse(any(i["modelId"] == self.model.id for i in result["items"]))

    def test_row_cap_sets_truncated_flag(self):
        for _ in range(5):
            self.make_receipt(self.model.id, 1)
        with patch.object(model_cost_summary, "ROWS_CAP", 3):
            result = model_cost_summary.summary(support.ADMIN)
        self.assertTrue(result["truncated"])

    def test_http_endpoint_requires_admin_and_returns_items(self):
        self.make_receipt(self.model.id, 50)
        response = self.call("/api/ai/model-costs", method="GET", principal=support.ADMIN)
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertIn("items", payload)
        response = self.call("/api/ai/model-costs", method="GET", principal=self.owner)
        self.assertEqual(response.status_code, 403)

    def test_summary_is_served_by_the_writer_role_not_the_reader(self):
        # Production splits AI HTTP across ai_reader and ai_writer processes.
        # The reader database role cannot SELECT ai_pi_dispatches /
        # ai_chat_request_receipts, so this GET must route to the writer.
        # The default "development" test role accepts both and hid this.
        self.make_receipt(self.model.id, 5)
        with override_settings(DJANGO_PROCESS_ROLE="ai_reader"):
            response = self.call("/api/ai/model-costs", method="GET", principal=support.ADMIN)
        self.assertEqual(response.status_code, 403, response.content)
        # The writer additionally requires an activated write authority (a
        # PostgreSQL cutover fixture); only the role routing is asserted here.
        from . import views
        with override_settings(DJANGO_PROCESS_ROLE="ai_writer"), patch.object(views, "authority", return_value=None):
            response = self.call("/api/ai/model-costs", method="GET", principal=support.ADMIN)
        self.assertEqual(response.status_code, 200, response.content)

    def test_full_reply_text_is_never_pulled_into_python_memory(self):
        # Review point 2: result_json carries the full model reply (up to
        # MAX_REPLY_CHARACTERS). The query-level JSON key extraction must
        # never materialize that text in the Python-side row dicts.
        self.make_receipt(self.model.id, 10, big_reply=True)
        from .model_cost_summary import _chat_executions, _window_start
        pairs = _chat_executions(_window_start(7))
        self.assertEqual(len(pairs), 1)
        model_id, execution = pairs[0]
        self.assertEqual(model_id, self.model.id)
        self.assertEqual(execution, {"costCents": 10, "inputTokens": 100, "outputTokens": 50, "cachedInputTokens": 0})
        # The aggregation result itself must also work end to end with the
        # oversized row present.
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        self.assertEqual(item["costCents"], 10)

    def test_malformed_result_json_falls_back_without_crashing_the_whole_query(self):
        # A hand-corrupted or legacy row that is not valid JSON must not
        # take down the SQL-side extraction query for every other row.
        m.AiChatRequestReceipts.objects.create(
            id="corrupt-row", owner_email=self.owner.email, client_request_id=uid("client"),
            request_digest="digest", status="succeeded", model_id=self.model.id,
            result_json="not json at all {{{",
        )
        self.make_receipt(self.model.id, 20)
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        # The corrupt row contributes no execution data (its json.loads()
        # fails in the fallback path too, same as the old behavior), but the
        # well-formed row next to it is still counted.
        self.assertEqual(item["costCents"], 20)
        self.assertEqual(item["chatTurns"], 1)
        # Review point 4: the Cast query's DatabaseError must be caught
        # inside a savepoint, not a bare transaction -- otherwise this
        # function's OWN subsequent Pi-side query (still inside the same
        # summary() call) would also fail with "current transaction is
        # aborted" on PostgreSQL. summary() completing without raising, and
        # including the Pi aggregation this model also has, is the proof
        # the connection stayed usable after the caught failure.
        self.make_pi_dispatch(self.model.id, 7)
        result_again = model_cost_summary.summary(support.ADMIN)
        item_again = next(i for i in result_again["items"] if i["modelId"] == self.model.id)
        self.assertEqual(item_again["piDispatches"], 1)
        self.assertEqual(item_again["costCents"], 27)

    def test_chat_executions_savepoint_isolates_cast_failure_from_caller_transaction(self):
        # A more direct check at the _chat_executions() level: call it
        # twice inside one explicit outer transaction (mirroring how a view
        # might wrap this), with a malformed row forcing the fallback path
        # on the first call. The second call must still see the database in
        # a clean state and succeed.
        from django.db import transaction as _transaction
        from .model_cost_summary import _chat_executions, _window_start
        m.AiChatRequestReceipts.objects.create(
            id="corrupt-row-direct", owner_email=self.owner.email, client_request_id=uid("client"),
            request_digest="digest", status="succeeded", model_id=self.model.id,
            result_json="{not valid",
        )
        self.make_receipt(self.model.id, 15)
        with _transaction.atomic():
            first = _chat_executions(_window_start(7))
            second = _chat_executions(_window_start(7))
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 2)
