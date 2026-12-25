"""2-6 自动填预计到货日、2-8 晚到提醒的取数。"""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase
from sales.auth import Principal

from ai_assistant import schedule_monitor as monitor
from inventory import arrivals, plan_evidence
from inventory.models import (
    GuangdongMonitorItem,
    GuangdongSupplierCycle,
    PlanArrivalBaseline,
    ReplenishmentPlanItem,
)
from inventory.plans import commit_confirmed_dispatch_plans, update_plan, upsert_plan

from . import test_arrivals as flow


class ExpectedArrivalTests(TestCase):
    setUp = flow.ArrivalFlowTests.setUp
    at = flow.ArrivalFlowTests.at

    def save(self, code="P", **values):
        data = {"sourceBatchId": "test", "warehouse": "广东仓", "productCode": code, "productName": "Test",
                "supplier": "甲厂", "suggestedQuantity": 5, "plannedQuantity": 5, "reason": "补货",
                "orderDate": self.at(-10).isoformat(), "status": "confirmed", **values}
        return upsert_plan(data, "a@example.invalid")

    def event(self, plan, action):
        return next(item for item in plan_evidence.timeline(plan.id) if item["action"] == action)

    def test_a_new_confirmed_plan_gets_the_date_from_the_cycle(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        plan = self.save()
        self.assertEqual(plan.expected_arrival_date, self.at(50))
        created = self.event(plan, "created")
        self.assertEqual(created["reason"], "自动填：按供应商周期 60 天")
        baseline = PlanArrivalBaseline.objects.get(plan_id=plan.id)
        self.assertEqual((baseline.due_date, baseline.due_source, baseline.grace_until),
                         (self.at(50), "cycle", self.at(80)))
        GuangdongSupplierCycle.objects.filter(supplier="甲厂").update(lead_days=90)
        plan.refresh_from_db()
        self.assertEqual(plan.expected_arrival_date, self.at(50))

    def test_a_draft_is_filled_only_when_it_is_confirmed(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        plan = self.save(status="draft")
        self.assertIsNone(self.save(status="draft", plannedQuantity=8).expected_arrival_date)
        plan = update_plan(plan.id, "confirmed", None, actor_email="boss@example.invalid")
        plan.refresh_from_db()
        self.assertEqual(plan.expected_arrival_date, self.at(35))
        confirmed = self.event(plan, "confirmed")
        self.assertEqual(confirmed["reason"], "自动填：按型号周期 45 天")
        self.assertEqual(confirmed["detail"]["expectedArrivalDate"], [None, self.at(35).isoformat()])

    def test_a_draft_confirmed_from_dispatch_is_filled_too(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        draft = self.save(status="draft", buyer="采购甲", operatorName="运营甲")
        with patch("inventory.plans._validate_dispatch_buyer_and_supplier"):
            commit_confirmed_dispatch_plans(
                {"planIds": [draft.id], "syncDingTalk": False, "notifyGroup": False, "skipFreshnessCheck": True},
                "boss@example.invalid")
        draft.refresh_from_db()
        self.assertEqual(draft.expected_arrival_date, self.at(50))
        confirmed = self.event(draft, "confirmed")
        self.assertEqual((confirmed["reason"], confirmed["detail"]["expectedArrivalDate"]),
                         ("自动填：按供应商周期 60 天", [None, self.at(50).isoformat()]))
        self.assertEqual(PlanArrivalBaseline.objects.get(plan_id=draft.id).due_source, "cycle")

    def test_a_date_someone_typed_is_kept_and_nothing_is_guessed(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        typed = self.save("T", expectedArrivalDate=self.at(3).isoformat())
        self.assertEqual(typed.expected_arrival_date, self.at(3))
        self.assertEqual(self.event(typed, "created")["reason"], "")
        self.assertEqual(PlanArrivalBaseline.objects.get(plan_id=typed.id).due_source, "plan")
        self.assertIsNone(self.save("N", supplier="没有周期的厂").expected_arrival_date)
        self.assertIsNone(self.save("O", orderDate=None).expected_arrival_date)

    def test_the_monitor_model_setting_is_only_used_for_guangdong_plans(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=90, updated_by="x")
        GuangdongMonitorItem.objects.create(
            product_code="P", lead_days_override=45, buffer_days_override=5, updated_by="x")
        self.assertEqual(self.save(warehouse="京东自营仓").expected_arrival_date, self.at(80))

    def test_plans_confirmed_before_are_left_without_a_date(self):
        GuangdongSupplierCycle.objects.create(supplier="甲厂", lead_days=60, updated_by="x")
        old = ReplenishmentPlanItem.objects.create(
            id="old", source_batch_id="test", product_code="P", product_name="Test", supplier="甲厂",
            warehouse="广东仓", status="confirmed", planned_quantity=5, suggested_quantity=5,
            order_date=self.at(-100))
        plan_evidence.ensure_baseline([old])
        update_plan(old.id, "completed", None, actor_email="boss@example.invalid")
        old.refresh_from_db()
        self.assertIsNone(old.expected_arrival_date)


class LateReminderTests(TestCase):
    """到货日定在 35 天前、库存算到前天，换不同的“今天”看该不该提。"""

    setUp = flow.ArrivalFlowTests.setUp
    at = flow.ArrivalFlowTests.at
    publish = flow.ArrivalFlowTests.publish
    ship = flow.ArrivalFlowTests.ship
    plan = flow.ArrivalFlowTests.plan

    def expect(self, identifier, quantity=10, expected=-35, **values):
        self.plan(identifier, -40, quantity)
        ReplenishmentPlanItem.objects.filter(id=identifier).update(
            expected_arrival_date=None if expected is None else self.at(expected), **values)

    def count(self, last=0):
        self.publish(-40, 0)
        self.ship(-1, 1, code="OTHER")
        self.publish(-1, last)
        arrivals.recalculate(flow.OPERATOR, start=True)

    def listed(self, days=7):
        return [item["planId"] for item in arrivals.late(self.at(-35 + days))["items"]]

    def test_the_message_gives_the_real_reason_for_a_guess(self):
        # 只有一条计划，库存先少 6 件又回来：不能让人去找另一条计划。
        self.expect("A")
        for offset, quantity in ((-40, 100), (-5, 94), (-1, 100)):
            self.publish(offset, quantity)
        self.ship(1, 1, code="OTHER")
        arrivals.recalculate(flow.OPERATOR, start=True)
        data = arrivals.late(self.at(-28))
        self.assertEqual((data["items"][0]["uncertain"], data["items"][0]["doubtNote"]),
                         (True, "推算，可能是盘点或归还"))
        line = monitor.render_late(data, 2800).splitlines()[1]
        self.assertIn("差 4（推算，可能是盘点或归还）；", line)
        self.assertNotIn("另一条", line)

    def test_reminds_on_the_agreed_days_only(self):
        self.expect("A", buyer="张三")
        self.count(last=4)
        self.assertEqual(
            [days for days in (0, 1, 2, 3, 7, 8, 14, 21, 28, 31, 32) if self.listed(days)], [1, 3, 7, 14, 21, 28, 31])
        item = arrivals.late(self.at(-4))["items"][0]
        self.assertEqual(
            (item["receivedQuantity"], item["outstandingQuantity"], item["daysLate"], item["lastReminder"],
             item["buyer"], item["uncertain"], item["coveredThrough"]),
            (4, 6, 31, True, "张三", False, self.at(-2).isoformat()))
        self.assertEqual(
            (arrivals.late(self.at(-3))["total"], arrivals.late(self.at(-3))["dueCount"]), (1, 0))

    def test_plans_without_a_date_or_already_settled_are_never_listed(self):
        self.expect("old", expected=None)
        self.expect("done")
        self.expect("gone")
        self.expect("by-hand")
        # 库存还没算到预计到货日。
        self.expect("uncovered", expected=-1)
        self.count()
        update_plan("done", "completed", None, actor_email="op@example.invalid")
        update_plan("gone", "cancelled", None, actor_email="op@example.invalid")
        self.assertEqual(self.listed(), ["by-hand"])
        arrivals.recalculate(flow.OPERATOR)
        self.assertEqual(self.listed(), ["by-hand"])
        arrivals.set_received(flow.OPERATOR, "by-hand", 10, self.at(-2), "点过货", 0)
        self.assertEqual(self.listed(), [])
        self.assertEqual(arrivals.late(self.at(0))["total"], 0)

    def test_a_change_elsewhere_does_not_silence_a_counted_plan(self):
        self.expect("A")
        self.expect("done")
        self.count()
        update_plan("done", "completed", None, actor_email="op@example.invalid")
        # 上次核算之后才建的还没算过，不提。
        self.expect("new")
        self.assertEqual(arrivals.describe(list(ReplenishmentPlanItem.objects.filter(id="A")))["A"]["calcStatus"], "stale")
        self.assertEqual((self.listed(), arrivals.late(self.at(-28))["total"]), (["A"], 1))

    def test_an_uncalculated_change_is_still_silent_when_stock_data_is_behind(self):
        self.expect("A")
        self.expect("done")
        self.publish(-40, 0)
        self.ship(-1, 1, code="OTHER")
        self.publish(-10, 0)
        arrivals.recalculate(flow.OPERATOR, start=True)
        update_plan("done", "completed", None, actor_email="op@example.invalid")
        self.assertEqual(self.listed(), [])

    def test_the_latest_are_first_and_the_endpoint_needs_a_date(self):
        self.expect("newer", expected=-10)
        self.expect("older", expected=-16)
        self.count()
        # -9 那天：一条晚 1 天，一条晚 7 天。
        self.assertEqual([item["planId"] for item in arrivals.late(self.at(-9))["items"]], ["older", "newer"])
        path = "/api/inventory/replenishment/arrivals"
        viewer = Principal("viewer@example.invalid", "只读", "viewer", None)
        with patch("inventory.views.verify_principal", return_value=viewer):
            response = self.client.get(path, {"view": "late", "date": self.at(-9).isoformat()})
            self.assertEqual((response.status_code, response.json()["total"]), (200, 2))
            for query in ({"view": "late"}, {"view": "late", "date": ""}, {"view": "late", "date": "昨天"}):
                self.assertEqual(self.client.get(path, query).status_code, 400)
