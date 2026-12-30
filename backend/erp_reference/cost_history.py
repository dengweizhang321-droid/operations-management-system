"""Historical effective unit cost queries and versioned upserts."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.db import transaction
from django.db.models import Q

from .errors import ErpReferenceApiError
from .models import ErpComboItem, ErpProductCostHistory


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


def resolve_effective_costs_with_combo_bom(
    product_codes: Iterable[str],
    target_date: date | str,
) -> dict[str, dict[str, Any]]:
    """Resolve effective unit costs via direct ledger lookup with single-level fail-closed combo BOM penetration.

    Direct hits in ``ErpProductCostHistory`` take precedence and are serialized with
    ``serialize_cost_version``. Missing codes fall back to single-level ``ErpComboItem`` BOM lookup:
    a combo parent resolves ONLY when it has >= 1 child, every child has a positive
    ``child_quantity_milli``, no self-reference exists, EVERY child has a direct effective
    cost record on ``target_date`` (nested combo-of-combo children without direct cost records
    fail closed safely), and all children share the same currency.
    Otherwise the combo fails closed and is omitted from the result.
    """
    day = _normalize_date(target_date, "目标日期")
    codes = sorted({_normalize_code(code) for code in product_codes if str(code or "").strip()})
    if not codes:
        return {}

    direct_rows = get_effective_costs_bulk(codes, day)
    resolved: dict[str, dict[str, Any]] = {
        code: serialize_cost_version(row)
        for code, row in direct_rows.items()
    }
    missing = [code for code in codes if code not in resolved]
    if not missing:
        return resolved

    combo_items = list(
        ErpComboItem.objects.filter(parent_code__in=missing).order_by("parent_code", "child_code")
    )
    if not combo_items:
        return resolved

    children_by_parent: dict[str, list[ErpComboItem]] = {}
    for item in combo_items:
        children_by_parent.setdefault(item.parent_code, []).append(item)

    valid_parents: list[tuple[str, list[tuple[ErpComboItem, str, int]]]] = []
    all_child_codes: set[str] = set()
    for parent_code in sorted(children_by_parent):
        children = children_by_parent[parent_code]
        if not children:
            continue
        parsed_children: list[tuple[ErpComboItem, str, int]] = []
        valid_structure = True
        for child in children:
            child_code = (child.child_code or "").strip()
            qty_raw = child.child_quantity_milli
            if (
                not child_code
                or len(child_code) > 512
                or child_code == parent_code
                or isinstance(qty_raw, bool)
                or not isinstance(qty_raw, int)
                or qty_raw <= 0
            ):
                valid_structure = False
                break
            parsed_children.append((child, child_code, qty_raw))
        if not valid_structure or not parsed_children:
            continue
        valid_parents.append((parent_code, parsed_children))
        for _child, child_code, _qty in parsed_children:
            all_child_codes.add(child_code)

    if not valid_parents or not all_child_codes:
        return resolved

    child_costs = get_effective_costs_bulk(all_child_codes, day)

    for parent_code, parsed_children in valid_parents:
        total_cents_decimal = Decimal("0")
        currencies: set[str] = set()
        effective_from_dates: list[date] = []
        effective_to_dates: list[date] = []
        bom_components: list[dict[str, Any]] = []
        complete = True

        for child, child_code, qty_milli in parsed_children:
            child_cost = child_costs.get(child_code)
            if child_cost is None:
                complete = False
                break
            child_currency = (child_cost.cost_currency or "").strip().upper()
            if not child_currency:
                complete = False
                break
            currencies.add(child_currency)
            if len(currencies) > 1:
                complete = False
                break
            child_unit_cents = int(child_cost.unit_cost_cents)
            if child_unit_cents < 0:
                complete = False
                break
            component_exact = (
                Decimal(child_unit_cents) * Decimal(qty_milli) / Decimal(1000)
            )
            total_cents_decimal += component_exact
            effective_from_dates.append(child_cost.effective_from)
            if child_cost.effective_to is not None:
                effective_to_dates.append(child_cost.effective_to)
            bom_components.append(
                {
                    "childCode": child_code,
                    "childName": child.child_name,
                    "childQuantityMilli": qty_milli,
                    "unitCostCents": child_unit_cents,
                    "costCurrency": child_currency,
                    "extendedCostCents": int(
                        component_exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                    ),
                    "effectiveFrom": child_cost.effective_from.isoformat(),
                    "effectiveTo": (
                        child_cost.effective_to.isoformat()
                        if child_cost.effective_to
                        else None
                    ),
                }
            )

        if not complete or len(currencies) != 1 or not effective_from_dates:
            continue

        total_cents = int(
            total_cents_decimal.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        if total_cents < 0:
            continue

        currency = next(iter(currencies))
        effective_from = max(effective_from_dates)
        effective_to = min(effective_to_dates) if effective_to_dates else None
        resolved[parent_code] = {
            "id": None,
            "productCode": parent_code,
            "effectiveFrom": effective_from.isoformat(),
            "effectiveTo": effective_to.isoformat() if effective_to else None,
            "unitCostCents": total_cents,
            "costCurrency": currency,
            "sourceKind": "combo_bom",
            "sourceRef": f"combo_bom:{parent_code}",
            "createdBy": "",
            "createdAt": None,
            "resolvedVia": "combo_bom",
            "bomComponents": bom_components,
        }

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
