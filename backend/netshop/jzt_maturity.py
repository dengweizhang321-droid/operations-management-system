"""Stage 3-C: JZT 7-14 day maturation curve, r_infinity, and maturity cutoff."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.db.models import Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import NetshopRow

_UNSET = object()


EARLY_DAYS = 1
MIN_MATURITY_DAYS = 7
MAX_MATURITY_DAYS = 14
DEFAULT_MATURITY_DAYS = 14
MAX_MATURED_DAYS = 90
MIN_MATURED_DAYS = 20

_EXCL_PREFIX = "EXCL|"
_METRIC_COL = {
    "amount": "net_transaction_amount_cents",
    "orders": "net_orders",
}


def normalize_maturity_days(days: int | None = None) -> int:
    if days is None:
        return DEFAULT_MATURITY_DAYS
    val = int(days)
    if val < MIN_MATURITY_DAYS:
        return MIN_MATURITY_DAYS
    if val > MAX_MATURITY_DAYS:
        return MAX_MATURITY_DAYS
    return val


def matured_cutoff(as_of: date, days: int | None = None) -> date:
    """Dates <= matured_cutoff(as_of, days) have completed the 7-14d attribution window."""
    n = normalize_maturity_days(days)
    return as_of - timedelta(days=n + 1)


def is_matured(business_date: date | str, as_of: date, *, maturity_days: int | None = None) -> bool:
    day = date.fromisoformat(business_date) if isinstance(business_date, str) else business_date
    return day <= matured_cutoff(as_of, maturity_days)


def compute_r_infinity(
    early_by_day: Mapping[date, Decimal | int | float],
    mature_by_day: Mapping[date, Decimal | int | float],
    *,
    as_of: date,
    maturity_days: int = DEFAULT_MATURITY_DAYS,
    min_matured_days: int = MIN_MATURED_DAYS,
    metric: str = "amount",
) -> dict[str, object]:
    """Compute r_infinity = sum(matured_n_day) / sum(early_1_day) over matured dates."""
    if metric not in _METRIC_COL:
        raise ValueError(f"metric 只能是 amount / orders，收到 {metric!r}")
    n = normalize_maturity_days(maturity_days)
    cutoff = matured_cutoff(as_of, n)
    common_days = sorted(
        (d for d in (set(early_by_day) & set(mature_by_day)) if d <= cutoff),
        reverse=True,
    )[:MAX_MATURED_DAYS]
    if len(common_days) < min_matured_days:
        return {
            "value": None,
            "maturedDays": len(common_days),
            "cutoffDate": cutoff.isoformat(),
            "maturityDays": n,
            "note": (
                f"已成熟（≤{cutoff.isoformat()}）且双口径齐备只有 {len(common_days)} 天，"
                f"不足 {min_matured_days} 天，无法计算 r_infinity（不按 1.0 兜底）。"
            ),
        }
    s_raw = sum((Decimal(str(mature_by_day[d])) for d in common_days), Decimal("0"))
    s_early = sum((Decimal(str(early_by_day[d])) for d in common_days), Decimal("0"))
    if s_early <= 0:
        return {
            "value": None,
            "maturedDays": len(common_days),
            "cutoffDate": cutoff.isoformat(),
            "maturityDays": n,
            "note": f"近 {len(common_days)} 个成熟日的 {EARLY_DAYS} 天归因合计为 0，比值无意义。",
        }
    value = float(s_raw / s_early)
    return {
        "value": value,
        "maturedDays": len(common_days),
        "cutoffDate": cutoff.isoformat(),
        "maturityDays": n,
        "note": f"最近 {len(common_days)} 个成熟日：{n} 天归因 ÷ {EARLY_DAYS} 天归因 = {value:.3f}",
    }


def _caliber_days_from_raw(raw_json: object) -> int | None:
    if not isinstance(raw_json, dict):
        return None
    for key in ("clickOrOrderDay", "归因周期", "转化周期", "口径天数"):
        val = raw_json.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        if isinstance(val, str):
            digits = "".join(ch for ch in val if ch.isdigit())
            if digits:
                return int(digits)
    return None


def r_infinity(
    shop_name: str,
    *,
    as_of: date | None = None,
    metric: str = "amount",
    maturity_days: int = DEFAULT_MATURITY_DAYS,
    platform: str = "京东",
    min_matured_days: int = MIN_MATURED_DAYS,
) -> dict[str, object]:
    """Compute r_infinity from jd_promotion NetshopRow records when dual-caliber data exists."""
    if metric not in _METRIC_COL:
        raise ValueError(f"metric 只能是 amount / orders，收到 {metric!r}")
    as_of = as_of or timezone.localdate()
    n = normalize_maturity_days(maturity_days)
    cutoff = matured_cutoff(as_of, n)
    # Bound scan to the last MAX_MATURED_DAYS window (compute_r_infinity never uses older days).
    window_start = cutoff - timedelta(days=MAX_MATURED_DAYS - 1)
    col = _METRIC_COL[metric]

    base_qs = NetshopRow.objects.filter(
        source="jd_promotion",
        dataset="ad",
        platform=platform,
        shop_name=shop_name,
        business_date__gte=window_start.isoformat(),
        business_date__lte=cutoff.isoformat(),
    ).exclude(source_row_key__startswith=_EXCL_PREFIX)

    early_by_day: dict[date, Decimal] = defaultdict(Decimal)
    mature_by_day: dict[date, Decimal] = defaultdict(Decimal)
    all_matured_dates: set[date] = set()

    if connection.vendor == "postgresql":
        cal_expr = Coalesce(
            KeyTextTransform("clickOrOrderDay", "raw_json"),
            KeyTextTransform("归因周期", "raw_json"),
            KeyTextTransform("转化周期", "raw_json"),
            KeyTextTransform("口径天数", "raw_json"),
        )
        grouped_rows = (
            base_qs.annotate(_cal=cal_expr)
            .values("business_date", "_cal")
            .annotate(_total=Sum(col))
        )
        for item in grouped_rows:
            bdate_str = item.get("business_date")
            if not bdate_str:
                continue
            bdate = date.fromisoformat(bdate_str)
            all_matured_dates.add(bdate)
            cal_raw = item.get("_cal")
            cal_days = _caliber_days_from_raw({"clickOrOrderDay": cal_raw}) if cal_raw is not None else None
            amount = Decimal(str(item.get("_total") or 0))
            if cal_days == EARLY_DAYS:
                early_by_day[bdate] += amount
            elif cal_days is not None and cal_days >= MIN_MATURITY_DAYS:
                mature_by_day[bdate] += amount
    else:
        for bdate_str, val, raw_json in base_qs.values_list("business_date", col, "raw_json"):
            if not bdate_str:
                continue
            bdate = date.fromisoformat(bdate_str)
            all_matured_dates.add(bdate)
            cal_days = _caliber_days_from_raw(raw_json)
            amount = Decimal(str(val or 0))
            if cal_days == EARLY_DAYS:
                early_by_day[bdate] += amount
            elif cal_days is not None and cal_days >= MIN_MATURITY_DAYS:
                mature_by_day[bdate] += amount

    if not early_by_day or not mature_by_day:
        return {
            "value": None,
            "maturedDays": len(all_matured_dates),
            "cutoffDate": cutoff.isoformat(),
            "maturityDays": n,
            "matureOnly": True,
            "note": (
                f"当前 70 列报表为单一归因口径（已成熟 {len(all_matured_dates)} 天，"
                f"截止 {cutoff.isoformat()}），无 1 天/14 天双口径对照，不伪造 r_infinity。"
            ),
        }
    res = compute_r_infinity(
        early_by_day,
        mature_by_day,
        as_of=as_of,
        maturity_days=n,
        min_matured_days=min_matured_days,
        metric=metric,
    )
    res["matureOnly"] = False
    return res


def mature_daily(
    shop_name: str,
    date_from: date,
    date_to: date,
    *,
    as_of: date | None = None,
    maturity_days: int = DEFAULT_MATURITY_DAYS,
    platform: str = "京东",
    r_inf_amount: float | None | object = _UNSET,
    r_inf_orders: float | None | object = _UNSET,
) -> list[dict[str, object]]:
    """Aggregate jd_promotion rows into matured vs immature daily SKU buckets."""
    as_of = as_of or timezone.localdate()
    n = normalize_maturity_days(maturity_days)
    cutoff = matured_cutoff(as_of, n)
    has_immature = date_to > cutoff
    if r_inf_amount is _UNSET:
        r_inf_amount = (
            r_infinity(shop_name, as_of=as_of, metric="amount", maturity_days=n, platform=platform).get("value")
            if has_immature
            else None
        )
    if r_inf_orders is _UNSET:
        r_inf_orders = (
            r_infinity(shop_name, as_of=as_of, metric="orders", maturity_days=n, platform=platform).get("value")
            if has_immature
            else None
        )

    qs = (
        NetshopRow.objects.filter(
            source="jd_promotion",
            dataset="ad",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=date_from.isoformat(),
            business_date__lte=date_to.isoformat(),
        )
        .exclude(business_date="")
        .exclude(business_date__isnull=True)
        .values("business_date", "sku_id")
        .annotate(
            spend=Sum("spend_cents"),
            amount=Sum("net_transaction_amount_cents"),
            orders=Sum("net_orders"),
            clicks=Sum("clicks"),
        )
    )

    grouped: dict[tuple[str, str], dict[str, int]] = {}
    for row in qs:
        bdate_str = str(row.get("business_date") or "")
        if not bdate_str:
            continue
        key = (bdate_str, str(row.get("sku_id") or ""))
        grouped[key] = {
            "spend": int(row.get("spend") or 0),
            "amount": int(row.get("amount") or 0),
            "orders": int(row.get("orders") or 0),
            "clicks": int(row.get("clicks") or 0),
        }

    out: list[dict[str, object]] = []
    for (bdate_str, sku_id), agg in sorted(grouped.items()):
        bdate = date.fromisoformat(bdate_str)
        estimated = bdate > cutoff
        amount_raw = agg["amount"]
        orders_raw = agg["orders"]
        amount_mature = float(amount_raw)
        orders_mature = float(orders_raw)
        if estimated:
            if r_inf_amount is not None:
                amount_mature = max(float(amount_raw), float(amount_raw) * float(r_inf_amount))
            if r_inf_orders is not None:
                orders_mature = max(float(orders_raw), float(orders_raw) * float(r_inf_orders))
        out.append(
            {
                "date": bdate_str,
                "skuId": sku_id,
                "spendCents": agg["spend"],
                "clicks": agg["clicks"],
                "amountRawCents": amount_raw,
                "amountMatureCents": round(amount_mature, 2),
                "ordersRaw": orders_raw,
                "ordersMature": round(orders_mature, 3),
                "isMatured": not estimated,
                "isEstimated": estimated,
                "maturityUncertain": estimated and r_inf_amount is None,
            }
        )
    return out


def window_maturity_summary(
    shop_name: str,
    date_from: date,
    date_to: date,
    *,
    as_of: date | None = None,
    maturity_days: int = DEFAULT_MATURITY_DAYS,
    platform: str = "京东",
) -> dict[str, object]:
    """Summarize matured vs immature ROI over [date_from, date_to].

    Only matured dates (<= matured_cutoff) are treated as authoritative ROI unless
    r_infinity is available; immature dates alone never mark ROI as known-bad.
    """
    as_of = as_of or timezone.localdate()
    n = normalize_maturity_days(maturity_days)
    cutoff = matured_cutoff(as_of, n)
    r_inf = (
        r_infinity(shop_name, as_of=as_of, metric="amount", maturity_days=n, platform=platform)
        if date_to > cutoff
        else {"value": None}
    )
    rows = mature_daily(
        shop_name,
        date_from,
        date_to,
        as_of=as_of,
        maturity_days=n,
        platform=platform,
        r_inf_amount=r_inf.get("value"),
        r_inf_orders=None,
    )

    matured_days_set = {r["date"] for r in rows if r["isMatured"]}
    immature_days_set = {r["date"] for r in rows if not r["isMatured"]}
    total_spend = sum(int(r["spendCents"]) for r in rows)
    matured_spend = sum(int(r["spendCents"]) for r in rows if r["isMatured"])
    matured_revenue = sum(float(r["amountMatureCents"]) for r in rows if r["isMatured"])
    estimated_spend = sum(int(r["spendCents"]) for r in rows if not r["isMatured"])
    estimated_revenue = sum(float(r["amountMatureCents"]) for r in rows if not r["isMatured"])

    roi_known = matured_spend > 0
    if roi_known:
        matured_roi = round(matured_revenue / matured_spend, 4)
        note = (
            f"已成熟窗口（≤{cutoff.isoformat()}，{len(matured_days_set)}天）："
            f"成交 {matured_revenue / 100:.2f} 元 ÷ 花费 {matured_spend / 100:.2f} 元 = ROI {matured_roi:.2f}"
        )
    elif total_spend > 0 and immature_days_set:
        matured_roi = None
        note = (
            f"窗口内仅有 {len(immature_days_set)} 天未过 {n} 天归因成熟期（cutoff={cutoff.isoformat()}），"
            "成熟 ROI 暂不可判（不误杀/不误熔断）。"
        )
    else:
        matured_roi = None
        note = f"窗口 {date_from.isoformat()}~{date_to.isoformat()} 无推广花费，成熟 ROI 无从算起。"

    return {
        "window": [date_from.isoformat(), date_to.isoformat()],
        "asOf": as_of.isoformat(),
        "maturityDays": n,
        "cutoffDate": cutoff.isoformat(),
        "maturedDays": len(matured_days_set),
        "immatureDays": len(immature_days_set),
        "totalSpendCents": total_spend,
        "maturedSpendCents": matured_spend,
        "maturedRevenueCents": round(matured_revenue, 2),
        "estimatedSpendCents": estimated_spend,
        "estimatedRevenueCents": round(estimated_revenue, 2),
        "maturedRoi": matured_roi,
        "roiKnown": roi_known,
        "rInfinity": r_inf.get("value"),
        "note": note,
    }
