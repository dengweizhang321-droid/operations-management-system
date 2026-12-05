import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test, { afterEach, beforeEach } from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";
import type { AiToolEntry } from "../lib/ai/tool-registry-contract";

const environment = {
  TERUISI_DJANGO_NETSHOP_READER_BASE_URL: "https://reader.example.test",
  TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL: "https://writer.example.test",
  TERUISI_DJANGO_INTERNAL_SECRET: "synthetic-jd-sku-erp-lookup-ai-test-secret-0123456789",
  TERUISI_DJANGO_NETSHOP_TIMEOUT_MS: "120000",
};
(globalThis as typeof globalThis & { __jdSkuErpLookupAiEnv?: typeof environment }).__jdSkuErpLookupAiEnv = environment;
registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "cloudflare:workers") return { url: "data:text/javascript,export const env=globalThis.__jdSkuErpLookupAiEnv;", shortCircuit: true };
  return nextResolve(specifier, context);
} });
const { aiToolRegistry } = await import("../lib/ai/tool-registry");
const { lookupErpGoodsByJdSkuForAi, NETSHOP_JD_SKU_ERP_LOOKUP_TOOL_NAME: name } = await import("../lib/ai/netshop-jd-sku-erp-lookup-tool");
const { executeToolCallWithRegistry, getAnthropicTools, getOpenAiTools, getVisibleToolCatalog, validateToolRegistry, RegistryToolError } = await import("../lib/ai/tool-registry-contract");
const { createAiToolExecutionRuntime } = await import("../lib/ai/tool-execution-runtime");
const entry: AiToolEntry = aiToolRegistry.find(e => e.name === name)!;
const principal: AppPrincipal = { email: "synthetic-analyst@example.test", displayName: "Synthetic", role: "analyst", scope: null };
const args = { skuIds: ["1001001"] };
const context = { principal, surface: "test" as const, requestId: "synthetic-jd-sku-erp-lookup-ai" };
const originalFetch = globalThis.fetch;
let calls: Array<{ url: URL; init?: RequestInit }> = [];
let payload: Record<string, unknown>;
let revision: string | null;

function response(data: unknown = payload, status = 200, header: string | null = revision) {
  return Response.json(data, { status, headers: header === null ? {} : { "X-Netshop-Data-Revision": header } });
}
beforeEach(() => {
  calls = [];
  payload = {
    schemaVersion: "netshop-jd-sku-erp-lookup-v1", sourceRevision: "1:aaaaaaaaaaaa",
    erpSourceRevision: "1:bbbbbbbbbbbb", status: "complete",
    searchedShops: [{ shopName: "京东旗舰店", snapshotDate: "2026-11-01" }],
    results: [{ skuId: "1001001", shopName: "京东旗舰店", platform: "京东",
      masterSnapshot: { platform: "京东", shopName: "京东旗舰店", snapshotDate: "2026-11-01", importBatchId: "b1" },
      status: "goods", merchantCode: "ERP-001", erpProductCode: "ERP-001", erpProductName: "家用净水器",
      specification: "标准版", barcode: "690000000111", erpSource: { batchId: "e1", completedAt: "2026-10-01T00:00:00Z", createdAt: "2026-10-01T00:00:00Z" },
      note: "已在ERP精确匹配到货品，本条结果为ERP权威数据，不得改写编号。" }],
  };
  revision = "1:aaaaaaaaaaaa";
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input));
    assert.equal(url.origin, environment.TERUISI_DJANGO_NETSHOP_READER_BASE_URL);
    assert.equal(url.pathname, "/api/netshop/jd-sku-erp-lookup");
    calls.push({ url, init }); return response();
  };
});
afterEach(() => { globalThis.fetch = originalFetch; });

test("actual central entry uniquely derives schema, scope and explicit surfaces", () => {
  validateToolRegistry(aiToolRegistry);
  assert.equal(aiToolRegistry.filter(e => e.name === name).length, 1);
  assert.equal(entry.handler, lookupErpGoodsByJdSkuForAi);
  assert.equal(entry.risk, "read_only");
  assert.equal(entry.scopePolicy, "principal_scope");
  assert.deepEqual(entry.allowedRoles, ["viewer", "analyst", "operator", "admin"]);
  assert.deepEqual(entry.execution.allowedSurfaces, ["ai_chat", "ai_agent", "codex_mcp", "test", "dingtalk_chat"]);
  assert.equal(entry.execution.environment, "worker_inline");
  assert.equal(entry.execution.mode, "direct");
  for (const role of ["viewer", "analyst", "operator", "admin"] as const) {
    const actor = { ...principal, role };
    for (const surface of entry.execution.allowedSurfaces) {
      assert.equal(getOpenAiTools(actor, surface, aiToolRegistry).find(t => t.function.name === name)?.function.parameters, entry.inputSchema);
      assert.equal(getAnthropicTools(actor, surface, aiToolRegistry).find(t => t.name === name)?.input_schema, entry.inputSchema);
      assert.equal(getVisibleToolCatalog(actor, surface, aiToolRegistry).find(t => t.name === name)?.inputSchema, entry.inputSchema);
    }
    // pi_agent is deliberately not opted in: this tool follows the netshop
    // catalog tools (get_netshop_product_insights / get_netshop_insights_context),
    // none of which expose pi_agent.
    for (const surface of ["pi_agent", "ai_sandbox", "market_ai", "customer_service_ai", "business_collection"] as const) {
      assert.equal(getOpenAiTools(actor, surface, aiToolRegistry).some(t => t.function.name === name), false);
    }
  }
});

test("dingtalk_chat surface is explicitly admitted, matching get_product_performance/get_inventory_health", () => {
  const dingtalkEntry = aiToolRegistry.find(e => e.name === "get_product_performance")!;
  const surfaces: readonly string[] = entry.execution.allowedSurfaces;
  const dingtalkSurfaces: readonly string[] = dingtalkEntry.execution.allowedSurfaces;
  assert.ok(surfaces.includes("dingtalk_chat"));
  assert.ok(dingtalkSurfaces.includes("dingtalk_chat"));
});

test("all declared roles use the signed owning GET and preserve the full DTO", async () => {
  for (const role of ["viewer", "analyst", "operator", "admin"] as const) {
    const data = await entry.handler(args, { ...context, principal: { ...principal, role } });
    assert.deepEqual(data, payload);
    const request = calls.at(-1)!;
    assert.equal(request.init?.method, "GET"); assert.equal(request.init?.body, undefined);
    const headers = new Headers(request.init?.headers);
    assert.match(headers.get("X-Teruisi-Signature")!, /^v1=[a-f0-9]{64}$/);
    assert.equal(JSON.parse(Buffer.from(headers.get("X-Teruisi-Principal")!, "base64url").toString()).role, role);
    assert.deepEqual(request.url.searchParams.getAll("skuId"), ["1001001"]);
    assert.equal(request.url.searchParams.get("shopName"), null);
  }
});

test("shopName is forwarded verbatim when provided", async () => {
  await entry.handler({ skuIds: ["1001001", "1001002"], shopName: "京东旗舰店" }, context);
  const request = calls.at(-1)!;
  assert.deepEqual(request.url.searchParams.getAll("skuId"), ["1001001", "1001002"]);
  assert.equal(request.url.searchParams.get("shopName"), "京东旗舰店");
});

test("platform scope works for 京东 and rejects every unsupported scope before transport", async () => {
  await entry.handler(args, { ...context, principal: { ...principal, scope: { warehouses: [], channels: [], platforms: ["京东"] } } });
  assert.equal(calls.length, 1);
  for (const scope of [
    { warehouses: [], channels: [], platforms: ["天猫"] },
    { warehouses: [], channels: [], platforms: [] },
  ]) await assert.rejects(entry.handler(args, { ...context, principal: { ...principal, scope } }), (e: unknown) => e instanceof RegistryToolError && e.code === "forbidden");
  assert.equal(calls.length, 1);
});

test("closed schema rejects malformed skuIds/shopName without any I/O", async () => {
  const invalid = [
    {},
    { skuIds: [] },
    { skuIds: Array.from({ length: 21 }, (_, i) => String(1000000 + i)) },
    { skuIds: ["1001001", "1001001"] },
    { skuIds: ["12a34"] },
    { skuIds: ["１２３"] },
    { skuIds: ["1".repeat(21)] },
    { skuIds: ["1001001"], shopName: "" },
    { skuIds: ["1001001"], shopName: "x".repeat(101) },
    { skuIds: ["1001001"], extra: "unexpected" },
    { skuIds: [1001001] },
  ];
  for (const value of invalid) await assert.rejects(entry.handler(value, context), (e: unknown) => e instanceof RegistryToolError && e.code === "invalid_arguments");
  assert.equal(calls.length, 0);
});

test("upstream error statuses map to the documented registry tool error codes", async () => {
  for (const [status, expected] of [[403, "forbidden"], [400, "invalid_arguments"], [422, "invalid_arguments"], [503, "service_unavailable"]] as const) {
    globalThis.fetch = async () => response({ error: "upstream", code: "invalid_request" }, status, revision);
    await assert.rejects(entry.handler(args, context), (e: unknown) => e instanceof RegistryToolError && e.code === expected);
  }
});

test("oversized upstream payload is rejected by the tool's own character budget", async () => {
  const sampleResult = (payload.results as Array<Record<string, unknown>>)[0];
  globalThis.fetch = async () => response({ ...payload, results: Array.from({ length: 500 }, (_, i) => ({ ...sampleResult, skuId: String(1000000 + i) })) });
  await assert.rejects(entry.handler(args, context), (e: unknown) => e instanceof RegistryToolError && e.code === "tool_result_too_large");
});

test("cooperative cancellation is observed before and after the Django call", async () => {
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(entry.handler(args, { ...context, signal: controller.signal }), (e: unknown) => e instanceof RegistryToolError && e.code === "tool_cancelled");
  assert.equal(calls.length, 0);
});

test("the registered runtime executes an end-to-end call through the full registry", async () => {
  const result = await executeToolCallWithRegistry(name, args, context, { entries: aiToolRegistry, audit: async () => {} });
  assert.equal(result.ok, true);
  if (result.ok) assert.deepEqual(result.data, payload);
  assert.equal(calls.length, 1);
});

test("the owning runtime enforces this tool's declared per-request call budget", async () => {
  const runtime = createAiToolExecutionRuntime({ context, entries: aiToolRegistry, audit: async () => undefined });
  const limit = entry.execution.maxCallsPerRequest;
  for (let i = 0; i < limit; i++) assert.equal((await runtime.execute(name, args)).ok, true);
  const over = await runtime.execute(name, args);
  assert.equal(over.ok, false);
  if (!over.ok) assert.equal(over.error.code, "tool_call_budget_exceeded");
  assert.equal(calls.length, limit);
});
