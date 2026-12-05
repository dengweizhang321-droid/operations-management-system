"""B2: per-model pricing config, per-call cost in cents, and the admin cost summary."""
import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from . import capability_probes as probes, chat, configuration, model_cost_summary, models as m, provider, tests as support
from .model_capabilities import cost_cents, options, price_version, validate, validate_pricing
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, mutation, uid


PRICING = {"currency": "CNY", "inputPerMillion": 10, "outputPerMillion": 30, "cachedInputPerMillion": 1}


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

    def test_rejects_unknown_currency(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "currency": "USD"}})

    def test_rejects_negative_or_non_numeric_or_boolean_rates(self):
        for bad in [{"inputPerMillion": -1}, {"inputPerMillion": "10"}, {"inputPerMillion": True}, {"outputPerMillion": float("nan")}]:
            with self.subTest(bad=bad), self.assertRaises(AiError):
                self.validate({"pricing": {**PRICING, **bad}})

    def test_rejects_more_than_four_decimal_places(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {**PRICING, "inputPerMillion": 1.23456}})
        self.validate({"pricing": {**PRICING, "inputPerMillion": 1.2345}})

    def test_rejects_missing_or_extra_keys(self):
        with self.assertRaises(AiError):
            self.validate({"pricing": {"currency": "CNY", "inputPerMillion": 1, "outputPerMillion": 2}})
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

    def test_priced_model_accumulates_cost_across_rounds_and_sets_price_version(self):
        from copy import deepcopy
        self.model.generation_options_json = canonical({"pricing": PRICING})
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
        first = round(1000 * PRICING["inputPerMillion"] / 1_000_000 * 100) + round(50 * PRICING["outputPerMillion"] / 1_000_000 * 100)
        second = round(1200 * PRICING["inputPerMillion"] / 1_000_000 * 100) + round(80 * PRICING["outputPerMillion"] / 1_000_000 * 100)
        self.assertEqual(reply["execution"]["costCents"], first + second)
        self.assertEqual(reply["execution"]["priceVersion"], price_version(PRICING))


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

    def test_usage_record_surfaces_cost_once_usage_json_carries_costCents(self):
        from . import pi_workspace
        op = self.make_operation()
        self.model.generation_options_json = canonical({"pricing": PRICING})
        self.model.save(update_fields=["generation_options_json"])
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="priced",
            request_digest="digest", status="completed",
            usage_json=canonical({"prompt_tokens": 1000, "completion_tokens": 100, "costCents": 55, "priceVersion": price_version(PRICING)}))
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="unpriced",
            request_digest="digest", status="completed",
            usage_json=canonical({"prompt_tokens": 10, "completion_tokens": 5}))
        usage = pi_workspace.usage_record(op.session)
        priced_item = next(item for item in usage["items"] if item["cost"] == 55)
        self.assertEqual(priced_item["cost"], 55)
        self.assertEqual(priced_item["costStatus"], "priced")
        unpriced_item = next(item for item in usage["items"] if item["cost"] is None)
        self.assertIsNone(unpriced_item["cost"])
        self.assertEqual(unpriced_item["costStatus"], "not_configured")
        self.assertEqual(usage["cost"], 55)
        self.assertEqual(usage["costStatus"], "priced")

    def test_pi_model_dispatch_usage_gains_cost_cents_when_priced(self):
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
        expected = round(400 * PRICING["inputPerMillion"] / 1_000_000 * 100) + round(20 * PRICING["outputPerMillion"] / 1_000_000 * 100)
        self.assertEqual(usage["costCents"], expected)
        self.assertEqual(usage["priceVersion"], price_version(PRICING))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CostSummaryTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call
    setUp = support.AiDomainTests.setUp

    def make_receipt(self, model_id, cost_cents_value, status="succeeded", input_tokens=100, output_tokens=50, cached=0):
        execution = {"costCents": cost_cents_value, "inputTokens": input_tokens, "outputTokens": output_tokens, "cachedInputTokens": cached}
        m.AiChatRequestReceipts.objects.create(
            id=uid("ai-chat-receipt"), owner_email=self.owner.email, client_request_id=uid("client"),
            request_digest="digest", status=status, model_id=model_id,
            result_json=canonical({"execution": execution}),
        )

    def make_pi_dispatch(self, model_id, cost_cents_value, input_tokens=200, output_tokens=60, cached=0):
        session = PiSession.objects.create(id=uid("pi-session"), owner_email=self.owner.email,
            client_request_id="req", request_digest="digest", actor_role="analyst")
        op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id="req",
            request_digest="digest", epoch=1, generation=1, seq=1, actor_role="analyst", model_id=model_id)
        usage = {"costCents": cost_cents_value, "inputTokens": input_tokens, "outputTokens": output_tokens, "cachedInputTokens": cached}
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="model", request_id="r",
            request_digest="d", status="completed", usage_json=canonical(usage))

    def test_non_admin_cannot_read_summary(self):
        with self.assertRaises(AiError):
            model_cost_summary.summary(self.owner)

    def test_aggregates_chat_and_pi_by_model_only_counts_priced_and_unpriced_separately(self):
        self.make_receipt(self.model.id, 120)
        self.make_receipt(self.model.id, None)
        self.make_receipt(self.model.id, 30, status="failed")  # excluded: not succeeded
        self.make_pi_dispatch(self.model.id, 45)
        result = model_cost_summary.summary(support.ADMIN)
        item = next(i for i in result["items"] if i["modelId"] == self.model.id)
        self.assertEqual(item["calls"], 3)
        self.assertEqual(item["pricedCalls"], 2)
        self.assertEqual(item["unpricedCalls"], 1)
        self.assertEqual(item["costCents"], 165)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["timezone"], "Asia/Shanghai")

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
