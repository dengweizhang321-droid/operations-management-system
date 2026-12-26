"""对抗性测试 B5：等点按钮时有人直接改了备货表。重新出图写不回去，提示要让人把数改回来。"""
from __future__ import annotations

from inventory import replenishment_run as run
from inventory.tests.test_replenishment_review_round14 import Case


class HandEditedTableTests(Case):
    def edited(self, row):
        submission, approval, _plans = self.waiting("P1", "P2")
        record = self.records(approval)[row]
        self.fake.set_cell(record, "plannedQuantity", 27)
        return self.drive(submission), approval, record

    def follow(self, row, code):
        submission, approval, record = self.edited(row)
        if row == 0:
            self.assertNotIn(f"请把表里 {code} 的数改回 3", submission.error)
        else:
            self.assertIn(f"请把表里 {code} 的数改回 3", submission.error)
        self.assertNotIn("回复“重新出图”按现在的数量", submission.error)
        answered = self.said("not_launched")
        self.assertFalse(answered["followup"])
        self.assertIn(f"请把表里 {code} 的数改回 3，再回复“继续”", answered["text"])
        self.assertIn("要换数量，请取消后重新下指令", answered["text"])
        answered = self.said("rebuild")
        self.assertFalse(answered.get("followup"), answered)
        self.assertIn(f"请把表里 {code} 的数改回 3", answered["text"])
        self.fake.set_cell(record, "plannedQuantity", 3)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_following_the_advice_leads_back_to_the_button(self):
        self.follow(1, "P2")

    def test_the_same_when_it_is_the_row_with_the_button(self):
        self.follow(0, "P1")

    def test_before_anyone_was_asked_it_says_the_same(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("marked"):
            engine.step(submission.id)
        second = self.records(self.approvals(submission)[0])[1]
        self.fake.set_cell(second, "plannedQuantity", 27)
        for _ in range(3):
            submission = self.drive(submission)
        self.assertIn("请把表里 P2 的数改回 3", submission.error)
        self.assertNotIn("按现在的数量重做", submission.error)
