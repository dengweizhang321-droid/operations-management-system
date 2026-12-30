from __future__ import annotations

from sales.import_record_query import list_records, records_requested

import hashlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from datetime import date, timedelta

from django.core.management.base import CommandError
from django.db import connection, transaction, OperationalError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from sales.auth import Principal, PrincipalEnvelopeError, verify_principal

from .errors import NetshopApiError
from .asset_uploads import execute_asset_upload_action
from .consumers import execute_consumer_query, validate_consumer_request
from .import_service import import_netshop_payload, list_import_batches
from .models import NetshopPromotionShopDaily, NetshopWriteRequestReceipt
from .promotion_diagnostic import SHOP_NAME as PROMOTION_DIAGNOSTIC_SHOP, SUPPORTED_SHOPS as PROMOTION_DIAGNOSTIC_SHOPS, read_promotion_diagnostic
from .query import (
    MAX_DAYS,
    MAX_PAGE,
    MAX_PAGE_SIZE,
    MAX_PROMOTION_PAGE_SIZE,
    normalize_allowed_jd_product_image_url,
    normalize_platforms,
    overview as read_overview,
    parse_outlets,
    period,
    positive,
    product_catalog,
    product_image_metadata,
    product_performance as read_product_performance,
    promotion_items as read_promotion_items,
    promotion_overview as read_promotion_overview,
    promotion_performance as read_promotion_performance,
    revision_value,
    verify_jd_product_image_reference as read_verify_jd_product_image_reference,
)


logger = logging.getLogger(__name__)
SUPPORTED_PLATFORMS = ("京东", "天猫")


@require_GET
def analysis_options(request: HttpRequest) -> JsonResponse:
    from .analysis_options import read_page, validate_request
    try:
        principal = _principal(request, {"admin"})
        query, cursor = validate_request(request.GET)
        payload = read_page(principal, query, cursor)
        return _json(payload, revision=payload["revision"])
    except Exception as error:
        return _error(error, "经营分析来源选项读取失败")


@require_GET
def analysis_records(request: HttpRequest) -> JsonResponse:
    from .analysis import read_page, validate_request
    try:
        principal = _principal(request, {"admin"})
        if principal.scope is not None:
            raise NetshopApiError("第一阶段分析明细仅向无范围限制管理员开放", code="access_denied", status=403)
        spec, limit, cursor = validate_request(request.GET)
        payload = read_page(spec, limit, cursor)
        return _json(payload, revision=payload["sourceRevision"])
    except Exception as error:
        return _error(error, "经营分析数据读取失败")


@require_GET
def insights_context(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict, enforce_netshop_store_scope, read_context, validate_context
    try:
        principal = _principal(request, store_page=("store-panorama", "product-performance", "promotion"))
        bound_get = bind_store_querydict(principal, request.GET)
        spec = validate_context(bound_get)
        platforms = _platforms(principal, spec["platforms"])
        eff_platforms, eff_outlets = enforce_netshop_store_scope(principal, platforms, spec["outlets"])
        spec = {**spec, "platforms": eff_platforms, "outlets": eff_outlets}
        payload = read_context(principal, spec)
        return _json(payload, revision=payload["sourceRevisions"][0]["revision"])
    except Exception as error:
        return _error(error, "共享网店上下文读取失败")


@require_GET
def promotion_insights(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict
    from .promotion_insights import read_promotion_insights
    try:
        principal = _principal(request, store_page="promotion")
        bound_get = bind_store_querydict(principal, request.GET)
        payload = read_promotion_insights(principal, bound_get)
        revision = next(item["revision"] for item in payload["context"]["sourceRevisions"]
                        if item["domain"] == "netshop" and item["kind"] == "owning_revision")
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "推广经营分析读取失败")


@require_GET
def promotion_insights_detail(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict
    from .promotion_insights import read_promotion_detail
    try:
        principal = _principal(request, store_page="promotion")
        bound_get = bind_store_querydict(principal, request.GET)
        payload = read_promotion_detail(principal, bound_get)
        revision = next(item["revision"] for item in payload["context"]["sourceRevisions"]
                        if item["domain"] == "netshop" and item["kind"] == "owning_revision")
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "推广经营详情读取失败")


@require_GET
def store_panorama(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict
    from .store_panorama import read_store_panorama
    try:
        principal = _principal(request, store_page="store-panorama")
        bound_get = bind_store_querydict(principal, request.GET)
        payload = read_store_panorama(principal, bound_get)
        revision = next(item["revision"] for item in payload["context"]["sourceRevisions"]
                        if item["domain"] == "netshop" and item["kind"] == "owning_revision")
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "店铺全景读取失败")


@require_GET
def cs_manager(request: HttpRequest) -> JsonResponse:
    from .cs_manager import read_cs_manager, validate_cs_manager_query
    from .insights_common import authorized_stores
    try:
        principal = _principal(request, store_page="cs-manager")
        _platforms(principal, ["京东"])
        stores = authorized_stores(principal)
        allowed_shop_names: set[str] | None = None
        if stores is not None:
            allowed_shop_names = {s.netshop_shop_name for s in stores if s.platform == "京东"}
            if not allowed_shop_names:
                raise NetshopApiError("当前账号没有可读取的京东店铺", code="access_denied", status=403)
            raw_shop = request.GET.get("shop")
            if raw_shop is not None and raw_shop != "" and raw_shop not in allowed_shop_names:
                raise NetshopApiError("请求包含当前账号无权读取的店铺", code="access_denied", status=403)
        spec = validate_cs_manager_query(request.GET)
        payload, revision = _consistent_read(lambda: read_cs_manager(spec, allowed_stores=allowed_shop_names))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "客服管家读取失败")


@require_GET
def hot_keywords(request: HttpRequest) -> JsonResponse:
    from .hot_keywords import read_hot_keywords, validate_hot_keywords_query
    try:
        principal = _principal(request)
        _platforms(principal, ["京东"])
        spec = validate_hot_keywords_query(request.GET)
        payload, revision = _consistent_read(lambda: read_hot_keywords(spec))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "热门关键词读取失败")


@require_GET
def sku_keyword_ranks(request: HttpRequest) -> JsonResponse:
    from .keyword_ranks import (
        read_shop_keyword_ranks_directory,
        read_sku_keyword_ranks,
        validate_shop_keyword_ranks_query,
        validate_sku_keyword_ranks_query,
    )
    try:
        principal = _principal(request)
        _platforms(principal, ["京东"])
        if request.GET.get("mode") == "shop":
            spec = validate_shop_keyword_ranks_query(request.GET)
            payload, revision = _consistent_read(
                lambda: read_shop_keyword_ranks_directory(spec["shop"], spec["endDate"])
            )
            return _json(payload, revision=revision)
        spec = validate_sku_keyword_ranks_query(request.GET)
        payload, revision = _consistent_read(lambda: {"ranks": read_sku_keyword_ranks(spec["shop"], spec["skuId"], spec["endDate"])})
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "关键词搜索排名读取失败")


@require_GET
def b2b_summary(request: HttpRequest) -> JsonResponse:
    from .b2b_summary import read_b2b_summary, validate_b2b_summary_query
    try:
        principal = _principal(request)
        _platforms(principal, ["京东"])
        spec = validate_b2b_summary_query(request.GET)
        payload, revision = _consistent_read(lambda: read_b2b_summary(principal, spec))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "企业购汇总读取失败")


@require_GET
def netshop_freshness(request: HttpRequest) -> JsonResponse:
    from .b2b_summary import read_netshop_freshness
    try:
        principal = _principal(request)
        requested = request.GET.getlist("platform")
        allowed = _platforms(principal, requested or list(SUPPORTED_PLATFORMS))
        payload, revision = _consistent_read(lambda: read_netshop_freshness(principal, allowed))
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "网店数据截至日读取失败")


@require_GET
def comparison_insights(request: HttpRequest) -> JsonResponse:
    from .comparison_insights import read_comparison_insights
    started = time.perf_counter()
    try:
        principal = _principal(request)
        payload = read_comparison_insights(principal, request.GET)
        revision = next(item["revision"] for item in payload["currentContext"]["sourceRevisions"]
                        if item["domain"] == "netshop" and item["kind"] == "owning_revision")
        return _json(payload, revision=revision, timing=f"django;dur={(time.perf_counter() - started) * 1000.0:.1f}")
    except Exception as error:
        return _error(error, "店铺与平台对比读取失败")


@require_GET
def product_insights(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict, enforce_netshop_store_scope
    from .product_insights import read_product_insights, validate_product_query
    started = time.perf_counter()
    try:
        principal = _principal(request, store_page="product-performance")
        bound_get = bind_store_querydict(principal, request.GET)
        spec = validate_product_query(bound_get)
        platforms = _platforms(principal, spec["platforms"])
        eff_platforms, eff_outlets = enforce_netshop_store_scope(principal, platforms, spec["outlets"])
        spec = {**spec, "platforms": eff_platforms, "outlets": eff_outlets}
        payload = read_product_insights(principal, spec)
        return _json(payload, revision=payload["context"]["sourceRevisions"][0]["revision"], timing=f"django;dur={(time.perf_counter() - started) * 1000.0:.1f}")
    except Exception as error:
        return _error(error, "商品经营分析读取失败")


@require_GET
def product_insights_detail(request: HttpRequest) -> JsonResponse:
    from .insights_common import bind_store_querydict, enforce_netshop_store_scope
    from .product_insights import read_product_detail, validate_product_query
    started = time.perf_counter()
    try:
        principal = _principal(request, store_page="product-performance")
        bound_get = bind_store_querydict(principal, request.GET)
        spec = validate_product_query(bound_get, detail=True)
        platforms = _platforms(principal, spec["platforms"])
        eff_platforms, eff_outlets = enforce_netshop_store_scope(principal, platforms, spec["outlets"])
        spec = {**spec, "platforms": eff_platforms, "outlets": eff_outlets}
        payload = read_product_detail(principal, spec)
        return _json(payload, revision=payload["context"]["sourceRevisions"][0]["revision"], timing=f"django;dur={(time.perf_counter() - started) * 1000.0:.1f}")
    except Exception as error:
        return _error(error, "商品经营详情读取失败")


@require_GET
def jd_sku_erp_lookup(request: HttpRequest) -> JsonResponse:
    from .insights_common import require_supported_scope
    from .jd_sku_erp_lookup import (
        NOTES,
        PLATFORM,
        _combo_result,
        _goods_result,
        read_jd_sku_erp_lookup,
        validate_lookup_query,
    )
    from .shop_goods_mapping import load_shop_goods_index
    try:
        principal = _principal(request)
        require_supported_scope(principal)
        _platforms(principal, ["京东"])
        shop_name = request.GET.get("shopName")
        spec = validate_lookup_query(request.GET.getlist("skuId"), shop_name)
        payload = read_jd_sku_erp_lookup(spec)
        if request.GET.get("includeShopGoods") == "1":
            shop_goods_index = load_shop_goods_index()
            if shop_goods_index is not None:
                if payload.get("status") == "no_master_snapshot":
                    enriched_results = []
                    for sid in spec["skuIds"]:  # type: ignore[union-attr]
                        mapped = shop_goods_index.resolve(
                            platform=PLATFORM,
                            shop_name=spec["shopName"] or "",  # type: ignore[arg-type]
                            sku_id=sid,
                            spu_id=sid,
                        )
                        erp_code = str(mapped["erpProductCode"]) if mapped["status"] == "verified" and mapped["erpProductCode"] else ""
                        base_item = {"skuId": sid, "shopName": spec["shopName"], "platform": PLATFORM, "masterSnapshot": None}
                        if erp_code:
                            goods = _goods_result(erp_code)
                            if goods is not None:
                                enriched_results.append({**base_item, **goods[0], "note": NOTES["goods"]})
                                continue
                            combo = _combo_result(erp_code)
                            if combo is not None:
                                enriched_results.append({**base_item, **combo, "note": NOTES["combo"]})
                                continue
                            enriched_results.append({**base_item, "status": "not_found_in_erp", "merchantCode": erp_code, "note": NOTES["not_found_in_erp"]})
                        else:
                            enriched_results.append({**base_item, "status": "sku_not_in_master", "note": NOTES["sku_not_in_master"]})
                    payload = {**payload, "status": "complete", "results": enriched_results}
                elif isinstance(payload.get("results"), list):
                    patched_results = []
                    for item in payload["results"]:  # type: ignore[union-attr]
                        if isinstance(item, dict) and item.get("status") == "sku_not_in_master":
                            sid = str(item.get("skuId") or "")
                            mapped = shop_goods_index.resolve(
                                platform=PLATFORM,
                                shop_name=str(item.get("shopName") or ""),
                                sku_id=sid,
                                spu_id=sid,
                            )
                            erp_code = str(mapped["erpProductCode"]) if mapped["status"] == "verified" and mapped["erpProductCode"] else ""
                            if erp_code:
                                goods = _goods_result(erp_code)
                                if goods is not None:
                                    patched_results.append({**item, **goods[0], "note": NOTES["goods"]})
                                    continue
                                combo = _combo_result(erp_code)
                                if combo is not None:
                                    patched_results.append({**item, **combo, "note": NOTES["combo"]})
                                    continue
                        patched_results.append(item)
                    payload = {**payload, "results": patched_results}
        return _json(payload, revision=payload["sourceRevision"])
    except Exception as error:
        return _error(error, "京东SKU对应ERP货品查询失败")


@require_GET
def sku_attributes(request: HttpRequest) -> JsonResponse:
    from .insights_common import require_supported_scope
    from .sku_attributes import read_sku_attributes, validate_sku_attributes_query
    try:
        principal = _principal(request)
        require_supported_scope(principal)
        spec = validate_sku_attributes_query(
            sku_ids=request.GET.getlist("skuId"),
            spu_ids=request.GET.getlist("spuId"),
            q=request.GET.get("q"),
            platform=request.GET.get("platform"),
            shop_name=request.GET.get("shopName"),
            limit=request.GET.get("limit"),
        )
        requested_platforms = [spec["platform"]] if spec["platform"] else ["京东", "天猫"]
        allowed_platforms = _platforms(principal, requested_platforms)
        payload = read_sku_attributes(spec, allowed_platforms)
        return _json(payload, revision=payload["sourceRevision"])
    except Exception as error:
        return _error(error, "网店商品原始属性查询失败")


def _json(
    payload: object,
    status: int = 200,
    *,
    revision: str | None = None,
    replayed: bool = False,
    timing: str | None = None,
) -> JsonResponse:
    response = JsonResponse(
        payload,
        status=status,
        safe=not isinstance(payload, list),
        json_dumps_params={"ensure_ascii": False},
    )
    response["Cache-Control"] = "no-store"
    if revision is not None and 200 <= status < 300:
        response["X-Netshop-Data-Revision"] = revision
    if replayed:
        response["X-Teruisi-Write-Replay"] = "1"
    if timing:
        response["Server-Timing"] = timing
    return response


def _principal(request: HttpRequest, roles: set[str] | None = None, *, store_page: str | tuple[str, ...] | None = None) -> Principal:
    principal = verify_principal(request, store_page=store_page)
    if roles is not None and principal.role not in roles:
        raise PrincipalEnvelopeError(
            "当前角色无权访问", status=403, code="insufficient_role"
        )
    return principal


def _error(error: Exception, fallback: str, *, import_shape: bool = False) -> JsonResponse:
    if isinstance(error, PrincipalEnvelopeError):
        return _json({"error": str(error), "code": error.code}, error.status)
    if isinstance(error, NetshopApiError):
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
    cause = error.__cause__
    if (not import_shape and isinstance(error, OperationalError)
            and getattr(cause, "sqlstate", None) == "57014"
            and "statement timeout" in str(cause)):
        # Return a bounded reason, never the database message or query text.
        logger.warning("Netshop query exceeded statement timeout")
        return _json({"error": "当前范围查询超时，请稍后重新读取。",
                      "code": "source_not_ready"}, 503)
    logger.exception("Unhandled netshop API error")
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
        raise NetshopApiError("Django 网店写入只接受 JSON 规范化契约", status=415)
    try:
        def strict_object(pairs):
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise NetshopApiError("请求 JSON 包含重复字段")
                result[key] = value
            return result

        payload = json.loads(request.body.decode("utf-8"), object_pairs_hook=strict_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise NetshopApiError("请求内容不是有效 JSON") from error
    if not isinstance(payload, dict):
        raise NetshopApiError("请求内容必须是 JSON 对象")
    return payload


def _platforms(principal: Principal, requested: Sequence[str]) -> list[str]:
    from .insights_common import authorized_stores
    stores = authorized_stores(principal)
    if stores is not None:
        allowed = {store.platform for store in stores if store.platform in SUPPORTED_PLATFORMS}
        if not allowed:
            raise NetshopApiError("当前账号没有可读取的网店平台范围", code="access_denied", status=403)
        if any(item not in allowed for item in requested):
            raise NetshopApiError("请求包含当前账号无权读取的网店平台", code="access_denied", status=403)
        return normalize_platforms(requested) or sorted(allowed)
    normalized = normalize_platforms(requested)
    if principal.scope is None:
        return normalized
    allowed = {
        value.strip()
        for value in principal.scope["platforms"]
        if value.strip() in SUPPORTED_PLATFORMS
    }
    if not allowed:
        raise NetshopApiError("当前账号没有可读取的网店平台范围", code="access_denied", status=403)
    if any(item not in allowed for item in normalized):
        raise NetshopApiError("请求包含当前账号无权读取的网店平台", code="access_denied", status=403)
    return normalized or sorted(allowed)


def _outlets(request: HttpRequest, platforms: Sequence[str], principal: Principal | None = None) -> list[dict[str, str]]:
    if request.GET.getlist("shop"):
        raise NetshopApiError("店铺筛选必须使用 outlet 平台与店铺复合键")
    raw_outlets = request.GET.getlist("outlet")
    if principal is not None:
        from .insights_common import enforce_netshop_store_scope, enforce_raw_outlet_params
        enforce_raw_outlet_params(principal, raw_outlets)
        parsed = parse_outlets(raw_outlets, platforms)
        _eff_platforms, eff_outlets = enforce_netshop_store_scope(principal, platforms, parsed)
        return eff_outlets
    return parse_outlets(raw_outlets, platforms)


def _single(values: Sequence[str], fallback: str, allowed: set[str], label: str) -> str:
    if not values:
        return fallback
    if len(values) != 1 or values[0] not in allowed:
        raise NetshopApiError(f"{label} 参数无效或重复")
    return values[0]


def _snapshot(values: Sequence[str], *, required: bool, allowed: bool = True) -> str | None:
    if not values:
        if required:
            raise NetshopApiError("page 视图必须提供 snapshotToken")
        return None
    if not allowed:
        raise NetshopApiError("只有 page 视图可以提供 snapshotToken")
    if len(values) != 1 or not re_full_hex(values[0]):
        raise NetshopApiError("snapshotToken 必须是唯一的 64 位十六进制版本令牌")
    return values[0].lower()


def re_full_hex(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdefABCDEF" for char in value)


def _consistent_read(loader: Callable[[], dict[str, object]]) -> tuple[dict[str, object], str]:
    for _attempt in range(2):
        before = revision_value()
        payload = loader()
        after = revision_value()
        if before == after:
            return payload, after
    raise NetshopApiError(
        "网店数据版本持续变化，请稍后重试",
        code="service_unavailable",
        status=503,
    )


def _lock_request_id(request_id: str) -> None:
    if connection.vendor != "postgresql":
        return
    digest = hashlib.sha256(f"netshop-write-receipt\n{request_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _replay_fenced_write(
    request: HttpRequest,
    principal: Principal,
    callback: Callable[[], tuple[dict[str, object], int]],
) -> JsonResponse:
    request_id = request.headers.get("X-Teruisi-Request-Id", "").strip()
    body_digest = request.headers.get("X-Teruisi-Content-SHA256", "").strip().lower()
    query_digest = hashlib.sha256(request.META.get("QUERY_STRING", "").encode()).hexdigest()
    def same_binding(receipt: NetshopWriteRequestReceipt) -> bool:
        return (
            receipt.body_sha256 == body_digest
            and receipt.query_sha256 == query_digest
            and receipt.method == request.method
            and receipt.path == request.path
            and receipt.actor_email == principal.email.strip().lower()
        )

    # Persist the processing receipt before entering the domain transaction.
    # This keeps a failed domain-attempt audit from being rolled back with the
    # request receipt and lets a response-loss retry reconcile idempotently.
    with transaction.atomic():
        _lock_request_id(request_id)
        receipt = NetshopWriteRequestReceipt.objects.select_for_update().filter(
            request_id=request_id
        ).first()
        if receipt:
            if not same_binding(receipt):
                raise NetshopApiError(
                    "内部请求标识已绑定其他网店写入",
                    code="version_conflict",
                    status=409,
                )
            if receipt.status == "completed":
                return _json(receipt.response_payload, receipt.response_status, replayed=True)
            stale_before = timezone.now() - timedelta(minutes=5)
            if receipt.created_at > stale_before:
                raise NetshopApiError("相同网店请求仍在处理中", code="conflict", status=409)
            receipt.delete()
        NetshopWriteRequestReceipt.objects.create(
            request_id=request_id,
            body_sha256=body_digest,
            query_sha256=query_digest,
            method=request.method,
            path=request.path,
            actor_email=principal.email.strip().lower(),
        )

    try:
        payload, status = callback()
    except Exception:
        # A failed callback must leave its domain audit committed but should
        # not strand this request id forever. A concurrent request remains
        # fenced by the same advisory lock and exact binding check.
        with transaction.atomic():
            _lock_request_id(request_id)
            NetshopWriteRequestReceipt.objects.filter(
                request_id=request_id, status="processing"
            ).delete()
        raise

    with transaction.atomic():
        _lock_request_id(request_id)
        receipt = NetshopWriteRequestReceipt.objects.select_for_update().filter(
            request_id=request_id
        ).first()
        if receipt is None or not same_binding(receipt) or receipt.status != "processing":
            raise NetshopApiError(
                "网店写入请求回执所有权已失效",
                code="version_conflict",
                status=409,
            )
        receipt.status = "completed"
        receipt.response_status = status
        receipt.response_payload = payload
        receipt.completed_at = timezone.now()
        receipt.save()
        return _json(payload, status)


@require_http_methods(["GET", "POST"])
def imports(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        if request.method == "GET":
            if records_requested(request.GET):
                if principal.scope is not None:
                    raise NetshopApiError("联合运行记录仅支持无数据范围限制的身份", code="access_denied", status=403)
                payload, revision = _consistent_read(lambda: list_records("netshop", request.GET, NetshopApiError))
                return _json(payload, revision=revision)
            page = positive(request.GET.get("page"), 1, "page", MAX_PAGE)
            page_size = positive(
                request.GET.get("pageSize") or request.GET.get("limit"),
                20,
                "pageSize",
                MAX_PAGE_SIZE,
            )
            platforms = _platforms(principal, request.GET.getlist("platform"))
            payload, revision = _consistent_read(
                lambda: list_import_batches(
                    page=page,
                    page_size=page_size,
                    ids=request.GET.getlist("batchId"),
                    sources=request.GET.getlist("source"),
                    platforms=platforms,
                    shops=request.GET.getlist("shop"),
                )
            )
            return _json(payload, revision=revision)
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            result = import_netshop_payload(payload, principal.email)
            return result, 201 if result.get("status") == "imported" else 200 if result.get("ok") else 422

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "网店数据导入失败", import_shape=request.method == "POST")


@require_POST
def asset_uploads(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            return execute_asset_upload_action(payload), 200

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "天猫 SPU 商品图上传会话处理失败", import_shape=True)


@require_POST
def consumers(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request)
        consumer_request = validate_consumer_request(_body(request))
        payload, revision = _consistent_read(
            lambda: {
                "operation": consumer_request["operation"],
                "data": execute_consumer_query(principal, consumer_request),
            }
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店消费数据失败")


@require_GET
def overview(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request)
        platforms = _platforms(principal, request.GET.getlist("platform"))
        shop_values = request.GET.getlist("shop")
        if len(shop_values) > 1:
            raise NetshopApiError("shop 参数不能重复")
        shop = shop_values[0].strip() if shop_values else None
        payload, revision = _consistent_read(
            lambda: read_overview(shop=shop, platforms=platforms)
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店概览失败")


@require_GET
def products(request: HttpRequest) -> JsonResponse:
    try:
        from .catalog_filters import validate_catalog_filters
        principal = _principal(request, store_page="product-performance")
        catalog_filters = validate_catalog_filters(request.GET)
        view = _single(request.GET.getlist("view"), "full", {"full", "page"}, "view")
        snapshot = _snapshot(
            request.GET.getlist("snapshotToken"), required=view == "page", allowed=view == "page"
        )
        page = positive(request.GET.get("page"), 1, "page", MAX_PAGE)
        page_size = positive(request.GET.get("pageSize"), 50, "pageSize", MAX_PAGE_SIZE)
        platforms = _platforms(principal, request.GET.getlist("platform"))
        outlets = _outlets(request, platforms, principal)
        sales_period = period(request.GET.get("startDate"), request.GET.get("endDate"))
        payload, revision = _consistent_read(
            lambda: product_catalog(
                principal,
                query=(request.GET.get("q") or "").strip(),
                page=page,
                page_size=page_size,
                platforms=platforms,
                outlets=outlets,
                sales_period=sales_period,
                view=view,
                expected_snapshot_token=snapshot,
                catalog_filters=catalog_filters,
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店货品数据失败")


@require_GET
def product_performance(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, store_page="product-performance")
        dimension = _single(request.GET.getlist("dimension"), "sku", {"sku", "spu"}, "dimension")
        view = _single(
            request.GET.getlist("view"), "full", {"summary", "full", "page", "identities"}, "view"
        )
        snapshot = _snapshot(
            request.GET.getlist("snapshotToken"), required=view == "page", allowed=view == "page"
        )
        page = positive(request.GET.get("page"), 1, "page", MAX_PAGE)
        page_size = positive(request.GET.get("pageSize"), 50, "pageSize", MAX_PAGE_SIZE)
        platforms = _platforms(principal, request.GET.getlist("platform"))
        if dimension == "sku" and any(item != "京东" for item in platforms):
            raise NetshopApiError("SKU 商品日数据仅支持京东平台")
        outlets = _outlets(request, platforms, principal)
        requested_period = period(request.GET.get("startDate"), request.GET.get("endDate"))
        identities = []
        source_revision = None
        actor = None
        if view == "identities":
            from .insights_common import parse_identities, require_supported_scope, actor_fence
            actor = actor_fence(principal)
            require_supported_scope(principal)
            allowed = {"dimension", "view", "platform", "outlet", "startDate", "endDate", "identity", "sourceRevision"}
            if set(request.GET)-allowed or any(len(request.GET.getlist(k)) != 1 for k in request.GET if k not in {"platform", "outlet", "identity"}):
                raise NetshopApiError("精确配对包含未知或重复参数")
            if requested_period is None:
                raise NetshopApiError("精确配对必须提供日期")
            identities = parse_identities(request.GET.getlist("identity"), dimension, platforms, outlets)
            source_revision = request.GET.get("sourceRevision")
            if not source_revision or len(source_revision) > 100:
                raise NetshopApiError("精确配对须提供来源版本")
        elif request.GET.getlist("identity") or request.GET.getlist("sourceRevision"):
            raise NetshopApiError("只有identities视图接受精确配对参数")
        payload, revision = _consistent_read(
            lambda: read_product_performance(
                dimension=dimension,
                query=(request.GET.get("q") or "").strip(),
                page=page,
                page_size=page_size,
                platforms=platforms,
                outlets=outlets,
                requested_period=requested_period,
                view=view,
                expected_snapshot_token=snapshot,
                identities=identities,
                expected_source_revision=source_revision,
            )
        )
        if view == "full":
            allowed = ["京东"] if dimension == "sku" else list(SUPPORTED_PLATFORMS)
            payload["platforms"] = [item for item in allowed if not platforms or item in platforms]
        if actor is not None and actor_fence(principal) != actor:
            raise NetshopApiError("精确配对期间账号权限版本已变化", code="access_denied", status=403)
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店商品日数据失败")


def _promotion_inputs(request: HttpRequest, principal: Principal):
    platforms = _platforms(principal, request.GET.getlist("platform"))
    if not request.GET.getlist("platform") and not principal.store_keys:
        raise NetshopApiError("推广聚合查询必须显式提供 platform")
    outlets = _outlets(request, platforms, principal)
    requested_period = period(
        request.GET.get("startDate"), request.GET.get("endDate"), required=True
    )
    assert requested_period is not None
    return platforms, outlets, requested_period


@require_GET
def promotion_overview(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, store_page="promotion")
        platforms, outlets, requested_period = _promotion_inputs(request, principal)
        snapshots = request.GET.getlist("snapshotToken")
        expected = _snapshot(snapshots, required=False, allowed=True)
        payload, revision = _consistent_read(
            lambda: read_promotion_overview(
                platforms=platforms,
                outlets=outlets,
                requested_period=requested_period,
                expected_snapshot_token=expected,
                restrict_filter_options=bool(principal.store_keys),
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店推广概览失败")


@require_GET
def promotion_diagnostic(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, {"admin"})
        if request.GET.getlist("platform") != ["京东"]:
            raise NetshopApiError("推广诊断必须指定唯一京东平台")
        _platforms(principal, ["京东"])
        outlets = _outlets(request, ["京东"])
        if len(outlets) != 1 or outlets[0].get("platform") != "京东" or outlets[0].get("shopName") not in PROMOTION_DIAGNOSTIC_SHOPS:
            raise NetshopApiError("推广诊断必须指定唯一授权店铺的 outlet 复合键")
        shop_name = str(outlets[0]["shopName"])
        if len(request.GET.getlist("startDate")) != 1 or len(request.GET.getlist("endDate")) != 1:
            raise NetshopApiError("推广诊断必须指定唯一的起止日期")
        requested_period = period(request.GET["startDate"], request.GET["endDate"], required=True)
        assert requested_period is not None
        if requested_period["days"] > 31:
            raise NetshopApiError("推广诊断单次最多查询 31 个完整自然日")
        payload, revision = _consistent_read(
            lambda: read_promotion_diagnostic(
                start_date=str(requested_period["startDate"]),
                end_date=str(requested_period["endDate"]),
                source_revision=revision_value(),
                shop_name=shop_name,
            )
        )
        payload["sourceRevision"] = revision
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取京东推广诊断失败")


@require_GET
def promotion_items(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, store_page="promotion")
        platforms, outlets, requested_period = _promotion_inputs(request, principal)
        page = positive(request.GET.get("page"), 1, "page", MAX_PAGE)
        page_size = positive(
            request.GET.get("pageSize"), 20, "pageSize", MAX_PROMOTION_PAGE_SIZE
        )
        payload, revision = _consistent_read(
            lambda: read_promotion_items(
                query=(request.GET.get("q") or "").strip(),
                page=page,
                page_size=page_size,
                platforms=platforms,
                outlets=outlets,
                requested_period=requested_period,
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店推广商品失败")


@require_GET
def promotion_performance(request: HttpRequest) -> JsonResponse:
    try:
        principal = _principal(request, store_page="promotion")
        requested = request.GET.getlist("platform")
        platforms = _platforms(principal, requested)
        if not platforms:
            platforms = list(SUPPORTED_PLATFORMS)
        outlets = _outlets(request, platforms, principal)
        requested_period = period(request.GET.get("startDate"), request.GET.get("endDate"))
        if requested_period is None:
            scope = NetshopPromotionShopDaily.objects.filter(platform__in=platforms)
            if outlets:
                from django.db.models import Q
                outlet_q = Q()
                for outlet in outlets:
                    outlet_q |= Q(platform=outlet["platform"], shop_name=outlet["shopName"])
                scope = scope.filter(outlet_q)
            latest = scope.order_by("-business_date").values_list("business_date", flat=True).first()
            if latest:
                end = date.fromisoformat(latest)
                start = max(end - timedelta(days=MAX_DAYS - 1), date(1900, 1, 1))
                requested_period = period(start.isoformat(), end.isoformat(), required=True)
            else:
                raise NetshopApiError("推广聚合尚无可查询日期", code="service_unavailable", status=503)
        page = positive(request.GET.get("page"), 1, "page", MAX_PAGE)
        page_size = positive(
            request.GET.get("pageSize"), 20, "pageSize", MAX_PROMOTION_PAGE_SIZE
        )
        payload, revision = _consistent_read(
            lambda: read_promotion_performance(
                query=(request.GET.get("q") or "").strip(),
                page=page,
                page_size=page_size,
                platforms=platforms,
                outlets=outlets,
                requested_period=requested_period,
                restrict_filter_options=bool(principal.store_keys),
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店推广数据失败")


@require_GET
def product_image(request: HttpRequest, content_hash: str) -> JsonResponse:
    from .insights_common import require_supported_scope

    try:
        principal = _principal(request)
        require_supported_scope(principal)
        raw_platforms = _platforms(principal, ())
        effective_platforms = raw_platforms or list(SUPPORTED_PLATFORMS)
        outlets = _outlets(request, effective_platforms, principal)
        payload, revision = _consistent_read(
            lambda: {
                "item": product_image_metadata(
                    content_hash, effective_platforms, outlets=outlets
                )
            }
        )
        if payload["item"] is None:
            return _json({"error": "Not found", "code": "not_found"}, 404)
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店商品图片元数据失败")


@require_GET
def verify_jd_product_image_reference(request: HttpRequest) -> JsonResponse:
    from .insights_common import require_supported_scope

    try:
        principal = _principal(request)
        require_supported_scope(principal)
        _platforms(principal, ["京东"])
        outlets = _outlets(request, ["京东"], principal)
        allowed_params = {"imageUrl", "outlet"}
        if set(request.GET) - allowed_params:
            raise NetshopApiError(
                "京东商品参考图核验包含未知查询参数",
                code="invalid_request",
                status=400,
            )
        image_urls = request.GET.getlist("imageUrl")
        if len(image_urls) != 1:
            raise NetshopApiError(
                "京东商品参考图链接无效",
                code="invalid_request",
                status=400,
            )
        normalized_url = normalize_allowed_jd_product_image_url(image_urls[0].strip())
        if not normalized_url:
            raise NetshopApiError(
                "京东商品参考图链接无效",
                code="invalid_request",
                status=400,
            )
        payload, revision = _consistent_read(
            lambda: {
                "item": read_verify_jd_product_image_reference(
                    normalized_url, outlets=outlets
                )
            }
        )
        if payload["item"] is None:
            return _json({"error": "Not found", "code": "not_found"}, 404)
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "核验京东商品参考图归属失败")


@require_GET
def store_overview(request: HttpRequest) -> JsonResponse:
    from .store_overview import validate, read
    started = time.perf_counter()
    try:
        principal = _principal(request)
        spec = validate(request.GET)
        _platforms(principal, [spec["platform"]])
        payload = read(principal, spec)
        return _json(payload, revision=payload["sourceRevisions"]["netshop"], timing=f"django;dur={(time.perf_counter() - started) * 1000.0:.1f}")
    except Exception as error:
        return _error(error, "读取网店均衡总览失败")


@require_GET
def exclusions(request: HttpRequest) -> JsonResponse:
    from .exclusions import list_exclusions

    try:
        principal = _principal(request)
        raw_platform = (request.GET.get("platform") or "").strip()
        platforms = _platforms(principal, [raw_platform] if raw_platform else [])
        if raw_platform and raw_platform not in platforms:
            raise NetshopApiError("当前账号无权读取该平台剔除记录", code="access_denied", status=403)
        effective_platforms = platforms if (platforms or principal.scope is not None) else list(SUPPORTED_PLATFORMS)
        shop_name = (request.GET.get("shopName") or "").strip() or None
        business_date = (request.GET.get("businessDate") or "").strip() or None
        status = (request.GET.get("status") or "").strip() or None
        limit = positive(request.GET.get("limit"), 100, "limit", 500)
        payload, revision = _consistent_read(
            lambda: list_exclusions(
                platform=raw_platform or None,
                platforms=effective_platforms,
                shop_name=shop_name,
                business_date=business_date,
                status=status,
                limit=limit,
            )
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取网店异常剔除记录失败")


def _require_unscoped(principal: Principal) -> None:
    if principal.scope is not None:
        raise NetshopApiError(
            "当前网店管控操作仅向无数据范围限制的授权账号开放",
            code="access_denied",
            status=403,
        )


@require_POST
def exclusions_propose(request: HttpRequest) -> JsonResponse:
    from .exclusions import propose_exclusion_draft

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request)
        return _json(propose_exclusion_draft(payload), 200)
    except Exception as error:
        return _error(error, "生成网店异常剔除草稿失败")


@require_POST
def exclusions_scan(request: HttpRequest) -> JsonResponse:
    from .exclusions import scan_exclusion_candidates

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request) if request.body else {}
        return _replay_fenced_write(
            request,
            principal,
            lambda: (scan_exclusion_candidates(payload, principal), 200),
        )
    except Exception as error:
        return _error(error, "扫描吉客云特殊标记与刷刷仓异常单失败")


@require_POST
def exclusions_confirm(request: HttpRequest) -> JsonResponse:
    from .exclusions import apply_exclusion_confirmed, revert_exclusion

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            if payload.get("action") == "revert":
                return revert_exclusion(payload, principal.email), 200
            return apply_exclusion_confirmed(payload, principal.email), 200

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "执行网店异常剔除确认失败")


@require_GET
def jzt_status(request: HttpRequest) -> JsonResponse:
    from .jzt_autopilot import read_jzt_status

    try:
        principal = _principal(request)
        _platforms(principal, ["京东"])
        shop_name = (request.GET.get("shopName") or "").strip() or None
        limit = positive(request.GET.get("limit"), 20, "limit", 50)
        payload, revision = _consistent_read(
            lambda: read_jzt_status(shop_name=shop_name, limit=limit)
        )
        return _json(payload, revision=revision)
    except Exception as error:
        return _error(error, "读取京准通托管状态失败")


@require_POST
def jzt_config(request: HttpRequest) -> JsonResponse:
    from .jzt_autopilot import requires_admin_for_jzt_config, upsert_jzt_config

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request) if request.body else {}
        if requires_admin_for_jzt_config(payload) and principal.role != "admin":
            raise NetshopApiError(
                "修改京准通风控参数（enabled、dryRun=False、熔断阈值/窗口、日预算上限或目标毛利率）仅限无数据范围限制的管理员（admin）执行",
                code="access_denied",
                status=403,
            )

        def execute() -> tuple[dict[str, object], int]:
            return (
                upsert_jzt_config(
                    payload,
                    principal.email,
                    role=principal.role,
                    scope=principal.scope,
                ),
                200,
            )

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "配置京准通托管开关失败")


@require_POST
def jzt_confirm(request: HttpRequest) -> JsonResponse:
    from .jzt_autopilot import confirm_jzt_action

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            return (
                confirm_jzt_action(
                    payload,
                    principal.email,
                    role=principal.role,
                    scope=principal.scope,
                ),
                200,
            )

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "执行京准通托管确认失败")


@require_POST
def jzt_patrol(request: HttpRequest) -> JsonResponse:
    from .jzt_autopilot import run_daily_patrol

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request)

        def execute() -> tuple[dict[str, object], int]:
            shop_name = str(payload.get("shopName") or "").strip() or None
            as_of_raw = payload.get("asOf")
            as_of_date = date.fromisoformat(str(as_of_raw)) if as_of_raw else None
            dry_run_val = payload.get("dryRun")
            if dry_run_val is not None and not isinstance(dry_run_val, bool):
                raise NetshopApiError("dryRun 必须是布尔值", code="invalid_request", status=400)
            result = run_daily_patrol(
                shop_name=shop_name,
                as_of=as_of_date,
                dry_run=dry_run_val,
            )
            return result, 200

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "执行京准通每日巡检失败")


@require_POST
def weekly_report_archive(request: HttpRequest) -> JsonResponse:
    from .weekly_report import archive_monday_weekly_report

    try:
        principal = _principal(request, {"operator", "admin"})
        _require_unscoped(principal)
        payload = _body(request)
        allowed_keys = {"shop", "shops", "platform", "end", "weeksCount", "dryRun", "folderId"}
        if set(payload) - allowed_keys:
            raise NetshopApiError("网店周报归档请求包含未知字段", code="invalid_request", status=400)

        def execute() -> tuple[dict[str, object], int]:
            shop = str(payload.get("shop") or "").strip() or None
            shops_raw = payload.get("shops")
            if shops_raw is not None and (
                not isinstance(shops_raw, list) or any(not isinstance(item, str) for item in shops_raw)
            ):
                raise NetshopApiError("shops 必须是字符串数组", code="invalid_request", status=400)
            platform = str(payload.get("platform") or "").strip() or None
            end_val = str(payload.get("end") or "").strip() or None
            weeks_raw = payload.get("weeksCount")
            if weeks_raw is None:
                weeks_count = 12
            elif isinstance(weeks_raw, bool) or not isinstance(weeks_raw, int) or not 1 <= weeks_raw <= 52:
                raise NetshopApiError("weeksCount 必须是 1 到 52 的整数", code="invalid_request", status=400)
            else:
                weeks_count = weeks_raw
            dry_run = payload.get("dryRun", False)
            if not isinstance(dry_run, bool):
                raise NetshopApiError("dryRun 必须是布尔值", code="invalid_request", status=400)
            folder_id = str(payload.get("folderId") or "").strip() or None
            try:
                raw_result = archive_monday_weekly_report(
                    shop,
                    shops=shops_raw,
                    platform=platform,
                    end=end_val,
                    weeks_count=weeks_count,
                    dry_run=dry_run,
                    folder_id=folder_id,
                )
            except CommandError as err:
                msg = str(err)
                is_validation = any(
                    kw in msg for kw in ("不存在", "参数", "权限", "无权", "无效", "folder", "parent")
                )
                raise NetshopApiError(
                    msg,
                    code="drive_upload_invalid" if is_validation else "drive_upload_failed",
                    status=422 if is_validation else 502,
                ) from err
            except ValueError as err:
                raise NetshopApiError(str(err), code="invalid_request", status=400) from err
            clean_result = json.loads(
                json.dumps(
                    raw_result,
                    ensure_ascii=False,
                    default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v),
                )
            )
            return clean_result, 200

        return _replay_fenced_write(request, principal, execute)
    except Exception as error:
        return _error(error, "执行网店周报归档失败")
