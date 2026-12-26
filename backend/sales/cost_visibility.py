"""Unified cost & margin redaction for store-bound accounts without cost permission.

Rule: redaction replaces cost/margin/profit/supplier/break-even values with
``None`` (NEVER ``0``) and marks the top-level response with ``costHidden: True``.
Accounts with ``can_view_cost=True`` (admins and authorized store managers) pass
through untouched.
"""

from __future__ import annotations

import re
from typing import Any

from .query import SalesAccessError


COST_EXACT_KEYS = frozenset({
    "costAmountCents",
    "grossProfitCents",
    "grossMarginRate",
    "untaxedGrossProfitCents",
    "untaxedGrossProfit",
    "untaxedGrossMarginRate",
    "untaxedGrossMarginBps",
    "breakEvenRoi",
    "afterMarginProfitCents",
    "postMarginProfitCents",
    "estimatedGrossMarginRate",
    "supplierName",
    "supplier",
    "purchasePriceCents",
    "purchasePrice",
    "settlementPriceCents",
    "settlementPrice",
    "inventoryValueCents",
    "inventoryValue",
    "cost_amount_cents",
    "gross_profit_cents",
    "gross_margin_rate",
    "untaxed_gross_profit_cents",
    "untaxed_gross_margin_rate",
    "untaxed_gross_margin_bps",
    "break_even_roi",
    "after_margin_profit_cents",
    "estimated_gross_margin_rate",
    "supplier_name",
    "purchase_price_cents",
    "purchase_price",
    "settlement_price_cents",
    "settlement_price",
    "inventory_value_cents",
    "inventory_value",
    "grossMarginBps",
    "gross_margin_bps",
    "cost",
    "costCents",
    "cost_cents",
    "costPriceCents",
    "cost_price_cents",
    "absoluteCostCents",
    "absolute_cost_cents",
    "reportedGrossProfitCents",
    "reported_gross_profit_cents",
    "netCostCents",
    "net_cost_cents",
    "orderMargin",
    "largeMargin",
    "largeMarginRate",
})

_COST_KEY_RE = re.compile(
    r"(?:cost_?amount|gross_?profit|gross_?margin|untaxed_?gross|break_?even_?roi|"
    r"after_?margin_?profit|post_?margin_?profit|estimated_?gross_?margin|"
    r"purchase_?price|settlement_?price|inventory_?value|supplier_?name)",
    re.IGNORECASE,
)

_COST_SORT_RE = re.compile(
    r"(?:cost|profit|margin|break_?even|supplier|purchase|settlement|inventory_?value)",
    re.IGNORECASE,
)

COST_SORT_KEYS = frozenset({
    "costAmountCents",
    "grossProfitCents",
    "grossMarginRate",
    "untaxedGrossProfitCents",
    "untaxedGrossMarginRate",
    "breakEvenRoi",
    "cost_amount_cents",
    "gross_profit_cents",
    "gross_margin_rate",
    "untaxed_gross_profit_cents",
    "break_even_roi",
})

_COST_HINT_RE = re.compile(r"(?:没有成本|无成本|缺成本|成本缺失|未录入成本|缺少成本)")


def should_hide_cost(principal: Any) -> bool:
    if principal is None:
        return False
    return not bool(getattr(principal, "can_view_cost", True))


def is_cost_field_key(key: str) -> bool:
    return key in COST_EXACT_KEYS or _COST_KEY_RE.search(key) is not None


def assert_cost_sort_allowed(sort_by: str | None, principal: Any) -> None:
    """Reject sorting by cost/margin/profit fields when cost visibility is off."""
    if not should_hide_cost(principal) or not sort_by:
        return
    normalized = sort_by.strip().lstrip("+-").strip()
    if normalized in COST_SORT_KEYS or _COST_KEY_RE.search(normalized) or _COST_SORT_RE.search(normalized):
        raise SalesAccessError("当前账号无权按成本或毛利排序")


def _strip_value(value: Any, *, key_name: str = "") -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and is_cost_field_key(k):
                cleaned[k] = None
            elif isinstance(k, str) and k in {"limitations", "warnings", "notes"} and isinstance(v, list):
                cleaned[k] = [
                    item for item in v
                    if not (isinstance(item, str) and _COST_HINT_RE.search(item))
                ]
            else:
                cleaned[k] = _strip_value(v, key_name=k if isinstance(k, str) else "")
        return cleaned
    if isinstance(value, list):
        return [_strip_value(item, key_name=key_name) for item in value]
    if isinstance(value, str) and _COST_HINT_RE.search(value):
        return ""
    return value


def apply_cost_visibility(payload: Any, principal: Any) -> Any:
    """Return payload untouched if cost is allowed; otherwise return redacted copy with costHidden=True."""
    if not should_hide_cost(principal):
        return payload
    cleaned = _strip_value(payload)
    if isinstance(cleaned, dict):
        cleaned["costHidden"] = True
    return cleaned
