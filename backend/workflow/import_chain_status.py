"""Bounded, read-only n8n status projection; node payloads never leave this reader."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime, time as day_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import DatabaseError

from .automation_models import AutomationAttempt, AutomationLogicalRun, AutomationModuleResult
from .autoimport import load_rules, waiting_until
from .errors import WorkflowApiError

BEIJING = ZoneInfo("Asia/Shanghai")
CATALOG = Path(__file__).with_name("import_chain_catalog.json")
MAX_ROWS = 2000
SYNTHETIC_APPLICATION_ID = 0x54525349
MAX_MANUAL_RUNS = 64
MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_TOTAL_EVIDENCE_BYTES = 8 * 1024 * 1024


def _complete_manual_run(row, evidence, contract):
    """Inspect only run metadata, not HTTP parameters, credentials or output values.

    A successful editor execution can be a single-node test. Require the original
    manual entry and every registered business stage to actually finish in this
    execution, without pinned/cached input or a partial-execution destination.
    n8n stores execution data as a flatted table; dereference only known fields,
    avoiding recursive expansion of arbitrary payloads or cyclic references.
    """
    if not evidence or not contract:
        return False
    try:
        definition = json.loads(evidence["workflowData"])
        values = json.loads(evidence["data"])
        if not isinstance(values, list) or not 1 <= len(values) <= 10000:
            return False

        def ref(value):
            if isinstance(value, str) and value.isascii() and value.isdigit():
                return values[int(value)]
            return value

        def obj(value):
            value = ref(value)
            if not isinstance(value, dict):
                raise ValueError("Invalid metadata object")
            return value

        root = obj(values[0])
        result = obj(root["resultData"])
        if (definition["id"] != row["workflowId"] or definition.get("pinData")
                or obj(root["startData"]) or ref(result.get("pinData")) or result.get("error")):
            return False
        run = obj(result["runData"])
        started, stopped = _instant(row["startedAt"]), _instant(row["stoppedAt"])
        if not started or not stopped or stopped < started:
            return False
        prior_index, prior_time = -1, started.timestamp() * 1000
        optional_presence, repeated = [], {}
        for expected in contract:
            aliases = expected.get("aliases", [])
            if not isinstance(aliases, list) or len(aliases) > 1:
                return False
            names = [expected["name"], *aliases]
            if (any(not isinstance(name, str) or not name or len(name) > 200 for name in names)
                    or len(set(names)) != len(names)):
                return False
            nodes = [n for n in definition["nodes"] if n["name"] in names]
            if expected.get("optional") is True:
                optional_presence.append(bool(nodes))
                if not nodes:
                    if any(name in run for name in names):
                        return False
                    continue
            on_error = expected.get("onError", "stopWorkflow")
            if (on_error not in {"stopWorkflow", "continueErrorOutput"}
                    or len(nodes) != 1 or nodes[0]["type"] != expected["type"] or nodes[0].get("disabled")
                    or nodes[0].get("continueOnFail") or nodes[0].get("onError", "stopWorkflow") != on_error):
                return False
            attempts = ref(run[nodes[0]["name"]])
            if not isinstance(attempts, list) or not attempts:
                return False
            maximum = expected.get("maximumAttempts", 10000)
            if type(maximum) is not int or not 1 <= maximum <= 10000 or len(attempts) > maximum:
                return False
            # Every recorded attempt must be real and successful. Use the final
            # attempt for ordering; loops in other coordination nodes are allowed.
            for attempt in attempts:
                attempt = obj(attempt)
                if ref(attempt.get("executionStatus")) != "success" or attempt.get("error"):
                    return False
            group = expected.get("repeatGroup")
            if group:
                repeated.setdefault(group, []).append((attempts, prior_index, prior_time))
            last = obj(attempts[-1])
            index, stamp, duration = last["executionIndex"], last["startTime"], last["executionTime"]
            if (type(index) is not int or type(stamp) not in (int, float) or type(duration) not in (int, float)
                    or not math.isfinite(stamp) or not math.isfinite(duration)
                    or index <= prior_index or not prior_time <= stamp <= stopped.timestamp() * 1000
                    or duration < 0 or stamp + duration > stopped.timestamp() * 1000):
                return False
            prior_index, prior_time = index, stamp
        if optional_presence and any(optional_presence) != all(optional_presence):
            return False
        if optional_presence and all(optional_presence):
            for group in repeated.values():
                count = len(group[0][0])
                if len(group) != 4 or any(len(attempts) != count for attempts, _, _ in group):
                    return False
                index, stamp = group[0][1:]
                for cycle in range(count):
                    for attempts, _, _ in group:
                        attempt = obj(attempts[cycle])
                        next_index, next_stamp, duration = (attempt["executionIndex"], attempt["startTime"], attempt["executionTime"])
                        if (type(next_index) is not int or type(next_stamp) not in (int, float)
                                or type(duration) not in (int, float) or not math.isfinite(next_stamp)
                                or not math.isfinite(duration) or next_index <= index or next_stamp < stamp
                                or duration < 0 or next_stamp + duration > stopped.timestamp() * 1000):
                            return False
                        index, stamp = next_index, next_stamp + duration
        return True
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        return False


def _unavailable():
    return WorkflowApiError("暂时无法读取 n8n 执行状态，不能据此判断今天是否完成。", code="n8n_status_unavailable", status=503)


def _instant(value):
    if value is None:
        return None
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def summarize_workflow(workflow_id, active, rows):
    # All rows have already been restricted to today's terminal executions or
    # currently active executions. Manual successes have full-run evidence.
    # n8n SQLite timestamps may omit the zone or include milliseconds. Return
    # explicit Beijing (+08:00) offsets, preserving the instant and the fixed
    # workflow wall clock even when the viewer's browser is in a different timezone.
    rows = [{**r, "startedAt": _instant(r["startedAt"]).astimezone(BEIJING).isoformat() if r["startedAt"] else None,
             "stoppedAt": _instant(r["stoppedAt"]).astimezone(BEIJING).isoformat() if r["stoppedAt"] else None} for r in rows]
    success = [r for r in rows if r["status"] == "success" and r["stoppedAt"]]
    success.sort(key=lambda r: _instant(r["stoppedAt"]), reverse=True)
    ongoing = [r for r in rows if r["status"] in {"new", "running", "waiting"} and not r["stoppedAt"]]
    rows = sorted(rows, key=lambda r: (_instant(r["stoppedAt"] or r["startedAt"]), int(r["id"])), reverse=True)
    latest = max(ongoing, key=lambda r: int(r["id"])) if ongoing else (rows[0] if rows else None)
    state = "no_record"
    if latest:
        state = {"success": "completed", "new": "pending", "running": "running", "waiting": "waiting",
                 "error": "failed", "crashed": "failed", "canceled": "cancelled"}.get(latest["status"], "unknown")
        if state == "completed" and not latest["stoppedAt"]:
            state = "unknown"
    return {"workflowId": workflow_id, "active": active, "state": state,
            "completedToday": bool(success), "completedAt": success[0]["stoppedAt"] if success else None,
            "completedMode": success[0]["mode"] if success else None,
            "executionId": str(latest["id"]) if latest else None,
            "executionMode": latest["mode"] if latest else None,
            "startedAt": latest["startedAt"] if latest else None,
            "finishedAt": latest["stoppedAt"] if latest else None}


def _autoimport_instant(value):
    if value is None:
        return None
    return value.astimezone(BEIJING).isoformat()


_AUTOIMPORT_STATE = {
    "pending_claim": "pending", "queued": "pending", "running": "running",
    "failed": "failed", "result_unknown": "failed", "needs_human": "failed",
}


def _parse_beijing_hhmm(value):
    hours, minutes = value.split(":")
    return day_time(int(hours), int(minutes))


def _autoimport_heartbeat(plan_summary):
    raw = plan_summary.get("heartbeatAt") if isinstance(plan_summary, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return _autoimport_instant(parsed)


def _compute_next_retry_at(run, rule, attempt_count, last_finished_at, today):
    status = run.overall_status
    summary = run.plan_summary if isinstance(run.plan_summary, dict) else {}
    if summary.get("finalOutcome") == "partial_aux_empty" or summary.get("noAutoRetry") or summary.get("trialPausedToday"):
        return None
    is_partial = status == "finished" and summary.get("finalOutcome") == "partial"
    if status != "failed" and not is_partial:
        return None
    retry_cfg = rule.get("retry") or {}
    max_attempts = retry_cfg.get("maxAttempts", 6)
    if max_attempts is not None and attempt_count >= max_attempts or last_finished_at is None:
        return None
    interval_minutes = retry_cfg.get("intervalMinutes", 60)
    until_str = retry_cfg.get("until", "23:00")
    candidate = last_finished_at.astimezone(BEIJING) + timedelta(minutes=interval_minutes)
    until_dt = datetime.combine(today, _parse_beijing_hhmm(until_str), tzinfo=BEIJING)
    if candidate.date() != today or candidate >= until_dt:
        return None
    return candidate.isoformat()


def _autoimport_item(rule_key, rule, today, *, run=None, attempts=None, module_results=None):
    """Read-only projection of one autoimport rule's today status:
    reads AutomationLogicalRun/AutomationAttempt/AutomationModuleResult
    (SELECT only, already granted to the workflow reader role)."""
    if run is None:
        run = AutomationLogicalRun.objects.filter(
            chain_key=rule["chain"], subject_key=rule["accountKey"], plan_date=today,
            trigger_source="schedule",
        ).first()
    retry_cfg = rule.get("retry") or {}
    max_attempts = retry_cfg.get("maxAttempts", 6)
    rule_sources = list(rule.get("sources") or [])
    base = {
        "workflowId": f"autoimport-{rule_key}",
        "ruleKey": rule_key,
        "chainKey": rule["chain"],
        "browserGroup": rule.get("browserGroup", "jd"),
        "active": bool(rule["enabled"]),
        "origin": "autoimport",
        "completedToday": False,
        "completedAt": None,
        "completedMode": None,
        "executionId": None,
        "executionMode": None,
        "startedAt": None,
        "finishedAt": None,
        "overallStatus": None,
        "finalOutcome": None,
        "attemptCount": 0,
        "maxAttempts": max_attempts,
        "heartbeatAt": None,
        "nextRetryAt": None,
        "notBeforeAt": None,
        "lastErrorClass": "",
        "noAutoRetry": False,
        "sourceResults": [],
    }
    if run is None or not isinstance(run.plan_summary, dict) or run.plan_summary.get("ruleKey") != rule_key:
        return {
            **base,
            "state": "no_record",
            "completionTier": "disabled" if not rule["enabled"] else "not_due",
            "sourceSummary": {
                "total": len(rule_sources),
                "succeeded": 0,
                "missing": list(rule_sources),
                "auxEmptyStopped": [],
                "failed": [],
                "pending": list(rule_sources),
            },
        }
    status = run.overall_status
    summary = run.plan_summary
    final_outcome = summary.get("finalOutcome") or None
    run_attempts = list(attempts) if attempts is not None else list(run.attempts.order_by("-created_at"))
    attempt = run_attempts[0] if run_attempts else None
    counted_attempts = sum(1 for a in run_attempts if not (a.error_class or "").startswith("ABANDONED_"))
    finished_attempts = [a for a in run_attempts if a.finished_at is not None]
    last_finished = max(finished_attempts, key=lambda a: a.finished_at).finished_at if finished_attempts else None
    run_results = list(module_results) if module_results is not None else list(
        AutomationModuleResult.objects.filter(logical_run_id=run.logical_run_id)
    )
    results_by_dataset = {r.dataset: r for r in run_results}
    source_errors = summary.get("sourceErrors") if isinstance(summary.get("sourceErrors"), dict) else {}
    projected_sources = []
    for src in rule_sources:
        row = results_by_dataset.get(src)
        projected_sources.append({
            "source": src,
            "downloadStatus": row.download_status if row else "not_started",
            "validateStatus": row.validate_status if row else "not_started",
            "importStatus": row.import_status if row else "not_started",
            "verifyStatus": row.verify_status if row else "not_started",
            "businessState": row.business_state if row else "not_started",
            "batchId": (row.netshop_import_batch_id or None) if row else None,
            "reusedBatchId": (row.reused_batch_id or None) if row else None,
            "evidenceSource": (row.evidence_source or "") if row else "",
            "errorClass": str(source_errors.get(src) or ""),
        })
    raw_aux_stopped = summary.get("auxEmptyStoppedSources")
    aux_stopped_cfg = (
        {str(item) for item in raw_aux_stopped if isinstance(item, str)}
        if final_outcome == "partial_aux_empty" and isinstance(raw_aux_stopped, list)
        else set()
    )
    succeeded_sources = [
        s["source"]
        for s in projected_sources
        if s["importStatus"] == "succeeded" or s["businessState"] == "verified"
    ]
    succeeded_set = set(succeeded_sources)
    aux_empty_stopped_sources = [
        s["source"]
        for s in projected_sources
        if s["source"] not in succeeded_set
        and (s["evidenceSource"] == "aux_empty_stopped" or s["source"] in aux_stopped_cfg)
    ]
    aux_stopped_set = set(aux_empty_stopped_sources)
    failed_sources = [
        s["source"]
        for s in projected_sources
        if s["source"] not in succeeded_set
        and s["source"] not in aux_stopped_set
        and (s["importStatus"] == "failed" or s["businessState"] in {"failed", "gap_remaining", "partial"})
    ]
    failed_set = set(failed_sources)
    pending_sources = [
        s["source"]
        for s in projected_sources
        if s["source"] not in succeeded_set
        and s["source"] not in aux_stopped_set
        and s["source"] not in failed_set
    ]
    missing_sources = [s["source"] for s in projected_sources if s["source"] not in succeeded_set]
    source_summary = {
        "total": len(projected_sources),
        "succeeded": len(succeeded_sources),
        "missing": missing_sources,
        "auxEmptyStopped": aux_empty_stopped_sources,
        "failed": failed_sources,
        "pending": pending_sources,
    }
    last_error = str(
        summary.get("needsHumanReason")
        or summary.get("lastErrorClass")
        or (attempt.error_class if attempt and not (attempt.error_class or "").startswith("ABANDONED_") else "")
        or ""
    )
    item = {
        **base,
        "executionId": str(run.logical_run_id),
        "startedAt": _autoimport_instant(attempt.started_at) if attempt else None,
        "finishedAt": _autoimport_instant(attempt.finished_at) if attempt else None,
        "overallStatus": status,
        "finalOutcome": final_outcome,
        "attemptCount": counted_attempts,
        "heartbeatAt": _autoimport_heartbeat(summary),
        "nextRetryAt": _compute_next_retry_at(run, rule, counted_attempts, last_finished, today),
        "notBeforeAt": waiting_until(run),
        "lastErrorClass": last_error,
        "noAutoRetry": bool(summary.get("noAutoRetry")),
        "sourceResults": projected_sources,
        "sourceSummary": source_summary,
    }
    if status == "finished":
        if final_outcome == "partial_aux_empty":
            item["state"] = "partial"
            item["completedToday"] = False
            item["completedAt"] = None
            item["partial"] = True
            item["auxEmptyStopped"] = True
            item["auxEmptyStopReason"] = str(summary.get("auxEmptyStopReason") or "")
            item["completionTier"] = "partial_aux_empty"
        elif final_outcome == "partial":
            item["state"] = "partial"
            item["completedToday"] = False
            item["completedAt"] = None
            item["partial"] = True
            item["completionTier"] = "partial"
        else:
            item["state"] = "completed"
            item["completedToday"] = True
            # The front-end validator requires completedAt whenever completedToday
            # is true; a run finalized without a finished attempt (all sources
            # already complete) falls back to the run's own last update time.
            item["completedAt"] = _autoimport_instant((attempt.finished_at if attempt else None) or run.updated_at)
            item["completionTier"] = "full"
    elif status == "needs_human":
        item["state"] = "failed"
        item["needsHuman"] = True
        item["completionTier"] = "needs_human"
    else:
        mapped = _AUTOIMPORT_STATE.get(status, "unknown")
        item["state"] = mapped
        if mapped == "running":
            item["completionTier"] = "running"
        elif mapped == "pending":
            item["completionTier"] = "pending"
        elif mapped == "failed":
            item["completionTier"] = "failed"
        else:
            item["completionTier"] = "disabled" if not rule["enabled"] else "not_due"
    return item


def _summarize_today_items(items):
    summary = {
        "fullCompleted": 0,
        "partial": 0,
        "partialAuxEmpty": 0,
        "needsHuman": 0,
        "failed": 0,
        "active": 0,
        "notDue": 0,
        "disabled": 0,
        "totalSources": 0,
        "succeededSources": 0,
        "missingSources": 0,
        "auxEmptyStoppedSources": 0,
    }
    for item in items:
        tier = item.get("completionTier")
        if tier is None:
            if item.get("active") is False:
                tier = "disabled"
            elif item.get("needsHuman"):
                tier = "needs_human"
            elif item.get("state") == "completed":
                tier = "full"
            elif item.get("state") == "partial":
                tier = "partial_aux_empty" if item.get("auxEmptyStopped") else "partial"
            elif item.get("state") in {"running", "pending", "waiting"}:
                tier = "running"
            elif item.get("state") in {"failed", "cancelled"}:
                tier = "failed"
            else:
                tier = "not_due"
        if tier == "full":
            summary["fullCompleted"] += 1
        elif tier == "partial":
            summary["partial"] += 1
        elif tier == "partial_aux_empty":
            summary["partialAuxEmpty"] += 1
        elif tier == "needs_human":
            summary["needsHuman"] += 1
        elif tier == "failed":
            summary["failed"] += 1
        elif tier in {"running", "pending"}:
            summary["active"] += 1
        elif tier == "disabled":
            summary["disabled"] += 1
        else:
            summary["notDue"] += 1
        src_summary = item.get("sourceSummary")
        if tier != "disabled" and isinstance(src_summary, dict):
            summary["totalSources"] += int(src_summary.get("total") or 0)
            summary["succeededSources"] += int(src_summary.get("succeeded") or 0)
            summary["missingSources"] += len(src_summary.get("missing") or [])
            summary["auxEmptyStoppedSources"] += len(src_summary.get("auxEmptyStopped") or [])
    return summary


def _autoimport_today_items(today, *, catalog=None):
    catalog = catalog if catalog is not None else json.loads(CATALOG.read_text(encoding="utf-8"))
    rule_keys = catalog.get("autoimportRuleKeys", [])
    if not rule_keys:
        return []
    rules_by_key = {rule["ruleKey"]: rule for rule in load_rules()}
    selected_rules = []
    for rule_key in rule_keys:
        rule = rules_by_key.get(rule_key)
        if rule is None:
            raise _unavailable()
        selected_rules.append((rule_key, rule))
    chains = {rule["chain"] for _, rule in selected_rules}
    subjects = {rule["accountKey"] for _, rule in selected_rules}
    runs = list(
        AutomationLogicalRun.objects.filter(
            chain_key__in=chains, subject_key__in=subjects, plan_date=today, trigger_source="schedule",
        )
    )
    run_by_pair = {(r.chain_key, r.subject_key): r for r in runs}
    run_ids = [r.logical_run_id for r in runs]
    attempts_by_run = {}
    if run_ids:
        for att in AutomationAttempt.objects.filter(logical_run_id__in=run_ids).order_by("-created_at"):
            attempts_by_run.setdefault(att.logical_run_id, []).append(att)
    results_by_run = {}
    if run_ids:
        for res in AutomationModuleResult.objects.filter(logical_run_id__in=run_ids):
            results_by_run.setdefault(res.logical_run_id, []).append(res)
    items = []
    for rule_key, rule in selected_rules:
        run = run_by_pair.get((rule["chain"], rule["accountKey"]))
        items.append(_autoimport_item(
            rule_key, rule, today,
            run=run,
            attempts=attempts_by_run.get(run.logical_run_id, []) if run else [],
            module_results=results_by_run.get(run.logical_run_id, []) if run else [],
        ))
    return items


def read_today_status(*, now=None):
    now = now or datetime.now(timezone.utc)
    local_day = now.astimezone(BEIJING).date()
    start = datetime.combine(local_day, day_time(), tzinfo=BEIJING).astimezone(timezone.utc)
    # Resolve tomorrow separately from the fixed Beijing calendar, never the host zone.
    end = datetime.combine(local_day + timedelta(days=1), day_time(), tzinfo=BEIJING).astimezone(timezone.utc)
    try:
        catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _unavailable() from None
    workflow_ids = catalog.get("workflowIds") or []
    autoimport_keys = catalog.get("autoimportRuleKeys") or []
    if (not workflow_ids and not autoimport_keys) or len(workflow_ids) > 32 or len(autoimport_keys) > 64:
        raise _unavailable()
    items = []
    synthetic = False
    if workflow_ids:
        configured = getattr(settings, "N8N_STATUS_DATABASE_PATH", "")
        if not configured:
            raise _unavailable()
        database = Path(configured)
        if not database.is_absolute() or not database.is_file():
            raise _unavailable()
        if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (database, *database.parents)):
            raise _unavailable()
        deadline = time.monotonic() + 2
        connection = None
        try:
            connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            connection.execute("BEGIN")
            marks = ",".join("?" for _ in workflow_ids)
            workflows = {r["id"]: bool(r["active"]) for r in connection.execute(
                f'SELECT id, active FROM workflow_entity WHERE id IN ({marks}) AND "isArchived" = 0', workflow_ids)}
            rows = connection.execute(f'''
                SELECT id, "workflowId", status, mode, COALESCE("startedAt", "createdAt") AS "startedAt", "stoppedAt"
                FROM execution_entity
                WHERE "workflowId" IN ({marks}) AND "deletedAt" IS NULL
                  AND (mode IN ('trigger', 'webhook') OR (mode = 'manual' AND status = 'success' AND "stoppedAt" IS NOT NULL))
                  AND datetime(COALESCE("startedAt", "createdAt")) <= datetime(?)
                  AND ((datetime("stoppedAt") >= datetime(?) AND datetime("stoppedAt") < datetime(?)
                        AND datetime("stoppedAt") <= datetime(?))
                       OR (status IN ('new','running','waiting') AND "stoppedAt" IS NULL))
                ORDER BY id DESC LIMIT ?
            ''', [*workflow_ids, now.isoformat(), start.isoformat(), end.isoformat(), now.isoformat(), MAX_ROWS + 1]).fetchall()
            if len(rows) > MAX_ROWS:
                raise _unavailable()  # Never infer a missing success from truncated history.
            manual_rows = [r for r in rows if r["mode"] == "manual"]
            if len(manual_rows) > MAX_MANUAL_RUNS:
                raise _unavailable()
            accepted_manual, total_bytes = set(), 0
            for row in manual_rows:
                if time.monotonic() > deadline:
                    raise _unavailable()
                evidence = connection.execute('''
                    SELECT data, "workflowData" FROM execution_data WHERE "executionId" = ?
                    AND length(CAST(data AS BLOB)) <= ? AND length(CAST("workflowData" AS BLOB)) <= ?
                ''', [row["id"], MAX_EVIDENCE_BYTES, MAX_EVIDENCE_BYTES]).fetchone()
                if evidence:
                    total_bytes += sum(len(v.encode("utf-8")) for v in evidence)
                    if total_bytes > MAX_TOTAL_EVIDENCE_BYTES:
                        raise _unavailable()
                if _complete_manual_run(row, evidence, catalog.get("manualCompletion", {}).get(row["workflowId"])):
                    accepted_manual.add(row["id"])
            rows = [r for r in rows if r["mode"] != "manual" or r["id"] in accepted_manual]
            if time.monotonic() > deadline:
                raise _unavailable()
            synthetic = connection.execute("PRAGMA application_id").fetchone()[0] == SYNTHETIC_APPLICATION_ID
            for workflow_id in workflow_ids:
                if workflow_id not in workflows:
                    items.append({"workflowId": workflow_id, "active": None, "state": "unavailable", "completedToday": False,
                                  "completedAt": None, "completedMode": None, "executionId": None, "executionMode": None,
                                  "startedAt": None, "finishedAt": None})
                else:
                    items.append(summarize_workflow(workflow_id, workflows[workflow_id], [dict(r) for r in rows if r["workflowId"] == workflow_id]))
        except (sqlite3.Error, ValueError, TypeError, OSError):
            raise _unavailable() from None
        finally:
            if connection:
                connection.close()
    try:
        items.extend(_autoimport_today_items(local_day, catalog=catalog))
    except (DatabaseError, ValueError, TypeError):
        raise _unavailable() from None
    source = "autoimport_task_queue" if not workflow_ids else ("synthetic_n8n" if synthetic else "n8n_execution_metadata")
    return {"date": local_day.isoformat(), "timezone": "Asia/Shanghai", "checkedAt": now.astimezone(BEIJING).isoformat(),
            "dayStart": start.isoformat(), "dayEnd": end.isoformat(),
            "source": source, "summary": _summarize_today_items(items), "items": items}
