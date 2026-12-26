"""Jackyun bundle (组合装) attribution for the category subdivision analysis.

A mapped code may be a Jackyun combo parent (e.g. 开水器 + 底座). Orders carry
child codes and may carry the combo parent code in ``online_spec_code``. The
bundles are inferred with the same rules as ``products/combinations.py``
(商品经营 › 组合装):

* explicit 1A matching first: lines whose ``online_spec_code`` is a mapped
  combo parent code are attributed to that parent (set count follows full ratio
  when satisfied, otherwise primary-equipment presence);
* ratio fallback for remaining lines within one platform/shop/channel/order and
  one sign (positive sales and returns are matched separately);
* parents with more distinct children are tried first, then by parent code;
  every child piece is consumed once;
* whole sets only, honouring fractional ERP ratios;
* amounts split by cumulative integer allocation, so no cent is lost;
* partial child returns on the same order roll amounts/costs back into the
  original bundle parent (2A: returning the primary equipment child deducts
  sets, while returning an accessory/base/gift keeps sets unchanged).
"""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from math import lcm
from typing import Any, Callable, Iterable

from .query import SalesRequestError

MAX_RELATIONS = 20_000
MAX_LINES = 200_000
COMBO_CATEGORY = "组合装（子件凑套）"
AMOUNT_FIELDS = ("allocated_amount_cents", "cost_amount_cents", "gross_profit_cents")
LINE_FIELDS = (
    "source_line_key", "order_no", "online_order_no", "online_spec_code", "platform", "shop_name", "channel",
    "product_code", "product_name", "quantity", "business_date", "resolved_category", "is_net_quantity_row",
    *AMOUNT_FIELDS,
)
_LOWEST_AUXILIARY_CATEGORIES = frozenset({"赠品配件", "包材"})
_ACCESSORY_CATEGORIES = frozenset({"配件", "开水器底座"})


def _category_tier(category: object) -> int:
    text = str(category or "").strip()
    if not text or text == "未分类":
        return 0
    if text in _LOWEST_AUXILIARY_CATEGORIES or text.endswith("包材"):
        return 1
    if text in _ACCESSORY_CATEGORIES or text.endswith(("配件", "底座")):
        return 2
    return 3


def _compute_primary_children(
    definitions: dict[str, dict[str, Any]],
    lines: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, int]]:
    unit_cost: dict[str, float] = {}
    unit_price: dict[str, float] = {}
    sales_cat: dict[str, str] = {}
    for line in lines:
        code = str(line["product_code"])
        qty = abs(int(line["quantity"]))
        cat = str(line.get("resolved_category") or "").strip()
        if cat and code not in sales_cat:
            sales_cat[code] = cat
        if qty > 0:
            c_unit = abs(int(line.get("cost_amount_cents") or 0)) / qty
            p_unit = abs(int(line.get("allocated_amount_cents") or 0)) / qty
            if c_unit > unit_cost.get(code, 0.0):
                unit_cost[code] = c_unit
            if p_unit > unit_price.get(code, 0.0):
                unit_price[code] = p_unit

    primary: dict[str, str] = {}
    max_tier: dict[str, int] = {}
    for parent, item in definitions.items():
        ratios: dict[str, Fraction] = item["ratios"]
        ranked = sorted(
            ratios.items(),
            key=lambda pair: (
                -_category_tier(sales_cat.get(pair[0], "")),
                -(unit_cost.get(pair[0], 0.0) * float(pair[1])),
                -(unit_price.get(pair[0], 0.0) * float(pair[1])),
                pair[0].encode("utf-8"),
            ),
        )
        best_code = ranked[0][0]
        primary[parent] = best_code
        max_tier[parent] = _category_tier(sales_cat.get(best_code, ""))
    return primary, max_tier


def _spec_group_sets(
    parent: str,
    spec_lines: list[dict[str, Any]],
    counts_by_line: dict[str, int],
    definitions: dict[str, dict[str, Any]],
    primary_child: dict[str, str],
    max_tier: dict[str, int],
    sign: int,
) -> int:
    ratios: dict[str, Fraction] = {
        code: Fraction(ratio) for code, ratio in definitions[parent]["ratios"].items()
    }
    qty_by_code: dict[str, int] = defaultdict(int)
    for line in spec_lines:
        qty_by_code[str(line["product_code"])] += counts_by_line[str(line["source_line_key"])]
    if all(qty_by_code.get(code, 0) > 0 for code in ratios):
        step = lcm(*(ratio.denominator for ratio in ratios.values()))
        full_sets = min((qty_by_code[code] // ratio for code, ratio in ratios.items()), default=0)
        full_sets = int(full_sets) // step * step
        if full_sets > 0:
            return full_sets

    p_child = primary_child[parent]
    p_qty = qty_by_code.get(p_child, 0)
    if p_qty > 0:
        p_ratio = ratios[p_child]
        derived = int(Fraction(p_qty) // p_ratio)
        return derived if derived > 0 else (1 if p_ratio <= 1 else 0)

    if max_tier.get(parent, 0) >= 3:
        main_qty = sum(
            counts_by_line[str(line["source_line_key"])]
            for line in spec_lines
            if counts_by_line[str(line["source_line_key"])] > 0
            and _category_tier(line.get("resolved_category")) >= 3
        )
        return main_qty if main_qty > 0 else 0

    distinct_positive = sum(1 for q in qty_by_code.values() if q > 0)
    if sign > 0 and distinct_positive >= len(ratios) and len(ratios) > 0:
        return min(q for q in qty_by_code.values() if q > 0)
    return 0


def combo_definitions(resolve_target: Callable[[str, str], str | None]) -> dict[str, dict[str, Any]]:
    """Combo parents whose own code maps into the selected major: code -> {name, target, children}."""
    from erp_reference.models import ErpComboItem

    relations = list(ErpComboItem.objects.order_by("parent_code", "child_code").values(
        "parent_code", "parent_name", "child_code", "child_quantity_milli")[: MAX_RELATIONS + 1])
    if len(relations) > MAX_RELATIONS:
        raise SalesRequestError(f"组合装配比超过 {MAX_RELATIONS} 条，暂不支持")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for relation in relations:
        grouped[relation["parent_code"]].append(relation)
    definitions: dict[str, dict[str, Any]] = {}
    for parent, children in grouped.items():
        target = resolve_target(parent, children[0]["parent_name"] or "")
        if not target:
            continue
        definitions[parent] = {
            "name": children[0]["parent_name"] or parent, "target": target,
            "ratios": {child["child_code"]: Fraction(int(child["child_quantity_milli"]), 1000) for child in children},
        }
    return definitions


def child_codes(definitions: dict[str, dict[str, Any]]) -> list[str]:
    return sorted({code for item in definitions.values() for code in item["ratios"]})


def allocate(lines: Iterable[dict[str, Any]], definitions: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return consumed pieces: {line, parent, quantity (pieces), sets (only on the set's first piece), amounts}.

    Uses ``online_order_no`` first (falling back to ``order_no``) so split-shipment
    bundles join within the same platform order. Explicit ``online_spec_code``
    combo attribution (1A) runs before ratio inference. Positive sales are
    matched before negative returns so partial child returns roll back into the
    original bundle parent (2A: deducting sets only when returning the primary
    equipment child).
    """
    materialized = [line for line in lines if line["quantity"]]
    ordered = sorted(definitions, key=lambda code: (-len(definitions[code]["ratios"]), code.encode("utf-8")))
    priority = {code: index for index, code in enumerate(ordered)}
    parents_by_child: dict[str, set[str]] = defaultdict(set)
    for parent, item in definitions.items():
        for child in item["ratios"]:
            parents_by_child[child].add(parent)
    primary_child, max_tier = _compute_primary_children(definitions, materialized)

    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for line in materialized:
        order_identity = (line.get("online_order_no") or "").strip() or (line.get("order_no") or "").strip()
        has_order_identity = bool(order_identity)
        identity = order_identity or line["source_line_key"]
        sign = -1 if line["quantity"] < 0 else 1
        groups[(line["platform"], line["shop_name"], line["channel"], identity, has_order_identity, sign)].append(line)

    pieces: list[dict[str, Any]] = []
    # Track positive bundle allocations per (platform, shop, channel, order_identity, child_code)
    # as [[parent, remaining_returnable_qty], ...] so partial child returns can be attributed back.
    positive_consumed: dict[tuple[str, str, str, str, str], list[list[Any]]] = defaultdict(list)
    positive_order_parents: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)

    def record_consumption(order_key: tuple[str, str, str, str], parent: str, code: str, qty: int, sign: int) -> None:
        order_child_key = (*order_key, code)
        if sign > 0:
            positive_consumed[order_child_key].append([parent, qty])
            if parent not in positive_order_parents[order_key]:
                positive_order_parents[order_key].append(parent)
        else:
            to_deduct = qty
            for entry in positive_consumed.get(order_child_key, ()):
                if entry[0] == parent and entry[1] > 0:
                    used = min(to_deduct, entry[1])
                    entry[1] -= used
                    to_deduct -= used
                    if not to_deduct:
                        break

    # Process positive groups before negative groups so return groups can see
    # which bundle parent originally consumed each child piece on the same order.
    sorted_group_items = sorted(groups.items(), key=lambda item: (0 if item[0][5] > 0 else 1, item[0][:4]))
    for (platform, shop_name, channel, identity, has_order_identity, sign), members in sorted_group_items:
        order_key = (platform, shop_name, channel, identity)
        members.sort(key=lambda line: line["source_line_key"])
        remaining = {line["source_line_key"]: abs(int(line["quantity"])) for line in members}
        taken = {line["source_line_key"]: {field: 0 for field in AMOUNT_FIELDS} for line in members}

        def take(line: dict[str, Any], count: int) -> dict[str, int]:
            key = line["source_line_key"]
            original = abs(int(line["quantity"]))
            remaining[key] -= count
            parts = {}
            for field in AMOUNT_FIELDS:
                target = int(Fraction(int(line[field] or 0) * (original - remaining[key]), original))
                parts[field] = target - taken[key][field]
                taken[key][field] = target
            return parts

        # PASS 1 (1A): Explicit online_spec_code matching a mapped combo parent.
        spec_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for line in members:
            spec = str(line.get("online_spec_code") or "").strip()
            if spec and spec in definitions and line["product_code"] != spec:
                spec_buckets[spec].append(line)
        for spec_parent in sorted(spec_buckets, key=lambda c: c.encode("utf-8")):
            spec_lines = spec_buckets[spec_parent]
            counts_by_line = {str(line["source_line_key"]): remaining[line["source_line_key"]] for line in spec_lines}
            sets = _spec_group_sets(
                spec_parent, spec_lines, counts_by_line, definitions, primary_child, max_tier, sign
            )
            first = True
            for line in spec_lines:
                count = counts_by_line[str(line["source_line_key"])]
                if count <= 0:
                    continue
                pieces.append({
                    "line": line,
                    "parent": spec_parent,
                    "quantity": count,
                    "sets": sign * sets if first else 0,
                    "amounts": take(line, count),
                })
                first = False
                if has_order_identity:
                    record_consumption(order_key, spec_parent, str(line["product_code"]), count, sign)

        # PASS 2: Ratio fallback for remaining lines.
        by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for line in members:
            if remaining[line["source_line_key"]] > 0:
                by_code[line["product_code"]].append(line)
        candidates = set().union(*(parents_by_child[code] for code in by_code)) if by_code else set()
        preferred = positive_order_parents.get(order_key, []) if (sign < 0 and has_order_identity) else []
        preferred_rank = {p: idx for idx, p in enumerate(preferred)}
        ordered_candidates = sorted(
            candidates,
            key=lambda p: (0 if p in preferred_rank else 1, preferred_rank.get(p, 0), priority[p]),
        )
        for parent in ordered_candidates:
            ratios = {code: Fraction(ratio) for code, ratio in definitions[parent]["ratios"].items()}
            if any(code not in by_code for code in ratios):
                continue
            step = lcm(*(ratio.denominator for ratio in ratios.values()))
            sets = min(sum(remaining[line["source_line_key"]] for line in by_code[code]) // ratio for code, ratio in ratios.items())
            sets = int(sets) // step * step
            if not sets:
                continue
            first = True
            for code, ratio in ratios.items():
                needed = int(sets * ratio)
                consumed_for_code = 0
                for line in by_code[code]:
                    count = min(needed, remaining[line["source_line_key"]])
                    if count:
                        pieces.append({"line": line, "parent": parent, "quantity": count,
                                       "sets": sign * sets if first else 0, "amounts": take(line, count)})
                        first = False
                        needed -= count
                        consumed_for_code += count
                    if not needed:
                        break
                if has_order_identity and consumed_for_code:
                    record_consumption(order_key, parent, code, consumed_for_code, sign)

        # PASS 3 (2A): Partial child return attribution: leftover negative
        # pieces on the same platform order return amounts/costs back to the
        # bundle parent; returning the primary child deducts sets.
        if sign < 0 and has_order_identity:
            for line in members:
                line_key = line["source_line_key"]
                leftover = remaining[line_key]
                if leftover <= 0:
                    continue
                order_child_key = (*order_key, line["product_code"])
                allocations = positive_consumed.get(order_child_key)
                if not allocations:
                    continue
                for entry in allocations:
                    if leftover <= 0:
                        break
                    available_qty = entry[1]
                    if available_qty <= 0:
                        continue
                    parent = entry[0]
                    count = min(leftover, available_qty)
                    entry[1] -= count
                    leftover -= count
                    deduct = 0
                    if line["product_code"] == primary_child.get(parent):
                        p_ratio = Fraction(definitions[parent]["ratios"][line["product_code"]])
                        deduct = int(Fraction(count) // p_ratio)
                        if deduct <= 0 and p_ratio <= 1:
                            deduct = 1
                    pieces.append({
                        "line": line,
                        "parent": parent,
                        "quantity": count,
                        "sets": -deduct,
                        "amounts": take(line, count),
                    })
    return pieces
