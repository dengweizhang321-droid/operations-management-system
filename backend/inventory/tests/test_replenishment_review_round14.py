"""反审第 14 轮：等待中取消、群消息结果不明、只重报一张、发群前已驳回，以及几条建议。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from inventory import replenishment_run as run
from inventory.errors import InventoryApiError
from inventory.models import (
    ReplenishmentApproval, ReplenishmentGroupDelivery, ReplenishmentPlanItem, ReplenishmentSubmission)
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
        self.assertEqual(submission.status, "uncertain")
        self.assertIn("回复“已经发起了”或“没有发起”", submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)
        self.assertFalse(self.said("rebuild")["followup"])

        answered = self.said("not_launched")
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
        for word in ("resubmit", "cancel_plans"):  # 重新出图的不是“重新提交”
            self.assertIn("还没有发起审批", self.said(word, "备货3021")["text"])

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
        self.act(self.said("not_launched")["followup"])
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

    def test_cancelling_everything_closes_the_submission_once_nothing_was_launched(self):
        submission, approval, plans = self.waiting("P1", "P2")
        main = self.records(approval)[0]
        self.cancel(*plans)
        (notice,) = self.tick()
        submission.refresh_from_db()
        self.assertEqual(submission.status, "uncertain")
        self.assertNotIn("没有发起审批", notice["text"])
        self.assertIn("这次备货收掉了", self.said("not_launched")["text"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "cancelled")
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)
        self.assertEqual(self.tick(), [])
        self.assertFalse(self.said("continue")["handled"])
        self.assertEqual(len(self.group.sends), 0)
        self.assertEqual(self.repeats("P1"), [])

    def test_answering_for_one_leaves_the_other_still_asked(self):
        first, first_approval, plans = self.waiting("P1")
        second, second_approval, _ = self.waiting("P2")
        self.clock += timedelta(minutes=31)
        second = self.drive(second)
        first = self.drive(first)
        self.assertEqual((first.status, second.status), ("uncertain", "uncertain"))
        self.cancel(*plans)
        listed = self.said("not_launched")
        self.assertFalse(listed["followup"])
        self.assertIn("有 2 张要确认", listed["text"])
        self.said("not_launched", run.main_no(first_approval))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("cancelled", "uncertain"))
        self.said("not_launched")
        second.refresh_from_db()
        self.assertEqual(second.status, "running")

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
        self.assertIn("没看到审批链接", line)
        self.assertIn("已经发起了", line)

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


class GroupUnclearTests(Case):
    def unclear(self, *codes, sent=False):
        """审批已点、发群那一下没有回应。sent=True 时群里其实收到了。"""
        submission, approval, _plans = self.waiting(*(codes or ("P1",)))
        self.fake.click(self.records(approval)[0])
        real = self.group.send

        def lost(**options):
            if sent:
                real(**options)
            raise InventoryApiError("请求超时", code="service_unavailable", status=503)

        with patch.object(self.group, "send", side_effect=lost):
            submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("uncertain", "uncertain"))
        self.tick()
        return submission, approval

    def test_it_asks_to_look_in_the_group_and_continue_says_the_same(self):
        submission, _approval = self.unclear()
        for text in (submission.error, self.said("continue")["text"]):
            self.assertIn("群里有了", text)
            self.assertIn("群里没有", text)
            self.assertNotIn("已经发起了", text)
        self.assertFalse(self.said("declared")["handled"])
        self.assertEqual(self.tick(5), [])
        self.assertEqual(len(self.group.sends), 0)

    def test_it_is_in_the_group_so_it_finishes_without_sending(self):
        submission, _approval = self.unclear(sent=True)
        answered = self.said("group_sent")
        self.assertIsNone(answered["followup"])
        self.assertIn("不再发", answered["text"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)),
                         ("completed", "sent", 1))
        delivery = ReplenishmentGroupDelivery.objects.get(id=submission.group_delivery_id)
        self.assertEqual(delivery.status, "delivered")
        self.assertFalse(self.said("group_missing")["handled"])

    def test_it_is_not_in_the_group_so_it_is_sent_once_more_after_the_summary(self):
        submission, _approval = self.unclear()
        self.clock += timedelta(minutes=1)
        answered = self.said("group_missing")
        self.assertEqual(answered["followup"]["step"], "resend_group")
        self.tick(5)
        self.assertEqual(len(self.group.sends), 0)  # 没输码之前什么也不发
        lines = "\n".join(self.preview(answered["followup"]))
        self.assertIn("只补发这一次", lines)
        self.assertIn("P1", lines)
        self.act(answered["followup"])
        with self.assertRaises(InventoryApiError):  # 同一份确认不能用两次
            self.act(answered["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)),
                         ("completed", "sent", 1))
        self.tick(5)
        self.assertEqual(len(self.group.sends), 1)

    def test_a_second_unclear_send_asks_again(self):
        submission, _approval = self.unclear()
        self.clock += timedelta(minutes=1)
        self.act(self.said("group_missing")["followup"])
        with patch.object(self.group, "send", side_effect=InventoryApiError("超时", status=503)):
            submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("uncertain", "uncertain"))
        self.clock += timedelta(minutes=1)
        self.act(self.said("group_missing")["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_a_rejection_meanwhile_says_unclear_and_resubmit_waits_for_the_answer(self):
        submission, approval = self.unclear()
        self.answer(approval, "已撤销")
        (notice,) = self.tick(31)
        self.assertIn("群消息不确定有没有发出", notice["text"])
        self.assertNotIn("群消息还没发。", notice["text"])
        number = run.main_no(approval)
        for word in ("resubmit", "notify"):
            answered = self.said(word, number)
            self.assertIsNone(answered["followup"], word)
            self.assertIn("群里有了", answered["text"], word)
        # 撤销了的不用再补发：记下没发出去，转去重新提交。
        answered = self.said("group_missing")
        self.assertIsNone(answered["followup"])
        self.assertIn(f"重新提交 {number}", answered["text"])
        self.assertEqual(self.said("resubmit", number)["followup"]["step"], "resubmit")

    def test_cancelling_the_plans_does_not_drop_the_open_question(self):
        submission, approval = self.unclear(sent=True)
        self.answer(approval, "已撤销")
        self.tick(31)
        self.act(self.said("cancel_plans", run.main_no(approval))["followup"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "uncertain")
        self.said("group_sent")
        self.assertEqual(self.drive(submission).status, "completed")

    def test_two_unclear_ones_must_be_named(self):
        first, first_approval = self.unclear("P1")
        second, second_approval = self.unclear("P2")
        answered = self.said("group_sent")
        for approval in (first_approval, second_approval):
            self.assertIn(run.main_no(approval), answered["text"])
        first.refresh_from_db()
        self.assertEqual(first.status, "uncertain")
        self.said("group_sent", run.main_no(first_approval))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("running", "uncertain"))


class TwoApprovalCase(Case):
    """两个供应商两张审批：P1 一张，Q1 一张。"""

    def two(self):
        submission = self.drive(self.submit(
            self.plans("P1") + self.plans("Q1", requires_inspection=False, supplier="供应商乙")))
        first, second = self.approvals(submission)
        return submission, first, second

    def click(self, approval):
        self.fake.click(self.main_record(approval))


class ResubmitOneTests(TwoApprovalCase):
    def resubmit(self, approval):
        self.answer(approval, "审批拒绝")
        self.tick(31)
        followup = self.said("resubmit", run.main_no(approval))["followup"]
        lines = "\n".join(self.preview(followup))
        self.act(followup, source_key=f"follow-{approval.id}")
        again = ReplenishmentSubmission.objects.order_by("-created_at").first()
        again = self.drive(again)
        (fresh,) = run.approvals_of(again.id)
        self.click(fresh)
        self.assertEqual(self.drive(again).status, "completed")
        return lines, self.messages()[-1]

    def test_the_new_message_says_the_other_one_stands(self):
        submission, first, second = self.two()
        self.click(first)
        self.click(second)
        self.drive(submission)
        number, other = run.main_no(first), run.main_no(second)
        lines, message = self.resubmit(first)
        head = message.split("\n")[0]
        self.assertRegex(head, rf"{number} 重新提交，以这条为准。\d\d-\d\d \d\d:\d\d 那条里的 {other} 不变")
        self.assertNotIn("代替", message)
        self.assertIn(head, lines)
        # 另一张后来也重新提交：仍然不说代替整条旧消息。
        lines, message = self.resubmit(second)
        head = message.split("\n")[0]
        self.assertIn(f"{other} 重新提交", head)
        self.assertNotIn("代替", head)
        self.assertNotIn("不变", head)

    def test_a_single_approval_still_replaces_the_old_message(self):
        submission = self.launched("P1")
        (approval,) = self.approvals(submission)
        _lines, message = self.resubmit(approval)
        self.assertRegex(message.split("\n")[0], r"重新提交，以这条为准，代替 \d\d-\d\d \d\d:\d\d 的消息")


class RejectedBeforeGroupTests(TwoApprovalCase):
    def rejected_first(self, status="审批拒绝"):
        submission, first, second = self.two()
        self.click(first)
        submission = self.drive(submission)
        self.answer(first, status)
        self.tick(31)
        self.click(second)
        submission.refresh_from_db()
        if submission.status == "uncertain":
            self.tick()  # 链接回来了，自动接着做
            submission.refresh_from_db()
        if submission.status == "stopped":
            run.resume(submission.id, ACTOR)
        submission = self.drive(submission)
        return submission, first, second

    def test_it_stops_before_the_group_and_asks(self):
        submission, first, _second = self.rejected_first()
        number = run.main_no(first)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        for words in (f"{number} 的审批被驳回", f"重新提交 {number}", f"取消 {number} 的计划", "发剩下的"):
            self.assertIn(words, submission.error)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0))

    def test_after_cancelling_the_rest_is_sent(self):
        submission, first, second = self.rejected_first("已撤销")
        self.act(self.said("cancel_plans", run.main_no(first))["followup"])
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)
        self.assertIn("Q1", self.messages()[0])
        self.assertNotIn("P1", self.messages()[0])
        self.assertNotIn(run.main_no(first), self.messages()[0])
        self.assertNotIn(run.main_no(first), submission.detail["notice"]["text"].split("\n\n")[-1])

    def test_after_resubmitting_the_rest_is_sent(self):
        submission, first, second = self.rejected_first()
        self.act(self.said("resubmit", run.main_no(first))["followup"])
        self.said("continue")
        old = self.drive(submission)
        self.assertEqual((old.status, len(self.group.sends)), ("completed", 1), old.error)
        self.assertIn("Q1", self.messages()[0])
        self.assertNotIn("P1", self.messages()[0])

    def test_withdrawn_right_after_the_click_is_not_announced(self):
        submission, approval, _plans = self.waiting("P1")
        self.click(approval)
        self.answer(approval, "已撤销")
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0))
        self.assertIn("审批已撤销", submission.error)
        self.assertNotIn("发剩下的", submission.error)
        self.assertEqual(self.tick(31)[-1]["kind"], "stopped")  # 只说这一次，不再另发一遍驳回提醒
        self.assertEqual(self.tick(31), [])


class SuggestionTests(Case):
    def test_it_says_which_row_to_click_as_soon_as_it_is_ready(self):
        submission = self.submit(self.plans("P1", "P2"))
        (notice,) = self.tick()
        submission.refresh_from_db()
        self.assertEqual((submission.status, notice["kind"]), ("waiting_click", "click"))
        for words in ("备货3021（P1", "备货流程发起", "共 2 个货品"):
            self.assertIn(words, notice["text"])
        self.assertEqual(self.tick(1), [])
        self.clock += timedelta(minutes=31)
        self.drive(submission)
        self.tick()
        self.assertIn("备货3021 那一行", self.said("not_launched")["text"])

    def test_running_the_same_code_twice_at_once_creates_nothing_extra(self):
        payload = {
            "productCode": "P9", "productName": "产品P9", "supplier": "供应商甲", "warehouse": "广东仓",
            "buyer": "王采购", "operatorName": "张运营", "plannedQuantity": 3,
        }
        first = self.submit(self.plans("P1"), "same-code")
        real = run._existing
        seen = []

        def late(source_key):  # 头两眼都还没看见另一个
            seen.append(source_key)
            return None if len(seen) <= 2 else real(source_key)

        def imported(*_args, **_kwargs):
            return self.plans("P1")

        facts = {"contentSha256": "a" * 64, "problems": [], "approvals": []}
        before = ReplenishmentPlanItem.objects.count()
        with patch.object(run, "switches", return_value=ON), patch.object(run, "_existing", side_effect=late), \
                patch.object(run, "examine", return_value=facts), patch.object(run, "import_plans", side_effect=imported):
            result = run.submit([payload], source_key="same-code", actor_email=ACTOR,
                                content_sha256="a" * 64, source_batch_id="b")
        self.assertEqual(result["submissionId"], first.id)
        self.assertEqual(ReplenishmentPlanItem.objects.count(), before)

    def test_two_stopped_ones_are_listed_and_named(self):
        first, first_approval, _ = self.waiting("P1")
        second, second_approval, _ = self.waiting("P2")
        run._save(first, status="stopped", error=f"{run.main_no(first_approval)} 的钉钉请求超时")
        run._save(second, status="stopped", error=f"{run.main_no(second_approval)} 的钉钉请求超时")
        numbers = run.main_no(first_approval), run.main_no(second_approval)
        answered = self.said("continue")
        for number in numbers:
            self.assertIn(f"{number}", answered["text"])
        self.assertIn(f"继续 {numbers[0]}", answered["text"])
        for number in numbers:
            self.assertNotIn(f"{number}：{number}", answered["text"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("stopped", "stopped"))
        self.assertIn(numbers[1], self.said("continue", numbers[1])["text"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("stopped", "running"))
        self.assertIn(numbers[0], self.said("continue")["text"])

    def test_notify_without_a_number_reads_the_status_again(self):
        submission, approval = self.rejected("P1", status="审批拒绝")
        self.answer(approval, "审批通过")  # 驳回后又通过了
        answered = self.said("notify")
        self.assertIsNone(answered["followup"])
        self.assertIn("审批通过", answered["text"])

    def test_notify_without_a_number_finds_one_not_yet_checked(self):
        submission = self.launched("P1")
        self.answer(self.approvals(submission)[0], "已撤销")
        self.assertEqual(self.said("notify")["followup"]["step"], "notify_purchase")

    def test_twenty_goods_are_marked_and_checked_with_few_calls(self):
        codes = [f"P{index}" for index in range(20)]
        submission = self.submit(self.plans(*codes))
        counts, engine = [], self.engine()
        while True:
            before = len(self.fake.commands)
            result = engine.step(submission.id)
            submission.refresh_from_db()
            counts.append((submission.step, len(self.fake.commands) - before))
            if result != run.MORE:
                break
        self.assertLessEqual(max(count for step, count in counts if step in {"mark", "click"}), 20, counts)
        before = len(self.fake.commands)
        self.engine().step(submission.id)
        self.assertLessEqual(len(self.fake.commands) - before, 10)
        (approval,) = self.approvals(submission)
        number = run.main_no(approval)
        rows = self.records(approval)
        self.assertEqual({self.fake.cell(row, "approvalStatus") for row in rows[1:]},
                         {f"随 {number} 一起提交，不用点"})
        self.fake.click(rows[0])
        engine = self.engine()
        before = len(self.fake.commands)
        submission = self.drive(submission)
        self.assertLessEqual(len(self.fake.commands) - before, 25)
        self.assertEqual({self.fake.cell(row, "approvalStatus") for row in rows[1:]}, {f"已随 {number} 一起提交"})
