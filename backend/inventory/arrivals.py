"""到货核销：取数、重算、改数、读取，以及点“完成”时记到货数。计算规则在 arrival_rules。

加锁：重算只锁自己的“货品计算状态”行；点“完成”按 快照范围 → 计划行 → 人工记录 → 版本行。
到货数会影响在途扣减：结果有变化时在事务最后升库存版本，没变化不升。备货计划的任何字段都不改。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path

from django.db import transaction
from django.db.models import Count, Max, Min, Q
from django.utils import timezone

from sales.auth import Principal
from sales.consumers import execute_consumer_query, validate_consumer_request

from . import arrival_rules as rules
from . import plan_evidence
from .errors import InventoryApiError
from .models import (
    InventoryArrivalSegment,
    InventoryArrivalState,
    InventoryImportBatch,
    InventoryImportScopeHead,
    InventoryStockLine,
    PlanArrivalAllocation,
    PlanArrivalBaseline,
    PlanArrivalOverride,
    PlanEvent,
    ReplenishmentPlanItem,
)
from .query import _sales_revision, _warehouse_key
from .revisions import bump_revision
from .replenishment_health import lock_stock_scope
from .write_requests import lock_active_authority


logger = logging.getLogger(__name__)

WAREHOUSE = "广东仓"
RULE_VERSION = "v2"
DEFAULT_LIMIT = 20
MAX_LIMIT = 25
SALES_SPAN_DAYS = 366
LAG_DAYS = 2  # 库存算到的那天落后今天超过这么多天，单独说明
TRACKED_STATUSES = ("confirmed", "completed")
# 晚到第几天提一次；最后一次之后只计入总数。
LATE_REMINDER_DAYS = (1, 3, 7, 14, 21, 28)
LATE_LAST_DAY = 31
LATE_ITEM_LIMIT = 50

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


def participant_queryset():
    """参与分摊的计划：已确认、已完成，以及取消时算过到货或填过人工到货数的。"""
    counted = PlanArrivalOverride.objects.filter(
        Q(through_date__isnull=False) | Q(manual_through_date__isnull=False),
        active=True, kind="close", next_status="cancelled",
    ).values("plan_id")
    return plan_queryset(*TRACKED_STATUSES, "cancelled").filter(~Q(status="cancelled") | Q(id__in=counted))


def shanghai_today() -> date:
    return timezone.now().astimezone(rules.SHANGHAI).date()


def effective_order_date(plan: ReplenishmentPlanItem) -> date:
    return plan.order_date or plan.created_at.astimezone(rules.SHANGHAI).date()


def active_overrides(plan_ids: list[str]) -> dict[str, PlanArrivalOverride]:
    return {
        item.plan_id: item
        for item in PlanArrivalOverride.objects.filter(plan_id__in=plan_ids, active=True).defer("ledger")
    }


def plans_digest(
    plans: list[ReplenishmentPlanItem], overrides: dict[str, PlanArrivalOverride],
    baselines: dict[str, PlanArrivalBaseline],
) -> str:
    values = sorted(
        [plan.id, plan.status, effective_order_date(plan).isoformat(), int(plan.planned_quantity),
         baselines[plan.id].grace_until.isoformat() if plan.id in baselines else ""]
        for plan in plans
    )
    ids = sorted(overrides[plan.id].id for plan in plans if plan.id in overrides)
    return hashlib.sha256(json.dumps([values, ids], separators=(",", ":")).encode("utf-8")).hexdigest()


def _digests(codes: list[str]) -> dict[str, str]:
    grouped: dict[str, list[ReplenishmentPlanItem]] = defaultdict(list)
    for plan in participant_queryset().filter(product_code__in=codes):
        grouped[plan.product_code].append(plan)
    ids = [plan.id for plans in grouped.values() for plan in plans]
    overrides, baselines = active_overrides(ids), plan_evidence.baselines(ids)
    return {code: plans_digest(grouped.get(code, []), overrides, baselines) for code in codes}


def _rule_override(override: PlanArrivalOverride | None) -> rules.Override | None:
    if override is None or override.kind != "set":
        return None
    value = override.received_quantity
    return rules.Override(override.kind, int(value) if value is not None else None, override.through_date)


def _rule_plan(
    plan: ReplenishmentPlanItem, override: PlanArrivalOverride | None, baseline: PlanArrivalBaseline,
) -> rules.Plan:
    manual, closed_through = _rule_override(override), None
    closed_received = closed_recognized = 0
    uncounted_until = None
    if override is not None and override.kind == "close":
        closed_through = override.through_date
        closed_received = int(override.received_quantity or 0)
        closed_recognized = int(override.recognized_quantity or 0)
        if override.manual_quantity is not None:
            manual = rules.Override("set", int(override.manual_quantity), override.manual_through_date)
    if plan.status == "completed" and closed_through is None and manual is None:
        # 完成时间没有单独记，用最后修改时间当上限；有人工到货数的会按 T+3 等待期吸收，不标 uncounted。
        uncounted_until = plan.updated_at.astimezone(rules.SHANGHAI).date()
    return rules.Plan(
        plan.id, plan.status, effective_order_date(plan), plan.created_at,
        max(0, int(plan.planned_quantity)), manual, baseline.grace_until,
        closed_received, closed_recognized, closed_through, uncounted_until,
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


def _stock_head() -> dict[str, object] | None:
    # 读账号对这张表只有部分列的权限（没有 state_token、owner_token），整行读会被数据库拒绝。
    return InventoryImportScopeHead.objects.filter(dataset="stock").values(
        "status", "current_batch_id", "generation").first()


def _stock_mark(head: dict[str, object]) -> str:
    """库存换没换：每发布一份新库存，批次号和代数都会变。"""
    return f"{head['current_batch_id']}:{head['generation']}"


def _stock_token() -> str:
    head = _stock_head()
    if head is None or head["status"] != "ready":
        raise InventoryApiError(IMPORT_RUNNING, code="import_running", status=409)
    return _stock_mark(head)


def _source_token(stock_token: str, sales_revision: str) -> str:
    """这次计算用的是哪一版库存和销售。ERP 资料的版本不影响发货数，不算在内。"""
    value = f"{stock_token}|{sales_revision.split('/')[0]}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _current_source() -> str | None:
    head = _stock_head()
    return None if head is None else _source_token(_stock_mark(head), _sales_revision())


# ───── 重算 ─────


@dataclass(frozen=True)
class Context:
    token: str
    usable: list[rules.Usable]
    outflows: dict[str, dict[date, int]]
    sales_as_of: date | None
    queried_from: date | None
    source: str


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
        return Context(token, [], {}, None, None, _source_token(token, _sales_revision()))
    orders = [effective_order_date(plan) for plan in participant_queryset().filter(product_code__in=codes)]
    starts = [start for start in (rules.plan_start(usable, day) for day in [*orders, *extra_dates]) if start]
    end = usable[-1].day
    begin = min([*starts, end - timedelta(days=1)])
    for _attempt in range(2):
        before = _sales_revision()
        outflows, as_of = _fetch_outflows(principal, codes, begin, end)
        if _sales_revision() == before:
            return Context(token, usable, outflows, as_of, begin, _source_token(token, before))
    raise InventoryApiError(SALES_UNAVAILABLE, code="service_unavailable", status=503)


def _range_start(
    plans: list[rules.Plan], usable: list[rules.Usable], anchor_dates: tuple[date, ...]
) -> date | None:
    """从已确认计划最早的起点开始；已结束计划算过的段落在范围内时，把范围提前到它的起点。
    只剩已完成/已取消计划、且填过到货数还在 7 天提醒期内的货品也要继续算，才能看到晚入库的货。
    """
    anchor = usable[-1].day if usable else None
    recent_closed = [
        plan.order_date for plan in plans
        if plan.status != "confirmed" and plan.override is not None and plan.override.through_date is not None
        and (anchor is None or plan.override.through_date + timedelta(days=rules.UNSEEN_REMINDER_DAYS) >= anchor)
    ]
    dates = [plan.order_date for plan in plans if plan.status == "confirmed"] + recent_closed + list(anchor_dates)
    starts = [start for start in (rules.plan_start(usable, day) for day in dates) if start]
    if not starts:
        return None
    start = min(starts)
    closed = [
        (rules.plan_start(usable, plan.order_date), plan.closed_through)
        for plan in plans if plan.status != "confirmed" and plan.closed_through is not None
    ]
    moved = True
    while moved:
        moved = False
        for own_start, through in closed:
            if own_start and own_start < start and through >= start:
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


def _sync_allocations(
    code: str, entries: dict[date, list[rules.Entry]], live: set[str], start: date | None, now: datetime,
) -> bool:
    existing = {
        (row.plan_id, row.source, row.source_key): row
        for row in PlanArrivalAllocation.objects.filter(product_code=code)
        # 范围之外的历史分摊保留；不再参与的计划（取消、退回草稿）一律清掉。
        if row.plan_id not in live or (start is not None and row.arrival_date >= start)
    }
    wanted = {}
    for end, items in entries.items():
        if start is None or end - timedelta(days=1) < start:
            continue
        for item in items:
            if item.plan_id not in live:
                continue
            key = (item.plan_id, item.source, end.isoformat())
            wanted[key] = {
                "plan_id": item.plan_id, "product_code": code, "source": item.source, "source_key": key[2],
                "arrival_date": end - timedelta(days=1), "quantity": item.quantity,
                "basis": item.basis, "uncertain": bool(item.doubts), "doubts": item.doubts,
            }
    return _sync_rows(PlanArrivalAllocation, existing, wanted, now)


def _stored_entries(code: str) -> dict[date, list[rules.Entry]]:
    result: dict[date, list[rules.Entry]] = defaultdict(list)
    for row in PlanArrivalAllocation.objects.filter(product_code=code).order_by("source_key", "plan_id", "source"):
        result[date.fromisoformat(row.source_key)].append(rules.Entry(
            row.plan_id, row.source, int(row.quantity), row.basis, row.doubts))
    return dict(result)


def _stored_segments(code: str, start: date | None = None) -> list[rules.Segment]:
    """按上次算出的段还原，定分摊时不用再查销售。"""
    query = InventoryArrivalSegment.objects.filter(warehouse=WAREHOUSE, product_code=code)
    if start is not None:
        query = query.filter(segment_start__gte=start)
    result: list[rules.Segment] = []
    for row in query.order_by("segment_end"):
        received = int(row.received_quantity)
        result.append(rules.Segment(
            row.segment_start, row.segment_end, row.start_batch_id, row.end_batch_id,
            int(row.opening_quantity), int(row.closing_quantity), int(row.outbound_quantity),
            int(row.raw_quantity), received, row.status,
            rules.looks_returned(result, row.segment_end, received),
        ))
    return result


def _ledger_json(ledger: rules.Ledger) -> dict[str, object]:
    return {
        "held": sorted(ledger.held),
        "blocks": [[
            block.start.isoformat(), block.end.isoformat(), block.received,
            [[item.plan_id, item.source, item.quantity, item.basis, item.doubts] for item in block.entries],
        ] for block in ledger.blocks],
    }


def _load_ledger(code: str) -> rules.Ledger:
    """这个货品最后一次定下的分摊。记在那次的人工记录上，只增不改。"""
    value = PlanArrivalOverride.objects.filter(
        plan_id__in=ReplenishmentPlanItem.objects.filter(product_code=code).values("id"), ledger__isnull=False,
    ).order_by("-id").values_list("ledger", flat=True).first()
    if not value:
        return rules.NO_LEDGER
    return rules.Ledger(tuple(
        rules.Block(
            date.fromisoformat(start), date.fromisoformat(end), int(received),
            tuple(rules.Entry(*item) for item in entries),
        ) for start, end, received, entries in value["blocks"]
    ), frozenset(value["held"]), sealed=True)


def _freeze(code: str, held: set[str] | list[str], cleared: str = "") -> dict[str, object]:
    """把当时的分摊定下来。

    白天手工重导会让最后一天的段暂时消失，到第二天零点才回来。上次定在那几段里的人工数和已结束计划的数
    要接着留着，不然段回来时，已经确认过的货会当成新到的再加一次。cleared 是刚恢复自动的那条，不留。
    """
    segments = _stored_segments(code)
    ledger = rules.freeze(segments, _stored_entries(code), held)
    last = max((item.end for item in segments), default=None)
    closed = set(participant_queryset().filter(product_code=code).exclude(status="confirmed").values_list("id", flat=True))
    gone = tuple(
        replace(block, entries=tuple(
            item for item in block.entries
            if item.plan_id != cleared and (item.source == "manual" or item.plan_id in closed)))
        for block in _load_ledger(code).blocks if last is None or block.start >= last)
    return _ledger_json(replace(ledger, blocks=ledger.blocks + gone))


def _recalculate_product(context: Context, code: str, anchor_dates: tuple[date, ...] = ()) -> bool:
    with transaction.atomic():
        lock_active_authority()
        InventoryArrivalState.objects.get_or_create(
            warehouse=WAREHOUSE, product_code=code,
            defaults={"status": "no_baseline", "rule_version": "", "plans_digest": ""},
        )
        state = InventoryArrivalState.objects.select_for_update().get(warehouse=WAREHOUSE, product_code=code)
        previous_status, previous_overrides = state.status, list(state.override_ids)
        # 拿到状态行的锁之后再读计划、人工记录和库存。
        plans = list(participant_queryset().filter(product_code=code))
        overrides = active_overrides([plan.id for plan in plans])
        stock: dict[str, int] = defaultdict(int)
        for batch_id, quantity in InventoryStockLine.objects.filter(
            batch_id__in=[item.batch_id for item in context.usable], warehouse=WAREHOUSE, product_code=code
        ).values_list("batch_id", "on_hand_quantity"):
            stock[batch_id] += int(quantity)
        # 库存在取公共数据之后换过一版：不能把正在被替换的库存当成 0。
        if _stock_token() != context.token:
            raise InventoryApiError(IMPORT_RUNNING, code="import_running", status=409)

        # 改到货数、完成、取消时定下的分摊，重算照原样用。
        ledger = _load_ledger(code)
        # 缺应到日和门槛记录的计划在这里补上，只写记录表，不改计划。
        baselines = plan_evidence.ensure_baseline(plans)
        inputs = [_rule_plan(plan, overrides.get(plan.id), baselines[plan.id]) for plan in plans]
        start = _range_start(inputs, context.usable, anchor_dates)
        if start is not None and start < context.queried_from:
            raise InventoryApiError("计划在核算期间有变动，请重新计算", code="plans_changed", status=409)
        segments = rules.build_segments(
            context.usable, start, stock, context.outflows.get(code, {}), context.sales_as_of
        ) if start else []
        allocations = rules.allocate(inputs, segments, context.usable, ledger)[0] if segments else []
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

        changed |= _sync_allocations(
            code, rules.by_segment_end(allocations, segments), {plan.id for plan in plans}, start, now)

        covered = [item.end - timedelta(days=1) for item in segments if item.status == "ok"]
        state.status = (
            "no_baseline" if start is None
            else "waiting_sales" if any(item.status == "waiting_sales" for item in segments)
            else "ok"
        )
        state.rule_version = RULE_VERSION
        state.plans_digest = plans_digest(plans, overrides, baselines)
        state.plan_ids = sorted(plan.id for plan in plans)
        state.override_ids = sorted(item.id for item in overrides.values())
        state.source_token = context.source
        state.covered_through = max(covered) if covered else None
        state.sales_as_of = context.sales_as_of
        state.error_code = ""
        state.computed_at = now
        state.save()
        # 从算失败恢复、人工记录刚算进去时，分摊行没变，页面和总览读到的数也会变。
        if changed or previous_status == "failed" or previous_overrides != state.override_ids:
            _bump(code)
        return changed


def _bump(code: str) -> None:
    """总览按库存版本缓存。放在事务最后：所有写库存的地方都是最后才锁版本行。"""
    bump_revision({"kind": "arrival_figures", "productCode": code})


def _mark_failed(code: str, error_code: str) -> None:
    with transaction.atomic():
        lock_active_authority()
        was_failed = InventoryArrivalState.objects.select_for_update().filter(
            warehouse=WAREHOUSE, product_code=code, status="failed").exists()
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
        if not was_failed:
            _bump(code)


def _recent_closed_manual_codes() -> set[str]:
    """只剩已完成/已取消计划、但人工到货日后 7 天内的货品，继续重算以发现晚入库的货。"""
    from .plan_supply import stock_day

    today = shanghai_today()
    latest = stock_day()
    anchor = min(today, latest) if latest is not None else today
    cutoff = anchor - timedelta(days=rules.UNSEEN_REMINDER_DAYS)
    ids = PlanArrivalOverride.objects.filter(
        active=True, kind="close", manual_quantity__isnull=False, manual_through_date__gte=cutoff,
    ).values("plan_id")
    return set(
        participant_queryset().filter(id__in=ids).exclude(status="confirmed").values_list("product_code", flat=True)
    )


def target_codes() -> list[str]:
    codes = set(plan_queryset("confirmed").values_list("product_code", flat=True))
    codes.update(_recent_closed_manual_codes())
    return sorted(codes)


def _needs_calculation(codes: list[str]) -> list[str]:
    states = {
        item.product_code: item
        for item in InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
    }
    digests = _digests(codes)
    source = _current_source()
    return [
        code for code in codes
        if (state := states.get(code)) is None or state.status == "failed"
        or state.rule_version != RULE_VERSION or state.plans_digest != digests[code]
        or state.source_token != source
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


def refresh_before_closing(principal: Principal, plan_id: str) -> None:
    """点“完成”“取消”记数之前，到货数待重算就先算一次。要在改状态的事务之外调用。"""
    plan = ReplenishmentPlanItem.objects.filter(id=plan_id, status="confirmed").first()
    if plan is None or not is_tracked(plan.warehouse):
        return
    try:
        needed = (describe([plan])[plan.id]["calcStatus"] in {"stale", "failed"}
                  or _source_changed(plan.product_code))
    except Exception:
        logger.exception("Arrival freshness check before closing failed")
        return
    if needed:
        _recalculate_after_action(principal, plan)


def refresh_many_before_closing(principal: Principal, plans: list[ReplenishmentPlanItem]) -> None:
    """批量取消/结单前按需刷新到货数：去重货号并按每批 25 个共用上下文，异常记录日志不阻断。"""
    tracked = [plan for plan in plans if plan.status == "confirmed" and is_tracked(plan.warehouse)]
    if not tracked or not InventoryArrivalState.objects.exists():
        return
    try:
        described = describe(tracked)
        codes = list(dict.fromkeys(plan.product_code for plan in tracked))
        source = _current_source()
        tokens = dict(
            InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
            .values_list("product_code", "source_token")
        )
        stale_codes: list[str] = []
        dates_by_code: dict[str, list[date]] = defaultdict(list)
        seen_stale: set[str] = set()
        for plan in tracked:
            code = plan.product_code
            dates_by_code[code].append(effective_order_date(plan))
            token = tokens.get(code)
            needed = (
                described[plan.id]["calcStatus"] in {"stale", "failed"}
                or (token is not None and token != source)
            )
            if needed and code not in seen_stale:
                seen_stale.add(code)
                stale_codes.append(code)
    except Exception:
        logger.exception("Arrival batch freshness check before closing failed")
        return
    for start in range(0, len(stale_codes), MAX_LIMIT):
        batch = stale_codes[start:start + MAX_LIMIT]
        extra_dates = tuple(d for code in batch for d in dates_by_code[code])
        try:
            context = _load_context(principal, batch, extra_dates)
        except Exception:
            logger.exception("Arrival batch context load before closing failed")
            continue
        for code in batch:
            try:
                _recalculate_product(context, code, tuple(dates_by_code[code]))
            except Exception:
                logger.exception("Arrival batch recalculation before closing failed for a product")


def _source_changed(product_code: str) -> bool:
    """这个货品上次计算之后，库存或销售换过。状态看不出这一点，结束时记数要单独比。"""
    token = InventoryArrivalState.objects.filter(
        warehouse=WAREHOUSE, product_code=product_code).values_list("source_token", flat=True).first()
    return token is not None and token != _current_source()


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
    # 结束记录的 through_date 是分摊截止点，不是到货日期；对外只给人填的那个日期。
    through = item.manual_through_date if item.kind == "close" else item.through_date
    return {
        "kind": item.kind,
        "receivedQuantity": int(item.received_quantity) if item.received_quantity is not None else None,
        "throughDate": through.isoformat() if through else None,
        "actor": item.actor,
        "reason": item.reason,
        "createdAt": item.created_at.isoformat(),
    }


DOUBT_ORDER = ("waiting", "rebound", "uncounted", "crosses")
# 推算原因的说法，页面和钉钉晚到消息共用这一份。
DOUBT_NOTES = json.loads(
    (Path(__file__).resolve().parents[2] / "config" / "arrival-doubt-notes.json").read_text(encoding="utf-8"))


def _doubts(rows: list[PlanArrivalAllocation]) -> list[str]:
    """这些分摊为什么是推算，按页面要先说的顺序。"""
    found = {name for row in rows for name in row.doubts.split(",")}
    return [name for name in DOUBT_ORDER if name in found]


def _with_maybe(doubts: list[str], maybe: int) -> list[str]:
    """可能还有货算给了别人时补上这一条原因。排第一的就是列表和消息里写的那个。"""
    return ["waiting", *doubts] if maybe > 0 and "waiting" not in doubts else doubts


def describe(plans: list[ReplenishmentPlanItem]) -> dict[str, dict[str, object]]:
    """每条计划的到货数。页面、改数时的核对和点“完成”时记数都用这一份。"""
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
    starts = {
        (code, end - timedelta(days=1)): start for code, start, end in InventoryArrivalSegment.objects.filter(
            warehouse=WAREHOUSE, product_code__in=codes
        ).values_list("product_code", "segment_start", "segment_end")
    }
    today = shanghai_today()

    result: dict[str, dict[str, object]] = {}
    for plan in plans:
        state = states.get(plan.product_code)
        override = overrides.get(plan.id)
        rows = allocations.get(plan.id, [])
        # 改数之后还没重算成功：旧分摊是按改数前算的，和人工数相加会把同一批货记两遍。
        outdated = (override is not None and override.kind == "set"
                    and (state is None or override.id not in state.override_ids))
        if outdated:
            rows = []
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
            elif (today - (state.covered_through or order_date)).days > LAG_DAYS:
                status = "lagging"
            else:
                status = "ok"
            # 上次计算没包含这条（刚建、刚确认）就是没算过，不能当成到了 0 件。
            known = status in {"ok", "waiting_sales", "lagging"} or (
                status == "stale" and state is not None and plan.id in state.plan_ids)
            # 人工填过的数是确定的，算不出时也照常显示。
            if known or override is not None:
                received = rules.received_total(plan.status, _rule_override(override), estimated)
        if received is not None:
            received = min(received, int(plan.planned_quantity))
        if (received is not None and override is not None and override.received_quantity is not None
                and state and not outdated):
            backed = manual if closed is None else closed.recognized_quantity
            unbacked = max(0, int(override.received_quantity) - int(backed)) if backed is not None else 0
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
            # 缺了几天快照时只知道货在这几天里到的：这是最早可能的那天。
            "lastArrivalFrom": None,
            "recognizedNow": None,
            "doubts": _doubts(rows),
            "coveredThrough": state.covered_through if state else None,
            "salesAsOf": state.sales_as_of if state else None,
            "orderDateAssumed": plan.order_date is None,
            "unbackedQuantity": unbacked,
            "override": _override_payload(override) if override else None,
        }
        last = result[plan.id]["lastArrivalDate"]
        if last:
            result[plan.id]["lastArrivalFrom"] = starts.get((plan.product_code, last), last)
        # 结束时记的件数不改；现在库存对不上那么多时另外说明。
        if closed is not None and closed.recognized_quantity is not None:
            now_counted = estimated + manual
            if now_counted < closed.recognized_quantity:
                result[plan.id]["recognizedNow"] = now_counted
        for key in ("lastArrivalDate", "lastArrivalFrom", "coveredThrough", "salesAsOf"):
            value = result[plan.id][key]
            result[plan.id][key] = value.isoformat() if value else None
    return result


def _known_through(value: dict[str, object]) -> date | None:
    """这条的到货数算到哪天：系统算到的和人工数算到的取靠后的。晚到、超期都按它判断，不按今天。"""
    through = (value["override"] or {}).get("throughDate")
    days = [date.fromisoformat(item) for item in (value["coveredThrough"], through) if item]
    return max(days, default=None)


def overdue_plan_ids() -> list[str]:
    """超期未到：广东仓、已确认、数算到的那天过了门槛日、未到数大于 0。和页面用同一份计算。"""
    past = dict(PlanArrivalBaseline.objects.filter(
        grace_until__lt=shanghai_today()).values_list("plan_id", "grace_until"))
    plans = list(plan_queryset("confirmed").filter(id__in=list(past)))
    return [
        plan_id for plan_id, value in describe(plans).items()
        if value["outstandingQuantity"] and (known := _known_through(value)) and known > past[plan_id]
    ]


def _require_plan(plan_id: str) -> ReplenishmentPlanItem:
    plan = ReplenishmentPlanItem.objects.filter(id=plan_id).first()
    if plan is None:
        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
    return plan


def _group_notifications(plan_ids: set[str]) -> dict[str, dict[str, object]]:
    """每条计划最近一次送达的群通知。"""
    result: dict[str, dict[str, object]] = {}
    for row in plan_evidence.delivered_groups():
        for plan_id in row["plan_ids"] or []:
            if plan_id in plan_ids:
                result.setdefault(plan_id, row)
    return result


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value else None


def _evidence(
    plan: ReplenishmentPlanItem, cancelled: PlanEvent | None, group: dict[str, object] | None,
) -> dict[str, object]:
    """只放系统记下来的内容，没有的一律为空，不推测。"""
    return {
        "createdBy": plan.created_by or None,
        "createdAt": _iso(plan.created_at),
        "updatedAt": _iso(plan.updated_at),
        "orderDate": _iso(plan.order_date),
        "buyer": plan.buyer or None,
        "supplier": plan.supplier or None,
        "dingtalkSyncedAt": _iso(plan.dingtalk_synced_at),
        "dingtalkSyncedBy": plan.dingtalk_synced_by or None,
        "groupNotifiedAt": _iso(group["delivered_at"]) if group else None,
        "groupName": group["target_group_name"] if group else None,
        "groupNotifiedBy": group["claimed_by"] if group else None,
        "cancelledBy": (cancelled.actor or None) if cancelled else None,
        "cancelledAt": _iso(cancelled.created_at) if cancelled else None,
        "cancelReason": (cancelled.reason or None) if cancelled else None,
        "receivedAtCancel": cancelled.received_quantity if cancelled else None,
    }


def _maybe_more(plans: list[ReplenishmentPlanItem], values: dict[str, dict[str, object]]) -> dict[str, int]:
    """可能也是这条、但算给了别人的件数：没到齐的旧单不能让页面像在下结论说没到。"""
    open_plans = [plan for plan in plans if values[plan.id]["outstandingQuantity"]]
    if not open_plans:
        return {}
    codes = {plan.product_code for plan in open_plans}
    doubtful: dict[str, list[tuple[str, date, str, int]]] = defaultdict(list)
    # 只有“别的计划在等”造成的推算，那些货才可能是这条的。
    for code, plan_id, arrived, key, quantity in PlanArrivalAllocation.objects.filter(
        product_code__in=codes, uncertain=True, doubts__contains="waiting"
    ).values_list("product_code", "plan_id", "arrival_date", "source_key", "quantity"):
        doubtful[code].append((plan_id, arrived, key, int(quantity)))
    starts = {
        (code, end.isoformat()): begin for code, begin, end in InventoryArrivalSegment.objects.filter(
            warehouse=WAREHOUSE, product_code__in=codes
        ).values_list("product_code", "segment_start", "segment_end")
    }
    result: dict[str, int] = {}
    for plan in open_plans:
        ordered = effective_order_date(plan)
        through = (values[plan.id]["override"] or {}).get("throughDate")
        confirmed_until = date.fromisoformat(through) if through else None
        total = sum(
            quantity for plan_id, arrived, key, quantity in doubtful.get(plan.product_code, [])
            if plan_id != plan.id and arrived >= ordered
            and (confirmed_until is None or starts.get((plan.product_code, key), arrived) > confirmed_until)
        )
        result[plan.id] = min(total, int(values[plan.id]["outstandingQuantity"]))
    return result


def _progress(value: dict[str, object], due: date | None, grace: date | None) -> tuple[str | None, int | None]:
    received, outstanding = value["receivedQuantity"], value["outstandingQuantity"]
    if received is None:
        return None, None
    late = None
    if outstanding == 0:
        progress = "arrived"
        # 晚几天只按库存里认到的到货日算；人工数算到哪天不是到货日。有没对上到货的部分就不算。
        arrived = value["lastArrivalFrom"]
        if due and arrived and not value["unbackedQuantity"] and received >= value["plannedQuantity"]:
            late = (date.fromisoformat(arrived) - due).days
    else:
        known = _known_through(value)
        progress = (
            "overdue" if grace and known and known > grace
            else "late" if due and known and known > due else "waiting"
        )
        if due and known:
            late = (known - due).days
    return progress, late if late and late > 0 else None


def present(plans: list[ReplenishmentPlanItem]) -> dict[str, dict[str, object]]:
    """页面要的全部字段：到货数、应到日和门槛、是否推算、凭据。"""
    values = describe(plans)
    ids = [plan.id for plan in plans]
    baselines = plan_evidence.baselines(ids)
    cancelled = {
        event.plan_id: event
        for event in PlanEvent.objects.filter(plan_id__in=ids, action="cancelled").order_by("created_at", "id")
    }
    groups = _group_notifications(set(ids))
    maybe = _maybe_more(plans, values)
    for plan in plans:
        value, baseline = values[plan.id], baselines.get(plan.id)
        due = baseline.due_date if baseline else None
        grace = baseline.grace_until if baseline else None
        progress, late_days = _progress(value, due, grace) if plan.status != "cancelled" else (None, None)
        value["doubts"] = _with_maybe(value["doubts"], maybe.get(plan.id, 0))
        value.update({
            "uncertain": bool(value["doubts"]),
            "maybeMoreQuantity": maybe.get(plan.id, 0),
            "dueDate": _iso(due),
            "dueSource": (baseline.due_source or None) if baseline else None,
            "leadDays": baseline.lead_days if baseline else None,
            "leadSetAt": _iso(baseline.lead_set_at) if baseline else None,
            "graceUntil": _iso(grace),
            "progress": progress,
            "lateDays": late_days,
            "evidence": _evidence(plan, cancelled.get(plan.id), groups.get(plan.id)),
        })
    return values


def plans_view(plan_ids: list[str]) -> dict[str, object]:
    plans = list(ReplenishmentPlanItem.objects.filter(id__in=plan_ids))
    values = present(plans)
    return {"items": [values[plan_id] for plan_id in plan_ids if plan_id in values]}


def latest_stock_in(product_codes: list[str]) -> dict[str, int]:
    """最新一份库存里广东仓的“入库申请”件数；没有这一列的货品不返回。只用来提醒人核对。"""
    from .guangdong import _stock

    _latest, rows = _stock(product_codes)
    return {
        code: int(row.stock_in_quantity)
        for code, row in rows.items() if row.stock_in_quantity is not None
    }


def _segments_for(plan: ReplenishmentPlanItem) -> list[dict[str, object]]:
    rows = list(InventoryArrivalSegment.objects.filter(
        warehouse=WAREHOUSE, product_code=plan.product_code, segment_end__gt=effective_order_date(plan),
    ).order_by("segment_end"))
    allocations: dict[str, list[PlanArrivalAllocation]] = defaultdict(list)
    for item in PlanArrivalAllocation.objects.filter(product_code=plan.product_code):
        allocations[item.source_key].append(item)
    other_ids = {item.plan_id for items in allocations.values() for item in items if item.plan_id != plan.id}
    others = {item.id: item for item in ReplenishmentPlanItem.objects.filter(id__in=other_ids)}
    segments = []
    for row in rows:
        items = allocations.get(row.segment_end.isoformat(), [])
        mine = [item for item in items if item.plan_id == plan.id]
        segments.append({
            "segmentStart": row.segment_start.isoformat(),
            "segmentEnd": row.segment_end.isoformat(),
            "status": row.status,
            "openingQuantity": int(row.opening_quantity),
            "closingQuantity": int(row.closing_quantity),
            "outboundQuantity": int(row.outbound_quantity),
            "rawQuantity": int(row.raw_quantity),
            "receivedQuantity": int(row.received_quantity),
            "planQuantity": sum(int(item.quantity) for item in mine),
            "basis": mine[0].basis if mine else None,
            "uncertain": any(item.uncertain for item in items),
            "doubts": _doubts(mine),
            "others": [
                {
                    "planId": item.plan_id,
                    "orderDate": _iso(effective_order_date(others[item.plan_id])) if item.plan_id in others else None,
                    "quantity": int(item.quantity),
                    "maybe": "waiting" in item.doubts,
                }
                for item in items if item.plan_id != plan.id
            ],
            "unallocatedQuantity": max(0, int(row.received_quantity) - sum(int(item.quantity) for item in items)),
        })
    return segments


def detail(plan_id: str) -> dict[str, object]:
    plan = _require_plan(plan_id)
    tracked = is_tracked(plan.warehouse)
    return {
        "arrival": present([plan])[plan.id],
        "latestStockIn": latest_stock_in([plan.product_code]).get(plan.product_code) if tracked else None,
        "segments": _segments_for(plan) if tracked else [],
        "timeline": plan_evidence.timeline(plan.id),
    }


def summary() -> dict[str, object]:
    """列表表头用：算过没有、算了几个、哪些失败、库存和销售最早算到哪天、几个落后。"""
    codes = target_codes()
    states = InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code__in=codes)
    done = states.exclude(status="failed").filter(rule_version=RULE_VERSION)
    covered = done.aggregate(covered=Min("covered_through"), sales=Min("sales_as_of"))
    ordered: dict[str, date] = {}
    for plan in participant_queryset().filter(product_code__in=codes).only("product_code", "order_date", "created_at"):
        day = effective_order_date(plan)
        ordered[plan.product_code] = min(day, ordered.get(plan.product_code, day))
    today, source = shanghai_today(), _current_source()
    rows = list(done.values_list("product_code", "covered_through", "source_token"))
    return {
        "started": InventoryArrivalState.objects.exists(),
        "productCount": len(codes),
        "calculatedCount": len(rows),
        "failedProducts": sorted(states.filter(status="failed").values_list("product_code", flat=True)),
        "coveredThrough": _iso(covered["covered"]),
        "salesAsOf": _iso(covered["sales"]),
        "laggingCount": sum(
            (today - base).days > LAG_DAYS
            for code, through, _ in rows
            if (base := through or ordered.get(code)) is not None
        ),
        "outdatedCount": sum(token != source for _code, _through, token in rows),
    }


def late(day: date) -> dict[str, object]:
    """过了计划上填的预计到货日还没到齐的广东仓计划。

    total 是全部条数，items 只给 day 这天该提的，晚得久的在前。数还没算到预计到货日的不算晚到。
    同货品有计划变动、还没重算时（stale），上次核算包含、库存数据没落后的照样提。
    """
    plans = list(plan_queryset("confirmed").filter(expected_arrival_date__lt=day))
    values = describe(plans)
    states = {
        item.product_code: item for item in InventoryArrivalState.objects.filter(
            warehouse=WAREHOUSE, product_code__in={plan.product_code for plan in plans})
    }
    today = shanghai_today()
    waiting = []
    for plan in plans:
        value = values[plan.id]
        known = _known_through(value)
        state = states.get(plan.product_code)
        counted = value["calcStatus"] in {"ok", "waiting_sales"} or (
            value["calcStatus"] == "stale" and state is not None and plan.id in state.plan_ids
            and state.covered_through is not None and (today - state.covered_through).days <= LAG_DAYS)
        if (counted and value["outstandingQuantity"]
                and known and known >= plan.expected_arrival_date):
            waiting.append(plan)
    maybe = _maybe_more(plans, values)
    due = []
    for plan in waiting:
        days = (day - plan.expected_arrival_date).days
        if days in LATE_REMINDER_DAYS or days == LATE_LAST_DAY:
            value = values[plan.id]
            doubts = _with_maybe(value["doubts"], maybe.get(plan.id, 0))
            due.append({
                "planId": plan.id,
                "productCode": plan.product_code,
                "productName": plan.product_name,
                "plannedQuantity": value["plannedQuantity"],
                "receivedQuantity": value["receivedQuantity"],
                "outstandingQuantity": value["outstandingQuantity"],
                "expectedArrivalDate": plan.expected_arrival_date.isoformat(),
                "daysLate": days,
                "lastReminder": days == LATE_LAST_DAY,
                "buyer": plan.buyer.strip(),
                "uncertain": bool(doubts),
                "doubtNote": DOUBT_NOTES[doubts[0]] if doubts else "",
                "coveredThrough": _known_through(value).isoformat(),
            })
    due.sort(key=lambda item: (-item["daysLate"], item["productCode"], item["planId"]))
    return {"date": day.isoformat(), "total": len(waiting), "dueCount": len(due), "items": due[:LATE_ITEM_LIMIT]}


# ───── 改到货数、点“完成”时记数 ─────


def _lock_open_plan(plan_id: str) -> ReplenishmentPlanItem:
    plan = ReplenishmentPlanItem.objects.select_for_update().filter(id=plan_id).first()
    if plan is None:
        raise InventoryApiError("备货计划不存在", code="not_found", status=404)
    if plan.status != "confirmed" or not is_tracked(plan.warehouse):
        raise InventoryApiError("只有广东仓已确认的计划可以改到货数", code="plan_not_open", status=409)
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
    return {"ok": True, "item": present([plan])[plan.id], "recalculated": recalculated}


def _fix_allocations(
    plan: ReplenishmentPlanItem, previous: PlanArrivalOverride | None, override: rules.Override | None,
    same_number: bool, earlier: bool = False,
) -> dict[str, object] | None:
    """改到货数、恢复自动时，当场把分摊改好并定下来，返回要记在这次人工记录上的内容。

    在改人工记录的同一事务里做，用上次算出的段，所以销售暂时读不到也不影响。从没算过的返回空。
    """
    code = plan.product_code
    state = InventoryArrivalState.objects.select_for_update().filter(
        warehouse=WAREHOUSE, product_code=code).first()
    if state is None:
        return None
    plans = list(participant_queryset().filter(product_code=code))
    live = {item.id for item in plans}
    entries = _stored_entries(code)
    usable = load_usable()
    baselines = plan_evidence.ensure_baseline(plans)
    overrides = active_overrides([item.id for item in plans])
    inputs = [_rule_plan(item, overrides.get(item.id), baselines[item.id]) for item in plans]
    inputs = [replace(item, override=override) if item.id == plan.id else item for item in inputs]
    start = _range_start(inputs, usable, ())
    if same_number and earlier and start is not None:
        entries = rules.confirm_earlier(inputs, _stored_segments(code, start), usable, entries, plan.id)
    elif same_number:
        entries = rules.confirm_same(entries, plan.id)
    elif start is not None:
        before = _rule_plan(plan, previous, baselines[plan.id]).override
        entries = rules.restate(inputs, _stored_segments(code, start), usable, entries, plan.id, before)
    _sync_allocations(code, entries, live, start, timezone.now())
    # 只定下算过的计划。刚确认还没算过的不能进名单，否则这些段里早到的货永远轮不到它。
    return _freeze(code, live & set(state.plan_ids), plan.id if override is None else "")


def _count_override(plan: ReplenishmentPlanItem) -> None:
    """分摊已经按这条人工记录改过了，读取时不用再当成“按改数前算的”。"""
    current = active_overrides([plan.id]).get(plan.id)
    state = InventoryArrivalState.objects.filter(warehouse=WAREHOUSE, product_code=plan.product_code).first()
    if current is not None and state is not None:
        state.override_ids = sorted({*state.override_ids, current.id})
        state.save(update_fields=["override_ids"])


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
        previous = active_overrides([plan.id]).get(plan.id)
        # 数没变、日期往前改了：新日期之后没人要的货要继续往上加，已经算给它的货不能再加一次。
        earlier = previous is not None and previous.kind == "set" and previous.through_date is not None \
            and through < previous.through_date
        ledger = _fix_allocations(
            plan, previous, rules.Override("set", received, through), received == current, earlier)
        _replace_override(
            plan, kind="set", active=True, received_quantity=received, through_date=through,
            previous_received=current, next_status=plan.status, reason=reason, actor=principal.email,
            ledger=ledger,
        )
        if ledger is not None:
            _count_override(plan)
        _bump(plan.product_code)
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
        previous = active_overrides([plan.id]).get(plan.id)
        ledger = _fix_allocations(plan, previous, None, False)
        _replace_override(
            plan, kind="clear", active=False, previous_received=current, next_status=plan.status,
            reason=reason, actor=principal.email, ledger=ledger,
        )
        _bump(plan.product_code)
    return _action_result(principal, plan)


def record_closing(plan: ReplenishmentPlanItem, actor: str, next_status: str) -> tuple[int | None, bool]:
    """点“完成”“取消”时记下当时的到货情况，返回当时的已到数、当时是否待重算。
    同时把这个货品当时的分摊整个定下来，以后别的计划一件不变。
    在改状态之前、同一事务内调用。

    记下算到哪天和当时的人工数，之后重算时这条计划在那些段里照原样参与，别的计划不受影响。
    上次计算没包含它的（比如刚确认），之后不分给它。
    """
    # 和重算排队，避免读到算了一半的结果。
    state = InventoryArrivalState.objects.select_for_update().filter(
        warehouse=WAREHOUSE, product_code=plan.product_code
    ).first()
    value = describe([plan])[plan.id]
    current = value["receivedQuantity"]
    # 先算一次没算成时照样能结束，但要留下“当时待更新”，不能当成按最新库存记的。
    outdated = value["calcStatus"] in {"stale", "failed"} or _source_changed(plan.product_code)
    previous = active_overrides([plan.id]).get(plan.id)
    manual = previous if previous is not None and previous.kind == "set" else None
    counted = state is not None and plan.id in state.plan_ids and state.covered_through is not None
    recognized = None
    if counted:
        recognized = sum(int(value) for value in PlanArrivalAllocation.objects.filter(
            plan_id=plan.id).values_list("quantity", flat=True))
        if current is not None:
            recognized = min(recognized, current)
    _replace_override(
        plan, kind="close", active=True, received_quantity=current,
        through_date=max(filter(None, (state.covered_through, manual.through_date if manual else None)))
        if counted else None, recognized_quantity=recognized,
        manual_quantity=manual.received_quantity if manual else None,
        manual_through_date=manual.through_date if manual else None,
        cancelled_quantity=int(plan.planned_quantity) - current if current is not None else 0,
        previous_received=current, next_status=next_status, actor=str(actor or "")[:320],
        reason="当时待更新" if outdated else "",
        ledger=_freeze(plan.product_code, state.plan_ids) if state is not None else None,
    )
    return current, outdated
