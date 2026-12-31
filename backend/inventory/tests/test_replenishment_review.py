"""审批发出去以后：按时读结果、提醒确认人、确认人决定通知采购、重新提交还是取消。"""
from __future__ import annotations

from datetime import datetime, timedelta
import re
from unittest.mock import patch

from inventory import replenishment_reply as reply
from inventory import replenishment_review as review
from inventory import replenishment_run as run
from inventory import replenishment_table as table_module
from inventory.errors import InventoryApiError
from inventory.models import (
    ReplenishmentApproval,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
    ReplenishmentSubmission,
)
from inventory.plans import query_plans
from inventory.tests.fake_dingtalk import APPROVAL_CONFIG
from inventory.tests.test_replenishment_run import ACTOR, RunCase


class ReviewCase(RunCase):
    def setUp(self):
        super().setUp()
        self.clock = datetime(2026, 12, 28, 10, 0, tzinfo=run.SHANGHAI)

    def launched(self, *codes, more=()):
        """建好、点过、群消息已发的一次备货。"""
        submission = self.drive(self.submit(self.plans(*codes) + list(more)))
        for approval in self.approvals(submission):
            self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("completed", "sent"))
        self.tick()  # 确认过完成通知
        return submission

    def tick(self, minutes=0):
        self.clock += timedelta(minutes=minutes)
        with patch.object(run, "switches", return_value={"enabled": True, "systemLaunch": False}):
            notices = run.tick(engine=self.engine())["notices"]
        for notice in notices:
            run.acknowledge(notice["submissionId"], notice["seq"])
        return notices

    def reads(self):
        return [args for args in self.fake.commands if args[1:3] == ["record", "query"]]

    def answer(self, approval, status):
        self.fake.set_cell(self.main_record(approval), "approvalStatus", status)

    def rejected(self, *codes, status="已撤销"):
        submission = self.launched(*codes)
        (approval,) = self.approvals(submission)
        self.answer(approval, status)
        self.tick(31)
        return submission, approval

    def said(self, word, number=""):
        return reply.reply(word, ACTOR, engine=self.engine(), number=number)

    def preview(self, followup):
        return reply.followup_preview(followup["step"], followup["approvalId"], ACTOR, engine=self.engine())["lines"]

    def act(self, followup, source_key="follow-1"):
        return reply.followup_run(followup["step"], followup["approvalId"], ACTOR, engine=self.engine(),
                                  source_key=source_key)["text"]


class CheckTests(ReviewCase):
    def test_a_withdrawn_approval_reminds_the_confirmer_once_and_sends_nothing(self):
        submission = self.launched("P1", "P2")
        (approval,) = self.approvals(submission)
        self.answer(approval, "已撤销")
        (notice,) = self.tick(31)
        self.assertEqual((notice["kind"], notice["confirmedBy"]), ("review", ACTOR))
        text = notice["text"]
        self.assertIn("备货3021 的审批已撤销（供应商甲，2 个货品，6 件）", text)
        self.assertRegex(text, r"群消息 \d\d-\d\d \d\d:\d\d 已经发过，采购可能已经看到")
        self.assertIn("这 2 条计划还算在途，补货建议会少算这些数", text)
        for line in ("回复「通知采购」", "回复「重新提交 备货3021」", "回复「取消 备货3021 的计划」"):
            self.assertIn(line, text)
        self.assertEqual(len(self.group.sends), 1)
        self.assertEqual(set(ReplenishmentPlanItem.objects.values_list("status", flat=True)), {"confirmed"})
        before = len(self.fake.commands)
        self.assertEqual(self.tick(31), [])
        self.assertEqual(len(self.fake.commands), before)  # 有结果了就不再读

    def test_all_waiting_main_rows_are_read_together_every_half_hour_from_9_to_21(self):
        submission = self.launched("P1", more=self.plans("P2", requires_inspection=False, supplier="供应商乙"))
        first, second = self.approvals(submission)
        start = len(self.reads())
        self.tick(20)
        self.assertEqual(len(self.reads()), start)
        self.tick(11)
        (query,) = self.reads()[start:]
        self.assertEqual(set(query[query.index("--record-ids") + 1].split(",")),
                         {self.main_record(first), self.main_record(second)})
        self.clock = datetime(2026, 12, 28, 21, 1, tzinfo=run.SHANGHAI)
        self.tick()
        self.clock = datetime(2026, 12, 29, 8, 59, tzinfo=run.SHANGHAI)
        self.tick()
        self.assertEqual(len(self.reads()), start + 1)
        self.tick(1)
        self.assertEqual(len(self.reads()), start + 2)

    def test_approved_is_recorded_quietly_and_not_read_again(self):
        submission = self.launched("P1")
        (approval,) = self.approvals(submission)
        self.answer(approval, "审批通过")
        self.assertEqual(self.tick(31), [])
        approval.refresh_from_db()
        self.assertEqual(approval.approval_status, "审批通过")
        before = len(self.reads())
        self.tick(31)
        self.assertEqual(len(self.reads()), before)

    def test_unknown_words_are_passed_on_once_without_guessing(self):
        submission = self.launched("P1")
        (approval,) = self.approvals(submission)
        self.answer(approval, "审批挂起")
        (notice,) = self.tick(31)
        self.assertEqual(notice["text"], "备货3021 的审批状态变成“审批挂起”，请看一下")
        self.assertEqual(self.tick(31), [])
        self.answer(approval, "已撤销")
        self.assertIn("备货3021 的审批已撤销", self.tick(31)[0]["text"])

    def test_refused_is_said_differently_from_withdrawn(self):
        submission = self.launched("P1")
        self.answer(self.approvals(submission)[0], "审批拒绝")
        self.assertIn("备货3021 的审批被驳回（", self.tick(31)[0]["text"])

    def test_more_words_can_be_added_in_the_settings(self):
        self.table = table_module.ApprovalTable(
            self.gateway, {**APPROVAL_CONFIG, "rejectedStatuses": ["审批拒绝", "已撤销", "已终止"]}, put=self.fake.put)
        submission = self.launched("P1")
        self.answer(self.approvals(submission)[0], "已终止")
        self.assertIn("备货3021 的审批被驳回（", self.tick(31)[0]["text"])

    def test_the_systems_own_marks_are_not_reported_as_unknown(self):
        submission = self.launched("P1", "P2")
        (approval,) = self.approvals(submission)
        for mark in ("待发起：点这一行（共 2 个货品）", "系统发起中，不要点", "先不要点，数据有变化",
                     "随 备货3021 一起提交，不用点", "已随 备货3021 一起提交"):
            self.answer(approval, mark)
            self.assertEqual(self.tick(31), [])

    def test_nothing_after_60_days_is_said_once_then_dropped(self):
        self.launched("P1")
        ReplenishmentApproval.objects.update(launched_at=self.clock - timedelta(days=60))
        (notice,) = self.tick(31)
        self.assertIn("备货3021 的审批 60 天了还没有结果", notice["text"])
        before = len(self.reads())
        self.assertEqual(self.tick(31), [])
        self.assertEqual(len(self.reads()), before)

    def test_only_the_rejected_one_of_two_is_mentioned(self):
        submission = self.launched("P1", more=self.plans("P2", requires_inspection=False, supplier="供应商乙"))
        first, second = self.approvals(submission)
        self.answer(second, "已撤销")
        (notice,) = self.tick(31)
        self.assertIn(f"{run.main_no(second)} 的审批已撤销（供应商乙，1 个货品，3 件）", notice["text"])
        self.assertNotIn(run.main_no(first), notice["text"])

    def test_two_rejected_at_once_arrive_in_one_message(self):
        submission = self.launched("P1", more=self.plans("P2", requires_inspection=False, supplier="供应商乙"))
        for approval in self.approvals(submission):
            self.answer(approval, "已撤销")
        (notice,) = self.tick(31)
        self.assertIn("备货3021 的审批已撤销", notice["text"])
        self.assertIn("备货3022 的审批已撤销", notice["text"])

    def test_a_failed_read_is_tried_again_half_an_hour_later(self):
        submission = self.launched("P1")
        self.answer(self.approvals(submission)[0], "已撤销")
        self.fake.fail("aitable record query", times=2)
        self.assertEqual(self.tick(31), [])
        before = len(self.reads())
        self.assertEqual(self.tick(5), [])
        self.assertEqual(len(self.reads()), before)
        self.assertIn("已撤销", self.tick(26)[0]["text"])


class NotifyPurchaseTests(ReviewCase):
    def test_the_group_is_told_once_after_the_summary_is_confirmed(self):
        self.rejected("P1", "P2")
        answered = self.said("notify")
        self.assertEqual(answered["followup"]["step"], "notify_purchase")
        lines = self.preview(answered["followup"])
        self.assertIn("@梁家明 备货3021 审批没通过，请先不要下单。已经下单的请说一声。", "\n".join(lines))
        self.assertEqual(len(self.group.sends), 1)
        self.assertIn("已在群里 @采购", self.act(answered["followup"]))
        self.assertEqual(self.group.sends[1]["message"],
                         "@user-梁家明 备货3021 审批没通过，请先不要下单。已经下单的请说一声。")
        self.assertEqual(self.group.sends[1]["user_ids"], ["user-梁家明"])
        notice = ReplenishmentGroupDelivery.objects.order_by("-created_at").first()
        self.assertEqual(notice.plan_ids, [])  # 不算作这些计划“发过备货群”
        again = self.said("notify", "备货3021")
        self.assertIn("已经通知过采购", again["text"])
        self.assertIsNone(again["followup"])
        with self.assertRaisesMessage(InventoryApiError, "已经通知过"):
            self.act(answered["followup"])
        self.assertEqual(len(self.group.sends), 2)

    def test_an_unclear_send_is_never_repeated(self):
        self.rejected("P1")
        followup = self.said("notify")["followup"]
        self.group.fail_send = True
        self.assertIn("不确定有没有发出，没有重发", self.act(followup))
        self.group.fail_send = False
        self.assertIsNone(self.said("notify", "备货3021")["followup"])
        self.assertEqual(len(self.group.sends), 2)

    def test_with_two_rejected_it_asks_which_one(self):
        submission = self.launched("P1", more=self.plans("P2", requires_inspection=False, supplier="供应商乙"))
        for approval in self.approvals(submission):
            self.answer(approval, "已撤销")
        self.tick(31)
        answered = self.said("notify")
        self.assertIsNone(answered["followup"])
        self.assertIn("回复“通知采购 备货3021”", answered["text"])
        self.assertEqual(self.said("notify", "备货3022")["followup"]["step"], "notify_purchase")

    def test_without_a_rejected_approval_it_is_ordinary_chat(self):
        self.launched("P1")
        self.assertEqual(self.said("notify"), {"handled": False, "text": "", "followup": None})


class ResubmitTests(ReviewCase):
    def test_the_old_one_is_kept_and_the_new_group_message_replaces_the_old(self):
        submission, approval = self.rejected("P1", "P2")
        old_url = ReplenishmentApproval.objects.get(id=approval.id).approval_url
        main, follower = self.records(approval)
        answered = self.said("resubmit", "备货3021")
        self.assertEqual(answered["followup"]["step"], "resubmit")
        self.assertIn("重新走一遍", "\n".join(self.preview(answered["followup"])))
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "已撤销")  # 出摘要不动表
        self.assertIn("已开始重新提交", self.act(answered["followup"]))
        self.assertIn("已开始重新提交", self.act(answered["followup"]))  # 同一张草稿再确认
        approval.refresh_from_db()
        self.assertEqual((approval.status, approval.approval_url), ("voided", old_url))
        again = ReplenishmentSubmission.objects.get(source_key="follow-1")
        self.assertEqual(ReplenishmentSubmission.objects.count(), 2)

        again = self.drive(again)
        (fresh,) = self.approvals(again)
        self.assertEqual((again.status, fresh.replaces_id), ("waiting_click", approval.id))
        self.assertEqual(self.fake.cell(self.main_record(fresh), "approvalStatus"), "待发起：点这一行（共 2 个货品）")
        self.assertFalse(self.fake.cell(main, "approvalUrl"))
        self.assertFalse(self.fake.cell(follower, "approvalUrl"))
        self.assertEqual(len(self.group.sends), 1)

        self.fake.click(self.main_record(fresh))
        again = self.drive(again)
        self.assertEqual((again.status, again.group_status, len(self.group.sends)), ("completed", "sent", 2))
        message = self.group.sends[1]["message"]
        self.assertRegex(message.split("\n")[0], r"^重新提交，以这条为准，代替 \d\d-\d\d \d\d:\d\d 的消息$")

    def test_only_after_it_was_rejected(self):
        self.launched("P1")
        answered = self.said("resubmit", "备货3021")
        self.assertIsNone(answered["followup"])
        self.assertIn("只有驳回或撤销后才能重新提交", answered["text"])
        self.assertIn("没有找到", self.said("resubmit", "备货9999")["text"])

    def test_an_old_link_that_will_not_clear_stops_before_launching(self):
        self.rejected("P1")
        followup = self.said("resubmit", "备货3021")["followup"]
        self.act(followup)
        again = ReplenishmentSubmission.objects.get(source_key="follow-1")
        with patch.object(table_module.ApprovalTable, "_update", lambda *args: None):
            again = self.drive(again)
        self.assertEqual(again.status, "stopped")
        self.assertIn("请手工清空", again.error)
        self.assertEqual(self.flow_calls(), [])
        self.assertEqual(len(self.group.sends), 1)


class ResubmitBeforeTheGroupWentOutTests(ReviewCase):
    def test_nothing_is_said_to_be_replaced_and_the_old_one_is_closed(self):
        submission = self.drive(self.submit(self.plans("P1", "P2")))
        (approval,) = self.approvals(submission)
        main, second = self.records(approval)
        self.fake.set_cell(second, "plannedQuantity", 999)
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("stopped", ""))
        self.fake.set_cell(second, "plannedQuantity", 3)
        self.answer(approval, "已撤销")
        self.tick(31)
        followup = self.said("resubmit", "备货3021")["followup"]
        self.assertIn("原来那次群里还没发过", "\n".join(self.preview(followup)))
        self.act(followup)
        submission.refresh_from_db()
        self.assertEqual(submission.status, "cancelled")
        again = self.drive(ReplenishmentSubmission.objects.get(source_key="follow-1"))
        self.fake.click(self.main_record(self.approvals(again)[0]))
        again = self.drive(again)
        self.assertEqual((again.status, again.group_status, len(self.group.sends)), ("completed", "sent", 1))
        self.assertNotIn("重新提交", self.group.sends[0]["message"])


class CancelTests(ReviewCase):
    def test_the_plans_are_cancelled_through_the_ordinary_cancel(self):
        self.rejected("P1", "P2")
        answered = self.said("cancel_plans", "备货3021")
        self.assertEqual(answered["followup"]["step"], "cancel_plans")
        lines = "\n".join(self.preview(answered["followup"]))
        self.assertIn("取消 2 条备货计划", lines)
        self.assertIn("已取消 2 条计划", self.act(answered["followup"]))
        self.assertEqual(set(ReplenishmentPlanItem.objects.values_list("status", flat=True)), {"cancelled"})
        self.assertEqual(len(self.group.sends), 1)
        self.assertIn("没有还在途的计划", self.said("cancel_plans", "备货3021")["text"])

    def test_not_while_the_approval_is_still_waiting(self):
        self.launched("P1")
        answered = self.said("cancel_plans", "备货3021")
        self.assertIsNone(answered["followup"])
        self.assertIn("还没有被驳回或撤销", answered["text"])


class PlanListTests(ReviewCase):
    def test_submitted_plans_say_which_approval_they_went_with(self):
        submission = self.drive(self.submit(self.plans("P1")))
        other = self.plans("P9")[0]

        def numbers():
            return {item["id"]: item["submittedApproval"] for item in query_plans({})["items"]}

        plan_id = review.plan_ids_of(submission.id)[0]
        self.assertEqual(numbers(), {plan_id: "", other.id: ""})  # 还没发起
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        self.drive(submission)
        self.assertEqual(numbers(), {plan_id: "备货3021", other.id: ""})
