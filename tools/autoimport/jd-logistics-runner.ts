import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";

import { writeJsonDurable } from "../../lib/jackyun/json-file";
import { newCollectionDateContext } from "../../lib/inventory/workflow-date-context";
import { validateJdStoreRegistry, type JdStore } from "../../lib/jd/store-registry";
import { assertLogisticsManifest, logisticsPlanHash, type JdLogisticsManifest, type JdLogisticsOperation, type JdLogisticsReceipt } from "../../lib/jd/logistics-manifest";
import { jdLogisticsProtocol, jdLogisticsSources, parseJdLogisticsConfig, parseJdLogisticsSettings, planJdLogisticsNotifications, selectJdLogisticsOperations, validLogisticsDate,
  type JdLogisticsConfig, type JdLogisticsExportOptions, type JdLogisticsExportResult } from "../../lib/jd/logistics-policy";
import type { JdLogisticsSource } from "../../lib/inventory/jd-logistics-contract";
import { normalizeJdLogisticsBaseUrl, exportAndValidateLogisticsOperation, importValidatedLogisticsOperation, verifyLogisticsOperation } from "../jd-logistics-n8n-pipeline";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only business
 * requests (no body) to the claimed worker thread. The scheduler therefore passes the
 * claimed task's identity through these headers rather than a JSON body. */
export const jdLogisticsAutoimportRoute = "/jd-logistics/autoimport-run";
export const jdLogisticsAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jdLogisticsAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jdLogisticsAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jdLogisticsAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jdLogisticsAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jdLogisticsAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jdLogisticsAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}
/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. */
export function parseAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): AutoimportJdLogisticsTask | null {
  const logicalRunId = headerString(headers[jdLogisticsAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jdLogisticsAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jdLogisticsAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jdLogisticsAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[jdLogisticsAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jdLogisticsAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jdLogisticsAutoimportSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || !accountKey || !planDate || !validLogisticsDate(planDate) || typeof rawSources !== "string") return null;
  const sources = rawSources.split(",");
  if (!sources.length || sources.length > jdLogisticsSources.length || new Set(sources).size !== sources.length
    || sources.some(source => !jdLogisticsSources.includes(source as JdLogisticsSource))) return null;
  return { logicalRunId, attemptId, ruleKey, chain, accountKey, planDate, sources: sources as JdLogisticsSource[] };
}

/**
 * Task-queue executor for jd-logistics (plan B / Django-tasked autoimport). Mirrors
 * `runJdLogisticsN8nPlan`/`verifyJdLogisticsN8nPlan` byte-for-byte for the shared
 * per-operation primitives (`exportAndValidateLogisticsOperation`,
 * `importValidatedLogisticsOperation`, `verifyLogisticsOperation`), but deliberately
 * drops the n8n path's deferred "export+validate every source, then import every
 * source" barrier: each claimed source here runs export → validate → import
 * immediately, one at a time, and reports its own outcome before moving to the next.
 * This is required by the task contract (`report kind=source` after each source,
 * partial completion is a normal terminal state) and is safe because the barrier's
 * only business purpose — rejecting a stale re-read of a file that changed on disk
 * between validation and import — is still enforced per-source inside
 * `importValidatedLogisticsOperation` itself (full-file reread + hash recheck
 * immediately before that source's own import). There is no cross-source content
 * dependency in the historical code: each source has its own department/sourceKind
 * scope, hash and receipt. See 方案.md §5.2/§5.4 for the product-level rationale.
 *
 * State lives entirely under outputs/autoimport/jd-logistics/<logicalRunId>/<attemptId>/
 * and never touches outputs/jd-logistics-pipeline/ (the legacy n8n plan directory).
 */

export type AutoimportJdLogisticsSource = JdLogisticsSource;
export type AutoimportJdLogisticsTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: AutoimportJdLogisticsSource[];
};
export type SourceReportStatus = "imported" | "duplicate" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: AutoimportJdLogisticsSource; status: SourceReportStatus;
  stage: string; errorClass?: string; rawFileSha256?: string; rowCount?: number; batchId?: string;
};
export type ReportFinalEvent = {
  kind: "final"; logicalRunId: string; attemptId: string; outcome: FinalOutcome; errorClass?: string;
  verify?: unknown; notify?: unknown;
};
export type Reporter = (event: ReportSourceEvent | ReportFinalEvent) => Promise<void>;
export type Heartbeat = () => Promise<void>;

/** Thrown by a caller-supplied `heartbeat` when the backend returns 409
 * `attempt_not_current` (this attempt was reclaimed/retired by another runner).
 * The task stops immediately with no further `report` calls at all — including
 * no final report — exactly as the brief requires ("应尽快中止并不再回报"). */
export class AttemptNotCurrent extends Error {
  constructor() { super("JD_LOGISTICS_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  exporter?: (options: JdLogisticsExportOptions) => Promise<JdLogisticsExportResult>;
  config?: JdLogisticsConfig; stores?: JdStore[];
  report: Reporter; heartbeat: Heartbeat;
};

function taskDirectory(root: string, task: Pick<AutoimportJdLogisticsTask, "logicalRunId" | "attemptId">) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._-]{1,96}$/.test(task.logicalRunId) || !/^[A-Za-z0-9._-]{1,96}$/.test(task.attemptId)) {
    throw new Error("JD_LOGISTICS_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  return path.join(root, "outputs", "autoimport", "jd-logistics", task.logicalRunId, task.attemptId);
}

/** Loads the same backend settings/config/store inputs the n8n plan step reads,
 * then narrows the current policy selection to only the sources the claim granted
 * (sources already imported successfully are not re-claimed by the backend, but we
 * still filter defensively so a stale/overlapping claim can never widen scope). */
async function currentSelection(options: RunnerDependencies, baseUrl: string, task: AutoimportJdLogisticsTask) {
  const config = options.config ?? parseJdLogisticsConfig(JSON.parse(await readFile(path.join(options.root, "config", "jd-logistics-sources.json"), "utf8")));
  const stores = options.stores ?? validateJdStoreRegistry(JSON.parse(await readFile(path.join(options.root, "config", "jd-store-accounts.json"), "utf8")), options.root);
  const settingsPayload = await (await (options.request ?? fetch)(
    `${baseUrl}/api/inventory/jd-logistics?operation=settings`, { method: "GET", redirect: "manual", signal: AbortSignal.timeout(120_000), headers: { accept: "application/json" } },
  )).json().catch(() => { throw new Error("JD_LOGISTICS_AUTOIMPORT_SETTINGS_UNAVAILABLE"); });
  if (!settingsPayload || settingsPayload.success !== true) throw new Error("JD_LOGISTICS_AUTOIMPORT_SETTINGS_UNAVAILABLE");
  const settings = parseJdLogisticsSettings(settingsPayload.data);
  const now = options.now ?? new Date();
  const context = newCollectionDateContext();
  const operations = selectJdLogisticsOperations(config, settings, stores, now, context)
    .filter(selection => selection.collectorStoreKey === task.accountKey && task.sources.includes(selection.sourceKind))
    .map(selection => ({ ...selection, stage: "planned" as const }));
  return { config, stores, settings, context, operations, now };
}

function loginNeedsHuman(error: unknown) {
  return error instanceof Error && /^JD_LOGISTICS_LOGIN_/.test(error.message);
}
function errorCode(error: unknown) {
  return error instanceof Error && /^JD_LOGISTICS_[A-Z_]+$/.test(error.message) ? error.message : "JD_LOGISTICS_AUTOIMPORT_FAILED_MANUAL_ACTION";
}

/** Runs one claimed task end to end: export→validate→import per source (reporting each
 * immediately), then an independent verify pass over the sources that imported, then the
 * caller-supplied notify step, then a single final report. Never throws for ordinary
 * per-source failures — those are reported and recorded, not raised — but programming/
 * contract errors (invalid task shape, settings unreachable before any source starts) do
 * throw, since no source has made observable progress yet. */
export async function runJdLogisticsAutoimportTask(task: AutoimportJdLogisticsTask, options: RunnerDependencies & {
  notify?: (plan: JdLogisticsManifest) => Promise<unknown>;
}) {
  const baseUrl = normalizeJdLogisticsBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const directory = taskDirectory(options.root, task);
  const manifestPath = path.join(directory, "manifest.json");
  await mkdir(directory, { recursive: true });
  const selection = await currentSelection(options, baseUrl, task);
  const executionId = `autoimport-${task.logicalRunId}-${task.attemptId}`.slice(0, 128);
  const plan: JdLogisticsManifest = { ...selection.context, protocolVersion: jdLogisticsProtocol, workflowKey: "jd-logistics",
    runId: `autoimport-${task.attemptId}`.slice(0, 96), executionId, createdAt: selection.now.toISOString(), updatedAt: selection.now.toISOString(),
    anchorAt: selection.now.toISOString(), baseUrl, planHash: "", stage: "planned", outcome: selection.operations.length ? "pending" : "disabled",
    operations: selection.operations, notificationPlan: planJdLogisticsNotifications(selection.settings, selection.operations), notification: { stage: "pending" } };
  plan.planHash = logisticsPlanHash(plan); assertLogisticsManifest(plan, executionId);
  const persistPlan = async (current: JdLogisticsManifest) => { current.updatedAt = new Date().toISOString(); await writeJsonDurable(manifestPath, current); };
  await persistPlan(plan);
  const assertOwner = async () => { await options.heartbeat(); };
  const pipelineOptions = { root: options.root, executionId, request: options.request, now: options.now, config: selection.config, stores: selection.stores };
  const verified: JdLogisticsOperation[] = [];
  const attempted: JdLogisticsOperation[] = [];
  let haltedForHuman: string | undefined;
  for (const operation of plan.operations) {
    if (haltedForHuman) break;
    await options.heartbeat(); // throws AttemptNotCurrent on 409; propagates out of runJdLogisticsAutoimportTask with no report at all.
    attempted.push(operation);
    const downloadDirectory = path.join(directory, "downloads", operation.operationId);
    try {
      const rows = await exportAndValidateLogisticsOperation(plan, operation, pipelineOptions, selection, assertOwner, options.exporter, persistPlan, downloadDirectory);
      const receipt = await importValidatedLogisticsOperation(plan, operation, pipelineOptions, rows, assertOwner, undefined, persistPlan);
      await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: operation.sourceKind,
        status: receipt.status, stage: "imported", rawFileSha256: operation.export?.rawFileHash, rowCount: operation.rowCount, batchId: receipt.batchId });
      verified.push(operation);
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      const code = errorCode(error);
      await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: operation.sourceKind,
        status: "failed", stage: operation.stage, errorClass: code, ...(operation.export?.rawFileHash ? { rawFileSha256: operation.export.rawFileHash } : {}) });
      if (loginNeedsHuman(error)) haltedForHuman = code;
    }
  }
  if (haltedForHuman) {
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: haltedForHuman });
    return { outcome: "needs_human" as const, errorClass: haltedForHuman };
  }
  let verifyFailure: string | undefined;
  for (const operation of verified) {
    try { await options.heartbeat(); await verifyLogisticsOperation(plan, operation, pipelineOptions, selection.settings, persistPlan); }
    catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      verifyFailure = errorCode(error); break;
    }
  }
  const verifyResult = { attempted: verified.length, verifiedCount: plan.operations.filter(op => op.stage === "verified").length, failure: verifyFailure };
  let notifyResult: unknown;
  if (!verifyFailure && options.notify && verified.length) {
    try { notifyResult = await options.notify(plan); } catch (error) { notifyResult = { failure: errorCode(error) }; }
  }
  // At least one imported/duplicate source -> finished (the backend derives business_state
  // partial vs complete from the per-source reports already sent); zero attempted sources
  // succeeding (and at least one attempted) -> failed; nothing to do at all -> finished.
  const outcome: FinalOutcome = attempted.length === 0 || verified.length > 0 ? "finished" : "failed";
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(verifyFailure ? { errorClass: verifyFailure } : {}), verify: verifyResult, notify: notifyResult });
  return { outcome, verify: verifyResult, notify: notifyResult };
}
