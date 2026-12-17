"""Unit & security tests for executive DingTalk Markdown formatting and PNG chart cards."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from . import dingtalk_format as fmt, dingtalk_transport as platform, transport
from .policy import AiError
from .test_dingtalk_transport import endpoint_replies

SAMPLE_SALES_REPLY = """**昨天 (2026-12-16) ERP 净销售额 44.20 万元**（含退款冲减后）。

**核心数据**（数据源：销售单明细账，截止 2026-12-16，已排除刷刷仓；金额由分换算为元）
- 正向销售金额 486,549.06 元，退款 44,543.51 元（绝对值），净销售额 **442,005.55 元**
- 剔除配件后的净销售额 419,618.10 元
- 订单数 709 单，净销量 493 件
- 件均价 851.15 元（净销售额÷净数量）
- 大毛利率 47.60%（（分摊后金额 442,005.55 - 货品成本 231,605.47）÷ 分摊后金额），订单毛利 210,400.08 元（导入毛利字段合计，非净利润）

**对比**
- 较前一日（12-15，447,423.63 元）减少 5,418.08 元，下降 1.2%
- 较去年同日（2025-12-16，367,031.09 元）增加 74,974.46 元，同比增长 20.4%

**平台分布**
| 平台 | 净销售额（元） | 占比 | 退款额（元） | 大毛利率 |
|---|---|---|---|---|
| 天猫 | 197,679.12 | 44.7% | 9,671.00 | 48.69% |
| 京东 | 144,563.29 | 32.7% | 13,407.09 | 48.39% |
| 拼多多 | 86,739.36 | 19.6% | 21,465.42 | 44.62% |
| 1688 | 8,319.78 | 1.9% | 0 | 40.55% |
| 抖音 | 3,950.00 | 0.9% | 0 | 45.75% |
| 淘宝 | 754.00 | 0.2% | 0 | 42.31% |

单店最高为天猫-志高亿用专卖店 69,795.85 元、京东-志高商用厨电自营旗舰店 69,086.00 元。需要看品类或店铺下钻可以继续问。"""


class DingTalkExecutiveFormatTests(SimpleTestCase):
    config = {
        "profile": "corp:operator",
        "corpId": "corp",
        "unifiedAppId": "app",
        "robotCode": "bot",
        "robotName": "志高助手",
        "groups": [{"id": "group", "name": "测试群聊"}],
    }

    def test_sales_report_transforms_into_executive_markdown_and_chart_spec(self):
        out = fmt.format_executive_markdown(SAMPLE_SALES_REPLY)
        md = out["markdown"]
        # Zero raw pipe tables remain
        self.assertNotIn("|---|", md)
        # Executive heading with Option A forest brand color and chart icon
        self.assertIn('### <font color="#1B4332">📊', md)
        # Section dividers and icons (including auto-prepended 文字总结 in Markdown text)
        self.assertIn('#### <font color="#2D6A4F">📝 核心总结</font>', md)
        self.assertIn('#### <font color="#2D6A4F">📌 核心数据</font>', md)
        self.assertIn('#### <font color="#2D6A4F">📈 对比</font>', md)
        self.assertIn('#### <font color="#2D6A4F">🏆 平台分布</font>', md)
        # Semantic colors (Chinese financial red-up #C43424, green-down #0A7B58, brand emerald KPI #147363)
        self.assertIn('color="#C43424"', md)
        self.assertIn('color="#0A7B58"', md)
        self.assertIn('color="#147363"', md)
        # Chart data automatically extracted from table with rich 4-KPI strip (净销售额/大毛利额/退货率/大毛利率)
        self.assertTrue(out["hasChart"])
        self.assertEqual(len(out["analysis"]["chart"]["points"]), 6)
        self.assertEqual(out["analysis"]["chart"]["points"][0]["label"], "天猫")
        metric_labels = [m["label"] for m in out["analysis"]["metrics"]]
        self.assertEqual(metric_labels, ["净销售额", "大毛利额", "退货率（金额）", "大毛利率"])
        self.assertIn("同比 +20.4%", out["analysis"]["metrics"][0]["yoy"])
        self.assertIn("环比 -1.2%", out["analysis"]["metrics"][0]["mom"])
        self.assertGreaterEqual(len(out["analysis"]["summary"]), 2)
        html_doc, _ = fmt.build_executive_card_html(out["title"], out["analysis"])
        self.assertIn("核心结论总结", html_doc)
        # Concise Markdown (sent above the chart PNG) stays short, clean, and self-contained
        concise = out["conciseMarkdown"]
        self.assertIn('#### <font color="#2D6A4F">📝 核心总结</font>', concise)
        self.assertIn("见下方快报图", concise)
        self.assertNotIn("🏆 平台分布", concise)  # Detailed breakdown stays in the chart card
        self.assertLess(len(concise), len(md))
        # Real PNG card renders cleanly when Chrome is installed
        png = fmt.render_executive_chart_png(out["title"], out["analysis"])
        if png is not None:
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png), 5000)

    def test_text_only_briefing_skips_chart_and_applies_typography_and_color(self):
        reply = (
            "本周待办与日程安排\n\n"
            "**核心事项**\n"
            "- 明天 15:00 与供应链复盘广东仓备货计划，预计成本下降 3.5%\n"
            "- 周五前确认新品主图定稿，目标转化率提升 8.0%\n\n"
            "数据源：钉钉日历与待办 · 截止 2026-12-17"
        )
        out = fmt.format_executive_markdown(reply)
        self.assertFalse(out["hasChart"])
        self.assertIsNone(out["analysis"])
        self.assertIn('### <font color="#1B4332">📋', out["markdown"])
        self.assertIn('color="#0A7B58"', out["markdown"])
        self.assertIn('color="#C43424"', out["markdown"])
        self.assertIn('color="#667C75"', out["markdown"])

    def test_analysis_fence_is_stripped_and_used_for_trend_chart(self):
        reply = (
            "### 近3日销售趋势回升\n\n"
            "近 3 日净销售额持续回升，同比增长 12.5%。\n"
            "```analysis\n"
            '{"metrics":[{"label":"3日合计","value":"128.5","unit":"万元","change":"同比 +12.5%"}],'
            '"chart":{"type":"trend","title":"近3日净销售额趋势","unit":"万元",'
            '"points":[{"label":"12-14","value":39.2,"previous":35.0},{"label":"12-15","value":44.7,"previous":38.5},{"label":"12-16","value":44.6,"previous":36.7}]},'
            '"source":"销售单明细账","asOf":"2026-12-16"}\n'
            "```"
        )
        out = fmt.format_executive_markdown(reply)
        self.assertNotIn("```analysis", out["markdown"])
        self.assertNotIn('"points"', out["markdown"])
        self.assertTrue(out["hasChart"])
        self.assertEqual(out["analysis"]["chart"]["type"], "trend")
        html_doc, height = fmt.build_executive_card_html(out["title"], out["analysis"])
        self.assertIn("<svg", html_doc)
        self.assertGreaterEqual(height, 360)

    def test_decimal_ratio_and_missing_label_llm_analysis_is_auto_fixed_and_uncropped(self):
        """Regression for live DingTalk screenshot: LLM emitted decimal ratios (0.0915, 0.476, 0.2043) and `name` instead of `label`."""
        llm_reply = (
            "### 昨日（2026-12-16）净销售 44.20 万元，环比微降 1.2%，同比增 20.4%，大毛利率 47.60% 为近期高位\n\n"
            "数据源：销售单明细账（已排除刷刷仓），截止 2026-12-16。\n"
            "```analysis\n"
            + json.dumps(
                {
                    "metrics": [
                        {"label": "净销售额", "value": 442005.55, "unit": "元", "yoy": 0.2043, "mom": -0.0121},
                        {"label": "大毛利额", "value": 210400.08, "unit": "元", "yoy": 0.2145, "mom": -0.0016},
                        {"label": "退款率", "value": 0.0915, "unit": "%", "yoy": -0.044, "mom": 0.0041},
                        {"label": "大毛利率", "value": 0.476, "unit": "%", "yoy": 0.004, "mom": 0.005},
                    ],
                    "summary": [
                        "12月16日净销售 44.20 万元，环比微降 1.2%，但同比增长 20.4%，规模仍处高位。",
                        "大毛利率 47.60%，同比提升 0.40pp，毛利额 21.04 万元，收入结构向好。",
                        "拼多多净额增 63.9% 但退款率 19.8% 偏高；京东商用厨电旗舰店同比 −78.6%，需单独核查原因。",
                    ],
                    "chart": {
                        "type": "rank",
                        "title": "2026-12-16 各平台净销售额",
                        "unit": "元",
                        "points": [
                            {"name": "天猫", "value": 197679.12, "share": 0.447},
                            {"name": "京东", "value": 144563.29, "share": 0.327},
                            {"name": "拼多多", "value": 86739.36, "share": 0.196},
                            {"name": "1688", "value": 8319.78, "share": 0.019},
                            {"name": "抖音", "value": 3950.0, "share": 0.009},
                            {"name": "淘宝", "value": 754.0, "share": 0.002},
                        ],
                    },
                    "table": {
                        "headers": ["平台", "净销售额(元)", "占比", "退款额(元)", "大毛利率"],
                        "rows": [
                            ["天猫", "197,679.12", "44.7%", "9,671.00", "48.69%"],
                            ["京东", "144,563.29", "32.7%", "13,407.09", "48.39%"],
                            ["拼多多", "86,739.36", "19.6%", "21,465.42", "44.62%"],
                            ["1688", "8,319.78", "1.9%", "0", "40.55%"],
                            ["抖音", "3,950.00", "0.9%", "0", "45.75%"],
                            ["淘宝", "754.00", "0.2%", "0", "42.31%"],
                        ],
                    },
                    "source": "运营管理系统",
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        out = fmt.format_executive_markdown(llm_reply)
        html_doc, _ = fmt.build_executive_card_html(out["title"], out["analysis"])
        # Rate decimals auto-fixed to percentage values (NEVER 0.0915% or 0.476%)
        self.assertIn("9.15", html_doc)
        self.assertIn("47.60", html_doc)
        self.assertNotIn("0.0915", html_doc)
        self.assertNotIn("0.476", html_doc)
        # Large yuan amounts normalized to 万元
        self.assertIn("44.20", html_doc)
        self.assertIn("21.04", html_doc)
        # Bare decimal deltas auto-converted to signed % / pp with Option A ↑ / ↓ styling
        self.assertIn("<em>同比</em><b>↑ +20.4%</b>", html_doc)
        self.assertIn("<em>环比</em><b>↓ -1.2%</b>", html_doc)
        self.assertIn("<em>同比</em><b>↑ +0.40pp</b>", html_doc)
        self.assertIn("<em>同比</em><b>↓ -4.40pp</b>", html_doc)
        # Missing `label` recovered from `name` and decimal `share` formatted as %
        self.assertIn(">天猫<", html_doc)
        self.assertIn("(44.7%)", html_doc)
        # Concise Markdown colors 微降 / 同比 −78.6% / 增 63.9%
        self.assertIn('color="#0A7B58"', out["conciseMarkdown"])
        self.assertIn('color="#C43424"', out["conciseMarkdown"])
        # Real PNG renders with full footer & auto-crop (never clipped)
        png = fmt.render_executive_chart_png(out["title"], out["analysis"])
        if png is not None:
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png), 5000)

    def test_kpi_only_sales_reply_and_bullet_breakdown_still_render_hd_executive_card(self):
        """Regression for 23:31 screenshot: even when model omits ```analysis and pipe table, KPI-only & bullet replies still render HD card."""
        kpi_only_reply = (
            "### 昨天（2026-12-16）净销售额 44.20 万元（442,005.55 元）\n\n"
            "**核心数据**\n"
            "- 净销售额：442,005.55 元（正向销售 486,549.06 元，退款金额 44,543.51 元）\n"
            "- 订单数：709 单；净销量：493 件\n"
            "- 件均价：851.15 元\n"
            "- 大毛利额：210,400.08 元；大毛利率：47.60%\n"
            "- 退款率：9.15%\n"
            "- 较前一日销售额减少 5,418.08 元（-1.2%），较去年同日增长 20.4%。\n\n"
            "数据源：ERP 销售明细账汇总 · 截止 2026-12-16"
        )
        out = fmt.format_executive_markdown(kpi_only_reply)
        self.assertTrue(out["hasChart"])
        self.assertEqual([m["label"] for m in out["analysis"]["metrics"]], ["净销售额", "大毛利额", "退款率", "大毛利率"])
        self.assertEqual(out["analysis"]["metrics"][0]["yoy"], "同比 +20.4%")
        self.assertEqual(out["analysis"]["metrics"][0]["mom"], "环比 -1.2%")

        bullet_reply = (
            kpi_only_reply
            + "\n\n**平台分布**\n"
            "- **天猫**：197,679.12 元（占比 44.7%）\n"
            "- **京东**：144,563.29 元（占比 32.7%）\n"
            "- **拼多多**：86,739.36 元（占比 19.6%）\n"
        )
        out2 = fmt.format_executive_markdown(bullet_reply)
        self.assertTrue(out2["hasChart"])
        self.assertIn("chart", out2["analysis"])
        self.assertEqual(len(out2["analysis"]["chart"]["points"]), 3)
        self.assertEqual(out2["analysis"]["chart"]["points"][0]["label"], "天猫")
        self.assertIn("table", out2["analysis"])

    def test_security_blocks_model_html_and_external_images(self):
        evil = "销售总结\n![img](https://evil.invalid/x.png) [点我](https://evil.invalid) @all <script>alert(1)</script>"
        out = fmt.format_executive_markdown(evil)
        self.assertNotIn("<script>", out["markdown"])
        self.assertIn("＜script＞", out["markdown"])
        self.assertNotIn("https://evil.invalid", out["markdown"])
        self.assertNotIn("@all", out["markdown"])
        self.assertIn("＠all", out["markdown"])

        session = SimpleNamespace(sender_id="staff", conversation_type="1", external_conversation_id="dm")
        with self.assertRaises(AiError) as err:
            platform.send_markdown(lambda: self.config, session, "标题", "正文 ![x](https://evil.invalid/a.png)")
        self.assertEqual(err.exception.status, 403)

    def test_send_markdown_supports_text_only_and_embedded_chart_png(self):
        session = SimpleNamespace(sender_id="boss", conversation_type="1", external_conversation_id="dm")
        # 1. Text-only sampleMarkdown (2 calls: token + send)
        replies_text = [{"accessToken": "tok"}, {"processQueryKey": "rk-1"}]
        with patch.object(platform, "guard"), \
                patch.object(platform, "credentials", return_value=("k", "s")), \
                patch.object(platform, "robot"), \
                patch.object(platform, "media_addresses", return_value=[]), \
                patch.object(transport, "_bounded_json", side_effect=endpoint_replies(replies_text)) as calls:
            platform.send_markdown(lambda: self.config, session, "经营简报", '### <font color="#1E3A8A">📊 结论</font>')
        self.assertEqual(calls.call_count, 2)
        body = calls.call_args_list[-1].args[1]
        self.assertEqual(body["msgKey"], "sampleMarkdown")
        self.assertIn("#1E3A8A", json.loads(body["msgParam"])["text"])

        # 2. Markdown + embedded PNG chart (3 calls: token + upload + single sampleMarkdown)
        replies_img = [{"accessToken": "tok"}, {"errcode": 0, "media_id": "@chart123"}, {"processQueryKey": "rk-2"}]
        with patch.object(platform, "guard"), \
                patch.object(platform, "credentials", return_value=("k", "s")), \
                patch.object(platform, "robot"), \
                patch.object(platform, "media_addresses", return_value=[]), \
                patch.object(transport, "_bounded_json", side_effect=endpoint_replies(replies_img)) as calls2:
            platform.send_markdown(
                lambda: self.config,
                session,
                "昨日销售快报",
                '### <font color="#1E3A8A">📊 昨日净销售额 44.20 万</font>',
                image_bytes=b"\x89PNG\r\n\x1a\nfixture-png",
            )
        self.assertEqual(calls2.call_count, 3)
        body2 = calls2.call_args_list[-1].args[1]
        self.assertEqual(body2["msgKey"], "sampleMarkdown")
        self.assertIn("![经营数据图表](@chart123)", json.loads(body2["msgParam"])["text"])
