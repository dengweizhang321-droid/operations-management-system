"""Comprehensive RA-2 tests: migration 0110, AI Chat delivery channel, upgraded work-trace, and @me mention archive."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
import importlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from sales.auth import Principal

from . import (
    action_drafts,
    chat,
    daily_work_trace,
    dingtalk_mention_archive as mention_archive,
    dingtalk_schedules as schedules,
    dingtalk_settings,
    dingtalk_transport as platform,
    dws_bridge,
    health,
    models as m,
    system_actions,
    tests as support,
    work_trace_bridge,
)
from .policy import AiError, canonical
from .test_daily_work_trace import (
    L2_OPERATOR,
    L2_SCOPED_ADMIN,
    L3_COLLEAGUE,
    MCP_GENERIC_ADMIN,
    MCP_SERVICE_ADMIN,
    OTHER_ADMIN,
    _background,
    _sample_dingtalk_resp,
    _sample_local_resp,
)
from .tests import ADMIN


def _upgraded_dingtalk_resp(start_date="2026-12-29", end_date="2026-12-29"):
    base = _sample_dingtalk_resp(start_date, end_date)
    base["result"]["sectionStatus"]["stockPlanMessages"] = "ok"
    base["result"]["sectionStatus"]["directMessages"] = "ok"
    base["result"]["stockPlanMessages"] = [
        {
            "sentAt": f"{start_date}T11:05:00+08:00",
            "senderName": "供应链小王",
            "text": "志高桌面直饮机 ZG-YR01 规格黑色 计划备货 200 台，供应商：佛山A厂，跟进人：李四",
        },
        {
            "sentAt": f"{start_date}T11:10:00+08:00",
            "senderName": "供应链小王",
            "text": "特睿思冷萃壶 TRS-09 备货 100 台",
        },
    ]
    base["result"]["directMessages"] = [
        {
            "peerName": "张三",
            "isSelfTransfer": False,
            "repliedByMe": True,
            "receivedCount": 1,
            "sentCount": 1,
            "messages": [
                {
                    "sentAt": f"{start_date}T13:10:00+08:00",
                    "direction": "received",
                    "senderName": "张三",
                    "messageType": "text",
                    "text": "请确认京东自营下周活动价",
                },
                {
                    "sentAt": f"{start_date}T13:20:00+08:00",
                    "direction": "sent",
                    "senderName": "邓伟章",
                    "messageType": "text",
                    "text": "已核对毛利表，维持 299 元",
                },
            ],
        },
        {
            "peerName": "邓伟章",
            "isSelfTransfer": True,
            "repliedByMe": True,
            "receivedCount": 0,
            "sentCount": 1,
            "messages": [
                {
                    "sentAt": f"{start_date}T18:00:00+08:00",
                    "direction": "sent",
                    "senderName": "邓伟章",
                    "messageType": "file",
                    "text": "草稿备份.xlsx",
                }
            ],
        },
    ]
    return base


def _upgraded_local_resp(start_date="2026-12-29", end_date="2026-12-29"):
    base = _sample_local_resp(start_date, end_date)
    base["git"]["publishedReceipt"] = {
        "status": "succeeded",
        "commit": "abc1234567890",
        "subject": "feat(work-trace): 上线每日痕迹增强",
        "publishedAt": f"{start_date}T19:00:00+08:00",
        "restarted": ["worker", "ai_writer"],
    }
    return base


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class MentionArchiveAndAiChatDeliveryTests(TestCase):
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        self.user(OTHER_ADMIN.email, role="admin", scope=None)
        self.user(L2_OPERATOR.email, role="operator", scope=L2_OPERATOR.scope)
        self.user(L2_SCOPED_ADMIN.email, role="admin", scope=L2_SCOPED_ADMIN.scope)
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
                {"senderId": "staff-admin", "ownerEmail": ADMIN.email, "role": "admin", "scope": None},
                {"senderId": "staff-other-admin", "ownerEmail": OTHER_ADMIN.email, "role": "admin", "scope": None},
                {"senderId": "staff-op", "ownerEmail": L2_OPERATOR.email, "role": "operator", "scope": L2_OPERATOR.scope},
            ],
        }
        dingtalk_settings.initialize(self.config)
        self._tmpdir = tempfile.TemporaryDirectory()
        self.config_file = Path(self._tmpdir.name) / "dingtalk-ask.json"
        self.config_file.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmpdir.cleanup()

    # ------------------------------------------------------------------
    # 1. Migration 0110 constraints & fields
    # ------------------------------------------------------------------
    def test_migration_0110_sql_and_dependencies(self):
        mig = importlib.import_module("ai_assistant.migrations.0110_schedule_ai_chat_and_mention_archive")
        self.assertEqual(mig.Migration.dependencies, [("ai_assistant", "0109_daily_work_trace_schedule_mode")])

        fwd_exec = mig.build_execution_mode_constraint_sql(mig._CURRENT, include_mention_archive_dm=True)
        rev_exec = mig.build_execution_mode_constraint_sql(mig._PREVIOUS, include_mention_archive_dm=False)
        deliv_sql = mig.build_delivery_channel_constraint_sql()

        self.assertIn("'dingtalk_mention_archive'", fwd_exec)
        self.assertIn("execution_mode NOT IN ('daily_work_trace', 'dingtalk_mention_archive')", fwd_exec)
        self.assertNotIn("'dingtalk_mention_archive'", rev_exec)
        self.assertIn("execution_mode <> 'daily_work_trace'", rev_exec)
        self.assertIn("delivery_channel IN ('dingtalk', 'ai_chat', 'both')", deliv_sql)
        self.assertIn("content_type = 'text' OR delivery_channel = 'dingtalk'", deliv_sql)
        self.assertIn("execution_mode NOT IN (", deliv_sql)
        self.assertIn("'daily_sales_report'", deliv_sql)
        self.assertIn("OR delivery_channel = 'dingtalk'", deliv_sql)
        # Low-2: health.py checks ai_schedule_delivery_channel constraint
        health_src = Path(health.__file__).read_text(encoding="utf-8")
        self.assertIn('"ai_schedule_delivery_channel"', health_src)

    # ------------------------------------------------------------------
    # 2. Upgraded daily_work_trace: passthrough, prompt rules, full AI chat, trimming
    # ------------------------------------------------------------------
    def test_daily_work_trace_passthrough_prompt_rules_and_renderers(self):
        prompt = daily_work_trace.WORK_TRACE_SYSTEM_PROMPT
        for required_phrase in (
            "事实日期",
            "填写日期",
            "stockPlanMessages",
            "志高商品",
            "特睿思商品",
            "directMessages",
            "isSelfTransfer",
            "publishedReceipt",
            "MAC-PUBLISHED.json",
            "recentReports",
            "私聊来件与回复情况",
            "不要在正文或注脚里写",
        ):
            self.assertIn(required_phrase, prompt)

        captured_dt_params = {}

        def fake_dws_call(cmd, params, principal, **kwargs):
            captured_dt_params["cmd"] = cmd
            captured_dt_params["params"] = params
            return _upgraded_dingtalk_resp()

        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", side_effect=fake_dws_call),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_upgraded_local_resp()),
        ):
            facts = daily_work_trace.collect_work_traces(
                ADMIN,
                start_date="2026-12-29",
                end_date="2026-12-29",
                budget_seconds=60,
                mode="scheduled",
            )

        self.assertEqual(captured_dt_params["params"]["budgetSeconds"], 52)
        self.assertEqual(len(facts["dingtalk"]["stockPlanMessages"]), 2)
        self.assertEqual(len(facts["dingtalk"]["directMessages"]), 2)
        self.assertEqual(facts["git"]["publishedReceipt"]["commit"], "abc1234567890")
        self.assertEqual(facts["opsSystem"]["publishedReceipt"]["commit"], "abc1234567890")
        self.assertEqual(facts["summaryCounts"]["dingtalkStockPlan"], 2)
        self.assertEqual(facts["summaryCounts"]["dingtalkDirectPeers"], 2)

        long_reply = "事实日期：2026-12-29\n填写日期：2026-12-30\n\n完成工作：\n\n" + "\n".join(
            f"{i}、详细推进核心经营与研发事项，保留完整文件名与结论说明内容" * 12 for i in range(1, 14)
        )
        self.assertGreater(len(long_reply), 3500)

        ai_chat_md = daily_work_trace.render_ai_chat_reply(
            facts,
            long_reply,
            archive_result={"ok": True, "relativePath": "Documents/01-工作/台账/2026-12-29.md"},
        )
        self.assertGreater(len(ai_chat_md), 3500)
        self.assertIn(long_reply, ai_chat_md)
        self.assertIn("备货群 2", ai_chat_md)
        self.assertIn("私聊 2 人", ai_chat_md)
        self.assertIn("Documents/01-工作/台账/2026-12-29.md", ai_chat_md)

        archive_md = daily_work_trace.render_archive_markdown(facts, long_reply)
        self.assertIn("### 备货计划群明细（2）", archive_md)
        self.assertIn("志高桌面直饮机 ZG-YR01", archive_md)
        self.assertIn("### 全量工作私聊明细（2 位联系人）", archive_md)
        self.assertIn("张三（收 1 / 发 1 · 本人已回复）", archive_md)
        self.assertIn("邓伟章（本人自传备份）", archive_md)
        self.assertIn("### 最近生产发布回执（MAC-PUBLISHED.json）", archive_md)
        self.assertIn("abc1234567890", archive_md)

        dt_both = daily_work_trace.render_dingtalk_reply(
            facts,
            long_reply,
            archive_result={"ok": True, "relativePath": "Documents/01-工作/台账/2026-12-29.md"},
            ai_chat_delivered=True,
        )
        self.assertLessEqual(len(dt_both), daily_work_trace.DINGTALK_MAX_REPLY_CHARS)
        self.assertIn("完整内容已同步至系统 AI 对话", dt_both)

        # Oversized stockPlanMessages + directMessages + projectGroupMessages trimmed within 110 KB
        huge_dt = _upgraded_dingtalk_resp()
        huge_dt["result"]["stockPlanMessages"] = [
            {"sentAt": "2026-12-29T11:00:00+08:00", "senderName": "王", "text": "志高备货计划明细" * 50}
            for _ in range(120)
        ]
        huge_dt["result"]["directMessages"] = [
            {
                "peerName": f"同事{i}",
                "isSelfTransfer": False,
                "repliedByMe": False,
                "receivedCount": 15,
                "sentCount": 0,
                "messages": [
                    {"sentAt": "2026-12-29T12:00:00+08:00", "direction": "received", "senderName": f"同事{i}", "messageType": "text", "text": "私聊长消息内容" * 40}
                    for _ in range(15)
                ],
            }
            for i in range(25)
        ]
        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=huge_dt),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_upgraded_local_resp()),
        ):
            trimmed = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29", mode="scheduled", budget_seconds=60)
        self.assertLessEqual(len(canonical(trimmed).encode("utf-8")), daily_work_trace.SCHEDULED_MAX_UTF8_BYTES)
        self.assertTrue(bool(trimmed["truncatedCounts"]))

    # ------------------------------------------------------------------
    # 3. delivery_channel: ai_chat & both (native web AiConversations, no truncation)
    # ------------------------------------------------------------------
    def test_delivery_channel_ai_chat_creates_native_web_conversation_without_dingtalk_send(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            # Rejects non-dingtalk deliveryChannel on deterministic / non-text tasks
            with self.assertRaises(AiError):
                schedules.save(
                    {
                        "name": "确定性任务误配ai_chat",
                        "prompt": "巡检",
                        "executionMode": "daily_sales_report",
                        "deliveryChannel": "ai_chat",
                        "cadence": "daily",
                        "hour": 9,
                        "minute": 0,
                        "day": 1,
                        "targetType": "group",
                        "targetId": "group",
                        "senderId": "staff-admin",
                        "enabled": False,
                    },
                    ADMIN,
                )

            item = schedules.save(
                {
                    "name": "08:45工作痕迹AI对话版",
                    "prompt": "整理昨日工作日志草稿",
                    "executionMode": schedules.DAILY_WORK_TRACE_MODE,
                    "deliveryChannel": "ai_chat",
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
            self.assertEqual(item["deliveryChannel"], "ai_chat")

            # Editing without deliveryChannel preserves existing value ("ai_chat")
            edited = schedules.save(
                {
                    "id": item["id"],
                    "expectedVersion": item["version"],
                    "name": "08:45工作痕迹AI对话版",
                    "prompt": "整理昨日工作日志草稿（更新）",
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
            self.assertEqual(edited["deliveryChannel"], "ai_chat")

        queued = schedules.run_now({"id": edited["id"], "expectedVersion": edited["version"]}, ADMIN)
        long_reply = "事实日期：2026-12-29\n填写日期：2026-12-30\n\n完成工作：\n\n" + "\n".join(
            f"{i}、完整保留三千五百字以上正文绝对不截断的具体业务进展明细" * 9 for i in range(1, 15)
        )
        self.assertGreater(len(long_reply), 3500)

        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_upgraded_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_upgraded_local_resp()),
            patch.object(
                work_trace_bridge,
                "archive_markdown",
                return_value={"ok": True, "relativePath": "Documents/01-工作/每日工作痕迹台账/2026-12/2026-12-29.md"},
            ),
            patch.object(schedules.chat, "answer", return_value={"reply": long_reply}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))

        # DingTalk sender MUST NOT be called when delivery_channel == "ai_chat"
        sender.assert_not_called()

        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertEqual(run.delivery_status, "succeeded")
        self.assertTrue(bool(run.conversation_id))

        conv = m.AiConversations.objects.get(pk=run.conversation_id)
        self.assertEqual(conv.created_by, ADMIN.email.lower())
        # Must NOT have an AiDingTalkSession linked
        self.assertFalse(m.AiDingTalkSession.objects.filter(conversation=conv).exists())
        # Must have scope & workspace module="ai"
        self.assertTrue(m.AiConversationScopes.objects.filter(conversation=conv).exists())
        ws = m.AiConversationWorkspace.objects.get(conversation=conv)
        self.assertEqual(ws.module_key, "ai")

        # Must be visible in native web chat.listing
        listed_convs = chat.listing({}, ADMIN)
        self.assertIn(conv.id, [c["id"] for c in listed_convs["items"]])

        # Messages: ordinal=1 user, ordinal=2 assistant with FULL >3500 char body
        msgs = list(m.AiConversationMessages.objects.filter(conversation_id=conv.id).order_by("ordinal"))
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].ordinal, 1)
        self.assertEqual(msgs[0].role, "user")
        self.assertEqual(msgs[1].ordinal, 2)
        self.assertEqual(msgs[1].role, "assistant")
        self.assertGreater(len(msgs[1].content), 3500)
        self.assertIn(long_reply, msgs[1].content)

        # schedules.listing exposes conversationId on runs & deliveryChannel on items
        with patch.object(work_trace_bridge, "health_probe", return_value={"ok": False}):
            sched_list = schedules.listing(ADMIN)
        run_row = next(r for r in sched_list["runs"] if r["id"] == run.id)
        self.assertEqual(run_row["conversationId"], conv.id)
        self.assertEqual(run_row["stages"]["delivery"]["observation"]["stage"], "ai_chat")
        self.assertEqual(run_row["stages"]["delivery"]["observation"]["conversationId"], conv.id)

    def test_delivery_channel_both_creates_ai_chat_and_sends_dingtalk(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            item = schedules.save(
                {
                    "name": "08:45双通道工作痕迹",
                    "prompt": "整理昨日工作日志草稿",
                    "executionMode": schedules.DAILY_WORK_TRACE_MODE,
                    "deliveryChannel": "both",
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        long_reply = "事实日期：2026-12-29\n填写日期：2026-12-30\n\n完成工作：\n\n" + "\n".join(
            f"{i}、双通道完整内容验证明细文字" * 20 for i in range(1, 15)
        )
        self.assertGreater(len(long_reply), 3500)
        sent_holder = {}

        def fake_send(session, content, *, before_send):
            before_send()
            sent_holder["content"] = content
            return platform.validate_receipt({"processQueryKey": "synthetic-both-receipt"})

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_upgraded_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_upgraded_local_resp()),
            patch.object(
                work_trace_bridge,
                "archive_markdown",
                return_value={"ok": True, "relativePath": "Documents/01-工作/台账/2026-12-29.md"},
            ),
            patch.object(schedules.chat, "answer", return_value={"reply": long_reply}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), fake_send))

        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertTrue(bool(run.conversation_id))
        # DingTalk got truncated <= 2700 with AI chat sync note
        self.assertLessEqual(len(sent_holder["content"]), daily_work_trace.DINGTALK_MAX_REPLY_CHARS)
        self.assertIn("完整内容已同步至系统 AI 对话", sent_holder["content"])
        # AI Chat got full > 3500 char body
        assistant_msg = m.AiConversationMessages.objects.get(conversation_id=run.conversation_id, ordinal=2)
        self.assertGreater(len(assistant_msg.content), 3500)
        self.assertIn(long_reply, assistant_msg.content)

    # ------------------------------------------------------------------
    # 4. RBAC & Bridge guards for trace.dingtalk_mentions and mention_archive schedule
    # ------------------------------------------------------------------
    def test_mention_archive_rbac_blocks_non_l1_mcp_dws_readonly_group_and_other_admin(self):
        for forbidden in (L2_OPERATOR, L2_SCOPED_ADMIN, L3_COLLEAGUE, MCP_SERVICE_ADMIN, MCP_GENERIC_ADMIN):
            with self.assertRaises(AiError) as cm1:
                dws_bridge.call_readonly("trace.dingtalk_mentions", {"startDate": "2026-12-29"}, forbidden)
            self.assertEqual(cm1.exception.status, 403)
            with self.assertRaises(AiError) as cm2:
                mention_archive.collect_mention_candidates(forbidden, business_date="2026-12-29")
            self.assertEqual(cm2.exception.status, 403)

        # dws_readonly GET & POST must block trace.dingtalk_mentions even for L1 admin
        with self.assertRaises(AiError) as cm_get:
            action_drafts.handle_get(
                {"action": "dws_readonly", "command": "trace.dingtalk_mentions", "params": "{}"},
                ADMIN,
            )
        self.assertEqual(cm_get.exception.status, 403)
        with self.assertRaises(AiError) as cm_post:
            action_drafts.handle_post(
                {"action": "dws_readonly", "command": "trace.dingtalk_mentions", "params": {}},
                ADMIN,
            )
        self.assertEqual(cm_post.exception.status, 403)

        # Schedule save/run_now privacy guards for dingtalk_mention_archive
        base = {
            "name": "钉钉@我自动归档",
            "prompt": "筛选今日群聊@我可执行事项并归档",
            "executionMode": schedules.DINGTALK_MENTION_ARCHIVE_MODE,
            "deliveryChannel": "ai_chat",
            "cadence": "daily",
            "hour": 20,
            "minute": 0,
            "day": 1,
            "targetType": "person",
            "targetId": "staff-admin",
            "senderId": "staff-admin",
            "enabled": True,
        }
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            with self.assertRaises(AiError) as cm_grp:
                schedules.save({**base, "targetType": "group", "targetId": "group"}, ADMIN)
            self.assertEqual(cm_grp.exception.status, 403)

            with self.assertRaises(AiError) as cm_spoof:
                schedules.save({**base, "targetId": "staff-other-admin", "senderId": "staff-other-admin"}, ADMIN)
            self.assertEqual(cm_spoof.exception.status, 403)

            created = schedules.save(base, ADMIN)["item"]
            self.assertEqual(created["executionMode"], schedules.DINGTALK_MENTION_ARCHIVE_MODE)

            with self.assertRaises(AiError) as cm_other_edit:
                schedules.save(
                    {**base, "id": created["id"], "expectedVersion": created["version"], "targetId": "staff-other-admin", "senderId": "staff-other-admin"},
                    OTHER_ADMIN,
                )
            self.assertEqual(cm_other_edit.exception.status, 403)

            with self.assertRaises(AiError) as cm_other_run:
                schedules.run_now({"id": created["id"], "expectedVersion": created["version"]}, OTHER_ADMIN)
            self.assertEqual(cm_other_run.exception.status, 403)

    # ------------------------------------------------------------------
    # 5. dingtalk_mention_archive end-to-end: zero pending, merge/create/verify, idempotency, >30 cap, failure
    # ------------------------------------------------------------------
    def _create_mention_schedule(self, delivery_channel="ai_chat"):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            return schedules.save(
                {
                    "name": "钉钉@我自动归档",
                    "prompt": "筛选群聊@我可执行工作事项",
                    "executionMode": schedules.DINGTALK_MENTION_ARCHIVE_MODE,
                    "deliveryChannel": delivery_channel,
                    "cadence": "daily",
                    "hour": 20,
                    "minute": 0,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]

    def test_mention_archive_zero_pending_skips_llm_and_delivers_summary(self):
        item = self._create_mention_schedule("ai_chat")
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        mention_resp = {
            "ok": True,
            "result": {
                "startDate": "2026-12-30",
                "endDate": "2026-12-30",
                "complete": True,
                "scannedCount": 3,
                "skippedSingleChat": 1,
                "skippedOutOfWindow": 1,
                "mentions": [
                    {
                        "openMessageId": "msg-already-1",
                        "groupName": "志高项目组",
                        "senderName": "同事A",
                        "sentAt": "2026-12-30T10:00:00+08:00",
                        "text": "@邓伟章 请核对价格",
                    }
                ],
            },
        }
        existing_tasks_resp = {
            "items": [
                {
                    "id": "wf-old-1",
                    "title": "核对价格",
                    "workContent": "核对活动价格（来源群：志高项目组｜2026-12-30T10:00:00+08:00｜[钉钉来源ID:msg-already-1]）",
                    "status": "待开始",
                }
            ],
            "pagination": {"page": 1, "pageSize": 100, "total": 1, "returned": 1, "truncated": False},
        }
        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(dws_bridge, "call_readonly", return_value=mention_resp),
            patch.object(system_actions, "_signed_request_json", return_value=existing_tasks_resp),
            patch.object(schedules.chat, "answer") as mock_answer,
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))

        mock_answer.assert_not_called()
        sender.assert_not_called()
        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertEqual(run.data_status, "succeeded")
        self.assertEqual(run.analysis_status, "not_required")
        self.assertEqual(run.delivery_status, "succeeded")
        self.assertTrue(bool(run.conversation_id))
        msg = m.AiConversationMessages.objects.get(conversation_id=run.conversation_id, ordinal=2)
        self.assertIn("当日无新增需归档", msg.content)
        self.assertIn("已存在跳过 1 条", msg.content)

    def test_mention_archive_full_flow_merge_create_verify_and_dual_idempotency(self):
        item = self._create_mention_schedule("ai_chat")
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        mention_resp = {
            "ok": True,
            "result": {
                "startDate": "2026-12-30",
                "endDate": "2026-12-30",
                "complete": True,
                "scannedCount": 5,
                "skippedSingleChat": 0,
                "skippedOutOfWindow": 0,
                "mentions": [
                    {
                        "openMessageId": "msg-1",
                        "groupName": "志高项目组",
                        "senderName": "小李",
                        "sentAt": "2026-12-30T10:00:00+08:00",
                        "text": "@邓伟章 请在周五前确认直饮机新品售价",
                    },
                    {
                        "openMessageId": "msg-2",
                        "groupName": "志高项目组",
                        "senderName": "小李",
                        "sentAt": "2026-12-30T10:05:00+08:00",
                        "text": "@邓伟章 补充：包含京东自营和旗舰店两档价",
                    },
                    {
                        "openMessageId": "msg-3",
                        "groupName": "日常群",
                        "senderName": "小王",
                        "sentAt": "2026-12-30T11:00:00+08:00",
                        "text": "@邓伟章 收到谢谢",
                    },
                    {
                        "openMessageId": "msg-4",
                        "groupName": "志高项目组",
                        "senderName": "小赵",
                        "sentAt": "2026-12-30T14:00:00+08:00",
                        "text": "@邓伟章 请复核月度备货表",
                    },
                ],
            },
        }

        created_store: dict[str, dict] = {}
        read_call_count = {"list": 0}

        def fake_signed_request(method, base_url, path, principal, *, query="", **kwargs):
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/api/workflow/tasks")
            qs = parse_qs(query)
            if "id" in qs:
                tid = qs["id"][0]
                return {"item": created_store[tid]}
            read_call_count["list"] += 1
            # Simulate race condition: on 2nd list call (pre-write refresh), msg-4's title already exists!
            items = [
                {
                    "id": "wf-dup-title",
                    "title": "复核月度备货表",
                    "workContent": "已有手动任务",
                    "status": "待开始",
                }
            ] if read_call_count["list"] >= 2 else []
            return {
                "items": items,
                "pagination": {"page": 1, "pageSize": 100, "total": len(items), "returned": len(items), "truncated": False},
            }

        created_payloads: list[dict] = []

        def fake_exec_workflow(payload, principal, *, request_id=None):
            self.assertEqual(payload["subAction"], "create_work_plan")
            data = payload["data"]
            # Must strictly have the 8 fields of workflow/operations.py:create_task
            self.assertEqual(
                set(data.keys()),
                {"title", "workContent", "category", "owner", "shopName", "startDate", "due", "priority"},
            )
            created_payloads.append(data)
            tid = f"wf-new-{len(created_payloads)}"
            stored = {**data, "id": tid, "status": "待开始"}
            created_store[tid] = stored
            return {"ok": True, "subAction": "create_work_plan", "taskId": tid, "item": stored}

        llm_json = """```json
{
  "decisions": [
    {
      "action": "create",
      "sourceMessageIds": ["msg-1", "msg-2"],
      "title": "确认直饮机新品售价",
      "workContent": "确认直饮机新品京东自营与旗舰店两档售价",
      "category": "店铺运营",
      "owner": "邓伟章",
      "shopName": "",
      "startDate": "2026-12-30",
      "due": "2026-12-20",
      "priority": "high",
      "reason": "合并同事项两则消息"
    },
    {
      "action": "skip",
      "sourceMessageIds": ["msg-3"],
      "reason": "单纯致谢"
    },
    {
      "action": "create",
      "sourceMessageIds": ["msg-4"],
      "title": "复核月度备货表",
      "workContent": "复核月度备货表",
      "category": "备货供应",
      "owner": "邓伟章",
      "shopName": "",
      "startDate": "待排期",
      "due": "待排期",
      "priority": "normal",
      "reason": "明确要求复核"
    }
  ]
}
```"""
        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(dws_bridge, "call_readonly", return_value=mention_resp),
            patch.object(system_actions, "_signed_request_json", side_effect=fake_signed_request),
            patch.object(system_actions, "execute_workflow_operation_action", side_effect=fake_exec_workflow),
            patch.object(schedules.chat, "answer", return_value={"reply": llm_json}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))

        # Only 1 task created (msg-1+msg-2 merged; msg-3 skipped; msg-4 deduped by title on refresh)
        self.assertEqual(len(created_payloads), 1)
        p = created_payloads[0]
        self.assertEqual(p["title"], "确认直饮机新品售价")
        self.assertEqual(p["shopName"], "未关联店铺")
        # due < startDate automatically downgraded to 待排期
        self.assertEqual(p["startDate"], "2026-12-30")
        self.assertEqual(p["due"], "待排期")
        self.assertIn("[钉钉来源ID:msg-1,msg-2]", p["workContent"])

        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertEqual(run.data_status, "succeeded")
        self.assertEqual(run.analysis_status, "succeeded")
        self.assertEqual(run.delivery_status, "succeeded")
        # facts_json must be redacted (no raw message text)
        self.assertNotIn("包含京东自营和旗舰店两档价", run.facts_json)
        msg = m.AiConversationMessages.objects.get(conversation_id=run.conversation_id, ordinal=2)
        self.assertIn("确认直饮机新品售价", msg.content)
        self.assertIn("wf-new-1", msg.content)
        self.assertIn("合并 1 条", msg.content)

    def test_mention_archive_rejects_incomplete_scan_hallucinated_ids_over_30_cap_and_verify_failure(self):
        # 1) Incomplete scan fails closed
        with patch.object(
            dws_bridge,
            "call_readonly",
            return_value={"ok": True, "result": {"complete": False, "error": "分页未拉满", "mentions": []}},
        ):
            with self.assertRaises(AiError) as cm_inc:
                mention_archive.collect_mention_candidates(ADMIN, business_date="2026-12-30")
            self.assertEqual(cm_inc.exception.code, "mention_scan_incomplete")

        # 2) Hallucinated sourceMessageId rejected
        facts_small = {
            "businessDate": "2026-12-30",
            "ownerDisplayName": "邓伟章",
            "pendingMentions": [
                {"openMessageId": "real-1", "groupName": "群A", "senderName": "甲", "sentAt": "2026-12-30T09:00:00+08:00", "text": "做事"}
            ],
        }
        with self.assertRaises(AiError) as cm_hal:
            mention_archive.execute_archive_decisions(
                facts_small,
                json.dumps({"decisions": [{"action": "create", "sourceMessageIds": ["fake-999"], "title": "假任务"}]}),
                ADMIN,
                request_id="req-hal",
            )
        self.assertEqual(cm_hal.exception.code, "mention_archive_parse_failed")

        # 3) Over 30 items hard cap rejects with 409 and creates ZERO tasks
        many_mentions = [
            {"openMessageId": f"m-{i}", "groupName": "群A", "senderName": "甲", "sentAt": "2026-12-30T09:00:00+08:00", "text": f"任务{i}"}
            for i in range(31)
        ]
        many_decisions = {
            "decisions": [
                {"action": "create", "sourceMessageIds": [f"m-{i}"], "title": f"任务标题-{i}", "workContent": f"内容{i}"}
                for i in range(31)
            ]
        }
        with (
            patch.object(
                system_actions,
                "_signed_request_json",
                return_value={"items": [], "pagination": {"truncated": False}},
            ),
            patch.object(system_actions, "execute_workflow_operation_action") as mock_create,
        ):
            with self.assertRaises(AiError) as cm_cap:
                mention_archive.execute_archive_decisions(
                    {"businessDate": "2026-12-30", "ownerDisplayName": "邓伟章", "pendingMentions": many_mentions},
                    json.dumps(many_decisions),
                    ADMIN,
                    request_id="req-cap",
                )
            self.assertEqual(cm_cap.exception.code, "mention_archive_limit_exceeded")
            self.assertEqual(cm_cap.exception.status, 409)
            mock_create.assert_not_called()

        # 4) Read-back verification failure causes step() to mark run FAILED (never claims success)
        item = self._create_mention_schedule("ai_chat")
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        mention_resp = {
            "ok": True,
            "result": {
                "startDate": "2026-12-30",
                "endDate": "2026-12-30",
                "complete": True,
                "scannedCount": 1,
                "skippedSingleChat": 0,
                "skippedOutOfWindow": 0,
                "mentions": [
                    {
                        "openMessageId": "msg-verify-fail",
                        "groupName": "群B",
                        "senderName": "乙",
                        "sentAt": "2026-12-30T15:00:00+08:00",
                        "text": "@邓伟章 请处理售后",
                    }
                ],
            },
        }

        def fake_get_verify_mismatch(method, base_url, path, principal, *, query="", **kwargs):
            qs = parse_qs(query)
            if "id" in qs:
                # Return mismatched status -> fails read-back verification!
                return {
                    "item": {
                        "id": qs["id"][0],
                        "title": "处理售后",
                        "owner": "邓伟章",
                        "status": "已完成",
                        "workContent": "missing source id",
                    }
                }
            return {"items": [], "pagination": {"truncated": False}}

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(dws_bridge, "call_readonly", return_value=mention_resp),
            patch.object(system_actions, "_signed_request_json", side_effect=fake_get_verify_mismatch),
            patch.object(
                system_actions,
                "execute_workflow_operation_action",
                return_value={"ok": True, "taskId": "wf-bad-1", "item": {"id": "wf-bad-1"}},
            ),
            patch.object(
                schedules.chat,
                "answer",
                return_value={
                    "reply": json.dumps({
                        "decisions": [
                            {
                                "action": "create",
                                "sourceMessageIds": ["msg-verify-fail"],
                                "title": "处理售后",
                                "workContent": "处理售后跟进",
                                "owner": "邓伟章",
                            }
                        ]
                    })
                },
            ),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), Mock()))

        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "mention_archive_write_failed")
        self.assertEqual(run.analysis_status, "failed")
        self.assertEqual(run.delivery_status, "not_required")
        self.assertEqual(run.conversation_id, "")

    def test_open_analysis_ai_chat_delivery_reentrancy_and_cumulative_30_cap(self):
        # 1) open_analysis supports delivery_channel="ai_chat" without calling DingTalk sender
        item = schedules.save(
            {
                "name": "每日销售开放分析",
                "prompt": "分析昨日销售趋势",
                "executionMode": "open_analysis",
                "deliveryChannel": "ai_chat",
                "cadence": "daily",
                "hour": 9,
                "minute": 30,
                "day": 1,
                "targetType": "person",
                "targetId": "staff-admin",
                "senderId": "staff-admin",
                "enabled": True,
            },
            ADMIN,
        )["item"]
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        open_reply = "昨日全平台销售趋势复盘：\n\n" + ("核心渠道增速稳健明细段。" * 250)
        self.assertGreater(len(open_reply), 3000)
        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.chat, "answer", return_value={"reply": open_reply}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))
        sender.assert_not_called()
        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertTrue(bool(run.conversation_id))
        assistant_msg = m.AiConversationMessages.objects.get(conversation_id=run.conversation_id, ordinal=2)
        self.assertEqual(assistant_msg.content, open_reply)

        # 2) _deliver_to_ai_chat is idempotent on re-entry (does not create duplicate conversation)
        row = m.AiDingTalkSchedule.objects.get(pk=item["id"])
        conv_count_before = m.AiConversations.objects.count()
        same_conv_id = schedules._deliver_to_ai_chat(row, run, ADMIN, "重复触发", "重复内容", None)
        self.assertEqual(same_conv_id, run.conversation_id)
        self.assertEqual(m.AiConversations.objects.count(), conv_count_before)

        # 3) Cumulative two-round cap: 25 already created today + 6 new = 31 > 30 -> 409 rejected, zero writes
        existing_today_tasks = [
            {
                "id": f"wf-exist-{i}",
                "title": f"早间已归档事项-{i}",
                "workContent": f"内容（来源群：群A｜2026-12-30T10:00:00+08:00｜[钉钉来源ID:old-{i}]）",
                "status": "待开始",
                "createdAt": "2026-12-30T02:00:00Z",
            }
            for i in range(25)
        ]
        new_mentions = [
            {"openMessageId": f"new-{i}", "groupName": "群A", "senderName": "甲", "sentAt": "2026-12-30T16:00:00+08:00", "text": f"下午任务{i}"}
            for i in range(6)
        ]
        new_decisions = {
            "decisions": [
                {"action": "create", "sourceMessageIds": [f"new-{i}"], "title": f"下午新任务-{i}", "workContent": f"详情{i}"}
                for i in range(6)
            ]
        }
        with (
            patch.object(
                system_actions,
                "_signed_request_json",
                return_value={"items": existing_today_tasks, "pagination": {"truncated": False}},
            ),
            patch.object(system_actions, "execute_workflow_operation_action") as mock_create,
        ):
            with self.assertRaises(AiError) as cm_cum:
                mention_archive.execute_archive_decisions(
                    {"businessDate": "2026-12-30", "ownerDisplayName": "邓伟章", "pendingMentions": new_mentions},
                    json.dumps(new_decisions),
                    ADMIN,
                    request_id="req-cum",
                )
            self.assertEqual(cm_cum.exception.code, "mention_archive_limit_exceeded")
            self.assertEqual(cm_cum.exception.status, 409)
            mock_create.assert_not_called()

        # 4) Non-text schedule (screenshot) rejects non-dingtalk deliveryChannel
        with self.assertRaises(AiError):
            schedules.save(
                {
                    "name": "截图任务误配ai_chat",
                    "prompt": "",
                    "contentType": "screenshot",
                    "sourceRef": "dashboard:overview",
                    "deliveryChannel": "ai_chat",
                    "cadence": "daily",
                    "hour": 9,
                    "minute": 0,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": False,
                },
                ADMIN,
            )

    # ------------------------------------------------------------------
    # 6. Red-team fixes: H1 (16KB clamp vs full AI Chat), H2 (D-1 at 08:27),
    #    H3 (both fence order & single verify), M2/M3/M7/L4
    # ------------------------------------------------------------------
    def test_h1_content_text_clamped_under_16000_utf8_bytes_while_ai_chat_keeps_full_body(self):
        item = schedules.save(
            {
                "name": "超长中文AI对话结果测试",
                "prompt": "输出超长中文分析",
                "executionMode": "open_analysis",
                "deliveryChannel": "ai_chat",
                "cadence": "daily",
                "hour": 9,
                "minute": 0,
                "day": 1,
                "targetType": "person",
                "targetId": "staff-admin",
                "senderId": "staff-admin",
                "enabled": True,
            },
            ADMIN,
        )["item"]
        self.assertEqual(item["ownerEmail"], ADMIN.email.lower())
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        # > 24,000 UTF-8 bytes of Chinese characters (8000+ Chinese chars * 3 bytes)
        huge_chinese = "经营复盘详细数据明细分析报告：" + ("京东自营净水器大毛利率同比提升显著，" * 450)
        self.assertGreater(len(huge_chinese.encode("utf-8")), 20000)

        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.chat, "answer", return_value={"reply": huge_chinese}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))

        sender.assert_not_called()
        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertLessEqual(len(run.content_text.encode("utf-8")), 16000)
        self.assertLessEqual(len(run.content_text.encode("utf-8")), 15800)
        self.assertTrue(run.content_text.endswith("…"))
        # Must not corrupt UTF-8 multi-byte characters
        self.assertEqual(run.content_text.encode("utf-8").decode("utf-8"), run.content_text)

        assistant_msg = m.AiConversationMessages.objects.get(conversation_id=run.conversation_id, ordinal=2)
        self.assertGreater(len(assistant_msg.content.encode("utf-8")), 20000)
        self.assertEqual(assistant_msg.content, huge_chinese)

    def test_h2_mention_archive_scheduled_0827_scans_yesterday_d_minus_1(self):
        item = self._create_mention_schedule("ai_chat")
        sh = ZoneInfo("Asia/Shanghai")
        slot_0827 = datetime(2026, 12, 30, 8, 27, 0, tzinfo=sh).astimezone(dt_timezone.utc)
        row = m.AiDingTalkSchedule.objects.get(pk=item["id"])
        run = m.AiDingTalkScheduleRun.objects.create(
            id="ding-run-h2-0827",
            schedule=row,
            schedule_version=row.version,
            scheduled_at=slot_0827,
            status="queued",
        )

        captured_params = {}

        def fake_dws_call(cmd, params, principal, **kwargs):
            captured_params["cmd"] = cmd
            captured_params["params"] = dict(params)
            return {
                "ok": True,
                "result": {
                    "startDate": params["startDate"],
                    "endDate": params["endDate"],
                    "complete": True,
                    "scannedCount": 0,
                    "skippedSingleChat": 0,
                    "skippedOutOfWindow": 0,
                    "mentions": [],
                },
            }

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.timezone, "now", return_value=slot_0827 + timedelta(seconds=5)),
            patch.object(dws_bridge, "call_readonly", side_effect=fake_dws_call),
            patch.object(
                system_actions,
                "_signed_request_json",
                return_value={"items": [], "pagination": {"truncated": False}},
            ),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), Mock()))

        self.assertEqual(captured_params["cmd"], "trace.dingtalk_mentions")
        self.assertEqual(captured_params["params"]["startDate"], "2026-12-29")
        self.assertEqual(captured_params["params"]["endDate"], "2026-12-29")
        run.refresh_from_db()
        self.assertEqual(run.status, "sent")
        conv = m.AiConversations.objects.get(pk=run.conversation_id)
        self.assertIn("2026-12-29", conv.title)

    def test_h3_both_delivery_fence_order_single_verify_no_leak_and_ai_chat_error_resilience(self):
        # 1) When DingTalk sender fails before wire send (e.g. version conflict / prep error), ZERO AI Chat conversation is leaked
        item = schedules.save(
            {
                "name": "双通道围栏测试",
                "prompt": "分析昨日指标",
                "executionMode": "open_analysis",
                "deliveryChannel": "both",
                "cadence": "daily",
                "hour": 9,
                "minute": 0,
                "day": 1,
                "targetType": "person",
                "targetId": "staff-admin",
                "senderId": "staff-admin",
                "enabled": True,
            },
            ADMIN,
        )["item"]
        queued_fail = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        conv_count_before = m.AiConversations.objects.count()

        def failing_sender(session, content, *, before_send):
            # Simulate task disabled right before delivery_guard
            m.AiDingTalkSchedule.objects.filter(pk=item["id"]).update(enabled=False)
            before_send()
            raise AssertionError("must not reach wire send")

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.chat, "answer", return_value={"reply": "分析正文"}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), failing_sender))

        run_fail = m.AiDingTalkScheduleRun.objects.get(pk=queued_fail["id"])
        self.assertEqual(run_fail.status, "denied")
        self.assertEqual(run_fail.conversation_id, "")
        self.assertEqual(m.AiConversations.objects.count(), conv_count_before)

        # 2) guangdong_monitor + both: verify=True is called ONLY ONCE and sender runs BEFORE _deliver_to_ai_chat
        m.AiDingTalkSchedule.objects.filter(pk=item["id"]).update(enabled=True)
        gm_item = schedules.save(
            {
                "name": "广东仓双通道单次复核",
                "prompt": "播报预警",
                "executionMode": "guangdong_monitor",
                "deliveryChannel": "both",
                "cadence": "daily",
                "hour": 9,
                "minute": 10,
                "day": 1,
                "targetType": "person",
                "targetId": "staff-admin",
                "senderId": "staff-admin",
                "enabled": True,
            },
            ADMIN,
        )["item"]
        queued_gm = schedules.run_now({"id": gm_item["id"], "expectedVersion": gm_item["version"]}, ADMIN)
        order_log: list[str] = []
        verify_calls = {"count": 0}
        fake_facts = {"businessDate": "2026-12-30", "alerts": [{"sku": "SKU-1"}]}

        def fake_collect(principal, run_id, bdate, guard, verify=False):
            if verify:
                verify_calls["count"] += 1
            return fake_facts

        def ordered_sender(session, content, *, before_send):
            before_send()
            order_log.append("dingtalk_sent")
            return platform.validate_receipt({"processQueryKey": "gm-both-receipt"})

        orig_deliver = schedules._deliver_to_ai_chat

        def tracked_deliver(*args, **kwargs):
            order_log.append("ai_chat_delivered")
            return orig_deliver(*args, **kwargs)

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.schedule_monitor, "collect", side_effect=fake_collect),
            patch.object(schedules.schedule_monitor, "collect_late", return_value=[]),
            patch.object(schedules.schedule_monitor, "alerts", return_value=[{"sku": "SKU-1"}]),
            patch.object(schedules.schedule_monitor, "late_room", return_value=2000),
            patch.object(schedules.schedule_monitor, "render", return_value="广东仓预警正文"),
            patch.object(schedules.schedule_monitor, "with_extras", side_effect=lambda c, f, l: c),
            patch.object(schedules.chat, "answer", return_value={"reply": "广东仓预警正文"}),
            patch.object(schedules, "_deliver_to_ai_chat", side_effect=tracked_deliver),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), ordered_sender))

        self.assertEqual(verify_calls["count"], 1)
        self.assertEqual(order_log, ["dingtalk_sent", "ai_chat_delivered"])
        run_gm = m.AiDingTalkScheduleRun.objects.get(pk=queued_gm["id"])
        self.assertEqual(run_gm.status, "sent")
        obs_gm = json.loads(run_gm.stage_details_json)["delivery"]["observation"]
        self.assertTrue(obs_gm["aiChatDelivered"])
        self.assertEqual(obs_gm["conversationId"], run_gm.conversation_id)

        # 3) both mode: if _deliver_to_ai_chat raises AFTER DingTalk receipt accepted, receipt is preserved!
        queued_err = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        def ok_sender(session, content, *, before_send):
            before_send()
            return platform.validate_receipt({"processQueryKey": "both-aichat-err-receipt"})

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.chat, "answer", return_value={"reply": "正常正文"}),
            patch.object(schedules, "_deliver_to_ai_chat", side_effect=RuntimeError("db blip")),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), ok_sender))

        run_err = m.AiDingTalkScheduleRun.objects.get(pk=queued_err["id"])
        self.assertEqual(run_err.status, "sent")
        self.assertEqual(run_err.delivery_status, "succeeded")
        obs_err = json.loads(run_err.stage_details_json)["delivery"]["observation"]
        self.assertEqual(obs_err["outcome"], "accepted")
        self.assertFalse(obs_err["aiChatDelivered"])
        self.assertIn("db blip", obs_err["aiChatError"])

        # 4) except branch: if locked.conversation_id is already non-empty, outcome is NEVER "not_sent"
        queued_exc = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        def sender_after_existing_conv(session, content, *, before_send):
            # Simulate conversation_id already persisted on run before a pre-send exception
            m.AiDingTalkScheduleRun.objects.filter(pk=queued_exc["id"]).update(conversation_id="ai-conv-preexisting")
            raise AiError("simulated_prep_error", "simulated_prep_error", 500)

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(schedules.chat, "answer", return_value={"reply": "异常兜底正文"}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender_after_existing_conv))

        run_exc = m.AiDingTalkScheduleRun.objects.get(pk=queued_exc["id"])
        obs_exc = json.loads(run_exc.stage_details_json)["delivery"]["observation"]
        self.assertNotEqual(obs_exc["outcome"], "not_sent")
        self.assertTrue(obs_exc["aiChatDelivered"])
        self.assertEqual(obs_exc["conversationId"], "ai-conv-preexisting")

    def test_m2_m3_m7_l4_mention_archive_quota_completed_title_owner_fallback_and_length_bounds(self):
        # M2: Yesterday's morning run (createdAt on 2026-12-29) archiving 2026-12-28 messages
        # must NOT count against today's (2026-12-30) quota when archiving business_date=2026-12-29!
        sh = ZoneInfo("Asia/Shanghai")
        yesterday_tasks = [
            {
                "id": f"wf-yest-{i}",
                "title": f"前天归档任务-{i}",
                "workContent": f"内容（来源群：群A｜2026-12-28T16:00:00+08:00｜[钉钉来源ID:yest-{i}]）",
                "status": "待开始",
                "createdAt": "2026-12-29T00:30:00Z",  # 2026-12-29 08:30 Shanghai
            }
            for i in range(25)
        ]
        # M3: Completed task with identical title MUST NOT block a new recurring task with different openMessageId,
        # while its archived openMessageId STILL prevents duplicate re-archive!
        yesterday_tasks.append({
            "id": "wf-done-weekly",
            "title": "每周核对库存水位",
            "workContent": "核对库存（来源群：运营部｜2026-12-22T10:00:00+08:00｜[钉钉来源ID:msg-old-done]）",
            "status": "已完成",
            "createdAt": "2026-12-22T02:00:00Z",
        })
        fake_now = datetime(2026, 12, 30, 8, 27, 0, tzinfo=sh)
        with patch.object(mention_archive, "datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            msg_ids, titles_norm, today_cnt, titles_sample = mention_archive._index_existing_tasks(
                yesterday_tasks,
                "2026-12-29",
            )
        self.assertEqual(today_cnt, 0)
        self.assertIn("msg-old-done", msg_ids)
        self.assertNotIn("每周核对库存水位", titles_norm)
        self.assertNotIn("每周核对库存水位", titles_sample)

        # M7: Generic admin display names & emails fall back to 邓伟章; real display name is preserved
        for generic_name in ("本地管理员", "系统管理员", "admin", "ADMIN", "boss@teruisi.cn", ""):
            p_generic = Principal("admin@example.invalid", generic_name, "admin", None)
            with (
                patch.object(
                    dws_bridge,
                    "call_readonly",
                    return_value={"ok": True, "result": {"complete": True, "mentions": []}},
                ),
                patch.object(
                    system_actions,
                    "_signed_request_json",
                    return_value={"items": [], "pagination": {"truncated": False}},
                ),
            ):
                res_g = mention_archive.collect_mention_candidates(p_generic, business_date="2026-12-29")
            self.assertEqual(res_g["ownerDisplayName"], "邓伟章")

        p_real = Principal("admin@example.invalid", "王运营", "admin", None)
        with (
            patch.object(
                dws_bridge,
                "call_readonly",
                return_value={"ok": True, "result": {"complete": True, "mentions": []}},
            ),
            patch.object(
                system_actions,
                "_signed_request_json",
                return_value={"items": [], "pagination": {"truncated": False}},
            ),
        ):
            res_r = mention_archive.collect_mention_candidates(p_real, business_date="2026-12-29")
        self.assertEqual(res_r["ownerDisplayName"], "王运营")

        # L4-a: _build_workflow_task_payload with 25 huge openMessageIds never exceeds 2000 chars
        long_ids = [f"msg_{i:02d}_" + ("X" * 140) for i in range(25)]
        pending_map = {
            mid: {
                "openMessageId": mid,
                "groupName": "志高项目组超长群名称测试",
                "senderName": "张三",
                "sentAt": "2026-12-29T10:00:00+08:00",
                "text": "请推进事项",
            }
            for mid in long_ids
        }
        payload = mention_archive._build_workflow_task_payload(
            {"title": "合并大量长ID事项", "workContent": "正文详细说明" * 200},
            long_ids,
            pending_map,
            "邓伟章",
        )
        self.assertLessEqual(len(payload["workContent"]), 2000)
        self.assertIn("[钉钉来源ID:", payload["workContent"])
        self.assertTrue(payload["workContent"].endswith("]）"))

        # L4-b: build_llm_facts converges strictly <= 140,000 UTF-8 bytes even with huge Chinese input
        huge_pending = [
            {
                "openMessageId": f"msg-big-{i}",
                "groupName": "超长中文业务群聊名称" * 15,
                "senderName": "同事姓名" * 15,
                "sentAt": "2026-12-29T10:00:00+08:00",
                "text": "这是一段很长的中文群聊消息用于验证字节收敛上限控制逻辑。" * 25,
            }
            for i in range(400)
        ]
        llm_facts = mention_archive.build_llm_facts({
            "businessDate": "2026-12-29",
            "ownerDisplayName": "邓伟章",
            "pendingMentions": huge_pending,
            "existingTitlesSample": ["已有标题" * 20 for _ in range(60)],
        })
        self.assertLessEqual(len(canonical(llm_facts).encode("utf-8")), 140_000)
        self.assertGreater(len(llm_facts["pendingMentions"]), 0)
