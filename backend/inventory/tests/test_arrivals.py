"""到货核销：公式、分摊和人工锁定。"""
from datetime import date, datetime, timedelta
import uuid

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import arrival_math, arrivals
from inventory.arrival_views import close_plans
from inventory.import_service import import_inventory_payload
from inventory.models import (InventoryWriteAuthority, ReplenishmentArrivalSegment,
                              ReplenishmentPlanItem)
from inventory.plans import update_plan
from inventory.tests.test_imports import stock_payload, stock_row
from inventory.warehouse_mapping import classify_warehouse
from sales.tests.factories import make_line


D = date(2026, 12, 1)


def day(offset):
    return D + timedelta(days=offset)


class ArrivalMathTests(SimpleTestCase):
    def test_missing_day_is_merged_and_same_day_outbound_is_added_back(self):
        segments = arrival_math.build_segments(
            [day(0), day(1), day(3)], {day(0): 10, day(1): 7, day(3): 12},
            {day(0): 3, day(1): 2, day(2): 4, day(3): 99},
        )
        self.assertEqual([(s.start_date, s.end_date, s.quantity) for s in segments],
                         [(day(0), day(1), 0), (day(1), day(3), 11)])

    def test_daytime_and_partial_snapshots_are_treated_as_missing(self):
        def snapshot(offset, rows, hour):
            return arrival_math.Snapshot(
                day(offset), rows, datetime.combine(day(offset), datetime.min.time()) + timedelta(hours=hour))
        usable = arrival_math.usable_dates([
            snapshot(0, 100, 0), snapshot(1, 100, 14), snapshot(2, 10, 0), snapshot(3, 90, 30)])
        self.assertEqual(usable, [day(0), day(3)])

    def test_earliest_order_is_served_first_and_overflow_is_left_unallocated(self):
        claims = [arrival_math.Claim("old", day(0), open=5), arrival_math.Claim("new", day(2), open=4)]
        allocations, left = arrival_math.allocate([(day(1), 3), (day(3), 8)], claims)
        self.assertEqual([(a.plan_id, a.segment_index, a.quantity) for a in allocations],
                         [("old", 0, 3), ("old", 1, 2), ("new", 1, 4)])
        self.assertEqual(left, [0, 2])


class ArrivalFlowTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.uuid4(), cutover_id="arrival-test",
            migration_verify_run_id="arrival-test", activated_at=timezone.now(),
        )
        self.line_id = 0

    def publish(self, offset, quantity, seed=None):
        snapshot = (self.today + timedelta(days=offset)).isoformat()
        row = stock_row("P", 2, warehouse="广东仓", available=quantity)
        mapping = classify_warehouse("广东仓")
        row.update(warehouseType=mapping.warehouse_type, warehouseCategory=mapping.category,
                   includeInInventory=mapping.include_in_inventory, onHandQuantity=quantity,
                   snapshotDate=snapshot, inboundRequestQuantity=2)
        payload = stock_payload(row, raw_seed=seed or uuid.uuid4().hex)
        payload["snapshotDate"] = snapshot
        return import_inventory_payload(payload, "arrival@example.invalid")

    def ship(self, offset, quantity, warehouse="广东仓"):
        self.line_id += 1
        shipped = f"{(self.today + timedelta(days=offset)).isoformat()} 10:00:00"
        make_line(self.line_id, f"arrival-{self.line_id}", product_code="P", warehouse=warehouse,
                  quantity=quantity, ship_time=shipped, line_ship_time=shipped).save()

    def plan(self, identifier, offset, quantity):
        return ReplenishmentPlanItem.objects.create(
            id=identifier, source_batch_id="test", product_code="P", product_name="Test",
            warehouse="广东仓", status="confirmed", planned_quantity=quantity,
            suggested_quantity=quantity, order_date=self.today + timedelta(days=offset))

    def summary(self, identifier):
        return arrivals.arrival_summaries([ReplenishmentPlanItem.objects.get(id=identifier)])[identifier]

    def figures(self, identifier):
        value = self.summary(identifier)
        return value["receivedQuantity"], value["remainingQuantity"]

    def test_order_ten_receive_four_reimport_then_three_then_cancel_tail(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4, seed="same-day")
        arrivals.recalculate(["P"])
        self.assertEqual(self.figures("A"), (4, 6))
        self.assertEqual(self.publish(-9, 4, seed="same-day")["status"], "duplicate")
        arrivals.recalculate(["P"])
        self.assertEqual(self.figures("A"), (4, 6))
        # 首次计算之后，新快照导入会自动重算；当天发出的 2 件要加回来（5 − 4 + 2 = 3）。
        self.ship(-9, 2)
        self.ship(-9, 50, warehouse="义乌仓")
        self.publish(-8, 5)
        self.assertEqual(self.figures("A"), (7, 3))
        update_plan("A", "completed", None, actor_email="buyer@example.invalid")
        plan = ReplenishmentPlanItem.objects.get(id="A")
        value = self.summary("A")
        self.assertEqual((plan.status, plan.planned_quantity), ("completed", 10))
        self.assertEqual((value["receivedQuantity"], value["remainingQuantity"],
                          value["cancelledTailQuantity"], value["source"]), (7, 0, 3, "closed"))
        arrivals.recalculate(["P"])
        self.assertEqual(self.figures("A"), (7, 0))

    def test_closing_a_stale_old_plan_releases_goods_to_the_newer_one(self):
        self.plan("old", -20, 350)
        self.plan("new", -10, 500)
        self.publish(-20, 0)
        self.publish(-9, 500)
        arrivals.recalculate(["P"])
        self.assertEqual((self.figures("old"), self.figures("new")), ((350, 0), (150, 350)))
        items = {item["planId"]: item for item in arrivals.cleanup_list()["items"]}
        self.assertEqual(items["new"]["olderOpenPlanCount"], 1)
        self.assertTrue(any("早已结掉" in hint for hint in items["new"]["hints"]))
        self.assertEqual(items["new"]["inboundRequestQuantity"], 2)
        results = close_plans(
            [{"id": "old", "outcome": "complete", "quantity": 0, "note": "早已结掉"},
             {"id": "missing", "outcome": "cancel", "quantity": None, "note": ""}],
            "buyer@example.invalid")
        self.assertEqual([(r["id"], r["ok"]) for r in results], [("old", True), ("missing", False)])
        self.assertEqual(self.figures("new"), (500, 0))

    def test_manual_value_survives_recalculation_and_later_arrivals_still_count(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        arrivals.recalculate(["P"])
        arrivals.set_received_quantity("A", 1, "buyer@example.invalid", "实收 1 件")
        arrivals.recalculate(["P"])
        self.assertEqual(self.figures("A"), (1, 9))
        self.publish(-8, 9)
        self.assertEqual(self.figures("A"), (6, 4))
        history = arrivals.plan_detail("A")["history"][0]
        self.assertEqual((history["previousQuantity"], history["quantity"], history["actor"]),
                         (4, 1, "buyer@example.invalid"))
        self.assertEqual(ReplenishmentArrivalSegment.objects.filter(product_code="P").count(), 2)
