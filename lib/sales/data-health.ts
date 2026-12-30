import { getOperationsBusinessDates } from "@/lib/ai/business-time";
import type { AppPrincipal } from "@/lib/auth/authorization";
import {
  readDjangoSalesConsumer,
  type SalesConsumerReaderResult,
  type SalesConsumerRequestMap,
} from "@/lib/django/sales-consumer-reader";
import { PublicApiError } from "@/lib/http/api-error";

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const SALES_REVISION = /^\d+:\d+$/;
const MAX_SHOP_COVERAGE_ITEMS = 200;
const FRESHNESS_REQUIRED_KEYS = ["dataStartDate", "dataCutoffDate", "latestBatch"] as const;
const FRESHNESS_ALLOWED_KEYS = new Set<string>([
  ...FRESHNESS_REQUIRED_KEYS,
  "spanDayCount",
  "actualCoveredDayCount",
  "missingDayCount",
  "shopCoverage",
  "shopCoverageTruncated",
]);
const SHOP_COVERAGE_KEYS = [
  "platform",
  "shop",
  "startDate",
  "cutoffDate",
  "spanDayCount",
  "actualCoveredDayCount",
  "missingDayCount",
] as const;

type FreshnessRequest = SalesConsumerRequestMap["freshness"];
type FreshnessResult = SalesConsumerReaderResult<FreshnessRequest>;

export type SalesShopCoverage = {
  platform: string;
  shop: string;
  startDate: string;
  cutoffDate: string;
  spanDayCount: number;
  actualCoveredDayCount: number;
  missingDayCount: number;
};

export type SalesDataHealth = {
  status: "available" | "empty";
  source: "django_postgresql";
  authority: "sales_single_write";
  revision: string;
  timeZone: "Asia/Shanghai";
  currentBusinessDate: string;
  expectedThroughDate: string;
  checkedAt: string;
  coverage: {
    startDate: string | null;
    cutoffDate: string | null;
    coveredDayCount: number;
    spanDayCount: number;
    actualCoveredDayCount: number | null;
    missingDayCount: number | null;
    hasInternalGaps: boolean | null;
    shopCoverage: SalesShopCoverage[];
    shopCoverageTruncated: boolean;
    lagDaysToCurrentBusinessDate: number | null;
    throughYesterday: boolean;
  };
  latestBatch: {
    id: string;
    fileName: string;
    completedAt: string | null;
    rowCount: number;
  } | null;
};

export type SalesDataHealthOptions = {
  now?: Date;
  read?: (
    principal: AppPrincipal,
    request: FreshnessRequest,
  ) => Promise<FreshnessResult>;
};

function unavailable(): PublicApiError {
  return new PublicApiError(
    503,
    "service_unavailable",
    "销售数据健康状态暂时不可用，请稍后重试。",
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function exactKeys(value: Record<string, unknown>, expected: readonly string[]): boolean {
  const actual = Object.keys(value).sort();
  const wanted = [...expected].sort();
  return actual.length === wanted.length && actual.every((key, index) => key === wanted[index]);
}

function validFreshnessKeys(value: Record<string, unknown>): boolean {
  const keys = Object.keys(value);
  return FRESHNESS_REQUIRED_KEYS.every((key) => Object.hasOwn(value, key))
    && keys.every((key) => FRESHNESS_ALLOWED_KEYS.has(key));
}

function isNonNegativeSafeInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function validLabelString(value: unknown): value is string {
  return typeof value === "string"
    && value.trim().length >= 1
    && Array.from(value).length <= 100
    && !/[\u0000-\u001f\u007f]/.test(value);
}

function validIsoDate(value: unknown): value is string {
  if (typeof value !== "string" || !ISO_DATE.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value;
}

function dayDifference(earlier: string, later: string): number {
  const from = new Date(`${earlier}T00:00:00Z`).valueOf();
  const to = new Date(`${later}T00:00:00Z`).valueOf();
  return Math.round((to - from) / 86_400_000);
}

function normalizeLatestBatch(value: unknown): SalesDataHealth["latestBatch"] {
  if (value === null) return null;
  if (!isRecord(value) || !exactKeys(value, ["id", "fileName", "completedAt", "rowCount"])) {
    throw unavailable();
  }
  if (typeof value.id !== "string" || value.id.length < 1 || value.id.length > 128
    || typeof value.fileName !== "string" || value.fileName.length < 1 || value.fileName.length > 255
    || /[\u0000-\u001f\u007f]/.test(value.fileName)
    || (value.completedAt !== null && (
      typeof value.completedAt !== "string"
      || value.completedAt.length < 10
      || value.completedAt.length > 64
      || Number.isNaN(Date.parse(value.completedAt))
    ))
    || !Number.isSafeInteger(value.rowCount) || Number(value.rowCount) < 0) {
    throw unavailable();
  }
  return {
    id: value.id,
    fileName: value.fileName,
    completedAt: value.completedAt as string | null,
    rowCount: Number(value.rowCount),
  };
}

function normalizeShopCoverage(
  value: unknown,
  bounds: {
    startDate: string | null;
    cutoffDate: string | null;
    today: string;
    globalActualCoveredDayCount: number | null;
  },
): SalesShopCoverage[] {
  if (!Array.isArray(value) || value.length > MAX_SHOP_COVERAGE_ITEMS) {
    throw unavailable();
  }
  if (bounds.startDate === null || bounds.cutoffDate === null) {
    if (value.length > 0) throw unavailable();
    return [];
  }
  if (value.length === 0) {
    throw unavailable();
  }
  const normalized: SalesShopCoverage[] = [];
  const seenKeys = new Set<string>();
  for (const rawItem of value) {
    if (!isRecord(rawItem) || !exactKeys(rawItem, SHOP_COVERAGE_KEYS)) {
      throw unavailable();
    }
    const {
      platform,
      shop,
      startDate,
      cutoffDate,
      spanDayCount,
      actualCoveredDayCount,
      missingDayCount,
    } = rawItem;
    if (!validLabelString(platform)
      || !validLabelString(shop)
      || !validIsoDate(startDate)
      || !validIsoDate(cutoffDate)
      || startDate > cutoffDate
      || cutoffDate > bounds.today
      || startDate < bounds.startDate
      || cutoffDate > bounds.cutoffDate) {
      throw unavailable();
    }
    const shopKey = `${JSON.stringify(platform)}:${JSON.stringify(shop)}`;
    if (seenKeys.has(shopKey)) {
      throw unavailable();
    }
    seenKeys.add(shopKey);
    const expectedSpan = dayDifference(startDate, cutoffDate) + 1;
    if (!isNonNegativeSafeInt(spanDayCount)
      || spanDayCount !== expectedSpan
      || !isNonNegativeSafeInt(actualCoveredDayCount)
      || actualCoveredDayCount < 1
      || actualCoveredDayCount > spanDayCount
      || (bounds.globalActualCoveredDayCount !== null
        && actualCoveredDayCount > bounds.globalActualCoveredDayCount)
      || !isNonNegativeSafeInt(missingDayCount)
      || actualCoveredDayCount + missingDayCount !== spanDayCount) {
      throw unavailable();
    }
    normalized.push({
      platform,
      shop,
      startDate,
      cutoffDate,
      spanDayCount,
      actualCoveredDayCount,
      missingDayCount,
    });
  }
  return normalized;
}

function normalizeFreshness(result: FreshnessResult, today: string): {
  revision: string;
  startDate: string | null;
  cutoffDate: string | null;
  spanDayCount: number;
  actualCoveredDayCount: number | null;
  missingDayCount: number | null;
  shopCoverage: SalesShopCoverage[];
  shopCoverageTruncated: boolean;
  latestBatch: SalesDataHealth["latestBatch"];
} {
  if (!SALES_REVISION.test(result.revision) || result.revision.length > 128
    || !isRecord(result.data)
    || !validFreshnessKeys(result.data)) {
    throw unavailable();
  }
  const startDate = result.data.dataStartDate;
  const cutoffDate = result.data.dataCutoffDate;
  if ((startDate !== null && !validIsoDate(startDate))
    || (cutoffDate !== null && !validIsoDate(cutoffDate))
    || (startDate === null) !== (cutoffDate === null)
    || (startDate !== null && cutoffDate !== null && startDate > cutoffDate)) {
    throw unavailable();
  }
  if (cutoffDate !== null && dayDifference(cutoffDate, today) < 0) {
    throw unavailable();
  }
  const calculatedSpanDayCount = startDate === null || cutoffDate === null
    ? 0
    : dayDifference(startDate, cutoffDate) + 1;

  if (Object.hasOwn(result.data, "spanDayCount") && result.data.spanDayCount !== undefined) {
    if (!isNonNegativeSafeInt(result.data.spanDayCount)
      || result.data.spanDayCount !== calculatedSpanDayCount) {
      throw unavailable();
    }
  }

  const hasActual = Object.hasOwn(result.data, "actualCoveredDayCount")
    && result.data.actualCoveredDayCount !== undefined;
  const hasMissing = Object.hasOwn(result.data, "missingDayCount")
    && result.data.missingDayCount !== undefined;

  let actualCoveredDayCount: number | null = startDate === null ? 0 : null;
  let missingDayCount: number | null = startDate === null ? 0 : null;

  if (hasActual) {
    if (!isNonNegativeSafeInt(result.data.actualCoveredDayCount)) {
      throw unavailable();
    }
    const actual = result.data.actualCoveredDayCount;
    if (startDate === null) {
      if (actual !== 0) throw unavailable();
    } else if (actual < 1 || actual > calculatedSpanDayCount) {
      throw unavailable();
    }
    actualCoveredDayCount = actual;
  }

  if (hasMissing) {
    if (!isNonNegativeSafeInt(result.data.missingDayCount)) {
      throw unavailable();
    }
    const missing = result.data.missingDayCount;
    if (startDate === null) {
      if (missing !== 0) throw unavailable();
    } else if (!hasActual || actualCoveredDayCount === null
      || actualCoveredDayCount + missing !== calculatedSpanDayCount) {
      throw unavailable();
    }
    missingDayCount = missing;
  } else if (hasActual && actualCoveredDayCount !== null) {
    missingDayCount = calculatedSpanDayCount - actualCoveredDayCount;
  }

  const hasShopCoverage = Object.hasOwn(result.data, "shopCoverage")
    && result.data.shopCoverage !== undefined;
  let shopCoverage: SalesShopCoverage[] = [];
  if (hasShopCoverage) {
    shopCoverage = normalizeShopCoverage(result.data.shopCoverage, {
      startDate,
      cutoffDate,
      today,
      globalActualCoveredDayCount: actualCoveredDayCount,
    });
  }

  let shopCoverageTruncated = false;
  if (Object.hasOwn(result.data, "shopCoverageTruncated")
    && result.data.shopCoverageTruncated !== undefined) {
    if (typeof result.data.shopCoverageTruncated !== "boolean") {
      throw unavailable();
    }
    // When raw dirty keys exceed RAW_SHOP_COVERAGE_LIMIT and collapse to < 200 buckets,
    // the server honestly reports shopCoverageTruncated: true with 1..200 items rather than faking false.
    if (result.data.shopCoverageTruncated
      && (startDate === null || !hasShopCoverage || shopCoverage.length === 0)) {
      throw unavailable();
    }
    shopCoverageTruncated = result.data.shopCoverageTruncated;
  }

  return {
    revision: result.revision,
    startDate,
    cutoffDate,
    spanDayCount: calculatedSpanDayCount,
    actualCoveredDayCount,
    missingDayCount,
    shopCoverage,
    shopCoverageTruncated,
    latestBatch: normalizeLatestBatch(result.data.latestBatch),
  };
}

export async function getSalesDataHealth(
  principal: AppPrincipal,
  options: SalesDataHealthOptions = {},
): Promise<SalesDataHealth> {
  const now = options.now ?? new Date();
  if (Number.isNaN(now.valueOf())) throw unavailable();
  const read = options.read ?? ((actor, request) => readDjangoSalesConsumer(actor, request));
  const dates = getOperationsBusinessDates(now);
  const freshness = normalizeFreshness(await read(principal, { operation: "freshness" }), dates.today);
  const lagDays = freshness.cutoffDate === null
    ? null
    : dayDifference(freshness.cutoffDate, dates.today);
  if (lagDays !== null && lagDays < 0) throw unavailable();
  const coveredDayCount = freshness.actualCoveredDayCount ?? freshness.spanDayCount;
  const hasInternalGaps = freshness.missingDayCount === null
    ? null
    : freshness.missingDayCount > 0;

  return {
    status: freshness.cutoffDate === null ? "empty" : "available",
    source: "django_postgresql",
    authority: "sales_single_write",
    revision: freshness.revision,
    timeZone: "Asia/Shanghai",
    currentBusinessDate: dates.today,
    expectedThroughDate: dates.yesterday,
    checkedAt: now.toISOString(),
    coverage: {
      startDate: freshness.startDate,
      cutoffDate: freshness.cutoffDate,
      coveredDayCount,
      spanDayCount: freshness.spanDayCount,
      actualCoveredDayCount: freshness.actualCoveredDayCount,
      missingDayCount: freshness.missingDayCount,
      hasInternalGaps,
      shopCoverage: freshness.shopCoverage,
      shopCoverageTruncated: freshness.shopCoverageTruncated,
      lagDaysToCurrentBusinessDate: lagDays,
      throughYesterday: freshness.cutoffDate !== null && freshness.cutoffDate >= dates.yesterday,
    },
    latestBatch: freshness.latestBatch,
  };
}
