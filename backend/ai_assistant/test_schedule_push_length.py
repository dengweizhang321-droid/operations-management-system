"""A long scheduled push never loses a confirm code, and never offers one under a shortened summary."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings

from . import dingtalk, dingtalk_schedules as schedules, system_actions, tests
from .project_models import AiConfirmedActionDraft

EXCLUSION = {
    "title": "异常剔除草稿 · 京东 志高旗舰店 2026-12-25（1条）",
    "summary": "触发来源：jackyun_flag；扣减销售额 199.00 元，扣减推广花费 0.00 元。",
    "payload": {"exclusions": [{
        "platform": "京东", "shopName": "志高旗舰店", "businessDate": "2026-12-25", "code": "sku-1",
        "triggerSource": "jackyun_flag",
    }]},
}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class SchedulePushLengthTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("boss@example.invalid", "admin", None)

    def push(self, mode):
        row = SimpleNamespace(execution_mode=mode, prompt="")
        run = SimpleNamespace(scheduled_at=datetime(2026, 12, 26, 9, 15, tzinfo=ZoneInfo("Asia/Shanghai")))
        content = schedules._run_deterministic_schedule(row, run, self.admin, lambda: None)[2]
        # What the channel delivers: plain_reply would cut anything longer than 3000 characters.
        self.assertLessEqual(len(content), 3000)
        self.assertNotIn("回复较长，已截断", content)
        return content

    def test_a_long_link_report_keeps_the_exclusion_code(self):
        report = {"shouldNotify": True, "digestText": "断链明细一行\n" * 500, "counts": {}}
        with patch.object(system_actions, "run_ops_jackyun_link_check", return_value=report), \
                patch.object(system_actions, "scan_netshop_exclusions", return_value={"drafts": [EXCLUSION]}):
            text = self.push("ops_jackyun_link_check")
        draft = AiConfirmedActionDraft.objects.get()
        self.assertIn(f"确认 {draft.confirm_code}", text)
        self.assertIn(draft.summary, text)
        self.assertIn("这里只显示开头", text)

    def replenishment(self, summary):
        summary_result = {
            "locked": False, "canDispatch": True, "asOfDate": "2026-12-26", "summaryText": summary,
            "items": [{"skuCode": "S", "productCode": "P", "plannedQuantity": 1}], "payloadSha256": "f" * 64,
        }
        with patch.object(system_actions, "fetch_replenishment_summary", return_value=summary_result):
            text = self.push("inventory_replenishment_summary")
        return text, AiConfirmedActionDraft.objects.get()

    def test_a_summary_that_fits_is_shown_whole_with_its_code(self):
        summary = "备货明细一行\n" * 200 + "最后一行"
        text, draft = self.replenishment(summary)
        self.assertIn(f"确认 {draft.confirm_code}", text)
        self.assertIn("最后一行", text)
        # The web card shows the same whole text.
        self.assertIn("最后一行", draft.summary)

    def test_a_summary_that_does_not_fit_gets_no_code_and_says_so(self):
        text, draft = self.replenishment("备货明细一行\n" * 600)
        # The code was never sent, so it is withdrawn: only the web page can confirm.
        self.assertEqual(draft.confirm_code, "")
        self.assertNotIn("确认 ", text)
        for word in ("这里不给确认码", "网页", "备货明细一行"):
            self.assertIn(word, text)
        self.assertEqual(draft.status, "draft")

    def test_drafts_made_by_a_scheduled_analysis_are_listed_under_it(self):
        created = schedules._create_schedule_draft(
            action_kind="netshop_exclusion_draft", title=EXCLUSION["title"], summary=EXCLUSION["summary"],
            payload=EXCLUSION["payload"], principal=self.admin)
        answer = {"reply": "分析结论一行\n" * 700, "draftIds": [created["id"]]}
        text = dingtalk.plain_reply(schedules._with_answer_drafts(answer["reply"], answer, self.admin))
        self.assertLessEqual(len(text), 3000)
        self.assertIn(f"确认 {created['confirmCode']}", text)
        self.assertEqual(schedules._with_answer_drafts("短结论", {"draftIds": []}, self.admin), "短结论")
