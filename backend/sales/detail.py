"""Bounded read-only drilldowns over the existing sales query contract."""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from django.db.models import BigIntegerField, Q, Sum, Value
from django.db.models.functions import Coalesce

from .query import (SalesRequestError, add_days, add_years, binary_order,
                    metric_aggregates, sales_queryset, serialize_metric)
from .summary import _custom_period, _period_filter, _period_for

MAX_DAYS = 366
MAX_GROUPS = 500
MAX_SHOP_TRENDS = 100  # mini trends over <=30 days (sales table)
MAX_CATEGORY_SHOP_TRENDS = 50  # full-period trends (category drawer; bounds payload at ~1MB)


def window(start, end):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or last.isoformat() != end or first.year < 2 or last.year > 9997 or not 1 <= (last-first).days+1 <= MAX_DAYS:
            raise ValueError()
    except (ValueError, TypeError):
        raise SalesRequestError("详情日期须为有效的 1—366 个自然日")
    return {"startDate": start, "endDate": end}


def periods(params):
    current = window(params["startDate"], params["endDate"])
    default = _custom_period(current["startDate"], current["endDate"])
    range_name = params.get("rangeName")
    if range_name and range_name != "custom":
        # Same comparison rule as the page's own range (e.g. last N days -> the N days before);
        # fall back to the custom rule when the requested dates are not that range's window.
        named = _period_for(range_name, current["endDate"])
        if named["startDate"] == current["startDate"] and named["endDate"] == current["endDate"]:
            default = named
    if bool(params.get("previousStartDate")) != bool(params.get("previousEndDate")):
        raise SalesRequestError("上期开始与结束日期须同时提供")
    previous = window(params.get("previousStartDate") or default["previousStartDate"],
                      params.get("previousEndDate") or default["previousEndDate"])
    return {"current": current, "previous": previous,
            "yearAgo": window(add_years(current["startDate"], -1), add_years(current["endDate"], -1))}


def base(params, principal, windows):
    queryset, _ = sales_queryset(
        start_date=min(w["startDate"] for w in windows.values()),
        end_exclusive=add_days(max(w["endDate"] for w in windows.values()), 1),
        product_codes=params.get("productCodes", []), categories=params.get("categories", []),
        channels=params.get("channels", []), platforms=params.get("platforms", []),
        outlets=params.get("outlets", []), principal=principal,
        category_contract=params.get("identityMode", "category") == "category")
    shop = params.get("shop")
    if shop and not params.get("outlets") and params.get("identityMode") == "summary":
        # Same legacy scalar handling as sales summary: outlets win over `shop`.
        queryset = queryset.filter(report_shop_key=shop, shop_key=shop)
    included = Q()
    for w in windows.values():
        included |= _period_filter(w)
    return queryset.filter(included)


def annotations(windows):
    return {f"{label}_{key}": expr for label, w in windows.items()
            for key, expr in metric_aggregates(filter_q=_period_filter(w)).items()}


def metrics(row, windows):
    return {label: serialize_metric({key: row[f"{label}_{key}"] for key in metric_aggregates()})
            for label in windows}


def change(current, previous):
    return None if previous == 0 else (current-previous)/abs(previous)


def dense(start, end, values):
    result = []
    day = start
    while day <= end:
        result.append({"date": day, "netSalesCents": values.get(day, 0)})
        day = add_days(day, 1)
    return result


def daily(queryset, w):
    rows = queryset.filter(_period_filter(w)).values("business_date").annotate(
        net=Coalesce(Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField())).order_by("business_date")
    return dense(w["startDate"], w["endDate"], {r["business_date"].isoformat(): int(r["net"]) for r in rows})


def drilldown(params, principal, *, category=None):
    windows = periods(params)
    scope = base(params, principal, windows)
    if category is not None:
        selected = scope.filter(resolved_category=category)
    else:
        platform, shop = params["targetPlatform"], params["targetShop"]
        if params.get("identityMode") == "summary":
            selected = scope.filter(report_platform_key=platform, report_shop_key=shop)
        else:
            selected = scope.filter(platform_key=platform, shop_key=shop)
    totals = metrics(selected.aggregate(**annotations(windows)), windows)
    current, previous, year_ago = (totals[k] for k in ("current", "previous", "yearAgo"))
    denominator = serialize_metric(scope.filter(_period_filter(windows["current"])).aggregate(**metric_aggregates()))["netSalesCents"]
    result = {"comparisonPeriods": windows, **totals,
              "mom": change(current["netSalesCents"], previous["netSalesCents"]),
              "yoy": change(current["netSalesCents"], year_ago["netSalesCents"]),
              "shareRate": None if denominator == 0 else current["netSalesCents"]/denominator,
              "scopeNetSalesCents": denominator,
              "daily": daily(selected, windows["current"]),
              "previousDaily": daily(selected, windows["previous"]),
              "trendMeta": {"dayLimit": MAX_DAYS, "truncated": False}}
    if category is None:
        grouped = selected.values("resolved_category").annotate(**annotations(windows)).filter(current_line_count__gt=0)
        # Sort on the same allocated net amount as the sales summary, in SQL.
        grouped = grouped.annotate(net=Coalesce(Sum("allocated_amount_cents", filter=_period_filter(windows["current"])), Value(0), output_field=BigIntegerField())).order_by("-net", binary_order("resolved_category"))
        rows = list(grouped[:MAX_GROUPS+1])
        result["categories"] = []
        for row in rows[:MAX_GROUPS]:
            m = metrics(row, windows)
            net = m["current"]["netSalesCents"]
            result["categories"].append({"category": row["resolved_category"], "netSalesCents": net,
                "shareRate": None if current["netSalesCents"] == 0 else net/current["netSalesCents"],
                "mom": change(net, m["previous"]["netSalesCents"]), "yoy": change(net, m["yearAgo"]["netSalesCents"])})
        total = grouped.count() if len(rows) > MAX_GROUPS else len(rows)
        result["pagination"] = {"total": total, "returned": min(total, MAX_GROUPS), "truncated": total > MAX_GROUPS, "limit": MAX_GROUPS}
    from .cost_visibility import apply_cost_visibility
    return apply_cost_visibility(result, principal)


def shop_trends(params, principal, pairs, limit=MAX_SHOP_TRENDS):
    """One grouped query for the bounded returned shops; no per-shop reads."""
    w = window(params["startDate"], params["endDate"])
    selected = pairs[:limit]
    if not selected:
        return {}, {"total": len(pairs), "returned": 0, "truncated": False, "limit": limit}
    platform_field, shop_field = ("report_platform_key", "report_shop_key") if params.get("identityMode") == "summary" else ("platform_key", "shop_key")
    condition = Q()
    for platform, shop in selected:
        condition |= Q(**{platform_field: platform, shop_field: shop})
    rows = base(params, principal, {"current": w}).filter(condition).values(platform_field, shop_field, "business_date").annotate(
        net=Coalesce(Sum("allocated_amount_cents"), Value(0), output_field=BigIntegerField())).order_by("business_date")
    values = defaultdict(dict)
    for row in rows:
        values[(row[platform_field], row[shop_field])][row["business_date"].isoformat()] = int(row["net"])
    return {pair: dense(w["startDate"], w["endDate"], values[pair]) for pair in selected}, {
        "total": len(pairs), "returned": len(selected), "truncated": len(pairs) > limit, "limit": limit}
