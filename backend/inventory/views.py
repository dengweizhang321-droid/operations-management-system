from __future__ import annotations

from sales.import_record_query import list_records, records_requested

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable
from datetime import date

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from sales.auth import Principal, PrincipalEnvelopeError, verify_principal

from . import bulk_hold, replenishment_reply, replenishment_run, replenishment_submit
from .replenishment_review import with_submitted
from .replenishment_table import read_approval_settings, save_approval_settings
from .consumers import execute_consumer_query, validate_consumer_request
from .dingtalk_sync import sync_replenishment_plan
from .dingtalk_group_message import preview_group_message, send_group_message
from .errors import InventoryApiError
from .import_service import import_inventory_payload, list_import_batches, record_edge_rejection
from .plans import (
    build_0915_replenishment_summary,
    commit_confirmed_dispatch_plans,
    get_plan,
    import_plans,
    plan_field_options,
    plan_payload,
    plan_summary,
    query_plans,
    update_plan,
    with_unchanged_plan,
    upsert_plan,
)
from .query import inventory_age_analysis, inventory_inbound_monitor, inventory_overview, replenishment_plan_sources
from .revisions import revision_value
from .read_cache import snapshot
from .regions import region_option, regional_read
from .settings_service import read_settings, update_settings
from .warehouse_mapping_service import mapping_payload, update_mapping
from .uploads import CHUNK_SIZE_BYTES, MAX_FILE_SIZE_BYTES, execute_upload_action, read_chunk, receive_chunk
from .models import InventoryWriteRequestReceipt
from .write_requests import claim_write_request, complete_write_request, fail_write_request


logger = logging.getLogger(__name__)
JSON_CONTENT_TYPE_RE = re.compile(r"^(?:application/json|application/[a-z0-9.+-]+\+json)(?:\s*;|$)", re.I)


def _json(payload: object, status: int = 200, *, revision: str | None = None, replayed: bool = False) -> JsonResponse:
    response = JsonResponse(payload, status=status, safe=not isinstance(payload, list), json_dumps_params={"ensure_ascii": False})
    response["Cache-Control"] = "no-store"
    if revision is not None and 200 <= status < 300:
        response["X-Inventory-Data-Revision"] = revision
    if replayed:
        response["X-Teruisi-Write-Replay"] = "1"
    return response


def _error(error: Exception, fallback: str, *, import_shape: bool = False) -> JsonResponse:
    if isinstance(error, PrincipalEnvelopeError):
        return _json({"error": str(error), "code": error.code}, error.status)
    if isinstance(error, InventoryApiError):
        if import_shape:
            return _json({"ok": False, "status": "rejected", "message": str(error), "code": error.code}, error.status)
        return _json({"error": str(error), "code": error.code}, error.status)
    logger.exception("Unhandled inventory API error")
    if import_shape:
        return _json({"ok": False, "status": "rejected", "message": fallback, "code": "internal_error"}, 500)
    return _json({"error": fallback, "code": "internal_error"}, 500)


AI_WRITE_REQUEST_ID_RE = re.compile(r"ai-(?:act|draft)-[A-Za-z0-9._:-]{1,120}")


def _principal(request: HttpRequest, roles: set[str], *, require_unrestricted: bool = True) -> Principal:
    principal = verify_principal(request)
    if principal.role not in roles:
        raise PrincipalEnvelopeError("当前角色无权访问", status=403, code="insufficient_role")
    if require_unrestricted and principal.scope is not None:
        raise PrincipalEnvelopeError("库存接口仅支持未受限数据范围账号", status=403, code="access_denied")
    return principal


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InventoryApiError("请求 JSON 包含重复字段")
        result[key] = value
    return result


def _body(request: HttpRequest) -> dict[str, object]:
    if not JSON_CONTENT_TYPE_RE.match(request.headers.get("Content-Type", "")):
        raise InventoryApiError("Django 库存接口只接受 application/json", status=415)
    try:
        payload = json.loads(request.body.decode("utf-8"), object_pairs_hook=_strict_object, parse_constant=lambda _value: (_ for _ in ()).throw(InventoryApiError("请求 JSON 包含非有限数字")))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InventoryApiError("请求内容不是有效 JSON") from error
    if not isinstance(payload, dict):
        raise InventoryApiError("请求内容必须是 JSON 对象")
    return payload


def _consistent_read(loader: Callable[[], dict[str, object]]) -> tuple[dict[str, object], str]:
    for _attempt in range(2):
        before = snapshot()
        payload = loader()
        after = snapshot()
        if before == after:
            return payload, after[0]
    raise InventoryApiError("库存数据版本持续变化，请稍后重试", code="service_unavailable", status=503)


def _replay_write(request: HttpRequest, principal: Principal, callback: Callable[[], tuple[dict[str, object], int]]) -> JsonResponse:
    claim = claim_write_request(
        request_id=request.headers.get("X-Teruisi-Request-Id", "").strip(),
        actor_email=principal.email.strip().lower(),
        method=request.method,
        path=request.path,
        body_sha256=request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower(),
        query_sha256=hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest(),
    )
    if claim.replay_payload is not None and claim.replay_status is not None:
        return _json(
            claim.replay_payload,
            claim.replay_status,
            revision=revision_value(),
            replayed=True,
        )
    try:
        payload, status = callback()
        complete_write_request(claim, response_status=status, response_payload=payload)
        return _json(payload, status, revision=revision_value())
    except Exception:
        fail_write_request(claim)
        raise


def _unknown(request: HttpRequest, allowed: set[str], label: str) -> None:
    if any(key not in allowed for key in request.GET):
        raise InventoryApiError(f"{label}包含未知查询参数")


def _one(request: HttpRequest, key: str) -> str | None:
    values = request.GET.getlist(key)
    if len(values) > 1:
        raise InventoryApiError(f"{key} 参数不能重复")
    return values[0] if values else None


def _positive(value: str | None, fallback: int, label: str, maximum: int) -> int:
    if value is None:
        return fallback
    if not re.fullmatch(r"[1-9]\d*", value) or int(value) > maximum:
        raise InventoryApiError(f"{label} 超出允许范围")
    return int(value)


def _body_text(payload: dict[str, object], key: str, label: str, maximum: int) -> str:
    value = payload.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > maximum:
        raise InventoryApiError(f"{label}无效")
    return value.strip()


def _body_date(payload: dict[str, object], key: str, label: str) -> date | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise InventoryApiError(f"{label}无效")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise InventoryApiError(f"{label}无效") from error
    if parsed.isoformat() != value:
        raise InventoryApiError(f"{label}无效")
    return parsed


REPLENISHMENT_IMPORT_ROW_KEYS = {
    "productCode", "warehouse", "plannedQuantity", "buyer", "operatorName",
    "department", "planType", "orderDate", "expectedArrivalDate",
    "expectedConsumptionDays", "status", "requiresInspection", "notes",
}


def _replenishment_import_row(value: object, row_number: int) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != REPLENISHMENT_IMPORT_ROW_KEYS:
        raise InventoryApiError(f"第{row_number}行备货计划字段不完整")
    product_code = _body_text(value, "productCode", f"第{row_number}行货品编码", 100)
    warehouse = _body_text(value, "warehouse", f"第{row_number}行入库库房", 100)
    if not product_code or not warehouse:
        raise InventoryApiError(f"第{row_number}行货品编码和入库库房不能为空")
    quantity = value.get("plannedQuantity")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 10_000_000:
        raise InventoryApiError(f"第{row_number}行备货数量必须是1到10,000,000之间的整数")
    status = value.get("status")
    if status not in {"draft", "confirmed"}:
        raise InventoryApiError(f"第{row_number}行计划状态无效")
    inspection = value.get("requiresInspection")
    if not isinstance(inspection, bool):
        raise InventoryApiError(f"第{row_number}行是否验货无效")
    days = value.get("expectedConsumptionDays")
    if days is not None and (
        isinstance(days, bool)
        or not isinstance(days, (int, float))
        or not math.isfinite(float(days))
        or not 0 <= float(days) <= 3_650
        or abs(float(days) * 10 - round(float(days) * 10)) >= 1e-9
    ):
        raise InventoryApiError(f"第{row_number}行预计消耗周期无效")
    return {
        "productCode": product_code,
        "warehouse": warehouse,
        "plannedQuantity": quantity,
        "buyer": _body_text(value, "buyer", f"第{row_number}行对应采购", 200),
        "operatorName": _body_text(value, "operatorName", f"第{row_number}行对应运营", 200),
        "department": _body_text(value, "department", f"第{row_number}行部门", 200),
        "planType": _body_text(value, "planType", f"第{row_number}行备货类型", 100),
        "orderDate": _body_date(value, "orderDate", f"第{row_number}行下单日期"),
        "expectedArrivalDate": _body_date(value, "expectedArrivalDate", f"第{row_number}行预计到货日"),
        "expectedConsumptionDays": round(float(days), 1) if days is not None else None,
        "status": status,
        "requiresInspection": inspection,
        "notes": _body_text(value, "notes", f"第{row_number}行备注", 1_000),
    }


def _selections(request: HttpRequest, key: str, maximum: int, allowed: set[str] | None = None) -> list[str]:
    values = list(dict.fromkeys(value.strip() for value in request.GET.getlist(key) if value.strip()))
    if len(values) > maximum or any(len(value) > 120 for value in values) or (allowed and any(value not in allowed for value in values)):
        raise InventoryApiError(f"{key} 筛选无效")
    return values


def _overview_options(request: HttpRequest) -> dict[str, object]:
    allowed = {"section", "view", "startDate", "endDate", "q", "warehouse", "brand", "category", "warehouseType", "status", "page", "pageSize", "planPage", "planPageSize", "planStatus", "includeCancelledPlans"}
    _unknown(request, allowed, "库存总览")
    view = _one(request, "view") or "full"
    if view not in {"full", "dashboard", "overview", "plan"}:
        raise InventoryApiError("view 必须是 full、dashboard、overview 或 plan")
    plan_status = _one(request, "planStatus")
    if plan_status is not None and plan_status not in {"draft", "confirmed", "completed", "cancelled", "overdue"}:
        raise InventoryApiError("planStatus 无效")
    include_cancelled = _one(request, "includeCancelledPlans")
    if include_cancelled not in {None, "true", "false"}:
        raise InventoryApiError("includeCancelledPlans 必须是 true 或 false")
    query = _one(request, "q")
    if query and len(query.strip()) > 100:
        raise InventoryApiError("搜索词不能超过 100 个字符")
    return {
        "view": view, "startDate": _one(request, "startDate"), "endDate": _one(request, "endDate"), "query": query.strip() if query else None,
        "warehouses": _selections(request, "warehouse", 10), "brands": _selections(request, "brand", 20), "categories": _selections(request, "category", 20),
        "warehouseTypes": _selections(request, "warehouseType", 3, {"owned", "jd_rdc", "other"}), "statuses": _selections(request, "status", 6, set(("no_stock", "urgent", "warning", "stale", "slow", "healthy"))),
        "page": _positive(_one(request, "page"), 1, "page", 10_000), "pageSize": _positive(_one(request, "pageSize"), 50, "pageSize", 100),
        "planPage": _positive(_one(request, "planPage"), 1, "planPage", 10_000), "planPageSize": _positive(_one(request, "planPageSize"), 50, "planPageSize", 100),
        "planStatus": plan_status, "includeCancelledPlans": include_cancelled == "true" or plan_status == "cancelled",
    }


@require_GET
def overview(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        options = _overview_options(request)
        section = region_option(request)
        payload, revision = _consistent_read(lambda: regional_read(principal, "overview", options, section, lambda: inventory_overview(principal, options)))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取库存健康数据失败")


@require_GET
def age_analysis(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        _unknown(request, {"section", "cardFilter", "q", "warehouse", "brand", "category", "status", "ageBucket", "page", "pageSize"}, "库龄分析")
        options = {"query": _one(request, "q"), "warehouses": _selections(request, "warehouse", 10), "brands": _selections(request, "brand", 20), "categories": _selections(request, "category", 20), "statuses": _selections(request, "status", 6, {"healthy", "missing_age", "aged", "slow", "stagnant", "no_stock"}), "ageBuckets": _selections(request, "ageBucket", 10, {"0-7", "8-15", "16-30", "31-60", "61-90", "91-120", "121-150", "151-180", "181-360", "361+"}), "page": _positive(_one(request, "page"), 1, "page", 10_000), "pageSize": _positive(_one(request, "pageSize"), 50, "pageSize", 100)}
        card_filter = _one(request, "cardFilter") or ""
        if card_filter and card_filter not in {"stagnant", "aged90", "zero_sales"}:
            raise InventoryApiError("统计卡片筛选无效")
        options["cardFilter"] = card_filter
        section = region_option(request)
        payload, revision = _consistent_read(lambda: regional_read(principal, "age", options, section, lambda: inventory_age_analysis(options, principal)))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取库龄分析数据失败")


@require_GET
def inbound_monitor(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        _unknown(request, {"section", "cardFilter", "q", "warehouse", "brand", "category", "supplier", "page", "pageSize"}, "京东入仓监控")
        options = {"query": _one(request, "q"), "warehouses": _selections(request, "warehouse", 10), "brands": _selections(request, "brand", 20), "categories": _selections(request, "category", 20), "suppliers": _selections(request, "supplier", 20), "page": _positive(_one(request, "page"), 1, "page", 10_000), "pageSize": _positive(_one(request, "pageSize"), 50, "pageSize", 100)}
        card_filter = _one(request, "cardFilter") or ""
        if card_filter and card_filter not in {"stale"}:
            raise InventoryApiError("统计卡片筛选无效")
        options["cardFilter"] = card_filter
        section = region_option(request)
        payload, revision = _consistent_read(lambda: regional_read(principal, "inbound", options, section, lambda: inventory_inbound_monitor(principal, options)))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取京东入仓库存监控失败")


@require_http_methods(["GET"])
def import_recovery(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        from .recovery import read_recovery
        payload, revision = _consistent_read(lambda: read_recovery(request.GET, principal.email.strip().lower()))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "库存导入恢复状态无法确认")


@require_http_methods(["GET", "POST"])
def imports(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            if records_requested(request.GET):
                payload, revision = _consistent_read(lambda: list_records("inventory", request.GET, InventoryApiError))
                return _json(payload, revision=revision)
            _unknown(request, {"dataset", "batchId", "page", "pageSize", "limit"}, "库存导入批次")
            dataset = _one(request, "dataset")
            if dataset not in {None, "stock", "age"}:
                raise InventoryApiError("dataset 必须是 stock 或 age")
            page_size = _positive(_one(request, "pageSize") or _one(request, "limit"), 50, "pageSize", 100)
            payload, revision = _consistent_read(lambda: list_import_batches(dataset=dataset, page=_positive(_one(request, "page"), 1, "page", 10_000), page_size=page_size, batch_id=_one(request, "batchId") or ""))
            return _json(payload, revision=revision)
        principal = _principal(request, {"admin"})
        payload = _body(request)
        return _replay_write(request, principal, lambda: ((result := record_edge_rejection(payload, principal.email.strip().lower()) if payload.get("action") == "reject" else import_inventory_payload(payload, principal.email.strip().lower())), 201 if result.get("status") == "imported" else 200))
    except Exception as error:
        return _error(error, "库存导入失败", import_shape=request.method == "POST")


@require_POST
def consumer_query(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(
            request,
            {"viewer", "analyst", "operator", "admin"},
            require_unrestricted=False,
        )
        consumer = validate_consumer_request(_body(request))
        payload, revision = _consistent_read(lambda: {"operation": consumer["operation"], "data": execute_consumer_query(principal, consumer)})
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取库存消费数据失败")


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
        return _error(error, "库存分片上传处理失败", import_shape=True)


@require_http_methods(["GET", "PUT"])
def upload_chunk(request: HttpRequest) -> HttpResponse:
    try:
        principal = _principal(request, {"admin"})
        upload_id = request.headers.get("X-Upload-Id", "").strip(); index_text = request.headers.get("X-Chunk-Index", "").strip()
        if not re.fullmatch(r"0|[1-9]\d*", index_text):
            raise InventoryApiError("分片序号无效")
        index = int(index_text)
        if request.method == "GET":
            payload, digest = read_chunk(upload_id, index, request.headers.get("X-Upload-Owner-Token", ""), principal.email.strip().lower())
            response = HttpResponse(payload, content_type="application/octet-stream"); response["Cache-Control"] = "no-store"; response["X-Chunk-SHA256"] = digest
            return response
        if len(request.body) > CHUNK_SIZE_BYTES:
            raise InventoryApiError("单个分片不能超过 1MB", code="payload_too_large", status=413)
        return _replay_write(request, principal, lambda: ({"ok": True, "status": "uploading", **receive_chunk(upload_id, index, request.body, principal.email.strip().lower())}, 200))
    except Exception as error:
        return _error(error, "库存分片上传失败", import_shape=True)


@require_http_methods(["GET", "POST", "PATCH"])
def replenishment(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            if "id" in request.GET:
                _unknown(request, {"id"}, "指定备货计划")
                identifier = _one(request, "id")
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
                    raise InventoryApiError("备货计划标识无效")
                def load_plan():
                    plan = get_plan(identifier)
                    if plan is None:
                        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
                    return {"item": with_submitted([plan_payload(plan)])[0]}
                payload, revision = _consistent_read(load_plan)
                return _json(payload, revision=revision)
            if "fieldOptions" in request.GET:
                _unknown(request, {"fieldOptions"}, "备货计划选项")
                if _one(request, "fieldOptions") != "true":
                    raise InventoryApiError("fieldOptions 必须是 true")
                payload, revision = _consistent_read(lambda: {"fieldOptions": plan_field_options()})
                return _json(payload, revision=revision)
            _unknown(request, {"status", "includeCancelled", "q", "page", "pageSize"}, "备货计划")
            status = _one(request, "status"); include = _one(request, "includeCancelled")
            if status not in {None, "draft", "confirmed", "completed", "cancelled"} or include not in {None, "true", "false"}:
                raise InventoryApiError("备货计划筛选无效")
            options = {"status": status, "includeCancelled": include == "true", "query": _one(request, "q"), "page": _positive(_one(request, "page"), 1, "page", 10_000), "pageSize": _positive(_one(request, "pageSize"), 50, "pageSize", 100)}
            payload, revision = _consistent_read(lambda: {**query_plans(options), "summary": plan_summary(None)})
            return _json(payload, revision=revision)
        principal = _principal(request, {"operator", "admin"}); body = _body(request)
        if request.method == "POST":
            allowed = {
                "key", "plannedQuantity", "acknowledgeStale", "manual", "startDate", "endDate",
                "buyer", "operatorName", "department", "planType", "orderDate",
                "expectedArrivalDate", "expectedConsumptionDays", "status", "requiresInspection", "notes",
            }
            if not set(body).issubset(allowed) or not isinstance(body.get("key"), str):
                raise InventoryApiError("创建备货计划请求无效")
            key = str(body["key"]); parts = key.split("\x1f")
            if len(parts) != 2 or any(not value.strip() or len(value) > 100 for value in parts):
                raise InventoryApiError("库存建议标识必须精确包含仓库与货品编码")
            requested = body.get("plannedQuantity")
            if requested is not None and (isinstance(requested, bool) or not isinstance(requested, int) or not 1 <= requested <= 10_000_000):
                raise InventoryApiError("计划补货量必须是 1 到 10,000,000 之间的整数")
            manual = body.get("manual", False)
            if not isinstance(manual, bool):
                raise InventoryApiError("manual 必须是布尔值")
            if manual and requested is None:
                raise InventoryApiError("人工创建备货计划必须填写备货数量")
            requested_status = body.get("status", "draft")
            if requested_status not in {"draft", "confirmed"}:
                raise InventoryApiError("新建备货计划状态只能是草稿或已确认")
            requires_inspection = body.get("requiresInspection", False)
            if not isinstance(requires_inspection, bool):
                raise InventoryApiError("是否验货必须是布尔值")
            expected_consumption_days_supplied = "expectedConsumptionDays" in body
            expected_consumption_days = body.get("expectedConsumptionDays")
            if expected_consumption_days is not None:
                if (
                    isinstance(expected_consumption_days, bool)
                    or not isinstance(expected_consumption_days, (int, float))
                    or not math.isfinite(float(expected_consumption_days))
                    or not 0 <= float(expected_consumption_days) <= 3_650
                    or abs(float(expected_consumption_days) * 10 - round(float(expected_consumption_days) * 10)) >= 1e-9
                ):
                    raise InventoryApiError("预计消耗周期必须是 0 到 3,650 天之间、最多一位小数的数字")
                expected_consumption_days = round(float(expected_consumption_days), 1)
            details = {
                "buyer": _body_text(body, "buyer", "对应采购", 200),
                "operatorName": _body_text(body, "operatorName", "对应运营", 200),
                "department": _body_text(body, "department", "部门", 200),
                "planType": _body_text(body, "planType", "备货类型", 100),
                "orderDate": _body_date(body, "orderDate", "下单日期"),
                "expectedArrivalDate": _body_date(body, "expectedArrivalDate", "预计到货日"),
                "status": requested_status,
                "requiresInspection": requires_inspection,
                "notes": _body_text(body, "notes", "备注", 1_000),
            }
            def create() -> tuple[dict[str, object], int]:
                overview_data = inventory_overview(principal, {"view": "overview", "exactKey": key, "startDate": body.get("startDate"), "endDate": body.get("endDate"), "page": 1, "pageSize": 1})
                if not manual and not overview_data["controls"]["autoReplenishmentEnabled"]:
                    raise InventoryApiError("系统设置已关闭自动补货建议，请由管理员开启后再创建计划", code="conflict", status=409)
                if not manual and overview_data["quality"]["recommendationsSuppressed"]:
                    raise InventoryApiError("库存数据质量门禁未通过，已暂停创建精确补货计划", code="conflict", status=409)
                if overview_data["sync"]["inventoryStale"] and body.get("acknowledgeStale") is not True:
                    raise InventoryApiError(
                        f"库存快照已过期（快照日期 {overview_data['sync'].get('inventoryAsOf') or '未知'}），"
                        "请先同步或明确确认继续", code="conflict", status=409)
                if not overview_data["items"]:
                    raise InventoryApiError("当前库存快照中未找到该货品与仓库", code="not_found", status=404)
                item = overview_data["items"][0]; suggested = item["suggestedQuantity"]
                if not manual and (suggested is None or int(suggested) <= 0):
                    raise InventoryApiError("当前没有可创建的精确补货量", code="conflict", status=409)
                plan = upsert_plan({
                    "sourceBatchId": overview_data["sync"]["latestInventoryBatchId"],
                    "productCode": item["productCode"], "productName": item["productName"],
                    "brand": item["brand"], "category": item["category"], "supplier": item["supplier"],
                    "warehouse": item["warehouse"], "suggestedQuantity": suggested if suggested is not None else 0,
                    "plannedQuantity": requested if requested is not None else suggested,
                    "coverageDays": expected_consumption_days if expected_consumption_days_supplied else item["coverageDays"],
                    "currentStockQuantity": item["availableQuantity"],
                    "sales30dQuantity": item.get("productSales30d"),
                    "reason": f"人工创建备货计划；{item['reason']}" if manual else item["reason"], **details,
                }, principal.email)
                return {"ok": True, "item": plan_payload(plan)}, 201
            return _replay_write(request, principal, create)
        patch_allowed = {
            "id", "status", "plannedQuantity",
            "expectedConsumptionDays", "planType", "department", "buyer", "operatorName", "expected",
        }
        if set(body) - patch_allowed or not isinstance(body.get("id"), str) or body.get("status") not in {"draft", "confirmed", "completed", "cancelled"}:
            raise InventoryApiError("更新备货计划请求无效")
        quantity = body.get("plannedQuantity")
        if quantity is not None and (isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 10_000_000):
            raise InventoryApiError("计划补货量必须是 1 到 10,000,000 之间的整数")
        draft_fields: dict[str, object] = {}
        if "buyer" in body:
            draft_fields["buyer"] = _body_text(body, "buyer", "对应采购", 200)
        if "operatorName" in body:
            draft_fields["operatorName"] = _body_text(body, "operatorName", "对应运营", 200)
        if "department" in body:
            draft_fields["department"] = _body_text(body, "department", "部门", 200)
        if "planType" in body:
            draft_fields["planType"] = _body_text(body, "planType", "备货类型", 100)
        if "expectedConsumptionDays" in body:
            days = body.get("expectedConsumptionDays")
            if days is not None:
                if (
                    isinstance(days, bool)
                    or not isinstance(days, (int, float))
                    or not math.isfinite(float(days))
                    or not 0 <= float(days) <= 3_650
                    or abs(float(days) * 10 - round(float(days) * 10)) >= 1e-9
                ):
                    raise InventoryApiError("预计消耗周期必须是 0 到 3,650 天之间、最多一位小数的数字")
                days = round(float(days), 1)
            draft_fields["expectedConsumptionDays"] = days
        def patch() -> tuple[dict[str, object], int]:
            plan = update_plan(
                str(body["id"]), str(body["status"]), quantity, draft_fields or None,
                actor_email=principal.email)
            if plan is None:
                raise InventoryApiError("备货计划不存在", code="not_found", status=404)
            return {"ok": True, "item": plan_payload(plan)}, 200
        def write() -> tuple[dict[str, object], int]:
            # 结束前的到货重算要在改状态的事务之外：算不成不拦操作，也不占着库存锁。
            if body["status"] in {"completed", "cancelled"}:
                from .arrivals import refresh_before_closing

                refresh_before_closing(principal, str(body["id"]))
            if "expected" in body:
                return with_unchanged_plan(str(body["id"]), body["expected"], patch)
            return patch()

        return _replay_write(request, principal, write)
    except Exception as error:
        return _error(error, "备货计划处理失败")


def _unique_import_rows(raw_rows: list) -> list[dict[str, object]]:
    rows = [_replenishment_import_row(value, index + 2) for index, value in enumerate(raw_rows)]
    seen: set[str] = set()
    for index, row in enumerate(rows, start=2):
        key = f"{row['warehouse']}\x1f{row['productCode']}"
        if key in seen:
            raise InventoryApiError(f"第{index}行与前面行重复：同一货品编码和入库库房只能出现一次")
        seen.add(key)
    return rows


APPROVAL_DEFAULT_BRAND = "志高"


def _import_payloads(
    principal: Principal,
    rows: list[dict[str, object]],
    acknowledge_stale: bool,
    reason: str,
    *,
    apply_approval_defaults: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """按最新库存快照补齐每一行。返回（快照来源, 可以直接建计划的数据）。"""
    sources = replenishment_plan_sources(principal)
    if not sources["latestBatchId"]:
        raise InventoryApiError("当前没有可用于创建备货计划的库存快照", code="conflict", status=409)
    if sources["inventoryStale"] and not acknowledge_stale:
        raise InventoryApiError(
            f"库存快照已过期（快照日期 {sources.get('inventoryAsOf') or '未知'}），请先同步或明确确认继续",
            code="conflict", status=409)
    by_key = sources["itemsByKey"]
    if not isinstance(by_key, dict):
        raise InventoryApiError("当前库存快照无法生成备货计划", code="service_unavailable", status=503)
    payloads: list[dict[str, object]] = []
    for index, row in enumerate(rows, start=2):
        key = f"{row['warehouse']}\x1f{row['productCode']}"
        item = by_key.get(key)
        if not isinstance(item, dict):
            raise InventoryApiError(
                f"第{index}行在最新库存快照中未找到该货品编码与入库库房",
                code="not_found",
                status=404,
            )
        coverage = row["expectedConsumptionDays"] if row["expectedConsumptionDays"] is not None else item.get("coverageDays")
        brand = str(item.get("brand") or "").strip() if apply_approval_defaults else item["brand"]
        sales_30d = item.get("productSales30d")
        row_auto_filled: list[str] = []
        if apply_approval_defaults:
            if not brand:
                brand = APPROVAL_DEFAULT_BRAND
                row_auto_filled.append("brand")
            if sales_30d is None:
                sales_30d = 0
                row_auto_filled.append("sales30dQuantity")
        entry: dict[str, object] = {
            "sourceBatchId": sources["latestBatchId"],
            "productCode": item["productCode"],
            "productName": item["productName"],
            "brand": brand,
            "category": item["category"],
            "supplier": item["supplier"],
            "warehouse": item["warehouse"],
            "buyer": row["buyer"],
            "operatorName": row["operatorName"],
            "department": row["department"],
            "planType": row["planType"],
            "orderDate": row["orderDate"],
            "expectedArrivalDate": row["expectedArrivalDate"],
            "requiresInspection": row["requiresInspection"],
            "currentStockQuantity": item["availableQuantity"],
            "sales30dQuantity": sales_30d,
            "suggestedQuantity": item.get("suggestedQuantity") or 0,
            "plannedQuantity": row["plannedQuantity"],
            "coverageDays": coverage,
            "reason": f"{reason}；{item['reason']}",
            "notes": row["notes"],
            "status": row["status"],
        }
        if row_auto_filled:
            entry["_autoFilled"] = row_auto_filled
        payloads.append(entry)
    return sources, payloads


def _submission_request(principal: Principal, body: dict) -> dict[str, object]:
    """提交审批的预览和确认。行的格式和导入接口一样。"""
    action = body.get("action")
    common = {"action", "rows", "acknowledgeStale", "confirmerUserId", "allowRepeat"}
    extra = {"sourceKey", "contentSha256", "confirmerName"} if action == "submit" else set()
    if set(body) != common | extra:
        raise InventoryApiError("备货提交请求无效")
    raw_rows = body["rows"]
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= replenishment_submit.MAX_ROWS:
        raise InventoryApiError(f"一次提交 1 到 {replenishment_submit.MAX_ROWS} 条备货计划")
    if not isinstance(body["acknowledgeStale"], bool):
        raise InventoryApiError("acknowledgeStale 必须是布尔值")
    if not isinstance(body["allowRepeat"], bool):
        raise InventoryApiError("allowRepeat 必须是布尔值")
    confirmer = _body_text(body, "confirmerUserId", "确认人", 128)
    sources, payloads = _import_payloads(
        principal,
        _unique_import_rows(raw_rows),
        body["acknowledgeStale"],
        "钉钉下单提交审批",
        apply_approval_defaults=True,
    )
    if action == "preview":
        return {**replenishment_run.examine(
                    payloads, confirmer_user_id=confirmer, allow_repeat=body["allowRepeat"]),
                "inventoryAsOf": sources["inventoryAsOf"]}
    source_key = _body_text(body, "sourceKey", "来源标识", 128)
    digest = body["contentSha256"]
    if not source_key or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise InventoryApiError("备货提交请求无效")
    return replenishment_run.submit(
        payloads, source_key=source_key, actor_email=principal.email.strip().lower(), content_sha256=digest,
        source_batch_id=str(sources["latestBatchId"]), confirmer_user_id=confirmer,
        confirmer_name=_body_text(body, "confirmerName", "确认人姓名", 200), allow_repeat=body["allowRepeat"])


@require_POST
def replenishment_import(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        if set(body) != {"rows", "acknowledgeStale", "fileSha256"}:
            raise InventoryApiError("备货计划导入请求无效")
        raw_rows = body.get("rows")
        if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= 200:
            raise InventoryApiError("单次必须导入1到200行备货计划")
        acknowledge_stale = body.get("acknowledgeStale")
        if not isinstance(acknowledge_stale, bool):
            raise InventoryApiError("acknowledgeStale 必须是布尔值")
        file_sha256 = body.get("fileSha256")
        if not isinstance(file_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", file_sha256):
            raise InventoryApiError("备货计划导入文件摘要无效")
        rows = _unique_import_rows(raw_rows)

        def create() -> tuple[dict[str, object], int]:
            sources, payloads = _import_payloads(principal, rows, acknowledge_stale, "表格导入备货计划")
            plans = import_plans(payloads, principal.email, file_sha256, str(sources["latestBatchId"]))
            confirmed_ids = [plan.id for plan in plans if plan.status == "confirmed"]
            return {
                "ok": True,
                "status": "imported",
                "importedCount": len(plans),
                "confirmedCount": len(confirmed_ids),
                "draftCount": len(plans) - len(confirmed_ids),
                "confirmedPlanIds": confirmed_ids,
                "items": [plan_payload(plan) for plan in plans],
                "inventoryAsOf": sources["inventoryAsOf"],
            }, 201

        return _replay_write(request, principal, create)
    except Exception as error:
        return _error(error, "备货计划导入失败", import_shape=True)


@require_POST
def replenishment_dingtalk(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        if set(body) != {"id"} or not isinstance(body.get("id"), str):
            raise InventoryApiError("创建钉钉备货计划请求无效")
        plan_id = str(body["id"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", plan_id):
            raise InventoryApiError("备货计划 ID 无效")
        return _replay_write(
            request,
            principal,
            lambda: (sync_replenishment_plan(plan_id, principal.email.strip().lower()), 200),
        )
    except Exception as error:
        return _error(error, "创建钉钉备货计划失败")


@require_POST
def replenishment_submissions(request: HttpRequest) -> JsonResponse:
    """提交审批：预览、确认、后台执行。只给本机 AI 服务和定时进程调用，开关默认关。"""
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        if body.get("action") in {"preview", "submit"}:
            return _json(_submission_request(principal, body), revision=revision_value())
        if body == {"action": "tick"}:
            return _json(replenishment_run.tick(), revision=revision_value())
        if (body.get("action") == "ack" and set(body) == {"action", "submissionId", "seq"}
                and isinstance(body["submissionId"], str) and type(body["seq"]) is int):
            replenishment_run.acknowledge(body["submissionId"], body["seq"])
            return _json({"ok": True}, revision=revision_value())
        actor = principal.email.strip().lower()
        action = body.get("action")
        if action == "status" and set(body) == {"action", "sourceKey"} and isinstance(body["sourceKey"], str):
            return _json(replenishment_reply.status_text(body["sourceKey"]), revision=revision_value())
        if (action == "reply" and set(body) - {"number"} == {"action", "word"}
                and body["word"] in replenishment_reply.WORDS
                and re.fullmatch(r"(备货\d{1,12}|\d{2}:\d{2}(-\d{1,2})?)?", str(body.get("number", "")))):
            return _json(replenishment_reply.reply(body["word"], actor, number=body.get("number", "")),
                         revision=revision_value())
        if (action in {"followup", "followupRun"}
                and set(body) - ({"sourceKey"} if action == "followupRun" else set())
                == {"action", "step", "approvalId"}
                and body["step"] in replenishment_reply.STEPS and type(body["approvalId"]) is int
                and isinstance(body.get("sourceKey", ""), str) and len(body.get("sourceKey", "")) <= 128):
            if action == "followup":
                answered = replenishment_reply.followup_preview(body["step"], body["approvalId"], actor)
            else:
                answered = replenishment_reply.followup_run(
                    body["step"], body["approvalId"], actor, source_key=body.get("sourceKey", ""),
                    principal=principal)
            return _json(answered, revision=revision_value())
        raise InventoryApiError("备货提交操作无效")
    except Exception as error:
        return _error(error, "备货提交处理失败")


@require_POST
def replenishment_dingtalk_group(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        action = body.get("action")
        common_keys = {"action", "planIds", "targetGroupName", "robotName"}
        if action == "preview":
            if set(body) != common_keys:
                raise InventoryApiError("备货群消息预览请求无效")
            return _json(
                preview_group_message(
                    body.get("planIds"), body.get("targetGroupName"), body.get("robotName"),
                ),
                revision=revision_value(),
            )
        if action == "send":
            if set(body) != common_keys | {"previewToken"}:
                raise InventoryApiError("备货群消息发送请求无效")
            return _replay_write(
                request,
                principal,
                lambda: (
                    send_group_message(
                        body.get("planIds"),
                        body.get("targetGroupName"),
                        body.get("robotName"),
                        body.get("previewToken"),
                        principal.email.strip().lower(),
                    ),
                    200,
                ),
            )
        raise InventoryApiError("备货群消息操作无效")
    except Exception as error:
        return _error(error, "备货群消息处理失败")


@require_http_methods(["GET", "PUT"])
def settings_view(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            payload, revision = _consistent_read(read_settings)
            return _json(payload, revision=revision)
        principal = _principal(request, {"admin"}); payload = _body(request)
        return _replay_write(request, principal, lambda: (update_settings(payload, principal.email), 200))
    except Exception as error:
        return _error(error, "系统设置处理失败")


@require_http_methods(["GET", "PATCH"])
def replenishment_approval_settings(request: HttpRequest) -> JsonResponse:
    try:
        if settings.DJANGO_PROCESS_ROLE == "inventory_reader" and request.method != "GET":
            response = _json({"error": "当前库存读取进程不允许修改备货审批开关", "code": "method_not_allowed"}, 405)
            response["Allow"] = "GET"
            return response
        if settings.DJANGO_PROCESS_ROLE == "inventory_writer" and request.method != "PATCH":
            response = _json({"error": "当前库存写入进程不允许读取备货审批开关", "code": "method_not_allowed"}, 405)
            response["Allow"] = "PATCH"
            return response
        if request.method == "GET":
            _principal(request, {"admin"}, require_unrestricted=True)
            _unknown(request, set(), "备货审批开关查询")
            payload, revision = _consistent_read(read_approval_settings)
            return _json(payload, revision=revision)
        principal = _principal(request, {"admin"}, require_unrestricted=True)
        _unknown(request, set(), "备货审批开关保存")
        body = _body(request)
        return _replay_write(
            request,
            principal,
            lambda: (save_approval_settings(body, principal.email), 200),
        )
    except Exception as error:
        return _error(error, "备货审批开关处理失败")


@require_http_methods(["GET", "PUT"])
def warehouse_mappings(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            payload, revision = _consistent_read(mapping_payload)
            return _json(payload, revision=revision)
        principal = _principal(request, {"admin"})
        payload = _body(request)
        return _replay_write(
            request,
            principal,
            lambda: (update_mapping(payload, principal.email), 200),
        )
    except Exception as error:
        return _error(error, "仓库映射处理失败")


@require_http_methods(["GET", "POST", "PATCH", "DELETE"])
def bulk_holds(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            _unknown(
                request,
                {"warehouseType", "shopName", "holdReason", "activeOnly", "q", "page", "pageSize"},
                "停补名单",
            )
            active_only_raw = _one(request, "activeOnly")
            if active_only_raw not in {None, "true", "false"}:
                raise InventoryApiError("activeOnly 必须是 true 或 false")
            options = {
                "warehouse_type": _one(request, "warehouseType"),
                "shop_name": _one(request, "shopName"),
                "hold_reason": _one(request, "holdReason"),
                "active_only": active_only_raw != "false",
                "q": _one(request, "q"),
                "page": _positive(_one(request, "page"), 1, "page", 10_000),
                "page_size": _positive(_one(request, "pageSize"), 50, "pageSize", 200),
            }
            payload, revision = _consistent_read(lambda: bulk_hold.list_holds(**options))
            return _json(payload, revision=revision)

        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        actor = principal.email.strip().lower()

        if request.method == "POST":
            allowed = {"warehouseType", "shopName", "skuCodes", "items", "holdReason", "note"}
            if set(body) - allowed or not body.get("warehouseType"):
                raise InventoryApiError("新增停补名单请求无效")
            items = body.get("items") if "items" in body else body.get("skuCodes")
            return _replay_write(
                request,
                principal,
                lambda: (
                    bulk_hold.add_holds(
                        warehouse_type=str(body["warehouseType"]),
                        shop_name=str(body.get("shopName") or ""),
                        items=items,
                        hold_reason=str(body.get("holdReason") or "manual_hold"),
                        note=str(body.get("note") or ""),
                        actor_email=actor,
                    ),
                    201,
                ),
            )

        if request.method == "PATCH":
            if body.get("action") == "release":
                if set(body) - {"action", "ids", "warehouseType", "shopName", "skuCodes"}:
                    raise InventoryApiError("移出停补名单请求无效")
                return _replay_write(
                    request,
                    principal,
                    lambda: (
                        bulk_hold.release_holds(
                            hold_ids=body.get("ids"),
                            warehouse_type=body.get("warehouseType") if isinstance(body.get("warehouseType"), str) else None,
                            shop_name=body.get("shopName") if isinstance(body.get("shopName"), str) else None,
                            sku_codes=body.get("skuCodes"),
                            actor_email=actor,
                        ),
                        200,
                    ),
                )
            if set(body) != {"id", "note"}:
                raise InventoryApiError("更新停补备注请求无效")
            return _replay_write(
                request,
                principal,
                lambda: (
                    bulk_hold.update_hold_note(
                        body.get("id"),  # type: ignore[arg-type]
                        body.get("note"),  # type: ignore[arg-type]
                        actor,
                    ),
                    200,
                ),
            )

        # DELETE
        if set(body) - {"ids", "warehouseType", "shopName", "skuCodes"}:
            raise InventoryApiError("删除停补名单请求无效")
        return _replay_write(
            request,
            principal,
            lambda: (
                bulk_hold.release_holds(
                    hold_ids=body.get("ids"),
                    warehouse_type=body.get("warehouseType") if isinstance(body.get("warehouseType"), str) else None,
                    shop_name=body.get("shopName") if isinstance(body.get("shopName"), str) else None,
                    sku_codes=body.get("skuCodes"),
                    actor_email=actor,
                ),
                200,
            ),
        )
    except Exception as error:
        return _error(error, "停补名单处理失败")


@require_POST
def bulk_hold_age_lock(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request) if request.body else {}
        if set(body) - {"autoLock", "ageRows", "warehouseType", "shopName"}:
            raise InventoryApiError("库龄锁仓检查请求无效")
        auto_lock = body.get("autoLock", True)
        if not isinstance(auto_lock, bool):
            raise InventoryApiError("autoLock 必须是布尔值")
        age_rows = body.get("ageRows")
        if age_rows is not None and not isinstance(age_rows, list):
            raise InventoryApiError("ageRows 必须是数组")
        return _replay_write(
            request,
            principal,
            lambda: (
                bulk_hold.evaluate_age_locks_and_warnings(
                    age_rows,
                    auto_lock=auto_lock,
                    actor_email=principal.email.strip().lower(),
                    warehouse_type_default=str(body.get("warehouseType") or "own_warehouse"),
                    shop_name=str(body.get("shopName") or ""),
                ),
                200,
            ),
        )
    except Exception as error:
        return _error(error, "库龄锁仓与预警检查失败")


@require_http_methods(["GET", "POST"])
def replenishment_summary_view(request: HttpRequest) -> JsonResponse:
    try:
        if request.method == "GET":
            _principal(request, {"viewer", "analyst", "operator", "admin"})
            _unknown(request, {"asOfDate"}, "09:15 备货汇总")
            as_of_raw = _one(request, "asOfDate")
            as_of = None
            if as_of_raw is not None:
                try:
                    as_of = date.fromisoformat(as_of_raw)
                except ValueError as err:
                    raise InventoryApiError("asOfDate 必须是 YYYY-MM-DD") from err
            payload, revision = _consistent_read(
                lambda: build_0915_replenishment_summary(as_of_date=as_of, auto_lock_age=False)
            )
            return _json(payload, revision=revision)

        principal = _principal(request, {"operator", "admin"})
        body = _body(request) if request.body else {}
        if set(body) - {"asOfDate", "autoLockAge"}:
            raise InventoryApiError("09:15 备货汇总请求无效")
        as_of = _body_date(body, "asOfDate", "asOfDate")
        auto_lock_age = body.get("autoLockAge", True)
        if not isinstance(auto_lock_age, bool):
            raise InventoryApiError("autoLockAge 必须是布尔值")
        return _replay_write(
            request,
            principal,
            lambda: (
                build_0915_replenishment_summary(
                    as_of_date=as_of,
                    auto_lock_age=auto_lock_age,
                    actor_email=principal.email.strip().lower(),
                ),
                200,
            ),
        )
    except Exception as error:
        return _error(error, "09:15 备货汇总计算失败")


@require_GET
def replenishment_write_receipt(request: HttpRequest) -> JsonResponse:
    """What this writer recorded for AI-confirmed writes; reads only, never re-runs one."""
    try:
        _principal(request, {"operator", "admin"})
        _unknown(request, {"requestId"}, "写请求回执查询")
        request_ids = request.GET.getlist("requestId")
        if not 1 <= len(request_ids) <= 50 or not all(AI_WRITE_REQUEST_ID_RE.fullmatch(value) for value in request_ids):
            raise InventoryApiError("写请求标识无效")
        rows = InventoryWriteRequestReceipt.objects.filter(request_id__in=request_ids)
        return _json({"receipts": {
            row.request_id: {
                "status": row.status,
                "responseStatus": row.response_status,
                "response": row.response_payload if row.status == "completed" else None,
            }
            for row in rows
        }})
    except Exception as error:
        return _error(error, "写请求回执查询失败")


@require_POST
def replenishment_dispatch_confirm(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"operator", "admin"})
        body = _body(request)
        allowed = {
            "asOfDate",
            "planIds",
            "items",
            "sourceBatchId",
            "payloadSha256",
            "expectedSha256",
            "dryRun",
            "syncDingTalk",
            "notifyGroup",
            "skipFreshnessCheck",
            "targetGroupName",
            "robotName",
        }
        if set(body) - allowed:
            raise InventoryApiError("备货派单确认请求包含未知字段")
        return _replay_write(
            request,
            principal,
            lambda: (
                commit_confirmed_dispatch_plans(body, principal.email.strip().lower()),
                200,
            ),
        )
    except Exception as error:
        return _error(error, "备货派单确认执行失败")


@require_GET
def purchase_sheet_view(request: HttpRequest) -> JsonResponse:
    """Step 6-3: Read-only supplier-grouped purchase sheet (never mutates plans)."""
    try:
        from .purchase_sheet import build_purchase_sheet
        principal = _principal(request, {"operator", "admin"}, require_unrestricted=True)
        _unknown(request, {"supplier", "warehouse"}, "采购清单汇总")
        options: dict[str, object] = {}
        supplier = _one(request, "supplier")
        if supplier:
            options["supplier"] = supplier
        warehouse = _one(request, "warehouse")
        if warehouse:
            options["warehouse"] = warehouse
        payload, revision = _consistent_read(lambda: build_purchase_sheet(principal, options))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "采购清单汇总生成失败")
