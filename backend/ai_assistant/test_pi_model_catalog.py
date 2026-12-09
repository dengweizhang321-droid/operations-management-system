"""Public per-model thinking discovery never reads or returns credential columns."""
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from . import tests as domain
from .policy import canonical


class PiModelCatalogTests(TestCase):
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user
    call = domain.AiDomainTests.call

    def test_each_model_exposes_its_own_valid_thinking_levels_without_credentials(self):
        self.model.reasoning_mode = "disabled"
        self.model.save(update_fields=["reasoning_mode"])
        from .models import AiModels
        AiModels.objects.create(id="adjustable-model", name="Adjustable fixture", model_name="fixture-2",
            protocol="openai_compatible", model_type="text", status="enabled", base_url="https://api.openai.com/v1",
            api_key_encrypted="never-read-private-credential", api_key_suffix="hide", reasoning_mode="auto",
            max_tokens=8192, generation_options_json=canonical({"reasoningFormat": "reasoning_effort", "reasoningEffort": "high"}))
        with CaptureQueriesContext(connection) as queries:
            response = self.call("/api/ai/pi/skills", method="GET")
        self.assertEqual(response.status_code, 200, response.content)
        models = {item["id"]: item for item in response.json()["models"]}
        self.assertEqual(models[self.model.id]["supportedThinkingLevels"], ["off"])
        self.assertIn("high", models["adjustable-model"]["supportedThinkingLevels"])
        self.assertIn("max", models["adjustable-model"]["supportedThinkingLevels"])
        self.assertNotIn("never-read-private-credential", response.content.decode())
        self.assertNotIn("apiKey", response.content.decode())
        for query in queries:
            if 'FROM "ai_models"' in query["sql"]:
                self.assertNotIn('"api_key_encrypted"', query["sql"])
                self.assertNotIn('"api_key_suffix"', query["sql"])

    def test_model_list_marks_only_responses_entries_codex_eligible(self):
        from .models import AiModels
        AiModels.objects.create(id="responses-model", name="Responses fixture", model_name="fixture-r",
            protocol="openai_compatible", model_type="text", status="enabled", base_url="https://api.openai.com/v1",
            api_key_encrypted="never-read-private-credential", api_key_suffix="hide", reasoning_mode="auto",
            max_tokens=8192, generation_options_json=canonical({"openaiApiMode": "responses"}))
        AiModels.objects.create(id="chat-model", name="Chat fixture", model_name="fixture-c",
            protocol="openai_compatible", model_type="text", status="enabled", base_url="https://api.openai.com/v1",
            api_key_encrypted="never-read-private-credential", api_key_suffix="hide", reasoning_mode="auto",
            max_tokens=8192, generation_options_json=canonical({}))
        response = self.call("/api/ai/pi/skills", method="GET")
        self.assertEqual(response.status_code, 200, response.content)
        models = {item["id"]: item for item in response.json()["models"]}
        self.assertIs(models["responses-model"]["codexEligible"], True)
        self.assertIs(models["chat-model"]["codexEligible"], False)

    def test_thinking_levels_use_latest_prompt_model_when_workspace_unbound(self):
        """Codex workspaces never bind model_id; levels must come from the
        model the latest prompt used, not the default model."""
        import secrets
        from unittest.mock import patch
        from .models import AiModels
        from . import pi_native, pi_service
        from .pi_models import PiOperation, PiSession
        self.model.reasoning_mode = "disabled"
        self.model.save(update_fields=["reasoning_mode"])
        AiModels.objects.create(id="adjustable-model", name="Adjustable fixture", model_name="fixture-2",
            protocol="openai_compatible", model_type="text", status="enabled", base_url="https://api.openai.com/v1",
            api_key_encrypted="never-read-private-credential", api_key_suffix="hide", reasoning_mode="auto",
            max_tokens=8192, generation_options_json=canonical({"reasoningFormat": "reasoning_effort", "reasoningEffort": "high"}))
        session_id = pi_service.create_session({"clientRequestId": secrets.token_hex(8)}, self.owner)["session"]["id"]
        session = PiSession.objects.get(id=session_id)
        self.assertEqual(pi_native.thinking_levels(session), ["off"])
        PiOperation.objects.create(id="op-fallback", session=session, client_request_id="c1", request_digest="d",
            kind="prompt", status="succeeded", epoch=session.epoch, generation=session.generation, seq=1,
            actor_role="admin", scope_json="{}", payload_json="{}", model_id="adjustable-model", model_version=1,
            skills_json="[]", capability_hash="", lease_token="", error_code="")
        self.assertIn("high", pi_native.thinking_levels(session))
