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
  jdPromotionCoverageMonthSegments,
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
// Matches store()'s promotionInitialStartDate below -- every gap scan's
// chunked coverage fetch starts its first calendar-month segment here.
const testScanStartDate = "2026-07-01";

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
function harness(coverage: (startDate: string, endDate: string, scanIndex: number) => string[]): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  const batches = new Map<string, RegisteredBatch>();
  const report = async (event: RecordedEvent) => { events.push(event); };
  const heartbeat = async () => { heartbeatCount += 1; };
  // The runner now fetches coverage in calendar-month chunks (see
  // jdPromotionCoverageMonthSegments), so one logical gap scan or final
  // recheck issues several overview requests, not one. scanIndex counts
  // logical scans (1 = the opening gap scan, 2 = the final recheck), detected
  // by each scan's first chunk request always starting at the store's fixed
  // promotionInitialStartDate -- the same point every scan's segmentation
  // restarts from.
  let scanIndex = 0;
  const request: typeof fetch = async (input) => {
    const url = String(input);
    if (url.includes("promotion-performance/overview")) {
      const parsed = new URL(url);
      const startDate = parsed.searchParams.get("startDate")!;
      const endDate = parsed.searchParams.get("endDate")!;
      if (startDate === testScanStartDate) scanIndex += 1;
      return coverageResponse(startDate, endDate, coverage(startDate, endDate, scanIndex));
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
  const h = harness((startDate, endDate) => allDates(startDate, endDate)); // Fully covered -- no gap in any chunk.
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
    const h = harness((startDate, endDate, scanIndex) => {
      return scanIndex === 1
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
    const h = harness((startDate, endDate, scanIndex) => {
      if (scanIndex === 1) return allDates(startDate, endDate).filter((date) => !missingDates.includes(date));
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
    assert.equal(sourceEvents[0]?.errorClass, "JD_PROMOTION_EXPORT_TIMED_OUT");
    const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
    assert.equal(finalEvents[0]?.outcome, "finished");
    assert.equal(finalEvents[0]?.errorClass, "JD_PROMOTION_EXPORT_TIMED_OUT"); // The attempt row keeps the reason too.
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
    const h = harness((startDate, endDate, scanIndex) => {
      if (scanIndex === 1) return allDates(startDate, endDate).filter((date) => !missingDates.includes(date));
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
    assert.equal(sourceEvents[0]?.errorClass, "JD_PROMOTION_COVERAGE_UNCLASSIFIED");
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京准通推广任务队列：全部日期成功且回查确认补齐时回报 imported，批次号进 batchId", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-imported-"));
  try {
    const missingDates = ["2026-12-01", "2026-12-02"];
    const h = harness((startDate, endDate, scanIndex) => {
      return scanIndex === 1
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

test("京准通推广覆盖分段：跨月范围按自然月切分，首尾段按请求区间截断", () => {
  assert.deepEqual(jdPromotionCoverageMonthSegments("2026-07-01", "2026-12-04"), [
    { startDate: "2026-07-01", endDate: "2026-07-31" },
    { startDate: "2026-08-01", endDate: "2026-08-31" },
    { startDate: "2026-09-01", endDate: "2026-09-30" },
    { startDate: "2026-10-01", endDate: "2026-10-31" },
    { startDate: "2026-11-01", endDate: "2026-11-30" },
    { startDate: "2026-12-01", endDate: "2026-12-04" },
  ]);
});

test("京准通推广覆盖分段：单月内范围只产生一段，起止都不越过请求区间", () => {
  assert.deepEqual(jdPromotionCoverageMonthSegments("2026-12-15", "2026-12-20"), [
    { startDate: "2026-12-15", endDate: "2026-12-20" },
  ]);
  // Starting and ending on the same single day still yields exactly one segment.
  assert.deepEqual(jdPromotionCoverageMonthSegments("2026-12-15", "2026-12-15"), [
    { startDate: "2026-12-15", endDate: "2026-12-15" },
  ]);
});

test("京准通推广覆盖分段：跨年范围正确续段到下一年", () => {
  assert.deepEqual(jdPromotionCoverageMonthSegments("2026-11-20", "2027-01-10"), [
    { startDate: "2026-11-20", endDate: "2026-11-30" },
    { startDate: "2026-12-01", endDate: "2026-12-31" },
    { startDate: "2027-01-01", endDate: "2027-01-10" },
  ]);
});

test("京准通推广覆盖分段：区间无效时拒绝", () => {
  assert.throws(() => jdPromotionCoverageMonthSegments("2026-12-10", "2026-12-01"));
  assert.throws(() => jdPromotionCoverageMonthSegments("not-a-date", "2026-12-01"));
  assert.throws(() => jdPromotionCoverageMonthSegments("2026-12-01", "not-a-date"));
});

test("京准通推广任务队列：开头扫描按月分段查询，缺口按各段起止日期合并后正确", async () => {
  // 07-01..12-03 spans 6 calendar-month segments (see the dedicated segment
  // test above). Only 2026-12-01 (in the final, truncated segment) is
  // missing; every other segment reports itself fully covered. If the
  // segments' results were not merged correctly (e.g. only the last
  // segment's result were kept, or overlap/boundary dates were dropped),
  // this would see either a wrong missing set or a validation error for a
  // date outside some segment's own requested range.
  const requestedSegments: Array<{ startDate: string; endDate: string }> = [];
  const h = harness((startDate, endDate) => {
    requestedSegments.push({ startDate, endDate });
    return allDates(startDate, endDate).filter((date) => date !== "2026-12-01");
  });
  const result = await runJdPromotionAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
    exporter: async () => { throw new Error("京准通推广下载超时"); },
  });
  assert.deepEqual(requestedSegments, jdPromotionCoverageMonthSegments("2026-07-01", "2026-12-01"));
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
});

test("京准通推广任务队列：开头扫描某一段查询失败时整次扫描失败，不吞错不出部分结果", async () => {
  const h = harness((startDate) => {
    if (startDate === "2026-09-01") throw new Error("HTTP 503：京准通推广覆盖查询超时");
    return [];
  });
  let exporterCalled = false;
  await assert.rejects(
    () => runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async () => { exporterCalled = true; throw new Error("不应调用导出"); },
    }),
    /HTTP 503/,
  );
  assert.equal(exporterCalled, false);
  // The opening scan failing before any date is attempted is a plain crash:
  // reportRunnerFailure still sends exactly one final report (needs_human or
  // failed depending on the error), but never a source report (see this
  // runner's module doc on reportRunnerFailure).
  assert.equal(h.events.filter((event) => event.kind === "source").length, 0);
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "failed");
});

test("京准通推广任务队列：最终复核某一段查询失败时记 partial，不当作补齐确认", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-promotion-autoimport-recheck-chunk-failed-"));
  try {
    const missingDates = ["2026-12-01"];
    const h = harness((startDate, endDate, scanIndex) => {
      if (scanIndex === 1) return allDates(startDate, endDate).filter((date) => !missingDates.includes(date));
      // Final recheck: the early segments (Jul-Nov) succeed, but the one
      // containing the actually-imported date throws -- the recheck must
      // not merge the earlier segments' success into a confirmed closure.
      if (startDate === "2026-12-01") throw new Error("网络错误：覆盖回查该段失败");
      return allDates(startDate, endDate);
    });
    const result = await runJdPromotionAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-02T03:00:00+08:00"), store: store(),
      report: h.report, heartbeat: h.heartbeat, request: h.request, profileStatus: async () => "ready" as const,
      exporter: async (exportOptions) => writeDailyExportResult(root, h, exportOptions.startDate, `batch-${exportOptions.startDate}`),
    });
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
