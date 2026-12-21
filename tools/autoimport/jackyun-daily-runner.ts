import { mkdir, rename, stat, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";

import { jackyunApiTransport } from "../../lib/jackyun/api-plan";
import { readJsonDurableOr as readJsonFileOr, writeJsonDurable as writeJsonAtomic, readJsonFile } from "../../lib/jackyun/json-file";
import { withJackyunRunLock } from "../../lib/jackyun/run-lock";
import { lockBusyMessagePrefixes } from "../../lib/jd/chromium-run-lock";
import { controlDigest } from "../../lib/jackyun/recovery-control";
import { jackyunDateContext, jackyunExportFirstPolicyVersion, newJackyunDateContext } from "../../lib/jackyun/run-contract";
import { jackyunModuleOrder, type JackyunModule } from "../../lib/jackyun/post-download";
import { rollingJackyunSalesStartDate } from "../../lib/jackyun/sales-period";
import { recoveryProtocol, type RecoveryRequest } from "../../lib/jackyun/recovery-control";
import { collectionPublicationBaseline, importRecoveryQuery, importRecoveryScope } from "../../lib/jackyun/publication-baseline";
import { classifyJackyunPreflightFailure } from "../../lib/jackyun/preflight-failure";
import { isRetryableJackyunCredentialPreparationFailure } from "../../lib/jackyun/windows-dpapi";
import { failureCode } from "./failure-reason";
import { runJackyunShopGoodsExportAndImport, type JackyunShopGoodsExportResult } from "../jackyun-shop-goods-export";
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

/** 反审阻断1（方案乙）: the on-disk shape `coordinateWorkbookImport`
 * (lib/jackyun/import-coordination.ts) itself writes to
 * `import-checkpoints/<module>.json` -- that module has no exported type for
 * it (only this file's own private `ImportCheckpoint`), so this runner reads
 * it with the same loose, locally-defined shape `lib/jackyun/operator-
 * close.ts` already uses for the identical purpose, rather than exporting a
 * new type from a file this batch does not otherwise touch. */
type JackyunImportIdentity = { moduleKey: JackyunModule; runId: string; runDate: string; asOfDate: string; salesStartDate?: string;
  fileName: string; fileSizeBytes: number; rawFileHash: string; fingerprint: string };
type JackyunImportCheckpoint = { version: "jackyun-import-checkpoint-v1"; identity: JackyunImportIdentity; identityDigest: string;
  stage: "uploading" | "complete_intent" | "committed"; uploadId: string | null; batchId: string | null };

/** 反审阻断1 修复: a non-n8n `RecoveryRequest` of `kind: "new"` -- the only
 * variant that needs no execution-id fields at all. The only consumer of
 * `deps.recoveryRequest` is `runImports`, which only checks its truthiness to
 * read the publication baseline and pass `expectedStateToken` through to
 * `runJackyunDownload`; it never reads the execution-id fields on the
 * `retry` variant. `recoveryUploadFingerprint`'s
 * own runId regex (`^[A-Za-z0-9._-]{1,96}$`) and `/api/imports/recovery`'s
 * own Django route (keyed by module/dataset/snapshotDate/fingerprint, never
 * by runId at all -- confirmed by reading app/api/imports/recovery/route.ts)
 * are both runId-format-agnostic, so `autoimport-jackyun-<planDate>` is safe
 * to use as the publication-baseline runId. */
const jackyunDailyRecoveryRequest: RecoveryRequest = { version: recoveryProtocol, kind: "new" };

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
export const jackyunDailySources = ["products", "inventory", "inventory_age", "sales", "combos", "shop_goods"] as const;
export type JackyunDailySource = (typeof jackyunDailySources)[number];
type FiveTableSource = Exclude<JackyunDailySource, "shop_goods">;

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
 * `withJackyunApiSession`); an ambiguous/multiple login page is
 * `API_LOGIN_PAGE_NOT_UNIQUE` (`tools/jackyun-api-export.ts`'s
 * `waitForUniqueJackyunLoginPage`); and a direct-HTTP session that needs a
 * human risk-control confirmation or has gone stale mid-call is
 * `JACKYUN_HTTP_VERIFICATION_REQUIRED`/`JACKYUN_SESSION_RELOGIN_REQUIRED`
 * (反审阻断3 -- `lib/jackyun/direct-http.ts:166,198`; without this, the
 * runner would retry the same dead/challenged session every hour instead of
 * escalating). Everything else this runner can see (task not found, submit
 * result unknown, download timeout, import 502/503/504, server clock drift,
 * row/evidence mismatch, sales blocked by inventory,
 * `JACKYUN_IMPORT_PROCESSING_WAIT`) is an ordinary retryable failure per
 * 方案.md §3 item 7's table, including `API_SERVER_CLOCK_*` and
 * `JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION`-shaped messages despite their own
 * "MANUAL_ACTION"-looking text -- those are retried hourly, not escalated.
 *
 * 反审顺手改4: before any of the prefix checks above, a message the legacy
 * zero-effect-preflight classifier (`classifyJackyunPreflightFailure`,
 * reused verbatim, never re-typed as a local regex) calls `"automatic"` --
 * an ambiguous login page with zero foreign tabs, or the initial page simply
 * not settling within its own timeout -- or one
 * `isRetryableJackyunCredentialPreparationFailure` (also reused verbatim)
 * calls a transient DPAPI lookup inconsistency is demoted to an ordinary
 * failure: both are conditions the legacy pipeline itself already treats as
 * safe to retry automatically (no human action required), so escalating
 * them here would just repeat a login every hour that would have recovered
 * on its own. `classifyJackyunPreflightFailure`'s other two policy labels
 * (`"credential_ready"`/`"manual"`) are a *different* concept (eligibility
 * for the n8n zero-effect preflight-closure route, not a general failure
 * classifier -- its own docstring says so explicitly, and its `"manual"`
 * branch includes `API_SERVER_CLOCK_*`, which 方案.md §3 item 7's own table
 * requires as an *ordinary* failure here) and must never be consulted for
 * this runner's own needs_human decision. */
// 反审阻断1（方案乙）C: the import-stage `*_MANUAL_ACTION` codes
// `reconcileStuckModuleImport`/`importAllSources` cannot resolve themselves
// (an ambiguous Django recovery result, a rules/scope version that changed
// with a module already committed, or a historically-successful file since
// superseded by a later batch) are a fixed fallback bucket -- always
// needs_human, never retried hourly against the same unresolved ambiguity.
const jackyunDailyImportManualActionPrefixes = [
  "JACKYUN_IMPORT_RESULT_MANUAL_ACTION", "JACKYUN_RULES_CHANGED_MANUAL_ACTION",
  "JACKYUN_RESULT_SUPERSEDED_MANUAL_ACTION", "JACKYUN_SCOPE_VERSION_MANUAL_ACTION",
];

export function jackyunDailyNeedsHuman(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error);
  if (classifyJackyunPreflightFailure(message) === "automatic") return false;
  if (isRetryableJackyunCredentialPreparationFailure(error)) return false;
  // `ensureNewPlanReady`'s own profile-ready check (legacy text, no
  // `waiting_login：` prefix -- the deleted legacy `runJackyunExportFirstAction` (see 9e743f2c),
  // reused verbatim) is the exact same "专用浏览器未完成首次登录配置" needs_
  // human condition 方案.md §3 item 7 lists; its sibling data-health probe
  // failure is an operations-system infra problem, not a jackyun login
  // state, and stays ordinary.
  if (message === "吉客云专用浏览器未完成首次登录配置。") return true;
  if (jackyunDailyImportManualActionPrefixes.some((prefix) => message.startsWith(prefix))) return true;
  return message.startsWith("waiting_login：") || message.startsWith("API_LOGIN_PAGE_NOT_UNIQUE")
    || message.startsWith("JACKYUN_HTTP_VERIFICATION_REQUIRED") || message.startsWith("JACKYUN_SESSION_RELOGIN_REQUIRED");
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
type JackyunDailyStep = "PREPARE" | "EXPORT" | "IMPORT" | "VERIFY" | "SHOP_GOODS" | "TASK";

function errorClassFor(error: unknown, needsHuman: boolean, step: JackyunDailyStep): string {
  const message = error instanceof Error ? error.message : String(error);
  if (needsHuman) {
    // 反审阻断1（方案乙）C: the import-stage manual-action bucket keeps its
    // own fixed code, distinct from the login/session bucket's
    // `MANUAL_ACTION_LOGIN_REQUIRED` -- the 钉钉提醒 处理办法 differs (核对
    // Django 导入结果/规则版本, not 打开专用浏览器登录).
    if (jackyunDailyImportManualActionPrefixes.some((prefix) => message.startsWith(prefix))) return "MANUAL_ACTION_IMPORT_RESULT_UNKNOWN";
    return "MANUAL_ACTION_LOGIN_REQUIRED";
  }
  return recognizedFailurePrefix(message) ?? failureCode("JACKYUN_DAILY", step, message);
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
  runShopGoods?: typeof runJackyunShopGoodsExportAndImport;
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

/** The error class keeps only a code; the attempt's own log directory keeps
 * the first line of the message (status, platform codes, field names) so a
 * failure can be read without re-running. URLs are dropped: they can carry
 * session tokens. A write failure never changes the attempt's outcome. */
async function writeAttemptFailureNote(directory: string, source: string, errorClass: string, error: unknown) {
  const message = (error instanceof Error ? error.message : String(error)).split(/\r?\n/)[0]
    .replace(/https?:\/\/\S+/gi, "<url>").slice(0, 500);
  await writeFile(path.join(directory, `${source}-failure.json`),
    `${JSON.stringify({ source, errorClass, message, recordedAt: new Date().toISOString() }, null, 2)}\n`, { mode: 0o600 })
    .catch(() => {});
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

/** 反审顺手改6 修复: the legacy n8n pipeline checks `policy.version !==
 * jackyunExportFirstPolicyVersion` unconditionally, every action
 * (the deleted legacy `runJackyunExportFirstAction`, see 9e743f2c) -- reused here the same way,
 * every attempt, not only when a fresh plan is created: a policy file that
 * has drifted to an incompatible version must never silently let any step
 * (export, import, verify) proceed on stale assumptions. */
export async function readPolicy(root: string): Promise<Policy> {
  const policy = policyFrom(await readJsonFile<Policy>(path.join(root, "config", "jackyun-export-first-policy.json")));
  if (policy.version !== jackyunExportFirstPolicyVersion) throw new Error("导出策略版本不一致。");
  return policy;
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
/** 反审顺手改6 修复: mirrors the legacy n8n pipeline's own `ensureNewPlanReady`
 * (the deleted legacy `runJackyunExportFirstAction`, see 9e743f2c) at the one moment it
 * actually matters here -- right before this planDate's shared plan is
 * created for the very first time (never on a later attempt reading the
 * plan back, same as the legacy gate's own `newPlanReady` memoization never
 * re-running the check for an action after the first). Both of the legacy
 * gate's own checks, in the same order: the dedicated browser must already
 * be configured with a persisted login, and the operations system's
 * read-only data-health probe must respond 200 -- same error text, same
 * dependency seams (`options.profileReady`/`options.request`). */
async function ensureNewPlanReady(root: string, policy: Policy, options: Pick<RunnerDependencies, "profileReady" | "request">) {
  const ready = await (options.profileReady?.() ?? getJackyunProfileStatus(policy.browser.controller.profileDirectory, root).then((value) => value === "ready"));
  if (!ready) throw new Error("吉客云专用浏览器未完成首次登录配置。");
  const response = await (options.request ?? fetch)(`${normalizeJackyunLocalBaseUrl("http://localhost:3000")}/api/sales/data-health`, { signal: AbortSignal.timeout(30000) });
  if (!response.ok) throw new Error("运营系统身份或只读数据健康检查未通过。");
}

export async function ensurePlan(root: string, planDate: string, runId: string, now: Date, policy: Policy, options: Pick<RunnerDependencies, "profileReady" | "request">): Promise<DailyPlan> {
  const planPath = runPlanPath(root, runId);
  const existing = await readJsonFileOr<DailyPlan | null>(planPath, null);
  if (existing) {
    if (existing.runId !== runId || existing.runDate !== planDate) throw new Error("JACKYUN_DAILY_AUTOIMPORT_PLAN_IDENTITY_CHANGED");
    return existing;
  }
  await ensureNewPlanReady(root, policy, options);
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
export async function exportAllSources(root: string, plan: DailyPlan, policy: Policy, deps: RunnerDependencies, heartbeat: Heartbeat) {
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
/** 反审阻断1 修复: a module whose *previous* attempt already uploaded and
 * failed (`run-manifest.json` status `"failed"`, same file/same contract)
 * must retry the exact same already-exported file through
 * `runJackyunDownload`'s own "verified bound complete retry" path -- without
 * this, a second attempt with the unchanged file hits "已在本轮登记，但文件
 * 或输入参数契约不同；不能覆盖或按重复成功跳过。请使用新的 run id。" and the
 * whole day is stuck (reproduced with the real products fixture against an
 * unreachable address). `recoverIncompleteModules: true` plus a `kind: "new"`
 * `recoveryRequest` (see its own docstring above) makes `runImports` compute
 * a publication baseline (`collectionPublicationBaseline`, `allowCapture:
 * true` -- a no-op re-read once the baseline file already exists, since
 * `collectionPublicationBaseline` never consults `allowCapture` once a prior
 * baseline is found) and thread its `expectedStateToken` through to every
 * module's `runJackyunDownload` call, which is what unlocks the retry branch
 * for the real (non-dry-run) pass; the dry-run pass does not need the token
 * at all (`options.dryRun || options.expectedStateToken` at
 * tools/jackyun-download-runner.ts:814). `assertOwned` is required whenever
 * `recoveryRequest` is set (`collectionPublicationBaseline`'s own contract). */
function publicationBaselinePath(root: string, runId: string) {
  // 反审阻断1（方案乙）D: fixed location `collectionPublicationBaseline`
  // itself hardcodes -- documented in 方案.md §3.8.
  return path.join(root, "outputs/jackyun-export-first/publication-baselines", `${runId}.json`);
}

/** 反审阻断1（方案乙）B: archives the current baseline file (if any) to a
 * timestamped sibling path and lets the next `collectionPublicationBaseline(
 * allowCapture: true)` call recreate it from scratch. Safe regardless of how
 * many modules already committed this run: each module's own Django-side
 * `state_token` (`ErpReferenceImportScopeHead`/`InventoryImportScopeHead`/
 * `SalesImportScopeHead`, confirmed one row per module, never a single
 * shared row) is untouched by a *sibling* module's own commit, and an
 * already-`"completed"` module's own re-verification
 * (`verifyRecordedWorkbookPublication`, called from `runJackyunDownload`'s
 * own `existing.status === "completed"` branch) never reads
 * `expectedStateToken` at all -- it replays the *stored* checkpoint
 * identity's own `fingerprint` from that module's original successful
 * commit, confirmed by reading every field `coordinateWorkbookImport`
 * receives there. Archiving (never deleting) so the original dated baseline
 * remains auditable. */
async function archiveStaleBaseline(root: string, runId: string) {
  const file = publicationBaselinePath(root, runId);
  const info = await stat(file).catch((error: NodeJS.ErrnoException) => { if (error.code === "ENOENT") return null; throw error; });
  if (!info) return;
  const archived = `${file}.rules-changed-${Date.now()}-${randomUUID()}.json`;
  await rename(file, archived);
}

/** 反审阻断1（方案乙）A: when a not-yet-completed module's own retry can be
 * proven to have never reached a durable Django state -- `coordinateWorkbookImport`
 * never wrote its own `import-checkpoints/<module>.json` at all, or it did
 * but never obtained a real `uploadId` back from the chunk-upload `init` POST
 * (confirmed: `beforeComplete(uploadId)`, the only writer of a non-null
 * `uploadId`, is only ever invoked by `performWorkbookUpload` *after* `init`
 * already returned a real session id -- tools/jackyun-download-runner.ts's
 * own `await beforeComplete(uploadId)` call site) -- *and* Django's own
 * `/api/imports/recovery?recovery=result` independently confirms no session
 * or audit exists for this exact file identity (`reason:
 * "no_durable_publication_proof"`), this module's prior failure is archived
 * and the module is retried as if it had never been attempted this run.
 *
 * 核实1 (`backend/common/import_recovery.py` reconcile 全部分支，约 :117-147):
 * `no_durable_publication_proof` is reached only when both `audits` (completed
 * import-attempt rows) *and* `sessions` (raw-upload-session rows) are empty
 * for this exact query identity. A session that *did* exist but expired
 * (`UPLOAD_TTL` = 24h of *no* chunk/complete activity,
 * `backend/erp_reference/uploads.py` `cleanup_expired`) is deleted outright
 * -- so `no_durable_publication_proof` cannot by itself distinguish "never
 * submitted" from "submitted, session later expired and was swept, no
 * conflicting activity in between". The *local* checkpoint's own `uploadId`
 * closes this gap: `uploadId` is only ever written locally at the exact
 * moment Django's own chunk-init POST already returned a real session id, so
 * a locally-null `uploadId` means this attempt's own client process never
 * received that id -- and since the retry schedule here is hourly within
 * the same calendar day (far short of the 24h TTL), Django's session for
 * that exact init call (if it was ever created) is still live and would
 * show up as `uncommitted_upload`, never swept into
 * `no_durable_publication_proof`, during this runner's own retry window.
 * `uploadId` present locally (a real session id *was* once obtained) is
 * therefore never treated as safe to archive-and-retry here, matching the
 * brief's own requirement to stay conservative on that case.
 *
 * `inventory`'s own domain additionally supports an explicit server-proven
 * rejection (`recorded_rejection`, `backend/inventory/recovery.py`'s own
 * `rejected_upload_proof`) -- `reconcile`'s own docstring on
 * `recorded_rejection` guarantees nothing can ever commit through a rejected
 * (`status: "completed"`, no batch) session afterwards, so `status:
 * "rejected_upload"` is equally safe to archive-and-retry for inventory.
 * `erp_reference`/`sales` domains never pass `rejected_upload_proof` to
 * `reconcile` at all (confirmed by reading `backend/erp_reference/recovery.py`
 * and `backend/sales/recovery.py`), so for products/combos/sales a rejected
 * session is indistinguishable from any other ambiguous terminal state
 * (`reason: "session_without_publication_proof"`) and is never treated as
 * safe here -- only inventory's own explicit `status: "rejected_upload"` is. */
export async function reconcileStuckModuleImport(root: string, plan: DailyPlan, module: JackyunModule, request: typeof fetch): Promise<void> {
  const manifestPath = path.join(exportFirstPaths(root).outputRoot, plan.runId, "run-manifest.json");
  const manifest = await readJsonFileOr<{ modules?: Partial<Record<JackyunModule, { status?: string; sourcePath?: string; sourceSha256?: string }>> } | null>(manifestPath, null);
  const manifestEntry = manifest?.modules?.[module];
  if (manifestEntry?.status !== "failed") return;
  const checkpointPath = path.join(exportFirstPaths(root).outputRoot, plan.runId, "import-checkpoints", `${module}.json`);
  const checkpoint = await readJsonFileOr<JackyunImportCheckpoint | null>(checkpointPath, null);
  if (checkpoint) {
    // The stored checkpoint's own identity is corrupt or inconsistent -- this
    // is a local data-integrity problem this reconciliation step discovered
    // on its own, not an ambiguity `coordinateWorkbookImport` would surface
    // on its own re-read (it would instead throw its own unrelated "原上传或
    // 文件身份变化" message) -- escalated explicitly here with the bucket-C
    // prefix instead of leaving it to surface as an unclassified message.
    if (checkpoint.version !== "jackyun-import-checkpoint-v1" || !checkpoint.identity
      || controlDigest(checkpoint.identity) !== checkpoint.identityDigest || checkpoint.identity.moduleKey !== module
      || checkpoint.identity.runId !== plan.runId) {
      throw new Error(`JACKYUN_IMPORT_RESULT_MANUAL_ACTION：${module} 原导入检查点身份异常，需要人工核查。`);
    }
    // A real `uploadId` was once obtained from Django for this identity --
    // see this function's own docstring for why that rules out archiving.
    // Falls through to the normal retry path, which already routes through
    // `coordinateWorkbookImport`'s own (already bucket-C-classified)
    // recovery-result query.
    if (checkpoint.uploadId) return;
  }
  // No checkpoint at all (coordinateWorkbookImport, and thus any real Django
  // interaction for this module's upload, was never reached this attempt --
  // the failure happened earlier, e.g. workbook validation) is trivially
  // safe without even asking Django; still probes the real identity below
  // only when a checkpoint exists, since without one there is no rawFileHash/
  // fileName/fileSizeBytes/fingerprint to query with in the first place.
  if (!checkpoint) { await archiveStuckModule(root, plan, module, manifest, manifestEntry, checkpointPath); return; }
  const identity = checkpoint.identity;
  const query = importRecoveryQuery(module, plan, "result");
  query.set("fileName", identity.fileName); query.set("fileSizeBytes", String(identity.fileSizeBytes));
  query.set("rawFileHash", identity.rawFileHash); query.set("fingerprint", identity.fingerprint.startsWith("jky-recovery-v1:")
    ? (module === "inventory" || module === "inventory_age" ? `inventory:${module === "inventory" ? "stock" : "age"}:${plan.runDate}:${identity.fingerprint}`
      : module === "products" || module === "combos" ? `erp:${module}:${identity.fingerprint}` : identity.fingerprint)
    : identity.fingerprint);
  const response = await request(`${plan.baseUrl}/api/imports/recovery?${query}`, { cache: "no-store", signal: AbortSignal.timeout(30000) });
  const result = await response.json().catch(() => null) as { ok?: boolean; version?: string; status?: string; reason?: string; scope?: unknown } | null;
  if (!response.ok || !result || result.ok !== true || result.version !== "import-recovery-query-v1"
    || !isDeepStrictEqual(result.scope, importRecoveryScope(module, plan))) {
    throw new Error(`JACKYUN_IMPORT_RESULT_MANUAL_ACTION：${module} 原导入结果查询未通过精确文件和范围核验，需要人工核查。`);
  }
  const safeToArchive = result.status === "unknown" && result.reason === "no_durable_publication_proof"
    || module === "inventory" && result.status === "rejected_upload";
  if (!safeToArchive) return;
  await archiveStuckModule(root, plan, module, manifest, manifestEntry, checkpointPath);
}

async function archiveStuckModule(
  root: string, plan: DailyPlan, module: JackyunModule,
  manifest: { modules?: Partial<Record<JackyunModule, unknown>> } | null, manifestEntry: unknown, checkpointPath: string,
) {
  const archiveDirectory = path.join(exportFirstPaths(root).outputRoot, plan.runId, `${module}-archived`, `${Date.now()}-${randomUUID()}`);
  await mkdir(archiveDirectory, { recursive: true });
  const auditPath = path.join(exportFirstPaths(root).outputRoot, plan.runId, "audit", `${module}.json`);
  await writeJsonAtomic(path.join(archiveDirectory, "run-manifest-module.json"), manifestEntry);
  for (const [name, source] of [["checkpoint.json", checkpointPath], ["audit.json", auditPath]] as const) {
    const exists = await stat(source).then(() => true, () => false);
    if (exists) await rename(source, path.join(archiveDirectory, name));
  }
  if (manifest) {
    const manifestPath = path.join(exportFirstPaths(root).outputRoot, plan.runId, "run-manifest.json");
    delete manifest.modules![module];
    await writeJsonAtomic(manifestPath, manifest);
  }
}

/** 反审阻断1 修复: a module whose *previous* attempt already uploaded and
 * failed (`run-manifest.json` status `"failed"`, same file/same contract)
 * must retry the exact same already-exported file through
 * `runJackyunDownload`'s own "verified bound complete retry" path -- without
 * this, a second attempt with the unchanged file hits "已在本轮登记，但文件
 * 或输入参数契约不同；不能覆盖或按重复成功跳过。请使用新的 run id。" and the
 * whole day is stuck (reproduced with the real products fixture against an
 * unreachable address). `recoverIncompleteModules: true` plus a `kind: "new"`
 * `recoveryRequest` (see its own docstring above) makes `runImports` compute
 * a publication baseline (`collectionPublicationBaseline`, `allowCapture:
 * true` -- a no-op re-read once the baseline file already exists, since
 * `collectionPublicationBaseline` never consults `allowCapture` once a prior
 * baseline is found) and thread its `expectedStateToken` through to every
 * module's `runJackyunDownload` call, which is what unlocks the retry branch
 * for the real (non-dry-run) pass; the dry-run pass does not need the token
 * at all (`options.dryRun || options.expectedStateToken` at
 * tools/jackyun-download-runner.ts:814). `assertOwned` is required whenever
 * `recoveryRequest` is set (`collectionPublicationBaseline`'s own contract).
 *
 * 反审阻断1（方案乙）: before the real import pass, reconciles every
 * not-yet-completed, previously-failed module against Django's own recovery
 * query (`reconcileStuckModuleImport`) and archives+clears the ones proven
 * to have never reached a durable Django state, so the retry below treats
 * them as a first attempt rather than hitting the "contract differs" guard.
 * If the publication baseline itself reports `JACKYUN_RULES_CHANGED_
 * MANUAL_ACTION` (方案乙 B), and no module has committed this run yet, the
 * stale baseline is archived and recaptured once; if any module has already
 * committed, this is escalated to needs_human instead of silently
 * recapturing (方案乙 C's own fallback bucket covers it). */
export async function importAllSources(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "now" | "runDownload"> & { assertOwned: () => Promise<void> }) {
  const request = deps.request ?? fetch;
  for (const module of jackyunModuleOrder) await reconcileStuckModuleImport(root, plan, module, request);

  // 反审阻断1 修复 (续): `runImports` itself only ever reads an *existing*
  // publication baseline (`allowCapture: false`, hardcoded at
  // tools/jackyun-export-first-pipeline.ts:178) -- it never creates one.
  // This call creates the baseline the very first time this planDate's plan
  // reaches its import phase (`allowCapture: true` is a no-op re-read once
  // the file already exists -- `collectionPublicationBaseline` never
  // consults `allowCapture` once a prior baseline is found, confirmed by
  // reading its own `if (existing) { ...; return existing; }` branch), so
  // this is safe to call unconditionally on every attempt.
  try {
    await collectionPublicationBaseline(root, plan, {
      allowCapture: true, request, baseUrl: plan.baseUrl, assertOwned: deps.assertOwned, at: (deps.now ?? new Date()).toISOString(),
    });
  } catch (error) {
    if (!(error instanceof Error) || !error.message.startsWith("JACKYUN_RULES_CHANGED_MANUAL_ACTION")) throw error;
    // 反审阻断1（方案乙）B: safe to archive+recapture only when nothing has
    // committed yet this run (an already-completed module's own future
    // re-verification never reads the recaptured token at all, but a module
    // mid-upload *right now* under the stale token would otherwise race with
    // a fresh capture -- this runner never calls `importAllSources`
    // concurrently with itself for the same plan, so "nothing committed yet"
    // is checked from the manifest, not from any lock-timing assumption.
    //
    // A committed module is provably unaffected by recapturing (see this
    // function's own earlier `archiveStaleBaseline` docstring), but a module
    // still holding a *pending* import-checkpoint (reconciliation above left
    // it untouched because it was not provably safe to archive -- e.g. it
    // already obtained a real `uploadId`) is not: that checkpoint's own
    // `identity.fingerprint` was computed from the *old* token, and
    // `coordinateWorkbookImport` rejects a fingerprint mismatch outright
    // ("原上传或文件身份变化，禁止覆盖导入记录。") on its very next call,
    // regardless of what Django itself would say -- recapturing while any
    // such checkpoint exists would turn a resolvable ambiguity into a purely
    // local, unrecoverable one. So this only ever recaptures when *no*
    // module has any import-checkpoint file at all left on disk.
    const manifestPath = path.join(exportFirstPaths(root).outputRoot, plan.runId, "run-manifest.json");
    const manifest = await readJsonFileOr<{ modules?: Partial<Record<JackyunModule, { status?: string }>> } | null>(manifestPath, null);
    const anyCommitted = jackyunModuleOrder.some((module) => manifest?.modules?.[module]?.status === "completed");
    const anyPendingCheckpoint = (await Promise.all(jackyunModuleOrder.map((module) =>
      stat(path.join(exportFirstPaths(root).outputRoot, plan.runId, "import-checkpoints", `${module}.json`)).then(() => true, () => false),
    ))).some(Boolean);
    if (anyCommitted || anyPendingCheckpoint) throw error;
    await archiveStaleBaseline(root, plan.runId);
    await collectionPublicationBaseline(root, plan, {
      allowCapture: true, request, baseUrl: plan.baseUrl, assertOwned: deps.assertOwned, at: (deps.now ?? new Date()).toISOString(),
    });
  }
  const dependencies = {
    root, now: () => deps.now ?? new Date(), request: deps.request, runDownload: deps.runDownload,
    assertOwned: deps.assertOwned, recoveryRequest: jackyunDailyRecoveryRequest, recoverIncompleteModules: true,
  };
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

const sourceToModule: Record<FiveTableSource, JackyunModule> = {
  products: "products", inventory: "inventory", inventory_age: "inventory_age", sales: "sales", combos: "combos",
};

async function verifyIfComplete(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "verify">, requiredSources: ReadonlySet<FiveTableSource>) {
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
      outcome: needsHuman ? "needs_human" : "failed", errorClass: errorClassFor(error, needsHuman, "TASK"),
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

/** Heartbeats once immediately, then once a minute while `work` runs (方案.md
 * §3 item 6: "每张表开始前一次，运行期间每分钟一次"). An `AttemptNotCurrent`
 * from the periodic ticker is captured (never silently swallowed) and
 * re-thrown once `work()` itself settles, unless `work()` already threw its
 * own error first -- mirrors `tools/autoimport/tmall-daily-runner.ts`'s own
 * `withStageHeartbeat`. */
export async function withTableHeartbeat<T>(heartbeat: Heartbeat, work: () => Promise<T>, intervalMs = 60_000): Promise<T> {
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
async function importAllSourcesBestEffort(root: string, plan: DailyPlan, policy: Policy, deps: Pick<RunnerDependencies, "request" | "now" | "runDownload"> & { assertOwned: () => Promise<void> }) {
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
    await heartbeat();

    const policy = await readPolicy(root);
    // Every attempt (not only the one that creates a fresh plan) needs a
    // ready, already-logged-in dedicated browser before export/import can
    // do anything -- checked here unconditionally so a retry on a later day
    // the plan already exists for still catches a browser that logged back
    // out. `ensurePlan` itself additionally runs `ensureNewPlanReady`'s own
    // data-health probe exactly once, the moment a brand-new plan is first
    // created (方案.md §3 item 6/反审顺手改6) -- any throw from either check
    // is folded into the same `stepFailure` handling below, never left to
    // escape `withJackyunRunLock` uncaught.
    const profileReady = await (options.profileReady?.() ?? getJackyunProfileStatus(policy.browser.controller.profileDirectory, root).then((value) => value === "ready"));
    const profileError = profileReady ? null : new Error("吉客云专用浏览器未完成首次登录配置。");
    let plan: DailyPlan | null = null;
    let planError: unknown = null;
    if (!profileError) {
      try { plan = await ensurePlan(root, task.planDate, runId, now, policy, options); }
      catch (error) {
        if (error instanceof AttemptNotCurrent) throw error;
        planError = error;
      }
    }
    // A plan-creation failure (profile not ready yet, or the one-time
    // data-health probe failing) has no plan to read manifest state from at
    // all -- `reportEverySource`/`readModuleManifestEntry` both need
    // `plan.runId`, so this falls back to the fixed, pre-plan runId derived
    // directly from `task.planDate` (identical to what `ensurePlan` itself
    // would have used) purely to let the needs_human reporting path read
    // back "nothing has completed yet" from an as-yet-nonexistent manifest.
    const reportingPlan: DailyPlan = plan ?? { version: 2, protocol: jackyunExportFirstPolicyVersion, executionId: runId, runId,
      runDate: task.planDate, asOfDate: task.planDate, salesStartDate: task.planDate, baseUrl: "", createdAt: now.toISOString(),
      phase: "exporting", exports: {}, exportTransport: jackyunApiTransport };
    // 反审阻断2 修复: heartbeats once before each phase and once a minute for
    // its whole duration (方案.md §3 item 6) -- the backend's own 15-minute
    // heartbeat-stale reclaim is far shorter than a single export pass (up to
    // ~20 minutes, `runApiExports`'s own per-module task-wait budget) or a
    // full five-table import pass (up to ~5.5 minutes), so a single leading
    // heartbeat before the whole attempt is not enough.
    const exportError = profileError || planError || !plan ? null : await withTableHeartbeat(heartbeat, () => exportAllSourcesBestEffort(root, plan!, policy, options, heartbeat));
    const importError = profileError || planError || !plan || exportError ? null
      : await withTableHeartbeat(heartbeat, () => importAllSourcesBestEffort(root, plan!, policy, { ...options, assertOwned: lock.assertOwned }));
    const stepFailure = profileError ?? planError ?? exportError ?? importError;
    const stepFailureNeedsHuman = stepFailure !== null && jackyunDailyNeedsHuman(stepFailure);
    const stepFailureErrorClass = stepFailure !== null 
      ? errorClassFor(stepFailure, stepFailureNeedsHuman, profileError || planError ? "PREPARE" : exportError ? "EXPORT" : "IMPORT") : undefined;
    if (stepFailure !== null && stepFailureErrorClass !== undefined) {
      await writeAttemptFailureNote(attemptDirectory,
        profileError || planError ? "prepare" : exportError ? "export" : "import", stepFailureErrorClass, stepFailure);
    }

    // 方案.md §3 item 7: a session-level needs_human cause observed anywhere
    // this attempt (export, import, or the leading profile check) stops this
    // attempt from claiming success on any source and is reported as the
    // attempt's own outcome -- the dedicated browser/credential problem is
    // not specific to one table.
    if (stepFailureNeedsHuman) {
      await heartbeat();
      await reportEverySource(task, root, reportingPlan, options, { verified: false, inventoryComplete: false, forcedErrorClass: stepFailureErrorClass });
      await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: stepFailureErrorClass });
      return { outcome: "needs_human" as const, errorClass: stepFailureErrorClass };
    }

    const requiredFiveTableSources = new Set<FiveTableSource>(
      [...task.sources, ...task.completedSources].filter((s): s is FiveTableSource => s !== "shop_goods"),
    );
    let verifyFailure: string | undefined;
    let verified = false;
    if (!stepFailure && requiredFiveTableSources.size > 0) {
      try {
        const verifyResult = await verifyIfComplete(root, plan!, policy, options, requiredFiveTableSources);
        verified = verifyResult !== null;
      } catch (error) {
        if (error instanceof AttemptNotCurrent) throw error;
        verifyFailure = errorClassFor(error, jackyunDailyNeedsHuman(error), "VERIFY");
      }
    }

    let shopGoodsResult: JackyunShopGoodsExportResult | null = null;
    let shopGoodsFailure: string | undefined;
    let shopGoodsNeedsHuman = false;
    if (task.sources.includes("shop_goods")) {
      try {
        await heartbeat();
        shopGoodsResult = await withTableHeartbeat(heartbeat, () =>
          (options.runShopGoods ?? runJackyunShopGoodsExportAndImport)({
            root,
            planDate: task.planDate,
            runId: reportingPlan.runId,
            downloadDirectory: policy.browser.downloadDirectory,
            baseUrl: reportingPlan.baseUrl || undefined,
            request: options.request,
          }),
        );
      } catch (error) {
        if (error instanceof AttemptNotCurrent) throw error;
        shopGoodsNeedsHuman = jackyunDailyNeedsHuman(error);
        shopGoodsFailure = errorClassFor(error, shopGoodsNeedsHuman, "SHOP_GOODS");
        await writeAttemptFailureNote(attemptDirectory, "shop_goods", shopGoodsFailure, error);
      }
    }

    const inventoryEntry = await readModuleManifestEntry(root, reportingPlan.runId, "inventory");
    const inventoryComplete = inventoryEntry?.status === "completed";
    const { anySucceeded, anyFailed } = await reportEverySource(task, root, reportingPlan, options, {
      verified, inventoryComplete, forcedErrorClass: undefined, verifyFailure, fallbackErrorClass: stepFailureErrorClass,
      shopGoodsResult, shopGoodsFailure,
    });

    const outcome: FinalOutcome = shopGoodsNeedsHuman && !anySucceeded
      ? "needs_human"
      : !anyFailed ? "finished" : anySucceeded ? "finished" : "failed";
    const finalErrorClass = anyFailed ? (verifyFailure ?? stepFailureErrorClass ?? shopGoodsFailure ?? "JACKYUN_DAILY_AUTOIMPORT_VERIFY_INCOMPLETE") : undefined;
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
  context: {
    verified: boolean; inventoryComplete: boolean; forcedErrorClass?: string; verifyFailure?: string; fallbackErrorClass?: string;
    shopGoodsResult?: JackyunShopGoodsExportResult | null; shopGoodsFailure?: string;
  },
) {
  let anySucceeded = false;
  let anyFailed = false;
  for (const source of task.sources) {
    if (source === "shop_goods") {
      if (context.forcedErrorClass) {
        anyFailed = true;
        await options.report({
          kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
          stage: "needs_human", errorClass: context.forcedErrorClass, rowCount: 0,
        });
        continue;
      }
      if (context.shopGoodsResult) {
        anySucceeded = true;
        await options.report({
          kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source,
          status: context.shopGoodsResult.status, stage: "completed",
          rawFileSha256: context.shopGoodsResult.rawFileSha256,
          rowCount: context.shopGoodsResult.rowCount,
          batchId: context.shopGoodsResult.batchId,
        });
      } else {
        anyFailed = true;
        await options.report({
          kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
          stage: "shop_goods_export_or_import",
          errorClass: context.shopGoodsFailure ?? context.fallbackErrorClass ?? "JACKYUN_SHOP_GOODS_FAILED",
          rowCount: 0,
        });
      }
      continue;
    }
    const moduleKey = sourceToModule[source];
    const entry = await readModuleManifestEntry(root, plan.runId, moduleKey);
    // 反审顺手改7 修复: a table this attempt (or an earlier one today)
    // already drove to `completed` in the manifest must never be reported
    // `failed` just because a *different* table's login/session problem
    // forced this whole attempt into needs_human -- it genuinely finished
    // importing. It still has not been through the one shared `verify` pass
    // this attempt (that never runs once any step failed), so it is not yet
    // reportable as a final `imported` either; this attempt simply makes no
    // report for it at all (no status change), and a later attempt (once a
    // human resolves the session) reports its real outcome once verify runs.
    if (context.forcedErrorClass) {
      if (entry?.status === "completed") continue;
      anyFailed = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: "needs_human", errorClass: context.forcedErrorClass, rowCount: 0,
      });
      continue;
    }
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
      // `errorClassFor` reduces it to the same stable-code vocabulary this
      // runner uses everywhere else; a module that never got that far takes
      // the attempt's own `stepFailure` classification (the export/import
      // call that stopped before reaching it).
      const errorClass = typeof entry?.error === "string" && entry.error ? errorClassFor(entry.error, false, "IMPORT")
        : context.fallbackErrorClass ?? "JACKYUN_DAILY_TASK_NOT_REACHED";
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
