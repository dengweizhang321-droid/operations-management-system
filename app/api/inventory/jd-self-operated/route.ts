import * as XLSX from "xlsx";
import { unzipSync } from "fflate";
import jdSelfOperatedAccounts from "@/config/jd-self-operated-accounts.json";
import { requireAppPrincipal, requireUnrestrictedDataScope, authorizationErrorResponse } from "@/lib/auth/authorization";
import { createDjangoInventoryService, INVENTORY_JD_SELF_OPERATED_PATH } from "@/lib/django/inventory-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { JD_SELF_OPERATED_MAX_FILE_BYTES, parseJdSelfOperatedWorkbook } from "@/lib/inventory/jd-self-operated-workbook";

const MAX_UPLOAD_BYTES = JD_SELF_OPERATED_MAX_FILE_BYTES + 1024 * 1024;
const MAX_PAYLOAD_BYTES = 30 * 1024 * 1024;
const MAX_LOGISTICS_ROWS = 50_000;
const MAX_LOGISTICS_COLS = 200;
const MAX_EXPANDED_BYTES = 192 * 1024 * 1024;

const operations = new Set([
  "monitor",
  "trend",
  "batches",
  "purchase_orders",
  "reconciliation",
  "logistics_bills",
  "logistics_reconciliation",
  "product_master",
]);
const queryKeys = new Set([
  "operation", "departmentId", "shopName", "warehouseName", "category", "networkType",
  "q", "goodsCode", "batchId", "view", "sort", "healthState", "page", "pageSize",
  "orderStatus", "dcName", "diffOnly", "rootType", "settlementState", "confirmStatus", "verifyStatus",
  "billType", "feeType", "billNo", "poNo",
]);

const LOGISTICS_FORM_KEYS = new Set([
  "file", "sourceKind", "operation", "supplierCode", "supplierName",
  "billType", "collectedAt", "rangeStart", "rangeEnd", "replaceScope",
]);

const LOGISTICS_BILL_TYPE_PATTERNS: ReadonlyArray<readonly [string, RegExp]> = [
  ["transport_transfer_small", /运输转运费[-_—·\s]*中小件|transport_transfer_small/i],
  ["transport_transfer_large", /运输转运费[-_—·\s]*大件|transport_transfer_large/i],
  ["tc_value_added_small", /TC增值[-_—·\s]*中小件|tc_value_added_small/i],
  ["transport_delivery_large", /运输费[-_—·\s]*大件配送|transport_delivery_large/i],
  ["transport_spare", /运输费[-_—·\s]*备件|transport_spare/i],
  ["storage_spare", /仓储服务费[-_—·\s]*备件|storage_spare/i],
  ["pickup_delivery", /收派服务费|pickup_delivery/i],
];

type LogisticsColumnKey =
  | "billType"
  | "billNo"
  | "feeId"
  | "bizNo"
  | "waybillNo"
  | "consignNo"
  | "poNo"
  | "docNo"
  | "bizDate"
  | "periodStart"
  | "periodEnd"
  | "feeType"
  | "warehouse"
  | "productCode"
  | "productName"
  | "qty"
  | "originalAmount"
  | "discountAmount"
  | "adjustAmount"
  | "settleAmount"
  | "supplierCode"
  | "supplierName"
  | "remark";

const LOGISTICS_COLUMN_PATTERNS: Record<LogisticsColumnKey, RegExp> = {
  billType: /^(账单类型|费用账单类型|单据类型|物流账单类型|billType|billTypeLabel)$/i,
  billNo: /^(账单编号|账单号|结算账单号|结算单号|billNo)$/i,
  feeId: /^(计费编号|计费单号|费用明细编号|计费流水号|费用ID|费用单号|明细编号|费用编号|feeId|billingNo)$/i,
  bizNo: /^(业务单号|关联单号|订单号|bizNo)$/i,
  waybillNo: /^(运单号|物流单号|快递单号|waybillNo)$/i,
  consignNo: /^(托寄单号|委托单号|consignNo)$/i,
  poNo: /^(采购单号|PO单号|poNo|purchaseNumber)$/i,
  docNo: /^(单据编号|单据号|docNo|docCode)$/i,
  bizDate: /^(业务日期|计费日期|发生日期|费用产生日期|结算日期|账期|所属账期|日期|bizDate)$/i,
  periodStart: /^(账期开始|账期开始日期|计费开始日期|结算开始日期|periodStart)$/i,
  periodEnd: /^(账期结束|账期结束日期|计费结束日期|结算结束日期|periodEnd)$/i,
  feeType: /^(费用类型|费用项|费用名称|计费项目|科目名称|feeType)$/i,
  warehouse: /^(仓库|仓库名称|库房|配送中心|配送中心名称|warehouse|warehouseName)$/i,
  productCode: /^(商品编码|商品编号|货品编码|商品代码|SKU|SKUID|SKU编码|京东SKU|productCode|skuId)$/i,
  productName: /^(商品名称|货品名称|SKU名称|productName|skuName)$/i,
  qty: /^(计费件数|数量|件数|商品数量|计费数量|qty)$/i,
  originalAmount: /^(原价金额|标准金额|费用金额|应收金额|originalAmount)$/i,
  discountAmount: /^(折扣金额|优惠金额|减免金额|discountAmount)$/i,
  adjustAmount: /^(调整金额|调账金额|adjustAmount)$/i,
  settleAmount: /^(结算金额|应付金额|实付金额|含税金额|金额|账单金额|费用合计|settleAmount|amount)$/i,
  supplierCode: /^(供应商简码|供应商编码|商家编码|客户编码|supplierCode)$/i,
  supplierName: /^(供应商名称|商家名称|客户名称|supplierName)$/i,
  remark: /^(备注|说明|摘要|remark|note)$/i,
};

const ID_KEYS: readonly LogisticsColumnKey[] = ["feeId", "billNo", "waybillNo", "bizNo", "docNo", "poNo"];
const VALUE_KEYS: readonly LogisticsColumnKey[] = ["settleAmount", "originalAmount", "feeType", "billType"];
const BLANK_TOKENS = new Set(["", "-", "--", "—", "/", "null", "NULL", "None", "N/A"]);
const SUMMARY_ROW_RE = /^(合计|总计|汇总|小计|本页合计)(?:[:：].*)?$/;

function fail(message: string): never { throw new PublicApiError(400, "invalid_request", message); }
const tooLarge = () => new PublicApiError(413, "payload_too_large", "请求超过安全上限");

const cleanCell = (value: unknown): string => {
  const raw = String(value ?? "").replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, "").trim();
  const unwrapped = /^="([^"]*)"$/.exec(raw);
  return (unwrapped ? unwrapped[1] : raw).replace(/^\t+/, "").trim();
};

const normalizeHeader = (value: unknown): string =>
  cleanCell(value)
    .replace(/\s+/g, "")
    .replace(/（/g, "(")
    .replace(/）/g, ")")
    .replace(/\((?:元|人民币|CNY|RMB|含税|件|个)\)$/i, "");

function inferBillType(text: string): string | undefined {
  const cleaned = text.trim();
  if (!cleaned) return undefined;
  for (const [code, pattern] of LOGISTICS_BILL_TYPE_PATTERNS) {
    if (pattern.test(cleaned)) return code;
  }
  return undefined;
}

function parseCsvGrid(text: string): string[][] {
  const src = text.replace(/^\ufeff/, "");
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let inQuotes = false;
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i];
    if (inQuotes) {
      if (ch === "\"") {
        if (src[i + 1] === "\"") {
          cell += "\"";
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        cell += ch;
      }
      continue;
    }
    if (ch === "\"" && cell.length === 0) {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(cell);
      cell = "";
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && src[i + 1] === "\n") i += 1;
      row.push(cell);
      cell = "";
      if (rows.length >= MAX_LOGISTICS_ROWS + 12) fail(`物流账单超过 ${MAX_LOGISTICS_ROWS} 行上限`);
      if (row.length > MAX_LOGISTICS_COLS) fail(`物流账单超过 ${MAX_LOGISTICS_COLS} 列上限`);
      rows.push(row);
      row = [];
    } else {
      cell += ch;
    }
  }
  if (cell.length > 0 || row.length > 0) {
    row.push(cell);
    if (row.length > MAX_LOGISTICS_COLS) fail(`物流账单超过 ${MAX_LOGISTICS_COLS} 列上限`);
    rows.push(row);
  }
  return rows;
}

function decodeCsvText(input: Uint8Array): string {
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(input);
  } catch {
    try {
      return new TextDecoder("gb18030", { fatal: true }).decode(input);
    } catch {
      return fail("CSV 账单文件编码无法识别，请使用 UTF-8 或 GBK/GB18030 编码");
    }
  }
}

function normalizeDateToken(value: unknown): string {
  if (typeof value === "number" && Number.isFinite(value) && value > 20_000 && value < 80_000) {
    return new Date(Math.round((value - 25_569) * 86_400_000)).toISOString().slice(0, 10);
  }
  const text = cleanCell(value);
  if (BLANK_TOKENS.has(text)) return "";
  const full = /^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:\s.*)?$/.exec(text)
    ?? /^(\d{4})(\d{2})(\d{2})$/.exec(text);
  if (full) {
    return `${full[1]}-${full[2].padStart(2, "0")}-${full[3].padStart(2, "0")}`;
  }
  const ym = /^(\d{4})[-/.]?(\d{2})$/.exec(text);
  if (ym && Number(ym[2]) >= 1 && Number(ym[2]) <= 12) {
    return `${ym[1]}-${ym[2]}-01`;
  }
  return text;
}

function normalizeAmountToken(value: unknown, label: string): string | undefined {
  if (value === null || value === undefined) return undefined;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) fail(`${label}包含非有限数值`);
    return value.toFixed(4).replace(/\.?0+$/, "");
  }
  let text = cleanCell(value).replace(/[¥￥,\s]/g, "");
  if (BLANK_TOKENS.has(text)) return undefined;
  if (/^\([\d.]+\)$/.test(text)) {
    text = `-${text.slice(1, -1)}`;
  }
  if (!/^[+-]?\d+(?:\.\d+)?$/.test(text)) {
    fail(`${label}金额格式无效：“${cleanCell(value)}”`);
  }
  return text;
}

function locateHeaderGrid(grids: unknown[][][]): { grid: unknown[][]; headerIdx: number; colMap: Partial<Record<LogisticsColumnKey, number>> } {
  for (const grid of grids) {
    const limit = Math.min(12, grid.length);
    for (let r = 0; r < limit; r += 1) {
      const headers = Array.from(grid[r] ?? [], normalizeHeader);
      const colMap: Partial<Record<LogisticsColumnKey, number>> = {};
      for (const [key, pattern] of Object.entries(LOGISTICS_COLUMN_PATTERNS) as Array<[LogisticsColumnKey, RegExp]>) {
        const idx = headers.findIndex((h) => Boolean(h) && pattern.test(h));
        if (idx >= 0) colMap[key] = idx;
      }
      const hasId = ID_KEYS.some((k) => colMap[k] !== undefined);
      const hasVal = VALUE_KEYS.some((k) => colMap[k] !== undefined);
      if (hasId && hasVal) {
        return { grid, headerIdx: r, colMap };
      }
    }
  }
  return fail("未找到京东自营物流账单表头（需包含计费编号/账单号/单据编号/运单号及金额/费用类型列）");
}

function defaultSelfOperatedSupplier(): { supplierCode: string; supplierName: string } {
  const enabled = (jdSelfOperatedAccounts.accounts ?? []).filter((acc) => acc.enabled && acc.supplierCode);
  if (enabled.length === 1) {
    return { supplierCode: enabled[0].supplierCode, supplierName: enabled[0].supplierName || enabled[0].supplierCode };
  }
  return { supplierCode: "", supplierName: "" };
}

function parseLogisticsBillUpload(
  source: ArrayBuffer,
  fileName: string,
  options: { supplierCode?: string; supplierName?: string; billType?: string },
) {
  const input = new Uint8Array(source);
  if (!input.byteLength || input.byteLength > JD_SELF_OPERATED_MAX_FILE_BYTES) {
    fail("请选择不超过 40MiB 的物流账单 .xlsx 或 .csv 文件");
  }
  let grids: unknown[][][];
  if (/\.xlsx$/i.test(fileName)) {
    if (input[0] !== 0x50 || input[1] !== 0x4b || input[2] !== 0x03 || input[3] !== 0x04) {
      fail("上传的 .xlsx 物流账单不是有效的 ZIP/OOXML 工作簿");
    }
    let expanded = 0;
    let count = 0;
    unzipSync(input, {
      filter(entry) {
        expanded += entry.originalSize;
        count += 1;
        if (count > 500 || expanded > MAX_EXPANDED_BYTES) throw new Error("工作簿解压内容超过安全上限");
        return false;
      },
    });
    const book = XLSX.read(input, {
      type: "array",
      cellFormula: false,
      cellHTML: false,
      cellText: false,
      sheetRows: MAX_LOGISTICS_ROWS + 12,
    });
    grids = book.SheetNames.slice(0, 20).map((name) => {
      const sheet = book.Sheets[name];
      const range = XLSX.utils.decode_range(sheet["!fullref"] || sheet["!ref"] || "A1");
      if (range.e.r >= MAX_LOGISTICS_ROWS + 10 || range.e.c >= MAX_LOGISTICS_COLS) {
        fail(`物流账单工作表超过 ${MAX_LOGISTICS_ROWS} 行或 ${MAX_LOGISTICS_COLS} 列上限`);
      }
      return XLSX.utils.sheet_to_json<unknown[]>(sheet, { header: 1, defval: "", raw: true });
    });
  } else if (/\.csv$/i.test(fileName)) {
    grids = [parseCsvGrid(decodeCsvText(input))];
  } else {
    return fail("自营物流账单仅支持 .xlsx 或 .csv 文件");
  }

  const { grid, headerIdx, colMap } = locateHeaderGrid(grids);
  const fileLevelBillType = options.billType?.trim() || inferBillType(fileName);
  const rows: Record<string, unknown>[] = [];
  let sheetSupplierCode = "";
  let sheetSupplierName = "";

  const cellText = (rawRow: unknown[], key: LogisticsColumnKey): string => {
    const idx = colMap[key];
    if (idx === undefined) return "";
    const val = rawRow[idx];
    if (typeof val === "number" && !Number.isSafeInteger(val) && ID_KEYS.includes(key)) {
      fail(`第 ${headerIdx + rows.length + 2} 行 ${key} 编号因科学计数法丢失精度，请上传原始未编辑账单`);
    }
    const text = cleanCell(val);
    return BLANK_TOKENS.has(text) ? "" : text;
  };

  for (let i = headerIdx + 1; i < grid.length; i += 1) {
    const rawRow = grid[i];
    if (!rawRow || !rawRow.some((c) => !BLANK_TOKENS.has(cleanCell(c)))) continue;
    const firstNonEmpty = rawRow.map(cleanCell).find((c) => c.length > 0) ?? "";
    const hasAnyId = ID_KEYS.some((k) => cellText(rawRow, k).length > 0);
    if (!hasAnyId && SUMMARY_ROW_RE.test(firstNonEmpty)) continue;

    if (rows.length >= MAX_LOGISTICS_ROWS) {
      fail(`自营物流账单明细超过单次 ${MAX_LOGISTICS_ROWS} 行上限`);
    }

    const rowSupplierCode = cellText(rawRow, "supplierCode");
    const rowSupplierName = cellText(rawRow, "supplierName");
    if (rowSupplierCode) {
      if (sheetSupplierCode && sheetSupplierCode !== rowSupplierCode) {
        fail("同一份物流账单包含多个供应商简码，请按供应商分别上传");
      }
      sheetSupplierCode = rowSupplierCode;
    }
    if (rowSupplierName && !sheetSupplierName) {
      sheetSupplierName = rowSupplierName;
    }

    const row: Record<string, unknown> = {};
    for (const key of ["billNo", "feeId", "bizNo", "waybillNo", "consignNo", "poNo", "docNo", "feeType", "warehouse", "productCode", "productName", "remark"] as const) {
      const val = cellText(rawRow, key);
      if (val) row[key] = val;
    }

    let periodStart = colMap.periodStart !== undefined ? normalizeDateToken(rawRow[colMap.periodStart]) : "";
    let periodEnd = colMap.periodEnd !== undefined ? normalizeDateToken(rawRow[colMap.periodEnd]) : "";
    let bizDate = "";
    if (colMap.bizDate !== undefined) {
      const rawDateVal = rawRow[colMap.bizDate];
      const rawDateText = cleanCell(rawDateVal);
      const rangeMatch = /^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*(?:~|至|--|—|-)\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})$/.exec(rawDateText);
      if (rangeMatch) {
        const startNorm = normalizeDateToken(rangeMatch[1]);
        const endNorm = normalizeDateToken(rangeMatch[2]);
        if (!periodStart) periodStart = startNorm;
        if (!periodEnd) periodEnd = endNorm;
        bizDate = endNorm || startNorm;
      } else {
        bizDate = normalizeDateToken(rawDateVal);
      }
    }
    if (bizDate) row.bizDate = bizDate;
    if (periodStart) row.periodStart = periodStart;
    if (periodEnd) row.periodEnd = periodEnd;

    const rowBillTypeRaw = cellText(rawRow, "billType");
    const resolvedRowBillType = rowBillTypeRaw || fileLevelBillType || (typeof row.feeType === "string" ? inferBillType(row.feeType) ?? "" : "");
    if (resolvedRowBillType) row.billType = resolvedRowBillType;

    if (colMap.qty !== undefined) {
      const qtyText = cleanCell(rawRow[colMap.qty]).replace(/,/g, "");
      if (!BLANK_TOKENS.has(qtyText)) {
        const qtyNum = Number(qtyText);
        if (!Number.isFinite(qtyNum) || !Number.isInteger(Math.round(qtyNum)) || Math.abs(qtyNum - Math.round(qtyNum)) > 1e-6) {
          fail(`第 ${i + 1} 行数量格式无效：“${qtyText}”`);
        }
        row.qty = Math.round(qtyNum);
      }
    }

    const rowLabel = `第 ${i + 1} 行`;
    const originalAmount = colMap.originalAmount !== undefined ? normalizeAmountToken(rawRow[colMap.originalAmount], `${rowLabel}原价金额`) : undefined;
    const discountAmount = colMap.discountAmount !== undefined ? normalizeAmountToken(rawRow[colMap.discountAmount], `${rowLabel}折扣金额`) : undefined;
    const adjustAmount = colMap.adjustAmount !== undefined ? normalizeAmountToken(rawRow[colMap.adjustAmount], `${rowLabel}调整金额`) : undefined;
    const settleAmount = colMap.settleAmount !== undefined ? normalizeAmountToken(rawRow[colMap.settleAmount], `${rowLabel}结算金额`) : undefined;
    if (originalAmount !== undefined) row.originalAmount = originalAmount;
    if (discountAmount !== undefined) row.discountAmount = discountAmount;
    if (adjustAmount !== undefined) row.adjustAmount = adjustAmount;
    if (settleAmount !== undefined) row.settleAmount = settleAmount;

    if (!hasAnyId) {
      fail(`第 ${i + 1} 行缺少计费编号/账单编号/单据编号/运单号等单据唯一标识`);
    }
    rows.push(row);
  }

  if (!rows.length) {
    fail("物流账单文件没有有效的费用明细行");
  }

  const fallback = defaultSelfOperatedSupplier();
  const supplierCode = (options.supplierCode?.trim() || sheetSupplierCode || fallback.supplierCode).trim();
  if (!supplierCode) {
    fail("无法确定供应商简码，请在表单或账单中提供 supplierCode");
  }
  const supplierName = (options.supplierName?.trim() || sheetSupplierName || fallback.supplierName || supplierCode).trim();

  return {
    supplierCode,
    supplierName,
    ...(fileLevelBillType ? { billType: fileLevelBillType } : {}),
    rows,
  };
}

async function boundedBody(request: Request) {
  if (Number(request.headers.get("content-length")) > MAX_UPLOAD_BYTES) throw tooLarge();
  const reader = request.body?.getReader();
  if (!reader) return fail("请求体不能为空");
  const chunks: Uint8Array[] = []; let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read(); if (done) break;
      length += value.byteLength;
      if (length > MAX_UPLOAD_BYTES) { await reader.cancel(); throw tooLarge(); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(length); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return bytes;
}

function singleFormString(form: FormData, key: string): string | undefined {
  const values = form.getAll(key);
  if (values.length > 1) fail(`导入表单字段 ${key} 不能重复`);
  if (values.length === 0) return undefined;
  const v = values[0];
  if (typeof v !== "string") fail(`导入表单字段 ${key} 须为文本`);
  return v.trim();
}

async function importPayload(request: Request, bytes: Uint8Array<ArrayBuffer>, contentType: string) {
  const form = await new Request(request.url, { method: "POST", headers: { "content-type": contentType }, body: bytes }).formData();
  const sourceKind = singleFormString(form, "sourceKind");
  const op = singleFormString(form, "operation");

  if (sourceKind === "self_operated_logistics_bill" || op === "import_logistics_bills") {
    if ([...form.keys()].some((key) => !LOGISTICS_FORM_KEYS.has(key)) || form.getAll("file").length !== 1) {
      fail("自营物流账单导入表单字段无效或重复");
    }
    const file = form.get("file");
    if (!(file instanceof File) || !/\.(?:xlsx|csv)$/i.test(file.name)) {
      return fail("请选择京东物流导出的 7 类费用账单 .xlsx 或 .csv 文件");
    }
    const source = await file.arrayBuffer();
    let parsed;
    try {
      parsed = parseLogisticsBillUpload(source, file.name, {
        supplierCode: singleFormString(form, "supplierCode"),
        supplierName: singleFormString(form, "supplierName"),
        billType: singleFormString(form, "billType"),
      });
    } catch (error) {
      if (error instanceof PublicApiError) throw error;
      return fail(error instanceof Error ? error.message : "自营物流账单解析失败");
    }
    const rawFileHash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", source))]
      .map((value) => value.toString(16).padStart(2, "0"))
      .join("");
    const collectedAt = singleFormString(form, "collectedAt");
    const rangeStart = singleFormString(form, "rangeStart");
    const rangeEnd = singleFormString(form, "rangeEnd");
    const replaceScopeRaw = singleFormString(form, "replaceScope");
    if (replaceScopeRaw && replaceScopeRaw !== "true" && replaceScopeRaw !== "false") {
      fail("replaceScope 必须是 true 或 false");
    }
    return {
      operation: "import_logistics_bills",
      ...parsed,
      rawFileHash,
      fileName: file.name,
      ...(collectedAt ? { collectedAt } : {}),
      ...(rangeStart ? { rangeStart } : {}),
      ...(rangeEnd ? { rangeEnd } : {}),
      ...(replaceScopeRaw ? { replaceScope: replaceScopeRaw === "true" } : {}),
    };
  }

  if ([...form.keys()].some(key => key !== "file" && key !== "collectedAt") || form.getAll("file").length !== 1 || form.getAll("collectedAt").length > 1) fail("导入表单字段无效或重复");
  const file = form.get("file"), collectedAt = form.get("collectedAt");
  if (!(file instanceof File) || !/\.xlsx$/i.test(file.name)) return fail("请选择商智导出的原始XLSX文件");
  const source = await file.arrayBuffer();
  let parsed;
  try { parsed = parseJdSelfOperatedWorkbook(source, file.name); } catch (error) { return fail(error instanceof Error ? error.message : "报表解析失败"); }
  const rawFileHash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", source))].map(value => value.toString(16).padStart(2, "0")).join("");
  return { operation: "import", ...parsed, rawFileHash, fileName: file.name, ...(typeof collectedAt === "string" && collectedAt ? { collectedAt } : {}) };
}

async function handle(request: Request) {
  try {
    const method = request.method as "GET" | "POST" | "PATCH";
    const principal = await requireAppPrincipal(method === "GET" ? ["viewer", "analyst", "operator", "admin"] : ["admin"]);
    requireUnrestrictedDataScope(principal, "京东自营入仓监控");
    const params = new URL(request.url).searchParams;
    if ([...params.keys()].some(key => !queryKeys.has(key) || params.getAll(key).length > 1)) fail("查询参数未知或重复");
    if (method === "GET" ? !operations.has(params.get("operation") ?? "") : params.size > 0) fail("请选择有效的京东自营查询操作");
    let payload: Record<string, unknown> | undefined;
    if (method !== "GET") {
      const contentType = request.headers.get("content-type") ?? "", bytes = await boundedBody(request);
      if (method === "POST") {
        if (contentType.startsWith("multipart/form-data;")) {
          payload = await importPayload(request, bytes, contentType);
        } else if (contentType.includes("application/json")) {
          try { payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { fail("JSON请求格式无效"); }
          if (!payload || typeof payload !== "object" || Array.isArray(payload)) fail("请求体须为JSON对象");
          if (
            payload.operation !== "import_purchase_orders"
            && payload.operation !== "import_reconciliation"
            && payload.operation !== "import_logistics_bills"
            && payload.operation !== "import_product_master"
          ) {
            fail("不支持的京东自营 JSON 导入操作");
          }
        } else {
          throw new PublicApiError(415, "unsupported_media_type", "导入须使用文件表单或自营明细 JSON");
        }
      } else {
        try { payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { fail("JSON请求格式无效"); }
        if (!payload || typeof payload !== "object" || Array.isArray(payload)) fail("请求体须为JSON对象");
        payload = { ...payload, operation: "settings" };
      }
      if (new TextEncoder().encode(JSON.stringify(payload)).byteLength > MAX_PAYLOAD_BYTES) throw tooLarge();
    }
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(principal, {
      method, path: INVENTORY_JD_SELF_OPERATED_PATH, service: method === "GET" ? "reader" : "writer", rawQuery: params.toString(), payload,
    }, { signal: request.signal });
    return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision } });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "京东自营入仓请求失败", { headers: { "cache-control": "no-store" } });
  }
}
export { handle as GET, handle as POST, handle as PATCH };
