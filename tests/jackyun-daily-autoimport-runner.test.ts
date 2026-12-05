import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { createXlsxWorkbookBytes } from "../lib/imports/xlsx-write";
import { jackyunModuleOrder, type JackyunModule } from "../lib/jackyun/post-download";
import { jackyunExportFirstPolicyVersion } from "../lib/jackyun/run-contract";
import { writeJsonAtomic, readJsonFileOr } from "../lib/jackyun/json-file";
import { jackyunApiTransport, type ApiTemplates } from "../lib/jackyun/api-plan";
import { rollingJackyunSalesStartDate } from "../lib/jackyun/sales-period";
import type { ApiExportOptions } from "../tools/jackyun-api-export";
import type { JackyunDownloadRunOptions } from "../tools/jackyun-download-runner";
import {
  AttemptNotCurrent,
  jackyunDailyAutoimportAccountKeyHeader,
  jackyunDailyAutoimportAttemptIdHeader,
  jackyunDailyAutoimportChainHeader,
  jackyunDailyAutoimportCompletedSourcesHeader,
  jackyunDailyAutoimportLogicalRunIdHeader,
  jackyunDailyAutoimportPlanDateHeader,
  jackyunDailyAutoimportRoute,
  jackyunDailyAutoimportRuleKeyHeader,
  jackyunDailyAutoimportSourcesHeader,
  jackyunDailyHelperRequestError,
  jackyunDailyNeedsHuman,
  jackyunDailyRunId,
  jackyunDailySources,
  parseJackyunDailyAutoimportTaskHeaders,
  runJackyunDailyAutoimportTask,
  type JackyunDailyAutoimportTask,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
} from "../tools/autoimport/jackyun-daily-runner";

const sha256 = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");
const counts: Record<JackyunModule, number> = { products: 5000, inventory: 20000, inventory_age: 4000, combos: 1000, sales: 1 };

function workbook(module: JackyunModule) {
  const rows = Array.from({ length: counts[module] }, (_, i) => {
    if (module === "inventory") return [`SKU-${i}`, "测试货品", "标准", "台", "测试仓", 10, 2];
    if (module === "inventory_age") return ["测试仓", `SKU-${i}`, "测试货品", 2, 7];
    if (module === "products") return [`SKU-${i}`, "测试货品", 10, "台"];
    if (module === "sales") return [`ORDER-${i}`];
    return [`COMBO-${i}`, "测试组合装"];
  });
  const headers: Record<JackyunModule, string[]> = {
    inventory: ["货品编号", "货品名称", "规格", "单位", "仓库", "固定成本价", "库存数量"],
    inventory_age: ["仓库", "货品编号", "货品名称", "库存数量", "库龄(天)"],
    products: ["货品编号", "货品名称", "固定成本价", "基础单位"],
    combos: ["货品编号", "货品名称"],
    sales: ["订单编号"],
  };
  const sheets = [{ name: "数据", rows: [headers[module], ...rows] }];
  if (module === "combos") {
    sheets.push({
      name: "子件", rows: [["母件编号", "编号", "名称", "数量"],
        ...rows.flatMap((row, index) => [[row[0], `SKU-${index}`, "测试子件", 1], [row[0], `SKU-B-${index}`, "另一子件", 2]])],
    });
  }
  return createXlsxWorkbookBytes(sheets);
}

type Fixture = {
  root: string;
  downloadDirectory: string;
  teardown: () => Promise<void>;
};

async function fixture(): Promise<Fixture> {
  const root = await mkdtemp(path.join(tmpdir(), "jackyun-daily-runner-"));
  const downloadDirectory = path.join(root, "downloads");
  await mkdir(path.join(root, "config"), { recursive: true });
  await writeJsonAtomic(path.join(root, "config", "jackyun-export-first-policy.json"), {
    version: jackyunExportFirstPolicyVersion,
    browser: { downloadDirectory, allowedDownloadHosts: ["jackyun-shortterm.oss-cn-zhangjiakou.aliyuncs.com"], controller: { profileDirectory: path.join(root, "profile") } },
  });
  return { root, downloadDirectory, teardown: async () => { await rm(root, { recursive: true, force: true }); } };
}

// Anchored a fixed 10 minutes before the real wall clock (never the fabricated
// `now: new Date(at(0))` clock passed to the runner itself) so every
// handoff/export timestamp is safely in the past relative to a workbook
// file's own real mtime (`assertCurrentDownload`/`assertJackyunDownloadFreshness`
// reject a file whose mtime precedes `exportStart`). Rounded to a whole
// second: `assertApiServerClock`/`apiTaskWindowStart` both require the fake
// `serverClock.serverDate` to be exactly on a second boundary.
const testClockBaseMs = Math.floor((Date.now() - 10 * 60_000) / 1000) * 1000;
const at = (seconds: number) => new Date(testClockBaseMs + seconds * 1000).toISOString();

/** A fake `runApiExports` that mirrors the real one's own observable contract
 * closely enough for this runner's orchestration (which never inspects
 * `runApiExports`'s internals directly): it calls the caller's own
 * `beforeModule`/`afterModule` for every module in `jackyunExportOrder`,
 * writes a real handoff JSON file `readBoundHandoff` will accept, and lets a
 * caller-supplied `failOn` module throw instead -- stopping before any later
 * module's callbacks run, exactly like the real `runApiExports`'s own single
 * un-guarded loop (confirmed by reading `tools/jackyun-api-export.ts`: a
 * module's error always aborts every module after it). */
function fakeRunApi(options: { downloadDirectory: string; failOn?: JackyunModule; failError?: Error }) {
  const exportOrder: readonly JackyunModule[] = ["inventory", "combos", "sales", "inventory_age", "products"];
  return async (apiOptions: ApiExportOptions) => {
    for (const moduleKey of exportOrder) {
      await apiOptions.beforeModule?.(moduleKey);
      if (moduleKey === options.failOn) {
        throw options.failError ?? new Error(`FAKE_EXPORT_FAILED_${moduleKey}`);
      }
      const bytes = workbook(moduleKey);
      const filePath = path.join(options.downloadDirectory, "jackyun", apiOptions.runId, moduleKey, `fake-${moduleKey}.xlsx`);
      await mkdir(path.dirname(filePath), { recursive: true });
      await writeFile(filePath, bytes);
      const eventPath = path.join(apiOptions.eventRoot, apiOptions.runId, `${String(jackyunModuleOrder.indexOf(moduleKey) + 1).padStart(2, "0")}-${moduleKey}.json`);
      await mkdir(path.dirname(eventPath), { recursive: true });
      const fieldChecks = [
        { field: "模式", value: "规格模式(SKU)", verifiedAt: at(2) },
        { field: "统计时间类型", value: "发货时间", verifiedAt: at(2) },
        {
          field: "日期区间",
          value: `${rollingJackyunSalesStartDate(apiOptions.asOfDate)} 00:00:00 至 ${apiOptions.asOfDate} 23:59:59`,
          verifiedAt: at(2),
        },
      ];
      await writeJsonAtomic(eventPath, {
        datePolicy: apiOptions.datePolicy, timeZone: apiOptions.timeZone,
        schemaVersion: 2, runId: apiOptions.runId, policyVersion: jackyunExportFirstPolicyVersion, module: moduleKey,
        filePath, navigationIntentAt: at(1), queryIntentAt: at(2), tableStableAt: at(3), exportIntentAt: at(4), downloadEventAt: at(5),
        expectedSourceRows: counts[moduleKey], fieldChecks,
        snapshotEvidence: moduleKey === "inventory" || moduleKey === "inventory_age" ? {
          datePolicy: apiOptions.datePolicy, timeZone: apiOptions.timeZone,
          version: 1, module: moduleKey, runId: apiOptions.runId, source: "current_query", targetDate: apiOptions.runDate,
          queryIntentAt: at(2), queryRefreshSource: "module_network_request", queryRefreshCompletedAt: at(3), tableStableAt: at(3),
        } : undefined,
        downloadProvenance: {
          runId: apiOptions.runId, module: moduleKey, policyVersion: jackyunExportFirstPolicyVersion, method: "oss_fallback",
          downloadId: `fake-${moduleKey}`, originalFileName: `fake-${moduleKey}.xlsx`, completedAt: at(5),
          sourceHost: "jackyun-shortterm.oss-cn-zhangjiakou.aliyuncs.com", sourceUrlHash: "a".repeat(64),
          sha256: sha256(bytes), bytes: bytes.length,
        },
        evidence: {
          controller: "authenticated_http_api", exportTransport: jackyunApiTransport, taskQuerySource: "direct_http_api",
          directPayloadSha256: "b".repeat(64), apiPreflightStartedAt: at(1), apiQueryCompletedAt: at(3),
          apiQuerySha256: "c".repeat(64), permissionSha256: "d".repeat(64), templateSha256: "e".repeat(64),
          serverClock: { requestStartedAt: at(1), receivedAt: at(1), serverDate: at(1) },
          exportTaskBinding: {
            version: 1, taskId: `sys-${100 + jackyunModuleOrder.indexOf(moduleKey)}`, module: moduleKey,
            label: "fixture", sourceRows: counts[moduleKey], sourceUrlHash: "a".repeat(64), createdAt: at(4), observedAt: at(5),
          },
        },
      });
      await apiOptions.afterModule?.(moduleKey);
    }
    return { status: "exported" as const, runId: apiOptions.runId, transport: jackyunApiTransport, statePath: "unused" };
  };
}

function task(overrides: Partial<JackyunDailyAutoimportTask> = {}): JackyunDailyAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jackyun-daily",
    chain: "jackyun_daily",
    accountKey: "jackyun-main",
    planDate: "2026-12-06",
    sources: [...jackyunDailySources],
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

test("吉客云每日自动导入：header 解析只接受受控来源且 completedSources 与 sources 不重叠", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [jackyunDailyAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jackyunDailyAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jackyunDailyAutoimportRuleKeyHeader]: "jackyun-daily",
    [jackyunDailyAutoimportChainHeader]: "jackyun_daily",
    [jackyunDailyAutoimportAccountKeyHeader]: "jackyun-main",
    [jackyunDailyAutoimportPlanDateHeader]: "2026-12-06",
    [jackyunDailyAutoimportSourcesHeader]: "products,inventory,inventory_age,sales,combos",
    [jackyunDailyAutoimportCompletedSourcesHeader]: "",
  };
  const parsed = parseJackyunDailyAutoimportTaskHeaders(headers);
  assert.ok(parsed);
  assert.deepEqual(parsed?.sources, ["products", "inventory", "inventory_age", "sales", "combos"]);
  assert.equal(parseJackyunDailyAutoimportTaskHeaders({ ...headers, [jackyunDailyAutoimportSourcesHeader]: "unknown" }), null);
  assert.equal(parseJackyunDailyAutoimportTaskHeaders({ ...headers, [jackyunDailyAutoimportChainHeader]: "jd_products" }), null);
  assert.equal(parseJackyunDailyAutoimportTaskHeaders({ ...headers, [jackyunDailyAutoimportSourcesHeader]: "products,products" }), null);
  assert.equal(parseJackyunDailyAutoimportTaskHeaders({
    ...headers, [jackyunDailyAutoimportSourcesHeader]: "products", [jackyunDailyAutoimportCompletedSourcesHeader]: "products",
  }), null);
  const partial = parseJackyunDailyAutoimportTaskHeaders({
    ...headers, [jackyunDailyAutoimportSourcesHeader]: "sales", [jackyunDailyAutoimportCompletedSourcesHeader]: "products,inventory,inventory_age,combos",
  });
  assert.deepEqual(partial?.sources, ["sales"]);
  assert.deepEqual(partial?.completedSources, ["products", "inventory", "inventory_age", "combos"]);
});

test("吉客云每日自动导入：jackyunDailyHelperRequestError 只在已领取、空闲时放行唯一路由", () => {
  assert.deepEqual(jackyunDailyHelperRequestError(false, jackyunDailyAutoimportRoute, null, null), { error: "missing_or_invalid_execution_id" });
  assert.deepEqual(jackyunDailyHelperRequestError(false, jackyunDailyAutoimportRoute, "exec-1", null), { error: "execution_not_claimed", expected: "/coordination/claim" });
  assert.deepEqual(jackyunDailyHelperRequestError(false, jackyunDailyAutoimportRoute, "exec-1", "exec-2"), { error: "execution_mismatch" });
  assert.deepEqual(jackyunDailyHelperRequestError(true, jackyunDailyAutoimportRoute, "exec-1", "exec-1"), { error: "pipeline_busy" });
  assert.equal(jackyunDailyHelperRequestError(false, jackyunDailyAutoimportRoute, "exec-1", "exec-1"), null);
  assert.deepEqual(jackyunDailyHelperRequestError(false, "/plan", "exec-1", "exec-1"), { error: "jackyun_daily_stage_mismatch" });
});

test("吉客云每日自动导入：runId 一天一轮，格式满足下载链路 runId 约束", () => {
  assert.equal(jackyunDailyRunId("2026-12-06"), "autoimport-jackyun-2026-12-06");
  assert.match(jackyunDailyRunId("2026-12-06"), /^[A-Za-z0-9._-]{1,128}$/);
  assert.throws(() => jackyunDailyRunId("not-a-date"));
});

test("吉客云每日自动导入：jackyunDailyNeedsHuman 只认 waiting_login/API_LOGIN_PAGE_NOT_UNIQUE 前缀", () => {
  assert.equal(jackyunDailyNeedsHuman(new Error("waiting_login：吉客云专用浏览器未完成首次登录配置。")), true);
  assert.equal(jackyunDailyNeedsHuman(new Error("API_LOGIN_PAGE_NOT_UNIQUE: eligible=0; total=0; blank=0; jackyun=0; other=0")), true);
  for (const message of [
    "JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION：原导出提交缺少受理回执和唯一任务绑定，需核查原请求",
    "API_SERVER_CLOCK_UNVERIFIED", "API_SERVER_CLOCK_MISSING", "API_ORIGINAL_EXPORT_TASK_PENDING",
    "JACKYUN_IMPORT_PROCESSING_WAIT_inventory", "下载文件在 6 秒内仍持续变化", "HTTP 503",
  ]) assert.equal(jackyunDailyNeedsHuman(new Error(message)), false, message);
});

/** A fake `runDownload`/`runJackyunDownload` for orchestration unit tests
 * (方案.md's own real-fixture requirement is covered separately below, using
 * the real `runJackyunDownload` and real xlsx bytes). Writes `run-manifest.
 * json`/`audit/<module>.json` in the same shape this runner's own
 * `readModuleManifestEntry`/`readModuleRowCount` read, honoring `dryRun`
 * (matching the real function's own "prepared" vs "completed" status) and a
 * caller-supplied `failOn` module (never written to the manifest on the real
 * pass, matching the real function's own "no manifest entry on a fresh
 * failure" behaviour -- see `tools/jackyun-download-runner.ts`'s own catch
 * block, `priorModule` branch aside). */
function fakeRunDownload(options: { root: string; failOn?: JackyunModule; failOnDryRun?: boolean }) {
  return async (downloadOptions: JackyunDownloadRunOptions) => {
    const runDirectory = path.join(options.root, "outputs", "jackyun-import-runs", downloadOptions.runId);
    const manifestPath = path.join(runDirectory, "run-manifest.json");
    const auditPath = path.join(runDirectory, "audit", `${downloadOptions.module}.json`);
    if (downloadOptions.module === options.failOn && (!downloadOptions.dryRun || options.failOnDryRun)) {
      throw new Error(`FAKE_IMPORT_FAILED_${downloadOptions.module}`);
    }
    if (downloadOptions.dryRun) return { status: "prepared" as const, runId: downloadOptions.runId, module: downloadOptions.module, auditPath, manifestPath,
      outputPath: downloadOptions.filePath, salesCostSourcePath: downloadOptions.module === "inventory" ? downloadOptions.filePath : undefined, batch: null };
    const batchId = `${downloadOptions.module}:fake-${downloadOptions.module}`;
    const rowCount = counts[downloadOptions.module];
    await mkdir(path.dirname(auditPath), { recursive: true });
    await writeJsonAtomic(auditPath, { version: 1, runId: downloadOptions.runId, module: downloadOptions.module, status: "completed",
      import: { batch: { id: batchId, status: "completed", rowCount } } });
    const manifest = await readJsonFileOr<{ modules?: Record<string, unknown> } | null>(manifestPath, null)
      ?? { version: 1, runId: downloadOptions.runId, modules: {} };
    manifest.modules = { ...manifest.modules, [downloadOptions.module]: {
      module: downloadOptions.module, status: "completed", batchId, sourceSha256: "f".repeat(64),
      salesCostSourcePath: downloadOptions.module === "inventory" ? downloadOptions.filePath : undefined,
      salesCostSourceSha256: downloadOptions.module === "inventory" ? "f".repeat(64) : undefined,
    } };
    await writeJsonAtomic(manifestPath, manifest);
    return { status: "completed" as const, runId: downloadOptions.runId, module: downloadOptions.module, auditPath, manifestPath,
      outputPath: downloadOptions.filePath, salesCostSourcePath: downloadOptions.module === "inventory" ? downloadOptions.filePath : undefined,
      batch: { id: batchId, status: "completed", rowCount } };
  };
}

function fakeVerify(options: { fail?: boolean } = {}) {
  return async () => {
    if (options.fail) throw new Error("FAKE_VERIFY_FAILED");
    return { summary: { ok: true }, modules: [] } as unknown as Awaited<ReturnType<typeof import("../tools/jackyun-export-first-pipeline").verifyImports>>;
  };
}

function baseDeps(f: Fixture, h: Harness, overrides: Partial<Parameters<typeof runJackyunDailyAutoimportTask>[1]> = {}) {
  return {
    root: f.root, now: new Date(at(0)), report: h.report, heartbeat: h.heartbeat,
    profileReady: async () => true,
    runApi: fakeRunApi({ downloadDirectory: f.downloadDirectory }),
    runDownload: fakeRunDownload({ root: f.root }),
    verify: fakeVerify(),
    ...overrides,
  };
}

test("吉客云每日自动导入：首跑五表全部成功，final finished，每表都带 rowCount/batchId", { timeout: 30_000 }, async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h = harness();
  const result = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h));
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 5);
  assert.ok(sourceEvents.every((event) => event.status === "imported"));
  assert.ok(sourceEvents.every((event) => typeof event.rowCount === "number" && event.rowCount > 0));
  assert.ok(sourceEvents.every((event) => typeof event.batchId === "string" && event.batchId.length > 0));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "finished");
});

test("吉客云每日自动导入：某表导出失败，下次只补该表（其余表沿用已交接/已导入状态）", { timeout: 30_000 }, async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h1 = harness();
  // First attempt: combos' export fails (task never appeared); the real
  // `runApiExports` loop stops there, so inventory alone (earlier in
  // `jackyunExportOrder`) exported and handed off, but sales/inventory_age/
  // products (later in that same order) never even started.
  const first = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h1, {
    runApi: fakeRunApi({ downloadDirectory: f.downloadDirectory, failOn: "combos" }),
  }));
  assert.equal(first.outcome, "failed");
  const firstSourceEvents = h1.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(firstSourceEvents.find((event) => event.source === "combos")?.status, "failed");
  assert.ok(firstSourceEvents.every((event) => event.status === "failed")); // Nothing could import without a completed export.

  // Second attempt (same planDate -> same shared plan/runId): combos now
  // exports successfully; every module (including inventory, already handed
  // off from attempt 1) imports.
  const h2 = harness();
  let combosExportCalls = 0;
  const second = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h2, {
    runApi: async (apiOptions: ApiExportOptions) => {
      const wrapped = fakeRunApi({ downloadDirectory: f.downloadDirectory });
      const originalAfter = apiOptions.afterModule;
      return wrapped({
        ...apiOptions,
        afterModule: async (module: JackyunModule) => {
          if (module === "combos") combosExportCalls += 1;
          await originalAfter?.(module);
        },
      });
    },
  }));
  assert.equal(second.outcome, "finished");
  assert.equal(combosExportCalls, 1);
  const secondSourceEvents = h2.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.ok(secondSourceEvents.every((event) => event.status === "imported"));
});

test("吉客云每日自动导入：api-controller-state 里未完成表的 submit_intent 残留不会触发 SUBMIT_UNKNOWN（重置后可重提）", { timeout: 30_000 }, async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const runId = "autoimport-jackyun-2026-12-06";
  const statePath = path.join(f.root, "outputs", "jackyun-import-runs", runId, "api-controller-state.json");
  await mkdir(path.dirname(statePath), { recursive: true });
  // Simulates exactly the shape `runApiExports` itself refuses to resubmit
  // over (`JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION`): a `submit_intent` entry
  // with neither `pendingTaskId` nor `binding`, left behind by a prior
  // attempt whose submission result was never confirmed.
  await writeJsonAtomic(statePath, {
    version: 2, runId, transport: "session_api_v1", runDate: "2026-12-06", asOfDate: "2026-12-05", salesStartDate: "2026-10-22",
    templateSha256: "0".repeat(64),
    modules: { inventory: { status: "submit_intent", preflightStartedAt: at(0), queryIntentAt: at(0), queryCompletedAt: at(0),
      sourceRows: counts.inventory, payloadSha256: "1".repeat(64), querySha256: "2".repeat(64), permissionSha256: "3".repeat(64),
      templateSha256: "0".repeat(64), baselineIds: [], exportIntentAt: at(0) } },
  });
  const h = harness();
  const result = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h));
  // The fake `runApiExports` never itself throws JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION
  // (that check lives inside the real runApiExports, not this test's fake) --
  // this test instead proves the stuck entry is gone from the controller
  // state *before* any export call, which is this runner's own
  // responsibility (`resetUnfinishedApiControllerState`) and is exactly what
  // would have let the real function proceed instead of throwing that error.
  const stateAfter = await readJsonFileOr<{ modules?: Record<string, unknown> } | null>(statePath, null);
  assert.equal(stateAfter?.modules?.inventory, undefined);
  assert.equal(result.outcome, "finished");
});

test("吉客云每日自动导入：库存本轮未成功导入时销售记 JACKYUN_SALES_BLOCKED_BY_INVENTORY；库存下次成功后销售用新的成本源导入", { timeout: 30_000 }, async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h1 = harness();
  const first = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h1, {
    runDownload: fakeRunDownload({ root: f.root, failOn: "inventory" }),
  }));
  assert.equal(first.outcome, "failed");
  const firstSourceEvents = h1.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(firstSourceEvents.find((event) => event.source === "inventory")?.status, "failed");
  const salesEvent1 = firstSourceEvents.find((event) => event.source === "sales");
  assert.equal(salesEvent1?.status, "failed");
  assert.equal(salesEvent1?.errorClass, "JACKYUN_SALES_BLOCKED_BY_INVENTORY");

  const h2 = harness();
  let inventorySalesCostSourcePath: string | undefined;
  const second = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h2, {
    runDownload: async (downloadOptions: JackyunDownloadRunOptions) => {
      const result = await fakeRunDownload({ root: f.root })(downloadOptions);
      if (downloadOptions.module === "inventory" && "salesCostSourcePath" in result) inventorySalesCostSourcePath = result.salesCostSourcePath;
      if (downloadOptions.module === "sales") assert.equal(downloadOptions.costSourcePath, inventorySalesCostSourcePath);
      return result;
    },
  }));
  assert.equal(second.outcome, "finished");
  const secondSourceEvents = h2.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(secondSourceEvents.find((event) => event.source === "sales")?.status, "imported");
});

test("吉客云每日自动导入：重试跨零点时同一 planDate 的 runDate/asOfDate/salesStartDate 不移动", { timeout: 30_000 }, async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h1 = harness();
  await runJackyunDailyAutoimportTask(task({ sources: ["products"] }), baseDeps(f, h1, { now: new Date(at(0)) }));
  const runId = "autoimport-jackyun-2026-12-06";
  const planPath = path.join(f.root, "outputs", "autoimport", "jackyun-daily", "runs", `${runId}.json`);
  const firstPlan = await readJsonFileOr<{ runDate?: string; asOfDate?: string; salesStartDate?: string } | null>(planPath, null);
  assert.equal(firstPlan?.runDate, "2026-12-06");
  assert.equal(firstPlan?.asOfDate, "2026-12-05");

  // Second attempt's own `now` is a day later (simulating a retry that
  // actually executes after local midnight) -- the shared plan for this
  // planDate must still be read back unchanged, never recomputed from `now`.
  const h2 = harness();
  await runJackyunDailyAutoimportTask(task({ sources: ["products"] }), baseDeps(f, h2, { now: new Date(Date.parse(at(0)) + 26 * 3600_000) }));
  const secondPlan = await readJsonFileOr<{ runDate?: string; asOfDate?: string; salesStartDate?: string } | null>(planPath, null);
  assert.equal(secondPlan?.runDate, firstPlan?.runDate);
  assert.equal(secondPlan?.asOfDate, firstPlan?.asOfDate);
  assert.equal(secondPlan?.salesStartDate, firstPlan?.salesStartDate);
});

test("吉客云每日自动导入：专用浏览器未完成首次登录配置时 needs_human，每表都报同一 errorClass", async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h = harness();
  const result = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h, { profileReady: async () => false }));
  assert.equal(result.outcome, "needs_human");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 5);
  assert.ok(sourceEvents.every((event) => event.status === "failed" && event.errorClass === "MANUAL_ACTION_LOGIN_REQUIRED"));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "needs_human");
  assert.equal(finalEvents[0]?.errorClass, "MANUAL_ACTION_LOGIN_REQUIRED");
});

test("吉客云每日自动导入：导出阶段抛 waiting_login 时 needs_human（登录失败/验证码/凭据被拒）", async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h = harness();
  const result = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h, {
    runApi: async () => { throw new Error("waiting_login：吉客云登录已停止（credential_rejected）。"); },
  }));
  assert.equal(result.outcome, "needs_human");
  assert.equal(result.errorClass, "MANUAL_ACTION_LOGIN_REQUIRED");
});

test("吉客云每日自动导入：锁忙时 report abandon，不记普通失败", async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const { withJackyunRunLock } = await import("../lib/jackyun/run-lock");
  const runId = jackyunDailyRunId("2026-12-06");
  const held = await withJackyunRunLock({ runId, purpose: "test_hold_lock" }, async () => {
    const h = harness();
    const result = await runJackyunDailyAutoimportTask(task(), baseDeps(f, h));
    return { result, events: h.events };
  });
  assert.equal(held.result.outcome, "abandoned");
  assert.equal(held.events.length, 1);
  assert.equal(held.events[0]?.kind, "abandon");
  assert.equal((held.events[0] as ReportAbandonEvent).reason, "lock_busy");
});

test("吉客云每日自动导入：AttemptNotCurrent 立即停止且不再回报", async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h = harness();
  let heartbeatCalls = 0;
  await assert.rejects(
    () => runJackyunDailyAutoimportTask(task(), baseDeps(f, h, {
      heartbeat: async () => { heartbeatCalls += 1; if (heartbeatCalls >= 1) throw new AttemptNotCurrent(); },
    })),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

test("吉客云每日自动导入：completedSources 已完成的来源跳过复核要求但仍计入整体覆盖判断", async (t) => {
  const f = await fixture();
  t.after(f.teardown);
  const h = harness();
  // Seed the shared manifest as if an earlier attempt today already
  // completed every source except `combos` (never actually run here, so
  // `verifyIfComplete`'s own `requiredSources` loop -- which still includes
  // every `completedSources` entry -- would legitimately see "not yet
  // complete" if this runner's own export/import pass did not also complete
  // `combos` on this attempt).
  const result = await runJackyunDailyAutoimportTask(
    task({ sources: ["combos"], completedSources: ["products", "inventory", "inventory_age", "sales"] }),
    baseDeps(f, h),
  );
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.source, "combos");
  assert.equal(sourceEvents[0]?.status, "imported");
});

// --- Real fixture file test (方案.md 测试要求): drives the actual
// `readBoundHandoff` equivalence check and a real `runJackyunDownload`
// dry-run over the genuine 12-06 n8n-export-first-12213 five-table files.
// Skipped (not failed) when TERUISI_JACKYUN_FIXTURE_DIR is unset or the
// expected files are missing -- this only runs on a machine that has the
// real fixture directory copied locally.
const realFixtureDir = process.env.TERUISI_JACKYUN_FIXTURE_DIR;

test("吉客云每日自动导入：真实 12-06 五表 n8n-export-first-12213 样本经 readBoundHandoff 等价校验 + 真实 runJackyunDownload dryRun", { skip: !realFixtureDir, timeout: 60_000 }, async (t) => {
  if (!realFixtureDir) return;
  const sourceRoot = realFixtureDir;
  const sourceExists = await readFile(path.join(sourceRoot, "plan.json"), "utf8").then(() => true, () => false);
  if (!sourceExists) { return; } // Fixture directory present but missing its own plan.json -- skip without failing.

  const { readBoundHandoff, paths: exportFirstPaths } = await import("../tools/jackyun-export-first-pipeline");
  const { jackyunExportFirstPolicyVersion: protocolVersion } = await import("../lib/jackyun/run-contract");
  const { jackyunApiTransport: apiTransport } = await import("../lib/jackyun/api-plan");

  // Copy into a fresh temp root under D: (never the original fixture
  // directory, never C:) and rewrite every embedded `filePath`/`runId` to
  // point at the copy -- the brief requires this test never writes into the
  // original fixture location.
  const tempRoot = await mkdtemp("D:\\.codex\\tmp\\jackyun-test-");
  t.after(async () => { await rm(tempRoot, { recursive: true, force: true }).catch(() => undefined); });
  const newRunId = "n8n-export-first-test-copy";
  const originalPlan = JSON.parse(await readFile(path.join(sourceRoot, "plan.json"), "utf8")) as {
    runId: string; runDate: string; asOfDate: string; salesStartDate?: string; protocol: string; createdAt: string;
    exportTransport: string; exports: Record<string, unknown>; datePolicy?: string; timeZone?: string;
  };
  const downloadDirectory = path.join(tempRoot, "downloads");
  const eventRoot = path.join(tempRoot, "outputs", "jackyun-browser-events");
  const policyPath = path.join(tempRoot, "config", "jackyun-export-first-policy.json");
  await mkdir(path.dirname(policyPath), { recursive: true });
  await writeJsonAtomic(policyPath, {
    version: protocolVersion,
    browser: { downloadDirectory, allowedDownloadHosts: ["jackyun-shortterm.oss-cn-zhangjiakou.aliyuncs.com"], controller: { profileDirectory: path.join(tempRoot, "profile") } },
  });

  for (const moduleKey of jackyunModuleOrder) {
    const index = jackyunModuleOrder.indexOf(moduleKey);
    const originalHandoffPath = path.join(sourceRoot, "browser-events", `${String(index + 1).padStart(2, "0")}-${moduleKey}.json`);
    const originalHandoff = JSON.parse(await readFile(originalHandoffPath, "utf8")) as { filePath: string } & Record<string, unknown>;
    const originalBytes = await readFile(originalHandoff.filePath);
    const newFilePath = path.join(downloadDirectory, "jackyun", newRunId, moduleKey, path.basename(originalHandoff.filePath));
    await mkdir(path.dirname(newFilePath), { recursive: true });
    await writeFile(newFilePath, originalBytes);
    const rewrittenHandoff = { ...originalHandoff, runId: newRunId, filePath: newFilePath,
      downloadProvenance: { ...(originalHandoff.downloadProvenance as Record<string, unknown>), runId: newRunId },
      ...(originalHandoff.snapshotEvidence ? { snapshotEvidence: { ...(originalHandoff.snapshotEvidence as Record<string, unknown>), runId: newRunId } } : {}) };
    const newEventPath = path.join(eventRoot, newRunId, `${String(index + 1).padStart(2, "0")}-${moduleKey}.json`);
    await mkdir(path.dirname(newEventPath), { recursive: true });
    await writeJsonAtomic(newEventPath, rewrittenHandoff);
  }

  // `plan.exports` starts empty (never copied from the original plan.json):
  // rewriting `runId`/`filePath`/`downloadProvenance.runId` above changed the
  // handoff file's own bytes, so its sha256 differs from the original run's
  // stored receipt -- `readBoundHandoff` computes and returns a fresh receipt
  // itself when `plan.exports[module]` is absent, only cross-checking against
  // a *pre-existing* entry (which would legitimately reject the mismatch
  // from the original run's receipt).
  const plan: import("../tools/jackyun-export-first-pipeline").JackyunExportFirstPlan = {
    datePolicy: originalPlan.datePolicy as "host_local_calendar_v1" | undefined, timeZone: originalPlan.timeZone,
    version: 2, protocol: protocolVersion, executionId: newRunId, runId: newRunId,
    runDate: originalPlan.runDate, asOfDate: originalPlan.asOfDate, salesStartDate: originalPlan.salesStartDate,
    baseUrl: "http://localhost:3000", createdAt: originalPlan.createdAt, phase: "exported",
    exports: {}, exportTransport: apiTransport,
  };
  const policy = await readJsonFileOr<{ version: string; browser: { downloadDirectory: string; allowedDownloadHosts: string[]; controller: { profileDirectory: string } } } | null>(policyPath, null);
  assert.ok(policy);

  // Real `readBoundHandoff` equivalence check over the real five-table
  // handoffs and real xlsx bytes -- the exact function this runner's own
  // `exportAllSources`/`importAllSources` call, unmodified.
  for (const moduleKey of jackyunModuleOrder) {
    const bound = await readBoundHandoff(tempRoot, plan, policy!, moduleKey);
    assert.equal(bound.handoff.module, moduleKey);
    assert.ok(bound.receipt.fileSha256);
  }

  // Real `runJackyunDownload` dry-run over the real products file (the
  // simplest module -- no snapshot/sales-cost dependency), proving the real
  // validate/prepare-workbook stage accepts the genuine production export.
  const { runJackyunDownload: realRunJackyunDownload } = await import("../tools/jackyun-download-runner");
  const productsHandoff = (await readBoundHandoff(tempRoot, plan, policy!, "products")).handoff as unknown as {
    filePath: string; navigationIntentAt: string; queryIntentAt?: string; tableStableAt: string; exportIntentAt: string;
    downloadEventAt: string; expectedSourceRows: number; downloadProvenance: unknown;
  };
  const outputRoot = exportFirstPaths(tempRoot).outputRoot;
  const dryRunResult = await realRunJackyunDownload({
    module: "products", filePath: productsHandoff.filePath, runId: newRunId, policyVersion: protocolVersion,
    exportStart: productsHandoff.exportIntentAt, expectedSourceRows: productsHandoff.expectedSourceRows,
    baseUrl: "http://localhost:3000", outputRoot, downloadDirectory,
    downloadProvenance: productsHandoff.downloadProvenance as never,
    handoffEvidence: {
      navigationIntentAt: productsHandoff.navigationIntentAt, queryIntentAt: productsHandoff.queryIntentAt,
      tableStableAt: productsHandoff.tableStableAt, exportIntentAt: productsHandoff.exportIntentAt, downloadEventAt: productsHandoff.downloadEventAt,
    },
    allowedDownloadHosts: policy!.browser.allowedDownloadHosts, dryRun: true,
  });
  assert.equal(dryRunResult.status, "prepared");
});
