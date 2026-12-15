import assert from "node:assert/strict";
import { describe, it } from "node:test";
import * as XLSX from "xlsx";

import {
  buildCsvContent,
  buildExcelWorkbookBytes,
  detectMemoryRiskHint,
  formatCentsToYuan,
  formatScheduleWeekday,
  shouldPreserveExcelText,
} from "../lib/ai/ux-helpers";

describe("Batch 3 AI UX helpers", () => {
  it("formats schedule weekdays 1..7 in Chinese instead of raw digits", () => {
    assert.equal(formatScheduleWeekday(1), "周一");
    assert.equal(formatScheduleWeekday(5), "周五");
    assert.equal(formatScheduleWeekday(7), "周日");
    assert.equal(formatScheduleWeekday(9), "第9天");
  });

  it("formats raw cents to human-readable RMB yuan", () => {
    assert.equal(formatCentsToYuan(123456), "¥1,234.56");
    assert.equal(formatCentsToYuan(0), "¥0.00");
    assert.equal(formatCentsToYuan(null), "不可合计或测算");
    assert.equal(formatCentsToYuan(undefined), "不可合计或测算");
  });

  it("detects transient dates and numeric KPIs in personal memory drafts", () => {
    assert.match(detectMemoryRiskHint("2026-12-15 京东旗舰店销量很好") ?? "", /日期/);
    assert.match(detectMemoryRiskHint("昨天退货率偏高") ?? "", /日期/);
    assert.match(detectMemoryRiskHint("净销售额 12.5万元，毛利率 32%") ?? "", /金额|数值/);
    assert.equal(detectMemoryRiskHint("汇报时先给结论，金额统一折算为万元并列出口径说明"), null);
  });

  it("protects long numeric IDs and leading zeros in native XLSX export", () => {
    assert.equal(shouldPreserveExcelText("10008945123456"), true);
    assert.equal(shouldPreserveExcelText("001234"), true);
    assert.equal(shouldPreserveExcelText("=SUM(A1:A2)"), true);
    assert.equal(shouldPreserveExcelText("12345.67"), false);

    const bytes = buildExcelWorkbookBytes(
      ["商品SKU", "规格码", "净销售额(元)", "名称"],
      [
        ["10008945123456", "001234", 54321.5, "电压力锅"],
        ["2000123456789012", "008899", 12000, "空气炸锅"],
      ],
      "品类明细:测试/sheet",
    );
    assert.ok(bytes.byteLength > 200);

    const wb = XLSX.read(bytes, { type: "array" });
    assert.equal(wb.SheetNames.length, 1);
    const sheet = wb.Sheets[wb.SheetNames[0]!]!;
    // Long SKU and leading-zero spec code stay string cells ('s'), never coerced to float/scientific notation!
    assert.equal(sheet.A2?.t, "s");
    assert.equal(sheet.A2?.v, "10008945123456");
    assert.equal(sheet.B2?.t, "s");
    assert.equal(sheet.B2?.v, "001234");
    assert.equal(sheet.A3?.t, "s");
    assert.equal(sheet.A3?.v, "2000123456789012");
    assert.equal(sheet.C2?.t, "n");
    assert.equal(sheet.C2?.v, 54321.5);
  });

  it("builds UTF-8 BOM CSV and neutralizes formula injection", () => {
    const csv = buildCsvContent(["名称", "值"], [["=cmd|' /C calc'!A0", "1,234"], ["正常", "-12.5"]]);
    assert.ok(csv.startsWith("\uFEFF"));
    assert.ok(csv.includes("'=cmd|' /C calc'!A0,\"1,234\""));
    assert.ok(csv.includes("正常,-12.5"));
  });
});
