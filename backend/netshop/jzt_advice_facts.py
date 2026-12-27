"""每周推广建议要的京准通事实（只读，仅签名内部调用）。

花费、成交、订单行按商品（SPU）合并：SKU 对 SPU 取最新京东商品主数据快照，最低售价取在售规格。
汇总窗口是末日在检查日 15 天以前的 30 天，并数出其中有花费的天数、有几天的数据是第二天取的；
近 7 天只用花费。日汇总沿用 ``jzt_maturity.mature_daily``。记在空、``0``、``-1`` 上的花费和主数据里
对不上商品的 SKU 归入“没有分到商品”。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as tz

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from . import jzt_maturity
from .errors import NetshopApiError
from .jd_sku_erp_lookup import _latest_master_batches, _merchant_code
from .models import NetshopRow
from .shop_followup_facts import _completed_times, _revision

SCHEMA_VERSION = "netshop-jzt-advice-v1"
WINDOW_DAYS = 30
RECENT_DAYS = 7
NO_PRODUCT_SKUS = {"", "0", "-", "-1"}
MAX_PRODUCTS = 5_000
BEIJING = tz(timedelta(hours=8))


def _span(start: date, end: date) -> list[str]:
    return [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]


def _daily(shop_name: str, start: date, end: date, as_of: date) -> list[dict]:
    # 按取到的原始数汇总，不做放大；近 7 天只用花费。
    return jzt_maturity.mature_daily(shop_name, start, end, as_of=as_of, r_inf_amount=None, r_inf_orders=None)


def _next_day_dates(shop_name: str, start: date, end: date) -> int:
    """这几天里有几天的数据是第二天（北京时间）取的；之后京东补记的成交看不到。"""
    pairs = set(NetshopRow.objects.filter(
        source="jd_promotion", dataset="ad", platform="京东", shop_name=shop_name,
        business_date__gte=start.isoformat(), business_date__lte=end.isoformat(),
    ).values_list("business_date", "last_import_batch_id").order_by().distinct())
    times = _completed_times({batch_id for _day, batch_id in pairs})
    fetched: dict[str, str] = {}
    for day, batch_id in pairs:
        fetched[day] = max(fetched.get(day, ""), times.get(batch_id) or "")
    return sum(
        datetime.fromisoformat(value).astimezone(BEIJING).date() <= date.fromisoformat(day) + timedelta(days=1)
        for day, value in fetched.items() if value)


def _master(shop_name: str) -> tuple[dict[str, dict], str | None]:
    batches = _latest_master_batches(shop_name)
    master: dict[str, dict] = {}
    if batches:
        for sku_id, spu_id, name, raw, price in NetshopRow.objects.filter(
            source="jd_product_master", dataset="product_master", platform="京东",
            last_import_batch_id__in=[batch.id for batch in batches],
        ).values_list("sku_id", "spu_id", "product_name", "raw_json", "price_cents").iterator(chunk_size=2000):
            status = raw.get("商品状态") if isinstance(raw, dict) else None
            code = _merchant_code(raw) or ""
            master[sku_id] = {
                "spuId": (spu_id or "").strip(), "name": name or "",
                "code": "" if code == "--" else code,
                "price": price,
                "onSale": (status.strip() if isinstance(status, str) else "") != "下架",
            }
    snapshot = max((batch.snapshot_date or "" for batch in batches), default="") or None
    return master, snapshot


def _product(spu_id: str, siblings: list[dict]) -> dict:
    on_sale = [sibling for sibling in siblings if sibling["onSale"]]
    # 有货没货只看还在卖的规格；全下架了才看全部。
    selling = on_sale or siblings
    return {
        "spuId": spu_id, "productName": "", "skuCount": len(siblings),
        "merchantCodes": sorted({sibling["code"] for sibling in selling if sibling["code"]}),
        # 有一个在卖规格缺货品编码，就没法说整个商品有货。
        "codeMissing": any(not sibling["code"] for sibling in selling),
        "onSale": bool(on_sale),
        "minPriceCents": min((sibling["price"] for sibling in on_sale if (sibling["price"] or 0) > 0), default=None),
        "spendCents": 0, "gmvCents": 0, "orders": 0, "recentSpendCents": 0, "spendDays": 0,
    }


def _summarize(window_rows: list[dict], recent_rows: list[dict], master: dict[str, dict]) -> tuple[list, dict]:
    by_sku: dict[str, dict] = {}
    for rows, recent in ((window_rows, False), (recent_rows, True)):
        for row in rows:
            item = by_sku.setdefault(row["skuId"].strip(), {"spend": 0, "gmv": 0, "orders": 0, "recent": 0, "days": set()})
            if recent:
                item["recent"] += row["spendCents"]
            else:
                item["spend"] += row["spendCents"]
                item["gmv"] += row["amountRawCents"]
                item["orders"] += row["ordersRaw"]
                if row["spendCents"] > 0:
                    item["days"].add(row["date"])

    siblings_of: dict[str, list[dict]] = {}
    for info in master.values():
        if info["spuId"]:
            siblings_of.setdefault(info["spuId"], []).append(info)

    unassigned = {"spendCents": 0, "gmvCents": 0, "orders": 0, "recentSpendCents": 0,
                  "unmappedSkuCount": 0, "unmappedSpendCents": 0}
    products: dict[str, dict] = {}
    names: dict[str, tuple[int, str]] = {}
    spend_days: dict[str, set[str]] = {}
    for sku_id, item in by_sku.items():
        info = None if sku_id in NO_PRODUCT_SKUS else master.get(sku_id)
        spu_id = info["spuId"] if info else ""
        if not spu_id:
            unassigned["spendCents"] += item["spend"]
            unassigned["gmvCents"] += item["gmv"]
            unassigned["orders"] += item["orders"]
            unassigned["recentSpendCents"] += item["recent"]
            if sku_id not in NO_PRODUCT_SKUS:
                unassigned["unmappedSkuCount"] += 1
                unassigned["unmappedSpendCents"] += item["spend"]
            continue
        product = products.get(spu_id) or products.setdefault(spu_id, _product(spu_id, siblings_of[spu_id]))
        product["spendCents"] += item["spend"]
        product["gmvCents"] += item["gmv"]
        product["orders"] += item["orders"]
        product["recentSpendCents"] += item["recent"]
        spend_days.setdefault(spu_id, set()).update(item["days"])
        # 名字取花费最多的那个规格。
        names[spu_id] = max(names.get(spu_id, (-1, "")), (item["spend"] + item["recent"], info["name"]))
    for spu_id, product in products.items():
        product["spendDays"] = len(spend_days[spu_id])
        product["productName"] = names[spu_id][1] or next(
            (info["name"] for info in siblings_of[spu_id] if info["name"]), "")
    result = sorted(products.values(), key=lambda item: (-item["spendCents"], item["spuId"]))
    if len(result) > MAX_PRODUCTS:
        raise NetshopApiError("推广商品超过读取上限", code="service_unavailable", status=503)
    return result, unassigned


def read_facts(shop_name: str, as_of: date) -> dict:
    cutoff = jzt_maturity.matured_cutoff(as_of)
    window = (cutoff - timedelta(days=WINDOW_DAYS - 1), cutoff)
    recent = (as_of - timedelta(days=RECENT_DAYS), as_of - timedelta(days=1))
    for _attempt in range(2):
        before = _revision()
        window_rows = _daily(shop_name, *window, as_of)
        recent_rows = _daily(shop_name, *recent, as_of)
        master, snapshot = _master(shop_name)
        next_day_dates = _next_day_dates(shop_name, *window)
        if before != _revision():
            continue
        products, unassigned = _summarize(window_rows, recent_rows, master)

        def part(span: tuple[date, date], rows: list[dict]) -> dict:
            covered = {row["date"] for row in rows}
            return {"start": span[0].isoformat(), "end": span[1].isoformat(),
                    "missingDays": [day for day in _span(*span) if day not in covered]}

        return {
            "schemaVersion": SCHEMA_VERSION, "shopName": shop_name, "asOf": as_of.isoformat(),
            "window": part(window, window_rows), "recent": part(recent, recent_rows),
            "masterSnapshotDate": snapshot, "products": products, "unassigned": unassigned,
            "nextDayDates": next_day_dates, "revision": before,
        }
    raise NetshopApiError("读取过程中数据版本变化", code="service_unavailable", status=503)


@require_GET
def view(request: HttpRequest) -> JsonResponse:
    from .views import _error, _json, _principal
    try:
        # 不限范围的只读账号也能看推广建议（成本权限由 workflow 接口先判断），这里只放平台数据。
        principal = _principal(request, {"viewer", "analyst", "operator", "admin"})
        if principal.scope is not None:
            raise NetshopApiError("推广建议仅支持未受限数据范围账号", code="access_denied", status=403)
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
        return _error(error, "推广建议网店事实读取失败")
