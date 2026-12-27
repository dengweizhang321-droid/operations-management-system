import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env={};", shortCircuit: true };
    }
    if (specifier === "next/headers") {
      return { url: "data:text/javascript,export const headers=async()=>new Headers();", shortCircuit: true };
    }
    if (specifier === "@/app/chatgpt-auth") {
      return { url: "data:text/javascript,export const getChatGPTUser=async()=>null;", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const { AuthorizationError } = await import("@/lib/auth/authorization");
type AppPrincipal = import("@/lib/auth/authorization").AppPrincipal;
const { matchStaffRoute } = await import("@/lib/auth/staff-entry");
const {
  applyNetshopStoreQueryParams,
  netshopOutletsForPrincipal,
  netshopPlatformOptionsForPrincipal,
  netshopPlatformsForPrincipal,
  netshopShopParamForPrincipal,
  requireSupportedInsightScope,
} = await import("@/lib/netshop/access");
const {
  defaultRouteForPages,
  filterNavGroupsForPages,
  getModuleSubNavItems,
  isModuleViewAllowedForPages,
} = await import("@/app/shell/navigation-catalog");
const { validCategoryAnalysis } = await import("@/lib/sales/category-response");
const { validSalesDetail } = await import("@/lib/sales/detail-response");

const STORE_A_KEY = "jd-yiyong-director";
const STORE_A_NAME = "志高商用设备旗舰店";
const STORE_B_NAME = "志高切肉机旗舰店";

const staffPrincipal: AppPrincipal = {
  email: "staff-a@example.test",
  displayName: "员工A",
  role: "viewer",
  scope: { channels: [], platforms: [], warehouses: [], stores: [STORE_A_KEY] },
  pages: ["store-panorama", "cs-manager"],
  canViewCost: false,
};

test("staff route allowlist exposes only 5-3/5-4 read endpoints and page_view POST, blocking dangerous APIs", () => {
  for (const [method, path] of [
    ["GET", "/api/netshop/insights-context"],
    ["GET", "/api/netshop/store-panorama"],
    ["GET", "/api/netshop/cs-manager"],
    ["GET", "/api/netshop/product-insights"],
    ["GET", "/api/netshop/product-insights/detail"],
    ["GET", "/api/netshop/products"],
    ["GET", "/api/netshop/product-performance"],
    ["GET", "/api/netshop/promotion-insights"],
    ["GET", "/api/netshop/promotion-insights/detail"],
    ["GET", "/api/netshop/promotion-performance"],
    ["GET", "/api/netshop/promotion-performance/items"],
    ["GET", "/api/netshop/promotion-performance/overview"],
    ["GET", "/api/sales/category-analysis"],
    ["GET", "/api/sales/category-analysis/detail"],
    ["GET", "/api/sales/category-analysis/subdivisions"],
    ["GET", "/api/sales/shop-detail"],
    ["POST", "/api/access-control/access-events"],
  ] as const) {
    assert.equal(matchStaffRoute(method, path).allowed, true, `${method} ${path}`);
  }

  for (const [method, path] of [
    ["GET", "/api/netshop/promotion-diagnostic"],
    ["GET", "/api/netshop/jzt/status"],
    ["GET", "/api/netshop/exclusions"],
    ["GET", "/api/sales/analysis-options"],
    ["GET", "/api/netshop/analysis-options"],
    ["GET", "/api/sales/summary"],
    ["GET", "/api/inventory/overview"],
    ["GET", "/api/market/ranking"],
    ["GET", "/api/search"],
    ["GET", "/api/ai/chat"],
    ["GET", "/api/access-control/access-events"],
    ["POST", "/api/sales/category-analysis"],
    ["POST", "/api/netshop/store-panorama"],
  ] as const) {
    assert.equal(matchStaffRoute(method, path).allowed, false, `${method} ${path}`);
  }
});

test("lib/netshop/access enforces storeKey isolation and auto-fills omitted store", () => {
  requireSupportedInsightScope(staffPrincipal);
  assert.deepEqual(netshopPlatformOptionsForPrincipal(staffPrincipal), ["京东"]);
  assert.deepEqual(netshopPlatformsForPrincipal(staffPrincipal, []), ["京东"]);
  assert.throws(() => netshopPlatformsForPrincipal(staffPrincipal, ["天猫"]), AuthorizationError);
  assert.throws(() => netshopPlatformsForPrincipal(staffPrincipal, [" 京东 "]), AuthorizationError);

  assert.deepEqual(netshopOutletsForPrincipal(staffPrincipal, [], ["京东"]), [
    { platform: "京东", shopName: STORE_A_NAME },
  ]);
  assert.throws(
    () => netshopOutletsForPrincipal(staffPrincipal, [{ platform: "京东", shopName: STORE_B_NAME }], ["京东"]),
    AuthorizationError,
  );
  assert.equal(netshopShopParamForPrincipal(staffPrincipal, null, "京东"), STORE_A_NAME);
  assert.throws(() => netshopShopParamForPrincipal(staffPrincipal, STORE_B_NAME, "京东"), AuthorizationError);
  assert.throws(() => netshopShopParamForPrincipal(staffPrincipal, "全部", "京东"), AuthorizationError);
  assert.throws(() => netshopShopParamForPrincipal(staffPrincipal, ` ${STORE_A_NAME} `, "京东"), AuthorizationError);

  const autoFilled = applyNetshopStoreQueryParams(staffPrincipal, new URLSearchParams({ startDate: "2026-12-20" }));
  assert.deepEqual(autoFilled.getAll("platform"), ["京东"]);
  assert.deepEqual(autoFilled.getAll("outlet"), [`京东\x1f${STORE_A_NAME}`]);

  assert.throws(
    () => applyNetshopStoreQueryParams(staffPrincipal, new URLSearchParams({ outlet: `京东\x1f${STORE_A_NAME} ` })),
    AuthorizationError,
  );
  assert.throws(
    () => applyNetshopStoreQueryParams(staffPrincipal, new URLSearchParams({ outlet: `京东\x1f${STORE_B_NAME}` })),
    AuthorizationError,
  );
});

test("navigation-catalog trims menus strictly by granted pages while leaving undefined unrestricted", () => {
  const groups = filterNavGroupsForPages(["store-panorama", "cs-manager"]);
  const keys = groups.flatMap((g) => g.keys);
  assert.deepEqual(keys, ["shop", "customer_service"]);
  assert.deepEqual(getModuleSubNavItems("shop", { canManageAi: false, allowedPages: ["store-panorama"] }).map((i) => i.view), ["analysis"]);
  assert.deepEqual(getModuleSubNavItems("customer_service", { canManageAi: false, allowedPages: ["cs-manager"] }).map((i) => i.view), ["manager"]);
  assert.deepEqual(defaultRouteForPages(["cs-manager", "store-panorama"]), { module: "customer_service", view: "manager" });
  assert.equal(isModuleViewAllowedForPages("shop", "analysis", ["store-panorama"]), true);
  assert.equal(isModuleViewAllowedForPages("inventory", "overview", ["store-panorama"]), false);
  assert.equal(isModuleViewAllowedForPages("sales", "category", ["store-panorama"]), false);
  // Admin / unrestricted (allowedPages undefined) unchanged
  assert.equal(filterNavGroupsForPages(undefined).flatMap((g) => g.keys).includes("inventory"), true);
});

test("category-response and detail-response accept costHidden:true with null cost fields and reject non-hidden null", () => {
  const baseMetric = {
    category: "制冰设备",
    grossSalesCents: 100000,
    refundAmountCents: 0,
    netSalesCents: 100000,
    costAmountCents: null,
    shareRate: 1,
    positiveQuantity: 2,
    returnQuantity: 0,
    netQuantity: 2,
    refundRate: 0,
    grossProfitCents: null,
    grossMarginRate: null,
    productCount: 1,
    lineCount: 1,
    currentWeekNetSalesCents: 100000,
    previousWeekNetSalesCents: 0,
    yearAgoNetSalesCents: 0,
    weekOverWeekRate: null,
    yearOverYearRate: null,
  };
  const payload = {
    costHidden: true,
    range: { startDate: "2026-12-20", endDate: "2026-12-20", endExclusive: "2026-12-21", timezone: "Asia/Shanghai" },
    effectiveRange: { startDate: "2026-12-20", endDate: "2026-12-20", endExclusive: "2026-12-21", timezone: "Asia/Shanghai" },
    periodAdjustedToDataCutoff: false,
    comparisonPeriods: {
      weekOverWeek: { current: { startDate: "2026-12-14", endDate: "2026-12-20" }, previous: { startDate: "2026-12-07", endDate: "2026-12-13" } },
      yearAgo: { startDate: "2025-12-20", endDate: "2025-12-20" },
    },
    filtersApplied: { dataScope: { mode: "restricted" } },
    summary: {
      grossSalesCents: 100000, refundAmountCents: 0, netSalesCents: 100000,
      costAmountCents: null, positiveQuantity: 2, returnQuantity: 0, netQuantity: 2,
      grossProfitCents: null, grossMarginRate: null, productCount: 1, lineCount: 1, categoryCount: 1,
    },
    uncategorized: { category: "未分类", productCount: 0, netSalesCents: 0, shareRate: 0, visible: false },
    structure: { items: [{ ...baseMetric, rank: 1 }], otherNetSalesCents: 0, otherShareRate: 0, contributionRateTotal: 1 },
    ranking: [{ ...baseMetric, rank: 1 }],
    trend: { granularity: "day", categoryLimit: 8, returned: 1, truncated: false, items: [{ period: "2026-12-20", category: "制冰设备", netSalesCents: 100000, grossProfitCents: null, positiveQuantity: 2, returnQuantity: 0, refundAmountCents: 0 }] },
    details: {
      items: [{ ...baseMetric, trend: { points: [{ period: "2026-12-20", netSalesCents: 100000 }], changeRate: null, direction: "insufficient" } }],
      pagination: { page: 1, pageSize: 20, total: 1, returned: 1, truncated: false },
      sort: { by: "netSalesCents", direction: "desc" },
      trend: { granularity: "day", periodLimit: 24 },
    },
    filterOptions: { categories: ["制冰设备"], channels: ["C"], platforms: ["京东"], outlets: [{ key: "京东\x1fA", platform: "京东", name: "A" }], totals: { categories: 1, channels: 1, platforms: 1, outlets: 1 }, truncated: false, limit: 200 },
  };
  const expected = { startDate: "2026-12-20", endDate: "2026-12-20", page: 1, pageSize: 20, granularity: "day", sortBy: "netSalesCents", direction: "desc" };
  assert.equal(validCategoryAnalysis(payload, expected), true);
  assert.equal(validCategoryAnalysis({ ...payload, costHidden: false }, expected), false);

  const shopDetail = {
    costHidden: true,
    platform: "京东",
    shop: STORE_A_NAME,
    comparisonPeriods: {
      current: { startDate: "2026-12-20", endDate: "2026-12-20" },
      previous: { startDate: "2026-12-19", endDate: "2026-12-19" },
      yearAgo: { startDate: "2025-12-20", endDate: "2025-12-20" },
    },
    current: { netSalesCents: 100000, grossMarginRate: null, orderCount: 1, averageOrderValueCents: 50000 },
    previous: { netSalesCents: 0, grossMarginRate: null, orderCount: 0, averageOrderValueCents: 0 },
    yearAgo: { netSalesCents: 0, grossMarginRate: null, orderCount: 0, averageOrderValueCents: 0 },
    mom: null, yoy: null, shareRate: 1, scopeNetSalesCents: 100000,
    daily: [{ date: "2026-12-20", netSalesCents: 100000 }],
    previousDaily: [{ date: "2026-12-19", netSalesCents: 0 }],
    categories: [{ category: "制冰设备", netSalesCents: 100000, shareRate: 1, mom: null, yoy: null }],
    pagination: { total: 1, returned: 1, truncated: false, limit: 500 },
  };
  assert.equal(validSalesDetail(shopDetail, { kind: "shop", platform: "京东", shop: STORE_A_NAME }, "2026-12-20", "2026-12-20"), true);
  assert.equal(validSalesDetail({ ...shopDetail, costHidden: false }, { kind: "shop", platform: "京东", shop: STORE_A_NAME }, "2026-12-20", "2026-12-20"), false);
});

test("sales-periods-contract accepts costHidden:true with null cost fields and rejects leaks", async () => {
  const { decodeSalesPeriodsForRequest, salesPeriodMetrics, salesPeriodMetricMetadata } = await import("@/lib/netshop/sales-periods-contract");
  const day = "2026-12-20";
  const win = { startDate: day, endExclusive: "2026-12-21", endDate: day, days: 1 };
  const outlet = { platform: "京东", rawShopName: "志高商用设备旗舰店（亿用）", rawChannel: "京东-志高商用设备旗舰店（亿用）" };
  const identityKey = JSON.stringify([outlet.platform, outlet.rawShopName, outlet.rawChannel]);
  const makeValues = () => ({
    netSalesCents: 100000,
    positiveSalesCents: 100000,
    refundCents: 0,
    costCents: null,
    grossProfitCents: null,
    reportedGrossProfitCents: null,
    feeCents: 0,
    netQuantity: 2,
    positiveQuantity: 2,
    returnQuantity: 0,
    netSalesExcludingAccessoriesCents: 100000,
  });
  const makePeriod = () => ({
    values: makeValues(),
    rowCount: 1,
    rowPresence: true,
    orders: {
      basis: "ERP_order_no_only_within_exact_raw_source_identity",
      trustedOrderCount: 1,
      missingOrderNoRows: 0,
      netAmountPerOrder: { unit: "CNY_CENT_PER_ORDER", value: 100000, numerator: 100000, denominator: 1, status: "available", reasonCode: null },
    },
    observations: {
      basis: "imported_business_date_records",
      requestedDays: 1,
      observedDateCount: 1,
      observedDateRanges: [{ startDate: day, endDate: day }],
      completeness: "unknown",
      absenceMeaning: "无记录日期不能判为店日缺源、真实零或完整结算",
    },
  });
  const point = [
    [win.startDate, win.endDate, win.endExclusive, win.days],
    salesPeriodMetrics.map((k) => makeValues()[k]),
    1,
    1,
    0,
    100000,
    1,
    [[day, day]],
  ];
  const req = {
    operation: "netshop_periods_v1" as const,
    current: { startDate: day, endExclusive: "2026-12-21" },
    baseline: { startDate: day, endExclusive: "2026-12-21" },
    rawOutlets: [outlet],
    seriesGrain: "day" as const,
    seriesOutlets: [outlet],
  };
  const payload = {
    schemaVersion: "netshop-sales-periods-v1",
    operation: "netshop_periods_v1",
    scopeKey: "a".repeat(64),
    snapshotToken: "b".repeat(64),
    requestedScope: { current: win, baseline: win, rawOutlets: [outlet], categories: [], seriesIntent: { grain: "day", rawOutlets: [outlet] } },
    scopeMode: "restricted",
    periods: { current: win, baseline: win },
    periodTotals: { current: makePeriod(), baseline: makePeriod() },
    items: [{ identity: outlet, identityKey, current: makePeriod(), baseline: makePeriod() }],
    candidatePagination: { collection: "authorized_two_period_union_before_search_pagination", candidateCount: 1, filteredCount: 1, q: "", page: 1, pageSize: 20, returned: 1, hasMore: false, truncated: false },
    latestRelevantBatch: null,
    sourceRevisions: [{ domain: "sales", kind: "sales_erp_revision_pair", scopeKey: "a".repeat(64), revision: "5:3" }],
    metricSemantics: { date: "d", netSalesCents: "n", costCents: "c", grossProfitCents: "g", reportedGrossProfitCents: "r", quantity: "q", orders: "o", category: "cat" },
    metricMetadata: salesPeriodMetricMetadata,
    series: {
      schemaVersion: "netshop-sales-period-series-v1",
      projection: "native-period-tuples-v1",
      windowColumns: ["startDate", "endDate", "endExclusive", "days"],
      metricColumns: [...salesPeriodMetrics],
      pointColumns: ["window", "values", "rowCount", "trustedOrderCount", "missingOrderNoRows", "netAmountPerOrderValue", "observedDateCount", "observedDateRanges"],
      scopeKey: "a".repeat(64),
      intent: { grain: "day", rawOutlets: [outlet] },
      periods: { current: win, baseline: win },
      basis: { date: "imported_business_date", bucket: "clipped_calendar_day_week_monday_sunday_month", orders: "distinct_ERP_order_no_within_exact_raw_identity_and_bucket", category: "native_resolved_category_cohort", completeness: "unknown" },
      metricMetadata: salesPeriodMetricMetadata,
      sourceRevisions: [{ domain: "sales", kind: "sales_erp_revision_pair", scopeKey: "a".repeat(64), revision: "5:3" }],
      items: [{ identity: outlet, identityKey, current: [point], baseline: [structuredClone(point)] }],
      costHidden: true,
    },
    costHidden: true,
  };
  const decoded = decodeSalesPeriodsForRequest(payload, req, "5:3");
  assert.equal(decoded.costHidden, true);
  assert.equal(decoded.periodTotals.current.values.costCents, null);

  const leaked = structuredClone(payload) as Record<string, any>;
  leaked.periodTotals.current.values.costCents = 0;
  assert.throws(() => decodeSalesPeriodsForRequest(leaked, req, "5:3"));
  assert.throws(() => decodeSalesPeriodsForRequest({ ...payload, costHidden: false }, req, "5:3"));
});

test("access-events POST checks expectedOrigin from staff public origin for HTTPS gateway", async () => {
  const { env } = await import("cloudflare:workers") as { env: Record<string, unknown> };
  const route = await import("@/app/api/access-control/access-events/route");
  const prevEnv = { ...env };
  try {
    Object.keys(env).forEach((k) => delete env[k]);
    Object.assign(env, {
      TERUISI_ENTRY_MODE: "staff",
      TERUISI_STAFF_PUBLIC_ORIGIN: "https://staff.teruisi.example",
      TERUISI_DJANGO_STAFF_SECRET: "s".repeat(32),
      TERUISI_DJANGO_ACCESS_CONTROL_READER_BASE_URL: "http://127.0.0.1:8006",
      TERUISI_DJANGO_ACCESS_CONTROL_WRITER_BASE_URL: "http://127.0.0.1:8007",
    });

    // Matching HTTPS public origin passes origin check even though request URL is HTTP 127.0.0.1 (reaches 401 no cookie)
    const okOriginReq = new Request("http://127.0.0.1:3100/api/access-control/access-events", {
      method: "POST",
      headers: { origin: "https://staff.teruisi.example", "content-type": "application/json" },
      body: JSON.stringify({ page: "store-panorama" }),
    });
    const rOk = await route.POST(okOriginReq);
    assert.equal(rOk.status, 401);

    // Wrong origin rejected with 403
    const badOriginReq = new Request("http://127.0.0.1:3100/api/access-control/access-events", {
      method: "POST",
      headers: { origin: "https://evil.example", "content-type": "application/json" },
      body: JSON.stringify({ page: "store-panorama" }),
    });
    const rBad = await route.POST(badOriginReq);
    assert.equal(rBad.status, 403);

    // Missing public origin rejected with 503
    delete env.TERUISI_STAFF_PUBLIC_ORIGIN;
    const missingReq = new Request("http://127.0.0.1:3100/api/access-control/access-events", {
      method: "POST",
      headers: { origin: "https://staff.teruisi.example", "content-type": "application/json" },
      body: JSON.stringify({ page: "store-panorama" }),
    });
    const rMissing = await route.POST(missingReq);
    assert.equal(rMissing.status, 503);
  } finally {
    Object.keys(env).forEach((k) => delete env[k]);
    Object.assign(env, prevEnv);
  }
});

test("decodeStorePanorama handles ready sales source with visible cost and costHidden:true without runtime error", async () => {
  const { readFileSync } = await import("node:fs");
  const { decodeStorePanorama } = await import("@/app/netshop/panorama/contract");
  const { salesPeriodCostMetrics, salesPeriodMetrics } = await import("@/lib/netshop/sales-periods-contract");

  const load = () => {
    const value = JSON.parse(readFileSync(new URL("./fixtures/netshop-panorama/response-sales-temporal.json", import.meta.url), "utf8"));
    const c = value.context, table = value.tableScope;
    const query = new URLSearchParams({
      platform: c.requestedScope.platforms[0],
      outlet: c.requestedScope.shopKeys[0],
      dimension: c.requestedScope.dimension,
      startDate: c.periods.current.startDate,
      endDate: c.periods.current.endDate,
      periodKind: c.requestedScope.periodKind,
      ...Object.fromEntries(Object.entries(table).map(([key, field]) => [key, String(field)])),
    });
    const revision = c.sourceRevisions.find((ref: { kind: string }) => ref.kind === "owning_revision").revision;
    return { value, query, revision };
  };

  // 1. Visible cost (admin / authorized manager) decodes cleanly with sales ready
  const visible = load();
  const decodedVisible = decodeStorePanorama(visible.value, visible.query, visible.revision);
  assert.equal(decodedVisible.sources.sales.state, "ready");
  assert.equal(decodedVisible.costHidden, undefined);

  // 2. Redacted cost (costHidden:true across owning envelopes, sales data, and panorama top level)
  const hidden = load();
  const costIndices = salesPeriodMetrics
    .map((key, idx) => ((salesPeriodCostMetrics as readonly string[]).includes(key) ? idx : -1))
    .filter((idx) => idx >= 0);
  const redactOwner = (owner: any) => {
    if (!owner) return;
    for (const kind of ["current", "baseline"] as const) {
      for (const k of salesPeriodCostMetrics) owner.periodTotals[kind].values[k] = null;
      for (const item of owner.items ?? []) {
        for (const k of salesPeriodCostMetrics) item[kind].values[k] = null;
      }
    }
    if (owner.series) {
      for (const item of owner.series.items ?? []) {
        for (const kind of ["current", "baseline"] as const) {
          for (const pt of item[kind] ?? []) {
            for (const idx of costIndices) pt[1][idx] = null;
          }
        }
      }
      owner.series.costHidden = true;
    }
    owner.costHidden = true;
  };
  redactOwner(hidden.value.sources.sales.data.owning.previous);
  redactOwner(hidden.value.sources.sales.data.owning.yearAgo);
  hidden.value.sources.sales.data.costHidden = true;
  hidden.value.costHidden = true;

  const decodedHidden = decodeStorePanorama(hidden.value, hidden.query, hidden.revision);
  assert.equal(decodedHidden.costHidden, true);
  assert.equal(decodedHidden.sources.sales.state, "ready");
  assert.equal(decodedHidden.sources.sales.data.costHidden, true);
  assert.equal(decodedHidden.sources.sales.data.owning.previous.periodTotals.current.values.costCents, null);

  // 3. costHidden:false rejected; missing sales.data.costHidden when owning is redacted rejected
  const badTop = structuredClone(hidden.value);
  badTop.costHidden = false;
  assert.throws(() => decodeStorePanorama(badTop, hidden.query, hidden.revision));

  const badSalesFlag = structuredClone(hidden.value);
  delete badSalesFlag.sources.sales.data.costHidden;
  assert.throws(() => decodeStorePanorama(badSalesFlag, hidden.query, hidden.revision));
});
