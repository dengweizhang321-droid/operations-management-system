"""单店异常跟进接口。

``check`` / ``settle`` 只供定时任务做内部签名调用（Worker 不设路由）；页面读取走 reader，忽略、
恢复跟进和有用标记走 writer。写接口沿用防重复回执。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from django.db import transaction
from django.views.decorators.http import require_GET, require_POST

from . import shop_followup_config, shop_followup_reads, shop_followup_service as service
from .errors import WorkflowApiError
from .revisions import bump_revision, revision_value
from .views import _body, _error, _json, _principal
from .write_requests import claim_write_request, complete_write_request, fail_write_request

READ_ROLES = {"viewer", "analyst", "operator", "admin"}
WRITE_ROLES = {"operator", "admin"}
RUN_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,90}")


def _invalid(message: str) -> WorkflowApiError:
    return WorkflowApiError(message, code="invalid_request", status=400)


def _fields(payload: dict, names: set[str]) -> dict:
    if set(payload) != names:
        raise _invalid("请求字段无效")
    return payload


def _replayed_write(request, principal, prepare, apply, fallback: str):
    """``prepare`` runs outside any transaction (signed reads); ``apply`` writes inside one."""
    claim = claim_write_request(
        request_id=request.headers.get("X-Teruisi-Request-Id", "").strip(),
        actor_email=principal.email.strip().lower(), method=request.method, path=request.path,
        body_sha256=request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower(),
        query_sha256=hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest(),
        authority_scope="operations",
    )
    if claim.replay_payload is not None and claim.replay_status is not None:
        return _json(claim.replay_payload, claim.replay_status, revision=revision_value(), replayed=True)
    try:
        prepared = prepare()
        with transaction.atomic():
            payload = apply(prepared)
            bump_revision({"action": "shop-followup", "request": claim.request_id})
            complete_write_request(claim, response_status=200, response_payload=payload)
        return _json(payload, revision=revision_value())
    except Exception:
        fail_write_request(claim)
        raise


def _config_error(error) -> object:
    return _json({"error": str(error), "code": "config_invalid"}, 503)


def _write(request, names: set[str], handler, fallback: str):
    try:
        principal = _principal(request, WRITE_ROLES)
        payload = _fields(_body(request), names)
        prepare, apply = handler(payload, principal)
        return _replayed_write(request, principal, prepare, apply, fallback)
    except shop_followup_config.FollowupConfigError as error:
        return _config_error(error)
    except Exception as error:
        return _error(error, fallback)


@require_POST
def check(request):
    def handler(payload, principal):
        run_id, deliveries = payload["runId"], payload["deliveries"]
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise _invalid("runId 无效")
        try:
            scheduled = datetime.fromisoformat(payload["scheduledAt"])
        except (TypeError, ValueError) as error:
            raise _invalid("scheduledAt 无效") from error
        if not scheduled.tzinfo:
            raise _invalid("scheduledAt 缺时区")
        if not isinstance(deliveries, list) or len(deliveries) > 200 or not all(
                isinstance(item, dict) and set(item) == {"runId", "status"} for item in deliveries):
            raise _invalid("deliveries 无效")

        def prepare():
            config = shop_followup_config.load()
            as_of = scheduled.astimezone(service.SHANGHAI).date() - timedelta(days=1)
            return shop_followup_reads.read_all(config["shops"], as_of, config["rules"]["topOrderCount"], principal)

        return prepare, lambda sources: service.check(run_id, scheduled, deliveries, sources)

    return _write(request, {"runId", "scheduledAt", "deliveries"}, handler, "单店异常跟进检查失败")


@require_POST
def settle(request):
    def handler(payload, _principal_):
        if payload["outcome"] != "sent" or not isinstance(payload["runId"], str) or not RUN_ID_RE.fullmatch(payload["runId"]):
            raise _invalid("请求字段无效")
        summary = payload["summary"]
        if summary is not None and not (
                isinstance(summary, dict) and set(summary) == {"issueId", "text"}
                and isinstance(summary["issueId"], str) and isinstance(summary["text"], str)
                and 0 < len(summary["text"]) <= 400):
            raise _invalid("summary 无效")
        return (lambda: None), lambda _none: service.settle(payload["runId"], summary)

    return _write(request, {"runId", "outcome", "summary"}, handler, "单店异常跟进回执失败")


@require_GET
def overview(request):
    try:
        _principal(request, READ_ROLES)
        if set(request.GET) - {"storeKey", "view", "page", "pageSize"}:
            raise _invalid("查询条件无效")
        view = request.GET.get("view", "open")
        try:
            page, size = int(request.GET.get("page", "1")), int(request.GET.get("pageSize", "20"))
        except ValueError as error:
            raise _invalid("分页参数无效") from error
        if view not in ("open", "closed") or not 1 <= page <= 1000 or not 1 <= size <= 50:
            raise _invalid("查询条件无效")
        return _json(service.overview(request.GET.get("storeKey", "")[:64], view, page, size),
                     revision=revision_value())
    except shop_followup_config.FollowupConfigError as error:
        return _config_error(error)
    except Exception as error:
        return _error(error, "单店异常跟进读取失败")


@require_POST
def ignore(request, issue_id):
    return _write(request, {"version", "reason"}, lambda payload, actor: (
        lambda: None, lambda _none: service.ignore(issue_id, payload["version"], payload["reason"], actor.email)),
        "忽略失败")


@require_POST
def resume(request, issue_id):
    return _write(request, {"version"}, lambda payload, actor: (
        lambda: None, lambda _none: service.resume(issue_id, payload["version"], actor.email)), "恢复跟进失败")


@require_POST
def feedback(request, issue_id):
    return _write(request, {"version", "value"}, lambda payload, actor: (
        lambda: None, lambda _none: service.feedback(
            issue_id, payload["version"], payload["value"], actor.display_name or actor.email)),
        "反馈保存失败")
