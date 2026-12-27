"""Lightweight read-only summaries for JD B2B analysis and netshop freshness/cutoff."""
from __future__ import annotations

from datetime import date
import re

from django.db.models import Count, Exists, Max, OuterRef, Sum

from .context_queries import discover_insight_shop_names, discover_shop_names, source_latest_date
from .errors import NetshopApiError
from .insights_common import actor_fence, require_supported_scope
from .models import NetshopImportBatch, NetshopRow
from .query import revision_value
from .read_cache import cached_netshop_read, can_use_cache
from .store_overview import NumericMetricPresent


def _num_val(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _int_val(value):
    n = _num_val(value)
    return int(round(n)) if n is not None else None


def validate_b2b_summary_query(params) -> dict[str, str]:
    allowed = {"startDate", "endDate"}
    if set(params) - allowed or any(len(params.getlist(k)) != 1 for k in params):
        raise NetshopApiError("企业购汇总请求包含未知或重复参数")
    start_date = (params.get("startDate") or "").strip()
    end_date = (params.get("endDate") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start_date) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date):
        raise NetshopApiError("企业购起止日期必须为 YYYY-MM-DD")
    try:
        s = date.fromisoformat(start_date)
        e = date.fromisoformat(end_date)
    except ValueError as error:
        raise NetshopApiError("企业购起止日期不是有效自然日") from error
    days_count = (e - s).days + 1
    if days_count < 1 or days_count > 366:
        raise NetshopApiError("企业购统计区间须为 1 至 366 天")
    return {"startDate": start_date, "endDate": end_date, "requestedDays": str(days_count)}


def _compute_b2b_summary(spec: dict[str, str]) -> dict[str, object]:
    start_date = spec["startDate"]
    end_date = spec["endDate"]
    requested_days = int(spec["requestedDays"])
    jd_shops = discover_shop_names("京东", 50)
    if not jd_shops:
        return {"startDate": start_date, "endDate": end_date, "latestB2bDate": None, "shops": []}

    completed = NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"), status="completed", platform="京东"
    )
    completed_ids = NetshopImportBatch.objects.filter(status="completed", platform="京东").values("id")

    b2b_base = NetshopRow.objects.filter(
        source="jd_b2b", dataset="b2b_daily", platform="京东", shop_name__in=jd_shops,
        last_import_batch_id__in=completed_ids,
    )
    latest_b2b_date = source_latest_date(b2b_base, "京东", jd_shops, "jd_b2b", "b2b_daily")

    # 优先读取完整覆盖的商品日报 SPU 汇总作为全店成交分母（与店铺全景一致），无完整商品日报时回退商智交易概况
    spu_totals: dict[str, int] = {}
    for row in (
        NetshopRow.objects.filter(
            source="jd_sku_daily", dataset="spu_daily", platform="京东", shop_name__in=jd_shops,
            business_date__gte=start_date, business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values("shop_name")
        .annotate(
            covered_days=Count("business_date", distinct=True),
            rows=Count("id"),
            payment_present=Count("id", filter=NumericMetricPresent(("transactionAmountCents", "成交金额"))),
            payment=Sum("transaction_amount_cents"),
        )
    ):
        if int(row["covered_days"] or 0) == requested_days and int(row["payment_present"] or 0) == int(row["rows"] or 0):
            spu_totals[row["shop_name"]] = int(row["payment"] or 0)

    trade_totals: dict[str, dict[str, object]] = {}
    missing_spu_shops = [s for s in jd_shops if s not in spu_totals]
    if missing_spu_shops:
        for shop_name, bdate, metrics in (
            NetshopRow.objects.filter(
                source="jd_shop_overview", dataset="trade_overview", platform="京东",
                shop_name__in=missing_spu_shops, business_date__gte=start_date, business_date__lte=end_date,
            )
            .filter(Exists(completed))
            .values_list("shop_name", "business_date", "metrics_json")
        ):
            m = metrics if isinstance(metrics, dict) else {}
            amt = _int_val(m.get("transactionAmountCents"))
            if amt is not None and bdate:
                bucket = trade_totals.setdefault(shop_name, {"dates": set(), "amount": 0})
                bucket["dates"].add(bdate)
                bucket["amount"] = int(bucket["amount"]) + amt

    per_shop_agg: dict[str, dict[str, object]] = {}
    b2b_qs = (
        NetshopRow.objects.filter(
            source="jd_b2b", dataset="b2b_daily", platform="京东", shop_name__in=jd_shops,
            business_date__gte=start_date, business_date__lte=end_date,
        )
        .filter(Exists(completed))
        .values_list("shop_name", "business_date", "sku_id", "product_name", "warehouse_type", "metrics_json", "raw_json")
    )
    for shop_name, bdate, sku_id, pname, wtype, metrics, raw in b2b_qs:
        agg = per_shop_agg.setdefault(
            shop_name,
            {
                "dates": set(),
                "payment": 0,
                "orders": 0,
                "quantity": 0,
                "customers": 0,
                "byBu": {},
                "byProd": {},
                "byProv": {},
            },
        )
        if bdate:
            agg["dates"].add(bdate)
        m = metrics if isinstance(metrics, dict) else {}
        r = raw if isinstance(raw, dict) else {}
        amt = _int_val(m.get("transactionAmountCents"))
        if amt is None:
            raw_amt = _num_val(r.get("出库商品金额") or r.get("成交金额") or r.get("OrdAmt"))
            amt = int(round(raw_amt * 100)) if raw_amt is not None else 0
        ord_cnt = _int_val(m.get("transactionOrders"))
        if ord_cnt is None:
            ord_cnt = _int_val(r.get("出库父单量") or r.get("成交单量") or r.get("OrdNum")) or 0
        qty = _int_val(m.get("transactionQuantity"))
        if qty is None:
            qty = _int_val(r.get("出库商品件数") or r.get("成交商品件数") or r.get("DealProNum")) or 0
        cust = _int_val(m.get("transactionCustomers"))
        if cust is None:
            cust = _int_val(r.get("出库人数") or r.get("成交客户数") or r.get("DealUser")) or 0

        agg["payment"] = int(agg["payment"]) + amt
        agg["orders"] = int(agg["orders"]) + ord_cnt
        agg["quantity"] = int(agg["quantity"]) + qty
        agg["customers"] = int(agg["customers"]) + cust

        bu = (wtype or str(r.get("业务类型") or r.get("BU") or "")).strip() or "未标注"
        bu_b = agg["byBu"].setdefault(bu, {"bu": bu, "paymentCents": 0, "orders": 0, "quantity": 0, "customers": 0})
        bu_b["paymentCents"] = int(bu_b["paymentCents"]) + amt
        bu_b["orders"] = int(bu_b["orders"]) + ord_cnt
        bu_b["quantity"] = int(bu_b["quantity"]) + qty
        bu_b["customers"] = int(bu_b["customers"]) + cust

        prov = str(r.get("省份") or r.get("ProvinceName") or "").strip() or "未标注"
        pv_b = agg["byProv"].setdefault(prov, {"province": prov, "paymentCents": 0, "orders": 0, "quantity": 0})
        pv_b["paymentCents"] = int(pv_b["paymentCents"]) + amt
        pv_b["orders"] = int(pv_b["orders"]) + ord_cnt
        pv_b["quantity"] = int(pv_b["quantity"]) + qty

        pkey = (sku_id or pname or "").strip()
        if pkey:
            pr_b = agg["byProd"].setdefault(
                pkey,
                {
                    "skuId": (sku_id or "").strip(),
                    "productName": str(r.get("商品名称") or r.get("ProName") or "").strip() or (pname or pkey).strip(),
                    "category": str(r.get("三级类目") or r.get("ThirdCategoryName") or "").strip(),
                    "paymentCents": 0,
                    "orders": 0,
                    "quantity": 0,
                    "customers": 0,
                },
            )
            pr_b["paymentCents"] = int(pr_b["paymentCents"]) + amt
            pr_b["orders"] = int(pr_b["orders"]) + ord_cnt
            pr_b["quantity"] = int(pr_b["quantity"]) + qty
            pr_b["customers"] = int(pr_b["customers"]) + cust

    entries = []
    for shop_name in jd_shops:
        shop_payment = spu_totals.get(shop_name)
        if shop_payment is None and shop_name in trade_totals:
            tb = trade_totals[shop_name]
            if len(tb["dates"]) == requested_days:
                shop_payment = int(tb["amount"])
        agg = per_shop_agg.get(shop_name)
        b2b_summary = None
        if agg is not None:
            b2b_pay = int(agg["payment"])
            share = (
                round(b2b_pay / shop_payment, 6)
                if shop_payment is not None and shop_payment > 0 and b2b_pay <= shop_payment
                else None
            )
            b2b_summary = {
                "coveredDays": len(agg["dates"]),
                "requestedDays": requested_days,
                "paymentCents": b2b_pay,
                "orders": int(agg["orders"]),
                "quantity": int(agg["quantity"]),
                "customers": int(agg["customers"]),
                "shareOfShopPayment": share,
                "byBu": sorted(agg["byBu"].values(), key=lambda x: (-int(x["paymentCents"]), str(x["bu"]))),
                "topProducts": sorted(agg["byProd"].values(), key=lambda x: (-int(x["paymentCents"]), str(x["skuId"])))[:30],
                "topProvinces": sorted(agg["byProv"].values(), key=lambda x: (-int(x["paymentCents"]), str(x["province"])))[:15],
            }
        # 仅保留有企业购数据或属于主营日经营网店的京东店铺
        if b2b_summary is not None or shop_payment is not None:
            entries.append(
                {
                    "shopKey": f"京东\x1f{shop_name}",
                    "shopName": shop_name,
                    "b2b": b2b_summary,
                    "shopPaymentCents": shop_payment,
                }
            )
    entries.sort(key=lambda item: (-(item["b2b"]["paymentCents"] if item["b2b"] else -1), item["shopName"]))
    return {
        "startDate": start_date,
        "endDate": end_date,
        "latestB2bDate": latest_b2b_date,
        "shops": entries,
    }


def read_b2b_summary(principal, spec: dict[str, str]) -> dict[str, object]:
    require_supported_scope(principal)
    if not can_use_cache(principal):
        return _compute_b2b_summary(spec)
    rev = revision_value()
    actor = actor_fence(principal)

    def _validate():
        if revision_value() != rev:
            raise NetshopApiError("企业购来源版本已变化", code="insights_revision_changed", status=409)
        if actor_fence(principal) != actor:
            raise NetshopApiError("企业购读取期间账号权限变化", code="access_denied", status=403)

    return cached_netshop_read("b2b-summary", principal, spec, rev, lambda: _compute_b2b_summary(spec), _validate)


def _compute_netshop_freshness(allowed_platforms: list[str]) -> dict[str, object]:
    shop_keys: list[str] = []
    by_platform: dict[str, dict[str, object]] = {}
    product_dates: list[str] = []
    for platform in allowed_platforms:
        names = discover_insight_shop_names(platform, 50)
        shop_keys.extend(f"{platform}\x1f{n}" for n in names)
        completed = NetshopImportBatch.objects.filter(status="completed", platform=platform).values("id")
        prod_src, prod_ds = ("jd_sku_daily", "sku_daily") if platform == "京东" else ("tmall_product_daily", "spu_daily")
        promo_src, promo_ds = ("jd_promotion", "ad") if platform == "京东" else ("tmall_promotion", "promotion_daily")
        prod_base = NetshopRow.objects.filter(
            platform=platform, shop_name__in=names, source=prod_src, dataset=prod_ds, last_import_batch_id__in=completed,
        )
        promo_base = NetshopRow.objects.filter(
            platform=platform, shop_name__in=names, source=promo_src, dataset=promo_ds, last_import_batch_id__in=completed,
        )
        prod_through = source_latest_date(prod_base, platform, names, prod_src, prod_ds) if names else None
        promo_through = source_latest_date(promo_base, platform, names, promo_src, promo_ds) if names else None
        if prod_through:
            product_dates.append(prod_through)
        by_platform[platform] = {
            "productThrough": prod_through,
            "promotionThrough": promo_through,
            "shopCount": len(names),
        }
    # 多平台共同完整截至日取各授权平台最新商品日报日期的最小值（保证京东+天猫共同分析窗口完整）
    recommended_cutoff = min(product_dates) if product_dates else None
    return {
        "platforms": allowed_platforms,
        "shopKeys": shop_keys,
        "byPlatform": by_platform,
        "recommendedCutoffDate": recommended_cutoff,
    }


def read_netshop_freshness(principal, allowed_platforms: list[str]) -> dict[str, object]:
    require_supported_scope(principal)
    scope = {"platforms": sorted(allowed_platforms)}
    if not can_use_cache(principal):
        return _compute_netshop_freshness(allowed_platforms)
    rev = revision_value()
    actor = actor_fence(principal)

    def _validate():
        if revision_value() != rev:
            raise NetshopApiError("网店数据版本已变化", code="insights_revision_changed", status=409)
        if actor_fence(principal) != actor:
            raise NetshopApiError("读取期间账号权限变化", code="access_denied", status=403)

    return cached_netshop_read(
        "netshop-freshness",
        principal,
        scope,
        rev,
        lambda: _compute_netshop_freshness(allowed_platforms),
        _validate,
    )
