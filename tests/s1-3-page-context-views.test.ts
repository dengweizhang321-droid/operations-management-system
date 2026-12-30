import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  buildAiPageContextPrompt,
  buildB2bAiPageDetails,
  buildBiCockpitAiPageDetails,
  buildCsManagerAiPageDetails,
  buildFinanceAnnualProgressAiPageDetails,
  buildShopFollowupAiPageDetails,
  buildWeeklyAdviceAiPageDetails,
  createAiPageContext,
  normalizeAiPageContext,
  normalizeAiPageFilters,
  resolveAgentContextHandoffDraft,
} from "../lib/ai/page-context";
import {
  removeAiPageRegistration,
  resolveActiveAiPageRegistration,
  upsertAiPageRegistration,
  type AiPageRegistration,
} from "../app/ai-page-context-provider";
import { isModuleViewKey } from "../app/shell/navigation-catalog";
import { normalizeModuleView } from "../app/shell/module-view-contract";

function resolveShellContext(
  stack: readonly AiPageRegistration[],
  active: string,
  activeModuleView: string,
  globalPeriod = { startDate: "2026-12-01", endDate: "2026-12-28" },
) {
  const reg = resolveActiveAiPageRegistration(stack, active, activeModuleView);
  const details = reg?.details ?? null;
  const effectiveView = details?.viewOverride && isModuleViewKey(active as never, details.viewOverride)
    ? normalizeModuleView(active as never, details.viewOverride)
    : normalizeModuleView(active as never, activeModuleView);
  const usesPeriod = ["dashboard", "shop", "market", "customer_service", "sales", "product"].includes(active)
    && !(active === "market" && effectiveView === "settings")
    && !(active === "sales" && ["finance", "targets"].includes(effectiveView));
  const period = details?.period !== undefined ? details.period : usesPeriod ? globalPeriod : null;
  return createAiPageContext({
    module: active,
    view: effectiveView,
    startDate: period?.startDate,
    endDate: period?.endDate,
    filters: normalizeAiPageFilters(details?.filters) ?? undefined,
  });
}

test("ordered registration stack supports parent update in place, child override, collapse fallback, and view isolation", () => {
  const parentToken = {};
  const childToken = {};
  const otherViewToken = {};

  let stack: AiPageRegistration[] = [];
  // 1. Parent mounts on (shop, promotion)
  stack = upsertAiPageRegistration(stack, {
    token: parentToken,
    module: "shop",
    view: "promotion",
    details: { period: { startDate: "2026-12-01", endDate: "2026-12-28" }, filters: { dataset: "netshop_promotion_insights", platforms: ["京东"] } },
  });
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "promotion")?.details.filters?.dataset, "netshop_promotion_insights");

  // 2. Child (WeeklyPromotionAdvice) expands and pushes onto top of stack
  const childDetails = buildWeeklyAdviceAiPageDetails({
    platform: "京东",
    names: ["切肉机旗舰店", "商用设备店"],
    span: { start: "2026-11-29", end: "2026-12-28" },
    stockDate: "2026-12-27",
  });
  stack = upsertAiPageRegistration(stack, { token: childToken, module: "shop", view: "promotion", details: childDetails });
  assert.equal(stack.length, 2);
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "promotion")?.details.filters?.dataset, "workflow_jzt_weekly_advice");

  // 3. Another view registers without interfering with (shop, promotion)
  stack = upsertAiPageRegistration(stack, {
    token: otherViewToken,
    module: "dashboard",
    view: "overview",
    details: { filters: { dataset: "bi_cockpit" } },
  });
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "promotion")?.token, childToken);
  assert.equal(resolveActiveAiPageRegistration(stack, "dashboard", "overview")?.token, otherViewToken);

  // 4. Parent re-renders in the background and updates details in place — MUST NOT steal top slot from child!
  const beforeOrder = stack.map(item => item.token);
  stack = upsertAiPageRegistration(stack, {
    token: parentToken,
    module: "shop",
    view: "promotion",
    details: { period: { startDate: "2026-12-10", endDate: "2026-12-28" }, filters: { dataset: "netshop_promotion_insights", platforms: ["京东"], query: "切片机" } },
  });
  assert.deepEqual(stack.map(item => item.token), beforeOrder);
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "promotion")?.token, childToken);
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "promotion")?.details.filters?.dataset, "workflow_jzt_weekly_advice");

  // 5. Same payload update returns exact same array reference (no redundant state churn)
  const unchanged = upsertAiPageRegistration(stack, {
    token: parentToken,
    module: "shop",
    view: "promotion",
    details: { period: { startDate: "2026-12-10", endDate: "2026-12-28" }, filters: { dataset: "netshop_promotion_insights", platforms: ["京东"], query: "切片机" } },
  });
  assert.equal(unchanged, stack);

  // 6. Child collapses and unmounts — stack automatically restores updated parent context
  stack = removeAiPageRegistration(stack, childToken);
  const restored = resolveActiveAiPageRegistration(stack, "shop", "promotion");
  assert.equal(restored?.token, parentToken);
  assert.equal(restored?.details.filters?.dataset, "netshop_promotion_insights");
  assert.equal(restored?.details.filters?.query, "切片机");
  assert.deepEqual(restored?.details.period, { startDate: "2026-12-10", endDate: "2026-12-28" });
});

test("viewOverride maps active B2B panel on products slot to outlets and formats prompt title, while rejecting invalid overrides", () => {
  const b2bToken = {};
  const b2bDetails = buildB2bAiPageDetails({
    startDate: "2026-12-01",
    endDate: "2026-12-28",
    periodKind: "custom",
    selectedShopKey: "京东\u001f特瑞斯官方旗舰店",
    shops: [{ shopKey: "京东\u001f特瑞斯官方旗舰店", shopName: "特瑞斯官方旗舰店" }],
    leftTab: "province",
    searchQuery: "商用切肉机",
  });
  const stack = upsertAiPageRegistration([], { token: b2bToken, module: "shop", view: "products", details: b2bDetails });
  const ctx = resolveShellContext(stack, "shop", "products");
  assert.equal(ctx.view, "outlets");
  assert.equal(ctx.filters?.dataset, "jd_b2b");
  assert.deepEqual(ctx.filters?.platforms, ["京东"]);
  assert.deepEqual(ctx.filters?.shops, ["特瑞斯官方旗舰店"]);
  assert.deepEqual(ctx.filters?.outletKeys, ["京东\u001f特瑞斯官方旗舰店"]);
  assert.equal(ctx.filters?.query, "商用切肉机");
  assert.ok(normalizeAiPageContext(ctx));
  assert.match(buildAiPageContextPrompt(ctx), /“网店分析 \/ 企业购（jd_b2b）”/);

  // Invalid / cross-module viewOverride must be safely ignored
  const badStack = upsertAiPageRegistration([], {
    token: {},
    module: "shop",
    view: "products",
    details: { viewOverride: "overview", filters: { dataset: "netshop_product_insights" } },
  });
  const safeCtx = resolveShellContext(badStack, "shop", "products");
  assert.equal(safeCtx.view, "products");
  assert.doesNotMatch(buildAiPageContextPrompt(safeCtx), /企业购/);

  // Reversed period triggers blockedReason
  const reversed = buildB2bAiPageDetails({ startDate: "2026-12-29", endDate: "2026-12-01", leftTab: "bu" });
  assert.equal(reversed.period, null);
  assert.ok(reversed.blockedReason);
});

test("all 6 view detail builders produce strictly valid normalized AiPageContext payloads", () => {
  // 1. B2B
  const b2b = buildB2bAiPageDetails({
    startDate: "2026-12-01",
    endDate: "2026-12-20",
    selectedShopKey: "京东\u001f切肉机店",
    leftTab: "bu",
    searchQuery: "x".repeat(200),
  });
  assert.ok(normalizeAiPageFilters(b2b.filters));
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "shop", view: "outlets", ...b2b.period, filters: b2b.filters })));

  // 2. BI Cockpit (with JSON shop pair + flow filter + GD risk filter)
  const bi = buildBiCockpitAiPageDetails({
    window: { startDate: "2026-12-01", endDate: "2026-12-28" },
    fallbackPeriod: { startDate: "2026-11-29", endDate: "2026-12-28" },
    periodKind: "month",
    platform: "京东",
    shop: JSON.stringify(["京东", "特瑞斯设备店"]),
    mine: true,
    flowPlatform: "天猫",
    flowShop: JSON.stringify(["天猫", "特瑞斯天猫旗舰店"]),
    dimension: "platform",
    gdFilter: "urgent",
    gdFilterLabel: "紧急补货",
  });
  assert.ok(normalizeAiPageFilters(bi.filters));
  assert.deepEqual(bi.filters?.platforms, ["京东"]);
  assert.deepEqual(bi.filters?.shops, ["特瑞斯设备店"]);
  assert.deepEqual(bi.filters?.outletKeys, ["京东\u001f特瑞斯设备店"]);
  assert.deepEqual(bi.filters?.healthStatuses, ["紧急补货"]);
  assert.ok((bi.filters?.scope as string[]).includes("渠道视角：按平台"));
  assert.ok((bi.filters?.scope as string[]).includes("仅看我负责"));
  assert.ok((bi.filters?.scope as string[]).some(s => s.startsWith("流量筛选：天猫")));
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "dashboard", view: "overview", ...bi.period, filters: bi.filters })));

  // BI Cockpit fallback invalid date range -> blockedReason
  const biBad = buildBiCockpitAiPageDetails({
    window: null,
    fallbackPeriod: { startDate: "2026-12-28", endDate: "2026-12-01" },
    periodKind: "custom",
    dimension: "shop",
    gdFilter: "all",
  });
  assert.equal(biBad.period, null);
  assert.ok(biBad.blockedReason);

  // BI Cockpit raw non-JSON shop fallback
  const biRawShop = buildBiCockpitAiPageDetails({
    window: { startDate: "2026-12-01", endDate: "2026-12-28" },
    fallbackPeriod: { startDate: "2026-12-01", endDate: "2026-12-28" },
    periodKind: "month",
    shop: "特瑞斯京东自营店",
    dimension: "shop",
    gdFilter: "all",
  });
  assert.deepEqual(biRawShop.filters?.shops, ["特瑞斯京东自营店"]);
  assert.ok(normalizeAiPageFilters(biRawShop.filters));

  // 3. JD CS Manager — MUST NEVER emit filters.query even if caller has search keywords
  const cs = buildCsManagerAiPageDetails({
    startDate: "2026-12-21",
    endDate: "2026-12-27",
    effectiveShop: "特瑞斯官方旗舰店",
    orderType: "recommended",
    waiterSort: "satisfiedRate",
  });
  assert.equal("query" in (cs.filters ?? {}), false);
  assert.equal(cs.filters?.dataset, "jd_cs_manager");
  assert.deepEqual(cs.filters?.sources, ["推荐订单明细"]);
  assert.equal(cs.filters?.metricKey, "satisfiedRate");
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "customer_service", view: "manager", ...cs.period, filters: cs.filters })));
  const csBad = buildCsManagerAiPageDetails({
    startDate: "2026-12-28",
    endDate: "2026-12-20",
    orderType: "promoted",
    waiterSort: "promotedAmountCents",
  });
  assert.equal(csBad.period, null);
  assert.ok(csBad.blockedReason);

  // 4. Shop Followup
  const followup = buildShopFollowupAiPageDetails({
    view: "open",
    matchedShopName: "切肉机旗舰店",
    expanded: "issue-" + "a".repeat(150),
    checkDate: "2026-12-28",
  });
  assert.equal(followup.period, null);
  assert.equal(followup.filters?.dataset, "workflow_shop_followup");
  assert.equal(followup.filters?.status, "未结案跟进中");
  assert.equal((followup.filters?.selectedIds as string[])[0].length, 120);
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "n8n_workflows", view: "issues", filters: followup.filters })));

  // 5. Weekly Promotion Advice — oversized shop list truncated <= 20, missing span omits period
  const weeklyLoading = buildWeeklyAdviceAiPageDetails({
    platform: "京东",
    names: Array.from({ length: 30 }, (_, i) => `店铺${i + 1}号`),
    span: null,
    stockDate: null,
  });
  assert.equal("period" in weeklyLoading, false);
  assert.equal((weeklyLoading.filters?.shops as string[]).length, 20);
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "shop", view: "promotion", filters: weeklyLoading.filters })));

  const weeklyLoaded = buildWeeklyAdviceAiPageDetails({
    platform: "京东",
    names: ["切肉机旗舰店"],
    span: { start: "2026-11-29", end: "2026-12-28" },
    stockDate: "2026-12-27",
  });
  assert.deepEqual(weeklyLoaded.period, { startDate: "2026-11-29", endDate: "2026-12-28" });
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "shop", view: "promotion", ...weeklyLoaded.period, filters: weeklyLoaded.filters })));

  // 6. Finance Annual Targets — oversized list truncated <= 20 and kept within JSON byte limit
  const annual = buildFinanceAnnualProgressAiPageDetails({
    year: "2026",
    cutoffMonth: "2026-11",
    page: 2,
    items: Array.from({ length: 35 }, (_, i) => ({ platform: "京东", shopName: `超长店铺名称_${i}_` + "测".repeat(50) })),
  });
  assert.equal(annual.period, null);
  assert.equal(annual.filters?.dataset, "finance_annual_targets");
  assert.deepEqual(annual.filters?.months, ["2026", "财报截至2026-11"]);
  assert.ok((annual.filters?.shops as string[]).length <= 20);
  assert.ok(normalizeAiPageFilters(annual.filters));
  assert.ok(normalizeAiPageContext(createAiPageContext({ module: "sales", view: "targets", filters: annual.filters })));
});

test("all 6 views wire useAiPageDetails safely and customer service manager never touches query/orderKeyword", () => {
  const b2bSrc = readFileSync("app/netshop/b2b/B2bAnalysisView.tsx", "utf8");
  assert.match(b2bSrc, /useAiPageDetails\("shop",\s*aiPageDetails\)/);

  const biSrc = readFileSync("app/bi-cockpit-view.tsx", "utf8");
  assert.match(biSrc, /useAiPageDetails\("dashboard",\s*biAiDetails\)/);

  const csSrc = readFileSync("app/customer-service-manager-view.tsx", "utf8");
  assert.match(csSrc, /useAiPageDetails\("customer_service",\s*csAiDetails\)/);
  assert.doesNotMatch(csSrc, /buildCsManagerAiPageDetails\(\{[^}]*?(orderKeyword|orderInput|query)/);

  const followupSrc = readFileSync("app/shop-followup-view.tsx", "utf8");
  assert.match(followupSrc, /useAiPageDetails\("n8n_workflows",\s*followupAiDetails\)/);

  const adviceSrc = readFileSync("app/netshop/promotion/WeeklyPromotionAdvice.tsx", "utf8");
  assert.match(adviceSrc, /useAiPageDetails\("shop",\s*adviceAiDetails,\s*open && names\.length > 0,\s*2\)/);

  const annualSrc = readFileSync("app/finance-annual-progress-view.tsx", "utf8");
  assert.match(annualSrc, /useAiPageDetails\("sales",\s*annualAiDetails\)/);

  const salesSrc = readFileSync("app/sales-module-view.tsx", "utf8");
  assert.match(salesSrc, /useAiPageDetails\("sales",[\s\S]*?activeTab !== "category" && activeTab !== "finance",\s*activeTab === "targets" \? 0 : 1\)/);

  const shopSrc = readFileSync("app/shop-module-view.tsx", "utf8");
  assert.match(shopSrc, /useAiPageDetails\("shop",[\s\S]*?Boolean\(Column\) && !b2bActive\)/);
  assert.match(shopSrc, /useAiPageDetails\(\s*"shop",\s*buildB2bAiPageDetails\([\s\S]*?\),\s*b2bActive,\s*0,\s*\)/);

  const pageSrc = readFileSync("app/page.tsx", "utf8");
  assert.match(pageSrc, /upsertAiPageRegistration/);
  assert.match(pageSrc, /removeAiPageRegistration/);
  assert.match(pageSrc, /resolveActiveAiPageRegistration/);
  assert.match(pageSrc, /isModuleViewKey\(active,\s*details\.viewOverride\)/);
});

test("B2B Suspense fallback keeps outlets/jd_b2b locked before lazy mount, inner view overrides on mount, and exit restores original tab", () => {
  const productsToken = {};
  const b2bFallbackToken = {};
  const b2bInnerToken = {};

  // 1. User starts on (shop, products)
  let stack: AiPageRegistration[] = [];
  stack = upsertAiPageRegistration(stack, {
    token: productsToken,
    module: "shop",
    view: "products",
    details: {
      period: { startDate: "2026-12-01", endDate: "2026-12-28" },
      filters: { dataset: "netshop_product_insights", platforms: ["京东"] },
    },
  });
  assert.equal(resolveShellContext(stack, "shop", "products").view, "products");

  // 2. Click B2B -> outer products disables, outer b2bActive fallback pushes IMMEDIATELY (0ms during Suspense/ErrorBoundary)
  stack = removeAiPageRegistration(stack, productsToken);
  stack = upsertAiPageRegistration(stack, {
    token: b2bFallbackToken,
    module: "shop",
    view: "products",
    details: buildB2bAiPageDetails({
      startDate: "2026-12-01",
      endDate: "2026-12-25",
      periodKind: "custom",
      leftTab: "bu",
    }),
  });
  const suspenseCtx = resolveShellContext(stack, "shop", "products", { startDate: "2026-12-01", endDate: "2026-12-28" });
  assert.equal(suspenseCtx.view, "outlets");
  assert.equal(suspenseCtx.filters?.dataset, "jd_b2b");
  assert.deepEqual(suspenseCtx.period, { startDate: "2026-12-01", endDate: "2026-12-25" });
  assert.match(buildAiPageContextPrompt(suspenseCtx), /“网店分析 \/ 企业购（jd_b2b）”/);

  // 3. Lazy B2bAnalysisView finishes mounting -> pushes inner registration onto stack top with user's selected shop, tab & query
  stack = upsertAiPageRegistration(stack, {
    token: b2bInnerToken,
    module: "shop",
    view: "products",
    details: buildB2bAiPageDetails({
      startDate: "2026-12-01",
      endDate: "2026-12-25",
      periodKind: "custom",
      selectedShopKey: "京东\u001f切肉机旗舰店",
      shops: [{ shopKey: "京东\u001f切肉机旗舰店", shopName: "切肉机旗舰店" }],
      leftTab: "province",
      searchQuery: "切片机",
    }),
  });
  const innerCtx = resolveShellContext(stack, "shop", "products");
  assert.equal(innerCtx.view, "outlets");
  assert.equal(innerCtx.filters?.dataset, "jd_b2b");
  assert.deepEqual(innerCtx.filters?.shops, ["切肉机旗舰店"]);
  assert.equal(innerCtx.filters?.query, "切片机");
  assert.deepEqual(innerCtx.filters?.scope, ["京东企业购：按收货省份视角（店铺成交子集）"]);

  // 4. Outer fallback period updates in place while inner is mounted -> MUST NOT steal stack top
  stack = upsertAiPageRegistration(stack, {
    token: b2bFallbackToken,
    module: "shop",
    view: "products",
    details: buildB2bAiPageDetails({
      startDate: "2026-12-05",
      endDate: "2026-12-25",
      periodKind: "custom",
      leftTab: "bu",
    }),
  });
  assert.equal(resolveShellContext(stack, "shop", "products").filters?.query, "切片机");

  // 5. Exit B2B (b2bActive = false) -> both B2B layers pop and original products tab re-registers cleanly
  stack = removeAiPageRegistration(stack, b2bInnerToken);
  stack = removeAiPageRegistration(stack, b2bFallbackToken);
  assert.equal(resolveActiveAiPageRegistration(stack, "shop", "products"), null);
  stack = upsertAiPageRegistration(stack, {
    token: {},
    module: "shop",
    view: "products",
    details: {
      period: { startDate: "2026-12-01", endDate: "2026-12-28" },
      filters: { dataset: "netshop_product_insights", platforms: ["京东"] },
    },
  });
  const restoredCtx = resolveShellContext(stack, "shop", "products");
  assert.equal(restoredCtx.view, "products");
  assert.equal(restoredCtx.filters?.dataset, "netshop_product_insights");
  assert.doesNotMatch(buildAiPageContextPrompt(restoredCtx), /企业购/);
});

test("bottom-up React useEffect order (child before parent) still resolves highest priority across all 3 parent-child pairs", () => {
  // Pair 1: B2bAnalysisView (priority=1) mounts BEFORE ShopViewContent B2B fallback (priority=0)
  const b2bInnerToken = {};
  const b2bFallbackToken = {};
  let b2bStack: AiPageRegistration[] = [];
  b2bStack = upsertAiPageRegistration(b2bStack, {
    token: b2bInnerToken,
    module: "shop",
    view: "products",
    priority: 1,
    details: buildB2bAiPageDetails({
      startDate: "2026-12-01",
      endDate: "2026-12-25",
      selectedShopKey: "京东\u001f切肉机旗舰店",
      shops: [{ shopKey: "京东\u001f切肉机旗舰店", shopName: "切肉机旗舰店" }],
      leftTab: "province",
      searchQuery: "切片机",
    }),
  });
  b2bStack = upsertAiPageRegistration(b2bStack, {
    token: b2bFallbackToken,
    module: "shop",
    view: "products",
    priority: 0,
    details: buildB2bAiPageDetails({
      startDate: "2026-12-01",
      endDate: "2026-12-25",
      leftTab: "bu",
    }),
  });
  const activeB2b = resolveShellContext(b2bStack, "shop", "products");
  assert.equal(activeB2b.view, "outlets");
  assert.deepEqual(activeB2b.filters?.shops, ["切肉机旗舰店"]);
  assert.equal(activeB2b.filters?.query, "切片机");
  assert.deepEqual(activeB2b.filters?.scope, ["京东企业购：按收货省份视角（店铺成交子集）"]);
  // Unmounting inner drops cleanly to priority=0 fallback; unmounting both clears slot
  b2bStack = removeAiPageRegistration(b2bStack, b2bInnerToken);
  const fallbackB2b = resolveShellContext(b2bStack, "shop", "products");
  assert.equal(fallbackB2b.view, "outlets");
  assert.equal(fallbackB2b.filters?.dataset, "jd_b2b");
  assert.equal(fallbackB2b.filters?.shops, undefined);
  b2bStack = removeAiPageRegistration(b2bStack, b2bFallbackToken);
  assert.equal(resolveActiveAiPageRegistration(b2bStack, "shop", "products"), null);

  // Pair 2: FinanceAnnualProgressView (priority=1) mounts BEFORE SalesView (priority=0 on targets)
  const annualToken = {};
  const salesToken = {};
  let salesStack: AiPageRegistration[] = [];
  salesStack = upsertAiPageRegistration(salesStack, {
    token: annualToken,
    module: "sales",
    view: "targets",
    priority: 1,
    details: buildFinanceAnnualProgressAiPageDetails({
      year: "2026",
      cutoffMonth: "2026-11",
      page: 1,
      items: [{ platform: "京东", shopName: "切肉机旗舰店" }],
    }),
  });
  salesStack = upsertAiPageRegistration(salesStack, {
    token: salesToken,
    module: "sales",
    view: "targets",
    priority: 0,
    details: { period: null, filters: {} },
  });
  const activeSales = resolveShellContext(salesStack, "sales", "targets");
  assert.equal(activeSales.filters?.dataset, "finance_annual_targets");
  assert.deepEqual(activeSales.filters?.months, ["2026", "财报截至2026-11"]);
  // Dynamic priority downgrade in place keeps token and yields to child
  const unchangedSamePriority = upsertAiPageRegistration(salesStack, {
    token: salesToken,
    module: "sales",
    view: "targets",
    priority: 0,
    details: { period: null, filters: {} },
  });
  assert.equal(unchangedSamePriority, salesStack);
  const bumpedSalesStack = upsertAiPageRegistration(salesStack, {
    token: salesToken,
    module: "sales",
    view: "targets",
    priority: 1,
    details: { period: null, filters: {} },
  });
  assert.notEqual(bumpedSalesStack, salesStack);
  assert.equal(bumpedSalesStack.length, 2);

  // Pair 3: WeeklyPromotionAdvice (priority=2) mounts BEFORE ShopViewContent (priority=1)
  const adviceToken = {};
  const promoParentToken = {};
  let promoStack: AiPageRegistration[] = [];
  promoStack = upsertAiPageRegistration(promoStack, {
    token: adviceToken,
    module: "shop",
    view: "promotion",
    priority: 2,
    details: buildWeeklyAdviceAiPageDetails({
      platform: "京东",
      names: ["切肉机旗舰店"],
      span: { start: "2026-11-29", end: "2026-12-28" },
      stockDate: "2026-12-27",
    }),
  });
  promoStack = upsertAiPageRegistration(promoStack, {
    token: promoParentToken,
    module: "shop",
    view: "promotion",
    priority: 1,
    details: {
      period: { startDate: "2026-12-01", endDate: "2026-12-28" },
      filters: { dataset: "netshop_promotion_insights", platforms: ["京东"] },
    },
  });
  assert.equal(resolveShellContext(promoStack, "shop", "promotion").filters?.dataset, "workflow_jzt_weekly_advice");
  promoStack = removeAiPageRegistration(promoStack, adviceToken);
  assert.equal(resolveShellContext(promoStack, "shop", "promotion").filters?.dataset, "netshop_promotion_insights");
});

test("view detail builders reuse normalizePeriod to reject invalid calendar dates without throwing", () => {
  const b2bBadDate = buildB2bAiPageDetails({ startDate: "2026-02-30", endDate: "2026-03-01", leftTab: "bu" });
  assert.equal(b2bBadDate.period, null);
  assert.equal(b2bBadDate.blockedReason, undefined);
  assert.ok(createAiPageContext({ module: "shop", view: "outlets", filters: b2bBadDate.filters }));

  const biBadWindow = buildBiCockpitAiPageDetails({
    window: { startDate: "2026-02-30", endDate: "2026-03-01" },
    fallbackPeriod: { startDate: "2026-12-01", endDate: "2026-12-28" },
    periodKind: "month",
    dimension: "shop",
    gdFilter: "all",
  });
  assert.deepEqual(biBadWindow.period, { startDate: "2026-12-01", endDate: "2026-12-28" });

  const biBothBad = buildBiCockpitAiPageDetails({
    window: { startDate: "bad", endDate: "2026-12-28" },
    fallbackPeriod: { startDate: "2026-13-01", endDate: "2026-13-02" },
    periodKind: "custom",
    dimension: "shop",
    gdFilter: "all",
  });
  assert.equal(biBothBad.period, null);
  assert.ok(createAiPageContext({ module: "dashboard", view: "overview", filters: biBothBad.filters }));

  const csBadDate = buildCsManagerAiPageDetails({
    startDate: "2026-02-29",
    endDate: "2026-03-01",
    orderType: "promoted",
    waiterSort: "promotedAmountCents",
  });
  assert.equal(csBadDate.period, null);
  assert.ok(createAiPageContext({ module: "customer_service", view: "manager", filters: csBadDate.filters }));

  const weeklyBadSpan = buildWeeklyAdviceAiPageDetails({
    platform: "京东",
    names: ["切肉机旗舰店"],
    span: { start: "2026-02-30", end: "2026-03-01" },
  });
  assert.equal("period" in weeklyBadSpan, false);
});

test("buildAiPageContextPrompt includes filter summaries across views and keeps filterless format unchanged", () => {
  const plainCtx = createAiPageContext({ module: "inventory", view: "age", startDate: "2026-12-01", endDate: "2026-12-28" });
  assert.equal(
    buildAiPageContextPrompt(plainCtx),
    "请结合当前页面“库存管理 / age”分析。统计周期：2026-12-01 至 2026-12-28。请先核对数据新鲜度，再按我的问题调用有界只读工具。",
  );

  // B2B
  const b2bDetails = buildB2bAiPageDetails({
    startDate: "2026-12-01",
    endDate: "2026-12-28",
    selectedShopKey: "京东\u001f特瑞斯官方旗舰店",
    shops: [{ shopKey: "京东\u001f特瑞斯官方旗舰店", shopName: "特瑞斯官方旗舰店" }],
    leftTab: "bu",
  });
  const b2bPrompt = buildAiPageContextPrompt(createAiPageContext({
    module: "shop",
    view: "outlets",
    startDate: b2bDetails.period?.startDate,
    endDate: b2bDetails.period?.endDate,
    filters: b2bDetails.filters,
  }));
  assert.match(b2bPrompt, /“网店分析 \/ 企业购（jd_b2b）”/);
  assert.match(b2bPrompt, /当前筛选：.*特瑞斯官方旗舰店.*行业事业部/);

  // BI Cockpit
  const biDetails = buildBiCockpitAiPageDetails({
    window: { startDate: "2026-12-01", endDate: "2026-12-28" },
    fallbackPeriod: { startDate: "2026-12-01", endDate: "2026-12-28" },
    periodKind: "month",
    dimension: "shop",
    gdFilter: "urgent",
    gdFilterLabel: "紧急补货",
  });
  const biPrompt = buildAiPageContextPrompt(createAiPageContext({
    module: "dashboard",
    view: "overview",
    startDate: biDetails.period?.startDate,
    endDate: biDetails.period?.endDate,
    filters: biDetails.filters,
  }));
  assert.match(biPrompt, /当前筛选：.*库存状态：紧急补货/);

  // JD CS Manager (no query leakage)
  const csDetails = buildCsManagerAiPageDetails({
    startDate: "2026-12-21",
    endDate: "2026-12-27",
    effectiveShop: "特瑞斯官方旗舰店",
    orderType: "promoted",
    waiterSort: "promotedAmountCents",
  });
  const csPrompt = buildAiPageContextPrompt(createAiPageContext({
    module: "customer_service",
    view: "manager",
    startDate: csDetails.period?.startDate,
    endDate: csDetails.period?.endDate,
    filters: csDetails.filters,
  }));
  assert.match(csPrompt, /当前筛选：.*来源：促成订单明细.*观察指标：promotedAmountCents/);
  assert.doesNotMatch(csPrompt, /搜索条件：/);

  // Shop Followup
  const fuDetails = buildShopFollowupAiPageDetails({
    view: "open",
    matchedShopName: "切肉机旗舰店",
    expanded: "ISS-20261228-001",
    checkDate: "2026-12-28",
  });
  const fuPrompt = buildAiPageContextPrompt(createAiPageContext({
    module: "n8n_workflows",
    view: "issues",
    filters: fuDetails.filters,
  }));
  assert.match(fuPrompt, /当前筛选：.*状态：未结案跟进中.*已选记录：ISS-20261228-001/);

  // Annual Targets
  const annualDetails = buildFinanceAnnualProgressAiPageDetails({
    year: "2026",
    cutoffMonth: "2026-11",
    page: 1,
  });
  const annualPrompt = buildAiPageContextPrompt(createAiPageContext({
    module: "sales",
    view: "targets",
    filters: annualDetails.filters,
  }));
  assert.match(annualPrompt, /当前筛选：.*月份：2026、财报截至2026-11/);
});

test("resolveAgentContextHandoffDraft preserves page context on cold/warm handoff while respecting handwritten user drafts", () => {
  const baseAsk = "请结合当前页面的数据分析重点变化、异常及可能原因，并说明数据来源和统计范围。";
  const b2bDetails = buildB2bAiPageDetails({
    startDate: "2026-12-01",
    endDate: "2026-12-28",
    selectedShopKey: "京东\u001f特瑞斯官方旗舰店",
    shops: [{ shopKey: "京东\u001f特瑞斯官方旗舰店", shopName: "特瑞斯官方旗舰店" }],
    leftTab: "bu",
  });
  const b2bCtx = createAiPageContext({
    module: "shop",
    view: "outlets",
    startDate: "2026-12-01",
    endDate: "2026-12-28",
    filters: b2bDetails.filters,
  });

  // 1a. Cold mount initializer (starting from "")
  const coldInit = resolveAgentContextHandoffDraft("", baseAsk, b2bCtx);
  assert.ok(coldInit.startsWith(`${baseAsk}\n`));
  assert.match(coldInit, /“网店分析 \/ 企业购（jd_b2b）”/);
  assert.match(coldInit, /2026-12-01 至 2026-12-28/);
  assert.match(coldInit, /当前筛选：.*特瑞斯官方旗舰店.*行业事业部/);

  // 1b. Late context upgrade when draft currently equals raw initialContextPrompt
  const upgraded = resolveAgentContextHandoffDraft(baseAsk, baseAsk, b2bCtx);
  assert.equal(upgraded, coldInit);

  // 2. Warm switch with empty composer
  assert.equal(resolveAgentContextHandoffDraft("   ", baseAsk, b2bCtx), coldInit);

  // 3. Handwritten draft must never be overwritten
  const handwritten = "我手写的半截分析指令";
  assert.equal(resolveAgentContextHandoffDraft(handwritten, baseAsk, b2bCtx), handwritten);

  // 4. Verify AiPiAgentView wiring uses resolveAgentContextHandoffDraft in both initializer and effect
  const agentSrc = readFileSync("app/ai-pi-agent-view.tsx", "utf8");
  assert.match(agentSrc, /useState\(\(\) => resolveAgentContextHandoffDraft\("",\s*initialContextPrompt,\s*initialPageContext\)\)/);
  assert.match(agentSrc, /setDraft\(current => resolveAgentContextHandoffDraft\(current,\s*initialContextPrompt,\s*initialPageContext\)\)/);
});
