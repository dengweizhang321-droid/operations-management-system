import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";

import { writeJsonDurable } from "../../lib/jackyun/json-file";
import { newCollectionDateContext } from "../../lib/inventory/workflow-date-context";
import { validateJdStoreRegistry, type JdStore } from "../../lib/jd/store-registry";
import { assertLogisticsManifest, logisticsPlanHash, type JdLogisticsManifest, type JdLogisticsOperation, type JdLogisticsReceipt } from "../../lib/jd/logistics-manifest";
import { jdLogisticsProtocol, jdLogisticsSources, parseJdLogisticsConfig, parseJdLogisticsSettings, planJdLogisticsNotifications, selectJdLogisticsOperations, validLogisticsDate,
  type JdLogisticsConfig, type JdLogisticsExportOptions, type JdLogisticsExportResult } from "../../lib/jd/logistics-policy";
import type { JdLogisticsSource } from "../../lib/inventory/jd-logistics-contract";
import { normalizeJdLogisticsBaseUrl, exportAndValidateLogisticsOperation, importValidatedLogisticsOperation, verifyLogisticsOperation, computeJdLogisticsNotification } from "../jd-logistics-n8n-pipeline";
import { isJdChromiumRunLockBusyError } from "../../lib/jd/chromium-run-lock";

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
// 建议修3 (任务指令): sources some *earlier* attempt today already drove to
// succeeded/verified (claim's own completedSources field) -- see
// AutoimportJdLogisticsTask.completedSources and the notify condition below.
// Empty is the common case and carries no sources, matching the sources
// header's own "comma-joined, non-empty" convention would otherwise require
// a reserved placeholder for; absent-or-empty both parse as [].
export const jdLogisticsAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";
/** Sources in `sources` that are done already and offered again only because the
 * DingTalk notice needs the inventory pair in one plan. Absent means none. */
export const jdLogisticsAutoimportRefreshSourcesHeader = "x-teruisi-autoimport-refresh-sources";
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
  const rawCompletedSources = headers[jdLogisticsAutoimportCompletedSourcesHeader];
  const completedSources = rawCompletedSources === undefined || rawCompletedSources === "" ? [] : typeof rawCompletedSources === "string" ? rawCompletedSources.split(",") : null;
  if (completedSources === null || completedSources.length > jdLogisticsSources.length || new Set(completedSources).size !== completedSources.length
    || completedSources.some(source => !jdLogisticsSources.includes(source as JdLogisticsSource))
    || completedSources.some(source => sources.includes(source))) return null;
  const rawRefreshSources = headers[jdLogisticsAutoimportRefreshSourcesHeader] ?? "";
  if (typeof rawRefreshSources !== "string") return null;
  const refreshSources = rawRefreshSources ? rawRefreshSources.split(",") : [];
  if (new Set(refreshSources).size !== refreshSources.length || refreshSources.some(source => !sources.includes(source))) return null;
  return { logicalRunId, attemptId, ruleKey, chain, accountKey, planDate, sources: sources as JdLogisticsSource[],
    completedSources: completedSources as JdLogisticsSource[], refreshSources: refreshSources as JdLogisticsSource[] };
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
  // 建议修3 (任务指令): sources some earlier attempt today already completed;
  // see jdLogisticsAutoimportCompletedSourcesHeader. Empty when nothing has
  // completed yet (the common case: the first attempt of the day).
  completedSources: AutoimportJdLogisticsSource[];
  /** See jdLogisticsAutoimportRefreshSourcesHeader. */
  refreshSources?: AutoimportJdLogisticsSource[];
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
export type ReportAbandonEvent = {
  kind: "abandon"; logicalRunId: string; attemptId: string; reason: string;
};
export type Reporter = (event: ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent) => Promise<void>;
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

/** 阻断3 (任务指令): any exception that escapes the per-source try/catch below --
 * settings unreachable, mkdir failure, a programming/contract error, or any other
 * exception not already caught per-source -- must still produce a final report
 * before propagating, so a crash never leaves the backend's attempt stuck
 * `running` until the 15-minute heartbeat-stale reclaim. `AttemptNotCurrent` is
 * the one exception that must NOT be reported at all (the brief: "应尽快中止并
 * 不再回报") -- this attempt has already been superseded, so any report call
 * would either be rejected 409 or attach misleading evidence to whichever
 * attempt is now current. A failure while sending this best-effort report must
 * never replace or hide the original error, and must never crash the process. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: AutoimportJdLogisticsTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  const human = loginNeedsHuman(error);
  const errorClass = error instanceof Error && /^JD_LOGISTICS_[A-Z_]+$/.test(error.message) ? error.message : "AUTOIMPORT_RUNNER_FAILED";
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: human ? "needs_human" : "failed", errorClass,
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

/** Runs one claimed task end to end: export→validate→import per source (reporting each
 * immediately), then an independent verify pass over the sources that imported, then the
 * caller-supplied notify step, then a single final report. Never throws for ordinary
 * per-source failures — those are reported and recorded, not raised — but programming/
 * contract errors (invalid task shape, settings unreachable before any source starts) do
 * throw after reportRunnerFailure has attempted a best-effort final report (阻断3). */
export async function runJdLogisticsAutoimportTask(task: AutoimportJdLogisticsTask, options: RunnerDependencies) {
  try {
    return await runJdLogisticsAutoimportTaskUnguarded(task, options);
  } catch (error) {
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runJdLogisticsAutoimportTaskUnguarded(task: AutoimportJdLogisticsTask, options: RunnerDependencies) {
  const baseUrl = normalizeJdLogisticsBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const directory = taskDirectory(options.root, task);
  const manifestPath = path.join(directory, "manifest.json");
  await mkdir(directory, { recursive: true });
  const selection = await currentSelection(options, baseUrl, task);
  // Finished inventory sources are exported again only for the DingTalk notice. While
  // nothing would be sent they stay finished instead of being repeated every hour.
  const notice = planJdLogisticsNotifications(selection.settings, selection.operations);
  if (!(notice.enabled && notice.configured && notice.departmentIds.length) && task.refreshSources?.length) {
    const finished = new Set(task.refreshSources);
    task = { ...task, sources: task.sources.filter(source => !finished.has(source)), completedSources: [...task.completedSources, ...finished], refreshSources: [] };
    selection.operations = selection.operations.filter(operation => !finished.has(operation.sourceKind));
  }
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
  // A source can consist of several exports (flow after a gap): it is reported once,
  // after its last one, and the first failure ends it. Imports go oldest first, so
  // what did get in still counts as coverage for the next attempt.
  const failedSources = new Set<JdLogisticsSource>();
  let haltedForHuman: string | undefined;
  for (const [index, operation] of plan.operations.entries()) {
    if (haltedForHuman) break;
    if (failedSources.has(operation.sourceKind)) continue;
    await options.heartbeat(); // throws AttemptNotCurrent on 409; propagates out of runJdLogisticsAutoimportTask with no report at all.
    attempted.push(operation);
    const downloadDirectory = path.join(directory, "downloads", operation.operationId);
    try {
      const rows = await exportAndValidateLogisticsOperation(plan, operation, pipelineOptions, selection, assertOwner, options.exporter, persistPlan, downloadDirectory);
      const receipt = await importValidatedLogisticsOperation(plan, operation, pipelineOptions, rows, assertOwner,
        verified.findLast(item => item.sourceKind === operation.sourceKind && item.departmentId === operation.departmentId)?.receipt, persistPlan, downloadDirectory);
      verified.push(operation);
      if (plan.operations.slice(index + 1).some(item => item.sourceKind === operation.sourceKind)) continue;
      const parts = verified.filter(item => item.sourceKind === operation.sourceKind);
      await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: operation.sourceKind,
        status: parts.some(item => item.receipt?.status === "imported") ? "imported" : receipt.status, stage: "imported", rawFileSha256: operation.export?.rawFileHash,
        rowCount: parts.reduce((total, item) => total + (item.rowCount ?? 0), 0), batchId: receipt.batchId });
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      // 建议修4 (任务指令): the shared global Chromium lock was busy (another
      // workflow — still on n8n today — owns it right now). If nothing has
      // exported yet this attempt (verified.length === 0, this is the first
      // source tried), nothing is lost by giving up this attempt entirely and
      // letting the next tick retry: report `abandon`, not a per-source
      // failure, so this does not consume the ordinary retry budget. Once at
      // least one source has already exported, the same lock contention is
      // treated as this source's ordinary failure instead -- the attempt has
      // already made real progress, so abandoning it now would discard that
      // progress's already-sent reports for nothing.
      if (isJdChromiumRunLockBusyError(error) && verified.length === 0) {
        await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
        return { outcome: "abandoned" as const, reason: "lock_busy" as const };
      }
      const code = errorCode(error);
      failedSources.add(operation.sourceKind);
      console.error(`[autoimport] source failed logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} source=${operation.sourceKind} stage=${operation.stage} errorClass=${code}`);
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
  // Imports above advanced each scope's revision; verify must compare against
  // settings read now (as the legacy n8n verify step does via assertPolicy),
  // not the pre-import snapshot from the start of this attempt.
  let verifySettings = selection.settings;
  if (verified.length) {
    try { verifySettings = (await currentSelection(options, baseUrl, task)).settings; }
    catch (error) { verifyFailure = errorCode(error); }
  }
  for (const operation of verifyFailure ? [] : verified) {
    try { await options.heartbeat(); await verifyLogisticsOperation(plan, operation, pipelineOptions, verifySettings, persistPlan, path.join(directory, "downloads", operation.operationId)); }
    catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      verifyFailure = errorCode(error); break;
    }
  }
  const verifyResult = { attempted: verified.length, verifiedCount: plan.operations.filter(op => op.stage === "verified").length, failure: verifyFailure };
  // 建议修2 (任务指令): same condition the legacy n8n path used ("承运链" --
  // notifyJdLogisticsN8nPlan only ever calls Django's notify once verify has
  // succeeded with at least one source), reusing `computeJdLogisticsNotification`
  // (the pure step `notifyJdLogisticsN8nPlan` itself was refactored to share --
  // see tools/jd-logistics-n8n-pipeline.ts) so the two paths cannot drift on
  // policy/body construction or receipt validation. This runner has no
  // persisted manifest state machine of its own to resume from (per 方案.md
  // §5.4, it never touches outputs/jd-logistics-pipeline/), so it passes no
  // `onAttempt` callback -- a crash mid-call here is simply retried by the next
  // attempt, and Django's own idempotency_key (a content hash of scope/source/
  // risk/target, not of this attempt's runId) is what prevents that retry from
  // ever sending the same notification twice, exactly as the docstring on
  // `computeJdLogisticsNotification` explains.
  //
  // 建议修3 (任务指令): a single claim only ever offers task.sources (the
  // sources still outstanding for today's logical run at claim time -- see
  // tick_and_claim's own pending_sources filter), never the whole rule, so
  // "this attempt's own sources all verified" is not the same thing as
  // "today's rule is now fully covered". task.completedSources (claim's
  // complement field) carries every source an *earlier* attempt today
  // already drove to succeeded/verified; the rule is fully covered exactly
  // when this attempt's own verified sources, union'd with completedSources,
  // covers every source task.sources+task.completedSources ever named for
  // this logical run -- never notifying on a merely partial attempt, per
  // the legacy n8n path's "all sources or nothing" behaviour.
  const ruleSources = new Set([...task.sources, ...task.completedSources]);
  const coveredSources = new Set([...verified.map(operation => operation.sourceKind).filter(source => !failedSources.has(source)), ...task.completedSources]);
  const ruleFullyCovered = [...ruleSources].every(source => coveredSources.has(source));
  let notifyResult: unknown;
  if (!verifyFailure && verified.length && ruleFullyCovered) {
    try { notifyResult = (await computeJdLogisticsNotification(pipelineOptions, plan, verified)).result; }
    catch (error) { notifyResult = { failure: errorCode(error) }; }
  }
  // At least one imported/duplicate source -> finished (the backend derives business_state
  // partial vs complete from the per-source reports already sent); zero attempted sources
  // succeeding (and at least one attempted) -> failed; nothing to do at all -> finished.
  const outcome: FinalOutcome = attempted.length === 0 || verified.length > 0 ? "finished" : "failed";
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(verifyFailure ? { errorClass: verifyFailure } : {}), verify: verifyResult, notify: notifyResult });
  return { outcome, verify: verifyResult, notify: notifyResult };
}
