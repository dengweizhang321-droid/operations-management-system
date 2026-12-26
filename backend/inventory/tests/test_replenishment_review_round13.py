"""反审第 13 轮：点错行、点之前和之后改数、旧图、部分发过群、旧计划、重复指令。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from inventory import replenishment_reply as reply
from inventory import replenishment_run as run
from inventory.dingtalk_group_message import (
    APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, _deliver_preview, build_group_preview)
from inventory.dingtalk_sync import sync_replenishment_plan
from inventory.errors import InventoryApiError
from inventory.models import ReplenishmentApprovalItem, ReplenishmentPlanItem, ReplenishmentSubmission
from inventory.tests.test_replenishment_run import ACTOR, ME, RunCase


HOLD = "先不要点，数据有变化"


class Case(RunCase):
    def waiting(self, *codes):
        submission = self.drive(self.submit(self.plans(*codes)))
        (approval,) = self.approvals(submission)
        self.assertEqual(submission.status, "waiting_click")
        return submission, approval

    def again(self, submission):
        submission.refresh_from_db()
        if submission.status == "uncertain":  # 叫过人点的：先答“没有发起”
            reply.reply("not_launched", ACTOR, engine=self.engine())
        else:
            run.resume(submission.id, ACTOR)
        return self.drive(submission)

    def change(self, record_id, quantity):
        plan = ReplenishmentPlanItem.objects.get(dingtalk_record_id=record_id)
        plan.planned_quantity = quantity
        plan.save()
        sync_replenishment_plan(plan.id, ACTOR, gateway=self.gateway)


class WrongRowTests(Case):
    def test_a_click_on_another_row_stops_and_the_main_row_is_not_offered(self):
        submission, approval = self.waiting("P1", "P2", "P3")
        main, second, _third = self.records(approval)
        self.fake.click(second)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("uncertain", 0))
        self.assertIn("备货3022", submission.error)
        self.assertIn("可能点错了行", submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)

        # 撤销了点错的那张：清掉那一行，重新让点主行。
        self.fake.set_cell(second, "approvalStatus", "已撤销")
        submission = self.again(submission)
        self.assertEqual(submission.status, "waiting_click")
        self.assertEqual(self.fake.cell(second, "approvalStatus"), "随 备货3021 一起提交，不用点")
        self.assertFalse(self.fake.cell(second, "approvalUrl"))
        self.assertTrue(self.fake.cell(main, "approvalStatus").startswith("待发起"))
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_both_rows_clicked_is_never_reported_as_done(self):
        submission, approval = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.fake.click(second)
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("stopped", 0))
        self.assertEqual(self.again(submission).status, "stopped")

    def test_text_someone_wrote_on_another_row_also_holds_before_the_launch(self):
        submission, approval = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.fake.set_cell(second, "approvalStatus", "别人写的")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)

    def test_the_system_does_not_launch_over_a_clicked_row(self):
        submission = self.submit(self.plans("P1", "P2"), system_launch=True, bound_user_id=ME,
                                 confirmer_user_id=ME, operator_user_id=lambda name: ME)
        engine = self.engine()
        while not (approvals := self.approvals(submission))[0].progress.get("marked"):
            engine.step(submission.id)
        self.fake.click(self.records(approvals[0])[1])
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.flow_calls())), ("stopped", 0))


class ChangedDataTests(Case):
    def check(self, change, expected):
        submission, approval = self.waiting("P1", "P2")
        main, second = self.records(approval)
        change(second)
        self.fake.click(main)
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)), ("stopped", "", 0))
        for text in ("审批已发起", "群消息还没发", *expected):
            self.assertIn(text, submission.error)
        return submission

    def test_quantity_edited_only_in_the_sheet(self):
        self.check(lambda record: self.fake.set_cell(record, "plannedQuantity", 999), ("备货3022",))

    def test_quantity_edited_in_the_system_and_synced_then_put_back(self):
        record = []
        submission = self.check(
            lambda second: (record.append(second), self.change(second, 999)), ("备货3022 的数量后来改过（3 → 999）",))
        self.change(record[0], 3)
        submission = self.again(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))

    def test_plan_cancelled_while_waiting(self):
        def cancel(record):
            ReplenishmentPlanItem.objects.filter(dingtalk_record_id=record).update(status="cancelled")

        self.check(cancel, ("备货3022 已经取消",))

    def test_a_change_seen_while_waiting_holds_the_row_before_anyone_clicks(self):
        submission, approval = self.waiting("P1", "P2")
        main, second = self.records(approval)
        self.change(second, 999)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertEqual(self.fake.cell(main, "approvalStatus"), HOLD)
        self.redraw(submission)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click")
        self.assertTrue(self.fake.cell(main, "approvalStatus").startswith("待发起"))

    def test_a_failed_check_never_leaves_the_row_asking_to_be_clicked(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        while not (approvals := self.approvals(submission))[0].progress.get("images"):
            engine.step(submission.id)
        main, second = self.records(approvals[0])
        self.fake.set_cell(second, "plannedQuantity", 999)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        self.assertFalse(str(self.fake.cell(main, "approvalStatus") or "").startswith("待发起"))

    def test_the_main_row_is_offered_only_after_every_other_row_is_marked(self):
        _submission, approval = self.waiting("P1", "P2", "P3")
        main = self.records(approval)[0]
        written = [args[args.index("--records") + 1] for args in self.fake.commands if args[1:3] == ["record", "update"]]
        marks = [value for value in written if "一起提交" in value or "待发起" in value]
        self.assertIn(main, marks[-1])
        self.assertIn("待发起", marks[-1])


class RebuildTwiceTests(Case):
    def test_an_old_picture_is_never_taken_for_the_new_one(self):
        plans = self.plans("P1", "P2")
        submission = self.drive(self.submit(plans))
        (first,) = self.approvals(submission)
        main = self.main_record(first)
        before = self.fake.cell(main, "attachments")
        ReplenishmentPlanItem.objects.filter(id=plans[1].id).update(planned_quantity=50)
        self.redraw(submission)
        self.fake.fail("aitable record query")
        submission = self.drive(submission)
        ReplenishmentPlanItem.objects.filter(id=plans[1].id).update(planned_quantity=60)
        run.rebuild(run.approvals_of(submission.id)[0].id, ACTOR, engine=self.engine())
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click")
        self.assertNotEqual(self.fake.cell(main, "attachments"), before)


class PartialGroupTests(Case):
    def send_alone(self, plan):
        preview = build_group_preview([plan.id], APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, gateway=self.group)
        _deliver_preview(preview, ACTOR, self.group)

    def test_only_some_sent_before_stops_for_a_person(self):
        plans = self.plans("P1", "P2", "P3")
        submission = self.drive(self.submit(plans))
        self.send_alone(plans[0])
        self.fake.click(self.records(self.approvals(submission)[0])[0])
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)), ("stopped", "", 1))
        self.assertIn("P1", submission.error)
        self.assertIn("P2、P3 没有发过", submission.error)
        for plan in plans[1:]:
            self.send_alone(plan)
        submission = self.again(submission)
        self.assertEqual((submission.status, submission.group_status, len(self.group.sends)), ("completed", "skipped", 3))


class OldPlanTests(Case):
    def test_a_plan_written_to_the_sheet_before_is_not_taken(self):
        plans = self.plans("OLD1")
        sync_replenishment_plan(plans[0].id, ACTOR, gateway=self.gateway)
        with self.assertRaisesMessage(InventoryApiError, "以前写进过备货表"):
            self.submit(plans)
        self.assertEqual(ReplenishmentSubmission.objects.count(), 0)


class SameAgainTests(Case):
    def test_the_same_goods_again_need_to_be_asked_for(self):
        self.submit(self.plans("P1", "P2"))
        with self.assertRaisesMessage(InventoryApiError, "P1（广东仓）"):
            self.submit(self.plans("P1", planned_quantity=8))
        self.assertEqual(ReplenishmentSubmission.objects.count(), 1)
        self.submit(self.plans("P1"), allow_repeat=True)
        self.assertEqual(ReplenishmentSubmission.objects.count(), 2)

    def test_after_it_went_out_it_is_remembered_for_a_week(self):
        submission, approval = self.waiting("P1")
        self.fake.click(self.records(approval)[0])
        submission = self.drive(submission)
        with self.assertRaisesMessage(InventoryApiError, "已随 备货3021 提交 3 件"):
            self.submit(self.plans("P1"))
        ReplenishmentSubmission.objects.filter(id=submission.id).update(
            created_at=submission.created_at - timedelta(days=8))
        # 上面那次被拒的下单在真流程里不会留下计划；发过审批的那条随它一起变旧。
        sent = ReplenishmentApprovalItem.objects.values("plan_id")
        ReplenishmentPlanItem.objects.exclude(id__in=sent).delete()
        ReplenishmentPlanItem.objects.update(created_at=submission.created_at - timedelta(days=8))
        self.submit(self.plans("P1"))

    def test_cancelled_goods_do_not_count(self):
        plans = self.plans("P1")
        self.submit(plans)
        ReplenishmentPlanItem.objects.filter(id=plans[0].id).update(status="cancelled")
        self.submit(self.plans("P1"))
