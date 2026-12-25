"""到货核销：取数、重算、改数、结单、读取。计算规则在 arrival_rules。

加锁：重算只锁自己的“货品计算状态”行；结单按 快照范围 → 计划行 → 人工记录 → 版本行。
重算不调用 bump_revision，也不改备货计划的任何字段。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import logging

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from sales.auth import Principal
from sales.consumers import execute_consumer_query, validate_consumer_request

from . import arrival_rules as rules
from .errors import InventoryApiError
from .models import (
    InventoryArrivalSegment,
    InventoryArrivalState,
    InventoryImportBatch,
    InventoryImportScopeHead,
    InventoryStockLine,
    PlanArrivalAllocation,
    PlanArrivalOverride,
    ReplenishmentPlanItem,
)
from .query import _sales_revision, _warehouse_key
from .replenishment_health import lock_stock_scope
from .write_requests import lock_active_authority


logger = logging.getLogger(__name__)

WAREHOUSE = "广东仓"
RULE_VERSION = "v1"
DEFAULT_LIMIT = 20
MAX_LIMIT = 25
SALES_SPAN_DAYS = 366
TRACKED_STATUSES = ("confirmed", "completed")
BUTTON_ACTOR = "（状态按钮）"
BUTTON_REASON = "从状态按钮完成"

SALES_UNAVAILABLE = "销售数据暂时读不到，请稍后重算"
IMPORT_RUNNING = "库存正在导入，请稍后重算"


def is_tracked(warehouse: str) -> bool:
    return _warehouse_key(warehouse) == _warehouse_key(WAREHOUSE)


def plan_queryset(*statuses: str):
    """广东仓（按仓名归一）的备货计划。"""
    names = [
        name for name in ReplenishmentPlanItem.objects.order_by().values_list("warehouse", flat=True).distinct()
        if is_tracked(name)
    ]
    return ReplenishmentPlanItem.objects.filter(warehouse__in=names, status__in=statuses)


def shanghai_today() -> date:
    return timezone.now().astimezone(rules.SHANGHAI).date()


def effective_order_date(plan: ReplenishmentPlanItem) -> date:
    return plan.order_date or plan.created_at.astimezone(rules.SHANGHAI).date()


def active_overrides(plan_ids: list[str]) -> dict[str, PlanArrivalOverride]:
    return {
        item.plan_id: item
        for item in PlanArrivalOverride.objects.filter(plan_id__in=plan_ids, active=True)
    }


def plans_digest(plans: list[ReplenishmentPlanItem], overrides: dict[str, PlanArrivalOverride]) -> str:
    values = sorted(
        [plan.id, plan.status, effective_order_date(plan).isoformat(), int(plan.planned_quantity)]
        for plan in plans
    )
    ids = sorted(overrides[plan.id].id for plan in plans if plan.id in overrides)
    return hashlib.sha256(json.dumps([values, ids], separators=(",", ":")).encode("utf-8")).hexdigest()


def _digests(codes: list[str]) -> dict[str, str]:
    grouped: dict[str, list[ReplenishmentPlanItem]] = defaultdict(list)
    for plan in plan_queryset(*TRACKED_STATUSES).filter(product_code__in=codes):
        grouped[plan.product_code].append(plan)
    overrides = active_overrides([plan.id for plans in grouped.values() for plan in plans])
    return {code: plans_digest(grouped.get(code, []), overrides) for code in codes}


def _rule_plan(plan: ReplenishmentPlanItem, override: PlanArrivalOverride | None) -> rules.Plan:
    effective = None
    if override is not None and override.kind in {"set", "close"}:
        value = override.received_quantity
        effective = rules.Override(
            override.kind, int(value) if value is not None else None, override.through_date
        )
    return rules.Plan(
        plan.id, plan.status, effective_order_date(plan), plan.created_at,
        max(0, int(plan.planned_quantity)), effective,
    )


# ───── 快照 ─────


def _exported_at(totals: object, completed_at: datetime | None) -> datetime | None:
    value = totals.get("sourceExportedAt") if isinstance(totals, dict) else None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed
    return completed_at


def _latest_batches() -> list[rules.Batch]:
    """每个快照日最新完成的库存批次。"""
    latest: dict[date, rules.Batch] = {}
    rows = InventoryImportBatch.objects.filter(dataset="stock", status="completed").order_by(
        "snapshot_date", "-completed_at", "-id"
    ).values_list("id", "snapshot_date", "completed_at", "totals_json")
    for batch_id, day, completed_at, totals in rows:
        if day not in latest:
            latest[day] = rules.Batch(batch_id, day, _exported_at(totals, completed_at))
    return [latest[day] for day in sorted(latest)]


def load_usable() -> list[rules.Usable]:
    batches = _latest_batches()
    # 先解出批次 id 再按 id 查库存行，不用子查询（原因见 query._stockout_days_map 的注释）。
    counts = dict(
        InventoryStockLine.objects.filter(batch_id__in=[batch.id for batch in batches], warehouse=WAREHOUSE)
        .order_by().values_list("batch_id").annotate(rows=Count("id"))
    )
    return rules.usable_snapshots(batches, counts)


def first_usable_day() -> date | None:
    for batch in _latest_batches():
        if rules.exported_in_window(batch) and InventoryStockLine.objects.filter(
            batch_id=batch.id, warehouse=WAREHOUSE
        ).exists():
            return batch.snapshot_date
    return None


def _stock_token() -> str:
    head = InventoryImportScopeHead.objects.filter(dataset="stock").first()
    if head is None or head.status != "ready":
        raise InventoryApiError(IMPORT_RUNNING, code="import_running", status=409)
    return head.state_token


# ───── 重算 ─────


@dataclass(frozen=True)
class Context:
    token: str
    usable: list[rules.Usable]
    outflows: dict[str, dict[date, int]]
    sales_as_of: date | None
    queried_from: date | None


def _fetch_outflows(
    principal: Principal, codes: list[str], start: date, end: date
) -> tuple[dict[str, dict[date, int]], date | None]:
    outflows: dict[str, dict[date, int]] = defaultdict(dict)
    as_of = None
    cursor = start
    while cursor < end:
        upper = min(cursor + timedelta(days=SALES_SPAN_DAYS), end)
        try:
            result = execute_consumer_query(principal, validate_consumer_request({
                "operation": "inventory_arrival_outflows",
                "warehouse": WAREHOUSE,
                "productCodes": codes,
                "startDate": cursor.isoformat(),
                "endDate": upper.isoformat(),
            }))
        except Exception as error:
            logger.exception("Arrival outflow query failed")
            raise InventoryApiError(SALES_UNAVAILABLE, code="service_unavailable", status=503) from error
        if result.get("truncated") is not False:
            raise InventoryApiError(SALES_UNAVAILABLE, code="service_unavailable", status=503)
        for row in result["rows"]:
            outflows[str(row["productCode"])][date.fromisoformat(str(row["date"]))] = int(row["quantity"])
        value = result.get("asOfDate")
        as_of = date.fromisoformat(str(value)) if value else None
        cursor = upper
    return dict(outflows), as_of


def _load_context(principal: Principal, codes: list[str], extra_dates: tuple[date, ...] = ()) -> Context:
    """每货品事务之外取的公共数据。"""
    token = _stock_token()
    usable = load_usable()
    if not usable:
        return Context(token, [], {}, None, None)
    orders = [effective_order_date(plan) for plan in plan_queryset(*TRACKED_STATUSES).filter(product_code__in=codes)]
    starts = [start for start in (rules.plan_start(usable, day) for day in [*orders, *extra_dates]) if start]
    end = usable[-1].day
    begin = min([*starts, end - timedelta(days=1)])
    for _attempt in range(2):
        before = _sales_revision()
        outflows, as_of = _fetch_outflows(principal, codes, begin, end)
        if _sales_revision() == before:
            return Context(token, usable, outflows, as_of, begin)
    raise InventoryApiError(SALES_UNAVAILABLE, code="service_unavailable", status=503)


def _range_start(
    plans: list[rules.Plan], usable: list[rules.Usable], anchor_dates: tuple[date, ...]
) -> date | None:
    """从已确认计划最早的起点开始；已结单计划的人工数落在范围内时，把范围提前到它的起点。"""
    dates = [plan.order_date for plan in plans if plan.status == "confirmed"] + list(anchor_dates)
    starts = [start for start in (rules.plan_start(usable, day) for day in dates) if start]
    if not starts:
        return None
    start = min(starts)
    closed = [
        (rules.plan_start(usable, plan.order_date), plan.override.through_date)
        for plan in plans if plan.status == "completed" and plan.override is not None
    ]
    moved = True
    while moved:
        moved = False
        for own_start, through in closed:
            if own_start and own_start < start and (through is None or through >= start):
                start, moved = own_start, True
    return start


def _sync_rows(model, existing: dict, wanted: dict, now: datetime) -> bool:
    """按键比对：多的删、少的加、变的改、一样的不动。返回是否写过。"""
    stale = [row.id for key, row in existing.items() if key not in wanted]
    if stale:
        model.objects.filter(id__in=stale).delete()
    created = [model(**values, computed_at=now) for key, values in wanted.items() if key not in existing]
    updated = 0
    for key, values in wanted.items():
        row = existing.get(key)
        if row is None or all(getattr(row, name) == value for name, value in values.items()):
            continue
        for name, value in values.items():
            setattr(row, name, value)
        row.computed_at = now
        row.save(update_fields=[*values, "computed_at"])
        updated += 1
    if created:
        model.objects.bulk_create(created, batch_size=1_000)
    return bool(stale or created or updated)


def _recalculate_product(context: Context, code: str, anchor_dates: tuple[date, ...] = ()) -> bool:
    with transaction.atomic():
        lock_active_authority()
        InventoryArrivalState.objects.get_or_create(
            warehouse=WAREHOUSE, product_code=code,
            defaults={"status": "no_baseline", "rule_version": "", "plans_digest": ""},
        )
        state = InventoryArrivalState.objects.select_for_update().get(warehouse=WAREHOUSE, product_code=code)
        # 拿到状态行的锁之后再读计划、人工记录和库存。
        plans = list(plan_queryset(*TRACKED_STATUSES).filter(product_code=code))
        overrides = active_overrides([plan.id for plan in plans])
        stock: dict[str, int] = defaultdict(int)
        for batch_id, quantity in InventoryStockLine.objects.filter(
            batch_id__in=[item.batch_id for item in context.usable], warehouse=WAREHOUSE, product_code=code
        ).values_list("batch_id", "on_hand_quantity"):
            stock[batch_id] += int(quantity)
        # 库存在取公共数据之后换过一版：不能把正在被替换的库存当成 0。
        if _stock_token() != context.token:
            raise InventoryApiError(IMPORT_RUNNING, code="import_running", status=409)

        inputs = [_rule_plan(plan, overrides.get(plan.id)) for plan in plans]
        start = _range_start(inputs, context.usable, anchor_dates)
        if start is not None and start < context.queried_from:
            raise InventoryApiError("计划在核算期间有变动，请重新计算", code="plans_changed", status=409)
        segments = rules.build_segments(
            context.usable, start, stock, context.outflows.get(code, {}), context.sales_as_of
        ) if start else []
        allocations = rules.allocate(inputs, segments, context.usable)[0] if segments else []
        now = timezone.now()
        changed = False

        if start:
            existing = {
                row.segment_end: row for row in InventoryArrivalSegment.objects.filter(
                    warehouse=WAREHOUSE, product_code=code, segment_end__gt=start)
            }
            wanted = {
                item.end: {
                    "warehouse": WAREHOUSE, "product_code": code, "segment_start": item.start,
                    "segment_end": item.end, "start_batch_id": item.start_batch_id,
                    "end_batch_id": item.end_batch_id, "opening_quantity": item.opening,
                    "closing_quantity": item.closing, "outbound_quantity": item.outbound,
                    "raw_quantity": item.raw, "received_quantity": item.received, "status": item.status,
                } for item in segments
            }
            changed |= _sync_rows(InventoryArrivalSegment, existing, wanted, now)

        live = {plan.id for plan in plans}
        existing = {
            (row.plan_id, row.source, row.source_key): row
            for row in PlanArrivalAllocation.objects.filter(product_code=code)
            # 范围之外的历史分摊保留；不再参与的计划（取消、退回草稿）一律清掉。
            if row.plan_id not in live or (start is not None and row.arrival_date >= start)
        }
        wanted = {}
        for item in allocations:
            segment = segments[item.segment_index]
            key = (item.plan_id, item.source, segment.end.isoformat())
            wanted[key] = {
                "plan_id": item.plan_id, "product_code": code, "source": item.source, "source_key": key[2],
                "arrival_date": segment.end - timedelta(days=1), "quantity": item.quantity,
            }
        changed |= _sync_rows(PlanArrivalAllocation, existing, wanted, now)

        covered = [item.end - timedelta(days=1) for item in segments if item.status == "ok"]
        state.status = (
            "no_baseline" if start is None
            else "waiting_sales" if any(item.status == "waiting_sales" for item in segments)
            else "ok"
        )
        state.rule_version = RULE_VERSION
        state.plans_digest = plans_digest(plans, overrides)
        state.covered_through = max(covered) if covered else None
        state.sales_as_of = context.sales_as_of
        state.error_code = ""
        state.computed_at = now
        state.save()
        return changed


def _mark_failed(code: str, error_code: str) -> None:
    with transaction.atomic():
        lock_active_authority()
        InventoryArrivalState.objects.update_or_create(
            warehouse=WAREHOUSE, product_code=code,
            defaults={
                "status": "failed", "error_code": error_code[:64], "computed_at": timezone.now(),
            },
            create_defaults={
                "status": "failed", "error_code": error_code[:64], "computed_at": timezone.now(),
                "rule_version": RULE_VERSION, "plans_digest": "",
            },
        )


def target_codes() -> list[str]:
    return sorted(set(plan_queryset("confirmed").values_list("product_code", flat=True)))


def _needs_calculation(codes: list[str]) -> list[str]:
    states = {
        item.product_code: item
        for item in InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
    }
    digests = _digests(codes)
    return [
        code for code in codes
        if (state := states.get(code)) is None or state.status == "failed"
        or state.rule_version != RULE_VERSION or state.plans_digest != digests[code]
    ]


def recalculate(
    principal: Principal, scope: str = "all", cursor: str = "", limit: int = DEFAULT_LIMIT, start: bool = False,
) -> dict[str, object]:
    """按货号分批推进，每个货品一个短事务。没点过“开始计算”时自动触发什么都不做。"""
    if not start and not InventoryArrivalState.objects.exists():
        return {"skipped": "not_started"}
    codes = target_codes()
    pending = [code for code in codes if code > cursor]
    if scope == "changed":
        pending = _needs_calculation(pending)
    batch = pending[:limit]
    changed = 0
    failed: list[dict[str, str]] = []
    context = _load_context(principal, batch) if batch else None
    for code in batch:
        try:
            changed += int(_recalculate_product(context, code))
        except InventoryApiError as error:
            if error.code == "import_running":
                raise
            failed.append({"productCode": code, "code": error.code})
            _mark_failed(code, error.code)
        except Exception:
            logger.exception("Arrival recalculation failed for a product")
            failed.append({"productCode": code, "code": "internal_error"})
            _mark_failed(code, "internal_error")
    return {
        "processed": len(batch),
        "changed": changed,
        "failed": failed,
        "nextCursor": batch[-1] if len(pending) > len(batch) else None,
        "total": len(codes),
    }


def _recalculate_after_action(principal: Principal, plan: ReplenishmentPlanItem) -> bool:
    """改数、结单提交后顺手重算这个货品；失败不影响已经完成的操作。"""
    if not InventoryArrivalState.objects.exists():
        return False
    try:
        dates = (effective_order_date(plan),)
        context = _load_context(principal, [plan.product_code], dates)
        _recalculate_product(context, plan.product_code, dates)
    except Exception:
        logger.exception("Arrival recalculation after a plan action failed")
        return False
    return True


# ───── 读取 ─────


def _override_payload(item: PlanArrivalOverride) -> dict[str, object]:
    return {
        "kind": item.kind,
        "receivedQuantity": int(item.received_quantity) if item.received_quantity is not None else None,
        "throughDate": item.through_date.isoformat() if item.through_date else None,
        "actor": item.actor,
        "reason": item.reason,
        "createdAt": item.created_at.isoformat(),
    }


def describe(plans: list[ReplenishmentPlanItem]) -> dict[str, dict[str, object]]:
    """每条计划的到货情况。页面、改数时的核对和清理清单都用这一份。"""
    tracked = [plan for plan in plans if is_tracked(plan.warehouse)]
    codes = sorted({plan.product_code for plan in tracked})
    ids = [plan.id for plan in plans]
    states = {
        item.product_code: item
        for item in InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
    }
    started = bool(states) or InventoryArrivalState.objects.exists()
    digests = _digests(codes) if codes else {}
    overrides = active_overrides(ids)
    allocations: dict[str, list[PlanArrivalAllocation]] = defaultdict(list)
    for row in PlanArrivalAllocation.objects.filter(plan_id__in=ids):
        allocations[row.plan_id].append(row)
    waiting: dict[str, date] = {}
    for code, end in InventoryArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code__in=codes, status="waiting_sales"
    ).values_list("product_code", "segment_end"):
        waiting[code] = max(end, waiting.get(code, end))
    first_day = first_usable_day() if tracked else None

    result: dict[str, dict[str, object]] = {}
    for plan in plans:
        state = states.get(plan.product_code)
        override = overrides.get(plan.id)
        rows = allocations.get(plan.id, [])
        estimated = sum(int(row.quantity) for row in rows if row.source == "estimated")
        manual = sum(int(row.quantity) for row in rows if row.source == "manual")
        closed = override if override is not None and override.kind == "close" else None
        order_date = effective_order_date(plan)
        received = None
        unbacked = 0
        if not is_tracked(plan.warehouse) or plan.status in {"draft", "cancelled"}:
            status = "not_supported"
        elif plan.status == "completed":
            status = "ok"
            if closed is not None and closed.received_quantity is not None:
                received = int(closed.received_quantity)
        else:
            if not started:
                status = "not_started"
            elif state is None:
                status = "stale"
            elif state.status == "failed":
                status = "failed"
            elif first_day is None or order_date < first_day:
                status = "no_baseline"
            elif state.rule_version != RULE_VERSION or state.plans_digest != digests[plan.product_code]:
                status = "stale"
            elif plan.product_code in waiting and waiting[plan.product_code] > order_date:
                status = "waiting_sales"
            else:
                status = "ok"
            known = status in {"ok", "waiting_sales"} or (status == "stale" and state is not None)
            # 人工填过的数是确定的，算不出时也照常显示。
            if known or override is not None:
                received = rules.received_total(plan.status, _rule_plan(plan, override).override, estimated)
        if received is not None and override is not None and override.received_quantity is not None and state:
            unbacked = max(0, int(override.received_quantity) - manual)
        if received is None:
            source = None
        elif override is not None:
            source = "mixed" if estimated else "manual"
        else:
            source = "estimated"
        outstanding = None
        if plan.status in {"completed", "cancelled"}:
            outstanding = 0
        elif received is not None:
            outstanding = max(0, int(plan.planned_quantity) - received)
        result[plan.id] = {
            "planId": plan.id,
            "calcStatus": status,
            "plannedQuantity": int(plan.planned_quantity),
            "receivedQuantity": received,
            "outstandingQuantity": outstanding,
            "cancelledQuantity": int(closed.cancelled_quantity) if closed else 0,
            "source": source,
            "lastArrivalDate": max((row.arrival_date for row in rows), default=None),
            "coveredThrough": state.covered_through if state else None,
            "salesAsOf": state.sales_as_of if state else None,
            "orderDateAssumed": plan.order_date is None,
            "unbackedQuantity": unbacked,
            "override": _override_payload(override) if override else None,
        }
        for key in ("lastArrivalDate", "coveredThrough", "salesAsOf"):
            value = result[plan.id][key]
            result[plan.id][key] = value.isoformat() if value else None
    return result


def received_now(plan: ReplenishmentPlanItem) -> int | None:
    """这一刻的已到数；没核算过或不核算的计划返回空。"""
    return describe([plan])[plan.id]["receivedQuantity"]


def _require_plan(plan_id: str) -> ReplenishmentPlanItem:
    plan = ReplenishmentPlanItem.objects.filter(id=plan_id).first()
    if plan is None:
        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
    return plan


def plans_view(plan_ids: list[str]) -> dict[str, object]:
    plans = list(ReplenishmentPlanItem.objects.filter(id__in=plan_ids))
    values = describe(plans)
    return {"items": [values[plan_id] for plan_id in plan_ids if plan_id in values]}


def latest_stock_in(product_codes: list[str]) -> dict[str, int]:
    """最新一份库存里广东仓的“入库申请”件数；没有这一列的货品不返回。只用来提醒人核对。"""
    from .guangdong import _stock

    _latest, rows = _stock(product_codes)
    return {
        code: int(row.stock_in_quantity)
        for code, row in rows.items() if row.stock_in_quantity is not None
    }


def detail(plan_id: str) -> dict[str, object]:
    plan = _require_plan(plan_id)
    segments: list[dict[str, object]] = []
    if is_tracked(plan.warehouse):
        rows = list(InventoryArrivalSegment.objects.filter(
            warehouse=WAREHOUSE, product_code=plan.product_code,
            segment_end__gt=effective_order_date(plan),
        ).order_by("segment_end"))
        shares: dict[str, dict[str, int]] = defaultdict(lambda: {"plan": 0, "others": 0})
        for allocation in PlanArrivalAllocation.objects.filter(product_code=plan.product_code):
            key = "plan" if allocation.plan_id == plan.id else "others"
            shares[allocation.source_key][key] += int(allocation.quantity)
        for row in rows:
            share = shares[row.segment_end.isoformat()]
            segments.append({
                "segmentStart": row.segment_start.isoformat(),
                "segmentEnd": row.segment_end.isoformat(),
                "status": row.status,
                "openingQuantity": int(row.opening_quantity),
                "closingQuantity": int(row.closing_quantity),
                "outboundQuantity": int(row.outbound_quantity),
                "rawQuantity": int(row.raw_quantity),
                "receivedQuantity": int(row.received_quantity),
                "planQuantity": share["plan"],
                "otherPlansQuantity": share["others"],
                "unallocatedQuantity": max(0, int(row.received_quantity) - share["plan"] - share["others"]),
            })
    return {
        "arrival": describe([plan])[plan.id],
        "latestStockIn": (
            latest_stock_in([plan.product_code]).get(plan.product_code) if is_tracked(plan.warehouse) else None
        ),
        "segments": segments,
        "history": [
            {
                **_override_payload(item),
                "previousReceived": (
                    int(item.previous_received) if item.previous_received is not None else None
                ),
                "cancelledQuantity": int(item.cancelled_quantity),
            }
            for item in PlanArrivalOverride.objects.filter(plan_id=plan.id).order_by("-created_at", "-id")[:50]
        ],
    }


def _unallocated(plans: list[ReplenishmentPlanItem]) -> int:
    """只数各货品当前计算范围内、没分给任何计划的到货。"""
    earliest: dict[str, date] = {}
    for plan in plans:
        day = effective_order_date(plan)
        earliest[plan.product_code] = min(day, earliest.get(plan.product_code, day))
    total = 0
    for code, end, received in InventoryArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code__in=list(earliest), status="ok"
    ).values_list("product_code", "segment_end", "received_quantity"):
        if end > earliest[code]:
            total += int(received)
    for code, arrived, quantity in PlanArrivalAllocation.objects.filter(
        product_code__in=list(earliest)
    ).values_list("product_code", "arrival_date", "quantity"):
        if arrived >= earliest[code]:
            total -= int(quantity)
    return max(0, total)


def summary() -> dict[str, object]:
    plans = list(plan_queryset("confirmed"))
    values = list(describe(plans).values())
    known = [item for item in values if item["receivedQuantity"] is not None]
    codes = {plan.product_code for plan in plans}
    return {
        "started": InventoryArrivalState.objects.exists(),
        "planCount": len(plans),
        "productCount": len(codes),
        "receivedQuantity": sum(item["receivedQuantity"] for item in known),
        "outstandingQuantity": sum(item["outstandingQuantity"] for item in known),
        "fullCount": sum(item["outstandingQuantity"] == 0 for item in known),
        "partialCount": sum(item["receivedQuantity"] > 0 and item["outstandingQuantity"] > 0 for item in known),
        "noneCount": sum(item["receivedQuantity"] == 0 and item["outstandingQuantity"] > 0 for item in known),
        "unknownCount": len(values) - len(known),
        "staleCount": sum(item["calcStatus"] == "stale" for item in values),
        "unallocatedQuantity": _unallocated(plans),
        "failedProducts": sorted(
            InventoryArrivalState.objects.filter(
                warehouse=WAREHOUSE, status="failed", product_code__in=codes
            ).values_list("product_code", flat=True)
        ),
        "coveredThrough": max((item["coveredThrough"] for item in values if item["coveredThrough"]), default=None),
        "salesAsOf": max((item["salesAsOf"] for item in values if item["salesAsOf"]), default=None),
    }


# ───── 改数和结单 ─────


def _lock_open_plan(plan_id: str) -> ReplenishmentPlanItem:
    plan = ReplenishmentPlanItem.objects.select_for_update().filter(id=plan_id).first()
    if plan is None:
        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
    if plan.status != "confirmed" or not is_tracked(plan.warehouse):
        raise InventoryApiError("只有广东仓已确认的计划可以改到货数或结单", code="plan_not_open", status=409)
    return plan


def _require_expected(current: int | None, expected: int | None) -> None:
    if current != expected:
        now = "算不出" if current is None else f"{current} 件"
        raise InventoryApiError(f"到货数刚有变化（现在是 {now}），请核对后再处理", code="arrival_changed", status=409)


def _require_quantity(plan: ReplenishmentPlanItem, value: int) -> None:
    if not 0 <= value <= int(plan.planned_quantity):
        raise InventoryApiError(f"receivedQuantity 必须是 0 到 {int(plan.planned_quantity)} 之间的整数")


def _require_date(plan: ReplenishmentPlanItem, value: date | None) -> date:
    if value is None or not effective_order_date(plan) <= value <= shanghai_today():
        raise InventoryApiError("throughDate 必须在下单日和今天之间")
    return value


def _require_reason(reason: str) -> str:
    if not reason:
        raise InventoryApiError("reason 不能为空")
    return reason


def _replace_override(plan: ReplenishmentPlanItem, **values: object) -> None:
    """只增加行；唯一的更新是把旧的生效行置为不生效。"""
    PlanArrivalOverride.objects.filter(plan_id=plan.id, active=True).update(active=False)
    PlanArrivalOverride.objects.create(
        plan_id=plan.id, planned_quantity=int(plan.planned_quantity), previous_status=plan.status, **values
    )


def _action_result(principal: Principal, plan: ReplenishmentPlanItem) -> dict[str, object]:
    recalculated = _recalculate_after_action(principal, plan)
    plan.refresh_from_db()
    return {"ok": True, "item": describe([plan])[plan.id], "recalculated": recalculated}


def set_received(
    principal: Principal, plan_id: str, received: int, through: date | None, reason: str, expected: int | None,
) -> dict[str, object]:
    with transaction.atomic():
        lock_active_authority()
        plan = _lock_open_plan(plan_id)
        _require_quantity(plan, received)
        through = _require_date(plan, through)
        reason = _require_reason(reason)
        current = describe([plan])[plan.id]["receivedQuantity"]
        _require_expected(current, expected)
        _replace_override(
            plan, kind="set", active=True, received_quantity=received, through_date=through,
            previous_received=current, next_status=plan.status, reason=reason, actor=principal.email,
        )
    return _action_result(principal, plan)


def clear_override(principal: Principal, plan_id: str, reason: str, expected: int | None) -> dict[str, object]:
    with transaction.atomic():
        lock_active_authority()
        plan = _lock_open_plan(plan_id)
        reason = _require_reason(reason)
        if not PlanArrivalOverride.objects.filter(plan_id=plan.id, active=True).exists():
            raise InventoryApiError("这条计划没有人工记录", code="conflict", status=409)
        current = describe([plan])[plan.id]["receivedQuantity"]
        _require_expected(current, expected)
        _replace_override(
            plan, kind="clear", active=False, previous_received=current, next_status=plan.status,
            reason=reason, actor=principal.email,
        )
    return _action_result(principal, plan)


def _through_for_system_number(item: dict[str, object]) -> date:
    """按系统数结单时占的货要和结单前一样：最近到货日，和已有人工记录的日期取较晚的。"""
    override = item["override"] or {}
    dates = [value for value in (item["lastArrivalDate"], override.get("throughDate")) if value]
    return date.fromisoformat(max(dates)) if dates else shanghai_today()


def close(
    principal: Principal, plan_id: str, received: int, through: date | None, reason: str, expected: int | None,
) -> dict[str, object]:
    from .plans import _apply_plan_update_locked

    with transaction.atomic():
        lock_active_authority()
        try:
            lock_stock_scope()
        except InventoryApiError as error:
            raise InventoryApiError("库存正在导入，请稍后再试", code="import_running", status=409) from error
        plan = _lock_open_plan(plan_id)
        _require_quantity(plan, received)
        item = describe([plan])[plan.id]
        current = item["receivedQuantity"]
        _require_expected(current, expected)
        if received == 0:
            through = None
        elif received != current:
            through = _require_date(plan, through)
            reason = _require_reason(reason)
        else:
            through = _through_for_system_number(item)
        status = "completed" if received else "cancelled"
        _replace_override(
            plan, kind="close", active=True, received_quantity=received, through_date=through,
            cancelled_quantity=int(plan.planned_quantity) - received, previous_received=current,
            next_status=status, reason=reason, actor=principal.email,
        )
        # 已经不等货了，广东仓监控不该继续标“跟进”；取消时由现有 start_cycle 清空。
        if status == "completed" and plan.guangdong_health:
            plan.guangdong_health = {**plan.guangdong_health, "active": False}
        _apply_plan_update_locked(plan, status, None, {})
    return _action_result(principal, plan)


def record_button_close(plan: ReplenishmentPlanItem) -> None:
    """旧的“完成”按钮也留一条结单记录。在改状态之前、同一事务内调用。"""
    item = describe([plan])[plan.id]
    current = item["receivedQuantity"]
    _replace_override(
        plan, kind="close", active=True, received_quantity=current,
        through_date=_through_for_system_number(item),
        cancelled_quantity=int(plan.planned_quantity) - current if current is not None else 0,
        previous_received=current, next_status="completed", reason=BUTTON_REASON, actor=BUTTON_ACTOR,
    )
