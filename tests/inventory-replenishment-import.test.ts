import assert from "node:assert/strict";
import test from "node:test";
import { strFromU8, unzipSync } from "fflate";
import * as XLSX from "xlsx";

import {
  parseReplenishmentGrid,
  parseReplenishmentWorkbook,
  replenishmentTemplateWorkbook,
  REPLENISHMENT_IMPORT_HEADERS,
} from "../lib/inventory/replenishment-workbook";

test("备货计划导入模板保留文本编码并按默认已确认解析", () => {
  const workbook = XLSX.read(replenishmentTemplateWorkbook(), { type: "array" });
  assert.deepEqual(workbook.SheetNames, ["备货计划导入", "填写说明", "下拉选项"]);
  const sheet = workbook.Sheets["备货计划导入"];
  XLSX.utils.sheet_add_aoa(sheet, [[
    "00123", "广东仓", 18, "采购甲", "运营甲", "", "日常备货",
    "2026-09-10", "2026-09-18", 45.5, "", "是", "优先安排",
  ]], { origin: "A2" });
  const bytes = XLSX.write(workbook, { type: "array", bookType: "xlsx" }) as ArrayBuffer;

  const [row] = parseReplenishmentWorkbook(bytes);

  assert.equal(row.productCode, "00123");
  assert.equal(row.status, "confirmed");
  assert.equal(row.department, "志高项目组");
  assert.equal(row.requiresInspection, true);
  assert.equal(row.expectedConsumptionDays, 45.5);
  assert.equal(row.orderDate, "2026-09-10");
  assert.equal(row.expectedArrivalDate, "2026-09-18");
});

test("备货计划 Excel 日期单元格按原日历日期导入，不因时区提前一天", () => {
  const workbook = XLSX.utils.book_new();
  const sheet = XLSX.utils.aoa_to_sheet([
    [...REPLENISHMENT_IMPORT_HEADERS],
    ["P1", "广东仓", 10, "", "", "", "", new Date(2026, 8, 10), new Date(2026, 8, 18), "", "草稿", "", ""],
  ]);
  sheet.H2.z = "yyyy-mm-dd";
  sheet.I2.z = "yyyy-mm-dd";
  XLSX.utils.book_append_sheet(workbook, sheet, "备货计划导入");
  const bytes = XLSX.write(workbook, { type: "array", bookType: "xlsx" }) as ArrayBuffer;

  const [row] = parseReplenishmentWorkbook(bytes);

  assert.equal(row.orderDate, "2026-09-10");
  assert.equal(row.expectedArrivalDate, "2026-09-18");
});

test("备货计划导入拒绝重复规格、公式和模板外字段", () => {
  assert.throws(() => parseReplenishmentGrid([
    [...REPLENISHMENT_IMPORT_HEADERS],
    ["P1", "广东仓", 10],
    ["P1", "广东仓", 20],
  ]), /重复/);

  const workbook = XLSX.utils.book_new();
  const sheet = XLSX.utils.aoa_to_sheet([
    [...REPLENISHMENT_IMPORT_HEADERS],
    ["P1", "广东仓", 10],
  ]);
  sheet.C2 = { t: "n", f: "1+9", v: 10 };
  XLSX.utils.book_append_sheet(workbook, sheet, "备货计划导入");
  const bytes = XLSX.write(workbook, { type: "array", bookType: "xlsx" }) as ArrayBuffer;
  assert.throws(() => parseReplenishmentWorkbook(bytes), /不接受公式/);

  assert.throws(() => parseReplenishmentGrid([
    [...REPLENISHMENT_IMPORT_HEADERS],
    ["P1", "广东仓", 10, "", "", "", "", "", "", "", "", "", "", "多余"],
  ]), /模板外字段/);
});

function templateSheetXml(options?: Parameters<typeof replenishmentTemplateWorkbook>[0]) {
  const bytes = replenishmentTemplateWorkbook(options);
  const files = unzipSync(bytes);
  const workbookXml = strFromU8(files["xl/workbook.xml"]);
  const rid = workbookXml.match(/<sheet [^>]*name="备货计划导入"[^>]*r:id="([^"]+)"/)?.[1];
  assert.ok(rid);
  const rels = strFromU8(files["xl/_rels/workbook.xml.rels"]);
  const target = rels.match(new RegExp(`<Relationship [^>]*Id="${rid}"[^>]*Target="([^"]+)"`))?.[1]
    ?? rels.match(new RegExp(`<Relationship [^>]*Target="([^"]+)"[^>]*Id="${rid}"`))?.[1];
  assert.ok(target);
  return { bytes, workbookXml, sheetXml: strFromU8(files[target.startsWith("/") ? target.slice(1) : `xl/${target}`]) };
}

test("备货计划模板带下拉校验、隐藏选项表且仍可解析", () => {
  const { bytes, workbookXml, sheetXml } = templateSheetXml({
    warehouses: ["广东仓", "京东仓"],
    buyers: ["采购甲"],
    operators: ["运营甲", "运营乙"],
    planTypes: ["补货", "常规"],
  });
  const book = XLSX.read(bytes, { type: "array" });
  assert.deepEqual(
    XLSX.utils.sheet_to_json<string[]>(book.Sheets["备货计划导入"], { header: 1 })[0],
    [...REPLENISHMENT_IMPORT_HEADERS],
  );
  assert.equal(book.Workbook?.Sheets?.[2]?.Hidden, 1);
  assert.match(workbookXml, /name="下拉选项"[^>]*state="hidden"/);
  const optionRows = XLSX.utils.sheet_to_json<string[]>(book.Sheets["下拉选项"], { header: 1 });
  assert.deepEqual(optionRows[0], ["入库库房", "对应采购", "对应运营", "备货类型", "部门", "计划状态", "是否验货"]);
  assert.deepEqual(optionRows.map((row) => row[3]).slice(1), ["常规", "促销", "新品首单", "活动", "补货"]);
  assert.match(sheetXml, /<dataValidations count="9">/);
  assert.match(sheetXml, /sqref="B2:B201"><formula1>'下拉选项'!\$A\$2:\$A\$3<\/formula1>/);
  assert.match(sheetXml, /errorStyle="warning"[^>]*sqref="E2:E201"/);
  assert.match(sheetXml, /sqref="F2:F201"><formula1>'下拉选项'!\$E\$2:\$E\$4/);
  assert.doesNotMatch(sheetXml.match(/<dataValidation [^>]*sqref="K2:K201"/)?.[0] ?? "", /errorStyle/);
  // OOXML order: autoFilter < dataValidations < pageMargins, all after sheetData.
  const position = (tag: string) => sheetXml.indexOf(tag);
  assert.ok(position("</sheetData>") < position("<autoFilter"));
  assert.ok(position("<autoFilter") < position("<dataValidations"));
  if (position("<pageMargins") >= 0) assert.ok(position("<dataValidations") < position("<pageMargins"));
  assert.ok(position("</dataValidations>") < position("</worksheet>"));
  assert.doesNotThrow(() => {
    const sheet = book.Sheets["备货计划导入"];
    XLSX.utils.sheet_add_aoa(sheet, [["P1", "广东仓", 3]], { origin: "A2" });
    parseReplenishmentWorkbook(XLSX.write(book, { type: "array", bookType: "xlsx" }) as ArrayBuffer);
  });
});

test("备货计划模板在选项为空时跳过对应校验且不生成空区域", () => {
  const { sheetXml } = templateSheetXml();
  assert.doesNotMatch(sheetXml, /sqref="[BDE]2:[BDE]201"/);
  assert.match(sheetXml, /sqref="F2:F201"/);
  assert.match(sheetXml, /sqref="G2:G201"/);
  assert.match(sheetXml, /sqref="K2:K201"/);
  assert.match(sheetXml, /sqref="L2:L201"/);
  assert.doesNotMatch(sheetXml, /\$2:\$[A-G]\$1</);
});

test("备货计划模板选项文本做XML转义", () => {
  const { sheetXml, bytes } = templateSheetXml({ warehouses: ['A&B<仓>"'] });
  assert.match(sheetXml, /<dataValidations/);
  const book = XLSX.read(bytes, { type: "array" });
  assert.equal(XLSX.utils.sheet_to_json<string[]>(book.Sheets["下拉选项"], { header: 1 })[1][0], 'A&B<仓>"');
});

test("备货计划导入部门只接受固定选项，留空默认志高项目组", () => {
  const header = [...REPLENISHMENT_IMPORT_HEADERS];
  const row = (department: string) => ["P1", "广东仓", 1, "", "", department, "", "", "", "", "", "", ""];
  assert.equal(parseReplenishmentGrid([header, row("")])[0].department, "志高项目组");
  assert.equal(parseReplenishmentGrid([header, row("自品牌项目组")])[0].department, "自品牌项目组");
  assert.throws(
    () => parseReplenishmentGrid([header, row("运营部")]),
    /第2行“部门”只能选择：志高项目组、自品牌项目组、佛山市亿用电器科技有限公司-运营部/,
  );
});

test("备货计划模板库房列表被截断时库房校验改为warning", () => {
  const strict = templateSheetXml({ warehouses: ["甲仓"] }).sheetXml.match(/<dataValidation [^>]*sqref="B2:B201"/)?.[0] ?? "";
  assert.doesNotMatch(strict, /errorStyle/);
  const loose = templateSheetXml({ warehouses: ["甲仓"], warehousesTruncated: true }).sheetXml.match(/<dataValidation [^>]*sqref="B2:B201"/)?.[0] ?? "";
  assert.match(loose, /errorStyle="warning"/);
  const many = Array.from({ length: 1200 }, (_, index) => `仓${index}`);
  const { bytes } = templateSheetXml({ warehouses: many });
  const rows = XLSX.utils.sheet_to_json<string[]>(XLSX.read(bytes, { type: "array" }).Sheets["下拉选项"], { header: 1 });
  assert.equal(rows.length, 1001);
});
