import path from "node:path";

import { getTmallStore, type TmallStore } from "../../lib/netshop/tmall-store-registry";
import {
  ensureTmallStoreAuthenticatedSession,
} from "../tmall-product-master-export";
import { readPendingTmallDirectPromotionDate, runTmallDirectPromotionStage } from "../tmall-direct-promotion-export";
import { fetchTmallKeywordCoverage, runTmallDirectKeywordExportForDate } from "../tmall-direct-keyword-export";
import {
  fetchCommand,
  importCommand,
  planCommand,
  closeTmallWorkflowBrowser,
  getTmallPromotionStageOptions,
  runTmallPromotionStageWithTimeout,
  runTmallProductMasterTerminalStage,
  tmallPromotionStageTimeoutMs,
  TmallPipelineError,
} from "../tmall-sycm-cookie-pipeline";
import { failureCode } from "./failure-reason";
import { autoimportTaskScopeHeader, parseAutoimportTaskScope, type AutoimportTaskScope } from "./task-scope";
import { planTmallDailyGaps } from "../tmall-daily-gap-plan";
import { fetchTmallPromotionCoverage } from "../tmall-promotion-export";
import { clearTmallLoginWindow, TmallLoginWindowOpenError, tmallLoginWindowOpenCode } from "../tmall-login-window";
import { TmallAlimamaLoginInspectionError } from "../tmall-saved-login";
import { terminalFailurePatterns, terminalAlertReason } from "../n8n-hourly-retry-policy.mjs";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only
 * business requests (no body) to the claimed worker thread, into this store's
 * own Tmall slot (`runInternalTask(..., { slot: { workflow: "tmall", storeKey } })`,
 * see `tools/autoimport/scheduler.ts`'s `CHAIN_ROUTES.tmall_daily`). The
 * scheduler therefore passes the claimed task's identity through these
 * headers rather than a JSON body, the same shape every other autoimport
 * chain's runner uses (see `tools/autoimport/jd-products-runner.ts` etc).
 *
 * Unlike every jd_* chain (which all share the `legacy` helper slot), this
 * route runs in the *same* per-store Tmall worker thread the real n8n
 * `/plan`/`/fetch`/`/import`/`/promotion-direct-v1`/`/product-master-direct-v1`
 * routes already run in (方案.md tmall-daily-task-queue-20261205 §4 item 2:
 * "进程内 runInternalTask 进本店槽"). It is dispatched as a single
 * self-contained route the same way `jd_products` is (jd_products has no
 * legacy n8n plan/run/verify sequence either): the whole product_daily/
 * promotion_daily/product_master sequence for this attempt happens inside
 * one HTTP call to this route, never driving the stage machine
 * (`tmallStageAfterRoute`/`helperRequestError`) that the real n8n execution's
 * own A/B/C/P/N/M calls use. */
export const tmallDailyAutoimportRoute = "/tmall/autoimport-run";
export const tmallDailyAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const tmallDailyAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const tmallDailyAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const tmallDailyAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const tmallDailyAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const tmallDailyAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const tmallDailyAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
export const tmallDailyAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";
/** Same literal value as `tmallStoreKeyHeader` in `tools/tmall-sycm-cookie-
 * pipeline.ts` (not imported from there to avoid a needless import cycle
 * with that file, which already imports this runner module for dispatch) --
 * required so the worker's own per-request `isolatedRequestIdentity`
 * re-check (every forwarded request, including this route, must resolve to
 * `workflow: "tmall"` and the exact claimed store's `key`) accepts the
 * scheduler's forwarded headers the same way it already does for a real n8n
 * Tmall execution's own `/plan`/`/fetch`/... calls. */
export const tmallDailyAutoimportStoreKeyHeader = "x-teruisi-tmall-store-key";

export const tmallDailySources = ["product_daily", "promotion_daily", "product_master", "promotion_keyword"] as const;
export type TmallDailySource = (typeof tmallDailySources)[number];

/** Single self-contained route (plan B autoimport task), mirroring
 * `jdProductsHelperRequestError`'s own narrow single-route contract: this
 * only ever admits a fresh claim that has not started anything else in this
 * store's Tmall slot. Unlike the n8n A/B/C/P/N/M stage machine, there is no
 * `stage` precondition beyond "claimed and idle" -- the whole attempt runs
 * inside this one call. */
/** 反审 2026-12 第 2 轮 可选8: `/tmall/autoimport-run` must only ever run in a
 * worker slot `runInternalTask` itself spawned via its `options.slot` path
 * (the backend task-queue scheduler) -- a worker whose slot was instead
 * claimed over HTTP (the same front door a real n8n execution uses, where
 * `isolatedRequestIdentity` never sets `taskQueue`) must reject this route
 * outright rather than silently run an autoimport task whose claim never
 * actually came from the scheduler. `taskQueue` here is the worker's own
 * `workerData.identity.taskQueue` (set once at spawn, never per-request). */
export function tmallDailyAutoimportRequiresTaskQueueOrigin(taskQueue: boolean | undefined): boolean {
  return taskQueue !== true;
}

export function tmallDailyHelperRequestError(busy: boolean, route: string, executionId: string | null, owner: string | null) {
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return { error: "missing_or_invalid_execution_id" as const };
  if (!owner) return { error: "execution_not_claimed" as const, expected: "/coordination/claim" as const };
  if (executionId !== owner) return { error: "execution_mismatch" as const };
  if (busy) return { error: "pipeline_busy" as const };
  if (route === tmallDailyAutoimportRoute) return null;
  return { error: "tmall_daily_stage_mismatch" as const };
}

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
}

export type TmallDailyAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: TmallDailySource[];
  completedSources: TmallDailySource[];
  /** Omitted means `daily` (see task-scope.ts). */
  scope?: AutoimportTaskScope;
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. Mirrors
 * `parseJdProductsAutoimportTaskHeaders` byte-for-byte except the chain name
 * and the source vocabulary. */
export function parseTmallDailyAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): TmallDailyAutoimportTask | null {
  const logicalRunId = headerString(headers[tmallDailyAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[tmallDailyAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[tmallDailyAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[tmallDailyAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKey = headerString(headers[tmallDailyAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[tmallDailyAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[tmallDailyAutoimportSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "tmall_daily" || !accountKey
    || !planDate || !validDate(planDate) || typeof rawSources !== "string") return null;
  const sources = rawSources.split(",");
  if (!sources.length || sources.length > tmallDailySources.length || new Set(sources).size !== sources.length
    || sources.some((source) => !tmallDailySources.includes(source as TmallDailySource))) return null;
  const rawCompletedSources = headers[tmallDailyAutoimportCompletedSourcesHeader];
  const completedSources = rawCompletedSources === undefined || rawCompletedSources === "" ? [] : typeof rawCompletedSources === "string" ? rawCompletedSources.split(",") : null;
  if (completedSources === null || completedSources.length > tmallDailySources.length || new Set(completedSources).size !== completedSources.length
    || completedSources.some((source) => !tmallDailySources.includes(source as TmallDailySource))
    || completedSources.some((source) => sources.includes(source))) return null;
  const scope = parseAutoimportTaskScope(headers[autoimportTaskScopeHeader]);
  // product_master is the current catalogue; it has no older days to fill.
  if (!scope || (scope === "history" && sources.includes("product_master"))) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: sources as TmallDailySource[], completedSources: completedSources as TmallDailySource[],
    scope,
  };
}

/** `partial` only comes from a history task that filled some but not all older days. */
export type SourceReportStatus = "imported" | "duplicate" | "partial" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: TmallDailySource; status: SourceReportStatus;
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
 * `attempt_not_current` (this attempt was reclaimed/retired by another
 * runner). The task stops immediately with no further `report` calls at all
 * -- including no final report -- mirroring every other chain's
 * AttemptNotCurrent. */
export class AttemptNotCurrent extends Error {
  constructor() { super("TMALL_DAILY_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

/** Where in the attempt an ordinary failure happened; part of its errorClass. */
type TmallDailyStep = "SESSION" | "COVERAGE" | "PLAN" | "DOWNLOAD" | "IMPORT" | "PROMOTION" | "PROMOTION_KEYWORD" | "PRODUCT_MASTER" | "TASK";

/** 方案.md §4 item 3: "截止日 = shanghaiYesterday(planTime)，planTime 取任务表
 * 的计划时间（该规则当天 at 时刻），重试跨零点窗口不动". `task.planDate` (the
 * backend's own `plan_date`, the Beijing calendar day the logical run was
 * created for) is the one value stable across every retry of the same
 * logical run within the same day -- anchoring to Shanghai noon on that date
 * (never the real wall-clock `now`) means a retry that happens to run after
 * local midnight still computes exactly the same deadline/window as the
 * first attempt, since Shanghai has no DST and noon is never ambiguous
 * across any calendar transition. */
export function tmallDailyPlanTime(planDate: string): Date {
  if (!validDate(planDate)) throw new Error("天猫任务表计划日期无效");
  return new Date(`${planDate}T12:00:00+08:00`);
}

function tmallShanghaiDateOnly(date: Date): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(date);
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((item) => item.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}

/** 方案.md §4 item 3 "截止日 = shanghaiYesterday(planTime)". */
export function tmallDailyDeadlineDate(planDate: string): string {
  const planTime = tmallDailyPlanTime(planDate);
  const shifted = new Date(planTime.getTime() - 86_400_000);
  return tmallShanghaiDateOnly(shifted);
}

// 反审 2026-12 第 2 轮 阻断1/阻断2: the needs_human/ordinary boolean decision
// is the exact same reviewed `terminalFailurePatterns` test
// `classifyHourlyRetryFailure` already applies to every other data-download/
// import workflow (tools/n8n-hourly-retry-policy.mjs) -- reused verbatim
// (imported, never copied) so this runner's own Chinese-text vocabulary
// (身份不符/风控/登录状态加载超时/导入未全部完成或覆盖回查未命中/文件校验未通过/
// 内容完整性错误/report_submitting/batch_submitting/旧版或不同协议的活动清单等)
// cannot drift from that single reviewed source. Only the one
// `source[_ -]?not[_ -]?ready|...` pattern is excluded (方案.md §4 item 4
// "SOURCE_NOT_READY（NO_DATA_ROWS/MISSING_EXPECTED_DATES，改为普通失败）"),
// matched by its exact pattern-source string rather than by index, so a
// future reordering of the upstream array cannot silently exclude the wrong
// entry.
const sourceNotReadyPatternSource = "source[_ -]?not[_ -]?ready|来源数据未就绪|数据源未就绪|日期.*disabled";
const tmallDailyTerminalPatterns: readonly RegExp[] = terminalFailurePatterns
  .filter((source) => source !== sourceNotReadyPatternSource)
  .map((source) => new RegExp(source, "iu"));

const tmallDailyActiveManifestStopPattern = /仍有活动清单|不同协议的推广业务活动清单|禁止重新下载或创建任务/u;

// tools/tmall-direct-product-master-export.ts:276/700/704 (direct M 恢复期间
// 商品集合/查询模板变化、跨快照覆盖拒绝). An hourly retry would only
// re-login and re-list the same changed 出售中 page, hitting the exact same
// stop every time -- these need a human to inspect the activity manifest
// first (12-05 丽力 M 失败即此类，判为普通失败被每小时空转重试).
const tmallDailyItemsetChangedPattern = /恢复期间发生变化|拒绝继续补批|存在未完成的 MTOP 货品清单.*拒绝覆盖为/u;

type ClassifiedFailure = { errorClass: string; needsHuman: boolean };

/** 方案.md §4 item 4/5: classifies any error this attempt's work can throw
 * into a stable `errorClass` plus whether it is session-level needs_human.
 * `SOURCE_NOT_READY` (checked first, via `TmallPipelineError.code` when the
 * error is that exact class, falling back to the message prefix for an error
 * that crossed a subprocess/JSON boundary and lost its prototype) is always
 * ordinary -- the one deliberate exception to the otherwise-shared JD/Tmall
 * "source not ready" needs_human classification in
 * `tools/n8n-hourly-retry-policy.mjs`. `TmallAlimamaLoginInspectionError`
 * (阿里妈妈登录核验) is also always needs_human regardless of its message
 * text, since it is a typed, already-narrow signal on its own.
 *
 * `errorClass` for a needs_human failure is `terminalAlertReason`'s own
 * stable reason code, uppercased (e.g. `MANUAL_ACTION_CHALLENGE`,
 * `MANUAL_ACTION_SUBMIT_UNKNOWN`, `MANUAL_ACTION_IDENTITY`,
 * `TERMINAL_MANUAL_ACTION` for the generic fallback) -- never the raw
 * message -- so 第 3 批 (needs_human DingTalk notice) can map this code to
 * operator-facing wording the same way the existing hourly-retry alert
 * already does, without re-deriving its own classification.
 * `terminalAlertReason` itself must NOT be used to decide needs_human vs
 * ordinary (see its own import-site docstring in n8n-hourly-retry-policy.mjs):
 * it is only ever consulted here *after* `tmallDailyTerminalPatterns` has
 * already confirmed this message is terminal. */
export function classifyTmallDailyFailure(error: unknown, step: TmallDailyStep = "TASK"): ClassifiedFailure {
  const message = error instanceof Error ? error.message : String(error);
  if ((error instanceof TmallPipelineError && error.code === "SOURCE_NOT_READY") || /^SOURCE_NOT_READY[：:]/u.test(message)) {
    return { errorClass: "TMALL_DAILY_SOURCE_NOT_READY", needsHuman: false };
  }
  // 反审 2026-12 第 2 轮 阻断2: `shop_identity_mismatch：` is this codebase's
  // own stable error-code prefix for a wrong-store page (tools/tmall-product-
  // master-export.ts assertTmallSellerShop / tools/tmall-promotion-export.ts
  // assertStoreIdentity/assertAlimamaIdentity), already matched by prefix
  // elsewhere (tools/tmall-alimama-login.ts). The shared canonical
  // `terminalFailurePatterns`' own identity pattern
  // (`identity(?: mismatch| invalid)`, requiring a literal space) does not
  // match this snake_case code, so it is checked here explicitly -- the same
  // typed/coded-signal treatment as `TmallAlimamaLoginInspectionError`,
  // never a patch to the shared canonical list itself.
  if (error instanceof TmallAlimamaLoginInspectionError || /^shop_identity_mismatch[：:]/u.test(message)) {
    return { errorClass: "MANUAL_ACTION_IDENTITY", needsHuman: true };
  }
  if (tmallDailyTerminalPatterns.some((pattern) => pattern.test(message))) {
    return { errorClass: terminalAlertReason(message).toUpperCase(), needsHuman: true };
  }
  // Leftover-activity-manifest stops (tools/tmall-promotion-export.ts
  // 「推广已有覆盖但仍有活动清单」「存在旧版或不同协议的推广业务活动清单」,
  // tools/tmall-direct-promotion-export.ts 「禁止重新下载或创建任务」) are not
  // in the shared list; an hourly retry would only re-login and hit the same
  // stop, so they need a human to inspect the original task first.
  if (tmallDailyActiveManifestStopPattern.test(message)) {
    return { errorClass: "TERMINAL_MANUAL_ACTION", needsHuman: true };
  }
  // direct M 恢复期间商品集合/查询模板发生变化，或跨快照覆盖被拒绝 -- same
  // "needs a human to inspect the manifest first" treatment as the
  // leftover-activity-manifest stops above, just a separate pattern since
  // the Chinese wording does not share a common substring with those.
  if (tmallDailyItemsetChangedPattern.test(message)) {
    return { errorClass: "TERMINAL_MANUAL_ACTION", needsHuman: true };
  }
  return { errorClass: failureCode("TMALL_DAILY", step, message), needsHuman: false };
}

/** Heartbeats once immediately, then once a minute while `work` runs (方案.md
 * §4 item 4: "每阶段开始前一次，运行期间每分钟一次") -- mirrors every other
 * chain runner's `withSubprocessHeartbeat`.
 *
 * 反审 2026-12 第 2 轮 可选10: a ticker tick's own 409 `AttemptNotCurrent`
 * used to be swallowed outright -- meaning a mid-stage reclaim could go
 * unnoticed until whatever later call happened to heartbeat again, letting
 * this attempt keep working (and eventually `report`) long after the
 * backend had already handed this logical run to a different attempt. A
 * long stage already in flight still cannot be aborted mid-call (B/C/P/M
 * have no cooperative cancellation point this runner can reach into), so
 * the ticker's own 409 is captured rather than swallowed, and re-thrown
 * once `work()` settles -- stopping the *next* stage from ever starting,
 * with no further report, matching every other AttemptNotCurrent contract
 * in this file. A `work()` that itself throws (any error, including its
 * own AttemptNotCurrent from a leading `heartbeat()` call inside it) still
 * takes priority: the ticker's stale capture is only surfaced when `work()`
 * itself did not already throw. `intervalMs` is only ever overridden by a
 * test (the real interval is always the default 60 seconds). */
export async function withStageHeartbeat<T>(heartbeat: Heartbeat, work: () => Promise<T>, intervalMs = 60_000): Promise<T> {
  await heartbeat();
  let tickerStop: AttemptNotCurrent | null = null;
  const timer = setInterval(() => {
    void heartbeat().catch((error: unknown) => {
      if (error instanceof AttemptNotCurrent) tickerStop = error;
    });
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

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: TmallStore;
  report: Reporter; heartbeat: Heartbeat;
  /** Injected for tests: the default implementations call the real pipeline
   * functions (planCommand/fetchCommand/importCommand/promotion/product
   * master/close-browser). Every one of these is the exact function the real
   * n8n A/B/C/P/M stages already call -- only moved to be exported, never
   * rewritten (方案.md §4 item 3 "直接调用现有 plan/fetch/import/P/M/关浏览器
   * 函数...只移动不改逻辑"). */
  ensureSession?: typeof ensureTmallStoreAuthenticatedSession;
  fetchCoverage?: typeof fetchTmallPromotionCoverage;
  plan?: typeof planCommand;
  fetch?: typeof fetchCommand;
  import?: typeof importCommand;
  runPromotion?: typeof runTmallDirectPromotionStage;
  fetchKeywordCoverage?: typeof fetchTmallKeywordCoverage;
  runPromotionKeyword?: typeof runTmallDirectKeywordExportForDate;
  pendingPromotionDate?: (store: TmallStore) => Promise<string | null>;
  /** Milliseconds, for the history time budget. */
  clock?: () => number;
  runProductMaster?: typeof runTmallProductMasterTerminalStage;
  closeBrowser?: typeof closeTmallWorkflowBrowser;
  clearLoginWindow?: (store: TmallStore) => Promise<unknown>;
  /** Called once after an accepted, fully successful `daily` final. Its failure
   * never changes the finished task. */
  afterFinished?: (store: TmallStore) => Promise<void>;
};

function attemptDirectory(root: string, task: Pick<TmallDailyAutoimportTask, "logicalRunId" | "attemptId">) {
  if (!path.isAbsolute(root) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId) || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.attemptId)) {
    throw new Error("TMALL_DAILY_AUTOIMPORT_INVALID_TASK_IDENTITY");
  }
  // 方案.md §4 item 3 "审计写到 outputs/autoimport/tmall-daily/<logicalRunId>/
  // <attemptId>/"; not used as a real audit sink by this first cut (every
  // real sub-call already writes its own audit trail under its own existing
  // directory -- B/C/P/M's own auditDirectory/manifest/plan files), but kept
  // so a future addition has a reserved, already-validated path instead of
  // inventing one ad hoc. `root` is derived from the caller's own mutable
  // project root (never a module-URL-derived path here -- see
  // tools/build-worker-helper.mjs's own import-meta contract for why every
  // file under tools/autoimport/ must stay free of that construct entirely).
  return path.join(root, "outputs", "autoimport", "tmall-daily", task.logicalRunId, task.attemptId);
}

/** Any exception that escapes the per-source loop below -- a store/config
 * problem before any source starts, a programming/contract error, or a
 * `report` call itself failing -- must still produce a final report before
 * propagating, so a crash never leaves the backend's attempt stuck `running`
 * until the 15-minute heartbeat-stale reclaim. `AttemptNotCurrent` is the one
 * exception that must NOT be reported at all (this attempt has already been
 * superseded). Mirrors every other chain runner's `reportRunnerFailure`. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: TmallDailyAutoimportTask, error: unknown, step: TmallDailyStep) {
  if (error instanceof AttemptNotCurrent) return;
  const classified = classifyTmallDailyFailure(error, step);
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: classified.needsHuman ? "needs_human" : "failed", errorClass: classified.errorClass,
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

type SourceOutcome = {
  status: SourceReportStatus; stage: string; errorClass?: string; rowCount: number; batchId?: string; needsHuman?: boolean;
  historyMissingDates?: string[];
};

export const tmallHistoryDaysPerAttempt = 10;
/** A history attempt starts no further day after this long; the rest waits for the next attempt. */
const tmallNewDayBudgetMs = 6 * 60_000;
/** A broken platform is not asked for ten days in a row. */
const tmallConsecutiveFailureLimit = 3;
/** Missing days older than this range may no longer be served by the platform. */
const tmallRecentHistoryDays = 45;

/** Asked before each day of one day loop, with whether the previous day failed; the first day
 * always starts. */
function tmallDayGate(clock: () => number) {
  const startedAt = clock();
  let started = false;
  let failedInARow = 0;
  return (previousDayFailed: boolean) => {
    if (!started) return (started = true);
    failedInARow = previousDayFailed ? failedInARow + 1 : 0;
    return failedInARow < tmallConsecutiveFailureLimit && clock() - startedAt < tmallNewDayBudgetMs;
  };
}

/** Nobody knows how far back the platforms still answer, so an old day may fail every time: a
 * source that got nothing and tried only old days closes for today instead of retrying hourly. */
function triedOnlyOldDays(tried: readonly string[], deadlineDate: string) {
  const recentStart = tmallDateDaysBack(deadlineDate, tmallRecentHistoryDays - 1);
  return tried.length > 0 && tried.every((date) => date < recentStart);
}

/** Runs `product_daily`/`promotion_daily` for one attempt: reads the rolling
 * 90-day coverage fresh, selects the days this task is responsible for (a
 * `daily` task only yesterday; a `history` task the latest missing days, newest
 * first, limited per attempt by count, time and consecutive failures), and for
 * each selected day runs B (fetch)
 * + C (import) + P (promotion) in that order -- the sequence the n8n A/B/C/P/N
 * loop already ran per day. Coverage is re-read afterwards and alone decides
 * completeness: a `daily` source is complete once yesterday is covered and
 * reports its older missing days; a `history` source is complete once nothing
 * is missing, `partial` when it filled some days, and the backend re-claims it
 * an hour later until the rule's retry.until. An ordinary failure of one day
 * does not stop the next selected day until several fail in a row; a failure
 * that needs a human stops the loop at once. Both sources share one physical
 * B/C/P loop but are judged independently, each from its own missing-date set. */
async function runProductAndPromotionDaily(
  options: RunnerDependencies, store: TmallStore, baseUrl: string, deadlineDate: string, scope: AutoimportTaskScope, heartbeat: Heartbeat,
): Promise<{ product: SourceOutcome; promotion: SourceOutcome; needsHumanErrorClass?: string }> {
  const plan = options.plan ?? planCommand;
  const doFetch = options.fetch ?? fetchCommand;
  const doImport = options.import ?? importCommand;
  const runPromotion = options.runPromotion ?? runTmallDirectPromotionStage;
  const pendingPromotionDate = options.pendingPromotionDate ?? readPendingTmallDirectPromotionDate;
  const fetchCoverage = options.fetchCoverage ?? fetchTmallPromotionCoverage;
  const request = options.request ?? fetch;

  if (!store.initialStartDate) throw new Error("天猫店铺尚未配置起始日期，拒绝任务表每日任务");
  const windowStart = tmallDailyLookbackStart(deadlineDate, store.initialStartDate ?? "2020-01-01");
  const readCoverage = () => fetchCoverage({ baseUrl, store, startDate: windowStart, endDate: deadlineDate, request });

  let coverage: Awaited<ReturnType<typeof fetchTmallPromotionCoverage>>;
  try {
    coverage = await readCoverage();
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = classifyTmallDailyFailure(error, "COVERAGE");
    return {
      product: { status: "failed", stage: "coverage_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 },
      promotion: { status: "failed", stage: "coverage_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 },
    };
  }
  const gaps = planTmallDailyGaps({
    startDate: windowStart, endDate: deadlineDate,
    productDailyDates: coverage.productDailyDates, promotionDates: coverage.promotionDates,
    maximumDays: tmallHistoryDaysPerAttempt,
  });
  const missingDeadline = gaps.missingProductDates.includes(deadlineDate) || gaps.missingPromotionDates.includes(deadlineDate);
  const selectedDates = scope === "history" ? latestTmallGapDates(gaps, tmallHistoryDaysPerAttempt) : missingDeadline ? [deadlineDate] : [];
  const olderThanDeadline = (dates: readonly string[]) => dates.filter((date) => date !== deadlineDate);
  if (selectedDates.length === 0) {
    return {
      product: { status: "duplicate", stage: "no_gap", rowCount: 0, historyMissingDates: olderThanDeadline(gaps.missingProductDates) },
      promotion: { status: "duplicate", stage: "no_gap", rowCount: 0, historyMissingDates: olderThanDeadline(gaps.missingPromotionDates) },
    };
  }

  let totalRowCount = 0;
  let lastBatchId: string | undefined;
  // 反审 2026-12 第 2 轮 应修3/应修4: the loop below may stop early on either
  // side's failure, but completion is *never* decided from "did the loop
  // reach the end without throwing" -- it is always re-derived from a fresh
  // coverage re-read after the loop, independently per source (应修4: never
  // a union of both missing-date sets). A loop failure only supplies the
  // stage/errorClass/needsHuman to report if that source's own recheck still
  // shows a gap; it never substitutes for the recheck itself.
  const loopFailures: Partial<Record<"product_daily" | "promotion_daily", ClassifiedFailure>> = {};
  const recordLoopFailure = (side: "product_daily" | "promotion_daily", step: TmallDailyStep, error: unknown) => {
    const classified = classifyTmallDailyFailure(error, step);
    if (!loopFailures[side] || classified.needsHuman) loopFailures[side] = classified;
    dayFailed = true;
    return classified;
  };
  const runPromotionFor = (date: string, planStartDate = windowStart) => withStageHeartbeat(heartbeat, () => runTmallPromotionStageWithTimeout(
    (signal) => runPromotion({ ...getTmallPromotionStageOptions(store.storeKey, [date], { startDate: planStartDate, endDate: deadlineDate }), signal }),
    { timeoutMs: tmallPromotionStageTimeoutMs, onTimeout: async () => { await (options.closeBrowser ?? closeTmallWorkflowBrowser)(store); } },
  ));
  // The store keeps one unfinished promotion manifest, and the promotion stage
  // refuses any other date while it exists; clear it once per attempt, after
  // the day's own B/C so an old manifest never holds back yesterday's product data.
  let pendingChecked = false;
  // A resumed day must not get a second P in the same attempt: a fresh manifest left by a
  // later day would make it fail as "covered but still has an active manifest".
  let resumedPendingDate: string | null = null;
  const mayStartDay = tmallDayGate(options.clock ?? Date.now);
  let dayFailed = false;
  const startedDates: string[] = [];
  let triedPendingDate: string | null = null;
  for (const businessDate of selectedDates) {
    if (!mayStartDay(dayFailed)) break;
    dayFailed = false;
    startedDates.push(businessDate);
    let step: TmallDailyStep = "PLAN";
    try {
      await withStageHeartbeat(heartbeat, async () => {
        const planResult = await plan(["--store-key", store.storeKey, "--max-days", "1", "--start-date", businessDate, "--end-date", businessDate]);
        step = "DOWNLOAD";
        const fetchResult = await doFetch(["--plan-base64", planResult.planPathBase64], store.storeKey);
        step = "IMPORT";
        const importResult = await doImport(["--manifest-base64", fetchResult.manifestPathBase64], store.storeKey);
        for (const batch of (importResult.batches ?? []) as Array<{ batchId?: string; rowCount?: number }>) {
          if (batch.batchId) lastBatchId = batch.batchId;
          if (typeof batch.rowCount === "number") totalRowCount += batch.rowCount;
        }
      });
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      if (recordLoopFailure("product_daily", step, error).needsHuman) break;
      continue;
    }
    let pendingFailure: ClassifiedFailure | undefined;
    if (!pendingChecked) {
      pendingChecked = true;
      // A read error is left for the promotion stage to report as before.
      const pendingDate = await pendingPromotionDate(store).catch(() => null);
      if (pendingDate && pendingDate !== businessDate && pendingDate >= store.initialStartDate && pendingDate <= deadlineDate) {
        triedPendingDate = pendingDate;
        try {
          // The old manifest may predate the 90-day window; the plan range must still contain it.
          await runPromotionFor(pendingDate, pendingDate < windowStart ? pendingDate : windowStart);
          resumedPendingDate = pendingDate;
        } catch (error) {
          if (error instanceof AttemptNotCurrent) throw error;
          pendingFailure = recordLoopFailure("promotion_daily", "PROMOTION", error);
        }
      }
    }
    if (pendingFailure) {
      if (pendingFailure.needsHuman) break;
      continue;
    }
    if (businessDate === resumedPendingDate) continue;
    try {
      await runPromotionFor(businessDate);
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      if (recordLoopFailure("promotion_daily", "PROMOTION", error).needsHuman) break;
    }
  }

  // A stop that needs a person applies to every source left incomplete: the side
  // it was raised on may itself be covered (e.g. the login wall met while
  // re-fetching product data for a day that only lacks promotion), and an
  // ordinary code on the other side would retry straight into the same wall.
  const humanStop = Object.values(loopFailures).find((failure) => failure.needsHuman);
  // 方案.md §4 item 2 "结束后重读覆盖才算完成": re-read the full 90-day window
  // unconditionally (success or failure above) -- a loop break on one side must
  // not skip the other side's own completeness check (应修3).
  let recheck: Awaited<ReturnType<typeof fetchTmallPromotionCoverage>>;
  try {
    recheck = await readCoverage();
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    // A failed recheck leaves completeness genuinely unknown for both sides
    // -- never silently treated as "no gap". If the loop itself already
    // failed on a specific side, that side keeps its own more specific
    // errorClass/needsHuman; the other side (never reached by the loop
    // failure) falls back to the recheck's own failure classification.
    const classified = classifyTmallDailyFailure(error, "COVERAGE");
    const unavailable = (side: "product_daily" | "promotion_daily"): SourceOutcome => {
      const failure = humanStop ?? loopFailures[side];
      return {
        status: "failed", stage: failure ? side : "coverage_recheck_unavailable",
        errorClass: (failure ?? classified).errorClass, needsHuman: (failure ?? classified).needsHuman,
        rowCount: totalRowCount, batchId: lastBatchId,
      };
    };
    return { product: unavailable("product_daily"), promotion: unavailable("promotion_daily") };
  }
  const recheckGaps = planTmallDailyGaps({
    startDate: windowStart, endDate: deadlineDate,
    productDailyDates: recheck.productDailyDates, promotionDates: recheck.promotionDates,
    maximumDays: tmallHistoryDaysPerAttempt,
  });
  // 应修4: each source's own completion is decided only from its own
  // missing-date set -- a remaining promotion gap must never fail
  // product_daily (and vice versa).
  const judge = (stage: "product_daily" | "promotion_daily", before: readonly string[], missing: readonly string[]): SourceOutcome => {
    const result = { stage, rowCount: totalRowCount, batchId: lastBatchId, historyMissingDates: olderThanDeadline(missing) };
    if (scope === "history" ? missing.length === 0 : !missing.includes(deadlineDate)) return { ...result, status: "imported" };
    const failure = humanStop ?? loopFailures[stage];
    const errorClass = failure?.errorClass
      ?? (scope === "history" ? "TMALL_DAILY_HISTORY_GAP_REMAINING" : "TMALL_DAILY_YESTERDAY_MISSING");
    if (scope === "history" && missing.length < before.length && !failure?.needsHuman) return { ...result, status: "partial", errorClass };
    const tried = startedDates.filter((date) => before.includes(date));
    if (stage === "promotion_daily" && triedPendingDate) tried.push(triedPendingDate);
    if (scope === "history" && missing.length >= before.length && !failure?.needsHuman && triedOnlyOldDays(tried, deadlineDate)) {
      return { status: "duplicate", stage: "old_days_unavailable", errorClass, rowCount: 0, historyMissingDates: result.historyMissingDates };
    }
    return { ...result, status: "failed", errorClass, needsHuman: failure?.needsHuman ?? false };
  };
  const product = judge("product_daily", gaps.missingProductDates, recheckGaps.missingProductDates);
  const promotion = judge("promotion_daily", gaps.missingPromotionDates, recheckGaps.missingPromotionDates);
  // The backend only queues the make-up task after a task completes cleanly, so
  // a person-level stop must still end the attempt as needs_human when any day
  // (old gaps included) is left, even if both sources reported yesterday done.
  const anyGapLeft = recheckGaps.missingProductDates.length > 0 || recheckGaps.missingPromotionDates.length > 0;
  return { product, promotion, ...(humanStop && anyGapLeft ? { needsHumanErrorClass: humanStop.errorClass } : {}) };
}

/** Rolling window of the task-queue chain.
 * The retired n8n template keeps its own `tmallDailyLookbackDays`.
 * 用户 2026-12-12 由 7 天改 45 天, 2026-12-22 改 90 天: a stop of several days before that lost 10-22..10-26. */
export const tmallDailyAutoimportLookbackDays = 90;

/** Latest missing days first; a day counts when either dataset lacks it. */
export function latestTmallGapDates(
  gaps: { missingProductDates: readonly string[]; missingPromotionDates: readonly string[] }, maximumDays: number,
): string[] {
  return [...new Set([...gaps.missingProductDates, ...gaps.missingPromotionDates])].sort().reverse().slice(0, maximumDays);
}

function tmallDateDaysBack(date: string, days: number): string {
  return new Date(Date.parse(`${date}T00:00:00Z`) - days * 86_400_000).toISOString().slice(0, 10);
}

/** 方案.md §1/§4 item 2: the planner always looks at a fixed rolling window
 * ending at the deadline date, clamped to the store's own registered start
 * date -- mirrors `resolveTmallDailyPlanRange`'s own clamp, computed here
 * directly against the fixed `deadlineDate` (not real "now") so a retry
 * after midnight still uses the exact same window as the first attempt. */
function tmallDailyLookbackStart(deadlineDate: string, initialStartDate: string): string {
  const windowStart = tmallDateDaysBack(deadlineDate, tmallDailyAutoimportLookbackDays - 1);
  return windowStart > initialStartDate ? windowStart : initialStartDate;
}

/** Runs `product_master` for one attempt (方案.md §4 item 2): not due ->
 * `not_due` completion with no further work beyond what
 * `runTmallProductMasterTerminalStage` already always does (close the
 * store's browser whether or not the cadence was due); due -> runs M
 * (direct MTOP for every one of the six approved stores). That stage either
 * throws (a failure, caught below) or returns a result whose own `ok` is
 * always literally `true` (`TmallProductMasterStageResult`/the `not_due`
 * branch both never carry `ok: false`) -- unlike the JD chains' `item.status
 * !== "completed"` check, there is no separate failed-but-returned shape
 * here to test for. */
async function runPromotionKeyword(
  options: RunnerDependencies,
  store: TmallStore,
  baseUrl: string,
  deadlineDate: string,
  scope: AutoimportTaskScope,
  heartbeat: Heartbeat,
): Promise<SourceOutcome> {
  const windowStart = tmallDailyLookbackStart(deadlineDate, store.initialStartDate ?? "2020-01-01");
  const fetchCoverage = options.fetchKeywordCoverage ?? fetchTmallKeywordCoverage;
  const runForDate = options.runPromotionKeyword ?? runTmallDirectKeywordExportForDate;
  const olderThanDeadline = (dates: readonly string[]) => dates.filter((d) => d < deadlineDate);
  let before: { coveredDates: string[]; missingDates: string[] };
  try {
    before = await withStageHeartbeat(heartbeat, () => fetchCoverage({ baseUrl, shopName: store.shopName, startDate: windowStart, endDate: deadlineDate }));
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = classifyTmallDailyFailure(error, "COVERAGE");
    return { status: "failed", stage: "coverage", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 };
  }
  const missing = before.missingDates;
  const targetDates = scope === "history"
    ? olderThanDeadline(missing).sort().reverse().slice(0, tmallHistoryDaysPerAttempt)
    : missing.includes(deadlineDate) ? [deadlineDate] : [];
  if (!targetDates.length) {
    return { status: "duplicate", stage: "already_covered", rowCount: 0, historyMissingDates: olderThanDeadline(missing) };
  }
  let totalRowCount = 0;
  let lastBatchId: string | undefined;
  let failure: ClassifiedFailure | undefined;
  const mayStartDay = tmallDayGate(options.clock ?? Date.now);
  let dayFailed = false;
  const startedDates: string[] = [];
  for (const businessDate of targetDates) {
    if (!mayStartDay(dayFailed)) break;
    dayFailed = false;
    startedDates.push(businessDate);
    try {
      const result = await withStageHeartbeat(heartbeat, () => runTmallPromotionStageWithTimeout(
        (signal) => runForDate({ store, baseUrl, businessDate, signal }),
        { timeoutMs: tmallPromotionStageTimeoutMs, onTimeout: async () => { await (options.closeBrowser ?? closeTmallWorkflowBrowser)(store); } },
      ));
      totalRowCount += result.rowCount;
      if (result.batchId) lastBatchId = result.batchId;
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      dayFailed = true;
      const classified = classifyTmallDailyFailure(error, "PROMOTION_KEYWORD");
      if (!failure || classified.needsHuman) failure = classified;
      if (classified.needsHuman) break;
    }
  }
  let after: { coveredDates: string[]; missingDates: string[] };
  try {
    after = await withStageHeartbeat(heartbeat, () => fetchCoverage({ baseUrl, shopName: store.shopName, startDate: windowStart, endDate: deadlineDate }));
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = failure ?? classifyTmallDailyFailure(error, "COVERAGE");
    return { status: "failed", stage: "coverage_recheck_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: totalRowCount, batchId: lastBatchId };
  }
  const afterMissing = after.missingDates;
  const done = scope === "history" ? olderThanDeadline(afterMissing).length === 0 : !afterMissing.includes(deadlineDate);
  if (done) {
    return { status: "imported", stage: "promotion_keyword", rowCount: totalRowCount, batchId: lastBatchId, historyMissingDates: olderThanDeadline(afterMissing) };
  }
  if (scope === "history" && afterMissing.length < missing.length && !failure?.needsHuman) {
    return { status: "partial", stage: "promotion_keyword", errorClass: failure?.errorClass ?? "TMALL_DAILY_HISTORY_GAP_REMAINING", rowCount: totalRowCount, batchId: lastBatchId, historyMissingDates: olderThanDeadline(afterMissing) };
  }
  if (scope === "history" && afterMissing.length >= missing.length && !failure?.needsHuman && triedOnlyOldDays(startedDates, deadlineDate)) {
    return { status: "duplicate", stage: "old_days_unavailable", errorClass: failure?.errorClass ?? "TMALL_DAILY_HISTORY_GAP_REMAINING", rowCount: 0, historyMissingDates: olderThanDeadline(afterMissing) };
  }
  return {
    status: "failed",
    stage: "promotion_keyword",
    errorClass: failure?.errorClass ?? (scope === "history" ? "TMALL_DAILY_HISTORY_GAP_REMAINING" : "TMALL_DAILY_YESTERDAY_MISSING"),
    needsHuman: failure?.needsHuman ?? false,
    rowCount: totalRowCount,
    batchId: lastBatchId,
    historyMissingDates: olderThanDeadline(afterMissing),
  };
}

async function runProductMaster(options: RunnerDependencies, store: TmallStore, heartbeat: Heartbeat): Promise<SourceOutcome> {
  const runProductMasterStage = options.runProductMaster ?? runTmallProductMasterTerminalStage;
  try {
    // `runTmallProductMasterTerminalStage`'s own declared return type is
    // `Promise<{ ... } & { browserClosure }>` built from a `Record<string,
    // unknown>` local (its `status`/`ok` fields are not carried through to
    // its signature) -- narrow the one field this caller needs explicitly
    // rather than widening that pre-existing function's own signature,
    // which this unit does not otherwise touch (方案.md §4 item 3 "只移动不
    // 改逻辑").
    const result = await withStageHeartbeat(heartbeat, () => runProductMasterStage({ store, forced: false, mode: "direct_mtop" })) as unknown as { status: unknown };
    if (result.status === "not_due") {
      return { status: "duplicate", stage: "not_due", rowCount: 0 };
    }
    return { status: "imported", stage: "product_master", rowCount: 0 };
  } catch (error) {
    // AttemptNotCurrent must propagate with no report at all (every other
    // chain runner's shared contract) -- never swallowed into an ordinary
    // "failed" source outcome the way a real M-stage error is below.
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = classifyTmallDailyFailure(error, "PRODUCT_MASTER");
    return { status: "failed", stage: "product_master", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 };
  }
}

/**
 * Runs one claimed tmall_daily task end to end (方案.md §4):
 *
 * 1. Resolves the claimed store and the fixed deadline date for this logical
 *    run (`tmallDailyDeadlineDate(task.planDate)`), never real wall-clock
 *    "now" -- so a retry after midnight still targets the exact same window
 *    the first attempt did.
 * 2. `product_daily`/`promotion_daily`: a fresh coverage read, B+C+P for
 *    yesterday (a `history` task: the latest older days), then a recheck that
 *    decides completeness (see runProductAndPromotionDaily).
 * 3. `product_master`: cadence-gated M; `not_due` completes immediately with
 *    no M call, matching 方案.md's "节奏不到期 -> 直接完成".
 * 4. Every source granted by this claim (`task.sources`) runs independently;
 *    a source's own needs_human failure ends only that source, never the
 *    others -- the attempt's overall outcome still reports needs_human once
 *    any source hit one (方案.md §4 item 5), mirroring jd_products.
 * 5. The store's browser is always closed once at the very end, success or
 *    failure (方案.md §4 item 3's "无论成败最后关本店浏览器") -- in addition to
 *    whatever `runTmallProductMasterTerminalStage` or the promotion stage's
 *    own timeout handler already closed, since a product_daily-only failure
 *    (no M ever reached) would otherwise leave the browser open. Closing
 *    twice is harmless (`closeTmallWorkflowBrowser` reports
 *    `already_closed`).
 */
export async function runTmallDailyAutoimportTask(task: TmallDailyAutoimportTask, options: RunnerDependencies) {
  const progress: { step: TmallDailyStep } = { step: "TASK" };
  try {
    return await runTmallDailyAutoimportTaskUnguarded(task, options, progress);
  } catch (error) {
    await reportRunnerFailure(options, task, error, progress.step);
    throw error;
  }
}

async function runTmallDailyAutoimportTaskUnguarded(task: TmallDailyAutoimportTask, options: RunnerDependencies, progress: { step: TmallDailyStep }) {
  const baseUrl = (options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000").replace(/\/$/, "");
  const store = options.store ?? await getTmallStore(task.accountKey);
  if (store.storeKey !== task.accountKey) throw new Error("天猫每日自动导入任务店铺与受控账号不一致");
  const ensureSession = options.ensureSession ?? ensureTmallStoreAuthenticatedSession;
  const closeBrowser = options.closeBrowser ?? closeTmallWorkflowBrowser;
  const deadlineDate = tmallDailyDeadlineDate(task.planDate);

  await options.heartbeat();

  // Before any sign-in: while a person has this store's window open the task
  // waits for them. Closing the window, or the sign-in in it, continues the task.
  progress.step = "SESSION";
  try {
    await (options.clearLoginWindow ?? clearTmallLoginWindow)(store);
  } catch (error) {
    if (!(error instanceof TmallLoginWindowOpenError)) throw error;
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: tmallLoginWindowOpenCode });
    return { outcome: "needs_human" as const, errorClass: tmallLoginWindowOpenCode, importedSources: false, failedSources: true };
  }
  progress.step = "TASK";

  const dailySourcesRequested = task.sources.includes("product_daily") || task.sources.includes("promotion_daily");
  let anySucceeded = false;
  let firstErrorClass: string | undefined;
  let needsHumanErrorClass: string | undefined;

  try {
    if (dailySourcesRequested) {
      // 方案.md §4 item 2 "attempt 开始先做身份核验" -- the exact same
      // authenticated-session check the real n8n A stage runs before its own
      // first plan/fetch call.
      progress.step = "SESSION";
      await withStageHeartbeat(options.heartbeat, () => ensureSession(store.storeKey));
      progress.step = "TASK";
      const { product, promotion, needsHumanErrorClass: gapHumanErrorClass } = await runProductAndPromotionDaily(options, store, baseUrl, deadlineDate, task.scope ?? "daily", options.heartbeat);
      needsHumanErrorClass ??= gapHumanErrorClass;
      for (const [source, outcome] of [["product_daily", product], ["promotion_daily", promotion]] as const) {
        if (!task.sources.includes(source)) continue;
        if (outcome.status === "failed") {
          firstErrorClass ??= outcome.errorClass ?? failureCode("TMALL_DAILY", "TASK", undefined);
          if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
            stage: outcome.stage, errorClass: outcome.errorClass, rowCount: outcome.rowCount,
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
            ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
          });
        } else {
          anySucceeded = true;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: outcome.status,
            stage: outcome.stage, rowCount: outcome.rowCount, ...(outcome.errorClass ? { errorClass: outcome.errorClass } : {}),
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
            ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
          });
        }
      }
    }
    if (task.sources.includes("promotion_keyword")) {
      if (needsHumanErrorClass) {
        await options.report({
          kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "promotion_keyword", status: "failed",
          stage: "skipped_needs_human", errorClass: needsHumanErrorClass, rowCount: 0,
        });
      } else {
        if (!dailySourcesRequested) {
          progress.step = "SESSION";
          await withStageHeartbeat(options.heartbeat, () => ensureSession(store.storeKey));
          progress.step = "TASK";
        }
        const outcome = await runPromotionKeyword(options, store, baseUrl, deadlineDate, task.scope ?? "daily", options.heartbeat);
        if (outcome.status === "failed") {
          firstErrorClass ??= outcome.errorClass ?? failureCode("TMALL_DAILY", "TASK", undefined);
          if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "promotion_keyword", status: "failed",
            stage: outcome.stage, errorClass: outcome.errorClass, rowCount: outcome.rowCount,
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
            ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
          });
        } else {
          anySucceeded = true;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "promotion_keyword", status: outcome.status,
            stage: outcome.stage, rowCount: outcome.rowCount, ...(outcome.errorClass ? { errorClass: outcome.errorClass } : {}),
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
            ...(outcome.historyMissingDates ? { historyMissingDates: outcome.historyMissingDates } : {}),
          });
        }
      }
    }
    if (task.sources.includes("product_master")) {
      if (needsHumanErrorClass) {
        // 反审 2026-12 第 2 轮 应修5: a daily source already needs a human
        // (a session-level cause: wrong-store page, captcha, credential
        // rejected/locked, login state unresolved...) -- the shared
        // Chromium/千牛 session this store's M stage would also log back
        // into is already suspect, so running M here would just repeat the
        // same wall while re-risking a captcha/lockout. product_master is
        // reported failed under the exact same errorClass, never attempted.
        await options.report({
          kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "product_master", status: "failed",
          stage: "skipped_needs_human", errorClass: needsHumanErrorClass, rowCount: 0,
        });
      } else {
        const outcome = await runProductMaster(options, store, options.heartbeat);
        if (outcome.status === "failed") {
          firstErrorClass ??= outcome.errorClass ?? failureCode("TMALL_DAILY", "TASK", undefined);
          if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "product_master", status: "failed",
            stage: outcome.stage, errorClass: outcome.errorClass, rowCount: outcome.rowCount,
          });
        } else {
          anySucceeded = true;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: "product_master", status: outcome.status,
            stage: outcome.stage, rowCount: outcome.rowCount,
          });
        }
      }
    }
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    // A programming/config error (or a `report` call itself failing) outside
    // the per-source handling above: close the browser best-effort, then
    // propagate to runTmallDailyAutoimportTask's own catch, which reports a
    // final failure (reportRunnerFailure).
    await closeBrowser(store).catch(() => undefined);
    throw error;
  }

  // 方案.md §4 item 3 "无论成败最后关本店浏览器" -- product_master's own
  // runTmallProductMasterTerminalStage already closed it when that source
  // ran; this call is a harmless no-op (`already_closed`) in that case and
  // the only closure at all when only product_daily/promotion_daily ran (or
  // failed before product_master was ever reached).
  await closeBrowser(store).catch(() => undefined);

  const anyFailed = firstErrorClass !== undefined;
  const outcome: FinalOutcome = needsHumanErrorClass ? "needs_human" : !anyFailed ? "finished" : anySucceeded ? "finished" : "failed";
  const finalErrorClass = needsHumanErrorClass ?? firstErrorClass;
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(finalErrorClass ? { errorClass: finalErrorClass } : {}) });
  if (outcome === "finished" && !anyFailed && (task.scope ?? "daily") === "daily") await options.afterFinished?.(store).catch(() => undefined);
  return { outcome, ...(finalErrorClass ? { errorClass: finalErrorClass } : {}), importedSources: anySucceeded, failedSources: anyFailed };
}
