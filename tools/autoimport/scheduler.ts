import { readAutomationDrain } from "../automation-drain";
import type { RunInternalTask } from "../tmall-isolated-helper";
import { customerServiceStoreHeader } from "../../lib/jd/customer-service-stores";
import { jdLogisticsAutoimportRoute, jdLogisticsAutoimportAccountKeyHeader, jdLogisticsAutoimportAttemptIdHeader, jdLogisticsAutoimportChainHeader,
  jdLogisticsAutoimportCompletedSourcesHeader, jdLogisticsAutoimportLogicalRunIdHeader, jdLogisticsAutoimportPlanDateHeader, jdLogisticsAutoimportRuleKeyHeader,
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
// Every chain routed through CHAIN_ROUTES below runs under the shared
// `legacy` helper slot (jd_logistics/jd_promotion/jd_market/jd_customer_
// service/jd_products all claim `{ workflow: <key> }` with no `slot` option,
// which runInternalTask maps to the one legacy slot regardless of
// workflowKey) -- so every rule in browserGroup "jd" needs that same slot to
// be free of a *real n8n* occupant (jackyun or a legacy n8n jd workflow)
// before it can actually run, even once the backend has granted the claim.
const legacySlotBrowserGroup = "jd";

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
}> = {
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
      };
    },
  },
};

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

/** 并行调度 (方案.md §3 item 3): true only when the shared `legacy` slot
 * (storeKey=null; every jd/jackyun workflow shares that one key regardless
 * of its own `workflow` label) is occupied by something that is *not* this
 * scheduler's own task-queue work -- a real n8n jackyun/jd execution. A
 * `legacy` slot this scheduler itself put there (taskQueue=true) is not a
 * reason to abandon a *different* browserGroup's claim; only a jd-group
 * (legacySlotBrowserGroup) claim must still check this, since every jd_*
 * chain shares that one slot. */
export function legacySlotBusyWithNonTaskQueueWork(health: HelperHealth): boolean {
  return (health.storeExecutions ?? []).some(slot => slot.storeKey === null && slot.taskQueue !== true);
}

/** Backend "is anything due" check (plan B `claim` contract), across every
 * configured chain -- one claim call, the backend itself decides which due
 * rule (any chain) to hand out. Returns the claimed task, or null when
 * nothing is due right now. `workerId` is a fixed per-helper identity so a
 * crashed/restarted helper reclaims cleanly rather than orphaning. */
async function claimBackendTask(deps: SchedulerDependencies, backendBaseUrl: string): Promise<ClaimedTask | null> {
  const response = await (deps.request ?? fetch)(`${backendBaseUrl}/api/workflow/autoimport/claim`, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(15_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: backendBaseUrl },
    body: JSON.stringify({ workerId: "helper-5791" }),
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
  const result = await deps.runInternalTask!({ workflow: chainRoute.workflowKey, executionId }, chainRoute.route, fullHeaders);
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
 * removal (its own `finally`) is what actually frees this task's group for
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
      // The coordination claim itself was refused/waiting: this attempt never started.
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

/** browserGroups with a task this scheduler process is itself currently
 * running (see runClaimedTask), carried across poll ticks the same way
 * `backoff` is -- one instance per running scheduler, never shared. The
 * backend's own claim already refuses a second task for a group that has a
 * `running` logical run (see backend/workflow/autoimport.py's
 * running_groups exclusion), so this set's real job is only the global
 * `maxConcurrentTasks` cap across every group, not per-group correctness. */
export type InFlightGroups = Set<string>;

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
export async function pollOnce(deps: SchedulerDependencies, backendBaseUrl: string, backoff: ClaimBackoffState, inFlight: InFlightGroups) {
  const log = deps.log ?? (() => undefined);
  try {
    while (inFlight.size < maxConcurrentTasks) {
      const health = await helperHealth(deps);
      if (health.drain) return; // Maintenance drain: never claim during drain, matching the existing n8n protocol.
      // 阻断1 (任务指令): while backing off from a prior claim failure, skip the
      // claim call entirely this tick rather than making (and likely failing)
      // another request every 10 seconds.
      if (Date.now() < backoff.nextAllowedClaimAt) return;
      let task: ClaimedTask | null;
      try {
        task = await claimBackendTask(deps, backendBaseUrl);
      } catch (error) {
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
      if (!task) return; // Nothing else due this tick.
      // 并行调度 (方案.md §3 item 3): every chain in browserGroup "jd" shares
      // the helper's one `legacy` slot (see legacySlotBrowserGroup), so a
      // claim the backend granted purely from its own DB state can still be
      // impossible to actually run right now if a *real* n8n jackyun/jd
      // workflow currently owns that slot (taskQueue absent/false in
      // /health's storeExecutions). A different browserGroup's claim is
      // unaffected -- only abandon this one task, keep claiming others.
      if (task.browserGroup === legacySlotBrowserGroup && legacySlotBusyWithNonTaskQueueWork(health)) {
        log(`[autoimport] abandoned (helper_busy) logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} reason=legacy_slot_occupied_by_non_task_queue_workflow`);
        await reportAbandon(deps, backendBaseUrl, task, "helper_busy");
        continue; // The group never actually started; keep claiming within this same tick.
      }
      inFlight.add(task.browserGroup);
      void runClaimedTask(deps, backendBaseUrl, log, task).finally(() => { inFlight.delete(task.browserGroup); });
    }
  } catch (error) {
    log(`[autoimport] poll cycle error: ${error instanceof Error ? error.message : String(error)}`);
  }
}

export type AutoimportScheduler = { stop: () => void };

/** Starts the 10-second poller. No-op (returns a stop() that does nothing) when
 * `TERUISI_AUTOIMPORT_POLLER=off`. Must be called from the helper's main thread,
 * after `serveIsolatedHelper` is already listening on `deps.helperPort`. Polls
 * across every chain configured in CHAIN_ROUTES (jd_logistics, jd_promotion, jd_market, jd_customer_service, jd_products) --
 * there is exactly one poller, not one per chain. 并行调度 (方案.md tmall-daily-
 * task-queue-20261205 §3 items 1-3): a tick's claim loop may start several
 * tasks across different browserGroups (up to maxConcurrentTasks at once);
 * `running` here only guards the *claim loop* itself against re-entrancy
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
  const inFlight: InFlightGroups = new Set();
  let running = false;
  const timer = setInterval(() => {
    if (running) return; // One tick's claim loop at a time (the tasks it started keep running independently).
    running = true;
    void pollOnce(deps, backendBaseUrl, backoff, inFlight).finally(() => { running = false; });
  }, pollIntervalMs);
  timer.unref?.();
  return { stop: () => clearInterval(timer) };
}
