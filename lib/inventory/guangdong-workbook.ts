import * as XLSX from "xlsx";
import { unzipSync } from "fflate";
import type { GuangdongMonitor, GuangdongWatchInputRow, GuangdongWatchRow } from "./guangdong-contract";

export const WATCH_HEADERS = ["货品编码", "监控状态", "备注"];
export const WATCH_TEMPLATE_HEADERS = ["货品编码或名称", "监控状态", "备注"];
const MAX_ROWS = 5000;

type HeaderMode = "code" | "name" | "input" | "both";
const CODE_HEADERS = new Set(["货品编码", "吉客云编码"]);
const NAME_HEADERS = new Set(["货品名称", "吉客云名称"]);
const INPUT_HEADERS = new Set(["货品编码或名称", "编码或名称", "吉客云编码或名称"]);

function detectHeaderMode(headers: string[]): HeaderMode | null {
  if (headers.length === 3 && headers[1] === "监控状态" && headers[2] === "备注") {
    if (CODE_HEADERS.has(headers[0])) return "code";
    if (NAME_HEADERS.has(headers[0])) return "name";
    if (INPUT_HEADERS.has(headers[0])) return "input";
  }
  if (headers.length === 4 && CODE_HEADERS.has(headers[0]) && NAME_HEADERS.has(headers[1]) && headers[2] === "监控状态" && headers[3] === "备注") {
    return "both";
  }
  return null;
}

export function parseWatchGrid(grid: unknown[][]): GuangdongWatchInputRow[] {
  const rows = grid.filter((row) => row.some((cell) => cell !== null && cell !== undefined && String(cell).trim() !== ""));
  if (rows.length < 2 || rows.length > MAX_ROWS + 1) throw new Error("请提供表头及1–5000行数据");
  const headers = rows[0].map((value) => String(value ?? "").trim());
  const mode = detectHeaderMode(headers);
  if (!mode) throw new Error("表头必须依次为：货品编码或名称、监控状态、备注（兼容货品编码/货品名称及四列编码+名称模板）");
  const expectedCols = mode === "both" ? 4 : 3;
  return rows.slice(1).map((row, index) => {
    if (row.length > expectedCols && row.slice(expectedCols).some((cell) => String(cell ?? "").trim())) throw new Error(`第${index + 2}行包含多余字段`);
    if (mode === "both") {
      const rawCode = row[0];
      const rawName = row[1];
      const hasCode = rawCode !== null && rawCode !== undefined && String(rawCode).trim() !== "";
      const hasName = rawName !== null && rawName !== undefined && String(rawName).trim() !== "";
      if (hasCode && typeof rawCode !== "string") throw new Error(`第${index + 2}行货品编码必须为文本；请使用模板以保留前导零`);
      if (hasName && typeof rawName !== "string") throw new Error(`第${index + 2}行货品名称必须为文本`);
      const code = hasCode ? String(rawCode).trim() : "";
      const name = hasName ? String(rawName).trim() : "";
      if (!code && !name) throw new Error(`第${index + 2}行货品编码与货品名称不能同时为空`);
      const state = String(row[2] ?? "").trim();
      if (!["", "启用", "暂停"].includes(state)) throw new Error(`第${index + 2}行监控状态须为启用或暂停`);
      return {
        ...(code ? { productCode: code } : {}),
        ...(name ? { productName: name } : {}),
        active: state !== "暂停",
        notes: String(row[3] ?? "").trim(),
      };
    }
    const first = row[0];
    if (typeof first !== "string" || !first.trim()) throw new Error(`第${index + 2}行货品编码或名称必须为文本；请使用模板以保留前导零`);
    const state = String(row[1] ?? "").trim();
    if (!["", "启用", "暂停"].includes(state)) throw new Error(`第${index + 2}行监控状态须为启用或暂停`);
    const token = first.trim();
    const notes = String(row[2] ?? "").trim();
    if (mode === "name") return { productName: token, active: state !== "暂停", notes };
    if (mode === "input") return { productInput: token, active: state !== "暂停", notes };
    return { productCode: token, active: state !== "暂停", notes };
  });
}

export function parseWatchWorkbook(bytes: ArrayBuffer): GuangdongWatchInputRow[] {
  if (bytes.byteLength > 4 * 1024 * 1024) throw new Error("工作簿不能超过4MiB");
  let expanded = 0; let entries = 0;
  const parts = unzipSync(new Uint8Array(bytes), { filter(file) {
    entries++; expanded += file.originalSize;
    if (entries > 100 || expanded > 16 * 1024 * 1024 || file.originalSize > 8 * 1024 * 1024) throw new Error("工作簿解压内容超过安全上限");
    return true;
  } });
  if (Object.values(parts).reduce((sum, part) => sum + part.byteLength, 0) > 16 * 1024 * 1024) throw new Error("工作簿解压内容超过安全上限");
  const book = XLSX.read(bytes, { type: "array", cellFormula: true, sheetRows: MAX_ROWS + 2 });
  if (book.SheetNames.length !== 1) throw new Error("请上传仅包含一个工作表的清单模板");
  const sheet = book.Sheets[book.SheetNames[0]];
  const range = XLSX.utils.decode_range(sheet["!fullref"] || sheet["!ref"] || "A1");
  if (range.e.r > MAX_ROWS || range.e.c > 3) throw new Error("清单超过5000行或包含模板外的列");
  for (const [key, cell] of Object.entries(sheet)) {
    if (!key.startsWith("!") && cell && typeof cell === "object" && "f" in cell) throw new Error("监控清单不接受公式，请粘贴为文本值");
  }
  return parseWatchGrid(XLSX.utils.sheet_to_json<unknown[]>(sheet, { header: 1, defval: "", raw: true }));
}

export function parseWatchPaste(text: string): GuangdongWatchInputRow[] {
  const lines = text.replace(/^\uFEFF/, "").replace(/\r/g, "").trim().split("\n").map((line) => line.split("\t"));
  const firstHeaders = (lines[0] ?? []).map((cell) => cell.trim());
  if (!detectHeaderMode(firstHeaders)) lines.unshift(WATCH_HEADERS);
  return parseWatchGrid(lines);
}

export function workbookBytes(sheets: Array<{ name: string; rows: Array<Array<string | number | boolean | null>> }>): Uint8Array {
  const book = XLSX.utils.book_new();
  for (const { name, rows } of sheets) {
    const sheet = XLSX.utils.aoa_to_sheet(rows);
    // All strings, including leading =/+/-/@, remain explicit string cells, never formulas.
    for (const [key, cell] of Object.entries(sheet)) {
      if (!key.startsWith("!") && cell && typeof cell === "object" && "v" in cell && typeof cell.v === "string") {
        cell.t = "s"; delete cell.f;
      }
    }
    sheet["!cols"] = (rows[0] ?? []).map((_, index) => ({ wch: index === 0 ? 28 : 20 }));
    if (rows.length > 1) sheet["!autofilter"] = { ref: sheet["!ref"]! };
    XLSX.utils.book_append_sheet(book, sheet, name);
  }
  return XLSX.write(book, { type: "array", bookType: "xlsx" });
}

function emptyTextTemplate(headers: string[]): Uint8Array {
  const bytes = workbookBytes([{ name: "广东监控清单", rows: [headers] }]);
  const book = XLSX.read(bytes, { type: "array" });
  const sheet = book.Sheets[book.SheetNames[0]];
  for (let row = 2; row <= MAX_ROWS + 1; row++) sheet[`A${row}`] = { t: "s", v: "", z: "@" };
  sheet["!ref"] = `A1:C${MAX_ROWS + 1}`;
  return XLSX.write(book, { type: "array", bookType: "xlsx" });
}

export function watchTemplateWorkbook(): Uint8Array {
  return emptyTextTemplate(WATCH_TEMPLATE_HEADERS);
}

export function watchWorkbook(rows: GuangdongWatchRow[]): Uint8Array {
  if (!rows.length) return emptyTextTemplate(WATCH_HEADERS);
  return workbookBytes([{ name: "广东监控清单", rows: [WATCH_HEADERS, ...rows.map((row) => [row.productCode, row.active ? "启用" : "暂停", row.notes])] }]);
}

export function monitorWorkbook(data: GuangdongMonitor): Uint8Array {
  const extraStats: Array<Array<string | number | boolean | null>> = [];
  if (data.categoryRules?.supplementCategories?.length) {
    extraStats.push(["补充品类规则", data.categoryRules.supplementCategories.join("、")]);
  }
  if (data.selfOperated) {
    extraStats.push(["京东自营截止", data.selfOperated.businessDate], ["京东自营未对应商品数", data.selfOperated.unmatchedSkuCount]);
    for (const row of data.selfOperated.unmatchedSkus) {
      extraStats.push(["京东自营未对应商品", `${row.goodsCode} ${row.goodsName}；库存 ${row.selfOperatedStockQuantity ?? "—"}，在途 ${row.selfOperatedInTransitQuantity ?? "—"}，30日出库 ${row.selfOperatedOutbound30dQuantity ?? "—"}`]);
    }
  }
  return workbookBytes([
    { name: "广东入仓监控", rows: [
      ["货品编码", "货品名称", "规格编码", "规格", "品牌", "品类", "供应商", "供应商来源", "运营负责人", "采购负责人", "仓库", "可用库存", "在途", "7日出库", "15日出库", "30日出库", "销售周转天数", "库龄天数", "天猫仓总库存", "天猫仓7日销量", "天猫仓15日销量", "天猫仓30日销量", "京东仓总库存", "京东仓7日销量", "京东仓15日销量", "京东仓30日销量", "京东自营库存", "京东自营在途", "京东自营7日出库", "京东自营14日出库", "京东自营30日出库", "京东自营商品编号", "全仓库存", "全仓在途", "全仓7日销量", "全仓15日销量", "全仓30日销量", "生产周期天", "安全天数", "建议下单日期", "备货数量", "下单剩余库存", "下单后累计增库", "核算说明", "最新下单日期", "风险", "风险原因", "备注", "状态标注"],
      ...data.items.map((r) => [r.productCode, r.productName, r.productCode, r.specification, r.brand, r.category, r.supplier, r.supplierSource, r.operatorName, r.buyer, r.warehouse, r.availableQuantity, r.inTransitQuantity, r.outbound7dQuantity, r.outbound15dQuantity, r.outbound30dQuantity, r.turnoverDays, r.inventoryAgeDays, r.tmallStockQuantity, r.tmallOutbound7dQuantity, r.tmallOutbound15dQuantity, r.tmallOutbound30dQuantity, r.jdStockQuantity, r.jdOutbound7dQuantity, r.jdOutbound15dQuantity, r.jdOutbound30dQuantity, r.selfOperatedStockQuantity, r.selfOperatedInTransitQuantity, r.selfOperatedOutbound7dQuantity, r.selfOperatedOutbound14dQuantity, r.selfOperatedOutbound30dQuantity, (r.selfOperatedSkus ?? []).join("、"), r.allStockQuantity, r.allInTransitQuantity, r.allOutbound7dQuantity, r.allOutbound15dQuantity, r.allOutbound30dQuantity, r.leadDays, r.bufferDays, r.latestOrderDate, r.replenishmentQuantity, r.replenishmentRemainingQuantity, r.replenishmentStockIncreaseQuantity, r.replenishmentRemainingReason, r.latestReplenishmentOrderDate, r.riskLabel, r.riskReasons.join("；"), r.notes, r.statusTag ?? ""]),
    ] },
    { name: "统计说明", rows: [["项目", "内容"], ["库存截止", data.sync.inventoryAsOf], ["库龄截止", data.sync.inventoryAgeAsOf], ["销售截止", data.sync.salesThrough], ["数据版本", data.version], ["缺成本型号数", data.metrics.missingCostCount], ["缺库存型号数", data.metrics.missingStockCount], ...extraStats, ...data.disclosures.map((text) => ["口径", text])] },
    { name: "健康分布", rows: [["风险", "型号数", "型号占比", "正向可用库存", "数量占比", "已覆盖货值元", "货值占比"], ...data.distribution.map((row) => [row.label, row.itemCount, row.itemRate, row.quantity, row.quantityRate, row.knownStockValueCents / 100, row.valueRate])] },
  ]);
}
