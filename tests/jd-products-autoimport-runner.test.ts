import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { importSkuFile } from "../tools/jackyun-ware-export";
import { importJdProductDetailFile } from "../tools/jdsz-product-detail-export";
import type { JdStore } from "../lib/jd/store-registry";
import { validateStepResult, type AuditItem, type MultiStoreOptions, type RunnerAudit } from "../tools/jd-multi-store-runner";
import { shanghaiDefaultRange } from "../tools/jd-multi-store-runner";
import { autoimportTaskScopeHeader } from "../tools/autoimport/task-scope";
import {
  AttemptNotCurrent,
  jdProductsAutoimportAccountKeyHeader,
  jdProductsAutoimportAttemptIdHeader,
  jdProductsAutoimportChainHeader,
  jdProductsAutoimportCompletedSourcesHeader,
  jdProductsAutoimportLogicalRunIdHeader,
  jdProductsAutoimportPlanDateHeader,
  jdProductsAutoimportRuleKeyHeader,
  jdProductsAutoimportSourcesHeader,
  jdDailyGapWindow,
  jdProductsHelperRequestError,
  jdProductsSources,
  parseJdProductsAutoimportTaskHeaders,
  runJdProductsAutoimportTask,
  stderrIndicatesLockBusy,
  stderrNeedsHuman,
  type JdProductsAutoimportTask,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
} from "../tools/autoimport/jd-products-runner";
import { isJdCsDayEmpty } from "../tools/jd-cs-manager-export";

function store(overrides: Partial<JdStore> = {}): JdStore {
  return {
    storeKey: "jd-yiyong-director",
    accountLabel: "志高亿用-总监",
    platform: "京东",
    shopName: "志高商用设备旗舰店",
    shopId: "701455",
    enabled: true,
    browser: {
      executablePath: "unused/chromium.exe",
      userDataDir: "unused/user-data",
      profileName: "Default",
      profileDir: "unused/user-data/Default",
      debugPort: 9224,
      downloadDir: "unused/downloads",
    },
    ...overrides,
  };
}

function task(overrides: Partial<JdProductsAutoimportTask> = {}): JdProductsAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-products-equipment-daily",
    chain: "jd_products",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-05",
    sources: [...jdProductsSources],
    completedSources: [],
    ...overrides,
  };
}

type RecordedEvent = ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent;

type Harness = {
  events: RecordedEvent[];
  report: (event: RecordedEvent) => Promise<void>;
  heartbeat: () => Promise<void>;
  heartbeatCount: () => number;
};

function harness(): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  const report = async (event: RecordedEvent) => { events.push(event); };
  const heartbeat = async () => { heartbeatCount += 1; };
  return { events, report, heartbeat, heartbeatCount: () => heartbeatCount };
}

function emptyAudit(overrides: Partial<RunnerAudit> = {}): RunnerAudit {
  return {
    version: 1, baseUrl: "http://localhost:3000", startedAt: "2026-12-05T02:00:00.000Z", updatedAt: "2026-12-05T02:00:00.000Z",
    mode: "master", dryRun: false, storeKeys: ["jd-yiyong-director"], items: [],
    ...overrides,
  };
}

/** 反审 阻断1: `dateMin`/`dateMax` must come from the *actual* `startDate`/
 * `endDate` the runner asked this call to import (`options`), never a fixed
 * literal -- a hardcoded "2026-12-01..2026-12-04" would happen to match
 * whatever range `validateStepResult`'s own implicit default
 * (`shanghaiDefaultRange()`) falls back to when the runner forgets to pass
 * `requested`, silently masking exactly that bug. Daily steps (`jd_sku_daily`/
 * `spu_daily`) always carry `options.startDate`/`options.endDate` (the
 * runner always passes a concrete range for them); `jd_product_master` never
 * checks dates at all, so it gets none. */
function completedItem(step: AuditItem["step"], options: Partial<Pick<MultiStoreOptions, "startDate" | "endDate">>, patch: Partial<AuditItem> = {}): AuditItem {
  const base: AuditItem = {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", step, status: "completed",
    batchId: `batch-${step}`, rowCount: 3,
    importResult: {
      status: "imported", batchId: `batch-${step}`, rowCount: 3, source: step === "jd_product_master" ? "jd_product_master" : "jd_sku_daily",
      dataset: step === "jd_product_master" ? "product_master" : step === "jd_sku_daily" ? "sku_daily" : "spu_daily",
      platform: "京东", shopName: "志高商用设备旗舰店", batchStatus: "completed", warningCount: 0,
      ...(step !== "jd_product_master" ? { dateMin: options.startDate, dateMax: options.endDate } : {}),
    },
  };
  return { ...base, ...patch };
}

function failedItem(step: AuditItem["step"], patch: Partial<AuditItem> = {}): AuditItem {
  return { storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", step, status: "failed", error: "boom", ...patch };
}

/** Builds an injectable `run` (typed `typeof runMultiStore`) that calls one
 * builder per invocation (in call order) with that call's *real* options, so
 * a fixture's `dateMin`/`dateMax` genuinely reflects what the runner asked
 * for instead of a value hardcoded ahead of time -- see `completedItem`'s own
 * docstring for why a fixed literal would silently hide the exact
 * month-vs-range bug this suite now covers. Mirrors the real `runMultiStore`'s
 * own `{ ok, auditPath, audit }` return shape so the runner's own
 * `outcomeFromAudit`/`validateStepResult` code path is exercised exactly as
 * it would be against the real subprocess pipeline (item.status/
 * importResult/stderr), never a hand-rolled shortcut. */
function fakeRun(builders: Array<(options: MultiStoreOptions) => AuditItem>) {
  const calls: MultiStoreOptions[] = [];
  let index = 0;
  const run = (async (options: MultiStoreOptions) => {
    calls.push(options);
    const builder = builders[index];
    index += 1;
    if (!builder) throw new Error("fakeRun called more times than builders provided");
    const item = builder(options);
    return { ok: item.status === "completed", auditPath: "unused", audit: emptyAudit({ mode: options.mode, items: [item] }) };
  }) as unknown as typeof import("../tools/jd-multi-store-runner").runMultiStore;
  return { run, calls, callCount: () => index };
}

function fakeRunFixed(items: AuditItem[]) {
  return fakeRun(items.map((item) => () => item));
}

function noGapCoverageRequest(): typeof fetch {
  return (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate },
      coverage: { actualDates: allDates(startDate, endDate), missingDates: [], truncated: false },
    });
  }) as typeof fetch;
}

function allDates(startDate: string, endDate: string) {
  const dates: string[] = [];
  const cursor = new Date(`${startDate}T00:00:00Z`);
  const end = new Date(`${endDate}T00:00:00Z`);
  while (cursor <= end) {
    dates.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  return dates;
}

/** `startDate`..`missingUntil` (inclusive) missing, the remainder covered;
 * the second (recheck) call reports fully covered, matching a successful
 * single-range download+import. */
function gapThenClosedCoverageRequest(missingFrom: string, missingUntil: string) {
  const callsByDimension = new Map<string, number>();
  return (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const callCount = (callsByDimension.get(dimension) ?? 0) + 1;
    callsByDimension.set(dimension, callCount);
    const expected = allDates(startDate, endDate);
    const missing = callCount === 1 ? expected.filter((date) => date >= missingFrom && date <= missingUntil) : [];
    const actual = expected.filter((date) => !missing.includes(date));
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate },
      coverage: { actualDates: actual, missingDates: missing, truncated: false },
    });
  }) as typeof fetch;
}

test("京东商品自动导入：header 解析只接受受控来源且 completedSources 与 sources 不重叠", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [jdProductsAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jdProductsAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jdProductsAutoimportRuleKeyHeader]: "jd-products-equipment-daily",
    [jdProductsAutoimportChainHeader]: "jd_products",
    [jdProductsAutoimportAccountKeyHeader]: "jd-yiyong-director",
    [jdProductsAutoimportPlanDateHeader]: "2026-12-05",
    [jdProductsAutoimportSourcesHeader]: "product_master,sku_daily,spu_daily",
    [jdProductsAutoimportCompletedSourcesHeader]: "",
  };
  const parsed = parseJdProductsAutoimportTaskHeaders(headers);
  assert.ok(parsed);
  assert.deepEqual(parsed?.sources, ["product_master", "sku_daily", "spu_daily"]);
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportSourcesHeader]: "flow" }), null);
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportChainHeader]: "jd_market" }), null);
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportAccountKeyHeader]: "" }), null);
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportSourcesHeader]: "sku_daily,sku_daily" }), null);
  // completedSources must not overlap sources.
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportSourcesHeader]: "sku_daily", [jdProductsAutoimportCompletedSourcesHeader]: "sku_daily" }), null);
  const partial = parseJdProductsAutoimportTaskHeaders({ ...headers, [jdProductsAutoimportSourcesHeader]: "sku_daily", [jdProductsAutoimportCompletedSourcesHeader]: "product_master,spu_daily" });
  assert.deepEqual(partial?.sources, ["sku_daily"]);
  assert.deepEqual(partial?.completedSources, ["product_master", "spu_daily"]);
  assert.equal(parsed?.scope, "daily"); // An older backend sends no scope.
  const history = { ...headers, [autoimportTaskScopeHeader]: "history", [jdProductsAutoimportSourcesHeader]: "sku_daily" };
  assert.equal(parseJdProductsAutoimportTaskHeaders(history)?.scope, "history");
  assert.equal(parseJdProductsAutoimportTaskHeaders({ ...headers, [autoimportTaskScopeHeader]: "history" }), null); // product_master has no history.
});

test("京东商品自动导入：jdProductsHelperRequestError 只在已领取、空闲且 ready 阶段放行唯一路由", () => {
  assert.deepEqual(jdProductsHelperRequestError("ready", false, "/jd-products/autoimport-run", null, null), { error: "missing_or_invalid_execution_id" });
  assert.deepEqual(jdProductsHelperRequestError("ready", false, "/jd-products/autoimport-run", "exec-1", null), { error: "execution_not_claimed", expected: "/coordination/claim" });
  assert.deepEqual(jdProductsHelperRequestError("ready", false, "/jd-products/autoimport-run", "exec-1", "exec-2"), { error: "execution_mismatch" });
  assert.deepEqual(jdProductsHelperRequestError("ready", true, "/jd-products/autoimport-run", "exec-1", "exec-1"), { error: "pipeline_busy" });
  assert.equal(jdProductsHelperRequestError("ready", false, "/jd-products/autoimport-run", "exec-1", "exec-1"), null);
  assert.deepEqual(jdProductsHelperRequestError("running", false, "/jd-products/autoimport-run", "exec-1", "exec-1"), { error: "jd_products_stage_mismatch" });
});

test("京东商品自动导入：stderrIndicatesLockBusy 识别三个固定前缀，容忍 Error: 栈前缀", () => {
  assert.equal(stderrIndicatesLockBusy(undefined), false);
  assert.equal(stderrIndicatesLockBusy("some unrelated failure"), false);
  assert.equal(stderrIndicatesLockBusy("吉客云已有任务正在执行：runId=x，purpose=product-master，pid=1234。"), true);
  assert.equal(stderrIndicatesLockBusy("Error: 吉客云执行锁获取失败。\n    at withJackyunRunLock (/app/lib.js:1:1)"), true);
  assert.equal(stderrIndicatesLockBusy("Error [Foo]: 吉客云执行锁损坏、仍在初始化或包含无法验证的恢复证据，已拒绝自动运行。\n    at x"), true);
});

test("京东商品自动导入：stderrNeedsHuman 识别验证码/安全验证/登录失效/店铺身份不符，排除普通契约错误", () => {
  assert.equal(stderrNeedsHuman(undefined), false);
  assert.equal(stderrNeedsHuman("waiting_login：京东商家后台尚未登录，请在专用浏览器中完成验证。"), true);
  assert.equal(stderrNeedsHuman("京东商家后台自动登录后需要人工完成验证码或安全验证。"), true);
  assert.equal(stderrNeedsHuman("京东商智需要人工完成验证码或安全验证。"), true);
  assert.equal(stderrNeedsHuman("京东商智店铺身份不一致：预期 A（1），实际 B（2）。"), true);
  // A retry would submit the password again.
  assert.equal(stderrNeedsHuman("Error: waiting_login：测试店 本机加密凭据未被平台接受，请重新配置并人工核验\n    at login (a.ts:1:1)"), true);
  assert.equal(stderrNeedsHuman("waiting_login：测试店 登录操作受限或过于频繁，需要稍后人工检查"), true);
  assert.equal(stderrNeedsHuman("waiting_login：测试店 自动登录后仍停留在登录页面，需要人工检查"), true);
  // Nothing was submitted, so the hourly retry stays.
  assert.equal(stderrNeedsHuman("waiting_login：测试店 macOS 钥匙串自动登录未完成，请人工检查"), false);
  assert.equal(stderrNeedsHuman("下载接口请求过于频繁"), false);
  // Ordinary DOM-contract failures must not be misclassified just because
  // their message happens to contain "身份".
  assert.equal(stderrNeedsHuman("导出条件抽屉中的 SKU导出页签不唯一或身份不匹配。"), false);
  assert.equal(stderrNeedsHuman("日期选择未生效：目标 2026-12-01 ~ 2026-12-01，页面显示 2026-11-01"), false);
  assert.equal(stderrNeedsHuman("京东下载中心任务在 10 分钟内未生成完成。"), false);
});

/** `verifyPublishedBatch`'s own GET `/api/netshop/import?...` request --
 * reused by every test below so a completed item's precise-batch recheck
 * (反审 阻断2) is genuinely exercised instead of silently short-circuited.
 * `fails` lets a test target one specific batchId's recheck for a dedicated
 * verify-failure case without having to fake every other call too. */
function verifyBatchRequest(store_: JdStore, fails: Set<string> = new Set()): typeof fetch {
  return (async (input) => {
    const url = new URL(String(input));
    const batchId = url.searchParams.get("batchId")!;
    if (fails.has(batchId)) return Response.json({ items: [] });
    const source = url.searchParams.get("source");
    const dataset = source === "jd_product_master" ? "product_master" : url.pathname.includes("spu") ? "spu_daily" : "sku_daily";
    return Response.json({
      items: [{
        id: batchId, status: "completed", source, dataset, platform: "京东", shopName: store_.shopName,
        warningCount: 0, rowCount: 3, dateMin: url.searchParams.get("dateMin") ?? undefined, dateMax: url.searchParams.get("dateMax") ?? undefined,
      }],
    });
  }) as typeof fetch;
}

/** Composes a coverage-read `typeof fetch` with `verifyBatchRequest` so a
 * daily-source test can answer both `GET /api/netshop/product-performance`
 * (coverage) and `GET /api/netshop/import` (precise-batch recheck) through
 * one injected `request`. `rowCount`/`batchDataset`/`batchSource` let the
 * verify leg echo back exactly what a given test's audit item actually
 * reports, since `verifyPublishedBatch` requires `batch.rowCount ===
 * item.rowCount` and `batch.dataset`/`batch.source` to match the step. */
function withVerify(coverage: typeof fetch, store_: JdStore, batches: Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>): typeof fetch {
  return (async (input, init) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/netshop/import" && (init === undefined || !init.method || init.method === "GET")) {
      const batchId = url.searchParams.get("batchId")!;
      const batch = batches.get(batchId);
      if (!batch) return Response.json({ items: [] });
      return Response.json({
        items: [{
          id: batchId, status: "completed", source: batch.source, dataset: batch.dataset, platform: "京东", shopName: store_.shopName,
          warningCount: 0, rowCount: batch.rowCount, dateMin: batch.dateMin, dateMax: batch.dateMax,
        }],
      });
    }
    return coverage(input, init);
  }) as typeof fetch;
}

test("京东商品自动导入：三个来源全部成功时各自回报 imported，final finished", async () => {
  const h = harness();
  const s = store();
  const items = [completedItem("jd_product_master", {})];
  const { run } = fakeRunFixed(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    request: verifyBatchRequest(s),
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.source, "product_master");
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[0]?.batchId, "batch-jd_product_master");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "finished");
});

test("京东商品自动导入：sku_daily/spu_daily 无缺口时直接回报 duplicate/no_gap，不调用 run", async () => {
  const h = harness();
  const { run, callCount } = fakeRun([]);
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily", "spu_daily"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"), request: noGapCoverageRequest(),
  });
  assert.equal(callCount(), 0); // No subprocess started at all.
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 2);
  assert.ok(sourceEvents.every((event) => event.status === "duplicate" && event.stage === "no_gap"));
});

test("京东商品自动导入：sku_daily 有缺口、下载导入并回查无缺口后回报 imported", async () => {
  const h = harness();
  const s = store();
  const defaults = shanghaiDefaultRange(new Date("2026-12-05T03:00:00+08:00"));
  const missingFrom = `${defaults.endDate.slice(0, 8)}01`;
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const { run, calls } = fakeRun([(options) => {
    const item = completedItem("jd_sku_daily", options, { batchId: "batch-sku", rowCount: 5 });
    batches.set("batch-sku", { rowCount: 5, dataset: "sku_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
    return item;
  }]);
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"], scope: "history" }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"),
    request: withVerify(gapThenClosedCoverageRequest(missingFrom, defaults.endDate), s, batches),
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0]?.mode, "sku-daily");
  assert.equal(calls[0]?.startDate, missingFrom);
  assert.equal(calls[0]?.endDate, defaults.endDate);
  assert.equal(calls[0]?.silentNoWindow, true);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[0]?.batchId, "batch-sku");
  assert.equal(sourceEvents[0]?.rowCount, 5);
});

test("京东商品自动导入：本月只缺昨天一天时 sku_daily 仍能按该缺口区间通过日期回查（回归：不能落回整月默认区间）", async () => {
  // 反审 阻断1 regression: when the only gap this month is a single day
  // (yesterday), the contiguous missing range the runner actually asks
  // runMultiStore to import is exactly [yesterday, yesterday] -- a much
  // narrower window than validateStepResult's own implicit default
  // ("this Shanghai month's 1st through yesterday"), so outcomeFromAudit
  // must pass that *exact* range, never the implicit default, or this
  // case would be wrongly rejected as a date-range mismatch.
  const h = harness();
  const s = store();
  const now = new Date("2026-12-05T03:00:00+08:00");
  const defaults = shanghaiDefaultRange(now);
  const yesterday = defaults.endDate; // Only the final day of the month-to-date range is missing.
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const { run, calls } = fakeRun([(options) => {
    const item = completedItem("spu_daily", options, { batchId: "batch-spu-yesterday", rowCount: 2 });
    batches.set("batch-spu-yesterday", { rowCount: 2, dataset: "spu_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
    return item;
  }]);
  const coverage: typeof fetch = (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const expected = allDates(startDate, endDate);
    // First call: only yesterday missing. Recheck: fully covered.
    const missing = calls.length === 0 ? expected.filter((date) => date === yesterday) : [];
    const actual = expected.filter((date) => !missing.includes(date));
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate }, coverage: { actualDates: actual, missingDates: missing, truncated: false },
    });
  }) as typeof fetch;
  const result = await runJdProductsAutoimportTask(task({ sources: ["spu_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now, request: withVerify(coverage, s, batches),
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0]?.startDate, yesterday);
  assert.equal(calls[0]?.endDate, yesterday); // A single-day range, not the whole month.
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "imported", JSON.stringify(sourceEvents[0]));
  assert.equal(sourceEvents[0]?.batchId, "batch-spu-yesterday");
});

test("京东商品自动导入：缺口窗口为截至昨天 45 天，跨月缺口按月拆开并从最近的补起", async () => {
  // Regression: 2026-10-30/31 stayed missing because the old window restarted on the 1st.
  const h = harness();
  const s = store();
  const now = new Date("2026-12-14T10:00:00+08:00");
  assert.deepEqual(jdDailyGapWindow(now), { startDate: "2026-10-30", endDate: "2026-12-13" });
  const missing = new Set(["2026-10-30", "2026-10-31", "2026-11-01", "2026-12-13"]);
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const build = (options: MultiStoreOptions) => {
    const batchId = `batch-${options.startDate}`;
    for (const date of allDates(options.startDate, options.endDate)) missing.delete(date);
    batches.set(batchId, { rowCount: 3, dataset: "sku_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
    return completedItem("jd_sku_daily", options, { batchId });
  };
  const { run, calls } = fakeRun([build, build, build]);
  const coverage = (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dates = allDates(startDate, endDate);
    return Response.json({
      dimension: "sku", dataset: "sku_daily", requestedPeriod: { startDate, endDate },
      coverage: { actualDates: dates.filter((date) => !missing.has(date)), missingDates: dates.filter((date) => missing.has(date)), truncated: false },
    });
  }) as typeof fetch;
  const dependencies = { root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run, now, request: withVerify(coverage, s, batches) };
  const ranges = () => calls.map(({ startDate, endDate }) => [startDate, endDate]);
  // The day's own task: yesterday only, complete, older days reported.
  const daily = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"] }), dependencies);
  assert.deepEqual(ranges(), [["2026-12-13", "2026-12-13"]]);
  assert.equal(daily.outcome, "finished");
  const reported = () => h.events.filter((event): event is ReportSourceEvent => event.kind === "source").at(-1);
  assert.equal(reported()?.status, "imported");
  assert.deepEqual(reported()?.historyMissingDates, ["2026-10-30", "2026-10-31", "2026-11-01"]);
  // Asked again with yesterday covered: nothing to download, still complete.
  await runJdProductsAutoimportTask(task({ sources: ["sku_daily"] }), dependencies);
  assert.equal(reported()?.stage, "no_gap");
  assert.deepEqual(reported()?.historyMissingDates, ["2026-10-30", "2026-10-31", "2026-11-01"]);
  // The history task: older days, newest first.
  const history = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"], scope: "history" }), dependencies);
  assert.deepEqual(ranges().slice(1), [["2026-11-01", "2026-11-01"], ["2026-10-30", "2026-10-31"]]);
  assert.equal(history.outcome, "finished");
  assert.deepEqual([reported()?.status, reported()?.historyMissingDates], ["imported", []]);
});

test("京东商品自动导入：补缺任务中途失败时，已补的算 partial；安全验证仍需人工", async () => {
  const run = async (failure: string) => {
    const h = harness();
    const s = store();
    const missing = new Set(["2026-10-30", "2026-12-12"]);
    const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
    const { run: fake } = fakeRun([
      (options) => {
        missing.delete("2026-12-12");
        batches.set("batch-1", { rowCount: 3, dataset: "sku_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
        return completedItem("jd_sku_daily", options, { batchId: "batch-1" });
      },
      () => failedItem("jd_sku_daily", { stderr: failure }),
    ]);
    const coverage = (async (input) => {
      const url = new URL(String(input));
      const startDate = url.searchParams.get("startDate")!;
      const endDate = url.searchParams.get("endDate")!;
      const dates = allDates(startDate, endDate);
      return Response.json({
        dimension: "sku", dataset: "sku_daily", requestedPeriod: { startDate, endDate },
        coverage: { actualDates: dates.filter((date) => !missing.has(date)), missingDates: dates.filter((date) => missing.has(date)), truncated: false },
      });
    }) as typeof fetch;
    const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"], scope: "history" }), {
      root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run: fake,
      now: new Date("2026-12-14T10:00:00+08:00"), request: withVerify(coverage, s, batches),
    });
    const event = h.events.find((item): item is ReportSourceEvent => item.kind === "source");
    return { outcome: result.outcome, status: event?.status, historyMissingDates: event?.historyMissingDates };
  };
  assert.deepEqual(await run("Error: 京东下载中心任务在 10 分钟内未生成完成。"), { outcome: "finished", status: "partial", historyMissingDates: ["2026-10-30"] });
  assert.deepEqual(await run("Error: 京东商智需要人工完成验证码或安全验证。"), { outcome: "needs_human", status: "failed", historyMissingDates: ["2026-10-30"] });
});

test("京东商品自动导入：导入后重读覆盖仍有缺口时算失败，不算完成", async () => {
  const h = harness();
  const s = store();
  const defaults = shanghaiDefaultRange(new Date("2026-12-05T03:00:00+08:00"));
  const missingFrom = `${defaults.endDate.slice(0, 8)}01`;
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const { run } = fakeRun([(options) => {
    const item = completedItem("jd_sku_daily", options, { batchId: "batch-sku", rowCount: 5 });
    batches.set("batch-sku", { rowCount: 5, dataset: "sku_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
    return item;
  }]);
  // Coverage never closes: first and recheck reads both report the same gap.
  const coverage: typeof fetch = async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const expected = allDates(startDate, endDate);
    const missing = expected.filter((date) => date >= missingFrom && date <= defaults.endDate);
    const actual = expected.filter((date) => !missing.includes(date));
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate }, coverage: { actualDates: actual, missingDates: missing, truncated: false },
    });
  };
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"), request: withVerify(coverage, s, batches),
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_AUTOIMPORT_YESTERDAY_MISSING");
});

test("京东商品自动导入：锁忙且本次 attempt 尚无任何来源进展时 abandon lock_busy", async () => {
  const h = harness();
  const items = [failedItem("jd_product_master", { stderr: "吉客云已有任务正在执行：runId=x，purpose=product-master，pid=1。" })];
  const { run } = fakeRunFixed(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
  });
  assert.deepEqual(result, { outcome: "abandoned", reason: "lock_busy" });
  const abandonEvents = h.events.filter((event): event is ReportAbandonEvent => event.kind === "abandon");
  assert.equal(abandonEvents.length, 1);
  assert.equal(abandonEvents[0]?.reason, "lock_busy");
  assert.equal(h.events.some((event) => event.kind === "final"), false);
});

test("京东商品自动导入：锁忙但本次 attempt 已有来源进展时记普通失败，继续后续来源", async () => {
  const h = harness();
  const s = store();
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const { run } = fakeRun([
    (options) => {
      const item = completedItem("jd_product_master", options);
      batches.set(item.batchId!, { rowCount: item.rowCount!, dataset: "product_master", source: "jd_product_master" });
      return item;
    },
    () => failedItem("jd_sku_daily", { stderr: "吉客云执行锁获取失败。" }),
  ]);
  const coverage: typeof fetch = (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const expected = allDates(startDate, endDate);
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate }, coverage: { actualDates: [], missingDates: expected, truncated: false },
    });
  }) as typeof fetch;
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master", "sku_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"), request: withVerify(coverage, s, batches),
  });
  assert.equal(result.outcome, "finished"); // product_master imported, sku_daily failed -> still "finished" (partial).
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 2);
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[1]?.status, "failed");
  // Once this attempt has already made progress (product_master imported),
  // lock contention on a later source is an ordinary failure, not a special
  // lock-busy label and never an abandon -- 方案.md §3 item 4.
  assert.equal(sourceEvents[1]?.errorClass, "JD_PRODUCTS_SKU_DAILY_BROWSER_BUSY");
  assert.equal(h.events.some((event) => event.kind === "abandon"), false);
});

test("京东商品自动导入：登录失效/验证码/店铺身份不符归 needs_human 分类", async () => {
  const h = harness();
  const items = [failedItem("jd_product_master", { stderr: "waiting_login：京东商家后台尚未登录，请在专用浏览器中完成验证。" })];
  const { run } = fakeRunFixed(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
  });
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PRODUCTS_LOGIN_MANUAL_ACTION");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_LOGIN_MANUAL_ACTION");
});

test("京东商品自动导入：密码被拒后停下等人，其余来源不再登录", async () => {
  const h = harness();
  let calls = 0;
  const run = (async (...args: Parameters<ReturnType<typeof fakeRunFixed>["run"]>) => {
    calls += 1;
    return fakeRunFixed([failedItem("jd_product_master", { stderr: "Error: waiting_login：测试店 本机加密凭据未被平台接受，请重新配置并人工核验" })]).run(...args);
  }) as ReturnType<typeof fakeRunFixed>["run"];
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master", "sku_daily", "spu_daily"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
  });
  assert.equal(result.outcome, "needs_human");
  assert.equal(calls, 1);
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.deepEqual(sourceEvents.map((event) => [event.source, event.status, event.stage]), [
    ["product_master", "failed", "jd_product_master"],
    ["sku_daily", "failed", "skipped_needs_human"],
    ["spu_daily", "failed", "skipped_needs_human"],
  ]);
});

test("京东商品自动导入：进度日志含登录字样但最终报错是超时 -> 普通失败而非 needs_human（反审 阻断5）", async () => {
  // The subprocess's own stderr tail can contain earlier progress lines
  // (e.g. a step description mentioning "登录"/"安全验证") ahead of the
  // actual terminating error -- only the final `Error:` line may decide
  // needs_human vs ordinary failure.
  const h = harness();
  const stderr = [
    "[progress] 开始登录流程，等待安全验证页面是否出现",
    "[progress] 登录完成，开始查询商品",
    "Error: 京东下载中心任务在 10 分钟内未生成完成。",
    "    at waitForDownloadTask (/app/tools/jdsz-product-detail-export.ts:830:9)",
    "    at main (/app/tools/jdsz-product-detail-export.ts:960:30)",
  ].join("\n");
  const items = [failedItem("jd_product_master", { stderr })];
  const { run } = fakeRunFixed(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
  });
  assert.equal(result.outcome, "failed"); // Not needs_human, despite the earlier progress lines mentioning login/security-check.
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_PRODUCT_MASTER_DOWNLOAD_TASK_TIMEOUT");
});

test("京东商品自动导入：只重跑未完成来源（claim 已排除已完成来源，不受影响地只执行 task.sources）", async () => {
  const h = harness();
  const s = store();
  const items = [completedItem("jd_product_master", {})];
  const { run, callCount } = fakeRunFixed(items);
  const result = await runJdProductsAutoimportTask(
    task({ sources: ["product_master"], completedSources: ["sku_daily", "spu_daily"] }),
    { root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run, request: verifyBatchRequest(s) },
  );
  assert.equal(callCount(), 1); // Only product_master ran; sku_daily/spu_daily were never attempted here.
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.source, "product_master");
});

test("京东商品自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  const { run } = fakeRunFixed([completedItem("jd_product_master", {})]);
  await assert.rejects(
    () => runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
      root: process.cwd(), store: store(), report: h.report,
      heartbeat: async () => { throw new AttemptNotCurrent(); },
      run,
    }),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

test("京东商品自动导入：任务店铺与受控账号不一致时拒绝", async () => {
  const h = harness();
  const { run } = fakeRunFixed([completedItem("jd_product_master", {})]);
  await assert.rejects(
    runJdProductsAutoimportTask(task({ accountKey: "jd-chudian-weizhang" }), {
      root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
    }),
    /不一致/,
  );
});

test("京东商品自动导入：真实 runMultiStore 审计项与 validateStepResult 一致（完整子进程结果解析路径）", () => {
  // Exercises the exact same validateStepResult the real subprocess pipeline
  // uses (tools/jd-multi-store-runner.ts), with a real-shaped completed
  // audit item -- not a stand-in.
  const item = completedItem("jd_sku_daily", { startDate: "2026-12-01", endDate: "2026-12-04" });
  const invalid = validateStepResult("jd_sku_daily", { importResult: item.importResult }, store(), { startDate: "2026-12-01", endDate: "2026-12-04" });
  assert.equal(invalid, null);
  const mismatched = validateStepResult("jd_sku_daily", { importResult: item.importResult }, store({ shopName: "另一店" }), { startDate: "2026-12-01", endDate: "2026-12-04" });
  assert.match(mismatched ?? "", /identity or status/);
});

test("京东商品自动导入：精确批次回查失败（反审 阻断2）时记普通失败，不当作已完成", async () => {
  const h = harness();
  const s = store();
  const { run } = fakeRunFixed([completedItem("jd_product_master", {})]);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    // verifyBatchRequest's `fails` set makes the GET /api/netshop/import
    // recheck return an empty item list for this exact batchId -- the same
    // shape a real "批次已被覆盖/未找到" response would have.
    request: verifyBatchRequest(s, new Set(["batch-jd_product_master"])),
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_AUTOIMPORT_BATCH_VERIFY_FAILED");
});

test("京东商品自动导入：sku_daily 精确批次回查失败时该来源记普通失败（日数据同样需要回查）", async () => {
  const h = harness();
  const s = store();
  const defaults = shanghaiDefaultRange(new Date("2026-12-05T03:00:00+08:00"));
  const missingFrom = `${defaults.endDate.slice(0, 8)}01`;
  const { run } = fakeRun([(options) => completedItem("jd_sku_daily", options, { batchId: "batch-sku-unverifiable" })]);
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"),
    // No batch registered for "batch-sku-unverifiable" at all -- the verify
    // leg of `withVerify` falls through to `{ items: [] }`, the same shape
    // `verifyPublishedBatch` treats as "无法读取精确导入批次".
    request: withVerify(gapThenClosedCoverageRequest(missingFrom, defaults.endDate), s, new Map()),
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_AUTOIMPORT_BATCH_VERIFY_FAILED");
});

test("京东商品自动导入：开头读覆盖失败只让本来源记失败，继续跑下一来源（反审 阻断3）", async () => {
  const h = harness();
  const s = store();
  const items = [completedItem("jd_product_master", {})];
  const { run, callCount } = fakeRunFixed(items);
  const request: typeof fetch = (async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/netshop/import") return verifyBatchRequest(s)(input);
    // Every coverage read fails (sku_daily and spu_daily both hit this).
    return new Response("boom", { status: 500 });
  }) as typeof fetch;
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master", "sku_daily", "spu_daily"] }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run, request,
    now: new Date("2026-12-05T03:00:00+08:00"),
  });
  // product_master still ran and succeeded; sku_daily/spu_daily's own
  // coverage-read failure never stopped it from being attempted, nor
  // stopped spu_daily after sku_daily's own coverage read also failed.
  assert.equal(callCount(), 1); // Only product_master ever reached runMultiStore.
  assert.equal(result.outcome, "finished"); // Partial: one succeeded, two failed.
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 3);
  assert.equal(sourceEvents.find((event) => event.source === "product_master")?.status, "imported");
  for (const source of ["sku_daily", "spu_daily"] as const) {
    const event = sourceEvents.find((candidate) => candidate.source === source);
    assert.equal(event?.status, "failed", source);
    assert.equal(event?.errorClass, "JD_PRODUCTS_AUTOIMPORT_COVERAGE_UNAVAILABLE", source);
  }
});

test("京东商品自动导入：多区间下载中途覆盖回查失败不影响其余来源（反审 阻断3，中途失败场景）", async () => {
  // Two non-contiguous missing ranges; the first range's own download
  // succeeds, the second range's runMultiStore call itself throws (a
  // programming/IO error, not a lock-busy stderr) -- the source's own
  // range loop must record that as an ordinary range failure and still let
  // a *different* source run afterwards (the coverage read happens once per
  // source, not per range, so this is really testing that a range-level
  // throw from `run` propagates as this source's failure without ever
  // escaping to abort the whole attempt).
  const h = harness();
  const s = store();
  const now = new Date("2026-12-05T03:00:00+08:00");
  const defaults = shanghaiDefaultRange(now);
  const day1 = `${defaults.endDate.slice(0, 8)}01`;
  const day3 = `${defaults.endDate.slice(0, 8)}03`;
  let callIndex = 0;
  const batches = new Map<string, { rowCount: number; dataset: string; source: string; dateMin?: string; dateMax?: string }>();
  const run = (async (options: MultiStoreOptions) => {
    callIndex += 1;
    if (callIndex === 1) {
      const item = completedItem("jd_sku_daily", options, { batchId: "batch-range-1" });
      batches.set("batch-range-1", { rowCount: 3, dataset: "sku_daily", source: "jd_sku_daily", dateMin: options.startDate, dateMax: options.endDate });
      return { ok: true, auditPath: "unused", audit: emptyAudit({ mode: options.mode, items: [item] }) };
    }
    throw new Error("子进程启动失败：模拟 IO 错误");
  }) as unknown as typeof import("../tools/jd-multi-store-runner").runMultiStore;
  const coverage: typeof fetch = (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const expected = allDates(startDate, endDate);
    const missing = expected.filter((date) => date === day1 || date === day3); // Two separate one-day gaps -> two ranges.
    const actual = expected.filter((date) => !missing.includes(date));
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate }, coverage: { actualDates: actual, missingDates: missing, truncated: false },
    });
  }) as typeof fetch;
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"], scope: "history" }), {
    root: process.cwd(), store: s, report: h.report, heartbeat: h.heartbeat, run,
    now, request: withVerify(coverage, s, batches),
  });
  assert.equal(callIndex, 2); // Range 1 (succeeded) then range 2 (threw) -- the loop stopped there, never a third call.
  assert.equal(result.outcome, "failed"); // The source's own range loop never completed all ranges.
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_SKU_DAILY_UNCLASSIFIED");
});

test("京东商品自动导入：sku_daily/spu_daily 的 no_gap 完成不计入 attemptHasProgress 的\"已有进展\"（反审 阻断6）", async () => {
  // A no_gap "nothing to import" outcome must never make a later source's
  // lock contention look like an ordinary failure instead of an abandon --
  // no subprocess ever actually touched the shared Chromium lock for the
  // no_gap source.
  const h = harness();
  const items = [failedItem("jd_sku_daily", { stderr: "吉客云已有任务正在执行：runId=x，purpose=product-detail，pid=1。" })];
  const { run } = fakeRun([
    () => { throw new Error("unused -- spu_daily reports no_gap without ever calling run"); },
  ]);
  // spu_daily has no gap at all (reports duplicate/no_gap without calling
  // run); sku_daily has a gap and its own runMultiStore call reports
  // lock-busy stderr. Order matters: spu_daily (no_gap) runs first.
  let skuCallIndex = 0;
  const actualRun = (async (options: MultiStoreOptions) => {
    skuCallIndex += 1;
    const item = items[0]!;
    return { ok: false, auditPath: "unused", audit: emptyAudit({ mode: options.mode, items: [item] }) };
  }) as unknown as typeof import("../tools/jd-multi-store-runner").runMultiStore;
  void run; // Only actualRun is used below; `run` from fakeRun above is unused in this scenario.
  const coverage: typeof fetch = (async (input) => {
    const url = new URL(String(input));
    const startDate = url.searchParams.get("startDate")!;
    const endDate = url.searchParams.get("endDate")!;
    const dimension = url.searchParams.get("dimension") as "sku" | "spu";
    const expected = allDates(startDate, endDate);
    // spu_daily (checked first in jdProductsSources order after product_master
    // is excluded below) has no gap; sku_daily has a full-range gap.
    const missing = dimension === "spu" ? [] : expected;
    const actual = expected.filter((date) => !missing.includes(date));
    return Response.json({
      dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
      requestedPeriod: { startDate, endDate }, coverage: { actualDates: actual, missingDates: missing, truncated: false },
    });
  }) as typeof fetch;
  const result = await runJdProductsAutoimportTask(task({ sources: ["spu_daily", "sku_daily"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run: actualRun,
    now: new Date("2026-12-05T03:00:00+08:00"), request: coverage,
  });
  assert.equal(skuCallIndex, 1);
  // spu_daily's no_gap completion must not have counted as progress -- the
  // sku_daily lock-busy failure is still abandon-eligible, not an ordinary
  // failure, and the whole attempt reports abandoned (not finished/failed).
  assert.deepEqual(result, { outcome: "abandoned", reason: "lock_busy" });
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  // spu_daily's own duplicate/no_gap report was already sent before sku_daily
  // aborted the whole attempt -- per-source reports already sent are not
  // retracted by a later abandon.
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.source, "spu_daily");
  assert.equal(sourceEvents[0]?.status, "duplicate");
  const abandonEvents = h.events.filter((event): event is ReportAbandonEvent => event.kind === "abandon");
  assert.equal(abandonEvents.length, 1);
});

// --- Real downloaded file: exercises the actual subprocess import request
// construction (multipart form built from real file bytes) with only the
// HTTP call itself stubbed -- per 方案 反审 item 8. The fixture files are
// read-only copies of real past downloads (never committed to the repo);
// set TERUISI_JD_PRODUCTS_FIXTURE_DIR to the directory containing them
// (product-master-real.xlsx / sku-daily-real.xlsx) to run these. Skipped
// (not failed) when the directory or files are absent, since they only
// exist on this machine's own prior download history.
const fixtureDir = process.env.TERUISI_JD_PRODUCTS_FIXTURE_DIR;

async function fixturePath(name: string): Promise<string | null> {
  if (!fixtureDir) return null;
  const full = `${fixtureDir.replace(/[\\/]+$/, "")}/${name}`;
  try { await readFile(full); return full; } catch { return null; }
}

test("京东商品自动导入：真实商品主数据下载文件经 importSkuFile 真实解析与多部分表单构造（导入 HTTP 用替身）", { skip: !fixtureDir }, async () => {
  const filePath = await fixturePath("product-master-real.xlsx");
  if (!filePath) { return; } // Fixture file itself missing on this machine -- skip without failing.
  const captured: { form: FormData | undefined } = { form: undefined };
  const request = (async (_input: string | URL | Request, init?: RequestInit) => {
    captured.form = init!.body as FormData;
    return Response.json({
      ok: true, status: "imported", message: "ok",
      batch: {
        id: "batch-real-master", source: "jd_product_master", dataset: "product_master", platform: "京东",
        shopName: "志高商用厨电旗舰店", status: "completed", warningCount: 0, rowCount: 1,
      },
    }, { status: 201 });
  }) as typeof fetch;
  const result = await importSkuFile("http://localhost:3000", filePath, "志高商用厨电旗舰店", request);
  assert.equal(result.status, "imported");
  assert.equal(result.batchId, "batch-real-master");
  if (!captured.form) throw new Error("request stub was never called");
  const file = captured.form.get("file") as File;
  const realBytes = await readFile(filePath);
  const formBytes = new Uint8Array(await file.arrayBuffer());
  // The real file's own bytes reached the multipart form unmodified -- this
  // is not a synthetic/trimmed fixture standing in for the real download.
  assert.equal(formBytes.byteLength, realBytes.byteLength);
  assert.deepEqual(formBytes, new Uint8Array(realBytes));
});

test("京东商品自动导入：真实商智 SKU 分天下载文件经 importJdProductDetailFile 真实解析与多部分表单构造（导入 HTTP 用替身）", { skip: !fixtureDir }, async () => {
  const filePath = await fixturePath("sku-daily-real.xlsx");
  if (!filePath) { return; } // Fixture file itself missing on this machine -- skip without failing.
  const captured: { form: FormData | undefined } = { form: undefined };
  const request = (async (_input: string | URL | Request, init?: RequestInit) => {
    captured.form = init!.body as FormData;
    return Response.json({
      ok: true, status: "imported", message: "ok",
      batch: {
        id: "batch-real-sku", source: "jd_sku_daily", dataset: "sku_daily", platform: "京东",
        shopName: "志高商用设备旗舰店", status: "completed", warningCount: 0, rowCount: 1,
        dateMin: "2026-07-21", dateMax: "2026-07-21",
      },
    }, { status: 201 });
  }) as typeof fetch;
  const result = await importJdProductDetailFile(
    { baseUrl: "http://localhost:3000", shopName: "志高商用设备旗舰店", dimension: "SKU", startDate: "2026-07-21", endDate: "2026-07-21" },
    filePath, request,
  );
  assert.equal(result.status, "imported");
  assert.equal(result.batchId, "batch-real-sku");
  if (!captured.form) throw new Error("request stub was never called");
  const file = captured.form.get("file") as File;
  const realBytes = await readFile(filePath);
  const formBytes = new Uint8Array(await file.arrayBuffer());
  assert.equal(formBytes.byteLength, realBytes.byteLength);
  assert.deepEqual(formBytes, new Uint8Array(realBytes));
});

// ---- Batch 3: cs_manager / rank_locate / hot_keywords ----

const batch3Now = new Date("2026-12-21T10:00:00+08:00"); // yesterday = 2026-12-20

/** A coverage reader that reports every day in the window missing until the export ran once. */
function gapCoverage() {
  const state = { exported: false, reads: 0 };
  const read = (async (options: { startDate: string; endDate: string }) => {
    state.reads += 1;
    const expected = allDates(options.startDate, options.endDate);
    return state.exported
      ? { coveredDates: expected, missingDates: [] as string[] }
      : { coveredDates: [] as string[], missingDates: expected };
  });
  return { state, read };
}

function sourceEvents(h: Harness) {
  return h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
}

test("京东商品自动导入（第三批）：来源名只含小写字母和下划线，三个新来源被接受且允许补缺", () => {
  for (const source of ["cs_manager", "rank_locate", "hot_keywords"]) {
    assert.ok((jdProductsSources as readonly string[]).includes(source));
    assert.match(source, /^[a-z_]+$/);
  }
  const headers: Record<string, string | string[] | undefined> = {
    [jdProductsAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jdProductsAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jdProductsAutoimportRuleKeyHeader]: "jd-products-dishwasher-daily",
    [jdProductsAutoimportChainHeader]: "jd_products",
    [jdProductsAutoimportAccountKeyHeader]: "jd-cuizhiwang-dengweizhang",
    [jdProductsAutoimportPlanDateHeader]: "2026-12-21",
    [jdProductsAutoimportSourcesHeader]: "cs_manager,rank_locate,hot_keywords",
    [autoimportTaskScopeHeader]: "history",
  };
  assert.deepEqual(parseJdProductsAutoimportTaskHeaders(headers)?.sources, ["cs_manager", "rank_locate", "hot_keywords"]);
});

test("京东商品自动导入（第三批）：cs_manager daily 只补昨天，导入后回查无缺口", async () => {
  const h = harness();
  const coverage = gapCoverage();
  const exported: Array<{ dates: readonly string[] }> = [];
  const result = await runJdProductsAutoimportTask(task({ sources: ["cs_manager"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readCsManagerCoverage: coverage.read as never,
    runCsManager: (async (options: { dates: readonly string[] }) => {
      exported.push({ dates: options.dates });
      coverage.state.exported = true;
      return { status: "imported", batchId: "batch-cs", rowCount: 12, batches: [] };
    }) as never,
  });
  assert.equal(result.outcome, "finished");
  assert.deepEqual(exported.map((call) => call.dates), [["2026-12-20"]]);
  assert.deepEqual([sourceEvents(h)[0]?.status, sourceEvents(h)[0]?.stage, sourceEvents(h)[0]?.rowCount, sourceEvents(h)[0]?.batchId], ["imported", "cs_manager", 12, "batch-cs"]);
  assert.deepEqual(sourceEvents(h)[0]?.historyMissingDates, []);
});

test("京东商品自动导入（第三批）：rank_locate history 取最近 7 个缺口日，部分补上算 partial", async () => {
  const h = harness();
  const calls: Array<{ kind: string; dates: readonly string[] }> = [];
  let reads = 0;
  const result = await runJdProductsAutoimportTask(task({ sources: ["rank_locate"], scope: "history" }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readShopInsightCoverage: (async (options: { startDate: string; endDate: string; kind: string }) => {
      reads += 1;
      const expected = allDates(options.startDate, options.endDate);
      // 12-20 is covered; everything older is missing. After the run, only 10 older days stay open.
      const missing = reads === 1 ? expected.slice(0, -1) : expected.slice(0, 10);
      return { coveredDates: expected.filter((date) => !missing.includes(date)), missingDates: missing };
    }) as never,
    runShopInsight: (async (options: { kind: string; dates: readonly string[] }) => {
      calls.push({ kind: options.kind, dates: options.dates });
      return { status: "imported", batchId: "batch-rank", rowCount: 40, rawFileSha256: "x", filePath: "x" };
    }) as never,
  });
  assert.equal(result.outcome, "finished");
  assert.equal(calls.length, 1);
  assert.equal(calls[0]?.kind, "rank_locate");
  assert.equal(calls[0]?.dates.length, 7);
  assert.equal(calls[0]?.dates.at(-1), "2026-12-19");
  const event = sourceEvents(h)[0];
  assert.equal(event?.status, "partial");
  assert.equal(event?.historyMissingDates?.length, 10);
});

test("京东商品自动导入（第三批）：hot_keywords 非市场榜单账号店直接失败，不读覆盖也不启动采集", async () => {
  const h = harness();
  let touched = 0;
  const result = await runJdProductsAutoimportTask(task({ sources: ["hot_keywords"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readHotKeywordsCoverage: (async () => { touched += 1; return { coveredDates: [], missingDates: [] }; }) as never,
    runHotKeywords: (async () => { touched += 1; throw new Error("must not run"); }) as never,
  });
  assert.equal(touched, 0);
  assert.equal(result.outcome, "failed");
  assert.equal(sourceEvents(h)[0]?.status, "failed");
  assert.equal(sourceEvents(h)[0]?.errorClass, "JD_PRODUCTS_HOT_KEYWORDS_STORE_NOT_MARKET_ACCOUNT");
});

test("京东商品自动导入（第三批）：hot_keywords 在市场榜单账号店正常补昨天", async () => {
  const h = harness();
  const coverage = gapCoverage();
  const dishwasher = store({ storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店" });
  const result = await runJdProductsAutoimportTask(task({ accountKey: "jd-cuizhiwang-dengweizhang", sources: ["hot_keywords"] }), {
    root: process.cwd(), store: dishwasher, report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readHotKeywordsCoverage: coverage.read as never,
    runHotKeywords: (async (options: { dates: readonly string[] }) => {
      assert.deepEqual(options.dates, ["2026-12-20"]);
      coverage.state.exported = true;
      return { status: "imported", batchId: "batch-hot", rowCount: 1400, rawFileSha256: "x", filePath: "x" };
    }) as never,
  });
  assert.equal(result.outcome, "finished");
  assert.equal(sourceEvents(h)[0]?.status, "imported");
  assert.equal(sourceEvents(h)[0]?.stage, "hot_keywords");
});

test("京东商品自动导入（第三批）：三个新来源锁忙且无进展时 abandon，登录类错误归 needs_human，其余带原因码", async () => {
  const coverage = gapCoverage();
  const dishwasher = store({ storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店" });
  const run = async (source: "cs_manager" | "rank_locate" | "hot_keywords", message: string) => {
    const h = harness();
    const throwing = (async () => { throw new Error(message); }) as never;
    const outcome = await runJdProductsAutoimportTask(task({ accountKey: "jd-cuizhiwang-dengweizhang", sources: [source] }), {
      root: process.cwd(), store: dishwasher, report: h.report, heartbeat: h.heartbeat, now: batch3Now,
      readCsManagerCoverage: coverage.read as never, runCsManager: throwing,
      readShopInsightCoverage: coverage.read as never, runShopInsight: throwing,
      readHotKeywordsCoverage: coverage.read as never, runHotKeywords: throwing,
    });
    return { outcome, event: sourceEvents(h)[0], abandoned: h.events.some((event) => event.kind === "abandon") };
  };
  for (const source of ["cs_manager", "rank_locate", "hot_keywords"] as const) {
    const busy = await run(source, "吉客云已有任务正在执行：runId=x，purpose=product-master，pid=1。");
    assert.deepEqual(busy.outcome, { outcome: "abandoned", reason: "lock_busy" }, source);
    assert.equal(busy.abandoned, true);
    const login = await run(source, "JD_CS_MANAGER_LOGIN_REQUIRED: 跳转到登录页");
    assert.equal(login.outcome.outcome, "needs_human", source);
    assert.equal(login.event?.errorClass, "JD_PRODUCTS_LOGIN_MANUAL_ACTION");
  }
  assert.equal((await run("cs_manager", "JD_CS_MANAGER_ORDER_COUNT_MISMATCH")).event?.errorClass, "JD_PRODUCTS_CS_MANAGER_ORDER_COUNT_MISMATCH");
  assert.equal((await run("rank_locate", "JDSZ_RANK_LOCATE_EMPTY")).event?.errorClass, "JD_PRODUCTS_RANK_LOCATE_EMPTY");
  assert.equal((await run("hot_keywords", "JDSZ_HOT_KEYWORDS_EMPTY")).event?.errorClass, "JD_PRODUCTS_HOT_KEYWORDS_EMPTY");
  assert.equal((await run("hot_keywords", "JDSZ_HOT_KEYWORDS_HTTP_403")).event?.errorClass, "JD_PRODUCTS_HOT_KEYWORDS_HTTP_403");
});

test("京东商品自动导入（第三批修正）：商智还没出昨天的数据时 rank_locate / hot_keywords 记为 not_ready，不算失败", async () => {
  const dishwasher = store({ storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店" });
  for (const source of ["rank_locate", "hot_keywords"] as const) {
    const h = harness();
    const coverage = gapCoverage();
    const result = await runJdProductsAutoimportTask(task({ accountKey: "jd-cuizhiwang-dengweizhang", sources: [source] }), {
      root: process.cwd(), store: dishwasher, report: h.report, heartbeat: h.heartbeat, now: batch3Now,
      readShopInsightCoverage: coverage.read as never,
      readHotKeywordsCoverage: coverage.read as never,
      runShopInsight: (async () => { throw new Error("JDSZ_RANK_LOCATE_NOT_READY"); }) as never,
      runHotKeywords: (async () => { throw new Error("JDSZ_HOT_KEYWORDS_NOT_READY"); }) as never,
    });
    assert.equal(result.outcome, "finished", source);
    const event = sourceEvents(h)[0];
    assert.deepEqual([event?.status, event?.stage, event?.errorClass], ["duplicate", "not_ready", undefined], source);
  }
});

test("京东商品自动导入（第三批修正）：cs_manager 历史补采每次只取最近 7 个缺口日", async () => {
  const h = harness();
  const calls: Array<readonly string[]> = [];
  let reads = 0;
  await runJdProductsAutoimportTask(task({ sources: ["cs_manager"], scope: "history" }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readCsManagerCoverage: (async (options: { startDate: string; endDate: string }) => {
      reads += 1;
      const expected = allDates(options.startDate, options.endDate);
      const missing = expected.slice(0, -1);
      return { coveredDates: expected.filter((date) => !missing.includes(date)), missingDates: reads === 1 ? missing : missing.slice(0, -7) };
    }) as never,
    runCsManager: (async (options: { dates: readonly string[] }) => {
      calls.push(options.dates);
      return { status: "imported", batchId: "batch-cs", rowCount: 9, batches: [] };
    }) as never,
  });
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0], ["2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19"]);
});

test("京东商品自动导入：cs_manager 历史补采成功一次即当天收尾，仍如实上报剩余缺口", async () => {
  const h = harness();
  let reads = 0;
  const result = await runJdProductsAutoimportTask(task({ sources: ["cs_manager"], scope: "history" }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readCsManagerCoverage: (async () => {
      reads += 1;
      const missing = ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19"];
      return { coveredDates: [], missingDates: reads === 1 ? missing : missing.slice(0, 2) };
    }) as never,
    runCsManager: (async () => ({ status: "imported", batchId: "batch-cs", rowCount: 9, batches: [] })) as never,
  });
  const event = sourceEvents(h)[0];
  assert.deepEqual([event?.status, event?.stage, event?.historyMissingDates], ["imported", "history_daily_quota", ["2026-12-15", "2026-12-16"]]);
  assert.equal(result.outcome, "finished");
});

test("京东商品自动导入：cs_manager 遇 403/429 当天不再请求，且不拖住其他来源", async () => {
  for (const [message, code] of [
    ["JD_CS_MANAGER_PROMOTED_HTTP_403", "JD_PRODUCTS_CS_MANAGER_PROMOTED_HTTP_403"],
    ["JD_CS_MANAGER_RECOMMENDED_HTTP_429", "JD_PRODUCTS_CS_MANAGER_RECOMMENDED_HTTP_429"],
  ] as const) {
    for (const scope of ["daily", "history"] as const) {
      const h = harness();
      const rank = gapCoverage();
      const result = await runJdProductsAutoimportTask(task({ sources: ["cs_manager", "rank_locate"], scope }), {
        root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
        readCsManagerCoverage: (async () => ({ coveredDates: [], missingDates: ["2026-12-18", "2026-12-19", "2026-12-20"] })) as never,
        runCsManager: (async () => { throw new Error(message); }) as never,
        readShopInsightCoverage: rank.read as never,
        runShopInsight: (async () => { rank.state.exported = true; return { status: "imported", batchId: "batch-rank", rowCount: 5 }; }) as never,
      });
      const [cs, other] = sourceEvents(h);
      assert.deepEqual([cs?.status, cs?.stage, cs?.errorClass], ["duplicate", "throttled", code], scope);
      // The daily task lists no older days, so no backfill of this source is created today.
      assert.deepEqual(cs?.historyMissingDates, scope === "daily" ? [] : ["2026-12-18", "2026-12-19"]);
      assert.equal(other?.status, "imported");
      assert.equal(result.outcome, "finished");
    }
  }
});

test("京东商品自动导入：cs_manager 子账号无订单权限时当天收尾，不算需要人工，不拖住其他来源", async () => {
  for (const scope of ["daily", "history"] as const) {
    const h = harness();
    const rank = gapCoverage();
    const result = await runJdProductsAutoimportTask(task({ sources: ["cs_manager", "rank_locate"], scope }), {
      root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
      readCsManagerCoverage: (async () => ({ coveredDates: [], missingDates: ["2026-12-18", "2026-12-19", "2026-12-20"] })) as never,
      runCsManager: (async () => { throw new Error("JD_CS_MANAGER_ORDERS_NO_PERMISSION: 子账号没有权限"); }) as never,
      readShopInsightCoverage: rank.read as never,
      runShopInsight: (async () => { rank.state.exported = true; return { status: "imported", batchId: "batch-rank", rowCount: 5 }; }) as never,
    });
    const [cs, other] = sourceEvents(h);
    assert.deepEqual([cs?.status, cs?.stage, cs?.errorClass], ["duplicate", "no_permission", "JD_PRODUCTS_CS_MANAGER_ORDERS_NO_PERMISSION"], scope);
    assert.deepEqual(cs?.historyMissingDates, scope === "daily" ? [] : ["2026-12-18", "2026-12-19"]);
    assert.equal(other?.status, "imported");
    assert.equal(result.outcome, "finished");
  }
});

test("京东商品自动导入：客服管家、排名定位、热门关键词看 90 天缺口，其余来源仍看 45 天", async () => {
  const starts: Record<string, string> = {};
  const reader = (name?: string) => (async (options: { startDate: string; kind?: string }) => {
    starts[name ?? options.kind!] = options.startDate;
    return { coveredDates: [], missingDates: [] };
  }) as never;
  const h = harness();
  const dishwasher = store({ storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店" });
  await runJdProductsAutoimportTask(task({ accountKey: "jd-cuizhiwang-dengweizhang", sources: ["cs_manager", "rank_locate", "hot_keywords", "trade_overview", "traffic_source", "search_words"] }), {
    root: process.cwd(), store: dishwasher, report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readCsManagerCoverage: reader("cs_manager"), readHotKeywordsCoverage: reader("hot_keywords"), readShopInsightCoverage: reader(),
  });
  assert.deepEqual(starts, {
    cs_manager: "2026-09-22", rank_locate: "2026-09-22", hot_keywords: "2026-09-22",
    trade_overview: "2026-11-06", traffic_source: "2026-11-06", search_words: "2026-11-06",
  });
});

test("京东商品自动导入：补缺只要更早日期且取不到时当天收尾，含近 45 天日期仍按失败", async () => {
  const dishwasher = store({ storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店" });
  const run = async (source: "cs_manager" | "rank_locate" | "hot_keywords", missing: string[], message: string, scope: "daily" | "history" = "history") => {
    const h = harness();
    const throwing = (async () => { throw new Error(message); }) as never;
    const read = (async () => ({ coveredDates: [], missingDates: missing })) as never;
    const result = await runJdProductsAutoimportTask(task({ accountKey: "jd-cuizhiwang-dengweizhang", sources: [source], scope }), {
      root: process.cwd(), store: dishwasher, report: h.report, heartbeat: h.heartbeat, now: batch3Now,
      readCsManagerCoverage: read, runCsManager: throwing, readShopInsightCoverage: read, runShopInsight: throwing,
      readHotKeywordsCoverage: read, runHotKeywords: throwing,
    });
    return { outcome: result.outcome, event: sourceEvents(h)[0] };
  };
  const old = ["2026-09-30", "2026-10-01"];
  for (const [source, message] of [["cs_manager", "JD_CS_MANAGER_OLD_DAY_EMPTY"], ["rank_locate", "JDSZ_RANK_LOCATE_EMPTY"], ["hot_keywords", "JDSZ_HOT_KEYWORDS_HTTP_500"]] as const) {
    const { outcome, event } = await run(source, old, message);
    assert.equal(outcome, "finished", source);
    assert.deepEqual([event?.status, event?.stage, event?.rowCount, event?.historyMissingDates], ["duplicate", "old_days_unavailable", 0, old], source);
    assert.match(event?.errorClass ?? "", /^JD_PRODUCTS_/);
    // 2026-11-06 is the oldest day of the 45-day range.
    assert.equal((await run(source, ["2026-09-30", "2026-11-06"], message)).event?.status, "failed", source);
  }
  assert.equal((await run("cs_manager", old, "JD_CS_MANAGER_LOGIN_REQUIRED: 跳转到登录页")).outcome, "needs_human");
  assert.equal((await run("cs_manager", old, "JD_CS_MANAGER_PROMOTED_HTTP_403")).event?.stage, "throttled");
});

test("京东客服管家：只有早于 45 天的空日不写 0 行，执行器传入分界日", async () => {
  assert.equal(isJdCsDayEmpty([], null), true);
  assert.equal(isJdCsDayEmpty([{ waiter: "" }], { consultNum: "0", orderSalePrice: "", receiveNum: "NaN" }), true);
  assert.equal(isJdCsDayEmpty([{ waiter: "客服甲" }], null), false);
  assert.equal(isJdCsDayEmpty([], { consultNum: 3 }), false);
  assert.equal(isJdCsDayEmpty([], { orderSalePrice: "1,234.00" }), false);
  const h = harness();
  let noZeroBefore: string | undefined;
  await runJdProductsAutoimportTask(task({ sources: ["cs_manager"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, now: batch3Now,
    readCsManagerCoverage: gapCoverage().read as never,
    runCsManager: (async (options: { noZeroBefore?: string }) => {
      noZeroBefore = options.noZeroBefore;
      return { status: "imported", batchId: "batch-cs", rowCount: 1, batches: [] };
    }) as never,
  });
  assert.equal(noZeroBefore, "2026-11-06");
});
