import assert from "node:assert/strict";
import test from "node:test";
import { parseErpReferenceXlsx, type ProductMasterRow } from "../lib/imports/erp-reference";
import { createXlsxWorkbookBytes } from "../lib/imports/xlsx-write";

const COST_HEADER_ALIASES = [
  "固定成本价",
  "固定成本价(元)",
  "固定成本价（元）",
  "成本价",
  "成本价(元)",
  "单位成本",
  "单位成本(元)",
  "含税成本价",
  "含税成本价(元)",
  "参考成本",
  "参考成本(元)",
  "采购价",
  "采购价(元)",
  "固定成本",
  "标准成本",
] as const;

test("吉客云货品导出支持多种中文成本表头并解析为整数分", () => {
  for (const header of COST_HEADER_ALIASES) {
    const workbook = createXlsxWorkbookBytes([{
      name: "货品档案",
      rows: [
        ["货品编号", "货品名称", "品牌", "规格", "分类", header],
        ["SKU-COST-1", "商用净水器", "志高", "800G", "净水设备", "￥1,234.56元"],
        ["SKU-COST-2", "商用滤芯", "志高", "标准", "配件", 88.5],
      ],
    }]);

    const parsed = parseErpReferenceXlsx("products", workbook);
    assert.deepEqual(parsed.errors, [], `header=${header}`);
    assert.equal(parsed.rows.length, 2, `header=${header}`);
    assert.equal(parsed.totals.productCount, 2, `header=${header}`);
    assert.equal(parsed.totals.costRowCount, 2, `header=${header}`);

    const rows = parsed.rows as ProductMasterRow[];
    assert.equal(rows[0].unitCostCents, 123_456, `header=${header}`);
    assert.equal(rows[1].unitCostCents, 8_850, `header=${header}`);
  }
});

test("货品成本为空、0、负数、非数字或超界时不阻断导入且不附带 unitCostCents", () => {
  const workbook = createXlsxWorkbookBytes([{
    name: "货品档案",
    rows: [
      ["货品编号", "货品名称", "固定成本价"],
      ["SKU-VALID-MIN", "最小有效成本", 0.005],
      ["SKU-VALID-MAX", "最大有效成本", 10_000_000_000],
      ["SKU-EMPTY", "空成本", ""],
      ["SKU-ZERO", "零成本", 0],
      ["SKU-ZERO-STR", "字符串零成本", "0.00"],
      ["SKU-TINY-ROUND-ZERO", "四舍五入为零", 0.001],
      ["SKU-NEG", "负成本", -18.5],
      ["SKU-NEG-CCY", "带币种负成本", "￥-18.50"],
      ["SKU-ACCT-NEG-1", "会计括号负数", "(100)"],
      ["SKU-ACCT-NEG-2", "全角括号负数", "（18.50）"],
      ["SKU-ACCT-NEG-3", "括号币种负数", "(￥120.00)"],
      ["SKU-PAREN-NOTE", "含括号备注", "120(2026)"],
      ["SKU-HEX", "十六进制字面量", "0x10"],
      ["SKU-BIN", "二进制字面量", "0b1010"],
      ["SKU-TEXT", "非法文本", "待核价"],
      ["SKU-OVERFLOW", "超界成本", "10000000000.01"],
      ["SKU-HUGE", "科学计数超界", "1e25"],
    ],
  }]);

  const parsed = parseErpReferenceXlsx("products", workbook);
  assert.deepEqual(parsed.errors, []);
  assert.equal(parsed.rows.length, 17);
  assert.equal(parsed.totals.sourceRowCount, 17);
  assert.equal(parsed.totals.productCount, 17);
  assert.equal(parsed.totals.costRowCount, 2);

  const byCode = new Map((parsed.rows as ProductMasterRow[]).map((row) => [row.productCode, row]));
  assert.equal(byCode.get("SKU-VALID-MIN")?.unitCostCents, 1);
  assert.equal(byCode.get("SKU-VALID-MAX")?.unitCostCents, 10 ** 12);

  for (const invalidCode of [
    "SKU-EMPTY",
    "SKU-ZERO",
    "SKU-ZERO-STR",
    "SKU-TINY-ROUND-ZERO",
    "SKU-NEG",
    "SKU-NEG-CCY",
    "SKU-ACCT-NEG-1",
    "SKU-ACCT-NEG-2",
    "SKU-ACCT-NEG-3",
    "SKU-PAREN-NOTE",
    "SKU-HEX",
    "SKU-BIN",
    "SKU-TEXT",
    "SKU-OVERFLOW",
    "SKU-HUGE",
  ]) {
    const row = byCode.get(invalidCode);
    assert.ok(row, `missing ${invalidCode}`);
    assert.equal("unitCostCents" in row, false, `${invalidCode} should not have unitCostCents key`);
    assert.equal(row.unitCostCents, undefined);
  }
});

test("货品表无成本列或存在重复货品编号时 totals.costRowCount 按去重后末行准确统计", () => {
  const noCostWorkbook = createXlsxWorkbookBytes([{
    name: "货品档案",
    rows: [
      ["货品编号", "货品名称"],
      ["SKU-NO-COL-1", "无成本列货品"],
    ],
  }]);
  const noCostParsed = parseErpReferenceXlsx("products", noCostWorkbook);
  assert.deepEqual(noCostParsed.errors, []);
  assert.equal(noCostParsed.totals.costRowCount, 0);
  assert.equal("unitCostCents" in (noCostParsed.rows[0] as ProductMasterRow), false);

  const dedupWorkbook = createXlsxWorkbookBytes([{
    name: "货品档案",
    rows: [
      ["货品编号", "货品名称", "采购价"],
      ["SKU-DUP-CLEAR", "重复清零", 50],
      ["SKU-DUP-CLEAR", "重复清零", 0],
      ["SKU-DUP-SET", "重复补齐", ""],
      ["SKU-DUP-SET", "重复补齐", 125.4],
    ],
  }]);
  const dedupParsed = parseErpReferenceXlsx("products", dedupWorkbook);
  assert.deepEqual(dedupParsed.errors, []);
  assert.equal(dedupParsed.totals.sourceRowCount, 4);
  assert.equal(dedupParsed.totals.productCount, 2);
  assert.equal(dedupParsed.totals.costRowCount, 1);

  const byCode = new Map((dedupParsed.rows as ProductMasterRow[]).map((row) => [row.productCode, row]));
  assert.equal("unitCostCents" in byCode.get("SKU-DUP-CLEAR")!, false);
  assert.equal(byCode.get("SKU-DUP-SET")?.unitCostCents, 12_540);
});

test("货品表存在多个成本列时按别名优先级选取（固定成本价优先于参考成本，成本价优先于采购价）", () => {
  const wb1 = createXlsxWorkbookBytes([{
    name: "货品档案",
    rows: [
      ["货品编号", "货品名称", "参考成本", "固定成本价"],
      ["SKU-PRIO-1", "商用净水机", 99.9, 156.8],
    ],
  }]);
  const p1 = parseErpReferenceXlsx("products", wb1);
  assert.deepEqual(p1.errors, []);
  assert.equal((p1.rows[0] as ProductMasterRow).unitCostCents, 15_680);

  const wb2 = createXlsxWorkbookBytes([{
    name: "货品档案",
    rows: [
      ["货品编号", "货品名称", "采购价(元)", "成本价(元)"],
      ["SKU-PRIO-2", "商用滤芯", 45, 62.5],
    ],
  }]);
  const p2 = parseErpReferenceXlsx("products", wb2);
  assert.deepEqual(p2.errors, []);
  assert.equal((p2.rows[0] as ProductMasterRow).unitCostCents, 6_250);
});
