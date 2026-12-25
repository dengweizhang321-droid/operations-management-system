import assert from "node:assert/strict";
import test from "node:test";

import { parseInventoryStockXlsx } from "../lib/imports/inventory-stock";
import { createXlsxWorkbookBytes } from "../lib/imports/xlsx-write";
import type { XlsxCellValue } from "../lib/imports/xlsx";

const HEADERS = ["仓库", "货品编号", "货品名称", "库存数量", "可用库存", "固定成本价"];

function parse(headers: string[], rows: XlsxCellValue[][]) {
  return parseInventoryStockXlsx(createXlsxWorkbookBytes([{ name: "库存", rows: [headers, ...rows] }]));
}

test("入库申请只作参考：缺列为 null，空单元格为 0，坏值记提示但不挡导入", () => {
  const missing = parse(HEADERS, [["广东仓", "SKU-1", "货品", 10, 10, 20]]);
  assert.equal(missing.coverage.hasStockInQuantity, false);
  assert.equal(missing.rows[0]!.stockInQuantity, null);

  const parsed = parse([...HEADERS, "入库申请"], [
    ["广东仓", "SKU-1", "货品", 10, 10, 20, 499.6],
    ["广东仓", "SKU-2", "货品", 10, 10, 20, ""],
    ["广东仓", "SKU-3", "货品", 10, 10, 20, "待定"],
    ["广东仓", "SKU-4", "货品", 10, 10, 20, -5],
  ]);
  assert.equal(parsed.coverage.hasStockInQuantity, true);
  assert.deepEqual(parsed.errors, []);
  assert.deepEqual(parsed.rows.map((row) => row.stockInQuantity), [500, 0, null, null]);
  assert.deepEqual(parsed.warnings.map((warning) => warning.code), ["INVALID_STOCK_IN_QUANTITY", "INVALID_STOCK_IN_QUANTITY"]);
  assert.equal(parsed.totals.inTransitQuantity, 0);
});
