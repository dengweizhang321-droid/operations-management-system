"""按步执行：每一步分别造失败、超时、重启。流程最多调用一次，群消息最多发一次。"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import tempfile
from unittest.mock import patch
import uuid

from django.test import TestCase
from django.utils import timezone

from ai_assistant.policy import canonical
from ai_assistant.system_actions import _signed_internal_headers
from sales.auth import Principal
from inventory import replenishment_reply as reply
from inventory import replenishment_run as run
from inventory import replenishment_table as table_module
from inventory.errors import InventoryApiError
from inventory.models import (
    InventoryWriteAuthority,
    PlanEvent,
    ReplenishmentApproval,
    ReplenishmentApprovalItem,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
    ReplenishmentSubmission,
)
from inventory.tests.fake_dingtalk import APPROVAL_CONFIG, FakeTable
from inventory.tests.test_dingtalk_group_message import FakeGroupGateway
from inventory.tests.test_dingtalk_sync import make_plan


ACTOR = "op@example.invalid"
ME = "user-胡博"  # 绑定账号本人，也是测试计划的对应运营


class Killed(BaseException):
    """进程在这一步被杀掉。"""


class RunCase(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="inventory-test-cutover", migration_verify_run_id="inventory-apply-" + "1" * 32,
            activated_at=timezone.now(),
        )
        self.fake = FakeTable()
        self.gateway = self.fake.gateway()
        self.table = table_module.ApprovalTable(self.gateway, APPROVAL_CONFIG, put=self.fake.put)
        self.group = FakeGroupGateway()
        self.clock = timezone.now()
        self.rendered: list[int] = []

    def renderer(self, document, **options):
        self.rendered.append(1)
        return b"png", {}

    def plans(self, *codes, **values):
        result = []
        for code in codes:
            plan = make_plan()
            plan.product_code = code
            for name, value in values.items():
                setattr(plan, name, value)
            plan.save()
            result.append(plan)
        return result

    def submit(self, plans, key=None, **options):
        return run.create_submission(
            key or f"draft-{uuid.uuid4()}", ACTOR, [plan.id for plan in plans],
            confirmer_name="胡博", **options)

    def engine(self):
        return run.Engine(table=self.table, group=self.group, renderer=self.renderer, now=lambda: self.clock)

    def drive(self, submission):
        """一直走到需要等或停下为止。"""
        self.engine().drive(submission.id)
        submission.refresh_from_db()
        return submission

    def approvals(self, submission):
        return list(ReplenishmentApproval.objects.filter(submission_id=submission.id).order_by("sequence", "id"))

    def main_record(self, approval):
        return ReplenishmentPlanItem.objects.get(id=approval.main_plan_id).dingtalk_record_id

    def flow_calls(self):
        return [args for args in self.fake.commands if args[1:3] == ["workflow", "run"]]

    def redraw(self, submission):
        """等点按钮时数变了：先回“没有发起”，再确认重新出图。"""
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain", submission.error)
        followup = reply.reply("not_launched", ACTOR, engine=self.engine())["followup"]
        self.assertEqual(followup["step"], "rebuild")
        reply.followup_run(followup["step"], followup["approvalId"], ACTOR, engine=self.engine())

    def records(self, approval):
        items = ReplenishmentApprovalItem.objects.filter(approval_id=approval.id).order_by("position")
        return [item.record_id for item in items]


class CreateTests(RunCase):
    def test_same_draft_twice_gives_the_same_submission(self):
        plans = self.plans("P1", "P2")
        first = self.submit(plans, key="draft-1")
        self.assertEqual(self.submit(plans, key="draft-1").id, first.id)
        self.assertEqual(ReplenishmentSubmission.objects.count(), 1)
        (approval,) = self.approvals(first)
        self.assertEqual((approval.status, approval.mode, approval.sequence), ("preparing", "click", 1))
        self.assertEqual(PlanEvent.objects.filter(action="submitted").count(), 2)

    def test_a_plan_already_in_a_live_approval_or_a_draft_is_refused(self):
        plans = self.plans("P1")
        self.submit(plans)
        with self.assertRaisesMessage(InventoryApiError, "已经随别的审批提交"):
            self.submit(plans)
        with self.assertRaisesMessage(InventoryApiError, "只能提交已确认"):
            self.submit(self.plans("P2", status="draft"))
        self.assertEqual(ReplenishmentSubmission.objects.count(), 1)

    def test_different_suppliers_merge_and_different_inspection_splits(self):
        merged = self.submit(self.plans("P1", "P2") + self.plans("P3", supplier="供应商乙"))
        self.assertEqual([approval.sequence for approval in self.approvals(merged)], [1])
        split = self.submit(self.plans("P4") + self.plans("P5", requires_inspection=False, supplier="供应商乙"))
        self.assertEqual([approval.sequence for approval in self.approvals(split)], [1, 2])


class ClickTests(RunCase):
    def test_everything_is_prepared_then_it_waits_and_finishes_after_the_click(self):
        submission = self.drive(self.submit(self.plans("P1", "P2", "P3")))
        (approval,) = self.approvals(submission)
        self.assertEqual((submission.status, approval.status), ("waiting_click", "waiting_click"))
        main, second, third = self.records(approval)
        self.assertEqual(main, "rec3021")
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "待发起：点这一行（共 3 个货品）")
        self.assertEqual(self.fake.cell(second, "approvalStatus"), "随 备货3021 一起提交，不用点")
        self.assertTrue(self.fake.cell(main, "notes").startswith("本单共 3 个货品，合计 9 件"))
        self.assertEqual(self.fake.cell(main, "attachments")[0]["fileToken"], "file1")
        self.assertEqual((len(self.group.sends), len(self.flow_calls())), (0, 0))

        self.fake.click(main)
        submission = self.drive(submission)
        approval.refresh_from_db()
        self.assertEqual((submission.status, submission.group_status, approval.status),
                         ("completed", "sent", "launched"))
        self.assertEqual(self.fake.cell(third, "approvalStatus"), "已随 备货3021 一起提交")
        self.assertEqual(self.fake.cell(third, "approvalUrl")["link"], f"https://example.invalid/{main}")
        self.assertEqual(len(self.group.sends), 1)
        self.assertIn("审批：备货3021（3 个货品），审批中，通过后再下单", self.group.sends[0]["message"])
        self.drive(submission)
        self.assertEqual(len(self.group.sends), 1)
        self.assertEqual(self.flow_calls(), [])

    def test_a_single_item_has_no_picture_and_no_sentence(self):
        submission = self.drive(self.submit(self.plans("P1")))
        (approval,) = self.approvals(submission)
        main = self.main_record(approval)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "待发起：点这一行")
        self.assertIsNone(self.fake.cell(main, "attachments"))
        self.assertNotIn("本单共", self.fake.cell(main, "notes"))
        self.assertEqual(self.rendered, [])

    def test_the_group_waits_for_every_approval_and_is_sent_once(self):
        submission = self.drive(self.submit(
            self.plans("P1", "P2") + self.plans("P3", requires_inspection=False, supplier="供应商乙")))
        first, second = self.approvals(submission)
        self.fake.click(self.main_record(first))
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("waiting_click", 0))
        self.fake.click(self.main_record(second))
        submission = self.drive(submission)
        self.assertEqual((submission.status, len(self.group.sends)), ("completed", 1))
        self.assertIn("审批：备货3021（2 个货品）、备货3023（1 个货品），审批中", self.group.sends[0]["message"])

    def test_nobody_clicking_for_half_an_hour_stops_and_can_be_resumed(self):
        submission = self.drive(self.submit(self.plans("P1", "P2")))
        self.clock += timedelta(minutes=31)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertIn("备货3021 没看到审批链接", submission.error)
        with self.assertRaisesMessage(InventoryApiError, "要先核对"):
            run.resume(submission.id, ACTOR)
        reply.reply("not_launched", ACTOR, engine=self.engine())
        submission = self.drive(submission)
        self.assertEqual(submission.status, "waiting_click")
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        self.assertEqual(self.drive(submission).status, "completed")


class FailureTests(RunCase):
    def test_one_row_that_cannot_be_written_stops_everything_and_resume_adds_no_rows(self):
        plans = self.plans("P1", "P2", "P3")
        submission = self.submit(plans)
        engine = self.engine()
        engine.step(submission.id)  # 第一行写好
        self.fake.fail("aitable record create")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        self.assertIn("P2", submission.error)
        self.assertEqual((len(self.fake.records), len(self.group.sends), self.rendered), (1, 0, []))
        run.resume(submission.id, ACTOR)
        self.assertEqual(self.drive(submission).status, "waiting_click")
        self.assertEqual(len(self.fake.records), 3)

    def test_a_row_created_but_unanswered_is_found_not_created_again(self):
        submission = self.submit(self.plans("P1", "P2"))
        self.fake.fail("aitable record create", "lost")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        run.resume(submission.id, ACTOR)
        self.assertEqual(self.drive(submission).status, "waiting_click")
        self.assertEqual(len(self.fake.records), 2)

    def test_picture_and_mark_failures_stop_and_resume_without_repeating(self):
        for prefix, how in (("put", "error"), ("aitable attachment upload", "error"),
                            ("aitable record update", "lost")):
            with self.subTest(step=prefix, how=how):
                submission = self.submit(self.plans("P1", "P2"), allow_repeat=True)
                engine = self.engine()
                for _ in range(20):
                    approval = self.approvals(submission)[0]
                    if approval.snapshot:
                        break
                    engine.step(submission.id)
                self.fake.fail(prefix, how)
                submission = self.drive(submission)
                self.assertEqual(submission.status, "stopped", prefix)
                run.resume(submission.id, ACTOR)
                submission = self.drive(submission)
                self.assertEqual(submission.status, "waiting_click", prefix)
                main = self.main_record(self.approvals(submission)[0])
                self.assertEqual(len(self.fake.cell(main, "attachments")), 1)
        self.assertEqual(self.group.sends, [])

    def test_a_row_changed_before_asking_for_the_click_stops_it(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        for _ in range(20):
            if self.approvals(submission)[0].progress.get("marked"):
                break
            engine.step(submission.id)
        self.fake.set_cell(self.records(self.approvals(submission)[0])[1], "plannedQuantity", 99)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")  # 主行已经写了“待发起”，先问点了没有
        self.assertIn("图已不对", submission.error)
        self.assertIn("P2 的数改回 3", submission.error)
        self.assertEqual(self.group.sends, [])

    def test_a_row_someone_already_launched_is_not_overwritten(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        for _ in range(20):
            if self.approvals(submission)[0].snapshot:
                break
            engine.step(submission.id)
        second = self.records(self.approvals(submission)[0])[1]
        self.fake.set_cell(second, "approvalStatus", "审批中")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        self.assertEqual(self.fake.cell(second, "approvalStatus"), "审批中")

    def test_a_main_row_clicked_before_we_asked_stops_until_someone_checks(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        for _ in range(20):
            if self.approvals(submission)[0].snapshot:
                break
            engine.step(submission.id)
        approval = self.approvals(submission)[0]
        main = self.main_record(approval)
        self.fake.click(main)
        submission = self.drive(submission)
        approval.refresh_from_db()
        self.assertEqual((submission.status, approval.status), ("uncertain", "uncertain"))
        self.assertIn("备货3021 这一行已经有审批单", submission.error)
        self.assertEqual(self.fake.cell(main, "approvalStatus"), "审批中")
        self.assertEqual(self.group.sends, [])
        self.assertEqual(run.declare_launched(approval.id, ACTOR, engine=self.engine()), "launched")
        self.assertEqual(self.drive(submission).status, "completed")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (0, 1))

    def test_a_status_someone_else_wrote_before_we_asked_stops(self):
        submission = self.submit(self.plans("P1", "P2"))
        engine = self.engine()
        for _ in range(20):
            if self.approvals(submission)[0].progress.get("marked"):
                break
            engine.step(submission.id)
        main = self.main_record(self.approvals(submission)[0])
        self.fake.set_cell(main, "approvalStatus", "别人写的")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertIn("别人写的", submission.error)

    def test_followers_that_cannot_be_marked_do_not_hold_up_the_group(self):
        submission = self.drive(self.submit(self.plans("P1", "P2"), allow_repeat=True))
        approval = self.approvals(submission)[0]
        self.fake.click(self.main_record(approval))
        self.fake.set_cell(self.records(approval)[1], "approvalStatus", "别人写的")
        submission = self.drive(submission)
        approval.refresh_from_db()
        self.assertEqual((submission.status, approval.progress["unmarked"]), ("completed", ["P2"]))
        self.assertEqual(len(self.group.sends), 1)

    def test_group_preflight_failure_can_be_retried_but_an_unknown_send_cannot(self):
        def clicked():
            submission = self.drive(self.submit(self.plans("P1"), allow_repeat=True))
            self.fake.click(self.main_record(self.approvals(submission)[0]))
            return submission

        submission = clicked()
        working = self.group.preflight
        self.group.preflight = lambda *args: (_ for _ in ()).throw(
            InventoryApiError("找不到群", code="conflict", status=409))
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("stopped", "failed"))
        self.group.preflight = working
        run.resume(submission.id, ACTOR)
        self.assertEqual((self.drive(submission).status, len(self.group.sends)), ("completed", 1))

        submission = clicked()
        self.group.fail_send = True
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("uncertain", "uncertain"))
        self.group.fail_send = False
        with self.assertRaises(InventoryApiError):
            run.resume(submission.id, ACTOR)
        self.drive(submission)
        self.assertEqual(len(self.group.sends), 2)

    def test_plans_already_sent_with_the_single_command_are_not_sent_again(self):
        plans = self.plans("P1")
        ReplenishmentGroupDelivery.objects.create(
            idempotency_key="a" * 64, plan_ids=[plans[0].id], target_group_name="群", robot_name="机器人",
            message_sha256="b" * 64, message_text="x", status="delivered", claimed_by=ACTOR)
        submission = self.drive(self.submit(plans))
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        submission = self.drive(submission)
        self.assertEqual((submission.status, submission.group_status), ("completed", "skipped"))
        self.assertEqual(self.group.sends, [])

    def test_only_one_runner_works_on_a_submission(self):
        submission = self.submit(self.plans("P1"))
        ReplenishmentSubmission.objects.filter(id=submission.id).update(
            lease_owner="someone", lease_until=self.clock + timedelta(minutes=5))
        self.drive(submission)
        self.assertEqual(self.fake.commands, [])
        self.clock += timedelta(minutes=6)  # 对方停了太久，接手
        self.assertEqual(self.drive(submission).status, "waiting_click")


class RebuildTests(RunCase):
    """改过数要重新出图：旧的那次作废留底，图换成新的，流程仍然只会有一次。"""

    def test_after_a_change_the_picture_is_replaced_and_the_old_one_is_kept_on_record(self):
        plans = self.plans("P1", "P2")
        submission = self.drive(self.submit(plans))
        (old,) = self.approvals(submission)
        main = self.main_record(old)
        first_file = self.fake.cell(main, "attachments")[0]["fileToken"]
        ReplenishmentPlanItem.objects.filter(id=plans[1].id).update(planned_quantity=9)
        self.redraw(submission)
        submission = self.drive(submission)
        old.refresh_from_db()
        (new,) = run.approvals_of(submission.id)
        self.assertEqual((old.status, new.replaces_id, new.status), ("voided", old.id, "waiting_click"))
        (attached,) = self.fake.cell(main, "attachments")
        self.assertNotEqual(attached["fileToken"], first_file)
        self.assertTrue(self.fake.cell(main, "notes").startswith("本单共 2 个货品，合计 12 件"))
        self.assertEqual(len(self.fake.records), 2)

    def test_an_approval_that_may_already_exist_cannot_be_rebuilt(self):
        submission = self.drive(self.submit(self.plans("P1", "P2")))
        (approval,) = self.approvals(submission)
        self.fake.click(self.main_record(approval))
        with self.assertRaisesMessage(InventoryApiError, "已经有审批单"):
            run.rebuild(approval.id, ACTOR, engine=self.engine())
        submission = self.drive(submission)
        with self.assertRaises(InventoryApiError):
            run.rebuild(approval.id, ACTOR, engine=self.engine())


class SystemLaunchTests(RunCase):
    def launchable(self, **options):
        values = {"system_launch": True, "bound_user_id": ME, "confirmer_user_id": ME, **options}
        return self.submit(self.plans("P1", "P2"), operator_user_id=lambda name: f"user-{name}", **values)

    def test_system_launch_needs_the_switch_the_bound_operator_and_their_own_confirmation(self):
        self.assertEqual(self.approvals(self.launchable(allow_repeat=True, ))[0].mode, "system")
        for options in ({"system_launch": False}, {"bound_user_id": "user-别人"},
                        {"confirmer_user_id": "user-别人"}, {"confirmer_user_id": ""}):
            with self.subTest(options=options):
                self.assertEqual(self.approvals(self.launchable(allow_repeat=True, **options))[0].mode, "click")

    def test_the_flow_runs_once_and_the_group_follows_the_link(self):
        submission = self.drive(self.launchable())
        (approval,) = self.approvals(submission)
        self.assertEqual((submission.status, approval.status, approval.execution_id),
                         ("completed", "launched", "exec-1"))
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 1))

    def test_no_answer_and_no_link_becomes_uncertain_and_is_never_rerun(self):
        self.fake.flow_fills = False
        self.fake.fail("aitable workflow run", "lost")
        submission = self.drive(self.launchable())
        self.assertEqual(self.approvals(submission)[0].status, "launching")
        self.clock += timedelta(minutes=3)
        submission = self.drive(submission)
        self.assertEqual((submission.status, self.approvals(submission)[0].status), ("uncertain", "uncertain"))
        with self.assertRaises(InventoryApiError):
            run.resume(submission.id, ACTOR)
        self.clock += timedelta(hours=1)
        self.drive(submission)
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 0))

    def test_no_answer_but_the_link_appears_carries_on(self):
        self.fake.fail("aitable workflow run", "lost")
        submission = self.drive(self.launchable())
        self.assertEqual(submission.status, "completed")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 1))

    def test_killed_during_the_call_never_calls_again(self):
        submission = self.launchable()
        self.fake.flow_fills = False
        original = self.table.run_flow

        def killed(record_id):
            original(record_id)
            raise Killed()

        self.table.run_flow = killed
        with self.assertRaises(Killed):
            self.drive(submission)
        self.table.run_flow = original
        self.clock += timedelta(minutes=11)  # 租约过期后换进程接手
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 0))

    def test_a_clear_refusal_stops_and_falls_back_to_clicking(self):
        self.fake.flow_rejects = True
        submission = self.drive(self.launchable())
        self.assertEqual((submission.status, self.approvals(submission)[0].status), ("stopped", "failed"))
        self.assertEqual(self.group.sends, [])
        run.resume(submission.id, ACTOR)
        submission = self.drive(submission)
        (approval,) = self.approvals(submission)
        self.assertEqual((submission.status, approval.mode), ("waiting_click", "click"))
        self.assertEqual(len(self.flow_calls()), 1)

    def test_a_click_during_system_preparation_is_not_launched_again(self):
        submission = self.launchable()
        engine = self.engine()
        for _ in range(20):
            if self.approvals(submission)[0].progress.get("marked"):
                break
            engine.step(submission.id)
        self.fake.click(self.main_record(self.approvals(submission)[0]))
        submission = self.drive(submission)
        self.assertEqual(submission.status, "uncertain")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (0, 0))

    def test_told_it_was_launched_sends_the_group_only(self):
        self.fake.flow_fills = False
        submission = self.drive(self.launchable())
        self.clock += timedelta(minutes=3)
        submission = self.drive(submission)
        approval = self.approvals(submission)[0]
        self.assertEqual(run.declare_launched(approval.id, ACTOR, engine=self.engine()), "no_link")
        self.assertEqual(self.group.sends, [])
        run.confirm_declared(approval.id, ACTOR)
        submission = self.drive(submission)
        run_followers = self.records(approval)[1]
        self.assertEqual(submission.status, "completed")
        self.assertEqual(self.fake.cell(run_followers, "approvalStatus"), "已随 备货3021 一起提交")
        self.assertIsNone(self.fake.cell(run_followers, "approvalUrl"))
        with self.assertRaises(InventoryApiError):
            run.confirm_declared(approval.id, ACTOR)
        self.drive(submission)
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (1, 1))

    def test_told_it_was_not_launched_needs_a_new_confirmation(self):
        self.fake.flow_fills = False
        submission = self.drive(self.launchable())
        self.clock += timedelta(minutes=3)
        submission = self.drive(submission)
        approval = self.approvals(submission)[0]
        self.assertEqual(run.check_not_launched(approval.id, engine=self.engine()), "no_link")
        self.drive(submission)
        self.assertEqual(len(self.flow_calls()), 1)
        self.fake.flow_fills = True
        run.relaunch(approval.id, ACTOR)
        self.assertEqual(self.drive(submission).status, "completed")
        self.assertEqual((len(self.flow_calls()), len(self.group.sends)), (2, 1))

    def test_the_link_showing_up_late_blocks_a_relaunch(self):
        self.fake.flow_fills = False
        submission = self.drive(self.launchable())
        self.clock += timedelta(minutes=3)
        submission = self.drive(submission)
        approval = self.approvals(submission)[0]
        self.fake.click(self.main_record(approval))
        self.assertEqual(run.check_not_launched(approval.id, engine=self.engine()), "launched")
        with self.assertRaises(InventoryApiError):
            run.relaunch(approval.id, ACTOR)
        self.assertEqual(self.drive(submission).status, "completed")
        self.assertEqual(len(self.flow_calls()), 1)


class SchemaTests(RunCase):
    def test_a_changed_column_stops_before_anything_is_written(self):
        submission = self.submit(self.plans("P1", "P2"))
        self.table = table_module.ApprovalTable(self.gateway, {**APPROVAL_CONFIG, "fields": {
            **APPROVAL_CONFIG["fields"],
            "attachments": {"id": "gone", "name": "批量附图", "type": "attachment"}}}, put=self.fake.put)
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        self.assertIn("批量附图", submission.error)
        self.assertEqual(self.fake.writes(), [])


class TickTests(RunCase):
    """定时进程敲一下走一段；开关关着什么都不做；结果各通知一次。"""

    def tick(self, enabled=True):
        with patch.object(run, "switches", return_value={"enabled": enabled, "systemLaunch": False}):
            return run.tick(engine=self.engine())

    def test_switched_off_nothing_moves(self):
        self.submit(self.plans("P1", "P2"))
        self.assertEqual(self.tick(enabled=False), {"enabled": False, "retryAfter": 60, "notices": []})
        self.assertEqual(self.fake.commands, [])

    def test_ticks_advance_and_report_each_outcome_once(self):
        submission = self.submit(self.plans("P1", "P2"))
        result = self.tick()
        (ready,) = result["notices"]  # 轮到人点时马上说一声
        self.assertEqual((result["retryAfter"], ready["kind"]), (60, "click"))
        run.acknowledge(submission.id, ready["seq"])
        self.assertEqual(self.tick()["notices"], [])
        self.clock += timedelta(minutes=31)
        (notice,) = self.tick()["notices"]
        self.assertEqual((notice["submissionId"], notice["kind"], notice["confirmedBy"]),
                         (submission.id, "uncertain", ACTOR))
        self.assertIn("备货3021 没看到审批链接", notice["text"])
        self.assertEqual(self.tick()["notices"], [notice])  # 没确认收到就一直在
        run.acknowledge(submission.id, notice["seq"])
        self.assertEqual(self.tick()["notices"], [])
        self.fake.click(self.main_record(self.approvals(submission)[0]))  # 链接回来了，自动往下做
        (done,) = self.tick()["notices"]
        self.assertEqual((done["kind"], done["seq"]), ("completed", notice["seq"] + 1))
        self.assertIn("备货3021 的审批已发起，群消息已发", done["text"])

    def test_a_launch_waiting_for_its_link_is_looked_at_again_soon(self):
        self.submit(self.plans("P1"), system_launch=True, bound_user_id=ME, confirmer_user_id=ME,
                    operator_user_id=lambda name: f"user-{name}")
        self.fake.flow_fills = False
        self.assertEqual(self.tick()["retryAfter"], 5)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "s" * 40})
    def test_the_endpoint_takes_a_signed_operator_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"TERUISI_DINGTALK_REPLENISHMENT_SWITCHES_PATH": str(Path(tmp) / "missing.local.json")},
        ):
            url = "/api/inventory/replenishment/submissions"
            response = self.client.post(url, {"action": "tick"}, content_type="application/json")
            self.assertIn(response.status_code, (400, 401, 403))

            def signed(role, payload):
                body = canonical(payload).encode("utf-8")
                headers = _signed_internal_headers("POST", url, "", body, Principal("a@b.c", "a", role, None))
                return self.client.generic("POST", url, body, **{
                    "CONTENT_TYPE" if key == "Content-Type" else "HTTP_" + key.upper().replace("-", "_"): value
                    for key, value in headers.items()
                })

            self.assertEqual(signed("viewer", {"action": "tick"}).status_code, 403)
            response = signed("operator", {"action": "tick"})
            self.assertEqual((response.status_code, response.json()["enabled"]), (200, True))
            self.assertEqual(signed("operator", {"action": "resume"}).status_code, 400)


class StopMessageTests(RunCase):
    def test_stopped_transient_503_appends_resume_hint_without_duplicating(self):
        plans = self.plans("P1", "P2")
        submission = self.submit(plans)
        self.fake.fail("aitable record create")
        submission = self.drive(submission)
        self.assertEqual(submission.status, "stopped")
        hint = "（前面已完成的步骤不会重做，直接回复“继续”即可从断点接着做）"
        self.assertIn(hint, submission.error)
        self.assertIn(hint, submission.detail["notice"]["text"])
        self.assertLessEqual(len(submission.error), 500)

        # Already containing "回复" is NOT duplicated.
        engine = self.engine()
        engine._stop(submission, "请手工清空后回复“继续”")
        submission.refresh_from_db()
        self.assertNotIn(hint, submission.error)
        self.assertEqual(submission.error, "请手工清空后回复“继续”")

        # status="uncertain" does NOT append the stopped hint.
        engine._stop(submission, "流程结果不确定", status="uncertain", ask_others=False)
        submission.refresh_from_db()
        self.assertNotIn(hint, submission.error)
        self.assertEqual(submission.error, "流程结果不确定")

        # 485-char boundary and 600-char error: prefix is truncated first so hint stays intact within 500 chars.
        for length in (485, 600):
            with self.subTest(length=length):
                engine._stop(submission, "错" * length, status="stopped", ask_others=False)
                submission.refresh_from_db()
                self.assertLessEqual(len(submission.error), 500)
                self.assertTrue(submission.error.endswith(hint), submission.error)
                self.assertIn("回复", submission.error)
