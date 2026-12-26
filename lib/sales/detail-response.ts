import { record, numberFields, rows, stringFields, nullableNumber } from "./view-response";

export type SalesDetailPoint = { date: string; netSalesCents: number };
export type DetailMetric = { netSalesCents: number; grossMarginRate: number | null; orderCount: number; averageOrderValueCents: number };
export type DetailWindow = { startDate: string; endDate: string };
export type SalesDrilldown = {
  costHidden?: boolean;
  comparisonPeriods: { current: DetailWindow; previous: DetailWindow; yearAgo: DetailWindow };
  current: DetailMetric; previous: DetailMetric; yearAgo: DetailMetric;
  mom: number | null; yoy: number | null; shareRate: number | null; scopeNetSalesCents: number;
  daily: SalesDetailPoint[]; previousDaily: SalesDetailPoint[];
  trendMeta: { dayLimit: number; truncated: boolean };
};
export type ShopDetail = SalesDrilldown & {
  costHidden?: boolean;
  platform: string; shop: string;
  categories: Array<{ category: string; netSalesCents: number; shareRate: number | null; mom: number | null; yoy: number | null }>;
  pagination: { total: number; returned: number; truncated: boolean; limit: number };
};
export type CategoryShop = {
  shop: string; netSalesCents: number; shareRate: number; netQuantity: number;
  refundAmountCents: number; refundRate: number; grossProfitCents: number | null; grossMarginRate: number | null;
  daily: SalesDetailPoint[] | null;
};
export type CategoryDetail = {
  costHidden?: boolean;
  category: string; totals: { netSalesCents: number; platformCount: number; shopCount: number };
  platforms: Array<{ platform: string; netSalesCents: number; shareRate: number; grossMarginRate: number | null; shopCount: number; shops: CategoryShop[] }>;
  pagination: { total: number; returned: number; truncated: boolean; limit: number };
  detail: SalesDrilldown;
  shopTrendMeta: { total: number; returned: number; truncated: boolean; limit: number };
};
export type DetailTarget = { kind: "shop"; platform: string; shop: string } | { kind: "category"; category: string };

const points = (value: unknown) => Array.isArray(value) && value.length <= 366 && rows(value, p => stringFields(p, ["date"]) && numberFields(p, ["netSalesCents"]));
const nullableCost = (value: unknown, keys: readonly string[], hidden: boolean) => {
  if (!record(value)) return false;
  return hidden ? keys.every(key => value[key] === null) : numberFields(value, [...keys]);
};

export function validDrilldown(value: unknown, start: string, end: string, forceCostHidden?: boolean): boolean {
  if (!record(value) || !record(value.comparisonPeriods) || !record(value.comparisonPeriods.current)
    || value.comparisonPeriods.current.startDate !== start || value.comparisonPeriods.current.endDate !== end) return false;
  const costHidden = forceCostHidden ?? (value.costHidden === true);
  if (value.costHidden !== undefined && typeof value.costHidden !== "boolean") return false;
  return ["current", "previous", "yearAgo"].every(key =>
    numberFields(value[key], ["netSalesCents", "orderCount", "averageOrderValueCents"])
    && nullableCost(value[key], ["grossMarginRate"], costHidden)
    && stringFields((value.comparisonPeriods as Record<string, unknown>)[key], ["startDate", "endDate"]))
    && ["mom", "yoy", "shareRate"].every(key => nullableNumber(value[key])) && numberFields(value, ["scopeNetSalesCents"])
    && points(value.daily) && points(value.previousDaily);
}

export function validSalesDetail(value: unknown, target: DetailTarget, start: string, end: string): boolean {
  if (!record(value)) return false;
  const costHidden = value.costHidden === true;
  if (value.costHidden !== undefined && typeof value.costHidden !== "boolean") return false;
  if (target.kind === "shop") return value.platform === target.platform && value.shop === target.shop && validDrilldown(value, start, end, costHidden)
    && Array.isArray(value.categories) && value.categories.length <= 500 && rows(value.categories, row => record(row)
      && stringFields(row, ["category"]) && numberFields(row, ["netSalesCents"]) && ["shareRate", "mom", "yoy"].every(key => nullableNumber(row[key])))
    && numberFields(value.pagination, ["total", "returned", "limit"]);
  return value.category === target.category && validDrilldown(value.detail, start, end, costHidden)
    && numberFields(value.totals, ["netSalesCents", "platformCount", "shopCount"])
    && Array.isArray(value.platforms) && value.platforms.length <= 500 && rows(value.platforms, p => record(p)
      && stringFields(p, ["platform"]) && numberFields(p, ["netSalesCents", "shareRate", "shopCount"])
      && nullableCost(p, ["grossMarginRate"], costHidden)
      && Array.isArray(p.shops) && p.shops.length <= 500 && rows(p.shops, s => record(s) && stringFields(s, ["shop"])
        && numberFields(s, ["netSalesCents", "shareRate", "netQuantity", "refundAmountCents", "refundRate"])
        && nullableCost(s, ["grossProfitCents", "grossMarginRate"], costHidden)
        && (s.daily === null || points(s.daily)))) && numberFields(value.pagination, ["total", "returned", "limit"]);
}
