"""30-day success rates: what counts as a first or a final success."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from workflow.automation_models import AutomationAttempt, AutomationLogicalRun
from workflow.autoimport import load_rules
from workflow.import_chain_status import BEIJING
from workflow.import_chain_success import read_success_rates

TODAY = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 22, 0, tzinfo=BEIJING)


class SuccessRateTests(TestCase):
    def add(self, day, status, outcome, errors, *, open_last=False, rule_key="tmall-yijiu-daily",
            wait=61, reason=""):
        rule = next(rule for rule in load_rules() if rule["ruleKey"] == rule_key)
        run = AutomationLogicalRun.objects.create(
            chain_key=rule["chain"], subject_key=rule["accountKey"], plan_date=day, business_range={},
            trigger_source="schedule", overall_status=status,
            plan_summary={"ruleKey": rule_key, "finalOutcome": outcome, "retry": dict(rule["retry"]), "needsHumanReason": reason})
        for index, error in enumerate(errors):
            last_open = open_last and index == len(errors) - 1
            at = NOW - timedelta(minutes=wait * (len(errors) - index))
            AutomationAttempt.objects.create(
                logical_run=run, native_workflow_id="autoimport", native_execution_id=f"{run.pk}-{index}",
                stage="claim", started_at=at, finished_at=None if last_open else at, error_class=error)

    def rates(self, rule_key="tmall-yijiu-daily"):
        item = next(i for i in read_success_rates(now=NOW)["items"] if i["workflowId"] == f"autoimport-{rule_key}")
        return tuple(item[key] for key in ("recordedDays", "firstSuccess", "firstTotal", "finalSuccess", "finalTotal"))

    def test_past_days(self):
        self.add(TODAY - timedelta(days=1), "finished", "finished", [""])
        self.add(TODAY - timedelta(days=2), "finished", "finished", ["X_FAILED", ""])
        self.add(TODAY - timedelta(days=3), "finished", "finished", ["ABANDONED_LOCK_BUSY", ""])
        self.add(TODAY - timedelta(days=4), "failed", "failed", ["", ""])
        self.add(TODAY - timedelta(days=5), "needs_human", "needs_human", ["MANUAL"])
        self.add(TODAY - timedelta(days=6), "failed", "failed", [])
        self.assertEqual(self.rates(), (6, 2, 6, 3, 6))

    def test_completion_with_a_person_is_not_a_final_success(self):
        self.add(TODAY - timedelta(days=1), "finished", "finished", ["X_MANUAL_ACTION", ""], reason="X_MANUAL_ACTION")
        self.add(TODAY - timedelta(days=2), "finished", "finished", ["X_FAILED", ""], wait=20)  # requeued by hand
        self.add(TODAY - timedelta(days=3), "finished", "finished", ["X_FAILED", "X_FAILED", ""])
        self.assertEqual(self.rates(), (3, 0, 3, 1, 3))

    def test_early_repeats_by_the_scheduler_itself_are_not_a_person(self):
        self.add(TODAY - timedelta(days=1), "finished", "finished", ["ABANDONED_HELPER_BUSY", ""], wait=5)
        self.add(TODAY - timedelta(days=2), "finished", "finished", ["AUTOIMPORT_HEARTBEAT_STALE", ""], wait=0)
        self.assertEqual(self.rates(), (2, 1, 2, 2, 2))

    def test_today_counts_at_once_when_a_person_was_needed(self):
        self.add(TODAY, "needs_human", "needs_human", ["X_MANUAL_ACTION"], reason="X_MANUAL_ACTION")
        self.assertEqual(self.rates(), (1, 0, 1, 0, 1))

    def test_window_is_thirty_days_including_today(self):
        self.add(TODAY - timedelta(days=29), "finished", "finished", [""])
        self.add(TODAY - timedelta(days=30), "finished", "finished", [""])
        self.assertEqual(self.rates(), (1, 1, 1, 1, 1))
        self.assertEqual(read_success_rates(now=NOW)["recordedFrom"], "2026-11-14")

    def test_today_open_tasks_have_no_final_result(self):
        self.add(TODAY, "running", None, [""], open_last=True)
        self.assertEqual(self.rates(), (1, 0, 0, 0, 0))
        self.add(TODAY, "finished", "partial", [""], rule_key="tmall-lili-daily")
        self.assertEqual(self.rates("tmall-lili-daily"), (1, 0, 1, 0, 0))
        self.add(TODAY, "finished", "finished", [""], rule_key="jackyun-daily")
        self.assertEqual(self.rates("jackyun-daily"), (1, 1, 1, 1, 1))

    def test_query_count_does_not_grow_with_runs(self):
        for offset in range(1, 11):
            self.add(TODAY - timedelta(days=offset), "finished", "finished", [""])
        with self.assertNumQueries(2):
            read_success_rates(now=NOW)

    def test_database_failure_is_reported_as_unavailable(self):
        from django.db import DatabaseError
        from workflow.errors import WorkflowApiError
        with patch("workflow.import_chain_success.AutomationLogicalRun.objects.filter", side_effect=DatabaseError):
            with self.assertRaises(WorkflowApiError):
                read_success_rates(now=NOW)
