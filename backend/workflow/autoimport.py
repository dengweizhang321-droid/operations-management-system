"""Business logic for the jd-logistics and jd-promotion task-queue pilots
(方案 B, 2026-12-03 / 2026-12-04). See
docs/jd-logistics-task-queue-20261203/方案.md §5/§7 and
docs/jd-promotion-task-queue-20261204/方案.md §3 for the product-level design
this module implements. Scope is deliberately narrow: this unit claims/
heartbeats/reports tasks into the three pre-existing automation_* tables
(automation_logical_runs/automation_attempts/automation_module_results); it
never writes automation_modules (see 方案.md "已定事项": "不写
automation_modules 行" -- module_key here is a plain string field, not a
foreign key into that registry table).

Multiple chains share this module (``jd_logistics``, ``jd_promotion``,
``jd_market``, ``jd_customer_service``, ``jd_products``), each backed by one
or more rules in autoimport_rules.json. Every behaviour that
differs per chain -- the module_key prefix, which error classes are a
"credential risk" that must additionally stamp noAutoRetry, and which
sources must be re-offered together for a shared daily notice -- is isolated
in CHAIN_PROFILES below; the state machine itself (claim/heartbeat/report/
reclaim/retry/expire) is chain-agnostic and must stay byte-for-byte identical
to the jd_logistics pilot's reviewed behaviour for jd_logistics tasks.

Timezone: workflow scheduling uses the fixed Asia/Shanghai calendar day
(docs/自动化/工作流北京时间.md, 2026-11-21 superseding the earlier host-local-
timezone decision), matching every other workflow's due-time judgment. 方案.md
itself says "按本机时区计算，和现有工作流一致" -- it was written referencing
that same "match the existing workflows" intent, not against the exact same
file; this module follows the file (the newer, explicit, global rule) rather
than the older host-local wording, and that choice is called out in this
unit's report for the user to confirm or override.

Error-code contract: the real tools/jd-logistics-session.ts `fail(code)`
helper raises `Error("JD_LOGISTICS_" + code)`, and the real
tools/autoimport/jd-logistics-runner.ts `loginNeedsHuman()` already classifies
*any* `JD_LOGISTICS_LOGIN_*` code as needing a human before this module ever
sees it -- the runner's own final report already carries outcome="needs_human"
in that case. This module does not re-derive needs_human from errorClass; it
only recognizes each chain's credential-risk codes (see CHAIN_PROFILES) to
additionally stamp `plan_summary.noAutoRetry=True`, per 方案.md §5.3's
"凭据风险" row. jd_promotion's needs_human codes
(JD_PROMOTION_LOGIN_MANUAL_ACTION / JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_
MANUAL_ACTION) are not further subdivided into a separate "never auto-retry
even once requeued" tier the way jd_logistics's three credential-risk codes
are -- 方案.md §3 item 3 only distinguishes "needs_human" (both login and
"禁止重建" cases) from ordinary retryable failure for jd_promotion, so its
credential-risk set is empty; needs_human already never auto-retries via
_requeue_due_retries regardless of noAutoRetry (see that function and
requeue() below -- noAutoRetry is informational only, read nowhere else in
this module).
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import re
import tempfile
import uuid
from datetime import date, datetime, time as day_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.db import IntegrityError, connection, transaction
from django.db.models import Case, Q, When
from django.utils import timezone as django_timezone

from .automation_models import (
    AutomationAttempt,
    AutomationLogicalRun,
    AutomationModuleResult,
)
from .errors import WorkflowApiError

BEIJING = ZoneInfo("Asia/Shanghai")

NATIVE_WORKFLOW_ID = "autoimport"
HEARTBEAT_STALE_AFTER = timedelta(minutes=15)
# 阻断2 (方案.md §5.3): a rule without an explicit retry.maxAttempts in
# config/autoimport-rules.json gets this default. Counts every AutomationAttempt
# row ever created under the logical run (claims, heartbeat-stale reclaims and
# ordinary failures all create one) *except* an abandoned one (阻断2 第二轮反审:
# report_abandon's attempt, error_class="ABANDONED_*", never counts -- see
# _counted_attempts), so a task that keeps failing or keeps losing its
# heartbeat cannot retry forever within a single day. An explicit
# "maxAttempts": null means no daily limit: such a rule is bounded only by
# retry.intervalMinutes and retry.until, and needs_human still stops it.
DEFAULT_RETRY_MAX_ATTEMPTS = 6
# 阻断2 第二轮反审: report_abandon (lock-busy, not a failure) used to return the
# task straight to pending_claim with no delay, so a worker whose poll
# interval is far shorter than this would reclaim it, abandon it again, and
# create a fresh AutomationAttempt + helper manifest every poll -- effectively
# a busy-loop once the shared Chromium lock is held for a while. Abandoned
# tasks now wait at least this long before they become claimable again.
ABANDON_RETRY_DELAY = timedelta(minutes=5)
# The day's own task only has to bring in yesterday. Older days still missing in
# the rolling window are reported by the runner (report_source's
# historyMissingDates), kept in plan_summary.historyGap, and filled by a second
# logical run of the same rule and day with this trigger_source.
HISTORY_TRIGGER = "backfill"
TASK_TRIGGERS = ("schedule", HISTORY_TRIGGER)
HISTORY_MAX_DATES = 90
# Runner stages that end a source's backfill for the day with days still missing:
# 客服管家's one successful round per store and day, a platform rate limit or a
# missing account permission (jd-products-runner.ts), and only old days left that the platform did not give
# (jd-products-runner.ts, tmall-daily-runner.ts). Tomorrow's own task lists the
# remaining days again.
CLOSED_FOR_TODAY_STAGES = frozenset({"history_daily_quota", "throttled", "no_permission", "old_days_unavailable"})

# 并行调度 反审 可选3 (方案.md tmall-daily-task-queue-20261205 §3): first signed
# int64 from sha256("teruisi:autoimport-tick-and-claim:v1"), the same stable-
# literal convention backend/sales/authority_lock.py's SALES_WRITE_AUTHORITY_
# LOCK_KEY already uses. Every tick_and_claim call takes this PostgreSQL
# transaction-scoped advisory lock first (see _lock_tick_and_claim below) so
# two concurrent callers (today there is only ever one scheduler polling
# serially, but this is defense-in-depth for any future concurrent worker)
# fully serialize their due-task/recovery/retry/claim tick against each
# other, rather than relying solely on each row's own select_for_update --
# the existing same-subject_key and same-browserGroup row-level rechecks
# inside the candidate loop stay exactly as they are; this lock is an
# additional, coarser fence around the whole tick, not a replacement for
# them. pg_advisory_xact_lock is a regular SQL function, granted to PUBLIC
# by PostgreSQL's own default privileges (not a table/sequence grant) -- it
# needs no entry in docs/自动化/授权下发步骤.md or health.py's own writer-role
# catalog, and this change does not touch either.
AUTOIMPORT_TICK_AND_CLAIM_LOCK_KEY = -8433280872051622611


# plan_summary.attemptErrors: hourly attempts of one day with several sources each.
ATTEMPT_ERRORS_MAX = 200


def _lock_tick_and_claim() -> None:
    """Must be called inside an open `transaction.atomic()` block (tick_and_
    claim's own, immediately after entering it) -- the lock is released
    automatically when that transaction commits or rolls back. SQLite (the
    isolated test/dev database) has no advisory-lock concept; skipped there,
    exactly like every other `connection.vendor != "postgresql"` guard in
    this codebase (see e.g. backend/sales/authority_lock.py)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [AUTOIMPORT_TICK_AND_CLAIM_LOCK_KEY])


# Per-chain behaviour. Every field a chain's rules need that is not already
# carried by the rule itself (ruleKey/accountKey/sources/schedule/retry) lives
# here, keyed by chain. Adding a new chain's rules to autoimport_rules.json
# without a matching entry here is a configuration error (see
# _chain_profile), not a silent fallback to jd_logistics's behaviour.
CHAIN_PROFILES: dict[str, dict[str, object]] = {
    "jd_self_operated": {
        "notifyPair": (),
        "credentialRiskErrorClasses": frozenset({
            "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED",
            "JD_SELF_OPERATED_LOGIN_LOCKED",
            "JD_SELF_OPERATED_LOGIN_SUBMISSION_UNKNOWN",
        }),
    },
    "jd_logistics": {
        # Sources that planJdLogisticsNotifications needs together in one plan.
        "notifyPair": ("realtime_inventory", "inventory_snapshot"),
        # Error classes that must never be auto-retried even once the normal
        # 60-minute retry window would otherwise re-queue the task (方案.md
        # §5.3 "凭据风险").
        "credentialRiskErrorClasses": frozenset({
            "JD_LOGISTICS_LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION",
            "JD_LOGISTICS_LOGIN_LOCKED_MANUAL_ACTION",
            "JD_LOGISTICS_LOGIN_SUBMISSION_UNKNOWN_MANUAL_ACTION",
        }),
    },
    "jd_promotion": {
        # Single source (daily_gap); no pairing need for the daily notice.
        "notifyPair": (),
        # jd_promotion的 needs_human 代码未再细分出单独的"凭据风险、永不重试"一档
        # (见 docs/jd-promotion-task-queue-20261204/方案.md §3 第 3 条)；该集合
        # 留空即可，needs_human 本身已经不会被 _requeue_due_retries 自动重试。
        "credentialRiskErrorClasses": frozenset(),
    },
    "jd_market": {
        # No shared daily-notice pairing for market-ranking sources (each
        # category is independent; 方案.md jd-market-task-queue-20261204 §3
        # item 6 does not mention a notify step for this chain at all).
        "notifyPair": (),
        # jd_market's needs_human code (JD_MARKET_LOGIN_MANUAL_ACTION) is not
        # further subdivided into a "凭据风险、永不重试" tier either -- see the
        # jd_promotion profile's comment above for the same reasoning. This
        # set stays empty; needs_human itself already never auto-retries.
        "credentialRiskErrorClasses": frozenset(),
    },
    "jd_customer_service": {
        # Single source (rolling_window) per store, same shape as jd_promotion's
        # single daily_gap source; no pairing need for the daily notice (see
        # docs/jd-customer-service-task-queue-20261205/方案.md §3 item 1).
        "notifyPair": (),
        # jd_customer_service's needs_human codes (see
        # tools/autoimport/jd-customer-service-runner.ts's sessionNeedsHuman)
        # are not further subdivided into a "凭据风险、永不重试" tier either --
        # 方案.md §3 item 5 only distinguishes needs_human from ordinary
        # retryable failure for this chain, so this set stays empty;
        # needs_human itself already never auto-retries.
        "credentialRiskErrorClasses": frozenset(),
    },
    "jd_products": {
        # Three independent sources per store (product_master/sku_daily/
        # spu_daily); no shared daily-notice pairing is defined for this
        # chain (docs/jd-products-task-queue-20261205/方案.md does not
        # mention a notify step at all).
        "notifyPair": (),
        # jd_products's needs_human code
        # (tools/autoimport/jd-products-runner.ts's JD_PRODUCTS_LOGIN_MANUAL_
        # ACTION) is not further subdivided into a "凭据风险、永不重试" tier
        # either -- 方案.md §3 item 5 only distinguishes needs_human from
        # ordinary retryable failure for this chain, so this set stays empty;
        # needs_human itself already never auto-retries.
        "credentialRiskErrorClasses": frozenset(),
    },
    "tmall_warehouse": {
        "notifyPair": (),
        "credentialRiskErrorClasses": frozenset(),
    },
    "tmall_daily": {
        # Three independent sources per store (product_daily/promotion_daily/
        # product_master); no shared daily-notice pairing is defined for this
        # chain (docs/tmall-daily-task-queue-20261205/方案.md does not mention
        # a notify step at all -- the needs_human DingTalk alert in that
        # 方案's own §5 is a separate batch-3 task-table-wide notifier, not a
        # per-chain notifyPair re-offer).
        "notifyPair": (),
        # tmall_daily's needs_human codes (tools/autoimport/tmall-daily-
        # runner.ts's classifyTmallDailyFailure: MANUAL_ACTION_* reason codes
        # reused verbatim from tools/n8n-hourly-retry-policy.mjs's
        # terminalAlertReason, plus MANUAL_ACTION_IDENTITY for this
        # codebase's own shop_identity_mismatch prefix) are not further
        # subdivided into a "凭据风险、永不重试" tier either -- 方案.md §4 item 5
        # only distinguishes needs_human from ordinary retryable failure
        # (including SOURCE_NOT_READY, which is deliberately ordinary, not
        # needs_human) for this chain, so this set stays empty; needs_human
        # itself already never auto-retries.
        "credentialRiskErrorClasses": frozenset(),
    },
    "jackyun_daily": {
        # Five dependent sources (products/inventory/inventory_age/sales/
        # combos) for the one Jackyun account; no shared daily-notice pairing
        # is defined for this chain (docs/jackyun-daily-task-queue-20261206/
        # 方案.md §4 does not mention a notify step at all).
        "notifyPair": (),
        # jackyun_daily's needs_human codes (tools/autoimport/jackyun-daily-
        # runner.ts's jackyunDailyNeedsHuman: MANUAL_ACTION_LOGIN_REQUIRED for
        # a login/session/credential problem, MANUAL_ACTION_IMPORT_RESULT_
        # UNKNOWN for an unresolved import-stage *_MANUAL_ACTION per 方案乙 C)
        # are not further subdivided into a "凭据风险、永不重试" tier either --
        # 方案.md §3 item 7 only distinguishes needs_human from ordinary
        # retryable failure for this chain, so this set stays empty;
        # needs_human itself already never auto-retries.
        "credentialRiskErrorClasses": frozenset(),
    },
}

AUX_EMPTY_STOP_LOSS_RULES: dict[str, dict[str, object]] = {
    "jd_products": {
        "sources": frozenset({"search_words"}),
        "errorClasses": frozenset({"JD_PRODUCTS_SEARCH_WORDS_EMPTY"}),
        "maxConsecutiveEmpty": 2,
        "requiredPrimarySources": frozenset({"spu_daily", "sku_daily"}),
    }
}
AUX_EMPTY_STOP_REASON = "主表已入库，辅助子源连续 2 次平台无数据，已停止当日自动重试以保护登录态"


def _chain_profile(chain: str) -> dict[str, object]:
    profile = CHAIN_PROFILES.get(chain)
    if profile is None:
        raise WorkflowApiError(f"自动导入规则链路 {chain!r} 缺少后端 CHAIN_PROFILES 配置", code="autoimport_rules_invalid", status=503)
    return profile


SOURCE_RE = re.compile(r"^[a-z_]{1,64}$")
RULE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
# 并行调度 (方案.md §3 item 1): the shared Chromium login directory a rule's
# tasks must run under -- same group never runs two tasks at once, different
# groups may run concurrently (scheduler caps the global total, see
# tools/autoimport/scheduler.ts). A rule missing this field defaults to "jd"
# (every existing chain's rule shares the one legacy Chromium profile), but
# every rule in autoimport_rules.json is expected to set it explicitly.
BROWSER_GROUP_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
DEFAULT_BROWSER_GROUP = "jd"


def _rules_path() -> Path:
    return Path(__file__).with_name("autoimport_rules.json")


def _trial_state_path() -> Path:
    return Path(__file__).resolve().parents[2] / ".runtime" / "autoimport_trial_state.json"


TRIAL_STATE_KEEP_DAYS = 14


@contextmanager
def _trial_state_lock(state_path: Path):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{state_path}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_trial_state_unlocked(state_path: Path) -> dict[str, dict[str, list[str]]]:
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"dates": {}}
    if not isinstance(raw, dict):
        return {"dates": {}}
    dates_raw = raw.get("dates")
    if not isinstance(dates_raw, dict):
        return {"dates": {}}
    cleaned: dict[str, dict[str, list[str]]] = {}
    for day_key, entry in dates_raw.items():
        if not isinstance(day_key, str) or not isinstance(entry, dict):
            continue
        paused = entry.get("trial_paused_rules")
        if isinstance(paused, list):
            cleaned[day_key] = {
                "trial_paused_rules": sorted(
                    {str(item) for item in paused if isinstance(item, str) and RULE_KEY_RE.fullmatch(item)}
                )
            }
    return {"dates": cleaned}


def _write_trial_state_atomic(state_path: Path, payload: dict[str, dict[str, list[str]]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".autoimport_trial_", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, state_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_paused_trial_rules(day: date | None = None) -> set[str]:
    target_day = (day or _local_today()).isoformat()
    state_path = _trial_state_path()
    if not state_path.exists():
        return set()
    with _trial_state_lock(state_path):
        state = _read_trial_state_unlocked(state_path)
    entry = state["dates"].get(target_day) or {}
    return set(entry.get("trial_paused_rules") or [])


def get_trial_state(day: date | None = None) -> dict[str, object]:
    target_day = day or _local_today()
    rules = load_rules()
    paused = load_paused_trial_rules(target_day)
    trial_rule_keys = sorted(rule["ruleKey"] for rule in rules if rule.get("trial"))
    return {
        "date": target_day.isoformat(),
        "trialRuleKeys": trial_rule_keys,
        "trialPausedRules": sorted(paused & set(trial_rule_keys)),
    }


def _clear_paused_trial_rule(rule_key: str, target_day: date | None = None) -> list[str]:
    day_key = (target_day or _local_today()).isoformat()
    state_path = _trial_state_path()
    if not state_path.exists():
        return []
    with _trial_state_lock(state_path):
        state = _read_trial_state_unlocked(state_path)
        dates_map = state["dates"]
        existing_paused = set((dates_map.get(day_key) or {}).get("trial_paused_rules") or [])
        if rule_key in existing_paused:
            existing_paused.discard(rule_key)
            dates_map[day_key] = {"trial_paused_rules": sorted(existing_paused)}
            keep_keys = sorted(dates_map.keys())[-TRIAL_STATE_KEEP_DAYS:]
            pruned = {"dates": {k: dates_map[k] for k in keep_keys}}
            _write_trial_state_atomic(state_path, pruned)
        return sorted(existing_paused)


def pause_trial_today(rule_key: str) -> dict[str, object]:
    if not isinstance(rule_key, str) or not RULE_KEY_RE.fullmatch(rule_key):
        raise WorkflowApiError("ruleKey 无效", code="invalid_request", status=400)
    rules = load_rules()
    rule = next((item for item in rules if item["ruleKey"] == rule_key), None)
    if rule is None:
        raise WorkflowApiError("自动导入规则不存在", code="not_found", status=404)
    if not rule.get("trial"):
        raise WorkflowApiError("仅试用中规则支持今日停试", code="conflict", status=409)
    today = _local_today()
    today_key = today.isoformat()
    state_path = _trial_state_path()
    with _trial_state_lock(state_path):
        state = _read_trial_state_unlocked(state_path)
        dates_map = state["dates"]
        existing_paused = set((dates_map.get(today_key) or {}).get("trial_paused_rules") or [])
        existing_paused.add(rule_key)
        dates_map[today_key] = {"trial_paused_rules": sorted(existing_paused)}
        keep_keys = sorted(dates_map.keys())[-TRIAL_STATE_KEEP_DAYS:]
        pruned = {"dates": {k: dates_map[k] for k in keep_keys}}
        _write_trial_state_atomic(state_path, pruned)
    with transaction.atomic():
        runs = AutomationLogicalRun.objects.select_for_update().filter(
            chain_key=rule["chain"],
            subject_key=rule["accountKey"],
            plan_date=today,
            trigger_source__in=TASK_TRIGGERS,
        )
        for run in runs:
            summary = dict(run.plan_summary) if isinstance(run.plan_summary, dict) else {}
            if summary.get("ruleKey") not in {None, rule_key}:
                continue
            summary["trialPausedToday"] = True
            is_partial = run.overall_status == "finished" and summary.get("finalOutcome") == "partial"
            any_progress = (
                AutomationModuleResult.objects.filter(logical_run_id=run.logical_run_id)
                .filter(Q(import_status="succeeded") | Q(business_state__in=["verified", "partial"]))
                .exists()
            )
            if is_partial:
                # Preserve already-succeeded child sources as partial; only halt remaining unfinished sources today.
                summary["finalOutcome"] = "partial"
                summary["heartbeatAt"] = None
                summary["currentAttemptId"] = ""
                summary["notBeforeAt"] = None
            elif run.overall_status == "pending_claim":
                summary["heartbeatAt"] = None
                summary["currentAttemptId"] = ""
                summary["notBeforeAt"] = None
                if any_progress:
                    run.overall_status = "finished"
                    summary["finalOutcome"] = "partial"
                else:
                    run.overall_status = "failed"
                    summary["finalOutcome"] = "failed"
                    summary["lastErrorClass"] = "TRIAL_PAUSED_TODAY"
            run.plan_summary = summary
            run.save(update_fields=["overall_status", "plan_summary", "updated_at"])
    return {
        "ruleKey": rule_key,
        "planDate": today_key,
        "paused": True,
        "trialPausedRules": sorted(existing_paused),
    }


def resume_trial_today(rule_key: str) -> dict[str, object]:
    """Clears today's trial-pause state for `rule_key` so remaining unfinished or paused tasks can run."""
    if not isinstance(rule_key, str) or not RULE_KEY_RE.fullmatch(rule_key):
        raise WorkflowApiError("ruleKey 无效", code="invalid_request", status=400)
    rules = load_rules()
    rule = next((item for item in rules if item["ruleKey"] == rule_key), None)
    if rule is None:
        raise WorkflowApiError("自动导入规则不存在", code="not_found", status=404)
    if not rule.get("trial"):
        raise WorkflowApiError("仅试用中规则支持恢复今日试用", code="conflict", status=409)
    today = _local_today()
    today_key = today.isoformat()
    remaining_paused = _clear_paused_trial_rule(rule_key, today)
    before_cutoff = django_timezone.now().astimezone(BEIJING).time() < _parse_hhmm(rule["retry"]["until"])
    with transaction.atomic():
        runs = AutomationLogicalRun.objects.select_for_update().filter(
            chain_key=rule["chain"],
            subject_key=rule["accountKey"],
            plan_date=today,
            trigger_source__in=TASK_TRIGGERS,
        )
        for run in runs:
            summary = dict(run.plan_summary) if isinstance(run.plan_summary, dict) else {}
            if summary.get("ruleKey") not in {None, rule_key}:
                continue
            summary.pop("trialPausedToday", None)
            is_partial = run.overall_status == "finished" and summary.get("finalOutcome") == "partial"
            was_paused_before_start = (
                run.overall_status == "failed" and summary.get("lastErrorClass") == "TRIAL_PAUSED_TODAY"
            )
            if before_cutoff and (was_paused_before_start or is_partial):
                run.overall_status = "pending_claim"
                summary["notBeforeAt"] = None
                if was_paused_before_start:
                    summary["finalOutcome"] = None
                    summary["lastErrorClass"] = ""
            run.plan_summary = summary
            run.save(update_fields=["overall_status", "plan_summary", "updated_at"])
    return {
        "ruleKey": rule_key,
        "planDate": today_key,
        "paused": False,
        "trialPausedRules": remaining_paused,
    }


def load_rules() -> list[dict[str, object]]:
    """Reads and validates config/autoimport rules; never caches across requests.

    试点期规则写在配置文件里，改时间要重新发版 (方案.md §1) -- this file is read
    fresh every call rather than cached at import time, so a redeploy with a
    changed file always takes effect without a process restart assumption.
    """
    try:
        raw = json.loads(_rules_path().read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WorkflowApiError("自动导入规则文件不可读", code="autoimport_rules_unavailable", status=503) from error
    if not isinstance(raw, dict) or not isinstance(raw.get("rules"), list) or not raw["rules"]:
        raise WorkflowApiError("自动导入规则文件格式无效", code="autoimport_rules_invalid", status=503)
    rules = []
    for entry in raw["rules"]:
        rule = _validate_rule(entry)
        rules.append(rule)
    keys = [rule["ruleKey"] for rule in rules]
    if len(keys) != len(set(keys)):
        raise WorkflowApiError("自动导入规则文件包含重复 ruleKey", code="autoimport_rules_invalid", status=503)
    return rules


def _validate_rule(entry: object) -> dict[str, object]:
    if not isinstance(entry, dict):
        raise WorkflowApiError("自动导入规则条目格式无效", code="autoimport_rules_invalid", status=503)
    rule_key = entry.get("ruleKey")
    chain = entry.get("chain")
    account_key = entry.get("accountKey")
    browser_group = entry.get("browserGroup", DEFAULT_BROWSER_GROUP)
    sources = entry.get("sources")
    schedule = entry.get("schedule")
    retry = entry.get("retry")
    enabled = entry.get("enabled")
    trial = entry.get("trial", False)
    if (
        not isinstance(rule_key, str) or not RULE_KEY_RE.fullmatch(rule_key)
        or not isinstance(chain, str) or chain not in CHAIN_PROFILES
        or not isinstance(account_key, str) or not account_key
        or not isinstance(browser_group, str) or not BROWSER_GROUP_RE.fullmatch(browser_group)
        or not isinstance(sources, list) or not sources
        or len(sources) != len(set(sources))
        or any(not isinstance(source, str) or not SOURCE_RE.fullmatch(source) for source in sources)
        or not isinstance(schedule, dict) or schedule.get("kind") != "daily"
        or not isinstance(schedule.get("at"), str) or not re.fullmatch(r"^([01]\d|2[0-3]):[0-5]\d$", schedule["at"])
        or not isinstance(retry, dict)
        or not isinstance(retry.get("intervalMinutes"), int) or retry["intervalMinutes"] <= 0
        or not isinstance(retry.get("until"), str) or not re.fullmatch(r"^([01]\d|2[0-3]):[0-5]\d$", retry["until"])
        or retry.get("maxAttempts") is not None and (
            not isinstance(retry.get("maxAttempts"), int) or isinstance(retry.get("maxAttempts"), bool)
            or not 1 <= retry["maxAttempts"] <= 1000
        )
        or not isinstance(enabled, bool)
        or not isinstance(trial, bool)
    ):
        raise WorkflowApiError("自动导入规则条目字段无效", code="autoimport_rules_invalid", status=503)
    return {
        "ruleKey": rule_key, "chain": chain, "accountKey": account_key, "browserGroup": browser_group,
        "sources": list(sources), "schedule": {"kind": "daily", "at": schedule["at"]},
        "retry": {
            "intervalMinutes": retry["intervalMinutes"], "until": retry["until"],
            "maxAttempts": retry.get("maxAttempts", DEFAULT_RETRY_MAX_ATTEMPTS),
        },
        "enabled": enabled,
        "trial": trial,
    }


def _local_today() -> date:
    return datetime.now(BEIJING).date()


def _local_now_time() -> day_time:
    return datetime.now(BEIJING).time()


def _parse_hhmm(value: str) -> day_time:
    hours, minutes = value.split(":")
    return day_time(int(hours), int(minutes))


def _module_key(chain: str, source: str) -> str:
    return f"{chain}.{source}"


def _heartbeat_at(run: AutomationLogicalRun) -> datetime | None:
    raw = run.plan_summary.get("heartbeatAt") if isinstance(run.plan_summary, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value


def _not_before_at(run: AutomationLogicalRun) -> datetime | None:
    """阻断2 第二轮反审: report_abandon's delay (see ABANDON_RETRY_DELAY),
    read the same tolerant way _heartbeat_at reads its own plan_summary
    timestamp -- a missing or malformed value never blocks a claim."""
    raw = run.plan_summary.get("notBeforeAt") if isinstance(run.plan_summary, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value


def waiting_until(run: AutomationLogicalRun, now: datetime | None = None) -> str | None:
    """Beijing time before which a queued task will not be claimed, for display;
    None once it is claimable (or not queued at all)."""
    not_before = _not_before_at(run) if run.overall_status == "pending_claim" else None
    if not_before is None or not_before <= (now or django_timezone.now()):
        return None
    return not_before.astimezone(BEIJING).isoformat()


def _counted_attempts(logical_run_id):
    """Every AutomationAttempt under this run that counts against the daily
    retry.maxAttempts budget -- every stage/recovery_reason except an
    abandoned one (阻断2 第二轮反审: report_abandon's error_class is always
    "ABANDONED_<reason>"; lock-busy and similar non-failures must not consume
    the budget meant for actual failures/stale heartbeats)."""
    return AutomationAttempt.objects.filter(logical_run_id=logical_run_id).exclude(
        error_class__startswith="ABANDONED_"
    )


def _attempt_limit_reached(rule: dict[str, object], attempt_count: int) -> bool:
    limit = rule["retry"]["maxAttempts"]
    return limit is not None and attempt_count >= limit


def _retry_budget_exhausted(run: AutomationLogicalRun, rules_by_key: dict[str, dict[str, object]], now: datetime) -> bool:
    """阻断2 (方案.md §5.3): a heartbeat-stale reclaim or an ordinary failure
    both consume this logical run's daily retry budget the same way. Returns
    True when the configured retry.maxAttempts has already been reached (by
    non-abandoned AutomationAttempt row count under this run, see
    _counted_attempts) or local time is already past retry.until -- either
    means the task must land on `failed` instead of going back to
    pending_claim."""
    rule = rules_by_key.get(run.plan_summary.get("ruleKey") if isinstance(run.plan_summary, dict) else None)
    if rule is None:
        return True
    if now.astimezone(BEIJING).time() >= _parse_hhmm(rule["retry"]["until"]):
        return True
    return _attempt_limit_reached(rule, _counted_attempts(run.logical_run_id).count())


def next_retry_at(
    run: AutomationLogicalRun, rule: dict[str, object] | None, now: datetime,
) -> datetime | None:
    """Beijing time the queue is scheduled to fetch this run's unfinished
    sources again, or None when nothing is scheduled ahead of ``now`` (running,
    needs_human, paused, out of attempts, past retry.until, already due).
    Read-only counterpart of _requeue_due_retries and the claim's notBeforeAt
    check, for messages that announce a retry."""
    summary = run.plan_summary if isinstance(run.plan_summary, dict) else {}
    if rule is None or summary.get("trialPausedToday"):
        return None
    if run.overall_status == "pending_claim":
        due = _not_before_at(run)
    elif run.overall_status == "failed" or (
        run.overall_status == "finished" and summary.get("finalOutcome") == "partial"
    ):
        if _attempt_limit_reached(rule, _counted_attempts(run.logical_run_id).count()):
            return None
        last_attempt = (
            AutomationAttempt.objects.filter(logical_run_id=run.logical_run_id, finished_at__isnull=False)
            .order_by("-finished_at")
            .first()
        )
        due = (
            last_attempt.finished_at + timedelta(minutes=rule["retry"]["intervalMinutes"])
            if last_attempt else None
        )
    else:
        return None
    if due is None or due <= now:
        return None
    local = due.astimezone(BEIJING)
    if local.date() != run.plan_date or local.time() >= _parse_hhmm(rule["retry"]["until"]):
        return None
    return local


def _reclaim_stale_running(now: datetime, rules_by_key: dict[str, dict[str, object]]) -> None:
    """Recovery step (方案.md §5.2 item 5): a running task whose heartbeat is
    stale for >15 minutes has its current attempt marked result_unknown and the
    task returns to pending_claim. Re-running is safe because import is
    idempotent. 阻断2: ``currentAttemptId`` is cleared here (not left pointing
    at the reclaimed attempt) so the next claim's heartbeat/report calls are
    judged against the *new* attempt, never silently rejected as stale by a
    leftover id from the attempt that just got reclaimed -- that mismatch was
    the actual deadlock (an attempt that can never successfully heartbeat or
    report once reclaimed once). This reclaim itself also counts against the
    rule's daily retry budget: a task whose heartbeat keeps going stale must
    eventually land on ``failed``, not retry forever."""
    stale_cutoff = now - HEARTBEAT_STALE_AFTER
    chains = {rule["chain"] for rule in rules_by_key.values()}
    candidates = list(
        AutomationLogicalRun.objects.select_for_update()
        .filter(chain_key__in=chains, overall_status="running")
    )
    for run in candidates:
        heartbeat_at = _heartbeat_at(run)
        if heartbeat_at is not None and heartbeat_at > stale_cutoff:
            continue
        attempt = (
            AutomationAttempt.objects.select_for_update()
            .filter(logical_run_id=run.logical_run_id, finished_at__isnull=True)
            .order_by("-created_at")
            .first()
        )
        if attempt is not None:
            attempt.finished_at = now
            attempt.error_class = "AUTOIMPORT_HEARTBEAT_STALE"
            attempt.save(update_fields=["finished_at", "error_class"])
        exhausted = _retry_budget_exhausted(run, rules_by_key, now)
        plan_summary = {**run.plan_summary, "heartbeatAt": None, "currentAttemptId": "", "lastRecovery": "result_unknown"}
        # Claiming goes by creation time: a task that hangs every time would always go first and
        # keep its whole browser group waiting. Once may be a sleep or a restart; from the second
        # loss of the day it is an ordinary failure, with the rule's own interval and until.
        losses = int(plan_summary.get("staleReclaims") or 0) + 1
        plan_summary["staleReclaims"] = losses
        if exhausted or losses > 1:
            plan_summary["finalOutcome"] = "failed"
            plan_summary["lastErrorClass"] = "AUTOIMPORT_HEARTBEAT_STALE"
            run.overall_status = "failed"
        else:
            run.overall_status = "pending_claim"
        run.plan_summary = plan_summary
        run.save(update_fields=["overall_status", "plan_summary", "updated_at"])


def _create_due_tasks(
    now: datetime,
    today: date,
    rules: list[dict[str, object]],
    paused_rules: frozenset[str] | set[str] = frozenset(),
) -> None:
    """到点建任务 (方案.md §5.2 item 1): for each enabled rule whose scheduled
    time has passed in local time and that has no task yet today, create one
    pending_claim logical run plus one not_started AutomationModuleResult row
    per configured source. The unique constraint on
    (chain_key, subject_key, plan_date, trigger_source) for trigger_source in
    (schedule, backfill) is the actual dedup backstop; a races-to-create
    collision is treated as "already exists", not an error."""
    current_time = now.astimezone(BEIJING).time()
    for rule in rules:
        if not rule["enabled"] or rule["ruleKey"] in paused_rules:
            continue
        if current_time < _parse_hhmm(rule["schedule"]["at"]):
            continue
        exists = AutomationLogicalRun.objects.filter(
            chain_key=rule["chain"], subject_key=rule["accountKey"], plan_date=today,
            trigger_source="schedule",
        ).exists()
        if exists:
            continue
        try:
            with transaction.atomic():
                run = AutomationLogicalRun.objects.create(
                    chain_key=rule["chain"], subject_key=rule["accountKey"], plan_date=today,
                    business_range={}, trigger_source="schedule",
                    plan_summary={
                        "ruleKey": rule["ruleKey"], "sources": list(rule["sources"]),
                        "retry": dict(rule["retry"]), "counts": {}, "finalOutcome": None,
                        "lastErrorClass": "", "needsHumanReason": "", "heartbeatAt": None,
                    },
                    overall_status="pending_claim",
                )
                for source in rule["sources"]:
                    AutomationModuleResult.objects.create(
                        logical_run_id=run.logical_run_id, module_key=_module_key(rule["chain"], source),
                        subject_key=rule["accountKey"], dataset=source, date_range=today.isoformat(),
                    )
        except Exception:
            # UniqueConstraint collision: another concurrent request already
            # created today's row for this rule. Not an error -- the next
            # tick will simply find it via the `exists` check above.
            continue


def _history_gap(run: AutomationLogicalRun) -> dict[str, list[str]]:
    """Sources of this run that still miss older days, with those dates."""
    raw = run.plan_summary.get("historyGap") if isinstance(run.plan_summary, dict) else None
    return {source: dates for source, dates in raw.items() if dates} if isinstance(raw, dict) else {}


def _create_history_tasks(
    now: datetime,
    today: date,
    rules: list[dict[str, object]],
    paused_rules: frozenset[str] | set[str] = frozenset(),
) -> None:
    """Creates today's backfill run for succeeded sources that left older days
    missing, even when sibling sources in the same multi-source rule failed
    (finalOutcome in ("finished", "partial")). A task that stopped for
    needs_human (or failed across all sources) never gets a backfill run that
    would sign in again. The first attempt waits one retry interval."""
    by_key = {rule["ruleKey"]: rule for rule in rules if rule["enabled"] and rule["ruleKey"] not in paused_rules}
    chains = {rule["chain"] for rule in by_key.values()}
    if not chains:
        return
    finished = AutomationLogicalRun.objects.filter(
        chain_key__in=chains, plan_date=today, trigger_source="schedule",
        overall_status="finished", plan_summary__finalOutcome__in=["finished", "partial", "partial_aux_empty"],
    )
    with_gap = [(run, _history_gap(run)) for run in finished]
    with_gap = [(run, gap) for run, gap in with_gap if gap]
    if not with_gap:
        return
    existing = {
        (row.chain_key, row.subject_key): row
        for row in AutomationLogicalRun.objects.select_for_update().filter(
            chain_key__in=chains, plan_date=today, trigger_source=HISTORY_TRIGGER,
        )
    }
    for run, gap in with_gap:
        if isinstance(run.plan_summary, dict) and run.plan_summary.get("trialPausedToday"):
            continue
        rule = by_key.get(run.plan_summary.get("ruleKey") if isinstance(run.plan_summary, dict) else None)
        if rule is None:
            continue
        succeeded_sources = set(
            AutomationModuleResult.objects.filter(logical_run_id=run.logical_run_id)
            .filter(Q(import_status="succeeded") | Q(business_state="verified"))
            .values_list("dataset", flat=True)
        )
        sources = [source for source in rule["sources"] if source in gap and source in succeeded_sources]
        if not sources:
            continue
        existing_run = existing.get((run.chain_key, run.subject_key))
        if existing_run is not None:
            # Never interrupt a currently running backfill attempt; once it finishes, the next tick
            # merges any newly recovered sibling sources and re-queues `existing_run`.
            if existing_run.overall_status == "running":
                continue
            existing_sources = list(
                AutomationModuleResult.objects.filter(logical_run_id=existing_run.logical_run_id)
                .values_list("dataset", flat=True)
            )
            added = [source for source in sources if source not in existing_sources]
            if added:
                summary = dict(existing_run.plan_summary) if isinstance(existing_run.plan_summary, dict) else {}
                merged_sources = [source for source in rule["sources"] if source in (set(existing_sources) | set(added))]
                merged_gap = {**(summary.get("historyGap") or {}), **{source: gap[source] for source in added}}
                for source in added:
                    AutomationModuleResult.objects.get_or_create(
                        logical_run_id=existing_run.logical_run_id,
                        module_key=_module_key(run.chain_key, source),
                        subject_key=run.subject_key,
                        dataset=source,
                        date_range=today.isoformat(),
                    )
                summary["sources"] = merged_sources
                summary["historyGap"] = merged_gap
                update_fields = ["plan_summary", "updated_at"]
                if (
                    existing_run.overall_status in {"finished", "failed"}
                    and not summary.get("trialPausedToday")
                    and now.astimezone(BEIJING).time() < _parse_hhmm(rule["retry"]["until"])
                ):
                    existing_run.overall_status = "pending_claim"
                    summary["finalOutcome"] = "partial" if existing_sources else None
                    summary["heartbeatAt"] = None
                    summary["currentAttemptId"] = ""
                    summary["notBeforeAt"] = None
                    update_fields.append("overall_status")
                existing_run.plan_summary = summary
                existing_run.save(update_fields=update_fields)
            continue
        not_before = now + timedelta(minutes=rule["retry"]["intervalMinutes"])
        local_not_before = not_before.astimezone(BEIJING)
        # A first attempt that could never start today is left to tomorrow's own task.
        if local_not_before.date() > today or local_not_before.time() >= _parse_hhmm(rule["retry"]["until"]):
            continue
        try:
            with transaction.atomic():
                history = AutomationLogicalRun.objects.create(
                    chain_key=run.chain_key, subject_key=run.subject_key, plan_date=today,
                    business_range={}, trigger_source=HISTORY_TRIGGER,
                    plan_summary={
                        "ruleKey": rule["ruleKey"], "sources": sources,
                        "retry": dict(rule["retry"]), "counts": {}, "finalOutcome": None,
                        "lastErrorClass": "", "needsHumanReason": "", "heartbeatAt": None,
                        "notBeforeAt": not_before.isoformat(),
                        "historyGap": {source: gap[source] for source in sources},
                    },
                    overall_status="pending_claim",
                )
                for source in sources:
                    AutomationModuleResult.objects.create(
                        logical_run_id=history.logical_run_id, module_key=_module_key(run.chain_key, source),
                        subject_key=run.subject_key, dataset=source, date_range=today.isoformat(),
                    )
        except IntegrityError:
            continue  # Another claim call created it first.


def _requeue_due_retries(
    now: datetime,
    today: date,
    rules: list[dict[str, object]],
    paused_rules: frozenset[str] | set[str] = frozenset(),
) -> None:
    """失败重试 (方案.md §5.3 / 阻断2 / 建议修1): a `failed` task, or a
    `finished` task whose plan_summary.finalOutcome is `partial` (建议修1:
    "finished+partial 仍会重试" -- it is a terminal *attempt* state but not a
    terminal *task* state), is returned to pending_claim once its most recent
    finished attempt is at least retry.intervalMinutes old, local time is
    still before retry.until, and this logical run's AutomationAttempt count
    has not yet reached retry.maxAttempts. needs_human never auto-requeues
    here. A task that has exhausted its daily retry budget simply stays in
    its current overall_status (failed stays failed; partial stays finished/
    partial) -- only failed gets its finalOutcome re-stamped, since partial's
    is already correct. Re-claiming a partial task only ever offers its
    not-yet-succeeded sources: tick_and_claim's own pending_sources filter
    (import_status != succeeded, business_state != verified) already excludes
    every source this function's caller leaves untouched."""
    by_key = {rule["ruleKey"]: rule for rule in rules}
    current_time = now.astimezone(BEIJING).time()
    chains = {rule["chain"] for rule in rules}
    candidates = AutomationLogicalRun.objects.select_for_update().filter(
        chain_key__in=chains, plan_date=today, trigger_source__in=TASK_TRIGGERS,
    ).filter(Q(overall_status="failed") | Q(overall_status="finished", plan_summary__finalOutcome="partial"))
    for run in candidates:
        rule_key = run.plan_summary.get("ruleKey") if isinstance(run.plan_summary, dict) else None
        if rule_key in paused_rules or (isinstance(run.plan_summary, dict) and run.plan_summary.get("trialPausedToday")):
            continue
        rule = by_key.get(rule_key)
        if rule is None or rule["chain"] != run.chain_key:
            continue
        if current_time >= _parse_hhmm(rule["retry"]["until"]):
            continue
        if _attempt_limit_reached(rule, _counted_attempts(run.logical_run_id).count()):
            if run.overall_status == "failed" and run.plan_summary.get("finalOutcome") != "failed":
                run.plan_summary = {**run.plan_summary, "finalOutcome": "failed"}
                run.save(update_fields=["plan_summary", "updated_at"])
            continue
        last_attempt = (
            AutomationAttempt.objects.filter(logical_run_id=run.logical_run_id, finished_at__isnull=False)
            .order_by("-finished_at")
            .first()
        )
        if last_attempt is None:
            continue
        if now - last_attempt.finished_at < timedelta(minutes=rule["retry"]["intervalMinutes"]):
            continue
        run.overall_status = "pending_claim"
        run.save(update_fields=["overall_status", "updated_at"])


def _expire_stale_pending_tasks(now: datetime, today: date, rules: list[dict[str, object]]) -> None:
    """阻断2 (任务指令): a pending_claim/failed task whose plan_date is before
    today's Beijing calendar day must never be claimed again -- claim()'s own
    query already filters to plan_date=today (see tick_and_claim), so this is
    the other half: any earlier day's unfinished task -- including a
    `finished`+partial one still eligible for retry under 建议修1 -- is
    explicitly retired as `failed`/`expired` rather than silently sitting
    there forever eligible for nothing. needs_human/running are left alone:
    running is reclaimed by _reclaim_stale_running on its own schedule, and
    needs_human is a human decision this tick must not overwrite."""
    chains = {rule["chain"] for rule in rules}
    stale = AutomationLogicalRun.objects.select_for_update().filter(
        chain_key__in=chains, plan_date__lt=today,
    ).filter(
        Q(overall_status__in=["pending_claim", "failed"])
        | Q(overall_status="finished", plan_summary__finalOutcome="partial")
    )
    for run in stale:
        if run.overall_status == "failed" and run.plan_summary.get("lastErrorClass") == "expired":
            continue
        run.overall_status = "failed"
        run.plan_summary = {
            **run.plan_summary, "finalOutcome": "failed", "lastErrorClass": "expired",
            "heartbeatAt": None, "currentAttemptId": "",
        }
        run.save(update_fields=["overall_status", "plan_summary", "updated_at"])


def _has_pending_sources(logical_run_id) -> bool:
    """Whether this logical run still has at least one AutomationModuleResult
    row that is neither succeeded nor verified -- the same exclusion
    tick_and_claim's own pending_sources query uses. False means every
    source is already done for today; a partial row (business_state=
    "partial", import_status!="succeeded") is never excluded by either
    condition, so it still counts as pending here -- only a row that is
    fully succeeded or independently verified counts as done."""
    return (
        AutomationModuleResult.objects.filter(logical_run_id=logical_run_id)
        .exclude(import_status__in=["succeeded"])
        .exclude(business_state="verified")
        .exists()
    )


def _finalize_already_complete_run(run: AutomationLogicalRun) -> None:
    """阻断 (反审 2026-12 第二轮): called from tick_and_claim's own candidate
    loop when a pending_claim row has no pending source left (see
    _has_pending_sources) -- every source already succeeded/verified, most
    likely because report_source closed out every source but the matching
    report_final was lost and _reclaim_stale_running's heartbeat-stale
    recovery put the run back to pending_claim anyway (that recovery only
    looks at the stale attempt, never at whether the sources underneath it
    are already done). There is nothing left to run; finalize this run as
    `finished` (complete) directly from the already-recorded results,
    without ever creating a new AutomationAttempt or handing an empty
    `sources: []` task to a runner. Applies identically to jd_logistics and
    jd_promotion -- the condition this function is only ever called under
    (_has_pending_sources false) can only mean "every row succeeded or
    verified", never a partial row (see that function's own docstring), so
    this never needs the needs_human/partial branches _finalize_logical_run
    has to handle for an attempt that is actually closing out right now."""
    run.overall_status = "finished"
    plan_summary = {
        **run.plan_summary, "finalOutcome": "finished", "heartbeatAt": None, "currentAttemptId": "",
    }
    plan_summary.pop("auxEmptyStoppedSources", None)
    plan_summary.pop("auxEmptyStopReason", None)
    run.plan_summary = plan_summary
    run.save(update_fields=["overall_status", "plan_summary", "updated_at"])


def _active_maintenance_blocks_claim() -> bool:
    """The global AutomationDrainMiddleware (teruisi_backend.automation_drain)
    already fails every non-health request closed with 503 during drain/
    maintenance before this view body ever runs, so claim() itself does not
    need (and must not duplicate) that check. This function exists only so the
    intent is explicit and testable in isolation if that middleware's scope
    ever narrows; today it always returns False because the middleware has
    already excluded the maintenance case."""
    return False


def _running_subjects_snapshot(chains: set[str]) -> set[str]:
    """Unlocked upfront read of which subject_keys currently have a
    `running` logical run, for tick_and_claim's own candidate query to
    exclude. Factored out as its own function (rather than inlined) so it
    can be exercised/substituted in isolation when testing the row-level
    recheck immediately below it in tick_and_claim's candidate loop (阻断
    反审 2026-12 第二轮) against a deliberately stale snapshot -- that
    recheck, not this snapshot, is what actually prevents a double-claim
    under real concurrency; this snapshot is only a cheap upfront filter."""
    return set(
        AutomationLogicalRun.objects.filter(chain_key__in=chains, overall_status="running")
        .values_list("subject_key", flat=True)
    )


def _running_browser_groups_snapshot(chains: set[str], rules_by_key: dict[str, dict[str, object]], *, locked: bool = False) -> set[str]:
    """并行调度 (方案.md §3 item 2): read of which browserGroup values
    currently have a `running` logical run, mirroring
    _running_subjects_snapshot's own "cheap upfront filter, row-level
    recheck closes the real race" split in tick_and_claim's candidate loop
    below. A running row's group is derived from its own
    plan_summary.ruleKey -> rules_by_key -> browserGroup (the same lookup
    _retry_budget_exhausted already uses for that row's retry rule), not
    from a column -- a row whose ruleKey no longer resolves (a rule
    renamed/removed mid-day) is conservatively treated as occupying no
    group rather than crashing this tick; _finalize_already_complete_run/
    _reclaim_stale_running already handle that run's own lifecycle
    independently of this snapshot. ``locked=True`` is tick_and_claim's own
    row-level recheck immediately before claiming a candidate (its rows
    must be locked in the same transaction, exactly like the equivalent
    subject_key recheck next to it); the default (unlocked) is the cheap
    upfront filter the candidate query itself is built from."""
    queryset = AutomationLogicalRun.objects.select_for_update() if locked else AutomationLogicalRun.objects
    groups: set[str] = set()
    for plan_summary in queryset.filter(chain_key__in=chains, overall_status="running").values_list("plan_summary", flat=True):
        rule_key = plan_summary.get("ruleKey") if isinstance(plan_summary, dict) else None
        rule = rules_by_key.get(rule_key)
        if rule is not None:
            groups.add(rule["browserGroup"])
    return groups


def tick_and_claim(worker_id: str, exclude_browser_groups: frozenset[str] | None = None) -> dict[str, object] | None:
    """One `claim` call: runs the due-task/recovery/retry tick, then claims the
    oldest pending_claim task whose subject_key has no other task currently
    running, inside select_for_update(skip_locked=True) so concurrent claim
    calls never double-assign the same task (方案.md §5.2 items 1-3).

    并行调度 反审 应修1 (方案.md tmall-daily-task-queue-20261205 §3 item 3):
    ``exclude_browser_groups`` is the scheduler's own prediction of which
    groups it cannot actually run right now even though this logical run's
    own ``running`` bookkeeping says the group is free -- e.g. the shared
    helper `legacy` slot is still occupied by a *different* task-queue
    execution waiting out its ~2-minute idle reaper, or by a real n8n
    jackyun/Tmall-store workflow that the scheduler's own `/health` read
    already saw. Excluding the group here, before ever granting a claim,
    replaces the old "claim then abandon(helper_busy) once the in-process
    helper refuses it" pattern -- that pattern created a real AutomationAttempt
    row (and consumed the attempt budget with the needs-retry-delay
    ``report_abandon`` path) for work that was never going to start, every
    poll tick a legacy slot stayed busy (up to 360 minutes for Jackyun).
    A group this tick never due still is not claimed; this is purely an
    additional exclusion layered onto that existing logic, nothing else
    about claim selection changes."""
    if not WORKER_ID_RE.fullmatch(worker_id or ""):
        raise WorkflowApiError("workerId 无效", code="invalid_request", status=400)
    if exclude_browser_groups is not None and (
        not isinstance(exclude_browser_groups, frozenset)
        or any(not isinstance(group, str) or not BROWSER_GROUP_RE.fullmatch(group) for group in exclude_browser_groups)
    ):
        raise WorkflowApiError("excludeBrowserGroups 无效", code="invalid_request", status=400)
    if _active_maintenance_blocks_claim():  # pragma: no cover - see docstring
        return None
    rules = load_rules()
    rules_by_key = {rule["ruleKey"]: rule for rule in rules}
    now = django_timezone.now()
    today = _local_today()
    paused_rules = load_paused_trial_rules(today)
    with transaction.atomic():
        # 并行调度 反审 可选3: serializes this entire tick (due-task creation,
        # recovery, retry, and claim) against any other concurrent
        # tick_and_claim call, on PostgreSQL only (see _lock_tick_and_claim).
        # Held for the whole transaction below, released on commit/rollback.
        _lock_tick_and_claim()
        _reclaim_stale_running(now, rules_by_key)
        _create_due_tasks(now, today, rules, paused_rules)
        _create_history_tasks(now, today, rules, paused_rules)
        _requeue_due_retries(now, today, rules, paused_rules)
        _expire_stale_pending_tasks(now, today, rules)
        chains = {rule["chain"] for rule in rules}
        running_subjects = _running_subjects_snapshot(chains)
        # 并行调度 反审 应修1: the caller's own prediction (exclude_browser_groups)
        # is unioned into the same set this logical run's own `running` rows
        # already populate -- a group blocked for either reason is skipped by
        # the exact same candidate-loop check below, with no separate branch.
        running_groups = _running_browser_groups_snapshot(chains, rules_by_key) | (exclude_browser_groups or frozenset())
        # 阻断2 (任务指令 "领取只发 plan_date == 北京时间今天的任务"): an
        # earlier day's unfinished task was already retired to `failed` by
        # _expire_stale_pending_tasks above in this same tick, so this filter
        # is a second, independent guarantee against ever claiming it -- not
        # the only thing standing between it and being claimed.
        #
        # 阻断2 第二轮反审: plan_summary.notBeforeAt (set by report_abandon) is
        # a JSON field, not a real column, so it cannot be pushed into this
        # queryset's WHERE/ORDER BY -- it is checked in Python against each
        # row in creation order instead, the same tolerant parse
        # _not_before_at uses elsewhere. The candidate list is bounded by how
        # many *distinct* subject_keys this chain has, never unbounded.
        rule_order = {rule["ruleKey"]: idx for idx, rule in enumerate(rules)}
        pending_candidates = sorted(
            AutomationLogicalRun.objects.select_for_update(skip_locked=True)
            .filter(chain_key__in=chains, overall_status="pending_claim", plan_date=today)
            .exclude(subject_key__in=running_subjects),
            key=lambda row: (
                1 if row.trigger_source == HISTORY_TRIGGER else 0,
                row.created_at,
                rule_order.get(
                    row.plan_summary.get("ruleKey") if isinstance(row.plan_summary, dict) else "",
                    len(rules),
                ),
                str(row.logical_run_id),
            ),
        )
        candidate = None
        for row in pending_candidates:
            not_before = _not_before_at(row)
            if not_before is not None and not_before > now:
                continue
            # 并行调度 (方案.md §3 item 2): a rule whose browserGroup already
            # has a running task is skipped here -- a different group's rule
            # is still eligible on this same tick, so the loop continues
            # scanning rather than returning early. Unknown ruleKey (rule
            # file changed mid-day) falls through to the existing "rule is
            # None" guard further down, exactly as before this change.
            row_rule_key = row.plan_summary.get("ruleKey") if isinstance(row.plan_summary, dict) else None
            if row_rule_key in paused_rules or (isinstance(row.plan_summary, dict) and row.plan_summary.get("trialPausedToday")):
                continue
            row_rule = rules_by_key.get(row_rule_key)
            if row_rule is not None and row_rule["browserGroup"] in running_groups:
                continue
            # A backfill created late in the evening may only become due after
            # the rule's cutoff; it then waits for tomorrow's own task.
            if (row.trigger_source == HISTORY_TRIGGER and row_rule is not None
                    and now.astimezone(BEIJING).time() >= _parse_hhmm(row_rule["retry"]["until"])):
                continue
            # 阻断 (反审 2026-12 第二轮): running_subjects above was read
            # without a lock, before this candidate's own row was locked by
            # select_for_update -- a second concurrent claim() call (two
            # scheduler/worker processes, or any future multi-worker
            # deployment) could have read that same stale snapshot and
            # already be in the process of marking a *different* pending_claim
            # row for this same subject_key `running`, right up until this
            # transaction commits. Re-check for a running row under this
            # candidate's exact subject_key, *inside this same transaction*,
            # with its own lock, immediately before deciding to claim it --
            # this closes that window rather than relying solely on the
            # upfront snapshot. Today there is exactly one scheduler polling
            # serially, so this never actually fires; it is defense-in-depth
            # for any future concurrent caller.
            already_running = (
                AutomationLogicalRun.objects.select_for_update()
                .filter(chain_key__in=chains, subject_key=row.subject_key, overall_status="running")
                .exists()
            )
            if already_running:
                continue
            # Same defense-in-depth, for this candidate's browserGroup rather
            # than its subject_key: closes the equivalent race window for the
            # new group-level exclusion above (the upfront running_groups
            # snapshot was also read without a lock).
            if row_rule is not None and row_rule["browserGroup"] in _running_browser_groups_snapshot(chains, rules_by_key, locked=True):
                continue
            # 阻断 (反审 2026-12 第二轮): every source already succeeded/
            # verified (e.g. report_source closed out every source but the
            # matching report_final was lost -- the heartbeat-stale reclaim
            # in _reclaim_stale_running put this run back to pending_claim
            # anyway, because it only looks at the *attempt*, never at
            # whether the sources underneath it are already done). Handing
            # this out would grant an empty `sources: []` task the runner
            # can do nothing useful with, yet it would still consume one
            # AutomationAttempt against the daily retry budget. Finalize it
            # here instead, directly from the already-recorded per-source
            # results (the same derivation _finalize_logical_run uses), and
            # keep scanning for a candidate that actually has work.
            if not _has_pending_sources(row.logical_run_id):
                _finalize_already_complete_run(row)
                continue
            candidate = row
            break
        if candidate is None:
            return None
        rule = next((r for r in rules if r["ruleKey"] == candidate.plan_summary.get("ruleKey")), None)
        if rule is None:
            return None
        parent_attempt = (
            AutomationAttempt.objects.filter(logical_run_id=candidate.logical_run_id)
            .order_by("-created_at")
            .first()
        )
        attempt = AutomationAttempt.objects.create(
            logical_run_id=candidate.logical_run_id,
            native_workflow_id=NATIVE_WORKFLOW_ID,
            native_execution_id=str(uuid.uuid4()),
            parent_attempt=parent_attempt,
            recovery_reason="retry" if parent_attempt is not None else "",
            stage="claim",
            started_at=now,
        )
        candidate.overall_status = "running"
        # 阻断2: stamp the *new* attempt as current immediately on claim, not
        # only on its first heartbeat. Before this, plan_summary carried
        # whatever currentAttemptId a previous attempt's heartbeat last wrote
        # (or "" if none ever heartbeat), so a newly claimed attempt could be
        # rejected as "not current" by _current_attempt on its very first
        # heartbeat/report call -- the actual deadlock this unit fixes.
        candidate.plan_summary = {**candidate.plan_summary, "heartbeatAt": now.isoformat(),
                                  "currentAttemptId": str(attempt.attempt_id), "notBeforeAt": None}
        candidate.save(update_fields=["overall_status", "plan_summary", "updated_at"])
        pending_sources = list(
            AutomationModuleResult.objects.filter(logical_run_id=candidate.logical_run_id)
            .exclude(import_status__in=["succeeded"])
            .exclude(business_state="verified")
            .values_list("dataset", flat=True)
        )
        # The daily DingTalk notice is planned from the inventory pair
        # (realtime_inventory + inventory_snapshot) being in the same plan
        # (planJdLogisticsNotifications). Any retry may be the one that
        # completes the day, so whenever something is still pending hand out
        # the pair too; re-importing a finished source is idempotent
        # (``duplicate``, or a fresher same-day snapshot). jd_promotion's
        # notifyPair is empty (single daily_gap source), so this is a no-op
        # for that chain.
        # refreshSources names the finished ones among them: the runner skips those
        # while the notice is switched off, and report_source keeps them finished.
        notify_pair = _chain_profile(rule["chain"])["notifyPair"]
        refresh_sources: list[str] = []
        if pending_sources:
            refresh_sources = sorted((set(notify_pair) & set(rule["sources"])) - set(pending_sources))
            pending_sources = sorted(set(pending_sources) | set(refresh_sources))
        # 建议修3 (任务指令): the complement of pending_sources -- every source
        # under this logical run that some *earlier* attempt (not necessarily
        # this one) already drove to succeeded/verified today. The runner
        # needs this to decide whether today's rule is now fully covered
        # (completedSources this attempt succeeds ∪ completedSources already
        # true), since a single claim only ever offers the sources still
        # outstanding, never the whole rule.
        completed_sources = list(
            AutomationModuleResult.objects.filter(logical_run_id=candidate.logical_run_id)
            .filter(Q(import_status="succeeded") | Q(business_state="verified"))
            .values_list("dataset", flat=True)
        )
        # Must stay disjoint from ``sources`` (the helper rejects overlap); a
        # finished inventory source re-offered above for the notice pairing
        # moves out of completedSources.
        completed_sources = [source for source in completed_sources if source not in pending_sources]
        return {
            "logicalRunId": str(candidate.logical_run_id),
            "attemptId": str(attempt.attempt_id),
            "ruleKey": rule["ruleKey"],
            "chain": candidate.chain_key,
            "accountKey": candidate.subject_key,
            "planDate": candidate.plan_date.isoformat(),
            "sources": pending_sources,
            "completedSources": completed_sources,
            "refreshSources": refresh_sources,
            # 并行调度 (方案.md §3 item 2): additive field so the scheduler can
            # track its own per-group in-flight count without re-deriving the
            # group from ruleKey/rules_by_key itself.
            "browserGroup": rule["browserGroup"],
            "scope": "history" if candidate.trigger_source == HISTORY_TRIGGER else "daily",
        }


def _current_attempt(
    logical_run_id: str, attempt_id: str, *, allow_finished: bool = False,
) -> tuple[AutomationLogicalRun, AutomationAttempt]:
    """``allow_finished`` (阻断3 任务指令 "后端 report 对已结束的 attempt 重复
    final 要幂等"): report_final alone passes True so a retried call against
    an attempt that this handler itself already closed returns that attempt
    instead of 409 -- the caller is responsible for treating a returned
    already-finished attempt as "nothing to do, return the recorded outcome"
    rather than re-running any state transition against it. Every other
    caller (heartbeat/report_source/report_abandon) keeps the strict
    "currently running" requirement unchanged."""
    try:
        run = AutomationLogicalRun.objects.select_for_update().get(
            logical_run_id=logical_run_id, chain_key__in=CHAIN_PROFILES,
        )
    except AutomationLogicalRun.DoesNotExist as error:
        raise WorkflowApiError("自动导入任务不存在", code="not_found", status=404) from error
    try:
        attempt = AutomationAttempt.objects.select_for_update().get(
            attempt_id=attempt_id, logical_run_id=run.logical_run_id,
        )
    except AutomationAttempt.DoesNotExist as error:
        raise WorkflowApiError("自动导入执行尝试不存在", code="not_found", status=404) from error
    if allow_finished and attempt.finished_at is not None:
        return run, attempt
    is_current = (
        run.overall_status == "running"
        and attempt.finished_at is None
        and str(run.plan_summary.get("currentAttemptId", "")) in {"", str(attempt.attempt_id)}
    )
    if not is_current:
        raise WorkflowApiError("该执行尝试已不是当前进行中的尝试", code="attempt_not_current", status=409)
    return run, attempt


def heartbeat(logical_run_id: str, attempt_id: str) -> dict[str, object]:
    with transaction.atomic():
        run, _attempt = _current_attempt(logical_run_id, attempt_id)
        now = django_timezone.now()
        run.plan_summary = {**run.plan_summary, "heartbeatAt": now.isoformat(), "currentAttemptId": str(attempt_id)}
        run.save(update_fields=["plan_summary", "updated_at"])
        return {"heartbeatAt": now.isoformat()}


def _valid_history_dates(value: object) -> bool:
    if not isinstance(value, list) or len(value) > HISTORY_MAX_DATES or any(not isinstance(item, str) for item in value):
        return False
    try:
        return len(set(value)) == len(value) and all(date.fromisoformat(item).isoformat() == item for item in value)
    except ValueError:
        return False


def report_source(logical_run_id: str, attempt_id: str, payload: dict[str, object]) -> dict[str, object]:
    """kind=source (方案.md §5.2 item 4 / §2 接口契约): updates exactly one
    AutomationModuleResult row for this logical run + source. ``batchId`` is
    stored into ``reused_batch_id`` when status=duplicate (citing a pre-
    existing batch as authoritative evidence of "nothing new to import") or
    into ``netshop_import_batch_id`` when status=imported (this unit's own new
    evidence, despite that column's name predating the jd-logistics domain --
    see automation_models.AutomationModuleResult's own docstring for why the
    name is kept). A source that reaches imported/duplicate is "done for
    today" and must not be re-offered by a later claim() in the same attempt
    chain (tick_and_claim's pending_sources filter already excludes
    import_status="succeeded" and business_state="verified").

    ``status="partial"`` (jd_promotion and jd_customer_service only --
    docs/jd-promotion-task-queue-20261204/方案.md §3 item 1 and
    docs/jd-customer-service-task-queue-20261205/方案.md §3 item 1: "部分 →
    finished（partial）"): a chain whose rule has a single aggregate source
    (jd_promotion's ``daily_gap``, jd_customer_service's ``rolling_window``)
    reports that source exactly once per attempt, after every missing
    date/day has been attempted, so a run where some but not all dates
    succeeded has no second row to carry that distinction the way
    jd_logistics's four independent sources would. This status stamps
    ``business_state="partial"`` (a value already in BUSINESS_AXIS_CHOICES)
    without claiming ``import_status="succeeded"``; _finalize_logical_run
    treats a partial row as "this logical run made progress" for the
    finished-vs-failed decision without ever counting it as "fully
    succeeded". ``batchId`` alongside ``status="partial"`` is stored into
    ``netshop_import_batch_id`` the same as ``status="imported"`` (one
    evidence batch id is still real evidence of partial progress, even
    though it is only the most recent of several this attempt may have
    produced -- ``batchIds`` below carries the full list). jd_logistics and
    jd_market never send ``status="partial"``, so their per-source-row
    behaviour (always succeeded-vs-failed, never partial at the row level)
    is unchanged. ``successDateCount``/``failedDateCount``/``batchIds`` are
    only meaningful alongside an aggregate multi-date report (jd_promotion,
    jd_customer_service); they are stored into plan_summary.dailyGap (no new
    column) for operator/evidence reading, mirroring the existing
    sourceErrors pattern below.

    ``historyMissingDates`` (tmall_daily and jd_products daily sources): the older
    days this source still misses after the attempt, newest window only. Stored in
    plan_summary.historyGap; an empty list clears the source. It never changes
    this source's own status -- see _create_history_tasks."""
    source = payload.get("source")
    status = payload.get("status")
    stage = payload.get("stage")
    if (
        not isinstance(source, str) or not SOURCE_RE.fullmatch(source)
        or status not in {"imported", "duplicate", "failed", "partial"}
        or not isinstance(stage, str) or not stage
    ):
        raise WorkflowApiError("来源结果字段无效", code="invalid_request", status=400)
    error_class = payload.get("errorClass")
    raw_file_sha256 = payload.get("rawFileSha256")
    row_count = payload.get("rowCount")
    batch_id = payload.get("batchId")
    success_date_count = payload.get("successDateCount")
    failed_date_count = payload.get("failedDateCount")
    batch_ids = payload.get("batchIds")
    if error_class is not None and not isinstance(error_class, str):
        raise WorkflowApiError("errorClass 必须是字符串", code="invalid_request", status=400)
    if raw_file_sha256 is not None and not (isinstance(raw_file_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", raw_file_sha256)):
        raise WorkflowApiError("rawFileSha256 格式无效", code="invalid_request", status=400)
    if row_count is not None and not (isinstance(row_count, int) and not isinstance(row_count, bool) and row_count >= 0):
        raise WorkflowApiError("rowCount 必须是非负整数", code="invalid_request", status=400)
    if batch_id is not None and not isinstance(batch_id, str):
        raise WorkflowApiError("batchId 必须是字符串", code="invalid_request", status=400)
    for field_name, value in (("successDateCount", success_date_count), ("failedDateCount", failed_date_count)):
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
            raise WorkflowApiError(f"{field_name} 必须是非负整数", code="invalid_request", status=400)
    if batch_ids is not None and not (
        isinstance(batch_ids, list) and len(batch_ids) <= 31
        and all(isinstance(item, str) and item for item in batch_ids)
    ):
        raise WorkflowApiError("batchIds 必须是字符串数组", code="invalid_request", status=400)
    history_missing_dates = payload.get("historyMissingDates")
    if history_missing_dates is not None and not _valid_history_dates(history_missing_dates):
        raise WorkflowApiError("historyMissingDates 必须是不重复的 YYYY-MM-DD 日期数组", code="invalid_request", status=400)
    with transaction.atomic():
        run, attempt = _current_attempt(logical_run_id, attempt_id)
        try:
            result = AutomationModuleResult.objects.select_for_update().get(
                logical_run_id=run.logical_run_id, module_key=_module_key(run.chain_key, source),
                subject_key=run.subject_key, dataset=source,
            )
        except AutomationModuleResult.DoesNotExist as error:
            raise WorkflowApiError("来源结果行不存在；claim 授予的来源范围已变化", code="conflict", status=409) from error
        # During a rolling release an older scheduler may omit the scope header, so a
        # backfill runs as a daily task and reports yesterday-only completeness.
        if (run.trigger_source == HISTORY_TRIGGER and status in {"imported", "duplicate"} and history_missing_dates
                and stage not in CLOSED_FOR_TODAY_STAGES):
            status = "partial"
        # Every attempt keeps its own codes: sourceErrors below only holds the latest
        # per source, so an earlier cause would be lost with the next retry.
        attempt_errors = run.plan_summary.get("attemptErrors")
        attempt_errors = attempt_errors if isinstance(attempt_errors, list) else []
        if error_class:
            attempt_errors = [*attempt_errors, {
                "attemptId": str(attempt.attempt_id), "source": source, "errorClass": error_class[:120],
            }][-ATTEMPT_ERRORS_MAX:]
        if status in {"failed", "partial"} and result.import_status == "succeeded":
            # A finished source offered again for the notice (refreshSources): today's
            # data is in, so a failed repetition never takes that back.
            run.plan_summary = {**run.plan_summary, "attemptErrors": attempt_errors}
            run.save(update_fields=["plan_summary", "updated_at"])
            return {"source": source, "status": status}
        succeeded_status = status in {"imported", "duplicate"}
        result.download_status = "succeeded" if succeeded_status else result.download_status
        result.validate_status = "succeeded" if succeeded_status else result.validate_status
        result.import_status = "succeeded" if succeeded_status else "failed"
        # 建议修1 (方案.md 补充): a failing source is stamped gap_remaining (not
        # left at whatever it was, e.g. the default not_started) so a partial
        # logical run's per-source business_state always distinguishes
        # "this source is still outstanding" from "never attempted yet".
        # status="partial" is its own business_state value (see docstring
        # above), distinct from both verified and gap_remaining.
        result.business_state = "verified" if succeeded_status else "partial" if status == "partial" else "gap_remaining"
        if raw_file_sha256:
            result.current_raw_file_sha256 = raw_file_sha256
        if row_count is not None:
            result.current_row_count = row_count
        if batch_id:
            if status == "duplicate":
                result.reused_batch_id = batch_id
            elif status in {"imported", "partial"}:
                result.netshop_import_batch_id = batch_id
        result.evidence_source = stage
        result.evidence_state = "verified" if succeeded_status else result.evidence_state
        result.evidence_observed_at = django_timezone.now()
        result.save()
        plan_summary_updates: dict[str, object] = {"attemptErrors": attempt_errors} if error_class else {}
        if status in {"failed", "partial"} and error_class:
            # Keep the latest error code per source so a failed day can be
            # diagnosed from the task row itself (no new column needed).
            source_errors = {**(run.plan_summary.get("sourceErrors") or {}), source: error_class[:120]}
            plan_summary_updates = {**plan_summary_updates, "lastErrorClass": error_class, "sourceErrors": source_errors}
        elif status == "imported" and error_class:
            # A warning beside a successful import (e.g. JD_MARKET_IMAGES_LOW): visible on
            # the source, without touching its status, the run's outcome or the retries.
            plan_summary_updates = {**plan_summary_updates, "sourceErrors": {**(run.plan_summary.get("sourceErrors") or {}), source: error_class[:120]}}
        elif succeeded_status and source in (run.plan_summary.get("sourceErrors") or {}):
            # Solved by this attempt; the earlier code stays in attemptErrors.
            plan_summary_updates = {**plan_summary_updates, "sourceErrors": {key: value for key, value in run.plan_summary["sourceErrors"].items() if key != source}}
        if success_date_count is not None or failed_date_count is not None or batch_ids is not None:
            plan_summary_updates = {**plan_summary_updates, "dailyGap": {
                "successDateCount": success_date_count, "failedDateCount": failed_date_count, "batchIds": batch_ids,
            }}
        if history_missing_dates is not None:
            plan_summary_updates = {**plan_summary_updates, "historyGap": {
                **(run.plan_summary.get("historyGap") or {}), source: sorted(history_missing_dates),
            }}
        if plan_summary_updates:
            run.plan_summary = {**run.plan_summary, **plan_summary_updates}
            run.save(update_fields=["plan_summary", "updated_at"])
        return {"source": source, "status": status}


def _aux_empty_stopped_sources(
    run: AutomationLogicalRun,
    results: list[AutomationModuleResult],
    plan_summary: dict[str, object],
    *,
    current_attempt_id: str | None = None,
) -> list[str]:
    """Bounded stop-loss for auxiliary sources that repeatedly return empty from
    the upstream platform while all primary/non-auxiliary sources have already
    succeeded. Applies only to scheduled runs whose chain declares a rule in
    AUX_EMPTY_STOP_LOSS_RULES."""
    if run.trigger_source != "schedule":
        return []
    cfg = AUX_EMPTY_STOP_LOSS_RULES.get(run.chain_key)
    if cfg is None:
        return []
    aux_sources = cfg["sources"]
    error_classes = cfg["errorClasses"]
    max_consecutive = int(cfg["maxConsecutiveEmpty"])
    required_primary = cfg["requiredPrimarySources"]

    not_succeeded = [r for r in results if r.import_status != "succeeded"]
    if not not_succeeded or any(r.dataset not in aux_sources for r in not_succeeded):
        return []
    primary_present = [r for r in results if r.dataset in required_primary]
    if not primary_present or any(r.import_status != "succeeded" for r in primary_present):
        return []

    source_errors = plan_summary.get("sourceErrors")
    if not isinstance(source_errors, dict):
        return []
    attempt_errors = plan_summary.get("attemptErrors")
    if not isinstance(attempt_errors, list):
        return []

    for row in not_succeeded:
        if source_errors.get(row.dataset) not in error_classes:
            return []
        consecutive_attempt_ids: set[str] = set()
        for entry in reversed(attempt_errors):
            if not isinstance(entry, dict) or entry.get("source") != row.dataset:
                continue
            if entry.get("errorClass") not in error_classes:
                break
            aid = str(entry.get("attemptId") or "")
            if aid:
                consecutive_attempt_ids.add(aid)
        if len(consecutive_attempt_ids) < max_consecutive:
            return []
        if current_attempt_id is not None and current_attempt_id not in consecutive_attempt_ids:
            return []
    return sorted(row.dataset for row in not_succeeded)


def _finalize_logical_run(
    run: AutomationLogicalRun,
    *,
    outcome: str,
    error_class: str | None,
    current_attempt_id: str | None = None,
) -> None:
    results = list(AutomationModuleResult.objects.filter(logical_run_id=run.logical_run_id))
    fully_succeeded = [r for r in results if r.import_status == "succeeded"]
    # jd_promotion's and jd_customer_service's single-row "partial" report
    # (see report_source's docstring) never sets import_status="succeeded",
    # only business_state="partial" -- counted here as "this run made
    # progress" without ever counting toward "fully succeeded". jd_logistics's
    # four rows and jd_market's per-category rows never carry
    # business_state="partial", so any_progress is exactly fully_succeeded
    # for those chains -- unchanged behaviour.
    any_progress = [r for r in results if r.import_status == "succeeded" or r.business_state == "partial"]
    plan_summary = dict(run.plan_summary)
    plan_summary["heartbeatAt"] = None
    plan_summary["currentAttemptId"] = ""
    if error_class:
        plan_summary["lastErrorClass"] = error_class
    if outcome == "needs_human":
        plan_summary["needsHumanReason"] = error_class or ""
        plan_summary["finalOutcome"] = "needs_human"
        if error_class in _chain_profile(run.chain_key)["credentialRiskErrorClasses"]:
            plan_summary["noAutoRetry"] = True
        run.overall_status = "needs_human"
    elif outcome == "finished" and fully_succeeded and len(fully_succeeded) == len(results):
        plan_summary["finalOutcome"] = "finished"
        plan_summary.pop("auxEmptyStoppedSources", None)
        plan_summary.pop("auxEmptyStopReason", None)
        run.overall_status = "finished"
    elif any_progress:
        # 建议修1: overall_status stays "finished" (the attempt genuinely
        # ended, not stuck/unknown), but finalOutcome="partial" keeps this
        # task eligible for _requeue_due_retries under the same
        # maxAttempts/until budget as an ordinary failure -- "finished" here
        # is not the same thing as "done for today".
        # Bounded auxiliary-empty stop-loss: when only configured auxiliary
        # sources remain and they repeatedly returned platform-empty while
        # primary sources succeeded, stamp finalOutcome="partial_aux_empty"
        # so automatic hourly retries stop for today.
        stopped_aux = (
            _aux_empty_stopped_sources(
                run,
                results,
                plan_summary,
                current_attempt_id=current_attempt_id,
            )
            if outcome == "finished"
            else []
        )
        if stopped_aux:
            plan_summary["finalOutcome"] = "partial_aux_empty"
            plan_summary["auxEmptyStoppedSources"] = stopped_aux
            plan_summary["auxEmptyStopReason"] = AUX_EMPTY_STOP_REASON
            stopped_set = set(stopped_aux)
            for row in results:
                if row.dataset in stopped_set:
                    row.evidence_source = "aux_empty_stopped"
                    row.save(update_fields=["evidence_source", "updated_at"])
        else:
            plan_summary["finalOutcome"] = "partial"
            plan_summary.pop("auxEmptyStoppedSources", None)
            plan_summary.pop("auxEmptyStopReason", None)
        run.overall_status = "finished"
    else:
        plan_summary["finalOutcome"] = "failed"
        run.overall_status = "failed"
    run.plan_summary = plan_summary
    run.save(update_fields=["overall_status", "plan_summary", "updated_at"])


def report_final(logical_run_id: str, attempt_id: str, payload: dict[str, object]) -> dict[str, object]:
    """kind=final (方案.md §5.2 item 7 / §5.3): closes the current attempt and
    derives the logical run's terminal state from the already-recorded
    per-source results, never from the helper's own outcome claim alone --
    "finished" with every source succeeded, "finished" + plan_summary.
    finalOutcome="partial" with some but not all, "failed" with none, or
    "needs_human" when the helper says so (its own loginNeedsHuman() already
    decided that upstream of this call).

    阻断3 (任务指令) "后端 report 对已结束的 attempt 重复 final 要幂等": a retry of
    the exact same final report after a lost response (the runner's HTTP call
    timed out, but this handler had already committed) must return 200 with
    the attempt's own already-recorded terminal outcome, not 409
    `attempt_not_current` -- 409 there would make reportRunnerFailure (tools/
    autoimport/jd-logistics-runner.ts) misclassify a successful completion as
    a failure. This check is keyed on *this specific attempt_id* having
    already finished, not on whether it is still "current": a later attempt
    may have since been claimed and even finished itself, and this stale
    retry must not re-run _finalize_logical_run against today's run state
    with yesterday's payload."""
    outcome = payload.get("outcome")
    if outcome not in {"finished", "failed", "needs_human"}:
        raise WorkflowApiError("outcome 无效", code="invalid_request", status=400)
    error_class = payload.get("errorClass")
    if error_class is not None and not isinstance(error_class, str):
        raise WorkflowApiError("errorClass 必须是字符串", code="invalid_request", status=400)
    with transaction.atomic():
        run, attempt = _current_attempt(logical_run_id, attempt_id, allow_finished=True)
        if attempt.finished_at is not None:
            return {"outcome": run.overall_status}
        attempt.finished_at = django_timezone.now()
        if error_class:
            attempt.error_class = error_class
        attempt.save(update_fields=["finished_at", "error_class"])
        _finalize_logical_run(
            run,
            outcome=outcome,
            error_class=error_class,
            current_attempt_id=str(attempt.attempt_id),
        )
        return {"outcome": run.overall_status}


def report_abandon(logical_run_id: str, attempt_id: str, payload: dict[str, object]) -> dict[str, object]:
    """kind=abandon (方案.md §2 "占锁" / 接口契约): the attempt is closed
    without counting as a failure (e.g. the shared Chromium-ownership lock was
    busy), and the task returns to pending_claim for the next tick to retry --
    not recorded as `failed`, so it does not consume the ordinary 60-minute
    retry budget (阻断2 第二轮反审: see _counted_attempts, which this attempt's
    error_class now makes the count exclude).

    plan_summary.notBeforeAt is stamped ABANDON_RETRY_DELAY into the future
    and tick_and_claim's own claim query (阻断2 第二轮反审) will not offer this
    task again before then. Without this, a worker whose poll interval is
    far shorter than the time the shared Chromium lock usually stays busy
    would reclaim, abandon and reclaim again every poll -- a new
    AutomationAttempt row (and a new helper manifest.json) each time, even
    though nothing about the lock has changed."""
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason:
        raise WorkflowApiError("reason 无效", code="invalid_request", status=400)
    with transaction.atomic():
        run, attempt = _current_attempt(logical_run_id, attempt_id)
        now = django_timezone.now()
        attempt.finished_at = now
        attempt.error_class = f"ABANDONED_{reason.upper()}"
        attempt.save(update_fields=["finished_at", "error_class"])
        run.overall_status = "pending_claim"
        run.plan_summary = {**run.plan_summary, "heartbeatAt": None, "currentAttemptId": "",
                            "notBeforeAt": (now + ABANDON_RETRY_DELAY).isoformat()}
        run.save(update_fields=["overall_status", "plan_summary", "updated_at"])
        return {"status": "pending_claim"}


def report(logical_run_id: str, attempt_id: str, payload: dict[str, object]) -> dict[str, object]:
    kind = payload.get("kind")
    if kind == "source":
        return report_source(logical_run_id, attempt_id, payload)
    if kind == "final":
        return report_final(logical_run_id, attempt_id, payload)
    if kind == "abandon":
        return report_abandon(logical_run_id, attempt_id, payload)
    raise WorkflowApiError("kind 无效", code="invalid_request", status=400)


def requeue(logical_run_id: str) -> dict[str, object]:
    """POST /autoimport/requeue (方案.md §2 "重新排队" / 接口契约, admin only --
    enforced by the caller, not here): a needs_human or failed task, or one that
    finished only partially, returns to pending_claim so the next tick can claim
    it again. Partial must be allowed: once its daily retries are used up nothing
    else moves it on before it expires at midnight. Only its unfinished sources
    are offered again."""
    with transaction.atomic():
        try:
            run = AutomationLogicalRun.objects.select_for_update().get(
                logical_run_id=logical_run_id, chain_key__in=CHAIN_PROFILES,
            )
        except AutomationLogicalRun.DoesNotExist as error:
            raise WorkflowApiError("自动导入任务不存在", code="not_found", status=404) from error
        final_outcome = run.plan_summary.get("finalOutcome") if isinstance(run.plan_summary, dict) else None
        is_partial = run.overall_status == "finished" and final_outcome in {"partial", "partial_aux_empty"}
        if run.overall_status not in {"needs_human", "failed"} and not is_partial:
            raise WorkflowApiError("只能重新排队处于需人工、失败或部分完成状态的任务", code="conflict", status=409)
        if run.trigger_source == HISTORY_TRIGGER:
            rule = next((item for item in load_rules() if item["ruleKey"] == run.plan_summary.get("ruleKey")), None)
            if rule is None or django_timezone.now().astimezone(BEIJING).time() >= _parse_hhmm(rule["retry"]["until"]):
                raise WorkflowApiError(
                    "今天已过该补缺任务的截止时间，剩余日期由明天的任务重新登记", code="conflict", status=409,
                )
        plan_summary = {
            **(run.plan_summary if isinstance(run.plan_summary, dict) else {}),
            "heartbeatAt": None,
            "noAutoRetry": False,
            "notBeforeAt": None,
        }
        plan_summary.pop("finalOutcome", None)
        plan_summary.pop("trialPausedToday", None)
        plan_summary.pop("auxEmptyStoppedSources", None)
        plan_summary.pop("auxEmptyStopReason", None)
        AutomationModuleResult.objects.filter(
            logical_run_id=run.logical_run_id,
            evidence_source="aux_empty_stopped",
        ).update(evidence_source="")
        rule_key = plan_summary.get("ruleKey")
        run.overall_status = "pending_claim"
        run.plan_summary = plan_summary
        run.save(update_fields=["overall_status", "plan_summary", "updated_at"])
    if isinstance(rule_key, str) and RULE_KEY_RE.fullmatch(rule_key):
        _clear_paused_trial_rule(rule_key, run.plan_date)
        today = _local_today()
        if run.plan_date != today:
            _clear_paused_trial_rule(rule_key, today)
    return {"status": "pending_claim"}
