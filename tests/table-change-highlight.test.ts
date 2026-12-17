import test from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import AiMarkdown from "../app/ai-markdown";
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
