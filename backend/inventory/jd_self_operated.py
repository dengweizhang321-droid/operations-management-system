"""京东自营（供应商视角）供应链库存与出库监控。

来源固定为商智「供应链库存-商品明细日报表」的「全部纵版」文件，支持 RDC 与配送中心两种粒度。
一个文件对应一个供应商、一个数据日；同一数据日重复导入时整日替换。事实沿用京东物流
来源表（独立 source_kind），补货量和库存健康沿用京东入仓已定口径，不另立公式。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
import uuid

from django.db import transaction
from django.db.models import BigIntegerField, Count, Max, Sum, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, NullIf
from django.utils import timezone

from . import jd_logistics as base
from .jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact, JdLogisticsScope
from .revisions import bump_revision, revision_value
from .write_requests import lock_active_authority

CONTRACT_VERSION = "jd-self-operated-v1"
KIND = base.SELF_OPERATED_KIND
PO_KIND = "self_operated_po"
RECON_KIND = "self_operated_recon"
LOGISTICS_BILL_KIND = "self_operated_logistics_bill"
PRODUCT_MASTER_KIND = "self_operated_product_master"
PREFIX = base.SELF_OPERATED_PREFIX
MAX_ROWS = 40_000
MAX_PO_ROWS = 30_000
MAX_RECON_ROWS = 30_000
MAX_LOGISTICS_BILL_ROWS = 50_000
MAX_PRODUCT_MASTER_ROWS = 20_000

LOGISTICS_BILL_TYPES = (
    ("transport_transfer_small", "运输转运费-中小件"),
    ("transport_transfer_large", "运输转运费-大件"),
    ("tc_value_added_small", "TC增值-中小件"),
    ("transport_delivery_large", "运输费-大件配送"),
    ("transport_spare", "运输费-备件"),
    ("storage_spare", "仓储服务费-备件"),
    ("pickup_delivery", "收派服务费"),
)
LOGISTICS_BILL_TYPE_LABELS = dict(LOGISTICS_BILL_TYPES)
LOGISTICS_BILL_TYPE_ALIASES = {
    code: code for code, _label in LOGISTICS_BILL_TYPES
} | {
    label: code for code, label in LOGISTICS_BILL_TYPES
} | {
    "运输转运费（中小件）": "transport_transfer_small",
    "运输转运费(中小件)": "transport_transfer_small",
    "中小件运输转运费": "transport_transfer_small",
    "运输转运费（大件）": "transport_transfer_large",
    "运输转运费(大件)": "transport_transfer_large",
    "大件运输转运费": "transport_transfer_large",
    "TC增值费-中小件": "tc_value_added_small",
    "TC增值服务费-中小件": "tc_value_added_small",
    "TC增值（中小件）": "tc_value_added_small",
    "TC增值(中小件)": "tc_value_added_small",
    "大件配送运输费": "transport_delivery_large",
    "运输费（大件配送）": "transport_delivery_large",
    "运输费(大件配送)": "transport_delivery_large",
    "备件运输费": "transport_spare",
    "运输费（备件）": "transport_spare",
    "运输费(备件)": "transport_spare",
    "备件仓储服务费": "storage_spare",
    "仓储服务费（备件）": "storage_spare",
    "仓储服务费(备件)": "storage_spare",
    "收派费": "pickup_delivery",
}
RECON_LOGISTICS_KEYWORDS = ("运费", "TC", "仓储", "物流", "收派", "转运", "配送", "供应链服务费")
MAX_WAREHOUSES = 300
TREND_DAYS = 30
SORTS = ("risk", "sales7d", "sales30d", "available", "suggested")
VIEWS = ("matrix", "warehouse", "product")
# 与业务库存通报表的仓库列顺序一致；未列出的仓排在其后。
WAREHOUSE_ORDER = ("广州", "中山", "北京", "上海", "南京", "沈阳", "西安", "咸阳", "武汉", "成都", "天府", "德州", "济南", "深圳", "郑州")
NETWORK_ORDER = ("自营中小件", "自营大件")

QUANTITIES = (
    "onHandQuantity", "spotQuantity", "availableQuantity", "lockedQuantity", "reservedQuantity",
    "unsellableQuantity", "transferInQuantity", "transferOutQuantity", "transferInTransitQuantity",
    "purchaseInTransitQuantity",
    "outbound1dQuantity", "outbound7dQuantity", "outbound14dQuantity", "outbound28dQuantity",
    "outbound30dQuantity", "outboundMtdQuantity",
    "received1dQuantity", "received7dQuantity", "received14dQuantity", "received28dQuantity",
    "received30dQuantity", "receivedMtdQuantity",
)
# 非可加的来源指标：有货天数为整数天，可售天数存百分之一天，PV现货率存基点。
NATIVE = ("inStockDays7", "inStockDays30", "sellableDaysHundredths", "pvInStockRateBps")
TEXTS = {
    "goodsCode": (160, True), "goodsName": (500, False), "shopName": (200, False), "brand": (160, False),
    "category1": (160, False), "category2": (160, False), "category3": (160, False),
    "warehouseName": (200, True), "regionName": (200, False), "listingStatus": (40, False),
    "networkType": (40, False), "sellOutOnly": (10, False),
}
TOTAL_KEYS = (
    "onHandQuantity", "spotQuantity", "availableQuantity", "purchaseInTransitQuantity", "transferInTransitQuantity",
    "outbound1dQuantity", "outbound7dQuantity", "outbound14dQuantity", "outbound30dQuantity", "outboundMtdQuantity",
)
COVERAGE_NOTES = (
    "销量为京东入仓商品的出库件数，截至数据日，不含厂直出库；收货地件数包含厂直订单，仅作对照。",
    "30天周转 = 可用库存 ÷ 近30日出库 × 30，与库存通报表一致；在途为采购未到货。",
    "建议补货沿用京东入仓口径：近7日日均与近30日有货日均按0.6/0.4加权（近7日有断货的仓只用30日有货日均）× 补货周期 − 可用库存 − 采购未到货 − 内配在途，逐仓取非负缺口后求和；已售完即止的商品会标注，是否补货由人工判断。",
    "有货天数直接采用报表数值；报表未提供时按整段天数计算。",
    "中小件与大件的同名仓（如北京）是不同的仓，分开统计；没有库存也没有出库的仓同样列出，数量为 0。",
    "报表中库存、在途和出库均为0或空的商品仓明细不入库，分仓总表显示为 0；其余空值显示为 —。",
)


def _error(message, code="invalid_request", status=400):
    base._error(message, code, status)


def department_id(supplier_code):
    return PREFIX + supplier_code


def _count(value, label, maximum=1_000_000):
    return base._integer(value, label, maximum, minimum=0)


def _names(value, label):
    if not isinstance(value, list) or len(value) > 300:
        _error(f"{label}无效")
    return [base._text(item, label, 200) for item in value]


def _warehouses(values, rows):
    """报表列出的全部仓；中小件与大件的同名仓是不同的仓，按仓网类型区分。"""
    if not isinstance(values, list) or len(values) > MAX_WAREHOUSES:
        _error("仓库清单无效或超过上限")
    result = {}
    for value in values:
        if not isinstance(value, dict) or set(value) != {"networkType", "warehouseName", "regionName"}:
            _error("仓库清单字段无效")
        entry = {"networkType": base._text(value["networkType"], "仓网类型", 40, required=False), "warehouseName": base._text(value["warehouseName"], "仓库名称", 200), "regionName": base._text(value["regionName"], "RDC", 200, required=False)}
        result[(entry["networkType"], entry["warehouseName"])] = entry
    if {(row["networkType"], row["warehouseName"]) for row in rows} - set(result):
        _error("仓库清单没有覆盖全部明细")
    return list(result.values())


def _rows(values):
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_ROWS:
        _error(f"来源数据必须有1到{MAX_ROWS}行有效明细；空文件不能清除已有数据")
    allowed = set(TEXTS) | set(QUANTITIES) | set(NATIVE)
    output, identities = [], set()
    for index, value in enumerate(values, 1):
        if not isinstance(value, dict) or set(value) - allowed:
            _error(f"第{index}条明细字段无效")
        row = {key: base._text(value.get(key, ""), f"第{index}条{key}", size, required=required) for key, (size, required) in TEXTS.items()}
        for key in QUANTITIES:
            row[key] = None if value.get(key) is None else base._integer(value[key], f"第{index}条{key}")
        for key in NATIVE:
            row[key] = None if value.get(key) is None else _count(value[key], f"第{index}条{key}", 1_000_000_000)
        for key, limit in (("inStockDays7", 7), ("inStockDays30", 30)):
            if row[key] is not None and row[key] > limit:
                _error(f"第{index}条{key}超过{limit}天")
        if all(row[key] is None for key in QUANTITIES):
            _error(f"第{index}条明细没有库存或销量数量")
        identity = (row["shopName"], row["goodsCode"], row["warehouseName"])
        if identity in identities:
            _error(f"商品 {row['goodsCode']} 在「{row['warehouseName']}」重复，请核实来源粒度", "duplicate_row_identity")
        identities.add(identity)
        output.append(row)
    return output


def _import(payload, actor):
    required = {"supplierCode", "supplierName", "businessDate", "fileName", "rawFileHash", "rows", "realtime", "warehouses"}
    base._keys(payload, required | {"operation", "collectedAt", "sourceRowCount", "summaryRowCount", "emptyRowCount", "missingColumns", "unmappedColumns", "granularity", "nationalMismatches"}, required)
    supplier = base._text(payload["supplierCode"], "供应商简码", 60)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", supplier):
        _error("供应商简码无效")
    name = base._text(payload["supplierName"], "供应商名称", 200, required=False) or supplier
    day = base._date(payload["businessDate"], "数据日期")
    raw_hash = base._text(payload["rawFileHash"], "原文件SHA-256", 64).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash):
        _error("原文件SHA-256无效")
    file_name = base._text(payload["fileName"], "文件名", 255)
    if not isinstance(payload["realtime"], bool):
        _error("实时标记无效")
    now = timezone.now()
    collected_at = datetime.fromisoformat(base._time(payload["collectedAt"])) if payload.get("collectedAt") else None
    if collected_at and collected_at > now + timedelta(minutes=5):
        _error("报表下载时间不能晚于当前时间")
    if day > now.astimezone(base.SHANGHAI).date():
        _error("数据日期不能晚于今天")
    if payload["realtime"]:
        # 实时报表的库存是下载当时的值，销量截至前一日，两者必须能对上。
        if collected_at is None:
            _error("实时报表须提供下载时间")
        if (collected_at.astimezone(base.SHANGHAI).date() - day).days not in {0, 1}:
            _error(f"报表数据日为{day.isoformat()}，下载时间应在当天或次日，请核对", "source_date_mismatch")
    rows = _rows(payload["rows"])
    totals = {key: sum(known) if (known := [row[key] for row in rows if row[key] is not None]) else None for key in TOTAL_KEYS}
    warehouses = _warehouses(payload["warehouses"], rows)
    granularity = payload.get("granularity", "RDC")
    if granularity not in {"RDC", "配送中心"}:
        _error("报表粒度无效")
    evidence = {
        "granularity": granularity, "nationalMismatches": _names(payload.get("nationalMismatches", []), "全国行核对"),
        "supplierName": name, "realtime": payload["realtime"], "totals": totals,
        "productCount": len({row["goodsCode"] for row in rows}), "warehouseCount": len(warehouses), "warehouses": warehouses,
        "sourceRowCount": _count(payload.get("sourceRowCount", len(rows)), "来源行数"),
        "summaryRowCount": _count(payload.get("summaryRowCount", 0), "汇总行数"),
        "emptyRowCount": _count(payload.get("emptyRowCount", 0), "空明细行数"),
        "missingColumns": _names(payload.get("missingColumns", []), "缺少的列"),
        "unmappedColumns": _names(payload.get("unmappedColumns", []), "未使用的列"),
    }
    content_hash = base._content_hash(rows)
    identifier = department_id(supplier)
    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        department, created = JdLogisticsDepartment.objects.get_or_create(
            id=identifier, defaults={"name": name, "business_unit_code": identifier, "updated_by": actor})
        if created:
            base._audit(identifier, "self_operated_register", "", actor, {}, {"name": name})
        scope, _created = JdLogisticsScope.objects.get_or_create(id=base._hash([identifier, KIND]), defaults={"department": department, "source_kind": KIND})
        scope = JdLogisticsScope.objects.select_for_update().get(id=scope.id)
        current = JdLogisticsBatch.objects.filter(department=department, source_kind=KIND, range_start=day, status="imported").order_by("-scope_revision").first()
        duplicate = current is not None and current.content_hash == content_hash
        if current and not duplicate and collected_at and current.collected_at and collected_at < current.collected_at and current.identity_evidence.get("realtime"):
            _error("同一数据日已有更晚下载的报表，较早的文件不能覆盖", "stale_source_snapshot", 409)
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex, department=department, source_kind=KIND, range_start=day, range_end=day + timedelta(days=1),
            raw_file_hash=raw_hash, content_hash=content_hash, file_name=file_name, row_count=len(rows),
            status="duplicate" if duplicate else "imported", reference_batch_id=current.id if duplicate else "",
            scope_revision=scope.revision + (0 if duplicate else 1), origin="manual", identity_evidence=evidence,
            collected_at=collected_at or now, source_as_of=day.isoformat(), actor=actor)
        if not duplicate:
            JdLogisticsFact.objects.filter(department=department, source_kind=KIND, business_date=day).delete()
            JdLogisticsFact.objects.bulk_create([JdLogisticsFact(
                id=uuid.uuid4().hex, department=department, batch=batch, source_kind=KIND, business_date=day,
                warehouse_key="name:" + row["warehouseName"], goods_code=row["goodsCode"], goods_code_kind="jd_sku",
                row_hash=base._hash(row), occurrence=1, data=row) for row in rows], batch_size=500)
            if base._content_hash(JdLogisticsFact.objects.filter(batch=batch).values_list("data", flat=True)) != content_hash:
                _error("导入后的内容回查不一致", "publish_verification_failed", 500)
            scope.revision += 1
            scope.updated_at = now
            scope.save(update_fields=["revision", "updated_at"])
        base._audit(identifier, "import", batch.id, actor, {}, {"sourceKind": KIND, "status": batch.status, "rowCount": batch.row_count, "contentHash": content_hash, "rawFileHash": raw_hash})
        revision = bump_revision({"jdSelfOperated": batch.status, "departmentId": identifier, "batchId": batch.id})
        return {**_batch(batch), "contractVersion": CONTRACT_VERSION, "revision": revision}


def _import_purchase_orders(payload, actor):
    required = {"supplierCode", "supplierName", "rangeStart", "rangeEnd", "fileName", "rawFileHash", "rows"}
    base._keys(payload, required | {"operation", "collectedAt"}, required)
    supplier = base._text(payload["supplierCode"], "供应商简码", 60)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", supplier):
        _error("供应商简码无效")
    name = base._text(payload["supplierName"], "供应商名称", 200, required=False) or supplier
    range_start = base._date(payload["rangeStart"], "开始日期")
    range_end = base._date(payload["rangeEnd"], "结束日期")
    if range_end < range_start:
        _error("结束日期不能早于开始日期")
    raw_hash = base._text(payload["rawFileHash"], "原文件SHA-256", 64).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash):
        _error("原文件SHA-256无效")
    file_name = base._text(payload["fileName"], "文件名", 255)
    now = timezone.now()
    collected_at = datetime.fromisoformat(base._time(payload["collectedAt"])) if payload.get("collectedAt") else now
    raw_rows = payload["rows"]
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= MAX_PO_ROWS:
        _error(f"采购订单明细必须有1到{MAX_PO_ROWS}行有效记录")
    rows = []
    identities = set()
    po_ids = set()
    total_purchase_qty = 0
    total_received_qty = 0
    total_purchase_cents = 0
    total_received_cents = 0
    for idx, item in enumerate(raw_rows, 1):
        if not isinstance(item, dict):
            _error(f"第{idx}条采购明细无效")
        po_id = base._text(item.get("poId", ""), f"第{idx}条采购单号", 80)
        sku_id = base._text(item.get("skuId", ""), f"第{idx}条商品编号", 80)
        identity = (po_id, sku_id)
        if identity in identities:
            _error(f"采购单 {po_id} 商品 {sku_id} 重复，请核实明细粒度", "duplicate_row_identity")
        identities.add(identity)
        po_ids.add(po_id)
        original_qty = base._integer(item.get("originalQty", 0) or 0, f"第{idx}条原始采购数量")
        purchase_qty = base._integer(item.get("purchaseQty", 0) or 0, f"第{idx}条采购数量")
        received_qty = base._integer(item.get("receivedQty", 0) or 0, f"第{idx}条实收数量")
        unit_price_cents = base._integer(item.get("unitPriceCents", 0) or 0, f"第{idx}条采购单价")
        purchase_amount_cents = base._integer(item.get("purchaseAmountCents", 0) or 0, f"第{idx}条采购金额")
        received_amount_cents = base._integer(item.get("receivedAmountCents", 0) or 0, f"第{idx}条实收金额")
        total_purchase_qty += purchase_qty
        total_received_qty += received_qty
        total_purchase_cents += purchase_amount_cents
        total_received_cents += received_amount_cents
        rows.append({
            "poId": po_id,
            "skuId": sku_id,
            "skuName": base._text(item.get("skuName", ""), f"第{idx}条商品名称", 500, required=False),
            "vendorSkuId": base._text(item.get("vendorSkuId", ""), f"第{idx}条货品编码", 160, required=False),
            "model": base._text(item.get("model", ""), f"第{idx}条型号", 160, required=False),
            "orderStatus": base._text(item.get("orderStatus", ""), f"第{idx}条订单状态", 80, required=False),
            "dcName": base._text(item.get("dcName", ""), f"第{idx}条配送中心", 160, required=False),
            "storeName": base._text(item.get("storeName", ""), f"第{idx}条京东仓库", 160, required=False),
            "channelName": base._text(item.get("channelName", ""), f"第{idx}条采购渠道", 80, required=False),
            "purchaser": base._text(item.get("purchaser", ""), f"第{idx}条采购员", 80, required=False),
            "orderTime": base._text(item.get("orderTime", ""), f"第{idx}条订购时间", 80, required=False),
            "inStoreTime": base._text(item.get("inStoreTime", ""), f"第{idx}条入库时间", 80, required=False),
            "reserveTime": base._text(item.get("reserveTime", ""), f"第{idx}条预约时间", 200, required=False),
            "originalQty": original_qty,
            "purchaseQty": purchase_qty,
            "receivedQty": received_qty,
            "unitPriceCents": unit_price_cents,
            "purchaseAmountCents": purchase_amount_cents,
            "receivedAmountCents": received_amount_cents,
            "remark": base._text(item.get("remark", ""), f"第{idx}条备注", 500, required=False),
        })
    evidence = {
        "supplierName": name,
        "poCount": len(po_ids),
        "lineCount": len(rows),
        "totalPurchaseQty": total_purchase_qty,
        "totalReceivedQty": total_received_qty,
        "totalPurchaseAmountCents": total_purchase_cents,
        "totalReceivedAmountCents": total_received_cents,
    }
    content_hash = base._content_hash(rows)
    identifier = department_id(supplier)
    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        department, created = JdLogisticsDepartment.objects.get_or_create(
            id=identifier, defaults={"name": name, "business_unit_code": identifier, "updated_by": actor}
        )
        if created:
            base._audit(identifier, "self_operated_register", "", actor, {}, {"name": name})
        scope, _ = JdLogisticsScope.objects.get_or_create(
            id=base._hash([identifier, PO_KIND]), defaults={"department": department, "source_kind": PO_KIND}
        )
        scope = JdLogisticsScope.objects.select_for_update().get(id=scope.id)
        current = JdLogisticsBatch.objects.filter(
            department=department, source_kind=PO_KIND, status="imported"
        ).order_by("-scope_revision").first()
        duplicate = current is not None and current.content_hash == content_hash
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=department,
            source_kind=PO_KIND,
            range_start=range_start,
            range_end=range_end,
            raw_file_hash=raw_hash,
            content_hash=content_hash,
            file_name=file_name,
            row_count=len(rows),
            status="duplicate" if duplicate else "imported",
            reference_batch_id=current.id if duplicate else "",
            scope_revision=scope.revision + (0 if duplicate else 1),
            origin="manual",
            identity_evidence=evidence,
            collected_at=collected_at,
            source_as_of=range_end.isoformat(),
            actor=actor,
        )
        if not duplicate:
            JdLogisticsFact.objects.filter(department=department, source_kind=PO_KIND).delete()
            JdLogisticsFact.objects.bulk_create(
                [
                    JdLogisticsFact(
                        id=uuid.uuid4().hex,
                        department=department,
                        batch=batch,
                        source_kind=PO_KIND,
                        business_date=_parse_row_date(row["orderTime"], range_end),
                        warehouse_key="dc:" + row["dcName"],
                        goods_code=row["skuId"],
                        goods_code_kind="jd_sku",
                        document_no=row["poId"],
                        row_hash=base._hash(row),
                        occurrence=1,
                        data=row,
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            if base._content_hash(JdLogisticsFact.objects.filter(batch=batch).values_list("data", flat=True)) != content_hash:
                _error("采购订单导入后的内容回查不一致", "publish_verification_failed", 500)
            scope.revision += 1
            scope.updated_at = now
            scope.save(update_fields=["revision", "updated_at"])
        base._audit(
            identifier,
            "import",
            batch.id,
            actor,
            {},
            {"sourceKind": PO_KIND, "status": batch.status, "rowCount": batch.row_count, "contentHash": content_hash},
        )
        revision = bump_revision({"jdSelfOperatedPo": batch.status, "departmentId": identifier, "batchId": batch.id})
        return {
            "contractVersion": CONTRACT_VERSION,
            "batchId": batch.id,
            "departmentId": identifier,
            "status": batch.status,
            "rowCount": batch.row_count,
            "poCount": len(po_ids),
            "rangeStart": range_start.isoformat(),
            "rangeEnd": range_end.isoformat(),
            "revision": revision,
        }


def _import_reconciliation(payload, actor):
    required = {"supplierCode", "supplierName", "rangeStart", "rangeEnd", "fileName", "rawFileHash", "rows"}
    base._keys(payload, required | {"operation", "collectedAt", "listAmountCents"}, required)
    supplier = base._text(payload["supplierCode"], "供应商简码", 60)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", supplier):
        _error("供应商简码无效")
    name = base._text(payload["supplierName"], "供应商名称", 200, required=False) or supplier
    range_start = base._date(payload["rangeStart"], "开始日期")
    range_end = base._date(payload["rangeEnd"], "结束日期")
    if range_end < range_start:
        _error("结束日期不能早于开始日期")
    raw_hash = base._text(payload["rawFileHash"], "原文件SHA-256", 64).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash):
        _error("原文件SHA-256无效")
    file_name = base._text(payload["fileName"], "文件名", 255)
    now = timezone.now()
    collected_at = datetime.fromisoformat(base._time(payload["collectedAt"])) if payload.get("collectedAt") else now
    list_amount_cents = None
    if payload.get("listAmountCents") is not None:
        list_amount_cents = base._integer(payload["listAmountCents"], "对账汇总金额", maximum=100_000_000_000, minimum=-100_000_000_000)
    raw_rows = payload["rows"]
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= MAX_RECON_ROWS:
        _error(f"自营对账明细必须有1到{MAX_RECON_ROWS}行有效单据")
    rows = []
    seen_ids = set()
    net_amount_cents = 0
    for idx, item in enumerate(raw_rows, 1):
        if not isinstance(item, dict):
            _error(f"第{idx}条对账单据无效")
        doc_id = base._text(item.get("docId", ""), f"第{idx}条单据ID", 80)
        if doc_id in seen_ids:
            _error(f"对账单据 {doc_id} 重复，请核实单据粒度", "duplicate_row_identity")
        seen_ids.add(doc_id)
        # Signed amount in cents: strictly preserve positive/negative sign!
        amount_cents = base._integer(item.get("amountCents", 0) or 0, f"第{idx}条带符号金额", maximum=100_000_000_000, minimum=-100_000_000_000)
        net_amount_cents += amount_cents
        rows.append({
            "docId": doc_id,
            "docCode": base._text(item.get("docCode", ""), f"第{idx}条单据编号", 160, required=False) or doc_id,
            "rootType": base._text(item.get("rootType", ""), f"第{idx}条单据类型", 120, required=False) or "未分类",
            "subType": base._text(item.get("subType", ""), f"第{idx}条单据子类型", 160, required=False),
            "purchaseNumber": base._text(item.get("purchaseNumber", ""), f"第{idx}条采购单号", 120, required=False),
            "bizDate": base._text(item.get("bizDate", ""), f"第{idx}条单据日期", 40, required=False),
            "enteredAt": base._text(item.get("enteredAt", ""), f"第{idx}条进入应付账时间", 40, required=False),
            "canSettleDate": base._text(item.get("canSettleDate", ""), f"第{idx}条可结算日期", 40, required=False),
            "settlementId": base._text(item.get("settlementId", ""), f"第{idx}条结算单号", 120, required=False),
            "settlementState": base._text(item.get("settlementState", ""), f"第{idx}条结算状态", 80, required=False),
            "confirmStatus": base._text(item.get("confirmStatus", ""), f"第{idx}条对账状态", 80, required=False),
            "verifyStatus": base._text(item.get("verifyStatus", ""), f"第{idx}条核销状态", 80, required=False),
            "channelName": base._text(item.get("channelName", ""), f"第{idx}条采购渠道", 80, required=False),
            "departmentName": base._text(item.get("departmentName", ""), f"第{idx}条部门", 160, required=False),
            "ouName": base._text(item.get("ouName", ""), f"第{idx}条合同主体", 200, required=False),
            "responsiblePerson": base._text(item.get("responsiblePerson", ""), f"第{idx}条采购员", 80, required=False),
            "amountCents": amount_cents,
        })
    evidence = {
        "supplierName": name,
        "docCount": len(rows),
        "netAmountCents": net_amount_cents,
        "listAmountCents": list_amount_cents,
    }
    content_hash = base._content_hash(rows)
    identifier = department_id(supplier)
    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        department, created = JdLogisticsDepartment.objects.get_or_create(
            id=identifier, defaults={"name": name, "business_unit_code": identifier, "updated_by": actor}
        )
        if created:
            base._audit(identifier, "self_operated_register", "", actor, {}, {"name": name})
        scope, _ = JdLogisticsScope.objects.get_or_create(
            id=base._hash([identifier, RECON_KIND]), defaults={"department": department, "source_kind": RECON_KIND}
        )
        scope = JdLogisticsScope.objects.select_for_update().get(id=scope.id)
        current = JdLogisticsBatch.objects.filter(
            department=department, source_kind=RECON_KIND, status="imported"
        ).order_by("-scope_revision").first()
        duplicate = current is not None and current.content_hash == content_hash
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=department,
            source_kind=RECON_KIND,
            range_start=range_start,
            range_end=range_end,
            raw_file_hash=raw_hash,
            content_hash=content_hash,
            file_name=file_name,
            row_count=len(rows),
            status="duplicate" if duplicate else "imported",
            reference_batch_id=current.id if duplicate else "",
            scope_revision=scope.revision + (0 if duplicate else 1),
            origin="manual",
            identity_evidence=evidence,
            collected_at=collected_at,
            source_as_of=range_end.isoformat(),
            actor=actor,
        )
        if not duplicate:
            JdLogisticsFact.objects.filter(department=department, source_kind=RECON_KIND).delete()
            JdLogisticsFact.objects.bulk_create(
                [
                    JdLogisticsFact(
                        id=uuid.uuid4().hex,
                        department=department,
                        batch=batch,
                        source_kind=RECON_KIND,
                        business_date=_parse_row_date(row["bizDate"], range_end),
                        warehouse_key="type:" + row["rootType"][:80],
                        goods_code=row["docId"],
                        goods_code_kind="vc_recon_doc",
                        document_no=row["purchaseNumber"],
                        row_hash=base._hash(row),
                        occurrence=1,
                        data=row,
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            if base._content_hash(JdLogisticsFact.objects.filter(batch=batch).values_list("data", flat=True)) != content_hash:
                _error("对账列表导入后的内容回查不一致", "publish_verification_failed", 500)
            scope.revision += 1
            scope.updated_at = now
            scope.save(update_fields=["revision", "updated_at"])
        base._audit(
            identifier,
            "import",
            batch.id,
            actor,
            {},
            {"sourceKind": RECON_KIND, "status": batch.status, "rowCount": batch.row_count, "contentHash": content_hash},
        )
        revision = bump_revision({"jdSelfOperatedRecon": batch.status, "departmentId": identifier, "batchId": batch.id})
        return {
            "contractVersion": CONTRACT_VERSION,
            "batchId": batch.id,
            "departmentId": identifier,
            "status": batch.status,
            "rowCount": batch.row_count,
            "netAmountCents": net_amount_cents,
            "rangeStart": range_start.isoformat(),
            "rangeEnd": range_end.isoformat(),
            "revision": revision,
        }


def _parse_row_date(text, fallback):
    if isinstance(text, str):
        match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
        if match:
            try:
                return datetime(
                    int(match.group(1)),
                    int(match.group(2)),
                    int(match.group(3)),
                ).date()
            except ValueError:
                pass
    return fallback


def _extract_optional_date(text):
    return _parse_row_date(text, None)


def normalize_logistics_bill_type(raw_value):
    text = base._text(raw_value, "物流账单类型", 80)
    normalized = LOGISTICS_BILL_TYPE_ALIASES.get(text) or LOGISTICS_BILL_TYPE_ALIASES.get(text.replace(" ", ""))
    if not normalized:
        _error(f"不支持的京东自营物流账单类型: {text}")
    return normalized


def _signed_cents(item, cents_key, yuan_keys, label, default=0):
    if cents_key in item and item[cents_key] is not None:
        return base._integer(
            item[cents_key],
            label,
            maximum=100_000_000_000,
            minimum=-100_000_000_000,
        )
    for yk in yuan_keys:
        if yk in item and item[yk] not in (None, ""):
            raw = str(item[yk]).replace("¥", "").replace("￥", "").replace(",", "").strip()
            try:
                dec = Decimal(raw)
            except InvalidOperation:
                _error(f"{label}金额格式无效: {item[yk]}")
            cents = int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return base._integer(cents, label, maximum=100_000_000_000, minimum=-100_000_000_000)
    return default


def _pick_text(item, keys, label, maximum, *, required=False):
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return base._text(str(item[key]), label, maximum, required=required)
    if required:
        _error(f"{label}不能为空")
    return ""


def normalize_logistics_bill_rows(raw_rows, *, default_bill_type=None):
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= MAX_LOGISTICS_BILL_ROWS:
        _error(f"自营物流账单明细必须有1到{MAX_LOGISTICS_BILL_ROWS}行有效记录")
    rows = []
    by_identity = {}
    deduped_count = 0
    for idx, item in enumerate(raw_rows, 1):
        if not isinstance(item, dict):
            _error(f"第{idx}条物流账单明细无效")
        raw_type = _pick_text(
            item,
            ("billType", "billTypeLabel", "账单类型", "费用账单类型", "单据类型", "物流账单类型"),
            f"第{idx}条账单类型",
            80,
            required=default_bill_type is None,
        )
        bill_type = normalize_logistics_bill_type(raw_type or default_bill_type)
        bill_no = _pick_text(item, ("billNo", "账单编号", "账单号", "结算账单号", "结算单号"), f"第{idx}条账单编号", 120)
        fee_id = _pick_text(
            item,
            ("feeId", "billingNo", "计费编号", "计费单号", "费用明细编号", "计费流水号", "费用ID", "费用单号", "明细编号"),
            f"第{idx}条费用编号",
            120,
        )
        biz_no = _pick_text(item, ("bizNo", "业务单号", "关联单号"), f"第{idx}条业务单号", 120)
        waybill_no = _pick_text(item, ("waybillNo", "运单号", "物流单号"), f"第{idx}条运单号", 120)
        consign_no = _pick_text(item, ("consignNo", "托寄单号"), f"第{idx}条托寄单号", 120)
        po_no = _pick_text(item, ("poNo", "purchaseNumber", "采购单号"), f"第{idx}条采购单号", 120)
        doc_no = _pick_text(item, ("docNo", "docCode", "单据编号", "单据号"), f"第{idx}条单据编号", 120)
        biz_date = _pick_text(
            item,
            ("bizDate", "业务日期", "计费日期", "发生日期", "费用产生日期", "结算日期", "日期"),
            f"第{idx}条业务日期",
            40,
        )
        period_start = _pick_text(item, ("periodStart", "账期开始", "计费开始日期"), f"第{idx}条账期开始", 40)
        period_end = _pick_text(item, ("periodEnd", "账期结束", "计费结束日期"), f"第{idx}条账期结束", 40)
        fee_type = _pick_text(item, ("feeType", "费用类型", "费用项", "费用名称", "计费项目"), f"第{idx}条费用类型", 160)
        warehouse = _pick_text(item, ("warehouse", "warehouseName", "仓库", "库房", "配送中心"), f"第{idx}条仓库", 160)
        product_code = _pick_text(item, ("productCode", "skuId", "商品编码", "商品编号", "货品编码", "SKU"), f"第{idx}条商品编码", 160)
        product_name = _pick_text(item, ("productName", "skuName", "商品名称", "货品名称"), f"第{idx}条商品名称", 500)
        qty_raw = item.get("qty", item.get("计费件数", item.get("数量", 0)))
        if qty_raw in (None, ""):
            qty_raw = 0
        try:
            if isinstance(qty_raw, bool):
                raise ValueError
            qty_dec = Decimal(str(qty_raw).replace(",", "").strip())
            qty = base._integer(int(qty_dec), f"第{idx}条数量", maximum=100_000_000, minimum=-100_000_000)
        except (TypeError, ValueError, InvalidOperation):
            _error(f"第{idx}条数量无效")

        # Strictly preserve positive/negative sign for all bill amounts.
        original_cents = _signed_cents(
            item,
            "originalAmountCents",
            ("originalAmount", "原价金额", "标准金额", "费用金额"),
            f"第{idx}条原价金额",
        )
        discount_cents = _signed_cents(
            item,
            "discountAmountCents",
            ("discountAmount", "折扣金额", "优惠金额", "减免金额"),
            f"第{idx}条折扣金额",
        )
        adjust_cents = _signed_cents(
            item,
            "adjustAmountCents",
            ("adjustAmount", "调整金额"),
            f"第{idx}条调整金额",
        )
        settle_cents = _signed_cents(
            item,
            "settleAmountCents",
            ("settleAmount", "amount", "结算金额", "应付金额", "实付金额", "含税金额"),
            f"第{idx}条结算金额",
            default=original_cents - discount_cents + adjust_cents,
        )

        if not any((fee_id, bill_no, waybill_no, biz_no, doc_no, po_no)):
            _error(f"第{idx}条物流账单缺少账单号/费用编号/运单号/业务单号等可去重单据标识")

        if fee_id:
            billing_key = f"fee:{bill_type}:{fee_id}"
        elif bill_no and (waybill_no or biz_no or doc_no):
            billing_key = f"bill:{bill_type}:{bill_no}:{waybill_no or biz_no or doc_no}:{product_code}:{fee_type}"
        elif bill_no:
            billing_key = f"billno:{bill_type}:{bill_no}:{po_no}:{product_code}:{fee_type}:{biz_date}"
        else:
            billing_key = f"doc:{bill_type}:{waybill_no or biz_no or doc_no or po_no}:{product_code}:{fee_type}:{biz_date}"

        normalized = {
            "billingKey": billing_key,
            "billType": bill_type,
            "billTypeLabel": LOGISTICS_BILL_TYPE_LABELS[bill_type],
            "billNo": bill_no,
            "feeId": fee_id,
            "bizNo": biz_no,
            "waybillNo": waybill_no,
            "consignNo": consign_no,
            "poNo": po_no,
            "docNo": doc_no,
            "bizDate": biz_date,
            "periodStart": period_start,
            "periodEnd": period_end,
            "feeType": fee_type,
            "warehouse": warehouse,
            "productCode": product_code,
            "productName": product_name,
            "qty": qty,
            "originalAmountCents": original_cents,
            "discountAmountCents": discount_cents,
            "adjustAmountCents": adjust_cents,
            "settleAmountCents": settle_cents,
        }
        prev = by_identity.get(billing_key)
        if prev is not None:
            if prev == normalized:
                deduped_count += 1
                continue
            _error(f"物流账单标识 {billing_key} 在同批内存在金额或明细冲突", "duplicate_row_identity")
        by_identity[billing_key] = normalized
        rows.append(normalized)
    return rows, deduped_count


def _import_logistics_bills(payload, actor):
    if isinstance(payload, list):
        payload = {
            "supplierCode": "default",
            "supplierName": "京东自营默认供应商",
            "fileName": "parsed-logistics-bills.json",
            "rows": payload,
        }
    if not isinstance(payload, dict):
        _error("请求内容必须是对象或扁平账单行列表")
    normalized_payload = dict(payload)
    if "parsedRows" in normalized_payload and "rows" not in normalized_payload:
        normalized_payload["rows"] = normalized_payload.pop("parsedRows")
    elif "parsedRows" in normalized_payload:
        normalized_payload.pop("parsedRows")
    if "supplierName" not in normalized_payload:
        normalized_payload["supplierName"] = str(normalized_payload.get("supplierCode") or "")
    if "fileName" not in normalized_payload:
        normalized_payload["fileName"] = "parsed-logistics-bills.json"
    if "rawFileHash" not in normalized_payload:
        normalized_payload["rawFileHash"] = base._hash(normalized_payload.get("rows"))

    required = {"supplierCode", "supplierName", "fileName", "rawFileHash", "rows"}
    allowed = required | {"operation", "collectedAt", "rangeStart", "rangeEnd", "billType", "replaceScope"}
    base._keys(normalized_payload, allowed, required)
    supplier = base._text(normalized_payload["supplierCode"], "供应商简码", 60)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", supplier):
        _error("供应商简码无效")
    name = base._text(normalized_payload["supplierName"], "供应商名称", 200, required=False) or supplier
    raw_hash = base._text(normalized_payload["rawFileHash"], "原文件SHA-256", 64).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash):
        _error("原文件SHA-256无效")
    file_name = base._text(normalized_payload["fileName"], "文件名", 255)
    now = timezone.now()
    shanghai_today = now.astimezone(base.SHANGHAI).date()
    collected_at = (
        datetime.fromisoformat(base._time(normalized_payload["collectedAt"]))
        if normalized_payload.get("collectedAt")
        else now
    )
    default_bill_type = (
        normalize_logistics_bill_type(normalized_payload["billType"])
        if normalized_payload.get("billType")
        else None
    )
    replace_scope = bool(normalized_payload.get("replaceScope", False))

    incoming_rows, inline_deduped = normalize_logistics_bill_rows(
        normalized_payload["rows"], default_bill_type=default_bill_type
    )
    incoming_rows.sort(key=lambda r: r["billingKey"])

    # Derive actual [min_date, max_date] from incoming bill rows so historical bills
    # never default their batch range_start..range_end to today!
    observed_dates = []
    for r in incoming_rows:
        for d_field in ("bizDate", "periodStart", "periodEnd"):
            parsed_d = _extract_optional_date(r.get(d_field))
            if parsed_d is not None:
                observed_dates.append(parsed_d)

    range_start = (
        base._date(normalized_payload["rangeStart"], "开始日期")
        if normalized_payload.get("rangeStart")
        else (min(observed_dates) if observed_dates else shanghai_today)
    )
    range_end = (
        base._date(normalized_payload["rangeEnd"], "结束日期")
        if normalized_payload.get("rangeEnd")
        else (max(observed_dates) if observed_dates else range_start)
    )
    if range_end < range_start:
        _error("结束日期不能早于开始日期")

    identifier = department_id(supplier)
    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        department, created = JdLogisticsDepartment.objects.get_or_create(
            id=identifier, defaults={"name": name, "business_unit_code": identifier, "updated_by": actor}
        )
        if created:
            base._audit(identifier, "self_operated_register", "", actor, {}, {"name": name})
        scope, _ = JdLogisticsScope.objects.get_or_create(
            id=base._hash([identifier, LOGISTICS_BILL_KIND]),
            defaults={"department": department, "source_kind": LOGISTICS_BILL_KIND},
        )
        scope = JdLogisticsScope.objects.select_for_update().get(id=scope.id)
        current = JdLogisticsBatch.objects.filter(
            department=department, source_kind=LOGISTICS_BILL_KIND, status="imported"
        ).order_by("-scope_revision").first()

        existing_fact_rows = list(
            JdLogisticsFact.objects.filter(
                department=department, source_kind=LOGISTICS_BILL_KIND
            ).values_list("id", "business_date", "data")[: MAX_LOGISTICS_BILL_ROWS + 1]
        )
        existing_by_key = {}
        for fact_id, fact_bdate, existing_data in existing_fact_rows:
            if isinstance(existing_data, dict) and existing_data.get("billingKey"):
                existing_by_key[existing_data["billingKey"]] = (fact_id, fact_bdate, existing_data)

        # Preserve historical batch ownership & historical range_start..range_end:
        # untouched historical facts remain attached to their original batches!
        cross_batch_deduped = 0
        rows_to_insert = []
        superseded_fact_ids = []
        if replace_scope:
            final_rows = list(incoming_rows)
            rows_to_insert = list(incoming_rows)
            superseded_fact_ids = [fid for fid, _bdate, _d in existing_fact_rows]
        else:
            merged_by_key = {k: v[2] for k, v in existing_by_key.items()}
            for row in incoming_rows:
                bkey = row["billingKey"]
                prev_entry = existing_by_key.get(bkey)
                if prev_entry is not None:
                    cross_batch_deduped += 1
                    if prev_entry[2] != row:
                        superseded_fact_ids.append(prev_entry[0])
                        rows_to_insert.append(row)
                        merged_by_key[bkey] = row
                else:
                    rows_to_insert.append(row)
                    merged_by_key[bkey] = row
            final_rows = sorted(merged_by_key.values(), key=lambda r: r["billingKey"])

        if len(final_rows) > MAX_LOGISTICS_BILL_ROWS:
            _error(f"自营物流账单合并后超过{MAX_LOGISTICS_BILL_ROWS}行上限")

        content_hash = base._content_hash(final_rows)
        net_settle_cents = sum(int(r.get("settleAmountCents") or 0) for r in final_rows)
        by_type_counts = defaultdict(lambda: {"count": 0, "netSettleAmountCents": 0})
        for r in final_rows:
            bt = r["billType"]
            by_type_counts[bt]["count"] += 1
            by_type_counts[bt]["netSettleAmountCents"] += int(r.get("settleAmountCents") or 0)
        evidence = {
            "supplierName": name,
            "billCount": len(final_rows),
            "batchInsertedCount": len(rows_to_insert),
            "incomingCount": len(incoming_rows),
            "dedupedCount": inline_deduped + cross_batch_deduped,
            "netSettleAmountCents": net_settle_cents,
            "byBillType": dict(by_type_counts),
        }
        duplicate = (current is not None and current.content_hash == content_hash) or (
            not replace_scope and current is not None and not rows_to_insert
        )
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=department,
            source_kind=LOGISTICS_BILL_KIND,
            range_start=range_start,
            range_end=range_end,
            raw_file_hash=raw_hash,
            content_hash=content_hash,
            file_name=file_name,
            row_count=len(rows_to_insert) if not duplicate else len(incoming_rows),
            status="duplicate" if duplicate else "imported",
            reference_batch_id=current.id if duplicate else "",
            scope_revision=scope.revision + (0 if duplicate else 1),
            origin="manual",
            identity_evidence=evidence,
            collected_at=collected_at,
            source_as_of=range_end.isoformat(),
            actor=actor,
        )
        if not duplicate:
            if replace_scope:
                JdLogisticsFact.objects.filter(department=department, source_kind=LOGISTICS_BILL_KIND).delete()
            elif superseded_fact_ids:
                JdLogisticsFact.objects.filter(id__in=superseded_fact_ids).delete()
            if rows_to_insert:
                JdLogisticsFact.objects.bulk_create(
                    [
                        JdLogisticsFact(
                            id=uuid.uuid4().hex,
                            department=department,
                            batch=batch,
                            source_kind=LOGISTICS_BILL_KIND,
                            business_date=_parse_row_date(
                                row["bizDate"] or row["periodEnd"] or row["periodStart"], range_end
                            ),
                            warehouse_key=("bill:" + row["billType"] + ":" + (row["warehouse"] or ""))[:250],
                            goods_code=(row["feeId"] or row["waybillNo"] or row["bizNo"] or row["docNo"] or row["billNo"])[:160],
                            goods_code_kind="jdl_bill",
                            document_no=(row["billNo"] or row["poNo"] or row["docNo"])[:160],
                            row_hash=base._hash(row),
                            occurrence=1,
                            data=row,
                        )
                        for row in rows_to_insert
                    ],
                    batch_size=500,
                )
            persisted_rows = sorted(
                JdLogisticsFact.objects.filter(
                    department=department, source_kind=LOGISTICS_BILL_KIND
                ).values_list("data", flat=True),
                key=lambda r: r["billingKey"],
            )
            if base._content_hash(persisted_rows) != content_hash:
                _error("自营物流账单导入后的内容回查不一致", "publish_verification_failed", 500)
            scope.revision += 1
            scope.updated_at = now
            scope.save(update_fields=["revision", "updated_at"])
        base._audit(
            identifier,
            "import",
            batch.id,
            actor,
            {},
            {
                "sourceKind": LOGISTICS_BILL_KIND,
                "status": batch.status,
                "rowCount": len(final_rows),
                "batchInsertedCount": len(rows_to_insert),
                "dedupedCount": inline_deduped + cross_batch_deduped,
                "contentHash": content_hash,
            },
        )
        revision = bump_revision({"jdSelfOperatedLogisticsBill": batch.status, "departmentId": identifier, "batchId": batch.id})
        return {
            "contractVersion": CONTRACT_VERSION,
            "batchId": batch.id,
            "departmentId": identifier,
            "status": batch.status,
            "rowCount": len(final_rows),
            "batchInsertedCount": len(rows_to_insert),
            "incomingCount": len(incoming_rows),
            "dedupedCount": inline_deduped + cross_batch_deduped,
            "netSettleAmountCents": net_settle_cents,
            "rangeStart": range_start.isoformat(),
            "rangeEnd": range_end.isoformat(),
            "revision": revision,
        }


def _import_product_master(payload, actor):
    required = {"supplierCode", "supplierName", "fileName", "rawFileHash", "rows"}
    base._keys(payload, required | {"operation", "collectedAt", "snapshotDate"}, required)
    supplier = base._text(payload["supplierCode"], "供应商简码", 60)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", supplier):
        _error("供应商简码无效")
    name = base._text(payload["supplierName"], "供应商名称", 200, required=False) or supplier
    raw_hash = base._text(payload["rawFileHash"], "原文件SHA-256", 64).lower()
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash):
        _error("原文件SHA-256无效")
    file_name = base._text(payload["fileName"], "文件名", 255)
    now = timezone.now()
    snapshot_day = base._date(payload["snapshotDate"], "快照日期") if payload.get("snapshotDate") else now.astimezone(base.SHANGHAI).date()
    collected_at = datetime.fromisoformat(base._time(payload["collectedAt"])) if payload.get("collectedAt") else now
    raw_rows = payload["rows"]
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= MAX_PRODUCT_MASTER_ROWS:
        _error(f"自营 VC 商品主数据必须有1到{MAX_PRODUCT_MASTER_ROWS}行有效记录")
    rows = []
    seen = set()
    for idx, item in enumerate(raw_rows, 1):
        if not isinstance(item, dict):
            _error(f"第{idx}条VC商品主数据无效")
        spu_id = _pick_text(item, ("spuId", "wareId", "SPU", "商品编码"), f"第{idx}条SPU编码", 80, required=True)
        sku_id = _pick_text(item, ("skuId", "SKU"), f"第{idx}条SKU编码", 80)
        identity = (spu_id, sku_id)
        if identity in seen:
            _error(f"VC商品主数据 ({spu_id}, {sku_id}) 重复", "duplicate_row_identity")
        seen.add(identity)
        price_cents = _signed_cents(item, "priceCents", ("price", "jdPrice", "价格"), f"第{idx}条价格")
        sku_count = base._integer(int(item.get("skuCount", 1) or 1), f"第{idx}条SKU数量", maximum=100_000, minimum=0)
        rows.append({
            "spuId": spu_id,
            "skuId": sku_id,
            "productName": _pick_text(item, ("productName", "wareName", "title", "商品名称"), f"第{idx}条商品名称", 500),
            "brand": _pick_text(item, ("brand", "brandName", "品牌"), f"第{idx}条品牌", 160),
            "category": _pick_text(item, ("category", "categoryName", "类目"), f"第{idx}条类目", 200),
            "salesman": _pick_text(item, ("salesman", "salerName", "采销员"), f"第{idx}条采销员", 120),
            "status": _pick_text(item, ("status", "wareStatusName", "状态"), f"第{idx}条状态", 80),
            "imageUrl": _pick_text(item, ("imageUrl", "logo", "主图"), f"第{idx}条主图", 1000),
            "skuCount": sku_count,
            "priceCents": price_cents,
        })
    rows.sort(key=lambda r: (r["spuId"], r["skuId"]))
    content_hash = base._content_hash(rows)
    identifier = department_id(supplier)
    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        department, created = JdLogisticsDepartment.objects.get_or_create(
            id=identifier, defaults={"name": name, "business_unit_code": identifier, "updated_by": actor}
        )
        if created:
            base._audit(identifier, "self_operated_register", "", actor, {}, {"name": name})
        scope, _ = JdLogisticsScope.objects.get_or_create(
            id=base._hash([identifier, PRODUCT_MASTER_KIND]),
            defaults={"department": department, "source_kind": PRODUCT_MASTER_KIND},
        )
        scope = JdLogisticsScope.objects.select_for_update().get(id=scope.id)
        current = JdLogisticsBatch.objects.filter(
            department=department, source_kind=PRODUCT_MASTER_KIND, status="imported"
        ).order_by("-scope_revision").first()
        duplicate = current is not None and current.content_hash == content_hash
        batch = JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=department,
            source_kind=PRODUCT_MASTER_KIND,
            range_start=snapshot_day,
            range_end=snapshot_day,
            raw_file_hash=raw_hash,
            content_hash=content_hash,
            file_name=file_name,
            row_count=len(rows),
            status="duplicate" if duplicate else "imported",
            reference_batch_id=current.id if duplicate else "",
            scope_revision=scope.revision + (0 if duplicate else 1),
            origin="manual",
            identity_evidence={"supplierName": name, "spuCount": len({r["spuId"] for r in rows})},
            collected_at=collected_at,
            source_as_of=snapshot_day.isoformat(),
            actor=actor,
        )
        if not duplicate:
            JdLogisticsFact.objects.filter(department=department, source_kind=PRODUCT_MASTER_KIND).delete()
            JdLogisticsFact.objects.bulk_create(
                [
                    JdLogisticsFact(
                        id=uuid.uuid4().hex,
                        department=department,
                        batch=batch,
                        source_kind=PRODUCT_MASTER_KIND,
                        business_date=snapshot_day,
                        warehouse_key="vc_ware:" + row["spuId"][:80],
                        goods_code=(row["skuId"] or row["spuId"])[:160],
                        goods_code_kind="jd_vc_ware",
                        document_no=row["spuId"][:160],
                        row_hash=base._hash(row),
                        occurrence=1,
                        data=row,
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            scope.revision += 1
            scope.updated_at = now
            scope.save(update_fields=["revision", "updated_at"])
        base._audit(
            identifier,
            "import",
            batch.id,
            actor,
            {},
            {"sourceKind": PRODUCT_MASTER_KIND, "status": batch.status, "rowCount": batch.row_count, "contentHash": content_hash},
        )
        revision = bump_revision({"jdSelfOperatedProductMaster": batch.status, "departmentId": identifier, "batchId": batch.id})
        return {
            "contractVersion": CONTRACT_VERSION,
            "batchId": batch.id,
            "departmentId": identifier,
            "status": batch.status,
            "rowCount": batch.row_count,
            "spuCount": len({r["spuId"] for r in rows}),
            "snapshotDate": snapshot_day.isoformat(),
            "revision": revision,
        }


def import_payload(payload, actor):
    op = payload.get("operation")
    try:
        if op == "import_purchase_orders":
            return _import_purchase_orders(payload, actor)
        if op == "import_reconciliation":
            return _import_reconciliation(payload, actor)
        if op == "import_logistics_bills":
            return _import_logistics_bills(payload, actor)
        if op == "import_product_master":
            return _import_product_master(payload, actor)
        return _import(payload, actor)
    except base.InventoryApiError as error:
        with transaction.atomic():
            lock_active_authority()
            kind = (
                PO_KIND if op == "import_purchase_orders"
                else RECON_KIND if op == "import_reconciliation"
                else LOGISTICS_BILL_KIND if op == "import_logistics_bills"
                else PRODUCT_MASTER_KIND if op == "import_product_master"
                else KIND
            )
            base._audit("", "import_rejected", "", actor, {}, {"sourceKind": kind, "code": error.code})
        raise


def update_settings(payload, actor):
    """仅开放补货周期；其余事业部能力开关与自营来源无关。"""
    fields = {"operation", "departmentId", "expectedRevision", "replenishmentCycleDays"}
    base._keys(payload, fields, fields)
    identifier = base._text(payload["departmentId"], "供应商范围", 80)
    if not identifier.startswith(PREFIX) or not JdLogisticsDepartment.objects.filter(id=identifier).exists():
        _error("京东自营供应商不存在", "not_found", 404)
    base.mutate({**payload, "operation": "settings"}, actor)
    return {"contractVersion": CONTRACT_VERSION, "department": _department(JdLogisticsDepartment.objects.get(id=identifier))}


def _department(row):
    return {"id": row.id, "name": row.name, "supplierCode": row.id.removeprefix(PREFIX), "replenishmentCycleDays": row.replenishment_cycle_days, "revision": int(row.revision)}


def _batch(row):
    evidence = row.identity_evidence
    return {
        "batchId": row.id, "departmentId": row.department_id, "supplierName": evidence.get("supplierName", ""), "businessDate": row.range_start.isoformat(),
        "fileName": row.file_name, "rowCount": row.row_count, "status": row.status, "realtime": evidence.get("realtime") is True,
        "collectedAt": row.collected_at.isoformat(), "createdAt": row.created_at.isoformat(), "actor": row.actor,
        **{key: evidence.get(key, 0) for key in ("productCount", "warehouseCount", "sourceRowCount", "summaryRowCount", "emptyRowCount")},
        "missingColumns": evidence.get("missingColumns", []), "unmappedColumns": evidence.get("unmappedColumns", []),
        "granularity": evidence.get("granularity", ""), "nationalMismatches": evidence.get("nationalMismatches", []),
    }


def _metrics(data, cycle):
    """单个「商品×配送中心」的监控指标；缺值保留原因，不补零。"""
    metrics = {key: data.get(key) for key in QUANTITIES + NATIVE}
    metrics["sales7dQuantity"], metrics["sales30dQuantity"] = metrics["outbound7dQuantity"], metrics["outbound30dQuantity"]
    missing = {key: ["missing_" + key] if metrics[key] is None else [] for key in ("onHandQuantity", "availableQuantity", "purchaseInTransitQuantity", "transferInTransitQuantity", "sales30dQuantity")}
    supply = ("availableQuantity", "purchaseInTransitQuantity", "transferInTransitQuantity")
    post_reasons = base._reasons(*(missing[key] for key in supply))
    metrics["postReplenishmentQuantity"] = None if post_reasons else sum(metrics[key] for key in supply)
    in_stock_30d, in_stock_7d = metrics["inStockDays30"], metrics["inStockDays7"]
    suggested, suggested_reasons, _cycle = base._replenishment_quantity(
        metrics, base._reasons(post_reasons, missing["sales30dQuantity"]), cycle,
        stockout_days_30d=0 if in_stock_30d is None else 30 - in_stock_30d,
        # 近7日有断货时，极短的有货天数会把个别订单放大成高日均，此时只用30日有货日均。
        use_weighted_velocity=in_stock_7d is None or in_stock_7d >= 7)
    metrics["suggestedReplenishmentQuantity"], metrics["replenishmentCycleDays"] = suggested, cycle
    metrics["metricQualifications"] = {
        **missing, "postReplenishmentQuantity": post_reasons, "suggestedReplenishmentQuantity": suggested_reasons,
        "turnoverDays": base._reasons(missing["onHandQuantity"], missing["sales30dQuantity"]),
    }
    metrics.update(_ratios(metrics))
    health = base._warehouse_inventory_health(metrics)
    if health["inventoryHealthReasons"] == ["coverage_target_not_verified"]:
        # 数量齐全、仅因近7日放缓而无需补货，不属于缺少依据。
        counts = {**health["healthCounts"], "insufficient_evidence": 0, "healthy": 1}
        health = {**health, "inventoryHealthState": "healthy", "inventoryHealthReasons": ["coverage_target_met"], "healthCounts": counts}
    return {**metrics, **health}


def _ratios(metrics):
    demand = metrics["outbound30dQuantity"]
    usable = demand is not None and demand > 0
    week, fortnight = metrics["outbound7dQuantity"], metrics["outbound14dQuantity"]
    previous = None if week is None or fortnight is None else fortnight - week
    return {
        "turnoverDays": round(metrics["onHandQuantity"] * 30 / demand, 1) if usable and metrics["onHandQuantity"] is not None else None,
        "availableDays": round(metrics["availableQuantity"] * 30 / demand, 1) if usable and metrics["availableQuantity"] is not None else None,
        "previous7dQuantity": previous,
        "change7dRate": round((week - previous) / previous, 4) if previous is not None and previous > 0 else None,
    }


PUBLIC_METRICS = QUANTITIES + ("suggestedReplenishmentQuantity", "postReplenishmentQuantity")


def _aggregate(rows):
    """汇总只加已有数值；有缺值的指标列入 partialMetrics，由页面标注。"""
    totals, partial = {}, []
    for key in PUBLIC_METRICS:
        known = [row[key] for row in rows if row[key] is not None]
        totals[key] = sum(known) if known else None
        if known and len(known) < len(rows):
            partial.append(key)
    totals.update(_ratios(totals))
    health = base._aggregate_inventory_health(rows)
    return {
        **totals, "partialMetrics": partial, "inventoryHealthState": health["inventoryHealthState"],
        "hasStockout": any(row["hasStockout"] for row in rows), "hasReplenishmentNeed": any(row["hasReplenishmentNeed"] for row in rows),
        "stockoutCount": sum(row["hasStockout"] for row in rows), "replenishCount": sum(row["hasReplenishmentNeed"] for row in rows),
    }


def _health_map(groups, state):
    """分组计数与筛选共用京东入仓的健康判断，避免两套口径。"""
    summaries = {key: base._aggregate_inventory_health(rows) for key, rows in groups.items()}
    counts = {candidate: sum(base._matches_health_filter(summary, candidate) for summary in summaries.values()) for candidate in base.HEALTH_FILTER_STATES}
    return counts, {key for key, summary in summaries.items() if base._matches_health_filter(summary, state)}


def _detail(row):
    keys = PUBLIC_METRICS + NATIVE + ("turnoverDays", "availableDays", "previous7dQuantity", "change7dRate", "inventoryHealthState", "hasStockout", "hasReplenishmentNeed")
    return {**{key: row[key] for key in keys}, "warehouseName": row["warehouseName"], "regionName": row["regionName"]}


def _warehouse_rank(entry):
    place = entry["regionName"] or entry["warehouseName"]
    return (
        NETWORK_ORDER.index(entry["networkType"]) if entry["networkType"] in NETWORK_ORDER else len(NETWORK_ORDER), entry["networkType"],
        WAREHOUSE_ORDER.index(place) if place in WAREHOUSE_ORDER else len(WAREHOUSE_ORDER), place, entry["warehouseName"],
    )


def _networks(catalog, rows, cycle):
    """每个仓的汇总；清单内没有明细的仓按0列出，保证每个仓都有监控行。"""
    zero = _metrics({key: 0 for key in QUANTITIES}, cycle)
    members = defaultdict(list)
    for row in rows:
        members[(row["networkType"], row["warehouseName"])].append(row)
    networks = {}
    for entry in sorted(catalog, key=_warehouse_rank):
        own = members.get((entry["networkType"], entry["warehouseName"]), [])
        network = networks.setdefault(entry["networkType"], {"networkType": entry["networkType"], "warehouses": [], "_rows": []})
        network["_rows"].extend(own)
        summary = _aggregate(own or [zero])
        if summary["inventoryHealthState"] == "no_sales" and summary["outbound30dQuantity"]:
            # 仓内只是部分商品无销量，整仓仍有出库，不标为无销量。
            summary["inventoryHealthState"] = next(state for state in base.HEALTH_STATES if state != "no_sales" and any(row["inventoryHealthState"] == state for row in own))
        network["warehouses"].append({
            "key": f"{entry['networkType']}\x1f{entry['warehouseName']}", **entry,
            "productCount": len({(row["shopName"], row["goodsCode"]) for row in own}), **summary})
    return [{**network, "totals": _aggregate(network.pop("_rows") or [zero])} for network in networks.values()]


def _selected_department(filters):
    departments = list(JdLogisticsDepartment.objects.filter(id__startswith=PREFIX).order_by("name", "id")[:100])
    wanted = filters.get("departmentId")
    selected = next((row for row in departments if row.id == wanted), None) if wanted else departments[0] if departments else None
    if wanted and selected is None:
        _error("京东自营供应商不存在", "not_found", 404)
    return departments, selected


def _sort_key(sort):
    order = {state: index for index, state in enumerate(base.HEALTH_STATES)}
    field = {"sales7d": "outbound7dQuantity", "sales30d": "outbound30dQuantity", "available": "availableQuantity", "suggested": "suggestedReplenishmentQuantity"}.get(sort)

    def descending(value):
        return (value is None, -(value or 0))

    def key(item):
        if field:
            return (descending(item[field]), item["key"])
        return (order[item["inventoryHealthState"]], descending(item["outbound30dQuantity"]), item["key"])
    return key


def monitor(filters):
    view, sort, state = filters.get("view", "matrix"), filters.get("sort", "risk"), filters.get("healthState", "all")
    if view not in VIEWS or sort not in SORTS or state not in base.HEALTH_FILTER_STATES:
        _error("视图、排序或库存健康筛选无效")
    departments, department = _selected_department(filters)
    result = {"contractVersion": CONTRACT_VERSION, "departments": [_department(row) for row in departments], "departmentId": department.id if department else "", "view": view, "sort": sort, "healthState": state, "notes": list(COVERAGE_NOTES)}
    facts = JdLogisticsFact.objects.filter(department=department, source_kind=KIND) if department else JdLogisticsFact.objects.none()
    day = facts.aggregate(day=Max("business_date"))["day"]
    if day is None:
        empty = {"shops": [], "warehouses": [], "categories": [], "networkTypes": []}
        return {**result, "hasData": False, "snapshot": None, "options": empty, "healthCounts": base._health_counts(), "totals": _aggregate([]), "productCount": 0, "warehouseCount": 0, "networks": [], "items": [], "total": 0, "page": 1, "pageSize": filters.get("pageSize", 25)}
    data = list(facts.filter(business_date=day).values_list("data", flat=True)[:MAX_ROWS + 1])
    batch = JdLogisticsBatch.objects.filter(department=department, source_kind=KIND, range_start=day, status="imported").order_by("-scope_revision").first()
    options = {name: sorted({row[key] for row in data if row[key]}) for name, key in (("shops", "shopName"), ("categories", "category3"), ("networkTypes", "networkType"))}
    catalog = sorted((entry for entry in (batch.identity_evidence["warehouses"] if batch else [])
                      if not filters.get("networkType") or entry["networkType"] == filters["networkType"]), key=_warehouse_rank)
    options["warehouses"] = list(dict.fromkeys(entry["warehouseName"] for entry in catalog))
    catalog = [entry for entry in catalog if not filters.get("warehouseName") or entry["warehouseName"] == filters["warehouseName"]]
    term = (filters.get("q") or "").casefold()
    rows = [
        {**{key: row[key] for key in TEXTS}, **_metrics(row, department.replenishment_cycle_days)} for row in data
        if (not filters.get("shopName") or row["shopName"] == filters["shopName"])
        and (not filters.get("warehouseName") or row["warehouseName"] == filters["warehouseName"])
        and (not filters.get("networkType") or row["networkType"] == filters["networkType"])
        and (not filters.get("category") or row["category3"] == filters["category"])
        and (not term or term in row["goodsCode"].casefold() or term in row["goodsName"].casefold())
    ]
    by_product = defaultdict(list)
    for row in rows:
        by_product[(row["shopName"], row["goodsCode"])].append(row)
    # 健康筛选始终按商品判断：先选出商品并保留其全部配送中心，再汇总或切换视图。
    counts, selected = _health_map(by_product, state)
    by_product = {key: members for key, members in by_product.items() if key in selected}
    rows = [row for members in by_product.values() for row in members]
    networks = _networks(catalog, rows, department.replenishment_cycle_days)
    items = []
    if view != "warehouse":
        for (shop, goods), members in by_product.items():
            first = members[0]
            items.append({"key": f"{shop}\x1f{goods}", "goodsCode": goods, "goodsName": first["goodsName"], "shopName": shop, "brand": first["brand"], "category": first["category3"], "networkType": first["networkType"], "sellOutOnly": first["sellOutOnly"] == "是", "listingStatus": first["listingStatus"], "warehouseCount": len(members), **_aggregate(members), "_members": members})
    else:
        items = [warehouse for network in networks for warehouse in network["warehouses"]]
    items.sort(key=_sort_key(sort))
    if view == "matrix":
        networks_rank = {network["networkType"]: index for index, network in enumerate(networks)}
        items.sort(key=lambda item: networks_rank.get(item["networkType"], len(networks_rank)))
    page = base._page(items, filters)
    for item in page["items"]:
        members = item.pop("_members", None)
        if members is not None:
            members.sort(key=lambda row: (row["outbound30dQuantity"] is None, -(row["outbound30dQuantity"] or 0), row["warehouseName"]))
            item["warehouses"] = [_detail(row) for row in members]
    return {
        **result, "hasData": True, "snapshot": _batch(batch) if batch else None, "options": options, "healthCounts": counts,
        "totals": _aggregate(rows or [_metrics({key: 0 for key in QUANTITIES}, department.replenishment_cycle_days)]), "productCount": len(by_product), "warehouseCount": len(catalog), "networks": networks if view == "matrix" else [], **page,
    }


def _json_int(field):
    # SQLite JSON1 的 KT 对 JSON null 返回字符串 'null'，PostgreSQL JSONB 返回 SQL NULL；
    # 双层 NullIf 统一把空串与字符串 'null' 转为 SQL NULL，保证两端 Cast/Count/Sum 语义一致。
    return Cast(
        NullIf(NullIf(KT(f"data__{field}"), Value("")), Value("null")),
        output_field=BigIntegerField(),
    )


def trend(filters):
    """近30个数据日的库存与日出库；缺少导入的日期不补值。"""
    _departments, department = _selected_department(filters)
    if department is None:
        return {"contractVersion": CONTRACT_VERSION, "goodsCode": "", "points": [], "truncated": False}
    batches = JdLogisticsBatch.objects.filter(department=department, source_kind=KIND, status="imported")
    latest = batches.aggregate(day=Max("range_start"))["day"]
    if latest is None:
        return {"contractVersion": CONTRACT_VERSION, "goodsCode": "", "points": [], "truncated": False}
    start = latest - timedelta(days=TREND_DAYS - 1)
    keys = ("availableQuantity", "outbound1dQuantity")
    goods = filters.get("goodsCode") or ""
    scoped = {key: filters[key] for key in ("shopName", "networkType") if filters.get(key)}
    days = {}
    if goods or scoped or filters.get("warehouseName"):
        latest_batch_by_day = dict(
            batches.filter(range_start__gte=start, range_start__lte=latest)
            .order_by("scope_revision", "id")
            .values_list("range_start", "id")
        )
        facts = JdLogisticsFact.objects.filter(
            department=department,
            source_kind=KIND,
            business_date__gte=start,
            business_date__lte=latest,
            batch_id__in=list(latest_batch_by_day.values()),
        )
        if goods:
            facts = facts.filter(goods_code=goods)
        if filters.get("warehouseName"):
            facts = facts.filter(warehouse_key="name:" + filters["warehouseName"])
        if filters.get("shopName"):
            facts = facts.filter(data__shopName=filters["shopName"])
        if filters.get("networkType"):
            facts = facts.filter(data__networkType=filters["networkType"])
        avail_expr = _json_int("availableQuantity")
        out_expr = _json_int("outbound1dQuantity")
        aggregated = (
            facts.values("business_date")
            .annotate(
                avail_sum=Sum(avail_expr),
                avail_cnt=Count(avail_expr),
                out_sum=Sum(out_expr),
                out_cnt=Count(out_expr),
            )
            .order_by("business_date")
        )
        for row in aggregated:
            days[row["business_date"]] = {
                "availableQuantity": int(row["avail_sum"] or 0) if row["avail_cnt"] else None,
                "outbound1dQuantity": int(row["out_sum"] or 0) if row["out_cnt"] else None,
            }
    else:
        # 同日多次导入时后写入的有效批次覆盖前一批。
        for day, evidence in (
            batches.filter(range_start__gte=start, range_start__lte=latest)
            .order_by("scope_revision", "id")
            .values_list("range_start", "identity_evidence")
        ):
            days[day] = {key: evidence["totals"].get(key) for key in keys}
    return {
        "contractVersion": CONTRACT_VERSION,
        "goodsCode": goods,
        "points": [{"date": day.isoformat(), **days[day]} for day in sorted(days)],
        "truncated": False,
    }


def batches(filters):
    query = JdLogisticsBatch.objects.filter(source_kind=KIND)
    if filters.get("departmentId"):
        query = query.filter(department_id=filters["departmentId"])
    if filters.get("batchId"):
        query = query.filter(id=filters["batchId"])
    page, size = filters.get("page", 1), filters.get("pageSize", 25)
    return {"contractVersion": CONTRACT_VERSION, "items": [_batch(row) for row in query.order_by("-created_at", "-id")[(page - 1) * size:page * size]], "total": query.count(), "page": page, "pageSize": size}


def purchase_orders(filters):
    departments, department = _selected_department(filters)
    notes = [
        "来源：京东 VC 采购单管理「采购订单明细导出（非图书）」，一行严格对应一个（采购单号 × 商品编号），不按采购单号合并去重。",
        "订购时间与入库时间、采购数量与实收数量分开展示；未到货差异 = 采购数量 − 实收数量。",
    ]
    base_res = {
        "contractVersion": CONTRACT_VERSION,
        "departments": [_department(row) for row in departments],
        "departmentId": department.id if department else "",
        "notes": notes,
    }
    if department is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"statuses": [], "dcs": []},
            "summary": {
                "poCount": 0, "lineCount": 0, "totalPurchaseQty": 0, "totalReceivedQty": 0,
                "pendingQty": 0, "diffLineCount": 0, "totalPurchaseAmountCents": 0, "totalReceivedAmountCents": 0,
            },
            "items": [],
            "total": 0,
            "page": 1,
            "pageSize": filters.get("pageSize", 25),
        }
    batch = JdLogisticsBatch.objects.filter(
        department=department, source_kind=PO_KIND, status="imported"
    ).order_by("-scope_revision").first()
    if batch is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"statuses": [], "dcs": []},
            "summary": {
                "poCount": 0, "lineCount": 0, "totalPurchaseQty": 0, "totalReceivedQty": 0,
                "pendingQty": 0, "diffLineCount": 0, "totalPurchaseAmountCents": 0, "totalReceivedAmountCents": 0,
            },
            "items": [],
            "total": 0,
            "page": 1,
            "pageSize": filters.get("pageSize", 25),
        }
    all_rows = list(
        JdLogisticsFact.objects.filter(department=department, source_kind=PO_KIND, batch=batch).values_list("data", flat=True)[: MAX_PO_ROWS + 1]
    )
    options = {
        "statuses": sorted({r.get("orderStatus", "") for r in all_rows if r.get("orderStatus")}),
        "dcs": sorted({r.get("dcName", "") for r in all_rows if r.get("dcName")}),
    }
    q = (filters.get("q") or "").casefold()
    status_filter = filters.get("orderStatus") or ""
    dc_filter = filters.get("dcName") or ""
    diff_only = (filters.get("diffOnly") or "").lower() in {"1", "true", "yes"}
    matched = []
    for r in all_rows:
        if status_filter and r.get("orderStatus") != status_filter:
            continue
        if dc_filter and r.get("dcName") != dc_filter:
            continue
        pqty = int(r.get("purchaseQty") or 0)
        rqty = int(r.get("receivedQty") or 0)
        if diff_only and rqty >= pqty:
            continue
        if q:
            hay = " ".join(str(r.get(k) or "") for k in ("poId", "skuId", "skuName", "vendorSkuId", "model", "dcName", "storeName")).casefold()
            if q not in hay:
                continue
        matched.append({**r, "diffQty": pqty - rqty})
    matched.sort(key=lambda r: (str(r.get("orderTime") or ""), str(r.get("poId") or ""), str(r.get("skuId") or "")), reverse=True)
    summary = {
        "poCount": len({r.get("poId") for r in matched if r.get("poId")}),
        "lineCount": len(matched),
        "totalPurchaseQty": sum(int(r.get("purchaseQty") or 0) for r in matched),
        "totalReceivedQty": sum(int(r.get("receivedQty") or 0) for r in matched),
        "pendingQty": sum(max(0, int(r.get("purchaseQty") or 0) - int(r.get("receivedQty") or 0)) for r in matched),
        "diffLineCount": sum(1 for r in matched if int(r.get("receivedQty") or 0) < int(r.get("purchaseQty") or 0)),
        "totalPurchaseAmountCents": sum(int(r.get("purchaseAmountCents") or 0) for r in matched),
        "totalReceivedAmountCents": sum(int(r.get("receivedAmountCents") or 0) for r in matched),
    }
    page = base._page(matched, filters)
    return {
        **base_res,
        "hasData": True,
        "snapshot": {
            "batchId": batch.id,
            "supplierName": batch.identity_evidence.get("supplierName", department.name),
            "rangeStart": batch.range_start.isoformat(),
            "rangeEnd": batch.range_end.isoformat(),
            "collectedAt": batch.collected_at.isoformat(),
            "rowCount": batch.row_count,
            "poCount": int(batch.identity_evidence.get("poCount") or 0),
            "fileName": batch.file_name,
        },
        "options": options,
        "summary": summary,
        **page,
    }


def reconciliation(filters):
    departments, department = _selected_department(filters)
    notes = [
        "来源：京东 VC 财务应付账「自营对账列表」，一行严格对应一张业务单据（采购、退货、返利、折扣补偿、TC运费等分类型保留）。",
        "严格保留金额正负号，绝不取绝对值；费用单可能无采购单号，不按空采购单号关联；结算/核销状态不等于银行实际到账。",
    ]
    base_res = {
        "contractVersion": CONTRACT_VERSION,
        "departments": [_department(row) for row in departments],
        "departmentId": department.id if department else "",
        "notes": notes,
    }
    empty_summary = {
        "docCount": 0, "netAmountCents": 0, "positiveAmountCents": 0, "negativeAmountCents": 0,
        "positiveCount": 0, "negativeCount": 0, "unsettledCount": 0, "unsettledAmountCents": 0,
        "unverifiedCount": 0, "byType": [],
    }
    if department is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"rootTypes": [], "settlementStates": [], "confirmStatuses": [], "verifyStatuses": []},
            "summary": empty_summary,
            "items": [],
            "total": 0,
            "page": 1,
            "pageSize": filters.get("pageSize", 25),
        }
    batch = JdLogisticsBatch.objects.filter(
        department=department, source_kind=RECON_KIND, status="imported"
    ).order_by("-scope_revision").first()
    if batch is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"rootTypes": [], "settlementStates": [], "confirmStatuses": [], "verifyStatuses": []},
            "summary": empty_summary,
            "items": [],
            "total": 0,
            "page": 1,
            "pageSize": filters.get("pageSize", 25),
        }
    all_rows = list(
        JdLogisticsFact.objects.filter(department=department, source_kind=RECON_KIND, batch=batch).values_list("data", flat=True)[: MAX_RECON_ROWS + 1]
    )
    options = {
        "rootTypes": sorted({r.get("rootType", "") for r in all_rows if r.get("rootType")}),
        "settlementStates": sorted({r.get("settlementState", "") for r in all_rows if r.get("settlementState")}),
        "confirmStatuses": sorted({r.get("confirmStatus", "") for r in all_rows if r.get("confirmStatus")}),
        "verifyStatuses": sorted({r.get("verifyStatus", "") for r in all_rows if r.get("verifyStatus")}),
    }
    q = (filters.get("q") or "").casefold()
    root_type = filters.get("rootType") or ""
    settle_state = filters.get("settlementState") or ""
    confirm_status = filters.get("confirmStatus") or ""
    verify_status = filters.get("verifyStatus") or ""
    matched = []
    for r in all_rows:
        if root_type and r.get("rootType") != root_type:
            continue
        if settle_state and r.get("settlementState") != settle_state:
            continue
        if confirm_status and r.get("confirmStatus") != confirm_status:
            continue
        if verify_status and r.get("verifyStatus") != verify_status:
            continue
        if q:
            hay = " ".join(str(r.get(k) or "") for k in ("docId", "docCode", "purchaseNumber", "settlementId", "rootType", "subType", "departmentName", "ouName")).casefold()
            if q not in hay:
                continue
        matched.append(r)
    matched.sort(key=lambda r: (str(r.get("bizDate") or ""), str(r.get("docId") or "")), reverse=True)
    by_type_map = {}
    net_cents = pos_cents = neg_cents = pos_cnt = neg_cnt = unsettled_cnt = unsettled_cents = unverified_cnt = 0
    for r in matched:
        amt = int(r.get("amountCents") or 0)
        net_cents += amt
        if amt >= 0:
            pos_cents += amt
            pos_cnt += 1
        else:
            neg_cents += amt
            neg_cnt += 1
        if "未结算" in str(r.get("settlementState") or ""):
            unsettled_cnt += 1
            unsettled_cents += amt
        if "未核销" in str(r.get("verifyStatus") or ""):
            unverified_cnt += 1
        t = str(r.get("rootType") or "未分类")
        entry = by_type_map.setdefault(t, {"rootType": t, "count": 0, "netAmountCents": 0})
        entry["count"] += 1
        entry["netAmountCents"] += amt
    by_type = sorted(by_type_map.values(), key=lambda x: (-abs(x["netAmountCents"]), x["rootType"]))
    page = base._page(matched, filters)
    return {
        **base_res,
        "hasData": True,
        "snapshot": {
            "batchId": batch.id,
            "supplierName": batch.identity_evidence.get("supplierName", department.name),
            "rangeStart": batch.range_start.isoformat(),
            "rangeEnd": batch.range_end.isoformat(),
            "collectedAt": batch.collected_at.isoformat(),
            "rowCount": batch.row_count,
            "listAmountCents": batch.identity_evidence.get("listAmountCents"),
            "fileName": batch.file_name,
        },
        "options": options,
        "summary": {
            "docCount": len(matched),
            "netAmountCents": net_cents,
            "positiveAmountCents": pos_cents,
            "negativeAmountCents": neg_cents,
            "positiveCount": pos_cnt,
            "negativeCount": neg_cnt,
            "unsettledCount": unsettled_cnt,
            "unsettledAmountCents": unsettled_cents,
            "unverifiedCount": unverified_cnt,
            "byType": by_type,
        },
        **page,
    }


def _is_recon_logistics_row(row):
    text = f"{row.get('rootType', '')} {row.get('subType', '')}"
    return any(kw in text for kw in RECON_LOGISTICS_KEYWORDS)


def _cross_check_logistics_with_recon(bill_rows, recon_rows):
    """Cross-check self_operated_logistics_bill rows against self_operated_recon rows.

    Uses strict non-empty document/PO keys (never matches empty strings) and preserves
    exact signed amounts on both sides.
    """
    recon_by_po = defaultdict(list)
    recon_by_code = defaultdict(list)
    logistics_recon_rows = []
    for r in recon_rows:
        po = str(r.get("purchaseNumber") or "").strip()
        code = str(r.get("docCode") or "").strip()
        settle_id = str(r.get("settlementId") or "").strip()
        doc_id = str(r.get("docId") or "").strip()
        if po:
            recon_by_po[po].append(r)
        if code:
            recon_by_code[code].append(r)
        if settle_id:
            recon_by_code[settle_id].append(r)
        if doc_id:
            recon_by_code[doc_id].append(r)
        if _is_recon_logistics_row(r):
            logistics_recon_rows.append(r)

    matched_pairs = []
    matched_recon_ids = set()
    unmatched_bills = []
    for b in bill_rows:
        po_no = str(b.get("poNo") or "").strip()
        doc_no = str(b.get("docNo") or "").strip()
        bill_no = str(b.get("billNo") or "").strip()
        candidates = []
        if po_no and po_no in recon_by_po:
            candidates.extend(recon_by_po[po_no])
        if doc_no and doc_no in recon_by_code:
            candidates.extend(recon_by_code[doc_no])
        if bill_no and bill_no in recon_by_code:
            candidates.extend(recon_by_code[bill_no])
        dedup_cands = []
        seen_cid = set()
        for c in candidates:
            cid = str(c.get("docId") or "")
            if cid and cid not in seen_cid:
                seen_cid.add(cid)
                dedup_cands.append(c)
        if dedup_cands:
            recon_sum = sum(int(c.get("amountCents") or 0) for c in dedup_cands)
            bill_settle = int(b.get("settleAmountCents") or 0)
            for c in dedup_cands:
                matched_recon_ids.add(str(c.get("docId") or ""))
            matched_pairs.append({
                "billingKey": b.get("billingKey", ""),
                "billType": b.get("billType", ""),
                "billTypeLabel": b.get("billTypeLabel", ""),
                "billNo": bill_no,
                "poNo": po_no,
                "docNo": doc_no,
                "billSettleAmountCents": bill_settle,
                "reconDocIds": [str(c.get("docId") or "") for c in dedup_cands],
                "reconAmountCents": recon_sum,
                "offsetSumCents": bill_settle + recon_sum,
            })
        else:
            unmatched_bills.append(b)

    unmatched_recon = [r for r in logistics_recon_rows if str(r.get("docId") or "") not in matched_recon_ids]
    bill_net = sum(int(b.get("settleAmountCents") or 0) for b in bill_rows)
    recon_net = sum(int(r.get("amountCents") or 0) for r in logistics_recon_rows)
    return {
        "billCount": len(bill_rows),
        "reconLogisticsDocCount": len(logistics_recon_rows),
        "matchedCount": len(matched_pairs),
        "unmatchedBillCount": len(unmatched_bills),
        "unmatchedReconCount": len(unmatched_recon),
        "billNetSettleAmountCents": bill_net,
        "reconNetAmountCents": recon_net,
        "offsetSumCents": bill_net + recon_net,
        "matchedPairs": matched_pairs[:200],
        "unmatchedBillsSample": [
            {"billingKey": b.get("billingKey", ""), "billType": b.get("billType", ""), "billNo": b.get("billNo", ""), "poNo": b.get("poNo", ""), "settleAmountCents": int(b.get("settleAmountCents") or 0)}
            for b in unmatched_bills[:50]
        ],
        "unmatchedReconSample": [
            {"docId": r.get("docId", ""), "rootType": r.get("rootType", ""), "purchaseNumber": r.get("purchaseNumber", ""), "amountCents": int(r.get("amountCents") or 0)}
            for r in unmatched_recon[:50]
        ],
    }


def logistics_bills(filters):
    departments, department = _selected_department(filters)
    notes = [
        "来源：京东自营 7 类京东物流账单（运输转运费-中小件/大件、TC增值-中小件、运输费-大件配送/备件、仓储服务费-备件、收派服务费），严格隔离在 POP SOURCE_KINDS 之外。",
        "按账单费用标识去重；严格保留结算/调整金额正负号，不取绝对值，并支持与 VC 自营对账单（self_operated_recon）交叉核对。",
    ]
    base_res = {
        "contractVersion": CONTRACT_VERSION,
        "departments": [_department(row) for row in departments],
        "departmentId": department.id if department else "",
        "billTypeOptions": [{"value": code, "label": label} for code, label in LOGISTICS_BILL_TYPES],
        "notes": notes,
    }
    empty_summary = {
        "billCount": 0, "netSettleAmountCents": 0, "originalAmountCents": 0,
        "discountAmountCents": 0, "adjustAmountCents": 0,
        "positiveAmountCents": 0, "negativeAmountCents": 0,
        "positiveCount": 0, "negativeCount": 0, "byBillType": [],
    }
    if department is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"billTypes": [], "feeTypes": []},
            "summary": empty_summary,
            "reconciliation": _cross_check_logistics_with_recon([], []),
            "items": [], "total": 0, "page": 1, "pageSize": filters.get("pageSize", 25),
        }
    batch = JdLogisticsBatch.objects.filter(
        department=department, source_kind=LOGISTICS_BILL_KIND, status="imported"
    ).order_by("-scope_revision").first()
    if batch is None:
        return {
            **base_res,
            "hasData": False,
            "snapshot": None,
            "options": {"billTypes": [], "feeTypes": []},
            "summary": empty_summary,
            "reconciliation": _cross_check_logistics_with_recon([], []),
            "items": [], "total": 0, "page": 1, "pageSize": filters.get("pageSize", 25),
        }
    all_rows = list(
        JdLogisticsFact.objects.filter(
            department=department, source_kind=LOGISTICS_BILL_KIND
        ).values_list("data", flat=True)[: MAX_LOGISTICS_BILL_ROWS + 1]
    )
    recon_batch = JdLogisticsBatch.objects.filter(
        department=department, source_kind=RECON_KIND, status="imported"
    ).order_by("-scope_revision").first()
    recon_rows = (
        list(
            JdLogisticsFact.objects.filter(
                department=department, source_kind=RECON_KIND, batch=recon_batch
            ).values_list("data", flat=True)[: MAX_RECON_ROWS + 1]
        )
        if recon_batch
        else []
    )
    options = {
        "billTypes": sorted({r.get("billType", "") for r in all_rows if r.get("billType")}),
        "feeTypes": sorted({r.get("feeType", "") for r in all_rows if r.get("feeType")}),
    }
    bill_type_filter = normalize_logistics_bill_type(filters["billType"]) if filters.get("billType") else ""
    fee_type_filter = filters.get("feeType") or ""
    bill_no_filter = filters.get("billNo") or ""
    po_no_filter = filters.get("poNo") or ""
    q = (filters.get("q") or "").casefold()

    matched = []
    for r in all_rows:
        if bill_type_filter and r.get("billType") != bill_type_filter:
            continue
        if fee_type_filter and r.get("feeType") != fee_type_filter:
            continue
        if bill_no_filter and r.get("billNo") != bill_no_filter:
            continue
        if po_no_filter and r.get("poNo") != po_no_filter:
            continue
        if q:
            hay = " ".join(str(r.get(k) or "") for k in (
                "billNo", "feeId", "bizNo", "waybillNo", "poNo", "docNo", "productCode", "productName", "feeType", "billTypeLabel"
            )).casefold()
            if q not in hay:
                continue
        matched.append(r)

    matched.sort(key=lambda r: (str(r.get("bizDate") or ""), str(r.get("billNo") or ""), str(r.get("billingKey") or "")), reverse=True)
    by_type_map = {}
    net_settle = orig_sum = disc_sum = adj_sum = pos_cents = neg_cents = pos_cnt = neg_cnt = 0
    for r in matched:
        settle = int(r.get("settleAmountCents") or 0)
        net_settle += settle
        orig_sum += int(r.get("originalAmountCents") or 0)
        disc_sum += int(r.get("discountAmountCents") or 0)
        adj_sum += int(r.get("adjustAmountCents") or 0)
        if settle >= 0:
            pos_cents += settle
            pos_cnt += 1
        else:
            neg_cents += settle
            neg_cnt += 1
        bt = str(r.get("billType") or "")
        entry = by_type_map.setdefault(bt, {"billType": bt, "billTypeLabel": LOGISTICS_BILL_TYPE_LABELS.get(bt, bt), "count": 0, "netSettleAmountCents": 0})
        entry["count"] += 1
        entry["netSettleAmountCents"] += settle
    by_bill_type = sorted(by_type_map.values(), key=lambda x: (-abs(x["netSettleAmountCents"]), x["billType"]))
    page = base._page(matched, filters)
    recon_summary = _cross_check_logistics_with_recon(matched, recon_rows)
    return {
        **base_res,
        "hasData": True,
        "snapshot": {
            "batchId": batch.id,
            "supplierName": batch.identity_evidence.get("supplierName", department.name),
            "rangeStart": batch.range_start.isoformat(),
            "rangeEnd": batch.range_end.isoformat(),
            "collectedAt": batch.collected_at.isoformat(),
            "rowCount": len(all_rows),
            "batchInsertedCount": int(batch.identity_evidence.get("batchInsertedCount", batch.row_count)),
            "dedupedCount": int(batch.identity_evidence.get("dedupedCount") or 0),
            "fileName": batch.file_name,
        },
        "options": options,
        "summary": {
            "billCount": len(matched),
            "netSettleAmountCents": net_settle,
            "originalAmountCents": orig_sum,
            "discountAmountCents": disc_sum,
            "adjustAmountCents": adj_sum,
            "positiveAmountCents": pos_cents,
            "negativeAmountCents": neg_cents,
            "positiveCount": pos_cnt,
            "negativeCount": neg_cnt,
            "byBillType": by_bill_type,
        },
        "reconciliation": recon_summary,
        **page,
    }


def logistics_reconciliation(filters):
    result = logistics_bills(filters)
    return {
        "contractVersion": CONTRACT_VERSION,
        "departmentId": result["departmentId"],
        "hasData": result["hasData"],
        "reconciliation": result["reconciliation"],
    }


def product_master(filters):
    departments, department = _selected_department(filters)
    base_res = {
        "contractVersion": CONTRACT_VERSION,
        "departments": [_department(row) for row in departments],
        "departmentId": department.id if department else "",
    }
    if department is None:
        return {**base_res, "hasData": False, "snapshot": None, "items": [], "total": 0, "page": 1, "pageSize": filters.get("pageSize", 25)}
    batch = JdLogisticsBatch.objects.filter(
        department=department, source_kind=PRODUCT_MASTER_KIND, status="imported"
    ).order_by("-scope_revision").first()
    if batch is None:
        return {**base_res, "hasData": False, "snapshot": None, "items": [], "total": 0, "page": 1, "pageSize": filters.get("pageSize", 25)}
    all_rows = list(
        JdLogisticsFact.objects.filter(department=department, source_kind=PRODUCT_MASTER_KIND, batch=batch)
        .values_list("data", flat=True)[: MAX_PRODUCT_MASTER_ROWS + 1]
    )
    q = (filters.get("q") or "").casefold()
    matched = [
        r for r in all_rows
        if not q or q in " ".join(str(r.get(k) or "") for k in ("spuId", "skuId", "productName", "brand", "category")).casefold()
    ]
    matched.sort(key=lambda r: (str(r.get("spuId") or ""), str(r.get("skuId") or "")))
    page = base._page(matched, filters)
    return {
        **base_res,
        "hasData": True,
        "snapshot": {
            "batchId": batch.id,
            "supplierName": batch.identity_evidence.get("supplierName", department.name),
            "snapshotDate": batch.range_start.isoformat(),
            "rowCount": batch.row_count,
            "spuCount": int(batch.identity_evidence.get("spuCount") or 0),
            "fileName": batch.file_name,
        },
        **page,
    }


def read(operation, filters):
    handler = {
        "monitor": monitor,
        "trend": trend,
        "batches": batches,
        "purchase_orders": purchase_orders,
        "reconciliation": reconciliation,
        "logistics_bills": logistics_bills,
        "logistics_reconciliation": logistics_reconciliation,
        "product_master": product_master,
    }.get(operation)
    if handler is None:
        _error("读取操作无效")
    return handler(filters)
