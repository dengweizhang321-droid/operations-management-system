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
import { childFailureMessage, failureCode } from "./failure-reason";
import { autoimportTaskScopeHeader, parseAutoimportTaskScope, type AutoimportTaskScope } from "./task-scope";
import { contiguousJdMissingRanges, normalizeJdLocalBaseUrl, readJdDailyCoverage, verifyPublishedBatch, type JdDailyDimension } from "../jd-n8n-pipeline";
import {
  readJdszShopInsightCoverage,
  runJdszShopInsightExportAndImport,
  JDSZ_NOT_READY_MARKER,
  type JdszShopInsightKind,
} from "../jdsz-shop-insights-export";
import { runJdNativeSkuAssetsExportAndImport } from "../jd-native-sku-assets-export";
import { readJdCsManagerCoverage, runJdCsManagerExportAndImport } from "../jd-cs-manager-export";
import {
  readJdMarketAccountConfig,
  readJdszHotKeywordsCoverage,
  runJdszHotKeywordsExportAndImport,
} from "../jdsz-hot-keywords-export";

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

export const jdProductsSources = [
  "product_master",
  "sku_assets",
  "sku_daily",
  "spu_daily",
  "trade_overview",
  "traffic_source",
  "search_words",
  "cs_manager",
  "rank_locate",
  "hot_keywords",
] as const;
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
  /** Omitted means `daily` (see task-scope.ts). */
  scope?: AutoimportTaskScope;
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
  const scope = parseAutoimportTaskScope(headers[autoimportTaskScopeHeader]);
  // product_master and sku_assets are current snapshots; they have no older days to fill.
  if (!scope || (scope === "history" && (sources.includes("product_master") || sources.includes("sku_assets")))) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: sources as JdProductsSource[], completedSources: completedSources as JdProductsSource[],
    scope,
  };
}

/** `partial` only comes from a history task that filled some but not all older days. */
export type SourceReportStatus = "imported" | "duplicate" | "partial" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: JdProductsSource; status: SourceReportStatus;
  stage: string; errorClass?: string; rowCount?: number; batchId?: string;
  /** Older days still missing; the backend turns them into a separate history task. */
  historyMissingDates?: string[];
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

/** 反审 阻断5: `item.stderr` is the raw subprocess stderr's last 2000 chars
 * (`tools/jd-multi-store-runner.ts`'s `stderrSummary`), which can still
 * contain many of the script's own progress `console.error` lines ahead of
 * the actual terminating error -- matching against the *whole* blob risks a
 * progress log line that merely mentions "安全验证"/"登录" (e.g. a step
 * description) wrongly upgrading an unrelated final error (a timeout, say)
 * to needs_human, or an unrelated earlier line coincidentally matching a
 * lock-busy prefix. Only the subprocess's own final uncaught-rejection dump
 * (`error.stack ?? error.message`, printed last by `tools/jackyun-ware-
 * export.ts`'s/`tools/jdsz-product-detail-export.ts`'s own top-level
 * `main().catch`) is authoritative: a `.stack` string's first line is
 * `Error: <message>` or `Error [Name]: <message>` (every following line is
 * an indented `    at ...` call frame, never another `Error:` line), so the
 * *last* line in the tail matching that shape marks where the real
 * terminating error's own message starts -- only text from that point
 * onward (the message line itself; stack frames contribute nothing to
 * classification) is passed on. When no such line exists (a bare `.message`
 * fallback, or in tests that pass a short literal error string with no
 * stack at all), the whole trimmed text is treated as the message, since
 * there is nothing more specific to narrow to. */
export function lastErrorLine(stderr: string | undefined): string {
  if (!stderr) return "";
  const trimmed = stderr.trim();
  if (!trimmed) return "";
  const lines = trimmed.split(/\r?\n/);
  const errorLinePattern = /^Error(?:\s*\[[^\]]*\])?:\s*/;
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index]!.trim();
    if (errorLinePattern.test(line)) return line.replace(errorLinePattern, "");
  }
  // No recognizable `Error:` line at all -- fall back to the last non-empty
  // line (never the whole multi-line blob) so an unrelated earlier progress
  // line still cannot leak into classification.
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index]!.trim();
    if (line) return line;
  }
  return "";
}

/** 方案.md §3 item 4: "锁在子进程里拿...执行器从子进程 stderr 识别
 * `isJdChromiumRunLockBusyError` 的三个固定前缀". Matched only against the
 * final error line (`lastErrorLine`, see its own docstring for why) against
 * the exact same fixed prefixes `isJdChromiumRunLockBusyError` checks
 * (reused from `lib/jd/chromium-run-lock.ts`, not re-typed, so the two
 * checks cannot drift). */
export function stderrIndicatesLockBusy(stderr: string | undefined) {
  const line = lastErrorLine(stderr);
  if (!line) return false;
  return lockBusyMessagePrefixes.some((prefix) => line.startsWith(prefix));
}

/** Session-level error classification shared by every source (方案.md §3 item
 * 5): 验证码/安全验证/登录失效/店铺身份不符 → needs_human; everything else →
 * ordinary retryable failure. Matched only against the final error line
 * (`lastErrorLine`) -- see its own docstring for why this cannot be an
 * `instanceof`/`.message` check against a real `Error` object, nor a scan of
 * the whole stderr tail, here. Reuses `isJdManualVerificationFailure`
 * (captures captcha/slider/SMS/security-check/missing-login/unconfirmed-
 * auto-submit) verbatim, and adds an explicit check for the one store-
 * identity-mismatch phrase the daily export paths actually throw
 * (`lib/jd/product-detail-store-identity.ts`'s
 * `assertJdProductDetailStoreIdentity`) -- deliberately the same narrow,
 * non-suffix-driven approach every other chain's runner uses: an ordinary
 * contract/timing failure whose message happens to contain "身份" (e.g. "SKU
 * 导出页签不唯一或身份不匹配", a DOM-contract failure, not an actual wrong
 * store) must not be misclassified here, so only the exact phrase is matched.
 *
 * A refused password, a locked or rate-limited login, and a login page that is
 * still there after the submit also stop for a person: JD rules retry every
 * hour without a daily limit, so each retry would submit the password again.
 * `isJdManualVerificationFailure` leaves these out because it also decides
 * whether to open a verification window, which would not help here. */
const passwordRetryRisk = /^waiting_login：.*(?:凭据未被平台接受|登录操作受限|过于频繁|自动登录后仍停留在登录页面)/;

export function stderrNeedsHuman(stderr: string | undefined) {
  const line = lastErrorLine(stderr);
  if (!line) return false;
  if (/京东商智店铺身份不一致/.test(line) || passwordRetryRisk.test(line)) return true;
  return isJdManualVerificationFailure(line);
}

const codeChain = "JD_PRODUCTS";
const stepCodes: Record<Step, string> = { jd_product_master: "PRODUCT_MASTER", jd_sku_daily: "SKU_DAILY", spu_daily: "SPU_DAILY" };

function errorCodeFromStderr(step: Step, stderr: string | undefined, error?: string) {
  if (stderrNeedsHuman(stderr)) return "JD_PRODUCTS_LOGIN_MANUAL_ACTION";
  return failureCode(codeChain, stepCodes[step], childFailureMessage(stderr) || error);
}

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: JdStore;
  /** Injected for tests: the default implementation runs the real
   * `runMultiStore` subprocess pipeline. */
  run?: typeof runMultiStore;
  readShopInsightCoverage?: typeof readJdszShopInsightCoverage;
  runShopInsight?: typeof runJdszShopInsightExportAndImport;
  readCsManagerCoverage?: typeof readJdCsManagerCoverage;
  runCsManager?: typeof runJdCsManagerExportAndImport;
  readHotKeywordsCoverage?: typeof readJdszHotKeywordsCoverage;
  runHotKeywords?: typeof runJdszHotKeywordsExportAndImport;
  runSkuAssets?: typeof runJdNativeSkuAssetsExportAndImport;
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
      errorClass: failureCode(codeChain, "TASK", error),
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

type SourceOutcome = {
  status: SourceReportStatus; stage: string; errorClass?: string; rowCount: number; batchId?: string;
  needsHuman?: boolean; historyMissingDates?: string[];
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
  // 反审 阻断4: `MultiStoreOptions` (ReturnType<typeof parseRunnerArgs> & ...)
  // always carries non-optional startDate/endDate -- `jdChildArgs` never reads
  // either for `jd_product_master` (see tools/jd-multi-store-runner.ts), so
  // these two are inert for this call; they exist only to satisfy the shared
  // option shape without widening it just for this one caller.
  const defaults = shanghaiDefaultRange(options.now ?? new Date());
  let outcome: Awaited<ReturnType<typeof runMultiStore>>;
  try {
    outcome = await withSubprocessHeartbeat(heartbeat, () => (options.run ?? runMultiStore)({
      mode: "master", storeKey: store.storeKey, dryRun: false, silentNoWindow: true,
      baseUrl, auditDirectory, startDate: defaults.startDate, endDate: defaults.endDate,
    } satisfies MultiStoreOptions, [store]));
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    return { status: "failed", stage: "jd_product_master", errorClass: errorCodeFromStderr("jd_product_master", error instanceof Error ? error.message : undefined), rowCount: 0,
      needsHuman: stderrNeedsHuman(error instanceof Error ? error.message : undefined) };
  }
  const item = outcome.audit.items[0];
  // Lock contention is only ever an abandon-eligible condition when nothing
  // in this *whole attempt* (any source, not just this one) has made
  // progress yet -- see `attemptHasProgress` (方案.md §3 item 4: "本次
  // attempt 尚无任何来源进展 -> abandon；已有进展 -> 剩余来源记普通失败").
  if (item?.status !== "completed" && stderrIndicatesLockBusy(item?.stderr) && !attemptHasProgress()) throw new LockBusyAbandon();
  const outcomeResult = outcomeFromAudit(item, "jd_product_master", store, {});
  if (outcomeResult.status === "failed") return outcomeResult;
  return verifyAndFinalize(options, baseUrl, store, "jd_product_master", item!, outcomeResult, {});
}

/** 反审 阻断1: `validateStepResult`'s own `requested` parameter decides which
 * date range a daily step's `dateMin`/`dateMax` are checked against -- when
 * omitted, it silently falls back to "this Shanghai month's 1st through
 * yesterday" (`shanghaiDefaultRange()`), which is only correct when the
 * attempt's own gap happens to span that exact range. Every caller here
 * must pass the *actual* range this specific `runMultiStore` call was asked
 * to import (the current contiguous missing range for a daily source, or
 * today's default range for product_master, which never checks dates at
 * all) -- never leave it to the implicit default, or a daily attempt that
 * only had a one-day gap (e.g. only yesterday missing) would be wrongly
 * rejected as a date-range mismatch. */
function outcomeFromAudit(item: AuditItem | undefined, step: Step, store: JdStore, requested: { startDate?: string; endDate?: string }): SourceOutcome {
  if (!item) return { status: "failed", stage: step, errorClass: `${codeChain}_${stepCodes[step]}_RESULT_MISSING`, rowCount: 0 };
  if (item.status !== "completed") {
    return {
      status: "failed", stage: step, errorClass: errorCodeFromStderr(step, item.stderr, item.error), rowCount: 0,
      needsHuman: stderrNeedsHuman(item.stderr),
    };
  }
  const invalid = validateStepResult(step, { importResult: item.importResult }, store, requested);
  if (invalid) return { status: "failed", stage: step, errorClass: `${codeChain}_${stepCodes[step]}_RESULT_MISMATCH`, rowCount: 0 };
  return {
    status: (item.importResult?.status === "duplicate" ? "duplicate" : "imported"),
    stage: step,
    rowCount: typeof item.rowCount === "number" ? item.rowCount : 0,
    batchId: item.batchId,
  };
}

/** 反审 阻断2: re-reads the just-published batch independently over HTTP
 * (`verifyPublishedBatch`, the exact function `verifyJdN8nPlan` already uses
 * for the legacy n8n C-stage recheck -- only moved, never changed) before
 * this source counts as done. A verify failure is reported as an ordinary
 * ((retryable)) failure, never silently accepted as success just because
 * `outcomeFromAudit`/`validateStepResult` already passed. */
async function verifyAndFinalize(
  options: RunnerDependencies, baseUrl: string, store: JdStore, step: Step, item: AuditItem, outcome: SourceOutcome,
  requested: { startDate?: string; endDate?: string },
): Promise<SourceOutcome> {
  try {
    await verifyPublishedBatch({
      baseUrl, store, step, item, startDate: requested.startDate ?? "", endDate: requested.endDate ?? "",
      request: options.request ?? fetch,
    });
  } catch {
    return { status: "failed", stage: step, errorClass: "JD_PRODUCTS_AUTOIMPORT_BATCH_VERIFY_FAILED", rowCount: outcome.rowCount, batchId: outcome.batchId };
  }
  return outcome;
}

/** Rolling SKU/SPU gap window ending yesterday. The old month-to-date window
 * lost any month-end gap that was still open on the 2nd of the next month. */
export const jdDailyGapLookbackDays = 45;
/** 客服管家, 排名定位 and 热门关键词 started late, so their missing days are looked for further back. */
export const jdLongHistoryLookbackDays = 90;
export function jdDailyGapWindow(now: Date, days = jdDailyGapLookbackDays) {
  const { endDate } = shanghaiDefaultRange(now);
  const startDate = new Date(Date.parse(`${endDate}T00:00:00Z`) - (days - 1) * 86_400_000).toISOString().slice(0, 10);
  return { startDate, endDate };
}

/** Nobody knows how far back JD still answers, so a day before the 45-day range may fail every
 * time: a backfill that got nothing and asked only for such days closes for today instead of
 * retrying every hour. */
function askedOnlyOldDays(scope: AutoimportTaskScope, dates: readonly string[], now: Date) {
  const recentStart = jdDailyGapWindow(now).startDate;
  return scope === "history" && dates.every((date) => date < recentStart);
}

/** One export per calendar month, the only range shape the 商智 date picker has been used with. */
export function splitJdRangesByMonth(ranges: ReadonlyArray<{ startDate: string; endDate: string }>) {
  return ranges.flatMap(({ startDate, endDate }) => {
    const parts: Array<{ startDate: string; endDate: string }> = [];
    for (let start = startDate; start <= endDate;) {
      const monthEnd = new Date(Date.UTC(Number(start.slice(0, 4)), Number(start.slice(5, 7)), 0)).toISOString().slice(0, 10);
      const end = monthEnd < endDate ? monthEnd : endDate;
      parts.push({ startDate: start, endDate: end });
      start = new Date(Date.parse(`${end}T00:00:00Z`) + 86_400_000).toISOString().slice(0, 10);
    }
    return parts;
  });
}

/** Runs one daily source (`sku_daily`/`spu_daily`) for one store end to end:
 * 1. Reads the 45-day coverage fresh, every attempt.
 * 2. Picks what this task is responsible for: a `daily` task only yesterday, a
 *    `history` task every missing day, newest month first. Nothing to do ->
 *    `duplicate`/`no_gap`, no subprocess started.
 * 3. Downloads+imports each contiguous range (one `runMultiStore` subprocess
 *    call per range) and re-checks each range's own published batch.
 * 4. Re-reads coverage; only that decides completeness. A `daily` source is
 *    complete once yesterday is covered, and reports the older missing days;
 *    a `history` source is complete once nothing is missing, `partial` when it
 *    filled some days. */
async function runDailySource(
  options: RunnerDependencies, store: JdStore, dimension: JdDailyDimension, source: JdProductsSource, scope: AutoimportTaskScope,
  baseUrl: string, attemptDir: string, heartbeat: Heartbeat, now: Date, attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  const window = jdDailyGapWindow(now);
  const yesterday = window.endDate;
  const step: Step = dimension === "sku" ? "jd_sku_daily" : "spu_daily";
  const readMissingDates = async () => (await readJdDailyCoverage({
    baseUrl, store, dimension, startDate: window.startDate, endDate: window.endDate, request: options.request ?? fetch,
  })).missingDates;
  const olderThanYesterday = (dates: readonly string[]) => dates.filter((date) => date !== yesterday);
  // 反审 阻断3: the opening coverage read must not be allowed to escape this
  // source and abort the whole attempt (reportRunnerFailure would then never
  // run any later source at all) -- a read failure here only fails this one
  // source; the loop in runJdProductsAutoimportTaskUnguarded still moves on.
  let missingDates: string[];
  try {
    missingDates = await readMissingDates();
  } catch {
    return { status: "failed", stage: step, errorClass: "JD_PRODUCTS_AUTOIMPORT_COVERAGE_UNAVAILABLE", rowCount: 0 };
  }
  const wantedDates = scope === "history" ? missingDates : missingDates.filter((date) => date === yesterday);
  if (wantedDates.length === 0) {
    return { status: "duplicate", stage: "no_gap", rowCount: 0, historyMissingDates: olderThanYesterday(missingDates) };
  }
  // Newest range first: an old range the platform no longer serves must not
  // block the more recent ones.
  const ranges = splitJdRangesByMonth(contiguousJdMissingRanges(wantedDates)).reverse();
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
      rangeFailureCode = errorCodeFromStderr(step, error instanceof Error ? error.message : undefined);
      rangeNeedsHuman = stderrNeedsHuman(error instanceof Error ? error.message : undefined);
      break;
    }
    const item = outcome.audit.items[0];
    if (item?.status !== "completed" && stderrIndicatesLockBusy(item?.stderr) && noProgressYet()) {
      throw new LockBusyAbandon();
    }
    // 反审 阻断1: this specific range's own startDate/endDate, never the
    // implicit month-to-yesterday default -- see outcomeFromAudit's docstring.
    let rangeOutcome = outcomeFromAudit(item, step, store, range);
    if (rangeOutcome.status !== "failed") {
      // 反审 阻断2: precise-batch recheck before this range counts as done.
      rangeOutcome = await verifyAndFinalize(options, baseUrl, store, step, item!, rangeOutcome, range);
    }
    if (rangeOutcome.status === "failed") {
      rangeFailureCode = rangeOutcome.errorClass;
      rangeNeedsHuman = Boolean(rangeOutcome.needsHuman);
      break;
    }
    anyRangeImported = true;
    lastBatchId = rangeOutcome.batchId ?? lastBatchId;
    totalRowCount += rangeOutcome.rowCount;
  }
  // Completeness always comes from a fresh read; a failed read never counts as
  // closed and leaves the older days as last known.
  let remainingDates: string[] | null = missingDates;
  if (anyRangeImported) {
    try { remainingDates = await readMissingDates(); } catch { remainingDates = null; }
  }
  const result = {
    stage: step, rowCount: totalRowCount, batchId: lastBatchId,
    ...(remainingDates ? { historyMissingDates: olderThanYesterday(remainingDates) } : {}),
  };
  if (!rangeFailureCode && !remainingDates) rangeFailureCode = "JD_PRODUCTS_AUTOIMPORT_COVERAGE_UNAVAILABLE";
  if (!rangeFailureCode) {
    if (scope === "daily" ? !remainingDates!.includes(yesterday) : remainingDates!.length === 0) return { ...result, status: "imported" };
    rangeFailureCode = scope === "daily" ? "JD_PRODUCTS_AUTOIMPORT_YESTERDAY_MISSING" : "JD_PRODUCTS_AUTOIMPORT_HISTORY_GAP_REMAINING";
  }
  const filledSome = remainingDates !== null && remainingDates.length < missingDates.length;
  if (scope === "history" && filledSome && !rangeNeedsHuman) return { ...result, status: "partial", errorClass: rangeFailureCode };
  return { ...result, status: "failed", errorClass: rangeFailureCode, needsHuman: rangeNeedsHuman };
}

/**
 * Runs one claimed jd_products task end to end (方案.md §3):
 *
 * 1. For `product_master`: one subprocess invocation, validated, done.
 * 2. For `sku_daily`/`spu_daily`: fresh coverage read -> per-range
 *    download+import -> fresh coverage recheck (see runDailySource). The
 *    day's own task only needs yesterday; a `history` task fills older days.
 * 3. Only sources granted by this claim (`task.sources`) are run; a source
 *    already completed by an earlier attempt today is never re-run here
 *    (the backend's own claim never re-offers it).
 * 4. An ordinary failure of one source never stops another: each source is
 *    its own subprocess under its own lock acquisition. A needs_human failure
 *    does stop the attempt, because every further source would sign in, and
 *    possibly submit the password, again. All completed -> finished; some ->
 *    finished (partial, backend derives from per-source reports); none ->
 *    failed.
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

async function runSkuAssetsSource(
  options: RunnerDependencies,
  store: JdStore,
  baseUrl: string,
  attemptDir: string,
  heartbeat: Heartbeat,
  attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  try {
    const res = await withSubprocessHeartbeat(heartbeat, () =>
      (options.runSkuAssets ?? runJdNativeSkuAssetsExportAndImport)({
        store,
        baseUrl,
        artifactDir: path.join(attemptDir, "sku-assets"),
        request: options.request ?? fetch,
        onProgress: heartbeat,
      }),
    );
    return {
      status: res.status,
      stage: "sku_assets",
      rowCount: res.rowCount,
      batchId: res.batchId,
    };
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const msg = error instanceof Error ? error.message : String(error);
    if (stderrIndicatesLockBusy(msg) && !attemptHasProgress()) throw new LockBusyAbandon();
    const needsHuman = stderrNeedsHuman(msg) || /LOGIN_REQUIRED|LOGIN_MANUAL_ACTION|IDENTITY_MISMATCH/i.test(msg);
    return {
      status: "failed",
      stage: "sku_assets",
      errorClass: needsHuman ? "JD_PRODUCTS_LOGIN_MANUAL_ACTION" : failureCode("JD_PRODUCTS", "SKU_ASSETS", msg),
      rowCount: 0,
      needsHuman,
    };
  }
}

async function runShopInsightSource(
  options: RunnerDependencies,
  store: JdStore,
  kind: JdszShopInsightKind,
  scope: AutoimportTaskScope,
  baseUrl: string,
  heartbeat: Heartbeat,
  now: Date,
  attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  const window = jdDailyGapWindow(now, kind === "rank_locate" ? jdLongHistoryLookbackDays : jdDailyGapLookbackDays);
  const yesterday = window.endDate;
  const olderThanYesterday = (dates: readonly string[]) => dates.filter((date) => date !== yesterday);
  const readMissing = async () => (await (options.readShopInsightCoverage ?? readJdszShopInsightCoverage)({
    baseUrl,
    store,
    kind,
    startDate: window.startDate,
    endDate: window.endDate,
    request: options.request ?? fetch,
  })).missingDates;
  let missingDates: string[];
  try {
    missingDates = await readMissing();
  } catch {
    return { status: "failed", stage: kind, errorClass: "JD_PRODUCTS_AUTOIMPORT_COVERAGE_UNAVAILABLE", rowCount: 0 };
  }
  const wantedDates = scope === "history" ? missingDates.slice(-7) : missingDates.filter((d) => d === yesterday);
  if (wantedDates.length === 0) {
    return { status: "duplicate", stage: "no_gap", rowCount: 0, historyMissingDates: olderThanYesterday(missingDates) };
  }
  try {
    const res = await withSubprocessHeartbeat(heartbeat, () =>
      (options.runShopInsight ?? runJdszShopInsightExportAndImport)({
        store,
        kind,
        dates: wantedDates,
        baseUrl,
        request: options.request ?? fetch,
      }),
    );
    let remaining = missingDates.filter((d) => !wantedDates.includes(d));
    try {
      remaining = await readMissing();
    } catch {
      /* keep computed remaining */
    }
    const stillMissingOlder = olderThanYesterday(remaining);
    if (scope === "history" && remaining.length > 0 && remaining.length < missingDates.length) {
      return { status: "partial", stage: kind, rowCount: res.rowCount, batchId: res.batchId, historyMissingDates: stillMissingOlder };
    }
    return { status: res.status, stage: kind, rowCount: res.rowCount, batchId: res.batchId, historyMissingDates: stillMissingOlder };
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const msg = error instanceof Error ? error.message : String(error);
    // 商智 has not published these dates yet (validEndDay): not a failure. The days stay missing
    // and a later backfill fetches them, so the daily task is not held partial for data JD lacks.
    if (msg.includes(JDSZ_NOT_READY_MARKER)) {
      return { status: "duplicate", stage: "not_ready", rowCount: 0, historyMissingDates: olderThanYesterday(missingDates) };
    }
    if (stderrIndicatesLockBusy(msg) && !attemptHasProgress()) throw new LockBusyAbandon();
    const needsHuman = stderrNeedsHuman(msg) || /LOGIN_REQUIRED|IDENTITY_MISMATCH/i.test(msg);
    if (!needsHuman && !stderrIndicatesLockBusy(msg) && askedOnlyOldDays(scope, wantedDates, now)) {
      return {
        status: "duplicate", stage: OLD_DAYS_UNAVAILABLE_STAGE, errorClass: failureCode("JD_PRODUCTS", kind.toUpperCase(), msg), rowCount: 0,
        historyMissingDates: olderThanYesterday(missingDates),
      };
    }
    return {
      status: "failed",
      stage: kind,
      errorClass: needsHuman ? "JD_PRODUCTS_LOGIN_MANUAL_ACTION" : failureCode("JD_PRODUCTS", kind.toUpperCase(), msg),
      rowCount: 0,
      needsHuman,
    };
  }
}

/** Stages that close a source for the day although days are still missing; the backend
 * (autoimport.py CLOSED_FOR_TODAY_STAGES) and the page labels use the same names. */
const HISTORY_DAILY_QUOTA_STAGE = "history_daily_quota";
const THROTTLED_STAGE = "throttled";
const NO_PERMISSION_STAGE = "no_permission";
const OLD_DAYS_UNAVAILABLE_STAGE = "old_days_unavailable";

type GapFillLimits = {
  historyDaysPerAttempt?: number;
  /** One successful backfill per store and day; the remaining days wait for tomorrow. */
  historyOncePerDay?: boolean;
  /** On daily (`schedule`) runs, execute a rolling refresh even when yesterday already has rows in DB. */
  refreshRollingWindowOnDaily?: boolean;
  /** Matches the platform's own rate-limit answer: no further request today. */
  throttled?: RegExp;
  /** Matches a missing account permission: only the shop's main account can grant it, so retrying
   * today is pointless and it is not a login problem. */
  noPermission?: RegExp;
};

/** The day-gap loop shared by the daily 商智/客服 sources: read the 90-day coverage, fetch yesterday
 * (daily) or the latest 7 gap days (history), read the coverage again. Same contract as
 * `runShopInsightSource`, which keeps its own copy because it predates this helper. */
async function runGapFilledSource(
  stage: string,
  failureStep: string,
  scope: AutoimportTaskScope,
  heartbeat: Heartbeat,
  now: Date,
  attemptHasProgress: () => boolean,
  readCoverage: (window: { startDate: string; endDate: string }) => Promise<{ coveredDates?: readonly string[]; missingDates: string[] }>,
  runExport: (dates: string[]) => Promise<{ status: "imported" | "duplicate"; batchId: string; rowCount: number }>,
  limits: GapFillLimits = {},
): Promise<SourceOutcome> {
  const window = jdDailyGapWindow(now, jdLongHistoryLookbackDays);
  const yesterday = window.endDate;
  const olderThanYesterday = (dates: readonly string[]) => dates.filter((date) => date !== yesterday);
  let missingDates: string[];
  let coveredDates: readonly string[] = [];
  try {
    const cov = await readCoverage(window);
    missingDates = cov.missingDates;
    coveredDates = cov.coveredDates ?? [];
  } catch {
    return { status: "failed", stage, errorClass: "JD_PRODUCTS_AUTOIMPORT_COVERAGE_UNAVAILABLE", rowCount: 0 };
  }
  let wantedDates = scope === "history"
    ? missingDates.slice(-(limits.historyDaysPerAttempt ?? 7))
    : missingDates.filter((d) => d === yesterday);
  if (wantedDates.length === 0 && scope === "daily" && limits.refreshRollingWindowOnDaily && coveredDates.includes(yesterday)) {
    wantedDates = [yesterday];
  }
  if (wantedDates.length === 0) {
    return { status: "duplicate", stage: "no_gap", rowCount: 0, historyMissingDates: olderThanYesterday(missingDates) };
  }
  try {
    const res = await withSubprocessHeartbeat(heartbeat, () => runExport(wantedDates));
    let remaining = missingDates.filter((d) => !wantedDates.includes(d));
    try {
      remaining = (await readCoverage(window)).missingDates;
    } catch {
      /* keep computed remaining */
    }
    const stillMissingOlder = olderThanYesterday(remaining);
    if (scope === "history" && limits.historyOncePerDay && remaining.length > 0) {
      return { status: res.status, stage: HISTORY_DAILY_QUOTA_STAGE, rowCount: res.rowCount, batchId: res.batchId, historyMissingDates: stillMissingOlder };
    }
    if (scope === "history" && remaining.length > 0 && remaining.length < missingDates.length) {
      return { status: "partial", stage, rowCount: res.rowCount, batchId: res.batchId, historyMissingDates: stillMissingOlder };
    }
    return { status: res.status, stage, rowCount: res.rowCount, batchId: res.batchId, historyMissingDates: stillMissingOlder };
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const msg = error instanceof Error ? error.message : String(error);
    // 商智 has not published these dates yet (validEndDay): not a failure. The days stay missing
    // and a later backfill fetches them, so the daily task is not held partial for data JD lacks.
    if (msg.includes(JDSZ_NOT_READY_MARKER)) {
      return { status: "duplicate", stage: "not_ready", rowCount: 0, historyMissingDates: olderThanYesterday(missingDates) };
    }
    if (stderrIndicatesLockBusy(msg) && !attemptHasProgress()) throw new LockBusyAbandon();
    const closedStage = limits.throttled?.test(msg) ? THROTTLED_STAGE : limits.noPermission?.test(msg) ? NO_PERMISSION_STAGE : null;
    if (closedStage) {
      // Closed for today without data; the code stays in the attempt record. Such a daily task
      // lists no older days, so today's backfill leaves this source out; tomorrow's task lists them again.
      return {
        status: "duplicate", stage: closedStage, errorClass: failureCode("JD_PRODUCTS", failureStep, msg), rowCount: 0,
        historyMissingDates: scope === "history" ? olderThanYesterday(missingDates) : [],
      };
    }
    const needsHuman = stderrNeedsHuman(msg) || /LOGIN_REQUIRED|IDENTITY_MISMATCH/i.test(msg);
    if (!needsHuman && !stderrIndicatesLockBusy(msg) && askedOnlyOldDays(scope, wantedDates, now)) {
      return {
        status: "duplicate", stage: OLD_DAYS_UNAVAILABLE_STAGE, errorClass: failureCode("JD_PRODUCTS", failureStep, msg), rowCount: 0,
        historyMissingDates: olderThanYesterday(missingDates),
      };
    }
    return {
      status: "failed",
      stage,
      errorClass: needsHuman ? "JD_PRODUCTS_LOGIN_MANUAL_ACTION" : failureCode("JD_PRODUCTS", failureStep, msg),
      rowCount: 0,
      needsHuman,
    };
  }
}

export const CS_MANAGER_HISTORY_DAYS_PER_ATTEMPT = 7;

async function runCsManagerSource(
  options: RunnerDependencies,
  store: JdStore,
  scope: AutoimportTaskScope,
  baseUrl: string,
  heartbeat: Heartbeat,
  now: Date,
  attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  return runGapFilledSource(
    "cs_manager", "CS_MANAGER", scope, heartbeat, now, attemptHasProgress,
    (window) => (options.readCsManagerCoverage ?? readJdCsManagerCoverage)({
      baseUrl, store, startDate: window.startDate, endDate: window.endDate, request: options.request ?? fetch,
    }),
    (dates) => (options.runCsManager ?? runJdCsManagerExportAndImport)({
      store,
      dates,
      baseUrl,
      request: options.request ?? fetch,
      noZeroBefore: jdDailyGapWindow(now).startDate,
      now,
      rollingRefresh: scope === "daily",
    }),
    // One export covers the whole round. Still one backfill per store and day, out of caution: JD
    // has refused these pages before. Daily scheduled first run always executes one 7-day rolling
    // refresh even when yesterday already had rows, catching 7-day price/order revisions.
    {
      historyDaysPerAttempt: CS_MANAGER_HISTORY_DAYS_PER_ATTEMPT,
      historyOncePerDay: true,
      refreshRollingWindowOnDaily: true,
      throttled: /\bJD_CS_MANAGER_[A-Z]+_HTTP_(?:403|429)\b/,
      noPermission: /\bJD_CS_MANAGER_ORDERS_NO_PERMISSION\b/,
    },
  );
}

async function runRankLocateSource(
  options: RunnerDependencies,
  store: JdStore,
  scope: AutoimportTaskScope,
  baseUrl: string,
  heartbeat: Heartbeat,
  now: Date,
  attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  // Same session, same coverage rule and same injection points as the other 商智 shop insights.
  return runShopInsightSource(options, store, "rank_locate", scope, baseUrl, heartbeat, now, attemptHasProgress);
}

async function runHotKeywordsSource(
  options: RunnerDependencies,
  store: JdStore,
  scope: AutoimportTaskScope,
  baseUrl: string,
  heartbeat: Heartbeat,
  now: Date,
  attemptHasProgress: () => boolean,
): Promise<SourceOutcome> {
  // Hot keywords are an industry (market) view: only the market-ranking account collects them.
  let marketStoreKey: string;
  try {
    marketStoreKey = (await readJdMarketAccountConfig(options.root)).storeKey;
  } catch {
    return { status: "failed", stage: "hot_keywords", errorClass: "JD_PRODUCTS_HOT_KEYWORDS_CONFIG_INVALID", rowCount: 0 };
  }
  if (store.storeKey !== marketStoreKey) {
    return { status: "failed", stage: "hot_keywords", errorClass: "JD_PRODUCTS_HOT_KEYWORDS_STORE_NOT_MARKET_ACCOUNT", rowCount: 0 };
  }
  return runGapFilledSource(
    "hot_keywords", "HOT_KEYWORDS", scope, heartbeat, now, attemptHasProgress,
    (window) => (options.readHotKeywordsCoverage ?? readJdszHotKeywordsCoverage)({
      baseUrl, store, startDate: window.startDate, endDate: window.endDate, request: options.request ?? fetch,
    }),
    (dates) => (options.runHotKeywords ?? runJdszHotKeywordsExportAndImport)({
      store, dates, baseUrl, request: options.request ?? fetch, root: options.root,
    }),
  );
}

async function runJdProductsAutoimportTaskUnguarded(task: JdProductsAutoimportTask, options: RunnerDependencies) {
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const store = options.store ?? await getJdStore(task.accountKey);
  if (store.storeKey !== task.accountKey) throw new Error("京东商品自动导入任务店铺与受控账号不一致");
  const now = options.now ?? new Date();
  const scope = task.scope ?? "daily";
  const attemptDir = attemptDirectory(options.root, task);

  // Heartbeat before the first source's own work starts (and thus before the
  // shared Chromium lock is ever attempted for it) -- each source below also
  // heartbeats again immediately before its own subprocess (withSubprocessHeartbeat),
  // so this leading call only matters for whatever a coverage read takes before that.
  await options.heartbeat();

  let anySucceeded = false;
  // 反审 阻断6: "本次 attempt 已有来源进展" for the lock-busy abandon-vs-
  // ordinary-failure decision must mean real work actually happened this
  // attempt (an imported/duplicate outcome backed by a real batch id from a
  // real subprocess call) -- a `duplicate`/`no_gap` outcome (no subprocess
  // ever started, nothing to import) must not count as progress, or a
  // product_master source that happened to run before a lock-busy sku_daily
  // would wrongly turn an abandon into an ordinary failure even though the
  // shared lock was never actually used by anything this attempt did.
  let anyRealProgress = false;
  let firstErrorClass: string | undefined;
  let needsHumanErrorClass: string | undefined;
  for (const source of task.sources) {
    if (needsHumanErrorClass) {
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: "skipped_needs_human", errorClass: needsHumanErrorClass, rowCount: 0,
      });
      continue;
    }
    let outcome: SourceOutcome;
    try {
      if (source === "product_master") {
        outcome = await runProductMaster(options, store, baseUrl, attemptDir, options.heartbeat, () => anyRealProgress);
      } else if (source === "sku_assets") {
        outcome = await runSkuAssetsSource(options, store, baseUrl, attemptDir, options.heartbeat, () => anyRealProgress);
      } else if (source === "sku_daily" || source === "spu_daily") {
        outcome = await runDailySource(options, store, source === "sku_daily" ? "sku" : "spu", source, scope, baseUrl, attemptDir, options.heartbeat, now, () => anyRealProgress);
      } else if (source === "cs_manager") {
        outcome = await runCsManagerSource(options, store, scope, baseUrl, options.heartbeat, now, () => anyRealProgress);
      } else if (source === "rank_locate") {
        outcome = await runRankLocateSource(options, store, scope, baseUrl, options.heartbeat, now, () => anyRealProgress);
      } else if (source === "hot_keywords") {
        outcome = await runHotKeywordsSource(options, store, scope, baseUrl, options.heartbeat, now, () => anyRealProgress);
      } else {
        outcome = await runShopInsightSource(options, store, source, scope, baseUrl, options.heartbeat, now, () => anyRealProgress);
      }
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      // `runProductMaster`/`runDailySource` only ever throw `LockBusyAbandon`
      // once they have already confirmed (via the `attemptHasProgress`
      // callback passed in above) that no source in this attempt has made
      // real progress yet -- so by construction `anyRealProgress` is still
      // false here; propagate straight out to runJdProductsAutoimportTask's
      // own catch, which reports `abandon reason=lock_busy` (方案.md §3 item
      // 4). A later source never gets the chance to run once this fires.
      throw error;
    }
    if (outcome.status === "failed") {
      firstErrorClass ??= outcome.errorClass ?? failureCode(codeChain, "TASK", undefined);
      // The remaining sources are skipped at the top of the loop, and the
      // attempt reports needs_human, so nothing retries until a person acts.
      if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
        stage: outcome.stage, errorClass: outcome.errorClass, rowCount: outcome.rowCount,
        ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
        ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
      });
    } else {
      anySucceeded = true;
      if (outcome.stage !== "no_gap") anyRealProgress = true;
      await options.report({
        kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: outcome.status,
        stage: outcome.stage, rowCount: outcome.rowCount, ...(outcome.errorClass ? { errorClass: outcome.errorClass } : {}),
        ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
        ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
      });
    }
  }

  const anyFailed = firstErrorClass !== undefined;
  const outcome: FinalOutcome = needsHumanErrorClass ? "needs_human" : !anyFailed ? "finished" : anySucceeded ? "finished" : "failed";
  const finalErrorClass = needsHumanErrorClass ?? firstErrorClass;
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(finalErrorClass ? { errorClass: finalErrorClass } : {}) });
  return { outcome, ...(finalErrorClass ? { errorClass: finalErrorClass } : {}), importedSources: anySucceeded, failedSources: anyFailed };
}
