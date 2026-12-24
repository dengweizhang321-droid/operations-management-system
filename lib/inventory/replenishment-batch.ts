export type DraftPlanBatchItem = {
  id: string;
  plannedQuantity: number;
  expectedConsumptionDays?: number | null;
  planType?: string;
  department?: string;
  buyer?: string;
  operatorName?: string;
};

export type DraftPlanBatchResult = {
  id: string;
  ok: boolean;
  confirmed: boolean;
  error?: string;
};

export type BatchPlanActionResult = {
  id: string;
  ok: boolean;
  error?: string;
};

export function retainFailedPlanSelections(
  preservedIds: readonly string[],
  results: readonly Pick<BatchPlanActionResult, "id" | "ok">[],
): string[] {
  return [...new Set([
    ...preservedIds,
    ...results.filter((result) => !result.ok).map((result) => result.id),
  ])];
}

export async function cancelReplenishmentPlans<T extends { id: string }>(
  plans: readonly T[],
  cancelPlan: (plan: T) => Promise<void>,
  shouldStop: (message: string) => boolean,
): Promise<BatchPlanActionResult[]> {
  const results: BatchPlanActionResult[] = [];
  for (let index = 0; index < plans.length; index += 1) {
    const plan = plans[index]!;
    try {
      await cancelPlan(plan);
      results.push({ id: plan.id, ok: true });
    } catch (error) {
      const message = error instanceof Error ? error.message : "删除失败";
      results.push({ id: plan.id, ok: false, error: message });
      if (shouldStop(message)) {
        for (const remaining of plans.slice(index + 1)) {
          results.push({
            id: remaining.id,
            ok: false,
            error: `批量删除已停止：${message}`,
          });
        }
        break;
      }
    }
  }
  return results;
}

export async function confirmAndSyncDraftPlans<T extends DraftPlanBatchItem>(
  plans: readonly T[],
  confirmPlan: (plan: T) => Promise<void>,
  syncPlan: (plan: T) => Promise<void>,
  shouldStop: (message: string) => boolean,
): Promise<DraftPlanBatchResult[]> {
  const results: DraftPlanBatchResult[] = [];
  for (let index = 0; index < plans.length; index += 1) {
    const plan = plans[index]!;
    let confirmed = false;
    try {
      await confirmPlan(plan);
      confirmed = true;
      await syncPlan(plan);
      results.push({ id: plan.id, ok: true, confirmed: true });
    } catch (error) {
      const message = error instanceof Error ? error.message : "处理失败";
      results.push({ id: plan.id, ok: false, confirmed, error: message });
      if (shouldStop(message)) {
        for (const remaining of plans.slice(index + 1)) {
          results.push({
            id: remaining.id,
            ok: false,
            confirmed: false,
            error: `批量处理已停止：${message}`,
          });
        }
        break;
      }
    }
  }
  return results;
}
