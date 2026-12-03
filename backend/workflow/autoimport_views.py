"""HTTP views for the jd-logistics task-queue pilot (方案 B, 2026-12-03).

Thin adapters only, matching backend/workflow/automation_run_views.py's own
convention: parse/validate the request, call autoimport.py, return JSON
through the existing `_json`/`_error`/`_principal`/`_body` helpers and the
existing idempotent write-request receipt machinery
(claim_write_request/complete_write_request/fail_write_request). Role
requirement is operator-or-above for claim/heartbeat/report, admin-only for
requeue (方案.md §7 "接口").
"""

from __future__ import annotations

import hashlib

from django.db import transaction
from django.views.decorators.http import require_POST

from . import autoimport
from .errors import WorkflowApiError
from .revisions import revision_value
from .views import _body, _error, _json, _principal
from .write_requests import claim_write_request, complete_write_request, fail_write_request

WRITE_ROLES = {"operator", "admin"}
REQUEUE_ROLES = {"admin"}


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
    except Exception:
        fail_write_request(claim)
        raise


@require_POST
def claim(request):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _body(request)
        if set(payload) != {"workerId"}:
            raise WorkflowApiError("claim 请求字段无效", code="invalid_request", status=400)
        worker_id = payload.get("workerId")
        if not isinstance(worker_id, str):
            raise WorkflowApiError("workerId 必须是字符串", code="invalid_request", status=400)

        def run():
            task = autoimport.tick_and_claim(worker_id)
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
