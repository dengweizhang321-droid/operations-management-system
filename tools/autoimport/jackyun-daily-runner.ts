import { mkdir } from "node:fs/promises";
import path from "node:path";

import { jackyunApiTransport } from "../../lib/jackyun/api-plan";
import { readJsonDurableOr as readJsonFileOr, writeJsonDurable as writeJsonAtomic, readJsonFile } from "../../lib/jackyun/json-file";
import { withJackyunRunLock } from "../../lib/jackyun/run-lock";
import { lockBusyMessagePrefixes } from "../../lib/jd/chromium-run-lock";
import { jackyunDateContext, jackyunExportFirstPolicyVersion, newJackyunDateContext } from "../../lib/jackyun/run-contract";
import type { JackyunModule } from "../../lib/jackyun/post-download";
import { rollingJackyunSalesStartDate } from "../../lib/jackyun/sales-period";
import { runApiExports, type ApiExportOptions } from "../jackyun-api-export";
import { runJackyunDownload } from "../jackyun-download-runner";
import { getJackyunProfileStatus, normalizeJackyunLocalBaseUrl } from "../jackyun-n8n-pipeline";
import {
  paths as exportFirstPaths,
  readBoundHandoff,
  runImports,
  verifyImports,
  type JackyunExportFirstPlan,
  type Policy,
} from "../jackyun-export-first-pipeline";

/**
 * Task-queue executor for jackyun_daily (plan B / Django-tasked autoimport),
 * 方案.md jackyun-daily-task-queue-20261206 §3.
 *
 * One calendar day == one logical run == one shared runId
 * (`autoimport-jackyun-<planDate>`). Every attempt for the same planDate
 * reuses the exact same plan/handoff/download/import-manifest state the
 * legacy n8n five-table pipeline already uses -- this runner calls straight
 * into `readBoundHandoff`/`runImports`/`verifyImports` (now exported from
 * `tools/jackyun-export-first-pipeline.ts`, moved only, never changed) and
 * `runApiExports` (`tools/jackyun-api-export.ts`, unchanged), so the physical
 * directories, file-identity checks, dry-run-then-import sequence, and
 * Django-side idempotency are all byte-for-byte the same as the n8n path.
 * Only the orchestration above those primitives -- what to skip, what to
 * retry, and how to report per-source outcomes to the task-queue backend --
 * is new.
 *
 * Deliberately does not import or call anything from `outputs/jackyun-
 * export-first/active.json`, recovery-control, operator-closures,
 * fresh-restarts, or any n8n evidence reader (方案.md §3 item 8): this runner
 * has its own, separate plan file under `outputs/autoimport/jackyun-daily/`
 * and never touches the legacy n8n pipeline's own bookkeeping.
 */

export const jackyunDailyAutoimportRoute = "/jackyun/autoimport-run";
export const jackyunDailyAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jackyunDailyAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jackyunDailyAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jackyunDailyAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jackyunDailyAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jackyunDailyAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jackyunDailyAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
export const jackyunDailyAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";

// 方案.md §4 item 1: sources are the five jackyun datasets, in the backend
// rule's own vocabulary (not the export/import module order -- those are
// `jackyunExportOrder`/`jackyunModuleOrder`, both reused unchanged below).
export const jackyunDailySources = ["products", "inventory", "inventory_age", "sales", "combos"] as const;
export type JackyunDailySource = (typeof jackyunDailySources)[number];

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validPlanDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
}

export type JackyunDailyAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: JackyunDailySource[];
  completedSources: JackyunDailySource[];
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. Mirrors every other chain's own
 * `parse*AutoimportTaskHeaders` byte-for-byte except the chain name and the
 * source vocabulary (方案.md §3's own route/header contract). */
export function parseJackyunDailyAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): JackyunDailyAutoimportTask | null {
  const logicalRunId = headerString(headers[jackyunDailyAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jackyunDailyAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jackyunDailyAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jackyunDailyAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[jackyunDailyAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jackyunDailyAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jackyunDailyAutoimportSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "jackyun_daily" || !accountKey
    || !planDate || !validPlanDate(planDate) || typeof rawSources !== "string") return null;
  const sources = rawSources.split(",");
  if (!sources.length || sources.length > jackyunDailySources.length || new Set(sources).size !== sources.length
    || sources.some((source) => !jackyunDailySources.includes(source as JackyunDailySource))) return null;
  const rawCompletedSources = headers[jackyunDailyAutoimportCompletedSourcesHeader];
  const completedSources = rawCompletedSources === undefined || rawCompletedSources === "" ? [] : typeof rawCompletedSources === "string" ? rawCompletedSources.split(",") : null;
  if (completedSources === null || completedSources.length > jackyunDailySources.length || new Set(completedSources).size !== completedSources.length
    || completedSources.some((source) => !jackyunDailySources.includes(source as JackyunDailySource))
    || completedSources.some((source) => sources.includes(source))) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: sources as JackyunDailySource[], completedSources: completedSources as JackyunDailySource[],
  };
}

export function jackyunDailyHelperRequestError(busy: boolean, route: string, executionId: string | null, owner: string | null) {
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return { error: "missing_or_invalid_execution_id" as const };
  if (!owner) return { error: "execution_not_claimed" as const, expected: "/coordination/claim" as const };
  if (executionId !== owner) return { error: "execution_mismatch" as const };
  if (busy) return { error: "pipeline_busy" as const };
  if (route === jackyunDailyAutoimportRoute) return null;
  return { error: "jackyun_daily_stage_mismatch" as const };
}

export type SourceReportStatus = "imported" | "duplicate" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: JackyunDailySource; status: SourceReportStatus;
  stage: string; errorClass?: string; rawFileSha256?: string; rowCount?: number; batchId?: string;
};
export type ReportFinalEvent = {
  kind: "final"; logicalRunId: string; attemptId: string; outcome: FinalOutcome; errorClass?: string;
};
export type ReportAbandonEvent = {
  kind: "abandon"; logicalRunId: string; attemptId: string; reason: string;
};
export type Reporter = (event: ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent) => Promise<void>;
export type Heartbeat = () => Promise<void>;

/** Thrown by a caller-supplied `heartbeat` when the backend returns 409
 * `attempt_not_current` (this attempt was reclaimed/retired by another
 * runner). The task stops immediately with no further `report` calls at all
 * -- including no final report -- mirroring every other chain's
 * AttemptNotCurrent (方案.md §3 item 6). */
export class AttemptNotCurrent extends Error {
  constructor() { super("JACKYUN_DAILY_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

/** `withJackyunRunLock`/`acquireJackyunRunLock` (`lib/jackyun/run-lock.ts`)
 * throw a plain `Error` with one of three fixed Chinese prefixes when the
 * global jackyun lock is already held or its on-disk state cannot be safely
 * recovered -- always *before* `runJackyunDailyAutoimportTaskUnguarded`'s own
 * callback has run at all, so nothing in this attempt could have reported or
 * changed anything yet. Reused verbatim from `lib/jd/chromium-run-lock.ts`
 * (jackyun-generic despite the "jd" module path -- the JD chains share this
 * exact lock, not a JD-specific one) so this check cannot drift from the JD
 * chains' own lock-busy detection. */
function isJackyunRunLockBusyError(error: unknown) {
  return error instanceof Error && lockBusyMessagePrefixes.some((prefix) => error.message.startsWith(prefix));
}

/** 方案.md §3 item 7: needs_human is only ever a session/credential/browser-
 * login problem -- every login, DPAPI credential, captcha and "dedicated
 * browser not logged in yet" failure this codebase can throw uses the fixed
 * `waiting_login：` prefix (see `lib/jackyun/dpapi-login.ts`,
 * `lib/jackyun/windows-dpapi.ts`, `tools/jackyun-api-export.ts`'s own
 * `withJackyunApiSession`), and an ambiguous/multiple login page is
 * `API_LOGIN_PAGE_NOT_UNIQUE` (`tools/jackyun-api-export.ts`'s
 * `waitForUniqueJackyunLoginPage`) -- both require a human to open the
 * dedicated browser and resolve the page/credential state before any further
 * automatic attempt could possibly succeed. Everything else this runner can
 * see (task not found, submit result unknown, download timeout, import
 * 502/503/504, server clock drift, row/evidence mismatch, sales blocked by
 * inventory, `JACKYUN_IMPORT_PROCESSING_WAIT`) is an ordinary retryable
 * failure per 方案.md §3 item 7's table, including `API_SERVER_CLOCK_*` and
 * `JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION`-shaped messages despite their own
 * "MANUAL_ACTION"-looking text -- those are retried hourly, not escalated. */
export function jackyunDailyNeedsHuman(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error);
  return message.startsWith("waiting_login：") || message.startsWith("API_LOGIN_PAGE_NOT_UNIQUE");
}

/** Known stable codes this runner's own dependencies throw, returned verbatim
 * (never the free-text remainder) when `message` starts with one of them --
 * `null` when nothing recognized matches, so a caller with its own more
 * specific fallback (the attempt's own `stepFailure` classification) is
 * never forced to accept the generic code prematurely. */
function recognizedFailurePrefix(message: string): string | null {
  for (const prefix of [
    "JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION", "API_SERVER_CLOCK_UNVERIFIED", "API_SERVER_CLOCK_MISSING",
    "API_ORIGINAL_EXPORT_TASK_PENDING", "JACKYUN_IMPORT_PROCESSING_WAIT", "JACKYUN_SALES_BLOCKED_BY_INVENTORY",
  ]) if (message.startsWith(prefix)) return prefix;
  return null;
}

/** Stable errorClass for a failure this runner did not already classify more
 * specifically (方案.md §3 item 7's "需人工"/MANUAL_ACTION_* style). A
 * needs_human failure keeps a fixed, non-message-derived code so the
 * downstream 钉钉提醒 (第 2 批) never has to parse free text. */
function errorClassFor(error: unknown, needsHuman: boolean): string {
  if (needsHuman) return "MANUAL_ACTION_LOGIN_REQUIRED";
  const message = error instanceof Error ? error.message : String(error);
  return recognizedFailurePrefix(message) ?? "JACKYUN_DAILY_AUTOIMPORT_FAILED";
}

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  report: Reporter; heartbeat: Heartbeat;
  /** Injected for tests: the default implementations call the real pipeline
   * functions. Every one of these is the exact function the real n8n
   * export-first pipeline already calls -- only moved to be exported, never
   * rewritten (方案.md §5 "拆函数只移动不改逻辑"). */
  runApi?: typeof runApiExports;
  runDownload?: typeof runJackyunDownload;
  /** Injected for tests only: the real default (`verifyImports`, unchanged)
   * drives the real `verifyJackyunModuleArtifact` + `verifyPublishedJackyunBatches`
   * recheck against real on-disk audit files -- a unit test that fakes
   * `runDownload` (never running the real xlsx/sales-import pipeline) has no
   * real audit file for that recheck to read, so it injects a stand-in here
   * instead. The one real-fixture test does not override this, and so
   * exercises the genuine recheck end to end. */
  verify?: typeof verifyImports;
  profileReady?: () => Promise<boolean>;
};

function attemptLogDirectory(root: string, task: Pick<JackyunDailyAutoimportTask, "logicalRunId" | "attemptId">) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.attemptId)) {
    throw new Error("JACKYUN_DAILY_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  // 方案.md §3 item 1: "各次尝试只另写自己的日志，放在 outputs/autoimport/
  // jackyun-daily/<logicalRunId>/<attemptId>/" -- never used as the shared
  // plan/handoff/download/import-manifest location, all of which live under
  // the one shared runId instead (see `runIdFor`/`planPath` below).
  return path.join(root, "outputs", "autoimport", "jackyun-daily", task.logicalRunId, task.attemptId);
}

/** 方案.md §3 item 1: "一天一轮，runId 为 autoimport-jackyun-<planDate>" --
 * matches the download pipeline's own `^[A-Za-z0-9._-]{1,128}$` runId
 * contract (date hyphens included). */
export function jackyunDailyRunId(planDate: string): string {
  if (!validPlanDate(planDate)) throw new Error("吉客云每日任务计划日期无效。");
  return `autoimport-jackyun-${planDate}`;
}

function runPlanPath(root: string, runId: string) {
  return path.join(root, "outputs", "autoimport", "jackyun-daily", "runs", `${runId}.json`);
}

/** The task-queue runner's own plan record -- shaped to satisfy
 * `JackyunExportFirstPlan` (so `readBoundHandoff`/`runImports`/`verifyImports`
 * accept it unchanged) but persisted under this runner's own
 * `outputs/autoimport/jackyun-daily/runs/` directory, never under the legacy
 * n8n pipeline's `outputs/jackyun-export-first/`. `executionId` is set equal
 * to `runId` (this runner has no separate n8n execution id concept); nothing
 * here reads or writes `phase`/`exportIntent` as a state machine the way the
 * legacy pipeline's own `assertExportFirstAction` does -- this runner decides
 * what to do next from the plan's `exports` map and the physical artifacts on
 * disk directly, every attempt, rather than trusting a stored `phase`. */
type DailyPlan = JackyunExportFirstPlan;

function policyFrom(raw: { version: string; browser: { downloadDirectory: string; allowedDownloadHosts: string[]; controller: { profileDirectory: string } } }): Policy {
  return raw;
}

async function readPolicy(root: string): Promise<Policy> {
  return policyFrom(await readJsonFile<Policy>(path.join(root, "config", "jackyun-export-first-policy.json")));
}

/** Creates (or, on a retry within the same calendar day, returns the
 * existing) shared plan for this `planDate` -- 方案.md §3 item 1/2: "同一天
 * 各次重试共用这一轮的计划...runDate=planDate，asOfDate=planDate-1，销售
 * salesStartDate=rollingJackyunSalesStartDate(asOfDate)". A plan that already
 * exists on disk is returned as-is (its `exports` map carries whatever an
 * earlier attempt today already completed); a missing plan is created fresh.
 * Deliberately never recomputes `asOfDate`/`salesStartDate` from `now()` on a
 * retry -- both are frozen into the plan the very first time this planDate is
 * seen, so a retry that happens to run after local midnight still targets the
 * exact same business dates the first attempt did (方案.md §3 item 2 "重试跨
 * 零点也不移动日期"). */
async function ensurePlan(root: string, planDate: string, runId: string, now: Date): Promise<DailyPlan> {
  const planPath = runPlanPath(root, runId);
  const existing = await readJsonFileOr<DailyPlan | null>(planPath, null);
  if (existing) {
    if (existing.runId !== runId || existing.runDate !== planDate) throw new Error("JACKYUN_DAILY_AUTOIMPORT_PLAN_IDENTITY_CHANGED");
    return existing;
  }
  const context = newJackyunDateContext();
  const asOfDate = new Date(`${planDate}T00:00:00Z`);
  asOfDate.setUTCDate(asOfDate.getUTCDate() - 1);
  const asOfDateIso = asOfDate.toISOString().slice(0, 10);
  const plan: DailyPlan = {
    version: 2, protocol: jackyunExportFirstPolicyVersion, executionId: runId, runId,
    ...context, runDate: planDate, asOfDate: asOfDateIso, salesStartDate: rollingJackyunSalesStartDate(asOfDateIso),
    baseUrl: normalizeJackyunLocalBaseUrl("http://localhost:3000"), createdAt: now.toISOString(),
    phase: "exporting", exports: {}, exportTransport: jackyunApiTransport,
  };
  await mkdir(path.dirname(planPath), { recursive: true });
  await writeJsonAtomic(planPath, plan, true);
  return plan;
}

async function persistPlan(root: string, plan: DailyPlan) {
  await writeJsonAtomic(runPlanPath(root, plan.runId), plan);
}

/** 方案.md §3 item 3.2/§5 item 5 ("提交结果未知改为普通失败"...
 * "在每次尝试开始时重置未完成表的接口控制状态...只保留已交接表的绑定，旧的
 * 提交记录就不会挡住重提"): before this attempt's own export pass, drop every
 * `api-controller-state.json` module entry that is not `handed_off` --
 * including a `submit_intent`/`submitted` entry with no accepted task/binding
 * yet, which is exactly the shape `runApiExports` itself refuses to resubmit
 * over (`JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION`, tools/jackyun-api-export.ts
 * line 189). Only ever touches module entries; a `handed_off` module (already
 * downloaded, already handoff-verified) is left completely untouched so
 * `runApiExports`'s own `continuationOnly`/archive-identity checks still see
 * it exactly as a normal continuation. Never resets `tenantId`: the next
 * `runApiExports` call checks `state.tenantId !== tenantId` against the
 * *current* authenticated session regardless, and the field itself carries no
 * submission intent on its own. */
async function resetUnfinishedApiControllerState(root: string, runId: string) {
  const statePath = path.join(exportFirstPaths(root).outputRoot, runId, "api-controller-state.json");
  const state = await readJsonFileOr<{ modules?: Record<string, unknown> } | null>(statePath, null);
  if (!state || !state.modules || typeof state.modules !== "object") return;
  let changed = false;
  const nextModules: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(state.modules)) {
    if (entry && typeof entry === "object" && (entry as { status?: unknown }).status === "handed_off") {
      nextModules[key] = entry;
    } else {
      changed = true;
    }
  }
  if (!changed) return;
  await writeJsonAtomic(statePath, { ...state, modules: nextModules });
}

/** 方案.md §3 item 3.3: already-downloaded (handoff-verified) modules skip
 * export; everything else runs through `runApiExports` in the legacy strict
 * `jackyunExportOrder` (inventory -> combos -> sales -> inventory_age ->
 * products). `runApiExports` itself walks every module in that order on every
 * call -- a module already `handed_off` is a cheap no-op continuation inside
 * it (re-verifies the archived file's identity, calls `afterModule`, moves
 * on) -- so this function's own `beforeModule`/`afterModule` callbacks only
 * need to persist `plan.exports[module]` the moment each module's handoff is
 * confirmed, mirroring the legacy n8n `export-all` action's own callbacks
 * byte-for-byte (see tools/jackyun-export-first-pipeline.ts's `action ===
 * "export-all"` branch). */
async function exportAllSources(root: string, plan: DailyPlan, policy: Policy, deps: RunnerDependencies, heartbeat: Heartbeat) {
  await resetUnfinishedApiControllerState(root, plan.runId);
  const eventDirectory = path.join(exportFirstPaths(root).eventRoot, plan.runId);
  const outputRoot = exportFirstPaths(root).outputRoot;
  const options: ApiExportOptions = {
    ...jackyunDateContext(plan), runId: plan.runId, runDate: plan.runDate, asOfDate: plan.asOfDate, salesStartDate: plan.salesStartDate,
    outputRoot, eventRoot: exportFirstPaths(root).eventRoot, downloadDirectory: policy.browser.downloadDirectory,
    controllerVersion: 2,
    beforeModule: async () => { await heartbeat(); },
    afterModule: async (module: JackyunModule) => {
      const { receipt } = await readBoundHandoff(root, plan, policy, module);
      plan.exports[module] = receipt;
      await persistPlan(root, plan);
    },
  };
  await mkdir(eventDirectory, { recursive: true });
  await (deps.runApi ?? runApiExports)(options);
}

/** 方案.md §3 item 3.4: already-downloaded+imported modules are a cheap
 * no-op inside `runImports`/`runJackyunDownload` themselves (their own
 * `existing`/`duplicate_ignored` dedup, unchanged); everything not yet
 * imported runs the real "dry-run validate -> import" sequence in the legacy
 * strict `jackyunModuleOrder` (products -> inventory -> inventory_age ->
 * sales -> combos). `runImports` requires every one of the five exports to
 * already be bound (`readBoundHandoff` for all five) before it does anything
 * at all -- which this function's caller already guarantees by only calling
 * this once `exportAllSources` has completed every export. */
async function importAllSources(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "now" | "runDownload">) {
  const dependencies = { root, now: () => deps.now ?? new Date(), request: deps.request, runDownload: deps.runDownload };
  await runImports(root, plan, policy, true, dependencies);
  await runImports(root, plan, policy, false, dependencies);
}

/** Reads this attempt's own `run-manifest.json` for the given module, if the
 * import pipeline has already written one (方案.md §3 item 3.4/3.5). Returns
 * `null` when the manifest or the module entry is absent -- never throws,
 * since "nothing imported yet" is an entirely ordinary state for a fresh or
 * partially-completed attempt. */
async function readModuleManifestEntry(root: string, runId: string, module: JackyunModule) {
  const manifestPath = path.join(exportFirstPaths(root).outputRoot, runId, "run-manifest.json");
  const manifest = await readJsonFileOr<{ modules?: Partial<Record<JackyunModule, { status?: string; batchId?: string | null; sourceSha256?: string; outputSha256?: string; salesCostSourcePath?: string; salesCostSourceSha256?: string; error?: string }>> } | null>(manifestPath, null);
  return manifest?.modules?.[module] ?? null;
}

/** Row count for a completed module, read back from its own audit file
 * (方案.md requires `report source` to carry `rowCount`/`batchId` --
 * `run-manifest.json` itself does not store rowCount, only the audit does). */
async function readModuleRowCount(root: string, runId: string, module: JackyunModule): Promise<number | undefined> {
  const auditPath = path.join(exportFirstPaths(root).outputRoot, runId, "audit", `${module}.json`);
  const audit = await readJsonFileOr<{ import?: { batch?: { rowCount?: number } } } | null>(auditPath, null);
  const rowCount = audit?.import?.batch?.rowCount;
  return typeof rowCount === "number" ? rowCount : undefined;
}

const sourceToModule: Record<JackyunDailySource, JackyunModule> = {
  products: "products", inventory: "inventory", inventory_age: "inventory_age", sales: "sales", combos: "combos",
};

/** 方案.md §3 item 3.5 "五表都成功后跑一次复核...复核失败的表退回失败": runs
 * `verifyImports` (unchanged: `verifyJackyunModuleArtifact` for all five plus
 * `verifyPublishedJackyunBatches`) only once every module this attempt cares
 * about (`task.sources` union `task.completedSources`, i.e. every source the
 * backend's logical run has ever named) has a completed manifest entry --
 * otherwise returns `null` (verify not attempted yet, never a failure on its
 * own). */
async function verifyIfComplete(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "verify">, requiredSources: ReadonlySet<JackyunDailySource>) {
  for (const source of requiredSources) {
    const entry = await readModuleManifestEntry(root, plan.runId, sourceToModule[source]);
    if (entry?.status !== "completed") return null;
  }
  return (deps.verify ?? verifyImports)(root, plan, policy, { root, request: deps.request });
}

/** Any exception that escapes the per-source handling below -- a config/
 * policy problem before any source starts, a programming/contract error, or
 * a `report` call itself failing -- must still produce a final report before
 * propagating, so a crash never leaves the backend's attempt stuck `running`
 * until the 15-minute heartbeat-stale reclaim. `AttemptNotCurrent` is the one
 * exception that must NOT be reported at all (this attempt has already been
 * superseded); a lock-busy error is handled separately by the caller
 * (`isJackyunRunLockBusyError`, checked before this function is ever
 * reached for it). Mirrors every other chain runner's `reportRunnerFailure`. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: JackyunDailyAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  const needsHuman = jackyunDailyNeedsHuman(error);
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: needsHuman ? "needs_human" : "failed", errorClass: errorClassFor(error, needsHuman),
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

/** Heartbeats once immediately, then once a minute while `work` runs (方案.md
 * §3 item 6: "每张表开始前一次，运行期间每分钟一次"). An `AttemptNotCurrent`
 * from the periodic ticker is captured (never silently swallowed) and
 * re-thrown once `work()` itself settles, unless `work()` already threw its
 * own error first -- mirrors `tools/autoimport/tmall-daily-runner.ts`'s own
 * `withStageHeartbeat`. */
async function withTableHeartbeat<T>(heartbeat: Heartbeat, work: () => Promise<T>, intervalMs = 60_000): Promise<T> {
  await heartbeat();
  let tickerStop: AttemptNotCurrent | null = null;
  const timer = setInterval(() => {
    void heartbeat().catch((error: unknown) => { if (error instanceof AttemptNotCurrent) tickerStop = error; });
  }, intervalMs);
  let result: T;
  try {
    result = await work();
  } finally {
    clearInterval(timer);
  }
  if (tickerStop) throw tickerStop;
  return result;
}

/**
 * Runs one claimed jackyun_daily task end to end (方案.md §3):
 *
 * 1. Resolves (or creates) this planDate's shared plan and the global
 *    jackyun run lock (held for the whole attempt, purpose
 *    `autoimport_jackyun_daily`) -- lock contention is reported as
 *    `abandon reason=lock_busy`, never an ordinary per-source failure, since
 *    nothing in this attempt could have made any progress yet.
 * 2. Exports every module not yet handed off (`exportAllSources`), resetting
 *    any stuck `submit_intent` controller entry first so a prior attempt's
 *    unresolved submission never blocks resubmission
 *    (`JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION`).
 * 3. Imports every module not yet completed (`importAllSources`) -- sales is
 *    blocked on inventory's own `salesCostSourcePath` by `runImports`/
 *    `processSales` already (`JACKYUN_SALES_BLOCKED_BY_INVENTORY` is reported
 *    explicitly below when inventory itself is not complete).
 * 4. Once every requested source has a completed manifest entry, runs the
 *    one shared recheck (`verifyIfComplete`) and reports each requested
 *    source's own final status/rowCount/batchId.
 * 5. `completedSources` (sources an *earlier* attempt today already drove to
 *    completed+verified) are never claimed in `task.sources` again (the
 *    header contract guarantees the two sets are disjoint) and so this
 *    attempt never reports them a second time -- but they still count
 *    towards "every source this logical run has ever named" when deciding
 *    whether the one shared recheck (`verifyIfComplete`'s own
 *    `requiredSources`) may run yet, mirroring every other chain's own
 *    `completedSources` contract.
 */
export async function runJackyunDailyAutoimportTask(task: JackyunDailyAutoimportTask, options: RunnerDependencies) {
  try {
    return await runJackyunDailyAutoimportTaskUnguarded(task, options);
  } catch (error) {
    // 方案.md §3 item 4/jd_products' own precedent: the global jackyun run
    // lock is acquired by `withJackyunRunLock` itself at the very top of
    // `runJackyunDailyAutoimportTaskUnguarded`, before this attempt could
    // have reported or changed anything -- its own three fixed-prefix
    // "already locked / lock corrupt or unrecoverable" messages
    // (`lib/jd/chromium-run-lock.ts`'s `lockBusyMessagePrefixes`, shared
    // verbatim with the JD chains' own Chromium lock) are always an abandon,
    // never an ordinary per-source failure.
    if (isJackyunRunLockBusyError(error)) {
      await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
      return { outcome: "abandoned" as const, reason: "lock_busy" as const };
    }
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

/** `runApiExports` has no per-module try/catch of its own: any module's
 * export failure (task never appeared, timeout, submit result unknown)
 * throws straight out of its single `for (const moduleKey of
 * jackyunExportOrder)` loop, aborting every module after it for this attempt
 * (confirmed by reading `tools/jackyun-api-export.ts` -- there is no
 * continue-past-a-failed-module path). 方案.md §3 item 3.2 explicitly allows
 * this: "允许一次 attempt 中途停止导出，剩余表本次记失败，下次续" -- this
 * function is the one place that boundary is drawn. `AttemptNotCurrent`
 * (from the injected `beforeModule` heartbeat) propagates unchanged, since it
 * must stop the whole attempt with no further work and no report at all. Any
 * other error is swallowed here and classified by the caller instead, which
 * re-derives every source's own status from on-disk state
 * (`plan.exports`/`run-manifest.json`) rather than from which exception this
 * call happened to throw -- so a module that exported successfully earlier
 * in the same failed call (its `afterModule` already ran and persisted the
 * plan) is still correctly seen as done. */
async function exportAllSourcesBestEffort(root: string, plan: DailyPlan, policy: Policy, deps: RunnerDependencies, heartbeat: Heartbeat) {
  try {
    await exportAllSources(root, plan, policy, deps, heartbeat);
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    return error;
  }
  return null;
}

/** `runImports`/`runJackyunDownload` behave the same way as `runApiExports`
 * for this purpose: a module's dry-run/import failure throws straight out of
 * `runImports`'s own `for (const moduleKey of jackyunModuleOrder)` loop,
 * stopping every module after it for this call (including the real-import
 * pass if the dry-run pass itself failed partway). Mirrors
 * `exportAllSourcesBestEffort`'s own best-effort/on-disk-state split. */
async function importAllSourcesBestEffort(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "now" | "runDownload">) {
  try {
    await importAllSources(root, plan, policy, deps);
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    return error;
  }
  return null;
}

async function runJackyunDailyAutoimportTaskUnguarded(task: JackyunDailyAutoimportTask, options: RunnerDependencies) {
  const root = path.resolve(options.root);
  const runId = jackyunDailyRunId(task.planDate);
  const now = options.now ?? new Date();
  const attemptDirectory = attemptLogDirectory(root, task);
  await mkdir(attemptDirectory, { recursive: true });

  return withJackyunRunLock({ runId, purpose: "autoimport_jackyun_daily" }, async (lock) => {
    const heartbeat = async () => { await options.heartbeat(); await lock.assertOwned(); };
    await withTableHeartbeat(heartbeat, async () => undefined);

    const policy = await readPolicy(root);
    const plan = await ensurePlan(root, task.planDate, runId, now);

    // 方案.md §3 item 1/2: "runDate 不跨日移动" is enforced by `ensurePlan`
    // itself returning the frozen first-seen plan unchanged; nothing here
    // recomputes asOfDate/salesStartDate from `now` on a retry.
    const profileReady = await (options.profileReady?.() ?? getJackyunProfileStatus(policy.browser.controller.profileDirectory, root).then((value) => value === "ready"));
    const profileError = profileReady ? null : new Error("waiting_login：吉客云专用浏览器未完成首次登录配置。");
    const exportError = profileError ? null : await exportAllSourcesBestEffort(root, plan, policy, options, heartbeat);
    const importError = profileError || exportError ? null : await importAllSourcesBestEffort(root, plan, policy, options);
    const stepFailure = profileError ?? exportError ?? importError;
    const stepFailureNeedsHuman = stepFailure !== null && jackyunDailyNeedsHuman(stepFailure);
    const stepFailureErrorClass = stepFailure !== null ? errorClassFor(stepFailure, stepFailureNeedsHuman) : undefined;

    // 方案.md §3 item 7: a session-level needs_human cause observed anywhere
    // this attempt (export, import, or the leading profile check) stops this
    // attempt from claiming success on any source and is reported as the
    // attempt's own outcome -- the dedicated browser/credential problem is
    // not specific to one table.
    if (stepFailureNeedsHuman) {
      await heartbeat();
      await reportEverySource(task, root, plan, options, { verified: false, inventoryComplete: false, forcedErrorClass: stepFailureErrorClass });
      await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: stepFailureErrorClass });
      return { outcome: "needs_human" as const, errorClass: stepFailureErrorClass };
    }

    const requiredSources = new Set<JackyunDailySource>([...task.sources, ...task.completedSources]);
    let verifyFailure: string | undefined;
    let verified = false;
    if (!stepFailure) {
      try {
        const verifyResult = await verifyIfComplete(root, plan, policy, options, requiredSources);
        verified = verifyResult !== null;
      } catch (error) {
        if (error instanceof AttemptNotCurrent) throw error;
        verifyFailure = errorClassFor(error, jackyunDailyNeedsHuman(error));
      }
    }

    const inventoryEntry = await readModuleManifestEntry(root, plan.runId, "inventory");
    const inventoryComplete = inventoryEntry?.status === "completed";
    const { anySucceeded, anyFailed } = await reportEverySource(task, root, plan, options, {
      verified, inventoryComplete, forcedErrorClass: undefined, verifyFailure, fallbackErrorClass: stepFailureErrorClass,
    });

    const outcome: FinalOutcome = !anyFailed ? "finished" : anySucceeded ? "finished" : "failed";
    const finalErrorClass = anyFailed ? (verifyFailure ?? stepFailureErrorClass ?? "JACKYUN_DAILY_AUTOIMPORT_FAILED") : undefined;
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
      ...(finalErrorClass ? { errorClass: finalErrorClass } : {}) });
    return { outcome, ...(finalErrorClass ? { errorClass: finalErrorClass } : {}), importedSources: anySucceeded, failedSources: anyFailed };
  });
}

/** Reports every source in `task.sources` from on-disk state, independent of
 * which step (export/import/verify) actually failed or how far it got --
 * 方案.md §3 item 3.5/item 7. `forcedErrorClass` (session-level needs_human)
 * reports every requested source failed under the same errorClass without
 * consulting manifest state at all, mirroring `tmall-daily-runner.ts`'s own
 * "product_master skipped once a sibling source already needs_human"
 * treatment -- a session problem taints every table, not just the one that
 * happened to surface it first. */
async function reportEverySource(
  task: JackyunDailyAutoimportTask, root: string, plan: DailyPlan, options: RunnerDependencies,
  context: { verified: boolean; inventoryComplete: boolean; forcedErrorClass?: string; verifyFailure?: string; fallbackErrorClass?: string },
) {
  let anySucceeded = false;
  let anyFailed = false;
  for (const source of task.sources) {
    const moduleKey = sourceToModule[source];
    if (context.forcedErrorClass) {
      anyFailed = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: "needs_human", errorClass: context.forcedErrorClass, rowCount: 0,
      });
      continue;
    }
    const entry = await readModuleManifestEntry(root, plan.runId, moduleKey);
    if (source === "sales" && !context.inventoryComplete) {
      anyFailed = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: "blocked_by_inventory", errorClass: "JACKYUN_SALES_BLOCKED_BY_INVENTORY", rowCount: 0,
      });
      continue;
    }
    if (entry?.status !== "completed") {
      anyFailed = true;
      // `entry.error` (when present) is `run-manifest.json`'s own raw
      // `error.message` text (tools/jackyun-download-runner.ts's catch
      // block) -- free Chinese text, never reported verbatim as errorClass.
      // `recognizedFailurePrefix` reduces it to the same stable-code
      // vocabulary this runner uses everywhere else; a message with no
      // recognized prefix falls back to the attempt's own `stepFailure`
      // classification (the export/import call this module's own failure
      // happened inside), or the generic code if neither applies.
      const errorClass = (typeof entry?.error === "string" ? recognizedFailurePrefix(entry.error) : null)
        ?? context.fallbackErrorClass ?? "JACKYUN_DAILY_AUTOIMPORT_FAILED";
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: entry ? "import_failed" : "export_or_import_incomplete", errorClass, rowCount: 0,
      });
      continue;
    }
    if (!context.verified) {
      anyFailed = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: "verify", errorClass: context.verifyFailure ?? "JACKYUN_DAILY_AUTOIMPORT_VERIFY_INCOMPLETE",
        rowCount: await readModuleRowCount(root, plan.runId, moduleKey) ?? 0,
        ...(entry.batchId ? { batchId: entry.batchId } : {}),
      });
      continue;
    }
    anySucceeded = true;
    await options.report({
      kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "imported",
      stage: "completed", rawFileSha256: entry.sourceSha256, rowCount: await readModuleRowCount(root, plan.runId, moduleKey) ?? 0,
      ...(entry.batchId ? { batchId: entry.batchId } : {}),
    });
  }
  return { anySucceeded, anyFailed };
}
