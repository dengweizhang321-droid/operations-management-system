"""到货核销的纯计算：哪些快照可用、每段认到多少、怎么分给计划。不碰数据库。

段记作 [S, E)：S 是段初快照日，E 是段末快照日，覆盖 S 日到 E−1 日的发货和到货。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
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
PENDING_STOCKIN_WAIT_DAYS = 3  # 填了到货数但还没入库时，最多继续算在途几天
UNSEEN_REMINDER_DAYS = 7       # 到货日之后几天内提醒“可能没入库”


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


@dataclass(frozen=True, order=True)
class Entry:
    """某一段里已经定给某条计划的件数。"""
    plan_id: str
    source: str
    quantity: int
    basis: str = ""
    doubts: str = ""


@dataclass(frozen=True)
class Block:
    start: date
    end: date
    received: int  # 定下来时这一段认到多少；之后变了就说明历史数据改过
    entries: tuple[Entry, ...]


@dataclass(frozen=True)
class Ledger:
    """改到货数、完成、取消时定下来的分摊。以后重算照原样用，只分之后新认到的货。

    held 里的计划不再从这些段里多拿。存下来的分摊是封口的（sealed），一件也不多拿；
    改数当场重分时不封口，别的改过数的计划还能用让出来的货对上自己的人工数。
    段的起止和认到数有一项对不上（补导快照、重导销售），就只把原来的分法当优先级，其余按规则分。
    """
    blocks: tuple[Block, ...] = ()
    held: frozenset[str] = frozenset()
    shut: tuple[str, date] | None = None  # 这条计划在这一天及以前结束的段里不再拿新的
    sealed: bool = False


NO_LEDGER = Ledger()


def freeze(
    segments: Sequence[Segment], entries: Mapping[date, Sequence[Entry]], held: Iterable[str],
    shut: tuple[str, date] | None = None, sealed: bool = True,
) -> Ledger:
    """entries 按段末快照日。认到 0 件的段不用记。"""
    return Ledger(tuple(
        Block(item.start, item.end, item.received, tuple(sorted(entries.get(item.end, ()))))
        for item in segments if item.status == "ok" and item.received > 0
    ), frozenset(held), shut, sealed)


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
        rebound = looks_returned(segments, second.day, received)
        segments.append(Segment(
            first.day, second.day, first.batch_id, second.batch_id, opening, closing, outbound, raw,
            received, "waiting_sales" if waiting else "ok", rebound,
        ))
    return segments


def looks_returned(earlier_segments: Sequence[Segment], end: date, received: int) -> bool:
    """前几天有过对不上的减少、数量又接近。"""
    return received > 0 and any(
        earlier.status == "ok" and earlier.raw < 0 and (end - earlier.end).days <= REBOUND_DAYS
        and abs(received + earlier.raw) <= max(2, -earlier.raw * REBOUND_PERCENT // 100)
        for earlier in earlier_segments
    )


def match_tolerance(outstanding: int) -> int:
    return 0 if outstanding < MATCH_FROM else max(1, outstanding * MATCH_PERCENT // 100)


def _wait_until(override: Override | None) -> date | None:
    if override is None or override.through_date is None:
        return None
    return override.through_date + timedelta(days=PENDING_STOCKIN_WAIT_DAYS)


def _in_pending_window(plan: Plan, segment: Segment) -> bool:
    """已完成、已取消的计划，如果填过到货数且没过 T+3 等待期，晚入库的货只抵它的人工数，不给别人。"""
    wait_until = _wait_until(plan.override)
    return (
        plan.status != "confirmed"
        and wait_until is not None
        and segment.start <= wait_until
    )


def _manual_basis(plan: Plan, segment: Segment) -> str:
    if (
        plan.override is not None
        and plan.override.through_date is not None
        and segment.start > plan.override.through_date
    ):
        return "manual_offset"
    return "manual"


def _still_open(plan: Plan, segment: Segment) -> bool:
    """已完成、已取消的计划只参与结束时算过的那些段（段初不晚于截止日）。"""
    return plan.status == "confirmed" or (
        plan.closed_through is not None and segment.start <= plan.closed_through)


def _capacity(plan: Plan, segment: Segment, manual: int, estimated: int) -> tuple[int, int]:
    """这条计划在这一段最多还能拿几件：（算进人工数的，算系统分的）。

    人工填数后 T 到 T+3 以内的段先补满人工数，多出来的才算新到的（跨段或晚入库都不会加两遍）。
    已完成、已取消的计划在结束时算过的那些段里照原样参与；超过截止日但仍在 T+3 等待期内的，
    只抵人工数、不再拿系统分的新到货。
    """
    if not _still_open(plan, segment):
        if not _in_pending_window(plan, segment):
            return 0, 0
        fixed = int(plan.override.received or 0) if plan.override is not None else 0
        room = min(plan.planned, plan.closed_received) - manual - estimated
        return max(0, min(room, fixed - manual)), 0
    outstanding = plan.planned - manual - estimated
    override = plan.override
    if override is None:
        return 0, max(0, outstanding)
    fixed = int(override.received or 0)
    through = override.through_date or date.max
    wait_until = _wait_until(override) or date.max
    if segment.start > wait_until:
        return 0, max(0, min(outstanding, plan.planned - fixed - estimated))
    confirmed = max(0, min(outstanding, fixed - manual))
    if segment.end - timedelta(days=1) <= through:
        return confirmed, 0
    # 这一段跨过了人工数算到的那天，或在等待期 T+1..T+3 内：先补满人工数，剩下的仍是新到的货。
    return confirmed, max(0, min(outstanding - confirmed, plan.planned - fixed - estimated))


def _allocate_once(
    plans: Sequence[Plan], segments: Sequence[Segment], starts: Mapping[str, date | None],
    first_in_line: frozenset[str], closed_first: frozenset[str] = frozenset(), ledger: Ledger = NO_LEDGER,
) -> tuple[list[Allocation], list[int]]:
    left_by_segment = [segment.received if segment.status == "ok" else 0 for segment in segments]
    allocations: list[Allocation] = []
    manual: dict[str, int] = {plan.id: 0 for plan in plans}
    estimated: dict[str, int] = {plan.id: 0 for plan in plans}
    by_id = {plan.id: plan for plan in plans}
    claims = [[entry.quantity for entry in block.entries] for block in ledger.blocks]

    order = sorted(range(len(segments)), key=lambda item: segments[item].end)

    def started(plan: Plan, segment: Segment) -> bool:
        return starts[plan.id] is not None and segment.start >= starts[plan.id]

    # 已经定下的先全部原样放回去，再按规则分剩下的。不然前面新冒出来的货会被已经拿够的计划先拿走。
    exact_segments: set[int] = set()
    changed_segments: list[int] = []  # 定过分摊、后来起止或认到数变了的段
    for index in order:
        segment = segments[index]
        covering = [
            number for number, block in enumerate(ledger.blocks)
            if block.start < segment.end and segment.start < block.end
        ]
        exact = len(covering) == 1 and (
            ledger.blocks[covering[0]].start, ledger.blocks[covering[0]].end, ledger.blocks[covering[0]].received,
        ) == (segment.start, segment.end, segment.received)
        if exact:
            exact_segments.add(index)
        elif covering:
            changed_segments.append(index)
        left = left_by_segment[index]
        # 认到的件数变少、不够照原样放时：先给已结束的，再给人工数，最后才是系统分的。不能看计划编号的先后。
        claimed = sorted(
            (
                (number, position, entry, by_id[entry.plan_id])
                for number in covering for position, entry in enumerate(ledger.blocks[number].entries)
                if entry.plan_id in by_id
            ),
            key=lambda item: (
                item[3].status == "confirmed", item[2].source != "manual",
                item[3].order_date, item[3].created_at, item[0], item[1]),
        )
        for number, position, entry, plan in claimed:
            if not started(plan, segment):
                continue
            room = plan.planned - manual[plan.id] - estimated[plan.id]
            if plan.status != "confirmed":
                room = min(room, plan.closed_received - manual[plan.id] - estimated[plan.id])
            quantity = min(claims[number][position], left, room)
            # 记成人工的货一直跟着原来那段走，不看日期：段变了就按日期重判的话，人工数上面会再加一次同一批货。
            if exact or (entry.source == "manual" and plan.override is not None):
                counted = 0
                if entry.source == "manual" and plan.override is not None:
                    counted = quantity = min(quantity, int(plan.override.received or 0) - manual[plan.id])
            else:
                confirmed, extra = _capacity(plan, segment, manual[plan.id], estimated[plan.id])
                quantity = min(quantity, confirmed + extra)
                counted = min(quantity, confirmed)
            if quantity <= 0:
                continue
            claims[number][position] -= quantity
            left -= quantity
            if counted:
                manual[plan.id] += counted
                basis = entry.basis if entry.source == "manual" and entry.basis else _manual_basis(plan, segment)
                allocations.append(Allocation(plan.id, index, "manual", counted, basis, False))
            if quantity > counted:
                estimated[plan.id] += quantity - counted
                doubts = entry.doubts if entry.source == "estimated" else ""
                basis = entry.basis if entry.source == "estimated" else "order"
                allocations.append(Allocation(
                    plan.id, index, "estimated", quantity - counted, basis, bool(doubts), doubts))
        left_by_segment[index] = left

    # 原段放不下的人工数（重导后货挪到了旁边的段），先从同样变过的段里补回来，挪过去的货不能当新到的再加一次。
    lost: dict[str, int] = {}
    for number, block in enumerate(ledger.blocks):
        for position, entry in enumerate(block.entries):
            if entry.source == "manual" and entry.plan_id in by_id:
                lost[entry.plan_id] = lost.get(entry.plan_id, 0) + claims[number][position]
    short_of = sorted(
        (by_id[plan_id] for plan_id, quantity in lost.items() if quantity > 0 and by_id[plan_id].override is not None),
        key=lambda plan: (plan.status == "confirmed", plan.order_date, plan.created_at, plan.id))
    for plan in short_of:
        for index in changed_segments:
            if not started(plan, segments[index]) or (
                not _still_open(plan, segments[index]) and not _in_pending_window(plan, segments[index])
            ):
                continue
            quantity = min(
                lost[plan.id], left_by_segment[index], int(plan.override.received or 0) - manual[plan.id],
                plan.planned - manual[plan.id] - estimated[plan.id])
            if plan.status != "confirmed":
                quantity = min(quantity, plan.closed_received - manual[plan.id] - estimated[plan.id])
            if quantity <= 0:
                continue
            lost[plan.id] -= quantity
            left_by_segment[index] -= quantity
            manual[plan.id] += quantity
            allocations.append(Allocation(plan.id, index, "manual", quantity, _manual_basis(plan, segments[index]), False))

    for index in order:
        segment = segments[index]
        left = left_by_segment[index]
        if left <= 0:
            continue
        day = segment.end - timedelta(days=1)
        exact = index in exact_segments

        def shut_out(plan: Plan) -> bool:
            return ledger.shut is not None and plan.id == ledger.shut[0] and day <= ledger.shut[1]

        waiting: list[tuple[Plan, int, int]] = []
        limit: dict[str, int] = {}
        for plan in plans:
            if not started(plan, segment) or shut_out(plan):
                continue
            confirmed, extra = _capacity(plan, segment, manual[plan.id], estimated[plan.id])
            if exact and plan.id in ledger.held:
                if ledger.sealed or plan.status != "confirmed":
                    continue
                extra = 0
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
                allocations.append(Allocation(plan.id, index, "manual", counted, _manual_basis(plan, segment), False))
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
                give(plan, confirmed, 0, _manual_basis(plan, segment))
                if extra:
                    rest.append((plan, 0, extra))
            else:
                rest.append((plan, confirmed, extra))
        # “对得上”按订货数减已分到的数判断，不受人工数影响：否则把一条确认成 0，
        # 原来两条都对得上、按下单先后给的货会换给另一条。
        outstanding = {
            plan.id: plan.planned - manual[plan.id] - estimated[plan.id]
            for plan in plans
            if started(plan, segment) and _still_open(plan, segment) and not shut_out(plan)
            and not (exact and plan.id in ledger.held)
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
    plans: Iterable[Plan], segments: Sequence[Segment], usable: Sequence[Usable], ledger: Ledger = NO_LEDGER,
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
    allocations, left = _allocate_once(ordered, segments, starts, frozenset(), ledger=ledger)
    matched: dict[str, int] = {}
    for item in allocations:
        if item.source == "manual":
            matched[item.plan_id] = matched.get(item.plan_id, 0) + item.quantity
    short = frozenset(
        plan.id for plan in ordered
        if plan.override is not None and matched.get(plan.id, 0) < int(plan.override.received or 0)
    )
    if short:
        allocations, left = _allocate_once(ordered, segments, starts, short, ledger=ledger)
    # 历史数据或分段变了，已结束的计划没拿够当时认到的件数：让它们在算过的段里先拿，再算一次。
    taken: dict[str, int] = {}
    for item in allocations:
        taken[item.plan_id] = taken.get(item.plan_id, 0) + item.quantity
    behind = frozenset(
        plan.id for plan in ordered
        if plan.status != "confirmed" and taken.get(plan.id, 0) < plan.closed_recognized
    )
    if behind:
        allocations, left = _allocate_once(ordered, segments, starts, short, behind, ledger)
    return _merged(allocations), left


def _merged(allocations: list[Allocation]) -> list[Allocation]:
    """同一条计划在同一段里同一来源只能有一行。"""
    result: dict[tuple[str, int, str], Allocation] = {}
    for item in allocations:
        key = (item.plan_id, item.segment_index, item.source)
        first = result.get(key)
        if first is not None:
            doubts = ",".join(dict.fromkeys(filter(None, [*first.doubts.split(","), *item.doubts.split(",")])))
            item = replace(first, quantity=first.quantity + item.quantity, uncertain=bool(doubts), doubts=doubts)
        result[key] = item
    return list(result.values())


def by_segment_end(allocations: Sequence[Allocation], segments: Sequence[Segment]) -> dict[date, list[Entry]]:
    result: dict[date, list[Entry]] = {}
    for item in allocations:
        result.setdefault(segments[item.segment_index].end, []).append(
            Entry(item.plan_id, item.source, item.quantity, item.basis, item.doubts))
    return result


def confirm_same(entries: Mapping[date, Sequence[Entry]], plan_id: str) -> dict[date, list[Entry]]:
    """按系统数确认：这条计划现有的件数改记成人工数，别人的一件不动。"""
    result: dict[date, list[Entry]] = {}
    for end, items in entries.items():
        mine = sum(item.quantity for item in items if item.plan_id == plan_id)
        result[end] = [item for item in items if item.plan_id != plan_id]
        if mine:
            result[end].append(Entry(plan_id, "manual", mine, "manual"))
    return result


def confirm_earlier(
    plans: Sequence[Plan], segments: Sequence[Segment], usable: Sequence[Usable],
    entries: Mapping[date, Sequence[Entry]], plan_id: str,
) -> dict[date, list[Entry]]:
    """件数没变、只把日期往前改：已经算给它的货仍是这些货，记成人工数；
    新日期之后还没人要的货再往上加。别的计划一件不动。plans 里这条计划已经带着新的人工数。"""
    same = confirm_same(entries, plan_id)
    ledger = freeze(segments, same, (item.id for item in plans if item.id != plan_id))
    result = by_segment_end(allocate(plans, segments, usable, ledger)[0], segments)
    inside = {item.end for item in segments}
    result.update({end: list(items) for end, items in same.items() if end not in inside})
    return result


def restate(
    plans: Sequence[Plan], segments: Sequence[Segment], usable: Sequence[Usable],
    entries: Mapping[date, Sequence[Entry]], plan_id: str, previous: Override | None,
) -> dict[date, list[Entry]]:
    """改成另一个数，或恢复自动。plans 里这条计划已经带着新的人工数。

    已结束的和别的改过数的计划原样不动。
    改成另一个数：没改过数的计划只让出或收回这次的差额，别的不动。
    新的数往后挪了日期时，原来那天以前的只认上一次定的，多出来的只能从之后认到的货里找。
    恢复自动：没改过数的计划和这条一起重新算。
    """
    plan = next(item for item in plans if item.id == plan_id)
    fixed = frozenset(
        item.id for item in plans
        if item.id != plan_id and (item.status != "confirmed" or item.override is not None))
    shut = None
    if plan.override is None:
        keep = {end: [item for item in items if item.plan_id in fixed] for end, items in entries.items()}
    else:
        keep, shut = _keep_for_new_number(plans, plan, segments, usable, entries, previous, fixed)
    ledger = freeze(segments, keep, fixed, shut, sealed=False)
    result = by_segment_end(allocate(plans, segments, usable, ledger)[0], segments)
    if plan.override is not None:
        _only_what_was_freed(result, entries, plans, plan, previous, fixed)
    # 不在这次计算范围里的更早的段照原样留着。
    inside = {item.end for item in segments}
    result.update({end: list(items) for end, items in entries.items() if end not in inside})
    return result


def _only_what_was_freed(
    result: dict[date, list[Entry]], before: Mapping[date, Sequence[Entry]], plans: Sequence[Plan],
    plan: Plan, previous: Override | None, fixed: frozenset[str],
) -> None:
    """别人最多拿到这次实际空出来的件数。原来就没分出去的零头（件数对得上时剩下的）不能顺手分掉。"""
    def total(entries: Mapping[date, Sequence[Entry]], manual: int) -> int:
        return min(plan.planned, manual + sum(
            item.quantity for items in entries.values() for item in items
            if item.plan_id == plan.id and item.source == "estimated"))

    budget = max(0, total(before, int(previous.received or 0) if previous is not None else 0)
                 - total(result, int(plan.override.received or 0)))
    order = [item.id for item in sorted(plans, key=lambda item: (item.order_date, item.created_at, item.id))
             if item.id != plan.id and item.id not in fixed]
    for end, items in result.items():
        old = before.get(end, ())
        allowed = max(0, sum(item.quantity for item in old if item.plan_id == plan.id)
                      - sum(item.quantity for item in items if item.plan_id == plan.id))
        for plan_id in order:
            had = sum(item.quantity for item in old if item.plan_id == plan_id)
            gain = sum(item.quantity for item in items if item.plan_id == plan_id) - had
            if gain <= 0:
                continue
            granted = min(gain, allowed, budget)
            allowed -= granted
            budget -= granted
            excess = gain - granted
            for position in range(len(items) - 1, -1, -1):
                entry = items[position]
                if excess > 0 and entry.plan_id == plan_id:
                    taken = min(entry.quantity, excess)
                    excess -= taken
                    items[position] = replace(entry, quantity=entry.quantity - taken)
        result[end] = [item for item in items if item.quantity > 0]


def _keep_for_new_number(
    plans: Sequence[Plan], plan: Plan, segments: Sequence[Segment], usable: Sequence[Usable],
    entries: Mapping[date, Sequence[Entry]], previous: Override | None, fixed: frozenset[str],
) -> tuple[dict[date, list[Entry]], tuple[str, date] | None]:
    """改成另一个数时哪些分摊原样留下。空出来的和不够的部分交给分摊规则。

    原来记成人工的货不管日期往哪边改都留着（最多留到新填的数）。数改小了，让出来的货不能再回到这条：
    它们晚于新日期时，会被当成“之后新到的”加回去。
    """
    number, through = int(plan.override.received or 0), plan.override.through_date or date.max
    keep = {end: [item for item in items if item.plan_id != plan.id] for end, items in entries.items()}
    starts = {item.end: item.start for item in segments}
    shut = None
    if previous is not None and previous.through_date is not None and through > previous.through_date:
        shut = (plan.id, previous.through_date)
    room, after, current = number, 0, int(previous.received or 0) if previous is not None else 0
    released: date | None = None
    for end in sorted(entries):
        for item in entries[end]:
            if item.plan_id != plan.id:
                continue
            if item.source == "estimated":
                current += item.quantity
            # 人工日期之后系统分给它的，不算在这次填的数里，照旧（合计不超过订货数）。
            if item.source == "estimated" and end in starts and starts[end] > through:
                quantity = min(item.quantity, plan.planned - number - after)
                if quantity > 0:
                    keep[end].append(replace(item, quantity=quantity))
                    after += quantity
            elif item.source == "manual":
                kept = min(item.quantity, room)
                if kept > 0:
                    keep[end].append(replace(item, quantity=kept))
                    room -= kept
                if kept < item.quantity:
                    released = end - timedelta(days=1)
    if released is not None and released > (shut[1] if shut is not None else date.min):
        shut = (plan.id, released)

    first = plan_start(usable, plan.order_date)
    reachable = [
        item for item in segments
        if item.status == "ok" and first is not None and first <= item.start <= through
        and (shut is None or item.end - timedelta(days=1) > shut[1])
    ]
    free = sum(max(0, item.received - sum(entry.quantity for entry in keep.get(item.end, ()))) for item in reachable)
    # 空着的不够时才从别人那里拿，最多拿这条自己多出来的件数。
    short = min(room - free, number + after - min(current, plan.planned))
    takers = sorted(
        (item for item in plans if item.id != plan.id and item.id not in fixed),
        key=lambda item: (item.order_date, item.created_at, item.id), reverse=True,
    )
    for other in takers:
        for segment in reversed(reachable):
            items = keep.get(segment.end, [])
            for position in range(len(items)):
                entry = items[position]
                if short <= 0 or entry.plan_id != other.id:
                    continue
                taken = min(entry.quantity, short)
                short -= taken
                items[position] = replace(entry, quantity=entry.quantity - taken)
            keep[segment.end] = [entry for entry in items if entry.quantity > 0]
    return keep, shut


def received_total(status: str, override: Override | None, estimated: int) -> int | None:
    """“已到”的唯一口径。返回 None 表示完成时没核算。"""
    if status == "completed":
        return override.received if override is not None and override.kind == "close" else None
    if override is not None:
        return int(override.received or 0) + estimated
    return estimated
