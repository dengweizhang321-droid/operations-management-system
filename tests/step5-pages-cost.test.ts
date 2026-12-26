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
