"""到货核销的纯计算：选快照、算每段到货、按下单先后分给计划。不访问数据库。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta


# 快照日期 D 的库存表应在 D 日零点后导出（反映 D-1 日结束）。当天 6 点以后才导入的按缺天处理，
# 和相邻的天合并；次日及以后补导的导出时间未知，照常使用。
DAYTIME_FROM = timedelta(hours=6)
DAYTIME_UNTIL = timedelta(hours=24)
# 整份快照里该仓的行数突然少一半以上，视为导出不完整，避免下一份被算成整仓到货。
MIN_ROW_RATIO = 0.5


@dataclass(frozen=True)
class Snapshot:
    snapshot_date: date
    row_count: int
    imported_at: datetime | None  # 上海时间，不带时区


@dataclass(frozen=True)
class Segment:
    start_date: date
    end_date: date
    start_quantity: int
    end_quantity: int
    outbound_quantity: int
    quantity: int


@dataclass(frozen=True)
class Claim:
    """一条计划能从哪些段里拿货、最多拿多少。

    as_of_date 之前（含）的部分由人工或结单时定下的数代表：照样从段里扣掉 locked，但不记明细；
    之后的段最多再拿 open，并记明细。没有人工记录时 as_of_date 为空、open 为订货数。
    """

    plan_id: str
    order_date: date
    open: int
    locked: int = 0
    as_of_date: date | None = None


@dataclass(frozen=True)
class Allocation:
    plan_id: str
    segment_index: int
    quantity: int


def is_daytime(snapshot: Snapshot) -> bool:
    if snapshot.imported_at is None:
        return False
    offset = snapshot.imported_at - datetime.combine(snapshot.snapshot_date, datetime.min.time())
    return DAYTIME_FROM <= offset < DAYTIME_UNTIL


def usable_dates(snapshots: list[Snapshot]) -> list[date]:
    usable: list[date] = []
    previous_rows = 0
    for snapshot in sorted(snapshots, key=lambda item: item.snapshot_date):
        if snapshot.row_count <= 0 or is_daytime(snapshot):
            continue
        if previous_rows and snapshot.row_count < previous_rows * MIN_ROW_RATIO:
            continue
        previous_rows = snapshot.row_count
        usable.append(snapshot.snapshot_date)
    return usable


def dates_from_baseline(dates: list[date], order_date: date) -> list[date]:
    """从下单日当天或之前最近的一份快照开始；下单早于全部快照时从最早一份开始。"""
    start = 0
    for index, value in enumerate(dates):
        if value > order_date:
            break
        start = index
    return dates[start:]


def build_segments(
    dates: list[date], quantities: dict[date, int], outbound: dict[date, int]
) -> list[Segment]:
    """相邻两份可用快照为一段。到货 = max(0, 段末 - 段初 + 段内每天发货正数量之和)。

    缺快照的天自然并进下一段；快照里没有这个货品按 0。
    """
    segments: list[Segment] = []
    for start, end in zip(dates, dates[1:]):
        shipped = 0
        day = start
        while day < end:
            shipped += outbound.get(day, 0)
            day += timedelta(days=1)
        before, after = quantities.get(start, 0), quantities.get(end, 0)
        segments.append(Segment(start, end, before, after, shipped, max(0, after - before + shipped)))
    return segments


def allocate(
    segments: list[tuple[date, int]], claims: list[Claim]
) -> tuple[list[Allocation], list[int]]:
    """先到的货先给最早下单的计划，每条不超过自己的上限；返回明细和每段未分配数量。

    segments 为按段末日期升序的 (段末日期, 到货数)。下单当天及以后的到货才算给该计划，
    即段末日期必须晚于下单日期。claims 需已按下单先后排好。
    """
    locked = {claim.plan_id: claim.locked for claim in claims}
    remaining = {claim.plan_id: claim.open for claim in claims}
    allocations: list[Allocation] = []
    unallocated: list[int] = []
    for index, (end_date, quantity) in enumerate(segments):
        left = quantity
        for claim in claims:
            if left <= 0:
                break
            if end_date <= claim.order_date:
                continue
            covered = claim.as_of_date is not None and end_date <= claim.as_of_date
            pool = locked if covered else remaining
            taken = min(left, max(0, pool[claim.plan_id]))
            if taken <= 0:
                continue
            pool[claim.plan_id] -= taken
            left -= taken
            if not covered:
                allocations.append(Allocation(claim.plan_id, index, taken))
        unallocated.append(left)
    return allocations, unallocated


def suggestion(
    *, planned: int, received: int, order_date: date | None, warehouse: str, history_start: date | None
) -> tuple[str, str]:
    """清理清单的建议与理由。只建议，不改任何状态。"""
    if warehouse != "广东仓":
        return "insufficient", "只按广东仓库存核销，其他入库库房没有依据"
    if order_date is None:
        return "insufficient", "没有下单日期，无法判断哪些到货算给它"
    if history_start is None:
        return "insufficient", "还没有可用的库存快照记录"
    if received >= planned:
        return "complete", f"下单以来认到 {received} 件，已够订货数"
    if order_date < history_start:
        return (
            "insufficient",
            f"库存记录从 {history_start.isoformat()} 开始，晚于下单日，之前的到货看不到；之后认到 {received} 件",
        )
    if received > 0:
        return "partial", f"下单以来认到 {received} 件，还差 {planned - received} 件"
    return "waiting", "下单以来没有认到到货"
