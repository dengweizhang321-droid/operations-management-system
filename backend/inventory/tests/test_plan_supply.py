"""2-7 补货建议改扣“未到数量”：扣减口径和对比命令。"""
from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import TestCase

from ai_assistant import schedule_monitor
from inventory import arrivals, guangdong, plan_supply, query
from inventory.models import (
    GuangdongMonitorItem,
    InventoryOperatingSettings,
    PlanArrivalBaseline,
    ReplenishmentPlanItem,
)
from inventory.plans import update_plan
from inventory.plans import confirmed_plan_quantities
from inventory.revisions import revision_value

from . import test_arrivals as flow


class SupplyFixtures(TestCase):
    setUp = flow.ArrivalFlowTests.setUp
    at = flow.ArrivalFlowTests.at
    publish = flow.ArrivalFlowTests.publish
    ship = flow.ArrivalFlowTests.ship

    def plan(self, identifier, quantity, ordered, warehouse="广东仓", status="confirmed", code="P", **values):
        return ReplenishmentPlanItem.objects.create(
            id=identifier, source_batch_id=values.pop("batch", "test"), product_code=code, product_name="Test",
            warehouse=warehouse, status=status, planned_quantity=quantity, suggested_quantity=quantity,
            order_date=self.at(ordered), **values)

    def supply(self, identifier):
        plan = ReplenishmentPlanItem.objects.get(id=identifier)
        item = plan_supply.confirmed_supply([plan], self.today)[0]
        return item.deducted, item.overdue

    def arrive(self, quantity):
        """下单前一天库存 0，之后到货 quantity 件并算过到货。"""
        self.publish(-10, 0)
        self.publish(-9, quantity)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(flow.OPERATOR, start=True)


class PlanSupplyTests(SupplyFixtures):
    def test_guangdong_deducts_what_has_not_arrived(self):
        self.plan("A", 10, -10)
        self.arrive(4)
        self.assertEqual(self.supply("A"), (6, 0))

    def test_guangdong_fully_arrived_deducts_nothing(self):
        self.plan("A", 10, -10)
        self.arrive(10)
        self.assertEqual(self.supply("A"), (0, 0))

    def test_guangdong_not_calculated_yet_deducts_the_order(self):
        self.plan("A", 10, -10)
        self.assertEqual(self.supply("A"), (10, 0))

    def test_a_failed_calculation_deducts_the_order_until_the_threshold(self):
        self.plan("A", 10, -10)
        self.arrive(4)
        arrivals._mark_failed("P", "boom")
        self.assertEqual(self.supply("A"), (10, 0))
        PlanArrivalBaseline.objects.filter(plan_id="A").update(grace_until=self.at(-1))
        self.assertEqual(self.supply("A"), (0, 10))

    def test_guangdong_stops_the_day_after_the_threshold(self):
        # 门槛日 = 应到日 + 30 天。
        self.plan("ON", 10, -50, expected_arrival_date=self.at(-30), code="ON")
        self.plan("PAST", 10, -50, expected_arrival_date=self.at(-31), code="PAST")
        self.assertEqual(self.supply("ON"), (10, 0))
        self.assertEqual(self.supply("PAST"), (0, 10))
        self.assertFalse(PlanArrivalBaseline.objects.exists())

    def test_guangdong_without_a_due_date_uses_sixty_days_after_ordering(self):
        self.plan("ON", 10, -60, code="ON")
        self.plan("PAST", 10, -61, code="PAST")
        self.assertEqual((self.supply("ON"), self.supply("PAST")), ((10, 0), (0, 10)))

    def test_guangdong_keeps_the_recorded_threshold_and_only_the_rest_is_overdue(self):
        self.plan("A", 10, -10)
        self.arrive(4)
        PlanArrivalBaseline.objects.filter(plan_id="A").update(grace_until=self.at(-1))
        self.assertEqual(self.supply("A"), (0, 6))

    def test_other_warehouses_keep_the_self_operated_window(self):
        self.plan("ON", 7, -30, warehouse="京东自营仓", code="ON")
        self.plan("PAST", 7, -31, warehouse="京东自营仓", code="PAST")
        self.plan("LATER", 7, -40, warehouse="京东自营仓", code="LATER", expected_arrival_date=self.at(0))
        self.plan("LATE", 7, -40, warehouse="京东自营仓", code="LATE", expected_arrival_date=self.at(-1))
        self.assertEqual([self.supply(key) for key in ("ON", "PAST", "LATER", "LATE")],
                         [(7, 0), (0, 7), (7, 0), (0, 7)])

    def test_only_confirmed_plans_are_counted(self):
        for status in ("draft", "completed", "cancelled"):
            self.plan(status, 5, -5, status=status)
        self.plan("A", 3, -5)
        self.plan("B", 4, -5, warehouse="京东自营仓")
        self.assertEqual(plan_supply.plan_supply(["P"], self.today),
                         ({("广东仓", "P"): 3, ("京东自营仓", "P"): 4}, {}))


class NotYetInStockTests(SupplyFixtures):
    """从在途里减掉的到货，必须是当前可用库存里已经含有的。最新快照是昨天零点。"""

    def setUp(self):
        super().setUp()
        self.plan("A", 10, -10)
        self.publish(-10, 0)
        self.publish(-2, 0)
        self.publish(-1, 4)  # 库存里认到 4 件
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(flow.OPERATOR, start=True)

    def confirm(self, quantity, offset):
        value = arrivals.describe([ReplenishmentPlanItem.objects.get(id="A")])["A"]
        arrivals.set_received(flow.OPERATOR, "A", quantity, self.at(offset), "点过货", value["receivedQuantity"])

    def next_stock(self, quantity):
        self.publish(0, quantity)
        arrivals.recalculate(flow.OPERATOR)

    def total(self):
        return plan_supply.plan_supply(["P"], self.today)[0].get(("广东仓", "P"), 0)

    def release(self):
        plans = [ReplenishmentPlanItem.objects.get(id="A")]
        return plan_supply.released_follow_ids(plans), plan_supply.arrived_follow_ids(plans)

    def test_a_number_confirmed_up_to_today_stays_in_transit_until_the_next_stock(self):
        self.confirm(10, 0)
        self.assertEqual(self.supply("A"), (6, 0))
        self.assertEqual(self.release(), (set(), set()))

    def test_it_comes_off_once_a_later_stock_is_in(self):
        self.confirm(10, -1)
        self.next_stock(10)
        self.assertEqual(self.supply("A"), (0, 0))
        self.assertEqual(self.release()[1], {"A"})

    def test_the_day_of_the_snapshot_itself_is_not_in_it(self):
        self.confirm(10, -1)
        self.assertEqual(self.supply("A"), (6, 0))

    def test_the_day_before_the_snapshot_is_in_it(self):
        # 14.3：T 到 T+3（相对库存快照日 -1）仍算在途；过了 T+3（如 -5）才从在途去掉。
        self.confirm(10, -2)
        self.assertEqual(self.supply("A"), (6, 0))
        self.confirm(10, -5)
        self.assertEqual(self.supply("A"), (0, 0))

    def test_a_second_import_on_the_same_day_does_not_take_it_off_early(self):
        self.confirm(10, -1)
        self.publish(-1, 10, clock="14:00:00")
        arrivals.recalculate(flow.OPERATOR)
        # 白天的库存不当分段点，这天认到的 4 件也暂时认不出：全按在途扣，只会少订。
        self.assertEqual(self.supply("A"), (10, 0))

    def test_correcting_downwards_today_gives_the_difference_back(self):
        self.confirm(2, 0)
        self.assertEqual(self.supply("A"), (8, 0))

    def test_an_overdue_plan_still_counts_what_arrived_today(self):
        PlanArrivalBaseline.objects.filter(plan_id="A").update(grace_until=self.at(-1))
        self.confirm(7, 0)
        self.assertEqual(self.supply("A"), (3, 3))
        self.assertEqual(self.release()[0], set())

    def test_closing_right_after_confirming_keeps_the_arrived_goods_in_transit(self):
        for status in ("completed", "cancelled"):
            with self.subTest(status=status), transaction.atomic():
                self.confirm(7, -1)
                update_plan("A", status, None, actor_email="x@example.invalid")
                # 没来的 3 件不会再来，到了还没入账的 3 件还要算。
                self.assertEqual(self.total(), 3)
                self.assertEqual(self.release()[0], set())
                self.next_stock(7)
                self.assertEqual(self.total(), 0)
                self.assertEqual(self.release()[0], {"A"} if status == "completed" else set())
                transaction.set_rollback(True)

    def test_closing_without_a_number_leaves_nothing_in_transit(self):
        update_plan("A", "completed", None, actor_email="x@example.invalid")
        self.assertEqual(self.total(), 0)
        self.assertEqual(self.release()[0], {"A"})


class CompareCommandTests(SupplyFixtures):
    def setUp(self):
        super().setUp()
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True)
        for offset in range(-30, 0):
            self.ship(offset, 2)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)

    def run_command(self):
        output = StringIO()
        call_command("compare_plan_supply", out=str(self.out), stdout=output)
        table = next(self.out.glob("*.csv"))
        with table.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle)), output.getvalue()

    def stored(self):
        return (list(ReplenishmentPlanItem.objects.order_by("id").values()),
                list(PlanArrivalBaseline.objects.order_by("plan_id").values()))

    def test_it_shows_both_figures_and_writes_nothing(self):
        self.publish(0, 5)
        self.plan("A", 40, -70)  # 超过下单后 60 天，没算过到货
        self.plan("D", 4, -1, status="draft")
        arrivals.recalculate(flow.OPERATOR, start=True)
        before = self.stored()
        rows, output = self.run_command()
        self.assertEqual(self.stored(), before)
        row = next(item for item in rows if item["货品"] == "P" and item["仓"] == "广东仓")
        self.assertEqual((row["现在扣"], row["改后扣"], row["超期未到件数"], row["变化原因"]),
                         ("44", "4", "40", "超期未到"))
        overview = query._uncached_overview_items(flow.OPERATOR, {})[1]
        live = next(item for item in overview if item["productCode"] == "P")
        self.assertEqual(row["改后建议"], str(live["suggestedQuantity"]))
        self.assertGreater(int(row["改后建议"]), int(row["现在建议"]))
        self.assertIn("建议量增加 1 个货品仓", output)
        self.assertIn("自营补货汇总的扣减没有变化", output)

    def test_it_names_the_products_the_morning_message_would_add(self):
        self.publish(0, 5)
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        self.plan("A", 40, -5, status="completed", guangdong_health={"active": True})
        rows, output = self.run_command()
        row = next(item for item in rows if item["仓"] == "广东仓")
        self.assertEqual(row["监控跟进是否会变"], "会")
        self.assertIn("广东仓监控不再按“跟进”处理的货品 1 个，其中每天 9 点的消息会多报 1 个：P。", output)
        self.assertIn("改后每天 9 点的消息一共会报 1 个（现在 0 个）。", output)
        self.assertNotIn("货已到齐", output)

    def test_it_counts_fully_arrived_plans_separately(self):
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        self.plan("A", 40, -10)
        # 到货当天也发了 3 件：库存只净增 37，监控算出还剩 3，到货核销认到 40。
        self.publish(-10, 0)
        self.publish(-9, 37)
        self.ship(-10, 3, code="P")
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(flow.OPERATOR, start=True)
        self.assertEqual(self.supply("A"), (0, 0))
        rows, output = self.run_command()
        row = next(item for item in rows if item["仓"] == "广东仓")
        self.assertEqual(row["监控跟进是否会变"], "会")
        self.assertIn("改后每天 9 点的消息一共会报 1 个（现在 0 个）。", output)
        self.assertNotIn("货已到齐", output)

    def test_it_leaves_both_columns_empty_when_the_overview_gives_no_suggestion(self):
        self.publish(0, 5)
        self.plan("A", 40, -70)
        arrivals.recalculate(flow.OPERATOR, start=True)
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=False)
        rows, output = self.run_command()
        row = next(item for item in rows if item["仓"] == "广东仓")
        self.assertEqual((row["现在建议"], row["改后建议"], row["现在扣"], row["改后扣"]), ("", "", "40", "0"))
        self.assertIn("没有给出补货建议", output)

    def test_it_stops_when_the_new_column_differs_from_the_live_overview(self):
        self.publish(0, 5)
        real = query._uncached_overview_items

        def drifted(principal, options):
            result = list(real(principal, options))
            result[1][0]["suggestedQuantity"] = 999
            return tuple(result)

        with patch.object(query, "_uncached_overview_items", drifted), self.assertRaisesMessage(
                CommandError, "“改后”列和线上不一致"):
            self.run_command()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_it_refuses_when_no_arrival_was_ever_worked_out(self):
        self.publish(0, 5)
        self.plan("A", 40, -5)
        for failed in (False, True):
            if failed:
                arrivals.recalculate(flow.OPERATOR, start=True)
                arrivals._mark_failed("P", "boom")
            with self.assertRaisesMessage(CommandError, "到货一个都还没算出来过"):
                self.run_command()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_it_says_which_products_still_need_recalculating(self):
        self.publish(0, 5)
        self.plan("A", 40, -5)
        arrivals.recalculate(flow.OPERATOR, start=True)
        self.publish(0, 6, clock="09:00:00")  # 新库存进来还没重算
        self.plan("B", 8, -5, code="NEW")     # 刚建、没算过
        rows, output = self.run_command()
        self.assertTrue(output.startswith("【注意】有 2 个货品的到货没有按现在的库存和计划算出来"), output)
        self.assertIn("不可信的货品：NEW（没算过）、P（没重算）。", output)
        row = next(item for item in rows if item["货品"] == "P" and item["仓"] == "广东仓")
        self.assertEqual(row["到货数可不可信（2 个货品不可信）"], "不可信：没重算")

    def test_it_marks_nothing_when_everything_is_up_to_date(self):
        self.publish(0, 5)
        self.plan("A", 40, -5)
        arrivals.recalculate(flow.OPERATOR, start=True)
        rows, output = self.run_command()
        self.assertNotIn("【注意】", output)
        self.assertEqual(rows[0]["到货数可不可信"], "")

    def test_it_lists_goods_that_arrived_but_are_not_in_stock_yet(self):
        self.publish(-10, 18)  # 之后每天发 2 件，库存跟着降，系统认不到到货
        self.publish(-1, 0)
        self.ship(-1, 1, code="OTHER")
        self.plan("A", 40, -5)
        self.plan("B", 30, -5, batch="b")
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "A", 40, self.today, "到了", 0)
        arrivals.set_received(flow.OPERATOR, "B", 30, self.today, "到了", 0)
        update_plan("B", "completed", None, actor_email="x@example.invalid")
        rows, _output = self.run_command()
        row = next(item for item in rows if item["货品"] == "P" and item["仓"] == "广东仓")
        self.assertEqual((row["现在扣"], row["改后扣"], row["变化原因"]), ("40", "70", "到货还没进库存"))


class SwitchedDeductionTests(SupplyFixtures):
    def setUp(self):
        super().setUp()
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True)
        for offset in range(-30, 0):
            self.ship(offset, 2)

    def overview(self):
        result = query.inventory_overview(flow.OPERATOR, {})
        item = next(row for row in result["items"] if row["productCode"] == "P" and row["warehouse"] == "广东仓")
        sample = next(row for row in result["mapping"]["samples"] if row["productCode"] == "P")
        return item, sample["alertReason"]

    def test_the_overview_deducts_what_has_not_arrived_and_says_what_it_dropped(self):
        self.plan("A", 40, -10)
        self.plan("OLD", 350, -70)  # 过了下单后 60 天
        self.plan("D", 3, -1, status="draft")
        self.publish(-1, 5)
        item, reason = self.overview()
        self.assertEqual((item["plannedInTransitQuantity"], item["overduePlanQuantity"]), (43, 350))
        self.assertIn("另有 350 件超期未到，不再算在途", reason)
        self.assertNotIn("在途按库存推算", reason)
        self.assertIsNone(item["suggestionNote"])

    def test_the_overview_and_the_self_operated_summary_use_the_same_figures(self):
        self.plan("A", 10, -10)
        self.plan("OLD", 7, -70)
        self.plan("JD", 5, -31, warehouse="京东自营仓")
        self.arrive(4)
        open_plans, overdue = confirmed_plan_quantities(["P"], self.today)
        item, _reason = self.overview()
        self.assertEqual(
            (open_plans[("广东仓", "P")], overdue[("广东仓", "P")]),
            (item["plannedInTransitQuantity"], item["overduePlanQuantity"]))
        self.assertEqual(overdue[("京东自营仓", "P")], 5)

    def test_completed_plans_of_the_latest_batch_are_still_deducted_in_full(self):
        self.publish(-1, 5)
        latest = query._latest_batch("stock")
        self.plan("DONE", 9, -5, status="completed", batch=latest.id)
        self.plan("GONE", 8, -5, status="completed")
        self.assertEqual(self.overview()[0]["plannedInTransitQuantity"], 9)

    def test_changed_arrival_figures_move_the_cache_version_and_leave_plans_alone(self):
        self.plan("A", 10, -10)
        self.publish(-10, 0)
        self.publish(-9, 4)
        self.ship(-1, 1, code="OTHER")
        before = self.stored_plans()

        def moved(action):
            start = revision_value()
            action()
            return revision_value() != start

        self.assertTrue(moved(lambda: arrivals.recalculate(flow.OPERATOR, start=True)))
        self.assertFalse(moved(lambda: arrivals.recalculate(flow.OPERATOR)))
        self.assertTrue(moved(lambda: arrivals.set_received(flow.OPERATOR, "A", 7, self.at(-9), "点过货", 6)))
        self.assertTrue(moved(lambda: arrivals.clear_override(flow.OPERATOR, "A", "撤回", 7)))
        self.assertTrue(moved(lambda: arrivals._mark_failed("P", "boom")))
        self.assertFalse(moved(lambda: arrivals._mark_failed("P", "boom")))
        self.assertTrue(moved(lambda: arrivals.recalculate(flow.OPERATOR)))
        self.assertEqual(self.stored_plans(), before)

    def test_a_number_filled_in_today_does_not_raise_the_suggestion(self):
        InventoryOperatingSettings.objects.filter(id=1).update(target_days=300)
        self.plan("A", 300, -6)
        for offset in range(-8, 1):
            self.publish(offset, 94 - 2 * offset)  # 只出不进
        arrivals.recalculate(flow.OPERATOR, start=True)
        before = self.overview()[0]
        figures = before["plannedInTransitQuantity"], before["suggestedQuantity"]
        self.assertEqual(figures[0], 300)
        self.assertGreater(figures[1], 0)
        for step in (
            lambda: arrivals.set_received(flow.OPERATOR, "A", 300, self.today, "到了", 0),
            lambda: update_plan("A", "completed", None, actor_email="x@example.invalid"),
        ):
            step()
            item = self.overview()[0]
            self.assertEqual((item["plannedInTransitQuantity"], item["suggestedQuantity"]), figures)

    def stored_plans(self):
        return list(ReplenishmentPlanItem.objects.order_by("id").values())


class FollowUpReleaseTests(SupplyFixtures):
    """广东仓监控：超期未到、已经点了完成的计划不再算“跟进”。"""

    def setUp(self):
        super().setUp()
        for offset in range(-30, 0):
            self.ship(offset, 2)
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        self.publish(0, 5)

    def row(self):
        data = guangdong.monitor(flow.OPERATOR, {})
        return next(item for item in data["items"] if item["productCode"] == "P")

    def follow(self, ordered, status="confirmed"):
        ReplenishmentPlanItem.objects.all().delete()
        self.plan("A", 40, ordered, status=status, guangdong_health={"active": True})
        row = self.row()
        return (row["riskSource"] == "备货跟进", row["replenished"], row["statusTagCode"],
                schedule_monitor._is_replenished(row))

    def test_an_open_plan_within_the_threshold_is_still_followed_up(self):
        # 型号周期 45 天：应到日 = 下单 + 45，门槛日再加 30 天。
        self.assertEqual(self.follow(-75)[:2], (True, True))
        self.assertTrue(self.follow(-75)[3])

    def test_an_overdue_plan_is_judged_by_stock_again(self):
        self.assertEqual(self.follow(-76), (False, False, "urgent", False))

    def test_a_completed_plan_is_judged_by_stock_again(self):
        self.assertEqual(self.follow(-5, status="completed"), (False, False, "urgent", False))

    def test_an_overdue_plan_without_the_waiting_cycle_does_not_count_as_restocked(self):
        ReplenishmentPlanItem.objects.all().delete()
        self.plan("A", 40, -76)
        row = self.row()
        self.assertEqual((row["replenished"], schedule_monitor._is_replenished(row)), (False, False))
        self.assertEqual(row["replenishmentQuantity"], 40)

    def test_a_fully_arrived_plan_is_judged_by_stock_again(self):
        # 订 40。到货当天也发了 3 件：库存只净增 37，监控算出还剩 3，到货核销认到 40。
        ReplenishmentPlanItem.objects.all().delete()
        self.plan("A", 40, -10)
        self.publish(-10, 0)
        self.publish(-9, 37)
        for offset in range(-8, 0):
            self.publish(offset, 5)
        self.ship(-10, 3)
        arrivals.recalculate(flow.OPERATOR, start=True)
        self.assertEqual(self.supply("A"), (0, 0))
        row = self.row()
        self.assertEqual(row["replenishmentRemainingQuantity"], 3)
        self.assertEqual((row["replenishmentReleased"], row["replenished"], schedule_monitor._is_replenished(row)),
                         (True, False, False))
        self.assertIn(row["risk"], schedule_monitor.ALERT_LABELS)
        self.assertEqual(ReplenishmentPlanItem.objects.get(id="A").status, "confirmed")
