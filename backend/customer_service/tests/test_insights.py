from __future__ import annotations

from importlib import import_module
import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.encoding import iri_to_uri

from customer_service.metrics_insights import (
    build_weekly_slow_and_unconverted_insights,
    generate_weekly_cs_insights,
    is_customer_excluded,
    recalculate_conversation_metrics,
)
from customer_service.models import (
    CustomerServiceAgentGroup,
    CustomerServiceConversation,
    CustomerServiceCustomerExclusion,
    CustomerServiceDataRevision,
    CustomerServiceShopSetting,
    CustomerServiceWriteAuthority,
)
from sales.tests.factories import TEST_SECRET, signed_headers


def _make_conv(
    *,
    key: str,
    shop_name: str = "志高商用设备",
    consulted_at: str = "2026-12-18 10:00:00",
    customer_id: str = "cust-1",
    customer_alias: str = "顾客1",
    agent: str = "小王",
    transferred_agent: str = "",
    skill_group: str = "售前",
    product_sku: str = "SKU-100",
    product_name: str = "商用净水机",
    response_seconds: float | None = 2.0,
    robot_scope: str = "contains_robot",
    problem_type: str = "价格优惠",
    conversion_status: str = "not_converted",
    service_issues: str = "",
    summary_text: str = "",
    messages: list[dict[str, str]] | None = None,
) -> CustomerServiceConversation:
    return CustomerServiceConversation.objects.create(
        conversation_key=f"{shop_name}:{key}",
        first_import_batch_id="cs-b1",
        last_import_batch_id="cs-b1",
        shop_name=shop_name,
        consulted_at=consulted_at,
        customer_id=customer_id,
        customer_alias=customer_alias,
        agent=agent,
        transferred_agent=transferred_agent,
        skill_group=skill_group,
        product_sku=product_sku,
        product_name=product_name,
        response_seconds=response_seconds,
        match_status="matched",
        match_confidence="exact",
        robot_scope=robot_scope,
        problem_type=problem_type,
        conversion_status=conversion_status,
        service_issues=service_issues,
        summary_text=summary_text,
        messages=messages or [],
    )


class CustomerServiceInsightsTests(TestCase):
    def setUp(self) -> None:
        CustomerServiceWriteAuthority.objects.filter(id=1).update(status="postgres")
        CustomerServiceDataRevision.objects.filter(domain="customer-service").update(
            revision=1, source_digest="a" * 64
        )

    def test_welcome_strip_recalculation_and_robot_scope(self) -> None:
        setting = CustomerServiceShopSetting.objects.create(
            shop_name="志高商用设备",
            attribution_days=7,
            conversion_days=7,
            slow_response_secs=30,
            busy_per_agent_threshold=5,
            welcome_strip_patterns=[r"^店铺专属欢迎语："],
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="志高商用设备",
            agent_name="小王",
            group_type="presale",
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="志高商用设备",
            agent_name="咚咚小助手",
            group_type="robot",
        )

        # Robot auto-welcome at +2s, custom shop welcome at +5s, real human answer at +50s
        conv = _make_conv(
            key="c-welcome",
            response_seconds=2.0,
            robot_scope="contains_robot",
            messages=[
                {"sender": "顾客1", "sentAt": "2026-12-18 10:00:00", "content": "这台净水机功率多大？"},
                {"sender": "咚咚小助手", "sentAt": "2026-12-18 10:00:02", "content": "您好，欢迎光临本店，请问有什么可以帮您？"},
                {"sender": "小王", "sentAt": "2026-12-18 10:00:05", "content": "店铺专属欢迎语：很高兴为您服务"},
                {"sender": "小王", "sentAt": "2026-12-18 10:00:50", "content": "您好，这款额定功率是 2000W。"},
            ],
        )

        recalc = recalculate_conversation_metrics(conv)
        self.assertEqual(recalc["strippedWelcomeCount"], 2)
        self.assertEqual(recalc["firstResponseSeconds"], 50.0)
        self.assertEqual(recalc["robotScope"], "exclude_robot")
        self.assertTrue(recalc["isSlowResponse"])
        self.assertEqual(recalc["agentGroup"], "presale")

        # Substantive robot + substantive human -> contains_robot; firstResponseSeconds measures human reply (20s), not robot (3s)
        conv2 = _make_conv(
            key="c-mixed",
            messages=[
                {"sender": "顾客1", "sentAt": "2026-12-18 11:00:00", "content": "发货时间？"},
                {"sender": "咚咚小助手", "sentAt": "2026-12-18 11:00:03", "content": "现货 48 小时内发货。"},
                {"sender": "小王", "sentAt": "2026-12-18 11:00:20", "content": "今天下单明天发。"},
            ],
        )
        recalc2 = recalculate_conversation_metrics(conv2)
        self.assertEqual(recalc2["robotScope"], "contains_robot")
        self.assertEqual(recalc2["firstResponseSeconds"], 20.0)
        self.assertFalse(recalc2["isSlowResponse"])

    def test_default_welcome_patterns_strip_common_greetings_without_custom_config(self) -> None:
        greetings = [
            "亲爱的，欢迎光临！",
            "亲爱的，很高兴为您服务",
            "亲爱的，在的，请问看哪款？",
            "欢迎光临！本店主营商用电器",
            "欢迎光临志高官方旗舰店",
        ]
        for idx, greeting in enumerate(greetings):
            with self.subTest(greeting=greeting):
                conv = _make_conv(
                    key=f"default-greet-{idx}",
                    shop_name="未配置自定义规则店铺",
                    response_seconds=2.0,
                    robot_scope="contains_robot",
                    messages=[
                        {"sender": "顾客1", "sentAt": "2026-12-18 10:00:00", "content": "有现货吗？"},
                        {"sender": "客服小张", "sentAt": "2026-12-18 10:00:02", "content": greeting},
                        {"sender": "客服小张", "sentAt": "2026-12-18 10:00:42", "content": "有的，今天可以发。"},
                    ],
                )
                recalc = recalculate_conversation_metrics(conv)
                self.assertEqual(recalc["strippedWelcomeCount"], 1)
                self.assertEqual(recalc["firstResponseSeconds"], 42.0)
                self.assertEqual(recalc["robotScope"], "exclude_robot")
                self.assertTrue(recalc["isSlowResponse"])

    def test_exclusions_agent_groups_and_weekly_slow_unconverted_insights(self) -> None:
        CustomerServiceShopSetting.objects.create(
            shop_name="志高商用设备",
            slow_response_secs=30,
            busy_per_agent_threshold=2,
            welcome_strip_patterns=[],
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="志高商用设备", agent_name="售前A", group_type="presale"
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="志高商用设备", agent_name="售后B", group_type="aftersale"
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="志高商用设备", agent_name="机器人C", group_type="robot"
        )
        CustomerServiceCustomerExclusion.objects.create(
            shop_name="志高商用设备",
            customer_id="test-uid-999",
            customer_alias="内部测试号",
            reason="test_account",
        )

        # Excluded test account conversation
        _make_conv(
            key="excluded-1",
            customer_id="test-uid-999",
            customer_alias="内部测试号",
            consulted_at="2026-12-18 14:00:00",
            agent="售前A",
            response_seconds=999.0,
            conversion_status="not_converted",
            problem_type="其他",
        )
        # Slow unconverted presale conversations at hour 14
        _make_conv(
            key="slow-1",
            customer_id="real-1",
            customer_alias="买家用1",
            consulted_at="2026-12-18 14:05:00",
            agent="售前A",
            product_sku="SKU-JSQ",
            product_name="商用净水器",
            conversion_status="not_converted",
            problem_type="价格优惠",
            service_issues="响应慢",
            summary_text="嫌贵未成交",
            messages=[
                {"sender": "买家用1", "sentAt": "2026-12-18 14:05:00", "content": "能便宜点吗"},
                {"sender": "售前A", "sentAt": "2026-12-18 14:06:15", "content": "亲，目前活动价最低了"},
            ],
        )
        _make_conv(
            key="slow-2",
            customer_id="real-2",
            customer_alias="买家用2",
            consulted_at="2026-12-18 14:20:00",
            agent="售前A",
            product_sku="SKU-JSQ",
            product_name="商用净水器",
            conversion_status="not_converted",
            problem_type="价格优惠",
            summary_text="预算不足",
            messages=[
                {"sender": "买家用2", "sentAt": "2026-12-18 14:20:00", "content": "有没有优惠券"},
                {"sender": "售前A", "sentAt": "2026-12-18 14:20:45", "content": "可以领满减券"},
            ],
        )
        # Fast converted aftersale
        _make_conv(
            key="fast-after",
            customer_id="real-3",
            customer_alias="买家用3",
            consulted_at="2026-12-18 09:10:00",
            agent="售后B",
            conversion_status="converted",
            problem_type="安装使用",
            messages=[
                {"sender": "买家用3", "sentAt": "2026-12-18 09:10:00", "content": "怎么安装"},
                {"sender": "售后B", "sentAt": "2026-12-18 09:10:10", "content": "按说明书接进水管即可"},
            ],
        )

        self.assertTrue(is_customer_excluded("志高商用设备", "test-uid-999", ""))
        self.assertFalse(is_customer_excluded("志高商用设备", "real-1", "买家用1"))

        insights = generate_weekly_cs_insights(
            shop_name="志高商用设备", end_date="2026-12-20"
        )
        self.assertEqual(insights["title"], "《24h 慢响应与未转化高频问题榜》")
        self.assertEqual(insights["excludedCount"], 1)
        self.assertEqual(insights["summary"]["sessions"], 3)
        self.assertEqual(insights["byGroup"]["presale"]["sessions"], 2)
        self.assertEqual(insights["byGroup"]["aftersale"]["sessions"], 1)
        self.assertEqual(len(insights["slowHours24h"]), 24)
        hour14 = insights["slowHours24h"][14]
        self.assertEqual(hour14["slowCount"], 2)
        self.assertTrue(hour14["slow"])
        self.assertTrue(hour14["busy"])
        self.assertEqual(hour14["avgFirstResponseSeconds"], 60.0)
        self.assertEqual(insights["unconvertedByProblemType"][0]["problemType"], "价格优惠")
        self.assertEqual(insights["unconvertedByProblemType"][0]["count"], 2)
        self.assertIn("24h 慢响应与未转化高频问题榜", insights["markdown"])
        self.assertIn("14:00", insights["markdown"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_settings_agent_groups_exclusions_and_insights_http_endpoints(self) -> None:
        def post_json(url: str, payload: dict[str, object], req_id: str, method: str = "POST"):
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return getattr(self.client, method.lower())(
                url,
                data=body,
                content_type="application/json; charset=utf-8",
                headers=signed_headers(url, method=method, body=body, request_id=req_id),
            )

        # 1. Upsert shop setting
        res_set = post_json(
            "/api/customer-service/settings",
            {
                "shopName": "志高商用设备",
                "attributionDays": 10,
                "conversionDays": 5,
                "slowResponseSecs": 25,
                "busyPerAgentThreshold": 8,
                "welcomeStripPatterns": ["^欢迎光临"],
            },
            "cs-set-1",
            method="PUT",
        )
        self.assertEqual(res_set.status_code, 200, res_set.content)
        self.assertEqual(res_set.json()["item"]["slowResponseSecs"], 25)

        # Replay idempotency
        res_set_replay = post_json(
            "/api/customer-service/settings",
            {
                "shopName": "志高商用设备",
                "attributionDays": 10,
                "conversionDays": 5,
                "slowResponseSecs": 25,
                "busyPerAgentThreshold": 8,
                "welcomeStripPatterns": ["^欢迎光临"],
            },
            "cs-set-1",
            method="PUT",
        )
        self.assertEqual(res_set_replay["X-Teruisi-Write-Replay"], "1")

        # 2. Upsert agent group
        res_grp = post_json(
            "/api/customer-service/agent-groups",
            {"shopName": "志高商用设备", "agentName": "客服甲", "groupType": "presale"},
            "cs-grp-1",
        )
        self.assertEqual(res_grp.status_code, 200, res_grp.content)

        # 3. Create exclusion
        res_exc = post_json(
            "/api/customer-service/exclusions",
            {"shopName": "志高商用设备", "customerId": "u-test", "reason": "test_account"},
            "cs-exc-1",
        )
        self.assertEqual(res_exc.status_code, 201, res_exc.content)
        excl_id = res_exc.json()["item"]["id"]

        # 4. Read endpoints
        for url in (
            "/api/customer-service/settings?shopName=志高商用设备",
            "/api/customer-service/agent-groups?shopName=志高商用设备",
            "/api/customer-service/exclusions?shopName=志高商用设备",
            "/api/customer-service/insights?shopName=志高商用设备&startDate=2026-12-14&endDate=2026-12-20",
            "/api/customer-service/insights?weeklyDigest=1&shopName=志高商用设备&endDate=2026-12-20",
            "/api/customer-service/insights?action=weekly_digest&shopName=志高商用设备&endDate=2026-12-20",
        ):
            encoded_url = iri_to_uri(url)
            resp = self.client.get(
                encoded_url,
                headers=signed_headers(encoded_url, method="GET"),
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            if "weeklyDigest=1" in url or "action=weekly_digest" in url:
                self.assertEqual(resp.json()["title"], "《24h 慢响应与未转化高频问题榜》")

        # 5. Reader process role rejects writes
        with override_settings(DJANGO_PROCESS_ROLE="customer_service_reader"):
            resp_ro = post_json(
                "/api/customer-service/exclusions",
                {"id": excl_id},
                "cs-exc-del-ro",
                method="DELETE",
            )
            self.assertEqual(resp_ro.status_code, 503)

        # 6. Delete exclusion on writer
        res_del = post_json(
            "/api/customer-service/exclusions",
            {"id": excl_id},
            "cs-exc-del-1",
            method="DELETE",
        )
        self.assertEqual(res_del.status_code, 200)
        self.assertEqual(res_del.json()["deleted"], 1)

    def test_migration_0004_grants_sql_for_postgresql_reader(self) -> None:
        mig = import_module("customer_service.migrations.0004_cs_settings_and_rules")
        executed: list[tuple[str, object]] = []

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                executed.append((str(query), params))

            def fetchone(self):
                return (1,)

        class FakeConn:
            vendor = "postgresql"

            def cursor(self):
                return FakeCursor()

        class FakeSchemaEditor:
            connection = FakeConn()

        mig.grant_reader_select(None, FakeSchemaEditor())
        sql_text = " ".join(str(q) for q, _ in executed)
        self.assertIn("customer_service_shop_settings", sql_text)
        self.assertIn("customer_service_agent_groups", sql_text)
        self.assertIn("customer_service_customer_exclusions", sql_text)
        self.assertIn("teruisi_customer_service_reader", sql_text)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_redos_welcome_patterns_rejected_and_stale_collection_notice(self) -> None:
        from customer_service.errors import CustomerServiceApiError
        from customer_service.metrics_insights import _validate_safe_welcome_pattern

        for dangerous in (r"(a+)+$", r"(.*a)*", r"(a|aa)+", r"a\1", r"(?=abc)"):
            with self.subTest(pattern=dangerous):
                with self.assertRaises(CustomerServiceApiError):
                    _validate_safe_welcome_pattern(dangerous)
                body = json.dumps(
                    {
                        "shopName": "ReDoS测试店",
                        "welcomeStripPatterns": [dangerous],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                resp = self.client.put(
                    "/api/customer-service/settings",
                    data=body,
                    content_type="application/json; charset=utf-8",
                    headers=signed_headers(
                        "/api/customer-service/settings",
                        method="PUT",
                        body=body,
                        request_id=f"redos-{abs(hash(dangerous))}",
                    ),
                )
                self.assertEqual(resp.status_code, 400, resp.content)

        # Safe literal prefix passes
        self.assertEqual(_validate_safe_welcome_pattern("^亲爱的，欢迎光临"), "^亲爱的，欢迎光临")

        # Only old historical conversations exist -> default weekly digest reports noNewConversations instead of anchoring to old date
        _make_conv(key="old-only-1", shop_name="停采测试店", consulted_at="2025-01-10 10:00:00")
        insights = build_weekly_slow_and_unconverted_insights(shop_name="停采测试店")
        self.assertTrue(insights["noNewConversations"])
        self.assertEqual(insights["summary"]["sessions"], 0)
        self.assertIn("近 7 天无新导入客服会话，暂不播报历史旧数据", insights["markdown"])

    def test_robot_faq_does_not_mask_slow_human_response_and_governance_bumps_version(self) -> None:
        from decimal import Decimal
        from customer_service.metrics_insights import apply_shop_governance_to_conversations

        CustomerServiceShopSetting.objects.create(
            shop_name="机器人防掩盖测试店",
            slow_response_secs=30,
            busy_per_agent_threshold=5,
            welcome_strip_patterns=[],
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="机器人防掩盖测试店",
            agent_name="咚咚小助手",
            group_type="robot",
        )
        CustomerServiceAgentGroup.objects.create(
            shop_name="机器人防掩盖测试店",
            agent_name="客服小李",
            group_type="presale",
        )

        # (a) Robot 1s FAQ reply + human 90s reply -> MUST report 90s (NOT 1s!) and flag slow
        conv_mixed = _make_conv(
            key="robot-1s-human-90s",
            shop_name="机器人防掩盖测试店",
            agent="客服小李",
            response_seconds=1.0,
            robot_scope="contains_robot",
            messages=[
                {"sender": "顾客1", "sentAt": "2026-12-18 10:00:00", "content": "保修几年？"},
                {"sender": "咚咚小助手", "sentAt": "2026-12-18 10:00:01", "content": "整机质保一年，核心部件三年。"},
                {"sender": "客服小李", "sentAt": "2026-12-18 10:01:30", "content": "您好，全国联保上门维修。"},
            ],
        )
        recalc_mixed = recalculate_conversation_metrics(conv_mixed)
        self.assertEqual(recalc_mixed["firstResponseSeconds"], 90.0)
        self.assertEqual(recalc_mixed["robotScope"], "contains_robot")
        self.assertTrue(recalc_mixed["isSlowResponse"])

        # Pure-robot conversation with no human reply falls back to robot reply time
        conv_robot_only = _make_conv(
            key="pure-robot-4s",
            shop_name="机器人防掩盖测试店",
            agent="咚咚小助手",
            response_seconds=4.0,
            robot_scope="robot_only",
            messages=[
                {"sender": "顾客1", "sentAt": "2026-12-18 10:05:00", "content": "支持开票吗？"},
                {"sender": "咚咚小助手", "sentAt": "2026-12-18 10:05:04", "content": "支持增值税专票和普票。"},
            ],
        )
        recalc_robot = recalculate_conversation_metrics(conv_robot_only)
        self.assertEqual(recalc_robot["firstResponseSeconds"], 4.0)
        self.assertEqual(recalc_robot["robotScope"], "robot_only")
        self.assertFalse(recalc_robot["isSlowResponse"])

        # (b) apply_shop_governance_to_conversations updates response_seconds and increments conv.version
        orig_mixed_ver = conv_mixed.version
        orig_robot_ver = conv_robot_only.version
        updated = apply_shop_governance_to_conversations("机器人防掩盖测试店")
        self.assertEqual(updated, 1)

        conv_mixed.refresh_from_db()
        conv_robot_only.refresh_from_db()
        self.assertEqual(conv_mixed.response_seconds, Decimal("90.000"))
        self.assertEqual(conv_mixed.version, orig_mixed_ver + 1)
        # Unchanged pure-robot conversation keeps its original version
        self.assertEqual(conv_robot_only.version, orig_robot_ver)
