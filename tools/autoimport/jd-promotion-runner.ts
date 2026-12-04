import { readFile } from "node:fs/promises";

import { getJdProfilesStatus } from "../jd-n8n-pipeline";
import {
  normalizeLocalBaseUrl,
  runJdPromotionExport,
  shanghaiYesterday,
  verifyJdPromotionPublishedBatch,
  type JdPromotionExportResult,
} from "../jd-promotion-export";
import { fetchJdPromotionCoverage, planJdPromotionMissingDates, parseJdPromotionStoreKeyHeader, jdPromotionStoreKeys, type JdPromotionStoreKey } from "../jd-promotion-n8n-pipeline";
import { inspectJdPromotionCsv } from "../../lib/jd/promotion-report";
import { getJdStore, type JdStore } from "../../lib/jd/store-registry";
import { isJdChromiumRunLockBusyError } from "../../lib/jd/chromium-run-lock";

/** The front door (`tools/tmall-isolated-helper.ts`) only forwards header-only business
 * requests (no body) to the claimed worker thread. The scheduler therefore passes the
 * claimed task's identity through these headers rather than a JSON body, the same shape
 * `tools/autoimport/jd-logistics-runner.ts` uses for jd-logistics. */
export const jdPromotionAutoimportRoute = "/jd-promotion/autoimport-run";
export const jdPromotionAutoimportLogicalRunIdHeader = "x-teruisi-autoimport-logical-run-id";
export const jdPromotionAutoimportAttemptIdHeader = "x-teruisi-autoimport-attempt-id";
export const jdPromotionAutoimportRuleKeyHeader = "x-teruisi-autoimport-rule-key";
export const jdPromotionAutoimportChainHeader = "x-teruisi-autoimport-chain";
export const jdPromotionAutoimportAccountKeyHeader = "x-teruisi-autoimport-account-key";
export const jdPromotionAutoimportPlanDateHeader = "x-teruisi-autoimport-plan-date";
export const jdPromotionAutoimportSourcesHeader = "x-teruisi-autoimport-sources";
// jd_promotion rules only ever grant/complete the single `daily_gap` source
// (方案.md §3 item 1); this header always carries exactly that one value, kept
// only for shape parity with jd-logistics-runner's multi-source header and so
// a future second source would not require a header-shape change.
export const jdPromotionAutoimportCompletedSourcesHeader = "x-teruisi-autoimport-completed-sources";

function headerString(value: string | string[] | undefined, pattern: RegExp) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function validDate(value: string) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
}

export const jdPromotionAutoimportSource = "daily_gap" as const;

export type JdPromotionAutoimportTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: JdPromotionStoreKey; planDate: string;
  sources: readonly ["daily_gap"];
  completedSources: readonly [];
};

/** Parses and fully validates the claimed task's identity from request headers.
 * Returns null on any malformed or out-of-range field; the caller must treat that
 * as a 400, never attempt a partial task. jd_promotion's sources/completedSources
 * are always exactly `["daily_gap"]`/`[]` -- the headers are still read and
 * validated (not just assumed) so a stale/widened claim can never silently grant
 * a scope this runner does not understand. */
export function parseJdPromotionAutoimportTaskHeaders(headers: Record<string, string | string[] | undefined>): JdPromotionAutoimportTask | null {
  const logicalRunId = headerString(headers[jdPromotionAutoimportLogicalRunIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const attemptId = headerString(headers[jdPromotionAutoimportAttemptIdHeader], /^[A-Za-z0-9._:-]{1,96}$/);
  const ruleKey = headerString(headers[jdPromotionAutoimportRuleKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const chain = headerString(headers[jdPromotionAutoimportChainHeader], /^[a-z0-9_]{1,64}$/);
  const accountKeyRaw = headerString(headers[jdPromotionAutoimportAccountKeyHeader], /^[a-z0-9][a-z0-9-]{0,63}$/);
  const planDate = headerString(headers[jdPromotionAutoimportPlanDateHeader], /^\d{4}-\d{2}-\d{2}$/);
  const rawSources = headers[jdPromotionAutoimportSourcesHeader];
  const rawCompletedSources = headers[jdPromotionAutoimportCompletedSourcesHeader];
  if (!logicalRunId || !attemptId || !ruleKey || !chain || chain !== "jd_promotion" || !accountKeyRaw
    || !jdPromotionStoreKeys.includes(accountKeyRaw as JdPromotionStoreKey)
    || !planDate || !validDate(planDate) || rawSources !== jdPromotionAutoimportSource
    || !(rawCompletedSources === undefined || rawCompletedSources === "")) return null;
  return {
    logicalRunId, attemptId, ruleKey, chain, accountKey: accountKeyRaw as JdPromotionStoreKey, planDate,
    sources: [jdPromotionAutoimportSource] as const, completedSources: [] as const,
  };
}

// 方案.md §3 item 1 / backend/workflow/autoimport.py report_source's
// docstring: jd_promotion's single daily_gap source reports exactly once per
// attempt (never per-date), so unlike jd-logistics-runner this status set
// adds "partial" -- some but not all of this attempt's missing dates
// succeeded.
export type SourceReportStatus = "imported" | "duplicate" | "partial" | "failed";
export type FinalOutcome = "finished" | "failed" | "needs_human";
export type ReportSourceEvent = {
  kind: "source"; logicalRunId: string; attemptId: string; source: "daily_gap"; status: SourceReportStatus;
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
 * no final report -- mirroring jd-logistics-runner's AttemptNotCurrent. */
export class AttemptNotCurrent extends Error {
  constructor() { super("JD_PROMOTION_AUTOIMPORT_ATTEMPT_NOT_CURRENT"); }
}

type RunnerDependencies = {
  root: string; baseUrl?: string; now?: Date; request?: typeof fetch;
  store?: JdStore;
  exporter?: (options: Parameters<typeof runJdPromotionExport>[0]) => Promise<JdPromotionExportResult>;
  profileStatus?: (stores: readonly JdStore[]) => Promise<"ready" | "missing" | "invalid">;
  report: Reporter; heartbeat: Heartbeat;
};

/** Stable per-rule-and-date run id (not per-attempt): `jd-promotion-export.ts`'s
 * own manifest/download-task recovery (its "禁止重建" guard) is keyed entirely by
 * this runId, stored at a fixed path (`outputs/jd-promotion-export/manifest-
 * <runId>.json`) independent of any attemptId. Keeping this stable across a
 * heartbeat-stale reclaim or an hourly retry is what lets a retried attempt
 * resume the same in-flight JD download task instead of creating a new one.
 * Must satisfy jd-promotion-export.ts's own `validRunId` (`^[A-Za-z0-9._-]
 * {1,96}$`) -- ruleKey is already restricted to `[a-z0-9-]` and the date
 * suffix only adds digits, so the composed id always matches. */
export function dailyAutoimportRunId(ruleKey: string, date: string) {
  const suffix = `-${date.replaceAll("-", "")}`;
  return `${ruleKey.slice(0, 96 - suffix.length)}${suffix}`;
}

function securityVerificationNeedsHuman(error: unknown) {
  return error instanceof Error && /安全验证|验证码|人机验证|滑块验证|访问验证|登录身份不一致/.test(error.message);
}

/** "禁止重建"/"禁止重复创建"/"清单保留" -- jd-promotion-export.ts's own
 * duplicate-download-task guard (createOrResumeDownloadTask's two throw
 * sites). Matches tools/n8n-hourly-retry-policy.mjs's existing terminal
 * pattern for the same literal phrase (see that file's "禁止重建" comment)
 * so the two callers cannot drift on which phrase means "stop, do not
 * retry, a JD download task may already exist". */
function downloadTaskUnresolvedNeedsHuman(error: unknown) {
  return error instanceof Error && /清单保留，禁止重(?:建|复创建)/.test(error.message);
}

function errorCode(error: unknown): string {
  if (securityVerificationNeedsHuman(error)) return "JD_PROMOTION_LOGIN_MANUAL_ACTION";
  if (downloadTaskUnresolvedNeedsHuman(error)) return "JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_MANUAL_ACTION";
  return "JD_PROMOTION_AUTOIMPORT_FAILED";
}

function needsHuman(error: unknown) {
  return securityVerificationNeedsHuman(error) || downloadTaskUnresolvedNeedsHuman(error);
}

/** Any exception that escapes the gap-scan/day-loop below -- a store/config
 * problem before any date is attempted, a programming/contract error, or an
 * aggregate `report kind=source` call itself failing over HTTP after the day
 * loop already finished -- must still produce a final report before
 * propagating, so a crash never leaves the backend's attempt stuck `running`
 * until the 15-minute heartbeat-stale reclaim. `AttemptNotCurrent` is the one
 * exception that must NOT be reported at all (this attempt has already been
 * superseded). Mirrors jd-logistics-runner's reportRunnerFailure. Never sends
 * its own `kind=source` call: when this fires before the day loop ever
 * reported anything, the daily_gap row simply stays at its import_status
 * default ("not_started"), and _finalize_logical_run's `outcome="failed"`
 * (no fully_succeeded/any_progress row) lands this run on `failed` -- the
 * same terminal state a source report would have produced, with one fewer
 * best-effort call that could itself fail. */
async function reportRunnerFailure(options: Pick<RunnerDependencies, "report">, task: JdPromotionAutoimportTask, error: unknown) {
  if (error instanceof AttemptNotCurrent) return;
  try {
    await options.report({
      kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId,
      outcome: needsHuman(error) ? "needs_human" : "failed", errorClass: errorCode(error),
    });
  } catch { /* best-effort: the backend's own heartbeat-stale reclaim covers a lost report. */ }
}

/** Runs one claimed jd_promotion task end to end: look up today's date gap for
 * the rule's store (fetchJdPromotionCoverage + planJdPromotionMissingDates, the
 * exact functions the legacy n8n B node plan step uses), then export/import one
 * day at a time via runJdPromotionExport, heartbeating before each day and
 * re-verifying each imported day's file hash/row count/account set plus its
 * published batch (mirroring verifyJdPromotionN8nPlan's per-result recheck),
 * then a final coverage re-check, then exactly one `report kind=source`
 * (方案.md §3 item 1: "所有日期结束后 report 一次 source") followed by one
 * `report kind=final`.
 *
 * No manifest/plan state of its own: recovery across a reclaimed/retried
 * attempt comes entirely from jd-promotion-export.ts's own runId-keyed
 * manifest (see dailyAutoimportRunId) -- a retried attempt simply re-queries
 * the gap (via coverage, not backend per-source state, since there is only
 * one source row) and only imports whatever is still missing.
 */
export async function runJdPromotionAutoimportTask(task: JdPromotionAutoimportTask, options: RunnerDependencies) {
  try {
    return await runJdPromotionAutoimportTaskUnguarded(task, options);
  } catch (error) {
    await reportRunnerFailure(options, task, error);
    throw error;
  }
}

async function runJdPromotionAutoimportTaskUnguarded(task: JdPromotionAutoimportTask, options: RunnerDependencies) {
  const baseUrl = normalizeLocalBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const store = options.store ?? await getJdStore(parseJdPromotionStoreKeyHeader(task.accountKey));
  if (store.storeKey !== task.accountKey) throw new Error("京准通自动导入任务店铺与受控账号不一致");
  const now = options.now ?? new Date();
  const yesterday = shanghaiYesterday(now);
  const scannedStartDate = store.promotionInitialStartDate;
  if (!scannedStartDate) throw new Error("京准通工作流店铺缺少推广缺口扫描起始日");
  if (scannedStartDate > yesterday) {
    // Nothing to scan yet (store onboarded after yesterday); treat as no gap.
    await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdPromotionAutoimportSource, status: "duplicate", stage: "no_gap" });
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "finished" });
    return { outcome: "finished" as const, importedDates: [], failedDates: [] };
  }
  const coverage = await fetchJdPromotionCoverage({ baseUrl, store, startDate: scannedStartDate, endDate: yesterday, request: options.request });
  // 单轮缺口上限沿用现有常量 (maximumMissingDatesPerRun = 31)，不传 maximumDates 覆盖。
  const missing = planJdPromotionMissingDates({ startDate: scannedStartDate, endDate: yesterday, coveredDates: coverage });
  if (missing.dates.length === 0) {
    // No gap at all -> finished with no date, never starting Chromium (方案.md §3 item 1).
    await options.report({ kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdPromotionAutoimportSource, status: "duplicate", stage: "no_gap" });
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "finished" });
    return { outcome: "finished" as const, importedDates: [], failedDates: [] };
  }
  const profiles = await (options.profileStatus ?? getJdProfilesStatus)([store]);
  if (profiles !== "ready") throw new Error(`京准通受控 Chromium 或 ${store.browser.profileName} 缺失、结构无效`);
  const importedDates: string[] = [];
  const failedDates: string[] = [];
  const batchIds: string[] = [];
  let totalRowCount = 0;
  let lastRawFileSha256: string | undefined;
  let haltedForHuman: string | undefined;
  for (const date of missing.dates) {
    if (haltedForHuman) break;
    await options.heartbeat(); // throws AttemptNotCurrent on 409; propagates with no report at all.
    const runId = dailyAutoimportRunId(task.ruleKey, date);
    try {
      const result = await (options.exporter ?? runJdPromotionExport)({
        storeKey: store.storeKey, startDate: date, endDate: date, baseUrl, runId,
        visibleRecovery: false, interactiveLogin: false,
      });
      // C 复核: re-read the saved file and recompute its hash/row count/account
      // set independently of the exporter's own self-reported values, then
      // re-check the published batch -- the same two checks
      // verifyJdPromotionN8nPlan runs per result.
      const bytes = new Uint8Array(await readFile(result.savedPath));
      const inspection = inspectJdPromotionCsv(bytes, result.startDate, result.endDate);
      if (inspection.sha256 !== result.sha256 || inspection.rowCount !== result.rowCount
        || inspection.accountNicknames.join("\u001f") !== result.accountNicknames.join("\u001f")) {
        throw new Error("京准通自动导入复核的文件哈希、行数或账户集合与导出结果不一致");
      }
      await verifyJdPromotionPublishedBatch({
        storeKey: store.storeKey, startDate: date, endDate: date, baseUrl, runId,
        visibleRecovery: false, interactiveLogin: false,
      }, store, result.importResult, options.request ?? fetch);
      importedDates.push(date);
      batchIds.push(result.importResult.batchId);
      totalRowCount += result.rowCount;
      lastRawFileSha256 = result.sha256;
    } catch (error) {
      if (error instanceof AttemptNotCurrent) throw error;
      if (isJdChromiumRunLockBusyError(error) && importedDates.length === 0) {
        await options.report({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason: "lock_busy" });
        return { outcome: "abandoned" as const, reason: "lock_busy" as const };
      }
      const code = errorCode(error);
      console.error(`[autoimport] source failed logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} source=${jdPromotionAutoimportSource} stage=${date} errorClass=${code}`);
      failedDates.push(date);
      if (needsHuman(error)) haltedForHuman = code;
    }
  }
  if (haltedForHuman) {
    await options.report({
      kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdPromotionAutoimportSource,
      status: importedDates.length > 0 ? "partial" : "failed", stage: missing.dates.at(-1) ?? "", errorClass: haltedForHuman,
      ...(lastRawFileSha256 ? { rawFileSha256: lastRawFileSha256 } : {}), rowCount: totalRowCount,
      ...(batchIds.at(-1) ? { batchId: batchIds.at(-1) } : {}),
      successDateCount: importedDates.length, failedDateCount: failedDates.length, batchIds,
    });
    await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: haltedForHuman });
    return { outcome: "needs_human" as const, errorClass: haltedForHuman, importedDates, failedDates };
  }
  // Final coverage re-check (方案.md §3 item 1 "最后再查一次 coverage 确认补齐"),
  // same two functions as the gap scan above.
  let finalGapRemaining = failedDates.length > 0;
  if (importedDates.length > 0) {
    try {
      const recheckCoverage = await fetchJdPromotionCoverage({ baseUrl, store, startDate: scannedStartDate, endDate: yesterday, request: options.request });
      const recheck = planJdPromotionMissingDates({
        startDate: scannedStartDate, endDate: yesterday, coveredDates: recheckCoverage,
        maximumDates: Math.max(1, missing.dates.length + missing.deferredDateCount),
      });
      finalGapRemaining = recheck.dates.length > 0;
    } catch {
      // Coverage re-check itself failing does not change the per-date outcomes
      // already reported; fall back to "any date failed this attempt".
      finalGapRemaining = failedDates.length > 0;
    }
  }
  const status: SourceReportStatus = importedDates.length === 0 ? "failed" : finalGapRemaining ? "partial" : "duplicate";
  await options.report({
    kind: "source", logicalRunId: task.logicalRunId, attemptId: task.attemptId, source: jdPromotionAutoimportSource,
    status, stage: missing.dates.at(-1) ?? "",
    ...(lastRawFileSha256 ? { rawFileSha256: lastRawFileSha256 } : {}), rowCount: totalRowCount,
    ...(batchIds.at(-1) ? { batchId: batchIds.at(-1) } : {}),
    successDateCount: importedDates.length, failedDateCount: failedDates.length, batchIds,
    ...(failedDates.length > 0 ? { errorClass: "JD_PROMOTION_AUTOIMPORT_FAILED" } : {}),
  });
  const outcome: FinalOutcome = importedDates.length === 0 ? "failed" : "finished";
  await options.report({ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome });
  return { outcome, importedDates, failedDates };
}
