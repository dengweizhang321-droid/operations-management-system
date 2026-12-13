export type ChainSuccessCounts = { recordedDays: number; firstSuccess: number; firstTotal: number; finalSuccess: number; finalTotal: number };
export type ChainSuccessItem = ChainSuccessCounts & { workflowId: string };
export type ChainSuccessResponse = {
  days: number; dateFrom: string; dateTo: string; recordedFrom: string | null;
  timezone: "Asia/Shanghai"; checkedAt: string; items: ChainSuccessItem[];
};

const isCount = (value: unknown): value is number => typeof value === "number" && Number.isInteger(value) && value >= 0;

export function validateChainSuccess(value: ChainSuccessResponse | null): value is ChainSuccessResponse {
  return Boolean(value && value.days === 30 && /^\d{4}-\d{2}-\d{2}$/.test(value.dateFrom) && /^\d{4}-\d{2}-\d{2}$/.test(value.dateTo)
    && (value.recordedFrom === null || /^\d{4}-\d{2}-\d{2}$/.test(value.recordedFrom))
    && Array.isArray(value.items) && value.items.length <= 64
    && new Set(value.items.map((item) => item.workflowId)).size === value.items.length
    && value.items.every((item) => typeof item.workflowId === "string"
      && [item.recordedDays, item.firstSuccess, item.firstTotal, item.finalSuccess, item.finalTotal].every(isCount)
      && item.firstSuccess <= item.firstTotal && item.finalSuccess <= item.finalTotal));
}

export function sumChainSuccess(items: ReadonlyArray<ChainSuccessCounts | undefined>): ChainSuccessCounts {
  const total = { recordedDays: 0, firstSuccess: 0, firstTotal: 0, finalSuccess: 0, finalTotal: 0 };
  for (const item of items) {
    if (!item) continue;
    for (const key of Object.keys(total) as Array<keyof ChainSuccessCounts>) total[key] += item[key];
  }
  return total;
}

/** Whole percent; 100% and 0% are only shown when they are exact. "—" without any record. */
export function successRateLabel(success: number, total: number): string {
  if (total <= 0) return "—";
  if (success === total) return "100%";
  if (success === 0) return "0%";
  return `${Math.min(99, Math.max(1, Math.round((success / total) * 100)))}%`;
}

export function successRateTone(success: number, total: number): "" | "is-success" | "is-warning" | "is-danger" {
  if (total <= 0) return "";
  const rate = success / total;
  return rate >= 0.9 ? "is-success" : rate >= 0.7 ? "is-warning" : "is-danger";
}
