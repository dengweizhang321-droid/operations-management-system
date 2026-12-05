import assert from "node:assert/strict";
import test from "node:test";

import {
  legacySlotBusyWithNonTaskQueueWork, maxConcurrentTasks, newClaimBackoffState, pollOnce,
  type HelperHealth, type InFlightGroups, type SchedulerDependencies,
} from "../tools/autoimport/scheduler";

/**
 * 并行调度 (方案.md tmall-daily-task-queue-20261205 §3 items 1-3): unit tests
 * for pollOnce's claim loop -- global concurrency cap, legacy-slot
 * non-task-queue busy detection, and that abandoning one browserGroup's
 * claim does not stop the same tick from claiming a different group. These
 * drive pollOnce directly (exported for this purpose) rather than the real
 * 10-second `setInterval` in startAutoimportScheduler, which would make a
 * reliable test far slower and flakier for no extra coverage.
 */

function jsonResponse(body: unknown, ok = true) {
  return Promise.resolve({ ok, json: async () => body } as Response);
}

function healthBody(overrides: Partial<HelperHealth> = {}): HelperHealth {
  return { busy: false, activeWorkflow: null, drain: null, storeExecutions: [], ...overrides };
}

type FakeTask = { logicalRunId: string; attemptId: string; ruleKey: string; chain: string; accountKey: string;
  planDate: string; sources: string[]; completedSources: string[]; browserGroup: string };

function task(overrides: Partial<FakeTask> & { logicalRunId: string; browserGroup: string }): FakeTask {
  return {
    attemptId: `${overrides.logicalRunId}-attempt`, ruleKey: "test-rule", chain: "jd_logistics",
    accountKey: "jd-yiyong-director", planDate: "2026-12-05", sources: ["flow"], completedSources: [],
    ...overrides,
  };
}

/** Builds a fake `request` (SchedulerDependencies.request) whose /health
 * responses come from `healthQueue` (one per call, last one repeats once
 * exhausted) and whose /claim responses come from `claimQueue` (one task per
 * call, then null forever). Every call is recorded in `calls` for assertion. */
function fakeRequest(options: { healthQueue: HelperHealth[]; claimQueue: Array<FakeTask | null> }) {
  const calls: Array<{ url: string; body: unknown }> = [];
  let healthIndex = 0;
  let claimIndex = 0;
  const request = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, body });
    if (url.endsWith("/health")) {
      const health = options.healthQueue[Math.min(healthIndex, options.healthQueue.length - 1)];
      healthIndex += 1;
      return jsonResponse(health);
    }
    if (url.endsWith("/api/workflow/autoimport/claim")) {
      const claimed = claimIndex < options.claimQueue.length ? options.claimQueue[claimIndex] : null;
      claimIndex += 1;
      return jsonResponse({ task: claimed });
    }
    if (url.endsWith("/api/workflow/autoimport/report")) {
      return jsonResponse({ status: "pending_claim" });
    }
    throw new Error(`unexpected fake request url: ${url}`);
  }) as unknown as typeof fetch;
  return { request, calls };
}

function deps(request: typeof fetch, runInternalTask?: SchedulerDependencies["runInternalTask"]): { deps: SchedulerDependencies; logs: string[] } {
  const logs: string[] = [];
  return { deps: { helperPort: 15791, request, log: message => logs.push(message), runInternalTask }, logs };
}

test("并行调度: pollOnce claims and runs different browserGroups concurrently within one tick", async () => {
  const started: string[] = [];
  const finishLater = new Map<string, () => void>();
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    await new Promise<void>(resolve => { finishLater.set(identity.executionId, resolve); });
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request } = fakeRequest({
    healthQueue: [healthBody()],
    claimQueue: [
      task({ logicalRunId: "run-jd", browserGroup: "jd" }),
      task({ logicalRunId: "run-tmall-lili", browserGroup: "tmall-lili", chain: "jd_market" }),
      null,
    ],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  const inFlight: InFlightGroups = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  // Both tasks were claimed and started running in the same tick (neither
  // awaited the other to finish) -- the claim loop never blocks on a task's
  // own run, matching the fire-and-forget design (方案.md §3 item 3).
  assert.deepEqual(new Set(started), new Set(["autoimport-run-jd-run-jd-attempt", "autoimport-run-tmall-lili-run-tmall-lili-attempt"]));
  assert.equal(inFlight.size, 2);
  assert.ok(inFlight.has("jd"));
  assert.ok(inFlight.has("tmall-lili"));
  // Finish both and confirm the group markers are cleared.
  finishLater.get("autoimport-run-jd-run-jd-attempt")!();
  finishLater.get("autoimport-run-tmall-lili-run-tmall-lili-attempt")!();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(inFlight.size, 0);
});

test("并行调度: pollOnce never exceeds maxConcurrentTasks in-flight tasks in one process", async () => {
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async () =>
    new Promise(() => undefined); // never resolves -- simulates a long-running task.
  const claimQueue = Array.from({ length: maxConcurrentTasks + 2 }, (_, index) =>
    task({ logicalRunId: `run-${index}`, browserGroup: `group-${index}` }));
  const { request } = fakeRequest({ healthQueue: [healthBody()], claimQueue });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  const inFlight: InFlightGroups = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  assert.equal(inFlight.size, maxConcurrentTasks);
});

test("并行调度: a jd-group task is abandoned as helper_busy when the legacy slot is held by a real n8n workflow, but a different group still claims", async () => {
  const abandonedReasons: unknown[] = [];
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    // The legacy slot is occupied by a real n8n jackyun execution (taskQueue
    // absent) -- a jd-group claim must be abandoned without ever calling
    // runInternalTask for it.
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun", taskQueue: false }] })],
    claimQueue: [
      task({ logicalRunId: "run-jd", browserGroup: "jd" }),
      task({ logicalRunId: "run-tmall-lili", browserGroup: "tmall-lili", chain: "jd_market" }),
      null,
    ],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  for (const call of calls) {
    if (call.url.endsWith("/api/workflow/autoimport/report")) abandonedReasons.push(call.body);
  }
  assert.deepEqual(abandonedReasons, [{ kind: "abandon", logicalRunId: "run-jd", attemptId: "run-jd-attempt", reason: "helper_busy" }]);
  // The jd-group task was never run (runInternalTask only saw the other group).
  assert.deepEqual(started, ["autoimport-run-tmall-lili-run-tmall-lili-attempt"]);
});

test("并行调度: a legacy slot held by this scheduler's own task-queue work (taskQueue=true) does not trigger helper_busy abandon", async () => {
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: null, workflow: "jd-logistics", taskQueue: true }] })],
    claimQueue: [task({ logicalRunId: "run-jd", browserGroup: "jd" }), null],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, []);
  assert.deepEqual(started, ["autoimport-run-jd-run-jd-attempt"]);
});

test("legacySlotBusyWithNonTaskQueueWork: true only for a storeKey=null slot without taskQueue=true", () => {
  assert.equal(legacySlotBusyWithNonTaskQueueWork(healthBody()), false);
  assert.equal(legacySlotBusyWithNonTaskQueueWork(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun" }] })), true);
  assert.equal(legacySlotBusyWithNonTaskQueueWork(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jd-logistics", taskQueue: true }] })), false);
  assert.equal(legacySlotBusyWithNonTaskQueueWork(healthBody({ storeExecutions: [{ storeKey: "tmall-lili", workflow: "tmall", taskQueue: true }] })), false);
});

test("并行调度: maintenance drain stops the claim loop entirely, even with in-flight budget remaining", async () => {
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async () => ({ status: "granted", response: { status: 200, body: {} } });
  const { request, calls } = fakeRequest({
    healthQueue: [healthBody({ drain: { reason: "maintenance" } })],
    claimQueue: [task({ logicalRunId: "run-jd", browserGroup: "jd" })],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  const inFlight: InFlightGroups = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  assert.equal(calls.some(call => call.url.endsWith("/api/workflow/autoimport/claim")), false);
  assert.equal(inFlight.size, 0);
});
