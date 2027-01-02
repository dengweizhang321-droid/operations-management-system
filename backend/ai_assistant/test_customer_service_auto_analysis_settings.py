"""Admin on/off switch for customer-service scheduled auto-analysis: model, endpoints, background gate."""
import hashlib
import hmac
import os
from unittest.mock import MagicMock, patch
from contextlib import contextmanager

from django.test import TestCase, override_settings
from sales.auth import Principal

from . import customer_service_auto_analysis_settings as settings_module, views
from .policy import AiError
from . import tests as support
from .transport import signed_headers

ADMIN = support.ADMIN
SCHEDULER = Principal("ai-scheduler@teruisi.internal", "AI scheduler", "operator", None)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CustomerServiceAutoAnalysisSettingsModuleTests(TestCase):
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)

    def call(self, path, payload=None, principal=None, method="POST", request_id=None):
        # AiDomainTests.call's signed_headers helper hardcodes POST in the signed message
        # (see test_dingtalk_settings.DingTalkSettingsTests.call for the same workaround);
        # re-sign with the real method for PATCH.
        def headers(*args):
            result = signed_headers(*args)
            if method != "POST" and method != "GET":
                message = "\n".join(["v1", result["X-Teruisi-Timestamp"], result["X-Teruisi-Request-Id"], method,
                    path, "", result["X-Teruisi-Content-SHA256"], result["X-Teruisi-Principal"]])
                result["X-Teruisi-Signature"] = "v1=" + hmac.new(
                    os.environ["TERUISI_DJANGO_INTERNAL_SECRET"].encode(), message.encode(), hashlib.sha256).hexdigest()
            return result
        with patch("ai_assistant.tests.signed_headers", side_effect=headers):
            return support.AiDomainTests.call(self, path, payload, principal, method, request_id)

    def test_default_is_both_off_when_no_row_exists(self):
        config = settings_module.read(ADMIN)["config"]
        self.assertEqual(config, {"autoAnalysisEnabled": False, "backlogEnabled": False, "version": 0,
            "updatedBy": "", "updatedAt": None})
        self.assertEqual(settings_module.switch_for_background(), (False, False))
        self.assertFalse(settings_module.enabled_for_background())

    def test_save_creates_row_persists_and_requires_matching_version(self):
        saved = settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": True, "expectedVersion": 0}, ADMIN)["config"]
        self.assertEqual(saved["autoAnalysisEnabled"], True)
        self.assertEqual(saved["backlogEnabled"], True)
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["updatedBy"], ADMIN.email)
        self.assertIsNotNone(saved["updatedAt"])
        self.assertEqual(settings_module.switch_for_background(), (True, True))
        # Stale version is rejected.
        with self.assertRaises(AiError):
            settings_module.save({"autoAnalysisEnabled": False, "backlogEnabled": False, "expectedVersion": 0}, ADMIN)
        # Correct version turns it off again.
        off = settings_module.save({"autoAnalysisEnabled": False, "backlogEnabled": False, "expectedVersion": 1}, ADMIN)["config"]
        self.assertEqual(off["autoAnalysisEnabled"], False)
        self.assertEqual(off["version"], 2)
        self.assertEqual(settings_module.switch_for_background(), (False, False))

    def test_creating_with_wrong_expected_version_fails(self):
        with self.assertRaises(AiError):
            settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": False, "expectedVersion": 5}, ADMIN)

    def test_read_and_save_require_admin_role(self):
        operator = Principal("operator@example.invalid", "operator", "operator", None)
        with self.assertRaises(AiError):
            settings_module.read(operator)
        with self.assertRaises(AiError):
            settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": False, "expectedVersion": 0}, operator)

    def test_bad_field_types_are_rejected(self):
        with self.assertRaises(AiError):
            settings_module.save({"autoAnalysisEnabled": "yes", "backlogEnabled": False, "expectedVersion": 0}, ADMIN)
        with self.assertRaises(AiError):
            settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": False, "expectedVersion": "0"}, ADMIN)

    def test_http_admin_endpoint_round_trip(self):
        read = self.call("/api/ai/customer-service-auto-analysis-settings", method="GET", principal=ADMIN)
        self.assertEqual(read.status_code, 200, read.content)
        self.assertEqual(read.json()["config"]["autoAnalysisEnabled"], False)
        saved = self.call("/api/ai/customer-service-auto-analysis-settings",
            {"autoAnalysisEnabled": True, "backlogEnabled": False, "expectedVersion": 0}, method="PATCH", principal=ADMIN)
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["config"]["autoAnalysisEnabled"], True)

    def test_http_admin_endpoint_denies_non_admin(self):
        operator = Principal("operator2@example.invalid", "operator", "operator", None)
        response = self.call("/api/ai/customer-service-auto-analysis-settings", method="GET", principal=operator)
        self.assertEqual(response.status_code, 403)

    def test_internal_switch_endpoint_reflects_saved_state_for_operator_identity(self):
        settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": True, "expectedVersion": 0}, ADMIN)
        response = self.call("/api/ai/customer-service-auto-analysis-switch", {}, principal=SCHEDULER)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"autoAnalysisEnabled": True, "backlogEnabled": True})

    def test_internal_switch_endpoint_rejects_non_scheduler_identity(self):
        response = self.call("/api/ai/customer-service-auto-analysis-switch", {}, principal=ADMIN)
        self.assertEqual(response.status_code, 403)
        wrong_role = Principal("ai-scheduler@teruisi.internal", "AI scheduler", "admin", None)
        self.assertEqual(self.call("/api/ai/customer-service-auto-analysis-switch", {}, principal=wrong_role).status_code, 403)


    def test_admin_settings_get_is_served_by_writer_not_reader(self):
        # Production splits ai_reader/ai_writer; the reader DB role has no grant on this table.
        for path in ("/api/ai/customer-service-auto-analysis-settings", "/api/ai/network-settings"):
            with override_settings(DJANGO_PROCESS_ROLE="ai_reader"), patch("ai_assistant.views.authority"):
                self.assertEqual(self.call(path, method="GET", principal=ADMIN).status_code, 403, path)
            with override_settings(DJANGO_PROCESS_ROLE="ai_writer"), patch("ai_assistant.views.authority"):
                response = self.call(path, method="GET", principal=ADMIN)
                self.assertEqual(response.status_code, 200, (path, response.content))

    def test_switch_read_is_not_rejected_when_model_slots_are_busy(self):
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        try:
            response = self.call("/api/ai/customer-service-auto-analysis-switch", {}, principal=SCHEDULER)
            self.assertEqual(response.status_code, 200, response.content)
        finally:
            views._primary_slots.release()
            views._primary_slots.release()

@contextmanager
def no_mutation(_principal=None):
    yield


REPLY = {"operation": "analysis-reply", "prompt": "p", "systemPrompt": "s"}
BACKGROUND_CS = {**REPLY, "background": True, "surface": "customer_service_ai"}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class BackgroundAnalysisReplySwitchGateTests(TestCase):
    """The admin switch only blocks background customer_service_ai calls, never interactive ones."""

    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        from . import chat, provider
        import unittest.mock as mock
        self.model = MagicMock(id="model-1")
        self._patches = [
            mock.patch.object(views.configuration, "resolve_model", return_value=self.model),
            mock.patch.object(views, "mutation", no_mutation),
            mock.patch.object(chat, "dispatch_budget"),
            mock.patch.object(chat, "audit"),
            mock.patch.object(provider, "turn", return_value={"text": "ok"}),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_reply(self, payload):
        return views.consumer(dict(payload), ADMIN, "request-1")

    def test_background_customer_service_call_is_refused_while_switch_is_off(self):
        with self.assertRaises(AiError) as caught:
            self.run_reply(BACKGROUND_CS)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(caught.exception.status, 409)

    def test_background_customer_service_call_proceeds_once_switch_is_on(self):
        settings_module.save({"autoAnalysisEnabled": True, "backlogEnabled": False, "expectedVersion": 0}, ADMIN)
        self.assertEqual(self.run_reply(BACKGROUND_CS), {"reply": "ok"})

    def test_interactive_customer_service_call_is_never_blocked_by_the_switch(self):
        # Same surface, but not a background call: must proceed regardless of the switch.
        interactive = {**REPLY, "surface": "customer_service_ai"}
        self.assertEqual(self.run_reply(interactive), {"reply": "ok"})

    def test_background_non_customer_service_surface_is_not_gated_by_the_switch(self):
        other_surface = {**REPLY, "background": True, "surface": "some_other_surface"}
        self.assertEqual(self.run_reply(other_surface), {"reply": "ok"})

    def test_background_without_any_surface_is_not_gated_by_the_switch(self):
        no_surface = {**REPLY, "background": True}
        self.assertEqual(self.run_reply(no_surface), {"reply": "ok"})


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DefaultVisionTextModelConsumerTests(TestCase):
    """model-list and model-runtime with modelType='text' include a vision model only if is_default_text_model=1."""

    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        from . import models as m
        m.AiModels.objects.all().delete()
        self.default_vision = m.AiModels.objects.create(
            id="vision-default-text",
            name="Vision Default",
            protocol="openai_compatible",
            model_type="vision",
            model_name="gpt-4o",
            base_url="https://api.openai.com/v1",
            status="enabled",
            is_default_text_model=1,
        )
        self.non_default_vision = m.AiModels.objects.create(
            id="vision-non-default",
            name="Vision Only",
            protocol="openai_compatible",
            model_type="vision",
            model_name="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            status="enabled",
            is_default_text_model=0,
        )
        self.plain_text = m.AiModels.objects.create(
            id="plain-text-model",
            name="Plain Text",
            protocol="openai_compatible",
            model_type="text",
            model_name="gpt-4.1-mini",
            base_url="https://api.openai.com/v1",
            status="enabled",
            is_default_text_model=0,
        )

    def test_model_list_text_includes_default_vision_and_excludes_non_default_vision(self):
        listed = views.consumer({"operation": "model-list", "modelType": "text"}, ADMIN, "req-list-text")
        ids = [item["id"] for item in listed["items"]]
        self.assertEqual(ids, ["vision-default-text", "plain-text-model"])
        self.assertTrue(listed["items"][0]["isDefaultTextModel"])
        self.assertNotIn("vision-non-default", ids)

    def test_model_runtime_text_allows_default_vision_and_rejects_non_default_vision(self):
        runtime = views.consumer(
            {"operation": "model-runtime", "id": "vision-default-text", "modelType": "text"},
            ADMIN,
            "req-runtime-default",
        )
        self.assertEqual(runtime["model"]["id"], "vision-default-text")
        self.assertEqual(runtime["model"]["model_type"], "vision")
        self.assertEqual(runtime["model"]["is_default_text_model"], 1)

        with self.assertRaises(AiError) as caught:
            views.consumer(
                {"operation": "model-runtime", "id": "vision-non-default", "modelType": "text"},
                ADMIN,
                "req-runtime-non-default",
            )
        self.assertEqual(caught.exception.code, "not_found")
        self.assertEqual(caught.exception.status, 404)

    def test_model_type_vision_behavior_remains_unchanged(self):
        listed = views.consumer({"operation": "model-list", "modelType": "vision"}, ADMIN, "req-list-vision")
        ids = [item["id"] for item in listed["items"]]
        self.assertEqual(set(ids), {"vision-default-text", "vision-non-default"})
        runtime = views.consumer(
            {"operation": "model-runtime", "id": "vision-non-default", "modelType": "vision"},
            ADMIN,
            "req-runtime-vision",
        )
        self.assertEqual(runtime["model"]["id"], "vision-non-default")

