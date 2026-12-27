"""单店异常跟进需要的网店事实（只读，仅签名内部调用）。京东和天猫分两套取数，返回结构一样。

京东：
全店成交、访客、成交人数取商智交易概况并扣减已确认的 ``EXCL|`` 冲销；商品只列近 30 天
有成交的 SKU，商家编码、挂牌价和上下架状态取最新京东商品主数据快照。缺的日期不补零，
每天附批次与完成时间，由调用方判断是否齐全；当天确实没成交（京东给空值，同一天商品日数据
已导入、成交合计为空或 0，且两份原始行里都还有“成交金额”这一列）的记 0。

天猫没有全店概况，也对不到货品编码：成交、商品访客、支付买家按天把各商品相加（访客和买家有
重复，只比涨跌），连同 ``EXCL|`` 冲销；某天没有行就不返回，不补 0，某个字段整天为空返回
None。商品按 SPU 列，``skuId`` 放 SPU 编号，``merchantCode`` 固定为空；挂牌价（一口价）和状态
取最新天猫商品主数据。名字像补差价、售后这类链接的标 ``isService``，成交合计照算。

两个平台都是读前读后数据版本一致才返回。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from django.db.models import Exists, Max, OuterRef, Q, Sum
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET

from .errors import NetshopApiError
from .jd_sku_erp_lookup import _latest_master_batches
from .models import NetshopDataRevision, NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow

PLATFORM = "京东"
EXCL = "EXCL|"
SCHEMA_VERSION = "netshop-shop-followup-v1"
OVERVIEW_DAYS = 21
MAX_SKUS = 2_000
PLATFORMS = (PLATFORM, "天猫")
TMALL = "天猫"
TMALL_OVERVIEW_LABEL = "天猫商品支付合计"
# 补差价、补运费、售后专拍这类链接不是在卖的商品。只认这些说法：标题里写“免运费”“运费险”
# “售后无忧”“无需补差价”“买贵退差价”的是正常商品。正常商品标题里的价格承诺、直播专拍、运费
# 到付先去掉再判断，去掉后还剩补差说法的仍算链接。
PROMISE = re.compile(
    r"(?:买贵|贵就|贵必|贵了|降价|保价|价保)[^\s，,、/|【】\[\]（）()]{0,6}?差价?"
    r"|双倍(?:返|赔|退|补)?差价?"
    r"|(?:中间商?赚?|赚(?:取)?(?:中间)?)差价"
    r"|(?:直播间?|大客户|百亿补贴)(?:专享)?专拍"
    r"|(?:运费|邮费)(?:到付|另(?:补|计|付|收|议|算))(?!链接|专拍|专链|专用)"
    r"|另(?:补|计|付|收)(?:运费|邮费)(?!链接|专拍|专链|专用)")
SERVICE_LINK = re.compile(
    r"(?<![免无需不])补(?:差|价|拍|款|邮费|运费)"
    r"|(?<![无零没退赔返补])差价(?![保补])"
    r"|专拍"
    r"|(?:邮费|运费|售后)(?:专用|专链|链接)"
    r"|偏远(?:地区)?(?:邮费|运费)"
    r"|^\s*(?:邮费|运费)\s*$")


def _jd_merchant_code(raw_json: object) -> str | None:
    """京东 POP 商品主数据导出的商家编码列是「商家SKU」，兼容「SKU商家编码」；「--」视为未填。"""
    if not isinstance(raw_json, dict):
        return None
    for field in ("商家SKU", "SKU商家编码"):
        value = raw_json.get(field)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = str(value).strip()
            if text and text != "--":
                return text
    return None


def _is_service(name: str) -> bool:
    return bool(SERVICE_LINK.search(PROMISE.sub(" ", name)))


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
    _apply_offsets(days, dict(source="jd_sku_daily", dataset="sku_daily", **scope))
    _fill_days_without_orders(days, scope)
    return [days[key] for key in sorted(days)]


def _apply_offsets(days: dict, scope: dict) -> None:
    """把 ``EXCL|`` 冲销加到有原始数据的日子上。"""
    offsets = _completed(NetshopRow.objects.filter(source_row_key__startswith=EXCL, **scope)).values(
        "business_date").annotate(
        amount=Sum("transaction_amount_cents"), uv=Sum("visitors"), buyer=Sum("transaction_customers"))
    for offset in offsets:
        day = days.get(offset["business_date"])
        if not day:
            continue
        day["exclCents"] = int(offset["amount"] or 0)
        for field, key in (("amountCents", "amount"), ("visitors", "uv"), ("buyers", "buyer")):
            if day[field] is not None:
                day[field] += int(offset[key] or 0)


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


def _sold(source: str, dataset: str, platform: str, key: str, shop_name: str, as_of: date) -> tuple[list, list[str]]:
    """近 30 天有成交的商品（按 ``key``）和这 30 天里有原始数据的日期。"""
    start = (as_of - timedelta(days=29)).isoformat()
    current_start = (as_of - timedelta(days=6)).isoformat()
    previous_start = (as_of - timedelta(days=13)).isoformat()
    base = _completed(NetshopRow.objects.filter(
        source=source, dataset=dataset, platform=platform, shop_name=shop_name,
        business_date__gte=start, business_date__lte=as_of.isoformat(),
    ))
    covered = sorted(set(base.exclude(source_row_key__startswith=EXCL).values_list("business_date", flat=True).distinct()))
    totals = list(
        base.values(key).annotate(
            amount30=Sum("transaction_amount_cents"),
            current=Sum("transaction_amount_cents", filter=Q(business_date__gte=current_start)),
            previous=Sum("transaction_amount_cents", filter=Q(business_date__gte=previous_start, business_date__lt=current_start)),
        ).filter(amount30__gt=0).order_by("-amount30", key)[: MAX_SKUS + 1]
    )
    if len(totals) > MAX_SKUS:
        raise NetshopApiError("有成交 SKU 超过读取上限", code="service_unavailable", status=503)
    return totals, covered


def _skus(shop_name: str, as_of: date) -> tuple[list[dict], list[str], str | None]:
    totals, covered = _sold("jd_sku_daily", "sku_daily", PLATFORM, "sku_id", shop_name, as_of)
    batches = _latest_master_batches(shop_name)
    master: dict[str, tuple] = {}
    if batches:
        for sku_id, raw_json, price, name in NetshopRow.objects.filter(
            source="jd_product_master", dataset="product_master", platform=PLATFORM,
            last_import_batch_id__in=[batch.id for batch in batches],
        ).values_list("sku_id", "raw_json", "price_cents", "product_name").iterator(chunk_size=2000):
            status = raw_json.get("商品状态") if isinstance(raw_json, dict) else None
            code = _jd_merchant_code(raw_json)
            master[sku_id] = (code, price, name,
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


def _tmall_overview(shop_name: str, start: str, end: str) -> list[dict]:
    """按天把各商品相加。某天没有行就不返回这天；某个字段整天为空返回 None。"""
    scope = dict(source="tmall_product_daily", dataset="spu_daily", platform=TMALL, shop_name=shop_name,
                 business_date__gte=start, business_date__lte=end)
    rows = _completed(NetshopRow.objects.filter(**scope).exclude(source_row_key__startswith=EXCL)).values_list(
        "business_date", "metrics_json__transactionAmountCents", "metrics_json__visitors",
        "metrics_json__transactionCustomers", "last_import_batch_id")
    days: dict[str, dict] = {}
    batches: dict[str, set] = {}
    for business_date, amount, visitors, buyers, batch_id in rows.iterator(chunk_size=2000):
        day = days.setdefault(business_date, {"date": business_date, "amountCents": None, "visitors": None,
                                              "buyers": None, "exclCents": 0})
        for field, value in (("amountCents", amount), ("visitors", visitors), ("buyers", buyers)):
            number = _number(value)
            if number is not None:
                day[field] = (day[field] or 0) + number
        batches.setdefault(business_date, set()).add(batch_id)
    times = _completed_times(set().union(*batches.values()))
    for business_date, day in days.items():
        latest = max(batches[business_date], key=lambda item: (times.get(item) or "", item))
        day.update(batchId=latest, completedAt=times.get(latest))
    _apply_offsets(days, scope)
    return [days[key] for key in sorted(days)]


def _tmall_products(shop_name: str, as_of: date) -> tuple[list[dict], list[str], str | None]:
    totals, covered = _sold("tmall_product_daily", "spu_daily", TMALL, "spu_id", shop_name, as_of)
    totals = [row for row in totals if row["spu_id"]]
    batch = (NetshopImportBatch.objects.filter(
        source="tmall_product_master", dataset="product_master", platform=TMALL, shop_name=shop_name,
        status="completed").exclude(id__startswith="excl-batch:")
        .order_by("-snapshot_date", "-completed_at", "-created_at", "-id").first())
    master: dict[str, tuple] = {}
    if batch:
        for spu_id, name, raw, metrics in NetshopRow.objects.filter(
            source="tmall_product_master", dataset="product_master", platform=TMALL, shop_name=shop_name,
            last_import_batch_id=batch.id,
        ).order_by("id").values_list("spu_id", "product_name", "raw_json", "metrics_json").iterator(chunk_size=2000):
            status = raw.get("商品状态") if isinstance(raw, dict) else None
            price = _number(metrics.get("itemPriceCents")) if isinstance(metrics, dict) else None
            master[spu_id] = (name, price, status.strip() if isinstance(status, str) else None)
    # 主数据里没有的商品（下架后常见）用日报里的名字。
    unnamed = [row["spu_id"] for row in totals if not (master.get(row["spu_id"]) or ("",))[0]]
    daily_names = dict(NetshopRow.objects.filter(
        source="tmall_product_daily", dataset="spu_daily", platform=TMALL, shop_name=shop_name, spu_id__in=unnamed,
        business_date__gte=(as_of - timedelta(days=29)).isoformat(), business_date__lte=as_of.isoformat(),
    ).exclude(source_row_key__startswith=EXCL).values_list("spu_id").annotate(name=Max("product_name")))
    products = []
    for row in totals:
        name, price, status = master.get(row["spu_id"], ("", None, None))
        name = name or daily_names.get(row["spu_id"]) or ""
        products.append({
            "skuId": row["spu_id"], "productName": name, "merchantCode": None, "priceCents": price,
            "productStatus": status, "isService": _is_service(name),
            # 主数据只导出在售商品：有主数据却没有它，多半是下架了。
            "offSale": bool(master) and row["spu_id"] not in master,
            "amount30Cents": int(row["amount30"] or 0), "amountCurrentCents": int(row["current"] or 0),
            "amountPreviousCents": int(row["previous"] or 0),
        })
    return products, covered, (batch.snapshot_date or None) if batch else None


def read_facts(platform: str, shop_name: str, as_of: date) -> dict:
    start = (as_of - timedelta(days=OVERVIEW_DAYS - 1)).isoformat()
    end = as_of.isoformat()
    for _attempt in range(2):
        before = _revision()
        promotion = [
            {"date": business_date, "spendCents": int(spend), "batchId": batch_id}
            for business_date, spend, batch_id in NetshopPromotionShopDaily.objects.filter(
                platform=platform, shop_name=shop_name, business_date__gte=start, business_date__lte=end,
            ).order_by("business_date").values_list("business_date", "spend_cents", "source_batch_id")
        ]
        skus, sku_days, snapshot = (_tmall_products if platform == TMALL else _skus)(shop_name, as_of)
        overview = (_tmall_overview if platform == TMALL else _overview)(shop_name, start, end)
        result = {
            "schemaVersion": SCHEMA_VERSION, "platform": platform, "shopName": shop_name, "asOf": end,
            "revision": before, "overview": overview, "promotion": promotion,
            "skuDays": sku_days, "skus": skus, "masterSnapshotDate": snapshot,
        }
        if platform == TMALL:  # 京东的返回保持原样。
            result["overviewLabel"] = TMALL_OVERVIEW_LABEL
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
        if set(request.GET) != {"platform", "shopName", "asOf"}:
            raise NetshopApiError("查询条件无效")
        platform = request.GET["platform"]
        if platform not in PLATFORMS:
            raise NetshopApiError("platform 只能是京东或天猫")
        shop_name = request.GET["shopName"].strip()
        if not shop_name or len(shop_name) > 100:
            raise NetshopApiError("shopName 无效")
        try:
            as_of = date.fromisoformat(request.GET["asOf"])
        except ValueError as error:
            raise NetshopApiError("asOf 无效") from error
        return _json(read_facts(platform, shop_name, as_of))
    except Exception as error:
        return _error(error, "单店异常跟进网店事实读取失败")
