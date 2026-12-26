"""Replying 「确认」 or 「取消」 without a code, driven through the real queue: accept, run, send."""
from datetime import timedelta
from unittest.mock import patch

from django.db.models import F
from django.utils import timezone

from . import action_drafts, business_actions, dingtalk, dingtalk_confirm, models as m
from .policy import AiError
from .project_models import AiConfirmedActionDraft
from .test_business_actions import AUX, INV, WF, BusinessDraftCase

ONE = (INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1"]})
OTHER = (INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p2"]})
TODO = ("dingtalk_todo_draft", {"title": "跟进到货"})


class QuickConfirmCase(BusinessDraftCase):
    def setUp(self):
        super().setUp()
        self.outbox, self.asked, self.orders = [], [], {}
        self.model_reply, self.reply_fails, self.count = "好的", False, 0

    # -- the channel -------------------------------------------------------
    def accept(self, words, *, group=False, sender="a", **extra):
        self.count += 1
        data = {
            "robotCode": "robot", "senderCorpId": "corp", "senderStaffId": sender,
            "conversationType": "2" if group else "1", "conversationId": "g1" if group else f"p-{sender}",
            "msgtype": "text", "text": {"content": words}, "msgId": f"m{self.count}",
            "createAt": int(timezone.now().timestamp() * 1000) - 500 + self.count,  # in the order sent
            **({"isInAtList": True} if group else {}),
        }
        data["text"].update(extra)
        return dingtalk.accept(self.config, data)

    def answer(self, body, principal, request_id, *, dingtalk_session, **_):
        self.asked.append(body["message"])
        for kind, payload in self.orders.pop(body["message"], []):
            item = action_drafts.create_draft(
                {"actionKind": kind, "title": payload.get("title", "模型标题"), "sourceChannel": "dingtalk",
                 "payload": {"title": "模型标题", **payload} if kind in business_actions.BUSINESS_KINDS else payload},
                principal)["item"]
            business_actions.bind_conversation(item["id"], dingtalk_session.external_conversation_id, principal)
        return {"reply": self.model_reply}

    def send(self, content, *, reply=False):
        if reply and self.reply_fails:
            raise RuntimeError("channel down")
        self.outbox.append(content)

    def work(self, mode="any"):
        with patch.object(dingtalk.chat, "answer", side_effect=self.answer):
            while dingtalk.step(lambda: self.config, lambda session, content: self.send(content),
                                markdown_sender=lambda session, title, md, image_bytes=None: self.send(md, reply=True),
                                mode=mode):
                pass

    def later(self):
        """Time passes: everything already said is well in the past."""
        m.AiDingTalkReceipt.objects.update(created_at=F("created_at") - timedelta(seconds=90),
                                           updated_at=F("updated_at") - timedelta(seconds=90))

    def order(self, *drafts, words="帮我办", **where):
        """Ask for something; the model turns it into these drafts and the reply is delivered."""
        self.orders[words] = list(drafts)
        self.accept(words, **where)
        self.work()
        self.later()
        return self.outbox[-1]

    def say(self, words, **where):
        self.accept(words, **where)
        self.work()
        self.later()
        return self.outbox[-1]

    def statuses(self):
        return list(AiConfirmedActionDraft.objects.order_by("created_at").values_list("status", flat=True))

    def codes(self):
        return list(AiConfirmedActionDraft.objects.order_by("created_at").values_list("confirm_code", flat=True))


class QuickConfirmTests(QuickConfirmCase):
    def assert_needs_code(self, reply, *, pending=1, reason=""):
        self.assertIn("这次没有执行", reply)
        self.assertIn(reason, reply)
        for code in self.codes()[-pending:]:
            self.assertIn(f"确认码 {code}", reply)
        self.assertEqual(self.statuses()[-pending:], ["draft"] * pending)

    def test_the_only_draft_in_a_private_chat_is_confirmed_by_one_word(self):
        summary = self.order(ONE)
        code = self.codes()[0]
        self.assertIn(f"**直接回复「确认」执行，「取消」放弃（也可回复「确认 {code}」「取消 {code}」；"
                      "只能由发起人本人回复，15 分钟内有效）。**", summary)
        reply = self.say(" 确认。 ")
        self.assertIn("已确认并执行", reply)
        self.assertIn(code, reply)
        self.assertEqual(self.statuses(), ["executed"])
        self.assertEqual(self.asked, ["帮我办"])

    def test_one_word_cancels_it(self):
        self.order(ONE)
        self.assertIn("已取消待确认草稿", self.say("取消！"))
        self.assertEqual(self.statuses(), ["rejected"])
        self.assertEqual(self.sent, [])

    def test_only_the_two_words_count(self):
        self.order(ONE)
        for words in ("同意", "执行", "好的", "确认一下", "确认？", "确认吗", "可以确认", "确认\n另外查库存"):
            with self.subTest(words):
                self.say(words)
                self.assertEqual(self.statuses(), ["draft"])
                self.assertEqual(self.asked[-1], words)

    def test_the_code_still_works_as_before(self):
        self.order(ONE, OTHER)
        self.assertIn("已确认并执行", self.say(f"确认 {self.codes()[1]}"))
        self.assertEqual(self.statuses(), ["draft", "executed"])

    def test_two_pending_drafts_need_their_codes(self):
        summary = self.order(ONE, OTHER)
        self.assertNotIn("直接回复「确认」", summary)
        for words in ("确认", "取消"):
            reply = self.say(words)
            self.assertIn("现在有 2 条待确认", reply)
            for code in self.codes():
                self.assertIn(f"确认码 {code}", reply)
        self.assertEqual(self.statuses(), ["draft", "draft"])

    def test_every_kind_of_pending_draft_counts(self):
        self.order(TODO, words="建个待办")
        summary = self.order(ONE)
        self.assertNotIn("直接回复「确认」", summary)
        self.assert_needs_code(self.say("确认"), pending=2, reason="2 条待确认")

    def test_group_chat_always_needs_the_code(self):
        summary = self.order(ONE, group=True)
        self.assertNotIn("直接回复「确认」", summary)
        reply = self.say("确认", group=True)
        self.assert_needs_code(reply, reason="群聊")
        self.assertIn("@志高助手 确认 XXXX", reply.replace("＠", "@"))

    def test_someone_else_replying_runs_nothing(self):
        self.order(ONE, group=True)
        self.say("确认", group=True, sender="b")
        self.say("确认", sender="b")
        self.assertEqual(self.statuses(), ["draft"])
        self.assertEqual(self.asked[-2:], ["确认", "确认"])

    def test_an_expired_draft_is_not_confirmed(self):
        self.order(ONE)
        AiConfirmedActionDraft.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.say("确认")
        self.assertEqual(self.statuses(), ["draft"])
        self.assertEqual((self.sent, self.asked[-1]), ([], "确认"))

    def test_sending_it_twice_runs_once(self):
        self.order(ONE)
        first = self.accept("确认")
        self.accept("确认")
        self.work()
        self.assertEqual(self.statuses(), ["executed"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("已确认并执行", m.AiDingTalkReceipt.objects.get(id=first).reply)

    def test_the_second_one_cannot_take_a_draft_made_after_it_was_sent(self):
        self.order(ONE)
        self.orders["再办一条"] = [OTHER]
        self.accept("确认")
        self.accept("再办一条")
        self.accept("确认")
        # Run in order: the first word, then the next instruction, and only then the second word.
        self.work()
        self.assertEqual(self.statuses(), ["executed", "draft"])
        self.assert_needs_code(self.outbox[-1], reason="还有指令在处理")

    def test_a_word_sent_after_the_first_ran_but_before_the_next_summary_arrived(self):
        self.order(ONE)
        self.say("确认")
        self.orders["再办一条"] = [OTHER]
        self.accept("再办一条")
        self.accept("确认")
        self.work()
        self.assertEqual(self.statuses(), ["executed", "draft"])
        self.assert_needs_code(self.outbox[-1], reason="还有指令在处理")

    def test_a_repeat_of_what_just_ran_needs_the_code(self):
        self.order(ONE)
        self.say("确认")
        summary = self.order(ONE)
        self.assertNotIn("直接回复「确认」", summary)
        self.assert_needs_code(self.say("确认"), reason="提醒")

    def test_a_summary_that_never_went_out_cannot_be_confirmed(self):
        self.reply_fails = True
        self.order(ONE)
        self.reply_fails = False
        self.assert_needs_code(self.say("确认"), reason="没有成功发到")

    def test_a_word_sent_before_the_summary_was_delivered(self):
        self.orders["帮我办"] = [ONE]
        self.accept("帮我办")
        self.accept("确认")
        self.work()
        self.assert_needs_code(self.outbox[-1], reason="还有指令在处理")

    def test_it_only_answers_the_last_thing_the_robot_said(self):
        self.order(ONE)
        self.model_reply = "要我顺便查一下库存吗？回复确认即可。"
        self.say("库存怎么样")
        self.assert_needs_code(self.say("确认"), reason="之后")

    def test_after_the_newer_one_is_handled_the_older_one_needs_its_code(self):
        self.order(ONE)
        self.order(OTHER, words="再办一条")
        self.say(f"确认 {self.codes()[1]}")
        reply = self.say("确认")
        self.assertIn("这次没有执行", reply)
        self.assertEqual(self.statuses(), ["draft", "executed"])

    def test_a_scheduled_push_in_between_takes_the_word_away(self):
        self.order(ONE)
        schedule = m.AiDingTalkSchedule.objects.create(
            id="s1", name="日报", prompt="x", cadence="daily", hour=9, minute=0, target_type="person",
            target_id="a", sender_id="a", owner_email=self.a.email)
        m.AiDingTalkScheduleRun.objects.create(
            id="r1", schedule=schedule, schedule_version=1, scheduled_at=timezone.now(), status="sent",
            delivery_status="sent", completed_at=timezone.now() - timedelta(seconds=30))
        self.assert_needs_code(self.say("确认"), reason="之后")

    def test_quoting_a_message_needs_the_code(self):
        self.order(ONE)
        self.assert_needs_code(self.say("确认", isReplyMsg=True), reason="引用回复")

    def test_only_a_typed_message_counts(self):
        self.order(ONE)
        base = {"robotCode": "robot", "senderCorpId": "corp", "senderStaffId": "a", "conversationType": "1",
                "conversationId": "p-a"}
        for number, content in enumerate((
                {"msgtype": "audio", "content": {"recognition": "确认。"}},
                {"msgtype": "richText", "content": {"richText": [{"text": "确认"}]}},
                {"msgtype": "text", "text": {"content": "确认", "repliedMsg": {"msgId": "x"}}})):
            with self.subTest(content["msgtype"]):
                dingtalk.accept(self.config, {**base, **content, "msgId": f"v{number}",
                                              "createAt": int(timezone.now().timestamp() * 1000)})
                self.work()
                self.later()
                self.assert_needs_code(self.outbox[-1], reason="语音")

    def test_a_clock_ahead_of_ours_does_not_make_an_early_word_late(self):
        self.orders["帮我办"] = [ONE]
        self.accept("帮我办")
        self.count += 50_000  # DingTalk stamps the next message 50 seconds into the future.
        self.accept("确认")
        self.work()
        self.assert_needs_code(self.outbox[-1], reason="还有指令在处理")

    def test_the_fast_lane_does_not_let_the_word_pass_an_earlier_instruction(self):
        self.order(ONE)
        self.orders["再办一条"] = [OTHER]
        self.accept("再办一条")
        self.accept("确认")
        self.work(mode="delivery")
        self.assert_needs_code(self.outbox[-1], reason="还有指令在处理")

    def test_a_newer_draft_handled_on_the_web_does_not_hand_the_word_to_an_older_one(self):
        self.order(ONE)
        self.order(OTHER, words="再办一条")
        AiConfirmedActionDraft.objects.filter(confirm_code=self.codes()[1]).update(status="executed")
        reply = self.say("确认")
        self.assertIn("这次没有执行", reply)
        self.assertIn("之后", reply)
        self.assertEqual(self.statuses(), ["draft", "executed"])

    def test_a_draft_that_appears_while_confirming_stops_it(self):
        self.order(ONE)
        real = business_actions.changes_since_draft

        def meanwhile(*args, **kwargs):
            action_drafts.create_draft(
                {"actionKind": TODO[0], "title": "刚冒出来的", "payload": TODO[1], "sourceChannel": "web"}, self.a)
            return real(*args, **kwargs)

        with patch.object(business_actions, "changes_since_draft", side_effect=meanwhile):
            reply = self.say("确认")
        self.assert_needs_code(reply, pending=2, reason="2 条待确认")
        self.assertEqual(self.sent, [])

    def test_changed_values_are_still_reread_first(self):
        self.order(ONE)
        self.plan["plannedQuantity"] = 999
        self.assertIn("本次没有执行", self.say("确认"))
        self.assertEqual(self.statuses(), ["rejected"])

    def test_nothing_pending_is_left_to_the_model(self):
        self.say("确认")
        self.say("取消")
        self.assertEqual(self.asked, ["确认", "取消"])

    def test_the_fast_lane_takes_the_word_only_when_something_is_pending(self):
        self.accept("确认")
        self.work(mode="delivery")
        self.assertEqual(self.asked, [])
        self.assertEqual(m.AiDingTalkReceipt.objects.get().status, "queued")
        self.work()
        self.later()
        self.order(ONE)
        self.accept("确认")
        self.work(mode="delivery")
        self.assertEqual(self.statuses(), ["executed"])


class NeedsCodeTests(QuickConfirmCase):
    def assert_code_only(self, draft, reason):
        summary = self.order(draft)
        self.assertNotIn("直接回复「确认」", summary)
        reply = self.say("确认")
        self.assertIn("这次没有执行", reply)
        self.assertIn(reason, reply)
        self.assertIn(f"确认码 {self.codes()[0]}", reply)
        self.assertEqual(self.statuses(), ["draft"])
        self.assertEqual(self.sent, [])

    def test_group_reminder_message(self):
        self.assert_code_only((INV, {"subAction": "notify_replenishment_group", "planIds": ["p1"]}), "群消息")

    def test_weekly_report_settings(self):
        self.assert_code_only((AUX, {"subAction": "update_new_product_weekly_report_config",
                                     "data": {"enabled": True, "sendWeekday": 4}}), "群消息")

    def test_batch_of_new_plans(self):
        self.assert_code_only((INV, {"subAction": "batch_create_plans", "warehouse": "广东仓", "items": [
            {"productCode": "A", "plannedQuantity": 1}, {"productCode": "B", "plannedQuantity": 2}]}), "批量")

    def test_batch_status_change(self):
        self.assert_code_only((INV, {"subAction": "update_plan_status", "planIds": ["p1", "p2"],
                                     "status": "cancelled"}), "批量")

    def test_order_on_stale_stock(self):
        self.assert_code_only((INV, {"subAction": "create_single_plan", "productCode": "A", "warehouse": "广东仓",
                                     "plannedQuantity": 1, "acknowledgeStale": True}), "过期库存")

    def test_not_a_business_action(self):
        self.assert_code_only(TODO, "非业务动作")

    def test_which_actions_take_one_word(self):
        plan = {"planId": "p"}
        direct = [
            {"subAction": "create_single_plan"}, {"subAction": "batch_create_plans", "items": [{}]},
            {"subAction": "update_plan_status", **plan}, {"subAction": "sync_plan_to_dingtalk", **plan},
            {"subAction": "update_guangdong_item"}, {"subAction": "update_guangdong_watchlist", "rows": [{}]},
            {"subAction": "create_product_line", "data": {"codes": ["A"]}},
            {"subAction": "update_cs_auto_analysis_settings", "data": {}},
            *({"subAction": action} for action in business_actions._KIND_ACTIONS["workflow_operation_action"]),
            {"subAction": "create_work_template", "data": {}}, {"subAction": "update_work_template", "data": {}},
        ]
        code_only = [
            {"subAction": "notify_replenishment_group", "planIds": ["p"]},
            {"subAction": "update_new_product_weekly_report_config", "data": {}},
            {"subAction": "batch_create_plans", "items": [{}, {}]},
            {"subAction": "update_plan_status", "planIds": ["p", "q"]},
            {"subAction": "update_guangdong_watchlist", "rows": [{}, {}]},
            {"subAction": "update_guangdong_supplier"}, {"subAction": "update_guangdong_category_rules"},
            {"subAction": "update_inventory_settings"}, {"subAction": "update_product_line", "data": {
                "codes": ["A", "B"]}},
            {"subAction": "create_single_plan", "acknowledgeStale": True}, {"subAction": "something_new"},
        ]
        for payload in direct:
            with self.subTest(payload):
                self.assertEqual(business_actions.why_code_only(payload), "")
        for payload in code_only:
            with self.subTest(payload):
                self.assertTrue(business_actions.why_code_only(payload))
        self.assertEqual(dingtalk_confirm.WORDS, ("确认", "取消"))
        with self.assertRaises(AiError):
            raise dingtalk_confirm.Refused("x")
