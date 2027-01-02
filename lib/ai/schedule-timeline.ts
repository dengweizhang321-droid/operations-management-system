import rawCatalog from "../imports/chain-catalog.generated.json";
import { isCurrentChainDay, type ChainTodayItem, type ChainTodayResponse } from "../imports/chain-status";

export type WeekdayNumber = 1 | 2 | 3 | 4 | 5 | 6 | 7;
export type TimelineRangeMode = "peak" | "full";
export type TimelineLaneKey = "collector" | "broadcast" | "personal";
export type TimelineSeverity = "danger" | "warning";
export type TimelineConflictKind =
  | "dependency_overlap"
  | "dependency_tight"
  | "broadcast_same_slot";

export type TimelineScheduleInput = {
  id: string;
  name: string;
  prompt?: string;
  cadence: "daily" | "weekly" | "monthly";
  hour: number;
  minute: number;
  day: number;
  executionMode: string;
  deliveryChannel?: "dingtalk" | "ai_chat" | "both";
  contentType?: "text" | "screenshot" | "report_file";
  sourceRef?: string;
  targetType: "group" | "person";
  targetId: string;
  senderId: string;
  enabled: boolean;
  nextRunAt?: string | null;
  lastRunAt?: string | null;
};

export type TimelineGroupInput = {
  id: string;
  name: string;
  enabled: boolean;
};

export type ShanghaiNowInfo = {
  dateKey: string;
  weekday: WeekdayNumber;
  weekdayLabel: string;
  hour: number;
  minute: number;
  minuteOfDay: number;
  timeLabel: string;
};

export type CollectorRuleDetail = {
  ruleKey: string;
  workflowId: string;
  name: string;
  accountKey: string;
  browserGroup: string;
  scheduleAt: string;
  scheduledStartMin: number;
  scheduledEndMin: number;
  estimatedMinutes: number;
  active: boolean;
  activeSource: "live" | "static_fallback";
  state: string | null;
  partial: boolean;
  needsHuman: boolean;
  completedToday: boolean;
  actualStartedAt: string | null;
  actualFinishedAt: string | null;
  actualStartMin: number | null;
  actualEndMin: number | null;
  actualDurationMin: number | null;
  visualActualEndMin: number | null;
  sources: string[];
};

export type CollectorBlockItem = {
  id: string;
  lane: "collector";
  canonicalChainKey: string;
  catalogChainKey: string;
  label: string;
  platform: string;
  enabled: boolean;
  activeRuleCount: number;
  totalRuleCount: number;
  startMin: number;
  endMin: number;
  displayStartMin: number;
  displayEndMin: number;
  scheduledStartMin: number;
  scheduledEndMin: number;
  effectiveEndMin: number;
  hasLiveActualRange: boolean;
  allActiveActualComplete: boolean;
  actualStartMin: number | null;
  actualEndMin: number | null;
  timeLabel: string;
  scheduleRangeLabel: string;
  actualRangeLabel: string | null;
  stateSummary: string;
  slotNote: string;
  rules: CollectorRuleDetail[];
};

export type ScheduleTimelineItem = {
  id: string;
  lane: "broadcast" | "personal";
  schedule: TimelineScheduleInput;
  label: string;
  shortLabel: string;
  enabled: boolean;
  startMin: number;
  endMin: number;
  visualStartMin: number;
  visualEndMin: number;
  alignEnd: boolean;
  timeLabel: string;
  cadenceLabel: string;
  cadenceTag: string;
  deliveryChannel: "dingtalk" | "ai_chat" | "both";
  targetLabel: string;
  dependencyChainKeys: string[];
  dependencyLabels: string[];
  completenessDeadlineMin: number | null;
  completenessNote: string | null;
  worstSeverity: "none" | TimelineSeverity;
};

export type PositionedTimelineItem<T> = T & {
  row: number;
};

export type TimelineConflict = {
  id: string;
  severity: TimelineSeverity;
  kind: TimelineConflictKind;
  title: string;
  detail: string;
  suggestedTimeLabel: string | null;
  scheduleIds: string[];
  chainKeys: string[];
  sameDestination?: boolean;
  bufferMinutes?: number;
};

export type OutOfRangeTimelineItem = {
  id: string;
  lane: TimelineLaneKey;
  label: string;
  timeLabel: string;
  minuteOfDay: number;
  enabled: boolean;
};

export type WeeklyDayOverview = {
  weekday: WeekdayNumber;
  label: string;
  isToday: boolean;
  activeCollectorCount: number;
  broadcastItems: ScheduleTimelineItem[];
  dangerCount: number;
  warningCount: number;
  conflicts: TimelineConflict[];
};

export type MonthlyScheduleItem = {
  id: string;
  name: string;
  day: number;
  timeLabel: string;
  enabled: boolean;
  lane: "broadcast" | "personal";
  targetLabel: string;
  schedule: TimelineScheduleInput;
};

export type ScheduleTimelineModel = {
  now: ShanghaiNowInfo;
  selectedWeekday: WeekdayNumber;
  rangeMode: TimelineRangeMode;
  rangeStartMin: number;
  rangeEndMin: number;
  trackMinWidthPx: number;
  includeDisabled: boolean;
  liveStatusAvailable: boolean;
  collectorBlocks: CollectorBlockItem[];
  visibleCollectorBlocks: CollectorBlockItem[];
  visibleBroadcastItems: ScheduleTimelineItem[];
  visiblePersonalItems: ScheduleTimelineItem[];
  collectorRows: { items: PositionedTimelineItem<CollectorBlockItem>[]; rowCount: number };
  broadcastRows: { items: PositionedTimelineItem<ScheduleTimelineItem>[]; rowCount: number };
  personalRows: { items: PositionedTimelineItem<ScheduleTimelineItem>[]; rowCount: number };
  outOfRangeItems: OutOfRangeTimelineItem[];
  conflicts: TimelineConflict[];
  dangerCount: number;
  warningCount: number;
  weeklyDays: WeeklyDayOverview[];
  monthlySchedules: MonthlyScheduleItem[];
  totalActiveCollectors: number;
  totalConfiguredCollectors: number;
  totalEnabledSchedules: number;
  totalSchedules: number;
};

export type BuildScheduleTimelineOptions = {
  schedules: readonly TimelineScheduleInput[];
  groups?: readonly TimelineGroupInput[];
  chainStatus?: ChainTodayResponse | null;
  selectedWeekday?: WeekdayNumber;
  rangeMode?: TimelineRangeMode;
  includeDisabled?: boolean;
  now?: Date | string | number;
};

export const TIMELINE_PEAK_RANGE = { startMin: 8 * 60, endMin: 15 * 60 } as const;
export const TIMELINE_FULL_RANGE = { startMin: 0, endMin: 24 * 60 } as const;
export const TIMELINE_TRACK_MIN_WIDTH: Readonly<Record<TimelineRangeMode, number>> = {
  peak: 760,
  full: 1020,
};
export const TIMELINE_PILL_MAX_PX = 240;
export const TIMELINE_PILL_MIN_PX = 92;
export const TIMELINE_BAR_MIN_PX = 72;
export const TIMELINE_ALIGN_END_PCT: Readonly<Record<TimelineRangeMode, number>> = {
  peak: 66,
  full: 74,
};
export const DEPENDENCY_BUFFER_MINUTES = 15;
export const SAME_SLOT_THRESHOLD_MINUTES = 5;

const WEEKDAY_LABELS: Readonly<Record<WeekdayNumber, string>> = {
  1: "周一",
  2: "周二",
  3: "周三",
  4: "周四",
  5: "周五",
  6: "周六",
  7: "周日",
};

const SHORT_EN_WEEKDAY_TO_NUM: Readonly<Record<string, WeekdayNumber>> = {
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
  Sun: 7,
};

/**
 * Dependency mapping aligned with real backend data readers:
 * - guangdong_monitor reads Jackyun InventoryStockLine / InventoryAgeLine / SalesOrderLine.
 * - inventory_replenishment_summary reads Jackyun, JD self-operated, and Tmall warehouse stock.
 * - jzt_daily_patrol reads JD customer service, JD products, and JD promotion.
 * - netshop_weekly_report reads JD customer service, JD products, JD promotion, and Tmall daily.
 * - shop_followup reads Jackyun, JD products, JD market, JD promotion, and Tmall daily.
 * - ops_daily_gap_reconcile audits all 9 chains (inactive chains are ignored automatically).
 */
export const BROADCAST_DEPENDENCY_CHAINS: Readonly<Record<string, readonly string[]>> = {
  ops_jackyun_link_check: ["jackyun"],
  inventory_replenishment_summary: ["jackyun", "jd_self_operated", "tmall_warehouse"],
  guangdong_monitor: ["jackyun"],
  market_benchmark_sentinel: ["jd_market"],
  jzt_daily_patrol: ["jd_customer_service", "jd_products", "jd_promotion"],
  cs_weekly_insights: ["jd_customer_service"],
  daily_sales_report: ["jackyun", "jd_products", "jd_promotion", "tmall_daily"],
  netshop_weekly_report: ["jd_customer_service", "jd_products", "jd_promotion", "tmall_daily"],
  ops_daily_gap_reconcile: [
    "jackyun",
    "tmall_warehouse",
    "jd_self_operated",
    "jd_logistics",
    "jd_customer_service",
    "jd_products",
    "jd_market",
    "jd_promotion",
    "tmall_daily",
  ],
  shop_followup: ["jackyun", "jd_products", "jd_market", "jd_promotion", "tmall_daily"],
};

/**
 * Modes with built-in waiting_completeness auto-recheck loops and hard fallback deadlines.
 */
export const BROADCAST_COMPLETENESS_DEADLINE_MIN: Readonly<Record<string, number>> = {
  daily_sales_report: 12 * 60 + 30,
};

const DEFAULT_CHAIN_ESTIMATED_MINUTES: Readonly<Record<string, number>> = {
  jackyun: 15,
  jd_self_operated: 10,
  jd_logistics: 10,
  jd_customer_service: 15,
  jd_products: 15,
  jd_market: 10,
  jd_promotion: 10,
  tmall_daily: 12,
  tmall_warehouse: 10,
};

const CHAIN_DISPLAY_ORDER: readonly string[] = [
  "jackyun",
  "tmall_warehouse",
  "jd_self_operated",
  "jd_logistics",
  "jd_customer_service",
  "jd_products",
  "jd_market",
  "jd_promotion",
  "tmall_daily",
];

const STATIC_DISABLED_RULE_KEYS = new Set<string>(["tmall-warehouse-daily"]);
const PRIVATE_PERSONAL_MODES = new Set<string>(["daily_work_trace", "dingtalk_mention_archive"]);

type CatalogChain = {
  key: string;
  backendChain?: string;
  label: string;
  platform: string;
  slotNote?: string;
};

type CatalogRule = {
  chainKey: string;
  backendChain?: string;
  ruleKey: string;
  accountKey: string;
  browserGroup: string;
  workflowId: string;
  name: string;
  scheduleAt: string;
  sources?: string[];
};

const CATALOG_CHAINS = (rawCatalog.chains ?? []) as CatalogChain[];
const CATALOG_RULES = (rawCatalog.rules ?? []) as CatalogRule[];

const CHAIN_META_BY_KEY = new Map<string, CatalogChain>(
  CATALOG_CHAINS.map((chain) => [chain.key, chain]),
);

const SHANGHAI_PARTS_FORMATTER = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  weekday: "short",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

function toDate(value: Date | string | number): Date | null {
  if (value instanceof Date) {
    return Number.isFinite(value.getTime()) ? value : null;
  }
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) ? parsed : null;
}

function getShanghaiParts(input: Date | string | number): ShanghaiNowInfo | null {
  const date = toDate(input);
  if (!date) return null;
  const parts = SHANGHAI_PARTS_FORMATTER.formatToParts(date);
  const pick = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? "";
  const year = pick("year");
  const month = pick("month");
  const day = pick("day");
  const rawHour = Number(pick("hour"));
  const hour = rawHour === 24 ? 0 : rawHour;
  const minute = Number(pick("minute"));
  const weekday = SHORT_EN_WEEKDAY_TO_NUM[pick("weekday")] ?? 1;
  const minuteOfDay = Math.max(0, Math.min(1439, hour * 60 + minute));
  return {
    dateKey: `${year}-${month}-${day}`,
    weekday,
    weekdayLabel: WEEKDAY_LABELS[weekday],
    hour,
    minute,
    minuteOfDay,
    timeLabel: formatMinuteOfDay(minuteOfDay),
  };
}

export function getShanghaiNowInfo(now: Date | string | number = new Date()): ShanghaiNowInfo {
  return (
    getShanghaiParts(now) ?? {
      dateKey: "1970-01-01",
      weekday: 1,
      weekdayLabel: WEEKDAY_LABELS[1],
      hour: 0,
      minute: 0,
      minuteOfDay: 0,
      timeLabel: "00:00",
    }
  );
}

export function formatMinuteOfDay(minute: number): string {
  if (!Number.isFinite(minute)) return "—";
  const rounded = Math.round(minute);
  if (rounded === 1440) return "24:00";
  const normalized = ((rounded % 1440) + 1440) % 1440;
  const hh = Math.floor(normalized / 60);
  const mm = normalized % 60;
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

export function formatSuggestedTime(minute: number): string {
  if (!Number.isFinite(minute)) return "—";
  const rounded = Math.round(minute);
  if (rounded >= 1440) {
    return `次日 ${formatMinuteOfDay(rounded - 1440)}`;
  }
  return formatMinuteOfDay(rounded);
}

function parseScheduleAt(scheduleAt: string): number {
  const match = /^(\d{1,2}):(\d{2})$/.exec(scheduleAt.trim());
  if (!match) return 0;
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  if (!Number.isFinite(hour) || !Number.isFinite(minute)) return 0;
  return Math.max(0, Math.min(1439, hour * 60 + minute));
}

export function canonicalDependencyChainKey(chainKey: string, backendChain?: string): string {
  if (chainKey === "jackyun" || backendChain === "jackyun_daily") return "jackyun";
  if (backendChain) return backendChain;
  if (chainKey === "jd") return "jd_products";
  if (chainKey === "tmall") return "tmall_daily";
  return chainKey;
}

function defaultEstimatedMinutes(canonicalKey: string): number {
  return DEFAULT_CHAIN_ESTIMATED_MINUTES[canonicalKey] ?? 10;
}

function collectorBlockLabel(canonicalKey: string, ruleCount: number, fallbackLabel: string): string {
  const suffix = ruleCount > 1 ? `（${ruleCount} 店）` : "";
  switch (canonicalKey) {
    case "jackyun":
      return "吉客云 ERP";
    case "tmall_warehouse":
      return "天猫入仓";
    case "jd_self_operated":
      return "京东自营入仓";
    case "jd_logistics":
      return "京东入仓库存";
    case "jd_customer_service":
      return `京东客服${suffix}`;
    case "jd_products":
      return `京东商智${suffix}`;
    case "jd_market":
      return "京东市场榜单";
    case "jd_promotion":
      return `京准通推广${suffix}`;
    case "tmall_daily":
      return `天猫每日采集${suffix}`;
    default:
      return `${fallbackLabel}${suffix}`;
  }
}

export function dependencyChainShortLabel(canonicalKey: string): string {
  switch (canonicalKey) {
    case "jackyun":
      return "吉客云 ERP";
    case "tmall_warehouse":
      return "天猫入仓";
    case "jd_self_operated":
      return "京东自营入仓";
    case "jd_logistics":
      return "京东入仓库存";
    case "jd_customer_service":
      return "京东客服";
    case "jd_products":
      return "京东商智";
    case "jd_market":
      return "京东市场榜单";
    case "jd_promotion":
      return "京准通推广";
    case "tmall_daily":
      return "天猫每日采集";
    default:
      return canonicalKey;
  }
}

function shortenScheduleLabel(name: string): string {
  return name.replace(/^\d{2}:\d{2}\s+/, "").replace(/^周[一二三四五六日]\s+\d{2}:\d{2}\s+/, "").trim() || name;
}

function estimateTextPx(text: string): number {
  let width = 0;
  for (const ch of text) {
    width += ch.charCodeAt(0) > 127 ? 11.2 : 6.4;
  }
  return width;
}

function estimateSchedulePillPx(item: Pick<ScheduleTimelineItem, "shortLabel" | "enabled" | "schedule" | "cadenceTag">): number {
  // Dot (6) + gap (5) + time (34) + gap (5) + label + optional tag + horizontal padding (18) + border (2)
  const labelPx = Math.min(150, estimateTextPx(item.shortLabel));
  const tagText = !item.enabled ? "停用" : item.schedule.cadence === "weekly" ? item.cadenceTag : "";
  const tagPx = tagText ? estimateTextPx(tagText) + 15 : 0;
  return Math.max(TIMELINE_PILL_MIN_PX, Math.min(TIMELINE_PILL_MAX_PX, Math.ceil(68 + labelPx + tagPx)));
}

function isRuleTrulyCompleted(rule: CollectorRuleDetail): boolean {
  return (rule.state === "completed" || rule.completedToday) && !rule.partial && !rule.needsHuman;
}

function summarizeCollectorState(rules: readonly CollectorRuleDetail[], active: boolean): string {
  if (!active) return "已停用";
  const activeRules = rules.filter((rule) => rule.active);
  const needsHumanCount = activeRules.filter((rule) => rule.needsHuman).length;
  const failedCount = activeRules.filter((rule) => rule.state === "failed" && !rule.needsHuman).length;
  const runningCount = activeRules.filter((rule) => rule.state === "running" && !rule.needsHuman).length;
  const partialCount = activeRules.filter((rule) => rule.partial && !rule.needsHuman && rule.state !== "running").length;
  const completedCount = activeRules.filter(isRuleTrulyCompleted).length;
  const hasAnyLiveState = activeRules.some((rule) => rule.state !== null || rule.partial || rule.needsHuman);
  if (!hasAnyLiveState) return "静态计划";
  if (needsHumanCount > 0) return `需人工介入 ${needsHumanCount} · 完成 ${completedCount}/${activeRules.length}`;
  if (failedCount > 0) return `异常 ${failedCount} · 完成 ${completedCount}/${activeRules.length}`;
  if (runningCount > 0) return `执行中 ${runningCount} · 完成 ${completedCount}/${activeRules.length}`;
  if (partialCount > 0) return `部分完成 ${partialCount} · 完成 ${completedCount}/${activeRules.length}`;
  if (completedCount === activeRules.length && activeRules.length > 0) return `今日完成 ${completedCount}/${activeRules.length}`;
  if (completedCount > 0) return `已完成 ${completedCount}/${activeRules.length}`;
  return "待执行";
}

function buildCollectorBlocks(
  chainStatus: ChainTodayResponse | null | undefined,
  nowInfo: ShanghaiNowInfo,
  nowMs: number,
): { blocks: CollectorBlockItem[]; liveStatusAvailable: boolean } {
  const isFreshLivePayload = Boolean(
    chainStatus
    && isCurrentChainDay(chainStatus, nowMs)
    && Array.isArray(chainStatus.items)
    && chainStatus.items.length > 0,
  );
  const liveItems = isFreshLivePayload ? chainStatus!.items : [];
  const liveByWorkflowId = new Map<string, ChainTodayItem>();
  const liveByRuleKey = new Map<string, ChainTodayItem>();
  for (const item of liveItems) {
    if (item.workflowId) liveByWorkflowId.set(item.workflowId, item);
    if (item.ruleKey) liveByRuleKey.set(item.ruleKey, item);
  }
  const liveStatusAvailable = isFreshLivePayload;
  const todayDateKey = nowInfo.dateKey;

  const grouped = new Map<string, { catalogChain: CatalogChain | undefined; rules: CollectorRuleDetail[] }>();

  for (const rule of CATALOG_RULES) {
    const canonicalKey = canonicalDependencyChainKey(rule.chainKey, rule.backendChain);
    const liveItem = liveByWorkflowId.get(rule.workflowId) ?? liveByRuleKey.get(rule.ruleKey);
    const hasLiveActive = typeof liveItem?.active === "boolean";
    const active = hasLiveActive ? Boolean(liveItem.active) : !STATIC_DISABLED_RULE_KEYS.has(rule.ruleKey);
    const scheduledStartMin = parseScheduleAt(rule.scheduleAt);
    const estimatedMinutes = defaultEstimatedMinutes(canonicalKey);
    const scheduledEndMin = scheduledStartMin + estimatedMinutes;

    let actualStartMin: number | null = null;
    let actualEndMin: number | null = null;
    let actualDurationMin: number | null = null;
    let visualActualEndMin: number | null = null;
    let actualStartedAt: string | null = null;
    let actualFinishedAt: string | null = null;

    if (liveItem?.startedAt && liveItem?.finishedAt) {
      const startedDate = toDate(liveItem.startedAt);
      const finishedDate = toDate(liveItem.finishedAt);
      if (startedDate && finishedDate && finishedDate.getTime() >= startedDate.getTime()) {
        const startedParts = getShanghaiParts(startedDate);
        const finishedParts = getShanghaiParts(finishedDate);
        if (startedParts?.dateKey === todayDateKey && finishedParts?.dateKey === todayDateKey) {
          actualStartedAt = liveItem.startedAt;
          actualFinishedAt = liveItem.finishedAt;
          actualStartMin = startedParts.minuteOfDay;
          actualEndMin = finishedParts.minuteOfDay;
          actualDurationMin = Math.round((finishedDate.getTime() - startedDate.getTime()) / 60_000);
          visualActualEndMin = actualStartMin + Math.min(90, Math.max(actualDurationMin, 6));
        }
      }
    }

    const completedAtParts = liveItem?.completedAt ? getShanghaiParts(liveItem.completedAt) : null;
    const completedToday = Boolean(liveItem?.completedToday && completedAtParts?.dateKey === todayDateKey);
    const rawState = liveItem?.state ?? null;
    const isStaleCompleted = rawState === "completed" && !completedToday;
    const effectiveState = isStaleCompleted ? null : rawState;

    const detail: CollectorRuleDetail = {
      ruleKey: rule.ruleKey,
      workflowId: rule.workflowId,
      name: rule.name,
      accountKey: rule.accountKey,
      browserGroup: rule.browserGroup,
      scheduleAt: rule.scheduleAt,
      scheduledStartMin,
      scheduledEndMin,
      estimatedMinutes,
      active,
      activeSource: hasLiveActive ? "live" : "static_fallback",
      state: effectiveState,
      partial: !isStaleCompleted && (Boolean(liveItem?.partial) || effectiveState === "partial"),
      needsHuman: Boolean(liveItem?.needsHuman || liveItem?.overallStatus === "needs_human"),
      completedToday,
      actualStartedAt,
      actualFinishedAt,
      actualStartMin,
      actualEndMin,
      actualDurationMin,
      visualActualEndMin,
      sources: rule.sources ? [...rule.sources] : [],
    };

    const existing = grouped.get(canonicalKey);
    if (existing) {
      existing.rules.push(detail);
    } else {
      grouped.set(canonicalKey, {
        catalogChain: CHAIN_META_BY_KEY.get(rule.chainKey),
        rules: [detail],
      });
    }
  }

  const orderIndex = (key: string) => {
    const idx = CHAIN_DISPLAY_ORDER.indexOf(key);
    return idx === -1 ? 999 : idx;
  };

  const blocks: CollectorBlockItem[] = [...grouped.entries()]
    .map(([canonicalKey, group]) => {
      const sortedRules = [...group.rules].sort(
        (a, b) => a.scheduledStartMin - b.scheduledStartMin || a.ruleKey.localeCompare(b.ruleKey),
      );
      const activeRules = sortedRules.filter((rule) => rule.active);
      const basisRules = activeRules.length > 0 ? activeRules : sortedRules;
      const enabled = activeRules.length > 0;
      const scheduledStartMin = Math.min(...basisRules.map((rule) => rule.scheduledStartMin));
      const scheduledEndMin = Math.max(...basisRules.map((rule) => rule.scheduledEndMin));

      const actualBasis = basisRules.filter((rule) => rule.actualStartMin !== null && rule.actualEndMin !== null);
      const hasLiveActualRange = actualBasis.length > 0;
      const allActiveActualComplete =
        enabled && activeRules.every((rule) => rule.actualStartMin !== null && rule.actualEndMin !== null);
      const actualStartMin = hasLiveActualRange ? Math.min(...actualBasis.map((rule) => rule.actualStartMin!)) : null;
      const actualEndMin = hasLiveActualRange ? Math.max(...actualBasis.map((rule) => rule.actualEndMin!)) : null;
      const effectiveEndMin = allActiveActualComplete && actualEndMin !== null ? actualEndMin : scheduledEndMin;

      const scheduleRangeLabel = `${formatMinuteOfDay(scheduledStartMin)}–${formatMinuteOfDay(scheduledEndMin)}`;
      const actualRangeLabel =
        hasLiveActualRange && actualStartMin !== null && actualEndMin !== null
          ? `${formatMinuteOfDay(actualStartMin)}–${formatMinuteOfDay(actualEndMin)}`
          : null;

      return {
        id: `collector:${canonicalKey}`,
        lane: "collector" as const,
        canonicalChainKey: canonicalKey,
        catalogChainKey: group.catalogChain?.key ?? canonicalKey,
        label: collectorBlockLabel(canonicalKey, basisRules.length, group.catalogChain?.label ?? canonicalKey),
        platform: group.catalogChain?.platform ?? "系统",
        enabled,
        activeRuleCount: activeRules.length,
        totalRuleCount: sortedRules.length,
        startMin: scheduledStartMin,
        endMin: Math.max(scheduledEndMin, scheduledStartMin + 6),
        displayStartMin: scheduledStartMin,
        displayEndMin: Math.max(scheduledEndMin, scheduledStartMin + 6),
        scheduledStartMin,
        scheduledEndMin,
        effectiveEndMin,
        hasLiveActualRange,
        allActiveActualComplete,
        actualStartMin,
        actualEndMin,
        timeLabel: formatMinuteOfDay(scheduledStartMin),
        scheduleRangeLabel,
        actualRangeLabel,
        stateSummary: summarizeCollectorState(sortedRules, enabled),
        slotNote: group.catalogChain?.slotNote ?? "",
        rules: sortedRules,
      };
    })
    .sort((a, b) => a.scheduledStartMin - b.scheduledStartMin || orderIndex(a.canonicalChainKey) - orderIndex(b.canonicalChainKey));

  return { blocks, liveStatusAvailable };
}

export function classifyScheduleLane(schedule: TimelineScheduleInput): "broadcast" | "personal" {
  if (PRIVATE_PERSONAL_MODES.has(schedule.executionMode)) return "personal";
  if ((schedule.deliveryChannel || "dingtalk") === "ai_chat") return "personal";
  if (schedule.targetType === "person") return "personal";
  return "broadcast";
}

function scheduleRunsOnWeekday(schedule: TimelineScheduleInput, weekday: WeekdayNumber): boolean {
  if (schedule.cadence === "daily") return true;
  if (schedule.cadence === "weekly") return schedule.day === weekday;
  return false;
}

function resolveTargetLabel(
  schedule: TimelineScheduleInput,
  groupsById: ReadonlyMap<string, TimelineGroupInput>,
): string {
  const channel = schedule.deliveryChannel || "dingtalk";
  if (channel === "ai_chat") return "仅系统 AI 对话";
  const target =
    schedule.targetType === "group"
      ? groupsById.get(schedule.targetId)?.name || schedule.targetId || "未指定群"
      : `本人私聊 · ${schedule.targetId || schedule.senderId || "未指定"}`;
  return channel === "both" ? `AI 对话 + ${target}` : target;
}

function destinationKeys(schedule: TimelineScheduleInput): string[] {
  const channel = schedule.deliveryChannel || "dingtalk";
  const keys: string[] = [];
  if (channel === "ai_chat" || channel === "both") {
    keys.push(`ai_chat:${schedule.senderId || "self"}`);
  }
  if (channel === "dingtalk" || channel === "both") {
    keys.push(
      schedule.targetType === "group"
        ? `group:${schedule.targetId || "unknown"}`
        : `person:${schedule.targetId || schedule.senderId || "unknown"}`,
    );
  }
  return keys;
}

function toScheduleTimelineItem(
  schedule: TimelineScheduleInput,
  groupsById: ReadonlyMap<string, TimelineGroupInput>,
  collectorByCanonical: ReadonlyMap<string, CollectorBlockItem>,
): ScheduleTimelineItem {
  const minuteOfDay = Math.max(0, Math.min(1439, schedule.hour * 60 + schedule.minute));
  const lane = classifyScheduleLane(schedule);
  const dependencyChainKeys = [...(BROADCAST_DEPENDENCY_CHAINS[schedule.executionMode] ?? [])];
  const dependencyLabels = dependencyChainKeys.map(
    (key) => collectorByCanonical.get(key)?.label ?? dependencyChainShortLabel(key),
  );
  const weekdayLabel = WEEKDAY_LABELS[(schedule.day as WeekdayNumber)] ?? `周${schedule.day}`;
  const cadenceTag =
    schedule.cadence === "daily" ? "每日" : schedule.cadence === "weekly" ? `仅${weekdayLabel}` : `每月${schedule.day}日`;
  const timeLabel = formatMinuteOfDay(minuteOfDay);
  const deadlineMin = BROADCAST_COMPLETENESS_DEADLINE_MIN[schedule.executionMode] ?? null;
  const completenessNote =
    deadlineMin !== null
      ? minuteOfDay < deadlineMin
        ? `${timeLabel} 起每 15 分钟自动复查齐备度，最晚 ${formatMinuteOfDay(deadlineMin)} 保底出报`
        : `已达或超过 ${formatMinuteOfDay(deadlineMin)} 保底截止时刻，触发时将直接出报（不再等待 15 分钟复查）`
      : null;

  return {
    id: schedule.id,
    lane,
    schedule,
    label: schedule.name,
    shortLabel: shortenScheduleLabel(schedule.name),
    enabled: schedule.enabled,
    startMin: minuteOfDay,
    endMin: minuteOfDay,
    visualStartMin: minuteOfDay,
    visualEndMin: minuteOfDay,
    alignEnd: false,
    timeLabel,
    cadenceLabel: `${cadenceTag} ${timeLabel}`,
    cadenceTag,
    deliveryChannel: schedule.deliveryChannel || "dingtalk",
    targetLabel: resolveTargetLabel(schedule, groupsById),
    dependencyChainKeys,
    dependencyLabels,
    completenessDeadlineMin: deadlineMin,
    completenessNote,
    worstSeverity: "none",
  };
}

export function detectConflictsForWeekday(
  daySchedules: readonly ScheduleTimelineItem[],
  collectorByCanonical: ReadonlyMap<string, CollectorBlockItem>,
  weekday: WeekdayNumber,
): TimelineConflict[] {
  const enabledItems = daySchedules
    .filter((item) => item.enabled)
    .sort((a, b) => a.startMin - b.startMin || a.id.localeCompare(b.id));
  const conflicts: TimelineConflict[] = [];

  for (const item of enabledItems) {
    if (item.dependencyChainKeys.length === 0) continue;
    const activeDeps = item.dependencyChainKeys
      .map((key) => collectorByCanonical.get(key))
      .filter((block): block is CollectorBlockItem => Boolean(block && block.enabled));
    if (activeDeps.length === 0) continue;

    // Modes with built-in completeness auto-recheck loop (e.g. daily_sales_report -> 12:30 deadline):
    // compare dependencies against the deadline when triggered before deadline.
    if (item.completenessDeadlineMin !== null) {
      const beforeDeadline = item.startMin < item.completenessDeadlineMin;
      const effectiveGateMin = beforeDeadline ? item.completenessDeadlineMin : item.startMin;
      const blocking = activeDeps
        .filter((dep) => dep.scheduledEndMin > effectiveGateMin)
        .sort((a, b) => b.scheduledEndMin - a.scheduledEndMin);

      if (blocking.length > 0) {
        const latest = blocking[0]!;
        const suggestedMin = latest.scheduledEndMin + DEPENDENCY_BUFFER_MINUTES;
        const suggestedTimeLabel = formatSuggestedTime(suggestedMin);
        const depNames = blocking
          .map((dep) => `${dep.label}（预计 ${formatMinuteOfDay(dep.scheduledEndMin)} 完）`)
          .join("、");
        const reason = beforeDeadline
          ? `晚于 ${formatMinuteOfDay(item.completenessDeadlineMin)} 保底出报截止时刻`
          : `晚于触发时刻 ${item.timeLabel}`;
        conflicts.push({
          id: `overlap:${weekday}:${item.id}`,
          severity: "danger",
          kind: "dependency_overlap",
          title: `${item.shortLabel}（${item.timeLabel}）依赖采集晚于出报窗口`,
          detail: `${WEEKDAY_LABELS[weekday]}任务所依赖的 ${depNames} 完成时间${reason}，易缺数出报；建议延后至 ${suggestedTimeLabel} 或更晚。`,
          suggestedTimeLabel,
          scheduleIds: [item.id],
          chainKeys: blocking.map((dep) => dep.canonicalChainKey),
          bufferMinutes: effectiveGateMin - latest.scheduledEndMin,
        });
        continue;
      }

      const tight = activeDeps
        .filter((dep) => {
          const buffer = effectiveGateMin - dep.scheduledEndMin;
          return buffer >= 0 && buffer < DEPENDENCY_BUFFER_MINUTES;
        })
        .sort((a, b) => (effectiveGateMin - a.scheduledEndMin) - (effectiveGateMin - b.scheduledEndMin));

      if (tight.length > 0) {
        const tightest = tight[0]!;
        const bufferMinutes = effectiveGateMin - tightest.scheduledEndMin;
        const suggestedTimeLabel = formatSuggestedTime(tightest.scheduledEndMin + DEPENDENCY_BUFFER_MINUTES);
        const depNames = tight
          .map((dep) => `${dep.label}（预计 ${formatMinuteOfDay(dep.scheduledEndMin)} 完）`)
          .join("、");
        const gateDesc = beforeDeadline
          ? `${formatMinuteOfDay(item.completenessDeadlineMin)} 保底出报截止时刻`
          : `触发时刻 ${item.timeLabel}`;
        conflicts.push({
          id: `tight:${weekday}:${item.id}`,
          severity: "warning",
          kind: "dependency_tight",
          title: `${item.shortLabel}（${item.timeLabel}）采集缓冲偏紧（${bufferMinutes} 分钟）`,
          detail: `距离 ${depNames} 计划结束至${gateDesc}仅留 ${bufferMinutes} 分钟（不足 ${DEPENDENCY_BUFFER_MINUTES} 分钟），采集稍慢可能缺数出报；稳妥建议延后至 ${suggestedTimeLabel}。`,
          suggestedTimeLabel,
          scheduleIds: [item.id],
          chainKeys: tight.map((dep) => dep.canonicalChainKey),
          bufferMinutes,
        });
        continue;
      }

      if (beforeDeadline) {
        const unstartedDeps = activeDeps.filter((dep) => item.startMin < dep.scheduledStartMin);
        const latestDep = [...activeDeps].sort((a, b) => b.scheduledEndMin - a.scheduledEndMin)[0]!;
        const waitMinutes = latestDep.scheduledEndMin - item.startMin;
        if (unstartedDeps.length > 0 || waitMinutes > 30) {
          conflicts.push({
            id: `tight:${weekday}:${item.id}`,
            severity: "warning",
            kind: "dependency_tight",
            title: `${item.shortLabel}（${item.timeLabel}）触发过早，将空转复查`,
            detail: `${WEEKDAY_LABELS[weekday]}任务早于上游采集窗口（最晚依赖 ${latestDep.label} 预计 ${formatMinuteOfDay(latestDep.scheduledEndMin)} 完，需等待约 ${Math.max(0, waitMinutes)} 分钟），触发后将每 15 分钟空转复查直至数据齐备，建议设在 12:00 附近。`,
            suggestedTimeLabel: "12:00",
            scheduleIds: [item.id],
            chainKeys: (unstartedDeps.length > 0 ? unstartedDeps : [latestDep]).map((dep) => dep.canonicalChainKey),
            bufferMinutes: item.startMin - latestDep.scheduledEndMin,
          });
        }
      }
      continue;
    }

    const overlapping = activeDeps
      .filter((dep) => item.startMin < dep.scheduledEndMin)
      .sort((a, b) => b.scheduledEndMin - a.scheduledEndMin);

    if (overlapping.length > 0) {
      const latest = overlapping[0]!;
      const suggestedMin = latest.scheduledEndMin + DEPENDENCY_BUFFER_MINUTES;
      const suggestedTimeLabel = formatSuggestedTime(suggestedMin);
      const depNames = overlapping
        .map((dep) => `${dep.label}（预计 ${formatMinuteOfDay(dep.scheduledEndMin)} 完）`)
        .join("、");
      conflicts.push({
        id: `overlap:${weekday}:${item.id}`,
        severity: "danger",
        kind: "dependency_overlap",
        title: `${item.shortLabel}（${item.timeLabel}）早于依赖采集结束`,
        detail: `${WEEKDAY_LABELS[weekday]}任务早于 ${depNames} 完成，易出现缺数或旧数据出报；建议延后至 ${suggestedTimeLabel} 或更晚。`,
        suggestedTimeLabel,
        scheduleIds: [item.id],
        chainKeys: overlapping.map((dep) => dep.canonicalChainKey),
        bufferMinutes: item.startMin - latest.scheduledEndMin,
      });
      continue;
    }

    const tight = activeDeps
      .filter((dep) => {
        const buffer = item.startMin - dep.scheduledEndMin;
        return buffer >= 0 && buffer < DEPENDENCY_BUFFER_MINUTES;
      })
      .sort((a, b) => (item.startMin - a.scheduledEndMin) - (item.startMin - b.scheduledEndMin));

    if (tight.length > 0) {
      const tightest = tight[0]!;
      const bufferMinutes = item.startMin - tightest.scheduledEndMin;
      const suggestedTimeLabel = formatSuggestedTime(tightest.scheduledEndMin + DEPENDENCY_BUFFER_MINUTES);
      const depNames = tight
        .map((dep) => `${dep.label}（预计 ${formatMinuteOfDay(dep.scheduledEndMin)} 完）`)
        .join("、");
      conflicts.push({
        id: `tight:${weekday}:${item.id}`,
        severity: "warning",
        kind: "dependency_tight",
        title: `${item.shortLabel}（${item.timeLabel}）采集缓冲偏紧（${bufferMinutes} 分钟）`,
        detail: `距离 ${depNames} 计划结束仅留 ${bufferMinutes} 分钟（不足 ${DEPENDENCY_BUFFER_MINUTES} 分钟），采集稍慢可能撞车；稳妥建议延后至 ${suggestedTimeLabel}。`,
        suggestedTimeLabel,
        scheduleIds: [item.id],
        chainKeys: tight.map((dep) => dep.canonicalChainKey),
        bufferMinutes,
      });
    }
  }

  // Group enabled items on the same day within SAME_SLOT_THRESHOLD_MINUTES (<= 5 min).
  const clusters: ScheduleTimelineItem[][] = [];
  for (const item of enabledItems) {
    const current = clusters[clusters.length - 1];
    if (current && item.startMin - current[current.length - 1]!.startMin <= SAME_SLOT_THRESHOLD_MINUTES) {
      current.push(item);
    } else {
      clusters.push([item]);
    }
  }

  for (const cluster of clusters) {
    if (cluster.length < 2) continue;
    let sameDestination = false;
    for (let i = 0; i < cluster.length && !sameDestination; i += 1) {
      const keysA = new Set(destinationKeys(cluster[i]!.schedule));
      for (let j = i + 1; j < cluster.length; j += 1) {
        if (Math.abs(cluster[j]!.startMin - cluster[i]!.startMin) > SAME_SLOT_THRESHOLD_MINUTES) {
          continue;
        }
        if (destinationKeys(cluster[j]!.schedule).some((key) => keysA.has(key))) {
          sameDestination = true;
          break;
        }
      }
    }
    const first = cluster[0]!;
    const last = cluster[cluster.length - 1]!;
    const spanMin = last.startMin - first.startMin;
    const windowDesc =
      spanMin <= SAME_SLOT_THRESHOLD_MINUTES
        ? `${SAME_SLOT_THRESHOLD_MINUTES} 分钟内`
        : `${first.timeLabel}–${last.timeLabel}，连续 ${spanMin} 分钟内`;
    const labels = cluster.map((item) => `${item.timeLabel} ${item.shortLabel}`).join(" / ");
    conflicts.push({
      id: `same_slot:${weekday}:${cluster.map((item) => item.id).sort().join("|")}`,
      severity: "warning",
      kind: "broadcast_same_slot",
      title: sameDestination
        ? `同群/同去向同时推送（${cluster.length} 条）`
        : `同点并发（不同去向，${cluster.length} 条）`,
      detail: sameDestination
        ? `${WEEKDAY_LABELS[weekday]}存在 ${windowDesc}投递至同一去向的任务：${labels}，建议错峰 5–10 分钟避免消息刷屏或并发争抢。`
        : `${WEEKDAY_LABELS[weekday]}存在 ${windowDesc}并发执行的任务：${labels}（5 分钟窗口内投递去向不同），可留意接收器并发负载。`,
      suggestedTimeLabel: null,
      scheduleIds: cluster.map((item) => item.id),
      chainKeys: [],
      sameDestination,
    });
  }

  return conflicts.sort((a, b) => {
    const sevDiff = (a.severity === "danger" ? 0 : 1) - (b.severity === "danger" ? 0 : 1);
    return sevDiff || a.id.localeCompare(b.id);
  });
}

function applyWorstSeverity(
  items: readonly ScheduleTimelineItem[],
  conflicts: readonly TimelineConflict[],
): ScheduleTimelineItem[] {
  const severityById = new Map<string, "none" | TimelineSeverity>();
  for (const conflict of conflicts) {
    for (const scheduleId of conflict.scheduleIds) {
      const prev = severityById.get(scheduleId) ?? "none";
      if (conflict.severity === "danger" || prev === "none") {
        severityById.set(scheduleId, conflict.severity);
      }
    }
  }
  return items.map((item) => ({
    ...item,
    worstSeverity: item.enabled ? (severityById.get(item.id) ?? "none") : "none",
  }));
}

export function assignTimelineSubRows<T extends { id: string; startMin: number; endMin: number }>(
  items: readonly T[],
  minGapMinutes: number,
): { items: PositionedTimelineItem<T>[]; rowCount: number } {
  const gap = Math.max(0, minGapMinutes);
  const sorted = [...items].sort((a, b) => a.startMin - b.startMin || a.endMin - b.endMin || a.id.localeCompare(b.id));
  const rowEnds: number[] = [];
  const positioned: PositionedTimelineItem<T>[] = [];

  for (const item of sorted) {
    const effectiveEnd = Math.max(item.startMin, item.endMin);
    let assignedRow = -1;
    for (let r = 0; r < rowEnds.length; r += 1) {
      if (item.startMin >= rowEnds[r]! + gap) {
        assignedRow = r;
        break;
      }
    }
    if (assignedRow === -1) {
      assignedRow = rowEnds.length;
      rowEnds.push(effectiveEnd);
    } else {
      rowEnds[assignedRow] = effectiveEnd;
    }
    positioned.push({ ...item, row: assignedRow });
  }

  return {
    items: positioned,
    rowCount: Math.max(1, rowEnds.length),
  };
}

function overlapsWindow(startMin: number, endMin: number, rangeStart: number, rangeEnd: number): boolean {
  const safeEnd = Math.max(endMin, startMin + 1);
  return safeEnd > rangeStart && startMin < rangeEnd;
}

function isPointInWindow(minute: number, rangeStart: number, rangeEnd: number): boolean {
  return minute >= rangeStart && minute <= rangeEnd;
}

function layoutScheduleLane(
  items: readonly ScheduleTimelineItem[],
  rangeMode: TimelineRangeMode,
  rangeStart: number,
  rangeEnd: number,
): { items: PositionedTimelineItem<ScheduleTimelineItem>[]; rowCount: number } {
  const trackWidthPx = TIMELINE_TRACK_MIN_WIDTH[rangeMode];
  const minutesPerPx = Math.max(1, rangeEnd - rangeStart) / trackWidthPx;
  const alignEndThreshold = TIMELINE_ALIGN_END_PCT[rangeMode];
  const gapMinutes = Math.ceil(10 * minutesPerPx);

  const enriched = items.map((item) => {
    const pct = ((Math.max(rangeStart, Math.min(rangeEnd, item.startMin)) - rangeStart) / Math.max(1, rangeEnd - rangeStart)) * 100;
    const alignEnd = pct >= alignEndThreshold;
    const pillSpanMin = Math.ceil(estimateSchedulePillPx(item) * minutesPerPx);
    const visualStartMin = alignEnd ? item.startMin - pillSpanMin : item.startMin;
    const visualEndMin = alignEnd ? item.startMin : item.startMin + pillSpanMin;
    return {
      ...item,
      alignEnd,
      visualStartMin,
      visualEndMin,
    };
  });

  const placed = assignTimelineSubRows(
    enriched.map((item) => ({
      ...item,
      startMin: item.visualStartMin,
      endMin: item.visualEndMin,
    })),
    gapMinutes,
  );

  // Restore exact anchor startMin/endMin on the returned items while keeping visualStartMin/visualEndMin/row.
  const originalById = new Map(enriched.map((item) => [item.id, item]));
  return {
    items: placed.items.map((item) => {
      const orig = originalById.get(item.id)!;
      return {
        ...item,
        startMin: orig.startMin,
        endMin: orig.endMin,
      };
    }),
    rowCount: placed.rowCount,
  };
}

function layoutCollectorLane(
  blocks: readonly CollectorBlockItem[],
  rangeMode: TimelineRangeMode,
  rangeStart: number,
  rangeEnd: number,
): { items: PositionedTimelineItem<CollectorBlockItem>[]; rowCount: number } {
  const trackWidthPx = TIMELINE_TRACK_MIN_WIDTH[rangeMode];
  const minutesPerPx = Math.max(1, rangeEnd - rangeStart) / trackWidthPx;
  const minBarSpanMin = TIMELINE_BAR_MIN_PX * minutesPerPx;
  const gapMinutes = Math.ceil(8 * minutesPerPx);

  const enriched = blocks.map((block) => {
    const clippedStart = Math.max(rangeStart, block.startMin);
    const clippedEnd = Math.min(rangeEnd, Math.max(block.endMin, block.startMin + 6));
    const displayStartMin = Math.max(rangeStart, Math.min(clippedStart, rangeEnd - minBarSpanMin));
    const displayEndMin = Math.min(rangeEnd, Math.max(clippedEnd, displayStartMin + minBarSpanMin));
    return {
      ...block,
      displayStartMin,
      displayEndMin,
    };
  });

  const placed = assignTimelineSubRows(
    enriched.map((block) => ({
      ...block,
      startMin: block.displayStartMin,
      endMin: block.displayEndMin,
    })),
    gapMinutes,
  );

  const originalById = new Map(enriched.map((block) => [block.id, block]));
  return {
    items: placed.items.map((block) => {
      const orig = originalById.get(block.id)!;
      return {
        ...block,
        startMin: orig.startMin,
        endMin: orig.endMin,
      };
    }),
    rowCount: placed.rowCount,
  };
}

export function buildScheduleTimelineModel(options: BuildScheduleTimelineOptions): ScheduleTimelineModel {
  const nowDate = toDate(options.now ?? new Date()) ?? new Date();
  const now = getShanghaiNowInfo(nowDate);
  const selectedWeekday: WeekdayNumber = options.selectedWeekday ?? now.weekday;
  const rangeMode: TimelineRangeMode = options.rangeMode ?? "peak";
  const includeDisabled = Boolean(options.includeDisabled);
  const range = rangeMode === "full" ? TIMELINE_FULL_RANGE : TIMELINE_PEAK_RANGE;

  const groupsById = new Map<string, TimelineGroupInput>((options.groups ?? []).map((group) => [group.id, group]));
  const { blocks: collectorBlocks, liveStatusAvailable } = buildCollectorBlocks(
    options.chainStatus,
    now,
    nowDate.getTime(),
  );
  const collectorByCanonical = new Map(collectorBlocks.map((block) => [block.canonicalChainKey, block]));

  const allScheduleItems = options.schedules.map((schedule) =>
    toScheduleTimelineItem(schedule, groupsById, collectorByCanonical),
  );

  const weeklyDays: WeeklyDayOverview[] = ([1, 2, 3, 4, 5, 6, 7] as const).map((weekday) => {
    const activeOnDay = allScheduleItems.filter((item) => scheduleRunsOnWeekday(item.schedule, weekday));
    const dayConflicts = detectConflictsForWeekday(activeOnDay, collectorByCanonical, weekday);
    const enrichedEnabled = applyWorstSeverity(
      activeOnDay.filter((item) => item.enabled),
      dayConflicts,
    ).sort((a, b) => a.startMin - b.startMin || a.id.localeCompare(b.id));
    return {
      weekday,
      label: WEEKDAY_LABELS[weekday],
      isToday: weekday === now.weekday,
      activeCollectorCount: collectorBlocks.filter((block) => block.enabled).length,
      broadcastItems: enrichedEnabled,
      dangerCount: dayConflicts.filter((conflict) => conflict.severity === "danger").length,
      warningCount: dayConflicts.filter((conflict) => conflict.severity === "warning").length,
      conflicts: dayConflicts,
    };
  });

  const selectedDayRaw = allScheduleItems.filter((item) => scheduleRunsOnWeekday(item.schedule, selectedWeekday));
  const selectedDayOverview = weeklyDays[selectedWeekday - 1]!;
  const conflicts = selectedDayOverview.conflicts;
  const selectedDayEnriched = applyWorstSeverity(
    selectedDayRaw.filter((item) => includeDisabled || item.enabled),
    conflicts,
  );

  const collectorsForDay = collectorBlocks.filter((block) => includeDisabled || block.enabled);
  const broadcastForDay = selectedDayEnriched.filter((item) => item.lane === "broadcast");
  const personalForDay = selectedDayEnriched.filter((item) => item.lane === "personal");

  const visibleCollectorBlocks = collectorsForDay.filter((block) =>
    overlapsWindow(block.startMin, block.endMin, range.startMin, range.endMin),
  );
  const visibleBroadcastItems = broadcastForDay.filter((item) =>
    isPointInWindow(item.startMin, range.startMin, range.endMin),
  );
  const visiblePersonalItems = personalForDay.filter((item) =>
    isPointInWindow(item.startMin, range.startMin, range.endMin),
  );

  const outOfRangeItems: OutOfRangeTimelineItem[] =
    rangeMode === "full"
      ? []
      : [
          ...collectorsForDay
            .filter((block) => !overlapsWindow(block.startMin, block.endMin, range.startMin, range.endMin))
            .map((block) => ({
              id: block.id,
              lane: "collector" as const,
              label: block.label,
              timeLabel: block.scheduleRangeLabel,
              minuteOfDay: block.scheduledStartMin,
              enabled: block.enabled,
            })),
          ...broadcastForDay
            .filter((item) => !isPointInWindow(item.startMin, range.startMin, range.endMin))
            .map((item) => ({
              id: item.id,
              lane: "broadcast" as const,
              label: item.shortLabel,
              timeLabel: item.timeLabel,
              minuteOfDay: item.startMin,
              enabled: item.enabled,
            })),
          ...personalForDay
            .filter((item) => !isPointInWindow(item.startMin, range.startMin, range.endMin))
            .map((item) => ({
              id: item.id,
              lane: "personal" as const,
              label: item.shortLabel,
              timeLabel: item.timeLabel,
              minuteOfDay: item.startMin,
              enabled: item.enabled,
            })),
        ].sort((a, b) => a.minuteOfDay - b.minuteOfDay || a.id.localeCompare(b.id));

  const collectorRows = layoutCollectorLane(visibleCollectorBlocks, rangeMode, range.startMin, range.endMin);
  const broadcastRows = layoutScheduleLane(visibleBroadcastItems, rangeMode, range.startMin, range.endMin);
  const personalRows = layoutScheduleLane(visiblePersonalItems, rangeMode, range.startMin, range.endMin);

  const monthlySchedules: MonthlyScheduleItem[] = allScheduleItems
    .filter((item) => item.schedule.cadence === "monthly")
    .sort(
      (a, b) =>
        a.schedule.day - b.schedule.day || a.startMin - b.startMin || a.id.localeCompare(b.id),
    )
    .map((item) => ({
      id: item.id,
      name: item.label,
      day: item.schedule.day,
      timeLabel: item.timeLabel,
      enabled: item.enabled,
      lane: item.lane,
      targetLabel: item.targetLabel,
      schedule: item.schedule,
    }));

  return {
    now,
    selectedWeekday,
    rangeMode,
    rangeStartMin: range.startMin,
    rangeEndMin: range.endMin,
    trackMinWidthPx: TIMELINE_TRACK_MIN_WIDTH[rangeMode],
    includeDisabled,
    liveStatusAvailable,
    collectorBlocks,
    visibleCollectorBlocks,
    visibleBroadcastItems,
    visiblePersonalItems,
    collectorRows,
    broadcastRows,
    personalRows,
    outOfRangeItems,
    conflicts,
    dangerCount: selectedDayOverview.dangerCount,
    warningCount: selectedDayOverview.warningCount,
    weeklyDays,
    monthlySchedules,
    totalActiveCollectors: collectorBlocks.filter((block) => block.enabled).length,
    totalConfiguredCollectors: collectorBlocks.length,
    totalEnabledSchedules: options.schedules.filter((schedule) => schedule.enabled).length,
    totalSchedules: options.schedules.length,
  };
}
