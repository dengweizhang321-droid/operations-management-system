"""Step 6-3: Read-only supplier-grouped purchase sheet generator & disabled Jackyun adapter.

Hard safety guarantees:
- Strictly READ-ONLY: never writes `ReplenishmentPlanItem` (206 legacy plans untouched)
  and never modifies stock, sales, or Guangdong monitor records.
- Respects `recommendationsSuppressed`, `suggestionHold == "manual_review"`, and active
  `InventoryBulkHold` rows (manual holds / >180d age locks).
- Missing unit cost is ALWAYS marked `priceStatus = "待核"` with `unitCostCents = None`
  and `estimatedAmountCents = None` (never coerced to 0).
- `jackyun_purchase_write_adapter` is permanently disabled by default (`enabled=False`)
  and performs zero external HTTP/write operations.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.utils import timezone

from sales.auth import Principal

from .models import InventoryBulkHold

JACKYUN_PURCHASE_WRITE_ENABLED = False
JACKYUN_DISABLED_MESSAGE = "吉客云写入接口尚未开通，当前仅支持生成采购清单发群确认"


def _active_hold_codes() -> set[str]:
    """Return active manual-hold / age-lock product/sku codes (read-only)."""
    codes: set[str] = set()
    rows = InventoryBulkHold.objects.filter(active=True).values_list("product_code", "sku_code")
    for product_code, sku_code in rows:
        if product_code:
            codes.add(str(product_code).strip())
        if sku_code:
            codes.add(str(sku_code).strip())
    return codes


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _money_yuan(cents: int | None) -> str:
    if cents is None:
        return "待核"
    return f"{cents / 100:,.2f}"


def _build_text_summary(sheet: dict[str, Any]) -> str:
    header = (
        f"【待确认采购清单】日期 {sheet['generatedDate']}｜"
        f"供应商 {sheet['summary']['supplierCount']} 家｜"
        f"型号 {sheet['summary']['itemCount']} 个｜"
        f"合计 {sheet['summary']['totalQuantity']} 件"
    )
    if sheet["suppressed"]:
        return (
            f"{header}\n"
            f"已暂停生成精确采购建议：{sheet['suppressedReason'] or '数据质量门禁未通过或自动补货已关闭'}"
        )
    if sheet["summary"]["itemCount"] == 0:
        return f"{header}\n当前无待采购型号（已剔除停备货与待人工复核品）。"
    known_cents = sheet["summary"]["estimatedKnownAmountCents"]
    missing_price_count = sheet["summary"]["missingPriceItemCount"]
    amount_line = (
        f"已知金额估算：¥{_money_yuan(known_cents)}"
        + (f"（另有 {missing_price_count} 个型号缺价待核，未计入 0 元）" if missing_price_count else "")
    )
    lines = [header, amount_line]
    for group in sheet["groups"]:
        lines.append(
            f"\n▸ {group['supplier']}（{group['itemCount']} 个型号，共 {group['totalQuantity']} 件，"
            f"金额估算 {'¥' + _money_yuan(group['estimatedKnownAmountCents']) if group['pricedItemCount'] else '待核'}"
            + (f"，含 {group['missingPriceItemCount']} 个缺价待核" if group["missingPriceItemCount"] else "")
            + "）"
        )
        for item in group["items"]:
            spec = f"｜{item['specification']}" if item.get("specification") else ""
            price_text = f"单价¥{_money_yuan(item['unitCostCents'])}" if item["priceStatus"] == "已核" else "单价待核"
            amt_text = f"估算¥{_money_yuan(item['estimatedAmountCents'])}" if item["priceStatus"] == "已核" else "金额待核"
            lines.append(
                f"  - {item['productCode']} {item['productName']}{spec}｜{item['warehouse']}｜"
                f"建议 {item['suggestedQuantity']} 件｜{price_text}｜{amt_text}"
            )
    if sheet["excluded"]["manualHoldCount"] or sheet["excluded"]["manualReviewCount"]:
        lines.append(
            f"\n已剔除：人工停备货/库龄锁定 {sheet['excluded']['manualHoldCount']} 项，"
            f"待人工复核 {sheet['excluded']['manualReviewCount']} 项。"
        )
    lines.append("\n注：本清单仅基于系统建议补货与广东仓风险汇总，不会改动现有备货计划；需本人确认码确认后才会发群。")
    return "\n".join(lines)


def build_purchase_sheet_from_records(
    overview: dict[str, Any],
    *,
    guangdong_rows: list[dict[str, Any]] | None = None,
    hold_codes: set[str] | None = None,
    supplier_filter: str = "",
) -> dict[str, Any]:
    """Pure grouping/filtering logic (read-only, easily unit-testable)."""
    metrics = overview.get("metrics") if isinstance(overview.get("metrics"), dict) else {}
    suppressed = bool(metrics.get("recommendationsSuppressed"))
    sync = overview.get("sync") if isinstance(overview.get("sync"), dict) else {}
    generated_date = str(sync.get("inventoryAsOf") or timezone.localdate().isoformat())

    suppressed_reason = ""
    if suppressed:
        issues = metrics.get("qualityIssues") if isinstance(metrics.get("qualityIssues"), list) else []
        blocking = [str(i.get("message") or i.get("code") or "") for i in issues if isinstance(i, dict) and i.get("severity") == "blocking"]
        suppressed_reason = "；".join(x for x in blocking if x) or "库存数据质量门禁未通过或自动补货建议已关闭"

    gd_by_code: dict[str, dict[str, Any]] = {}
    for row in guangdong_rows or []:
        if isinstance(row, dict) and row.get("productCode"):
            gd_by_code[str(row["productCode"]).strip()] = row

    holds = hold_codes if hold_codes is not None else _active_hold_codes()
    filter_supplier = supplier_filter.strip()

    excluded_manual_hold: list[dict[str, str]] = []
    excluded_manual_review: list[dict[str, str]] = []
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

    if not suppressed:
        candidates = overview.get("recommendations") if isinstance(overview.get("recommendations"), list) else []
        raw_reviews = overview.get("reviewItems")
        if not isinstance(raw_reviews, list):
            mr = overview.get("manualReview")
            raw_reviews = mr.get("items") if isinstance(mr, dict) and isinstance(mr.get("items"), list) else []
        for rev in raw_reviews:
            if isinstance(rev, dict) and rev.get("productCode"):
                excluded_manual_review.append({
                    "productCode": str(rev["productCode"]),
                    "warehouse": str(rev.get("warehouse") or ""),
                    "reason": "manual_review",
                })

        for row in candidates:
            if not isinstance(row, dict):
                continue
            code = str(row.get("productCode") or "").strip()
            if not code:
                continue
            warehouse = str(row.get("warehouse") or "").strip()
            if row.get("suggestionHold") == "manual_review":
                excluded_manual_review.append({"productCode": code, "warehouse": warehouse, "reason": "manual_review"})
                continue
            if code in holds:
                excluded_manual_hold.append({"productCode": code, "warehouse": warehouse, "reason": "manual_hold_or_age_lock"})
                continue
            qty = _safe_int(row.get("suggestedQuantity")) or 0
            if qty <= 0:
                continue

            gd_row = gd_by_code.get(code)
            supplier = str(
                row.get("supplier")
                or (gd_row.get("supplier") if gd_row else "")
                or "未映射供应商"
            ).strip() or "未映射供应商"
            if filter_supplier and supplier != filter_supplier:
                continue

            raw_cost = row.get("unitCostCents")
            if raw_cost is None and gd_row is not None:
                raw_cost = gd_row.get("unitCostCents")
            unit_cost = _safe_int(raw_cost)
            if unit_cost is not None and unit_cost <= 0:
                unit_cost = None

            if unit_cost is not None:
                est_amount = unit_cost * qty
                price_status = "已核"
            else:
                est_amount = None
                price_status = "待核"

            grouped[supplier].append({
                "productCode": code,
                "productName": str(row.get("productName") or (gd_row.get("productName") if gd_row else "") or code),
                "specification": str(row.get("specification") or (gd_row.get("specification") if gd_row else "") or ""),
                "warehouse": warehouse,
                "supplier": supplier,
                "suggestedQuantity": qty,
                "unitCostCents": unit_cost,
                "estimatedAmountCents": est_amount,
                "priceStatus": price_status,
                "status": str(row.get("status") or ""),
                "guangdongRisk": str(gd_row.get("risk") or "") if gd_row else "",
                "guangdongRiskLabel": str(gd_row.get("riskLabel") or "") if gd_row else "",
                "buyer": str((gd_row.get("buyer") if gd_row else "") or ""),
            })

    groups: list[dict[str, Any]] = []
    total_qty = 0
    total_items = 0
    known_amount_cents = 0
    missing_price_items = 0
    for supplier in sorted(grouped):
        items = sorted(grouped[supplier], key=lambda it: (-it["suggestedQuantity"], it["productCode"], it["warehouse"]))
        grp_qty = sum(it["suggestedQuantity"] for it in items)
        priced = [it for it in items if it["estimatedAmountCents"] is not None]
        missing = len(items) - len(priced)
        grp_known_cents = sum(it["estimatedAmountCents"] for it in priced)
        groups.append({
            "supplier": supplier,
            "itemCount": len(items),
            "totalQuantity": grp_qty,
            "pricedItemCount": len(priced),
            "missingPriceItemCount": missing,
            "estimatedKnownAmountCents": grp_known_cents,
            "hasMissingPrice": missing > 0,
            "items": items,
        })
        total_qty += grp_qty
        total_items += len(items)
        known_amount_cents += grp_known_cents
        missing_price_items += missing

    rec_count = _safe_int(metrics.get("recommendationCount"))
    candidates_list = overview.get("recommendations") if isinstance(overview.get("recommendations"), list) else []
    truncated = (not suppressed) and rec_count is not None and rec_count > len(candidates_list)
    sheet = {
        "generatedDate": generated_date,
        "inventoryAsOf": sync.get("inventoryAsOf"),
        "salesThrough": sync.get("salesThrough"),
        "suppressed": suppressed,
        "suppressedReason": suppressed_reason,
        "truncated": truncated,
        "legacyPlansModified": False,
        "groups": groups,
        "excluded": {
            "manualHoldCount": len(excluded_manual_hold),
            "manualReviewCount": len(excluded_manual_review),
            "manualHoldItems": excluded_manual_hold[:50],
            "manualReviewItems": excluded_manual_review[:50],
        },
        "summary": {
            "supplierCount": len(groups),
            "itemCount": total_items,
            "totalQuantity": total_qty,
            "estimatedKnownAmountCents": known_amount_cents,
            "missingPriceItemCount": missing_price_items,
            "priceComplete": missing_price_items == 0,
        },
        "jackyunWriteAdapter": {
            "enabled": JACKYUN_PURCHASE_WRITE_ENABLED,
            "message": JACKYUN_DISABLED_MESSAGE,
        },
    }
    sheet["text"] = _build_text_summary(sheet)
    return sheet


def build_purchase_sheet(principal: Principal, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a read-only supplier-grouped purchase sheet from live overview + Guangdong risks."""
    from .errors import InventoryApiError
    from .guangdong import MAX_ITEMS as GD_MAX_ITEMS, monitor as gd_monitor
    from .query import _filtered_overview, _overview_items, _quality, inventory_overview
    from django.utils import timezone as dj_tz

    opts = dict(options or {})
    supplier_filter = str(opts.pop("supplier", "") or "").strip()
    warehouse_raw = opts.pop("warehouse", None)
    overview_opts: dict[str, Any] = {"page": 1, "pageSize": 50, **opts}
    if isinstance(warehouse_raw, str) and warehouse_raw.strip():
        overview_opts["warehouses"] = [warehouse_raw.strip()]
    overview = inventory_overview(principal, overview_opts)

    # Avoid silent [:50] truncation from inventory_overview when recommendationCount > len(recommendations).
    metrics = overview.get("metrics") if isinstance(overview.get("metrics"), dict) else {}
    suppressed = bool(metrics.get("recommendationsSuppressed"))
    rec_count = _safe_int(metrics.get("recommendationCount")) or 0
    recs = overview.get("recommendations") if isinstance(overview.get("recommendations"), list) else []
    if not suppressed and rec_count > len(recs):
        latest, all_items, inv_settings, _sales_start, _sales_end, _rev = _overview_items(principal, overview_opts)
        stale = bool(latest and (dj_tz.localdate() - latest.snapshot_date).days > 3)
        included = [item for item in all_items if bool(item.get("includedInInventory", True))]
        quality = _quality(included, stale, bool(inv_settings["autoReplenishment"]))
        if not quality["recommendationsSuppressed"]:
            filtered = _filtered_overview(all_items, overview_opts)
            overview = {
                **overview,
                "recommendations": sorted(
                    [dict(item) for item in filtered if int(item["suggestedQuantity"] or 0) > 0],
                    key=lambda item: (-int(item["suggestedQuantity"] or 0), str(item["productCode"]), str(item["warehouse"])),
                ),
                "reviewItems": [
                    dict(item) for item in filtered if item.get("suggestionHold") == "manual_review"
                ],
            }

    gd_rows: list[dict[str, Any]] = []
    try:
        gd_payload = gd_monitor(principal, {"page": 1, "pageSize": GD_MAX_ITEMS})
        if isinstance(gd_payload.get("items"), list):
            gd_rows = gd_payload["items"]
    except InventoryApiError as err:
        if err.code not in {"not_found", "not_configured"}:
            raise
        gd_rows = []
    return build_purchase_sheet_from_records(
        overview,
        guangdong_rows=gd_rows,
        hold_codes=_active_hold_codes(),
        supplier_filter=supplier_filter,
    )


def jackyun_purchase_write_adapter(sheet: dict[str, Any], principal: Principal | None = None) -> dict[str, Any]:
    """Reserved extension point for future Jackyun purchase-order writes.

    Always disabled in Step 6 (`JACKYUN_PURCHASE_WRITE_ENABLED = False`).
    """
    return {
        "ok": False,
        "enabled": False,
        "code": "jackyun_write_not_enabled",
        "message": JACKYUN_DISABLED_MESSAGE,
        "supplierCount": int((sheet.get("summary") or {}).get("supplierCount") or 0) if isinstance(sheet, dict) else 0,
        "externalWritePerformed": False,
    }
