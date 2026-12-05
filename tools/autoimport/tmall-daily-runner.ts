import path from "node:path";

import { getTmallStore, type TmallStore } from "../../lib/netshop/tmall-store-registry";
import {
  ensureTmallStoreAuthenticatedSession,
} from "../tmall-product-master-export";
import { runTmallDirectPromotionStage } from "../tmall-direct-promotion-export";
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
import { planTmallDailyGaps } from "../tmall-daily-gap-plan";
import { fetchTmallPromotionCoverage } from "../tmall-promotion-export";
import { TmallAlimamaLoginInspectionError } from "../tmall-saved-login";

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

export const tmallDailySources = ["product_daily", "promotion_daily", "product_master"] as const;
export type TmallDailySource = (typeof tmallDailySources)[number];

/** Single self-contained route (plan B autoimport task), mirroring
 * `jdProductsHelperRequestError`'s own narrow single-route contract: this
 * only ever admits a fresh claim that has not started anything else in this
 * store's Tmall slot. Unlike the n8n A/B/C/P/N/M stage machine, there is no
 * `stage` precondition beyond "claimed and idle" -- the whole attempt runs
 * inside this one call. */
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
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey, planDate,
    sources: sources as TmallDailySource[], completedSources: completedSources as TmallDailySource[],
  };
}

export type SourceReportStatus = "imported" | "duplicate" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: TmallDailySource; status: SourceReportStatus;
  stage: string; errorClass?: string; rowCount?: number; batchId?: string;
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

/** Every attempt most-recently-seen-first fixed error-code vocabulary this
 * runner can throw on its own (not from a deeper library call whose message
 * is matched by `classifyTmallDailyFailure` instead). */
const tmallDailyGenericFailureCode = "TMALL_DAILY_AUTOIMPORT_FAILED";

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

/** 方案.md §4 item 4 "需人工" list, adapted from
 * `tools/n8n-hourly-retry-policy.mjs`'s `terminalFailurePatterns` to this
 * runner's own narrower vocabulary (every string this runner can actually
 * see: `waiting_login`-prefixed errors from `tmall-saved-login.ts`/
 * `tmall-product-master-export.ts`/`tmall-promotion-export.ts`/
 * `tmall-direct-product-master-export.ts`, the `report_submitting`/
 * `batch_submitting` undecided-submission guards, and the direct P/M
 * deterministic-content-check failures). Matched only against the error's
 * own message (never a stack trace scan) -- every Tmall export function in
 * this codebase already throws a single-line `Error` with no multi-line
 * stack content baked into the message itself, unlike the JD chains' own
 * subprocess-stderr-tail problem (see jd-products-runner.ts's
 * `lastErrorLine` for why that one needs it).
 *
 * `SOURCE_NOT_READY` is deliberately NOT in this list (方案.md §4 item 4:
 * "SOURCE_NOT_READY（NO_DATA_ROWS/MISSING_EXPECTED_DATES，改为普通失败）") --
 * `classifyTmallDailyFailure` below checks for it first and always returns
 * ordinary-failure before this function is ever consulted for that error. */
const tmallDailyNeedsHumanPatterns: readonly RegExp[] = [
  // tools/tmall-saved-login.ts / tools/tmall-product-master-export.ts /
  // tools/tmall-promotion-export.ts / tools/tmall-direct-product-master-export.ts:
  // DPAPI auto-login failed, session absent, captcha/security verification,
  // credential rejected or locked.
  /waiting_login/u,
  // tools/tmall-promotion-export.ts / tools/tmall-direct-promotion-export.ts:
  // report submit result undecided -- remote may already have accepted the
  // click; an automatic resend could duplicate the report request.
  /report_submitting/u,
  // tools/tmall-direct-product-master-export.ts: batch submit result
  // undecided -- same "remote may already have accepted it" reasoning as
  // report_submitting, for the MTOP batch export instead.
  /batch_submitting/u,
  // tools/tmall-promotion-export.ts prepareTmallPromotionRows (丽力) / tools/
  // tmall-direct-product-master-export.ts batch readback (拓丰) / direct P/M
  // active-manifest evidence mismatch: a deterministic content check on an
  // already-downloaded file failed -- retrying without human inspection
  // would just fail identically every time while re-risking a captcha.
  /天猫商品报表计划维度包含非商品主体|天猫商品报表缺少有效商品\s*ID|商品\s*ID\s*集合与提交批次不一致|与活动清单证据(?:数量)?不一致/u,
  // tools/tmall-sycm-cookie-pipeline.ts classifySycmInspectionErrors: a
  // genuinely malformed/corrupted XLS (not the SOURCE_NOT_READY carve-out).
  /生意参谋 XLS 内容校验失败/u,
];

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
 * text, since it is a typed, already-narrow signal on its own. */
export function classifyTmallDailyFailure(error: unknown): ClassifiedFailure {
  const message = error instanceof Error ? error.message : String(error);
  if ((error instanceof TmallPipelineError && error.code === "SOURCE_NOT_READY") || /^SOURCE_NOT_READY[：:]/u.test(message)) {
    return { errorClass: "TMALL_DAILY_SOURCE_NOT_READY", needsHuman: false };
  }
  if (error instanceof TmallAlimamaLoginInspectionError) {
    return { errorClass: "TMALL_DAILY_LOGIN_MANUAL_ACTION", needsHuman: true };
  }
  if (tmallDailyNeedsHumanPatterns.some((pattern) => pattern.test(message))) {
    return { errorClass: "TMALL_DAILY_LOGIN_MANUAL_ACTION", needsHuman: true };
  }
  return { errorClass: tmallDailyGenericFailureCode, needsHuman: false };
}

/** Heartbeats once immediately, then once a minute while `work` runs (方案.md
 * §4 item 4: "每阶段开始前一次，运行期间每分钟一次") -- mirrors every other
 * chain runner's `withSubprocessHeartbeat`. A ticker tick that throws
 * AttemptNotCurrent is swallowed (best-effort); only the leading heartbeat
 * call and `work`'s own internal heartbeat calls (if any) are allowed to
 * actually stop this stage via a thrown AttemptNotCurrent. */
async function withStageHeartbeat<T>(heartbeat: Heartbeat, work: () => Promise<T>): Promise<T> {
  await heartbeat();
  const timer = setInterval(() => { void heartbeat().catch(() => undefined); }, 60_000);
  try {
    return await work();
  } finally {
    clearInterval(timer);
  }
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
  runProductMaster?: typeof runTmallProductMasterTerminalStage;
  closeBrowser?: typeof closeTmallWorkflowBrowser;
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
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: TmallDailyAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  const classified = classifyTmallDailyFailure(error);
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: classified.needsHuman ? "needs_human" : "failed", errorClass: classified.errorClass,
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

type SourceOutcome = { status: SourceReportStatus; stage: string; errorClass?: string; rowCount: number; batchId?: string; needsHuman?: boolean };

/** Runs `product_daily`/`promotion_daily` for one attempt (方案.md §4 item 2):
 * reads coverage fresh, selects the earliest missing day(s) (near-七日
 * window, at most 2 gap days this attempt), and for each selected day runs
 * B (fetch) + C (import) + P (promotion) in that order -- the exact sequence
 * the real n8n A/B/C/P/N loop already runs per day, just driven here from a
 * plain loop instead of the `/next-day` stage machine. Re-reads coverage
 * once every selected day has been attempted; only a clean recheck with zero
 * remaining gap across the full seven-day window counts this source as
 * complete for today. `product_daily`/`promotion_daily` share one physical
 * B/C/P loop (b/c always produce commodity-daily coverage, P always produces
 * promotion coverage in the same call) but are reported as two independent
 * sources, matching 方案.md §4 item 1's two listed sources -- both report the
 * same per-day outcome, since a day's B/C failure also prevents its own P
 * from ever running, and a day's P failure cannot un-import its own B/C. */
async function runProductAndPromotionDaily(
  options: RunnerDependencies, store: TmallStore, baseUrl: string, deadlineDate: string, heartbeat: Heartbeat,
): Promise<{ product: SourceOutcome; promotion: SourceOutcome }> {
  const plan = options.plan ?? planCommand;
  const doFetch = options.fetch ?? fetchCommand;
  const doImport = options.import ?? importCommand;
  const runPromotion = options.runPromotion ?? runTmallDirectPromotionStage;
  const fetchCoverage = options.fetchCoverage ?? fetchTmallPromotionCoverage;
  const request = options.request ?? fetch;
  const maximumGapDaysThisAttempt = 2;

  if (!store.initialStartDate) throw new Error("天猫店铺尚未配置起始日期，拒绝任务表每日任务");
  const windowStart = tmallDailyLookbackStart(deadlineDate, store.initialStartDate);
  const readCoverage = () => fetchCoverage({ baseUrl, store, startDate: windowStart, endDate: deadlineDate, request });

  let coverage: Awaited<ReturnType<typeof fetchTmallPromotionCoverage>>;
  try {
    coverage = await readCoverage();
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = classifyTmallDailyFailure(error);
    return {
      product: { status: "failed", stage: "coverage_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 },
      promotion: { status: "failed", stage: "coverage_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: 0 },
    };
  }
  let gaps = planTmallDailyGaps({
    startDate: windowStart, endDate: deadlineDate,
    productDailyDates: coverage.productDailyDates, promotionDates: coverage.promotionDates,
    maximumDays: maximumGapDaysThisAttempt,
  });
  if (gaps.selectedDates.length === 0) {
    return {
      product: { status: "duplicate", stage: "no_gap", rowCount: 0 },
      promotion: { status: "duplicate", stage: "no_gap", rowCount: 0 },
    };
  }

  let totalRowCount = 0;
  let lastBatchId: string | undefined;
  let failure: ClassifiedFailure | null = null;
  let failureStage = "";
  for (const businessDate of gaps.selectedDates) {
    try {
      await withStageHeartbeat(heartbeat, async () => {
        const planResult = await plan(["--store-key", store.storeKey, "--max-days", "1", "--start-date", businessDate, "--end-date", businessDate]);
        const fetchResult = await doFetch(["--plan-base64", planResult.planPathBase64], store.storeKey);
        const importResult = await doImport(["--manifest-base64", fetchResult.manifestPathBase64], store.storeKey);
        for (const batch of (importResult.batches ?? []) as Array<{ batchId?: string; rowCount?: number }>) {
          if (batch.batchId) lastBatchId = batch.batchId;
          if (typeof batch.rowCount === "number") totalRowCount += batch.rowCount;
        }
      });
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      failure = classifyTmallDailyFailure(error);
      failureStage = "product_daily";
      break;
    }
    try {
      await withStageHeartbeat(heartbeat, () => runTmallPromotionStageWithTimeout(
        (signal) => runPromotion({ ...getTmallPromotionStageOptions(store.storeKey, [businessDate], { startDate: windowStart, endDate: deadlineDate }), signal }),
        { timeoutMs: tmallPromotionStageTimeoutMs, onTimeout: async () => { await (options.closeBrowser ?? closeTmallWorkflowBrowser)(store); } },
      ));
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      failure = classifyTmallDailyFailure(error);
      failureStage = "promotion_daily";
      break;
    }
  }

  if (failure) {
    return {
      product: failureStage === "product_daily"
        ? { status: "failed", stage: "product_daily", errorClass: failure.errorClass, needsHuman: failure.needsHuman, rowCount: totalRowCount, batchId: lastBatchId }
        : { status: "imported", stage: "product_daily", rowCount: totalRowCount, batchId: lastBatchId },
      promotion: { status: "failed", stage: "promotion_daily", errorClass: failure.errorClass, needsHuman: failure.needsHuman, rowCount: totalRowCount, batchId: lastBatchId },
    };
  }

  // 方案.md §4 item 2 "结束后重读覆盖无缺口才算完成" -- the *full* seven-day
  // window, not just the days this attempt happened to touch, since a
  // earlier attempt's partial progress plus this attempt's own 2-day budget
  // may still not cover every gap in the window.
  let recheck: Awaited<ReturnType<typeof fetchTmallPromotionCoverage>>;
  try {
    recheck = await readCoverage();
  } catch (error) {
    if (error instanceof AttemptNotCurrent) throw error;
    const classified = classifyTmallDailyFailure(error);
    return {
      product: { status: "failed", stage: "coverage_recheck_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: totalRowCount, batchId: lastBatchId },
      promotion: { status: "failed", stage: "coverage_recheck_unavailable", errorClass: classified.errorClass, needsHuman: classified.needsHuman, rowCount: totalRowCount, batchId: lastBatchId },
    };
  }
  gaps = planTmallDailyGaps({
    startDate: windowStart, endDate: deadlineDate,
    productDailyDates: recheck.productDailyDates, promotionDates: recheck.promotionDates,
    maximumDays: maximumGapDaysThisAttempt,
  });
  const remaining = [...new Set([...gaps.missingProductDates, ...gaps.missingPromotionDates])].sort();
  if (remaining.length > 0) {
    const errorClass = `TMALL_DAILY_GAP_REMAINING:${remaining.join(",")}`.slice(0, 120);
    return {
      product: { status: "failed", stage: "product_daily", errorClass, rowCount: totalRowCount, batchId: lastBatchId },
      promotion: { status: "failed", stage: "promotion_daily", errorClass, rowCount: totalRowCount, batchId: lastBatchId },
    };
  }
  return {
    product: { status: "imported", stage: "product_daily", rowCount: totalRowCount, batchId: lastBatchId },
    promotion: { status: "imported", stage: "promotion_daily", rowCount: totalRowCount, batchId: lastBatchId },
  };
}

/** 方案.md §1/§4 item 2: the planner always looks at a fixed near-七日 window
 * ending at the deadline date, clamped to the store's own registered start
 * date -- mirrors `resolveTmallDailyPlanRange`'s own clamp, computed here
 * directly against the fixed `deadlineDate` (not real "now") so a retry
 * after midnight still uses the exact same window as the first attempt. */
function tmallDailyLookbackStart(deadlineDate: string, initialStartDate: string): string {
  const lookbackDays = 7;
  const windowStart = new Date(Date.parse(`${deadlineDate}T00:00:00Z`) - (lookbackDays - 1) * 86_400_000).toISOString().slice(0, 10);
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
    const classified = classifyTmallDailyFailure(error);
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
 * 2. `product_daily`/`promotion_daily`: a fresh coverage read, up to two gap
 *    days' worth of B+C+P this attempt, then a recheck -- complete only once
 *    the full seven-day window has no remaining gap.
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
  try {
    return await runTmallDailyAutoimportTaskUnguarded(task, options);
  } catch (error) {
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runTmallDailyAutoimportTaskUnguarded(task: TmallDailyAutoimportTask, options: RunnerDependencies) {
  const baseUrl = (options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000").replace(/\/$/, "");
  const store = options.store ?? await getTmallStore(task.accountKey);
  if (store.storeKey !== task.accountKey) throw new Error("天猫每日自动导入任务店铺与受控账号不一致");
  const ensureSession = options.ensureSession ?? ensureTmallStoreAuthenticatedSession;
  const closeBrowser = options.closeBrowser ?? closeTmallWorkflowBrowser;
  const deadlineDate = tmallDailyDeadlineDate(task.planDate);

  await options.heartbeat();

  const dailySourcesRequested = task.sources.includes("product_daily") || task.sources.includes("promotion_daily");
  let anySucceeded = false;
  let anyFailed = false;
  let needsHumanErrorClass: string | undefined;

  try {
    if (dailySourcesRequested) {
      // 方案.md §4 item 2 "attempt 开始先做身份核验" -- the exact same
      // authenticated-session check the real n8n A stage runs before its own
      // first plan/fetch call.
      await withStageHeartbeat(options.heartbeat, () => ensureSession(store.storeKey));
      const { product, promotion } = await runProductAndPromotionDaily(options, store, baseUrl, deadlineDate, options.heartbeat);
      for (const [source, outcome] of [["product_daily", product], ["promotion_daily", promotion]] as const) {
        if (!task.sources.includes(source)) continue;
        if (outcome.status === "failed") {
          anyFailed = true;
          if (outcome.needsHuman) needsHumanErrorClass = outcome.errorClass;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: "failed",
            stage: outcome.stage, errorClass: outcome.errorClass, rowCount: outcome.rowCount,
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
          });
        } else {
          anySucceeded = true;
          await options.report({
            kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source, status: outcome.status,
            stage: outcome.stage, rowCount: outcome.rowCount,
            ...(outcome.batchId ? { batchId: outcome.batchId } : {}),
          });
        }
      }
    }
    if (task.sources.includes("product_master")) {
      const outcome = await runProductMaster(options, store, options.heartbeat);
      if (outcome.status === "failed") {
        anyFailed = true;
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

  const outcome: FinalOutcome = needsHumanErrorClass ? "needs_human" : !anyFailed ? "finished" : anySucceeded ? "finished" : "failed";
  const finalErrorClass = needsHumanErrorClass ?? (anyFailed ? tmallDailyGenericFailureCode : undefined);
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome,
    ...(finalErrorClass ? { errorClass: finalErrorClass } : {}) });
  return { outcome, ...(finalErrorClass ? { errorClass: finalErrorClass } : {}), importedSources: anySucceeded, failedSources: anyFailed };
}
