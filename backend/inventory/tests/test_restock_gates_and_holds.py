from __future__ import annotations

from datetime import date, timedelta
import importlib
import json
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from erp_reference.models import ErpProductMaster
from inventory import bulk_hold, dingtalk_sync, plans, selfop_restock_gates
from inventory.errors import InventoryApiError
from inventory.jd_logistics import SELF_OPERATED_KIND
from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact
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

    def test_age_lock_releases_itself_and_respects_manual_release(self) -> None:
        def evaluate(*rows: tuple[str, int, int | None]) -> dict[str, object]:
            snapshot = [
                {
                    "skuCode": code, "productCode": code, "warehouse": "广东仓",
                    "warehouseType": "own_warehouse", "availableQuantity": available, "inventoryAgeDays": age,
                }
                for code, available, age in rows
            ]
            with patch("inventory.bulk_hold.collect_age_snapshot_rows", return_value=snapshot):
                return bulk_hold.evaluate_age_locks_and_warnings(auto_lock=True)

        def active(code: str) -> bool:
            return InventoryBulkHold.objects.filter(sku_code=code, active=True).exists()

        self.assertEqual(evaluate(("A", 5, 200), ("B", 5, 200), ("C", 5, 200), ("D", 5, 200))["newlyLockedCount"], 4)
        # A: age is back in range; B: sold out; C: age unknown; D: missing from the snapshot.
        result = evaluate(("A", 5, 20), ("B", 0, 200), ("C", 5, None))
        self.assertEqual(result["autoReleasedCount"], 2)
        self.assertEqual([active(code) for code in "ABCD"], [False, False, True, True])
        # One old lot is enough to keep the lock.
        evaluate(("C", 5, 20), ("C", 1, 190))
        self.assertTrue(active("C"))

        # A manual release survives the next daily check, until the age has recovered once.
        hold = InventoryBulkHold.objects.get(sku_code="D", active=True)
        bulk_hold.release_holds(hold_ids=[hold.id], actor_email="op@example.test")
        self.assertEqual(evaluate(("D", 5, 201))["manualReleaseExemptCount"], 1)
        self.assertFalse(active("D"))
        evaluate(("D", 5, 10))
        self.assertEqual(evaluate(("D", 5, 181))["newlyLockedCount"], 1)

        # Manual holds are never released automatically.
        bulk_hold.add_holds(
            warehouse_type="own_warehouse", shop_name="", items=["M"], actor_email="op@example.test"
        )
        evaluate(("M", 5, 10))
        self.assertTrue(active("M"))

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
        # The dispatch gate judges snapshots against the real today: pin it.
        clock = patch("inventory.plans._shanghai_today", lambda day=None: day or self.today)
        clock.start()
        self.addCleanup(clock.stop)

    def test_a_write_pinned_to_old_values_is_refused(self) -> None:
        plan = ReplenishmentPlanItem.objects.create(
            id="pinned-1", source_batch_id="b", warehouse="京东仓", product_code="P", product_name="p",
            status="draft", planned_quantity=30, suggested_quantity=30, current_stock_quantity=0,
            created_by="t@example.test")
        seen = {"status": "draft", "plannedQuantity": 30}
        self.assertEqual(plans.with_unchanged_plan(plan.id, seen, lambda: "written"), "written")
        ReplenishmentPlanItem.objects.filter(id=plan.id).update(planned_quantity=999)
        with self.assertRaisesMessage(InventoryApiError, "刚被改过") as caught:
            plans.with_unchanged_plan(plan.id, seen, lambda: self.fail("must not write"))
        self.assertEqual(caught.exception.code, "plan_changed")

    def test_dispatch_gate_ignores_the_date_the_caller_names(self) -> None:
        old = self.today - timedelta(days=30)
        _seed_three_snapshots(own_day=old, tmall_day=old, jd_day=old)
        with self.assertRaisesMessage(InventoryApiError, "快照未更新至今日/昨日"):
            plans.commit_confirmed_dispatch_plans(
                {"asOfDate": old.isoformat(), "items": [], "dryRun": True}, "admin@example.test")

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
        # 1. Dry-run mode: preview only, nothing written and nothing sent
        dry = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": items, "dryRun": True},
            "admin@example.test",
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dryRun"])
        self.assertTrue(dry["preview"])
        self.assertEqual(dry["committedCount"], 0)
        self.assertEqual(dry["planIds"], [])
        self.assertEqual(dry["previewCount"], 1)
        self.assertEqual(dry["previewItems"][0]["action"], "create")
        self.assertEqual(dry["dingtalkSync"], [])
        self.assertIsNone(dry["groupNotification"])
        self.assertEqual(ReplenishmentPlanItem.objects.count(), 0)
        self.assertEqual(ReplenishmentGroupDelivery.objects.count(), 0)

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

    def _dispatch_row(self, stock: int) -> dict[str, object]:
        return {
            "skuCode": "P-REPEAT",
            "productCode": "P-REPEAT",
            "productName": "重复下单货品",
            "supplier": "百轮",
            "buyer": "梁家明",
            "availableQuantity": stock,
            "inTransitQuantity": 0,
            "outbound7dQuantity": 7,
            "outbound14dQuantity": 14,
            "outbound28dQuantity": 28,
            "outbound30dQuantity": 30,
        }

    def _summary(self, day: date, rows: list[dict[str, object]]) -> dict[str, object]:
        return plans.build_0915_replenishment_summary(as_of_date=day, selfop_rows=rows, age_rows=[])

    def _confirm(self, summary: dict[str, object], day: date) -> dict[str, object]:
        return plans.commit_confirmed_dispatch_plans(
            {
                "asOfDate": day.isoformat(),
                "items": summary["items"],
                "payloadSha256": summary["payloadSha256"],
                "dryRun": False,
                "syncDingTalk": False,
                "notifyGroup": False,
            },
            "admin@example.test",
        )

    def _confirmed_total(self, code: str) -> int:
        return sum(
            ReplenishmentPlanItem.objects.filter(product_code=code, status="confirmed").values_list(
                "planned_quantity", flat=True
            )
        )

    def test_confirmed_plan_is_not_ordered_again(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        first = self._summary(self.today, [self._dispatch_row(10)])
        ordered = int(first["totals"]["totalPlannedQuantity"])
        self.assertGreater(ordered, 0)
        self._confirm(first, self.today)

        # Confirming the same draft again (a retry after a timeout) reuses its plan.
        self._confirm(first, self.today)
        self.assertEqual(self._confirmed_total("P-REPEAT"), ordered)

        # The next summary counts the unarrived plan as supply: nothing left to order.
        again = self._summary(self.today, [self._dispatch_row(10)])
        self.assertEqual(again["items"], [])
        self.assertEqual(again["totals"]["coveredByOpenPlanCount"], 1)
        self.assertIn("无需再补", again["summaryText"])

        # When the gap has grown, only the difference is ordered.
        grown = self._summary(self.today, [self._dispatch_row(7)])
        self.assertEqual(int(grown["totals"]["totalPlannedQuantity"]), 3)
        self._confirm(grown, self.today)
        self.assertEqual(self._confirmed_total("P-REPEAT"), ordered + 3)

        # An older draft built before those plans existed is refused as a whole.
        stale = self._summary(self.today, [self._dispatch_row(10)])
        stale["items"] = [{**first["items"][0], "plannedQuantity": 5}]
        stale["payloadSha256"] = "f" * 64
        with self.assertRaises(InventoryApiError) as ctx:
            self._confirm(stale, self.today)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self._confirmed_total("P-REPEAT"), ordered + 3)

    def test_cancelled_plan_can_be_confirmed_again_the_same_day(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        first = self._summary(self.today, [self._dispatch_row(10)])
        self._confirm(first, self.today)
        ReplenishmentPlanItem.objects.filter(product_code="P-REPEAT").update(status="cancelled")
        again = self._summary(self.today, [self._dispatch_row(10)])
        self.assertEqual(again["payloadSha256"], first["payloadSha256"])
        self._confirm(again, self.today)
        self.assertEqual(self._confirmed_total("P-REPEAT"), int(first["totals"]["totalPlannedQuantity"]))

    def test_plan_older_than_thirty_days_is_reported_not_deducted(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        first = self._summary(self.today, [self._dispatch_row(10)])
        self._confirm(first, self.today)
        ReplenishmentPlanItem.objects.filter(product_code="P-REPEAT").update(
            order_date=self.today - timedelta(days=31)
        )
        later = self._summary(self.today, [self._dispatch_row(10)])
        self.assertEqual(later["totals"]["totalPlannedQuantity"], first["totals"]["totalPlannedQuantity"])
        self.assertEqual(later["totals"]["overduePlanCount"], 1)
        self.assertIn("计划超期未到（共 ", later["summaryText"])
        ReplenishmentPlanItem.objects.filter(product_code="P-REPEAT").update(
            expected_arrival_date=self.today + timedelta(days=5)
        )
        self.assertEqual(self._summary(self.today, [self._dispatch_row(10)])["items"], [])

    def test_two_jd_skus_of_one_product_share_one_plan(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        rows = [
            {**self._dispatch_row(10), "skuCode": "100001"},
            {**self._dispatch_row(10), "skuCode": "100002"},
        ]
        first = self._summary(self.today, rows)
        self.assertEqual(len(first["items"]), 2)
        total = int(first["totals"]["totalPlannedQuantity"])
        result = self._confirm(first, self.today)
        self.assertEqual(result["committedCount"], 1)
        self.assertEqual(self._confirmed_total("P-REPEAT"), total)
        # The shared plan is deducted once, not once per SKU.
        half = int(first["items"][0]["plannedQuantity"])
        ReplenishmentPlanItem.objects.filter(product_code="P-REPEAT").update(planned_quantity=half)
        second = self._summary(self.today, rows)
        self.assertEqual(int(second["totals"]["totalPlannedQuantity"]), total - half)
        duplicate = {**first, "items": [first["items"][0], first["items"][0]], "payloadSha256": "e" * 64}
        with self.assertRaises(InventoryApiError) as ctx:
            self._confirm(duplicate, self.today)
        self.assertEqual(ctx.exception.status, 422)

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
        self.assertTrue(data["preview"])
        self.assertEqual(data["committedCount"], 0)
        self.assertEqual(data["previewCount"], 1)
        self.assertFalse(ReplenishmentPlanItem.objects.filter(product_code="SKU-HTTP-OK").exists())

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

    def test_group_notice_lists_only_plans_that_reached_the_sheet(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        items = [
            {**self._dispatch_row(3), "skuCode": code, "productCode": code, "productName": code, "warehouse": "广东仓",
             "brand": "特睿思", "category": "净水设备", "operatorName": "胡博", "department": "志高项目组",
             "planType": "常规", "currentStockQuantity": 3, "suggestedQuantity": 5, "plannedQuantity": 5,
             "requiresInspection": False, "notes": "派单"}
            for code in ("P-FAIL", "P-OK")
        ]
        fake_dws = FakeDws()
        sync_gw = DingTalkReplenishmentGateway(fake_dws.target, DwsCli(fake_dws.target, fake_dws))
        group_gw = FakeGroupGateway()
        real_sync = dingtalk_sync.sync_replenishment_plan

        def sync(plan_id, actor, **kwargs):
            if ReplenishmentPlanItem.objects.get(id=plan_id).product_code == "P-FAIL":
                raise InventoryApiError("限流", code="service_unavailable", status=503)
            return real_sync(plan_id, actor, **kwargs)

        with patch.object(dingtalk_sync, "sync_replenishment_plan", sync):
            live = plans.commit_confirmed_dispatch_plans(
                {"asOfDate": self.today.isoformat(), "items": items, "dryRun": False},
                "admin@example.test", sync_gateway=sync_gw, group_gateway=group_gw,
            )
        self.assertEqual(live["committedCount"], 2)
        self.assertEqual(len(group_gw.sends), 1)
        self.assertIn("P-OK", group_gw.sends[0]["message"])
        self.assertNotIn("P-FAIL", group_gw.sends[0]["message"])
        self.assertEqual(live["groupNotification"]["planCount"], 1)
        self.assertEqual(len(live["groupNotification"]["unnotifiedPlanIds"]), 1)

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
        self.assertEqual(dry["committedCount"], 0)
        self.assertEqual(dry["previewCount"], 55)
        self.assertIsNone(dry["groupNotification"])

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
        self.assertEqual([c["chunkSuffix"] for c in chunks_live], ["chunk-1-of-2", "chunk-2-of-2"])
        self.assertEqual(len(group_gw.sends), 2)
        self.assertEqual(ReplenishmentGroupDelivery.objects.filter(status="delivered").count(), 2)
        self.assertNotEqual(chunks_live[0]["previewToken"], chunks_live[1]["previewToken"])

    def test_tmall_warehouse_disabled_not_required_unlocks_three_warehouse_check(self) -> None:
        # Seed ONLY own_stock (today) and jd_warehouse (yesterday), with ZERO TmallWarehouseBatch rows!
        InventoryImportBatch.objects.create(
            id=f"own-only-{uuid.uuid4().hex[:8]}",
            dataset="stock",
            source="test",
            file_name="own.xlsx",
            file_size_bytes=100,
            file_hash=uuid.uuid4().hex * 2,
            raw_file_hash=uuid.uuid4().hex * 2,
            content_hash=uuid.uuid4().hex * 2,
            scope_key="own-scope",
            sheet_name="库存",
            snapshot_date=self.today,
            status="completed",
            completed_at=timezone.now(),
        )
        dept, _ = JdLogisticsDepartment.objects.get_or_create(
            id="selfop_fssmst",
            defaults={"name": "志高商用自营", "business_unit_code": "selfop_fssmst", "updated_by": "test@example.invalid"},
        )
        JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=dept,
            source_kind=SELF_OPERATED_KIND,
            range_start=self.today - timedelta(days=1),
            range_end=self.today,
            raw_file_hash="c" * 64,
            content_hash="d" * 64,
            file_name="selfop.xlsx",
            row_count=1,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="test@example.invalid",
        )
        self.assertEqual(TmallWarehouseBatch.objects.count(), 0)

        # In backend/workflow/autoimport_rules.json, tmall-warehouse-daily.enabled is False
        with patch("inventory.plans._is_autoimport_rule_enabled", return_value=False):
            fresh_disabled = plans.verify_three_warehouse_snapshots_fresh(self.today)
        self.assertTrue(fresh_disabled["fresh"])
        self.assertEqual(fresh_disabled["staleWarehouses"], [])
        self.assertEqual(fresh_disabled["snapshots"]["tmall_warehouse"]["status"], "disabled_not_required")
        self.assertFalse(fresh_disabled["snapshots"]["tmall_warehouse"]["required"])

        # When tmall-warehouse-daily IS enabled, missing Tmall snapshot must still fail closed!
        with patch("inventory.plans._is_autoimport_rule_enabled", return_value=True):
            fresh_enabled = plans.verify_three_warehouse_snapshots_fresh(self.today)
        self.assertFalse(fresh_enabled["fresh"])
        self.assertEqual(fresh_enabled["staleWarehouses"], ["tmall_warehouse"])

    def test_gap_vs_cap_distinction_missing_windows_none_and_14d_zero_sales_lock(self) -> None:
        dept, _ = JdLogisticsDepartment.objects.get_or_create(
            id="selfop_gap_test",
            defaults={"name": "志高商用自营", "business_unit_code": "selfop_gap_test", "updated_by": "test@example.invalid"},
        )
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=dept,
            source_kind=SELF_OPERATED_KIND,
            range_start=self.today,
            range_end=self.today,
            raw_file_hash="e" * 64,
            content_hash="f" * 64,
            file_name="selfop-gap.xlsx",
            row_count=3,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="test@example.invalid",
        )
        # 1) 38 days sufficient stock + missing 14d/28d columns (omitted from fact.data!)
        JdLogisticsFact.objects.create(
            id="fact-gap-1",
            batch=batch,
            department=dept,
            source_kind=SELF_OPERATED_KIND,
            warehouse_code="wh1",
            warehouse_key="wh1:广州仓",
            goods_code="10008801",
            row_hash="1" * 64,
            occurrence=1,
            business_date=self.today,
            data={
                "goodsCode": "10008801",
                "goodsName": "库存充足38天机型",
                "availableQuantity": 38,
                "purchaseInTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound30dQuantity": 30,
                # outbound14dQuantity & outbound28dQuantity intentionally absent!
            },
        )
        # 2) Recent 14d zero sales (7d=0, 14d=0, 30d=30, stock=2) -> must NOT replenish!
        JdLogisticsFact.objects.create(
            id="fact-gap-2",
            batch=batch,
            department=dept,
            source_kind=SELF_OPERATED_KIND,
            warehouse_code="wh1",
            warehouse_key="wh1:广州仓",
            goods_code="10008802",
            row_hash="2" * 64,
            occurrence=1,
            business_date=self.today,
            data={
                "goodsCode": "10008802",
                "goodsName": "连续14天零动销滞销品",
                "availableQuantity": 2,
                "purchaseInTransitQuantity": 0,
                "outbound7dQuantity": 0,
                "outbound14dQuantity": 0,
                "outbound28dQuantity": 15,
                "outbound30dQuantity": 30,
            },
        )
        # 3) Genuine shortage smaller than 4-gate ceiling (stock=10, 1/day -> 30d gap=20 < cap=34)
        JdLogisticsFact.objects.create(
            id="fact-gap-3",
            batch=batch,
            department=dept,
            source_kind=SELF_OPERATED_KIND,
            warehouse_code="wh1",
            warehouse_key="wh1:广州仓",
            goods_code="10008803",
            row_hash="3" * 64,
            occurrence=1,
            business_date=self.today,
            data={
                "goodsCode": "10008803",
                "goodsName": "真实缺口20件机型",
                "availableQuantity": 10,
                "purchaseInTransitQuantity": 0,
                "outbound7dQuantity": 7,
                "outbound14dQuantity": 14,
                "outbound28dQuantity": 28,
                "outbound30dQuantity": 30,
            },
        )

        loaded = selfop_restock_gates.load_latest_selfop_sku_inputs()
        by_loaded = {r["skuCode"]: r for r in loaded}
        # Missing 14d/28d remain None (never initialized to 0!)
        self.assertIsNone(by_loaded["10008801"]["outbound14dQuantity"])
        self.assertIsNone(by_loaded["10008801"]["outbound28dQuantity"])
        self.assertEqual(by_loaded["10008801"]["missingWindows"], ["14d", "28d"])
        self.assertEqual(by_loaded["10008801"]["gapQuantity"], 0)
        self.assertEqual(by_loaded["10008801"]["requestedQuantity"], 0)

        eval_res = selfop_restock_gates.evaluate_selfop_restock(loaded, held_skus=set())
        by_eval = {r["skuCode"]: r for r in eval_res["items"]}

        # 10008801: 4-window avg is 1.0 (across 7d & 30d only, NOT diluted to 0.5 by /4!),
        # cap is positive (6), yet plannedQuantity MUST be 0 because stock (38) covers 30d cycle!
        self.assertAlmostEqual(by_eval["10008801"]["gates"]["fourWindowAvgDaily"], 1.0, places=6)
        self.assertGreater(by_eval["10008801"]["capQuantity"], 0)
        self.assertEqual(by_eval["10008801"]["plannedQuantity"], 0)
        self.assertEqual(by_eval["10008801"]["decision"], "sufficient_stock")

        # 10008802: 14d zero sales locked to 0 despite positive 30d outbound!
        self.assertGreater(by_eval["10008802"]["gapQuantity"], 0)
        self.assertEqual(by_eval["10008802"]["plannedQuantity"], 0)
        self.assertTrue(by_eval["10008802"]["recent14dZeroSales"])
        self.assertEqual(by_eval["10008802"]["decision"], "recent_14d_zero_sales")

        # 10008803: plannedQuantity equals genuine shortage gap (20), NOT inflated to 45d cap (34)!
        self.assertEqual(by_eval["10008803"]["requestedQuantity"], 20)
        self.assertEqual(by_eval["10008803"]["capQuantity"], 34)
        self.assertEqual(by_eval["10008803"]["plannedQuantity"], 20)
        self.assertEqual(by_eval["10008803"]["decision"], "full")

    @override_settings(
        DJANGO_PROCESS_ROLE="inventory_writer",
        INVENTORY_WRITE_AUTHORITY_EPOCH="11111111-1111-4111-8111-111111111111",
        INVENTORY_WRITE_CUTOVER_ID="inventory-m7-test-cutover",
    )
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_inventory_writer_resolves_jd_sku_via_hmac_http_and_isolates_unmapped_or_missing_buyer(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        dept = JdLogisticsDepartment.objects.get(id="selfop_fssmst")
        batch = JdLogisticsBatch.objects.filter(department=dept, source_kind=SELF_OPERATED_KIND).first()
        assert batch is not None

        ErpProductMaster.objects.create(
            product_code="ERP-MAPPED-1",
            product_name="志高商用制冰机100P",
            brand="志高",
            category="制冰机",
            supplier="百轮",
            source_row_number=1,
            last_import_batch_id="erp-b-1",
            created_at=self.today.isoformat(),
            updated_at=self.today.isoformat(),
        )
        ReplenishmentPlanItem.objects.create(
            id="hist-plan-1",
            source_batch_id="hist-b1",
            product_code="ERP-MAPPED-1",
            product_name="志高商用制冰机100P",
            brand="志高",
            category="制冰机",
            supplier="百轮",
            warehouse="京东自营仓",
            buyer="梁家明",
            operator_name="胡博",
            department="志高项目组",
            order_date=self.today - timedelta(days=20),
            current_stock_quantity=5,
            suggested_quantity=10,
            planned_quantity=10,
            status="confirmed",
            created_by="admin@example.test",
        )
        ErpProductMaster.objects.create(
            product_code="ERP-NOBUYER-2",
            product_name="缺少采购员主档机型",
            brand="志高",
            category="开水器",
            supplier="新未绑定工厂",
            source_row_number=2,
            last_import_batch_id="erp-b-1",
            created_at=self.today.isoformat(),
            updated_at=self.today.isoformat(),
        )

        for idx, (sku, name) in enumerate(
            [
                ("10009901", "自营制冰机"),
                ("10009902", "缺采购员开水器"),
                ("10009903", "未映射新品"),
            ],
            1,
        ):
            JdLogisticsFact.objects.create(
                id=f"fact-map-{idx}-{sku}",
                batch=batch,
                department=dept,
                source_kind=SELF_OPERATED_KIND,
                warehouse_code=f"wh-map-{idx}",
                warehouse_key=f"wh-map-{idx}:广州仓",
                goods_code=sku,
                row_hash=f"{idx}" * 64,
                occurrence=1,
                business_date=self.today,
                data={
                    "goodsCode": sku,
                    "goodsName": name,
                    "availableQuantity": 2,
                    "purchaseInTransitQuantity": 0,
                    "outbound7dQuantity": 7,
                    "outbound14dQuantity": 14,
                    "outbound28dQuantity": 28,
                    "outbound30dQuantity": 30,
                },
            )

        http_calls = []

        class FakeLookupResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return json.dumps(
                    {
                        "results": [
                            {
                                "skuId": "10009901",
                                "shopName": "志高商用自营",
                                "status": "goods",
                                "erpProductCode": "ERP-MAPPED-1",
                            },
                            {
                                "skuId": "10009902",
                                "shopName": "志高商用自营",
                                "status": "goods",
                                "erpProductCode": "ERP-NOBUYER-2",
                            },
                            {
                                "skuId": "10009903",
                                "shopName": "志高商用自营",
                                "status": "sku_not_in_master",
                            },
                        ]
                    }
                ).encode("utf-8")

        def fake_urlopen(req, timeout=8):
            http_calls.append((req.full_url, dict(req.header_items())))
            return FakeLookupResp()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            summary = plans.build_0915_replenishment_summary(as_of_date=self.today, age_rows=[])

        self.assertEqual(len(http_calls), 1)
        self.assertIn("127.0.0.1:8021/api/netshop/jd-sku-erp-lookup", http_calls[0][0])
        self.assertIn("includeShopGoods=1", http_calls[0][0])

        # Only fully mapped + unambiguous-buyer SKU enters dispatchableItems!
        self.assertEqual(len(summary["dispatchableItems"]), 1)
        disp = summary["dispatchableItems"][0]
        self.assertEqual(disp["skuCode"], "10009901")
        self.assertEqual(disp["productCode"], "ERP-MAPPED-1")
        self.assertEqual(disp["supplier"], "百轮")
        self.assertEqual(disp["buyer"], "梁家明")
        self.assertEqual(disp["operatorName"], "胡博")
        self.assertEqual(disp["department"], "志高项目组")

        # 10009902 (missing_buyer) & 10009903 (unmapped_erp_product_code) are isolated!
        blocked = {r["skuCode"]: r["blockReasons"] for r in summary["unmappedOrMissingBuyerItems"]}
        self.assertEqual(set(blocked), {"10009902", "10009903"})
        self.assertIn("missing_buyer", blocked["10009902"])
        self.assertIn("unmapped_erp_product_code", blocked["10009903"])

        # Dispatching summary["dispatchableItems"] commits cleanly with zero 422!
        dry = plans.commit_confirmed_dispatch_plans(
            {"asOfDate": self.today.isoformat(), "items": summary["dispatchableItems"], "dryRun": True},
            "admin@example.test",
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["previewCount"], 1)

    def test_dispatch_confirm_prevalidates_buyer_and_warehouse_before_any_db_write(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        bad_batches = [
            # Item 1 is valid, Item 2 has empty buyer -> must reject BEFORE Item 1 is written!
            [
                {
                    "skuCode": "ERP-VALID-1",
                    "productCode": "ERP-VALID-1",
                    "productName": "合法机型",
                    "supplier": "百轮",
                    "warehouse": "广东仓",
                    "buyer": "梁家明",
                    "plannedQuantity": 5,
                },
                {
                    "skuCode": "ERP-EMPTY-BUYER",
                    "productCode": "ERP-EMPTY-BUYER",
                    "productName": "空采购员机型",
                    "supplier": "百轮",
                    "warehouse": "广东仓",
                    "buyer": "",
                    "plannedQuantity": 5,
                },
            ],
            # Unmapped numeric JD SKU (erpMapped=False)
            [
                {
                    "skuCode": "10005555",
                    "productCode": "",
                    "erpMapped": False,
                    "productName": "未映射京东SKU",
                    "supplier": "百轮",
                    "warehouse": "京东自营仓",
                    "buyer": "梁家明",
                    "plannedQuantity": 5,
                }
            ],
            # Multiple buyers in single field
            [
                {
                    "skuCode": "ERP-MULTI-BUYER",
                    "productCode": "ERP-MULTI-BUYER",
                    "productName": "多采购员机型",
                    "supplier": "百轮",
                    "warehouse": "广东仓",
                    "buyer": "梁家明/胡博",
                    "plannedQuantity": 5,
                }
            ],
        ]
        for items in bad_batches:
            with self.assertRaises(InventoryApiError) as ctx:
                plans.commit_confirmed_dispatch_plans(
                    {"asOfDate": self.today.isoformat(), "items": items, "dryRun": True},
                    "admin@example.test",
                )
            self.assertEqual(ctx.exception.status, 422)
            # Zero dirty confirmed rows persisted!
            self.assertEqual(ReplenishmentPlanItem.objects.filter(status="confirmed").count(), 0)

    def test_cross_warehouse_age_gt_180_lock_blocks_mapped_selfop_sku(self) -> None:
        _seed_three_snapshots(own_day=self.today, tmall_day=self.today, jd_day=self.today)
        # Age >180d lock created on own_warehouse with Jackyun ERP code ERP-AGE-185
        bulk_hold.evaluate_age_locks_and_warnings(
            age_rows=[
                {
                    "skuCode": "ERP-AGE-185",
                    "productCode": "ERP-AGE-185",
                    "warehouse": "广东仓",
                    "availableQuantity": 20,
                    "inventoryAgeDays": 195,
                    "sales30dQuantity": 0,
                }
            ],
            auto_lock=True,
        )
        # Evaluating JD self-operated SKU 10007777 mapped to productCode ERP-AGE-185 must hit the lock!
        eval_res = selfop_restock_gates.evaluate_selfop_restock(
            [
                {
                    "skuCode": "10007777",
                    "productCode": "ERP-AGE-185",
                    "erpMapped": True,
                    "productName": "跨仓超龄锁定机型",
                    "availableQuantity": 0,
                    "inTransitQuantity": 0,
                    "outbound7dQuantity": 7,
                    "outbound14dQuantity": 14,
                    "outbound28dQuantity": 28,
                    "outbound30dQuantity": 30,
                }
            ]
        )
        item = eval_res["items"][0]
        self.assertTrue(item["inBulkHold"])
        self.assertEqual(item["decision"], "held")
        self.assertEqual(item["plannedQuantity"], 0)

        # Direct dispatch-confirm also rejects (10007777, ERP-AGE-185) with 409
        with self.assertRaises(InventoryApiError) as ctx:
            plans.commit_confirmed_dispatch_plans(
                {
                    "asOfDate": self.today.isoformat(),
                    "dryRun": True,
                    "items": [
                        {
                            "skuCode": "10007777",
                            "productCode": "ERP-AGE-185",
                            "productName": "跨仓超龄锁定机型",
                            "supplier": "百轮",
                            "warehouse": "京东自营仓",
                            "buyer": "梁家明",
                            "plannedQuantity": 6,
                        }
                    ],
                },
                "admin@example.test",
            )
        self.assertEqual(ctx.exception.status, 409)

    def test_resolve_selfop_profiles_uses_import_batch_without_touching_scope_head_table(self) -> None:
        from django.db import connection
        from inventory.jd_logistics_models import JdLogisticsProductMapping
        from inventory.models import InventoryStockLine

        older_batch = InventoryImportBatch.objects.create(
            id="stock-batch-old",
            dataset="stock",
            source="test",
            file_name="old.xlsx",
            file_size_bytes=100,
            file_hash="a" * 64,
            raw_file_hash="b" * 64,
            content_hash="c" * 64,
            scope_key="stock-scope",
            sheet_name="库存",
            snapshot_date=self.today - timedelta(days=2),
            status="completed",
            completed_at=timezone.now() - timedelta(days=2),
        )
        newer_batch = InventoryImportBatch.objects.create(
            id="stock-batch-new",
            dataset="stock",
            source="test",
            file_name="new.xlsx",
            file_size_bytes=100,
            file_hash="d" * 64,
            raw_file_hash="e" * 64,
            content_hash="f" * 64,
            scope_key="stock-scope",
            sheet_name="库存",
            snapshot_date=self.today,
            status="completed",
            completed_at=timezone.now(),
        )
        InventoryStockLine.objects.create(
            batch_id=older_batch.id,
            row_key="old-r1",
            source_row_number=1,
            snapshot_date=self.today - timedelta(days=2),
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="ERP-BATCH-1",
            product_name="旧批次名称",
            brand="特睿思",
            category="净水设备",
            supplier="旧工厂",
            available_quantity=5,
        )
        InventoryStockLine.objects.create(
            batch_id=newer_batch.id,
            row_key="new-r1",
            source_row_number=1,
            snapshot_date=self.today,
            warehouse="广东仓",
            warehouse_type="owned",
            product_code="ERP-BATCH-1",
            product_name="新批次商用净水机",
            brand="特睿思",
            category="净水设备",
            supplier="最新工厂",
            available_quantity=10,
        )
        dept, _ = JdLogisticsDepartment.objects.get_or_create(
            id="selfop_batch_test",
            defaults={
                "name": "志高商用自营",
                "business_unit_code": "selfop_batch_test",
                "updated_by": "admin@example.test",
            },
        )
        JdLogisticsProductMapping.objects.create(
            id="map-batch-1",
            department=dept,
            goods_code="10004321",
            erp_goods_code="ERP-BATCH-1",
            status="confirmed",
            updated_by="admin@example.test",
        )

        scope_head_sqls: list[str] = []

        def forbid_scope_head(execute, sql, params, many, context):
            if "inventory_import_scope_heads" in sql.lower():
                scope_head_sqls.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(forbid_scope_head):
            profiles = selfop_restock_gates.resolve_selfop_sku_master_profiles(["10004321"])

        self.assertEqual(scope_head_sqls, [])
        self.assertTrue(profiles["10004321"]["erpMapped"])
        self.assertEqual(profiles["10004321"]["productCode"], "ERP-BATCH-1")
        self.assertEqual(profiles["10004321"]["supplier"], "最新工厂")
        self.assertEqual(profiles["10004321"]["productName"], "新批次商用净水机")

    def test_nullable_guangdong_overrides_do_not_crash_master_profile_resolution(self) -> None:
        from inventory.jd_logistics_models import JdLogisticsProductMapping
        from inventory.models import GuangdongMonitorItem

        dept, _ = JdLogisticsDepartment.objects.get_or_create(
            id="selfop_null_override",
            defaults={
                "name": "志高商用自营",
                "business_unit_code": "selfop_null_override",
                "updated_by": "admin@example.test",
            },
        )
        JdLogisticsProductMapping.objects.create(
            id="map-null-1",
            department=dept,
            goods_code="10005555",
            erp_goods_code="ERP-NULL-OVR",
            status="confirmed",
            updated_by="admin@example.test",
        )
        GuangdongMonitorItem.objects.create(
            product_code="ERP-NULL-OVR",
            active=True,
            buyer_override=None,
            operator_name_override=None,
            updated_by="admin@example.test",
        )
        profiles = selfop_restock_gates.resolve_selfop_sku_master_profiles(["10005555"])
        self.assertTrue(profiles["10005555"]["erpMapped"])
        self.assertEqual(profiles["10005555"]["operatorName"], "")
        self.assertEqual(profiles["10005555"]["buyer"], "")
