"""“新建备货计划并提交审批”在钉钉里的样子。库存写入服务用假的，钉钉收发走真实队列。"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.utils import timezone

from . import action_drafts, action_outcomes, business_actions, dingtalk, dingtalk_display, models as m, pi_full_auto
from . import replenishment_actions, replenishment_ticker, system_actions
from inventory import replenishment_submit
from .policy import AiError
from .project_models import AiConfirmedActionDraft
from .test_business_actions import INV
from .test_dingtalk_quick_confirm import QuickConfirmCase

PATH = "/api/inventory/replenishment/submissions"
ORDER = (INV, {
    "subAction": "submit_replenishment", "warehouse": "广东仓", "buyer": "张采购", "operatorName": "李运营",
    "department": "运营组", "planType": "日常备货", "orderDate": "2026-12-26",
    "items": [{"productCode": "A", "plannedQuantity": 38}, {"productCode": "B", "plannedQuantity": 21}],
})


# 反审第 16 轮列的、都不算本人要再备的说法。
NOT_ASKING_AGAIN = (
    '按建议给 P1 备 10 件，提交审批',
    '不要再备一次，P1 备 10 件就行',
    '别再备了',
    'P1 没有再备过，备 10 件提交审批',
    '这个货没再备过，备 10 件',
    '从来没再下过单，P1 备 10 件',
    'P1 不用再备一次',
    'P1 要不要再备一次？',
    'P1 再备一次行不行',
    'P1 再备一次可以吗',
    'P1 是否要再备一次',
    '要再备一次的话先告诉我，P1 备 10 件',
    '张三说再备一次，P1 备 10 件',
    '采购让我再备一次，你先看看 P1 备 10 件',
    '老板讲“再备一次”，P1 备 10 件',
    '系统提示说明“再备一次”，P1 备 10 件',
    '系统提示我写再备一次，P1 备 10 件',
    '如果驳回了就再备一次，P1 备 10 件',
    '万一不够再备一次，P1 先备 10 件',
    '不够的话再备 10 件，P1 先备 10 件',
    '先给 P1 备 10 件，再给 P2 备 5 件，提交审批',
    '先备 P1 10 件，再备 P2 5 件，提交审批',
    'P1 备 10 件，再下单 P2 5 件',
    '给 P1 备 10 件，然后再给张采购备注一下',
    '昨天已经再备过一次了，P1 备 10 件',
    '上周再备的那批到了，P1 备 10 件',
    'P1 再备一次是什么意思，P1 备 10 件',
    '防止重复下单，P1 备 10 件',
    '避免重复备货，P1 备 10 件',
    '检查有没有重复提交，P1 备 10 件',
    '有重复下单的提醒我，P1 备 10 件',
    '重复提交的跳过，P1 备 10 件',
    '有重复备货就停下，P1 备 10 件',
    '月底再备 10 件，P1 现在备 10 件',
    '明天再备一次，今天 P1 备 10 件',
    '下个月再下一批，P1 备 10 件',
    '到货了再备一次，P1 备 10 件',
    '卖完再备一次，P1 备 10 件',
    '再给我看看 P1 备货建议，然后备 10 件',
    '我怕再备一次，P1 备 10 件',
    '难道再备一次，P1 备 10 件',
    '谁让你再备一次的，P1 备 10 件',
    '为什么再备一次，P1 备 10 件',
    'P1 追加审批人张三，备 10 件',
    '追加备注：加急。P1 备 10 件',
    '(再备一次)是系统的话，P1 备 10 件',
    '【再备一次】P1 备 10 件',
    '> 确实要再备一次，请在指令里直接写：再备一次',
    '确实要再备一次，请在指令里直接写：再备一次',
    '刚才那句再备一次作废，P1 备 10 件',
    '再备一次的事先放一放，P1 备 10 件',
    '按建议给 P1 备 10 件',
    '不要重复',
    '不要重复提交',
    'P1 通过后再下单',
    '审批中，通过后再下单',
    '张三说“再备一次”，先别动',
    '他说再备一次',
    '张三说：再备一次',
    '要不要再备一次？',
    '能再备一次吗',
    '等到货了再备',
    '不用再备一次',
    '下次再备',
    '再备份一下表格',
    '“再备一次”是什么意思',
    '这条「追加 20 件」的消息是谁发的',
    '如果缺货就再备一次',
    '帮我看看有没有重复的',
    '再来一次',
    '老板发来：再备一次',
    '张三：再备一次',
    '采购要求再备一次',
    '再备一次，算了不要了',
    '先别，再备一次的事等通知',
    '如果没货，再备一次',
    '再备一次？',
    '那天我说要再备一次',
    '再备一次对吗',
    '再备一次 P1 会怎样',
    '再备一次的规则是什么',
    '老板让我再备一次',
    '张三叫再备一次',
)

# 反审第 18 轮：逗号隔开的问句、收回、条件和转述。
TAKEN_BACK_AFTER_A_COMMA = (
    "再备一次，可以吗",
    "再备一次，行不行",
    "再备一次，好吗",
    "再备一次，会怎样",
    "再备一次，是什么意思",
    "再备一次，说错了",
    "再备一次，我再想想",
    "再备一次，等我确认",
    "再备一次，老板说的",
    "再备一次，等到货",
    "再备一次，还是等等",
    "要再备一次，还是算了",
    "再备一次，这句话什么意思",
    "再备一次，开玩笑的",
    "再备一次，你觉得呢",
    "再备一次，先不急",
    "再备一次，但先别提交",
    "老板的意思，再备一次",
    "采购原话，再备一次",
    "老板说，再备一次",
    "他让我，再备一次",
    "要是不够，再备一次",
    "到货以后，再备一次",
    "下个月，再备一次",
    "要不，再备一次",
    "再备一次，不对",
    "再备一次，不行",
    "不能，再备一次",
    "别，再备一次",
    "不，再备一次",
    "没说要，再备一次",
    "再备一批，不需要",
    "别给 P1，再备一次",
    "是要再备一次还是不要",
    "再备一次、或者重新提交",
)


class FakeWriter:
    """库存写入服务的提交接口：只记下收到了什么。"""

    def __init__(self):
        self.calls, self.submitted, self.followups, self.acked = [], {}, [], []
        self.problems, self.notices, self.repeats = [], [], []
        self.answer = {"handled": False, "text": "", "followup": None}
        self.lose_submit, self.closed = False, ""

    def of(self, action):
        return [payload for payload in self.calls if payload["action"] == action]

    def __call__(self, payload):
        self.calls.append(payload)
        action = payload["action"]
        if action == "preview":
            rows = [{"productCode": row["productCode"], "productName": "货品" + row["productCode"],
                     "supplier": "供应商甲", "warehouse": row["warehouse"],
                     "plannedQuantity": row["plannedQuantity"]} for row in payload["rows"]]
            total = sum(row["plannedQuantity"] for row in rows)
            repeats = self.repeats
            problems = self.problems or ([] if payload.get("allowRepeat") else repeats)
            return {
                "ok": not problems, "problems": problems, "contentSha256": "a" * 64,
                "repeats": repeats, "reminders": getattr(self, "reminders", []),
                "totalQuantity": total, "rows": rows,
                "approvals": [{
                    "buyer": "张采购", "operator": "李运营", "warehouse": "广东仓", "supplier": "供应商甲",
                    "count": len(rows), "quantity": total, "mode": "click", "mainProductCode": rows[0]["productCode"],
                    "productCodes": [row["productCode"] for row in rows],
                }],
                "group": {"name": "志高/特睿思备货计划群", "robot": "志高助手", "mentions": ["张采购"]},
            }
        if action == "submit":
            self.submitted.setdefault(payload["sourceKey"], payload)
            if self.lose_submit:
                raise action_outcomes.mark_unknown(AiError("库存写入服务没有回应", "writer_timeout", 503))
            return {"ok": True, "submissionId": "s1", "importedCount": len(payload["rows"]), "planIds": []}
        if action == "status":
            found = payload["sourceKey"] in self.submitted
            return {"found": found, "status": "completed" if found else "",
                    "text": "这次备货已经提交过，没有再发起，也没有再发群。" if found else ""}
        if action == "reply":
            return self.answer
        if action == "followup":
            if self.closed:
                return {"lines": [self.closed], "closed": self.closed}
            return {"lines": ["影响：按“已发起”处理备货3021，只补发群消息，不会再发起审批。"]}
        if action == "followupRun":
            self.followups.append(payload)
            return {"text": "已按“已发起”处理，不会再发起审批。群消息发出后告诉你。"}
        if action == "tick":
            return {"enabled": True, "retryAfter": 60, "notices": self.notices}
        if action == "ack":
            self.acked.append((payload["submissionId"], payload["seq"]))
            return {"ok": True}
        raise AssertionError("unexpected " + action)


class SubmitCase(QuickConfirmCase):
    def setUp(self):
        super().setUp()
        self.writer = FakeWriter()
        for target in (replenishment_actions, replenishment_ticker):
            patcher = patch.object(target, "switches", return_value={"enabled": True, "systemLaunch": False})
            patcher.start()
            self.addCleanup(patcher.stop)

    def _request(self, method, base, path, principal, *, payload=None, query="", **kwargs):
        if path == PATH:
            return self.writer(payload)
        return super()._request(method, base, path, principal, payload=payload, query=query, **kwargs)

    def ordered(self, **where):
        return self.order(ORDER, **where)

    def confirm(self):
        return self.say(f"确认 {self.codes()[-1]}")


class SummaryTests(SubmitCase):
    def test_the_summary_says_what_goes_out_and_that_it_cannot_be_taken_back(self):
        summary = self.ordered()
        for expected in (
            "新建备货计划并提交审批",
            "影响：新建 2 条计划 → 写进备货表 → 发起 1 张审批 → 发 1 条群消息。审批和群消息发出后，系统收不回。",
            "发群时审批还没通过。之后被驳回，群消息也收不回。",
            "数量：2 个货品，共 59 件",
            "A 货品A｜38 件", "B 货品B｜21 件",
            "供应商甲，2 个货品，59 件。用 A 这一行发起，全部明细做成 1 张图附上",
            "发起人 李运营，要本人在备货表点“备货流程发起”",
            "由「志高助手」发到「志高/特睿思备货计划群」，@张采购",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, summary.replace("＠", "@"))
        self.assertNotIn("直接回复「确认」", summary)
        self.assertEqual((self.writer.of("submit"), self.statuses()), ([], ["draft"]))

    def again(self, words):
        return self.order((ORDER[0], {**ORDER[1], "allowRepeat": True}), words=words)

    def test_asking_for_the_same_goods_again_is_said_in_the_summary_and_carried_to_the_submit(self):
        self.writer.repeats = ["A（广东仓）：12-26 已随 备货3021 提交 38 件"]
        summary = self.again("A 38 件、B 21 件，再备一次")
        self.assertIn("⚠️ 这些货品已经备过（提交过审批或已有确认的计划），确认后会再备一次，数量加在一起", summary)
        self.assertIn("已随 备货3021 提交 38 件", summary)
        self.confirm()
        self.assertEqual([call["allowRepeat"] for call in self.writer.of("preview")[-1:]
                          + self.writer.of("submit")], [True, True])

    def test_an_older_unfinished_plan_is_mentioned_without_blocking(self):
        self.writer.reminders = ["A（广东仓）：另有未完成的计划 40 件"]
        self.assertIn("提醒：A（广东仓）：另有未完成的计划 40 件", self.order(ORDER, words="A 38 件、B 21 件"))
        self.assertEqual(self.statuses(), ["draft"])

    def test_the_flag_the_model_adds_by_itself_is_not_taken(self):
        self.writer.repeats = ["A（广东仓）：12-26 已随 备货3021 提交 38 件"]
        self.again("按建议给 A 备 38 件、B 备 21 件")
        self.assertEqual([call["allowRepeat"] for call in self.writer.of("preview")], [False])
        self.assertEqual((self.statuses(), self.writer.of("submit")), ([], []))

    def test_without_an_earlier_one_the_unasked_flag_changes_nothing(self):
        summary = self.again("按建议给 A 备 38 件、B 备 21 件")
        self.assertNotIn("再备一次", summary)
        self.confirm()
        self.assertEqual([call["allowRepeat"] for call in self.writer.of("submit")], [False])

    def test_only_a_clause_that_is_wholly_recognised_counts(self):
        for words in (
            "再备一次", "再备一次。", "请再备一次", "确实还要再备一次", "P1 再备一次", "再备一批",
            "给 P1 再备一次 10 件，提交审批", "驳回那张不用管，P1 再备一次 10 件", "按建议给 P1 备 10 件，再备一次",
            "这个不用验货，再备一次", "备 10 件，不走空运，再备一次", "麻烦再备一次 P1，等会儿我去点",
            "还要再备一次 P1，10件，备完提交审批", "P1、P2 各再备一次，提交审批。别的不变",
        ):
            with self.subTest(words=words):
                self.assertTrue(replenishment_actions.said_again(words))
        for words in (
            "再备 10 件", "P1 再备 10 件，提交审批", "追加 20 件", "P1 再下一单", "再来一批", "再订50件",
            "P1 加单 10 件", "P1 又要备 10 件", "可以重复提交，给P1备10件",
            "再备一次，不要了", "再备一次，还是不用了", "确实要再备一次，请回复再备一次", "",
        ):
            with self.subTest(words=words):
                self.assertFalse(replenishment_actions.said_again(words))

    def test_nothing_on_the_reviewers_list_gets_through(self):
        for words in NOT_ASKING_AGAIN:
            with self.subTest(words=words):
                self.assertFalse(replenishment_actions.said_again(words))

    def test_a_question_or_condition_beside_it_takes_it_back(self):
        for words in TAKEN_BACK_AFTER_A_COMMA:
            with self.subTest(words=words):
                self.assertFalse(replenishment_actions.said_again(words))

    def test_the_wider_block_list_keeps_ordinary_ones(self):
        for words in ("好的，再备一次", "不用管之前那次，再备一次", "前面那次照旧，再备一次", "没问题，再备一次",
                      "我知道，再备一次", "麻烦再备一次 P1，等会儿我去点"):
            with self.subTest(words=words):
                self.assertTrue(replenishment_actions.said_again(words))

    def test_without_being_asked_the_flag_is_off(self):
        self.ordered()
        self.confirm()
        self.assertEqual([self.writer.of("preview")[0]["allowRepeat"],
                          self.writer.of("submit")[0]["allowRepeat"]], [False, False])

    def test_a_bare_word_never_submits(self):
        self.ordered()
        reply = self.say("确认")
        self.assertIn("这次没有执行", reply)
        self.assertIn("发起审批", reply)
        self.assertEqual(self.writer.of("submit"), [])

    def test_what_cannot_be_submitted_is_said_before_there_is_anything_to_confirm(self):
        self.writer.problems = ["A：缺部门、下单日期", "B：是草稿，只能提交已确认的计划"]
        with self.assertRaisesMessage(AiError, "A：缺部门、下单日期"):
            self.draft(*ORDER)
        self.assertEqual(self.statuses(), [])

    def test_too_much_for_one_summary_is_refused_not_cut(self):
        items = [{"productCode": code, "plannedQuantity": 1, "notes": code * 190} for code in ("A", "B", "C")] * 6
        with self.assertRaisesMessage(AiError, "放不下完整摘要"):
            self.draft(INV, {**ORDER[1], "items": items})

    def test_the_web_cannot_draft_it(self):
        with self.assertRaisesMessage(AiError, "钉钉私聊"):
            action_drafts.create_draft(
                {"actionKind": INV, "title": "t", "sourceChannel": "web", "payload": dict(ORDER[1])}, self.a)
        self.assertEqual(self.writer.calls, [])


class ConfirmTests(SubmitCase):
    def test_the_code_starts_it_once_and_answers_started(self):
        self.ordered()
        reply = self.confirm()
        self.assertIn("已开始，做完在这里告诉你", reply)
        self.assertNotIn("执行状态", reply)
        (sent,) = self.writer.of("submit")
        draft = AiConfirmedActionDraft.objects.get()
        self.assertEqual(
            (sent["sourceKey"], sent["contentSha256"], sent["confirmerUserId"], len(sent["rows"])),
            (f"ai-act-{draft.id}", "a" * 64, "a", 2))
        again = self.confirm()
        self.assertIn("已经提交过，没有再发起，也没有再发群", again)
        self.assertEqual(len(self.writer.of("submit")), 1)

    def test_a_group_or_the_web_cannot_confirm_it(self):
        self.ordered(group=True)
        reply = self.say(f"@志高助手 确认 {self.codes()[-1]}", group=True)
        self.assertIn("私聊", reply)
        draft = AiConfirmedActionDraft.objects.get()
        with self.assertRaises(AiError):
            action_drafts.confirm_and_execute(
                {"action": "confirm", "id": draft.id, "expectedDigest": draft.payload_digest}, self.a)
        self.assertEqual((self.writer.of("submit"), self.statuses()), ([], ["draft"]))

    def test_a_lost_answer_is_looked_up_not_resent(self):
        self.ordered()
        self.writer.lose_submit = True
        first = self.confirm()
        self.assertIn("⚠️", first)
        self.writer.lose_submit = False
        again = self.confirm()
        self.assertIn("已经提交过", again)
        self.assertEqual((len(self.writer.of("submit")), self.statuses()), (1, ["executed"]))

    def test_full_authorization_still_cannot_skip_the_code(self):
        with patch.object(pi_full_auto, "is_operation_full_auto", return_value=True), \
                patch.object(action_drafts, "dispatch_action_payload") as write:
            with self.assertRaisesMessage(AiError, "钉钉私聊"):
                pi_full_auto.run_command(
                    "execute_inventory_plan_action", {**ORDER[1], "title": "备货"}, _operation(self.a), self.a, "r1")
        write.assert_not_called()


class ReplyTests(SubmitCase):
    def test_words_nothing_is_waiting_for_reach_the_model_as_usual(self):
        self.say("继续")
        self.assertEqual(self.asked, ["继续"])
        self.assertEqual([call["word"] for call in self.writer.of("reply")], ["continue"])

    def test_a_word_is_answered_by_the_writer_without_the_model(self):
        self.writer.answer = {"handled": True, "text": "好的，从没做完的地方接着做。", "followup": None}
        self.assertIn("接着做", self.say("继续。"))
        self.assertEqual(self.asked, [])

    def test_in_a_group_the_word_is_ordinary(self):
        self.say("@志高助手 继续", group=True)
        self.assertEqual(self.writer.of("reply"), [])

    def test_switched_off_the_word_is_ordinary(self):
        with patch.object(replenishment_actions, "switches", return_value={"enabled": False, "systemLaunch": False}):
            self.say("继续")
        self.assertEqual((self.writer.calls, self.asked), ([], ["继续"]))

    def test_sending_only_the_group_message_takes_a_code(self):
        self.writer.answer = {
            "handled": True, "text": "表里还没有链接。要按“已发起”处理，只补发群消息吗？",
            "followup": {"step": "declare_launched", "approvalId": 7},
        }
        reply = self.say("已经发起了")
        self.assertIn("只补发群消息吗", reply)
        self.assertIn("不会再发起审批", reply)
        self.assertIn(f"确认 {self.codes()[0]}", reply)
        self.assertIn("这次没有执行", self.say("确认"))
        self.assertEqual(self.writer.followups, [])
        self.assertIn("已按“已发起”处理", self.confirm())
        self.assertEqual(
            [(call["step"], call["approvalId"]) for call in self.writer.followups], [("declare_launched", 7)])


class NoticeTests(SubmitCase):
    def notify(self):
        draft = AiConfirmedActionDraft.objects.order_by("created_at").first()
        self.writer.notices = [{
            "submissionId": "s1", "sourceKey": f"ai-act-{draft.id}", "confirmedBy": self.a.email,
            "seq": 1, "kind": "completed", "text": "备货3021 的审批已发起，群消息已发",
        }]
        replenishment_ticker.tick_once(post=system_actions._signed_request_json, config_reader=lambda: self.config)

    def test_the_result_comes_back_to_the_same_private_chat_once(self):
        self.ordered()
        self.confirm()
        sent = len(self.outbox)
        self.notify()
        self.notify()
        self.work()
        self.assertEqual(len(self.outbox), sent + 1)
        self.assertIn("备货3021 的审批已发起，群消息已发", self.outbox[-1])
        self.assertEqual(self.writer.acked, [("s1", 1), ("s1", 1)])

    def test_after_a_notice_a_bare_word_no_longer_means_the_earlier_summary(self):
        self.ordered()
        self.confirm()
        self.order((INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1"]}), words="同步一下")
        self.notify()
        self.work()
        self.later()
        self.assertIn("这次没有执行", self.say("确认"))

    def test_a_notice_without_a_chat_to_go_to_stays_unacknowledged(self):
        self.ordered()
        self.confirm()
        self.config["groups"] = []  # 配置变了，旧会话不能再发
        self.notify()
        self.assertEqual(self.writer.acked, [])


def _operation(principal):
    import json as _json

    from . import pi_service
    from .pi_models import PiOperation, PiSession

    created = pi_service.create_session(
        {"clientRequestId": "req-submit-fa", "engine": "codex", "executionAuthorization": "full_auto"}, principal)
    return PiOperation.objects.create(
        id="pi-op-submit", session=PiSession.objects.get(pk=created["session"]["id"]),
        client_request_id="c-submit", request_digest="d", epoch=1, generation=1, seq=1, actor_role="admin",
        scope_json="null", payload_json=_json.dumps({"engine": "codex", "message": "建备货", "fullAuto": True}))

    def test_the_review_and_group_answers_reach_the_writer_with_the_number(self):
        self.writer.answer = {"handled": True, "text": "收到。", "followup": None}
        for words, word, number in (
            ("通知采购", "notify", ""), ("通知采购 备货3021。", "notify", "备货3021"),
            ("重新提交 备货3021", "resubmit", "备货3021"), ("取消 备货3021 的计划", "cancel_plans", "备货3021"),
            ("继续 备货3021", "continue", "备货3021"), ("继续 14：05。", "continue", "14:05"),
            ("群里有了", "group_sent", ""), ("群里没有 备货3021。", "group_missing", "备货3021"),
        ):
            with self.subTest(words=words):
                self.assertIn("收到", self.say(words))
                call = self.writer.of("reply")[-1]
                self.assertEqual((call["word"], call.get("number", "")), (word, number))
        self.assertEqual(self.asked, [])


class FollowupTests(SubmitCase):
    def test_each_step_needs_the_code_and_carries_the_draft_as_its_source(self):
        for step, why in (
            ("notify_purchase", "它会发群消息"), ("cancel_plans", "它一次取消整张审批的计划"),
            ("resubmit", "它会发起审批、发群消息"),
            ("resend_group", "它会发群消息"),
        ):
            with self.subTest(step=step):
                self.writer.followups.clear()
                self.writer.answer = {"handled": True, "text": "请看下面这份确认。",
                                      "followup": {"step": step, "approvalId": 7}}
                asked = self.say("重新提交 备货3021")
                self.assertIn("备货审批后续", asked)
                refused = self.say("确认")
                self.assertIn(why, refused)
                self.assertEqual(self.writer.followups, [])
                self.confirm()
                (sent,) = self.writer.followups
                draft = AiConfirmedActionDraft.objects.order_by("created_at").last()
                self.assertEqual((sent["step"], sent["approvalId"], sent["sourceKey"]), (step, 7, f"ai-act-{draft.id}"))


    def test_an_old_resend_code_says_it_is_settled_and_runs_nothing(self):
        self.writer.answer = {"handled": True, "text": "请看下面这份确认。",
                              "followup": {"step": "resend_group", "approvalId": 7}}
        self.say("群里没有")
        self.writer.closed = "群消息刚处理过，不用再确认"
        said = self.confirm()
        self.assertIn("群消息刚处理过，不用再确认", said)
        for words in ("稍后再确认", "重新下指令"):
            self.assertNotIn(words, said)
        self.assertEqual(self.writer.followups, [])


class ReviewNoticeTests(SubmitCase):
    def test_a_rejection_reminder_is_queued_back_to_the_private_chat(self):
        self.ordered()
        self.confirm()
        draft = AiConfirmedActionDraft.objects.get()
        notice = {"submissionId": "s1", "seq": 2, "kind": "review", "sourceKey": f"ai-act-{draft.id}",
                  "confirmedBy": self.a.email, "text": "备货3021 的审批被撤销（供应商甲，2 个货品，6 件）。"}
        self.assertTrue(replenishment_actions.queue_notice(notice, self.config))
        queued = m.AiDingTalkReceipt.objects.get(status="ready")
        self.assertIn("⚠️ 备货3021 的审批被撤销", queued.reply)


class MinimalSubmitDefaultsTests(SubmitCase):
    """极简打字默认补齐：仅作用于 submit_replenishment，冻结防跨天漂移，不影响普通建单。"""

    def setUp(self):
        super().setUp()
        self.resolved_operator = "邓伟章"
        self.auto_fill_brand = True
        self.auto_fill_sales = True
        original_writer = self.writer

        def smart_writer(payload):
            if payload["action"] == "preview":
                original_writer.calls.append(payload)
                rows_out = []
                auto_filled = []
                for row in payload["rows"]:
                    op = row.get("operatorName") or self.resolved_operator
                    brand = "志高" if self.auto_fill_brand else "特睿思"
                    sales30d = 0 if self.auto_fill_sales else 40
                    row_auto = []
                    if not row.get("operatorName") and op:
                        row_auto.append("operatorName")
                    if self.auto_fill_brand:
                        row_auto.append("brand")
                    if self.auto_fill_sales:
                        row_auto.append("sales30dQuantity")
                    rows_out.append({
                        "productCode": row["productCode"],
                        "productName": "货品" + row["productCode"],
                        "brand": brand,
                        "supplier": "华泉工厂",
                        "warehouse": row["warehouse"],
                        "buyer": row["buyer"],
                        "operatorName": op,
                        "plannedQuantity": row["plannedQuantity"],
                        "sales30dQuantity": sales30d,
                        "department": row["department"],
                        "planType": row["planType"],
                        "orderDate": row["orderDate"],
                        "requiresInspection": row["requiresInspection"],
                        "notes": row.get("notes") or "",
                    })
                    if row_auto:
                        auto_filled.append({
                            "productCode": row["productCode"],
                            "warehouse": row["warehouse"],
                            "fields": row_auto,
                            "values": {"brand": brand, "sales30dQuantity": sales30d, "operatorName": op},
                        })
                problems = list(original_writer.problems)
                for r in rows_out:
                    if not r["buyer"]:
                        problems.append(f"{r['productCode']}：缺采购")
                total = sum(r["plannedQuantity"] for r in rows_out)
                return {
                    "ok": not problems,
                    "problems": problems,
                    "repeats": [],
                    "reminders": [],
                    "autoFilled": auto_filled,
                    "contentSha256": "c" * 64,
                    "totalQuantity": total,
                    "rows": rows_out,
                    "approvals": [{
                        "buyer": rows_out[0]["buyer"],
                        "operator": rows_out[0]["operatorName"],
                        "warehouse": rows_out[0]["warehouse"],
                        "supplier": "华泉工厂",
                        "department": rows_out[0]["department"],
                        "requiresInspection": rows_out[0]["requiresInspection"],
                        "count": len(rows_out),
                        "quantity": total,
                        "mode": "click",
                        "mainProductCode": rows_out[0]["productCode"],
                        "productCodes": [r["productCode"] for r in rows_out],
                    }],
                    "group": {"name": "志高/特睿思备货计划群", "robot": "志高助手", "mentions": [rows_out[0]["buyer"]]},
                }
            return original_writer(payload)

        self.smart_writer = smart_writer

    def _request(self, method, base, path, principal, *, payload=None, query="", **kwargs):
        if path == PATH:
            return self.smart_writer(payload)
        return super()._request(method, base, path, principal, payload=payload, query=query, **kwargs)

    def test_minimal_input_auto_fills_all_defaults_and_freezes_into_draft_payload(self):
        fixed_now = datetime(2026, 12, 29, 23, 55, tzinfo=ZoneInfo("Asia/Shanghai"))
        minimal = (INV, {
            "subAction": "submit_replenishment",
            "buyer": "梁家明",
            "items": [{"productCode": "PJ-HQ-01", "plannedQuantity": 500, "expectedConsumptionDays": 60}],
        })
        with patch.object(replenishment_actions.timezone, "now", return_value=fixed_now):
            summary = self.order(minimal, words="PJ-HQ-01 备500 采购梁家明 预计消耗60天")

        for expected in (
            "自动补齐：",
            "仓库 广东仓",
            "部门 志高项目组",
            "下单日期 2026-12-29",
            "备货类型 常规备货",
            "默认不验货",
            "对应运营 邓伟章",
            "近30天销量无记录→按0填入",
            "ERP品牌为空→默认填志高",
            "品牌 志高（默认）",
            "近30天销量 0（无记录按0）",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, summary)

        draft = AiConfirmedActionDraft.objects.get()
        stored = json.loads(draft.payload_json)
        self.assertEqual(stored["warehouse"], "广东仓")
        self.assertEqual(stored["department"], "志高项目组")
        self.assertEqual(stored["orderDate"], "2026-12-29")
        self.assertEqual(stored["planType"], "常规备货")
        self.assertEqual(stored["operatorName"], "邓伟章")
        self.assertIs(stored["requiresInspection"], False)

        # Cross-midnight confirmation (2026-12-30 00:05): orderDate stays frozen at 2026-12-29 without drift!
        next_day = datetime(2026, 12, 30, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
        with patch.object(replenishment_actions.timezone, "now", return_value=next_day):
            reply = self.confirm()
        self.assertIn("已开始", reply)
        (sent,) = self.writer.of("submit")
        self.assertEqual(sent["rows"][0]["warehouse"], "广东仓")
        self.assertEqual(sent["rows"][0]["department"], "志高项目组")
        self.assertEqual(sent["rows"][0]["orderDate"], "2026-12-29")
        self.assertEqual(sent["rows"][0]["planType"], "常规备货")
        self.assertEqual(sent["rows"][0]["operatorName"], "邓伟章")
        self.assertIs(sent["rows"][0]["requiresInspection"], False)

    def test_user_overrides_take_effect_and_are_not_marked_as_auto_filled(self):
        self.auto_fill_brand = False
        self.auto_fill_sales = False
        custom = (INV, {
            "subAction": "submit_replenishment",
            "warehouse": "其他仓",
            "department": "自品牌项目组",
            "planType": "促销",
            "operatorName": "其他运营",
            "orderDate": "2026-12-31",
            "requiresInspection": True,
            "buyer": "梁家明",
            "items": [{"productCode": "P1", "plannedQuantity": 20, "expectedConsumptionDays": 30}],
        })
        summary = self.order(custom, words="按我指定参数备货")
        self.assertNotIn("自动补齐：", summary)
        self.assertIn("仓库 其他仓", summary)
        self.assertIn("部门 自品牌项目组", summary)
        self.assertIn("备货类型 促销", summary)
        self.assertIn("运营 其他运营", summary)
        self.assertIn("下单日期 2026-12-31", summary)
        self.assertIn("验货 需验货", summary)
        self.confirm()
        (sent,) = self.writer.of("submit")
        row = sent["rows"][0]
        self.assertEqual(
            (row["warehouse"], row["department"], row["planType"], row["operatorName"], row["orderDate"], row["requiresInspection"]),
            ("其他仓", "自品牌项目组", "促销", "其他运营", "2026-12-31", True),
        )

    def test_missing_buyer_is_never_guessed_and_ordinary_batch_create_plans_is_unchanged(self):
        # submit_replenishment without buyer still fails preview validation.
        with self.assertRaisesMessage(AiError, "缺采购"):
            self.draft(INV, {
                "subAction": "submit_replenishment",
                "items": [{"productCode": "P1", "plannedQuantity": 10, "expectedConsumptionDays": 30}],
            })
        # Ordinary batch_create_plans still requires warehouse and defaults planType to "常规".
        with self.assertRaisesMessage(AiError, "缺少入库仓库"):
            business_actions._creation_rows("batch_create_plans", {
                "items": [{"productCode": "P1", "plannedQuantity": 10}],
            })
        normal_rows = business_actions._creation_rows("batch_create_plans", {
            "warehouse": "广东仓",
            "items": [{"productCode": "P1", "plannedQuantity": 10}],
        })
        self.assertEqual(normal_rows[0]["planType"], "常规")
        self.assertEqual(normal_rows[0]["department"], "")
        self.assertIsNone(normal_rows[0]["orderDate"])


class Scale300AndThreeTierSummaryTests(SubmitCase):
    """300 款跨厂合单确认卡三档自适应、第 299 款防篡改、超限拒单与大列表折叠测试。"""

    def setUp(self):
        super().setUp()
        self.tamper_index: int | None = None
        self.tamper_qty: int = 999
        self.custom_suppliers: tuple[str, ...] = ("工厂A", "工厂B", "工厂C", "工厂D")
        original_writer = self.writer

        def multi_supplier_writer(payload):
            if payload["action"] == "preview":
                original_writer.calls.append(payload)
                rows_out = []
                auto_filled_out = []
                for idx, row in enumerate(payload["rows"]):
                    qty = self.tamper_qty if self.tamper_index == idx else row["plannedQuantity"]
                    sup = self.custom_suppliers[idx % len(self.custom_suppliers)]
                    out_row = {
                        "productCode": row["productCode"],
                        "productName": "货品" + row["productCode"],
                        "brand": "志高",
                        "supplier": sup,
                        "warehouse": row["warehouse"],
                        "buyer": row["buyer"],
                        "operatorName": row["operatorName"],
                        "department": row["department"],
                        "planType": row["planType"],
                        "orderDate": row["orderDate"],
                        "requiresInspection": row["requiresInspection"],
                        "plannedQuantity": qty,
                        "sales30dQuantity": 0 if idx in getattr(self, "auto_zero_sales_indices", set()) else 30,
                        "notes": row.get("notes") or "",
                    }
                    rows_out.append(out_row)
                    af_fields = []
                    if idx in getattr(self, "auto_zero_sales_indices", set()):
                        af_fields.append("sales30dQuantity")
                    if idx in getattr(self, "auto_brand_indices", set()):
                        af_fields.append("brand")
                    if af_fields:
                        auto_filled_out.append({
                            "productCode": row["productCode"],
                            "warehouse": row["warehouse"],
                            "fields": af_fields,
                            "values": {"brand": "志高", "sales30dQuantity": 0},
                        })
                total = sum(r["plannedQuantity"] for r in rows_out)
                groups = replenishment_submit.group_rows(rows_out)
                approvals = [
                    {
                        "buyer": g.buyer,
                        "operator": g.operator,
                        "warehouse": g.warehouse,
                        "supplier": g.supplier,
                        "suppliers": list(g.suppliers),
                        "department": g.department,
                        "requiresInspection": g.requires_inspection,
                        "count": len(g.rows),
                        "quantity": sum(int(r["plannedQuantity"]) for r in g.rows),
                        "mode": "click",
                        "mainProductCode": g.rows[0]["productCode"],
                        "productCodes": [r["productCode"] for r in g.rows],
                    }
                    for g in groups
                ]
                problems = list(original_writer.problems)
                sha = replenishment_actions.digest({"rows": rows_out})
                return {
                    "ok": not problems,
                    "problems": problems,
                    "contentSha256": sha,
                    "repeats": list(original_writer.repeats),
                    "reminders": list(getattr(original_writer, "reminders", [])),
                    "autoFilled": auto_filled_out,
                    "totalQuantity": total,
                    "rows": rows_out,
                    "approvals": approvals,
                    "group": {
                        "name": "志高/特睿思备货计划群",
                        "robot": "志高助手",
                        "mentions": list(dict.fromkeys(r["buyer"] for r in rows_out)),
                    },
                }
            return original_writer(payload)

        self.multi_writer = multi_supplier_writer

    def _request(self, method, base, path, principal, *, payload=None, query="", **kwargs):
        if path == PATH:
            return self.multi_writer(payload)
        return super()._request(method, base, path, principal, payload=payload, query=query, **kwargs)

    def _items(self, count: int, *, notes_at: dict[int, str] | None = None):
        notes_at = notes_at or {}
        return [
            {
                "productCode": f"P{i + 1:03d}",
                "plannedQuantity": 10,
                **({"notes": notes_at[i]} if i in notes_at else {}),
            }
            for i in range(count)
        ]

    def test_tier1_single_approval_cross_supplier_prints_supplier_headings(self):
        self.custom_suppliers = ("工厂A", "工厂B")
        summary = self.order((INV, {**ORDER[1], "items": self._items(2)}))
        self.assertIn("发起 1 张审批", summary)
        self.assertIn("工厂A：", summary)
        self.assertIn("工厂B：", summary)
        self.assertIn("工厂A、工厂B（共 2 家）", summary)

    def test_tier2_medium_batch_lists_all_items_compactly_with_digest_and_dynamic_pages(self):
        self.custom_suppliers = ("工厂A", "工厂B", "工厂C")
        items = self._items(85)
        draft = self.draft(INV, {**ORDER[1], "items": items})
        summary = draft.summary
        self.assertLessEqual(len(summary), 1800)
        self.assertIn("全部 85 款已锁定（核验码", summary)
        self.assertIn("全部明细做成 3 张图附上", summary)  # page_count(85) == 3
        self.assertIn("P001×10", summary)
        self.assertIn("P085×10", summary)

    def test_tier3_300_items_submits_all_300_and_detects_item_299_tampering(self):
        items = self._items(300, notes_at={5: "加急先发"})
        summary = self.order((INV, {**ORDER[1], "items": items}))
        draft = AiConfirmedActionDraft.objects.get()
        self.assertLessEqual(len(draft.summary), 1800)
        self.assertIn("共 300 款 3000 件已全量校验锁定（核验码", draft.summary)
        self.assertIn("全部明细做成 8 张图附上", draft.summary)  # page_count(300) == 8
        self.assertIn("加急先发", draft.summary)  # 非共享人工备注不折叠
        self.assertIn("发起 1 张审批", draft.summary)

        # 确认前第 299 款被篡改（位于档 3 折叠区间内）-> 核验码变化拦截执行！
        self.tamper_index = 298
        blocked = self.confirm()
        self.assertEqual(self.writer.of("submit"), [])
        self.assertNotIn("已开始", blocked)

        # 恢复正常后确认执行 -> 完整下发全部 300 行
        self.tamper_index = None
        summary2 = self.order((INV, {**ORDER[1], "items": items}))
        self.assertIn("确认", summary2)
        reply = self.confirm()
        self.assertIn("已开始", reply)
        (sent,) = self.writer.of("submit")
        self.assertEqual(len(sent["rows"]), 300)

    def test_301_items_refused_and_35_problems_truncated_and_many_repeats_folded(self):
        with self.assertRaisesMessage(AiError, "最多 300 个品项"):
            self.draft(INV, {**ORDER[1], "items": self._items(301)})

        self.writer.problems = [f"P{i:03d}：缺采购" for i in range(1, 36)]
        with self.assertRaises(AiError) as ctx:
            self.draft(INV, {**ORDER[1], "items": self._items(5)})
        self.assertIn("P030：缺采购", str(ctx.exception))
        self.assertNotIn("P031：缺采购", str(ctx.exception))
        self.assertIn("另有 5 条问题", str(ctx.exception))

        self.writer.problems = []
        self.writer.repeats = [f"P{i:03d}（广东仓）：12-26 已随 备货3021 提交 10 件" for i in range(1, 21)]
        self.writer.reminders = [f"P{i:03d}（广东仓）：另有未完成的计划 20 件" for i in range(1, 21)]
        summary = self.order((INV, {**ORDER[1], "allowRepeat": True, "items": self._items(20)}), words="再备一次")
        draft = AiConfirmedActionDraft.objects.get()
        self.assertLessEqual(len(draft.summary), 1800)
        self.assertIn("等共 20 项", draft.summary)

    def test_tier3_never_silently_folds_anomalous_row_business_fields(self):
        items = self._items(300)
        items[250]["expectedArrivalDate"] = "2029-12-31"
        items[250]["expectedConsumptionDays"] = 3650
        draft = self.draft(INV, {**ORDER[1], "items": items})
        self.assertLessEqual(len(draft.summary), 1800)
        self.assertIn("P251", draft.summary)
        self.assertIn("2029-12-31", draft.summary)
        self.assertIn("3650", draft.summary)

    def test_tier3_multi_approval_always_shows_non_shared_split_dimensions(self):
        self.custom_suppliers = tuple(f"工厂{i:02d}" for i in range(1, 16))
        items = self._items(300)
        items[299]["requiresInspection"] = True
        items[299]["department"] = "自品牌项目组"
        items[299]["warehouse"] = "京东自营实物仓"
        draft = self.draft(INV, {**ORDER[1], "items": items})
        self.assertLessEqual(len(draft.summary), 1800)
        self.assertIn("发起审批：2 张", draft.summary)
        self.assertIn("需验货", draft.summary)
        self.assertIn("自品牌项目组", draft.summary)
        self.assertIn("京东自营实物仓", draft.summary)

    def test_extreme_zero_note_300_item_cases_a_b_c_all_fit_summary_and_business_block(self):
        # Case A：1 张审批、20 家 22 字中文供应商名、20 字符编码、8 款自动补齐销量/品牌 + 重复/未完成提醒
        self.custom_suppliers = tuple(f"佛山市顺德区特睿思战略合作智能制造工厂第{i:02d}厂" for i in range(1, 21))
        self.auto_zero_sales_indices = set(range(8))
        self.auto_brand_indices = set(range(8))
        self.writer.repeats = [f"LONG-CODE-20261230-{i:02d}（广东仓）：12-26 已随 备货3021 提交 10 件" for i in range(1, 10)]
        self.writer.reminders = [f"LONG-CODE-20261230-{i:02d}（广东仓）：另有未完成的计划 20 件" for i in range(1, 10)]
        items_a = [{"productCode": f"LONG-CODE-20261230-{i:03d}", "plannedQuantity": 10} for i in range(1, 301)]
        self.order((INV, {**ORDER[1], "allowRepeat": True, "items": items_a}), words="再备一次")
        draft_a = AiConfirmedActionDraft.objects.order_by("-created_at").first()
        block_a = dingtalk_display.business_block(draft_a, "", False)
        self.assertLessEqual(len(draft_a.summary), 1800)
        self.assertLessEqual(len(block_a), 2600)
        self.assertEqual(len(self.codes()), 1)

        # Case B：1 张审批、12 家 35 字中文供应商名、46 字符编码
        self.auto_zero_sales_indices = set()
        self.auto_brand_indices = set()
        self.writer.repeats = []
        self.writer.reminders = []
        self.custom_suppliers = tuple(
            f"广东省佛山市顺德区容桂街道高新技术产业园特睿思核心协作智能家电总装制造有限公司第{i:02d}厂"[:35]
            for i in range(1, 13)
        )
        items_b = [{"productCode": f"ULTRA-LONG-SKU-IDENTIFIER-20261230-BATCH-{i:05d}", "plannedQuantity": 10} for i in range(1, 301)]
        draft_b = self.draft(INV, {**ORDER[1], "items": items_b})
        block_b = dingtalk_display.business_block(draft_b, "", False)
        self.assertLessEqual(len(draft_b.summary), 1800)
        self.assertLessEqual(len(block_b), 2600)

        # Case C：300 款跨 6 名采购拆 6 张审批、20 家供应商
        self.custom_suppliers = tuple(f"协作工厂{i:02d}" for i in range(1, 21))
        buyers = ("采购一", "采购二", "采购三", "采购四", "采购五", "采购六")
        items_c = [
            {"productCode": f"C{i:03d}", "plannedQuantity": 10, "buyer": buyers[i % 6]}
            for i in range(1, 301)
        ]
        draft_c = self.draft(INV, {**ORDER[1], "items": items_c})
        block_c = dingtalk_display.business_block(draft_c, "", False)
        self.assertLessEqual(len(draft_c.summary), 1800)
        self.assertLessEqual(len(block_c), 2600)
        self.assertIn("发起审批：6 张", draft_c.summary)
        for buyer in buyers:
            self.assertIn(buyer, draft_c.summary)

    def test_web_batch_create_plans_over_200_rejected_at_validation_without_failed_draft(self):
        before = AiConfirmedActionDraft.objects.count()
        items_201 = [{"productCode": f"W{i:03d}", "plannedQuantity": 5} for i in range(201)]
        with self.assertRaisesMessage(AiError, "最多 200 条"):
            action_drafts._validate_kind_payload(INV, {
                "subAction": "batch_create_plans",
                "warehouse": "广东仓",
                "items": items_201,
            })
        self.assertEqual(AiConfirmedActionDraft.objects.count(), before)

    def test_confirmed_reply_shows_long_wait_message_above_40_plans(self):
        small_item = {"id": "d1", "receipt": {"result": {"subAction": "submit_replenishment", "planIds": ["p"] * 40}}}
        large_item = {"id": "d2", "receipt": {"result": {"subAction": "submit_replenishment", "planIds": ["p"] * 41}}}
        self.assertIn("大约几分钟", replenishment_actions.confirmed_reply(small_item, "1234", {}, self.a))
        reply_large = replenishment_actions.confirmed_reply(large_item, "1234", {}, self.a)
        self.assertIn("共 41 个货品", reply_large)
        self.assertIn("需要较长时间", reply_large)

    def test_tier3_always_exposes_plain_majority_mode_values_even_under_k0_collapse(self):
        # 20 家 22 字中文厂名压迫 Tier 3 退化到 k=0 / supplier_cap 收敛：
        # 第 1 款正常，第 2–300 款均为高危众数值，两者都必须显式出现在摘要中，不得静默隐身！
        self.custom_suppliers = tuple(f"佛山市顺德区特睿思战略合作智能制造工厂第{i:02d}厂" for i in range(1, 21))
        items = [
            {
                "productCode": "P001",
                "plannedQuantity": 10,
                "planType": "常规备货",
                "expectedArrivalDate": "2027-01-10",
                "expectedConsumptionDays": 30,
            },
            *[
                {
                    "productCode": f"P{i:03d}",
                    "plannedQuantity": 10,
                    "planType": "特批清仓备货",
                    "expectedArrivalDate": "2099-12-31",
                    "expectedConsumptionDays": 3650,
                }
                for i in range(2, 301)
            ],
        ]
        draft = self.draft(INV, {**ORDER[1], "items": items})
        block = dingtalk_display.business_block(draft, "", False)
        self.assertLessEqual(len(draft.summary), 1800)
        self.assertLessEqual(len(block), 2600)
        for must_show in ("其余普通货品相同：", "特批清仓备货", "2099-12-31", "3650", "P001", "2027-01-10", "30"):
            with self.subTest(must_show=must_show):
                self.assertIn(must_show, draft.summary)
