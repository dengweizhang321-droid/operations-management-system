from __future__ import annotations

from datetime import date, timedelta
import importlib
import json
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import bulk_hold, plans, selfop_restock_gates
from inventory.errors import InventoryApiError
from inventory.jd_logistics import SELF_OPERATED_KIND
from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment
from inventory.models import (
    InventoryAgeLine,
    InventoryBulkHold,
    InventoryImportBatch,
    InventoryWriteAuthority,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
)
from inventory.tests.test_dingtalk_group_message import FakeGroupGateway
from inventory.tests.test_dingtalk_sync import FakeDws
from inventory.dingtalk_sync import DingTalkReplenishmentGateway, DwsCli
from inventory.tmall_warehouse_models import TmallWarehouseBatch
from sales.tests.factories import TEST_SECRET, signed_headers


def _activate_authority() -> None:
    InventoryWriteAuthority.objects.filter(id=1).update(
        status="postgres",
        authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        cutover_id="inventory-m7-test-cutover",
        migration_verify_run_id="inventory-apply-" + "7" * 32,
        activated_at=timezone.now(),
    )


def _seed_three_snapshots(*, own_day: date, tmall_day: date, jd_day: date) -> None:
    InventoryImportBatch.objects.create(
        id=f"own-{uuid.uuid4().hex[:12]}",
        dataset="stock",
        source="test",
        file_name="own.xlsx",
        file_size_bytes=100,
        file_hash=uuid.uuid4().hex * 2,
        raw_file_hash=uuid.uuid4().hex * 2,
        content_hash=uuid.uuid4().hex * 2,
        scope_key="own-scope",
        sheet_name="库存",
        snapshot_date=own_day,
        status="completed",
        completed_at=timezone.now(),
    )
    TmallWarehouseBatch.objects.create(
        id=uuid.uuid4().hex,
        owner="tmall-main",
        snapshot_date=tmall_day,
        raw_file_hash="a" * 64,
        content_hash="b" * 64,
        file_name="tmall.xlsx",
        row_count=1,
        status="completed",
        scope_revision=1,
        actor="test@example.invalid",
    )
    dept, _ = JdLogisticsDepartment.objects.get_or_create(
        id="selfop_fssmst",
        defaults={
            "name": "志高商用自营",
            "business_unit_code": "selfop_fssmst",
            "updated_by": "test@example.invalid",
        },
    )
    JdLogisticsBatch.objects.create(
        id=uuid.uuid4().hex,
        department=dept,
        source_kind=SELF_OPERATED_KIND,
        range_start=jd_day,
        range_end=jd_day + timedelta(days=1),
        raw_file_hash="c" * 64,
        content_hash="d" * 64,
        file_name="selfop.xlsx",
        row_count=1,
        status="imported",
        scope_revision=1,
        origin="manual",
        actor="test@example.invalid",
    )


class FourGateFormulaTests(SimpleTestCase):
    def test_exact_four_gate_formula_and_strict_less_than_boundary(self) -> None:
        # U = 10 + 5 = 15, E = 7, F = 14, H = 30
        # Gate 2: CEIL(60 * 7 / 7 - 15) - 1 = 45 - 1 = 44  (15 + 44 = 59 < 60)
        # Gate 3: CEIL(50 * 14 / 14 - 15) - 1 = 35 - 1 = 34 (15 + 34 = 49 < 50)
        # Gate 4: CEIL(45 * 30 / 30 - 15) - 1 = 30 - 1 = 29 (15 + 29 = 44 < 45)
        # Gate 1 (4w avg = 1.0): INT(1.0 * 45 - 15) = 30
        # Min is Gate 4 = 29.
        res = selfop_restock_gates.compute_four_gate_cap(
            stock=10,
            in_transit=5,
            outbound_7d=7,
            outbound_14d=14,
            outbound_28d=28,
            outbound_30d=30,
        )
        self.assertEqual(res["u"], 15)
        self.assertEqual(res["gate1"], 30)
        self.assertEqual(res["gate2"], 44)
        self.assertEqual(res["gate3"], 34)
        self.assertEqual(res["gate4"], 29)
        self.assertEqual(res["cap"], 29)
        self.assertEqual(res["limitingGate"], "gate4_30d_lt_45")

    def test_fractional_ceil_minus_one_and_zero_window_skips_keep_fallback(self) -> None:
        # E = 0, F = 0, H = 0 -> Gates 2/3/4 skipped; Gate 1 fallback remains active!
        zero_res = selfop_restock_gates.compute_four_gate_cap(
            stock=5,
            in_transit=0,
            outbound_7d=0,
            outbound_14d=0,
            outbound_30d=0,
            four_window_avg_daily=0.2,
        )
        self.assertIsNone(zero_res["gate2"])
        self.assertIsNone(zero_res["gate3"])
        self.assertIsNone(zero_res["gate4"])
        self.assertEqual(zero_res["gate1"], 4)  # INT(0.2 * 45 - 5) = 4
        self.assertEqual(zero_res["cap"], 4)

        # Fractional bound: E = 5, U = 0 -> 60 * 5 / 7 = 42.857... -> CEIL(42.857) - 1 = 43 - 1 = 42
        frac_res = selfop_restock_gates.compute_four_gate_cap(
            stock=0,
            in_transit=0,
            outbound_7d=5,
            outbound_14d=0,
            outbound_30d=0,
            four_window_avg_daily=2.0,
        )
        self.assertEqual(frac_res["gate2"], 42)
        self.assertEqual(frac_res["cap"], 42)

    def test_negative_cap_clamps_to_zero(self) -> None:
        res = selfop_restock_gates.compute_four_gate_cap(
            stock=100,
            in_transit=20,
            outbound_7d=7,
            outbound_14d=14,
            outbound_28d=28,
            outbound_30d=30,
        )
        self.assertLess(res["rawCap"], 0)
        self.assertEqual(res["cap"], 0)

    def test_hold_and_stop_inbound_with_gap_alerts(self) -> None:
        rows = [
            {
                "skuCode": "SKU-HELD",
                "productName": "停补品",
                "availableQuantity": 2,
                "inTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 30,
            },
            {
                "skuCode": "SKU-STOP",
                "productName": "售完即止品",
                "availableQuantity": 1,
                "inTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 30,
                "sellOutOnly": "是",
            },
            {
                "skuCode": "SKU-OK",
                "productName": "正常补货品",
                "availableQuantity": 5,
                "inTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 30,
                "requestedQuantity": 100,
            },
        ]
        res = selfop_restock_gates.evaluate_selfop_restock(rows, held_skus={"SKU-HELD"})
        by_sku = {item["skuCode"]: item for item in res["items"]}
        self.assertEqual(by_sku["SKU-HELD"]["capQuantity"], 0)
        self.assertEqual(by_sku["SKU-HELD"]["plannedQuantity"], 0)
        self.assertEqual(by_sku["SKU-HELD"]["decision"], "held")

        self.assertEqual(by_sku["SKU-STOP"]["capQuantity"], 0)
        self.assertEqual(by_sku["SKU-STOP"]["plannedQuantity"], 0)
        self.assertEqual(by_sku["SKU-STOP"]["decision"], "stop_inbound")
        self.assertEqual(len(res["stopInboundWithGap"]), 1)
        self.assertEqual(res["stopInboundWithGap"][0]["skuCode"], "SKU-STOP")
        self.assertGreater(res["stopInboundWithGap"][0]["uncappedGapQuantity"], 0)

        # Gate 4 = CEIL(45*30/30 - 5) - 1 = 39; requested 100 is capped to 39
        self.assertEqual(by_sku["SKU-OK"]["capQuantity"], 39)
        self.assertEqual(by_sku["SKU-OK"]["plannedQuantity"], 39)
        self.assertEqual(by_sku["SKU-OK"]["decision"], "capped")


class BulkHoldAndAgeLockTests(TestCase):
    def setUp(self) -> None:
        _activate_authority()

    def test_manual_hold_crud_and_partial_unique_release_readd(self) -> None:
        added = bulk_hold.add_holds(
            warehouse_type="jd_self_operated",
            shop_name="志高商用自营",
            items=["100001", {"skuCode": "100002", "productCode": "P-2", "note": "单独备注"}],
            note="人工停补",
            actor_email="op@example.test",
        )
        self.assertEqual(added["createdCount"], 2)
        self.assertEqual(added["skippedCount"], 0)

        dup = bulk_hold.add_holds(
            warehouse_type="jd_self_operated",
            shop_name="志高商用自营",
            items=["100001"],
            actor_email="op@example.test",
        )
        self.assertEqual(dup["createdCount"], 0)
        self.assertEqual(dup["skipped"][0]["reason"], "exists")

        listed = bulk_hold.list_holds(warehouse_type="jd_self_operated")
        self.assertEqual(listed["summary"]["activeCount"], 2)
        hold_id = listed["items"][0]["id"]

        updated = bulk_hold.update_hold_note(hold_id, "更新后的停补备注", "op@example.test")
        self.assertEqual(updated["item"]["note"], "更新后的停补备注")

        released = bulk_hold.release_holds(hold_ids=[hold_id], actor_email="op@example.test")
        self.assertEqual(released["releasedCount"], 1)
        self.assertEqual(bulk_hold.list_holds(warehouse_type="jd_self_operated")["summary"]["activeCount"], 1)

        # Re-adding the released SKU succeeds while keeping inactive audit row intact.
        readded = bulk_hold.add_holds(
            warehouse_type="jd_self_operated",
            shop_name="志高商用自营",
            items=[listed["items"][0]["skuCode"]],
            actor_email="op@example.test",
        )
        self.assertEqual(readded["createdCount"], 1)
        self.assertEqual(InventoryBulkHold.objects.count(), 3)
        self.assertEqual(InventoryBulkHold.objects.filter(active=True).count(), 2)

    def test_gt_180d_auto_lock_and_151_to_180d_early_warning(self) -> None:
        today = date(2026, 12, 23)
        batch = InventoryImportBatch.objects.create(
            id="age-batch-1",
            dataset="age",
            source="test",
            file_name="age.xlsx",
            file_size_bytes=10,
            file_hash="a" * 64,
            raw_file_hash="a" * 64,
            content_hash="a" * 64,
            scope_key="age-scope",
            sheet_name="库龄",
            snapshot_date=today,
            status="completed",
            completed_at=timezone.now(),
        )
        # >180d -> auto lock
        InventoryAgeLine.objects.create(
            batch_id=batch.id,
            row_key="r1",
            source_row_number=1,
            snapshot_date=today,
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="SKU-185",
            product_name="超180天货品",
            available_quantity=12,
            inventory_age_days=185,
            sales_30d_quantity=0,
            unit_cost_cents=10_000,
        )
        # 151-180d with 0 sales -> early warning (NOT locked!)
        InventoryAgeLine.objects.create(
            batch_id=batch.id,
            row_key="r2",
            source_row_number=2,
            snapshot_date=today,
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="SKU-165-ZERO",
            product_name="临跨线零动销品",
            available_quantity=8,
            inventory_age_days=165,
            sales_30d_quantity=0,
            unit_cost_cents=20_000,
        )
        # Boundary 180d with 0 sales -> early warning (strict >180 for lock)
        InventoryAgeLine.objects.create(
            batch_id=batch.id,
            row_key="r3",
            source_row_number=3,
            snapshot_date=today,
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="SKU-180-BOUNDARY",
            product_name="180天边界品",
            available_quantity=4,
            inventory_age_days=180,
            sales_30d_quantity=0,
            unit_cost_cents=15_000,
        )
        # 165d with positive sales -> neither locked nor zero-sales warning
        InventoryAgeLine.objects.create(
            batch_id=batch.id,
            row_key="r4",
            source_row_number=4,
            snapshot_date=today,
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="SKU-165-ACTIVE",
            product_name="临跨线有动销品",
            available_quantity=10,
            inventory_age_days=165,
            sales_30d_quantity=6,
            unit_cost_cents=10_000,
        )

        res = bulk_hold.evaluate_age_locks_and_warnings(auto_lock=True)
        self.assertEqual(res["newlyLockedCount"], 1)
        self.assertEqual(res["gt180Count"], 1)
        self.assertEqual(res["earlyWarningCount"], 2)
        warn_skus = [w["skuCode"] for w in res["earlyWarnings"]]
        self.assertEqual(warn_skus, ["SKU-180-BOUNDARY", "SKU-165-ZERO"])
        self.assertEqual(res["earlyWarnings"][0]["daysTo180Threshold"], 1)
        self.assertEqual(res["earlyWarnings"][1]["daysTo180Threshold"], 16)

        lock_row = InventoryBulkHold.objects.get(sku_code="SKU-185", active=True)
        self.assertEqual(lock_row.hold_reason, "age_gt_180_lock")

        # Repeat run is idempotent.
        res2 = bulk_hold.evaluate_age_locks_and_warnings(auto_lock=True)
        self.assertEqual(res2["newlyLockedCount"], 0)
        self.assertEqual(res2["alreadyLockedCount"], 1)

    def test_age_rows_omitting_warehouse_type_infers_selfop_from_warehouse_name(self) -> None:
        res = bulk_hold.evaluate_age_locks_and_warnings(
            age_rows=[
                {
                    "skuCode": "SELFOP-185",
                    "productCode": "SELFOP-185",
                    "warehouse": "京东自营仓",
                    "availableQuantity": 5,
                    "inventoryAgeDays": 185,
                    "sales30dQuantity": 0,
                },
                {
                    "skuCode": "SELFOP-165",
                    "productCode": "SELFOP-165",
                    "warehouse": "广州自营大件仓",
                    "availableQuantity": 3,
                    "inventoryAgeDays": 165,
                    "sales30dQuantity": 0,
                },
                {
                    "skuCode": "OWN-185",
                    "productCode": "OWN-185",
                    "warehouse": "广东仓",
                    "availableQuantity": 4,
                    "inventoryAgeDays": 185,
                    "sales30dQuantity": 0,
                },
            ],
            auto_lock=True,
        )
        self.assertEqual(res["newlyLockedCount"], 2)
        self.assertEqual(
            InventoryBulkHold.objects.get(sku_code="SELFOP-185", active=True).warehouse_type,
            "jd_self_operated",
        )
        self.assertEqual(
            InventoryBulkHold.objects.get(sku_code="OWN-185", active=True).warehouse_type,
            "own_warehouse",
        )
        self.assertEqual(res["earlyWarningCount"], 1)
        self.assertEqual(res["earlyWarnings"][0]["warehouseType"], "jd_self_operated")


class SummaryAndDispatchConfirmTests(TestCase):
    def setUp(self) -> None:
        _activate_authority()
        self.today = date(2026, 12, 23)

    def test_0915_summary_fails_closed_when_any_warehouse_snapshot_is_stale(self) -> None:
        # Own & Tmall fresh (yesterday), JD stale (2 days old) -> fail-closed lock!
        _seed_three_snapshots(
            own_day=self.today - timedelta(days=1),
            tmall_day=self.today,
            jd_day=self.today - timedelta(days=2),
        )
        summary = plans.build_0915_replenishment_summary(
            as_of_date=self.today,
            selfop_rows=[
                {
                    "skuCode": "SKU-1",
                    "availableQuantity": 1,
                    "inTransitQuantity": 0,
                    "outbound7dQuantity": 7,
                    "outbound14dQuantity": 14,
                    "outbound28dQuantity": 28,
                    "outbound30dQuantity": 30,
                }
            ],
            age_rows=[],
        )
        self.assertFalse(summary["ok"])
        self.assertTrue(summary["locked"])
        self.assertEqual(summary["lockReason"], "stale_warehouse_snapshots")
        self.assertEqual(summary["staleWarehouses"], ["jd_warehouse"])
        self.assertFalse(summary["canDispatch"])
        self.assertEqual(summary["items"], [])
        self.assertEqual(summary["payloadSha256"], "")

    def test_0915_summary_builds_sha256_bound_payload_with_200pct_anomaly_and_holds(self) -> None:
        _seed_three_snapshots(
            own_day=self.today,
            tmall_day=self.today - timedelta(days=1),
            jd_day=self.today,
        )
        bulk_hold.add_holds(
            warehouse_type="jd_self_operated",
            shop_name="志高商用自营",
            items=["SKU-HELD"],
            actor_email="admin@example.test",
        )
        selfop_rows = [
            {
                "skuCode": "SKU-ANOMALY",
                "productName": "高增异常SKU",
                "shopName": "志高商用自营",
                "supplier": "百轮",
                "buyer": "采购甲",
                # 7d=21 (3/day), 14d=28 (2/day), 28d=28 (1/day), 30d=10 (0.33/day)
                # Gate 4 = CEIL(45*10/30 - 0) - 1 = 14 -> wait: 14 <= 2*10, so test 7d spike vs 30d=10:
                # Actually Gate 4 = CEIL(45*H/30 - U) - 1 = 1.5*H - 1 < 2*H!
                # When can planned > 200% of 30d sales? When 30d sales = 0 (Gate 4 skipped) and 7d/14d/4w > 0!
                "availableQuantity": 0,
                "inTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 0,
            },
            {
                "skuCode": "SKU-HELD",
                "productName": "停补SKU",
                "shopName": "志高商用自营",
                "availableQuantity": 0,
                "inTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 30,
            },
        ]
        summary = plans.build_0915_replenishment_summary(
            as_of_date=self.today,
            selfop_rows=selfop_rows,
            age_rows=[],
        )
        self.assertTrue(summary["ok"])
        self.assertFalse(summary["locked"])
        self.assertTrue(summary["canDispatch"])
        self.assertRegex(str(summary["payloadSha256"]), r"^[0-9a-f]{64}$")
        self.assertEqual(summary["totals"]["skuCount"], 1)
        self.assertEqual(summary["totals"]["anomalyCount"], 1)
        self.assertEqual(summary["anomalies"][0]["skuCode"], "SKU-ANOMALY")
        self.assertTrue(summary["anomalies"][0]["exceeds200Pct"])

    def test_dispatch_confirm_commits_syncs_aitable_and_notifies_buyers_dry_run_and_live(self) -> None:
        _seed_three_snapshots(
            own_day=self.today,
            tmall_day=self.today,
            jd_day=self.today,
        )
        items = [
            {
                "skuCode": "SKU-DISPATCH-1",
                "productCode": "SKU-DISPATCH-1",
                "productName": "测试自营机型",
                "brand": "特睿思",
                "category": "净水设备",
                "supplier": "百轮",
                "warehouse": "广东仓",
                "buyer": "梁家明",
                "operatorName": "胡博",
                "department": "志高项目组",
                "planType": "常规",
                "currentStockQuantity": 3,
                "sales30dQuantity": 30,
                "suggestedQuantity": 12,
                "plannedQuantity": 12,
                "requiresInspection": False,
                "notes": "09:15 自动派单",
            }
        ]
        # 1. Dry-run mode (no external DWS subprocess!)
        dry = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": items, "dryRun": True},
            "admin@example.test",
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["committedCount"], 1)
        self.assertEqual(dry["dingtalkSync"][0]["outcome"], "dry_run")
        self.assertIn("[运营管理系统备货计划ID:", dry["dingtalkSync"][0]["marker"])
        self.assertEqual(dry["groupNotification"]["status"], "dry_run")
        self.assertIn("@梁家明", dry["groupNotification"]["message"])
        self.assertEqual(ReplenishmentPlanItem.objects.filter(status="confirmed").count(), 1)

        # 2. Live dispatch with FakeDws + FakeGroupGateway
        fake_dws = FakeDws()
        sync_gw = DingTalkReplenishmentGateway(fake_dws.target, DwsCli(fake_dws.target, fake_dws))
        group_gw = FakeGroupGateway()
        live = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": items, "dryRun": False},
            "admin@example.test",
            sync_gateway=sync_gw,
            group_gateway=group_gw,
        )
        self.assertTrue(live["ok"])
        self.assertFalse(live["dryRun"])
        self.assertEqual(live["dingtalkSync"][0]["outcome"], "created")
        self.assertEqual(live["groupNotification"]["status"], "delivered")
        self.assertEqual(len(group_gw.sends), 1)
        self.assertIn("@user-梁家明", group_gw.sends[0]["message"])
        self.assertEqual(ReplenishmentGroupDelivery.objects.filter(status="delivered").count(), 1)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_hmac_endpoints_for_bulk_holds_summary_and_dispatch_confirm(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)

        # Unsigned request rejected
        unauth = self.client.post(
            "/api/inventory/replenishment/dispatch-confirm",
            data=json.dumps({"dryRun": True}),
            content_type="application/json",
        )
        self.assertEqual(unauth.status_code, 401)

        # Viewer cannot POST bulk-holds, but can GET
        post_url = "/api/inventory/bulk-holds"
        post_body = json.dumps(
            {"warehouseType": "jd_self_operated", "shopName": "志高商用自营", "skuCodes": ["SKU-HTTP-1"], "note": "测试"},
            ensure_ascii=False,
        )
        viewer_resp = self.client.post(
            post_url,
            data=post_body,
            content_type="application/json",
            headers=signed_headers(post_url, role="viewer", method="POST", body=post_body, request_id="m7-req-1"),
        )
        self.assertEqual(viewer_resp.status_code, 403)

        op_resp = self.client.post(
            post_url,
            data=post_body,
            content_type="application/json",
            headers=signed_headers(post_url, role="operator", method="POST", body=post_body, request_id="m7-req-2"),
        )
        self.assertEqual(op_resp.status_code, 201, op_resp.content)
        self.assertEqual(op_resp.json()["createdCount"], 1)

        get_url = "/api/inventory/bulk-holds?warehouseType=jd_self_operated"
        get_resp = self.client.get(
            get_url,
            headers=signed_headers(get_url, role="viewer", method="GET", request_id="m7-req-3"),
        )
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()["summary"]["activeCount"], 1)

        # Dispatch confirm rejects held SKU
        held_body = json.dumps({
            "asOfDate": self.today.isoformat(),
            "dryRun": True,
            "items": [{
                "skuCode": "SKU-HTTP-1",
                "productCode": "SKU-HTTP-1",
                "productName": "被锁货品",
                "supplier": "百轮",
                "buyer": "梁家明",
                "plannedQuantity": 5,
            }],
        }, ensure_ascii=False)
        confirm_url = "/api/inventory/replenishment/dispatch-confirm"
        held_confirm = self.client.post(
            confirm_url,
            data=held_body,
            content_type="application/json",
            headers=signed_headers(confirm_url, role="admin", method="POST", body=held_body, request_id="m7-req-4"),
        )
        self.assertEqual(held_confirm.status_code, 409)

        # Dispatch confirm dry-run succeeds for non-held SKU
        ok_body = json.dumps({
            "asOfDate": self.today.isoformat(),
            "dryRun": True,
            "items": [{
                "skuCode": "SKU-HTTP-OK",
                "productCode": "SKU-HTTP-OK",
                "productName": "正常派单货品",
                "supplier": "百轮",
                "buyer": "梁家明",
                "plannedQuantity": 6,
            }],
        }, ensure_ascii=False)
        ok_confirm = self.client.post(
            confirm_url,
            data=ok_body,
            content_type="application/json",
            headers=signed_headers(confirm_url, role="admin", method="POST", body=ok_body, request_id="m7-req-5"),
        )
        self.assertEqual(ok_confirm.status_code, 200, ok_confirm.content)
        data = ok_confirm.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["dryRun"])
        self.assertEqual(data["committedCount"], 1)

        # Summary GET endpoint works for reader
        summary_url = f"/api/inventory/replenishment/summary?asOfDate={self.today.isoformat()}"
        summary_resp = self.client.get(
            summary_url,
            headers=signed_headers(summary_url, role="viewer", method="GET", request_id="m7-req-6"),
        )
        self.assertEqual(summary_resp.status_code, 200, summary_resp.content)
        self.assertTrue(summary_resp.json()["ok"])

    def test_migration_0020_reader_and_writer_grant_contract(self) -> None:
        mig = importlib.import_module("inventory.migrations.0020_inventory_bulk_hold_and_locks")
        self.assertEqual(mig.ROLE, "teruisi_inventory_reader")
        self.assertEqual(mig.WRITER_ROLE, "teruisi_inventory_writer")
        self.assertEqual(mig.TABLE, "inventory_bulk_holds")
        self.assertEqual(
            set(mig.COLUMNS),
            {
                "id", "warehouse_type", "shop_name", "sku_code", "product_code",
                "hold_reason", "note", "active", "created_by", "created_at", "released_at",
            },
        )

    def test_dispatch_confirm_chunks_group_notifications_above_max_plan_count(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        items = [
            {
                "skuCode": f"SKU-CHUNK-{idx:03d}",
                "productCode": f"SKU-CHUNK-{idx:03d}",
                "productName": f"分批测试机型-{idx:03d}",
                "brand": "特睿思",
                "category": "净水设备",
                "supplier": "百轮",
                "warehouse": "广东仓",
                "buyer": "梁家明",
                "operatorName": "胡博",
                "department": "志高项目组",
                "planType": "常规",
                "currentStockQuantity": 2,
                "sales30dQuantity": 20,
                "suggestedQuantity": 5,
                "plannedQuantity": 5,
                "requiresInspection": False,
                "notes": "分批派单测试",
            }
            for idx in range(1, 56)
        ]

        dry = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": items, "dryRun": True},
            "admin@example.test",
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["committedCount"], 55)
        self.assertTrue(dry["groupNotification"]["chunked"])
        self.assertEqual(dry["groupNotification"]["chunkCount"], 2)
        chunks_dry = dry["groupNotification"]["chunks"]
        self.assertEqual([c["planCount"] for c in chunks_dry], [50, 5])
        self.assertEqual([c["chunkSuffix"] for c in chunks_dry], ["chunk-1-of-2", "chunk-2-of-2"])
        self.assertNotEqual(chunks_dry[0]["previewToken"], chunks_dry[1]["previewToken"])

        fake_dws = FakeDws()
        sync_gw = DingTalkReplenishmentGateway(fake_dws.target, DwsCli(fake_dws.target, fake_dws))
        group_gw = FakeGroupGateway()
        live = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": items, "dryRun": False},
            "admin@example.test",
            sync_gateway=sync_gw,
            group_gateway=group_gw,
        )
        self.assertTrue(live["ok"])
        self.assertEqual(live["committedCount"], 55)
        self.assertEqual(len(live["dingtalkSync"]), 55)
        self.assertTrue(live["groupNotification"]["chunked"])
        self.assertEqual(live["groupNotification"]["chunkCount"], 2)
        chunks_live = live["groupNotification"]["chunks"]
        self.assertEqual([c["planCount"] for c in chunks_live], [50, 5])
        self.assertEqual(len(group_gw.sends), 2)
        self.assertEqual(ReplenishmentGroupDelivery.objects.filter(status="delivered").count(), 2)
        self.assertNotEqual(chunks_live[0]["previewToken"], chunks_live[1]["previewToken"])
