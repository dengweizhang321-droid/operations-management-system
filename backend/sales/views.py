from __future__ import annotations

import logging
import hashlib
import json
import re
from collections.abc import Callable
from functools import lru_cache
from threading import Lock

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .auth import PrincipalEnvelopeError, verify_principal
from .category import get_category_analysis, get_category_detail
from .cost_visibility import apply_cost_visibility, assert_cost_sort_allowed
from .detail import drilldown
from .consumers import execute_consumer_query, parse_consumer_body
from . import subdivisions
from .subdivision_analysis import get_subdivision_analysis
from .subdivision_mapping import get_product_subdivisions
from .netshop_periods import NetshopPeriodsError
from .query import (
    SalesAccessError,
    SalesRequestError,
    parse_outlets,
    parse_product_queries,
    resolve_product_codes,
    revision_token,
    selected_values,
)
from .summary import dashboard_projection, get_sales_summary
from .calculation_cache import context_identity
from .summary import _today


logger = logging.getLogger(__name__)


class SalesRevisionChangedError(Exception):
    pass


@lru_cache(maxsize=1024)
def _read_cache_lock(cache_key: str) -> Lock:
    """One in-process computation per revision/query identity.

    The local production service intentionally runs one Waitress process with
    multiple threads, so this prevents a cold long-range query from being
    recomputed concurrently after a restart or revision change.
    """

    return Lock()


def _first(query, key: str, default: str | None = None) -> str | None:
    """Match URLSearchParams.get(): public edge routes use the first value."""
    values = query.getlist(key)
    return values[0] if values else default


def _cache_identity(request: HttpRequest, principal) -> str:
    material = json.dumps(
        {
            "path": request.path,
            "query": request.META.get("QUERY_STRING", ""),
            "email": principal.email.lower() if getattr(principal, "store_keys", ()) else "",
            "role": principal.role,
            "scope": principal.scope,
            "canViewCost": bool(getattr(principal, "can_view_cost", True)),
            "pages": list(getattr(principal, "pages", ())),
            "context": context_identity(principal),
            "businessDay": _today(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _subdivision_cache_identity(request: HttpRequest, principal) -> str:
    # The page response depends on the editable subdivision layer; read its digest on
    # every request so an edit is visible immediately despite the shared HTTP cache.
    return f"{_cache_identity(request, principal)}:{subdivisions.config_digest()}"


def _consistent_read(loader: Callable[[], object], cache_identity: str | Callable[[], str]) -> tuple[object, str, str]:
    """Retry once when a multi-query response straddles a migration commit."""
    for _attempt in range(2):
        before = revision_token()
        identity = cache_identity() if callable(cache_identity) else cache_identity
        identity_matches = lambda: not callable(cache_identity) or cache_identity() == identity
        if connection.in_atomic_block or (connection.connection is not None and not connection.get_autocommit()):
            payload = loader()
            after = revision_token()
            if before == after and identity_matches():
                return payload, after, "bypass_transaction"
            continue
        cache_key = f"teruisi:sales-read:v2:{before}:{identity}"
        payload = cache.get(cache_key)
        if payload is not None:
            after = revision_token()
            if before == after and identity_matches():
                return payload, after, "hit"
            continue
        with _read_cache_lock(cache_key):
            # The leading request may have populated the cache while this
            # thread waited. Re-read the revision before trusting that value.
            locked_before = revision_token()
            if locked_before != before or not identity_matches():
                continue
            payload = cache.get(cache_key)
            cache_status = "hit" if payload is not None else "miss"
            if payload is None:
                payload = loader()
            after = revision_token()
            if before == after and identity_matches():
                if cache_status == "miss" and settings.SALES_READ_CACHE_SECONDS > 0:
                    cache.set(cache_key, payload, timeout=settings.SALES_READ_CACHE_SECONDS)
                return payload, after, cache_status
    raise SalesRevisionChangedError("销售数据版本持续变化，请稍后重试。")


def _bounded_integer(raw: str | None, fallback: int, label: str, maximum: int) -> int:
    if raw is None or raw == "":
        return fallback
    try:
        value = int(raw)
    except ValueError as error:
        raise SalesRequestError(f"{label} 必须为正整数") from error
    if value < 1 or value > maximum:
        raise SalesRequestError(f"{label} 必须为 1 到 {maximum} 的整数")
    return value


def _json(payload: object, status: int = 200, *, revision: str | None = None, extra_headers: dict[str, str] | None = None) -> JsonResponse:
    response = JsonResponse(payload, status=status, safe=not isinstance(payload, list), json_dumps_params={"ensure_ascii": False})
    response["Cache-Control"] = "no-store"
    if 200 <= status < 300 and revision is not None:
        response["X-Sales-Data-Revision"] = revision
        response["X-Sales-Source-Revision"] = revision
    for name, value in (extra_headers or {}).items():
        response[name] = value
    return response


def _handle(view: Callable[[HttpRequest], JsonResponse], request: HttpRequest) -> JsonResponse:
    try:
        return view(request)
    except PrincipalEnvelopeError as error:
        return _json({"error": str(error), "code": error.code}, error.status)
    except SalesAccessError as error:
        return _json({"error": str(error), "code": "access_denied"}, 403)
    except SalesRequestError as error:
        return _json({"error": str(error), "code": "invalid_request"}, 400)
    except NetshopPeriodsError as error:
        return _json({"error": str(error), "code": error.code}, error.status)
    except SalesRevisionChangedError as error:
        return _json(
            {"error": str(error), "code": "sales_overview_revision_changed"},
            503,
            extra_headers={"Retry-After": "1"},
        )
    except Exception:
        logger.exception("Unhandled sales API error")
        return _json({"error": "读取销售分析失败。", "code": "internal_error"}, 500)


def _principal(request: HttpRequest, *, store_page: str | None = None):
    principal = verify_principal(request, store_page=store_page)
    if principal.role not in {"viewer", "analyst", "operator", "admin"}:
        raise PrincipalEnvelopeError("当前角色无权访问", status=403, code="insufficient_role")
    return principal


def _assert_sales_store_filters(principal, request: HttpRequest, params: dict[str, object]) -> None:
    if not principal.store_keys:
        return
    from access_control.store_scope import StoreScopeError, resolve_principal_stores
    try:
        stores = resolve_principal_stores(principal.store_keys)
    except StoreScopeError as error:
        raise SalesAccessError(str(error)) from error
    allowed_platforms = {s.platform for s in stores}
    allowed_channels = {s.sales_channel for s in stores}
    allowed_shops = (
        {(s.platform, s.sales_channel) for s in stores}
        | {(s.platform, s.netshop_shop_name) for s in stores}
        | {(s.platform, s.sales_shop_name) for s in stores if s.sales_shop_name}
    )
    # Reject raw whitespace/case/foreign variants before splitting/trimming.
    for raw_key in ("channel", "channels"):
        for raw in request.GET.getlist(raw_key):
            if raw not in allowed_channels:
                raise SalesAccessError("请求包含当前账号无权读取的渠道")
    for raw_key in ("platform", "platforms"):
        for raw in request.GET.getlist(raw_key):
            if raw not in allowed_platforms:
                raise SalesAccessError("请求包含当前账号无权读取的平台")
    for raw_key in ("outlet", "outlets"):
        for raw in request.GET.getlist(raw_key):
            if raw.count("\x1f") != 1:
                raise SalesAccessError("请求包含无效或无权读取的店铺")
            plat, shop = raw.split("\x1f", 1)
            if (plat, shop) not in allowed_shops:
                raise SalesAccessError("请求包含当前账号无权读取的店铺")
    if any(ch not in allowed_channels for ch in params.get("channels", [])):
        raise SalesAccessError("请求包含当前账号无权读取的渠道")
    if any(p not in allowed_platforms for p in params.get("platforms", [])):
        raise SalesAccessError("请求包含当前账号无权读取的平台")
    if any((o["platform"], o["shop"]) not in allowed_shops for o in params.get("outlets", [])):
        raise SalesAccessError("请求包含当前账号无权读取的店铺")


@require_POST
def consumer_query(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        # Check operation before parsing full body so invalid/empty bodies still fail closed with 403.
        op_peek: str | None = None
        try:
            raw_obj = json.loads(inner.body.decode("utf-8")) if inner.body else None
            if isinstance(raw_obj, dict) and isinstance(raw_obj.get("operation"), str):
                op_peek = raw_obj["operation"]
        except (UnicodeDecodeError, json.JSONDecodeError):
            op_peek = None
        if op_peek in {"freshness", "netshop_product_metrics", "netshop_periods_v1"}:
            principal = _principal(inner, store_page=("product-performance", "store-panorama"))
        else:
            principal = _principal(inner)
        consumer_request = parse_consumer_body(inner)
        op = consumer_request["operation"]
        if op == "netshop_periods_v1":
            # A cache hit must never skip this operation's live actor fence.
            payload = execute_consumer_query(principal, consumer_request)
            return _json({"operation": op, "data": payload},
                         revision=payload["sourceRevisions"][0]["revision"],
                         extra_headers={"X-Sales-Overview-Cache": "bypass_owned_periods_v1"})
        body_identity = hashlib.sha256(inner.body).hexdigest()
        payload, stable_revision, cache_status = _consistent_read(
            lambda: execute_consumer_query(principal, consumer_request),
            lambda: f"{_cache_identity(inner, principal)}:{body_identity}",
        )
        return _json(
            {"operation": op, "data": payload},
            revision=stable_revision,
            extra_headers={"X-Sales-Overview-Cache": cache_status},
        )

    return _handle(execute, request)


@require_GET
def summary(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        principal = _principal(inner)
        if principal.scope is not None:
            raise SalesAccessError("销售汇总仅支持未受限数据范围账号")
        views = inner.GET.getlist("view")
        if len(views) > 1:
            raise SalesRequestError("view 参数不能重复。")
        requested_view = views[0] if views else None
        if requested_view not in {None, "dashboard", "core"}:
            raise SalesRequestError("view 必须是 dashboard 或 core。")
        revisions = inner.GET.getlist("expectedRevision")
        if len(revisions) > 1 or (revisions and (len(revisions[0]) > 128 or not re.fullmatch(r"\d+:\d+", revisions[0]))):
            raise SalesRequestError("expectedRevision 无效。")
        if revisions and revision_token() != revisions[0]:
            return _json({"error": "销售版本已变化，请重新读取核心指标。", "code": "sales_revision_changed"}, 409)
        product_queries = parse_product_queries([*inner.GET.getlist("productQuery"), _first(inner.GET, "productCodes", "") or ""])
        categories = selected_values(inner.GET, "categories", "category", label="品类")
        platforms = selected_values(inner.GET, "platforms", "platform", label="平台")
        outlet_values = selected_values(inner.GET, "outlet", "outlets", label="outlet")
        outlets = parse_outlets(outlet_values)
        payload, stable_revision, cache_status = _consistent_read(lambda: get_sales_summary(
                range_name=_first(inner.GET, "range", "month") or "month",
                projection=requested_view or "full",
                start_date=_first(inner.GET, "startDate"),
                end_date=_first(inner.GET, "endDate"),
                product_queries=product_queries,
                product_codes=resolve_product_codes(product_queries),
                platforms=platforms,
                shop=_first(inner.GET, "shop"),
                outlets=outlets,
                categories=categories,
                principal=principal,
                include_shop_trend=_first(inner.GET, "includeOutletTrend") == "1",
            ), lambda: _cache_identity(inner, principal))
        if revisions and stable_revision != revisions[0]:
            return _json({"error": "销售版本已变化，请重新读取核心指标。", "code": "sales_revision_changed"}, 409)
        if requested_view == "dashboard":
            payload = dashboard_projection(payload)
        return _json(payload, revision=stable_revision, extra_headers={"X-Sales-Overview-Cache": cache_status})

    return _handle(execute, request)


def _category_common(request: HttpRequest) -> tuple[object, dict[str, object]]:
    principal = _principal(request, store_page="sales-category")
    start_date = _first(request.GET, "startDate", "") or ""
    end_date = _first(request.GET, "endDate", "") or ""
    product_queries = parse_product_queries([*request.GET.getlist("productQuery"), *request.GET.getlist("productQueries")])
    outlet_values = selected_values(request.GET, "outlet", "outlets", label="outlet")
    params: dict[str, object] = {
        "startDate": start_date,
        "endDate": end_date,
        "channels": selected_values(request.GET, "channel", "channels", label="channel"),
        "platforms": selected_values(request.GET, "platform", "platforms", label="platform"),
        "outlets": parse_outlets(outlet_values),
        "productQueries": product_queries,
        "productCodes": [],
    }
    _assert_sales_store_filters(principal, request, params)
    return principal, params


@require_GET
def category_analysis(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        principal, params = _category_common(inner)
        granularity = _first(inner.GET, "granularity", "day") or "day"
        sort_by = _first(inner.GET, "sortBy", "netSalesCents") or "netSalesCents"
        direction = _first(inner.GET, "direction", "desc") or "desc"
        if direction not in {"asc", "desc"}:
            raise SalesRequestError("direction 必须是 asc 或 desc")
        assert_cost_sort_allowed(sort_by, principal)
        params.update(
            {
                "level": _bounded_integer(_first(inner.GET, "level"), 1, "level", 3),
                "brands": selected_values(inner.GET, "brand", "brands", label="brand"),
                "categories": selected_values(inner.GET, "category", "categories", label="category"),
                "rangeName": _first(inner.GET, "range"),
                "granularity": granularity,
                "sortBy": sort_by,
                "direction": direction,
                "page": _bounded_integer(_first(inner.GET, "page"), 1, "page", 10_000),
                "pageSize": _bounded_integer(_first(inner.GET, "pageSize"), 20, "pageSize", 100),
            }
        )
        payload, stable_revision, _cache_status = _consistent_read(lambda: get_category_analysis(
            {**params, "productCodes": resolve_product_codes(params["productQueries"], principal)}, principal
        ), lambda: _cache_identity(inner, principal))
        return _json(payload, revision=stable_revision)

    return _handle(execute, request)


@require_GET
def category_detail(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        principal, params = _category_common(inner)
        params["category"] = _first(inner.GET, "category", "") or ""
        params.update(_detail_options(inner))
        payload, stable_revision, _cache_status = _consistent_read(lambda: get_category_detail(
            {**params, "productCodes": resolve_product_codes(params["productQueries"], principal)}, principal
        ), lambda: _cache_identity(inner, principal))
        return _json(payload, revision=stable_revision)

    return _handle(execute, request)


def _detail_options(request):
    mode = _first(request.GET, "identityMode", "category")
    if mode not in {"category", "summary"}:
        raise SalesRequestError("identityMode 无效")
    range_name = _first(request.GET, "range")
    if range_name and range_name not in {"today", "yesterday", "last7", "last15", "last30", "month", "quarter", "custom"}:
        raise SalesRequestError("range 无效")
    return {"identityMode": mode, "rangeName": range_name,
            "previousStartDate": _first(request.GET, "previousStartDate"),
            "previousEndDate": _first(request.GET, "previousEndDate"),
            "categories": selected_values(request.GET, "scopeCategory", label="scopeCategory")}


@require_GET
def shop_detail(request: HttpRequest) -> JsonResponse:
    def execute(inner):
        principal, params = _category_common(inner)
        params.update(_detail_options(inner))
        for field in ("targetPlatform", "targetShop"):
            value = _first(inner.GET, field, "") or ""
            if not value or len(value) > 200 or "\x1f" in value:
                raise SalesRequestError(f"{field} 不能为空且不能超过 200 字")
            params[field] = value
        if principal.store_keys:
            from access_control.store_scope import resolve_principal_stores
            stores = resolve_principal_stores(principal.store_keys)
            allowed_targets = (
                {(s.platform, s.sales_channel) for s in stores}
                | {(s.platform, s.netshop_shop_name) for s in stores}
                | {(s.platform, s.sales_shop_name) for s in stores if s.sales_shop_name}
            )
            if (params["targetPlatform"], params["targetShop"]) not in allowed_targets:
                raise SalesAccessError("请求包含当前账号无权读取的店铺")
        payload, revision, _ = _consistent_read(lambda: apply_cost_visibility({
            "range": {"startDate": params["startDate"], "endDate": params["endDate"], "timezone": "Asia/Shanghai"},
            "platform": params["targetPlatform"], "shop": params["targetShop"],
            **drilldown({**params, "productCodes": resolve_product_codes(params["productQueries"], principal)}, principal),
        }, principal), lambda: _cache_identity(inner, principal))
        return _json(payload, revision=revision)
    return _handle(execute, request)


@require_GET
def category_subdivisions(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        principal, params = _category_common(inner)
        direction = _first(inner.GET, "direction", "desc") or "desc"
        if direction not in {"asc", "desc"}:
            raise SalesRequestError("direction 必须是 asc 或 desc")
        params.update(
            {
                # granularity is accepted but ignored (the trend is always daily), so cached old pages keep working.
                "majorCategory": (_first(inner.GET, "majorCategory", "") or "").strip(),
                "level": (_first(inner.GET, "level", "leaf") or "leaf").strip(),
                "rangeName": _first(inner.GET, "range"),
                "sortBy": _first(inner.GET, "sortBy", "netSalesCents") or "netSalesCents",
                "direction": direction,
                "page": _bounded_integer(_first(inner.GET, "page"), 1, "page", 10_000),
                "pageSize": _bounded_integer(_first(inner.GET, "pageSize"), 20, "pageSize", 100),
            }
        )
        if len(params["majorCategory"]) > 40:
            raise SalesRequestError("majorCategory 不能超过 40 字")
        assert_cost_sort_allowed(params["sortBy"], principal)
        payload, stable_revision, _cache_status = _consistent_read(lambda: get_subdivision_analysis(
            {**params, "productCodes": resolve_product_codes(params["productQueries"], principal)}, principal
        ), lambda: _subdivision_cache_identity(inner, principal))
        return _json(payload, revision=stable_revision)

    return _handle(execute, request)


@require_GET
def product_subdivisions(request: HttpRequest) -> JsonResponse:
    def execute(inner: HttpRequest) -> JsonResponse:
        principal = _principal(inner)
        params = {
            "q": _first(inner.GET, "q", "") or "",
            "subdivision": _first(inner.GET, "subdivision", "") or "",
            "parent": _first(inner.GET, "parent", "") or "",
            "majorCategory": (_first(inner.GET, "majorCategory", "") or "").strip(),
            "status": _first(inner.GET, "status", "all") or "all",
            "page": _bounded_integer(_first(inner.GET, "page"), 1, "page", 10_000),
            "pageSize": _bounded_integer(_first(inner.GET, "pageSize"), 20, "pageSize", 100),
        }
        payload, stable_revision, _cache_status = _consistent_read(
            lambda: get_product_subdivisions(params, principal), lambda: _subdivision_cache_identity(inner, principal)
        )
        return _json(payload, revision=stable_revision)

    return _handle(execute, request)


@require_GET
def analysis_options(request):
    from django.http import HttpResponse
    from . import analysis_options as service
    from .analysis_options_contract import canonical
    from .analysis_options_projection import OptionsError
    if settings.DJANGO_PROCESS_ROLE not in {"reader", "development"}:
        return _json({"code":"not_found", "error":"Not found"},status=404)
    try:
        principal=verify_principal(request)
        query,cursor=service.validate_request(request.GET)
        value=service.read_page(principal,query,cursor)
        response=HttpResponse(canonical(value),content_type="application/json",status=200)
        response["Cache-Control"]="no-store"
        response["X-Sales-Data-Revision"]=value["revision"]
        response["X-Sales-Source-Revision"]=value["revision"]
        return response
    except PrincipalEnvelopeError as error:
        return _json({"code":error.code,"error":str(error)},status=error.status)
    except OptionsError as error:
        return _json({"code":error.code,"error":str(error)},status=error.status)
