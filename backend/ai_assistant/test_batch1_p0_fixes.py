"""Regression tests for Batch 1 P0 AI assistant fixes."""
from datetime import datetime, timedelta, timezone as utc
import hashlib
import hmac
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from sales.auth import Principal

from . import dingtalk_schedules as schedules, dingtalk_settings, knowledge, models as m, tests as support, views
from .policy import canonical


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class Batch1P0BackendTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call

    def setUp(self):
        support.AiDomainTests.setUp(self)
        self.admin = self.user("admin@teruisi.test", "admin", None)

    def signed_get(self, path, query, principal):
        secret = "A-valid-isolated-signing-secret-13579-abcdefghijklmnopqrstuvwxyz"
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": secret}), override_settings(
            DJANGO_INTERNAL_SECRET=secret
        ):
            headers = support.signed_headers(path, {}, principal, None)
            headers["X-Teruisi-Content-SHA256"] = hashlib.sha256(b"").hexdigest()
            message = "\n".join([
                "v1",
                headers["X-Teruisi-Timestamp"],
                headers["X-Teruisi-Request-Id"],
                "GET",
                path,
                query,
                headers["X-Teruisi-Content-SHA256"],
                headers["X-Teruisi-Principal"],
            ])
            headers["X-Teruisi-Signature"] = "v1=" + hmac.new(
                secret.encode(), message.encode(), hashlib.sha256
            ).hexdigest()
            url = f"{path}?{query}" if query else path
            return self.client.get(url, headers=headers)

    def test_knowledge_context_excerpts_oversized_top_hit_instead_of_dropping_all(self):
        long_body = ("前置背景说明。" * 80) + "核心口径探针词：毛利率等于净毛利除以净销售额。" + ("补充说明。" * 450)
        m.AiKnowledgeEntries.objects.create(
            id="k-oversized-1",
            source_type="business_metric",
            source_ref="contract/gross-margin",
            title="核心口径探针词超长文档",
            content=long_body,
            tags_json='["毛利率"]',
            allowed_roles_json='["analyst","admin"]',
            content_digest="a" * 64,
        )
        m.AiKnowledgeEntries.objects.create(
            id="k-short-2",
            source_type="business_metric",
            source_ref="contract/short",
            title="核心口径探针词简明条款",
            content="核心口径探针词简短说明：单位统一为元。",
            tags_json='["毛利率"]',
            allowed_roles_json='["analyst","admin"]',
            content_digest="b" * 64,
        )
        ctx = knowledge.context("核心口径探针词", self.owner)
        self.assertIn("<knowledge>", ctx)
        self.assertIn("k-oversized-1", ctx)
        self.assertIn("k-short-2", ctx)
        self.assertIn("毛利率等于净毛利除以净销售额", ctx)
        self.assertLessEqual(len(ctx), 3200)

    def test_model_costs_accepts_days_parameter_and_rejects_out_of_range(self):
        res = self.signed_get("/api/ai/model-costs", "days=14", self.admin)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["days"], 14)
        bad = self.signed_get("/api/ai/model-costs", "days=31", self.admin)
        self.assertEqual(bad.status_code, 400)

    def test_lightweight_writes_and_pi_gateway_do_not_starve_when_primary_slots_full(self):
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        try:
            chat_res = self.call("/api/ai/chat", {"clientRequestId": "slot-check-chat", "message": "hi"})
            self.assertEqual(chat_res.status_code, 429)

            mem_res = self.call(
                "/api/ai/memories",
                {
                    "kind": "preference",
                    "key": "slot_test_pref",
                    "content": "偏好先给结论再展开明细。",
                    "confirmed": True,
                },
            )
            self.assertEqual(mem_res.status_code, 201, mem_res.content)

            gw_res = self.call("/api/ai/pi/gateway", {"action": "probe"})
            self.assertNotEqual(gw_res.status_code, 429)
        finally:
            views._primary_slots.release()
            views._primary_slots.release()

    def test_same_minute_dingtalk_schedules_are_both_admitted_without_missed_window_kill(self):
        config = {
            "version": 1,
            "enabled": True,
            "profile": "corp1:user1",
            "corpId": "corp1",
            "unifiedAppId": "app1",
            "robotCode": "robot1",
            "robotName": "志高助手",
            "groups": [{"id": "cid-1", "name": "测试群聊"}],
            "bindings": [{"senderId": "staff", "ownerEmail": self.admin.email, "role": "admin", "scope": None}],
        }
        dingtalk_settings.initialize(config)
        base_payload = {
            "prompt": "汇报今日经营",
            "cadence": "daily",
            "hour": 9,
            "minute": 0,
            "day": 1,
            "targetType": "group",
            "targetId": "cid-1",
            "senderId": "staff",
            "enabled": True,
        }
        s1 = schedules.save({**base_payload, "name": "晨报一"}, self.admin)["item"]
        s2 = schedules.save({**base_payload, "name": "晨报二"}, self.admin)["item"]
        due_time = datetime(2026, 12, 15, 1, 0, 0, tzinfo=utc.utc)  # 09:00 Asia/Shanghai
        m.AiDingTalkSchedule.objects.filter(pk__in=[s1["id"], s2["id"]]).update(next_run_at=due_time)

        def accepted_delivery(_session, _content, *, before_send):
            before_send()
            return {"platform": "dingtalk", "state": "accepted", "receiptSha256": "a" * 64, "delivery": {}}

        def bg(_principal, _action, _payload):
            return {"principal": {"email": self.admin.email, "displayName": self.admin.display_name, "role": "admin", "scope": None}}

        with patch.object(timezone, "now", return_value=due_time + timedelta(seconds=5)), \
             patch("ai_assistant.transport.edge", side_effect=bg), \
             patch.object(schedules.chat, "answer", return_value={"reply": "晨报一结果"}):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(config), Mock(side_effect=accepted_delivery)))

        with patch.object(timezone, "now", return_value=due_time + timedelta(minutes=6, seconds=5)), \
             patch("ai_assistant.transport.edge", side_effect=bg), \
             patch.object(schedules.chat, "answer", return_value={"reply": "晨报二结果"}):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(config), Mock(side_effect=accepted_delivery)))

        r1 = m.AiDingTalkScheduleRun.objects.get(schedule_id=s1["id"], scheduled_at=due_time)
        r2 = m.AiDingTalkScheduleRun.objects.get(schedule_id=s2["id"], scheduled_at=due_time)
        self.assertEqual(r1.status, "sent")
        self.assertEqual(r2.status, "sent")
