"""Read-only ERP/Jackyun part of the approved BI cockpit.

Existing sales authority, business-row exclusion and source identities remain
owning facts. Amounts are cents; absent periods are never healthy zeroes.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from django.db import connection
from django.db.models import Count, F, Func, JSONField, Q, Sum, BigIntegerField, Value
from django.db.models.functions import Coalesce, Length, Trim
from django.utils import timezone

from sales.detail import dense
from sales.models import ErpProductMaster, SalesOrderLine
from sales.query import add_days, add_years, metric_aggregates, revision_token, sales_queryset, serialize_metric
from sales.summary import _custom_period, _period_for

from .cache import cached_catalog_options
from .errors import BiApiError

MAX_SAFE = 9_007_199_254_740_991
MAX_MEMBERS = 200
MAX_GOAL_DAILY_ROWS = MAX_MEMBERS * 800
RANGES = {"today", "yesterday", "last7", "last15", "last30", "month", "quarter", "custom"}


def _text(value, label, maximum=200):
    if not isinstance(value, str) or value != value.strip() or len(value) > maximum or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise BiApiError(f"{label}无效")
    return value


def parse_options(query):
    allowed = {"range", "startDate", "endDate", "platform", "shop"}
    if set(query) - allowed or any(len(query.getlist(key)) != 1 for key in query):
        raise BiApiError("驾驶舱参数未知或重复")
    range_name = query.get("range", "month")
    if range_name not in RANGES:
        raise BiApiError("驾驶舱统计周期无效")
    start, end = query.get("startDate"), query.get("endDate")
    if range_name == "custom":
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            if first.isoformat() != start or last.isoformat() != end or not 1 <= (last - first).days + 1 <= 366:
                raise ValueError()
        except (TypeError, ValueError, OverflowError) as error:
            raise BiApiError("自定义周期须为有效的1—366个自然日") from error
    elif start is not None or end is not None:
        raise BiApiError("只有自定义周期可提供起止日期")
    platform = _text(query.get("platform", ""), "平台")
    shop = _text(query.get("shop", ""), "店铺")
    if shop and not platform:
        raise BiApiError("店铺必须与平台一起选择")
    return {"range": range_name, "startDate": start, "endDate": end, "platform": platform, "shop": shop}


def _window(start, end, *, allow_empty=False):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    empty = allow_empty and first == last + timedelta(days=1)
    if first.year < 2 or last.year > 9998 or first > last and not empty:
        raise BiApiError("比较日期超出有效范围")
    return {"startDate": start, "endDate": end, "endExclusive": add_days(end, 1), "days": (last - first).days + 1}


def periods(options, today=None):
    today = today or timezone.localdate()
    yesterday = (today - timedelta(days=1)).isoformat()
    kind = options["range"]
    if kind == "custom":
        if options["endDate"] > yesterday:
            raise BiApiError("经营日期不能晚于上海昨天；当天来源未完成")
        chosen = _custom_period(options["startDate"], options["endDate"])
    elif kind == "today":
        raise BiApiError("当天经营数据尚未完成，请选择昨天或其他完整周期")
    elif kind == "yesterday":
        chosen = _custom_period(yesterday, yesterday)
    else:
        chosen = _period_for(kind, yesterday)
    current = _window(chosen["startDate"], chosen["endDate"])
    previous = _window(chosen["previousStartDate"], chosen["previousEndDate"])
    year_ago = _window(add_years(current["startDate"], -1), add_years(current["endDate"], -1))
    # Goals belong to the current Shanghai calendar, even on Jan 1 / month 1.
    # Their actuals stop at yesterday; an unstarted current period is unknown,
    # not a fabricated zero and not the previous year's/month's target.
    year = today.year; month_start = today.replace(day=1).isoformat()
    if today.day == 1:
        previous_first = (today - timedelta(days=1)).replace(day=1)
        prior_month = {"previousStartDate": previous_first.isoformat(), "previousEndDate": (previous_first-timedelta(days=1)).isoformat()}
    else:
        prior_month = _custom_period(month_start, yesterday)
    annual_prior_end = (date.fromisoformat(month_start) - timedelta(days=1)).isoformat()
    goal_windows = {
        "annual": _window(f"{year}-01-01", yesterday, allow_empty=True),
        "annualYearAgo": _window(f"{year - 1}-01-01", add_years(yesterday, -1), allow_empty=True),
        "month": _window(month_start, yesterday, allow_empty=True),
        "monthPrevious": _window(prior_month["previousStartDate"], prior_month["previousEndDate"], allow_empty=True),
        "monthYearAgo": _window(add_years(month_start, -1), add_years(yesterday, -1), allow_empty=True),
    }
    if annual_prior_end >= f"{year}-01-01":
        goal_windows["annualPrevious"] = _window(f"{year}-01-01", annual_prior_end)
    return {"timezone": "Asia/Shanghai", "asOfDate": yesterday, "current": current, "previous": previous, "yearAgo": year_ago,
            "goalWindows": goal_windows, "rule": "同月上月同期；滚动/跨月前等长区间"}


def _merge_windows(windows):
    """合并相互重叠或相邻的日期区间，减少 PostgreSQL WHERE OR 分支。"""
    spans = sorted(
        (window["startDate"], window["endExclusive"])
        for window in windows.values()
        if window["startDate"] < window["endExclusive"]
    )
    merged = []
    for start, end in spans:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return merged


def _query(windows, principal, options, *, include_order_annotations=True):
    first = min(window["startDate"] for window in windows.values())
    end = max(window["endExclusive"] for window in windows.values())
    queryset, _ = sales_queryset(start_date=first, end_exclusive=end, principal=principal,
        platforms=[options["platform"]] if options["platform"] else [],
        outlets=[{"platform": options["platform"], "shop": options["shop"]}] if options["shop"] else [], category_contract=True)
    merged = _merge_windows(windows)
    if not merged:
        base = queryset.none()
    else:
        included = Q()
        for start_iso, end_iso in merged:
            included |= Q(business_date__gte=start_iso, business_date__lt=end_iso)
        base = queryset.filter(included)
    if include_order_annotations:
        return base.annotate(_order_trim=Trim("order_no"), _order_len=Length("order_no"))
    return base


def _filter(window):
    return Q(business_date__gte=window["startDate"], business_date__lt=window["endExclusive"])


def _aggregates(windows, *, include_order_quality=True):
    expressions = {}
    trusted = Q(_order_len__gte=1, _order_len__lte=200, order_no=F("_order_trim")) & ~Q(order_no="") & ~Q(order_no__regex=r"[\x00-\x1f\x7f]") if include_order_quality else None
    function = "jsonb_build_array" if connection.vendor == "postgresql" else "json_array"
    identity = Func(*(F(key) for key in ("platform", "shop_name", "channel", "order_no")), function=function, output_field=JSONField()) if include_order_quality else None
    for label, window in windows.items():
        condition = _filter(window)
        for name, expr in metric_aggregates(filter_q=condition).items():
            expressions[f"{label}_{name}"] = expr
        expressions[f"{label}_rows"] = Count("pk", filter=condition)
        expressions[f"{label}_days"] = Count("business_date", distinct=True, filter=condition)
        if include_order_quality:
            expressions[f"{label}_trusted_orders"] = Count(identity, distinct=True, filter=condition & trusted)
            expressions[f"{label}_trusted_rows"] = Count("pk", filter=condition & trusted)
    return expressions


def _safe(value):
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > MAX_SAFE:
        raise BiApiError("经营金额或计数超过无损整数范围", code="unsafe_integer", status=413)
    return value


def _goal_bucket_metrics(net_cents: int, row_count: int, days_count: int, window):
    return {
        "netSalesCents": _safe(net_cents) if row_count else None,
        "rowCount": _safe(row_count),
        "coverage": {
            "observedDays": days_count,
            "expectedDays": window["days"],
            "dateComplete": window["days"] > 0 and days_count == window["days"],
            "basis": "published_business_row_dates",
        },
    }


def compute_goal_actuals(principal, options, goal_windows):
    """单次普通非游标聚合（允许 PostgreSQL 多核并行），替代原两次全表扫描与服务端游标。"""
    goal_query = _query(goal_windows, principal, options, include_order_annotations=False)
    parsed_windows = [
        (label, window, date.fromisoformat(window["startDate"]), date.fromisoformat(window["endExclusive"]))
        for label, window in goal_windows.items()
    ]
    total_buckets = {label: [0, 0, set()] for label in goal_windows}
    shop_buckets: dict[tuple[str, str], dict[str, list]] = {}

    rows = list(
        goal_query.values("platform_key", "shop_key", "business_date")
        .annotate(
            net=Coalesce(Sum("allocated_amount_cents", output_field=BigIntegerField()), Value(0)),
            rows=Count("pk"),
        )[: MAX_GOAL_DAILY_ROWS + 1]
    )
    if len(rows) > MAX_GOAL_DAILY_ROWS:
        raise BiApiError("目标实际店铺超过200项，未截断", code="capacity_exceeded", status=413)
    for row in rows:
        shop_id = (row["platform_key"], row["shop_key"])
        bucket = shop_buckets.get(shop_id)
        if bucket is None:
            if len(shop_buckets) >= MAX_MEMBERS:
                raise BiApiError("目标实际店铺超过200项，未截断", code="capacity_exceeded", status=413)
            bucket = {label: [0, 0, set()] for label in goal_windows}
            shop_buckets[shop_id] = bucket
        day = row["business_date"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        net = int(row["net"] or 0)
        count = int(row["rows"] or 0)
        if count <= 0:
            continue
        for label, _window, start_dt, end_dt in parsed_windows:
            if start_dt <= day < end_dt:
                t_acc = total_buckets[label]
                t_acc[0] += net
                t_acc[1] += count
                t_acc[2].add(day)
                s_acc = bucket[label]
                s_acc[0] += net
                s_acc[1] += count
                s_acc[2].add(day)

    actuals = {
        label: _goal_bucket_metrics(total_buckets[label][0], total_buckets[label][1], len(total_buckets[label][2]), window)
        for label, window in goal_windows.items()
    }
    actuals["shops"] = [
        {
            "platform": platform_key,
            "shop": shop_key,
            "periods": {
                label: _goal_bucket_metrics(bucket[label][0], bucket[label][1], len(bucket[label][2]), window)
                for label, window in goal_windows.items()
            },
        }
        for (platform_key, shop_key), bucket in sorted(shop_buckets.items())
    ]
    return actuals


def _metrics(row, label, window, *, include_order_quality=True):
    raw = {name: int(row.get(f"{label}_{name}") or 0) for name in metric_aggregates()}
    for value in raw.values():
        _safe(value)
    present = int(row.get(f"{label}_rows") or 0)
    covered_days = int(row.get(f"{label}_days") or 0)
    if include_order_quality:
        orders = int(row.get(f"{label}_trusted_orders") or 0)
        missing_orders = present - int(row.get(f"{label}_trusted_rows") or 0)
        trusted_orders_out = orders if present else None
        missing_orders_out = missing_orders if present else None
        order_status = "available" if present and orders > 0 and missing_orders == 0 else "missing_order_no" if missing_orders else "no_records"
    else:
        trusted_orders_out = None
        missing_orders_out = None
        order_status = "available" if present else "no_records"
    value = serialize_metric(raw)
    net, cost = _safe(value["netSalesCents"]), _safe(value["costAmountCents"])
    net_quantity = value["netQuantity"]
    large_margin = _safe(net - cost)
    # 客单价口径为件均价（净销售额剔除配件 / 净数量），与原订单号是否可信无关；
    # trustedOrders/missingOrderNoRows 仍单独披露原订单号分组质量，不再作为本指标的可用性门槛。
    return {"netSalesCents": net if present else None, "costCents": cost if present else None,
        "grossProfitCents": large_margin if present else None, "orderMarginCents": raw["gross_profit_cents"] if present else None,
        "positiveSalesCents": value["grossSalesCents"] if present else None, "refundCents": value["refundAmountCents"] if present else None,
        "grossMarginRate": large_margin / net if present and net > 0 else None,
        "refundRate": value["refundAmountCents"] / value["grossSalesCents"] if present and value["grossSalesCents"] > 0 else None,
        "trustedOrders": trusted_orders_out, "missingOrderNoRows": missing_orders_out,
        "averageOrderValueCents": value["averageOrderValueCents"] if present and net_quantity > 0 else None,
        "orderStatus": order_status,
        "rowCount": present, "status": "available" if present else "unavailable",
        "coverage": {"observedDays": covered_days, "expectedDays": window["days"], "dateComplete": covered_days == window["days"],
            "basis": "published_business_row_dates", "disclosure": "仅证明已导入记录日期覆盖，不将缺记录日期假定零交易"}}


def _change(current, baseline):
    if current["netSalesCents"] is None or baseline["netSalesCents"] is None or baseline["netSalesCents"] <= 0:
        return None
    if not current["coverage"]["dateComplete"] or not baseline["coverage"]["dateComplete"]:
        return None
    return (current["netSalesCents"] - baseline["netSalesCents"]) / baseline["netSalesCents"]


def _bounded_groups(queryset, fields, windows, *, include_order_quality=False):
    rows = list(queryset.values(*fields).annotate(**_aggregates(windows, include_order_quality=include_order_quality)).order_by(*fields)[:MAX_MEMBERS + 1])
    if len(rows) > MAX_MEMBERS:
        raise BiApiError("经营成员超过200项，请缩小范围；没有截断结果", code="capacity_exceeded", status=413)
    return rows


def load_catalog_options():
    catalog_rows = list(
        SalesOrderLine.objects.filter(is_business_row=True)
        .values("platform_key", "shop_key")
        .distinct()
        .order_by("platform_key", "shop_key")[: MAX_MEMBERS + 1]
    )
    if len(catalog_rows) > MAX_MEMBERS:
        raise BiApiError("ERP选项超过200项，不能静默截断", code="capacity_exceeded", status=413)
    return [{"platform": row["platform_key"], "shop": row["shop_key"]} for row in catalog_rows]


def sales_projection(
    principal,
    options,
    *,
    precomputed_periods=None,
    sales_revision=None,
    precomputed_goal_actuals=None,
    precomputed_catalog=None,
):
    if principal.scope is not None:
        raise BiApiError("BI驾驶舱仅支持未受限数据范围账号", code="access_denied", status=403)
    spec = precomputed_periods if precomputed_periods is not None else periods(options)
    windows = {key: spec[key] for key in ("current", "previous", "yearAgo")}
    # totals 保留完整原订单号去重质量口径；shops/categories/daily 前端不展示原订单号计数，
    # 省略昂贵的 jsonb_build_array DISTINCT + 正则扫描以大幅降低 PostgreSQL CPU 耗时。
    totals_queryset = _query(windows, principal, options, include_order_annotations=True)
    totals_row = totals_queryset.aggregate(**_aggregates(windows, include_order_quality=True))
    totals = {label: _metrics(totals_row, label, window, include_order_quality=True) for label, window in windows.items()}
    light_queryset = _query(windows, principal, options, include_order_annotations=False)
    shops = []
    for row in _bounded_groups(light_queryset, ["platform_key", "shop_key"], windows, include_order_quality=False):
        values = {label: _metrics(row, label, window, include_order_quality=False) for label, window in windows.items()}
        current, old = values["current"], values["yearAgo"]
        change = _change(current, old)
        shops.append({"key": json.dumps([row["platform_key"], row["shop_key"]], ensure_ascii=False, separators=(",", ":")),
            "platform": row["platform_key"], "name": row["shop_key"], **values, "yoy": change,
            "deltaCents": current["netSalesCents"] - old["netSalesCents"] if change is not None else None,
            "severity": "unknown" if change is None else "severe" if change <= -.2 else "warning" if change <= -.1 else "decline" if change < 0 else "healthy"})
    shops.sort(key=lambda row: row["yoy"] if row["yoy"] is not None else float("inf"))
    category_rows = _bounded_groups(light_queryset, ["resolved_category"], windows, include_order_quality=False)
    categories = []
    for row in category_rows:
        values = {label: _metrics(row, label, window, include_order_quality=False) for label, window in windows.items()}
        categories.append({"name": row["resolved_category"] or "未分类", **values,
            "yoy": _change(values["current"], values["yearAgo"]), "mom": _change(values["current"], values["previous"]),
            "categoryBasis": "jackyun_resolved_category"})
    categories.sort(key=lambda row: -(row["current"]["netSalesCents"] or 0))
    spark_start = max(spec["current"]["startDate"], add_days(spec["current"]["endDate"], -29))
    spark_rows = list(light_queryset.filter(business_date__gte=spark_start, business_date__lt=spec["current"]["endExclusive"])
        .values("resolved_category", "business_date").annotate(net=Coalesce(Sum("allocated_amount_cents", output_field=BigIntegerField()), Value(0)))[:MAX_MEMBERS*30+1])
    if len(spark_rows) > MAX_MEMBERS*30:
        raise BiApiError("类目走势超过容量", code="capacity_exceeded", status=413)
    spark_values = {}
    for row in spark_rows:
        spark_values.setdefault(row["resolved_category"] or "未分类", {})[row["business_date"].isoformat()] = _safe(int(row["net"]))
    for item in categories:
        item["daily"] = dense(spark_start, spec["current"]["endDate"], spark_values.get(item["name"], {}))
    current_window = {"current": spec["current"]}
    daily_rows = list(_query(current_window, principal, options, include_order_annotations=False).values("business_date").annotate(**_aggregates(current_window, include_order_quality=False)).order_by("business_date"))
    daily = [{"date": row["business_date"].isoformat(), **_metrics(row, "current", {**spec["current"], "days": 1}, include_order_quality=False)} for row in daily_rows]
    goal_windows = spec["goalWindows"]
    actuals = precomputed_goal_actuals if precomputed_goal_actuals is not None else compute_goal_actuals(principal, options, goal_windows)
    if precomputed_catalog is not None:
        catalog_options = precomputed_catalog
    else:
        rev = sales_revision if sales_revision is not None else revision_token()
        catalog_options = cached_catalog_options(
            rev,
            load_catalog_options,
            lambda: None if revision_token() == rev else (_ for _ in ()).throw(BiApiError("销售来源读取期间变化", code="revision_changed", status=409)),
        )
    return {"periods": spec, "filters": {"platform": options["platform"], "shop": options["shop"]},
        "options": catalog_options,
        "sales": {**totals, "daily": daily}, "shops": shops, "categories": categories, "goalActuals": actuals,
        "limitations": ["ERP净销售、大毛利各按所属规则；不是财报利润。客单价为件均价（净销售额剔除配件 / 净数量），独立于可信原订单号分组是否完整", "比较须有已导入记录日期覆盖，缺失/非正基期不按新增或正常处理"]}
