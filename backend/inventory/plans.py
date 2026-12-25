from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
import uuid
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Q, Sum, When
from django.utils import timezone

from . import bulk_hold, selfop_restock_gates
from .dingtalk_group_message import (
    APPROVED_GROUP_NAME,
    APPROVED_ROBOT_NAME,
    MAX_PLAN_COUNT,
    dispatch_buyer_notification,
)
from .dingtalk_sync import NAME_SPLIT_RE, sync_replenishment_plans
from .errors import InventoryApiError
from .jd_logistics import SELF_OPERATED_KIND, SOURCE_KINDS
from .jd_logistics_models import JdLogisticsBatch
from .models import (
    InventoryImportBatch,
    InventoryImportScopeHead,
    InventoryStockLine,
    ReplenishmentPlanItem,
)
from .plan_evidence import changes, ensure_baseline, field_values, fill_expected_arrival, record_event
from .revisions import bump_revision, revision_value
from .replenishment_health import lock_stock_scope, start_cycle
from .tmall_warehouse_models import TmallWarehouseBatch
from .write_requests import lock_active_authority


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


STATUSES = frozenset({"draft", "confirmed", "completed", "cancelled"})
TRANSITIONS = {
    "draft": {"draft", "confirmed", "cancelled"},
    "confirmed": {"completed", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}


def plan_payload(plan: ReplenishmentPlanItem) -> dict[str, object]:
    return {
        "id": plan.id,
        "sourceBatchId": plan.source_batch_id,
        "productCode": plan.product_code,
        "productName": plan.product_name,
        "brand": plan.brand,
        "category": plan.category,
        "supplier": plan.supplier,
        "warehouse": plan.warehouse,
        "buyer": plan.buyer,
        "operatorName": plan.operator_name,
        "department": plan.department,
        "planType": plan.plan_type,
        "orderDate": plan.order_date.isoformat() if plan.order_date else None,
        "expectedArrivalDate": plan.expected_arrival_date.isoformat() if plan.expected_arrival_date else None,
        "requiresInspection": bool(plan.requires_inspection),
        "currentStockQuantity": int(plan.current_stock_quantity),
        "sales30dQuantity": int(plan.sales_30d_quantity) if plan.sales_30d_quantity is not None else None,
        "suggestedQuantity": int(plan.suggested_quantity),
        "plannedQuantity": int(plan.planned_quantity),
        "coverageDays": (
            float(plan.coverage_days_tenths) / 10
            if plan.coverage_days_tenths is not None
            else None
        ),
        "reason": plan.reason,
        "notes": plan.notes,
        "status": plan.status,
        "dingTalkSync": {
            "status": plan.dingtalk_sync_status,
            "syncedAt": plan.dingtalk_synced_at.isoformat() if plan.dingtalk_synced_at else None,
            "error": plan.dingtalk_sync_error if plan.dingtalk_sync_status == "failed" else "",
        },
        "createdAt": plan.created_at.isoformat(),
        "updatedAt": plan.updated_at.isoformat(),
    }


def _selected(values: object, maximum: int) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > maximum:
        raise InventoryApiError("备货计划筛选无效")
    output: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
            raise InventoryApiError("备货计划筛选无效")
        if value.strip() not in output:
            output.append(value.strip())
    return output


def query_plans(options: dict[str, object]) -> dict[str, object]:
    page = int(options.get("page", 1))
    page_size = int(options.get("pageSize", 50))
    if not 1 <= page <= 10_000 or not 1 <= page_size <= 100:
        raise InventoryApiError("备货计划分页参数无效")
    rows = ReplenishmentPlanItem.objects.all()
    status = options.get("status")
    if status == "overdue":
        # 不是真的计划状态，只是列表的一个筛选项。
        from .arrivals import overdue_plan_ids

        rows = rows.filter(status="confirmed", id__in=overdue_plan_ids())
    elif status is not None:
        if status not in STATUSES:
            raise InventoryApiError("备货计划状态无效")
        rows = rows.filter(status=status)
    elif options.get("includeCancelled") is not True:
        rows = rows.exclude(status="cancelled")
    query = options.get("query")
    if query:
        if not isinstance(query, str) or len(query) > 100:
            raise InventoryApiError("备货计划搜索词无效")
        words = list(dict.fromkeys(re.split(r"[\s,，;；]+", query.strip())))[:8]
        search = Q()
        for word in words:
            search |= Q(product_code__icontains=word) | Q(product_name__icontains=word) | Q(warehouse__icontains=word)
        rows = rows.filter(search)
    warehouses = _selected(options.get("warehouses"), 10)
    if warehouses:
        rows = rows.filter(warehouse__in=warehouses)
    brands = _selected(options.get("brands"), 20)
    categories = _selected(options.get("categories"), 20)
    if brands or categories:
        matching = InventoryStockLine.objects.filter(
            batch_id__in=rows.values("source_batch_id"),
        )
        if brands:
            matching = matching.filter(brand__in=brands)
        if categories:
            matching = matching.filter(category__in=categories)
        keys = matching.values_list("batch_id", "warehouse", "product_code")
        allowed = {(batch, warehouse, product) for batch, warehouse, product in keys}
        plan_ids = [
            plan.id
            for plan in rows.only("id", "source_batch_id", "warehouse", "product_code")
            if (plan.source_batch_id, plan.warehouse, plan.product_code) in allowed
        ]
        rows = rows.filter(id__in=plan_ids)
    rows = rows.annotate(
        status_order=Case(
            When(status="draft", then=0),
            When(status="confirmed", then=1),
            default=2,
            output_field=IntegerField(),
        )
    ).order_by("status_order", "-updated_at", "-id")
    total = rows.count()
    offset = (page - 1) * page_size
    page_rows = list(rows[offset : offset + page_size])
    return {
        "items": [plan_payload(plan) for plan in page_rows],
        "pagination": {
            "page": page,
            "pageSize": page_size,
            "total": total,
            "returned": len(page_rows),
            "totalPages": (total + page_size - 1) // page_size,
            "truncated": offset + len(page_rows) < total,
        },
    }


def plan_summary(current_batch_id: str | None = None) -> dict[str, int]:
    rows = ReplenishmentPlanItem.objects.all()
    counts = {
        status: rows.filter(status=status).count()
        for status in ("draft", "confirmed", "completed", "cancelled")
    }
    active = rows.filter(Q(status__in=["draft", "confirmed"]) | Q(status="completed", source_batch_id=current_batch_id or ""))
    active_quantity = active.aggregate(total=Sum("planned_quantity"))["total"] or 0
    return {
        "draftCount": counts["draft"],
        "confirmedCount": counts["confirmed"],
        "completedCount": counts["completed"],
        "cancelledCount": counts["cancelled"],
        "activeQuantity": int(active_quantity),
    }


FIELD_OPTION_LIMIT = 100
WAREHOUSE_OPTION_LIMIT = 1000
PLAN_TYPE_PRESETS = ("常规", "促销", "新品首单", "活动")
# Only names that resolve to exactly one DingTalk department; a bare "运营部" is ambiguous.
PLAN_DEPARTMENTS = ("志高项目组", "自品牌项目组", "佛山市亿用电器科技有限公司-运营部")


def _ranked_history(counts: dict[str, int]) -> list[str]:
    return [name for name, _count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def plan_field_options() -> dict[str, object]:
    plans = ReplenishmentPlanItem.objects.all()
    buyer_counts: dict[str, int] = {}
    for value, total in plans.values_list("buyer").annotate(total=Count("id")):
        name = (value or "").strip()
        if name:
            buyer_counts[name] = buyer_counts.get(name, 0) + total
    operator_counts: dict[str, int] = {}
    for value, total in plans.values_list("operator_name").annotate(total=Count("id")):
        for name in dict.fromkeys(part.strip() for part in NAME_SPLIT_RE.split(value or "") if part.strip()):
            operator_counts[name] = operator_counts.get(name, 0) + total
    type_counts: dict[str, int] = {}
    for value, total in plans.values_list("plan_type").annotate(total=Count("id")):
        name = (value or "").strip()
        if name:
            type_counts[name] = type_counts.get(name, 0) + total
    plan_types = list(PLAN_TYPE_PRESETS) + [name for name in _ranked_history(type_counts) if name not in PLAN_TYPE_PRESETS]
    # The reader role has no grant on inventory_import_scope_heads; use the completed batch instead.
    from .query import _latest_batch

    latest = _latest_batch("stock")
    warehouses: list[str] = []
    if latest is not None:
        names = InventoryStockLine.objects.filter(batch_id=latest.id).values_list("warehouse", flat=True).distinct()
        warehouses = sorted({(name or "").strip() for name in names if (name or "").strip()})
    return {
        "warehouses": warehouses[:WAREHOUSE_OPTION_LIMIT],
        "warehousesTruncated": len(warehouses) > WAREHOUSE_OPTION_LIMIT,
        "buyers": _ranked_history(buyer_counts)[:FIELD_OPTION_LIMIT],
        "operators": _ranked_history(operator_counts)[:FIELD_OPTION_LIMIT],
        "planTypes": plan_types[:FIELD_OPTION_LIMIT],
        "departments": list(PLAN_DEPARTMENTS),
    }


def get_plan(plan_id: str) -> ReplenishmentPlanItem | None:
    return ReplenishmentPlanItem.objects.filter(id=plan_id).first()


def with_unchanged_plan(plan_id: str, expected: object, write):
    """Run a write only while the plan is still what the caller last read, holding its lock."""
    if not isinstance(expected, dict) or set(expected) != {"status", "plannedQuantity"}:
        raise InventoryApiError("更新备货计划请求无效")
    with transaction.atomic():
        lock_active_authority()
        if ReplenishmentPlanItem.objects.filter(id=plan_id, warehouse="广东仓").exists():
            lock_stock_scope()
        plan = ReplenishmentPlanItem.objects.select_for_update().filter(id=plan_id).first()
        if plan is None or {"status": plan.status, "plannedQuantity": int(plan.planned_quantity)} != expected:
            # Its own code: callers must not confuse this with other 409s of the same write.
            raise InventoryApiError("备货计划刚被改过", code="plan_changed", status=409)
        return write()


def _upsert_plan_locked(data: dict[str, object], actor_email: str) -> ReplenishmentPlanItem:
    requested_status = str(data.get("status") or "draft")
    if requested_status not in {"draft", "confirmed"}:
        raise InventoryApiError("新建备货计划状态无效")
    lookup = {
        "source_batch_id": str(data["sourceBatchId"]),
        "warehouse": str(data["warehouse"]),
        "product_code": str(data["productCode"]),
        "status": requested_status,
    }
    defaults = {
        "product_name": str(data["productName"]),
        "brand": str(data.get("brand") or ""),
        "category": str(data.get("category") or ""),
        "supplier": str(data.get("supplier") or ""),
        "buyer": str(data.get("buyer") or ""),
        "operator_name": str(data.get("operatorName") or ""),
        "department": str(data.get("department") or ""),
        "plan_type": str(data.get("planType") or ""),
        "order_date": data.get("orderDate"),
        "expected_arrival_date": data.get("expectedArrivalDate"),
        "requires_inspection": bool(data.get("requiresInspection", False)),
        "current_stock_quantity": int(data.get("currentStockQuantity") or 0),
        "sales_30d_quantity": int(data["sales30dQuantity"]) if data.get("sales30dQuantity") is not None else None,
        "suggested_quantity": int(data["suggestedQuantity"]),
        "planned_quantity": int(data["plannedQuantity"]),
        "coverage_days_tenths": (
            round(float(data["coverageDays"]) * 10)
            if data.get("coverageDays") is not None
            else None
        ),
        "reason": str(data["reason"]),
        "notes": str(data.get("notes") or ""),
        "created_by": actor_email[:320],
    }
    from .arrivals import is_tracked

    auto_filled = ""
    try:
        plan = (
            ReplenishmentPlanItem.objects.select_for_update().filter(**lookup).first()
            if requested_status == "draft"
            else None
        )
        if plan is None:
            plan = ReplenishmentPlanItem.objects.create(
                id=str(uuid.uuid4()),
                **lookup,
                **defaults,
            )
            start_cycle(plan)
            plan.save(update_fields=["guangdong_health"])
            plan.refresh_from_db()
            auto_filled = fill_expected_arrival(plan) if plan.status == "confirmed" else ""
            if auto_filled:
                plan.save(update_fields=["expected_arrival_date"])
            record_event(
                plan.id, "created", actor_email, to_status=plan.status, planned_after=plan.planned_quantity,
                reason=auto_filled)
        else:
            previous_quantity = plan.planned_quantity
            before = field_values(plan)
            # 建单人只记第一次；之后是谁改的看留痕。
            defaults.pop("created_by")
            for field, value in defaults.items():
                setattr(plan, field, value)
            start_cycle(plan, previous_quantity)
            plan.save()
            plan.refresh_from_db()
            changed = changes(before, field_values(plan))
            if changed:
                record_event(
                    plan.id, "edited", actor_email, from_status=plan.status, to_status=plan.status,
                    planned_before=previous_quantity, planned_after=plan.planned_quantity, detail=changed)
        if plan.status == "confirmed" and is_tracked(plan.warehouse):
            ensure_baseline([plan], computed=bool(auto_filled))
        return plan
    except IntegrityError as error:
        raise InventoryApiError("备货草稿已被其他请求更新", code="conflict", status=409) from error


def upsert_plan(data: dict[str, object], actor_email: str) -> ReplenishmentPlanItem:
    with transaction.atomic():
        lock_active_authority()
        if data.get("warehouse") == "广东仓":
            lock_stock_scope()
        plan = _upsert_plan_locked(data, actor_email)
        bump_revision({"kind": "replenishment_upsert", "planId": plan.id})
        return plan


def import_plans(
    rows: list[dict[str, object]],
    actor_email: str,
    file_sha256: str,
    source_batch_id: str,
) -> list[ReplenishmentPlanItem]:
    if not 1 <= len(rows) <= 200:
        raise InventoryApiError("单次必须导入1到200行备货计划")
    if not source_batch_id or any(str(row.get("sourceBatchId") or "") != source_batch_id for row in rows):
        raise InventoryApiError("备货计划导入来源批次不一致", code="version_conflict", status=409)
    with transaction.atomic():
        lock_active_authority()
        scope = InventoryImportScopeHead.objects.select_for_update().filter(dataset="stock").first()
        if scope is None or scope.status != "ready" or scope.current_batch_id != source_batch_id:
            raise InventoryApiError("库存快照在导入期间已变化，请重新下载或导入", code="version_conflict", status=409)
        plans = [_upsert_plan_locked(row, actor_email) for row in rows]
        bump_revision({
            "kind": "replenishment_import",
            "count": len(plans),
            "fileSha256": file_sha256,
            "planIds": [plan.id for plan in plans],
        })
        return plans


def update_plan(
    plan_id: str,
    status: str,
    planned_quantity: int | None,
    draft_fields: dict[str, object] | None = None,
    *,
    actor_email: str = "",
) -> ReplenishmentPlanItem | None:
    if status not in STATUSES:
        raise InventoryApiError("备货计划状态无效")
    fields = draft_fields or {}
    with transaction.atomic():
        lock_active_authority()
        if ReplenishmentPlanItem.objects.filter(id=plan_id, warehouse="广东仓").exists():
            lock_stock_scope()
        plan = ReplenishmentPlanItem.objects.select_for_update().filter(id=plan_id).first()
        if plan is None:
            return None
        if status not in TRANSITIONS.get(plan.status, set()):
            raise InventoryApiError(
                f"不能将{plan.status}状态的备货计划更新为{status}",
                code="conflict",
                status=409,
            )
        if (planned_quantity is not None or fields) and plan.status != "draft":
            raise InventoryApiError("只有备货草稿可以调整计划内容", code="conflict", status=409)
        from .arrivals import is_tracked, record_closing

        previous_status, previous_quantity = plan.status, plan.planned_quantity
        before = field_values(plan)
        closing = previous_status == "confirmed" and status in {"completed", "cancelled"}
        # 要在改状态之前记下。
        received, outdated = (
            record_closing(plan, actor_email, status) if closing and is_tracked(plan.warehouse) else (None, False))
        plan.status = status
        if planned_quantity is not None:
            plan.planned_quantity = planned_quantity
        if "buyer" in fields:
            plan.buyer = str(fields["buyer"] or "")
        if "operatorName" in fields:
            plan.operator_name = str(fields["operatorName"] or "")
        if "department" in fields:
            plan.department = str(fields["department"] or "")
        if "planType" in fields:
            plan.plan_type = str(fields["planType"] or "")
        if "expectedConsumptionDays" in fields:
            days = fields["expectedConsumptionDays"]
            plan.coverage_days_tenths = round(float(days) * 10) if days is not None else None
        start_cycle(plan, previous_quantity)
        auto_filled = (
            fill_expected_arrival(plan) if status == "confirmed" and previous_status != "confirmed" else "")
        plan.save()
        bump_revision({"kind": "replenishment_update", "planId": plan.id, "status": status})
        changed = changes(before, field_values(plan))
        if status != previous_status or changed:
            record_event(
                plan.id, "edited" if status == previous_status else status, actor_email,
                from_status=previous_status, to_status=status, planned_before=previous_quantity,
                planned_after=plan.planned_quantity, received_quantity=received, reason=auto_filled,
                detail={**changed, "arrivalOutdated": True} if outdated else changed)
        if status == "confirmed" and previous_status != "confirmed" and is_tracked(plan.warehouse):
            ensure_baseline([plan], computed=bool(auto_filled))
        return plan


def _shanghai_today(as_of_date: date | None = None) -> date:
    if as_of_date is not None:
        return as_of_date
    return timezone.now().astimezone(SHANGHAI_TZ).date()


def _is_autoimport_rule_enabled(rule_key: str, *, default: bool = True) -> bool:
    rules_path = Path(__file__).resolve().parents[1] / "workflow" / "autoimport_rules.json"
    try:
        raw = json.loads(rules_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if not isinstance(rules, list):
        return default
    for rule in rules:
        if isinstance(rule, dict) and rule.get("ruleKey") == rule_key:
            return bool(rule.get("enabled", default))
    return default


def verify_three_warehouse_snapshots_fresh(as_of_date: date | None = None) -> dict[str, object]:
    """Verify enabled warehouse snapshots (own-stock, JD warehouse, and Tmall if enabled) are fresh."""
    ref_date = _shanghai_today(as_of_date)

    own_batch = (
        InventoryImportBatch.objects.filter(dataset="stock", status="completed")
        .order_by("-snapshot_date", "-completed_at", "-id")
        .first()
    )
    own_date = own_batch.snapshot_date if own_batch else None
    own_fresh = own_date is not None and 0 <= (ref_date - own_date).days <= 1

    tmall_required = _is_autoimport_rule_enabled("tmall-warehouse-daily", default=False)
    tmall_batch = (
        TmallWarehouseBatch.objects.filter(status="completed")
        .order_by("-snapshot_date", "-created_at", "-id")
        .first()
    )
    tmall_date = tmall_batch.snapshot_date if tmall_batch else None
    tmall_fresh = tmall_date is not None and 0 <= (ref_date - tmall_date).days <= 1

    jd_batch = (
        JdLogisticsBatch.objects.filter(source_kind=SELF_OPERATED_KIND, status="imported")
        .order_by("-range_start", "-collected_at", "-id")
        .first()
    )
    if jd_batch is None:
        jd_batch = (
            JdLogisticsBatch.objects.filter(
                source_kind__in=("inventory_snapshot", "realtime_inventory"),
                status="imported",
            )
            .order_by("-range_start", "-collected_at", "-id")
            .first()
        )
    if jd_batch is None:
        jd_date = None
    elif jd_batch.source_kind == "realtime_inventory" and jd_batch.collected_at is not None:
        jd_date = jd_batch.collected_at.astimezone(SHANGHAI_TZ).date()
    else:
        jd_date = jd_batch.range_start
    jd_fresh = jd_date is not None and 0 <= (ref_date - jd_date).days <= 1

    snapshots = {
        "own_stock": {
            "fresh": own_fresh,
            "required": True,
            "status": "fresh" if own_fresh else "stale",
            "snapshotDate": own_date.isoformat() if own_date else None,
            "batchId": own_batch.id if own_batch else None,
        },
        "tmall_warehouse": {
            "fresh": tmall_fresh,
            "required": tmall_required,
            "status": (
                "disabled_not_required"
                if not tmall_required
                else ("fresh" if tmall_fresh else "stale")
            ),
            "snapshotDate": tmall_date.isoformat() if tmall_date else None,
            "batchId": str(tmall_batch.id) if tmall_batch else None,
        },
        "jd_warehouse": {
            "fresh": jd_fresh,
            "required": True,
            "status": "fresh" if jd_fresh else "stale",
            "snapshotDate": jd_date.isoformat() if jd_date else None,
            "batchId": str(jd_batch.id) if jd_batch else None,
            "sourceKind": jd_batch.source_kind if jd_batch else None,
        },
    }
    stale_warehouses = [
        name for name, info in snapshots.items() if info["required"] and not info["fresh"]
    ]
    return {
        "fresh": len(stale_warehouses) == 0,
        "asOfDate": ref_date.isoformat(),
        "staleWarehouses": stale_warehouses,
        "snapshots": snapshots,
    }


def _canonical_digest(payload: object) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


OPEN_PLAN_WINDOW_DAYS = selfop_restock_gates.DEFAULT_REPLENISHMENT_CYCLE_DAYS


def confirmed_plan_quantities(
    product_codes: list[str],
    as_of: date,
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """Split confirmed plans into (still arriving, overdue) quantities by (warehouse, product).

    Nothing marks a plan as arrived automatically, so a plan only counts as supply until the later
    of its expected arrival date and 30 days after ordering. After that it is reported as overdue
    instead of suppressing replenishment forever.
    """
    open_quantities: dict[tuple[str, str], int] = {}
    overdue_quantities: dict[tuple[str, str], int] = {}
    codes = sorted({code for code in product_codes if code})
    for plan in ReplenishmentPlanItem.objects.filter(status="confirmed", product_code__in=codes).only(
        "warehouse", "product_code", "planned_quantity", "order_date", "expected_arrival_date", "created_at",
    ):
        ordered = plan.order_date or plan.created_at.astimezone(SHANGHAI_TZ).date()
        window_end = ordered + timedelta(days=OPEN_PLAN_WINDOW_DAYS)
        if plan.expected_arrival_date is not None:
            window_end = max(window_end, plan.expected_arrival_date)
        target = open_quantities if as_of <= window_end else overdue_quantities
        key = (plan.warehouse, plan.product_code)
        target[key] = target.get(key, 0) + int(plan.planned_quantity)
    return open_quantities, overdue_quantities


def _dispatch_block_reasons(item: dict[str, object]) -> list[str]:
    reasons: list[str] = []
    product_code = str(item.get("productCode") or "").strip()
    if item.get("erpMapped") is False or not product_code:
        reasons.append("unmapped_erp_product_code")
    buyers = [p.strip() for p in NAME_SPLIT_RE.split(str(item.get("buyer") or "")) if p.strip()]
    if len(buyers) == 0:
        reasons.append("missing_buyer")
    elif len(buyers) > 1:
        reasons.append("multiple_buyers_ambiguous")
    if not str(item.get("supplier") or "").strip():
        reasons.append("missing_supplier")
    return reasons


def _validate_dispatch_warehouse(raw_warehouse: object, *, label: str) -> str:
    if raw_warehouse is None:
        return "京东自营仓"
    if not isinstance(raw_warehouse, str):
        raise InventoryApiError(f"{label} 入库库房必须是字符串", code="invalid_request", status=422)
    wh = raw_warehouse.strip()
    if not wh or len(wh) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in wh):
        raise InventoryApiError(f"{label} 入库库房不能为空且不超过 100 字符", code="invalid_request", status=422)
    if wh == "刷刷仓":
        raise InventoryApiError(f"{label} 入库库房不能为刷刷仓", code="invalid_request", status=422)
    return wh


def _validate_dispatch_buyer_and_supplier(
    *,
    product_code: str,
    buyer: str,
    supplier: str,
    operator_name: str = "",
) -> str:
    if not supplier.strip():
        raise InventoryApiError(
            f"{product_code} 缺少对应工厂，拒绝确认派单",
            code="invalid_request",
            status=422,
        )
    buyers = [name.strip() for name in NAME_SPLIT_RE.split(buyer) if name.strip()]
    if len(buyers) != 1:
        raise InventoryApiError(
            f"{product_code} 必须填写一名准确的对应采购",
            code="invalid_request",
            status=422,
        )
    operators = [name.strip() for name in NAME_SPLIT_RE.split(operator_name) if name.strip()]
    if len(operators) > 10:
        raise InventoryApiError(
            f"{product_code} 对应运营人数超过上限",
            code="invalid_request",
            status=422,
        )
    return buyers[0]


def build_0915_replenishment_summary(
    *,
    as_of_date: date | None = None,
    selfop_rows: list[dict[str, object]] | None = None,
    age_rows: list[dict[str, object]] | None = None,
    auto_lock_age: bool = True,
    actor_email: str = "system:0915_summary",
) -> dict[str, object]:
    """Build 09:15 consolidated replenishment summary for M9 `replenishment_dispatch_draft`."""
    freshness = verify_three_warehouse_snapshots_fresh(as_of_date)
    if not freshness["fresh"]:
        stale_list = ", ".join(str(name) for name in freshness["staleWarehouses"])
        return {
            "ok": False,
            "locked": True,
            "lockReason": "stale_warehouse_snapshots",
            "canDispatch": False,
            "asOfDate": freshness["asOfDate"],
            "snapshots": freshness["snapshots"],
            "staleWarehouses": freshness["staleWarehouses"],
            "items": [],
            "dispatchableItems": [],
            "unmappedOrMissingBuyerItems": [],
            "anomalies": [],
            "ageLocksApplied": 0,
            "ageWarnings": [],
            "stopInboundWithGap": [],
            "totals": {
                "skuCount": 0,
                "totalPlannedQuantity": 0,
                "unmappedOrMissingBuyerCount": 0,
                "unmappedOrMissingBuyerQuantity": 0,
                "anomalyCount": 0,
                "ageWarningCount": 0,
                "stopInboundGapCount": 0,
            },
            "summaryText": (
                f"【09:15 备货汇总已锁定】以下仓库快照未更新至今日/昨日：{stale_list}，"
                "已按 fail-closed 拦截派单，请先完成快照同步。"
            ),
            "payloadSha256": "",
            "draftKind": "replenishment_dispatch_draft",
        }

    age_result = bulk_hold.evaluate_age_locks_and_warnings(
        age_rows,
        auto_lock=auto_lock_age,
        actor_email=actor_email,
    )
    if selfop_rows is None:
        inputs = selfop_restock_gates.load_latest_selfop_sku_inputs()
    else:
        # Enrich caller-supplied selfop_rows when ERP mapping / buyer / supplier are missing
        raw_skus = [
            str(r.get("skuCode") or r.get("goodsCode") or "").strip()
            for r in selfop_rows
            if isinstance(r, dict)
        ]
        profiles = selfop_restock_gates.resolve_selfop_sku_master_profiles(
            [s for s in raw_skus if s]
        )
        inputs = []
        for r in selfop_rows:
            row_copy = dict(r)
            sku = str(row_copy.get("skuCode") or row_copy.get("goodsCode") or "").strip()
            prof = profiles.get(sku)
            if prof and prof.get("erpMapped"):
                if not str(row_copy.get("productCode") or "").strip():
                    row_copy["productCode"] = prof["productCode"]
                row_copy.setdefault("erpMapped", True)
                for field in ("productName", "brand", "category", "supplier", "buyer", "operatorName", "department"):
                    if not str(row_copy.get(field) or "").strip() and prof.get(field):
                        row_copy[field] = prof[field]
            inputs.append(row_copy)

    open_plans, overdue_plans = confirmed_plan_quantities(
        [str(row.get("productCode") or row.get("skuCode") or row.get("goodsCode") or "").strip() for row in inputs],
        date.fromisoformat(str(freshness["asOfDate"])),
    )
    restock = selfop_restock_gates.evaluate_selfop_restock(inputs, open_plan_quantities=open_plans)

    dispatch_items: list[dict[str, object]] = []
    unmapped_or_missing_buyer: list[dict[str, object]] = []
    anomalies: list[dict[str, object]] = []
    for item in restock["items"]:
        planned_qty = int(item["plannedQuantity"])
        if planned_qty <= 0:
            continue
        sales_30d = item.get("outbound30dQuantity")
        exceeds_200 = bool(
            sales_30d is not None
            and (
                (int(sales_30d) == 0 and planned_qty > 0)
                or (int(sales_30d) > 0 and planned_qty > 2 * int(sales_30d))
            )
        )
        ratio_pct = (
            round(planned_qty / int(sales_30d) * 100, 1)
            if sales_30d is not None and int(sales_30d) > 0
            else None
        )
        anomaly_reason = ""
        if exceeds_200:
            if sales_30d == 0:
                anomaly_reason = f"单 SKU 备货 {planned_qty} 件，近 30 日出库为 0（超 200% 警戒线）"
            else:
                anomaly_reason = (
                    f"单 SKU 备货 {planned_qty} 件占近 30 日出库 {sales_30d} 件的 "
                    f"{ratio_pct}%（超过 200% 警戒线）"
                )
        row_out = {
            "skuCode": item["skuCode"],
            "productCode": item["productCode"],
            "erpMapped": item["erpMapped"],
            "productName": item["productName"],
            "shopName": item["shopName"],
            "brand": item["brand"],
            "category": item["category"],
            "supplier": item["supplier"],
            "buyer": item["buyer"],
            "operatorName": item["operatorName"],
            "department": item["department"],
            "warehouse": item["warehouse"],
            "currentStockQuantity": item["availableQuantity"],
            "inTransitQuantity": item["inTransitQuantity"],
            "sales30dQuantity": sales_30d,
            "requestedQuantity": item["requestedQuantity"],
            "openPlanQuantity": item["openPlanQuantity"],
            "openPlanDeductedQuantity": item["openPlanDeductedQuantity"],
            "overduePlanQuantity": overdue_plans.get((item["warehouse"], item["productCode"]), 0),
            "capQuantity": item["capQuantity"],
            "suggestedQuantity": item["suggestedQuantity"],
            "plannedQuantity": planned_qty,
            "missingWindows": item["missingWindows"],
            "decision": item["decision"],
            "decisionLabel": item["decisionLabel"],
            "limitingGate": item["gates"]["limitingGate"],
            "exceeds200Pct": exceeds_200,
            "ratioPct": ratio_pct,
            "anomalyReason": anomaly_reason,
        }
        block_reasons = _dispatch_block_reasons(row_out)
        if block_reasons:
            unmapped_or_missing_buyer.append(
                {
                    **row_out,
                    "blockReasons": block_reasons,
                }
            )
            continue
        dispatch_items.append(row_out)
        if exceeds_200:
            anomalies.append(row_out)

    plan_deducted_qty = sum(int(item["openPlanDeductedQuantity"]) for item in restock["items"])
    covered_sku_count = int(restock["summary"]["coveredByOpenPlanSkus"])
    overdue_plan_products = {
        (item["warehouse"], item["productCode"])
        for item in restock["items"]
        if int(item["requestedQuantity"]) > 0 and overdue_plans.get((item["warehouse"], item["productCode"]))
    }
    overdue_plan_qty = sum(overdue_plans[key] for key in overdue_plan_products)

    age_warnings = list(age_result["earlyWarnings"])
    stop_inbound_gaps = list(restock["stopInboundWithGap"])
    total_qty = sum(int(item["plannedQuantity"]) for item in dispatch_items)
    blocked_qty = sum(int(item["plannedQuantity"]) for item in unmapped_or_missing_buyer)

    digest_source = {
        "asOfDate": freshness["asOfDate"],
        "snapshots": freshness["snapshots"],
        "items": dispatch_items,
        "unmappedOrMissingBuyerItems": unmapped_or_missing_buyer,
        "anomalies": anomalies,
        "ageWarnings": age_warnings,
        "stopInboundWithGap": stop_inbound_gaps,
    }
    payload_sha256 = _canonical_digest(digest_source)

    summary_lines = [
        f"09:15 自营全仓备货汇总（{freshness['asOfDate']}）：已启用仓库快照齐备，可派单备货 {len(dispatch_items)} 个 SKU、共 {total_qty} 件。",
        f"超 30 日销量 200% 异常 {len(anomalies)} 项；>180 天新锁仓 {age_result['newlyLockedCount']} 项；"
        f"151–180 天零动销临线预警 {len(age_warnings)} 项；停止入仓仍有缺口 {len(stop_inbound_gaps)} 项。",
    ]
    if age_result["autoReleasedCount"]:
        summary_lines.append(f"库龄已降回 180 天以内，自动解除停补 {age_result['autoReleasedCount']} 项。")
    if plan_deducted_qty:
        summary_lines.append(
            f"已扣减已确认、未到货的备货计划 {plan_deducted_qty} 件，其中 {covered_sku_count} 个 SKU 无需再补。"
        )
    if overdue_plan_products:
        summary_lines.append(
            f"另有 {len(overdue_plan_products)} 个货品的已确认计划超过 {OPEN_PLAN_WINDOW_DAYS} 天仍未标记完成"
            f"（共 {overdue_plan_qty} 件），本次没有扣减，确认前请核对是否已到货。"
        )
    if unmapped_or_missing_buyer:
        summary_lines.append(
            f"另有 {len(unmapped_or_missing_buyer)} 个 SKU（拟补 {blocked_qty} 件）未映射吉客云编码或缺少明确采购员/工厂，"
            "已隔离至待补主档清单（未混入一键派单）。"
        )
    return {
        "ok": True,
        "locked": False,
        "canDispatch": len(dispatch_items) > 0,
        "asOfDate": freshness["asOfDate"],
        "snapshots": freshness["snapshots"],
        "staleWarehouses": [],
        "items": dispatch_items,
        "dispatchableItems": dispatch_items,
        "unmappedOrMissingBuyerItems": unmapped_or_missing_buyer,
        "anomalies": anomalies,
        "ageLocksApplied": int(age_result["newlyLockedCount"]),
        "ageAlreadyLockedCount": int(age_result["alreadyLockedCount"]),
        "ageLocksReleased": int(age_result["autoReleasedCount"]),
        "ageWarnings": age_warnings,
        "stopInboundWithGap": stop_inbound_gaps,
        "totals": {
            "skuCount": len(dispatch_items),
            "totalPlannedQuantity": total_qty,
            "unmappedOrMissingBuyerCount": len(unmapped_or_missing_buyer),
            "unmappedOrMissingBuyerQuantity": blocked_qty,
            "anomalyCount": len(anomalies),
            "ageWarningCount": len(age_warnings),
            "stopInboundGapCount": len(stop_inbound_gaps),
            "openPlanDeductedQuantity": plan_deducted_qty,
            "coveredByOpenPlanCount": covered_sku_count,
            "overduePlanCount": len(overdue_plan_products),
            "overduePlanQuantity": overdue_plan_qty,
        },
        "summaryText": "\n".join(summary_lines),
        "payloadSha256": payload_sha256,
        "draftKind": "replenishment_dispatch_draft",
    }


def _parse_optional_iso_date(value: object, label: str) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise InventoryApiError(f"{label} 日期格式无效")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise InventoryApiError(f"{label} 日期格式无效") from error
    if parsed.isoformat() != value:
        raise InventoryApiError(f"{label} 日期格式无效")
    return parsed


def _merge_dispatch_items(items: list[dict[str, object]]) -> list[dict[str, object]]:
    """Merge JD SKUs that share one ERP product and warehouse into a single plan row."""
    merged: dict[tuple[str, str], dict[str, object]] = {}
    for item in items:
        key = (str(item["warehouse"]), str(item["productCode"]))
        base = merged.get(key)
        if base is None:
            merged[key] = dict(item)
            continue
        for field in ("supplier", "buyer"):
            if base[field] != item[field]:
                raise InventoryApiError(
                    f"{key[1]} 在同一次派单里出现不同的采购或工厂，请先统一后再确认",
                    code="invalid_request",
                    status=422,
                )
        for field in ("plannedQuantity", "suggestedQuantity", "currentStockQuantity"):
            base[field] = int(base[field]) + int(item[field])  # type: ignore[call-overload]
        sales = [value for value in (base["sales30dQuantity"], item["sales30dQuantity"]) if value is not None]
        base["sales30dQuantity"] = sum(int(value) for value in sales) if sales else None  # type: ignore[call-overload]
        base["openPlanQuantity"] = max(int(base["openPlanQuantity"]), int(item["openPlanQuantity"]))  # type: ignore[call-overload]
        base["coverageDays"] = None
    return list(merged.values())


def commit_confirmed_dispatch_plans(
    payload: dict[str, object],
    actor_email: str,
    *,
    sync_gateway=None,
    group_gateway=None,
) -> dict[str, object]:
    """Commit confirmed replenishment plans, sync AITable marker, and notify @采购员.

    With dryRun every check still runs, but the call returns a preview before anything is
    written: no plan, no revision bump, no DingTalk table sync and no group message.
    """
    if not isinstance(payload, dict):
        raise InventoryApiError("派单确认载荷必须是 JSON 对象")

    as_of = _parse_optional_iso_date(payload.get("asOfDate"), "asOfDate")
    dry_run = bool(payload.get("dryRun", False))
    sync_dingtalk = bool(payload.get("syncDingTalk", True))
    notify_group = bool(payload.get("notifyGroup", True))
    skip_freshness = bool(payload.get("skipFreshnessCheck", False))
    target_group = str(payload.get("targetGroupName") or APPROVED_GROUP_NAME).strip()
    robot_name = str(payload.get("robotName") or APPROVED_ROBOT_NAME).strip()

    expected_sha = payload.get("expectedSha256")
    payload_sha = payload.get("payloadSha256")
    if expected_sha is not None and payload_sha is not None and str(expected_sha) != str(payload_sha):
        raise InventoryApiError("备货汇总摘要 SHA-256 不匹配，已拒绝提交", code="digest_mismatch", status=409)

    if not skip_freshness:
        freshness = verify_three_warehouse_snapshots_fresh()  # against today, not the date the caller names
        if not freshness["fresh"]:
            stale = ", ".join(str(name) for name in freshness["staleWarehouses"])
            raise InventoryApiError(
                f"三仓快照未更新至今日/昨日（过期：{stale}），已按 fail-closed 锁定派单",
                code="conflict",
                status=409,
            )

    raw_plan_ids = payload.get("planIds")
    raw_items = payload.get("items")
    if not raw_plan_ids and not raw_items:
        raise InventoryApiError("派单确认必须提供 planIds 或 items")

    if notify_group:
        if target_group != APPROVED_GROUP_NAME or robot_name != APPROVED_ROBOT_NAME:
            raise InventoryApiError(
                f"备货群消息只允许由“{APPROVED_ROBOT_NAME}”发送到“{APPROVED_GROUP_NAME}”",
                code="conflict",
                status=409,
            )

    # One draft keeps one batch id, so confirming the same draft again finds its own plans.
    draft_digest = str(payload_sha or expected_sha or _canonical_digest(raw_items or raw_plan_ids))[:32]
    source_batch_id = str(
        payload.get("sourceBatchId") or f"dispatch-{(as_of or _shanghai_today()).isoformat()}-{draft_digest}"
    ).strip()[:128]
    held_selfop = bulk_hold.active_hold_skus("jd_self_operated")
    held_own = bulk_hold.active_hold_skus("own_warehouse")
    all_held = held_selfop | held_own

    # Pre-validate ALL items and planIds BEFORE committing any confirmed rows to DB!
    cleaned_ids: list[str] = []
    if raw_plan_ids is not None:
        if not isinstance(raw_plan_ids, list) or not raw_plan_ids:
            raise InventoryApiError("planIds 必须是非空字符串数组")
        for item in raw_plan_ids:
            if not isinstance(item, str) or not item.strip():
                raise InventoryApiError("planIds 包含无效标识")
            if item.strip() not in cleaned_ids:
                cleaned_ids.append(item.strip())

    validated_items: list[dict[str, object]] = []
    seen_skus: set[tuple[str, str, str, str]] = set()
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            raise InventoryApiError("items 必须是非空备货明细数组")
        for idx, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict):
                raise InventoryApiError(f"第 {idx} 条备货明细无效")
            product_code = str(raw.get("productCode") or "").strip()
            sku_code = str(raw.get("skuCode") or product_code).strip()
            if not product_code and sku_code:
                # Allow non-numeric explicit code fallback, reject unmapped numeric JD SKU without ERP productCode
                if raw.get("erpMapped") is False:
                    raise InventoryApiError(
                        f"第 {idx} 条 SKU {sku_code} 尚未映射吉客云货品编码，禁止直接确认派单",
                        code="invalid_request",
                        status=422,
                    )
                product_code = sku_code
            if not product_code or len(product_code) > 512:
                raise InventoryApiError(f"第 {idx} 条货品编码无效")
            if raw.get("erpMapped") is False:
                raise InventoryApiError(
                    f"第 {idx} 条 SKU {sku_code} 尚未映射吉客云货品编码，禁止直接确认派单",
                    code="invalid_request",
                    status=422,
                )
            if sku_code in all_held or product_code in all_held:
                raise InventoryApiError(
                    f"{sku_code or product_code} 在停补名单锁定中，拒绝确认补货",
                    code="conflict",
                    status=409,
                )
            planned_qty = raw.get("plannedQuantity")
            if isinstance(planned_qty, bool) or not isinstance(planned_qty, int) or planned_qty < 1:
                raise InventoryApiError(f"第 {idx} 条 plannedQuantity 必须是正整数")
            warehouse = _validate_dispatch_warehouse(raw.get("warehouse"), label=f"第 {idx} 条")
            sku_key = (warehouse, product_code, sku_code, str(raw.get("shopName") or "").strip())
            if sku_key in seen_skus:
                raise InventoryApiError(f"第 {idx} 条 {sku_code} 在本次派单里重复", code="invalid_request", status=422)
            seen_skus.add(sku_key)
            open_plan_qty = raw.get("openPlanQuantity", 0)
            if isinstance(open_plan_qty, bool) or not isinstance(open_plan_qty, int) or open_plan_qty < 0:
                raise InventoryApiError(f"第 {idx} 条 openPlanQuantity 必须是非负整数")
            supplier = str(raw.get("supplier") or "").strip()
            buyer = str(raw.get("buyer") or "").strip()
            operator_name = str(raw.get("operatorName") or "").strip()
            _validate_dispatch_buyer_and_supplier(
                product_code=product_code,
                buyer=buyer,
                supplier=supplier,
                operator_name=operator_name,
            )
            order_date = _parse_optional_iso_date(raw.get("orderDate"), "orderDate") or (as_of or _shanghai_today())
            expected_arrival_date = _parse_optional_iso_date(raw.get("expectedArrivalDate"), "expectedArrivalDate")
            validated_items.append(
                {
                    "sourceBatchId": source_batch_id,
                    "productCode": product_code,
                    "productName": str(raw.get("productName") or product_code),
                    "brand": str(raw.get("brand") or ""),
                    "category": str(raw.get("category") or ""),
                    "supplier": supplier,
                    "warehouse": warehouse,
                    "buyer": buyer,
                    "operatorName": operator_name,
                    "department": str(raw.get("department") or ""),
                    "planType": str(raw.get("planType") or "常规"),
                    "orderDate": order_date,
                    "expectedArrivalDate": expected_arrival_date,
                    "requiresInspection": bool(raw.get("requiresInspection", False)),
                    "currentStockQuantity": int(raw.get("currentStockQuantity") or 0),
                    "sales30dQuantity": int(raw["sales30dQuantity"]) if raw.get("sales30dQuantity") is not None else None,
                    "suggestedQuantity": int(raw.get("suggestedQuantity") if raw.get("suggestedQuantity") is not None else planned_qty),
                    "plannedQuantity": planned_qty,
                    "openPlanQuantity": open_plan_qty,
                    "coverageDays": raw.get("coverageDays"),
                    "reason": str(raw.get("reason") or "09:15 汇总确认派单"),
                    "notes": str(raw.get("notes") or ""),
                    "status": "confirmed",
                }
            )

        validated_items = _merge_dispatch_items(validated_items)

    committed_plans: list[ReplenishmentPlanItem] = []
    preview_items: list[dict[str, object]] = []

    def _preview(action: str, plan_id: str | None, warehouse: str, product_code: str, quantity: int) -> None:
        preview_items.append(
            {
                "action": action,
                "planId": plan_id,
                "warehouse": warehouse,
                "productCode": product_code,
                "plannedQuantity": quantity,
            }
        )

    with transaction.atomic():
        lock_active_authority()
        locked_existing_plans: list[ReplenishmentPlanItem] = []
        if cleaned_ids:
            rows = {
                p.id: p
                for p in ReplenishmentPlanItem.objects.select_for_update().filter(id__in=cleaned_ids)
            }
            if len(rows) != len(cleaned_ids):
                raise InventoryApiError("部分备货计划不存在", code="not_found", status=404)
            # Validate ALL existing plans before mutating any row!
            for pid in cleaned_ids:
                plan = rows[pid]
                if plan.product_code in all_held:
                    raise InventoryApiError(
                        f"{plan.product_code} 在停补名单锁定中，拒绝确认补货",
                        code="conflict",
                        status=409,
                    )
                if plan.status not in {"draft", "confirmed"}:
                    raise InventoryApiError(
                        f"备货计划 {plan.id} 状态为 {plan.status}，无法确认派单",
                        code="conflict",
                        status=409,
                    )
                _validate_dispatch_warehouse(plan.warehouse, label=plan.product_code)
                _validate_dispatch_buyer_and_supplier(
                    product_code=plan.product_code,
                    buyer=plan.buyer,
                    supplier=plan.supplier,
                    operator_name=plan.operator_name,
                )
                locked_existing_plans.append(plan)

            for plan in locked_existing_plans:
                if dry_run:
                    _preview(
                        "confirm_draft" if plan.status == "draft" else "already_confirmed",
                        plan.id, plan.warehouse, plan.product_code, int(plan.planned_quantity),
                    )
                    continue
                if plan.status == "draft":
                    previous_qty = plan.planned_quantity
                    plan.status = "confirmed"
                    start_cycle(plan, previous_qty)
                    auto_filled = fill_expected_arrival(plan)
                    plan.save()
                    record_event(
                        plan.id, "confirmed", actor_email, from_status="draft", to_status="confirmed",
                        planned_before=previous_qty, planned_after=plan.planned_quantity, reason=auto_filled,
                        detail={"expectedArrivalDate": [None, plan.expected_arrival_date.isoformat()]}
                        if auto_filled else {})
                    from .arrivals import is_tracked

                    if is_tracked(plan.warehouse):
                        ensure_baseline([plan], computed=bool(auto_filled))
                committed_plans.append(plan)

        if validated_items:
            # Every inventory write bumps the revision row before it commits, so holding it keeps the
            # open plans read below unchanged until this dispatch commits. Other writers lock plan
            # rows before the revision row; keep that order here to avoid a deadlock.
            list(
                ReplenishmentPlanItem.objects.select_for_update()
                .filter(source_batch_id=source_batch_id)
                .order_by("id")
                .values_list("id", flat=True)
            )
            revision_value(for_update=True)
        open_plans, _overdue = confirmed_plan_quantities(
            [str(item["productCode"]) for item in validated_items],
            as_of or _shanghai_today(),
        )
        for item_data in validated_items:
            warehouse = str(item_data["warehouse"])
            product_code = str(item_data["productCode"])
            planned_qty = int(item_data["plannedQuantity"])  # type: ignore[arg-type]
            existing = (
                ReplenishmentPlanItem.objects
                .filter(source_batch_id=source_batch_id, warehouse=warehouse, product_code=product_code)
                .exclude(status__in=("draft", "cancelled"))
                .order_by("-created_at")
                .first()
            )
            if existing is not None:
                # Same draft confirmed again (for example after a timeout): reuse its plan.
                if existing.status != "confirmed" or existing.planned_quantity != planned_qty:
                    raise InventoryApiError(
                        f"{product_code} 在同一批次里已确认过 {existing.planned_quantity} 件，"
                        "与本次内容不一致，为避免重复下单已停止；请重新生成备货汇总后再确认",
                        code="conflict",
                        status=409,
                    )
                _validate_dispatch_buyer_and_supplier(
                    product_code=existing.product_code,
                    buyer=existing.buyer,
                    supplier=existing.supplier,
                    operator_name=existing.operator_name,
                )
                if dry_run:
                    _preview("reuse", existing.id, warehouse, product_code, planned_qty)
                else:
                    committed_plans.append(existing)
                continue
            open_qty = open_plans.get((warehouse, product_code), 0)
            if open_qty != int(item_data["openPlanQuantity"]):  # type: ignore[call-overload]
                raise InventoryApiError(
                    f"{product_code} 在{warehouse}有 {open_qty} 件已确认、未到货的备货计划，"
                    "与生成草稿时不一致，为避免重复下单已停止；请重新生成备货汇总后再确认",
                    code="conflict",
                    status=409,
                )
            if dry_run:
                _preview("create", None, warehouse, product_code, planned_qty)
                continue
            plan = _upsert_plan_locked(item_data, actor_email)
            committed_plans.append(plan)

        if committed_plans:
            bump_revision(
                {
                    "kind": "replenishment_dispatch_confirm",
                    "count": len(committed_plans),
                    "planIds": [p.id for p in committed_plans],
                }
            )

    if dry_run:
        return {
            "ok": True,
            "dryRun": True,
            "preview": True,
            "committedCount": 0,
            "planIds": [],
            "plans": [],
            "previewCount": len(preview_items),
            "previewItems": preview_items,
            "dingtalkSync": [],
            "groupNotification": None,
        }

    committed_ids = [plan.id for plan in committed_plans]
    sync_results: list[dict[str, object]] = []
    if sync_dingtalk and committed_ids:
        sync_results = sync_replenishment_plans(
            committed_ids,
            actor_email,
            gateway=sync_gateway,
        )

    # The buyer looks each plan up in the DingTalk sheet: announce only those that got there.
    unsynced_ids = [str(item.get("planId")) for item in sync_results if item.get("ok") is False]
    notify_ids = [plan_id for plan_id in committed_ids if plan_id not in unsynced_ids]
    group_result: dict[str, object] | None = None
    if notify_group and committed_ids and not notify_ids:
        group_result = {
            "ok": False,
            "status": "failed",
            "error": "钉钉表全部同步失败，群通知没有发出",
            "planIds": [],
            "planCount": 0,
            "targetGroupName": target_group,
            "robotName": robot_name,
            "buyerNames": [],
        }
    elif notify_group and notify_ids:
        chunks = [
            notify_ids[offset : offset + MAX_PLAN_COUNT]
            for offset in range(0, len(notify_ids), MAX_PLAN_COUNT)
        ]
        if len(chunks) == 1:
            group_result = dispatch_buyer_notification(
                chunks[0],
                actor_email,
                target_group_name=target_group,
                robot_name=robot_name,
                gateway=group_gateway,
                sync_already_done=True,
            )
        else:
            total_chunks = len(chunks)
            chunk_results: list[dict[str, object]] = []
            for idx, chunk_ids in enumerate(chunks, start=1):
                chunk_results.append(
                    dispatch_buyer_notification(
                        chunk_ids,
                        actor_email,
                        target_group_name=target_group,
                        robot_name=robot_name,
                        gateway=group_gateway,
                        sync_already_done=True,
                        chunk_suffix=f"chunk-{idx}-of-{total_chunks}",
                    )
                )
            group_result = {
                "ok": all(bool(item.get("ok")) for item in chunk_results),
                "status": chunk_results[-1].get("status"),
                "dryRun": False,
                "chunked": True,
                "chunkCount": total_chunks,
                "planIds": notify_ids,
                "planCount": len(notify_ids),
                "targetGroupName": target_group,
                "robotName": robot_name,
                "buyerNames": sorted(
                    {
                        str(buyer)
                        for item in chunk_results
                        for buyer in (item.get("buyerNames") or [])
                    },
                    key=lambda value: value.casefold(),
                ),
                "message": "\n\n---\n\n".join(
                    str(item.get("message") or "") for item in chunk_results
                ),
                "chunks": chunk_results,
            }
    if group_result is not None and unsynced_ids:
        group_result["unnotifiedPlanIds"] = unsynced_ids
        group_result["unnotifiedNote"] = f"{len(unsynced_ids)} 条计划钉钉表同步失败，没有列入群通知"

    return {
        "ok": True,
        "dryRun": False,
        "committedCount": len(committed_ids),
        "planIds": committed_ids,
        "plans": [plan_payload(p) for p in committed_plans],
        "dingtalkSync": sync_results,
        "groupNotification": group_result,
    }
