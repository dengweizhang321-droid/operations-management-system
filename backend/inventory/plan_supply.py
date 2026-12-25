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

from . import arrivals, plan_evidence
from .models import PlanArrivalAllocation, PlanArrivalOverride, ReplenishmentPlanItem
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
            if day and received is not None and through and date.fromisoformat(through) >= day:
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
    """已完成、已取消的计划里，结束前刚填、当前库存还没有的到货。下一份库存进来就没有了。"""
    day = stock_day()
    if day is None:
        return []
    records = {row["plan_id"]: row for row in PlanArrivalOverride.objects.filter(
        active=True, kind="close", manual_through_date__gte=day,
    ).values("plan_id", "received_quantity", "recognized_quantity")}
    plans = ReplenishmentPlanItem.objects.filter(id__in=list(records), status__in=["completed", "cancelled"])
    if product_codes is not None:
        plans = plans.filter(product_code__in=product_codes)
    result = []
    for plan in plans:
        record = records[plan.id]
        received = int(record["received_quantity"] or 0)
        pending = received - int(record["recognized_quantity"] or 0)
        if pending > 0:
            result.append(PlanSupply(
                plan.id, plan.warehouse, plan.product_code, int(plan.planned_quantity),
                pending, 0, received, False, pending))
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
