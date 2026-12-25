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
    kind: str  # set / close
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


@dataclass(frozen=True)
class Allocation:
    plan_id: str
    segment_index: int
    source: str  # estimated / manual
    quantity: int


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


def allocate(
    plans: Iterable[Plan], segments: Sequence[Segment], usable: Sequence[Usable],
) -> tuple[list[Allocation], list[int]]:
    """按下单先后分摊，人工记录也按这个顺序占货。返回分摊结果和每段剩下的件数。"""
    left = [segment.received if segment.status == "ok" else 0 for segment in segments]
    allocations: list[Allocation] = []

    def take(plan_id: str, need: int, source: str, indexes: Iterable[int]) -> None:
        for index in indexes:
            if need <= 0:
                return
            quantity = min(need, left[index])
            if quantity > 0:
                left[index] -= quantity
                need -= quantity
                allocations.append(Allocation(plan_id, index, source, quantity))

    ordered = sorted(range(len(segments)), key=lambda index: segments[index].end)
    for plan in sorted(plans, key=lambda item: (item.order_date, item.created_at, item.id)):
        if plan.status not in {"confirmed", "completed"}:
            continue
        start = plan_start(usable, plan.order_date)
        if start is None:
            continue
        available = [index for index in ordered
                     if segments[index].status == "ok" and segments[index].start >= start]
        override = plan.override
        if override is not None:
            fixed = int(override.received or 0)
            through = override.through_date or date.max
            take(plan.id, fixed, "manual", [i for i in available if segments[i].start <= through])
            if plan.status == "confirmed":
                take(plan.id, plan.planned - fixed, "estimated",
                     [i for i in available if segments[i].start > through])
        elif plan.status == "confirmed":
            take(plan.id, plan.planned, "estimated", available)
    return allocations, left


def received_total(status: str, override: Override | None, estimated: int) -> int | None:
    """“已到”的唯一口径。返回 None 表示结单时没核算。"""
    if status == "completed":
        return override.received if override is not None and override.kind == "close" else None
    if override is not None:
        return int(override.received or 0) + estimated
    return estimated
