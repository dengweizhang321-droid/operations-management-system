"""Confirmed actions always end in a truthful state, and stale data needs a person."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import action_drafts, action_outcomes, dingtalk_settings, models as m, policy, tests
from .policy import AiError
from .project_models import AiConfirmedActionDraft


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ActionOutcomeTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("boss@example.invalid", "admin", None)

    def draft(self, action_kind, payload, **extra):
        return action_drafts.create_draft(
            {"actionKind": action_kind, "title": "t", "payload": payload, **extra}, self.admin,
        )["item"]

    def confirm(self, item):
        return action_drafts.confirm_and_execute(
            {"action": "confirm", "id": item["id"], "expectedDigest": item["payloadDigest"]}, self.admin,
        )

    def test_system_switch_is_saved_inside_the_write_gate(self):
        dingtalk_settings.initialize({
            "enabled": True, "profile": "corp:operator", "corpId": "corp", "unifiedAppId": "app",
            "robotCode": "robot", "robotName": "志高助手", "groups": [],
        })
        depths = []
        original = m.AiDingTalkSettings.save

        def save(row, *args, **kwargs):
            depths.append(policy._mutation_depth.get())
            return original(row, *args, **kwargs)

        item = self.draft("system_config_update_draft", {"target": "dingtalk_colleagues", "allowAllColleagues": True})
        with patch.object(m.AiDingTalkSettings, "save", save):
            result = self.confirm(item)
        self.assertEqual(result["item"]["status"], "executed")
        self.assertEqual(depths, [1])

    def _interrupted(self, action_kind, payload):
        item = self.draft(action_kind, payload)
        AiConfirmedActionDraft.objects.filter(id=item["id"]).update(
            status="confirmed", confirmed_at=timezone.now() - timedelta(days=2))
        return item

    def test_interrupted_run_ends_as_unknown_even_while_the_receipt_says_processing(self):
        item = self._interrupted("inventory_plan_action", {
            "subAction": "batch_create_plans", "warehouse": "w", "items": [{"productCode": "A", "plannedQuantity": 1}]})
        processing = lambda ids, principal: {request_id: {"status": "processing"} for request_id in ids}
        with patch.object(action_outcomes, "_query_receipts", processing):
            with self.assertRaisesMessage(AiError, "仍记录这次请求在执行中"):
                self.confirm(item)
        row = AiConfirmedActionDraft.objects.get(id=item["id"])
        self.assertEqual((row.status, action_outcomes.stored_outcome(row)), ("failed", "unknown"))

    def test_interrupted_runs_are_closed_without_a_reply(self):
        item = self._interrupted("dingtalk_todo_draft", {"title": "a"})
        fresh = self.draft("dingtalk_todo_draft", {"title": "b"})
        AiConfirmedActionDraft.objects.filter(id=fresh["id"]).update(status="confirmed", confirmed_at=timezone.now())
        self.assertEqual(action_outcomes.close_stale_confirmed(), 1)
        states = dict(AiConfirmedActionDraft.objects.values_list("id", "status"))
        self.assertEqual((states[item["id"]], states[fresh["id"]]), ("failed", "confirmed"))
