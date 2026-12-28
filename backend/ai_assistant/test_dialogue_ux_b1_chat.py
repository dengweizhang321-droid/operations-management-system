"""Focused regression tests for Batch 1 Step 1.1 (AI Dialogue UX core chat pipeline)."""
from __future__ import annotations

import base64
import json
from copy import deepcopy
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from . import chat, codex_reporting, models as m, provider, transport
from .model_capabilities import options as generation_options
from .policy import AiError, canonical, digest
from .test_thinking_level_probe import leveled_model
from . import tests as support

# Minimal valid 1x1 PNG (67 bytes) for image-attachment rejection tests.
TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DialogueUxB1ChatTests(TestCase):
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        self.entries = deepcopy(support.CATALOG)
        self.entries[0]["execution"]["maxCallsPerRequest"] = 10

    # --- B1-1: Four-tier length & presentation rules + table preview boundary ---

    def test_b1_1_four_tier_rules_and_caliber_contracts_present(self):
        for prompt_text in (chat.CHAT_VISUAL_ANALYSIS_SYSTEM, codex_reporting._ANALYSIS):
            self.assertIn("四档规则", prompt_text)
            self.assertIn("用户当轮明确要求最高优先", prompt_text)
            self.assertIn("单值/单期短问", prompt_text)
            self.assertIn("不硬凑 4 张", prompt_text)
            self.assertIn("truncated=true", prompt_text)
            self.assertIn("前 60 行", prompt_text)
            self.assertIn("严禁将前 60 行", prompt_text)
            self.assertIn("用元", prompt_text)
        # Preserve caliber_eval contract phrases in codex_reporting._ANALYSIS.
        for phrase in (
            "分子合计除以分母合计",
            "人民币分转元除 100",
            "平台成交与 ERP 净销售分别披露",
            "不能计入排行或自行合计非可加指标",
            "上海业务日期",
        ):
            self.assertIn(phrase, codex_reporting._ANALYSIS)
        # Preserve test_chat_conversation_settings contract: no preset/preference text in default system.
        self.assertNotIn("本对话角色", chat.CHAT_VISUAL_ANALYSIS_SYSTEM + chat.CHAT_CLARIFICATION_SYSTEM)
        self.assertNotIn("表达偏好", chat.CHAT_VISUAL_ANALYSIS_SYSTEM + chat.CHAT_CLARIFICATION_SYSTEM)

    def test_b1_1_extra_instructions_remains_at_system_tail(self):
        reply = {"text": "好的。", "calls": [], "frame": {"role": "assistant", "content": "好的。"}}
        with patch.object(chat.transport, "catalog", return_value=self.entries), \
                patch.object(chat.provider, "turn", return_value=reply) as turn:
            chat.answer(
                {"clientRequestId": "b1-1-extra", "message": "查询数据水位", "extraInstructions": "  回答尽量简短  "},
                self.owner,
                "b1-1-extra",
            )
        system = turn.call_args.args[2]
        self.assertIn("只影响回答形式", system)
        self.assertTrue(system.endswith("回答尽量简短"))

    # --- B1-2: Separate transition prose from final answer & reset SSE ---

    def test_b1_2_streaming_tool_lead_text_resets_and_stays_out_of_final_reply(self):
        events = []

        def fake_turn(model, frames, system, tools, *, on_text=None, **kwargs):
            if len([f for f in frames if f.get("role") == "tool"]) == 0:
                if on_text:
                    on_text("我先帮您查询昨天的数据水位。")
                return {
                    "text": "我先帮您查询昨天的数据水位。",
                    "calls": [{"id": "call-1", "name": "get_data_freshness", "arguments": {}}],
                    "frame": {"role": "assistant", "content": "我先帮您查询昨天的数据水位。"},
                    "usage": {"prompt_tokens": 20, "completion_tokens": 12},
                    "truncated": False,
                }
            if on_text:
                on_text("昨天净销售额为 12.34 万元（来源 ERP，截止 2026-12-27）。")
            return {
                "text": "昨天净销售额为 12.34 万元（来源 ERP，截止 2026-12-27）。",
                "calls": [],
                "frame": {"role": "assistant", "content": "昨天净销售额为 12.34 万元（来源 ERP，截止 2026-12-27）。"},
                "usage": {"prompt_tokens": 35, "completion_tokens": 25},
                "truncated": False,
            }

        with patch.object(chat.transport, "catalog", return_value=self.entries), \
                patch.object(chat.transport, "execute_tool", return_value={"ok": True, "data": {"through": "2026-12-27"}}), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            result = chat.answer(
                {"clientRequestId": "b1-2-sep", "message": "查一下昨天销售"},
                self.owner,
                "b1-2-sep",
                on_event=lambda kind, payload: events.append((kind, payload)),
            )

        self.assertEqual(result["reply"], "昨天净销售额为 12.34 万元（来源 ERP，截止 2026-12-27）。")
        self.assertNotIn("我先帮您查询", result["reply"])
        self.assertEqual(result["execution"]["progressNotes"], ["我先帮您查询昨天的数据水位。"])
        self.assertNotIn("incompleteConclusion", result["execution"])

        reset_events = [payload for kind, payload in events if kind == "reset"]
        self.assertEqual(len(reset_events), 1)
        self.assertEqual(reset_events[0]["ordinal"], 1)
        self.assertEqual(reset_events[0]["phase"], "tool")
        self.assertEqual(reset_events[0]["progressNote"], "我先帮您查询昨天的数据水位。")
        self.assertIn("我先帮您查询", reset_events[0]["stage"])

        # After reset, the final-round delta must NOT prepend "\n\n".
        reset_idx = next(i for i, (k, _) in enumerate(events) if k == "reset")
        post_reset_deltas = [p["content"] for k, p in events[reset_idx + 1:] if k == "delta"]
        self.assertEqual(post_reset_deltas, ["昨天净销售额为 12.34 万元（来源 ERP，截止 2026-12-27）。"])

        # Stage timings recorded including firstTokenMs on streaming turns.
        timings = result["execution"]["stageTimings"]
        self.assertEqual(set(timings), {"admitMs", "contextMs", "providerMs", "firstTokenMs", "toolMs"})
        self.assertIsInstance(timings["firstTokenMs"], int)

    def test_b1_2_final_turn_salvage_sets_incomplete_conclusion_without_duplication(self):
        self.model.max_tool_rounds = 1
        self.model.save(update_fields=["max_tool_rounds"])
        events = []

        def stubborn_turn(model, frames, system, tools, *, on_text=None, **kwargs):
            if on_text:
                on_text("我先查一下水位。")
            return {
                "text": "我先查一下水位。",
                "calls": [{"id": "c1", "name": "get_data_freshness", "arguments": {}}],
                "frame": {"role": "assistant", "content": "我先查一下水位。"},
                "usage": {},
                "truncated": False,
            }

        with patch.object(chat.transport, "catalog", return_value=self.entries), \
                patch.object(chat.provider, "turn", side_effect=stubborn_turn):
            result = chat.answer(
                {"clientRequestId": "b1-2-salvage", "message": "查询"},
                self.owner,
                "b1-2-salvage",
                on_event=lambda kind, payload: events.append((kind, payload)),
            )
        self.assertTrue(result["execution"]["finalTurnCallsIgnored"])
        self.assertTrue(result["execution"]["incompleteConclusion"])
        self.assertEqual(result["reply"].count("我先查一下水位。"), 1)
        self.assertEqual(result["execution"]["progressNotes"], ["我先查一下水位。"])
        # P2-1: final_turn salvage must not emit a jarring reset or "正在查询系统数据" status.
        self.assertFalse(any(kind == "reset" for kind, _ in events))
        self.assertFalse(
            any(kind == "status" and "正在查询系统数据" in str(payload.get("stage", "")) for kind, payload in events)
        )

    # --- B1-4: Long conversation compress, fork, override retention & auto-compress ---

    def _create_long_conversation(self, total_messages: int):
        conv = m.AiConversations.objects.create(
            id="conv-long-b1-4",
            title="长对话测试",
            model_id=self.model.id,
            created_by=self.owner.email,
        )
        m.AiConversationScopes.objects.create(conversation=conv, scope_json=canonical(self.owner.scope))
        m.AiConversationWorkspace.objects.create(conversation=conv, module_key="ai", page_context_json="null")
        created = []
        for idx in range(1, total_messages + 1):
            role = "user" if idx % 2 == 1 else "assistant"
            if idx == 1:
                content = "初始目标：2026-11-01 看甲店销售，不要刷刷仓。"
            elif idx == 215:
                content = "补充改口：把甲店改成乙店，排除赠品订单。"
            elif idx == 220:
                content = "2026-12-01 乙店净销售额 88.50 万元，大毛利率 41.2%。"
            else:
                content = f"第{idx}条消息内容"
            created.append(chat.append(conv.id, role, content))
        return conv, created

    def test_b1_4_compress_scans_beyond_200_and_chains_consecutive_compressions(self):
        conv, _ = self._create_long_conversation(230)
        first = chat.compress_context({"action": "compress", "conversationId": conv.id}, self.owner)
        self.assertEqual(first["compressedCount"], 230)
        summary1 = first["message"]["content"]
        self.assertIn("不要刷刷仓", summary1)
        self.assertIn("把甲店改成乙店", summary1)
        self.assertIn("88.50 万元", summary1)
        self.assertLess(summary1.index("不要刷刷仓"), summary1.index("把甲店改成乙店"))

        # Add follow-up messages and compress a second time; prior overrides & facts must survive.
        chat.append(conv.id, "user", "继续看 2026-12-15，只看京东渠道，先别发日报。")
        chat.append(conv.id, "assistant", "2026-12-15 京东渠道净销售额 32.10 万元，退货率 5.4%。")
        second = chat.compress_context({"action": "compress", "conversationId": conv.id}, self.owner)
        self.assertEqual(second["compressedCount"], 2)
        summary2 = second["message"]["content"]
        self.assertIn("把甲店改成乙店", summary2)
        self.assertIn("只看京东渠道", summary2)
        self.assertIn("88.50 万元", summary2)
        self.assertIn("32.10 万元", summary2)
        self.assertIn("2026-12-15", summary2)

    def test_b1_4_compress_rejects_above_safety_cap_without_writing_reset(self):
        conv, _ = self._create_long_conversation(8)
        with patch.object(chat, "COMPRESS_MAX_MESSAGES", 5):
            with self.assertRaises(AiError) as caught:
                chat.compress_context({"action": "compress", "conversationId": conv.id}, self.owner)
        self.assertEqual(caught.exception.status, 400)
        self.assertFalse(
            m.AiConversationMessages.objects.filter(conversation_id=conv.id, message_kind="context_reset").exists()
        )

    def test_b1_4_fork_at_message_230_includes_230_keeps_head_and_excludes_231(self):
        conv, msgs = self._create_long_conversation(240)
        target_230 = msgs[229]
        forked = chat.fork(
            {"action": "fork", "conversationId": conv.id, "messageId": target_230.id},
            self.owner,
        )
        new_id = forked["item"]["id"]
        copied = list(
            m.AiConversationMessages.objects.filter(conversation_id=new_id).order_by("ordinal")
        )
        # P1-2: earlier messages are summarized into a leading context_reset record + 200 recent rows = 201.
        self.assertEqual(len(copied), 201)
        self.assertEqual(copied[0].message_kind, "context_reset")
        self.assertIn("不要刷刷仓", copied[0].content)
        self.assertEqual(copied[-1].content, target_230.content)
        contents = [row.content for row in copied]
        self.assertIn(msgs[214].content, contents)  # message 215 included
        self.assertNotIn(msgs[230].content, contents)  # message 231 strictly excluded

        # Follow-up turn in the forked branch must still deliver the initial goal via summary_seed
        # with strictly alternating user/assistant roles (never silently dropped by _context()[:200]).
        captured = []

        def fake_turn(model, frames, system, tools, **kwargs):
            captured.append(deepcopy(frames))
            return {"text": "收到，继续分析。", "calls": [], "frame": {"role": "assistant", "content": "收到，继续分析。"}}

        with patch.object(chat.transport, "catalog", return_value=[]), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            chat.answer(
                {
                    "clientRequestId": "b1-4-fork-followup",
                    "conversationId": new_id,
                    "workspaceModule": "ai",
                    "message": "基于初始目标继续拆解",
                },
                self.owner,
                "b1-4-fork-followup",
            )
        sent_frames = captured[0]
        self.assertEqual(sent_frames[0]["role"], "user")
        self.assertEqual(sent_frames[1]["role"], "assistant")
        self.assertEqual(sent_frames[2]["role"], "user")
        self.assertIn("不要刷刷仓", sent_frames[0]["content"])

    def test_b1_4_structured_summary_centered_window_seed_check_and_secondary_fit(self):
        # P1-1: Long clause (>120 chars) with tail override must keep the tail override.
        long_clause = "前面有很多铺垫背景描述内容" * 12 + "，最终请把甲店改成乙店并且排除刷刷仓。"
        summary = chat._build_preserved_context_summary([{"role": "user", "content": long_clause}])
        self.assertIn("把甲店改成乙店", summary)
        self.assertIn("排除刷刷仓", summary)

        # P1-1: Tight budget render omits section 4 turns while preserving latest override & numeric fact.
        acc = chat._SummaryAccumulator()
        acc.feed([
            {"role": "user", "content": f"2026-11-{d:02d} 第{d}轮，只看方案{d}。"} for d in range(1, 15)
        ] + [
            {"role": "user", "content": "2026-12-20 最终改成乙店，不要刷刷仓。"},
            {"role": "assistant", "content": "2026-12-20 乙店净销售额 99.88 万元，大毛利率 45.6%。"},
        ])
        tight = acc.render(max_chars=600)
        self.assertLessEqual(len(tight), 600)
        self.assertNotIn("### 4. 近期问答脉络", tight)
        self.assertIn("最终改成乙店，不要刷刷仓", tight)
        self.assertIn("99.88 万元", tight)

        # P1-1: User casually quoting CONTEXT_SUMMARY_MARKER must NOT trigger system seed detection.
        fake_seed_frames = [
            {"role": "user", "content": f"请解释什么是{chat.CONTEXT_SUMMARY_MARKER}？"},
            {"role": "assistant", "content": "这是系统摘要标记的说明。"},
        ]
        self.assertEqual(chat._is_system_summary_seed_pair(fake_seed_frames), (False, ""))

        # P2-3: Secondary fit_context() keeps system summary seed pinned and excludes synthetic frames from droppedMessages.
        self.model.max_tokens = 1024
        self.model.generation_options_json = canonical({"contextWindowTokens": 8000})
        self.model.save(update_fields=["max_tokens", "generation_options_json"])
        seed_frames = [
            {"role": "user", "content": chat._AUTO_COMPRESS_SEED_PREFIX + "最新约束：只看乙店"},
            {"role": "assistant", "content": chat._AUTO_COMPRESS_SEED_ACK},
            {"role": "user", "content": "旧问题" + ("填充词" * 400)},
            {"role": "assistant", "content": "旧回答" + ("填充词" * 400)},
            {"role": "user", "content": "当前提问"},
            {"role": "assistant", "content": "调用工具"},
            {"role": "tool", "tool_call_id": "c1", "content": "工具返回" + ("结果行" * 500)},
        ]
        fitted, info = chat._fit_context_preserving_seed(self.model, seed_frames, "system", [])
        self.assertEqual(fitted[0]["content"], seed_frames[0]["content"])
        self.assertEqual(fitted[1]["content"], seed_frames[1]["content"])
        self.assertEqual(info["droppedMessages"], 2)  # Only the 2 real old frames, NOT the 2 seed frames.

    def test_b1_4_auto_compress_preserves_early_constraints_when_fit_context_trims(self):
        conv = m.AiConversations.objects.create(
            id="conv-autocompress",
            title="超预算自动压缩",
            model_id=self.model.id,
            created_by=self.owner.email,
        )
        m.AiConversationScopes.objects.create(conversation=conv, scope_json=canonical(self.owner.scope))
        m.AiConversationWorkspace.objects.create(conversation=conv, module_key="ai", page_context_json="null")
        chat.append(conv.id, "user", "2026-11-01 全盘分析，只看乙店，不要刷刷仓。")
        chat.append(conv.id, "assistant", "2026-11-01 乙店净销售额 95.00 万元。" + ("背景数据行。" * 600))
        chat.append(conv.id, "user", "展开明细表")
        chat.append(conv.id, "assistant", "明细表如下：" + ("明细行内容。" * 600))

        # Tight context window that forces fit_context() to drop early turns, while still leaving room for the summary seed.
        self.model.max_tokens = 1024
        self.model.generation_options_json = canonical({"contextWindowTokens": 12000})
        self.model.save(update_fields=["max_tokens", "generation_options_json"])

        captured_frames = []

        def fake_turn(model, frames, system, tools, **kwargs):
            captured_frames.append(deepcopy(frames))
            return {"text": "已按乙店且不含刷刷仓完成总结。", "calls": [], "frame": {"role": "assistant", "content": "已按乙店且不含刷刷仓完成总结。"}}

        with patch.object(chat.transport, "catalog", return_value=[]), \
                patch.object(chat.provider, "turn", side_effect=fake_turn):
            result = chat.answer(
                {
                    "clientRequestId": "b1-4-auto",
                    "conversationId": conv.id,
                    "workspaceModule": "ai",
                    "message": "给我最终结论",
                },
                self.owner,
                "b1-4-auto",
            )

        self.assertGreater(result["execution"]["context"]["droppedMessages"], 0)
        self.assertTrue(result["execution"]["context"].get("autoCompressed"))
        sent_first_text = captured_frames[0][0]["content"]
        self.assertIn("只看乙店", sent_first_text)
        self.assertIn("不要刷刷仓", sent_first_text)
        self.assertIn("95.00 万元", sent_first_text)
        # Auto-compression must NOT write a context_reset row to DB.
        self.assertFalse(
            m.AiConversationMessages.objects.filter(conversation_id=conv.id, message_kind="context_reset").exists()
        )

    # --- B1-5: Structured clarification card extraction & fence stripping ---

    def test_b1_5_clarification_extracted_and_stripped_from_web_reply(self):
        raw_reply = (
            "系统里有两个同名旗舰店，请先确认您要查哪一个平台：\n"
            "```clarify\n"
            '{"question":"请选择目标店铺平台","options":['
            '{"label":"京东 · 志高旗舰店","description":"含京仓与POP","recommended":true},'
            '{"label":"天猫 · 志高旗舰店","description":"淘系直营"}'
            '],"allowFreeform":true}\n'
            "```"
        )
        turn_resp = {"text": raw_reply, "calls": [], "frame": {"role": "assistant", "content": raw_reply}}
        with patch.object(chat.transport, "catalog", return_value=self.entries), \
                patch.object(chat.provider, "turn", return_value=turn_resp):
            result = chat.answer(
                {"clientRequestId": "b1-5-web", "message": "查一下旗舰店昨天卖了多少"},
                self.owner,
                "b1-5-web",
            )
        self.assertEqual(result["reply"], "系统里有两个同名旗舰店，请先确认您要查哪一个平台：")
        self.assertNotIn("```clarify", result["reply"])
        card = result["execution"]["clarification"]
        self.assertEqual(card["question"], "请选择目标店铺平台")
        self.assertEqual(len(card["options"]), 2)
        self.assertTrue(card["options"][0]["recommended"])
        self.assertTrue(card["allowFreeform"])

        # Persisted DB message must also have the fence stripped.
        stored = m.AiConversationMessages.objects.get(pk=result["assistantMessageId"])
        self.assertNotIn("```clarify", stored.content)
        self.assertEqual(json.loads(stored.execution_json)["clarification"], card)

    def test_b1_5_clarification_edge_cases_and_non_web_stripping(self):
        # Fence-only reply falls back to question as reply text.
        only_fence = '```clarify\n{"question":"请选择统计口径","options":[{"label":"净销售"},{"label":"平台GMV"}]}\n```'
        cleaned, card = chat._extract_clarification(only_fence)
        self.assertEqual(cleaned, "请选择统计口径")
        self.assertIsNotNone(card)

        # Invalid JSON or invalid option count still strips fence without leaking raw JSON.
        bad_json = '先说明一下。\n```clarify\n{bad json\n```'
        cleaned_bad, card_bad = chat._extract_clarification(bad_json)
        self.assertEqual(cleaned_bad, "先说明一下。")
        self.assertIsNone(card_bad)

        too_few = '请选择：\n```clarify\n{"question":"Q","options":[{"label":"仅一项"}]}\n```'
        cleaned_few, card_few = chat._extract_clarification(too_few)
        self.assertEqual(cleaned_few, "请选择：")
        self.assertIsNone(card_few)

        # P0-2: Deeply nested JSON must not raise RecursionError; \u0000/control chars must be sanitized.
        deep_nested = "前缀说明。\n```clarify\n" + ("[" * 2000) + ("]" * 2000) + "\n```"
        cleaned_deep, card_deep = chat._extract_clarification(deep_nested)
        self.assertEqual(cleaned_deep, "前缀说明。")
        self.assertIsNone(card_deep)

        with_nul = (
            '```clarify\n{"question":"选\\u0000平台\\u0007",'
            '"options":[{"label":"京\\u0000东","description":"含\\u0000POP"},'
            '{"label":"天\\u0000猫"}]}\n```'
        )
        cleaned_nul, card_nul = chat._extract_clarification(with_nul)
        self.assertNotIn("\x00", cleaned_nul)
        self.assertIsNotNone(card_nul)
        self.assertNotIn("\x00", canonical(card_nul))

        # P1-5: Embedded ``` inside JSON string must not break standalone closing fence matching.
        embedded_bt = (
            '请确认：\n```clarify\n{"question":"选择格式","options":['
            '{"label":"简洁版","description":"不要输出```代码块"},'
            '{"label":"完整版"}]}\n```\n补充说明。'
        )
        cleaned_bt, card_bt = chat._extract_clarification(embedded_bt)
        self.assertEqual(cleaned_bt, "请确认：\n补充说明。")
        self.assertIsNotNone(card_bt)
        self.assertIn("```", card_bt["options"][0]["description"])

        # P1-5: Unclosed fence followed by valid JSON + trailing prose strips ONLY the JSON span.
        unclosed = (
            '```clarify\n{"question":"选哪家店","options":[{"label":"甲店"},{"label":"乙店"}]}\n'
            '后面的正文不能被吞掉。'
        )
        cleaned_unclosed, card_unclosed = chat._extract_clarification(unclosed)
        self.assertEqual(cleaned_unclosed, "后面的正文不能被吞掉。")
        self.assertIsNotNone(card_unclosed)

        # P2-5: Non-web surface (allow_structured=False) strips fence, drops card, and falls back to question.
        cleaned_dt, card_dt = chat._extract_clarification(only_fence, allow_structured=False)
        self.assertEqual(cleaned_dt, "请选择统计口径")
        self.assertIsNone(card_dt)

    # --- B1-6: Pure-text model image rejection error mapping ---

    def test_b1_6_text_model_image_400_and_422_return_friendly_error(self):
        for status_code in (400, 422):
            with self.subTest(status_code=status_code):
                def fail_after_commit(*args, **kwargs):
                    chat.transport.commit_provider_send()
                    raise transport.ProviderHttpError(status_code, b'{"error":"no vision"}')

                client_id = f"b1-6-img-{status_code}"
                with patch.object(chat.transport, "catalog", return_value=[]), \
                        patch.object(chat.provider, "turn", side_effect=fail_after_commit):
                    with self.assertRaises(AiError) as caught:
                        chat.answer(
                            {
                                "clientRequestId": client_id,
                                "message": "看图",
                                "images": [{"name": "a.png", "mimeType": "image/png", "base64": TINY_PNG_B64}],
                            },
                            self.owner,
                            client_id,
                        )
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "ai_chat_not_dispatched")
                self.assertIsInstance(caught.exception.__cause__, AiError)
                self.assertEqual(caught.exception.__cause__.code, "invalid_request")
                self.assertIn("纯文本配置", str(caught.exception))
                receipt = m.AiChatRequestReceipts.objects.get(client_request_id=client_id)
                self.assertEqual(receipt.status, "failed")
                self.assertEqual(receipt.error_code, "ai_chat_not_dispatched")

        # P2-4: Subscription invalid 400 must NOT be misreported as text-model image rejection.
        def fail_subscription(*args, **kwargs):
            chat.transport.commit_provider_send()
            raise transport.ProviderHttpError(400, b'{"error":{"code":"InvalidSubscription"}}')

        with patch.object(chat.transport, "catalog", return_value=[]), \
                patch.object(chat.provider, "turn", side_effect=fail_subscription):
            with self.assertRaises(AiError) as sub_caught:
                chat.answer(
                    {
                        "clientRequestId": "b1-6-sub-400",
                        "message": "看图",
                        "images": [{"name": "a.png", "mimeType": "image/png", "base64": TINY_PNG_B64}],
                    },
                    self.owner,
                    "b1-6-sub-400",
                )
        self.assertNotIn("纯文本配置", str(sub_caught.exception))

    # --- B1-7: Auto thinking level selection & _fit_execution shedding order ---

    def test_b1_7_auto_thinking_level_selection_and_digest_invariance(self):
        model = leveled_model("reasoning_effort")
        model.generation_options_json = canonical({"reasoningFormat": "reasoning_effort", "reasoningEffort": "high"})
        model.save(update_fields=["generation_options_json"])

        # Pure rewrite -> lowest of (off, minimal, low) => off
        level, reason = chat._auto_select_thinking_level(model, "帮我把这段回复润色一下，改温和一点")
        self.assertEqual((level, reason), ("off", "rewrite_or_chat"))

        # Explicit brief/single-value -> first of (low, minimal) => low
        level, reason = chat._auto_select_thinking_level(model, "一句话告诉我昨天卖了多少钱")
        self.assertEqual((level, reason), ("low", "brief_single_value"))

        # Complex analysis keyword blocks auto-downgrade
        self.assertEqual(chat._auto_select_thinking_level(model, "为什么昨天销售额下降了？一句话说清"), ("", ""))
        # Non-explicit short prompts keep static default (compat with existing test_chat_conversation_settings)
        self.assertEqual(chat._auto_select_thinking_level(model, "查询数据水位"), ("", ""))
        self.assertEqual(chat._auto_select_thinking_level(model, "算一下"), ("", ""))
        # P1-4: Unit/decimal format hints alone must NOT falsely downgrade multi-store analysis
        self.assertEqual(chat._auto_select_thinking_level(model, "统计各店昨日销售额和毛利，用元显示，保留两位小数"), ("", ""))
        # P1-4: Mentioned skills or review/report presets block auto-downgrade
        self.assertEqual(
            chat._auto_select_thinking_level(model, "一句话告诉我昨天卖了多少钱", mentioned_skill_ids=["shop-diagnosis"]),
            ("", ""),
        )
        self.assertEqual(
            chat._auto_select_thinking_level(model, "一句话告诉我昨天卖了多少钱", prompt_preset="review"),
            ("", ""),
        )
        self.assertEqual(
            chat._auto_select_thinking_level(model, "帮我润色一下", prompt_preset="report"),
            ("", ""),
        )
        # Attachments or long prompts block auto-downgrade
        self.assertEqual(chat._auto_select_thinking_level(model, "润色一下", has_images=True), ("", ""))
        self.assertEqual(chat._auto_select_thinking_level(model, "润色一下", has_documents=True), ("", ""))
        self.assertEqual(chat._auto_select_thinking_level(model, "润色一下：" + "字" * 165), ("", ""))

        # Never upgrades a model whose static default is already minimal up to low
        minimal_model = m.AiModels.objects.create(
            id="thinking-minimal-model",
            name="thinking-minimal",
            protocol="openai_compatible",
            model_type="text",
            model_name="fixture",
            base_url="https://api.openai.com/v1",
            api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture",
            status="enabled",
            generation_options_json=canonical(
                {"reasoningFormat": "reasoning_effort", "reasoningEffort": "minimal"}
            ),
        )
        self.assertEqual(chat._auto_select_thinking_level(minimal_model, "一句话告诉我昨天卖了多少钱"), ("", ""))

        # P1-4: brief_single_value must NEVER fall back to "off" when only "off" is supported.
        off_only_model = m.AiModels.objects.create(
            id="thinking-off-only",
            name="off-only",
            protocol="openai_compatible",
            model_type="text",
            model_name="fixture",
            base_url="https://api.openai.com/v1",
            api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture",
            status="enabled",
            generation_options_json=canonical({"reasoningFormat": "default"}),
        )
        self.assertEqual(chat._auto_select_thinking_level(off_only_model, "一句话告诉我昨天卖了多少钱"), ("", ""))

        # P1-4: anthropic + reasoningFormat="default" skips auto-selection.
        anth_default = m.AiModels.objects.create(
            id="thinking-anth-default",
            name="anth-default",
            protocol="anthropic",
            model_type="text",
            model_name="claude-fixture",
            base_url="https://api.anthropic.com",
            api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture",
            status="enabled",
            generation_options_json=canonical({"reasoningFormat": "default"}),
        )
        self.assertEqual(chat._auto_select_thinking_level(anth_default, "帮我润色这段话"), ("", ""))

        # P1-4: anthropic_budget must never upgrade 1024 -> 2048, while 8192 downgrades to low (2048).
        anth_small_budget = m.AiModels.objects.create(
            id="thinking-anth-budget-1024",
            name="anth-budget-small",
            protocol="anthropic",
            model_type="text",
            model_name="claude-fixture",
            base_url="https://api.anthropic.com",
            api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture",
            status="enabled",
            max_tokens=4096,
            generation_options_json=canonical(
                {"reasoningFormat": "anthropic_budget", "temperatureMode": "default", "thinkingBudgetTokens": 1024}
            ),
        )
        self.assertEqual(chat._auto_select_thinking_level(anth_small_budget, "一句话告诉我昨天卖了多少钱"), ("", ""))

        anth_large_budget = m.AiModels.objects.create(
            id="thinking-anth-budget-8192",
            name="anth-budget-large",
            protocol="anthropic",
            model_type="text",
            model_name="claude-fixture",
            base_url="https://api.anthropic.com",
            api_key_encrypted="encrypted-fixture",
            api_key_suffix="ture",
            status="enabled",
            max_tokens=16384,
            generation_options_json=canonical(
                {"reasoningFormat": "anthropic_budget", "temperatureMode": "default", "thinkingBudgetTokens": 8192}
            ),
        )
        self.assertEqual(
            chat._auto_select_thinking_level(anth_large_budget, "一句话告诉我昨天卖了多少钱"),
            ("low", "brief_single_value"),
        )

        # End-to-end answer() applies auto level, marks autoThinkingSelected=True, and leaves request_digest untouched
        ok_reply = {"text": "润色后的回复。", "calls": [], "frame": {"role": "assistant", "content": "润色后的回复。"}}
        prompt_text = "帮我润色这段话，改温和一点"
        with patch.object(chat.transport, "catalog", return_value=self.entries), \
                patch.object(chat.provider, "turn", return_value=ok_reply) as turn:
            result = chat.answer(
                {"clientRequestId": "b1-7-auto", "modelId": model.id, "message": prompt_text},
                self.owner,
                "b1-7-auto",
            )
        sent_model = turn.call_args.args[0]
        self.assertEqual(sent_model.reasoning_mode, "disabled")
        conv_settings = result["execution"]["conversationSettings"]
        self.assertEqual(conv_settings["thinkingLevel"], None)
        self.assertEqual(conv_settings["effectiveThinkingLevel"], "off")
        self.assertTrue(conv_settings["autoThinkingSelected"])

        receipt = m.AiChatRequestReceipts.objects.get(client_request_id="b1-7-auto")
        expected_digest = digest(
            json.dumps([None, model.id, prompt_text, None], ensure_ascii=False, separators=(",", ":"))
        )
        self.assertEqual(receipt.request_digest, expected_digest)

    def test_b1_7_fit_execution_sheds_optional_fields_in_order_under_16kb(self):
        # P1-3: With 14 CJK guidance rules + clarification + stageTimings (>16 KiB),
        # Tier 2 strips unread guidance.rules[*].source first so clarification & all 14 rule names survive!
        cjk_rules = [
            {"id": f"rule-{i:03d}".ljust(160, "x"), "name": "甲" * 80, "source": "乙" * 240}
            for i in range(14)
        ]
        with_14_rules = {
            "providerCalls": 1,
            "toolCalls": 0,
            "guidance": {"version": 1, "digest": "a" * 64, "rules": cjk_rules},
            "stageTimings": {"admitMs": 10, "contextMs": 5, "providerMs": 100, "firstTokenMs": 50, "toolMs": 0},
            "clarification": {
                "question": "请选择平台",
                "options": [{"label": "京东"}, {"label": "天猫"}],
                "allowFreeform": True,
            },
        }
        encoded_14, fitted_14 = chat._fit_execution(with_14_rules)
        self.assertLessEqual(len(encoded_14.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertTrue(fitted_14["guidance"]["ruleSourcesOmitted"])
        self.assertEqual(len(fitted_14["guidance"]["rules"]), 14)
        self.assertIn("clarification", fitted_14)
        self.assertIn("stageTimings", fitted_14)

        # Just over 16384 bytes (no rule sources left): stageTimings is shed first while progressNotes & clarification survive.
        near_limit = {
            "providerCalls": 1,
            "toolCalls": 1,
            "guidance": {"version": 1, "digest": "a" * 64, "rules": []},
            "stageTimings": {"admitMs": 10, "contextMs": 5, "providerMs": 100, "firstTokenMs": 50, "toolMs": 20},
            "progressNotes": ["查询进展说明"],
            "clarification": {
                "question": "请选择平台",
                "options": [{"label": "京东"}, {"label": "天猫"}],
                "allowFreeform": True,
            },
            "promotionEvidence": {"blob": ""},
        }
        overhead = len(canonical(near_limit).encode("utf-8"))
        near_limit["promotionEvidence"]["blob"] = "z" * (chat.EXECUTION_MAX_BYTES - overhead + 40)
        encoded_near, fitted_near = chat._fit_execution(near_limit)
        self.assertLessEqual(len(encoded_near.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertNotIn("stageTimings", fitted_near)
        self.assertIn("progressNotes", fitted_near)
        self.assertIn("clarification", fitted_near)

        # Heavily over 16384 bytes: sheds stageTimings -> progressNotes -> toolSteps -> agentHandoff -> skillPackages -> clarification.
        base = {
            "providerCalls": 1,
            "toolCalls": 1,
            "guidance": {"version": 1, "digest": "a" * 64, "rules": []},
            "stageTimings": {"admitMs": 10, "contextMs": 5, "providerMs": 100, "firstTokenMs": 50, "toolMs": 20},
            "progressNotes": ["进展" * 100],
            "toolSteps": [{"name": "t", "title": "T", "status": "succeeded", "ok": True, "summary": "x" * 120}] * 6,
            "agentHandoff": {"task": "任务" * 200, "reason": "原因" * 200},
            "skillPackages": {"matched": ["pkg"] * 20},
            "clarification": {
                "question": "请选择平台",
                "options": [{"label": "京东"}, {"label": "天猫"}],
                "allowFreeform": True,
            },
            "promotionEvidence": {"blob": "z" * 16050},
        }
        encoded, fitted = chat._fit_execution(base)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertNotIn("stageTimings", fitted)
        self.assertNotIn("progressNotes", fitted)
        self.assertNotIn("toolSteps", fitted)
        self.assertNotIn("agentHandoff", fitted)
        self.assertNotIn("skillPackages", fitted)
        self.assertIn("clarification", fitted)
        self.assertIn("promotionEvidence", fitted)

        # Extreme pressure: clarification also yields before exceeding 16384 bytes.
        extreme = {**base, "promotionEvidence": {"blob": "z" * 16200}}
        encoded_ext, fitted_ext = chat._fit_execution(extreme)
        self.assertLessEqual(len(encoded_ext.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertNotIn("clarification", fitted_ext)
