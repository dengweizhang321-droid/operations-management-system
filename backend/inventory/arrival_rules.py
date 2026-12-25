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
ROW_RATIO_PERCENT = 80  # 广东仓行数少于前一份可用快照的这个比例，视为可能残缺
MATCH_FROM = 20  # 未到数达到这个件数才允许“几乎相等”
MATCH_PERCENT = 2
REBOUND_DAYS = 7  # 这些天内有过对不上的减少、数量又接近时，增加的部分可能不是到货
REBOUND_PERCENT = 20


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
    rebound: bool = False  # 像是之前减掉的又回来了（盘点、借出归还），分出去的要标推算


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
    uncounted_until: date | None = None  # 没核算过就完成的：完成那天。在此之前到的货可能是它的


@dataclass(frozen=True)
class Allocation:
    plan_id: str
    segment_index: int
    source: str  # estimated / manual
    quantity: int
    basis: str = ""  # only / matched / order / overdue / manual
    uncertain: bool = False
    doubts: str = ""  # 为什么是推算：waiting,rebound,uncounted,crosses，逗号分隔


def exported_in_window(batch: Batch) -> bool:
    if batch.exported_at is None:
        return False
    local = batch.exported_at.astimezone(SHANGHAI)
    return local.date() == batch.snapshot_date and local.hour < EXPORT_HOUR_LIMIT


def usable_snapshots(batches: Iterable[Batch], guangdong_row_counts: Mapping[str, int]) -> list[Usable]:
    """batches 是每个快照日最新完成的那个批次。不可用的日期按缺天处理。

    行数比前一份可用快照少两成以上的先不用（多半是残缺文件）。但和最近一份按时导出的快照
    行数相差两成以内时，说明连续两份都是这个水平，按新水平接受，否则行数一降就永远不可用。
    """
    result: list[Usable] = []
    accepted = latest = 0  # 最近一份可用快照、最近一份按时导出快照的广东仓行数
    for batch in sorted(batches, key=lambda item: item.snapshot_date):
        rows = int(guangdong_row_counts.get(batch.id, 0))
        if not exported_in_window(batch) or rows <= 0:
            continue
        level_again = latest and min(rows, latest) * 100 >= max(rows, latest) * ROW_RATIO_PERCENT
        latest = rows
        if rows * 100 >= accepted * ROW_RATIO_PERCENT or level_again:
            accepted = rows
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
        received = 0 if waiting else max(0, raw)
        rebound = received > 0 and any(
            earlier.status == "ok" and earlier.raw < 0 and (second.day - earlier.end).days <= REBOUND_DAYS
            and abs(received + earlier.raw) <= max(2, -earlier.raw * REBOUND_PERCENT // 100)
            for earlier in segments
        )
        segments.append(Segment(
            first.day, second.day, first.batch_id, second.batch_id, opening, closing, outbound, raw,
            received, "waiting_sales" if waiting else "ok", rebound,
        ))
    return segments


def match_tolerance(outstanding: int) -> int:
    return 0 if outstanding < MATCH_FROM else max(1, outstanding * MATCH_PERCENT // 100)


def _still_open(plan: Plan, segment: Segment) -> bool:
    """已完成、已取消的计划只参与结束时算过的那些段（段初不晚于截止日）。"""
    return plan.status == "confirmed" or (
        plan.closed_through is not None and segment.start <= plan.closed_through)


def _capacity(plan: Plan, segment: Segment, manual: int, estimated: int) -> tuple[int, int]:
    """这条计划在这一段最多还能拿几件：（算进人工数的，算系统分的）。

    已完成、已取消的计划在结束时算过的那些段里照原样参与，这样别的计划分到的一件不变；
    之后认到的货不再给它。
    """
    if not _still_open(plan, segment):
        return 0, 0
    outstanding = plan.planned - manual - estimated
    override = plan.override
    if override is None:
        return 0, max(0, outstanding)
    fixed = int(override.received or 0)
    through = override.through_date or date.max
    if segment.start > through:
        return 0, max(0, min(outstanding, plan.planned - fixed - estimated))
    confirmed = max(0, min(outstanding, fixed - manual))
    if segment.end - timedelta(days=1) <= through:
        return confirmed, 0
    # 这一段跨过了人工数算到的那天：先补满人工数，剩下的仍是新到的货。
    return confirmed, max(0, min(outstanding - confirmed, plan.planned - fixed - estimated))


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
        waiting: list[tuple[Plan, int, int]] = []
        limit: dict[str, int] = {}
        for plan in plans:
            start = starts[plan.id]
            if start is None or segment.start < start:
                continue
            confirmed, extra = _capacity(plan, segment, manual[plan.id], estimated[plan.id])
            if plan.status != "confirmed":
                limit[plan.id] = max(0, plan.closed_received - manual[plan.id] - estimated[plan.id])
            if confirmed + extra > 0:
                waiting.append((plan, confirmed, extra))
        # 这一段分出去的货为什么不能当确定的。页面按原因写字，不能张冠李戴。
        reasons: list[str] = []
        if len(waiting) > 1 and left < sum(confirmed + extra for _plan, confirmed, extra in waiting):
            reasons.append("waiting")  # 不止一条在等、货又不够分
        if segment.rebound:
            reasons.append("rebound")  # 库存先减后增，可能根本不是到货
        if any(
            plan.uncounted_until is not None and segment.start <= plan.uncounted_until
            and (starts[plan.id] is None or segment.start >= starts[plan.id])
            for plan in plans
        ):
            reasons.append("uncounted")  # 货可能是没核算过就完成的那条的

        def give(plan: Plan, confirmed: int, extra: int, basis: str) -> int:
            nonlocal left
            quantity = min(confirmed + extra, left, limit.get(plan.id, left))
            if quantity <= 0:
                return 0
            left -= quantity
            if plan.id in limit:  # 已结束的计划在同一段里可能分两次拿
                limit[plan.id] -= quantity
            counted = min(quantity, confirmed)
            if counted:
                manual[plan.id] += counted
                allocations.append(Allocation(plan.id, index, "manual", counted, "manual", False))
            if quantity > counted:
                # 跨过人工日期的那一段里多出来的，分不清是哪天到的，标推算。
                crosses = plan.override is not None and segment.start <= (plan.override.through_date or date.max)
                estimated[plan.id] += quantity - counted
                doubts = reasons + ["crosses"] if crosses else reasons
                allocations.append(Allocation(
                    plan.id, index, "estimated", quantity - counted, basis, bool(doubts), ",".join(doubts)))
            return quantity

        rest: list[tuple[Plan, int, int]] = []
        for plan, confirmed, extra in waiting:
            if plan.id in closed_first:
                give(plan, confirmed, extra, "order")
            elif confirmed and plan.id in first_in_line:
                give(plan, confirmed, 0, "manual")
                if extra:
                    rest.append((plan, 0, extra))
            else:
                rest.append((plan, confirmed, extra))
        # “对得上”按订货数减已分到的数判断，不受人工数影响：否则把一条确认成 0，
        # 原来两条都对得上、按下单先后给的货会换给另一条。
        outstanding = {
            plan.id: plan.planned - manual[plan.id] - estimated[plan.id]
            for plan in plans
            if starts[plan.id] is not None and segment.start >= starts[plan.id] and _still_open(plan, segment)
        }
        close = [
            plan_id for plan_id, value in outstanding.items()
            if value > 0 and abs(left - value) <= match_tolerance(value)
        ]
        matches = [item for item in rest if close == [item[0].id]]
        served: set[str] = set()
        if left > 0 and len(matches) == 1:
            plan, confirmed, extra = matches[0]
            served.add(plan.id)
            # 对得上的那条一件没拿（已结束、数量拿满）时，照常往下分。
            if give(plan, confirmed, extra, "matched") and left <= match_tolerance(outstanding[plan.id]):
                left_by_segment[index] = left
                continue
        for overdue in (False, True):
            for plan, confirmed, extra in rest:
                if plan.id not in served and (day > plan.grace_until) == overdue:
                    served.add(plan.id)
                    give(plan, confirmed, extra,
                         "only" if len(waiting) == 1 else "overdue" if overdue else "order")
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
