from __future__ import annotations

from sales.import_record_query import list_records, records_requested

import hashlib
import json
import logging
import re
from collections.abc import Callable

from datetime import date
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from sales.auth import Principal, PrincipalEnvelopeError, verify_principal

from .cost_history import (
    get_effective_cost,
    get_effective_costs_bulk,
    list_cost_history,
    serialize_cost_version,
    upsert_cost_version,
)
from .errors import ErpReferenceApiError
from .import_service import get_import_batch, import_payload, list_import_batches
from .query import execute_consumer_query, validate_consumer_request
from .revisions import revision_value
from .uploads import (
    CHUNK_SIZE_BYTES, MAX_FILE_SIZE_BYTES, execute_upload_action, read_chunk, receive_chunk,
)
from .write_requests import (
    claim_write_request,
    complete_write_request,
    fail_write_request,
    lock_active_authority,
)


logger = logging.getLogger(__name__)
JSON_CONTENT_TYPE_RE = re.compile(
    r"^(?:application/json|application/[a-z0-9.+-]+\+json)(?:\s*;|$)", re.I
)


def _json(payload: object, status: int = 200, *, revision: str | None = None, replayed: bool = False) -> JsonResponse:
    response = JsonResponse(
        payload, status=status, safe=not isinstance(payload, list),
        json_dumps_params={"ensure_ascii": False},
    )
    response["Cache-Control"] = "no-store"
    if revision is not None and 200 <= status < 300:
        response["X-Erp-Reference-Data-Revision"] = revision
    if replayed:
        response["X-Teruisi-Write-Replay"] = "1"
    return response


def _error(error: Exception, fallback: str, *, import_shape: bool = False) -> JsonResponse:
    if isinstance(error, PrincipalEnvelopeError):
        payload: dict[str, object] = {"error": str(error), "code": error.code}
        if import_shape:
            payload.update({"ok": False, "status": "rejected", "message": str(error)})
        return _json(payload, error.status)
    if isinstance(error, ErpReferenceApiError):
        payload = {"error": str(error), "code": error.code}
        if import_shape:
            payload.update({"ok": False, "status": "rejected", "message": str(error)})
        return _json(payload, error.status)
    logger.exception("Unhandled ERP reference API error")
    payload = {"error": fallback, "code": "internal_error"}
    if import_shape:
        payload.update({"ok": False, "status": "rejected", "message": fallback})
    return _json(payload, 500)


def _principal(request: HttpRequest, roles: set[str]) -> Principal:
    principal = verify_principal(request)
    if principal.role not in roles:
        raise PrincipalEnvelopeError("当前角色无权访问", status=403, code="insufficient_role")
    if principal.scope is not None:
        raise PrincipalEnvelopeError("ERP 主数据仅支持未受限数据范围账号", status=403, code="access_denied")
    return principal


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ErpReferenceApiError("请求 JSON 包含重复字段")
        result[key] = value
    return result


def _body(request: HttpRequest) -> dict[str, object]:
    if not JSON_CONTENT_TYPE_RE.match(request.headers.get("Content-Type", "")):
        raise ErpReferenceApiError("Django ERP 接口只接受 application/json", status=415)
    try:
        payload = json.loads(
            request.body.decode("utf-8"), object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                ErpReferenceApiError("请求 JSON 包含非有限数字")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ErpReferenceApiError("请求内容不是有效 JSON") from error
    if not isinstance(payload, dict):
        raise ErpReferenceApiError("请求内容必须是 JSON 对象")
    return payload


def _consistent_read(loader: Callable[[], dict[str, object]]) -> tuple[dict[str, object], str]:
    for _attempt in range(2):
        before = revision_value()
        payload = loader()
        after = revision_value()
        if before == after:
            return payload, after
    raise ErpReferenceApiError(
        "ERP 主数据版本持续变化，请稍后重试", code="service_unavailable", status=503
    )


def _replay_write(
    request: HttpRequest, principal: Principal,
    callback: Callable[[], tuple[dict[str, object], int]],
) -> JsonResponse:
    claim = claim_write_request(
        request_id=request.headers.get("X-Teruisi-Request-Id", "").strip(),
        actor_email=principal.email.strip().lower(), method=request.method, path=request.path,
        body_sha256=request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower(),
        query_sha256=hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest(),
    )
    if claim.replay_payload is not None and claim.replay_status is not None:
        return _json(
            claim.replay_payload, claim.replay_status, revision=revision_value(), replayed=True
        )
    try:
        payload, status = callback()
        complete_write_request(claim, response_status=status, response_payload=payload)
        return _json(payload, status, revision=revision_value())
    except Exception:
        fail_write_request(claim)
        raise


def _one(request: HttpRequest, key: str) -> str | None:
    values = request.GET.getlist(key)
    if len(values) > 1:
        raise ErpReferenceApiError(f"{key} 参数不能重复")
    return values[0] if values else None


def _positive(value: str | None, fallback: int, label: str, maximum: int) -> int:
    if value is None:
        return fallback
    if not re.fullmatch(r"[1-9]\d*", value) or int(value) > maximum:
        raise ErpReferenceApiError(f"{label} 参数无效")
    return int(value)


@require_http_methods(["GET"])
def import_recovery(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        from .recovery import read_recovery
        payload, revision = _consistent_read(lambda: read_recovery(request.GET, principal.email.strip().lower()))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "ERP 导入恢复状态无法确认")


@require_http_methods(["GET", "POST"])
def imports(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            if records_requested(request.GET):
                payload, revision = _consistent_read(lambda: list_records("erp", request.GET, ErpReferenceApiError))
                return _json(payload, revision=revision)
            if any(key not in {"source", "batchId", "page", "pageSize", "limit"} for key in request.GET):
                raise ErpReferenceApiError("导入批次包含未知查询参数")
            source = _one(request, "source")
            if source not in {None, "products", "combos"}:
                raise ErpReferenceApiError("source 必须为 products 或 combos")
            batch_id = _one(request, "batchId")
            if batch_id and not source:
                raise ErpReferenceApiError("按精确批次查询时必须提供 source")
            page = _positive(_one(request, "page"), 1, "page", 10_000)
            page_size_value = _one(request, "pageSize")
            limit_value = _one(request, "limit")
            if page_size_value is not None and limit_value is not None:
                raise ErpReferenceApiError("pageSize 与 limit 不能同时提供")
            page_size = _positive(page_size_value or limit_value, 50, "pageSize", 100)
            if batch_id:
                exact = get_import_batch(str(source), batch_id)
                payload = {
                    "items": [exact] if exact else [],
                    "pagination": {"page": 1, "pageSize": 1, "total": 1 if exact else 0,
                                   "returned": 1 if exact else 0, "truncated": False},
                }
                return _json(payload, revision=revision_value())
            payload, revision = _consistent_read(lambda: list_import_batches(source, page, page_size))
            return _json(payload, revision=revision)
        principal = _principal(request, {"admin"})
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            result = import_payload(payload, principal.email.strip().lower())
            return result, 201 if result.get("status") == "imported" else 200 if result.get("ok") else 422

        return _replay_write(request, principal, execute)
    except Exception as error:
        return _error(error, "ERP 主数据导入失败", import_shape=request.method == "POST")


@require_POST
def consumer_query(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        consumer_request = validate_consumer_request(_body(request))
        payload, revision = _consistent_read(
            lambda: {"operation": consumer_request["operation"],
                     "data": execute_consumer_query(principal, consumer_request)}
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取 ERP 主数据消费投影失败")


@require_POST
def uploads(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            result = execute_upload_action(payload, principal.email.strip().lower())
            result.setdefault("limits", {"chunkSizeBytes": CHUNK_SIZE_BYTES, "maxFileSizeBytes": MAX_FILE_SIZE_BYTES})
            return {"ok": True, "status": "ready", **result}, 200

        return _replay_write(request, principal, execute)
    except Exception as error:
        return _error(error, "ERP 分片上传处理失败", import_shape=True)


@require_http_methods(["GET", "PUT"])
def upload_chunk(request: HttpRequest) -> HttpResponse:
    try:
        principal = _principal(request, {"admin"})
        upload_id = request.headers.get("X-Upload-Id", "").strip()
        index_text = request.headers.get("X-Chunk-Index", "").strip()
        if not re.fullmatch(r"0|[1-9]\d*", index_text):
            raise ErpReferenceApiError("分片序号无效")
        index = int(index_text)
        if request.method == "GET":
            payload, digest = read_chunk(
                upload_id, index, request.headers.get("X-Upload-Owner-Token", ""),
                principal.email.strip().lower(),
            )
            response = HttpResponse(payload, content_type="application/octet-stream")
            response["Cache-Control"] = "no-store"
            response["X-Chunk-SHA256"] = digest
            return response

        def execute() -> tuple[dict[str, object], int]:
            result = receive_chunk(upload_id, index, bytes(request.body), principal.email.strip().lower())
            return {"ok": True, "status": "uploading", **result}, 200

        return _replay_write(request, principal, execute)
    except Exception as error:
        return _error(error, "ERP 分片上传失败", import_shape=request.method == "PUT")


@require_http_methods(["GET", "POST"])
def cost_history_lookup(request: HttpRequest) -> JsonResponse:
    try:
        if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "erp_reference_writer":
            raise ErpReferenceApiError("写入服务不处理历史成本只读查询", code="method_not_allowed", status=405)
        _principal(request, {"viewer", "analyst", "operator", "admin"})
        today_str = timezone.now().astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()

        if request.method == "GET":
            if any(
                key not in {"productCode", "productCodes", "targetDate", "includeHistory"}
                for key in request.GET
            ):
                raise ErpReferenceApiError("历史成本查询包含未知参数")
            single_code = _one(request, "productCode")
            multi_codes_raw = _one(request, "productCodes")
            target_date_str = _one(request, "targetDate") or today_str
            inc_hist_raw = _one(request, "includeHistory")
            if inc_hist_raw not in {None, "true", "false", "0", "1"}:
                raise ErpReferenceApiError("includeHistory 参数无效")
            include_history = inc_hist_raw in {"true", "1"}
            codes: list[str] = []
            if single_code and single_code.strip():
                codes.append(single_code.strip())
            if multi_codes_raw:
                codes.extend(c.strip() for c in multi_codes_raw.split(",") if c.strip())
            codes = list(dict.fromkeys(codes))
            if not codes or len(codes) > 1000:
                raise ErpReferenceApiError("productCode/productCodes 必须提供 1 到 1000 个货品编码")

            def _load_get() -> dict[str, object]:
                resolved = get_effective_costs_bulk(codes, target_date_str)
                costs = {
                    code: serialize_cost_version(resolved[code]) if code in resolved else None
                    for code in codes
                }
                out: dict[str, object] = {
                    "ok": True,
                    "targetDate": target_date_str,
                    "costs": costs,
                    "matchedCount": sum(1 for v in costs.values() if v is not None),
                }
                if len(codes) == 1:
                    out["item"] = costs[codes[0]]
                if include_history:
                    if len(codes) > 50:
                        raise ErpReferenceApiError("includeHistory 单次最多查询 50 个货品编码")
                    out["history"] = {code: list_cost_history(code) for code in codes}
                return out

            payload, revision = _consistent_read(_load_get)
            return _json(payload, revision=revision)

        body = _body(request)
        if not set(body).issubset({"productCode", "productCodes", "targetDate", "includeHistory", "queries"}):
            raise ErpReferenceApiError("历史成本批量查询包含未知字段")
        include_history = body.get("includeHistory", False)
        if not isinstance(include_history, bool):
            raise ErpReferenceApiError("includeHistory 必须是布尔值")

        if "queries" in body and body["queries"] is not None:
            raw_queries = body["queries"]
            if not isinstance(raw_queries, list) or not 1 <= len(raw_queries) <= 1000:
                raise ErpReferenceApiError("queries 必须是 1 到 1000 项的数组")
            parsed_queries: list[tuple[str, str]] = []
            for idx, q in enumerate(raw_queries, 1):
                if not isinstance(q, dict) or not set(q).issubset({"productCode", "targetDate"}):
                    raise ErpReferenceApiError(f"queries[{idx}] 字段无效")
                pcode = q.get("productCode")
                tdate = q.get("targetDate") or body.get("targetDate") or today_str
                if not isinstance(pcode, str) or not pcode.strip() or not isinstance(tdate, str):
                    raise ErpReferenceApiError(f"queries[{idx}] productCode 或 targetDate 无效")
                parsed_queries.append((pcode.strip(), tdate.strip()))

            def _load_queries() -> dict[str, object]:
                by_date: dict[str, list[str]] = {}
                for pcode, tdate in parsed_queries:
                    by_date.setdefault(tdate, []).append(pcode)
                resolved_by_date = {
                    tdate: get_effective_costs_bulk(pcodes, tdate)
                    for tdate, pcodes in by_date.items()
                }
                results = []
                for pcode, tdate in parsed_queries:
                    row = resolved_by_date[tdate].get(pcode)
                    results.append(
                        {
                            "productCode": pcode,
                            "targetDate": tdate,
                            "effectiveCost": serialize_cost_version(row) if row is not None else None,
                            "unitCostCents": int(row.unit_cost_cents) if row is not None else None,
                        }
                    )
                return {
                    "ok": True,
                    "results": results,
                    "matchedCount": sum(1 for r in results if r["effectiveCost"] is not None),
                }

            payload, revision = _consistent_read(_load_queries)
            return _json(payload, revision=revision)

        target_date_raw = body.get("targetDate", today_str)
        if not isinstance(target_date_raw, str) or not target_date_raw.strip():
            raise ErpReferenceApiError("targetDate 必须是 YYYY-MM-DD 字符串")
        target_date_str = target_date_raw.strip()
        codes_list: list[str] = []
        if "productCode" in body and body["productCode"] is not None:
            if not isinstance(body["productCode"], str) or not body["productCode"].strip():
                raise ErpReferenceApiError("productCode 无效")
            codes_list.append(body["productCode"].strip())
        if "productCodes" in body and body["productCodes"] is not None:
            if not isinstance(body["productCodes"], list) or any(
                not isinstance(c, str) or not c.strip() for c in body["productCodes"]
            ):
                raise ErpReferenceApiError("productCodes 必须是非空字符串数组")
            codes_list.extend(c.strip() for c in body["productCodes"])
        codes_list = list(dict.fromkeys(codes_list))
        if not 1 <= len(codes_list) <= 1000:
            raise ErpReferenceApiError("单次查询须提供 1 到 1000 个货品编码")

        def _load_post_bulk() -> dict[str, object]:
            resolved = get_effective_costs_bulk(codes_list, target_date_str)
            costs = {
                code: serialize_cost_version(resolved[code]) if code in resolved else None
                for code in codes_list
            }
            out: dict[str, object] = {
                "ok": True,
                "targetDate": target_date_str,
                "costs": costs,
                "matchedCount": sum(1 for v in costs.values() if v is not None),
            }
            if len(codes_list) == 1:
                out["item"] = costs[codes_list[0]]
            if include_history:
                if len(codes_list) > 50:
                    raise ErpReferenceApiError("includeHistory 单次最多查询 50 个货品编码")
                out["history"] = {code: list_cost_history(code) for code in codes_list}
            return out

        payload, revision = _consistent_read(_load_post_bulk)
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "查询货品历史生效成本失败")


@require_http_methods(["GET", "POST", "PUT"])
def cost_history(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        return cost_history_lookup(request)
    return cost_history_upsert(request)


@require_http_methods(["POST", "PUT"])
def cost_history_upsert(request: HttpRequest) -> JsonResponse:
    try:
        if getattr(settings, "DJANGO_PROCESS_ROLE", "development") == "erp_reference_reader":
            raise ErpReferenceApiError("只读服务不处理历史成本写入", code="method_not_allowed", status=405)
        principal = _principal(request, {"admin"})
        body = _body(request)
        single_allowed = {
            "productCode",
            "effectiveFrom",
            "effectiveTo",
            "unitCostCents",
            "costCurrency",
            "sourceKind",
            "sourceRef",
        }
        is_batch = "items" in body
        if is_batch:
            if set(body) != {"items"} or not isinstance(body["items"], list) or not 1 <= len(body["items"]) <= 500:
                raise ErpReferenceApiError("items 必须是 1 到 500 条历史成本记录的数组")
            raw_items = body["items"]
        else:
            if not {"productCode", "effectiveFrom", "unitCostCents"}.issubset(body) or not set(body).issubset(single_allowed):
                raise ErpReferenceApiError("历史成本写入字段无效")
            raw_items = [body]

        normalized_items: list[dict[str, object]] = []
        for idx, item in enumerate(raw_items, 1):
            if (
                not isinstance(item, dict)
                or not {"productCode", "effectiveFrom", "unitCostCents"}.issubset(item)
                or not set(item).issubset(single_allowed)
            ):
                raise ErpReferenceApiError(f"第 {idx} 条历史成本记录字段无效")
            if not isinstance(item["effectiveFrom"], str):
                raise ErpReferenceApiError(f"第 {idx} 条 effectiveFrom 必须是 YYYY-MM-DD 字符串")
            eff_to = item.get("effectiveTo")
            if eff_to is not None and not isinstance(eff_to, str):
                raise ErpReferenceApiError(f"第 {idx} 条 effectiveTo 必须是 YYYY-MM-DD 字符串或 null")
            currency = item.get("costCurrency", "CNY")
            source_kind = item.get("sourceKind", "manual_backfill")
            source_ref = item.get("sourceRef", "")
            if (
                not isinstance(currency, str)
                or not isinstance(source_kind, str)
                or not isinstance(source_ref, str)
            ):
                raise ErpReferenceApiError(f"第 {idx} 条币种或来源字段类型无效")
            normalized_items.append(
                {
                    "product_code": item["productCode"],
                    "effective_from": item["effectiveFrom"],
                    "effective_to": eff_to,
                    "unit_cost_cents": item["unitCostCents"],
                    "cost_currency": currency,
                    "source_kind": source_kind,
                    "source_ref": source_ref,
                }
            )

        actor_email = principal.email.strip().lower()

        def execute() -> tuple[dict[str, object], int]:
            with transaction.atomic():
                lock_active_authority()
                serialized: list[dict[str, object]] = []
                created_count = 0
                updated_count = 0
                for entry in normalized_items:
                    row, created = upsert_cost_version(
                        str(entry["product_code"]),
                        str(entry["effective_from"]),
                        entry["unit_cost_cents"],  # type: ignore[arg-type]
                        cost_currency=str(entry["cost_currency"]),
                        source_kind=str(entry["source_kind"]),
                        source_ref=str(entry["source_ref"]),
                        created_by=actor_email,
                        effective_to=str(entry["effective_to"]) if entry["effective_to"] is not None else None,
                    )
                    if created:
                        created_count += 1
                    else:
                        updated_count += 1
                    serialized.append(serialize_cost_version(row))
            res_payload: dict[str, object] = {
                "ok": True,
                "createdCount": created_count,
                "updatedCount": updated_count,
                "items": serialized,
            }
            if not is_batch:
                res_payload["item"] = serialized[0]
                res_payload["created"] = created_count == 1
            return res_payload, 201 if created_count > 0 else 200

        return _replay_write(request, principal, execute)
    except Exception as error:
        return _error(error, "写入货品历史生效成本失败")
