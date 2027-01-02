import type { ChainTodayItem } from "./chain-status";

export const AUTOIMPORT_SOURCE_LABELS: Record<string, string> = {
  products: "货品主数据",
  inventory: "分仓库存",
  inventory_age: "库龄",
  sales: "销售明细",
  combos: "组合装",
  shop_goods: "网店商品下载",
  flow: "库存流水",
  shop_products: "店铺商品",
  realtime_inventory: "C仓实时库存",
  warehouse_inventory: "天猫实仓良品库存",
  supply_chain_inventory: "京东自营供应链库存",
  purchase_orders: "VC 采购订单明细",
  reconciliation: "VC 自营对账列表",
  enterprise_sales: "商智企业购",
  vc_product_master: "VC 自营商品主档",
  inventory_snapshot: "T-1库存快照",
  rolling_window: "滚动30天会话+LOG",
  product_master: "商品主数据",
  sku_assets: "SKU 主图与属性",
  sku_daily: "SKU 分天",
  spu_daily: "SPU 分天",
  trade_overview: "商智交易概况",
  traffic_source: "商智流量来源",
  search_words: "商智搜索词分析",
  cs_manager: "客服管家（接待/促成/推荐）",
  rank_locate: "商智排名定位",
  hot_keywords: "商智热门关键词",
  commercial_water_purifier: "商用净水设备",
  commercial_water_boiler_milk_foamer: "商用开水器蒸气奶泡机",
  commercial_cooking_machine: "商用炒菜机",
  commercial_meat_cutter: "商用绞肉机切肉机切片机",
  commercial_vegetable_cutter: "商用切菜机",
  commercial_dishwasher: "商用洗碗机",
  commercial_grinder_pulverizer: "商用磨粉机粉碎机",
  daily_gap: "推广缺失日补齐",
  product_daily: "生意参谋商品日",
  promotion_daily: "阿里妈妈推广日",
  promotion_keyword: "阿里妈妈关键词报表",
};

export const BUSINESS_STATE_LABELS: Record<string, string> = {
  verified: "已验真",
  no_new_needed: "无缺口/未到期",
  partial: "部分完成",
  gap_remaining: "有缺口/待补",
  not_started: "未开始",
  failed: "失败",
  unknown: "未知",
};

/** Label for one source's result. These stages count as done for the day although days are still
 * missing (not published yet, refused by JD, or the daily backfill round is used up), so they must
 * not read as 已验真; a later backfill fetches the rest. */
export function sourceResultStateLabel(businessState: string | undefined, evidenceSource?: string) {
  if (evidenceSource === "aux_empty_stopped") return "平台当日无数据（连续2次空返，已止损停重试）";
  if (evidenceSource === "not_ready") return "京东尚未出数（次日补采）";
  if (evidenceSource === "throttled") return "京东限流（次日补采）";
  if (evidenceSource === "no_permission") return "子账号无权限（需主账号开通）";
  if (evidenceSource === "history_daily_quota") return "今日已补（余下次日再补）";
  if (evidenceSource === "old_days_unavailable") return "更早日期未取到（次日再试）";
  return BUSINESS_STATE_LABELS[businessState || "not_started"] || businessState || "未开始";
}

export const TRIGGER_SOURCE_LABELS: Record<string, string> = {
  schedule: "定时调度",
  manual: "手动执行",
  backfill: "历史补采",
  retry: "重试",
};

export type AutoimportSummaryBucket =
  | "all"
  | "completed"
  | "active"
  | "partial"
  | "needs_human"
  | "failed"
  | "not_due"
  | "disabled";

export type AutoimportVisualStatus = {
  bucket: Exclude<AutoimportSummaryBucket, "all">;
  label: string;
  tone: "success" | "pending" | "warning" | "danger" | "neutral";
};

export function sourceLabel(key: string): string {
  return AUTOIMPORT_SOURCE_LABELS[key] || key;
}

export function missingSourceLabels(item?: ChainTodayItem): string[] {
  if (!item) return [];
  if (item.sourceSummary && Array.isArray(item.sourceSummary.missing)) {
    return item.sourceSummary.missing.map(sourceLabel);
  }
  if (Array.isArray(item.sourceResults)) {
    return item.sourceResults
      .filter((s) => s.importStatus !== "succeeded" && s.businessState !== "verified")
      .map((s) => sourceLabel(s.source));
  }
  return [];
}

export function browserGroupClass(group?: string | null): string {
  if (group === "jd") return "is-jd";
  if (group === "jackyun") return "is-jackyun";
  return "is-tmall";
}

export function browserGroupLabel(group?: string | null): string {
  if (!group) return "未分组";
  if (group === "warehouse") return "组: 天猫入仓 · 共用执行槽";
  if (group === "jd") return "组: jd · 串行(legacy)";
  if (group === "jackyun") return "组: jackyun · legacy槽";
  return `组: ${group} · 独立并行`;
}

export function matchesBrowserGroupFilter(group: string | null | undefined, filterValue: string): boolean {
  if (!filterValue || filterValue === "全部") return true;
  if (!group) return false;
  if (filterValue === "tmall") return group.startsWith("tmall-");
  return group === filterValue;
}

export function isAbnormalBucket(bucket: AutoimportVisualStatus["bucket"]): boolean {
  return bucket === "needs_human" || bucket === "failed" || bucket === "partial";
}

/** Today's rule status: the buckets the backend's requeue() accepts. */
export function canRequeueBucket(bucket: AutoimportVisualStatus["bucket"]): boolean {
  return bucket === "needs_human" || bucket === "failed" || bucket === "partial";
}

/** A queued task with a start time ahead is waiting, not about to be claimed. Tasks are only claimed
 * on their own day, so a start time on a later day means it will not run again today. */
export function queuedStatus(notBeforeAt?: string | null, now = Date.now()): AutoimportVisualStatus {
  const at = notBeforeAt ? Date.parse(notBeforeAt) : Number.NaN;
  if (!(at > now)) return { bucket: "active", label: "排队待认领", tone: "pending" };
  const day = (ms: number) => new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit" }).format(ms);
  if (day(at) !== day(now)) return { bucket: "active", label: "今日已停", tone: "neutral" };
  const time = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit" }).format(at);
  return { bucket: "active", label: `等待中 · ${time} 后执行`, tone: "pending" };
}

/** maxAttempts null = no daily limit. */
type RetryLimit = number | null | undefined;

function retriesExhausted(attempts: number | undefined, maxAttempts: RetryLimit): boolean {
  return typeof maxAttempts === "number" && attempts !== undefined && attempts >= maxAttempts;
}

export function retryLimitLabel(maxAttempts: RetryLimit): string {
  return typeof maxAttempts === "number" ? `≤${maxAttempts}次` : "不限次数";
}

/** "3/6", or just "3" when there is no daily limit. */
export function attemptProgressLabel(attempts: number, maxAttempts: RetryLimit): string {
  return typeof maxAttempts === "number" ? `${attempts}/${maxAttempts}` : String(attempts);
}

function partialStatus(attempts: number | undefined, maxAttempts: RetryLimit): AutoimportVisualStatus {
  const exhausted = retriesExhausted(attempts, maxAttempts);
  return { bucket: "partial", label: exhausted ? "部分完成 · 重试已满" : "部分完成 · 待重试", tone: "warning" };
}

export function classifyChainItem(item?: ChainTodayItem, maxAttemptsFallback: RetryLimit = 6): AutoimportVisualStatus {
  if (!item) return { bucket: "not_due", label: "状态待核实", tone: "neutral" };
  const maxAttempts = item.maxAttempts === undefined ? maxAttemptsFallback : item.maxAttempts;
  if (item.active === false) return { bucket: "disabled", label: "已停用", tone: "neutral" };
  if (item.needsHuman || item.overallStatus === "needs_human") {
    return { bucket: "needs_human", label: "需人工介入", tone: "danger" };
  }
  if (item.state === "running" || item.overallStatus === "running") {
    return { bucket: "active", label: "执行中", tone: "pending" };
  }
  if (item.state === "pending" || item.overallStatus === "pending_claim" || item.overallStatus === "queued") {
    return queuedStatus(item.notBeforeAt);
  }
  if (item.auxEmptyStopped || item.completionTier === "partial_aux_empty" || item.finalOutcome === "partial_aux_empty") {
    return { bucket: "partial", label: "部分完成 · 辅源空返已止损", tone: "warning" };
  }
  if (item.state === "partial" || item.partial || item.completionTier === "partial") {
    return partialStatus(item.attemptCount, maxAttempts);
  }
  if (item.state === "completed") {
    return { bucket: "completed", label: "完整完成", tone: "success" };
  }
  if (item.state === "failed" || item.overallStatus === "failed" || item.overallStatus === "result_unknown") {
    const exhausted = retriesExhausted(item.attemptCount ?? 0, maxAttempts);
    return { bucket: "failed", label: exhausted ? "失败 · 重试已满" : "失败 · 待重试", tone: "danger" };
  }
  if (item.state === "no_record") {
    return { bucket: "not_due", label: "未到点", tone: "neutral" };
  }
  return { bucket: "not_due", label: "状态待核实", tone: "neutral" };
}

/** The 历史补采 task fills a few days per hour by design; days still missing are its
 * remaining work, not a failure. A day that really failed carries its own code. */
export function isHistoryBackfillOngoing(run: { triggerSource: string; overallStatus: string; finalOutcome?: string | null; lastErrorClass?: string }): boolean {
  return run.triggerSource === "backfill" && run.overallStatus === "finished" && run.finalOutcome === "partial"
    && /_HISTORY_GAP_REMAINING$/.test(run.lastErrorClass ?? "");
}

export const HISTORY_BACKFILL_STATUS: AutoimportVisualStatus = { bucket: "active", label: "补缺中", tone: "pending" };

export function classifyLogicalRunStatus(
  overallStatus: string,
  finalOutcome?: string | null,
  countedAttempts?: number,
  maxAttempts?: RetryLimit,
  notBeforeAt?: string | null,
): AutoimportVisualStatus {
  if (overallStatus === "needs_human") return { bucket: "needs_human", label: "需人工介入", tone: "danger" };
  if (overallStatus === "running") return { bucket: "active", label: "执行中", tone: "pending" };
  if (overallStatus === "pending_claim" || overallStatus === "queued") return queuedStatus(notBeforeAt);
  if (overallStatus === "finished" && finalOutcome === "partial_aux_empty") {
    return { bucket: "partial", label: "部分完成 · 辅源空返已止损", tone: "warning" };
  }
  if (overallStatus === "finished" && finalOutcome === "partial") return partialStatus(countedAttempts, maxAttempts);
  if (overallStatus === "finished") return { bucket: "completed", label: "完整完成", tone: "success" };
  if (overallStatus === "failed" || overallStatus === "result_unknown") {
    const exhausted = retriesExhausted(countedAttempts, maxAttempts);
    return { bucket: "failed", label: exhausted ? "失败 · 重试已满" : "失败", tone: "danger" };
  }
  return { bucket: "not_due", label: overallStatus || "未知", tone: "neutral" };
}

export function phaseTone(status?: string | null): "ok" | "fail" | "run" | "" {
  if (status === "succeeded") return "ok";
  if (status === "failed") return "fail";
  if (status === "running") return "run";
  return "";
}

export function shortRunId(id?: string | null): string {
  if (!id) return "—";
  return id.length > 18 ? `${id.slice(0, 18)}…` : id;
}

export function shanghaiIsoDate(offsetDays = 0, now = new Date()): string {
  const shifted = new Date(now.getTime() + offsetDays * 86_400_000);
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(shifted);
}

export type AutoimportTrialState = {
  date: string;
  trialRuleKeys: string[];
  trialPausedRules: string[];
};

export function isTrialRule(
  rule: { trial?: boolean | null; ruleKey?: string | null },
  trialRuleKeys?: ReadonlySet<string>,
): boolean {
  return Boolean(rule.trial || (rule.ruleKey && trialRuleKeys?.has(rule.ruleKey)));
}

export function isTrialPausedToday(
  ruleKey: string | null | undefined,
  pausedRuleKeys?: ReadonlySet<string>,
): boolean {
  return Boolean(ruleKey && pausedRuleKeys?.has(ruleKey));
}

export function trialBadgeLabel(pausedToday: boolean): string {
  return pausedToday ? "今日已停试" : "试用中";
}

export function canPauseTrialToday(
  isTrial: boolean,
  pausedToday: boolean,
  canOperate: boolean,
): boolean {
  return canOperate && isTrial && !pausedToday;
}
