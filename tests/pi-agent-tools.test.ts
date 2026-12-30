import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { validateToolArguments, validateToolRegistry } from "../lib/ai/tool-registry-contract";

registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "cloudflare:workers") return { url: "data:text/javascript,export const env={};", shortCircuit: true };
  return nextResolve(specifier, context);
} });
const { aiToolRegistry, getToolsForPrincipal, getOpenAiTools, getAnthropicTools, executeRegisteredToolCall } = await import("../lib/ai/tool-registry");
const actor = { email: "pi-fixture@example.invalid", displayName: "Fixture", role: "analyst" as const, scope: null };

test("Pi explicitly admits its reviewed read tools without inheriting legacy agent or future entries", () => {
  validateToolRegistry(aiToolRegistry);
  const names = getToolsForPrincipal(actor, "pi_agent").map(item => item.name);
  for (const name of ["start_pi_dataset_export", "get_pi_dataset_export", "describe_system_datasets", "query_system_dataset", "get_data_freshness", "get_sales_summary", "get_inventory_health", "get_netshop_performance"]) assert.ok(names.includes(name), name);
  // 这四个仍留在旧 agent 面上：Pi 没有评审接通它们，继承即越界。
  // search_personal_memory 已由 5d2608ce（P0-02）评审后显式接通 pi_agent，
  // 单店隔离走执行 context 的 singleShop 而非工具参数，边界由
  // tests/ai-single-shop-edge-gate.test.ts 单独证明，故不再列入排除。
  for (const name of ["run_pandas_analysis", "get_customer_service_conversations", "get_workflow_page_data", "get_automation_run_status"]) assert.ok(!names.includes(name), name);
  // 上面的排除清单是手工维护的，只认这四个名字；任何未被它点名的新接通都会静默通过，
  // 本基线就是这样变红的。补一条完整名册断言做兜底：pi_agent 成员只能经 piReadOnly()
  // 显式声明（lib/ai/tool-registry.ts:141），新增无关工具不会进入这里，所以这条只会在
  // 「确有一次 Pi 准入变更」时失败——那正是需要评审的时刻。
  assert.deepEqual([...names].sort(), [
    "check_codex_dataset",
    "describe_system_datasets",
    "get_bi_cockpit",
    "get_data_freshness",
    "get_finance_page_data",
    "get_inventory_health",
    "get_inventory_page_data",
    "get_jd_cs_manager",
    "get_jd_hot_keywords",
    "get_jd_self_operated_reconciliation",
    "get_jd_sku_keyword_ranks",
    "get_market_benchmark_groups",
    "get_market_brand_analysis",
    "get_market_filter_options",
    "get_market_overview",
    "get_market_price_band_analysis",
    "get_market_sku_trend",
    "get_market_top_ranking_items",
    "get_netshop_erp_comparison",
    "get_netshop_insights_context",
    "get_netshop_page_data",
    "get_netshop_performance",
    "get_netshop_product_detail",
    "get_netshop_product_insights",
    "get_netshop_promotion_insights",
    "get_netshop_promotion_object_detail",
    "get_netshop_sku_attributes",
    "get_pi_dataset_export",
    "get_pi_netshop_performance_page",
    "get_product_performance",
    "get_product_subdivision_mapping",
    "get_sales_category_analysis",
    "get_sales_shop_detail",
    "get_sales_subdivision_analysis",
    "get_sales_summary",
    "list_replenishment_plans",
    "lookup_erp_product_master",
    "query_system_dataset",
    "read_skill_reference",
    "request_codex_dataset",
    "search_personal_memory",
    "search_system_knowledge",
    "start_pi_dataset_export",
  ]);
  assert.equal(new Set(names).size, names.length, "pi_agent 名册不得有重复条目");
  const existing = aiToolRegistry.find(item => item.name === "get_sales_summary")!;
  const future = { ...existing, name: "future_tool", execution: { ...existing.execution, allowedSurfaces: ["ai_agent" as const] } };
  assert.deepEqual(getToolsForPrincipal(actor, "pi_agent", [future]), []);
  assert.ok(!getToolsForPrincipal({ ...actor, role: "viewer" }, "pi_agent").some(item => item.name === "start_pi_dataset_export"));
  assert.ok(!getToolsForPrincipal({ ...actor, role: "admin", scope: { warehouses: [], channels: ["fixture"], platforms: [] } }, "pi_agent").some(item => item.name === "get_system_dataset_records"));
  for (const entry of getToolsForPrincipal(actor, "pi_agent")) {
    assert.equal(entry.risk, "read_only");
    assert.deepEqual(getOpenAiTools(actor, "pi_agent").find(item => item.function.name === entry.name)?.function.parameters,
      getAnthropicTools(actor, "pi_agent").find(item => item.name === entry.name)?.input_schema);
  }
});

test("Pi export rejects paths, identity injection and unavailable audit before dispatch", async () => {
  const entry = aiToolRegistry.find(item => item.name === "start_pi_dataset_export")!;
  const args = { dataset: "inventory_health", queryJson: "{}" };
  validateToolArguments(args, entry.inputSchema);
  for (const extra of [{ path: "/etc/passwd" }, { ownerEmail: "other@example.invalid" }, { surface: "ai_chat" }, { sql: "SELECT 1" }, { sessionId: "other" }, { operationId: "other" }]) assert.throws(() => validateToolArguments({ ...args, ...extra }, entry.inputSchema));
  let called = 0;
  const result = await executeRegisteredToolCall(entry.name, args, { principal: actor, surface: "pi_agent", requestId: "pi-audit-fixture" }, {
    entries: [{ ...entry, handler: async () => { called++; return {}; } }], audit: async () => { throw Error("audit down"); },
  });
  assert.equal(result.ok, false);
  assert.equal(called, 0);
});

test("Pi exports require the stable gateway call identity even when an audit invocation exists", async () => {
  for (const name of ["start_pi_dataset_export", "get_pi_dataset_export"]) {
    const entry = aiToolRegistry.find(item => item.name === name)!;
    const args = name === "start_pi_dataset_export" ? { dataset: "inventory_health", queryJson: "{}" } : { exportId: "fixture" };
    for (const providerCallId of [undefined, "", "invalid:gateway-id"]) {
      await assert.rejects(entry.handler(args, { principal: actor, surface: "pi_agent", requestId: "pi-parent", invocationId: "fresh-audit-only", providerCallId }),
        (error: unknown) => (error as { code?: string }).code === "forbidden");
    }
  }
});

test("nested Pi dataset discovery, query and export preserve surface and true principal over signed transport", async t => {
  const savedFetch = globalThis.fetch;
  const env = { TERUISI_DJANGO_INTERNAL_SECRET: "isolated-pi-transport-secret-abcdefghijklmnopqrstuvwxyz", TERUISI_DJANGO_AI_READER_BASE_URL: "http://127.0.0.1:18111", TERUISI_DJANGO_AI_WRITER_BASE_URL: "http://127.0.0.1:18112" };
  const saved = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  Object.assign(process.env, env);
  t.after(() => { globalThis.fetch = savedFetch; for (const [key, value] of Object.entries(saved)) { if (value === undefined) delete process.env[key]; else process.env[key] = value; } });
  const operations: string[] = [];
  globalThis.fetch = async (url, init) => {
    const payload = JSON.parse(String(init?.body));
    assert.equal(String(url), `http://127.0.0.1:${payload.operation.startsWith("datasets-") ? "18111" : "18112"}/api/ai/consumer`);
    assert.equal(payload.surface, "pi_agent");
    const headers = new Headers(init?.headers);
    assert.match(headers.get("x-teruisi-signature")!, /^v1=[a-f0-9]{64}$/);
    const encoded = headers.get("x-teruisi-principal")!.replaceAll("-", "+").replaceAll("_", "/");
    assert.equal(JSON.parse(Buffer.from(encoded, "base64").toString()).email, actor.email);
    operations.push(payload.operation);
    if (payload.operation === "pi-export-start") assert.equal(payload.operationId, "pi-start_pi_dataset_export");
    return Response.json({ exportId: "fixture" }, { headers: { "x-ai-revision": "1" } });
  };
  for (const [name, args] of [["describe_system_datasets", {}], ["query_system_dataset", { dataset: "inventory_health", queryJson: "{}" }], ["start_pi_dataset_export", { dataset: "inventory_health", queryJson: "{}" }], ["get_pi_dataset_export", { exportId: "fixture" }]] as const) {
    const entry = aiToolRegistry.find(item => item.name === name)!;
    await entry.handler(args, { principal: actor, surface: "pi_agent", requestId: `pi-${name}`, providerCallId: `gateway-${name}` });
  }
  assert.deepEqual(operations, ["datasets-describe", "datasets-query", "pi-export-start", "pi-export-status"]);
});

test("Pi paged netshop reader preserves domain pagination and rejects unsupported scope before transport", async t => {
  const savedFetch = globalThis.fetch;
  const env = { TERUISI_DJANGO_INTERNAL_SECRET: "isolated-pi-netshop-secret-abcdefghijklmnopqrstuvwxyz", TERUISI_DJANGO_NETSHOP_READER_BASE_URL: "http://127.0.0.1:18021", TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL: "http://127.0.0.1:18022" };
  const saved = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  Object.assign(process.env, env);
  t.after(() => { globalThis.fetch = savedFetch; for (const [key, value] of Object.entries(saved)) { if (value === undefined) delete process.env[key]; else process.env[key] = value; } });
  let calls = 0;
  const entry = aiToolRegistry.find(item => item.name === "get_pi_netshop_performance_page")!;
  const pagination = { page: 2, pageSize: 20, total: 45, truncated: true };
  globalThis.fetch = async (input, init) => {
    calls++;
    const url = new URL(String(input));
    assert.equal(url.origin, env.TERUISI_DJANGO_NETSHOP_READER_BASE_URL);
    assert.equal(url.pathname, "/api/netshop/promotion-performance");
    assert.equal(url.searchParams.get("page"), "2");
    assert.equal(url.searchParams.get("pageSize"), "20");
    assert.equal(url.searchParams.get("outlet"), "京东\u001f测试店");
    assert.match(new Headers(init?.headers).get("x-teruisi-signature")!, /^v1=[a-f0-9]{64}$/);
    return Response.json({ items: [{ sku: "fixture", spend: 1234 }], pagination, monetaryUnit: "CNY_CENT", dataCutoffDate: "2026-10-16" }, { headers: { "x-netshop-data-revision": "7:aaaaaaaaaaaa" } });
  };
  const args = { dataset: "promotion", platform: "京东", shop: "测试店", page: 2, limit: 20 };
  const result = await entry.handler(args, { principal: actor, surface: "pi_agent", requestId: "page-fixture" });
  assert.deepEqual(result.pagination, pagination);
  assert.equal(result.consistency, "live_per_page");
  assert.equal(result.dataCutoffDate, "2026-10-16");
  assert.equal(result.sourceRevision, "7:aaaaaaaaaaaa");
  const scoped = { ...actor, scope: { warehouses: ["no-attribution"], channels: [], platforms: ["京东"] } };
  await assert.rejects(entry.handler(args, { principal: scoped, surface: "pi_agent", requestId: "deny-fixture" }));
  assert.equal(calls, 1);
});

test("bounded read-only market benchmark groups and JD self-operated reconciliation tools use signed readers and enforce unscoped bounds", async t => {
  const savedFetch = globalThis.fetch;
  const env = {
    TERUISI_DJANGO_INTERNAL_SECRET: "isolated-pi-stage23-secret-abcdefghijklmnopqrstuvwxyz",
    TERUISI_DJANGO_MARKET_MODE: "django",
    TERUISI_DJANGO_MARKET_READER_BASE_URL: "http://127.0.0.1:18031",
    TERUISI_DJANGO_MARKET_WRITER_BASE_URL: "http://127.0.0.1:18032",
    TERUISI_DJANGO_INVENTORY_READER_BASE_URL: "http://127.0.0.1:18051",
    TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL: "http://127.0.0.1:18052",
  };
  const saved = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  Object.assign(process.env, env);
  t.after(() => {
    globalThis.fetch = savedFetch;
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });

  const marketTool = aiToolRegistry.find(item => item.name === "get_market_benchmark_groups")!;
  const selfOpTool = aiToolRegistry.find(item => item.name === "get_jd_self_operated_reconciliation")!;
  assert.equal(marketTool.risk, "read_only");
  assert.equal(marketTool.annotations.readOnlyHint, true);
  assert.ok(marketTool.execution.timeoutMs <= 30_000);
  assert.equal(selfOpTool.risk, "read_only");
  assert.equal(selfOpTool.annotations.readOnlyHint, true);
  assert.ok(selfOpTool.execution.timeoutMs <= 30_000);

  const scoped = { ...actor, scope: { warehouses: [], channels: [], platforms: ["京东"] } };
  assert.ok(!getToolsForPrincipal(scoped, "pi_agent").some(item => item.name === "get_market_benchmark_groups"));
  assert.ok(!getToolsForPrincipal(scoped, "pi_agent").some(item => item.name === "get_jd_self_operated_reconciliation"));

  const seenUrls: string[] = [];
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input));
    seenUrls.push(`${url.origin}${url.pathname}${url.search}`);
    assert.equal(init?.method, "GET");
    assert.match(new Headers(init?.headers).get("x-teruisi-signature")!, /^v1=[a-f0-9]{64}$/);
    if (url.origin === env.TERUISI_DJANGO_MARKET_READER_BASE_URL) {
      return Response.json(
        { status: "ok", groupsScanned: 2, anomalyCount: 0 },
        { headers: { "x-market-data-revision": "3:bbbbbbbbbbbb" } },
      );
    }
    return Response.json(
      { items: [{ billingKey: "fee:pickup_delivery:F001", settleAmountCents: -1200 }], total: 1 },
      { headers: { "x-inventory-data-revision": "9:cccccccccccc" } },
    );
  };

  const marketRes = await marketTool.handler(
    { action: "sentinel", asOfDate: "2026-12-23" },
    { principal: actor, surface: "pi_agent", requestId: "bench-1" },
  ) as Record<string, unknown>;
  assert.equal(marketRes.sourceRevision, "3:bbbbbbbbbbbb");
  assert.equal(marketRes.groupsScanned, 2);

  const selfOpRes = await selfOpTool.handler(
    { operation: "logistics_bills", billType: "pickup_delivery", diffOnly: true, page: 1, limit: 25 },
    { principal: actor, surface: "pi_agent", requestId: "selfop-1" },
  ) as Record<string, unknown>;
  assert.equal(selfOpRes.sourceRevision, "9:cccccccccccc");
  assert.deepEqual(seenUrls, [
    "http://127.0.0.1:18031/api/market/benchmark-groups?action=sentinel&asOfDate=2026-12-23",
    "http://127.0.0.1:18051/api/inventory/jd-self-operated?operation=logistics_bills&page=1&pageSize=25&billType=pickup_delivery&diffOnly=true",
  ]);
});
