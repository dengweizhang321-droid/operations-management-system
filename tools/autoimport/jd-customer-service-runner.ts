import path from "node:path";

import { customerServiceStore } from "../../lib/jd/customer-service-stores";
import { customerServicePeriod, JdCustomerServiceWorkflowError, type CustomerServicePeriod } from "../../lib/jd/customer-service-workflow";
import { withJdChromiumRunLock, isJdChromiumRunLockBusyError } from "../../lib/jd/chromium-run-lock";
import { getJdStore, validateJdStoreRegistry, type JdStore } from "../../lib/jd/store-registry";
import { readFile } from "node:fs/promises";
import { jdLoginGateReason } from "../jd-saved-login";
import {
  customerServiceFailureCode,
  exportCustomerServicePair,
  importCustomerServiceDailyPair,
} from "../jd-customer-service-n8n-pipeline";
import type { CustomerServiceBatchProof } from "../jd-customer-service-import";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only business
 * requests (no body) to the claimed worker thread. The scheduler therefore passes the
 * claimed task's identity through these headers rather than a JSON body, the same shape
 * `tools/autoimport/jd-logistics-runner.ts`/`jd-promotion-runner.ts`/`jd-market-runner.ts`
 * use for their chains. The claimed store key also rides through
 * `customerServiceStoreHeader` (the same header the old n8n `/jd/customer-service/plan`
 * route reads), since `/jd/customer-service/autoimport-run` shares the `jd` workflow
 * slot and store-scoped claim identity with the rest of `/jd/customer-service/*`. */
export const jdCustomerServiceAutoimportRoute = "/jd/customer-service/autoimport-run";
export const jdCustomerServiceAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jdCustomerServiceAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jdCustomerServiceAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jdCustomerServiceAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jdCustomerServiceAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jdCustomerServiceAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jdCustomerServiceAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
// jd_customer_service rules only ever grant/complete the single `rolling_window`
// source (方案.md §3 item 1); this header always carries exactly that one
// value, kept only for shape parity with the other chains' multi-source
// header and so a future second source would not require a header-shape
// change.
export const jdCustomerServiceAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
}

export const jdCustomerServiceAutoimportSource = "rolling_window" as const;

export type JdCustomerServiceAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: readonly ["rolling_window"];
  completedSources: readonly [];
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. jd_customer_service's sources/
 * completedSources are always exactly `["rolling_window"]`/`[]` -- the headers are
 * still read and validated (not just assumed) so a stale/widened claim can never
 * silently grant a scope this runner does not understand. */
export function parseJdCustomerServiceAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): JdCustomerServiceAutoimportTask | null {
  const logicalRunId = headerString(headers[jdCustomerServiceAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jdCustomerServiceAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jdCustomerServiceAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jdCustomerServiceAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[jdCustomerServiceAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jdCustomerServiceAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jdCustomerServiceAutoimportSourcesHeader];
  const rawCompletedSources = headers[jdCustomerServiceAutoimportCompletedSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "jd_customer_service" || !accountKey
    || !planDate || !validDate(planDate) || rawSources !== jdCustomerServiceAutoimportSource
    || !(rawCompletedSources === undefined || rawCompletedSources === "")) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: [jdCustomerServiceAutoimportSource] as const, completedSources: [] as const,
  };
}

// 方案.md §3 item 1 / backend/workflow/autoimport.py report_source's
// docstring: jd_customer_service's single rolling_window source reports exactly
// once per attempt (never per-day), so unlike jd-logistics-runner this status
// set adds "partial" -- some but not all of this attempt's missing days
// succeeded.
export type SourceReportStatus = "imported" | "duplicate" | "partial" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: "rolling_window"; status: SourceReportStatus;
  stage: string; errorClass?: string; rawFileSha256?: string; rowCount?: number; batchId?: string;
  successDateCount?: number; failedDateCount?: number; batchIds?: string[];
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
 * `attempt_not_current` (this attempt was reclaimed/retired by another runner).
 * The task stops immediately with no further `report` calls at all -- including
 * no final report -- mirroring jd-logistics-runner's/jd-promotion-runner's/
 * jd-market-runner's AttemptNotCurrent. */
export class AttemptNotCurrent extends Error {
  constructor() { super("JD_CUSTOMER_SERVICE_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

/** Thrown internally when the shared Chromium lock could not be taken and
 * nothing has imported/failed/reported yet this attempt -- caught by the
 * top-level runner and turned into a `kind=abandon` report, never a `final`. */
class LockBusyAbandon extends Error {
  constructor() { super("JD_CUSTOMER_SERVICE_AUTOIMPORT_LOCK_BUSY"); }
}

/** Session-level needs_human: the whole login/verification/store-identity
 * state the shared Chromium profile is in is suspect, so a retry within the
 * same attempt would almost certainly hit the exact same wall (方案.md §3
 * item 5: 验证码/安全验证、店铺身份不一致、`JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION`、
 * 登录闸 challenge/credential/locked/post-submit 四类). The whole attempt stops
 * immediately -- there is only one source (`rolling_window`) and no "other
 * days" that could meaningfully continue once the session itself is
 * suspect; every remaining day's export/import would just repeat the
 * failure.
 *
 * Deliberately narrow and code-driven, not suffix-driven (方案.md §3 item 5
 * "许多旧代码码尾部是 `_MANUAL_ACTION`，即使在这里是可重试的，须按下列清单
 * 分类，而非按后缀"): most of jd-customer-service-n8n-pipeline.ts's own
 * `customerServiceFailureCode` outputs end in `_MANUAL_ACTION` even for
 * ordinary, retryable failures (CUSTOMER_SERVICE_FAILED_MANUAL_ACTION is the
 * generic fallback for literally everything unclassified) -- only the four
 * codes/login-gate-reasons below are session-level needs_human:
 *   - `PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION` (tools/jd-customer-service-
 *     export.ts assertCustomerServiceShop: visible header does not match the
 *     claimed store).
 *   - `STORE_REGISTRY_MISMATCH_MANUAL_ACTION` (jd-customer-service-n8n-
 *     pipeline.ts runCustomerServicePlan: registry entry disabled or its
 *     shopName/shopId does not match the claimed identity).
 *   - `PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION` (assertCustomerServicePlanStore:
 *     kept for completeness even though this runner never builds a plan
 *     object itself -- a defensive check, not expected to fire here).
 *   - `JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION` (tools/jd-customer-service-
 *     export.ts's page-gate: JD's own 601 identity rate limit).
 *   - A login-gate failure (`jdLoginGateReason`) whose reason is
 *     `challenge_present`, `credential_rejected`, `temporarily_locked` or
 *     `post_submit_unconfirmed`. The last one means the password was already
 *     submitted: JD rules have no daily retry limit, so retrying would submit
 *     it again every hour. `surface_pending`/`session_absent`/
 *     `login_form_missing`/`login_control_unusable` submit nothing and stay
 *     ordinary, retryable timing/contract issues.
 * Everything else -- timeouts, page-not-ready, login-pending, submit-result-
 * unknown, file-content/hash/count mismatches, import/readback errors --
 * falls through to an ordinary (retryable) failure. */
export function sessionNeedsHuman(error: unknown) {
  const code = customerServiceFailureCode(error);
  if (["PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION", "STORE_REGISTRY_MISMATCH_MANUAL_ACTION",
    "PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION", "JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION"].includes(code)) return true;
  const reason = jdLoginGateReason(error);
  return reason === "challenge_present" || reason === "credential_rejected" || reason === "temporarily_locked"
    || reason === "post_submit_unconfirmed";
}

/** `isJdManualVerifyWindowOpenError` (方案.md §3 item 5's "占不到... Chromium
 * 锁" list does not mention this explicitly, but the market runner's own
 * reviewed precedent treats a still-open manual-verify window the same way
 * as any other ordinary, retryable obstruction the hourly schedule will
 * clear once the operator closes the window) -- an ordinary failure, never
 * needs_human and never a lock-busy abandon (the window is a *separate*
 * marker from the Chromium run lock itself, checked before the lock is even
 * attempted; see withJdChromiumRunLock's own assertNoJdManualVerifyWindowOpen
 * call). */
function errorCode(error: unknown) {
  const code = customerServiceFailureCode(error);
  return code.endsWith("_MANUAL_ACTION") ? code : `${code}_MANUAL_ACTION`;
}

/** First 300 chars of the raw error message, newlines collapsed -- appended
 * to every failure log line so a stuck day is diagnosable from the helper's
 * own stdout without reproducing it. Codes only elsewhere in this file: this
 * is the one place a message is logged, and only to local stdout, never
 * reported to the backend (方案.md §3 item "只记日志...never page text,
 * customer content or signed URLs" -- customerServiceFailureCode/
 * customerServiceFailureReason already strip those; this adds nothing new,
 * it only truncates and collapses whitespace in whatever they returned by
 * way of the error's own message for local diagnosis). */
function errorMessage(error: unknown) {
  return (error instanceof Error ? error.message : String(error)).replace(/\s+/g, " ").slice(0, 300);
}

/** Any exception that escapes the day-loop below -- a store/config problem
 * before any day is attempted, a programming/contract error, or an aggregate
 * `report kind=source` call itself failing over HTTP after the day loop
 * already finished -- must still produce a final report before propagating,
 * so a crash never leaves the backend's attempt stuck `running` until the
 * 15-minute heartbeat-stale reclaim. `AttemptNotCurrent` is the one
 * exception that must NOT be reported at all (this attempt has already been
 * superseded). `LockBusyAbandon` is handled separately by the caller
 * (`runJdCustomerServiceAutoimportTask`) before this function is ever
 * invoked for it. Mirrors jd-logistics-runner's/jd-promotion-runner's/
 * jd-market-runner's reportRunnerFailure. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: JdCustomerServiceAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  const outcome = sessionNeedsHuman(error) ? "needs_human" : "failed";
  const errorClass = errorCode(error);
  // 反审 (2026-12 jd-market 第二轮, 22a08a3d): log a halt error that escapes
  // before the session ever ran (store/config resolution, programming error)
  // the same way an in-session failure already is -- otherwise this class of
  // failure is invisible in the helper's own stdout.
  console.error(`[autoimport] halt error logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} outcome=${outcome} errorClass=${errorClass} message=${errorMessage(error)}`);
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome, errorClass,
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

export type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: JdStore;
  /** Injected for tests: the default implementation launches a real Chromium
   * session via exportCustomerServicePair/importCustomerServiceDailyPair. */
  session?: (input: SessionInput) => Promise<SessionResult>;
  report: Reporter; heartbeat: Heartbeat;
};

export type SessionInput = {
  root: string; store: JdStore; period: CustomerServicePeriod; downloadDirectory: string; baseUrl: string;
  request?: typeof fetch;
  /** Heartbeats before session/browser start, before each export view, and
   * periodically while waiting for the download link (up to 10 minutes) --
   * throws AttemptNotCurrent on 409, which must propagate with no report at
   * all. */
  heartbeat: Heartbeat;
  /** Heartbeats again (best-effort) after each imported day. */
  dayHeartbeat: Heartbeat;
};

export type DayOutcome = { date: string; status: "imported" | "duplicate"; batchId: string; conversationCount: number };

/** Never throws except `AttemptNotCurrent` (propagated with no report at
 * all, per the shared AttemptNotCurrent contract) -- every other failure,
 * at any point (export, split, a specific day's import/verify), is caught
 * internally and returned here so `importedDays` always reflects real
 * progress made before the failure, even though 方案.md §3's "重试粒度:
 * 两份文件一起重导" means this attempt cannot resume mid-split on its own
 * next attempt either way (a retry always re-exports and re-splits from
 * scratch; already-imported days simply come back `duplicate` thanks to
 * import's own content idempotency). */
export type SessionResult = {
  importedDays: DayOutcome[];
  /** Populated when the session stopped for a session-level needs_human
   * cause (see sessionNeedsHuman) -- every day after that point was never
   * attempted and must not be reported at all. */
  haltErrorClass?: string;
  /** The raw error that ended the session, when it ended in an ordinary
   * (non-needs_human) failure -- used only to classify the final report;
   * never logged with its message beyond errorCode/errorMessage. */
  failure?: unknown;
};

function runDirectoryFor(root: string, task: Pick<JdCustomerServiceAutoimportTask, "logicalRunId">, attemptId: string) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId) || !/^[A-Za-z0-9._:-]{1,96}$/.test(attemptId)) {
    throw new Error("JD_CUSTOMER_SERVICE_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  return path.join(root, "outputs", "autoimport", "jd-customer-service", task.logicalRunId, attemptId);
}

/**
 * Runs one claimed jd_customer_service task end to end (方案.md §3):
 *
 * 1. Computes this attempt's rolling-30-day period from `options.now`
 *    (`customerServicePeriod`, ending 上海昨天).
 * 2. Runs `options.session` (default: `defaultCustomerServiceSession`), which
 *    exports both views fresh into
 *    `outputs/autoimport/jd-customer-service/<logicalRunId>/<attemptId>/`
 *    (never touching `outputs/jd-customer-service-pipeline/**`), splits them
 *    into daily pairs and imports+verifies each day one at a time.
 * 3. All days imported+verified -> `finished`; some -> `finished`+partial;
 *    none -> `failed`. A session-level needs_human halt reports whatever
 *    days were actually imported as `partial` (or `failed` if none) and
 *    ends the attempt on `needs_human`.
 * 4. Occupying the Chromium lock with no progress yet (no day imported) is
 *    reported as `abandon reason=lock_busy`, not a failure.
 */
export async function runJdCustomerServiceAutoimportTask(task: JdCustomerServiceAutoimportTask, options: RunnerDependencies) {
  try {
    return await runJdCustomerServiceAutoimportTaskUnguarded(task, options);
  } catch (error) {
    if (error instanceof LockBusyAbandon) {
      await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
      return { outcome: "abandoned" as const, reason: "lock_busy" as const };
    }
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runJdCustomerServiceAutoimportTaskUnguarded(task: JdCustomerServiceAutoimportTask, options: RunnerDependencies) {
  console.error(`[autoimport] task claimed logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} ruleKey=${task.ruleKey} accountKey=${task.accountKey}`);
  const baseUrl = options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000";
  // Validates the claimed accountKey is one of the four registered customer-
  // service identities (customerServiceStore throws otherwise) before ever
  // reading the browser-launch registry for it.
  const customerServiceIdentity = customerServiceStore(task.accountKey);
  const store = options.store ?? await getJdStore(task.accountKey);
  if (store.storeKey !== task.accountKey || store.shopName !== customerServiceIdentity.shopName
    || store.shopId !== customerServiceIdentity.shopId) throw new Error("京东客服自动导入任务店铺与受控账号不一致");
  const now = options.now ?? new Date();
  const period = customerServicePeriod(now);
  const runDirectory = runDirectoryFor(options.root, task, task.attemptId);

  // Up to 10 minutes can pass waiting for the download link during export;
  // refresh the heartbeat before lock acquisition, Chromium launch and login.
  await options.heartbeat();

  let sessionResult: SessionResult;
  try {
    sessionResult = await withJdChromiumRunLock("jd-customer-service", () => (options.session ?? defaultCustomerServiceSession)({
      root: options.root, store, period, downloadDirectory: runDirectory, baseUrl, request: options.request,
      heartbeat: options.heartbeat,
      dayHeartbeat: async () => {
        try { await options.heartbeat(); }
        catch (error) {
          if (error instanceof AttemptNotCurrent) return;
          throw error;
        }
      },
    }));
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    if (isJdChromiumRunLockBusyError(error)) throw new LockBusyAbandon();
    throw error;
  }

  const { importedDays, haltErrorClass, failure } = sessionResult;
  const successDateCount = importedDays.length;
  // 方案.md §1 "30 天全部导入且回查通过 -> 完成": the configured rolling window
  // is always exactly 30 days (customerServicePeriod), so "all days" means
  // exactly 30 successful outcomes, not merely "no day failed" (there is no
  // separate coverage re-check endpoint for this chain the way jd_market/
  // jd_promotion have -- each day's own verifyCustomerServiceBatch call
  // inside the session already re-confirms that specific day, so the count
  // itself is the only completeness signal available here).
  const expectedDayCount = 30;
  const failedDateCount = failure === undefined && !haltErrorClass && successDateCount > 0 ? 0 : Math.max(0, expectedDayCount - successDateCount);
  const lastDay = importedDays.at(-1);

  if (haltErrorClass) {
    const sourceStatus = successDateCount > 0 ? "partial" : "failed";
    await options.report({
      kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdCustomerServiceAutoimportSource,
      status: sourceStatus, stage: lastDay?.date ?? period.startDate, errorClass: haltErrorClass,
      ...(lastDay ? { batchId: lastDay.batchId, rowCount: lastDay.conversationCount } : { rowCount: 0 }),
      successDateCount, failedDateCount, batchIds: importedDays.map(day => day.batchId),
    });
    console.error(`[autoimport] source result logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} source=${jdCustomerServiceAutoimportSource} status=${sourceStatus} successDateCount=${successDateCount} failedDateCount=${failedDateCount} errorClass=${haltErrorClass}`);
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: haltErrorClass });
    console.error(`[autoimport] final state logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} outcome=needs_human errorClass=${haltErrorClass}`);
    return { outcome: "needs_human" as const, errorClass: haltErrorClass, importedDays };
  }

  // Complete = the session finished every daily file it produced with no
  // failure. A day with zero conversations yields no daily file at all, so
  // comparing against a fixed 30 would leave such windows "partial" forever.
  const status: SourceReportStatus = successDateCount === 0 ? "failed" : failure === undefined ? "imported" : "partial";
  const errorClass = failure !== undefined ? errorCode(failure) : undefined;
  await options.report({
    kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdCustomerServiceAutoimportSource,
    status, stage: lastDay?.date ?? period.startDate,
    ...(lastDay ? { batchId: lastDay.batchId, rowCount: lastDay.conversationCount } : { rowCount: 0 }),
    successDateCount, failedDateCount, batchIds: importedDays.map(day => day.batchId),
    ...(errorClass ? { errorClass } : {}),
  });
  console.error(`[autoimport] source result logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} source=${jdCustomerServiceAutoimportSource} status=${status} successDateCount=${successDateCount} failedDateCount=${failedDateCount}${errorClass ? ` errorClass=${errorClass}` : ""}`);
  const outcome: FinalOutcome = successDateCount === 0 ? "failed" : "finished";
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(outcome === "finished" && status === "partial" && errorClass ? { errorClass } : {}) });
  console.error(`[autoimport] final state logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} outcome=${outcome}${errorClass ? ` errorClass=${errorClass}` : ""}`);
  return { outcome, importedDays };
}

/** Real implementation of the injectable session: exports both views fresh
 * (`exportCustomerServicePair`, never reusing an old checkpoint -- unlike the
 * old n8n plan this never recovers a previous execution's partial export),
 * then splits and imports+verifies each day
 * (`importCustomerServiceDailyPair`). Reads the store registry itself
 * (mirroring `runCustomerServicePlan`'s own registry re-check) rather than
 * trusting the caller-supplied `JdStore` object's `enabled`/identity fields,
 * since those can go stale between the backend's claim and this attempt
 * actually running.
 *
 * Catches every failure internally (except `AttemptNotCurrent`, which must
 * propagate with no report at all) so `importedDays` -- real progress this
 * attempt made before the failure -- is never lost just because a later day
 * or the export/split step itself failed; see `SessionResult`'s own
 * docstring for why this attempt still cannot resume mid-split on its own
 * next attempt either way. */
async function defaultCustomerServiceSession(input: SessionInput): Promise<SessionResult> {
  const importedDays: DayOutcome[] = [];
  let downloadLinkHeartbeat: ReturnType<typeof setInterval> | undefined;
  try {
    const registry = JSON.parse(await readFile(path.join(input.root, "config", "jd-store-accounts.json"), "utf8"));
    const store = validateJdStoreRegistry(registry, input.root).find(item => item.storeKey === input.store.storeKey);
    if (!store?.enabled || store.shopName !== input.store.shopName || store.shopId !== input.store.shopId) {
      throw new JdCustomerServiceWorkflowError("STORE_REGISTRY_MISMATCH_MANUAL_ACTION");
    }
    await input.heartbeat();
    let sessionCheckpoint: Parameters<typeof importCustomerServiceDailyPair>[0]["sessionCheckpoint"] | undefined;
    let chatCheckpoint: Parameters<typeof importCustomerServiceDailyPair>[0]["chatCheckpoint"] | undefined;
    try {
      await exportCustomerServicePair({
        root: input.root, store, storeKey: store.storeKey, period: input.period, downloadDirectory: input.downloadDirectory,
        // Never opens a visible window for the operator: the backend schedule
        // (not an n8n plan's one-shot execution) retries this automatically,
        // and sessionNeedsHuman above already stops the whole attempt for any
        // cause a window would otherwise be opened for.
        revealVerifyWindowOnManualVerification: false,
        onStep: step => {
          // Heartbeat before each export view starts. The download-link wait
          // itself (exportCustomerServiceView's own `downloadLink.waitFor`,
          // up to 10 minutes) is inside exportCustomerServicePair and has no
          // callback of its own, so a timer ticks the heartbeat for its
          // duration instead; cleared as soon as the next step starts or the
          // call returns.
          if (downloadLinkHeartbeat) clearInterval(downloadLinkHeartbeat);
          if (step === "export_list" || step === "export_messages") {
            void input.heartbeat().catch(() => undefined);
            downloadLinkHeartbeat = setInterval(() => { void input.heartbeat().catch(() => undefined); }, 60_000);
          }
        },
        onCheckpoint: async (view, checkpoint) => {
          if (view === "list") sessionCheckpoint = checkpoint; else chatCheckpoint = checkpoint;
        },
      });
    } finally {
      if (downloadLinkHeartbeat) clearInterval(downloadLinkHeartbeat);
    }
    if (!sessionCheckpoint || !chatCheckpoint) throw new JdCustomerServiceWorkflowError("PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION");

    await importCustomerServiceDailyPair({
      storeKey: store.storeKey, period: input.period, downloadDirectory: input.downloadDirectory, baseUrl: input.baseUrl,
      request: input.request,
      sessionCheckpoint, chatCheckpoint,
      onDayImported: async (proof: CustomerServiceBatchProof) => {
        importedDays.push({ date: proof.date, status: proof.status, batchId: proof.batchId, conversationCount: proof.conversationCount });
      },
      onDayVerified: async () => { await input.dayHeartbeat(); },
    });
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    console.error(`[autoimport] jd_customer_service session failed storeKey=${input.store.storeKey} importedDays=${importedDays.length} errorClass=${errorCode(error)} message=${errorMessage(error)}`);
    if (sessionNeedsHuman(error)) return { importedDays, haltErrorClass: errorCode(error) };
    return { importedDays, failure: error };
  }
  return { importedDays };
}
