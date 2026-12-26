"""用过一次以后还要能退回到上一版结构：先删“已提交审批”的记录，旧限制才装得回去。"""
from __future__ import annotations

import unittest

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase


BEFORE, AFTER = ("inventory", "0024_plan_evidence"), ("inventory", "0025_replenishment_submissions")


# SQLite 不能在事务里改表结构；在 PostgreSQL 里整个演练随用例回滚，不影响别的用例。
@unittest.skipUnless(connection.vendor == "postgresql", "需要 PostgreSQL")
class RollbackRehearsalTests(TestCase):
    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate([target])
        return MigrationExecutor(connection).loader.project_state([target]).apps

    def test_it_goes_back_after_being_used_and_keeps_the_other_history(self):
        apps = self.migrate(AFTER)
        events = apps.get_model("inventory", "PlanEvent").objects
        for action in ("confirmed", "submitted"):
            events.create(plan_id="plan-1", action=action, actor="op@example.invalid")
        old = self.migrate(BEFORE)
        self.assertEqual(
            list(old.get_model("inventory", "PlanEvent").objects.values_list("action", flat=True)), ["confirmed"])
        self.assertNotIn("replenishment_submissions", connection.introspection.table_names())
        self.migrate(AFTER)
        self.assertIn("replenishment_submissions", connection.introspection.table_names())
