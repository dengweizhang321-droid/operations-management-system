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

from .comparability import Board, board, check_period_comparability
from .models import MarketRankingEntry

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YEAR_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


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
