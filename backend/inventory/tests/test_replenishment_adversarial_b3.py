"""对抗性测试 B3：货品已经有确认的计划（老办法建的），说“提交审批”要先提醒。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from inventory import replenishment_run as run
from inventory.errors import InventoryApiError
from inventory.models import ReplenishmentPlanItem
from inventory.tests.test_replenishment_run import RunCase


ON = {"enabled": True, "systemLaunch": False}


class ExistingPlanTests(RunCase):
    def examine(self, code="P1", **options):
        payload = {
            "productCode": code, "productName": f"产品{code}", "supplier": "供应商甲", "warehouse": "广东仓",
            "buyer": "王采购", "operatorName": "张运营", "plannedQuantity": 53, "department": "运营部",
            "planType": "常规", "orderDate": "2026-12-26", "requiresInspection": False, "notes": "",
        }
        with patch.object(run, "switches", return_value=ON), \
                patch.object(run, "approval_table", return_value=self.table), \
                patch.object(run, "DingTalkDirectory"), patch.object(run, "check_rows", return_value=[]):
            return run.examine([payload], **options)

    def existing(self, days, quantity=40, **values):
        (plan,) = self.plans("P1", planned_quantity=quantity, **values)
        ReplenishmentPlanItem.objects.filter(id=plan.id).update(created_at=timezone.now() - timedelta(days=days))
        plan.refresh_from_db()
        return plan

    def test_a_plan_from_the_old_way_needs_the_order_to_be_repeated_on_purpose(self):
        self.existing(1)
        facts = self.examine()
        self.assertFalse(facts["ok"])
        self.assertIn("已有确认的计划 40 件", facts["problems"][0])
        self.assertIn("确实要再备一次，请回复：再备一次（只是改备注的话，不用再备）", facts["problems"])
        again = self.examine(allow_repeat=True)
        self.assertEqual((again["ok"], len(again["repeats"])), (True, 1))

    def test_it_is_checked_again_when_the_submission_is_registered(self):
        self.existing(1)
        with self.assertRaisesMessage(InventoryApiError, "已有确认的计划 40 件"):
            self.submit(self.plans("P1"))
        self.submit(self.plans("P1"), allow_repeat=True)

    def test_an_older_unfinished_plan_is_only_mentioned_and_left_alone(self):
        plan = self.existing(30)
        before = ReplenishmentPlanItem.objects.values().get(id=plan.id)
        facts = self.examine()
        self.assertTrue(facts["ok"], facts["problems"])
        self.assertEqual(facts["repeats"], [])
        self.assertEqual(facts["reminders"], ["P1（广东仓）：另有未完成的计划 40 件"])
        self.assertEqual(ReplenishmentPlanItem.objects.values().get(id=plan.id), before)

    def test_finished_cancelled_and_draft_plans_do_not_count(self):
        for status in ("completed", "cancelled", "draft"):
            self.existing(1, status=status)
        facts = self.examine()
        self.assertEqual((facts["ok"], facts["repeats"], facts["reminders"]), (True, [], []))

    def test_a_plan_already_listed_with_its_approval_is_not_listed_twice(self):
        self.submit(self.plans("P1"))
        facts = self.examine(allow_repeat=True)
        self.assertEqual(len(facts["repeats"]), 1, facts["repeats"])
        self.assertEqual(facts["reminders"], [])

    def test_its_own_new_plans_do_not_block_the_first_order(self):
        self.submit(self.plans("P1"))
