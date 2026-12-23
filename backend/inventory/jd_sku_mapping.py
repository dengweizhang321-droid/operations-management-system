"""The only place in the inventory app that reads netshop tables.

The inventory reader role holds column-level SELECT (see jd_sku_mapping_permissions),
so no query here may name a column outside that list, default ordering included.
"""
from collections import defaultdict

from netshop.models import NetshopImportBatch, NetshopRow

SOURCE = "jackyun_shop_goods"
DATASET = "shop_goods_mapping"
JD_PLATFORM = "京东"
SKU_CHUNK_SIZE = 500


def jd_sku_erp_codes(skus):
    """Return (snapshot_date, {jd_sku: erp_code}) from the latest complete Jackyun snapshot.

    Same rules as netshop.shop_goods_mapping: exact ids only, a SKU match wins over an
    SPU match (Jackyun keeps 自营 SKUs in the shop goods id), and a SKU that points to
    more than one ERP code is left out. snapshot_date is None when no complete snapshot exists.
    """
    batch = (NetshopImportBatch.objects.filter(source=SOURCE, dataset=DATASET, status="completed", row_count__gt=0)
             .order_by("-snapshot_date", "-completed_at", "-created_at", "-id")
             .values("id", "row_count", "snapshot_date").first())
    if batch is None:
        return None, {}
    rows = NetshopRow.objects.filter(source=SOURCE, dataset=DATASET, last_import_batch_id=batch["id"]).order_by()
    if rows.count() != batch["row_count"]:
        return None, {}
    wanted = sorted({sku for sku in skus if sku})
    resolved = {}
    for column in ("spu_id", "sku_id"):
        codes = defaultdict(set)
        for offset in range(0, len(wanted), SKU_CHUNK_SIZE):
            chunk = wanted[offset:offset + SKU_CHUNK_SIZE]
            for sku, code in rows.filter(warehouse_type=JD_PLATFORM, **{f"{column}__in": chunk}).values_list(column, "product_code"):
                if code.strip():
                    codes[sku].add(code.strip())
        resolved.update(codes)
    return batch["snapshot_date"] or "", {sku: next(iter(codes)) for sku, codes in resolved.items() if len(codes) == 1}
