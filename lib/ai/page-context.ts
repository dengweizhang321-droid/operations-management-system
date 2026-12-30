export const AI_PAGE_CONTEXT_VERSION = 1 as const;

export const AI_PAGE_CONTEXT_CATALOG = {
  n8n_workflows: {
    label: "自动化中心",
    views: ["all", "tmall", "jd", "douyin", "pdd", "erp", "issues"],
    suggestedTools: ["get_automation_run_status", "search_system_data"],
  },
  dashboard: {
    label: "BI 看板",
    views: ["overview"],
    suggestedTools: ["get_bi_cockpit", "get_data_freshness", "get_sales_summary", "get_inventory_health", "get_netshop_performance"],
  },
  shop: {
    label: "网店分析",
    views: ["analysis", "outlets", "platforms", "products", "promotion"],
    suggestedTools: ["get_data_freshness", "get_netshop_product_insights", "get_netshop_product_detail", "get_netshop_promotion_insights", "get_netshop_erp_comparison", "get_netshop_performance", "get_netshop_page_data", "get_jd_sku_keyword_ranks", "search_system_data"],
  },
  market: {
    label: "市场分析",
    views: ["ranking", "overview", "compare", "settings"],
    suggestedTools: ["get_data_freshness", "get_market_filter_options", "get_market_overview", "get_market_top_ranking_items", "get_market_sku_trend", "get_market_brand_analysis", "get_market_price_band_analysis", "get_market_workspace_data", "get_jd_hot_keywords"],
  },
  customer_service: {
    label: "客服分析",
    views: ["conversations", "manager"],
    suggestedTools: ["get_data_freshness", "get_customer_service_conversations", "get_jd_cs_manager", "search_system_knowledge"],
  },
  sales: {
    label: "销售分析",
    views: ["overview", "channel", "category", "finance", "targets"],
    suggestedTools: ["get_data_freshness", "get_sales_summary", "get_sales_category_analysis", "get_sales_shop_detail", "get_finance_page_data", "search_system_data"],
  },
  inventory: {
    label: "库存管理",
    views: ["overview", "age", "plan", "stale", "inbound", "tmall_warehouse", "guangdong"],
    suggestedTools: ["get_data_freshness", "get_inventory_health", "get_inventory_page_data", "list_replenishment_plans", "search_system_data"],
  },
  product: {
    label: "商品经营",
    views: ["overview", "calculator"],
    suggestedTools: ["get_data_freshness", "get_product_performance", "lookup_erp_product_master", "search_system_data"],
  },
  workflow: {
    label: "运营事务",
    views: ["plan", "inspection", "reviews", "launch", "launch-followup", "variables"],
    suggestedTools: ["get_workflow_page_data", "search_system_data"],
  },
  import: {
    label: "数据导入",
    views: ["files", "history"],
    suggestedTools: ["get_data_freshness", "get_import_status", "search_system_data"],
  },
  settings: {
    label: "系统设置",
    views: ["parameters", "master", "warehouses", "subdivisions", "dingtalk", "backups", "permissions"],
    suggestedTools: ["get_operating_settings_summary", "search_system_knowledge", "search_system_data"],
  },
  ai: {
    label: "AI 助理",
    views: ["assistant", "agents", "memory", "space", "management", "scheduled", "configuration", "reports", "skills", "pipelines"],
    suggestedTools: ["list_my_agent_jobs", "list_my_agent_workflows", "search_personal_memory", "describe_analysis_datasets", "run_analysis_plan", "search_system_knowledge"],
  },
} as const;

export type AiPageModule = keyof typeof AI_PAGE_CONTEXT_CATALOG;

export const AI_PAGE_FILTER_KEYS = [
  "platforms", "shops", "channels", "categories", "warehouses", "brands", "skus", "spus",
  "productCodes", "productKind", "months", "scope", "rankingDimension", "query", "status", "dataset",
  "operationMode", "subcategories", "dueFrom", "dueTo", "owner", "selectedIds",
  "outletKeys", "priceBands", "suppliers", "warehouseTypes", "healthStatuses", "ageBuckets",
  "agents", "robotScopes", "problemTypes", "conversionStatuses", "priorities", "sources",
  "stageKey", "stageStatus", "proposedFrom", "weekStart", "marginFilterKeys",
  "itemSegments", "storageStatuses", "recognitionSources", "risk",
  "masterSection", "priceStatuses", "candidatePriceSources", "annotationStatuses", "pendingPriceSources",
  "comparisonMode", "metricSource", "baselineKind", "baselineStartDate", "baselineEndDate", "categoryMode",
  "coverageFilter", "categoryPlatform", "categorySource", "categoryEvidence", "metricKey", "trendGrain", "periodKind",
] as const;
export type AiPageFilters = Partial<Record<(typeof AI_PAGE_FILTER_KEYS)[number], string | string[]>>;

export function normalizeAiPageFilters(value: unknown): AiPageFilters | null {
  if (value === undefined) return {};
  if (!isRecord(value)) return null;
  const output: AiPageFilters = {};
  for (const [key, item] of Object.entries(value)) {
    if (!(AI_PAGE_FILTER_KEYS as readonly string[]).includes(key)) return null;
    if (item === undefined || item === "" || (Array.isArray(item) && item.length === 0)) continue;
    const values = Array.isArray(item) ? item : [item];
    if (values.length > 20 || values.some(v => typeof v !== "string" || !v.trim() || v.length > 160)) return null;
    output[key as keyof AiPageFilters] = Array.isArray(item) ? [...item] : item as string;
  }
  return new TextEncoder().encode(JSON.stringify(output)).byteLength <= 3000 ? output : null;
}

export type AiPageContext = {
  version: typeof AI_PAGE_CONTEXT_VERSION;
  module: AiPageModule;
  moduleLabel: string;
  view: string;
  period: { startDate: string; endDate: string } | null;
  importSource: string | null;
  suggestedTools: string[];
  filters?: AiPageFilters;
};

const isoDayPattern = /^\d{4}-\d{2}-\d{2}$/;
const safeKeyPattern = /^[a-z][a-z0-9_]{0,63}$/;

export function createAiPageContext(input: {
  module: string;
  view: string;
  startDate?: string | null;
  endDate?: string | null;
  importSource?: string | null;
  filters?: AiPageFilters;
}): AiPageContext {
  const context = normalizeAiPageContext({
    version: AI_PAGE_CONTEXT_VERSION,
    module: input.module,
    view: input.view,
    period: input.startDate && input.endDate
      ? { startDate: input.startDate, endDate: input.endDate }
      : null,
    importSource: input.importSource ?? null,
    filters: input.filters,
  });
  if (!context) throw new Error("AI 页面上下文无效");
  return context;
}

export function normalizeAiPageContext(value: unknown): AiPageContext | null {
  if (!isRecord(value)) return null;
  if (value.version !== undefined && value.version !== AI_PAGE_CONTEXT_VERSION) return null;
  if (typeof value.module !== "string" || !Object.hasOwn(AI_PAGE_CONTEXT_CATALOG, value.module)) return null;
  const pageModule = value.module as AiPageModule;
  const definition = AI_PAGE_CONTEXT_CATALOG[pageModule];
  if (typeof value.view !== "string" || !(definition.views as readonly string[]).includes(value.view)) return null;
  const filters = normalizeAiPageFilters(value.filters);
  if (!filters) return null;
  if (pageModule === "customer_service" && "query" in filters) return null;
  const period = normalizePeriod(value.period);
  if (value.period !== undefined && value.period !== null && period === null) return null;
  const importSource = value.importSource === undefined || value.importSource === null
    ? null
    : typeof value.importSource === "string" && safeKeyPattern.test(value.importSource)
      ? value.importSource
      : null;
  if (value.importSource !== undefined && value.importSource !== null && importSource === null) return null;
  return {
    version: AI_PAGE_CONTEXT_VERSION,
    module: pageModule,
    moduleLabel: definition.label,
    view: value.view,
    period,
    importSource,
    suggestedTools: [...definition.suggestedTools],
    ...(value.filters !== undefined ? { filters } : {}),
  };
}

export function buildAiPageContextPrompt(context: AiPageContext): string {
  const period = context.period
    ? `${context.period.startDate} 至 ${context.period.endDate}`
    : "当前页面不使用统一统计周期";
  const dataset = context.filters?.dataset;
  const isJdB2b = context.module === "shop" && (dataset === "jd_b2b" || (Array.isArray(dataset) && dataset.includes("jd_b2b")));
  const pageTitle = isJdB2b ? `${context.moduleLabel} / 企业购（jd_b2b）` : `${context.moduleLabel} / ${context.view}`;
  const filterSummary = aiPageFilterSummary(context.filters);
  const filterText = filterSummary.length > 0 ? `当前筛选：${filterSummary.join("；")}。` : "";
  return `请结合当前页面“${pageTitle}”分析。统计周期：${period}。${filterText}请先核对数据新鲜度，再按我的问题调用有界只读工具。`;
}

/**
 * 解析转入 Agent/Codex 时的草稿内容：
 * - 当前草稿为空，或仅等于尚未拼接页面上下文的原始 initialContextPrompt 时，返回完整 combined；
 * - 若用户已手写自定义草稿，则原样保留，绝不覆盖。
 */
export function resolveAgentContextHandoffDraft(
  currentDraft: string,
  initialContextPrompt: string,
  initialPageContext: AiPageContext | null | undefined,
): string {
  const trimmedPrompt = initialContextPrompt.trim();
  const ctxPrompt = initialPageContext && initialPageContext.module !== "ai"
    ? buildAiPageContextPrompt(initialPageContext)
    : "";
  const combined = [trimmedPrompt, ctxPrompt].filter(Boolean).join("\n");
  if (!combined) return currentDraft;
  const trimmedCurrent = currentDraft.trim();
  if (!trimmedCurrent || trimmedCurrent === trimmedPrompt) return combined;
  return currentDraft;
}

export type AiPageDetailsPayload = {
  period?: { startDate: string; endDate: string } | null;
  filters?: AiPageFilters;
  blockedReason?: string;
  viewOverride?: string;
};

const clipText = (value: string, max = 120) => value.trim().slice(0, max);
const clipList = (values: readonly string[], limit = 20, max = 120) =>
  values.map(v => clipText(v, max)).filter(Boolean).slice(0, limit);
const uniqueClipped = (values: readonly string[], limit = 20, max = 120) =>
  [...new Set(clipList(values, values.length, max))].slice(0, limit);

function fitArrayFilter(base: AiPageFilters, key: keyof AiPageFilters, items: readonly string[], maxBytes = 2800): string[] {
  const next: string[] = [];
  const encoder = new TextEncoder();
  for (const item of items.slice(0, 20)) {
    const candidate = [...next, item];
    if (encoder.encode(JSON.stringify({ ...base, [key]: candidate })).byteLength > maxBytes) break;
    next.push(item);
  }
  return next;
}

function parseJsonShopPair(raw?: string): { platform?: string; shopName?: string } {
  const trimmed = raw?.trim() ?? "";
  if (!trimmed) return {};
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed) as unknown;
      if (Array.isArray(parsed) && parsed.length >= 2 && typeof parsed[0] === "string" && typeof parsed[1] === "string") {
        const platform = clipText(parsed[0]);
        const shopName = clipText(parsed[1]);
        return { ...(platform ? { platform } : {}), ...(shopName ? { shopName } : {}) };
      }
    } catch {
      // Fall back to trimmed raw text if the option value is not a JSON pair.
    }
  }
  return { shopName: clipText(trimmed) };
}

function resolveBuilderPeriod(startDate?: string, endDate?: string): {
  period: AiPageContext["period"];
  blockedReason?: string;
} {
  const normalized = normalizePeriod(startDate && endDate ? { startDate, endDate } : null);
  if (normalized) return { period: normalized };
  if (startDate && endDate && startDate > endDate) {
    return { period: null, blockedReason: "开始日期不能晚于结束日期" };
  }
  return { period: null };
}

export function buildB2bAiPageDetails(input: {
  startDate: string;
  endDate: string;
  periodKind?: string;
  selectedShopKey?: string;
  shops?: ReadonlyArray<{ shopKey: string; shopName: string }>;
  leftTab: "bu" | "province";
  searchQuery?: string;
}): AiPageDetailsPayload {
  const { period, blockedReason } = resolveBuilderPeriod(input.startDate, input.endDate);
  const selectedKey = input.selectedShopKey?.trim() ?? "";
  const matchedShop = selectedKey
    ? input.shops?.find(s => s.shopKey === selectedKey)?.shopName
      ?? (selectedKey.includes("\u001f") ? selectedKey.slice(selectedKey.indexOf("\u001f") + 1) : "")
    : "";
  const periodKind = input.periodKind?.trim() ? clipText(input.periodKind) : "";
  const query = input.searchQuery?.trim() ? clipText(input.searchQuery) : "";
  const filters: AiPageFilters = {
    dataset: "jd_b2b",
    platforms: ["京东"],
    ...(periodKind ? { periodKind } : {}),
    ...(selectedKey ? { outletKeys: [clipText(selectedKey)] } : {}),
    ...(selectedKey && matchedShop.trim() ? { shops: [clipText(matchedShop)] } : {}),
    scope: [
      input.leftTab === "bu"
        ? "京东企业购：按行业事业部视角（店铺成交子集）"
        : "京东企业购：按收货省份视角（店铺成交子集）",
    ],
    ...(query ? { query } : {}),
  };
  return {
    viewOverride: "outlets",
    period,
    ...(blockedReason ? { blockedReason } : {}),
    filters,
  };
}

export function buildBiCockpitAiPageDetails(input: {
  window?: { startDate: string; endDate: string } | null;
  fallbackPeriod: { startDate: string; endDate: string };
  periodKind: string;
  platform?: string;
  shop?: string;
  mine?: boolean;
  flowPlatform?: string;
  flowShop?: string;
  dimension: "platform" | "shop";
  gdFilter: string;
  gdFilterLabel?: string;
}): AiPageDetailsPayload {
  const normalizedWindow = input.window ? normalizePeriod({ startDate: input.window.startDate, endDate: input.window.endDate }) : null;
  const fallback = normalizedWindow ? null : resolveBuilderPeriod(input.fallbackPeriod.startDate, input.fallbackPeriod.endDate);
  const period = normalizedWindow ?? fallback!.period;
  const blockedReason = fallback?.blockedReason;

  const shopPair = parseJsonShopPair(input.shop);
  const effectivePlatform = input.platform?.trim() ? clipText(input.platform) : "";
  const platforms = uniqueClipped([effectivePlatform, shopPair.platform ?? ""]);
  const shops = uniqueClipped([shopPair.shopName ?? ""]);
  const outletPlatform = shopPair.platform || effectivePlatform;
  const outletKeys = outletPlatform && shopPair.shopName ? [clipText(`${outletPlatform}\u001f${shopPair.shopName}`)] : [];

  const scopeParts: string[] = [input.dimension === "platform" ? "渠道视角：按平台" : "渠道视角：按店铺"];
  if (input.mine) scopeParts.push("仅看我负责");
  const flowPair = parseJsonShopPair(input.flowShop);
  const flowPlat = input.flowPlatform?.trim() ? clipText(input.flowPlatform) : flowPair.platform ?? "";
  if (flowPlat || flowPair.shopName) {
    scopeParts.push(clipText(`流量筛选：${[flowPlat, flowPair.shopName].filter(Boolean).join(" · ")}`));
  }

  const gdLabel = input.gdFilter !== "all" ? input.gdFilterLabel?.trim() ?? "" : "";
  const periodKind = input.periodKind.trim() ? clipText(input.periodKind) : "";
  const filters: AiPageFilters = {
    dataset: "bi_cockpit",
    ...(periodKind ? { periodKind } : {}),
    ...(platforms.length ? { platforms } : {}),
    ...(shops.length ? { shops } : {}),
    ...(outletKeys.length ? { outletKeys } : {}),
    ...(gdLabel ? { healthStatuses: [clipText(gdLabel)] } : {}),
    scope: uniqueClipped(scopeParts),
  };

  return {
    period,
    ...(blockedReason ? { blockedReason } : {}),
    filters,
  };
}

export function buildCsManagerAiPageDetails(input: {
  startDate: string;
  endDate: string;
  effectiveShop?: string;
  orderType: "promoted" | "recommended";
  waiterSort: "promotedAmountCents" | "receptionCount" | "satisfiedRate";
}): AiPageDetailsPayload {
  const { period, blockedReason } = resolveBuilderPeriod(input.startDate, input.endDate);
  const shop = input.effectiveShop?.trim() ? clipText(input.effectiveShop) : "";
  // 隐私红线：customer_service 模块严禁携带 filters.query（不得写入订单搜索词或顾客输入）。
  const filters: AiPageFilters = {
    dataset: "jd_cs_manager",
    platforms: ["京东"],
    ...(shop ? { shops: [shop] } : {}),
    sources: [input.orderType === "promoted" ? "促成订单明细" : "推荐订单明细"],
    metricKey: input.waiterSort,
  };
  return {
    period,
    ...(blockedReason ? { blockedReason } : {}),
    filters,
  };
}

export function buildShopFollowupAiPageDetails(input: {
  view: "open" | "closed";
  matchedShopName?: string;
  expanded?: string;
  checkDate?: string;
}): AiPageDetailsPayload {
  const shop = input.matchedShopName?.trim() ? clipText(input.matchedShopName) : "";
  const expandedId = input.expanded?.trim() ? clipText(input.expanded) : "";
  const checkDate = input.checkDate?.trim() ? clipText(`最近检查日 ${input.checkDate.trim()}`) : "";
  const filters: AiPageFilters = {
    dataset: "workflow_shop_followup",
    status: input.view === "open" ? "未结案跟进中" : "近14天已结案",
    ...(shop ? { shops: [shop] } : {}),
    ...(expandedId ? { selectedIds: [expandedId] } : {}),
    ...(checkDate ? { scope: [checkDate] } : {}),
  };
  return { period: null, filters };
}

export function buildWeeklyAdviceAiPageDetails(input: {
  platform: string;
  names: readonly string[];
  span?: { start: string; end: string } | null;
  stockDate?: string | null;
}): AiPageDetailsPayload {
  const normalizedSpan = input.span ? normalizePeriod({ startDate: input.span.start, endDate: input.span.end }) : null;
  const platform = input.platform.trim() ? clipText(input.platform) : "";
  const stockNote = input.stockDate?.trim()
    ? `每周推广建议（京准通30天SPU+财报保本线+广东仓库存截至${input.stockDate.trim()}）`
    : "每周推广建议（京准通30天SPU+财报保本线+广东仓库存）";
  const baseFilters: AiPageFilters = {
    dataset: "workflow_jzt_weekly_advice",
    ...(platform ? { platforms: [platform] } : {}),
    scope: [clipText(stockNote)],
  };
  const shops = fitArrayFilter(baseFilters, "shops", uniqueClipped(input.names, 20));
  const filters: AiPageFilters = {
    ...baseFilters,
    ...(shops.length ? { shops } : {}),
  };
  return {
    ...(normalizedSpan ? { period: normalizedSpan } : {}),
    filters,
  };
}

export function buildFinanceAnnualProgressAiPageDetails(input: {
  year: string;
  cutoffMonth?: string | null;
  items?: ReadonlyArray<{ platform: string; shopName: string }>;
  page: number;
}): AiPageDetailsPayload {
  const year = clipText(input.year);
  const cutoff = input.cutoffMonth?.trim() ? clipText(`财报截至${input.cutoffMonth.trim()}`) : "";
  const months = clipList([year, cutoff], 2);
  const baseFilters: AiPageFilters = {
    dataset: "finance_annual_targets",
    ...(months.length ? { months } : {}),
    scope: [clipText(`${year}年店铺年度目标进度（第${input.page}页）`)],
  };
  const rawShops = (input.items ?? []).map(row => `${row.platform}·${row.shopName}`);
  const shops = fitArrayFilter(baseFilters, "shops", clipList(rawShops, 20));
  const filters: AiPageFilters = {
    ...baseFilters,
    ...(shops.length ? { shops } : {}),
  };
  return { period: null, filters };
}

export function serializeAiPageContextForSystemPrompt(context: AiPageContext): string {
  return JSON.stringify({
    version: context.version,
    module: context.module,
    moduleLabel: context.moduleLabel,
    view: context.view,
    period: context.period,
    importSource: context.importSource,
    suggestedTools: context.suggestedTools,
    ...(context.filters ? { filters: context.filters } : {}),
  });
}

function normalizePeriod(value: unknown): AiPageContext["period"] {
  if (value === undefined || value === null) return null;
  if (!isRecord(value)
    || typeof value.startDate !== "string"
    || typeof value.endDate !== "string"
    || !isoDayPattern.test(value.startDate)
    || !isoDayPattern.test(value.endDate)
    || value.startDate > value.endDate
    || !isCalendarDay(value.startDate) || !isCalendarDay(value.endDate)) return null;
  return { startDate: value.startDate, endDate: value.endDate };
}

function isCalendarDay(value: string) {
  const date = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

const FILTER_LABELS: Record<keyof AiPageFilters, string> = {
  platforms: "平台", shops: "店铺", channels: "渠道", categories: "类目", warehouses: "仓库", brands: "品牌",
  skus: "SKU", spus: "SPU", productCodes: "货品代码", productKind: "商品类型", months: "月份", scope: "榜单范围", rankingDimension: "排行维度",
  query: "搜索条件", status: "状态", dataset: "数据类型", operationMode: "经营模式", subcategories: "细分类目",
  dueFrom: "到期起日", dueTo: "到期上界（不含）", owner: "负责人", selectedIds: "已选记录", outletKeys: "店铺",
  priceBands: "价格带", suppliers: "供应商", warehouseTypes: "仓库类型", healthStatuses: "库存状态", ageBuckets: "库龄段",
  agents: "客服", robotScopes: "机器人范围", problemTypes: "问题类型", conversionStatuses: "转化状态", priorities: "优先级",
  sources: "来源", stageKey: "阶段", stageStatus: "阶段状态", proposedFrom: "提案起日", weekStart: "周起始日",
  marginFilterKeys: "毛利区间", itemSegments: "商品分组", storageStatuses: "入库状态", recognitionSources: "识别来源", risk: "风险级别",
  masterSection: "主数据页面", priceStatuses: "价格状态", candidatePriceSources: "候选价来源", annotationStatuses: "标注状态", pendingPriceSources: "待审核价格来源",
  comparisonMode: "比较对象模式", metricSource: "指标来源", baselineKind: "基期规则", baselineStartDate: "基期起日", baselineEndDate: "基期截止日",
  categoryMode: "类目口径", coverageFilter: "覆盖筛选", categoryPlatform: "类目平台", categorySource: "类目来源", categoryEvidence: "类目标签证据",
  metricKey: "观察指标", trendGrain: "趋势日期桶", periodKind: "统计期间规则",
};

export function aiPageFilterSummary(filters?: AiPageFilters): string[] {
  return Object.entries(filters ?? {}).filter(([key]) => key !== "dataset").map(([key, value]) =>
    `${FILTER_LABELS[key as keyof AiPageFilters]}：${Array.isArray(value) ? value.join("、") : value}`);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}
