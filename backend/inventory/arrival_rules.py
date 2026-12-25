"""到货核销的纯计算：哪些快照可用、每段认到多少、怎么分给计划。不碰数据库。

段记作 [S, E)：S 是段初快照日，E 是段末快照日，覆盖 S 日到 E−1 日的发货和到货。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
EXPORT_HOUR_LIMIT = 6  # 只有当天 00:00（含）到 06:00（不含）导出的快照才当分段点
ROW_RATIO_PERCENT = 80  # 广东仓行数不得少于前一份可用快照的这个比例
MATCH_FROM = 20  # 未到数达到这个件数才允许“几乎相等”
MATCH_PERCENT = 2


@dataclass(frozen=True)
class Batch:
    id: str
    snapshot_date: date
    exported_at: datetime | None  # 带时区


@dataclass(frozen=True)
class Usable:
    day: date
    batch_id: str


@dataclass(frozen=True)
class Segment:
    start: date
    end: date
    start_batch_id: str
    end_batch_id: str
    opening: int
    closing: int
    outbound: int
    raw: int
    received: int
    status: str  # ok / waiting_sales


@dataclass(frozen=True)
class Override:
    kind: str  # set
    received: int | None
    through_date: date | None


@dataclass(frozen=True)
class Plan:
    id: str
    status: str
    order_date: date  # 没有下单日的用创建日
    created_at: datetime
    planned: int
    override: Override | None = None
    grace_until: date = date.max  # 过了这天还没到齐的排到后面
    closed_received: int = 0  # 结束时记下的已到数：最多拿这么多
    closed_recognized: int = 0  # 结束时库存里认到的件数：没拿够就先拿
    closed_through: date | None = None  # 已完成、已取消的：结束时算到哪天


@dataclass(frozen=True)
class Allocation:
    plan_id: str
    segment_index: int
    source: str  # estimated / manual
    quantity: int
    basis: str = ""  # only / matched / order / overdue / manual
    uncertain: bool = False


def exported_in_window(batch: Batch) -> bool:
    if batch.exported_at is None:
        return False
    local = batch.exported_at.astimezone(SHANGHAI)
    return local.date() == batch.snapshot_date and local.hour < EXPORT_HOUR_LIMIT


def usable_snapshots(batches: Iterable[Batch], guangdong_row_counts: Mapping[str, int]) -> list[Usable]:
    """batches 是每个快照日最新完成的那个批次。不可用的日期按缺天处理。"""
    result: list[Usable] = []
    previous_rows = 0
    for batch in sorted(batches, key=lambda item: item.snapshot_date):
        rows = int(guangdong_row_counts.get(batch.id, 0))
        if not exported_in_window(batch) or rows <= 0 or rows * 100 < previous_rows * ROW_RATIO_PERCENT:
            continue
        previous_rows = rows
        result.append(Usable(batch.snapshot_date, batch.id))
    return result


def plan_start(usable: Sequence[Usable], order_date: date) -> date | None:
    """下单日当天或之前最近的一份可用快照。"""
    start = None
    for snapshot in usable:
        if snapshot.day > order_date:
            break
        start = snapshot.day
    return start


def build_segments(
    usable: Sequence[Usable], start: date, stock_by_batch: Mapping[str, int],
    outflows: Mapping[date, int], sales_as_of: date | None,
) -> list[Segment]:
    """单个货品的到货段。快照里没有这个货品按 0；outflows 是广东仓每天发货的正数量。"""
    days = [snapshot for snapshot in usable if snapshot.day >= start]
    segments: list[Segment] = []
    for first, second in zip(days, days[1:]):
        opening = int(stock_by_batch.get(first.batch_id, 0))
        closing = int(stock_by_batch.get(second.batch_id, 0))
        outbound = sum(
            outflows.get(first.day + timedelta(days=offset), 0)
            for offset in range((second.day - first.day).days)
        )
        raw = closing - opening + outbound
        waiting = sales_as_of is None or second.day - timedelta(days=1) > sales_as_of
        segments.append(Segment(
            first.day, second.day, first.batch_id, second.batch_id, opening, closing, outbound, raw,
            0 if waiting else max(0, raw), "waiting_sales" if waiting else "ok",
        ))
    return segments


def match_tolerance(outstanding: int) -> int:
    return 0 if outstanding < MATCH_FROM else max(1, outstanding * MATCH_PERCENT // 100)


def _capacity(plan: Plan, segment: Segment, manual: int, estimated: int) -> tuple[int, str]:
    """这条计划在这一段最多还能拿几件，以及算系统分的还是人工数。

    已完成、已取消的计划在结束时算过的那些段里照原样参与，这样别的计划分到的一件不变；
    之后认到的货不再给它。
    """
    if plan.status != "confirmed" and (
        plan.closed_through is None or segment.start > plan.closed_through
    ):
        return 0, "estimated"
    outstanding = plan.planned - manual - estimated
    override = plan.override
    if override is None:
        return outstanding, "estimated"
    fixed = int(override.received or 0)
    if segment.start <= (override.through_date or date.max):
        return min(outstanding, fixed - manual), "manual"
    return min(outstanding, plan.planned - fixed - estimated), "estimated"


def _allocate_once(
    plans: Sequence[Plan], segments: Sequence[Segment], starts: Mapping[str, date | None],
    first_in_line: frozenset[str], closed_first: frozenset[str] = frozenset(),
) -> tuple[list[Allocation], list[int]]:
    left_by_segment = [segment.received if segment.status == "ok" else 0 for segment in segments]
    allocations: list[Allocation] = []
    manual: dict[str, int] = {plan.id: 0 for plan in plans}
    estimated: dict[str, int] = {plan.id: 0 for plan in plans}

    for index in sorted(range(len(segments)), key=lambda item: segments[item].end):
        segment = segments[index]
        left = left_by_segment[index]
        if left <= 0:
            continue
        day = segment.end - timedelta(days=1)
        waiting: list[tuple[Plan, int, str]] = []
        limit: dict[str, int] = {}
        for plan in plans:
            start = starts[plan.id]
            if start is None or segment.start < start:
                continue
            cap, source = _capacity(plan, segment, manual[plan.id], estimated[plan.id])
            if plan.status != "confirmed":
                limit[plan.id] = max(0, plan.closed_received - manual[plan.id] - estimated[plan.id])
            if cap > 0:
                waiting.append((plan, cap, source))
        # 不止一条在等、货又不够分：分给谁都是推断。
        uncertain = len(waiting) > 1 and left < sum(cap for _plan, cap, _source in waiting)
        served: set[str] = set()

        def give(plan: Plan, cap: int, source: str, basis: str) -> int:
            nonlocal left
            served.add(plan.id)
            quantity = min(cap, left, limit.get(plan.id, left))
            if quantity <= 0:
                return 0
            left -= quantity
            (manual if source == "manual" else estimated)[plan.id] += quantity
            allocations.append(Allocation(
                plan.id, index, source, quantity,
                "manual" if source == "manual" else basis, uncertain and source != "manual",
            ))
            return quantity

        for plan, cap, source in waiting:
            if plan.id in closed_first or (source == "manual" and plan.id in first_in_line):
                give(plan, cap, source, "manual" if source == "manual" else "order")
        rest = [item for item in waiting if item[0].id not in served]
        matches = [item for item in rest if abs(left - item[1]) <= match_tolerance(item[1])]
        if left > 0 and len(matches) == 1:
            # 对得上的那条一件没拿（已结束、数量拿满）时，照常往下分。
            if give(*matches[0], "matched") and left <= match_tolerance(matches[0][1]):
                left_by_segment[index] = left
                continue
        for overdue in (False, True):
            for plan, cap, source in rest:
                if plan.id not in served and (day > plan.grace_until) == overdue:
                    give(plan, cap, source, "only" if len(waiting) == 1 else "overdue" if overdue else "order")
        left_by_segment[index] = left
    return allocations, left_by_segment


def allocate(
    plans: Iterable[Plan], segments: Sequence[Segment], usable: Sequence[Usable],
) -> tuple[list[Allocation], list[int]]:
    """每段依次：件数对得上的优先 → 没过门槛的按下单先后 → 过了门槛的按下单先后。

    人工数优先：按上面算完后还有人工数没对上到货的，让它们在各自日期以内的段里先拿，
    整个货品重算一次。返回分摊结果和每段剩下（未分配）的件数。
    """
    ordered = sorted(
        (plan for plan in plans if plan.status in {"confirmed", "completed", "cancelled"}),
        key=lambda item: (item.order_date, item.created_at, item.id),
    )
    starts = {plan.id: plan_start(usable, plan.order_date) for plan in ordered}
    allocations, left = _allocate_once(ordered, segments, starts, frozenset())
    matched: dict[str, int] = {}
    for item in allocations:
        if item.source == "manual":
            matched[item.plan_id] = matched.get(item.plan_id, 0) + item.quantity
    short = frozenset(
        plan.id for plan in ordered
        if plan.override is not None and matched.get(plan.id, 0) < int(plan.override.received or 0)
    )
    if short:
        allocations, left = _allocate_once(ordered, segments, starts, short)
    # 历史数据或分段变了，已结束的计划没拿够当时认到的件数：让它们在算过的段里先拿，再算一次。
    taken: dict[str, int] = {}
    for item in allocations:
        taken[item.plan_id] = taken.get(item.plan_id, 0) + item.quantity
    behind = frozenset(
        plan.id for plan in ordered
        if plan.status != "confirmed" and taken.get(plan.id, 0) < plan.closed_recognized
    )
    return _allocate_once(ordered, segments, starts, short, behind) if behind else (allocations, left)


def received_total(status: str, override: Override | None, estimated: int) -> int | None:
    """“已到”的唯一口径。返回 None 表示完成时没核算。"""
    if status == "completed":
        return override.received if override is not None and override.kind == "close" else None
    if override is not None:
        return int(override.received or 0) + estimated
    return estimated
