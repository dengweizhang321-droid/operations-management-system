"""已确认的备货计划现在还算多少在途。只读，不改任何记录。

广东仓扣“订货数 − 已到”，今天过了门槛日就不再扣；别的仓认不出到货，
扣到下单后一个补货周期和预计到货日里较晚的那天。
草稿和已完成的计划不在这里算。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from . import arrivals, plan_evidence
from .models import ReplenishmentPlanItem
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
    today = arrivals.shanghai_today()
    result = []
    for plan in plans:
        planned = max(0, int(plan.planned_quantity))
        received, estimated = None, False
        if plan.id in values:
            value = values[plan.id]
            received = value["receivedQuantity"]
            estimated = bool(arrivals._with_maybe(value["doubts"], maybe.get(plan.id, 0)))
            open_quantity = planned if received is None else max(0, planned - received)
            expired = today > grace[plan.id]
        else:
            open_quantity = planned
            window_end = arrivals.effective_order_date(plan) + timedelta(days=OPEN_PLAN_WINDOW_DAYS)
            if plan.expected_arrival_date and plan.expected_arrival_date > window_end:
                window_end = plan.expected_arrival_date
            expired = as_of > window_end
        result.append(PlanSupply(
            plan.id, plan.warehouse, plan.product_code, planned,
            0 if expired else open_quantity, open_quantity if expired else 0, received, estimated,
        ))
    return result


def plan_supply(product_codes: list[str], as_of: date) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """(在途, 超期未到)，键是 (仓, 货号)。"""
    codes = sorted({str(code).strip() for code in product_codes if str(code).strip()})
    plans = list(ReplenishmentPlanItem.objects.filter(status="confirmed", product_code__in=codes)) if codes else []
    in_transit: dict[tuple[str, str], int] = defaultdict(int)
    overdue: dict[tuple[str, str], int] = defaultdict(int)
    for item in confirmed_supply(plans, as_of):
        key = (item.warehouse, item.product_code)
        if item.deducted:
            in_transit[key] += item.deducted
        if item.overdue:
            overdue[key] += item.overdue
    return dict(in_transit), dict(overdue)


def _arrived(item: PlanSupply) -> bool:
    return item.received is not None and item.received >= item.planned


def arrived_follow_ids(plans: list[ReplenishmentPlanItem]) -> set[str]:
    """到货核销认到齐了、但没人点“完成”的广东仓计划。"""
    confirmed = [plan for plan in plans if plan.status == "confirmed" and arrivals.is_tracked(plan.warehouse)]
    if not confirmed:
        return set()
    return {item.plan_id for item in confirmed_supply(confirmed, arrivals.shanghai_today()) if _arrived(item)}


def released_follow_ids(plans: list[ReplenishmentPlanItem]) -> set[str]:
    """广东仓监控里不该再标“跟进”的计划：已经点了完成，或超期未到。"""
    released = {plan.id for plan in plans if plan.status == "completed"}
    confirmed = [plan for plan in plans if plan.status == "confirmed" and arrivals.is_tracked(plan.warehouse)]
    if confirmed:
        released.update(item.plan_id for item in confirmed_supply(confirmed, arrivals.shanghai_today()) if item.overdue)
    return released
