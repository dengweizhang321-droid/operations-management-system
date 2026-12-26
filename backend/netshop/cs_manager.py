"""Read-only JD customer-service manager (客服管家) figures.

Three daily sources feed it, all stored as ordinary `NetshopRow` facts:
`jd_cs_reception` (one shop-total row plus one row per service account per
day), `jd_cs_promoted_orders` and `jd_cs_recommended_orders` (order lines).
Promoted and recommended orders are reported side by side with an overlap
count; they are never added together. The buyer account is not stored.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
import json
from pathlib import Path
import re

from django.db.models import Count, Exists, FloatField, OuterRef, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone

from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopRow

PLATFORM = "京东"
RECEPTION = ("jd_cs_reception", "cs_reception_daily")
PROMOTED = ("jd_cs_promoted_orders", "cs_promoted_order_daily")
RECOMMENDED = ("jd_cs_recommended_orders", "cs_recommended_order_daily")
MAX_RANGE_DAYS = 92
DEFAULT_RANGE_DAYS = 7
WAITER_LIMIT = 200
ORDER_PAGE_MAX = 50
ROW_HARD_LIMIT = 40000
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PARAMS = {"shop", "startDate", "endDate", "orderType", "orderPage", "orderPageSize", "orderKeyword"}


def _completed():
    return Exists(NetshopImportBatch.objects.filter(id=OuterRef("last_import_batch_id"), status="completed"))


def _date_param(value: str, label: str) -> date:
    if not _DATE.fullmatch(value):
        raise NetshopApiError(f"{label}必须是 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise NetshopApiError(f"{label}不是有效日期") from error


def _positive(raw: str | None, fallback: int, label: str, maximum: int) -> int:
    if raw is None or raw == "":
        return fallback
    if not raw.isdigit() or raw.startswith("0"):
        raise NetshopApiError(f"{label}必须为十进制正整数")
    value = int(raw)
    if value > maximum:
        raise NetshopApiError(f"{label}超出允许范围")
    return value


def validate_cs_manager_query(params) -> dict[str, object]:
    if set(params) - _PARAMS or any(len(params.getlist(key)) != 1 for key in params):
        raise NetshopApiError("客服管家请求包含未知或重复参数")
    shop = params.get("shop", "").strip()
    if len(shop) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in shop):
        raise NetshopApiError("店铺名称无效")
    end_text = params.get("endDate") or (timezone.localdate() - timedelta(days=1)).isoformat()
    end = _date_param(end_text, "endDate")
    start = _date_param(params["startDate"], "startDate") if params.get("startDate") else end - timedelta(days=DEFAULT_RANGE_DAYS - 1)
    if start > end:
        raise NetshopApiError("startDate 不能晚于 endDate")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise NetshopApiError(f"统计期间最多 {MAX_RANGE_DAYS} 天")
    order_type = params.get("orderType", "promoted")
    if order_type not in {"promoted", "recommended"}:
        raise NetshopApiError("orderType 只能是 promoted 或 recommended")
    keyword = params.get("orderKeyword", "").strip()
    if len(keyword) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in keyword):
        raise NetshopApiError("订单关键词最多80字符且不能含控制字符")
    return {
        "shop": shop, "start": start, "end": end, "orderType": order_type, "orderKeyword": keyword,
        "orderPage": _positive(params.get("orderPage"), 1, "orderPage", 10000),
        "orderPageSize": _positive(params.get("orderPageSize"), 20, "orderPageSize", ORDER_PAGE_MAX),
    }


def _rows(source: tuple[str, str], shop: str, start: date, end: date, allowed_stores: set[str] | None = None):
    qs = NetshopRow.objects.filter(
        source=source[0], dataset=source[1], platform=PLATFORM,
        business_date__gte=start.isoformat(), business_date__lte=end.isoformat(),
    ).filter(_completed())
    if allowed_stores is not None:
        qs = qs.filter(shop_name__in=allowed_stores)
    return qs.filter(shop_name=shop) if shop else qs


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    return float(value) if isinstance(value, (int, float)) else None


def _text(raw, key: str) -> str:
    value = raw.get(key) if isinstance(raw, dict) else None
    return value.strip() if isinstance(value, str) else ""


class _Totals:
    """Sums plus weighted averages over reception rows."""

    def __init__(self):
        self.sums: dict[str, float] = defaultdict(float)
        self.seen: set[str] = set()
        self.weighted: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])

    def add(self, m: dict):
        for key in ("consultCount", "receptionCount", "preSaleCustomers", "promotedCustomers", "promotedOrders",
                    "promotedQuantity", "promotedAmountCents", "evaluationCount", "goodEvaluationCount",
                    "badEvaluationCount", "recommendCustomers", "recommendOrderCustomers", "recommendOrders",
                    "recommendAmountCents"):
            value = _num(m.get(key))
            if value is not None:
                self.sums[key] += value
                self.seen.add(key)
        reception = _num(m.get("receptionCount"))
        evaluations = _num(m.get("evaluationCount"))
        for key, weight in (("responseAvgSeconds", reception), ("firstResponseAvgSeconds", reception),
                            ("response30sRate", reception), ("satisfiedRate", evaluations)):
            value = _num(m.get(key))
            if value is not None and weight is not None and weight > 0:
                self.weighted[key][0] += value * weight
                self.weighted[key][1] += weight

    def total(self, key):
        return self.sums[key] if key in self.seen else None

    def average(self, key):
        numerator, weight = self.weighted[key]
        return numerator / weight if weight > 0 else None

    def ratio(self, numerator_key, denominator_key):
        top, bottom = self.total(numerator_key), self.total(denominator_key)
        return top / bottom if top is not None and bottom and bottom > 0 else None


def _totals_of(rows) -> _Totals:
    totals = _Totals()
    for metrics in rows:
        totals.add(metrics if isinstance(metrics, dict) else {})
    return totals


def _kpi_values(totals: _Totals) -> dict[str, float | None]:
    return {
        "consultCount": totals.total("consultCount"),
        "receptionCount": totals.total("receptionCount"),
        "responseAvgSeconds": totals.average("responseAvgSeconds"),
        "firstResponseAvgSeconds": totals.average("firstResponseAvgSeconds"),
        "response30sRate": totals.average("response30sRate"),
        "satisfiedRate": totals.average("satisfiedRate"),
        "evaluationCount": totals.total("evaluationCount"),
        "badEvaluationCount": totals.total("badEvaluationCount"),
        "preSaleConversionRate": totals.ratio("promotedCustomers", "preSaleCustomers"),
        "promotedAmountCents": totals.total("promotedAmountCents"),
        "promotedOrders": totals.total("promotedOrders"),
    }


def _kpi_block(
    current: dict,
    previous: dict,
    *,
    comparable_current: dict | None = None,
    comparable: bool = True,
) -> dict[str, dict]:
    block = {}
    comp_cur = current if comparable_current is None else comparable_current
    for key, value in current.items():
        before = previous.get(key) if comparable else None
        cur_for_delta = comp_cur.get(key) if comparable else None
        change_ratio = (
            (cur_for_delta - before) / before
            if comparable and cur_for_delta is not None and before not in (None, 0)
            else None
        )
        entry = {
            "value": value,
            "previous": before,
            "changeRatio": change_ratio,
        }
        if comparable_current is not None:
            entry["comparableCurrent"] = cur_for_delta
        block[key] = entry
    return block


def _distinct_orders(qs) -> int:
    return qs.values("product_code").distinct().count()


def _sum_metric(qs, key: str) -> int | None:
    value = qs.aggregate(total=Sum(Cast(KeyTextTransform(key, "metrics_json"), FloatField())))["total"]
    return int(round(value)) if value is not None else None


def _order_summary(qs, *, paid: bool) -> dict[str, object]:
    summary = {
        "orderCount": _distinct_orders(qs),
        "lineCount": qs.count(),
        "amountCents": _sum_metric(qs, "amountCents"),
    }
    if paid:
        # Exported 推荐 orders carry no 实付, and a partial sum would look complete.
        # An empty cell is stored as JSON null (SQLite would even count its text), so test the key itself.
        lacking = Q(metrics_json__paidAmountCents=None) | Q(metrics_json__paidAmountCents__isnull=True)
        totals = qs.aggregate(
            lacking=Count("pk", filter=lacking),
            total=Sum(Cast(KeyTextTransform("paidAmountCents", "metrics_json"), FloatField())),
        )
        complete = totals["total"] is not None and totals["lacking"] == 0
        summary["paidAmountCents"] = int(round(totals["total"])) if complete else None
    return summary


def _waiter_table(shop: str, start: date, end: date, recommended_qs, allowed_stores: set[str] | None = None) -> dict[str, object]:
    reception_rows = (
        _rows(RECEPTION, shop, start, end, allowed_stores).filter(warehouse_type="客服")
        .values_list("shop_name", "product_code", "metrics_json")[:ROW_HARD_LIMIT]
    )
    buckets: dict[tuple[str, str], _Totals] = {}
    for shop_name, waiter, metrics in reception_rows:
        waiter = (waiter or "").strip()
        if waiter:
            buckets.setdefault((shop_name, waiter), _Totals()).add(metrics if isinstance(metrics, dict) else {})
    recommended: dict[tuple[str, str], tuple[int, int | None]] = {}
    waiter_key = KeyTextTransform("客服账号", "raw_json")
    grouped = (
        recommended_qs.annotate(waiter=waiter_key)
        .values("shop_name", "waiter")
        .annotate(orders=Count("product_code", distinct=True),
                  amount=Sum(Cast(KeyTextTransform("amountCents", "metrics_json"), FloatField())))
    )
    for item in grouped:
        waiter = (item["waiter"] or "").strip()
        if waiter:
            recommended[(item["shop_name"], waiter)] = (
                int(item["orders"]), int(round(item["amount"])) if item["amount"] is not None else None,
            )
    rows = []
    for key in set(buckets) | set(recommended):
        totals = buckets.get(key) or _Totals()
        orders, amount = recommended.get(key, (None, None))
        rows.append({
            "shopName": key[0], "waiter": key[1],
            "consultCount": totals.total("consultCount"),
            "receptionCount": totals.total("receptionCount"),
            "responseAvgSeconds": totals.average("responseAvgSeconds"),
            "response30sRate": totals.average("response30sRate"),
            "satisfiedRate": totals.average("satisfiedRate"),
            "promotedCustomers": totals.total("promotedCustomers"),
            "promotedOrders": totals.total("promotedOrders"),
            "promotedAmountCents": totals.total("promotedAmountCents"),
            "preSaleConversionRate": totals.ratio("promotedCustomers", "preSaleCustomers"),
            "recommendOrders": orders,
            "recommendAmountCents": amount,
        })
    rows.sort(key=lambda r: (-(r["promotedAmountCents"] or 0), -(r["receptionCount"] or 0), r["shopName"], r["waiter"]))
    total = len(rows)
    return {"items": rows[:WAITER_LIMIT], "total": total, "returned": min(total, WAITER_LIMIT), "truncated": total > WAITER_LIMIT}


def _order_page(spec: dict, promoted_qs, recommended_qs) -> dict[str, object]:
    is_promoted = spec["orderType"] == "promoted"
    qs, other = (promoted_qs, recommended_qs) if is_promoted else (recommended_qs, promoted_qs)
    keyword = spec["orderKeyword"]
    if keyword:
        qs = qs.filter(
            Q(product_code__icontains=keyword) | Q(product_name__icontains=keyword) | Q(sku_id__icontains=keyword)
            | Q(raw_json__客服账号__icontains=keyword)
        )
    total = qs.count()
    page, size = spec["orderPage"], spec["orderPageSize"]
    placed = KeyTextTransform("下单时间", "raw_json")
    page_rows = list(
        qs.annotate(placed=placed).order_by("-business_date", "-placed", "-id")
        .values_list("shop_name", "business_date", "product_code", "sku_id", "product_name", "warehouse_type",
                     "metrics_json", "raw_json")[(page - 1) * size: page * size]
    )
    ids = [row[2] for row in page_rows]
    both = set(other.filter(product_code__in=ids).values_list("product_code", flat=True)) if ids else set()
    items = []
    for shop_name, business_date, order_id, sku_id, product_name, status, metrics, raw in page_rows:
        m = metrics if isinstance(metrics, dict) else {}
        items.append({
            "shopName": shop_name, "businessDate": business_date, "orderId": order_id, "skuId": sku_id,
            "productName": product_name, "status": status,
            "quantity": _num(m.get("quantity")), "amountCents": _num(m.get("amountCents")),
            "paidAmountCents": None if is_promoted else _num(m.get("paidAmountCents")),
            "orderTime": _text(raw, "下单时间"),
            "contactTime": _text(raw, "咨询时间" if is_promoted else "推荐时间"),
            "payTime": "" if is_promoted else _text(raw, "支付时间"),
            "waiter": _text(raw, "客服账号"), "waiterGroup": _text(raw, "客服组"),
            "alsoInOther": order_id in both,
        })
    return {"type": spec["orderType"], "page": page, "pageSize": size, "total": total, "returned": len(items), "items": items}


def _expected_cs_manager_stores() -> list[str]:
    """Return enabled JD shop names configured with `cs_manager` autoimport."""
    root = Path(__file__).resolve().parents[2]
    accounts_path = root / "config" / "jd-store-accounts.json"
    rules_path = root / "backend" / "workflow" / "autoimport_rules.json"
    store_by_key: dict[str, str] = {}
    try:
        raw_accounts = json.loads(accounts_path.read_text(encoding="utf-8"))
        for item in raw_accounts.get("stores", []) if isinstance(raw_accounts, dict) else []:
            if (
                isinstance(item, dict)
                and item.get("platform") == PLATFORM
                and item.get("enabled", True) is not False
                and isinstance(item.get("storeKey"), str)
                and isinstance(item.get("shopName"), str)
                and item["shopName"].strip()
            ):
                store_by_key[item["storeKey"].strip()] = item["shopName"].strip()
    except (OSError, ValueError):
        return []
    if not store_by_key:
        return []
    try:
        raw_rules = json.loads(rules_path.read_text(encoding="utf-8"))
        configured: set[str] = set()
        for rule in raw_rules.get("rules", []) if isinstance(raw_rules, dict) else []:
            if (
                isinstance(rule, dict)
                and rule.get("enabled", True) is not False
                and rule.get("chain") == "jd_products"
                and isinstance(rule.get("sources"), list)
                and "cs_manager" in rule["sources"]
            ):
                key = str(rule.get("accountKey") or "").strip()
                if key in store_by_key:
                    configured.add(store_by_key[key])
        if configured:
            return sorted(configured)
    except (OSError, ValueError):
        pass
    return sorted(set(store_by_key.values()))


def read_cs_manager(spec: dict[str, object], *, allowed_stores: set[str] | None = None) -> dict[str, object]:
    shop, start, end = spec["shop"], spec["start"], spec["end"]
    if allowed_stores is not None:
        if not allowed_stores:
            raise NetshopApiError("当前账号没有可读取的京东店铺", code="access_denied", status=403)
        if shop and shop not in allowed_stores:
            raise NetshopApiError("请求包含当前账号无权读取的店铺", code="access_denied", status=403)
        if not shop and len(allowed_stores) == 1:
            shop = next(iter(allowed_stores))
    days = (end - start).days + 1
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=days - 1)

    stores_qs = NetshopRow.objects.filter(source=RECEPTION[0], dataset=RECEPTION[1], platform=PLATFORM).filter(_completed())
    if allowed_stores is not None:
        stores_qs = stores_qs.filter(shop_name__in=allowed_stores)
    stores = sorted(stores_qs.values_list("shop_name", flat=True).distinct()[:50])
    totals_rows = list(
        _rows(RECEPTION, shop, start, end, allowed_stores).filter(warehouse_type="店铺合计")
        .values_list("shop_name", "business_date", "metrics_json")[:ROW_HARD_LIMIT]
    )
    previous_rows = list(
        _rows(RECEPTION, shop, previous_start, previous_end, allowed_stores).filter(warehouse_type="店铺合计")
        .values_list("shop_name", "business_date", "metrics_json")[:ROW_HARD_LIMIT]
    )
    dates_by_store: dict[str, set[str]] = defaultdict(set)
    for shop_name, business_date, _metrics in totals_rows:
        if shop_name and business_date:
            dates_by_store[shop_name].add(business_date)

    prev_dates_by_store: dict[str, set[str]] = defaultdict(set)
    for shop_name, business_date, _metrics in previous_rows:
        if shop_name and business_date:
            prev_dates_by_store[shop_name].add(business_date)

    if shop:
        target_stores = [shop]
        covered = sorted(dates_by_store.get(shop, set()))
    else:
        expected_stores = _expected_cs_manager_stores()
        if allowed_stores is not None:
            expected_stores = [name for name in expected_stores if name in allowed_stores]
        target_stores = sorted(set(expected_stores) | set(dates_by_store) | set(prev_dates_by_store))
        if expected_stores:
            all_expected_dates = set().union(*(dates_by_store.get(name, set()) for name in expected_stores))
            covered = sorted(
                day for day in all_expected_dates
                if all(day in dates_by_store.get(name, set()) for name in expected_stores)
            )
        else:
            covered = sorted({row[1] for row in totals_rows if row[1]})

    store_coverage = {}
    previous_store_coverage = {}
    for store_name in target_stores:
        store_dates = sorted(dates_by_store.get(store_name, set()))
        prev_store_dates = sorted(prev_dates_by_store.get(store_name, set()))
        store_coverage[store_name] = {
            "coveredDays": len(store_dates),
            "requestedDays": days,
            "missingDays": days - len(store_dates),
            "latestDate": store_dates[-1] if store_dates else None,
        }
        previous_store_coverage[store_name] = {
            "coveredDays": len(prev_store_dates),
            "requestedDays": days,
            "missingDays": days - len(prev_store_dates),
            "latestDate": prev_store_dates[-1] if prev_store_dates else None,
        }

    current_totals = _totals_of(row[2] for row in totals_rows)
    current_stores = {s for s, ds in dates_by_store.items() if ds}
    previous_stores = {s for s, ds in prev_dates_by_store.items() if ds}
    comparability_note: str | None = None
    comparable_stores: list[str]
    excluded_stores: list[str] = []

    if shop:
        comparable_stores = [shop] if (shop in current_stores and shop in previous_stores) else []
        kpis = _kpi_block(
            _kpi_values(current_totals),
            _kpi_values(_totals_of(row[2] for row in previous_rows)),
            comparable=True,
        )
    else:
        # All-store summary (`shop == ""`): never divide 4-store current total by 3-store previous total!
        # Compute WoW over the intersection of stores completely covered across all `days` in BOTH periods
        # (preserving single-store parity when the exact same single store is observed in both periods).
        full_both_stores = sorted(
            s
            for s in (current_stores & previous_stores)
            if len(dates_by_store.get(s, set())) == days and len(prev_dates_by_store.get(s, set())) == days
        )
        all_observed = sorted(current_stores | previous_stores)
        all_equal_full = (
            bool(current_stores)
            and current_stores == previous_stores
            and len(full_both_stores) == len(current_stores)
        )
        single_same_store = (
            len(all_observed) == 1 and current_stores == previous_stores
        )
        if all_equal_full or single_same_store:
            comparable_stores = all_observed
            kpis = _kpi_block(
                _kpi_values(current_totals),
                _kpi_values(_totals_of(row[2] for row in previous_rows)),
                comparable=True,
            )
        elif full_both_stores:
            comparable_stores = full_both_stores
            comp_set = set(full_both_stores)
            excluded_stores = [s for s in all_observed if s not in comp_set]
            comp_cur_totals = _totals_of(m for s, _d, m in totals_rows if s in comp_set)
            comp_prev_totals = _totals_of(m for s, _d, m in previous_rows if s in comp_set)
            comparability_note = (
                f"本期覆盖 {len(current_stores)} 店、上期覆盖 {len(previous_stores)} 店；"
                f"为避免不等店硬加导致假环比，环比仅按两期均完整覆盖 {days} 天的 "
                f"{len(full_both_stores)} 家可比店铺交集（{'、'.join(full_both_stores)}）计算。"
            )
            kpis = _kpi_block(
                _kpi_values(current_totals),
                _kpi_values(comp_prev_totals),
                comparable_current=_kpi_values(comp_cur_totals),
                comparable=True,
            )
        else:
            comparable_stores = []
            excluded_stores = all_observed if previous_stores or current_stores else []
            if current_stores or previous_stores:
                comparability_note = (
                    f"本期覆盖店铺（{len(current_stores)}家）与上期覆盖店铺（{len(previous_stores)}家）"
                    f"无共同完整覆盖 {days} 天的可比交集，环比已置空。"
                )
            kpis = _kpi_block(
                _kpi_values(current_totals),
                {},
                comparable=False,
            )

    per_day: dict[str, _Totals] = {}
    for _shop_name, business_date, metrics in totals_rows:
        per_day.setdefault(business_date, _Totals()).add(metrics if isinstance(metrics, dict) else {})
    covered_set = set(covered)
    daily = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).isoformat()
        totals = per_day.get(day)
        daily.append({
            "date": day, "covered": day in covered_set,
            "consultCount": totals.total("consultCount") if totals else None,
            "receptionCount": totals.total("receptionCount") if totals else None,
            "promotedCustomers": totals.total("promotedCustomers") if totals else None,
            "promotedAmountCents": totals.total("promotedAmountCents") if totals else None,
        })

    promoted_qs = _rows(PROMOTED, shop, start, end, allowed_stores)
    recommended_qs = _rows(RECOMMENDED, shop, start, end, allowed_stores)
    overlap = _distinct_orders(promoted_qs.filter(product_code__in=recommended_qs.values("product_code")))
    promoted_summary = _order_summary(promoted_qs, paid=False)
    recommended_summary = _order_summary(recommended_qs, paid=True)
    recommended_summary.update({
        "customers": current_totals.total("recommendCustomers"),
        "orderCustomers": current_totals.total("recommendOrderCustomers"),
        "conversionRate": current_totals.ratio("recommendOrderCustomers", "recommendCustomers"),
        "summaryOrders": current_totals.total("recommendOrders"),
        "summaryAmountCents": current_totals.total("recommendAmountCents"),
    })
    return {
        "stores": stores,
        "shop": shop,
        "period": {"startDate": start.isoformat(), "endDate": end.isoformat(), "days": days,
                   "previousStartDate": previous_start.isoformat(), "previousEndDate": previous_end.isoformat()},
        "coverage": {
            "coveredDays": len(covered),
            "requestedDays": days,
            "latestDate": covered[-1] if covered else None,
            "storeCoverage": store_coverage,
        },
        "previousStoreCoverage": previous_store_coverage,
        "comparability": {
            "comparable": len(comparable_stores) > 0 and not excluded_stores,
            "intersectionComparable": len(comparable_stores) > 0,
            "comparableStores": comparable_stores,
            "excludedStores": excluded_stores,
            "comparabilityNote": comparability_note,
        },
        "comparabilityNote": comparability_note,
        "storeCoverage": store_coverage,
        "kpis": kpis,
        "daily": daily,
        "promotedVsRecommended": {
            "promoted": promoted_summary, "recommended": recommended_summary, "overlapOrders": overlap,
            "note": "两类订单口径不同、可能重合，不提供推荐与促成的合计。",
        },
        "waiters": _waiter_table(shop, start, end, recommended_qs, allowed_stores),
        "orders": _order_page(spec, promoted_qs, recommended_qs),
    }
