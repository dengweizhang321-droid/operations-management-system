import path from "node:path";

import { getJdStore, type JdStore } from "../../lib/jd/store-registry";
import { lockBusyMessagePrefixes } from "../../lib/jd/chromium-run-lock";
import { isJdManualVerificationFailure } from "../../lib/jd/browser-mode";
import { assertJdNaturalDateRange, isJdNaturalDate } from "../../lib/jd/date-range";
import {
  runMultiStore,
  shanghaiDefaultRange,
  validateStepResult,
  type AuditItem,
  type MultiStoreOptions,
  type Step,
} from "../jd-multi-store-runner";
import { contiguousJdMissingRanges, normalizeJdLocalBaseUrl, readJdDailyCoverage, type JdDailyDimension } from "../jd-n8n-pipeline";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only
 * business requests (no body) to the claimed worker thread. The scheduler
 * therefore passes the claimed task's identity through these headers rather
 * than a JSON body, the same shape every other autoimport chain's runner
 * uses (see `tools/autoimport/jd-market-runner.ts` etc). jd_products gets its
 * own helper workflow slot (unlike jd_customer_service, which shares `jd`
 * with the legacy `/jd/*` routes): the legacy `/jd/plan|run|verify` routes
 * already run the exact same business (jd_product_master + SKU/SPU daily)
 * through `tools/jd-n8n-pipeline.ts`'s n8n-bound plan, so this chain must not
 * collide with that slot while both exist side by side (方案.md
 * jd-products-task-queue-20261205 "暂停旧工作流...上线前另行授权执行"). */
export const jdProductsAutoimportRoute = "/jd-products/autoimport-run";
export const jdProductsAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jdProductsAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jdProductsAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jdProductsAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jdProductsAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jdProductsAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jdProductsAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
export const jdProductsAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";

export const jdProductsSources = ["product_master", "sku_daily", "spu_daily"] as const;
export type JdProductsSource = (typeof jdProductsSources)[number];

/** Single self-contained route (plan B autoimport task): jd_products has no
 * legacy n8n plan/run/verify sequence at all (unlike jd_logistics/jd_market/
 * jd_promotion, whose helper slot also serves a legacy multi-step route),
 * so this only ever admits a fresh claim that has not started anything yet
 * -- mirrors `jdLogisticsHelperRequestError`'s own single-route branch for
 * `/jd-logistics/autoimport-run` (`lib/jd/logistics-manifest.ts`). */
export function jdProductsHelperRequestError(stage: string, busy: boolean, route: string, executionId: string | null, owner: string | null) {
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return { error: "missing_or_invalid_execution_id" as const };
  if (!owner) return { error: "execution_not_claimed" as const, expected: "/coordination/claim" as const };
  if (executionId !== owner) return { error: "execution_mismatch" as const };
  if (busy) return { error: "pipeline_busy" as const };
  if (route === jdProductsAutoimportRoute && stage === "ready") return null;
  return { error: "jd_products_stage_mismatch" as const };
}

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validDate(value: string) {
  return isJdNaturalDate(value);
}

export type JdProductsAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: JdProductsSource[];
  completedSources: JdProductsSource[];
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. */
export function parseJdProductsAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): JdProductsAutoimportTask | null {
  const logicalRunId = headerString(headers[jdProductsAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jdProductsAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jdProductsAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jdProductsAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[jdProductsAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jdProductsAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jdProductsAutoimportSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "jd_products" || !accountKey
    || !planDate || !validDate(planDate) || typeof rawSources !== "string") return null;
  const sources = rawSources.split(",");
  if (!sources.length || sources.length > jdProductsSources.length || new Set(sources).size !== sources.length
    || sources.some((source) => !jdProductsSources.includes(source as JdProductsSource))) return null;
  const rawCompletedSources = headers[jdProductsAutoimportCompletedSourcesHeader];
  const completedSources = rawCompletedSources === undefined || rawCompletedSources === "" ? [] : typeof rawCompletedSources === "string" ? rawCompletedSources.split(",") : null;
  if (completedSources === null || completedSources.length > jdProductsSources.length || new Set(completedSources).size !== completedSources.length
    || completedSources.some((source) => !jdProductsSources.includes(source as JdProductsSource))
    || completedSources.some((source) => sources.includes(source))) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: sources as JdProductsSource[], completedSources: completedSources as JdProductsSource[],
  };
}

export type SourceReportStatus = "imported" | "duplicate" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: JdProductsSource; status: SourceReportStatus;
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
 * `attempt_not_current` (this attempt was reclaimed/retired by another runner).
 * The task stops immediately with no further `report` calls at all --
 * including no final report -- mirroring every other chain's AttemptNotCurrent. */
export class AttemptNotCurrent extends Error {
  constructor() { super("JD_PRODUCTS_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

/** Thrown internally when the shared Chromium lock could not be taken (as
 * reported by the subprocess's own stderr) and nothing has imported/failed/
 * reported yet this attempt -- caught by the top-level runner and turned into
 * a `kind=abandon` report, never a `final`. */
class LockBusyAbandon extends Error {
  constructor() { super("JD_PRODUCTS_AUTOIMPORT_LOCK_BUSY"); }
}

/** 方案.md §3 item 4: "锁在子进程里拿...执行器从子进程 stderr 识别
 * `isJdChromiumRunLockBusyError` 的三个固定前缀". The subprocess's own
 * top-level `.catch` prints `error.stack ?? error.message` to stderr on an
 * uncaught rejection (see `tools/jackyun-ware-export.ts`/
 * `tools/jdsz-product-detail-export.ts`'s own `main().catch` wiring), so the
 * parent process never sees a thrown `Error` object here -- only the
 * subprocess's captured stderr text, matched line-by-line against the exact
 * same fixed prefixes `isJdChromiumRunLockBusyError` checks (reused from
 * `lib/jd/chromium-run-lock.ts`, not re-typed, so the two checks cannot
 * drift). A `.stack` string typically starts with `Error: <message>` --
 * matching is deliberately done against every line, not just the first, and
 * tolerates an optional leading `Error: `/`Error [Name]: ` so both the stack
 * form and a plain `.message` fallback are recognized. */
export function stderrIndicatesLockBusy(stderr: string | undefined) {
  if (!stderr) return false;
  return stderr.split(/\r?\n/).some((line) => {
    const trimmed = line.trim().replace(/^Error(?:\s*\[[^\]]*\])?:\s*/, "");
    return lockBusyMessagePrefixes.some((prefix) => trimmed.startsWith(prefix));
  });
}

/** Session-level error classification shared by every source (方案.md §3 item
 * 5): 验证码/安全验证/登录失效/店铺身份不符 → needs_human; everything else →
 * ordinary retryable failure. Operates on the subprocess's captured stderr
 * text (see `stderrIndicatesLockBusy`'s own docstring for why this cannot be
 * an `instanceof`/`.message` check against a real `Error` object here).
 * Reuses `isJdManualVerificationFailure` (captures captcha/slider/SMS/
 * security-check/missing-login/unconfirmed-auto-submit) verbatim, and adds an
 * explicit check for the one store-identity-mismatch phrase the daily export
 * paths actually throw (`lib/jd/product-detail-store-identity.ts`'s
 * `assertJdProductDetailStoreIdentity`) -- deliberately the same narrow,
 * non-suffix-driven approach every other chain's runner uses: an ordinary
 * contract/timing failure whose message happens to contain "身份" (e.g. "SKU
 * 导出页签不唯一或身份不匹配", a DOM-contract failure, not an actual wrong
 * store) must not be misclassified here, so only the exact phrase is matched. */
export function stderrNeedsHuman(stderr: string | undefined) {
  if (!stderr) return false;
  if (/京东商智店铺身份不一致/.test(stderr)) return true;
  return isJdManualVerificationFailure(stderr);
}

function errorCodeFromStderr(stderr: string | undefined) {
  if (stderrNeedsHuman(stderr)) return "JD_PRODUCTS_LOGIN_MANUAL_ACTION";
  return "JD_PRODUCTS_AUTOIMPORT_FAILED";
}

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: JdStore;
  /** Injected for tests: the default implementation runs the real
   * `runMultiStore` subprocess pipeline. */
  run?: typeof runMultiStore;
  report: Reporter; heartbeat: Heartbeat;
};

function attemptDirectory(root: string, task: Pick<JdProductsAutoimportTask, "logicalRunId" | "attemptId">) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.attemptId)) {
    throw new Error("JD_PRODUCTS_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  return path.join(root, "outputs", "autoimport", "jd-products", task.logicalRunId, task.attemptId);
}

/** Any exception that escapes the per-source loop below -- a store/config
 * problem before any source starts, a programming/contract error, or a
 * `report kind=source`/`kind=final` call itself failing -- must still
 * produce a final report before propagating, so a crash never leaves the
 * backend's attempt stuck `running` until the 15-minute heartbeat-stale
 * reclaim. `AttemptNotCurrent` is the one exception that must NOT be
 * reported at all (this attempt has already been superseded). `LockBusyAbandon`
 * is handled separately by the caller before this function is ever invoked
 * for it. Mirrors every other chain runner's reportRunnerFailure. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: JdProductsAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  // Only reached for a failure before/outside the per-source loop (a store/
  // config problem, a programming error, or a `report` call itself failing) --
  // every ordinary per-source failure, including needs_human ones, is
  // already reported by the loop in runJdProductsAutoimportTaskUnguarded
  // before it can ever throw out to here.
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "failed",
      errorClass: error instanceof Error ? error.message.slice(0, 120) : "JD_PRODUCTS_AUTOIMPORT_FAILED",
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

type SourceOutcome = {
  status: SourceReportStatus; stage: string; errorClass?: string; rawFileSha256?: string; rowCount: number; batchId?: string;
  needsHuman?: boolean;
};

/** Heartbeats once immediately, then once a minute while `work` runs (方案.md
 * §3 item 6: "每个子进程启动前一次，运行期间每分钟一次") -- `runMultiStore`'s
 * own subprocess call has no progress callback of its own, so a timer ticks
 * the heartbeat for its duration instead, cleared as soon as `work` settles
 * either way. A ticker tick that throws `AttemptNotCurrent` is swallowed
 * (best-effort, matching every other chain runner's own periodic-heartbeat
 * ticker) -- only the leading heartbeat and `work`'s own internal heartbeat
 * calls (if any) are allowed to actually stop this source via a thrown
 * AttemptNotCurrent. */
async function withSubprocessHeartbeat<T>(heartbeat: Heartbeat, work: () => Promise<T>): Promise<T> {
  await heartbeat();
  const timer = setInterval(() => { void heartbeat().catch(() => undefined); }, 60_000);
  try {
    return await work();
  } finally {
    clearInterval(timer);
  }
}

/** Runs the `product_master` source once: a single subprocess invocation
 * (`runMultiStore` mode=master, one store, no date range), validated by the
 * exact same `validateStepResult` the legacy n8n path uses. No coverage
 * read/recheck for this source (方案.md §3 item 2: "product_master：子进程导入
 * 成功并通过 validateStepResult 即完成"). */
async function runProductMaster(
  options: RunnerDependencies, store: JdStore, baseUrl: string, attemptDir: string, heartbeat: Heartbeat, attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  const auditDirectory = path.join(attemptDir, "product_master");
  let outcome: Awaited<ReturnType<typeof runMultiStore>>;
  try {
    outcome = await withSubprocessHeartbeat(heartbeat, () => (options.run ?? runMultiStore)({
      mode: "master", storeKey: store.storeKey, dryRun: false, silentNoWindow: true,
      baseUrl, auditDirectory,
    } satisfies MultiStoreOptions, [store]));
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    return { status: "failed", stage: "jd_product_master", errorClass: errorCodeFromStderr(error instanceof Error ? error.message : undefined), rowCount: 0 };
  }
  const item = outcome.audit.items[0];
  // Lock contention is only ever an abandon-eligible condition when nothing
  // in this *whole attempt* (any source, not just this one) has made
  // progress yet -- see `attemptHasProgress` (方案.md §3 item 4: "本次
  // attempt 尚无任何来源进展 -> abandon；已有进展 -> 剩余来源记普通失败").
  if (item?.status !== "completed" && stderrIndicatesLockBusy(item?.stderr) && !attemptHasProgress()) throw new LockBusyAbandon();
  return outcomeFromAudit(item, "jd_product_master", store);
}

function outcomeFromAudit(item: AuditItem | undefined, step: Step, store: JdStore): SourceOutcome {
  if (!item) return { status: "failed", stage: step, errorClass: "JD_PRODUCTS_AUTOIMPORT_FAILED", rowCount: 0 };
  if (item.status !== "completed") {
    return {
      status: "failed", stage: step, errorClass: errorCodeFromStderr(item.stderr), rowCount: 0,
      needsHuman: stderrNeedsHuman(item.stderr),
    };
  }
  const invalid = validateStepResult(step, { importResult: item.importResult }, store, {});
  if (invalid) return { status: "failed", stage: step, errorClass: "JD_PRODUCTS_AUTOIMPORT_FAILED", rowCount: 0 };
  return {
    status: (item.importResult?.status === "duplicate" ? "duplicate" : "imported"),
    stage: step, rawFileSha256: typeof item.importResult?.rawFileHash === "string" ? item.importResult.rawFileHash as string : undefined,
    rowCount: typeof item.rowCount === "number" ? item.rowCount : 0,
    batchId: item.batchId,
  };
}

/** Runs one daily source (`sku_daily`/`spu_daily`) for one store end to end
 * (方案.md §3 item 2):
 * 1. Reads coverage now (always fresh at the start of this attempt, never
 *    reused across attempts).
 * 2. No gap at all -> `duplicate`/`no_gap`, no subprocess started.
 * 3. Otherwise downloads+imports each contiguous missing range (one
 *    `runMultiStore` subprocess call per range, mirroring the old n8n plan's
 *    one-operation-per-range model, reusing `jdChildArgs`/
 *    `validateStepResult` unchanged) and records each range's own result.
 * 4. Re-reads coverage once more after every range has been attempted; only
 *    a clean recheck with zero remaining gap counts as complete.
 */
async function runDailySource(
  options: RunnerDependencies, store: JdStore, dimension: JdDailyDimension, source: JdProductsSource,
  baseUrl: string, attemptDir: string, heartbeat: Heartbeat, now: Date, attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  const defaults = shanghaiDefaultRange(now);
  const coverage = await readJdDailyCoverage({ baseUrl, store, dimension, startDate: defaults.startDate, endDate: defaults.endDate, request: options.request ?? fetch });
  if (coverage.missingDates.length === 0) {
    return { status: "duplicate", stage: "no_gap", rowCount: 0 };
  }
  const ranges = contiguousJdMissingRanges(coverage.missingDates);
  const step: Step = dimension === "sku" ? "jd_sku_daily" : "spu_daily";
  let lastRawFileSha256: string | undefined;
  let lastBatchId: string | undefined;
  let totalRowCount = 0;
  let rangeFailureCode: string | undefined;
  let rangeNeedsHuman = false;
  let anyRangeImported = false;
  for (const [index, range] of ranges.entries()) {
    assertJdNaturalDateRange(range.startDate, range.endDate);
    const auditDirectory = path.join(attemptDir, source, `range-${index}`);
    // 方案.md §3 item 4: "本次 attempt 尚无任何来源进展" -- covers both this
    // source's own earlier ranges (anyRangeImported) and any earlier source
    // in this same attempt (attemptHasProgress()).
    const noProgressYet = () => !anyRangeImported && !attemptHasProgress();
    let outcome: Awaited<ReturnType<typeof runMultiStore>>;
    try {
      outcome = await withSubprocessHeartbeat(heartbeat, () => (options.run ?? runMultiStore)({
        mode: dimension === "sku" ? "sku-daily" : "spu-daily", storeKey: store.storeKey, dryRun: false, silentNoWindow: true,
        baseUrl, startDate: range.startDate, endDate: range.endDate, auditDirectory,
      } satisfies MultiStoreOptions, [store]));
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      if (stderrIndicatesLockBusy(error instanceof Error ? error.message : undefined) && noProgressYet()) {
        throw new LockBusyAbandon();
      }
      rangeFailureCode = errorCodeFromStderr(error instanceof Error ? error.message : undefined);
      break;
    }
    const item = outcome.audit.items[0];
    if (item?.status !== "completed" && stderrIndicatesLockBusy(item?.stderr) && noProgressYet()) {
      throw new LockBusyAbandon();
    }
    const rangeOutcome = outcomeFromAudit(item, step, store);
    if (rangeOutcome.status === "failed") {
      rangeFailureCode = rangeOutcome.errorClass;
      rangeNeedsHuman = Boolean(rangeOutcome.needsHuman);
      break;
    }
    anyRangeImported = true;
    lastRawFileSha256 = rangeOutcome.rawFileSha256 ?? lastRawFileSha256;
    lastBatchId = rangeOutcome.batchId ?? lastBatchId;
    totalRowCount += rangeOutcome.rowCount;
  }
  if (rangeFailureCode) {
    return {
      status: "failed", stage: step, errorClass: rangeFailureCode, needsHuman: rangeNeedsHuman,
      rawFileSha256: lastRawFileSha256, rowCount: totalRowCount, batchId: lastBatchId,
    };
  }
  // Re-check coverage once every range has been attempted (方案.md §3 item 2
  // "结束后重读覆盖无缺口才算完成"). A re-check failure is never treated as
  // confirmed closure.
  let gapRemaining: boolean;
  try {
    const recheck = await readJdDailyCoverage({ baseUrl, store, dimension, startDate: defaults.startDate, endDate: defaults.endDate, request: options.request ?? fetch });
    gapRemaining = recheck.missingDates.length > 0;
  } catch {
    gapRemaining = true;
  }
  if (gapRemaining) {
    return { status: "failed", stage: step, errorClass: "JD_PRODUCTS_AUTOIMPORT_GAP_REMAINING", rawFileSha256: lastRawFileSha256, rowCount: totalRowCount, batchId: lastBatchId };
  }
  return { status: "imported", stage: step, rawFileSha256: lastRawFileSha256, rowCount: totalRowCount, batchId: lastBatchId };
}

/**
 * Runs one claimed jd_products task end to end (方案.md §3):
 *
 * 1. For `product_master`: one subprocess invocation, validated, done.
 * 2. For `sku_daily`/`spu_daily`: fresh coverage read -> per-range
 *    download+import -> fresh coverage recheck; no gap at all completes
 *    immediately with no subprocess at all.
 * 3. Only sources granted by this claim (`task.sources`) are run; a source
 *    already completed by an earlier attempt today is never re-run here
 *    (the backend's own claim never re-offers it).
 * 4. Every source is independent: one source's failure never stops another
 *    from being attempted (unlike jd_market/jd_customer_service's session-
 *    level needs_human halt) -- each source is its own subprocess under its
 *    own lock acquisition, so there is no single open page/login state a
 *    failure could leave "suspect" for the others. All completed -> finished;
 *    some -> finished (partial, backend derives from per-source reports);
 *    none -> failed.
 * 5. Occupying the Chromium lock with no progress anywhere this attempt is
 *    reported as `abandon reason=lock_busy`, not a failure; once any source
 *    has made progress, further lock contention is an ordinary failure for
 *    the remaining source(s) instead.
 */
export async function runJdProductsAutoimportTask(task: JdProductsAutoimportTask, options: RunnerDependencies) {
  try {
    return await runJdProductsAutoimportTaskUnguarded(task, options);
  } catch (error) {
    if (error instanceof LockBusyAbandon) {
      await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
      return { outcome: "abandoned" as const, reason: "lock_busy" as const };
    }
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runJdProductsAutoimportTaskUnguarded(task: JdProductsAutoimportTask, options: RunnerDependencies) {
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const store = options.store ?? await getJdStore(task.accountKey);
  if (store.storeKey !== task.accountKey) throw new Error("京东商品自动导入任务店铺与受控账号不一致");
  const now = options.now ?? new Date();
  const attemptDir = attemptDirectory(options.root, task);

  // Heartbeat before the first source's own work starts (and thus before the
  // shared Chromium lock is ever attempted for it) -- each source below also
  // heartbeats again immediately before its own subprocess (withSubprocessHeartbeat),
  // so this leading call only matters for whatever a coverage read takes before that.
  await options.heartbeat();

  let anyImported = false;
  let anyFailed = false;
  let needsHumanErrorClass: string | undefined;
  for (const source of task.sources) {
    let outcome: SourceOutcome;
    try {
      if (source === "product_master") {
        outcome = await runProductMaster(options, store, baseUrl, attemptDir, options.heartbeat, () => anyImported);
      } else {
        outcome = await runDailySource(options, store, source === "sku_daily" ? "sku" : "spu", source, baseUrl, attemptDir, options.heartbeat, now, () => anyImported);
      }
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      // `runProductMaster`/`runDailySource` only ever throw `LockBusyAbandon`
      // once they have already confirmed (via the `attemptHasProgress`
      // callback passed in above) that no source in this attempt has
      // imported anything yet -- so by construction `anyImported` is still
      // false here; propagate straight out to runJdProductsAutoimportTask's
      // own catch, which reports `abandon reason=lock_busy` (方案.md §3 item
      // 4). A later source never gets the chance to run once this fires.
      throw error;
    }
    if (outcome.status === "failed") {
      anyFailed = true;
      // 方案.md §3 item 5: each source is independent -- a needs_human cause
      // in one source (e.g. 登录失效/验证码/安全验证/店铺身份不符) only ends
      // that source's own attempt; the loop still moves on to the next
      // source (its own separate subprocess/session). The attempt's overall
      // outcome still reports needs_human once any source hit one, so the
      // backend's retry budget treats this day as needing a human look
      // rather than silently retrying forever.
      if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: outcome.stage, errorClass: outcome.errorClass, rawFileSha256: outcome.rawFileSha256, rowCount: outcome.rowCount,
        ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
      });
    } else {
      anyImported = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: outcome.status,
        stage: outcome.stage, rawFileSha256: outcome.rawFileSha256, rowCount: outcome.rowCount,
        ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
      });
    }
  }

  const outcome: FinalOutcome = needsHumanErrorClass ? "needs_human" : !anyFailed ? "finished" : anyImported ? "finished" : "failed";
  const finalErrorClass = needsHumanErrorClass ?? (anyFailed ? "JD_PRODUCTS_AUTOIMPORT_FAILED" : undefined);
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(finalErrorClass ? { errorClass: finalErrorClass } : {}) });
  return { outcome, ...(finalErrorClass ? { errorClass: finalErrorClass } : {}), importedSources: anyImported, failedSources: anyFailed };
}
