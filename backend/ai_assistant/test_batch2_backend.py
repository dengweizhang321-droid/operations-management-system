from __future__ import annotations

from django.test import SimpleTestCase, TestCase

from finance.models import FinanceTarget
from finance.target_service import list_targets
from inventory.consumers import validate_consumer_request as validate_inventory_consumer
from netshop.promotion_diagnostic import SUPPORTED_SHOPS
from products.consumers import validate_consumer_request as validate_products_consumer


class Batch2ConsumerValidationTests(SimpleTestCase):
    def test_inventory_health_accepts_optional_offset_and_keeps_legacy_payload_valid(self):
        legacy = validate_inventory_consumer({
            "operation": "inventory_health",
            "warehouse": None,
            "category": None,
            "status": None,
            "query": None,
            "limit": 20,
        })
        self.assertEqual(legacy["offset"], 0)
        paged = validate_inventory_consumer({
            "operation": "inventory_health",
            "warehouse": "广东仓",
            "category": None,
            "status": "urgent",
            "query": None,
            "limit": 10,
            "offset": 20,
        })
        self.assertEqual(paged["offset"], 20)

    def test_product_performance_accepts_custom_dates_and_page_while_keeping_legacy_valid(self):
        legacy = validate_products_consumer({
            "operation": "product_performance",
            "days": 30,
            "category": None,
            "query": None,
            "sortBy": "netSalesCents",
            "direction": "desc",
            "limit": 20,
        })
        self.assertIsNone(legacy["startDate"])
        self.assertEqual(legacy["page"], 1)

        custom = validate_products_consumer({
            "operation": "product_performance",
            "days": 30,
            "category": "制冰机",
            "query": None,
            "sortBy": "grossProfitCents",
            "direction": "desc",
            "limit": 15,
            "startDate": "2026-09-01",
            "endDate": "2026-09-30",
            "page": 3,
        })
        self.assertEqual(custom["startDate"], "2026-09-01")
        self.assertEqual(custom["endDate"], "2026-09-30")
        self.assertEqual(custom["page"], 3)

    def test_promotion_diagnostic_supported_shops_loads_multiple_jd_stores(self):
        self.assertIn("志高商用设备旗舰店", SUPPORTED_SHOPS)
        self.assertIn("志高切肉机旗舰店", SUPPORTED_SHOPS)
        self.assertNotIn("其他未接入店铺", SUPPORTED_SHOPS)


class Batch2FinanceTargetFilterTests(TestCase):
    def test_list_targets_filters_by_period_platform_shop_and_manager(self):
        FinanceTarget.objects.create(
            id="t-1", period_type="month", period_key="2026-10", platform="京东",
            shop_name="志高商用设备旗舰店", category="", manager="张三",
            sales_target_cents=1_000_000, profit_target_cents=100_000,
            gross_margin_bps=3000, small_margin_bps=1000,
            inventory_cleanup_target_cents=0, promotion_fee_ratio_bps=600,
            stagnant_inventory_target_cents=0, version=1,
            created_at="2026-10-01T00:00:00Z", updated_at="2026-10-01T00:00:00Z",
        )
        FinanceTarget.objects.create(
            id="t-2", period_type="month", period_key="2026-10", platform="天猫",
            shop_name="天猫旗舰店", category="", manager="李四",
            sales_target_cents=2_000_000, profit_target_cents=200_000,
            gross_margin_bps=3200, small_margin_bps=1200,
            inventory_cleanup_target_cents=0, promotion_fee_ratio_bps=500,
            stagnant_inventory_target_cents=0, version=1,
            created_at="2026-10-01T00:00:00Z", updated_at="2026-10-01T00:00:00Z",
        )
        filtered = list_targets(
            1, 20, period_type="month", period_key="2026-10",
            platform="京东", shop_name="志高商用设备旗舰店", manager="张三",
        )
        self.assertEqual(filtered["pagination"]["total"], 1)
        self.assertEqual(filtered["items"][0]["id"], "t-1")
