"""对抗性测试 B2：人点了按钮、链接还没回到表里时，系统不能说“没有发起审批”，也不能叫人再点。"""
from __future__ import annotations

from datetime import timedelta

from inventory import replenishment_run as run
from inventory.errors import InventoryApiError
from inventory.tests.test_replenishment_review_round14 import Case


ASK = "没看到审批链接，请到钉钉“我发起的”里看有没有这张单，再回复“已经发起了”或“没有发起”"


class LateLinkCase(Case):
    def late_click(self, *codes):
        """人已经点了，链接还没回填。返回 (备货, 审批, 计划, 主行)。"""
        submission, approval, plans = self.waiting(*codes)
        return submission, approval, plans, self.records(approval)[0]

    def link_arrives(self, main):
        self.fake.click(main)

    def assert_asked(self, submission):
        self.assertEqual(submission.status, "uncertain", submission.error)
        self.assertIn(ASK, submission.error)
        self.assertNotIn("没有发起审批", submission.error)
        self.assertNotIn("重新出图”按", submission.error)

    def assert_not_reclickable(self, approval, main):
        """没回答之前：不能重新出图，不叫人再点。"""
        self.assertFalse(self.said("rebuild").get("followup"))
        with self.assertRaises(InventoryApiError):
            run.rebuild(approval.id, "op@example.invalid", engine=self.engine())
        self.assertEqual(len(self.approvals_live(approval.submission_id)), 1)

    def approvals_live(self, submission_id):
        return run.approvals_of(submission_id)


class OnePlanCancelledTests(LateLinkCase):
    """M2：两个货品，点了、链接没回来，网页取消一条。"""

    def test_it_asks_instead_of_saying_nothing_was_launched(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.assert_asked(submission)
        self.assert_not_reclickable(approval, main)
        self.assertFalse(self.said("continue")["followup"])
        self.assertEqual(self.drive(submission).status, "uncertain")

    def test_when_the_link_comes_back_it_is_treated_as_launched(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.link_arrives(main)
        self.tick(1)
        approval.refresh_from_db()
        self.assertEqual(approval.status, "launched")
        submission.refresh_from_db()
        self.assertEqual(len(self.group.sends), 0, submission.error)  # 审批单里有取消的货品，不发群
        self.assertEqual(len(run.approvals_of(submission.id)), 1)

    def test_saying_it_was_launched_keeps_waiting_for_the_link(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        answered = self.said("declared")
        self.assertFalse(answered["followup"])
        self.assertIn("接着等链接", answered["text"])
        self.assertIn("先在钉钉撤销", answered["text"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "uncertain")
        self.link_arrives(main)
        self.tick(1)
        approval.refresh_from_db()
        self.assertEqual(approval.status, "launched")

    def test_saying_it_was_not_launched_reads_the_link_again_first(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.link_arrives(main)
        answered = self.said("not_launched")
        self.assertFalse(answered["followup"])
        self.assertIn("已经有", answered["text"])
        approval.refresh_from_db()
        self.assertEqual(approval.status, "launched")

    def test_confirmed_not_launched_then_the_rest_is_redone(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        answered = self.said("not_launched")
        self.assertEqual(answered["followup"]["step"], "rebuild")
        self.act(answered["followup"])
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        (replacement,) = run.approvals_of(submission.id)
        self.assertEqual(self.plan_codes(replacement), ["P1"])


class NothingCancelledTests(LateLinkCase):
    def test_after_half_an_hour_it_asks_and_does_not_tell_anyone_to_click(self):
        submission, approval, _plans, main = self.late_click("P1")
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assert_asked(submission)
        self.assertNotIn("请在备货表点", submission.error)
        self.assertFalse(self.said("continue")["followup"])

    def test_not_launched_goes_back_to_waiting_and_asks_for_the_click_again(self):
        submission, approval, _plans, main = self.late_click("P1")
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        answered = self.said("not_launched")
        self.assertIn("备货流程发起", answered["text"])
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "待发起：点这一行")
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)

    def test_launched_without_a_link_for_long_can_still_send_only_the_group_message(self):
        submission, approval, _plans, main = self.late_click("P1")
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assertIn("接着等链接", self.said("declared")["text"])
        self.assertIn("接着等链接", self.said("declared")["text"])  # 马上再说一遍还是等
        self.clock += timedelta(minutes=31)
        answered = self.said("declared")
        self.assertEqual(answered["followup"]["step"], "declare_launched")
        self.act(answered["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)
        self.assertEqual(self.flow_calls(), [])

    def test_data_changed_after_the_click_asks_too_and_the_row_is_held_not_cleared(self):
        submission, approval, _plans, main = self.late_click("P1")
        self.fake.set_cell(main, "plannedQuantity", 10)
        submission = self.drive(submission)
        self.assert_asked(submission)
        self.assertNotIn("改回 3", submission.error)  # 还没弄清发起了没有，不叫人改回主行
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "先不要点，数据有变化")
        answered = self.said("not_launched")
        self.assertFalse(answered["followup"])
        self.assertIn("改回 3", answered["text"])
        self.fake.set_cell(main, "plannedQuantity", 3)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)


class EverythingCancelledTests(LateLinkCase):
    def test_it_is_not_closed_as_never_launched(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(*plans)
        notices = self.tick()
        submission.refresh_from_db()
        self.assert_asked(submission)
        (notice,) = notices
        self.assertNotIn("没有发起审批", notice["text"])

    def test_confirmed_not_launched_closes_it(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(*plans)
        self.tick()
        answered = self.said("not_launched")
        self.assertFalse(answered["followup"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "cancelled", submission.error)
        self.assertEqual(len(self.group.sends), 0)

    def test_the_link_arriving_later_asks_to_withdraw_it(self):
        submission, approval, plans, main = self.late_click("P1", "P2")
        self.cancel(*plans)
        self.tick()
        self.link_arrives(main)
        notices = self.tick(1) + self.tick(1)
        approval.refresh_from_db()
        self.assertEqual(approval.status, "launched")
        self.assertTrue(any("撤销" in item["text"] for item in notices), notices)
        self.assertEqual(len(self.group.sends), 0)
