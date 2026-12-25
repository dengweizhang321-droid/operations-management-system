"""回退版：``shop_followup`` 任务保留但什么都不做。"""
from __future__ import annotations

from django.test import SimpleTestCase

from . import dingtalk_schedules as schedules, shop_followup


class DisabledShopFollowupTests(SimpleTestCase):
    def test_mode_stays_deterministic_and_sends_nothing(self):
        self.assertIn(shop_followup.MODE, schedules.DETERMINISTIC_EXECUTION_MODES)
        code, facts, content, attachment, extra = schedules._run_deterministic_schedule(
            type("Row", (), {"execution_mode": shop_followup.MODE})(),
            type("Run", (), {"scheduled_at": __import__("datetime").datetime.now().astimezone()})(), None, None)
        self.assertEqual((code, content, attachment, extra), ("shop_followup_disabled", "", None, {}))
        self.assertTrue(facts["disabled"])
