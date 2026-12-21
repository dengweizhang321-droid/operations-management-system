"""Read-only category hot / soaring keyword lists from JD SZ hotKeywords.

Source rows (`jd_hot_keywords` / `hot_keywords_daily`, one per day x category
key x list x search word) are median-of-range indexes, not real head counts;
the range text is kept in `raw_json` and shown as-is. The reader returns the
newest day on or before `endDate` for one category and one list, together with
two booleans on "our side": a deal under that exact search word in the JD
shops' own search-word report, and an active JD ad keyword/search term.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
import json
from pathlib import Path
import re

from django.db.models import Exists, OuterRef, Q

from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopRow

PLATFORM = "京东"
SOURCE = "jd_hot_keywords"
DATASET = "hot_keywords_daily"
LISTS = {"hot": "热搜榜", "soar": "飙升榜"}
LIST_LIMIT = 100
ROW_HARD_LIMIT = 400
OWN_WINDOW_DAYS = 7
OWN_ROW_LIMIT = 20000
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CONFIG = Path(__file__).resolve().parents[2] / "config" / "jd-market-ranking-daily.json"


@lru_cache(maxsize=1)
def category_options() -> tuple[dict[str, str], ...]:
    """Categories of the market-account daily task (key, system category, label)."""
    try:
        document = json.loads(_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    options = []
    for item in document.get("categories", []) if isinstance(document, dict) else []:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        path = item.get("categoryPath")
        label = path[-1] if isinstance(path, list) and path and isinstance(path[-1], str) else item["key"]
        options.append({"key": item["key"], "systemCategory": str(item.get("systemCategory") or ""), "label": label})
    return tuple(options)


def resolve_category(value: str) -> dict[str, str]:
    value = (value or "").strip()
    for option in category_options():
        if value in (option["key"], option["systemCategory"], option["label"]):
            return option
    raise NetshopApiError("热门关键词类目无效或未配置")


def validate_hot_keywords_query(params) -> dict[str, str]:
    allowed = {"category", "list", "endDate"}
    if set(params) - allowed or any(len(params.getlist(key)) != 1 for key in params):
        raise NetshopApiError("热门关键词请求包含未知或重复参数")
    category = resolve_category(params.get("category", ""))
    list_key = params.get("list", "hot")
    if list_key not in LISTS:
        raise NetshopApiError("热门关键词榜单只能是 hot 或 soar")
    end_date = params.get("endDate", "")
    if end_date:
        if not _DATE.fullmatch(end_date):
            raise NetshopApiError("endDate 必须是 YYYY-MM-DD")
        try:
            date.fromisoformat(end_date)
        except ValueError as error:
            raise NetshopApiError("endDate 不是有效日期") from error
    return {"categoryKey": category["key"], "categoryLabel": category["label"], "list": list_key, "endDate": end_date}


def _completed():
    return Exists(NetshopImportBatch.objects.filter(id=OuterRef("last_import_batch_id"), status="completed"))


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    return float(value) if isinstance(value, (int, float)) else None


def _int(value):
    number = _num(value)
    return int(round(number)) if number is not None else None


def _text(raw, key: str) -> str:
    value = raw.get(key) if isinstance(raw, dict) else None
    return value.strip() if isinstance(value, str) else (str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "")


def _own_side(words: list[str], latest: str) -> tuple[set[str], set[str]]:
    """Words with a deal / an active ad in the 7 days up to `latest` (two bounded queries)."""
    if not words:
        return set(), set()
    start = (date.fromisoformat(latest) - timedelta(days=OWN_WINDOW_DAYS - 1)).isoformat()
    deals: set[str] = set()
    wanted = set(words)
    search_rows = (
        NetshopRow.objects.filter(
            source="jd_search_words", dataset="search_words_daily", platform=PLATFORM,
            business_date__gte=start, business_date__lte=latest,
        ).filter(_completed()).filter(Q(product_name__in=words) | Q(product_code__in=words))
        .values_list("product_name", "product_code", "metrics_json")[:OWN_ROW_LIMIT]
    )
    for name, code, metrics in search_rows:
        amount = _num(metrics.get("transactionAmountCents")) if isinstance(metrics, dict) else None
        if amount is None or amount <= 0:
            continue
        for candidate in ((name or "").strip(), (code or "").strip()):
            if candidate in wanted:
                deals.add(candidate)
    promoted: set[str] = set()
    ad_rows = (
        NetshopRow.objects.filter(
            source="jd_promotion", platform=PLATFORM, spend_cents__gt=0,
            business_date__gte=start, business_date__lte=latest,
        ).filter(_completed())
        .filter(Q(raw_json__关键词__in=words) | Q(raw_json__搜索词__in=words))
        .values_list("raw_json")[:OWN_ROW_LIMIT]
    )
    for (raw,) in ad_rows:
        for key in ("关键词", "搜索词"):
            candidate = _text(raw, key)
            if candidate in wanted:
                promoted.add(candidate)
    return deals, promoted


def read_hot_keywords(spec: dict[str, str]) -> dict[str, object]:
    list_name = LISTS[spec["list"]]
    base = NetshopRow.objects.filter(
        source=SOURCE, dataset=DATASET, platform=PLATFORM, spu_id=spec["categoryKey"], warehouse_type=list_name,
    ).filter(_completed())
    if spec["endDate"]:
        base = base.filter(business_date__lte=spec["endDate"])
    latest = base.order_by("-business_date").values_list("business_date", flat=True).first()
    categories = [{"key": o["key"], "systemCategory": o["systemCategory"], "label": o["label"]} for o in category_options()]
    envelope = {
        "category": {"key": spec["categoryKey"], "label": spec["categoryLabel"]},
        "list": spec["list"], "listLabel": list_name, "categories": categories,
        "latestDate": latest, "ownWindowDays": OWN_WINDOW_DAYS,
    }
    if not latest:
        return {**envelope, "items": [], "total": 0, "returned": 0, "truncated": False}
    rows = list(
        base.filter(business_date=latest)
        .values_list("product_code", "metrics_json", "raw_json")[:ROW_HARD_LIMIT]
    )
    items = []
    for keyword, metrics, raw in rows:
        keyword = (keyword or "").strip()
        if not keyword:
            continue
        m = metrics if isinstance(metrics, dict) else {}
        rank = _int(m.get("rank"))
        if rank is None:
            try:
                rank = int(float(_text(raw, "排名")))
            except ValueError:
                rank = None
        items.append({
            "rank": rank,
            "keyword": keyword,
            "searchIndex": _int(m.get("searchVisitorsIndex")),
            "searchRange": _text(raw, "搜索人气区间"),
            "clickIndex": _int(m.get("clickVisitorsIndex")),
            "clickRate": _num(m.get("clickRate")),
            "clickRateRange": _text(raw, "点击率区间"),
            "gmvIndex": _int(m.get("gmvIndex")),
            "conversionRate": _num(m.get("conversionRate")),
            "bidPriceCents": _int(m.get("bidPriceCents")),
            "soarValue": _num(m.get("soarValue")),
        })
    items.sort(key=lambda item: (item["rank"] is None, item["rank"] or 0, item["keyword"]))
    total = len(items)
    items = items[:LIST_LIMIT]
    deals, promoted = _own_side([item["keyword"] for item in items], latest)
    for item in items:
        item["shopSearchDeal"] = item["keyword"] in deals
        item["promotionActive"] = item["keyword"] in promoted
    return {**envelope, "items": items, "total": total, "returned": len(items), "truncated": total > len(items)}
