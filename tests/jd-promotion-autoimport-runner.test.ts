import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { inspectJdPromotionCsv } from "../lib/jd/promotion-report";
import type { JdStore } from "../lib/jd/store-registry";
import type { JdPromotionExportResult } from "../tools/jd-promotion-export";
import {
  AttemptNotCurrent,
  dailyAutoimportRunId,
  jdPromotionAutoimportSource,
  parseJdPromotionAutoimportTaskHeaders,
  runJdPromotionAutoimportTask,
  type JdPromotionAutoimportTask,
  jdPromotionAutoimportAccountKeyHeader,
  jdPromotionAutoimportAttemptIdHeader,
  jdPromotionAutoimportChainHeader,
  jdPromotionAutoimportCompletedSourcesHeader,
  jdPromotionAutoimportLogicalRunIdHeader,
  jdPromotionAutoimportPlanDateHeader,
  jdPromotionAutoimportRuleKeyHeader,
  jdPromotionAutoimportSourcesHeader,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
} from "../tools/autoimport/jd-promotion-runner";

const testShopName = "志高商用设备旗舰店";

function store(overrides: Partial<JdStore> = {}): JdStore {
  return {
    storeKey: "jd-yiyong-director",
    accountLabel: "志高亿用-总监",
    platform: "京东",
    shopName: testShopName,
    shopId: "701455",
    enabled: true,
    promotionInitialStartDate: "2026-07-01",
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

function task(overrides: Partial<JdPromotionAutoimportTask> = {}): JdPromotionAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-promotion-equipment-daily",
    chain: "jd_promotion",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-04",
    sources: [jdPromotionAutoimportSource] as const,
    completedSources: [] as const,
    ...overrides,
  };
}

function coverageResponse(startDate: string, endDate: string, promotionDates: string[]) {
  return Response.json({
    requestedPeriod: { startDate, endDate },
    coverage: {
      promotionDates,
      promotionDatesPagination: { total: promotionDates.length, returned: promotionDates.length, truncated: false },
    },
  });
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

function singleDayBytes(date: string, skuId: string) {
  return new TextEncoder().encode([
    "日期,跟单SKU ID,产品线,账户昵称,展现数,点击数,花费,总订单行,总订单金额",
    `${date.replaceAll("-", "")},${skuId},商智,志高亿用-小燕,10,2,3.25,1,998.75`,
  ].join("\r\n"));
}

type RecordedEvent = ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent;

type RegisteredBatch = { rowCount: number; dateMin: string; dateMax: string; rawFileHash: string; shopName: string };

type Harness = {
  events: RecordedEvent[];
  report: (event: RecordedEvent) => Promise<void>;
  heartbeat: () => Promise<void>;
  request: typeof fetch;
  heartbeatCount: () => number;
  registerBatch: (batchId: string, batch: RegisteredBatch) => void;
};

/** `verifyJdPromotionPublishedBatch`'s own GET /api/netshop/import?batchId=...
 * echoes back exactly whichever batch this test registered for that id
 * (via writeDailyExportResult below) -- never a fixed/guessed shape -- so the
 * runner's published-batch recheck is exercised honestly instead of being
 * satisfied by a response that merely happens to look plausible. */
function harness(coverage: (startDate: string, endDate: string) => string[]): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  const batches = new Map<string, RegisteredBatch>();
  const report = async (event: RecordedEvent) => { events.push(event); };
  const heartbeat = async () => { heartbeatCount += 1; };
  const request: typeof fetch = async (input) => {
    const url = String(input);
    if (url.includes("promotion-performance/overview")) {
      const parsed = new URL(url);
      const startDate = parsed.searchParams.get("startDate")!;
      const endDate = parsed.searchParams.get("endDate")!;
      return coverageResponse(startDate, endDate, coverage(startDate, endDate));
    }
    if (url.includes("/api/netshop/import")) {
      const parsed = new URL(url);
      const batchId = parsed.searchParams.get("batchId")!;
      const registered = batches.get(batchId);
      if (!registered) return Response.json({ items: [] });
      return Response.json({ items: [{
        id: batchId, status: "completed", source: "jd_promotion", dataset: "ad", platform: "京东", shopName: registered.shopName,
        warningCount: 0, rowCount: registered.rowCount, dateMin: registered.dateMin, dateMax: registered.dateMax,
        totals: { rawFileHash: registered.rawFileHash },
      }] });
    }
    throw new Error(`unexpected fetch ${url}`);
  };
  return {
    events, report, heartbeat, request, heartbeatCount: () => heartbeatCount,
    registerBatch: (batchId, batch) => { batches.set(batchId, batch); },
  };
}

/** Writes a real CSV file for `date`, registers its batch with the harness's
 * `/api/netshop/import` mock, and returns a JdPromotionExportResult fixture
 * whose sha256/rowCount/accountNicknames genuinely match that file -- the
 * runner's own "C 复核" step re-reads the file from disk and recomputes these
 * independently, and separately re-checks the published batch over HTTP, so
 * a fixture with fabricated values would never exercise either check
 * honestly. */
async function writeDailyExportResult(root: string, h: Harness, date: string, batchId: string): Promise<JdPromotionExportResult> {
  const bytes = singleDayBytes(date, "1001");
  const savedPath = path.join(root, `promotion-${date}.csv`);
  await writeFile(savedPath, bytes);
  const inspection = inspectJdPromotionCsv(bytes, date, date);
  h.registerBatch(batchId, { rowCount: inspection.rowCount, dateMin: date, dateMax: date, rawFileHash: inspection.sha256, shopName: testShopName });
  return {
    ok: true,
    runId: dailyAutoimportRunId("jd-promotion-equipment-daily", date),
    storeKey: "jd-yiyong-director",
    shopName: testShopName,
    startDate: date,
    endDate: date,
    reportName: `受控报表-${date}`,
    taskCreatedAt: "2026-12-04 08:00:00",
    savedPath,
    fileSizeBytes: bytes.byteLength,
    sha256: inspection.sha256,
    rowCount: inspection.rowCount,
    accountNicknames: inspection.accountNicknames,
    productLines: inspection.productLines,
    impressions: inspection.impressions,
    clicks: inspection.clicks,
    spendYuan: inspection.spendYuan,
    totalOrders: inspection.totalOrders,
    totalOrderAmountYuan: inspection.totalOrderAmountYuan,
    importResult: {
      status: "imported", batchId, rowCount: inspection.rowCount, warningCount: 0,
      source: "jd_promotion", dataset: "ad", platform: "京东", shopName: testShopName,
      dateMin: date, dateMax: date, rawFileHash: inspection.sha256,
    } as JdPromotionExportResult["importResult"],
  };
}

test("京准通推广任务队列：缺口为空时直接完成，不启动浏览器", async () => {
  const h = harness(() => allDates("2026-07-01", "2026-12-03"));
  let exporterCalled = false;
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async () => { exporterCalled = true; throw new Error("不应调用导出"); },
  });
  assert.equal(exporterCalled, false);
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.status, "duplicate");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "finished");
});

test("京准通推广任务队列：全部日期成功后一次性回报 source 并 finished", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-full-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02"];
    let coverageCallCount = 0;
    const h = harness((startDate, endDate) => {
      coverageCallCount += 1;
      return coverageCallCount === 1
        ? allDates(startDate, endDate).filter((date) => !missingDates.includes(date))
        : allDates(startDate, endDate);
    });
    const calls: string[] = [];
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => {
        calls.push(exportOptions.startDate);
        return writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`);
      },
    });
    assert.deepEqual(calls, missingDates);
    assert.equal(result.outcome, "finished");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents.length, 1);
    assert.equal(sourceEvents[0]?.status, "imported"); // Full success + confirmed closure (see the dedicated "回报 imported" test below).
    assert.equal(sourceEvents[0]?.successDateCount, 2);
    assert.equal(sourceEvents[0]?.failedDateCount, 0);
    assert.deepEqual(sourceEvents[0]?.batchIds, ["batch-2026-12-01", "batch-2026-12-02"]);
    const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
    assert.equal(finalEvents[0]?.outcome, "finished");
    assert.equal(h.heartbeatCount(), 2); // One heartbeat before each date.
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：部分日期失败（普通错误）时回报 partial 并仍 finished", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-partial-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02", "2026-12-03"];
    let coverageCallCount = 0;
    const h = harness((startDate, endDate) => {
      coverageCallCount += 1;
      if (coverageCallCount === 1) return allDates(startDate, endDate).filter((date) => !missingDates.includes(date));
      // Final re-check: 12-01 and 12-03 succeeded and are now covered; 12-02 (the failing date) is still missing.
      return allDates(startDate, endDate).filter((date) => date !== "2026-12-02");
    });
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => {
        // A genuinely ordinary, non-deterministic failure (unlike "下载任务生成
        // 失败"/"清单保留" etc., which are now needs_human -- see the dedicated
        // date-level tests below).
        if (exportOptions.startDate === "2026-12-02") throw new Error("京准通推广下载超时");
        return writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`);
      },
    });
    assert.equal(result.outcome, "finished");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents.length, 1);
    assert.equal(sourceEvents[0]?.status, "partial");
    assert.equal(sourceEvents[0]?.successDateCount, 2);
    assert.equal(sourceEvents[0]?.failedDateCount, 1);
    assert.equal(sourceEvents[0]?.errorClass, "JD_PROMOTION_AUTOIMPORT_FAILED");
    const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
    assert.equal(finalEvents[0]?.outcome, "finished");
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：一天都没补齐（普通错误）时回报 failed", async () => {
  const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => date !== "2026-12-01"));
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async () => { throw new Error("京准通推广下载超时"); },
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "failed");
});

test("京准通推广任务队列：下载任务生成失败/清单任务丢失/多个候选都归日期级需人工，错误码 JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION", async () => {
  for (const message of [
    "京准通下载任务生成失败",
    "京准通下载中心已无法找到恢复清单绑定的任务",
    "京准通下载中心出现多个本轮候选任务，拒绝猜测接管",
  ]) {
    const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => date !== "2026-12-01"));
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async () => { throw new Error(message); },
    });
    assert.equal(result.outcome, "needs_human", message);
    if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION", message);
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents[0]?.status, "failed", message);
    assert.equal(sourceEvents[0]?.errorClass, "JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION", message);
  }
});

test("京准通推广任务队列：日期级需人工（下载任务丢失）只记该日期失败，继续后续日期，final 仍 needs_human", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-date-level-human-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02", "2026-12-03"];
    const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => !missingDates.includes(date)));
    const calls: string[] = [];
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => {
        calls.push(exportOptions.startDate);
        if (exportOptions.startDate === "2026-12-02") throw new Error("京准通下载任务生成失败");
        return writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`);
      },
    });
    // Every date was attempted -- 12-01's own download task is independent of
    // 12-02's stuck one, and 12-03 is attempted after 12-02's date-level
    // failure, unlike a session-level halt.
    assert.deepEqual(calls, missingDates);
    assert.equal(result.outcome, "needs_human");
    if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents.length, 1);
    assert.equal(sourceEvents[0]?.status, "partial"); // 12-01 and 12-03 succeeded; 12-02 failed.
    assert.equal(sourceEvents[0]?.successDateCount, 2);
    assert.equal(sourceEvents[0]?.failedDateCount, 1);
    const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
    assert.equal(finalEvents[0]?.outcome, "needs_human");
    assert.equal(finalEvents[0]?.errorClass, "JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION");
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：最终 coverage 回查失败不当作补齐，记 partial 留在重试预算内", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-recheck-failed-"));
  try {
    const missingDates = ["2026-12-01"];
    let coverageCallCount = 0;
    const h = harness((startDate, endDate) => {
      coverageCallCount += 1;
      if (coverageCallCount === 1) return allDates(startDate, endDate).filter((date) => !missingDates.includes(date));
      throw new Error("网络错误：覆盖回查失败");
    });
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`),
    });
    // The date itself succeeded and the recheck call threw, so this must
    // never be silently treated as confirmed closure.
    assert.equal(result.outcome, "finished");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents.length, 1);
    assert.equal(sourceEvents[0]?.status, "partial");
    assert.equal(sourceEvents[0]?.successDateCount, 1);
    assert.equal(sourceEvents[0]?.failedDateCount, 0);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：全部日期成功且回查确认补齐时回报 imported，批次号进 batchId", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-imported-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02"];
    let coverageCallCount = 0;
    const h = harness((startDate, endDate) => {
      coverageCallCount += 1;
      return coverageCallCount === 1
        ? allDates(startDate, endDate).filter((date) => !missingDates.includes(date))
        : allDates(startDate, endDate); // Final re-check confirms the gap is now fully closed.
    });
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`),
    });
    assert.equal(result.outcome, "finished");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents.length, 1);
    assert.equal(sourceEvents[0]?.status, "imported");
    assert.equal(sourceEvents[0]?.batchId, "batch-2026-12-02"); // Most recent date's batch id.
    assert.deepEqual(sourceEvents[0]?.batchIds, ["batch-2026-12-01", "batch-2026-12-02"]);
    assert.equal(sourceEvents[0]?.successDateCount, 2);
    assert.equal(sourceEvents[0]?.failedDateCount, 0);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：安全验证类错误需人工并立即停止后续日期", async () => {
  const missingDates = ["2026-12-01", "2026-12-02"];
  const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => !missingDates.includes(date)));
  const calls: string[] = [];
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-03T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async (exportOptions) => {
      calls.push(exportOptions.startDate);
      throw new Error("京准通页面出现安全验证，已停止自动操作");
    },
  });
  assert.deepEqual(calls, ["2026-12-01"]); // Stops after the first failing date; never attempts 12-02.
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PROMOTION_LOGIN_MANUAL_ACTION");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "JD_PROMOTION_LOGIN_MANUAL_ACTION");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "needs_human");
  assert.equal(finalEvents[0]?.errorClass, "JD_PROMOTION_LOGIN_MANUAL_ACTION");
});

test("京准通推广任务队列：禁止重建类错误需人工，不自动重试", async () => {
  const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => date !== "2026-12-01"));
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async () => { throw new Error("京准通下载中心在 120 秒内未出现本轮唯一任务；清单保留，禁止重建"); },
  });
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_MANUAL_ACTION");
});

test("京准通推广任务队列：需人工时已成功的日期回报 partial 而不是 failed", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-human-partial-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02"];
    const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => !missingDates.includes(date)));
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-03T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => {
        if (exportOptions.startDate === "2026-12-01") return writeDailyExportResult(root, h, exportOptions.startDate, "batch-2026-12-01");
        throw new Error("京准通登录身份不一致：页面未显示受控账号 志高亿用-总监");
      },
    });
    assert.equal(result.outcome, "needs_human");
    const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
    assert.equal(sourceEvents[0]?.status, "partial");
    assert.equal(sourceEvents[0]?.successDateCount, 1);
    assert.equal(sourceEvents[0]?.failedDateCount, 1);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：Chromium 锁忙且本次尚未成功任何日期时 abandon lock_busy", async () => {
  const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => date !== "2026-12-01"));
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async () => { throw new Error("吉客云已有任务正在执行：另一工作流持有 Chromium 所有权锁"); },
  });
  assert.deepEqual(result, { outcome: "abandoned", reason: "lock_busy" });
  const abandonEvents = h.events.filter((event): event is ReportAbandonEvent => event.kind === "abandon");
  assert.equal(abandonEvents.length, 1);
  assert.equal(abandonEvents[0]?.reason, "lock_busy");
  assert.equal(h.events.some((event) => event.kind === "final"), false); // No final report at all when abandoning.
});

test("京准通推广任务队列：两次不同 attempt 对同一规则和日期得到相同 runId", () => {
  const first = dailyAutoimportRunId("jd-promotion-equipment-daily", "2026-12-01");
  const second = dailyAutoimportRunId("jd-promotion-equipment-daily", "2026-12-01");
  assert.equal(first, second);
  assert.equal(first, "jd-promotion-equipment-daily-20261201");
  // dailyAutoimportRunId's signature has no attemptId input at all; a different
  // rule or date does change the id, confirming it is keyed on those two alone.
  assert.notEqual(dailyAutoimportRunId("jd-promotion-cutmeat-daily", "2026-12-01"), first);
  assert.notEqual(dailyAutoimportRunId("jd-promotion-equipment-daily", "2026-12-02"), first);
  assert.match(first, /^[A-Za-z0-9._-]{1,96}$/);
});

test("京准通推广任务队列：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness((startDate, endDate) => allDates(startDate, endDate).filter((date) => date !== "2026-12-01"));
  let heartbeatCalls = 0;
  await assert.rejects(
    () => runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
      report: h.report,
      heartbeat: async () => { heartbeatCalls += 1; throw new AttemptNotCurrent(); },
      request: h.request, profileStatus: async () => "ready" as const,
      exporter: async () => { throw new Error("不应到达导出，heartbeat 应先抛出"); },
    }),
    AttemptNotCurrent,
  );
  assert.equal(heartbeatCalls, 1);
  assert.equal(h.events.length, 0); // No report call at all, including no final report.
});

test("京准通推广任务队列：header 解析只接受 daily_gap 单一来源", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [jdPromotionAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jdPromotionAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jdPromotionAutoimportRuleKeyHeader]: "jd-promotion-equipment-daily",
    [jdPromotionAutoimportChainHeader]: "jd_promotion",
    [jdPromotionAutoimportAccountKeyHeader]: "jd-yiyong-director",
    [jdPromotionAutoimportPlanDateHeader]: "2026-12-04",
    [jdPromotionAutoimportSourcesHeader]: "daily_gap",
    [jdPromotionAutoimportCompletedSourcesHeader]: "",
  };
  const parsed = parseJdPromotionAutoimportTaskHeaders(headers);
  assert.ok(parsed);
  assert.equal(parsed?.accountKey, "jd-yiyong-director");
  assert.equal(parseJdPromotionAutoimportTaskHeaders({ ...headers, [jdPromotionAutoimportSourcesHeader]: "flow" }), null);
  assert.equal(parseJdPromotionAutoimportTaskHeaders({ ...headers, [jdPromotionAutoimportChainHeader]: "jd_logistics" }), null);
  assert.equal(parseJdPromotionAutoimportTaskHeaders({ ...headers, [jdPromotionAutoimportAccountKeyHeader]: "jd-chudian-weizhang" }), null);
  assert.equal(parseJdPromotionAutoimportTaskHeaders({ ...headers, [jdPromotionAutoimportCompletedSourcesHeader]: "daily_gap" }), null);
});
