import { unzipSync } from "fflate";
import * as XLSX from "xlsx";

import { decimalCell } from "./jdsz-shop-insights-export";

/** Parsers for the two order files the 客服管家 page exports (促成: xlsx, 推荐: zip with one GBK csv).
 * No browser here. The files contain customer accounts (客户, 选择顾客账号) and 关联会话: only the
 * columns listed below leave this module, and no error message ever quotes a cell. */

export const JD_CS_PROMOTED_HEADERS = [
  "日期", "订单编号", "商品SKU", "商品名称", "数量", "单价", "金额", "客服账号", "客服组", "咨询时间", "下单时间", "订单状态",
] as const;
export const JD_CS_RECOMMENDED_HEADERS = [
  "日期", "订单编号", "商品SKU", "商品名称", "数量", "商品金额", "实付金额", "客服账号", "客服组", "推荐时间", "下单时间", "支付时间", "订单状态码",
] as const;

const PROMOTED_FILE_HEADERS = [
  "选择日期", "选择客服组（个人）", "选择订单状态", "选择商品编号", "选择顾客账号", "选择订单编号", "咨询时间", "下单时间", "商品编号",
  "商品名称", "客服", "客户", "所属订单编号", "商品单价", "购买数量", "订单状态", "是否专享",
];
const RECOMMENDED_FILE_HEADERS = [
  "选择日期", "选择客服组（个人）", "选择订单状态", "选择商品编号", "选择顾客账号", "选择订单编号", "推荐日期", "下单时间", "商品编码",
  "商品名称", "客服", "技能组名称", "客户", "所属订单编号", "商品单价", "购买数量", "订单状态", "关联会话",
];
const MAX_FILE_BYTES = 20 * 1024 * 1024;
const MAX_CSV_BYTES = 32 * 1024 * 1024;
export const JD_CS_EXPORT_MAX_DAYS = 7;

export type JdCsDateRange = { startDate: string; endDate: string };
export type JdCsOrdersKind = "promoted" | "recommended";
export type JdCsOrdersFile = {
  /** Import rows, in the column order of the headers above. */
  rows: string[][];
  /** The distinct 选择日期 ranges written on the data rows. */
  ranges: JdCsDateRange[];
  dataRowCount: number;
};

const invalid = () => new Error("JD_CS_MANAGER_EXPORT_FILE_INVALID");
const headerChanged = () => new Error("JD_CS_MANAGER_EXPORT_HEADER_CHANGED");

function cellText(value: unknown): string {
  // A long order number that arrives as a number has already lost digits.
  if (typeof value === "number" && Number.isInteger(value) && !Number.isSafeInteger(value)) throw invalid();
  return value === null || value === undefined ? "" : String(value).trim();
}

function numberCell(text: string): string {
  if (!text) return "";
  const cell = decimalCell(text, 2);
  if (!cell) throw invalid();
  return cell;
}

function assertHeader(actual: readonly unknown[], expected: readonly string[]): void {
  const names = actual.map((name) => String(name ?? "").replace(/^\uFEFF/, "").trim());
  // The bracket after 商品单价 arrives damaged (probably a currency sign).
  const matches = names.length === expected.length
    && expected.every((name, index) => name === "商品单价" ? names[index]!.startsWith(name) : names[index] === name);
  if (!matches) throw headerChanged();
}

/** Every order row needs its number, SKU and day; a damaged row must not disappear quietly. */
function requireKeys(orderId: string, sku: string, contactTime: string): string {
  const day = /^\d{4}-\d{2}-\d{2}/.exec(contactTime)?.[0];
  if (!orderId || !sku || !day) throw invalid();
  return day;
}

function parsedFile(records: readonly string[][], toRow: (cells: string[]) => string[]): JdCsOrdersFile {
  const ranges = new Map<string, JdCsDateRange>();
  const rows = records.map((cells) => {
    const dates = cells[0]!.match(/\d{4}-\d{2}-\d{2}/g);
    if (dates?.length !== 2) throw invalid();
    ranges.set(dates.join("_"), { startDate: dates[0]!, endDate: dates[1]! });
    return toRow(cells);
  });
  return { rows, ranges: [...ranges.values()], dataRowCount: records.length };
}

export function parseJdCsPromotedExport(bytes: Uint8Array): JdCsOrdersFile {
  // SheetJS would also "read" an HTML error page, so require the zip signature first.
  if (bytes.length > MAX_FILE_BYTES || bytes[0] !== 0x50 || bytes[1] !== 0x4b) throw invalid();
  let table: unknown[][];
  try {
    const workbook = XLSX.read(bytes, { type: "array" });
    table = XLSX.utils.sheet_to_json<unknown[]>(workbook.Sheets[workbook.SheetNames[0]!]!, { header: 1, raw: true, defval: "", blankrows: false });
  } catch {
    throw invalid();
  }
  assertHeader(table[0] ?? [], PROMOTED_FILE_HEADERS);
  const records = table.slice(1)
    .map((cells) => PROMOTED_FILE_HEADERS.map((_, index) => cellText(cells[index])))
    .filter((cells) => cells.some(Boolean));
  return parsedFile(records, (cells) => {
    const [, , , , , , contactTime, orderTime, sku, name, waiter, , orderId, price, quantity, status] = cells as string[];
    const day = requireKeys(orderId!, sku!, contactTime!);
    const unitPrice = numberCell(price!);
    const count = numberCell(quantity!);
    return [
      day, orderId!, sku!, name!, count, unitPrice,
      unitPrice && count ? decimalCell(Number(unitPrice) * Number(count), 2) : "",
      // JD marks an estimated attribution in the account cell; the account itself is what we store.
      waiter!.replace(/\s*[（(]推算[）)]$/, ""),
      "", // the export has no 客服组
      contactTime!, orderTime!, status!,
    ];
  });
}

const RECOMMENDED_STATUS_CODES: Record<string, string> = { 待支付: "1", 已支付: "2" };

export function parseJdCsRecommendedExport(bytes: Uint8Array): JdCsOrdersFile {
  if (bytes.length > MAX_FILE_BYTES) throw invalid();
  let text: string;
  try {
    let entries = 0;
    const files = unzipSync(bytes, {
      filter: (file) => {
        entries += 1;
        if (entries > 1 || file.originalSize > MAX_CSV_BYTES || !/\.csv$/i.test(file.name)) throw invalid();
        return true;
      },
    });
    const csv = Object.values(files)[0];
    if (!csv) throw invalid();
    text = new TextDecoder("gb18030", { fatal: true }).decode(csv);
  } catch {
    throw invalid();
  }
  const [header = "", ...lines] = text.split(/\r?\n/);
  assertHeader(header.split(","), RECOMMENDED_FILE_HEADERS);
  // No quoting in this file, so a comma in the product name adds parts: 9 columns are fixed on the
  // left and 8 on the right, whatever is between them is the name.
  const records = lines.filter((line) => line.trim()).map((line) => {
    const parts = line.split(",");
    if (parts.length < RECOMMENDED_FILE_HEADERS.length) throw invalid();
    return [...parts.slice(0, 9), parts.slice(9, -8).join(","), ...parts.slice(-8)].map((part) => part.trim());
  });
  return parsedFile(records, (cells) => {
    const [, , , , , , contactTime, orderTime, rawSku, name, waiter, group, , rawOrderId, amount, quantity, status] = cells as string[];
    const orderId = rawOrderId!.replace(/^'/, "");
    const sku = rawSku!.replace(/^'/, "");
    const day = requireKeys(orderId, sku, contactTime!);
    return [
      day, orderId, sku, name!, numberCell(quantity!),
      numberCell(amount!), // 商品单价 in this file is already the line amount
      "", // no 实付金额 in the export
      waiter!, group!, contactTime!, orderTime!,
      "", // no 支付时间 in the export
      RECOMMENDED_STATUS_CODES[status!] ?? status!,
    ];
  });
}

/** Checks a parsed file against what was asked for, then drops repeated rows. The day is part of
 * each key because it is part of the importer's row key and one file now covers several days. */
export function verifyJdCsOrders(kind: JdCsOrdersKind, file: JdCsOrdersFile, request: JdCsDateRange, pageTotal: number | null): string[][] {
  if (file.ranges.some((range) => range.startDate !== request.startDate || range.endDate !== request.endDate)
    || file.rows.some((row) => row[0]! < request.startDate || row[0]! > request.endDate)) {
    throw new Error("JD_CS_MANAGER_EXPORT_RANGE_MISMATCH");
  }
  if (pageTotal !== null && pageTotal !== file.dataRowCount) {
    throw new Error(kind === "promoted" ? "JD_CS_MANAGER_ORDER_COUNT_MISMATCH" : "JD_CS_MANAGER_RECOMMEND_COUNT_MISMATCH");
  }
  // 日期 + 订单 + SKU + 客服账号, and for 推荐 also 推荐时间.
  const keyColumns = kind === "promoted" ? [0, 1, 2, 7] : [0, 1, 2, 7, 9];
  const byKey = new Map<string, string[]>();
  for (const row of file.rows) {
    const key = keyColumns.map((index) => row[index]).join("\u0001");
    if (!byKey.has(key)) byKey.set(key, row);
  }
  return [...byKey.values()];
}

/** Contiguous ranges of at most 7 days, ascending: days nobody asked for are never exported. */
export function groupJdCsDays(days: readonly string[]): JdCsDateRange[] {
  const ranges: JdCsDateRange[] = [];
  let length = 0;
  for (const day of [...new Set(days)].sort()) {
    const last = ranges.at(-1);
    if (last && length < JD_CS_EXPORT_MAX_DAYS && Date.parse(day) - Date.parse(last.endDate) === 86_400_000) {
      last.endDate = day;
      length += 1;
    } else {
      ranges.push({ startDate: day, endDate: day });
      length = 1;
    }
  }
  return ranges;
}
