"""Unit tests for session-level full-auto execution authorization & governed write tools."""
from __future__ import annotations

import json
from unittest import mock

from django.test import TestCase

from . import pi_codex, pi_full_auto, pi_service, tests
from .pi_models import PiEvent, PiOperation, PiSession
from .policy import AiError
from .project_models import AiConfirmedActionDraft


class PiFullAutoAuthorizationTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("admin@example.invalid", "admin", None)
        self.scoped_admin = self.user(
            "scoped@example.invalid",
            "admin",
            {"warehouses": ["广东仓"], "channels": [], "platforms": []},
        )
        self.operator = self.user("op@example.invalid", "operator", None)

    def _create_codex_session(self, principal=None, **extra):
        actor = principal or self.admin
        res = pi_service.create_session(
            {"clientRequestId": f"req-{extra.get('tag', '1')}", "engine": "codex", **({k: v for k, v in extra.items() if k != "tag"})},
            actor,
        )
        return PiSession.objects.get(pk=res["session"]["id"]), res["session"]

    def test_session_authorization_persists_and_restricts_to_l1_admin(self):
        session, rec = self._create_codex_session(self.admin, tag="persist")
        self.assertEqual(rec["executionAuthorization"], "execute")

        updated = pi_service.rename_session(session.id, {"executionAuthorization": "full_auto"}, self.admin)
        self.assertEqual(updated["session"]["executionAuthorization"], "full_auto")
        self.assertEqual(pi_full_auto.session_authorization(session), "full_auto")
        self.assertTrue(PiEvent.objects.filter(session=session, event_type="authorization_changed").exists())

        reverted = pi_service.rename_session(session.id, {"executionAuthorization": "execute"}, self.admin)
        self.assertEqual(reverted["session"]["executionAuthorization"], "execute")

        # Non-admin and scoped admin cannot enable full_auto
        with self.assertRaises(AiError):
            self._create_codex_session(self.operator, tag="op", executionAuthorization="full_auto")
        with self.assertRaises(AiError):
            self._create_codex_session(self.scoped_admin, tag="scoped", executionAuthorization="full_auto")

    def test_create_session_with_full_auto_persists_immediately(self):
        session, rec = self._create_codex_session(self.admin, tag="create-fa", executionAuthorization="full_auto")
        self.assertEqual(rec["executionAuthorization"], "full_auto")
        self.assertEqual(pi_full_auto.session_authorization(session), "full_auto")

    def test_run_command_draft_mode_vs_full_auto_and_idempotency(self):
        session, _ = self._create_codex_session(self.admin, tag="run-cmd", executionAuthorization="execute")
        op_exec = PiOperation.objects.create(
            id="pi-op-exec-1",
            session=session,
            client_request_id="c-exec-1",
            request_digest="d1",
            epoch=1,
            generation=1,
            seq=1,
            actor_role="admin",
            scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "建备货单"}),
        )

        # In default execute mode, calling write tool creates a pending draft (no loopback write)
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload") as mocked_dispatch:
            draft_res = pi_full_auto.run_command(
                "execute_inventory_plan_action",
                {
                    "subAction": "batch_create_plans",
                    "title": "广东仓 1 项测试备货单",
                    "warehouse": "广东仓",
                    "buyer": "梁家明",
                    "items": [{"productCode": "ZG-TEST-01", "plannedQuantity": 10}],
                },
                op_exec,
                self.admin,
                "req-draft-1",
            )
            mocked_dispatch.assert_not_called()
        self.assertTrue(draft_res["ok"])
        self.assertFalse(draft_res["autoExecuted"])
        self.assertEqual(draft_res["mode"], "draft_confirmation_required")
        self.assertTrue(draft_res["confirmCode"])

        op_exec.status = "succeeded"
        op_exec.save(update_fields=["status"])

        # In full_auto mode, executes immediately, emits auto_action_executed, and deduplicates replay
        op_fa = PiOperation.objects.create(
            id="pi-op-fa-2",
            session=session,
            client_request_id="c-fa-2",
            request_digest="d2",
            epoch=1,
            generation=1,
            seq=2,
            actor_role="admin",
            scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "直接建备货单", "fullAuto": True}),
        )
        fake_receipt = (
            {
                "channel": "inventory_writer_hmac",
                "actionKind": "inventory_plan_action",
                "result": {
                    "ok": True,
                    "importedCount": 1,
                    "totalQuantity": 10,
                    "warehouse": "广东仓",
                    "buyer": "梁家明",
                    "planIds": ["plan-001"],
                    "objectUrl": "/?module=inventory&view=plan",
                },
            },
            None,
        )
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=fake_receipt) as mocked_dispatch:
            args = {
                "subAction": "batch_create_plans",
                "title": "广东仓 1 项测试备货单",
                "warehouse": "广东仓",
                "buyer": "梁家明",
                "items": [{"productCode": "ZG-TEST-01", "plannedQuantity": 10}],
            }
            first = pi_full_auto.run_command("execute_inventory_plan_action", args, op_fa, self.admin, "req-fa-1")
            second = pi_full_auto.run_command("execute_inventory_plan_action", args, op_fa, self.admin, "req-fa-2")
            self.assertEqual(mocked_dispatch.call_count, 1)

        self.assertTrue(first["ok"])
        self.assertTrue(first["autoExecuted"])
        self.assertFalse(first["replayed"])
        self.assertTrue(second["ok"])
        self.assertTrue(second["replayed"])
        self.assertEqual(
            AiConfirmedActionDraft.objects.filter(action_kind="inventory_plan_action", status="executed").count(),
            1,
        )
        self.assertTrue(
            PiEvent.objects.filter(session=session, operation=op_fa, event_type="auto_action_executed").exists()
        )

    def _full_auto_operation(self, session, number):
        return PiOperation.objects.create(
            id=f"pi-op-dup-{number}", session=session, client_request_id=f"c-dup-{number}", request_digest=f"d{number}",
            epoch=1, generation=1, seq=number, status="succeeded", actor_role="admin", scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "建备货单", "fullAuto": True}),
        )

    def test_a_reworded_repeat_is_not_written_again_in_the_same_turn(self):
        session, _ = self._create_codex_session(self.admin, tag="dup", executionAuthorization="full_auto")
        receipt = ({"channel": "inventory_writer_hmac", "result": {"ok": True, "planIds": ["plan-1"]}}, None)
        first_turn = self._full_auto_operation(session, 1)
        args = {
            "subAction": "batch_create_plans", "title": "广东仓备货单", "warehouse": "广东仓", "buyer": "梁家明",
            "items": [{"productCode": "ZG-TEST-01", "plannedQuantity": 10}],
        }
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            pi_full_auto.run_command("execute_inventory_plan_action", args, first_turn, self.admin, "req-1")
            # A tool that timed out is retried with another title and remark.
            retried = pi_full_auto.run_command(
                "execute_inventory_plan_action",
                {**args, "title": "广东仓备货单（重试）", "summary": "再试一次"}, first_turn, self.admin, "req-2")
            self.assertEqual(dispatch.call_count, 1)
            self.assertTrue(retried["replayed"])
            # The person asking for another one in a new message still gets it.
            again = pi_full_auto.run_command(
                "execute_inventory_plan_action", args, self._full_auto_operation(session, 2), self.admin, "req-3")
            self.assertEqual(dispatch.call_count, 2)
            self.assertFalse(again["replayed"])

    def test_switching_back_within_a_turn_is_written_again(self):
        session, _ = self._create_codex_session(self.admin, tag="toggle", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 5)
        receipt = ({"channel": "system_config_update", "result": {"ok": True}}, None)

        def switch(on, number):
            return pi_full_auto.run_command("prepare_dingtalk_action_draft", {
                "actionKind": "system_config_update_draft", "title": f"全体同事问答 {number}",
                "payload": {"target": "dingtalk_colleagues", "allowAllColleagues": on},
            }, operation, self.admin, f"req-switch-{number}")

        def status(value, number):
            return pi_full_auto.run_command("execute_inventory_plan_action", {
                "subAction": "update_plan_status", "title": "改状态", "planIds": ["p1"], "status": value,
            }, operation, self.admin, f"req-status-{number}")

        for change, first, second in ((switch, True, False), (status, "ordered", "cancelled")):
            with self.subTest(change=change.__name__), mock.patch(
                    "ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
                replies = [change(value, number) for number, value in enumerate((first, second, first, first))]
                self.assertEqual(dispatch.call_count, 3)
                self.assertEqual([reply["replayed"] for reply in replies], [False, False, False, True])
                self.assertIn("已经是这个状态", replies[-1]["message"])

    def test_a_repeated_send_stays_blocked_after_other_sends(self):
        session, _ = self._create_codex_session(self.admin, tag="sends", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 6)
        receipt = ({"channel": "dws_bridge", "result": {"ok": True}}, None)
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            for number, content in enumerate(("甲", "乙", "甲")):
                pi_full_auto.run_command("prepare_dingtalk_action_draft", {
                    "actionKind": "dingtalk_bot_notify_draft", "title": "通知",
                    "payload": {"targetKind": "group", "targetId": "cid-ops", "content": content},
                }, operation, self.admin, f"req-send-{number}")
        self.assertEqual(dispatch.call_count, 2)

    def test_a_partly_failed_batch_is_not_reported_as_success(self):
        session, _ = self._create_codex_session(self.admin, tag="partial", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 4)
        result = {"ok": False, "updatedCount": 1, "failures": [{"planId": "p2", "outcome": "failed", "error": "状态不符"}]}
        receipt = ({"channel": "inventory_writer_hmac", "result": result}, None)
        args = {"subAction": "update_plan_status", "title": "改状态", "planIds": ["p1", "p2"], "status": "cancelled"}
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt):
            first = pi_full_auto.run_command("execute_inventory_plan_action", args, operation, self.admin, "req-p1")
            again = pi_full_auto.run_command("execute_inventory_plan_action", args, operation, self.admin, "req-p2")
        for reply in (first, again):
            self.assertFalse(reply["complete"])
            self.assertIn("没有全部成功", reply["message"])
            self.assertNotIn("执行成功", reply["message"])
        event = PiEvent.objects.get(session=session, event_type="auto_action_executed")
        self.assertIn("1 条", json.loads(event.data_json)["receiptSummary"]["shortfall"])

    def test_reminders_that_differ_only_in_title_are_both_written(self):
        # The title is the reminder: "[提醒] 标题" is what lands in DingTalk.
        session, _ = self._create_codex_session(self.admin, tag="remind", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 7)
        receipt = ({"channel": "dws_bridge", "result": {"ok": True}}, None)
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            for number, title in enumerate(("交周报", "给供应商回电话", "交周报")):
                pi_full_auto.run_command("prepare_dingtalk_action_draft", {
                    "actionKind": "dingtalk_reminder_draft", "title": title, "payload": {},
                }, operation, self.admin, f"req-remind-{number}")
        self.assertEqual(dispatch.call_count, 2)

    def test_the_same_write_said_another_way_is_not_written_again(self):
        session, _ = self._create_codex_session(self.admin, tag="other-way", executionAuthorization="full_auto")
        receipt = ({"channel": "inventory_writer_hmac", "result": {"ok": True, "planIds": ["plan-1"]}}, None)
        bot = {"actionKind": "dingtalk_bot_notify_draft", "title": "通知", "payload": {
            "targetKind": "group", "targetId": "cid-ops", "content": "明早盘点", "targetLabel": "备货群"}}
        relabelled = {**bot, "payload": {**bot["payload"], "targetLabel": "运营备货群"}}
        lines = [{"productCode": "ZG-A", "plannedQuantity": 5}, {"productCode": "ZG-B", "plannedQuantity": 6}]
        single = {"subAction": "create_single_plan", "title": "单", "productCode": "ZG-C",
                  "warehouse": "广东仓", "plannedQuantity": 7}
        batch = {"subAction": "batch_create_plans", "title": "批", "warehouse": "广东仓", "items": lines}
        group = {"subAction": "notify_replenishment_group", "title": "g", "planIds": ["p1", "p2"]}
        cases = [
            ("群里叫法", "prepare_dingtalk_action_draft", bot, relabelled),
            ("条目顺序", "execute_inventory_plan_action", batch, {**batch, "items": lines[::-1]}),
            ("单条改批量", "execute_inventory_plan_action", single, {
                "subAction": "batch_create_plans", "title": "批",
                "items": [{"productCode": "ZG-C", "plannedQuantity": 7, "warehouse": "广东仓", "status": "confirmed"}]}),
            ("补上产品名", "execute_inventory_plan_action",
             {**single, "productCode": "ZG-D"}, {**single, "productCode": "ZG-D", "productName": "直饮机"}),
            ("计划编号顺序", "execute_inventory_plan_action", group, {**group, "planIds": ["p2", "p1"]}),
        ]
        for number, (name, tool, first, second) in enumerate(cases, start=20):
            operation = self._full_auto_operation(session, number)
            with self.subTest(case=name), mock.patch(
                    "ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
                pi_full_auto.run_command(tool, first, operation, self.admin, f"req-{number}-a")
                again = pi_full_auto.run_command(tool, second, operation, self.admin, f"req-{number}-b")
                self.assertEqual(dispatch.call_count, 1)
                self.assertTrue(again["replayed"])

    def test_writes_that_do_differ_are_all_written(self):
        session, _ = self._create_codex_session(self.admin, tag="differ", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 30)
        receipt = ({"channel": "inventory_writer_hmac", "result": {"ok": True}}, None)
        line = {"productCode": "ZG-A", "plannedQuantity": 5}
        batch = {"subAction": "batch_create_plans", "title": "批", "warehouse": "广东仓", "items": [line]}
        image = {"actionKind": "system_space_image_draft", "title": "图", "payload": {"brand": "志高", "productName": "直饮机"}}
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            for number, items in enumerate(([line], [line, line], [{**line, "plannedQuantity": 6}])):
                pi_full_auto.run_command("execute_inventory_plan_action", {**batch, "items": items},
                                         operation, self.admin, f"req-differ-{number}")
            # Here the product name is what gets drawn.
            for number, name in enumerate(("直饮机", "热水器")):
                pi_full_auto.run_command("prepare_dingtalk_action_draft",
                                         {**image, "payload": {**image["payload"], "productName": name}},
                                         operation, self.admin, f"req-image-{number}")
        self.assertEqual(dispatch.call_count, 5)

    def test_todos_that_differ_in_title_are_both_written(self):
        session, _ = self._create_codex_session(self.admin, tag="todo", executionAuthorization="full_auto")
        operation = self._full_auto_operation(session, 3)
        receipt = ({"channel": "dws_bridge", "result": {"ok": True}}, None)
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            for number, title in enumerate(("核对广东仓库存", "核对推广预算", "核对推广预算")):
                pi_full_auto.run_command(
                    "prepare_dingtalk_action_draft", {"actionKind": "dingtalk_todo_draft", "title": title},
                    operation, self.admin, f"req-todo-{number}")
        self.assertEqual(dispatch.call_count, 2)

    def test_the_same_people_written_another_way_are_not_told_twice(self):
        session, _ = self._create_codex_session(self.admin, tag="people", executionAuthorization="full_auto")
        receipt = ({"channel": "dws_bridge", "result": {"ok": True}}, None)
        mail = {"to": "a@example.com,b@example.com", "subject": "s", "content": "c"}
        meeting = {"start": "2026-12-28T10:00:00+08:00", "end": "2026-12-28T11:00:00+08:00", "with": "张三,李四"}
        todo = {"assignTo": "张三,李四"}
        kinds = {"mail": "dingtalk_mail_draft", "meeting": "dingtalk_calendar_draft", "todo": "dingtalk_todo_draft"}
        cases = [
            ("大小写", "mail", mail, {**mail, "to": "A@Example.com,b@example.com"}),
            ("先后顺序", "mail", mail, {**mail, "to": "b@example.com,a@example.com"}),
            ("空格和分号", "mail", mail, {**mail, "to": " a@example.com ; b@example.com, "}),
            ("抄送换写法", "mail", {**mail, "cc": "C@example.com,d@example.com"},
             {**mail, "cc": "d@example.com，c@example.com"}),
            ("参会人顺序", "meeting", meeting, {**meeting, "with": "李四、 张三"}),
            ("被指派人顺序", "todo", todo, {"assignTo": "李四，张三"}),
        ]
        for number, (name, kind, first, second) in enumerate(cases, start=40):
            operation = self._full_auto_operation(session, number)
            with self.subTest(case=name), mock.patch(
                    "ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
                for index, payload in enumerate((first, second)):
                    pi_full_auto.run_command(
                        "prepare_dingtalk_action_draft",
                        {"actionKind": kinds[kind], "title": "同一件事", "payload": dict(payload)},
                        operation, self.admin, f"req-{number}-{index}")
                self.assertEqual(dispatch.call_count, 1)
                # What goes out is what was asked for.
                sent = dispatch.call_args.args[1]
                for field in ("to", "cc", "with", "assignTo"):
                    if field in first:
                        self.assertEqual(sent[field], first[field].strip())
        operation = self._full_auto_operation(session, 60)
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", return_value=receipt) as dispatch:
            for index, to in enumerate(("a@example.com", "a@example.com,b@example.com")):
                pi_full_auto.run_command(
                    "prepare_dingtalk_action_draft",
                    {"actionKind": "dingtalk_mail_draft", "title": "多一个人", "payload": {**mail, "to": to}},
                    operation, self.admin, f"req-60-{index}")
        self.assertEqual(dispatch.call_count, 2)

    def test_codex_subagent_strips_full_auto_write_tools(self):
        tools = [
            {
                "type": "namespace",
                "name": pi_codex.CODEX_MCP_NAMESPACE,
                "tools": [
                    {"type": "function", "name": "get_inventory_health"},
                    {"type": "function", "name": "execute_inventory_plan_action"},
                    {"type": "function", "name": "execute_workflow_operation_action"},
                    {"type": "function", "name": "execute_auxiliary_config_action"},
                    {"type": "function", "name": "prepare_dingtalk_action_draft"},
                ],
            }
        ]
        stripped = pi_codex._strip_network_tools(tools)
        remaining = [t["name"] for t in stripped[0]["tools"]]
        self.assertEqual(remaining, ["get_inventory_health"])
