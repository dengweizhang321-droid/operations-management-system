import assert from "node:assert/strict";
import { register } from "node:module";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { parseCustomerServiceAnalysisReply } from "../lib/customer-service/contracts";
import { buildCustomerServiceProductMappings } from "../lib/customer-service/product-mapping";

register(`data:text/javascript,${encodeURIComponent(`
  export async function resolve(specifier, context, nextResolve) {
    return specifier === "cloudflare:workers"
      ? { url: "data:text/javascript,export const env={};", shortCircuit: true }
      : nextResolve(specifier, context);
  }
`)}`);

test("customer-service AI analysis accepts only bounded enum values and requested ids", () => {
  const rows = parseCustomerServiceAnalysisReply(`\n\`\`\`json\n[{"id":12,"robotScope":"contains_robot","problemType":"安装使用","conversionStatus":"not_converted","serviceIssues":"未及时说明接线步骤","summaryText":"顾客咨询接线，客服给出步骤。"},{"id":99,"robotScope":"bad","problemType":"未知","conversionStatus":"converted"}]\n\`\`\``, new Set([12]));
  assert.deepEqual(rows, [{ id: 12, robotScope: "contains_robot", problemType: "安装使用", conversionStatus: "not_converted", serviceIssues: "未及时说明接线步骤", summaryText: "顾客咨询接线，客服给出步骤。" }]);
});

test("customer-service AI analysis rejects non-JSON model output", () => {
  assert.throws(() => parseCustomerServiceAnalysisReply("分析完成", new Set([1])), /有效 JSON/);
});

test("customer-service AI analysis accepts unknown conversion status", () => {
  const rows = parseCustomerServiceAnalysisReply(
    `[{"id":7,"robotScope":"exclude_robot","problemType":"商品咨询","conversionStatus":"unknown","serviceIssues":"未发现明显服务问题","summaryText":"聊天记录不足，无法判断是否成交。"}]`,
    new Set([7]),
  );
  assert.equal(rows[0]?.conversionStatus, "unknown");
});

test("customer-service page checks model readiness and analyzes every visible unlabelled row in bounded batches", async () => {
  const [page, route] = await Promise.all([
    readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/api/customer-service/analyze/route.ts", import.meta.url), "utf8"),
  ]);
  assert.match(route, /export async function GET\(\)/);
  assert.match(route, /resolveChatModel/);
  assert.match(page, /analysisReady !== true/);
  assert.match(page, /for \(let offset = 0; offset < ids\.length; offset \+= 8\)/);
  assert.doesNotMatch(page, /filter\(\(item\) => !item\.analyzedAt\)\.slice\(0, 8\)/);
  // Batch selection follows the auto-analysis rule (never labelled), so manual rows are not overwritten.
  assert.match(page, /filter\(\(item\) => !item\.analysisSource\)\.map\(\(item\) => item\.id\), "batch"\)/);
  assert.match(page, /\.some\(\(item\) => !item\.analysisSource\)/);
  assert.doesNotMatch(page, /filter\(\(item\) => !item\.analyzedAt\)/);
  assert.doesNotMatch(page, /\.some\(\(item\) => !item\.analyzedAt\)/);
});

test("customer-service imports scope file identity by shop", async () => {
  const [directRoute, chunkRoute] = await Promise.all([
    readFile(new URL("../app/api/customer-service/import/route.ts", import.meta.url), "utf8"),
    readFile(new URL("../app/api/customer-service/import/chunks/route.ts", import.meta.url), "utf8"),
  ]);
  assert.match(directRoute, /`\$\{resolvedShopName\}:\$\{await digest\(sessionBytes\)\}/);
  assert.match(chunkRoute, /`\$\{resolvedShopName\}:\$\{await digest\(sessionBytes\)\}/);
});

test("customer-service page keeps the paired-file import available beside analysis", async () => {
  const page = await readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8");
  assert.match(page, /<CustomerServiceImportCard canImport=\{canImport\} onCompleted=\{refreshCurrentList\} \/>/);
  assert.match(page, /可在本页直接导入/);
});

test("customer-service category filter and display use the netshop SKU to Jackyun sales chain", async () => {
  const [page, route, database, mapping] = await Promise.all([
    readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/api/customer-service/conversations/route.ts", import.meta.url), "utf8"),
    readFile(new URL("../lib/customer-service/database.ts", import.meta.url), "utf8"),
    readFile(new URL("../lib/customer-service/product-mapping.ts", import.meta.url), "utf8"),
  ]);
  assert.match(page, /吉客云类目筛选/);
  assert.match(page, /categories\.forEach\(\(value\) => params\.append\("category", value\)\)/);
  assert.match(route, /searchParams\.getAll\("category"\)/);
  assert.match(database, /createDjangoCustomerService/);
  assert.match(database, /operation: "customer_service_products"/);
  assert.match(database, /readSalesProducts/);
  assert.match(mapping, /onlineSpecCode: String\(raw\["商家SKU"\]/);
  assert.doesNotMatch(database, /FROM sales_order_lines/);
  assert.doesNotMatch(database, /FROM customer_service_conversations/);
  assert.match(database, /categories: categoryOptions/);
  assert.doesNotMatch(database, /catalog\.get\(`\$\{item\.shopName\}/);
});

test("customer-service product mapping supports a unique reverse fallback", () => {
  const masterRows = [
    { sku_id: "JD-1", spu_id: "SPU-1", product_code: "SPU-1", raw_json: JSON.stringify({ 商家SKU: "SHOP-1" }) },
    { sku_id: "JD-2", spu_id: "SPU-2", product_code: "SPU-2", raw_json: JSON.stringify({ 商家SKU: "SHOP-2" }) },
  ];
  const salesRows = [
    { online_spec_code: "SHOP-1", product_code: "ERP-1", category: "饮水设备" },
    { online_spec_code: "SHOP-2", product_code: "ERP-2", category: "制冰设备" },
  ];
  const mappings = buildCustomerServiceProductMappings(["JD-1", "SHOP-2"], masterRows, salesRows);
  assert.deepEqual(mappings.get("JD-1"), {
    matchedSkuId: "JD-1", spuId: "SPU-1", onlineSpecCode: "SHOP-1", erpProductCode: "ERP-1", category: "饮水设备", matchDirection: "forward",
  });
  assert.deepEqual(mappings.get("SHOP-2"), {
    matchedSkuId: "JD-2", spuId: "SPU-2", onlineSpecCode: "SHOP-2", erpProductCode: "ERP-2", category: "制冰设备", matchDirection: "reverse",
  });
});

test("customer-service reverse fallback rejects an ambiguous online specification code", () => {
  const masterRows = [
    { sku_id: "JD-A", spu_id: "", product_code: "", raw_json: JSON.stringify({ 商家SKU: "SHARED" }) },
    { sku_id: "JD-B", spu_id: "", product_code: "", raw_json: JSON.stringify({ 商家SKU: "SHARED" }) },
  ];
  const mappings = buildCustomerServiceProductMappings(["SHARED"], masterRows, [
    { online_spec_code: "SHARED", product_code: "ERP-X", category: "共享类目" },
  ]);
  assert.equal(mappings.has("SHARED"), false);
});

test("customer-service list exposes SKUID, Jackyun number, and category through bounded consumers", async () => {
  const [page, database, mapping] = await Promise.all([
    readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../lib/customer-service/database.ts", import.meta.url), "utf8"),
    readFile(new URL("../lib/customer-service/product-mapping.ts", import.meta.url), "utf8"),
  ]);
  assert.match(page, /SKUID \/ 吉客云编号/);
  assert.match(page, /吉客云编号 \{item\.erpProductCode\}/);
  assert.match(database, /productCodes\.forEach/);
  assert.match(database, /matchedSkuId: matched\?\.matchedSkuId/);
  assert.match(database, /CUSTOMER_SERVICE_CONVERSATIONS_PATH/);
  assert.match(mapping, /candidates\.length !== 1/);
});

test("customer-service unknown conversion stays synchronized across AI prompt, UI, and tool schema", async () => {
  const [analysis, page, registry] = await Promise.all([
    readFile(new URL("../lib/customer-service/analysis.ts", import.meta.url), "utf8"),
    readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../lib/ai/tool-registry.ts", import.meta.url), "utf8"),
  ]);
  assert.match(analysis, /unknown（聊天记录不足，无法判断是否转化）/);
  assert.match(page, /\{ value: "unknown", label: "未知" \}/);
  assert.match(registry, /conversionStatus: \{ type: "string", enum: \["converted", "not_converted", "unknown"\] \}/);
  assert.match(registry, /category: \{ type: "string", maxLength: 120/);
});

test("analyzeCustomerServiceConversations skips manual rows before model invocation and preserves the rest of the batch", async () => {
  const { analyzeCustomerServiceConversations } = await import("../lib/customer-service/analysis");
  const principal = { email: "admin@example.test", displayName: "管理员", role: "admin" as const, scope: null };
  const makeConversation = (id: number, analysisSource: "ai" | "manual" | "") => ({
    id,
    shopName: "测试店铺",
    consultedAt: "2026-11-16 10:00:00",
    customerId: `c-${id}`,
    customerAlias: `顾客-${id}`,
    consultationType: "商品咨询",
    agent: "客服A",
    transferredAgent: "",
    skillGroup: "在线客服",
    productSku: "SKU-1",
    matchedSkuId: "",
    productSpuId: "",
    erpProductCode: "",
    productCategory: "",
    productName: "饮水机",
    firstResponseAt: "2026-11-16 10:00:02",
    responseSeconds: 2,
    durationMinutes: 3,
    customerMessageCount: 1,
    agentMessageCount: 1,
    satisfaction: "满意",
    resolved: "已解决",
    conversationId: `chat-${id}`,
    matchStatus: "matched",
    matchConfidence: "exact",
    chatStartedAt: "2026-11-16 10:00:00",
    chatEndedAt: "2026-11-16 10:03:00",
    chatCustomerAlias: `顾客-${id}`,
    messages: [{ sender: "顾客", sentAt: "2026-11-16 10:00:00", content: `消息-${id}` }],
    messageTotalCount: 1,
    messageReturnedCount: 1,
    messagesTruncated: false,
    robotScope: "" as const,
    problemType: "" as const,
    conversionStatus: "" as const,
    serviceIssues: "",
    summaryText: analysisSource === "manual" ? "人工已标注" : "",
    analysisSource,
    analyzedAt: null,
    annotatedAt: null,
    version: 1,
    updatedAt: "2026-11-16T02:00:00Z",
  });

  const prompts: string[] = [];
  const updatedIds: number[] = [];
  const mixed = await analyzeCustomerServiceConversations([10, 11], principal, {
    loadConversations: async () => [makeConversation(10, "manual"), makeConversation(11, "")],
    generateReply: async ({ prompt }) => {
      prompts.push(prompt);
      return JSON.stringify([{
        id: 11,
        robotScope: "exclude_robot",
        problemType: "商品咨询",
        conversionStatus: "unknown",
        serviceIssues: "未发现明显服务问题",
        summaryText: "正常咨询",
      }]);
    },
    updateAnnotation: async (id) => {
      updatedIds.push(id);
      return { id, updated: true, version: 2, updatedAt: "2026-11-16T02:01:00Z" };
    },
  });
  assert.equal(prompts.length, 1);
  assert.doesNotMatch(prompts[0]!, /消息-10/);
  assert.match(prompts[0]!, /消息-11/);
  assert.deepEqual(updatedIds, [11]);
  assert.equal(mixed.analyzed, 1);
  assert.equal(mixed.requested, 2);
  assert.equal(mixed.conflicts, 1);
  assert.equal(mixed.protectedManual, 1);
  assert.equal(mixed.failed, 0);
  assert.equal(mixed.incomplete, 0);
  assert.deepEqual(mixed.results[0], { id: 10, status: "conflict", code: "manual_protected" });
  assert.equal(mixed.results[1]?.status, "updated");

  // If every fetched conversation is manual, the model is never invoked and incomplete is 0.
  let modelCalls = 0;
  const allManual = await analyzeCustomerServiceConversations([20], principal, {
    loadConversations: async () => [makeConversation(20, "manual")],
    generateReply: async () => { modelCalls += 1; return "[]"; },
    updateAnnotation: async () => { throw new Error("must not overwrite manual row"); },
  });
  assert.equal(modelCalls, 0);
  assert.equal(allManual.analyzed, 0);
  assert.equal(allManual.conflicts, 1);
  assert.equal(allManual.protectedManual, 1);
  assert.equal(allManual.failed, 0);
  assert.equal(allManual.incomplete, 0);
  assert.deepEqual(allManual.results, [{ id: 20, status: "conflict", code: "manual_protected" }]);
});

test("applyCustomerServiceAnalysisResults classifies manual_protected 409 as conflict with code preserved", async () => {
  const { applyCustomerServiceAnalysisResults } = await import("../lib/customer-service/analysis");
  const { PublicApiError } = await import("../lib/http/api-error");
  const principal = { email: "admin@example.test", displayName: "管理员", role: "admin" as const, scope: null };
  const outcomes = await applyCustomerServiceAnalysisResults(
    [{
      id: 42,
      robotScope: "exclude_robot",
      problemType: "商品咨询",
      conversionStatus: "unknown",
      serviceIssues: "未发现明显服务问题",
      summaryText: "测试",
    }],
    new Map([[42, 3]]),
    principal,
    async () => {
      throw new PublicApiError(409, "manual_protected", "该会话已有手工标注，AI 分析不得覆盖手工标注");
    },
  );
  assert.deepEqual(outcomes, [{ id: 42, status: "conflict", code: "manual_protected" }]);
});

test("resolveChatModel prefers isDefaultTextModel and falls back to the first item or null", async () => {
  const { resolveChatModel } = await import("../lib/ai/assistant-service");
  const principal = { email: "admin@example.test", displayName: "管理员", role: "admin" as const, scope: null };
  const environment = {
    TERUISI_DJANGO_INTERNAL_SECRET: "resolve-chat-model-test-secret-0123456789",
    TERUISI_DJANGO_AI_READER_BASE_URL: "http://127.0.0.1:18211",
    TERUISI_DJANGO_AI_WRITER_BASE_URL: "http://127.0.0.1:18212",
  };
  const respond = (items: Array<{ id: string; modelType: string; isDefaultTextModel?: boolean }>): typeof fetch => async () =>
    Response.json({ items }, { status: 200, headers: { "x-ai-revision": "1" } });

  const preferred = await resolveChatModel(principal, {
    environment,
    fetchImpl: respond([
      { id: "text-non-default", modelType: "text", isDefaultTextModel: false },
      { id: "vision-default", modelType: "vision", isDefaultTextModel: true },
    ]),
  });
  assert.deepEqual(preferred, { id: "vision-default", modelType: "vision", isDefaultTextModel: true });

  const fallback = await resolveChatModel(principal, {
    environment,
    fetchImpl: respond([
      { id: "text-first", modelType: "text", isDefaultTextModel: false },
      { id: "text-second", modelType: "text", isDefaultTextModel: false },
    ]),
  });
  assert.deepEqual(fallback, { id: "text-first", modelType: "text", isDefaultTextModel: false });

  const empty = await resolveChatModel(principal, { environment, fetchImpl: respond([]) });
  assert.equal(empty, null);
});
