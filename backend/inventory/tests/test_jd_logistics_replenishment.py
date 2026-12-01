"""Narrow replenishment-cycle/settings/math delta, with no external effects."""
from datetime import timedelta
import json
from unittest.mock import patch
import uuid

from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import jd_logistics as source
from inventory.errors import InventoryApiError
from inventory.jd_logistics_models import JdLogisticsDepartment
from inventory.models import InventoryWriteAuthority
from inventory.tests.test_jd_logistics_stockout_v2 import pair
from sales.tests.factories import TEST_SECRET, signed_headers

ACTOR = "replenishment-fixture@example.invalid"
BASE = "/api/inventory/jd-logistics"


def warehouse(*, demand=30, cycle=30, available=0, purchase=0, transfer=0, window=30, on_hand=None, date_reasons=None, sales7=None):
    live, snapshot = pair(on_hand=on_hand, available=available, sales30=demand, sales7=sales7)
    live.data.update(purchaseInTransitQuantity=purchase, transferInTransitQuantity=transfer)
    result = source._warehouse_metrics(live, snapshot, date_reasons or [], window, cycle)
    return {**result, "realtimeDate": live.business_date.isoformat(), "snapshotDate": snapshot.business_date.isoformat(), "qualifications": [], "stockoutThresholdDays": None, "monitorEnabled": False}


class ReplenishmentMathTests(SimpleTestCase):
    def test_fractional_daily_demand_uses_exact_ceiling_and_cycle(self):
        self.assertEqual(warehouse(demand=1, cycle=1)["suggestedReplenishmentQuantity"], 1)
        self.assertEqual(warehouse(demand=3, cycle=10)["suggestedReplenishmentQuantity"], 1)
        self.assertEqual(warehouse(demand=30, cycle=30, available=1, purchase=2, transfer=3)["suggestedReplenishmentQuantity"], 24)
        self.assertEqual(warehouse(demand=1_000_000_000, cycle=3650)["suggestedReplenishmentQuantity"], 121_666_666_667)
        self.assertEqual(warehouse(demand=30, cycle=30, available=100)["suggestedReplenishmentQuantity"], 0)

    def test_window_on_hand_threshold_and_monitor_do_not_change_recommendation(self):
        seven, thirty = warehouse(window=7), warehouse(window=30)
        self.assertIsNone(seven["onHandQuantity"])
        self.assertIsNone(seven["stockoutThresholdDays"])
        self.assertFalse(seven["monitorEnabled"])
        self.assertEqual((seven["suggestedReplenishmentQuantity"], thirty["suggestedReplenishmentQuantity"]), (30, 30))

    def test_missing_required_components_or_negative_demand_are_unknown(self):
        for args in ({"available": None}, {"purchase": None}, {"transfer": None}, {"demand": None}, {"demand": -1}, {"date_reasons": ["source_date_mismatch"]}):
            with self.subTest(args=args):
                row = warehouse(**args)
                self.assertIsNone(row["suggestedReplenishmentQuantity"])
                self.assertTrue(row["metricQualifications"]["suggestedReplenishmentQuantity"])
        self.assertEqual(warehouse(demand=0)["suggestedReplenishmentQuantity"], 0)
        self.assertEqual(warehouse(demand=0, available=-3)["suggestedReplenishmentQuantity"], 3)
        self.assertEqual(warehouse(demand=0, available=3)["suggestedReplenishmentQuantity"], 0)
        self.assertIsNone(warehouse(demand=0, available=None)["suggestedReplenishmentQuantity"])

    def test_group_sums_warehouse_shortages_without_surplus_cancelling_another_warehouse(self):
        excess, shortage = warehouse(available=100), warehouse(available=0)
        result = source._aggregate_metrics([excess, shortage], 30)
        self.assertEqual((excess["suggestedReplenishmentQuantity"], shortage["suggestedReplenishmentQuantity"]), (0, 30))
        self.assertEqual(result["suggestedReplenishmentQuantity"], 30)
        self.assertEqual(result["replenishmentCycleDays"], 30)
        self.assertEqual(result["replenishmentCycleDaysValues"], [30])
        unknown = source._aggregate_metrics([shortage, warehouse(purchase=None)], 30)
        self.assertIsNone(unknown["suggestedReplenishmentQuantity"])

    def test_mixed_cycles_disclose_each_cycle_without_recomputing_one_cycle(self):
        result = source._aggregate_metrics([warehouse(cycle=30), warehouse(cycle=60)], 7)
        self.assertEqual(result["suggestedReplenishmentQuantity"], 90)
        self.assertIsNone(result["replenishmentCycleDays"])
        self.assertEqual(result["replenishmentCycleDaysValues"], [30, 60])
        self.assertIn("mixed_replenishment_cycles", result["metricQualifications"]["suggestedReplenishmentQuantity"])
        self.assertIn("mixed_replenishment_cycles", result["qualifications"])

    def test_stockout_exclusion_and_recency_weighting(self):
        from inventory.query import _effective_daily_sales

        # JD: 30d sales = 30 with 15 observed stockout days => 30 / 15 = 2/day => cycle 30 needs 60
        live, snapshot = pair(on_hand=0, available=0, sales30=30, sales7=14)
        live.data.update(purchaseInTransitQuantity=0, transferInTransitQuantity=0)
        adjusted = source._warehouse_metrics(live, snapshot, [], 30, 30, stockout_days_30d=15, stockout_days_7d=0)
        self.assertEqual(adjusted["stockoutDays30d"], 15)
        self.assertEqual(adjusted["effectiveSalesDays30d"], 15)
        self.assertEqual(adjusted["suggestedReplenishmentQuantity"], 60)

        # Seasonal ramp-up: 30d = 30 (1/day), 7d = 21 (3/day) => 0.6*3 + 0.4*1 = 2.2/day => 66
        live_ramp, snap_ramp = pair(on_hand=10, available=10, sales30=30, sales7=21)
        live_ramp.data.update(purchaseInTransitQuantity=0, transferInTransitQuantity=0)
        ramp = source._warehouse_metrics(live_ramp, snap_ramp, [], 30, 30)
        self.assertEqual(ramp["suggestedReplenishmentQuantity"], 56)

        # Stockout protection: currently out of stock (available=0), recent 7d dropped to 0 due to stockout
        # Must NOT drop below 30d in-stock baseline (30/20 = 1.5/day => 45)
        live_out, snap_out = pair(on_hand=0, available=0, sales30=30, sales7=0)
        live_out.data.update(purchaseInTransitQuantity=0, transferInTransitQuantity=0)
        protected = source._warehouse_metrics(live_out, snap_out, [], 30, 30, stockout_days_30d=10, stockout_days_7d=7)
        self.assertEqual(protected["suggestedReplenishmentQuantity"], 45)

        # Jackyun overview: 30d continuous stockout with 0 sales falls back to 90d historical velocity
        daily, eff_days, method = _effective_daily_sales(
            0, 0, available=0, window_days=30, stockout_days_30d=25, stockout_days_7d=7, fallback_daily_90d=2.5
        )
        self.assertEqual((daily, eff_days, method), (2.5, 5, "stockout_history_fallback"))


class ReplenishmentCycleSettingsTests(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(status="postgres", authority_epoch=uuid.uuid4(), cutover_id="cycle-ram-fixture", migration_verify_run_id="cycle-ram-fixture", activated_at=timezone.now())
        source.mutate({"operation": "settings", "departmentId": "cycle-fixture", "businessUnitCode": "CYCLE-BU", "name": "合成周期事业部", "expectedRevision": 0}, ACTOR)

    def patch_settings(self, **values):
        row = JdLogisticsDepartment.objects.get(id="cycle-fixture")
        return source.mutate({"operation": "settings", "departmentId": row.id, "expectedRevision": row.revision, **values}, ACTOR)

    def test_default_bounds_omission_and_stale_cas(self):
        row = next(row for row in source.options()["departments"] if row["id"] == "cycle-fixture")
        self.assertEqual(row["replenishmentCycleDays"], 30)
        first = self.patch_settings(replenishmentCycleDays=1)
        self.assertEqual(first["replenishmentCycleDays"], 1)
        second = self.patch_settings(replenishmentCycleDays=3650)
        self.assertEqual(second["replenishmentCycleDays"], 3650)
        preserved = self.patch_settings(name="只改显示名称")
        self.assertEqual(preserved["replenishmentCycleDays"], 3650)
        with self.assertRaises(InventoryApiError) as error:
            source.mutate({"operation": "settings", "departmentId": "cycle-fixture", "expectedRevision": first["revision"], "replenishmentCycleDays": 30}, ACTOR)
        self.assertEqual(error.exception.code, "version_conflict")
        self.assertEqual(JdLogisticsDepartment.objects.get(id="cycle-fixture").replenishment_cycle_days, 3650)

    def test_invalid_cycle_rolls_back_and_database_bounds_are_structural(self):
        before = JdLogisticsDepartment.objects.get(id="cycle-fixture")
        for value in (True, False, None, 0, -1, 3651, 1.5, "30"):
            with self.subTest(value=value), self.assertRaises(InventoryApiError):
                self.patch_settings(replenishmentCycleDays=value)
        current = JdLogisticsDepartment.objects.get(id=before.id)
        self.assertEqual((current.revision, current.replenishment_cycle_days), (before.revision, 30))
        with self.assertRaises(IntegrityError), transaction.atomic():
            JdLogisticsDepartment.objects.filter(id=before.id).update(replenishment_cycle_days=0)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_admin_setting_and_inventory_projection_are_server_computed_when_monitor_is_off(self):
        now = timezone.now()
        today = now.astimezone(source.SHANGHAI).date()
        yesterday = today - timedelta(days=1)
        live = {"businessUnitCode": "CYCLE-BU", "goodsCode": "CYCLE-SKU", "goodsName": "合成周期商品", "warehouseCode": "", "warehouseName": "合成来源仓", "snapshotDate": today.isoformat(), "onHandQuantity": None, "availableQuantity": 0, "purchaseInTransitQuantity": 0, "transferInTransitQuantity": 0}
        snapshot = {**live, "snapshotDate": yesterday.isoformat(), "availableQuantity": 5, "sales7dQuantity": 1, "sales30dQuantity": 30}
        for kind, row in (("realtime_inventory", live), ("inventory_snapshot", snapshot)):
            source.import_payload({"operation": "import", "sourceKind": kind, "departmentId": "cycle-fixture", "businessUnitCode": "CYCLE-BU", "rangeStart": yesterday.isoformat(), "rangeEnd": (today + timedelta(days=1)).isoformat(), "rawFileHash": "f" * 64, "fileName": "synthetic-cycle.xlsx", "complete": True, "expectedScopeRevision": 0, "origin": "manual", "collectedAt": now.isoformat(), "rows": [row]}, ACTOR)
        filters = {"departmentId": "cycle-fixture", "page": 1, "pageSize": 50, "layout": "product", "salesWindow": 7}
        first = source.inventory_monitor(filters)["items"][0]
        self.assertEqual(first["summary"]["suggestedReplenishmentQuantity"], 30)
        self.assertEqual(first["summary"]["warningState"], "unconfigured")
        body = json.dumps({"operation": "settings", "departmentId": "cycle-fixture", "expectedRevision": 1, "replenishmentCycleDays": 45})
        forbidden = self.client.patch(BASE, data=body, content_type="application/json", headers=signed_headers(BASE, method="PATCH", role="operator", body=body, request_id="cycle-operator-denied"))
        self.assertEqual(forbidden.status_code, 403)
        allowed = self.client.patch(BASE, data=body, content_type="application/json", headers=signed_headers(BASE, method="PATCH", body=body, request_id="cycle-admin-fixture"))
        self.assertEqual(allowed.status_code, 200, allowed.content)
        self.assertEqual(allowed.json()["data"]["replenishmentCycleDays"], 45)
        second = source.inventory_monitor({**filters, "salesWindow": 30})["items"][0]
        self.assertEqual(second["summary"]["suggestedReplenishmentQuantity"], 45)
        self.assertEqual(second["details"][0]["replenishmentCycleDays"], 45)


class StockoutDayCountingTests(TestCase):
    """A sell-out day stays an in-stock day; only whole stockout days are excluded."""

    def test_jackyun_stockout_days_skip_days_with_positive_sales(self):
        from datetime import date

        from inventory.models import InventoryImportBatch, InventoryStockLine
        from inventory.query import _stockout_days_map, _warehouse_key

        end = date(2026, 11, 30)
        start = end - timedelta(days=29)
        for offset, available in enumerate((0, 0, 0, 5)):
            day = end - timedelta(days=offset)
            batch_id = f"stockout-{offset}"
            InventoryImportBatch.objects.create(id=batch_id, dataset="stock", source="test", file_name="t.xlsx", file_size_bytes=1, file_hash=f"{offset}" * 64, raw_file_hash=f"{offset}" * 64, content_hash=f"{offset}" * 64, scope_key=f"stockout-{offset}", sheet_name="t", snapshot_date=day, status="completed", completed_at=timezone.now())
            InventoryStockLine.objects.create(batch_id=batch_id, row_key=f"P1-{offset}", source_row_number=1, snapshot_date=day, warehouse="主仓", product_code="P1", available_quantity=available)
        sold_out_day = end - timedelta(days=2)
        demand = {("P1", _warehouse_key("主仓")): {"salesQuantity": 9, "positiveSalesDates": [sold_out_day.isoformat()]}}
        # Three zero-stock snapshots, one of them sold out that day -> only two whole stockout days.
        self.assertEqual(_stockout_days_map(start, end, ["P1"], demand), {("P1", "主仓"): (2, 2)})
        # No sales row at all: every zero-stock day is a whole stockout day.
        self.assertEqual(_stockout_days_map(start, end, ["P1"], {}), {("P1", "主仓"): (3, 3)})
        # Sales row without day evidence: unknown, so nothing is excluded.
        self.assertEqual(_stockout_days_map(start, end, ["P1"], {("P1", _warehouse_key("主仓")): {"salesQuantity": 9}}), {})

    def test_jd_stockout_days_require_previous_day_also_out_of_stock(self):
        from datetime import date
        from unittest.mock import MagicMock

        as_of = date(2026, 11, 30)
        availability = {as_of - timedelta(days=4): 8, as_of - timedelta(days=3): 0, as_of - timedelta(days=2): 0, as_of - timedelta(days=1): 0, as_of: 6}
        rows = [(1, "G1", "W1", day, {"availableQuantity": value}) for day, value in availability.items()]
        manager = MagicMock()
        manager.filter.return_value.values_list.return_value = rows
        with patch.object(source.JdLogisticsFact, "objects", manager):
            result = source._jd_stockout_days_map({(1, "G1", "W1"): {}}, {(1, "inventory_snapshot"): as_of})
        # Day -3 sold out after a stocked day -4, so it still counts as in stock.
        self.assertEqual(result, {(1, "G1", "W1"): (2, 2)})
