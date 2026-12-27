"""Read-only keyword rank views over the JD SZ rank-locate daily rows.

Source rows (`jd_rank_locate` / `rank_locate_daily`, one per day x SKU x
keyword) carry the SZ "product rank" (the exposure rank under that keyword,
not a page position) and the keyword's exposure, click and deal figures.
Shop-level and SKU-level readers share this module; nothing is stored and no
keyword is monitored explicitly: the featured SKUs and words are picked from
the last seven days of sales on every read.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
import re

from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from .context_queries import discover_insight_shop_names
from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopRow

PLATFORM = "京东"
SOURCE = "jd_rank_locate"
DATASET = "rank_locate_daily"
WINDOW_DAYS = 7
FEATURED_SKUS = 10
WORDS_PER_SKU = 3
SKU_CANDIDATE_LIMIT = 60
SKU_KEYWORD_LIMIT = 50
ROW_HARD_LIMIT = 30000
TOP_RANK = 20
DROP_POINTS = 10


def validate_shop_keyword_ranks_query(params) -> dict[str, str]:
    if set(params) - {"mode", "shop", "endDate"} or any(len(params.getlist(key)) != 1 for key in params):
        raise NetshopApiError("店铺关键词排名请求包含未知或重复参数")
    if params.get("mode") != "shop":
        raise NetshopApiError("店铺关键词排名 mode 参数无效")
    shop = params.get("shop", "").strip()
    if len(shop) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in shop):
        raise NetshopApiError("店铺名称无效")
    end_date = params.get("endDate") or (timezone.localdate() - timedelta(days=1)).isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date):
        raise NetshopApiError("endDate 必须是 YYYY-MM-DD")
    try:
        date.fromisoformat(end_date)
    except ValueError as error:
        raise NetshopApiError("endDate 不是有效日期") from error
    return {"shop": shop, "endDate": end_date}


def read_shop_keyword_ranks_directory(shop_name: str, end_date: str) -> dict[str, object]:
    jd_shops = discover_insight_shop_names(PLATFORM, 50)
    target = shop_name if (shop_name and shop_name in jd_shops) else (shop_name or (jd_shops[0] if jd_shops else ""))
    ranks = read_shop_keyword_ranks(target, end_date) if target else None
    return {
        "shops": [f"{PLATFORM}\x1f{s}" for s in jd_shops],
        "selectedShop": f"{PLATFORM}\x1f{target}" if target else None,
        "ranks": ranks,
    }


def validate_sku_keyword_ranks_query(params) -> dict[str, str]:
    if set(params) - {"shop", "skuId", "endDate"} or any(len(params.getlist(key)) != 1 for key in params):
        raise NetshopApiError("关键词排名请求包含未知或重复参数")
    shop, sku_id = params.get("shop", "").strip(), params.get("skuId", "").strip()
    if not shop or len(shop) > 100 or not sku_id or len(sku_id) > 64:
        raise NetshopApiError("关键词排名须提供店铺与 SKU")
    if any(ord(c) < 32 or ord(c) == 127 for c in shop + sku_id):
        raise NetshopApiError("店铺或 SKU 含控制字符")
    end_date = params.get("endDate") or (timezone.localdate() - timedelta(days=1)).isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date):
        raise NetshopApiError("endDate 必须是 YYYY-MM-DD")
    try:
        date.fromisoformat(end_date)
    except ValueError as error:
        raise NetshopApiError("endDate 不是有效日期") from error
    return {"shop": shop, "skuId": sku_id, "endDate": end_date}


def _completed():
    return Exists(NetshopImportBatch.objects.filter(id=OuterRef("last_import_batch_id"), status="completed"))


def _int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    return None


def _day(value: str, offset: int = 0) -> str:
    return (date.fromisoformat(value) + timedelta(days=offset)).isoformat()


def _window(latest: str, days: int = WINDOW_DAYS) -> list[str]:
    return [_day(latest, offset) for offset in range(-(days - 1), 1)]


def _rank_rows(shop_name: str):
    return NetshopRow.objects.filter(
        source=SOURCE, dataset=DATASET, platform=PLATFORM, shop_name=shop_name,
    ).filter(_completed())


def latest_rank_date(shop_name: str, end_date: str) -> str | None:
    """Newest rank-locate date on or before `end_date` for this shop."""
    row = (
        _rank_rows(shop_name).filter(business_date__lte=end_date)
        .order_by("-business_date").values_list("business_date", flat=True).first()
    )
    return row or None


def _image_url(raw) -> str:
    value = raw.get("商品主图") if isinstance(raw, dict) else None
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    elif value.startswith("http://"):
        # 商智 returns http:// image links; the JD image hosts serve the same path over https.
        value = "https://" + value[len("http://"):]
    return value if value.startswith("https://") else ""


def _delta(newer, older):
    """Positive = rank improved (smaller rank number)."""
    return older - newer if newer is not None and older is not None else None


def _top_skus_by_sales(shop_name: str, window: list[str]) -> list[dict[str, str]]:
    rows = (
        NetshopRow.objects.filter(
            source="jd_sku_daily", dataset="sku_daily", platform=PLATFORM, shop_name=shop_name,
            business_date__gte=window[0], business_date__lte=window[-1],
        ).filter(_completed()).exclude(sku_id="")
        .values("sku_id").annotate(total=Sum("transaction_amount_cents"))
        .order_by("-total", "sku_id")[:SKU_CANDIDATE_LIMIT]
    )
    return [{"skuId": row["sku_id"], "salesCents": int(row["total"] or 0)} for row in rows]


def read_shop_keyword_ranks(shop_name: str, end_date: str):
    """Up to 10 top-selling SKUs x their 3 best words, with latest/previous ranks."""
    if not shop_name:
        return None
    latest = latest_rank_date(shop_name, end_date)
    if latest is None:
        return None
    window = _window(latest)
    previous_day = _day(latest, -1)
    candidates = _top_skus_by_sales(shop_name, window)
    sku_order = [item["skuId"] for item in candidates]
    sales_by_sku = {item["skuId"]: item["salesCents"] for item in candidates}
    if not sku_order:
        return _empty(latest, window)
    rows = list(
        _rank_rows(shop_name)
        .filter(business_date__gte=window[0], business_date__lte=latest, sku_id__in=sku_order)
        .values_list("business_date", "sku_id", "product_code", "product_name", "metrics_json")[:ROW_HARD_LIMIT]
    )
    # sku -> keyword -> {date: metrics}
    by_sku: dict[str, dict[str, dict[str, dict]]] = defaultdict(lambda: defaultdict(dict))
    names: dict[str, str] = {}
    for business_date, sku_id, keyword, product_name, metrics in rows:
        keyword = (keyword or "").strip()
        if not keyword or not business_date:
            continue
        by_sku[sku_id][keyword][business_date] = metrics if isinstance(metrics, dict) else {}
        if product_name and sku_id not in names:
            names[sku_id] = product_name

    groups = []
    chosen_skus: list[str] = []
    for sku_id in sku_order:
        words = by_sku.get(sku_id)
        if not words:
            continue
        scored = []
        for keyword, per_day in words.items():
            amount = sum(_int(m.get("transactionAmountCents")) or 0 for m in per_day.values())
            impressions = sum(_int(m.get("impressions")) or 0 for m in per_day.values())
            scored.append((-amount, -impressions, keyword, amount, impressions))
        scored.sort()
        for _a, _i, keyword, amount, impressions in scored[:WORDS_PER_SKU]:
            per_day = words[keyword]
            series = [(_int(per_day[d].get("rank")) if d in per_day else None) for d in window]
            now_rank = series[-1]
            before_rank = _int(per_day[previous_day].get("rank")) if previous_day in per_day else None
            groups.append({
                "skuId": sku_id,
                "productName": names.get(sku_id, ""),
                "imageUrl": "",
                "keyword": keyword,
                "latestRank": now_rank,
                "previousRank": before_rank,
                "changeVsYesterday": _delta(now_rank, before_rank),
                "series": series,
                "amountCents7d": amount,
                "impressions7d": impressions,
                "skuSalesCents7d": sales_by_sku.get(sku_id, 0),
            })
        chosen_skus.append(sku_id)
        if len(chosen_skus) >= FEATURED_SKUS:
            break
    if not groups:
        return _empty(latest, window)

    images: dict[str, str] = {}
    for sku_id, raw in (
        _rank_rows(shop_name).filter(business_date=latest, sku_id__in=chosen_skus)
        .values_list("sku_id", "raw_json")[:2000]
    ):
        if sku_id not in images:
            url = _image_url(raw)
            if url:
                images[sku_id] = url
    for group in groups:
        group["imageUrl"] = images.get(group["skuId"], "")

    now_top = sum(1 for g in groups if g["latestRank"] is not None and g["latestRank"] <= TOP_RANK)
    before_top = sum(1 for g in groups if g["previousRank"] is not None and g["previousRank"] <= TOP_RANK)
    return {
        "latestDate": latest,
        "previousDate": previous_day,
        "windowDates": window,
        "summary": {
            "groupCount": len(groups),
            "skuCount": len(chosen_skus),
            "topRankThreshold": TOP_RANK,
            "inTopLatest": now_top,
            "inTopPrevious": before_top,
            "improvedCount": sum(1 for g in groups if (g["changeVsYesterday"] or 0) > 0),
            "droppedCount": sum(1 for g in groups if g["changeVsYesterday"] is not None and g["changeVsYesterday"] <= -DROP_POINTS),
        },
        "items": groups,
        "total": len(groups),
        "returned": len(groups),
        "truncated": False,
    }


def _empty(latest: str, window: list[str]):
    return {
        "latestDate": latest,
        "previousDate": _day(latest, -1),
        "windowDates": window,
        "summary": {"groupCount": 0, "skuCount": 0, "topRankThreshold": TOP_RANK,
                    "inTopLatest": 0, "inTopPrevious": 0, "improvedCount": 0, "droppedCount": 0},
        "items": [],
        "total": 0,
        "returned": 0,
        "truncated": False,
    }


def read_sku_keyword_ranks(shop_name: str, sku_id: str, end_date: str):
    """All words of one SKU on its latest rank date (<= 50), newest figures first."""
    sku_id = (sku_id or "").strip()
    if not shop_name or not sku_id:
        return None
    latest = (
        _rank_rows(shop_name).filter(sku_id=sku_id, business_date__lte=end_date)
        .order_by("-business_date").values_list("business_date", flat=True).first()
    )
    if not latest:
        return None
    window = _window(latest)
    previous_day = _day(latest, -1)
    week_ago = _day(latest, -WINDOW_DAYS)
    rows = list(
        _rank_rows(shop_name)
        .filter(sku_id=sku_id, business_date__gte=week_ago, business_date__lte=latest)
        .values_list("business_date", "product_code", "metrics_json")[:ROW_HARD_LIMIT]
    )
    words: dict[str, dict[str, dict]] = defaultdict(dict)
    for business_date, keyword, metrics in rows:
        keyword = (keyword or "").strip()
        if keyword and business_date:
            words[keyword][business_date] = metrics if isinstance(metrics, dict) else {}
    items = []
    for keyword, per_day in words.items():
        if latest not in per_day:
            continue
        today = per_day[latest]
        now_rank = _int(today.get("rank"))
        before = _int(per_day[previous_day].get("rank")) if previous_day in per_day else None
        old = _int(per_day[week_ago].get("rank")) if week_ago in per_day else None
        amount = sum(_int(per_day[d].get("transactionAmountCents")) or 0 for d in window if d in per_day)
        quantity = sum(_int(per_day[d].get("transactionQuantity")) or 0 for d in window if d in per_day)
        items.append({
            "keyword": keyword,
            "rank": now_rank,
            "changeVsYesterday": _delta(now_rank, before),
            "changeVs7Days": _delta(now_rank, old),
            "impressions": _int(today.get("impressions")),
            "clicks": _int(today.get("clicks")),
            "amountCents7d": amount,
            "quantity7d": quantity,
        })
    items.sort(key=lambda item: (-item["amountCents7d"], -(item["impressions"] or 0), item["keyword"]))
    total = len(items)
    return {
        "latestDate": latest,
        "skuId": sku_id,
        "items": items[:SKU_KEYWORD_LIMIT],
        "total": total,
        "returned": min(total, SKU_KEYWORD_LIMIT),
        "truncated": total > SKU_KEYWORD_LIMIT,
    }
