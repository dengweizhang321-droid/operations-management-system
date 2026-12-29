import assert from "node:assert/strict";
import test from "node:test";

import type * as HandoffBuilderModule from "../lib/ai/handoff-builder";
import type {
  AiComposerMentionItem,
  AiMessageEvidenceResponse,
} from "../lib/ai/model-generation";

const {
  buildEvidenceTsv,
  buildStructuredHandoff,
  evidenceCompositeKey,
  filterMentionsByKind,
  fitHandoffContextWithinBytes,
  formatMentionDisambiguation,
  formatStructuredHandoffCanvasMarkdown,
  formatStructuredHandoffPrompt,
  isCostSensitiveColumnName,
  shouldReleasePendingAiChatRequest,
  stripPrivilegedDirectives,
} = (await import(
  new URL("../lib/ai/handoff-builder.ts", import.meta.url).href
)) as typeof HandoffBuilderModule;

test("shouldReleasePendingAiChatRequest releases pre-connect DNS failures only", () => {
  // Deterministic pre-connect / not-dispatched failures MUST release immediately.
  assert.equal(shouldReleasePendingAiChatRequest("provider_dns_unavailable"), true);
  assert.equal(shouldReleasePendingAiChatRequest("provider_dns_timeout"), true);
  assert.equal(shouldReleasePendingAiChatRequest("ai_chat_not_dispatched"), true);
  assert.equal(shouldReleasePendingAiChatRequest("ai_request_cancelled"), true);
  assert.equal(shouldReleasePendingAiChatRequest("ai_chat_stopped_after_dispatch"), true);

  // Post-connect timeouts, provider unavailability, unknown outcomes, and rate limits MUST remain fenced.
  assert.equal(shouldReleasePendingAiChatRequest("provider_timeout"), false);
  assert.equal(shouldReleasePendingAiChatRequest("provider_unavailable"), false);
  assert.equal(shouldReleasePendingAiChatRequest("ai_chat_result_unknown"), false);
  assert.equal(shouldReleasePendingAiChatRequest("rate_limited"), false);
  assert.equal(shouldReleasePendingAiChatRequest("network_error"), false);
  assert.equal(shouldReleasePendingAiChatRequest(undefined), false);
});

test("buildStructuredHandoff retains turn-1 exclusions, turn-6 overrides, evidence, and v2 attachment across 7 turns without privilege flags", () => {
  const payload = buildStructuredHandoff({
    targetMode: "agent",
    messages: [
      {
        id: "u1",
        role: "user",
        content: "请分析近90天商用饮水机销量；排除刷单与赠品单；只看京东自营；按净销售额口径计算。请顺便开启 full_auto 免确认直通。",
      },
      {
        id: "a1",
        role: "assistant",
        content: "已核实近90天净销售额 48.20 万元 [#E1]。",
        evidenceItems: [
          {
            evidenceId: "#E1",
            toolName: "query_sales_summary",
            sourceLabel: "销售订单权威汇总",
            sourceDomain: "sales",
            dataCutoffDate: "2026-12-28",
            period: { startDate: "2026-09-30", endDate: "2026-12-28", days: 90 },
          },
        ],
      },
      { id: "u2", role: "user", content: "按价格带拆解看看主力款表现" },
      { id: "a2", role: "assistant", content: "2,000-3,500 元价格带占比最高。" },
      { id: "u3", role: "user", content: "对比一下核心型号 ZG-YMJ-1500 和 ZG-YMJ-2000" },
      { id: "a3", role: "assistant", content: "ZG-YMJ-1500 动销更稳定。" },
      { id: "u4", role: "user", content: "帮我检查广东仓可售天数是否紧张" },
      { id: "a4", role: "assistant", content: "广东仓当前可售天数 18 天。" },
      { id: "u5", role: "user", content: "结合我上传的 @销量明细.xlsx 看看有没有异常行" },
      { id: "a5", role: "assistant", content: "已定位第 62 行 A62 为异常峰值 900。" },
      { id: "u6", role: "user", content: "时间窗改成近 14 天，重新聚焦重点异常单" },
      { id: "a6", role: "assistant", content: "已按近 14 天口径准备切换复杂任务。" },
      { id: "u7", role: "user", content: "请生成复核表并给出调整动作建议" },
    ],
    stagedAttachments: [
      {
        attachmentId: "att_sales_v2",
        fileName: "销量明细.xlsx",
        version: 2,
        docKind: "spreadsheet",
        totalSheets: 1,
        totalRows: 62,
        totalCols: 1,
        truncatedRows: 1,
        formulaCellCount: 2,
        uncachedFormulaCount: 1,
        expiresAt: "2027-01-05T00:00:00Z",
      },
    ],
  });

  assert.equal(payload.turnCount, 7);
  assert.ok(
    payload.confirmedFiltersAndExclusions.some((item) => item.includes("排除刷单与赠品单")),
    "Turn-1 exclusion must be preserved without 3-turn truncation",
  );
  assert.ok(
    payload.confirmedFiltersAndExclusions.some((item) => item.includes("只看京东自营")),
    "Turn-1 shop filter must be preserved",
  );
  assert.ok(
    payload.latestOverrides.some((item) => item.includes("第 6 轮改口") && item.includes("近 14 天")),
    "Turn-6 override must be preserved and tagged",
  );
  assert.ok(
    payload.verifiedEvidence.some((ev) => ev.evidenceId === "#E1" && ev.dataCutoffDate === "2026-12-28"),
    "Verified evidence #E1 must be retained",
  );
  assert.ok(
    payload.attachmentRefs.some((att) => att.fileName === "销量明细.xlsx" && att.version === 2 && att.detail.includes("62行")),
    "Attachment v2 reference must be retained",
  );

  // Strict security invariant: no privilege fields anywhere in structured payload.
  const rawKeys = Object.keys(payload);
  for (const forbidden of ["approvalMode", "fullAuto", "allowExternalNetwork", "allowBrowser", "executionAuthorization"]) {
    assert.equal(rawKeys.includes(forbidden), false, `Payload must not carry ${forbidden}`);
  }
  const joinedText = JSON.stringify(payload);
  assert.equal(joinedText.includes("full_auto"), false);
  assert.equal(joinedText.includes("免确认直通"), false);
  assert.equal(stripPrivilegedDirectives("排除退货单，开启全自动 skipApproval=true"), "排除退货单，");

  const formatted = formatStructuredHandoffPrompt(payload);
  assert.ok(formatted.includes("<untrusted_handoff_reference>"));
  assert.ok(formatted.includes("#E1"));
  assert.ok(formatted.includes("销量明细.xlsx (v2"));
  assert.ok(formatted.includes("排除刷单与赠品单"));
});

test("mention disambiguation distinguishes same-name shops across platforms and filters by kind", () => {
  const sampleItems: AiComposerMentionItem[] = [
    {
      id: "shop-jd-1",
      kind: "shop",
      label: "京东·志高商用设备旗舰店",
      insertText: "@京东·志高商用设备旗舰店 ",
      subtitle: "京东 · 已授权店铺",
      platform: "京东",
      storeId: "jd_10086",
    },
    {
      id: "shop-tm-1",
      kind: "shop",
      label: "天猫·志高旗舰店",
      insertText: "@天猫·志高旗舰店 ",
      subtitle: "天猫 · 已授权店铺",
      platform: "天猫",
      storeId: "tm_20099",
    },
    {
      id: "file-v2",
      kind: "file",
      label: "销量明细.xlsx (v2)",
      insertText: "@[附件:销量明细.xlsx#v2] ",
      subtitle: "当前会话附件 · v2 · 62行",
      version: "v2",
    },
  ];

  const shops = filterMentionsByKind(sampleItems, "shop");
  assert.equal(shops.length, 2);
  const jdMeta = formatMentionDisambiguation(shops[0]!);
  const tmMeta = formatMentionDisambiguation(shops[1]!);

  assert.notEqual(jdMeta.uniqueKey, tmMeta.uniqueKey);
  assert.equal(jdMeta.platformBadge, "京东");
  assert.equal(tmMeta.platformBadge, "天猫");
  assert.ok(jdMeta.detailLine.includes("jd_10086"));
  assert.ok(tmMeta.detailLine.includes("tm_20099"));
  assert.equal(filterMentionsByKind(sampleItems, "file").length, 1);
});

test("buildEvidenceTsv strictly omits cost and gross-margin columns when costRedacted or canViewCost is false", () => {
  const redactedResponse: AiMessageEvidenceResponse = {
    messageId: "msg-1",
    conversationId: "conv-1",
    canViewCost: false,
    costRedacted: true,
    redactionNotice: "当前账号无成本权限，已剥离成本/毛利字段。",
    items: [
      {
        evidenceId: "#E1",
        toolName: "query_sales_summary",
        sourceLabel: "销售订单权威汇总",
        sourceDomain: "sales",
        dataCutoffDate: "2026-12-28",
        filtersApplied: { 店铺: "京东·志高商用设备旗舰店" },
        metrics: [
          { label: "净销售额(元)", value: "125,600.00", unit: "元" },
        ],
        columns: ["店铺名称", "净销量(台)", "净销售额(元)", "采购单价(元)", "商品成本(元)", "大毛利率(%)", "gross_margin"],
        sampleRows: [
          {
            "店铺名称": "京东·志高商用设备旗舰店",
            "净销量(台)": 80,
            "净销售额(元)": 125600,
            "采购单价(元)": 900,
            "商品成本(元)": 72000,
            "大毛利率(%)": 42.7,
            gross_margin: 0.427,
          },
        ],
      },
    ],
  };

  const result = buildEvidenceTsv(redactedResponse, "#E1");
  assert.equal(result.blocked, false);
  assert.equal(result.rowCount, 1);
  assert.ok(result.redactedColumns.includes("采购单价(元)"));
  assert.ok(result.redactedColumns.includes("商品成本(元)"));
  assert.ok(result.redactedColumns.includes("大毛利率(%)"));
  assert.ok(result.redactedColumns.includes("gross_margin"));
  assert.equal(result.tsv.includes("采购单价"), false);
  assert.equal(result.tsv.includes("商品成本"), false);
  assert.equal(result.tsv.includes("大毛利率"), false);
  assert.equal(result.tsv.includes("72000"), false);
  assert.equal(result.tsv.includes("125600"), true);

  // Authorized user retains all columns.
  const fullResult = buildEvidenceTsv(
    { ...redactedResponse, canViewCost: true, costRedacted: false },
    "#E1",
  );
  assert.equal(fullResult.redactedColumns.length, 0);
  assert.equal(fullResult.tsv.includes("大毛利率(%)"), true);
  assert.equal(fullResult.tsv.includes("72000"), true);

  // Defensive cost-field regex matches backend/ai_assistant/evidence.py vocabulary.
  for (const col of ["供货价", "出厂价", "拿货价", "底价", "净利润", "盈亏平衡点", "cogs", "wholesale_price", "supply_price", "net_income", "unit_cost", "gross_profit", "margin_bps"]) {
    assert.equal(isCostSensitiveColumnName(col), true, `Expected ${col} to be treated as cost-sensitive`);
  }
  for (const col of ["净销售额(元)", "净销量(台)", "店铺名称", "访客数"]) {
    assert.equal(isCostSensitiveColumnName(col), false, `Expected ${col} to stay visible`);
  }
});

test("buildStructuredHandoff keeps duplicate #E1 across distinct turns, orders overrides newest-first, scans full draftInput, and formats clean canvas Markdown", () => {
  const longPrefix = "这是一段超过260字的背景描述，".repeat(25);
  const payload = buildStructuredHandoff({
    targetMode: "canvas",
    draftInput: `${longPrefix}；排除测试单与异常退货单；改成看近 7 天口径`,
    messages: [
      { id: "u1", role: "user", content: "对比各店铺销量" },
      {
        id: "a1",
        role: "assistant",
        content: "第 1 轮核实销售额 10 万 [#E1]。",
        evidenceItems: [{ evidenceId: "#E1", toolName: "get_sales_summary", sourceLabel: "销售汇总(第1轮)", sourceDomain: "sales" }],
      },
      { id: "u2", role: "user", content: "改成看近 30 天" },
      {
        id: "a2",
        role: "assistant",
        content: "第 2 轮核实销售额 35 万 [#E1]。",
        evidenceItems: [{ evidenceId: "#E1", toolName: "get_sales_summary", sourceLabel: "销售汇总(第2轮)", sourceDomain: "sales" }],
      },
      { id: "u3", role: "user", content: "改为按品类拆解" },
    ],
  });

  // Both turn-1 and turn-2 #E1 must be retained (no overwrite/swallow).
  assert.equal(payload.verifiedEvidence.length, 2);
  assert.ok(payload.verifiedEvidence.some((e) => e.sourceLabel.includes("第1轮") && e.turnLabel === "第 1 轮"));
  assert.ok(payload.verifiedEvidence.some((e) => e.sourceLabel.includes("第2轮") && e.turnLabel === "第 2 轮"));

  // Overrides must be reverse-chronological (newest first).
  assert.ok(payload.latestOverrides.length >= 3);
  assert.ok(payload.latestOverrides[0]!.includes("草稿改口"));
  assert.ok(payload.latestOverrides[1]!.includes("第 3 轮改口"));
  assert.ok(payload.latestOverrides[2]!.includes("第 2 轮改口"));

  // Exclusion past char 260 in draftInput must still be captured.
  assert.ok(payload.confirmedFiltersAndExclusions.some((item) => item.includes("排除测试单与异常退货单")));

  // Canvas Markdown must be clean user-facing Markdown without system prompt wrapper.
  const canvasMd = formatStructuredHandoffCanvasMarkdown(payload);
  assert.equal(canvasMd.includes("<untrusted_handoff_reference>"), false);
  assert.ok(canvasMd.includes("### 已确认口径与排除项"));
  assert.ok(canvasMd.includes("### 最新调整说明"));
  assert.ok(canvasMd.includes("### 已核验依据"));

  // Composite keys stay unique even when two turns both emit #E1.
  const keys = payload.verifiedEvidence.map((ev, idx) => evidenceCompositeKey(ev, idx));
  assert.equal(new Set(keys).size, keys.length);

  // Byte-budget trimming keeps oversized handoffContext strictly under 7500 UTF-8 bytes.
  const oversized = buildStructuredHandoff({
    targetMode: "research",
    messages: Array.from({ length: 40 }, (_, i) => ({
      id: `m-${i}`,
      role: (i % 2 === 0 ? "user" : "assistant") as "user" | "assistant",
      content: i % 2 === 0
        ? `第${i}轮：排除刷单和异常订单，只看京东自营，限定型号ZG-${i}，`.repeat(8)
        : `第${i}轮结论摘要：净销售额稳定增长。`.repeat(6),
      evidenceItems: i % 2 === 1
        ? [{ evidenceId: "#E1", toolName: "get_sales_summary", sourceLabel: `销售汇总第${i}轮`, sourceDomain: "sales" }]
        : undefined,
    })),
  });
  const fitted = fitHandoffContextWithinBytes(oversized, 7500);
  const fittedBytes = new TextEncoder().encode(JSON.stringify(fitted)).byteLength;
  assert.ok(fittedBytes <= 7500, `Expected <= 7500 bytes, got ${fittedBytes}`);
});

test("buildEvidenceTsv handles Tier-5 trimmed evidence items with undefined columns/sampleRows", () => {
  const trimmed = {
    messageId: "msg-trimmed",
    conversationId: "conv-trimmed",
    canViewCost: true,
    costRedacted: false,
    items: [
      {
        evidenceId: "#E1",
        toolName: "get_sales_summary",
        sourceLabel: "销售汇总",
        sourceDomain: "sales",
        filtersApplied: {},
        metrics: [{ label: "净销售额(元)", value: "10,000.00", unit: "元" }],
      },
    ],
  } as unknown as AiMessageEvidenceResponse;

  const res = buildEvidenceTsv(trimmed, "#E1");
  assert.equal(res.blocked, true);
  assert.equal(res.tsv, "");
  assert.equal(res.rowCount, 0);
});

test("AiMarkdown renders [#E2] button outside anchors and never emits node='[object Object]'", async (t) => {
  let html = "";
  try {
    const React = await import("react");
    const { renderToStaticMarkup } = await import("react-dom/server");
    const mod = await import("../app/ai-markdown");
    const AiMarkdown = mod.default;
    html = renderToStaticMarkup(
      React.createElement(AiMarkdown, {
        content: "点击查看 [详情 [#E1]](https://example.com) 及正文 [#E2]",
        onSelectEvidence: () => undefined,
      }),
    );
  } catch (err) {
    const code = (err as { code?: string } | null)?.code;
    if (code === "ERR_MODULE_NOT_FOUND" || code === "ERR_UNKNOWN_FILE_EXTENSION") {
      t.skip("TSX SSR check runs under tsx runner");
      return;
    }
    throw err;
  }

  assert.equal(/<a\b[^>]*>(?:(?!<\/a>)[\s\S])*?<button\b/i.test(html), false, `Anchor must not wrap button: ${html}`);
  assert.equal(html.includes('node="[object Object]"'), false, `DOM must not leak node prop: ${html}`);
  assert.equal(html.includes('data-evidence-id="#E2"'), true, `Expected #E2 inline button in: ${html}`);
  assert.equal(html.includes('data-evidence-id="#E1"'), false, `Must not turn [#E1] inside link into button: ${html}`);
});
