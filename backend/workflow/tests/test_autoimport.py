"""Unit tests for the multi-chain autoimport task-queue business logic
(backend/workflow/autoimport.py), covering:

* jd_logistics's pre-existing behaviour is unchanged after the chain
  dispatch refactor (claim/heartbeat/report/retry/needs_human state
  machine, module_key naming, notify-pair re-offering).
* jd_promotion's new rules build/claim/report/finalize correctly, including
  the single-source aggregate "partial" status and its needs_human path
  never auto-retrying.

Scheduling/due-time and retry-budget timestamps use real wall-clock
`datetime`/`django_timezone` calls inside autoimport.py (not injectable),
so these tests patch `workflow.autoimport.datetime` (for `_local_today`/
`_local_now_time`) and `django.utils.timezone.now` (for the transaction
timestamp written to each row) to a fixed, controllable instant rather
than depending on the real wall clock.
"""

from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase, TestCase
from django.utils import timezone as django_timezone

from workflow import automation_run_query, autoimport
from workflow.automation_run_query import list_logical_runs, parse_run_list_options
from workflow.automation_models import AutomationAttempt, AutomationLogicalRun, AutomationModuleResult
from workflow.errors import WorkflowApiError

BEIJING = ZoneInfo("Asia/Shanghai")

LOGISTICS_RULE = {
    "ruleKey": "jd-logistics-daily",
    "chain": "jd_logistics",
    "accountKey": "jd-yiyong-director",
    "sources": ["flow", "shop_products", "realtime_inventory", "inventory_snapshot"],
    "schedule": {"kind": "daily", "at": "08:50"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PROMOTION_EQUIPMENT_RULE = {
    "ruleKey": "jd-promotion-equipment-daily",
    "chain": "jd_promotion",
    "accountKey": "jd-yiyong-director",
    "sources": ["daily_gap"],
    "schedule": {"kind": "daily", "at": "10:40"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PROMOTION_CUTMEAT_RULE = {
    "ruleKey": "jd-promotion-cutmeat-daily",
    "chain": "jd_promotion",
    "accountKey": "jd-maidehao-operator1",
    "sources": ["daily_gap"],
    "schedule": {"kind": "daily", "at": "10:50"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
MARKET_RULE = {
    "ruleKey": "jd-market-ranking-daily",
    "chain": "jd_market",
    "accountKey": "jd-cuizhiwang-dengweizhang",
    "sources": [
        "commercial_water_purifier",
        "commercial_water_boiler_milk_foamer",
        "commercial_cooking_machine",
        "commercial_meat_cutter",
        "commercial_vegetable_cutter",
        "commercial_dishwasher",
        "commercial_grinder_pulverizer",
    ],
    "schedule": {"kind": "daily", "at": "10:30"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
CUSTOMER_SERVICE_EQUIPMENT_RULE = {
    "ruleKey": "jd-cs-equipment-daily",
    "chain": "jd_customer_service",
    "accountKey": "jd-yiyong-director",
    "sources": ["rolling_window"],
    "schedule": {"kind": "daily", "at": "09:05"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
CUSTOMER_SERVICE_CUTMEAT_RULE = {
    "ruleKey": "jd-cs-cutmeat-daily",
    "chain": "jd_customer_service",
    "accountKey": "jd-maidehao-operator1",
    "sources": ["rolling_window"],
    "schedule": {"kind": "daily", "at": "10:05"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PRODUCTS_EQUIPMENT_RULE = {
    "ruleKey": "jd-products-equipment-daily",
    "chain": "jd_products",
    "accountKey": "jd-yiyong-director",
    "sources": ["product_master", "sku_daily", "spu_daily"],
    "schedule": {"kind": "daily", "at": "10:00"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PRODUCTS_CHUDIAN_RULE = {
    "ruleKey": "jd-products-chudian-daily",
    "chain": "jd_products",
    "accountKey": "jd-chudian-weizhang",
    "sources": ["product_master", "sku_daily", "spu_daily"],
    "schedule": {"kind": "daily", "at": "10:06"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PRODUCTS_CUTMEAT_RULE = {
    "ruleKey": "jd-products-cutmeat-daily",
    "chain": "jd_products",
    "accountKey": "jd-maidehao-operator1",
    "sources": ["product_master", "sku_daily", "spu_daily"],
    "schedule": {"kind": "daily", "at": "10:12"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
PRODUCTS_DISHWASHER_RULE = {
    "ruleKey": "jd-products-dishwasher-daily",
    "chain": "jd_products",
    "accountKey": "jd-cuizhiwang-dengweizhang",
    "sources": ["product_master", "sku_daily", "spu_daily"],
    "schedule": {"kind": "daily", "at": "10:18"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
# docs/jackyun-daily-task-queue-20261206/方案.md §4: one rule, five dependent
# sources, its own browserGroup "jackyun" (explicit -- unlike every jd_*
# fixture rule above, which omits browserGroup and relies on the "jd"
# default; jackyun_daily must never fall back to that default, since its
# real rule shares the same legacy helper pool slot as the jd_* chains but is
# a *different* browserGroup for the backend's own running_groups exclusion).
JACKYUN_DAILY_RULE = {
    "ruleKey": "jackyun-daily",
    "chain": "jackyun_daily",
    "accountKey": "jackyun-main",
    "browserGroup": "jackyun",
    "sources": ["products", "inventory", "inventory_age", "sales", "combos"],
    "schedule": {"kind": "daily", "at": "00:10"},
    # maxAttempts 23 (方案.md jackyun-daily-task-queue-20261206 §4 补写):
    # (23:00 - 00:10) / 60min ≈ 22.83, so 23 hourly attempts actually reach
    # the retry.until deadline instead of stopping hours early the way the
    # shared DEFAULT_RETRY_MAX_ATTEMPTS=6 would for this rule's unusually
    # early (00:10) schedule -- every other existing rule's own 6-attempt
    # budget already runs out before its own `until` too (e.g. 08:50+6h=
    # 14:50), so this is jackyun_daily's own explicit override, not a
    # change to the shared default or any other rule.
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 23},
    "enabled": True,
}
# Used for tests that only care about one chain at a time: a due jd_logistics
# task would otherwise be claimed ahead of the promotion task under test
# (both rules are due by the mid-morning instants these tests freeze time at),
# since tick_and_claim orders purely by created_at across every chain.
RULES = {"rules": [LOGISTICS_RULE, PROMOTION_EQUIPMENT_RULE, PROMOTION_CUTMEAT_RULE, MARKET_RULE,
                   CUSTOMER_SERVICE_EQUIPMENT_RULE, CUSTOMER_SERVICE_CUTMEAT_RULE,
                   PRODUCTS_EQUIPMENT_RULE, PRODUCTS_CHUDIAN_RULE, PRODUCTS_CUTMEAT_RULE, PRODUCTS_DISHWASHER_RULE,
                   JACKYUN_DAILY_RULE]}
PROMOTION_ONLY_RULES = {"rules": [PROMOTION_EQUIPMENT_RULE, PROMOTION_CUTMEAT_RULE]}
# Isolates a test to the single equipment rule/subject so the (unrelated,
# different-subject) cutmeat rule cannot be claimed instead and mask what
# the test is actually checking.
EQUIPMENT_ONLY_RULES = {"rules": [PROMOTION_EQUIPMENT_RULE]}
MARKET_ONLY_RULES = {"rules": [MARKET_RULE]}
CUSTOMER_SERVICE_ONLY_RULES = {"rules": [CUSTOMER_SERVICE_EQUIPMENT_RULE, CUSTOMER_SERVICE_CUTMEAT_RULE]}
CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES = {"rules": [CUSTOMER_SERVICE_EQUIPMENT_RULE]}
PRODUCTS_ONLY_RULES = {"rules": [PRODUCTS_EQUIPMENT_RULE, PRODUCTS_CHUDIAN_RULE, PRODUCTS_CUTMEAT_RULE, PRODUCTS_DISHWASHER_RULE]}
PRODUCTS_EQUIPMENT_ONLY_RULES = {"rules": [PRODUCTS_EQUIPMENT_RULE]}
JACKYUN_DAILY_ONLY_RULES = {"rules": [JACKYUN_DAILY_RULE]}


@contextmanager
def _frozen_beijing_time(instant: datetime):
    """Freezes both the wall-clock paths autoimport.py reads: the module's
    own `datetime.now(BEIJING)` (via a datetime subclass whose `now()`
    ignores the real clock) and `django.utils.timezone.now()` (the
    transaction timestamp)."""
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    with patch("workflow.autoimport.datetime", _FrozenDatetime), \
            patch.object(django_timezone, "now", return_value=instant):
        yield


@contextmanager
def _rules_file(rules=None):
    with tempfile.TemporaryDirectory() as directory:
        rules_path = Path(directory) / "autoimport_rules.json"
        rules_path.write_text(json.dumps(rules if rules is not None else RULES), encoding="utf-8")
        with patch("workflow.autoimport._rules_path", return_value=rules_path):
            yield


def _beijing(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=BEIJING)


class _FakeCursor:
    def __init__(self):
        self.execute = Mock()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class _FakeConnection:
    def __init__(self, *, vendor):
        self.vendor = vendor
        self.cursor_instance = _FakeCursor()

    def cursor(self):
        return self.cursor_instance


class TickAndClaimAdvisoryLockTests(SimpleTestCase):
    """并行调度 反审 可选3 (方案.md tmall-daily-task-queue-20261205 §3): the
    PostgreSQL-only transaction-scoped advisory lock that serializes every
    tick_and_claim call against any other concurrent caller, on top of the
    existing row-level same-subject_key/same-browserGroup rechecks (which
    this lock does not replace)."""

    def test_postgresql_acquires_the_fixed_lock_key(self):
        fake = _FakeConnection(vendor="postgresql")
        with patch("workflow.autoimport.connection", fake):
            autoimport._lock_tick_and_claim()
        fake.cursor_instance.execute.assert_called_once_with(
            "SELECT pg_advisory_xact_lock(%s)", [autoimport.AUTOIMPORT_TICK_AND_CLAIM_LOCK_KEY],
        )
        self.assertEqual(autoimport.AUTOIMPORT_TICK_AND_CLAIM_LOCK_KEY, -8433280872051622611)

    def test_sqlite_is_a_no_op(self):
        fake = _FakeConnection(vendor="sqlite")
        with patch("workflow.autoimport.connection", fake):
            autoimport._lock_tick_and_claim()
        fake.cursor_instance.execute.assert_not_called()


class LoadRulesTests(TestCase):
    def test_accepts_multiple_chains(self):
        with _rules_file():
            rules = autoimport.load_rules()
        self.assertEqual({rule["chain"] for rule in rules},
                          {"jd_logistics", "jd_promotion", "jd_market", "jd_customer_service", "jd_products", "jackyun_daily"})
        self.assertEqual({rule["ruleKey"] for rule in rules},
                          {"jd-logistics-daily", "jd-promotion-equipment-daily", "jd-promotion-cutmeat-daily",
                           "jd-market-ranking-daily", "jd-cs-equipment-daily", "jd-cs-cutmeat-daily",
                           "jd-products-equipment-daily", "jd-products-chudian-daily", "jd-products-cutmeat-daily",
                           "jd-products-dishwasher-daily", "jackyun-daily"})

    def test_rejects_unknown_chain(self):
        bad = {"rules": [{**RULES["rules"][0], "chain": "jd_unknown_chain"}]}
        with _rules_file(bad):
            with self.assertRaises(WorkflowApiError) as context:
                autoimport.load_rules()
        self.assertEqual(context.exception.code, "autoimport_rules_invalid")

    def test_browser_group_defaults_to_jd_when_absent(self):
        rule = {key: value for key, value in RULES["rules"][0].items() if key != "browserGroup"}
        with _rules_file({"rules": [rule]}):
            rules = autoimport.load_rules()
        self.assertEqual(rules[0]["browserGroup"], "jd")

    def test_real_rules_file_has_browser_group_on_every_rule(self):
        # The checked-in autoimport_rules.json (not the test module's inline
        # RULES fixture) -- every one of the five already-migrated jd_* chains'
        # rules carries an explicit browserGroup="jd" (方案.md jd-logistics-
        # task-queue-20261203 §3 item 1: one shared Chromium login directory
        # for every jd_* chain/account), jackyun_daily's own single rule
        # carries browserGroup="jackyun" (方案.md jackyun-daily-task-queue-
        # 20261206 §4: its own dedicated Chromium profile, sharing the same
        # `legacy` helper pool slot as every jd_* chain but never their
        # browserGroup), and every tmall_daily rule carries its own store's
        # browserGroup (方案.md tmall-daily-task-queue-20261205 §3 item 1:
        # one group per Tmall store, six stores).
        rules = autoimport.load_rules()
        self.assertTrue(rules)
        jd_groups = {rule["browserGroup"] for rule in rules if rule["chain"] not in ("tmall_daily", "jackyun_daily", "tmall_warehouse")}
        self.assertEqual(jd_groups, {"jd"})
        warehouse_groups = {rule["browserGroup"] for rule in rules if rule["chain"] == "tmall_warehouse"}
        self.assertEqual(warehouse_groups, {"warehouse"})
        jackyun_groups = {rule["browserGroup"] for rule in rules if rule["chain"] == "jackyun_daily"}
        self.assertEqual(jackyun_groups, {"jackyun"})
        tmall_groups = {rule["browserGroup"] for rule in rules if rule["chain"] == "tmall_daily"}
        self.assertEqual(tmall_groups, {
            "tmall-yijiu", "tmall-lili", "tmall-tuofeng", "tmall-cuizhiwang", "tmall-masitu", "tmall-yiyong",
        })
        # browserGroup === accountKey for every tmall_daily rule (方案.md §4
        # item 1 "accountKey = storeKey，browserGroup = storeKey").
        for rule in rules:
            if rule["chain"] == "tmall_daily":
                self.assertEqual(rule["browserGroup"], rule["accountKey"])

    def test_rejects_invalid_browser_group(self):
        for bad_group in ("", "JD", "1jd", "jd store", "jd/store"):
            bad = {"rules": [{**RULES["rules"][0], "browserGroup": bad_group}]}
            with _rules_file(bad):
                with self.assertRaises(WorkflowApiError) as context:
                    autoimport.load_rules()
            self.assertEqual(context.exception.code, "autoimport_rules_invalid")

    def test_trial_defaults_to_false_and_rejects_non_bool(self):
        with _rules_file({"rules": [RULES["rules"][0], {**RULES["rules"][1], "trial": True}]}):
            rules = autoimport.load_rules()
        self.assertFalse(rules[0]["trial"])
        self.assertTrue(rules[1]["trial"])
        for bad_trial in ("true", 1, None, []):
            bad = {"rules": [{**RULES["rules"][0], "trial": bad_trial}]}
            with _rules_file(bad):
                with self.assertRaises(WorkflowApiError) as context:
                    autoimport.load_rules()
            self.assertEqual(context.exception.code, "autoimport_rules_invalid")

    def test_real_rules_file_0b_equipment_cs_manager_and_no_inactive_jd_promotion(self):
        rules_by_key = {rule["ruleKey"]: rule for rule in autoimport.load_rules()}
        self.assertIn("cs_manager", rules_by_key["jd-products-equipment-daily"]["sources"])
        self.assertNotIn("jd-promotion-chudian-daily", rules_by_key)
        self.assertNotIn("jd-promotion-dishwasher-daily", rules_by_key)


class BrowserGroupParallelSchedulingTests(TestCase):
    """并行调度 (方案.md §3 items 1-2): same browserGroup serializes (one
    `running` task at a time across every chain/account in that group),
    different browserGroups may both be `running` at once."""

    def test_different_browser_groups_can_both_be_running_at_once(self):
        tmall_rule = {
            "ruleKey": "tmall-yijiu-daily", "chain": "jd_market", "accountKey": "tmall-yijiu",
            "browserGroup": "tmall-yijiu", "sources": ["commercial_water_purifier"],
            "schedule": {"kind": "daily", "at": "11:00"},
            "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True,
        }
        rules = {"rules": [MARKET_RULE, tmall_rule]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 0)):
            jd_claim = autoimport.tick_and_claim("helper-5791")
            tmall_claim = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(jd_claim)
        self.assertIsNotNone(tmall_claim)
        self.assertEqual(jd_claim["ruleKey"], "jd-market-ranking-daily")
        self.assertEqual(tmall_claim["ruleKey"], "tmall-yijiu-daily")
        self.assertEqual(
            {AutomationLogicalRun.objects.get(logical_run_id=c["logicalRunId"]).overall_status for c in (jd_claim, tmall_claim)},
            {"running"},
        )

    def test_same_browser_group_different_chains_and_accounts_still_serializes(self):
        # jd_logistics and jd_market both default to browserGroup "jd" here
        # (via MARKET_RULE/LOGISTICS_RULE, distinct chains, distinct
        # accountKeys) -- the group, not chain or subject_key, is what
        # must block the second claim.
        rules = {"rules": [LOGISTICS_RULE, MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            first = autoimport.tick_and_claim("helper-5791")
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertNotEqual(first["chain"], None)

    def test_group_frees_up_for_the_next_claim_after_report_final(self):
        rules = {"rules": [LOGISTICS_RULE, MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            first = autoimport.tick_and_claim("helper-5791")
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "failed"})
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(second)
        self.assertNotEqual(first["logicalRunId"], second["logicalRunId"])

    def test_group_frees_up_after_abandon(self):
        # Single rule (no other rule sharing the group) isolates this test to
        # the abandon-delay behaviour itself, unaffected by group freeing.
        rules = {"rules": [MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            first = autoimport.tick_and_claim("helper-5791")
            autoimport.report_abandon(first["logicalRunId"], first["attemptId"], {"reason": "lock_busy"})
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))  # 5-minute abandon delay still applies
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 36)):
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(second)
        self.assertEqual(second["logicalRunId"], first["logicalRunId"])

    def test_group_frees_up_after_heartbeat_stale_reclaim(self):
        # Single rule (no other rule sharing the group) isolates this test to
        # the heartbeat-stale reclaim behaviour itself: the same logical run,
        # not a different one, becomes claimable again once reclaimed.
        rules = {"rules": [MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            first = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        # Jump forward past HEARTBEAT_STALE_AFTER (15 minutes) with no
        # heartbeat; _reclaim_stale_running returns the run to pending_claim
        # and frees its group.
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 46)):
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(second)
        self.assertEqual(second["logicalRunId"], first["logicalRunId"])

    def test_second_heartbeat_loss_lets_other_tasks_go_first(self):
        # A task that hangs every time is the oldest one, so without a delay it
        # would be claimed again before every other task of its group.
        rules = {"rules": [MARKET_RULE]}
        claimed = []
        for hour, minute in ((10, 30), (10, 46), (11, 2), (12, 3)):
            with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, hour, minute)):
                claimed.append(autoimport.tick_and_claim("helper-5791"))
        first, once, twice, later = claimed
        self.assertEqual(once["logicalRunId"], first["logicalRunId"])  # The first loss is taken up at once.
        self.assertIsNone(twice)  # The second waits for the rule's retry interval (60 minutes).
        self.assertEqual(later["logicalRunId"], first["logicalRunId"])

    def test_second_heartbeat_loss_in_the_evening_keeps_the_rules_until(self):
        rules = {"rules": [MARKET_RULE]}
        claimed = []
        for hour, minute in ((21, 50), (22, 10), (22, 30), (23, 31)):
            with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, hour, minute)):
                claimed.append(autoimport.tick_and_claim("helper-5791"))
        self.assertEqual([item is not None for item in claimed], [True, True, False, False])

    def test_claimed_task_carries_its_rules_browser_group(self):
        with _rules_file({"rules": [MARKET_RULE]}), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertEqual(claimed["browserGroup"], "jd")


class ExcludeBrowserGroupsTests(TestCase):
    """并行调度 反审 应修1 (方案.md tmall-daily-task-queue-20261205 §3 item 3):
    the scheduler's own prediction of which groups it cannot actually run
    right now (a shared helper slot still busy, from its own /health read)
    must be excluded from claim *before* a logical run is ever marked
    `running` -- never "claim then abandon", which would spend a real
    AutomationAttempt and the abandon retry delay on work that was never
    going to start."""

    def test_excluded_group_is_never_claimed_even_though_nothing_is_running_in_the_database(self):
        rules = {"rules": [MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791", frozenset({"jd"}))
        self.assertIsNone(claimed)
        # The due task row itself is still created (unaffected by the
        # exclusion -- only claim is) and stays pending_claim, never running:
        # no AutomationAttempt was spent on it.
        run = AutomationLogicalRun.objects.get(chain_key="jd_market")
        self.assertEqual(run.overall_status, "pending_claim")
        self.assertEqual(AutomationAttempt.objects.filter(logical_run_id=run.logical_run_id).count(), 0)

    def test_excluding_one_group_does_not_block_a_different_due_group(self):
        tmall_rule = {
            "ruleKey": "tmall-yijiu-daily", "chain": "jd_market", "accountKey": "tmall-yijiu",
            "browserGroup": "tmall-yijiu", "sources": ["commercial_water_purifier"],
            "schedule": {"kind": "daily", "at": "11:00"},
            "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True,
        }
        rules = {"rules": [MARKET_RULE, tmall_rule]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791", frozenset({"jd"}))
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["ruleKey"], "tmall-yijiu-daily")

    def test_no_exclusion_claims_exactly_as_before(self):
        rules = {"rules": [MARKET_RULE]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(claimed)
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 31)):
            claimed_empty_exclusion = autoimport.tick_and_claim("helper-5791", frozenset())
        # Already running (same group); exclusion being empty changes nothing here.
        self.assertIsNone(claimed_empty_exclusion)

    def test_rejects_malformed_exclusion_entries(self):
        with _rules_file({"rules": [MARKET_RULE]}), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            with self.assertRaises(WorkflowApiError) as context:
                autoimport.tick_and_claim("helper-5791", frozenset({"Not-A-Valid-Group!"}))
        self.assertEqual(context.exception.code, "invalid_request")


class JdLogisticsUnchangedBehaviourTests(TestCase):
    """The pre-existing jd_logistics pilot's behaviour must be byte-identical
    after the chain dispatch refactor."""

    def test_due_task_created_with_four_sources_and_jd_logistics_module_keys(self):
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["chain"], "jd_logistics")
        self.assertEqual(claimed["ruleKey"], "jd-logistics-daily")
        self.assertEqual(sorted(claimed["sources"]), ["flow", "inventory_snapshot", "realtime_inventory", "shop_products"])
        results = AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(
            sorted(result.module_key for result in results),
            ["jd_logistics.flow", "jd_logistics.inventory_snapshot", "jd_logistics.realtime_inventory", "jd_logistics.shop_products"],
        )

    def test_inventory_pair_reoffered_while_pending(self):
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "flow", "status": "imported", "stage": "imported", "rowCount": 1,
            })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "realtime_inventory", "status": "imported", "stage": "imported", "rowCount": 1,
            })
            autoimport.report_abandon(claimed["logicalRunId"], claimed["attemptId"], {"reason": "lock_busy"})
            # Re-claim immediately is blocked by the 5-minute abandon delay;
            # jump forward instead of re-claiming at the same instant.
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 6)):
            reclaimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["logicalRunId"], claimed["logicalRunId"])
        # shop_products/inventory_snapshot are still pending; inventory_snapshot
        # is re-offered alongside realtime_inventory's own re-send for the
        # shared daily notice, even though realtime_inventory already succeeded.
        self.assertEqual(sorted(reclaimed["sources"]), ["inventory_snapshot", "realtime_inventory", "shop_products"])
        self.assertEqual(reclaimed["completedSources"], ["flow"])
        self.assertEqual(reclaimed["refreshSources"], ["realtime_inventory"])

    def test_failed_repetition_keeps_a_finished_source_and_every_attempt_keeps_its_codes(self):
        def report(task, source, status, error=None):
            autoimport.report_source(task["logicalRunId"], task["attemptId"], {
                "kind": "source", "source": source, "status": status, "stage": "imported", "rowCount": 1,
                **({"errorClass": error} if error else {})})

        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 0)):
            first = autoimport.tick_and_claim("helper-5791")
            report(first, "flow", "failed", "JD_LOGISTICS_A")
            report(first, "shop_products", "imported")
            report(first, "realtime_inventory", "imported")
            report(first, "inventory_snapshot", "failed", "JD_LOGISTICS_B")
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "finished"})
        # finished_at is real time, so the retry is queued here directly.
        autoimport.requeue(first["logicalRunId"])
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 5)):
            second = autoimport.tick_and_claim("helper-5791")
            report(second, "realtime_inventory", "failed", "JD_LOGISTICS_C")
            report(second, "inventory_snapshot", "imported")
            report(second, "flow", "imported")
            autoimport.report_final(second["logicalRunId"], second["attemptId"], {"kind": "final", "outcome": "finished"})
        row = AutomationModuleResult.objects.get(logical_run_id=first["logicalRunId"], dataset="realtime_inventory")
        self.assertEqual((row.import_status, row.business_state), ("succeeded", "verified"))
        run = AutomationLogicalRun.objects.get(logical_run_id=first["logicalRunId"])
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")
        self.assertEqual(run.plan_summary["sourceErrors"], {})
        attempts = automation_run_query.list_attempts(first["logicalRunId"], page=1, page_size=20)["items"]
        self.assertEqual([item["sourceErrors"] for item in attempts], [
            [{"source": "flow", "errorClass": "JD_LOGISTICS_A"}, {"source": "inventory_snapshot", "errorClass": "JD_LOGISTICS_B"}],
            [{"source": "realtime_inventory", "errorClass": "JD_LOGISTICS_C"}],
        ])

    def test_four_of_four_succeeded_is_finished_complete(self):
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")

    def test_credential_risk_login_error_sets_no_auto_retry(self):
        with _rules_file(), _frozen_beijing_time(_beijing(2026, 12, 4, 9, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "JD_LOGISTICS_LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        self.assertTrue(run.plan_summary.get("noAutoRetry"))


class JdPromotionRuleTests(TestCase):
    """New jd_promotion rules build tasks, claim them, and finalize them
    through the single aggregate `daily_gap` source."""

    def test_due_task_created_for_both_promotion_rules_with_daily_gap_module_key(self):
        # Both promotion rules share browserGroup "jd" (方案.md §3 item 1: one
        # shared Chromium login directory for every jd_* chain/account), so a
        # second claim cannot be granted while the first is still `running` --
        # finish the first (report_final) before the second becomes claimable.
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            first = autoimport.tick_and_claim("helper-5791")
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "failed"})
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        claimed_rule_keys = {first["ruleKey"], second["ruleKey"]}
        self.assertEqual(claimed_rule_keys, {"jd-promotion-equipment-daily", "jd-promotion-cutmeat-daily"})
        for claimed in (first, second):
            self.assertEqual(claimed["chain"], "jd_promotion")
            self.assertEqual(claimed["sources"], ["daily_gap"])
            results = list(AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"]))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].module_key, "jd_promotion.daily_gap")

    def test_fully_covered_report_source_duplicate_is_finished_complete(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "duplicate", "stage": "2026-12-03",
                "successDateCount": 1, "failedDateCount": 0, "batchIds": ["batch-2026-12-03"],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")
        result = AutomationModuleResult.objects.get(logical_run_id=claimed["logicalRunId"], module_key="jd_promotion.daily_gap")
        self.assertEqual(result.import_status, "succeeded")
        self.assertEqual(run.plan_summary["dailyGap"], {"successDateCount": 1, "failedDateCount": 0, "batchIds": ["batch-2026-12-03"]})

    def test_partial_report_source_is_finished_partial_not_fully_succeeded(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "partial", "stage": "2026-12-02",
                "errorClass": "JD_PROMOTION_AUTOIMPORT_FAILED", "successDateCount": 1, "failedDateCount": 1,
                "batchIds": ["batch-2026-12-01"],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        result = AutomationModuleResult.objects.get(logical_run_id=claimed["logicalRunId"], module_key="jd_promotion.daily_gap")
        # Never counted as fully succeeded, even though it made real progress.
        self.assertEqual(result.import_status, "failed")
        self.assertEqual(result.business_state, "partial")

    def test_zero_dates_succeeded_is_failed(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_PROMOTION_AUTOIMPORT_FAILED", "successDateCount": 0, "failedDateCount": 1, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "failed"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        self.assertEqual(run.plan_summary["finalOutcome"], "failed")

    def test_needs_human_never_auto_retried_even_after_retry_interval_elapses(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_PROMOTION_LOGIN_MANUAL_ACTION", "successDateCount": 0, "failedDateCount": 1, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "JD_PROMOTION_LOGIN_MANUAL_ACTION",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        # Jump forward well past retry.intervalMinutes (60) and re-tick: a
        # normal `failed` task would be requeued by now, but needs_human must
        # never be touched by _requeue_due_retries.
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 14, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "needs_human")

    def test_ordinary_failure_is_requeued_after_retry_interval(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_PROMOTION_AUTOIMPORT_FAILED", "successDateCount": 0, "failedDateCount": 1, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_PROMOTION_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        # Before retry.intervalMinutes elapses, the other promotion rule
        # (cutmeat) is still due and gets claimed first, but the failed
        # equipment rule itself must not be claimable yet.
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 30)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertNotEqual(retried["ruleKey"], "jd-promotion-equipment-daily")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "failed")
        # After retry.intervalMinutes (60) elapses it becomes claimable again.
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 12, 5)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertEqual(retried["ruleKey"], "jd-promotion-equipment-daily")

    def test_both_promotion_rules_claim_once_each_never_twice(self):
        """Both equipment and cutmeat rules are due at the same instant and
        each has a distinct accountKey (subject_key), but both share
        browserGroup "jd" (方案.md §3 item 1: one shared Chromium login
        directory for every jd_* chain/account) -- so only one of them is
        claimable at a time, never both at once, even though their
        subject_keys differ. The second becomes claimable only once the
        first's attempt has finished and freed the group; a third call then
        finds nothing left to claim."""
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            first = autoimport.tick_and_claim("helper-5791")
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))  # group "jd" still busy
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "failed"})
            second = autoimport.tick_and_claim("helper-5791")
            third = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(third)  # Nothing else due.
        self.assertNotEqual(first["accountKey"], second["accountKey"])


class JdMarketRuleTests(TestCase):
    """New jd_market rule (docs/jd-market-task-queue-20261204/方案.md): 7
    category sources, each reported independently, no notify pairing, empty
    credential-risk set (same shape as jd_promotion's profile)."""

    def test_due_task_created_with_seven_sources_and_jd_market_module_keys(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["chain"], "jd_market")
        self.assertEqual(claimed["ruleKey"], "jd-market-ranking-daily")
        self.assertEqual(sorted(claimed["sources"]), sorted(MARKET_RULE["sources"]))
        results = AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(
            sorted(result.module_key for result in results),
            sorted(f"jd_market.{source}" for source in MARKET_RULE["sources"]),
        )

    def test_all_seven_sources_succeeded_is_finished_complete(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")

    def test_one_of_seven_failed_is_finished_partial_not_fully_succeeded(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

    def test_zero_of_seven_succeeded_is_failed(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "2026-12-01",
                    "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        self.assertEqual(run.plan_summary["finalOutcome"], "failed")

    def test_needs_human_never_auto_retried_even_after_retry_interval_elapses(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "JD_MARKET_LOGIN_MANUAL_ACTION",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        # jd_market's credentialRiskErrorClasses is empty (like jd_promotion's),
        # so needs_human never stamps noAutoRetry -- it is already excluded from
        # _requeue_due_retries by overall_status alone.
        self.assertIsNone(run.plan_summary.get("noAutoRetry"))
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 14, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "needs_human")

    def test_ordinary_failure_is_requeued_after_retry_interval(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "2026-12-01",
                    "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(retried)  # Before retry.intervalMinutes (60) elapses, nothing else is due.
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 31)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["ruleKey"], "jd-market-ranking-daily")
        # Retry only re-offers the sources that failed last time (all seven, here).
        self.assertEqual(sorted(retried["sources"]), sorted(MARKET_RULE["sources"]))

    def test_partial_retry_only_re_offers_the_still_failed_sources(self):
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JD_MARKET_AUTOIMPORT_FAILED",
            })
        with _rules_file(MARKET_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 31)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["sources"], [sources[-1]])
        self.assertEqual(sorted(retried["completedSources"]), sorted(sources[:-1]))

    def test_null_max_attempts_keeps_retrying_until_the_daily_cutoff(self):
        rules = {"rules": [{**MARKET_RULE, "retry": {**MARKET_RULE["retry"], "maxAttempts": None}}]}
        attempts = 0
        for hour in range(11, 23):
            with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, hour, 0)):
                claimed = autoimport.tick_and_claim("helper-5791")
                self.assertIsNotNone(claimed, hour)
                attempts += 1
                autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "failed"})
        self.assertEqual(attempts, 12)
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 23, 0)):
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))

    def test_partial_task_with_no_retries_left_can_be_requeued_and_then_finishes(self):
        rules = {"rules": [{**MARKET_RULE, "retry": {**MARKET_RULE["retry"], "maxAttempts": 1}}]}
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 10, 30)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for index, source in enumerate(claimed["sources"]):
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed" if index == 0 else "imported", "stage": "x",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        with _rules_file(rules), _frozen_beijing_time(_beijing(2026, 12, 4, 12, 0)):
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))  # retries used up
            autoimport.requeue(str(run.logical_run_id))
            again = autoimport.tick_and_claim("helper-5791")
            self.assertEqual(again["sources"], [claimed["sources"][0]])
            autoimport.report_source(again["logicalRunId"], again["attemptId"], {
                "kind": "source", "source": again["sources"][0], "status": "duplicate", "stage": "no_gap",
            })
            autoimport.report_final(again["logicalRunId"], again["attemptId"], {"kind": "final", "outcome": "finished"})
        run.refresh_from_db()
        self.assertEqual((run.overall_status, run.plan_summary["finalOutcome"]), ("finished", "finished"))
        with self.assertRaises(WorkflowApiError):  # a complete task stays closed
            autoimport.requeue(str(run.logical_run_id))

    def test_market_rule_has_no_notify_pair_and_empty_credential_risk_set(self):
        profile = autoimport._chain_profile("jd_market")
        self.assertEqual(profile["notifyPair"], ())
        self.assertEqual(profile["credentialRiskErrorClasses"], frozenset())


class JdCustomerServiceRuleTests(TestCase):
    """New jd_customer_service rules (docs/jd-customer-service-task-queue-
    20261205/方案.md §3 item 1): single aggregate `rolling_window` source per
    store, same shape as jd_promotion's single `daily_gap` source -- reports
    imported/duplicate/partial/failed exactly once per attempt, no notify
    pairing, empty credential-risk set."""

    def test_due_task_created_for_both_rules_with_rolling_window_module_key(self):
        # Both rules share browserGroup "jd" (方案.md §3 item 1), so the
        # second becomes claimable only once the first's attempt finishes.
        with _rules_file(CUSTOMER_SERVICE_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 0)):
            first = autoimport.tick_and_claim("helper-5791")
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "failed"})
            second = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        claimed_rule_keys = {first["ruleKey"], second["ruleKey"]}
        self.assertEqual(claimed_rule_keys, {"jd-cs-equipment-daily", "jd-cs-cutmeat-daily"})
        for claimed in (first, second):
            self.assertEqual(claimed["chain"], "jd_customer_service")
            self.assertEqual(claimed["sources"], ["rolling_window"])
            results = list(AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"]))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].module_key, "jd_customer_service.rolling_window")

    def test_all_days_imported_is_finished_complete(self):
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 5)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "rolling_window", "status": "imported", "stage": "2026-12-04",
                "batchId": "batch-2026-12-04", "successDateCount": 30, "failedDateCount": 0,
                "batchIds": [f"batch-{n}" for n in range(30)],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")
        result = AutomationModuleResult.objects.get(logical_run_id=claimed["logicalRunId"], module_key="jd_customer_service.rolling_window")
        self.assertEqual(result.import_status, "succeeded")
        self.assertEqual(run.plan_summary["dailyGap"]["successDateCount"], 30)

    def test_some_days_imported_is_finished_partial_not_fully_succeeded(self):
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 5)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "rolling_window", "status": "partial", "stage": "2026-12-01",
                "errorClass": "JD_CUSTOMER_SERVICE_AUTOIMPORT_FAILED", "successDateCount": 29, "failedDateCount": 1,
                "batchIds": [f"batch-{n}" for n in range(29)],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        result = AutomationModuleResult.objects.get(logical_run_id=claimed["logicalRunId"], module_key="jd_customer_service.rolling_window")
        # Never counted as fully succeeded, even though it made real progress.
        self.assertEqual(result.import_status, "failed")
        self.assertEqual(result.business_state, "partial")

    def test_zero_days_imported_is_failed(self):
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 5)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "rolling_window", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_CUSTOMER_SERVICE_AUTOIMPORT_FAILED", "successDateCount": 0, "failedDateCount": 30, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "failed"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        self.assertEqual(run.plan_summary["finalOutcome"], "failed")

    def test_needs_human_never_auto_retried_even_after_retry_interval_elapses(self):
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 5)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "rolling_window", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_CUSTOMER_SERVICE_LOGIN_MANUAL_ACTION", "successDateCount": 0, "failedDateCount": 1, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "JD_CUSTOMER_SERVICE_LOGIN_MANUAL_ACTION",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 14, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "needs_human")

    def test_ordinary_failure_is_requeued_after_retry_interval(self):
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 5)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "rolling_window", "status": "failed", "stage": "2026-12-01",
                "errorClass": "JD_CUSTOMER_SERVICE_AUTOIMPORT_FAILED", "successDateCount": 0, "failedDateCount": 1, "batchIds": [],
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_CUSTOMER_SERVICE_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 9, 35)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(retried)  # Before retry.intervalMinutes (60) elapses, nothing else is due.
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(CUSTOMER_SERVICE_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 6)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["ruleKey"], "jd-cs-equipment-daily")
        self.assertEqual(retried["sources"], ["rolling_window"])

    def test_customer_service_rule_has_no_notify_pair_and_empty_credential_risk_set(self):
        profile = autoimport._chain_profile("jd_customer_service")
        self.assertEqual(profile["notifyPair"], ())
        self.assertEqual(profile["credentialRiskErrorClasses"], frozenset())


class JdProductsRuleTests(TestCase):
    """New jd_products rules (docs/jd-products-task-queue-20261205/方案.md §3
    item 1): three independent sources per store (product_master/sku_daily/
    spu_daily), same claim/report/finalize shape as jd_market's independent
    per-source rows -- all/some/none succeeded maps to finished/finished
    (partial)/failed, no notify pairing, empty credential-risk set."""

    def test_due_task_created_with_three_sources_and_jd_products_module_keys(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["chain"], "jd_products")
        self.assertEqual(claimed["ruleKey"], "jd-products-equipment-daily")
        self.assertEqual(sorted(claimed["sources"]), sorted(PRODUCTS_EQUIPMENT_RULE["sources"]))
        results = AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(
            sorted(result.module_key for result in results),
            sorted(f"jd_products.{source}" for source in PRODUCTS_EQUIPMENT_RULE["sources"]),
        )

    def test_four_products_rules_claim_once_each_never_twice(self):
        # All four rules share browserGroup "jd" (方案.md §3 item 1), so only
        # one is ever claimable at a time; report_final each one before the
        # next becomes claimable.
        claims = []
        with _rules_file(PRODUCTS_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 0)):
            for _ in range(4):
                claimed = autoimport.tick_and_claim("helper-5791")
                self.assertIsNotNone(claimed)
                self.assertIsNone(autoimport.tick_and_claim("helper-5791"))  # group "jd" still busy
                autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "failed"})
                claims.append(claimed)
            fifth = autoimport.tick_and_claim("helper-5791")
        self.assertTrue(all(claims))
        self.assertIsNone(fifth)
        self.assertEqual(
            {claim["ruleKey"] for claim in claims},
            {"jd-products-equipment-daily", "jd-products-chudian-daily", "jd-products-cutmeat-daily", "jd-products-dishwasher-daily"},
        )

    def test_all_three_sources_succeeded_is_finished_complete(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")

    def test_no_gap_duplicate_sources_still_count_as_fully_succeeded(self):
        # product_master always reports imported/duplicate (never "no gap");
        # sku_daily/spu_daily report duplicate with stage=no_gap when the
        # runner found no coverage gap at all (方案.md §3 item 2) -- either
        # way, "duplicate" must still count toward fully_succeeded the same
        # as "imported" (backend/workflow/automation_models.py's
        # import_status="succeeded" is set for both in report_source).
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "duplicate", "stage": "no_gap", "rowCount": 0,
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")

    def test_one_of_three_failed_is_finished_partial_not_fully_succeeded(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "jd_sku_daily",
                "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

    def test_zero_of_three_succeeded_is_failed(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "jd_product_master",
                    "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        self.assertEqual(run.plan_summary["finalOutcome"], "failed")

    def test_needs_human_never_auto_retried_even_after_retry_interval_elapses(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "JD_PRODUCTS_LOGIN_MANUAL_ACTION",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        # jd_products's credentialRiskErrorClasses is empty, so needs_human
        # never stamps noAutoRetry -- it is already excluded from
        # _requeue_due_retries by overall_status alone.
        self.assertIsNone(run.plan_summary.get("noAutoRetry"))
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 14, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "needs_human")

    def test_ordinary_failure_is_requeued_after_retry_interval(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "jd_product_master",
                    "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 30)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(retried)  # Before retry.intervalMinutes (60) elapses, nothing else is due.
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 1)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["ruleKey"], "jd-products-equipment-daily")
        # Retry only re-offers the sources that failed last time (all three, here).
        self.assertEqual(sorted(retried["sources"]), sorted(PRODUCTS_EQUIPMENT_RULE["sources"]))

    def test_partial_retry_only_re_offers_the_still_failed_sources(self):
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "imported", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "jd_sku_daily",
                "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JD_PRODUCTS_AUTOIMPORT_FAILED",
            })
        with _rules_file(PRODUCTS_EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 1)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["sources"], [sources[-1]])
        self.assertEqual(sorted(retried["completedSources"]), sorted(sources[:-1]))

    def test_products_rule_has_no_notify_pair_and_empty_credential_risk_set(self):
        profile = autoimport._chain_profile("jd_products")
        self.assertEqual(profile["notifyPair"], ())
        self.assertEqual(profile["credentialRiskErrorClasses"], frozenset())


class JackyunDailyRuleTests(TestCase):
    """New jackyun_daily rule (docs/jackyun-daily-task-queue-20261206/方案.md
    §4 item 1): five dependent sources (products/inventory/inventory_age/
    sales/combos) for the one Jackyun account, due at 00:10 Beijing time --
    same claim/report/finalize shape as jd_market/jd_products's independent
    per-source rows (all/some/none succeeded maps to finished/finished
    (partial)/failed), no notify pairing, empty credential-risk set (方案.md
    §3 item 7: both needs_human error classes never auto-retry regardless)."""

    def test_due_task_created_shortly_after_midnight_with_five_sources_and_jackyun_daily_module_keys(self):
        # 00:10 is the earliest schedule of any chain (every jd_* rule is
        # 08:50 or later) -- this exercises `_create_due_tasks`'s own
        # `current_time < schedule.at` gate right at the edge of the Beijing
        # calendar day, not only the late-morning instants every other
        # chain's own due-task test freezes at.
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["chain"], "jackyun_daily")
        self.assertEqual(claimed["ruleKey"], "jackyun-daily")
        self.assertEqual(claimed["accountKey"], "jackyun-main")
        self.assertEqual(claimed["browserGroup"], "jackyun")
        self.assertEqual(sorted(claimed["sources"]), sorted(JACKYUN_DAILY_RULE["sources"]))
        results = AutomationModuleResult.objects.filter(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(
            sorted(result.module_key for result in results),
            sorted(f"jackyun_daily.{source}" for source in JACKYUN_DAILY_RULE["sources"]),
        )

    def test_not_claimable_one_minute_before_the_scheduled_time(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 9)):
            claimed = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(claimed)

    def test_all_five_sources_succeeded_is_finished_complete(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "completed", "rowCount": 1,
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")

    def test_one_of_five_failed_is_finished_partial_not_fully_succeeded(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "completed", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "blocked_by_inventory",
                "errorClass": "JACKYUN_SALES_BLOCKED_BY_INVENTORY",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JACKYUN_SALES_BLOCKED_BY_INVENTORY",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

    def test_zero_of_five_succeeded_is_failed(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "export_or_import_incomplete",
                    "errorClass": "JACKYUN_DAILY_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JACKYUN_DAILY_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        self.assertEqual(run.plan_summary["finalOutcome"], "failed")

    def test_needs_human_never_auto_retried_even_after_retry_interval_elapses(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "needs_human", "errorClass": "MANUAL_ACTION_LOGIN_REQUIRED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        # jackyun_daily's credentialRiskErrorClasses is empty, so needs_human
        # never stamps noAutoRetry -- it is already excluded from
        # _requeue_due_retries by overall_status alone.
        self.assertIsNone(run.plan_summary.get("noAutoRetry"))
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 4, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "needs_human")

    def test_ordinary_failure_is_requeued_after_retry_interval(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            for source in claimed["sources"]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "failed", "stage": "export_or_import_incomplete",
                    "errorClass": "JACKYUN_DAILY_AUTOIMPORT_FAILED",
                })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JACKYUN_DAILY_AUTOIMPORT_FAILED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 40)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(retried)  # Before retry.intervalMinutes (60) elapses, nothing else is due.
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "failed")
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 1, 11)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["ruleKey"], "jackyun-daily")
        self.assertEqual(sorted(retried["sources"]), sorted(JACKYUN_DAILY_RULE["sources"]))

    def test_partial_retry_only_re_offers_the_still_failed_sources(self):
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 0, 10)):
            claimed = autoimport.tick_and_claim("helper-5791")
            sources = claimed["sources"]
            for source in sources[:-1]:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": source, "status": "imported", "stage": "completed", "rowCount": 1,
                })
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": sources[-1], "status": "failed", "stage": "blocked_by_inventory",
                "errorClass": "JACKYUN_SALES_BLOCKED_BY_INVENTORY",
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final", "outcome": "finished", "errorClass": "JACKYUN_SALES_BLOCKED_BY_INVENTORY",
            })
        with _rules_file(JACKYUN_DAILY_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 1, 11)):
            retried = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(retried)
        self.assertEqual(retried["sources"], [sources[-1]])
        self.assertEqual(sorted(retried["completedSources"]), sorted(sources[:-1]))

    def test_jackyun_daily_rule_has_no_notify_pair_and_empty_credential_risk_set(self):
        profile = autoimport._chain_profile("jackyun_daily")
        self.assertEqual(profile["notifyPair"], ())
        self.assertEqual(profile["credentialRiskErrorClasses"], frozenset())

    def test_jackyun_group_does_not_block_or_get_blocked_by_jd_group(self):
        # jackyun_daily's own browserGroup ("jackyun") is independent of every
        # jd_* chain's "jd" group at the backend running_groups level -- both
        # may be `running` at once (方案.md §4: "进 legacy 槽"只在 helper 槛位层
        # 面互斥，不在后端 running_groups 层面；helper 槛位互斥由调度器自己的
        # excludeBrowserGroups 预判与 abandon(helper_busy) 兜底处理，不是本函数
        # 的职责)。
        combined = {"rules": [JACKYUN_DAILY_RULE, PRODUCTS_EQUIPMENT_RULE]}
        with _rules_file(combined), _frozen_beijing_time(_beijing(2026, 12, 6, 10, 0)):
            jackyun_claim = autoimport.tick_and_claim("helper-5791")
            products_claim = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(jackyun_claim)
        self.assertIsNotNone(products_claim)
        self.assertEqual(jackyun_claim["chain"], "jackyun_daily")
        self.assertEqual(products_claim["chain"], "jd_products")


class SameAccountMutualExclusionRaceTests(TestCase):
    """阻断 (反审 2026-12 第二轮): tick_and_claim's upfront running_subjects
    snapshot is read without a lock; a second row-level recheck (with its
    own select_for_update) immediately before claiming a candidate must
    still refuse it if another run under the same subject_key is already
    running -- even when the upfront snapshot was stale (as a concurrent
    caller's read could be)."""

    def test_stale_running_subjects_snapshot_is_caught_by_the_row_level_recheck(self):
        # EQUIPMENT_ONLY_RULES: isolates this test to a single subject_key so
        # the unrelated cutmeat rule (a different account) cannot be claimed
        # instead and be mistaken for the behaviour under test.
        with _rules_file(EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            first = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(first)
        self.assertEqual(first["accountKey"], "jd-yiyong-director")
        # Simulate a second pending_claim row for the *same* subject_key
        # (e.g. a stray backfill row) that a stale upfront snapshot would
        # have missed -- directly bypass the snapshot by patching it empty,
        # so only the row-level recheck inside the candidate loop can still
        # refuse to claim this account's second row while its first run is
        # `running`.
        second_run = AutomationLogicalRun.objects.create(
            chain_key="jd_promotion", subject_key="jd-yiyong-director",
            plan_date=date(2026, 12, 4), business_range={}, trigger_source="backfill",
            plan_summary={"ruleKey": "jd-promotion-equipment-daily", "sources": ["daily_gap"], "retry": PROMOTION_EQUIPMENT_RULE["retry"]},
            overall_status="pending_claim",
        )
        AutomationModuleResult.objects.create(
            logical_run_id=second_run.logical_run_id, module_key="jd_promotion.daily_gap",
            subject_key="jd-yiyong-director", dataset="daily_gap", date_range="2026-12-04",
        )
        with _rules_file(EQUIPMENT_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 1)), \
                patch("workflow.autoimport._running_subjects_snapshot", return_value=set()):
            # Only the upfront snapshot is faked stale (empty); every other
            # query in this tick (due-task/retry/expire helpers, and -- the
            # thing actually under test -- the row-level recheck inside the
            # candidate loop) still runs for real and unmocked.
            second_claim = autoimport.tick_and_claim("helper-5791")
        self.assertIsNone(second_claim)
        second_run.refresh_from_db()
        self.assertEqual(second_run.overall_status, "pending_claim")


class HistoryBackfillTests(TestCase):
    """Yesterday's data decides the day's own task; older missing days get a run of their own."""

    RULES = {"rules": [PRODUCTS_EQUIPMENT_RULE]}
    OLD_DAYS = ["2026-11-28", "2026-12-01"]

    def claim(self, hour, minute, rules=None):
        with _rules_file(rules or self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, hour, minute)):
            return autoimport.tick_and_claim("helper-5791")

    def report(self, task, hour, minute, sources, outcome="finished", error=None, source_error=None):
        with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, hour, minute)):
            for source, (status, gap) in sources.items():
                autoimport.report_source(task["logicalRunId"], task["attemptId"], {
                    "kind": "source", "source": source, "status": status, "stage": "x",
                    **({"historyMissingDates": gap} if gap is not None else {}),
                    **({"errorClass": source_error} if source_error else {}),
                })
            autoimport.report_final(task["logicalRunId"], task["attemptId"], {
                "kind": "final", "outcome": outcome, **({"errorClass": error} if error else {})})

    def finish_daily(self, sku_gap, spu_gap=()):
        task = self.claim(10, 0)
        self.assertEqual(task["scope"], "daily")
        self.report(task, 10, 5, {"product_master": ("imported", None), "sku_daily": ("imported", list(sku_gap)),
                                  "spu_daily": ("duplicate", list(spu_gap))})
        return AutomationLogicalRun.objects.get(logical_run_id=task["logicalRunId"])

    def history(self):
        return AutomationLogicalRun.objects.filter(trigger_source="backfill").first()

    def test_old_gap_leaves_the_day_finished_and_creates_one_backfill_run(self):
        daily = self.finish_daily(self.OLD_DAYS)
        self.assertEqual((daily.overall_status, daily.plan_summary["finalOutcome"]), ("finished", "finished"))
        self.assertIsNone(self.claim(10, 6))  # created, but waits one retry interval
        self.assertEqual(self.history().plan_summary["historyGap"], {"sku_daily": self.OLD_DAYS})
        self.assertIsNone(self.claim(11, 5))
        task = self.claim(11, 7)
        self.assertEqual((task["scope"], task["sources"], task["completedSources"]), ("history", ["sku_daily"], []))
        rows = list_logical_runs(parse_run_list_options({}, page=1, page_size=10))["items"]
        self.assertEqual(sorted((row["triggerSource"], row["historyMissingDays"]) for row in rows), [("backfill", 2), ("schedule", 2)])

    def test_no_gap_creates_nothing(self):
        self.finish_daily([])
        self.claim(11, 30)
        self.assertIsNone(self.history())

    def test_partial_backfill_retries_hourly_and_never_touches_the_day(self):
        daily = self.finish_daily(self.OLD_DAYS)
        self.claim(10, 6)
        task = self.claim(11, 10)
        self.report(task, 11, 20, {"sku_daily": ("partial", ["2026-11-28"])}, source_error="JD_PRODUCTS_SKU_DAILY_PAGE_TIMEOUT")
        run = self.history()
        self.assertEqual((run.overall_status, run.plan_summary["finalOutcome"]), ("finished", "partial"))
        self.assertEqual(run.plan_summary["historyGap"], {"sku_daily": ["2026-11-28"]})
        self.assertEqual(run.plan_summary["sourceErrors"], {"sku_daily": "JD_PRODUCTS_SKU_DAILY_PAGE_TIMEOUT"})
        self.assertIsNone(self.claim(12, 19))
        again = self.claim(12, 21)
        self.report(again, 12, 30, {"sku_daily": ("imported", [])})
        run.refresh_from_db()
        self.assertEqual((run.overall_status, run.plan_summary["finalOutcome"]), ("finished", "finished"))
        self.assertIsNone(self.claim(14, 0))
        daily.refresh_from_db()
        self.assertEqual(daily.plan_summary["finalOutcome"], "finished")
        self.assertEqual(AutomationAttempt.objects.filter(logical_run_id=daily.logical_run_id).count(), 1)

    def test_backfill_needing_a_person_is_not_retried(self):
        self.finish_daily(self.OLD_DAYS)
        self.claim(10, 6)
        task = self.claim(11, 10)
        self.report(task, 11, 20, {"sku_daily": ("failed", None)}, outcome="needs_human", error="JD_PRODUCTS_LOGIN_MANUAL_ACTION")
        self.assertIsNone(self.claim(15, 0))
        self.assertEqual(self.history().overall_status, "needs_human")

    def test_unfinished_day_gets_no_backfill(self):
        # Decoupled per-source backfill: 1 failed source inside a multi-source rule
        # does NOT block backfill for the other succeeded sources when the run
        # ends as finished+partial; needs_human MUST still block backfill (fail-safe).
        AutomationLogicalRun.objects.all().delete()
        task = self.claim(10, 0)
        self.report(task, 10, 5, {"product_master": ("failed", None), "sku_daily": ("imported", self.OLD_DAYS),
                                  "spu_daily": ("imported", [])}, outcome="finished")
        self.claim(10, 30)
        history = self.history()
        self.assertIsNotNone(history)
        self.assertEqual(history.plan_summary["sources"], ["sku_daily"])
        self.assertEqual(history.plan_summary["historyGap"], {"sku_daily": self.OLD_DAYS})

        AutomationLogicalRun.objects.all().delete()
        task = self.claim(10, 0)
        self.report(task, 10, 5, {"product_master": ("failed", None), "sku_daily": ("imported", self.OLD_DAYS),
                                  "spu_daily": ("imported", [])}, outcome="needs_human", error="JD_PRODUCTS_LOGIN_MANUAL_ACTION")
        self.claim(10, 30)
        self.assertIsNone(self.history())

    def test_due_daily_tasks_go_before_backfill(self):
        rules = {"rules": [PRODUCTS_EQUIPMENT_RULE, {**PRODUCTS_CHUDIAN_RULE, "schedule": {"kind": "daily", "at": "11:30"}}]}
        self.finish_daily(self.OLD_DAYS)
        self.claim(10, 6)
        first = self.claim(11, 30, rules)
        self.assertEqual((first["accountKey"], first["scope"]), (PRODUCTS_CHUDIAN_RULE["accountKey"], "daily"))

    def test_backfill_is_not_started_after_the_cutoff_and_expires_with_the_day(self):
        self.finish_daily(self.OLD_DAYS)
        self.claim(21, 50)  # created here, so first due at 22:50
        self.assertIsNone(self.claim(23, 31))
        with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 6, 9, 0)):
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
        self.assertEqual((self.history().overall_status, self.history().plan_summary["lastErrorClass"]), ("failed", "expired"))

    def test_backfill_that_could_not_start_before_the_cutoff_is_not_created(self):
        self.finish_daily(self.OLD_DAYS)
        self.claim(22, 30)  # first due at 23:30, after the cutoff
        self.assertIsNone(self.history())

    def test_backfill_reported_as_complete_with_old_gaps_left_counts_as_partial(self):
        self.finish_daily(self.OLD_DAYS)
        self.claim(10, 6)
        task = self.claim(11, 10)
        with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 20)):
            reported = autoimport.report_source(task["logicalRunId"], task["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "imported", "stage": "x", "historyMissingDates": ["2026-11-28"]})
        self.assertEqual(reported["status"], "partial")
        self.assertEqual(AutomationModuleResult.objects.get(logical_run_id=task["logicalRunId"], dataset="sku_daily").business_state, "partial")

    def test_backfill_closed_for_today_keeps_its_gap_and_is_not_retried(self):
        for stage, status, error in (
            ("history_daily_quota", "imported", None),
            ("throttled", "duplicate", "JD_PRODUCTS_CS_MANAGER_PROMOTED_HTTP_403"),
            ("no_permission", "duplicate", "JD_PRODUCTS_CS_MANAGER_ORDERS_NO_PERMISSION"),
            ("old_days_unavailable", "duplicate", "TMALL_DAILY_PLAN_UNCLASSIFIED"),
        ):
            with self.subTest(stage=stage):
                AutomationLogicalRun.objects.all().delete()
                self.finish_daily(self.OLD_DAYS)
                self.claim(10, 6)
                task = self.claim(11, 10)
                with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 20)):
                    autoimport.report_source(task["logicalRunId"], task["attemptId"], {
                        "kind": "source", "source": "sku_daily", "status": status, "stage": stage,
                        "historyMissingDates": ["2026-11-28"], **({"errorClass": error} if error else {})})
                    autoimport.report_final(task["logicalRunId"], task["attemptId"], {"kind": "final", "outcome": "finished"})
                run = self.history()
                self.assertEqual((run.overall_status, run.plan_summary["finalOutcome"]), ("finished", "finished"))
                self.assertEqual(run.plan_summary["historyGap"], {"sku_daily": ["2026-11-28"]})
                self.assertEqual([item["errorClass"] for item in run.plan_summary.get("attemptErrors", [])], [error] if error else [])
                self.assertIsNone(self.claim(14, 0))

    def test_backfill_cannot_be_requeued_after_the_cutoff(self):
        self.finish_daily(self.OLD_DAYS)
        self.claim(10, 6)
        task = self.claim(11, 10)
        self.report(task, 11, 20, {"sku_daily": ("failed", None)}, outcome="failed", error="x")
        run_id = task["logicalRunId"]
        with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 23, 31)):
            with self.assertRaises(WorkflowApiError) as context:
                autoimport.requeue(run_id)
        self.assertEqual((context.exception.code, context.exception.status), ("conflict", 409))
        with _rules_file(self.RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 0)):
            self.assertEqual(autoimport.requeue(run_id), {"status": "pending_claim"})

    def test_history_list_may_hold_a_full_90_day_window(self):
        self.assertTrue(autoimport._valid_history_dates([str(date(2026, 9, 1) + timedelta(days=day)) for day in range(90)]))

    def test_rejects_malformed_history_dates(self):
        task = self.claim(10, 0)
        for value in ("2026-12-01", ["2026-12-1"], ["2026-02-30"], ["2026-12-01", "2026-12-01"], [1],
                      [str(date(2026, 9, 1) + timedelta(days=day)) for day in range(91)]):
            with self.subTest(value=value), self.assertRaises(WorkflowApiError):
                autoimport.report_source(task["logicalRunId"], task["attemptId"], {
                    "kind": "source", "source": "sku_daily", "status": "imported", "stage": "x", "historyMissingDates": value})


class EmptyPendingSourcesFinalizationTests(TestCase):
    """阻断 (反审 2026-12 第二轮): a pending_claim row whose sources are
    already all succeeded/verified (report_final lost after a heartbeat-
    stale reclaim) must be finalized directly from tick_and_claim, never
    handed out as an empty `sources: []` task."""

    def test_already_complete_run_is_finalized_without_spending_an_attempt(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source", "source": "daily_gap", "status": "duplicate", "stage": "2026-12-03",
                "successDateCount": 1, "failedDateCount": 0, "batchIds": ["batch-2026-12-03"],
            })
        # report_final never arrives; simulate the heartbeat going stale and
        # the run being recycled back to pending_claim by _reclaim_stale_running,
        # even though the one source underneath it already succeeded.
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 20)):
            reclaim_tick = autoimport.tick_and_claim("helper-5791")
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        # _reclaim_stale_running put it back to pending_claim (15-minute
        # heartbeat-stale window elapsed); tick_and_claim's own candidate
        # loop then immediately finalized it as finished, rather than
        # returning it as the next claimed task.
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")
        attempts_after = AutomationAttempt.objects.filter(logical_run_id=claimed["logicalRunId"]).count()
        # Only the original claim's attempt exists -- no second attempt was
        # created to hand out an empty sources list.
        self.assertEqual(attempts_after, 1)
        if reclaim_tick is not None:
            self.assertNotEqual(reclaim_tick["logicalRunId"], claimed["logicalRunId"])


class ChainScopedQueriesTests(TestCase):
    """Confirms claim/report/requeue never leak across chains by accident --
    each operates only on logical runs whose chain is in CHAIN_PROFILES, and
    report_source's module_key lookup is scoped to the run's own chain_key."""

    def test_requeue_rejects_unknown_logical_run_id(self):
        import uuid
        with self.assertRaises(WorkflowApiError) as context:
            autoimport.requeue(str(uuid.uuid4()))
        self.assertEqual(context.exception.code, "not_found")

    def test_report_source_rejects_stale_attempt(self):
        with _rules_file(PROMOTION_ONLY_RULES), _frozen_beijing_time(_beijing(2026, 12, 4, 11, 0)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "failed"})
            with self.assertRaises(WorkflowApiError) as context:
                autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                    "kind": "source", "source": "daily_gap", "status": "failed", "stage": "x",
                })
        self.assertEqual(context.exception.code, "attempt_not_current")


class JdSelfOperatedRuleTests(TestCase):
    """jd_self_operated autoimport rule: due at 08:40 Beijing time, browserGroup='jd',
    single source supply_chain_inventory, unlimited hourly retries until 23:00, and
    credential-risk error classes stamp noAutoRetry."""

    SELF_OPERATED_RULES = {
        "rules": [
            {
                "ruleKey": "jd-self-operated-daily",
                "chain": "jd_self_operated",
                "accountKey": "jd-self-operated-masitu",
                "browserGroup": "jd",
                "sources": ["supply_chain_inventory"],
                "schedule": {"kind": "daily", "at": "08:40"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": None},
                "enabled": True,
            },
        ],
    }

    def test_due_at_0840_claims_and_finishes_cleanly(self):
        with _rules_file(self.SELF_OPERATED_RULES), _frozen_beijing_time(_beijing(2026, 12, 18, 8, 39)):
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
        with _rules_file(self.SELF_OPERATED_RULES), _frozen_beijing_time(_beijing(2026, 12, 18, 8, 40)):
            claimed = autoimport.tick_and_claim("helper-5791")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["ruleKey"], "jd-self-operated-daily")
            self.assertEqual(claimed["chain"], "jd_self_operated")
            self.assertEqual(claimed["accountKey"], "jd-self-operated-masitu")
            self.assertEqual(claimed["browserGroup"], "jd")
            self.assertEqual(claimed["sources"], ["supply_chain_inventory"])
            autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "source",
                "source": "supply_chain_inventory",
                "status": "imported",
                "stage": "verified",
                "batchId": "batch-selfop-1",
                "rowCount": 86,
            })
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final",
                "outcome": "finished",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")

    def test_credential_risk_stamps_no_auto_retry(self):
        with _rules_file(self.SELF_OPERATED_RULES), _frozen_beijing_time(_beijing(2026, 12, 18, 8, 40)):
            claimed = autoimport.tick_and_claim("helper-5791")
            autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {
                "kind": "final",
                "outcome": "needs_human",
                "errorClass": "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED",
            })
        run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
        self.assertEqual(run.overall_status, "needs_human")
        self.assertTrue(run.plan_summary.get("noAutoRetry"))


class LateSiblingBackfillAndTrialPauseRequeueTests(TestCase):
    """Regression coverage for 1-C:
    1. Late-recovered sibling source merges into an already-finished backfill run (without interrupting a running one).
    2. pause_trial_today preserves partial succeeded child sources instead of overwriting to failed.
    3. requeue (and resume_trial_today) clears trialPausedToday and trial_paused_rules file state so claim succeeds.
    """

    TRIAL_PRODUCTS_RULES = {
        "rules": [
            {
                **PRODUCTS_EQUIPMENT_RULE,
                "trial": True,
            }
        ]
    }

    def test_late_recovered_sibling_merges_into_finished_backfill_and_respects_running_backfill(self):
        # 10:00: schedule run succeeds on sku_daily (with old gap), fails on spu_daily
        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            first = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(first["logicalRunId"], first["attemptId"], {
                "kind": "source", "source": "product_master", "status": "imported", "stage": "ok",
            })
            autoimport.report_source(first["logicalRunId"], first["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "imported", "stage": "ok",
                "historyMissingDates": ["2026-11-28"],
            })
            autoimport.report_source(first["logicalRunId"], first["attemptId"], {
                "kind": "source", "source": "spu_daily", "status": "failed", "stage": "err",
                "errorClass": "JD_PRODUCTS_SPU_DAILY_TIMEOUT",
            })
            autoimport.report_final(first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "finished"})

        # 10:06: creates backfill run for sku_daily (due at 11:06)
        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 6)):
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
        backfill = AutomationLogicalRun.objects.get(trigger_source="backfill")
        self.assertEqual(backfill.plan_summary["sources"], ["sku_daily"])

        # 11:06: schedule retry is claimed first (daily priority > backfill), spu_daily still fails once more
        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 6)):
            retry1 = autoimport.tick_and_claim("helper-5791")
            self.assertEqual(retry1["scope"], "daily")
            autoimport.report_source(retry1["logicalRunId"], retry1["attemptId"], {
                "kind": "source", "source": "spu_daily", "status": "failed", "stage": "err",
                "errorClass": "JD_PRODUCTS_SPU_DAILY_TIMEOUT",
            })
            autoimport.report_final(retry1["logicalRunId"], retry1["attemptId"], {"kind": "final", "outcome": "failed"})

        # 11:08: backfill for sku_daily is claimed and finishes completely (`overall_status == "finished"`)
        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 8)):
            bf1 = autoimport.tick_and_claim("helper-5791")
            self.assertEqual((bf1["scope"], bf1["sources"]), ("history", ["sku_daily"]))
            autoimport.report_source(bf1["logicalRunId"], bf1["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "imported", "stage": "ok",
                "historyMissingDates": [],
            })
            autoimport.report_final(bf1["logicalRunId"], bf1["attemptId"], {"kind": "final", "outcome": "finished"})
        backfill.refresh_from_db()
        self.assertEqual((backfill.overall_status, backfill.plan_summary["finalOutcome"]), ("finished", "finished"))

        # 12:10: schedule retry succeeds on spu_daily AND reports historyMissingDates=["2026-11-29"]!
        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 10)):
            retry2 = autoimport.tick_and_claim("helper-5791")
            self.assertEqual((retry2["scope"], retry2["sources"]), ("daily", ["spu_daily"]))
            # Simulate backfill temporarily `running` during a concurrent tick -> must NOT interrupt running backfill
            AutomationLogicalRun.objects.filter(pk=backfill.pk).update(overall_status="running")
            autoimport.report_source(retry2["logicalRunId"], retry2["attemptId"], {
                "kind": "source", "source": "spu_daily", "status": "imported", "stage": "ok",
                "historyMissingDates": ["2026-11-29"],
            })
            autoimport.report_final(retry2["logicalRunId"], retry2["attemptId"], {"kind": "final", "outcome": "finished"})
            autoimport._create_history_tasks(
                _beijing(2026, 12, 5, 12, 11),
                date(2026, 12, 5),
                autoimport.load_rules(),
            )
            backfill.refresh_from_db()
            self.assertEqual(backfill.overall_status, "running")
            self.assertEqual(backfill.plan_summary["sources"], ["sku_daily"])
            # Restore backfill to its real `finished` state; next tick merges `spu_daily` and claims ONLY `spu_daily`!
            AutomationLogicalRun.objects.filter(pk=backfill.pk).update(overall_status="finished")

        with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 12)):
            bf2 = autoimport.tick_and_claim("helper-5791")
        self.assertIsNotNone(bf2)
        self.assertEqual(bf2["logicalRunId"], str(backfill.logical_run_id))
        self.assertEqual(bf2["scope"], "history")
        self.assertEqual(bf2["sources"], ["spu_daily"])
        self.assertEqual(bf2["completedSources"], ["sku_daily"])

    def test_pause_trial_today_preserves_partial_and_requeue_clears_pause_deadlock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            trial_file = Path(tmp) / "autoimport_trial_state.json"
            with patch("workflow.autoimport._trial_state_path", return_value=trial_file):
                with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
                    claimed = autoimport.tick_and_claim("helper-5791")
                    autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                        "kind": "source", "source": "product_master", "status": "imported", "stage": "ok",
                    })
                    autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                        "kind": "source", "source": "sku_daily", "status": "failed", "stage": "err",
                        "errorClass": "JD_PRODUCTS_SKU_DAILY_TIMEOUT",
                    })
                    autoimport.report_source(claimed["logicalRunId"], claimed["attemptId"], {
                        "kind": "source", "source": "spu_daily", "status": "failed", "stage": "err",
                        "errorClass": "JD_PRODUCTS_SPU_DAILY_TIMEOUT",
                    })
                    autoimport.report_final(claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"})

                    # Pause trial today: partial run MUST stay finished + partial (never overwritten to failed!)
                    paused = autoimport.pause_trial_today("jd-products-equipment-daily")
                    self.assertTrue(paused["paused"])
                    run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
                    self.assertEqual(run.overall_status, "finished")
                    self.assertEqual(run.plan_summary["finalOutcome"], "partial")
                    self.assertTrue(run.plan_summary.get("trialPausedToday"))
                    pm_row = AutomationModuleResult.objects.get(logical_run_id=run.logical_run_id, dataset="product_master")
                    self.assertEqual((pm_row.import_status, pm_row.business_state), ("succeeded", "verified"))

                # Hourly retry tick while paused must NOT auto-requeue or claim
                with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 30)):
                    self.assertIsNone(autoimport.tick_and_claim("helper-5791"))

                # Admin calls requeue -> clears trialPausedToday AND file-level trial_paused_rules, unlocking claim!
                with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 35)):
                    req_res = autoimport.requeue(claimed["logicalRunId"])
                    self.assertEqual(req_res, {"status": "pending_claim"})
                    self.assertEqual(autoimport.load_paused_trial_rules(date(2026, 12, 5)), set())
                    reclaimed = autoimport.tick_and_claim("helper-5791")
                    self.assertIsNotNone(reclaimed)
                    self.assertEqual(sorted(reclaimed["sources"]), ["sku_daily", "spu_daily"])
                    self.assertEqual(reclaimed["completedSources"], ["product_master"])
                    autoimport.report_abandon(reclaimed["logicalRunId"], reclaimed["attemptId"], {"kind": "abandon", "reason": "lock_busy"})

                # Pause again while pending_claim (with partial progress) and resume via resume_trial_today
                with _rules_file(self.TRIAL_PRODUCTS_RULES), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 45)):
                    autoimport.pause_trial_today("jd-products-equipment-daily")
                    run.refresh_from_db()
                    self.assertEqual((run.overall_status, run.plan_summary["finalOutcome"]), ("finished", "partial"))
                    resumed = autoimport.resume_trial_today("jd-products-equipment-daily")
                    self.assertFalse(resumed["paused"])
                    self.assertEqual(resumed["trialPausedRules"], [])
                    claimed_after_resume = autoimport.tick_and_claim("helper-5791")
                    self.assertIsNotNone(claimed_after_resume)
                    self.assertEqual(sorted(claimed_after_resume["sources"]), ["sku_daily", "spu_daily"])


class AuxEmptyStopLossTests(TestCase):
    PRODUCTS_WITH_SEARCH_WORDS_RULE = {
        "ruleKey": "jd-products-equipment-daily",
        "chain": "jd_products",
        "accountKey": "jd-yiyong-director",
        "browserGroup": "jd",
        "sources": ["product_master", "sku_daily", "spu_daily", "search_words"],
        "schedule": {"kind": "daily", "at": "10:00"},
        "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": None},
        "enabled": True,
    }
    RULES_CFG = {"rules": [PRODUCTS_WITH_SEARCH_WORDS_RULE]}

    def test_jd_products_search_words_empty_stops_after_two_consecutive_attempts_and_allows_manual_requeue(self):
        # Attempt 1: primary sources succeed, search_words returns JD_PRODUCTS_SEARCH_WORDS_EMPTY -> still partial
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            c1 = autoimport.tick_and_claim("helper-5791")
            self.assertIsNotNone(c1)
            for src in ("product_master", "sku_daily", "spu_daily"):
                autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                    "kind": "source", "source": src, "status": "imported", "stage": "ok",
                })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c1["logicalRunId"], c1["attemptId"], {"kind": "final", "outcome": "finished"})

        run = AutomationLogicalRun.objects.get(logical_run_id=c1["logicalRunId"])
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)

        # Attempt 2 (1h later): search_words empty again -> transitions to partial_aux_empty stop-loss
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 5)):
            c2 = autoimport.tick_and_claim("helper-5791")
            self.assertIsNotNone(c2)
            self.assertEqual(c2["sources"], ["search_words"])
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c2["logicalRunId"], c2["attemptId"], {"kind": "final", "outcome": "finished"})

        run.refresh_from_db()
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial_aux_empty")
        self.assertEqual(run.plan_summary["auxEmptyStoppedSources"], ["search_words"])
        self.assertIn("主表已入库", run.plan_summary["auxEmptyStopReason"])
        sw_row = AutomationModuleResult.objects.get(logical_run_id=run.logical_run_id, dataset="search_words")
        self.assertEqual(sw_row.evidence_source, "aux_empty_stopped")

        # Next retry interval must NOT auto-requeue and next_retry_at is None
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 15)):
            self.assertIsNone(autoimport.next_retry_at(run, self.PRODUCTS_WITH_SEARCH_WORDS_RULE, _beijing(2026, 12, 5, 12, 15)))
            self.assertIsNone(autoimport.tick_and_claim("helper-5791"))

        # Query projection exposes stop-loss fields and classifies under partial (not finished)
        with _rules_file(self.RULES_CFG):
            partial_list = list_logical_runs(parse_run_list_options({"overallStatus": "partial"}, page=1, page_size=20))
            self.assertEqual(len(partial_list["items"]), 1)
            proj = partial_list["items"][0]
            self.assertEqual(proj["finalOutcome"], "partial_aux_empty")
            self.assertEqual(proj["auxEmptyStoppedSources"], ["search_words"])
            self.assertIn("主表已入库", proj["auxEmptyStopReason"])
            finished_list = list_logical_runs(parse_run_list_options({"overallStatus": "finished"}, page=1, page_size=20))
            self.assertEqual(finished_list["items"], [])

        # Yesterday's partial_aux_empty is NOT expired to failed/expired on the next day
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 6, 9, 0)):
            autoimport.tick_and_claim("helper-5791")
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial_aux_empty")

        # Admin manual requeue is allowed and clears stop-loss flags + evidence_source
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 13, 0)):
            res = autoimport.requeue(str(run.logical_run_id))
            self.assertEqual(res, {"status": "pending_claim"})
            run.refresh_from_db()
            sw_row.refresh_from_db()
            self.assertEqual(run.overall_status, "pending_claim")
            self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)
            self.assertNotIn("auxEmptyStopReason", run.plan_summary)
            self.assertEqual(sw_row.evidence_source, "")
            c3 = autoimport.tick_and_claim("helper-5791")
            self.assertIsNotNone(c3)
            self.assertEqual(c3["sources"], ["search_words"])
            autoimport.report_source(c3["logicalRunId"], c3["attemptId"], {
                "kind": "source", "source": "search_words", "status": "imported", "stage": "ok",
            })
            autoimport.report_final(c3["logicalRunId"], c3["attemptId"], {"kind": "final", "outcome": "finished"})
        run.refresh_from_db()
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "finished")
        self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)

    def test_aux_empty_stop_loss_does_not_fire_if_primary_failed_or_non_consecutive(self):
        # Case 1: sku_daily also failed alongside search_words across 2 attempts -> stays partial
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            c1 = autoimport.tick_and_claim("helper-5791")
            for src in ("product_master", "spu_daily"):
                autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                    "kind": "source", "source": src, "status": "imported", "stage": "ok",
                })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SKU_TIMEOUT",
            })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c1["logicalRunId"], c1["attemptId"], {"kind": "final", "outcome": "finished"})

        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 5)):
            c2 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SKU_TIMEOUT",
            })
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c2["logicalRunId"], c2["attemptId"], {"kind": "final", "outcome": "finished"})

        run = AutomationLogicalRun.objects.get(logical_run_id=c1["logicalRunId"])
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

        # Case 2: sku_daily now succeeds, but search_words had a different error in between -> non-consecutive
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 10)):
            c3 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c3["logicalRunId"], c3["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "imported", "stage": "ok",
            })
            autoimport.report_source(c3["logicalRunId"], c3["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_TIMEOUT",
            })
            autoimport.report_final(c3["logicalRunId"], c3["attemptId"], {"kind": "final", "outcome": "finished"})
        run.refresh_from_db()
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 13, 15)):
            c4 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c4["logicalRunId"], c4["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c4["logicalRunId"], c4["attemptId"], {"kind": "final", "outcome": "finished"})
        run.refresh_from_db()
        # Only 1 consecutive EMPTY after TIMEOUT -> still partial!
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")

        # Next attempt is second consecutive EMPTY -> now stop-loss triggers!
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 14, 20)):
            c5 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c5["logicalRunId"], c5["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c5["logicalRunId"], c5["attemptId"], {"kind": "final", "outcome": "finished"})
        run.refresh_from_db()
        self.assertEqual(run.plan_summary["finalOutcome"], "partial_aux_empty")

    def test_aux_empty_stop_loss_does_not_fire_on_failed_crash_after_primary_recovers_trigger_a(self):
        # Attempt 1 & 2: sku_daily fails while search_words fails with EMPTY -> 2 stale EMPTY errors accumulated
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            c1 = autoimport.tick_and_claim("helper-5791")
            for src in ("product_master", "spu_daily"):
                autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                    "kind": "source", "source": src, "status": "imported", "stage": "ok",
                })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SKU_TIMEOUT",
            })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c1["logicalRunId"], c1["attemptId"], {"kind": "final", "outcome": "finished"})

        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 5)):
            c2 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SKU_TIMEOUT",
            })
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c2["logicalRunId"], c2["attemptId"], {"kind": "final", "outcome": "finished"})

        # Attempt 3: sku_daily recovers, then runner crashes with outcome="failed" without probing search_words
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 10)):
            c3 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c3["logicalRunId"], c3["attemptId"], {
                "kind": "source", "source": "sku_daily", "status": "imported", "stage": "ok",
            })
            autoimport.report_final(c3["logicalRunId"], c3["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_PRODUCTS_BROWSER_CRASH",
            })

        run = AutomationLogicalRun.objects.get(logical_run_id=c1["logicalRunId"])
        sw_row = AutomationModuleResult.objects.get(logical_run_id=run.logical_run_id, dataset="search_words")
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)
        self.assertNotIn("auxEmptyStopReason", run.plan_summary)
        self.assertNotEqual(sw_row.evidence_source, "aux_empty_stopped")

    def test_aux_empty_stop_loss_requeue_clears_final_outcome_and_failed_retry_stays_partial_trigger_b(self):
        # Reach partial_aux_empty across 2 attempts
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 10, 0)):
            c1 = autoimport.tick_and_claim("helper-5791")
            for src in ("product_master", "sku_daily", "spu_daily"):
                autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                    "kind": "source", "source": src, "status": "imported", "stage": "ok",
                })
            autoimport.report_source(c1["logicalRunId"], c1["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c1["logicalRunId"], c1["attemptId"], {"kind": "final", "outcome": "finished"})

        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 11, 5)):
            c2 = autoimport.tick_and_claim("helper-5791")
            autoimport.report_source(c2["logicalRunId"], c2["attemptId"], {
                "kind": "source", "source": "search_words", "status": "failed", "stage": "download",
                "errorClass": "JD_PRODUCTS_SEARCH_WORDS_EMPTY",
            })
            autoimport.report_final(c2["logicalRunId"], c2["attemptId"], {"kind": "final", "outcome": "finished"})

        run = AutomationLogicalRun.objects.get(logical_run_id=c1["logicalRunId"])
        self.assertEqual(run.plan_summary["finalOutcome"], "partial_aux_empty")

        # Admin manual requeue must clear finalOutcome alongside stop-loss flags
        with _rules_file(self.RULES_CFG), _frozen_beijing_time(_beijing(2026, 12, 5, 12, 0)):
            res = autoimport.requeue(str(run.logical_run_id))
            self.assertEqual(res, {"status": "pending_claim"})
            run.refresh_from_db()
            self.assertEqual(run.overall_status, "pending_claim")
            self.assertNotIn("finalOutcome", run.plan_summary)
            self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)
            self.assertNotIn("auxEmptyStopReason", run.plan_summary)

            # Manual retry crashes with outcome="failed" without observing search_words empty again
            c3 = autoimport.tick_and_claim("helper-5791")
            self.assertIsNotNone(c3)
            self.assertEqual(c3["sources"], ["search_words"])
            autoimport.report_final(c3["logicalRunId"], c3["attemptId"], {
                "kind": "final", "outcome": "failed", "errorClass": "JD_PRODUCTS_RUNNER_CRASH",
            })

        run.refresh_from_db()
        sw_row = AutomationModuleResult.objects.get(logical_run_id=run.logical_run_id, dataset="search_words")
        self.assertEqual(run.overall_status, "finished")
        self.assertEqual(run.plan_summary["finalOutcome"], "partial")
        self.assertNotIn("auxEmptyStoppedSources", run.plan_summary)
        self.assertNotIn("auxEmptyStopReason", run.plan_summary)
        self.assertNotEqual(sw_row.evidence_source, "aux_empty_stopped")


