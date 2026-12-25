"""到货核销：按广东仓库存和发货量估算到货，按下单先后分给备货计划。

两层派生数据：rebuild_segments 从库存快照和发货量算每段到货；reallocate 只用已存的段和计划分摊。
计划的 planned_quantity 从不改动。写入方必须已持有库存快照范围锁（加锁顺序：快照范围 → 计划行 → 版本行）。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
import logging
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Count, Max, Min, Sum
from django.utils import timezone

from sales.auth import Principal
from sales.consumers import execute_consumer_query, validate_consumer_request

from . import arrival_math
from .errors import InventoryApiError
from .models import (
    InventoryImportBatch,
    InventoryStockLine,
    ReplenishmentArrivalAdjustment,
    ReplenishmentArrivalSegment,
    ReplenishmentPlanArrival,
    ReplenishmentPlanItem,
)
from .replenishment_health import lock_stock_scope
from .revisions import bump_revision
from .write_requests import lock_active_authority


logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
WAREHOUSE = "广东仓"
WAREHOUSE_KEY = "广东"  # 与销售侧仓库归一规则一致
SYSTEM_PRINCIPAL = Principal("system@teruisi.local", "到货核销", "admin", None)
RECALCULATE_CHUNK = 20
CLEANUP_LIMIT = 1000


def _plans_for(codes: list[str], statuses: tuple[str, ...]):
    return ReplenishmentPlanItem.objects.filter(
        warehouse=WAREHOUSE, product_code__in=codes, status__in=statuses
    )


def tracked_product_codes() -> list[str]:
    return sorted(
        ReplenishmentPlanItem.objects.filter(
            warehouse=WAREHOUSE, status__in=("confirmed", "completed"), order_date__isnull=False
        ).values_list("product_code", flat=True).distinct()
    )


def is_calculated() -> bool:
    return ReplenishmentArrivalSegment.objects.exists()


def load_snapshots() -> list[arrival_math.Snapshot]:
    rows = list(
        InventoryStockLine.objects.filter(warehouse=WAREHOUSE)
        .values("snapshot_date", "batch_id")
        .annotate(row_count=Count("id"))
    )
    imported = dict(
        InventoryImportBatch.objects.filter(id__in=[row["batch_id"] for row in rows])
        .values_list("id", "completed_at")
    )
    by_date: dict[date, tuple[int, object]] = {}
    for row in rows:
        count, completed = by_date.get(row["snapshot_date"], (0, None))
        current = imported.get(row["batch_id"])
        if current is not None and (completed is None or current > completed):
            completed = current
        by_date[row["snapshot_date"]] = (count + int(row["row_count"]), completed)
    return [
        arrival_math.Snapshot(
            day, count, completed.astimezone(SHANGHAI_TZ).replace(tzinfo=None) if completed else None
        )
        for day, (count, completed) in by_date.items()
    ]


def _outbound(codes: list[str], start: date, end: date) -> tuple[dict[str, dict[date, int]], date | None]:
    result = execute_consumer_query(
        SYSTEM_PRINCIPAL,
        validate_consumer_request({
            "operation": "inventory_daily_outbound",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "productCodes": codes,
            "warehouseKey": WAREHOUSE_KEY,
            "limit": 200_000,
        }),
    )
    if result.get("truncated") is not False:
        raise InventoryApiError("发货量超过单次核销读取上限", code="service_unavailable", status=503)
    shipped: dict[str, dict[date, int]] = defaultdict(dict)
    for row in result["rows"]:
        shipped[str(row["productCode"])][date.fromisoformat(str(row["date"]))] = int(row["quantity"])
    cutoff = result.get("dataCutoffDate")
    return shipped, date.fromisoformat(str(cutoff)) if cutoff else None


def rebuild_segments(codes: list[str]) -> int:
    """按当前库存快照和发货量重算这些货品的全部到货段。调用方持锁。"""
    if not codes:
        return 0
    first_order = dict(
        _plans_for(codes, ("confirmed", "completed")).filter(order_date__isnull=False)
        .values_list("product_code").annotate(first=Min("order_date"))
    )
    dates = arrival_math.usable_dates(load_snapshots())
    wanted = {code: arrival_math.dates_from_baseline(dates, first_order[code]) for code in first_order}
    ReplenishmentArrivalSegment.objects.filter(warehouse=WAREHOUSE, product_code__in=codes).delete()
    needed = sorted({day for values in wanted.values() for day in values})
    if len(needed) < 2:
        return 0
    quantities: dict[str, dict[date, int]] = defaultdict(dict)
    for code, day, quantity in InventoryStockLine.objects.filter(
        warehouse=WAREHOUSE, product_code__in=list(wanted), snapshot_date__gte=needed[0],
        snapshot_date__lte=needed[-1],
    ).values_list("product_code", "snapshot_date", "on_hand_quantity").iterator(chunk_size=5_000):
        quantities[code][day] = int(quantity)
    shipped, cutoff = _outbound(sorted(wanted), needed[0], needed[-1])
    now = timezone.now()
    created = [
        ReplenishmentArrivalSegment(
            warehouse=WAREHOUSE, product_code=code, start_date=segment.start_date,
            end_date=segment.end_date, start_quantity=segment.start_quantity,
            end_quantity=segment.end_quantity, outbound_quantity=segment.outbound_quantity,
            quantity=segment.quantity, unallocated_quantity=segment.quantity,
            outbound_complete=cutoff is not None and cutoff >= segment.end_date - timedelta(days=1),
            computed_at=now,
        )
        for code, values in wanted.items()
        for segment in arrival_math.build_segments(values, quantities.get(code, {}), shipped.get(code, {}))
    ]
    ReplenishmentArrivalSegment.objects.bulk_create(created, batch_size=2_000)
    return len(created)


def _claim(plan: ReplenishmentPlanItem, adjustment: ReplenishmentArrivalAdjustment | None) -> arrival_math.Claim:
    planned = max(0, int(plan.planned_quantity))
    if adjustment is None:
        return arrival_math.Claim(plan.id, plan.order_date, open=planned)
    value = int(adjustment.quantity)
    closed = adjustment.kind == "closed" or plan.status == "completed"
    return arrival_math.Claim(
        plan.id, plan.order_date, open=0 if closed else max(0, planned - value),
        locked=value, as_of_date=adjustment.as_of_date,
    )


def reallocate(codes: list[str]) -> None:
    """只用已存的到货段重新分摊。取消的计划不占到货。调用方持锁。"""
    if not codes:
        return
    segments: dict[str, list[ReplenishmentArrivalSegment]] = defaultdict(list)
    for segment in ReplenishmentArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code__in=codes
    ).order_by("product_code", "end_date"):
        segments[segment.product_code].append(segment)
    plans: dict[str, list[ReplenishmentPlanItem]] = defaultdict(list)
    for plan in _plans_for(codes, ("confirmed", "completed")).filter(order_date__isnull=False).order_by(
        "order_date", "created_at", "id"
    ):
        plans[plan.product_code].append(plan)
    all_ids = list(
        ReplenishmentPlanItem.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
        .values_list("id", flat=True)
    )
    adjustments = {
        item.plan_id: item
        for item in ReplenishmentArrivalAdjustment.objects.filter(plan_id__in=all_ids, active=True)
    }
    ReplenishmentPlanArrival.objects.filter(plan_id__in=all_ids).delete()
    now = timezone.now()
    entries: list[ReplenishmentPlanArrival] = []
    changed: list[ReplenishmentArrivalSegment] = []
    for code, values in segments.items():
        claims = [_claim(plan, adjustments.get(plan.id)) for plan in plans.get(code, [])]
        allocations, unallocated = arrival_math.allocate(
            [(segment.end_date, int(segment.quantity)) for segment in values], claims
        )
        for allocation in allocations:
            segment = values[allocation.segment_index]
            entries.append(ReplenishmentPlanArrival(
                plan_id=allocation.plan_id,
                source_ref=f"{WAREHOUSE}|{code}|{segment.end_date.isoformat()}",
                from_date=segment.start_date, to_date=segment.end_date - timedelta(days=1),
                quantity=allocation.quantity, computed_at=now,
            ))
        for segment, left in zip(values, unallocated):
            segment.unallocated_quantity = left
            changed.append(segment)
    ReplenishmentPlanArrival.objects.bulk_create(entries, batch_size=2_000)
    ReplenishmentArrivalSegment.objects.bulk_update(changed, ["unallocated_quantity"], batch_size=1_000)


def recalculate(codes: list[str]) -> int:
    """重算一批货品（独立事务，可重复执行）。"""
    with transaction.atomic():
        lock_active_authority()
        lock_stock_scope()
        count = rebuild_segments(codes)
        reallocate(codes)
        bump_revision({"kind": "arrival_recalculate", "products": len(codes), "segments": count,
                       "first": codes[0] if codes else "", "at": timezone.now().isoformat()})
    return count


def recalculate_page(cursor: str, limit: int = RECALCULATE_CHUNK) -> dict[str, object]:
    """首次计算和手动重算按货品编码分批推进；中断后用返回的 cursor 续跑，从头重跑结果也一样。"""
    codes = tracked_product_codes()
    pending = [code for code in codes if code > cursor]
    batch = pending[:max(1, min(limit, 100))]
    segments = recalculate(batch) if batch else 0
    done = len(batch) == len(pending)
    return {
        "totalProducts": len(codes),
        "processedProducts": len(codes) - len(pending) + len(batch),
        "segments": segments,
        "nextCursor": None if done else batch[-1],
        "done": done,
    }


def after_stock_import(snapshot_date: date) -> None:
    """新库存快照落库后顺带重算。首次计算没跑过、或这份是白天导入的就不动；失败不影响导入。"""
    try:
        if not is_calculated() or snapshot_date not in arrival_math.usable_dates(load_snapshots()):
            return
        codes = tracked_product_codes()
        for offset in range(0, len(codes), RECALCULATE_CHUNK):
            recalculate(codes[offset : offset + RECALCULATE_CHUNK])
    except Exception:
        logger.exception("Arrival recalculation after stock import failed")


def _latest_as_of(product_code: str) -> date | None:
    value = ReplenishmentArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code=product_code
    ).aggregate(value=Max("end_date"))["value"]
    if value is None:
        usable = arrival_math.usable_dates(load_snapshots())
        value = usable[-1] if usable else None
    return value


def received_quantity(plan_id: str) -> int:
    locked = ReplenishmentArrivalAdjustment.objects.filter(plan_id=plan_id, active=True).values_list(
        "quantity", flat=True
    ).first()
    estimated = ReplenishmentPlanArrival.objects.filter(plan_id=plan_id).aggregate(
        total=Sum("quantity")
    )["total"]
    return int(locked or 0) + int(estimated or 0)


def _write_adjustment(
    plan: ReplenishmentPlanItem, *, kind: str, quantity: int, actor_email: str, note: str
) -> None:
    previous = received_quantity(plan.id)
    now = timezone.now()
    ReplenishmentArrivalAdjustment.objects.filter(plan_id=plan.id, active=True).update(
        active=False, superseded_at=now
    )
    ReplenishmentArrivalAdjustment.objects.create(
        plan_id=plan.id, kind=kind, quantity=quantity, previous_quantity=previous,
        planned_quantity=int(plan.planned_quantity), as_of_date=_latest_as_of(plan.product_code),
        note=note[:500], actor_email=actor_email[:320], created_at=now,
    )


def on_plan_status_change(
    plan: ReplenishmentPlanItem, *, actor_email: str, quantity: int | None = None, note: str = ""
) -> None:
    """计划状态变更后（在同一事务内、计划已保存）：结单时定下到货数，再给同货品其余计划重新分摊。"""
    if plan.warehouse != WAREHOUSE:
        return
    calculated = ReplenishmentArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code=plan.product_code
    ).exists()
    # 这个货品还没核算过时不能把“认到 0 件”定死，否则之后首次核算会把它的到货让给别的计划。
    if plan.status == "completed" and (quantity is not None or calculated):
        _write_adjustment(
            plan, kind="closed",
            quantity=received_quantity(plan.id) if quantity is None else quantity,
            actor_email=actor_email, note=note,
        )
    if calculated:
        reallocate([plan.product_code])


def set_received_quantity(plan_id: str, quantity: int, actor_email: str, note: str) -> dict[str, object]:
    """人工改已到数量（也用于把未分配到货指派给计划）。重算不会覆盖它，之后新到的货继续累加。"""
    with transaction.atomic():
        lock_active_authority()
        lock_stock_scope()
        plan = ReplenishmentPlanItem.objects.select_for_update().filter(id=plan_id).first()
        if plan is None:
            raise InventoryApiError("备货计划不存在", code="not_found", status=404)
        if plan.warehouse != WAREHOUSE or plan.status not in {"confirmed", "completed"}:
            raise InventoryApiError("只有广东仓的已确认或已完成计划可以改到货数", code="conflict", status=409)
        _write_adjustment(
            plan, kind="closed" if plan.status == "completed" else "manual",
            quantity=quantity, actor_email=actor_email, note=note,
        )
        reallocate([plan.product_code])
        bump_revision({"kind": "arrival_manual", "planId": plan.id, "quantity": quantity})
    return arrival_summaries([plan])[plan.id]


def arrival_summaries(plans: list[ReplenishmentPlanItem]) -> dict[str, dict[str, object]]:
    ids = [plan.id for plan in plans]
    entries: dict[str, list[ReplenishmentPlanArrival]] = defaultdict(list)
    for entry in ReplenishmentPlanArrival.objects.filter(plan_id__in=ids).order_by("to_date", "id"):
        entries[entry.plan_id].append(entry)
    adjustments = {
        item.plan_id: item
        for item in ReplenishmentArrivalAdjustment.objects.filter(plan_id__in=ids, active=True)
    }
    products = {
        row["product_code"]: row
        for row in ReplenishmentArrivalSegment.objects.filter(
            warehouse=WAREHOUSE, product_code__in=[plan.product_code for plan in plans]
        ).values("product_code").annotate(as_of=Max("end_date"))
    }
    incomplete = set(
        ReplenishmentArrivalSegment.objects.filter(
            warehouse=WAREHOUSE, product_code__in=list(products), outbound_complete=False
        ).values_list("product_code", flat=True)
    )
    calculated = bool(products) or is_calculated()
    result: dict[str, dict[str, object]] = {}
    for plan in plans:
        rows = entries.get(plan.id, [])
        adjustment = adjustments.get(plan.id)
        received = (int(adjustment.quantity) if adjustment else 0) + sum(int(row.quantity) for row in rows)
        open_plan = plan.status in {"draft", "confirmed"}
        product = products.get(plan.product_code) if plan.warehouse == WAREHOUSE else None
        tracked = plan.warehouse == WAREHOUSE and plan.order_date is not None and calculated
        result[plan.id] = {
            "calculated": tracked or adjustment is not None,
            "receivedQuantity": received,
            "remainingQuantity": max(0, int(plan.planned_quantity) - received) if open_plan else 0,
            "cancelledTailQuantity": (
                max(0, int(plan.planned_quantity) - received) if plan.status == "completed" and adjustment else 0
            ),
            "source": (
                adjustment.kind if adjustment else "estimate" if rows else "none"
            ),
            "asOfDate": product["as_of"].isoformat() if product else None,
            "outboundIncomplete": plan.product_code in incomplete,
            "entries": [
                {"fromDate": row.from_date.isoformat(), "toDate": row.to_date.isoformat(),
                 "quantity": int(row.quantity)}
                for row in rows
            ],
            "adjustment": _adjustment_payload(adjustment) if adjustment else None,
        }
    return result


def _adjustment_payload(item: ReplenishmentArrivalAdjustment) -> dict[str, object]:
    return {
        "kind": item.kind,
        "quantity": int(item.quantity),
        "previousQuantity": int(item.previous_quantity),
        "plannedQuantity": int(item.planned_quantity),
        "asOfDate": item.as_of_date.isoformat() if item.as_of_date else None,
        "note": item.note,
        "actor": item.actor_email,
        "createdAt": item.created_at.isoformat(),
        "active": item.active,
    }


def plan_detail(plan_id: str) -> dict[str, object]:
    plan = ReplenishmentPlanItem.objects.filter(id=plan_id).first()
    if plan is None:
        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
    return {
        "planId": plan.id,
        "arrival": arrival_summaries([plan])[plan.id],
        "history": [
            _adjustment_payload(item)
            for item in ReplenishmentArrivalAdjustment.objects.filter(plan_id=plan.id).order_by("-created_at")[:50]
        ],
    }


def _inbound_requests(codes: list[str]) -> tuple[date | None, dict[str, int]]:
    """最新一份广东仓快照里的“入库申请”，只做参考。"""
    latest = (
        InventoryStockLine.objects.filter(warehouse=WAREHOUSE)
        .order_by("-snapshot_date").values_list("snapshot_date", flat=True).first()
    )
    if latest is None:
        return None, {}
    values = InventoryStockLine.objects.filter(
        warehouse=WAREHOUSE, snapshot_date=latest, product_code__in=codes,
        inbound_request_quantity__isnull=False,
    ).values_list("product_code", "inbound_request_quantity")
    return latest, {code: int(value) for code, value in values}


def cleanup_list() -> dict[str, object]:
    """全部已确认、未结的计划及处理建议；只读，不改任何状态。"""
    query = ReplenishmentPlanItem.objects.filter(status="confirmed").order_by(
        "product_code", "warehouse", "order_date", "created_at", "id"
    )
    total = query.count()
    plans = list(query[:CLEANUP_LIMIT])
    codes = sorted({plan.product_code for plan in plans})
    summaries = arrival_summaries(plans)
    calculated = is_calculated()
    usable = arrival_math.usable_dates(load_snapshots())
    starts = dict(
        ReplenishmentArrivalSegment.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
        .values_list("product_code").annotate(start=Min("start_date"))
    )
    unallocated = dict(
        ReplenishmentArrivalSegment.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
        .values_list("product_code").annotate(total=Sum("unallocated_quantity"))
    )
    inbound_date, inbound = _inbound_requests(codes)
    open_remaining: dict[tuple[str, str], int] = defaultdict(int)
    for plan in plans:
        open_remaining[(plan.warehouse, plan.product_code)] += int(summaries[plan.id]["remainingQuantity"])
    older: dict[tuple[str, str], list[int]] = defaultdict(list)
    items: list[dict[str, object]] = []
    for plan in plans:
        key = (plan.warehouse, plan.product_code)
        arrival = summaries[plan.id]
        history_start = starts.get(plan.product_code) or (usable[0] if usable and calculated else None)
        code, reason = arrival_math.suggestion(
            planned=int(plan.planned_quantity), received=int(arrival["receivedQuantity"]),
            order_date=plan.order_date, warehouse=plan.warehouse, history_start=history_start,
        )
        inbound_quantity = inbound.get(plan.product_code) if plan.warehouse == WAREHOUSE else None
        hints: list[str] = []
        if older[key]:
            hints.append(f"同一货品更早的 {len(older[key])} 条计划还没结，新到的货先记给它们；它们可能早已结掉")
        if inbound_quantity is not None and inbound_quantity < open_remaining[key]:
            hints.append(f"吉客云入库申请 {inbound_quantity} 件，少于本货品未到合计 {open_remaining[key]} 件，更早的计划可能早已结掉")
        items.append({
            "planId": plan.id,
            "productCode": plan.product_code,
            "productName": plan.product_name,
            "warehouse": plan.warehouse,
            "buyer": plan.buyer,
            "supplier": plan.supplier,
            "orderDate": plan.order_date.isoformat() if plan.order_date else None,
            "plannedQuantity": int(plan.planned_quantity),
            "arrival": arrival,
            "suggestion": code,
            "reason": reason,
            "inboundRequestQuantity": inbound_quantity,
            "olderOpenPlanCount": len(older[key]),
            "unallocatedQuantity": int(unallocated.get(plan.product_code) or 0) if plan.warehouse == WAREHOUSE else 0,
            "hints": hints,
        })
        older[key].append(int(plan.planned_quantity))
    counts = {code: sum(item["suggestion"] == code for item in items)
              for code in ("complete", "partial", "waiting", "insufficient")}
    return {
        "calculated": calculated,
        "snapshotDate": usable[-1].isoformat() if usable else None,
        "inboundRequestDate": inbound_date.isoformat() if inbound_date else None,
        "counts": counts,
        "items": items,
        "total": total,
        "returned": len(items),
        "truncated": total > len(items),
    }
