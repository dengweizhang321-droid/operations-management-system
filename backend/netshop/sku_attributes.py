"""Read-only structured SKU/SPU raw attributes + exact ERP mapping reader.

Extracts structured product attributes (color, sales spec, model, brand,
category, status, observed prices, image/item URLs, and bounded extra attribute
keys) from the latest completed ``jd_product_master`` / ``tmall_product_master``
snapshots together with linked ``jd_yimei_sku`` / ``tmall_product_assets``
snapshots and exact-match ERP goods/combo metadata. Never fabricates an ERP
code or guesses a specification from a product title.
"""
from __future__ import annotations

import re
from typing import Any

from django.db import DatabaseError, transaction
from django.db.models import Q

from erp_reference.revisions import revision_value as erp_revision_value

from .errors import NetshopApiError
from .jd_sku_erp_lookup import (
    NOTES as ERP_NOTES,
    _combo_result,
    _goods_result,
    _merchant_code,
)
from .models import NetshopImportBatch, NetshopRow
from .query import _image_assets, _latest_asset_batches, _latest_batches, revision_value

SCHEMA_VERSION = "netshop-sku-attributes-v1"
SUPPORTED_PLATFORMS = ("京东", "天猫")
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_SKU_IDS = 30
MAX_SPU_IDS = 10
MAX_LIMIT = 30
MAX_EXTRA_ATTRIBUTES = 24
MAX_VALUE_CHARS = 240

COLOR_KEYS = ("颜色名称", "颜色", "颜色分类", "商品颜色", "color", "colorName")
SPEC_KEYS = ("销售属性", "规格", "尺码", "规格型号", "SKU规格", "型号规格", "属性", "sku属性", "spec", "size")
MODEL_KEYS = ("型号", "商品型号", "货号", "款号", "model")
BRAND_KEYS = ("品牌", "品牌名称", "brand")
CATEGORY_KEYS = ("三级类目", "末级类目", "类目名称", "二级类目", "一级类目", "商品类目", "category")
STATUS_KEYS = ("商品状态", "上下架状态", "在售状态", "状态", "status")
IMAGE_KEYS = ("商品主图", "主图链接", "图片链接", "主图", "sku图片", "imageUrl", "image_url", "imgUrl")
ITEM_URL_KEYS = ("商品链接", "SKU链接", "链接", "商品URL", "url", "itemUrl", "item_url")
PRICE_HINT_RE = re.compile(r"(价|价格|到手价|京东价|售价|促销价|活动价|标价|吊牌价|price)", re.I)
INTERNAL_OR_SENSITIVE_RE = re.compile(
    r"(token|secret|password|cookie|key|hash|sha256|batch|internal|html|desc|详情页|描述)",
    re.I,
)


def _clean_scalar(value: object, max_chars: int = MAX_VALUE_CHARS) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return text[:max_chars]
    return None


def _pick_first(raw_dicts: list[dict[str, Any]], keys: tuple[str, ...]) -> str | None:
    for raw in raw_dicts:
        for key in keys:
            if key in raw:
                val = _clean_scalar(raw.get(key))
                if val is not None:
                    return val
    return None


def _extract_attributes(master_row: NetshopRow, asset_row: NetshopRow | None) -> dict[str, Any]:
    raw_dicts: list[dict[str, Any]] = []
    if isinstance(asset_row.raw_json, dict) if asset_row is not None else False:
        raw_dicts.append(asset_row.raw_json)
    if isinstance(master_row.raw_json, dict):
        raw_dicts.append(master_row.raw_json)

    color_name = _pick_first(raw_dicts, COLOR_KEYS)
    sales_spec = _pick_first(raw_dicts, SPEC_KEYS)
    model = _pick_first(raw_dicts, MODEL_KEYS)
    brand = _pick_first(raw_dicts, BRAND_KEYS)
    category = _clean_scalar(master_row.category) or _pick_first(raw_dicts, CATEGORY_KEYS)
    status = _clean_scalar(master_row.product_status) or _pick_first(raw_dicts, STATUS_KEYS)
    image_url = (
        (_clean_scalar(asset_row.image_url, 500) if asset_row is not None else None)
        or _clean_scalar(master_row.image_url, 500)
        or _pick_first(raw_dicts, IMAGE_KEYS)
    )
    item_url = _pick_first(raw_dicts, ITEM_URL_KEYS)

    consumed = set(COLOR_KEYS + SPEC_KEYS + MODEL_KEYS + BRAND_KEYS + CATEGORY_KEYS + STATUS_KEYS + IMAGE_KEYS + ITEM_URL_KEYS)
    observed_prices: dict[str, str] = {}
    extra_attributes: dict[str, str] = {}
    for raw in raw_dicts:
        for k, v in raw.items():
            if not isinstance(k, str):
                continue
            key = k.strip()
            if not key or key in consumed or INTERNAL_OR_SENSITIVE_RE.search(key):
                continue
            cleaned = _clean_scalar(v)
            if cleaned is None:
                continue
            if PRICE_HINT_RE.search(key):
                observed_prices.setdefault(key, cleaned)
            elif len(extra_attributes) < MAX_EXTRA_ATTRIBUTES:
                extra_attributes.setdefault(key, cleaned)

    return {
        "colorName": color_name,
        "salesSpec": sales_spec,
        "model": model,
        "brand": brand,
        "category": category,
        "productStatus": status,
        "imageUrl": image_url,
        "itemUrl": item_url,
        "observedPrices": observed_prices,
        "extraAttributes": extra_attributes,
        "hasAssetRow": asset_row is not None,
    }


def _validate_id_list(values: list[str], field: str, maximum: int) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise NetshopApiError(f"{field} 参数必须是字符串")
        text = raw.strip()
        if not text or not ID_PATTERN.fullmatch(text):
            raise NetshopApiError(f"{field} 包含无效标识：{text[:32]}")
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    if len(cleaned) > maximum:
        raise NetshopApiError(f"{field} 最多 {maximum} 个")
    return cleaned


def validate_sku_attributes_query(
    *,
    sku_ids: list[str],
    spu_ids: list[str],
    q: str | None,
    platform: str | None,
    shop_name: str | None,
    limit: str | int | None,
) -> dict[str, Any]:
    norm_skus = _validate_id_list(sku_ids, "skuIds", MAX_SKU_IDS)
    norm_spus = _validate_id_list(spu_ids, "spuIds", MAX_SPU_IDS)
    norm_q = (q or "").strip()
    if len(norm_q) > 100:
        raise NetshopApiError("q 搜索关键词不能超过 100 字")
    if not norm_skus and not norm_spus and not norm_q:
        raise NetshopApiError("请至少提供 skuIds、spuIds 或 q 中的一项")

    norm_platform: str | None = None
    if platform is not None and str(platform).strip():
        candidate = str(platform).strip()
        if candidate not in SUPPORTED_PLATFORMS:
            raise NetshopApiError("platform 只能是 京东 或 天猫")
        norm_platform = candidate

    norm_shop: str | None = None
    if shop_name is not None and str(shop_name).strip():
        candidate = str(shop_name).strip()
        if len(candidate) > 100:
            raise NetshopApiError("shopName 不能超过 100 字")
        norm_shop = candidate

    parsed_limit = 20
    if limit is not None and str(limit).strip() != "":
        try:
            parsed_limit = int(str(limit).strip())
        except ValueError as exc:
            raise NetshopApiError("limit 必须是整数") from exc
        if not 1 <= parsed_limit <= MAX_LIMIT:
            raise NetshopApiError(f"limit 必须在 1 到 {MAX_LIMIT} 之间")

    return {
        "skuIds": norm_skus,
        "spuIds": norm_spus,
        "q": norm_q or None,
        "platform": norm_platform,
        "shopName": norm_shop,
        "limit": parsed_limit,
    }


def _select_batches(
    platforms: list[str], shop_name: str | None
) -> list[NetshopImportBatch]:
    allowed = set(platforms)
    batches = [
        item
        for item in _latest_batches(["jd_product_master", "tmall_product_master"])
        if item.platform in allowed
    ]
    if shop_name is not None:
        batches = [item for item in batches if item.shop_name == shop_name]
    return batches


def _safe_erp_revision() -> int | None:
    try:
        with transaction.atomic():
            return erp_revision_value()
    except DatabaseError:
        return None


def _resolve_erp(master_row: NetshopRow, asset_row: NetshopRow | None) -> dict[str, Any]:
    merchant_code = _merchant_code(master_row.raw_json)
    if merchant_code is None and asset_row is not None:
        merchant_code = _merchant_code(asset_row.raw_json)
    if merchant_code is None:
        return {"status": "no_merchant_code", "merchantCode": None, "note": ERP_NOTES["no_merchant_code"]}
    try:
        with transaction.atomic():
            goods = _goods_result(merchant_code)
            if goods is not None:
                payload, _ = goods
                return {**payload, "note": ERP_NOTES["goods"]}
            combo = _combo_result(merchant_code)
            if combo is not None:
                return {**combo, "note": ERP_NOTES["combo"]}
    except DatabaseError:
        return {
            "status": "erp_domain_isolated",
            "merchantCode": merchant_code,
            "note": "网店只读库与ERP主数据域物理隔离；已返回准确商家编码，如需ERP成本/BOM请配合产品或ERP工具查询。",
        }
    return {"status": "not_found_in_erp", "merchantCode": merchant_code, "note": ERP_NOTES["not_found_in_erp"]}


def _read_once(spec: dict[str, Any], allowed_platforms: list[str]) -> dict[str, Any]:
    target_platforms = [spec["platform"]] if spec["platform"] else list(allowed_platforms)
    batches = _select_batches(target_platforms, spec["shopName"])
    searched_shops = [
        {"platform": item.platform, "shopName": item.shop_name, "snapshotDate": item.snapshot_date}
        for item in sorted(batches, key=lambda b: (b.platform, b.shop_name))
    ]
    if not batches:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "sourceRevision": revision_value(),
            "erpSourceRevision": _safe_erp_revision(),
            "status": "no_master_snapshot",
            "searchedShops": [],
            "items": [],
            "returned": 0,
            "truncated": False,
            "note": "未找到已完成的商品主数据快照，禁止推测商品属性或ERP映射。",
        }

    batch_ids = [item.id for item in batches]
    qs = NetshopRow.objects.filter(
        source__in=["jd_product_master", "tmall_product_master"],
        dataset="product_master",
        last_import_batch_id__in=batch_ids,
    )
    filters = Q()
    if spec["skuIds"]:
        filters |= Q(sku_id__in=spec["skuIds"])
    if spec["spuIds"]:
        filters |= Q(spu_id__in=spec["spuIds"])
    if spec["q"]:
        kw = spec["q"]
        filters |= (
            Q(sku_id__icontains=kw)
            | Q(spu_id__icontains=kw)
            | Q(product_code__icontains=kw)
            | Q(product_name__icontains=kw)
        )
    limit: int = spec["limit"]
    rows = list(qs.filter(filters).order_by("platform", "shop_name", "spu_id", "sku_id", "id")[: limit + 1])
    truncated = len(rows) > limit
    rows = rows[:limit]

    scopes = sorted({(row.platform, row.shop_name) for row in rows})
    asset_batches = _latest_asset_batches(scopes)
    asset_map = _image_assets(rows, asset_batches)

    items: list[dict[str, Any]] = []
    for row in rows:
        asset_row: NetshopRow | None = None
        if row.platform == "天猫" and row.spu_id:
            asset_row = asset_map.get((row.platform, row.shop_name, row.spu_id))
        elif row.platform == "京东":
            if row.sku_id:
                asset_row = asset_map.get((row.platform, row.shop_name, f"sku:{row.sku_id}"))
            if asset_row is None and row.product_code:
                asset_row = asset_map.get((row.platform, row.shop_name, f"code:{row.product_code}"))

        items.append({
            "platform": row.platform,
            "shopName": row.shop_name,
            "snapshotDate": row.snapshot_date,
            "skuId": row.sku_id,
            "spuId": row.spu_id,
            "productCode": row.product_code,
            "productName": row.product_name,
            "attributes": _extract_attributes(row, asset_row),
            "erpMapping": _resolve_erp(row, asset_row),
        })

    return {
        "schemaVersion": SCHEMA_VERSION,
        "sourceRevision": revision_value(),
        "erpSourceRevision": _safe_erp_revision(),
        "status": "complete",
        "searchedShops": searched_shops,
        "items": items,
        "returned": len(items),
        "truncated": truncated,
        "note": "以上属性提取自商品主数据及关联亿美/资产表最新快照原始列；ERP映射仅做精确商家编码匹配，未命中或缺失禁止推测。",
    }


def read_sku_attributes(spec: dict[str, Any], allowed_platforms: list[str]) -> dict[str, Any]:
    for _attempt in range(2):
        before = (revision_value(), _safe_erp_revision())
        payload = _read_once(spec, allowed_platforms)
        after = (revision_value(), _safe_erp_revision())
        if before == after:
            return payload
    raise NetshopApiError(
        "网店或ERP数据版本持续变化，请稍后重试", code="service_unavailable", status=503
    )
