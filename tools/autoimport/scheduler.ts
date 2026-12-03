import { readAutomationDrain } from "../automation-drain";
import { jdLogisticsAutoimportRoute, jdLogisticsAutoimportAccountKeyHeader, jdLogisticsAutoimportAttemptIdHeader, jdLogisticsAutoimportChainHeader,
  jdLogisticsAutoimportLogicalRunIdHeader, jdLogisticsAutoimportPlanDateHeader, jdLogisticsAutoimportRuleKeyHeader, jdLogisticsAutoimportSourcesHeader,
  type AutoimportJdLogisticsTask } from "./jd-logistics-runner";

/**
 * Main-thread poller mounted alongside `serveIsolatedHelper` (see
 * `serveCommand`'s `isMainThread` branch in `tools/tmall-sycm-cookie-pipeline.ts`).
 * Every 10 seconds it asks the backend for a due task, and — only if the helper
 * is otherwise idle and not draining — claims the shared `legacy` coordination
 * slot through the *exact same* `/coordination/claim` HTTP admission n8n uses,
 * then forwards the claimed task to the worker thread that spawns via
 * `/jd-logistics/autoimport-run`. It never touches the pool's internal state
 * directly: claiming and forwarding go through the helper's own loopback HTTP
 * front door, so a real n8n execution and this poller are indistinguishable to
 * the pool and always mutually exclusive.
 *
 * Disable with the environment variable `TERUISI_AUTOIMPORT_POLLER=off` (default on).
 */

const pollIntervalMs = 10_000;
const workflowKey = "jd-logistics";
const n8nExecutionIdHeader = "x-teruisi-n8n-execution-id";
const workflowCoordinationKeyHeader = "x-teruisi-workflow-key";
const workflowCoordinationAttemptHeader = "x-teruisi-coordination-attempt";

export type SchedulerDependencies = {
  helperPort: number;
  /** Backend base URL for the Django-tasked claim contract, proxied through Next. */
  backendBaseUrl?: string;
  request?: typeof fetch;
  log?: (message: string) => void;
};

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
  if (!response.ok) throw new Error("AUTOIMPORT_SCHEDULER_CLAIM_CALL_FAILED");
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

/** Claims the shared coordination slot through the same admission path n8n uses,
 * then forwards the task to the worker thread via the header-only autoimport-run
 * route. Returns the parsed JSON body of that route's response, or null if the
 * coordination claim was refused/waiting (meaning: never started, safe to abandon). */
async function claimAndRun(deps: SchedulerDependencies, executionId: string, task: AutoimportJdLogisticsTask) {
  const claimResponse = await (deps.request ?? fetch)(helperUrl(deps.helperPort, "/coordination/claim"), {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(10_000),
    headers: { [n8nExecutionIdHeader]: executionId, [workflowCoordinationKeyHeader]: workflowKey, [workflowCoordinationAttemptHeader]: "0" },
  });
  const claimPayload = await claimResponse.json().catch(() => null) as { ok: boolean; coordinationStatus?: "granted" | "waiting" } | null;
  if (!claimResponse.ok || !claimPayload?.ok || claimPayload.coordinationStatus !== "granted") return { started: false as const };
  const runResponse = await (deps.request ?? fetch)(helperUrl(deps.helperPort, jdLogisticsAutoimportRoute), {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(30 * 60_000),
    headers: {
      [n8nExecutionIdHeader]: executionId,
      [jdLogisticsAutoimportLogicalRunIdHeader]: task.logicalRunId, [jdLogisticsAutoimportAttemptIdHeader]: task.attemptId,
      [jdLogisticsAutoimportRuleKeyHeader]: task.ruleKey, [jdLogisticsAutoimportChainHeader]: task.chain,
      [jdLogisticsAutoimportAccountKeyHeader]: task.accountKey, [jdLogisticsAutoimportPlanDateHeader]: task.planDate,
      [jdLogisticsAutoimportSourcesHeader]: task.sources.join(","),
    },
  });
  // Once the coordination claim was granted, the attempt has started: a non-ok response here
  // (worker crash, invalid headers, helper_slot_unavailable) is a real failure already reported
  // (or left to the backend's own heartbeat timeout to reclaim), never a "never started" abandon.
  if (!runResponse.ok) throw new Error(`AUTOIMPORT_SCHEDULER_RUN_CALL_FAILED_${runResponse.status}`);
  return { started: true, body: await runResponse.json().catch(() => null) };
}

/** One poll cycle. Never throws: all failures are logged and swallowed so a
 * transient backend/helper hiccup never crashes the helper process. */
async function pollOnce(deps: SchedulerDependencies, backendBaseUrl: string) {
  const log = deps.log ?? (() => undefined);
  try {
    const health = await helperHealth(deps);
    if (health.drain) return; // Maintenance drain: never claim during drain, matching the existing n8n protocol.
    if (health.busy || health.activeWorkflow) return; // Something else (n8n or a previous poll) already owns the helper.
    const task = await claimBackendTask(deps, backendBaseUrl);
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
  const backendBaseUrl = deps.backendBaseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000";
  let running = false;
  const timer = setInterval(() => {
    if (running) return; // A single poll cycle (including the full task run) at a time.
    running = true;
    void pollOnce(deps, backendBaseUrl).finally(() => { running = false; });
  }, pollIntervalMs);
  timer.unref?.();
  return { stop: () => clearInterval(timer) };
}
