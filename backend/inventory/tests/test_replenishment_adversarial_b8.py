"""对抗性测试 B8：发群时电脑睡了十几分钟，醒来后不能一直停在“不确定”。"""
from __future__ import annotations

from inventory import replenishment_run as run
from inventory.models import ReplenishmentSubmission
from inventory.tests.test_replenishment_review_round14 import Case


class SleptWhileSendingTests(Case):
    def test_the_receipt_that_arrives_late_still_finishes_it(self):
        submission, approval, _plans = self.waiting("P1")
        real = self.group.send
        seen = []

        def send(**kwargs):
            self.tick(11)  # 睡醒后定时先跑了一轮，这时发送记录还是“发送中”
            seen.append(ReplenishmentSubmission.objects.get(id=submission.id).status)
            return real(**kwargs)

        self.group.send = send
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        self.assertEqual(seen, ["uncertain"])
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)),
                         ("completed", "sent", 1), submission.error)

    def recorded_but_still_unclear(self):
        """回执记下了，这次备货的状态还没来得及改，进程就停了。"""
        submission, approval, _plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        run._save(submission, status="uncertain", group_status="uncertain")
        return submission, approval

    def test_saying_it_is_not_there_checks_the_record_first(self):
        submission, _approval = self.recorded_but_still_unclear()
        said = self.said("group_missing")
        self.assertFalse(said["followup"])
        self.assertIn("发送记录", said["text"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_an_already_issued_confirmation_does_not_send_again(self):
        submission, approval = self.recorded_but_still_unclear()
        said = self.act({"step": "resend_group", "approvalId": approval.id})
        self.assertIn("没有重发", said)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))
