"""Read-only JD SKU -> ERP goods/combo lookup, exact merchant-code match only.

Scope: this module never guesses or infers an ERP code. It reads the current
JD product-master snapshot's "SKU商家编码" field (trimmed) for the requested
SKU id(s) and matches it, by exact string equality, against ERP goods
(``ErpProductMaster.product_code``) first and then ERP combo parents
(``ErpComboItem.parent_code``). No fuzzy matching, no catalog_code fallback
(that source mixes three origins and is not proof of an ERP mapping; see
``catalog_filters.CATALOG_FIELD_ALIASES["catalogCode"]``), no historical rows.
"""
from __future__ import annotations

import re

from erp_reference.models import ErpComboItem, ErpProductMaster, ErpReferenceImportBatch
from erp_reference.revisions import revision_value as erp_revision_value

from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopRow
from .query import _latest_batches, revision_value


SKU_ID_PATTERN = re.compile(r"[0-9]{1,20}")
NOTES = {
    "goods": "已在ERP精确匹配到货品，本条结果为ERP权威数据，不得改写编号。",
    "combo": "这是组合装；请把本条结果中的全部子件列出给用户，不要只报组合代码。",
    "not_found_in_erp": "商家编码在ERP货品和组合装中均未精确匹配，禁止推测或编造ERP编号。",
    "no_merchant_code": "京东商品主数据未填写SKU商家编码，无法判断ERP对应关系，禁止推测。",
    "sku_not_in_master": "该SKU不在当前京东商品主数据最新快照中，禁止推测ERP对应关系。",
}


MAX_SKU_IDS = 20
SCHEMA_VERSION = "netshop-jd-sku-erp-lookup-v1"
PLATFORM = "京东"
MERCHANT_CODE_FIELD = "SKU商家编码"


def validate_lookup_query(sku_ids: list[str], shop_name: str | None) -> dict[str, object]:
    if not isinstance(sku_ids, list) or not sku_ids:
        raise NetshopApiError("skuIds 不能为空")
    if len(sku_ids) > MAX_SKU_IDS:
        raise NetshopApiError(f"skuIds 最多 {MAX_SKU_IDS} 个")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in sku_ids:
        if not isinstance(value, str) or not SKU_ID_PATTERN.fullmatch(value):
            raise NetshopApiError("skuIds 只能是 1-20 位数字字符串")
        if value in seen:
            raise NetshopApiError("skuIds 不能重复")
        seen.add(value)
        normalized.append(value)
    normalized_shop = None
    if shop_name is not None:
        normalized_shop = shop_name.strip()
        if not normalized_shop or len(normalized_shop) > 100:
            raise NetshopApiError("shopName 无效")
    return {"skuIds": normalized, "shopName": normalized_shop}


def _latest_master_batches(shop_name: str | None) -> list[NetshopImportBatch]:
    # Reuse the exact same "latest batch per shop" ordering/dedup as the
    # product catalog (query.product_catalog uses the same helper), so this
    # tool never disagrees with the catalog about which snapshot is current.
    batches = [item for item in _latest_batches(["jd_product_master"]) if item.platform == PLATFORM]
    if shop_name is not None:
        batches = [item for item in batches if item.shop_name == shop_name]
    return batches


def _merchant_code(raw_json: object) -> str | None:
    if not isinstance(raw_json, dict):
        return None
    value = raw_json.get(MERCHANT_CODE_FIELD)
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _erp_batch_payload(batch_id: str) -> dict[str, object] | None:
    batch = (
        ErpReferenceImportBatch.objects.only("id", "completed_at", "created_at")
        .filter(id=batch_id)
        .first()
    )
    if batch is None:
        return None
    return {
        "batchId": batch.id,
        "completedAt": batch.completed_at.isoformat() if batch.completed_at else None,
        "createdAt": batch.created_at.isoformat() if batch.created_at else None,
    }


def _goods_result(product_code: str) -> tuple[dict[str, object], ErpProductMaster] | None:
    goods = (
        ErpProductMaster.objects.only(
            "product_code", "product_name", "specification", "barcode", "last_import_batch_id"
        )
        .filter(product_code=product_code)
        .first()
    )
    if goods is None:
        return None
    return {
        "status": "goods",
        "merchantCode": product_code,
        "erpProductCode": goods.product_code,
        "erpProductName": goods.product_name,
        "specification": goods.specification,
        "barcode": goods.barcode,
        "erpSource": _erp_batch_payload(goods.last_import_batch_id),
    }, goods


def _combo_result(parent_code: str) -> dict[str, object] | None:
    children = list(
        ErpComboItem.objects.only(
            "id",
            "parent_code",
            "parent_name",
            "child_code",
            "child_name",
            "child_quantity_milli",
            "last_import_batch_id",
        )
        .filter(parent_code=parent_code)
        .order_by("child_code")
    )
    if not children:
        return None
    return {
        "status": "combo",
        "merchantCode": parent_code,
        "erpComboCode": parent_code,
        "erpComboName": children[0].parent_name or parent_code,
        "children": [
            {
                "erpProductCode": child.child_code,
                "erpProductName": child.child_name,
                "quantity": child.child_quantity_milli / 1000,
            }
            for child in children
        ],
        "erpSource": _erp_batch_payload(children[0].last_import_batch_id),
    }


def _combined_revision() -> tuple[str, str]:
    return revision_value(), erp_revision_value()


def read_jd_sku_erp_lookup(spec: dict[str, object]) -> dict[str, object]:
    for _attempt in range(2):
        before = _combined_revision()
        payload = _read_once(spec)
        after = _combined_revision()
        if before == after:
            return payload
    raise NetshopApiError(
        "网店或ERP数据版本持续变化，请稍后重试", code="service_unavailable", status=503,
    )


def _read_once(spec: dict[str, object]) -> dict[str, object]:
    sku_ids: list[str] = spec["skuIds"]
    shop_name: str | None = spec["shopName"]
    batches = _latest_master_batches(shop_name)
    searched_shops = [
        {"shopName": item.shop_name, "snapshotDate": item.snapshot_date}
        for item in sorted(batches, key=lambda item: item.shop_name)
    ]
    if not batches:
        return {
            "schemaVersion": SCHEMA_VERSION, "sourceRevision": revision_value(),
            "erpSourceRevision": erp_revision_value(), "status": "no_master_snapshot",
            "searchedShops": [], "results": [],
            "note": "没有找到任何已完成的京东商品主数据快照"
                    + (f"（店铺：{shop_name}）" if shop_name is not None else "") + "，无法判断任何SKU的ERP对应关系，禁止推测。",
        }
    batch_ids = [item.id for item in batches]
    batch_by_shop = {item.shop_name: item for item in batches}
    # The catalog's own identity: product_catalog (query.py) requires every
    # selected batch's declared row_count to exactly match the facts actually
    # published under it before trusting the snapshot as current.
    authoritative_total = sum(item.row_count for item in batches)
    actual_total = NetshopRow.objects.filter(
        source="jd_product_master", dataset="product_master", platform=PLATFORM,
        last_import_batch_id__in=batch_ids,
    ).count()
    if actual_total != authoritative_total:
        raise NetshopApiError(
            "商品主数据快照不完整，请稍后重试", code="service_unavailable", status=503,
        )
    rows = list(
        NetshopRow.objects.filter(
            source="jd_product_master", dataset="product_master", platform=PLATFORM,
            last_import_batch_id__in=batch_ids, sku_id__in=sku_ids,
        ).values("sku_id", "shop_name", "snapshot_date", "raw_json", "last_import_batch_id")
    )
    rows_by_sku: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        rows_by_sku.setdefault(row["sku_id"], []).append(row)

    from .shop_goods_mapping import load_shop_goods_index
    shop_goods_index = load_shop_goods_index()

    results = []
    for sku_id in sku_ids:
        matches = rows_by_sku.get(sku_id, [])
        if not matches:
            results.append({
                "skuId": sku_id, "shopName": shop_name, "status": "sku_not_in_master",
                "platform": PLATFORM, "masterSnapshot": None, "note": NOTES["sku_not_in_master"],
            })
            continue
        for row in sorted(matches, key=lambda item: item["shop_name"]):
            owner = batch_by_shop.get(row["shop_name"])
            # rows is filtered to the selected batches (one per shop), so a
            # row's shop should always own exactly this row's batch. Check it
            # explicitly: assert is skipped under python -O.
            if owner is None or owner.id != row["last_import_batch_id"]:
                raise NetshopApiError(
                    "商品主数据快照店铺归属不一致，请稍后重试", code="service_unavailable", status=503,
                )
            master_snapshot = {
                "platform": PLATFORM, "shopName": row["shop_name"],
                "snapshotDate": row["snapshot_date"],
                "importBatchId": row["last_import_batch_id"],
            }
            merchant_code = _merchant_code(row["raw_json"])
            resolved_erp_code = None
            if shop_goods_index is not None:
                mapped = shop_goods_index.resolve(
                    platform=PLATFORM,
                    shop_name=row["shop_name"],
                    sku_id=sku_id,
                    merchant_code=merchant_code or "",
                )
                if mapped["status"] == "verified" and mapped["erpProductCode"]:
                    resolved_erp_code = str(mapped["erpProductCode"])
            lookup_code = resolved_erp_code or merchant_code
            base = {"skuId": sku_id, "shopName": row["shop_name"], "platform": PLATFORM,
                    "masterSnapshot": master_snapshot}
            if lookup_code is None:
                results.append({**base, "status": "no_merchant_code", "note": NOTES["no_merchant_code"]})
                continue
            goods = _goods_result(lookup_code)
            if goods is not None:
                payload, _ = goods
                results.append({**base, **payload, "note": NOTES["goods"]})
                continue
            combo = _combo_result(lookup_code)
            if combo is not None:
                results.append({**base, **combo, "note": NOTES["combo"]})
                continue
            results.append({**base, "status": "not_found_in_erp", "merchantCode": lookup_code,
                             "note": NOTES["not_found_in_erp"]})
    return {"schemaVersion": SCHEMA_VERSION, "sourceRevision": revision_value(),
            "erpSourceRevision": erp_revision_value(), "status": "complete",
            "searchedShops": searched_shops, "results": results}
