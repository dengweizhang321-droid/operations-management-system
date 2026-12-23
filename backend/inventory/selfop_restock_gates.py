"""JD self-operated 4-gate replenishment cap, bulk-hold enforcement, and stop-inbound gap alerts."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from fractions import Fraction
import math
from typing import Any

from . import bulk_hold
from .jd_logistics import SELF_OPERATED_KIND
from .jd_logistics_models import JdLogisticsBatch, JdLogisticsFact


def _to_fraction(value: int | float | Decimal | Fraction) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise ValueError("数值不能为布尔类型")
    if isinstance(value, int):
        return Fraction(value, 1)
    if isinstance(value, Decimal):
        return Fraction(str(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("数值必须是有限数字")
        return Fraction(value).limit_denominator(1_000_000)
    raise ValueError(f"不支持的数值类型: {type(value).__name__}")


def compute_four_window_avg_daily(
    *,
    outbound_7d: int | float | None = None,
    outbound_14d: int | float | None = None,
    outbound_28d: int | float | None = None,
    outbound_30d: int | float | None = None,
) -> Fraction:
    """Compute average daily outbound across the available (7, 14, 28, 30) day windows."""
    rates: list[Fraction] = []
    for days, qty in (
        (7, outbound_7d),
        (14, outbound_14d),
        (28, outbound_28d),
        (30, outbound_30d),
    ):
        if qty is None:
            continue
        q = _to_fraction(qty)
        if q < 0:
            q = Fraction(0)
        rates.append(q / days)
    if not rates:
        return Fraction(0)
    return sum(rates, Fraction(0)) / len(rates)


def compute_four_gate_cap(
    *,
    stock: int | float,
    in_transit: int | float = 0,
    outbound_7d: int | float | None = 0,
    outbound_14d: int | float | None = 0,
    outbound_28d: int | float | None = None,
    outbound_30d: int | float | None = 0,
    four_window_avg_daily: int | float | Decimal | Fraction | None = None,
) -> dict[str, Any]:
    """Exact 4-gate replenishment cap formula.

    U = stock + in_transit
    E, F, H = 7d, 14d, 30d outbound qty
    - Gate 1 (4-window fallback, always included): INT(four_window_avg_daily * 45 - U)
    - Gate 2 (7d < 60, skip if E <= 0): CEIL(60 * E / 7 - U) - 1
    - Gate 3 (14d < 50, skip if F <= 0): CEIL(50 * F / 14 - U) - 1
    - Gate 4 (30d < 45, skip if H <= 0): CEIL(45 * H / 30 - U) - 1
    """
    u_val = _to_fraction(stock) + _to_fraction(in_transit)
    if four_window_avg_daily is not None:
        avg_daily = max(Fraction(0), _to_fraction(four_window_avg_daily))
    else:
        avg_daily = compute_four_window_avg_daily(
            outbound_7d=outbound_7d,
            outbound_14d=outbound_14d,
            outbound_28d=outbound_28d,
            outbound_30d=outbound_30d,
        )

    gate_1 = math.floor(avg_daily * 45 - u_val)

    e_val = _to_fraction(outbound_7d) if outbound_7d is not None else Fraction(0)
    f_val = _to_fraction(outbound_14d) if outbound_14d is not None else Fraction(0)
    h_val = _to_fraction(outbound_30d) if outbound_30d is not None else Fraction(0)

    gate_2 = math.ceil(Fraction(60) * e_val / 7 - u_val) - 1 if e_val > 0 else None
    gate_3 = math.ceil(Fraction(50) * f_val / 14 - u_val) - 1 if f_val > 0 else None
    gate_4 = math.ceil(Fraction(45) * h_val / 30 - u_val) - 1 if h_val > 0 else None

    active_gates: dict[str, int] = {"gate1_4w_45d": gate_1}
    if gate_2 is not None:
        active_gates["gate2_7d_lt_60"] = gate_2
    if gate_3 is not None:
        active_gates["gate3_14d_lt_50"] = gate_3
    if gate_4 is not None:
        active_gates["gate4_30d_lt_45"] = gate_4

    raw_cap = min(active_gates.values())
    limiting_gate = min(active_gates, key=lambda key: active_gates[key])
    effective_cap = max(0, raw_cap)

    return {
        "u": float(u_val) if u_val.denominator != 1 else int(u_val),
        "fourWindowAvgDaily": round(float(avg_daily), 6),
        "gate1": gate_1,
        "gate2": gate_2,
        "gate3": gate_3,
        "gate4": gate_4,
        "activeGates": active_gates,
        "limitingGate": limiting_gate,
        "rawCap": raw_cap,
        "cap": effective_cap,
    }


def _is_stop_inbound(row: dict[str, Any]) -> bool:
    if row.get("stopInbound") is True or row.get("isRetired") is True:
        return True
    sell_out_only = str(row.get("sellOutOnly") or "").strip()
    return sell_out_only in {"是", "true", "True", "1", "停止入仓", "售完即止"}


def evaluate_selfop_restock(
    sku_rows: list[dict[str, Any]],
    *,
    held_skus: set[str] | None = None,
    shop_name: str | None = None,
) -> dict[str, Any]:
    """Apply 4-gate caps, active bulk holds, and separate stop_inbound_with_gap alerts."""
    if held_skus is None:
        active_held = bulk_hold.active_hold_skus("jd_self_operated", shop_name=shop_name)
    else:
        active_held = set(held_skus)

    evaluated: list[dict[str, Any]] = []
    stop_inbound_with_gap: list[dict[str, Any]] = []

    for row in sku_rows:
        sku_code = str(row.get("skuCode") or row.get("goodsCode") or row.get("productCode") or "").strip()
        product_code = str(row.get("productCode") or sku_code).strip()
        stock = int(row.get("availableQuantity") if row.get("availableQuantity") is not None else row.get("stock") or 0)
        if "inTransitQuantity" in row and row["inTransitQuantity"] is not None:
            in_transit = int(row["inTransitQuantity"])
        else:
            in_transit = int(row.get("purchaseInTransitQuantity") or 0) + int(
                row.get("transferInTransitQuantity") or 0
            )
        outbound_7d = row.get("outbound7dQuantity") if "outbound7dQuantity" in row else row.get("sales7dQuantity")
        outbound_14d = row.get("outbound14dQuantity")
        outbound_28d = row.get("outbound28dQuantity")
        outbound_30d = row.get("outbound30dQuantity") if "outbound30dQuantity" in row else row.get("sales30dQuantity")

        gates = compute_four_gate_cap(
            stock=stock,
            in_transit=in_transit,
            outbound_7d=outbound_7d if outbound_7d is not None else 0,
            outbound_14d=outbound_14d if outbound_14d is not None else 0,
            outbound_28d=outbound_28d,
            outbound_30d=outbound_30d if outbound_30d is not None else 0,
            four_window_avg_daily=row.get("fourWindowAvgDaily"),
        )

        requested_raw = row.get("requestedQuantity")
        requested_qty = int(requested_raw) if requested_raw is not None else None
        is_held = sku_code in active_held or (bool(product_code) and product_code in active_held)
        stop_inbound = _is_stop_inbound(row)

        if is_held:
            final_cap = 0
            planned_qty = 0
            decision = "held"
            decision_label = "停补名单锁定"
        elif stop_inbound:
            final_cap = 0
            planned_qty = 0
            decision = "stop_inbound"
            decision_label = "停止入仓"
            gap_qty = max(
                int(gates["cap"]),
                int(requested_qty or 0),
                int(gates["gate1"]),
            )
            if gap_qty > 0:
                stop_inbound_with_gap.append(
                    {
                        "skuCode": sku_code,
                        "productCode": product_code,
                        "productName": str(row.get("productName") or row.get("goodsName") or sku_code),
                        "shopName": str(row.get("shopName") or shop_name or ""),
                        "supplier": str(row.get("supplier") or ""),
                        "availableQuantity": stock,
                        "inTransitQuantity": in_transit,
                        "outbound30dQuantity": int(outbound_30d or 0),
                        "uncappedGapQuantity": gap_qty,
                        "gateCapBeforeStop": gates["cap"],
                        "reason": "该 SKU 标记为售完即止/停止入仓，不纳入自动补货，但存在补货缺口需人工跟进",
                    }
                )
        elif gates["cap"] <= 0:
            final_cap = 0
            planned_qty = 0
            decision = "zero_cap"
            decision_label = "上限已满不备"
        else:
            final_cap = int(gates["cap"])
            if requested_qty is not None:
                planned_qty = min(max(0, requested_qty), final_cap)
                decision = "capped" if planned_qty < requested_qty else "full"
                decision_label = "截减" if decision == "capped" else "全额"
            else:
                planned_qty = final_cap
                decision = "capped"
                decision_label = "按四道闸上限建议"

        evaluated.append(
            {
                "skuCode": sku_code,
                "productCode": product_code,
                "productName": str(row.get("productName") or row.get("goodsName") or sku_code),
                "shopName": str(row.get("shopName") or shop_name or ""),
                "brand": str(row.get("brand") or ""),
                "category": str(row.get("category") or ""),
                "supplier": str(row.get("supplier") or ""),
                "buyer": str(row.get("buyer") or ""),
                "operatorName": str(row.get("operatorName") or ""),
                "department": str(row.get("department") or ""),
                "warehouse": str(row.get("warehouse") or "京东自营仓"),
                "availableQuantity": stock,
                "inTransitQuantity": in_transit,
                "outbound7dQuantity": int(outbound_7d) if outbound_7d is not None else None,
                "outbound14dQuantity": int(outbound_14d) if outbound_14d is not None else None,
                "outbound28dQuantity": int(outbound_28d) if outbound_28d is not None else None,
                "outbound30dQuantity": int(outbound_30d) if outbound_30d is not None else None,
                "requestedQuantity": requested_qty,
                "capQuantity": final_cap,
                "suggestedQuantity": final_cap,
                "plannedQuantity": planned_qty,
                "inBulkHold": is_held,
                "stopInbound": stop_inbound,
                "decision": decision,
                "decisionLabel": decision_label,
                "gates": gates,
            }
        )

    return {
        "items": evaluated,
        "stopInboundWithGap": stop_inbound_with_gap,
        "summary": {
            "totalSkus": len(evaluated),
            "replenishableSkus": sum(1 for item in evaluated if item["plannedQuantity"] > 0),
            "heldSkus": sum(1 for item in evaluated if item["inBulkHold"]),
            "stopInboundSkus": sum(1 for item in evaluated if item["stopInbound"]),
            "stopInboundWithGapCount": len(stop_inbound_with_gap),
            "totalPlannedQuantity": sum(int(item["plannedQuantity"]) for item in evaluated),
        },
    }


def load_latest_selfop_sku_inputs() -> list[dict[str, Any]]:
    """Aggregate the latest imported JD self-operated supply-chain snapshot by SKU."""
    latest_batches = list(
        JdLogisticsBatch.objects.filter(source_kind=SELF_OPERATED_KIND, status="imported")
        .order_by("department_id", "-range_start", "-collected_at", "-id")
    )
    seen_depts: set[str] = set()
    chosen_batch_ids: list[str] = []
    for batch in latest_batches:
        if batch.department_id not in seen_depts:
            seen_depts.add(batch.department_id)
            chosen_batch_ids.append(batch.id)
    if not chosen_batch_ids:
        return []

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    qty_keys = (
        "availableQuantity",
        "purchaseInTransitQuantity",
        "transferInTransitQuantity",
        "outbound7dQuantity",
        "outbound14dQuantity",
        "outbound28dQuantity",
        "outbound30dQuantity",
    )
    for fact in JdLogisticsFact.objects.filter(batch_id__in=chosen_batch_ids).select_related("department").order_by("id"):
        data = fact.data if isinstance(fact.data, dict) else {}
        sku = str(fact.goods_code or data.get("goodsCode") or "").strip()
        if not sku:
            continue
        shop_name = str(data.get("shopName") or fact.department.name or "").strip()
        key = (shop_name, sku)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "skuCode": sku,
                "productCode": sku,
                "productName": str(data.get("goodsName") or sku),
                "shopName": shop_name,
                "brand": str(data.get("brand") or ""),
                "category": str(data.get("category3") or data.get("category2") or data.get("category1") or ""),
                "supplier": str(fact.department.name or ""),
                "warehouse": "京东自营仓",
                "sellOutOnly": str(data.get("sellOutOnly") or ""),
                **{k: 0 for k in qty_keys},
            }
            grouped[key] = entry
        for k in qty_keys:
            val = data.get(k)
            if val is not None:
                entry[k] = int(entry[k]) + int(val)
        if str(data.get("sellOutOnly") or "").strip() in {"是", "true", "True", "1"}:
            entry["sellOutOnly"] = "是"
    return list(grouped.values())
