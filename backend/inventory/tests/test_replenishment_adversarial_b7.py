"""对抗性测试 B7、B10：写表时计划被取消、重做两次以后，照提示做要走得通。"""
from __future__ import annotations

from inventory import replenishment_run as run
from inventory.models import ReplenishmentPlanItem
from inventory.tests.test_replenishment_review_round14 import Case


class CancelledWhileWritingTests(Case):
    def cancelled_while_writing(self, steps):
        plans = self.plans("P1", "P2")
        submission = self.submit(plans)
        engine = self.engine()
        for _ in range(steps):
            engine.step(submission.id)
        self.cancel(plans[1])
        return self.drive(submission), plans

    def redo_and_finish(self, submission):
        followup = self.said("rebuild")["followup"]
        self.assertEqual(followup["step"], "rebuild")
        self.act(followup)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        (approval,) = run.approvals_of(submission.id)
        self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)

    def test_it_says_to_redo_with_what_is_left(self):
        for steps in (0,):
            submission, _plans = self.cancelled_while_writing(steps)
            self.assertEqual(submission.status, "stopped")
            self.assertIn("P2 已经取消或完成", submission.error)
            self.assertIn("回复“重新出图”按剩下的计划重做", submission.error)
            self.assertNotIn("只有已确认的备货计划", submission.error)
            self.redo_and_finish(submission)


class RebuiltTwiceWithTheMainRowCancelledTests(Case):
    def test_what_the_system_wrote_is_cleared_so_it_can_go_on(self):
        submission, approval, plans = self.waiting("P1", "P2")
        # 先重做一次（只改第二个货品的数），新的那张还没读回表就把主行的货品取消了。
        ReplenishmentPlanItem.objects.filter(id=plans[1].id).update(planned_quantity=9)
        self.drive(submission)
        self.act(self.said("not_launched")["followup"])
        self.cancel(plans[0])
        submission = self.drive(submission)
        self.act(self.said("rebuild")["followup"], source_key="follow-2")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        (approval,) = run.approvals_of(submission.id)
        self.assertTrue(self.fake.cell(self.main_record(approval), "approvalStatus").startswith("待发起"))
        self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)

    def test_text_someone_else_wrote_is_kept_and_the_way_out_is_said(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        while not self.approvals(submission)[0].snapshot:
            engine.step(submission.id)
        main = self.records(self.approvals(submission)[0])[0]
        self.fake.set_cell(main, "approvalStatus", "别人写的")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        for words in ("备货3021", "别人写的", "清空", "回复“继续”"):
            self.assertIn(words, submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "别人写的")
        self.fake.set_cell(main, "approvalStatus", "")
        self.said("continue")
        self.assertEqual(self.drive(submission).status, "waiting_click")
