"""Stage 3-B: Netshop Exclusion (EXCL|) negative offsets with 0003 revision & aggregate parity.

CRITICAL COMPLIANCE GUARDS:
1. Only explicit Jackyun special flags (`jackyun_flag`) or designated brush/internal
   warehouses (`brush_warehouse`, e.g. 刷刷仓) may propose exclusion drafts.
   NEVER auto-exclude or propose drafts based on AOV / order-amount spikes (客单突刺).
2. Original source `NetshopImportBatch` and `NetshopImportFingerprint` records stay 100%
   untouched. Offsets are stored as synthetic `EXCL|` batches & negative-delta `NetshopRow`s.
3. All writes run inside `transaction.atomic()`, bump `NetshopDataRevision` (`0003` guard),
   bump product-daily scope revisions, and rebuild `NetshopPromotion*` aggregate parity
   via `_rebuild_promotion_scope` so `promotion_insights` `aggregateReconciled` stays green.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone

from sales.auth import Principal

from .errors import NetshopApiError
from .sales_client import CONTROLLED_JD_ALIASES
from .import_service import (
    _bump_global_revision,
    _bump_product_daily_revision,
    _bump_promotion_revision,
    _lock_scope,
    _rebuild_promotion_scope,
    _sha256_text,
    assert_active_authority,
)
from .models import (
    NetshopExclusion,
    NetshopImportBatch,
    NetshopPromotionAggregateControl,
    NetshopPromotionAggregateManifest,
    NetshopPromotionAggregateState,
    NetshopPromotionProductDaily,
    NetshopPromotionShopDaily,
    NetshopRow,
)
from .promotion_presence import cache_values


EXCL_PREFIX = "EXCL|"
EXCL_BATCH_PREFIX = "excl-batch:"
EXCL_LABEL = "异常剔除"
ISO_DATE_RE = re.compile(r"^(?:19|20|21)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$")

SUPPORTED_PLATFORMS = frozenset({"京东", "天猫"})
CODE_TYPES = frozenset({"sku", "spu", "ad_spend"})
ALLOWED_TRIGGER_SOURCES = frozenset({"jackyun_flag", "brush_warehouse", "manual_draft"})
AUTO_TRIGGER_SOURCES = frozenset({"jackyun_flag", "brush_warehouse"})
BRUSH_WAREHOUSES = frozenset({"刷刷仓", "brush_warehouse", "内部刷单仓"})
JACKYUN_SPECIAL_FLAGS = frozenset({"刷单", "异常", "测试", "内购", "异常刷单", "jackyun_flag"})
FORBIDDEN_TRIGGER_TERMS = ("aov_spike", "order_amount_spike", "客单突刺", "客单价突刺", "客单异常")


def _now_iso() -> str:
    return timezone.now().isoformat()


def _nonneg_int(value: object, label: str, *, allow_none: bool = False) -> int | None:
    if value is None or value == "":
        return None if allow_none else 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise NetshopApiError(f"{label}必须是整数", code="invalid_request", status=400)
    if value < 0 or value > 9_007_199_254_740_991:
        raise NetshopApiError(f"{label}不能为负数或超出安全整数范围", code="invalid_request", status=400)
    return value


def _iso_date(value: object, label: str = "businessDate") -> str:
    text = str(value or "").strip()
    if not ISO_DATE_RE.fullmatch(text):
        raise NetshopApiError(f"{label}必须是有效的 YYYY-MM-DD 自然日", code="invalid_request", status=400)
    try:
        if date.fromisoformat(text).isoformat() != text:
            raise ValueError
    except ValueError as err:
        raise NetshopApiError(f"{label}必须是有效的 YYYY-MM-DD 自然日", code="invalid_request", status=400) from err
    return text


def _contains_forbidden_aov_trigger(raw: Mapping[str, object]) -> bool:
    for key in ("triggerSource", "trigger_source", "signalType", "signal_type", "autoRule", "reason"):
        val = str(raw.get(key) or "").strip().lower()
        if any(marker in val for marker in FORBIDDEN_TRIGGER_TERMS):
            return True
    return False


def validate_exclusion_trigger(item: Mapping[str, object], *, auto_mode: bool = False) -> str:
    """Enforce trigger compliance: only Jackyun flags or brush warehouses (never AOV spikes)."""
    if _contains_forbidden_aov_trigger(item):
        raise NetshopApiError(
            "严禁按客单价突刺或订单金额异常自动触发剔除；仅允许吉客云特殊标记或刷刷仓触发",
            code="forbidden_exclusion_trigger",
            status=422,
        )
    trigger = str(item.get("triggerSource") or item.get("trigger_source") or "").strip()
    if not trigger:
        if item.get("jackyunFlag") or item.get("jackyun_flag"):
            trigger = "jackyun_flag"
        elif str(item.get("warehouse") or "").strip() in BRUSH_WAREHOUSES:
            trigger = "brush_warehouse"
    allowed = AUTO_TRIGGER_SOURCES if auto_mode else ALLOWED_TRIGGER_SOURCES
    if trigger not in allowed:
        raise NetshopApiError(
            f"剔除触发来源 {trigger!r} 无效；{'自动草稿仅允许 jackyun_flag / brush_warehouse' if auto_mode else '仅允许 jackyun_flag / brush_warehouse / manual_draft'}",
            code="forbidden_exclusion_trigger" if auto_mode else "invalid_request",
            status=422,
        )
    if trigger == "jackyun_flag" and auto_mode:
        flag = str(item.get("jackyunFlag") or item.get("jackyun_flag") or "").strip()
        if not flag:
            raise NetshopApiError("jackyun_flag 自动触发必须提供明确的吉客云特殊标记", code="invalid_request", status=422)
    if trigger == "brush_warehouse" and auto_mode:
        wh = str(item.get("warehouse") or item.get("warehouseType") or "").strip()
        if wh and wh not in BRUSH_WAREHOUSES:
            raise NetshopApiError("brush_warehouse 自动触发必须来自指定刷刷仓", code="invalid_request", status=422)
    return trigger


def normalize_exclusion_item(raw: Mapping[str, object], *, auto_mode: bool = False) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise NetshopApiError("剔除条目必须是对象", code="invalid_request", status=400)
    trigger_source = validate_exclusion_trigger(raw, auto_mode=auto_mode)
    platform = str(raw.get("platform") or "").strip()
    if platform not in SUPPORTED_PLATFORMS:
        raise NetshopApiError("platform 必须是 京东 或 天猫", code="invalid_request", status=400)
    shop_name = str(raw.get("shopName") or raw.get("shop_name") or "").strip()
    if not shop_name or len(shop_name) > 100:
        raise NetshopApiError("shopName 不能为空且不超过 100 字符", code="invalid_request", status=400)
    business_date = _iso_date(raw.get("businessDate") or raw.get("business_date"))
    code_type = str(raw.get("codeType") or raw.get("code_type") or "sku").strip()
    if code_type not in CODE_TYPES:
        raise NetshopApiError("codeType 必须是 sku / spu / ad_spend", code="invalid_request", status=400)
    if platform == "天猫" and code_type == "sku":
        raise NetshopApiError("天猫平台仅支持 spu 或 ad_spend 剔除维度", code="invalid_request", status=422)
    code = str(raw.get("code") or "").strip()
    if not code or len(code) > 200:
        raise NetshopApiError("code 不能为空且不超过 200 字符", code="invalid_request", status=400)

    sales_deduct_cents = _nonneg_int(raw.get("salesDeductCents") if "salesDeductCents" in raw else raw.get("sales_deduct_cents"), "salesDeductCents") or 0
    qty_deduct = _nonneg_int(raw.get("qtyDeduct") if "qtyDeduct" in raw else raw.get("qty_deduct"), "qtyDeduct") or 0
    uv_deduct = _nonneg_int(raw.get("uvDeduct") if "uvDeduct" in raw else raw.get("uv_deduct"), "uvDeduct") or 0
    buyers_deduct = _nonneg_int(raw.get("buyersDeduct") if "buyersDeduct" in raw else raw.get("buyers_deduct"), "buyersDeduct") or 0
    spu_uv_deduct = _nonneg_int(
        raw.get("spuUvDeduct") if "spuUvDeduct" in raw else raw.get("spu_uv_deduct"),
        "spuUvDeduct",
        allow_none=True,
    )
    spu_buyers_deduct = _nonneg_int(
        raw.get("spuBuyersDeduct") if "spuBuyersDeduct" in raw else raw.get("spu_buyers_deduct"),
        "spuBuyersDeduct",
        allow_none=True,
    )
    ad_spend_deduct_cents = _nonneg_int(
        raw.get("adSpendDeductCents") if "adSpendDeductCents" in raw else raw.get("ad_spend_deduct_cents"),
        "adSpendDeductCents",
    ) or 0
    if code_type == "spu" and (spu_uv_deduct is not None or spu_buyers_deduct is not None):
        raise NetshopApiError("SPU 剔除条目不能再填写 SPU 层人数覆写字段", code="invalid_request", status=422)
    if (
        sales_deduct_cents == 0
        and qty_deduct == 0
        and uv_deduct == 0
        and buyers_deduct == 0
        and ad_spend_deduct_cents == 0
    ):
        raise NetshopApiError("剔除条目至少需要一项大于 0 的扣减金额或数量", code="invalid_request", status=422)

    refs_raw = raw.get("sourceOrderRefs") if "sourceOrderRefs" in raw else raw.get("source_order_refs")
    if refs_raw is None:
        source_order_refs: list[str] = []
    elif isinstance(refs_raw, list):
        source_order_refs = [str(x).strip()[:128] for x in refs_raw[:200] if str(x).strip()]
    else:
        raise NetshopApiError("sourceOrderRefs 必须是数组", code="invalid_request", status=400)

    note = str(raw.get("note") or "").strip()[:1000]
    draft_id = str(raw.get("draftId") or raw.get("draft_id") or "").strip()[:128]
    return {
        "id": raw.get("id"),
        "platform": platform,
        "shop_name": shop_name,
        "business_date": business_date,
        "code_type": code_type,
        "code": code,
        "sales_deduct_cents": sales_deduct_cents,
        "qty_deduct": qty_deduct,
        "uv_deduct": uv_deduct,
        "buyers_deduct": buyers_deduct,
        "spu_uv_deduct": spu_uv_deduct,
        "spu_buyers_deduct": spu_buyers_deduct,
        "ad_spend_deduct_cents": ad_spend_deduct_cents,
        "trigger_source": trigger_source,
        "source_order_refs": source_order_refs,
        "note": note,
        "draft_id": draft_id,
    }


def detect_exclusion_candidates(orders: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Scan order records and propose exclusion candidates ONLY from jackyun_flag or brush_warehouse.

    AOV / order-amount spikes are explicitly ignored / rejected and counted in `skippedAovSpikes`.
    Multiple orders for the same `(platform, shop_name, business_date, code_type, code)` — including
    when both `brush_warehouse` and `jackyun_flag` match on the same day — are aggregated into a
    single combined candidate so `apply_exclusion_confirmed` never overwrites one trigger with another.
    """
    merged_by_key: dict[tuple[str, str, str, str, str], dict[str, object]] = {}
    triggers_by_key: dict[tuple[str, str, str, str, str], list[str]] = {}
    notes_by_key: dict[tuple[str, str, str, str, str], list[str]] = {}
    skipped_aov = 0
    for order in orders:
        if not isinstance(order, Mapping):
            continue
        jackyun_flag = str(order.get("jackyunFlag") or order.get("jackyun_flag") or "").strip()
        warehouse = str(order.get("warehouse") or order.get("warehouseType") or "").strip()
        has_jackyun = bool(jackyun_flag)
        has_brush_wh = warehouse in BRUSH_WAREHOUSES or order.get("is_business_row") is False
        if not has_jackyun and not has_brush_wh:
            if _contains_forbidden_aov_trigger(order) or order.get("aovSpike") or order.get("isAovSpike"):
                skipped_aov += 1
            continue
        order_triggers: list[str] = []
        raw_matched = order.get("matchedTriggers")
        if isinstance(raw_matched, (list, tuple)):
            for t in raw_matched:
                ts = str(t or "").strip()
                if ts in AUTO_TRIGGER_SOURCES and ts not in order_triggers:
                    order_triggers.append(ts)
        if has_jackyun and "jackyun_flag" not in order_triggers:
            order_triggers.append("jackyun_flag")
        if has_brush_wh and "brush_warehouse" not in order_triggers:
            order_triggers.append("brush_warehouse")
        trigger_source = "jackyun_flag" if "jackyun_flag" in order_triggers else "brush_warehouse"
        candidate_input = {
            **dict(order),
            "triggerSource": trigger_source,
        }
        norm = normalize_exclusion_item(candidate_input, auto_mode=True)
        key = (
            str(norm["platform"]),
            str(norm["shop_name"]),
            str(norm["business_date"]),
            str(norm["code_type"]),
            str(norm["code"]),
        )
        if key not in merged_by_key:
            merged_by_key[key] = norm
            triggers_by_key[key] = list(order_triggers)
            notes_by_key[key] = [str(norm["note"])] if norm["note"] else []
        else:
            existing = merged_by_key[key]
            existing["sales_deduct_cents"] = int(existing["sales_deduct_cents"]) + int(norm["sales_deduct_cents"])
            existing["qty_deduct"] = int(existing["qty_deduct"]) + int(norm["qty_deduct"])
            existing["uv_deduct"] = int(existing["uv_deduct"]) + int(norm["uv_deduct"])
            existing["buyers_deduct"] = int(existing["buyers_deduct"]) + int(norm["buyers_deduct"])
            existing["ad_spend_deduct_cents"] = int(existing["ad_spend_deduct_cents"]) + int(norm["ad_spend_deduct_cents"])
            if norm["spu_uv_deduct"] is not None:
                existing["spu_uv_deduct"] = int(existing["spu_uv_deduct"] or 0) + int(norm["spu_uv_deduct"])
            if norm["spu_buyers_deduct"] is not None:
                existing["spu_buyers_deduct"] = int(existing["spu_buyers_deduct"] or 0) + int(norm["spu_buyers_deduct"])
            refs: list[str] = list(existing["source_order_refs"])  # type: ignore[arg-type]
            for ref in norm["source_order_refs"]:  # type: ignore[attr-defined]
                if ref not in refs and len(refs) < 200:
                    refs.append(ref)
            existing["source_order_refs"] = refs
            for t in order_triggers:
                if t not in triggers_by_key[key]:
                    triggers_by_key[key].append(t)
            if norm["note"] and norm["note"] not in notes_by_key[key]:
                notes_by_key[key].append(str(norm["note"]))

    candidates: list[dict[str, object]] = []
    for key, cand in merged_by_key.items():
        matched_triggers = sorted(triggers_by_key[key])
        cand["trigger_source"] = "jackyun_flag" if "jackyun_flag" in matched_triggers else "brush_warehouse"
        cand["matchedTriggers"] = matched_triggers
        combined_note = "；".join(notes_by_key[key])
        if len(matched_triggers) > 1 and "[triggers:" not in combined_note:
            trig_tag = f"[triggers:{','.join(matched_triggers)}]"
            combined_note = f"{combined_note} {trig_tag}".strip()
        cand["note"] = combined_note[:1000]
        candidates.append(cand)

    return {
        "candidates": candidates,
        "skippedAovSpikes": skipped_aov,
        "autoTriggerPolicy": "jackyun_flag_or_brush_warehouse_only",
    }


def propose_exclusion_draft(payload: Mapping[str, object]) -> dict[str, object]:
    """Validate and build a `netshop_exclusion_draft` payload (blocks AOV spike triggers)."""
    raw_items = payload.get("exclusions") if isinstance(payload.get("exclusions"), list) else [payload]
    if not raw_items:
        raise NetshopApiError("请提供至少一条剔除条目", code="invalid_request", status=400)
    auto_mode = bool(payload.get("autoTriggered", True))
    normalized = [normalize_exclusion_item(item, auto_mode=auto_mode) for item in raw_items]
    first = normalized[0]
    total_sales_cents = sum(int(item["sales_deduct_cents"]) for item in normalized)
    total_ad_cents = sum(int(item["ad_spend_deduct_cents"]) for item in normalized)
    return {
        "actionKind": "netshop_exclusion_draft",
        "title": f"异常剔除草稿 · {first['platform']} {first['shop_name']} {first['business_date']}（{len(normalized)}条）",
        "summary": (
            f"触发来源：{first['trigger_source']}；扣减销售额 {total_sales_cents / 100:.2f} 元，"
            f"扣减推广花费 {total_ad_cents / 100:.2f} 元。"
        ),
        "payload": {
            "exclusions": normalized,
            "triggerSource": first["trigger_source"],
        },
    }


def _resolve_spu_for_sku(platform: str, shop_name: str, sku_code: str) -> str:
    row = (
        NetshopRow.objects.filter(
            platform=platform,
            shop_name=shop_name,
            sku_id=sku_code,
            source__in=["jd_product_master", "jd_sku_daily"],
        )
        .exclude(spu_id="")
        .order_by("-snapshot_date", "-business_date", "-id")
        .values_list("spu_id", flat=True)
        .first()
    )
    return str(row or "").strip()


def _ref_metadata(platform: str, shop_name: str, business_date: str, dataset: str, id_col: str, code: str) -> dict[str, str]:
    row = (
        NetshopRow.objects.filter(
            platform=platform,
            shop_name=shop_name,
            business_date=business_date,
            dataset=dataset,
            **{id_col: code},
        )
        .exclude(source_row_key__startswith=EXCL_PREFIX)
        .values("product_name", "product_code", "category", "brand")
        .first()
    )
    if not row:
        return {"product_name": EXCL_LABEL, "product_code": "", "category": "", "brand": ""}
    return {
        "product_name": row["product_name"] or EXCL_LABEL,
        "product_code": row["product_code"] or "",
        "category": row["category"] or "",
        "brand": row["brand"] or "",
    }


def _promo_source_dataset(platform: str) -> tuple[str, str]:
    return ("jd_promotion", "ad") if platform == "京东" else ("tmall_promotion", "promotion_daily")


def _cleanup_empty_promotion_day(platform: str, shop_name: str, business_date: str) -> None:
    now = _now_iso()
    aggregate_filter = {
        "platform": platform,
        "shop_name": shop_name,
        "business_date": business_date,
    }
    NetshopPromotionProductDaily.objects.filter(**aggregate_filter).delete()
    NetshopPromotionShopDaily.objects.filter(**aggregate_filter).delete()
    NetshopPromotionAggregateState.objects.filter(**aggregate_filter).delete()

    platform_products = NetshopPromotionProductDaily.objects.filter(platform=platform)
    platform_shops = NetshopPromotionShopDaily.objects.filter(platform=platform)
    platform_states = NetshopPromotionAggregateState.objects.filter(platform=platform)
    aggregate = platform_shops.aggregate(cutoff=Max("business_date"))
    manifest, _ = NetshopPromotionAggregateManifest.objects.select_for_update().get_or_create(
        platform=platform,
        defaults={"invalidated_at": now},
    )
    manifest.ready = not platform_states.filter(ready=False).exists()
    manifest.historical_data_cutoff = aggregate["cutoff"]
    manifest.source_shop_count = platform_shops.values("shop_name").distinct().count()
    manifest.raw_row_count = platform_states.aggregate(value=Sum("raw_row_count"))["value"] or 0
    manifest.product_row_count = platform_products.count()
    manifest.shop_day_count = platform_shops.count()
    manifest.state_day_count = platform_states.count()
    manifest.completed_at = now
    manifest.invalidated_at = now
    manifest.data_version += 1
    manifest.save()

    control, _ = NetshopPromotionAggregateControl.objects.select_for_update().get_or_create(
        platform=platform, defaults={"updated_at": now}
    )
    control.maintenance_version += 1
    control.maintenance_previous_ready = manifest.ready
    control.updated_at = now
    control.save()
    _bump_promotion_revision(platform, shop_name)


def _resync_excl_scope(platform: str, shop_name: str, business_date: str, *, actor_email: str) -> dict[str, object]:
    """Rebuild synthetic EXCL| batches & rows for (platform, shop_name, business_date) inside atomic txn.

    Original source batches & fingerprints remain 100% untouched.
    """
    scope_prefix = f"{EXCL_PREFIX}{platform}|{shop_name}|{business_date}|"
    batch_prefix = f"{EXCL_BATCH_PREFIX}{platform}:{shop_name}:{business_date}"
    promo_source, promo_dataset = _promo_source_dataset(platform)

    had_promo_excl = NetshopRow.objects.filter(
        source=promo_source,
        dataset=promo_dataset,
        platform=platform,
        shop_name=shop_name,
        business_date=business_date,
        source_row_key__startswith=EXCL_PREFIX,
    ).exists()

    # Delete ONLY synthetic EXCL| rows for this scope/date.
    NetshopRow.objects.filter(
        platform=platform,
        shop_name=shop_name,
        business_date=business_date,
        source_row_key__startswith=EXCL_PREFIX,
    ).delete()

    applied = list(
        NetshopExclusion.objects.filter(
            platform=platform,
            shop_name=shop_name,
            business_date=business_date,
            status="applied",
        ).order_by("id")
    )

    # Aggregate deductions per (source, dataset, row_key) so multiple exclusions on same code sum cleanly.
    grouped_rows: dict[tuple[str, str], dict[str, dict[str, object]]] = defaultdict(dict)
    now = _now_iso()

    for excl in applied:
        if excl.code_type == "sku":
            # 1) JD SKU daily offset
            key_sku = f"{scope_prefix}sku_daily|{excl.code}"
            bucket = grouped_rows[("jd_sku_daily", "sku_daily")].setdefault(
                key_sku,
                {
                    "sku_id": excl.code,
                    "spu_id": _resolve_spu_for_sku(platform, shop_name, excl.code),
                    "sales": 0,
                    "qty": 0,
                    "uv": 0,
                    "buyers": 0,
                    "notes": [],
                    "excl_ids": [],
                },
            )
            bucket["sales"] = int(bucket["sales"]) + excl.sales_deduct_cents
            bucket["qty"] = int(bucket["qty"]) + excl.qty_deduct
            bucket["uv"] = int(bucket["uv"]) + excl.uv_deduct
            bucket["buyers"] = int(bucket["buyers"]) + excl.buyers_deduct
            bucket["notes"].append(excl.note or excl.trigger_source)
            bucket["excl_ids"].append(excl.id)

            # 2) Optional SPU daily offset when SPU mapping exists & either SPU daily exists or SPU people overrides given
            spu_id = str(bucket["spu_id"])
            spu_daily_exists = bool(
                spu_id
                and NetshopRow.objects.filter(
                    source="jd_sku_daily",
                    dataset="spu_daily",
                    platform=platform,
                    shop_name=shop_name,
                    business_date=business_date,
                    spu_id=spu_id,
                )
                .exclude(source_row_key__startswith=EXCL_PREFIX)
                .exists()
            )
            if spu_id and (spu_daily_exists or excl.spu_uv_deduct is not None or excl.spu_buyers_deduct is not None):
                spu_uv = excl.spu_uv_deduct if excl.spu_uv_deduct is not None else excl.uv_deduct
                spu_buyers = excl.spu_buyers_deduct if excl.spu_buyers_deduct is not None else excl.buyers_deduct
                key_spu = f"{scope_prefix}spu_daily|{spu_id}|{excl.code}"
                sbucket = grouped_rows[("jd_sku_daily", "spu_daily")].setdefault(
                    key_spu,
                    {
                        "sku_id": "",
                        "spu_id": spu_id,
                        "sales": 0,
                        "qty": 0,
                        "uv": 0,
                        "buyers": 0,
                        "notes": [],
                        "excl_ids": [],
                    },
                )
                sbucket["sales"] = int(sbucket["sales"]) + excl.sales_deduct_cents
                sbucket["qty"] = int(sbucket["qty"]) + excl.qty_deduct
                sbucket["uv"] = int(sbucket["uv"]) + spu_uv
                sbucket["buyers"] = int(sbucket["buyers"]) + spu_buyers
                sbucket["notes"].append(excl.note or excl.trigger_source)
                sbucket["excl_ids"].append(excl.id)

        elif excl.code_type == "spu":
            prod_source = "jd_sku_daily" if platform == "京东" else "tmall_product_daily"
            key_spu = f"{scope_prefix}spu_daily|{excl.code}"
            sbucket = grouped_rows[(prod_source, "spu_daily")].setdefault(
                key_spu,
                {
                    "sku_id": "",
                    "spu_id": excl.code,
                    "sales": 0,
                    "qty": 0,
                    "uv": 0,
                    "buyers": 0,
                    "notes": [],
                    "excl_ids": [],
                },
            )
            sbucket["sales"] = int(sbucket["sales"]) + excl.sales_deduct_cents
            sbucket["qty"] = int(sbucket["qty"]) + excl.qty_deduct
            sbucket["uv"] = int(sbucket["uv"]) + excl.uv_deduct
            sbucket["buyers"] = int(sbucket["buyers"]) + excl.buyers_deduct
            sbucket["notes"].append(excl.note or excl.trigger_source)
            sbucket["excl_ids"].append(excl.id)

        if excl.ad_spend_deduct_cents > 0 or excl.code_type == "ad_spend":
            key_ad = f"{scope_prefix}{promo_dataset}|{excl.code}"
            abucket = grouped_rows[(promo_source, promo_dataset)].setdefault(
                key_ad,
                {
                    "sku_id": excl.code if platform == "京东" else "",
                    "spu_id": excl.code if platform == "天猫" else _resolve_spu_for_sku(platform, shop_name, excl.code),
                    "spend": 0,
                    "notes": [],
                    "excl_ids": [],
                },
            )
            abucket["spend"] = int(abucket["spend"]) + excl.ad_spend_deduct_cents
            abucket["notes"].append(excl.note or excl.trigger_source)
            abucket["excl_ids"].append(excl.id)

    # Determine deterministic synthetic EXCL| batch IDs per (source, dataset).
    # Single dataset or primary product dataset gets exact `excl-batch:{platform}:{shop_name}:{business_date}`.
    dataset_keys = sorted(grouped_rows.keys())
    primary_key = None
    if len(dataset_keys) == 1:
        primary_key = dataset_keys[0]
    elif ("jd_sku_daily", "sku_daily") in grouped_rows:
        primary_key = ("jd_sku_daily", "sku_daily")
    elif ("tmall_product_daily", "spu_daily") in grouped_rows:
        primary_key = ("tmall_product_daily", "spu_daily")
    elif ("jd_sku_daily", "spu_daily") in grouped_rows:
        primary_key = ("jd_sku_daily", "spu_daily")

    batch_id_map: dict[tuple[str, str], str] = {}
    for sd_key in dataset_keys:
        if sd_key == primary_key:
            batch_id_map[sd_key] = batch_prefix
        else:
            batch_id_map[sd_key] = f"{batch_prefix}:{sd_key[1]}"

    # Mark obsolete synthetic EXCL| batches as reverted for this scope/date
    # (never touch original batches, and never DELETE NetshopImportBatch because
    # teruisi_netshop_writer only has SELECT/INSERT/UPDATE on netshop_import_batches).
    keep_batch_ids = set(batch_id_map.values())
    NetshopImportBatch.objects.filter(
        platform=platform,
        shop_name=shop_name,
        id__startswith=batch_prefix,
    ).exclude(id__in=keep_batch_ids).update(
        status="reverted",
        row_count=0,
        inserted_count=0,
        completed_at=None,
    )

    created_batches: list[str] = []
    product_daily_touched = False
    promo_batch_id: str | None = None
    last_batch_id = batch_prefix
    last_content_hash = _sha256_text(f"excl-empty:{batch_prefix}")
    last_state_token = _sha256_text(f"excl-state:{batch_prefix}:{now}")

    for (source, dataset), entries in sorted(grouped_rows.items()):
        batch_id = batch_id_map[(source, dataset)]
        row_models: list[NetshopRow] = []
        row_hashes: list[str] = []

        for idx, (row_key, item) in enumerate(sorted(entries.items()), start=1):
            raw_json = {
                "异常剔除": True,
                "剔除标签": EXCL_LABEL,
                "exclusionIds": item["excl_ids"],
                "notes": [n for n in item["notes"] if n],
            }
            if source in {"jd_promotion", "tmall_promotion"}:
                metrics_json: dict[str, object] = {
                    "spendCents": -int(item["spend"]),
                    "netTransactionAmountCents": 0,
                    "grossTransactionAmountCents": 0,
                    "impressions": 0,
                    "clicks": 0,
                    "netOrders": 0,
                    "favorites": 0,
                    "cartQuantity": 0,
                }
                id_col = "sku_id" if platform == "京东" else "spu_id"
                code_val = str(item["sku_id"] if platform == "京东" else item["spu_id"])
                ref = _ref_metadata(platform, shop_name, business_date, dataset, id_col, code_val)
                typed = {
                    "spend_cents": -int(item["spend"]),
                    "net_transaction_amount_cents": 0,
                    "gross_transaction_amount_cents": 0,
                    "impressions": 0,
                    "clicks": 0,
                    "net_orders": 0,
                    "favorites": 0,
                    "cart_quantity": 0,
                }
            else:
                metrics_json = {
                    "transactionAmountCents": -int(item["sales"]),
                    "transactionQuantity": -int(item["qty"]),
                    "visitors": -int(item["uv"]),
                    "transactionCustomers": -int(item["buyers"]),
                    "addCartCustomers": 0,
                    "refundAmountCents": 0,
                }
                id_col = "sku_id" if dataset == "sku_daily" else "spu_id"
                code_val = str(item["sku_id"] if dataset == "sku_daily" else item["spu_id"])
                ref = _ref_metadata(platform, shop_name, business_date, dataset, id_col, code_val)
                typed = {
                    "transaction_amount_cents": -int(item["sales"]),
                    "transaction_quantity": -int(item["qty"]),
                    "visitors": -int(item["uv"]),
                    "transaction_customers": -int(item["buyers"]),
                    "add_cart_customers": 0,
                    "refund_amount_cents": 0,
                }

            row_hash = _sha256_text(
                json.dumps(
                    {"key": row_key, "metrics": metrics_json, "raw": raw_json},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            row_hashes.append(row_hash)
            row_models.append(
                NetshopRow(
                    source_row_key=row_key,
                    source_row_hash=row_hash,
                    first_import_batch_id=batch_id,
                    last_import_batch_id=batch_id,
                    source_row_number=idx,
                    source=source,
                    dataset=dataset,
                    platform=platform,
                    shop_name=shop_name,
                    business_date=business_date,
                    snapshot_date=None,
                    product_code=ref["product_code"],
                    product_name=ref["product_name"] or EXCL_LABEL,
                    sku_id=str(item["sku_id"]),
                    spu_id=str(item["spu_id"]),
                    warehouse_type="",
                    category=ref["category"],
                    brand=ref["brand"],
                    metrics_json=metrics_json,
                    raw_json=raw_json,
                    created_at=now,
                    updated_at=now,
                    **cache_values(source, dataset, metrics_json, row_hash, batch_id),
                    **typed,
                )
            )

        content_hash = _sha256_text("".join(sorted(row_hashes)))
        state_token = _sha256_text(f"excl-state:{batch_id}:{content_hash}:{now}")
        batch_defaults = {
            "source": source,
            "dataset": dataset,
            "platform": platform,
            "shop_name": shop_name,
            "file_name": f"EXCL|{platform}|{shop_name}|{business_date}|{dataset}",
            "file_size_bytes": max(1, len(json.dumps(row_hashes))),
            "file_hash": _sha256_text(batch_id),
            "raw_file_hash": _sha256_text(f"raw:{batch_id}"),
            "content_hash": content_hash,
            "scope_key": _sha256_text(f"excl-scope:{source}:{dataset}:{platform}:{shop_name}:{business_date}"),
            "published_state_token": state_token,
            "sheet_name": "EXCL",
            "status": "completed",
            "row_count": len(row_models),
            "inserted_count": len(row_models),
            "duplicate_count": 0,
            "warning_count": 0,
            "date_min": business_date,
            "date_max": business_date,
            "snapshot_date": None,
            "warnings_json": [],
            "totals_json": {
                "syntheticExclusion": True,
                "rowCount": len(row_models),
                "dateMin": business_date,
                "dateMax": business_date,
            },
            "note": EXCL_LABEL,
            "actor_email": actor_email.strip().lower(),
            "created_at": now,
            "completed_at": now,
        }
        NetshopImportBatch.objects.update_or_create(id=batch_id, defaults=batch_defaults)
        NetshopRow.objects.bulk_create(row_models, batch_size=500)
        created_batches.append(batch_id)
        last_batch_id = batch_id
        last_content_hash = content_hash
        last_state_token = state_token

        if dataset in {"sku_daily", "spu_daily"}:
            product_daily_touched = True
        if (source, dataset) == (promo_source, promo_dataset):
            promo_batch_id = batch_id

    if product_daily_touched or not applied:
        _bump_product_daily_revision(platform, shop_name)

    # Maintain NetshopPromotion* aggregate parity cleanly.
    if promo_batch_id is not None:
        _rebuild_promotion_scope(
            {
                "source": promo_source,
                "dataset": promo_dataset,
                "platform": platform,
                "shopName": shop_name,
                "startDate": business_date,
                "endDate": business_date,
            },
            [{"businessDate": business_date}],
            promo_batch_id,
        )
    elif had_promo_excl:
        surviving = (
            NetshopRow.objects.filter(
                source=promo_source,
                dataset=promo_dataset,
                platform=platform,
                shop_name=shop_name,
                business_date=business_date,
            )
            .exclude(source_row_key__startswith=EXCL_PREFIX)
            .order_by("id")
            .first()
        )
        if surviving is not None:
            _rebuild_promotion_scope(
                {
                    "source": promo_source,
                    "dataset": promo_dataset,
                    "platform": platform,
                    "shopName": shop_name,
                    "startDate": business_date,
                    "endDate": business_date,
                },
                [{"businessDate": business_date}],
                surviving.last_import_batch_id,
            )
        else:
            _cleanup_empty_promotion_day(platform, shop_name, business_date)

    revision = _bump_global_revision(last_batch_id, last_content_hash, last_state_token)
    return {
        "platform": platform,
        "shopName": shop_name,
        "businessDate": business_date,
        "syntheticBatchIds": created_batches,
        "appliedExclusionCount": len(applied),
        "revision": revision,
    }


def apply_exclusion_confirmed(
    payload: Mapping[str, object],
    actor_email: str = "system",
) -> dict[str, object]:
    """Commit confirmed exclusion(s) inside transaction.atomic() with EXCL| offsets & aggregate parity."""
    if not isinstance(payload, Mapping):
        raise NetshopApiError("确认载荷必须是对象", code="invalid_request", status=400)
    raw_items = payload.get("exclusions") if isinstance(payload.get("exclusions"), list) else [payload]
    if not raw_items:
        raise NetshopApiError("确认剔除请求必须包含至少一条记录", code="invalid_request", status=400)
    top_draft_id = str(payload.get("draftId") or payload.get("draft_id") or "").strip()[:128]
    normalized_items = [normalize_exclusion_item(item, auto_mode=False) for item in raw_items]

    actor = actor_email.strip().lower() or "system"
    with transaction.atomic():
        if settings.DJANGO_PROCESS_ROLE == "netshop_writer":
            assert_active_authority()
        saved_ids: list[int] = []
        affected_scopes: set[tuple[str, str, str]] = set()
        for item in normalized_items:
            scope_key = _sha256_text(
                f"excl-lock:{item['platform']}:{item['shop_name']}:{item['business_date']}"
            )
            _lock_scope(scope_key)
            draft_id = item["draft_id"] or top_draft_id
            excl = None
            if item.get("id"):
                excl = NetshopExclusion.objects.select_for_update().filter(id=item["id"]).first()
            if excl is None and draft_id:
                excl = (
                    NetshopExclusion.objects.select_for_update()
                    .filter(
                        draft_id=draft_id,
                        platform=item["platform"],
                        shop_name=item["shop_name"],
                        business_date=item["business_date"],
                        code_type=item["code_type"],
                        code=item["code"],
                    )
                    .first()
                )
            if excl is None:
                excl = (
                    NetshopExclusion.objects.select_for_update()
                    .filter(
                        platform=item["platform"],
                        shop_name=item["shop_name"],
                        business_date=item["business_date"],
                        code_type=item["code_type"],
                        code=item["code"],
                    )
                    .exclude(status="reverted")
                    .order_by("id")
                    .first()
                )
            if excl is None:
                excl = NetshopExclusion.objects.create(
                    platform=item["platform"],
                    shop_name=item["shop_name"],
                    business_date=item["business_date"],
                    code_type=item["code_type"],
                    code=item["code"],
                    sales_deduct_cents=item["sales_deduct_cents"],
                    qty_deduct=item["qty_deduct"],
                    uv_deduct=item["uv_deduct"],
                    buyers_deduct=item["buyers_deduct"],
                    spu_uv_deduct=item["spu_uv_deduct"],
                    spu_buyers_deduct=item["spu_buyers_deduct"],
                    ad_spend_deduct_cents=item["ad_spend_deduct_cents"],
                    trigger_source=item["trigger_source"],
                    source_order_refs=item["source_order_refs"],
                    note=item["note"],
                    status="applied",
                    draft_id=draft_id,
                    created_by=actor,
                )
            else:
                excl.sales_deduct_cents = item["sales_deduct_cents"]
                excl.qty_deduct = item["qty_deduct"]
                excl.uv_deduct = item["uv_deduct"]
                excl.buyers_deduct = item["buyers_deduct"]
                excl.spu_uv_deduct = item["spu_uv_deduct"]
                excl.spu_buyers_deduct = item["spu_buyers_deduct"]
                excl.ad_spend_deduct_cents = item["ad_spend_deduct_cents"]
                excl.trigger_source = item["trigger_source"]
                excl.source_order_refs = item["source_order_refs"]
                excl.note = item["note"]
                excl.status = "applied"
                if draft_id:
                    excl.draft_id = draft_id
                if not excl.created_by:
                    excl.created_by = actor
                excl.save()
            saved_ids.append(excl.id)
            affected_scopes.add((excl.platform, excl.shop_name, excl.business_date))

        resync_results = [
            _resync_excl_scope(platform, shop_name, bdate, actor_email=actor)
            for platform, shop_name, bdate in sorted(affected_scopes)
        ]

    return {
        "ok": True,
        "status": "applied",
        "exclusionIds": saved_ids,
        "scopes": resync_results,
        "revision": resync_results[-1]["revision"] if resync_results else None,
    }


def revert_exclusion(
    exclusion_id_or_payload: int | Mapping[str, object],
    actor_email: str = "system",
) -> dict[str, object]:
    """Revert an applied NetshopExclusion and cleanly remove/recompute its EXCL| offsets."""
    if isinstance(exclusion_id_or_payload, Mapping):
        raw_id = exclusion_id_or_payload.get("exclusionId") or exclusion_id_or_payload.get("id")
        if raw_id is None:
            raise NetshopApiError("撤销剔除必须提供 exclusionId", code="invalid_request", status=400)
        excl_id = int(raw_id)
    else:
        excl_id = int(exclusion_id_or_payload)

    actor = actor_email.strip().lower() or "system"
    with transaction.atomic():
        if settings.DJANGO_PROCESS_ROLE == "netshop_writer":
            assert_active_authority()
        excl = NetshopExclusion.objects.select_for_update().filter(id=excl_id).first()
        if excl is None:
            raise NetshopApiError(f"剔除记录 #{excl_id} 不存在", code="not_found", status=404)
        scope_key = _sha256_text(f"excl-lock:{excl.platform}:{excl.shop_name}:{excl.business_date}")
        _lock_scope(scope_key)
        if excl.status != "reverted":
            excl.status = "reverted"
            excl.save(update_fields=["status"])
        resync = _resync_excl_scope(excl.platform, excl.shop_name, excl.business_date, actor_email=actor)

    return {
        "ok": True,
        "status": "reverted",
        "exclusionId": excl.id,
        "scope": resync,
        "revision": resync["revision"],
    }


def list_exclusions(
    *,
    platform: str | None = None,
    platforms: Sequence[str] | None = None,
    shop_name: str | None = None,
    business_date: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, object]:
    qs = NetshopExclusion.objects.all().order_by("-business_date", "-id")
    if platforms is not None:
        qs = qs.filter(platform__in=list(platforms))
    if platform:
        qs = qs.filter(platform=platform)
    if shop_name:
        qs = qs.filter(shop_name=shop_name)
    if business_date:
        qs = qs.filter(business_date=business_date)
    if status:
        qs = qs.filter(status=status)
    rows = list(qs[: max(1, min(limit, 500))])
    return {
        "items": [
            {
                "id": row.id,
                "platform": row.platform,
                "shopName": row.shop_name,
                "businessDate": row.business_date,
                "codeType": row.code_type,
                "code": row.code,
                "salesDeductCents": row.sales_deduct_cents,
                "qtyDeduct": row.qty_deduct,
                "uvDeduct": row.uv_deduct,
                "buyersDeduct": row.buyers_deduct,
                "spuUvDeduct": row.spu_uv_deduct,
                "spuBuyersDeduct": row.spu_buyers_deduct,
                "adSpendDeductCents": row.ad_spend_deduct_cents,
                "triggerSource": row.trigger_source,
                "sourceOrderRefs": row.source_order_refs,
                "note": row.note,
                "status": row.status,
                "draftId": row.draft_id,
                "createdBy": row.created_by,
                "createdAt": row.created_at.isoformat(),
            }
            for row in rows
        ],
        "count": len(rows),
    }


def _loopback_base_url(env_key: str, default_url: str, label: str) -> str:
    raw = (os.getenv(env_key, "").strip() or default_url).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise NetshopApiError(f"{label}地址必须为本机回环 HTTP 地址", code="invalid_request", status=400)
    return raw


def _signed_post_internal(
    base_url: str,
    path: str,
    payload: Mapping[str, object],
    principal: Principal,
    *,
    timeout: int = 15,
) -> dict[str, object]:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise NetshopApiError("内部服务签名密钥未配置", code="service_unavailable", status=503)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    stamp = str(int(time.time()))
    req_id = f"ns-excl-scan-{uuid.uuid4().hex[:16]}"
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
    canonical = "\n".join(["v1", stamp, req_id, "POST", path, "", digest, envelope])
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "X-Teruisi-Content-SHA256": digest,
            "X-Teruisi-Principal": envelope,
            "X-Teruisi-Request-Id": req_id,
            "X-Teruisi-Signature": f"v1={sig}",
            "X-Teruisi-Timestamp": stamp,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(4 * 1024 * 1024).decode("utf-8")
        parsed = json.loads(raw) if raw else {}
    if not isinstance(parsed, dict):
        raise NetshopApiError("跨服务读取返回格式异常", code="service_unavailable", status=503)
    return parsed


def _canonical_netshop_outlet(raw_platform: str, raw_shop: str, raw_channel: str = "") -> tuple[str, str] | None:
    p_text = (raw_platform or "").strip()
    s_text = (raw_shop or "").strip()
    c_text = (raw_channel or "").strip()
    if "京东" in p_text or p_text.upper() == "JD" or c_text.startswith("京东-"):
        plat = "京东"
    elif "天猫" in p_text or "淘宝" in p_text or p_text.upper() in {"TMALL", "TB"} or c_text.startswith("天猫-"):
        plat = "天猫"
    else:
        return None

    if plat == "京东":
        for canonical_shop, aliases in CONTROLLED_JD_ALIASES.items():
            if s_text == canonical_shop or s_text in aliases or c_text in aliases:
                return plat, canonical_shop
        cleaned = s_text.removeprefix("京东-").strip()
        return (plat, cleaned) if cleaned else None

    # Tmall canonical shop names in netshop usually keep '天猫-...' or exact shop name
    if s_text:
        if NetshopRow.objects.exclude(source_row_key__startswith=EXCL_PREFIX).filter(platform="天猫", shop_name=s_text).exists():
            return plat, s_text
        prefixed = f"天猫-{s_text.removeprefix('天猫-')}"
        if NetshopRow.objects.exclude(source_row_key__startswith=EXCL_PREFIX).filter(platform="天猫", shop_name=prefixed).exists():
            return plat, prefixed
        return plat, s_text
    if c_text:
        return plat, c_text
    return None


def _resolve_netshop_code_for_order_line(
    *,
    platform: str,
    shop_name: str,
    online_spec_code: str,
    product_code: str,
) -> tuple[str, str] | None:
    """Resolve (codeType, code) on Netshop from Jackyun order line online_spec_code / product_code."""
    code_type = "sku" if platform == "京东" else "spu"
    id_col = "sku_id" if platform == "京东" else "spu_id"
    spec = (online_spec_code or "").strip()
    pcode = (product_code or "").strip()

    if spec and (
        (platform == "京东" and spec.isdigit())
        or (platform == "天猫" and spec.isdigit())
    ):
        return code_type, spec

    # Look up in NetshopRow (shop_goods_mapping / product_master / daily) owned by netshop domain
    candidates = [c for c in (spec, pcode) if c]
    if candidates:
        row_val = (
            NetshopRow.objects.exclude(source_row_key__startswith=EXCL_PREFIX)
            .filter(platform=platform, shop_name=shop_name)
            .filter(Q(product_code__in=candidates) | Q(**{f"{id_col}__in": candidates}))
            .exclude(**{id_col: ""})
            .order_by("-snapshot_date", "-business_date", "-id")
            .values_list(id_col, flat=True)
            .first()
        )
        if row_val:
            return code_type, str(row_val).strip()

    fallback = spec or pcode
    return (code_type, fallback) if fallback else None


def _fetch_flagged_sales_lines_via_http(
    principal: Principal,
    *,
    start_date: str,
    end_date: str,
) -> list[dict[str, object]]:
    """Query sales.reader:8001 via HMAC HTTP for brush-warehouse & special-flag lines (paginated, fail-closed)."""
    sales_base = _loopback_base_url(
        "TERUISI_DJANGO_SALES_READER_BASE_URL",
        os.getenv("TERUISI_DJANGO_SALES_BASE_URL", "").strip() or "http://127.0.0.1:8001",
        "销售读取服务",
    )
    columns = [
        "id",
        "order_no",
        "online_order_no",
        "platform",
        "shop_name",
        "channel",
        "warehouse",
        "business_type",
        "is_business_row",
        "business_date",
        "product_code",
        "online_spec_code",
        "quantity",
        "allocated_amount_cents",
    ]
    filter_groups = [
        [
            {"field": "is_business_row", "op": "eq", "value": False},
            {"field": "business_date", "op": "gte", "value": start_date},
            {"field": "business_date", "op": "lte", "value": end_date},
        ],
        [
            {"field": "business_type", "op": "in", "value": sorted(JACKYUN_SPECIAL_FLAGS)},
            {"field": "business_date", "op": "gte", "value": start_date},
            {"field": "business_date", "op": "lte", "value": end_date},
        ],
    ]
    by_id: dict[object, dict[str, object]] = {}
    for filters in filter_groups:
        cursor: str | None = None
        pages = 0
        while True:
            pages += 1
            if pages > 500:
                raise NetshopApiError("扫描异常订单行数超过单次巡检安全上限，请缩短日期区间", code="payload_too_large", status=413)
            q_obj: dict[str, object] = {
                "columns": columns,
                "filters": filters,
                "pageSize": 100,
            }
            if cursor:
                q_obj["cursor"] = cursor
            resp = _signed_post_internal(
                sales_base,
                "/api/ai/dataset-records",
                {"dataset": "rows_sales_order_lines", "query": q_obj},
                principal,
            )
            rows = resp.get("rows")
            if not isinstance(rows, list):
                raise NetshopApiError("销售读取服务返回结构无效", code="service_unavailable", status=503)
            for r in rows:
                if isinstance(r, dict):
                    by_id[r.get("id") or len(by_id)] = r
            if not resp.get("hasMore"):
                break
            next_cursor = resp.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                raise NetshopApiError("销售读取服务分页游标缺失，已中止不完整扫描", code="service_unavailable", status=503)
            cursor = next_cursor
    return list(by_id.values())


def _fetch_flagged_sales_lines_orm_dev(*, start_date: str, end_date: str) -> list[dict[str, object]]:
    """Single-DB development fallback wrapped in a savepoint so failed SQL never poisons outer txns."""
    from sales.models import SalesOrderLine

    with transaction.atomic():
        qs = (
            SalesOrderLine.objects.filter(
                business_date__gte=start_date,
                business_date__lte=end_date,
            )
            .filter(
                Q(is_business_row=False)
                | Q(warehouse__in=list(BRUSH_WAREHOUSES))
                | Q(business_type__in=list(JACKYUN_SPECIAL_FLAGS))
            )
            .order_by("id")
            .values(
                "id",
                "order_no",
                "online_order_no",
                "platform",
                "shop_name",
                "channel",
                "warehouse",
                "business_type",
                "is_business_row",
                "business_date",
                "product_code",
                "online_spec_code",
                "quantity",
                "allocated_amount_cents",
            )[:10_000]
        )
        out: list[dict[str, object]] = []
        for r in qs:
            item = dict(r)
            if hasattr(item.get("business_date"), "isoformat"):
                item["business_date"] = item["business_date"].isoformat()
            out.append(item)
        return out


def _mint_action_drafts_for_exclusions(
    draft_specs: Sequence[Mapping[str, object]],
    principal: Principal,
    *,
    source_channel: str = "web",
) -> list[dict[str, object]]:
    """Mint 4-digit confirmation code drafts via ai.writer:8112 (or savepoint ORM in development)."""
    if not draft_specs:
        return []
    channel = str(source_channel or "web").strip().lower()
    if channel not in {"web", "dingtalk"}:
        raise NetshopApiError("sourceChannel 必须是 web 或 dingtalk", code="invalid_request", status=400)
    role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
    minted: list[dict[str, object]] = []
    ai_base_env = os.getenv("TERUISI_DJANGO_AI_WRITER_BASE_URL", "").strip()
    if role in {"netshop_reader", "netshop_writer"} or ai_base_env:
        try:
            ai_base = _loopback_base_url(
                "TERUISI_DJANGO_AI_WRITER_BASE_URL",
                "http://127.0.0.1:8112",
                "AI写入服务",
            )
            for spec in draft_specs:
                res = _signed_post_internal(
                    ai_base,
                    "/api/ai/action-drafts",
                    {
                        "actionKind": "netshop_exclusion_draft",
                        "title": spec["title"],
                        "summary": spec["summary"],
                        "payload": spec["payload"],
                        "sourceChannel": channel,
                    },
                    principal,
                )
                if isinstance(res.get("item"), dict):
                    minted.append(res["item"])
            return minted
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "netshop exclusions failed to mint action drafts via ai.writer: %s",
                exc,
            )
            if role in {"netshop_reader", "netshop_writer"}:
                return []

    if role == "development":
        try:
            from ai_assistant import action_drafts

            for spec in draft_specs:
                with transaction.atomic():
                    res = action_drafts.create_draft(
                        {
                            "actionKind": "netshop_exclusion_draft",
                            "title": spec["title"],
                            "summary": spec["summary"],
                            "payload": spec["payload"],
                            "sourceChannel": channel,
                        },
                        principal,
                    )
                if isinstance(res.get("item"), dict):
                    minted.append(res["item"])
        except Exception:
            return []
    return minted


def scan_exclusion_candidates(
    payload: Mapping[str, object] | None,
    principal: Principal,
) -> dict[str, object]:
    """Scan recent Jackyun brush-warehouse / special-flag orders and build 4-char confirmable drafts."""
    body = dict(payload or {})
    allowed_keys = {
        "startDate",
        "endDate",
        "lookbackDays",
        "platform",
        "shopName",
        "orders",
        "createActionDrafts",
        "sourceChannel",
    }
    if set(body) - allowed_keys:
        raise NetshopApiError("异常单扫描请求包含未知字段", code="invalid_request", status=400)

    today = timezone.localdate()
    lookback = int(body.get("lookbackDays") or 7)
    if isinstance(body.get("lookbackDays"), bool) or not 1 <= lookback <= 90:
        raise NetshopApiError("lookbackDays 必须是 1 到 90 的整数", code="invalid_request", status=400)
    end_date = _iso_date(body["endDate"], "endDate") if body.get("endDate") else today.isoformat()
    start_date = (
        _iso_date(body["startDate"], "startDate")
        if body.get("startDate")
        else (date.fromisoformat(end_date) - timedelta(days=lookback - 1)).isoformat()
    )
    if start_date > end_date:
        raise NetshopApiError("startDate 不能晚于 endDate", code="invalid_request", status=400)

    filter_platform = str(body.get("platform") or "").strip()
    if filter_platform and filter_platform not in SUPPORTED_PLATFORMS:
        raise NetshopApiError("platform 必须是 京东 或 天猫", code="invalid_request", status=400)
    filter_shop = str(body.get("shopName") or "").strip()
    create_drafts = bool(body.get("createActionDrafts", True))
    source_channel = str(body.get("sourceChannel") or "web").strip().lower()
    if source_channel not in {"web", "dingtalk"}:
        raise NetshopApiError("sourceChannel 必须是 web 或 dingtalk", code="invalid_request", status=400)

    if "orders" in body and body["orders"] is not None:
        raw_orders = body["orders"]
        if not isinstance(raw_orders, list):
            raise NetshopApiError("orders 必须是数组", code="invalid_request", status=400)
        detection = detect_exclusion_candidates(raw_orders)
        source_mode = "explicit_orders"
        scanned_line_count = len(raw_orders)
    else:
        role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
        sales_env_set = bool(
            os.getenv("TERUISI_DJANGO_SALES_READER_BASE_URL", "").strip()
            or os.getenv("TERUISI_DJANGO_SALES_BASE_URL", "").strip()
        )
        raw_lines: list[dict[str, object]]
        if role in {"netshop_reader", "netshop_writer"}:
            try:
                raw_lines = _fetch_flagged_sales_lines_via_http(
                    principal, start_date=start_date, end_date=end_date
                )
            except NetshopApiError:
                raise
            except (OSError, ValueError, urllib.error.URLError) as err:
                raise NetshopApiError(
                    f"调用销售读取服务扫描异常订单失败：{err}",
                    code="service_unavailable",
                    status=503,
                ) from err
            source_mode = "sales_reader_hmac_http"
        else:
            if sales_env_set:
                try:
                    raw_lines = _fetch_flagged_sales_lines_via_http(
                        principal, start_date=start_date, end_date=end_date
                    )
                    source_mode = "sales_reader_hmac_http"
                except (OSError, ValueError, urllib.error.URLError, NetshopApiError):
                    raw_lines = _fetch_flagged_sales_lines_orm_dev(
                        start_date=start_date, end_date=end_date
                    )
                    source_mode = "single_db_orm_fallback"
            else:
                try:
                    raw_lines = _fetch_flagged_sales_lines_via_http(
                        principal, start_date=start_date, end_date=end_date
                    )
                    source_mode = "sales_reader_hmac_http"
                except Exception:
                    raw_lines = _fetch_flagged_sales_lines_orm_dev(
                        start_date=start_date, end_date=end_date
                    )
                    source_mode = "single_db_orm_fallback"

        scanned_line_count = len(raw_lines)
        aggregated: dict[tuple[str, str, str, str, str], dict[str, object]] = {}
        for line in raw_lines:
            outlet = _canonical_netshop_outlet(
                str(line.get("platform") or ""),
                str(line.get("shop_name") or ""),
                str(line.get("channel") or ""),
            )
            if outlet is None:
                continue
            plat, shop = outlet
            if filter_platform and plat != filter_platform:
                continue
            if filter_shop and shop != filter_shop:
                continue
            bdate = str(line.get("business_date") or "")[:10]
            if not ISO_DATE_RE.fullmatch(bdate):
                continue
            amt = int(line.get("allocated_amount_cents") or 0)
            qty = int(line.get("quantity") or 0)
            if amt <= 0 and qty <= 0:
                continue
            resolved = _resolve_netshop_code_for_order_line(
                platform=plat,
                shop_name=shop,
                online_spec_code=str(line.get("online_spec_code") or ""),
                product_code=str(line.get("product_code") or ""),
            )
            if resolved is None:
                continue
            code_type, code = resolved
            biz_type = str(line.get("business_type") or "").strip()
            wh = str(line.get("warehouse") or "").strip()
            is_brush_wh = wh in BRUSH_WAREHOUSES or line.get("is_business_row") is False
            has_flag = biz_type in JACKYUN_SPECIAL_FLAGS
            if not is_brush_wh and not has_flag:
                continue
            agg_key = (plat, shop, bdate, code_type, code)
            bucket = aggregated.setdefault(
                agg_key,
                {
                    "platform": plat,
                    "shopName": shop,
                    "businessDate": bdate,
                    "codeType": code_type,
                    "code": code,
                    "salesDeductCents": 0,
                    "qtyDeduct": 0,
                    "warehouse": "",
                    "jackyunFlag": "",
                    "is_business_row": True,
                    "sourceOrderRefs": [],
                    "matchedTriggers": [],
                    "_reasons": [],
                },
            )
            bucket["salesDeductCents"] = int(bucket["salesDeductCents"]) + max(0, amt)
            bucket["qtyDeduct"] = int(bucket["qtyDeduct"]) + max(0, qty)
            if is_brush_wh:
                if wh in BRUSH_WAREHOUSES and not bucket["warehouse"]:
                    bucket["warehouse"] = wh
                if line.get("is_business_row") is False:
                    bucket["is_business_row"] = False
                if "brush_warehouse" not in bucket["matchedTriggers"]:  # type: ignore[operator]
                    bucket["matchedTriggers"].append("brush_warehouse")  # type: ignore[attr-defined]
                reason_lbl = wh or "brush_warehouse"
                if reason_lbl not in bucket["_reasons"]:  # type: ignore[operator]
                    bucket["_reasons"].append(reason_lbl)  # type: ignore[attr-defined]
            if has_flag:
                if not bucket["jackyunFlag"]:
                    bucket["jackyunFlag"] = biz_type
                if "jackyun_flag" not in bucket["matchedTriggers"]:  # type: ignore[operator]
                    bucket["matchedTriggers"].append("jackyun_flag")  # type: ignore[attr-defined]
                if biz_type not in bucket["_reasons"]:  # type: ignore[operator]
                    bucket["_reasons"].append(biz_type)  # type: ignore[attr-defined]
            order_ref = str(line.get("online_order_no") or line.get("order_no") or "").strip()
            if order_ref and order_ref not in bucket["sourceOrderRefs"]:  # type: ignore[operator]
                bucket["sourceOrderRefs"].append(order_ref)  # type: ignore[attr-defined]

        merged_orders: list[dict[str, object]] = []
        for bucket in aggregated.values():
            triggers = sorted(bucket["matchedTriggers"])  # type: ignore[arg-type]
            reasons = list(bucket.pop("_reasons"))  # type: ignore[arg-type]
            bucket["matchedTriggers"] = triggers
            reason_text = "、".join(reasons)
            trig_suffix = f" [triggers:{','.join(triggers)}]" if len(triggers) > 1 else ""
            bucket["note"] = f"自动扫描：{reason_text}{trig_suffix}"
            merged_orders.append(bucket)

        detection = detect_exclusion_candidates(merged_orders)

    # Filter out candidates already applied in NetshopExclusion
    fresh_candidates: list[dict[str, object]] = []
    skipped_already_applied = 0
    for cand in detection["candidates"]:  # type: ignore[attr-defined]
        if filter_platform and cand["platform"] != filter_platform:
            continue
        if filter_shop and cand["shop_name"] != filter_shop:
            continue
        existing = (
            NetshopExclusion.objects.filter(
                platform=cand["platform"],
                shop_name=cand["shop_name"],
                business_date=cand["business_date"],
                code_type=cand["code_type"],
                code=cand["code"],
                status="applied",
            )
            .first()
        )
        if existing is not None:
            cand_refs = set(cand.get("source_order_refs") or [])
            exist_refs = set(existing.source_order_refs or [])
            if (cand_refs and cand_refs.issubset(exist_refs)) or (
                not cand_refs
                and existing.sales_deduct_cents == cand["sales_deduct_cents"]
                and existing.qty_deduct == cand["qty_deduct"]
            ):
                skipped_already_applied += 1
                continue
        fresh_candidates.append(cand)

    by_scope: dict[tuple[str, str, str], list[dict[str, object]]] = defaultdict(list)
    for cand in fresh_candidates:
        by_scope[(str(cand["platform"]), str(cand["shop_name"]), str(cand["business_date"]))].append(cand)

    drafts: list[dict[str, object]] = []
    for _scope, items in sorted(by_scope.items()):
        first = items[0]
        total_sales_cents = sum(int(item["sales_deduct_cents"]) for item in items)
        total_ad_cents = sum(int(item["ad_spend_deduct_cents"]) for item in items)
        drafts.append(
            {
                "actionKind": "netshop_exclusion_draft",
                "title": f"异常剔除草稿 · {first['platform']} {first['shop_name']} {first['business_date']}（{len(items)}条）",
                "summary": (
                    f"触发来源：{first['trigger_source']}；扣减销售额 {total_sales_cents / 100:.2f} 元，"
                    f"扣减推广花费 {total_ad_cents / 100:.2f} 元。"
                ),
                "payload": {
                    "exclusions": items,
                    "triggerSource": first["trigger_source"],
                },
            }
        )
    action_drafts_minted = (
        _mint_action_drafts_for_exclusions(drafts, principal, source_channel=source_channel)
        if create_drafts
        else []
    )
    return {
        "ok": True,
        "sourceMode": source_mode,
        "window": {"startDate": start_date, "endDate": end_date},
        "scannedLineCount": scanned_line_count,
        "candidateCount": len(fresh_candidates),
        "skippedAovSpikes": detection["skippedAovSpikes"],
        "skippedAlreadyApplied": skipped_already_applied,
        "candidates": fresh_candidates,
        "draftCount": len(drafts),
        "drafts": drafts,
        "actionDrafts": action_drafts_minted,
        "confirmCodes": [d.get("confirmCode") for d in action_drafts_minted if d.get("confirmCode")],
    }
