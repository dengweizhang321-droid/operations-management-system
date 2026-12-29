import assert from "node:assert/strict";
import test from "node:test";

import type * as CodexAnalysisModule from "../lib/ai/codex-analysis";
import type * as CanvasSectionsModule from "../lib/ai/canvas-sections";
import type * as ArtifactFormatModule from "../lib/ai/artifact-format";
import {
  extractSelectionQuoteFromText,
  isScopeOptionDisabled,
  resolveReportVerificationBadge,
  resolveVersionGroupZeroIndex,
} from "../app/ai-chat-workbench";
import { resolveLatestActiveVersionMessageId, resolvePendingAiChatRequest } from "../app/ai-assistant-view";
import {
  detectInternalDataInResearchTopic,
  normalizeResearchPlanInput,
} from "../app/ai-pi-agent-view";

const {
  containsRawStructuredJsonLeak,
  renderAnalysisFencesToReadableMarkdown,
} = (await import(
  new URL("../lib/ai/codex-analysis.ts", import.meta.url).href
)) as typeof CodexAnalysisModule;

const {
  applyCanvasPartialPatch,
  extractReportTablesForXlsx,
  parseMarkdownIntoCanvasBlocks,
  resolveTargetBlockFromInstruction,
  runDeliverablePrecheck,
} = (await import(
  new URL("../lib/ai/canvas-sections.ts", import.meta.url).href
)) as typeof CanvasSectionsModule;

const { isInternalTechnicalHeader } = (await import(
  new URL("../lib/ai/artifact-format.ts", import.meta.url).href
)) as typeof ArtifactFormatModule;

test("renderAnalysisFencesToReadableMarkdown eliminates raw JSON on loose/extended/unclosed analysis and clarify fences", () => {
  const dirty = [
    "下面是分析结果：",
    "```analysis",
    JSON.stringify({
      metrics: [
        { label: "netSalesCents", value: 800000 },
        { label: "conversionRate", value: 0.055 },
        { label: "cvr", value: 0.042 },
        { label: "订单数", value: 55, unit: "单" },
        { label: "客单价", value: 145.45, unit: "元" },
      ],
      extraNoteField: "不应触发回退裸 JSON",
      source: "销售订单汇总",
      asOf: "2026-12-27",
    }),
    "```",
    "",
    "```clarify",
    JSON.stringify({
      question: "请确认要查看哪一家店铺？",
      options: [
        { label: "京东旗舰店", description: "净销 8,000 元", recommended: true },
        { label: "拼多多专卖店", description: "净销 5,000 元" },
      ],
    }),
    "```",
    "",
    "```analysis",
    '{"metrics":[{"label":"残缺数据","value":123',
  ].join("\n");

  const rendered = renderAnalysisFencesToReadableMarkdown(dirty);
  assert.equal(containsRawStructuredJsonLeak(rendered), false, `rendered leaked raw JSON:\n${rendered}`);
  assert.ok(rendered.includes("净销售额（元）：8,000.00"), rendered);
  assert.ok(rendered.includes("转化率（%）：5.50%"), rendered);
  assert.ok(rendered.includes("4.20%"), rendered);
  assert.ok(rendered.includes("京东旗舰店（推荐）"), rendered);
  assert.ok(rendered.includes("已隐藏原始 JSON 内容"), rendered);
});

test("canvas-sections splits paragraph ordinals, resolves Chinese instructions, enforces lock protection, and keeps siblings byte-exact", () => {
  const md = [
    "# 2026 年 12 月销售复盘",
    "",
    "甲店 12 月 27 日净销售额为 8,000.00 元，较前日下降 2,000.00 元。",
    "",
    "乙店同期净销售额为 5,000.00 元，较前日增长 1,000.00 元。",
    "",
    "必须立刻让运营团队把全部问题连夜查清楚，否则后果自负！",
    "",
    "| 店铺 | 26日净销售额（元） | 27日净销售额（元） |",
    "| --- | --- | --- |",
    "| 甲店 | 10,000.00 | 8,000.00 |",
    "| 乙店 | 4,000.00 | 5,000.00 |",
    "| 合计 | 14,000.00 | 13,000.00 |",
  ].join("\n");

  const blocks = parseMarkdownIntoCanvasBlocks(md);
  assert.equal(blocks[0]?.kind, "title");
  const target = resolveTargetBlockFromInstruction(blocks, "只改第三段语气，改得更温和务实");
  assert.ok(target, "should locate 3rd paragraph");
  assert.equal(target?.paragraphOrdinal, 3);

  // Patching strips redundant outer title and leaves all other blocks 100% identical
  const patched = applyCanvasPartialPatch(
    blocks,
    target!.id,
    "# 多余标题不应覆盖\n\n建议运营团队在明日晨会前同步核对流量与转化波动原因，稳步推进优化。",
  );
  assert.equal(patched.blocks[0]!.rawMarkdown, blocks[0]!.rawMarkdown);
  assert.equal(patched.blocks[1]!.rawMarkdown, blocks[1]!.rawMarkdown);
  assert.equal(patched.blocks[2]!.rawMarkdown, blocks[2]!.rawMarkdown);
  assert.equal(patched.blocks[4]!.rawMarkdown, blocks[4]!.rawMarkdown);
  assert.ok(!patched.blocks[3]!.rawMarkdown.startsWith("# "));
  assert.ok(patched.blocks[3]!.rawMarkdown.includes("建议运营团队在明日晨会前"));

  // Locked block AND handEdited block refuse overwrite by default
  const lockedBlocks = patched.blocks.map((b) => (b.id === target!.id ? { ...b, locked: true } : b));
  assert.throws(() => applyCanvasPartialPatch(lockedBlocks, target!.id, "企图覆盖"), /已锁定保护/);
  const handEditedBlocks = patched.blocks.map((b) => (b.id === target!.id ? { ...b, handEdited: true, locked: false } : b));
  assert.throws(() => applyCanvasPartialPatch(handEditedBlocks, target!.id, "企图覆盖"), /人工手改/);
  const allowedOverride = applyCanvasPartialPatch(handEditedBlocks, target!.id, "已确认覆盖", { allowOverwriteHandEdited: true });
  assert.equal(allowedOverride.blocks[3]!.rawMarkdown, "已确认覆盖");

  // Indented list sub-items stay in a single list block; ```c++ comments stay inside code block
  const complexMd = [
    "- 一级要点",
    "  - 缩进子项",
    "",
    "```c++",
    "# include <stdio.h>",
    "```",
    "",
    "第一段正文。",
  ].join("\n");
  const cBlocks = parseMarkdownIntoCanvasBlocks(complexMd);
  assert.equal(cBlocks.length, 3);
  assert.equal(cBlocks[0]!.kind, "list");
  assert.equal(cBlocks[1]!.kind, "code");
  assert.equal(cBlocks[2]!.kind, "paragraph");
  assert.equal(cBlocks[2]!.paragraphOrdinal, 1);

  // Single-dash GFM separator `| - | - |` and escaped pipe `A款\|尊享版` inside cells
  const escapedGfm = [
    "| 商品名称 | 净销售额（元） |",
    "| - | - |",
    "| A款\\|尊享版 | 8,000.00 |",
  ].join("\n");
  const gfmBlocks = parseMarkdownIntoCanvasBlocks(escapedGfm);
  assert.equal(gfmBlocks.length, 1);
  assert.equal(gfmBlocks[0]!.kind, "table");
  const gfmTables = extractReportTablesForXlsx(escapedGfm, "转义测试");
  assert.equal(gfmTables.length, 1);
  assert.deepEqual(gfmTables[0]!.rows[0], ["A款|尊享版", 8000]);
});

test("isInternalTechnicalHeader prevents ReDoS and ignores normal English business words", () => {
  assert.equal(isInternalTechnicalHeader("Brand"), false);
  assert.equal(isInternalTechnicalHeader("Total"), false);
  assert.equal(isInternalTechnicalHeader("Apple"), false);
  assert.equal(isInternalTechnicalHeader("SKU"), false);
  assert.equal(isInternalTechnicalHeader("SPU"), false);
  assert.equal(isInternalTechnicalHeader("ROI"), false);
  assert.equal(isInternalTechnicalHeader("netSalesCents"), true);
  assert.equal(isInternalTechnicalHeader("conversion_rate"), true);
  assert.equal(isInternalTechnicalHeader("cvr"), true);

  const longInput = "a".repeat(40) + "!";
  const t0 = performance.now();
  assert.equal(isInternalTechnicalHeader(longInput), false);
  const elapsed = performance.now() - t0;
  assert.ok(elapsed < 5, `ReDoS check took too long: ${elapsed}ms`);
});

test("renderAnalysisFencesToReadableMarkdown handles case-insensitive/spaced/info fences and avoids double unit scaling", () => {
  const md = [
    "```ANALYSIS json",
    JSON.stringify({
      metrics: [
        { label: "conversionRate", value: 5.5, unit: "%" },
        { label: "netSalesCents", value: 8000, unit: "元" },
        { label: "netSalesCents", value: 8000.5, unit: "元" },
      ],
    }),
    "```",
    "",
    "~~~~ analysis",
    JSON.stringify({
      chart: {
        title: "店铺趋势",
        unit: "元",
        points: [{ label: "甲店", value: 8000 }],
      },
    }),
    "~~~~",
  ].join("\n");
  const out = renderAnalysisFencesToReadableMarkdown(md);
  assert.equal(containsRawStructuredJsonLeak(out), false);
  assert.ok(out.includes("5.50%"), out);
  assert.ok(!out.includes("550"), `must not double-scale %: ${out}`);
  assert.ok(out.includes("8,000元"), out);
  assert.ok(out.includes("8,000.50元"), out);
  assert.ok(!out.includes("80.00元"), `must not double-divide 元: ${out}`);

  // Closed code block followed by ordinary English word `analysis` must NOT false-positive.
  assert.equal(containsRawStructuredJsonLeak("```js\nconst x = 1;\n```\nanalysis complete."), false);

  // Wrapped { clarification: { question, options } } inside ```clarify renders cleanly.
  const wrappedClarify = renderAnalysisFencesToReadableMarkdown(
    "```clarify\n" + JSON.stringify({ clarification: { question: "请选择平台", options: [{ label: "京东", recommended: true }, { label: "天猫" }] } }) + "\n```",
  );
  assert.ok(wrappedClarify.includes("请选择平台") && wrappedClarify.includes("京东（推荐）"), wrappedClarify);

  // extractReportTablesForXlsx fallback extracts tables from loose/uppercase ~~~~ ANALYSIS json fences.
  const looseFenceTables = extractReportTablesForXlsx([
    "~~~~ ANALYSIS json",
    JSON.stringify({
      metrics: [{ label: "总净销售额", value: 13000, unit: "元" }],
      chart: { title: "两店对比", unit: "元", points: [{ label: "甲店", value: 8000 }, { label: "乙店", value: 5000 }] },
      extraNote: "triggers loose fallback",
    }),
    "~~~~",
  ].join("\n"), "两店对比");
  assert.equal(looseFenceTables.length, 1);
  assert.equal(looseFenceTables[0]!.rows.length, 2);
});

test("extractReportTablesForXlsx and runDeliverablePrecheck catch technical headers, bogus rate sums, missing formula cache, and HTML leaks", () => {
  assert.equal(isInternalTechnicalHeader("netSalesCents"), true);
  assert.equal(isInternalTechnicalHeader("conversionRate"), true);
  assert.equal(isInternalTechnicalHeader("净销售额（元）"), false);

  // Raw untranslated header inside markdown MUST be caught when `tables` is omitted!
  const rawTechMd = [
    "| 店铺 | netSalesCents |",
    "| --- | --- |",
    "| 甲店 | 800000 |",
  ].join("\n");
  const rawCheck = runDeliverablePrecheck({ markdown: rawTechMd, html: "<p>测试</p>" });
  assert.equal(rawCheck.checks.find((c) => c.id === "header")?.passed, false);

  const cleanMd = [
    "| 店铺 | 净销售额（元） | 转化率（%） |",
    "| --- | --- | --- |",
    "| 甲店 | 8,000.00 | 10.00% |",
    "| 乙店 | 5,000.00 | 5.00% |",
    "| 合计 | 13,000.00 | 5.50% |",
  ].join("\n");
  const tables = extractReportTablesForXlsx(cleanMd, "两店销售");
  assert.equal(tables.length, 1);
  assert.equal(tables[0]!.rows[0]![1], 8000);
  const okCheck = runDeliverablePrecheck({ markdown: cleanMd, html: "<p>正常报告</p>", tables });
  assert.equal(okCheck.ok, true);

  // Bad table: raw technical header + naive summed rate (10 + 5 = 15) + missing formula cache + NaN HTML
  const badCheck = runDeliverablePrecheck({
    tables: [
      {
        title: "错误表",
        columns: ["店铺", "netSalesCents", "转化率（%）"],
        rows: [
          ["甲店", 8000, 10],
          ["乙店", 5000, 5],
          ["合计", 12000, 15],
        ],
      },
    ],
    formulaCells: [{ cell: "B4", formula: "SUM(B2:B3)", cachedValue: null }],
    html: "<svg></svg><div>NaN [object Object]</div>",
  });
  assert.equal(badCheck.ok, false);
  assert.equal(badCheck.checks.find((c) => c.id === "header")?.passed, false);
  assert.equal(badCheck.checks.find((c) => c.id === "totals")?.passed, false);
  assert.equal(badCheck.checks.find((c) => c.id === "formula_cache")?.passed, false);
  assert.equal(badCheck.checks.find((c) => c.id === "html_view")?.passed, false);
});

test("workbench and research plan pure helpers behave cleanly under Node/SSR without DOM", async () => {
  // Check source-level pure contracts to avoid JSX transform requirements under plain node tsx
  const fs = await import("node:fs/promises");
  const workbenchSrc = await fs.readFile(new URL("../app/ai-chat-workbench.tsx", import.meta.url), "utf8");
  const piSrc = await fs.readFile(new URL("../app/ai-pi-agent-view.tsx", import.meta.url), "utf8");
  const assistantSrc = await fs.readFile(new URL("../app/ai-assistant-view.tsx", import.meta.url), "utf8");
  const canvasSrc = await fs.readFile(new URL("../app/ai-artifact-canvas.tsx", import.meta.url), "utf8");

  // All window/document access in selection handler is SSR guarded
  assert.ok(workbenchSrc.includes('typeof window === "undefined" || typeof document === "undefined"'));
  assert.ok(workbenchSrc.includes("REWRITE_MODE_OPTIONS"));
  assert.ok(workbenchSrc.includes("for_store_manager"));
  assert.ok(workbenchSrc.includes("SENTENCE_ERROR_REASON_OPTIONS"));
  assert.ok(workbenchSrc.includes("company_caliber") || workbenchSrc.includes("公司统一业务口径受最高层保护"));
  assert.ok(workbenchSrc.includes("临时对话不落跨会话偏好"));
  assert.ok(workbenchSrc.includes("ai-version-switcher"));

  // Assistant view sends B3 contracts
  assert.ok(assistantSrc.includes("replaceMessageId"));
  assert.ok(assistantSrc.includes("activeVersionMessageId"));
  assert.ok(assistantSrc.includes("switch_version"));
  assert.ok(assistantSrc.includes("/api/ai/chat-feedback"));
  assert.ok(assistantSrc.includes("canvasEditSpec"));
  assert.ok(assistantSrc.includes("selectionQuote"));

  // Pi view includes controlled research plan + settled operation feedback
  assert.ok(piSrc.includes("detectInternalDataInResearchTopic"));
  assert.ok(piSrc.includes("normalizeResearchPlanInput"));
  assert.ok(piSrc.includes("自动合并同源转载，最新官方原文优先"));
  assert.ok(piSrc.includes("仅见摘要"));
  assert.ok(piSrc.includes("researchPlan"));
  assert.ok(piSrc.includes("/feedback"));

  // Verify 1-based versionGroup resolution contract & withdraw payload strictness
  assert.ok(workbenchSrc.includes("export function resolveVersionGroupZeroIndex"));
  assert.ok(workbenchSrc.includes("raw - 1"));
  assert.ok(assistantSrc.includes("action: \"withdraw\",\n          conversationId: convId,\n          feedbackId,"));
  assert.ok(!/action:\s*"withdraw"[\s\S]{0,160}messageId/.test(assistantSrc));
  assert.ok(assistantSrc.includes("canvasEditSpec ?? null"));
  assert.ok(assistantSrc.includes("if (overrideMessage === undefined) {\n      setMessageDraft(\"\");"));
  assert.ok(piSrc.includes("FORBIDDEN_DOMAIN_SUFFIX_RE"));
  assert.ok(piSrc.includes("!(shopSelection ?? detail?.session.shopSelection)"));

  // Real runtime invocation of exported B3 pure helpers (P2-5)
  assert.equal(resolveVersionGroupZeroIndex({
    groupId: "g1",
    currentIndex: 1,
    totalVersions: 2,
    versions: [
      { messageId: "m1", branchId: "b1", versionLabel: "原版", createdAt: "", preview: "", isActive: true },
      { messageId: "m2", branchId: "b2", versionLabel: "精简版", createdAt: "", preview: "", isActive: false },
    ],
  }), 0);
  assert.equal(resolveVersionGroupZeroIndex({
    groupId: "g1",
    currentIndex: 2,
    totalVersions: 2,
    versions: [
      { messageId: "m1", branchId: "b1", versionLabel: "原版", createdAt: "", preview: "", isActive: false },
      { messageId: "m2", branchId: "b2", versionLabel: "精简版", createdAt: "", preview: "", isActive: false },
    ],
  }), 1);

  // activeVersionMessageId must skip trailing context_reset / help / pending-* optimistic messages
  assert.equal(resolveLatestActiveVersionMessageId([
    { id: "m-real-1", conversationId: "c1", messageKind: "message" },
    { id: "m-reset-2", conversationId: "c1", messageKind: "context_reset" },
    { id: "m-help-3", conversationId: "c1", messageKind: "help" },
    { id: "pending-user-4", conversationId: "c1", messageKind: "message" },
    { id: "m-other-conv", conversationId: "c2", messageKind: "message" },
  ], "c1"), "m-real-1");
  assert.equal(resolveLatestActiveVersionMessageId([
    { id: "m-reset-only", conversationId: "c1", messageKind: "context_reset" },
  ], "c1"), null);

  // Selection action bar prevents mousedown selection collapse and propagates safely
  assert.ok(workbenchSrc.includes("onMouseDown={(e) => e.preventDefault()}"));
  assert.ok(workbenchSrc.includes('eventTarget.closest(".ai-selection-action-bar")'));
  assert.equal(extractSelectionQuoteFromText("短", "m1"), null);
  assert.equal(extractSelectionQuoteFromText("甲店下降 2000 元", "m1")?.kind, "paragraph");
  assert.equal(isScopeOptionDisabled("personal_preference", { ephemeralMode: true, hasBoundProject: true }).disabled, true);
  assert.equal(isScopeOptionDisabled("this_project", { ephemeralMode: false, hasBoundProject: false }).disabled, true);
  assert.equal(isScopeOptionDisabled("this_turn", { ephemeralMode: true, hasBoundProject: false }).disabled, false);

  const reqBase = resolvePendingAiChatRequest(null, {
    workspaceModule: "sales",
    conversationId: "c1",
    message: "继续",
    title: "测试",
    canvasEditSpec: { targetBlockId: "blk-1", blockKind: "paragraph", targetMarkdown: "旧", instruction: "改语气" },
  }, () => "req-1");
  const reqDiff = resolvePendingAiChatRequest(reqBase, {
    workspaceModule: "sales",
    conversationId: "c1",
    message: "继续",
    title: "测试",
    canvasEditSpec: { targetBlockId: "blk-2", blockKind: "paragraph", targetMarkdown: "旧", instruction: "改语气" },
  }, () => "req-2");
  assert.notEqual(reqDiff.clientRequestId, reqBase.clientRequestId);

  const risk = detectInternalDataInResearchTopic("参考货品成本 60,000.50 元 和 13800138000 以及 foo.internal");
  assert.equal(risk.hasRisk, true);
  assert.ok(!risk.cleaned.includes("13800138000"));
  assert.ok(!risk.cleaned.includes("60,000.50"));

  const plan = normalizeResearchPlanInput({
    topicScope: "商用净水标准公告",
    allowedDomainsText: "gov.cn, a..b.com, -bad.com, bad-.com, x.local, y.localhost, z.home.arpa, int.internal, dev.lan, foo.test, q.invalid, jd.com",
    officialOnly: true,
    maxSearchCalls: 99,
  });
  assert.deepEqual(plan.allowedDomains, ["gov.cn", "jd.com"]);
  assert.equal(plan.maxSearchCalls, 6);
  assert.equal(plan.officialOnly, true);

  // Verify resolveReportVerificationBadge all 4 branches (never green on unresolved deterministic failure)
  assert.equal(resolveReportVerificationBadge({
    deterministicPassed: false,
    subagentReviewed: true,
    subagentVerdict: "needs_revision",
    subagentRevised: true,
    postRevisionPassed: true,
  })?.warn, false);
  assert.equal(resolveReportVerificationBadge({
    deterministicPassed: false,
    subagentReviewed: true,
    subagentVerdict: "needs_revision",
    subagentRevised: false,
    postRevisionPassed: false,
  })?.warn, true);
  assert.equal(resolveReportVerificationBadge({
    deterministicPassed: false,
    subagentReviewed: true,
    subagentVerdict: "pass",
    subagentRevised: false,
    postRevisionPassed: false,
  })?.warn, true);
  assert.equal(resolveReportVerificationBadge({
    deterministicPassed: true,
    postRevisionPassed: true,
  })?.warn, false);
  assert.equal(resolveReportVerificationBadge(null), null);

  // Canvas supports block lock, hand edit, undo, report XLSX export, precheck badge
  assert.ok(canvasSrc.includes("已通过交付自检（表头·合计·数值·看版）"));
  assert.ok(canvasSrc.includes("撤销上次局部修改"));
  assert.ok(canvasSrc.includes("exportReportXlsx"));
  assert.ok(canvasSrc.includes("保存手改并锁定"));
});
