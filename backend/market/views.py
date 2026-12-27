from __future__ import annotations

import hashlib
import json
import logging
import re
from time import monotonic
from collections.abc import Callable
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.core.exceptions import ValidationError
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from sales.auth import Principal, PrincipalEnvelopeError, verify_principal

from .admin import execute_master_command, execute_master_query
from .annotations import execute_annotation_command, execute_annotation_query
from .consumers import execute_consumer_query, validate_consumer_request
from .errors import MarketApiError
from .images import execute_image_command, execute_image_query
from .import_service import import_market_payload
from .models import MarketWriteRequestReceipt, MarketMasterAuditLog
from .projection import execute_projection_command
from .overview_cache import cached_market_overview
from .query import daily_coverage, filter_options, item_trend, overview
from .revisions import assert_write_authority, revision_value
from .read_health import record as record_read_health


logger = logging.getLogger(__name__)


def _control_command(raw: object) -> dict[str, object]:
    keys = {"action", "jobId", "state", "expectedControlVersion", "operationId"}
    if not isinstance(raw, dict) or set(raw) != keys or raw.get("action") != "set_cloud_run_state":
        raise MarketApiError("恢复控制命令字段无效")
    if (not isinstance(raw["jobId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw["jobId"])
            or not isinstance(raw["state"], str) or raw["state"] not in {"running", "paused"}
            or not isinstance(raw["operationId"], str) or not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", raw["operationId"])
            or not isinstance(raw["expectedControlVersion"], str) or not re.fullmatch(r"[a-f0-9]{64}", raw["expectedControlVersion"])):
        raise MarketApiError("恢复控制命令身份或版本无效")
    return {key: raw[key] for key in ("action", "jobId", "state", "expectedControlVersion", "operationId")}


def _control_operation_query(request: HttpRequest, principal: Principal, payload: dict) -> JsonResponse:
    if set(payload) != {"contractVersion", "command"}:
        raise MarketApiError("控制回执查询字段无效")
    command = _control_command(payload["command"])
    request_id = "annotation-control-" + command["operationId"]
    expected_body = {"contractVersion": "market-command-v1", "domain": "annotations", "command": command}
    body_digest = hashlib.sha256(json.dumps(expected_body, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    result = {"outcome": "unknown", "operationId": command["operationId"], "requestId": request_id,
              "jobId": command["jobId"], "targetState": command["state"]}
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL transaction_read_only = on")
                cursor.execute("SET LOCAL statement_timeout = '3000ms'")
                cursor.execute("SET LOCAL lock_timeout = '1000ms'")
        assert_write_authority()
        receipt = MarketWriteRequestReceipt.objects.filter(request_id=request_id).first()
        if receipt is None:
            return _json(result, revision=revision_value())
        if receipt.actor_email != principal.email.strip().lower():
            raise PrincipalEnvelopeError("无权核实此控制请求", status=403, code="access_denied")
        if (receipt.body_sha256 != body_digest or receipt.query_sha256 != hashlib.sha256(b"").hexdigest()
                or receipt.method != "POST" or receipt.path != "/api/market/commands"):
            return _json(result, revision=revision_value())
        if receipt.status == "processing":
            return _json({**result, "outcome": "processing"}, revision=revision_value())
        response = receipt.response_payload
        if receipt.status != "completed" or not isinstance(response, dict) or receipt.completed_at is None:
            return _json(result, revision=revision_value())
        if response.get("controlOutcome") == "rejected" and 400 <= receipt.response_status < 500:
            return _json({**result, "outcome": "rejected", "code": response.get("code"), "error": response.get("error")}, revision=revision_value())
        value = response.get("result")
        if not (receipt.response_status == 200 and response.get("ok") is True and isinstance(value, dict)
                and value.get("operationId") == command["operationId"] and value.get("requestId") == request_id
                and value.get("jobId") == command["jobId"] and value.get("targetState") == command["state"]
                and value.get("beforeControlVersion") == command["expectedControlVersion"]
                and isinstance(value.get("afterControlVersion"), str) and re.fullmatch(r"[a-f0-9]{64}", value["afterControlVersion"])
                and isinstance(value.get("resumeAccepted"), bool) and isinstance(value.get("quarantinedExpiredClaims"), bool)
                and value.get("effectiveState") in {"running", "paused", "completed"}):
            return _json(result, revision=revision_value())
        try:
            audit = MarketMasterAuditLog.objects.filter(id=value.get("auditId"), entity_id=command["jobId"],
                entity_type="market_annotation_cloud_run", action="set_market_annotation_cloud_run_state",
                actor_email=principal.email.strip().lower()).first()
        except (ValueError, TypeError, ValidationError):
            audit = None
        if audit is None or any(audit.after_json.get(key) != value.get(key) for key in
                ("operationId", "requestId", "jobId", "targetState", "beforeControlVersion", "afterControlVersion", "effectiveState", "resumeAccepted")):
            return _json(result, revision=revision_value())
        safe_keys = ("operationId", "requestId", "jobId", "targetState", "beforeControlVersion", "afterControlVersion",
                     "effectiveState", "resumeAccepted", "quarantinedExpiredClaims", "auditId")
        return _json({**result, "outcome": "succeeded", "result": {**{key: value[key] for key in safe_keys},
                      "committedAt": receipt.completed_at.isoformat()}}, revision=revision_value())


@require_GET
def analysis_options(request: HttpRequest) -> JsonResponse:
    try:
        from .analysis_options import read_page, validate_request
        principal = _principal(request, {"admin"})
        query, cursor = validate_request(request.GET)
        result = read_page(principal, query, cursor)
        # Use the same canonical byte representation measured by the contract.
        response = JsonResponse(result, json_dumps_params={"ensure_ascii": False, "sort_keys": True, "separators": (",", ":")})
        response["Cache-Control"] = "no-store"
        response["X-Market-Data-Revision"] = result["revision"]
        return response
    except Exception as error:
        return _error(error, "市场来源选项读取失败")

ADMIN_ANNOTATION_ACTIONS = {
    "commit",
    "commit_selected",
    "rebuild_stale_selected",
    "activate_prompt",
    "rollback_prompt",
    "delete_prompt",
    "delete_job",
    "create_agent",
    "revoke_agent",
    "mark_gold",
    "save_validation_samples",
    "remove_validation_sample",
    "set_auto_classification",
    "hide_duplicate_reviews",
    "restore_hidden_reviews",
    "set_auto_annotation",
}


def _json(
    payload: object,
    status: int = 200,
    *,
    revision: str | None = None,
    replayed: bool = False,
) -> JsonResponse:
    response = JsonResponse(
        payload,
        status=status,
        safe=not isinstance(payload, list),
        json_dumps_params={"ensure_ascii": False},
    )
    response["Cache-Control"] = "no-store"
    if revision is not None and 200 <= status < 300:
        response["X-Market-Data-Revision"] = revision
    if replayed:
        response["X-Teruisi-Write-Replay"] = "1"
    return response


def _error(error: Exception, fallback: str, *, import_shape: bool = False) -> JsonResponse:
    if isinstance(error, PrincipalEnvelopeError):
        return _json({"error": str(error), "code": error.code}, error.status)
    if isinstance(error, MarketApiError):
        if import_shape:
            return _json(
                {
                    "ok": False,
                    "status": "rejected",
                    "message": str(error),
                    "code": error.code,
                    **error.payload,
                },
                error.status,
            )
        return _json({"error": str(error), "code": error.code, **error.payload}, error.status)
    logger.exception("Unhandled market API error")
    if import_shape:
        return _json(
            {
                "ok": False,
                "status": "rejected",
                "message": fallback,
                "code": "internal_error",
            },
            500,
        )
    return _json({"error": fallback, "code": "internal_error"}, 500)


def _body(request: HttpRequest) -> dict[str, object]:
    content_type = request.headers.get("Content-Type", "")
    if not content_type.lower().startswith("application/json"):
        raise MarketApiError("Django 市场服务只接受 JSON 规范化契约", status=415)

    def strict_object(pairs):
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise MarketApiError("请求 JSON 包含重复字段")
            result[key] = value
        return result

    try:
        payload = json.loads(request.body.decode("utf-8"), object_pairs_hook=strict_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MarketApiError("请求内容不是有效 UTF-8 JSON") from error
    if not isinstance(payload, dict):
        raise MarketApiError("请求内容必须是 JSON 对象")
    return payload


def _principal(request: HttpRequest, roles: set[str] | None = None) -> Principal:
    principal = verify_principal(request)
    if roles is not None and principal.role not in roles:
        raise PrincipalEnvelopeError("当前角色无权访问", status=403, code="access_denied")
    if principal.scope is not None:
        raise PrincipalEnvelopeError(
            "市场分析只支持无数据范围限制的账号",
            status=403,
            code="access_denied",
        )
    return principal


def _consistent_read(loader: Callable[[], dict[str, object]]) -> tuple[dict[str, object], str]:
    for _attempt in range(2):
        before = revision_value()
        payload = loader()
        after = revision_value()
        if before == after:
            return payload, after
    raise MarketApiError(
        "市场数据版本持续变化，请稍后重试",
        code="service_unavailable",
        status=503,
    )


def _progress_light_read(loader: Callable[[], dict[str, object]]) -> tuple[dict[str, object], str]:
    """Read this small projection and its revision from one bounded snapshot."""
    if connection.in_atomic_block or not connection.get_autocommit():
        # Never change isolation/read-only settings of a caller's transaction.
        raise MarketApiError("轻进度读取需要独立事务", code="service_unavailable", status=503)
    started = monotonic()
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SELECT name, setting::bigint FROM pg_settings WHERE name IN "
                    "('statement_timeout', 'lock_timeout', 'idle_in_transaction_session_timeout')")
                existing = dict(cursor.fetchall())
                for name, maximum in (("statement_timeout", 3000), ("lock_timeout", 1000),
                        ("idle_in_transaction_session_timeout", 5000)):
                    bounded = min(existing[name] or maximum, maximum)
                    cursor.execute("SELECT set_config(%s, %s, true)", [name, str(bounded)])
        revision = revision_value()
        payload = loader()
        if monotonic() - started > 5:
            raise MarketApiError("轻进度读取超时，请稍后重试", code="query_timeout", status=503)
        return payload, revision


def _lock_request_id(request_id: str) -> None:
    if connection.vendor != "postgresql":
        return
    digest = hashlib.sha256(f"market-write-receipt\n{request_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _replay_fenced_write(
    request: HttpRequest,
    principal: Principal,
    callback: Callable[[], tuple[dict[str, object], int]],
    *,
    atomic_completion: bool = False,
    control: dict[str, object] | None = None,
) -> JsonResponse:
    started = monotonic()
    request_id = request.headers.get("X-Teruisi-Request-Id", "").strip()
    body_digest = request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower()
    query_digest = hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest()
    if control:
        logger.info("Market control phase=received request=%s", request_id)

    def same_binding(receipt: MarketWriteRequestReceipt) -> bool:
        return (
            receipt.body_sha256 == body_digest
            and receipt.query_sha256 == query_digest
            and receipt.method == request.method
            and receipt.path == request.path
            and receipt.actor_email == principal.email.strip().lower()
        )

    with transaction.atomic():
        _lock_request_id(request_id)
        receipt = MarketWriteRequestReceipt.objects.select_for_update().filter(
            request_id=request_id
        ).first()
        if receipt:
            if not same_binding(receipt):
                raise MarketApiError(
                    "内部请求标识已绑定其他市场写入",
                    code="version_conflict",
                    status=409,
                )
            if receipt.status == "completed":
                return _json(
                    receipt.response_payload,
                    receipt.response_status,
                    revision=revision_value(),
                    replayed=True,
                )
            if receipt.created_at > timezone.now() - timedelta(minutes=5):
                raise MarketApiError("相同市场请求仍在处理中", code="conflict", status=409)
            receipt.delete()
        MarketWriteRequestReceipt.objects.create(
            request_id=request_id,
            body_sha256=body_digest,
            query_sha256=query_digest,
            method=request.method,
            path=request.path,
            actor_email=principal.email.strip().lower(),
        )
    if control:
        logger.info("Market control phase=receipt_created request=%s elapsed_ms=%.3f", request_id, (monotonic() - started) * 1000)

    try:
        if atomic_completion:
            with transaction.atomic():
                _lock_request_id(request_id)
                receipt = MarketWriteRequestReceipt.objects.select_for_update().filter(
                    request_id=request_id
                ).first()
                if receipt is None or not same_binding(receipt) or receipt.status != "processing":
                    raise MarketApiError(
                        "市场写入请求回执所有权已失效",
                        code="version_conflict",
                        status=409,
                    )
                payload, status = callback()
                receipt.status = "completed"
                receipt.response_status = status
                receipt.response_payload = payload
                receipt.completed_at = timezone.now()
                if control and isinstance(payload.get("result"), dict):
                    payload["result"]["committedAt"] = receipt.completed_at.isoformat()
                    receipt.response_payload = payload
                receipt.save()
                response = _json(payload, status, revision=revision_value())
            if control:
                logger.info("Market control phase=committed request=%s elapsed_ms=%.3f", request_id, (monotonic() - started) * 1000)
            return response
        payload, status = callback()
    except Exception as error:
        with transaction.atomic():
            _lock_request_id(request_id)
            receipts = MarketWriteRequestReceipt.objects.filter(request_id=request_id, status="processing")
            if control and isinstance(error, MarketApiError) and 400 <= error.status < 500:
                # The callback transaction has rolled back. Persist only a known
                # business rejection, never a transport/commit failure.
                receipts.update(status="completed", response_status=error.status, completed_at=timezone.now(),
                    response_payload={"error": str(error), "code": error.code, "controlOutcome": "rejected"})
            else:
                receipts.delete()
        raise

    with transaction.atomic():
        _lock_request_id(request_id)
        receipt = MarketWriteRequestReceipt.objects.select_for_update().filter(
            request_id=request_id
        ).first()
        if receipt is None or not same_binding(receipt) or receipt.status != "processing":
            raise MarketApiError(
                "市场写入请求回执所有权已失效",
                code="version_conflict",
                status=409,
            )
        receipt.status = "completed"
        receipt.response_status = status
        receipt.response_payload = payload
        receipt.completed_at = timezone.now()
        receipt.save()
        return _json(payload, status, revision=revision_value())


def _execute_query(principal: Principal, payload: dict[str, object]) -> dict[str, object]:
    operation = payload.get("operation")
    if operation == "filter_options" and set(payload) == {"operation"}:
        return {"filters": filter_options()}
    if operation == "overview":
        return cached_market_overview(principal, payload, lambda: overview(principal, payload))
    if operation == "trend":
        return item_trend(payload)
    if operation == "daily_coverage":
        return daily_coverage(payload)
    if operation == "master":
        return execute_master_query(payload)
    if operation == "annotations":
        return execute_annotation_query(payload, principal)
    if operation in {"image_cache_job", "image_metadata", "image_repair_candidates", "image_fill_candidates"}:
        return execute_image_query(payload)
    raise MarketApiError("市场查询操作无效")


@require_POST
def queries(request: HttpRequest) -> JsonResponse:
    started = monotonic()
    operation = None
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        payload = _body(request)
        operation = "ranking" if payload.get("operation") == "overview" and payload.get("view") == "ranking" else payload.get("operation")
        reader = _progress_light_read if payload.get("operation") == "annotations" and payload.get("view") == "progress_light" else _consistent_read
        result, revision = reader(lambda: _execute_query(principal, payload))
        record_read_health(operation, started)
        return _json(result, revision=revision)
    except Exception as error:
        cause = error.__cause__
        if getattr(cause, "sqlstate", None) == "57014":
            record_read_health(operation, started, "query_timeout")
            label = "筛选统计" if operation == "filter_options" else "商品榜单" if operation == "ranking" else "市场查询"
            logger.warning("Market read timed out: operation=%s", operation if operation in {"ranking", "filter_options"} else "other")
            return _json({"error": f"{label}超时，请稍后重新加载；服务仍在运行。", "code": "query_timeout"}, 503)
        if not isinstance(error, (PrincipalEnvelopeError, MarketApiError)) or getattr(error, "status", 0) >= 500:
            record_read_health(operation, started, "read_failed")
        return _error(error, "市场分析数据读取失败")


@require_POST
def consumers(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        payload = validate_consumer_request(_body(request))
        result, revision = _consistent_read(
            lambda: execute_consumer_query(principal, payload)
        )
        return _json(result, revision=revision)
    except Exception as error:
        return _error(error, "市场消费查询失败")


@require_POST
def commands(request: HttpRequest) -> JsonResponse:
    try:
        preliminary = _principal(request, {"operator", "admin"})
        payload = _body(request)
        if payload.get("contractVersion") == "market-annotation-control-query-v1":
            return _control_operation_query(request, preliminary, payload)
        if set(payload) != {"contractVersion", "domain", "command"}:
            raise MarketApiError("市场写命令字段集合无效")
        if payload["contractVersion"] != "market-command-v1":
            raise MarketApiError("市场写命令契约版本不受支持")
        domain = payload["domain"]
        command = payload["command"]
        if domain not in {"master", "annotations", "images", "projection"} or not isinstance(command, dict):
            raise MarketApiError("市场写命令领域无效")
        action = command.get("action")
        control = _control_command(command) if action == "set_cloud_run_state" and "operationId" in command else None
        if control and request.headers.get("X-Teruisi-Request-Id") != "annotation-control-" + control["operationId"]:
            raise MarketApiError("控制请求标识绑定无效")
        admin_required = domain in {"master", "images", "projection"} or action in ADMIN_ANNOTATION_ACTIONS
        principal = preliminary if not admin_required else _principal(request, {"admin"})

        def execute() -> tuple[dict[str, object], int]:
            with transaction.atomic():
                assert_write_authority()
                if domain == "master":
                    result = execute_master_command(command, principal)
                elif domain == "annotations":
                    result = execute_annotation_command(command, principal)
                elif domain == "images":
                    result = execute_image_command(command, principal)
                else:
                    result = execute_projection_command(command, principal)
            return {"ok": True, "result": result}, 200

        return _replay_fenced_write(
            request,
            principal,
            execute,
            atomic_completion=True,
            control=control,
        )
    except Exception as error:
        return _error(error, "市场写命令执行失败")


@require_POST
def imports(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            result = import_market_payload(payload, principal.email.lower())
            return result, 201 if result.get("status") == "imported" else 200

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "市场数据导入失败", import_shape=True)


def _parse_group_id(raw: object) -> int:
    if isinstance(raw, bool):
        raise MarketApiError("对标组 ID 无效")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        raise MarketApiError("对标组 ID 必须是正整数")
    if val <= 0:
        raise MarketApiError("对标组 ID 必须是正整数")
    return val


@require_http_methods(["GET", "POST", "PATCH", "DELETE"])
def benchmark_groups(request: HttpRequest) -> JsonResponse:
    from .benchmarks import (
        create_benchmark_group,
        delete_benchmark_group,
        export_benchmark_group_xlsx,
        get_benchmark_group,
        list_benchmark_candidates,
        list_benchmark_groups,
        run_benchmark_anomaly_sentinel,
        update_benchmark_group,
    )

    try:
        if request.method == "GET":
            if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "market_writer":
                raise MarketApiError("写入服务不处理对标组读取", code="method_not_allowed", status=405)
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            action = (request.GET.get("action") or "").strip()
            raw_group_id = (request.GET.get("groupId") or "").strip()
            export_kind = (request.GET.get("export") or "").strip().lower()
            as_of_date = (request.GET.get("asOfDate") or "").strip() or None
            if action == "sentinel":
                payload, revision = _consistent_read(lambda: run_benchmark_anomaly_sentinel(as_of_date=as_of_date))
                return _json(payload, revision=revision)
            if action == "candidates":
                raw_skus = [sku.strip() for sku in (request.GET.get("skus") or "").split(",") if sku.strip()]
                payload, revision = _consistent_read(lambda: list_benchmark_candidates(
                    category=(request.GET.get("category") or "").strip(),
                    scope=(request.GET.get("scope") or "").strip() or "pop",
                    ranking_dimension=(request.GET.get("rankingDimension") or "").strip() or "SKU",
                    skus=raw_skus or None,
                ))
                return _json(payload, revision=revision)
            if raw_group_id:
                group_id = _parse_group_id(raw_group_id)
                if export_kind == "xlsx":
                    payload, revision = _consistent_read(
                        lambda: export_benchmark_group_xlsx(group_id, as_of_date=as_of_date)
                    )
                    return _json(payload, revision=revision)
                payload, revision = _consistent_read(
                    lambda: get_benchmark_group(group_id, as_of_date=as_of_date)
                )
                return _json(payload, revision=revision)
            category = (request.GET.get("category") or "").strip()
            scope = (request.GET.get("scope") or "").strip()
            payload, revision = _consistent_read(
                lambda: list_benchmark_groups(category=category, scope=scope, as_of_date=as_of_date)
            )
            return _json(payload, revision=revision)

        if request.method == "POST" and (request.GET.get("export") or "").strip().lower() == "xlsx":
            if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "market_writer":
                raise MarketApiError("写入服务不处理对标组只读导出", code="method_not_allowed", status=405)
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            group_id = _parse_group_id((request.GET.get("groupId") or "").strip())
            as_of_date = (request.GET.get("asOfDate") or "").strip() or None
            body = _body(request) if request.body else {}
            if set(body) - {"imagesBySku"}:
                raise MarketApiError("对标组嵌图导出包含未知字段")
            raw_map = body.get("imagesBySku") or {}
            if not isinstance(raw_map, dict) or len(raw_map) > 50:
                raise MarketApiError("imagesBySku 必须是最多 50 项的对象")
            import base64

            decoded_map: dict[str, bytes] = {}
            for raw_sku, raw_b64 in raw_map.items():
                if not isinstance(raw_sku, str) or not raw_sku.strip() or len(raw_sku) > 128:
                    continue
                if not isinstance(raw_b64, str) or not raw_b64 or len(raw_b64) > 8 * 1024 * 1024:
                    continue
                try:
                    img_bytes = base64.b64decode(raw_b64, validate=True)
                except Exception as err:
                    raise MarketApiError("imagesBySku 包含无效 Base64 图片数据") from err
                if len(img_bytes) <= 6 * 1024 * 1024:
                    decoded_map[raw_sku.strip()] = img_bytes
            payload, revision = _consistent_read(
                lambda: export_benchmark_group_xlsx(
                    group_id,
                    image_loader=lambda m: decoded_map.get(str(m.get("skuCode") or "")),
                    as_of_date=as_of_date,
                )
            )
            return _json(payload, revision=revision)

        if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "market_reader":
            raise MarketApiError("只读服务不处理对标组写入", code="method_not_allowed", status=405)
        principal = _principal(request, {"operator", "admin"})
        if request.method == "DELETE":
            raw_id = request.GET.get("groupId")
            if raw_id is None and request.body:
                body = _body(request)
                raw_id = body.get("id") or body.get("groupId")
            group_id = _parse_group_id(raw_id)

            def execute_delete() -> tuple[dict[str, object], int]:
                assert_write_authority()
                return delete_benchmark_group(group_id, principal.email.lower(), principal.role), 200

            return _replay_fenced_write(request, principal, execute_delete, atomic_completion=True)

        payload = _body(request)
        if request.method == "POST":
            def execute_create() -> tuple[dict[str, object], int]:
                assert_write_authority()
                return create_benchmark_group(payload, principal.email.lower(), principal.role), 201

            return _replay_fenced_write(request, principal, execute_create, atomic_completion=True)

        def execute_update() -> tuple[dict[str, object], int]:
            assert_write_authority()
            return update_benchmark_group(payload, principal.email.lower(), principal.role), 200

        return _replay_fenced_write(request, principal, execute_update, atomic_completion=True)
    except Exception as error:
        return _error(error, "市场对标组请求失败")


@require_GET
def monthly_coverage(request: HttpRequest) -> JsonResponse:
    from .benchmarks import monthly_coverage as read_monthly_coverage

    try:
        if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "market_writer":
            raise MarketApiError("写入服务不处理市场月覆盖读取", code="method_not_allowed", status=405)
        _principal(request, {"viewer", "analyst", "operator", "admin"})
        payload, revision = _consistent_read(
            lambda: read_monthly_coverage(
                category=request.GET.get("category") or "",
                scope=request.GET.get("scope") or "",
                ranking_dimension=request.GET.get("rankingDimension") or "",
                price_band_filter=request.GET.get("priceBandFilter") or "全部",
                start_date=request.GET.get("startDate") or "",
                end_date=request.GET.get("endDate") or "",
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取市场月覆盖失败")
