import { apiTaskWindowObserved, apiTaskWindowStart } from "../lib/jackyun/api-clock";
import type { JackyunServerClock } from "../lib/jackyun/direct-http";
import { createHash } from "node:crypto";
import { readFile, realpath, stat } from "node:fs/promises";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { readJsonFile } from "../lib/jackyun/json-file";
import type { RecoveryRequest } from "../lib/jackyun/recovery-control";
import { collectionPublicationBaseline } from "../lib/jackyun/publication-baseline";
import { assertBoundDownloadProvenance } from "../lib/jackyun/download-provenance";
import { assertJackyunHandoffEvidence, assertJackyunSnapshotEvidence, jackyunCaptureDate,
  jackyunExportFirstPolicyVersion, jackyunExportOrder, jackyunDateContext, type JackyunDateContext } from "../lib/jackyun/run-contract";
import { jackyunModuleOrder, prepareJackyunWorkbook, type JackyunModule } from "../lib/jackyun/post-download";
import { verifyJackyunModuleArtifact, type JackyunArtifactManifestModule } from "../lib/jackyun/run-artifact-verification";
import { jackyunWebSessionTransport } from "../lib/jackyun/web-session-export";
import { jackyunDirectTransport } from "../lib/jackyun/direct-export";
import { jackyunApiTransport } from "../lib/jackyun/api-plan";
import { runJackyunDownload, type JackyunDownloadRunOptions } from "./jackyun-download-runner";
import type { BrowserHandoff } from "./jackyun-daily-runner";
import { normalizeJackyunLocalBaseUrl, verifyPublishedJackyunBatches } from "./jackyun-n8n-pipeline";
import { jackyunSalesPeriod } from "../lib/jackyun/sales-period";

export type JackyunExportFirstPlan = JackyunDateContext & {
  version: 1 | 2;
  protocol: typeof jackyunExportFirstPolicyVersion;
  executionId: string;
  runId: string;
  runDate: string;
  asOfDate: string;
  salesStartDate?: string;
  baseUrl: string;
  createdAt: string;
  phase: "exporting" | "exported" | "validating" | "validated" | "importing" | "imported" | "completed";
  exports: Partial<Record<JackyunModule, { handoffSha256: string; fileSha256: string; bytes: number }>>;
  exportIntent?: JackyunModule;
  exportTransport?: typeof jackyunWebSessionTransport | typeof jackyunDirectTransport | typeof jackyunApiTransport;
  completedAt?: string;
};
// Exported for the same reason as `paths` above (方案.md
// jackyun-daily-task-queue-20261206 §3): the shape `readBoundHandoff`/
// `runImports`/`verifyImports` require as their `policy` parameter.
export type Policy = {
  version: string;
  browser: { downloadDirectory: string; allowedDownloadHosts: string[]; controller: { profileDirectory: string } };
};
export type ExportFirstDependencies = {
  root: string;
  lockDirectory?: string;
  now?: () => Date;
  request?: typeof fetch;
  runDownload?: typeof runJackyunDownload;
  recoveryRequest?: RecoveryRequest;
  assertOwned?: () => Promise<void>;
  recoverIncompleteModules?: boolean;
};
const sha = (bytes: Uint8Array | string) => createHash("sha256").update(bytes).digest("hex");
const nowOf = (deps: ExportFirstDependencies) => (deps.now?.() ?? new Date()).toISOString();
// Exported so `tools/autoimport/jackyun-daily-runner.ts` (plan B task-queue
// executor, 方案.md jackyun-daily-task-queue-20261206) can compute the exact
// same `outputs/jackyun-import-runs` / `outputs/jackyun-browser-events`
// physical directories `runApiExports`/`runJackyunDownload`/`readBoundHandoff`
// are hardwired to -- never a second, diverging path convention. Only the
// export keyword changed here; the function body is unmoved and unchanged.
export function paths(root: string) {
  return {
    outputRoot: path.join(root, "outputs", "jackyun-import-runs"),
    eventRoot: path.join(root, "outputs", "jackyun-browser-events"),
    pipelineRoot: path.join(root, "outputs", "jackyun-export-first"),
    validationRoot: path.join(root, "outputs", "jackyun-export-first-validation"),
  };
}
function handoffPath(root: string, plan: JackyunExportFirstPlan, module: JackyunModule) {
  return path.join(paths(root).eventRoot, plan.runId, `${String(jackyunModuleOrder.indexOf(module) + 1).padStart(2, "0")}-${module}.json`);
}
function checkPlan(plan: JackyunExportFirstPlan, executionId: string) {
  jackyunSalesPeriod(plan.asOfDate, plan.salesStartDate);
  if (plan.version === 2 ? plan.salesStartDate === undefined || plan.exportTransport !== jackyunApiTransport : plan.salesStartDate !== undefined) {
    throw new Error("销售范围与计划版本不一致。");
  }
  if (![1, 2].includes(plan.version) || plan.protocol !== jackyunExportFirstPolicyVersion || plan.executionId !== executionId
    || !/^[A-Za-z0-9._-]{1,96}$/.test(plan.runId)) throw new Error("运行身份或工作流协议不一致。");
  const yesterday = new Date(`${plan.runDate}T00:00:00Z`);
  yesterday.setUTCDate(yesterday.getUTCDate() - 1);
  if (plan.runDate !== jackyunCaptureDate(plan.createdAt, plan) || plan.asOfDate !== yesterday.toISOString().slice(0, 10)
    || normalizeJackyunLocalBaseUrl(plan.baseUrl) !== "http://localhost:3000") throw new Error("计划日期或目标运营系统发生变化。");
  let incomplete = false;
  for (const moduleKey of jackyunExportOrder) {
    if (!plan.exports[moduleKey]) incomplete = true;
    else if (incomplete) throw new Error("导出清单不是规定顺序的完整前缀。");
  }
}

// Exported for the same reason as `paths` above (方案.md
// jackyun-daily-task-queue-20261206 §3 item 1/3): the task-queue runner's own
// "already downloaded, handoff checks out" per-module skip reuses this exact
// validation, never a re-typed copy. Only the export keyword changed; body
// unmoved and unchanged.
export async function readBoundHandoff(root: string, plan: JackyunExportFirstPlan, policy: Policy, module: JackyunModule) {
  const rawHandoff = await readFile(handoffPath(root, plan, module));
  const handoff = JSON.parse(rawHandoff.toString("utf8").replace(/^﻿/, "")) as BrowserHandoff;
  if (!isDeepStrictEqual(jackyunDateContext(handoff), jackyunDateContext(plan)) || handoff.schemaVersion !== 2 || handoff.runId !== plan.runId || handoff.module !== module
    || handoff.policyVersion !== plan.protocol || !Number.isSafeInteger(handoff.expectedSourceRows)
    || handoff.expectedSourceRows <= 0) throw new Error(`${module} 文件交接身份或行数无效。`);
  assertJackyunHandoffEvidence(handoff, module);
  if (!handoff.queryIntentAt || Date.parse(handoff.queryIntentAt) < Date.parse(handoff.navigationIntentAt)
    || Date.parse(handoff.queryIntentAt) > Date.parse(handoff.tableStableAt)
    || Date.parse(handoff.navigationIntentAt) < Date.parse(plan.createdAt)) throw new Error(`${module} 缺少本轮筛选证据。`);
  assertBoundDownloadProvenance(handoff.downloadProvenance, policy.browser.allowedDownloadHosts, {
    runId: plan.runId, module, policyVersion: plan.protocol,
  });
  const taskBinding = handoff.evidence?.exportTaskBinding as import("../lib/jackyun/export-task").JackyunExportTaskBinding | undefined;
  if (plan.exportTransport && (handoff.evidence?.exportTransport !== plan.exportTransport
    || handoff.evidence?.taskQuerySource !== ([jackyunDirectTransport, jackyunApiTransport].includes(plan.exportTransport) ? "direct_http_api" : "web_session_api") || !taskBinding)) throw new Error(`${module} 缺少任务与导出方式证据。`);
  if ([jackyunDirectTransport, jackyunApiTransport].includes(plan.exportTransport ?? "") && !/^[a-f0-9]{64}$/.test(String(handoff.evidence?.directPayloadSha256))) throw new Error(`${module} 缺少 HTTP 导出参数摘要。`);
  if (plan.exportTransport === jackyunApiTransport && (handoff.evidence?.controller !== "authenticated_http_api"
    || handoff.evidence.apiPreflightStartedAt !== handoff.navigationIntentAt || handoff.evidence.apiQueryCompletedAt !== handoff.tableStableAt
    || ["apiQuerySha256", "permissionSha256", "templateSha256"].some(key => !/^[a-f0-9]{64}$/.test(String(handoff.evidence?.[key]))))) throw new Error("纯接口查询、权限或参数模板证据不完整。");
  const taskWindowStartAt = plan.exportTransport === jackyunApiTransport ? apiTaskWindowStart(handoff.evidence?.serverClock as JackyunServerClock | undefined, handoff.exportIntentAt) : handoff.exportIntentAt;
  const taskObservedUpperAt = plan.exportTransport === jackyunApiTransport
    ? apiTaskWindowObserved(handoff.evidence?.serverClock as JackyunServerClock | undefined, handoff.downloadProvenance.completedAt)
    : handoff.downloadProvenance.completedAt;
  if (taskBinding && (taskBinding.version !== 1 || taskBinding.module !== module || taskBinding.sourceRows !== handoff.expectedSourceRows
    || taskBinding.sourceUrlHash !== handoff.downloadProvenance.sourceUrlHash || !/^sys-\d{1,20}$/.test(taskBinding.taskId)
    || !Number.isFinite(Date.parse(taskBinding.createdAt)) || !Number.isFinite(Date.parse(taskBinding.observedAt))
    || Date.parse(taskBinding.createdAt) < Math.floor(Date.parse(taskWindowStartAt) / 1000) * 1000
    || Date.parse(taskBinding.observedAt) < Date.parse(taskBinding.createdAt)
    || Date.parse(taskBinding.observedAt) > Date.parse(taskObservedUpperAt))) {
    throw new Error("导出任务记录与本轮文件交接不一致。");
  }
  if (handoff.downloadEventAt !== handoff.downloadProvenance.completedAt) throw new Error("下载时间不匹配。");
  if (module === "inventory" || module === "inventory_age") {
    assertJackyunSnapshotEvidence(handoff.snapshotEvidence, {
      ...jackyunDateContext(plan), module, runId: plan.runId, policyVersion: plan.protocol, snapshotDate: plan.runDate,
      navigationIntentAt: handoff.navigationIntentAt, exportIntentAt: handoff.exportIntentAt,
    });
    if (handoff.snapshotEvidence.queryIntentAt !== handoff.queryIntentAt
      || handoff.snapshotEvidence.tableStableAt !== handoff.tableStableAt) throw new Error("快照与交接时间线不一致。");
  } else if (handoff.snapshotEvidence) throw new Error("主数据或销售不接受库存快照证据。");
  if (module === "products" && !handoff.fieldChecks?.some(item => item.field === "模式" && item.value === "规格模式(SKU)")) {
    throw new Error("货品没有读回规格模式 SKU。");
  }
  if (module === "sales" && (!handoff.fieldChecks?.some(item => item.field === "统计时间类型" && item.value === "发货时间")
    || !handoff.fieldChecks.some(item => item.field === "日期区间"
      && item.value === `${jackyunSalesPeriod(plan.asOfDate, plan.salesStartDate).startDate} 00:00:00 至 ${plan.asOfDate} 23:59:59`))) {
    throw new Error("销售发货时间或计划日期范围没有精确读回。");
  }
  const directory = path.resolve(policy.browser.downloadDirectory, "jackyun", plan.runId, module);
  if (path.dirname(path.resolve(handoff.filePath)) !== directory || path.extname(handoff.filePath).toLowerCase() !== ".xlsx") {
    throw new Error("导出文件不在本轮模块专属目录中。");
  }
  const info = await stat(handoff.filePath);
  if (!info.isFile() || info.size <= 0 || info.size > 512 * 1024 * 1024
    || path.resolve(await realpath(handoff.filePath)) !== path.resolve(handoff.filePath)) throw new Error("下载文件类型、大小或实际路径无效。");
  const bytes = await readFile(handoff.filePath);
  const receipt = { handoffSha256: sha(rawHandoff), fileSha256: sha(bytes), bytes: bytes.length };
  if (receipt.fileSha256 !== handoff.downloadProvenance.sha256 || receipt.bytes !== handoff.downloadProvenance.bytes
    || (plan.exports[module] && !isDeepStrictEqual(plan.exports[module], receipt))) throw new Error("文件或交接证据已经变化。");
  if (module !== "sales") {
    const prepared = prepareJackyunWorkbook(module, bytes, { snapshotDate: plan.runDate });
    const sourceRows = module === "combos" ? prepared.validation.parentRowCount : prepared.validation.sourceRowCount;
    if (sourceRows !== handoff.expectedSourceRows) throw new Error(`${module} 页面总数与导出文件行数不一致。`);
  }
  return { handoff, receipt };
}

// Exported for the same reason as `paths` above (方案.md
// jackyun-daily-task-queue-20261206 §3 item 3): the task-queue runner's
// "dry-run validate -> real import" per-module step reuses this exact
// sequence (五表严格顺序 + 库存成本源). Only the export keyword changed; body
// unmoved and unchanged.
export async function runImports(root: string, plan: JackyunExportFirstPlan, policy: Policy, dryRun: boolean, deps: ExportFirstDependencies) {
  // This full revalidation happens before the first upload, including on retries.
  const bound = new Map<JackyunModule, BrowserHandoff>();
  for (const moduleKey of jackyunExportOrder) bound.set(moduleKey, (await readBoundHandoff(root, plan, policy, moduleKey)).handoff);
  const outputRoot = dryRun ? paths(root).validationRoot : paths(root).outputRoot;
  let costSourcePath: string | undefined;
  const baseline = deps.recoveryRequest && !dryRun ? await collectionPublicationBaseline(root, plan, {
    allowCapture: false, request: deps.request ?? fetch, baseUrl: plan.baseUrl, assertOwned: deps.assertOwned!, at: nowOf(deps),
  }) : null;
  for (const moduleKey of jackyunModuleOrder) {
    await deps.assertOwned?.();
    const handoff = bound.get(moduleKey)!;
    const options: JackyunDownloadRunOptions = {
      ...jackyunDateContext(plan), module: moduleKey, filePath: handoff.filePath, runId: plan.runId, policyVersion: plan.protocol,
      snapshotDate: moduleKey === "inventory" || moduleKey === "inventory_age" ? plan.runDate : undefined,
      snapshotEvidence: handoff.snapshotEvidence, asOfDate: moduleKey === "sales" ? plan.asOfDate : undefined,
      salesStartDate: moduleKey === "sales" ? plan.salesStartDate : undefined,
      costSourcePath: moduleKey === "sales" ? costSourcePath : undefined,
      exportStart: handoff.exportIntentAt, expectedSourceRows: handoff.expectedSourceRows,
      baseUrl: plan.baseUrl, outputRoot, downloadDirectory: policy.browser.downloadDirectory,
      downloadProvenance: handoff.downloadProvenance, handoffEvidence: {
        navigationIntentAt: handoff.navigationIntentAt, queryIntentAt: handoff.queryIntentAt,
        tableStableAt: handoff.tableStableAt, exportIntentAt: handoff.exportIntentAt, downloadEventAt: handoff.downloadEventAt,
      }, allowedDownloadHosts: policy.browser.allowedDownloadHosts, dryRun,
      assertOwned: deps.assertOwned,
      ...(baseline ? { expectedStateToken: baseline.tokens[moduleKey] } : {}),
      collectionDate: plan.runDate, collectionSalesEndDate: plan.asOfDate,
      recoveryAttempt: deps.recoverIncompleteModules,
    };
    const result = await (deps.runDownload ?? runJackyunDownload)(options).catch(error => {
      if (error instanceof Error && error.message === "JACKYUN_IMPORT_PROCESSING_WAIT") throw new Error(`JACKYUN_IMPORT_PROCESSING_WAIT_${moduleKey}`);
      throw error;
    });
    await deps.assertOwned?.();
    if (!(dryRun ? ["prepared", "duplicate_ignored"] : ["completed", "duplicate_ignored"]).includes(result.status)) {
      throw new Error(`${moduleKey} 导入或校验未完成。`);
    }
    if (moduleKey === "inventory") {
      costSourcePath = "salesCostSourcePath" in result ? result.salesCostSourcePath : result.existing.salesCostSourcePath;
      if (!costSourcePath) throw new Error("没有本轮库存成本源，禁止销售导入。");
    }
  }
}

// Exported for the same reason as `paths` above (方案.md
// jackyun-daily-task-queue-20261206 §3 item 3): the task-queue runner's final
// recheck reuses this exact `verifyJackyunModuleArtifact` +
// `verifyPublishedJackyunBatches` sequence. Only the export keyword changed;
// body unmoved and unchanged.
export async function verifyImports(root: string, plan: JackyunExportFirstPlan, policy: Policy, deps: ExportFirstDependencies) {
  const runDirectory = path.join(paths(root).outputRoot, plan.runId);
  const manifest = await readJsonFile<{ modules: Record<JackyunModule, JackyunArtifactManifestModule> }>(path.join(runDirectory, "run-manifest.json"));
  const modules = [];
  for (const moduleKey of jackyunModuleOrder) {
    await readBoundHandoff(root, plan, policy, moduleKey);
    const verified = await verifyJackyunModuleArtifact({
      ...jackyunDateContext(plan),
      runDirectory, runId: plan.runId, module: moduleKey, snapshotDate: moduleKey === "sales" ? plan.asOfDate : plan.runDate,
      salesStartDate: moduleKey === "sales" ? plan.salesStartDate : undefined,
      policyVersion: plan.protocol, manifestModule: manifest.modules[moduleKey],
      allowedDownloadHosts: policy.browser.allowedDownloadHosts, handoffPath: handoffPath(root, plan, moduleKey), requireAtomicHandoff: true,
    });
    if (!verified.batchId || !verified.rowCount) throw new Error("没有精确成功批次。");
    const audit = await readJsonFile<{ import: { result: { djangoReceipt?: { contentHash: string; rawFileHash: string } } } }>(verified.auditPath);
    modules.push({ module: moduleKey, status: "completed", batchId: verified.batchId, rowCount: verified.rowCount,
      warningCount: verified.warningCount ?? 0, outputSha256: manifest.modules[moduleKey].outputSha256!,
      djangoReceipt: audit.import.result.djangoReceipt });
  }
  return verifyPublishedJackyunBatches({ baseUrl: plan.baseUrl, asOfDate: plan.asOfDate,
    snapshotDate: plan.runDate, salesStartDate: plan.salesStartDate, modules, request: deps.request });
}
