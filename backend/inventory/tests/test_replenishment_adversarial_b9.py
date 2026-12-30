"""对抗性测试 B9：审批被驳回、里面的计划又已经标成完成，这次备货要能结掉。"""
from __future__ import annotations

from inventory import replenishment_run as run
from inventory.models import ReplenishmentPlanItem, ReplenishmentSubmission
from inventory.tests.test_replenishment_review_round14 import Case


class RejectedThenCompletedTests(Case):
    def complete(self, *plans):
        ReplenishmentPlanItem.objects.filter(id__in=[plan.id for plan in plans]).update(status="completed")

    def test_cancel_ends_it_without_touching_the_plan(self):
        submission, approval, plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        self.answer(approval, "审批拒绝")
        self.tick(1)
        self.complete(*plans)
        before = ReplenishmentPlanItem.objects.values().get(id=plans[0].id)
        number = run.main_no(approval)
        said = self.said("resubmit", number)
        self.assertFalse(said["followup"])
        self.assertIn(f"取消 {number} 的计划", said["text"])
        said = self.said("cancel_plans", number)
        self.assertIn("这次备货收掉了", said["text"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "cancelled")
        self.assertEqual(ReplenishmentPlanItem.objects.values().get(id=plans[0].id), before)
        self.assertEqual(self.tick(31), [])
        self.assertFalse(self.said("continue")["handled"])
        self.assertEqual(len(self.group.sends), 0)

    def test_the_other_factory_still_goes_out(self):
        first = self.plans("P1")
        other = self.plans("Q1", requires_inspection=False, supplier="供应商乙")
        submission = self.drive(self.submit(first + other))
        one, two = self.approvals(submission)
        self.fake.click(self.main_record(one))
        self.fake.click(self.main_record(two))
        self.answer(one, "审批拒绝")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.complete(*first)
        said = self.said("cancel_plans", run.main_no(one))
        self.assertIn("回复“继续”", said["text"])
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)
        self.assertNotIn("P1", self.messages()[0])
