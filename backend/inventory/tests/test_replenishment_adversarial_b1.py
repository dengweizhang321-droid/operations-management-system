"""对抗性测试 B1：审批单上的数和群消息里的数不一样。重放原来的场景。"""
from __future__ import annotations

from datetime import timedelta

from inventory import replenishment_run as run
from inventory.tests.test_replenishment_review_round14 import Case


class MainQuantityChangedBeforeTheClickTests(Case):
    """M1：有人在表里把主行 3 改成 10 再点，系统停下后照提示改回去。"""

    def test_changing_the_main_row_back_does_not_let_the_group_message_go(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.fake.set_cell(main, "plannedQuantity", 10)
        self.fake.click(main)
        submission = self.drive(submission)

        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertIn("审批单上是 10 件，和这次备货的 3 件不同", submission.error)
        self.assertIn("请先在钉钉撤销这张审批，再回复“重新提交 备货3021”", submission.error)
        self.assertNotIn("改回原来的数", submission.error)

        self.fake.set_cell(main, "plannedQuantity", 3)  # 照旧提示改回去、回“继续”
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        self.assertIn("审批单上是 10 件", submission.error)

    def test_withdrawing_it_and_resubmitting_goes_through_with_the_current_number(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.fake.set_cell(main, "plannedQuantity", 10)
        self.fake.click(main)
        submission = self.drive(submission)
        self.fake.set_cell(main, "plannedQuantity", 3)
        self.answer(approval, "已撤销")

        self.act(self.said("resubmit", "备货3021")["followup"])
        again = run.ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "waiting_click", again.error)
        self.fake.click(main)
        again = self.drive(again)
        self.assertEqual((again.status, len(self.group.sends)), ("completed", 1), again.error)
        self.assertIn("× 3台", self.messages()[0])

    def test_a_changed_following_row_can_still_be_changed_back(self):
        submission, approval, _plans = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.fake.click(main)
        self.fake.set_cell(second, "plannedQuantity", 10)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertIn("改回原来的数就回复“继续”", submission.error)
        self.fake.set_cell(second, "plannedQuantity", 3)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)


class TwoFactoriesTests(Case):
    """C16：两家工厂，第一家改大后点了，第二家还没点时改回去，再点第二家。"""

    def two(self):
        plans = self.plans("P1") + self.plans("P2", supplier="供应商乙")
        submission = self.drive(self.submit(plans))
        first, second = self.approvals(submission)
        return submission, self.records(first)[0], self.records(second)[0]

    def test_the_first_one_is_checked_without_waiting_for_the_second(self):
        submission, first, second = self.two()
        self.fake.set_cell(first, "plannedQuantity", 10)
        self.fake.click(first)
        submission = self.drive(submission)  # 第二家还没点，它那张接着问发起了没有
        self.assertEqual(submission.status, "uncertain", submission.error)
        self.assertIn("审批单上是 10 件，和这次备货的 3 件不同", submission.error)
        self.assertIn("重新提交 备货3021", submission.error)

        self.fake.set_cell(first, "plannedQuantity", 3)
        self.fake.click(second)
        self.clock += timedelta(minutes=5)
        self.tick()
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(len(self.group.sends), 0, submission.error)
        self.assertNotEqual(submission.status, "completed")
