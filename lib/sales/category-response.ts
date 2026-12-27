import { record, rows, numberFields, stringFields, strings, nullableNumber, pagination } from "./view-response";
import { SUBDIVISION_MATCH_LABELS, validMajorCategories } from "./product-subdivision-contract";

const COST_FIELDS = ["costAmountCents", "grossProfitCents", "grossMarginRate"] as const;
const baseFields = ["grossSalesCents", "refundAmountCents", "netSalesCents", "positiveQuantity",
  "returnQuantity", "netQuantity", "refundRate", "lineCount", "shareRate"];

const nullableCostFields = (value: unknown, keys: readonly string[], hidden: boolean) => {
  if (!record(value)) return false;
  if (!hidden) return numberFields(value, [...keys]);
  return keys.every((key) => value[key] === null);
};

const metric = (value: unknown, costHidden: boolean) => record(value) && stringFields(value, ["category"])
  && numberFields(value, [...baseFields, "productCount", "currentWeekNetSalesCents", "previousWeekNetSalesCents", "yearAgoNetSalesCents"])
  && nullableCostFields(value, COST_FIELDS, costHidden)
  && nullableNumber(value.weekOverWeekRate) && nullableNumber(value.yearOverYearRate);

const range = (value: unknown, start: string, end: string) => record(value) && value.startDate === start && value.endDate === end
  && typeof value.endExclusive === "string" && value.timezone === "Asia/Shanghai";
const effectivePeriod = (value: Record<string, unknown>) => record(value.effectiveRange)
  && stringFields(value.effectiveRange, ["startDate", "endDate", "endExclusive"]) && value.effectiveRange.timezone === "Asia/Shanghai"
  && typeof value.periodAdjustedToDataCutoff === "boolean";

export function validCategoryAnalysis(value: unknown, expected: {
  startDate: string; endDate: string; page: number; pageSize: number; granularity: string; sortBy: string; direction: string;
}): boolean {
  if (!record(value)) return false;
  const costHidden = value.costHidden === true;
  if (value.costHidden !== undefined && typeof value.costHidden !== "boolean") return false;
  if (!range(value.range, expected.startDate, expected.endDate) || !effectivePeriod(value)
    || !numberFields(value.summary, [...baseFields.filter((key) => !["shareRate", "refundRate"].includes(key)), "productCount", "categoryCount"])
    || !nullableCostFields(value.summary, COST_FIELDS, costHidden)
    || !record(value.filtersApplied) || !record(value.filtersApplied.dataScope) || typeof value.filtersApplied.dataScope.mode !== "string"
    || !record(value.uncategorized) || !numberFields(value.uncategorized, ["productCount", "netSalesCents", "shareRate"]) || typeof value.uncategorized.visible !== "boolean"
    || !record(value.structure) || !numberFields(value.structure, ["otherNetSalesCents", "otherShareRate", "contributionRateTotal"])
    || !rows(value.structure.items, (item) => metric(item, costHidden) && numberFields(item, ["rank"]))
    || !rows(value.ranking, (item) => metric(item, costHidden) && numberFields(item, ["rank"]))
    || !record(value.trend) || value.trend.granularity !== expected.granularity
    || !rows(value.trend.items, (item) => stringFields(item, ["period", "category"])
      && numberFields(item, ["netSalesCents", "positiveQuantity", "returnQuantity", "refundAmountCents"])
      && nullableCostFields(item, ["grossProfitCents"], costHidden))
    || !record(value.details) || !rows(value.details.items, (item) => record(item) && metric(item, costHidden) && record(item.trend)
      && rows(item.trend.points, (point) => stringFields(point, ["period"]) && numberFields(point, ["netSalesCents"]))
      && nullableNumber(item.trend.changeRate) && ["up", "down", "flat", "insufficient"].includes(String(item.trend.direction)))
    || !pagination(value.details.pagination, (value.details.items as unknown[]).length) || !record(value.details.pagination)
    || value.details.pagination.page !== expected.page || value.details.pagination.pageSize !== expected.pageSize
    || !record(value.details.sort) || value.details.sort.by !== expected.sortBy || value.details.sort.direction !== expected.direction
    || !record(value.details.trend) || value.details.trend.granularity !== expected.granularity || !numberFields(value.details.trend, ["periodLimit"])) return false;
  const options = value.filterOptions;
  const comparisons = value.comparisonPeriods;
  return record(options) && ["categories", "channels", "platforms"].every((key) => strings(options[key]))
    && rows(options.outlets, (item) => stringFields(item, ["key", "platform", "name"])) && numberFields(options.totals, ["categories", "channels", "platforms", "outlets"])
    && numberFields(options, ["limit"]) && typeof options.truncated === "boolean"
    && record(comparisons) && stringFields(comparisons.yearAgo, ["startDate", "endDate"]) && record(comparisons.weekOverWeek)
    && stringFields(comparisons.weekOverWeek.current, ["startDate", "endDate"]) && stringFields(comparisons.weekOverWeek.previous, ["startDate", "endDate"]);
}

export function validCategoryDetail(value: unknown, start: string, end: string, category: string): boolean {
  if (!record(value)) return false;
  const costHidden = value.costHidden === true;
  if (value.costHidden !== undefined && typeof value.costHidden !== "boolean") return false;
  return range(value.range, start, end) && value.category === category
    && numberFields(value.totals, ["netSalesCents", "platformCount", "shopCount"])
    && rows(value.platforms, (item) => record(item) && stringFields(item, ["platform"])
      && numberFields(item, [...baseFields, "shopCount"])
      && nullableCostFields(item, COST_FIELDS, costHidden)
      && rows(item.shops, (shop) => stringFields(shop, ["shop"])
        && numberFields(shop, baseFields)
        && nullableCostFields(shop, COST_FIELDS, costHidden)))
    && pagination(value.pagination) && numberFields(value.pagination, ["limit"]);
}

const coverageBucket = (value: unknown) => numberFields(value, ["productCount", "netSalesCents"]);

const subdivisionProduct = (value: unknown, costHidden: boolean) => record(value)
  && stringFields(value, ["productCode", "productName", "erpCategory", "matchedBy"])
  && String(value.matchedBy) in SUBDIVISION_MATCH_LABELS
  && numberFields(value, ["netSalesCents", "netQuantity"])
  && nullableCostFields(value, ["grossMarginRate"], costHidden);

const subdivisionMetric = (value: unknown, costHidden: boolean) => record(value) && metric(value, costHidden) && stringFields(value, ["subdivision"])
  && (value.labelSource === undefined || value.labelSource === "static" || value.labelSource === "custom")
  && typeof value.productsTruncated === "boolean" && rows(value.products, (item) => subdivisionProduct(item, costHidden));

export function validCategorySubdivisions(value: unknown, expected: {
  startDate: string; endDate: string; page: number; pageSize: number; sortBy: string; direction: string;
}): boolean {
  if (!record(value)) return false;
  const costHidden = value.costHidden === true;
  if (value.costHidden !== undefined && typeof value.costHidden !== "boolean") return false;
  if (!range(value.range, expected.startDate, expected.endDate) || !effectivePeriod(value)
    || !record(value.comparisonPeriods)
    || !record(value.mapping) || !strings(value.mapping.coveredCategories) || !strings(value.mapping.matchOrder)
    || !stringFields(value.mapping, ["normalization", "candidateRule", "unclassifiedLabel", "selectedMajorCategory", "configVersion"])
    || !validMajorCategories(value.mapping.majorCategories)
    || !rows(value.mapping.sources, (item) => stringFields(item, ["fileName", "sha256"]) && numberFields(item, ["rowCount"]))
    || !numberFields(value.summary, [...baseFields.filter((key) => !["shareRate", "refundRate"].includes(key)), "productCount", "subdivisionCount"])
    || !nullableCostFields(value.summary, COST_FIELDS, costHidden)
    || !record(value.summary) || !nullableNumber(value.summary.shareRate) || !nullableNumber(value.summary.weekOverWeekRate) || !nullableNumber(value.summary.yearOverYearRate)
    || !record(value.coverage) || !["manual", "code", "name_to_code", "sales_name_to_code", "name", "unclassified"].every((key) => coverageBucket((value.coverage as Record<string, unknown>)[key]))
    || !record(value.unclassified) || !subdivisionMetric(value.unclassified, costHidden) || typeof value.unclassified.visible !== "boolean"
    || !record(value.details) || !rows(value.details.items, (item) => subdivisionMetric(item, costHidden) && record(item) && record(item.trend)
      && rows(item.trend.points, (point) => stringFields(point, ["period"]) && numberFields(point, ["netSalesCents"]))
      && nullableNumber(item.trend.changeRate) && ["up", "down", "flat", "insufficient"].includes(String(item.trend.direction)))
    || !pagination(value.details.pagination, (value.details.items as unknown[]).length) || !record(value.details.pagination)
    || value.details.pagination.page !== expected.page || value.details.pagination.pageSize !== expected.pageSize
    || !record(value.details.sort) || value.details.sort.by !== expected.sortBy || value.details.sort.direction !== expected.direction
    || !record(value.details.trend) || !numberFields(value.details.trend, ["periodLimit"])) return false;
  const comparisons = value.comparisonPeriods;
  return stringFields(comparisons.yearAgo, ["startDate", "endDate"]) && record(comparisons.weekOverWeek)
    && stringFields(comparisons.weekOverWeek.current, ["startDate", "endDate"]) && stringFields(comparisons.weekOverWeek.previous, ["startDate", "endDate"]);
}
