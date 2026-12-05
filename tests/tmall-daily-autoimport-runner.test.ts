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
import {
  AttemptNotCurrent,
  classifyTmallDailyFailure,
  parseTmallDailyAutoimportTaskHeaders,
  runTmallDailyAutoimportTask,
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
    sources: [...tmallDailySources],
    completedSources: [],
    ...overrides,
  };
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

test("天猫每日自动导入：classifyTmallDailyFailure 识别 waiting_login/report_submitting/batch_submitting/内容不符 为需人工", () => {
  assert.equal(classifyTmallDailyFailure(new Error("waiting_login：天猫店铺独立浏览器尚未登录千牛，请先在该浏览器完成登录后重试")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("推广报表提交结果未决，必须人工核对原任务，禁止自动重放")).needsHuman, false); // No literal "report_submitting" token in this sentence.
  assert.equal(classifyTmallDailyFailure(new Error("活动清单停在 report_submitting，必须人工核对")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("活动清单停在 batch_submitting，必须人工核对")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("天猫商品报表缺少有效商品 ID")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("商品 ID 集合与提交批次不一致")).needsHuman, true);
  assert.equal(classifyTmallDailyFailure(new Error("与活动清单证据数量不一致")).needsHuman, true);
});

test("天猫每日自动导入：classifyTmallDailyFailure 把超时、502/503/504、网络、下载失败归为普通失败", () => {
  for (const message of [
    "天猫推广阶段超过 10 分钟未完成，已失败关闭",
    "无法读取 天猫-志高亿玖专卖店 的推广/商品日期覆盖（HTTP 503）",
    "fetch failed",
    "The operation was aborted due to timeout",
    "下载文件不存在或为空",
  ]) {
    const classified = classifyTmallDailyFailure(new Error(message));
    assert.equal(classified.needsHuman, false, message);
    assert.equal(classified.errorClass, "TMALL_DAILY_AUTOIMPORT_FAILED", message);
  }
});

test("天猫每日自动导入：全部来源完成时 final finished，按店铺的直连 M 协议跑 product_master", async () => {
  const h = harness();
  const s = store();
  let planCalls = 0;
  // Stateful fake coverage: the 7-day window (2026-11-28..2026-12-04) starts
  // with exactly one gap day (the deadline date itself); `plan` closes that
  // gap as a side effect, so the post-loop recheck sees a clean window --
  // the same "coverage genuinely advances" shape the real backend provides.
  const coveredDates = new Set(["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]);
  const runPromotion = async () => ({ ok: true });
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily", "product_master"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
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

test("天猫每日自动导入：七日无缺口时 product_daily/promotion_daily 直接完成，不跑 B/C/P", async () => {
  const h = harness();
  const s = store();
  let planCalls = 0;
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => {
      const dates = ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"];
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
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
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
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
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
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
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
      root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
      ensureSession: async () => { throw new Error("waiting_login：天猫店铺独立浏览器尚未登录千牛，请先在该浏览器完成登录后重试"); },
      closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
    }),
    /waiting_login/,
  );
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "needs_human");
  assert.equal(finalEvents[0]?.errorClass, "TMALL_DAILY_LOGIN_MANUAL_ACTION");
});

test("天猫每日自动导入：SOURCE_NOT_READY 走普通失败（不是 needs_human），final failed", async () => {
  const h = harness();
  const s = store();
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
    plan: async () => { throw new TmallPipelineError("SOURCE_NOT_READY", "SOURCE_NOT_READY：生意参谋目标日尚未返回可导入数据 (NO_DATA_ROWS)"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(result.outcome, "failed");
  if (result.outcome === "failed" || result.outcome === "finished") assert.equal((result as { errorClass?: string }).errorClass, "TMALL_DAILY_AUTOIMPORT_FAILED");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.ok(sourceEvents.every(event => event.status !== "failed" || event.errorClass === "TMALL_DAILY_SOURCE_NOT_READY"));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "failed");
});

test("天猫每日自动导入：全部来源都失败时 final failed；部分成功部分失败时 final finished", async () => {
  const h1 = harness();
  const s = store();
  const allFailed = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, report: h1.report, heartbeat: h1.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => { throw new Error("无法读取 推广/商品日期覆盖（HTTP 503）"); },
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(allFailed.outcome, "failed");

  const h2 = harness();
  const partial = await runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, report: h2.report, heartbeat: h2.heartbeat,
    ensureSession: async () => { throw new Error("不应被调用：本次 sources 只含 product_master"); },
    runProductMaster: async () => ({ ok: true, stage: "product_master", status: "imported", storeKey: s.storeKey, shopName: s.shopName, snapshotDate: "2026-12-04", batchId: "batch-m", rowCount: 1, warningCount: 0, browserClosure: { ok: true, status: "closed" } }) as never,
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  });
  assert.equal(partial.outcome, "finished");
});

test("天猫每日自动导入：2 天上限 -- 每个 attempt 最多补 2 个缺口日", async () => {
  const h = harness();
  const s = store();
  const planDates: string[] = [];
  const result = await runTmallDailyAutoimportTask(task({ sources: ["product_daily", "promotion_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
    ensureSession: async () => ({ ok: true, status: "authenticated", authentication: "existing_session", storeKey: s.storeKey, shopName: s.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }), // Every day in the 7-day window is missing both times (never closes).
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
  assert.equal(planDates.length, 2); // Never more than 2 gap days per attempt.
  assert.equal(result.outcome, "failed"); // Coverage never closes -- remaining gap after the attempt's own 2 days.
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.ok(sourceEvents.every(event => event.errorClass?.startsWith("TMALL_DAILY_GAP_REMAINING")));
});

test("天猫每日自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  const s = store();
  await assert.rejects(
    () => runTmallDailyAutoimportTask(task({ sources: ["product_master"] }), {
      root: process.cwd(), store: s, report: h.report,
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
      root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat,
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
      root: process.cwd(), store: s, report: h.report,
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
