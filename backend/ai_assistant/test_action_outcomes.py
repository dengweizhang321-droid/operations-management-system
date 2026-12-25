"""Confirmed actions always end in a truthful state, and stale data needs a person."""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings

from . import action_drafts, dingtalk_settings, models as m, policy, tests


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
