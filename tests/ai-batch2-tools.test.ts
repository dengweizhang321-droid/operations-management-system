import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";
import { validateToolRegistry } from "../lib/ai/tool-registry-contract";
import { resolveDynamicCacheControl, enforceDynamicCachePolicy } from "../worker/cache-policy";

const mockEnv: Record<string, string> = {
  TERUISI_DJANGO_INTERNAL_SECRET: "batch2-tools-test-secret-0123456789abcdef",
  TERUISI_DJANGO_INVENTORY_READER_BASE_URL: "http://127.0.0.1:29011",
  TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL: "http://127.0.0.1:29012",
  TERUISI_DJANGO_WORKFLOW_READER_BASE_URL: "http://127.0.0.1:29021",
  TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL: "http://127.0.0.1:29022",
  TERUISI_DJANGO_MARKET_READER_BASE_URL: "http://127.0.0.1:29031",
  TERUISI_DJANGO_MARKET_WRITER_BASE_URL: "http://127.0.0.1:29032",
  TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL: "http://127.0.0.1:29041",
  TERUISI_DJANGO_ERP_REFERENCE_WRITER_BASE_URL: "http://127.0.0.1:29042",
  TERUISI_DJANGO_FINANCE_MODE: "django",
  TERUISI_DJANGO_FINANCE_READER_BASE_URL: "http://127.0.0.1:29051",
  TERUISI_DJANGO_FINANCE_WRITER_BASE_URL: "http://127.0.0.1:29052",
  TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL: "http://127.0.0.1:29061",
  TERUISI_DJANGO_CUSTOMER_SERVICE_WRITER_BASE_URL: "http://127.0.0.1:29062",
  TERUISI_DJANGO_SALES_READER_BASE_URL: "http://127.0.0.1:29071",
  TERUISI_DJANGO_SALES_WRITER_BASE_URL: "http://127.0.0.1:29072",
  CODEX_MCP_TOKEN: "batch2-mcp-token-0123456789abcdefghijklmnop",
};
(globalThis as typeof globalThis & { __batch2Env?: Record<string, string> }).__batch2Env = mockEnv;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env=globalThis.__batch2Env;", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const { aiToolRegistry, getToolsForPrincipal } = await import("../lib/ai/tool-registry");
const { lookupErpProductMasterForAi } = await import("../lib/ai/erp-reference-tool");
const { callMarketTool } = await import("../lib/market/ai-tools");
const { getSalesCategoryAnalysisForAi, getSalesShopDetailForAi } = await import("../lib/sales/category-ai-tool");
const {
  getAutomationRunStatusPageData,
  getFinanceAnalysisPageData,
  getImportStatusPageData,
  getInventoryJdLogisticsPageData,
  getInventoryTmallWarehousePageData,
  getNewProductWeeklyFollowupPageData,
  listFinanceTargetsPageData,
  listNewProductLinesPageData,
} = await import("../lib/ai/page-data-tools");
const { POST: mcpPost } = await import("../app/mcp/route");

const admin: AppPrincipal = { email: "admin@example.test", displayName: "Admin", role: "admin", scope: null };
const analyst: AppPrincipal = { email: "analyst@example.test", displayName: "Analyst", role: "analyst", scope: null };
const scoped: AppPrincipal = {
  email: "scoped@example.test",
  displayName: "Scoped",
  role: "analyst",
  scope: { warehouses: ["华东仓"], channels: [], platforms: ["京东"] },
};

test("Batch 2 registry validates cleanly and exposes new read-only business tools with strict surface isolation", () => {
  validateToolRegistry(aiToolRegistry);
  const expectedNewTools = [
    "get_sales_shop_detail",
    "lookup_erp_product_master",
    "get_market_filter_options",
    "get_market_top_ranking_items",
    "get_netshop_product_detail",
    "get_netshop_erp_comparison",
  ];
  for (const name of expectedNewTools) {
    const entry = aiToolRegistry.find((item) => item.name === name);
    assert.ok(entry, `${name} must exist in aiToolRegistry`);
    assert.equal(entry.risk, "read_only");
    assert.equal(entry.inputSchema.additionalProperties, false);
    const surfaces: readonly string[] = entry.execution.allowedSurfaces;
    assert.ok(surfaces.includes("dingtalk_chat"));
    assert.ok(surfaces.includes("pi_agent"));
  }
  const dingTalkTools = getToolsForPrincipal(admin, "dingtalk_chat", aiToolRegistry).map((t) => t.name);
  assert.ok(dingTalkTools.includes("get_bi_cockpit"));
  assert.ok(dingTalkTools.includes("get_netshop_product_insights"));
  assert.ok(dingTalkTools.includes("get_netshop_promotion_insights"));
  assert.equal(dingTalkTools.includes("search_personal_memory"), false);
  assert.equal(dingTalkTools.includes("search_system_knowledge"), false);
});

test("lookup_erp_product_master supports product_codes, product_search, combo_search and enforces unscoped scope", async () => {
  await assert.rejects(
    () => lookupErpProductMasterForAi({ mode: "product_search", query: "制冰机" }, { principal: scoped, surface: "test", requestId: "r1" }),
    (error: unknown) => (error as { code?: string }).code === "forbidden",
  );
  const res = await lookupErpProductMasterForAi(
    { mode: "product_codes", codes: ["CODE-1", "CODE-2"] },
    { principal: analyst, surface: "test", requestId: "r2" },
    {
      async read(_principal, request) {
        assert.equal(request.operation, "product_codes");
        return {
          revision: "5:abcdef123456",
          data: {
            items: [{
              productCode: "CODE-1", productName: "商用制冰机", brand: "志高", specification: "50kg",
              barcode: "6901234", category: "制冰机", supplier: "工厂A", productStatus: "在售", updatedAt: "2026-10-01",
            }],
          },
        } as never;
      },
    },
  );
  assert.equal(res.returned, 1);
  assert.deepEqual(res.missingCodes, ["CODE-2"]);
  assert.equal(res.erpReferenceRevision, "5:abcdef123456");
});

test("market filter options and top ranking items propagate AbortSignal and bound results", async (t) => {
  const controller = new AbortController();
  let seenSignal: AbortSignal | undefined;
  let seenPayload: Record<string, unknown> | undefined;
  t.mock.method(globalThis, "fetch", async (_input: string | URL | Request, init?: RequestInit) => {
    seenSignal = init?.signal ?? undefined;
    const rawText = typeof init?.body === "string"
      ? init.body
      : init?.body instanceof Uint8Array
        ? new TextDecoder().decode(init.body)
        : "{}";
    seenPayload = JSON.parse(rawText) as Record<string, unknown>;
    if (seenPayload.operation === "filter_options") {
      return Response.json(
        {
          filters: {
            categories: [{ value: "制冰机", count: 120 }, { value: "展示柜", count: 80 }, { value: "开水器", count: 40 }],
            scopes: [{ value: "TOP100", count: 240 }],
            brands: [{ value: "志高", count: 55 }],
            rankingDimensions: [{ value: "SKU", count: 200 }, { value: "SPU", count: 40 }],
            operationModes: [{ value: "POP", count: 100 }],
            subcategories: [],
            priceBands: [],
          },
        },
        { headers: { "x-market-data-revision": "9:abcdef123456" } },
      );
    }
    return Response.json(
      {
        dataRange: { startDate: "2026-09-01", endDate: "2026-09-30" },
        pagination: { page: 1, pageSize: 10, total: 5, returned: 3, truncated: false },
        items: [
          { skuCode: "1001", productName: "热卖制冰机", brand: "志高", rank: 1, gmvCents: 120000, internalRaw: "omit" },
          { skuCode: "1002", productName: "竞品制冰机", brand: "某牌", rank: 2, gmvCents: 90000 },
          { skuCode: "1003", productName: "第三名制冰机", brand: "他牌", rank: 3, gmvCents: 80000 },
        ],
      },
      { headers: { "x-market-data-revision": "9:abcdef123456" } },
    );
  });
  const opts = await callMarketTool("get_market_filter_options", { limit: 2 }, analyst, { signal: controller.signal });
  assert.ok(seenSignal);
  assert.deepEqual((opts.categories as { items: string[]; total: number; truncated: boolean }), { items: ["制冰机", "展示柜"], total: 3, truncated: true });

  const ranking = await callMarketTool("get_market_top_ranking_items", { category: "制冰机", limit: 2, page: 1 }, analyst, { signal: controller.signal });
  assert.equal(seenPayload?.view, "ranking");
  assert.equal(seenPayload?.pageSize, 10); // Clamped to Django minimum 10 on page 1, then sliced to requested limit
  const items = ranking.items as Array<Record<string, unknown>>;
  assert.equal(items.length, 2);
  assert.equal((ranking.pagination as { pageSize: number; returned: number; truncated: boolean }).pageSize, 2);
  assert.equal((ranking.pagination as { pageSize: number; returned: number; truncated: boolean }).returned, 2);
  assert.equal((ranking.pagination as { pageSize: number; returned: number; truncated: boolean }).truncated, true);
  assert.equal("internalRaw" in items[0]!, false);

  await assert.rejects(
    () => callMarketTool("get_market_top_ranking_items", { category: "制冰机", limit: 2, page: 2 }, analyst, { signal: controller.signal }),
    (error: unknown) => (error as { status?: number }).status === 400,
  );
});

test("sales category supports level/granularity/page and get_sales_shop_detail projects bounded categories", async () => {
  let seenUrl = "";
  const route = async ({ request }: { request: Request }) => {
    seenUrl = request.url;
    if (request.url.includes("/api/sales/category-analysis")) {
      return Response.json({
        range: { startDate: "2026-09-01", endDate: "2026-09-30" },
        comparisonPeriods: {},
        dataCutoffDate: "2026-09-30",
        categoryHierarchy: {},
        filtersApplied: {},
        filterOptions: { categories: ["制冷设备"], totals: { categories: 1 } },
        summary: { netSalesCents: 1000 },
        uncategorized: {},
        ranking: [],
        trend: { items: [], returned: 0, truncated: false },
        details: { items: [{ category: "制冰机" }], pagination: { page: 2, pageSize: 10, total: 25, returned: 1, truncated: true } },
      });
    }
    return Response.json({
      range: { startDate: "2026-09-01", endDate: "2026-09-30" },
      comparisonPeriods: {},
      platform: "京东",
      shop: "志高商用设备旗舰店",
      current: { netSalesCents: 50000 },
      previous: { netSalesCents: 40000 },
      yearAgo: { netSalesCents: 30000 },
      mom: 0.25,
      yoy: 0.66,
      shareRate: 0.4,
      scopeNetSalesCents: 125000,
      daily: [{ date: "2026-09-01", netSalesCents: 50000 }],
      previousDaily: [{ date: "2026-08-01", netSalesCents: 40000 }],
      categories: Array.from({ length: 5 }, (_, i) => ({ category: `品类${i}`, netSalesCents: 10000 - i })),
      pagination: { total: 5, returned: 5, truncated: false },
    });
  };
  const cat = await getSalesCategoryAnalysisForAi(
    { startDate: "2026-09-01", endDate: "2026-09-30", level: "2", granularity: "week", page: 2, limit: 10 },
    analyst,
    { route: route as never },
  );
  assert.match(seenUrl, /level=2/);
  assert.match(seenUrl, /granularity=week/);
  assert.match(seenUrl, /page=2/);
  assert.equal(cat.page, 2);

  const shop = await getSalesShopDetailForAi(
    { startDate: "2026-09-01", endDate: "2026-09-30", targetPlatform: "京东", targetShop: "志高商用设备旗舰店", limit: 2 },
    analyst,
    { route: route as never },
  );
  assert.equal(shop.categories.length, 2);
  assert.equal(shop.categoriesTruncated, true);

  // Preserve 400/403 from Django instead of masking as 503, and reject missing `current`.
  await assert.rejects(
    () => getSalesShopDetailForAi(
      { startDate: "2026-09-01", endDate: "2026-09-30", targetPlatform: "京东", targetShop: "无权店" },
      analyst,
      { route: (async () => Response.json({ error: "无权查看该店铺", code: "access_denied" }, { status: 403 })) as never },
    ),
    (error: unknown) => (error as { status?: number; code?: string }).status === 403 && (error as { code?: string }).code === "access_denied",
  );
  await assert.rejects(
    () => getSalesShopDetailForAi(
      { startDate: "2026-09-01", endDate: "2026-09-30", targetPlatform: "京东", targetShop: "志高商用设备旗舰店" },
      analyst,
      { route: (async () => Response.json({ current: null })) as never },
    ),
    (error: unknown) => (error as { status?: number }).status === 503,
  );
});

test("page-data-tools cover tmall_warehouse, jd_logistics, new_product_lines, weekly_followup, finance target filters, automation runs/exceptions, and new import sources", async () => {
  const tmall = await getInventoryTmallWarehousePageData(
    { operation: "monitor", warehouse: "菜鸟杭州仓", limit: 2 },
    { principal: analyst },
    {
      readInventoryTmallWarehouse: async (query) => {
        assert.equal(query.get("operation"), "monitor");
        assert.equal(query.get("warehouse"), "菜鸟杭州仓");
        return {
          success: true,
          data: {
            totals: { itemCount: 10, totalQuantity: 250 },
            asOf: [{ owner: "菜鸟", snapshotDate: "2026-10-01" }],
            items: [{ productCode: "S1", totals: { availableQty: 30 }, secretToken: "drop" }],
            total: 10,
            page: 1,
            pageSize: 2,
          },
        };
      },
    },
  );
  assert.equal(tmall.items.length, 1);
  assert.equal(tmall.items[0]?.availableQty, 30);
  assert.equal("secretToken" in tmall.items[0]!, false);
  assert.equal((tmall.metrics as Record<string, unknown>).totalQuantity, 250);
  assert.equal(tmall.pagination.total, 10);
  assert.equal(tmall.pagination.truncated, true);

  const jdLog = await getInventoryJdLogisticsPageData(
    { operation: "inventory_monitor", healthState: "warning", limit: 2 },
    { principal: analyst },
    {
      readInventoryJdLogistics: async (query) => {
        assert.equal(query.get("operation"), "inventory_monitor");
        assert.equal(query.get("healthState"), "warning");
        return {
          success: true,
          data: {
            totals: { totalAvailableQty: 200 },
            healthCounts: { warning: 3, healthy: 12 },
            items: [{ warehouseName: "北京仓", availableQuantity: 20 }],
            total: 5,
            page: 1,
            pageSize: 2,
          },
        };
      },
    },
  );
  assert.equal(jdLog.items[0]?.warehouseName, "北京仓");
  assert.equal((jdLog.healthCounts as Record<string, unknown>)?.warning, 3);
  assert.equal(jdLog.pagination.total, 5);
  assert.equal(jdLog.pagination.truncated, true);

  const lines = await listNewProductLinesPageData(
    { q: "制冰", limit: 5 },
    { principal: analyst },
    {
      readNewProductLines: async () => ({
        workflowRevision: "4:abcdef123456",
        items: [
          { id: "l1", name: "新款制冰机", active: true, matchTerms: ["制冰"], codes: [{ productCode: "C1", productName: "制冰1" }] },
          { id: "l2", name: "停用线", active: false, matchTerms: ["制冰"], codes: [] },
        ],
      }),
    },
  );
  assert.equal(lines.items.length, 1);
  assert.equal(lines.items[0]?.codeCount, 1);

  const weekly = await getNewProductWeeklyFollowupPageData(
    { weekStart: "2026-09-28", limit: 1 },
    { principal: analyst },
    {
      readNewProductWeeklyFollowup: async (weekStart) => {
        assert.equal(weekStart, "2026-09-28");
        return { weekStart: "2026-09-28", weekEnd: "2026-10-04", summary: { lineCount: 2 }, lines: [{ id: "l1" }, { id: "l2" }] };
      },
    },
  );
  assert.equal(weekly.truncated, true);
  assert.equal(weekly.lines.length, 1);

  const finAnalysis = await getFinanceAnalysisPageData(
    {},
    { principal: analyst },
    {
      readFinanceAnalysis: async () => ({
        hasData: true,
        expenses: Array.from({ length: 25 }, (_, i) => ({ name: `费${i}`, current: i })),
        shops: Array.from({ length: 22 }, (_, i) => ({ name: `店${i}` })),
      }),
    },
  );
  assert.equal(finAnalysis.expensesTruncated, true);
  assert.equal(finAnalysis.expensesTotal, 25);
  assert.equal(finAnalysis.shopsTruncated, true);

  let targetFilters: unknown;
  await listFinanceTargetsPageData(
    { page: 1, limit: 10, periodType: "month", periodKey: "2026-10", platform: "京东", shopName: "志高商用设备旗舰店", manager: "张三" },
    { principal: analyst },
    {
      readFinanceTargets: async (input) => {
        targetFilters = input;
        return { items: [], pagination: { page: 1, pageSize: 10, total: 0 } };
      },
    },
  );
  assert.deepEqual(targetFilters, {
    page: 1, pageSize: 10, periodType: "month", periodKey: "2026-10", platform: "京东", shopName: "志高商用设备旗舰店", manager: "张三",
  });

  const runs = await getAutomationRunStatusPageData(
    { view: "runs", workflowKey: "jd", planDateFrom: "2026-10-01", limit: 5 },
    { principal: analyst },
    {
      readAutomationRuns: async (query) => {
        assert.equal(query.get("chainKey"), "jd_products");
        assert.equal(query.get("planDateFrom"), "2026-10-01");
        return { items: [{ id: "run-1", overallStatus: "completed" }], pagination: { page: 1, pageSize: 5, total: 1 } };
      },
    },
  );
  assert.equal(runs.page, "workflow.automation.runs");
  assert.equal(runs.chainKey, "jd_products");
  assert.equal(runs.items.length, 1);

  const exc = await getAutomationRunStatusPageData(
    { view: "exceptions", workflowKey: "jd_promotion_cut_meat" },
    { principal: analyst },
    {
      readAutomationExceptions: async (query) => {
        assert.equal(query.get("chainKey"), "jd_promotion");
        assert.equal(query.get("subjectKey"), "jd-maidehao-operator1");
        assert.equal(query.get("ruleKey"), null);
        return {
          needsHuman: { count: 2, label: "待人工" },
          stuck: { count: 1, label: "持续阻塞" },
          resultUnknown: { count: 0, label: "无法核实" },
          basis: { planDateFrom: "2026-10-01" },
        };
      },
    },
  );
  assert.equal(exc.page, "workflow.automation.exceptions");
  assert.equal(exc.total, 3);
  assert.equal((exc.summary as Record<string, unknown>).needsHumanCount, 2);
  assert.equal((exc.summary as Record<string, unknown>).stuckCount, 1);

  await assert.rejects(
    () => getImportStatusPageData({ source: "market" }, { principal: analyst }),
    (error: unknown) => (error as { code?: string }).code === "insufficient_role",
  );
  const marketBatches = await getImportStatusPageData(
    { source: "market", limit: 2 },
    { principal: admin },
    { readImportBatches: async (source) => { assert.equal(source, "market"); return { items: [{ id: "m1", status: "completed" }], pagination: { page: 1, pageSize: 2, total: 1 } }; } },
  );
  assert.equal(marketBatches.items[0]?.id, "m1");
});

test("MCP route rejects oversized request bodies with 413 and worker cache policy preserves SSE no-transform", async () => {
  const oversized = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping", params: { pad: "x".repeat(300 * 1024) } });
  const response = await mcpPost(new Request("https://ops.example/mcp", {
    method: "POST",
    headers: { authorization: `Bearer ${mockEnv.CODEX_MCP_TOKEN}`, "content-type": "application/json" },
    body: oversized,
  }));
  assert.equal(response.status, 413);

  assert.equal(resolveDynamicCacheControl({
    pathname: "/api/ai/chat/stream",
    method: "POST",
    status: 200,
    requestAccept: "text/event-stream",
    requestRsc: null,
    responseCacheControl: "private, no-store, no-transform",
    responseContentType: "text/event-stream; charset=utf-8",
  }), null);

  const sseResponse = new Response("event: ping\ndata: {}\n\n", {
    status: 200,
    headers: {
      "content-type": "text/event-stream; charset=utf-8",
      "cache-control": "private, no-store, no-transform",
    },
  });
  const guarded = enforceDynamicCachePolicy(new Request("https://ops.example/api/ai/chat/stream", { method: "POST" }), sseResponse);
  assert.equal(guarded.headers.get("cache-control"), "private, no-store, no-transform");
});
