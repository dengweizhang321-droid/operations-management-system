import * as XLSX from "xlsx";
import { unzipSync } from "fflate";
import { jdSelfOperatedQuantityKeys, jdSelfOperatedQuantityLabels, type JdSelfOperatedQuantity } from "./jd-self-operated-contract";

export const JD_SELF_OPERATED_MAX_FILE_BYTES = 40 * 1024 * 1024;
const MAX_SOURCE_ROWS = 60_000;
const MAX_COLUMNS = 300;
const MAX_EXPANDED_BYTES = 192 * 1024 * 1024;

type Native = "inStockDays7" | "inStockDays30" | "sellableDaysHundredths" | "pvInStockRateBps";
type TextKey = "goodsCode" | "goodsName" | "businessDate" | "warehouseName" | "regionName" | "shopName" | "supplierCode" | "supplierName"
  | "brand" | "category1" | "category2" | "category3" | "listingStatus" | "networkType" | "sellOutOnly";
export type JdSelfOperatedRow = Partial<Record<JdSelfOperatedQuantity | Native, number>> & Partial<Record<TextKey, string>>;
/** 报表出现过的全部仓，包含当日没有库存和出库的仓。 */
export type JdSelfOperatedWarehouseEntry = { networkType: string; warehouseName: string; regionName: string };
export type JdSelfOperatedWorkbook = {
  supplierCode: string; supplierName: string; businessDate: string; realtime: boolean; rows: JdSelfOperatedRow[];
  granularity: "RDC" | "配送中心"; nationalMismatches: string[]; warehouses: JdSelfOperatedWarehouseEntry[];
  sourceRowCount: number; summaryRowCount: number; emptyRowCount: number; missingColumns: string[]; unmappedColumns: string[];
};

// 仅匹配完整列名：同名的「金额」「占比」列不会被当成件数。
const textColumns: Record<TextKey, RegExp> = {
  goodsCode: /^(商品)?SKU(ID|编码|编号)?$|^商品(编号|编码|ID)$/i, goodsName: /^(商品|SKU)名称$/i, businessDate: /^(数据|统计)?(时间|日期)$/,
  warehouseName: /^配送中心(名称)?$/, regionName: /^RDC(名称)?$/i,
  shopName: /^店铺(名称)?$/, supplierCode: /^供应商(简码|编码)$/, supplierName: /^供应商名称$/, brand: /^品牌(名称)?$/,
  category1: /^一级类目(名称)?$/, category2: /^二级类目(名称)?$/, category3: /^三级类目(名称)?$/, listingStatus: /^上下柜状态$/,
  networkType: /^仓网类型$/, sellOutOnly: /^是否售完即止$/,
};
const sales = (period: string, kind: string) => new RegExp(`^${period}${kind}商品件数$`);
const outbound = "出库", received = "收货地(?:出库)?";
const near = (days: number) => `近${days}[日天]`;
const quantityColumns: Record<JdSelfOperatedQuantity, RegExp> = {
  onHandQuantity: /^库存件数$/, spotQuantity: /^现货库存(件数)?$/, availableQuantity: /^可用库存(件数)?$/, lockedQuantity: /^已锁定(库存|件数)?$/,
  reservedQuantity: /^订单预占(库存|件数)?$/, unsellableQuantity: /^不可售(库存|件数)?$/, transferInQuantity: /^内配入(库存|件数)?$/, transferOutQuantity: /^内配出(库存|件数)?$/,
  transferInTransitQuantity: /^内配在途(库存|件数)?$/, purchaseInTransitQuantity: /^采购未到货(库存|件数)?$/,
  outbound1dQuantity: sales("昨日", outbound), outbound7dQuantity: sales(near(7), outbound), outbound14dQuantity: sales(near(14), outbound),
  outbound28dQuantity: sales(near(28), outbound), outbound30dQuantity: sales(near(30), outbound), outboundMtdQuantity: sales("月至今", outbound),
  received1dQuantity: sales("昨日", received), received7dQuantity: sales(near(7), received), received14dQuantity: sales(near(14), received),
  received28dQuantity: sales(near(28), received), received30dQuantity: sales(near(30), received), receivedMtdQuantity: sales("月至今", received),
};
const nativeColumns: Record<Native, RegExp> = { inStockDays7: /^(近)?7[日天]有货天数$/, inStockDays30: /^(近)?30[日天]有货天数$/, sellableDaysHundredths: /^预计可售天数$/, pvInStockRateBps: /^PV现货率$/i };
const requiredTexts: TextKey[] = ["goodsCode", "businessDate", "supplierCode"];
const requiredQuantities: JdSelfOperatedQuantity[] = ["availableQuantity", "outbound30dQuantity"];
const summaryWarehouse = /^(全国|全部|合计|总计|汇总|小计)(合计|汇总)?$/;
// 收货地件数包含厂直订单，只有它有值的行不是入仓明细。
const stockKeys = jdSelfOperatedQuantityKeys.filter(key => !key.startsWith("received"));
const nationalKeys: JdSelfOperatedQuantity[] = ["availableQuantity", "purchaseInTransitQuantity", "outbound7dQuantity", "outbound30dQuantity"];
const blank = new Set(["", "-", "--", "—", "/", "null", "NULL", "None", "N/A"]);

const clean = (value: unknown) => String(value ?? "").replace(/[\u0000-\u001f\u007f]/g, "").trim();
const headerName = (value: unknown) => clean(value).replace(/\s+/g, "").replace(/（/g, "(").replace(/）/g, ")").replace(/\((件|个|天|%)\)$/, "");

function isoDay(value: unknown, label: string) {
  let text = clean(value);
  if (typeof value === "number" && value > 20_000 && value < 80_000) text = new Date(Math.round((value - 25_569) * 86_400_000)).toISOString().slice(0, 10);
  const match = text.match(/^(\d{4})[-/.]?(\d{2})[-/.]?(\d{2})(?:\s.*)?$/);
  const day = match ? `${match[1]}-${match[2]}-${match[3]}` : "";
  const parsed = new Date(`${day}T00:00:00Z`);
  if (!day || !Number.isFinite(parsed.valueOf()) || parsed.toISOString().slice(0, 10) !== day) throw new Error(`${label}日期无效：${text || "空"}`);
  return day;
}
function integer(value: unknown, label: string) {
  const text = clean(value).replace(/,/g, "");
  if (blank.has(text)) return undefined;
  const number = typeof value === "number" ? value : /^-?\d+(\.0+)?$/.test(text) ? Number(text) : NaN;
  if (!Number.isSafeInteger(number) || Math.abs(number) > 1e9) throw new Error(`${label}必须为整数件数，实际为“${text}”`);
  return number;
}
/** 来源自带的天数和比率只作展示参考；“999+”等无法精确识别的值按缺失处理。 */
function native(key: Native, value: unknown) {
  const text = clean(value).replace(/,/g, ""), percent = text.endsWith("%");
  if (blank.has(text)) return undefined;
  const number = Number(percent ? text.slice(0, -1) : text);
  if (!Number.isFinite(number) || number < 0) return undefined;
  if (key === "pvInStockRateBps") { const rate = percent ? number / 100 : number <= 1 ? number : number / 100; return rate <= 1 ? Math.round(rate * 10_000) : undefined; }
  if (key === "sellableDaysHundredths") return number <= 1_000_000 ? Math.round(number * 100) : undefined;
  return Number.isInteger(number) && number <= (key === "inStockDays7" ? 7 : 30) ? number : undefined;
}
function identifier(value: unknown, label: string) {
  if (typeof value === "number" && !Number.isSafeInteger(value)) throw new Error(`${label}已丢失精度，请上传未经编辑的原始文件`);
  return clean(value);
}

/** 从文件名识别范围：品牌、类目须为“全部”。改过名的文件只做列校验。 */
export function inspectJdSelfOperatedFileName(fileName: string) {
  const scope = fileName.match(/^全部纵版-\d{8}-([^-]+)-([^-]+)-([^-]+)-/);
  if (/横版/.test(fileName)) throw new Error("这是横版文件；请选择“全部纵版”下载");
  if (scope && (scope[1] !== "全部" || scope[2] !== "全部")) throw new Error("文件只包含部分品牌或类目；请选择全部品牌、全部类目后重新下载，避免覆盖完整数据");
  return { realtime: !/-(天|日|离线)-/.test(fileName) };
}

export function parseJdSelfOperatedGrid(grid: unknown[][], fileName: string): JdSelfOperatedWorkbook {
  const { realtime } = inspectJdSelfOperatedFileName(fileName);
  const headerIndex = grid.slice(0, 10).findIndex(row => row.some(cell => textColumns.goodsCode.test(headerName(cell))));
  if (headerIndex < 0) throw new Error("未找到 SKU 列；请上传商智“供应链库存-商品明细日报表”的全部纵版原始文件");
  const headers = Array.from(grid[headerIndex], headerName);
  const locate = (pattern: RegExp, label: string) => {
    const found = headers.flatMap((header, index) => header && pattern.test(header) ? [index] : []);
    if (found.length > 1) throw new Error(`“${label}”对应多个列（${found.map(index => headers[index]).join("、")}），无法确认口径`);
    return found[0] ?? -1;
  };
  const locateAll = <K extends string>(columns: Record<K, RegExp>) => Object.fromEntries((Object.entries(columns) as Array<[K, RegExp]>).map(([key, pattern]) => [key, locate(pattern, jdSelfOperatedQuantityLabels[key as unknown as JdSelfOperatedQuantity] ?? key)])) as Record<K, number>;
  const texts = locateAll(textColumns), quantities = locateAll(quantityColumns), natives = locateAll(nativeColumns);
  const names: Partial<Record<TextKey, string>> = { goodsCode: "SKU", businessDate: "时间", supplierCode: "供应商简码" };
  const absent = [...(texts.warehouseName < 0 && texts.regionName < 0 ? ["RDC 或配送中心"] : []), ...requiredTexts.filter(key => texts[key] < 0).map(key => names[key] ?? key), ...requiredQuantities.filter(key => quantities[key] < 0).map(key => jdSelfOperatedQuantityLabels[key])];
  if (absent.length) throw new Error(`文件缺少列：${absent.join("、")}。实际表头：${headers.filter(Boolean).slice(0, 60).join("、")}`);
  const used = new Set([...Object.values(texts), ...Object.values(quantities), ...Object.values(natives)]);

  const rows: JdSelfOperatedRow[] = [], days = new Set<string>(), suppliers = new Map<string, string>(), identities = new Set<string>();
  const national = new Map<JdSelfOperatedQuantity, number>(), detail = new Map<JdSelfOperatedQuantity, number>();
  const warehouses = new Map<string, JdSelfOperatedWarehouseEntry>();
  let sourceRowCount = 0, summaryRowCount = 0, emptyRowCount = 0;
  // RDC 粒度的“配送中心”列为 None，以 RDC 为仓；配送中心粒度若同时带 RDC 小计行，小计行不重复计入。
  const place = (source: unknown[], key: "warehouseName" | "regionName") => { const value = texts[key] < 0 ? "" : clean(source[texts[key]]); return blank.has(value) ? "" : value; };
  const skuRegion = (source: unknown[]) => JSON.stringify([clean(source[texts.goodsCode]), place(source, "regionName")]);
  const detailed = new Set(grid.slice(headerIndex + 1).flatMap(source => { const center = place(source ?? [], "warehouseName"); return center && !summaryWarehouse.test(center) ? [skuRegion(source)] : []; }));
  for (let index = headerIndex + 1; index < grid.length; index += 1) {
    const source = grid[index];
    if (!source?.some(cell => clean(cell))) continue;
    sourceRowCount += 1;
    const at = `第${index + 1}行`;
    const center = place(source, "warehouseName"), region = place(source, "regionName"), warehouse = center || region;
    const isNational = summaryWarehouse.test(center) || summaryWarehouse.test(region);
    const row: JdSelfOperatedRow = {};
    for (const key of jdSelfOperatedQuantityKeys) {
      const value = quantities[key] < 0 ? undefined : integer(source[quantities[key]], `${at}${jdSelfOperatedQuantityLabels[key]}`);
      if (value !== undefined) row[key] = value;
    }
    const goodsCode = identifier(source[texts.goodsCode], `${at}SKU`), supplierCode = identifier(source[texts.supplierCode], `${at}供应商简码`);
    if (!goodsCode || !warehouse || !supplierCode) throw new Error(`${at}缺少 SKU、RDC/配送中心或供应商简码`);
    days.add(isoDay(source[texts.businessDate], at));
    suppliers.set(supplierCode, texts.supplierName < 0 ? "" : clean(source[texts.supplierName]));
    if (days.size > 1) throw new Error("文件包含多个日期；请每次只导出一天");
    if (suppliers.size > 1) throw new Error("文件包含多个供应商；请按供应商账号分别导出");
    if (isNational || !center && detailed.has(skuRegion(source))) {
      summaryRowCount += 1;
      if (isNational) for (const key of nationalKeys) national.set(key, (national.get(key) ?? 0) + (row[key] ?? 0));
      continue;
    }
    const networkType = texts.networkType < 0 ? "" : clean(source[texts.networkType]);
    warehouses.set(JSON.stringify([networkType, warehouse]), { networkType, warehouseName: warehouse, regionName: region });
    for (const key of nationalKeys) detail.set(key, (detail.get(key) ?? 0) + (row[key] ?? 0));
    if (stockKeys.every(key => !row[key])) { emptyRowCount += 1; continue; }
    for (const key of ["goodsName", "regionName", "shopName", "brand", "category1", "category2", "category3", "listingStatus", "networkType", "sellOutOnly"] as const) {
      const value = texts[key] < 0 ? "" : clean(source[texts[key]]);
      if (value && !blank.has(value)) row[key] = value;
    }
    for (const key of Object.keys(nativeColumns) as Native[]) {
      const value = natives[key] < 0 ? undefined : native(key, source[natives[key]]);
      if (value !== undefined) row[key] = value;
    }
    const identity = JSON.stringify([row.shopName ?? "", goodsCode, warehouse]);
    if (identities.has(identity)) throw new Error(`${at} SKU ${goodsCode} 在“${warehouse}”重复，请核实下载粒度`);
    identities.add(identity);
    rows.push({ ...row, goodsCode, warehouseName: warehouse });
  }
  if (!rows.length) throw new Error("文件没有有效库存或出库明细，不会覆盖现有数据");
  const [supplierCode, supplierName] = [...suppliers][0];
  return {
    supplierCode, supplierName, businessDate: [...days][0], realtime, rows, sourceRowCount, summaryRowCount, emptyRowCount,
    warehouses: [...warehouses.values()],
    granularity: detailed.size ? "配送中心" : "RDC",
    nationalMismatches: nationalKeys.filter(key => national.has(key) && national.get(key) !== (detail.get(key) ?? 0)).map(key => `${jdSelfOperatedQuantityLabels[key]}：全国行 ${national.get(key)}，分仓合计 ${detail.get(key) ?? 0}`),
    missingColumns: [...jdSelfOperatedQuantityKeys.filter(key => quantities[key] < 0).map(key => jdSelfOperatedQuantityLabels[key]), ...(natives.inStockDays7 < 0 ? ["7日有货天数"] : []), ...(natives.inStockDays30 < 0 ? ["30日有货天数"] : [])],
    unmappedColumns: [...new Set(headers.filter((header, index) => header && !used.has(index)).map(header => header.slice(0, 100)))],
  };
}

export function parseJdSelfOperatedWorkbook(bytes: ArrayBuffer | Uint8Array, fileName: string): JdSelfOperatedWorkbook {
  const input = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  if (!input.byteLength || input.byteLength > JD_SELF_OPERATED_MAX_FILE_BYTES) throw new Error("请选择不超过40MiB的原始XLSX文件");
  if (input[0] !== 0x50 || input[1] !== 0x4b || input[2] !== 0x03 || input[3] !== 0x04) throw new Error("仅支持商智导出的原始XLSX文件");
  inspectJdSelfOperatedFileName(fileName);
  let expanded = 0, count = 0;
  unzipSync(input, { filter(entry) {
    expanded += entry.originalSize; count += 1;
    if (count > 500 || expanded > MAX_EXPANDED_BYTES) throw new Error("工作簿解压内容超过安全上限");
    return false;
  } });
  const book = XLSX.read(input, { type: "array", cellFormula: false, cellHTML: false, cellText: false, sheetRows: MAX_SOURCE_ROWS + 12 });
  const grids = book.SheetNames.slice(0, 20).flatMap(name => {
    const sheet = book.Sheets[name], range = XLSX.utils.decode_range(sheet["!fullref"] || sheet["!ref"] || "A1");
    if (range.e.r >= MAX_SOURCE_ROWS + 10 || range.e.c >= MAX_COLUMNS) throw new Error(`工作表超过${MAX_SOURCE_ROWS}行或${MAX_COLUMNS}列上限`);
    const grid = XLSX.utils.sheet_to_json<unknown[]>(sheet, { header: 1, defval: "", raw: true });
    // 库存通报表等工作簿含多张带 SKU 的表，只认同时具备供应商、可用库存和30日出库列的那张。
    const required = [textColumns.goodsCode, textColumns.supplierCode, quantityColumns.availableQuantity, quantityColumns.outbound30dQuantity];
    return book.SheetNames.length === 1 || grid.slice(0, 10).some(row => required.every(pattern => row.some(cell => pattern.test(headerName(cell))))) ? [grid] : [];
  });
  if (grids.length !== 1) throw new Error(grids.length ? "工作簿包含多张明细表，无法确认使用哪一张" : "未找到自营库存明细；请上传商智“供应链库存-商品明细日报表”的全部纵版原始文件");
  return parseJdSelfOperatedGrid(grids[0], fileName);
}
