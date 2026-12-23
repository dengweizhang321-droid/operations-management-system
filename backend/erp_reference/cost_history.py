"""Historical effective unit cost queries and versioned upserts."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q

from .errors import ErpReferenceApiError
from .models import ErpProductCostHistory


VALID_SOURCE_KINDS = frozenset(ErpProductCostHistory.SOURCE_KINDS)


def _normalize_code(product_code: object) -> str:
    if not isinstance(product_code, str) or not product_code.strip():
        raise ErpReferenceApiError("货品编码不能为空")
    code = product_code.strip()
    if len(code) > 512:
        raise ErpReferenceApiError("货品编码长度超出限制")
    return code


def _normalize_date(value: date | str, label: str = "日期") -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError as err:
            raise ErpReferenceApiError(f"{label}格式无效，须为 YYYY-MM-DD") from err
    raise ErpReferenceApiError(f"{label}格式无效")


def serialize_cost_version(row: ErpProductCostHistory) -> dict[str, Any]:
    return {
        "id": row.id,
        "productCode": row.product_code,
        "effectiveFrom": row.effective_from.isoformat(),
        "effectiveTo": row.effective_to.isoformat() if row.effective_to else None,
        "unitCostCents": int(row.unit_cost_cents),
        "costCurrency": row.cost_currency,
        "sourceKind": row.source_kind,
        "sourceRef": row.source_ref,
        "createdBy": row.created_by,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
    }


def get_effective_cost(
    product_code: str,
    target_date: date | str,
) -> ErpProductCostHistory | None:
    """Return the active cost version where effective_from <= target_date and (effective_to is null or effective_to >= target_date)."""
    code = _normalize_code(product_code)
    day = _normalize_date(target_date, "目标日期")
    return (
        ErpProductCostHistory.objects.filter(
            product_code=code,
            effective_from__lte=day,
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=day))
        .order_by("-effective_from", "-id")
        .first()
    )


def get_effective_costs_bulk(
    product_codes: Iterable[str],
    target_date: date | str,
) -> dict[str, ErpProductCostHistory]:
    """Batch-resolve effective cost records for multiple product codes on target_date."""
    day = _normalize_date(target_date, "目标日期")
    codes = sorted({_normalize_code(code) for code in product_codes if str(code or "").strip()})
    if not codes:
        return {}
    rows = (
        ErpProductCostHistory.objects.filter(
            product_code__in=codes,
            effective_from__lte=day,
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=day))
        .order_by("product_code", "-effective_from", "-id")
    )
    resolved: dict[str, ErpProductCostHistory] = {}
    for row in rows:
        if row.product_code not in resolved:
            resolved[row.product_code] = row
    return resolved


def upsert_cost_version(
    product_code: str,
    effective_from: date | str,
    unit_cost_cents: int,
    *,
    cost_currency: str = "CNY",
    source_kind: str = "erp_import",
    source_ref: str = "",
    created_by: str = "",
    effective_to: date | str | None = None,
) -> tuple[ErpProductCostHistory, bool]:
    """Insert or update a historical cost version while closing prior open-ended intervals cleanly."""
    code = _normalize_code(product_code)
    start_day = _normalize_date(effective_from, "生效开始日期")
    end_day = _normalize_date(effective_to, "生效结束日期") if effective_to is not None else None
    if end_day is not None and end_day < start_day:
        raise ErpReferenceApiError("生效结束日期不能早于生效开始日期")
    if isinstance(unit_cost_cents, bool) or not isinstance(unit_cost_cents, int) or unit_cost_cents < 0:
        raise ErpReferenceApiError("单位成本（分）必须为非负整数")
    currency = (cost_currency or "CNY").strip().upper()
    if not currency or len(currency) > 16:
        raise ErpReferenceApiError("币种代码无效")
    kind = (source_kind or "").strip()
    if kind not in VALID_SOURCE_KINDS:
        raise ErpReferenceApiError(f"成本来源类型无效: {kind}")
    ref = (source_ref or "").strip()[:200]
    actor = (created_by or "").strip().lower()[:320]

    with transaction.atomic():
        next_version = (
            ErpProductCostHistory.objects.select_for_update()
            .filter(product_code=code, effective_from__gt=start_day)
            .order_by("effective_from")
            .first()
        )
        if end_day is not None and next_version is not None and end_day >= next_version.effective_from:
            raise ErpReferenceApiError(
                f"生效结束日期 {end_day.isoformat()} 不能与后续版本生效日期 {next_version.effective_from.isoformat()} 重叠"
            )

        existing = (
            ErpProductCostHistory.objects.select_for_update()
            .filter(product_code=code, effective_from=start_day)
            .first()
        )
        if existing is not None:
            existing.unit_cost_cents = unit_cost_cents
            existing.cost_currency = currency
            existing.source_kind = kind
            existing.source_ref = ref
            existing.created_by = actor
            if end_day is not None:
                existing.effective_to = end_day
            existing.save()
            return existing, False

        # Close any prior open-ended or overlapping version cleanly at start_day - 1.
        prior_overlapping = list(
            ErpProductCostHistory.objects.select_for_update()
            .filter(product_code=code, effective_from__lt=start_day)
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start_day))
            .order_by("effective_from")
        )
        close_day = start_day - timedelta(days=1)
        for prior in prior_overlapping:
            prior.effective_to = close_day
            prior.save(update_fields=["effective_to"])

        # If backfilling before a later version and no explicit end_day was passed,
        # bound this new historical version at next_version.effective_from - 1.
        if end_day is None and next_version is not None:
            end_day = next_version.effective_from - timedelta(days=1)

        created = ErpProductCostHistory.objects.create(
            product_code=code,
            effective_from=start_day,
            effective_to=end_day,
            unit_cost_cents=unit_cost_cents,
            cost_currency=currency,
            source_kind=kind,
            source_ref=ref,
            created_by=actor,
        )
        return created, True


def list_cost_history(product_code: str) -> list[dict[str, Any]]:
    code = _normalize_code(product_code)
    rows = ErpProductCostHistory.objects.filter(product_code=code).order_by("-effective_from", "-id")
    return [serialize_cost_version(row) for row in rows]
