"""单店异常跟进需要的吉客云发货事实（只读，仅签名内部调用）。

正向发货额 = 分摊金额为正的行合计，按发货日（``business_date``），排除刷刷仓；今年与去年
都取本来源。去年窗口以同月同日的末日往前数。大单只给发货日、货品名和金额，不给订单号。
这是同比判断专用口径，见 ``docs/规范/业务口径.md``。全公司当天有发货数据、只是这家店没有的记 0；
全公司都没有才算缺。店名和渠道从来没出现过时返回 ``shopFound: false``，不能当成没卖货。
读前读后数据版本一致才返回。

传 ``products=1`` 时另给近 30 天发过货的货品编码和发货额，给对不到商品货品编码的平台（天猫）
直接对广东仓清单；不传时返回内容不变。
"""
from __future__ import annotations

from datetime import date, timedelta

from django.db.models import Max, Sum
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from sales.models import SalesDataRevision, SalesImportBatch, SalesOrderLine

SCHEMA_VERSION = "sales-shop-followup-v1"
DAYS = 14
PRODUCT_DAYS = 30
MAX_PRODUCTS = 2_000


def _last_year(value: date) -> date:
    try:
        return value.replace(year=value.year - 1)
    except ValueError:
        return value.replace(year=value.year - 1, day=28)


def _revision() -> str:
    row = SalesDataRevision.objects.filter(domain="sales").values_list("revision", flat=True).first()
    return str(row or 0)


def _latest_batches(window) -> dict[date, tuple[str, str]]:
    """``{发货日: (批次, 完成时间)}``，取当天最晚完成的那一批。"""
    batch_days = list(window.values_list("business_date", "last_import_batch_id").distinct())
    completed = dict(SalesImportBatch.objects.filter(
        id__in=sorted({batch_id for _day, batch_id in batch_days})).values_list("id", "completed_at"))
    latest: dict[date, tuple[str, str]] = {}
    for day, batch_id in batch_days:
        value = completed.get(batch_id) or ""
        if day not in latest or value > latest[day][1]:
            latest[day] = (batch_id, value)
    return latest


def _by_day(rows, start: date, end: date) -> list[dict]:
    window = rows.filter(business_date__gte=start, business_date__lte=end)
    amounts = dict(window.values_list("business_date").annotate(amount=Sum("allocated_amount_cents")))
    own = _latest_batches(window)
    company = _latest_batches(SalesOrderLine.objects.filter(
        is_business_row=True, business_date__gte=start, business_date__lte=end))
    result = []
    for day in sorted(company):
        batch_id, completed_at = own.get(day) or company[day]
        result.append({"date": day.isoformat(), "positiveCents": int(amounts.get(day) or 0),
                       "batchId": batch_id, "completedAt": completed_at or None})
    return result


def _top_orders(rows, start: date, end: date, top: int) -> list[dict]:
    orders = (rows.filter(business_date__gte=start, business_date__lte=end).values("order_identity")
              .annotate(amount=Sum("allocated_amount_cents"), ship_date=Max("business_date"), name=Max("product_name"))
              .order_by("-amount", "order_identity")[:top])
    return [{"date": item["ship_date"].isoformat(), "amountCents": int(item["amount"]),
             "productName": item["name"] or ""} for item in orders]


def _products(rows, as_of: date) -> list[dict]:
    """近 30 天正向发货按货品编码合并；超过上限宁可读取失败，不给一份缺了尾巴的清单。"""
    found = list(rows.filter(business_date__gte=as_of - timedelta(days=PRODUCT_DAYS - 1), business_date__lte=as_of)
                 .values("product_code").annotate(amount=Sum("allocated_amount_cents"), name=Max("product_name"))
                 .order_by("-amount", "product_code")[:MAX_PRODUCTS + 1])
    if len(found) > MAX_PRODUCTS:
        raise RuntimeError("发货货品超过读取上限")
    return [{"productCode": item["product_code"], "productName": item["name"] or "",
             "positiveCents30": int(item["amount"])} for item in found]


def read_facts(platform: str, shop_name: str, channel: str, as_of: date, top: int,
               with_products: bool = False) -> dict:
    rows = SalesOrderLine.objects.filter(
        is_business_row=True, platform=platform, shop_name=shop_name, channel=channel,
        allocated_amount_cents__gt=0,
    )
    previous_end = _last_year(as_of)
    found = SalesOrderLine.objects.filter(
        is_business_row=True, platform=platform, shop_name=shop_name, channel=channel).exists()
    for _attempt in range(2):
        before = _revision()
        cutoff = SalesOrderLine.objects.filter(is_business_row=True).aggregate(value=Max("business_date"))["value"]
        result = {
            "schemaVersion": SCHEMA_VERSION, "platform": platform, "shopName": shop_name,
            "asOf": as_of.isoformat(), "revision": before, "shopFound": found,
            "dataCutoffDate": cutoff.isoformat() if cutoff else None,
            "current": _by_day(rows, as_of - timedelta(days=DAYS - 1), as_of) if found else [],
            "previousYear": _by_day(rows, previous_end - timedelta(days=DAYS - 1), previous_end) if found else [],
            "topOrders": _top_orders(rows, as_of - timedelta(days=6), as_of, top),
            "topOrdersPreviousYear": _top_orders(rows, previous_end - timedelta(days=6), previous_end, top),
        }
        if with_products:
            result["products"] = _products(rows, as_of)
        if _revision() == before:
            return result
    raise RuntimeError("销售数据正在更新")


@require_GET
def view(request: HttpRequest) -> JsonResponse:
    from .views import _handle, _json, _principal

    def execute(inner: HttpRequest) -> JsonResponse:
        principal = _principal(inner)
        if principal.role not in {"operator", "admin"} or principal.scope is not None:
            return _json({"error": "单店异常跟进仅支持无数据范围限制的账号", "code": "access_denied"}, 403)
        names = ("platform", "shopName", "channel", "asOf", "top")
        if set(inner.GET) - {"products"} != set(names) or inner.GET.get("products", "1") != "1":
            return _json({"error": "查询条件无效", "code": "invalid_request"}, 400)
        values = {name: inner.GET[name].strip() for name in names}
        try:
            as_of = date.fromisoformat(values["asOf"])
            top = int(values["top"])
        except ValueError:
            return _json({"error": "asOf 或 top 无效", "code": "invalid_request"}, 400)
        if not all(0 < len(values[name]) <= 120 for name in ("platform", "shopName", "channel")) or not 1 <= top <= 10:
            return _json({"error": "查询条件无效", "code": "invalid_request"}, 400)
        return _json(read_facts(values["platform"], values["shopName"], values["channel"], as_of, top,
                                "products" in inner.GET))

    return _handle(execute, request)
