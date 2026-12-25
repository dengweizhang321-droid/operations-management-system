"""到货核销：快照规则、公式、分摊、结单和接口。"""
from datetime import date, datetime, timedelta
import hashlib
import json
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import arrival_rules as rules
from inventory import arrivals
from inventory import plan_evidence
from inventory.errors import InventoryApiError
from inventory.import_service import _stored_content, import_inventory_payload
from inventory.models import (GuangdongSupplierCycle, InventoryArrivalSegment, InventoryArrivalState,
                              InventoryImportBatch, InventoryStockLine, InventoryWriteAuthority,
                              PlanArrivalAllocation, PlanArrivalBaseline, PlanArrivalOverride,
                              ReplenishmentPlanItem)
from inventory.plans import update_plan, upsert_plan
from inventory.revisions import revision_value
from inventory.tests.test_imports import stock_payload, stock_row
from inventory.warehouse_mapping import classify_warehouse
from sales.auth import Principal
from sales.tests.factories import make_line


D = date(2026, 12, 1)
OPERATOR = Principal("op@example.invalid", "运营", "operator", None)


def day(offset):
    return D + timedelta(days=offset)


def batch(offset, hour=0):
    exported = datetime.combine(day(offset), datetime.min.time(), tzinfo=rules.SHANGHAI) + timedelta(hours=hour)
    return rules.Batch(f"b{offset}", day(offset), exported)


def usable(*offsets):
    return [rules.Usable(day(offset), f"b{offset}") for offset in offsets]


class ArrivalRulesTests(SimpleTestCase):
    def test_daytime_exports_and_short_files_are_treated_as_missing_days(self):
        batches = [batch(0), batch(1, hour=14), batch(2), batch(3, hour=5), batch(4, hour=30), batch(5)]
        counts = {"b0": 100, "b1": 100, "b2": 79, "b3": 80, "b4": 100, "b5": 0}
        self.assertEqual([item.day for item in rules.usable_snapshots(batches, counts)], [day(0), day(3)])

    def test_segments_add_outbound_back_and_wait_for_sales(self):
        segments = rules.build_segments(
            usable(0, 1, 3, 4, 5), day(0), {"b0": 10, "b1": 3, "b3": 9, "b4": 0, "b5": 7},
            {day(0): 3, day(1): 2, day(2): 4}, day(3),
        )
        self.assertEqual([(s.raw, s.received, s.status) for s in segments],
                         [(-4, 0, "ok"), (12, 12, "ok"), (-9, 0, "ok"), (7, 0, "waiting_sales")])
        missing_product = rules.build_segments(usable(0, 1), day(0), {"b1": 5}, {}, day(3))
        self.assertEqual(missing_product[0].received, 5)

    def test_start_is_previous_snapshot_and_manual_numbers_take_their_turn(self):
        days = usable(0, 2, 4, 6)
        self.assertEqual(rules.plan_start(days, day(3)), day(2))
        self.assertIsNone(rules.plan_start(days, day(-1)))
        segments = rules.build_segments(days, day(0), {"b2": 4, "b4": 6, "b6": 9}, {}, day(9))
        stamp = timezone.now()
        plans = [
            rules.Plan("new", "confirmed", day(1), stamp, 10),
            rules.Plan("old", "confirmed", day(0), stamp, 8, rules.Override("set", 3, day(1))),
        ]
        allocations, left = rules.allocate(plans, segments, days)
        self.assertEqual([(a.plan_id, a.segment_index, a.source, a.quantity) for a in allocations],
                         [("old", 0, "manual", 3), ("old", 1, "estimated", 2), ("old", 2, "estimated", 3),
                          ("new", 0, "estimated", 1)])
        self.assertEqual(left, [0, 0, 0])


class ArrivalFlowTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.uuid4(), cutover_id="arrival-test",
            migration_verify_run_id="arrival-test", activated_at=timezone.now(),
        )
        self.line_id = 0

    def at(self, offset):
        return self.today + timedelta(days=offset)

    def publish(self, offset, quantity, code="P", **extra):
        snapshot = self.at(offset).isoformat()
        mapping = classify_warehouse("广东仓")
        row = stock_row(code, 2, warehouse="广东仓", available=quantity)
        row.update(warehouseType=mapping.warehouse_type, warehouseCategory=mapping.category,
                   includeInInventory=mapping.include_in_inventory, onHandQuantity=quantity,
                   lockedQuantity=0, snapshotDate=snapshot, **extra)
        payload = stock_payload(row, raw_seed=uuid.uuid4().hex)
        payload["snapshotDate"] = snapshot
        payload["totals"]["sourceExportedAt"] = f"{snapshot}T00:30:00+08:00"
        return import_inventory_payload(payload, "arrival@example.invalid")

    def ship(self, offset, quantity, warehouse="广东仓", code="P"):
        self.line_id += 1
        shipped = f"{self.at(offset).isoformat()} 10:00:00"
        make_line(self.line_id, f"arrival-{self.line_id}", product_code=code, warehouse=warehouse,
                  quantity=quantity, ship_time=shipped, line_ship_time=shipped).save()

    def plan(self, identifier, offset, quantity):
        return ReplenishmentPlanItem.objects.create(
            id=identifier, source_batch_id="test", product_code="P", product_name="Test",
            warehouse="广东仓", status="confirmed", planned_quantity=quantity,
            suggested_quantity=quantity, order_date=self.at(offset))

    def item(self, identifier):
        return arrivals.describe([ReplenishmentPlanItem.objects.get(id=identifier)])[identifier]

    def figures(self, identifier):
        value = self.item(identifier)
        return value["receivedQuantity"], value["outstandingQuantity"]

    def rows(self):
        return [list(model.objects.order_by("id").values())
                for model in (InventoryArrivalSegment, PlanArrivalAllocation)]

    def test_nothing_is_written_until_someone_starts_the_calculation(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.assertEqual(arrivals.recalculate(OPERATOR), {"skipped": "not_started"})
        self.assertEqual(InventoryArrivalState.objects.count(), 0)
        self.assertEqual(self.item("A")["calcStatus"], "not_started")

    def test_ten_ordered_four_then_three_arrive_and_close_at_seven(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        before = (revision_value(), ReplenishmentPlanItem.objects.get(id="A").updated_at)
        self.assertEqual(arrivals.recalculate(OPERATOR, start=True)["changed"], 1)
        self.assertEqual(self.figures("A"), (4, 6))
        stored = self.rows()
        self.assertEqual(arrivals.recalculate(OPERATOR)["changed"], 0)
        self.assertEqual(self.rows(), stored)
        self.assertEqual((revision_value(), ReplenishmentPlanItem.objects.get(id="A").updated_at), before)
        # 当天发走的 2 件要加回来（5 − 4 + 2 = 3）；别的仓的发货不算。
        self.ship(-9, 2)
        self.ship(-9, 50, warehouse="义乌仓")
        self.publish(-8, 5)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (7, 3))
        with self.assertRaisesMessage(InventoryApiError, "到货数刚有变化（现在是 7 件）"):
            arrivals.close(OPERATOR, "A", 4, self.at(-9), "旧数", 4)
        result = arrivals.close(OPERATOR, "A", 7, None, "", 7)
        item = result["item"]
        self.assertEqual(ReplenishmentPlanItem.objects.get(id="A").status, "completed")
        self.assertEqual((item["receivedQuantity"], item["outstandingQuantity"], item["cancelledQuantity"],
                          result["recalculated"]), (7, 0, 3, True))
        self.assertEqual(PlanArrivalOverride.objects.get(plan_id="A").through_date, self.at(-9))

    def test_closing_a_stale_old_plan_releases_goods_and_closed_numbers_stay(self):
        self.plan("old", -20, 350)
        self.plan("new", -10, 500)
        for offset, quantity in ((-20, 0), (-10, 0), (-9, 501)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual((self.figures("old"), self.figures("new")), ((350, 0), (151, 349)))
        arrivals.close(OPERATOR, "old", 0, None, "早已取消", 350)
        self.assertEqual(ReplenishmentPlanItem.objects.get(id="old").status, "cancelled")
        self.assertEqual(self.figures("new"), (500, 0))
        self.assertEqual(arrivals.summary()["unallocatedQuantity"], 1)
        arrivals.close(OPERATOR, "new", 500, None, "", 500)
        self.ship(-10, 400)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("new"), (500, 0))

    def test_closing_with_the_system_number_leaves_other_plans_unchanged(self):
        for identifier, offset, quantity in (("a", -12, 3), ("b", -11, 6), ("c", -10, 5)):
            self.plan(identifier, offset, quantity)
        for offset, quantity in ((-12, 0), (-9, 4), (-8, 10)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        before = (self.figures("a"), self.figures("c"))
        arrivals.close(OPERATOR, "b", self.figures("b")[0], None, "", self.figures("b")[0])
        self.assertEqual((self.figures("a"), self.figures("c")), before)

    def test_manual_number_survives_recalculation_and_can_be_cleared(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        result = arrivals.set_received(OPERATOR, "A", 6, self.at(-10), "实收 6 件", 4)
        self.assertEqual((result["item"]["receivedQuantity"], result["item"]["unbackedQuantity"],
                          result["item"]["source"]), (6, 2, "manual"))
        self.publish(-8, 9)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (10, 0))
        self.assertEqual(self.item("A")["source"], "mixed")
        cleared = arrivals.clear_override(OPERATOR, "A", "录错了", 10)["item"]
        self.assertEqual((cleared["receivedQuantity"], cleared["override"]), (9, None))
        history = arrivals.detail("A")["history"]
        self.assertEqual([(row["kind"], row["previousReceived"], row["actor"]) for row in history],
                         [("clear", 10, "op@example.invalid"), ("set", 4, "op@example.invalid")])

    def test_old_complete_button_records_the_number_and_no_baseline_is_reported(self):
        self.plan("early", -30, 5)
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual((self.item("early")["calcStatus"], self.figures("early")),
                         ("no_baseline", (None, None)))
        update_plan("A", "completed", None)
        record = PlanArrivalOverride.objects.get(plan_id="A")
        self.assertEqual((record.kind, record.received_quantity, record.cancelled_quantity,
                          record.through_date, record.reason), ("close", 4, 6, self.at(-10), "从状态按钮完成"))
        self.assertEqual(self.figures("A"), (4, 0))

    def test_stock_in_column_is_stored_as_reference_only(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4, stockInQuantity=500)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual(arrivals.detail("A")["latestStockIn"], 500)
        self.assertEqual(self.figures("A"), (4, 6))
        batches = InventoryImportBatch.objects.filter(dataset="stock").order_by("snapshot_date")
        self.assertEqual([batch.totals_json["canonicalFormatVersion"] for batch in batches],
                         ["inventory-stock-pg-v3"] * 2)
        self.assertEqual(
            list(InventoryStockLine.objects.order_by("snapshot_date").values_list("stock_in_quantity", flat=True)),
            [None, 500])

    def test_import_works_after_an_older_format_batch_and_reads_it_back_unchanged(self):
        self.publish(-10, 3)
        batch = InventoryImportBatch.objects.get(dataset="stock")
        rows_count, _digest = _stored_content(batch)
        batch.totals_json = {**batch.totals_json, "canonicalFormatVersion": "inventory-stock-pg-v2"}
        _rows, batch.content_hash = _stored_content(batch)
        batch.save(update_fields=["totals_json", "content_hash"])
        self.assertEqual(self.publish(-9, 5, stockInQuantity=2)["status"], "imported")
        self.assertEqual(_stored_content(batch), (rows_count, batch.content_hash))

    def draft(self, actor, **values):
        data = {"sourceBatchId": "test", "warehouse": "广东仓", "productCode": "P", "productName": "Test",
                "supplier": "甲厂", "suggestedQuantity": 5, "plannedQuantity": 5, "reason": "补货",
                "orderDate": self.at(-10).isoformat(), **values}
        return upsert_plan(data, actor)

    def test_who_created_edited_confirmed_and_cancelled_a_plan_is_kept(self):
        self.publish(-10, 0)
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        plan = self.draft("first@example.invalid")
        self.assertEqual(self.draft("second@example.invalid", plannedQuantity=8).id, plan.id)
        self.draft("second@example.invalid", plannedQuantity=8)
        update_plan(plan.id, "confirmed", None, actor_email="boss@example.invalid")
        update_plan(plan.id, "cancelled", None, actor_email="buyer@example.invalid")
        plan.refresh_from_db()
        self.assertEqual(plan.created_by, "first@example.invalid")
        entries = plan_evidence.timeline(plan.id)
        self.assertEqual([(item["action"], item["actor"]) for item in entries], [
            ("cancelled", "buyer@example.invalid"), ("confirmed", "boss@example.invalid"),
            ("edited", "second@example.invalid"), ("created", "first@example.invalid")])
        self.assertEqual(entries[2]["detail"]["plannedQuantity"], [5, 8])
        self.assertIsNone(entries[0]["receivedQuantity"])
        baseline = PlanArrivalBaseline.objects.get(plan_id=plan.id)
        self.assertEqual((baseline.lead_days, baseline.lead_source, baseline.due_date, baseline.due_source,
                          baseline.grace_until),
                         (60, "supplier", self.at(50), "cycle", self.at(80)))

    def test_cancel_records_what_had_arrived_and_the_due_date_never_moves(self):
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        plan = self.draft("a@example.invalid", supplier="乙厂", plannedQuantity=10, status="confirmed")
        baseline = PlanArrivalBaseline.objects.get(plan_id=plan.id)
        self.assertEqual((baseline.lead_days, baseline.due_date, baseline.grace_until),
                         (None, None, self.at(50)))
        GuangdongSupplierCycle.objects.create(supplier="乙厂", lead_days=30, updated_by="x")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual(PlanArrivalBaseline.objects.get(plan_id=plan.id).grace_until, self.at(50))
        update_plan(plan.id, "cancelled", None, actor_email="b@example.invalid")
        self.assertEqual(plan_evidence.timeline(plan.id)[0]["receivedQuantity"], 4)

    def test_endpoint_checks_role_and_fields(self):
        self.plan("A", -10, 10)
        path = "/api/inventory/replenishment/arrivals"

        def post(principal, payload):
            body = json.dumps(payload)
            with patch("inventory.views.verify_principal", return_value=principal):
                return self.client.post(
                    path, body, content_type="application/json",
                    HTTP_X_TERUISI_REQUEST_ID=str(uuid.uuid4()),
                    HTTP_X_TERUISI_CONTENT_SHA256=hashlib.sha256(body.encode()).hexdigest())

        viewer = Principal("viewer@example.invalid", "只读", "viewer", None)
        with patch("inventory.views.verify_principal", return_value=viewer):
            response = self.client.get(path, {"view": "plans", "planIds": "A"})
        self.assertEqual((response.status_code, response.json()["items"][0]["calcStatus"]), (200, "not_started"))
        self.assertEqual(post(viewer, {"action": "recalculate", "scope": "all"}).status_code, 403)
        self.assertEqual(post(OPERATOR, {"action": "recalculate", "scope": "all", "extra": 1}).status_code, 400)
        response = post(OPERATOR, {"action": "recalculate", "scope": "changed", "start": True})
        self.assertEqual((response.status_code, response.json()["processed"]), (200, 1))
