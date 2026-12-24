"""Single authoritative monthly-vs-daily market ranking source selector.

Implements the daily-first monthly selection rule for ``MarketRankingEntry``:
when daily ranking snapshots cover the target category × scope × dimension
month completely, prefer aggregating daily snapshots; otherwise fall back to
the monthly TOP ranking snapshot with an explicit lower-bound disclosure.
"""
from __future__ import annotations

import calendar
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

from django.db.models import Exists, F, Max, Min, OuterRef, Q, QuerySet

from .comparability import Board, board, check_period_comparability
from .models import MarketRankingEntry

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YEAR_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
# Replaced category -> the categories that list its products now. Its month boards of
# January to June 2026 repeat products that the daily boards of these two also hold.
SUPERSEDED_CATEGORIES = {"商用净饮水设备": ("商用净水设备", "商用开水器蒸气奶泡机")}


def month_expected_days(year_month: str) -> int:
    if not isinstance(year_month, str) or not YEAR_MONTH_RE.fullmatch(year_month):
        raise ValueError("year_month 必须为 YYYY-MM 格式")
    year, month = int(year_month[:4]), int(year_month[5:7])
    if not 1 <= month <= 12:
        raise ValueError("月份必须在 01 到 12 之间")
    return calendar.monthrange(year, month)[1]


def is_daily_period(period_start: str, period_end: str) -> bool:
    if not (ISO_DATE_RE.fullmatch(period_start or "") and ISO_DATE_RE.fullmatch(period_end or "")):
        return False
    try:
        start = date.fromisoformat(period_start)
        end = date.fromisoformat(period_end)
    except ValueError:
        return False
    return start == end


def is_monthly_period(period_start: str, period_end: str) -> bool:
    if not (ISO_DATE_RE.fullmatch(period_start or "") and ISO_DATE_RE.fullmatch(period_end or "")):
        return False
    try:
        start = date.fromisoformat(period_start)
        end = date.fromisoformat(period_end)
    except ValueError:
        return False
    if start.year != end.year or start.month != end.month or start.day != 1:
        return False
    return end.day == calendar.monthrange(start.year, start.month)[1]


def select_monthly_source(
    daily_days_present: int,
    expected_month_days: int,
    has_monthly_snapshot: bool,
    *,
    min_daily_coverage_ratio: float = 1.0,
) -> dict[str, Any]:
    """Pure, deterministic source selector shared across page, export, and AI."""
    if expected_month_days <= 0:
        raise ValueError("expected_month_days 必须为正整数")
    if daily_days_present < 0:
        raise ValueError("daily_days_present 不能为负数")
    if not 0 < min_daily_coverage_ratio <= 1.0:
        raise ValueError("min_daily_coverage_ratio 必须在 (0, 1] 区间")

    threshold = int(expected_month_days * min_daily_coverage_ratio)
    if daily_days_present > 0 and daily_days_present >= threshold:
        return {
            "source": "daily_sum",
            "isLowerBound": False,
            "coverageDays": daily_days_present,
            "expectedDays": expected_month_days,
            "disclosure": "当月日榜覆盖完整，优先使用日榜累计（仍属 TOP 榜单覆盖口径，非完整行业大盘）。",
        }
    if has_monthly_snapshot:
        return {
            "source": "monthly_top_snapshot",
            "isLowerBound": True,
            "coverageDays": daily_days_present,
            "expectedDays": expected_month_days,
            "disclosure": "当月日榜覆盖不完整，回退使用 TOP 月榜口径（代表榜单覆盖下限，非完整行业大盘）。",
        }
    return {
        "source": "incomplete",
        "isLowerBound": True,
        "coverageDays": daily_days_present,
        "expectedDays": expected_month_days,
        "disclosure": "当月既无完整日榜也无月榜快照，不可推算或补零全月市场规模。",
    }


def _without_superseded(rows: list[MarketRankingEntry]) -> list[MarketRankingEntry]:
    """Count a product once per month: its current category wins over the replaced one.

    Only rows added up together are compared, so the replaced category alone is unchanged.
    """
    if not any(row.category in SUPERSEDED_CATEGORIES for row in rows):
        return rows
    present = {(row.category, row.scope, row.ranking_dimension, row.sku_code, row.period_end[:7]) for row in rows}
    return [
        row for row in rows
        if not any(
            (category, row.scope, row.ranking_dimension, row.sku_code, row.period_end[:7]) in present
            for category in SUPERSEDED_CATEGORIES.get(row.category, ())
        )
    ]


def single_source_rows(
    rows: Sequence[MarketRankingEntry],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[MarketRankingEntry]:
    """Keep either the daily rows or the whole-month row of each board and month, never both.

    Coverage is read from the whole board, not from ``rows``: a brand or search
    filter must not make a complete daily month look incomplete. A range that cuts
    through a month never adds the whole-month row to that range's daily rows.
    """
    months = {row.period_end[:7] for row in rows}
    if not months:
        return list(rows)
    month_ends = {month: f"{month}-{month_expected_days(month):02d}" for month in months}
    whole_months = Q()
    for month, last_day in month_ends.items():
        whole_months |= Q(period_start=f"{month}-01", period_end=last_day)
    boards = MarketRankingEntry.objects.filter(category__in={row.category for row in rows}).order_by()
    columns = ("category", "scope", "ranking_dimension", "period_end")
    monthly = {
        (category, scope, dimension, period_end[:7])
        for category, scope, dimension, period_end in boards.filter(whole_months).values_list(*columns).distinct()
    }
    if not monthly:
        return _without_superseded(list(rows))

    daily_in_month = Q()
    for month in {key[3] for key in monthly}:
        daily_in_month |= Q(period_end__gte=f"{month}-01", period_end__lte=month_ends[month])
    days: dict[tuple[str, str, str, str], int] = {}
    daily = boards.filter(daily_in_month, period_start=F("period_end"))
    if start_date:
        daily = daily.filter(period_end__gte=start_date)
    if end_date:
        daily = daily.filter(period_end__lte=end_date)
    for category, scope, dimension, period_end in daily.values_list(*columns).distinct():
        key = (category, scope, dimension, period_end[:7])
        days[key] = days.get(key, 0) + 1

    use_daily: dict[tuple[str, str, str, str], bool] = {}
    for key in monthly:
        month, present = key[3], days.get(key, 0)
        whole_month_in_range = (not start_date or start_date <= f"{month}-01") and (
            not end_date or end_date >= month_ends[month]
        )
        use_daily[key] = (
            select_monthly_source(present, month_expected_days(month), True)["source"] == "daily_sum"
            if whole_month_in_range
            else present > 0
        )

    kept = []
    for row in rows:
        daily_wins = use_daily.get((row.category, row.scope, row.ranking_dimension, row.period_end[:7]))
        if daily_wins is True and is_monthly_period(row.period_start, row.period_end):
            continue
        if daily_wins is False and is_daily_period(row.period_start, row.period_end):
            continue
        kept.append(row)
    return _without_superseded(kept)


def _month_spans(queryset: QuerySet) -> list[tuple[str, str, str, str, str]]:
    """Whole-month boards in ``queryset`` as (category, scope, dimension, first day, last day)."""
    spans = queryset.order_by().values_list(
        "category", "scope", "ranking_dimension", "period_start", "period_end"
    ).distinct()
    return [span for span in spans if is_monthly_period(span[3], span[4])]


def _daily_rows_in_span(queryset: QuerySet, span: tuple[str, str, str, str, str]) -> QuerySet:
    category, scope, dimension, first, last = span
    return queryset.filter(
        category=category, scope=scope, ranking_dimension=dimension,
        period_start=F("period_end"), period_end__gte=first, period_end__lte=last,
    )


def _month_row(span: tuple[str, str, str, str, str]) -> Q:
    category, scope, dimension, first, last = span
    return Q(category=category, scope=scope, ranking_dimension=dimension, period_start=first, period_end=last)


def single_source_sku_rows(queryset: QuerySet) -> QuerySet:
    """Rows of ONE product code that may be added up: per board and month, daily or whole-month.

    Decided on the product's own days, so a product that left the TOP list for some
    days uses its month row, and a product without a month row keeps its daily rows.
    """
    drop = Q()
    for span in _month_spans(queryset.exclude(period_start=F("period_end"))):
        current = SUPERSEDED_CATEGORIES.get(span[0])
        if current and queryset.filter(
            category__in=current, scope=span[1], ranking_dimension=span[2],
            period_end__gte=span[3], period_end__lte=span[4],
        ).exists():
            drop |= _month_row(span)
            continue
        daily = _daily_rows_in_span(queryset, span)
        days = daily.order_by().values("period_end").distinct().count()
        if select_monthly_source(days, month_expected_days(span[3][:7]), True)["source"] == "daily_sum":
            drop |= _month_row(span)
        elif days:
            category, scope, dimension, first, last = span
            drop |= Q(category=category, scope=scope, ranking_dimension=dimension,
                      period_start=F("period_end"), period_end__gte=first, period_end__lte=last)
    return queryset.exclude(drop) if drop else queryset


def hide_ranges_beside_daily(history: QuerySet) -> QuerySet:
    """For ONE product's history on one board: a month row is not one more point among its days.

    Stays inside the caller's single statement; the trend read is limited to two.
    """
    days = history.order_by().filter(
        period_start=F("period_end"), period_end__gte=OuterRef("period_start"), period_end__lte=OuterRef("period_end")
    )
    return history.filter(Q(period_start=F("period_end")) | ~Exists(days))


def hide_month_boards_beside_daily(
    queryset: QuerySet,
    *,
    categories: Sequence[str] = (),
    start_date: str | None = None,
    end_date: str | None = None,
) -> QuerySet:
    """For the ranking list: hide a whole-month board where the range has daily boards of that month.

    No daily row is ever hidden. Boards are checked without the list's other filters,
    and only by exact month periods, so the period index serves the lookup.
    """
    boards = MarketRankingEntry.objects.all()
    data = boards.aggregate(first=Min("period_end"), last=Max("period_end"))
    if not data["first"]:
        return queryset
    # A month board overlapping the range ends in one of these months.
    month = max(data["first"], start_date or data["first"])[:7]
    last_month = min(data["last"], end_date or data["last"])[:7]
    whole_months = Q()
    while month <= last_month:
        whole_months |= Q(period_start=f"{month}-01", period_end=f"{month}-{month_expected_days(month):02d}")
        year, number = int(month[:4]), int(month[5:])
        month = f"{year + number // 12:04d}-{number % 12 + 1:02d}"
    if not whole_months:
        return queryset
    monthly = boards.filter(whole_months)
    if categories:
        monthly = monthly.filter(category__in=categories)
    drop = Q()
    for span in _month_spans(monthly):
        category, scope, dimension, first, last = span
        in_range = (category, scope, dimension, max(first, start_date or first), min(last, end_date or last))
        if _daily_rows_in_span(boards, in_range).exists():
            drop |= _month_row(span)
    return queryset.exclude(drop) if drop else queryset


def resolve_category_month_source(
    category: str,
    scope: str,
    ranking_dimension: str,
    year_month: str,
) -> dict[str, Any]:
    """Read-only database lookup using the single monthly-vs-daily selector."""
    expected_days = month_expected_days(year_month)
    month_start = f"{year_month}-01"
    month_end = f"{year_month}-{expected_days:02d}"
    periods = list(
        MarketRankingEntry.objects.filter(
            category=category,
            scope=scope,
            ranking_dimension=ranking_dimension,
            period_start__gte=month_start,
            period_end__lte=month_end,
        )
        .values_list("period_start", "period_end")
        .distinct()
    )
    daily_dates = {ps for ps, pe in periods if is_daily_period(ps, pe)}
    has_monthly = any(ps == month_start and pe == month_end for ps, pe in periods)
    decision = select_monthly_source(len(daily_dates), expected_days, has_monthly)
    return {
        "category": category,
        "scope": scope,
        "rankingDimension": ranking_dimension,
        "yearMonth": year_month,
        "boardGranularity": (
            "daily" if decision["source"] == "daily_sum"
            else "month" if decision["source"] == "monthly_top_snapshot"
            else None
        ),
        **decision,
    }


def _month_boards_for_category(
    category: str,
    scope: str,
    ranking_dimension: str,
    year_month: str,
    price_band_filter: str,
) -> tuple[dict[str, Any], list[Board]]:
    expected_days = month_expected_days(year_month)
    month_start = f"{year_month}-01"
    month_end = f"{year_month}-{expected_days:02d}"
    periods = list(
        MarketRankingEntry.objects.filter(
            category=category,
            scope=scope,
            ranking_dimension=ranking_dimension,
            price_band_filter=price_band_filter,
            period_start__gte=month_start,
            period_end__lte=month_end,
        )
        .values_list("period_start", "period_end")
        .distinct()
    )
    daily_dates = sorted({ps for ps, pe in periods if is_daily_period(ps, pe)})
    has_monthly = any(ps == month_start and pe == month_end for ps, pe in periods)
    decision = select_monthly_source(len(daily_dates), expected_days, has_monthly)
    source_meta = {
        "category": category,
        "scope": scope,
        "rankingDimension": ranking_dimension,
        "yearMonth": year_month,
        **decision,
    }
    if decision["source"] == "daily_sum":
        boards = [
            board({
                "category": category,
                "period_start": day,
                "period_end": day,
                "is_calendar_month": False,
                "scope": scope,
                "price_band_filter": price_band_filter,
            })
            for day in daily_dates
        ]
    elif decision["source"] == "monthly_top_snapshot":
        boards = [
            board({
                "category": category,
                "period_start": month_start,
                "period_end": month_end,
                "is_calendar_month": True,
                "scope": scope,
                "price_band_filter": price_band_filter,
            })
        ]
    else:
        boards = []
    return source_meta, boards


def assess_boards_comparability(
    current_entries: Iterable[Any],
    base_entries: Iterable[Any],
    *,
    start: date | str,
    base_start: date | str,
    owners: Mapping[str, str] | None = None,
    monthly: bool = False,
    kind: str = "mom",
    max_dropped: float = 0.25,
    cur_totals: Mapping[str, Any] | None = None,
    base_totals: Mapping[str, Any] | None = None,
    keys: Sequence[str] = ("gmv_wan",),
) -> dict[str, Any]:
    """Compare two market board collections with the 6-level comparability guard."""
    return check_period_comparability(
        current_entries,
        base_entries,
        start=start,
        base_start=base_start,
        owners=owners,
        monthly=monthly,
        kind=kind,
        max_dropped=max_dropped,
        cur_totals=cur_totals,
        base_totals=base_totals,
        keys=keys,
    )


def resolve_comparable_month_sources(
    categories: Sequence[str],
    scope: str,
    ranking_dimension: str,
    current_month: str,
    base_month: str,
    *,
    kind: str = "mom",
    price_band_filter: str = "全部",
    max_dropped: float = 0.25,
    base_scope: str | None = None,
    cur_totals: Mapping[str, Any] | None = None,
    base_totals: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve current/base month sources per category and block daily-vs-month or pop-vs-self mixing."""
    resolved_base_scope = base_scope or scope
    cur_sources: list[dict[str, Any]] = []
    base_sources: list[dict[str, Any]] = []
    cur_boards: list[Board] = []
    base_boards: list[Board] = []
    for category in categories:
        cur_meta, c_boards = _month_boards_for_category(
            category, scope, ranking_dimension, current_month, price_band_filter
        )
        base_meta, b_boards = _month_boards_for_category(
            category, resolved_base_scope, ranking_dimension, base_month, price_band_filter
        )
        cur_sources.append(cur_meta)
        base_sources.append(base_meta)
        cur_boards.extend(c_boards)
        base_boards.extend(b_boards)

    result = assess_boards_comparability(
        cur_boards,
        base_boards,
        start=f"{current_month}-01",
        base_start=f"{base_month}-01",
        owners={cat: cat for cat in categories},
        monthly=True,
        kind=kind,
        max_dropped=max_dropped,
        cur_totals=cur_totals,
        base_totals=base_totals,
    )
    return {
        **result,
        "currentSources": cur_sources,
        "baseSources": base_sources,
    }
