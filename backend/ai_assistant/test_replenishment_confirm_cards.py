"""合入确认卡分支以后，它的规则对备货提交一样生效。"""
from __future__ import annotations

from . import action_drafts, action_outcomes
from .project_models import AiConfirmedActionDraft
from .test_business_actions import INV
from .test_replenishment_actions import ORDER, SubmitCase


class ConfirmCardRuleTests(SubmitCase):
    def draft(self):
        return AiConfirmedActionDraft.objects.order_by("created_at").last()

    def long_order(self, letter):
        return (INV, {**ORDER[1], "items": [
            {"productCode": f"{letter}{number:02d}-" + "X" * 36, "plannedQuantity": 3} for number in range(12)]})

    def test_a_summary_that_does_not_fit_in_the_message_gives_no_code(self):
        reply = self.order(self.long_order("P"), self.long_order("Q"))
        first, second = AiConfirmedActionDraft.objects.order_by("created_at")
        self.assertIn(f"确认 {first.confirm_code}", reply)
        self.assertNotIn(f"确认 {second.confirm_code}", reply)
        self.assertEqual((first.status, second.status), ("draft", "rejected"))
        self.say(f"确认 {second.confirm_code}")
        self.assertEqual(self.writer.of("submit"), [])

    def test_a_reply_that_did_not_go_out_leaves_no_code_to_be_listed(self):
        self.reply_fails = True
        self.accept("帮我办")
        self.orders["帮我办"] = [ORDER]
        self.work()
        self.later()
        self.reply_fails = False
        listed = self.say("确认")
        code = self.draft().confirm_code
        self.assertTrue(code)
        self.assertNotIn(code, listed)
        self.assertIn("请重新下指令", listed)
        self.assertNotIn("网页", listed)  # 备货提交网页上确认不了
        self.assertEqual(self.writer.of("submit"), [])

    def test_an_unsure_result_is_not_called_a_failure_and_can_be_looked_up(self):
        self.ordered()
        code = self.draft().confirm_code
        self.writer.lose_submit = True
        first = self.confirm()
        self.assertIn("结果不确定", first)
        self.assertIn(f"确认 {code}", first)
        for words in ("执行未完成", "执行失败", "没有执行"):
            self.assertNotIn(words, first)
        bare = self.say("确认")
        self.assertIn("还不确定", bare)
        self.assertIn(f"确认 {code}", bare)

    def test_ordering_the_same_goods_again_by_name_still_goes_through(self):
        self.ordered()
        self.confirm()
        self.writer.repeats = ["A（广东仓）：12-26 已随 备货3021 提交 38 件"]
        summary = self.order((ORDER[0], {**ORDER[1], "allowRepeat": True}), words="A 38 件、B 21 件，再备一次")
        self.assertIn("内容相同的操作在", summary)
        code = self.draft().confirm_code
        self.assertIn(f"确认 {code}", summary)
        self.assertIn("已开始", self.say(f"确认 {code}"))
        self.assertEqual([call["allowRepeat"] for call in self.writer.of("submit")], [False, True])

    def test_remarks_and_product_names_do_not_make_it_another_order(self):
        plain = action_outcomes.content_digest("inventory_plan_action", ORDER[1])
        dressed = {**ORDER[1], "notes": "加急", "items": [
            {**item, "productName": "某某", "notes": "尽快"} for item in reversed(ORDER[1]["items"])]}
        self.assertEqual(action_outcomes.content_digest("inventory_plan_action", dressed), plain)
        # 只建计划和建计划并提交审批是两件事。
        only_plans = {**ORDER[1], "subAction": "batch_create_plans"}
        self.assertNotEqual(action_outcomes.content_digest("inventory_plan_action", only_plans), plain)

    def test_the_web_card_is_not_reachable_without_the_code(self):
        self.ordered()
        action_drafts.withhold_codes([self.draft().id])
        listed = self.say("确认")
        self.assertIn("请重新下指令", listed)
        self.assertNotIn("网页", listed)
        self.assertEqual(self.writer.of("submit"), [])

    def with_notes(self, notes):
        return (INV, {**ORDER[1], "items": [{**item, "notes": notes} for item in ORDER[1]["items"]]})

    def test_a_replaced_draft_is_said_so_and_its_code_points_to_the_new_one(self):
        reply = self.order(self.with_notes("发深圳"), self.with_notes("发广州"))
        first, second = AiConfirmedActionDraft.objects.order_by("created_at")
        self.assertEqual((first.status, second.status), ("rejected", "draft"))
        self.assertIn("刚才那张内容相同的已作废，以这张为准", reply)
        self.assertIn("这张已被新的取代，请用新的确认码", self.say(f"确认 {first.confirm_code}"))
        self.assertEqual(self.writer.of("submit"), [])
        self.assertIn("已开始", self.say(f"确认 {second.confirm_code}"))

    def test_a_single_draft_says_nothing_about_replacing(self):
        self.assertNotIn("已作废", self.order(ORDER))
