import { beginClaim, readAutomationDrain } from "../automation-drain";
import type { RunInternalTask } from "../tmall-isolated-helper";
import type { HelperRecovery } from "./helper-recovery";
import { createKeepAwake, createWakeGuard, type KeepAwake, type WakeGuard } from "./sleep-guard";
import { autoimportTaskScopeHeader } from "./task-scope";
import { customerServiceStoreHeader } from "../../lib/jd/customer-service-stores";
import { jdSelfOperatedAutoimportRoute, jdSelfOperatedAutoimportTaskHeader } from "./jd-self-operated-runner";
import { jdLogisticsAutoimportRoute, jdLogisticsAutoimportAccountKeyHeader, jdLogisticsAutoimportAttemptIdHeader, jdLogisticsAutoimportChainHeader,
  jdLogisticsAutoimportRefreshSourcesHeader, jdLogisticsAutoimportCompletedSourcesHeader, jdLogisticsAutoimportLogicalRunIdHeader, jdLogisticsAutoimportPlanDateHeader, jdLogisticsAutoimportRuleKeyHeader,
  jdLogisticsAutoimportSourcesHeader, type AutoimportJdLogisticsTask } from "./jd-logistics-runner";
import { jdPromotionAutoimportRoute, jdPromotionAutoimportAccountKeyHeader, jdPromotionAutoimportAttemptIdHeader, jdPromotionAutoimportChainHeader,
  jdPromotionAutoimportCompletedSourcesHeader, jdPromotionAutoimportLogicalRunIdHeader, jdPromotionAutoimportPlanDateHeader, jdPromotionAutoimportRuleKeyHeader,
  jdPromotionAutoimportSourcesHeader, type JdPromotionAutoimportTask } from "./jd-promotion-runner";
import { jdMarketAutoimportRoute, jdMarketAutoimportAccountKeyHeader, jdMarketAutoimportAttemptIdHeader, jdMarketAutoimportChainHeader,
  jdMarketAutoimportCompletedSourcesHeader, jdMarketAutoimportLogicalRunIdHeader, jdMarketAutoimportPlanDateHeader, jdMarketAutoimportRuleKeyHeader,
  jdMarketAutoimportSourcesHeader, type JdMarketAutoimportTask } from "./jd-market-runner";
import { jdCustomerServiceAutoimportRoute, jdCustomerServiceAutoimportAccountKeyHeader, jdCustomerServiceAutoimportAttemptIdHeader, jdCustomerServiceAutoimportChainHeader,
  jdCustomerServiceAutoimportCompletedSourcesHeader, jdCustomerServiceAutoimportLogicalRunIdHeader, jdCustomerServiceAutoimportPlanDateHeader, jdCustomerServiceAutoimportRuleKeyHeader,
  jdCustomerServiceAutoimportSourcesHeader, type JdCustomerServiceAutoimportTask } from "./jd-customer-service-runner";
import { jdProductsAutoimportRoute, jdProductsAutoimportAccountKeyHeader, jdProductsAutoimportAttemptIdHeader, jdProductsAutoimportChainHeader,
  jdProductsAutoimportCompletedSourcesHeader, jdProductsAutoimportLogicalRunIdHeader, jdProductsAutoimportPlanDateHeader, jdProductsAutoimportRuleKeyHeader,
  jdProductsAutoimportSourcesHeader, type JdProductsAutoimportTask } from "./jd-products-runner";
import { tmallDailyAutoimportRoute, tmallDailyAutoimportAccountKeyHeader, tmallDailyAutoimportAttemptIdHeader, tmallDailyAutoimportChainHeader,
  tmallDailyAutoimportCompletedSourcesHeader, tmallDailyAutoimportLogicalRunIdHeader, tmallDailyAutoimportPlanDateHeader, tmallDailyAutoimportRuleKeyHeader,
  tmallDailyAutoimportSourcesHeader, tmallDailyAutoimportStoreKeyHeader, type TmallDailyAutoimportTask } from "./tmall-daily-runner";
import { jackyunDailyAutoimportRoute, jackyunDailyAutoimportAccountKeyHeader, jackyunDailyAutoimportAttemptIdHeader, jackyunDailyAutoimportChainHeader,
  jackyunDailyAutoimportCompletedSourcesHeader, jackyunDailyAutoimportLogicalRunIdHeader, jackyunDailyAutoimportPlanDateHeader, jackyunDailyAutoimportRuleKeyHeader,
  jackyunDailyAutoimportSourcesHeader, type JackyunDailyAutoimportTask } from "./jackyun-daily-runner";

/**
 * Main-thread poller mounted alongside `serveIsolatedHelper` (see
 * `serveCommand`'s `isMainThread` branch in `tools/tmall-sycm-cookie-pipeline.ts`).
 * Every 10 seconds it asks the backend for a due task across every configured
 * autoimport chain (one `claim` call; `backend/workflow/autoimport.py`'s
 * `tick_and_claim` itself decides which chain's rule is due, excluding any
 * browserGroup that already has a `running` logical run), then -- unless
 * maintenance is draining -- claims that task's pool slot through
 * `serveIsolatedHelper`'s in-process `runInternalTask` entry point (see
 * `tools/tmall-isolated-helper.ts`), which calls `IsolatedHelperSlots.claim`/
 * `admitBusiness` directly. This gets the *exact same* mutual exclusion
 * against a concurrent n8n execution as `/coordination/claim` (same slot,
 * same drain check, same retired/waitReleased bookkeeping) without going
 * through the HTTP front door's n8n-only admission (`admitPiBusinessN8nNode`
 * requires a numeric n8n execution id resolvable in the local n8n SQLite
 * database, which a backend task id is not, and is not relaxed for this
 * caller). The claimed task is then run in the worker thread that slot
 * spawns via the chain's own autoimport-run route (`/jd-logistics/
 * autoimport-run` or `/jd-promotion/autoimport-run`), selected by
 * CHAIN_ROUTES below.
 *
 * 并行调度 (方案.md tmall-daily-task-queue-20261205 §3 items 1-3): tasks whose
 * rule names a different browserGroup run concurrently (one poll tick may
 * start several, fire-and-forget -- see pollOnce/runClaimedTask), up to
 * `maxConcurrentTasks` at once in this one process; two tasks in the *same*
 * group still never run at once (every jd_* chain today shares browserGroup
 * "jd" and the helper's one `legacy` slot, so they remain fully serial with
 * each other, matching 方案.md jd-promotion-task-queue-20261204 §3 item 5's
 * original "共用全局 Chromium 锁，串行执行" for that group specifically).
 *
 * Disable with the environment variable `TERUISI_AUTOIMPORT_POLLER=off` (default on).
 */

const pollIntervalMs = 10_000;
const n8nExecutionIdHeader = "x-teruisi-n8n-execution-id";
// 阻断1 (任务指令): exponential backoff for claim failures, starting at the
// ordinary 10s tick and capped at 30 minutes, so a sustained outage (most
// notably `autoimport_not_provisioned` before 授权下发步骤.md has been run)
// does not hammer the backend every 10 seconds forever.
const claimBackoffInitialMs = 10_000;
const claimBackoffMaxMs = 30 * 60_000;
const autoimportNotProvisionedCode = "autoimport_not_provisioned";
// 并行调度 (方案.md tmall-daily-task-queue-20261205 §3 item 1): same
// browserGroup never runs two tasks at once (enforced by the backend's own
// claim, see backend/workflow/autoimport.py's running_groups exclusion);
// different groups may run concurrently, but never more than this many at
// once in this one scheduler process (天猫每槽内存上限 512MB -- the budget is
// per-process, not per-group).
export const maxConcurrentTasks = 3;
// Every chain routed through CHAIN_ROUTES below except tmall_daily runs under
// the shared `legacy` helper slot (jd_logistics/jd_promotion/jd_market/
// jd_customer_service/jd_products/jackyun_daily all claim `{ workflow: <key> }`
// with no `slot` option, which runInternalTask maps to the one legacy slot
// regardless of workflowKey) -- so every rule in browserGroup "jd" (every
// jd_* chain) or "jackyun" (jackyun_daily) needs that same single slot to be
// free of a *real n8n* occupant (jackyun or a legacy n8n jd workflow) before
// it can actually run, even once the backend has granted the claim. Two
// different legacy-slot browserGroups never run at once either, for the same
// reason: the backend's own running_groups exclusion treats them as
// independent groups (so it would grant both), but the helper pool underneath
// has only the one `legacy` key -- this scheduler's own prediction below
// (`jdGroupClaimWouldBeRefused`) and the generic abandon(helper_busy) fallback
// in `runClaimedTask` are what keep the second one from failing outright
// (see `legacySlotBrowserGroups` below).
const legacySlotBrowserGroup = "jd";
// 方案.md jackyun-daily-task-queue-20261206 §4: jackyun_daily's own rule uses
// browserGroup "jackyun" (not "jd"), but still shares the one legacy helper
// slot above -- both values must be excluded together whenever that slot is
// unavailable, or the backend could still grant a jackyun_daily claim while
// `jdGroupClaimWouldBeRefused` only ever named "jd".
const legacySlotBrowserGroups = [legacySlotBrowserGroup, "jackyun", "warehouse"] as const;

/** Raw claim response shape (backend/workflow/autoimport.py's tick_and_claim
 * return dict, as it crosses the wire through app/api/workflow/autoimport/
 * [action]/route.ts) -- not yet validated into either chain's own typed task
 * shape. `chain` decides which of CHAIN_ROUTES below re-validates and runs it.
 * `browserGroup` (方案.md tmall-daily-task-queue-20261205 §3 item 2) is the
 * backend rule's own browserGroup -- the scheduler tracks which groups are
 * currently running in this process off this field, never re-derives it. */
type ClaimedTask = {
  logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string; planDate: string;
  sources: string[]; completedSources: string[]; browserGroup: string;
  /** Only tmall_daily and jd_products are ever handed a `history` task. */
  scope?: string;
};

/** Everything that differs per chain: which helper workflow slot it runs
 * under (mirrors `isolatedRequestIdentity`'s existing route-prefix-to-
 * workflow mapping in tools/tmall-isolated-helper.ts), which autoimport-run
 * route the worker thread dispatches on, and how to turn a raw ClaimedTask
 * into that route's header set. A chain whose name is not a key here is a
 * configuration error (a rule in autoimport_rules.json naming a chain this
 * poller does not know how to run) -- pollOnce treats it as a claim failure
 * and abandons, never silently drops or mis-routes it. */
export const CHAIN_ROUTES: Record<string, {
  workflowKey: string; route: string;
  buildHeaders: (task: ClaimedTask) => Record<string, string> | null;
  /** 并行调度 (方案.md tmall-daily-task-queue-20261205 §4 item 2): only
   * `tmall_daily` sets this -- every jd_* chain omits it and keeps running
   * under the one shared `legacy` slot exactly as before this field existed.
   * `runInternalTask`'s own `options.slot` routes a tmall_daily task into
   * that exact store's own Tmall slot (`workflow: "tmall", storeKey:
   * task.accountKey`, the same slot key a real n8n execution for that store
   * already uses), and `options.timeoutMs` overrides the hung-runner guard's
   * default 40 minutes with this chain's own longer single-attempt budget. */
  runOptions?: (task: ClaimedTask) => { slot?: { workflow: "tmall"; storeKey: string }; timeoutMs?: number };
}> = {
  tmall_warehouse: {
    workflowKey: "tmall-warehouse", route: "/tmall-warehouse/autoimport-run",
    buildHeaders: (task) => ({
      "x-teruisi-warehouse-task": Buffer.from(JSON.stringify(task)).toString("base64url"),
    }),
  },
  jd_self_operated: {
    workflowKey: "jd-self-operated", route: jdSelfOperatedAutoimportRoute,
    buildHeaders: (task) => ({
      [jdSelfOperatedAutoimportTaskHeader]: Buffer.from(JSON.stringify(task)).toString("base64url"),
    }),
  },
  jd_logistics: {
    workflowKey: "jd-logistics", route: jdLogisticsAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const logisticsTask = task as unknown as AutoimportJdLogisticsTask;
      return {
        [jdLogisticsAutoimportLogicalRunIdHeader]: logisticsTask.logicalRunId, [jdLogisticsAutoimportAttemptIdHeader]: logisticsTask.attemptId,
        [jdLogisticsAutoimportRuleKeyHeader]: logisticsTask.ruleKey, [jdLogisticsAutoimportChainHeader]: logisticsTask.chain,
        [jdLogisticsAutoimportAccountKeyHeader]: logisticsTask.accountKey, [jdLogisticsAutoimportPlanDateHeader]: logisticsTask.planDate,
        [jdLogisticsAutoimportSourcesHeader]: logisticsTask.sources.join(","),
        [jdLogisticsAutoimportCompletedSourcesHeader]: logisticsTask.completedSources.join(","),
        [jdLogisticsAutoimportRefreshSourcesHeader]: (logisticsTask.refreshSources ?? []).join(","),
      };
    },
  },
  jd_promotion: {
    workflowKey: "jd-promotion", route: jdPromotionAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const promotionTask = task as unknown as JdPromotionAutoimportTask;
      return {
        [jdPromotionAutoimportLogicalRunIdHeader]: promotionTask.logicalRunId, [jdPromotionAutoimportAttemptIdHeader]: promotionTask.attemptId,
        [jdPromotionAutoimportRuleKeyHeader]: promotionTask.ruleKey, [jdPromotionAutoimportChainHeader]: promotionTask.chain,
        [jdPromotionAutoimportAccountKeyHeader]: promotionTask.accountKey, [jdPromotionAutoimportPlanDateHeader]: promotionTask.planDate,
        [jdPromotionAutoimportSourcesHeader]: promotionTask.sources.join(","),
        [jdPromotionAutoimportCompletedSourcesHeader]: promotionTask.completedSources.join(","),
      };
    },
  },
  jd_market: {
    workflowKey: "jd-market", route: jdMarketAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const marketTask = task as unknown as JdMarketAutoimportTask;
      return {
        [jdMarketAutoimportLogicalRunIdHeader]: marketTask.logicalRunId, [jdMarketAutoimportAttemptIdHeader]: marketTask.attemptId,
        [jdMarketAutoimportRuleKeyHeader]: marketTask.ruleKey, [jdMarketAutoimportChainHeader]: marketTask.chain,
        [jdMarketAutoimportAccountKeyHeader]: marketTask.accountKey, [jdMarketAutoimportPlanDateHeader]: marketTask.planDate,
        [jdMarketAutoimportSourcesHeader]: marketTask.sources.join(","),
        [jdMarketAutoimportCompletedSourcesHeader]: marketTask.completedSources.join(","),
      };
    },
    // Many categories or sources, each with its own limit of 10 to 15 minutes: together they may pass the default 40.
    runOptions: () => ({ timeoutMs: jdLongAutoimportTimeoutMs }),
  },
  jd_customer_service: {
    // Shares the `jd` helper workflow slot with the legacy /jd/customer-service/
    // plan|run|verify routes (isolatedRequestIdentity maps every "/jd/" prefix
    // to workflow "jd"), not its own slot the way jd-market/jd-promotion/
    // jd-logistics each have. customerServiceStoreHeader rides alongside the
    // usual autoimport identity headers so the worker's own /coordination/claim
    // handler (tools/tmall-sycm-cookie-pipeline.ts) sets
    // claimedJdCustomerServiceStoreKey exactly as it does for a real n8n
    // /jd/customer-service/plan call.
    workflowKey: "jd", route: jdCustomerServiceAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const customerServiceTask = task as unknown as JdCustomerServiceAutoimportTask;
      return {
        [jdCustomerServiceAutoimportLogicalRunIdHeader]: customerServiceTask.logicalRunId, [jdCustomerServiceAutoimportAttemptIdHeader]: customerServiceTask.attemptId,
        [jdCustomerServiceAutoimportRuleKeyHeader]: customerServiceTask.ruleKey, [jdCustomerServiceAutoimportChainHeader]: customerServiceTask.chain,
        [jdCustomerServiceAutoimportAccountKeyHeader]: customerServiceTask.accountKey, [jdCustomerServiceAutoimportPlanDateHeader]: customerServiceTask.planDate,
        [jdCustomerServiceAutoimportSourcesHeader]: customerServiceTask.sources.join(","),
        [jdCustomerServiceAutoimportCompletedSourcesHeader]: customerServiceTask.completedSources.join(","),
        [customerServiceStoreHeader]: customerServiceTask.accountKey,
      };
    },
  },
  jd_products: {
    // Gets its own helper workflow slot ("jd-products"), the same shape as
    // jd-market/jd-promotion/jd-logistics -- unlike jd_customer_service, the
    // legacy n8n `/jd/plan|run|verify` path (jd_product_master + SKU/SPU
    // daily, tools/jd-n8n-pipeline.ts) already occupies the shared `jd` slot
    // with the exact same business this chain also runs, so the two must not
    // collide while both exist side by side (方案.md jd-products-task-queue-
    // 20261205 "暂停旧工作流...上线前另行授权执行").
    workflowKey: "jd-products", route: jdProductsAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const productsTask = task as unknown as JdProductsAutoimportTask;
      return {
        [jdProductsAutoimportLogicalRunIdHeader]: productsTask.logicalRunId, [jdProductsAutoimportAttemptIdHeader]: productsTask.attemptId,
        [jdProductsAutoimportRuleKeyHeader]: productsTask.ruleKey, [jdProductsAutoimportChainHeader]: productsTask.chain,
        [jdProductsAutoimportAccountKeyHeader]: productsTask.accountKey, [jdProductsAutoimportPlanDateHeader]: productsTask.planDate,
        [jdProductsAutoimportSourcesHeader]: productsTask.sources.join(","),
        [jdProductsAutoimportCompletedSourcesHeader]: productsTask.completedSources.join(","),
        ...(task.scope ? { [autoimportTaskScopeHeader]: task.scope } : {}),
      };
    },
    // Many categories or sources, each with its own limit of 10 to 15 minutes: together they may pass the default 40.
    runOptions: () => ({ timeoutMs: jdLongAutoimportTimeoutMs }),
  },
  tmall_daily: {
    // Runs in the claimed store's own per-store Tmall helper slot (see
    // runOptions below), the same slot the real n8n A/B/C/P/N/M execution
    // for that store already runs in -- not the shared jd `legacy` slot
    // every jd_* chain above uses. `workflowKey`/`route` still select which
    // `isolatedRequestIdentity` workflow and HTTP route the claimed task
    // dispatches to; `tmallRoutes` in tools/tmall-isolated-helper.ts already
    // maps every route in that set (including this new one) to workflow
    // "tmall".
    workflowKey: "tmall", route: tmallDailyAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const tmallTask = task as unknown as TmallDailyAutoimportTask;
      return {
        [tmallDailyAutoimportLogicalRunIdHeader]: tmallTask.logicalRunId, [tmallDailyAutoimportAttemptIdHeader]: tmallTask.attemptId,
        [tmallDailyAutoimportRuleKeyHeader]: tmallTask.ruleKey, [tmallDailyAutoimportChainHeader]: tmallTask.chain,
        [tmallDailyAutoimportAccountKeyHeader]: tmallTask.accountKey, [tmallDailyAutoimportPlanDateHeader]: tmallTask.planDate,
        [tmallDailyAutoimportSourcesHeader]: tmallTask.sources.join(","),
        [tmallDailyAutoimportCompletedSourcesHeader]: tmallTask.completedSources.join(","),
        ...(task.scope ? { [autoimportTaskScopeHeader]: task.scope } : {}),
        // Required for the worker's own per-request isolatedRequestIdentity
        // re-check (see tmallDailyAutoimportStoreKeyHeader's own docstring).
        [tmallDailyAutoimportStoreKeyHeader]: tmallTask.accountKey,
      };
    },
    // 方案.md §4 item 2 "超时上限按天猫任务单独设定" -- longer than jd's 40-minute
    // default: several gap days of B+C+P (no new day after 6 minutes; each P
    // has its own 10-minute hard timeout), keyword days and a possible M run.
    runOptions: (task) => ({ slot: { workflow: "tmall", storeKey: task.accountKey }, timeoutMs: tmallDailyAutoimportTimeoutMs }),
  },
  jackyun_daily: {
    // Shares the `jd` legacy helper slot with every jd_* chain above (方案.md
    // jackyun-daily-task-queue-20261206 §4 "进 legacy 槽") -- no `runOptions`,
    // so `runInternalTask`'s default branch applies (`key: "legacy"`).
    // `workflowKey: "jackyun"` is required, not a free choice: every route
    // starting with `/jackyun/` (including this new one,
    // `jackyunDailyAutoimportRoute`) is hardcoded to resolve to workflow
    // "jackyun" by `isolatedRequestIdentity` (tools/tmall-isolated-helper.ts)
    // regardless of what the caller passes -- the spawned worker's own
    // `slotIdentity.workflow` (set from this exact value) must match that
    // same resolution on every subsequent request, or the worker's own
    // identity recheck (incomingIdentity.workflow !== slotIdentity.workflow)
    // rejects it with 403. The legacy n8n Jackyun plan/run/verify/export-first
    // routes have been retired (方案.md jackyun-daily-task-queue-20261206 第4
    // 阶段清理); this is now the only route resolving to workflow "jackyun".
    workflowKey: "jackyun", route: jackyunDailyAutoimportRoute,
    buildHeaders: (task): Record<string, string> | null => {
      const jackyunTask = task as unknown as JackyunDailyAutoimportTask;
      return {
        [jackyunDailyAutoimportLogicalRunIdHeader]: jackyunTask.logicalRunId, [jackyunDailyAutoimportAttemptIdHeader]: jackyunTask.attemptId,
        [jackyunDailyAutoimportRuleKeyHeader]: jackyunTask.ruleKey, [jackyunDailyAutoimportChainHeader]: jackyunTask.chain,
        [jackyunDailyAutoimportAccountKeyHeader]: jackyunTask.accountKey, [jackyunDailyAutoimportPlanDateHeader]: jackyunTask.planDate,
        [jackyunDailyAutoimportSourcesHeader]: jackyunTask.sources.join(","),
        [jackyunDailyAutoimportCompletedSourcesHeader]: jackyunTask.completedSources.join(","),
      };
    },
    // 方案.md jackyun-daily-task-queue-20261206 §4 补写 "超时上限 50 分钟":
    // longer than jd's 40-minute default -- export (up to ~20 minutes per
    // module's own task-wait budget across five modules) plus a full
    // five-table import pass (up to ~5.5 minutes) can together exceed 40
    // minutes within one attempt. No `slot` here: jackyun_daily still runs
    // under the one shared `legacy` pool slot (see this entry's own
    // docstring above), timeoutMs is independent of that.
    runOptions: () => ({ timeoutMs: 50 * 60_000 }),
  },
};

/** 方案.md tmall-daily-task-queue-20261205 §4 item 2 "超时上限按天猫任务单独设定
 * （例如 70 分钟，常量）" -- 反审 2026-12 第 2 轮 可选9: widened to 90 minutes
 * (缺口日的 B+C+P 满 6 分钟后不再开始新的一天，关键词报表同样，每个 P 又有自己的
 * 10 分钟硬超时，加上可能紧接着跑的 M) for headroom over the worst-case attempt. */
export const tmallDailyAutoimportTimeoutMs = 90 * 60_000;
export const jdLongAutoimportTimeoutMs = 90 * 60_000;

export type SchedulerDependencies = {
  helperPort: number;
  /** Backend base URL for the Django-tasked claim contract, proxied through Next. */
  backendBaseUrl?: string;
  request?: typeof fetch;
  log?: (message: string) => void;
  /** `serveIsolatedHelper`'s in-process internal-slot entry point (see
   * `tools/tmall-isolated-helper.ts`). Required to actually run a claimed task;
   * only omitted in tests that exercise the claim/health/backoff logic alone. */
  runInternalTask?: RunInternalTask;
  /** 反审 2026-12 第 2 轮 应修6: every enabled Tmall store's own storeKey (the
   * same `allowedStores` set `serveIsolatedHelper`'s caller already builds
   * from `loadTmallStores()`), used to predict `tmallGroupClaimWouldBeRefused`
   * for *every* Tmall store -- not only the ones `/health` already reports a
   * slot for. A legacy slot held by a non-task-queue n8n workflow (e.g.
   * jackyun) refuses every Tmall store's claim at the pool level
   * (`tools/tmall-isolated-helper.ts`'s `decide()`: `others` for a Tmall
   * identity is `[legacy slot]` when one exists, and any non-task-queue
   * slot in `others` blocks), including a store that has never had a slot
   * at all -- restricting the prediction to stores already seen in
   * `storeExecutions` would miss exactly that case and fall back to the old
   * "claim then abandon(helper_busy)" pattern for every excluded store.
   * Never hardcoded; omitted (empty) only in tests that do not exercise this
   * exclusion. */
  tmallStoreKeys?: readonly string[];
  /** Looks after the sign-in windows opened for stopped Tmall tasks (see tmall-login-assist.ts). */
  loginAssist?: () => Promise<void>;
  /** Restarts a helper whose legacy slot is stuck (see helper-recovery.ts); claiming pauses while it waits for quiet. */
  recovery?: HelperRecovery;
};

/** Thrown by claimBackendTask for a claim call that failed with a specific,
 * named upstream error code (threaded through by app/api/workflow/autoimport/
 * [action]/route.ts's additive `upstreamCode` field) -- lets the poll loop's
 * backoff/log-dedup logic key off the real reason instead of a generic
 * "claim failed" string. */
class ClaimFailedWithCode extends Error {
  constructor(readonly upstreamCode: string) { super(`AUTOIMPORT_SCHEDULER_CLAIM_FAILED_${upstreamCode}`); }
}

function helperUrl(port: number, path: string) {
  return `http://127.0.0.1:${port}${path}`;
}

export type HelperHealth = {
  busy: boolean; activeWorkflow: string | null; drain: unknown;
  storeExecutions?: Array<{ storeKey: string | null; workflow: string; taskQueue?: boolean }>;
};

async function helperHealth(deps: SchedulerDependencies): Promise<HelperHealth> {
  const response = await (deps.request ?? fetch)(helperUrl(deps.helperPort, "/health"), { method: "GET", redirect: "manual", signal: AbortSignal.timeout(5_000) });
  if (!response.ok) throw new Error("AUTOIMPORT_SCHEDULER_HELPER_HEALTH_UNAVAILABLE");
  return response.json() as Promise<HelperHealth>;
}

/** 并行调度 反审 应修1 (方案.md tmall-daily-task-queue-20261205 §3 item 3): would
 * `IsolatedHelperSlots.claim` (tools/tmall-isolated-helper.ts) grant a *new*
 * jd-group claim (`{ key: "legacy", taskQueue: true, ... }`) right now, given
 * this `/health` read's `storeExecutions`? Mirrors `decide()`'s own two-step
 * admission for that identity shape exactly, in the same order:
 *
 * 1. `active = this.slots.get("legacy")`: if a `legacy`-keyed slot already
 *    exists at all (storeKey===null), `decide()` returns `waiting(
 *    "store_execution_active")` immediately, regardless of that slot's own
 *    `taskQueue` -- a brand-new claim's executionId can never match an
 *    existing slot's, so this always blocks. This is the case the previous
 *    "claim, then abandon(helper_busy) once the in-process helper refuses
 *    it" pattern missed: a *different* task-queue jd execution still
 *    occupying the slot (e.g. waiting out the ~2-minute idle reaper after a
 *    chain other than jd_logistics finished, since only jd_logistics calls
 *    `/jd-logistics/release` to free it immediately) looks identical to "the
 *    group is free" from this logical run's own `running` bookkeeping, yet
 *    `pool.claim` still refuses it.
 * 2. Otherwise (no legacy slot at all), `others` is every current slot
 *    (identity.key==="legacy"); the exclusion blocks on any slot that is not
 *    `(identity.taskQueue && other.taskQueue)` -- since this hypothetical
 *    identity's own `taskQueue` is always true, that simplifies to "any
 *    existing (necessarily Tmall-keyed) slot without taskQueue===true" --
 *    i.e. a real n8n Tmall-store execution, never a task-queue Tmall slot
 *    (reserved for batch 2; carve-out intentionally unaffected). */
export function jdGroupClaimWouldBeRefused(health: HelperHealth): boolean {
  const slots = health.storeExecutions ?? [];
  return slots.some(slot => slot.storeKey === null) // step 1: any legacy slot at all.
    || slots.some(slot => slot.storeKey !== null && slot.taskQueue !== true); // step 2: a non-task-queue Tmall slot.
}

/** Same prediction as `jdGroupClaimWouldBeRefused`, for a Tmall-store
 * group's hypothetical claim (`{ key: storeKey, storeKey, workflow: "tmall",
 * taskQueue: true }`) -- reserved for the batch-2 Tmall daily runner, not
 * called by anything in this batch. Mirrors `decide()` the same way:
 * 1. `active = this.slots.get(storeKey)`: any slot already under that exact
 *    store key blocks (`store_execution_active`), regardless of origin.
 * 2. Otherwise, `others` is only the `legacy` slot if one exists
 *    (identity.key !== "legacy"); blocks only when that legacy slot is not
 *    task-queue-origin (a real n8n jackyun/jd execution) -- a legacy slot
 *    this scheduler's own jd-group task put there (taskQueue===true) does
 *    not block a Tmall-store claim, per the carve-out. */
export function tmallGroupClaimWouldBeRefused(health: HelperHealth, storeKey: string): boolean {
  const slots = health.storeExecutions ?? [];
  if (slots.some(slot => slot.storeKey === storeKey)) return true; // step 1: this exact store's slot already exists.
  return slots.some(slot => slot.storeKey === null && slot.taskQueue !== true); // step 2: legacy slot held by a non-task-queue (n8n) workflow.
}

/** Backend "is anything due" check (plan B `claim` contract), across every
 * configured chain -- one claim call, the backend itself decides which due
 * rule (any chain) to hand out. Returns the claimed task, or null when
 * nothing is due right now. `workerId` is a fixed per-helper identity so a
 * crashed/restarted helper reclaims cleanly rather than orphaning. */
async function claimBackendTask(deps: SchedulerDependencies, backendBaseUrl: string, excludeBrowserGroups: readonly string[]): Promise<ClaimedTask | null> {
  const response = await (deps.request ?? fetch)(`${backendBaseUrl}/api/workflow/autoimport/claim`, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(15_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: backendBaseUrl },
    body: JSON.stringify({ workerId: "helper-5791", ...(excludeBrowserGroups.length ? { excludeBrowserGroups } : {}) }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { upstreamCode?: unknown } | null;
    if (typeof body?.upstreamCode === "string") throw new ClaimFailedWithCode(body.upstreamCode);
    throw new Error("AUTOIMPORT_SCHEDULER_CLAIM_CALL_FAILED");
  }
  const payload = await response.json().catch(() => null) as { task: ClaimedTask | null } | null;
  if (!payload || payload.task === undefined) throw new Error("AUTOIMPORT_SCHEDULER_CLAIM_RESPONSE_INVALID");
  return payload.task;
}

async function reportAbandon(deps: SchedulerDependencies, backendBaseUrl: string, task: ClaimedTask, reason: "lock_busy" | "helper_busy" | "unknown_chain") {
  await (deps.request ?? fetch)(`${backendBaseUrl}/api/workflow/autoimport/report`, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(15_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: backendBaseUrl },
    body: JSON.stringify({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason }),
  }).catch(() => undefined); // Best-effort: the backend's own heartbeat timeout reclaims this attempt regardless.
}

/** Claims the shared `legacy` coordination slot through the helper's in-process
 * `runInternalTask` entry point (same mutual exclusion as n8n's `/coordination/claim`,
 * none of n8n's own admission requirements), then runs the task in the worker
 * thread that slot spawns via the claimed task's own chain route (CHAIN_ROUTES).
 * Returns the parsed JSON body of that route's response, or `{ started: false }`
 * if the slot claim itself was refused/waiting (meaning: never started, safe to
 * abandon), or `{ started: false, unknownChain: true }` if the chain has no
 * configured route at all (a rules/scheduler version mismatch). */
async function claimAndRun(deps: SchedulerDependencies, executionId: string, task: ClaimedTask) {
  const chainRoute = CHAIN_ROUTES[task.chain];
  if (!chainRoute) return { started: false as const, unknownChain: true as const };
  const headers = chainRoute.buildHeaders(task);
  if (!headers) return { started: false as const, unknownChain: true as const };
  const fullHeaders: Record<string, string> = { [n8nExecutionIdHeader]: executionId, ...headers };
  const result = await deps.runInternalTask!({ workflow: chainRoute.workflowKey, executionId }, chainRoute.route, fullHeaders, chainRoute.runOptions?.(task));
  if (result.status !== "granted") return { started: false as const };
  // Once the internal claim was granted, the attempt has started: a non-ok response here
  // (worker crash, invalid headers, helper_slot_unavailable) is a real failure already reported
  // (or left to the backend's own heartbeat timeout to reclaim), never a "never started" abandon.
  if (result.response.status < 200 || result.response.status >= 300) throw new Error(`AUTOIMPORT_SCHEDULER_RUN_CALL_FAILED_${result.response.status}`);
  return { started: true, body: result.response.body };
}

/** Runs one already-claimed task end to end (abandon-on-not-started, run,
 * log) and never throws -- a caller runs this without awaiting (see
 * pollOnce's claim loop) so a slow/hung task never blocks claiming other
 * browserGroups this tick or any later tick; the caller's `inFlight` set
 * removal (its own `finally`, keyed by this task's attemptId -- see
 * InFlightAttempts) is what actually frees this attempt's budget slot for
 * the next claim, not this function returning. */
async function runClaimedTask(deps: SchedulerDependencies, backendBaseUrl: string, log: (message: string) => void, task: ClaimedTask) {
  try {
    log(`[autoimport] claimed task logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} ruleKey=${task.ruleKey} chain=${task.chain} browserGroup=${task.browserGroup}`);
    const executionId = `autoimport-${task.logicalRunId}-${task.attemptId}`.slice(0, 128);
    const result = await claimAndRun(deps, executionId, task);
    if (!result.started) {
      if ("unknownChain" in result && result.unknownChain) {
        // A rule names a chain this scheduler build has no route for -- a
        // rules/scheduler version mismatch, not ordinary lock contention.
        // Abandon (not a failure) so the next tick retries once this process
        // is redeployed, rather than consuming the rule's retry budget.
        log(`[autoimport] abandoned (unknown_chain) logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} chain=${task.chain}`);
        await reportAbandon(deps, backendBaseUrl, task, "unknown_chain");
        return;
      }
      // The coordination claim itself was refused/waiting despite pollOnce's
      // own excludeBrowserGroups prediction (jdGroupClaimWouldBeRefused):
      // this is now only the narrow TOCTOU window between that /health read
      // and this backend-granted claim actually reaching runInternalTask
      // (e.g. a real n8n execution grabbed the slot in between) -- no longer
      // the systemic "claim every tick while busy" pattern the prediction
      // above replaced. This attempt never started.
      log(`[autoimport] abandoned (helper_busy) logicalRunId=${task.logicalRunId} attemptId=${task.attemptId}`);
      await reportAbandon(deps, backendBaseUrl, task, "helper_busy");
      return;
    }
    log(`[autoimport] finished logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} result=${JSON.stringify(result.body)}`);
  } catch (error) {
    log(`[autoimport] task run error logicalRunId=${task.logicalRunId} attemptId=${task.attemptId}: ${error instanceof Error ? error.message : String(error)}`);
  }
}

/** Mutable backoff state carried across poll ticks (one instance per running
 * scheduler, never shared). `nextAllowedClaimAt` gates whether this tick even
 * attempts a claim call; `lastLoggedCode` is the last failure code a log line
 * was already emitted for, so a sustained failure logs once on first
 * occurrence and once on recovery, never once per 10-second tick. */
export type ClaimBackoffState = { nextAllowedClaimAt: number; currentDelayMs: number; lastLoggedCode: string | null };

export function newClaimBackoffState(): ClaimBackoffState {
  return { nextAllowedClaimAt: 0, currentDelayMs: 0, lastLoggedCode: null };
}

function claimFailureCode(error: unknown): string {
  return error instanceof ClaimFailedWithCode ? error.upstreamCode : "unknown";
}

/** attemptIds this scheduler process is itself currently running (see
 * runClaimedTask), carried across poll ticks the same way `backoff` is --
 * one instance per running scheduler, never shared. Keyed by attemptId, not
 * browserGroup (并行调度 反审 可选2): if the backend's own 15-minute
 * heartbeat-stale reclaim returns a logical run to `pending_claim` while
 * this process's original runClaimedTask call for that same attempt is
 * still stuck (e.g. a hung HTTP call), a later tick can claim a *new*
 * attempt for the *same* group while the old one is still running --
 * tracking by group alone would make that second add() a no-op (masking
 * the true in-flight count) and the first attempt's eventual finally()
 * delete the group marker out from under the second, still-running one. A
 * Set of attemptIds has neither problem: every concurrently running attempt
 * gets its own entry regardless of its group, and each attempt's own
 * finally() only ever removes its own entry. The backend's own claim
 * already refuses a second task for a group that has a `running` logical
 * run (see backend/workflow/autoimport.py's running_groups exclusion), so
 * this set's real job is only the global `maxConcurrentTasks` cap across
 * every group, never per-group correctness. */
export type InFlightAttempts = Set<string>;

/** One poll cycle's claim loop: while fewer than `maxConcurrentTasks` tasks
 * are in flight in this process, claims one task and starts running it
 * (fire-and-forget -- see runClaimedTask) without waiting for it to finish,
 * so a slow task in one browserGroup never blocks claiming a due task in a
 * different group on the same tick. Stops as soon as a claim call returns
 * nothing due, or fails, or the helper reports maintenance drain. Never
 * throws: all failures are logged and swallowed so a transient backend/
 * helper hiccup never crashes the helper process. Exported (alongside
 * newClaimBackoffState) so a test can drive exactly one claim loop without
 * waiting out the real 10-second `setInterval` in startAutoimportScheduler. */
export async function pollOnce(deps: SchedulerDependencies, backendBaseUrl: string, backoff: ClaimBackoffState, inFlight: InFlightAttempts, mayClaim: () => boolean = () => true) {
  const log = deps.log ?? (() => undefined);
  try {
    while (inFlight.size < maxConcurrentTasks) {
      const health = await helperHealth(deps);
      if (health.drain) return; // Maintenance drain: never claim during drain, matching the existing n8n protocol.
      // The machine may have slept during the health read; re-check so a wake never skips the settling wait.
      if (!mayClaim()) return;
      // 阻断1 (任务指令): while backing off from a prior claim failure, skip the
      // claim call entirely this tick rather than making (and likely failing)
      // another request every 10 seconds.
      if (Date.now() < backoff.nextAllowedClaimAt) return;
      // 并行调度 反审 应修1 (方案.md §3 item 3 / tmall-daily-task-queue-20261205
      // §4 item 2); 反审 2026-12 第 2 轮 应修6: predict, from this same
      // `/health` read, every browserGroup whose helper slot claim would be
      // refused right now -- excluded *before* ever asking the backend to
      // claim, so a group that cannot actually run never spends an
      // AutomationAttempt or the abandon retry delay on work that was never
      // going to start. The `jd` group (every jd_* chain) uses
      // `jdGroupClaimWouldBeRefused`; each Tmall store's own group
      // (browserGroup === storeKey for tmall_daily's rules) uses
      // `tmallGroupClaimWouldBeRefused(health, storeKey)` instead -- checked
      // for *every configured Tmall store* (`deps.tmallStoreKeys`), not only
      // the ones `/health` already reports a slot for: a legacy slot held by
      // a non-task-queue n8n workflow (e.g. jackyun) refuses every Tmall
      // store's claim at the pool level (tools/tmall-isolated-helper.ts's
      // `decide()`), including a store that has never had a slot at all --
      // restricting this prediction to stores already seen in
      // `storeExecutions` would miss exactly that case and fall back to the
      // old "claim then abandon(helper_busy)" pattern for every excluded
      // store (see `SchedulerDependencies.tmallStoreKeys`'s own docstring).
      // jackyunDailyGroupClaimWouldBeRefused reuses the exact same legacy-slot
      // prediction as jdGroupClaimWouldBeRefused (jackyun_daily and every
      // jd_* chain share the one `legacy` pool key) -- both legacy-slot
      // browserGroups ("jd" and "jackyun") are excluded together whenever
      // that one slot is unavailable (see legacySlotBrowserGroups above).
      const excludeBrowserGroups = [
        ...(jdGroupClaimWouldBeRefused(health) ? legacySlotBrowserGroups : []),
        ...(deps.tmallStoreKeys ?? []).filter(storeKey => tmallGroupClaimWouldBeRefused(health, storeKey)),
      ];
      const finishClaim = beginClaim();
      if (!finishClaim) return;
      let task: ClaimedTask | null;
      try {
        task = await claimBackendTask(deps, backendBaseUrl, excludeBrowserGroups);
      } catch (error) {
        finishClaim();
        const code = claimFailureCode(error);
        backoff.currentDelayMs = backoff.currentDelayMs === 0 ? claimBackoffInitialMs : Math.min(backoff.currentDelayMs * 2, claimBackoffMaxMs);
        backoff.nextAllowedClaimAt = Date.now() + backoff.currentDelayMs;
        if (backoff.lastLoggedCode !== code) {
          log(`[autoimport] claim failed, backing off ${Math.round(backoff.currentDelayMs / 1000)}s: code=${code}`
            + (code === autoimportNotProvisionedCode ? " (数据库角色尚未完成授权下发，见 docs/jd-logistics-task-queue-20261203/授权下发步骤.md)" : ""));
          backoff.lastLoggedCode = code;
        }
        return;
      }
      if (backoff.lastLoggedCode !== null) {
        log(`[autoimport] claim recovered after previously failing with code=${backoff.lastLoggedCode}`);
      }
      backoff.currentDelayMs = 0; backoff.nextAllowedClaimAt = 0; backoff.lastLoggedCode = null;
      if (!task) { finishClaim(); return; } // Nothing else due (or every due group was excluded) this tick.
      // 并行调度 反审 可选2: keyed by attemptId (see InFlightAttempts), not
      // browserGroup, so a later tick's new attempt for the same group (the
      // backend's own 15-minute heartbeat-stale reclaim already returned the
      // prior one to pending_claim) is tracked independently of whether this
      // process's own call for the earlier attempt has actually finished yet.
      inFlight.add(task.attemptId);
      void runClaimedTask(deps, backendBaseUrl, log, task).finally(() => { finishClaim(); inFlight.delete(task.attemptId); });
    }
  } catch (error) {
    log(`[autoimport] poll cycle error: ${error instanceof Error ? error.message : String(error)}`);
  }
}

export type AutoimportScheduler = { stop: () => void };

function drainActive() {
  try { return readAutomationDrain() !== null; } catch { return true; } // An unreadable gate counts as closed.
}

/** One timer tick. The wake guard sees every tick, including those skipped while
 * a claim loop is still running, so only real sleep looks like a silence. */
export function createSchedulerTick(options: {
  poll: () => Promise<void>; inFlight: InFlightAttempts; wakeGuard: WakeGuard; keepAwake: KeepAwake;
}) {
  let running = false;
  return async () => {
    const mayClaim = options.wakeGuard.mayClaim();
    options.keepAwake.set(options.inFlight.size > 0);
    if (running || !mayClaim) return; // One tick's claim loop at a time (the tasks it started keep running independently).
    running = true;
    try {
      await options.poll();
    } finally {
      running = false;
      options.keepAwake.set(options.inFlight.size > 0);
    }
  };
}

/** Starts the 10-second poller. No-op (returns a stop() that does nothing) when
 * `TERUISI_AUTOIMPORT_POLLER=off`. Must be called from the helper's main thread,
 * after `serveIsolatedHelper` is already listening on `deps.helperPort`. Polls
 * across every chain configured in CHAIN_ROUTES (jd_logistics, jd_promotion, jd_market, jd_customer_service, jd_products) --
 * there is exactly one poller, not one per chain. 并行调度 (方案.md tmall-daily-
 * task-queue-20261205 §3 items 1-3): a tick's claim loop may start several
 * tasks across different browserGroups (up to maxConcurrentTasks at once);
 * createSchedulerTick's `running` only guards the *claim loop* itself against re-entrancy
 * (one tick's claiming must finish, or hit the in-flight cap, before the
 * next tick's `setInterval` fire starts another), never the tasks it
 * started running in the background -- those are tracked by `inFlight`
 * instead, shared across every tick exactly like `backoff`. */
export function startAutoimportScheduler(deps: SchedulerDependencies): AutoimportScheduler {
  if (process.env.TERUISI_AUTOIMPORT_POLLER === "off") return { stop: () => undefined };
  // Without the in-process slot entry nothing could ever run; do not claim tasks that would only time out.
  if (!deps.runInternalTask) { console.error("[autoimport] scheduler not started: AUTOIMPORT_SCHEDULER_RUN_INTERNAL_TASK_MISSING"); return { stop: () => undefined }; }
  const backendBaseUrl = deps.backendBaseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000";
  const backoff = newClaimBackoffState();
  const inFlight: InFlightAttempts = new Set();
  const keepAwake = createKeepAwake({ log: deps.log });
  const wakeGuard = createWakeGuard({ log: deps.log });
  const tick = createSchedulerTick({
    poll: () => pollOnce(deps, backendBaseUrl, backoff, inFlight, () => wakeGuard.mayClaim() && !deps.recovery?.holdsClaims()), inFlight, wakeGuard, keepAwake,
  });
  const timer = setInterval(() => {
    void tick();
    void deps.recovery?.tick(inFlight).catch(() => undefined);
    // Independent of claiming, but never during a maintenance drain: it may put a task back in the queue.
    if (deps.loginAssist && !drainActive()) void deps.loginAssist().catch(() => undefined);
  }, pollIntervalMs);
  timer.unref?.();
  return { stop: () => { clearInterval(timer); keepAwake.set(false); } };
}
