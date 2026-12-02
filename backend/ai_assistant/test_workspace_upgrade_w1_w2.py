"""Wave 1 + Wave 2 AI workspace upgrade backend tests (no schema migration)."""
import json
import threading
import time
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import chat, memory, models as m, pi_service, pi_workspace, provider
from .model_capabilities import usage_numbers
from .pi_native import thinking_levels_for_model
from .policy import AiError
from .provider_stream import ProviderStream
from . import tests as fixtures


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class AiWorkspaceUpgradeW1W2Tests(TestCase):
    user = fixtures.AiDomainTests.user

    def setUp(self):
        fixtures.AiDomainTests.setUp(self)

    def test_memory_recall_matches_natural_language_and_always_includes_preferences_in_chat(self):
        memory.save(
            {"confirmed": True, "kind": "preference", "key": "金额单位偏好", "content": "所有经营复盘金额默认换算为万元保留两位小数"},
            self.owner,
            "mem-pref",
        )
        memory.save(
            {"confirmed": True, "kind": "glossary", "key": "刷刷仓定义", "content": "刷刷仓属于排除仓，不计入正式可用库存健康分布"},
            self.owner,
            "mem-gloss",
        )
        # 无关词汇在默认工具检索模式下仍返回 0（保持既有严格契约）
        self.assertEqual(memory.recall("无关查询词", self.owner)["returned"], 0)
        # 自然语言句子包含关键词“刷刷仓”应命中对应术语记忆
        hit = memory.recall("查看当前库存健康分布，注意刷刷仓怎么算", self.owner)
        self.assertGreaterEqual(hit["returned"], 1)
        self.assertIn("刷刷仓定义", [item["key"] for item in hit["items"]])
        # 网页对话上下文开启 include_preferences=True 后，即使问题未提及“万元”也会附带个人偏好
        chat_hit = memory.recall("帮我复盘上个月各店铺销售额和毛利表现", self.owner, include_preferences=True)
        self.assertIn("金额单位偏好", [item["key"] for item in chat_hit["items"]])

    def test_web_conversation_listing_excludes_dingtalk_by_default_and_supports_search_and_rename(self):
        web_conv = m.AiConversations.objects.create(
            id="ai-conv-web-1", title="月度毛利复盘", created_by=self.owner.email, model_id=self.model.id
        )
        m.AiConversationScopes.objects.create(conversation_id=web_conv.id, scope_json=json.dumps(self.owner.scope, ensure_ascii=False))
        chat.append(web_conv.id, "user", "帮我对比切肉机和切片机的净销售额")
        dt_conv = m.AiConversations.objects.create(
            id="ai-conv-dt-1", title="志高助手 · 定时任务", created_by=self.owner.email, model_id=self.model.id
        )
        m.AiConversationScopes.objects.create(conversation_id=dt_conv.id, scope_json=json.dumps(self.owner.scope, ensure_ascii=False))
        m.AiDingTalkSession.objects.create(
            id="dt-sess-1",
            config_digest="cfg-digest-1",
            corp_id="corp",
            robot_code="bot",
            sender_id="staff",
            conversation_type="2",
            external_conversation_id="cid-1",
            owner_email=self.owner.email,
            conversation=dt_conv,
        )
        # 默认网页列表不包含钉钉/定时会话
        listed = chat.listing({"page": "1", "pageSize": "10"}, self.owner)
        ids = [item["id"] for item in listed["items"]]
        self.assertIn(web_conv.id, ids)
        self.assertNotIn(dt_conv.id, ids)
        # 显式 includeDingtalk=1 可查阅审计
        with_dt = chat.listing({"page": "1", "pageSize": "10", "includeDingtalk": "1"}, self.owner)
        self.assertIn(dt_conv.id, [item["id"] for item in with_dt["items"]])
        # 服务端 q 搜索命中历史消息正文
        searched = chat.listing({"q": "切肉机"}, self.owner)
        self.assertEqual([item["id"] for item in searched["items"]], [web_conv.id])
        # 重命名个人会话成功，重命名钉钉会话被 409 拒绝
        renamed = chat.rename({"action": "rename", "conversationId": web_conv.id, "title": "11月毛利复盘汇总"}, self.owner)
        self.assertEqual(renamed["item"]["title"], "11月毛利复盘汇总")
        with self.assertRaises(AiError) as caught:
            chat.rename({"action": "rename", "conversationId": dt_conv.id, "title": "非法改名"}, self.owner)
        self.assertEqual(caught.exception.status, 409)

    def test_pi_session_rename_and_search(self):
        created = pi_service.create_session({"clientRequestId": "pi-create-rename-1"}, self.owner)
        sid = created["session"]["id"]
        renamed = pi_service.rename_session(sid, {"title": "京东四店库存分析"}, self.owner)
        self.assertEqual(renamed["session"]["title"], "京东四店库存分析")
        found = pi_service.listing({"q": "库存分析"}, self.owner)
        self.assertEqual([item["id"] for item in found["items"]], [sid])

    def test_anthropic_budget_thinking_levels_and_prompt_cache_control(self):
        self.model.protocol = "anthropic"
        self.model.max_tokens = 20000
        self.model.generation_options_json = json.dumps({
            "contextWindowTokens": 128000,
            "taskTimeoutMs": 260000,
            "outputTokenParameter": "max_tokens",
            "temperatureMode": "default",
            "reasoningFormat": "anthropic_budget",
            "reasoningEffort": "default",
            "thinkingBudgetTokens": 4096,
            "includeStreamUsage": False,
            "systemPrompt": "",
            "structuredOutputSupport": "none",
        })
        self.model.save()
        levels = thinking_levels_for_model(self.model)
        self.assertIn("low", levels)
        self.assertIn("high", levels)
        self.assertNotIn("max", levels)  # 32768 >= 20000 不越界
        eff = pi_workspace.effective_model(self.model, "high")
        self.assertEqual(json.loads(eff.generation_options_json)["thinkingBudgetTokens"], 16384)

        # Prompt Caching 注入验证
        captured_body = {}
        def fake_json(url, body, headers, **kwargs):
            captured_body.update(body)
            return {"id": "msg_1", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 10}}

        with patch.object(provider, "decrypt", return_value="fixture-key"), \
                patch.object(provider, "bounded_json", side_effect=fake_json):
            res = provider.turn(self.model, [{"role": "user", "content": "hi"}], "长系统提示" * 200, fixtures.CATALOG)
        self.assertIsInstance(captured_body["system"], list)
        self.assertEqual(captured_body["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(captured_body["tools"][-1]["cache_control"], {"type": "ephemeral"})
        parsed = usage_numbers(res["usage"])
        self.assertEqual(parsed["cachedInputTokens"], 80)
        self.assertEqual(parsed["cacheWriteTokens"], 10)

    def test_provider_stream_thinking_callback_never_leaks_reasoning_text(self):
        notified = []
        texts = []
        stream = ProviderStream("openai_compatible", texts.append, on_thinking=lambda: notified.append("thinking"))
        for chunk in (
            b'data: {"id":"1","choices":[{"index":0,"delta":{"reasoning_content":"secret1"},"finish_reason":null}]}\r\n\r\n',
            b'data: {"id":"1","choices":[{"index":0,"delta":{"reasoning_content":"secret2"},"finish_reason":null}]}\r\n\r\n',
            'data: {"id":"1","choices":[{"index":0,"delta":{"content":"公开结论"},"finish_reason":null}]}\r\n\r\n'.encode("utf-8"),
            b'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\r\n\r\n',
            b'data: [DONE]\r\n\r\n',
        ):
            stream.feed(chunk)
        stream.finish()
        self.assertEqual(notified, ["thinking"])
        self.assertEqual(texts, ["公开结论"])

    def test_parallel_readonly_tools_and_interleaved_stream_preserve_text_and_steps(self):
        catalog = [
            *fixtures.CATALOG,
            {
                **fixtures.CATALOG[0],
                "name": "get_sales_summary",
                "title": "销售经营概览",
            },
        ]
        turns = [
            {
                "text": "我先同步核对数据水位与销售经营概览。",
                "calls": [
                    {"id": "c1", "name": "get_data_freshness", "arguments": {}},
                    {"id": "c2", "name": "get_sales_summary", "arguments": {"startDate": "2026-11-01", "endDate": "2026-11-30"}},
                ],
                "frame": {"role": "assistant", "content": "我先同步核对数据水位与销售经营概览。", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_data_freshness", "arguments": "{}"}},
                    {"id": "c2", "type": "function", "function": {"name": "get_sales_summary", "arguments": '{"startDate":"2026-11-01","endDate":"2026-11-30"}'}},
                ]},
                "usage": {"prompt_tokens": 500, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 320}},
            },
            {
                "text": "最终结论：11月销售正常。",
                "calls": [],
                "frame": {"role": "assistant", "content": "最终结论：11月销售正常。"},
                "usage": {"prompt_tokens": 620, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 450}},
            },
        ]
        turn_index = {"i": 0}
        def fake_turn(model, frames, system, tools, **kwargs):
            idx = turn_index["i"]
            turn_index["i"] += 1
            res = turns[idx]
            if kwargs.get("on_text"):
                kwargs["on_text"](res["text"])
            return res

        active_threads = []
        barrier = threading.Barrier(2, timeout=2)
        def fake_execute(name, arguments, principal, **kwargs):
            active_threads.append(threading.get_ident())
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return {"ok": True, "data": {"returned": 2, "rows": [{"k": 1}, {"k": 2}]}}

        events = []
        with patch.object(chat.transport, "catalog", return_value=catalog), \
                patch.object(chat.provider, "turn", side_effect=fake_turn), \
                patch.object(chat.transport, "execute_tool", side_effect=fake_execute):
            res = chat.answer(
                {"clientRequestId": "parallel-interleaved-1", "message": "查一下11月销售"},
                self.owner,
                "parallel-interleaved-1",
                on_event=lambda kind, value: events.append((kind, value)),
            )

        # 确认两个工具真正在不同工作线程并发跑过
        self.assertEqual(len(set(active_threads)), 2)
        # 确认未发 reset 清空过渡文字，且保留两段文本
        self.assertFalse(any(kind == "reset" for kind, _ in events))
        self.assertIn("我先同步核对数据水位与销售经营概览。", res["reply"])
        self.assertIn("最终结论：11月销售正常。", res["reply"])
        # 确认 toolSteps 与 cachedInputTokens 已记录
        self.assertEqual(res["execution"]["cachedInputTokens"], 770)
        steps = res["execution"]["toolSteps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[1]["name"], "get_sales_summary")
        self.assertIn("2026-11-01~2026-11-30", steps[1]["summary"])
        self.assertEqual(steps[1]["rowCount"], 2)
