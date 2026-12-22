import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile, mkdtemp, writeFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { TmallPipelineError } from "../tools/tmall-sycm-cookie-pipeline";
import { verifiedReceipts, selectReceiptForDate, runTmallMultiStoreImport } from "../tools/tmall-multi-store-import-runner";
import { inspectTmallImportBytes } from "../lib/netshop/normalized-import";
import { autoimportTaskScopeHeader } from "../tools/autoimport/task-scope";
import {
  AttemptNotCurrent,
  classifyTmallDailyFailure,
  parseTmallDailyAutoimportTaskHeaders,
  runTmallDailyAutoimportTask,
  tmallDailyAutoimportRequiresTaskQueueOrigin,
  withStageHeartbeat,
  tmallDailyAutoimportAccountKeyHeader,
  tmallDailyAutoimportAttemptIdHeader,
  tmallDailyAutoimportChainHeader,
  tmallDailyAutoimportCompletedSourcesHeader,
  tmallDailyAutoimportLogicalRunIdHeader,
  tmallDailyAutoimportPlanDateHeader,
  tmallDailyAutoimportRuleKeyHeader,
  tmallDailyAutoimportSourcesHeader,
  tmallDailyDeadlineDate,
  tmallDailyHelperRequestError,
  tmallDailySources,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
  type TmallDailyAutoimportTask,
} from "../tools/autoimport/tmall-daily-runner";

function store(overrides: Partial<TmallStore> = {}): TmallStore {
  return {
    storeKey: "tmall-yijiu",
    platform: "天猫",
    shopName: "天猫-志高亿玖专卖店",
    enabled: true,
    loginMode: "windows_dpapi_credentials",
    productMasterExportMode: "direct_mtop",
    productMasterCadence: { intervalDays: 1, initialDueDate: "2026-08-27" },
    initialStartDate: "2026-07-28",
    portalUrl: "https://sycm.taobao.com/portal/home.htm",
    browser: {
      executablePath: "unused/chrome.exe",
      userDataDir: "unused/user-data",
      profileName: "Default",
      profileDir: "unused/user-data/Default",
      debugPort: 9334,
      downloadDir: "unused/downloads",
    },
    ...overrides,
  };
}

function task(overrides: Partial<TmallDailyAutoimportTask> = {}): TmallDailyAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "tmall-yijiu-daily",
    chain: "tmall_daily",
    accountKey: "tmall-yijiu",
    planDate: "2026-12-05",
    sources: ["product_daily", "promotion_daily", "product_master"],
    completedSources: [],
    ...overrides,
  };
}

/** Every day of the rolling 90-day window of the default task (planDate 2026-12-05). */
function windowDates() {
  return Array.from({ length: 90 }, (_, index) => new Date(Date.parse("2026-09-06T00:00:00Z") + index * 86_400_000).toISOString().slice(0, 10));
}

type RecordedEvent = ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent;

type Harness = { events: RecordedEvent[]; report: (event: RecordedEvent) => Promise<void>; heartbeat: () => Promise<void>; heartbeatCount: () => number };

function harness(): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  return {
    events,
    report: async (event: RecordedEvent) => { events.push(event); },
    heartbeat: async () => { heartbeatCount += 1; },
    heartbeatCount: () => heartbeatCount,
  };
}

test("天猫每日自动导入：header 解析只接受受控来源且 completedSources 与 sources 不重叠", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [tmallDailyAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [tmallDailyAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [tmallDailyAutoimportRuleKeyHeader]: "tmall-yijiu-daily",
    [tmallDailyAutoimportChainHeader]: "tmall_daily",
    [tmallDailyAutoimportAccountKeyHeader]: "tmall-yijiu",
    [tmallDailyAutoimportPlanDateHeader]: "2026-12-05",
    [tmallDailyAutoimportSourcesHeader]: "product_daily,promotion_daily,product_master",
    [tmallDailyAutoimportCompletedSourcesHeader]: "",
  };
  const parsed = parseTmallDailyAutoimportTaskHeaders(headers);
  assert.ok(parsed);
  assert.deepEqual(parsed?.sources, ["product_daily", "promotion_daily", "product_master"]);
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportSourcesHeader]: "flow" }), null);
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportChainHeader]: "jd_products" }), null);
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportAccountKeyHeader]: "" }), null);
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportSourcesHeader]: "product_daily,product_daily" }), null);
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportSourcesHeader]: "product_daily", [tmallDailyAutoimportCompletedSourcesHeader]: "product_daily" }), null);
  const partial = parseTmallDailyAutoimportTaskHeaders({ ...headers, [tmallDailyAutoimportSourcesHeader]: "product_master", [tmallDailyAutoimportCompletedSourcesHeader]: "product_daily,promotion_daily" });
  assert.deepEqual(partial?.sources, ["product_master"]);
  assert.equal(parsed?.scope, "daily"); // An older backend sends no scope.
  const history = { ...headers, [autoimportTaskScopeHeader]: "history", [tmallDailyAutoimportSourcesHeader]: "product_daily" };
  assert.equal(parseTmallDailyAutoimportTaskHeaders(history)?.scope, "history");
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...headers, [autoimportTaskScopeHeader]: "history" }), null); // product_master has no history.
  assert.equal(parseTmallDailyAutoimportTaskHeaders({ ...history, [autoimportTaskScopeHeader]: "all" }), null);
  assert.deepEqual(partial?.completedSources, ["product_daily", "promotion_daily"]);
});

test("天猫每日自动导入：tmallDailyHelperRequestError 只在已领取、空闲时放行唯一路由", () => {
  assert.deepEqual(tmallDailyHelperRequestError(false, "/tmall/autoimport-run", null, null), { error: "missing_or_invalid_execution_id" });
  assert.deepEqual(tmallDailyHelperRequestError(false, "/tmall/autoimport-run", "exec-1", null), { error: "execution_not_claimed", expected: "/coordination/claim" });
  assert.deepEqual(tmallDailyHelperRequestError(false, "/tmall/autoimport-run", "exec-1", "exec-2"), { error: "execution_mismatch" });
  assert.deepEqual(tmallDailyHelperRequestError(true, "/tmall/autoimport-run", "exec-1", "exec-1"), { error: "pipeline_busy" });
  assert.equal(tmallDailyHelperRequestError(false, "/tmall/autoimport-run", "exec-1", "exec-1"), null);
  assert.deepEqual(tmallDailyHelperRequestError(false, "/plan", "exec-1", "exec-1"), { error: "tmall_daily_stage_mismatch" });
});

test("天猫每日自动导入：tmallDailyAutoimportRequiresTaskQueueOrigin 只放行 taskQueue===true 的本店槽（反审 2026-12 第 2 轮 可选8）", () => {
  assert.equal(tmallDailyAutoimportRequiresTaskQueueOrigin(true), false); // Spawned via runInternalTask's own options.slot path.
  assert.equal(tmallDailyAutoimportRequiresTaskQueueOrigin(false), true); // A real n8n-origin slot must never reach this route.
  assert.equal(tmallDailyAutoimportRequiresTaskQueueOrigin(undefined), true); // isolatedRequestIdentity's own HTTP-origin identity never sets this field.
});

test("天猫每日自动导入：截止日按计划日锚定，重试跨零点窗口不动", () => {
  assert.equal(tmallDailyDeadlineDate("2026-12-05"), "2026-12-04");
  // Anchored at Shanghai noon on planDate -- never real "now" -- so a retry
  // computed well after local midnight the next day still returns the exact
  // same deadline for the same logical run.
  assert.equal(tmallDailyDeadlineDate("2026-01-01"), "2025-12-31");
});

test("天猫每日自动导入：classifyTmallDailyFailure 把 SOURCE_NOT_READY 降级为普通失败（方案 §4 item 4）", () => {
  const sourceNotReady = new TmallPipelineError("SOURCE_NOT_READY", "SOURCE_NOT_READY：生意参谋目标日尚未返回可导入数据 (NO_DATA_ROWS)");
  const classified = classifyTmallDailyFailure(sourceNotReady);
  assert.equal(classified.needsHuman, false);
  assert.equal(classified.errorClass, "TMALL_DAILY_SOURCE_NOT_READY");
  // Also recognized by message prefix alone (an error that crossed a
  // boundary and lost its TmallPipelineError prototype).
  const plainMessage = classifyTmallDailyFailure(new Error("SOURCE_NOT_READY：生意参谋目标日尚未返回可导入数据 (MISSING_EXPECTED_DATES)"));
  assert.equal(plainMessage.needsHuman, false);
  assert.equal(plainMessage.errorClass, "TMALL_DAILY_SOURCE_NOT_READY");
});

test("天猫每日自动导入：classifyTmallDailyFailure 用真实中文文案识别提交未决/身份不符/风控/登录超时/内容不符为需人工（反审 2026-12 第 2 轮 阻断1/阻断2）", () => {
  // tools/tmall-promotion-export.ts:2798 (报表恢复清单) -- real production
  // text, not a synthetic "report_submitting" token.
  assert.equal(classifyTmallDailyFailure(new Error("推广报表提交结果未决，必须人工核对原任务，禁止自动重放")).needsHuman, true);
  // tools/tmall-direct-promotion-export.ts:512/515/518 (direct P 恢复清单).
  assert.equal(classifyTmallDailyFailure(new Error("推广直连建任务响应未决，必须人工按活动清单核对 taskId，禁止自动重提")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("推广直连恢复清单处于 report_submitted 但缺少 taskId，禁止重新创建任务")).needsHuman, true);
  // NOTE: "禁止重新下载或创建任务" (downloaded/importing resume guard) is not
  // matched by the shared canonical terminalFailurePatterns' "禁止重建" literal
  // (different wording) -- a real gap in the reused upstream list this
  // runner intentionally does not patch around (反审 2026-12 第 2 轮: "分类
  // 直接复用 terminalFailurePatterns...不复制正则"); flagged for the shared
  // list's own maintainers rather than duplicated here.
  // tools/tmall-direct-product-master-export.ts:721 (direct M 提交未决).
  assert.equal(classifyTmallDailyFailure(new Error("MTOP 商品导出停在提交响应未决阶段，必须人工核对导出记录，禁止自动重提")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("推广已有覆盖但仍有活动清单，需核验原任务后安全续接，禁止按无缺口跳过")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("存在旧版或不同协议的推广业务活动清单，禁止按无缺口跳过或由商品报表流程接管")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("推广直连恢复清单处于 report_submitted 但缺少文件证据，禁止重新下载或创建任务")).needsHuman, true);
  // tools/tmall-product-master-export.ts:1750 / tools/tmall-promotion-export.ts:839/847 (店铺身份不符).
  assert.equal(classifyTmallDailyFailure(new Error('shop_identity_mismatch：页面未显示受控店铺"亿玖"，已停止导出')).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error('shop_identity_mismatch：商品报表页面未显示受控店铺"亿玖"，已停止推广导出')).needsHuman, true);
  // tools/tmall-sycm-cookie-pipeline.ts:390 (Cookie 登录身份与店铺不一致).
  assert.equal(classifyTmallDailyFailure(new Error("Cookie 登录身份与注册店铺不一致，已阻止跨店下载")).needsHuman, true);
  // tools/tmall-direct-product-master-export.ts:402 (MTOP 风控/限流).
  assert.equal(classifyTmallDailyFailure(new Error("天猫 MTOP 触发风控或限流（RGV587_FAIL）")).needsHuman, true);
  // tools/tmall-product-master-export.ts:1787 (登录状态加载超时).
  assert.equal(classifyTmallDailyFailure(new Error("等待千牛登录状态加载超时")).needsHuman, true);
  // tools/tmall-sycm-cookie-pipeline.ts tmallImportTerminalMessage (导入未全部完成或覆盖回查未命中).
  assert.equal(classifyTmallDailyFailure(new Error("导入未全部完成或覆盖回查未命中，详见结果清单")).needsHuman, true);
  // Content-mismatch / completeness failures (直连 P/M 分批回读、活动清单证据).
  assert.equal(classifyTmallDailyFailure(new Error("天猫商品报表缺少有效商品 ID")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("商品 ID 集合与提交批次不一致")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("与活动清单证据数量不一致")).needsHuman, true);
  // waiting_login (DPAPI 自动登录/验证码/凭据被拒) stays needs_human.
  assert.equal(classifyTmallDailyFailure(new Error("waiting_login：天猫店铺独立浏览器尚未登录千牛，请先在该浏览器完成登录后重试")).needsHuman, true);
});

test("天猫每日自动导入：classifyTmallDailyFailure 把 direct M 恢复期间商品集合/模板变化判为需人工（12-05 丽力 M 失败真实文案）", () => {
  // tools/tmall-direct-product-master-export.ts:704 -- the exact real text
  // from the 2026-12-05 丽力 M failure (active-tmall-lili.json), previously
  // classified as an ordinary failure that an hourly retry just re-hit.
  const itemsetChanged = classifyTmallDailyFailure(new Error("天猫出售中商品集合在 MTOP 导出恢复期间发生变化，拒绝继续补批"));
  assert.equal(itemsetChanged.needsHuman, true);
  assert.equal(itemsetChanged.errorClass, "TERMINAL_MANUAL_ACTION");
  // tools/tmall-direct-product-master-export.ts:700 -- sibling stop for the
  // MTOP list query template itself changing during resume.
  assert.equal(classifyTmallDailyFailure(new Error("千牛出售中页面的 MTOP 查询模板在恢复期间发生变化")).needsHuman, true);
  // tools/tmall-direct-product-master-export.ts:276 -- cross-snapshot
  // overwrite refusal (resolveTmallDirectProductMasterSnapshotDate).
  assert.equal(classifyTmallDailyFailure(new Error("存在未完成的 MTOP 货品清单 2026-12-01，拒绝覆盖为 2026-12-02")).needsHuman, true);
});

test("天猫每日自动导入：classifyTmallDailyFailure 把超时、502/503/504、网络、下载失败归为普通失败", () => {
  for (const [message, reason] of [
    ["天猫推广阶段超过 10 分钟未完成，已失败关闭", "STAGE_TIMEOUT"],
    ["无法读取 天猫-志高亿玖专卖店 的推广/商品日期覆盖（HTTP 503）", "HTTP_5XX"],
    ["fetch failed", "NETWORK_FAILED"],
    ["The operation was aborted due to timeout", "REQUEST_TIMEOUT"],
    ["下载文件不存在或为空", "DOWNLOAD_FILE_INVALID"],
  ] as const) {
    const classified = classifyTmallDailyFailure(new Error(message));
    assert.equal(classified.needsHuman, false, message);
    assert.equal(classified.errorClass, `TMALL_DAILY_TASK_${reason}`, message);
  }
});

test("天猫每日自动导入：全部来源完成时 final finished，按店铺的直连 M 协议跑 product_master", async () => {
  const h = harness();
  const s = store();
  let planCalls = 0;
  // Stateful fake coverage: the 90-day window (2026-09-06..2026-12-04) starts
  // with exactly one gap day (the deadline date itself); `plan` closes that
  // gap as a side effect, so the post-loop recheck sees a clean window --
  // the same "coverage genuinely advances" shape the real backend provides.
  const coveredDates = new Set(windowDates().slice(0, -1));
  const runPromotion = async () => ({ ok: true });
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily", "product_master"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [...coveredDates], promotionDates: [...coveredDates] }),
    plan: async (argv: string[]) => {
      planCalls += 1;
      const businessDate = argv[argv.indexOf("--start-date") + 1]!;
      coveredDates.add(businessDate);
      return { ok: true, stage: "plan", planPath: "unused", planPathBase64: "plan-base64", dates: [], startDate: businessDate, endDate: businessDate, promotionDates: [], truncated: false } as never;
    },
    fetch: async () => ({ ok: true, stage: "fetch", manifestPath: "unused", manifestPathBase64: "manifest-base64", downloaded: 1, rows: 10, reusedExistingFiles: 0 }) as never,
    import: async () => ({ ok: true, stage: "import", resultPath: "unused", dates: ["2026-12-04"], counts: {}, targetDateCount: 1, processedDateCount: 1, coverageConfirmed: true, batches: [{ businessDate: "2026-12-04", batchId: "batch-product-1", rowCount: 10, status: "imported", storeKey: s.storeKey }] }) as never,
    runPromotion: runPromotion as never,
    runProductMaster: async () => ({ ok: true, stage: "product_master", status: "imported", storeKey: s.storeKey, shopName: s.shopName, snapshotDate: "2026-12-04", batchId: "batch-m", rowCount: 1, warningCount: 0, browserClosure: { ok: true, status: "closed" } }) as never,
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 3);
  assert.equal(sourceEvents.find(event => event.source === "product_daily")?.status, "imported");
  assert.equal(sourceEvents.find(event => event.source === "promotion_daily")?.status, "imported");
  assert.equal(sourceEvents.find(event => event.source === "product_master")?.status, "imported");
  assert.equal(planCalls, 1); // Exactly one gap day (2026-12-04) this attempt.
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "finished");
});

test("天猫每日自动导入：90 天窗口无缺口时 product_daily/promotion_daily 直接完成，不跑 B/C/P", async () => {
  const h = harness();
  const s = store();
  let planCalls = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => {
      const dates = windowDates();
      return { productDailyDates: dates, promotionDates: dates };
    },
    plan: async () => { planCalls += 1; throw new Error("must not be called when there is no gap"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(planCalls, 0);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 2);
  assert.ok(sourceEvents.every(event => event.status === "duplicate" && event.stage === "no_gap"));
});

test("天猫每日自动导入：product_master 节奏不到期时直接完成，不跑 M", async () => {
  const h = harness();
  const s = store();
  let runProductMasterCalls = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    runProductMaster: async () => { runProductMasterCalls += 1; return { status: "not_due", cadence: { configured: true, due: false, forced: false, reason: "not_due" }, browserClosure: { ok: true, status: "closed" } } as never; },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(runProductMasterCalls, 1);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.status, "duplicate");
  assert.equal(sourceEvents[0]?.stage, "not_due");
});

test("天猫每日自动导入：product_master 到期跑 M 成功时完成", async () => {
  const h = harness();
  const s = store();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    runProductMaster: async () => ({ ok: true, stage: "product_master", status: "imported", storeKey: s.storeKey, shopName: s.shopName, snapshotDate: "2026-12-04", batchId: "batch-m", rowCount: 20, warningCount: 0, browserClosure: { ok: true, status: "closed" } }) as never,
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[0]?.stage, "product_master");
});

test("天猫每日自动导入：completedSources 已完成的来源本次不再跑", async () => {
  const h = harness();
  const s = store();
  let runProductMasterCalls = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_master"], completedSources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    runProductMaster: async () => { runProductMasterCalls += 1; return { status: "not_due", browserClosure: { ok: true, status: "closed" } } as never; },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(runProductMasterCalls, 1);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1); // Only product_master ran.
  assert.equal(sourceEvents[0]?.source, "product_master");
});

test("天猫每日自动导入：身份核验阶段 waiting_login 需人工且不自动重试，final 仍报 needs_human（身份核验失败属于逐源循环之外的崩溃，向调用方 reject，但 reportRunnerFailure 已先行上报正确的终局）", async () => {
  const h = harness();
  const s = store();
  await assert.rejects(
    () => runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
      ensureSession: async () => { throw new Error("waiting_login：天猫店铺独立浏览器尚未登录千牛，请先在该浏览器完成登录后重试"); },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    /waiting_login/,
  );
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "needs_human");
  assert.equal(finalEvents[0]?.errorClass, "MANUAL_ACTION_SESSION_ABSENT");
});

test("天猫每日自动导入：SOURCE_NOT_READY 走普通失败（不是 needs_human），final failed", async () => {
  const h = harness();
  const s = store();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
    plan: async () => { throw new TmallPipelineError("SOURCE_NOT_READY", "SOURCE_NOT_READY：生意参谋目标日尚未返回可导入数据 (NO_DATA_ROWS)"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(result.outcome, "failed");
  if (result.outcome === "failed" || result.outcome === "finished") assert.equal((result as { errorClass?: string }).errorClass, "TMALL_DAILY_SOURCE_NOT_READY");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  // 反审 2026-12 第 2 轮 应修3/4: product_daily (the side the loop actually
  // failed on) keeps the specific SOURCE_NOT_READY classification;
  // promotion_daily (never reached this attempt, since the B/C step for the
  // very first gap day already threw) is independently re-derived from the
  // post-loop coverage recheck instead -- it never ran, so it gets the
  // generic gap-remaining classification, not SOURCE_NOT_READY.
  assert.equal(sourceEvents.find(event => event.source === "product_daily")?.errorClass, "TMALL_DAILY_SOURCE_NOT_READY");
  assert.equal(sourceEvents.find(event => event.source === "promotion_daily")?.errorClass, "TMALL_DAILY_YESTERDAY_MISSING");
  assert.ok(sourceEvents.every(event => event.status === "failed"));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "failed");
});

test("天猫每日自动导入：全部来源都失败时 final failed；部分成功部分失败时 final finished", async () => {
  const h1 = harness();
  const s = store();
  const allFailed = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h1.report, heartbeat: h1.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => { throw new Error("无法读取 推广/商品日期覆盖（HTTP 503）"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(allFailed.outcome, "failed");

  const h2 = harness();
  const partial = await runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h2.report, heartbeat: h2.heartbeat,
    ensureSession: async () => { throw new Error("不应被调用：本次 sources 只含 product_master"); },
    runProductMaster: async () => ({ ok: true, stage: "product_master", status: "imported", storeKey: s.storeKey, shopName: s.shopName, snapshotDate: "2026-12-04", batchId: "batch-m", rowCount: 1, warningCount: 0, browserClosure: { ok: true, status: "closed" } }) as never,
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(partial.outcome, "finished");
});

/** Coverage that really advances: a day counts as imported once `plan` ran for it. */
function advancingPipeline(s: TmallStore, coveredProduct: Set<string>, coveredPromotion: Set<string>, failDates: Record<string, string> = {}) {
  const planDates: string[] = [];
  return {
    planDates,
    dependencies: {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null,
      ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }) as never,
      fetchCoverage: async () => ({ productDailyDates: [...coveredProduct], promotionDates: [...coveredPromotion] }),
      plan: async (argv: string[]) => {
        const businessDate = argv[argv.indexOf("--start-date") + 1]!;
        planDates.push(businessDate);
        if (failDates[businessDate]) throw new Error(failDates[businessDate]);
        coveredProduct.add(businessDate); coveredPromotion.add(businessDate);
        return { planPathBase64: "plan-base64" } as never;
      },
      fetch: async () => ({ manifestPathBase64: "manifest-base64" }) as never,
      import: async () => ({ batches: [{ batchId: "batch-1", rowCount: 1 }] }) as never,
      runPromotion: async () => ({ ok: true }) as never,
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    },
  };
}
/** `count` days ending at `newest`, newest first. */
function daysDown(newest: string, count: number) {
  return Array.from({ length: count }, (_, index) => new Date(Date.parse(`${newest}T00:00:00Z`) - index * 86_400_000).toISOString().slice(0, 10));
}
const sourceEventsOf = (h: Harness) => h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
const finalEventOf = (h: Harness) => h.events.find((event): event is ReportFinalEvent => event.kind === "final");

test("天猫每日自动导入：当天任务只下载昨天，昨天到位即完成，旧缺口只上报", async () => {
  const h = harness();
  const old = ["2026-11-20", "2026-12-02"];
  const covered = windowDates().filter(date => !old.includes(date) && date !== "2026-12-04");
  const pipeline = advancingPipeline(store(), new Set(covered), new Set([...covered, "2026-12-02"]));
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), { ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat });
  assert.deepEqual(pipeline.planDates, ["2026-12-04"]);
  assert.equal(result.outcome, "finished");
  assert.equal(finalEventOf(h)?.errorClass, undefined);
  assert.deepEqual(sourceEventsOf(h).map(event => [event.source, event.status, event.historyMissingDates]),
    [["product_daily", "imported", old], ["promotion_daily", "imported", ["2026-11-20"]]]);
});

test("天猫每日自动导入：昨天已有、只缺旧日期时当天任务不下载，直接完成并上报旧缺口", async () => {
  const h = harness();
  const covered = new Set(windowDates().filter(date => date !== "2026-11-20"));
  const pipeline = advancingPipeline(store(), covered, covered);
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), { ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat });
  assert.deepEqual(pipeline.planDates, []);
  assert.equal(result.outcome, "finished");
  assert.ok(sourceEventsOf(h).every(event => event.status === "duplicate" && event.historyMissingDates?.join() === "2026-11-20"));
});

test("天猫每日自动导入：补缺任务从最近的补起、每次最多 10 天，补了一部分记 partial，补完记 imported", async () => {
  const old = daysDown("2026-12-03", 11).reverse();
  const covered = new Set(windowDates().filter(date => !old.includes(date)));
  const pipeline = advancingPipeline(store(), covered, covered);
  const run = async () => {
    const h = harness();
    const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), { ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat });
    return { outcome: result.outcome, sources: sourceEventsOf(h).map(event => [event.status, event.errorClass, event.historyMissingDates]) };
  };
  assert.deepEqual(await run(), { outcome: "finished", sources: Array(2).fill(["partial", "TMALL_DAILY_HISTORY_GAP_REMAINING", ["2026-11-23"]]) });
  assert.deepEqual(pipeline.planDates, daysDown("2026-12-03", 10));
  assert.deepEqual(await run(), { outcome: "finished", sources: Array(2).fill(["imported", undefined, []]) });
  assert.deepEqual(pipeline.planDates.slice(10), ["2026-11-23"]);
});

test("天猫每日自动导入：补缺任务遇登录类失败仍需人工，即使已补上一天", async () => {
  const old = ["2026-12-02", "2026-12-03"];
  const covered = new Set(windowDates().filter(date => !old.includes(date)));
  const pipeline = advancingPipeline(store(), covered, covered, { "2026-12-02": "waiting_login：天猫店铺独立浏览器尚未登录千牛" });
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), { ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat });
  assert.equal(result.outcome, "needs_human");
  assert.ok(sourceEventsOf(h).every(event => event.status === "failed" && event.errorClass === "MANUAL_ACTION_SESSION_ABSENT"));
});

test("天猫每日自动导入：只缺推广时在商品阶段撞上登录，整条任务仍需人工，不降为普通重试", async () => {
  const pipeline = advancingPipeline(store(), new Set(windowDates()), new Set(windowDates().slice(0, -1)), { "2026-12-04": "waiting_login：天猫店铺独立浏览器尚未登录千牛" });
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), { ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat });
  assert.equal(result.outcome, "needs_human");
  assert.deepEqual(sourceEventsOf(h).map(event => [event.status, event.errorClass]), [["imported", undefined], ["failed", "MANUAL_ACTION_SESSION_ABSENT"]]);
});

/** Promotion stage that refuses a date while an unfinished manifest of another date exists, as the real one does. */
function manifestHolder(pendingDate: string | null) {
  const state = { pendingDate, promotionDates: [] as string[] };
  const runPromotion = async (options: { dates?: readonly string[] }) => {
    const date = options.dates![0]!;
    state.promotionDates.push(date);
    if (state.pendingDate && state.pendingDate !== date) throw new Error(`存在未完成的推广直连清单 ${state.pendingDate}，拒绝覆盖为 ${date}`);
    state.pendingDate = null;
    return { ok: true };
  };
  return { state, dependencies: { pendingPromotionDate: async () => state.pendingDate, runPromotion: runPromotion as never } };
}
const loginWall = "shop_identity_mismatch：页面店铺不符";

test("天猫每日自动导入：旧日期留下的推广清单先清掉再跑昨天，昨天的商品数据不被它挡住", async () => {
  const covered = new Set(windowDates().filter(date => date !== "2026-12-04"));
  const pipeline = advancingPipeline(store(), covered, new Set(covered));
  const holder = manifestHolder("2026-12-03");
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), { ...pipeline.dependencies, ...holder.dependencies, report: h.report, heartbeat: h.heartbeat });
  assert.deepEqual(pipeline.planDates, ["2026-12-04"]);
  assert.deepEqual(holder.state.promotionDates, ["2026-12-03", "2026-12-04"]);
  assert.equal(result.outcome, "finished");
  assert.deepEqual(sourceEventsOf(h).map(event => event.status), ["imported", "imported"]);
});

test("天猫每日自动导入：清旧推广清单时需人工，昨天商品已入库，本日推广与 product_master 都不再跑", async () => {
  const covered = new Set(windowDates().filter(date => date !== "2026-12-04"));
  const pipeline = advancingPipeline(store(), covered, new Set(windowDates().filter(date => date !== "2026-12-03" && date !== "2026-12-04")));
  const holder = manifestHolder("2026-12-03");
  let masterCalls = 0;
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task(), {
    ...pipeline.dependencies, ...holder.dependencies, report: h.report, heartbeat: h.heartbeat,
    runPromotion: (async (options: { dates?: readonly string[] }) => { holder.state.promotionDates.push(options.dates![0]!); throw new Error(loginWall); }) as never,
    runProductMaster: async () => { masterCalls += 1; return {} as never; },
  });
  assert.deepEqual(holder.state.promotionDates, ["2026-12-03"]);
  assert.equal(masterCalls, 0);
  assert.equal(result.outcome, "needs_human");
  assert.equal(sourceEventsOf(h).find(event => event.source === "product_daily")?.status, "imported");
});

test("天猫每日自动导入：昨天两项都已覆盖后仍抛需人工且有旧缺口时，整次 attempt 以需人工结束、不跑 product_master", async () => {
  const covered = new Set(windowDates().filter(date => date !== "2026-12-04" && date !== "2026-11-20"));
  const pipeline = advancingPipeline(store(), covered, new Set(covered));
  let masterCalls = 0;
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task(), {
    ...pipeline.dependencies, report: h.report, heartbeat: h.heartbeat,
    runPromotion: async () => { throw new Error(loginWall); },
    runProductMaster: async () => { masterCalls += 1; return {} as never; },
  });
  assert.deepEqual(sourceEventsOf(h).filter(event => event.source !== "product_master").map(event => event.status), ["imported", "imported"]);
  assert.equal(result.outcome, "needs_human");
  assert.equal(masterCalls, 0);
});

test("天猫每日自动导入：补缺时旧清单是较早选中日，续做成功后较近日普通失败，不会再对较早日跑第二次推广而误判需人工", async () => {
  const old = ["2026-12-02", "2026-12-03"];
  const covered = new Set(windowDates().filter(date => !old.includes(date)));
  const pipeline = advancingPipeline(store(), covered, new Set(covered));
  const holder = manifestHolder("2026-12-02");
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), {
    ...pipeline.dependencies, ...holder.dependencies, report: h.report, heartbeat: h.heartbeat,
    runPromotion: (async (options: { dates?: readonly string[] }) => {
      const date = options.dates![0]!;
      holder.state.promotionDates.push(date);
      if (date === "2026-12-03") { holder.state.pendingDate = date; throw new Error("fetch failed"); } // Ordinary timeout leaves a new manifest.
      if (holder.state.pendingDate && holder.state.pendingDate !== date) throw new Error("推广已有覆盖但仍有活动清单，需核验原任务后安全续接，禁止按无缺口跳过");
      holder.state.pendingDate = null;
      return { ok: true };
    }) as never,
  });
  assert.notEqual(result.outcome, "needs_human");
  assert.deepEqual(holder.state.promotionDates, ["2026-12-02", "2026-12-03"]);
});

test("天猫每日自动导入：旧清单早于 90 天窗口时仍先续做它，再完成昨天的推广，计划起点包含清单日期", async () => {
  const covered = new Set(windowDates().filter(date => date !== "2026-12-04"));
  const pipeline = advancingPipeline(store(), covered, new Set(covered));
  const holder = manifestHolder("2026-08-31");
  const ranges: Array<[string, string | undefined]> = [];
  const inner = holder.dependencies.runPromotion as unknown as (options: { dates?: readonly string[] }) => Promise<unknown>;
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    ...pipeline.dependencies, ...holder.dependencies, report: h.report, heartbeat: h.heartbeat,
    runPromotion: (async (options: { dates?: readonly string[]; planStartDate?: string }) => {
      ranges.push([options.dates![0]!, options.planStartDate]);
      return inner(options);
    }) as never,
  });
  assert.equal(result.outcome, "finished");
  assert.deepEqual(ranges, [["2026-08-31", "2026-08-31"], ["2026-12-04", "2026-09-06"]]);
});

test("天猫每日自动导入：复查读取 503 时，另一来源撞上登录的需人工信号带给两个来源", async () => {
  const s = store();
  let reads = 0;
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }) as never,
    fetchCoverage: async () => { if (++reads > 1) throw new Error("HTTP 503"); return { productDailyDates: [], promotionDates: [] }; },
    plan: async () => { throw new Error("waiting_login：天猫店铺独立浏览器尚未登录千牛"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(result.outcome, "needs_human");
  assert.deepEqual(sourceEventsOf(h).map(event => [event.status, event.errorClass]), Array(2).fill(["failed", "MANUAL_ACTION_SESSION_ABSENT"]));
});

test("天猫每日自动导入：补缺任务每个 attempt 最多补 10 个缺口日", async () => {
  const h = harness();
  const s = store();
  const planDates: string[] = [];
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }), // Every day in the 90-day window is missing both times (never closes).
    plan: async (argv: string[]) => {
      const businessDate = argv[argv.indexOf("--start-date") + 1]!;
      planDates.push(businessDate);
      return { ok: true, stage: "plan", planPath: "unused", planPathBase64: "plan-base64", dates: [], startDate: businessDate, endDate: businessDate, promotionDates: [], truncated: false } as never;
    },
    fetch: async () => ({ ok: true, stage: "fetch", manifestPath: "unused", manifestPathBase64: "manifest-base64", downloaded: 0, rows: 0, reusedExistingFiles: 0 }) as never,
    import: async () => ({ ok: true, stage: "import", resultPath: "unused", dates: [], counts: {}, targetDateCount: 0, processedDateCount: 0, coverageConfirmed: true, batches: [] }) as never,
    runPromotion: async () => ({ ok: true }) as never,
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  // Never more than 10 gap days per attempt, newest first.
  assert.deepEqual(planDates, daysDown("2026-12-04", 10));
  assert.equal(result.outcome, "failed"); // Coverage never closes -- remaining gap after the attempt's own 10 days.
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.ok(sourceEvents.every(event => event.errorClass === "TMALL_DAILY_HISTORY_GAP_REMAINING"));
});

test("天猫每日自动导入：需人工的失败立即停止，不再碰第二个缺口日；普通失败连续 3 天才停", async () => {
  const s = store();
  const run = async (message: string) => {
    const planDates: string[] = [];
    const h = harness();
    const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
      ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
      fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
      plan: async (argv: string[]) => { planDates.push(argv[argv.indexOf("--start-date") + 1]!); throw new Error(message); },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    });
    return { planDates, outcome: result.outcome };
  };
  assert.deepEqual(await run("shop_identity_mismatch：页面店铺不符"), { planDates: ["2026-12-04"], outcome: "needs_human" });
  assert.deepEqual(await run("fetch failed"), { planDates: ["2026-12-04", "2026-12-03", "2026-12-02"], outcome: "failed" });
});

/** One history attempt over `missing` days; `plan` fails on the days `fails` picks. */
async function historyAttempt(missing: string[], fails: (date: string) => boolean, clock?: () => number) {
  const covered = new Set(windowDates().filter(date => !missing.includes(date)));
  const pipeline = advancingPipeline(store(), covered, covered, Object.fromEntries(missing.filter(fails).map(date => [date, "fetch failed"])));
  const h = harness();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], scope: "history" }), { ...pipeline.dependencies, clock, report: h.report, heartbeat: h.heartbeat });
  return { outcome: result.outcome, planDates: pipeline.planDates, events: sourceEventsOf(h) };
}

test("天猫每日自动导入：覆盖窗口为截至昨天 90 天", async () => {
  const ranges: string[][] = [];
  const h = harness();
  await runTmallDailyAutoimportTask(task({ sources: ["product_daily"] }), {
    ...advancingPipeline(store(), new Set(), new Set()).dependencies,
    fetchCoverage: (async (options: { startDate: string; endDate: string }) => {
      ranges.push([options.startDate, options.endDate]);
      return { productDailyDates: windowDates(), promotionDates: windowDates() };
    }) as never,
    report: h.report, heartbeat: h.heartbeat,
  });
  assert.deepEqual(ranges, [["2026-09-06", "2026-12-04"]]);
});

test("天猫每日自动导入：补缺满 6 分钟不再开始新的一天；成功一天即重新计数连续失败", async () => {
  let now = 0;
  const slow = await historyAttempt(daysDown("2026-12-03", 8), () => false, () => (now += 4 * 60_000));
  assert.deepEqual(slow.planDates, daysDown("2026-12-03", 2));
  assert.deepEqual(slow.events.map(event => event.status), ["partial", "partial"]);
  const failing = ["2026-12-03", "2026-12-02", "2026-11-30", "2026-11-29", "2026-11-28"];
  const reset = await historyAttempt(daysDown("2026-12-03", 8), date => failing.includes(date));
  assert.deepEqual(reset.planDates, daysDown("2026-12-03", 6));
});

test("天猫每日自动导入：只试了更早日期且毫无进展时当天收尾；含近 45 天日期失败仍按失败", async () => {
  const old = ["2026-09-10", "2026-09-11"];
  const closed = await historyAttempt(old, () => true);
  assert.equal(closed.outcome, "finished");
  assert.deepEqual(closed.events.map(event => [event.status, event.stage, event.errorClass?.startsWith("TMALL_DAILY_"), event.rowCount, event.historyMissingDates]),
    Array(2).fill(["duplicate", "old_days_unavailable", true, 0, old]));
  // 2026-10-21 is the oldest day of the 45-day range.
  const recent = await historyAttempt(["2026-09-10", "2026-10-21"], () => true);
  assert.equal(recent.outcome, "failed");
  assert.deepEqual(recent.events.map(event => event.status), ["failed", "failed"]);
  const some = await historyAttempt(old, date => date === "2026-09-10");
  assert.deepEqual(some.events.map(event => event.status), ["partial", "partial"]);
});

test("天猫每日自动导入：关键词报表补缺同样最多 10 天、连续 3 次失败即停、更早日期当天收尾", async () => {
  const run = async (missing: string[]) => {
    const asked: string[] = [];
    const h = harness();
    await runTmallDailyAutoimportTask(task({ sources: ["promotion_keyword"], scope: "history" }), {
      ...advancingPipeline(store(), new Set(), new Set()).dependencies,
      fetchKeywordCoverage: (async () => ({ coveredDates: [], missingDates: missing })) as never,
      runPromotionKeyword: (async (options: { businessDate: string }) => { asked.push(options.businessDate); throw new Error("fetch failed"); }) as never,
      report: h.report, heartbeat: h.heartbeat,
    });
    return { asked, event: sourceEventsOf(h)[0] };
  };
  const recent = await run(daysDown("2026-12-03", 12).reverse());
  assert.deepEqual(recent.asked, daysDown("2026-12-03", 3));
  assert.equal(recent.event?.status, "failed");
  const old = await run(["2026-09-10"]);
  assert.deepEqual([old.event?.status, old.event?.stage, old.event?.historyMissingDates], ["duplicate", "old_days_unavailable", ["2026-09-10"]]);
});

test("天猫每日自动导入：反审 2026-12 第 2 轮 应修3 -- B/C 成功但 P 失败时，重读覆盖证实商品日仍有缺口才算失败，不提前标 imported", async () => {
  // Every started day's B/C succeeds but its P fails with an ordinary error,
  // which does not stop the next day. product_daily must NOT be reported
  // imported just because B/C happened to succeed: the post-loop recheck still
  // shows the rest of the window missing.
  const h = harness();
  const s = store();
  const now = new Date("2026-12-05T03:00:00+08:00");
  void now;
  const closedProductDates = new Set<string>(); // Days whose B/C actually ran and succeeded.
  let promotionCallCount = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], planDate: "2026-12-05", scope: "history" }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [...closedProductDates], promotionDates: [] }), // Promotion never closes at all.
    plan: async (argv: string[]) => {
      const businessDate = argv[argv.indexOf("--start-date") + 1]!;
      closedProductDates.add(businessDate); // B/C for this day succeeds.
      return { ok: true, stage: "plan", planPath: "unused", planPathBase64: "plan-base64", dates: [], startDate: businessDate, endDate: businessDate, promotionDates: [], truncated: false } as never;
    },
    fetch: async () => ({ ok: true, stage: "fetch", manifestPath: "unused", manifestPathBase64: "manifest-base64", downloaded: 1, rows: 1, reusedExistingFiles: 0 }) as never,
    import: async () => ({ ok: true, stage: "import", resultPath: "unused", dates: [], counts: {}, targetDateCount: 1, processedDateCount: 1, coverageConfirmed: true, batches: [{ businessDate: "2026-12-04", batchId: "batch-1", rowCount: 1, status: "imported", storeKey: s.storeKey }] }) as never,
    runPromotion: async () => { promotionCallCount += 1; throw new Error("天猫推广阶段超过 10 分钟未完成，已失败关闭"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(promotionCallCount, 3);
  assert.deepEqual([...closedProductDates], ["2026-12-04", "2026-12-03", "2026-12-02"]);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  // product_daily filled three days but still misses the rest: partial, never
  // imported just because the days that did run succeeded on their B/C half.
  assert.equal(sourceEvents.find(event => event.source === "product_daily")?.status, "partial");
  assert.equal(sourceEvents.find(event => event.source === "product_daily")?.errorClass, "TMALL_DAILY_HISTORY_GAP_REMAINING");
  assert.equal(sourceEvents.find(event => event.source === "promotion_daily")?.status, "failed");
});

test("天猫每日自动导入：反审 2026-12 第 2 轮 应修4 -- 商品日与推广日的缺口判定互相独立，一边缺口不拖累另一边", async () => {
  const h = harness();
  const s = store();
  // promotion_daily never closes; product_daily closes as soon as the one
  // gap day's own B/C runs (and no P is ever attempted since the fake
  // coverage never shows a product gap on the very first read already --
  // this isolates the "only promotion has a remaining gap" case).
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"], planDate: "2026-12-05" }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({
      // Product fully covered from the very first read (no product gap at
      // all); promotion is missing every day in the window.
      productDailyDates: windowDates(),
      promotionDates: [],
    }),
    plan: async (argv: string[]) => {
      const businessDate = argv[argv.indexOf("--start-date") + 1]!;
      return { ok: true, stage: "plan", planPath: "unused", planPathBase64: "plan-base64", dates: [], startDate: businessDate, endDate: businessDate, promotionDates: [], truncated: false } as never;
    },
    fetch: async () => ({ ok: true, stage: "fetch", manifestPath: "unused", manifestPathBase64: "manifest-base64", downloaded: 0, rows: 0, reusedExistingFiles: 0 }) as never,
    import: async () => ({ ok: true, stage: "import", resultPath: "unused", dates: [], counts: {}, targetDateCount: 0, processedDateCount: 0, coverageConfirmed: true, batches: [] }) as never,
    runPromotion: async () => ({ ok: true }) as never, // Succeeds, but the fake coverage never reflects that -- simulates a stuck promotion pipeline.
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  // product_daily has no remaining gap at all -> imported, even though
  // promotion_daily still has a full-window gap.
  assert.equal(sourceEvents.find(event => event.source === "product_daily")?.status, "imported");
  assert.equal(sourceEvents.find(event => event.source === "promotion_daily")?.status, "failed");
  assert.equal(sourceEvents.find(event => event.source === "promotion_daily")?.errorClass, "TMALL_DAILY_YESTERDAY_MISSING");
  // Partial: one source succeeded, the other failed -> overall "finished" (partial).
  assert.equal(result.outcome, "finished");
});

test("天猫每日自动导入：反审 2026-12 第 2 轮 应修5 -- product_daily 已出现 needs_human 时 product_master 不再跑，直接记 failed 并沿用同一 errorClass", async () => {
  const h = harness();
  const s = store();
  let runProductMasterCalls = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily", "product_master"] }), {
    root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
    plan: async () => { throw new Error('shop_identity_mismatch：页面未显示受控店铺"亿玖"，已停止导出'); },
    runProductMaster: async () => { runProductMasterCalls += 1; return { ok: true, stage: "product_master", status: "imported", storeKey: s.storeKey, shopName: s.shopName, snapshotDate: "2026-12-04", batchId: "batch-m", rowCount: 1, warningCount: 0, browserClosure: { ok: true, status: "closed" } } as never; },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(runProductMasterCalls, 0); // M was never attempted -- the session is already suspect.
  assert.equal(result.outcome, "needs_human");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  const productMasterEvent = sourceEvents.find(event => event.source === "product_master");
  assert.equal(productMasterEvent?.status, "failed");
  assert.equal(productMasterEvent?.stage, "skipped_needs_human");
  if (result.outcome === "needs_human") assert.equal(productMasterEvent?.errorClass, result.errorClass);
});

test("天猫每日自动导入：withStageHeartbeat -- work() 本身成功结束时，期间 ticker 捕获的 409 在 work() 结束后才抛出（反审 2026-12 第 2 轮 可选10）", async () => {
  let heartbeatCalls = 0;
  const heartbeat = async () => {
    heartbeatCalls += 1;
    if (heartbeatCalls >= 2) throw new AttemptNotCurrent(); // The first periodic tick (after the leading call) hits 409.
  };
  let workFinished = false;
  await assert.rejects(
    () => withStageHeartbeat(heartbeat, async () => {
      // Outlive at least one ticker tick (5ms interval in this test) before
      // resolving -- the long-running stage itself is never interrupted
      // mid-flight, only the *next* call to withStageHeartbeat sees the 409.
      await new Promise(resolve => setTimeout(resolve, 30));
      workFinished = true;
      return "stage result";
    }, 5),
    AttemptNotCurrent,
  );
  assert.equal(workFinished, true); // work() ran to completion despite the mid-stage 409.
});

test("天猫每日自动导入：withStageHeartbeat -- work() 自身失败时优先抛出 work() 的错误，不被 ticker 的陈旧捕获掩盖", async () => {
  let heartbeatCalls = 0;
  const heartbeat = async () => {
    heartbeatCalls += 1;
    if (heartbeatCalls >= 2) throw new AttemptNotCurrent();
  };
  await assert.rejects(
    () => withStageHeartbeat(heartbeat, async () => {
      await new Promise(resolve => setTimeout(resolve, 30));
      throw new Error("天猫推广阶段超过 10 分钟未完成，已失败关闭");
    }, 5),
    /天猫推广阶段超过/,
  );
});

test("天猫每日自动导入：runTmallDailyAutoimportTask 端到端 -- 一次 withStageHeartbeat 的起始心跳已是 409 时，该阶段的 work() 整体不被调用，也不再回报", async () => {
  // heartbeatCalls: #1 top-level leading call, #2 ensureSession's own
  // withStageHeartbeat leading call, #3 the daily gap loop's own
  // withStageHeartbeat leading call (wrapping plan+fetch+import) -- 409 on
  // call #3 means `plan` itself is never invoked at all (the leading
  // `await heartbeat()` inside withStageHeartbeat throws before `work()`
  // is ever called).
  const h = harness();
  const s = store();
  let heartbeatCalls = 0;
  let planCalls = 0;
  await assert.rejects(
    () => runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report,
      heartbeat: async () => {
        heartbeatCalls += 1;
        if (heartbeatCalls >= 3) throw new AttemptNotCurrent();
      },
      ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
      fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
      plan: async () => { planCalls += 1; throw new Error("must not be reached: the leading heartbeat for this stage already threw 409"); },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    AttemptNotCurrent,
  );
  assert.equal(planCalls, 0);
  assert.equal(h.events.length, 0);
});

test("天猫每日自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  const s = store();
  await assert.rejects(
    () => runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report,
      heartbeat: async () => { throw new AttemptNotCurrent(); },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

test("天猫每日自动导入：任务店铺与受控账号不一致时拒绝", async () => {
  const h = harness();
  const s = store();
  await assert.rejects(
    runTmallDailyAutoimportTask(task({ accountKey: "tmall-lili" }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report, heartbeat: h.heartbeat,
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    /不一致/,
  );
});

test("天猫每日自动导入：调度器层 409 AttemptNotCurrent 时心跳停止上报", async () => {
  const h = harness();
  const s = store();
  let heartbeatCalls = 0;
  await assert.rejects(
    () => runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
      root: process.cwd(), store: s, pendingPromotionDate: async () => null, report: h.report,
      heartbeat: async () => { heartbeatCalls += 1; if (heartbeatCalls >= 2) throw new AttemptNotCurrent(); },
      runProductMaster: async (input: { forced: boolean }) => {
        void input;
        throw new Error("unused"); // heartbeat inside withStageHeartbeat already throws before this would matter in a real call; this test only exercises the top-level heartbeat gate.
      },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

// --- Real downloaded file: exercises the actual import request construction
// (multipart form built from a real 生意参谋 product-daily XLS's bytes) with
// only the HTTP call itself stubbed -- per 方案 测试要求. The fixture file is
// a read-only copy of a real past download (never committed to the repo);
// set TERUISI_TMALL_FIXTURE_DIR to the directory containing it
// (product-daily-real.xls) to run this. Skipped (not failed) when the
// directory or file is absent, since it only exists on this machine's own
// prior download history.
const fixtureDir = process.env.TERUISI_TMALL_FIXTURE_DIR;

async function fixturePath(name: string): Promise<string | null> {
  if (!fixtureDir) return null;
  const full = path.join(fixtureDir, name);
  try { await readFile(full); return full; } catch { return null; }
}

test("天猫每日自动导入：真实生意参谋商品日数据 XLS 经 verifiedReceipts + runTmallMultiStoreImport 真实多部分表单构造（导入 HTTP 用替身）", { skip: !fixtureDir }, async () => {
  const sourcePath = await fixturePath("product-daily-real.xls");
  if (!sourcePath) { return; } // Fixture file itself missing on this machine -- skip without failing.
  // `createTmallDownloadReceipt`'s own directory check resolves the store
  // from the *real* registry (config/tmall-store-accounts.json), which still
  // points at this machine's real downloadDir -- writing a fixture there
  // would violate "只读复制真实样本文件". `verifiedReceipts`/
  // `runTmallMultiStoreImport` both take an explicit `store`/`stores`
  // parameter instead of re-resolving the registry, so a throwaway temp
  // directory standing in for that store's downloadDir exercises the exact
  // same real sha256/size verification and real multipart import request
  // construction without ever touching the registry-coupled wrapper or the
  // real downloadDir.
  const businessDate = "2026-07-28";
  const tempDownloadDir = await mkdtemp(path.join(os.tmpdir(), "tmall-daily-fixture-"));
  try {
    const fileName = `【生意参谋平台】商品_全部_${businessDate}_${businessDate}.xls`;
    const destinationPath = path.join(tempDownloadDir, fileName);
    const realBytes = await readFile(sourcePath);
    await writeFile(destinationPath, realBytes);
    const fixtureStore = store({ browser: { ...store().browser, downloadDir: tempDownloadDir } });
    // Real inspectTmallImportBytes call -- the actual content/date/shopName
    // check the real B/C stage runs, not a stand-in -- used to build a
    // receipt in the exact shape createTmallDownloadReceipt's own real
    // implementation produces (version/storeKey/shopName/businessDate/
    // fileName/sha256/size/downloadedAt), minus only its registry-coupled
    // directory check.
    const sha256 = createHash("sha256").update(realBytes).digest("hex");
    const receiptPath = `${destinationPath}.tmall-receipt.json`;
    await writeFile(receiptPath, JSON.stringify({
      version: 1, storeKey: fixtureStore.storeKey, shopName: fixtureStore.shopName, businessDate,
      fileName, sha256, size: realBytes.byteLength, downloadedAt: new Date().toISOString(),
    }));
    const receipts = await verifiedReceipts(fixtureStore, [receiptPath]);
    const selected = selectReceiptForDate(receipts, businessDate);
    assert.ok(selected);
    // The real file's own bytes survived the whole receipt round-trip unmodified.
    assert.equal(createHash("sha256").update(selected!.bytes).digest("hex"), sha256);
    const inspected = await inspectTmallImportBytes({
      source: "tmall_product_daily", bytes: selected!.bytes, fileName: path.basename(selected!.filePath),
      fileSizeBytes: selected!.bytes.byteLength, shopName: fixtureStore.shopName,
      expectedStartDate: businessDate, expectedEndDate: businessDate,
    });
    assert.deepEqual(inspected.errors, []);
    assert.ok(inspected.totals.rowCount > 0);
    // Real multipart FormData construction via the production
    // runTmallMultiStoreImport -> importReceipt path, built from the real
    // file's own bytes -- only the injected HTTP request is stubbed (never
    // a real network call), and only `stores`/coverage are injected (never
    // the import request construction itself).
    const captured: { form: FormData | undefined } = { form: undefined };
    const request = (async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/netshop/product-performance")) {
        const query = new URL(url).searchParams;
        return Response.json({ requestedPeriod: { startDate: query.get("startDate"), endDate: query.get("endDate") },
          coverage: { actualDates: [businessDate] } });
      }
      captured.form = init!.body as FormData;
      return Response.json({
        ok: true, status: "imported", message: "ok",
        batch: { id: "batch-real-product-daily", source: "tmall_product_daily", dataset: "spu_daily", platform: "天猫",
          shopName: fixtureStore.shopName, status: "completed", warningCount: 0, rowCount: inspected.totals.rowCount,
          dateMin: businessDate, dateMax: businessDate },
        verification: { verified: true, rowCount: inspected.totals.rowCount, dataset: "spu_daily", platform: "天猫",
          shopName: fixtureStore.shopName, dateMin: businessDate, dateMax: businessDate },
      }, { status: 201 });
    }) as typeof fetch;
    const imported = await runTmallMultiStoreImport(
      { baseUrl: "http://localhost:3000", storeKey: fixtureStore.storeKey, endDate: businessDate, dates: [businessDate], receiptPaths: [receiptPath], dryRun: false },
      [fixtureStore], request,
    );
    assert.equal(imported.audit.items[0]?.status, "imported");
    assert.equal(imported.audit.items[0]?.batchId, "batch-real-product-daily");
    if (!captured.form) throw new Error("request stub was never called");
    const capturedFile = captured.form.get("file") as File;
    const capturedBytes = new Uint8Array(await capturedFile.arrayBuffer());
    assert.equal(capturedBytes.byteLength, realBytes.byteLength);
    assert.deepEqual(capturedBytes, new Uint8Array(realBytes));
  } finally {
    await rm(tempDownloadDir, { recursive: true, force: true }).catch(() => undefined);
  }
});

test("天猫每日自动导入：真实推广报表 ZIP / M 分批 xlsx 样本存在性说明（方案要求7，未自带校验函数的格式直接验证样本可读）", { skip: !fixtureDir }, async () => {
  const promotionZip = await fixturePath("promotion-report-real.zip");
  const masterBatch = await fixturePath("product-master-batch-real.xlsx");
  if (!promotionZip && !masterBatch) { return; }
  if (promotionZip) {
    const bytes = await readFile(promotionZip);
    assert.ok(bytes.byteLength > 0);
    // ZIP local file header magic.
    assert.equal(bytes[0], 0x50); assert.equal(bytes[1], 0x4b);
  }
  if (masterBatch) {
    const bytes = await readFile(masterBatch);
    assert.ok(bytes.byteLength > 0);
    // XLSX is a ZIP container -- same magic bytes.
    assert.equal(bytes[0], 0x50); assert.equal(bytes[1], 0x4b);
  }
});
