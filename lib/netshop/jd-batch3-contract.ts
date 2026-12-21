/** Wire shapes of the third-batch JD read endpoints (see backend/netshop/cs_manager.py etc.). */

export const CS_MANAGER_PATH = "/api/netshop/cs-manager";
export const HOT_KEYWORDS_PATH = "/api/netshop/hot-keywords";
export const KEYWORD_RANKS_PATH = "/api/netshop/keyword-ranks";
export const JD_BATCH3_EMPTY_NOTE = "暂无数据（首次采集在每天 10:00 后）";

export type CsKpiKey =
  | "consultCount" | "receptionCount" | "responseAvgSeconds" | "firstResponseAvgSeconds" | "response30sRate"
  | "satisfiedRate" | "evaluationCount" | "badEvaluationCount" | "preSaleConversionRate" | "promotedAmountCents" | "promotedOrders";
export type CsKpi = { value: number | null; previous: number | null; changeRatio: number | null };
export type CsDailyPoint = {
  date: string; covered: boolean; consultCount: number | null; receptionCount: number | null;
  promotedCustomers: number | null; promotedAmountCents: number | null;
};
export type CsOrderSummary = { orderCount: number; lineCount: number; amountCents: number | null; paidAmountCents?: number | null };
export type CsRecommendedSummary = CsOrderSummary & {
  customers: number | null; orderCustomers: number | null; conversionRate: number | null;
  summaryOrders: number | null; summaryAmountCents: number | null;
};
export type CsWaiterRow = {
  shopName: string; waiter: string; consultCount: number | null; receptionCount: number | null;
  responseAvgSeconds: number | null; response30sRate: number | null; satisfiedRate: number | null;
  promotedCustomers: number | null; promotedOrders: number | null; promotedAmountCents: number | null;
  preSaleConversionRate: number | null; recommendOrders: number | null; recommendAmountCents: number | null;
};
export type CsOrderRow = {
  shopName: string; businessDate: string; orderId: string; skuId: string; productName: string; status: string;
  quantity: number | null; amountCents: number | null; paidAmountCents: number | null;
  orderTime: string; contactTime: string; payTime: string; waiter: string; waiterGroup: string; alsoInOther: boolean;
};
export type CsManagerResponse = {
  stores: string[]; shop: string;
  period: { startDate: string; endDate: string; days: number; previousStartDate: string; previousEndDate: string };
  coverage: { coveredDays: number; requestedDays: number; latestDate: string | null };
  kpis: Record<CsKpiKey, CsKpi>;
  daily: CsDailyPoint[];
  promotedVsRecommended: { promoted: CsOrderSummary; recommended: CsRecommendedSummary; overlapOrders: number; note: string };
  waiters: { items: CsWaiterRow[]; total: number; returned: number; truncated: boolean };
  orders: { type: "promoted" | "recommended"; page: number; pageSize: number; total: number; returned: number; items: CsOrderRow[] };
};

export type HotKeywordRow = {
  rank: number | null; keyword: string; searchIndex: number | null; searchRange: string; clickIndex: number | null;
  clickRate: number | null; clickRateRange: string; gmvIndex: number | null; conversionRate: number | null;
  bidPriceCents: number | null; soarValue: number | null; shopSearchDeal: boolean; promotionActive: boolean;
};
export type HotKeywordCategory = { key: string; systemCategory: string; label: string };
export type HotKeywordsResponse = {
  category: { key: string; label: string }; list: "hot" | "soar"; listLabel: string; categories: HotKeywordCategory[];
  latestDate: string | null; ownWindowDays: number; items: HotKeywordRow[]; total: number; returned: number; truncated: boolean;
};

export type ShopKeywordRankGroup = {
  skuId: string; productName: string; imageUrl: string; keyword: string;
  latestRank: number | null; previousRank: number | null; changeVsYesterday: number | null;
  series: Array<number | null>; amountCents7d: number; impressions7d: number; skuSalesCents7d: number;
};
export type ShopKeywordRanks = {
  latestDate: string; previousDate: string; windowDates: string[];
  summary: { groupCount: number; skuCount: number; topRankThreshold: number; inTopLatest: number; inTopPrevious: number; improvedCount: number; droppedCount: number };
  items: ShopKeywordRankGroup[]; total: number; returned: number; truncated: boolean;
};
export type SkuKeywordRankRow = {
  keyword: string; rank: number | null; changeVsYesterday: number | null; changeVs7Days: number | null;
  impressions: number | null; clicks: number | null; amountCents7d: number; quantity7d: number;
};
export type SkuKeywordRanksResponse = {
  ranks: { latestDate: string; skuId: string; items: SkuKeywordRankRow[]; total: number; returned: number; truncated: boolean } | null;
};

export function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}
/** Cheap structural checks so a malformed upstream body shows an error state, never a crash. */
export function decodeCsManager(value: unknown): CsManagerResponse {
  if (!isRecord(value) || !isRecord(value.kpis) || !isRecord(value.period) || !Array.isArray(value.daily)
    || !isRecord(value.promotedVsRecommended) || !isRecord(value.waiters) || !Array.isArray(value.waiters.items)
    || !isRecord(value.orders) || !Array.isArray(value.orders.items) || !Array.isArray(value.stores)) throw new Error("客服管家响应格式不完整");
  return value as unknown as CsManagerResponse;
}
export function decodeHotKeywords(value: unknown): HotKeywordsResponse {
  if (!isRecord(value) || !Array.isArray(value.items) || !Array.isArray(value.categories) || !isRecord(value.category)) throw new Error("热门关键词响应格式不完整");
  return value as unknown as HotKeywordsResponse;
}
export function decodeSkuKeywordRanks(value: unknown): SkuKeywordRanksResponse {
  if (!isRecord(value) || !("ranks" in value) || (value.ranks !== null && (!isRecord(value.ranks) || !Array.isArray(value.ranks.items)))) throw new Error("关键词排名响应格式不完整");
  return value as unknown as SkuKeywordRanksResponse;
}
