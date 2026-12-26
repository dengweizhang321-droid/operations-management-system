import type { AppPrincipal } from "@/lib/auth/authorization";
import { routeDjangoSalesReadRequest } from "@/lib/django/sales-gateway";
import { PublicApiError } from "@/lib/http/api-error";
import {
  salesCategorySortKeys,
  type SalesCategorySortKey,
} from "@/lib/sales/read-contract";

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function text(value: unknown, maximum: number): string {
  return typeof value === "string" ? value.trim().slice(0, maximum) : "";
}

function list(value: unknown, maximumItems: number): string[] {
  if (!Array.isArray(value)) return [];
  return [...new Set(value.map((item) => text(item, 120)).filter(Boolean))].slice(0, maximumItems);
}

function integer(value: unknown, fallback: number, maximum: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? Math.min(maximum, Math.trunc(parsed)) : fallback;
}

function naturalDate(value: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const parsed = new Date(Date.UTC(year, month - 1, day));
  return year >= 1900 && year <= 2199
    && parsed.getUTCFullYear() === year
    && parsed.getUTCMonth() === month - 1
    && parsed.getUTCDate() === day;
}

type CategoryRoute = typeof routeDjangoSalesReadRequest;

async function readCategoryAnalysis(
  rawArgs: unknown,
  principal: AppPrincipal,
  route: CategoryRoute | undefined,
  page: number,
  signal?: AbortSignal,
) {
  const args = record(rawArgs);
  const startDate = text(args.startDate, 10);
  const endDate = text(args.endDate, 10);
  const sortCandidate = text(args.sortBy, 40);
  const sortBy = salesCategorySortKeys.includes(sortCandidate as SalesCategorySortKey)
    ? sortCandidate as SalesCategorySortKey
    : "netSalesCents";
  if (!naturalDate(startDate) || !naturalDate(endDate) || startDate > endDate) {
    throw new PublicApiError(400, "invalid_request", "startDate 和 endDate 必须使用 YYYY-MM-DD。");
  }
  const levelRaw = args.level === undefined ? "1" : String(args.level);
  const level = levelRaw === "2" || levelRaw === "3" ? levelRaw : "1";
  const granularityRaw = text(args.granularity, 16);
  const granularity = granularityRaw === "day" || granularityRaw === "week" || granularityRaw === "month"
    ? granularityRaw
    : "month";
  const query = new URLSearchParams({
    startDate,
    endDate,
    level,
    granularity,
    sortBy,
    direction: args.direction === "asc" ? "asc" : "desc",
    page: String(page),
    pageSize: String(integer(args.limit, 20, 50)),
  });
  for (const value of list(args.categories, 20)) query.append("category", value);
  for (const value of list(args.brands, 20)) query.append("brand", value);
  for (const value of list(args.channels, 20)) query.append("channel", value);
  for (const value of list(args.platforms, 20)) query.append("platform", value);
  for (const value of list(args.productQueries, 20)) query.append("productQuery", value);
  const response = await (route ?? routeDjangoSalesReadRequest)({
    request: new Request(`http://sales.internal/api/sales/category-analysis?${query.toString()}`, signal ? { signal } : undefined),
    principal,
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new PublicApiError(503, "service_unavailable", "Django 销售读取服务暂时不可用，请稍后重试。");
  }
  return await response.json().catch(() => null) as Record<string, unknown> | null;
}

export async function getSalesCategoryAnalysisForAi(
  rawArgs: unknown,
  principal: AppPrincipal,
  options: { route?: CategoryRoute; signal?: AbortSignal } = {},
) {
  const args = record(rawArgs);
  const page = integer(args.page, 1, 1000);
  const result = await readCategoryAnalysis(rawArgs, principal, options.route, page, options.signal);
  const details = record(result?.details);
  const pagination = record(details.pagination);
  const trend = record(result?.trend);
  const filterOptions = record(result?.filterOptions);
  const categoryTotal = record(filterOptions.totals).categories;
  if (!result || !Array.isArray(result.ranking) || !Array.isArray(trend.items)
    || !Number.isSafeInteger(trend.returned) || Number(trend.returned) !== trend.items.length
    || typeof trend.truncated !== "boolean"
    || !Array.isArray(filterOptions.categories) || filterOptions.categories.length > 200
    || !filterOptions.categories.every(value => typeof value === "string" && value.length <= 120)
    || !Number.isSafeInteger(categoryTotal) || Number(categoryTotal) < filterOptions.categories.length
    || !Array.isArray(details.items) || !Number.isFinite(Number(pagination.total))) {
    throw new PublicApiError(503, "service_unavailable", "Django 销售读取响应无效，请稍后重试。");
  }
  return {
    range: result.range,
    effectiveRange: result.effectiveRange,
    periodAdjustedToDataCutoff: result.periodAdjustedToDataCutoff,
    comparisonPeriods: result.comparisonPeriods,
    dataCutoffDate: result.dataCutoffDate,
    categoryHierarchy: result.categoryHierarchy,
    filtersApplied: result.filtersApplied,
    categoryOptions: {
      items: filterOptions.categories,
      total: categoryTotal,
      truncated: Number(categoryTotal) > filterOptions.categories.length,
    },
    summary: result.summary,
    uncategorized: result.uncategorized,
    ranking: result.ranking,
    trend: result.trend,
    items: details.items,
    page,
    totalMatched: pagination.total,
    returned: pagination.returned,
    truncated: pagination.truncated,
  };
}

export async function getSalesShopDetailForAi(
  rawArgs: unknown,
  principal: AppPrincipal,
  options: { route?: CategoryRoute; signal?: AbortSignal } = {},
) {
  const args = record(rawArgs);
  const startDate = text(args.startDate, 10);
  const endDate = text(args.endDate, 10);
  const targetPlatform = text(args.targetPlatform, 200);
  const targetShop = text(args.targetShop, 200);
  if (!naturalDate(startDate) || !naturalDate(endDate) || startDate > endDate) {
    throw new PublicApiError(400, "invalid_request", "startDate 和 endDate 必须使用 YYYY-MM-DD。");
  }
  if (!targetPlatform || !targetShop || targetPlatform.includes("\u001f") || targetShop.includes("\u001f")) {
    throw new PublicApiError(400, "invalid_request", "targetPlatform 和 targetShop 不能为空。");
  }
  const query = new URLSearchParams({
    startDate,
    endDate,
    targetPlatform,
    targetShop,
    identityMode: args.identityMode === "summary" ? "summary" : "category",
  });
  const rangeName = text(args.range, 32);
  if (rangeName && ["today", "yesterday", "last7", "last15", "last30", "month", "quarter", "custom"].includes(rangeName)) {
    query.set("range", rangeName);
  }
  const prevStart = text(args.previousStartDate, 10);
  const prevEnd = text(args.previousEndDate, 10);
  if (prevStart || prevEnd) {
    if (!naturalDate(prevStart) || !naturalDate(prevEnd) || prevStart > prevEnd) {
      throw new PublicApiError(400, "invalid_request", "previousStartDate 和 previousEndDate 必须同时提供有效 YYYY-MM-DD。");
    }
    query.set("previousStartDate", prevStart);
    query.set("previousEndDate", prevEnd);
  }
  for (const value of list(args.channels, 20)) query.append("channel", value);
  for (const value of list(args.categories, 20)) query.append("scopeCategory", value);
  for (const value of list(args.productQueries, 20)) query.append("productQuery", value);
  const response = await (options.route ?? routeDjangoSalesReadRequest)({
    request: new Request(`http://sales.internal/api/sales/shop-detail?${query.toString()}`, options.signal ? { signal: options.signal } : undefined),
    principal,
  });
  if (!response.ok) {
    const errStatus = response.status === 400 || response.status === 403 || response.status === 404 ? response.status : null;
    const errPayload = errStatus !== null
      ? await response.json().catch(() => null) as { error?: unknown; code?: unknown } | null
      : null;
    if (!errPayload) await response.body?.cancel();
    if (errStatus !== null && errPayload && typeof errPayload.error === "string" && errPayload.error.trim()) {
      const code = errStatus === 403 ? "access_denied" : errStatus === 404 ? "not_found" : "invalid_request";
      throw new PublicApiError(
        errStatus,
        code,
        errPayload.error.trim().slice(0, 240),
      );
    }
    throw new PublicApiError(503, "service_unavailable", "Django 销售店铺详情服务暂时不可用，请稍后重试。");
  }
  const result = await response.json().catch(() => null) as Record<string, unknown> | null;
  if (!result || !result.current || typeof result.current !== "object" || Array.isArray(result.current)) {
    throw new PublicApiError(503, "service_unavailable", "Django 销售店铺详情响应无效，请稍后重试。");
  }
  const limit = integer(args.limit, 20, 50);
  const allCategories = Array.isArray(result.categories) ? result.categories : [];
  const allDaily = Array.isArray(result.daily) ? result.daily : [];
  const allPreviousDaily = Array.isArray(result.previousDaily) ? result.previousDaily : [];
  return {
    currency: "CNY",
    monetaryUnit: "cents",
    range: result.range,
    comparisonPeriods: result.comparisonPeriods,
    platform: result.platform,
    shop: result.shop,
    current: result.current,
    previous: result.previous,
    yearAgo: result.yearAgo,
    mom: result.mom,
    yoy: result.yoy,
    shareRate: result.shareRate,
    scopeNetSalesCents: result.scopeNetSalesCents,
    daily: allDaily.slice(-62),
    previousDaily: allPreviousDaily.slice(-62),
    dailyTruncated: allDaily.length > 62 || allPreviousDaily.length > 62,
    categories: allCategories.slice(0, limit),
    categoriesTotal: Number(record(result.pagination).total) || allCategories.length,
    categoriesReturned: Math.min(allCategories.length, limit),
    categoriesTruncated: allCategories.length > limit || Boolean(record(result.pagination).truncated),
  };
}

// Signed Django pandas export only. Returns just the requested page and its
// pagination proof; the model-facing tool above is unchanged.
export async function getSalesCategoryPageForExport(
  rawArgs: unknown,
  principal: AppPrincipal,
  options: { route?: CategoryRoute; signal?: AbortSignal } = {},
) {
  const page = record(rawArgs).page;
  if (!Number.isSafeInteger(page) || Number(page) < 1 || Number(page) > 20) {
    throw new PublicApiError(400, "invalid_request", "销售品类导出页码必须为 1 至 20。");
  }
  const result = await readCategoryAnalysis(rawArgs, principal, options.route, Number(page), options.signal);
  const details = record(result?.details);
  const pagination = record(details.pagination);
  if (!result || !Array.isArray(details.items) || !Number.isSafeInteger(pagination.page)
    || !Number.isSafeInteger(pagination.pageSize) || !Number.isSafeInteger(pagination.total)
    || !Number.isSafeInteger(pagination.returned) || typeof pagination.truncated !== "boolean") {
    throw new PublicApiError(503, "service_unavailable", "Django 销售读取响应无效，请稍后重试。");
  }
  return {
    range: result.range,
    effectiveRange: result.effectiveRange,
    periodAdjustedToDataCutoff: result.periodAdjustedToDataCutoff,
    dataCutoffDate: result.dataCutoffDate,
    filtersApplied: result.filtersApplied,
    // Row-level trend is a nested object; the export is scalar-only (trend.items covers trends).
    items: details.items.map(row => { const { trend: _trend, ...scalars } = record(row); void _trend; return scalars; }),
    pagination: {
      page: pagination.page, pageSize: pagination.pageSize, total: pagination.total,
      returned: pagination.returned, truncated: pagination.truncated,
    },
  };
}
