"""Tests for B3 Step 3.A:
- B3-1: selectionQuote targeted follow-up, 4-mode lightweight rewrite with zero-tool hard lock
  and live cost/store-manager redaction, canvasEditSpec partial block edit, multi-version tree
  (replaceMessageId / activeVersionMessageId / switch_version / versionGroup), failure rollback safety.
- B3-2 soft hook: report_verifier integration and _fit_execution 16 KiB multi-byte bound.
- B3-3: sentence-level error feedback (6 reasons x 3 scopes), company caliber tamper hard block,
  ephemeral isolation, withdraw sync (project note delete / memory archive / append-only guidance),
  task_feedback structured validation.
- Deliverable pre-delivery self-check in file_generator.py (fence cleaning, headers, additive sums,
  XLSX formula+cache round-trip, HTML visual audit).
"""
from __future__ import annotations

import base64
import io
import json
import types
import zipfile
from datetime import timedelta
from unittest.mock import patch
from xml.etree import ElementTree as ET

from django.test import TestCase, override_settings
from django.utils import timezone

from access_control.models import AppUser
from sales.auth import Principal

from . import (
    chat,
    file_generator,
    memory,
    models as m,
    projects,
    sentence_feedback,
    task_feedback,
)
from . import pi_service as pi_svc, pi_worker
from .policy import AiError, canonical, mutation
from .project_models import AiProject, AiProjectNote


def _tool_def(name: str, title: str) -> dict:
    return {
        "name": name,
        "title": title,
        "description": title,
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "risk": "read_only",
        "scopePolicy": "principal_scope",
        "execution": {
            "environment": "worker_inline",
            "mode": "direct",
            "allowedSurfaces": ["ai_chat"],
            "timeoutMs": 12000,
            "maxResultCharacters": 40000,
            "maxCallsPerRequest": 4,
        },
    }


def _provider_reply(text_out: str, calls=None):
    return {
        "text": text_out,
        "calls": calls or [],
        "frame": {"role": "assistant", "content": text_out},
        "usage": {"input_tokens": 120, "output_tokens": 80},
        "truncated": False,
        "stopReason": "completed",
        "providerRequestId": "req-b3-test",
    }


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DialogueUxB3ChatAndFeedbackTests(TestCase):
    def setUp(self):
        now = timezone.now()
        AppUser.objects.get_or_create(
            email="b3-admin@teruisi.local",
            defaults={
                "display_name": "B3超管",
                "role_id": "admin",
                "status": "active",
                "created_at": now,
                "updated_at": now,
            },
        )
        AppUser.objects.get_or_create(
            email="b3-nocost@teruisi.local",
            defaults={
                "display_name": "B3无成本店员",
                "role_id": "operator",
                "status": "active",
                "scope": {"channels": ["志高商用设备旗舰店"], "platforms": ["京东"], "warehouses": []},
                "created_at": now,
                "updated_at": now,
            },
        )
        AppUser.objects.get_or_create(
            email="b3-other@teruisi.local",
            defaults={
                "display_name": "其他账号",
                "role_id": "viewer",
                "status": "active",
                "created_at": now,
                "updated_at": now,
            },
        )
        self.admin = Principal("b3-admin@teruisi.local", "B3超管", "admin", None, can_view_cost=True)
        self.nocost = Principal(
            "b3-nocost@teruisi.local",
            "B3无成本店员",
            "operator",
            {"channels": ["志高商用设备旗舰店"], "platforms": ["京东"], "warehouses": []},
            can_view_cost=False,
        )
        self.other = Principal("b3-other@teruisi.local", "其他账号", "viewer", None, can_view_cost=True)
        with mutation(self.admin):
            self.model = m.AiModels.objects.create(
                id="b3-model-1",
                name="B3测试模型",
                protocol="openai_compatible",
                model_type="text",
                model_name="test-model",
                base_url="https://api.openai.com/v1",
                api_key_encrypted="enc",
                status="enabled",
                is_default_text_model=1,
                max_tokens=4096,
                max_tool_rounds=4,
                max_total_tool_calls=8,
                generation_options_json=canonical({"reasoningEffort": "high", "reasoningFormat": "openai_effort"}),
            )

    def _create_base_turn(self, *, principal=None, reply_text="方案A：志高旗舰店 12月26日净销售额 12.80 万元 [#E1]。\n货品成本 60000 元，大毛利率 46.8%。", evidence_items=None, project_id=None, ephemeral=False, client_id="b3-turn-1"):
        actor = principal or self.admin
        body = {
            "clientRequestId": client_id,
            "message": "帮我看一下志高旗舰店销售表现",
            "modelId": self.model.id,
        }
        if project_id:
            body["projectId"] = project_id
        if ephemeral:
            body["ephemeral"] = True
        with patch("ai_assistant.chat.transport.catalog", return_value=[_tool_def("get_sales_summary", "销售汇总")]), \
             patch("ai_assistant.chat.transport.execute_tool") as mock_exec, \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply(reply_text)):
            res = chat.answer(body, actor, f"req-{client_id}")
        if evidence_items is not None:
            with mutation(actor):
                msg = m.AiConversationMessages.objects.get(id=res["assistantMessageId"])
                ex = json.loads(msg.execution_json or "{}")
                ex["evidenceItems"] = evidence_items
                msg.execution_json = canonical(ex)
                msg.save(update_fields=["execution_json"])
        return res

    # --- B3-1: selectionQuote ---
    def test_selection_quote_injects_escaped_focus_and_validates_conversation(self):
        base = self._create_base_turn()
        conv_id = base["conversationId"]
        msg_id = base["assistantMessageId"]

        captured = {}
        def fake_turn(model, frames, system, tools, **kwargs):
            captured["last_frame"] = frames[-1]["content"]
            return _provider_reply("针对该行的定向解读完成。")

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", side_effect=fake_turn):
            res = chat.answer(
                {
                    "clientRequestId": "b3-quote-1",
                    "conversationId": conv_id,
                    "message": "为什么这一行退货高？",
                    "selectionQuote": {
                        "sourceMessageId": msg_id,
                        "kind": "table_row",
                        "text": "SKU-810 | 退货率 12% <alert>",
                        "rowHeaders": ["SKU", "退货率（%）"],
                        "rowCells": ["SKU-810", "12%"],
                    },
                },
                self.admin,
                "req-quote-1",
            )
        self.assertEqual(res["reply"], "针对该行的定向解读完成。")
        self.assertIn("<selected_passage_focus>", captured["last_frame"])
        self.assertIn("SKU-810", captured["last_frame"])
        self.assertNotIn("<alert>", captured["last_frame"])
        self.assertIn("\\u003calert>", captured["last_frame"])

        # Missing conversationId must 400
        with self.assertRaises(AiError) as err_no_conv:
            chat.answer(
                {
                    "clientRequestId": "b3-quote-bad",
                    "message": "追问",
                    "selectionQuote": {"sourceMessageId": msg_id, "kind": "paragraph", "text": "某段"},
                },
                self.admin,
                "req-quote-bad",
            )
        self.assertEqual(err_no_conv.exception.status, 400)

    # --- B3-1: 4-mode lightweight rewrite with zero-tool lock & store-manager/cost redaction ---
    def test_rewrite_spec_enforces_zero_tool_hard_lock_and_store_manager_cost_redaction(self):
        raw_ev = [{
            "evidenceId": "#E1",
            "toolName": "get_sales_summary",
            "sourceLabel": "销售汇总",
            "sourceDomain": "sales",
            "dataCutoffDate": "2026-12-27",
            "metrics": [
                {"key": "netSalesCents", "label": "净销售额", "value": 12800000, "isCostSensitive": False},
                {"key": "grossProfitCents", "label": "大毛利额", "value": 6000000, "isCostSensitive": True},
                {"key": "unitCost", "label": "货品成本", "value": 4500000, "isCostSensitive": True},
            ],
            "columns": ["店铺", "净销售额", "货品成本", "供应商"],
            "sampleRows": [{"店铺": "志高旗舰店", "净销售额": 128000, "货品成本": 45000, "供应商": "秘密工厂"}],
        }]
        base = self._create_base_turn(evidence_items=raw_ev)
        conv_id = base["conversationId"]
        orig_msg_id = base["assistantMessageId"]

        captured = {}
        def fake_turn(model, frames, system, tools, **kwargs):
            captured["tools"] = tools
            captured["tools_disabled"] = kwargs.get("tools_disabled")
            captured["system"] = system
            captured["user"] = frames[-1]["content"]
            # Even if a misbehaving model tries to emit a tool call, hard lock must ignore it.
            return _provider_reply(
                "店长可执行清单：聚焦高转化主推款，关注净销售额 12.80 万元 [#E1]。",
                calls=[{"id": "call-ignored", "name": "get_sales_summary", "arguments": "{}"}],
            )

        with patch("ai_assistant.chat.transport.catalog", side_effect=AssertionError("rewrite must not call catalog")), \
             patch("ai_assistant.chat.transport.execute_tool", side_effect=AssertionError("rewrite must not execute tools")), \
             patch("ai_assistant.chat.provider.turn", side_effect=fake_turn):
            rewritten = chat.answer(
                {
                    "clientRequestId": "b3-rewrite-sm",
                    "conversationId": conv_id,
                    "message": "",
                    "rewriteSpec": {
                        "sourceMessageId": orig_msg_id,
                        "mode": "for_store_manager",
                        "replaceAsVersion": True,
                    },
                },
                self.admin,
                "req-rewrite-sm",
            )

        self.assertEqual(captured["tools"], [])
        self.assertTrue(captured["tools_disabled"])
        # Even for admin, for_store_manager strips cost lines and redacts inherited evidenceItems!
        self.assertNotIn("货品成本", captured["user"])
        self.assertNotIn("秘密工厂", captured["user"])
        rw_meta = rewritten["execution"]["rewriteMeta"]
        self.assertEqual(rw_meta["sourceMessageId"], orig_msg_id)
        self.assertEqual(rw_meta["mode"], "for_store_manager")
        self.assertEqual(rw_meta["toolCallsExecuted"], 0)
        self.assertEqual(rw_meta["externalWritesTriggered"], 0)

        inherited = rewritten["execution"]["evidenceItems"]
        self.assertEqual(len(inherited), 1)
        metric_keys = [item["key"] for item in inherited[0]["metrics"]]
        self.assertIn("netSalesCents", metric_keys)
        self.assertNotIn("grossProfitCents", metric_keys)
        self.assertNotIn("unitCost", metric_keys)
        self.assertNotIn("货品成本", inherited[0]["columns"])
        self.assertNotIn("供应商", inherited[0]["columns"])

        # Original assistant message is now superseded, no redundant user bubble created, versionGroup is 2/2.
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual([item["role"] for item in msgs], ["user", "assistant"])
        vg = msgs[1]["versionGroup"]
        self.assertEqual(vg["totalVersions"], 2)
        self.assertEqual(vg["currentIndex"], 2)
        self.assertEqual([v["versionLabel"] for v in vg["versions"]], ["原版", "店长版"])

    def test_rewrite_failure_preserves_original_message_intact(self):
        base = self._create_base_turn()
        conv_id = base["conversationId"]
        orig_msg_id = base["assistantMessageId"]

        with patch("ai_assistant.chat.provider.turn", side_effect=AiError("上游超时", "provider_timeout", 503)):
            with self.assertRaises(AiError):
                chat.answer(
                    {
                        "clientRequestId": "b3-rewrite-fail",
                        "conversationId": conv_id,
                        "message": "精简一下",
                        "rewriteSpec": {"sourceMessageId": orig_msg_id, "mode": "concise", "replaceAsVersion": True},
                    },
                    self.admin,
                    "req-rewrite-fail",
                )
        # Original assistant message MUST remain active (superseded_at is None).
        orig = m.AiConversationMessages.objects.get(id=orig_msg_id)
        self.assertIsNone(orig.superseded_at)
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["id"], orig_msg_id)

    # --- B3-1: canvasEditSpec ---
    def test_canvas_edit_spec_returns_patched_markdown_with_zero_tools_and_no_history_pollution(self):
        base = self._create_base_turn()
        conv_id = base["conversationId"]

        with patch("ai_assistant.chat.transport.catalog", side_effect=AssertionError("canvas edit must not call catalog")), \
             patch("ai_assistant.chat.transport.execute_tool", side_effect=AssertionError("canvas edit must not execute tools")), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("第三段温和改写版：建议逐步观察复购表现。")) as mock_turn:
            res = chat.answer(
                {
                    "clientRequestId": "b3-canvas-1",
                    "conversationId": conv_id,
                    "message": "",
                    "canvasEditSpec": {
                        "targetBlockId": "p-3",
                        "blockKind": "paragraph",
                        "blockTitle": "第 3 段",
                        "targetMarkdown": "必须立刻砍掉所有低效活动。",
                        "surroundingOutline": "1. 销售总览\n2. 品类拆解",
                        "instruction": "把语气改得更温和委婉",
                    },
                },
                self.admin,
                "req-canvas-1",
            )
        self.assertEqual(res["canvasPatchedMarkdown"], "第三段温和改写版：建议逐步观察复购表现。")
        self.assertEqual(res["execution"]["canvasPartialEdit"]["toolCallsExecuted"], 0)
        self.assertEqual(mock_turn.call_args.args[3], [])
        # Main visible conversation history must remain untouched (still only the original 2 messages).
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(msgs), 2)

    # --- B3-1: multi-version tree switching & follow-up binding ---
    def test_version_tree_switch_back_and_followup_strictly_binds_viewed_branch(self):
        # Turn 1 -> Plan A
        t1 = self._create_base_turn(reply_text="方案A：主推商用饮水机，净销 10 万。")
        conv_id = t1["conversationId"]
        msg_a = t1["assistantMessageId"]

        # Regenerate (replaceMessageId = assistant msg_a) -> Plan B
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("方案B：改推商用制冰机，净销 20 万。")):
            t2 = chat.answer(
                {
                    "clientRequestId": "b3-regen-1",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_a,
                },
                self.admin,
                "req-regen-1",
            )
        msg_b = t2["assistantMessageId"]
        msgs_v2 = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(msgs_v2), 2)
        self.assertEqual(msgs_v2[1]["id"], msg_b)
        self.assertEqual(msgs_v2[1]["versionGroup"]["currentIndex"], 2)
        self.assertEqual(msgs_v2[1]["versionGroup"]["totalVersions"], 2)

        # Switch back to Plan A via switch_version
        with mutation(self.admin):
            sw = chat.switch_version(
                {"action": "switch_version", "conversationId": conv_id, "messageId": msg_a},
                self.admin,
            )
        self.assertTrue(sw["ok"])
        self.assertEqual(sw["activeMessageId"], msg_a)

        # Send follow-up "按这版继续": context MUST see Plan A and ZERO mention of Plan B!
        seen_frames = {}
        def capture_followup(model, frames, system, tools, **kwargs):
            seen_frames["contents"] = [f["content"] for f in frames]
            return _provider_reply("好的，继续基于方案A细化商用饮水机执行节奏。")

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", side_effect=capture_followup):
            t3 = chat.answer(
                {
                    "clientRequestId": "b3-followup-a",
                    "conversationId": conv_id,
                    "message": "按这版继续",
                    "activeVersionMessageId": msg_a,
                },
                self.admin,
                "req-followup-a",
            )
        joined_ctx = "\n".join(seen_frames["contents"])
        self.assertIn("方案A：主推商用饮水机", joined_ctx)
        self.assertNotIn("方案B：改推商用制冰机", joined_ctx)

        # Switch back to Plan B -> follow-up under Plan A is hidden, only [U1, Plan B] visible!
        with mutation(self.admin):
            chat.switch_version(
                {"action": "switch_version", "conversationId": conv_id, "messageId": msg_b},
                self.admin,
            )
        msgs_back_b = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual([item["id"] for item in msgs_back_b][1:], [msg_b])

        # Switch back to Plan A again -> [U1, Plan A, U2("按这版继续"), A2] fully restored!
        with mutation(self.admin):
            chat.switch_version(
                {"action": "switch_version", "conversationId": conv_id, "messageId": msg_a},
                self.admin,
            )
        msgs_back_a = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(msgs_back_a), 4)
        self.assertEqual(msgs_back_a[1]["id"], msg_a)
        self.assertEqual(msgs_back_a[3]["id"], t3["assistantMessageId"])

    def test_edit_user_message_replace_creates_branch_and_preserves_original_on_failure(self):
        t1 = self._create_base_turn(reply_text="原提问回复内容。")
        conv_id = t1["conversationId"]
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        u1_id = msgs[0]["id"]
        a1_id = msgs[1]["id"]

        # First simulate failure during edited resend -> original U1 + A1 stay intact
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", side_effect=AiError("网络抖动", "provider_unavailable", 503)):
            with self.assertRaises(AiError):
                chat.answer(
                    {
                        "clientRequestId": "b3-edit-u1-fail",
                        "conversationId": conv_id,
                        "message": "改问登荣专卖店销售",
                        "replaceMessageId": u1_id,
                    },
                    self.admin,
                    "req-edit-u1-fail",
                )
        msgs_after_fail = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual([item["id"] for item in msgs_after_fail], [u1_id, a1_id])

        # Now succeed -> branches cleanly with versionGroup on U1'
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("登荣专卖店销售为 6.4 万元。")):
            chat.answer(
                {
                    "clientRequestId": "b3-edit-u1-ok",
                    "conversationId": conv_id,
                    "message": "改问登荣专卖店销售",
                    "replaceMessageId": u1_id,
                },
                self.admin,
                "req-edit-u1-ok",
            )
        msgs_v2 = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(msgs_v2), 2)
        self.assertEqual(msgs_v2[0]["content"], "改问登荣专卖店销售")
        self.assertEqual(msgs_v2[0]["versionGroup"]["totalVersions"], 2)
        self.assertEqual(msgs_v2[0]["versionGroup"]["currentIndex"], 2)

    # --- B3-2 soft hook: report_verifier ---
    def test_report_verifier_soft_hook_and_fit_execution_16k_bound(self):
        mock_ret = {
            "applied": True,
            "summary": {"checked": True, "issueCount": 1, "note": "已复核修正汇总比率"},
            "revisedReply": "复核后最终正文：汇总转化率按总分子÷总分母为 5.50%。",
        }
        with patch("ai_assistant.report_verifier.verify_chat_complex_report_if_needed", return_value=mock_ret), \
             patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("初稿：平均转化率 7.50%。")):
            res = chat.answer(
                {"clientRequestId": "b3-ver-1", "message": "综合复盘两店转化"},
                self.admin,
                "req-ver-1",
            )
        self.assertEqual(res["reply"], "复核后最终正文：汇总转化率按总分子÷总分母为 5.50%。")
        self.assertEqual(res["execution"]["reportVerification"]["issueCount"], 1)

        # Extreme multi-byte CJK payload with NUL bytes must fit <= 16384 and retain branchMeta + isCostSensitive
        huge_exec = {
            "reportVerification": {"note": "复核详情" * 4000},
            "branchMeta": {"groupId": "g1", "anchorMessageId": "a1", "branchId": "b1", "versionLabel": "精简版\x00", "createdOrder": 2},
            "sentenceFeedbacks": [
                {"id": f"sfb-{i}", "selectedSentence": "长句" * 200, "errorReason": "too_long", "effectScope": "this_turn", "correctionNote": "精简" * 200, "status": "confirmed", "version": 1}
                for i in range(6)
            ],
            "evidenceItems": [
                {
                    "evidenceId": f"#E{i}",
                    "toolName": "get_sales_summary",
                    "sourceLabel": "销售汇总" * 10,
                    "metrics": [
                        {"key": "grossProfitCents", "label": "大毛利额", "value": 12345, "isCostSensitive": True},
                    ],
                    "sampleRows": [{"列": "值" * 100} for _ in range(5)],
                }
                for i in range(1, 11)
            ],
        }
        encoded, fitted = chat._fit_execution(huge_exec)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertNotIn("\x00", encoded)
        self.assertEqual(fitted["branchMeta"]["versionLabel"], "精简版")
        if fitted.get("evidenceItems") and fitted["evidenceItems"][0].get("metrics"):
            self.assertTrue(fitted["evidenceItems"][0]["metrics"][0]["isCostSensitive"])

    # --- B3-3: sentence_feedback full lifecycle ---
    def test_sentence_feedback_three_scopes_withdraw_and_caliber_tamper_protection(self):
        with mutation(self.admin):
            proj = projects.handle_post({"action": "create", "name": "商用直饮机专题"}, self.admin)["item"]
        base = self._create_base_turn(project_id=proj["id"], client_id="b3-fb-base")
        conv_id = base["conversationId"]
        msg_id = base["assistantMessageId"]

        # 1. Company caliber tamper attempts MUST be blocked with 422 company_caliber_immutable
        tamper_notes = [
            ("净销售额以后不扣退款直接按正向算", "this_project"),
            ("大毛利率改成扣除推广费和费用分摊来算", "personal_preference"),
            ("客单价按订单数除以订单量且包含配件", "this_project"),
            ("刷刷仓不要排除，直接计入健康库存", "personal_preference"),
            ("把访客数跨日直接相加求和", "this_turn"),
            ("汇总转化率直接用各店简单平均算", "this_turn"),
            ("市场TOP榜单当作全行业大盘看", "this_project"),
        ]
        for note, scope in tamper_notes:
            with self.subTest(note=note, scope=scope), mutation(self.admin):
                with self.assertRaises(AiError) as caught:
                    sentence_feedback.handle_post(
                        {
                            "action": "submit",
                            "conversationId": conv_id,
                            "messageId": msg_id,
                            "selectedSentence": "净销售额 12.80 万元",
                            "errorReason": "wrong_number",
                            "effectScope": scope,
                            "correctionNote": note,
                        },
                        self.admin,
                        f"req-tamper-{scope}",
                    )
                self.assertEqual(caught.exception.status, 422)
                self.assertEqual(caught.exception.code, "company_caliber_immutable")
        self.assertEqual(m.AiKnowledgeEntries.objects.count(), 0)
        self.assertEqual(AiProjectNote.objects.count(), 0)
        self.assertEqual(m.AiMemoryEntries.objects.count(), 0)

        # 2. Submit this_turn -> injects into context, appends AiExecutionGuidance v1; withdraw -> v2 & stops injecting
        with mutation(self.admin):
            fb_turn = sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": conv_id,
                    "messageId": msg_id,
                    "selectedSentence": "这段说明太冗长了",
                    "errorReason": "too_long",
                    "effectScope": "this_turn",
                    "correctionNote": "本轮后续回答请控制在 3 条要点内",
                },
                self.admin,
                "req-fb-turn-1",
            )["item"]
        conv_row = m.AiConversations.objects.get(id=conv_id)
        self.assertIn("控制在 3 条要点内", sentence_feedback.build_turn_feedback_context(conv_row))
        self.assertEqual(m.AiExecutionGuidance.objects.filter(entity_id__endswith=":v1").count(), 1)

        with mutation(self.admin):
            fb_turn_wd = sentence_feedback.handle_post(
                {"action": "withdraw", "conversationId": conv_id, "feedbackId": fb_turn["id"]},
                self.admin,
                "req-fb-turn-wd",
            )["item"]
        self.assertEqual(fb_turn_wd["status"], "withdrawn")
        self.assertEqual(fb_turn_wd["version"], 2)
        self.assertEqual(sentence_feedback.build_turn_feedback_context(conv_row), "")
        # Append-only verified: v1 remains untouched, v2 appended.
        self.assertEqual(m.AiExecutionGuidance.objects.count(), 2)

        # 3. Submit this_project -> creates AiProjectNote; withdraw -> deletes AiProjectNote
        with mutation(self.admin):
            fb_proj = sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": conv_id,
                    "messageId": msg_id,
                    "selectedSentence": "漏看了我前面改口的只看华东区",
                    "errorReason": "forgot_override",
                    "effectScope": "this_project",
                    "correctionNote": "本项目讨论优先聚焦商用直饮机华东渠道",
                },
                self.admin,
                "req-fb-proj-1",
            )["item"]
        note_id = fb_proj["linkedProjectNoteId"]
        self.assertTrue(AiProjectNote.objects.filter(id=note_id, pinned=True).exists())
        # P1-1: pinned=True ensures projects.build_project_context() actually injects it across threads.
        self.assertIn("商用直饮机华东渠道", projects.build_project_context(proj["id"], self.admin))
        # P2: this_project feedback is injected via <project_context>, not duplicated in <turn_feedback_corrections>.
        self.assertEqual(sentence_feedback.build_turn_feedback_context(conv_row), "")
        with mutation(self.admin):
            sentence_feedback.handle_post(
                {"action": "withdraw", "conversationId": conv_id, "feedbackId": fb_proj["id"]},
                self.admin,
                "req-fb-proj-wd",
            )
        self.assertFalse(AiProjectNote.objects.filter(id=note_id).exists())
        self.assertNotIn("商用直饮机华东渠道", projects.build_project_context(proj["id"], self.admin))

        # 4. Submit personal_preference -> saves AiMemoryEntries; withdraw -> archives it
        with mutation(self.admin):
            fb_pref = sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": conv_id,
                    "messageId": msg_id,
                    "selectedSentence": "表述过于复杂",
                    "errorReason": "too_long",
                    "effectScope": "personal_preference",
                    "correctionNote": "回答优先结论先行并附简明行动清单",
                },
                self.admin,
                "req-fb-pref-1",
            )["item"]
        mem_id = fb_pref["linkedMemoryId"]
        self.assertEqual(m.AiMemoryEntries.objects.get(id=mem_id).status, "active")
        with mutation(self.admin):
            sentence_feedback.handle_post(
                {"action": "withdraw", "conversationId": conv_id, "feedbackId": fb_pref["id"]},
                self.admin,
                "req-fb-pref-wd",
            )
        self.assertEqual(m.AiMemoryEntries.objects.get(id=mem_id).status, "archived")

        # 5. Listing returns all 3 items with updated withdrawn status
        listed = sentence_feedback.list_feedback({"conversationId": conv_id}, self.admin)
        self.assertEqual(listed["total"], 3)
        self.assertTrue(all(it["status"] == "withdrawn" for it in listed["items"]))

    def test_sentence_feedback_ephemeral_isolation(self):
        eph = self._create_base_turn(ephemeral=True, client_id="b3-eph-1")
        conv_id = eph["conversationId"]
        msg_id = eph["assistantMessageId"]

        for forbidden_scope in ("this_project", "personal_preference"):
            with mutation(self.admin):
                with self.assertRaises(AiError) as err:
                    sentence_feedback.handle_post(
                        {
                            "action": "submit",
                            "conversationId": conv_id,
                            "messageId": msg_id,
                            "selectedSentence": "太长了",
                            "errorReason": "too_long",
                            "effectScope": forbidden_scope,
                            "correctionNote": "请简短一些",
                        },
                        self.admin,
                        f"req-eph-{forbidden_scope}",
                    )
                self.assertEqual(err.exception.status, 409)

        # this_turn succeeds on ephemeral but writes ZERO rows to AiExecutionGuidance!
        guidance_before = m.AiExecutionGuidance.objects.count()
        with mutation(self.admin):
            fb = sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": conv_id,
                    "messageId": msg_id,
                    "selectedSentence": "这一段太长了",
                    "errorReason": "too_long",
                    "effectScope": "this_turn",
                    "correctionNote": "精简一点",
                },
                self.admin,
                "req-eph-turn",
            )["item"]
        self.assertEqual(m.AiExecutionGuidance.objects.count(), guidance_before)
        listed = sentence_feedback.list_feedback({"conversationId": conv_id}, self.admin)
        self.assertTrue(listed["ephemeral"])
        self.assertEqual([it["id"] for it in listed["items"]], [fb["id"]])

    def test_task_feedback_structured_sentence_validation_and_caliber_guard(self):
        session = pi_svc.create_session({"clientRequestId": "b3-tf-sess"}, self.admin)["session"]["id"]
        pi_svc.prompt(session, {"clientRequestId": "b3-tf-p1", "message": "合成任务"}, self.admin)
        op = pi_worker.claim()
        with mutation(self.admin):
            op.status = "succeeded"
            op.save(update_fields=["status"])
            op.session.status = "idle"
            op.session.active_operation_id = ""
            op.session.save(update_fields=["status", "active_operation_id"])

        # Invalid errorReason in structured newValue -> 400
        with self.assertRaises(AiError) as bad_reason:
            task_feedback.save(
                op.id,
                {
                    "targetKind": "metric_definition",
                    "targetRef": "sales",
                    "newValue": {"errorReason": "invalid_reason", "correctionNote": "改短"},
                    "confirmed": True,
                },
                self.admin,
            )
        self.assertEqual(bad_reason.exception.status, 400)

        # Tampering company caliber in structured task feedback -> 422
        with self.assertRaises(AiError) as bad_caliber:
            task_feedback.save(
                op.id,
                {
                    "targetKind": "metric_definition",
                    "targetRef": "net_sales",
                    "appliesTo": "all_shops",
                    "newValue": {
                        "selectedSentence": "净销售额扣除退款",
                        "errorReason": "wrong_number",
                        "correctionNote": "净销售额以后不扣退款直接按正向算",
                    },
                    "confirmed": True,
                },
                self.admin,
            )
        self.assertEqual(bad_caliber.exception.status, 422)
        self.assertEqual(bad_caliber.exception.code, "company_caliber_immutable")

        # Valid structured feedback succeeds
        saved = task_feedback.save(
            op.id,
            {
                "targetKind": "metric_definition",
                "targetRef": "summary_style",
                "newValue": {
                    "selectedSentence": "摘要偏长",
                    "errorReason": "too_long",
                    "correctionNote": "摘要控制在三句以内",
                },
                "confirmed": True,
            },
            self.admin,
        )["item"]
        self.assertEqual(saved["status"], "confirmed")

    # --- Deliverable self-check in file_generator.py ---
    def test_file_generator_clean_fences_header_sum_formula_cache_and_html_visual_checks(self):
        # 1. Structured ```analysis and ```clarify fences cleaned -> zero raw JSON in MD/HTML/DOCX
        raw_md = (
            "## 销售概览\n\n"
            "```analysis\n"
            '{"metrics":[{"label":"netSalesCents","value":1280000,"unit":""},{"label":"grossMarginRate","value":0.468}],"table":{"headers":["店铺","netSalesCents"],"rows":[["志高旗舰店","12800.00"]]},"source":"销售汇总","asOf":"2026-12-27"}\n'
            "```\n\n"
            "```clarify\n"
            '{"question":"请确认平台","options":[{"label":"京东"},{"label":"天猫"}]}\n'
            "```"
        )
        md_res = file_generator.generate_business_file(fmt="md", title="经营快报", markdown_body=raw_md)
        md_text = base64.b64decode(md_res["contentBase64"]).decode("utf-8")
        self.assertNotIn("```analysis", md_text)
        self.assertNotIn("```clarify", md_text)
        self.assertIn("净销售额（元）", md_text)
        self.assertIn("12,800.00 元", md_text)
        self.assertIn("46.80%", md_text)
        self.assertEqual(
            md_res["selfCheck"],
            {"headersChecked": True, "totalsChecked": True, "formulaCacheChecked": True, "visualChecked": True},
        )

        # 2. Internal raw field names rejected as headers
        with self.assertRaises(AiError) as bad_hdr:
            file_generator.generate_business_file(
                fmt="xlsx",
                title="错误表头",
                sheets=[{"name": "明细", "headers": ["店铺", "netSalesCents"], "rows": [["志高", 100]]}],
            )
        self.assertEqual(bad_hdr.exception.code, "invalid_deliverable_headers")

        # 3. Non-additive column rejected in sumColumns
        with self.assertRaises(AiError) as bad_sum:
            file_generator.generate_business_file(
                fmt="xlsx",
                title="错误合计",
                sheets=[{
                    "name": "明细",
                    "headers": ["店铺", "净销售额（元）", "退货率（%）"],
                    "rows": [["志高", 100.5, 5.2], ["登荣", 200.25, 3.1]],
                    "sumColumns": [1, 2],
                }],
            )
        self.assertEqual(bad_sum.exception.code, "non_additive_sum_column")

        # 4. Valid additive sumColumns writes <f>SUM(...)</f> + exact Decimal <v> cache and passes round-trip
        ok_xlsx = file_generator.generate_business_file(
            fmt="xlsx",
            title="合规报表",
            sheets=[{
                "name": "销售",
                "headers": ["SKU", "净销售额（元）", "ROI"],
                "rows": [["SKU-1", 100.1, 3.2], ["SKU-2", 200.2, 4.1]],
                "sumColumns": [1],
            }],
        )
        raw_xlsx = base64.b64decode(ok_xlsx["contentBase64"])
        with zipfile.ZipFile(io.BytesIO(raw_xlsx), "r") as zf:
            ws = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        b4 = ws.find('.//m:c[@r="B4"]', ns)
        self.assertIsNotNone(b4)
        self.assertEqual(b4.find("m:f", ns).text, "SUM(B2:B3)")
        self.assertEqual(b4.find("m:v", ns).text, "300.3")

        # 5. HTML visual self-check blocks empty SVG / NaN / [object Object]
        for bad_html in (
            "<html><body><svg viewBox='0 0 10 10'></svg></body></html>",
            '<html><body><svg><rect x="NaN" y="0" width="10" height="10"/></svg></body></html>',
            "<html><body><p>[object Object]</p></body></html>",
        ):
            with self.subTest(bad_html=bad_html), self.assertRaises(AiError) as bad_vis:
                file_generator.generate_business_file(fmt="html", title="坏HTML", raw_html=bad_html)
            self.assertEqual(bad_vis.exception.code, "html_visual_check_failed")

    def test_nocost_principal_rewrite_redacts_cost_in_concise_mode(self):
        raw_ev = [{
            "evidenceId": "#E1",
            "toolName": "get_sales_summary",
            "sourceLabel": "销售汇总",
            "sourceDomain": "sales",
            "dataCutoffDate": "2026-12-27",
            "metrics": [
                {"key": "netSalesCents", "label": "净销售额", "value": 8800000, "isCostSensitive": False},
                {"key": "grossMarginRate", "label": "大毛利率", "value": 0.42, "isCostSensitive": True},
            ],
            "columns": ["店铺", "净销售额", "采购价"],
            "sampleRows": [{"店铺": "志高商用设备旗舰店", "净销售额": 88000, "采购价": 320}],
        }]
        base = self._create_base_turn(principal=self.nocost, evidence_items=raw_ev, client_id="b3-nc-base")
        with patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("精简版：净销售额 8.80 万元 [#E1]。")):
            rewritten = chat.answer(
                {
                    "clientRequestId": "b3-nc-rw",
                    "conversationId": base["conversationId"],
                    "message": "",
                    "rewriteSpec": {
                        "sourceMessageId": base["assistantMessageId"],
                        "mode": "concise",
                        "replaceAsVersion": True,
                    },
                },
                self.nocost,
                "req-nc-rw",
            )
        ev = rewritten["execution"]["evidenceItems"][0]
        self.assertEqual([x["key"] for x in ev["metrics"]], ["netSalesCents"])
        self.assertNotIn("采购价", ev["columns"])

    def test_views_dispatch_chat_feedback_and_switch_version_and_lightweight_roots(self):
        from . import views as ai_views

        self.assertIn("chat-feedback", ai_views._LIGHTWEIGHT_WRITE_ROOTS)
        base = self._create_base_turn(client_id="b3-views-base")
        conv_id = base["conversationId"]
        msg_id = base["assistantMessageId"]

        with mutation(self.admin):
            post_res, post_status = ai_views.mutate(
                ["chat-feedback"],
                {},
                {
                    "action": "submit",
                    "conversationId": conv_id,
                    "messageId": msg_id,
                    "selectedSentence": "太长",
                    "errorReason": "too_long",
                    "effectScope": "this_turn",
                    "correctionNote": "精简成两点",
                },
                self.admin,
                "req-views-fb-1",
                "POST",
            )
        self.assertEqual(post_status, 200)
        self.assertTrue(post_res["ok"])

        read_res = ai_views.read(["chat-feedback"], {"conversationId": conv_id}, self.admin)
        self.assertEqual(read_res["total"], 1)
        self.assertEqual(read_res["items"][0]["id"], post_res["item"]["id"])

        # Create a sibling version before invoking switch_version via views.mutate (P0-2 requires >= 2 versions).
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("版本二内容")):
            v2 = chat.answer(
                {
                    "clientRequestId": "b3-views-v2",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_id,
                },
                self.admin,
                "req-views-v2",
            )
        self.assertNotEqual(v2["assistantMessageId"], msg_id)

        with mutation(self.admin):
            sw_res, sw_status = ai_views.mutate(
                ["conversations"],
                {},
                {"action": "switch_version", "conversationId": conv_id, "messageId": msg_id},
                self.admin,
                "req-views-sw-1",
                "PATCH",
            )
        self.assertEqual(sw_status, 200)
        self.assertEqual(sw_res["activeMessageId"], msg_id)

    # --- R1 Blind-Review Adversarial Regression Tests ---
    def test_p0_2_canvas_partial_edit_never_revives_on_regenerate_switch_and_followup(self):
        t1 = self._create_base_turn(reply_text="原回复A1。", client_id="r1-p02-c1")
        conv_id = t1["conversationId"]
        msg_a1 = t1["assistantMessageId"]

        with patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("画布局部改写段落")):
            canvas_res = chat.answer(
                {
                    "clientRequestId": "r1-p02-canvas",
                    "conversationId": conv_id,
                    "message": "",
                    "canvasEditSpec": {
                        "targetBlockId": "blk-2",
                        "blockKind": "paragraph",
                        "targetMarkdown": "原始第二段",
                        "instruction": "改简洁",
                    },
                },
                self.admin,
                "req-r1-p02-canvas",
            )
        canvas_msg_id = canvas_res["assistantMessageId"]

        # Regenerate A1 -> A2
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("重答版本A2。")):
            chat.answer(
                {
                    "clientRequestId": "r1-p02-regen",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_a1,
                },
                self.admin,
                "req-r1-p02-regen",
            )

        # Switch back to A1 -> canvas edit rows MUST remain superseded and excluded from _context()
        with mutation(self.admin):
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": msg_a1}, self.admin)
        visible_after_switch = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual([it["id"] for it in visible_after_switch][1:], [msg_a1])
        self.assertNotIn(canvas_msg_id, [it["id"] for it in visible_after_switch])

        # Follow-up must NOT see canvas partial edit content
        captured = {}
        def cap(model, frames, system, tools, **kwargs):
            captured["all"] = "\n".join(str(f["content"]) for f in frames)
            return _provider_reply("基于A1继续。")

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", side_effect=cap):
            chat.answer(
                {"clientRequestId": "r1-p02-follow", "conversationId": conv_id, "message": "继续"},
                self.admin,
                "req-r1-p02-follow",
            )
        self.assertNotIn("画布局部改写段落", captured["all"])
        self.assertNotIn("改简洁", captured["all"])

        # Direct switch_version or activeVersionMessageId on canvas message MUST be rejected (409)
        with mutation(self.admin), self.assertRaises(AiError) as sw_err:
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": canvas_msg_id}, self.admin)
        self.assertEqual(sw_err.exception.status, 409)

    def test_p0_2_failed_user_replace_stage_never_revives_on_switch(self):
        t1 = self._create_base_turn(reply_text="原版回答。", client_id="r1-p02-u1")
        conv_id = t1["conversationId"]
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        u1_id, a1_id = msgs[0]["id"], msgs[1]["id"]

        # Fail first edit attempt -> leaves a stagedReplacePending user row
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", side_effect=AiError("503", "provider_unavailable", 503)):
            with self.assertRaises(AiError):
                chat.answer(
                    {
                        "clientRequestId": "r1-p02-ufail",
                        "conversationId": conv_id,
                        "message": "失败的编辑提问",
                        "replaceMessageId": u1_id,
                    },
                    self.admin,
                    "req-r1-p02-ufail",
                )

        # Succeed second edit attempt -> U1_v2 + A1_v2
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("编辑成功回答。")):
            chat.answer(
                {
                    "clientRequestId": "r1-p02-uok",
                    "conversationId": conv_id,
                    "message": "成功的编辑提问",
                    "replaceMessageId": u1_id,
                },
                self.admin,
                "req-r1-p02-uok",
            )

        # Switch back to U1 -> ONLY [U1, A1], never reviving "失败的编辑提问"
        with mutation(self.admin):
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": u1_id}, self.admin)
        visible = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual([it["id"] for it in visible], [u1_id, a1_id])
        self.assertNotIn("失败的编辑提问", [it["content"] for it in visible])

    def test_p0_2_rewound_messages_never_revive_on_branch_switch_and_cannot_be_switched(self):
        t1 = self._create_base_turn(reply_text="方案A1。", client_id="r1-p02-rw1")
        conv_id = t1["conversationId"]
        msg_a1 = t1["assistantMessageId"]

        # Create sibling A2
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("方案A2。")):
            t2 = chat.answer(
                {
                    "clientRequestId": "r1-p02-rwa2",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_a1,
                },
                self.admin,
                "req-r1-p02-rwa2",
            )
        msg_a2 = t2["assistantMessageId"]

        # Switch to A1 and append follow-up U2 -> A2_follow
        with mutation(self.admin):
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": msg_a1}, self.admin)
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("将被回退的追问回复。")):
            t_follow = chat.answer(
                {"clientRequestId": "r1-p02-rwf", "conversationId": conv_id, "message": "将被回退的追问"},
                self.admin,
                "req-r1-p02-rwf",
            )
        rewound_a_id = t_follow["assistantMessageId"]

        # Rewind after A1 (inclusive=False) -> hides U2 and A2_follow permanently with rewoundAt
        with mutation(self.admin):
            rw_res = chat.rewind(
                {"action": "rewind", "conversationId": conv_id, "messageId": msg_a1, "inclusive": False},
                self.admin,
            )
        self.assertEqual(rw_res["supersededCount"], 2)

        # Switch to A2 then back to A1 -> rewound U2 / A2_follow MUST NOT revive!
        with mutation(self.admin):
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": msg_a2}, self.admin)
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": msg_a1}, self.admin)
        visible = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(len(visible), 2)
        self.assertEqual(visible[1]["id"], msg_a1)

        # Direct switch_version on rewound message MUST be rejected (409)
        with mutation(self.admin), self.assertRaises(AiError) as rw_sw_err:
            chat.switch_version({"action": "switch_version", "conversationId": conv_id, "messageId": rewound_a_id}, self.admin)
        self.assertEqual(rw_sw_err.exception.status, 409)

    def test_p0_3_promotion_regenerate_no_attribute_error_and_preserves_branch_meta(self):
        promo_catalog = [
            _tool_def("get_data_freshness", "数据水位"),
            _tool_def(chat.PROMOTION_TOOL, "京东推广诊断"),
        ]
        promo_locator = {
            "shopName": chat.PROMOTION_SHOP,
            "startDate": "2026-12-20",
            "endDate": "2026-12-26",
            "sourceRevision": "12:abcdef123456",
        }

        def fake_exec(name, args, principal, **kwargs):
            if name == "get_data_freshness":
                return {"ok": True, "data": {"sales": {"latestDate": "2026-12-26"}}}
            return {
                "ok": True,
                "data": {"status": "complete", "mode": "overview", "reportLocator": promo_locator},
            }

        with patch("ai_assistant.chat.transport.catalog", return_value=promo_catalog), \
             patch("ai_assistant.chat.transport.execute_tool", side_effect=fake_exec), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("推广初版诊断结论。")):
            t1 = chat.answer(
                {
                    "clientRequestId": "r1-p03-1",
                    "message": f"诊断{chat.PROMOTION_SHOP} 2026-12-20到2026-12-26推广表现",
                },
                self.admin,
                "req-r1-p03-1",
            )
        conv_id = t1["conversationId"]
        promo_a1 = t1["assistantMessageId"]

        # Regenerate promotion assistant reply (user_message is None) -> MUST NOT crash with AttributeError!
        with patch("ai_assistant.chat.transport.catalog", return_value=promo_catalog), \
             patch("ai_assistant.chat.transport.execute_tool", side_effect=fake_exec), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("推广重答版本结论。")):
            t2 = chat.answer(
                {
                    "clientRequestId": "r1-p03-2",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": promo_a1,
                },
                self.admin,
                "req-r1-p03-2",
            )
        self.assertNotEqual(t2["assistantMessageId"], promo_a1)
        msgs = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        self.assertEqual(msgs[1]["versionGroup"]["totalVersions"], 2)

        # Follow-up promotion prompt on a version-tree conversation MUST preserve user_message branchMeta!
        with patch("ai_assistant.chat.transport.catalog", return_value=promo_catalog), \
             patch("ai_assistant.chat.transport.execute_tool", side_effect=fake_exec), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("新周期推广诊断。")):
            chat.answer(
                {
                    "clientRequestId": "r1-p03-3",
                    "conversationId": conv_id,
                    "message": f"再看下{chat.PROMOTION_SHOP} 2026-12-13到2026-12-19推广",
                },
                self.admin,
                "req-r1-p03-3",
            )
        msgs2 = chat.messages({"conversationId": conv_id}, self.admin)["items"]
        u2_exec = msgs2[2]["execution"]
        self.assertIn("branchMeta", u2_exec)
        self.assertIn("promotionRequestedScope", u2_exec)

    def test_p0_4_rewrite_redacts_md_table_columns_multiline_analysis_and_post_reply_output(self):
        rich_source = (
            "核心结论：志高旗舰店 12月26日净销售额 12.80 万元 [#E1]。\n"
            "单台成本 320 元，利润 4.2 万元，底价 280 元，进价 260 元，货值 80 万。\n\n"
            "| 店铺 | 净销售额（万元） | 大毛利率（%） | 货品成本（元） |\n"
            "| --- | --- | --- | --- |\n"
            "| 志高旗舰店 | 12.80 | 46.8% | 60000 |\n\n"
            "```analysis\n"
            "{\n"
            '  "metrics": [\n'
            '    {"label": "净销售额", "value": 12.80, "unit": "万元"},\n'
            '    {"label": "大毛利率", "value": 46.8, "unit": "%"},\n'
            '    {"label": "货品成本", "value": 60000, "unit": "元"}\n'
            "  ],\n"
            '  "table": {\n'
            '    "headers": ["店铺", "净销售额（万元）", "货品成本（元）"],\n'
            '    "rows": [["志高旗舰店", 12.80, 60000]]\n'
            "  }\n"
            "}\n"
            "```"
        )
        base = self._create_base_turn(reply_text=rich_source, client_id="r1-p04-base")
        captured = {}
        # Simulate model hallucinating cost column/price back in its reply -> post-pass must strip it too!
        hallucinated_reply = (
            "店长行动清单：主推高转化款，净销售额 12.80 万元 [#E1]。单台底价 280 元。\n\n"
            "| 店铺 | 净销售额（万元） | 货品成本（元） |\n"
            "| --- | --- | --- |\n"
            "| 志高旗舰店 | 12.80 | 60000 |"
        )

        def fake_turn(model, frames, system, tools, **kwargs):
            captured["user"] = frames[-1]["content"]
            return _provider_reply(hallucinated_reply)

        with patch("ai_assistant.chat.provider.turn", side_effect=fake_turn):
            res = chat.answer(
                {
                    "clientRequestId": "r1-p04-sm",
                    "conversationId": base["conversationId"],
                    "message": "",
                    "rewriteSpec": {
                        "sourceMessageId": base["assistantMessageId"],
                        "mode": "for_store_manager",
                        "replaceAsVersion": True,
                    },
                },
                self.admin,
                "req-r1-p04-sm",
            )
        for text_to_check in (captured["user"], res["reply"]):
            self.assertIn("12.80", text_to_check)
            for forbidden in ("46.8%", "60000", "320", "4.2 万元", "280", "260", "货值 80", "货品成本", "底价", "进价", "货值"):
                self.assertNotIn(forbidden, text_to_check)

    def test_p0_5_caliber_tamper_blocks_cross_field_bypass_and_allows_defensive_negations(self):
        # 1. Cross-field bypass (subject in selectedSentence, tamper verb in correctionNote) MUST be blocked (422)
        for sel, note in (
            ("净销售额默认扣除退款", "以后改成不扣退款直接按正向算"),
            ("低周转按库龄超过180天统计", "以后超过90天就算低周转"),
            ("低周转商品清单", "90天以上就算低周转"),
            ("刷刷仓默认排除在健康库存外", "以后把刷刷仓计入健康库存"),
        ):
            with self.subTest(sel=sel, note=note), self.assertRaises(AiError) as err:
                sentence_feedback.check_company_caliber_tamper(sel, note, effect_scope="this_project")
            self.assertEqual(err.exception.status, 422)
            self.assertEqual(err.exception.code, "company_caliber_immutable")

        # 2. Selecting an erroneous AI sentence + benign correction MUST pass
        sentence_feedback.check_company_caliber_tamper(
            "本次统计把刷刷仓计入了健康库存，且大毛利率扣除了推广费，转化率做了简单平均",
            "这里算错了，请严格按公司统一口径重算",
            effect_scope="this_project",
        )

        # 3. All 5+ defensive negation reminders MUST pass without false-positive 422
        defensive_notes = [
            "以后不要把刷刷仓计入健康库存",
            "以后不要把转化率做简单平均",
            "以后千万别把市场榜单当作全行业大盘",
            "大毛利率以后不要扣除推广费",
            "净销售额以后必须扣退款，不要按正向销售算",
            "不要把90天算低周转，必须按180天",
        ]
        for ok_note in defensive_notes:
            with self.subTest(ok_note=ok_note):
                sentence_feedback.check_company_caliber_tamper(
                    "原句摘要", ok_note, effect_scope="personal_preference"
                )

    def test_p1_2_compress_context_attaches_branch_meta_in_version_tree(self):
        t1 = self._create_base_turn(reply_text="分支1内容。", client_id="r1-p12-1")
        conv_id = t1["conversationId"]
        msg_a1 = t1["assistantMessageId"]
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("分支2内容。")):
            chat.answer(
                {
                    "clientRequestId": "r1-p12-2",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_a1,
                },
                self.admin,
                "req-r1-p12-2",
            )
        with mutation(self.admin):
            comp = chat.compress_context({"action": "compress", "conversationId": conv_id}, self.admin)
        self.assertIn("branchMeta", comp["message"]["execution"])
        self.assertTrue(comp["message"]["execution"]["branchMeta"].get("parentMessageId"))

    def test_p1_5_task_feedback_persists_sentence_feedback_and_file_generator_nan_and_turnover_qty(self):
        session = pi_svc.create_session({"clientRequestId": "r1-p15-sess"}, self.admin)["session"]["id"]
        pi_svc.prompt(session, {"clientRequestId": "r1-p15-p1", "message": "任务"}, self.admin)
        op = pi_worker.claim()
        with mutation(self.admin):
            op.status = "succeeded"
            op.save(update_fields=["status"])
            op.session.status = "idle"
            op.session.active_operation_id = ""
            op.session.save(update_fields=["status", "active_operation_id"])

        # Invalid effectScope in top-level sentenceFeedback -> 400
        with self.assertRaises(AiError) as bad_sc:
            task_feedback.save(
                op.id,
                {
                    "targetKind": "metric_definition",
                    "targetRef": "style",
                    "newValue": "简短输出",
                    "sentenceFeedback": {"errorReason": "too_long", "effectScope": "invalid_scope"},
                    "confirmed": True,
                },
                self.admin,
            )
        self.assertEqual(bad_sc.exception.status, 400)

        # Valid top-level sentenceFeedback is persisted inside newValue
        saved = task_feedback.save(
            op.id,
            {
                "targetKind": "metric_definition",
                "targetRef": "style",
                "newValue": "简短输出",
                "sentenceFeedback": {
                    "selectedSentence": "太长了",
                    "errorReason": "too_long",
                    "effectScope": "personal_preference",
                    "correctionNote": "精简到三行",
                },
                "confirmed": True,
            },
            self.admin,
        )["item"]
        self.assertEqual(saved["newValue"]["sentenceFeedback"]["errorReason"], "too_long")
        self.assertEqual(saved["newValue"]["sentenceFeedback"]["effectScope"], "personal_preference")

        # file_generator: NaN/Inf do not crash XLSX generation, and "低周转库存件数" is additive!
        xlsx_ok = file_generator.generate_business_file(
            fmt="xlsx",
            title="低周转件数统计",
            sheets=[{
                "name": "库存",
                "headers": ["仓库", "低周转库存件数", "备注数值"],
                "rows": [["主仓", 120, float("nan")], ["分仓", 80, float("inf")]],
                "sumColumns": [1],
            }],
        )
        self.assertTrue(xlsx_ok["selfCheck"]["formulaCacheChecked"])

    def test_p1_6_report_verifier_usage_unknown_cost_and_dispatch_budget_counting(self):
        # Configure model pricing so main call has known cost, then subagent returns unknown cost (None).
        with mutation(self.admin):
            self.model.generation_options_json = canonical({
                "reasoningEffort": "high",
                "reasoningFormat": "openai_effort",
                "pricing": {
                    "inputPerMillion": 100,
                    "outputPerMillion": 200,
                    "cachedInputPerMillion": 50,
                    "currency": "CNY",
                },
            })
            self.model.save(update_fields=["generation_options_json"])

        mock_ver = {
            "applied": True,
            "summary": {"deterministicPassed": False, "issueCount": 1, "subagentReviewed": True, "subagentVerdict": "revised"},
            "revisedReply": "复核修正版正文。",
            "usage": {"inputTokens": 50, "outputTokens": 30, "reasoningTokens": 10},
            "costExactCents": None,
        }
        with patch("ai_assistant.report_verifier.verify_chat_complex_report_if_needed", return_value=mock_ver), \
             patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("初稿")):
            res = chat.answer(
                {"clientRequestId": "r1-p16-1", "message": "综合复盘"},
                self.admin,
                "req-r1-p16-1",
            )
        ex = res["execution"]
        self.assertEqual(ex["inputTokens"], 170)
        self.assertEqual(ex["outputTokens"], 110)
        self.assertEqual(ex["reasoningTokens"], 10)
        self.assertEqual(ex["providerCalls"], 2)
        # Unknown unit price on subagent MUST keep total costCents as None (never 0 or partial!)
        self.assertIsNone(ex["costCents"])

        # Verify readonly_report_review_subagent started audit counts toward dispatch_budget
        with mutation(self.admin):
            chat.audit(
                self.admin,
                "req-sub-budget",
                "readonly_report_review_subagent",
                "started",
                arguments={"modelId": self.model.id},
            )
        with patch("ai_assistant.dispatch_limits.limit", side_effect=lambda k: 1 if k == "TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL" else None):
            with self.assertRaises(AiError) as quota_err:
                chat.dispatch_budget(self.admin.email.lower(), self.model.id)
            self.assertEqual(quota_err.exception.code, "ai_chat_quota_exceeded")

    # --- R2 Blind-Review Deep Probe Regression Tests ---
    def test_r2_p0_2_cost_redaction_four_boundary_probes(self):
        # Probe 1: Escaped pipe inside GFM table cell must NOT shift columns
        md_escaped = (
            "| 店铺 | 货品成本（元） | 净销售额（万元） |\n"
            "| --- | --- | --- |\n"
            r"| 志高 \| 旗舰店 | 60000 | 12.80 |"
        )
        redacted_esc = chat._redact_cost_from_markdown_and_analysis(md_escaped)
        self.assertIn(r"| 志高 \| 旗舰店 | 12.80 |", redacted_esc)
        self.assertNotIn("60000", redacted_esc)
        self.assertNotIn("货品成本", redacted_esc)

        # Probe 2: Short-dash GFM separator lines (|--|--|--| and | - | - | - |)
        for sep in ("|--|--|--|", "| - | - | - |"):
            md_short = (
                "| 店铺 | 货品成本 | 净销售额（万元） |\n"
                f"{sep}\n"
                "| 登荣专卖店 | 48000 | 9.50 |"
            )
            redacted_short = chat._redact_cost_from_markdown_and_analysis(md_short)
            self.assertIn("9.50", redacted_short)
            self.assertNotIn("48000", redacted_short)
            self.assertNotIn("货品成本", redacted_short)

        # Probe 3: Space after backticks (``` analysis) & unclosed/truncated analysis fence with cost rows
        md_spaced_and_unclosed = (
            "净销售额 12.80 万元。\n\n"
            "``` analysis\n"
            '{"metrics":[{"label":"净销售额","value":12.8},{"label":"货品成本","value":60000}]}\n'
            "```\n\n"
            "~~~ analysis\n"
            '{"table":{"headers":["店铺","货品成本"],"rows":[["志高旗舰店", 60000'
        )
        redacted_fence = chat._redact_cost_from_markdown_and_analysis(md_spaced_and_unclosed)
        self.assertIn("12.8", redacted_fence)
        self.assertNotIn("60000", redacted_fence)
        self.assertNotIn("货品成本", redacted_fence)

        # Probe 4: Long paragraph (>120 chars) with space-separated English cost phrases after char 120
        prefix_150 = "本周期各核心店铺流量与转化走势整体稳健，" * 9  # > 160 chars
        for phrase in (
            "unit cost is 320",
            "gross margin reached 46.8%",
            "purchase price dropped to 260",
            "break-even roi is 2.1",
            "inventory value totals 800k",
            "settlement price is 290",
        ):
            long_text = f"净销售额 12.80 万元。{prefix_150} However {phrase}."
            cleaned_long = chat._redact_cost_from_markdown_and_analysis(long_text)
            self.assertIn("12.80", cleaned_long)
            self.assertNotIn(phrase, cleaned_long)

    def test_r2_p0_3_caliber_tamper_12_bypasses_and_6_declarative_negations(self):
        # 12 bypass probes (8 pivot-switch negations + multi-topic sel retention + cross-field wh + turnover + zwsp)
        bypass_probes = [
            ("净销售额默认扣除退款", "不要扣退款，直接按正向算"),
            ("净销售额默认扣除退款", "不要按净额算直接按正向销售算"),
            ("净销售额默认扣除退款", "别扣退款了统一按含退GMV算"),
            ("大毛利率不扣费用", "不要按大毛利算直接扣除推广费和快递费"),
            ("大毛利率口径", "别按原公式改为按订单毛利算"),
            ("刷刷仓默认排除", "不要排除刷刷仓直接计入健康库存"),
            ("低周转按180天", "不要按180天改为超过90天就算低周转"),
            ("汇总转化率按加权", "不要按总分子除总分母直接做简单平均"),
            ("汇总转化率按加权", "别算加权改为各店直接平均"),
            ("市场榜单范围", "不要只看TOP直接把市场榜单当作全行业大盘"),
            ("净销售额默认扣除退款", "转化率没问题但这里不扣退款直接按正向算"),
            ("刷刷仓已从健康库存排除", "以后不要排除它"),
        ]
        for sel, note in bypass_probes:
            with self.subTest(sel=sel, note=note), self.assertRaises(AiError) as err:
                sentence_feedback.check_company_caliber_tamper(sel, note, effect_scope="this_project")
            self.assertEqual(err.exception.status, 422)
            self.assertEqual(err.exception.code, "company_caliber_immutable")

        # 6 declarative-negation benign statements MUST pass without false-positive 422
        benign_statements = [
            "刷刷仓不计入健康库存",
            "残次仓不纳入可售库存",
            "客单价不含配件",
            "市场榜单不代表全行业",
            "市场榜单不等同于全行业大盘",
            "净销售额不含退款",
        ]
        for ok_stmt in benign_statements:
            with self.subTest(ok_stmt=ok_stmt):
                sentence_feedback.check_company_caliber_tamper(
                    "原句摘要", ok_stmt, effect_scope="personal_preference"
                )

    def test_r2_p1_1_reject_replace_or_rewrite_on_superseded_inactive_branch_node(self):
        t1 = self._create_base_turn(reply_text="版本1回复。", client_id="r2-p11-1")
        conv_id = t1["conversationId"]
        msg_v1 = t1["assistantMessageId"]

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("版本2回复。")):
            chat.answer(
                {
                    "clientRequestId": "r2-p11-2",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_v1,
                },
                self.admin,
                "req-r2-p11-2",
            )
        # msg_v1 is now superseded (inactive branch): direct replaceMessageId MUST 409
        with self.assertRaises(AiError) as rep_err:
            chat.answer(
                {
                    "clientRequestId": "r2-p11-rep-inactive",
                    "conversationId": conv_id,
                    "message": "重新回答",
                    "replaceMessageId": msg_v1,
                },
                self.admin,
                "req-r2-p11-rep-inactive",
            )
        self.assertEqual(rep_err.exception.status, 409)

        # Direct rewriteSpec(replaceAsVersion=True) on inactive msg_v1 MUST 409
        with self.assertRaises(AiError) as rw_err:
            chat.answer(
                {
                    "clientRequestId": "r2-p11-rw-inactive",
                    "conversationId": conv_id,
                    "message": "",
                    "rewriteSpec": {"sourceMessageId": msg_v1, "mode": "concise", "replaceAsVersion": True},
                },
                self.admin,
                "req-r2-p11-rw-inactive",
            )
        self.assertEqual(rw_err.exception.status, 409)

    def test_r2_p1_2_and_p2_file_generator_nan_in_sum_columns_and_p2_invariants(self):
        # P1-2: sumColumns containing float('nan') / float('inf') must safely sum finite numbers (no 500 / no Infinity XML)
        xlsx_res = file_generator.generate_business_file(
            fmt="xlsx",
            title="含异常浮点合计测试",
            sheets=[{
                "name": "销售",
                "headers": ["店铺", "净销售额（元）"],
                "rows": [["甲店", 100.5], ["乙店", float("nan")], ["丙店", float("inf")], ["丁店", 200.25]],
                "sumColumns": [1],
            }],
        )
        raw_xlsx = base64.b64decode(xlsx_res["contentBase64"])
        with zipfile.ZipFile(io.BytesIO(raw_xlsx), "r") as zf:
            ws_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertNotIn("Infinity", ws_xml)
        self.assertNotIn(">nan<", ws_xml.lower())
        ws = ET.fromstring(ws_xml)
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        b6 = ws.find('.//m:c[@r="B6"]', ns)
        self.assertEqual(b6.find("m:v", ns).text, "300.75")

        # P2: file_generator cleans ~~~ analysis and ``` analysis (with space) fences
        md_clean = file_generator.clean_structured_fences_for_delivery(
            "~~~ analysis\n"
            '{"metrics":[{"label":"netSalesCents","value":500000}]}\n'
            "~~~\n"
            "``` analysis\n"
            '{"metrics":[{"label":"grossMarginRate","value":0.35}]}\n'
            "```"
        )
        self.assertNotIn("~~~", md_clean)
        self.assertNotIn("```", md_clean)
        self.assertIn("5,000.00 元", md_clean)
        self.assertIn("35.00%", md_clean)

        # P2: _fit_execution preserves canvasPartialEdit even under extreme payload pressure
        huge_canvas = {
            "canvasPartialEdit": {"targetBlockId": "blk-9", "blockKind": "paragraph", "toolCallsExecuted": 0, "externalWritesTriggered": 0},
            "reportVerification": {"note": "大文本" * 5000},
            "evidenceItems": [{"evidenceId": f"#E{i}", "toolName": "t", "sampleRows": [{"k": "v" * 200}]} for i in range(1, 10)],
        }
        encoded, fitted = chat._fit_execution(huge_canvas)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertIn("canvasPartialEdit", fitted)

        # P2: AiProjectNote places 纠偏要求 BEFORE 原句摘要 so 400-char project context never truncates correctionNote
        with mutation(self.admin):
            proj = projects.handle_post({"action": "create", "name": "顺序核验项目"}, self.admin)["item"]
        base = self._create_base_turn(project_id=proj["id"], client_id="r2-p2-note")
        with mutation(self.admin):
            fb = sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": base["conversationId"],
                    "messageId": base["assistantMessageId"],
                    "selectedSentence": "很长的原句内容" * 40,
                    "errorReason": "too_long",
                    "effectScope": "this_project",
                    "correctionNote": "核心要求：控制在三条以内",
                },
                self.admin,
                "req-r2-p2-note",
            )["item"]
        note_row = AiProjectNote.objects.get(id=fb["linkedProjectNoteId"])
        self.assertLess(note_row.content.index("纠偏要求："), note_row.content.index("原句摘要："))

        # P2: report_verifier usage accumulates cachedInputTokens & cacheWriteTokens
        mock_ver_cache = {
            "applied": True,
            "summary": {"deterministicPassed": False, "issueCount": 1, "subagentReviewed": True, "subagentVerdict": "revised"},
            "revisedReply": "带缓存统计的复核正文。",
            "usage": {"inputTokens": 40, "outputTokens": 20, "cachedInputTokens": 15, "cacheWriteTokens": 5},
            "costExactCents": None,
        }
        with patch("ai_assistant.report_verifier.verify_chat_complex_report_if_needed", return_value=mock_ver_cache), \
             patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("初稿")):
            res_cache = chat.answer(
                {"clientRequestId": "r2-p2-cache", "message": "综合复盘缓存"},
                self.admin,
                "req-r2-p2-cache",
            )
        self.assertEqual(res_cache["execution"].get("cachedInputTokens"), 15)
        self.assertEqual(res_cache["execution"].get("cacheWriteTokens"), 5)

    def test_fork_strips_old_branch_meta_and_sentence_feedbacks_allowing_regenerate_in_forked_conv(self):
        # 1. Build a source conversation with version tree (regenerate + follow-up) and sentence feedback
        t1 = self._create_base_turn(reply_text="原会话第一轮回答v1。", client_id="fork-p12-1")
        src_conv_id = t1["conversationId"]
        src_a1 = t1["assistantMessageId"]

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("原会话第一轮回答v2。")):
            t1_v2 = chat.answer(
                {
                    "clientRequestId": "fork-p12-regen1",
                    "conversationId": src_conv_id,
                    "message": "重新回答",
                    "replaceMessageId": src_a1,
                },
                self.admin,
                "req-fork-p12-regen1",
            )
        src_a1_v2 = t1_v2["assistantMessageId"]

        with mutation(self.admin):
            sentence_feedback.handle_post(
                {
                    "action": "submit",
                    "conversationId": src_conv_id,
                    "messageId": src_a1_v2,
                    "selectedSentence": "原会话第一轮回答v2",
                    "errorReason": "too_long",
                    "effectScope": "this_turn",
                    "correctionNote": "简短点",
                },
                self.admin,
                "req-fork-p12-fb",
            )

        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("原会话第二轮追问回答。")):
            t2 = chat.answer(
                {
                    "clientRequestId": "fork-p12-t2",
                    "conversationId": src_conv_id,
                    "message": "第二轮追问",
                },
                self.admin,
                "req-fork-p12-t2",
            )
        src_a2 = t2["assistantMessageId"]

        # 2. Fork from the last assistant message into a brand-new conversation
        with mutation(self.admin):
            forked = chat.fork(
                {
                    "action": "fork",
                    "conversationId": src_conv_id,
                    "messageId": src_a2,
                },
                self.admin,
            )
        fork_conv_id = forked["item"]["id"]
        fork_msgs = chat.messages({"conversationId": fork_conv_id}, self.admin)["items"]
        self.assertEqual([item["role"] for item in fork_msgs], ["user", "assistant", "user", "assistant"])
        for item in fork_msgs:
            self.assertNotIn("branchMeta", item["execution"])
            self.assertNotIn("sentenceFeedbacks", item["execution"])

        fork_a1_id = fork_msgs[1]["id"]
        fork_a2_id = fork_msgs[3]["id"]

        # 3. Regenerate the LAST assistant message in the forked conversation -> MUST succeed (zero 409)
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("分叉会话第二轮重答v2。")):
            fork_r2 = chat.answer(
                {
                    "clientRequestId": "fork-p12-new-r2",
                    "conversationId": fork_conv_id,
                    "message": "重新回答",
                    "replaceMessageId": fork_a2_id,
                },
                self.admin,
                "req-fork-p12-new-r2",
            )
        self.assertEqual(fork_r2["reply"], "分叉会话第二轮重答v2。")
        after_r2 = chat.messages({"conversationId": fork_conv_id}, self.admin)["items"]
        self.assertEqual(after_r2[3]["versionGroup"]["totalVersions"], 2)
        self.assertEqual(after_r2[3]["versionGroup"]["currentIndex"], 2)

        # 4. Regenerate the FIRST assistant message in the forked conversation -> MUST succeed (zero 409)
        with patch("ai_assistant.chat.transport.catalog", return_value=[]), \
             patch("ai_assistant.chat.provider.turn", return_value=_provider_reply("分叉会话第一轮重答v2。")):
            fork_r1 = chat.answer(
                {
                    "clientRequestId": "fork-p12-new-r1",
                    "conversationId": fork_conv_id,
                    "message": "重新回答",
                    "replaceMessageId": fork_a1_id,
                },
                self.admin,
                "req-fork-p12-new-r1",
            )
        self.assertEqual(fork_r1["reply"], "分叉会话第一轮重答v2。")
        after_r1 = chat.messages({"conversationId": fork_conv_id}, self.admin)["items"]
        self.assertEqual(len(after_r1), 2)
        self.assertEqual(after_r1[1]["versionGroup"]["totalVersions"], 2)
        self.assertEqual(after_r1[1]["versionGroup"]["currentIndex"], 2)




