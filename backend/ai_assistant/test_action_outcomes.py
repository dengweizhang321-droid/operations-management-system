"""Confirmed actions always end in a truthful state, and stale data needs a person."""
from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import action_drafts, action_outcomes, dingtalk_settings, models as m, pi_full_auto, pi_service, policy, system_actions, tests
from .pi_models import PiOperation, PiSession
from .policy import AiError
from .project_models import AiConfirmedActionDraft


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ActionOutcomeTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("boss@example.invalid", "admin", None)

    def draft(self, action_kind, payload, **extra):
        return action_drafts.create_draft(
            {"actionKind": action_kind, "title": "t", "payload": payload, **extra}, self.admin,
        )["item"]

    def confirm(self, item):
        return action_drafts.confirm_and_execute(
            {"action": "confirm", "id": item["id"], "expectedDigest": item["payloadDigest"]}, self.admin,
        )

    def test_sync_goes_on_after_an_unknown_plan_and_reports_each(self):
        calls = []

        def write(method, base, path, principal, *, payload, **kwargs):
            calls.append(payload["id"])
            if payload["id"] == "p2":
                raise action_outcomes.mark_unknown(AiError("限流", "inventory_dingtalk_sync_failed", 502))
            return {"ok": True}

        with patch.object(system_actions, "_signed_request_json", write):
            result = system_actions.execute_inventory_plan_action(
                {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1", "p2", "p3"]}, self.admin)
        self.assertEqual(calls, ["p1", "p2", "p3"])
        self.assertEqual(result["syncedCount"], 2)
        self.assertEqual([(f["planId"], f["outcome"]) for f in result["failures"]], [("p2", "unknown")])
        self.assertIn("结果不确定 1 条", action_outcomes.result_summary({"result": result}))

    def test_system_switch_is_saved_inside_the_write_gate(self):
        dingtalk_settings.initialize({
            "enabled": True, "profile": "corp:operator", "corpId": "corp", "unifiedAppId": "app",
            "robotCode": "robot", "robotName": "志高助手", "groups": [],
        })
        depths = []
        original = m.AiDingTalkSettings.save

        def save(row, *args, **kwargs):
            depths.append(policy._mutation_depth.get())
            return original(row, *args, **kwargs)

        item = self.draft("system_config_update_draft", {"target": "dingtalk_colleagues", "allowAllColleagues": True})
        with patch.object(m.AiDingTalkSettings, "save", save):
            result = self.confirm(item)
        self.assertEqual(result["item"]["status"], "executed")
        self.assertEqual(depths, [1])

    def test_schedule_switch_is_saved(self):
        m.AiDingTalkSchedule.objects.create(
            id="sched-1", name="日报", prompt="p", cadence="daily", hour=9, minute=15,
            target_type="group", target_id="g1", sender_id="s1", owner_email=self.admin.email, enabled=True,
        )
        item = self.draft("system_config_update_draft",
                          {"target": "dingtalk_schedule", "scheduleId": "sched-1", "enabled": False})
        result = self.confirm(item)
        self.assertEqual(result["item"]["status"], "executed")
        self.assertFalse(m.AiDingTalkSchedule.objects.get(id="sched-1").enabled)

    def _interrupted(self, action_kind, payload):
        item = self.draft(action_kind, payload)
        AiConfirmedActionDraft.objects.filter(id=item["id"]).update(
            status="confirmed", confirmed_at=timezone.now() - timedelta(days=2))
        return item

    def test_interrupted_run_ends_as_unknown_even_while_the_receipt_says_processing(self):
        item = self._interrupted("inventory_plan_action", {
            "subAction": "batch_create_plans", "warehouse": "w", "items": [{"productCode": "A", "plannedQuantity": 1}]})
        processing = lambda ids, principal: {request_id: {"status": "processing"} for request_id in ids}
        with patch.object(action_outcomes, "_query_receipts", processing):
            with self.assertRaisesMessage(AiError, "仍记录这次请求在执行中"):
                self.confirm(item)
        row = AiConfirmedActionDraft.objects.get(id=item["id"])
        self.assertEqual((row.status, action_outcomes.stored_outcome(row)), ("failed", "unknown"))

    def test_interrupted_runs_are_closed_without_a_reply(self):
        item = self._interrupted("dingtalk_todo_draft", {"title": "a"})
        fresh = self.draft("dingtalk_todo_draft", {"title": "b"})
        AiConfirmedActionDraft.objects.filter(id=fresh["id"]).update(status="confirmed", confirmed_at=timezone.now())
        self.assertEqual(action_outcomes.close_stale_confirmed(), 1)
        states = dict(AiConfirmedActionDraft.objects.values_list("id", "status"))
        self.assertEqual((states[item["id"]], states[fresh["id"]]), ("failed", "confirmed"))

    def test_unexpected_error_is_unknown_and_a_second_confirm_only_looks_up(self):
        item = self.draft("dingtalk_todo_draft", {"title": "a"})
        with patch.object(action_drafts, "dispatch_action_payload", side_effect=RuntimeError("boom")) as write:
            with self.assertRaises(AiError) as failed:
                self.confirm(item)
            with self.assertRaises(AiError):
                self.confirm(item)
            self.assertEqual(write.call_count, 1)
        self.assertEqual(failed.exception.code, action_outcomes.RESULT_UNKNOWN_CODE)
        self.assertNotIn("未执行", str(failed.exception))

    def test_web_card_says_the_same_request_is_still_unresolved(self):
        payload = {"subAction": "create_single_plan", "warehouse": "w", "productCode": "A", "plannedQuantity": 1}
        first = self._interrupted("inventory_plan_action", payload)
        self.assertNotIn("⚠️", first["summary"])
        action_outcomes.close_stale_confirmed()
        card = self.draft("inventory_plan_action", {**payload, "notes": "换了个说法"}, summary="模型写的摘要")
        lines = card["summary"].split("\n")
        self.assertIn("结果还不确定", lines[0])
        self.assertTrue(lines[1].startswith("影响："), lines)
        self.assertIn("数量：1 个品项，共 1 件", lines)
        self.assertIn("附注（AI 填写", lines[-1])

    def test_lookup_of_an_unknown_batch_records_what_happened(self):
        item = self._interrupted("inventory_plan_action", {
            "subAction": "batch_create_plans", "warehouse": "w", "items": [{"productCode": "A", "plannedQuantity": 1}]})
        done = lambda ids, principal: {
            request_id: {"status": "completed", "responseStatus": 200, "response": {"importedCount": 1}}
            for request_id in ids}
        with patch.object(action_outcomes, "_query_receipts", done), \
                patch.object(action_drafts, "dispatch_action_payload") as write:
            result = self.confirm(item)
            write.assert_not_called()
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["item"]["status"], "executed")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class FullAutoOutcomeTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("boss@example.invalid", "admin", None)
        created = pi_service.create_session(
            {"clientRequestId": "req-fa", "engine": "codex", "executionAuthorization": "full_auto"}, self.admin,
        )
        self.session = PiSession.objects.get(pk=created["session"]["id"])
        self.seq = 0

    def operation(self):
        self.seq += 1
        PiOperation.objects.filter(session=self.session).update(status="succeeded")
        return PiOperation.objects.create(
            id=f"pi-op-{self.seq}", session=self.session, client_request_id=f"c-{self.seq}",
            request_digest=f"d{self.seq}", epoch=1, generation=1, seq=self.seq, actor_role="admin", scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "建备货", "fullAuto": True}),
        )

    def run_tool(self, operation, *, title="备货", request_id="r1", **args):
        return pi_full_auto.run_command("execute_inventory_plan_action", {
            "subAction": "batch_create_plans", "title": title, "warehouse": "广东仓",
            "items": [{"productCode": "A", "plannedQuantity": 5}], **args,
        }, operation, self.admin, request_id)

    def test_failing_chat_event_does_not_leave_the_draft_unfinished(self):
        receipt = ({"channel": "inventory_writer_hmac", "result": {"importedCount": 1}}, None)
        with patch.object(action_drafts, "dispatch_action_payload", return_value=receipt), \
                patch.object(pi_service, "event", side_effect=RuntimeError("boom")):
            result = self.run_tool(self.operation())
        self.assertTrue(result["ok"])
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=result["draftId"]).status, "executed")

    def test_unknown_result_blocks_a_reworded_retry_at_any_age(self):
        with patch.object(action_drafts, "dispatch_action_payload", side_effect=RuntimeError("timed out")) as write:
            first = self.run_tool(self.operation())
            AiConfirmedActionDraft.objects.filter(id=first["draftId"]).update(
                created_at=timezone.now() - timedelta(days=1))
            # Same content in a later turn, with a new title and remark.
            again = self.run_tool(self.operation(), title="重试：新建备货 A", notes="再试一次", request_id="r2")
            self.assertEqual(write.call_count, 1)
        self.assertEqual((first["ok"], again["ok"]), (False, False))
        self.assertEqual(again["error"]["code"], action_outcomes.RESULT_UNKNOWN_CODE)

    def test_unknown_result_stops_other_creations_in_the_same_turn(self):
        operation = self.operation()
        with patch.object(action_drafts, "dispatch_action_payload", side_effect=RuntimeError("timed out")) as write:
            self.run_tool(operation)
            other = pi_full_auto.run_command("execute_inventory_plan_action", {
                "subAction": "create_single_plan", "title": "x", "warehouse": "广东仓",
                "productCode": "A", "plannedQuantity": 6,
            }, operation, self.admin, "r3")
            self.assertEqual(write.call_count, 1)
        self.assertFalse(other["ok"])

    def test_ignoring_stale_stock_always_needs_a_person(self):
        with patch.object(action_drafts, "dispatch_action_payload") as write:
            result = self.run_tool(self.operation(), acknowledgeStale=True)
            write.assert_not_called()
        self.assertEqual(result["mode"], "draft_confirmation_required")
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=result["draftId"]).status, "draft")
        self.assertIn("全程自动授权也必须由用户点击", result["message"])

    def test_a_card_reads_its_targets_before_the_write_lock(self):
        depths = []

        def read(base, path, query, principal, **kwargs):
            depths.append(policy._mutation_depth.get())
            return {"item": {"productCode": "A", "productName": "x", "warehouse": "广东仓", "plannedQuantity": 5,
                             "status": "confirmed"}}

        with patch.object(system_actions, "_signed_get_json", read), \
                patch.object(pi_full_auto, "is_operation_full_auto", return_value=False):
            result = self.run_tool(self.operation(), title="什么都不改", subAction="update_plan_status",
                                   planId="p1", status="cancelled", items=None, warehouse=None)
        self.assertEqual(result["title"], "修改备货计划状态")
        self.assertIn("影响：状态改为「已取消」", result["summary"])
        self.assertEqual(depths, [0])

    def test_stock_date_is_read_before_the_write_lock(self):
        depths = []

        def read(base, path, query, principal, **kwargs):
            depths.append(policy._mutation_depth.get())
            return {"sync": {"inventoryAsOf": "2026-12-01", "inventoryStale": True}}

        with patch.object(system_actions, "_signed_get_json", read):
            self.run_tool(self.operation(), acknowledgeStale=True)
        self.assertEqual(depths, [0])

    def test_dispatch_staleness_is_asked_about_today(self):
        queries = []

        def read(base, path, query, principal, **kwargs):
            queries.append(query)
            return {"snapshots": {}}

        with patch.object(system_actions, "_signed_get_json", read):
            action_drafts.stale_stock_warning(
                "replenishment_dispatch_draft", {"skipFreshnessCheck": True, "asOfDate": "2026-01-01"}, self.admin)
        self.assertEqual(queries, [""])

    def test_stale_order_draft_starts_with_the_stock_date(self):
        stale = lambda *args, **kwargs: {"sync": {"inventoryAsOf": "2026-12-01", "inventoryStale": True}}
        with patch.object(system_actions, "_signed_get_json", stale):
            result = self.run_tool(self.operation(), acknowledgeStale=True)
        row = AiConfirmedActionDraft.objects.get(id=result["draftId"])
        self.assertEqual(row.summary.splitlines()[0], "⚠️ 库存数据是 2026-12-01 的，已过期；确认后仍按这份数据建单。")

    def image_run(self, job_status, error_code=""):
        backend = MagicMock()
        backend.AiSpaceTemplates.objects.filter.return_value.order_by.return_value.first.return_value = \
            SimpleNamespace(id="tpl", size="1024x1024")
        backend.AiSpaceModelProfiles.objects.filter.return_value.order_by.return_value = [SimpleNamespace(id="prof")]
        backend.AiSpaceAssets.objects.filter.return_value.first.return_value = None
        backend.AiSpaceJobItems.objects.filter.return_value.first.return_value = SimpleNamespace(
            status=job_status, error_code=error_code, error_message="模型拒绝了请求")
        space = MagicMock()
        space.image_admissions.return_value = [{"scene": "product_main", "size": "1024x1024"}]
        space.create.return_value = {"item": {"id": "job-1"}}
        # The one worker step may run somebody else's job and report success.
        space.tick.return_value = {"status": "succeeded"}
        with patch.object(system_actions, "m", backend), patch.object(system_actions, "space", space):
            return system_actions.run_space_image_generation({"productName": "直饮机"}, self.admin)

    def test_an_image_that_was_not_made_is_not_a_success(self):
        for job_status, code, unknown in (("failed", "provider_rejected", False), ("failed", "dispatch_unknown", True)):
            with self.subTest(code=code):
                with self.assertRaises(AiError) as raised:
                    self.image_run(job_status, code)
            self.assertEqual(action_outcomes.is_unknown(raised.exception), unknown)
        waiting = self.image_run("queued")
        self.assertFalse(waiting["ok"])
        self.assertIn("还没有结果", action_outcomes.shortfall({"result": waiting}))

    def test_shortfall_names_what_was_left_undone(self):
        for result, word in (
            ({"ok": False, "failures": [{"planId": "p", "outcome": "failed"}]}, "1 条"),
            ({"committedCount": 2, "dingtalkSync": [{"ok": True}, {"ok": False}]}, "钉钉表同步失败 1 条"),
            ({"importedCount": 1, "groupNotification": {"ok": False, "status": "uncertain"}}, "群通知结果不确定"),
            ({"ok": True, "targetGroupName": "备货群", "result": {"ok": False}}, "群通知没有发出"),
            ({"ok": False}, "没有成功"),
        ):
            with self.subTest(result=result):
                self.assertIn(word, action_outcomes.shortfall({"result": result}))
        for receipt in ({"result": {"ok": True, "failures": []}}, {"result": {"planId": "p"}}, {}, None):
            self.assertEqual(action_outcomes.shortfall(receipt), "")

