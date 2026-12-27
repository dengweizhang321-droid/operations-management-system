"""第十四节：仓库晚入库（14.2 提醒、14.3 最多等 3 天继续算在途、14.5 T7 完成后误报修复）。"""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from inventory import arrival_rules as rules, arrivals, bi_projection, guangdong, pi_business, plan_supply, query
from inventory.models import (
    GuangdongMonitorItem,
    InventoryArrivalState,
    InventoryOperatingSettings,
    PlanArrivalAllocation,
    PlanArrivalOverride,
    ReplenishmentPlanItem,
)
from inventory.plans import update_plan
from . import test_arrivals as flow


D = date(2026, 12, 1)


def _day(offset: int) -> date:
    return D + timedelta(days=offset)


def _usable(*offsets: int) -> list[rules.Usable]:
    return [rules.Usable(_day(offset), f"b{offset}") for offset in offsets]


class PendingStockInRulesTests(SimpleTestCase):
    """14.1 / 14.3 推演表：订 500，可用 100，目标 800，正确建议一直是 200。"""

    def _simulate(
        self,
        *,
        manual_qty: int,
        manual_day: int,
        arrivals_by_day: dict[int, int],
        through_stock_day: int,
        order_day: int = 0,
        planned: int = 500,
        extra_plans: list[rules.Plan] | None = None,
        status: str = "confirmed",
        closed_through: int | None = None,
        closed_received: int | None = None,
    ):
        stamp = timezone.now()
        override = rules.Override("set", manual_qty, _day(manual_day))
        main = rules.Plan(
            "main", status, _day(order_day), stamp, planned, override,
            closed_received=closed_received if closed_received is not None else manual_qty,
            closed_through=_day(closed_through) if closed_through is not None else None,
        )
        plans = [main, *(extra_plans or [])]
        days = _usable(*range(order_day, through_stock_day + 1))
        stock: dict[str, int] = {}
        total = 100
        for offset in range(order_day, through_stock_day + 1):
            if offset > order_day:
                total += arrivals_by_day.get(offset - 1, 0)
            stock[f"b{offset}"] = total
        segments = rules.build_segments(days, _day(order_day), stock, {}, _day(through_stock_day + 5))
        allocations, _left = rules.allocate(plans, segments, days)
        main_manual = sum(a.quantity for a in allocations if a.plan_id == "main" and a.source == "manual")
        main_est = sum(a.quantity for a in allocations if a.plan_id == "main" and a.source == "estimated")
        main_received = main_manual + main_est
        allocated_main = main_received
        snap = _day(through_stock_day)
        pending = (
            max(0, main_received - allocated_main)
            if _day(manual_day) + timedelta(days=rules.PENDING_STOCKIN_WAIT_DAYS) >= snap
            else 0
        )
        # When manual isn't yet matched in segments, received_total = manual_qty + main_est
        display_received = manual_qty + main_est
        pending = (
            max(0, display_received - allocated_main)
            if _day(manual_day) + timedelta(days=rules.PENDING_STOCKIN_WAIT_DAYS) >= snap
            else 0
        )
        in_transit = max(0, planned - display_received) + pending
        available = stock[f"b{through_stock_day}"]
        for extra in extra_plans or []:
            extra_got = sum(a.quantity for a in allocations if a.plan_id == extra.id)
            in_transit += max(0, extra.planned - extra_got)
        target = 800 + (planned if extra_plans else 0)
        suggested = max(0, target - available - in_transit)
        return {
            "available": available,
            "received": display_received,
            "manual_matched": main_manual,
            "suggested": suggested,
            "allocations": allocations,
            "segments": segments,
        }

    def test_row1_late_one_day_stays_200_and_marks_manual_offset(self):
        # 12-20 (day 19) 到 300 并当天填 300，仓库 12-21 (day 20) 才入库
        day19 = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={20: 300}, through_stock_day=19)
        day20 = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={20: 300}, through_stock_day=20)
        day21 = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={20: 300}, through_stock_day=21)
        self.assertEqual((day19["available"], day19["received"], day19["suggested"]), (100, 300, 200))
        self.assertEqual((day20["available"], day20["received"], day20["suggested"]), (100, 300, 200))
        self.assertEqual((day21["available"], day21["received"], day21["suggested"]), (400, 300, 200))
        offset_alloc = [a for a in day21["allocations"] if a.plan_id == "main" and a.source == "manual"]
        self.assertEqual(len(offset_alloc), 1)
        self.assertEqual(offset_alloc[0].basis, "manual_offset")

    def test_row2_mistakenly_picked_yesterday_stays_200(self):
        # 12-20 (day 19) 到货错选昨天 12-19 (day 18)，仓库 12-21 (day 20) 入库
        for snap in (19, 20, 21):
            with self.subTest(snap=snap):
                res = self._simulate(manual_qty=300, manual_day=18, arrivals_by_day={20: 300}, through_stock_day=snap)
                self.assertEqual(res["suggested"], 200)
                if snap == 21:
                    self.assertEqual(res["received"], 300)

    def test_row3_dual_plans_first_filled_late_one_day(self):
        stamp = timezone.now()
        second = rules.Plan("second", "confirmed", _day(1), stamp + timedelta(seconds=1), 500)
        res = self._simulate(
            manual_qty=300, manual_day=19, arrivals_by_day={20: 300}, through_stock_day=21,
            planned=300, extra_plans=[second],
        )
        second_got = sum(a.quantity for a in res["allocations"] if a.plan_id == "second")
        self.assertEqual((res["received"], second_got, res["suggested"]), (300, 0, 200))

    def test_row4_300_then_next_day_100_counts_400_total(self):
        res = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={20: 300, 21: 100}, through_stock_day=22)
        self.assertEqual((res["available"], res["received"], res["suggested"]), (500, 400, 200))

    def test_row5_friday_to_monday_late_three_days_stays_200(self):
        # day 19 填 300，day 22 (T+3) 才入库
        for snap in (19, 20, 21, 22, 23):
            with self.subTest(snap=snap):
                res = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={22: 300}, through_stock_day=snap)
                self.assertEqual(res["suggested"], 200)
                if snap == 23:
                    self.assertEqual((res["received"], res["manual_matched"]), (300, 300))

    def test_row6_late_five_days_drops_after_3_days_then_double_counts_after_stockin(self):
        # day 19 填 300，day 24 (T+5) 才入库
        day23 = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={24: 300}, through_stock_day=23)
        day25 = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={24: 300}, through_stock_day=25)
        self.assertEqual(day23["suggested"], 500)
        self.assertEqual((day25["available"], day25["received"]), (400, 500))

    def test_row7_same_day_stockin_unchanged(self):
        res = self._simulate(manual_qty=300, manual_day=19, arrivals_by_day={19: 300}, through_stock_day=20)
        self.assertEqual((res["available"], res["received"], res["suggested"]), (400, 300, 200))
        manual_alloc = [a for a in res["allocations"] if a.plan_id == "main" and a.source == "manual"]
        self.assertEqual(manual_alloc[0].basis, "manual")

    def test_closed_plan_absorbs_late_arrival_within_3_days_and_keeps_other_plan_clean(self):
        stamp = timezone.now()
        second = rules.Plan("second", "confirmed", _day(1), stamp + timedelta(seconds=1), 500)
        res = self._simulate(
            manual_qty=300, manual_day=19, arrivals_by_day={20: 300}, through_stock_day=21,
            planned=500, extra_plans=[second], status="completed", closed_through=19, closed_received=300,
        )
        second_got = sum(a.quantity for a in res["allocations"] if a.plan_id == "second")
        self.assertEqual((res["manual_matched"], second_got), (300, 0))


class UnseenArrivalsEndToEndTests(TestCase):
    """14.2 提醒生命周期、14.5 T7、总览/AI/驾驶舱字段及 0 改动红线。"""

    setUp = flow.ArrivalFlowTests.setUp
    at = flow.ArrivalFlowTests.at
    publish = flow.ArrivalFlowTests.publish
    ship = flow.ArrivalFlowTests.ship

    def plan(self, identifier, quantity, ordered, warehouse="广东仓", status="confirmed", code="P", **values):
        return ReplenishmentPlanItem.objects.create(
            id=identifier, source_batch_id=values.pop("batch", "test"), product_code=code, product_name="切肉机",
            warehouse=warehouse, status=status, planned_quantity=quantity, suggested_quantity=quantity,
            order_date=self.at(ordered), **values,
        )

    def _seed_sales(self, code="P", daily=10):
        for offset in range(-30, 0):
            self.ship(offset, daily, code=code)

    def test_reminder_lifecycle_and_text_formats(self):
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True, target_days=80)
        self._seed_sales("P", daily=10)
        self.publish(-10, 110)
        self.publish(-9, 100)
        self.plan("A", 500, -10)
        arrivals.recalculate(flow.OPERATOR, start=True)

        # Day 0: 填 300，日期 = 最新快照日 (-9)
        arrivals.set_received(flow.OPERATOR, "A", 300, self.at(-9), "到了", 0)
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=False), {})
        today_seen = plan_supply.unseen_arrivals(["P"], include_today=True)
        self.assertEqual(today_seen["P"]["quantity"], 300)
        self.assertEqual(today_seen["P"]["status"], "waiting")
        self.assertEqual(today_seen["P"]["shortNote"], "300 件等入库")

        # Day 1..3: 每天正常出库 10 件（库存按 100→90→80→70→60 下降，确保没有假到货）
        day0_ov = query.inventory_overview(flow.OPERATOR, {})
        day0_suggested = next(row for row in day0_ov["items"] if row["productCode"] == "P")["suggestedQuantity"]
        self.publish(-8, 90)
        arrivals.recalculate(flow.OPERATOR)
        ov = query.inventory_overview(flow.OPERATOR, {})
        item = next(row for row in ov["items"] if row["productCode"] == "P")
        sample = next(row for row in ov["mapping"]["samples"] if row["productCode"] == "P")
        self.assertIsNone(item["suggestionNote"])
        self.assertEqual(item["suggestedQuantity"], day0_suggested + 10)  # 可用少了 10，在途不变，所以只多 10
        self.assertEqual(item["unseenArrival"]["shortNote"], "300 件等入库")
        self.assertIn("还没入库，仍算在途", item["unseenArrival"]["fullNote"])
        self.assertIn(item["unseenArrival"]["fullNote"], sample["alertReason"])
        self.assertEqual(sample["warehouseOptions"][0]["unseenArrival"]["shortNote"], "300 件等入库")

        # AI 草稿预览带上全文但不拦截
        prepared, _res, _item = pi_business.prepare(
            {"warehouse": "广东仓", "productCode": "P", "acknowledgeStale": True}, flow.OPERATOR,
        )
        self.assertEqual(prepared["preview"]["unseenArrivalNote"], item["unseenArrival"]["fullNote"])

        # Day 4 (T+4 = -5): 超期，不再算在途，建议跳回 +300（加出库 30）
        for offset, stock in ((-7, 80), (-6, 70), (-5, 60)):
            self.publish(offset, stock)
        arrivals.recalculate(flow.OPERATOR)
        late_ov = query.inventory_overview(flow.OPERATOR, {})
        late_item = next(row for row in late_ov["items"] if row["productCode"] == "P")
        self.assertEqual(late_item["suggestedQuantity"], day0_suggested + 40 + 300)
        self.assertEqual(late_item["unseenArrival"]["status"], "overdue")
        self.assertEqual(late_item["unseenArrival"]["shortNote"], "300 件可能没入库")
        self.assertIn("过了 3 天库存仍没加上，已不算在途，建议可能偏多，下单前先核对", late_item["unseenArrival"]["fullNote"])
        self.assertIn("先核对再补货", late_item["unseenArrival"]["plainNote"])
        self.assertIsNone(late_item["suggestionNote"])

        # Day 8 (T+8 = -1): 超过 7 天提醒自动消失
        for offset, stock in ((-4, 50), (-3, 40), (-2, 30), (-1, 20)):
            self.publish(offset, stock)
        arrivals.recalculate(flow.OPERATOR)
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=False), {})

    def test_reminder_disappears_on_stock_in_and_on_clear_and_no_false_positives(self):
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True, target_days=80)
        self.publish(-10, 100)
        self.publish(-9, 100)
        self.plan("A", 500, -10)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "A", 300, self.at(-9), "到了", 0)

        # 白天重导库存显示 400 -> 尾增抵掉，不误挂
        self.publish(-9, 400, clock="14:00:00")
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=True), {})

        # 销售没导完 (waiting_sales) 且最新库存 400 -> 尾增抵掉，不误挂
        self.publish(-8, 400)
        arrivals.recalculate(flow.OPERATOR)
        with patch.object(arrivals, "_fetch_outflows", return_value=({}, self.at(-10))):
            arrivals.recalculate(flow.OPERATOR)
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=True), {})

        # 恢复自动 -> 消失
        arrivals.clear_override(flow.OPERATOR, "A", "填错了", 300)
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=True), {})

    def test_tolerance_and_partial_and_multiple_fills(self):
        self.publish(-10, 100)
        self.publish(-9, 198)  # 认到 98
        self.publish(-8, 198)
        self.plan("A", 200, -10)
        self.ship(-1, 1, code="OTHER")
        arrivals.recalculate(flow.OPERATOR, start=True)

        # 填 100，认到 98，差 2 == match_tolerance(100) -> 不提醒
        arrivals.set_received(flow.OPERATOR, "A", 100, self.at(-9), "盘点", 98)
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=False), {})

        # 填 101，差 3 > 2 -> 部分未看到提醒
        arrivals.set_received(flow.OPERATOR, "A", 101, self.at(-9), "盘点", 100)
        seen = plan_supply.unseen_arrivals(["P"], include_today=False)
        self.assertEqual(seen["P"]["quantity"], 3)
        self.assertTrue(seen["P"]["partial"])
        self.assertIn("填的到货里，有 3 件还没入库", seen["P"]["fullNote"])

        # 另一条计划再填 150 -> 多次填写
        self.plan("B", 200, -10)
        arrivals.recalculate(flow.OPERATOR)
        arrivals.set_received(flow.OPERATOR, "B", 150, self.at(-8), "又到", 0)
        multi = plan_supply.unseen_arrivals(["P"], include_today=True)
        self.assertEqual(multi["P"]["quantity"], 153)
        self.assertIn("、", multi["P"]["fullNote"])

    def test_t7_completed_plan_today_keeps_followup_and_late_arrival_does_not_leak_to_plan_b(self):
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=30, buffer_days_override=7, updated_by="x",
        )
        self._seed_sales("P", daily=10)
        self.publish(-10, 110)
        self.publish(-9, 100)
        self.plan("A", 300, -10)
        self.plan("B", 500, -5)
        arrivals.recalculate(flow.OPERATOR, start=True)

        # 当天填 300 并马上点完成
        arrivals.set_received(flow.OPERATOR, "A", 300, self.at(-9), "到了", 0)
        update_plan("A", "completed", None, actor_email="x@example.invalid")
        override_before = list(PlanArrivalOverride.objects.filter(plan_id="A", active=True).values())

        # 当天监控：加回 300 后可用 400（40 天 > 37），应标跟进，驾驶舱不计入异常
        gd_data = guangdong.monitor(flow.OPERATOR, {})
        row = next(item for item in gd_data["items"] if item["productCode"] == "P")
        self.assertEqual((row["risk"], row["statusTagCode"], row["replenished"]), ("healthy", "followup", True))
        self.assertEqual(row["unseenArrivalQuantity"], 300)
        cockpit = bi_projection.projection(flow.OPERATOR)
        self.assertEqual(cockpit["guangdong"]["counts"]["urgent"], 0)
        self.assertEqual(cockpit["guangdong"]["items"], [])

        # 只剩已完成计划时也继续重算（删除 B 后验证 target_codes）
        ReplenishmentPlanItem.objects.filter(id="B").delete()
        self.assertIn("P", arrivals.target_codes())

        # 恢复 B，次日入库 300：晚入库抵 A 的人工数，B 仍为 0，A 的原记录不变
        self.plan("B", 500, -5)
        self.publish(-8, 400)
        arrivals.recalculate(flow.OPERATOR)
        self.assertEqual(list(PlanArrivalOverride.objects.filter(plan_id="A", active=True).values()), override_before)
        b_alloc = sum(
            qty for qty in PlanArrivalAllocation.objects.filter(plan_id="B").values_list("quantity", flat=True)
        )
        a_manual = sum(
            qty for qty in PlanArrivalAllocation.objects.filter(plan_id="A", source="manual").values_list("quantity", flat=True)
        )
        self.assertEqual((a_manual, b_alloc), (300, 0))
        self.assertEqual(plan_supply.unseen_arrivals(["P"], include_today=True), {})

    def test_t7_still_short_after_adding_back_stays_shortage_with_note(self):
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=30, buffer_days_override=7, updated_by="x",
        )
        self._seed_sales("P", daily=10)
        self.publish(-10, 10)
        self.publish(-9, 0)
        self.plan("A", 60, -10)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "A", 10, self.at(-9), "先到一点", 0)
        update_plan("A", "completed", None, actor_email="x@example.invalid")

        gd_data = guangdong.monitor(flow.OPERATOR, {})
        row = next(item for item in gd_data["items"] if item["productCode"] == "P")
        self.assertEqual((row["risk"], row["statusTagCode"]), ("no_stock", "no_stock"))
        self.assertIn("10 件", row["unseenArrivalPlainNote"])
        cockpit = bi_projection.projection(flow.OPERATOR)
        self.assertEqual(cockpit["guangdong"]["counts"]["no_stock"], 1)
        self.assertEqual(cockpit["guangdong"]["items"][0]["unseenArrivalPlainNote"], row["unseenArrivalPlainNote"])

    def test_untouched_product_has_zero_change_and_no_unseen_fields(self):
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True, target_days=80)
        GuangdongMonitorItem.objects.create(
            product_code="CLEAN", lead_days_override=30, buffer_days_override=7, updated_by="x",
        )
        self._seed_sales("CLEAN", daily=5)
        self.publish(-10, 50, code="CLEAN")
        self.plan("C1", 20, -10, code="CLEAN")
        before_plans = list(ReplenishmentPlanItem.objects.order_by("id").values())
        arrivals.recalculate(flow.OPERATOR, start=True)
        ov = query.inventory_overview(flow.OPERATOR, {})
        item = next(row for row in ov["items"] if row["productCode"] == "CLEAN")
        sample = next(row for row in ov["mapping"]["samples"] if row["productCode"] == "CLEAN")
        self.assertIsNone(item["unseenArrival"])
        self.assertNotIn("unseenArrival", sample)
        gd_data = guangdong.monitor(flow.OPERATOR, {})
        gd_row = next(row for row in gd_data["items"] if row["productCode"] == "CLEAN")
        self.assertNotIn("unseenArrivalQuantity", gd_row)
        self.assertEqual(list(ReplenishmentPlanItem.objects.order_by("id").values()), before_plans)

    def test_summary_does_not_fail_with_only_closed_manual_plan_and_no_covered_through(self):
        # P0-1：仅剩 7 天内已结束人工填数计划且 covered_through=None 时，summary() 不能抛 KeyError
        self.publish(-10, 100)
        self.plan("A", 300, -10)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "A", 300, self.at(-10), "到了", 0)
        update_plan("A", "completed", None, actor_email="x@example.invalid")
        state = InventoryArrivalState.objects.get(warehouse=arrivals.WAREHOUSE, product_code="P")
        state.covered_through = None
        state.save(update_fields=["covered_through"])

        self.assertIn("P", arrivals.target_codes())
        result = arrivals.summary()
        self.assertEqual(result["productCount"], 1)
        self.assertEqual(result["calculatedCount"], 1)
        self.assertGreaterEqual(result["laggingCount"], 1)

    def test_waiting_sales_cancelled_manual_plan_absorbs_late_arrival_without_leak(self):
        # P0-2：waiting_sales / 无 covered_through 时填 300 并取消 CA，次日入库补销售重算后 CA=300、CB=0、closed_supply=0
        self.publish(-10, 100)
        self.publish(-9, 100)
        self.plan("CA", 300, -10)
        self.plan("CB", 500, -5)
        with patch.object(arrivals, "_fetch_outflows", return_value=({}, self.at(-11))):
            arrivals.recalculate(flow.OPERATOR, start=True)
        state = InventoryArrivalState.objects.get(warehouse=arrivals.WAREHOUSE, product_code="P")
        self.assertIsNone(state.covered_through)

        arrivals.set_received(flow.OPERATOR, "CA", 300, self.at(-9), "先到了", 0)
        update_plan("CA", "cancelled", None, actor_email="x@example.invalid")
        self.assertEqual(sum(p.deducted for p in plan_supply.closed_supply(["P"])), 300)
        self.assertIn("CA", set(arrivals.participant_queryset().values_list("id", flat=True)))

        # 次日入库 300 并补齐销售（sales_as_of 推到 -1）后重算
        self.ship(-1, 1, code="OTHER")
        self.publish(-8, 400)
        arrivals.recalculate(flow.OPERATOR)
        ca_alloc = sum(PlanArrivalAllocation.objects.filter(plan_id="CA").values_list("quantity", flat=True))
        cb_alloc = sum(PlanArrivalAllocation.objects.filter(plan_id="CB").values_list("quantity", flat=True))
        self.assertEqual((ca_alloc, cb_alloc), (300, 0))
        self.assertEqual(plan_supply.closed_supply(["P"]), [])
        self.assertFalse(PlanArrivalAllocation.objects.filter(plan_id="CB", doubts__contains="uncounted").exists())

    def test_mixed_overdue_and_waiting_fills_describe_each_accurately(self):
        # P1-3：100 件超期（>3 天已不算在途）+ 200 件等待期（≤3 天仍在途）并存时分述，不混为一谈
        self.publish(-10, 0)
        self.publish(-1, 0)  # 最新库存日 = -1
        self.plan("OV", 100, -10)
        self.plan("WT", 200, -5)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "OV", 100, self.at(-6), "超期批", 0)  # -6 + 3 = -3 < -1 (超期)
        arrivals.set_received(flow.OPERATOR, "WT", 200, self.at(-3), "等待批", 0)  # -3 + 3 = 0 >= -1 (等待)

        seen = plan_supply.unseen_arrivals(["P"], include_today=False)["P"]
        ov_md = self.at(-6).strftime("%m-%d")
        wt_md = self.at(-3).strftime("%m-%d")
        self.assertEqual(seen["status"], "overdue")
        self.assertEqual(seen["shortNote"], "100 件可能没入库，200 件等入库")
        self.assertIn(f"{ov_md} 填了到货 100 件，过了 3 天库存仍没加上，已不算在途", seen["fullNote"])
        self.assertIn(f"{wt_md} 填了到货 200 件，还没入库，仍算在途", seen["fullNote"])
        self.assertIn(f"{ov_md} 填了 100 件已不算在途，{wt_md} 填了 200 件还没入库", seen["groupNote"])

    def test_suppressed_overview_never_leaks_unseen_arrival(self):
        # P1-4：auto_replenishment=False（recommendationsSuppressed=True）时，items 与 warehouseOptions 都不带 unseenArrival
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True, target_days=80)
        self._seed_sales("P", daily=10)
        self.publish(-10, 110)
        self.publish(-9, 100)
        self.publish(-8, 90)
        self.plan("A", 500, -10)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "A", 300, self.at(-9), "到了", 0)

        # 确认未屏蔽时有提醒
        ov_on = query.inventory_overview(flow.OPERATOR, {})
        self.assertIsNotNone(next(r for r in ov_on["items"] if r["productCode"] == "P")["unseenArrival"])

        # 关闭自动补货建议后，items、samples、warehouseOptions、alertReason 均不含未入库提醒
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=False)
        ov_off = query.inventory_overview(flow.OPERATOR, {})
        self.assertTrue(ov_off["quality"]["recommendationsSuppressed"])
        item_off = next(r for r in ov_off["items"] if r["productCode"] == "P")
        sample_off = next(r for r in ov_off["mapping"]["samples"] if r["productCode"] == "P")
        self.assertIsNone(item_off["unseenArrival"])
        self.assertNotIn("unseenArrival", sample_off)
        for option in sample_off["warehouseOptions"]:
            self.assertNotIn("unseenArrival", option)
        self.assertNotIn("还没入库", sample_off["alertReason"])
