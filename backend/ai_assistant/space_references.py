"""Phase 4-C: Read-only reference image resolver for AI Space 2.0 (own SKU white-bg & market competitor images)."""
from __future__ import annotations

import json
from typing import Any

from django.db.models import Q

from market.models import MarketImageCache
from netshop.models import NetshopRow

from .policy import choice, current_principal, fields, integer, text

OWN_IMAGE_DATASETS = ("jd_product_master", "tmall_product_master", "tmall_product_assets", "product_master")
IMAGE_KEYS = ("imageUrl", "mainImageUrl", "skuImage", "picUrl", "主图", "图片链接", "SKU图片", "白底图")
TITLE_KEYS = ("productName", "title", "skuName", "商品名称", "商品标题", "SKU名称")
SKU_KEYS = ("skuId", "sku", "SKU", "商品ID", "spuId", "货号")
BRAND_KEYS = ("brand", "品牌")


def _extract_first(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _list_own_sku_images(query: str, limit: int) -> list[dict[str, Any]]:
    qs = NetshopRow.objects.filter(dataset__in=OWN_IMAGE_DATASETS).order_by("-id")
    if query:
        qs = qs.filter(
            Q(sku_id__icontains=query)
            | Q(spu_id__icontains=query)
            | Q(product_code__icontains=query)
            | Q(product_name__icontains=query)
        )
    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for row in qs[: max(limit * 5, 60)]:
        data = row.raw_json if isinstance(row.raw_json, dict) else {}
        if not data:
            continue
        img_url = _extract_first(data, IMAGE_KEYS)
        if not img_url or not img_url.startswith(("http://", "https://", "/")):
            continue
        if img_url in seen_urls:
            continue
        seen_urls.add(img_url)
        items.append({
            "id": f"own-{row.id}",
            "source": "own_sku",
            "dataset": row.dataset,
            "sku": row.sku_id or row.product_code or _extract_first(data, SKU_KEYS),
            "productName": row.product_name or _extract_first(data, TITLE_KEYS) or row.sku_id or "自家商品",
            "brand": _extract_first(data, BRAND_KEYS),
            "imageUrl": img_url,
        })
        if len(items) >= limit:
            break
    return items


def _list_market_competitor_images(query: str, limit: int) -> list[dict[str, Any]]:
    qs = MarketImageCache.objects.filter(status="ready").order_by("-updated_at")
    if query:
        qs = qs.filter(
            Q(source_url__icontains=query)
            | Q(object_key__icontains=query)
            | Q(image_source__icontains=query)
        )
    items: list[dict[str, Any]] = []
    for row in qs[:limit]:
        items.append({
            "id": f"mkt-{row.content_sha256[:16] or abs(hash(row.source_url))}",
            "source": "market_competitor",
            "imageSource": row.image_source or "market_cache",
            "mimeType": row.mime_type or "image/jpeg",
            "objectKey": row.object_key,
            "imageUrl": row.source_url,
            "productName": f"市场竞品参考图（{row.image_source or '榜单'}）",
        })
    return items


def list_reference_images(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False)
    fields(params, {"kind", "q", "limit"})
    kind = choice(params.get("kind") or "all", ["all", "own_sku", "market_competitor"], "kind")
    query = text(params.get("q", ""), "q", 120, empty=True)
    limit = integer(params.get("limit") or 12, "limit", 1, 30)
    items: list[dict[str, Any]] = []
    if kind in {"all", "own_sku"}:
        items.extend(_list_own_sku_images(query, limit))
    if kind in {"all", "market_competitor"}:
        items.extend(_list_market_competitor_images(query, limit))
    return {"items": items[:limit], "kind": kind, "query": query}
