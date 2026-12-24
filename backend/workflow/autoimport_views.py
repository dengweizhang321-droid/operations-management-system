"""HTTP views for the autoimport task-queue pilots (方案 B, 2026-12-03 /
2026-12-04 -- jd_logistics and jd_promotion share these views; chain
dispatch lives entirely in autoimport.py's CHAIN_PROFILES).

Thin adapters only, matching backend/workflow/automation_run_views.py's own
convention: parse/validate the request, call autoimport.py, return JSON
through the existing `_json`/`_error`/`_principal`/`_body` helpers and the
existing idempotent write-request receipt machinery
(claim_write_request/complete_write_request/fail_write_request). Role
requirement is operator-or-above for claim/heartbeat/report, admin-only for
requeue (方案.md §7 "接口").
"""

from __future__ import annotations

import base64
from datetime import date
import hashlib
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.utils import Error as DjangoDatabaseError
from django.views.decorators.http import require_GET, require_POST

from . import autoimport, autoimport_daily_gap
from .errors import WorkflowApiError
from .revisions import revision_value
from .views import _body, _error, _json, _principal
from .write_requests import claim_write_request, complete_write_request, fail_write_request

WRITE_ROLES = {"operator", "admin"}
REQUEUE_ROLES = {"admin"}

# 阻断1 (任务指令): before docs/jd-logistics-task-queue-20261203/授权下发步骤.md
# has been run once after this unit's release, teruisi_workflow_writer has none
# of the four automation_* tables' privileges yet -- that is the reviewed
# "before" state (see tools/workflow_automation_catalog.py's module docstring
# and backend/teruisi_backend/health.py's WORKFLOW_WRITER_CONDITIONAL_AUTOIMPORT_TABLES),
# not a misconfiguration. PostgreSQL's own error for that is SQLSTATE 42501
# (insufficient_privilege), which psycopg raises as InsufficientPrivilege (a
# ProgrammingError) and Django re-wraps as django.db.utils.ProgrammingError
# with the original psycopg exception attached as __cause__. Every caller
# (claim/heartbeat/report/requeue) must see a stable, non-500 503 for this
# specific case -- a bare 500 would look like this unit's own bug, not the
# known, temporary, operator-actionable "not provisioned yet" state.
_INSUFFICIENT_PRIVILEGE_SQLSTATE = "42501"


def _is_autoimport_not_provisioned(error: BaseException) -> bool:
    if not isinstance(error, DjangoDatabaseError):
        return False
    cause = error.__cause__
    return getattr(cause, "sqlstate", None) == _INSUFFICIENT_PRIVILEGE_SQLSTATE


def _replay_autoimport_write(request, principal, callback):
    """Same claim/complete/fail shape as backend/workflow/views.py's private
    `_replay_write`, but bound to the new `authority_scope="autoimport"`
    (write_requests.claim_write_request) instead of "launch"/"operations" --
    autoimport has no pre-PostgreSQL legacy write-authority object to lock on
    (see write_requests.py's inline comment at that branch)."""
    claim = claim_write_request(
        request_id=request.headers.get("X-Teruisi-Request-Id", "").strip(),
        actor_email=principal.email.strip().lower(),
        method=request.method,
        path=request.path,
        body_sha256=request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower(),
        query_sha256=hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest(),
        authority_scope="autoimport",
    )
    if claim.replay_payload is not None and claim.replay_status is not None:
        return _json(claim.replay_payload, claim.replay_status, revision=revision_value(), replayed=True)
    try:
        with transaction.atomic():
            payload, status = callback()
            complete_write_request(claim, response_status=status, response_payload=payload)
        return _json(payload, status, revision=revision_value())
    except Exception as error:
        fail_write_request(claim)
        if _is_autoimport_not_provisioned(error):
            raise WorkflowApiError(
                "自动导入数据库角色尚未完成授权下发，请参考授权下发步骤文档执行一次性授权",
                code="autoimport_not_provisioned", status=503,
            ) from error
        raise


@require_POST
def claim(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        # 并行调度 反审 应修1 (方案.md tmall-daily-task-queue-20261205 §3 item 3):
        # excludeBrowserGroups is optional -- an old scheduler build (or a
        # test) that never sends it keeps claiming exactly as before this field
        # existed. Shape-validated here (list of strings); tick_and_claim itself
        # validates each entry is a well-formed browserGroup token.
        if not {"workerId"}.issubset(payload) or not set(payload).issubset({"workerId", "excludeBrowserGroups"}):
            raise WorkflowApiError("claim 请求字段无效", code="invalid_request", status=400)
        worker_id = payload.get("workerId")
        if not isinstance(worker_id, str):
            raise WorkflowApiError("workerId 必须是字符串", code="invalid_request", status=400)
        raw_exclude = payload.get("excludeBrowserGroups")
        if raw_exclude is not None and (
            not isinstance(raw_exclude, list) or any(not isinstance(group, str) for group in raw_exclude)
        ):
            raise WorkflowApiError("excludeBrowserGroups 必须是字符串数组", code="invalid_request", status=400)
        exclude_browser_groups = frozenset(raw_exclude) if raw_exclude is not None else None

        def run():
            task = autoimport.tick_and_claim(worker_id, exclude_browser_groups)
            return {"task": task}, 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "自动导入任务领取失败")


def _uuid_field(payload: dict[str, object], key: str) -> str:
    import uuid

    value = payload.get(key)
    if not isinstance(value, str):
        raise WorkflowApiError(f"{key} 无效", code="invalid_request", status=400)
    try:
        return str(uuid.UUID(value))
    except ValueError as error:
        raise WorkflowApiError(f"{key} 格式无效", code="invalid_request", status=400) from error


@require_POST
def heartbeat(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        if set(payload) != {"logicalRunId", "attemptId"}:
            raise WorkflowApiError("heartbeat 请求字段无效", code="invalid_request", status=400)
        logical_run_id = _uuid_field(payload, "logicalRunId")
        attempt_id = _uuid_field(payload, "attemptId")

        def run():
            return autoimport.heartbeat(logical_run_id, attempt_id), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "自动导入心跳更新失败")


@require_POST
def report(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        required = {"logicalRunId", "attemptId", "kind"}
        if not required.issubset(payload) or payload.get("kind") not in {"source", "final", "abandon"}:
            raise WorkflowApiError("report 请求字段无效", code="invalid_request", status=400)
        logical_run_id = _uuid_field(payload, "logicalRunId")
        attempt_id = _uuid_field(payload, "attemptId")

        def run():
            return autoimport.report(logical_run_id, attempt_id, payload), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "自动导入结果回报失败")


@require_POST
def requeue(request):
    try:
        principal = _principal(request, REQUEUE_ROLES)
        payload = _body(request)
        if set(payload) != {"logicalRunId"}:
            raise WorkflowApiError("requeue 请求字段无效", code="invalid_request", status=400)
        logical_run_id = _uuid_field(payload, "logicalRunId")

        def run():
            return autoimport.requeue(logical_run_id), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "自动导入重新排队失败")


@require_GET
def trial_state(request):
    try:
        _principal(request, {"viewer", "analyst", "operator", "admin"})
        if request.GET:
            raise WorkflowApiError("此接口不接受查询参数", code="invalid_request", status=400)
        return _json(autoimport.get_trial_state(), revision=revision_value())
    except Exception as error:
        return _error(error, "读取试用规则状态失败")


@require_POST
def pause_trial_today(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        if set(payload) != {"ruleKey"}:
            raise WorkflowApiError("pause-trial-today 请求字段无效", code="invalid_request", status=400)
        rule_key = payload.get("ruleKey")
        if not isinstance(rule_key, str) or not rule_key.strip():
            raise WorkflowApiError("ruleKey 必须是字符串", code="invalid_request", status=400)

        def run():
            return autoimport.pause_trial_today(rule_key.strip()), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "暂停试用规则失败")


def _fallback_resume_trial_today(rule_key: str) -> dict[str, object]:
    if not isinstance(rule_key, str) or not autoimport.RULE_KEY_RE.fullmatch(rule_key):
        raise WorkflowApiError("ruleKey 无效", code="invalid_request", status=400)
    rules = autoimport.load_rules()
    rule = next((item for item in rules if item["ruleKey"] == rule_key), None)
    if rule is None:
        raise WorkflowApiError("自动导入规则不存在", code="not_found", status=404)
    if not rule.get("trial"):
        raise WorkflowApiError("仅试用中规则支持恢复今日试用", code="conflict", status=409)
    today = autoimport._local_today()
    today_key = today.isoformat()
    state_path = autoimport._trial_state_path()
    with autoimport._trial_state_lock(state_path):
        state = autoimport._read_trial_state_unlocked(state_path)
        dates_map = state["dates"]
        remaining = set((dates_map.get(today_key) or {}).get("trial_paused_rules") or [])
        remaining.discard(rule_key)
        dates_map[today_key] = {"trial_paused_rules": sorted(remaining)}
        keep_keys = sorted(dates_map.keys())[-autoimport.TRIAL_STATE_KEEP_DAYS:]
        autoimport._write_trial_state_atomic(state_path, {"dates": {k: dates_map[k] for k in keep_keys}})
    from .automation_models import AutomationLogicalRun

    with transaction.atomic():
        runs = AutomationLogicalRun.objects.select_for_update().filter(
            chain_key=rule["chain"],
            subject_key=rule["accountKey"],
            plan_date=today,
            trigger_source__in=autoimport.TASK_TRIGGERS,
        )
        for logical_run in runs:
            summary = dict(logical_run.plan_summary) if isinstance(logical_run.plan_summary, dict) else {}
            if summary.get("ruleKey") not in {None, rule_key} or not summary.get("trialPausedToday"):
                continue
            summary["trialPausedToday"] = False
            if logical_run.overall_status == "failed" and summary.get("lastErrorClass") == "TRIAL_PAUSED_TODAY":
                logical_run.overall_status = "pending_claim"
                summary["finalOutcome"] = None
                summary["lastErrorClass"] = ""
            logical_run.plan_summary = summary
            logical_run.save(update_fields=["overall_status", "plan_summary", "updated_at"])
    trial_keys = {r["ruleKey"] for r in rules if r.get("trial")}
    return {
        "ruleKey": rule_key,
        "planDate": today_key,
        "paused": False,
        "trialPausedRules": sorted(remaining & trial_keys),
    }


@require_POST
def resume_trial_today(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        if set(payload) != {"ruleKey"}:
            raise WorkflowApiError("resume-trial-today 请求字段无效", code="invalid_request", status=400)
        rule_key = payload.get("ruleKey")
        if not isinstance(rule_key, str) or not rule_key.strip():
            raise WorkflowApiError("ruleKey 必须是字符串", code="invalid_request", status=400)

        def run():
            fn = getattr(autoimport, "resume_trial_today", None)
            if callable(fn):
                return fn(rule_key.strip()), 200
            return _fallback_resume_trial_today(rule_key.strip()), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "恢复试用规则失败")


def _optional_iso_date(payload: dict[str, object], key: str = "date") -> date | None:
    if key not in payload or payload[key] is None:
        return None
    raw = payload[key]
    if not isinstance(raw, str) or len(raw.strip()) != 10:
        raise WorkflowApiError(f"{key} 必须是 YYYY-MM-DD 格式日期字符串", code="invalid_request", status=400)
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as error:
        raise WorkflowApiError(f"{key} 日期无效", code="invalid_request", status=400) from error


def _optional_bool(payload: dict[str, object], key: str, default: bool = False) -> bool:
    if key not in payload or payload[key] is None:
        return default
    raw = payload[key]
    if not isinstance(raw, bool):
        raise WorkflowApiError(f"{key} 必须是布尔值", code="invalid_request", status=400)
    return raw


@require_POST
def ops_checks_gap(request):
    try:
        principal = _principal(request, REQUEUE_ROLES)
        payload = _body(request)
        if set(payload) - {"date", "dryRun", "force", "commitDigest", "ackDigest", "counts"}:
            raise WorkflowApiError("ops-checks/gap 请求字段无效", code="invalid_request", status=400)
        check_date = _optional_iso_date(payload, "date")
        dry_run = _optional_bool(payload, "dryRun", False)
        force = _optional_bool(payload, "force", False)
        commit_digest = _optional_bool(payload, "commitDigest", False)
        ack_digest = payload.get("ackDigest")
        if ack_digest is not None and (not isinstance(ack_digest, str) or not ack_digest.strip() or len(ack_digest.strip()) > 64):
            raise WorkflowApiError("ackDigest 必须是非空指纹字符串", code="invalid_request", status=400)
        counts = payload.get("counts")
        if counts is not None and not isinstance(counts, dict):
            raise WorkflowApiError("counts 必须是对象", code="invalid_request", status=400)

        def run():
            if isinstance(ack_digest, str) and ack_digest.strip():
                res = autoimport_daily_gap.ack_daily_gap_digest(
                    check_date=check_date,
                    gap_digest=ack_digest.strip(),
                    counts=counts,
                )
                return json.loads(json.dumps(res, cls=DjangoJSONEncoder)), 200
            res = autoimport_daily_gap.run_daily_gap_reconcile(
                check_date=check_date,
                dry_run=dry_run,
                force=force,
                commit_digest=commit_digest,
            )
            return json.loads(json.dumps(res, cls=DjangoJSONEncoder)), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "每日自动导入对账失败")


@require_POST
def ops_checks_jackyun_links(request):
    try:
        principal = _principal(request, REQUEUE_ROLES)
        payload = _body(request)
        if set(payload) - {"date", "lookbackDays", "dryRun", "force", "commitDigest", "ackDigest", "issueCount"}:
            raise WorkflowApiError("ops-checks/jackyun-links 请求字段无效", code="invalid_request", status=400)
        check_date = _optional_iso_date(payload, "date")
        dry_run = _optional_bool(payload, "dryRun", False)
        force = _optional_bool(payload, "force", False)
        commit_digest = _optional_bool(payload, "commitDigest", False)
        ack_digest = payload.get("ackDigest")
        if ack_digest is not None and (not isinstance(ack_digest, str) or not ack_digest.strip() or len(ack_digest.strip()) > 64):
            raise WorkflowApiError("ackDigest 必须是非空指纹字符串", code="invalid_request", status=400)
        issue_count = payload.get("issueCount", 0)
        if issue_count is not None and (type(issue_count) is not int or issue_count < 0):
            raise WorkflowApiError("issueCount 必须是非负整数", code="invalid_request", status=400)
        lookback_days = 7
        if "lookbackDays" in payload and payload["lookbackDays"] is not None:
            raw_days = payload["lookbackDays"]
            if type(raw_days) is not int or not (1 <= raw_days <= 90):
                raise WorkflowApiError("lookbackDays 必须是 1 到 90 的整数", code="invalid_request", status=400)
            lookback_days = raw_days

        def run():
            if isinstance(ack_digest, str) and ack_digest.strip():
                res = autoimport_daily_gap.ack_jackyun_link_digest(
                    check_date=check_date,
                    digest_hash=ack_digest.strip(),
                    issue_count=int(issue_count or 0),
                )
                return json.loads(json.dumps(res, cls=DjangoJSONEncoder)), 200
            res = autoimport_daily_gap.run_jackyun_post_import_link_check(
                check_date=check_date,
                lookback_days=lookback_days,
                dry_run=dry_run,
                force=force,
                commit_digest=commit_digest,
            )
            return json.loads(json.dumps(res, cls=DjangoJSONEncoder)), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "吉客云跨表断链核查失败")


@require_POST
def reports_daily_sales(request):
    try:
        principal = _principal(request, REQUEUE_ROLES)
        payload = _body(request)
        if set(payload) - {"date", "dryRun", "force"}:
            raise WorkflowApiError("reports/daily-sales 请求字段无效", code="invalid_request", status=400)
        report_date = _optional_iso_date(payload, "date")
        dry_run = _optional_bool(payload, "dryRun", False)
        force = _optional_bool(payload, "force", False)

        def run():
            from . import daily_sales_report

            res = daily_sales_report.run_daily_sales_report(
                report_date=report_date,
                dry_run=dry_run,
                force=force,
            )
            out = dict(res)
            raw_png = out.pop("png", None)
            if isinstance(raw_png, (bytes, bytearray)) and raw_png:
                out["pngBase64"] = base64.b64encode(bytes(raw_png)).decode("ascii")
            return json.loads(json.dumps(out, cls=DjangoJSONEncoder)), 200

        return _replay_autoimport_write(request, principal, run)
    except Exception as error:
        return _error(error, "生成销售额日报失败")
