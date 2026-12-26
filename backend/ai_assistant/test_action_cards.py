"""A confirm card says what will really happen, not only what the model called it."""
from __future__ import annotations

import base64
import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import action_drafts, dingtalk, dingtalk_settings, dws_bridge, models as m, tests
from .dingtalk_models import AiDingTalkSession
from .policy import AiError
from .project_models import AiConfirmedActionDraft

APPROVAL = {"ok": True, "result": {"result": {
    "title": "张三提交的采购付款申请", "originatorUserName": "张三",
    "formComponentValues": [{"name": "付款金额", "value": "88,000 元"}, {"name": "收款方", "value": "某供应商"}],
}}}
EVENT = {"ok": True, "result": {"result": {
    "eventId": "evt-9", "summary": "月度经营复盘会",
    "start": {"dateTime": "2026-12-28T14:00:00+08:00"}, "end": {"dateTime": "2026-12-28T15:00:00+08:00"},
    "attendees": [{"displayName": "李四"}, {"displayName": "王五"}],
}}}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ActionCardTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("boss@example.invalid", "admin", None)
        self.config = {
            "enabled": True, "profile": "corp:operator", "corpId": "corp", "unifiedAppId": "app",
            "robotCode": "robot", "robotName": "志高助手", "groups": [{"id": "cid-ops", "name": "运营备货群"}],
            "bindings": [{"senderId": "staff-boss", "ownerEmail": "boss@example.invalid", "role": "admin", "scope": None}],
        }
        patcher = patch.object(action_drafts, "_default_dingtalk_config_reader", lambda: lambda: self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def draft(self, action_kind, payload, channel="dingtalk", title="例行操作"):
        return action_drafts.create_draft({
            "actionKind": action_kind, "title": title, "payload": payload, "sourceChannel": channel,
        }, self.admin)["item"]

    def read_returns(self, value):
        return patch.object(dws_bridge, "call_readonly", return_value=value)

    def assert_shows(self, item, *words):
        for word in words:
            self.assertIn(word, f"{item['title']}\n{item['summary']}")

    def test_mail_names_recipients_subject_and_whole_body(self):
        body = "请查收。\n" + "明细" * 600 + "结尾"
        item = self.draft("dingtalk_mail_draft", {
            "to": "supplier@example.com", "cc": "boss@example.com", "subject": "对账单", "content": body})
        self.assert_shows(item, "supplier@example.com", "boss@example.com", "对账单", "结尾")
        self.assertIn("supplier@example.com", item["title"])
        # The model's wording never reaches a DingTalk card; the web keeps it as a remark.
        self.assertNotIn("例行操作", item["summary"])
        web = self.draft("dingtalk_mail_draft", {"to": "a@example.com", "subject": "s", "content": "c"}, channel="web")
        self.assertIn("附注（AI 填写", web["summary"])

    def test_approval_says_which_form_and_refuses_when_it_cannot_be_read(self):
        for kind, verb in (("dingtalk_oa_approve_draft", "同意"), ("dingtalk_oa_reject_draft", "拒绝")):
            with self.read_returns(APPROVAL) as read:
                item = self.draft(kind, {"instanceId": "inst-1", "taskId": "task-1", "remark": "看过了"})
            self.assertEqual(read.call_args.args[:2], ("oa.detail", {"instanceId": "inst-1"}))
            self.assert_shows(item, f"{verb}审批", "张三提交的采购付款申请", "张三", "88,000 元", "某供应商", "看过了", "inst-1")
        before = AiConfirmedActionDraft.objects.count()
        with patch.object(dws_bridge, "call_readonly", side_effect=AiError("审批实例不存在", "dws_request_rejected", 404)):
            with self.assertRaisesMessage(AiError, "没有生成草稿"):
                self.draft("dingtalk_oa_approve_draft", {"instanceId": "nope", "taskId": "t"})
        with self.read_returns({"ok": True, "result": {"result": []}}):
            with self.assertRaisesMessage(AiError, "没有生成草稿"):
                self.draft("dingtalk_oa_approve_draft", {"instanceId": "empty", "taskId": "t"})
        self.assertEqual(AiConfirmedActionDraft.objects.count(), before)

    def test_approval_output_in_an_unknown_shape_is_shown_as_read(self):
        with self.read_returns({"ok": True, "result": {"processName": "特殊流程", "amount": 5200}}):
            item = self.draft("dingtalk_oa_approve_draft", {"instanceId": "inst-2", "taskId": "task-2"})
        self.assert_shows(item, "特殊流程", "5200")

    def test_bot_message_names_the_real_target(self):
        group = self.draft("dingtalk_bot_notify_draft", {
            "targetKind": "group", "targetId": "cid-ops", "targetLabel": "财务群", "content": "明早盘点"})
        self.assert_shows(group, "运营备货群", "明早盘点")
        self.assertNotIn("财务群", group["title"])
        bound = self.draft("dingtalk_bot_notify_draft", {
            "targetKind": "staff", "targetId": "staff-boss", "content": "x"})
        self.assert_shows(bound, "boss", "staff-boss")
        unknown = self.draft("dingtalk_bot_notify_draft", {
            "targetKind": "staff", "targetId": "staff-404", "targetLabel": "张三", "content": "x"})
        self.assert_shows(unknown, "staff-404", "查不到")

    def test_cancelling_an_event_says_which_event(self):
        with self.read_returns(EVENT) as read:
            item = self.draft("dingtalk_calendar_cancel_draft", {"eventId": "evt-9"})
        self.assertEqual(read.call_args.args[:2], ("calendar.get", {"eventId": "evt-9"}))
        self.assert_shows(item, "取消日程", "月度经营复盘会", "2026-12-28T14:00", "李四", "王五")
        self.assertIn("calendar.get", dws_bridge.READONLY_COMMANDS)

    def test_rescheduling_says_which_event_and_both_times(self):
        with self.read_returns(EVENT) as read:
            item = self.draft("dingtalk_calendar_reschedule_draft", {
                "eventId": "evt-9", "start": "2026-12-30T09:00:00+08:00", "end": "2026-12-30T10:00:00+08:00"})
        self.assertEqual(read.call_args.args[:2], ("calendar.get", {"eventId": "evt-9"}))
        self.assert_shows(item, "改期日程", "月度经营复盘会", "原时间：2026-12-28T14:00:00+08:00 至 2026-12-28T15:00",
                          "改为：2026-12-30T09:00:00+08:00 至 2026-12-30T10:00", "李四", "evt-9")
        self.assertNotIn("例行操作", item["summary"])

    def test_completing_a_todo_says_which_todo(self):
        todo = {"ok": True, "result": {"result": {
            "taskId": "t-7", "subject": "核对 12 月对账单", "dueTime": "2026-12-28T18:00:00+08:00"}}}
        with self.read_returns(todo) as read:
            item = self.draft("dingtalk_todo_complete_draft", {"taskId": "t-7"})
        self.assertEqual(read.call_args.args[:2], ("todo.get", {"taskId": "t-7"}))
        self.assert_shows(item, "完成待办", "核对 12 月对账单", "2026-12-28T18:00", "t-7")
        self.assertIn("todo.get", dws_bridge.READONLY_COMMANDS)
        before = AiConfirmedActionDraft.objects.count()
        with patch.object(dws_bridge, "call_readonly", side_effect=AiError("待办不存在", "dws_request_rejected", 404)):
            with self.assertRaisesMessage(AiError, "没有生成草稿"):
                self.draft("dingtalk_todo_complete_draft", {"taskId": "nope"})
        self.assertEqual(AiConfirmedActionDraft.objects.count(), before)

    def test_system_switch_says_what_changes(self):
        dingtalk_settings.initialize({
            "enabled": True, "profile": "corp:operator", "corpId": "corp", "unifiedAppId": "app",
            "robotCode": "robot", "robotName": "志高助手", "groups": [],
        })
        item = self.draft("system_config_update_draft", {"target": "dingtalk_colleagues", "allowAllColleagues": True})
        self.assert_shows(item, "全体同事", "现在：关闭", "确认后：开启")
        m.AiDingTalkSchedule.objects.create(
            id="sched-1", name="每日销售日报", prompt="p", cadence="daily", hour=9, minute=15,
            target_type="group", target_id="g1", sender_id="s1", owner_email=self.admin.email, enabled=True)
        item = self.draft("system_config_update_draft",
                          {"target": "dingtalk_schedule", "scheduleId": "sched-1", "enabled": False})
        self.assert_shows(item, "每日销售日报", "现在：开启", "确认后：关闭")
        item = self.draft("system_config_update_draft",
                          {"target": "replenishment_plan_note", "note": "下周到货"})
        self.assert_shows(item, "下周到货", "不修改任何数据")
        for payload in ({"target": "dingtalk_colleagues"},
                        {"target": "dingtalk_colleagues", "allowAllColleagues": "false"},
                        {"target": "dingtalk_schedule", "scheduleId": "sched-1", "enabled": "false"},
                        {"target": "dingtalk_schedule", "scheduleId": "gone", "enabled": True},
                        {"target": "default_model", "modelId": "no-such-model"}):
            with self.subTest(payload=payload), self.assertRaises(AiError):
                self.draft("system_config_update_draft", payload)

    def session(self):
        now = timezone.now()
        return AiDingTalkSession.objects.create(
            id="sess-card", config_digest="d" * 64, corp_id="corp", robot_code="robot", sender_id="staff-boss",
            conversation_type="1", external_conversation_id="cid-private", owner_email=self.admin.email,
            created_at=now)

    def test_dingtalk_reply_shows_the_card_or_withholds_the_code(self):
        session, started = self.session(), timezone.now()
        short = self.draft("dingtalk_mail_draft", {"to": "a@example.com", "subject": "短信", "content": "正文很短"})
        text = dingtalk._business_drafts_footer(self.admin, session, started, [short["id"]])
        for word in ("a@example.com", "正文很短", short["confirmCode"]):
            self.assertIn(word, text)
        self.assertEqual(dingtalk._pending_drafts_footer(self.admin.email, started), "")

        long = self.draft("dingtalk_mail_draft", {"to": "b@example.com", "subject": "长信", "content": "字" * 5000})
        text = dingtalk._business_drafts_footer(self.admin, session, started, [long["id"]])
        self.assertNotIn(long["confirmCode"], text)
        self.assertNotIn("确认 ", text)
        self.assertIn("网页", text)
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=long["id"]).status, "draft")
        # Another conversation's draft is not shown here.
        self.assertEqual(dingtalk._business_drafts_footer(self.admin, session, started, []), "")

    def test_dingtalk_lists_only_its_own_drafts_and_says_when_there_are_more(self):
        started = timezone.now()
        web = self.draft("dingtalk_todo_draft", {"title": "网页上建的"}, channel="web", title="网页上建的")
        mine = [self.draft("dingtalk_todo_draft", {"title": f"钉钉待办{n}"}, title=f"钉钉待办{n}") for n in range(7)]
        ids = [item["id"] for item in mine]
        text = dingtalk._pending_drafts_footer(self.admin.email, started, ids)
        self.assertNotIn("网页上建的", text)
        self.assertNotIn(web["confirmCode"], text)
        self.assertEqual(sum(item["confirmCode"] in text for item in mine), 5)
        self.assertIn("另有 2 条", text)
        # Only what this answer created, when the answer says which.
        self.assertNotIn("钉钉待办0", dingtalk._pending_drafts_footer(self.admin.email, started, ids[1:3]))
        self.assertNotIn("另有", dingtalk._pending_drafts_footer(self.admin.email, started, ids[:5]))
        self.assertNotIn("网页上建的", dingtalk._pending_drafts_footer(self.admin.email, started))

    def test_archiving_a_generated_file_waits_for_confirmation(self):
        request = {"action": "generate_file", "format": "csv", "title": "对账", "sourceChannel": "dingtalk",
                   "sheets": [{"name": "s", "headers": ["a"], "rows": [[1]]}]}
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "result": {}}) as write:
            plain = action_drafts.generate_file_action(request, self.admin)
            self.assertNotIn("draftId", plain)
            self.assertFalse(AiConfirmedActionDraft.objects.exists())

            out = action_drafts.generate_file_action({**request, "autoArchive": True}, self.admin)
            write.assert_not_called()
            row = AiConfirmedActionDraft.objects.get(id=out["draftId"])
            self.assertEqual((row.action_kind, row.source_channel), ("dingtalk_drive_archive_draft", "dingtalk"))
            self.assert_shows({"title": row.title, "summary": row.summary},
                              out["file"]["fileName"], "AI生成归档-", "确认后")
            self.assertNotIn(row.confirm_code, json.dumps(out, ensure_ascii=False))
            self.assertLess(len(row.payload_json), 1000)

            action_drafts.confirm_and_execute(
                {"action": "confirm", "id": row.id, "expectedDigest": row.payload_digest}, self.admin)
            write.assert_called_once()
            command, sent = write.call_args.args[:2]
            self.assertEqual((command, sent["fileName"]), ("drive.archive_file", out["file"]["fileName"]))
            self.assertEqual(base64.b64decode(sent["contentBase64"]),
                             action_drafts.load_generated_file(out["file"]["fileId"], self.admin)[1])

    # -- what DingTalk answers, or does not take, is said as it is ----------

    def confirm_answering(self, answer):
        with self.read_returns(APPROVAL):
            item = self.draft("dingtalk_oa_approve_draft", {"instanceId": "i", "taskId": "t"})
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "result": answer}):
            try:
                action_drafts.confirm_and_execute(
                    {"action": "confirm", "id": item["id"], "expectedDigest": item["payloadDigest"]}, self.admin)
                error = ""
            except AiError as failure:
                error = str(failure)
        return AiConfirmedActionDraft.objects.get(id=item["id"]), error

    def test_a_write_dingtalk_says_did_not_happen_is_a_failure(self):
        for answer in ({"success": False, "errorMsg": "审批任务已处理"}, {"result": {"success": False}},
                       {"ok": False}, {"errcode": 88, "errmsg": "no"}, {"folderName": "f", "upload": {"success": False}}):
            with self.subTest(answer=answer):
                row, error = self.confirm_answering(answer)
                self.assertEqual(row.status, "failed")
                self.assertIn("钉钉返回没有成功", error)
                self.assertNotIn("结果不确定", error)
                self.assertNotIn("unknown", row.receipt_json)

    def test_a_write_whose_answer_cannot_be_read_is_uncertain(self):
        for answer in ({"rawOutput": "x"}, None, {"folderName": "f", "upload": {"rawOutput": "x"}},
                       {"folderName": "f", "upload": None}):
            with self.subTest(answer=answer):
                row, error = self.confirm_answering(answer)
                self.assertEqual(row.status, "failed")
                self.assertIn("结果不确定", error)
                self.assertEqual(json.loads(row.receipt_json)["outcome"], "unknown")

    def test_a_write_dingtalk_accepted_is_executed(self):
        for answer in ({"success": True}, {"result": {"taskId": "1"}, "errcode": 0}):
            with self.subTest(answer=answer):
                row, error = self.confirm_answering(answer)
                self.assertEqual((row.status, error), ("executed", ""))

    def test_a_card_is_not_made_from_an_answer_that_says_it_failed(self):
        for answer in ({"success": False, "errorMsg": "无权限查看"}, {"ok": False, "error": {"message": "x"}},
                       {"rawOutput": "Error: not found"}, {"result": {"success": False, "errorMsg": "无权限"}}):
            with self.subTest(answer=answer), self.read_returns({"ok": True, "result": answer}):
                for kind, payload in (("dingtalk_oa_approve_draft", {"instanceId": "i", "taskId": "t"}),
                                      ("dingtalk_todo_complete_draft", {"taskId": "t"}),
                                      ("dingtalk_calendar_cancel_draft", {"eventId": "e"})):
                    with self.assertRaises(AiError) as caught:
                        self.draft(kind, payload)
                    self.assertEqual(caught.exception.code, "card_source_unavailable")

    def test_arguments_the_write_does_not_take_are_refused(self):
        with self.read_returns(EVENT), self.assertRaises(AiError) as caught:
            self.draft("dingtalk_calendar_reschedule_draft",
                       {"eventId": "evt-9", "start": "s", "end": "e", "title": "新名字"}, title="改期周会")
        self.assertIn("不支持改名称", str(caught.exception))
        # The tools copy the draft's own title into the payload: that is not a rename.
        with self.read_returns(EVENT):
            item = self.draft("dingtalk_calendar_reschedule_draft",
                              {"eventId": "evt-9", "start": "s", "end": "e", "title": "改期周会"}, title="改期周会")
        self.assertNotIn("title", item["payload"])
        with self.assertRaises(AiError) as caught:
            self.draft("dingtalk_aitable_upsert_draft",
                       {"baseId": "b", "tableId": "t", "records": [{"a": 1}], "keyField": "a"})
        self.assertIn("keyField", str(caught.exception))

    def approval(self, instance, task_id="t-1"):
        with self.read_returns({"ok": True, "result": {"result": {"processInstance": {
                "title": "付款", "formComponentValues": [{"name": "金额", "value": "8"}], **instance}}}}):
            return self.draft("dingtalk_oa_approve_draft", {"instanceId": "i", "taskId": task_id})

    def test_an_approval_card_says_when_there_is_nothing_left_to_approve(self):
        done = self.approval({"status": "COMPLETED", "tasks": [{"taskId": "other", "status": "RUNNING"}]})
        self.assert_shows(done, "⚠️", "COMPLETED", "任务 ID 不在这张审批单里")
        passed = self.approval({"status": "RUNNING", "tasks": [{"taskId": "t-1", "status": "COMPLETED"}]})
        self.assert_shows(passed, "⚠️", "这个任务现在的状态是 COMPLETED")
        live = self.approval({"status": "RUNNING", "tasks": [{"taskId": "t-1", "status": "RUNNING"}]})
        self.assertNotIn("⚠️", live["summary"])
        self.assertIn("当前状态：RUNNING", live["summary"])

    def test_an_attendees_job_title_is_not_the_name_of_an_event(self):
        with self.read_returns({"ok": True, "result": {"result": {
                "eventId": "e", "attendees": [{"displayName": "甲", "title": "经理"}]}}}):
            item = self.draft("dingtalk_calendar_cancel_draft", {"eventId": "e"})
        self.assertEqual(item["title"], "取消日程：e")
        with self.read_returns({"ok": True, "result": {"result": {"event": {
                "summary": "复盘会", "start": {"dateTime": "a"}, "end": {"dateTime": "b"},
                "organizer": {"title": "总监"}}}}}):
            named = self.draft("dingtalk_calendar_cancel_draft", {"eventId": "e"})
        self.assertEqual(named["title"], "取消日程：复盘会")

    def event_cards(self, extra, **wrap):
        """The cancel card and the reschedule card for an event carrying ``extra``."""
        event = {"eventId": "e", "summary": "每周例会", "start": {"dateTime": "2026-01-05T10:00:00+08:00"},
                 "end": {"dateTime": "2026-01-05T11:00:00+08:00"}, **extra}
        with self.read_returns({"ok": True, "result": {"result": {**event, **wrap}}}):
            return (self.draft("dingtalk_calendar_cancel_draft", {"eventId": "e"}),
                    self.draft("dingtalk_calendar_reschedule_draft", {
                        "eventId": "e", "start": "2026-01-06T10:00:00+08:00", "end": "2026-01-06T11:00:00+08:00"}))

    def assert_opens_with(self, items, *words):
        for item in items:
            first = item["summary"].split("\n", 1)[0]
            for word in words:
                self.assertIn(word, first)

    def test_a_recurring_event_says_the_whole_series_is_affected(self):
        weekly = {"pattern": {"type": "weekly"}, "range": {"type": "noEnd"}}
        self.assert_opens_with(self.event_cards({"recurrence": weekly}), "⚠️ 这是重复日程，会影响整个系列")

    def test_one_occurrence_of_a_recurring_event_is_named_as_such(self):
        items = self.event_cards({"seriesMasterId": "master"})
        self.assert_opens_with(items, "⚠️ 这是重复日程中的一次")
        self.assertNotIn("没有读到重复规则", items[0]["summary"])

    def test_an_event_with_no_recurrence_read_says_it_may_still_be_one(self):
        for extra in ({}, {"recurrence": None}, {"recurrence": {}, "seriesMasterId": ""}):
            self.assert_opens_with(self.event_cards(extra), "没有读到重复规则", "可能影响整个系列")

    def test_an_event_with_no_name_still_says_it_recurs(self):
        with self.read_returns({"ok": True, "result": {"result": {"eventId": "e", "recurrence": {"pattern": {}}}}}):
            item = self.draft("dingtalk_calendar_cancel_draft", {"eventId": "e"})
        self.assert_opens_with((item,), "⚠️ 这是重复日程，会影响整个系列")

    def test_a_write_dingtalk_only_partly_did_is_not_called_done(self):
        for answer in ({"result": {"failedCount": 2, "successCount": 1}}, {"failures": [{"index": 0}]},
                       {"data": {"failedCount": "1"}}, {"success": True, "failedCount": 1}):
            with self.subTest(answer=answer):
                row, error = self.confirm_answering(answer)
                self.assertEqual(row.status, "failed")
                self.assertIn("部分没有写入", error)
                self.assertIn("结果不确定", error)
                self.assertEqual(json.loads(row.receipt_json)["outcome"], "unknown")
        for answer in ({"failedCount": 0, "failures": []}, {"result": {"failedCount": "0"}}):
            with self.subTest(answer=answer):
                row, _ = self.confirm_answering(answer)
                self.assertEqual(row.status, "executed")
