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
    /--cx-accent:#396149.*?cx-metric-label">正向销售额<\/span><\/div><strong>48\.65<small>万元<\/small><\/strong><div class="cx-metric-sub">.*?<em>同比<\/em><b>↑ \+12\.40%<\/b>.*?<em>环比<\/em><b>↑ \+7\.83%<\/b>/,
  );
  assert.match(
    html,
    /cx-metric-label">净销售额<\/span><\/div><strong>44\.20<small>万元<\/small><\/strong><div class="cx-metric-sub">.*?<em>同比<\/em><b>↓ -1\.85%<\/b>.*?<em>环比<\/em><b>↑ \+9\.32%<\/b>/,
  );
  const readable = renderAnalysisFencesToReadableMarkdown(block);
  assert.match(readable, /正向销售额：48\.65万元（环比 \+7\.83%，同比 \+12\.40%）/);
});

test("multi-series trend chart renders TERUISI combo bar+curve+dashed view and preserves date ordering", () => {
  const block = [
    "```analysis",
    JSON.stringify({
      metrics: [
        { label: "净销售额", value: 630.7, unit: "万元", mom: "环比 +9.32%", yoy: "同比 +12.40%" },
        { label: "净销量", value: 7126, unit: "件", mom: "环比 +6.40%", yoy: "同比 +8.10%" },
        { label: "退货率", value: 8.95, unit: "%", mom: "环比 -0.60pp", yoy: "同比 -0.25pp" },
        { label: "大毛利率", value: 47.3, unit: "%", mom: "环比 +0.85pp", yoy: "同比 -0.40pp" },
      ],
      chart: {
        type: "trend",
        title: "近3日货品经营趋势",
        dimension: "业务日期",
        points: [
          { label: "2026-12-16", value: 44.2 },
          { label: "2026-12-14", value: 45.8 },
          { label: "2026-12-15", value: 44.6 },
        ],
        series: [
          { key: "netSales", label: "净销售额", unit: "万元", kind: "bar", values: [44.2, 45.8, 44.6] },
          { key: "netQuantity", label: "净销量", unit: "件", kind: "line", values: [493, 455, 510] },
          { key: "grossMargin", label: "大毛利率", unit: "%", kind: "dashed", values: [47.6, 47.1, 47.4] },
        ],
      },
      source: "get_sales_summary",
      asOf: "2026-12-16",
    }),
    "```",
  ].join("\n");
  const parsed = parseAnalysisBlock(block, block.split("\n")[1]!);
  assert.ok(parsed?.chart?.series);
  // Dates must be normalized in ascending order and series values reordered in lockstep
  assert.deepEqual(parsed.chart.points.map((p) => p.label), ["2026-12-14", "2026-12-15", "2026-12-16"]);
  assert.deepEqual(parsed.chart.series[0]?.values, [45.8, 44.6, 44.2]);
  assert.deepEqual(parsed.chart.series[1]?.values, [455, 510, 493]);
  assert.deepEqual(parsed.chart.series[2]?.values, [47.1, 47.4, 47.6]);

  const html = renderToStaticMarkup(createElement(AiMarkdown, { content: block, analysis: {} }));
  assert.match(html, /cx-series-toggles/);
  assert.match(html, /柱折组合/);
  assert.match(html, /平滑曲线/);
  assert.match(html, /#396149/);
  assert.match(html, /#2d8a7e/);
  assert.match(html, /#7c6bb8/);
  assert.match(html, /stroke-dasharray="6 4"/);
  assert.match(html, /cx-combo-focus/);
  assert.match(html, /2026-12-16 对应数据/);
  assert.match(html, /<em>环比<\/em><b>↓ -0\.60pp<\/b>/);

  const readable = renderAnalysisFencesToReadableMarkdown(block);
  assert.match(readable, /\| 业务日期 \| 净销售额（万元） \| 净销量（件） \| 大毛利率（%） \|/);
  assert.match(readable, /\| 2026-12-16 \| 44\.2 \| 493 \| 47\.6 \|/);
});

test("AiMarkdown hoists 4 KPI cards above the core metrics table and preserves 2 decimals on 万元/%", () => {
  const md = [
    "## 昨日销售概览",
    "",
    "昨天净销售额 44.20 万元，整体稳健。",
    "",
    "| 指标 | 本期数值 | 环比 |",
    "| --- | ---: | ---: |",
    "| 净销售额 | 44.20万元 | -1.21% |",
    "",
    "数据来源：ERP 销售单明细账。",
    "",
    "```analysis",
    JSON.stringify({
      metrics: [
        { label: "净销售额", value: 44.2, unit: "万元", mom: "环比 -1.21%", yoy: "同比 +20.43%" },
        { label: "净销量", value: 493, unit: "件", mom: "环比 -3.52%", yoy: "同比 -19.05%" },
        { label: "退货率", value: 9.15, unit: "%", mom: "环比 +0.41pp", yoy: "同比 -4.40pp" },
        { label: "大毛利率", value: 47.6, unit: "%", mom: "环比 +0.50pp", yoy: "同比 +0.40pp" },
      ],
      source: "get_sales_summary",
      asOf: "2026-12-16",
      next: "继续拆到各店铺对比？",
    }),
    "```",
  ].join("\n");
  const html = renderToStaticMarkup(createElement(AiMarkdown, { content: md, analysis: {} }));
  const cardsPos = html.indexOf('class="cx-metrics"');
  const tablePos = html.indexOf('class="ai-workbench-table-wrap"');
  const nextPos = html.indexOf("继续拆到各店铺对比？");
  assert.ok(cardsPos > 0 && tablePos > 0 && nextPos > 0);
  assert.ok(cardsPos < tablePos, "KPI cards must render above the Markdown table");
  assert.ok(tablePos < nextPos, "Follow-up prompt must stay at the end after the table");
  assert.match(html, /<strong>44\.20<small>万元<\/small><\/strong>/);
  assert.match(html, /<strong>47\.60<small>%<\/small><\/strong>/);
  assert.match(html, /<strong>493<small>件<\/small><\/strong>/);
});
