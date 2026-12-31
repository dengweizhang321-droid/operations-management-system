"""反审第 20 轮与设计 15.14：B12–B16、撤销后重新提交、B8 冷却。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from inventory import replenishment_reply as reply
from inventory import replenishment_review as review
from inventory import replenishment_run as run
from inventory.errors import InventoryApiError
from inventory.models import (
    ReplenishmentApproval, ReplenishmentGroupDelivery, ReplenishmentSubmission)
from inventory.tests.test_replenishment_review_round14 import Case
from inventory.tests.test_replenishment_run import ACTOR


REMIND_RE = "多出一张审批"


class B12MainQuantityRememberedTests(Case):
    def changed_before_link(self, orig=53, edited=60):
        plans = self.plans("P1", planned_quantity=orig)
        submission = self.drive(self.submit(plans))
        self.assertEqual(submission.status, "waiting_click")
        (approval,) = self.approvals(submission)
        main = self.records(approval)[0]
        self.fake.set_cell(main, "plannedQuantity", edited)
        submission = self.drive(submission)
        return submission, approval, main

    def test_late_link_after_revert_still_stops(self):
        submission, approval, main = self.changed_before_link(53, 60)
        self.assertEqual(submission.status, "uncertain", submission.error)
        self.assertNotIn("改回 53", submission.error)
        self.assertIn("已经发起了", submission.error)
        self.assertIn("没有发起", submission.error)
        approval.refresh_from_db()
        self.assertEqual(approval.progress.get("sawOtherQuantity"), 60)

        # 表改回 53，链接晚回来，重启后再建一个新 Engine。
        self.fake.set_cell(main, "plannedQuantity", 53)
        self.fake.click(main)
        fresh_engine = self.engine()
        with patch.object(run, "switches", return_value={"enabled": True, "systemLaunch": False}):
            run.tick(engine=fresh_engine)
        fresh_engine.drive(submission.id)
        submission.refresh_from_db()
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        self.assertIn("表里曾经是 60 件，审批单可能不是 53 件", submission.error)
        self.assertIn("1. 先在钉钉撤销这张审批；2. 把表里 P1 的数改回 53；3. 再回复“重新提交 备货3021”", submission.error)
        self.assertIn("要换数量，请取消后重新下指令", submission.error)

    def test_confirm_declared_without_link_still_stops(self):
        submission, approval, main = self.changed_before_link(53, 60)
        self.fake.set_cell(main, "plannedQuantity", 53)
        first = self.said("declared")
        self.assertFalse(first["followup"])
        self.assertIn("曾经是 60 件，审批单可能不是 53 件", first["text"])
        self.assertIn("先在钉钉撤销", first["text"])

        self.clock += timedelta(minutes=31)
        second = self.said("declared")
        self.assertEqual(second["followup"]["step"], "declare_launched")
        self.act(second["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        self.assertIn("表里曾经是 60 件，审批单可能不是 53 件", submission.error)

    def test_not_launched_clears_record_and_guides_revert_then_finishes(self):
        submission, approval, main = self.changed_before_link(53, 60)
        self.assertNotIn("改回 53", submission.error)
        answered = self.said("not_launched")
        self.assertFalse(answered["followup"])
        self.assertIn("请把表里 P1 的数改回 53，再回复“继续”；要换数量，请取消后重新下指令", answered["text"])
        self.assertIn(REMIND_RE, answered["text"])
        approval.refresh_from_db()
        self.assertNotIn("sawOtherQuantity", approval.progress)

        self.fake.set_cell(main, "plannedQuantity", 53)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1), submission.error)
        self.assertIn("× 53台", self.messages()[0])

    def test_not_launched_when_link_just_arrived_keeps_record(self):
        submission, approval, main = self.changed_before_link(53, 60)
        self.fake.set_cell(main, "plannedQuantity", 53)
        self.fake.click(main)
        answered = self.said("not_launched")
        self.assertIn("表里曾经是 60 件，审批单可能不是 53 件", answered["text"])
        self.assertIn("先在钉钉撤销", answered["text"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)

    def test_both_main_and_follower_edited_hides_only_main_until_answered(self):
        submission, approval, _plans = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.fake.set_cell(main, "plannedQuantity", 60)
        self.fake.set_cell(second, "plannedQuantity", 27)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertNotIn("P1 的数改回 3", submission.error)
        self.assertIn("P2 的数改回 3", submission.error)
        answered = self.said("not_launched")
        self.assertIn("P1 的数改回 3", answered["text"])
        self.assertIn("P2 的数改回 3", answered["text"])

    def test_cleared_main_quantity_none_is_remembered(self):
        submission, approval, main = self.changed_before_link(53, 60)
        approval.refresh_from_db()
        # 模拟第一次看到时就是 None
        run._save(approval, progress={**approval.progress, "sawOtherQuantity": None})
        self.fake.set_cell(main, "plannedQuantity", 53)
        self.fake.click(main)
        self.tick(1)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        self.assertIn("主行曾经没有备货数量，审批单可能不是 53 件", submission.error)

    def test_changed_only_while_uncertain_is_caught_by_look_for_links(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.fake.set_cell(main, "plannedQuantity", 10)
        self.tick(1)
        approval.refresh_from_db()
        self.assertEqual(approval.progress.get("sawOtherQuantity"), 10)
        self.fake.set_cell(main, "plannedQuantity", 3)
        self.fake.click(main)
        self.tick(1)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0), submission.error)
        self.assertIn("表里曾经是 10 件，审批单可能不是 3 件", submission.error)


class ResubmitEndToEndTests(Case):
    def stopped_on_main_change(self, orig=53, edited=60):
        plans = self.plans("P1", planned_quantity=orig)
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)
        main = self.records(approval)[0]
        self.fake.set_cell(main, "plannedQuantity", edited)
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        return submission, approval, main

    def test_resubmit_end_to_end_after_withdraw_and_revert(self):
        submission, approval, main = self.stopped_on_main_change(53, 60)
        self.assertIn("1. 先在钉钉撤销这张审批；2. 把表里 P1 的数改回 53；3. 再回复“重新提交 备货3021”", submission.error)
        self.answer(approval, "已撤销")
        self.fake.set_cell(main, "plannedQuantity", 53)
        self.act(self.said("resubmit", "备货3021")["followup"])
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "waiting_click", again.error)
        self.fake.click(main)
        again = self.drive(again)
        self.assertEqual((again.status, len(self.group.sends)), ("completed", 1), again.error)
        self.assertIn("× 53台", self.messages()[0])

    def test_resubmit_forgot_to_revert_gives_clear_hint_then_continue_works(self):
        submission, approval, main = self.stopped_on_main_change(53, 60)
        self.answer(approval, "已撤销")
        # 故意忘记把表改回 53，直接重新提交
        self.act(self.said("resubmit", "备货3021")["followup"])
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "stopped", again.error)
        self.assertIn("请把表里 P1 的数改回 53，再回复“继续”；要换数量，请取消后重新下指令", again.error)
        self.assertNotEqual(again.error, "P1：钉钉字段“备货数量”写入后回查不一致")

        # 改回 53 后回复“继续”能走通
        self.fake.set_cell(main, "plannedQuantity", 53)
        self.said("continue")
        again = self.drive(again)
        self.assertEqual(again.status, "waiting_click", again.error)
        self.fake.click(main)
        again = self.drive(again)
        self.assertEqual((again.status, len(self.group.sends)), ("completed", 1), again.error)
        self.assertIn("× 53台", self.messages()[0])

    def test_follower_changed_prompt_has_ordered_resubmit_steps_and_works(self):
        submission, approval, _plans = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.fake.click(main)
        self.fake.set_cell(second, "plannedQuantity", 10)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertIn("改回原来的数就回复“继续”", submission.error)
        self.assertIn("1. 先在钉钉撤销这张审批；2. 把表里 P2 的数改回 3；3. 再回复“重新提交 备货3021”", submission.error)
        self.assertIn("要换数量，请取消后重新下指令", submission.error)

        self.answer(approval, "已撤销")
        self.fake.set_cell(second, "plannedQuantity", 3)
        self.act(self.said("resubmit", "备货3021")["followup"])
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "waiting_click", again.error)
        self.fake.click(main)
        again = self.drive(again)
        self.assertEqual((again.status, len(self.group.sends)), ("completed", 1), again.error)


class B13LeaseProtectionTests(Case):
    def test_stale_engine_exits_without_overwriting_after_lease_stolen(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        stale = self.engine()
        real_read = self.table.approval_states
        raced = []

        def slow_read(record_ids):
            result = real_read(record_ids)
            if not raced:
                raced.append(True)
                # 旧执行睡了 11 分钟，期间另一台执行抢走租约并走完
                self.clock += timedelta(minutes=11)
                self.fake.click(main)
                other = self.engine()
                other.drive(submission.id)
            return result

        self.fake.set_cell(main, "plannedQuantity", 10)
        with patch.object(self.table, "approval_states", side_effect=slow_read):
            stale.step(submission.id)

        submission.refresh_from_db()
        approval.refresh_from_db()
        # 无论另一台执行是 stopped 还是 completed，都不能被旧执行覆盖成 uncertain
        self.assertNotEqual(submission.status, "uncertain", submission.error)
        self.assertEqual(approval.status, "launched")

    def test_stale_engine_after_other_completed_leaves_completed_intact(self):
        submission = self.submit(self.plans("P1"))
        stale = self.engine()
        real_sync = run.sync_replenishment_plan
        raced = []

        def slow_sync(plan_id, actor_email, gateway=None):
            if not raced:
                raced.append(True)
                self.clock += timedelta(minutes=11)
                other = self.engine()
                other.drive(submission.id)
                (approval,) = self.approvals(submission)
                self.fake.click(self.records(approval)[0])
                other.drive(submission.id)
                raise InventoryApiError("写表超时", code="service_unavailable", status=503)
            return real_sync(plan_id, actor_email, gateway=gateway)

        with patch.object(run, "sync_replenishment_plan", side_effect=slow_sync):
            stale.step(submission.id)

        submission.refresh_from_db()
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)),
                         ("completed", "sent", 1), submission.error)

    def test_stale_engine_guard_prevents_group_send(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.fake.click(main)
        stale = self.engine()
        stale.step(submission.id)  # launched
        stale.step(submission.id)  # followers if any or group
        # 再次准备发群前模拟租约被抢走
        submission.refresh_from_db()
        if submission.group_status != "sent":
            real_preview = run.build_group_preview

            def steal_during_preview(*args, **kwargs):
                ReplenishmentSubmission.objects.filter(id=submission.id).update(lease_owner="other-owner")
                return real_preview(*args, **kwargs)

            with patch.object(run, "build_group_preview", side_effect=steal_during_preview):
                stale.step(submission.id)
            self.assertEqual(len(self.group.sends), 0)
            self.assertEqual(ReplenishmentGroupDelivery.objects.count(), 0)


class B8CooldownTests(Case):
    def unclear_group(self):
        submission, approval, _plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        with patch.object(self.group, "send", side_effect=InventoryApiError("超时", status=503)):
            submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("uncertain", "uncertain"))
        return submission, approval

    def test_group_missing_within_one_minute_waits_then_allows(self):
        submission, _approval = self.unclear_group()
        self.clock += timedelta(seconds=30)
        early = self.said("group_missing")
        self.assertIsNone(early["followup"])
        self.assertIn("再等一分钟", early["text"])
        self.assertEqual(len(self.group.sends), 0)

        self.clock += timedelta(seconds=31)
        ready = self.said("group_missing")
        self.assertEqual(ready["followup"]["step"], "resend_group")
        self.act(ready["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_second_unclear_send_gets_fresh_cooldown(self):
        submission, _approval = self.unclear_group()
        self.clock += timedelta(seconds=61)
        self.act(self.said("group_missing")["followup"])
        with patch.object(self.group, "send", side_effect=InventoryApiError("超时", status=503)):
            submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("uncertain", "uncertain"))
        self.clock += timedelta(seconds=30)
        early = self.said("group_missing")
        self.assertIsNone(early["followup"])
        self.assertIn("再等一分钟", early["text"])
        self.clock += timedelta(seconds=31)
        self.assertEqual(self.said("group_missing")["followup"]["step"], "resend_group")

    def test_group_sent_works_immediately_during_cooldown(self):
        submission, _approval = self.unclear_group()
        answered = self.said("group_sent")
        self.assertIsNone(answered["followup"])
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("completed", "sent"))


class B14ReminderTests(Case):
    def test_reminder_present_on_all_not_launched_prompts(self):
        self.assertIn(REMIND_RE, run.question("备货3021"))
        self.assertIn("我发起的", run.question("备货3021"))

        submission, approval, plans = self.waiting("P1", "P2")
        self.cancel(plans[1])
        submission = self.drive(submission)
        self.assertIn(REMIND_RE, submission.error)
        rebuild = self.said("not_launched")["followup"]
        self.assertIn(REMIND_RE, "\n".join(self.preview(rebuild)))

        # 直接重走叫人点（计划没变）
        s2, _a2, _p2 = self.waiting("P3")
        self.clock += timedelta(minutes=31)
        self.drive(s2)
        reclick = self.said("not_launched")
        self.assertIn(REMIND_RE, reclick["text"])

        # relaunch 预览
        s3 = self.submit(self.plans("P4"), system_launch=True,
                         bound_user_id="user-胡博", confirmer_user_id="user-胡博",
                         operator_user_id=lambda name: "user-胡博")
        self.fake.flow_fills = False
        self.drive(s3)
        self.clock += timedelta(minutes=3)
        self.drive(s3)
        relaunch = self.said("not_launched")["followup"]
        self.assertIn(REMIND_RE, "\n".join(self.preview(relaunch)))


class B15MarkFailureTests(Case):
    def test_mark_error_not_written_does_not_ask_launched(self):
        submission = self.submit(self.plans("P1"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("images"):
            engine.step(submission.id)
        self.fake.fail("aitable record update", "error")
        submission = self.drive(submission)
        (approval,) = self.approvals(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertFalse(approval.progress.get("askedClick"))
        self.assertNotIn("已经发起了", submission.error)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        self.assertEqual(self.fake.cell(self.records(approval)[0], "approvalStatus"), "待发起：点这一行")

    def test_mark_lost_actually_written_proceeds_cleanly(self):
        submission = self.submit(self.plans("P1"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("images"):
            engine.step(submission.id)
        self.fake.fail("aitable record update", "lost")
        submission = self.drive(submission)
        (approval,) = self.approvals(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)
        self.assertTrue(approval.progress.get("marked"))
        self.assertEqual(self.fake.cell(self.records(approval)[0], "approvalStatus"), "待发起：点这一行")

    def test_mark_error_and_reread_failed_does_not_ask_launched(self):
        submission = self.submit(self.plans("P1"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("images"):
            engine.step(submission.id)
        self.fake.fail("aitable record update", "error")
        real = self.table.approval_state
        calls = [0]

        def flaky(record_id):
            calls[0] += 1
            if calls[0] >= 2:
                raise InventoryApiError("钉钉断了", code="service_unavailable", status=503)
            return real(record_id)

        with patch.object(self.table, "approval_state", side_effect=flaky):
            submission = self.drive(submission)
        (approval,) = self.approvals(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertFalse(approval.progress.get("askedClick"))
        self.assertNotIn("已经发起了", submission.error)
        self.said("continue")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click", submission.error)

    def test_unmarked_row_gets_filled_on_not_launched(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.fake.set_cell(main, "approvalStatus", "")
        run._save(approval, status="uncertain", progress={"askedClick": True, "images": True, "marked": False})
        run._save(submission, status="uncertain")
        answered = self.said("not_launched")
        self.assertIn("备货流程发起", answered["text"])
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "待发起：点这一行")
        approval.refresh_from_db()
        self.assertTrue(approval.progress.get("marked"))


class B16WordingAndRacesTests(Case):
    def test_cancel_while_sending_group_does_not_claim_unsent(self):
        submission, approval, plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        self.cancel(*plans)
        run._save(submission, status="running", group_status="")
        run._save(approval, approval_status="已撤销")
        ReplenishmentGroupDelivery.objects.filter(idempotency_key=run.group_key(submission)).update(status="sending")
        result = review._give_up(approval, "cancel_plans")
        self.assertIn("正在发或已经发出", result["text"])
        self.assertNotIn("群消息没发", result["text"])
        submission.refresh_from_db()
        self.assertNotEqual(submission.status, "cancelled")

    def test_two_factories_wrong_one_does_not_mention_other_even_on_tick(self):
        plans = self.plans("P1") + self.plans("P2", requires_inspection=False, supplier="供应商乙")
        submission = self.drive(self.submit(plans))
        first, second = self.approvals(submission)
        first_rec, second_rec = self.records(first)[0], self.records(second)[0]
        self.fake.set_cell(first_rec, "plannedQuantity", 10)
        self.fake.click(first_rec)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        self.assertIn("备货3021", submission.error)
        self.assertNotIn("备货3022", submission.error)
        self.assertNotIn("回复前不要点按钮", submission.error)
        second.refresh_from_db()
        self.assertEqual(second.status, "waiting_click")
        self.tick(1)
        second.refresh_from_db()
        self.assertEqual(second.status, "waiting_click")
        self.assertFalse(self.fake.cell(second_rec, "approvalUrl"))

    def test_not_launched_all_cancelled_and_link_just_arrives(self):
        submission, approval, plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.cancel(*plans)
        self.tick()
        real_state = self.table.approval_state
        reads = [0]

        def link_on_second_read(record_id):
            reads[0] += 1
            if reads[0] == 2:
                self.fake.click(record_id)
            return real_state(record_id)

        with patch.object(self.table, "approval_state", side_effect=link_on_second_read):
            answered = self.said("not_launched")
        self.assertIn("刚刚出现了", answered["text"])
        self.assertIn("先在钉钉撤销", answered["text"])
        self.assertNotIn("没有发起", answered["text"])
        approval.refresh_from_db()
        self.assertEqual(approval.status, "launched")


class Round21RegressionTests(Case):
    def two_factories_a_wrong(self):
        plans_a = self.plans("P1")
        plans_b = self.plans("P2", requires_inspection=False, supplier="供应商乙")
        submission = self.drive(self.submit(plans_a + plans_b))
        first, second = self.approvals(submission)
        first_rec, second_rec = self.records(first)[0], self.records(second)[0]
        self.fake.set_cell(first_rec, "plannedQuantity", 10)
        self.fake.click(first_rec)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped", submission.error)
        return submission, first, second, first_rec, second_rec

    def test_two_factories_4c_resubmit_a_reopens_b_and_finishes_both(self):
        submission, first, second, first_rec, second_rec = self.two_factories_a_wrong()
        self.answer(first, "已撤销")
        self.fake.set_cell(first_rec, "plannedQuantity", 3)
        text = self.act(self.said("resubmit", "备货3021")["followup"])
        self.assertIn("备货3022", text)
        self.assertIn("继续正常等待发起审批", text)

        submission.refresh_from_db()
        self.assertEqual(submission.status, "running")
        self.assertEqual(submission.error, "")
        self.assertNotIn("waitingSince", submission.detail)

        # S2（重提的工厂 A）走完
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "waiting_click", again.error)
        self.fake.click(first_rec)
        again = self.drive(again)
        self.assertEqual(again.status, "completed", again.error)

        # 用户点工厂 B，tick 识别并自动发群完成 S1
        self.fake.click(second_rec)
        self.tick(1)
        submission.refresh_from_db()
        self.assertEqual((submission.status, submission.group_status), ("completed", "sent"), submission.error)
        self.assertEqual(len(self.group.sends), 2)
        second.refresh_from_db()
        self.assertEqual(second.status, "launched")

    def test_two_factories_cancel_a_reopens_b(self):
        submission, first, second, _first_rec, second_rec = self.two_factories_a_wrong()
        self.answer(first, "已撤销")
        self.act(self.said("cancel_plans", "备货3021")["followup"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, "running")
        self.assertEqual(submission.error, "")
        self.fake.click(second_rec)
        self.tick(1)
        submission.refresh_from_db()
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)),
                         ("completed", "sent", 1), submission.error)

    def test_b13_3d_stale_engine_does_not_overwrite_hold_mark(self):
        submission = self.submit(self.plans("P1"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("marked"):
            engine.step(submission.id)
        (approval,) = self.approvals(submission)
        main = self.records(approval)[0]
        self.fake.set_cell(main, "approvalStatus", run.HOLD_MARK)
        real_read = self.table.approval_states
        stolen = []

        def steal_after_read(record_ids):
            result = real_read(record_ids)
            if not stolen:
                stolen.append(True)
                ReplenishmentSubmission.objects.filter(id=submission.id).update(lease_owner="other-owner")
            return result

        with patch.object(self.table, "approval_states", side_effect=steal_after_read):
            engine.step(submission.id)

        self.assertEqual(self.fake.cell(main, "approvalStatus"), run.HOLD_MARK)

    def test_b13_3f_stale_engine_mark_many_and_strays_check_lease(self):
        # mark_many 路径
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        while not self.approvals(submission)[0].progress.get("images"):
            engine.step(submission.id)
        (approval,) = self.approvals(submission)
        second = self.records(approval)[1]
        real_verify = engine._verify

        def steal_in_verify(*args, **kwargs):
            result = real_verify(*args, **kwargs)
            ReplenishmentSubmission.objects.filter(id=submission.id).update(lease_owner="other-owner")
            return result

        with patch.object(engine, "_verify", side_effect=steal_in_verify):
            engine.step(submission.id)
        self.assertFalse(self.fake.cell(second, "approvalStatus"))

        # _strays 路径
        s2, a2, _p2 = self.waiting("P3", "P4")
        second2 = self.records(a2)[1]
        self.fake.set_cell(second2, "approvalStatus", "已撤销")
        self.fake.set_cell(second2, "approvalUrl", {"text": "审批单", "link": "https://example.invalid/wrong"})
        stale = self.engine()
        real_states = self.table.approval_states
        stolen = []

        def steal_in_strays(record_ids):
            result = real_states(record_ids)
            if not stolen:
                stolen.append(True)
                ReplenishmentSubmission.objects.filter(id=s2.id).update(lease_owner="other-owner")
            return result

        with patch.object(self.table, "approval_states", side_effect=steal_in_strays):
            stale.step(s2.id)
        self.assertEqual(self.fake.cell(second2, "approvalStatus"), "已撤销")

    def test_b13_3e_look_for_links_stale_object_does_not_pollute_after_not_launched(self):
        submission, approval, _plans = self.waiting("P1")
        main = self.records(approval)[0]
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")

        # 1) 无链接、读到 quantity=10 后，用户先回了“没有发起”切回 waiting_click
        self.fake.set_cell(main, "plannedQuantity", 10)
        real_states = self.table.approval_states
        raced = []

        def race_not_launched(record_ids):
            result = real_states(record_ids)
            if not raced:
                raced.append(True)
                ReplenishmentApproval.objects.filter(id=approval.id).update(
                    status="waiting_click", progress={"askedClick": True, "images": True, "marked": True})
                ReplenishmentSubmission.objects.filter(id=submission.id).update(status="waiting_click", error="")
            return result

        watcher = self.engine()
        with patch.object(self.table, "approval_states", side_effect=race_not_launched):
            watcher.look_for_links(submission.id)

        approval.refresh_from_db()
        self.assertEqual(approval.status, "waiting_click")
        self.assertNotIn("sawOtherQuantity", approval.progress)

        # 2) 读到链接后，审批已被改成 waiting_click/voided，look_for_links 不覆盖
        ReplenishmentApproval.objects.filter(id=approval.id).update(
            status="uncertain", progress={"askedClick": True, "images": True, "marked": True})
        ReplenishmentSubmission.objects.filter(id=submission.id).update(status="uncertain", error="")
        self.fake.click(main)
        raced.clear()

        def race_voided(record_ids):
            result = real_states(record_ids)
            if not raced:
                raced.append(True)
                ReplenishmentApproval.objects.filter(id=approval.id).update(status="voided")
            return result

        with patch.object(self.table, "approval_states", side_effect=race_voided):
            watcher.look_for_links(submission.id)

        approval.refresh_from_db()
        self.assertEqual(approval.status, "voided")

    def test_table_number_handles_invalid_and_non_finite_values(self):
        from inventory import replenishment_table as table_module

        for bad in ("abc", "NaN", "inf", "-inf", ""):
            self.assertIsNone(table_module._number(bad), bad)
        self.assertEqual(table_module._number("53"), 53)
        self.assertEqual(table_module._number("53.5"), 53.5)

    def test_record_group_missing_settles_if_already_delivered_in_lock(self):
        submission, approval, _plans = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        delivery = ReplenishmentGroupDelivery.objects.get(id=submission.group_delivery_id)
        self.assertEqual(delivery.status, "delivered")
        run._save(submission, status="uncertain", group_status="uncertain")
        run.record_group_missing(submission.id)
        submission.refresh_from_db()
        self.assertEqual(submission.group_status, "sent")
        self.assertEqual(submission.status, "running")
        self.assertEqual(int(submission.detail.get("groupGeneration", 0)), 0)

    def test_cancel_plans_hint_when_resubmit_stuck_before_snapshot(self):
        plans = self.plans("P1", planned_quantity=53)
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)
        main = self.records(approval)[0]
        self.fake.set_cell(main, "plannedQuantity", 60)
        self.fake.click(main)
        self.drive(submission)
        self.answer(approval, "已撤销")
        self.act(self.said("resubmit", "备货3021")["followup"])
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)
        self.assertEqual(again.status, "stopped")
        answered = self.said("cancel_plans", "备货3021")
        self.assertIn("如需换数量，请先在备货计划页取消计划，本次重新提交会自动收掉", answered["text"])

