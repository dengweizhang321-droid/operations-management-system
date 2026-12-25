"""单店异常跟进需要的京东网店事实（只读，仅签名内部调用）。

全店成交、访客、成交人数取商智交易概况并扣减已确认的 ``EXCL|`` 冲销；商品只列近 30 天
有成交的 SKU，商家编码、挂牌价和上下架状态取最新京东商品主数据快照。缺的日期不补零，
每天附批次与完成时间，由调用方判断是否齐全；当天确实没成交（京东给空值，同一天商品日数据
已导入、成交合计为空或 0，且两份原始行里都还有“成交金额”这一列）的记 0。读前读后数据版本一致才返回。
"""
from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Exists, OuterRef, Q, Sum
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from .errors import NetshopApiError
from .jd_sku_erp_lookup import _latest_master_batches, _merchant_code
from .models import NetshopDataRevision, NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow

PLATFORM = "京东"
EXCL = "EXCL|"
SCHEMA_VERSION = "netshop-shop-followup-v1"
OVERVIEW_DAYS = 21
MAX_SKUS = 2_000


def _completed(queryset):
    return queryset.filter(Exists(NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"), status="completed")))


def _number(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value))


def _revision() -> str:
    row = NetshopDataRevision.objects.filter(domain="netshop").values_list("revision", flat=True).first()
    return str(row or 0)


def _completed_times(batch_ids: set[str]) -> dict[str, str]:
    ids = sorted(value for value in batch_ids if value)
    return dict(NetshopImportBatch.objects.filter(id__in=ids).values_list("id", "completed_at"))


def _overview(shop_name: str, start: str, end: str) -> list[dict]:
    scope = dict(platform=PLATFORM, shop_name=shop_name, business_date__gte=start, business_date__lte=end)
    rows = list(_completed(NetshopRow.objects.filter(
        source="jd_shop_overview", dataset="trade_overview", **scope,
    ).exclude(source_row_key__startswith=EXCL)).values_list("business_date", "metrics_json", "last_import_batch_id"))
    times = _completed_times({batch_id for _day, _metrics, batch_id in rows})
    days: dict[str, dict] = {}
    for business_date, metrics, batch_id in rows:
        metrics = metrics if isinstance(metrics, dict) else {}
        days[business_date] = {
            "date": business_date,
            "amountCents": _number(metrics.get("transactionAmountCents")),
            "visitors": _number(metrics.get("visitors")),
            "buyers": _number(metrics.get("transactionCustomers")),
            "batchId": batch_id, "completedAt": times.get(batch_id), "exclCents": 0,
        }
    offsets = _completed(NetshopRow.objects.filter(
        source="jd_sku_daily", dataset="sku_daily", source_row_key__startswith=EXCL, **scope,
    )).values("business_date").annotate(
        amount=Sum("transaction_amount_cents"), uv=Sum("visitors"), buyer=Sum("transaction_customers"))
    for offset in offsets:
        day = days.get(offset["business_date"])
        if not day:
            continue
        day["exclCents"] = int(offset["amount"] or 0)
        for field, key in (("amountCents", "amount"), ("visitors", "uv"), ("buyers", "buyer")):
            if day[field] is not None:
                day[field] += int(offset[key] or 0)
    _fill_days_without_orders(days, scope)
    return [days[key] for key in sorted(days)]


def _fill_days_without_orders(days: dict, scope: dict) -> None:
    """没成交时交易概况有访客、没有金额和成交人数；和商品日数据对得上才记 0。

    对不上仍按缺数处理。京东改了列名时两份会一起读成空、看着也对得上，所以原始行里还得有
    “成交金额”这一列：真没成交是列在、值空。交易概况的表头是下载脚本固定写的，接口改字段名
    要靠商品日数据（京东导出文件的原表头）认出来。
    """
    empty = [day for day in days.values()
             if day["amountCents"] is None and day["buyers"] is None and day["visitors"] is not None]
    if not empty:
        return
    def rows(source: str, dataset: str):
        return _completed(NetshopRow.objects.filter(
            source=source, dataset=dataset, business_date__in=[day["date"] for day in empty], **scope,
        )).exclude(source_row_key__startswith=EXCL)

    def dated(queryset) -> set:
        return set(queryset.values_list("business_date", flat=True))

    skus = rows("jd_sku_daily", "sku_daily")
    # 列名和导入时认的一致：概况认两种写法，商品日数据只认“成交金额”。
    named = dated(rows("jd_shop_overview", "trade_overview").filter(
        Q(raw_json__has_key="成交金额") | Q(raw_json__has_key="transactionAmount")))
    named &= dated(skus.filter(raw_json__has_key="成交金额"))
    sold = dict(skus.values_list("business_date").annotate(amount=Sum("transaction_amount_cents")))
    for day in empty:
        if day["date"] in named and day["date"] in sold and not sold[day["date"]]:
            day.update(amountCents=0, buyers=0, noOrders=True)


def _skus(shop_name: str, as_of: date) -> tuple[list[dict], list[str], str | None]:
    start = (as_of - timedelta(days=29)).isoformat()
    current_start = (as_of - timedelta(days=6)).isoformat()
    previous_start = (as_of - timedelta(days=13)).isoformat()
    base = _completed(NetshopRow.objects.filter(
        source="jd_sku_daily", dataset="sku_daily", platform=PLATFORM, shop_name=shop_name,
        business_date__gte=start, business_date__lte=as_of.isoformat(),
    ))
    covered = sorted(set(base.exclude(source_row_key__startswith=EXCL).values_list("business_date", flat=True).distinct()))
    totals = list(
        base.values("sku_id").annotate(
            amount30=Sum("transaction_amount_cents"),
            current=Sum("transaction_amount_cents", filter=Q(business_date__gte=current_start)),
            previous=Sum("transaction_amount_cents", filter=Q(business_date__gte=previous_start, business_date__lt=current_start)),
        ).filter(amount30__gt=0).order_by("-amount30", "sku_id")[: MAX_SKUS + 1]
    )
    if len(totals) > MAX_SKUS:
        raise NetshopApiError("有成交 SKU 超过读取上限", code="service_unavailable", status=503)
    batches = _latest_master_batches(shop_name)
    master: dict[str, tuple] = {}
    if batches:
        for sku_id, raw_json, price, name in NetshopRow.objects.filter(
            source="jd_product_master", dataset="product_master", platform=PLATFORM,
            last_import_batch_id__in=[batch.id for batch in batches],
        ).values_list("sku_id", "raw_json", "price_cents", "product_name").iterator(chunk_size=2000):
            status = raw_json.get("商品状态") if isinstance(raw_json, dict) else None
            code = _merchant_code(raw_json)
            # 商智用 “--” 表示未填。
            master[sku_id] = (None if code == "--" else code, price, name,
                              status.strip() if isinstance(status, str) else "")
    skus = []
    for row in totals:
        code, price, name, status = master.get(row["sku_id"], (None, None, "", ""))
        skus.append({
            "skuId": row["sku_id"], "productName": name or "", "merchantCode": code, "priceCents": price,
            "productStatus": status,
            "amount30Cents": int(row["amount30"] or 0), "amountCurrentCents": int(row["current"] or 0),
            "amountPreviousCents": int(row["previous"] or 0),
        })
    snapshot = max((batch.snapshot_date or "" for batch in batches), default="") or None
    return skus, covered, snapshot


def read_facts(shop_name: str, as_of: date) -> dict:
    start = (as_of - timedelta(days=OVERVIEW_DAYS - 1)).isoformat()
    end = as_of.isoformat()
    for _attempt in range(2):
        before = _revision()
        promotion = [
            {"date": business_date, "spendCents": int(spend), "batchId": batch_id}
            for business_date, spend, batch_id in NetshopPromotionShopDaily.objects.filter(
                platform=PLATFORM, shop_name=shop_name, business_date__gte=start, business_date__lte=end,
            ).order_by("business_date").values_list("business_date", "spend_cents", "source_batch_id")
        ]
        skus, sku_days, snapshot = _skus(shop_name, as_of)
        result = {
            "schemaVersion": SCHEMA_VERSION, "platform": PLATFORM, "shopName": shop_name, "asOf": end,
            "revision": before, "overview": _overview(shop_name, start, end), "promotion": promotion,
            "skuDays": sku_days, "skus": skus, "masterSnapshotDate": snapshot,
        }
        if _revision() == before:
            return result
    raise NetshopApiError("网店数据正在更新，请稍后重试", code="service_unavailable", status=503)


@require_GET
def view(request: HttpRequest) -> JsonResponse:
    from .views import _error, _json, _principal
    try:
        principal = _principal(request, {"operator", "admin"})
        if principal.scope is not None:
            raise NetshopApiError("单店异常跟进仅支持未受限数据范围账号", code="access_denied", status=403)
        if set(request.GET) != {"shopName", "asOf"}:
            raise NetshopApiError("查询条件无效")
        shop_name = request.GET["shopName"].strip()
        if not shop_name or len(shop_name) > 100:
            raise NetshopApiError("shopName 无效")
        try:
            as_of = date.fromisoformat(request.GET["asOf"])
        except ValueError as error:
            raise NetshopApiError("asOf 无效") from error
        return _json(read_facts(shop_name, as_of))
    except Exception as error:
        return _error(error, "单店异常跟进网店事实读取失败")
