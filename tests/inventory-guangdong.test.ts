import test from "node:test";
import assert from "node:assert/strict";
import * as XLSX from "xlsx";
import { monitorWorkbook, parseWatchGrid, parseWatchPaste, parseWatchWorkbook, watchTemplateWorkbook, watchWorkbook, workbookBytes } from "../lib/inventory/guangdong-workbook";
import { createDjangoInventoryService, INVENTORY_GUANGDONG_PATH } from "../lib/django/inventory-service";

test("广东清单保留前导零、状态、备注及公式文本，导出可回导", () => {
  const rows = [{ productCode: "00123", active: false, notes: "=HYPERLINK(\"https://example.invalid\")" }];
  const bytes = watchWorkbook(rows);
  assert.deepEqual(parseWatchWorkbook(new Uint8Array(bytes).buffer), rows);
  const sheet = XLSX.read(bytes, { type: "array" }).Sheets["广东监控清单"];
  assert.equal(sheet.A2.t, "s"); assert.equal(sheet.C2.t, "s"); assert.equal(sheet.C2.f, undefined);
});

test("广东多行粘贴支持单列及完整表头，不猜测无效状态或数字编码", () => {
  assert.deepEqual(parseWatchPaste("00123\n00567"), [{ productCode: "00123", active: true, notes: "" }, { productCode: "00567", active: true, notes: "" }]);
  assert.equal(parseWatchPaste("货品编码\t监控状态\t备注\n00123\t暂停\t夏季")[0].active, false);
  assert.throws(() => parseWatchGrid([["货品编码", "监控状态", "备注"], [123, "启用", ""]]), /文本/);
  assert.throws(() => parseWatchPaste("00123\t未知\t"), /状态/);
  assert.throws(() => parseWatchGrid([["编码", "监控状态", "备注"], ["123", "", ""]]), /表头/);
});

test("广东文件拒绝公式、多表、超限与空集合", () => {
  const book = XLSX.utils.book_new(); const sheet = XLSX.utils.aoa_to_sheet([["货品编码", "监控状态", "备注"], ["P", "启用", ""]]);
  sheet.A2.f = 'TEXT(123,"00000")'; XLSX.utils.book_append_sheet(book, sheet, "清单");
  assert.throws(() => parseWatchWorkbook(XLSX.write(book, { type: "array", bookType: "xlsx" })), /公式/);
  assert.throws(() => parseWatchWorkbook(new Uint8Array(workbookBytes([{ name: "a", rows: [["a"]] }, { name: "b", rows: [["b"]] }])).buffer), /一个工作表/);
  assert.throws(() => parseWatchPaste(Array.from({ length: 5001 }, (_, i) => String(i)).join("\n")), /5000/);
  assert.throws(() => parseWatchWorkbook(new Uint8Array(watchWorkbook([])).buffer), /1–5000/);
});

test("广东监控导出使用7/15/30、销售周转、生产安全与备货字段并删除明细成本", () => {
  const bytes = monitorWorkbook({
    version: "1/sales:1",
    hasInventory: true,
    watchCount: 1,
    sync: { inventoryAsOf: "2026-09-09", inventoryAgeAsOf: "2026-09-08", salesThrough: "2026-09-09", latestInventoryBatchId: "stock", inventoryStale: false },
    selfOperated: { businessDate: "2026-09-08", mappingDate: "2026-09-09", skuCount: 2, linkedSkuCount: 1, unmatchedSkuCount: 1, unmatchedSkus: [{ goodsCode: "100353810898", goodsName: "切菜机", selfOperatedStockQuantity: 0, selfOperatedInTransitQuantity: 12, selfOperatedOutbound7dQuantity: 4, selfOperatedOutbound14dQuantity: 7, selfOperatedOutbound30dQuantity: null }] },
    filters: { brands: [], categories: [], suppliers: [] },
    metrics: { itemCount: 1, availableQuantity: 10, inTransitQuantity: 0, knownStockValueCents: 5000, missingCostCount: 0, missingStockCount: 0 },
    distribution: [], pagination: { page: 1, pageSize: 50, total: 1, totalPages: 1 }, disclosures: [],
    items: [{ productCode: "SKU-1", productName: "商品", specification: "白色", brand: "", category: "", supplier: "工厂", supplierSource: "ERP档案", warehouse: "广东仓", notes: "", availableQuantity: 10, inTransitQuantity: 0, inventoryAgeDays: 20, unitCostCents: 500, knownStockValueCents: 5000, costMissing: false, outbound7dQuantity: 7, outbound15dQuantity: 15, outbound30dQuantity: 30, tmallStockQuantity: 25, tmallOutbound7dQuantity: 2, tmallOutbound15dQuantity: 5, tmallOutbound30dQuantity: 9, jdStockQuantity: 55, jdOutbound7dQuantity: 3, jdOutbound15dQuantity: 6, jdOutbound30dQuantity: 12, selfOperatedStockQuantity: 17, selfOperatedInTransitQuantity: 9, selfOperatedOutbound7dQuantity: 7, selfOperatedOutbound14dQuantity: 8, selfOperatedOutbound30dQuantity: 21, selfOperatedSkus: ["100253081407"], allStockQuantity: 300, allInTransitQuantity: 40, allOutbound7dQuantity: 30, allOutbound15dQuantity: 60, allOutbound30dQuantity: 120, leadDays: 10, bufferDays: 7, supplierLeadDays: 10, supplierBufferDays: 7, leadDaysOverride: null, bufferDaysOverride: null, cycleSource: "供应商设置", inventoryStale: false, replenishmentQuantity: 25, replenishmentRemainingQuantity: -5, replenishmentStockIncreaseQuantity: 30, replenishmentRemainingReason: "", latestReplenishmentOrderDate: "2026-09-08", operatorName: "运营甲", operatorNameOverride: null, planOperatorName: "运营甲", operatorNameSource: "最新备货计划", buyer: "采购甲", buyerOverride: null, planBuyer: "采购甲", buyerSource: "最新备货计划", turnoverDays: 10, latestOrderDate: "2026-09-09", risk: "urgent", riskLabel: "紧急补货", riskReasons: ["销售周转不超过生产周期"], autoRisk: "urgent", autoRiskLabel: "紧急补货", autoRiskReasons: ["销售周转不超过生产周期"], riskOverride: null, riskReasonOverride: null, riskSource: "系统判定", statusTag: "紧急", statusTagCode: "urgent", replenished: false }],
  });
  const book = XLSX.read(bytes, { type: "array" });
  const rows = XLSX.utils.sheet_to_json<unknown[]>(book.Sheets["广东入仓监控"], { header: 1, defval: "" });
  assert.deepEqual(rows[0], ["货品编码", "货品名称", "规格编码", "规格", "品牌", "品类", "供应商", "供应商来源", "运营负责人", "采购负责人", "仓库", "可用库存", "在途", "7日出库", "15日出库", "30日出库", "销售周转天数", "库龄天数", "天猫仓总库存", "天猫仓7日销量", "天猫仓15日销量", "天猫仓30日销量", "京东仓总库存", "京东仓7日销量", "京东仓15日销量", "京东仓30日销量", "京东自营库存", "京东自营在途", "京东自营7日出库", "京东自营14日出库", "京东自营30日出库", "京东自营商品编号", "全仓库存", "全仓在途", "全仓7日销量", "全仓15日销量", "全仓30日销量", "生产周期天", "安全天数", "建议下单日期", "备货数量", "下单剩余库存", "下单后累计增库", "核算说明", "最新下单日期", "风险", "风险原因", "备注", "状态标注"]);
  assert.equal(rows[0].includes("成本元"), false);
  assert.equal(rows[0].includes("已覆盖货值元"), false);
  assert.equal(rows[1][8], "运营甲");
  assert.equal(rows[1][9], "采购甲");
  assert.equal(rows[1][14], 15);
  assert.deepEqual(rows[1].slice(26, 32), [17, 9, 7, 8, 21, "100253081407"]);
  assert.deepEqual(rows[1].slice(32, 34), [300, 40]);
  assert.deepEqual(rows[1].slice(34, 37), [30, 60, 120]);
  assert.deepEqual(rows[1].slice(18, 26), [25, 2, 5, 9, 55, 3, 6, 12]);
  const notes = XLSX.utils.sheet_to_json<unknown[]>(book.Sheets["统计说明"], { header: 1, defval: "" });
  assert.ok(notes.some((row) => row[0] === "京东自营截止" && row[1] === "2026-09-08"));
  assert.ok(notes.some((row) => row[0] === "京东自营未对应商品" && String(row[1]) === "100353810898 切菜机；库存 0，在途 12，30日出库 —"));
  assert.equal(rows[1][40], 25);
  assert.equal(rows[1][41], -5);
  assert.equal(rows[1][42], 30);
  assert.equal(rows[1][48], "紧急");
});

test("广东网关允许有界reader读取，拒绝向reader提交清单写入", async () => {
  const service = createDjangoInventoryService({ readerBaseUrl: "http://127.0.0.1:8051", writerBaseUrl: "http://127.0.0.1:8052", internalSecret: "gd-local-isolated-signing-0123456789abcdef" });
  const principal = { email: "test@example.invalid", displayName: "Test", role: "admin" as const, scope: null };
  let requests = 0;
  const fetchImpl = async () => { requests++; return Response.json({ items: [] }, { headers: { "x-inventory-data-revision": "1:abcdef123456" } }); };
  await service.requestJson(principal, { method: "GET", path: INVENTORY_GUANGDONG_PATH, service: "reader" }, { fetchImpl });
  await service.requestJson(principal, { method: "GET", path: INVENTORY_GUANGDONG_PATH + "/category-rules", service: "reader" }, { fetchImpl });
  await service.requestJson(principal, { method: "PATCH", path: INVENTORY_GUANGDONG_PATH + "/category-rules", service: "writer", payload: {} }, { fetchImpl });
  await assert.rejects(() => service.requestJson(principal, { method: "POST", path: INVENTORY_GUANGDONG_PATH + "/import", service: "reader", payload: {} }, { fetchImpl }));
  await assert.rejects(() => service.requestJson(principal, { method: "PATCH", path: INVENTORY_GUANGDONG_PATH + "/category-rules", service: "reader", payload: {} }, { fetchImpl }));
  assert.equal(requests, 3);
});

test("广东清单新模板与粘贴支持吉客云名称、混合编码名称及四列导入", () => {
  const tpl = XLSX.read(watchTemplateWorkbook(), { type: "array", cellNF: true });
  const tplSheet = tpl.Sheets["广东监控清单"];
  assert.equal(tplSheet.A1.v, "货品编码或名称");
  assert.equal(tplSheet.A2.z, "@");
  assert.deepEqual(
    parseWatchGrid([["货品编码或名称", "监控状态", "备注"], ["00123", "启用", "编码"], ["通用20寸滤芯", "", "按名"]]),
    [{ productInput: "00123", active: true, notes: "编码" }, { productInput: "通用20寸滤芯", active: true, notes: "按名" }],
  );
  assert.deepEqual(
    parseWatchPaste("货品名称\t监控状态\t备注\n通用20寸滤芯\t暂停\t配件"),
    [{ productName: "通用20寸滤芯", active: false, notes: "配件" }],
  );
  assert.deepEqual(
    parseWatchGrid([["货品编码", "货品名称", "监控状态", "备注"], ["", "通用20寸滤芯", "启用", "仅填名称"], ["00123", "志高直饮机", "启用", "双填校验"]]),
    [{ productName: "通用20寸滤芯", active: true, notes: "仅填名称" }, { productCode: "00123", productName: "志高直饮机", active: true, notes: "双填校验" }],
  );
  assert.throws(() => parseWatchGrid([["货品编码", "货品名称", "监控状态", "备注"], ["", "", "启用", ""]]), /不能同时为空/);
});
