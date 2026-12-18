"""Regression tests for DingTalk bounded convergence, internal SSE keepalive,
multi-session concurrency, fast-lane delivery, Chrome render semaphore,
scheduled quota isolation, role-tiered quotas, and inter-schedule pacing."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import threading
import time
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from sales.auth import Principal
from . import (
    chat,
    dingtalk as service,
    dingtalk_format,
    dingtalk_schedules as schedules,
    dingtalk_settings,
    models as m,
    provider,
    tests,
)
from .policy import AiError, EMPTY_BUSINESS_SCOPE, canonical
from .test_dataset_chat import wire
from .test_dingtalk import catalog


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DingTalkConcurrencyAndConvergenceTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = Principal(
            "admin@example.test", "admin@example.test", "admin", None
        )
        self.user("admin@example.test", "admin", None)
        self.config = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [{"id": "group", "name": "测试群聊"}],
            "bindings": [
                {
                    "senderId": "staff",
                    "ownerEmail": self.owner.email,
                    "role": self.owner.role,
                    "scope": self.owner.scope,
                },
                {
                    "senderId": "staff2",
                    "ownerEmail": self.other.email,
                    "role": self.other.role,
                    "scope": self.other.scope,
                },
                {
                    "senderId": "admin_staff",
                    "ownerEmail": self.admin.email,
                    "role": "admin",
                    "scope": None,
                },
            ],
        }
        self.send = Mock()

    def _msg(self, **changes):
        return {
            "robotCode": "robot",
            "senderCorpId": "corp",
            "senderStaffId": "staff",
            "conversationType": "1",
            "conversationId": "dm-1",
            "msgtype": "text",
            "msgId": "msg-1",
            "createAt": int(timezone.now().timestamp() * 1000),
            "text": {"content": "分析一下德玛仕的变化，对标优势和弱势"},
            **changes,
        }

    def test_dingtalk_caps_tool_rounds_at_7_and_forces_final_turn(self):
        self.model.max_tool_rounds = 60
        self.model.max_total_tool_calls = 120
        self.model.save(update_fields=["max_tool_rounds", "max_total_tool_calls"])
        service.accept(self.config, self._msg(msgId="cap-7"))
        replies = [
            wire("openai_compatible", "get_sales_summary", {})
            for _ in range(chat.DINGTALK_MAX_TOOL_ROUNDS - 1)
        ] + [
            wire("openai_compatible", answer="已完成德玛仕竞品对比结论与调整建议。")
        ]
        observed_tools_disabled = []
        real_turn = provider.turn

        def spy_turn(*args, **kwargs):
            observed_tools_disabled.append(bool(kwargs.get("tools_disabled")))
            return real_turn(*args, **kwargs)

        with patch.object(chat.transport, "catalog", return_value=catalog()), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {"sales": {"through": "2026-12-17"}}}), \
                patch.object(provider, "decrypt", return_value="test"), \
                patch.object(provider, "bounded_json", side_effect=replies), \
                patch.object(chat.provider, "turn", side_effect=spy_turn):
            service.step(lambda: self.config, self.send)

        self.assertEqual(len(observed_tools_disabled), chat.DINGTALK_MAX_TOOL_ROUNDS)
        self.assertEqual(
            observed_tools_disabled,
            [False] * (chat.DINGTALK_MAX_TOOL_ROUNDS - 1) + [True],
        )
        receipt = m.AiDingTalkReceipt.objects.get()
        self.assertEqual(receipt.status, "ready")
        self.assertIn("德玛仕竞品对比结论", receipt.reply)

    def test_dingtalk_triggers_early_final_turn_at_90_seconds_remaining(self):
        self.model.max_tool_rounds = 60
        self.model.save(update_fields=["max_tool_rounds"])
        service.accept(self.config, self._msg(msgId="early-brake"))
        replies = [
            wire("openai_compatible", "get_sales_summary", {}),
            wire("openai_compatible", answer="基于首轮数据提前收口输出完整结论。"),
        ]
        observed_tools_disabled = []
        real_turn = provider.turn

        def spy_turn(*args, **kwargs):
            observed_tools_disabled.append(bool(kwargs.get("tools_disabled")))
            return real_turn(*args, **kwargs)

        # Round 1 sees 350s left (query), Round 2 sees 85s <= 90s (forced final_turn).
        budgets = iter([350.0, 85.0, 80.0, 75.0])

        with patch.object(chat.transport, "catalog", return_value=catalog()), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {"sales": {"through": "2026-12-17"}}}), \
                patch.object(chat.transport, "remaining_budget", side_effect=lambda default=None: next(budgets, 70.0)), \
                patch.object(provider, "decrypt", return_value="test"), \
                patch.object(provider, "bounded_json", side_effect=replies), \
                patch.object(chat.provider, "turn", side_effect=spy_turn):
            service.step(lambda: self.config, self.send)

        self.assertEqual(observed_tools_disabled, [False, True])
        receipt = m.AiDingTalkReceipt.objects.get()
        self.assertEqual(receipt.status, "ready")
        self.assertIn("提前收口", receipt.reply)

    def test_dingtalk_uses_internal_sse_when_model_sse_probe_passed(self):
        self.model.last_test_result = canonical({
            "kind": "provider-capabilities-v1",
            "sse": {"status": "passed"},
            "nonStreaming": {"status": "passed"},
        })
        self.model.save(update_fields=["last_test_result"])
        service.accept(self.config, self._msg(msgId="sse-on"))
        seen_on_text = []

        def fake_turn(model, frames, system, tools, **kwargs):
            seen_on_text.append(callable(kwargs.get("on_text")))
            if callable(kwargs.get("on_text")):
                kwargs["on_text"]("流式保活完成分析。")
            return {"text": "流式保活完成分析。", "calls": [], "usage": None}

        with patch.object(chat.transport, "catalog", return_value=catalog()), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {"sales": {"through": "2026-12-17"}}}), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            service.step(lambda: self.config, self.send)

        self.assertEqual(seen_on_text, [True])
        audit_row = m.AiToolAuditLogs.objects.filter(tool_name="ai_chat_provider", status="started").first()
        self.assertIsNotNone(audit_row)
        self.assertEqual(json.loads(audit_row.arguments_json)["responseMode"], "sse")

    def test_multi_session_parallel_claim_and_same_session_serialization(self):
        id_a1 = service.accept(self.config, self._msg(msgId="a-1", senderStaffId="staff", conversationId="dm-a"))
        id_a2 = service.accept(self.config, self._msg(msgId="a-2", senderStaffId="staff", conversationId="dm-a"))
        id_b1 = service.accept(self.config, self._msg(msgId="b-1", senderStaffId="staff2", conversationId="dm-b"))

        c1 = service._claim_receipt(mode="work")
        self.assertEqual(c1.id, id_a1)
        self.assertEqual(c1.status, "running")

        # Session A is busy -> second worker claims Session B in parallel, skipping a-2.
        c2 = service._claim_receipt(mode="work")
        self.assertEqual(c2.id, id_b1)
        self.assertEqual(c2.status, "running")

        # No non-busy queued session left -> returns None while a-2 waits.
        self.assertIsNone(service._claim_receipt(mode="work"))
        self.assertEqual(m.AiDingTalkReceipt.objects.get(pk=id_a2).status, "queued")

        # Even while a-1 is 'ready' (waiting for delivery), a-2 stays queued so reply arrives before next ack.
        m.AiDingTalkReceipt.objects.filter(pk=id_a1).update(status="ready", reply="答复1")
        self.assertIsNone(service._claim_receipt(mode="work"))

        # Fast-lane delivery claims a-1 immediately.
        d1 = service._claim_receipt(mode="delivery")
        self.assertEqual(d1.id, id_a1)
        self.assertEqual(d1.status, "sending")

        # Once a-1 is 'sent', a-2 becomes eligible for work.
        m.AiDingTalkReceipt.objects.filter(pk=id_a1).update(status="sent")
        c3 = service._claim_receipt(mode="work")
        self.assertEqual(c3.id, id_a2)

    def test_fast_lane_delivery_claims_confirm_shortcut_while_ai_slots_busy(self):
        id_slow = service.accept(self.config, self._msg(msgId="slow-1", senderStaffId="staff", conversationId="dm-a"))
        id_confirm = service.accept(
            self.config,
            self._msg(
                msgId="confirm-1",
                senderStaffId="admin_staff",
                conversationId="dm-admin",
                text={"content": "确认 AB23"},
            ),
        )
        m.AiDingTalkReceipt.objects.filter(pk=id_slow).update(status="running")

        fast = service._claim_receipt(mode="delivery")
        self.assertIsNotNone(fast)
        self.assertEqual(fast.id, id_confirm)
        self.assertEqual(fast.status, "running")

    def test_scheduled_runs_are_isolated_from_admin_personal_quotas(self):
        now = timezone.now()
        # Saturate L1 admin's personal active (4) and daily (200) interactive quotas.
        for i in range(4):
            m.AiChatRequestReceipts.objects.create(
                id=f"active-{i}",
                owner_email=self.admin.email,
                client_request_id=f"web-active-{i}",
                request_digest="d",
                status="processing",
                model_id=self.model.id,
                admitted_at=now,
                updated_at=now,
            )
        # Interactive 5th request must hit 429.
        with self.assertRaises(AiError) as caught:
            chat.answer(
                {"clientRequestId": "web-5", "message": "查销售"},
                self.admin,
                "req-web-5",
            )
        self.assertEqual((caught.exception.code, caught.exception.status), ("ai_chat_quota_exceeded", 429))

        # Scheduled task owned by the same admin MUST still be admitted cleanly.
        session = m.AiDingTalkSession.objects.create(
            id="sched-sess-1",
            config_digest="cfg",
            corp_id="corp",
            robot_code="robot",
            sender_id="admin_staff",
            conversation_type="1",
            external_conversation_id="dm-admin",
            owner_email=self.admin.email,
            scope_json="null",
        )
        with patch.object(chat.transport, "catalog", return_value=catalog()), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {"sales": {"through": "2026-12-17"}}}), \
                patch.object(provider, "decrypt", return_value="test"), \
                patch.object(provider, "bounded_json", return_value=wire("openai_compatible", answer="定时汇总完成")):
            res = chat.answer(
                {
                    "clientRequestId": "ding-scheduled-run-1",
                    "message": "每日播报",
                    "conversationId": None,
                    "workspaceModule": "ai",
                },
                self.admin,
                "sched-run-1",
                dingtalk_session=session,
                channel_guard=lambda: self.admin,
                is_scheduled=True,
            )
        self.assertIn("定时汇总完成", res["reply"])

        # Conversely, 4 active scheduled runs must NOT block admin's personal interactive request.
        m.AiChatRequestReceipts.objects.all().delete()
        for i in range(4):
            m.AiChatRequestReceipts.objects.create(
                id=f"sched-active-{i}",
                owner_email=self.admin.email,
                client_request_id=f"ding-scheduled-active-{i}",
                request_digest="d",
                status="processing",
                model_id=self.model.id,
                admitted_at=now,
                updated_at=now,
            )
        with patch.object(chat.transport, "catalog", return_value=catalog()), \
                patch.object(provider, "decrypt", return_value="test"), \
                patch.object(provider, "bounded_json", return_value=wire("openai_compatible", answer="管理员交互不受定时任务影响")):
            res2 = chat.answer(
                {"clientRequestId": "web-after-sched", "message": "你好"},
                self.admin,
                "req-after-sched",
            )
        self.assertIn("管理员交互不受定时任务影响", res2["reply"])

        # Security check: Web caller cannot spoof the reserved 'ding-scheduled-' prefix to bypass personal quota.
        with self.assertRaises(AiError) as spoof:
            chat.answer(
                {"clientRequestId": "ding-scheduled-spoof-1", "message": "绕过配额"},
                self.owner,
                "req-spoof-1",
            )
        self.assertEqual((spoof.exception.code, spoof.exception.status), ("invalid_request", 400))

    def test_role_tiered_quota_limits(self):
        l3 = Principal("colleague-001@dingtalk.local", "colleague-001@dingtalk.local", "viewer", EMPTY_BUSINESS_SCOPE)
        scoped_admin = Principal("scoped@example.test", "scoped@example.test", "admin", {"platforms": ["jd"]})
        self.assertEqual(chat._owner_chat_quota_limits(self.admin), (4, 200))
        self.assertEqual(chat._owner_chat_quota_limits(self.owner), (2, 80))
        self.assertEqual(chat._owner_chat_quota_limits(scoped_admin), (2, 80))
        self.assertEqual(chat._owner_chat_quota_limits(l3), (1, 30))

    def test_chrome_render_semaphore_bounds_concurrency_to_two(self):
        analysis = {
            "metrics": [
                {"label": "净销售额", "value": "44.20", "unit": "万元"},
                {"label": "大毛利率", "value": "47.60", "unit": "%"},
            ],
            "chart": {
                "type": "rank",
                "title": "各平台净销售额",
                "unit": "万元",
                "points": [
                    {"label": "天猫", "value": 19.77},
                    {"label": "京东", "value": 14.46},
                ],
            },
        }
        lock = threading.Lock()
        active = 0
        peak = 0

        def fake_run(cmd, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.08)
                # Write a tiny valid-header PNG stub into --screenshot=<path>
                for arg in cmd:
                    if arg.startswith("--screenshot="):
                        with open(arg.split("=", 1)[1], "wb") as fp:
                            fp.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
                return Mock(returncode=0)
            finally:
                with lock:
                    active -= 1

        with patch.object(dingtalk_format.os.path, "isfile", return_value=True), \
                patch.object(dingtalk_format.os, "access", return_value=True), \
                patch.object(dingtalk_format.subprocess, "run", side_effect=fake_run), \
                patch.object(dingtalk_format, "_crop_png_bottom_bytes", side_effect=lambda raw, pad_px=40: raw):
            with ThreadPoolExecutor(max_workers=4) as pool:
                outputs = list(
                    pool.map(
                        lambda i: dingtalk_format.render_executive_chart_png(f"快报{i}", analysis),
                        range(4),
                    )
                )

        self.assertEqual(len(outputs), 4)
        self.assertTrue(all(isinstance(o, bytes) and o.startswith(b"\x89PNG\r\n\x1a\n") for o in outputs))
        self.assertLessEqual(peak, dingtalk_format._CHROME_RENDER_MAX_CONCURRENCY)
        self.assertGreaterEqual(peak, 2)

    def test_schedule_inter_dispatch_pacing_defers_immediate_sibling_then_runs(self):
        dingtalk_settings.initialize(self.config)
        now = timezone.now()
        due_at = now - timedelta(seconds=10)
        s1 = m.AiDingTalkSchedule.objects.create(
            id="sched-pace-1",
            name="定时任务A",
            enabled=True,
            cadence="daily",
            hour=9,
            minute=0,
            day=0,
            target_type="group",
            target_id="group",
            sender_id="admin_staff",
            owner_email=self.admin.email,
            prompt="播报A",
            content_type="text",
            next_run_at=due_at,
        )
        s2 = m.AiDingTalkSchedule.objects.create(
            id="sched-pace-2",
            name="定时任务B",
            enabled=True,
            cadence="daily",
            hour=9,
            minute=0,
            day=0,
            target_type="group",
            target_id="group",
            sender_id="admin_staff",
            owner_email=self.admin.email,
            prompt="播报B",
            content_type="text",
            next_run_at=due_at,
        )

        def accepted_delivery(session, content, before_send=None):
            if before_send:
                before_send()
            return {"platform": "dingtalk", "state": "accepted", "receiptSha256": "a" * 64, "delivery": {}}

        def background(*args, **kwargs):
            return {"principal": {"email": self.admin.email, "role": "admin", "scope": None, "status": "active"}}

        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=accepted_delivery)
        with patch("ai_assistant.transport.edge", side_effect=background), \
                patch.object(schedules.chat, "answer", return_value={"reply": "汇总完成"}):
            # Step 1: admits both s1 & s2, runs whichever sibling orders first.
            self.assertTrue(schedules.step(reader, sender, min_dispatch_interval_seconds=45))
            runs = list(m.AiDingTalkScheduleRun.objects.filter(schedule__in=[s1, s2]))
            self.assertEqual(len(runs), 2)
            done_runs = [r for r in runs if r.status == "sent"]
            queued_runs = [r for r in runs if r.status == "queued"]
            self.assertEqual((len(done_runs), len(queued_runs)), (1, 1))
            first_done, second_queued = done_runs[0], queued_runs[0]

            # Step 2 (immediately after first_done completed): politely deferred while within 45s interval.
            self.assertFalse(schedules.step(reader, sender, min_dispatch_interval_seconds=45))
            second_queued.refresh_from_db()
            self.assertEqual(second_queued.status, "queued")

            # Simulate 50 seconds elapsed since first_done completed -> sibling runs cleanly.
            m.AiDingTalkScheduleRun.objects.filter(pk=first_done.id).update(
                completed_at=timezone.now() - timedelta(seconds=50)
            )
            self.assertTrue(schedules.step(reader, sender, min_dispatch_interval_seconds=45))
            second_queued.refresh_from_db()
            self.assertEqual(second_queued.status, "sent")
