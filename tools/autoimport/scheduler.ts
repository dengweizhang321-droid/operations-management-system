import { readAutomationDrain } from "../automation-drain";
import type { RunInternalTask } from "../tmall-isolated-helper";
import { jdLogisticsAutoimportRoute, jdLogisticsAutoimportAccountKeyHeader, jdLogisticsAutoimportAttemptIdHeader, jdLogisticsAutoimportChainHeader,
  jdLogisticsAutoimportCompletedSourcesHeader, jdLogisticsAutoimportLogicalRunIdHeader, jdLogisticsAutoimportPlanDateHeader, jdLogisticsAutoimportRuleKeyHeader,
  jdLogisticsAutoimportSourcesHeader, type AutoimportJdLogisticsTask } from "./jd-logistics-runner";

/**
 * Main-thread poller mounted alongside `serveIsolatedHelper` (see
 * `serveCommand`'s `isMainThread` branch in `tools/tmall-sycm-cookie-pipeline.ts`).
 * Every 10 seconds it asks the backend for a due task, and — only if the helper
 * is otherwise idle and not draining — claims the shared `legacy` coordination
 * slot through `serveIsolatedHelper`'s in-process `runInternalTask` entry point
 * (see `tools/tmall-isolated-helper.ts`), which calls `IsolatedHelperSlots.claim`/
 * `admitBusiness` directly. This gets the *exact same* mutual exclusion against a
 * concurrent n8n execution as `/coordination/claim` (same `legacy` slot, same
 * drain check, same retired/waitReleased bookkeeping) without going through the
 * HTTP front door's n8n-only admission (`admitPiBusinessN8nNode` requires a
 * numeric n8n execution id resolvable in the local n8n SQLite database, which a
 * backend task id is not, and is not relaxed for this caller). The claimed task
 * is then run in the worker thread that slot spawns via `/jd-logistics/autoimport-run`,
 * same as before.
 *
 * Disable with the environment variable `TERUISI_AUTOIMPORT_POLLER=off` (default on).
 */

const pollIntervalMs = 10_000;
const workflowKey = "jd-logistics";
const n8nExecutionIdHeader = "x-teruisi-n8n-execution-id";
// 阻断1 (任务指令): exponential backoff for claim failures, starting at the
// ordinary 10s tick and capped at 30 minutes, so a sustained outage (most
// notably `autoimport_not_provisioned` before 授权下发步骤.md has been run)
// does not hammer the backend every 10 seconds forever.
const claimBackoffInitialMs = 10_000;
const claimBackoffMaxMs = 30 * 60_000;
const autoimportNotProvisionedCode = "autoimport_not_provisioned";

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

async function helperHealth(deps: SchedulerDependencies) {
  const response = await (deps.request ?? fetch)(helperUrl(deps.helperPort, "/health"), { method: "GET", redirect: "manual", signal: AbortSignal.timeout(5_000) });
  if (!response.ok) throw new Error("AUTOIMPORT_SCHEDULER_HELPER_HEALTH_UNAVAILABLE");
  return response.json() as Promise<{ busy: boolean; activeWorkflow: string | null; drain: unknown }>;
}

/** Backend "is anything due" check (plan B `claim` contract). Returns the claimed
 * task, or null when nothing is due right now. `workerId` is a fixed per-helper
 * identity so a crashed/restarted helper reclaims cleanly rather than orphaning. */
async function claimBackendTask(deps: SchedulerDependencies, backendBaseUrl: string): Promise<AutoimportJdLogisticsTask | null> {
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
  const payload = await response.json().catch(() => null) as { task: AutoimportJdLogisticsTask | null } | null;
  if (!payload || payload.task === undefined) throw new Error("AUTOIMPORT_SCHEDULER_CLAIM_RESPONSE_INVALID");
  return payload.task;
}

async function reportAbandon(deps: SchedulerDependencies, backendBaseUrl: string, task: AutoimportJdLogisticsTask, reason: "lock_busy" | "helper_busy") {
  await (deps.request ?? fetch)(`${backendBaseUrl}/api/workflow/autoimport/report`, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(15_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: backendBaseUrl },
    body: JSON.stringify({ kind: "abandon", logicalRunId: task.logicalRunId, attemptId: task.attemptId, reason }),
  }).catch(() => undefined); // Best-effort: the backend's own heartbeat timeout reclaims this attempt regardless.
}

/** Claims the shared `legacy` coordination slot through the helper's in-process
 * `runInternalTask` entry point (same mutual exclusion as n8n's `/coordination/claim`,
 * none of n8n's own admission requirements), then runs the task in the worker
 * thread that slot spawns via the header-only autoimport-run route. Returns the
 * parsed JSON body of that route's response, or `{ started: false }` if the slot
 * claim itself was refused/waiting (meaning: never started, safe to abandon). */
async function claimAndRun(deps: SchedulerDependencies, executionId: string, task: AutoimportJdLogisticsTask) {
  const headers: Record<string, string> = {
    [n8nExecutionIdHeader]: executionId,
    [jdLogisticsAutoimportLogicalRunIdHeader]: task.logicalRunId, [jdLogisticsAutoimportAttemptIdHeader]: task.attemptId,
    [jdLogisticsAutoimportRuleKeyHeader]: task.ruleKey, [jdLogisticsAutoimportChainHeader]: task.chain,
    [jdLogisticsAutoimportAccountKeyHeader]: task.accountKey, [jdLogisticsAutoimportPlanDateHeader]: task.planDate,
    [jdLogisticsAutoimportSourcesHeader]: task.sources.join(","),
    [jdLogisticsAutoimportCompletedSourcesHeader]: task.completedSources.join(","),
  };
  const result = await deps.runInternalTask!({ workflow: workflowKey, executionId }, jdLogisticsAutoimportRoute, headers);
  if (result.status !== "granted") return { started: false as const };
  // Once the internal claim was granted, the attempt has started: a non-ok response here
  // (worker crash, invalid headers, helper_slot_unavailable) is a real failure already reported
  // (or left to the backend's own heartbeat timeout to reclaim), never a "never started" abandon.
  if (result.response.status < 200 || result.response.status >= 300) throw new Error(`AUTOIMPORT_SCHEDULER_RUN_CALL_FAILED_${result.response.status}`);
  return { started: true, body: result.response.body };
}

/** Mutable backoff state carried across poll ticks (one instance per running
 * scheduler, never shared). `nextAllowedClaimAt` gates whether this tick even
 * attempts a claim call; `lastLoggedCode` is the last failure code a log line
 * was already emitted for, so a sustained failure logs once on first
 * occurrence and once on recovery, never once per 10-second tick. */
type ClaimBackoffState = { nextAllowedClaimAt: number; currentDelayMs: number; lastLoggedCode: string | null };

function newClaimBackoffState(): ClaimBackoffState {
  return { nextAllowedClaimAt: 0, currentDelayMs: 0, lastLoggedCode: null };
}

function claimFailureCode(error: unknown): string {
  return error instanceof ClaimFailedWithCode ? error.upstreamCode : "unknown";
}

/** One poll cycle. Never throws: all failures are logged and swallowed so a
 * transient backend/helper hiccup never crashes the helper process. */
async function pollOnce(deps: SchedulerDependencies, backendBaseUrl: string, backoff: ClaimBackoffState) {
  const log = deps.log ?? (() => undefined);
  try {
    const health = await helperHealth(deps);
    if (health.drain) return; // Maintenance drain: never claim during drain, matching the existing n8n protocol.
    if (health.busy || health.activeWorkflow) return; // Something else (n8n or a previous poll) already owns the helper.
    // 阻断1 (任务指令): while backing off from a prior claim failure, skip the
    // claim call entirely this tick rather than making (and likely failing)
    // another request every 10 seconds.
    if (Date.now() < backoff.nextAllowedClaimAt) return;
    let task: AutoimportJdLogisticsTask | null;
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
    if (!task) return;
    log(`[autoimport] claimed task logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} ruleKey=${task.ruleKey}`);
    const executionId = `autoimport-${task.logicalRunId}-${task.attemptId}`.slice(0, 128);
    const result = await claimAndRun(deps, executionId, task);
    if (!result.started) {
      // The coordination claim itself was refused/waiting: this attempt never started.
      log(`[autoimport] abandoned (helper_busy) logicalRunId=${task.logicalRunId} attemptId=${task.attemptId}`);
      await reportAbandon(deps, backendBaseUrl, task, "helper_busy");
      return;
    }
    log(`[autoimport] finished logicalRunId=${task.logicalRunId} attemptId=${task.attemptId} result=${JSON.stringify(result.body)}`);
  } catch (error) {
    log(`[autoimport] poll cycle error: ${error instanceof Error ? error.message : String(error)}`);
  }
}

export type AutoimportScheduler = { stop: () => void };

/** Starts the 10-second poller. No-op (returns a stop() that does nothing) when
 * `TERUISI_AUTOIMPORT_POLLER=off`. Must be called from the helper's main thread,
 * after `serveIsolatedHelper` is already listening on `deps.helperPort`. */
export function startJdLogisticsAutoimportScheduler(deps: SchedulerDependencies): AutoimportScheduler {
  if (process.env.TERUISI_AUTOIMPORT_POLLER === "off") return { stop: () => undefined };
  // Without the in-process slot entry nothing could ever run; do not claim tasks that would only time out.
  if (!deps.runInternalTask) { console.error("[autoimport] scheduler not started: AUTOIMPORT_SCHEDULER_RUN_INTERNAL_TASK_MISSING"); return { stop: () => undefined }; }
  const backendBaseUrl = deps.backendBaseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000";
  const backoff = newClaimBackoffState();
  let running = false;
  const timer = setInterval(() => {
    if (running) return; // A single poll cycle (including the full task run) at a time.
    running = true;
    void pollOnce(deps, backendBaseUrl, backoff).finally(() => { running = false; });
  }, pollIntervalMs);
  timer.unref?.();
  return { stop: () => clearInterval(timer) };
}
