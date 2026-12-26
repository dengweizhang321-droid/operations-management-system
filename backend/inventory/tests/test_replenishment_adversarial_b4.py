"""对抗性测试 B4：系统正要发群的几秒里网页也点了“发备货群”，群里不能有两条。"""
from __future__ import annotations

from inventory import replenishment_run as run
from inventory.dingtalk_group_message import (
    APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, _deliver_preview, build_group_preview)
from inventory.models import ReplenishmentSubmission
from inventory.tests.test_dingtalk_group_message import FakeGroupGateway
from inventory.tests.test_replenishment_review_round14 import Case


class WebSendsMeanwhileTests(Case):
    def web_sends_during_preflight(self, plan_ids):
        """系统查过发送记录、还没发出去的那几秒里，网页发了一条。"""
        web = FakeGroupGateway()
        real = self.group.preflight

        def preflight(*args):
            if not web.sends:
                _deliver_preview(
                    build_group_preview(plan_ids, APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, gateway=web),
                    "web@example.invalid", web)
            return real(*args)

        self.group.preflight = preflight
        return web

    def test_all_of_it_sent_by_the_page_means_the_system_stays_quiet(self):
        submission, approval, plans = self.waiting("P1")
        web = self.web_sends_during_preflight([plans[0].id])
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        self.assertEqual((len(web.sends), len(self.group.sends)), (1, 0))
        self.assertEqual((submission.status, submission.group_status), ("completed", "skipped"))

    def test_part_of_it_sent_by_the_page_stops_and_says_which(self):
        submission, approval, plans = self.waiting("P1", "P2")
        web = self.web_sends_during_preflight([plans[0].id])
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        self.assertEqual((len(web.sends), len(self.group.sends)), (1, 0))
        self.assertEqual(submission.status, "stopped")
        self.assertIn("P1 之前单独发过备货群", submission.error)

    def test_it_also_holds_for_a_resubmission(self):
        first = self.rejected("P1", status="审批拒绝")[1]
        self.act(self.said("resubmit", run.main_no(first))["followup"])
        again = ReplenishmentSubmission.objects.exclude(id=first.submission_id).get()
        again = self.drive(again)
        (approval,) = self.approvals(again)
        sent = len(self.group.sends)
        web = self.web_sends_during_preflight([item.plan_id for item in run.items_of(approval)])
        self.fake.click(self.records(approval)[0])
        again = self.drive(again)
        self.assertEqual((len(web.sends), len(self.group.sends) - sent), (1, 0), again.error)
        self.assertEqual(again.status, "completed")
