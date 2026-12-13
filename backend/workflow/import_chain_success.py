"""Read-only 30-day success rates of the import rules, from the task tables only.

* First success: the day's first counted attempt finished every source.
  Attempts abandoned because a lock was busy never count, as in autoimport.py.
* Final success: every source was finished by the end of the day, automatic
  retries included, without a person stepping in (see _needed_person).

Today's unfinished task has no final result yet, so it is left out of the final
rate unless it already needed a person; it enters the first-attempt rate as soon
as its first attempt has ended.
Days without a task row (rule disabled, scheduler off) are unknown, not failed.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from django.db import DatabaseError

from .autoimport import load_rules
from .automation_models import AutomationAttempt, AutomationLogicalRun
from .import_chain_status import BEIJING, CATALOG, _unavailable

WINDOW_DAYS = 30


def _needed_person(run, summary, attempts):
    """Whether somebody had to act on this task inside the system.

    A needs_human stop is never retried automatically, and autoimport.py keeps its
    reason after a requeue. Any other attempt that started sooner than the retry
    interval after a finished one was requeued by hand; abandoned and
    heartbeat-stale attempts are the only ones the scheduler itself repeats early.
    Signing in at the store's browser while the hourly retry goes on leaves no trace."""
    if run.overall_status == "needs_human" or summary.get("needsHumanReason"):
        return True
    retry = summary.get("retry") if isinstance(summary.get("retry"), dict) else {}
    interval = timedelta(minutes=retry.get("intervalMinutes") or 60)
    return any(
        previous["finished_at"] and following["started_at"]
        and not (previous["error_class"] or "").startswith("ABANDONED_")
        and previous["error_class"] != "AUTOIMPORT_HEARTBEAT_STALE"
        and following["started_at"] - previous["finished_at"] < interval
        for previous, following in zip(attempts, attempts[1:])
    )


def _run_outcome(run, attempts, today):
    """(first attempt succeeded, finished in the end without a person); None means not known yet."""
    counted = [a for a in attempts if not (a["error_class"] or "").startswith("ABANDONED_")]
    summary = run.plan_summary if isinstance(run.plan_summary, dict) else {}
    complete = run.overall_status == "finished" and summary.get("finalOutcome") != "partial"
    open_today = run.plan_date >= today and not complete
    needed_person = _needed_person(run, summary, attempts)
    final = None if open_today and not needed_person else complete and not needed_person
    if complete:
        first = len(counted) == 1 and not counted[0]["error_class"]
    elif open_today and (not counted or (len(counted) == 1 and counted[0]["finished_at"] is None)):
        first = None
    else:
        first = False
    return first, final


def read_success_rates(*, now=None):
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(BEIJING).date()
    start = today - timedelta(days=WINDOW_DAYS - 1)
    try:
        rule_keys = json.loads(CATALOG.read_text(encoding="utf-8")).get("autoimportRuleKeys") or []
    except (OSError, ValueError):
        raise _unavailable() from None
    if not rule_keys or len(rule_keys) > 64:
        raise _unavailable()
    rules = {rule["ruleKey"]: rule for rule in load_rules()}
    if any(key not in rules for key in rule_keys):
        raise _unavailable()
    totals = {key: {"recordedDays": 0, "firstSuccess": 0, "firstTotal": 0, "finalSuccess": 0, "finalTotal": 0}
              for key in rule_keys}
    recorded_from = None
    try:
        runs = list(AutomationLogicalRun.objects.filter(
            chain_key__in={rules[key]["chain"] for key in rule_keys}, trigger_source="schedule",
            plan_date__gte=start, plan_date__lte=today,
        ).only("logical_run_id", "plan_date", "overall_status", "plan_summary"))
        attempts_by_run = {}
        for attempt in AutomationAttempt.objects.filter(
            logical_run_id__in=[run.logical_run_id for run in runs],
        ).order_by("created_at").values("logical_run_id", "error_class", "started_at", "finished_at"):
            attempts_by_run.setdefault(attempt["logical_run_id"], []).append(attempt)
    except DatabaseError:
        raise _unavailable() from None
    for run in runs:
        key = run.plan_summary.get("ruleKey") if isinstance(run.plan_summary, dict) else None
        total = totals.get(key)
        if total is None:
            continue
        recorded_from = run.plan_date if recorded_from is None else min(recorded_from, run.plan_date)
        first, final = _run_outcome(run, attempts_by_run.get(run.logical_run_id, []), today)
        total["recordedDays"] += 1
        if first is not None:
            total["firstTotal"] += 1
            total["firstSuccess"] += int(first)
        if final is not None:
            total["finalTotal"] += 1
            total["finalSuccess"] += int(final)
    return {
        "days": WINDOW_DAYS, "dateFrom": start.isoformat(), "dateTo": today.isoformat(),
        "recordedFrom": recorded_from.isoformat() if recorded_from else None,
        "timezone": "Asia/Shanghai", "checkedAt": now.astimezone(BEIJING).isoformat(),
        "items": [{"workflowId": f"autoimport-{key}", **totals[key]} for key in rule_keys],
    }
