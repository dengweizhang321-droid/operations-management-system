"""Per-message web chat settings: thinkingLevel, promptPreset, extraInstructions."""
import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import chat, models as m
from .pi_native import thinking_levels_for_model
from .policy import AiError, digest
from . import tests as fixtures

REPLY = {"text": "好的。", "calls": [], "frame": {"role": "assistant", "content": "好的。"}}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatConversationSettingsTests(TestCase):
    user = fixtures.AiDomainTests.user

    def setUp(self):
        fixtures.AiDomainTests.setUp(self)

    def ask(self, client_id, **extra):
        body = {"clientRequestId": client_id, "message": "查询数据水位", **extra}
        with patch.object(chat.transport, "catalog", return_value=fixtures.CATALOG), \
                patch.object(chat.provider, "turn", return_value=REPLY) as turn:
            result = chat.answer(body, self.owner, client_id)
        return result, turn

    def test_invalid_values_are_rejected_with_400(self):
        for extra in (
            {"thinkingLevel": "bogus"},
            {"thinkingLevel": 3},
            {"promptPreset": "unknown"},
            {"extraInstructions": "字" * 2001},
            {"extraInstructions": 5},
        ):
            with self.subTest(extra=extra), self.assertRaises(AiError) as caught:
                self.ask("bad-" + str(abs(hash(str(extra)))), **extra)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(m.AiChatRequestReceipts.objects.count(), 0)

    def test_legacy_request_digest_is_unchanged(self):
        result, _ = self.ask("legacy-digest")
        receipt = m.AiChatRequestReceipts.objects.get(client_request_id="legacy-digest")
        legacy = json.dumps([None, None, "查询数据水位", None], ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(receipt.request_digest, digest(legacy))
        # Explicit defaults must not change the digest either.
        replay, _ = self.ask("legacy-digest", promptPreset="general", thinkingLevel="", extraInstructions="  ")
        self.assertEqual(replay, result)

    def test_settings_reach_system_prompt_and_execution(self):
        level = next(iter(thinking_levels_for_model(self.model)), "")
        extra = {"promptPreset": "data", "extraInstructions": "  回答尽量简短  "}
        if level:
            extra["thinkingLevel"] = level
        result, turn = self.ask("with-settings", **extra)
        system = turn.call_args.args[2]
        self.assertIn("数据核对", system)
        self.assertIn("只影响回答形式", system)
        self.assertTrue(system.endswith("回答尽量简短"))
        self.assertEqual(turn.call_args.args[0].id, self.model.id)
        receipt = m.AiChatRequestReceipts.objects.get(client_request_id="with-settings")
        self.assertEqual(receipt.model_id, self.model.id)
        stored = m.AiConversationMessages.objects.filter(conversation_id=result["conversationId"], role="assistant").first()
        settings = json.loads(stored.execution_json)["conversationSettings"]
        self.assertEqual(settings, {
            "thinkingLevel": level or None,
            "effectiveThinkingLevel": level or None,
            "promptPreset": "data",
            "extraInstructions": True,
        })
        self.assertNotIn("回答尽量简短", stored.execution_json)

    def test_default_preset_adds_no_text(self):
        _, turn = self.ask("plain-system")
        self.assertNotIn("本对话角色", turn.call_args.args[2])
        self.assertNotIn("表达偏好", turn.call_args.args[2])

    def test_auto_request_reports_the_models_own_static_default_as_effective(self):
        from .test_thinking_level_probe import leveled_model
        model = leveled_model("reasoning_effort")
        model.generation_options_json = json.dumps({"reasoningFormat": "reasoning_effort", "reasoningEffort": "high"})
        model.save(update_fields=["generation_options_json"])
        result, _ = self.ask("auto-with-static-default", modelId=model.id)
        stored = m.AiConversationMessages.objects.filter(conversation_id=result["conversationId"], role="assistant").first()
        settings = json.loads(stored.execution_json)["conversationSettings"]
        self.assertEqual(settings["thinkingLevel"], None)
        self.assertEqual(settings["effectiveThinkingLevel"], "high")

    def test_explicit_level_equals_effective_when_accepted(self):
        from .test_thinking_level_probe import leveled_model
        model = leveled_model("reasoning_effort")
        result, _ = self.ask("explicit-level", modelId=model.id, thinkingLevel="low")
        stored = m.AiConversationMessages.objects.filter(conversation_id=result["conversationId"], role="assistant").first()
        settings = json.loads(stored.execution_json)["conversationSettings"]
        self.assertEqual(settings["thinkingLevel"], "low")
        self.assertEqual(settings["effectiveThinkingLevel"], "low")
