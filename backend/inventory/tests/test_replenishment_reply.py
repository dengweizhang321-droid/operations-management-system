"""确认人在私聊里回的几种话：查状态、继续、已经发起了、没有发起、重新出图。"""
from __future__ import annotations

from datetime import timedelta

from inventory import replenishment_run as run
from inventory import replenishment_reply as reply
from inventory.errors import InventoryApiError
from inventory.models import ReplenishmentPlanItem
from inventory.tests.test_replenishment_run import ACTOR, ME, RunCase


class ReplyCase(RunCase):
    def say(self, word, actor=ACTOR):
        return reply.reply(word, actor, engine=self.engine())

    def preview(self, asked, actor=ACTOR):
        return "\n".join(reply.followup_preview(
            asked["step"], asked["approvalId"], actor, engine=self.engine())["lines"])

    def confirm(self, asked, actor=ACTOR):
        return reply.followup_run(asked["step"], asked["approvalId"], actor, engine=self.engine())["text"]

    def uncertain(self):
        """系统发起后钉钉没回应，也没出现链接。"""
        self.fake.flow_fills = False
        submission = self.drive(self.submit(
            self.plans("P1", "P2"), system_launch=True, bound_user_id=ME, confirmer_user_id=ME,
            operator_user_id=lambda name: f"user-{name}"))
        self.clock += timedelta(minutes=3)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        return submission


class ContinueTests(ReplyCase):
    def test_nothing_waiting_is_left_to_the_ordinary_chat(self):
        for word in ("continue", "declared", "not_launched", "rebuild"):
            with self.subTest(word=word):
                self.assertFalse(self.say(word)["handled"])

    def test_continue_resumes_only_the_askers_stopped_submission(self):
        submission = self.drive(self.submit(self.plans("P1", "P2")))
        waiting = self.say("continue")
        self.assertIn("备货流程发起", waiting["text"])
        run._save(submission, status="stopped", error="钉钉请求超时")
        self.assertFalse(self.say("continue", "other@example.invalid")["handled"])
        answered = self.say("continue")
        self.assertIn("接着做", answered["text"])
        self.assertIsNone(answered["followup"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "running")

    def test_continue_on_an_unknown_result_asks_for_a_check_first(self):
        submission = self.uncertain()
        answered = self.say("continue")
        self.assertIn("已经发起了", answered["text"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "uncertain")

    def test_status_reports_without_doing_anything(self):
        submission = self.submit(self.plans("P1", "P2"), key="ai-act-d1")
        self.assertIn("正在做", reply.status_text("ai-act-d1")["text"])
        self.assertFalse(reply.status_text("ai-act-none")["found"])
        submission = self.drive(submission)
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        self.drive(submission)
        text = reply.status_text("ai-act-d1")["text"]
        self.assertIn("已经提交过，没有再发起，也没有再发群", text)
        self.assertIn("备货3021", text)
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (0, 1))


class UncertainTests(ReplyCase):
    def test_already_launched_with_a_link_carries_straight_on(self):
        submission = self.uncertain()
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        answered = self.say("declared")
        self.assertIsNone(answered["followup"])
        self.assertEqual(self.drive(submission).status, "completed")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 1))

    def test_already_launched_without_a_link_needs_a_second_confirmation(self):
        submission = self.uncertain()
        answered = self.say("declared")
        self.assertIn("只补发群消息吗", answered["text"])
        self.assertEqual(answered["followup"]["step"], "declare_launched")
        self.assertIn("只补发群消息，不会再发起审批", self.preview(answered["followup"]))
        self.assertEqual(self.group.sends, [])
        with self.assertRaises(InventoryApiError):
            self.confirm(answered["followup"], "other@example.invalid")
        self.confirm(answered["followup"])
        self.assertEqual(self.drive(submission).status, "completed")
        with self.assertRaises(InventoryApiError):
            self.confirm(answered["followup"])
        self.drive(submission)
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 1))

    def test_not_launched_is_relaunched_only_after_confirming(self):
        submission = self.uncertain()
        answered = self.say("not_launched")
        self.assertEqual(answered["followup"]["step"], "relaunch")
        self.assertIn("重新发起备货3021 的审批（2 个货品，6 件）", self.preview(answered["followup"]))
        self.drive(submission)
        self.assertEqual(len(self.flow_calls()), 1)
        self.fake.flow_fills = True
        self.confirm(answered["followup"])
        self.assertEqual(self.drive(submission).status, "completed")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (2, 1))

    def test_a_link_that_appeared_blocks_the_relaunch_summary(self):
        submission = self.uncertain()
        answered = self.say("not_launched")
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        with self.assertRaisesMessage(InventoryApiError, "已经有审批单"):
            self.preview(answered["followup"])


class RebuildReplyTests(ReplyCase):
    def test_a_changed_quantity_can_be_redrawn_after_confirming(self):
        plans = self.plans("P1", "P2")
        submission = self.drive(self.submit(plans))
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assertFalse(self.say("rebuild")["followup"])  # 先要问清楚发起了没有
        ReplenishmentPlanItem.objects.filter(id=plans[1].id).update(planned_quantity=9)
        self.assertFalse(self.say("rebuild")["followup"])
        answered = self.say("not_launched")
        self.assertEqual(answered["followup"]["step"], "rebuild")
        summary = self.preview(answered["followup"])
        self.assertIn("按现在的数量重新出图", summary)
        self.assertIn("P2｜9 件", summary)
        (old,) = self.approvals(submission)
        self.confirm(answered["followup"])
        submission = self.drive(submission)
        old.refresh_from_db()
        self.assertEqual((old.status, submission.status), ("voided", "waiting_click"))
