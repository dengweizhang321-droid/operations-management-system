import { strFromU8, strToU8, unzipSync, zipSync } from "fflate";
import { read, utils, write } from "xlsx";

import {
  DEFAULT_REPLENISHMENT_DEPARTMENT,
  mergeReplenishmentChoices,
  REPLENISHMENT_DEPARTMENTS,
  REPLENISHMENT_INSPECTION_LABELS,
  REPLENISHMENT_PLAN_STATUS_LABELS,
  REPLENISHMENT_PLAN_TYPE_PRESETS,
  type ReplenishmentFieldOptions,
} from "./replenishment-field-options";

export const REPLENISHMENT_IMPORT_HEADERS = [
  "货品编码",
  "入库库房",
  "备货数量",
  "对应采购",
  "对应运营",
  "部门",
  "备货类型",
  "下单日期",
  "预计到货日",
  "预计消耗周期(天)",
  "计划状态",
  "是否验货",
  "备注",
] as const;

export const MAX_REPLENISHMENT_IMPORT_ROWS = 200;
export const MAX_REPLENISHMENT_IMPORT_BYTES = 4 * 1024 * 1024;

export type ReplenishmentImportRow = {
  productCode: string;
  warehouse: string;
  plannedQuantity: number;
  buyer: string;
  operatorName: string;
  department: string;
  planType: string;
  orderDate: string | null;
  expectedArrivalDate: string | null;
  expectedConsumptionDays: number | null;
  status: "draft" | "confirmed";
  requiresInspection: boolean;
  notes: string;
};

function text(value: unknown, rowNumber: number, label: string, maximum: number, required = false) {
  if (value === null || value === undefined) value = "";
  if (typeof value !== "string") throw new Error(`第${rowNumber}行“${label}”必须为文本`);
  const normalized = value.trim();
  if (required && !normalized) throw new Error(`第${rowNumber}行“${label}”不能为空`);
  if (normalized.length > maximum) throw new Error(`第${rowNumber}行“${label}”不能超过${maximum}个字符`);
  return normalized;
}

function department(value: unknown, rowNumber: number) {
  const normalized = text(value, rowNumber, "部门", 200);
  if (!normalized) return DEFAULT_REPLENISHMENT_DEPARTMENT;
  if (!(REPLENISHMENT_DEPARTMENTS as readonly string[]).includes(normalized)) {
    throw new Error(`第${rowNumber}行“部门”只能选择：${REPLENISHMENT_DEPARTMENTS.join("、")}`);
  }
  return normalized;
}

function integer(value: unknown, rowNumber: number) {
  if (typeof value === "string" && /^\d+$/.test(value.trim())) value = Number(value.trim());
  if (!Number.isSafeInteger(value) || Number(value) < 1 || Number(value) > 10_000_000) {
    throw new Error(`第${rowNumber}行“备货数量”必须是1到10,000,000之间的整数`);
  }
  return Number(value);
}

function dateValue(value: unknown, rowNumber: number, label: string, date1904 = false): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") {
    const wholeDays = Math.floor(value);
    if (!Number.isFinite(value) || wholeDays < 0 || (!date1904 && wholeDays === 60)) {
      throw new Error(`第${rowNumber}行“${label}”不是有效日期`);
    }
    const base = date1904 ? Date.UTC(1904, 0, 1) : Date.UTC(1899, 11, 31);
    const adjustedDays = date1904 || wholeDays < 60 ? wholeDays : wholeDays - 1;
    const parsed = new Date(base + adjustedDays * 86_400_000);
    if (!Number.isFinite(parsed.getTime()) || parsed.getUTCFullYear() < 1 || parsed.getUTCFullYear() > 9_999) {
      throw new Error(`第${rowNumber}行“${label}”不是有效日期`);
    }
    return `${String(parsed.getUTCFullYear()).padStart(4, "0")}-${String(parsed.getUTCMonth() + 1).padStart(2, "0")}-${String(parsed.getUTCDate()).padStart(2, "0")}`;
  }
  if (value instanceof Date && Number.isFinite(value.getTime())) {
    return `${value.getFullYear().toString().padStart(4, "0")}-${String(value.getMonth() + 1).padStart(2, "0")}-${String(value.getDate()).padStart(2, "0")}`;
  }
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value.trim())) {
    throw new Error(`第${rowNumber}行“${label}”必须使用YYYY-MM-DD日期格式`);
  }
  const normalized = value.trim();
  const parsed = new Date(`${normalized}T00:00:00Z`);
  if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== normalized) {
    throw new Error(`第${rowNumber}行“${label}”不是有效日期`);
  }
  return normalized;
}

function consumptionDays(value: unknown, rowNumber: number) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "string" && /^\d+(?:\.\d)?$/.test(value.trim())) value = Number(value.trim());
  if (
    typeof value !== "number"
    || !Number.isFinite(value)
    || value < 0
    || value > 3_650
    || Math.abs(value * 10 - Math.round(value * 10)) >= 1e-9
  ) {
    throw new Error(`第${rowNumber}行“预计消耗周期(天)”必须是0到3,650之间、最多一位小数的数字`);
  }
  return Math.round(value * 10) / 10;
}

export function parseReplenishmentGrid(grid: unknown[][], options: { date1904?: boolean } = {}): ReplenishmentImportRow[] {
  const populated = grid.filter((row) => row.some((cell) => cell !== null && cell !== undefined && String(cell).trim() !== ""));
  if (populated.length < 2) throw new Error("请在模板中填写至少1行备货计划");
  if (populated.length > MAX_REPLENISHMENT_IMPORT_ROWS + 1) throw new Error(`单次最多导入${MAX_REPLENISHMENT_IMPORT_ROWS}行备货计划`);
  const headers = populated[0].map((value) => String(value ?? "").trim());
  if (headers.length !== REPLENISHMENT_IMPORT_HEADERS.length
    || headers.some((value, index) => value !== REPLENISHMENT_IMPORT_HEADERS[index])) {
    throw new Error(`表头必须依次为：${REPLENISHMENT_IMPORT_HEADERS.join("、")}`);
  }
  const seen = new Set<string>();
  return populated.slice(1).map((row, index) => {
    const rowNumber = index + 2;
    if (row.length > REPLENISHMENT_IMPORT_HEADERS.length
      && row.slice(REPLENISHMENT_IMPORT_HEADERS.length).some((cell) => String(cell ?? "").trim())) {
      throw new Error(`第${rowNumber}行包含模板外字段`);
    }
    const productCode = text(row[0], rowNumber, "货品编码", 100, true);
    const warehouse = text(row[1], rowNumber, "入库库房", 100, true);
    const key = `${warehouse}\u001f${productCode}`;
    if (seen.has(key)) throw new Error(`第${rowNumber}行与前面行重复：同一货品编码和入库库房只能出现一次`);
    seen.add(key);
    const statusLabel = text(row[10], rowNumber, "计划状态", 10);
    if (statusLabel && !["草稿", "已确认"].includes(statusLabel)) {
      throw new Error(`第${rowNumber}行“计划状态”只能填写草稿或已确认`);
    }
    const inspectionLabel = text(row[11], rowNumber, "是否验货", 10);
    if (inspectionLabel && !["是", "否"].includes(inspectionLabel)) {
      throw new Error(`第${rowNumber}行“是否验货”只能填写是或否`);
    }
    return {
      productCode,
      warehouse,
      plannedQuantity: integer(row[2], rowNumber),
      buyer: text(row[3], rowNumber, "对应采购", 200),
      operatorName: text(row[4], rowNumber, "对应运营", 200),
      department: department(row[5], rowNumber),
      planType: text(row[6], rowNumber, "备货类型", 100),
      orderDate: dateValue(row[7], rowNumber, "下单日期", options.date1904),
      expectedArrivalDate: dateValue(row[8], rowNumber, "预计到货日", options.date1904),
      expectedConsumptionDays: consumptionDays(row[9], rowNumber),
      status: statusLabel === "草稿" ? "draft" : "confirmed",
      requiresInspection: inspectionLabel === "是",
      notes: text(row[12], rowNumber, "备注", 1_000),
    };
  });
}

export function parseReplenishmentWorkbook(bytes: ArrayBuffer): ReplenishmentImportRow[] {
  if (bytes.byteLength < 1 || bytes.byteLength > MAX_REPLENISHMENT_IMPORT_BYTES) throw new Error("工作簿不能超过4MiB");
  let entries = 0;
  let expanded = 0;
  unzipSync(new Uint8Array(bytes), {
    filter(file) {
      entries += 1;
      expanded += file.originalSize;
      if (entries > 100 || expanded > 16 * 1024 * 1024 || file.originalSize > 8 * 1024 * 1024) {
        throw new Error("工作簿解压内容超过安全上限");
      }
      return false;
    },
  });
  // Keep Excel dates as serial numbers and decode their calendar components.
  // Converting them to JavaScript Date first can round an
  // exact local midnight to 23:59:59.999 on the previous day in UTC+8.
  const workbook = read(bytes, { type: "array", cellFormula: true, cellDates: false, sheetRows: MAX_REPLENISHMENT_IMPORT_ROWS + 2 });
  const sheet = workbook.Sheets["备货计划导入"];
  if (!sheet) throw new Error("工作簿必须包含名为“备货计划导入”的工作表");
  const range = utils.decode_range(sheet["!fullref"] || sheet["!ref"] || "A1");
  if (range.e.r > MAX_REPLENISHMENT_IMPORT_ROWS || range.e.c >= REPLENISHMENT_IMPORT_HEADERS.length) {
    throw new Error(`导入表超过${MAX_REPLENISHMENT_IMPORT_ROWS}行或包含模板外的列`);
  }
  for (const [key, cell] of Object.entries(sheet)) {
    if (!key.startsWith("!") && cell && typeof cell === "object" && "f" in cell) {
      throw new Error("备货计划导入不接受公式，请粘贴为值");
    }
  }
  return parseReplenishmentGrid(
    utils.sheet_to_json<unknown[]>(sheet, { header: 1, defval: "", raw: true }),
    { date1904: workbook.Workbook?.WBProps?.date1904 === true },
  );
}

const OPTION_SHEET_NAME = "下拉选项";
const IMPORT_SHEET_NAME = "备货计划导入";
const OPTION_LIMIT = 100;
const WAREHOUSE_OPTION_LIMIT = 1000;
const OPTION_TEXT_LIMIT = 200;

function cleanChoices(values: unknown, limit = OPTION_LIMIT): string[] {
  if (!Array.isArray(values)) return [];
  return values
    .filter((value): value is string => typeof value === "string")
    .map((value) => value.trim())
    .filter((value) => value && value.length <= OPTION_TEXT_LIMIT)
    .slice(0, limit);
}

function xmlEscape(value: string) {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    // XML 1.0 forbids most control characters.
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, "");
}

type ListValidation = {
  column: string;
  listColumn: string;
  length: number;
  strict: boolean;
  title: string;
  prompt: string;
};

const LAST_DATA_ROW = MAX_REPLENISHMENT_IMPORT_ROWS + 1;

function validationXml(validations: ListValidation[], dateColumns: string[]) {
  const items = validations.map((item) => {
    const style = item.strict ? "" : ' errorStyle="warning"';
    const error = item.strict ? "请从下拉列表中选择" : "该值不在下拉列表中，确认无误可继续使用";
    return `<dataValidation type="list"${style} allowBlank="1" showInputMessage="1" showErrorMessage="1"`
      + ` errorTitle="${xmlEscape(item.title)}" error="${xmlEscape(error)}"`
      + ` promptTitle="${xmlEscape(item.title)}" prompt="${xmlEscape(item.prompt)}"`
      + ` sqref="${item.column}2:${item.column}${LAST_DATA_ROW}">`
      + `<formula1>${xmlEscape(`'${OPTION_SHEET_NAME}'!$${item.listColumn}$2:$${item.listColumn}$${item.length + 1}`)}</formula1></dataValidation>`;
  });
  for (const column of dateColumns) {
    items.push(
      `<dataValidation type="date" operator="between" errorStyle="warning" allowBlank="1" showInputMessage="1" showErrorMessage="1"`
      + ` errorTitle="日期格式" error="请填写有效日期，例如2026-09-10"`
      + ` promptTitle="日期" prompt="格式YYYY-MM-DD，例如2026-09-10"`
      + ` sqref="${column}2:${column}${LAST_DATA_ROW}"><formula1>36526</formula1><formula2>73050</formula2></dataValidation>`,
    );
  }
  return items.length ? `<dataValidations count="${items.length}">${items.join("")}</dataValidations>` : "";
}

// Elements that must follow <dataValidations> in CT_Worksheet.
const AFTER_DATA_VALIDATIONS = /<(hyperlinks|printOptions|pageMargins|pageSetup|headerFooter|rowBreaks|colBreaks|customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|legacyDrawingHF|drawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)[\s/>]/;

export function injectDataValidations(xlsx: Uint8Array, sheetName: string, xml: string): Uint8Array {
  if (!xml) return xlsx;
  const files = unzipSync(xlsx);
  const workbookXml = strFromU8(files["xl/workbook.xml"] ?? new Uint8Array());
  const relsXml = strFromU8(files["xl/_rels/workbook.xml.rels"] ?? new Uint8Array());
  const sheetTag = [...workbookXml.matchAll(/<sheet\b[^>]*>/g)].map((m) => m[0])
    .find((tag) => new RegExp(`\\bname="${xmlEscape(sheetName)}"`).test(tag));
  const relId = sheetTag?.match(/\br:id="([^"]+)"/)?.[1];
  const relTag = relId
    ? [...relsXml.matchAll(/<Relationship\b[^>]*>/g)].map((m) => m[0]).find((tag) => tag.includes(`Id="${relId}"`))
    : undefined;
  const target = relTag?.match(/\bTarget="([^"]+)"/)?.[1];
  if (!target) throw new Error("无法定位备货计划导入工作表");
  const path = target.startsWith("/") ? target.slice(1) : `xl/${target}`;
  const sheetBytes = files[path];
  if (!sheetBytes) throw new Error("无法定位备货计划导入工作表文件");
  const sheetXml = strFromU8(sheetBytes);
  const dataEnd = sheetXml.indexOf("</sheetData>");
  if (dataEnd < 0) throw new Error("备货计划导入工作表结构异常");
  const searchFrom = dataEnd + "</sheetData>".length;
  const following = sheetXml.slice(searchFrom).match(AFTER_DATA_VALIDATIONS);
  const insertAt = following && following.index !== undefined
    ? searchFrom + following.index
    : sheetXml.lastIndexOf("</worksheet>");
  if (insertAt < searchFrom) throw new Error("备货计划导入工作表结构异常");
  files[path] = strToU8(sheetXml.slice(0, insertAt) + xml + sheetXml.slice(insertAt));
  return zipSync(files);
}

export function replenishmentTemplateWorkbook(options: Partial<ReplenishmentFieldOptions> & { warehousesTruncated?: boolean } = {}): Uint8Array {
  const warehouses = cleanChoices(options.warehouses, WAREHOUSE_OPTION_LIMIT);
  const buyers = cleanChoices(options.buyers);
  const operators = cleanChoices(options.operators);
  const planTypes = mergeReplenishmentChoices(REPLENISHMENT_PLAN_TYPE_PRESETS, cleanChoices(options.planTypes)).slice(0, OPTION_LIMIT);
  const departments = [...REPLENISHMENT_DEPARTMENTS] as string[];
  const statuses = [...REPLENISHMENT_PLAN_STATUS_LABELS] as string[];
  const inspections = [...REPLENISHMENT_INSPECTION_LABELS] as string[];
  const workbook = utils.book_new();
  const importSheet = utils.aoa_to_sheet([[...REPLENISHMENT_IMPORT_HEADERS]]);
  for (let row = 2; row <= LAST_DATA_ROW; row += 1) {
    importSheet[`A${row}`] = { t: "s", v: "", z: "@" };
    importSheet[`H${row}`] = { t: "s", v: "", z: "yyyy-mm-dd" };
    importSheet[`I${row}`] = { t: "s", v: "", z: "yyyy-mm-dd" };
  }
  importSheet["!ref"] = `A1:M${LAST_DATA_ROW}`;
  importSheet["!cols"] = REPLENISHMENT_IMPORT_HEADERS.map((header, index) => ({ wch: index === 0 ? 22 : Math.max(14, header.length * 2 + 2) }));
  importSheet["!autofilter"] = { ref: "A1:M1" };
  utils.book_append_sheet(workbook, importSheet, IMPORT_SHEET_NAME);
  const instructions = utils.aoa_to_sheet([
    ["填写说明", "内容"],
    ["必填字段", "货品编码、入库库房、备货数量"],
    ["货品与仓库", "必须存在于系统最新库存快照，系统会回填货品名称、品牌、供应商、库存和近30天销量"],
    ["下拉选择", "入库库房、部门、计划状态、是否验货为下拉，只能选择列表中的值；对应采购、对应运营、备货类型也可下拉选择"],
    ["手填新值", "对应采购、对应运营、备货类型不在列表中时，可手填新值（Excel 提示后选“是”确认）；对应运营有多人时可填“张三、李四”"],
    ["部门", "只能选择：志高项目组、自品牌项目组、佛山市亿用电器科技有限公司-运营部。单独的“运营部”在钉钉中存在多个同名部门，无法同步，所以不能填写；留空默认“志高项目组”"],
    ["计划状态", "填写“草稿”或“已确认”；留空默认“已确认”。导入不会自动发送钉钉"],
    ["是否验货", "填写“是”或“否”；留空默认“否”"],
    ["日期", "使用YYYY-MM-DD格式，例如2026-09-10"],
    ["批量提交", "导入后勾选多条已确认计划，点击“批量提交钉钉表”"],
    ["安全限制", `单次最多${MAX_REPLENISHMENT_IMPORT_ROWS}行；不接受公式、重复货品与仓库组合或额外列`],
    ["下拉选项表", "工作簿中隐藏的“下拉选项”工作表保存下拉数据，请勿修改或删除"],
  ]);
  instructions["!cols"] = [{ wch: 18 }, { wch: 88 }];
  utils.book_append_sheet(workbook, instructions, "填写说明");
  const lists = [warehouses, buyers, operators, planTypes, departments, statuses, inspections];
  const listColumns = ["A", "B", "C", "D", "E", "F", "G"];
  const headers = ["入库库房", "对应采购", "对应运营", "备货类型", "部门", "计划状态", "是否验货"];
  const depth = Math.max(...lists.map((list) => list.length));
  const optionRows: string[][] = [headers];
  for (let index = 0; index < depth; index += 1) optionRows.push(lists.map((list) => list[index] ?? ""));
  const optionSheet = utils.aoa_to_sheet(optionRows);
  utils.book_append_sheet(workbook, optionSheet, OPTION_SHEET_NAME);
  workbook.Workbook = { Sheets: [{ Hidden: 0 }, { Hidden: 0 }, { Hidden: 1 }] };
  const validations: ListValidation[] = [];
  const add = (column: string, listIndex: number, strict: boolean, title: string, prompt: string) => {
    if (!lists[listIndex].length) return;
    validations.push({ column, listColumn: listColumns[listIndex], length: lists[listIndex].length, strict, title, prompt });
  };
  add("B", 0, options.warehousesTruncated !== true, "入库库房", options.warehousesTruncated === true ? "库房较多，列表只含部分；可下拉选择，也可手填" : "请从下拉列表选择");
  add("D", 1, false, "对应采购", "可下拉选择，也可手填新名字");
  add("E", 2, false, "对应运营", "可下拉选择；多人可手填“张三、李四”");
  add("F", 4, true, "部门", "只能选择列表中的部门");
  add("G", 3, false, "备货类型", "可下拉选择，也可手填新类型");
  add("K", 5, true, "计划状态", "草稿或已确认，留空默认已确认");
  add("L", 6, true, "是否验货", "是或否，留空默认否");
  const bytes = write(workbook, { type: "array", bookType: "xlsx" }) as ArrayBuffer | Uint8Array | number[];
  const output = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  return injectDataValidations(output, IMPORT_SHEET_NAME, validationXml(validations, ["H", "I"]));
}
