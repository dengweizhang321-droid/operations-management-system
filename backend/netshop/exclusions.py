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

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from .errors import NetshopApiError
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
    """
    candidates: list[dict[str, object]] = []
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
        trigger_source = "jackyun_flag" if has_jackyun else "brush_warehouse"
        candidate_input = {
            **dict(order),
            "triggerSource": trigger_source,
        }
        candidates.append(normalize_exclusion_item(candidate_input, auto_mode=True))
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

    # Delete obsolete synthetic EXCL| batches for this scope/date (never touch original batches!).
    keep_batch_ids = set(batch_id_map.values())
    NetshopImportBatch.objects.filter(
        platform=platform,
        shop_name=shop_name,
        id__startswith=batch_prefix,
    ).exclude(id__in=keep_batch_ids).delete()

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
                    product_code=ref["product_code"] or EXCL_LABEL,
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
    shop_name: str | None = None,
    business_date: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, object]:
    qs = NetshopExclusion.objects.all().order_by("-business_date", "-id")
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
