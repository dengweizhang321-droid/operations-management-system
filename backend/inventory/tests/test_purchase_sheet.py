"""Unit tests for Step 6-3 read-only purchase sheet generator & disabled Jackyun adapter."""
from __future__ import annotations

from django.test import TestCase

from inventory.models import InventoryBulkHold, ReplenishmentPlanItem
from inventory.purchase_sheet import (
    JACKYUN_DISABLED_MESSAGE,
    JACKYUN_PURCHASE_WRITE_ENABLED,
    build_purchase_sheet_from_records,
    jackyun_purchase_write_adapter,
)


class PurchaseSheetTests(TestCase):
    def test_groups_by_supplier_marks_missing_price_and_excludes_holds_and_reviews(self):
        # Seed a mock legacy replenishment plan row and verify zero mutations.
        plan = ReplenishmentPlanItem.objects.create(
            id="legacy-plan-001",
            source_batch_id="batch-legacy",
            product_code="ZG-LEGACY",
            product_name="旧计划货品",
            supplier="供应商A",
            warehouse="广东仓",
            suggested_quantity=10,
            planned_quantity=10,
            status="confirmed",
        )
        InventoryBulkHold.objects.create(
            warehouse_type="own_warehouse",
            shop_name="",
            sku_code="ZG-HOLD",
            product_code="ZG-HOLD",
            hold_reason="manual_hold",
            active=True,
        )

        overview = {
            "sync": {"inventoryAsOf": "2026-12-26", "salesThrough": "2026-12-25"},
            "metrics": {"recommendationsSuppressed": False, "qualityIssues": []},
            "recommendations": [
                {
                    "productCode": "ZG-A1",
                    "productName": "咖啡机A1",
                    "specification": "双头",
                    "warehouse": "广东仓",
                    "supplier": "供应商A",
                    "suggestedQuantity": 10,
                    "unitCostCents": 150000,
                    "status": "urgent",
                },
                {
                    "productCode": "ZG-A2",
                    "productName": "咖啡机A2",
                    "specification": "单头",
                    "warehouse": "广东仓",
                    "supplier": "供应商A",
                    "suggestedQuantity": 5,
                    "unitCostCents": None,  # missing price MUST be 待核, not 0
                    "status": "warning",
                },
                {
                    "productCode": "ZG-B1",
                    "productName": "制冰机B1",
                    "warehouse": "京东仓",
                    "supplier": "供应商B",
                    "suggestedQuantity": 20,
                    "unitCostCents": 80000,
                    "status": "no_stock",
                },
                {
                    "productCode": "ZG-HOLD",
                    "productName": "停备货品",
                    "warehouse": "广东仓",
                    "supplier": "供应商B",
                    "suggestedQuantity": 99,
                    "unitCostCents": 50000,
                    "status": "urgent",
                },
                {
                    "productCode": "ZG-REV",
                    "productName": "待复核品",
                    "warehouse": "广东仓",
                    "supplier": "供应商B",
                    "suggestedQuantity": 30,
                    "unitCostCents": 50000,
                    "suggestionHold": "manual_review",
                    "status": "urgent",
                },
            ],
            "reviewItems": [],
        }
        sheet = build_purchase_sheet_from_records(
            overview,
            guangdong_rows=[{"productCode": "ZG-A1", "risk": "urgent", "riskLabel": "紧急补货", "buyer": "张三"}],
        )

        self.assertFalse(sheet["suppressed"])
        self.assertFalse(sheet["legacyPlansModified"])
        self.assertEqual(sheet["summary"]["supplierCount"], 2)
        self.assertEqual(sheet["summary"]["itemCount"], 3)
        self.assertEqual(sheet["summary"]["totalQuantity"], 35)
        self.assertEqual(sheet["summary"]["estimatedKnownAmountCents"], 10 * 150000 + 20 * 80000)
        self.assertEqual(sheet["summary"]["missingPriceItemCount"], 1)
        self.assertFalse(sheet["summary"]["priceComplete"])
        self.assertEqual(sheet["excluded"]["manualHoldCount"], 1)
        self.assertEqual(sheet["excluded"]["manualReviewCount"], 1)

        sup_a = next(g for g in sheet["groups"] if g["supplier"] == "供应商A")
        self.assertEqual(sup_a["itemCount"], 2)
        self.assertEqual(sup_a["totalQuantity"], 15)
        self.assertEqual(sup_a["missingPriceItemCount"], 1)
        missing_item = next(i for i in sup_a["items"] if i["productCode"] == "ZG-A2")
        self.assertEqual(missing_item["priceStatus"], "待核")
        self.assertIsNone(missing_item["unitCostCents"])
        self.assertIsNone(missing_item["estimatedAmountCents"])
        self.assertIn("待核", sheet["text"])
        self.assertIn("供应商A", sheet["text"])
        self.assertIn("供应商B", sheet["text"])

        # Legacy plan strictly untouched
        plan.refresh_from_db()
        self.assertEqual(ReplenishmentPlanItem.objects.count(), 1)
        self.assertEqual(plan.planned_quantity, 10)
        self.assertEqual(plan.status, "confirmed")

    def test_suppressed_recommendations_return_empty_groups(self):
        overview = {
            "sync": {"inventoryAsOf": "2026-12-26"},
            "metrics": {
                "recommendationsSuppressed": True,
                "qualityIssues": [{"code": "AUTO_REPLENISHMENT_DISABLED", "severity": "blocking", "message": "已关闭自动补货"}],
            },
            "recommendations": [
                {"productCode": "ZG-X", "supplier": "供应商X", "suggestedQuantity": 100, "unitCostCents": 1000}
            ],
        }
        sheet = build_purchase_sheet_from_records(overview, hold_codes=set())
        self.assertTrue(sheet["suppressed"])
        self.assertEqual(sheet["summary"]["itemCount"], 0)
        self.assertEqual(sheet["summary"]["totalQuantity"], 0)
        self.assertEqual(sheet["groups"], [])
        self.assertIn("已暂停生成精确采购建议", sheet["text"])

    def test_jackyun_adapter_disabled_by_default(self):
        self.assertFalse(JACKYUN_PURCHASE_WRITE_ENABLED)
        res = jackyun_purchase_write_adapter({"summary": {"supplierCount": 2}})
        self.assertFalse(res["ok"])
        self.assertFalse(res["enabled"])
        self.assertFalse(res["externalWritePerformed"])
        self.assertEqual(res["message"], JACKYUN_DISABLED_MESSAGE)
