"""Bounded, operation-specific sales readers for other backend domains.

This module intentionally exposes no SQL-shaped input.  Every accepted JSON
field is validated here and mapped to a fixed ORM query over the PostgreSQL
sales projection.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable

from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    Exists,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.functions import (
    Abs,
    Coalesce,
    Concat,
    ExtractMonth,
    ExtractYear,
    Lower,
    NullIf,
    Replace,
    Substr,
    Trim,
)
from django.http import HttpRequest

from .auth import Principal
from .models import PRICE_ADJUSTMENT_PRODUCT_CODE, SalesImportBatch, SalesOrderLine
from .query import (
    SalesAccessError,
    SalesRequestError,
    _apply_principal_scope,
    binary_text_key,
    parse_product_queries,
    resolve_product_codes,
)
from .summary import SALES_RANGES, get_sales_summary


CONSUMER_OPERATIONS = frozenset(
    {
        "analysis_records",
        "netshop_periods_v1",
        "freshness",
        "summary",
        "inventory_demand",
        "inventory_arrival_outflows",
        "inventory_inbound_windows",
        "product_performance",
        "customer_service_products",
        "netshop_product_metrics",
        "market_product_metrics",
        "order_search",
        "import_batch_search",
        "category_options",
        "finance_shop_monthly",
        "daily_sales_report",
        "link_check_summary",
    }
)
CONSUMER_BODY_MAX_BYTES = 512 * 1024
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YEAR_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
JSON_CONTENT_TYPE_RE = re.compile(
    r"^(?:application/json|application/[a-z0-9.+-]+\+json)(?:\s*;|$)", re.I
)
SPECIAL_PRODUCT_NAME = "补差价专用"
SELF_OPERATED_JD_SHOP = "志高商用厨电自营旗舰店"
SELF_OPERATED_JD_ALIASES = (
    "志高商用厨电自营旗舰店",
    "志高商用厨电京东自营旗舰店",
)
SELF_OPERATED_JD_CHANNELS = (
    "京东-志高商用厨电自营旗舰店",
    "志高商用厨电京东自营旗舰店",
)


def _duplicate_safe_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _reject_json_constant(_value: str) -> object:
    raise ValueError("non-finite JSON number")


def parse_consumer_body(request: HttpRequest) -> dict[str, object]:
    if request.META.get("QUERY_STRING", ""):
        raise SalesRequestError("消费者查询不接受 URL 查询参数")
    content_type = request.headers.get("Content-Type", "")
    if not JSON_CONTENT_TYPE_RE.match(content_type):
        raise SalesRequestError("消费者查询只接受 application/json")
    raw = request.body
    if not raw or len(raw) > CONSUMER_BODY_MAX_BYTES:
        raise SalesRequestError("消费者查询正文为空或超出 512 KiB 上限")
    try:
        payload: Any = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_duplicate_safe_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise SalesRequestError("消费者查询 JSON 无效") from error
    if not isinstance(payload, dict):
        raise SalesRequestError("消费者查询正文必须是 JSON 对象")
    return validate_consumer_request(payload)


def _shape(
    value: object,
    *,
    allowed: set[str],
    required: set[str],
    label: str,
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SalesRequestError(f"{label} 必须是对象")
    keys = set(value)
    if not required.issubset(keys) or not keys.issubset(allowed):
        raise SalesRequestError(f"{label} 字段不完整或包含未知字段")
    return value


def _text(
    value: object,
    *,
    label: str,
    maximum: int,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise SalesRequestError(f"{label} 必须是字符串")
    normalized = value.strip()
    if (not normalized and not allow_empty) or len(normalized) > maximum:
        raise SalesRequestError(f"{label} 为空或超过 {maximum} 字")
    return normalized


def _optional_text(
    payload: dict[str, object], key: str, *, maximum: int, nullable: bool = False
) -> str | None:
    if key not in payload:
        return None
    value = payload[key]
    if value is None and nullable:
        return None
    return _text(value, label=key, maximum=maximum)


def _integer(
    payload: dict[str, object], key: str, *, default: int | None, maximum: int
) -> int:
    if key not in payload:
        if default is None:
            raise SalesRequestError(f"{key} 是必填字段")
        return default
    value = payload[key]
    if type(value) is not int or value < 1 or value > maximum:
        raise SalesRequestError(f"{key} 必须是 1 到 {maximum} 的整数")
    return value


def _date(value: object, label: str) -> str:
    if not isinstance(value, str) or not ISO_DATE_RE.fullmatch(value):
        raise SalesRequestError(f"{label} 必须是 YYYY-MM-DD 日期")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise SalesRequestError(f"{label} 必须是有效日期") from error


def _date_value(
    payload: dict[str, object], key: str, *, required: bool, nullable: bool = False
) -> str | None:
    if key not in payload:
        if required:
            raise SalesRequestError(f"{key} 是必填字段")
        return None
    value = payload[key]
    if value is None and nullable:
        return None
    return _date(value, key)


def _exclusive_range(
    payload: dict[str, object], *, required: bool, maximum_days: int = 730
) -> tuple[str | None, str | None]:
    start = _date_value(payload, "startDate", required=required, nullable=not required)
    end = _date_value(payload, "endDate", required=required, nullable=not required)
    if (start is None) != (end is None):
        raise SalesRequestError("startDate 与 endDate 必须同时提供或同时为空")
    if start is not None and end is not None:
        start_value = date.fromisoformat(start)
        end_value = date.fromisoformat(end)
        if start_value >= end_value:
            raise SalesRequestError("左闭右开日期要求 startDate 早于 endDate")
        if (end_value - start_value).days > maximum_days:
            raise SalesRequestError(f"日期跨度不能超过 {maximum_days} 天")
    return start, end


def _strings(
    payload: dict[str, object],
    key: str,
    *,
    maximum_items: int,
    maximum_length: int,
    required: bool = False,
    nullable: bool = False,
) -> list[str] | None:
    if key not in payload:
        if required:
            raise SalesRequestError(f"{key} 是必填字段")
        return None if nullable else []
    value = payload[key]
    if value is None and nullable:
        return None
    if not isinstance(value, list) or len(value) > maximum_items:
        raise SalesRequestError(f"{key} 必须是最多 {maximum_items} 项的数组")
    normalized: list[str] = []
    for item in value:
        normalized.append(
            _text(item, label=f"{key} 项", maximum=maximum_length)
        )
    return list(dict.fromkeys(normalized))


def _outlet(value: object, label: str) -> dict[str, object]:
    item = _shape(
        value,
        allowed={"platform", "shopName", "channel"},
        required={"platform", "shopName"},
        label=label,
    )
    channel = item.get("channel")
    if channel is not None:
        channel = _text(channel, label=f"{label}.channel", maximum=100)
    return {
        "platform": _text(item["platform"], label=f"{label}.platform", maximum=100),
        "shopName": _text(item["shopName"], label=f"{label}.shopName", maximum=100),
        "channel": channel,
    }


def _outlets(
    payload: dict[str, object], key: str, *, maximum_items: int
) -> list[dict[str, object]]:
    if key not in payload:
        return []
    value = payload[key]
    if not isinstance(value, list) or len(value) > maximum_items:
        raise SalesRequestError(f"{key} 必须是最多 {maximum_items} 项的数组")
    normalized = [_outlet(item, f"{key}[{index}]") for index, item in enumerate(value)]
    return list(
        {
            (item["platform"], item["shopName"], item["channel"]): item
            for item in normalized
        }.values()
    )


def _resolved_outlets(
    payload: dict[str, object], key: str, *, products: bool, maximum_items: int
) -> list[dict[str, object]]:
    value = payload.get(key)
    if not isinstance(value, list) or len(value) > maximum_items:
        raise SalesRequestError(f"{key} 必须是最多 {maximum_items} 项的数组")
    required = {"platform", "canonicalShopName", "rawShopName"}
    if products:
        required.add("salesProductCode")
    allowed = required | {"rawChannel"}
    rows: list[dict[str, object]] = []
    for index, raw in enumerate(value):
        item = _shape(raw, allowed=allowed, required=required, label=f"{key}[{index}]")
        row: dict[str, object] = {
            "platform": _text(item["platform"], label=f"{key}.platform", maximum=100),
            "canonicalShopName": _text(
                item["canonicalShopName"], label=f"{key}.canonicalShopName", maximum=100
            ),
            "rawShopName": _text(
                item["rawShopName"], label=f"{key}.rawShopName", maximum=100
            ),
            "rawChannel": None,
        }
        if item.get("rawChannel") is not None:
            row["rawChannel"] = _text(
                item["rawChannel"], label=f"{key}.rawChannel", maximum=100
            )
        if products:
            row["salesProductCode"] = _text(
                item["salesProductCode"], label=f"{key}.salesProductCode", maximum=200
            )
        rows.append(row)
    identity_keys = (
        ("platform", "canonicalShopName", "rawShopName", "rawChannel", "salesProductCode")
        if products
        else ("platform", "canonicalShopName", "rawShopName", "rawChannel")
    )
    return list({tuple(row[key] for key in identity_keys): row for row in rows}.values())


def validate_consumer_request(payload: dict[str, object]) -> dict[str, object]:
    operation = payload.get("operation")
    if operation == "netshop_periods_v1":
        from .netshop_periods import validate_netshop_periods
        return validate_netshop_periods(payload)
    if operation == "analysis_records":
        from .analysis import validate
        return validate(payload)
    if not isinstance(operation, str) or operation not in CONSUMER_OPERATIONS:
        raise SalesRequestError("operation 不在固定消费者查询清单中")
    allowed: dict[str, set[str]] = {
        "freshness": {"operation"},
        "summary": {
            "operation", "range", "startDate", "endDate", "productQueries",
            "platforms", "outlets", "categories",
        },
        "inventory_demand": {"operation", "startDate", "endDate", "productCodes", "limit"},
        "inventory_arrival_outflows": {
            "operation", "warehouse", "productCodes", "startDate", "endDate", "limit",
        },
        "inventory_inbound_windows": {"operation", "asOfDate", "productCodes", "limit"},
        "product_performance": {
            "operation", "startDate", "endDate", "platforms", "outlets",
            "productCodes", "limit", "includeBounds",
        },
        "customer_service_products": {"operation", "onlineSpecCodes", "categories", "limit"},
        "netshop_product_metrics": {
            "operation", "identities", "outletScopes", "startDate", "endDate", "allowedChannels",
        },
        "market_product_metrics": {"operation", "productCodes", "startDate", "endDate"},
        "order_search": {"operation", "query", "page", "pageSize"},
        "import_batch_search": {"operation", "query", "page", "pageSize"},
        "category_options": {"operation", "limit"},
        "finance_shop_monthly": {"operation", "months"},
        "daily_sales_report": {"operation", "startDate", "reportDate"},
        "link_check_summary": {"operation", "startDate", "endDate"},
    }
    if not set(payload).issubset(allowed[operation]):
        raise SalesRequestError("消费者查询包含未知字段")
    normalized: dict[str, object] = {"operation": operation}
    if operation == "freshness":
        return normalized
    if operation == "summary":
        range_name = payload.get("range")
        if not isinstance(range_name, str) or range_name not in SALES_RANGES:
            raise SalesRequestError("summary.range 无效")
        normalized["range"] = range_name
        normalized["startDate"] = _date_value(payload, "startDate", required=False)
        normalized["endDate"] = _date_value(payload, "endDate", required=False)
        if range_name == "custom":
            start_date = normalized["startDate"]
            end_date = normalized["endDate"]
            if start_date is None or end_date is None:
                raise SalesRequestError("summary 自定义周期必须提供 startDate 和 endDate")
            start_value = date.fromisoformat(str(start_date))
            end_value = date.fromisoformat(str(end_date))
            if start_value >= end_value:
                raise SalesRequestError("summary 日期必须满足 startDate < endDate")
            if (end_value - start_value).days > 366:
                raise SalesRequestError("summary 自定义周期最长支持 366 天")
        normalized["productQueries"] = _strings(
            payload, "productQueries", maximum_items=100, maximum_length=200
        )
        normalized["platforms"] = _strings(
            payload, "platforms", maximum_items=50, maximum_length=100
        )
        normalized["outlets"] = _outlets(payload, "outlets", maximum_items=50)
        normalized["categories"] = _strings(
            payload, "categories", maximum_items=50, maximum_length=100
        )
        return normalized
    if operation == "inventory_demand":
        normalized["startDate"], normalized["endDate"] = _exclusive_range(
            payload, required=False
        )
        normalized["productCodes"] = _strings(
            payload, "productCodes", maximum_items=500, maximum_length=200
        )
        normalized["limit"] = _integer(payload, "limit", default=10_000, maximum=10_000)
        return normalized
    if operation == "inventory_arrival_outflows":
        normalized["warehouse"] = _text(payload.get("warehouse"), label="warehouse", maximum=100)
        normalized["productCodes"] = _strings(
            payload, "productCodes", maximum_items=25, maximum_length=200, required=True
        )
        if not normalized["productCodes"]:
            raise SalesRequestError("productCodes 不能为空")
        normalized["startDate"], normalized["endDate"] = _exclusive_range(
            payload, required=True, maximum_days=366
        )
        normalized["limit"] = _integer(payload, "limit", default=10_000, maximum=10_000)
        return normalized
    if operation == "inventory_inbound_windows":
        normalized["asOfDate"] = _date_value(
            payload, "asOfDate", required=False, nullable=True
        )
        normalized["productCodes"] = _strings(
            payload, "productCodes", maximum_items=5_000, maximum_length=200, required=True
        )
        if not normalized["productCodes"]:
            raise SalesRequestError("productCodes 不能为空")
        normalized["limit"] = _integer(payload, "limit", default=10_000, maximum=10_000)
        return normalized
    if operation == "product_performance":
        include_bounds = payload.get("includeBounds", True)
        if not isinstance(include_bounds, bool):
            raise SalesRequestError("includeBounds 必须是布尔值")
        normalized["includeBounds"] = include_bounds
        normalized["startDate"], normalized["endDate"] = _exclusive_range(
            payload, required=True
        )
        normalized["platforms"] = _strings(
            payload, "platforms", maximum_items=20, maximum_length=100
        )
        normalized["outlets"] = _outlets(payload, "outlets", maximum_items=50)
        normalized["productCodes"] = _strings(
            payload, "productCodes", maximum_items=1_000, maximum_length=200
        )
        normalized["limit"] = _integer(payload, "limit", default=5_000, maximum=5_000)
        return normalized
    if operation == "customer_service_products":
        normalized["onlineSpecCodes"] = _strings(
            payload, "onlineSpecCodes", maximum_items=2_000, maximum_length=200
        )
        normalized["categories"] = _strings(
            payload, "categories", maximum_items=100, maximum_length=100
        )
        normalized["limit"] = _integer(payload, "limit", default=5_000, maximum=5_000)
        return normalized
    if operation == "netshop_product_metrics":
        normalized["identities"] = _resolved_outlets(
            payload, "identities", products=True, maximum_items=1_000
        )
        normalized["outletScopes"] = _resolved_outlets(
            payload, "outletScopes", products=False, maximum_items=200
        )
        normalized["startDate"], normalized["endDate"] = _exclusive_range(
            payload, required=False
        )
        normalized["allowedChannels"] = _strings(
            payload,
            "allowedChannels",
            maximum_items=100,
            maximum_length=100,
            nullable=True,
        )
        return normalized
    if operation == "market_product_metrics":
        normalized["productCodes"] = _strings(
            payload,
            "productCodes",
            maximum_items=1_000,
            maximum_length=200,
            required=True,
        )
        normalized["startDate"], normalized["endDate"] = _exclusive_range(
            payload, required=False
        )
        return normalized
    if operation in {"order_search", "import_batch_search"}:
        query = _text(
            payload.get("query"),
            label="query",
            maximum=80,
            allow_empty=operation == "import_batch_search",
        )
        if operation == "order_search" and len(query) < 2:
            raise SalesRequestError("query 至少需要 2 个字符")
        normalized.update(
            {
                "query": query,
                "page": _integer(payload, "page", default=None, maximum=10_000),
                "pageSize": _integer(payload, "pageSize", default=None, maximum=100),
            }
        )
        return normalized
    if operation == "finance_shop_monthly":
        months = _strings(
            payload, "months", maximum_items=24, maximum_length=7, required=True
        )
        if not months or any(not YEAR_MONTH_RE.fullmatch(m) for m in months):
            raise SalesRequestError("months 必须是 1 到 24 个 YYYY-MM 月份数组")
        normalized["months"] = sorted(months)
        return normalized
    if operation == "daily_sales_report":
        start_str = _date_value(payload, "startDate", required=True)
        report_str = _date_value(payload, "reportDate", required=True)
        assert start_str is not None and report_str is not None
        start_val = date.fromisoformat(start_str)
        report_val = date.fromisoformat(report_str)
        if start_val > report_val or (report_val - start_val).days > 62:
            raise SalesRequestError("daily_sales_report 日期要求 startDate <= reportDate 且跨度不超过 62 天")
        normalized["startDate"] = start_str
        normalized["reportDate"] = report_str
        return normalized
    if operation == "link_check_summary":
        start_str = _date_value(payload, "startDate", required=True)
        end_str = _date_value(payload, "endDate", required=True)
        assert start_str is not None and end_str is not None
        start_val = date.fromisoformat(start_str)
        end_val = date.fromisoformat(end_str)
        if start_val > end_val or (end_val - start_val).days > 95:
            raise SalesRequestError("link_check_summary 日期要求 startDate <= endDate 且跨度不超过 95 天")
        normalized["startDate"] = start_str
        normalized["endDate"] = end_str
        return normalized
    normalized["limit"] = _integer(payload, "limit", default=300, maximum=500)
    return normalized


def _scoped_business(principal: Principal):
    queryset, _scope_mode = _apply_principal_scope(
        SalesOrderLine.objects.filter(is_business_row=True), principal
    )
    return queryset


def _without_special_products(queryset):
    return (
        queryset.exclude(product_code=PRICE_ADJUSTMENT_PRODUCT_CODE)
        .annotate(_consumer_product_name=Trim("product_name"))
        .exclude(_consumer_product_name=SPECIAL_PRODUCT_NAME)
    )


def _bounds(queryset) -> tuple[str | None, str | None]:
    values = queryset.aggregate(start=Min("business_date"), end=Max("business_date"))
    start = values["start"]
    end = values["end"]
    return (
        start.isoformat() if start is not None else None,
        end.isoformat() if end is not None else None,
    )


def _latest_batch(principal: Principal) -> dict[str, object] | None:
    batches = SalesImportBatch.objects.filter(status="completed")
    if principal.scope is not None:
        relevant = _scoped_business(principal).values("last_import_batch_id")
        batches = batches.filter(id__in=Subquery(relevant))
    row = batches.order_by("-completed_at", "-created_at", "id").first()
    if row is None:
        return None
    return {
        "id": row.id,
        "fileName": row.file_name,
        "completedAt": row.completed_at,
        "rowCount": int(row.row_count),
    }


SHOP_COVERAGE_LIMIT = 200
RAW_SHOP_COVERAGE_LIMIT = SHOP_COVERAGE_LIMIT * 5
_FRESHNESS_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_freshness_label(value: object, maximum: int = 100) -> str:
    cleaned = _FRESHNESS_CONTROL_CHARS_RE.sub(" ", str(value or "")).strip()
    cleaned = cleaned[:maximum].strip()
    return cleaned or "未分类"


def _freshness(principal: Principal, _request: dict[str, object]) -> dict[str, object]:
    scoped = _scoped_business(principal)
    summary = scoped.aggregate(
        start=Min("business_date"),
        end=Max("business_date"),
        actual_days=Count("business_date", distinct=True),
    )
    start_val = summary["start"]
    end_val = summary["end"]
    data_start = start_val.isoformat() if start_val is not None else None
    data_cutoff = end_val.isoformat() if end_val is not None else None
    span_day_count = (
        (end_val - start_val).days + 1
        if start_val is not None and end_val is not None
        else 0
    )
    actual_covered_day_count = (
        int(summary["actual_days"] or 0) if start_val is not None else 0
    )
    missing_day_count = max(0, span_day_count - actual_covered_day_count)

    shop_coverage: list[dict[str, object]] = []
    shop_coverage_truncated = False
    if start_val is not None:
        grouped = (
            scoped.values("platform_key", "shop_key")
            .annotate(
                start_date=Min("business_date"),
                cutoff_date=Max("business_date"),
                actual_days=Count("business_date", distinct=True),
            )
            .order_by("platform_key", "shop_key")[: RAW_SHOP_COVERAGE_LIMIT + 1]
        )
        raw_rows = list(grouped)
        raw_truncated = len(raw_rows) > RAW_SHOP_COVERAGE_LIMIT
        buckets: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
        for row in raw_rows[:RAW_SHOP_COVERAGE_LIMIT]:
            if row["start_date"] is None or row["cutoff_date"] is None:
                continue
            cleaned_key = (
                _clean_freshness_label(row["platform_key"]),
                _clean_freshness_label(row["shop_key"]),
            )
            buckets[cleaned_key].append(row)

        sorted_keys = sorted(buckets.keys())
        shop_coverage_truncated = raw_truncated or len(sorted_keys) > SHOP_COVERAGE_LIMIT
        selected_keys = sorted_keys[:SHOP_COVERAGE_LIMIT]

        for clean_platform, clean_shop in selected_keys:
            entries = buckets[(clean_platform, clean_shop)]
            if len(entries) == 1:
                s_start = entries[0]["start_date"]
                s_end = entries[0]["cutoff_date"]
                s_actual = int(entries[0]["actual_days"] or 0)
            else:
                pair_filter = Q()
                for entry in entries:
                    pair_filter |= Q(
                        platform_key=entry["platform_key"],
                        shop_key=entry["shop_key"],
                    )
                merged = scoped.filter(pair_filter).aggregate(
                    start_date=Min("business_date"),
                    cutoff_date=Max("business_date"),
                    actual_days=Count("business_date", distinct=True),
                )
                s_start = merged["start_date"]
                s_end = merged["cutoff_date"]
                s_actual = int(merged["actual_days"] or 0)
            if s_start is None or s_end is None:
                continue
            s_span = (s_end - s_start).days + 1
            shop_coverage.append(
                {
                    "platform": clean_platform,
                    "shop": clean_shop,
                    "startDate": s_start.isoformat(),
                    "cutoffDate": s_end.isoformat(),
                    "spanDayCount": s_span,
                    "actualCoveredDayCount": s_actual,
                    "missingDayCount": max(0, s_span - s_actual),
                }
            )

    return {
        "dataStartDate": data_start,
        "dataCutoffDate": data_cutoff,
        "latestBatch": _latest_batch(principal),
        "spanDayCount": span_day_count,
        "actualCoveredDayCount": actual_covered_day_count,
        "missingDayCount": missing_day_count,
        "shopCoverage": shop_coverage,
        "shopCoverageTruncated": shop_coverage_truncated,
    }


def _summary(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    product_queries = parse_product_queries(request["productQueries"])
    outlets: list[dict[str, str]] = []
    for outlet in request["outlets"]:
        platform = str(outlet["platform"])
        shop = str(outlet["shopName"])
        aliases = (
            SELF_OPERATED_JD_ALIASES
            if platform == "京东" and shop == SELF_OPERATED_JD_SHOP
            else (shop,)
        )
        outlets.extend({"platform": platform, "shop": alias} for alias in aliases)
    # The consumer contract is left-closed/right-open.  The established summary
    # service is inclusive at both ends, so adapt only at this fixed boundary.
    inclusive_end = request["endDate"]
    if request["range"] == "custom" and inclusive_end is not None:
        inclusive_end = (
            date.fromisoformat(str(inclusive_end)) - timedelta(days=1)
        ).isoformat()
    payload = get_sales_summary(
        range_name=str(request["range"]),
        projection="full",
        start_date=request["startDate"],
        end_date=inclusive_end,
        product_queries=product_queries,
        product_codes=resolve_product_codes(product_queries, principal),
        platforms=request["platforms"],
        shop=None,
        outlets=outlets,
        categories=request["categories"],
        principal=principal,
        include_metadata=False,
    )
    keys = (
        "range", "startDate", "endDate", "previousStartDate", "previousEndDate",
        "requestedStartDate", "requestedEndDate", "dataCutoffDate",
        "periodAdjustedToDataCutoff", "comparisonDayCount", "current", "previous",
        "yearAgo", "yearAgoStartDate", "yearAgoEndDate", "channels", "outlets",
        "shops", "platforms", "daily", "previousDaily", "yearAgoDaily",
        "trendStartDate", "trendEndDate", "trendReturned", "trendTruncated",
    )
    return {key: payload[key] for key in keys if key in payload}


_WAREHOUSE_KEY_TOKENS = ("配送中心", "仓库", "库房", "仓", " ", "（", "）", "(", ")", "-")


def _warehouse_key_expression():
    expression = Lower(Trim(F("warehouse")), output_field=TextField())
    for token in _WAREHOUSE_KEY_TOKENS:
        expression = Replace(
            expression,
            Value(token, output_field=TextField()),
            Value("", output_field=TextField()),
            output_field=TextField(),
        )
    return expression


def _inventory_demand(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    base = _without_special_products(_scoped_business(principal)).exclude(product_code="")
    data_start, data_cutoff = _bounds(base)
    facts = base
    if request["startDate"] is not None:
        facts = facts.filter(
            business_date__gte=request["startDate"], business_date__lt=request["endDate"]
        )
        recent_7d_start = (date.fromisoformat(str(request["endDate"])) - timedelta(days=7)).isoformat()
    elif data_cutoff is not None:
        recent_7d_start = (date.fromisoformat(data_cutoff) - timedelta(days=6)).isoformat()
    else:
        recent_7d_start = None
    product_codes = request["productCodes"]
    if product_codes:
        facts = facts.filter(product_code__in=product_codes)
    sales_7d_expr = (
        Coalesce(
            Sum(
                Case(
                    When(business_date__gte=recent_7d_start, quantity__gt=0, then=F("quantity")),
                    default=Value(0),
                    output_field=BigIntegerField(),
                )
            ),
            Value(0),
            output_field=BigIntegerField(),
        )
        if recent_7d_start is not None
        else Value(0, output_field=BigIntegerField())
    )
    grouped = (
        facts.annotate(warehouse_key=_warehouse_key_expression())
        .values("product_code", "warehouse_key")
        .annotate(
            product_name=Max(NullIf("product_name", Value("", output_field=TextField()))),
            sales_quantity=Coalesce(
                Sum(
                    Case(
                        When(quantity__gt=0, then=F("quantity")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            sales_7d_quantity=sales_7d_expr,
            absolute_quantity=Coalesce(
                Sum(Abs(F("quantity"))), Value(0), output_field=BigIntegerField()
            ),
            absolute_cost_cents=Coalesce(
                Sum(Abs(F("cost_amount_cents"))),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("product_code", "warehouse_key")
    )
    limit = request["limit"]
    selected = list(grouped[: limit + 1])
    truncated = len(selected) > limit
    # Days with positive sales let inventory keep sell-out days as in-stock days.
    # Only bounded windows return them; an unbounded request has no day evidence.
    sales_dates: dict[tuple[str, str], list[str]] | None = None
    if request["startDate"] is not None and not truncated:
        sales_dates = defaultdict(list)
        dated = (
            facts.filter(quantity__gt=0)
            .annotate(warehouse_key=_warehouse_key_expression())
            .values_list("product_code", "warehouse_key", "business_date")
            .distinct()
            .order_by("product_code", "warehouse_key", "business_date")
        )
        for code, warehouse_key, business_date in dated:
            sales_dates[(str(code), str(warehouse_key))].append(
                business_date.isoformat() if hasattr(business_date, "isoformat") else str(business_date)[:10]
            )

    def _row(row: dict[str, object]) -> dict[str, object]:
        payload = {
            "productCode": str(row["product_code"])[:200],
            "warehouseKey": str(row["warehouse_key"])[:200],
            "productName": str(row["product_name"] or row["product_code"])[:300],
            "salesQuantity": int(row["sales_quantity"] or 0),
            "sales7dQuantity": int(row["sales_7d_quantity"] or 0),
            "absoluteQuantity": int(row["absolute_quantity"] or 0),
            "absoluteCostCents": int(row["absolute_cost_cents"] or 0),
        }
        if sales_dates is not None:
            payload["positiveSalesDates"] = sales_dates.get((str(row["product_code"]), str(row["warehouse_key"])), [])
        return payload

    return {
        "dataStartDate": data_start,
        "dataCutoffDate": data_cutoff,
        "rows": [_row(row) for row in selected[:limit]],
        "truncated": truncated,
    }


def _inventory_arrival_outflows(
    principal: Principal, request: dict[str, object]
) -> dict[str, object]:
    """单个仓每天的发货正数量（退货不抵减），供到货核销把当天发走的货加回来。"""
    base = _without_special_products(_scoped_business(principal)).exclude(product_code="")
    _data_start, data_cutoff = _bounds(base)
    warehouse_key = str(request["warehouse"]).lower()
    for token in _WAREHOUSE_KEY_TOKENS:
        warehouse_key = warehouse_key.replace(token, "")
    grouped = (
        base.filter(
            business_date__gte=request["startDate"],
            business_date__lt=request["endDate"],
            product_code__in=request["productCodes"],
            quantity__gt=0,
        )
        .annotate(warehouse_key=_warehouse_key_expression())
        .filter(warehouse_key=warehouse_key)
        .values("business_date", "product_code")
        .annotate(shipped=Sum("quantity"))
        .order_by("business_date", "product_code")
    )
    limit = request["limit"]
    selected = list(grouped[: limit + 1])
    return {
        "asOfDate": data_cutoff,
        "rows": [
            {
                "date": str(row["business_date"])[:10],
                "productCode": str(row["product_code"]),
                "quantity": int(row["shipped"] or 0),
            }
            for row in selected[:limit]
        ],
        "truncated": len(selected) > limit,
    }


def _inventory_inbound_windows(
    principal: Principal, request: dict[str, object]
) -> dict[str, object]:
    base = _without_special_products(_scoped_business(principal)).exclude(product_code="")
    data_start, data_cutoff = _bounds(base)
    requested_as_of = request["asOfDate"] or data_cutoff
    if requested_as_of is None:
        return {
            "asOfDate": None,
            "dataStartDate": data_start,
            "dataCutoffDate": data_cutoff,
            "rows": [],
            "truncated": False,
        }
    as_of = date.fromisoformat(str(requested_as_of))
    end_exclusive = as_of + timedelta(days=1)
    start_7d = as_of - timedelta(days=6)
    start_15d = as_of - timedelta(days=14)
    start_30d = as_of - timedelta(days=29)
    start_90d = as_of - timedelta(days=89)
    facts = base.filter(
        product_code__in=request["productCodes"],
        business_date__gte=start_90d,
        business_date__lt=end_exclusive,
    )
    grouped = (
        facts.annotate(warehouse_key=_warehouse_key_expression())
        .values("product_code", "warehouse_key")
        .annotate(
            product_name=Max(NullIf("product_name", Value("", output_field=TextField()))),
            sales_7d_quantity=Coalesce(
                Sum(Case(
                    When(business_date__gte=start_7d, quantity__gt=0, then=F("quantity")),
                    default=Value(0),
                    output_field=BigIntegerField(),
                )),
                Value(0),
                output_field=BigIntegerField(),
            ),
            sales_15d_quantity=Coalesce(
                Sum(Case(
                    When(business_date__gte=start_15d, quantity__gt=0, then=F("quantity")),
                    default=Value(0),
                    output_field=BigIntegerField(),
                )),
                Value(0),
                output_field=BigIntegerField(),
            ),
            sales_30d_quantity=Coalesce(
                Sum(Case(
                    When(business_date__gte=start_30d, quantity__gt=0, then=F("quantity")),
                    default=Value(0),
                    output_field=BigIntegerField(),
                )),
                Value(0),
                output_field=BigIntegerField(),
            ),
            sales_90d_quantity=Coalesce(
                Sum(Case(
                    When(quantity__gt=0, then=F("quantity")),
                    default=Value(0),
                    output_field=BigIntegerField(),
                )),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("product_code", "warehouse_key")
    )
    limit = request["limit"]
    selected = list(grouped[: limit + 1])
    return {
        "asOfDate": as_of.isoformat(),
        "dataStartDate": data_start,
        "dataCutoffDate": data_cutoff,
        "rows": [
            {
                "productCode": str(row["product_code"])[:200],
                "warehouseKey": str(row["warehouse_key"])[:200],
                "productName": str(row["product_name"] or row["product_code"])[:300],
                "sales7dQuantity": int(row["sales_7d_quantity"] or 0),
                "sales15dQuantity": int(row["sales_15d_quantity"] or 0),
                "sales30dQuantity": int(row["sales_30d_quantity"] or 0),
                "sales90dQuantity": int(row["sales_90d_quantity"] or 0),
            }
            for row in selected[:limit]
        ],
        "truncated": len(selected) > limit,
    }


def _outlet_filter(outlets: list[dict[str, object]]) -> Q:
    selected = Q(pk__in=[])
    for outlet in outlets:
        platform = str(outlet["platform"])
        shop = str(outlet["shopName"])
        aliases = (
            SELF_OPERATED_JD_ALIASES
            if platform == "京东" and shop == SELF_OPERATED_JD_SHOP
            else (shop,)
        )
        match = Q(platform_key=platform, shop_key__in=aliases)
        if outlet.get("channel") is not None:
            match &= Q(channel_key=outlet["channel"])
        selected |= match
    return selected


def _canonical_outlet(platform: object, shop: object, channel: object) -> dict[str, object]:
    platform_text = str(platform or "").strip()
    shop_text = str(shop or "").strip()
    channel_text = str(channel or "").strip()
    if platform_text == "京东" and (
        shop_text in SELF_OPERATED_JD_ALIASES or channel_text in SELF_OPERATED_JD_CHANNELS
    ):
        shop_text = SELF_OPERATED_JD_SHOP
    return {
        "platform": platform_text[:100],
        "shopName": (shop_text or channel_text or platform_text or "未分类")[:100],
        "channel": channel_text[:100] if channel_text else None,
    }


def _product_performance(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    scoped = _without_special_products(_scoped_business(principal)).exclude(product_code="")
    selected = scoped
    if request["platforms"]:
        selected = selected.filter(platform_key__in=request["platforms"])
    if request["outlets"]:
        selected = selected.filter(_outlet_filter(request["outlets"]))
    if request["productCodes"]:
        selected = selected.filter(product_code__in=request["productCodes"])
    data_start, data_cutoff = _bounds(selected) if request.get("includeBounds", True) else (None, None)
    facts = selected.filter(
        business_date__gte=request["startDate"], business_date__lt=request["endDate"]
    )
    grouped = (
        facts.values("product_code")
        .annotate(
            product_name=Max(NullIf("product_name", Value("", output_field=TextField()))),
            specification_value=Max(NullIf("specification", Value("", output_field=TextField()))),
            category_value=Max(NullIf("category", Value("", output_field=TextField()))),
            supplier_value=Max(NullIf("supplier", Value("", output_field=TextField()))),
            net_quantity=Coalesce(Sum("quantity"), Value(0), output_field=BigIntegerField()),
            gross_sales_cents=Coalesce(
                Sum(
                    Case(
                        When(allocated_amount_cents__gt=0, then=F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            refund_amount_cents=Coalesce(
                Sum(
                    Case(
                        When(allocated_amount_cents__lt=0, then=-F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            net_sales_cents=Coalesce(
                Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField()
            ),
            cost_cents=Coalesce(
                Sum("cost_amount_cents"), Value(0), output_field=BigIntegerField()
            ),
            fee_cents=Coalesce(
                Sum("fee_allocation_cents"), Value(0), output_field=BigIntegerField()
            ),
            gross_profit_cents=Coalesce(
                Sum("gross_profit_cents"), Value(0), output_field=BigIntegerField()
            ),
            absolute_quantity=Coalesce(
                Sum(Abs(F("quantity"))), Value(0), output_field=BigIntegerField()
            ),
            absolute_cost_cents=Coalesce(
                Sum(Abs(F("cost_amount_cents"))),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("product_code")
    )
    limit = request["limit"]
    selected_rows = list(grouped[: limit + 1])
    truncated = len(selected_rows) > limit
    returned_rows = selected_rows[:limit]
    returned_codes = [str(row["product_code"]) for row in returned_rows]

    outlets_by_product: dict[str, list[dict[str, object]]] = {}
    if returned_codes:
        outlet_rows = (
            facts.filter(product_code__in=returned_codes)
            .values("product_code", "platform", "shop_name", "channel")
            .distinct()
            .order_by("product_code", "platform", "shop_name", "channel")
        )
        for row in outlet_rows:
            product_code = str(row["product_code"])
            outlet = _canonical_outlet(row["platform"], row["shop_name"], row["channel"])
            values = outlets_by_product.setdefault(product_code, [])
            identity = (outlet["platform"], outlet["shopName"], outlet["channel"])
            if not any(
                (item["platform"], item["shopName"], item["channel"]) == identity
                for item in values
            ):
                if len(values) >= 50:
                    truncated = True
                else:
                    values.append(outlet)

    facet = scoped.filter(
        business_date__gte=request["startDate"], business_date__lt=request["endDate"]
    )
    if request["productCodes"]:
        facet = facet.filter(product_code__in=request["productCodes"])
    facet_rows = list(
        facet.values("platform", "shop_name", "channel")
        .distinct()
        .order_by("platform", "shop_name", "channel")[:2001]
    )
    if len(facet_rows) > 2000:
        truncated = True
    options_by_key: dict[tuple[object, object, object], dict[str, object]] = {}
    for row in facet_rows[:2000]:
        outlet = _canonical_outlet(row["platform"], row["shop_name"], row["channel"])
        options_by_key[(outlet["platform"], outlet["shopName"], outlet["channel"])] = outlet
    outlet_options = sorted(
        options_by_key.values(),
        key=lambda item: (
            binary_text_key(item["platform"]),
            binary_text_key(item["shopName"]),
            binary_text_key(item["channel"] or ""),
        ),
    )
    if len(outlet_options) > 500:
        truncated = True
        outlet_options = outlet_options[:500]

    hide_cost = not bool(getattr(principal, "can_view_cost", True))
    return {
        **({"dataStartDate": data_start, "dataCutoffDate": data_cutoff}
           if request.get("includeBounds", True) else {}),
        "latestBatch": _latest_batch(principal),
        "rows": [
            {
                "productCode": str(row["product_code"])[:200],
                "productName": str(row["product_name"] or row["product_code"])[:300],
                "specification": str(row["specification_value"] or "")[:300],
                "category": str(row["category_value"] or "未分类")[:200],
                "supplier": None if hide_cost else str(row["supplier_value"] or "")[:300],
                "netQuantity": int(row["net_quantity"] or 0),
                "grossSalesCents": int(row["gross_sales_cents"] or 0),
                "refundAmountCents": int(row["refund_amount_cents"] or 0),
                "netSalesCents": int(row["net_sales_cents"] or 0),
                "costCents": None if hide_cost else int(row["cost_cents"] or 0),
                "feeCents": int(row["fee_cents"] or 0),
                "grossProfitCents": None if hide_cost else int(row["gross_profit_cents"] or 0),
                "absoluteQuantity": int(row["absolute_quantity"] or 0),
                "absoluteCostCents": None if hide_cost else int(row["absolute_cost_cents"] or 0),
                "outlets": outlets_by_product.get(str(row["product_code"]), []),
            }
            for row in returned_rows
        ],
        "outletOptions": outlet_options,
        "truncated": truncated,
        **({"costHidden": True} if hide_cost else {}),
    }


def _customer_service_products(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    facts = _scoped_business(principal).exclude(online_spec_code="").annotate(
        category_value=Trim("category")
    )
    if request["onlineSpecCodes"]:
        facts = facts.filter(online_spec_code__in=request["onlineSpecCodes"])
    if request["categories"]:
        facts = facts.filter(category_value__in=request["categories"])
    grouped = (
        facts.values("online_spec_code", "product_code", "category_value")
        .annotate(latest_at=Max("sales_time"))
        .order_by("-latest_at", "online_spec_code", "product_code", "category_value")
    )
    limit = request["limit"]
    rows = list(grouped[: limit + 1])
    return {
        "rows": [
            {
                "onlineSpecCode": str(row["online_spec_code"])[:200],
                "productCode": str(row["product_code"])[:200],
                "category": str(row["category_value"] or "")[:200],
                "latestAt": str(row["latest_at"])[:80] if row["latest_at"] else None,
            }
            for row in rows[:limit]
        ],
        "truncated": len(rows) > limit,
    }


def _channel_matches_platform() -> Q:
    query = Q(channel_key=F("platform_key"))
    for separator in ("-", "—", "–", ":", "："):
        query |= Q(channel_key__startswith=Concat(
            F("platform_key"),
            Value(separator, output_field=TextField()),
            output_field=TextField(),
        ))
    return query


def _resolved_match_query(items: list[dict[str, object]], *, include_product: bool) -> Q:
    selected = Q(pk__in=[])
    for item in items:
        match = Q(
            platform_key=item["platform"],
            _consumer_shop=item["rawShopName"],
        )
        if item["rawChannel"] is not None:
            match &= Q(channel_key=item["rawChannel"])
        if include_product:
            match &= Q(_consumer_sales_code=item["salesProductCode"])
        selected |= match
    return selected


def _netshop_base(principal: Principal):
    return _scoped_business(principal).annotate(
        _consumer_shop=Trim("shop_name"),
        _consumer_sales_code=Coalesce(
            NullIf("online_spec_code", Value("", output_field=TextField())),
            F("product_code"),
            output_field=TextField(),
        ),
    ).filter(_channel_matches_platform())


def _netshop_product_metrics(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    identities = request["identities"]
    scopes = request["outletScopes"]
    allowed_channels = request["allowedChannels"]
    platforms = {
        str(item["platform"]) for item in [*identities, *scopes]
    }
    platform = next(iter(platforms)) if len(platforms) == 1 else ""
    hide_cost = not bool(getattr(principal, "can_view_cost", True))
    if allowed_channels == []:
        return {
            "dataCutoffDate": None,
            "platform": platform,
            "rows": [],
            **({"costHidden": True} if hide_cost else {}),
        }

    base = _netshop_base(principal)
    if allowed_channels is not None:
        base = base.filter(channel_key__in=allowed_channels)
    data_cutoff = None
    if scopes:
        cutoff = base.filter(_resolved_match_query(scopes, include_product=False)).aggregate(
            value=Max("business_date")
        )["value"]
        data_cutoff = cutoff.isoformat() if cutoff is not None else None
    if request["startDate"] is None or not identities:
        return {
            "dataCutoffDate": data_cutoff,
            "platform": platform,
            "rows": [],
            **({"costHidden": True} if hide_cost else {}),
        }

    facts = _without_special_products(base).filter(
        business_date__gte=request["startDate"],
        business_date__lt=request["endDate"],
    ).filter(_resolved_match_query(identities, include_product=True))
    grouped = facts.values(
        "platform_key", "_consumer_shop", "channel_key", "_consumer_sales_code"
    ).annotate(
        gross_sales_cents=Coalesce(
            Sum(Case(
                When(allocated_amount_cents__gt=0, then=F("allocated_amount_cents")),
                default=Value(0), output_field=BigIntegerField(),
            )), Value(0), output_field=BigIntegerField(),
        ),
        refund_amount_cents=Coalesce(
            Sum(Case(
                When(allocated_amount_cents__lt=0, then=-F("allocated_amount_cents")),
                default=Value(0), output_field=BigIntegerField(),
            )), Value(0), output_field=BigIntegerField(),
        ),
        net_sales_cents=Coalesce(
            Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField()
        ),
        gross_profit_cents=Coalesce(
            Sum("gross_profit_cents"), Value(0), output_field=BigIntegerField()
        ),
        absolute_quantity=Coalesce(
            Sum(Abs(F("quantity"))), Value(0), output_field=BigIntegerField()
        ),
        absolute_cost_cents=Coalesce(
            Sum(Abs(F("cost_amount_cents"))), Value(0), output_field=BigIntegerField()
        ),
    )
    by_raw: dict[tuple[str, str, str | None, str], list[dict[str, object]]] = {}
    for item in identities:
        key = (
            str(item["platform"]),
            str(item["rawShopName"]),
            None if item["rawChannel"] is None else str(item["rawChannel"]),
            str(item["salesProductCode"]),
        )
        by_raw.setdefault(key, []).append(item)
    combined: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in grouped:
        raw_platform = str(row["platform_key"])
        raw_shop = str(row["_consumer_shop"])
        raw_channel = str(row["channel_key"])
        product_code = str(row["_consumer_sales_code"])
        matches = [
            *by_raw.get((raw_platform, raw_shop, raw_channel, product_code), []),
            *by_raw.get((raw_platform, raw_shop, None, product_code), []),
        ]
        seen_targets: set[tuple[str, str, str]] = set()
        for item in matches:
            key = (str(item["platform"]), str(item["canonicalShopName"]), product_code)
            if key in seen_targets:
                continue
            seen_targets.add(key)
            target = combined.setdefault(
                key,
                {
                    "platform": key[0],
                    "shopName": key[1],
                    "salesProductCode": key[2],
                    "grossSalesCents": 0,
                    "refundAmountCents": 0,
                    "netSalesCents": 0,
                    "grossProfitCents": 0,
                    "absoluteQuantity": 0,
                    "absoluteCostCents": 0,
                },
            )
            for source, destination in (
                ("gross_sales_cents", "grossSalesCents"),
                ("refund_amount_cents", "refundAmountCents"),
                ("net_sales_cents", "netSalesCents"),
                ("gross_profit_cents", "grossProfitCents"),
                ("absolute_quantity", "absoluteQuantity"),
                ("absolute_cost_cents", "absoluteCostCents"),
            ):
                target[destination] = int(target[destination]) + int(row[source] or 0)
    rows = sorted(
        combined.values(),
        key=lambda item: (
            binary_text_key(item["platform"]),
            binary_text_key(item["shopName"]),
            binary_text_key(item["salesProductCode"]),
        ),
    )
    if hide_cost:
        for row in rows:
            row["grossProfitCents"] = None
            row["absoluteCostCents"] = None
        return {"dataCutoffDate": data_cutoff, "platform": platform, "rows": rows, "costHidden": True}
    return {"dataCutoffDate": data_cutoff, "platform": platform, "rows": rows}


def _market_product_metrics(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    product_codes = request["productCodes"]
    base = _scoped_business(principal).filter(product_code__in=product_codes)
    owned = set(base.values_list("product_code", flat=True).distinct())
    sales = base
    if request["startDate"] is not None:
        sales = sales.filter(
            business_date__gte=request["startDate"], business_date__lt=request["endDate"]
        )
    amounts = {
        str(row["product_code"]): int(row["own_sales_cents"] or 0)
        for row in sales.values("product_code").annotate(
            own_sales_cents=Coalesce(
                Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField()
            )
        )
    }
    return {
        "rows": [
            {
                "productCode": product_code,
                "owned": product_code in owned,
                "ownSalesCents": amounts.get(product_code, 0),
            }
            for product_code in product_codes
        ]
    }


def _bounded(value: object, maximum: int) -> str:
    return str(value or "")[:maximum]


def _order_search(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    query = str(request["query"])
    match = (
        Q(order_no__icontains=query)
        | Q(online_order_no__icontains=query)
        | Q(product_code__icontains=query)
        | Q(online_spec_code__icontains=query)
        | Q(product_name__icontains=query)
        | Q(shop_name__icontains=query)
        | Q(platform__icontains=query)
    )
    grouped = (
        _scoped_business(principal)
        .filter(match)
        .values("order_no", "online_order_no")
        .annotate(
            platform_value=Max("platform"),
            shop_value=Max("shop_name"),
            latest_ship_time=Max("ship_time"),
            sample_product_name=Min(Substr(Coalesce(
                "product_name", Value("", output_field=TextField()), output_field=TextField()
            ), 1, 120)),
            product_name_count=Count("product_name", distinct=True, filter=~Q(product_name="")),
            net_sales_cents=Coalesce(
                Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField()
            ),
        )
        .order_by("-latest_ship_time", "order_no", "online_order_no")
    )
    total = grouped.count()
    page = request["page"]
    page_size = request["pageSize"]
    rows = list(grouped[(page - 1) * page_size : page * page_size])
    items: list[dict[str, object]] = []
    for row in rows:
        result_id = str(row["order_no"] or row["online_order_no"] or "未编号订单")
        platform = str(row["platform_value"] or "")
        shop = str(row["shop_value"] or "")
        sample = str(row["sample_product_name"] or "")
        count = int(row["product_name_count"] or 0)
        items.append(
            {
                "id": _bounded(result_id, 200),
                "title": _bounded(result_id, 300),
                "subtitle": _bounded(platform + (f" · {shop}" if shop else ""), 500),
                "detail": _bounded(sample + (f" 等 {count} 个商品" if count > 1 else ""), 1_000),
                "updatedAt": _bounded(row["latest_ship_time"], 80),
                "amountCents": int(row["net_sales_cents"] or 0),
            }
        )
    return {
        "items": items,
        "total": total,
        "truncated": page * page_size < total,
    }


def _import_batch_search(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    if principal.role not in {"operator", "admin"} or principal.scope is not None:
        raise SalesAccessError("当前账号无权检索销售导入批次")
    query = str(request["query"])
    batches = SalesImportBatch.objects.filter(
        Q(id__icontains=query)
        | Q(file_name__icontains=query)
        | Q(source__icontains=query)
        | Q(status__icontains=query)
    ).order_by("-created_at", "id")
    total = batches.count()
    page = request["page"]
    page_size = request["pageSize"]
    rows = batches[(page - 1) * page_size : page * page_size]
    return {
        "items": [
            {
                "id": _bounded(row.id, 200),
                "source": _bounded(row.source, 200),
                "fileName": _bounded(row.file_name, 500),
                "status": _bounded(row.status, 50),
                "rowCount": int(row.row_count),
                "createdAt": _bounded(row.created_at, 80),
                "completedAt": _bounded(row.completed_at, 80) if row.completed_at else None,
            }
            for row in rows
        ],
        "total": total,
        "truncated": page * page_size < total,
    }


def _category_options(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    limit = request["limit"]
    rows = list(
        _scoped_business(principal)
        .annotate(category_value=Trim("category"))
        .exclude(category_value="")
        .values_list("category_value", flat=True)
        .distinct()
        .order_by("category_value")[: limit + 1]
    )
    return {"categories": rows[:limit], "truncated": len(rows) > limit}


def _finance_shop_monthly(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    if principal.scope is not None:
        raise SalesAccessError("财务核销销售聚合仅允许无数据范围限制的账号读取")
    months = list(request["months"])  # type: ignore[arg-type]
    month_set = set(months)
    min_month = min(months)
    max_month = max(months)
    year, mon = (int(x) for x in max_month.split("-", 1))
    next_y, next_m = (year + 1, 1) if mon == 12 else (year, mon + 1)
    start_date = f"{min_month}-01"
    end_exclusive = f"{next_y:04d}-{next_m:02d}-01"

    facts = SalesOrderLine.objects.filter(
        business_date__gte=start_date,
        business_date__lt=end_exclusive,
        is_business_row=True,
        is_net_sales_row=True,
    )
    is_return = (
        Q(business_type__contains="退货")
        | Q(business_type__contains="退款")
        | Q(allocated_amount_cents__lt=0)
    )
    grouped = list(
        facts.annotate(
            _yr=ExtractYear("business_date"),
            _mo=ExtractMonth("business_date"),
        )
        .values("_yr", "_mo", "platform_key", "shop_key", "channel_key")
        .annotate(
            shipped_cents=Coalesce(
                Sum(
                    Case(
                        When(~is_return, then=F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            exchange_cents=Coalesce(
                Sum(
                    Case(
                        When(~is_return & Q(business_type__contains="换货"), then=F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            single_return_cents=Coalesce(
                Sum(
                    Case(
                        When(is_return, then=Abs(F("allocated_amount_cents"))),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            net_sales_cents=Coalesce(
                Sum("allocated_amount_cents"),
                Value(0),
                output_field=BigIntegerField(),
            ),
            line_count=Count("id"),
        )
        .order_by("_yr", "_mo", "platform_key", "shop_key", "channel_key")[:5001]
    )
    truncated = len(grouped) > 5000
    rows_out: list[dict[str, object]] = []
    for row in grouped[:5000]:
        yr = row.get("_yr")
        mo = row.get("_mo")
        if yr is None or mo is None:
            continue
        month_key = f"{int(yr):04d}-{int(mo):02d}"
        if month_key not in month_set:
            continue
        rows_out.append(
            {
                "month": month_key,
                "platform": _bounded(row.get("platform_key") or "未分组", 100),
                "shopName": _bounded(row.get("shop_key") or "", 100),
                "channel": _bounded(row.get("channel_key") or "", 100),
                "shippedAmountCents": int(row.get("shipped_cents") or 0),
                "exchangeAmountCents": int(row.get("exchange_cents") or 0),
                "singleReturnCents": int(row.get("single_return_cents") or 0),
                "netSalesCents": int(row.get("net_sales_cents") or 0),
                "lineCount": int(row.get("line_count") or 0),
            }
        )
    return {"rows": rows_out, "truncated": truncated}


def _daily_sales_report(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    if principal.scope is not None:
        raise SalesAccessError("销售额日报聚合仅允许无数据范围限制的账号读取")
    start_day = date.fromisoformat(str(request["startDate"]))
    report_day = date.fromisoformat(str(request["reportDate"]))

    day_qs = SalesOrderLine.objects.filter(business_date=report_day, is_business_row=True)
    if SalesImportBatch.objects.exists():
        completed_batches = SalesImportBatch.objects.filter(
            id=OuterRef("last_import_batch_id"), status="completed"
        )
        has_report_date_sales = day_qs.filter(Exists(completed_batches)).exists()
    else:
        has_report_date_sales = day_qs.exists()

    base = SalesOrderLine.objects.filter(
        business_date__gte=start_day,
        business_date__lte=report_day,
        is_business_row=True,
    )
    shop_rows = list(
        base.values("shop_key", "platform_key")
        .distinct()
        .order_by("platform_key", "shop_key")[:501]
    )
    cat_rows = list(
        base.values("shop_key", "resolved_category")
        .annotate(
            mtd_amt=Coalesce(
                Sum(
                    Case(
                        When(is_net_sales_row=True, then=F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_cost=Coalesce(
                Sum(
                    Case(
                        When(is_net_sales_row=True, then=F("cost_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_qty=Coalesce(
                Sum(
                    Case(
                        When(is_net_quantity_row=True, then=F("quantity")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            day_amt=Coalesce(
                Sum(
                    Case(
                        When(is_net_sales_row=True, business_date=report_day, then=F("allocated_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            day_cost=Coalesce(
                Sum(
                    Case(
                        When(is_net_sales_row=True, business_date=report_day, then=F("cost_amount_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            day_qty=Coalesce(
                Sum(
                    Case(
                        When(is_net_quantity_row=True, business_date=report_day, then=F("quantity")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("shop_key", "resolved_category")[:5001]
    )
    trend_rows = list(
        base.filter(is_net_sales_row=True)
        .values("shop_key", "business_date")
        .annotate(
            amt=Coalesce(
                Sum("allocated_amount_cents"),
                Value(0),
                output_field=BigIntegerField(),
            )
        )
        .order_by("shop_key", "business_date")[:10_001]
    )
    truncated = len(shop_rows) > 500 or len(cat_rows) > 5000 or len(trend_rows) > 10_000
    return {
        "hasReportDateSales": bool(has_report_date_sales),
        "shops": [
            {
                "shopKey": _bounded(r.get("shop_key") or "", 100),
                "platformKey": _bounded(r.get("platform_key") or "", 100),
            }
            for r in shop_rows[:500]
        ],
        "shopCategoryRows": [
            {
                "shopKey": _bounded(r.get("shop_key") or "", 100),
                "category": _bounded(r.get("resolved_category") or "未分类", 200),
                "mtdAmtCents": int(r.get("mtd_amt") or 0),
                "mtdCostCents": int(r.get("mtd_cost") or 0),
                "mtdQty": int(r.get("mtd_qty") or 0),
                "dayAmtCents": int(r.get("day_amt") or 0),
                "dayCostCents": int(r.get("day_cost") or 0),
                "dayQty": int(r.get("day_qty") or 0),
            }
            for r in cat_rows[:5000]
        ],
        "dailyTrendRows": [
            {
                "shopKey": _bounded(r.get("shop_key") or "", 100),
                "businessDate": (
                    r["business_date"].isoformat()
                    if hasattr(r["business_date"], "isoformat")
                    else str(r["business_date"])[:10]
                ),
                "amtCents": int(r.get("amt") or 0),
            }
            for r in trend_rows[:10_000]
        ],
        "truncated": truncated,
    }


def _link_check_summary(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    if principal.scope is not None:
        raise SalesAccessError("跨表断链销售摘要仅允许无数据范围限制的账号读取")
    start_day = date.fromisoformat(str(request["startDate"]))
    end_day = date.fromisoformat(str(request["endDate"]))

    base = SalesOrderLine.objects.filter(
        is_business_row=True,
        business_date__gte=start_day,
        business_date__lte=end_day,
    ).exclude(product_code=PRICE_ADJUSTMENT_PRODUCT_CODE)
    if SalesImportBatch.objects.exists():
        completed_batches = SalesImportBatch.objects.filter(
            id=OuterRef("last_import_batch_id"), status="completed"
        )
        base = base.filter(Exists(completed_batches))

    shops = list(
        base.values("platform", "shop_name", "shop_key")
        .distinct()
        .order_by("platform", "shop_name", "shop_key")[:501]
    )
    pos_cost_codes = list(
        base.exclude(product_code="")
        .filter(cost_amount_cents__gt=0)
        .values_list("product_code", flat=True)
        .distinct()
        .order_by("product_code")[:20_001]
    )
    products = list(
        base.exclude(product_code="")
        .values("product_code")
        .annotate(product_name=Max("product_name"))
        .order_by("product_code")[:20_001]
    )
    zero_cost_products = list(
        base.exclude(product_code="")
        .filter(is_net_sales_row=True, quantity__gt=0, cost_amount_cents__lte=0)
        .values("product_code")
        .annotate(product_name=Max("product_name"))
        .order_by("product_code")[:5001]
    )
    empty_code_orders = list(
        base.filter(product_code="")
        .values("order_no")
        .annotate(product_name=Max("product_name"))
        .order_by("order_no")[:501]
    )
    warehouses = list(
        base.exclude(warehouse__in=["", "未分类"])
        .values_list("warehouse", flat=True)
        .distinct()
        .order_by("warehouse")[:501]
    )
    empty_wh_orders = list(
        base.filter(warehouse__in=["", "未分类"])
        .values("order_no", "shop_name", "shop_key")
        .distinct()
        .order_by("order_no", "shop_name", "shop_key")[:501]
    )
    empty_shop_orders = list(
        base.filter(Q(shop_name__in=["", "未分类"]) | Q(shop_key__in=["", "未分类"]))
        .values("order_no", "warehouse")
        .distinct()
        .order_by("order_no", "warehouse")[:501]
    )
    truncated = (
        len(shops) > 500
        or len(pos_cost_codes) > 20_000
        or len(products) > 20_000
        or len(zero_cost_products) > 5000
        or len(empty_code_orders) > 500
        or len(warehouses) > 500
        or len(empty_wh_orders) > 500
        or len(empty_shop_orders) > 500
    )
    return {
        "hasEndDaySales": bool(base.filter(business_date=end_day).exists()),
        "shops": [
            {
                "platform": _bounded(r.get("platform") or "", 100),
                "shopName": _bounded(r.get("shop_name") or "", 100),
                "shopKey": _bounded(r.get("shop_key") or "", 100),
            }
            for r in shops[:500]
        ],
        "positiveCostCodes": [_bounded(c, 200) for c in pos_cost_codes[:20_000]],
        "products": [
            {
                "productCode": _bounded(r.get("product_code") or "", 200),
                "productName": _bounded(r.get("product_name") or "", 300),
            }
            for r in products[:20_000]
        ],
        "zeroCostProducts": [
            {
                "productCode": _bounded(r.get("product_code") or "", 200),
                "productName": _bounded(r.get("product_name") or "", 300),
            }
            for r in zero_cost_products[:5000]
        ],
        "emptyCodeOrders": [
            {
                "orderNo": _bounded(r.get("order_no") or "", 120),
                "productName": _bounded(r.get("product_name") or "", 300),
            }
            for r in empty_code_orders[:500]
        ],
        "warehouses": [_bounded(w, 120) for w in warehouses[:500]],
        "emptyWarehouseOrders": [
            {
                "orderNo": _bounded(r.get("order_no") or "", 120),
                "shopName": _bounded(r.get("shop_name") or "", 100),
                "shopKey": _bounded(r.get("shop_key") or "", 100),
            }
            for r in empty_wh_orders[:500]
        ],
        "emptyShopOrders": [
            {
                "orderNo": _bounded(r.get("order_no") or "", 120),
                "warehouse": _bounded(r.get("warehouse") or "", 120),
            }
            for r in empty_shop_orders[:500]
        ],
        "truncated": truncated,
    }


OperationHandler = Callable[[Principal, dict[str, object]], dict[str, object]]
HANDLERS: dict[str, OperationHandler] = {
    "freshness": _freshness,
    "summary": _summary,
    "inventory_demand": _inventory_demand,
    "inventory_arrival_outflows": _inventory_arrival_outflows,
    "inventory_inbound_windows": _inventory_inbound_windows,
    "product_performance": _product_performance,
    "customer_service_products": _customer_service_products,
    "netshop_product_metrics": _netshop_product_metrics,
    "market_product_metrics": _market_product_metrics,
    "order_search": _order_search,
    "import_batch_search": _import_batch_search,
    "category_options": _category_options,
    "finance_shop_monthly": _finance_shop_monthly,
    "daily_sales_report": _daily_sales_report,
    "link_check_summary": _link_check_summary,
}


def execute_consumer_query(
    principal: Principal, request: dict[str, object]
) -> dict[str, object]:
    operation = str(request["operation"])
    if operation == "netshop_periods_v1":
        from .netshop_periods import read_netshop_periods
        return read_netshop_periods(principal, request)
    if operation == "analysis_records":
        from .analysis import read_page
        return read_page(principal, request)
    return HANDLERS[operation](principal, request)
