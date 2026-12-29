"""Step 3.B verification suite:
- Controlled public research governance (researchPlan, internal-data egress guard,
  domain scoping, maxSearchCalls cap, syndicated-repost merging, snippet_only
  labeling, web_fetch authority extraction, Benchmark #15 conflict arbitration).
- Complex multi-domain deterministic report checks + isolated zero-tool read-only
  review subagent (cost redaction, ephemeral zero-memory, budget/audit, graceful
  degradation).
- Codex subagent non-read-only stripping + Pi readOnlyReview subagent catalog and
  runtime gateway 403 enforcement.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import (
    models as m,
    pi_codex,
    pi_gateway as gateway,
    pi_native,
    pi_network as network,
    pi_service as service,
    pi_worker as worker,
    report_verifier,
    research_governance as rg,
    tests as domain,
)
from .pi_models import PiAgent, PiOperation, PiSession
from .policy import AiError, canonical, mutation


@override_settings(
    DJANGO_PROCESS_ROLE="development",
    DJANGO_ENVIRONMENT="test",
    AI_SECRET_ENCRYPTION_KEY="0123456789abcdef0123456789abcdef0123456789abcdef",
)
class ResearchGovernanceAndPiNetworkTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.admin = self.user("b3b-admin@example.invalid", "admin", None)
        self.operator = self.user("b3b-operator@example.invalid", "operator", None)
        self.enterContext(patch.dict("os.environ", {
            "AI_SECRET_ENCRYPTION_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef",
            "AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": "https://api.bochaai.com,https://api.tavily.com",
            "TERUISI_WEB_SEARCH_PROVIDER": "bocha",
            "TERUISI_WEB_SEARCH_API_KEY": "synthetic-b3b-key",
        }))

    def _session(self, actor=None):
        return service.create_session({"clientRequestId": secrets.token_hex(8)}, actor or self.admin)["session"]["id"]

    def _running(self, *, network_grant=None, actor=None):
        actor = actor or self.admin
        sid = self._session(actor)
        body = {"clientRequestId": secrets.token_hex(8), "message": "公开规则研究"}
        if network_grant is not None:
            body["network"] = network_grant
        service.prompt(sid, body, actor)
        op = worker.claim()
        self.assertIsNotNone(op)
        return op

    # ---- researchPlan validation & authorized() compatibility ------------
    def test_research_plan_frozen_and_recognized_by_authorized(self):
        plan = {
            "topicScope": "京东平台 2026 跨店满减规则公告",
            "allowedDomains": ["*.Rule.JD.com.", "gov.cn", "rule.jd.com"],
            "blockedDomains": ["sohu.com"],
            "officialOnly": True,
            "preferOfficialPrimary": True,
            "markSnippetOnly": True,
            "maxSearchCalls": 3,
        }
        op = self._running(network_grant={"search": True, "fetch": True, "image": False, "researchPlan": plan})
        grant = network.authorized(op)
        self.assertTrue(grant["search"])
        self.assertTrue(grant["fetch"])
        self.assertIn("researchPlan", grant)
        self.assertEqual(grant["researchPlan"]["allowedDomains"], ["rule.jd.com", "gov.cn"])
        self.assertEqual(grant["researchPlan"]["blockedDomains"], ["sohu.com"])
        self.assertTrue(grant["researchPlan"]["officialOnly"])
        self.assertEqual(grant["researchPlan"]["maxSearchCalls"], 3)

    def test_research_plan_rejected_when_search_and_fetch_disabled(self):
        with self.assertRaises(AiError) as caught:
            network.validate_network_grant(
                {"search": False, "fetch": False, "image": False, "browser": True, "researchPlan": {"maxSearchCalls": 2}},
                self.admin,
            )
        self.assertEqual(caught.exception.status, 400)

    def test_legacy_grant_shape_unchanged_without_research_plan(self):
        stored = network.validate_network_grant({"search": True, "fetch": False, "image": False}, self.admin)
        self.assertEqual(stored, {"search": True, "fetch": False, "image": False})
        op = self._running(network_grant={"search": True, "fetch": False, "image": False})
        grant = network.authorized(op)
        self.assertNotIn("researchPlan", grant)
        self.assertEqual(grant, {"browser": False, "search": True, "fetch": False, "image": False})

    def test_research_plan_rejects_ip_and_internal_domains_and_bad_limits(self):
        for bad_plan in (
            {"allowedDomains": ["127.0.0.1"]},
            {"allowedDomains": ["1.2.3.4"]},
            {"allowedDomains": ["intranet.local"]},
            {"allowedDomains": ["svc.internal"]},
            {"allowedDomains": ["https://rule.jd.com/path"]},
            {"allowedDomains": [f"d{i}.example.com" for i in range(13)]},
            {"maxSearchCalls": 0},
            {"maxSearchCalls": 9},
            {"topicScope": "公开政策" * 100},
        ):
            with self.subTest(bad_plan=bad_plan):
                with self.assertRaises(AiError) as caught:
                    rg.normalize_research_plan(bad_plan)
                self.assertEqual(caught.exception.status, 400)

    def test_research_plan_topic_scope_blocks_internal_data(self):
        with self.assertRaises(AiError) as caught:
            rg.normalize_research_plan({"topicScope": "核查本店净销售额 8000 元和刷刷仓退货"})
        self.assertEqual(caught.exception.code, "public_query_internal_data_forbidden")
        self.assertEqual(caught.exception.status, 403)

    # ---- Hard Red Line 1: public query egress safety ---------------------
    def test_egress_guard_blocks_internal_identifiers_and_ledger_figures(self):
        blocked_samples = [
            "teruisi 订单接口文档",
            "storeKey jd_zhigao 销量",
            "netSalesCents 800000",
            "grossMarginRate 38.5",
            "costAmountCents 60000",
            "ai-conversation-abc12345",
            "pi-session-998877",
            "pi-op-12345",
            "att_9f8e7d6c5b",
            "http://127.0.0.1:8000/api",
            "刷刷仓 库存 退货",
            "吉客云 订单同步",
            "JKY-202612290001 物流",
            "本店 净销售额 8000 元 为什么下滑",
            "货品成本 60000 元 商用直饮机",
            "志高商用设备旗舰店 毛利率 38.5%",
            "甲店 采购单价 420 结算价",
            "https://rule.jd.com/search?q=netSalesCents=8000",
            "https://rule.jd.com/search?q=%E5%88%B7%E5%88%B7%E4%BB%93",
        ]
        for sample in blocked_samples:
            with self.subTest(sample=sample):
                with self.assertRaises(AiError) as caught:
                    rg.check_public_query_egress_safety(sample)
                self.assertEqual(caught.exception.code, "public_query_internal_data_forbidden")
                self.assertEqual(caught.exception.status, 403)
                self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_egress_guard_allows_clean_public_queries_and_is_fast(self):
        allowed_samples = [
            "商用直饮机 国家能效标准 2026",
            "京东平台 跨店满减活动公告",
            "2026年 商用制冰机 行业标准 GB",
            "https://rule.jd.com/rule/ruleDetail.action?ruleId=202609",
        ]
        for sample in allowed_samples:
            rg.check_public_query_egress_safety(sample)
        # 10 KB adversarial text must finish far under 10 ms (no ReDoS)
        big_text = ("商用直饮机国家能效标准2026公告 " * 600)[:10240]
        t0 = time.monotonic()
        rg.check_public_query_egress_safety(big_text)
        elapsed_ms = (time.monotonic() - t0) * 1000
        self.assertLess(elapsed_ms, 50.0)

    def test_web_search_blocks_internal_data_pre_dispatch_without_freezing_or_plaintext_audit(self):
        op = self._running(network_grant={"search": True, "fetch": True, "image": False})
        secret_query = "本店净销售额8000元 刷刷仓毛利率38.5%"
        with patch.object(network.transport, "bounded_json") as outbound:
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": secret_query}, op, self.admin, "req-egress-1")
        self.assertEqual(caught.exception.code, "public_query_internal_data_forbidden")
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))
        self.assertFalse(outbound.called)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        # Plaintext sensitive query must never appear in audit logs
        for row in m.AiToolAuditLogs.objects.all():
            self.assertNotIn("刷刷仓", row.arguments_json)
            self.assertNotIn("8000", row.arguments_json)

    # ---- Hard Red Line 2: maxSearchCalls, domain filtering, syndication, #15 ----
    def test_max_search_calls_enforced_per_operation_without_freezing(self):
        op = self._running(network_grant={
            "search": True, "fetch": False, "image": False,
            "researchPlan": {"maxSearchCalls": 2},
        })
        reply = {"data": {"webPages": {"value": [
            {"name": "商用直饮机国家能效标准公告", "url": "https://www.samr.gov.cn/n1", "summary": "标准说明"}
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply) as outbound:
            network.run_command("web_search", {"query": "商用直饮机标准一"}, op, self.admin, "req-cap-1")
            network.run_command("web_search", {"query": "商用直饮机标准二"}, op, self.admin, "req-cap-2")
            with self.assertRaises(AiError) as caught:
                network.run_command("web_search", {"query": "商用直饮机标准三"}, op, self.admin, "req-cap-3")
        self.assertEqual(outbound.call_count, 2)
        self.assertEqual(caught.exception.code, "tool_limit_exceeded")
        self.assertEqual(caught.exception.status, 429)
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_domain_filtering_in_web_search_and_web_fetch(self):
        plan = {
            "allowedDomains": ["rule.jd.com", "gov.cn"],
            "blockedDomains": ["sohu.com"],
            "officialOnly": True,
        }
        op = self._running(network_grant={"search": True, "fetch": True, "image": False, "researchPlan": plan})
        reply = {"data": {"webPages": {"value": [
            {"name": "【转载】京东促销活动公告", "url": "https://www.sohu.com/a/1", "summary": "活动7日开始"},
            {"name": "非官方解读文章", "url": "https://blog.example.com/p/1", "summary": "活动解读"},
            {"name": "京东平台促销活动规则公告", "url": "https://rule.jd.com/rule/1", "summary": "第2条：调为9日"},
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply):
            res = network.run_command("web_search", {"query": "京东平台 促销活动公告"}, op, self.admin, "req-dom-1")
        self.assertEqual(res["filteredByPlanCount"], 2)
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["url"], "https://rule.jd.com/rule/1")
        self.assertEqual(res["results"][0]["readStatus"], "snippet_only")
        self.assertEqual(res["results"][0]["readStatusLabel"], "仅见摘要")

        # web_fetch rejects disallowed domain pre-dispatch
        with self.assertRaises(AiError) as caught:
            network.run_command("web_fetch", {"url": "https://www.sohu.com/a/1"}, op, self.admin, "req-dom-fetch-1")
        self.assertEqual(caught.exception.code, "research_domain_not_allowed")
        self.assertEqual(caught.exception.status, 403)
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_syndication_merge_and_benchmark_15_official_supersedes_reposts(self):
        op = self._running(network_grant={"search": True, "fetch": True, "image": False})
        reply = {"data": {"webPages": {"value": [
            {
                "name": "【转载】京东年终大促活动时间公告 - 搜狐网",
                "url": "https://www.sohu.com/a/repost1",
                "summary": "据此前通知，京东年终大促活动将于12月7日开始。",
            },
            {
                "name": "转载：京东年终大促活动时间公告 | 网易号",
                "url": "https://www.163.com/dy/repost2",
                "summary": "据此前通知，京东年终大促活动将于12月7日开始。",
            },
            {
                "name": "京东年终大促活动时间补充修订公告",
                "url": "https://rule.jd.com/rule/2026-rev2",
                "summary": "2026-12-06 发布：第2条，活动开始日期调为9日，原日期作废。",
            },
        ]}}}
        with patch.object(network.transport, "bounded_json", return_value=reply):
            search_res = network.run_command("web_search", {"query": "京东年终大促活动时间公告"}, op, self.admin, "req-b15-s")

        # The two 7日 reposts merge into 1 cluster while the 9日 official notice stands first
        self.assertEqual(len(search_res["results"]), 2)
        self.assertEqual(search_res["syndicationMergedTotal"], 1)
        official_item = search_res["results"][0]
        repost_cluster = search_res["results"][1]
        self.assertEqual(official_item["url"], "https://rule.jd.com/rule/2026-rev2")
        self.assertTrue(official_item["isOfficialPrimary"])
        self.assertEqual(official_item["readStatus"], "snippet_only")
        self.assertEqual(repost_cluster["syndicationMergedCount"], 2)
        self.assertEqual(len(repost_cluster["mergedRepostUrls"]), 1)

        # Fetch official full text -> readStatus becomes full_text_verified with authoritySignals
        page_html = (
            "<html><head><title>京东年终大促活动时间补充修订公告</title></head>"
            "<body><p>发布日期：2026-12-06。第2条：活动开始日期调为9日，原日期作废，以本公告为准。</p></body></html>"
        ).encode("utf-8")
        page = {
            "url": "https://rule.jd.com/rule/2026-rev2",
            "body": page_html,
            "contentType": "text/html; charset=utf-8",
            "fetchedAt": "2026-12-08T10:00:00+00:00",
            "sha256": "a" * 64,
        }
        with patch.object(network.pi_research.SafePublicFetcher, "get", return_value=page):
            fetch_res = network.run_command("web_fetch", {"url": "https://rule.jd.com/rule/2026-rev2"}, op, self.admin, "req-b15-f")

        self.assertEqual(fetch_res["readStatus"], "full_text_verified")
        self.assertEqual(fetch_res["readStatusLabel"], "已读一手原文正文")
        sig = fetch_res["authoritySignals"]
        self.assertTrue(sig["isOfficialPrimary"])
        self.assertTrue(sig["supersedesPrior"])
        self.assertIn("第2条", sig["clauseNumbers"])

        # Benchmark #15 deterministic arbitration: 2 reposts (7日) vs 1 official full-text (9日 第2条)
        verdict = rg.resolve_source_conflicts([
            {
                "url": "https://www.sohu.com/a/repost1",
                "title": "【转载】京东年终大促活动时间公告",
                "snippet": "活动7日开始",
                "readStatus": "snippet_only",
            },
            {
                "url": "https://www.163.com/dy/repost2",
                "title": "转载：京东年终大促活动时间公告",
                "snippet": "活动7日开始",
                "readStatus": "snippet_only",
            },
            fetch_res,
        ])
        self.assertTrue(verdict["hasConflict"])
        self.assertEqual(verdict["authoritativeSourceUrl"], "https://rule.jd.com/rule/2026-rev2")
        self.assertEqual(verdict["winningClause"], "第2条")
        self.assertEqual(verdict["resolutionRule"], "latest_official_primary_supersedes_reposts")
        self.assertEqual(len(verdict["supersededSources"]), 2)
        self.assertEqual(
            set(verdict["mustDiscloseSnippetOnly"]),
            {"https://www.sohu.com/a/repost1", "https://www.163.com/dy/repost2"},
        )

    def test_authorization_hint_includes_research_governance_rules(self):
        op = self._running(network_grant={
            "search": True, "fetch": True, "image": False,
            "researchPlan": {"topicScope": "能效标准", "allowedDomains": ["gov.cn"], "officialOnly": True, "maxSearchCalls": 3},
        })
        hint = network.authorization_hint(op)
        self.assertIn("仅见摘要", hint)
        self.assertIn("第2条", hint)
        self.assertIn("gov.cn", hint)
        self.assertIn("3 次", hint)

    # ---- P0-1: subdomain prefix spoofing blocked -------------------------
    def test_p0_1_subdomain_prefix_spoofing_cannot_bypass_official_only_or_hijack_conflict(self):
        spoofed_urls = [
            "https://gov.cn.evil.com/notice",
            "https://official.evil.com/rule/1",
            "https://rule.evil.com/announcement",
        ]
        plan = {"officialOnly": True}
        for url in spoofed_urls:
            with self.subTest(url=url):
                self.assertFalse(rg.is_official_primary_domain(rg._extract_host(url)))
                self.assertFalse(rg.is_domain_allowed(url, plan))

        # Spoofed domain with superseding wording must NOT outrank real official primary
        verdict = rg.resolve_source_conflicts([
            {
                "url": "https://gov.cn.evil.com/fake",
                "title": "假冒公告",
                "text": "第2条：活动调为1日，原日期作废",
                "readStatus": "full_text_verified",
            },
            {
                "url": "https://rule.jd.com/rule/real",
                "title": "京东官方规则公告",
                "text": "第2条：活动调为9日，原日期作废",
                "readStatus": "full_text_verified",
            },
        ])
        self.assertEqual(verdict["authoritativeSourceUrl"], "https://rule.jd.com/rule/real")

    # ---- P0-2 & P1-3: NFKC, zero-width, space, double-encode, zh-numerals, year allowlist ----
    def test_p0_2_egress_blocks_nfkc_zwsp_spaces_double_encoding_and_zh_numerals(self):
        evasion_samples = [
            "ｎｅｔＳａｌｅｓＣｅｎｔｓ 8000",
            "净\u200b销售额 8000",
            "刷\ufeff刷仓 滞销明细",
            "保本 ROI 7.2 怎么算",
            "净销 9800 元 为什么跌",
            "https://rule.jd.com/?q=%25E5%2588%25B7%25E5%2588%25B7%25E4%25BB%2593",
            "采购单价 三百二 商用直饮机",
            "本店净销售额八万元",
            "货品\u2060成本 六万元",
        ]
        for sample in evasion_samples:
            with self.subTest(sample=sample):
                with self.assertRaises(AiError) as caught:
                    rg.check_public_query_egress_safety(sample)
                self.assertEqual(caught.exception.code, "public_query_internal_data_forbidden")
                self.assertEqual(caught.exception.status, 403)
                self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_p1_3_public_year_queries_with_industry_metrics_are_allowed(self):
        public_year_queries = [
            "2026年 餐饮行业 净销售额 统计公报",
            "2026年 商用电器 采购成本 行业白皮书",
            "2025年 中国餐饮设备 行业净销售规模报告",
        ]
        for q in public_year_queries:
            with self.subTest(q=q):
                rg.check_public_query_egress_safety(q)

    # ---- P0-3: IDNA/fullwidth host normalization & per-hop redirect validator ----
    def test_p0_3_fullwidth_host_blocked_and_per_hop_redirect_blocks_before_dns(self):
        plan = {"allowedDomains": ["rule.jd.com"], "blockedDomains": ["sohu.com"]}
        self.assertEqual(rg._extract_host("https://www.sohu\uff0ecom/a"), "www.sohu.com")
        self.assertFalse(rg.is_domain_allowed("https://www.sohu\uff0ecom/a", plan))

        # Simulate allowed.com -> 302 -> blocked.com -> 302 -> allowed.com
        from . import pi_research
        resolved_hosts = []

        class _FakeResp:
            def __init__(self, status, location=None):
                self.status = status
                self._loc = location

            def getheader(self, name, default=None):
                if name.lower() == "location":
                    return self._loc
                return default

        class _FakeSock:
            def settimeout(self, t): pass
            def connect(self, target): pass
            def shutdown(self, how): pass
            def close(self): pass

        class _FakeConn:
            def __init__(self, *a, **kw): pass
            def request(self, *a, **kw): pass
            def getresponse(self):
                return _FakeResp(302, "https://www.sohu.com/bounce?next=https://rule.jd.com/final")
            def close(self): pass

        def fake_resolve(host, port, budget):
            resolved_hosts.append(host)
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        op = self._running(network_grant={
            "search": False, "fetch": True, "image": False,
            "researchPlan": {"allowedDomains": ["rule.jd.com"], "blockedDomains": ["sohu.com"]},
        })
        with patch.object(pi_research, "_resolve", side_effect=fake_resolve), \
             patch.object(pi_research.socket, "socket", return_value=_FakeSock()), \
             patch.object(pi_research.ssl, "create_default_context") as fake_ssl, \
             patch.object(pi_research.http.client, "HTTPConnection", _FakeConn):
            fake_ssl.return_value.wrap_socket.return_value = _FakeSock()
            fake_ssl.return_value.wrap_socket.return_value.do_handshake = lambda: None
            with self.assertRaises(AiError) as caught:
                network.run_command("web_fetch", {"url": "https://rule.jd.com/start"}, op, self.admin, "req-hop-1")

        self.assertEqual(caught.exception.code, "research_domain_not_allowed")
        self.assertEqual(caught.exception.status, 403)
        self.assertTrue(getattr(caught.exception, "pre_dispatch", False))
        # Crucial proof: DNS was ONLY resolved for rule.jd.com, NEVER for intermediate hop www.sohu.com!
        self.assertEqual(resolved_hosts, ["rule.jd.com"])

    # ---- P1-4: Chinese dates, spaced dates, clauses 1..99, superset-day conflict ----
    def test_p1_4_benchmark_15_handles_chinese_dates_spaced_dates_and_both_dates_in_official_text(self):
        sig = rg.extract_document_authority_signals(
            "https://rule.jd.com/rule/2026-cn",
            "平台大促时间调整公告",
            "第十二条：原定十二月七日启动的活动，现调整为 9 日正式开始，原日期作废。",
        )
        self.assertIn("第12条", sig["clauseNumbers"])
        self.assertIn("12月7日", sig["effectiveDayMentions"])
        self.assertIn("9日", sig["effectiveDayMentions"])
        self.assertEqual(sig["effectiveTargetDay"], "9日")
        self.assertTrue(sig["supersedesPrior"])

        verdict = rg.resolve_source_conflicts([
            {
                "url": "https://www.sohu.com/a/1",
                "title": "【转载】大促时间公告",
                "snippet": "活动于十二月七日开始。",
                "readStatus": "snippet_only",
            },
            {
                "url": "https://rule.jd.com/rule/2026-cn",
                "title": "平台大促时间调整公告",
                "text": "第十二条：原定十二月七日启动的活动，现调整为 9 日正式开始。",
                "readStatus": "full_text_verified",
            },
        ])
        self.assertTrue(verdict["hasConflict"])
        self.assertEqual(verdict["authoritativeSourceUrl"], "https://rule.jd.com/rule/2026-cn")
        self.assertEqual(verdict["winningClause"], "第12条")
        self.assertIn("9日", verdict["effectiveConclusionHint"])

    # ---- P1-5 & P2-1: model-search summary isolation & web_fetch long title shrink ----
    def test_p1_5_model_search_clears_summary_when_plan_filters_citations(self):
        from .secrets import encrypt
        model = m.AiModels.objects.create(
            id="b3b-model-search",
            name="B3B Search Relay",
            model_name="gpt-search-test",
            protocol="openai_compatible",
            model_type="text",
            status="enabled",
            base_url="https://api.openai.com/v1",
            api_key_encrypted=encrypt("synthetic-relay-key"),
            api_key_suffix="-key",
            reasoning_mode="auto",
            max_tokens=4096,
            generation_options_json=canonical({"openaiApiMode": "responses"}),
        )
        op = self._running(network_grant={
            "search": True, "fetch": False, "image": False,
            "researchPlan": {"allowedDomains": ["rule.jd.com"], "blockedDomains": ["sohu.com"]},
        })
        reply = {
            "id": "resp-1",
            "output": [{
                "type": "message",
                "content": [{
                    "type": "output_text",
                    "text": "据搜狐报道活动7日开始，据京东规则9日开始。",
                    "annotations": [
                        {"type": "url_citation", "url": "https://www.sohu.com/a/1", "title": "搜狐转载"},
                        {"type": "url_citation", "url": "https://rule.jd.com/rule/1", "title": "京东规则"},
                    ],
                }],
            }],
            "usage": {"input_tokens": 50, "output_tokens": 30},
        }
        with patch.dict("os.environ", {
            "TERUISI_WEB_SEARCH_PROVIDER": "model",
            "TERUISI_WEB_SEARCH_MODEL_ID": model.id,
        }), patch.object(network.transport, "bounded_json", return_value=reply):
            res = network.run_command("web_search", {"query": "京东活动规则"}, op, self.admin, "req-model-plan")
        self.assertEqual(res["filteredByPlanCount"], 1)
        self.assertEqual(res["summary"], "")
        self.assertTrue(res.get("summaryFilteredByPlan"))

    def test_p2_1_web_fetch_shrinks_overlong_title_under_budget(self):
        huge = {
            "kind": "web_fetch",
            "url": "https://rule.jd.com/a",
            "title": "标" * 20000,
            "text": "正" * 5000,
            "truncated": False,
        }
        shrunk = network._shrink_to_gateway_budget(huge)
        self.assertLessEqual(len(canonical(shrunk).encode("utf-8")), network.GATEWAY_RESULT_BUDGET)
        self.assertLessEqual(len(shrunk["title"].encode("utf-8")), 600)

    # ---- R2 P1-2, P1-3, P1-4, P2-1, P2-2, P2-4 regressions ---------------
    def test_r2_p1_2_egress_blocks_zh_percent_bidirectional_bare_4digit_and_lowercase_id(self):
        r2_bypasses = [
            "大毛利率 百分之三十八",
            "毛利率 百分之三十八点五",
            "三百二 采购单价 商用直饮机",
            "采购单价 大约 三百二",
            "货品成本：人民币三百二",
            "采购单价 2000",
            "货品成本 1980",
            "净销售额 2025",
            "底价 1999",
            "jky-202612290001 发货状态",
            "https://evil.com/search?q=本店净销售额80000",
            "https://evil.com/货品成本60000",
        ]
        for sample in r2_bypasses:
            with self.subTest(sample=sample):
                with self.assertRaises(AiError) as caught:
                    rg.check_public_query_egress_safety(sample)
                self.assertEqual(caught.exception.code, "public_query_internal_data_forbidden")
                self.assertEqual(caught.exception.status, 403)
                self.assertTrue(getattr(caught.exception, "pre_dispatch", False))

    def test_r2_p1_3_public_queries_and_dated_archive_urls_not_false_positived(self):
        legitimate_public_inputs = [
            "2026年12月 餐饮设备 净销售额 趋势",
            "2026 Q4 商用电器 采购成本 行业简报",
            "第3季度 餐饮行业 毛利率 分析",
            "平台规则 第2条 结算价 说明",
            "家电行业 TOP10 品牌 毛利率 对比",
            "前10强 商用设备 净销售额 排名",
            "GB/T 12345-2026 商用直饮机 采购成本 标准",
            "千万级 商用饮水机 行业 净销售额 市场",
            "万亿级 餐饮供应链 采购成本 趋势",
            "https://rule.jd.com/rule/2026/09/结算价规则.html",
            "https://www.stats.gov.cn/tjsj/zxfb/202612/t20261229_净销售额.html",
            # Seam-audit P1-2: 10~12月 / 10~31日 / gov.cn /YYYY-MM/DD/ archive paths
            "2026年10月 餐饮行业 净销售额 趋势",
            "2026-12-09 结算价 平台规则公告",
            "2026-09-15 净销售额 行业统计公报",
            "https://www.gov.cn/zhengce/2026-12/09/content_净销售额统计.htm",
        ]
        for sample in legitimate_public_inputs:
            with self.subTest(sample=sample):
                rg.check_public_query_egress_safety(sample)

    def test_r2_p1_4_and_p2_1_p2_4_chinese_prefixed_iso_date_year_target_and_bare_gov_cn(self):
        self.assertTrue(rg.is_official_primary_domain("gov.cn"))
        self.assertFalse(rg.is_official_primary_domain("gov.cn.evil.com"))

        sig1 = rg.extract_document_authority_signals(
            "https://gov.cn/notice/1",
            "政策通知",
            "本公告于2026年12月08日发布，即日起执行。",
        )
        self.assertEqual(sig1["latestDate"], "2026-12-08")
        self.assertTrue(sig1["isOfficialPrimary"])

        sig2 = rg.extract_document_authority_signals(
            "https://rule.jd.com/rule/2026-r2",
            "平台大促补充公告",
            "第2条：原定2026年12月7日开始的活动，现调整为2026年12月9日开始，原日期作废。",
        )
        self.assertEqual(sig2["latestDate"], "2026-12-09")
        self.assertEqual(sig2["effectiveTargetDay"], "9日")
        self.assertIn("第2条", sig2["clauseNumbers"])

        # P2-4: empty days on winner must not shift index and miss conflict among others
        verdict = rg.resolve_source_conflicts([
            {
                "url": "https://gov.cn/notice/summary",
                "title": "官方汇总声明",
                "text": "具体开售日期以本公告附件为准。",
                "readStatus": "full_text_verified",
            },
            {
                "url": "https://www.sohu.com/a/1",
                "title": "【转载】消息一",
                "snippet": "活动7日开始",
                "readStatus": "snippet_only",
            },
            {
                "url": "https://www.163.com/a/2",
                "title": "【转载】消息二",
                "snippet": "活动9日开始",
                "readStatus": "snippet_only",
            },
        ])
        self.assertTrue(verdict["hasConflict"])

    def test_benchmark_15_multi_clause_official_notice_locates_governing_clause(self):
        multi_clause_body = (
            "第一条 适用范围。"
            "第2条：原定2026年12月7日开始的活动，现调整为2026年12月9日开始，原日期作废。"
            "第三条 附则。"
        )
        sig = rg.extract_document_authority_signals(
            "https://rule.jd.com/rule/2026-multi",
            "平台大促补充公告",
            multi_clause_body,
        )
        self.assertEqual(sig["clauseNumbers"], ["第1条", "第2条", "第3条"])
        self.assertEqual(sig["governingClause"], "第2条")
        self.assertEqual(sig["effectiveTargetDay"], "9日")

        verdict = rg.resolve_source_conflicts([
            {
                "url": "https://www.sohu.com/a/repost-old",
                "title": "【转载】大促时间公告",
                "snippet": "活动于2026年12月7日开始。",
                "readStatus": "snippet_only",
            },
            {
                "url": "https://rule.jd.com/rule/2026-multi",
                "title": "平台大促补充公告",
                "text": multi_clause_body,
                "readStatus": "full_text_verified",
            },
        ])
        self.assertTrue(verdict["hasConflict"])
        self.assertEqual(verdict["authoritativeSourceUrl"], "https://rule.jd.com/rule/2026-multi")
        self.assertEqual(verdict["winningClause"], "第2条")
        self.assertIn("依据第2条", verdict["effectiveConclusionHint"])


@override_settings(
    DJANGO_PROCESS_ROLE="development",
    DJANGO_ENVIRONMENT="test",
    AI_SECRET_ENCRYPTION_KEY="0123456789abcdef0123456789abcdef0123456789abcdef",
)
class ReportVerifierAndSubagentIsolationTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.admin = self.user("b3b-verify-admin@example.invalid", "admin", None)
        self.no_cost_viewer = self.user("b3b-nocost@example.invalid", "viewer", {"stores": ["jd_demo"]})
        # Ensure can_view_cost attribute explicitly set to False for test principal
        object.__setattr__(self.no_cost_viewer, "can_view_cost", False) if hasattr(self.no_cost_viewer, "__dataclass_fields__") else setattr(self.no_cost_viewer, "can_view_cost", False)

    # ---- Deterministic 5-check verifier ---------------------------------
    def test_deterministic_check_catches_ratio_simple_average_error(self):
        traces = [{
            "toolName": "get_sales_by_shop",
            "status": "succeeded",
            "result": {
                "data": {
                    "items": [
                        {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                        {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
                    ]
                }
            },
        }]
        # Naive average = (10% + 5%) / 2 = 7.5%; true weighted = 55 / 1000 = 5.5%
        bad = report_verifier.run_deterministic_report_checks(
            "两店汇总退货率为 7.5%，处于偏高区间。", traces, [], principal=self.admin
        )
        self.assertFalse(bad["passed"])
        codes = {i["code"] for i in bad["issues"]}
        self.assertIn("ratio_simple_average_error", codes)
        self.assertEqual(bad["recomputedRatios"][0]["weightedValue"], 5.5)

        good = report_verifier.run_deterministic_report_checks(
            "两店按总退货量÷总正向销量复算，汇总退货率为 5.5%。", traces, [], principal=self.admin
        )
        self.assertTrue(good["passed"])

    def test_deterministic_check_catches_non_additive_sum_and_delta_mismatch(self):
        bad_uv = report_verifier.run_deterministic_report_checks(
            "本周访客数跨日直接相加总和为 12,400 人，表现良好。", [], [], principal=self.admin
        )
        self.assertFalse(bad_uv["passed"])
        self.assertIn("non_additive_sum_or_delta_mismatch", {i["code"] for i in bad_uv["issues"]})

        # Properly worded caution must NOT trigger false positive
        safe_uv = report_verifier.run_deterministic_report_checks(
            "注意：访客数不可跨日直接相加，此处采用平台区间去重访客口径。", [], [], principal=self.admin
        )
        self.assertTrue(safe_uv["passed"])

        bad_delta = report_verifier.run_deterministic_report_checks(
            "整体总差额为 -10000 元，其中甲店 -3000 元，乙店 -1000 元。", [], [], principal=self.admin
        )
        self.assertFalse(bad_delta["passed"])
        self.assertIn("non_additive_sum_or_delta_mismatch", {i["code"] for i in bad_delta["issues"]})

    def test_deterministic_check_catches_missing_day_mom_without_disclosure(self):
        traces = [{
            "toolName": "get_sales_summary",
            "status": "succeeded",
            "result": {"data": {"missingDates": ["2026-12-26"], "netSalesCents": 800000}},
        }]
        bad = report_verifier.run_deterministic_report_checks(
            "本期销售额环比下降 18.2%，建议加大投放。", traces, [], principal=self.admin
        )
        self.assertFalse(bad["passed"])
        self.assertIn("unequal_window_or_missing_day_mom", {i["code"] for i in bad["issues"]})

        good = report_verifier.run_deterministic_report_checks(
            "因 12月26日数据尚未导入存在缺天，不可直接按整周报环比，改按日均对比下降 4.1%。",
            traces, [], principal=self.admin,
        )
        self.assertTrue(good["passed"])

    def test_deterministic_check_catches_freshness_extrapolation_and_watermark_gap(self):
        traces_extrap = [
            {"toolName": "get_data_freshness", "status": "succeeded", "result": {"data": {"salesLatestDate": "2026-12-27", "inventoryLatestDate": "2026-12-27"}}},
            {"toolName": "get_netshop_performance", "status": "succeeded", "result": {"data": {"items": []}}},
        ]
        bad_extrap = report_verifier.run_deterministic_report_checks(
            "根据水位核对，全板块数据均截至 2026-12-27，网店数据截至 2026-12-27。",
            traces_extrap, [], principal=self.admin,
        )
        self.assertFalse(bad_extrap["passed"])
        self.assertIn("freshness_domain_extrapolation", {i["code"] for i in bad_extrap["issues"]})

        traces_gap = [
            {"toolName": "get_sales_summary", "status": "succeeded", "result": {"dataCutoffDate": "2026-12-27", "data": {}}},
            {"toolName": "get_netshop_performance", "status": "succeeded", "result": {"dataCutoffDate": "2026-12-25", "data": {}}},
        ]
        bad_gap = report_verifier.run_deterministic_report_checks(
            "销售截至 2026-12-27，网店推广表现平稳。", traces_gap, [], principal=self.admin
        )
        self.assertFalse(bad_gap["passed"])
        self.assertIn("freshness_domain_extrapolation", {i["code"] for i in bad_gap["issues"]})

        good_gap = report_verifier.run_deterministic_report_checks(
            "销售数据截至 2026-12-27，网店数据截至 2026-12-25（存在 2 天水位差）。",
            traces_gap, [], principal=self.admin,
        )
        self.assertTrue(good_gap["passed"])

    def test_deterministic_check_catches_cost_redaction_violation(self):
        bad = report_verifier.run_deterministic_report_checks(
            "该品类货品成本 60000 元，大毛利率 38.5%，保本ROI 为 2.6，主要供应商为华东厂。",
            [], [], principal=self.no_cost_viewer,
        )
        self.assertFalse(bad["passed"])
        self.assertIn("cost_redaction_violation", {i["code"] for i in bad["issues"]})

        allowed = report_verifier.run_deterministic_report_checks(
            "该品类净销售额 96000 元，净销量 120 台，退货率 5.5%。",
            [], [], principal=self.no_cost_viewer,
        )
        self.assertTrue(allowed["passed"])

    # ---- Isolated zero-tool read-only review subagent -------------------
    def test_verify_chat_complex_report_runs_isolated_zero_tool_subagent_and_redacts_cost(self):
        traces = [
            {
                "toolName": "get_sales_by_shop",
                "status": "succeeded",
                "result": {"dataCutoffDate": "2026-12-27", "data": {"items": [
                    {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                    {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
                ]}},
            },
            {
                "toolName": "get_netshop_performance",
                "status": "succeeded",
                "result": {"dataCutoffDate": "2026-12-25", "data": {"items": [{"shop": "甲店", "visitors": 500}]}},
            },
        ]
        ev_items = [{
            "evidenceId": "#E1",
            "toolName": "get_sales_by_shop",
            "metrics": [
                {"key": "netSalesCents", "label": "净销售额", "value": 800000, "isCostSensitive": False},
                {"key": "grossMarginRate", "label": "大毛利率", "value": 0.385, "isCostSensitive": True},
            ],
            "columns": ["shop", "netSalesCents", "货品成本"],
            "sampleRows": [{"shop": "甲店", "netSalesCents": 800000, "货品成本": 60000}],
        }]
        captured = {}

        def fake_turn(model, messages, system, tools, **kwargs):
            captured["messages"] = messages
            captured["system"] = system
            captured["tools"] = tools
            captured["kwargs"] = kwargs
            return {"text": json.dumps({
                "verdict": "needs_revision",
                "notes": ["已将汇总退货率修正为 5.50%，并补齐跨板块水位差说明"],
                "revisedReply": "销售截至2026-12-27、网店截至2026-12-25；两店汇总退货率为 5.50%。",
            }, ensure_ascii=False)}

        with patch.object(report_verifier.provider, "turn", side_effect=fake_turn):
            res = report_verifier.verify_chat_complex_report_if_needed(
                prompt="综合诊断甲乙两店销售与网店表现",
                draft_text="两店退货率 7.5%，毛利率 38.5%。",
                tool_traces=traces,
                evidence_items=ev_items,
                model=self.model,
                principal=self.no_cost_viewer,
                is_ephemeral=True,
            )

        self.assertTrue(res["applied"])
        self.assertFalse(res["summary"]["deterministicPassed"])
        self.assertTrue(res["summary"]["subagentReviewed"])
        self.assertEqual(res["summary"]["subagentVerdict"], "needs_revision")
        self.assertEqual(res["summary"]["privilegeFence"], {
            "network": False, "browser": False, "writeTools": False, "toolsExposed": 0,
        })
        self.assertIn("5.50%", res["revisedReply"])
        # Verify zero tools exposed at protocol layer
        self.assertEqual(captured["tools"], [])
        self.assertTrue(captured["kwargs"].get("tools_disabled"))
        self.assertEqual(len(captured["messages"]), 1)
        # Verify cost evidence stripped before subagent ever saw it
        sent_text = captured["messages"][0]["content"]
        self.assertNotIn("货品成本", sent_text)
        self.assertNotIn("grossMarginRate", sent_text)
        # Verify audit log recorded
        audit_statuses = sorted(
            m.AiToolAuditLogs.objects.filter(
                tool_name="readonly_report_review_subagent", surface="ai_chat"
            ).values_list("status", flat=True)
        )
        self.assertEqual(audit_statuses, ["started", "succeeded"])

    def test_subagent_degrades_gracefully_when_quota_exhausted(self):
        traces = [
            {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {"items": []}}},
        ]
        # Seed one existing auxiliary dispatch today + cap global daily limit to 1
        with mutation():
            m.AiToolAuditLogs.objects.create(
                id="ai-tool-audit-quota-seed",
                request_id="req-seed",
                invocation_id="req-seed",
                actor_email=self.admin.email,
                actor_role=self.admin.role,
                surface="ai_chat",
                tool_name="model_probe",
                arguments_json=canonical({"modelId": self.model.id}),
                status="started",
                duration_ms=0,
            )
        env = {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "1"}
        with patch.dict(os.environ, env):
            res = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="汇总退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertTrue(res["applied"])
        self.assertFalse(res["summary"]["subagentReviewed"])
        self.assertEqual(res["summary"]["subagentVerdict"], "degraded_quota")
        self.assertIsNone(res["revisedReply"])
        self.assertGreaterEqual(res["summary"]["issueCount"], 1)

    # ---- Codex & Pi subagent gateway-level read-only isolation ----------
    def test_codex_subagent_strips_all_non_readonly_tools(self):
        tools = [{
            "type": "namespace",
            "name": pi_codex.CODEX_MCP_NAMESPACE,
            "tools": [
                {"type": "function", "name": "get_sales_summary"},
                {"type": "function", "name": "get_inventory_health"},
                {"type": "function", "name": "web_search"},
                {"type": "function", "name": "web_fetch"},
                {"type": "function", "name": "image_generate"},
                {"type": "function", "name": "browser_open"},
                {"type": "function", "name": "execute_inventory_plan_action"},
                {"type": "function", "name": "prepare_dingtalk_action_draft"},
                {"type": "function", "name": "prepare_pi_work_plan"},
                {"type": "function", "name": "prepare_custom_draft"},
                {"type": "function", "name": "execute_custom_write"},
                {"type": "function", "name": "generate_business_file"},
                {"type": "function", "name": "save_personal_memory"},
                {"type": "function", "name": "agent_spawn"},
                {"type": "function", "name": "custom_mutator_tool"},
            ],
        }]
        catalog_entries = [
            {"name": "get_sales_summary", "risk": "read_only"},
            {"name": "get_inventory_health", "risk": "read_only"},
            {"name": "custom_mutator_tool", "risk": "write"},
        ]
        stripped = pi_codex._strip_network_tools(tools, catalog_entries=catalog_entries)
        remaining = [t["name"] for t in stripped[0]["tools"]]
        self.assertEqual(remaining, ["get_sales_summary", "get_inventory_health"])

    def test_pi_native_readonly_review_subagent_enforces_catalog_and_runtime_fence(self):
        root_sid = service.create_session({"clientRequestId": secrets.token_hex(8)}, self.admin)["session"]["id"]
        service.prompt(root_sid, {"clientRequestId": secrets.token_hex(8), "message": "主报告任务"}, self.admin)
        root_op = worker.claim()
        root_session = PiSession.objects.get(pk=root_sid)

        # Rejects readOnlyReview=True with non-empty businessActionIds
        with mutation(self.admin):
            with self.assertRaises(AiError) as caught:
                pi_native.spawn(
                    root_session,
                    {"task": "复核报告", "readOnlyReview": True, "businessActionIds": ["pi-action-1"]},
                    root_op,
                    self.admin,
                )
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(caught.exception.status, 403)

        # Spawn clean readOnlyReview=True subagent
        with mutation(self.admin):
            spawned = pi_native.spawn(
                root_session,
                {"task": "独立复核跨板块报告", "title": "只读复核子代理", "readOnlyReview": True},
                root_op,
                self.admin,
            )
        child_session = PiSession.objects.get(pk=spawned["sessionId"])
        child_op = PiOperation.objects.get(pk=spawned["operationId"])
        child_agent = PiAgent.objects.get(session=child_session)
        self.assertTrue(json.loads(child_agent.settings_json).get("readOnlyReviewer"))
        self.assertTrue(json.loads(child_op.payload_json).get("readOnlyReviewer"))
        self.assertTrue(pi_native.is_readonly_reviewer(child_op))

        # Even if payload_json were tampered with network/fullAuto, catalog stays 100% read-only
        tampered = json.loads(child_op.payload_json)
        tampered["network"] = {"search": True, "fetch": True, "image": False, "browser": True}
        tampered["fullAuto"] = True
        child_op.payload_json = canonical(tampered)
        child_op.status = "running"
        child_op.save(update_fields=["payload_json", "status"])
        child_session.status = "running"
        child_session.save(update_fields=["status"])

        fake_catalog_items = {
            "pi_agent": [
                {"name": "get_sales_summary", "risk": "read_only", "allowedRoles": ["admin"],
                 "scopePolicy": "any", "execution": {"mode": "direct", "allowedSurfaces": ["pi_agent"]}},
                {"name": "generate_business_file", "risk": "read_only", "allowedRoles": ["admin"],
                 "scopePolicy": "any", "execution": {"mode": "direct", "allowedSurfaces": ["pi_agent"]}},
            ],
            "pi_business": [
                {"name": "web_search", "risk": "external_network", "allowedRoles": ["admin"],
                 "scopePolicy": "unscoped_only", "execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]}},
                {"name": "browser_open", "risk": "external_network", "allowedRoles": ["admin"],
                 "scopePolicy": "unscoped_only", "execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]}},
                {"name": "execute_inventory_plan_action", "risk": "write", "allowedRoles": ["admin"],
                 "scopePolicy": "unscoped_only", "execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]}},
                {"name": "agent_spawn", "risk": "read_only", "allowedRoles": ["admin"],
                 "scopePolicy": "any", "execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]}},
            ],
        }
        with patch.object(gateway.transport, "catalog", side_effect=lambda p, s: fake_catalog_items.get(s, [])):
            _, visible = gateway.catalog(self.admin, child_op)
        visible_names = {item["name"] for item in visible}
        self.assertEqual(visible_names, {"get_sales_summary"})

        # Runtime hard block in pi_gateway._tool for forbidden tools
        for forbidden_tool in (
            "web_search",
            "browser_open",
            "execute_inventory_plan_action",
            "prepare_pi_work_plan",
            "agent_spawn",
            "generate_business_file",
            "save_personal_memory",
        ):
            with self.subTest(forbidden_tool=forbidden_tool):
                with patch.object(gateway.transport, "catalog", side_effect=lambda p, s: fake_catalog_items.get(s, [])):
                    with self.assertRaises(AiError) as caught:
                        gateway._tool({"name": forbidden_tool, "args": {}, "requestId": "req-ro-1"}, child_op, self.admin)
                self.assertEqual(caught.exception.code, "access_denied")
                self.assertEqual(caught.exception.status, 403)

        # Runtime hard block in pi_gateway._local: bash/write/edit blocked; read/grep/find/ls allowed
        adm = pi_native.admission(child_op)
        for bad_local in ("bash", "write", "edit", "questionnaire"):
            with self.subTest(bad_local=bad_local):
                with self.assertRaises(AiError) as caught:
                    gateway._local(
                        {"name": "local_admit", "admission": adm, "args": {"toolName": bad_local, "toolCallId": "tc-1"}},
                        child_op,
                        self.admin,
                    )
                self.assertEqual(caught.exception.code, "access_denied")
                self.assertEqual(caught.exception.status, 403)

        for ok_local in ("read", "grep", "find", "ls"):
            with self.subTest(ok_local=ok_local):
                res, _, _ = gateway._local(
                    {"name": "local_admit", "admission": adm, "args": {"toolName": ok_local, "toolCallId": f"tc-{ok_local}"}},
                    child_op,
                    self.admin,
                )
                self.assertTrue(res["admitted"])

        # Nested spawn from readOnlyReviewer session is blocked
        with mutation(self.admin):
            with self.assertRaises(AiError) as caught:
                pi_native.spawn(child_session, {"task": "二次派生"}, child_op, self.admin)
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(caught.exception.status, 403)

        # P2-5: query_dingtalk_workspace blocked for readOnlyReviewer
        self.assertTrue(pi_native.is_forbidden_readonly_tool("query_dingtalk_workspace"))
        with patch.object(gateway.transport, "catalog", side_effect=lambda p, s: fake_catalog_items.get(s, [])):
            with self.assertRaises(AiError) as caught:
                gateway._tool({"name": "query_dingtalk_workspace", "args": {}, "requestId": "req-ro-dt"}, child_op, self.admin)
        self.assertEqual(caught.exception.code, "access_denied")

    # ---- P1-1, P1-2, P1-6, P2-2, P2-4 regressions ------------------------
    def test_p1_1_subagent_returns_usage_and_none_cost_when_unpriced(self):
        traces = [
            {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {"items": []}}},
        ]
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "pass", "notes": ["ok"], "revisedReply": None}),
            "usage": {"prompt_tokens": 300, "completion_tokens": 80},
        }):
            res = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="汇总退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertEqual(res["usage"]["inputTokens"], 300)
        self.assertEqual(res["usage"]["outputTokens"], 80)
        # Unpriced model must return None, NEVER 0
        self.assertIsNone(res["costExactCents"])

    def test_p1_2_english_and_obfuscated_cost_leak_caught_and_fallback_redacted(self):
        for leaky in (
            "本品 gross_margin_rate 为 38.5%。",
            "该品 unit_cost_cents=42000，wholesale price 偏高。",
            "建议联系 supplier 压低 purchase_cost，降低 stock_value 占用。",
            "大毛\u200b利率 38.5%，break-even ROI 为 2.6。",
        ):
            with self.subTest(leaky=leaky):
                det = report_verifier.run_deterministic_report_checks(leaky, [], [], principal=self.no_cost_viewer)
                self.assertFalse(det["passed"])
                self.assertIn("cost_redaction_violation", {i["code"] for i in det["issues"]})

        # Even when subagent is degraded by quota, fallback redaction strips cost sentences!
        with mutation():
            m.AiToolAuditLogs.objects.create(
                id="ai-tool-audit-cost-fb-seed",
                request_id="req-seed-fb",
                invocation_id="req-seed-fb",
                actor_email=self.no_cost_viewer.email,
                actor_role=self.no_cost_viewer.role,
                surface="ai_chat",
                tool_name="model_probe",
                arguments_json=canonical({"modelId": self.model.id}),
                status="started",
                duration_ms=0,
            )
        traces = [
            {"toolName": "get_sales_summary", "status": "succeeded", "result": {"data": {}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {}}},
        ]
        with patch.dict(os.environ, {"TERUISI_AI_DISPATCH_DAILY_LIMIT_GLOBAL": "1"}):
            res = report_verifier.verify_chat_complex_report_if_needed(
                prompt="分析销售和库存",
                draft_text="本店净销售额 96000 元，净销量 120 台。货品成本 60000 元，gross_margin_rate 38.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.no_cost_viewer,
            )
        self.assertTrue(res["summary"].get("costFallbackRedacted"))
        self.assertIsNotNone(res["revisedReply"])
        self.assertIn("96000", res["revisedReply"])
        self.assertNotIn("货品成本", res["revisedReply"])
        self.assertNotIn("gross_margin_rate", res["revisedReply"])

    def test_p1_6_subagent_propagates_user_cancellation_and_skips_budget_when_pre_canceled(self):
        traces = [
            {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {"items": []}}},
        ]

        def canceled_check():
            raise AiError("已取消", "ai_request_cancelled", 499)

        with self.assertRaises(AiError) as caught:
            report_verifier.verify_chat_complex_report_if_needed(
                prompt="综合诊断",
                draft_text="退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
                live_check=canceled_check,
            )
        self.assertEqual(caught.exception.code, "ai_request_cancelled")
        self.assertFalse(
            m.AiToolAuditLogs.objects.filter(tool_name="readonly_report_review_subagent").exists()
        )

        # Cancellation mid-turn must audit failed and re-raise (never swallow!)
        with patch.object(
            report_verifier.provider,
            "turn",
            side_effect=AiError("用户已取消", "ai_request_cancelled", 499),
        ):
            with self.assertRaises(AiError) as caught2:
                report_verifier.verify_chat_complex_report_if_needed(
                    prompt="综合诊断",
                    draft_text="退货率 7.5%。",
                    tool_traces=traces,
                    evidence_items=[],
                    model=self.model,
                    principal=self.admin,
                )
        self.assertEqual(caught2.exception.code, "ai_request_cancelled")
        self.assertTrue(
            m.AiToolAuditLogs.objects.filter(
                tool_name="readonly_report_review_subagent",
                status="failed",
                error_code="ai_request_cancelled",
            ).exists()
        )

    def test_p2_2_and_p2_5_codex_strips_empty_namespace_and_dingtalk_workspace(self):
        tools = [{
            "type": "namespace",
            "name": pi_codex.CODEX_MCP_NAMESPACE,
            "tools": [
                {"type": "function", "name": "web_search"},
                {"type": "function", "name": "query_dingtalk_workspace"},
            ],
        }]
        stripped = pi_codex._strip_network_tools(tools)
        self.assertEqual(stripped, [])

    def test_p2_4_ratio_local_window_prevents_unrelated_percentage_masking(self):
        traces = [{
            "toolName": "get_sales_by_shop",
            "status": "succeeded",
            "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}},
        }]
        # Unrelated "转化率 5.5%" far from "退货率 7.5%" must NOT mask the 7.5% simple-average bug
        draft = (
            "本周期全店核心表现如下：综合转化率稳定在 5.5%，处于行业中上水平。"
            + ("其他经营运营明细与渠道流量结构保持平稳，商品曝光与点击节奏正常。" * 4)
            + "在售后方面，两店汇总退货率为 7.5%，需重点跟进客诉。"
        )
        det = report_verifier.run_deterministic_report_checks(draft, traces, [], principal=self.admin)
        self.assertFalse(det["passed"])
        self.assertIn("ratio_simple_average_error", {i["code"] for i in det["issues"]})

    # ---- R2 P1-1 & P2-3 regressions --------------------------------------
    def test_r2_p1_1_fallback_redaction_strips_table_cost_columns_and_analysis_fences(self):
        draft = (
            "## 店铺经营对比\n\n"
            "| 店铺 | 净销售额 | 货品成本 | 大毛利率 |\n"
            "| --- | --- | --- | --- |\n"
            "| 甲店 | 96,000元 | 60,000元 | 38.5% |\n"
            "| 乙店 | 50,000元 | 30,000元 | 40.0% |\n\n"
            "```analysis\n"
            "{\n"
            '  "title": "核心经营指标",\n'
            '  "metrics": [\n'
            '    {"label": "净销售额", "value": "146,000元"},\n'
            '    {"label": "大毛利率", "value": "38.5%"}\n'
            "  ],\n"
            '  "table": {\n'
            '    "headers": ["店铺", "净销售额", "货品成本"],\n'
            '    "rows": [["甲店", "96,000元", "60,000元"], ["乙店", "50,000元", "30,000元"]]\n'
            "  }\n"
            "}\n"
            "```\n\n"
            "```json\n"
            '{"supplier": "华东厂", "unit_cost_cents": 60000}\n'
            "```\n"
        )
        res = report_verifier.verify_chat_complex_report_if_needed(
            prompt="看下两店表现",
            draft_text=draft,
            tool_traces=[
                {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {}}},
                {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {}}},
            ],
            evidence_items=[],
            model=None,
            principal=self.no_cost_viewer,
        )
        self.assertTrue(res["summary"].get("costFallbackRedacted"))
        revised = res["revisedReply"]
        self.assertIsNotNone(revised)
        # Zero cost numbers or labels leaked from table rows or fenced blocks
        for forbidden in ("60,000", "30,000", "60000", "38.5%", "40.0%", "货品成本", "大毛利率", "supplier", "unit_cost_cents"):
            self.assertNotIn(forbidden, revised)
        # Public sales table columns and values stay cleanly formatted
        self.assertIn("| 店铺 | 净销售额 |", revised)
        self.assertIn("| 甲店 | 96,000元 |", revised)
        self.assertIn("| 乙店 | 50,000元 |", revised)
        self.assertIn("146,000元", revised)

        # Malformed analysis fence containing cost numbers must be dropped whole
        broken_fence = "销售平稳。\n```analysis\n{\"货品成本\": 60000,\n  \"大毛利率\": 38.5%\n```\n"
        cleaned_broken = report_verifier._redact_cost_sentences_fallback(broken_fence)
        self.assertNotIn("60000", cleaned_broken)
        self.assertNotIn("38.5%", cleaned_broken)
        self.assertNotIn("```analysis", cleaned_broken)
        self.assertIn("销售平稳。", cleaned_broken)

    def test_seam_p0_1_and_p1_1_escaped_pipe_single_dash_info_fence_and_frontend_contract(self):
        # Probe 1a: escaped pipe `\|` + omitted trailing empty remark column
        draft_omitted_tail = (
            "| 规格名称 | 净销售额（元） | 货品成本（元） | 备注 |\n"
            "|--|--|--|--|\n"
            "| A款\\|尊享版 | 120,000.00 | 60,000.00 |\n"
        )
        cleaned_1a = report_verifier._redact_cost_sentences_fallback(draft_omitted_tail)
        self.assertNotIn("60,000.00", cleaned_1a)
        self.assertNotIn("货品成本", cleaned_1a)
        self.assertIn("A款\\|尊享版", cleaned_1a)
        self.assertIn("120,000.00", cleaned_1a)

        # Probe 1b: escaped pipe `\|` with full 4 columns present (must preserve sales, drop cost)
        draft_full_4cols = (
            "| 规格名称 | 净销售额（元） | 货品成本（元） | 备注 |\n"
            "|--|--|--|--|\n"
            "| A款\\|尊享版 | 120,000.00 | 60,000.00 | 主推款 |\n"
        )
        cleaned_1b = report_verifier._redact_cost_sentences_fallback(draft_full_4cols)
        self.assertNotIn("60,000.00", cleaned_1b)
        self.assertNotIn("货品成本", cleaned_1b)
        self.assertIn("A款\\|尊享版", cleaned_1b)
        self.assertIn("120,000.00", cleaned_1b)
        self.assertIn("主推款", cleaned_1b)

        # Probe 2: single-dash GFM table separator `| - | - | - |`
        draft_single_dash = (
            "| 店铺 | 净销售额 | 货品成本 |\n"
            "| - | - | - |\n"
            "| 甲店 | 96,000元 | 60,000元 |\n"
        )
        cleaned_2 = report_verifier._redact_cost_sentences_fallback(draft_single_dash)
        self.assertNotIn("60,000元", cleaned_2)
        self.assertNotIn("货品成本", cleaned_2)
        self.assertIn("| 店铺 | 净销售额 |", cleaned_2)
        self.assertIn("| 甲店 | 96,000元 |", cleaned_2)

        # Probe 3: extra info token ` ```analysis json ` + unclosed EOF fence
        draft_info_and_unclosed = (
            "概览正常。\n"
            "```analysis json\n"
            '{"metrics": [{"label": "净销售额", "value": "96,000元"}, {"label": "大毛利率", "value": "38.5%"}]}\n'
            "```\n"
            "~~~json extra\n"
            '{"货品成本": 60000, "supplier": "华东厂"}\n'
        )
        cleaned_3 = report_verifier._redact_cost_sentences_fallback(draft_info_and_unclosed)
        self.assertNotIn("38.5%", cleaned_3)
        self.assertNotIn("大毛利率", cleaned_3)
        self.assertNotIn("60000", cleaned_3)
        self.assertNotIn("华东厂", cleaned_3)
        self.assertIn("96,000元", cleaned_3)
        self.assertIn("概览正常。", cleaned_3)

        # Seam P1-1: frontend reportVerification contract fields (`checked`, `subagentTriggered`, `summary`, `deterministicIssues`, `subagentReadOnly`, `costRedacted`)
        traces = [
            {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {"items": []}}},
        ]
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "needs_revision", "notes": ["修正退货率"], "revisedReply": "汇总退货率 5.50%。"}),
            "usage": {"prompt_tokens": 100, "completion_tokens": 40},
        }):
            res = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="两店退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        rv = res["summary"]
        self.assertTrue(rv["checked"])
        self.assertTrue(rv["subagentTriggered"])
        self.assertTrue(rv["subagentReadOnly"])
        self.assertFalse(rv["costRedacted"])
        self.assertIsInstance(rv["deterministicIssues"], list)
        self.assertGreaterEqual(len(rv["deterministicIssues"]), 1)
        self.assertEqual(rv["summary"], "独立只读复核已修正口径/逻辑偏差")

        # Also verify clean deterministic pass emits checked=True, subagentTriggered=False, summary="确定性核数通过"
        clean_res = report_verifier.verify_chat_complex_report_if_needed(
            prompt="查销量",
            draft_text="今日净销量 120 台。",
            tool_traces=[{"toolName": "get_sales_summary", "status": "succeeded", "result": {"data": {}}}],
            evidence_items=[],
            model=self.model,
            principal=self.admin,
        )
        self.assertTrue(clean_res["summary"]["checked"])
        self.assertFalse(clean_res["summary"]["subagentTriggered"])
        self.assertTrue(clean_res["summary"]["subagentReadOnly"])
        self.assertFalse(clean_res["summary"]["subagentRevised"])
        self.assertTrue(clean_res["summary"]["postRevisionPassed"])
        self.assertEqual(clean_res["summary"]["summary"], "确定性核数通过")

    def test_seam_r2_4_branch_report_verification_state_machine_and_chart_labels(self):
        traces = [
            {"toolName": "get_sales_by_shop", "status": "succeeded", "result": {"data": {"items": [
                {"shop": "甲店", "refundQuantity": 10, "grossQuantity": 100},
                {"shop": "乙店", "refundQuantity": 45, "grossQuantity": 900},
            ]}}},
            {"toolName": "get_inventory_health", "status": "succeeded", "result": {"data": {"items": []}}},
        ]

        # Branch 1: subagent produces revisedReply fixing the ratio -> postRevisionPassed=True
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "needs_revision", "notes": ["修正为加权退货率"], "revisedReply": "两店加权汇总退货率为 5.50%。"}),
            "usage": {"prompt_tokens": 80, "completion_tokens": 30},
        }):
            b1 = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="两店汇总退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertTrue(b1["summary"]["subagentRevised"])
        self.assertTrue(b1["summary"]["postRevisionPassed"])
        self.assertEqual(b1["summary"]["subagentVerdict"], "needs_revision")
        self.assertEqual(b1["summary"]["summary"], "独立只读复核已修正口径/逻辑偏差")

        # Branch 2: subagent returns needs_revision with revisedReply=None -> MUST NOT claim fixed!
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "needs_revision", "notes": ["请核对退货率"], "revisedReply": None}),
            "usage": {"prompt_tokens": 80, "completion_tokens": 20},
        }):
            b2 = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="两店汇总退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertFalse(b2["summary"]["subagentRevised"])
        self.assertFalse(b2["summary"]["postRevisionPassed"])
        self.assertEqual(b2["summary"]["summary"], "检出核数差异，请核对证据")

        # Branch 3: deterministicPassed=False and subagent misses it (verdict="pass", revisedReply=None)
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "pass", "notes": [], "revisedReply": None}),
            "usage": {"prompt_tokens": 80, "completion_tokens": 15},
        }):
            b3 = report_verifier.verify_chat_complex_report_if_needed(
                prompt="对比两店销售与库存",
                draft_text="两店汇总退货率 7.5%。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertFalse(b3["summary"]["subagentRevised"])
        self.assertFalse(b3["summary"]["postRevisionPassed"])
        self.assertEqual(b3["summary"]["summary"], "检出核数差异，请核对证据")

        # Branch 4: draft deterministicPassed=True (multi-domain attribution pass)
        with patch.object(report_verifier.provider, "turn", return_value={
            "text": json.dumps({"verdict": "pass", "notes": ["核对一致"], "revisedReply": None}),
            "usage": {"prompt_tokens": 80, "completion_tokens": 15},
        }):
            b4 = report_verifier.verify_chat_complex_report_if_needed(
                prompt="归因分析两店销售与库存",
                draft_text="综合诊断归因：两店汇总退货率为 5.50%，库存周转稳定。",
                tool_traces=traces,
                evidence_items=[],
                model=self.model,
                principal=self.admin,
            )
        self.assertTrue(b4["summary"]["deterministicPassed"])
        self.assertFalse(b4["summary"]["subagentRevised"])
        self.assertTrue(b4["summary"]["postRevisionPassed"])
        self.assertEqual(b4["summary"]["summary"], "确定性核数通过")

        # P2-1: neutral chart.title with cost currentLabel/previousLabel drops cost points
        chart_draft = (
            "经营概览。\n"
            "```analysis\n"
            '{"title": "双期对比", "chart": {"title": "趋势对比", "currentLabel": "货品成本", "previousLabel": "上期成本", "points": [{"x": "12-27", "value": 60000}]}}\n'
            "```\n"
        )
        cleaned_chart = report_verifier._redact_cost_sentences_fallback(chart_draft)
        self.assertNotIn("60000", cleaned_chart)
        self.assertNotIn("货品成本", cleaned_chart)
        self.assertIn("经营概览。", cleaned_chart)

    def test_r2_p2_3_pi_native_and_codex_symmetric_memory_and_create_blocking(self):
        for name in ("delete_personal_memory", "archive_personal_memory", "create_work_plan"):
            self.assertTrue(pi_native.is_forbidden_readonly_tool(name))
        tools = [{
            "type": "namespace",
            "name": pi_codex.CODEX_MCP_NAMESPACE,
            "tools": [
                {"type": "function", "name": "get_sales_summary"},
                {"type": "function", "name": "delete_personal_memory"},
                {"type": "function", "name": "archive_personal_memory"},
                {"type": "function", "name": "create_work_plan"},
            ],
        }]
        stripped = pi_codex._strip_network_tools(tools)
        self.assertEqual([t["name"] for t in stripped[0]["tools"]], ["get_sales_summary"])
