"""Shared read-only semantics. No new fact store, writes, or reader grants.

The overview keeps its v1 DTO. Its calendar and source-field predicates are
reused explicitly rather than replacing that already accepted implementation.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date
from math import isfinite
import json
import re
import time
import uuid

from django.db import connection
from django.db.models import Count

from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopRow
from .context_queries import discover_insight_shop_names, discover_shop_names, source_latest_date
from .query import _canonical_token, parse_outlets, revision_value
from .read_cache import cached_netshop_read, can_use_cache
from .store_overview import NumericMetricPresent, days, grouped_dates, periods, source_versions

SCHEMA_VERSION = "netshop-insights-v1"
MAX_SAFE = 9_007_199_254_740_991
MAX_DAYS, MAX_SHOPS, MAX_IDENTITIES = 366, 50, 100


def resolve_read_deadline(deadline=None):
    """An internal caller may shrink the owning 65-second budget, never extend it."""
    if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                                 or isinstance(deadline, int) and abs(deadline) > MAX_SAFE or not isfinite(deadline)):
        raise NetshopApiError("内部读取期限无效")
    started = time.monotonic()
    result = started + 65 if deadline is None else min(deadline, started + 65)
    if result <= started:
        raise NetshopApiError("共同读取期限已耗尽", code="source_not_ready", status=503)
    return result


PERIOD_KINDS = {"today", "yesterday", "last7", "last15", "last30", "month", "quarter", "custom", "rolling", "all"}
PRODUCT_FIELDS = {
    "payment": ("transactionAmountCents", "成交金额"),
    "visitors": ("visitors", "商品访客数"),
    "customers": ("transactionCustomers", "成交客户数"),
    "quantity": ("transactionQuantity", "成交商品件数"),
    "addCartCustomers": ("addCartCustomers", "加购客户数"),
}
PROMOTION_FIELDS = {"spend": ("spendCents", "花费"), "attributedPayment": ("netTransactionAmountCents", "总订单金额")}
BASES = {"product_day_sum", "platform_attributed", "erp_net_sales", "erp_order_margin", "erp_large_margin", "finance_month", "current_snapshot", "unverified"}
REASONS = {"no_records", "missing_day", "missing_field", "not_applicable", "unmapped", "ambiguous_mapping", "zero_denominator", "negative_denominator", "incomplete_baseline", "negative_baseline", "unverified_source", "attribution_window_unknown", "unsafe_integer", "incomplete_coverage", "no_comparable_date", "promotion_not_ready", "promotion_mismatch"}


def validate_metric(metric):
    """Reject illegal four-state combinations; preserve explicit true zero."""
    if not isinstance(metric, dict):
        raise NetshopApiError("指标须为对象")
    unit, status, value = metric.get("unit"), metric.get("status"), metric.get("value")
    reason = metric.get("reasonCode")
    if unit not in {"CNY_CENT", "COUNT", "RATIO", "MULTIPLE", "SECONDS"} or status not in {"available", "partial", "unavailable", "invalid"}:
        raise NetshopApiError("指标单位或状态无效")
    if metric.get("basis") not in BASES or metric.get("aggregation") not in {"sum", "ratio_of_sums", "source_value_only"}:
        raise NetshopApiError("指标口径无效")
    if reason is not None and reason not in REASONS:
        raise NetshopApiError("指标原因码无效")
    sources = metric.get("sourceIds")
    if not isinstance(sources, list) or len(sources) > 50 or any(not isinstance(s, str) or not s.strip() or len(s) > 200 for s in sources) or len(set(sources)) != len(sources):
        raise NetshopApiError("指标来源引用无效")
    if status in {"available", "partial"}:
        if type(value) not in {int, float} or not isfinite(value) or unit in {"CNY_CENT", "COUNT"} and (type(value) is not int or abs(value) > MAX_SAFE):
            raise NetshopApiError("指标数值无效")
        if not metric.get("sourceIds") or metric["basis"] == "unverified":
            raise NetshopApiError("有值指标须有可信来源")
    elif value is not None:
        raise NetshopApiError("不可用指标不能携带数值")
    if status == "available" and reason is not None or status != "available" and reason is None:
        raise NetshopApiError("指标原因与状态不一致")
    if status == "partial" and (metric["aggregation"] != "sum" or unit in {"RATIO", "MULTIPLE"}):
        raise NetshopApiError("部分覆盖不能冒充整期比率")
    if not isinstance(metric.get("coverageRef"), str) or not metric["coverageRef"].strip() or len(metric["coverageRef"]) > 200:
        raise NetshopApiError("指标必须绑定覆盖")
    if "numerator" in metric or "denominator" in metric:
        numerator, denominator = metric.get("numerator"), metric.get("denominator")
        if any(v is not None and (type(v) not in {int, float} or not isfinite(v)) for v in (numerator, denominator)):
            raise NetshopApiError("比率输入无效")
        if metric["aggregation"] != "ratio_of_sums" or status == "available" and (type(numerator) not in {int, float} or type(denominator) not in {int, float} or not isfinite(numerator) or not isfinite(denominator) or denominator <= 0):
            raise NetshopApiError("比率分子分母与可用状态不一致")
        if status == "available":
            expected = numerator/denominator
            if not isfinite(expected) or abs(expected-value) > 1e-12*max(1, abs(expected), abs(value)):
                raise NetshopApiError("比率与已提供分子分母不一致")
    return metric


def compare_metrics(current, baseline):
    validate_metric(current); validate_metric(baseline)
    method = "percentage_points" if current["unit"] == "RATIO" else "relative_change"
    reason = "not_applicable" if current["unit"] != baseline["unit"] or current["basis"] != baseline["basis"] or sorted(current["sourceIds"]) != sorted(baseline["sourceIds"]) else "incomplete_baseline" if current["status"] != "available" or baseline["status"] != "available" else "zero_denominator" if method == "relative_change" and baseline["value"] == 0 else "negative_baseline" if method == "relative_change" and baseline["value"] < 0 else None
    value = None if reason else (current["value"]-baseline["value"])*100 if method == "percentage_points" else (current["value"]-baseline["value"])/baseline["value"]
    if value is not None and not isfinite(value):
        value, reason = None, "unsafe_integer"
    return {"value": value, "method": method, "status": "unavailable" if reason else "available", "reasonCode": reason}


def validate_derived_money_per_count(metric):
    """Versioned fractional-cent unit price; original amounts stay integers."""
    if not isinstance(metric, dict) or any(type(metric.get(key)) is not str for key in ("metricSchemaVersion", "unit", "aggregation", "denominatorKind", "status", "basis")) or metric.get("reasonCode") is not None and type(metric.get("reasonCode")) is not str:
        raise NetshopApiError("派生货币单价枚举结构无效")
    if not isinstance(metric, dict) or metric.get("metricSchemaVersion") != "netshop-money-per-count-v1" or metric.get("unit") != "CNY_CENT_PER_COUNT" or metric.get("aggregation") != "ratio_of_sums" or metric.get("denominatorKind") not in {"clicks", "item_quantity", "transaction_customers_sum", "product_day_visitors_sum"} or metric.get("status") not in {"available", "unavailable", "invalid"} or "numerator" not in metric or "denominator" not in metric:
        raise NetshopApiError("派生货币单价版本、单位或分母定义无效")
    numerator, denominator = metric["numerator"], metric["denominator"]
    if any(v is not None and (type(v) is not int or abs(v) > MAX_SAFE) for v in (numerator, denominator)):
        raise NetshopApiError("派生货币单价须以安全整数分和次数计算")
    if metric["status"] == "available" and (type(numerator) is not int or type(denominator) is not int or denominator <= 0 or metric["denominatorKind"] == "clicks" and numerator < 0):
        raise NetshopApiError("派生货币单价分子分母无效")
    validate_metric({**metric, "unit": "RATIO"})
    if metric["status"] == "available" and metric["value"] != numerator/denominator:
        raise NetshopApiError("派生货币单价必须保留整数分/次数的未舍入商")
    return metric


def compare_derived_money_per_count(current, baseline):
    validate_derived_money_per_count(current); validate_derived_money_per_count(baseline)
    reason = "not_applicable" if current["denominatorKind"] != baseline["denominatorKind"] or current["basis"] != baseline["basis"] or sorted(current["sourceIds"]) != sorted(baseline["sourceIds"]) else "incomplete_baseline" if current["status"] != "available" or baseline["status"] != "available" else "zero_denominator" if baseline["value"] == 0 else "negative_baseline" if baseline["value"] < 0 else None
    value = None if reason else (current["value"]-baseline["value"])/baseline["value"]
    if value is not None and not isfinite(value): value, reason = None, "unsafe_integer"
    return {"value": value, "method": "relative_change", "status": "unavailable" if reason else "available", "reasonCode": reason}


def comparison_calendar(p):
    """Non-bijective month-end/leap dates remain null, never duplicate a day."""
    current = days(p["current"]["startDate"], p["current"]["endDate"])
    result = []
    candidates_by_kind = {k: days(p[k]["startDate"], p[k]["endDate"]) for k in ("previous", "yearAgo")}
    for i, day in enumerate(current):
        d = date.fromisoformat(day)
        row = {"date": day}
        for kind in ("previous", "yearAgo"):
            candidates = candidates_by_kind[kind]
            calendar = kind == "yearAgo" or p["rule"] in {"上一完整自然月", "上月对应日期，月末收敛"}
            if calendar:
                y, m = (d.year-1, d.month) if kind == "yearAgo" else ((d.year-1, 12) if d.month == 1 else (d.year, d.month-1))
                target = date(y, m, d.day).isoformat() if d.day <= monthrange(y, m)[1] else None
            else:
                target = candidates[i] if i < len(candidates) else None
            row[kind] = target if target in candidates else None
        result.append(row)
    return result


def period_groups(start, end, grain):
    selected = days(start, end)
    if grain == "seven_days":
        return [selected[i:i+7] for i in range(0, len(selected), 7)]
    if grain not in {"day", "week", "month"}:
        raise NetshopApiError("日期粒度无效")
    return grouped_dates(selected, grain)


def parse_identities(values, dimension, platforms, outlets):
    """Exact (platform, shop, dimension, ID), not names or independent ranks."""
    if not values or len(values) > MAX_IDENTITIES:
        raise NetshopApiError("精确商品配对须提供1至100个identity")
    result, seen = [], set()
    allowed_shops = {(o["platform"], o["shopName"]) for o in outlets}
    for raw in values:
        try: value = json.loads(raw)
        except (ValueError, TypeError) as error: raise NetshopApiError("identity必须为四项JSON数组") from error
        if not isinstance(value, list) or len(value) != 4 or any(not isinstance(v, str) or not v or len(v) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in v) for v in value):
            raise NetshopApiError("identity必须为平台/精确店铺/维度/ID")
        platform, name, kind, product = value
        if name != name.strip() or len(name) > 100:
            raise NetshopApiError("商品identity店铺须精确且不超过100字符")
        if kind != dimension or platform not in {"天猫", "京东"} or dimension == "sku" and platform != "京东" or platforms and platform not in platforms or allowed_shops and (platform, name) not in allowed_shops:
            raise NetshopApiError("商品identity不属于当前授权筛选范围", code="access_denied", status=403)
        key = tuple(value)
        if key in seen: raise NetshopApiError("identity不能重复")
        seen.add(key); result.append(key)
    return result


def coverage_for(platform, names, selected_dates, observed):
    missing = [{"shopKey": platform+"\x1f"+n, "dates": [d for d in selected_dates if (n, d) not in observed]} for n in names]
    expected = len(names)*len(selected_dates)
    covered = expected-sum(len(r["dates"]) for r in missing)
    return {"expectedShopDatePairs": expected, "coveredShopDatePairs": covered, "complete": expected > 0 and covered == expected, "missingByShop": [r for r in missing if r["dates"]], "truncated": False}


def validate_context(params):
    allowed = {"platform", "outlet", "dimension", "startDate", "endDate", "periodKind", "snapshotToken"}
    if set(params)-allowed or any(len(params.getlist(k)) != 1 for k in params if k not in {"platform", "outlet"}):
        raise NetshopApiError("共享请求包含未知或重复参数")
    platforms = params.getlist("platform")
    if not platforms or len(platforms) > 2 or len(set(platforms)) != len(platforms) or any(p not in {"天猫", "京东"} for p in platforms):
        raise NetshopApiError("共享请求须显式选择不重复平台")
    raw = params.getlist("outlet")
    if len(set(raw)) != len(raw): raise NetshopApiError("outlet不能重复")
    outlets = parse_outlets(raw, platforms)
    kind, dimension = params.get("periodKind", "custom"), params.get("dimension", "spu")
    if kind not in PERIOD_KINDS or dimension not in {"sku", "spu"}: raise NetshopApiError("共享日期意图或维度无效")
    if dimension == "sku" and "天猫" in platforms: raise NetshopApiError("天猫SKU日经营未接入", code="not_applicable", status=422)
    p = periods(params.get("startDate"), params.get("endDate"), kind)
    token = params.get("snapshotToken")
    if token is not None and (len(token) != 64 or any(c not in "0123456789abcdef" for c in token)):
        raise NetshopApiError("snapshotToken无效")
    return {"platforms": sorted(platforms), "outlets": outlets, "dimension": dimension, "kind": kind, "periods": p, "token": token}


def consistent_sources(read_versions, loader, attempts=2):
    """Vector equality only on each domain's typed key; no cross-token compare."""
    if attempts not in {1, 2}: raise NetshopApiError("版本重读预算无效")
    for _ in range(attempts):
        before = read_versions()
        payload = loader(before)
        if before == read_versions(): return payload, before
    raise NetshopApiError("参与来源版本持续变化，请重读", code="insights_revision_changed", status=409)


def authorized_stores(principal):
    """Return enabled Store objects for store-bound accounts, or None otherwise."""
    if not principal.store_keys:
        return None
    from access_control.store_scope import StoreScopeError, resolve_principal_stores
    try:
        return resolve_principal_stores(principal.store_keys)
    except StoreScopeError as error:
        raise NetshopApiError(str(error), code="access_denied", status=403) from error


def authorized_shop_keys(principal):
    stores = authorized_stores(principal)
    if stores is None:
        return None
    return {(store.platform, store.netshop_shop_name) for store in stores}


def enforce_raw_outlet_params(principal, raw_values):
    """Reject whitespace, case, 'all', or foreign-store variants before parsing strips them."""
    allowed = authorized_shop_keys(principal)
    if allowed is None:
        return
    for raw in raw_values:
        if raw.count("\x1f") != 1:
            raise NetshopApiError("请求包含无效或无权读取的店铺", code="access_denied", status=403)
        platform, shop_name = raw.split("\x1f", 1)
        if (platform, shop_name) not in allowed:
            raise NetshopApiError("请求包含当前账号无权读取的店铺", code="access_denied", status=403)


def bind_store_querydict(principal, params):
    """For store-bound accounts, reject foreign/variant platform/outlet and fill omitted ones."""
    stores = authorized_stores(principal)
    if stores is None:
        return params
    allowed_platforms = sorted({store.platform for store in stores})
    allowed_pairs = {(store.platform, store.netshop_shop_name) for store in stores}
    req_platforms = params.getlist("platform")
    if any(p not in allowed_platforms for p in req_platforms):
        raise NetshopApiError("请求包含当前账号无权读取的网店平台", code="access_denied", status=403)
    enforce_raw_outlet_params(principal, params.getlist("outlet"))
    effective_platforms = list(dict.fromkeys(req_platforms)) if req_platforms else allowed_platforms
    effective_outlets = params.getlist("outlet")
    if not effective_outlets:
        effective_outlets = sorted(
            f"{p}\x1f{s}" for p, s in allowed_pairs if p in effective_platforms
        )
    if not effective_outlets:
        raise NetshopApiError("当前账号没有可读取的网店店铺范围", code="access_denied", status=403)
    bound = params.copy()
    if not req_platforms:
        bound.setlist("platform", effective_platforms)
    if not params.getlist("outlet"):
        bound.setlist("outlet", effective_outlets)
    return bound


def enforce_netshop_store_scope(principal, platforms, outlets):
    """Independently enforce store-bound scope on Django; auto-fill omitted outlets."""
    stores = authorized_stores(principal)
    if stores is None:
        return list(platforms), list(outlets)
    allowed_platforms = {store.platform for store in stores}
    allowed_pairs = {(store.platform, store.netshop_shop_name) for store in stores}
    if any(p not in allowed_platforms for p in platforms):
        raise NetshopApiError("共享平台超出权限", code="access_denied", status=403)
    effective_platforms = list(platforms) if platforms else sorted(allowed_platforms)
    if outlets:
        if any((o["platform"], o["shopName"]) not in allowed_pairs for o in outlets):
            raise NetshopApiError("请求包含当前账号无权读取的店铺", code="access_denied", status=403)
        return effective_platforms, list(outlets)
    filled = [
        {"platform": store.platform, "shopName": store.netshop_shop_name}
        for store in stores
        if store.platform in effective_platforms
    ]
    if not filled:
        raise NetshopApiError("当前账号没有可读取的网店店铺范围", code="access_denied", status=403)
    return effective_platforms, sorted(filled, key=lambda o: (o["platform"], o["shopName"]))


def require_supported_scope(principal):
    # Current signed scope is warehouses/channels/platforms (optionally + stores).
    # Netshop daily facts have no validated ERP-channel/warehouse attribution; fail closed.
    if principal.scope is None:
        return
    keys = set(principal.scope)
    if keys == {"platforms", "channels", "warehouses", "stores"}:
        if principal.scope.get("channels") or principal.scope.get("warehouses") or principal.scope.get("platforms") or not principal.scope.get("stores"):
            raise NetshopApiError("共享网店读取店铺范围格式无效", code="access_denied", status=403)
        authorized_stores(principal)
        return
    if keys != {"platforms", "channels", "warehouses"} or principal.scope.get("channels") or principal.scope.get("warehouses"):
        raise NetshopApiError("共享网店读取尚不支持渠道或仓库限制范围", code="access_denied", status=403)


_MCP_SERVICE_EMAIL_RE = re.compile(r"^mcp-[0-9a-f]{24}@service\.teruisi\.local$")


def actor_fence(principal):
    email_lower = principal.email.lower()
    if email_lower == "local-admin@teruisi.local" or _MCP_SERVICE_EMAIL_RE.fullmatch(email_lower):
        if principal.role != "admin" or principal.scope is not None:
            raise NetshopApiError("保留边缘身份的角色或范围无效", code="access_denied", status=403)
        # This precise identity is accepted only after verify_principal at the
        # reader boundary. The existing Edge, not forwarded Host headers, owns
        # explicit local-access/build/loopback or CODEX_MCP_TOKEN flags. No absent-user fallback.
        from django.conf import settings
        kind = "reserved_mcp_edge" if email_lower.startswith("mcp-") else "reserved_edge"
        return {"email": principal.email, "role": "admin", "scope": None, "kind": kind, "version": "netshop-insights-reserved-edge-v1", "deployment": {"environment": settings.DJANGO_ENVIRONMENT, "processRole": settings.DJANGO_PROCESS_ROLE, "debug": settings.DEBUG}}
    from access_control.models import AppUser
    actor = AppUser.objects.filter(email=principal.email.lower()).values("email", "role", "status", "scope", "version").first()
    if not actor or actor["status"] != "active" or actor["role"] != principal.role or actor["scope"] != principal.scope:
        raise NetshopApiError("当前账号或数据权限已变化", code="access_denied", status=403)
    scope_val = actor["scope"]
    if isinstance(scope_val, dict):
        keys = ("channels", "platforms", "stores", "warehouses") if "stores" in scope_val else ("channels", "platforms", "warehouses")
        scope_val = {k: scope_val.get(k, []) for k in keys if k in scope_val}
    return {**actor, "scope": scope_val, "kind": "persisted_user"}


def context_versions(platform, names, revision):
    vector = source_versions(platform, names, revision)
    # Every effective shop/source member is explicit. The absence of a scope
    # revision is represented, not silently omitted from the advertised vector.
    for name in names:
        for source in ("product", "promotion"):
            vector.setdefault(source+":"+platform+"\x1f"+name, "absent")
    return vector


def _context_budget(deadline):
    if time.monotonic() >= deadline:
        raise NetshopApiError("共享来源读取超出预算", code="source_not_ready", status=503)


def read_context(principal, spec, *, deadline=None):
    started = time.monotonic()
    if deadline is not None and (type(deadline) not in {int, float} or not isfinite(deadline)):
        raise NetshopApiError("共享内部读取期限无效")
    deadline = started + 65 if deadline is None else min(deadline, started + 65)
    _context_budget(deadline)

    def fence(execute, sql, params, many, context):
        statement = re.sub(r"\A(?:\s+|/\*[\s\S]*?\*/|--[^\n]*(?:\n|$))*", "", str(sql))
        reading = re.match(r"(?:SELECT|WITH|SHOW|EXPLAIN)\b", statement, re.I) is not None
        if reading:
            _context_budget(deadline)
        value = execute(sql, params, many, context)
        if reading:
            _context_budget(deadline)
        return value

    def _run():
        # The standalone shared route owns the same fence as enclosing columns;
        # nested readers can only shrink this deadline, never restart its budget.
        with connection.execute_wrapper(fence):
            return _read_context(principal, spec, deadline=deadline)

    if not can_use_cache(principal):
        return _run()

    rev = revision_value()
    actor = actor_fence(principal)
    cache_spec = {k: v for k, v in spec.items() if k != "token"}

    def _validate():
        if revision_value() != rev:
            raise NetshopApiError("共享范围版本已变化", code="insights_revision_changed", status=409)
        if actor_fence(principal) != actor:
            raise NetshopApiError("取数期间账号权限版本已变化", code="access_denied", status=403)

    payload = cached_netshop_read("insights-context", principal, cache_spec, rev, _run, _validate)
    if spec.get("token") and payload.get("snapshotToken") != spec["token"]:
        raise NetshopApiError("共享范围版本已变化", code="insights_revision_changed", status=409)
    return payload


def _read_context(principal, spec, *, deadline):
    _context_budget(deadline)
    actor = actor_fence(principal)
    if time.monotonic() > deadline: raise NetshopApiError("共享来源读取超出预算", code="source_not_ready", status=503)
    require_supported_scope(principal)
    stores = authorized_stores(principal)
    if stores is not None:
        eff_platforms, eff_outlets = enforce_netshop_store_scope(principal, spec["platforms"], spec["outlets"])
        spec = {**spec, "platforms": eff_platforms, "outlets": eff_outlets}
    elif principal.scope is not None and (not principal.scope["platforms"] or set(spec["platforms"])-set(principal.scope["platforms"])):
        raise NetshopApiError("共享平台超出权限", code="access_denied", status=403)
    def load(before):
        _context_budget(deadline)
        effective, coverages, capabilities, freshness, sampled = [], {}, [], [], {}
        for platform in spec["platforms"]:
            names = [o["shopName"] for o in spec["outlets"] if o["platform"] == platform]
            if not spec["outlets"]:
                names = discover_insight_shop_names(platform, MAX_SHOPS + 1)
            effective.extend(platform+"\x1f"+n for n in names)
            if len(effective) > MAX_SHOPS: raise NetshopApiError("授权店铺超过50家，请缩小范围", code="quality_incomplete", status=422)
            sampled[platform] = context_versions(platform, names, before)
            completed = NetshopImportBatch.objects.filter(status="completed", platform=platform).values("id")
            product = ("jd_sku_daily", spec["dimension"]+"_daily") if platform == "京东" else ("tmall_product_daily", "spu_daily")
            promotion = ("jd_promotion", "ad") if platform == "京东" else ("tmall_promotion", "promotion_daily")
            for source, dataset, fields in [(*product, PRODUCT_FIELDS), (*promotion, PROMOTION_FIELDS)]:
                base = NetshopRow.objects.filter(platform=platform, shop_name__in=names, source=source, dataset=dataset, last_import_batch_id__in=completed)
                ref = source+":"+dataset+":"+platform
                freshness.append({"sourceId": ref, "dataThrough": source_latest_date(base, platform, names, source, dataset)})
                # Coverage of each actual comparison window, never union/max-day.
                for kind in ("current", "previous", "yearAgo"):
                    if time.monotonic() > deadline: raise NetshopApiError("共享来源读取超出预算", code="source_not_ready", status=503)
                    w = spec["periods"][kind]
                    rows = base.filter(business_date__gte=w["startDate"], business_date__lt=w["endExclusive"])
                    annotations = {"rows": Count("id"), **{k: Count("id", filter=NumericMetricPresent(aliases)) for k, aliases in fields.items()}}
                    if source == "tmall_promotion":
                        annotations["grossAttributedPayment"] = Count(
                            "id",
                            filter=NumericMetricPresent(("grossTransactionAmountCents", "总成交金额")),
                        )
                    observed = {(r["shop_name"], r["business_date"]): r for r in rows.values("shop_name", "business_date").annotate(**annotations)}
                    dates = days(w["startDate"], w["endDate"])
                    coverage_ref = ref+":"+kind
                    c = coverage_for(platform, names, dates, observed)
                    coverages[coverage_ref] = c
                    use_tmall_gross = (
                        source == "tmall_promotion"
                        and bool(observed)
                        and sum(r["attributedPayment"] for r in observed.values()) == 0
                        and all(r["grossAttributedPayment"] == r["rows"] for r in observed.values())
                    )
                    for key in fields:
                        field_key = "grossAttributedPayment" if (key == "attributedPayment" and use_tmall_gross) else key
                        valid = sum(r[field_key] == r["rows"] for r in observed.values())
                        capabilities.append({"sourceId": ref, "period": kind, "field": key, "coverageRef": coverage_ref, "presentShopDatePairs": valid, "status": "available" if c["complete"] and valid == c["expectedShopDatePairs"] else "unavailable", "reasonCode": None if c["complete"] and valid == c["expectedShopDatePairs"] else "missing_field" if valid < len(observed) else "missing_day" if observed else "no_records"})
        binding = {"schema": SCHEMA_VERSION, "principal": actor, "request": {k: v for k, v in spec.items() if k != "token"}, "effective": sorted(effective)}
        scope = _canonical_token(binding)
        vector = [{"domain": "netshop", "kind": "owning_revision", "scopeKey": scope, "revision": before}]
        for platform in spec["platforms"]:
            names = [k.split("\x1f")[1] for k in effective if k.startswith(platform+"\x1f")]
            vector.extend({"domain": "netshop", "kind": platform+":"+k, "scopeKey": scope, "revision": v} for k, v in sorted(sampled[platform].items()) if k != "netshop")
        token = _canonical_token({"scope": scope, "vector": vector})
        if spec["token"] and spec["token"] != token: raise NetshopApiError("共享范围版本已变化", code="insights_revision_changed", status=409)
        return {"schemaVersion": SCHEMA_VERSION, "requestId": str(uuid.uuid4()), "scopeKey": scope, "snapshotToken": token,
                "requestedScope": {"platforms": spec["platforms"], "shopKeys": [o["platform"]+"\x1f"+o["shopName"] for o in spec["outlets"]], "dimension": spec["dimension"], "periodKind": spec["kind"]},
                "effectiveScope": {"platforms": spec["platforms"], "shopKeys": sorted(effective), "dimension": spec["dimension"], "periodKind": spec["kind"]},
                "periods": spec["periods"], "calendar": comparison_calendar(spec["periods"]), "sourceRevisions": vector,
                "coverageBySource": coverages, "capabilities": capabilities, "freshness": freshness,
                "limitations": ["商品人数为商品×日累计；SKU/SPU不可相加", "字段能力不是映射、归因窗口或推广聚合一致性证明", "ERP/财报/库存须由所属consumer独立读取并验证修订向量"]}
    payload, _ = consistent_sources(revision_value, load)
    # Source vectors also have their own guards; global revision guards domain
    # writes, and this final comparison explicitly validates all vector members.
    expected = []
    for platform in spec["platforms"]:
        names = [k.split("\x1f")[1] for k in payload["effectiveScope"]["shopKeys"] if k.startswith(platform+"\x1f")]
        expected.extend({"domain": "netshop", "kind": platform+":"+k, "scopeKey": payload["scopeKey"], "revision": v} for k, v in sorted(context_versions(platform, names, payload["sourceRevisions"][0]["revision"]).items()) if k != "netshop")
    if expected != payload["sourceRevisions"][1:]: raise NetshopApiError("共享来源向量已变化", code="insights_revision_changed", status=409)
    if time.monotonic() > deadline: raise NetshopApiError("共享来源读取超出预算", code="source_not_ready", status=503)
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 2*1024*1024:
        raise NetshopApiError("共享来源响应超过2MiB，请缩小范围", code="quality_incomplete", status=422)
    if actor_fence(principal) != actor:
        raise NetshopApiError("取数期间账号权限版本已变化", code="access_denied", status=403)
    if time.monotonic() > deadline: raise NetshopApiError("共享来源读取超出预算", code="source_not_ready", status=503)
    return payload
