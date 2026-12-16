import assert from "node:assert/strict";
import { describe, it } from "node:test";
import * as XLSX from "xlsx";

import {
  buildCsvContent,
  buildExcelWorkbookBytes,
  detectMemoryRiskHint,
  formatCentsToYuan,
  formatScheduleWeekday,
  isSummaryTableRow,
  pickChartLabelColumn,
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

  it("excludes summary rows and picks high-cardinality entity column over repeated platform column", () => {
    const columns = ["平台", "店铺", "净销量", "净销售额(元)"];
    const rows = [
      ["天猫", "志高炊之王专卖店", 551, 316514.02],
      ["天猫", "志高亿玖专卖店", 199, 143349.2],
      ["京东", "志高商用设备旗舰店", 230, 192882.66],
      ["京东", "志高切肉机旗舰店", 210, 163520.3],
      ["合计", "4 家店铺", 1190, 816266.18],
    ];
    assert.equal(isSummaryTableRow(rows[0]!, [0, 1]), false);
    assert.equal(isSummaryTableRow(rows[4]!, [0, 1]), true);
    assert.equal(isSummaryTableRow(["**总计**", "", 100, 200], [0, 1]), true);
    assert.equal(isSummaryTableRow(["京东", "小计", 440, 356402.96], [0, 1]), true);

    const nonSummary = rows.filter((r) => !isSummaryTableRow(r, [0, 1]));
    assert.equal(nonSummary.length, 4);
    assert.equal(pickChartLabelColumn(columns, nonSummary, [2, 3]), 1); // 店铺 (index 1), not 平台 (index 0)
  });

  it("strips summary rows from analysis chart points and formats readable markdown for copy/export", async () => {
    const { parse, renderAnalysisFencesToReadableMarkdown } = await import("../lib/ai/codex-analysis");
    const raw = JSON.stringify({
      metrics: [{ label: "总净销售额", value: 356000, unit: "元", change: "同比 +12.5%" }],
      chart: {
        type: "rank",
        title: "店铺净销售额排行",
        unit: "元",
        dimension: "店铺",
        points: [
          { label: "志高商用设备旗舰店", value: 192882 },
          { label: "志高切肉机旗舰店", value: 163118 },
          { label: "合计", value: 356000 },
        ],
      },
      source: "销售事实表",
      asOf: "2026-12-15",
    });
    const parsed = parse(raw);
    assert.ok(parsed?.chart);
    assert.equal(parsed.chart.points.length, 2);
    assert.equal(parsed.chart.total?.label, "合计");
    assert.equal(parsed.chart.total?.value, 356000);

    const readable = renderAnalysisFencesToReadableMarkdown(`简短结论如下。\n\n\`\`\`analysis\n${raw}\n\`\`\``);
    assert.ok(!readable.includes("```analysis"));
    assert.ok(readable.includes("总净销售额：356,000元（同比 +12.5%）"));
    assert.ok(readable.includes("| 志高商用设备旗舰店 | 192,882 |"));
    assert.ok(readable.includes("| 合计 | 356,000 |"));
  });

  it("visibleAiMarkdown isolates closed fenced code blocks containing ** and backticks", async () => {
    const { visibleAiMarkdown } = await import("../lib/ai/stream-markdown");
    const partialText = "```python\nx = a ** 2\n```\n普通正文正在输出";
    const rendered = visibleAiMarkdown(partialText, true);
    assert.equal(rendered, partialText);
    const fourTick = "````markdown\n# 标题";
    assert.equal(visibleAiMarkdown(fourTick, true), "````markdown\n# 标题\n````");
  });

  it("converts plain/comma numeric strings to Excel numeric cells while preserving CSV formula safety", () => {
    const bytes = buildExcelWorkbookBytes(["商品", "金额(元)", "SKU"], [["制冰机", "12,345.67", "10008945123456"]]);
    const wb = XLSX.read(bytes, { type: "array" });
    const sheet = wb.Sheets[wb.SheetNames[0]!]!;
    assert.equal(sheet.B2?.t, "n");
    assert.equal(sheet.B2?.v, 12345.67);
    assert.equal(sheet.C2?.t, "s");

    const csv = buildCsvContent(["指标", "变动"], [["公式注入", " =1+1"], ["同比", "+15.2%"]]);
    assert.ok(csv.includes("' =1+1"));
    assert.ok(csv.includes("同比,+15.2%"));
  });

  it("parseCanvasNumber handles 台/人/次 units and rejects malformed compound text", async () => {
    const { parseCanvasNumber } = await import("../app/ai-artifact-canvas");
    assert.equal(parseCanvasNumber("100台"), 100);
    assert.equal(parseCanvasNumber("12.5万台"), 125000);
    assert.equal(parseCanvasNumber("¥1,234.50元"), 1234.5);
    assert.equal(parseCanvasNumber("12万500元"), null);
    assert.equal(parseCanvasNumber("¥199 ¥299"), null);
  });

  it("formatCodexNoticeMessage translates raw gateway error JSON into human-readable Chinese", async () => {
    const { formatCodexNoticeMessage, piFailureLabel } = await import("../app/ai-pi-agent-view");
    assert.equal(
      formatCodexNoticeMessage('{"error":"codex_guidance_budget"}'),
      "补充规则超出剩余预算，请精简规则或缩短上下文。",
    );
    assert.equal(
      formatCodexNoticeMessage('HTTP 400: {"error":"codex_guidance_blocked"}'),
      "HTTP 400：本轮补充规则已紧急停用，请联系管理员。",
    );
    assert.equal(formatCodexNoticeMessage("普通运行时提示"), "普通运行时提示");
    assert.equal(piFailureLabel("pi_agent_error"), "智能体执行过程中断。");
    assert.ok(piFailureLabel("pi_session_limit")?.includes("关闭环境"));
  });

  it("collectCodexTurns folds transparent pi_session_limit capacity retries into the requeued turn", async () => {
    const { collectCodexTurns } = await import("../app/ai-codex-turns");
    const events = [
      { eventSeq: 1, operationId: null, type: "session_created", data: { engine: "codex" }, createdAt: "2026-12-16T10:00:00Z" },
      { eventSeq: 2, operationId: "op-1", type: "user_message", data: { text: "测试对比" }, createdAt: "2026-12-16T10:00:01Z" },
      { eventSeq: 3, operationId: "op-1", type: "status", data: { status: "running" }, createdAt: "2026-12-16T10:00:01Z" },
      { eventSeq: 4, operationId: "op-1", type: "error", data: { code: "pi_session_limit", capacityRequeuedOperationId: "op-2" }, createdAt: "2026-12-16T10:00:02Z" },
      { eventSeq: 5, operationId: "op-2", type: "status", data: { status: "queued", code: "pi_session_limit_capacity_requeued", requeuedFromOperationId: "op-1" }, createdAt: "2026-12-16T10:00:02Z" },
      { eventSeq: 6, operationId: "op-2", type: "assistant_message", data: { text: "已完成分析", phase: "final_answer" }, createdAt: "2026-12-16T10:00:10Z" },
    ];
    const ops = [
      { id: "op-1", seq: 2, status: "failed", errorCode: "pi_session_limit", createdAt: "2026-12-16T10:00:01Z", updatedAt: "2026-12-16T10:00:02Z" },
      { id: "op-2", seq: 3, status: "succeeded", createdAt: "2026-12-16T10:00:02Z", updatedAt: "2026-12-16T10:00:10Z" },
    ];
    const turns = collectCodexTurns(events as never, ops as never);
    assert.equal(turns.length, 1);
    assert.equal(turns[0]!.id, "op-2");
    assert.equal(turns[0]!.capacityRetried, true);
    assert.equal(turns[0]!.events.some(e => e.type === "user_message" && e.data.text === "测试对比"), true);
  });
});
