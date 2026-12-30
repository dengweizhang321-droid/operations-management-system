from __future__ import annotations

from collections import defaultdict
import base64
from datetime import date, datetime, timedelta
import hashlib
import hmac
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import time
from typing import Any, Callable, Iterable
import urllib.error
import urllib.parse
import urllib.request
import uuid
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo
import zipfile

from django.conf import settings
from django.core.management.base import CommandError
from django.db import ProgrammingError
from django.db.models import Exists, Max, Min, OuterRef, Q, Sum

from workflow.weekly_report_image import upload_file_to_drive

from .context_queries import AUXILIARY_NON_STOREFRONT_SOURCES
from .errors import NetshopApiError
from .models import (
    NetshopImportBatch,
    NetshopPromotionShopDaily,
    NetshopRow,
)


BEIJING = ZoneInfo("Asia/Shanghai")
WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
NON_STOREFRONT_SHOP_NAMES = ("吉客云网店商品",)
_REPORT_DAILY_DATASETS = ("sku_daily", "spu_daily", "trade_overview")
_SAFE_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9._:=+-]{1,160}$")
_LOCAL_HOST_PATH_PREFIXES = (
    "/tmp/",
    "/var/",
    "/private/",
    "/users/",
    "/home/",
    "/opt/",
    "/etc/",
    "/library/",
    "/volumes/",
    "/system/",
)
_DRIVE_FORBIDDEN_TOKENS = (
    "http://",
    "https://",
    "http:",
    "https:",
    "?",
    "&",
    "signature",
    "token",
    "accesskey",
    "expires",
    "credential",
    "secret",
    "x-oss-",
)
_DRIVE_PATH_EXTRA_FORBIDDEN_TOKENS = ("://", "file:")
_DRIVE_PATH_FORBIDDEN_PREFIXES = ("//", "#", "~/")
_LOCAL_TEMP_MARKERS = ("teruisi-netshop-weekly-", "teruisi-dws-up-", "teruisi-dws-upload-")

DEFAULT_WEEKS = 12
CHART_WEEKS = 8


def safe_cell(value: object) -> object:
    """Prevent spreadsheet formula injection and strip illegal XML control characters."""
    if value is None or isinstance(value, (bool, int, float, date, datetime)):
        return value
    text = _ILLEGAL_XML_CHARS_RE.sub("", str(value))
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in FORMULA_PREFIXES or (stripped and stripped[0] in FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _div(num: float | int | None, den: float | int | None) -> float | None:
    if num is None or den in (None, 0):
        return None
    return float(num) / float(den)


def _week_label(mon: date, sun: date) -> str:
    return f"{mon:%m.%d}-{sun:%m.%d}"


def _week_summary_label(mon: date, sun: date) -> str:
    return f"{mon.year % 100}/{mon.month}/{mon.day}--{sun.year % 100}/{sun.month}/{sun.day}"


def _week_days(mon: date) -> list[date]:
    return [mon + timedelta(days=i) for i in range(7)]


def _mondays_between(start: date, end: date) -> list[date]:
    cur = start - timedelta(days=start.weekday())
    if cur < start:
        cur += timedelta(days=7)
    out: list[date] = []
    while cur + timedelta(days=6) <= end:
        out.append(cur)
        cur += timedelta(days=7)
    return out


def _first_monday(d: date | None) -> date | None:
    if d is None:
        return None
    return d if d.weekday() == 0 else d + timedelta(days=7 - d.weekday())


def _completed_batch_exists(*, include_excl: bool = True) -> Exists:
    qs = NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"),
        status="completed",
    )
    if not include_excl:
        qs = qs.exclude(id__startswith="excl-batch:")
    return Exists(qs)


_JD_VISITOR_NOTE = (
    "京东店铺访客与成交人数取商智交易概况的全店去重人数；缺交易概况的日子访客与转化率置空，"
    "成交人数改用商品明细相加。单品表仍为单个商品自己的访客"
)


def _product_source_for_platform(platform: str) -> tuple[str, str]:
    if platform == "天猫":
        return "tmall_product_daily", "spu_daily"
    return "jd_sku_daily", "sku_daily"


def resolve_report_shops(
    shop: str | None = None,
    *,
    shops: Iterable[str] | None = None,
    platform: str | None = None,
) -> list[tuple[str, str]]:
    """Resolve list of (shop_name, platform) pairs covered by completed Netshop facts."""
    raw_requested = [s.strip() for s in (shops or []) if isinstance(s, str) and s.strip()]
    if shop and shop.strip():
        raw_requested = [shop.strip(), *[s for s in raw_requested if s != shop.strip()]]
    requested = [s for s in raw_requested if s not in NON_STOREFRONT_SHOP_NAMES]
    if raw_requested and not requested:
        return []

    qs = (
        NetshopRow.objects.filter(
            _completed_batch_exists(include_excl=False),
            dataset__in=_REPORT_DAILY_DATASETS,
            business_date__isnull=False,
        )
        .exclude(source__in=AUXILIARY_NON_STOREFRONT_SOURCES)
        .exclude(shop_name__in=("", *NON_STOREFRONT_SHOP_NAMES))
        .exclude(platform="")
        .exclude(source_row_key__startswith="EXCL|")
    )
    if platform:
        qs = qs.filter(platform=platform.strip())
    if requested:
        qs = qs.filter(shop_name__in=requested)

    pairs: dict[str, str] = {}
    for s_name, plat in qs.values_list("shop_name", "platform").distinct():
        if s_name and plat:
            pairs[s_name] = plat

    if requested:
        return [(s, pairs[s]) for s in requested if s in pairs]
    return sorted(pairs.items(), key=lambda kv: (0 if kv[1] == "京东" else 1, kv[0]))


def latest_full_week_end(shop_names: list[str] | None = None) -> date | None:
    qs = (
        NetshopRow.objects.filter(
            _completed_batch_exists(include_excl=False),
            dataset__in=_REPORT_DAILY_DATASETS,
            business_date__isnull=False,
        )
        .exclude(source__in=AUXILIARY_NON_STOREFRONT_SOURCES)
        .exclude(shop_name__in=("", *NON_STOREFRONT_SHOP_NAMES))
        .exclude(source_row_key__startswith="EXCL|")
    )
    if shop_names:
        qs = qs.filter(shop_name__in=shop_names)
    latest = qs.aggregate(m=Max("business_date"))["m"]
    if not latest:
        return None
    last_date = date.fromisoformat(str(latest)[:10])
    # Latest complete Sunday (if last_date is Sunday, offset is 0; if Monday, offset is 1 -> yesterday's Sunday, etc.)
    return last_date - timedelta(days=(last_date.weekday() + 1) % 7)


def _load_jd_shop_people(shop_name: str, start_s: str, end_s: str) -> dict[str, tuple[float, float]]:
    """Return {business_date: (visitors, buyers)} de-duplicated per JD shop-day.

    Adding up SKU visitors counts one person once per SKU viewed, so the trade overview is the only
    shop-level source. Confirmed exclusions are stored as negative SKU rows and are applied on top.
    """
    scope = NetshopRow.objects.filter(
        platform="京东",
        shop_name=shop_name,
        business_date__gte=start_s,
        business_date__lte=end_s,
    ).filter(_completed_batch_exists())

    def by_day(rows) -> dict[str, tuple[float, float]]:
        return {
            row["business_date"]: (float(row["uv"] or 0), float(row["buyers"] or 0))
            for row in rows.values("business_date").annotate(
                uv=Sum("visitors"), buyers=Sum("transaction_customers")
            )
            if row["business_date"]
        }

    people = by_day(
        scope.filter(
            source="jd_shop_overview", dataset="trade_overview", visitors__isnull=False
        ).exclude(source_row_key__startswith="EXCL|")
    )
    excluded = by_day(
        scope.filter(source="jd_sku_daily", dataset="sku_daily", source_row_key__startswith="EXCL|")
    )
    for day in people.keys() & excluded.keys():
        people[day] = (people[day][0] + excluded[day][0], people[day][1] + excluded[day][1])
    return people


def _load_daily_facts(
    shop_platforms: list[tuple[str, str]], start: date, end: date
) -> tuple[dict[date, dict[str, float]], set[tuple[str, str]], set[tuple[str, str]]]:
    """Load day-level netshop product + promotion metrics across selected shops.

    Returns the daily facts, the shop-days with product data, and those among them whose visitors
    are unknown because JD's trade overview is missing.
    """
    daily: dict[date, dict[str, float]] = defaultdict(
        lambda: {
            "visitors": 0.0,
            "buyers": 0.0,
            "orders": 0.0,
            "qty": 0.0,
            "sales": 0.0,
            "ad_spend": 0.0,
            "ad_impressions": 0.0,
            "ad_clicks": 0.0,
            "ad_orders": 0.0,
            "ad_order_amount": 0.0,
        }
    )
    covered_pairs: set[tuple[str, str]] = set()
    missing_visitor_pairs: set[tuple[str, str]] = set()
    start_s, end_s = start.isoformat(), end.isoformat()
    completed = _completed_batch_exists()

    for shop_name, plat in shop_platforms:
        src, ds = _product_source_for_platform(plat)
        prod_qs = NetshopRow.objects.filter(
            platform=plat,
            shop_name=shop_name,
            source=src,
            dataset=ds,
            business_date__gte=start_s,
            business_date__lte=end_s,
        ).filter(completed)
        real_prod_qs = prod_qs.exclude(
            source_row_key__startswith="EXCL|"
        ).exclude(last_import_batch_id__startswith="excl-batch:")
        if plat == "京东" and not real_prod_qs.exists():
            prod_qs = NetshopRow.objects.filter(
                platform=plat,
                shop_name=shop_name,
                source__in=["jd_sku_daily", "jd_shop_overview"],
                dataset__in=["spu_daily", "trade_overview"],
                business_date__gte=start_s,
                business_date__lte=end_s,
            ).filter(completed)
            real_prod_qs = prod_qs.exclude(
                source_row_key__startswith="EXCL|"
            ).exclude(last_import_batch_id__startswith="excl-batch:")
            # Both datasets describe the same sales, so a day must not add them together.
            prod_qs = prod_qs.exclude(
                Q(dataset="spu_daily")
                & ~Q(source_row_key__startswith="EXCL|")
                & Q(
                    business_date__in=list(
                        real_prod_qs.filter(dataset="trade_overview")
                        .values_list("business_date", flat=True)
                        .distinct()
                    )
                )
            )

        shop_days = {d for d in real_prod_qs.values_list("business_date", flat=True).distinct() if d}
        covered_pairs.update((shop_name, d) for d in shop_days)
        overview = _load_jd_shop_people(shop_name, start_s, end_s) if plat == "京东" else {}
        if plat == "京东":
            missing_visitor_pairs.update((shop_name, d) for d in shop_days if d not in overview)

        for row in prod_qs.values("business_date").annotate(
            uv=Sum("visitors"),
            buyers=Sum("transaction_customers"),
            orders=Sum("transaction_orders"),
            qty=Sum("transaction_quantity"),
            amt=Sum("transaction_amount_cents"),
        ):
            bdate_str = row["business_date"]
            if not bdate_str:
                continue
            d = date.fromisoformat(bdate_str)
            bucket = daily[d]
            if plat != "京东":
                bucket["visitors"] += float(row["uv"] or 0)
                bucket["buyers"] += float(row["buyers"] or 0)
            elif bdate_str in overview:
                visitors, buyers = overview[bdate_str]
                bucket["visitors"] += visitors
                bucket["buyers"] += buyers
            else:
                bucket["buyers"] += float(row["buyers"] or 0)
            bucket["orders"] += float(row["orders"] or 0)
            bucket["qty"] += float(row["qty"] or 0)
            bucket["sales"] += float(row["amt"] or 0) / 100.0

        # Promotion facts (prefer NetshopPromotionShopDaily, fallback NetshopRow)
        promo_shop_rows = list(
            NetshopPromotionShopDaily.objects.filter(
                platform=plat,
                shop_name=shop_name,
                business_date__gte=start_s,
                business_date__lte=end_s,
            ).values(
                "business_date",
                "spend_cents",
                "impressions",
                "clicks",
                "net_orders",
                "net_transaction_amount_cents",
            )
        )
        if promo_shop_rows:
            for row in promo_shop_rows:
                d = date.fromisoformat(row["business_date"])
                bucket = daily[d]
                bucket["ad_spend"] += float(row["spend_cents"] or 0) / 100.0
                bucket["ad_impressions"] += float(row["impressions"] or 0)
                bucket["ad_clicks"] += float(row["clicks"] or 0)
                bucket["ad_orders"] += float(row["net_orders"] or 0)
                bucket["ad_order_amount"] += float(row["net_transaction_amount_cents"] or 0) / 100.0
        else:
            p_src, p_ds = ("jd_promotion", "ad") if plat == "京东" else ("tmall_promotion", "promotion_daily")
            for row in (
                NetshopRow.objects.filter(
                    platform=plat,
                    shop_name=shop_name,
                    source=p_src,
                    dataset=p_ds,
                    business_date__gte=start_s,
                    business_date__lte=end_s,
                )
                .filter(completed)
                .values("business_date")
                .annotate(
                    spend=Sum("spend_cents"),
                    imp=Sum("impressions"),
                    clicks=Sum("clicks"),
                    orders=Sum("net_orders"),
                    amt=Sum("net_transaction_amount_cents"),
                )
            ):
                bdate_str = row["business_date"]
                if not bdate_str:
                    continue
                d = date.fromisoformat(bdate_str)
                bucket = daily[d]
                bucket["ad_spend"] += float(row["spend"] or 0) / 100.0
                bucket["ad_impressions"] += float(row["imp"] or 0)
                bucket["ad_clicks"] += float(row["clicks"] or 0)
                bucket["ad_orders"] += float(row["orders"] or 0)
                bucket["ad_order_amount"] += float(row["amt"] or 0) / 100.0

    return daily, covered_pairs, missing_visitor_pairs


def _load_top_products(
    shop_platforms: list[tuple[str, str]], wk_start: date, wk_end: date, *, limit: int = 30
) -> list[dict[str, object]]:
    start_s, end_s = wk_start.isoformat(), wk_end.isoformat()
    completed = _completed_batch_exists()
    mixed = {"京东", "天猫"}.issubset({p for _s, p in shop_platforms})
    items: list[dict[str, object]] = []
    for shop_name, plat in shop_platforms:
        src, ds = _product_source_for_platform(plat)
        id_col = "sku_id" if plat == "京东" else "spu_id"
        qs = (
            NetshopRow.objects.filter(
                platform=plat,
                shop_name=shop_name,
                source=src,
                dataset=ds,
                business_date__gte=start_s,
                business_date__lte=end_s,
            )
            .filter(completed)
            .exclude(**{id_col: ""})
        )
        covered_days = (
            qs.exclude(source_row_key__startswith="EXCL|")
            .exclude(last_import_batch_id__startswith="excl-batch:")
            .values("business_date")
            .distinct()
            .count()
        )
        has_missing = covered_days < 7
        for row in (
            qs.values(id_col)
            .annotate(
                name=Max("product_name"),
                uv=Sum("visitors"),
                buyers=Sum("transaction_customers"),
                qty=Sum("transaction_quantity"),
                amt=Sum("transaction_amount_cents"),
            )
            .order_by("-amt")[:limit]
        ):
            uv = int(row["uv"] or 0)
            buyers = int(row["buyers"] or 0)
            sales = round(float(row["amt"] or 0) / 100.0, 2)
            conv = None if (mixed or has_missing or uv <= 0) else _div(buyers, uv)
            items.append(
                {
                    "shopName": shop_name,
                    "platform": plat,
                    "productId": row[id_col],
                    "productName": row["name"] or "",
                    "visitors": None if mixed else uv,
                    "buyers": buyers,
                    "qty": int(row["qty"] or 0),
                    "sales": sales,
                    "conv": round(conv, 6) if conv is not None else None,
                    "uvValue": None if (mixed or uv <= 0) else round(sales / uv, 2),
                }
            )
    items.sort(key=lambda r: (-float(r["sales"]), str(r["productId"])))
    return items[:limit]


def _cs_reader_base_url() -> str:
    raw = (
        os.getenv("TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL", "").strip()
        or "http://127.0.0.1:8071"
    ).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("客服读取服务地址必须为本机回环 HTTP 地址")
    return raw


def _signed_cs_headers(method: str, path: str, query: str) -> dict[str, str] | None:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        return None
    principal_b64 = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": "netshop-weekly-report@local.system",
                    "displayName": "网店周报系统任务",
                    "role": "admin",
                    "scope": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    stamp = str(int(time.time()))
    req_id = f"ns-wk-{uuid.uuid4().hex[:16]}"
    body_sha = hashlib.sha256(b"").hexdigest()
    canonical_msg = "\n".join(["v1", stamp, req_id, method.upper(), path, query, body_sha, principal_b64])
    sig = hmac.new(secret.encode("utf-8"), canonical_msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": body_sha,
        "X-Teruisi-Principal": principal_b64,
        "X-Teruisi-Signature": f"v1={sig}",
    }


def _fetch_cs_weekly_insights_http(
    shop_name: str | None, start_date: date, end_date: date
) -> dict[str, object] | None:
    params: dict[str, str] = {
        "weeklyDigest": "1",
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
    }
    if shop_name:
        params["shopName"] = shop_name
    path = "/api/customer-service/insights"
    query = urllib.parse.urlencode(params)
    headers = _signed_cs_headers("GET", path, query)
    if not headers:
        return None
    try:
        base = _cs_reader_base_url()
        req = urllib.request.Request(f"{base}{path}?{query}", headers=headers, method="GET")
        with _open_loopback_request(req, timeout=8) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _load_cs_weekly_insights(
    shop_name: str | None, start_date: date, end_date: date
) -> dict[str, object] | None:
    role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
    if role in {"netshop_reader", "netshop_writer"}:
        return _fetch_cs_weekly_insights_http(shop_name, start_date, end_date)
    try:
        from customer_service.metrics_insights import build_weekly_slow_and_unconverted_insights

        return build_weekly_slow_and_unconverted_insights(
            shop_name=shop_name,
            start_date=start_date,
            end_date=end_date,
        )
    except ProgrammingError:
        return _fetch_cs_weekly_insights_http(shop_name, start_date, end_date)


def collect_weekly_report_data(
    shop: str | None = None,
    *,
    shops: Iterable[str] | None = None,
    platform: str | None = None,
    end: date | str | None = None,
    weeks_count: int = DEFAULT_WEEKS,
) -> dict[str, object]:
    shop_platforms = resolve_report_shops(shop, shops=shops, platform=platform)
    if not shop_platforms:
        raise ValueError("未找到可用的网店已入库数据，无法生成网店周报")

    shop_names = [s for s, _p in shop_platforms]
    platforms = {p for _s, p in shop_platforms}
    mixed_jd_tmall = {"京东", "天猫"}.issubset(platforms)

    if isinstance(end, str):
        end_date = date.fromisoformat(end.strip()[:10])
    elif end is not None:
        end_date = end
    else:
        end_date = latest_full_week_end(shop_names)
    if end_date is None:
        raise ValueError("未找到完整周的网店日数据，无法生成网店周报")

    earliest_str = (
        NetshopRow.objects.filter(
            _completed_batch_exists(include_excl=False),
            dataset__in=_REPORT_DAILY_DATASETS,
            shop_name__in=shop_names,
            business_date__isnull=False,
        )
        .exclude(source__in=AUXILIARY_NON_STOREFRONT_SOURCES)
        .exclude(shop_name__in=("", *NON_STOREFRONT_SHOP_NAMES))
        .exclude(source_row_key__startswith="EXCL|")
        .aggregate(m=Min("business_date"))["m"]
    )
    earliest = date.fromisoformat(str(earliest_str)[:10]) if earliest_str else end_date - timedelta(days=6)
    first_mon = _first_monday(earliest) or (end_date - timedelta(days=6))
    all_mondays = _mondays_between(first_mon, end_date)
    if not all_mondays:
        all_mondays = [end_date - timedelta(days=end_date.weekday())]
    mondays = all_mondays[-max(1, weeks_count) :]
    data_start = mondays[0]

    # Also load 1 extra prior week and year-ago week if present for WoW/YoY comparability
    fetch_start = min(data_start - timedelta(days=7), mondays[0] - timedelta(days=364))
    daily, covered_pairs, missing_visitor_pairs = _load_daily_facts(shop_platforms, fetch_start, end_date)

    weekly_rows: list[dict[str, object]] = []
    by_monday: dict[date, dict[str, object]] = {}

    for mon in all_mondays:
        sun = mon + timedelta(days=6)
        days_list = _week_days(mon)
        expected_pairs = len(shop_names) * 7
        actual_pairs = sum(
            1 for s in shop_names for d in days_list if (s, d.isoformat()) in covered_pairs
        )
        missing_pairs = max(0, expected_pairs - actual_pairs)
        data_complete = missing_pairs == 0 and expected_pairs > 0
        visitor_gaps = sum(
            1 for s in shop_names for d in days_list if (s, d.isoformat()) in missing_visitor_pairs
        )
        visitors_unknown = mixed_jd_tmall or visitor_gaps > 0
        note = "完整可比" if data_complete else f"不可比(缺{missing_pairs}店日)"
        if visitor_gaps and not mixed_jd_tmall:
            note += f"；访客不可比(缺{visitor_gaps}店日交易概况)"

        agg = defaultdict(float)
        for d in days_list:
            for k, v in daily.get(d, {}).items():
                agg[k] += v

        visitors = agg["visitors"]
        sales = round(agg["sales"], 2)
        buyers = agg["buyers"]
        ad_spend = round(agg["ad_spend"], 2)
        ad_clicks = agg["ad_clicks"]
        ad_imp = agg["ad_impressions"]
        ad_orders = agg["ad_orders"]
        ad_order_amt = round(agg["ad_order_amount"], 2)

        # Enforce口径: blank conversion rate when missing days OR mixed JD+Tmall
        # or when a JD shop-day has no de-duplicated visitor count.
        conv = None if (not data_complete or visitors_unknown) else _div(buyers, visitors)
        aov = _div(sales, buyers)
        ad_ratio = _div(ad_spend, sales)

        row = {
            "monday": mon,
            "sunday": sun,
            "label": _week_summary_label(mon, sun),
            "shortLabel": _week_label(mon, sun),
            "expectedPairs": expected_pairs,
            "coveredPairs": actual_pairs,
            "missingDaysCount": missing_pairs,
            "dataComplete": data_complete,
            "comparable": data_complete,
            "comparableNote": note,
            "visitorGapDays": visitor_gaps,
            "visitors": None if visitors_unknown else int(round(visitors)),
            "buyers": int(round(buyers)),
            "orders": int(round(agg["orders"])),
            "qty": int(round(agg["qty"])),
            "sales": sales,
            "aov": round(aov, 2) if aov is not None else None,
            "conv": round(conv, 6) if conv is not None else None,
            "ad_spend": ad_spend,
            "ad_ratio": round(ad_ratio, 6) if ad_ratio is not None else None,
            "ad_impressions": int(round(ad_imp)),
            "ad_clicks": int(round(ad_clicks)),
            "ad_ctr": round(_div(ad_clicks, ad_imp), 6) if ad_imp else None,
            "ad_cpc": round(_div(ad_spend, ad_clicks), 2) if ad_clicks else None,
            "ad_orders": int(round(ad_orders)),
            "ad_order_amount": ad_order_amt,
            "ad_roi": round(_div(ad_order_amt, ad_spend), 2) if ad_spend else None,
        }
        by_monday[mon] = row

    def _delta_if_comparable(cur: dict[str, object], base: dict[str, object] | None, key: str) -> float | None:
        if not cur["comparable"] or not base or not base["comparable"]:
            return None
        a, b = cur.get(key), base.get(key)
        if a is None or b in (None, 0):
            return None
        return round((float(a) - float(b)) / float(b), 6)

    for idx, mon in enumerate(mondays):
        cur = dict(by_monday[mon])
        prev = by_monday.get(mon - timedelta(days=7))
        yoy = by_monday.get(mon - timedelta(days=364))
        cur["visitors_wow"] = None if mixed_jd_tmall else _delta_if_comparable(cur, prev, "visitors")
        cur["visitors_yoy"] = None if mixed_jd_tmall else _delta_if_comparable(cur, yoy, "visitors")
        cur["sales_wow"] = _delta_if_comparable(cur, prev, "sales")
        cur["sales_yoy"] = _delta_if_comparable(cur, yoy, "sales")
        cur["conv_wow"] = _delta_if_comparable(cur, prev, "conv")
        cur["ad_wow"] = _delta_if_comparable(cur, prev, "ad_spend")
        weekly_rows.append(cur)

    # Daily detail rows for the displayed weeks
    daily_rows: list[dict[str, object]] = []
    for mon in mondays:
        for d in _week_days(mon):
            d_str = d.isoformat()
            covered_day = sum(1 for s in shop_names if (s, d_str) in covered_pairs)
            day_complete = covered_day == len(shop_names)
            visitors_known = not any((s, d_str) in missing_visitor_pairs for s in shop_names)
            vals = daily.get(d, {})
            sales = round(vals.get("sales", 0.0), 2)
            buyers = vals.get("buyers", 0.0)
            visitors = vals.get("visitors", 0.0)
            ad_spend = round(vals.get("ad_spend", 0.0), 2)
            conv = (
                None if (mixed_jd_tmall or not day_complete or not visitors_known) else _div(buyers, visitors)
            )
            daily_rows.append(
                {
                    "weekday": WEEKDAYS_ZH[d.weekday()],
                    "date": d_str,
                    "visitors": None if (mixed_jd_tmall or not visitors_known) else int(round(visitors)),
                    "buyers": int(round(buyers)),
                    "orders": int(round(vals.get("orders", 0.0))),
                    "qty": int(round(vals.get("qty", 0.0))),
                    "sales": sales,
                    "aov": round(_div(sales, buyers), 2) if buyers else None,
                    "conv": round(conv, 6) if conv is not None else None,
                    "ad_spend": ad_spend,
                    "ad_ratio": round(_div(ad_spend, sales), 6) if sales else None,
                    "dayComplete": day_complete,
                    "dayNote": (
                        "缺天(转化率置空)"
                        if not day_complete
                        else ("完整" if visitors_known or mixed_jd_tmall else "缺交易概况(访客与转化率置空)")
                    ),
                }
            )

    latest_mon = mondays[-1]
    latest_sun = latest_mon + timedelta(days=6)
    top_products = _load_top_products(shop_platforms, latest_mon, latest_sun)

    # Customer service weekly insights (isolated loopback HTTP in split-role PG)
    cs_scope_shop = shop_names[0] if len(shop_names) == 1 else None
    cs_insights_summary = _load_cs_weekly_insights(cs_scope_shop, latest_mon, latest_sun)

    scope_label = shop_names[0] if len(shop_names) == 1 else f"汇总({len(shop_names)}家店)"
    return {
        "scopeLabel": scope_label,
        "shops": shop_names,
        "platforms": sorted(platforms),
        "mixedJdTmall": mixed_jd_tmall,
        "endDate": end_date.isoformat(),
        "latestWeek": _week_label(latest_mon, latest_sun),
        "filename": report_filename(scope_label, end_date),
        "weeklyRows": weekly_rows,
        "dailyRows": daily_rows,
        "topProducts": top_products,
        "csInsights": cs_insights_summary,
    }


def report_filename(scope_label: str, end: date) -> str:
    clean = re.sub(r'[\\/:*?"<>|]', "_", scope_label).strip() or "网店"
    return f"{clean}-网店周会数据报表{end:%Y%m%d}.xlsx"


def _openpyxl_available() -> bool:
    try:
        import openpyxl  # noqa: F401
        from openpyxl.chart import BarChart, LineChart, Reference  # noqa: F401

        return True
    except ImportError:
        return False


def _build_with_openpyxl(data: dict[str, object]):
    import openpyxl
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    try:
        from openpyxl.chart.series import SeriesLabel
    except ImportError:
        SeriesLabel = None

    def _name_series(chart, names: list[str]) -> None:
        if SeriesLabel is None:
            return
        for s, name in zip(getattr(chart, "series", []), names):
            s.tx = SeriesLabel(v=name)

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    font_title = Font(name="微软雅黑", size=12, bold=True)
    font_head = Font(name="微软雅黑", size=10, bold=True, color="FFFFFF")
    font_body = Font(name="微软雅黑", size=10)
    font_sum = Font(name="微软雅黑", size=10, bold=True)
    fill_head = PatternFill("solid", fgColor="4472C4")
    fill_warn = PatternFill("solid", fgColor="FFF2CC")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")

    def put(ws, r: int, c: int, val: object, fmt: str | None = None, *, bold: bool = False, fill=None):
        cell = ws.cell(row=r, column=c, value=safe_cell(val))
        cell.font = font_sum if bold else font_body
        if fmt:
            cell.number_format = fmt
        if fill is not None:
            cell.fill = fill
        cell.border = border
        return cell

    # 1. 日周报表对比
    ws_wk = wb.create_sheet("日周报表对比")
    put(ws_wk, 1, 1, f"网店周会报表｜{data['scopeLabel']}（截至 {data['endDate']}）", bold=True)
    ws_wk.cell(row=1, column=1).font = font_title
    wk_headers = [
        "周周期", "访客", "访客环比", "访客同比", "销售额", "销售环比", "销售同比",
        "客单价", "转化率", "推广花费", "推广环比", "推广占比", "完整度/可比状态",
    ]
    for ci, h in enumerate(wk_headers, 1):
        c = ws_wk.cell(row=2, column=ci, value=safe_cell(h))
        c.font, c.fill, c.alignment, c.border = font_head, fill_head, center, border

    weekly_rows = data["weeklyRows"]
    for idx, row in enumerate(weekly_rows, start=3):
        warn_fill = None if row["comparable"] else fill_warn
        vals = [
            (row["label"], None),
            (row["visitors"], "#,##0"),
            (row["visitors_wow"], "0.00%"),
            (row["visitors_yoy"], "0.00%"),
            (row["sales"], "#,##0.00"),
            (row["sales_wow"], "0.00%"),
            (row["sales_yoy"], "0.00%"),
            (row["aov"], "#,##0.00"),
            (row["conv"], "0.00%"),
            (row["ad_spend"], "#,##0.00"),
            (row["ad_wow"], "0.00%"),
            (row["ad_ratio"], "0.00%"),
            (row["comparableNote"], None),
        ]
        for ci, (val, fmt) in enumerate(vals, 1):
            put(ws_wk, idx, ci, val, fmt, fill=warn_fill)

    if weekly_rows:
        last_r = 2 + len(weekly_rows)
        first_r = max(3, last_r - CHART_WEEKS + 1)
        span_weeks = last_r - first_r + 1
        line = LineChart()
        line.title = f"近{span_weeks}周销售额趋势"
        line.height, line.width = 8, 16
        line.add_data(Reference(ws_wk, min_col=5, min_row=first_r, max_row=last_r), titles_from_data=False)
        line.set_categories(Reference(ws_wk, min_col=1, min_row=first_r, max_row=last_r))
        _name_series(line, ["销售额"])
        ws_wk.add_chart(line, f"B{last_r + 2}")

        bar = BarChart()
        bar.title = f"近{span_weeks}周销售额 vs 推广花费对比"
        bar.height, bar.width = 8, 16
        bar.add_data(Reference(ws_wk, min_col=5, min_row=first_r, max_row=last_r), titles_from_data=False)
        bar.add_data(Reference(ws_wk, min_col=10, min_row=first_r, max_row=last_r), titles_from_data=False)
        bar.set_categories(Reference(ws_wk, min_col=1, min_row=first_r, max_row=last_r))
        _name_series(bar, ["销售额", "推广花费"])
        ws_wk.add_chart(bar, f"I{last_r + 2}")

    ws_wk.freeze_panes = "B3"
    for ci in range(1, len(wk_headers) + 1):
        ws_wk.column_dimensions[get_column_letter(ci)].width = 16

    # 2. 日报表对比
    ws_day = wb.create_sheet("日报表对比")
    day_headers = ["星期", "日期", "访客数", "成交人数", "成交单量", "成交件数", "成交金额", "客单价", "转化率", "推广花费", "推广占比", "完整状态"]
    for ci, h in enumerate(day_headers, 1):
        c = ws_day.cell(row=1, column=ci, value=safe_cell(h))
        c.font, c.fill, c.alignment, c.border = font_head, fill_head, center, border
    for idx, row in enumerate(data["dailyRows"], start=2):
        warn_fill = None if row["dayComplete"] else fill_warn
        vals = [
            (row["weekday"], None),
            (row["date"], None),
            (row["visitors"], "#,##0"),
            (row["buyers"], "#,##0"),
            (row["orders"], "#,##0"),
            (row["qty"], "#,##0"),
            (row["sales"], "#,##0.00"),
            (row["aov"], "#,##0.00"),
            (row["conv"], "0.00%"),
            (row["ad_spend"], "#,##0.00"),
            (row["ad_ratio"], "0.00%"),
            (row["dayNote"], None),
        ]
        for ci, (val, fmt) in enumerate(vals, 1):
            put(ws_day, idx, ci, val, fmt, fill=warn_fill)

    # 3. 付费推广报表
    ws_ad = wb.create_sheet("付费推广报表")
    ad_headers = ["周周期", "推广花费", "展现数", "点击数", "点击率", "CPC", "订单行", "推广成交额", "ROI"]
    for ci, h in enumerate(ad_headers, 1):
        c = ws_ad.cell(row=1, column=ci, value=safe_cell(h))
        c.font, c.fill, c.alignment, c.border = font_head, fill_head, center, border
    for idx, row in enumerate(weekly_rows, start=2):
        vals = [
            (row["label"], None),
            (row["ad_spend"], "#,##0.00"),
            (row["ad_impressions"], "#,##0"),
            (row["ad_clicks"], "#,##0"),
            (row["ad_ctr"], "0.00%"),
            (row["ad_cpc"], "#,##0.00"),
            (row["ad_orders"], "#,##0"),
            (row["ad_order_amount"], "#,##0.00"),
            (row["ad_roi"], "#,##0.00"),
        ]
        for ci, (val, fmt) in enumerate(vals, 1):
            put(ws_ad, idx, ci, val, fmt)
    if weekly_rows:
        ad_bar = BarChart()
        ad_bar.title = "周推广花费与成交额"
        ad_bar.height, ad_bar.width = 8, 16
        last_ad = 1 + len(weekly_rows)
        first_ad = max(2, last_ad - CHART_WEEKS + 1)
        ad_bar.add_data(Reference(ws_ad, min_col=2, min_row=first_ad, max_row=last_ad), titles_from_data=False)
        ad_bar.add_data(Reference(ws_ad, min_col=8, min_row=first_ad, max_row=last_ad), titles_from_data=False)
        ad_bar.set_categories(Reference(ws_ad, min_col=1, min_row=first_ad, max_row=last_ad))
        _name_series(ad_bar, ["推广花费", "推广成交额"])
        ws_ad.add_chart(ad_bar, f"B{last_ad + 2}")

    # 4. 单品SPU表现
    ws_prod = wb.create_sheet("单品表现")
    prod_headers = ["店铺", "平台", "商品ID", "商品名称", "访客数", "成交人数", "成交件数", "成交金额", "转化率", "UV价值"]
    for ci, h in enumerate(prod_headers, 1):
        c = ws_prod.cell(row=1, column=ci, value=safe_cell(h))
        c.font, c.fill, c.alignment, c.border = font_head, fill_head, center, border
    for idx, item in enumerate(data["topProducts"], start=2):
        vals = [
            (item["shopName"], None),
            (item["platform"], None),
            (item["productId"], None),
            (item["productName"], None),
            (item["visitors"], "#,##0"),
            (item["buyers"], "#,##0"),
            (item["qty"], "#,##0"),
            (item["sales"], "#,##0.00"),
            (item["conv"], "0.00%"),
            (item["uvValue"], "#,##0.00"),
        ]
        for ci, (val, fmt) in enumerate(vals, 1):
            put(ws_prod, idx, ci, val, fmt)

    # 5. 客服周报概览
    ws_cs = wb.create_sheet("客服数据")
    cs = data.get("csInsights") or {}
    cs_headers = ["分组", "会话数", "接待客户数", "平均首响(秒)", "慢响应数", "慢响应率", "已转化", "未转化"]
    for ci, h in enumerate(cs_headers, 1):
        c = ws_cs.cell(row=1, column=ci, value=safe_cell(h))
        c.font, c.fill, c.alignment, c.border = font_head, fill_head, center, border
    by_group = cs.get("byGroup") or {}
    for idx, gkey in enumerate(("presale", "aftersale", "robot", "all"), start=2):
        g = by_group.get(gkey, {})
        vals = [
            (gkey, None),
            (g.get("sessions", 0), "#,##0"),
            (g.get("uniqueCustomers", 0), "#,##0"),
            (g.get("avgFirstResponseSeconds"), "#,##0.00"),
            (g.get("slowCount", 0), "#,##0"),
            (g.get("slowRate"), "0.00%"),
            (g.get("convertedCount", 0), "#,##0"),
            (g.get("notConvertedCount", 0), "#,##0"),
        ]
        for ci, (val, fmt) in enumerate(vals, 1):
            put(ws_cs, idx, ci, val, fmt)

    # 6. 口径说明
    ws_notes = wb.create_sheet("口径说明")
    notes = [
        ("报表范围", data["scopeLabel"]),
        ("数据截至", data["endDate"]),
        ("混合平台规则", "京东与天猫同时汇总时，访客口径不同，访客数与转化率强制置空（不可合计）"),
        ("京东访客口径", _JD_VISITOR_NOTE),
        ("缺天可比规则", "任意周若存在缺失天，标记为不可比，环比/同比/转化率均强制置空"),
        ("公式注入防护", "所有文本单元格均经 safe_cell 转义处理（= + - @ \\t \\r 前置单引号）"),
    ]
    for idx, (k, v) in enumerate(notes, start=1):
        put(ws_notes, idx, 1, k, bold=True)
        put(ws_notes, idx, 2, v)
    ws_notes.sheet_state = "hidden"

    return wb


def _col_letter(idx: int) -> str:
    res = ""
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _ooxml_cell(ref: str, val: object, style_idx: int = 0) -> str:
    escaped_val = safe_cell(val)
    if escaped_val is None:
        return f'<c r="{ref}" s="{style_idx}"/>'
    if isinstance(escaped_val, bool):
        return f'<c r="{ref}" s="{style_idx}" t="b"><v>{int(escaped_val)}</v></c>'
    if isinstance(escaped_val, (int, float)):
        return f'<c r="{ref}" s="{style_idx}" t="n"><v>{escaped_val}</v></c>'
    text = xml_escape(str(escaped_val))
    return f'<c r="{ref}" s="{style_idx}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def _ooxml_sheet_xml(
    rows: list[list[tuple[object, int]]],
    *,
    col_widths: list[int] | None = None,
    drawing_rid: str | None = None,
) -> str:
    cols_xml = ""
    if col_widths:
        col_defs = "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(col_widths, 1)
        )
        cols_xml = f"<cols>{col_defs}</cols>"

    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells = "".join(
            _ooxml_cell(f"{_col_letter(c_idx)}{r_idx}", val, style)
            for c_idx, (val, style) in enumerate(row, start=1)
        )
        row_xml_parts.append(f'<row r="{r_idx}">{cells}</row>')

    drawing_xml = f'<drawing r:id="{drawing_rid}"/>' if drawing_rid else ""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"{cols_xml}<sheetData>{''.join(row_xml_parts)}</sheetData>{drawing_xml}</worksheet>"
    )


def _ooxml_chart_xml(
    *,
    kind: str,
    title: str,
    sheet_name: str,
    cat_col: str,
    row_start: int,
    row_end: int,
    series_specs: list[tuple[str, str]],
    cat_ax_id: int = 1001,
    val_ax_id: int = 1002,
) -> str:
    """Build ISO/IEC 29500 compliant OOXML <c:chartSpace> with <c:lineChart> or <c:barChart>."""
    chart_tag = "c:lineChart" if kind == "line" else "c:barChart"
    grouping = (
        '<c:grouping val="standard"/><c:varyColors val="0"/>'
        if kind == "line"
        else '<c:barDir val="col"/><c:grouping val="clustered"/><c:varyColors val="0"/>'
    )
    s_sheet = xml_escape(sheet_name)
    cat_ref = f"'{s_sheet}'!${cat_col}${row_start}:${cat_col}${row_end}"

    series_xml_parts: list[str] = []
    for idx, (ser_name, val_col) in enumerate(series_specs):
        val_ref = f"'{s_sheet}'!${val_col}${row_start}:${val_col}${row_end}"
        series_xml_parts.append(
            f'<c:ser><c:idx val="{idx}"/><c:order val="{idx}"/>'
            f"<c:tx><c:v>{xml_escape(ser_name)}</c:v></c:tx>"
            f"<c:cat><c:strRef><c:f>{cat_ref}</c:f></c:strRef></c:cat>"
            f"<c:val><c:numRef><c:f>{val_ref}</c:f></c:numRef></c:val>"
            "</c:ser>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<c:chart>"
        f"<c:title><c:tx><c:rich><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr/></a:pPr>"
        f"<a:r><a:t>{xml_escape(title)}</a:t></a:r></a:p></c:rich></c:tx><c:overlay val=\"0\"/></c:title>"
        '<c:autoTitleDeleted val="0"/>'
        "<c:plotArea><c:layout/>"
        f"<{chart_tag}>{grouping}{''.join(series_xml_parts)}"
        f'<c:axId val="{cat_ax_id}"/><c:axId val="{val_ax_id}"/>'
        f"</{chart_tag}>"
        f'<c:catAx><c:axId val="{cat_ax_id}"/><c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/><c:axPos val="b"/>'
        '<c:majorTickMark val="out"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{val_ax_id}"/><c:crosses val="autoZero"/>'
        '<c:auto val="1"/><c:lblAlgn val="ctr"/><c:lblOffset val="100"/></c:catAx>'
        f'<c:valAx><c:axId val="{val_ax_id}"/><c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/><c:axPos val="l"/><c:majorGridlines/>'
        '<c:numFmt formatCode="#,##0" sourceLinked="0"/>'
        '<c:majorTickMark val="out"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{cat_ax_id}"/><c:crosses val="autoZero"/>'
        '<c:crossBetween val="between"/></c:valAx>'
        "</c:plotArea>"
        '<c:legend><c:legendPos val="b"/><c:overlay val="0"/></c:legend>'
        '<c:plotVisOnly val="1"/>'
        "</c:chart>"
        "</c:chartSpace>"
    )


def _build_pure_ooxml_bytes(data: dict[str, object]) -> bytes:
    """Standards-compliant pure-Python OOXML workbook with native lineChart/barChart XML.

    Style indices in `<cellXfs>`:
    0: General text/default
    1: Title bold 12pt
    2: Header bold white on blue
    3: General text + warning fill (#FFF2CC)
    4: Integer `#,##0` (numFmtId=164)
    5: Integer `#,##0` + warning fill
    6: Amount/decimal `#,##0.00` (numFmtId=165)
    7: Amount/decimal `#,##0.00` + warning fill
    8: Percentage `0.00%` (numFmtId=166)
    9: Percentage `0.00%` + warning fill
    """
    S_TXT, S_TITLE, S_HEAD, S_TXT_WARN = 0, 1, 2, 3
    S_INT, S_INT_WARN = 4, 5
    S_DEC, S_DEC_WARN = 6, 7
    S_PCT, S_PCT_WARN = 8, 9

    weekly_rows = data["weeklyRows"]
    wk_rows: list[list[tuple[object, int]]] = [
        [(f"网店周会报表｜{data['scopeLabel']}（截至 {data['endDate']}）", S_TITLE)],
        [
            (h, S_HEAD)
            for h in (
                "周周期", "访客", "访客环比", "访客同比", "销售额", "销售环比", "销售同比",
                "客单价", "转化率", "推广花费", "推广环比", "推广占比", "完整度/可比状态",
            )
        ],
    ]
    for r in weekly_rows:
        ok = bool(r["comparable"])
        st_txt = S_TXT if ok else S_TXT_WARN
        st_int = S_INT if ok else S_INT_WARN
        st_dec = S_DEC if ok else S_DEC_WARN
        st_pct = S_PCT if ok else S_PCT_WARN
        wk_rows.append(
            [
                (r["label"], st_txt),
                (r["visitors"], st_int),
                (r["visitors_wow"], st_pct),
                (r["visitors_yoy"], st_pct),
                (r["sales"], st_dec),
                (r["sales_wow"], st_pct),
                (r["sales_yoy"], st_pct),
                (r["aov"], st_dec),
                (r["conv"], st_pct),
                (r["ad_spend"], st_dec),
                (r["ad_wow"], st_pct),
                (r["ad_ratio"], st_pct),
                (r["comparableNote"], st_txt),
            ]
        )

    day_rows: list[list[tuple[object, int]]] = [
        [(h, S_HEAD) for h in ("星期", "日期", "访客数", "成交人数", "成交单量", "成交件数", "成交金额", "客单价", "转化率", "推广花费", "推广占比", "完整状态")]
    ]
    for r in data["dailyRows"]:
        ok = bool(r["dayComplete"])
        st_txt = S_TXT if ok else S_TXT_WARN
        st_int = S_INT if ok else S_INT_WARN
        st_dec = S_DEC if ok else S_DEC_WARN
        st_pct = S_PCT if ok else S_PCT_WARN
        day_rows.append(
            [
                (r["weekday"], st_txt), (r["date"], st_txt), (r["visitors"], st_int), (r["buyers"], st_int),
                (r["orders"], st_int), (r["qty"], st_int), (r["sales"], st_dec), (r["aov"], st_dec),
                (r["conv"], st_pct), (r["ad_spend"], st_dec), (r["ad_ratio"], st_pct),
                (r["dayNote"], st_txt),
            ]
        )

    ad_rows: list[list[tuple[object, int]]] = [
        [(h, S_HEAD) for h in ("周周期", "推广花费", "展现数", "点击数", "点击率", "CPC", "订单行", "推广成交额", "ROI")]
    ]
    for r in weekly_rows:
        ad_rows.append(
            [
                (r["label"], S_TXT), (r["ad_spend"], S_DEC), (r["ad_impressions"], S_INT),
                (r["ad_clicks"], S_INT), (r["ad_ctr"], S_PCT), (r["ad_cpc"], S_DEC),
                (r["ad_orders"], S_INT), (r["ad_order_amount"], S_DEC), (r["ad_roi"], S_DEC),
            ]
        )

    prod_rows: list[list[tuple[object, int]]] = [
        [(h, S_HEAD) for h in ("店铺", "平台", "商品ID", "商品名称", "访客数", "成交人数", "成交件数", "成交金额", "转化率", "UV价值")]
    ]
    for item in data["topProducts"]:
        prod_rows.append(
            [
                (item["shopName"], S_TXT), (item["platform"], S_TXT), (item["productId"], S_TXT),
                (item["productName"], S_TXT), (item["visitors"], S_INT), (item["buyers"], S_INT),
                (item["qty"], S_INT), (item["sales"], S_DEC), (item["conv"], S_PCT), (item["uvValue"], S_DEC),
            ]
        )

    cs = data.get("csInsights") or {}
    by_group = cs.get("byGroup") or {}
    cs_rows: list[list[tuple[object, int]]] = [
        [(h, S_HEAD) for h in ("分组", "会话数", "接待客户数", "平均首响(秒)", "慢响应数", "慢响应率", "已转化", "未转化")]
    ]
    for gkey in ("presale", "aftersale", "robot", "all"):
        g = by_group.get(gkey, {})
        cs_rows.append(
            [
                (gkey, S_TXT), (g.get("sessions", 0), S_INT), (g.get("uniqueCustomers", 0), S_INT),
                (g.get("avgFirstResponseSeconds"), S_DEC), (g.get("slowCount", 0), S_INT),
                (g.get("slowRate"), S_PCT), (g.get("convertedCount", 0), S_INT), (g.get("notConvertedCount", 0), S_INT),
            ]
        )

    notes_rows: list[list[tuple[object, int]]] = [
        [("报表范围", S_TITLE), (data["scopeLabel"], S_TXT)],
        [("数据截至", S_TITLE), (data["endDate"], S_TXT)],
        [("混合平台规则", S_TITLE), ("京东与天猫同时汇总时，访客口径不同，访客数与转化率强制置空（不可合计）", S_TXT)],
        [("京东访客口径", S_TITLE), (_JD_VISITOR_NOTE, S_TXT)],
        [("缺天可比规则", S_TITLE), ("任意周若存在缺失天，标记为不可比，环比/同比/转化率均强制置空", S_TXT)],
        [("公式注入防护", S_TITLE), ("所有文本单元格均经 safe_cell 转义处理（= + - @ \\t \\r 前置单引号）", S_TXT)],
    ]

    last_wk_row = max(3, 2 + len(weekly_rows))
    first_wk_row = max(3, last_wk_row - CHART_WEEKS + 1)
    span_wk = last_wk_row - first_wk_row + 1
    chart1_xml = _ooxml_chart_xml(
        kind="line",
        title=f"近{span_wk}周销售额趋势",
        sheet_name="日周报表对比",
        cat_col="A",
        row_start=first_wk_row,
        row_end=last_wk_row,
        series_specs=[("销售额", "E")],
        cat_ax_id=1001,
        val_ax_id=1002,
    )
    chart2_xml = _ooxml_chart_xml(
        kind="bar",
        title=f"近{span_wk}周销售额 vs 推广花费对比",
        sheet_name="日周报表对比",
        cat_col="A",
        row_start=first_wk_row,
        row_end=last_wk_row,
        series_specs=[("销售额", "E"), ("推广花费", "J")],
        cat_ax_id=2001,
        val_ax_id=2002,
    )

    last_ad_row = max(2, 1 + len(weekly_rows))
    first_ad_row = max(2, last_ad_row - CHART_WEEKS + 1)
    chart3_xml = _ooxml_chart_xml(
        kind="bar",
        title="周推广花费与成交额",
        sheet_name="付费推广报表",
        cat_col="A",
        row_start=first_ad_row,
        row_end=last_ad_row,
        series_specs=[("推广花费", "B"), ("推广成交额", "H")],
        cat_ax_id=3001,
        val_ax_id=3002,
    )

    # Non-zero valid EMU sizes (~15.8cm x 7.9cm = 5715000 x 2857500 EMUs)
    emu_cx = 5_715_000
    emu_cy = 2_857_500
    drawing_row = last_wk_row + 2
    drawing1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<xdr:twoCellAnchor>"
        f"<xdr:from><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{drawing_row}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
        f"<xdr:to><xdr:col>7</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{drawing_row + 14}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>"
        '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr id="2" name="LineChart"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
        f'<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="{emu_cx}" cy="{emu_cy}"/></xdr:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" r:id="rId1"/>'
        "</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>"
        "</xdr:twoCellAnchor>"
        "<xdr:twoCellAnchor>"
        f"<xdr:from><xdr:col>8</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{drawing_row}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
        f"<xdr:to><xdr:col>13</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{drawing_row + 14}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>"
        '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr id="3" name="BarChart"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
        f'<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="{emu_cx}" cy="{emu_cy}"/></xdr:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" r:id="rId2"/>'
        "</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>"
        "</xdr:twoCellAnchor>"
        "</xdr:wsDr>"
    )

    drawing1_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart2.xml"/>'
        "</Relationships>"
    )

    ad_drawing_row = last_ad_row + 2
    drawing2_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<xdr:twoCellAnchor>"
        f"<xdr:from><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{ad_drawing_row}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
        f"<xdr:to><xdr:col>8</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{ad_drawing_row + 14}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>"
        '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr id="4" name="AdBarChart"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr>'
        f'<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="{emu_cx}" cy="{emu_cy}"/></xdr:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" r:id="rId1"/>'
        "</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/>"
        "</xdr:twoCellAnchor>"
        "</xdr:wsDr>"
    )

    drawing2_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="../charts/chart3.xml"/>'
        "</Relationships>"
    )

    sheet1_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>'
        "</Relationships>"
    )

    sheet3_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing2.xml"/>'
        "</Relationships>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="3">'
        '<numFmt numFmtId="164" formatCode="#,##0"/>'
        '<numFmt numFmtId="165" formatCode="#,##0.00"/>'
        '<numFmt numFmtId="166" formatCode="0.00%"/>'
        "</numFmts>"
        '<fonts count="3">'
        '<font><sz val="10"/><name val="微软雅黑"/></font>'
        '<font><b/><sz val="12"/><name val="微软雅黑"/></font>'
        '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="微软雅黑"/></font>'
        "</fonts>"
        '<fills count="4">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF4472C4"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFFFF2CC"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="10">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        '<xf numFmtId="0" fontId="2" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="0" xfId="0" applyFill="1"/>'
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        '<xf numFmtId="164" fontId="0" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFill="1"/>'
        '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        '<xf numFmtId="165" fontId="0" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFill="1"/>'
        '<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        '<xf numFmtId="166" fontId="0" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFill="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )

    sheet_specs = [
        ("日周报表对比", "visible", _ooxml_sheet_xml(wk_rows, col_widths=[18] + [14] * 12, drawing_rid="rId1")),
        ("日报表对比", "visible", _ooxml_sheet_xml(day_rows, col_widths=[12] * 12)),
        ("付费推广报表", "visible", _ooxml_sheet_xml(ad_rows, col_widths=[16] + [14] * 8, drawing_rid="rId1")),
        ("单品表现", "visible", _ooxml_sheet_xml(prod_rows, col_widths=[16, 10, 18, 30, 12, 12, 12, 14, 12, 12])),
        ("客服数据", "visible", _ooxml_sheet_xml(cs_rows, col_widths=[14] * 8)),
        ("口径说明", "hidden", _ooxml_sheet_xml(notes_rows, col_widths=[24, 80])),
    ]

    sheets_xml = "".join(
        f'<sheet name="{xml_escape(name)}" sheetId="{idx}"'
        + (' state="hidden"' if state == "hidden" else "")
        + f' r:id="rId{idx}"/>'
        for idx, (name, state, _body) in enumerate(sheet_specs, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheets_xml}</sheets></workbook>"
    )
    wb_rels = "".join(
        f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheet_specs) + 1)
    ) + f'<Relationship Id="rId{len(sheet_specs) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{wb_rels}</Relationships>'
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, len(sheet_specs) + 1)
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{sheet_overrides}"
        '<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
        '<Override PartName="/xl/drawings/drawing2.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
        '<Override PartName="/xl/charts/chart1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/>'
        '<Override PartName="/xl/charts/chart2.xml" ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/>'
        '<Override PartName="/xl/charts/chart3.xml" ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/>'
        "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        for idx, (_name, _state, body) in enumerate(sheet_specs, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", body.encode("utf-8"))
        zf.writestr("xl/worksheets/_rels/sheet1.xml.rels", sheet1_rels_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/_rels/sheet3.xml.rels", sheet3_rels_xml.encode("utf-8"))
        zf.writestr("xl/drawings/drawing1.xml", drawing1_xml.encode("utf-8"))
        zf.writestr("xl/drawings/_rels/drawing1.xml.rels", drawing1_rels_xml.encode("utf-8"))
        zf.writestr("xl/drawings/drawing2.xml", drawing2_xml.encode("utf-8"))
        zf.writestr("xl/drawings/_rels/drawing2.xml.rels", drawing2_rels_xml.encode("utf-8"))
        zf.writestr("xl/charts/chart1.xml", chart1_xml.encode("utf-8"))
        zf.writestr("xl/charts/chart2.xml", chart2_xml.encode("utf-8"))
        zf.writestr("xl/charts/chart3.xml", chart3_xml.encode("utf-8"))
    return buf.getvalue()


def build_workbook(
    shop: str | None = None,
    end: date | str | None = None,
    *,
    shops: Iterable[str] | None = None,
    platform: str | None = None,
    weeks_count: int = DEFAULT_WEEKS,
):
    data = collect_weekly_report_data(
        shop, shops=shops, platform=platform, end=end, weeks_count=weeks_count
    )
    meta = {
        "scopeLabel": data["scopeLabel"],
        "shops": data["shops"],
        "platforms": data["platforms"],
        "mixedJdTmall": data["mixedJdTmall"],
        "endDate": data["endDate"],
        "latestWeek": data["latestWeek"],
        "filename": data["filename"],
        "weeks": len(data["weeklyRows"]),
    }
    if _openpyxl_available():
        return _build_with_openpyxl(data), meta
    return None, {**meta, "data": data, "engine": "pure_ooxml"}


def build_bytes(
    shop: str | None = None,
    end: date | str | None = None,
    *,
    shops: Iterable[str] | None = None,
    platform: str | None = None,
    weeks_count: int = DEFAULT_WEEKS,
) -> tuple[bytes, dict[str, Any]]:
    data = collect_weekly_report_data(
        shop, shops=shops, platform=platform, end=end, weeks_count=weeks_count
    )
    meta: dict[str, Any] = {
        "scopeLabel": data["scopeLabel"],
        "shops": data["shops"],
        "platforms": data["platforms"],
        "mixedJdTmall": data["mixedJdTmall"],
        "endDate": data["endDate"],
        "latestWeek": data["latestWeek"],
        "filename": data["filename"],
        "weeks": len(data["weeklyRows"]),
        "weeklyRows": data["weeklyRows"],
    }
    if _openpyxl_available():
        wb = _build_with_openpyxl(data)
        buf = io.BytesIO()
        wb.save(buf)
        meta["engine"] = "openpyxl"
        return buf.getvalue(), meta
    meta["engine"] = "pure_ooxml"
    return _build_pure_ooxml_bytes(data), meta


def _sanitize_drive_id(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        value = str(value)
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate or candidate.startswith("-") or ".." in candidate:
        return ""
    if not _SAFE_DRIVE_ID_RE.fullmatch(candidate):
        return ""
    if re.search(r"=[^=]", candidate):
        return ""
    lowered = candidate.lower()
    if any(tok in lowered for tok in _DRIVE_FORBIDDEN_TOKENS):
        return ""
    return candidate


def _sanitize_drive_folder_path(value: object) -> str:
    if not isinstance(value, str):
        return ""
    candidate = _ILLEGAL_XML_CHARS_RE.sub("", value).strip()
    if not candidate or "\n" in candidate or "\r" in candidate or "\t" in candidate:
        return ""
    if candidate.startswith(_DRIVE_PATH_FORBIDDEN_PREFIXES):
        return ""
    if "\\" in candidate or ".." in candidate or re.match(r"^[A-Za-z]:[/\\]", candidate):
        return ""
    lowered = candidate.lower()
    if any(lowered.startswith(prefix) or lowered == prefix.rstrip("/") for prefix in _LOCAL_HOST_PATH_PREFIXES):
        return ""
    if any(marker in lowered for marker in _LOCAL_TEMP_MARKERS):
        return ""
    if any(tok in lowered for tok in (*_DRIVE_FORBIDDEN_TOKENS, *_DRIVE_PATH_EXTRA_FORBIDDEN_TOKENS)):
        return ""
    return candidate[:160]


def extract_safe_drive_archive_info(
    drive_upload: object,
    *,
    requested_folder_id: str | None = None,
) -> dict[str, str] | None:
    """Extract credential-free DingTalk Drive location/node metadata from an upload receipt."""
    if not isinstance(drive_upload, dict):
        return None

    layers: list[dict[str, Any]] = []
    seen: set[int] = set()
    queue: list[tuple[dict[str, Any], int]] = [(drive_upload, 0)]
    while queue:
        current, depth = queue.pop(0)
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        layers.append(current)
        if depth >= 6:
            continue
        for sub_key in ("receipt", "result", "data", "entry", "dentry", "node", "file", "upload", "folder"):
            sub_val = current.get(sub_key)
            if isinstance(sub_val, dict) and id(sub_val) not in seen:
                queue.append((sub_val, depth + 1))

    def _pick(keys: tuple[str, ...], sanitizer: Callable[[object], str]) -> str:
        for key in keys:
            for layer in layers:
                if key in layer:
                    cleaned = sanitizer(layer.get(key))
                    if cleaned:
                        return cleaned
        return ""

    node_id = _pick(("nodeId", "dentryId", "fileId", "dentryUuid", "id"), _sanitize_drive_id)
    folder_id = _pick(("folderId", "parentId", "parentDentryId", "dirId"), _sanitize_drive_id)
    if not folder_id and requested_folder_id is not None:
        folder_id = _sanitize_drive_id(requested_folder_id)
    space_id = _pick(("spaceId", "driveSpaceId"), _sanitize_drive_id)
    folder_path = _pick(
        ("folderPath", "directoryPath", "parentPath", "dirPath", "spacePath", "folderName", "parentName"),
        _sanitize_drive_folder_path,
    )

    base_label = folder_path or ("指定钉盘目录" if folder_id else "钉盘默认归档目录")
    id_parts: list[str] = []
    if folder_id:
        id_parts.append(f"目录ID: {folder_id}")
    if node_id:
        id_parts.append(f"节点ID: {node_id}")
    if space_id:
        id_parts.append(f"空间ID: {space_id}")
    display_text = f"{base_label}（{' | '.join(id_parts)}）" if id_parts else base_label

    return {
        "folderPath": folder_path,
        "folderId": folder_id,
        "nodeId": node_id,
        "spaceId": space_id,
        "displayText": display_text,
    }


def _open_loopback_request(req: urllib.request.Request, *, timeout: int = 65):
    urlopen_fn = urllib.request.urlopen
    if getattr(urlopen_fn, "__module__", "") != "urllib.request":
        return urlopen_fn(req, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def _is_pre_connect_refused(err: BaseException) -> bool:
    if isinstance(err, ConnectionRefusedError):
        return True
    return isinstance(err, urllib.error.URLError) and isinstance(err.reason, ConnectionRefusedError)


def _is_timeout_error(err: BaseException) -> bool:
    if isinstance(err, (TimeoutError, socket.timeout)):
        return True
    return isinstance(err, urllib.error.URLError) and isinstance(err.reason, (TimeoutError, socket.timeout))


def _upload_via_dws_bridge(
    file_path: Path,
    *,
    file_name: str,
    folder_id: str | None = None,
) -> dict[str, object] | None:
    """Prefer loopback 5792 DWS bridge `POST /drive/upload` when configured; return None if unconfigured/unreachable."""
    raw_url = os.getenv("TERUISI_DWS_BRIDGE_URL", "").strip().rstrip("/")
    secret = os.getenv("TERUISI_DWS_BRIDGE_SECRET", "").strip()
    if not raw_url or len(secret.encode("utf-8")) < 16:
        return None
    parsed_url = urllib.parse.urlsplit(raw_url)
    if parsed_url.scheme != "http" or (parsed_url.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise NetshopApiError("宿主机 DWS 桥仅允许绑定本机回环地址", code="invalid_request", status=400)

    raw_bytes = file_path.read_bytes()
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    def _post_bridge(path: str, payload: dict[str, object]) -> dict[str, object]:
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + b"\n" + body_bytes, hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            f"{raw_url}{path}",
            data=body_bytes,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "X-Teruisi-Timestamp": ts,
                "X-Teruisi-Signature": sig,
            },
        )
        with _open_loopback_request(req, timeout=65) as resp:
            return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8") or "{}")

    upload_payload: dict[str, object] = {
        "fileName": file_name,
        "contentBase64": b64,
        "sha256": sha256_hex,
    }
    if folder_id:
        upload_payload["folderId"] = folder_id.strip()
        upload_payload["folder"] = folder_id.strip()

    def _handle_bridge_transport_error(exc: BaseException) -> None:
        if _is_pre_connect_refused(exc):
            if getattr(settings, "DJANGO_PROCESS_ROLE", "development") in {"netshop_reader", "netshop_writer"}:
                raise NetshopApiError(
                    "宿主机 DWS 桥（5792）未就绪，无法归档网店周报",
                    code="dws_bridge_unavailable",
                    status=503,
                ) from exc
            return
        is_timeout = _is_timeout_error(exc)
        raise NetshopApiError(
            "DWS 桥上传钉盘中断或超时（结果未知，已停止自动回退重传以防重复归档）",
            code="dws_bridge_timeout" if is_timeout else "dws_bridge_result_unknown",
            status=504,
        ) from exc

    try:
        res = _post_bridge("/drive/upload", upload_payload)
        if isinstance(res, dict) and res.get("ok"):
            return {
                "fileName": file_name,
                "channel": "dws_bridge",
                "receipt": res.get("result") or res,
            }
        msg = str((res or {}).get("message") or (res or {}).get("error") or "DWS 桥上传钉盘失败")
        raise NetshopApiError(msg, code="dws_bridge_error", status=422)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            # Compatibility fallback to /v1/dws drive.archive_file on older bridge process
            try:
                v1_res = _post_bridge(
                    "/v1/dws",
                    {
                        "command": "drive.archive_file",
                        "confirmationDigest": sha256_hex,
                        "params": {
                            "fileName": file_name,
                            "contentBase64": b64,
                            **({"folderId": folder_id.strip()} if folder_id else {}),
                        },
                    },
                )
                if isinstance(v1_res, dict) and v1_res.get("ok"):
                    return {
                        "fileName": file_name,
                        "channel": "dws_bridge",
                        "receipt": v1_res.get("result") or v1_res,
                    }
            except urllib.error.HTTPError as err2:
                detail2 = err2.read(2048).decode("utf-8", errors="replace")[:300]
                raise NetshopApiError(
                    f"DWS 桥上传失败（HTTP {err2.code}）：{detail2}",
                    code="dws_bridge_error",
                    status=502 if err2.code >= 500 else 422,
                ) from err2
            except (OSError, urllib.error.URLError, http.client.HTTPException) as err2:
                _handle_bridge_transport_error(err2)
                return None
        detail = err.read(2048).decode("utf-8", errors="replace")[:300]
        raise NetshopApiError(
            f"DWS 桥上传钉盘失败（HTTP {err.code}）：{detail}",
            code="dws_bridge_error",
            status=502 if err.code >= 500 else 422,
        ) from err
    except (OSError, urllib.error.URLError, http.client.HTTPException) as err:
        _handle_bridge_transport_error(err)
        # Pre-connect refused in local dev/CLI environment -> fallback to local dws CLI
        return None


def _default_drive_uploader(
    file_path: Path,
    *,
    file_name: str | None = None,
    folder_id: str | None = None,
) -> dict[str, object]:
    target_name = (file_name or file_path.name).strip()
    bridge_receipt = _upload_via_dws_bridge(
        file_path,
        file_name=target_name,
        folder_id=folder_id,
    )
    if bridge_receipt is not None:
        return bridge_receipt
    return upload_file_to_drive(
        file_path,
        file_name=target_name,
        folder_id=folder_id,
        allow_bridge=False,
    )


def archive_monday_weekly_report(
    shop: str | None = None,
    *,
    shops: Iterable[str] | None = None,
    platform: str | None = None,
    end: date | str | None = None,
    weeks_count: int = DEFAULT_WEEKS,
    dry_run: bool = False,
    output_path: str | Path | None = None,
    folder_id: str | None = None,
    uploader: Callable[..., dict[str, object]] | None = None,
) -> dict[str, object]:
    """Callable entrypoint for Monday 《网店周会 Excel》 Drive archival (M9 dingtalk_schedules)."""
    xlsx_bytes, meta = build_bytes(
        shop, end=end, shops=shops, platform=platform, weeks_count=weeks_count
    )
    digest = hashlib.sha256(xlsx_bytes).hexdigest()

    saved_path: str | None = None
    if output_path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(xlsx_bytes)
        saved_path = str(dest.resolve())

    if dry_run:
        return {
            "status": "dry_run_ok",
            "filename": meta["filename"],
            "sizeBytes": len(xlsx_bytes),
            "sha256": digest,
            "outputPath": saved_path,
            "meta": meta,
            "driveUpload": None,
            "driveArchive": None,
        }

    upload_fn = uploader or _default_drive_uploader
    with tempfile.TemporaryDirectory(prefix="teruisi-netshop-weekly-") as tmp_dir:
        temp_file = Path(tmp_dir) / str(meta["filename"])
        temp_file.write_bytes(xlsx_bytes)
        drive_receipt = upload_fn(
            temp_file,
            file_name=str(meta["filename"]),
            folder_id=folder_id,
        )

    return {
        "status": "archived",
        "filename": meta["filename"],
        "sizeBytes": len(xlsx_bytes),
        "sha256": digest,
        "outputPath": saved_path,
        "meta": meta,
        "driveUpload": drive_receipt,
        "driveArchive": extract_safe_drive_archive_info(drive_receipt, requested_folder_id=folder_id),
    }
