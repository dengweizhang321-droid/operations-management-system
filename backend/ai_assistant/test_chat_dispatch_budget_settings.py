"""dispatch_budget reads its three daily ceilings from the environment (not Django settings)."""
import os
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import chat, dispatch_limits
from .policy import AiError

G, O, M = (
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL",
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_OWNER",
    "TERUISI_AI_DISPATCH_DAILY_LIMIT_PER_MODEL",
)


def clean_env(**values):
    env = {k: v for k, v in os.environ.items() if k not in (G, O, M)}
    env.update(values)
    return patch.dict(os.environ, env, clear=True)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DispatchBudgetEnvTests(TestCase):
    def setUp(self):
        dispatch_limits._warned.clear()

    def test_default_ceilings(self):
        # Per-owner has no default ceiling: the user decided not to cap any single account.
        with clean_env():
            self.assertEqual([dispatch_limits.limit(n) for n in (G, O, M)], [4000, None, 4000])

    def test_valid_override(self):
        with clean_env(**{G: "7", O: " 8 ", M: "100000"}):
            self.assertEqual([dispatch_limits.limit(n) for n in (G, O, M)], [7, 8, 100000])

    def test_zero_or_unlimited_words_mean_unlimited_for_any_ceiling(self):
        for name in (G, O, M):
            for raw in ("0", "unlimited", "UNLIMITED", "none", "None", " 0 "):
                with self.subTest(name=name, raw=raw), clean_env(**{name: raw}):
                    self.assertIsNone(dispatch_limits.limit(name))

    def test_invalid_values_fall_back_to_default(self):
        for bad in ("-3", "abc", "1.5", "100001"):
            dispatch_limits._warned.clear()
            with self.subTest(bad=bad), clean_env(**{G: bad}):
                with self.assertLogs(dispatch_limits.logger, "WARNING"):
                    self.assertEqual(dispatch_limits.limit(G), 4000)

    def test_invalid_value_warns_only_once(self):
        with clean_env(**{G: "abc"}):
            with self.assertLogs(dispatch_limits.logger, "WARNING") as logs:
                dispatch_limits.limit(G)
                dispatch_limits.limit(G)
            self.assertEqual(len(logs.records), 1)

    def test_blank_value_means_unset_and_is_silent(self):
        with clean_env(**{G: "  "}), self.assertNoLogs(dispatch_limits.logger, "WARNING"):
            self.assertEqual(dispatch_limits.limit(G), 4000)

    def test_empty_day_is_admitted_under_positive_ceilings(self):
        with clean_env(**{G: "1", O: "1", M: "1"}):
            chat.dispatch_budget("owner@example.test", "model-1")

    def test_empty_day_is_admitted_when_per_owner_is_unlimited_by_default(self):
        with clean_env(**{G: "1", M: "1"}):
            chat.dispatch_budget("owner@example.test", "model-1")

    def test_each_env_ceiling_triggers_quota_error_independently(self):
        # 10 is a positive ceiling for the other two dimensions, so patching the
        # reader to force a zero ceiling on one dimension isolates its effect.
        for name in (G, O, M):
            with self.subTest(name=name), patch.object(dispatch_limits, "limit", side_effect=lambda n, name=name: 0 if n == name else 10):
                with self.assertRaises(AiError) as caught:
                    chat.dispatch_budget("owner@example.test", "model-1")
                self.assertEqual((caught.exception.code, caught.exception.status), ("ai_chat_quota_exceeded", 429))

    def test_unlimited_per_owner_skips_its_count_queries(self):
        # With an explicit, positive per-owner ceiling, dispatch_budget issues
        # four extra owner-scoped COUNT queries (chat/agent/auxiliary/pi) beyond
        # the global and per-model checks. Unlimited (the default) must skip
        # computing them entirely, not just skip comparing against a ceiling.
        with clean_env(**{O: "10"}):
            with self.assertNumQueries(12):
                chat.dispatch_budget("owner@example.test", "model-1")
        with clean_env():
            with self.assertNumQueries(8):
                chat.dispatch_budget("owner@example.test", "model-1")
