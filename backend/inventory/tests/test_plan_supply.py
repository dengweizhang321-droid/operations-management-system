"""2-7 补货建议改扣“未到数量”：扣减口径和对比命令。"""
from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from inventory import arrivals, plan_supply, query
from inventory.models import (
    GuangdongMonitorItem,
    InventoryOperatingSettings,
    PlanArrivalBaseline,
    ReplenishmentPlanItem,
)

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
        self.assertEqual(row["现在建议"], str(live["suggestedQuantity"]))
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
        self.assertEqual(row["监控跟进是否会变"], "货到齐也放出才会")
        self.assertIn("改后每天 9 点的消息一共会报 0 个（现在 0 个）。", output)
        self.assertIn("另有 1 个货已到齐、没点“完成”的货品仍按“跟进”处理；如果也放出，会再多报 1 个：P，一共 1 个。", output)

    def test_it_leaves_both_columns_empty_when_the_overview_gives_no_suggestion(self):
        self.publish(0, 5)
        self.plan("A", 40, -70)
        arrivals.recalculate(flow.OPERATOR, start=True)
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=False)
        rows, output = self.run_command()
        row = next(item for item in rows if item["仓"] == "广东仓")
        self.assertEqual((row["现在建议"], row["改后建议"], row["现在扣"], row["改后扣"]), ("", "", "40", "0"))
        self.assertIn("没有给出补货建议", output)

    def test_it_stops_when_the_current_column_differs_from_the_live_overview(self):
        self.publish(0, 5)
        real = query._uncached_overview_items

        def drifted(principal, options):
            result = list(real(principal, options))
            result[1][0]["suggestedQuantity"] = 999
            return tuple(result)

        with patch.object(query, "_uncached_overview_items", drifted), self.assertRaisesMessage(
                CommandError, "“现在”列和线上不一致"):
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
