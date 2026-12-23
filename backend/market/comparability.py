"""Six-level market ranking comparability alignment and mismatch guard.

Rejects silent mixing across missing categories, missing months, differing
sources/granularities (daily vs. rolling vs. official calendar month),
misaligned dates, differing operation scopes (pop vs. self), and differing
price-band filters.
"""
from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from typing import Any, NamedTuple

ZERO_BASE = "对比期销额为零"


def _to_date(value: date | str) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _infer_calendar_month(start: date, end: date, explicit: bool | None) -> bool:
    if explicit is not None:
        return bool(explicit)
    return (
        start.year == end.year
        and start.month == end.month
        and start.day == 1
        and end.day == monthrange(end.year, end.month)[1]
    )


class Board(NamedTuple):
    category: str
    period_start: date
    period_end: date
    is_calendar_month: bool
    scope: str
    price_band_filter: str

    @property
    def source(self) -> str:
        if self.is_calendar_month:
            return "month"
        return "daily" if self.period_start == self.period_end else "rolling"


def board(entry: Any) -> Board:
    if isinstance(entry, Board):
        return entry
    if isinstance(entry, Mapping):
        category = str(entry["category"])
        start = _to_date(entry["period_start"])
        end = _to_date(entry["period_end"])
        explicit_month = entry.get("is_calendar_month")
        scope = str(entry["scope"])
        price_band_filter = str(entry.get("price_band_filter", "全部"))
    else:
        category = str(entry.category)
        start = _to_date(entry.period_start)
        end = _to_date(entry.period_end)
        explicit_month = getattr(entry, "is_calendar_month", None)
        scope = str(entry.scope)
        price_band_filter = str(getattr(entry, "price_band_filter", "全部"))
    return Board(
        category=category,
        period_start=start,
        period_end=end,
        is_calendar_month=_infer_calendar_month(start, end, explicit_month),
        scope=scope,
        price_band_filter=price_band_filter,
    )


def coverage(boards: Iterable[Board], owners: Mapping[str, str]) -> dict[str, Any]:
    board_list = list(boards)
    by_cat: dict[tuple[str, str, str, str], set[tuple[date, date]]] = defaultdict(set)
    for b in board_list:
        owner = owners.get(b.category, b.category)
        by_cat[owner, b.source, b.scope, b.price_band_filter].add((b.period_start, b.period_end))
    groups: dict[tuple[str, str, str, tuple[tuple[date, date], ...]], list[str]] = defaultdict(list)
    for (cat, source, scope, band), periods in sorted(by_cat.items()):
        ranges: list[tuple[date, date]] = []
        for start, end in sorted(periods):
            if source == "daily" and ranges and start == ranges[-1][1] + timedelta(days=1):
                ranges[-1] = (ranges[-1][0], end)
            else:
                ranges.append((start, end))
        groups[source, scope, band, tuple(ranges)].append(cat)
    present = {k[0] for k in by_cat}
    return {
        "categories": [c for c in dict.fromkeys(owners.values()) if c in present],
        "sources": sorted({k[1] for k in by_cat}),
        "scopes": sorted({k[2] for k in by_cat}),
        "price_band_filters": sorted({k[3] for k in by_cat}),
        "covered_from": min((b.period_start.isoformat() for b in board_list), default=None),
        "covered_to": max((b.period_end.isoformat() for b in board_list), default=None),
        "ranges": [
            {
                "categories": cats,
                "source": source,
                "scope": scope,
                "price_band_filter": band,
                "dates": [[s.isoformat(), e.isoformat()] for s, e in periods],
            }
            for (source, scope, band, periods), cats in groups.items()
        ],
    }


def _slot(b: Board, start: date, monthly: bool, kind: str) -> tuple[int, tuple[Any, ...]]:
    s, e = b.period_start, b.period_end
    if monthly:
        month = (s.year - start.year) * 12 + s.month - start.month
        last = 0 if b.source == "month" and e.day == monthrange(e.year, e.month)[1] else e.day
        return month, (s.day, last)
    if kind == "mom":
        return 0, ((s - start).days, (e - start).days)
    if s == e == start and s.month == 2 and s.day == 29:
        return 0, ((0, 2, 28), (0, 2, 28))
    return 0, ((s.year - start.year, s.month, s.day), (e.year - start.year, e.month, e.day))


def align(
    current: Iterable[Board],
    base: Iterable[Board],
    owners: Mapping[str, str],
    start: date,
    base_start: date,
    monthly: bool,
    kind: str,
    max_dropped: float,
) -> dict[str, Any]:
    current_list = list(current)
    base_list = list(base)

    def index(boards: Sequence[Board], anchor: date) -> dict[tuple[Any, ...], dict[str, Board]]:
        result: dict[tuple[Any, ...], dict[str, Board]] = defaultdict(dict)
        for b in boards:
            month, dates = _slot(b, anchor, monthly, kind)
            owner = owners.get(b.category, b.category)
            key = (owner, month, b.source, dates, b.scope, b.price_band_filter)
            result[key][b.category] = b
        return result

    left, right = index(current_list, start), index(base_list, base_start)
    keep: set[Board] = set()
    prev: set[Board] = set()
    excluded: dict[str, set[str]] = defaultdict(set)
    for key in left.keys() & right.keys():
        a, b = left[key], right[key]
        if len(a) == len(b) == 1:
            keep.update(a.values())
            prev.update(b.values())
        else:
            for name in a.keys() & b.keys():
                keep.add(a[name])
                prev.add(b[name])
            if a.keys() != b.keys():
                excluded["别名叠加不一致"].add(key[0])

    why = ("类目缺榜", "月份缺榜", "来源或粒度不同", "日期不对应", "经营模式不同", "基准价格段不同")
    for side, other in ((left, right), (right, left)):
        missing = side.keys() - other.keys()
        for n, reason in enumerate(why, 1):
            if not missing:
                break
            present = {k[:n] for k in other}
            diff = {k for k in missing if k[:n] not in present}
            excluded[reason].update(k[0] for k in diff)
            missing -= diff
    union = {k[0] for k in left} | {k[0] for k in right}
    common = {owners.get(b.category, b.category) for b in keep}
    reason: str | None = None
    if not base_list:
        reason = "对比期缺榜"
    elif not keep:
        reason = "两期无可比交集"
    elif len(union - common) > max_dropped * len(union):
        reason = f"排除类目超过 {max_dropped:.0%}"
    return {
        "current": frozenset(keep),
        "base": frozenset(prev),
        "common": common,
        "dropped": union - common,
        "reason": reason,
        "excluded": {k: sorted(v) for k, v in excluded.items() if v},
    }


def comparison(
    match: Mapping[str, Any],
    owners: Mapping[str, str],
    kind: str,
    cur: Mapping[str, Any] | None,
    base: Mapping[str, Any] | None,
    keys: Sequence[str],
) -> dict[str, Any]:
    def side(values: Mapping[str, Any] | None, name: str) -> dict[str, Any]:
        return {**{k: (values or {}).get(k) for k in keys}, "coverage": coverage(match[name], owners)}

    reason = match["reason"]
    if not reason and (not cur or not base):
        reason = "可比范围缺数"
    if not reason and not base["gmv_wan"]:
        reason = ZERO_BASE
    excluded = match["excluded"]
    note = None
    if reason or excluded:
        label = "同比" if kind == "yoy" else "环比"
        desc = f"销额不比：{reason}" if reason else f"只比 {len(match['common'])} 个类目的对应榜期"
        if reason and cur and base and reason != ZERO_BASE:
            desc += (
                f"；共同覆盖 {len(match['common'])} 个类目，估算销额本期 {cur['gmv_wan']:,.2f} 万元、"
                f"对比期 {base['gmv_wan']:,.2f} 万元"
            )
        detail = "、".join(excluded) if reason != "对比期缺榜" else ""
        note = label + desc + (f"（已排除：{detail}）" if detail else "") + "。"
    return {
        "comparable": not reason,
        "reason": reason,
        "excluded": excluded,
        "note": note,
        "current": side(cur, "current"),
        "base": side(base, "base"),
    }


def check_period_comparability(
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
    """Convenience wrapper converting entries/dicts into Boards and running align + comparison."""
    cur_boards = [board(item) for item in current_entries]
    base_boards = [board(item) for item in base_entries]
    if owners is None:
        categories = list(dict.fromkeys(b.category for b in (*cur_boards, *base_boards)))
        resolved_owners = {cat: cat for cat in categories}
    else:
        resolved_owners = owners
    match = align(
        cur_boards,
        base_boards,
        resolved_owners,
        _to_date(start),
        _to_date(base_start),
        monthly,
        kind,
        max_dropped,
    )
    return comparison(match, resolved_owners, kind, cur_totals, base_totals, keys)
