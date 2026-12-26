"""到货核销：快照规则、公式、分摊、结单和接口。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
import uuid
from unittest.mock import patch

from django.db import connection, transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import arrival_rules as rules
from inventory import arrivals
from inventory import plan_evidence
from inventory.errors import InventoryApiError
from inventory.guangdong import _digest
from inventory.import_service import _stored_content, import_inventory_payload
from inventory.models import (GuangdongMonitorAudit, GuangdongMonitorItem, GuangdongSupplierCycle,
                              InventoryArrivalSegment, InventoryArrivalState,
                              InventoryImportBatch, InventoryStockLine, InventoryWriteAuthority,
                              PlanArrivalAllocation, PlanArrivalBaseline, PlanArrivalOverride,
                              ReplenishmentPlanItem)
from inventory.plans import commit_confirmed_dispatch_plans, query_plans, update_plan, upsert_plan
from inventory.regions import regional_read
from inventory.revisions import revision_value
from inventory.tests.test_imports import stock_payload, stock_row
from inventory.warehouse_mapping import classify_warehouse
from sales.auth import Principal
from sales.models import SalesOrderLine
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

    def test_a_new_row_count_level_is_accepted_the_second_time(self):
        def days(*rows):
            batches = [batch(offset) for offset in range(len(rows))]
            counts = {f"b{offset}": value for offset, value in enumerate(rows)}
            return [(item.day - D).days for item in rules.usable_snapshots(batches, counts)]

        self.assertEqual(days(1000, 780, 780, 780), [0, 2, 3])  # 行数真的降了
        self.assertEqual(days(1000, 1300, 1000, 1000), [0, 1, 3])  # 偶然多了一天
        self.assertEqual(days(1000, 100, 500, 1000), [0, 3])  # 两份残缺但水平不同

    def test_segments_add_outbound_back_and_wait_for_sales(self):
        segments = rules.build_segments(
            usable(0, 1, 3, 4, 5), day(0), {"b0": 10, "b1": 3, "b3": 9, "b4": 0, "b5": 7},
            {day(0): 3, day(1): 2, day(2): 4}, day(3),
        )
        self.assertEqual([(s.raw, s.received, s.status) for s in segments],
                         [(-4, 0, "ok"), (12, 12, "ok"), (-9, 0, "ok"), (7, 0, "waiting_sales")])
        missing_product = rules.build_segments(usable(0, 1), day(0), {"b1": 5}, {}, day(3))
        self.assertEqual(missing_product[0].received, 5)

    def test_start_is_previous_snapshot_and_manual_numbers_come_first(self):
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
                         [("old", 0, "manual", 3), ("new", 0, "estimated", 1), ("old", 1, "estimated", 2),
                          ("old", 2, "estimated", 3)])
        self.assertEqual(left, [0, 0, 0])

    def split(self, old_cycle, arrivals_by_day, new_order=58):
        """PJ-HQ-006：旧单 350，58 天后又下 500。返回两条分到的件数和分摊。"""
        stamp = timezone.now()
        plans = [
            rules.Plan("old", "confirmed", day(0), stamp, 350,
                       grace_until=day(old_cycle + 30) if old_cycle else day(60)),
            rules.Plan("new", "confirmed", day(new_order), stamp, 500, grace_until=day(new_order + 60)),
        ]
        offsets = sorted({0, new_order, *[offset + 1 for offset, _quantity in arrivals_by_day]})
        days = usable(*offsets)
        stock = {f"b{point}": sum(quantity for offset, quantity in arrivals_by_day if offset < point)
                 for point in offsets}
        segments = rules.build_segments(days, day(0), stock, {}, day(400))
        allocations, _left = rules.allocate(plans, segments, days)
        got = tuple(sum(a.quantity for a in allocations if a.plan_id == name) for name in ("old", "new"))
        return got, allocations

    def test_three_step_split_reproduces_the_design_table(self):
        for cycle, arrived, expected in (
            (None, [(70, 501)], (0, 500)), (90, [(70, 501)], (0, 500)),
            (None, [(70, 350)], (350, 0)), (90, [(70, 350)], (350, 0)),
            (None, [(65, 200), (70, 150)], (0, 350)), (90, [(65, 200), (70, 150)], (350, 0)),
        ):
            with self.subTest(cycle=cycle, arrived=arrived):
                self.assertEqual(self.split(cycle, arrived)[0], expected)
        # 会分错的那一行：分到的货必须标成推算存疑。
        _got, allocations = self.split(None, [(65, 200), (70, 150)])
        self.assertTrue(all(item.uncertain for item in allocations))

    def test_a_closed_plan_never_exceeds_its_count_in_a_crossing_segment(self):
        stamp = timezone.now()
        days = usable(0, 1, 3)
        segments = rules.build_segments(days, day(0), {"b1": 4, "b3": 14}, {}, day(9))
        closed = rules.Plan(
            "p", "completed", day(0), stamp, 20, rules.Override("set", 5, day(1)),
            closed_received=5, closed_recognized=4, closed_through=day(1))
        allocations, left = rules.allocate([closed], segments, days)
        self.assertEqual(sum(a.quantity for a in allocations), 5)
        self.assertEqual(sum(left), 9)

    def test_confirming_one_plan_as_nothing_does_not_swap_the_others(self):
        stamp = timezone.now()
        days = usable(0, 1)
        segments = rules.build_segments(days, day(0), {"b1": 3}, {}, day(9))

        def run(override):
            plans = [rules.Plan(name, "confirmed", day(0), stamp + timedelta(seconds=index), size,
                                override if name == "c" else None)
                     for index, (name, size) in enumerate((("a", 4), ("b", 3), ("c", 3)))]
            allocations, _left = rules.allocate(plans, segments, days)
            return [(item.plan_id, item.quantity) for item in allocations]

        self.assertEqual(run(None), [("a", 3)])
        self.assertEqual(run(rules.Override("set", 0, day(0))), [("a", 3)])

    def test_completing_one_plan_leaves_every_other_plan_as_it_was(self):
        # 2-2-14：两条改过数，第三条点“完成”后第一条曾从 10 变成 12。
        stamp = timezone.now()
        days = usable(0, 2, 6, 7)
        segments = rules.build_segments(days, day(0), {"b2": 1, "b6": 144, "b7": 146}, {}, day(9))

        def plan(name, offset, quantity, override=None, **extra):
            order = rules.Override("set", override[0], day(override[1])) if override else None
            return rules.Plan(name, extra.pop("status", "confirmed"), day(offset),
                              stamp + timedelta(seconds=offset), quantity, order, day(90), **extra)

        plans = [plan("a", 3, 28, (10, 3)), plan("b", 2, 18, (18, 5)), plan("c", 1, 365)]
        allocations, _left = rules.allocate(plans, segments, days)
        entries = rules.by_segment_end(allocations, segments)
        got = sum(a.quantity for a in allocations if a.plan_id == "c")
        closed = plan("c", 1, 365, status="completed", closed_received=got, closed_recognized=got,
                      closed_through=day(6))
        fixed = rules.freeze(segments, entries, ["a", "b", "c"])
        again, _left = rules.allocate([plans[0], plans[1], closed], segments, days, fixed)
        self.assertEqual(sorted(again, key=repr), sorted(allocations, key=repr))

    def test_a_later_edit_only_reaches_arrivals_after_the_earlier_one(self):
        # 先确认“到第 1 天为止没到”，后来改成“到第 3 天为止到 5 件”：第 1 天以前的不能翻出来补给它。
        stamp = timezone.now()
        days = usable(0, 2, 4)
        segments = rules.build_segments(days, day(0), {"b2": 5, "b4": 7}, {}, day(9))
        first = rules.Override("set", 0, day(1))
        a = rules.Plan("a", "confirmed", day(0), stamp, 5, first)
        b = rules.Plan("b", "confirmed", day(0), stamp + timedelta(seconds=1), 20)
        entries = rules.by_segment_end(rules.allocate([a, b], segments, days)[0], segments)
        later = replace(a, override=rules.Override("set", 5, day(3)))
        result = rules.restate([later, b], segments, days, entries, "a", first)
        self.assertEqual({end: [(e.plan_id, e.quantity) for e in items] for end, items in result.items()},
                         {day(2): [("b", 5)], day(4): [("a", 2)]})
        # 恢复自动是整个重新算。
        cleared = rules.restate([replace(a, override=None), b], segments, days, result, "a", later.override)
        self.assertEqual(sum(e.quantity for items in cleared.values() for e in items if e.plan_id == "a"), 5)

    def test_stock_that_drops_and_comes_back_is_marked_as_a_guess(self):
        days = usable(0, 1, 2)
        plan = rules.Plan("a", "confirmed", day(0), timezone.now(), 10)
        for stock, expected in (({"b0": 100, "b1": 90, "b2": 100}, True), ({"b0": 100, "b1": 90, "b2": 190}, False)):
            segments = rules.build_segments(days, day(0), stock, {}, day(9))
            allocations, _left = rules.allocate([plan], segments, days)
            self.assertEqual([item.uncertain for item in allocations], [expected])
            # 只有一条计划：原因只能是库存先减后增，不能说还有别的计划在等。
            self.assertEqual([item.doubts for item in allocations], ["rebound" if expected else ""])

    def test_quantity_match_tolerance(self):
        self.assertEqual([rules.match_tolerance(value) for value in (1, 19, 20, 99, 100, 350, 500)],
                         [0, 0, 1, 1, 2, 7, 10])
        stamp = timezone.now()
        days = usable(0, 1)

        def run(sizes, arrived):
            plans = [rules.Plan(f"p{index}", "confirmed", day(0), stamp + timedelta(seconds=index), size)
                     for index, size in enumerate(sizes)]
            segments = rules.build_segments(days, day(0), {"b1": arrived}, {}, day(9))
            allocations, left = rules.allocate(plans, segments, days)
            return [(a.plan_id, a.quantity, a.basis) for a in allocations], left[0]

        # 正好等于允差给对得上的那条，零头不再分；超过 1 件就按下单先后。
        self.assertEqual(run([350, 100], 102), ([("p1", 100, "matched")], 2))
        self.assertEqual(run([350, 100], 103), ([("p0", 103, "order")], 0))
        # 件数相同的两条分不清，按下单先后。
        self.assertEqual(run([100, 100], 100), ([("p0", 100, "order")], 0))
        self.assertEqual(run([30, 19], 18), ([("p0", 18, "order")], 0))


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

    def publish(self, offset, quantity, code="P", clock="00:30:00", **extra):
        snapshot = self.at(offset).isoformat()
        mapping = classify_warehouse("广东仓")
        row = stock_row(code, 2, warehouse="广东仓", available=quantity)
        row.update(warehouseType=mapping.warehouse_type, warehouseCategory=mapping.category,
                   includeInInventory=mapping.include_in_inventory, onHandQuantity=quantity,
                   lockedQuantity=0, snapshotDate=snapshot, **extra)
        payload = stock_payload(row, raw_seed=uuid.uuid4().hex)
        payload["snapshotDate"] = snapshot
        payload["totals"]["sourceExportedAt"] = f"{snapshot}T{clock}+08:00"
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

    def test_ten_ordered_four_then_three_arrive_and_complete_at_seven(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        before = (revision_value(), ReplenishmentPlanItem.objects.values().get(id="A"))
        self.assertEqual(arrivals.recalculate(OPERATOR, start=True)["changed"], 1)
        self.assertEqual(self.figures("A"), (4, 6))
        stored = self.rows()
        self.assertEqual(arrivals.recalculate(OPERATOR)["changed"], 0)
        self.assertEqual(self.rows(), stored)
        # 到货数变了要升库存版本（总览按它缓存），计划本身不动；没变化时版本也不升。
        self.assertNotEqual(revision_value(), before[0])
        self.assertEqual(ReplenishmentPlanItem.objects.values().get(id="A"), before[1])
        unchanged = revision_value()
        arrivals.recalculate(OPERATOR)
        self.assertEqual(revision_value(), unchanged)
        # 当天发走的 2 件要加回来（5 − 4 + 2 = 3）；别的仓的发货不算。
        self.ship(-9, 2)
        self.ship(-9, 50, warehouse="义乌仓")
        self.publish(-8, 5)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (7, 3))
        update_plan("A", "completed", None, actor_email="op@example.invalid")
        record = PlanArrivalOverride.objects.get(plan_id="A")
        self.assertEqual((record.kind, record.received_quantity, record.cancelled_quantity,
                          record.through_date, record.reason, record.actor),
                         ("close", 7, 3, self.at(-9), "", "op@example.invalid"))
        self.ship(-10, 400)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (7, 0))
        item = arrivals.plans_view(["A"])["items"][0]
        self.assertEqual((item["cancelledQuantity"], item["progress"], item["calcStatus"]), (3, "arrived", "ok"))

    def test_correcting_the_old_plan_hands_the_goods_to_the_new_one(self):
        self.plan("old", -20, 350)
        self.plan("new", -10, 500)
        for offset, quantity in ((-20, 0), (-10, 0), (-9, 501)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual((self.figures("old"), self.figures("new")), ((0, 350), (500, 0)))
        old = arrivals.plans_view(["old"])["items"][0]
        self.assertEqual((old["uncertain"], old["maybeMoreQuantity"], old["progress"]), (True, 350, "waiting"))
        result = arrivals.set_received(OPERATOR, "old", 350, self.at(0), "旧单已到齐", 0)
        self.assertTrue(result["recalculated"])
        self.assertEqual((self.figures("old"), self.figures("new")), ((350, 0), (151, 349)))
        arrivals.clear_override(OPERATOR, "old", "录错了", 350)
        self.assertEqual((self.figures("old"), self.figures("new")), ((0, 350), (500, 0)))
        detail = arrivals.detail("old")
        self.assertEqual([row["action"] for row in detail["timeline"]], ["received_cleared", "received_set"])
        self.assertEqual([(row["receivedQuantity"], row["planQuantity"], row["unallocatedQuantity"],
                           row["others"][0]["quantity"]) for row in detail["segments"] if row["others"]],
                         [(501, 0, 1, 500)])

    def test_completing_at_the_system_number_leaves_other_plans_unchanged(self):
        for identifier, offset, quantity in (("a", -12, 3), ("b", -11, 6), ("c", -10, 5)):
            self.plan(identifier, offset, quantity)
        for offset, quantity in ((-12, 0), (-9, 4), (-8, 10)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        before = (self.figures("a"), self.figures("c"))
        update_plan("b", "completed", None)
        arrivals.recalculate(OPERATOR)
        self.assertEqual((self.figures("a"), self.figures("c")), before)

    def test_completing_or_cancelling_leaves_other_plans_unchanged(self):
        # 两种情况：人工数里有库存没认到的部分（14.3：T+3 内先抵人工数，不加两遍）；人工数比认到的少。之后都又到了货。
        for first, manual, later, before in (
            (4, 7, (2, 3), [(9, 1), (0, 10)]),
            (6, 4, (3,), [(7, 3), (2, 8)]),
        ):
            for status in ("completed", "cancelled"):
                with self.subTest(manual=manual, status=status), transaction.atomic():
                    self.plan("p", -12, 10)
                    self.plan("q", -11, 10)
                    self.publish(-12, 0)
                    self.publish(-9, first)
                    self.ship(-1, 1, code="OTHER")
                    arrivals.recalculate(OPERATOR, start=True)
                    arrivals.set_received(OPERATOR, "p", manual, self.at(-10), "点数", first)
                    total, offset = first, -9
                    for quantity in later:
                        total, offset = total + quantity, offset + 1
                        self.publish(offset, total)
                    arrivals.recalculate(OPERATOR)
                    self.assertEqual([self.figures("p"), self.figures("q")], before)
                    update_plan("p", status, None)
                    arrivals.recalculate(OPERATOR)
                    self.assertEqual(self.figures("q"), before[1])
                    record = PlanArrivalOverride.objects.get(plan_id="p", active=True)
                    self.assertEqual((record.next_status, record.received_quantity, record.manual_quantity,
                                      record.through_date), (status, before[0][0], manual, self.at(offset - 1)))
                    # 14.3：填 7、先到 4、T+3 内又到 2 和 3，全部抵上库存认到数（共 9）。
                    expected_recognized = 9 if manual > first else min(first, manual) + before[0][0] - manual
                    self.assertEqual(record.recognized_quantity, expected_recognized)
                    # 之后到的货只给还开着的计划。
                    self.publish(offset + 1, total + 4)
                    arrivals.recalculate(OPERATOR)
                    # 14.3：填 7、先到 4、T+3 内又到 2 和 3，全部抵上库存认到数（共 9），q 不被多算。
                    self.assertEqual(self.figures("q"), (4, 6) if manual > first else (6, 4))
                    if status == "completed":
                        self.assertEqual(self.figures("p"), (before[0][0], 0))
                    transaction.set_rollback(True)

    def test_a_plan_completed_before_it_was_counted_takes_nothing_from_others(self):
        self.plan("q", -11, 10)
        self.publish(-12, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.plan("p", -12, 10)
        update_plan("p", "completed", None)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("q"), (4, 6))

    def test_manual_number_survives_recalculation_and_can_be_cleared(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        result = arrivals.set_received(OPERATOR, "A", 6, self.at(-10), "实收 6 件", 4)
        self.assertEqual((result["item"]["receivedQuantity"], result["item"]["unbackedQuantity"],
                          result["item"]["source"]), (6, 2, "manual"))
        with self.assertRaisesMessage(InventoryApiError, "到货数刚有变化（现在是 6 件）"):
            arrivals.set_received(OPERATOR, "A", 5, self.at(-10), "旧数", 4)
        self.publish(-8, 9)
        arrivals.recalculate(OPERATOR)
        # 14.3：T+3 内新认到的 5 件先抵人工多填的 2 件，剩余 3 件算新到，共 9 件（不再双计成 10）。
        self.assertEqual(self.figures("A"), (9, 1))
        self.assertEqual(self.item("A")["source"], "mixed")
        cleared = arrivals.clear_override(OPERATOR, "A", "录错了", 9)["item"]
        self.assertEqual((cleared["receivedQuantity"], cleared["override"]), (9, None))
        timeline = arrivals.detail("A")["timeline"]
        self.assertEqual([(row["action"], row["receivedBefore"], row["actor"]) for row in timeline],
                         [("received_cleared", 9, "op@example.invalid"),
                          ("received_set", 4, "op@example.invalid")])

    def sales_down(self):
        return patch("inventory.arrivals._fetch_outflows",
                     side_effect=InventoryApiError("销售数据暂时读不到", status=503))

    def test_a_manual_number_is_never_added_to_what_was_computed_before_it(self):
        for ordered, status in ((20, "completed"), (10, "completed"), (10, "cancelled")):
            with self.subTest(ordered=ordered, status=status), transaction.atomic():
                self.plan("A", -10, ordered)
                self.publish(-10, 0)
                self.publish(-9, 7)
                self.ship(-1, 1, code="OTHER")
                arrivals.recalculate(OPERATOR, start=True)
                with self.sales_down():
                    result = arrivals.set_received(OPERATOR, "A", 7, self.at(0), "就是 7 件", 7)
                    self.assertFalse(result["recalculated"])
                    self.assertEqual((result["item"]["receivedQuantity"], result["item"]["outstandingQuantity"],
                                      result["item"]["calcStatus"], result["item"]["unbackedQuantity"]),
                                     (7, ordered - 7, "stale", 0))
                    update_plan("A", status, None)
                record = PlanArrivalOverride.objects.get(plan_id="A", active=True)
                self.assertEqual((record.received_quantity, record.cancelled_quantity), (7, ordered - 7))
                transaction.set_rollback(True)

    def test_a_plan_the_last_calculation_did_not_see_is_not_recorded_as_zero(self):
        self.plan("A", -10, 5)
        self.publish(-10, 0)
        self.publish(-9, 5)
        self.publish(-8, 15)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.plan("B", -9, 10)  # 货到了之后才补录的单
        self.assertEqual((self.item("B")["calcStatus"], self.figures("B")), ("stale", (None, None)))
        with transaction.atomic():
            with self.sales_down():
                arrivals.refresh_before_closing(OPERATOR, "B")
                update_plan("B", "completed", None)
            record = PlanArrivalOverride.objects.get(plan_id="B")
            self.assertEqual((record.received_quantity, record.cancelled_quantity, record.reason),
                             (None, 0, "当时待更新"))
            self.assertTrue(plan_evidence.timeline("B")[0]["detail"]["arrivalOutdated"])
            transaction.set_rollback(True)
        arrivals.refresh_before_closing(OPERATOR, "B")
        update_plan("B", "completed", None)
        record = PlanArrivalOverride.objects.get(plan_id="B")
        self.assertEqual((record.received_quantity, record.cancelled_quantity, record.reason), (10, 0, ""))

    def test_a_closed_plan_keeps_its_count_when_history_changes(self):
        for change in ("snapshot_replaced", "sales_reimported"):
            with self.subTest(change=change), transaction.atomic():
                self.plan("p", -12, 10)
                self.plan("q", -11, 10)
                for offset, quantity in ((-12, 0), (-11, 0), (-10, 0), (-9, 7)):
                    self.publish(offset, quantity)
                self.ship(-1, 1, code="OTHER")
                arrivals.recalculate(OPERATOR, start=True)
                update_plan("p", "completed", None)
                if change == "snapshot_replaced":
                    # 当天快照被白天手工重导覆盖，两段并成一段。
                    replaced = InventoryImportBatch.objects.filter(snapshot_date=self.at(-9)).latest("completed_at")
                    replaced.totals_json = {**replaced.totals_json,
                                            "sourceExportedAt": f"{self.at(-9).isoformat()}T09:27:00+08:00"}
                    replaced.save(update_fields=["totals_json"])
                    self.publish(-8, 7)
                    expected = (0, 10)
                else:
                    self.ship(-11, 3)  # 补来的历史发货让认到的变成 10 件
                    expected = (3, 7)
                arrivals.recalculate(OPERATOR)
                self.assertEqual((self.figures("p"), self.figures("q")), ((7, 0), expected))
                self.assertEqual(sum(PlanArrivalAllocation.objects.values_list("quantity", flat=True)),
                                 sum(InventoryArrivalSegment.objects.values_list("received_quantity", flat=True)))
                transaction.set_rollback(True)

    def test_goods_in_a_segment_crossing_the_manual_date_are_not_lost(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.publish(-8, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        arrivals.set_received(OPERATOR, "A", 4, self.at(-8), "核对是 4 件", 4)
        self.publish(-6, 10)  # 缺 -7 那天，和人工日期并在一段
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (10, 0))
        self.assertTrue(arrivals.plans_view(["A"])["items"][0]["uncertain"])

    def test_an_uncounted_stretch_is_said_so_and_never_judged_by_today(self):
        self.plan("A", -50, 500)
        self.publish(-50, 0)
        self.publish(-25, 0)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        PlanArrivalBaseline.objects.filter(plan_id="A").update(due_date=self.at(-31), grace_until=self.at(-20))
        arrivals.recalculate(OPERATOR)
        value = arrivals.plans_view(["A"])["items"][0]
        # 库存只算到 26 天前：按那天只晚 5 天、没过门槛，按今天判会变成超期。
        self.assertEqual((value["calcStatus"], value["coveredThrough"], value["progress"], value["lateDays"]),
                         ("lagging", self.at(-26).isoformat(), "late", 5))
        self.assertEqual(query_plans({"status": "overdue"})["pagination"]["total"], 0)
        overview = arrivals.summary()
        self.assertEqual((overview["coveredThrough"], overview["laggingCount"], overview["outdatedCount"]),
                         (self.at(-26).isoformat(), 1, 0))

    def test_changed_scope_picks_up_new_stock(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual(arrivals.recalculate(OPERATOR, "changed")["processed"], 0)
        self.publish(-8, 6)
        self.assertEqual(arrivals.summary()["outdatedCount"], 1)
        self.assertEqual(arrivals.recalculate(OPERATOR, "changed")["processed"], 1)
        self.assertEqual(self.figures("A"), (6, 4))

    def test_confirming_today_does_not_turn_an_early_arrival_into_a_late_one(self):
        self.plan("A", -30, 10)
        self.publish(-30, 0)
        self.publish(-20, 0)
        self.publish(-19, 9)
        self.ship(-1, 1, code="OTHER")
        self.publish(-1, 9)
        arrivals.recalculate(OPERATOR, start=True)
        PlanArrivalBaseline.objects.filter(plan_id="A").update(due_date=self.at(-15))
        arrivals.set_received(OPERATOR, "A", 10, self.at(0), "核对实收 10 件", 9)
        value = arrivals.plans_view(["A"])["items"][0]
        self.assertEqual((value["progress"], value["unbackedQuantity"], value["lateDays"]), ("arrived", 1, None))

    def test_completing_after_typing_todays_goods_does_not_hand_them_to_another_plan(self):
        # -1 日到了 30 件，系统只算到前一天。当天填 30、日期当天，随后点完成或取消：
        # 第二天零点快照里出现的这 30 件不能再算给另一条。
        for status in ("completed", "cancelled"):
            with self.subTest(status=status), transaction.atomic():
                self.plan("a", -9, 40)
                self.plan("b", -8, 40)
                for offset in (-10, -9, -5, -4, -3, -2, -1):
                    self.publish(offset, 60)
                self.ship(1, 1, code="OTHER")
                arrivals.recalculate(OPERATOR, start=True)
                arrivals.set_received(OPERATOR, "a", 30, self.at(-1), "当天到的", 0)
                arrivals.refresh_before_closing(OPERATOR, "a")
                update_plan("a", status, None, actor_email="op@example.invalid")
                self.publish(0, 90)
                arrivals.recalculate(OPERATOR)
                self.assertEqual(self.figures("b"), (0, 40))
                record = PlanArrivalOverride.objects.get(plan_id="a", active=True)
                self.assertEqual((record.received_quantity, record.through_date), (30, self.at(-1)))
                transaction.set_rollback(True)

    def test_goods_near_a_plan_completed_before_counting_are_marked_as_a_guess(self):
        done = self.plan("done", -12, 500)
        done.status = "completed"
        done.save()
        self.plan("old", -12, 350)
        self.publish(-12, 0)
        self.publish(-9, 500)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        value = arrivals.plans_view(["old"])["items"][0]
        self.assertEqual((value["uncertain"], value["doubts"]), (True, ["uncounted"]))
        self.assertEqual(arrivals.detail("old")["segments"][0]["doubts"], ["uncounted"])

    def test_late_days_count_from_the_earliest_possible_day_and_a_recount_is_shown(self):
        self.plan("A", -12, 7)
        self.plan("B", -11, 9)  # 同货品还有没结束的计划，这个货品才会继续重算
        self.publish(-12, 0)
        self.publish(-9, 7)  # 缺 -11、-10：货在 -12 到 -10 之间到的
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        PlanArrivalBaseline.objects.filter(plan_id="A").update(due_date=self.at(-13))
        value = arrivals.plans_view(["A"])["items"][0]
        self.assertEqual((value["lastArrivalFrom"], value["lastArrivalDate"], value["lateDays"]),
                         (self.at(-12).isoformat(), self.at(-10).isoformat(), 1))
        update_plan("A", "completed", None)
        self.publish(-9, 5)  # 库存重导后只认到 5
        arrivals.recalculate(OPERATOR)
        value = arrivals.plans_view(["A"])["items"][0]
        self.assertEqual((value["receivedQuantity"], value["recognizedNow"]), (7, 5))

    def test_completing_without_a_calculation_records_nothing_made_up(self):
        self.plan("early", -30, 5)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        self.plan("A", -10, 10)
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual((self.item("early")["calcStatus"], self.figures("early")),
                         ("no_baseline", (None, None)))
        update_plan("early", "completed", None)
        record = PlanArrivalOverride.objects.get(plan_id="early")
        self.assertEqual((record.received_quantity, record.cancelled_quantity), (None, 0))
        self.assertEqual(self.figures("early"), (None, 0))

    def test_stock_in_column_is_stored_as_reference_only(self):
        self.plan("A", -10, 10)
        self.publish(-10, 0)
        self.publish(-9, 4, stockInQuantity=500)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.assertEqual(arrivals.detail("A")["latestStockIn"], 500)
        self.assertEqual(arrivals.summary()["calculatedCount"], 1)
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

    def test_cycle_set_date_is_when_the_days_changed_not_when_the_row_was_touched(self):
        for supplier, saved_days in (("甲厂", 60), ("甲厂", 60), ("乙厂", 30)):
            GuangdongSupplierCycle.objects.update_or_create(
                supplier=supplier, defaults={"lead_days": saved_days, "updated_by": "x"})
        changed_at = timezone.now() - timedelta(days=60)
        for before, at in ((None, changed_at), ({"leadDays": 60, "bufferDays": 7}, timezone.now())):
            # 第二条只改了缓冲天数。
            GuangdongMonitorAudit.objects.create(
                action="supplier", source="页面维护", actor="x", status="saved", created_at=at,
                result={"before": before, "after": {"supplier": "甲厂", "leadDays": 60, "bufferDays": 9}})
        item = GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        after = {"leadDays": 45, "bufferDays": 5, "operatorName": None}
        GuangdongMonitorAudit.objects.create(
            action="item", source="页面维护", actor="x", status="saved", created_at=changed_at,
            content_hash=_digest({"productCode": "P", **after}),
            result={"before": {"leadDays": None, "bufferDays": None}, "after": after})

        def set_at(identifier, supplier):
            plan = self.plan(identifier, -10, 5)
            plan.supplier = supplier
            return plan_evidence.ensure_baseline([plan])[identifier].lead_set_at

        self.assertEqual(set_at("product", "甲厂"), changed_at)
        item.delete()
        self.assertEqual(set_at("supplier", "甲厂"), changed_at)
        self.assertIsNone(set_at("unrecorded", "乙厂"))

    def test_confirming_a_draft_from_dispatch_is_recorded_too(self):
        self.publish(-10, 0)
        plan = self.draft("a@example.invalid", buyer="采购甲", operatorName="运营甲", status="draft")
        with patch("inventory.plans._validate_dispatch_buyer_and_supplier"):
            commit_confirmed_dispatch_plans(
                {"planIds": [plan.id], "syncDingTalk": False, "notifyGroup": False, "skipFreshnessCheck": True},
                "boss@example.invalid")
        first = plan_evidence.timeline(plan.id)[0]
        self.assertEqual((first["action"], first["actor"]), ("confirmed", "boss@example.invalid"))
        self.assertTrue(PlanArrivalBaseline.objects.filter(plan_id=plan.id).exists())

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

    def test_overdue_filter_matches_the_progress_of_each_plan(self):
        self.plan("late", -70, 5)
        self.plan("fresh", -10, 5)
        self.publish(-70, 0)
        self.publish(-1, 0)
        self.ship(-1, 1, code="OTHER")
        self.assertEqual(query_plans({"status": "overdue"})["pagination"]["total"], 0)
        arrivals.recalculate(OPERATOR, start=True)
        items = arrivals.plans_view(["late", "fresh"])["items"]
        self.assertEqual([item["progress"] for item in items], ["overdue", "waiting"])
        page = query_plans({"status": "overdue"})
        self.assertEqual(([item["id"] for item in page["items"]], page["pagination"]["total"]), (["late"], 1))

    def test_completing_from_the_plan_page_calculates_first(self):
        self.plan("A", -10, 5)
        self.publish(-10, 0)
        self.ship(-1, 1, code="OTHER")
        self.publish(-9, 0)
        arrivals.recalculate(OPERATOR, start=True)
        self.plan("B", -10, 3)
        self.publish(-8, 8)
        body = json.dumps({"id": "B", "status": "completed"})
        with patch("inventory.views.verify_principal", return_value=OPERATOR):
            response = self.client.patch(
                "/api/inventory/replenishment", body, content_type="application/json",
                HTTP_X_TERUISI_REQUEST_ID=str(uuid.uuid4()),
                HTTP_X_TERUISI_CONTENT_SHA256=hashlib.sha256(body.encode()).hexdigest())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PlanArrivalOverride.objects.get(plan_id="B").received_quantity, 3)

    def confirmed_then_reimported(self, earlier=(-10, -9, -4, -3, -2)):
        """甲乙各订 40，到了 30 件，人工确认算给甲；当天白天又手工重导了一次库存。"""
        self.plan("A", -9 if len(earlier) > 1 else -2, 40)
        self.plan("B", -8 if len(earlier) > 1 else -2, 40)
        for offset in earlier:
            self.publish(offset, 60)
        self.publish(-1, 90)
        self.ship(1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        arrivals.set_received(OPERATOR, "A", 30, self.at(-2), "收货", self.item("A")["receivedQuantity"])
        self.publish(-1, 91, clock="09:27:00")  # 内容不同才会换批次
        arrivals.recalculate(OPERATOR)

    def close_a(self):
        arrivals.refresh_before_closing(OPERATOR, "A")
        update_plan("A", "completed", None, actor_email=OPERATOR.email)

    def assert_not_counted_again(self):
        # 第二天零点导入后那一段回来，确认过的 30 件还是甲的，乙没有多出来。
        self.publish(0, 90)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.item("A")["receivedQuantity"], 30)
        self.assertEqual(self.figures("B"), (0, 40))

    def test_closing_on_the_day_of_a_reimport_keeps_what_was_confirmed(self):
        self.confirmed_then_reimported()
        self.close_a()
        self.assert_not_counted_again()

    def test_confirming_again_on_the_day_of_a_reimport_counts_once(self):
        self.confirmed_then_reimported()
        arrivals.set_received(OPERATOR, "A", 30, self.at(-3), "按送货单", self.item("A")["receivedQuantity"])
        self.assert_not_counted_again()

    def test_a_reimport_that_takes_the_only_segment_keeps_what_was_confirmed(self):
        self.confirmed_then_reimported(earlier=(-2,))
        self.assertFalse(InventoryArrivalSegment.objects.exists())
        self.close_a()
        self.assert_not_counted_again()

    def test_a_record_cleared_on_the_day_of_a_reimport_is_not_kept(self):
        self.confirmed_then_reimported()
        arrivals.clear_override(OPERATOR, "A", "填错了", self.item("A")["receivedQuantity"])
        self.publish(0, 90)
        arrivals.recalculate(OPERATOR)
        self.assertEqual((self.figures("A"), self.figures("B")), ((30, 10), (0, 40)))
        self.assertFalse(PlanArrivalAllocation.objects.filter(source="manual").exists())

    def complete_checked(self, planned=3):
        """钉钉和网页确认卡结束计划时带“核对时的样子”。"""
        body = json.dumps({"id": "B", "status": "completed",
                           "expected": {"status": "confirmed", "plannedQuantity": planned}})
        with patch("inventory.views.verify_principal", return_value=OPERATOR):
            return self.client.patch(
                "/api/inventory/replenishment", body, content_type="application/json",
                HTTP_X_TERUISI_REQUEST_ID=str(uuid.uuid4()),
                HTTP_X_TERUISI_CONTENT_SHA256=hashlib.sha256(body.encode()).hexdigest())

    def needs_calculating(self):
        self.plan("A", -10, 5)
        self.publish(-10, 0)
        self.ship(-1, 1, code="OTHER")
        self.publish(-9, 0)
        arrivals.recalculate(OPERATOR, start=True)
        self.plan("B", -10, 3)
        self.publish(-8, 8)

    def test_closing_a_checked_plan_calculates_outside_the_locked_write(self):
        self.needs_calculating()
        fetch, depth, inside = arrivals._fetch_outflows, len(connection.savepoint_ids), []

        def spy(*args, **kwargs):
            inside.append(len(connection.savepoint_ids) > depth)
            return fetch(*args, **kwargs)

        with patch("inventory.arrivals._fetch_outflows", side_effect=spy):
            self.assertEqual(self.complete_checked().status_code, 200)
        # 重算时还没进结束计划的事务，也就没占着库存锁。
        record = PlanArrivalOverride.objects.get(plan_id="B", active=True)
        self.assertEqual((inside, record.received_quantity, record.reason), ([False], 3, ""))

    def test_a_database_error_while_calculating_does_not_block_closing(self):
        self.needs_calculating()
        depth = len(connection.savepoint_ids)

        def broken(*_args, **_kwargs):
            # 事务外出错时线上是自动提交，不会带坏后面的语句，这里用保存点模拟；在事务里出错就让它带坏。
            guard = transaction.atomic() if len(connection.savepoint_ids) == depth else nullcontext()
            with guard, connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table")

        with patch("inventory.arrivals._fetch_outflows", side_effect=broken):
            response = self.complete_checked()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(ReplenishmentPlanItem.objects.get(id="B").status, "completed")
        self.assertEqual(PlanArrivalOverride.objects.get(plan_id="B", active=True).reason, "当时待更新")

    def test_calculating_first_does_not_let_a_changed_plan_through(self):
        self.needs_calculating()
        self.assertEqual(self.complete_checked(planned=2).status_code, 409)
        self.assertEqual(ReplenishmentPlanItem.objects.get(id="B").status, "confirmed")
        self.assertFalse(PlanArrivalOverride.objects.filter(plan_id="B").exists())

    def test_the_overdue_filter_is_never_served_from_the_cache(self):
        with patch("inventory.regions.cached_base", return_value={"plans": []}) as cache, \
                patch("inventory.regions.snapshot", return_value=("v",)):
            fresh = regional_read(OPERATOR, "overview", {"planStatus": "overdue"}, "detail", lambda: {"plans": [1]})
            cached = regional_read(OPERATOR, "overview", {"planStatus": None}, "detail", lambda: {"plans": [1]})
        self.assertEqual((fresh["plans"], cached["plans"], cache.call_count), ([1], [], 1))

    def test_when_history_shrinks_the_finished_plan_is_served_first_whatever_the_ids(self):
        # 认到 12 件，编号靠后的那条已完成（10 件），靠前的还开着（2 件）；重导销售后只认到 9 件。
        self.plan("z", -12, 10)
        self.plan("a", -11, 10)
        self.publish(-12, 0)
        self.publish(-10, 0)
        self.publish(-9, 9)
        self.ship(-10, 3)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        update_plan("z", "completed", None)
        self.assertEqual((self.figures("z"), self.figures("a")), ((10, 0), (2, 8)))
        SalesOrderLine.objects.filter(product_code="P").delete()
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("a"), (0, 10))
        self.assertEqual(sum(PlanArrivalAllocation.objects.values_list("quantity", flat=True)), 9)

    def test_a_plan_not_yet_calculated_still_gets_what_already_arrived(self):
        self.plan("A", -12, 10)
        self.publish(-12, 0)
        self.publish(-10, 30)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.plan("B", -11, 20)  # 刚确认，还没重算就有人改了 A
        arrivals.set_received(OPERATOR, "A", 9, self.at(-1), "少到 1 件", 10)
        arrivals.recalculate(OPERATOR)
        self.assertEqual((self.figures("A"), self.figures("B")), ((9, 1), (20, 0)))

    def test_moving_only_the_date_earlier_counts_what_arrived_after_it(self):
        self.plan("A", -12, 100)
        for offset, quantity in ((-12, 0), (-10, 5), (-5, 5), (-4, 45), (-3, 45)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        arrivals.set_received(OPERATOR, "A", 5, self.at(-3), "日期填晚了", 45)
        self.assertEqual(self.figures("A"), (5, 95))
        arrivals.set_received(OPERATOR, "A", 5, self.at(-6), "其实是到那天为止", 5)
        self.assertEqual(self.figures("A"), (45, 55))
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (45, 55))

    def five_in_late(self, ordered=10):
        """订 ordered 件，前天的库存才多出 5 件。"""
        self.plan("A", -9, ordered)
        for offset, quantity in ((-10, 60), (-9, 60), (-5, 60), (-4, 65), (-3, 65)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)

    def fill(self, identifier, quantity, offset):
        arrivals.set_received(
            OPERATOR, identifier, quantity, self.at(offset), "按送货单", self.item(identifier)["receivedQuantity"])

    def test_moving_the_date_earlier_never_counts_the_same_goods_twice(self):
        for quantity, expected in ((5, (5, 5)), (4, (4, 6)), (6, (6, 4))):
            with self.subTest(quantity=quantity), transaction.atomic():
                self.five_in_late()
                self.fill("A", 5, -2)
                self.fill("A", quantity, -7)
                arrivals.recalculate(OPERATOR)
                self.assertEqual(self.figures("A"), expected)
                transaction.set_rollback(True)

    def test_an_early_date_stays_single_when_history_changes(self):
        self.five_in_late()
        self.fill("A", 5, -7)
        self.assertEqual(self.figures("A"), (5, 5))
        # 补进一笔发货：那一段多认到 2 件，只加这 2 件。
        self.ship(-5, 2)
        arrivals.recalculate(OPERATOR)
        self.assertEqual(self.figures("A"), (7, 3))

    def test_confirmed_goods_are_not_handed_to_another_plan_when_the_segment_shrinks(self):
        self.plan("A", -9, 30)
        self.plan("B", -8, 30)
        for offset, quantity in ((-10, 10), (-5, 10), (-4, 10), (-3, 40)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.fill("A", 30, -5)
        self.publish(-3, 39)
        arrivals.recalculate(OPERATOR)
        self.assertEqual([self.figures("A"), self.figures("B")], [(30, 0), (0, 30)])

    def test_confirmed_goods_that_a_reimport_moves_are_not_counted_as_new(self):
        # 中间那天库存重导，已确认的 5 件从后一段挪到前一段。第二个数是重导后那天的库存，78 表示还多认到 3 件。
        for stock, expected in ((75, (15, 5)), (78, (18, 2))):
            with self.subTest(stock=stock), transaction.atomic():
                self.plan("A", -9, 20)
                self.plan("B", -8, 20)
                for offset, quantity in ((-10, 60), (-5, 60), (-4, 70), (-3, 75)):
                    self.publish(offset, quantity)
                self.ship(-1, 1, code="OTHER")
                arrivals.recalculate(OPERATOR, start=True)
                self.fill("A", 15, -7)
                self.publish(-4, stock)
                arrivals.recalculate(OPERATOR)
                self.assertEqual([self.figures("A"), self.figures("B")], [expected, (0, 20)])
                transaction.set_rollback(True)

    def test_closing_counts_stock_imported_since_the_last_calculation(self):
        self.plan("A", -9, 30)
        self.plan("B", -8, 30)
        for offset, quantity in ((-10, 10), (-5, 10), (-4, 10)):
            self.publish(offset, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(OPERATOR, start=True)
        self.publish(-3, 40)
        for sales_down, expected, reason in ((False, 30, ""), (True, 0, "当时待更新")):
            with self.subTest(sales_down=sales_down), transaction.atomic():
                if sales_down:
                    with self.sales_down():
                        arrivals.refresh_before_closing(OPERATOR, "A")
                else:
                    arrivals.refresh_before_closing(OPERATOR, "A")
                update_plan("A", "completed", None, actor_email="op@example.invalid")
                record = PlanArrivalOverride.objects.get(plan_id="A", active=True)
                self.assertEqual((record.received_quantity, record.reason), (expected, reason))
                transaction.set_rollback(True)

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
        self.assertEqual(post(OPERATOR, {"action": "close", "planId": "A", "receivedQuantity": 1,
                                         "expectedReceived": None}).status_code, 400)
        response = post(OPERATOR, {"action": "recalculate", "scope": "changed", "start": True})
        self.assertEqual((response.status_code, response.json()["processed"]), (200, 1))
