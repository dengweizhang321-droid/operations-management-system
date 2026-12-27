import type { AppPrincipal } from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_REPLENISHMENT_ARRIVALS_PATH,
} from "@/lib/django/inventory-service";

export type PlanArrivalCalcStatus =
  | "ok" | "waiting_sales" | "lagging" | "stale" | "failed" | "no_baseline" | "not_started" | "not_supported";

/** 为什么是推算：别的计划在等 / 库存先减后增 / 没核算过就完成的计划 / 跨过人工日期。 */
export type PlanArrivalDoubt = "waiting" | "rebound" | "uncounted" | "crosses";

export type PlanArrival = {
  planId: string;
  calcStatus: PlanArrivalCalcStatus;
  plannedQuantity: number;
  receivedQuantity: number | null;
  outstandingQuantity: number | null;
  cancelledQuantity: number;
  source: "estimated" | "manual" | "mixed" | null;
  lastArrivalDate: string | null;
  lastArrivalFrom: string | null;
  recognizedNow: number | null;
  coveredThrough: string | null;
  salesAsOf: string | null;
  orderDateAssumed: boolean;
  unbackedQuantity: number;
  override: {
    kind: "set" | "clear" | "close";  // close：点“完成”时自动记下的
    receivedQuantity: number | null;
    throughDate: string | null;
    actor: string;
    reason: string;
    createdAt: string;
  } | null;
  /** 以下字段由读取接口返回。 */
  uncertain: boolean;
  doubts: PlanArrivalDoubt[];
  maybeMoreQuantity: number;
  dueDate: string | null;
  dueSource: "plan" | "cycle" | null;
  leadDays: number | null;
  leadSetAt: string | null;
  graceUntil: string | null;
  progress: "arrived" | "waiting" | "late" | "overdue" | null;
  lateDays: number | null;
  evidence: {
    createdBy: string | null;
    createdAt: string | null;
    updatedAt: string | null;
    orderDate: string | null;
    buyer: string | null;
    supplier: string | null;
    dingtalkSyncedAt: string | null;
    dingtalkSyncedBy: string | null;
    groupNotifiedAt: string | null;
    groupName: string | null;
    groupNotifiedBy: string | null;
    cancelledBy: string | null;
    cancelledAt: string | null;
    cancelReason: string | null;
    receivedAtCancel: number | null;
  };
};

export type PlanArrivalSummary = {
  started: boolean;
  productCount: number;
  calculatedCount: number;
  failedProducts: string[];
  laggingCount: number;
  outdatedCount: number;
  coveredThrough: string | null;
  salesAsOf: string | null;
};

export type PlanArrivalSegment = {
  segmentStart: string;
  segmentEnd: string;
  status: "ok" | "waiting_sales";
  openingQuantity: number;
  closingQuantity: number;
  outboundQuantity: number;
  rawQuantity: number;
  receivedQuantity: number;
  planQuantity: number;
  basis: "only" | "matched" | "order" | "overdue" | "manual" | "manual_offset" | null;
  uncertain: boolean;
  doubts: PlanArrivalDoubt[];
  others: Array<{ planId: string; orderDate: string | null; quantity: number; maybe: boolean }>;
  unallocatedQuantity: number;
};

export type PlanTimelineEntry = {
  at: string;
  action: string;
  actor: string;
  reason: string;
  fromStatus?: string;
  toStatus?: string;
  plannedBefore?: number | null;
  plannedAfter?: number | null;
  receivedBefore?: number | null;
  receivedQuantity?: number | null;
  detail?: Record<string, unknown> | null;
};

export type PlanArrivalDetail = {
  arrival: PlanArrival;
  latestStockIn: number | null;
  segments: PlanArrivalSegment[];
  timeline: PlanTimelineEntry[];
};

type RecalculateResult = { nextCursor?: string | null; skipped?: string; failed?: unknown[] };

const REFRESH_TIME_LIMIT_MS = 60_000;

/**
 * 库存或销售导入成功后重算到货。失败和超时只记日志：它不能改变导入接口的返回，
 * 导入脚本会核对返回结构。没点过“开始计算”时后端直接跳过。
 */
export async function refreshPlanArrivals(
  principal: AppPrincipal,
  service: Pick<ReturnType<typeof createDjangoInventoryService>, "requestJson"> = createDjangoInventoryService(),
): Promise<void> {
  const deadline = Date.now() + REFRESH_TIME_LIMIT_MS;
  let cursor = "";
  try {
    do {
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error("到货核销重算超过时间上限");
      const result = await service.requestJson<RecalculateResult>(
        principal,
        {
          method: "POST",
          path: INVENTORY_REPLENISHMENT_ARRIVALS_PATH,
          service: "writer",
          payload: { action: "recalculate", scope: "all", ...(cursor ? { cursor } : {}) },
        },
        { signal: AbortSignal.timeout(remaining) },
      );
      if (result.data.failed?.length) console.warn("到货核销有货品没算出来", result.data.failed.length);
      cursor = result.data.nextCursor ?? "";
    } while (cursor);
  } catch (error) {
    console.warn("到货核销重算未完成", error instanceof Error ? error.message : error);
  }
}
