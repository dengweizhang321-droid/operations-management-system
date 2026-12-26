"""对抗性测试 B11：写备货表时电脑睡了很久，同一条计划不能写成两行。"""
from __future__ import annotations

import time
from unittest.mock import patch

from django.test import TestCase

from inventory.tests.fake_dingtalk import FakeTable
from inventory.tests.test_dingtalk_sync import make_plan


class SleptBetweenCheckAndCreateTests(TestCase):
    def sync_while_another_writes(self, asleep: float):
        """查完表、还没新建的时候睡过去；这期间别处把这一行写上了。"""
        fake = FakeTable()
        gateway, other = fake.gateway(), fake.gateway()
        plan = make_plan()
        real, seen = gateway._query_marker, []
        now = [time.time()]

        def query(*args, **options):
            found = real(*args, **options)
            if not seen:
                seen.append(1)
                other.sync(plan)
                now[0] += asleep
            return found

        with patch.object(gateway, "_query_marker", side_effect=query), \
                patch("time.time", side_effect=lambda: now[0]):
            record_id, outcome = gateway.sync(plan)
        return fake, record_id, outcome

    def test_after_a_long_gap_it_looks_again_before_creating(self):
        fake, record_id, outcome = self.sync_while_another_writes(700)
        self.assertEqual((len(fake.records), outcome), (1, "updated"))
        self.assertIn(record_id, fake.records)

    def test_without_a_gap_nothing_extra_is_asked(self):
        fake = FakeTable()
        gateway = fake.gateway()
        gateway.sync(make_plan())
        queries = [args for args in fake.commands if args[1:3] == ["record", "query"]]
        self.assertEqual(len(queries), 4)  # 和改之前一样：写前、写后各两次
