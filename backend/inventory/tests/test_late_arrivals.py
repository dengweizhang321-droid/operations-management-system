"""2-6 自动填预计到货日、2-8 晚到提醒的取数。"""
from __future__ import annotations

from django.test import TestCase

from inventory import plan_evidence
from inventory.models import (
    GuangdongMonitorItem,
    GuangdongSupplierCycle,
    PlanArrivalBaseline,
    ReplenishmentPlanItem,
)
from inventory.plans import update_plan, upsert_plan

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
