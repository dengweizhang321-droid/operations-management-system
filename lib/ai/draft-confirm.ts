/** Waits for confirming an action draft. A dispatch writes the DingTalk sheet row by row, so each
 *  layer waits longer than the one behind it. */
export const ACTION_CONFIRM_RELAY_TIMEOUT_MS = 150_000;
export const ACTION_CONFIRM_TIMEOUT_MS = 160_000;

/** What to tell the user when a confirm did not succeed; a status of null means no response arrived. */
export function confirmFailureText(status: number | null, data: unknown, confirmCode?: string): string {
  const error = data && typeof data === "object" && "error" in data ? String((data as { error?: unknown }).error ?? "") : "";
  if (status !== null && status < 500) return error || "确认执行失败";
  // Timeout, disconnect or gateway error: the action may well be running.
  if (error.includes("不确定")) return error;
  const ask = confirmCode ? `，或在钉钉回复“确认 ${confirmCode}”查询` : "";
  return `已提交，结果还没返回。请不要重新生成草稿；可稍后查看草稿记录${ask}。`;
}

/** What a confirmed batch left undone, or "" when everything succeeded: a 2xx alone does not say so. */
export function confirmPartialText(data: unknown): string {
  const record = (value: unknown) => (value && typeof value === "object" ? value as Record<string, unknown> : {});
  const result = record(record(record(record(data).item).receipt).result);
  const failures = (Array.isArray(result.failures) ? result.failures : []).map(record);
  if (!failures.length) {
    const missed = record(record(data).item).shortfall;
    return typeof missed === "string" && missed ? `没有全部成功：${missed}。请核对后再决定是否补做。` : "";
  }
  const done = result.updatedCount ?? result.syncedCount ?? 0;
  const lines = failures.map((item) => {
    const name = String(item.name || item.planId || "未知条目");
    return `${name}：${item.outcome === "unknown" ? "结果不确定，请先核对。" : ""}${String(item.error || "未知原因")}`;
  });
  return `只完成了一部分：已更新 ${String(done)} 条，失败 ${failures.length} 条。\n${lines.join("\n")}`;
}
