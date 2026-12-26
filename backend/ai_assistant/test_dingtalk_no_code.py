"""A draft whose code no DingTalk message carried can only be confirmed on the web page."""
from unittest.mock import patch

from . import action_drafts, dingtalk_schedules as schedules
from .project_models import AiConfirmedActionDraft
from .test_dingtalk_quick_confirm import TODO, QuickConfirmCase

LONG_MAIL = ("dingtalk_mail_draft", {"to": "boss@example.invalid", "subject": "周报", "content": "正" * 5000})
EXCLUSIONS = [{
    "platform": "京东", "shopName": "志高旗舰店", "businessDate": "2026-12-25", "code": f"sku-{index}",
    "triggerSource": "jackyun_flag",
} for index in range(3)]
DISPATCH = "ai_assistant.action_drafts.dispatch_action_payload"


class NoCodeDraftTests(QuickConfirmCase):
    def codes_given(self, *codes):
        return patch.object(action_drafts, "_generate_confirm_code", side_effect=list(codes))

    def assert_web_only(self, code, title_word):
        """「确认」 names the draft without a code, the code runs nothing, the web page still can."""
        listed = self.say("确认")
        self.assertIn(title_word, listed)
        self.assertNotIn(code, listed)
        self.assertNotIn("确认码 ", listed)
        self.assertIn("网页", listed)
        with patch(DISPATCH) as dispatched:
            refused = self.say(f"确认 {code}")
        dispatched.assert_not_called()
        self.assertIn("未找到确认码", refused)
        row = AiConfirmedActionDraft.objects.get(status="draft")
        with patch(DISPATCH, return_value=({"ok": True}, None)) as dispatched:
            done = action_drafts.confirm_and_execute(
                {"action": "confirm", "id": row.id, "expectedDigest": row.payload_digest}, self.a)
        dispatched.assert_called_once()
        self.assertEqual(done["item"]["status"], "executed")

    def test_a_long_mail_draft_never_hands_out_its_code(self):
        # The model may repeat a code it saw: that is not the system showing the draft.
        self.model_reply = "草稿好了，确认码 ABCD。"
        with self.codes_given("ABCD"):
            reply = self.order(LONG_MAIL)
        self.assertIn("这里不给确认码", reply)
        self.assert_web_only("ABCD", "邮件")

    def test_drafts_left_out_of_the_list_have_no_code(self):
        todos = [("dingtalk_todo_draft", {"title": f"跟进到货{index}"}) for index in range(6)]
        with self.codes_given("AAA2", "AAA3", "AAA4", "AAA5", "AAA6", "AAA7"):
            reply = self.order(*todos)
        self.assertIn("另有 1 条", reply)
        self.assertEqual(self.codes(), ["AAA2", "AAA3", "AAA4", "AAA5", "AAA6", ""])
        listed = self.say("确认")
        self.assertIn("跟进到货5", listed)
        self.assertNotIn("AAA7", listed)

    def test_a_shown_draft_keeps_its_code(self):
        with self.codes_given("ABCD"):
            self.order(TODO)
        self.assertEqual(self.codes(), ["ABCD"])

    def push(self, lines):
        with self.codes_given("ABCD"):
            item = schedules._create_schedule_draft(
                action_kind="netshop_exclusion_draft", title="异常剔除草稿 · 志高旗舰店",
                summary="\n".join(["明细行"] * lines), payload={"exclusions": EXCLUSIONS}, principal=self.a)
        return schedules._compose_push(["【网店异常订单自动扫描】"], [item])

    def test_a_scheduled_push_without_the_code_leaves_none_to_use(self):
        content = self.push(1500)
        self.assertIn("这里不给确认码", content)
        self.assertNotIn("ABCD", content)
        self.assert_web_only("ABCD", "异常剔除草稿")

    def test_a_scheduled_push_that_shows_the_draft_keeps_its_code(self):
        content = self.push(3)
        self.assertIn("确认 ABCD", content)
        self.assertEqual(self.codes(), ["ABCD"])

    def test_a_draft_that_already_has_no_code_is_never_shown_with_an_empty_one(self):
        content = schedules._compose_push([], [{"title": "异常剔除草稿", "summary": "明细行", "confirmCode": ""}])
        self.assertIn("这里不给确认码", content)
        self.assertNotIn("确认码：）", content)

    def test_drafts_of_a_scheduled_report_that_lists_none_have_no_code(self):
        with self.codes_given("ABCD"):
            item = action_drafts.create_draft({
                "actionKind": "dingtalk_todo_draft", "title": "跟进到货", "payload": {"title": "跟进到货"},
                "sourceChannel": "dingtalk"}, self.a)["item"]
        schedules._withhold_answer_codes({"draftIds": [item["id"]]})
        self.assertEqual(self.codes(), [""])
