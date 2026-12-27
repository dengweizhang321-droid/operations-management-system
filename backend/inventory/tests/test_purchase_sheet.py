"""Unit tests for Step 6-3 read-only purchase sheet generator & disabled Jackyun adapter."""
from __future__ import annotations

from unittest.mock import patch
import uuid

from django.test import RequestFactory, TestCase
from django.utils import timezone

from inventory import guangdong as gd, query as inv_query, views as inv_views
from inventory.errors import InventoryApiError
from inventory.models import (
    GuangdongMonitorItem,
    InventoryBulkHold,
    InventoryImportBatch,
    InventoryOperatingSettings,
    InventoryStockLine,
    InventoryWriteAuthority,
    ReplenishmentPlanItem,
)
from inventory.purchase_sheet import (
    JACKYUN_DISABLED_MESSAGE,
    JACKYUN_PURCHASE_WRITE_ENABLED,
    build_purchase_sheet,
    build_purchase_sheet_from_records,
    jackyun_purchase_write_adapter,
)
from sales.auth import Principal
from sales.models import ErpProductMaster
from sales.tests.factories import TEST_SECRET, signed_headers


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

    def test_truncated_flag_set_when_recommendations_exceed_returned_slice(self):
        overview = {
            "sync": {"inventoryAsOf": "2026-12-26"},
            "metrics": {"recommendationsSuppressed": False, "recommendationCount": 52, "qualityIssues": []},
            "recommendations": [
                {"productCode": "ZG-1", "supplier": "供应商A", "warehouse": "广东仓", "suggestedQuantity": 10, "unitCostCents": 1000}
            ],
        }
        sheet = build_purchase_sheet_from_records(overview, hold_codes=set())
        self.assertTrue(sheet["truncated"])


class PurchaseSheetIntegrationTests(TestCase):
    """Real integration tests hitting inventory_overview, guangdong.monitor & purchase_sheet_view."""

    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.uuid4(),
            cutover_id="ps-int",
            migration_verify_run_id="ps-int-verify",
            activated_at=timezone.now(),
        )
        InventoryOperatingSettings.objects.update_or_create(
            id=1,
            defaults={
                "target_days": 30,
                "critical_days": 7,
                "slow_days": 90,
                "stagnant_days": 180,
                "auto_replenishment": True,
                "inventory_alert": True,
                "allow_negative_inventory": False,
                "updated_by": "test",
            },
        )
        self.today = timezone.localdate()
        self.admin = Principal(email="ps-admin@example.invalid", display_name="Admin", role="admin", scope=None)
        self.operator = Principal(email="ps-op@example.invalid", display_name="Op", role="operator", scope=None)
        self.viewer = Principal(email="ps-viewer@example.invalid", display_name="Viewer", role="viewer", scope=None)
        self.scoped_op = Principal(
            email="ps-scoped@example.invalid",
            display_name="ScopedOp",
            role="operator",
            scope={"warehouses": ["广东仓"], "channels": [], "platforms": []},
        )
        for code, name, supplier in (
            ("ZG-INT-1", "测试机1", "供应商甲"),
            ("ZG-INT-2", "测试机2", "供应商乙"),
        ):
            ErpProductMaster.objects.create(
                product_code=code,
                product_name=name,
                specification="标准款",
                supplier=supplier,
                source_row_number=1,
                last_import_batch_id="ps-int",
                created_at="",
                updated_at="",
            )
        batch = InventoryImportBatch.objects.create(
            id="ps-stock-batch",
            dataset="stock",
            source="test",
            file_name="ps.xlsx",
            file_size_bytes=1,
            file_hash="1" * 64,
            raw_file_hash="2" * 64,
            content_hash="3" * 64,
            scope_key="ps",
            sheet_name="stock",
            snapshot_date=self.today,
            status="completed",
            completed_at=timezone.now(),
        )
        InventoryStockLine.objects.create(
            batch_id=batch.id,
            row_key="r1",
            source_row_number=1,
            snapshot_date=self.today,
            warehouse="广东仓",
            product_code="ZG-INT-1",
            product_name="测试机1",
            supplier="供应商甲",
            available_quantity=5,
            in_transit_quantity=0,
            unit_cost_cents=12000,
            warehouse_type="owned",
            warehouse_category="guangdong",
            include_in_inventory=True,
        )
        InventoryStockLine.objects.create(
            batch_id=batch.id,
            row_key="r2",
            source_row_number=2,
            snapshot_date=self.today,
            warehouse="京东仓",
            product_code="ZG-INT-2",
            product_name="测试机2",
            supplier="供应商乙",
            available_quantity=2,
            in_transit_quantity=0,
            unit_cost_cents=8000,
            warehouse_type="jd_rdc",
            warehouse_category="jd",
            include_in_inventory=True,
        )
        GuangdongMonitorItem.objects.create(
            product_code="ZG-INT-1",
            active=True,
            lead_days_override=10,
            buffer_days_override=7,
            buyer_override="王采购",
            updated_by="test",
        )
        self.factory = RequestFactory()

    def _mock_overview_sales_payload(self):
        return {
            "asOfDate": self.today.isoformat(),
            "dataStartDate": (self.today.replace(day=1) if self.today.day > 1 else self.today).isoformat(),
            "truncated": False,
            "rows": [
                {
                    "productCode": "ZG-INT-1",
                    "warehouseKey": gd._warehouse_key("广东仓"),
                    "salesQuantity": 300,
                },
                {
                    "productCode": "ZG-INT-2",
                    "warehouseKey": gd._warehouse_key("京东仓"),
                    "salesQuantity": 200,
                },
            ],
        }

    def _mock_gd_sales_payload(self):
        return {
            "asOfDate": self.today.isoformat(),
            "dataStartDate": (self.today.replace(day=1) if self.today.day > 1 else self.today).isoformat(),
            "truncated": False,
            "rows": [
                {
                    "productCode": "ZG-INT-1",
                    "warehouseKey": gd._warehouse_key("广东仓"),
                    "sales7dQuantity": 70,
                    "sales15dQuantity": 150,
                    "sales30dQuantity": 300,
                    "sales90dQuantity": 900,
                },
            ],
        }

    def test_build_purchase_sheet_real_overview_gd_and_warehouse_filter(self):
        ov_sales = self._mock_overview_sales_payload()
        gd_sales = self._mock_gd_sales_payload()
        with (
            patch.object(inv_query, "_sales_query", return_value=ov_sales),
            patch.object(inv_query, "_sales_revision", return_value="1"),
            patch.object(gd, "_sales_query", return_value=gd_sales),
            patch.object(gd, "_sales_revision", return_value="1"),
        ):
            full = build_purchase_sheet(self.admin, {})
            self.assertFalse(full["suppressed"])
            self.assertFalse(full["truncated"])
            self.assertEqual(full["summary"]["itemCount"], 2)
            self.assertEqual(full["summary"]["supplierCount"], 2)
            gd_item = next(i for g in full["groups"] for i in g["items"] if i["productCode"] == "ZG-INT-1")
            self.assertEqual(gd_item["buyer"], "王采购")

            only_gd = build_purchase_sheet(self.admin, {"warehouse": "广东仓"})
            codes = [i["productCode"] for g in only_gd["groups"] for i in g["items"]]
            self.assertEqual(codes, ["ZG-INT-1"])

    def test_gd_monitor_bad_request_not_silently_swallowed(self):
        ov_sales = self._mock_overview_sales_payload()
        with (
            patch.object(inv_query, "_sales_query", return_value=ov_sales),
            patch.object(inv_query, "_sales_revision", return_value="1"),
            patch.object(gd, "_sales_query", return_value=self._mock_gd_sales_payload()),
            patch.object(gd, "_sales_revision", return_value="1"),
            patch.object(gd, "monitor", side_effect=InventoryApiError("bad params", status=400, code="invalid_request")),
        ):
            with self.assertRaises(InventoryApiError) as err:
                build_purchase_sheet(self.admin, {})
            self.assertEqual(err.exception.code, "invalid_request")

    def test_purchase_sheet_view_permissions_and_response(self):
        ov_sales = self._mock_overview_sales_payload()
        gd_sales = self._mock_gd_sales_payload()
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}):
            url = "/api/inventory/purchase-sheet"
            # viewer -> 403
            resp_v = self.client.get(
                url,
                headers=signed_headers(url, role="viewer", scope=None, email=self.viewer.email, display_name=self.viewer.display_name),
            )
            self.assertEqual(resp_v.status_code, 403)

            # scoped operator -> 403
            resp_s = self.client.get(
                url,
                headers=signed_headers(url, role="operator", scope=self.scoped_op.scope, email=self.scoped_op.email, display_name=self.scoped_op.display_name),
            )
            self.assertEqual(resp_s.status_code, 403)

            # unscoped operator -> 200 with real overview + guangdong + warehouse filter
            filtered_url = "/api/inventory/purchase-sheet?warehouse=%E5%B9%BF%E4%B8%9C%E4%BB%93"
            with (
                patch.object(inv_query, "_sales_query", return_value=ov_sales),
                patch.object(inv_query, "_sales_revision", return_value="1"),
                patch.object(gd, "_sales_query", return_value=gd_sales),
                patch.object(gd, "_sales_revision", return_value="1"),
            ):
                resp = self.client.get(
                    filtered_url,
                    headers=signed_headers(filtered_url, role="operator", scope=None, email=self.operator.email, display_name=self.operator.display_name),
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                data = resp.json()
                self.assertEqual([i["productCode"] for g in data["groups"] for i in g["items"]], ["ZG-INT-1"])
