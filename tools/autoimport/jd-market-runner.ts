import { createHash } from "node:crypto";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import type { Page } from "playwright-core";

import { connectPlaywrightBrowser } from "../../lib/jackyun/playwright-client";
import { closeChromeBrowser, launchDedicatedChrome, waitForChrome } from "../../lib/jackyun/cdp-client";
import { getJdStore, type JdStore } from "../../lib/jd/store-registry";
import { withJdChromiumRunLock, isJdChromiumRunLockBusyError } from "../../lib/jd/chromium-run-lock";
import { ensureJdStoreAuthenticatedSession, JdLoginGateError } from "../jd-saved-login";
import { fillMissingImagesOnOpenPage } from "../../lib/market/jd-image-fill";
import {
  assertStoreIdentity,
  dismissRankingNotice,
  downloadRankingWorkbook,
  fillMissingImagesBestEffort,
  importRankingFile,
  installRequestCapture,
  inspectSignedChunk,
  isJdMarketRankingPageUrl,
  jdMarketRankingPageUrl,
  loadJdMarketDailyConfig,
  normalizeBaseUrl,
  readCoverage,
  selectRankingIdentity,
  shanghaiYesterday,
  type JdMarketDailyCategoryConfig,
  type JdMarketDailyChunk,
  type JdMarketDailyConfig,
} from "../jd-market-ranking-daily";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only business
 * requests (no body) to the claimed worker thread. The scheduler therefore passes the
 * claimed task's identity through these headers rather than a JSON body, the same shape
 * `tools/autoimport/jd-logistics-runner.ts`/`jd-promotion-runner.ts` use for their chains. */
export const jdMarketAutoimportRoute = "/jd-market/autoimport-run";
export const jdMarketAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jdMarketAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jdMarketAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jdMarketAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jdMarketAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jdMarketAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jdMarketAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
export const jdMarketAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";

/**
 * 方案.md (jd-market-task-queue-20261204) §1/§3: sources = the 7 configured
 * categories. `backend/workflow/autoimport.py`'s `SOURCE_RE` only allows
 * `[a-z_]` (no hyphen), but `config/jd-market-ranking-daily.json`'s category
 * keys use hyphens (e.g. `commercial-water-purifier`) to match the existing
 * n8n/legacy code's own category key convention
 * (`validateJdMarketDailyConfig`'s `^[a-z0-9-]{1,80}$`). Rather than relax the
 * backend's source-key regex (shared across every chain) or rename the
 * config's category keys (touching the legacy n8n path this migration must
 * leave untouched), this runner maps each category key to its underscored
 * source-name form (hyphen -> underscore) purely at this boundary, and maps
 * back when looking up the configured category for a claimed source. The two
 * sets are asserted 1:1 at config-load time (`categorySourceMap`) so a future
 * category rename that breaks the mapping fails loudly at startup instead of
 * silently losing or misrouting a category.
 */
export function categoryKeyToSource(categoryKey: string) {
  return categoryKey.replaceAll("-", "_");
}

export function categorySourceMap(config: Pick<JdMarketDailyConfig, "categories">) {
  const sources = config.categories.map((category) => categoryKeyToSource(category.key));
  if (sources.length !== config.categories.length || new Set(sources).size !== sources.length
    || sources.some((source) => !/^[a-z_]{1,64}$/.test(source))) {
    throw new Error("京东市场榜单类目键到自动导入来源键的映射无效或不是一一对应");
  }
  return new Map(config.categories.map((category) => [categoryKeyToSource(category.key), category] as const));
}

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
}

export type JdMarketAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: string[];
  completedSources: string[];
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. Unlike jd-logistics/jd-promotion, the
 * valid source set depends on the runtime config (7 category keys mapped through
 * categoryKeyToSource), so it is passed in rather than hardcoded. */
export function parseJdMarketAutoimportTaskHeaders(
  headers: Record<string, string | string[] | undefined>,
  validSources: readonly string[],
): JdMarketAutoimportTask | null {
  const logicalRunId = headerString(headers[jdMarketAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jdMarketAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jdMarketAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jdMarketAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[jdMarketAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jdMarketAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jdMarketAutoimportSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "jd_market" || !accountKey
    || !planDate || !validDate(planDate) || typeof rawSources !== "string") return null;
  const sources = rawSources.split(",");
  if (!sources.length || sources.length > validSources.length || new Set(sources).size !== sources.length
    || sources.some((source) => !validSources.includes(source))) return null;
  const rawCompletedSources = headers[jdMarketAutoimportCompletedSourcesHeader];
  const completedSources = rawCompletedSources === undefined || rawCompletedSources === "" ? [] : typeof rawCompletedSources === "string" ? rawCompletedSources.split(",") : null;
  if (completedSources === null || completedSources.length > validSources.length || new Set(completedSources).size !== completedSources.length
    || completedSources.some((source) => !validSources.includes(source))
    || completedSources.some((source) => sources.includes(source))) return null;
  return { logicalRunId, attemptId, ruleKey, chain, accountKey, planDate, sources, completedSources };
}

export type SourceReportStatus = "imported" | "duplicate" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: string; status: SourceReportStatus;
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
 * The task stops immediately with no further `report` calls at all -- including
 * no final report -- mirroring jd-logistics-runner's/jd-promotion-runner's
 * AttemptNotCurrent. */
export class AttemptNotCurrent extends Error {
  constructor() { super("JD_MARKET_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

/** Thrown internally when the shared Chromium lock could not be taken and
 * nothing has imported/failed/reported yet this attempt -- caught by the
 * top-level runner and turned into a `kind=abandon` report, never a `final`. */
class LockBusyAbandon extends Error {
  constructor() { super("JD_MARKET_AUTOIMPORT_LOCK_BUSY"); }
}

export type CategoryWork = { source: string; category: JdMarketDailyCategoryConfig; missingDates: string[] };
export type CategoryOutcome = { status: "imported" | "failed"; stage: string; errorClass?: string; rawFileSha256?: string; rowCount: number; batchId?: string };

/** Session-level needs_human: the whole login/verification/store-identity
 * state the shared Chromium profile is in is suspect, so every remaining
 * category/date would almost certainly hit the exact same wall (方案.md §3
 * item 5 "安全验证、验证码、店铺身份不一致、登录失败 → 需人工，不自动重试").
 *
 * Deliberately narrow (反审 阻断2): every real throw site in
 * `ensureJdStoreAuthenticatedSession` (tools/jd-saved-login.ts) raises
 * `JdLoginGateError`, caught here by `instanceof` rather than by re-matching
 * its message text. `assertStoreIdentity` (via `assertJdProductDetailStore
 * Identity`, lib/jd/product-detail-store-identity.ts) raises a plain `Error`
 * only for an actual identity mismatch ("京东商智店铺身份不一致：预期...")
 * -- matched by that exact phrase, NOT by the broader "店铺身份" substring,
 * because `parseJdProductDetailStoreIdentity` raises a *different* plain
 * Error ("店铺身份链接应唯一可见，实际识别 N 个") when the identity link
 * simply hasn't rendered yet (a timing issue, not a wrong store) -- that one
 * must fall through to ordinary failure and retry, not needs_human. A bare
 * "|登录" alternative is also deliberately excluded: it would have wrongly
 * caught ordinary page/navigation failures whose message merely contains
 * the word "登录" ("登录后目标页面导航失败：HTTP 502", "登录后未回到唯一受控
 * 榜单地址") without any actual login/verification problem. */
export function sessionNeedsHuman(error: unknown) {
  if (error instanceof JdLoginGateError) return true;
  return error instanceof Error && /安全验证|验证码|人机验证|滑块验证|访问验证|登录身份不一致|京东商智店铺身份不一致/.test(error.message);
}

/** Browser-level failure: the shared Chromium/page itself is gone or
 * unusable (closed, crashed, disconnected) -- continuing to the next
 * category would just repeat the same failure for every remaining category,
 * wasting the retry budget on something no per-category retry can fix.
 * Deliberately narrow (closed/crashed/disconnected target only, not "any
 * Playwright error"): an ordinary page-level business failure (missing
 * control, date not open, empty data, timeout) must still only fail its own
 * category and continue, per 方案.md §3 item 5's list of ordinary failures.
 * Matches Playwright's real text ("Target page, context or browser has been
 * closed", "Target crashed", "Browser has disconnected"). */
export function browserLevelFailure(error: unknown) {
  return error instanceof Error && /has been closed|Browser has disconnected|Target crashed|Target closed/i.test(error.message);
}

/** 反审 应修6: subdivides the ordinary-failure codes the legacy n8n path's
 * own throw sites already distinguish, so a failed source's errorClass is
 * diagnosable from the task row alone without reading a log. Every branch
 * here still reports as an ordinary (retryable) failure -- none of these
 * change needs_human/browser-level classification, which is decided earlier
 * by sessionNeedsHuman/browserLevelFailure before this function is reached. */
export function errorCode(error: unknown) {
  if (error instanceof Error && /^JD_MARKET_[A-Z_]+$/.test(error.message)) return error.message;
  const message = error instanceof Error ? error.message : String(error);
  if (/尚未开放/.test(message)) return "JD_MARKET_DATE_NOT_OPEN";
  if (/暂无数据/.test(message)) return "JD_MARKET_NO_DATA";
  if (/超时|timeout/i.test(message)) return "JD_MARKET_DOWNLOAD_TIMEOUT";
  if (/不唯一|契约已变化|身份不一致/.test(message)) return "JD_MARKET_PAGE_CONTRACT_CHANGED";
  return "JD_MARKET_AUTOIMPORT_FAILED";
}

/** First 300 chars of the raw error message, newlines collapsed -- appended
 * to every failure log line so a stuck category is diagnosable from the
 * helper's own stdout without reproducing it (反审 应修6 "可排查性"). */
function errorMessage(error: unknown) {
  return (error instanceof Error ? error.message : String(error)).replace(/\s+/g, " ").slice(0, 300);
}

/** Any exception that escapes the per-category loop below -- a config/store
 * problem before any category starts, a programming/contract error, or any
 * other exception not already caught per-category -- must still produce a
 * final report before propagating, so a crash never leaves the backend's
 * attempt stuck `running` until the 15-minute heartbeat-stale reclaim.
 * `AttemptNotCurrent` is the one exception that must NOT be reported at all
 * (this attempt has already been superseded). `LockBusyAbandon` is handled
 * separately by the caller (`runJdMarketAutoimportTask`) before this
 * function is ever invoked for it. Mirrors jd-logistics-runner's/jd-
 * promotion-runner's reportRunnerFailure. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: JdMarketAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  // LockBusyAbandon is handled by runJdMarketAutoimportTask's own catch
  // before this function is ever called for it (it returns `abandoned`
  // instead of rethrowing) -- this function only ever sees ordinary
  // failures and needs_human here.
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: sessionNeedsHuman(error) ? "needs_human" : "failed",
      errorClass: sessionNeedsHuman(error) ? "JD_MARKET_LOGIN_MANUAL_ACTION" : errorCode(error),
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

/** Everything one claimed attempt needs once at least one category has a gap:
 * open exactly one Chromium session under the shared lock, run every
 * category in `work` through it, and return each category's outcome plus the
 * best-effort image-fill result. Factored out as its own injectable function
 * (default implementation: `defaultJdMarketSession`) so unit tests can
 * exercise the whole claim/report/error-classification state machine with a
 * fake session that never launches a browser -- the same shape
 * jd-promotion-runner.ts's `exporter` injection uses for the same reason. */
export type RunnerSession = (input: {
  store: JdStore;
  config: JdMarketDailyConfig;
  baseUrl: string;
  runDirectory: string;
  work: CategoryWork[];
  endDate: string;
  request?: typeof fetch;
  /** Heartbeats before each date; throws AttemptNotCurrent on 409, which must
   * propagate out of the session with no report at all. */
  heartbeat: Heartbeat;
  /** Heartbeats again (best-effort) during the post-import image fill. */
  imageHeartbeat: Heartbeat;
  fillImages?: typeof fillMissingImagesOnOpenPage;
  download?: RunnerDownload;
  log: (source: string, stage: string, errorClass: string, message: string) => void;
}) => Promise<{
  outcomesBySource: Map<string, CategoryOutcome>;
  haltReason?: { kind: "human" | "browser"; errorClass: string };
  imageFill?: Awaited<ReturnType<typeof fillMissingImagesBestEffort>>;
}>;

type RunnerDownload = (
  page: Page,
  identity: Awaited<ReturnType<typeof selectRankingIdentity>>,
  target: JdMarketDailyCategoryConfig,
  chunk: JdMarketDailyChunk,
  runDirectory: string,
) => Promise<{ filePath: string; bytes: Uint8Array }>;

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: JdStore;
  config?: JdMarketDailyConfig;
  /** Injected for tests: the default implementation launches a real Chromium session. */
  session?: RunnerSession;
  /** Forwarded to the default session only; ignored when `session` is injected. */
  download?: RunnerDownload;
  fillImages?: typeof fillMissingImagesOnOpenPage;
  report: Reporter; heartbeat: Heartbeat;
};

function runDirectoryFor(root: string, task: Pick<JdMarketAutoimportTask, "logicalRunId">) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._-]{1,96}$/.test(task.logicalRunId)) {
    throw new Error("JD_MARKET_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  return path.join(root, "outputs", "autoimport", "jd-market", task.logicalRunId);
}

/**
 * Runs one claimed jd_market task end to end (方案.md §3/§4):
 *
 * 1. For every claimed source (category), reads its coverage gap from
 *    `config.earliestDate` to 上海昨天 with no cap (方案.md §1 "单轮缺口上限
 *    不设上限").
 * 2. If every claimed category has no gap at all, reports each source
 *    `duplicate`/`no_gap` and finishes without ever starting Chromium.
 * 3. Otherwise runs `options.session` (default: `defaultJdMarketSession`),
 *    which opens exactly one Chromium session under the shared
 *    `market-ranking` lock, does the same login/store-identity/notice-
 *    dismiss steps `runJdMarketDailyPlan` does, then for each category with
 *    a gap: selects the category once, downloads+imports each missing date
 *    one at a time (heartbeat before each date), re-checks that category's
 *    own coverage once all its dates are attempted, and records exactly one
 *    outcome for that category, then runs a best-effort image fill with its
 *    own 60-second heartbeat ticker (never changes any source's status).
 * 4. A session-level needs_human error stops every remaining category
 *    immediately (未尝试的来源不报); a browser-level failure (Chromium/page
 *    gone) does the same, since no further category could succeed either.
 *    Any other per-category error only fails that category and the loop
 *    continues to the next one.
 * 5. Occupying the Chromium lock with no progress yet (no source reported)
 *    is reported as `abandon reason=lock_busy`, not a failure.
 */
export async function runJdMarketAutoimportTask(task: JdMarketAutoimportTask, options: RunnerDependencies) {
  try {
    return await runJdMarketAutoimportTaskUnguarded(task, options);
  } catch (error) {
    if (error instanceof LockBusyAbandon) {
      await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
      return { outcome: "abandoned" as const, reason: "lock_busy" as const };
    }
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runJdMarketAutoimportTaskUnguarded(task: JdMarketAutoimportTask, options: RunnerDependencies) {
  const baseUrl = normalizeBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const config = options.config ?? await loadJdMarketDailyConfig();
  if (config.storeKey !== task.accountKey) throw new Error("京东市场榜单自动导入任务店铺与受控账号不一致");
  const categoriesBySource = categorySourceMap(config);
  const store = options.store ?? await getJdStore(task.accountKey);
  if (store.storeKey !== task.accountKey) throw new Error("京东市场榜单自动导入任务店铺与受控账号不一致");
  const now = options.now ?? new Date();
  const endDate = shanghaiYesterday(now);
  const runDirectory = runDirectoryFor(options.root, task);

  const work: CategoryWork[] = [];
  for (const source of task.sources) {
    const category = categoriesBySource.get(source);
    if (!category) throw new Error(`京东市场榜单受控类目不存在：${source}`);
    const coverage = await readCoverage(baseUrl, config, category, config.earliestDate, endDate, options.request);
    work.push({ source, category, missingDates: coverage.missingDates });
  }

  if (work.every((item) => item.missingDates.length === 0)) {
    // No gap anywhere -> every source reports duplicate/no_gap, Chromium never starts.
    for (const item of work) {
      await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: item.source, status: "duplicate", stage: "no_gap" });
    }
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "finished" });
    return { outcome: "finished" as const, importedSources: [], failedSources: [] };
  }

  // Up to 7 coverage reads can take minutes; refresh the heartbeat before
  // lock acquisition, Chromium launch and login.
  await options.heartbeat();
  await mkdir(runDirectory, { recursive: true });

  let imageFillHeartbeatAttemptNotCurrent = false;
  let outcomesBySource: Map<string, CategoryOutcome>;
  let haltReason: { kind: "human" | "browser"; errorClass: string } | undefined;
  let imageFillResult: Awaited<ReturnType<typeof fillMissingImagesBestEffort>> | undefined;

  try {
    const sessionResult = await withJdChromiumRunLock("market-ranking", () => (options.session ?? defaultJdMarketSession)({
      store, config, baseUrl, runDirectory, work, endDate, request: options.request,
      heartbeat: options.heartbeat,
      imageHeartbeat: async () => {
        try { await options.heartbeat(); }
        catch (error) {
          if (error instanceof AttemptNotCurrent) { imageFillHeartbeatAttemptNotCurrent = true; return; }
          throw error;
        }
      },
      fillImages: options.fillImages, download: options.download,
      log: (source, stage, errorClass, message) => console.error(`[autoimport] source failed logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} source=${source} stage=${stage} errorClass=${errorClass} message=${message}`),
    }));
    outcomesBySource = sessionResult.outcomesBySource;
    haltReason = sessionResult.haltReason;
    imageFillResult = sessionResult.imageFill;
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    if (isJdChromiumRunLockBusyError(error)) throw new LockBusyAbandon();
    throw error;
  }

  // Report every source that was actually attempted/decided; a source left
  // untouched because haltReason fired before its own turn is never reported
  // at all (方案.md §3 item 5 "未尝试的来源不报").
  for (const item of work) {
    const outcome = outcomesBySource.get(item.source);
    if (!outcome) continue;
    await options.report({
      kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: item.source,
      status: outcome.status === "imported" ? (item.missingDates.length === 0 ? "duplicate" : "imported") : "failed",
      stage: outcome.stage, ...(outcome.errorClass ? { errorClass: outcome.errorClass } : {}),
      ...(outcome.rawFileSha256 ? { rawFileSha256: outcome.rawFileSha256 } : {}), rowCount: outcome.rowCount,
      ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
    });
  }

  const importedSources = work.filter((item) => outcomesBySource.get(item.source)?.status === "imported").map((item) => item.source);
  const failedSources = work.filter((item) => outcomesBySource.get(item.source)?.status === "failed").map((item) => item.source);

  if (haltReason?.kind === "human") {
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: haltReason.errorClass });
    return { outcome: "needs_human" as const, errorClass: haltReason.errorClass, importedSources, failedSources };
  }
  if (haltReason?.kind === "browser") {
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "failed", errorClass: haltReason.errorClass });
    return { outcome: "failed" as const, errorClass: haltReason.errorClass, importedSources, failedSources };
  }
  const outcome: FinalOutcome = failedSources.length === 0 ? "finished" : importedSources.length > 0 ? "finished" : "failed";
  if (!imageFillHeartbeatAttemptNotCurrent) {
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
      ...(failedSources.length > 0 ? { errorClass: "JD_MARKET_AUTOIMPORT_FAILED" } : {}) });
  }
  return { outcome, importedSources, failedSources, imageFill: imageFillResult };
}

/** Real implementation of `RunnerSession`: launches the store's dedicated
 * Chromium profile, logs in, verifies store identity, dismisses the ranking
 * notice, then drives every category in `work` through the actual jdsz page
 * (selectRankingIdentity once per category, downloadRankingWorkbook +
 * inspectSignedChunk + importRankingFile once per missing date), and
 * finally runs a best-effort image fill with its own 60-second heartbeat
 * ticker. Never throws AttemptNotCurrent itself -- it only propagates one
 * thrown by the caller-supplied heartbeat. */
async function defaultJdMarketSession(input: Parameters<RunnerSession>[0]): ReturnType<RunnerSession> {
  const { store, config, baseUrl, runDirectory, work } = input;
  const outcomesBySource = new Map<string, CategoryOutcome>();
  let haltReason: { kind: "human" | "browser"; errorClass: string } | undefined;
  let browser: Awaited<ReturnType<typeof connectPlaywrightBrowser>> | null = null;
  let ownsBrowser = false;
  let imageFill: Awaited<ReturnType<typeof fillMissingImagesBestEffort>> | undefined;
  try {
    const launched = await launchDedicatedChrome({
      executablePath: store.browser.executablePath,
      profileDirectory: store.browser.userDataDir,
      profileName: store.browser.profileName,
      port: store.browser.debugPort, startUrl: "about:blank",
      headless: process.platform === "darwin", visible: false, startMinimized: true,
      keepWindowHidden: true,
    });
    ownsBrowser = Boolean(launched);
    if (!ownsBrowser) throw new Error("京东市场榜单自动导入静默模式拒绝复用未受本次窗口守护控制的 Chromium 实例。");
    await waitForChrome(store.browser.debugPort);
    browser = await connectPlaywrightBrowser(store.browser.debugPort);
    const context = browser.contexts()[0];
    if (!context) throw new Error("京东商品榜单专用 Chromium 没有可用的浏览器上下文。");
    const blankPages = context.pages().filter((candidate) => candidate.url() === "about:blank");
    if (blankPages.length !== 1) throw new Error("京东商品榜单专用 Chromium 本轮空白启动页不唯一。");
    const page = blankPages[0]!;
    await page.evaluate(() => { window.name = "teruisi-jd-market-ranking-autoimport"; });
    // 反审 阻断1: must be installed before the first navigation, same order
    // as the legacy n8n path (tools/jd-market-ranking-daily.ts's
    // runJdMarketDailyPlan, "await installRequestCapture(page);" immediately
    // before its own page.goto) -- downloadRankingWorkbook reads the
    // captured native download request to verify its identity, and without
    // this call that read always misses, failing every real download with
    // "未捕获到京东新版行业榜单原生下载请求".
    await installRequestCapture(page);
    const navigation = await page.goto(jdMarketRankingPageUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
    if (!navigation?.ok()) throw new Error(`京东商品榜单目标页面导航失败：HTTP ${navigation?.status() ?? "unknown"}`);
    await ensureJdStoreAuthenticatedSession(page, store);
    if (!isJdMarketRankingPageUrl(page.url())) {
      const resumedNavigation = await page.goto(jdMarketRankingPageUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
      if (!resumedNavigation?.ok()) throw new Error(`京东商品榜单登录后目标页面导航失败：HTTP ${resumedNavigation?.status() ?? "unknown"}`);
      await ensureJdStoreAuthenticatedSession(page, store);
    }
    if (!isJdMarketRankingPageUrl(page.url())) throw new Error("京东商品榜单登录后未回到唯一受控榜单地址。");
    await assertStoreIdentity(page, store);
    await dismissRankingNotice(page);
    for (const item of work) {
      if (haltReason) break;
      if (item.missingDates.length === 0) {
        outcomesBySource.set(item.source, { status: "imported", stage: "no_gap", rowCount: 0 });
        continue;
      }
      const result = await runOneCategory(page, item, input, haltReason);
      outcomesBySource.set(item.source, result.outcome);
      haltReason = result.haltReason ?? haltReason;
    }
    // 反审 应修4: only best-effort fill images when every category was
    // actually attempted (no halt at all, human or browser) -- a session
    // that stopped early (needs_human or browser-level) left the page/login
    // state suspect or possibly gone, so attempting the fill there would at
    // best waste the remaining time budget and at worst throw into a torn-
    // down page; it never affects any source's own status either way.
    if (!haltReason) {
      let timer: ReturnType<typeof setInterval> | undefined;
      try {
        // 反审 应修3: the ticker callback must never let a rejection escape
        // uncaught (would otherwise crash the whole helper process via
        // unhandledRejection) -- input.imageHeartbeat already swallows
        // AttemptNotCurrent internally, but this still wraps the call in its
        // own .catch as defense-in-depth against any other failure mode.
        timer = setInterval(() => {
          input.imageHeartbeat().catch((error) => {
            console.error(`[autoimport] image-fill heartbeat failed: ${errorMessage(error)}`);
          });
        }, 60_000);
        // 反审 阻断1/应修4: reuses the exact same exported primitive the
        // legacy n8n path calls (tools/jd-market-ranking-daily.ts's own
        // fillMissingImagesBestEffort, which already enforces the 15-minute
        // hard timeout via Promise.race) instead of a separate
        // reimplementation, so the two paths cannot drift on that timeout or
        // on how a fill failure is reported as a warning.
        imageFill = await fillMissingImagesBestEffort(page, { baseUrl, shopId: store.shopId, shopName: store.shopName }, config, { request: input.request, fill: input.fillImages });
      } finally {
        if (timer) clearInterval(timer);
      }
    }
  } finally {
    await browser?.close().catch(() => undefined);
    if (ownsBrowser) await closeChromeBrowser(store.browser.debugPort);
  }
  return { outcomesBySource, haltReason, imageFill };
}

/** Runs one category (select once, then one date at a time) against an
 * already-open, already-authenticated page. Shared by `defaultJdMarketSession`
 * only -- kept separate so the control flow for a single category (identity
 * select failure vs. per-date failure vs. the final coverage recheck) stays
 * readable. */
async function runOneCategory(
  page: Page,
  item: CategoryWork,
  input: Parameters<RunnerSession>[0],
  priorHalt: { kind: "human" | "browser"; errorClass: string } | undefined,
): Promise<{ outcome: CategoryOutcome; haltReason?: { kind: "human" | "browser"; errorClass: string } }> {
  const { store, config, baseUrl, runDirectory, endDate } = input;
  await input.heartbeat(); // throws AttemptNotCurrent on 409; propagates with no report at all.
  let identity: Awaited<ReturnType<typeof selectRankingIdentity>>;
  try {
    await assertStoreIdentity(page, store);
    identity = await selectRankingIdentity(page, item.category);
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const haltReason = sessionNeedsHuman(error) ? { kind: "human" as const, errorClass: "JD_MARKET_LOGIN_MANUAL_ACTION" }
      : browserLevelFailure(error) ? { kind: "browser" as const, errorClass: errorCode(error) }
      : undefined;
    const code = haltReason?.errorClass ?? errorCode(error);
    input.log(item.source, "select_category", code, errorMessage(error));
    return { outcome: { status: "failed", stage: "select_category", errorClass: code, rowCount: 0 }, haltReason };
  }
  let lastRawFileSha256: string | undefined;
  let lastBatchId: string | undefined;
  let rowCount = 0;
  let categoryFailureCode: string | undefined;
  let haltReason = priorHalt;
  for (const date of item.missingDates) {
    if (haltReason) break;
    // 反审 应修8: heartbeat both before and after each date's download+import,
    // not only before -- a single worst-case day (native download, signed
    // inspection, import request) can run close to the 15-minute heartbeat-
    // stale window on its own; the legacy n8n path never faced this because
    // it heartbeats via the n8n execution itself, not a 15-minute backend
    // timeout.
    await input.heartbeat();
    const chunk: JdMarketDailyChunk = { startDate: date, endDate: date, dates: [date] };
    try {
      await assertStoreIdentity(page, store);
      const { filePath, bytes } = await (input.download ?? downloadRankingWorkbook)(page, identity, item.category, chunk, runDirectory);
      chunk.filePath = filePath;
      chunk.fileHash = createHash("sha256").update(bytes).digest("hex");
      chunk.fileSizeBytes = bytes.byteLength;
      const signed = await inspectSignedChunk(runDirectory, config, item.category, chunk);
      const proof = await importRankingFile(baseUrl, config, item.category, chunk, signed.bytes, signed.evidence, input.request);
      lastRawFileSha256 = chunk.fileHash;
      lastBatchId = proof.batchId;
      rowCount += proof.rowCount;
      // The date is already imported: only a 409 (AttemptNotCurrent) may stop
      // here; an ordinary heartbeat hiccup must not mark this date failed.
      try { await input.heartbeat(); } catch (heartbeatError) {
        if (heartbeatError instanceof AttemptNotCurrent) throw heartbeatError;
        console.error(`[autoimport] post-import heartbeat failed: ${errorMessage(heartbeatError)}`);
      }
      // 反审 应修9: same per-import pacing the legacy n8n path applies
      // (tools/jd-market-ranking-daily.ts's runJdMarketDailyPlan, "await
      // identity.frame.waitForTimeout(config.requestDelayMs)").
      await identity.frame.waitForTimeout(config.requestDelayMs);
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      if (sessionNeedsHuman(error)) { haltReason = { kind: "human", errorClass: "JD_MARKET_LOGIN_MANUAL_ACTION" }; categoryFailureCode = haltReason.errorClass; input.log(item.source, date, categoryFailureCode, errorMessage(error)); break; }
      if (browserLevelFailure(error)) { haltReason = { kind: "browser", errorClass: errorCode(error) }; categoryFailureCode = haltReason.errorClass; input.log(item.source, date, categoryFailureCode, errorMessage(error)); break; }
      categoryFailureCode = errorCode(error);
      input.log(item.source, date, categoryFailureCode, errorMessage(error));
    }
  }
  if (haltReason) {
    return {
      outcome: {
        status: "failed", stage: item.missingDates.at(-1) ?? "", errorClass: categoryFailureCode ?? haltReason.errorClass,
        rawFileSha256: lastRawFileSha256, rowCount, batchId: lastBatchId,
      },
      haltReason,
    };
  }
  // Re-check this category's own coverage once every date has been attempted.
  let gapRemaining: boolean;
  try {
    const recheck = await readCoverage(baseUrl, config, item.category, config.earliestDate, endDate, input.request);
    gapRemaining = recheck.missingDates.length > 0;
  } catch {
    gapRemaining = true; // Never treat a failed recheck as confirmed closure.
  }
  if (categoryFailureCode || gapRemaining) {
    return {
      outcome: {
        status: "failed", stage: item.missingDates.at(-1) ?? "", errorClass: categoryFailureCode ?? "JD_MARKET_AUTOIMPORT_FAILED",
        rawFileSha256: lastRawFileSha256, rowCount, batchId: lastBatchId,
      },
    };
  }
  return { outcome: { status: "imported", stage: item.missingDates.at(-1) ?? "", rawFileSha256: lastRawFileSha256, rowCount, batchId: lastBatchId } };
}
