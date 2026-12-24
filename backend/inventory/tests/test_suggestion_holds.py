from __future__ import annotations

from datetime import timedelta
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import guangdong as gd
from inventory import query
from inventory.errors import InventoryApiError
from inventory.models import (
    GuangdongMonitorItem,
    InventoryImportBatch,
    InventoryOperatingSettings,
    InventoryStockLine,
    InventoryWriteAuthority,
)
from inventory.pi_business import prepare
from inventory.read_cache import cache
from sales.auth import Principal
from sales.models import ErpProductMaster


class SuggestionHoldRuleTests(SimpleTestCase):
    def test_low_evidence_boundaries(self) -> None:
        hold = lambda suggested, sales, days: query._suggestion_hold(suggested, sales, days, None)[0]
        self.assertEqual(hold(30, 1, 1), "manual_review")
        self.assertEqual(hold(30, 3, 6), "manual_review")
        self.assertIsNone(hold(30, 3, 7))
        self.assertIsNone(hold(30, 4, 1))
        # 零销量走 90 天历史兜底，不是由一两件放大出来的。
        self.assertIsNone(hold(3, 0, 1))
        self.assertIsNone(hold(3, None, 1))
        self.assertIsNone(hold(0, 1, 1))
        self.assertIsNone(hold(None, 1, 1))

    def test_manual_status_stops_only_when_it_is_not_a_shortage(self) -> None:
        for risk, expected in (
            ("healthy", "manual_stop"), ("stale", "manual_stop"), ("unknown", "manual_stop"),
            ("no_stock", None), ("urgent", None), ("warning", None), (None, None),
        ):
            with self.subTest(risk=risk):
                kind, note = query._suggestion_hold(72, 60, 30, {"riskOverride": risk, "riskReasonOverride": "清完下架"})
                self.assertEqual(kind, expected)
                if expected:
                    self.assertIn("清完下架", note)


class SuggestionHoldOverviewTests(TestCase):
    """End to end through the overview, plan sources and the AI draft entry."""

    SALES = {"STOPPED": (60, 14), "SHORT": (60, 14), "NOLEAD": (90, 21), "THIN": (1, 0), "PLENTY": (30, 7)}
    STOCK = {"STOPPED": 0, "SHORT": 0, "NOLEAD": 9, "THIN": 0, "PLENTY": 90}

    def setUp(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.uuid4(), cutover_id="hold-test",
            migration_verify_run_id="hold-test-verify", activated_at=timezone.now(),
        )
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True)
        self.principal = Principal(email="hold@example.invalid", display_name="Test", role="admin", scope=None)
        self.today = timezone.localdate()
        InventoryImportBatch.objects.create(
            id="hold-stock", dataset="stock", source="test", file_name="t.xlsx", file_size_bytes=1,
            file_hash="a" * 64, raw_file_hash="b" * 64, content_hash="c" * 64, scope_key="test",
            sheet_name="t", snapshot_date=self.today, status="completed", completed_at=timezone.now(),
        )
        for code, available in self.STOCK.items():
            ErpProductMaster.objects.create(
                product_code=code, product_name=code, specification=code, supplier="供应商甲",
                source_row_number=1, last_import_batch_id="t", created_at="", updated_at="",
            )
            InventoryStockLine.objects.create(
                batch_id="hold-stock", row_key=code, source_row_number=1, snapshot_date=self.today,
                warehouse="广东仓", product_code=code, product_name=code, available_quantity=available, unit_cost_cents=500,
            )
        GuangdongMonitorItem.objects.create(
            product_code="STOPPED", risk_override="healthy", risk_reason_override="清库存，清完下架", updated_by="t",
        )

    def overview_sales(self, _principal, body):
        if body["operation"] == "freshness":
            return {"asOfDate": self.today.isoformat(), "dataStartDate": (self.today - timedelta(days=200)).isoformat()}
        return {"truncated": False, "rows": [
            {"productCode": code, "warehouseKey": query._warehouse_key("广东仓"), "salesQuantity": s30, "sales7dQuantity": s7}
            for code, (s30, s7) in self.SALES.items() if code in body["productCodes"]
        ]}

    def monitor_sales(self, _principal, body):
        return {
            "asOfDate": self.today.isoformat(), "dataStartDate": (self.today - timedelta(days=120)).isoformat(), "truncated": False,
            "rows": [
                {"productCode": code, "warehouseKey": gd._warehouse_key("广东仓"), "sales7dQuantity": s7,
                 "sales15dQuantity": s7, "sales30dQuantity": s30, "sales90dQuantity": s30}
                for code, (s30, s7) in self.SALES.items() if code in body["productCodes"]
            ],
        }

    def run_with_sources(self, action):
        with (
            patch.object(query, "_sales_query", side_effect=self.overview_sales),
            patch.object(gd, "_sales_query", side_effect=self.monitor_sales),
            patch.object(query, "_stockout_days_map", return_value={("THIN", "广东仓"): (29, 7)}),
        ):
            return action()

    def test_overview_holds_and_status(self) -> None:
        result = self.run_with_sources(lambda: query.inventory_overview(self.principal, {"view": "full"}))
        items = {item["productCode"]: item for item in result["items"]}
        self.assertFalse(result["quality"]["recommendationsSuppressed"])

        stopped = items["STOPPED"]
        self.assertEqual((stopped["suggestedQuantity"], stopped["suggestionHold"]), (None, "manual_stop"))
        self.assertEqual(stopped["statusLabel"], "库存健康")
        self.assertIn("清库存，清完下架", stopped["reason"])

        thin = items["THIN"]
        self.assertEqual((thin["suggestedQuantity"], thin["suggestionHold"]), (None, "manual_review"))
        self.assertEqual(thin["status"], "no_stock")
        self.assertIn("需人工判断", thin["reason"])

        # 9 件、日均 3 件、没有生产周期：按通用天数是紧急补货，不是积压。
        no_lead = items["NOLEAD"]
        self.assertEqual((no_lead["status"], no_lead["statusLabel"], no_lead["suggestedQuantity"]), ("urgent", "紧急补货", 81))
        self.assertIn("供应商生产周期待设置", no_lead["reason"])
        self.assertEqual((items["PLENTY"]["status"], items["PLENTY"]["suggestedQuantity"]), ("healthy", 0))
        self.assertEqual((items["SHORT"]["suggestedQuantity"], items["SHORT"]["suggestionHold"]), (60, None))

        self.assertEqual([item["productCode"] for item in result["recommendations"]], ["NOLEAD", "SHORT"])
        self.assertEqual(result["metrics"]["recommendationCount"], 2)
        self.assertEqual(result["manualReview"]["total"], 1)
        self.assertEqual([item["productCode"] for item in result["manualReview"]["items"]], ["THIN"])
        samples = {sample["productCode"]: sample for sample in result["mapping"]["samples"]}
        self.assertEqual((samples["THIN"]["suggestedQuantity"], samples["THIN"]["manualReviewCount"]), (None, 1))
        self.assertEqual(samples["STOPPED"]["manualReviewCount"], 0)

    def test_guangdong_monitor_keeps_its_own_rule(self) -> None:
        risks = self.run_with_sources(lambda: gd.overview_risks(self.principal, ["NOLEAD"]))
        self.assertEqual(risks["NOLEAD"]["risk"], "unknown")

    def test_switch_off_hides_review_list(self) -> None:
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=False)
        cache.clear()
        result = self.run_with_sources(lambda: query.inventory_overview(self.principal, {"view": "full"}))
        self.assertEqual((result["recommendations"], result["manualReview"]), ([], {"total": 0, "items": []}))
        self.assertTrue(all(sample["manualReviewCount"] == 0 for sample in result["mapping"]["samples"]))

    def test_ai_draft_is_refused_with_the_real_reason(self) -> None:
        for code, text in (("STOPPED", "清完下架"), ("THIN", "需人工判断")):
            with self.subTest(code=code), self.assertRaisesRegex(InventoryApiError, text):
                self.run_with_sources(lambda: prepare({"warehouse": "广东仓", "productCode": code, "plannedQuantity": 5}, self.principal))
