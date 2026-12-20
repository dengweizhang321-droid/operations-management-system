"""京东自营（供应商视角）供应链库存与出库监控。

来源固定为商智「供应链库存-商品明细日报表」的「全部纵版」文件，支持 RDC 与配送中心两种粒度。
一个文件对应一个供应商、一个数据日；同一数据日重复导入时整日替换。事实沿用京东物流
来源表（独立 source_kind），补货量和库存健康沿用京东入仓已定口径，不另立公式。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import re
import uuid

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import jd_logistics as base
from .jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact, JdLogisticsScope
from .revisions import bump_revision, revision_value
from .write_requests import lock_active_authority

CONTRACT_VERSION = "jd-self-operated-v1"
KIND = base.SELF_OPERATED_KIND
PO_KIND = "self_operated_po"
RECON_KIND = "self_operated_recon"
PREFIX = base.SELF_OPERATED_PREFIX
MAX_ROWS = 40_000
MAX_PO_ROWS = 30_000
MAX_RECON_ROWS = 30_000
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
        match = re.search(r"(\d{4}-\d{2}-\d{2})", text)
        if match:
            try:
                return datetime.strptime(match.group(1), "%Y-%m-%d").date()
            except ValueError:
                pass
    return fallback


def import_payload(payload, actor):
    op = payload.get("operation")
    try:
        if op == "import_purchase_orders":
            return _import_purchase_orders(payload, actor)
        if op == "import_reconciliation":
            return _import_reconciliation(payload, actor)
        return _import(payload, actor)
    except base.InventoryApiError as error:
        with transaction.atomic():
            lock_active_authority()
            kind = PO_KIND if op == "import_purchase_orders" else RECON_KIND if op == "import_reconciliation" else KIND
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


def trend(filters):
    """近30个数据日的库存与日出库；缺少导入的日期不补值。"""
    _departments, department = _selected_department(filters)
    if department is None:
        return {"contractVersion": CONTRACT_VERSION, "goodsCode": "", "points": []}
    batches = JdLogisticsBatch.objects.filter(department=department, source_kind=KIND, status="imported")
    latest = batches.aggregate(day=Max("range_start"))["day"]
    if latest is None:
        return {"contractVersion": CONTRACT_VERSION, "goodsCode": "", "points": []}
    start = latest - timedelta(days=TREND_DAYS - 1)
    keys = ("availableQuantity", "outbound1dQuantity")
    goods = filters.get("goodsCode") or ""
    scoped = {key: filters[key] for key in ("shopName", "networkType") if filters.get(key)}
    days = {}
    if goods or scoped or filters.get("warehouseName"):
        facts = JdLogisticsFact.objects.filter(department=department, source_kind=KIND, business_date__gte=start)
        if goods:
            facts = facts.filter(goods_code=goods)
        if filters.get("warehouseName"):
            facts = facts.filter(warehouse_key="name:" + filters["warehouseName"])
        members = defaultdict(list)
        for day, data in facts.values_list("business_date", "data")[:MAX_ROWS * 5]:
            if all(data[key] == value for key, value in scoped.items()):
                members[day].append(data)
        for day, rows in members.items():
            days[day] = {key: sum(known) if (known := [row[key] for row in rows if row[key] is not None]) else None for key in keys}
    else:
        # 同日多次导入时后写入的有效批次覆盖前一批。
        for day, evidence in batches.filter(range_start__gte=start).order_by("scope_revision").values_list("range_start", "identity_evidence"):
            days[day] = {key: evidence["totals"].get(key) for key in keys}
    return {"contractVersion": CONTRACT_VERSION, "goodsCode": goods, "points": [{"date": day.isoformat(), **days[day]} for day in sorted(days)]}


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


def read(operation, filters):
    handler = {
        "monitor": monitor,
        "trend": trend,
        "batches": batches,
        "purchase_orders": purchase_orders,
        "reconciliation": reconciliation,
    }.get(operation)
    if handler is None:
        _error("读取操作无效")
    return handler(filters)
