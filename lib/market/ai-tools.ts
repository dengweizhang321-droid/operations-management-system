import { RegistryToolError } from "@/lib/ai/tool-registry-contract";
import type { AppPrincipal } from "@/lib/auth/authorization";
import { PublicApiError } from "@/lib/http/api-error";
import {
  MARKET_CONSUMER_QUERY_PATH,
  MARKET_QUERIES_PATH,
  requestDjangoMarketService,
} from "@/lib/django/market-service";

function optionalString(value: unknown, maxLength: number) {
  if (value === undefined || value === null || value === "") return undefined;
  if (typeof value !== "string") throw new Error("string argument expected");
  const normalized = value.trim();
  if (!normalized) return undefined;
  if (Array.from(normalized).length > maxLength) throw new Error("string argument too long");
  return normalized;
}

function stringArg(value: unknown, name: string, maxLength: number) {
  const normalized = optionalString(value, maxLength);
  if (!normalized) throw new RegistryToolError("invalid_arguments", `${name} is required`);
  return normalized;
}

function integer(value: unknown, fallback: number, min: number, max: number) {
  if (value === undefined || value === null) return fallback;
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
    throw new RegistryToolError("invalid_arguments", `integer argument must be between ${min} and ${max}`);
  }
  return value;
}

function list(value: unknown, maximum = 50): string[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value) || value.length > maximum) throw new RegistryToolError("invalid_arguments", "array argument is invalid");
  return [...new Set(value.map((item) => optionalString(item, 200)).filter(Boolean) as string[])];
}

export function marketAiFilters(args: Record<string, unknown>) {
  const startDate = optionalString(args.startDate, 10);
  const endDate = optionalString(args.endDate, 10);
  if ((startDate && !/^\d{4}-\d{2}-\d{2}$/.test(startDate))
    || (endDate && !/^\d{4}-\d{2}-\d{2}$/.test(endDate))) {
    throw new RegistryToolError("invalid_arguments", "date argument must use YYYY-MM-DD");
  }
  function selection(singleKey: string, listKey: string) {
    const single = optionalString(args[singleKey], 200);
    const multiple = list(args[listKey]);
    if (single && multiple.length && (multiple.length !== 1 || multiple[0] !== single)) {
      throw new RegistryToolError("invalid_arguments", `conflicting ${singleKey} filters`);
    }
    return single ? [single] : multiple;
  }
  return {
    query: optionalString(args.query, 120) ?? "",
    categories: selection("category", "categories"),
    scopes: selection("scope", "scopes"),
    brands: selection("brand", "brands"),
    priceBands: list(args.priceBands),
    rankingDimensions: selection("rankingDimension", "rankingDimensions"),
    operationModes: selection("operationMode", "operationModes"),
    subcategories: selection("subcategory", "subcategories"),
    startDate: startDate ?? null,
    endDate: endDate ?? null,
  };
}

async function overview(args: Record<string, unknown>, principal: AppPrincipal, signal?: AbortSignal, minPageSize = 10) {
  return requestDjangoMarketService<Record<string, unknown>>(
    principal,
    {
      path: MARKET_CONSUMER_QUERY_PATH,
      service: "reader",
      payload: {
        operation: "overview",
        view: "full",
        page: 1,
        pageSize: Math.max(10, integer(args.limit, 20, minPageSize, 50)),
        filters: marketAiFilters(args),
      },
    },
    { signal },
  );
}

export function marketAiOverview(data: Record<string, unknown>) {
  const rows = (value: unknown) => Array.isArray(value) ? value : [];
  const brands = data.brandAnalysis && typeof data.brandAnalysis === "object"
    ? data.brandAnalysis as Record<string, unknown> : {};
  return {
    basis: "current_top_ranking_coverage",
    summary: data.summary,
    dataRange: data.dataRange,
    salesRevision: data.salesRevision,
    trend: rows(data.trend).slice(0, 24),
    trendTotal: data.trendTotal,
    trendTruncated: data.trendTruncated || rows(data.trend).length > 24,
    brandAnalysis: {
      items: rows(brands.items).slice(0, 10),
      cr3Bps: brands.cr3Bps, cr5Bps: brands.cr5Bps, concentration: brands.concentration,
    },
    priceBandSummary: rows(data.priceBandSummary).slice(0, 10),
    subcategorySummary: rows(data.subcategorySummary).slice(0, 10),
    limits: {
      brands: 10, priceBands: 10, subcategories: 10, trendMonths: 24,
      brandItemsTruncated: rows(brands.items).length > 10,
      priceBandsTruncated: rows(data.priceBandSummary).length > 10,
      subcategoriesTruncated: rows(data.subcategorySummary).length > 10,
      dashboardDetailsOmitted: true,
    },
  };
}

function projectMarketRankingItem(value: unknown) {
  const row = value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
  const keys = [
    "skuCode", "productName", "brand", "category", "scope", "subcategory",
    "rankingDimension", "operationMode", "rank", "bestRank", "gmvCents",
    "quantity", "visitors", "pageViews", "conversionBps", "priceCents",
    "marketPriceCents", "averageTransactionPriceCents", "priceBand",
    "priceStatus", "periodStart", "periodEnd", "shopName", "ownSalesCents",
  ] as const;
  const output: Record<string, unknown> = {};
  for (const key of keys) {
    if (key in row && (row[key] === null || typeof row[key] === "string" || typeof row[key] === "number" || typeof row[key] === "boolean")) {
      output[key] = typeof row[key] === "string" ? (row[key] as string).slice(0, 300) : row[key];
    }
  }
  return output;
}

export async function callMarketTool(
  name: string,
  args: Record<string, unknown>,
  principal: AppPrincipal,
  options: { signal?: AbortSignal } = {},
): Promise<Record<string, unknown>> {
  const signal = options.signal;
  if (name === "get_market_filter_options") {
    const result = await requestDjangoMarketService<{ filters?: Record<string, unknown> }>(
      principal,
      {
        path: MARKET_QUERIES_PATH,
        service: "reader",
        payload: { operation: "filter_options" },
      },
      { signal },
    );
    const filters = result.data.filters && typeof result.data.filters === "object" && !Array.isArray(result.data.filters)
      ? result.data.filters
      : {};
    const limit = integer(args.limit, 50, 1, 100);
    const bounded = (key: string) => {
      const raw = Array.isArray(filters[key]) ? (filters[key] as unknown[]) : [];
      const items = raw
        .map((item) => {
          if (typeof item === "string") return item.trim();
          if (item && typeof item === "object" && !Array.isArray(item)) {
            const val = (item as { value?: unknown }).value;
            if (typeof val === "string") return val.trim();
          }
          return "";
        })
        .filter((item) => item.length > 0);
      return { items: items.slice(0, limit), total: items.length, truncated: items.length > limit };
    };
    return {
      basis: "current_top_ranking_coverage",
      categories: bounded("categories"),
      scopes: bounded("scopes"),
      rankingDimensions: bounded("rankingDimensions"),
      operationModes: bounded("operationModes"),
      brands: bounded("brands"),
      subcategories: bounded("subcategories"),
      priceBands: bounded("priceBands"),
      dataRange: filters.dataRange ?? null,
      dataRevision: result.revision,
    };
  }
  if (name === "get_market_top_ranking_items") {
    const page = integer(args.page, 1, 1, 1000);
    const requestedLimit = integer(args.limit, 20, 1, 30);
    if (page > 1 && requestedLimit < 10) {
      throw new PublicApiError(400, "invalid_request", "第 2 页及以上查询请将 limit 设为 10–30。");
    }
    const djangoPageSize = Math.max(10, requestedLimit);
    const result = await requestDjangoMarketService<Record<string, unknown>>(
      principal,
      {
        path: MARKET_CONSUMER_QUERY_PATH,
        service: "reader",
        payload: {
          operation: "overview",
          view: "ranking",
          page,
          pageSize: djangoPageSize,
          filters: marketAiFilters(args),
        },
      },
      { signal },
    );
    const rawItems = Array.isArray(result.data.items)
      ? result.data.items
      : Array.isArray((result.data.ranking as Record<string, unknown> | undefined)?.items)
        ? ((result.data.ranking as Record<string, unknown>).items as unknown[])
        : [];
    const sliced = rawItems.slice(0, requestedLimit);
    const upstreamPag = (result.data.pagination ?? (result.data.ranking as Record<string, unknown> | undefined)?.pagination) as Record<string, unknown> | undefined;
    const total = typeof upstreamPag?.total === "number" ? upstreamPag.total : rawItems.length;
    const pagination = {
      ...(upstreamPag ?? {}),
      page,
      pageSize: requestedLimit,
      total,
      returned: sliced.length,
      truncated: Boolean(upstreamPag?.truncated) || rawItems.length > requestedLimit || total > (page - 1) * requestedLimit + sliced.length,
    };
    return {
      basis: "current_top_ranking_coverage",
      currency: "CNY",
      monetaryUnit: "cents",
      dataRange: result.data.dataRange ?? null,
      pagination,
      items: sliced.map(projectMarketRankingItem),
      dataRevision: result.revision,
    };
  }
  if (name === "get_market_overview") {
    const result = await overview(args, principal, signal);
    return { ...marketAiOverview(result.data), dataRevision: result.revision };
  }
  if (name === "get_market_brand_analysis") {
    const result = await overview(args, principal, signal);
    return {
      brandAnalysis: result.data.brandAnalysis,
      dataRange: result.data.dataRange,
      basis: "current_top_ranking_coverage",
      dataRevision: result.revision,
    };
  }
  if (name === "get_market_price_band_analysis") {
    const limit = integer(args.limit, 20, 1, 50);
    const result = await overview(args, principal, signal, 1);
    const bands = Array.isArray(result.data.priceBandSummary) ? result.data.priceBandSummary : [];
    const sliced = bands.slice(0, limit);
    return {
      priceBandSummary: sliced,
      priceBandTrend: result.data.priceBandTrend,
      total: bands.length,
      returned: sliced.length,
      truncated: bands.length > sliced.length,
      dataRange: result.data.dataRange,
      basis: "confirmed_market_position_price",
      dataRevision: result.revision,
    };
  }
  if (name === "get_market_pending_review_summary") {
    const category = optionalString(args.category, 200) ?? "";
    const limit = integer(args.limit, 20, 1, 50);
    const result = await requestDjangoMarketService<Record<string, unknown>>(
      principal,
      {
        path: MARKET_CONSUMER_QUERY_PATH,
        service: "reader",
        payload: { operation: "pending_review_summary", category, limit },
      },
      { signal },
    );
    const rawItems = Array.isArray(result.data.items) ? result.data.items : null;
    if (rawItems) {
      const sliced = rawItems.slice(0, limit);
      return {
        ...result.data,
        items: sliced,
        returned: sliced.length,
        truncated: Boolean(result.data.truncated) || rawItems.length > sliced.length,
        dataRevision: result.revision,
      };
    }
    return { ...result.data, dataRevision: result.revision };
  }
  if (name === "get_market_sku_trend") {
    const skuCode = stringArg(args.skuCode, "skuCode", 80);
    const category = stringArg(args.category, "category", 120);
    const scope = stringArg(args.scope, "scope", 120);
    const rankingDimension = stringArg(args.rankingDimension, "rankingDimension", 3);
    if (rankingDimension !== "SKU" && rankingDimension !== "SPU") {
      throw new Error("rankingDimension must be SKU or SPU");
    }
    const result = await requestDjangoMarketService<{ items?: unknown[] }>(
      principal,
      {
        path: MARKET_CONSUMER_QUERY_PATH,
        service: "reader",
        payload: {
          operation: "sku_trend",
          skuCode,
          category,
          scope,
          rankingDimension,
        },
      },
      { signal },
    );
    const limit = integer(args.limit, 24, 1, 60);
    const items = Array.isArray(result.data.items) ? result.data.items : [];
    return {
      skuCode,
      category,
      scope,
      rankingDimension,
      returned: Math.min(items.length, limit),
      truncated: items.length > limit,
      items: items.slice(-limit),
      currency: "CNY",
      monetaryUnit: "cents",
      basis: "current_top_ranking_coverage",
      dataRevision: result.revision,
    };
  }
  throw new Error("market tool is not registered");
}
