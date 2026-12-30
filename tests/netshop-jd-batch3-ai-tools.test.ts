import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test, { afterEach, beforeEach } from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";
import type { AiToolEntry } from "../lib/ai/tool-registry-contract";

const environment = {
  TERUISI_DJANGO_NETSHOP_READER_BASE_URL: "https://reader.example.test",
  TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL: "https://writer.example.test",
  TERUISI_DJANGO_INTERNAL_SECRET: "synthetic-jd-batch3-ai-test-secret-0123456789abcdef",
  TERUISI_DJANGO_NETSHOP_TIMEOUT_MS: "120000",
};
(globalThis as typeof globalThis & { __jdBatch3AiEnv?: typeof environment }).__jdBatch3AiEnv = environment;
registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "cloudflare:workers") return { url: "data:text/javascript,export const env=globalThis.__jdBatch3AiEnv;", shortCircuit: true };
  return nextResolve(specifier, context);
} });
const { aiToolRegistry } = await import("../lib/ai/tool-registry");
const tools = await import("../lib/ai/netshop-jd-batch3-tools");
const { executeToolCallWithRegistry, getAnthropicTools, getOpenAiTools, getVisibleToolCatalog, validateToolRegistry, RegistryToolError } = await import("../lib/ai/tool-registry-contract");
const { createAiToolExecutionRuntime } = await import("../lib/ai/tool-execution-runtime");
const { createAiPageContext } = await import("../lib/ai/page-context");

const principal: AppPrincipal = { email: "synthetic-viewer@example.test", displayName: "Synthetic", role: "viewer", scope: null };
const context = { principal, surface: "test" as const, requestId: "synthetic-jd-batch3-ai" };
const originalFetch = globalThis.fetch;

const cases = [
  { name: tools.JD_CS_MANAGER_TOOL_NAME, handler: tools.getJdCsManagerForAi, path: "/api/netshop/cs-manager", args: { shop: "京东旗舰店", startDate: "2026-12-14", endDate: "2026-12-20" } },
  { name: tools.JD_HOT_KEYWORDS_TOOL_NAME, handler: tools.getJdHotKeywordsForAi, path: "/api/netshop/hot-keywords", args: { category: "净水器", list: "soar" } },
  { name: tools.JD_SKU_KEYWORD_RANKS_TOOL_NAME, handler: tools.getJdSkuKeywordRanksForAi, path: "/api/netshop/keyword-ranks", args: { shop: "京东旗舰店", skuId: "100200300" } },
] as const;

function waiter(i: number) { return { shopName: "京东旗舰店", waiter: `客服${i}`, receptionCount: 10 - (i % 10), promotedAmountCents: 1000 * i }; }
function hotItem(i: number) { return { rank: i + 1, keyword: `词${i}`, searchIndex: 100, searchRange: "1-100", shopSearchDeal: false, promotionActive: false }; }
const payloads: Record<string, Record<string, unknown>> = {
  "/api/netshop/cs-manager": {
    stores: ["京东旗舰店"], shop: "京东旗舰店",
    period: { startDate: "2026-12-14", endDate: "2026-12-20", days: 7, previousStartDate: "2026-12-07", previousEndDate: "2026-12-13" },
    coverage: { coveredDays: 7, requestedDays: 7, latestDate: "2026-12-20" },
    kpis: { receptionCount: { value: 70, previous: 60, changeRatio: 1 / 6 } }, daily: [],
    promotedVsRecommended: { promoted: { orderCount: 3, lineCount: 4, amountCents: 900 }, recommended: { orderCount: 2, lineCount: 2, amountCents: 500 }, overlapOrders: 1, note: "不相加" },
    waiters: { items: Array.from({ length: 30 }, (_, i) => waiter(i)), total: 30, returned: 30, truncated: false },
    orders: { type: "promoted", page: 1, pageSize: 10, total: 0, returned: 0, items: [] },
  },
  "/api/netshop/hot-keywords": {
    category: { key: "water", label: "净水器" }, list: "soar", listLabel: "飙升榜", categories: [], latestDate: "2026-12-20", ownWindowDays: 7,
    items: Array.from({ length: 100 }, (_, i) => hotItem(i)), total: 100, returned: 100, truncated: false,
  },
  "/api/netshop/keyword-ranks": { ranks: { latestDate: "2026-12-20", skuId: "100200300", items: [{ keyword: "净水器", rank: 5, changeVsYesterday: 2 }], total: 1, returned: 1, truncated: false } },
};
let calls: Array<{ url: URL; init?: RequestInit }> = [];
beforeEach(() => {
  calls = [];
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input));
    assert.equal(url.origin, environment.TERUISI_DJANGO_NETSHOP_READER_BASE_URL);
    calls.push({ url, init });
    return Response.json(payloads[url.pathname], { headers: { "X-Netshop-Data-Revision": "1:aaaaaaaaaaaa" } });
  };
});
afterEach(() => { globalThis.fetch = originalFetch; });

test("each tool is one complete central entry on the explicit read-only chat, DingTalk and Pi surfaces", () => {
  validateToolRegistry(aiToolRegistry);
  for (const item of cases) {
    const matches = aiToolRegistry.filter(e => e.name === item.name);
    assert.equal(matches.length, 1, item.name);
    const entry: AiToolEntry = matches[0]!;
    assert.equal(entry.handler, item.handler);
    assert.equal(entry.risk, "read_only");
    assert.equal(entry.annotations.readOnlyHint, true);
    assert.equal(entry.scopePolicy, "principal_scope");
    assert.equal(entry.inputSchema.additionalProperties, false);
    assert.deepEqual(entry.execution.allowedSurfaces, ["ai_chat", "ai_agent", "codex_mcp", "test", "dingtalk_chat", "pi_agent"]);
    assert.equal(entry.execution.environment, "worker_inline");
    assert.equal(entry.execution.mode, "direct");
    assert.equal(entry.execution.maxResultCharacters, tools.JD_BATCH3_AI_MAX_CHARACTERS);
    for (const role of ["viewer", "analyst", "operator", "admin"] as const) {
      const actor = { ...principal, role };
      for (const surface of entry.execution.allowedSurfaces) {
        assert.equal(getOpenAiTools(actor, surface, aiToolRegistry).find(t => t.function.name === item.name)?.function.parameters, entry.inputSchema);
        assert.equal(getAnthropicTools(actor, surface, aiToolRegistry).find(t => t.name === item.name)?.input_schema, entry.inputSchema);
        assert.equal(getVisibleToolCatalog(actor, surface, aiToolRegistry).find(t => t.name === item.name)?.inputSchema, entry.inputSchema);
      }
      for (const surface of ["ai_sandbox", "market_ai", "customer_service_ai", "business_collection"] as const) {
        assert.equal(getOpenAiTools(actor, surface, aiToolRegistry).some(t => t.function.name === item.name), false, `${item.name} on ${surface}`);
      }
    }
  }
});

test("the 客服管家, market and shop page contexts point at the new tools", () => {
  assert.ok(createAiPageContext({ module: "customer_service", view: "manager" }).suggestedTools.includes(tools.JD_CS_MANAGER_TOOL_NAME));
  assert.ok(createAiPageContext({ module: "market", view: "ranking" }).suggestedTools.includes(tools.JD_HOT_KEYWORDS_TOOL_NAME));
  assert.ok(createAiPageContext({ module: "shop", view: "products" }).suggestedTools.includes(tools.JD_SKU_KEYWORD_RANKS_TOOL_NAME));
  const registered = new Set(aiToolRegistry.map(e => e.name));
  for (const [pageModule, view] of [["customer_service", "manager"], ["market", "ranking"], ["shop", "products"]] as const) {
    for (const name of createAiPageContext({ module: pageModule, view }).suggestedTools) assert.ok(registered.has(name), `${pageModule} suggests unregistered ${name}`);
  }
});

test("each tool sends one signed GET to its own reader path with only whitelisted parameters", async () => {
  for (const item of cases) {
    calls = [];
    await item.handler(item.args, context);
    assert.equal(calls.length, 1);
    const request = calls[0]!;
    assert.equal(request.url.pathname, item.path);
    assert.equal(request.init?.method, "GET");
    assert.equal(request.init?.body, undefined);
    const headers = new Headers(request.init?.headers);
    assert.match(headers.get("X-Teruisi-Signature")!, /^v1=[a-f0-9]{64}$/);
    for (const [key, value] of Object.entries(item.args)) assert.equal(request.url.searchParams.get(key), value);
    assert.equal(request.url.searchParams.has("waiterLimit"), false);
    assert.equal(request.url.searchParams.has("limit"), false);
  }
});

test("客服管家 caps the order page at 10 by default and trims the waiter table locally", async () => {
  const data = await tools.getJdCsManagerForAi({}, context);
  assert.equal(calls.at(-1)!.url.searchParams.get("orderPageSize"), "10");
  const waiters = data.waiters as { items: unknown[]; returned: number; truncated: boolean; total: number; aiTrimmedTo: number };
  assert.equal(waiters.items.length, 20);
  assert.equal(waiters.returned, 20);
  assert.equal(waiters.total, 30);
  assert.equal(waiters.truncated, true);
  assert.equal(waiters.aiTrimmedTo, 20);
  const few = await tools.getJdCsManagerForAi({ waiterLimit: 50, orderType: "recommended", orderPageSize: 20 }, context);
  assert.equal((few.waiters as { items: unknown[]; truncated: boolean }).items.length, 30);
  assert.equal((few.waiters as { truncated: boolean }).truncated, false);
  assert.equal(calls.at(-1)!.url.searchParams.get("orderType"), "recommended");
  assert.equal(calls.at(-1)!.url.searchParams.get("orderPageSize"), "20");
});

test("hot keywords return the first 30 ranks by default and honour limit", async () => {
  const data = await tools.getJdHotKeywordsForAi({ category: "净水器" }, context);
  assert.equal((data.items as unknown[]).length, 30);
  assert.equal(data.truncated, true);
  assert.equal(data.total, 100);
  const all = await tools.getJdHotKeywordsForAi({ category: "净水器", limit: 100 }, context);
  assert.equal((all.items as unknown[]).length, 100);
  assert.equal(all.truncated, false);
});

test("closed schemas reject malformed arguments without any I/O", async () => {
  const invalid: Array<[typeof cases[number]["handler"], Record<string, unknown>]> = [
    [tools.getJdCsManagerForAi, { extra: 1 }],
    [tools.getJdCsManagerForAi, { startDate: "2026/12/01" }],
    [tools.getJdCsManagerForAi, { orderPageSize: 21 }],
    [tools.getJdCsManagerForAi, { orderType: "all" }],
    [tools.getJdCsManagerForAi, { waiterLimit: 0 }],
    [tools.getJdCsManagerForAi, { shop: "x".repeat(101) }],
    [tools.getJdHotKeywordsForAi, {}],
    [tools.getJdHotKeywordsForAi, { category: "净水器", list: "new" }],
    [tools.getJdHotKeywordsForAi, { category: "净水器", limit: 101 }],
    [tools.getJdSkuKeywordRanksForAi, { shop: "京东旗舰店" }],
    [tools.getJdSkuKeywordRanksForAi, { shop: "京东旗舰店", skuId: "12 3" }],
    [tools.getJdSkuKeywordRanksForAi, { skuId: "1" }],
  ];
  for (const [handler, args] of invalid) await assert.rejects(handler(args, context), (e: unknown) => e instanceof RegistryToolError && e.code === "invalid_arguments", JSON.stringify(args));
  assert.equal(calls.length, 0);
});

test("JD platform scope is required and channel/warehouse scopes are refused before transport", async () => {
  for (const item of cases) {
    calls = [];
    await item.handler(item.args, { ...context, principal: { ...principal, scope: { warehouses: [], channels: [], platforms: ["京东"] } } });
    assert.equal(calls.length, 1);
    for (const scope of [
      { warehouses: [], channels: [], platforms: ["天猫"] },
      { warehouses: [], channels: [], platforms: [] },
      { warehouses: ["仓"], channels: [], platforms: ["京东"] },
      { warehouses: [], channels: ["渠道"], platforms: ["京东"] },
    ]) await assert.rejects(item.handler(item.args, { ...context, principal: { ...principal, scope } }), (e: unknown) => e instanceof RegistryToolError && e.code === "forbidden");
    assert.equal(calls.length, 1);
  }
});

test("upstream statuses map to registry error codes", async () => {
  for (const [status, expected] of [[403, "forbidden"], [400, "invalid_arguments"], [503, "service_unavailable"]] as const) {
    globalThis.fetch = async () => Response.json({ error: "upstream", code: "invalid_request" }, { status, headers: { "X-Netshop-Data-Revision": "1:aaaaaaaaaaaa" } });
    for (const item of cases) await assert.rejects(item.handler(item.args, context), (e: unknown) => e instanceof RegistryToolError && e.code === expected);
  }
});

test("oversized results are refused by the declared character budget", async () => {
  const huge = { ranks: { latestDate: "2026-12-20", skuId: "1", items: Array.from({ length: 50 }, (_, i) => ({ keyword: `${"词".repeat(900)}${i}` })), total: 50, returned: 50, truncated: false } };
  globalThis.fetch = async () => Response.json(huge, { headers: { "X-Netshop-Data-Revision": "1:aaaaaaaaaaaa" } });
  await assert.rejects(tools.getJdSkuKeywordRanksForAi(cases[2].args, context), (e: unknown) => e instanceof RegistryToolError && e.code === "tool_result_too_large");
});

test("cancellation before the call sends nothing", async () => {
  const controller = new AbortController();
  controller.abort();
  for (const item of cases) await assert.rejects(item.handler(item.args, { ...context, signal: controller.signal }), (e: unknown) => e instanceof RegistryToolError && e.code === "tool_cancelled");
  assert.equal(calls.length, 0);
});

test("the registered runtime executes end to end and enforces the per-request call budget", async () => {
  for (const item of cases) {
    calls = [];
    const result = await executeToolCallWithRegistry(item.name, item.args, context, { entries: aiToolRegistry, audit: async () => {} });
    assert.equal(result.ok, true);
    const runtime = createAiToolExecutionRuntime({ context, entries: aiToolRegistry, audit: async () => undefined });
    const entry = aiToolRegistry.find(e => e.name === item.name)!;
    for (let i = 0; i < entry.execution.maxCallsPerRequest; i++) assert.equal((await runtime.execute(item.name, item.args)).ok, true);
    const over = await runtime.execute(item.name, item.args);
    assert.equal(over.ok, false);
    if (!over.ok) assert.equal(over.error.code, "tool_call_budget_exceeded");
  }
});
