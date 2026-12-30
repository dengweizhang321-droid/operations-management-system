import assert from "node:assert/strict";
import test from "node:test";

import {
  assignTimelineSubRows,
  BROADCAST_DEPENDENCY_CHAINS,
  buildScheduleTimelineModel,
  detectConflictsForWeekday,
  formatMinuteOfDay,
  formatSuggestedTime,
  getShanghaiNowInfo,
  type CollectorBlockItem,
  type TimelineGroupInput,
  type TimelineScheduleInput,
} from "../lib/ai/schedule-timeline";
import type { ChainTodayResponse } from "../lib/imports/chain-status";

const GROUPS: TimelineGroupInput[] = [
  { id: "grp-test", name: "测试群聊", enabled: true },
  { id: "grp-ops", name: "运营管理群", enabled: true },
];

function makeSchedule(
  overrides: Partial<TimelineScheduleInput> &
    Pick<TimelineScheduleInput, "id" | "name" | "executionMode" | "hour" | "minute">,
): TimelineScheduleInput {
  return {
    cadence: "daily",
    day: 1,
    deliveryChannel: "dingtalk",
    targetType: "group",
    targetId: "grp-test",
    senderId: "staff-admin",
    enabled: true,
    ...overrides,
  };
}

function makeChainStatus(overrides: Partial<ChainTodayResponse> = {}): ChainTodayResponse {
  return {
    date: "2026-12-28",
    timezone: "Asia/Shanghai",
    checkedAt: "2026-12-28T10:30:00+08:00",
    source: "autoimport_task_queue",
    items: [
      {
        workflowId: "autoimport-tmall-warehouse-daily",
        ruleKey: "tmall-warehouse-daily",
        active: false,
        state: "no_record",
        completedToday: false,
        completedAt: null,
        executionId: null,
        startedAt: null,
        finishedAt: null,
      },
      {
        workflowId: "autoimport-jackyun-daily",
        ruleKey: "jackyun-daily",
        active: true,
        state: "completed",
        completedToday: true,
        completedAt: "2026-12-28T00:18:00+08:00",
        executionId: "exec-1",
        startedAt: "2026-12-28T00:10:00+08:00",
        finishedAt: "2026-12-28T00:18:00+08:00",
      },
      {
        workflowId: "autoimport-jd-logistics-daily",
        ruleKey: "jd-logistics-daily",
        active: true,
        state: "completed",
        completedToday: true,
        completedAt: "2026-12-28T08:52:00+08:00",
        executionId: "exec-2",
        startedAt: "2026-12-28T08:50:00+08:00",
        finishedAt: "2026-12-28T08:52:00+08:00",
      },
      // Cross-day stale timestamps (including partial flag) inside a today payload should be ignored
      {
        workflowId: "autoimport-jd-market-ranking-daily",
        ruleKey: "jd-market-ranking-daily",
        active: true,
        state: "completed",
        partial: true,
        completedToday: true,
        completedAt: "2026-12-27T10:42:00+08:00",
        executionId: "exec-old",
        startedAt: "2026-12-27T10:30:00+08:00",
        finishedAt: "2026-12-27T10:42:00+08:00",
      },
    ],
    ...overrides,
  };
}

test("Shanghai time parsing (including exact midnight 00:00) and formatters ignore host timezone", () => {
  // 2026-12-27T16:00:00Z === 2026-12-28 00:00 Asia/Shanghai (Monday)
  const midnight = getShanghaiNowInfo("2026-12-27T16:00:00Z");
  assert.equal(midnight.dateKey, "2026-12-28");
  assert.equal(midnight.weekday, 1);
  assert.equal(midnight.hour, 0);
  assert.equal(midnight.minute, 0);
  assert.equal(midnight.minuteOfDay, 0);
  assert.equal(midnight.timeLabel, "00:00");

  // 2026-12-27T16:30:00Z === 2026-12-28 00:30 Asia/Shanghai (Monday)
  const info = getShanghaiNowInfo("2026-12-27T16:30:00Z");
  assert.equal(info.dateKey, "2026-12-28");
  assert.equal(info.weekdayLabel, "周一");
  assert.equal(info.minuteOfDay, 30);
  assert.equal(info.timeLabel, "00:30");

  assert.equal(formatMinuteOfDay(0), "00:00");
  assert.equal(formatMinuteOfDay(540), "09:00");
  assert.equal(formatMinuteOfDay(1439), "23:59");
  assert.equal(formatMinuteOfDay(1440), "24:00");

  assert.equal(formatSuggestedTime(1439), "23:59");
  assert.equal(formatSuggestedTime(1440), "次日 00:00");
  assert.equal(formatSuggestedTime(1455), "次日 00:15");
});

test("dependency mapping matches real backend readers", () => {
  assert.deepEqual(BROADCAST_DEPENDENCY_CHAINS.guangdong_monitor, ["jackyun"]);
  assert.deepEqual(BROADCAST_DEPENDENCY_CHAINS.inventory_replenishment_summary, [
    "jackyun",
    "jd_self_operated",
    "tmall_warehouse",
  ]);
  assert.deepEqual(BROADCAST_DEPENDENCY_CHAINS.jzt_daily_patrol, [
    "jd_customer_service",
    "jd_products",
    "jd_promotion",
  ]);
  assert.deepEqual(BROADCAST_DEPENDENCY_CHAINS.netshop_weekly_report, [
    "jd_customer_service",
    "jd_products",
    "jd_promotion",
    "tmall_daily",
  ]);
  assert.deepEqual(BROADCAST_DEPENDENCY_CHAINS.shop_followup, [
    "jackyun",
    "jd_products",
    "jd_market",
    "jd_promotion",
    "tmall_daily",
  ]);
  assert.ok(BROADCAST_DEPENDENCY_CHAINS.ops_daily_gap_reconcile.includes("tmall_warehouse"));
  assert.equal(BROADCAST_DEPENDENCY_CHAINS.ops_daily_gap_reconcile.length, 9);
});

test("static fallback without chainStatus marks tmall-warehouse-daily disabled and keeps all 21 rules", () => {
  const model = buildScheduleTimelineModel({
    schedules: [],
    groups: GROUPS,
    chainStatus: null,
    now: "2026-12-28T10:00:00+08:00",
  });

  assert.equal(model.liveStatusAvailable, false);
  const totalRules = model.collectorBlocks.reduce((sum, block) => sum + block.totalRuleCount, 0);
  assert.equal(totalRules, 21);

  const tmallWarehouse = model.collectorBlocks.find((b) => b.canonicalChainKey === "tmall_warehouse");
  assert.ok(tmallWarehouse);
  assert.equal(tmallWarehouse.enabled, false);
  assert.equal(tmallWarehouse.rules[0]?.activeSource, "static_fallback");

  const tmallDaily = model.collectorBlocks.find((b) => b.canonicalChainKey === "tmall_daily");
  assert.ok(tmallDaily);
  assert.equal(tmallDaily.activeRuleCount, 6);
  assert.equal(tmallDaily.scheduledStartMin, 11 * 60);
  assert.equal(tmallDaily.scheduledEndMin, 12 * 60 + 2);
});

test("stale cross-day chainStatus degrades entire snapshot to static fallback", () => {
  const staleStatus = makeChainStatus({
    date: "2026-12-27",
    checkedAt: "2026-12-27T23:55:00+08:00",
  });
  const model = buildScheduleTimelineModel({
    schedules: [],
    groups: GROUPS,
    chainStatus: staleStatus,
    now: "2026-12-28T10:00:00+08:00",
  });

  assert.equal(model.liveStatusAvailable, false);
  const jackyun = model.collectorBlocks.find((b) => b.canonicalChainKey === "jackyun");
  assert.ok(jackyun);
  assert.equal(jackyun.hasLiveActualRange, false);
  assert.equal(jackyun.stateSummary, "静态计划");
  assert.equal(jackyun.rules[0]?.completedToday, false);
  assert.equal(jackyun.rules[0]?.activeSource, "static_fallback");
});

test("live chainStatus tracks actual ranges, ignores cross-day completedAt, and distinguishes partial/needsHuman", () => {
  const status = makeChainStatus({
    items: [
      ...makeChainStatus().items,
      {
        workflowId: "autoimport-tmall-yijiu-daily",
        ruleKey: "tmall-yijiu-daily",
        active: true,
        state: "completed",
        completedToday: true,
        completedAt: "2026-12-28T11:10:00+08:00",
        partial: true,
        executionId: "exec-tmall-1",
        startedAt: "2026-12-28T11:00:00+08:00",
        finishedAt: "2026-12-28T11:10:00+08:00",
      },
      {
        workflowId: "autoimport-jd-cs-equipment-daily",
        ruleKey: "jd-cs-equipment-daily",
        active: true,
        state: "failed",
        needsHuman: true,
        completedToday: false,
        completedAt: null,
        executionId: "exec-cs-1",
        startedAt: null,
        finishedAt: null,
      },
    ],
  });

  const model = buildScheduleTimelineModel({
    schedules: [],
    groups: GROUPS,
    chainStatus: status,
    now: "2026-12-28T11:30:00+08:00",
  });

  assert.equal(model.liveStatusAvailable, true);
  const logistics = model.collectorBlocks.find((b) => b.canonicalChainKey === "jd_logistics")!;
  assert.equal(logistics.hasLiveActualRange, true);
  assert.equal(logistics.actualRangeLabel, "08:50–08:52");
  assert.equal(logistics.rules[0]?.visualActualEndMin, logistics.rules[0]!.actualStartMin! + 6);
  assert.equal(logistics.scheduledEndMin, 9 * 60);

  const market = model.collectorBlocks.find((b) => b.canonicalChainKey === "jd_market")!;
  assert.equal(market.hasLiveActualRange, false);
  assert.equal(market.rules[0]?.completedToday, false);
  assert.equal(market.rules[0]?.state, null);
  assert.equal(market.rules[0]?.partial, false);
  assert.equal(market.stateSummary, "静态计划");

  const tmall = model.collectorBlocks.find((b) => b.canonicalChainKey === "tmall_daily")!;
  assert.match(tmall.stateSummary, /部分完成 1/);
  assert.match(tmall.stateSummary, /完成 0\/6/);

  const cs = model.collectorBlocks.find((b) => b.canonicalChainKey === "jd_customer_service")!;
  assert.match(cs.stateSummary, /需人工介入 1/);
  assert.match(cs.stateSummary, /完成 0\/4/);
});

test("09:00 netshop weekly report and 09:30 cs weekly insights trigger danger overlap; 12:15/12:30 and 12:00 daily_sales_report have zero danger", () => {
  const badModel = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "netshop-early",
        name: "周一 09:00 网店周报",
        executionMode: "netshop_weekly_report",
        cadence: "weekly",
        day: 1,
        hour: 9,
        minute: 0,
      }),
      makeSchedule({
        id: "cs-early",
        name: "周一 09:30 客服洞察",
        executionMode: "cs_weekly_insights",
        cadence: "weekly",
        day: 1,
        hour: 9,
        minute: 30,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(badModel.dangerCount, 2);
  assert.equal(badModel.conflicts.find((c) => c.scheduleIds.includes("netshop-early"))?.suggestedTimeLabel, "12:17");
  assert.equal(badModel.conflicts.find((c) => c.scheduleIds.includes("cs-early"))?.suggestedTimeLabel, "10:35");

  const okModel = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "sales-1200",
        name: "12:00 自品牌项目组销售额日报长图",
        executionMode: "daily_sales_report",
        hour: 12,
        minute: 0,
      }),
      makeSchedule({
        id: "netshop-ok",
        name: "周一 12:15 网店周报",
        executionMode: "netshop_weekly_report",
        cadence: "weekly",
        day: 1,
        hour: 12,
        minute: 15,
      }),
      makeSchedule({
        id: "cs-ok",
        name: "周一 12:30 客服洞察",
        executionMode: "cs_weekly_insights",
        cadence: "weekly",
        day: 1,
        hour: 12,
        minute: 30,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(okModel.dangerCount, 0);
  const salesItem = okModel.visibleBroadcastItems.find((i) => i.id === "sales-1200")!;
  assert.equal(salesItem.worstSeverity, "none");
  assert.match(salesItem.completenessNote ?? "", /每 15 分钟自动复查.*12:30/);
  assert.equal(okModel.visibleBroadcastItems.find((i) => i.id === "netshop-ok")?.worstSeverity, "warning");
  assert.equal(okModel.visibleBroadcastItems.find((i) => i.id === "cs-ok")?.worstSeverity, "none");
});

test("daily_sales_report handles early idle polling, 12:00 standard clean, 12:30 tight buffer, and >= 12:30 direct-send wording", () => {
  // 00:05 early trigger => warning for idle polling
  const earlyModel = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({ id: "sales-0005", name: "00:05 销售日报", executionMode: "daily_sales_report", hour: 0, minute: 5 }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    rangeMode: "full",
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(earlyModel.dangerCount, 0);
  assert.equal(earlyModel.warningCount, 1);
  assert.match(earlyModel.conflicts[0]?.title ?? "", /空转复查/);

  // 12:35 >= 12:30 => direct-send completenessNote
  const lateModel = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({ id: "sales-1235", name: "12:35 销售日报", executionMode: "daily_sales_report", hour: 12, minute: 35 }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  const lateItem = lateModel.visibleBroadcastItems.find((i) => i.id === "sales-1235")!;
  assert.match(lateItem.completenessNote ?? "", /已达或超过 12:30 保底截止时刻，触发时将直接出报/);
  assert.equal(lateModel.dangerCount, 0);
  assert.equal(lateModel.warningCount, 0);

  // Synthetic dependency end times to verify tight & overlap gates precisely
  const makeDep = (key: string, startMin: number, endMin: number): CollectorBlockItem => ({
    id: `collector:${key}`,
    lane: "collector",
    canonicalChainKey: key,
    catalogChainKey: key,
    label: key,
    platform: "天猫",
    enabled: true,
    activeRuleCount: 1,
    totalRuleCount: 1,
    startMin,
    endMin,
    displayStartMin: startMin,
    displayEndMin: endMin,
    scheduledStartMin: startMin,
    scheduledEndMin: endMin,
    effectiveEndMin: endMin,
    hasLiveActualRange: false,
    allActiveActualComplete: false,
    actualStartMin: null,
    actualEndMin: null,
    timeLabel: formatMinuteOfDay(startMin),
    scheduleRangeLabel: `${formatMinuteOfDay(startMin)}–${formatMinuteOfDay(endMin)}`,
    actualRangeLabel: null,
    stateSummary: "静态计划",
    slotNote: "",
    rules: [],
  });

  const baseSales = (id: string, hour: number, minute: number) => ({
    id,
    lane: "broadcast" as const,
    schedule: makeSchedule({ id, name: "销售日报", executionMode: "daily_sales_report", hour, minute }),
    label: "销售日报",
    shortLabel: "销售日报",
    enabled: true,
    startMin: hour * 60 + minute,
    endMin: hour * 60 + minute,
    visualStartMin: hour * 60 + minute,
    visualEndMin: hour * 60 + minute,
    alignEnd: false,
    timeLabel: formatMinuteOfDay(hour * 60 + minute),
    cadenceLabel: `每日 ${formatMinuteOfDay(hour * 60 + minute)}`,
    cadenceTag: "每日",
    deliveryChannel: "dingtalk" as const,
    targetLabel: "测试群聊",
    dependencyChainKeys: ["tmall_daily"],
    dependencyLabels: ["天猫每日采集"],
    completenessDeadlineMin: 12 * 60 + 30,
    completenessNote: null,
    worstSeverity: "none" as const,
  });

  // 12:00 with dep ending 12:20 => tight warning (10 min buffer to 12:30 deadline)
  const tight1200 = detectConflictsForWeekday(
    [baseSales("s1", 12, 0)],
    new Map([["tmall_daily", makeDep("tmall_daily", 11 * 60, 12 * 60 + 20)]]),
    1,
  );
  assert.equal(tight1200.length, 1);
  assert.equal(tight1200[0]?.severity, "warning");
  assert.equal(tight1200[0]?.kind, "dependency_tight");
  assert.equal(tight1200[0]?.bufferMinutes, 10);

  // 12:35 with dep ending 12:25 => tight warning (10 min buffer to 12:35 trigger)
  const tight1235 = detectConflictsForWeekday(
    [baseSales("s2", 12, 35)],
    new Map([["tmall_daily", makeDep("tmall_daily", 11 * 60, 12 * 60 + 25)]]),
    1,
  );
  assert.equal(tight1235.length, 1);
  assert.equal(tight1235[0]?.severity, "warning");
  assert.equal(tight1235[0]?.kind, "dependency_tight");
  assert.equal(tight1235[0]?.bufferMinutes, 10);

  // 12:35 with dep ending 12:40 => danger overlap
  const overlap1235 = detectConflictsForWeekday(
    [baseSales("s3", 12, 35)],
    new Map([["tmall_daily", makeDep("tmall_daily", 11 * 60, 12 * 60 + 40)]]),
    1,
  );
  assert.equal(overlap1235.length, 1);
  assert.equal(overlap1235[0]?.severity, "danger");
  assert.equal(overlap1235[0]?.kind, "dependency_overlap");
  assert.equal(overlap1235[0]?.suggestedTimeLabel, "12:55");
});

test("guangdong_monitor depends on jackyun (not jd_logistics); market_benchmark_sentinel triggers dependency_tight", () => {
  const cleanGd = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "gd-0900",
        name: "09:00 广东仓入仓监控风险播报",
        executionMode: "guangdong_monitor",
        hour: 9,
        minute: 0,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(cleanGd.dangerCount, 0);
  assert.equal(cleanGd.warningCount, 0);

  const badGd = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "gd-0020",
        name: "00:20 广东仓提前监控",
        executionMode: "guangdong_monitor",
        hour: 0,
        minute: 20,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(badGd.dangerCount, 1);
  assert.deepEqual(badGd.conflicts[0]?.chainKeys, ["jackyun"]);
  assert.equal(badGd.conflicts[0]?.suggestedTimeLabel, "00:40");

  const tightMarket = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "market-1045",
        name: "周一 10:45 竞品周报",
        executionMode: "market_benchmark_sentinel",
        cadence: "weekly",
        day: 1,
        hour: 10,
        minute: 45,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(tightMarket.dangerCount, 0);
  assert.equal(tightMarket.warningCount, 1);
  assert.equal(tightMarket.conflicts[0]?.kind, "dependency_tight");
  assert.equal(tightMarket.conflicts[0]?.bufferMinutes, 5);
  assert.equal(tightMarket.conflicts[0]?.suggestedTimeLabel, "10:55");
});

test("same-slot handles transitive clusters without false sameDestination and detects deliveryChannel=both overlap", () => {
  // Transitive chain: 13:00 (grp-test) --5m--> 13:05 (grp-ops) --5m--> 13:10 (grp-test)
  // No pair within 5 minutes shares a destination!
  const transitive = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({ id: "t1", name: "任务1", executionMode: "open_analysis", hour: 13, minute: 0, targetId: "grp-test" }),
      makeSchedule({ id: "t2", name: "任务2", executionMode: "open_analysis", hour: 13, minute: 5, targetId: "grp-ops" }),
      makeSchedule({ id: "t3", name: "任务3", executionMode: "open_analysis", hour: 13, minute: 10, targetId: "grp-test" }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(transitive.warningCount, 1);
  const clusterConflict = transitive.conflicts[0]!;
  assert.equal(clusterConflict.sameDestination, false);
  assert.match(clusterConflict.detail, /13:00–13:10，连续 10 分钟内/);

  // both vs ai_chat (same senderId) => sameDestination = true
  const bothOverlap = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({
        id: "b1",
        name: "AI总结",
        executionMode: "open_analysis",
        deliveryChannel: "ai_chat",
        targetType: "person",
        targetId: "staff-admin",
        hour: 14,
        minute: 0,
      }),
      makeSchedule({
        id: "b2",
        name: "双发推送",
        executionMode: "open_analysis",
        deliveryChannel: "both",
        targetType: "group",
        targetId: "grp-ops",
        hour: 14,
        minute: 2,
      }),
    ],
    groups: GROUPS,
    selectedWeekday: 1,
    now: "2026-12-28T08:30:00+08:00",
  });
  assert.equal(bothOverlap.warningCount, 1);
  assert.equal(bothOverlap.conflicts[0]?.sameDestination, true);
});

test("visual layout prevents overlap in both peak (alignEnd) and full-day mode (09:00 vs 12:00) and honors 15:00 peak boundary", () => {
  const schedules: TimelineScheduleInput[] = [
    makeSchedule({ id: "s-0900", name: "09:00 晨间播报任务较长标题", executionMode: "open_analysis", hour: 9, minute: 0 }),
    makeSchedule({ id: "s-1200", name: "12:00 午间播报任务较长标题", executionMode: "open_analysis", hour: 12, minute: 0 }),
    makeSchedule({ id: "s-1410", name: "14:10 下午任务较长标题", executionMode: "open_analysis", hour: 14, minute: 10 }),
    makeSchedule({ id: "s-1500", name: "15:00 整点边界任务", executionMode: "open_analysis", hour: 15, minute: 0 }),
    makeSchedule({ id: "s-1800", name: "18:00 晚间单店跟进", executionMode: "shop_followup", hour: 18, minute: 0 }),
  ];

  const peakModel = buildScheduleTimelineModel({
    schedules,
    groups: GROUPS,
    selectedWeekday: 1,
    rangeMode: "peak",
    now: "2026-12-28T10:00:00+08:00",
  });
  // 15:00 exact boundary must be included in peak mode, not outOfRange
  assert.ok(peakModel.visibleBroadcastItems.some((item) => item.id === "s-1500"));
  assert.equal(peakModel.outOfRangeItems.some((item) => item.id === "s-1500"), false);
  assert.equal(peakModel.outOfRangeItems.some((item) => item.id === "s-1800"), true);
  // 14:10 and 15:00 should flip left (alignEnd = true) and never collide on same row
  const peakById = new Map(peakModel.broadcastRows.items.map((item) => [item.id, item]));
  assert.equal(peakById.get("s-1410")?.alignEnd, true);
  assert.equal(peakById.get("s-1500")?.alignEnd, true);
  assert.notEqual(peakById.get("s-1410")?.row, peakById.get("s-1500")?.row);

  // Full-day mode: 09:00 and 12:00 are only 180 min apart while pill spans > 200 min => different sub-rows
  const fullModel = buildScheduleTimelineModel({
    schedules,
    groups: GROUPS,
    selectedWeekday: 1,
    rangeMode: "full",
    now: "2026-12-28T10:00:00+08:00",
  });
  const fullById = new Map(fullModel.broadcastRows.items.map((item) => [item.id, item]));
  assert.notEqual(fullById.get("s-0900")?.row, fullById.get("s-1200")?.row);
  assert.equal(fullById.get("s-1800")?.alignEnd, true);
  assert.equal(fullModel.outOfRangeItems.length, 0);
});

test("assignTimelineSubRows prevents horizontal overlap on every sub-row", () => {
  const input = [
    { id: "p1", startMin: 540, endMin: 540 },
    { id: "p2", startMin: 545, endMin: 545 },
    { id: "p3", startMin: 560, endMin: 560 },
    { id: "p4", startMin: 615, endMin: 615 },
    { id: "p5", startMin: 620, endMin: 620 },
    { id: "p6", startMin: 700, endMin: 700 },
  ];
  const minGap = 60;
  const result = assignTimelineSubRows(input, minGap);
  assert.ok(result.rowCount >= 3);
  const byRow = new Map<number, typeof result.items>();
  for (const item of result.items) {
    const arr = byRow.get(item.row) ?? [];
    arr.push(item);
    byRow.set(item.row, arr);
  }
  for (const rowItems of byRow.values()) {
    rowItems.sort((a, b) => a.startMin - b.startMin);
    for (let i = 1; i < rowItems.length; i += 1) {
      assert.ok(rowItems[i]!.startMin - rowItems[i - 1]!.endMin >= minGap);
    }
  }
});

test("disabled schedules and collectors do not alert and monthly tasks stay separate", () => {
  const chainStatus = makeChainStatus({
    items: [
      { workflowId: "autoimport-jd-cs-equipment-daily", ruleKey: "jd-cs-equipment-daily", active: false, state: "no_record", completedToday: false, completedAt: null, executionId: null, startedAt: null, finishedAt: null },
      { workflowId: "autoimport-jd-cs-chudian-daily", ruleKey: "jd-cs-chudian-daily", active: false, state: "no_record", completedToday: false, completedAt: null, executionId: null, startedAt: null, finishedAt: null },
      { workflowId: "autoimport-jd-cs-dishwasher-daily", ruleKey: "jd-cs-dishwasher-daily", active: false, state: "no_record", completedToday: false, completedAt: null, executionId: null, startedAt: null, finishedAt: null },
      { workflowId: "autoimport-jd-cs-cutmeat-daily", ruleKey: "jd-cs-cutmeat-daily", active: false, state: "no_record", completedToday: false, completedAt: null, executionId: null, startedAt: null, finishedAt: null },
    ],
  });

  const model = buildScheduleTimelineModel({
    schedules: [
      makeSchedule({ id: "cs-early", name: "周一 09:30 客服洞察", executionMode: "cs_weekly_insights", cadence: "weekly", day: 1, hour: 9, minute: 30, enabled: true }),
      makeSchedule({ id: "netshop-off", name: "周一 09:00 网店周报（已停用）", executionMode: "netshop_weekly_report", cadence: "weekly", day: 1, hour: 9, minute: 0, enabled: false }),
      makeSchedule({ id: "s-monthly", name: "每月1日 10:00 月度汇总", executionMode: "open_analysis", cadence: "monthly", day: 1, hour: 10, minute: 0 }),
    ],
    groups: GROUPS,
    chainStatus,
    selectedWeekday: 1,
    includeDisabled: true,
    now: "2026-12-28T08:30:00+08:00",
  });

  assert.equal(model.dangerCount, 0);
  assert.equal(model.warningCount, 0);
  assert.equal(model.monthlySchedules.length, 1);
  assert.equal(model.weeklyDays[0]?.broadcastItems.some((i) => i.id === "s-monthly"), false);
});
