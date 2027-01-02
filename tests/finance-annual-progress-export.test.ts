import assert from "node:assert/strict";
import test from "node:test";
import { parseXlsxFirstSheets } from "../lib/imports/xlsx";
import { buildSelectedAnnualReportWorkbook } from "../lib/finance/annual-progress-export";

test("buildSelectedAnnualReportWorkbook includes only selected columns and keeps null actuals blank", () => {
  const bytes = buildSelectedAnnualReportWorkbook({
    year: "2027",
    cutoffMonth: null,
    columns: ["manager", "salesProg", "grossMargin", "smallMargin"],
    scopeNote: "志高项目组全量",
    rows: [
      {
        level: "项目组汇总",
        platform: "志高项目组",
        shopName: "志高项目组目标（19店铺）",
        manager: "邓伟章",
        salesTargetCents: 13_500_000_000,
        netSalesCents: null,
        salesProgress: null,
        profitTargetCents: 910_000_000,
        profitCents: null,
        profitProgress: null,
        targetProfitRateBps: 674,
        actualProfitRateBps: null,
        profitRateGapBps: null,
        targetGmBps: 4_600,
        actualGmBps: null,
        gmGapBps: null,
        targetPromoBps: 550,
        actualPromoBps: null,
        promoGapBps: null,
        coverageText: "暂无财报",
        smallMarginBps: 1_200,
        inventoryCleanupTargetCents: null,
        stagnantInventoryTargetCents: null,
      },
      {
        level: "平台组小计",
        platform: "志高天猫组",
        shopName: "志高天猫组（1/1 设标）",
        manager: "组全口径小计",
        salesTargetCents: 1_000_000,
        netSalesCents: 0,
        salesProgress: 0,
        profitTargetCents: 100_000,
        profitCents: -50_000,
        profitProgress: -0.5,
        targetProfitRateBps: 1_000,
        actualProfitRateBps: null,
        profitRateGapBps: null,
        targetGmBps: 4_500,
        actualGmBps: 4_350,
        gmGapBps: -150,
        targetPromoBps: 500,
        actualPromoBps: 620,
        promoGapBps: 120,
        coverageText: "1/1 设标",
        smallMarginBps: null,
        inventoryCleanupTargetCents: null,
        stagnantInventoryTargetCents: null,
      },
      {
        level: "店铺明细",
        platform: "天猫",
        shopName: "A&B <测试> \"旗舰\" '店'",
        manager: "张三",
        salesTargetCents: 1_000_000,
        netSalesCents: -25_000,
        salesProgress: -0.025,
        profitTargetCents: 100_000,
        profitCents: -50_000,
        profitProgress: -0.5,
        targetProfitRateBps: 1_000,
        actualProfitRateBps: null,
        profitRateGapBps: null,
        targetGmBps: 4_500,
        actualGmBps: 4_350,
        gmGapBps: -150,
        targetPromoBps: 500,
        actualPromoBps: 620,
        promoGapBps: 120,
        coverageText: "已计 1 个月",
        smallMarginBps: 0,
        inventoryCleanupTargetCents: null,
        stagnantInventoryTargetCents: null,
      },
    ],
  });

  const sheets = parseXlsxFirstSheets(bytes, 2);
  assert.equal(sheets.length, 2);
  assert.equal(sheets[0].sheetName, "2027年度目标进度报表");
  assert.deepEqual(sheets[0].rows[0].cells, [
    "层级",
    "平台 / 分组",
    "店铺 / 项目名称",
    "负责人",
    "销售目标（元）",
    "年累计净销售（元）",
    "销售完成率（%）",
    "大毛利率目标（%）",
    "年累计大毛利率（%）",
    "大毛利率差值（pp）",
    "小毛利率目标（%）",
  ]);
  assert.equal(sheets[0].rows[1].cells[3], "邓伟章");
  assert.equal(sheets[0].rows[1].cells[4], 135_000_000);
  assert.equal(sheets[0].rows[1].cells[5], null);
  assert.equal(sheets[0].rows[1].cells[7], 46);
  assert.equal(sheets[0].rows[1].cells[10], 12);
  // Zero and negative values + XML special chars round-trip cleanly.
  assert.equal(sheets[0].rows[2].cells[5], 0);
  assert.equal(sheets[0].rows[2].cells[9], -1.5);
  assert.equal(sheets[0].rows[3].cells[2], "A&B <测试> \"旗舰\" '店'");
  assert.equal(sheets[0].rows[3].cells[5], -250);
  assert.equal(sheets[0].rows[3].cells[6], -2.5);
  assert.equal(sheets[0].rows[3].cells[10], 0);
});
