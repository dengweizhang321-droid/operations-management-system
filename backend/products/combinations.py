"""Infer current ERP bundles within an order, conserving every source cent.

No order fact is changed. Attribution follows two layers:
1. Explicit online-spec bundle matching (1A): lines whose ``online_spec_code``
   is a known ERP combo parent code are grouped into that combo even when the
   warehouse substituted an accessory/filter or omitted a small gift. Set counts
   follow full ERP ratios when met, otherwise main-equipment presence (so
   single after-sales replacement parts roll costs into the combo with 0 sets).
2. Ratio fallback: remaining lines join within the same platform/shop/channel
   and order identity (preferring ``online_order_no`` over ``order_no``). Shared
   children are consumed once, preferring bundles with more distinct children
   and then parent code.
3. Partial return rollback (2A): leftover negative return lines on an order
   that previously formed a combo (in-window or via historical positive order
   lookup) roll their amounts and costs back into that combo; returning the
   combo's primary equipment child also deducts sets, while returning an
   accessory/base/gift leaves set count unchanged.
"""
from collections import defaultdict
from fractions import Fraction
from math import lcm
from django.db.models import Q, Subquery

from erp_reference.models import ErpComboItem
from sales.consumers import _scoped_business, _without_special_products, _outlet_filter
from sales.models import ErpProductMaster

from .errors import ProductsApiError
from .models import ProductInventoryProjection

MAX_RELATIONS = 20_000
MAX_FACTS = 200_000
ORDER_LOOKUP_CHUNK = 1_000
AMOUNTS = {
    "netSalesCents": "allocated_amount_cents", "costCents": "cost_amount_cents",
    "feeCents": "fee_allocation_cents", "grossProfitCents": "gross_profit_cents",
}
LOWEST_AUXILIARY_CATEGORIES = frozenset({"赠品配件", "包材"})
ACCESSORY_CATEGORIES = frozenset({"配件", "开水器底座"})


def category_tier(category: object) -> int:
    """Rank categories so main equipment always outranks bases, accessories, and gifts."""
    text = str(category or "").strip()
    if not text or text == "未分类":
        return 0
    if text in LOWEST_AUXILIARY_CATEGORIES or text.endswith("包材"):
        return 1
    if text in ACCESSORY_CATEGORIES or text.endswith(("配件", "底座")):
        return 2
    return 3


def inventory_unit_cost_cents(inventory_row: dict[str, object] | None) -> float:
    if not inventory_row:
        return 0.0
    priced = int(inventory_row.get("priced_available_quantity") or 0)
    if priced <= 0:
        return 0.0
    return float(int(inventory_row.get("known_stock_value_cents") or 0)) / float(priced)


def rank_combo_children(
    components: list[dict[str, object]],
    *,
    erp_meta: dict[str, dict[str, object]] | None = None,
    inventory_meta: dict[str, dict[str, object]] | None = None,
    child_meta: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Order combo children deterministically from primary equipment to auxiliary items."""
    erp_map = erp_meta or {}
    inv_map = inventory_meta or {}
    sales_meta = child_meta or {}
    abs_costs = sales_meta.get("absCostCents") or {}
    abs_sales = sales_meta.get("absSalesCents") or {}
    sales_cats = sales_meta.get("category") or {}

    def key(child: dict[str, object]):
        code = str(child.get("productCode") or child.get("child_code") or "")
        qty = float(child.get("quantity") if "quantity" in child
            else int(child.get("child_quantity_milli") or 1000) / 1000.0)
        cat = str((erp_map.get(code) or {}).get("category") or sales_cats.get(code) or "").strip()
        tier = category_tier(cat)
        cost_val = int(abs_costs.get(code, 0))
        inv_val = inventory_unit_cost_cents(inv_map.get(code)) * qty
        sales_val = int(abs_sales.get(code, 0))
        return (-tier, -cost_val, -inv_val, -sales_val, code.encode("utf-8"))

    return sorted(components, key=key)


def _compute_primary_children(definitions, facts, erp_meta=None, inventory_meta=None):
    """Determine the primary child code for each combo definition."""
    erp_map = erp_meta or {}
    inv_map = inventory_meta or {}
    unit_cost = {}
    unit_price = {}
    sales_cat = {}
    for fact in facts:
        code = fact["product_code"]
        qty = abs(int(fact["quantity"]))
        if fact.get("category") and code not in sales_cat:
            sales_cat[code] = str(fact["category"]).strip()
        if qty > 0:
            c_unit = abs(int(fact["cost_amount_cents"])) / qty
            p_unit = abs(int(fact["allocated_amount_cents"])) / qty
            if c_unit > unit_cost.get(code, 0):
                unit_cost[code] = c_unit
            if p_unit > unit_price.get(code, 0):
                unit_price[code] = p_unit

    primary = {}
    max_tier = {}
    for parent, children in definitions.items():
        ranked = sorted(
            children,
            key=lambda r: (
                -category_tier((erp_map.get(r["child_code"]) or {}).get("category") or sales_cat.get(r["child_code"]) or ""),
                -(unit_cost.get(r["child_code"], 0.0) * (r["child_quantity_milli"] / 1000.0)),
                -(inventory_unit_cost_cents(inv_map.get(r["child_code"])) * (r["child_quantity_milli"] / 1000.0)),
                -(unit_price.get(r["child_code"], 0.0) * (r["child_quantity_milli"] / 1000.0)),
                r["child_code"].encode("utf-8"),
            ),
        )
        best = ranked[0]
        primary[parent] = best["child_code"]
        max_tier[parent] = category_tier(
            (erp_map.get(best["child_code"]) or {}).get("category") or sales_cat.get(best["child_code"]) or ""
        )
    return primary, max_tier


def _line_category(line, erp_map):
    code = line["product_code"]
    return str((erp_map.get(code) or {}).get("category") or line.get("category") or "").strip()


def _spec_group_sets(parent, spec_lines, counts_by_line, definitions, primary_child, max_tier, erp_map, sign):
    """Compute whole sets contributed by an explicit online_spec_code combo group."""
    children = definitions[parent]
    ratios = {r["child_code"]: Fraction(r["child_quantity_milli"], 1000) for r in children}
    qty_by_code = defaultdict(int)
    for line in spec_lines:
        qty_by_code[line["product_code"]] += counts_by_line[line["source_line_key"]]
    if all(qty_by_code.get(code, 0) > 0 for code in ratios):
        step = lcm(*(ratio.denominator for ratio in ratios.values()))
        full_sets = min((qty_by_code[code] // ratio for code, ratio in ratios.items()), default=0)
        full_sets = int(full_sets) // step * step
        if full_sets > 0:
            return full_sets

    # Incomplete or substituted shipment / partial return:
    # 1) Primary child present -> derive sets from primary child ratio (2A & 1A).
    p_child = primary_child[parent]
    p_qty = qty_by_code.get(p_child, 0)
    if p_qty > 0:
        p_ratio = ratios[p_child]
        derived = int(Fraction(p_qty) // p_ratio)
        return derived if derived > 0 else (1 if p_ratio <= 1 else 0)

    # 2) Main-equipment combo where warehouse swapped the main machine SKU for
    # another main-equipment SKU (tier == 3).
    if max_tier.get(parent, 0) >= 3:
        main_qty = sum(
            counts_by_line[line["source_line_key"]]
            for line in spec_lines
            if counts_by_line[line["source_line_key"]] > 0
            and category_tier(_line_category(line, erp_map)) >= 3
        )
        if main_qty > 0:
            return main_qty
        # After-sales single replacement part or partial accessory return: 0 sets.
        return 0

    # 3) Pure-accessory combo (e.g. 5-filter pack) with warehouse substituting
    # one filter for another while still shipping the full pack cardinality.
    distinct_positive = sum(1 for q in qty_by_code.values() if q > 0)
    if sign > 0 and distinct_positive >= len(ratios) and len(ratios) > 0:
        return min(q for q in qty_by_code.values() if q > 0)
    return 0


def infer_combinations(facts, relations, *, erp_meta=None, inventory_meta=None, historical_order_combos=None):
    erp_map = erp_meta or {}
    definitions = defaultdict(list)
    for relation in relations:
        definitions[relation["parent_code"]].append(relation)
    ordered = sorted(definitions, key=lambda code: (-len(definitions[code]), code.encode("utf-8")))
    priority = {code: index for index, code in enumerate(ordered)}
    parents_by_child = defaultdict(set)
    for parent, children in definitions.items():
        for child in children:
            parents_by_child[child["child_code"]].add(parent)
    primary_child, max_tier = _compute_primary_children(definitions, facts, erp_meta=erp_map, inventory_meta=inventory_meta)

    groups = defaultdict(list)
    for fact in facts:
        # Prefer platform order identity so split-warehouse shipments & returns still join;
        # blank order numbers cannot join independent lines.
        order_identity = (fact.get("online_order_no") or "").strip() or (fact.get("order_no") or "").strip()
        has_order_identity = bool(order_identity)
        identity = order_identity or fact["source_line_key"]
        sign = -1 if fact["quantity"] < 0 else 1
        groups[(fact["platform"], fact["shop_name"], fact["channel"], identity, has_order_identity, sign)].append(fact)
    result = {"single": {}, "combo": {}}

    def add(kind, code, name, quantity, parts, source):
        row = result[kind].setdefault(code, dict(productCode=code, productName=name,
            specification="", category="", supplier="", netQuantity=0,
            grossSalesCents=0, refundAmountCents=0, netSalesCents=0, costCents=0,
            feeCents=0, grossProfitCents=0, absoluteQuantity=0, absoluteCostCents=0,
            outlets=[], productKind=kind, components=[dict(productCode=r["child_code"],
                productName=r["child_name"], quantity=r["child_quantity_milli"] / 1000,
                sales=dict(netQuantity=0, grossSalesCents=0, refundAmountCents=0,
                    **{field: 0 for field in AMOUNTS}))
                for r in definitions[code]] if kind == "combo" else [],
            **({"_childMeta": {"absCostCents": defaultdict(int), "absSalesCents": defaultdict(int),
                "category": {}, "supplier": {}}} if kind == "combo" else {})))
        if kind == "single" or source["product_code"] == code:
            row["netQuantity"] += quantity
            row["absoluteQuantity"] += abs(quantity)
        for field, value in parts.items():
            row[field] += value
        sale = parts["netSalesCents"]
        row["grossSalesCents"] += max(sale, 0)
        row["refundAmountCents"] += max(-sale, 0)
        row["absoluteCostCents"] += abs(parts["costCents"])
        if kind == "combo":
            meta = row["_childMeta"]
            src_code = source["product_code"]
            if src_code != code:
                meta["absCostCents"][src_code] += abs(parts["costCents"])
                meta["absSalesCents"][src_code] += abs(sale)
                if source.get("category") and src_code not in meta["category"]:
                    meta["category"][src_code] = source["category"]
                if source.get("supplier") and src_code not in meta["supplier"]:
                    meta["supplier"][src_code] = source["supplier"]
            if src_code == code:
                for child in row["components"]:
                    # A directly sold parent has no child amount allocation in
                    # the source. Never invent an allocation from ERP ratios.
                    child["sales"] = None
            else:
                matched_child = None
                for child in row["components"]:
                    if child["productCode"] == src_code:
                        matched_child = child
                        break
                if matched_child is None:
                    # 1A substitute/actual shipped SKU under an explicit combo
                    # online_spec_code: include it in components so child sums
                    # stay cent-for-cent equal to the bundle totals.
                    has_null_sales = any(c["sales"] is None for c in row["components"])
                    matched_child = dict(
                        productCode=src_code,
                        productName=source.get("product_name") or src_code,
                        quantity=1.0,
                        sales=None if has_null_sales else dict(
                            netQuantity=0, grossSalesCents=0, refundAmountCents=0,
                            **{field: 0 for field in AMOUNTS}
                        ),
                    )
                    row["components"].append(matched_child)
                if matched_child["sales"] is not None:
                    matched_child["sales"]["netQuantity"] += (-1 if source["quantity"] < 0 else 1) * quantity
                    for field, value in parts.items():
                        matched_child["sales"][field] += value
                    matched_child["sales"]["grossSalesCents"] += max(sale, 0)
                    matched_child["sales"]["refundAmountCents"] += max(-sale, 0)
        outlet = dict(platform=source["platform"], shopName=source["shop_name"], channel=source["channel"])
        if outlet not in row["outlets"]:
            row["outlets"].append(outlet)
        for target, origin in (("specification", "specification"), ("category", "category"), ("supplier", "supplier")):
            if kind == "single" and source.get(origin):
                row[target] = source[origin]

    # Track positive combo consumption for same-order partial returns (2A).
    positive_consumed = defaultdict(list)
    positive_order_parents = defaultdict(list)
    if historical_order_combos:
        for key, entries in historical_order_combos.items():
            for parent, qty in entries:
                positive_consumed[key].append([parent, qty])
                order_key = key[:4]
                if parent not in positive_order_parents[order_key]:
                    positive_order_parents[order_key].append(parent)

    def record_consumption(order_key, parent, child_code, qty, sign):
        order_child_key = (*order_key, child_code)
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

    # Process positive groups before negative groups so partial returns know
    # which combo parent originally consumed each child piece on the same order.
    sorted_groups = sorted(
        groups.items(),
        key=lambda item: (0 if item[0][5] > 0 else 1, item[0][:4]),
    )
    for (platform, shop_name, channel, identity, has_order_identity, sign), lines in sorted_groups:
        order_key = (platform, shop_name, channel, identity)
        lines.sort(key=lambda line: line["source_line_key"])
        remaining = {line["source_line_key"]: abs(line["quantity"]) for line in lines}
        allocated = {line["source_line_key"]: {field: 0 for field in AMOUNTS} for line in lines}
        consumed_zero = set()

        def take(line, quantity):
            key = line["source_line_key"]
            original = abs(line["quantity"])
            remaining[key] -= quantity
            if original == 0:
                consumed_zero.add(key)
            parts = {}
            for field, source_field in AMOUNTS.items():
                # Cumulative integer allocation avoids per-split rounding loss;
                # the final residual always owns all remaining cents.
                target = int(Fraction(line[source_field] * (original - remaining[key]), original)) if original else line[source_field]
                parts[field] = target - allocated[key][field]
                allocated[key][field] = target
            return parts

        # PASS 1 (1A): Explicit online_spec_code matching ERP combo parent.
        spec_buckets = defaultdict(list)
        for line in lines:
            spec = (line.get("online_spec_code") or "").strip()
            if spec and spec in definitions and line["product_code"] != spec:
                spec_buckets[spec].append(line)
        for spec_parent in sorted(spec_buckets, key=lambda c: c.encode("utf-8")):
            spec_lines = spec_buckets[spec_parent]
            counts_by_line = {line["source_line_key"]: remaining[line["source_line_key"]] for line in spec_lines}
            sets = _spec_group_sets(
                spec_parent, spec_lines, counts_by_line, definitions, primary_child, max_tier, erp_map, sign
            )
            parent_name = definitions[spec_parent][0]["parent_name"] or spec_parent
            for line in spec_lines:
                count = counts_by_line[line["source_line_key"]]
                if count or not line["quantity"]:
                    add("combo", spec_parent, parent_name, count, take(line, count), line)
                    if has_order_identity and count:
                        record_consumption(order_key, spec_parent, line["product_code"], count, sign)
            if sets:
                result["combo"][spec_parent]["netQuantity"] += sign * sets
                result["combo"][spec_parent]["absoluteQuantity"] += sets

        # PASS 2: Ratio fallback for remaining lines not tagged with a combo online_spec_code.
        by_code = defaultdict(list)
        for line in lines:
            if remaining[line["source_line_key"]] > 0:
                by_code[line["product_code"]].append(line)
        candidates = set().union(*(parents_by_child[code] for code in by_code)) if by_code else set()
        preferred_parents = positive_order_parents.get(order_key, []) if (sign < 0 and has_order_identity) else []
        preferred_rank = {p: idx for idx, p in enumerate(preferred_parents)}
        ordered_candidates = sorted(
            candidates,
            key=lambda p: (0 if p in preferred_rank else 1, preferred_rank.get(p, 0), priority[p]),
        )
        for parent in ordered_candidates:
            children = definitions[parent]
            if any(child["child_code"] not in by_code for child in children):
                continue
            ratios = {r["child_code"]: Fraction(r["child_quantity_milli"], 1000) for r in children}
            # Sales quantities are whole pieces. Fractional ERP ratios require
            # enough whole sets to consume a whole number of every child.
            step = lcm(*(ratio.denominator for ratio in ratios.values()))
            sets = min((sum(remaining[line["source_line_key"]] for line in by_code[code]) // ratio
                for code, ratio in ratios.items()), default=0)
            sets = int(sets) // step * step
            if not sets:
                continue
            for code, ratio in ratios.items():
                needed = int(sets * ratio)
                consumed_for_code = 0
                for line in by_code[code]:
                    count = min(needed, remaining[line["source_line_key"]])
                    if count:
                        add("combo", parent, children[0]["parent_name"] or parent, count, take(line, count), line)
                        needed -= count
                        consumed_for_code += count
                    if not needed:
                        break
                if has_order_identity and consumed_for_code:
                    record_consumption(order_key, parent, code, consumed_for_code, sign)
            result["combo"][parent]["netQuantity"] += sign * sets
            result["combo"][parent]["absoluteQuantity"] += sets

        # PASS 3 (2A): Leftover negative return lines on an order that formed a
        # combo roll back into that combo; returning the primary equipment child
        # deducts sets, while returning an accessory/base/gift keeps sets unchanged.
        if sign < 0 and has_order_identity:
            for line in lines:
                key = line["source_line_key"]
                leftover = remaining[key]
                if leftover <= 0:
                    continue
                allocations = positive_consumed.get((*order_key, line["product_code"]))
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
                    parent_name = definitions[parent][0]["parent_name"] or parent
                    add("combo", parent, parent_name, count, take(line, count), line)
                    if line["product_code"] == primary_child.get(parent):
                        ratios = {r["child_code"]: Fraction(r["child_quantity_milli"], 1000) for r in definitions[parent]}
                        p_ratio = ratios[line["product_code"]]
                        deduct = int(Fraction(count) // p_ratio)
                        if deduct <= 0 and p_ratio <= 1:
                            deduct = 1
                        if deduct > 0:
                            result["combo"][parent]["netQuantity"] -= deduct
                            result["combo"][parent]["absoluteQuantity"] += deduct

        # PASS 4: Remaining unconsumed lines become direct parent sales or singles.
        for line in lines:
            key = line["source_line_key"]
            count = remaining[key]
            # Preserve zero-quantity adjustment amounts, too.
            if count or (not line["quantity"] and key not in consumed_zero):
                code = line["product_code"]
                kind = "combo" if code in definitions else "single"
                add(kind, code, line["product_name"] or code, sign * count, take(line, count), line)

    for row in result["combo"].values():
        for child in row["components"]:
            sales = child["sales"]
            if sales is not None:
                sales["grossMarginRate"] = ((sales["netSalesCents"] - sales["costCents"]) / sales["netSalesCents"]
                    if sales["netSalesCents"] > 0 else None)
    return result


def _load_historical_order_combos(base_facts, start, lines, relations, erp_meta=None, inventory_meta=None):
    """For orphan negative returns in [start, end), inspect pre-window positive
    orders with the same order identity so cross-period partial returns still
    roll back into their original combo."""
    definitions = defaultdict(list)
    for r in relations:
        definitions[r["parent_code"]].append(r)

    pos_identities = set()
    for line in lines:
        if line["quantity"] > 0:
            oid = (line.get("online_order_no") or "").strip() or (line.get("order_no") or "").strip()
            if oid:
                pos_identities.add((line["platform"], line["shop_name"], line["channel"], oid))

    orphan_online = set()
    orphan_order = set()
    for line in lines:
        if line["quantity"] >= 0:
            continue
        spec = (line.get("online_spec_code") or "").strip()
        if spec and spec in definitions:
            continue
        olno = (line.get("online_order_no") or "").strip()
        ono = (line.get("order_no") or "").strip()
        oid = olno or ono
        if not oid:
            continue
        if (line["platform"], line["shop_name"], line["channel"], oid) in pos_identities:
            continue
        if olno:
            orphan_online.add(olno)
        elif ono:
            orphan_order.add(ono)

    if not orphan_online and not orphan_order:
        return {}

    hist_base = base_facts.filter(business_date__lt=start, quantity__gt=0)
    hist_lines = []
    online_list = sorted(orphan_online)
    for offset in range(0, len(online_list), ORDER_LOOKUP_CHUNK):
        chunk = online_list[offset : offset + ORDER_LOOKUP_CHUNK]
        batch = list(hist_base.filter(online_order_no__in=chunk).order_by("id").values(
            "source_line_key", "order_no", "online_order_no", "online_spec_code",
            "platform", "shop_name", "channel", "product_code", "product_name", "quantity",
            "specification", "category", "supplier", *AMOUNTS.values()
        )[: MAX_FACTS - len(hist_lines) + 1])
        hist_lines.extend(batch)
        if len(hist_lines) > MAX_FACTS:
            return {}
    order_list = sorted(orphan_order)
    for offset in range(0, len(order_list), ORDER_LOOKUP_CHUNK):
        chunk = order_list[offset : offset + ORDER_LOOKUP_CHUNK]
        batch = list(hist_base.filter(online_order_no="", order_no__in=chunk).order_by("id").values(
            "source_line_key", "order_no", "online_order_no", "online_spec_code",
            "platform", "shop_name", "channel", "product_code", "product_name", "quantity",
            "specification", "category", "supplier", *AMOUNTS.values()
        )[: MAX_FACTS - len(hist_lines) + 1])
        hist_lines.extend(batch)
        if len(hist_lines) > MAX_FACTS:
            return {}

    if not hist_lines:
        return {}

    # Run positive-only matching on historical lines to collect (order, child) -> [(parent, qty)].
    erp_map = erp_meta or {}
    ordered = sorted(definitions, key=lambda code: (-len(definitions[code]), code.encode("utf-8")))
    priority = {code: index for index, code in enumerate(ordered)}
    parents_by_child = defaultdict(set)
    for parent, children in definitions.items():
        for child in children:
            parents_by_child[child["child_code"]].add(parent)

    hist_groups = defaultdict(list)
    for line in hist_lines:
        oid = (line.get("online_order_no") or "").strip() or (line.get("order_no") or "").strip()
        if not oid:
            continue
        hist_groups[(line["platform"], line["shop_name"], line["channel"], oid)].append(line)

    historical_combos = defaultdict(list)
    for order_key, members in hist_groups.items():
        members.sort(key=lambda line: line["source_line_key"])
        remaining = {line["source_line_key"]: abs(line["quantity"]) for line in members}
        # Pass 1: explicit online_spec_code
        for line in members:
            spec = (line.get("online_spec_code") or "").strip()
            if spec and spec in definitions and line["product_code"] != spec:
                cnt = remaining[line["source_line_key"]]
                if cnt > 0:
                    remaining[line["source_line_key"]] = 0
                    historical_combos[(*order_key, line["product_code"])].append((spec, cnt))
        # Pass 2: ratio fallback
        by_code = defaultdict(list)
        for line in members:
            if remaining[line["source_line_key"]] > 0:
                by_code[line["product_code"]].append(line)
        candidates = set().union(*(parents_by_child[c] for c in by_code)) if by_code else set()
        for parent in sorted(candidates, key=priority.__getitem__):
            children = definitions[parent]
            if any(c["child_code"] not in by_code for c in children):
                continue
            ratios = {r["child_code"]: Fraction(r["child_quantity_milli"], 1000) for r in children}
            step = lcm(*(ratio.denominator for ratio in ratios.values()))
            sets = min((sum(remaining[l["source_line_key"]] for l in by_code[c]) // ratio for c, ratio in ratios.items()), default=0)
            sets = int(sets) // step * step
            if not sets:
                continue
            for c, ratio in ratios.items():
                needed = int(sets * ratio)
                consumed = 0
                for l in by_code[c]:
                    cnt = min(needed, remaining[l["source_line_key"]])
                    if cnt:
                        remaining[l["source_line_key"]] -= cnt
                        needed -= cnt
                        consumed += cnt
                    if not needed:
                        break
                if consumed:
                    historical_combos[(*order_key, c)].append((parent, consumed))
    return historical_combos


def combination_performance(
    principal,
    start,
    end_exclusive,
    platforms,
    shops,
    inventory_revision,
    *,
    erp_meta=None,
    inventory_meta=None,
):
    relations = list(ErpComboItem.objects.order_by("parent_code", "child_code").values(
        "parent_code", "parent_name", "child_code", "child_name", "child_quantity_milli")[:MAX_RELATIONS + 1])
    if len(relations) > MAX_RELATIONS:
        raise ProductsApiError("组合装配比超过安全上限", code="service_unavailable", status=503)
    base_facts = _without_special_products(_scoped_business(principal)).exclude(product_code="")
    # Preserve the original product summary's complete ERP/inventory universe;
    # database subqueries avoid sending a 20,000-code IN list or per-SKU reads.
    base_facts = base_facts.filter(Q(product_code__in=Subquery(ErpProductMaster.objects.values("product_code")))
        | Q(product_code__in=Subquery(ProductInventoryProjection.objects.filter(
            projection_revision=inventory_revision).values("product_code"))))
    if platforms:
        base_facts = base_facts.filter(platform_key__in=platforms)
    if shops:
        base_facts = base_facts.filter(_outlet_filter([dict(platform=s["platform"], shopName=s["shop"]) for s in shops]))

    window_facts = base_facts.filter(business_date__gte=start, business_date__lt=end_exclusive)
    parent_subquery = Subquery(ErpComboItem.objects.values("parent_code"))
    child_subquery = Subquery(ErpComboItem.objects.values("child_code"))

    # Any substitute SKU shipped under a combo online_spec_code must be loaded
    # in full across the window and excluded from raw_performance to guarantee
    # zero double-counting and exact cent conservation.
    extra_spec_codes = set(
        window_facts.filter(online_spec_code__in=parent_subquery)
        .values_list("product_code", flat=True)
        .distinct()
    )
    relation_codes = {r["child_code"] for r in relations} | {r["parent_code"] for r in relations}
    handled_codes = relation_codes | extra_spec_codes
    extra_only = sorted(extra_spec_codes - relation_codes)

    fact_filter = Q(product_code__in=child_subquery) | Q(product_code__in=parent_subquery)
    if extra_only:
        fact_filter |= Q(product_code__in=extra_only)
    facts = window_facts.filter(fact_filter)
    lines = list(facts.order_by("id").values("source_line_key", "order_no", "online_order_no", "online_spec_code",
        "platform", "shop_name", "channel", "product_code", "product_name", "quantity",
        "specification", "category", "supplier", *AMOUNTS.values())[:MAX_FACTS + 1])
    if len(lines) > MAX_FACTS:
        raise ProductsApiError("组合装订单明细超过安全上限，请缩短统计周期", code="service_unavailable", status=503)
    historical_combos = _load_historical_order_combos(
        base_facts, start, lines, relations, erp_meta=erp_meta, inventory_meta=inventory_meta
    )
    return (
        infer_combinations(
            lines,
            relations,
            erp_meta=erp_meta,
            inventory_meta=inventory_meta,
            historical_order_combos=historical_combos,
        ),
        handled_codes,
    )
