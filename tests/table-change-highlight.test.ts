import test from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import AiMarkdown from "../app/ai-markdown";
import { parseAnalysisBlock, renderAnalysisFencesToReadableMarkdown, splitMetricChanges } from "../lib/ai/codex-analysis";
import { highlightTableChangeText, isChangeLabel } from "../lib/ai/table-change-highlight";

test("detects YoY/MoM column and row labels accurately", () => {
  assert.equal(isChangeLabel("同比"), true);
  assert.equal(isChangeLabel("环比变动"), true);
  assert.equal(isChangeLabel("净销售额环比"), true);
  assert.equal(isChangeLabel("YoY"), true);
  assert.equal(isChangeLabel("净销售额"), false);
  assert.equal(isChangeLabel("销售大毛利率"), false);
});

test("highlights positive, negative, flat and inline YoY/MoM tokens without false positives", () => {
  assert.deepEqual(highlightTableChangeText("+12.50%", { inChangeContext: true }), [
    { text: "+12.50%", direction: "up", hasArrow: false },
  ]);
  assert.deepEqual(highlightTableChangeText("-4.30%", { inChangeContext: true }), [
    { text: "-4.30%", direction: "down", hasArrow: false },
  ]);
  assert.deepEqual(highlightTableChangeText("0.00%", { inChangeContext: true }), [
    { text: "0.00%", direction: "flat", hasArrow: true },
  ]);
  assert.deepEqual(highlightTableChangeText("+12,345.67元", { inChangeContext: true }), [
    { text: "+12,345.67元", direction: "up", hasArrow: false },
  ]);
  // Inline parenthetical YoY/MoM inside a regular metric cell
  const inline = highlightTableChangeText("442,005.55元（同比 +12.5%，环比 -3.2%）");
  assert.ok(inline);
  assert.equal(inline.filter((s) => s.direction === "up").length, 1);
  assert.equal(inline.filter((s) => s.direction === "down").length, 1);
  // Must NOT color dates, SKUs, ranges, or unsigned rates
  for (const safe of ["2026-12-16", "ZG-800A", "47.60%", "442,005.55元", "100-200元", "—"]) {
    assert.equal(highlightTableChangeText(safe, { inChangeContext: false }), null, safe);
  }
});

test("AiMarkdown colors YoY/MoM cells in horizontal and vertical tables while keeping plain metrics clean", () => {
  const md = [
    "| 指标 | 本期数值 | 环比 | 同比 |",
    "| --- | ---: | ---: | ---: |",
    "| 净销售额 | 442,005.55元 | +8.20% | -3.15% |",
    "| 销售大毛利率 | 47.60% | +1.25个百分点 | 0.00% |",
    "",
    "| 项目 | 数值 |",
    "| --- | ---: |",
    "| 净销售额环比 | +15,200元 |",
    "| 业务日期 | 2026-12-16 |",
  ].join("\n");
  const html = renderToStaticMarkup(createElement(AiMarkdown, { content: md }));
  assert.match(html, /class="ai-delta-badge" data-direction="up" data-arrow="1">\+8\.20%<\/span>/);
  assert.match(html, /class="ai-delta-badge" data-direction="down" data-arrow="1">-3\.15%<\/span>/);
  assert.match(html, /class="ai-delta-badge" data-direction="up" data-arrow="1">\+1\.25个百分点<\/span>/);
  assert.match(html, /class="ai-delta-badge" data-direction="flat" data-arrow="0">0\.00%<\/span>/);
  assert.match(html, /class="ai-delta-badge" data-direction="up" data-arrow="1">\+15,200元<\/span>/);
  // Plain unsigned margin rate and date must NOT be wrapped in ai-delta-badge
  assert.match(html, /<td[^>]*>47\.60%<\/td>/);
  assert.match(html, /<td[^>]*>2026-12-16<\/td>/);
});

test("KPI cards place MoM above the big number and YoY below it with wan-yuan unit", () => {
  assert.deepEqual(splitMetricChanges({ mom: "环比 +7.83%", yoy: "同比 +12.40%" }), {
    top: "环比 +7.83%",
    bottom: "同比 +12.40%",
  });
  assert.deepEqual(splitMetricChanges({ change: "环比 +9.32%，同比 -1.85%" }), {
    top: "环比 +9.32%",
    bottom: "同比 -1.85%",
  });
  const block = [
    "```analysis",
    JSON.stringify({
      metrics: [
        { label: "正向销售额", value: 48.65, unit: "万元", mom: "环比 +7.83%", yoy: "同比 +12.40%" },
        { label: "净销售额", value: 44.2, unit: "万元", change: "环比 +9.32%，同比 -1.85%" },
      ],
      source: "get_sales_summary",
      asOf: "2026-12-16",
    }),
    "```",
  ].join("\n");
  const parsed = parseAnalysisBlock(block, block.split("\n")[1]!);
  assert.ok(parsed);
  assert.equal(parsed.metrics[0]?.mom, "环比 +7.83%");
  assert.equal(parsed.metrics[0]?.yoy, "同比 +12.40%");
  const html = renderToStaticMarkup(createElement(AiMarkdown, { content: block, analysis: {} }));
  assert.match(
    html,
    /cx-metric-head.*?正向销售额.*?环比 ↑ \+7\.83%.*?<\/div><strong>48\.65<small>万元<\/small><\/strong><div class="cx-metric-sub">.*?同比 ↑ \+12\.40%/,
  );
  assert.match(
    html,
    /cx-metric-head.*?净销售额.*?环比 ↑ \+9\.32%.*?<\/div><strong>44\.2<small>万元<\/small><\/strong><div class="cx-metric-sub">.*?同比 ↓ -1\.85%/,
  );
  const readable = renderAnalysisFencesToReadableMarkdown(block);
  assert.match(readable, /正向销售额：48\.65万元（环比 \+7\.83%，同比 \+12\.40%）/);
});
