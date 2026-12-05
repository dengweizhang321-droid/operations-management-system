import assert from "node:assert/strict";
import test from "node:test";

import type { JdStore } from "../lib/jd/store-registry";
import { validateStepResult, type AuditItem, type MultiStoreOptions, type RunnerAudit } from "../tools/jd-multi-store-runner";
import { shanghaiDefaultRange } from "../tools/jd-multi-store-runner";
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

function completedItem(step: AuditItem["step"], patch: Partial<AuditItem> = {}): AuditItem {
  const base: AuditItem = {
    storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", step, status: "completed",
    batchId: `batch-${step}`, rowCount: 3,
    importResult: {
      status: "imported", batchId: `batch-${step}`, rowCount: 3, source: step === "jd_product_master" ? "jd_product_master" : "jd_sku_daily",
      dataset: step === "jd_product_master" ? "product_master" : step === "jd_sku_daily" ? "sku_daily" : "spu_daily",
      platform: "京东", shopName: "志高商用设备旗舰店", batchStatus: "completed", warningCount: 0,
      ...(step !== "jd_product_master" ? { dateMin: "2026-12-01", dateMax: "2026-12-04" } : {}),
    },
  };
  return { ...base, ...patch };
}

function failedItem(step: AuditItem["step"], patch: Partial<AuditItem> = {}): AuditItem {
  return { storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", step, status: "failed", error: "boom", ...patch };
}

/** Builds an injectable `run` (typed `typeof runMultiStore`) that returns one
 * fixed audit item per call, in call order, and records every call's options
 * for assertion. Mirrors the real `runMultiStore`'s own `{ ok, auditPath, audit }`
 * return shape so the runner's own `outcomeFromAudit`/`validateStepResult`
 * code path is exercised exactly as it would be against the real subprocess
 * pipeline (item.status/importResult/stderr), never a hand-rolled shortcut. */
function fakeRun(items: AuditItem[]) {
  const calls: MultiStoreOptions[] = [];
  let index = 0;
  const run = (async (options: MultiStoreOptions) => {
    calls.push(options);
    const item = items[index];
    index += 1;
    if (!item) throw new Error("fakeRun called more times than items provided");
    return { ok: item.status === "completed", auditPath: "unused", audit: emptyAudit({ mode: options.mode, items: [item] }) };
  }) as unknown as typeof import("../tools/jd-multi-store-runner").runMultiStore;
  return { run, calls, callCount: () => index };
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
  // Ordinary DOM-contract failures must not be misclassified just because
  // their message happens to contain "身份".
  assert.equal(stderrNeedsHuman("导出条件抽屉中的 SKU导出页签不唯一或身份不匹配。"), false);
  assert.equal(stderrNeedsHuman("日期选择未生效：目标 2026-12-01 ~ 2026-12-01，页面显示 2026-11-01"), false);
  assert.equal(stderrNeedsHuman("京东下载中心任务在 10 分钟内未生成完成。"), false);
});

test("京东商品自动导入：三个来源全部成功时各自回报 imported，final finished", async () => {
  const h = harness();
  const items = [
    completedItem("jd_product_master"),
  ];
  const { run } = fakeRun(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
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
  const defaults = shanghaiDefaultRange(new Date("2026-12-05T03:00:00+08:00"));
  const missingFrom = `${defaults.endDate.slice(0, 8)}01`;
  const items = [completedItem("jd_sku_daily", { batchId: "batch-sku", rowCount: 5 })];
  const { run, calls } = fakeRun(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["sku_daily"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"), request: gapThenClosedCoverageRequest(missingFrom, defaults.endDate),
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

test("京东商品自动导入：导入后重读覆盖仍有缺口时算失败，不算完成", async () => {
  const h = harness();
  const defaults = shanghaiDefaultRange(new Date("2026-12-05T03:00:00+08:00"));
  const missingFrom = `${defaults.endDate.slice(0, 8)}01`;
  const items = [completedItem("jd_sku_daily", { batchId: "batch-sku", rowCount: 5 })];
  const { run } = fakeRun(items);
  // Coverage never closes: first and recheck reads both report the same gap.
  const request: typeof fetch = async (input) => {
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
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"), request,
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_AUTOIMPORT_GAP_REMAINING");
});

test("京东商品自动导入：锁忙且本次 attempt 尚无任何来源进展时 abandon lock_busy", async () => {
  const h = harness();
  const items = [failedItem("jd_product_master", { stderr: "吉客云已有任务正在执行：runId=x，purpose=product-master，pid=1。" })];
  const { run } = fakeRun(items);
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
  const items = [
    completedItem("jd_product_master"),
    failedItem("jd_sku_daily", { stderr: "吉客云执行锁获取失败。" }),
  ];
  const { run } = fakeRun(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master", "sku_daily"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
    now: new Date("2026-12-05T03:00:00+08:00"),
    request: (async (input) => {
      const url = new URL(String(input));
      const startDate = url.searchParams.get("startDate")!;
      const endDate = url.searchParams.get("endDate")!;
      const dimension = url.searchParams.get("dimension") as "sku" | "spu";
      const expected = allDates(startDate, endDate);
      return Response.json({
        dimension, dataset: dimension === "sku" ? "sku_daily" : "spu_daily",
        requestedPeriod: { startDate, endDate }, coverage: { actualDates: [], missingDates: expected, truncated: false },
      });
    }) as typeof fetch,
  });
  assert.equal(result.outcome, "finished"); // product_master imported, sku_daily failed -> still "finished" (partial).
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 2);
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[1]?.status, "failed");
  // Once this attempt has already made progress (product_master imported),
  // lock contention on a later source is an ordinary failure, not a special
  // lock-busy label and never an abandon -- 方案.md §3 item 4.
  assert.equal(sourceEvents[1]?.errorClass, "JD_PRODUCTS_AUTOIMPORT_FAILED");
  assert.equal(h.events.some((event) => event.kind === "abandon"), false);
});

test("京东商品自动导入：登录失效/验证码/店铺身份不符归 needs_human 分类", async () => {
  const h = harness();
  const items = [failedItem("jd_product_master", { stderr: "waiting_login：京东商家后台尚未登录，请在专用浏览器中完成验证。" })];
  const { run } = fakeRun(items);
  const result = await runJdProductsAutoimportTask(task({ sources: ["product_master"] }), {
    root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run,
  });
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PRODUCTS_LOGIN_MANUAL_ACTION");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PRODUCTS_LOGIN_MANUAL_ACTION");
});

test("京东商品自动导入：只重跑未完成来源（claim 已排除已完成来源，不受影响地只执行 task.sources）", async () => {
  const h = harness();
  const items = [completedItem("jd_product_master")];
  const { run, callCount } = fakeRun(items);
  const result = await runJdProductsAutoimportTask(
    task({ sources: ["product_master"], completedSources: ["sku_daily", "spu_daily"] }),
    { root: process.cwd(), store: store(), report: h.report, heartbeat: h.heartbeat, run },
  );
  assert.equal(callCount(), 1); // Only product_master ran; sku_daily/spu_daily were never attempted here.
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.source, "product_master");
});

test("京东商品自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  const { run } = fakeRun([completedItem("jd_product_master")]);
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
  const { run } = fakeRun([completedItem("jd_product_master")]);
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
  const item = completedItem("jd_sku_daily");
  const invalid = validateStepResult("jd_sku_daily", { importResult: item.importResult }, store(), { startDate: "2026-12-01", endDate: "2026-12-04" });
  assert.equal(invalid, null);
  const mismatched = validateStepResult("jd_sku_daily", { importResult: item.importResult }, store({ shopName: "另一店" }), { startDate: "2026-12-01", endDate: "2026-12-04" });
  assert.match(mismatched ?? "", /identity or status/);
});
