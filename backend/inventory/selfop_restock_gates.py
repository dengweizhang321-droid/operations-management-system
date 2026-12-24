"""JD self-operated 4-gate replenishment cap, bulk-hold enforcement, and stop-inbound gap alerts."""
from __future__ import annotations

import base64
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from django.conf import settings
from django.db import transaction

from erp_reference.models import ErpProductMaster
from sales.auth import Principal

from . import bulk_hold
from .dingtalk_sync import NAME_SPLIT_RE
from .jd_logistics import SELF_OPERATED_KIND
from .jd_logistics_models import JdLogisticsBatch, JdLogisticsFact, JdLogisticsProductMapping
from .models import GuangdongMonitorItem, InventoryImportBatch, InventoryStockLine, ReplenishmentPlanItem


logger = logging.getLogger(__name__)
DEFAULT_REPLENISHMENT_CYCLE_DAYS = 30
NUMERIC_SKU_RE = re.compile(r"^[0-9]{1,20}$")
OUTBOUND_WINDOW_SPECS = (
    ("7d", "outbound7dQuantity"),
    ("14d", "outbound14dQuantity"),
    ("28d", "outbound28dQuantity"),
    ("30d", "outbound30dQuantity"),
)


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
    outbound_7d: int | float | None = None,
    outbound_14d: int | float | None = None,
    outbound_28d: int | float | None = None,
    outbound_30d: int | float | None = None,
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


def compute_selfop_gap_quantity(
    *,
    stock: int | float,
    in_transit: int | float = 0,
    outbound_7d: int | float | None = None,
    outbound_14d: int | float | None = None,
    outbound_28d: int | float | None = None,
    outbound_30d: int | float | None = None,
    in_stock_days_7: int | None = None,
    in_stock_days_30: int | None = None,
    lead_days: int = DEFAULT_REPLENISHMENT_CYCLE_DAYS,
) -> int:
    """Compute genuine replenishment shortage gap using established JD self-op weighted velocity.

    Velocity = 0.6 * (7d in-stock daily avg) + 0.4 * (30d in-stock daily avg) when both exist
    (falling back to 30d in-stock daily avg when 7d had stockouts, or available window daily avg
    when 30d window is absent), multiplied by `lead_days` (default 30d) minus (available + in_transit).
    """
    cycle = max(1, int(lead_days or DEFAULT_REPLENISHMENT_CYCLE_DAYS))
    supply = _to_fraction(stock) + _to_fraction(in_transit)

    stockout_30 = 0 if in_stock_days_30 is None else max(0, min(29, 30 - int(in_stock_days_30)))
    stockout_7 = 0 if in_stock_days_7 is None else max(0, min(6, 7 - int(in_stock_days_7)))
    eff_30 = max(1, 30 - stockout_30)
    eff_7 = max(1, 7 - stockout_7)
    use_weighted = in_stock_days_7 is None or int(in_stock_days_7) >= 7

    daily: Fraction
    if outbound_30d is not None:
        s30 = max(Fraction(0), _to_fraction(outbound_30d))
        base_daily_30 = s30 / eff_30
        if use_weighted and outbound_7d is not None:
            s7 = max(Fraction(0), _to_fraction(outbound_7d))
            recent_daily_7 = s7 / eff_7
            weighted = Fraction(3, 5) * recent_daily_7 + Fraction(2, 5) * base_daily_30
            if _to_fraction(stock) <= 0 or (in_stock_days_7 is not None and int(in_stock_days_7) <= 0):
                daily = max(base_daily_30, weighted)
            else:
                daily = weighted
        else:
            daily = base_daily_30
    else:
        daily = compute_four_window_avg_daily(
            outbound_7d=outbound_7d,
            outbound_14d=outbound_14d,
            outbound_28d=outbound_28d,
            outbound_30d=outbound_30d,
        )

    shortage = daily * cycle - supply
    return max(0, math.ceil(shortage))


def _is_recent_14d_zero_sales(
    *,
    outbound_7d: int | float | None,
    outbound_14d: int | float | None,
) -> bool:
    """Return True when 14d window data exists and both 7d & 14d outbound are <= 0."""
    if outbound_14d is None:
        return False
    if _to_fraction(outbound_14d) > 0:
        return False
    if outbound_7d is not None and _to_fraction(outbound_7d) > 0:
        return False
    return True


def _single_buyer(raw_buyer: object) -> str:
    parts = [p.strip() for p in NAME_SPLIT_RE.split(str(raw_buyer or "")) if p.strip()]
    return parts[0] if len(parts) == 1 else ""


def _netshop_reader_base_url() -> str:
    raw = (
        os.getenv("TERUISI_DJANGO_NETSHOP_READER_BASE_URL", "").strip()
        or "http://127.0.0.1:8021"
    ).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("网店读取服务地址必须为本机回环 HTTP 地址")
    return raw


def _signed_get_headers(path: str, query: str) -> dict[str, str] | None:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        return None
    principal = Principal(
        email="inventory-restock-summary@local.system",
        display_name="自营补货汇总系统服务",
        role="admin",
        scope=None,
    )
    envelope = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": principal.email,
                    "displayName": principal.display_name,
                    "role": principal.role,
                    "scope": principal.scope,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    stamp = str(int(time.time()))
    req_id = f"inv-sku-map-{uuid.uuid4().hex[:16]}"
    body_sha = hashlib.sha256(b"").hexdigest()
    canonical = "\n".join(["v1", stamp, req_id, "GET", path, query, body_sha, envelope])
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": body_sha,
        "X-Teruisi-Principal": envelope,
        "X-Teruisi-Signature": f"v1={sig}",
    }


def _lookup_jd_skus_via_netshop_http(skus: list[str]) -> tuple[dict[str, str], bool]:
    """Call netshop.reader:8021 /api/netshop/jd-sku-erp-lookup via HMAC HTTP (chunked by 20).

    Returns ({jd_sku: erp_product_code}, http_reached). Never queries netshop_rows directly.
    """
    numeric_skus = list(dict.fromkeys(s for s in skus if NUMERIC_SKU_RE.fullmatch(s)))
    if not numeric_skus:
        return {}, True
    path = "/api/netshop/jd-sku-erp-lookup"
    try:
        base_url = _netshop_reader_base_url()
    except ValueError:
        return {}, False

    resolved: dict[str, str] = {}
    reached_any = False
    for offset in range(0, len(numeric_skus), 20):
        chunk = numeric_skus[offset : offset + 20]
        params = [("includeShopGoods", "1"), *[("skuId", s) for s in chunk]]
        query = urllib.parse.urlencode(params)
        headers = _signed_get_headers(path, query)
        if not headers:
            return resolved, False
        req = urllib.request.Request(f"{base_url}{path}?{query}", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = resp.read(2 * 1024 * 1024).decode("utf-8")
                payload = json.loads(raw) if raw else {}
            reached_any = True
        except (OSError, ValueError, urllib.error.URLError):
            return resolved, reached_any

        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            continue
        by_sku_codes: dict[str, set[str]] = defaultdict(set)
        for item in results:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("skuId") or "").strip()
            st = str(item.get("status") or "")
            if not sid:
                continue
            if st == "goods" and item.get("erpProductCode"):
                by_sku_codes[sid].add(str(item["erpProductCode"]).strip())
            elif st == "combo":
                children = item.get("children")
                if isinstance(children, list) and len(children) == 1 and isinstance(children[0], dict):
                    qty = children[0].get("quantity")
                    c_code = str(children[0].get("erpProductCode") or "").strip()
                    if c_code and qty in (1, 1.0):
                        by_sku_codes[sid].add(c_code)
            elif st == "not_found_in_erp" and item.get("merchantCode"):
                # Keep unverified merchant codes out unless verified in ErpProductMaster later.
                pass
        for sid, codes in by_sku_codes.items():
            if len(codes) == 1:
                resolved[sid] = next(iter(codes))
    return resolved, reached_any


def resolve_selfop_sku_master_profiles(skus: list[str]) -> dict[str, dict[str, Any]]:
    """Map JD self-operated SKUs -> Jackyun ERP productCode & enrich factory/buyer/operator/dept.

    Safe across all Django process roles:
    - `inventory_writer (8052)` NEVER touches `netshop_rows` via ORM; uses HMAC HTTP to
      `netshop.reader:8021` `/api/netshop/jd-sku-erp-lookup` + inventory-readable tables
      (`erp_product_master`, `inventory_jd_logistics_mappings`, `inventory_jd_logistics_facts`,
      `inventory_stock_lines`, `inventory_guangdong_monitor_items`, `replenishment_plan_items`).
    - `inventory_reader (8051)` / `development` may fallback to `jd_sku_mapping.jd_sku_erp_codes`
      when loopback 8021 is not running locally.
    """
    clean_skus = list(dict.fromkeys(str(s).strip() for s in skus if str(s).strip()))
    if not clean_skus:
        return {}

    sku_to_erp: dict[str, str] = {}

    # 1) Direct ERP product_code match if SKU string itself is already an ERP code
    direct_erp = set(
        ErpProductMaster.objects.filter(product_code__in=clean_skus).values_list("product_code", flat=True)
    )
    for code in direct_erp:
        sku_to_erp[str(code)] = str(code)

    # 2) Explicit JdLogisticsProductMapping in inventory domain
    unresolved = [s for s in clean_skus if s not in sku_to_erp]
    if unresolved:
        for row in JdLogisticsProductMapping.objects.filter(
            goods_code__in=unresolved,
        ).exclude(erp_goods_code="").order_by("-updated_at", "-id"):
            if row.status in {"mapped", "confirmed", "active", "verified"} or row.erp_goods_code.strip():
                sku_to_erp.setdefault(str(row.goods_code).strip(), str(row.erp_goods_code).strip())

    # 3) HMAC HTTP call to netshop.reader:8021 /api/netshop/jd-sku-erp-lookup?includeShopGoods=1
    unresolved = [s for s in clean_skus if s not in sku_to_erp]
    if unresolved:
        http_map, http_reached = _lookup_jd_skus_via_netshop_http(unresolved)
        for sid, erp_code in http_map.items():
            if erp_code:
                sku_to_erp[sid] = erp_code

        # Fallback ONLY in inventory_reader / development when 8021 HTTP is not running locally
        role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
        still_unresolved = [s for s in clean_skus if s not in sku_to_erp]
        if still_unresolved and not http_reached and role in {"inventory_reader", "development"}:
            try:
                from .jd_sku_mapping import jd_sku_erp_codes

                with transaction.atomic():
                    _snap_date, fallback_map = jd_sku_erp_codes(still_unresolved)
                for sid, erp_code in fallback_map.items():
                    if erp_code:
                        sku_to_erp[sid] = erp_code
            except Exception:
                logger.debug("jd_sku_erp_codes reader fallback unavailable")

    # 4) Self-operated VC purchase orders (`vendorSkuId`) in inventory_jd_logistics_facts
    unresolved = [s for s in clean_skus if s not in sku_to_erp]
    if unresolved:
        po_vendor_codes: dict[str, str] = {}
        for goods_code, data in (
            JdLogisticsFact.objects.filter(
                source_kind="self_operated_po",
                goods_code__in=unresolved,
            )
            .order_by("-business_date", "-id")
            .values_list("goods_code", "data")[:5000]
        ):
            if goods_code in po_vendor_codes or not isinstance(data, dict):
                continue
            vcode = str(data.get("vendorSkuId") or "").strip()
            if vcode:
                po_vendor_codes[str(goods_code)] = vcode
        if po_vendor_codes:
            valid_po_erp = set(
                ErpProductMaster.objects.filter(
                    product_code__in=list(set(po_vendor_codes.values()))
                ).values_list("product_code", flat=True)
            )
            for sid, vcode in po_vendor_codes.items():
                if vcode in valid_po_erp:
                    sku_to_erp[sid] = vcode

    erp_codes = sorted(set(sku_to_erp.values()))
    masters_by_code: dict[str, ErpProductMaster] = {
        m.product_code: m for m in ErpProductMaster.objects.filter(product_code__in=erp_codes)
    } if erp_codes else {}

    stock_by_code: dict[str, InventoryStockLine] = {}
    if erp_codes:
        latest_stock_batch_id = (
            InventoryImportBatch.objects.filter(dataset="stock", status="completed")
            .order_by("-snapshot_date", "-completed_at")
            .values_list("id", flat=True)
            .first()
        )
        if latest_stock_batch_id:
            for sline in (
                InventoryStockLine.objects.filter(
                    batch_id=latest_stock_batch_id,
                    product_code__in=erp_codes,
                )
                .order_by("-available_quantity", "id")
            ):
                if sline.product_code not in stock_by_code or (not stock_by_code[sline.product_code].supplier and sline.supplier):
                    stock_by_code[sline.product_code] = sline

    gd_by_code: dict[str, GuangdongMonitorItem] = {
        g.product_code: g
        for g in GuangdongMonitorItem.objects.filter(product_code__in=erp_codes)
    } if erp_codes else {}

    plan_by_code: dict[str, ReplenishmentPlanItem] = {}
    if erp_codes:
        for plan in (
            ReplenishmentPlanItem.objects.filter(
                product_code__in=erp_codes,
                status__in=["confirmed", "completed"],
            )
            .order_by("-updated_at", "-created_at", "-id")[:2000]
        ):
            if plan.product_code not in plan_by_code:
                plan_by_code[plan.product_code] = plan

    # Build unambiguous factory supplier -> buyer / department fallback from confirmed/completed plans
    known_suppliers: set[str] = set()
    for code in erp_codes:
        sup = (
            (stock_by_code[code].supplier.strip() if code in stock_by_code and stock_by_code[code].supplier else "")
            or (masters_by_code[code].supplier.strip() if code in masters_by_code and masters_by_code[code].supplier else "")
            or (plan_by_code[code].supplier.strip() if code in plan_by_code and plan_by_code[code].supplier else "")
        )
        if sup:
            known_suppliers.add(sup)

    supplier_unique_buyer: dict[str, str] = {}
    supplier_unique_dept: dict[str, str] = {}
    if known_suppliers:
        buyers_per_sup: dict[str, set[str]] = defaultdict(set)
        depts_per_sup: dict[str, set[str]] = defaultdict(set)
        for sup_val, buyer_val, dept_val in (
            ReplenishmentPlanItem.objects.filter(
                supplier__in=list(known_suppliers),
                status__in=["confirmed", "completed"],
            )
            .values_list("supplier", "buyer", "department")[:5000]
        ):
            s_clean = str(sup_val or "").strip()
            b_clean = _single_buyer(buyer_val)
            d_clean = str(dept_val or "").strip()
            if s_clean and b_clean:
                buyers_per_sup[s_clean].add(b_clean)
            if s_clean and d_clean:
                depts_per_sup[s_clean].add(d_clean)
        for s_clean, b_set in buyers_per_sup.items():
            if len(b_set) == 1:
                supplier_unique_buyer[s_clean] = next(iter(b_set))
        for s_clean, d_set in depts_per_sup.items():
            if len(d_set) == 1:
                supplier_unique_dept[s_clean] = next(iter(d_set))

    profiles: dict[str, dict[str, Any]] = {}
    for sku in clean_skus:
        erp_code = sku_to_erp.get(sku, "")
        if not erp_code:
            profiles[sku] = {
                "erpMapped": False,
                "productCode": "",
                "productName": "",
                "brand": "",
                "category": "",
                "supplier": "",
                "buyer": "",
                "operatorName": "",
                "department": "",
            }
            continue
        master = masters_by_code.get(erp_code)
        sline = stock_by_code.get(erp_code)
        gd = gd_by_code.get(erp_code)
        hist_plan = plan_by_code.get(erp_code)

        def _txt(obj: Any, attr: str) -> str:
            val = getattr(obj, attr, None) if obj is not None else None
            return val.strip() if isinstance(val, str) else ""

        supplier = _txt(sline, "supplier") or _txt(master, "supplier") or _txt(hist_plan, "supplier")
        buyer = (
            (_single_buyer(_txt(gd, "buyer_override")) if _txt(gd, "buyer_override") else "")
            or (_single_buyer(_txt(hist_plan, "buyer")) if _txt(hist_plan, "buyer") else "")
            or (supplier_unique_buyer.get(supplier, "") if supplier else "")
        )
        operator_name = _txt(gd, "operator_name_override") or _txt(hist_plan, "operator_name")
        department = _txt(hist_plan, "department") or (supplier_unique_dept.get(supplier, "") if supplier else "")
        product_name = _txt(master, "product_name") or _txt(sline, "product_name") or _txt(hist_plan, "product_name")
        brand = _txt(master, "brand") or _txt(sline, "brand") or _txt(hist_plan, "brand")
        category = _txt(master, "category") or _txt(sline, "category") or _txt(hist_plan, "category")
        profiles[sku] = {
            "erpMapped": True,
            "productCode": erp_code,
            "productName": product_name,
            "brand": brand,
            "category": category,
            "supplier": supplier,
            "buyer": buyer,
            "operatorName": operator_name,
            "department": department,
        }
    return profiles


def evaluate_selfop_restock(
    sku_rows: list[dict[str, Any]],
    *,
    held_skus: set[str] | None = None,
    shop_name: str | None = None,
    open_plan_quantities: dict[tuple[str, str], int] | None = None,
) -> dict[str, Any]:
    """Apply genuine shortage gap, 4-gate caps, 14d zero-sales lock, bulk holds & stop-inbound gap alerts.

    ``open_plan_quantities`` maps (warehouse, ERP productCode) to confirmed plans that have not
    arrived yet. They count as supply exactly once per product, even when several JD SKUs share it.
    """
    open_totals = dict(open_plan_quantities or {})
    open_remaining = dict(open_totals)
    if held_skus is None:
        active_held = bulk_hold.active_hold_skus("jd_self_operated", shop_name=shop_name)
    else:
        active_held = set(held_skus)

    evaluated: list[dict[str, Any]] = []
    stop_inbound_with_gap: list[dict[str, Any]] = []

    for row in sku_rows:
        sku_code = str(row.get("skuCode") or row.get("goodsCode") or row.get("productCode") or "").strip()
        raw_product_code = row.get("productCode")
        erp_mapped = row.get("erpMapped")
        if raw_product_code is not None and str(raw_product_code).strip():
            product_code = str(raw_product_code).strip()
            if erp_mapped is None:
                erp_mapped = True
        else:
            product_code = "" if erp_mapped is False else sku_code
            if erp_mapped is None:
                erp_mapped = bool(product_code) and not NUMERIC_SKU_RE.fullmatch(sku_code)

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

        missing_windows = [
            label
            for label, val in (
                ("7d", outbound_7d),
                ("14d", outbound_14d),
                ("28d", outbound_28d),
                ("30d", outbound_30d),
            )
            if val is None
        ]

        # Pass exact None for missing windows so 4-window daily average is never diluted by /4!
        gates = compute_four_gate_cap(
            stock=stock,
            in_transit=in_transit,
            outbound_7d=outbound_7d,
            outbound_14d=outbound_14d,
            outbound_28d=outbound_28d,
            outbound_30d=outbound_30d,
            four_window_avg_daily=row.get("fourWindowAvgDaily"),
        )

        lead_days = int(row.get("replenishmentCycleDays") or row.get("leadDays") or DEFAULT_REPLENISHMENT_CYCLE_DAYS)
        computed_gap = (
            int(row["gapQuantity"])
            if row.get("gapQuantity") is not None
            else compute_selfop_gap_quantity(
                stock=stock,
                in_transit=in_transit,
                outbound_7d=outbound_7d,
                outbound_14d=outbound_14d,
                outbound_28d=outbound_28d,
                outbound_30d=outbound_30d,
                in_stock_days_7=row.get("inStockDays7"),
                in_stock_days_30=row.get("inStockDays30"),
                lead_days=lead_days,
            )
        )
        requested_raw = row.get("requestedQuantity")
        requested_qty = int(requested_raw) if requested_raw is not None else computed_gap
        recent_14d_zero = _is_recent_14d_zero_sales(
            outbound_7d=outbound_7d,
            outbound_14d=outbound_14d,
        )

        is_held = sku_code in active_held or (bool(product_code) and product_code in active_held)
        stop_inbound = _is_stop_inbound(row)
        warehouse = str(row.get("warehouse") or "京东自营仓")
        plan_key = (warehouse, product_code)
        open_total = max(0, int(open_totals.get(plan_key, 0))) if product_code else 0
        covered_by_plan = 0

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
                int(computed_gap),
                int(requested_qty or 0),
            )
            if gap_qty > 0 and not recent_14d_zero:
                stop_inbound_with_gap.append(
                    {
                        "skuCode": sku_code,
                        "productCode": product_code or sku_code,
                        "productName": str(row.get("productName") or row.get("goodsName") or sku_code),
                        "shopName": str(row.get("shopName") or shop_name or ""),
                        "supplier": str(row.get("supplier") or ""),
                        "availableQuantity": stock,
                        "inTransitQuantity": in_transit,
                        "outbound30dQuantity": int(outbound_30d) if outbound_30d is not None else None,
                        "uncappedGapQuantity": gap_qty,
                        "gateCapBeforeStop": gates["cap"],
                        "reason": "该 SKU 标记为售完即止/停止入仓，不纳入自动补货，但存在补货缺口需人工跟进",
                    }
                )
        elif recent_14d_zero:
            final_cap = int(gates["cap"])
            planned_qty = 0
            decision = "recent_14d_zero_sales"
            decision_label = "近14天零动销不补"
        elif requested_qty <= 0:
            final_cap = int(gates["cap"])
            planned_qty = 0
            decision = "zero_cap" if final_cap <= 0 else "sufficient_stock"
            decision_label = "上限已满不备" if final_cap <= 0 else "库存已满足补货周期"
        elif gates["cap"] <= 0:
            final_cap = 0
            planned_qty = 0
            decision = "zero_cap"
            decision_label = "上限已满不备"
        else:
            # Confirmed-but-not-arrived plans are supply: they reduce both the gap and the gate cap.
            covered_by_plan = min(requested_qty, max(0, open_remaining.get(plan_key, 0))) if product_code else 0
            if covered_by_plan:
                open_remaining[plan_key] -= covered_by_plan
            remaining_request = requested_qty - covered_by_plan
            final_cap = max(0, int(gates["rawCap"]) - covered_by_plan)
            planned_qty = min(remaining_request, final_cap)
            if covered_by_plan and planned_qty <= 0:
                decision = "covered_by_open_plan"
                decision_label = "已有未到货计划覆盖"
            else:
                decision = "capped" if planned_qty < remaining_request else "full"
                decision_label = "截减" if decision == "capped" else "全额"

        evaluated.append(
            {
                "skuCode": sku_code,
                "productCode": product_code,
                "erpMapped": bool(erp_mapped),
                "productName": str(row.get("productName") or row.get("goodsName") or sku_code),
                "shopName": str(row.get("shopName") or shop_name or ""),
                "brand": str(row.get("brand") or ""),
                "category": str(row.get("category") or ""),
                "supplier": str(row.get("supplier") or ""),
                "vcSupplierName": str(row.get("vcSupplierName") or ""),
                "buyer": str(row.get("buyer") or ""),
                "operatorName": str(row.get("operatorName") or ""),
                "department": str(row.get("department") or ""),
                "warehouse": warehouse,
                "availableQuantity": stock,
                "inTransitQuantity": in_transit,
                "outbound7dQuantity": int(outbound_7d) if outbound_7d is not None else None,
                "outbound14dQuantity": int(outbound_14d) if outbound_14d is not None else None,
                "outbound28dQuantity": int(outbound_28d) if outbound_28d is not None else None,
                "outbound30dQuantity": int(outbound_30d) if outbound_30d is not None else None,
                "missingWindows": missing_windows,
                "gapQuantity": computed_gap,
                "requestedQuantity": requested_qty,
                "openPlanQuantity": open_total,
                "openPlanDeductedQuantity": covered_by_plan,
                "capQuantity": final_cap,
                "suggestedQuantity": planned_qty,
                "plannedQuantity": planned_qty,
                "inBulkHold": is_held,
                "stopInbound": stop_inbound,
                "recent14dZeroSales": recent_14d_zero,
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
            "coveredByOpenPlanSkus": sum(1 for item in evaluated if item["decision"] == "covered_by_open_plan"),
            "recent14dZeroSalesSkus": sum(1 for item in evaluated if item["decision"] == "recent_14d_zero_sales"),
            "stopInboundWithGapCount": len(stop_inbound_with_gap),
            "totalPlannedQuantity": sum(int(item["plannedQuantity"]) for item in evaluated),
        },
    }


def load_latest_selfop_sku_inputs() -> list[dict[str, Any]]:
    """Aggregate the latest imported JD self-operated supply-chain snapshot by SKU.

    - Never initializes missing outbound windows (`7d/14d/28d/30d`) to `0`: keeps `None`
      unless `fact.data` contains a real non-None value, and records `missingWindows`.
    - Computes genuine replenishment gap (`gapQuantity` / `requestedQuantity`) using
      per-warehouse weighted daily velocity * `replenishment_cycle_days` minus supply.
    - Maps JD self-op SKUs to Jackyun ERP `productCode` and enriches real factory
      `supplier`, `buyer`, `operatorName`, and `department`.
    """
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
    supply_keys = (
        "availableQuantity",
        "purchaseInTransitQuantity",
        "transferInTransitQuantity",
    )
    window_keys = (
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
        cycle_days = int(getattr(fact.department, "replenishment_cycle_days", DEFAULT_REPLENISHMENT_CYCLE_DAYS) or DEFAULT_REPLENISHMENT_CYCLE_DAYS)
        key = (shop_name, sku)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "skuCode": sku,
                "productCode": "",
                "erpMapped": False,
                "productName": str(data.get("goodsName") or sku),
                "shopName": shop_name,
                "brand": str(data.get("brand") or ""),
                "category": str(data.get("category3") or data.get("category2") or data.get("category1") or ""),
                "supplier": "",
                "vcSupplierName": str(fact.department.name or ""),
                "buyer": "",
                "operatorName": "",
                "department": "",
                "warehouse": "京东自营仓",
                "sellOutOnly": str(data.get("sellOutOnly") or ""),
                "replenishmentCycleDays": cycle_days,
                "gapQuantity": 0,
                **{k: 0 for k in supply_keys},
                **{k: None for k in window_keys},
            }
            grouped[key] = entry
        for k in supply_keys:
            val = data.get(k)
            if val is not None:
                entry[k] = int(entry[k]) + int(val)
        for k in window_keys:
            val = data.get(k)
            if val is not None:
                entry[k] = (0 if entry[k] is None else int(entry[k])) + int(val)
        wh_gap = compute_selfop_gap_quantity(
            stock=int(data.get("availableQuantity") or 0),
            in_transit=int(data.get("purchaseInTransitQuantity") or 0) + int(data.get("transferInTransitQuantity") or 0),
            outbound_7d=data.get("outbound7dQuantity"),
            outbound_14d=data.get("outbound14dQuantity"),
            outbound_28d=data.get("outbound28dQuantity"),
            outbound_30d=data.get("outbound30dQuantity"),
            in_stock_days_7=data.get("inStockDays7"),
            in_stock_days_30=data.get("inStockDays30"),
            lead_days=cycle_days,
        )
        entry["gapQuantity"] = int(entry["gapQuantity"]) + wh_gap
        if str(data.get("sellOutOnly") or "").strip() in {"是", "true", "True", "1"}:
            entry["sellOutOnly"] = "是"

    all_skus = [entry["skuCode"] for entry in grouped.values()]
    profiles = resolve_selfop_sku_master_profiles(all_skus)
    out: list[dict[str, Any]] = []
    for entry in grouped.values():
        prof = profiles.get(entry["skuCode"])
        if prof and prof.get("erpMapped"):
            entry["erpMapped"] = True
            entry["productCode"] = prof["productCode"]
            if prof["productName"]:
                entry["productName"] = prof["productName"]
            if prof["brand"]:
                entry["brand"] = prof["brand"]
            if prof["category"]:
                entry["category"] = prof["category"]
            entry["supplier"] = prof["supplier"]
            entry["buyer"] = prof["buyer"]
            entry["operatorName"] = prof["operatorName"]
            entry["department"] = prof["department"]
        entry["requestedQuantity"] = int(entry["gapQuantity"])
        entry["missingWindows"] = [
            label for label, key_name in OUTBOUND_WINDOW_SPECS if entry.get(key_name) is None
        ]
        out.append(entry)
    return out
