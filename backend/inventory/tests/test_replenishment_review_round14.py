"""反审第 14 轮：等待中取消、群消息结果不明、只重报一张、发群前已驳回，以及几条建议。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from inventory import replenishment_run as run
from inventory.models import ReplenishmentApproval, ReplenishmentPlanItem, ReplenishmentSubmission
from inventory.tests.test_replenishment_review import ReviewCase
from inventory.tests.test_replenishment_run import ACTOR


HOLD = "先不要点，数据有变化"
ON = {"enabled": True, "systemLaunch": False}


class Case(ReviewCase):
    def waiting(self, *codes, **options):
        plans = self.plans(*codes, **options)
        submission = self.drive(self.submit(plans))
        self.assertEqual(submission.status, "waiting_click")
        (approval,) = self.approvals(submission)
        return submission, approval, plans

    def cancel(self, *plans):
        ReplenishmentPlanItem.objects.filter(id__in=[plan.id for plan in plans]).update(status="cancelled")

    def plan_codes(self, approval):
        return [plan.product_code for plan in run._plans_of(run.items_of(approval))]

    def files(self, record_id):
        return self.fake.cell(record_id, "attachments") or []

    def messages(self):
        return [send["message"] for send in self.group.sends]

    def repeats(self, code, **extra):
        return run.repeated([{"warehouse": "广东仓", "productCode": code}], **extra)


class CancelWhileWaitingTests(Case):
    def test_the_rest_can_be_redone_after_one_is_cancelled(self):
        submission, approval, plans = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        self.assertIn("回复“重新出图”按剩下的计划重做", submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)

        answered = self.said("rebuild")
        self.assertEqual(answered["followup"]["step"], "rebuild")
        self.assertIn("1 条已经取消或完成", answered["text"])
        lines = "\n".join(self.preview(answered["followup"]))
        self.assertIn("P1｜3 件", lines)
        self.assertNotIn("P2｜", lines)
        self.act(answered["followup"])
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        (replacement,) = run.approvals_of(submission.id)
        self.assertEqual(self.plan_codes(replacement), ["P1"])
        self.assertEqual(self.records(replacement), [main])
        self.assertTrue(self.fake.cell(main, "approvalStatus").startswith("待发起"))
        self.assertFalse(self.files(main))  # 原来那张两个货品的图不能留着
        self.assertEqual(self.fake.cell(second, "approvalStatus"), HOLD)

        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))
        self.assertIn("P1", self.messages()[0])
        self.assertNotIn("P2", self.messages()[0])

    def test_when_the_main_row_is_the_cancelled_one_the_next_row_takes_over(self):
        submission, approval, plans = self.waiting("P1", "P2", "P3")
        old_main, second, third = self.records(approval)
        self.cancel(plans[0])
        submission = self.drive(submission)
        self.act(self.said("rebuild")["followup"])
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        (replacement,) = run.approvals_of(submission.id)
        number = run.main_no(replacement)
        self.assertEqual(self.records(replacement), [second, third])
        self.assertTrue(self.fake.cell(second, "approvalStatus").startswith("待发起"))
        self.assertEqual(self.fake.cell(third, "approvalStatus"), f"随 {number} 一起提交，不用点")
        self.assertEqual(self.fake.cell(old_main, "approvalStatus"), HOLD)
        self.fake.click(second)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)

    def test_cancelling_everything_closes_the_submission(self):
        submission, approval, plans = self.waiting("P1", "P2")
        main = self.records(approval)[0]
        self.cancel(*plans)
        notices = self.tick()
        submission.refresh_from_db()
        self.assertEqual(submission.status, "cancelled")
        (notice,) = notices
        self.assertIn("这次备货收掉了", notice["text"])
        self.assertIn("没有发起审批", notice["text"])
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.said("continue")["handled"])
        self.assertEqual(len(self.group.sends), 0)
        self.assertEqual(self.repeats("P1"), [])

    def test_a_stopped_one_is_closed_too_and_continue_picks_the_other(self):
        first, _approval, plans = self.waiting("P1")
        second, other, _ = self.waiting("P2")
        self.clock += timedelta(minutes=31)
        second = self.drive(second)
        first = self.drive(first)
        self.assertEqual((first.status, second.status), ("stopped", "stopped"))
        self.cancel(*plans)
        self.assertEqual(self.said("continue")["handled"], True)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("cancelled", "running"))

    def test_after_launch_a_cancelled_plan_no_longer_offers_to_change_it_back(self):
        submission, approval, plans = self.waiting("P1", "P2")
        self.fake.click(self.records(approval)[0])
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0))
        self.assertIn("备货3022 已经取消", submission.error)
        self.assertIn("重新提交 备货3021", submission.error)
        self.assertNotIn("改回原来的数", submission.error)


class RepeatWordingTests(Case):
    def test_an_unfinished_one_says_where_it_stopped_and_how_to_go_on(self):
        submission, _approval, _plans = self.waiting("P1")
        (line,) = self.repeats("P1")
        self.assertIn("还没走完", line)
        self.assertIn("点“备货流程发起”", line)
        self.clock += timedelta(minutes=31)
        self.drive(submission)
        (line,) = self.repeats("P1")
        self.assertIn("还没发起审批", line)
        self.assertIn("继续", line)

    def test_a_rejected_one_points_to_resubmit_not_to_ordering_again(self):
        for status, word, code in (("已撤销", "已撤销", "P1"), ("审批拒绝", "被驳回", "P2")):
            self.rejected(code, status=status)
            number = run.main_no(ReplenishmentApproval.objects.order_by("-id").first())
            (line,) = self.repeats(code)
            self.assertIn(word, line)
            self.assertIn(f"重新提交 {number}", line)
            self.assertNotIn("再备一次", line)
        with patch.object(run, "switches", return_value=ON):
            facts = self.examine("P1")
        self.assertFalse(facts["ok"])
        self.assertNotIn("再备一次", "".join(facts["problems"]))

    def test_the_status_is_read_again_before_saying_it(self):
        submission = self.launched("P1")
        self.answer(self.approvals(submission)[0], "已撤销")  # 还没到半小时，系统没记下
        with patch.object(run, "switches", return_value=ON):
            facts = self.examine("P1")
        self.assertIn("重新提交 备货3021", "".join(facts["problems"]))

    def examine(self, code):
        payload = {
            "productCode": code, "productName": f"产品{code}", "supplier": "供应商甲", "warehouse": "广东仓",
            "buyer": "王采购", "operatorName": "张运营", "plannedQuantity": 3, "department": "运营部",
            "planType": "常规", "orderDate": "2026-12-26", "requiresInspection": False, "notes": "",
        }
        with patch.object(run, "approval_table", return_value=self.table), \
                patch.object(run, "DingTalkDirectory"), patch.object(run, "check_rows", return_value=[]):
            return run.examine([payload])
