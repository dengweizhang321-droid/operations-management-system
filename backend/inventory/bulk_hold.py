"""Bulk hold management, >180d age auto-locks, and 151-180d early threshold warnings."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .errors import InventoryApiError
from .models import (
    InventoryAgeLine,
    InventoryBulkHold,
    InventoryImportBatch,
    InventoryStockLine,
)
from .revisions import bump_revision
from .warehouse_mapping import classify_warehouse
from .warehouse_mapping_service import effective_mapping
from .write_requests import lock_active_authority


WAREHOUSE_TYPES = frozenset(InventoryBulkHold.WAREHOUSE_TYPES)
HOLD_REASONS = frozenset(InventoryBulkHold.HOLD_REASONS)
MAX_BATCH = 500
AGE_LOCK_THRESHOLD_DAYS = 180
EARLY_WARNING_MIN_DAYS = 151
EARLY_WARNING_MAX_DAYS = 180


def _clean_warehouse_type(value: object) -> str:
    if not isinstance(value, str) or value.strip() not in WAREHOUSE_TYPES:
        raise InventoryApiError("warehouseType 必须是 jd_self_operated 或 own_warehouse")
    return value.strip()


def _clean_hold_reason(value: object, default: str = "manual_hold") -> str:
    if value is None or value == "":
        return default
    if not isinstance(value, str) or value.strip() not in HOLD_REASONS:
        raise InventoryApiError("holdReason 必须是 manual_hold、age_gt_180_lock 或 slow_moving")
    return value.strip()


def _clean_shop_name(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > 200:
        raise InventoryApiError("shopName 无效或超过 200 字符")
    return value.strip()


def _clean_note(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InventoryApiError("note 必须是字符串")
    note = value.strip()
    if len(note) > 1000:
        raise InventoryApiError("note 最多 1000 个字符")
    return note


def serialize_hold(row: InventoryBulkHold) -> dict[str, object]:
    return {
        "id": int(row.id),
        "warehouseType": row.warehouse_type,
        "shopName": row.shop_name,
        "skuCode": row.sku_code,
        "productCode": row.product_code,
        "holdReason": row.hold_reason,
        "note": row.note,
        "active": bool(row.active),
        "createdBy": row.created_by,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
        "releasedAt": row.released_at.isoformat() if row.released_at else None,
    }


def active_holds_map(
    warehouse_type: str,
    shop_name: str | None = None,
    *,
    include_cross_warehouse_age_locks: bool = True,
) -> dict[str, InventoryBulkHold]:
    wh_type = _clean_warehouse_type(warehouse_type)
    same_wh_q = Q(warehouse_type=wh_type)
    if shop_name is not None:
        cleaned_shop = _clean_shop_name(shop_name)
        if cleaned_shop:
            same_wh_q &= Q(shop_name=cleaned_shop) | Q(shop_name="")
        else:
            same_wh_q &= Q(shop_name="")
    if include_cross_warehouse_age_locks:
        qs = InventoryBulkHold.objects.filter(active=True).filter(
            same_wh_q | Q(hold_reason="age_gt_180_lock")
        )
    else:
        qs = InventoryBulkHold.objects.filter(active=True).filter(same_wh_q)
    result: dict[str, InventoryBulkHold] = {}
    for row in qs.order_by("id"):
        is_same_wh = row.warehouse_type == wh_type
        # Same-warehouse & shop-specific hold takes precedence when multiple holds match.
        if row.sku_code:
            prev = result.get(row.sku_code)
            if prev is None or (is_same_wh and (row.shop_name or prev.warehouse_type != wh_type)):
                result[row.sku_code] = row
        if row.product_code and row.product_code != row.sku_code:
            prev_p = result.get(row.product_code)
            if prev_p is None or (is_same_wh and (row.shop_name or prev_p.warehouse_type != wh_type)):
                result[row.product_code] = row
    return result


def active_hold_skus(
    warehouse_type: str,
    shop_name: str | None = None,
    *,
    include_cross_warehouse_age_locks: bool = True,
) -> set[str]:
    return set(
        active_holds_map(
            warehouse_type,
            shop_name=shop_name,
            include_cross_warehouse_age_locks=include_cross_warehouse_age_locks,
        ).keys()
    )


def list_holds(
    *,
    warehouse_type: str | None = None,
    shop_name: str | None = None,
    hold_reason: str | None = None,
    active_only: bool = True,
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, object]:
    if not 1 <= page <= 10_000 or not 1 <= page_size <= 200:
        raise InventoryApiError("停补名单分页参数无效")
    qs = InventoryBulkHold.objects.all()
    if active_only:
        qs = qs.filter(active=True)
    if warehouse_type:
        qs = qs.filter(warehouse_type=_clean_warehouse_type(warehouse_type))
    if shop_name is not None and shop_name.strip():
        qs = qs.filter(shop_name=_clean_shop_name(shop_name))
    if hold_reason:
        qs = qs.filter(hold_reason=_clean_hold_reason(hold_reason))
    if q and q.strip():
        term = q.strip()[:100]
        qs = qs.filter(
            Q(sku_code__icontains=term)
            | Q(product_code__icontains=term)
            | Q(shop_name__icontains=term)
            | Q(note__icontains=term)
        )
    active_qs = InventoryBulkHold.objects.filter(active=True)
    if warehouse_type:
        active_qs = active_qs.filter(warehouse_type=_clean_warehouse_type(warehouse_type))
    summary = {
        "activeCount": active_qs.count(),
        "manualCount": active_qs.filter(hold_reason="manual_hold").count(),
        "ageLockCount": active_qs.filter(hold_reason="age_gt_180_lock").count(),
        "slowMovingCount": active_qs.filter(hold_reason="slow_moving").count(),
    }
    ordered = qs.order_by("-active", "-created_at", "-id")
    total = ordered.count()
    offset = (page - 1) * page_size
    rows = list(ordered[offset : offset + page_size])
    return {
        "items": [serialize_hold(row) for row in rows],
        "summary": summary,
        "pagination": {
            "page": page,
            "pageSize": page_size,
            "total": total,
            "returned": len(rows),
            "totalPages": (total + page_size - 1) // page_size,
            "truncated": offset + len(rows) < total,
        },
    }


def _normalize_add_items(items: object, default_note: str) -> list[dict[str, str]]:
    if not isinstance(items, (list, tuple)) or not items:
        raise InventoryApiError("请至少提供一个待加入停补名单的 SKU")
    if len(items) > MAX_BATCH:
        raise InventoryApiError(f"单次最多加入 {MAX_BATCH} 个停补 SKU")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw in enumerate(items, start=1):
        if isinstance(raw, str):
            sku = raw.strip()
            product_code = ""
            note = default_note
        elif isinstance(raw, dict):
            raw_sku = raw.get("skuCode") if "skuCode" in raw else raw.get("sku_code")
            if not isinstance(raw_sku, str):
                raise InventoryApiError(f"第 {index} 项 skuCode 必须是字符串")
            sku = raw_sku.strip()
            raw_prod = raw.get("productCode") if "productCode" in raw else raw.get("product_code", "")
            if raw_prod is None:
                raw_prod = ""
            if not isinstance(raw_prod, str) or len(raw_prod.strip()) > 160:
                raise InventoryApiError(f"第 {index} 项 productCode 无效")
            product_code = raw_prod.strip()
            note = _clean_note(raw.get("note")) if raw.get("note") is not None else default_note
        else:
            raise InventoryApiError(f"第 {index} 项格式无效")
        if sku in seen:
            continue
        seen.add(sku)
        normalized.append({"skuCode": sku, "productCode": product_code, "note": note})
    return normalized


def add_holds(
    *,
    warehouse_type: str,
    shop_name: str = "",
    items: object,
    hold_reason: str = "manual_hold",
    note: str = "",
    actor_email: str = "",
) -> dict[str, object]:
    wh_type = _clean_warehouse_type(warehouse_type)
    shop = _clean_shop_name(shop_name)
    reason = _clean_hold_reason(hold_reason)
    default_note = _clean_note(note)
    candidates = _normalize_add_items(items, default_note)

    created: list[InventoryBulkHold] = []
    skipped: list[dict[str, str]] = []
    valid_candidates: list[dict[str, str]] = []
    for cand in candidates:
        sku = cand["skuCode"]
        if not sku or len(sku) > 160:
            skipped.append({"skuCode": sku, "reason": "invalid"})
        else:
            valid_candidates.append(cand)

    with transaction.atomic():
        lock_active_authority()
        existing = set(
            InventoryBulkHold.objects.select_for_update()
            .filter(
                active=True,
                warehouse_type=wh_type,
                shop_name=shop,
                sku_code__in=[c["skuCode"] for c in valid_candidates],
            )
            .values_list("sku_code", flat=True)
        )
        now = timezone.now()
        for cand in valid_candidates:
            sku = cand["skuCode"]
            if sku in existing:
                skipped.append({"skuCode": sku, "reason": "exists"})
                continue
            try:
                with transaction.atomic():
                    obj = InventoryBulkHold.objects.create(
                        warehouse_type=wh_type,
                        shop_name=shop,
                        sku_code=sku,
                        product_code=cand["productCode"],
                        hold_reason=reason,
                        note=cand["note"],
                        active=True,
                        created_by=(actor_email or "")[:320],
                        created_at=now,
                    )
                created.append(obj)
                existing.add(sku)
            except IntegrityError:
                skipped.append({"skuCode": sku, "reason": "exists"})
        if created:
            bump_revision({"kind": "bulk_hold_add", "count": len(created), "warehouseType": wh_type})

    return {
        "ok": True,
        "created": [serialize_hold(row) for row in created],
        "skipped": skipped,
        "createdCount": len(created),
        "skippedCount": len(skipped),
    }


def release_holds(
    *,
    hold_ids: object = None,
    warehouse_type: str | None = None,
    shop_name: str | None = None,
    sku_codes: object = None,
    actor_email: str = "",
) -> dict[str, object]:
    now = timezone.now()
    released_ids: list[int] = []
    with transaction.atomic():
        lock_active_authority()
        qs = InventoryBulkHold.objects.select_for_update().filter(active=True)
        if hold_ids is not None:
            if not isinstance(hold_ids, (list, tuple)) or not hold_ids:
                raise InventoryApiError("ids 必须是非空整数数组")
            if len(hold_ids) > MAX_BATCH:
                raise InventoryApiError(f"单次最多移出 {MAX_BATCH} 条记录")
            cleaned_ids: list[int] = []
            for raw_id in hold_ids:
                if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
                    raise InventoryApiError("ids 必须全部为正整数")
                if raw_id not in cleaned_ids:
                    cleaned_ids.append(raw_id)
            qs = qs.filter(id__in=cleaned_ids)
        else:
            if not warehouse_type or sku_codes is None:
                raise InventoryApiError("移出停补名单必须提供 ids 或 (warehouseType + skuCodes)")
            wh_type = _clean_warehouse_type(warehouse_type)
            if not isinstance(sku_codes, (list, tuple)) or not sku_codes or len(sku_codes) > MAX_BATCH:
                raise InventoryApiError("skuCodes 必须为 1 到 500 个非空字符串")
            cleaned_skus = []
            for raw_sku in sku_codes:
                if not isinstance(raw_sku, str) or not raw_sku.strip() or len(raw_sku.strip()) > 160:
                    raise InventoryApiError("skuCodes 包含无效 SKU")
                if raw_sku.strip() not in cleaned_skus:
                    cleaned_skus.append(raw_sku.strip())
            qs = qs.filter(warehouse_type=wh_type, sku_code__in=cleaned_skus)
            if shop_name is not None:
                qs = qs.filter(shop_name=_clean_shop_name(shop_name))

        rows = list(qs)
        for row in rows:
            row.active = False
            row.released_at = now
            row.relock_exempt = row.hold_reason == "age_gt_180_lock"
            row.save(update_fields=["active", "released_at", "relock_exempt"])
            released_ids.append(int(row.id))
        if released_ids:
            bump_revision({"kind": "bulk_hold_release", "count": len(released_ids), "actor": actor_email[:120]})

    return {
        "ok": True,
        "releasedCount": len(released_ids),
        "releasedIds": released_ids,
    }


def update_hold_note(hold_id: int, note: str, actor_email: str = "") -> dict[str, object]:
    if isinstance(hold_id, bool) or not isinstance(hold_id, int) or hold_id <= 0:
        raise InventoryApiError("停补记录 ID 无效")
    cleaned_note = _clean_note(note)
    with transaction.atomic():
        lock_active_authority()
        row = InventoryBulkHold.objects.select_for_update().filter(id=hold_id, active=True).first()
        if row is None:
            raise InventoryApiError("停补名单记录不存在或已移出", code="not_found", status=404)
        if row.note != cleaned_note:
            row.note = cleaned_note
            row.save(update_fields=["note"])
            bump_revision({"kind": "bulk_hold_update_note", "id": int(row.id), "actor": actor_email[:120]})
        return {"ok": True, "item": serialize_hold(row)}


def _latest_completed_batch(dataset: str) -> InventoryImportBatch | None:
    owned = (
        InventoryStockLine.objects.values("batch_id")
        if dataset == "stock"
        else InventoryAgeLine.objects.values("batch_id")
    )
    return (
        InventoryImportBatch.objects.filter(dataset=dataset, status="completed", id__in=owned)
        .order_by("-snapshot_date", "-completed_at", "-id")
        .first()
    )


def collect_age_snapshot_rows() -> list[dict[str, Any]]:
    age_batch = _latest_completed_batch("age")
    stock_batch = _latest_completed_batch("stock") if age_batch is None else None
    source_rows: list[Any]
    if age_batch is not None:
        source_rows = list(
            InventoryAgeLine.objects.filter(batch_id=age_batch.id).order_by("product_code", "warehouse", "id")
        )
    elif stock_batch is not None:
        source_rows = list(
            InventoryStockLine.objects.filter(batch_id=stock_batch.id).order_by("product_code", "warehouse", "id")
        )
    else:
        return []

    mapping = effective_mapping()
    rows: list[dict[str, Any]] = []
    for raw in source_rows:
        warehouse = str(raw.warehouse or "").strip()
        if warehouse == "刷刷仓":
            continue
        classified = classify_warehouse(
            warehouse,
            stored_type=str(raw.warehouse_type or ""),
            stored_category=str(getattr(raw, "warehouse_category", "")),
            stored_include_in_inventory=bool(getattr(raw, "include_in_inventory", True)),
            mapping=mapping,
        )
        if not classified.include_in_inventory:
            continue
        wh_type = "jd_self_operated" if classified.category == "selfOperated" else "own_warehouse"
        available = int(raw.available_quantity or 0)
        unit_cost = int(raw.unit_cost_cents or 0)
        stock_value = getattr(raw, "stock_value_cents", None)
        if stock_value is None:
            stock_value = max(available, 0) * unit_cost
        rows.append(
            {
                "skuCode": str(raw.product_code),
                "productCode": str(raw.product_code),
                "productName": str(raw.product_name or raw.product_code),
                "warehouse": warehouse,
                "warehouseType": wh_type,
                "shopName": "",
                "availableQuantity": available,
                "inventoryAgeDays": raw.inventory_age_days,
                "sales7dQuantity": raw.sales_7d_quantity,
                "sales30dQuantity": raw.sales_30d_quantity,
                "stockValueCents": int(stock_value or 0),
                "snapshotDate": raw.snapshot_date.isoformat() if raw.snapshot_date else None,
            }
        )
    return rows


def evaluate_age_locks_and_warnings(
    age_rows: list[dict[str, Any]] | None = None,
    *,
    auto_lock: bool = True,
    actor_email: str = "system:age_lock",
    warehouse_type_default: str = "own_warehouse",
    shop_name: str = "",
) -> dict[str, object]:
    """Enforce >180d age locks (`age_gt_180_lock`) and emit 151-180d zero-sales warnings.

    With the full system snapshot (`age_rows is None`) an age lock is also released once every
    observed row of that SKU is back within the threshold or sold out. SKUs missing from the
    snapshot, or with stock of unknown age, stay locked. A lock that a person released is not
    applied again until the SKU has dropped back within the threshold once.
    """
    rows = collect_age_snapshot_rows() if age_rows is None else age_rows
    default_wh_type = _clean_warehouse_type(warehouse_type_default)
    default_shop = _clean_shop_name(shop_name)

    gt_180_candidates: dict[tuple[str, str, str], dict[str, Any]] = {}
    observed_keys: set[tuple[str, str, str]] = set()
    unknown_age_keys: set[tuple[str, str, str]] = set()
    early_warnings: list[dict[str, Any]] = []

    for row in rows:
        available = int(row.get("availableQuantity") or 0)
        age_days = row.get("inventoryAgeDays")
        sku_code = str(row.get("skuCode") or row.get("productCode") or "").strip()
        if not sku_code or len(sku_code) > 160:
            continue
        product_code = str(row.get("productCode") or sku_code).strip()[:160]
        warehouse = str(row.get("warehouse") or "").strip()
        explicit_wh_type = row.get("warehouseType")
        if explicit_wh_type is not None and str(explicit_wh_type).strip() in WAREHOUSE_TYPES:
            wh_type = str(explicit_wh_type).strip()
        elif "自营" in warehouse:
            wh_type = "jd_self_operated"
        else:
            wh_type = default_wh_type
        row_shop = _clean_shop_name(row.get("shopName") if row.get("shopName") is not None else default_shop)
        key = (wh_type, row_shop, sku_code)
        observed_keys.add(key)
        if available <= 0:
            continue
        if age_days is not None and (isinstance(age_days, bool) or not isinstance(age_days, int)):
            try:
                age_days = int(age_days)
            except (TypeError, ValueError):
                age_days = None
        if age_days is None:
            unknown_age_keys.add(key)
            continue
        sales_30d = row.get("sales30dQuantity")
        sales_7d = row.get("sales7dQuantity")
        stock_value_cents = int(row.get("stockValueCents") or 0)
        product_name = str(row.get("productName") or product_code).strip()

        if age_days > AGE_LOCK_THRESHOLD_DAYS:
            existing_entry = gt_180_candidates.get(key)
            if existing_entry is None or age_days > int(existing_entry["inventoryAgeDays"]):
                gt_180_candidates[key] = {
                    "warehouseType": wh_type,
                    "shopName": row_shop,
                    "skuCode": sku_code,
                    "productCode": product_code,
                    "productName": product_name,
                    "warehouse": warehouse,
                    "availableQuantity": available,
                    "inventoryAgeDays": age_days,
                    "sales30dQuantity": sales_30d,
                    "stockValueCents": stock_value_cents,
                }
        elif EARLY_WARNING_MIN_DAYS <= age_days <= EARLY_WARNING_MAX_DAYS:
            zero_recent_sales = (
                (sales_30d is not None and int(sales_30d) <= 0)
                or (sales_30d is None and sales_7d is not None and int(sales_7d) <= 0)
            )
            if zero_recent_sales:
                days_left = (AGE_LOCK_THRESHOLD_DAYS + 1) - age_days
                early_warnings.append(
                    {
                        "warningCode": "AGE_151_180_ZERO_SALES",
                        "skuCode": sku_code,
                        "productCode": product_code,
                        "productName": product_name,
                        "warehouse": warehouse,
                        "warehouseType": wh_type,
                        "shopName": row_shop,
                        "availableQuantity": available,
                        "inventoryAgeDays": age_days,
                        "daysTo180Threshold": days_left,
                        "sales7dQuantity": int(sales_7d) if sales_7d is not None else None,
                        "sales30dQuantity": int(sales_30d) if sales_30d is not None else None,
                        "stockValueCents": stock_value_cents,
                        "recommendation": (
                            f"库龄 {age_days} 天（距 180 天长库龄锁仓线仅 {days_left} 天）"
                            "且近 30 天零动销，建议提前促销、调拨或清退。"
                        ),
                    }
                )

    early_warnings.sort(
        key=lambda item: (
            -int(item["inventoryAgeDays"]),
            -int(item["stockValueCents"]),
            str(item["skuCode"]),
            str(item["warehouse"]),
        )
    )

    # Caller-supplied rows may be a partial list, so only the system snapshot can clear a lock.
    cleared_keys = (
        observed_keys - set(gt_180_candidates) - unknown_age_keys if age_rows is None else set()
    )

    newly_locked: list[dict[str, object]] = []
    auto_released: list[dict[str, object]] = []
    already_locked_count = 0
    exempt_count = 0
    if auto_lock and (gt_180_candidates or cleared_keys):
        now = timezone.now()
        with transaction.atomic():
            lock_active_authority()
            existing_active: set[tuple[str, str, str]] = set()
            exempt_keys: set[tuple[str, str, str]] = set()
            for row in InventoryBulkHold.objects.select_for_update().filter(
                Q(active=True) | Q(relock_exempt=True)
            ):
                key = (row.warehouse_type, row.shop_name, row.sku_code)
                if key in cleared_keys and not row.active:
                    row.relock_exempt = False
                    row.save(update_fields=["relock_exempt"])
                elif key in cleared_keys and row.hold_reason == "age_gt_180_lock":
                    row.active = False
                    row.released_at = now
                    row.note = f"{row.note}｜库龄已降回 {AGE_LOCK_THRESHOLD_DAYS} 天以内或已售完，自动解除"[-1000:]
                    row.save(update_fields=["active", "released_at", "note"])
                    auto_released.append(serialize_hold(row))
                elif row.active:
                    existing_active.add(key)
                else:
                    exempt_keys.add(key)
            for key in sorted(gt_180_candidates):
                cand = gt_180_candidates[key]
                if key in existing_active:
                    already_locked_count += 1
                    continue
                if key in exempt_keys:
                    exempt_count += 1
                    continue
                note = (
                    f"库龄 {cand['inventoryAgeDays']} 天超过 180 天自动停补锁定"
                    + (f"（{cand['warehouse']}，可用 {cand['availableQuantity']} 件）" if cand["warehouse"] else "")
                )[:1000]
                try:
                    with transaction.atomic():
                        hold = InventoryBulkHold.objects.create(
                            warehouse_type=cand["warehouseType"],
                            shop_name=cand["shopName"],
                            sku_code=cand["skuCode"],
                            product_code=cand["productCode"],
                            hold_reason="age_gt_180_lock",
                            note=note,
                            active=True,
                            created_by=(actor_email or "system:age_lock")[:320],
                            created_at=now,
                        )
                    newly_locked.append(serialize_hold(hold))
                    existing_active.add(key)
                except IntegrityError:
                    already_locked_count += 1
            if newly_locked or auto_released:
                bump_revision(
                    {
                        "kind": "bulk_hold_age_gt_180_lock",
                        "count": len(newly_locked),
                        "released": len(auto_released),
                    }
                )

    return {
        "ok": True,
        "gt180Count": len(gt_180_candidates),
        "gt180Items": [gt_180_candidates[k] for k in sorted(gt_180_candidates)],
        "newlyLockedCount": len(newly_locked),
        "alreadyLockedCount": already_locked_count,
        "newlyLocked": newly_locked,
        "autoReleasedCount": len(auto_released),
        "autoReleased": auto_released,
        "manualReleaseExemptCount": exempt_count,
        "earlyWarningCount": len(early_warnings),
        "earlyWarnings": early_warnings,
    }
