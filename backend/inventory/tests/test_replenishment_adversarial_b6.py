"""对抗性测试 B6：同一分钟下了两次备货、都停在排到编号之前，“继续”要能指明哪一次。"""
from __future__ import annotations

import re

from ai_assistant.replenishment_actions import _understood
from inventory import replenishment_run as run
from inventory.models import ReplenishmentSubmission
from inventory.tests.test_replenishment_review_round14 import Case


class SameMinuteTests(Case):
    def test_each_one_has_a_name_that_picks_only_it(self):
        first = self.submit(self.plans("P1"))
        second = self.submit(self.plans("P2"))
        at = first.created_at.replace(second=5, microsecond=0)
        for offset, submission in enumerate((first, second)):
            ReplenishmentSubmission.objects.filter(id=submission.id).update(
                created_at=at.replace(second=5 + offset), status="stopped", error="钉钉请求超时")
        listed = self.said("continue")["text"]
        names = re.findall(r"· (\d{2}:\d{2}[^：]*)：", listed)
        self.assertEqual(len(set(names)), 2, listed)
        picked = re.search(r"回复“继续 ([^”]+)”", listed)[1]
        word, number = _understood(f"继续 {picked}")
        self.assertEqual((word, number), ("continue", picked))
        self.assertIn(picked, self.said("continue", number)["text"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("running", "stopped"))
        # 另一次还是原来那个叫法，不会因为前一次走开了就换名字。
        other = next(name for name in names if name != picked)
        self.assertIn(other, self.said("continue", other)["text"])

    def test_the_bare_time_lists_both_again(self):
        first = self.submit(self.plans("P1"))
        second = self.submit(self.plans("P2"))
        at = first.created_at.replace(second=5, microsecond=0)
        for offset, submission in enumerate((first, second)):
            ReplenishmentSubmission.objects.filter(id=submission.id).update(
                created_at=at.replace(second=5 + offset), status="stopped", error="钉钉请求超时")
        bare = f"{at.astimezone(run.SHANGHAI):%H:%M}"
        self.assertIn("有 2 次备货停着", self.said("continue", bare)["text"])
