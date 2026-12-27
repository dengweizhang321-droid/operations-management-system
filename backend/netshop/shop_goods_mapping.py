"""Authoritative read-only index for Jackyun online shop goods mapping snapshots.

Reads only the latest completed ``jackyun_shop_goods`` / ``shop_goods_mapping``
batch published into ``netshop_rows`` and verifies exact row-count integrity.
When no verified snapshot has been imported yet, callers receive ``None`` and
remain fail-closed (``unverified_source``) without guessing mappings.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from .models import NetshopImportBatch, NetshopRow


SOURCE = "jackyun_shop_goods"
DATASET = "shop_goods_mapping"


def mapping_visibility_for_principal(principal: object | None) -> tuple[bool, bool]:
    """Return ``(hide_cost, hide_inventory)`` for ERP shop-goods mapping rows.

    - Cost price is hidden whenever ``principal.can_view_cost`` is false.
    - Shared company-wide ERP ``availableInventory`` is hidden for all store-bound accounts.
    """
    if principal is None:
        return False, False
    hide_cost = not bool(getattr(principal, "can_view_cost", True))
    scope = getattr(principal, "scope", None)
    hide_inventory = bool(getattr(principal, "store_keys", ())) or (
        isinstance(scope, dict) and bool(scope.get("stores"))
    )
    return hide_cost, hide_inventory


def _normalize_platform(raw_platform: str) -> str:
    text = (raw_platform or "").strip()
    if "京东" in text or text.upper() == "JD":
        return "京东"
    if "天猫" in text or "淘宝" in text or text.upper() in {"TMALL", "TB"}:
        return "天猫"
    return text


def _normalize_shop(name: str) -> str:
    text = (name or "").strip()
    for prefix in ("京东-", "天猫-", "淘宝-", "JD-", "TM-"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
    return text


@dataclass(frozen=True)
class ShopGoodsMappingHit:
    erp_product_code: str
    erp_product_name: str
    erp_spec_name: str
    cost_price_cents: int | None
    available_inventory: int | None
    snapshot_date: str
    batch_id: str
    source_shop_name: str


class ShopGoodsIndex:
    def __init__(self, batch: NetshopImportBatch, rows: list[dict[str, object]]) -> None:
        self.batch = batch
        self.snapshot_date = batch.snapshot_date or ""
        self.batch_id = batch.id
        self._by_shop_sku: dict[tuple[str, str, str], list[ShopGoodsMappingHit]] = defaultdict(list)
        self._by_plat_sku: dict[tuple[str, str], list[ShopGoodsMappingHit]] = defaultdict(list)
        self._by_shop_spu: dict[tuple[str, str, str], list[ShopGoodsMappingHit]] = defaultdict(list)
        self._by_plat_spu: dict[tuple[str, str], list[ShopGoodsMappingHit]] = defaultdict(list)
        self._by_shop_outer: dict[tuple[str, str, str], list[ShopGoodsMappingHit]] = defaultdict(list)

        for row in rows:
            code = str(row.get("product_code") or "").strip()
            if not code:
                continue
            raw = row.get("raw_json") if isinstance(row.get("raw_json"), dict) else {}
            platform = _normalize_platform(
                str(row.get("warehouse_type") or raw.get("平台") or raw.get("platType") or "")
            )
            source_shop = str(
                raw.get("网店名称") or raw.get("店铺名称") or raw.get("shopName") or ""
            ).strip()
            norm_shop = _normalize_shop(source_shop)
            sku_id = str(row.get("sku_id") or "").strip()
            spu_id = str(row.get("spu_id") or "").strip()
            outer_code = str(
                raw.get("网店规格编码") or raw.get("网店商家编码") or raw.get("outerSkuId") or ""
            ).strip()
            price_val = row.get("price_cents")
            inv_val = row.get("inventory_quantity")
            hit = ShopGoodsMappingHit(
                erp_product_code=code,
                erp_product_name=str(row.get("product_name") or "").strip(),
                erp_spec_name=str(
                    row.get("sale_attribute") or raw.get("规格") or raw.get("specName") or ""
                ).strip(),
                cost_price_cents=int(price_val) if isinstance(price_val, int) else None,
                available_inventory=int(inv_val) if isinstance(inv_val, int) and inv_val >= 0 else None,
                snapshot_date=self.snapshot_date,
                batch_id=self.batch_id,
                source_shop_name=source_shop,
            )
            if platform and sku_id:
                if norm_shop:
                    self._by_shop_sku[(platform, norm_shop, sku_id)].append(hit)
                self._by_plat_sku[(platform, sku_id)].append(hit)
            if platform and spu_id:
                if norm_shop:
                    self._by_shop_spu[(platform, norm_shop, spu_id)].append(hit)
                self._by_plat_spu[(platform, spu_id)].append(hit)
            if platform and norm_shop and outer_code:
                self._by_shop_outer[(platform, norm_shop, outer_code)].append(hit)

    @staticmethod
    def _collapse(hits: list[ShopGoodsMappingHit]) -> tuple[str, ShopGoodsMappingHit | None]:
        if not hits:
            return "unmapped", None
        unique_codes = {h.erp_product_code for h in hits}
        if len(unique_codes) == 1:
            return "verified", hits[0]
        return "ambiguous", None

    def resolve(
        self,
        *,
        platform: str,
        shop_name: str,
        sku_id: str = "",
        spu_id: str = "",
        merchant_code: str = "",
        hide_cost: bool = False,
        hide_inventory: bool = False,
    ) -> dict[str, object]:
        norm_plat = _normalize_platform(platform)
        norm_shop = _normalize_shop(shop_name)
        sku = (sku_id or "").strip()
        spu = (spu_id or "").strip()
        outer = (merchant_code or "").strip()

        candidates: list[list[ShopGoodsMappingHit]] = []
        if sku:
            if norm_shop:
                candidates.append(self._by_shop_sku.get((norm_plat, norm_shop, sku), []))
            candidates.append(self._by_plat_sku.get((norm_plat, sku), []))
        if spu:
            if norm_shop:
                candidates.append(self._by_shop_spu.get((norm_plat, norm_shop, spu), []))
            candidates.append(self._by_plat_spu.get((norm_plat, spu), []))
        if outer and norm_shop:
            candidates.append(self._by_shop_outer.get((norm_plat, norm_shop, outer), []))

        for bucket in candidates:
            if not bucket:
                continue
            status, hit = self._collapse(bucket)
            if status == "verified" and hit is not None:
                return {
                    "status": "verified",
                    "erpProductCode": hit.erp_product_code,
                    "erpProductName": hit.erp_product_name or None,
                    "erpSpecName": hit.erp_spec_name or None,
                    "costPriceCents": None if hide_cost else hit.cost_price_cents,
                    "availableInventory": None if hide_inventory else hit.available_inventory,
                    "snapshotDate": hit.snapshot_date or None,
                    "batchId": hit.batch_id,
                    "method": SOURCE,
                }
            if status == "ambiguous":
                return {
                    "status": "ambiguous",
                    "erpProductCode": None,
                    "erpProductName": None,
                    "erpSpecName": None,
                    "costPriceCents": None,
                    "availableInventory": None,
                    "snapshotDate": self.snapshot_date or None,
                    "batchId": self.batch_id,
                    "method": SOURCE,
                }

        return {
            "status": "unmapped",
            "erpProductCode": None,
            "erpProductName": None,
            "erpSpecName": None,
            "costPriceCents": None,
            "availableInventory": None,
            "snapshotDate": self.snapshot_date or None,
            "batchId": self.batch_id,
            "method": SOURCE,
        }


def latest_shop_goods_batch() -> NetshopImportBatch | None:
    batch = (
        NetshopImportBatch.objects.filter(
            source=SOURCE,
            dataset=DATASET,
            status="completed",
            row_count__gt=0,
        )
        .order_by("-snapshot_date", "-completed_at", "-created_at", "-id")
        .first()
    )
    if batch is None:
        return None
    actual = NetshopRow.objects.filter(
        source=SOURCE,
        dataset=DATASET,
        last_import_batch_id=batch.id,
    ).count()
    if actual != batch.row_count:
        return None
    return batch


def load_shop_goods_index() -> ShopGoodsIndex | None:
    batch = latest_shop_goods_batch()
    if batch is None:
        return None
    rows = list(
        NetshopRow.objects.filter(
            source=SOURCE,
            dataset=DATASET,
            last_import_batch_id=batch.id,
        ).values(
            "warehouse_type",
            "sku_id",
            "spu_id",
            "product_code",
            "product_name",
            "sale_attribute",
            "price_cents",
            "inventory_quantity",
            "raw_json",
        )
    )
    return ShopGoodsIndex(batch, rows)
