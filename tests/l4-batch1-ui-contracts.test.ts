import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  deliveryAlertReasonText,
  formatDeliveryAlertCategory,
} from "../app/dingtalk-delivery-alert-banner";
import {
  buildScheduleTimelineModel,
} from "../lib/ai/schedule-timeline";
import {
  classifyChainItem,
  classifyLogicalRunStatus,
  missingSourceLabels,
  sourceResultStateLabel,
} from "../lib/imports/autoimport-presentation";
import {
  todayStatusLabel,
  validateTodayStatus,
  type ChainTodayItem,
  type ChainTodayResponse,
} from "../lib/imports/chain-status";

function makeChainResponse(item: ChainTodayItem): ChainTodayResponse {
  return {
    date: "2027-01-02",
    timezone: "Asia/Shanghai",
    checkedAt: "2027-01-02T11:30:00+08:00",
    source: "autoimport_task_queue",
    items: [item],
  };
}

test("chain-status validateTodayStatus rejects partial+completedToday=true and accepts valid partial sourceSummary", () => {
  const invalidPartial: ChainTodayItem = {
    workflowId: "autoimport-jd-yiyong-daily",
    active: true,
    state: "partial",
    completedToday: true,
    completedAt: "2027-01-02T10:20:00+08:00",
    executionId: "run-1",
    startedAt: "2027-01-02T10:00:00+08:00",
    finishedAt: "2027-01-02T10:20:00+08:00",
  };
  assert.equal(validateTodayStatus(makeChainResponse(invalidPartial)), false);

  const validPartial: ChainTodayItem = {
    ...invalidPartial,
    completedToday: false,
    completedAt: null,
    partial: true,
    completionTier: "partial_aux_empty",
    finalOutcome: "partial_aux_empty",
    auxEmptyStopped: true,
    auxEmptyStopReason: "商智搜索词分析连续 2 次空返，已止损停重试",
    sourceSummary: {
      total: 4,
      succeeded: 3,
      missing: ["search_words"],
      auxEmptyStopped: ["search_words"],
      failed: [],
      pending: [],
    },
  };
  assert.equal(validateTodayStatus(makeChainResponse(validPartial)), true);

  const impossibleSummary: ChainTodayItem = {
    ...validPartial,
    sourceSummary: {
      total: 2,
      succeeded: 3,
      missing: [],
      auxEmptyStopped: [],
      failed: [],
      pending: [],
    },
  };
  assert.equal(validateTodayStatus(makeChainResponse(impossibleSummary)), false);
});

test("todayStatusLabel distinguishes partial, partial_aux_empty, and completed", () => {
  const partialRegular: ChainTodayItem = {
    workflowId: "autoimport-jd-yiyong-daily",
    active: true,
    state: "partial",
    completedToday: false,
    completedAt: null,
    executionId: "run-p1",
    startedAt: null,
    finishedAt: null,
    partial: true,
  };
  assert.deepEqual(todayStatusLabel(partialRegular), { label: "部分完成", tone: "warning" });

  const partialAuxStopped: ChainTodayItem = {
    ...partialRegular,
    auxEmptyStopped: true,
    completionTier: "partial_aux_empty",
  };
  assert.deepEqual(todayStatusLabel(partialAuxStopped), { label: "部分完成（辅源空返已止损）", tone: "warning" });

  const completed: ChainTodayItem = {
    workflowId: "autoimport-jd-yiyong-daily",
    active: true,
    state: "completed",
    completedToday: true,
    completedAt: "2027-01-02T10:30:00+08:00",
    completedMode: "trigger",
    executionId: "run-c1",
    startedAt: null,
    finishedAt: null,
  };
  assert.deepEqual(todayStatusLabel(completed), { label: "今天定时已完成", tone: "success" });
});

test("autoimport-presentation classifies partial_aux_empty, aux_empty_stopped labels, and missingSourceLabels", () => {
  const auxStoppedItem: ChainTodayItem = {
    workflowId: "autoimport-jd-yiyong-daily",
    active: true,
    state: "partial",
    completedToday: false,
    completedAt: null,
    executionId: "run-aux",
    startedAt: null,
    finishedAt: null,
    partial: true,
    auxEmptyStopped: true,
    completionTier: "partial_aux_empty",
    finalOutcome: "partial_aux_empty",
    sourceSummary: {
      total: 3,
      succeeded: 2,
      missing: ["search_words"],
      auxEmptyStopped: ["search_words"],
      failed: [],
      pending: [],
    },
  };
  assert.deepEqual(classifyChainItem(auxStoppedItem), {
    bucket: "partial",
    label: "部分完成 · 辅源空返已止损",
    tone: "warning",
  });

  assert.deepEqual(
    classifyChainItem({ ...auxStoppedItem, auxEmptyStopped: false, completionTier: "partial", finalOutcome: "partial", attemptCount: 1, maxAttempts: 6 }),
    { bucket: "partial", label: "部分完成 · 待重试", tone: "warning" },
  );

  assert.deepEqual(classifyLogicalRunStatus("finished", "partial_aux_empty", 2, 6), {
    bucket: "partial",
    label: "部分完成 · 辅源空返已止损",
    tone: "warning",
  });
  assert.deepEqual(classifyLogicalRunStatus("finished", "partial", 2, 6), {
    bucket: "partial",
    label: "部分完成 · 待重试",
    tone: "warning",
  });
  assert.deepEqual(classifyLogicalRunStatus("finished", "full", 1, 6), {
    bucket: "completed",
    label: "完整完成",
    tone: "success",
  });

  assert.equal(
    sourceResultStateLabel("gap_remaining", "aux_empty_stopped"),
    "平台当日无数据（连续2次空返，已止损停重试）",
  );
  assert.deepEqual(missingSourceLabels(auxStoppedItem), ["商智搜索词分析"]);

  // Fallback to sourceResults when sourceSummary is absent
  const fallbackItem: ChainTodayItem = {
    workflowId: "autoimport-jd-yiyong-daily",
    active: true,
    state: "partial",
    completedToday: false,
    completedAt: null,
    executionId: "run-fb",
    startedAt: null,
    finishedAt: null,
    sourceResults: [
      { source: "spu_daily", downloadStatus: "succeeded", validateStatus: "succeeded", importStatus: "succeeded", verifyStatus: "succeeded", businessState: "verified", batchId: "b1", reusedBatchId: null, errorClass: "" },
      { source: "search_words", downloadStatus: "succeeded", validateStatus: "failed", importStatus: "not_started", verifyStatus: "not_started", businessState: "gap_remaining", batchId: null, reusedBatchId: null, evidenceSource: "aux_empty_stopped", errorClass: "" },
    ],
  };
  assert.deepEqual(missingSourceLabels(fallbackItem), ["商智搜索词分析"]);
});

test("DingTalk delivery alert banner helpers format all 4 categories and reasons cleanly", () => {
  assert.deepEqual(formatDeliveryAlertCategory("rejected"), { label: "平台拒收", tone: "danger" });
  assert.deepEqual(formatDeliveryAlertCategory("missed_window"), { label: "过窗未发", tone: "warning" });
  assert.deepEqual(formatDeliveryAlertCategory("failed"), { label: "投递失败", tone: "danger" });
  assert.deepEqual(formatDeliveryAlertCategory("unknown"), { label: "结果未知", tone: "warning" });

  assert.equal(
    deliveryAlertReasonText({
      category: "rejected",
      errorCode: "dingtalk_send_rejected",
      httpStatus: 400,
      deliveryOutcome: "rejected",
      status: "failed",
    }),
    "钉钉明确拒绝本次投递（HTTP 400）",
  );
  assert.equal(
    deliveryAlertReasonText({
      category: "missed_window",
      errorCode: "missed_window",
      httpStatus: null,
      deliveryOutcome: "not_sent",
      status: "denied",
    }),
    "执行器错过计划时段，未补发。",
  );
  assert.equal(
    deliveryAlertReasonText({
      category: "unknown",
      errorCode: "",
      httpStatus: null,
      deliveryOutcome: "unknown",
      status: "unknown",
    }),
    "平台受理结果未确认，未自动重发",
  );
  assert.equal(
    deliveryAlertReasonText({
      category: "failed",
      errorCode: "",
      httpStatus: 502,
      deliveryOutcome: "not_sent",
      status: "failed",
    }),
    "投递异常（not_sent）（HTTP 502）",
  );
});

test("schedule-timeline treats state==='partial' as partial even without explicit partial boolean", () => {
  const status: ChainTodayResponse = {
    date: "2027-01-02",
    timezone: "Asia/Shanghai",
    checkedAt: "2027-01-02T11:30:00+08:00",
    source: "autoimport_task_queue",
    items: [
      {
        workflowId: "autoimport-tmall-yijiu-daily",
        ruleKey: "tmall-yijiu-daily",
        active: true,
        state: "partial",
        completedToday: false,
        completedAt: null,
        executionId: "exec-tmall-partial",
        startedAt: "2027-01-02T11:00:00+08:00",
        finishedAt: "2027-01-02T11:12:00+08:00",
      },
    ],
  };
  const model = buildScheduleTimelineModel({
    schedules: [],
    groups: [],
    chainStatus: status,
    now: "2027-01-02T11:30:00+08:00",
  });
  const tmall = model.collectorBlocks.find((b) => b.canonicalChainKey === "tmall_daily");
  assert.ok(tmall);
  assert.match(tmall.stateSummary, /部分完成 1/);
  const rule = tmall.rules.find((r) => r.ruleKey === "tmall-yijiu-daily");
  assert.equal(rule?.partial, true);
  assert.equal(rule?.state, "partial");
});

test("settings view save() refreshes effective state atomically and preserves save error on failure", async () => {
  const source = await readFile(new URL("../app/ai-customer-service-auto-analysis-settings-view.tsx", import.meta.url), "utf8");
  assert.match(source, /const load = useCallback\(async \(options: \{ preserveError\?: boolean \} = \{\}\) =>/);
  assert.match(source, /if \(!options\.preserveError\) setError\(""\);/);
  assert.match(source, /if \(!controller\.signal\.aborted && generation === generationRef\.current && !options\.preserveError\)/);
  const saveFn = source.slice(source.indexOf("const save = async"), source.indexOf("return <section"));
  const effectiveCallIndex = saveFn.indexOf("loadEffectiveState(controller.signal)");
  const setDraftIndex = saveFn.indexOf("setDraft(config)");
  const setEffectiveIndex = saveFn.indexOf("setEffective(nextEffective)");
  assert.ok(effectiveCallIndex > -1 && setDraftIndex > effectiveCallIndex && setEffectiveIndex > effectiveCallIndex);
  assert.match(saveFn, /generation !== generationRef\.current/);
  assert.match(saveFn, /await load\(\{ preserveError: true \}\)/);
});

test("DingTalk delivery alert banner gates manage link to unrestricted admins and notes truncated counts", async () => {
  const banner = await readFile(new URL("../app/dingtalk-delivery-alert-banner.tsx", import.meta.url), "utf8");
  assert.match(banner, /const canManageSchedules = showManageLink && currentUser\?\.role === "admin" && !currentUser\.scopeRestricted;/);
  assert.match(banner, /\{canManageSchedules && \(/);
  assert.doesNotMatch(banner, /\{showManageLink && \(/);
  assert.match(banner, /const isTruncated = expanded && typeof counts\?\.total === "number" && counts\.total > alerts\.length;/);
  assert.match(banner, /已展示最新 \{alerts\.length\} 项（共 \{counts\?\.total\} 项异常）/);

  const schedulesView = await readFile(new URL("../app/ai-dingtalk-schedules-view.tsx", import.meta.url), "utf8");
  assert.match(schedulesView, /const initialLoadedRef = useRef\(false\);/);
  assert.match(schedulesView, /if \(initialLoadedRef\.current\) \{\s*setAlertRefreshNonce\(\(n\) => n \+ 1\);\s*\} else \{\s*initialLoadedRef\.current = true;\s*\}/);
});

test("import-chain-rules-view computes scopedSummary per tab and formats aux_empty_stopped tooltips", async () => {
  const source = await readFile(new URL("../app/import-chain-rules-view.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(source, /currentStatus\?\.summary/);
  assert.match(source, /const scopedSummary = \(\(\) =>/);
  assert.match(source, /if \(item\?\.active === false \|\| item\?\.completionTier === "disabled"\) continue;/);
  assert.match(source, /scopedSummary && scopedSummary\.totalSources > 0/);
  assert.match(source, /sr\?\.evidenceSource === "aux_empty_stopped"/);
  assert.match(source, /sourceResultStateLabel\(sr\.businessState, sr\.evidenceSource\)/);
});

test("customer-service view disables manual AI analyze button and distinguishes backlogLockedByDefault and protectedManual", async () => {
  const [view, client, route] = await Promise.all([
    readFile(new URL("../app/customer-service-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../lib/django/customer-service.ts", import.meta.url), "utf8"),
    readFile(new URL("../app/api/customer-service/analyze/route.ts", import.meta.url), "utf8"),
  ]);
  assert.match(client, /"manual_protected"/);
  assert.match(route, /backlogEnabled:\s*effectiveBacklogEnabled/);
  assert.match(view, /disabled=\{busyId !== null \|\| previousRead \|\| item\.analysisSource === "manual"\}/);
  assert.match(view, /title=\{item\.analysisSource === "manual" \? "已有手工标注，AI 分析不会覆盖" : undefined\}/);
  assert.match(view, /item\.analysisSource === "manual" \? "手工已标注" : "AI分析"/);
  assert.match(view, /已跳过 \$\{protectedManualCount\} 条手工标注会话，未覆盖/);
  assert.match(view, /autoAnalysis\.backlogLockedByDefault\s*\?\s*"，历史积压已默认锁定防爆"\s*:\s*"，历史积压未开启"/);
  assert.match(view, /autoAnalysis\.lastRun/);
});
