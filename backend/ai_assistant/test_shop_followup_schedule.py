"""``shop_followup`` 定时模式端到端：调度 → 签名调检查接口 → 发送 → 回执。

跨模块取数是假的，其余（签名、接口、运营事务表、调度状态机）都走真实代码。
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from workflow import shop_followup_config, shop_followup_views
from workflow.models import ShopFollowupIssue, ShopFollowupNotice, WorkflowOperationsWriteAuthority
from workflow.tests.test_shop_followup import STORE, make_facts, only

from . import dingtalk_schedules as schedules, dingtalk_settings, models as m, provider, shop_followup
from . import test_stage2_3_drafts_and_schedules as stage  # 只借夹具，不重复收集它的用例。

ROUTES = {
    ("POST", "/api/workflow/shop-followup/check"): shop_followup_views.check,
    ("POST", "/api/workflow/shop-followup/settle"): shop_followup_views.settle,
}


def _facts(_shops, as_of, _top, _principal):
    check_date = as_of + timedelta(days=1)
    return {STORE: make_facts(check_date, jd=lambda day: 700_000 if (check_date - day).days <= 7 else 1_000_000)}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ShopFollowupScheduleTests(TestCase):
    user = stage.Stage23DeterministicSchedulesTests.user
    _create_and_queue = stage.Stage23DeterministicSchedulesTests._create_and_queue

    def setUp(self):
        stage.Stage23DeterministicSchedulesTests.setUp(self)
        WorkflowOperationsWriteAuthority.objects.filter(id=1).update(status="postgres")
        self.enterContext(only(STORE))
        self.enterContext(patch("workflow.shop_followup_reads.read_all", side_effect=_facts))
        # 运行日期是真实日期，日期表会随日期改变结果。
        self.enterContext(patch("workflow.shop_followup_config.calendar_skips",
                                return_value={"mom": [], "yoy": [], "warnings": []}))
        self.enterContext(patch("ai_assistant.system_actions.urllib.request.urlopen",
                                side_effect=stage._route_map(self.rf, ROUTES)))
        self.reader = lambda: dingtalk_settings.effective(self.config)

    def run_once(self, sender):
        _item, queued = self._create_and_queue("shop_followup", hour=13)
        schedules.step(self.reader, sender)
        return m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])

    def test_unusable_config_is_sent_instead_of_failing_quietly(self):
        sender = Mock(side_effect=stage._accepted_delivery)
        error = shop_followup_config.FollowupConfigError("配置文件 shop-followup.json 读不出来")
        with patch("workflow.shop_followup_config.load", side_effect=error):
            run = self.run_once(sender)
        self.assertEqual((run.status, run.error_code), ("sent", ""), run.stage_details_json)
        self.assertIn("今天没有检查任何店", sender.call_args.args[1])

    def test_a_misconfigured_shop_is_not_read(self):
        broken = {"storeKey": "tmall-lili", "platform": "天猫", "shopName": "天猫-丽力", "configError": "写错了"}
        real, asked = shop_followup_config.load, []

        def load():
            config = real()
            return {**config, "shops": [*config["shops"], broken]}

        def read(shops, *args):
            asked.extend(shop["storeKey"] for shop in shops)
            return _facts(shops, *args)

        sender = Mock(side_effect=stage._accepted_delivery)
        with patch("workflow.shop_followup_config.load", load), \
                patch("workflow.shop_followup_reads.read_all", side_effect=read):
            self.run_once(sender)
        self.assertEqual(asked, [STORE])
        self.assertIn("天猫-丽力：配置写错，今天没查。写错了", sender.call_args.args[1])

    def test_new_issue_is_sent_without_a_model_and_is_settled_then_stays_quiet(self):
        sender = Mock(side_effect=stage._accepted_delivery)
        with patch.object(provider, "turn", side_effect=AssertionError("不调用模型")):
            run = self.run_once(sender)
        self.assertEqual((run.status, run.error_code), ("sent", ""), run.stage_details_json)
        content = sender.call_args.args[1]
        self.assertIn("小结：变化最大的是访客，降 30%，先看流量入口。", content)
        self.assertNotIn("AI 写", content)
        self.assertEqual(run.analysis_status, "not_required")
        self.assertEqual(ShopFollowupNotice.objects.get().status, "sent")
        issue = ShopFollowupIssue.objects.get()
        self.assertIsNotNone(issue.notified_at)
        self.assertEqual(issue.first_evidence["summary"], "变化最大的是访客，降 30%，先看流量入口。")

        sender.reset_mock()
        quiet = self.run_once(sender)
        self.assertEqual(quiet.error_code, "schedule_no_alerts")
        sender.assert_not_called()

    def test_failed_delivery_is_sent_again(self):
        failed = self.run_once(Mock(side_effect=RuntimeError("send failed")))
        self.assertEqual(failed.status, "failed", failed.stage_details_json)
        self.assertEqual(ShopFollowupNotice.objects.get().status, "prepared")
        self.assertIsNone(ShopFollowupIssue.objects.get().notified_at)
        again = self.run_once(Mock(side_effect=stage._accepted_delivery))
        self.assertEqual(again.status, "sent", again.stage_details_json)
        self.assertEqual(list(ShopFollowupNotice.objects.order_by("attempt").values_list("status", flat=True)),
                         ["not_sent", "sent"])

    def test_run_interrupted_before_sending_is_reported_as_not_sent(self):
        _item, queued = self._create_and_queue("shop_followup", hour=13)
        other = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        for delivery, reported in (("not_required", "failed"), ("unknown", "unknown")):
            m.AiDingTalkScheduleRun.objects.filter(pk=other.pk).update(status="unknown", delivery_status=delivery,
                                                                       scheduled_at=timezone.now())
            self.assertEqual(shop_followup._deliveries(SimpleNamespace(id="current")),
                             [{"runId": other.pk, "status": reported}])
