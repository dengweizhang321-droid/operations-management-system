"""已确认的备货计划现在还算多少在途。只读，不改任何记录。

广东仓扣“订货数 − 已到”，今天过了门槛日就不再扣；别的仓认不出到货，
扣到下单后一个补货周期和预计到货日里较晚的那天。
草稿按订货数扣，不在这里算。

从在途里减掉的到货，必须是当前可用库存里已经含有的。零点快照是前一天收盘，所以
人工数算到的日期不早于快照日时，多出系统分摊认到的那部分仍按在途扣，下一份库存
进来再减；这种计划当天点了完成或取消，这部分同样扣到下一份库存进来。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from django.db.models import Sum

from . import arrival_rules as rules, arrivals, plan_evidence
from .models import (
    InventoryArrivalSegment,
    InventoryArrivalState,
    InventoryStockLine,
    PlanArrivalAllocation,
    PlanArrivalOverride,
    ReplenishmentPlanItem,
)
from .selfop_restock_gates import DEFAULT_REPLENISHMENT_CYCLE_DAYS


OPEN_PLAN_WINDOW_DAYS = DEFAULT_REPLENISHMENT_CYCLE_DAYS


@dataclass(frozen=True)
class PlanSupply:
    plan_id: str
    warehouse: str
    product_code: str
    planned: int
    deducted: int       # 现在还算在途的件数
    overdue: int        # 超期未到、不再算在途的件数
    received: int | None  # 认到的到货；None 表示没算过、算失败或这个仓认不出
    estimated: bool     # 到货数里有推算的部分
    pending: int = 0    # 已经到了、当前可用库存里还没有的件数，含在 deducted 里


def stock_day() -> date | None:
    """当前可用库存是哪天的快照。"""
    from .query import _latest_batch  # query 反过来要用本模块
    latest = _latest_batch("stock")
    return latest.snapshot_date if latest else None


def _allocated(plan_ids: list[str]) -> dict[str, int]:
    """系统分摊里认到这条计划上的件数。分摊只来自已经导入的库存。"""
    rows = PlanArrivalAllocation.objects.filter(plan_id__in=plan_ids).order_by().values("plan_id")
    return {row["plan_id"]: int(row["total"]) for row in rows.annotate(total=Sum("quantity"))}


def grace_dates(plans: list[ReplenishmentPlanItem]) -> dict[str, date]:
    """每条计划的门槛日。记下来的优先；还没记的按同一规则现算，不落库。"""
    found = {key: item.grace_until for key, item in plan_evidence.baselines([plan.id for plan in plans]).items()}
    missing = [plan for plan in plans if plan.id not in found]
    if missing:
        products, suppliers = plan_evidence._cycle_rows(missing)
        for plan in missing:
            found[plan.id] = plan_evidence.build_baseline(plan, products, suppliers, ({}, {})).grace_until
    return found


def confirmed_supply(plans: list[ReplenishmentPlanItem], as_of: date) -> list[PlanSupply]:
    """这些已确认计划各算多少在途。as_of 只用于认不出到货的仓；广东仓按今天比门槛日。"""
    tracked = [plan for plan in plans if arrivals.is_tracked(plan.warehouse)]
    values = arrivals.describe(tracked) if tracked else {}
    maybe = arrivals._maybe_more(tracked, values) if tracked else {}
    grace = grace_dates(tracked)
    day = stock_day() if tracked else None
    allocated = _allocated([plan.id for plan in tracked]) if tracked else {}
    today = arrivals.shanghai_today()
    result = []
    for plan in plans:
        planned = max(0, int(plan.planned_quantity))
        received, estimated, pending = None, False, 0
        if plan.id in values:
            value = values[plan.id]
            received = value["receivedQuantity"]
            estimated = bool(arrivals._with_maybe(value["doubts"], maybe.get(plan.id, 0)))
            open_quantity = planned if received is None else max(0, planned - received)
            expired = today > grace[plan.id]
            through = (value["override"] or {}).get("throughDate")
            wait_days = timedelta(days=rules.PENDING_STOCKIN_WAIT_DAYS)
            if day and received is not None and through and date.fromisoformat(through) + wait_days >= day:
                pending = max(0, received - allocated.get(plan.id, 0))
        else:
            open_quantity = planned
            window_end = arrivals.effective_order_date(plan) + timedelta(days=OPEN_PLAN_WINDOW_DAYS)
            if plan.expected_arrival_date and plan.expected_arrival_date > window_end:
                window_end = plan.expected_arrival_date
            expired = as_of > window_end
        result.append(PlanSupply(
            plan.id, plan.warehouse, plan.product_code, planned,
            (0 if expired else open_quantity) + pending, open_quantity if expired else 0,
            received, estimated, pending,
        ))
    return result


def closed_supply(product_codes: list[str] | None = None) -> list[PlanSupply]:
    """已完成、已取消的计划里，结束前填的、库存还没对上的到货（最多等 3 天）。原记录不改。"""
    day = stock_day()
    if day is None:
        return []
    cutoff = day - timedelta(days=rules.PENDING_STOCKIN_WAIT_DAYS)
    records = {row["plan_id"]: row for row in PlanArrivalOverride.objects.filter(
        active=True, kind="close", manual_through_date__gte=cutoff,
    ).values("plan_id", "received_quantity", "recognized_quantity")}
    plans = ReplenishmentPlanItem.objects.filter(id__in=list(records), status__in=["completed", "cancelled"])
    if product_codes is not None:
        plans = plans.filter(product_code__in=product_codes)
    plan_list = list(plans)
    allocated = _allocated([plan.id for plan in plan_list]) if plan_list else {}
    result = []
    for plan in plan_list:
        record = records[plan.id]
        received = int(record["received_quantity"] or 0)
        pending = received - allocated.get(plan.id, 0)
        if pending > 0:
            result.append(PlanSupply(
                plan.id, plan.warehouse, plan.product_code, int(plan.planned_quantity),
                pending, 0, received, False, pending))
    return result


def _unseen_part_phrases(items: list[tuple[date, int, int]]) -> tuple[str, str, int, int]:
    """返回 (prefix, group_brief, unseen_qty, manual_qty)。"""
    dates = sorted({through for through, _manual, _rem in items})
    date_text = "、".join(day.strftime("%m-%d") for day in dates)
    qty = sum(rem for _through, _manual, rem in items)
    manual = sum(man for _through, man, _rem in items)
    if qty < manual:
        return f"{date_text} 填的到货里，有 {qty} 件", f"{date_text} 填的到货里有 {qty} 件", qty, manual
    if len(items) > 1:
        return f"{date_text} 共填了到货 {qty} 件，", f"{date_text} 共填了 {qty} 件", qty, manual
    return f"{date_text} 填了到货 {qty} 件，", f"{date_text} 填了 {qty} 件", qty, manual


def _format_unseen(
    overdue_items: list[tuple[date, int, int]],
    waiting_items: list[tuple[date, int, int]],
    available: int | None,
) -> dict[str, object]:
    """后端统一拼好小字、有建议数全文、无建议数全文和 9 点消息行；超期与等待并存时分述，不混为一谈。"""
    all_items = [*overdue_items, *waiting_items]
    dates = sorted({through for through, _manual, _rem in all_items})
    unseen_qty = sum(rem for _through, _manual, rem in all_items)
    manual_qty = sum(man for _through, man, _rem in all_items)
    partial = unseen_qty < manual_qty
    avail_text = "待核算" if available is None else str(available)
    overdue_tail = f"过了 {rules.PENDING_STOCKIN_WAIT_DAYS} 天库存仍没加上，已不算在途"

    if overdue_items and waiting_items:
        ov_prefix, ov_brief, ov_qty, _ = _unseen_part_phrases(overdue_items)
        wt_prefix, wt_brief, wt_qty, _ = _unseen_part_phrases(waiting_items)
        short_note = f"{ov_qty} 件可能没入库，{wt_qty} 件等入库"
        body = f"{ov_prefix}{overdue_tail}；{wt_prefix}还没入库，仍算在途"
        full_note = f"{body}。建议可能偏多，下单前先核对"
        plain_note = f"{body}。先核对再补货"
        group_note = f"{ov_brief}已不算在途，{wt_brief}还没入库，可用还是 {avail_text}，先核对再补货"
        status = "overdue"
    elif waiting_items:
        prefix, brief, _qty, _ = _unseen_part_phrases(waiting_items)
        short_note = f"{unseen_qty} 件等入库"
        full_note = f"{prefix}还没入库，仍算在途"
        plain_note = full_note
        group_note = f"{brief}，可用还是 {avail_text}，还没入库，仍算在途"
        status = "waiting"
    else:
        prefix, brief, _qty, _ = _unseen_part_phrases(overdue_items)
        short_note = f"{unseen_qty} 件可能没入库"
        full_note = f"{prefix}{overdue_tail}，建议可能偏多，下单前先核对"
        plain_note = f"{prefix}{overdue_tail}，先核对再补货"
        group_note = f"{brief}，可用还是 {avail_text}，先核对再补货"
        status = "overdue"

    return {
        "quantity": unseen_qty,
        "manualQuantity": manual_qty,
        "partial": partial,
        "status": status,
        "dates": [day.isoformat() for day in dates],
        "shortNote": short_note,
        "fullNote": full_note,
        "plainNote": plain_note,
        "groupNote": group_note,
    }


def unseen_arrivals(
    product_codes: list[str], *, include_today: bool = False, latest_stock_batch=None,
) -> dict[str, dict[str, object]]:
    """人工填了到货数、当前库存还没对上的货品（只看广东仓，最多回溯 7 天）。

    只读 0025 已授权给驾驶舱只读账号的 5 张表及原有库存/计划表，不新增迁移，也不读 unbackedQuantity。
    include_today=False（总览/弹窗/AI 草稿）：当天填的不提醒，只看 T < stock_date <= T+7。
    include_today=True（广东仓监控 T7 和 9 点独立段）：当天填的也算，看 T <= T+7 >= stock_date。
    """
    codes = sorted({str(code).strip() for code in product_codes if str(code).strip()})
    if not codes:
        return {}
    if latest_stock_batch is None:
        from .query import _latest_batch
        latest_stock_batch = _latest_batch("stock")
    if latest_stock_batch is None:
        return {}
    day = latest_stock_batch.snapshot_date
    oldest = day - timedelta(days=rules.UNSEEN_REMINDER_DAYS)

    gd_plans = [
        plan for plan in ReplenishmentPlanItem.objects.filter(
            product_code__in=codes, status__in=["confirmed", "completed", "cancelled"],
        ).only("id", "product_code", "warehouse", "status")
        if arrivals.is_tracked(plan.warehouse)
    ]
    if not gd_plans:
        return {}
    plan_by_id = {plan.id: plan for plan in gd_plans}
    overrides = list(PlanArrivalOverride.objects.filter(
        plan_id__in=list(plan_by_id), active=True, kind__in=["set", "close"],
    ).only("id", "plan_id", "kind", "received_quantity", "through_date", "manual_quantity", "manual_through_date"))

    candidates: dict[str, list[tuple[date, str, int, int, str]]] = defaultdict(list)
    for override in overrides:
        plan = plan_by_id[override.plan_id]
        if plan.status == "confirmed" and override.kind == "set":
            manual_qty = override.received_quantity
            through = override.through_date
        elif plan.status in {"completed", "cancelled"} and override.kind == "close":
            manual_qty = override.manual_quantity
            through = override.manual_through_date
        else:
            continue
        if manual_qty is None or through is None or int(manual_qty) <= 0:
            continue
        if through < oldest:
            continue
        if not include_today and through >= day:
            continue
        candidates[plan.product_code].append((through, plan.id, int(manual_qty), override.id, override.kind))
    if not candidates:
        return {}

    affected = sorted(candidates)
    states = {
        state.product_code: state
        for state in InventoryArrivalState.objects.filter(warehouse=arrivals.WAREHOUSE, product_code__in=affected)
    }
    allocs_by_code: dict[str, list[tuple[str, str, str, int]]] = defaultdict(list)
    for code, plan_id, source, source_key, qty in PlanArrivalAllocation.objects.filter(
        product_code__in=affected,
    ).values_list("product_code", "plan_id", "source", "source_key", "quantity"):
        allocs_by_code[code].append((plan_id, source, source_key, int(qty)))

    segs_by_code: dict[str, list[tuple[date, int, int, int, str]]] = defaultdict(list)
    for code, seg_end, opening_qty, closing_qty, recv_qty, seg_status in InventoryArrivalSegment.objects.filter(
        warehouse=arrivals.WAREHOUSE, product_code__in=affected,
    ).order_by("segment_end").values_list(
        "product_code", "segment_end", "opening_quantity", "closing_quantity", "received_quantity", "status",
    ):
        segs_by_code[code].append((seg_end, int(opening_qty), int(closing_qty), int(recv_qty), seg_status))

    latest_on_hand: dict[str, int] = defaultdict(int)
    latest_available: dict[str, int] = {}
    for code, on_hand, avail in InventoryStockLine.objects.filter(
        batch_id=latest_stock_batch.id, warehouse=arrivals.WAREHOUSE, product_code__in=affected,
    ).values_list("product_code", "on_hand_quantity", "available_quantity"):
        latest_on_hand[code] += int(on_hand)
        latest_available[code] = latest_available.get(code, 0) + int(avail)

    result: dict[str, dict[str, object]] = {}
    for code in affected:
        state = states.get(code)
        state_override_ids = set(state.override_ids or []) if state is not None else set()
        allocs = allocs_by_code.get(code, [])
        manual_by_plan: dict[str, int] = defaultdict(int)
        manual_by_seg: dict[str, int] = defaultdict(int)
        for plan_id, source, source_key, qty in allocs:
            if source == "manual":
                manual_by_plan[plan_id] += qty
                manual_by_seg[source_key] += qty

        all_segs = segs_by_code.get(code, [])
        ok_segs = [(seg_end, closing, recv) for seg_end, _opening, closing, recv, seg_status in all_segs if seg_status == "ok"]
        seg_pool = {seg_end: max(0, recv - manual_by_seg.get(seg_end.isoformat(), 0)) for seg_end, _closing, recv in ok_segs}
        if ok_segs:
            tail_pool = max(0, latest_on_hand.get(code, 0) - ok_segs[-1][1])
        elif all_segs:
            # 全部段都在等销售数据时，用最早段的期初库存作为净增基线，避免误挂提醒。
            tail_pool = max(0, latest_on_hand.get(code, 0) - all_segs[0][1])
        else:
            tail_pool = 0

        remaining: list[tuple[date, int, int]] = []
        for through, plan_id, manual_qty, override_id, kind in sorted(candidates[code]):
            outdated = kind == "set" and (state is None or override_id not in state_override_ids)
            matched = 0 if outdated else manual_by_plan.get(plan_id, 0)
            rem = manual_qty - matched
            if rem <= 0:
                continue
            for seg_end, _closing, _recv in ok_segs:
                if rem <= 0:
                    break
                if seg_end - timedelta(days=1) > through:
                    available_pool = seg_pool[seg_end]
                    if available_pool > 0:
                        take = min(rem, available_pool)
                        rem -= take
                        seg_pool[seg_end] -= take
            if rem > 0 and tail_pool > 0:
                take = min(rem, tail_pool)
                rem -= take
                tail_pool -= take
            if rem > 0:
                remaining.append((through, manual_qty, rem))

        if not remaining:
            continue
        unseen_qty = sum(item[2] for item in remaining)
        total_manual_qty = sum(item[1] for item in remaining)
        if unseen_qty <= rules.match_tolerance(total_manual_qty):
            continue
        wait_days = timedelta(days=rules.PENDING_STOCKIN_WAIT_DAYS)
        overdue_items = [item for item in remaining if item[0] + wait_days < day]
        waiting_items = [item for item in remaining if item[0] + wait_days >= day]
        result[code] = _format_unseen(overdue_items, waiting_items, latest_available.get(code))
    return result


def plan_supply(product_codes: list[str], as_of: date) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """(在途, 超期未到)，键是 (仓, 货号)。"""
    codes = sorted({str(code).strip() for code in product_codes if str(code).strip()})
    plans = list(ReplenishmentPlanItem.objects.filter(status="confirmed", product_code__in=codes)) if codes else []
    in_transit: dict[tuple[str, str], int] = defaultdict(int)
    overdue: dict[tuple[str, str], int] = defaultdict(int)
    for item in [*confirmed_supply(plans, as_of), *closed_supply(codes)]:
        key = (item.warehouse, item.product_code)
        if item.deducted:
            in_transit[key] += item.deducted
        if item.overdue:
            overdue[key] += item.overdue
    return dict(in_transit), dict(overdue)


def _arrived(item: PlanSupply) -> bool:
    """到齐了，而且库存里已经有。"""
    return item.received is not None and item.received >= item.planned and not item.pending


def arrived_follow_ids(plans: list[ReplenishmentPlanItem]) -> set[str]:
    """到货核销认到齐了、但没人点“完成”的广东仓计划。"""
    confirmed = [plan for plan in plans if plan.status == "confirmed" and arrivals.is_tracked(plan.warehouse)]
    if not confirmed:
        return set()
    return {item.plan_id for item in confirmed_supply(confirmed, arrivals.shanghai_today()) if _arrived(item)}


def released_follow_ids(plans: list[ReplenishmentPlanItem]) -> set[str]:
    """广东仓监控里不该再标“跟进”的计划：已经点了完成、超期未到，或货已认到齐。
    有货刚到、库存里还没有的先不放出，否则会按缺货报。
    """
    released = {plan.id for plan in plans if plan.status == "completed"}
    released -= {item.plan_id for item in closed_supply([plan.product_code for plan in plans])}
    confirmed = [plan for plan in plans if plan.status == "confirmed" and arrivals.is_tracked(plan.warehouse)]
    if confirmed:
        released.update(item.plan_id for item in confirmed_supply(confirmed, arrivals.shanghai_today())
                        if not item.pending and (item.overdue or _arrived(item)))
    return released
