"""备货计划的凭据：留痕、应到日和门槛、时间线。这里的记录只增不改。"""
from __future__ import annotations

from datetime import date, timedelta

from django.utils import timezone

from . import arrival_rules as rules
from .models import (
    GuangdongMonitorItem,
    GuangdongSupplierCycle,
    PlanArrivalBaseline,
    PlanArrivalOverride,
    PlanEvent,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
)


GRACE_DAYS = 30
FALLBACK_DAYS = 60
# 计划字段 → 留痕里用的名字。
TRACKED_FIELDS = {
    "product_name": "productName", "brand": "brand", "category": "category", "supplier": "supplier",
    "buyer": "buyer", "operator_name": "operatorName", "department": "department",
    "plan_type": "planType", "order_date": "orderDate", "expected_arrival_date": "expectedArrivalDate",
    "requires_inspection": "requiresInspection", "current_stock_quantity": "currentStockQuantity",
    "sales_30d_quantity": "sales30dQuantity", "suggested_quantity": "suggestedQuantity",
    "planned_quantity": "plannedQuantity", "coverage_days_tenths": "coverageDaysTenths",
    "reason": "reason", "notes": "notes",
}


def field_values(plan: ReplenishmentPlanItem) -> dict[str, object]:
    values: dict[str, object] = {}
    for field, name in TRACKED_FIELDS.items():
        value = getattr(plan, field)
        values[name] = value.isoformat() if isinstance(value, date) else value
    return values


def changes(before: dict[str, object], after: dict[str, object]) -> dict[str, list[object]]:
    return {name: [before[name], after[name]] for name in before if before[name] != after[name]}


def record_event(plan_id: str, action: str, actor: str, **values: object) -> None:
    """和计划写入放在同一事务；写不进去时让整个操作失败。"""
    PlanEvent.objects.create(plan_id=plan_id, action=action, actor=str(actor or "")[:320], **values)


def _cycle(plan: ReplenishmentPlanItem, products: dict, suppliers: dict) -> tuple[int | None, str, object]:
    """和广东仓监控同一取法：型号设置（周期、缓冲都填了）优先，其次计划上供应商的周期。"""
    item = products.get(plan.product_code)
    if item is not None and item.lead_days_override is not None and item.buffer_days_override is not None:
        return int(item.lead_days_override), "product", item.updated_at
    cycle = suppliers.get(plan.supplier.strip())
    if cycle is not None:
        return int(cycle.lead_days), "supplier", cycle.updated_at
    return None, "", None


def build_baseline(plan: ReplenishmentPlanItem, products: dict, suppliers: dict) -> PlanArrivalBaseline:
    lead_days, lead_source, lead_set_at = _cycle(plan, products, suppliers)
    if plan.expected_arrival_date:
        due, due_source = plan.expected_arrival_date, "plan"
    elif plan.order_date and lead_days:
        due, due_source = plan.order_date + timedelta(days=lead_days), "cycle"
    else:
        due, due_source = None, ""
    if due is not None:
        grace_until = due + timedelta(days=GRACE_DAYS)
    else:
        ordered = plan.order_date or plan.created_at.astimezone(rules.SHANGHAI).date()
        grace_until = ordered + timedelta(days=FALLBACK_DAYS)
    return PlanArrivalBaseline(
        plan_id=plan.id, lead_days=lead_days, lead_source=lead_source, lead_set_at=lead_set_at,
        due_date=due, due_source=due_source, grace_until=grace_until, recorded_at=timezone.now(),
    )


def baselines(plan_ids: list[str]) -> dict[str, PlanArrivalBaseline]:
    return {item.plan_id: item for item in PlanArrivalBaseline.objects.filter(plan_id__in=plan_ids)}


def ensure_baseline(plans: list[ReplenishmentPlanItem]) -> dict[str, PlanArrivalBaseline]:
    """没有记录的补一条，已有的不动，之后改周期也不会变。计划本身不改任何字段。"""
    result = baselines([plan.id for plan in plans])
    missing = [plan for plan in plans if plan.id not in result]
    if missing:
        products = {
            item.product_code: item for item in
            GuangdongMonitorItem.objects.filter(product_code__in={plan.product_code for plan in missing})
        }
        suppliers = {
            item.supplier: item for item in
            GuangdongSupplierCycle.objects.filter(supplier__in={plan.supplier.strip() for plan in missing})
        }
        created = [build_baseline(plan, products, suppliers) for plan in missing]
        PlanArrivalBaseline.objects.bulk_create(created, ignore_conflicts=True)
        result.update(baselines([plan.id for plan in missing]))
    return result


def group_notification(plan_id: str) -> dict[str, object] | None:
    """最近一次送达的群通知。只读取角色获准的几列。"""
    rows = (
        ReplenishmentGroupDelivery.objects.filter(status="delivered")
        .order_by("-delivered_at", "-created_at")
        .values("plan_ids", "target_group_name", "claimed_by", "delivered_at", "created_at")
    )
    for row in rows.iterator(chunk_size=200):
        if plan_id in (row["plan_ids"] or []):
            return row
    return None


def timeline(plan_id: str) -> list[dict[str, object]]:
    """新的在上。改到货数和恢复自动记在人工记录表里，读取时合并。"""
    entries: list[tuple[object, dict[str, object]]] = []
    for event in PlanEvent.objects.filter(plan_id=plan_id).order_by("-created_at", "-id")[:100]:
        entries.append((event.created_at, {
            "action": event.action, "actor": event.actor, "reason": event.reason,
            "fromStatus": event.from_status, "toStatus": event.to_status,
            "plannedBefore": event.planned_before, "plannedAfter": event.planned_after,
            "receivedQuantity": event.received_quantity, "detail": event.detail,
        }))
    overrides = PlanArrivalOverride.objects.filter(plan_id=plan_id, kind__in=["set", "clear"])
    for item in overrides.order_by("-created_at", "-id")[:50]:
        entries.append((item.created_at, {
            "action": "received_set" if item.kind == "set" else "received_cleared",
            "actor": item.actor, "reason": item.reason,
            "receivedBefore": item.previous_received, "receivedQuantity": item.received_quantity,
            "detail": {"throughDate": item.through_date.isoformat() if item.through_date else None},
        }))
    for row in (
        ReplenishmentGroupDelivery.objects.filter(status="delivered")
        .values("plan_ids", "target_group_name", "claimed_by", "delivered_at", "created_at")
        .iterator(chunk_size=200)
    ):
        if plan_id in (row["plan_ids"] or []):
            entries.append((row["delivered_at"] or row["created_at"], {
                "action": "group_notified", "actor": row["claimed_by"], "reason": "",
                "detail": {"groupName": row["target_group_name"]},
            }))
    entries.sort(key=lambda entry: entry[0], reverse=True)
    return [{"at": at.isoformat(), **payload} for at, payload in entries]
