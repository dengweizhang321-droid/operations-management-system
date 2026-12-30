"""反审第 16 轮：只重报一张时，原来那条里没通过或不要了的要点名。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from inventory import replenishment_reply as reply
from inventory import replenishment_run as run
from inventory.errors import InventoryApiError
from inventory.models import ReplenishmentGroupDelivery, ReplenishmentPlanItem, ReplenishmentSubmission
from inventory.tests.test_replenishment_review_round14 import TwoApprovalCase
from inventory.tests.test_replenishment_run import ACTOR


class OthersNotStandingTests(TwoApprovalCase):
    def sent(self, *products):
        plans = []
        for index, code in enumerate(products):
            plans += self.plans(code, department=f"运营组{index}", supplier=f"供应商{index}")
        submission = self.drive(self.submit(plans))
        approvals = self.approvals(submission)
        for approval in approvals:
            self.click(approval)
        self.drive(submission)
        return approvals

    def reject(self, approval):
        self.answer(approval, "审批拒绝")
        self.tick(31)

    def resubmit(self, approval):
        followup = self.said("resubmit", run.main_no(approval))["followup"]
        lines = "\n".join(self.preview(followup))
        self.act(followup, source_key=f"follow-{approval.id}")
        again = self.drive(ReplenishmentSubmission.objects.order_by("-created_at").first())
        (fresh,) = run.approvals_of(again.id)
        self.click(fresh)
        self.assertEqual(self.drive(again).status, "completed")
        head = self.messages()[-1].split("\n")[0]
        self.assertIn(head, lines)  # 摘要里给本人看的就是这一句
        return head, fresh

    def test_both_rejected_names_the_one_left_out(self):
        first, second = self.sent("P1", "Q1")
        self.reject(first)
        self.reject(second)
        head, _fresh = self.resubmit(first)
        self.assertIn(f"{run.main_no(second)} 没通过或不要了，先不要下单", head)
        self.assertNotIn("只换掉", head)
        self.assertNotIn("不变", head)

    def test_one_stands_and_one_does_not(self):
        first, second, third = self.sent("P1", "Q1", "R1")
        self.reject(first)
        self.reject(second)
        head, _fresh = self.resubmit(first)
        self.assertIn(f"那条里的 {run.main_no(third)} 不变", head)
        self.assertIn(f"{run.main_no(second)} 没通过或不要了，先不要下单", head)

    def test_a_cancelled_one_is_named_too(self):
        first, second = self.sent("P1", "Q1")
        self.reject(first)
        self.reject(second)
        self.said("cancel_plans", run.main_no(second))
        followup = self.said("cancel_plans", run.main_no(second))["followup"]
        self.act(followup, source_key="drop-second")
        self.assertEqual(ReplenishmentPlanItem.objects.get(product_code="Q1").status, "cancelled")
        head, _fresh = self.resubmit(first)
        self.assertIn(f"{run.main_no(second)} 没通过或不要了，先不要下单", head)

    def test_one_already_resubmitted_is_not_called_off(self):
        first, second = self.sent("P1", "Q1")
        self.reject(first)
        self.resubmit(first)
        self.reject(second)
        head, _fresh = self.resubmit(second)
        self.assertNotIn(run.main_no(first) + " 没通过", head)

    def test_one_resubmitted_and_rejected_again_is_named(self):
        first, second = self.sent("P1", "Q1")
        self.reject(first)
        _head, again = self.resubmit(first)
        self.reject(again)
        self.reject(second)
        head, _fresh = self.resubmit(second)
        self.assertIn(f"{run.main_no(again)} 没通过或不要了，先不要下单", head)


class OthersStillResubmittingTests(TwoApprovalCase):
    """反审第 18 轮：另一张也在重报、新消息还没发。"""

    sent, reject, resubmit = (OthersNotStandingTests.sent, OthersNotStandingTests.reject,
                              OthersNotStandingTests.resubmit)

    def test_one_still_being_resubmitted_is_said_to_be_on_its_way(self):
        first, second = self.sent("P1", "Q1")
        self.reject(first)
        self.reject(second)
        followup = self.said("resubmit", run.main_no(second))["followup"]
        self.act(followup, source_key="again-second")
        self.assertEqual(self.drive(ReplenishmentSubmission.objects.order_by("-created_at").first()).status,
                         "waiting_click")
        head, _fresh = self.resubmit(first)
        self.assertIn(f"{run.main_no(second)} 也在重新提交，等新消息", head)
        for words in ("只换掉", "不变", "先不要下单"):
            self.assertNotIn(words, head)


class PurchaseNoticeInFlightTests(TwoApprovalCase):
    def rejected(self):
        submission, approval, _plans = self.waiting("P1")
        self.click(approval)
        self.drive(submission)
        self.answer(approval, "审批拒绝")
        self.tick(31)
        return self.said("notify")["followup"]

    def test_a_second_tap_while_the_first_is_sending_says_wait(self):
        followup, heard, send = self.rejected(), [], self.group.send

        def slow(**message):
            heard.extend([self.act(followup, source_key="tap-2"), self.act(followup, source_key="tap-3")])
            return send(**message)

        before = len(self.group.sends)
        with patch.object(self.group, "send", side_effect=slow):
            first = self.act(followup, source_key="tap-1")
        self.assertIn("已在群里 @采购", first)
        self.assertEqual(heard, ["群里那条正在发，请稍等。"] * 2)
        self.assertEqual(len(self.group.sends) - before, 1)

    def test_a_send_that_never_finished_is_not_called_still_sending(self):
        followup = self.rejected()

        class Died(BaseException):
            pass

        with patch.object(self.group, "send", side_effect=Died), self.assertRaises(Died):
            self.act(followup, source_key="tap-1")
        ReplenishmentGroupDelivery.objects.filter(status="sending").update(
            updated_at=timezone.now() - timedelta(minutes=5))
        self.assertIn("不确定有没有发出", self.act(followup, source_key="tap-2"))


class HintTests(TwoApprovalCase):
    def shown(self, followup):
        return reply.followup_preview(followup["step"], followup["approvalId"], ACTOR, engine=self.engine())

    def test_an_old_resend_code_says_it_is_already_settled(self):
        submission, approval, _plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        with patch.object(self.group, "send", side_effect=InventoryApiError(
                "请求超时", code="service_unavailable", status=503)):
            self.drive(submission)
        self.clock += timedelta(minutes=1)
        followup = self.said("group_missing")["followup"]
        self.assertNotIn("closed", self.shown(followup))
        self.said("group_sent")
        self.assertEqual(self.shown(followup)["closed"], "群消息刚处理过，不用再确认")

    def test_the_changed_link_message_says_how_to_get_past_it(self):
        _submission, approval, _plans = self.waiting("P1")
        record = self.records(approval)[0]
        self.fake.set_cell(record, "approvalUrl", "https://example.invalid/other")
        with self.assertRaisesRegex(InventoryApiError, "审批状态和审批单两格清空，再回“继续”"):
            self.table.clear_approval(record, "https://example.invalid/old", [])
