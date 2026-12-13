import assert from "node:assert/strict";
import test from "node:test";

import {
  jdGroupClaimWouldBeRefused, maxConcurrentTasks, newClaimBackoffState, pollOnce, tmallGroupClaimWouldBeRefused,
  type HelperHealth, type InFlightAttempts, type SchedulerDependencies,
} from "../tools/autoimport/scheduler";

/**
 * 并行调度 (方案.md tmall-daily-task-queue-20261205 §3 items 1-3): unit tests
 * for pollOnce's claim loop -- global concurrency cap, the excludeBrowserGroups
 * prediction that replaces "claim then abandon(helper_busy)" (反审 应修1), and
 * that excluding one browserGroup does not stop the same tick from claiming a
 * different group. These drive pollOnce directly (exported for this purpose)
 * rather than the real 10-second `setInterval` in startAutoimportScheduler,
 * which would make a reliable test far slower and flakier for no extra
 * coverage.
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
 * exhausted) and whose /claim responses come from `claimQueue` -- mirroring
 * the real backend's own exclusion (backend/workflow/autoimport.py's
 * tick_and_claim): a queued task whose browserGroup is in the request body's
 * `excludeBrowserGroups` is skipped over (not returned, not consumed), the
 * same as the real backend would never claim it. Every call is recorded in
 * `calls` for assertion. */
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
      const excluded = new Set<string>((body?.excludeBrowserGroups as string[] | undefined) ?? []);
      while (claimIndex < options.claimQueue.length) {
        const candidate = options.claimQueue[claimIndex];
        claimIndex += 1;
        if (candidate === null) return jsonResponse({ task: null });
        if (!excluded.has(candidate.browserGroup)) return jsonResponse({ task: candidate });
        // Excluded: the real backend would have skipped this row and kept
        // scanning for a different due group, never consuming an attempt on it.
      }
      return jsonResponse({ task: null });
    }
    if (url.endsWith("/api/workflow/autoimport/report")) {
      return jsonResponse({ status: "pending_claim" });
    }
    throw new Error(`unexpected fake request url: ${url}`);
  }) as unknown as typeof fetch;
  return { request, calls };
}

// The six real stores (backend/workflow/autoimport_rules.json's tmall_daily
// rules) -- matches what `tools/tmall-sycm-cookie-pipeline.ts`'s real
// `serveCommand` passes (every enabled Tmall store's storeKey from
// `loadTmallStores()`), not a magic number of stores this suite invented on
// its own.
const defaultTmallStoreKeys = ["tmall-yijiu", "tmall-lili", "tmall-tuofeng", "tmall-cuizhiwang", "tmall-masitu", "tmall-yiyong"];

function deps(request: typeof fetch, runInternalTask?: SchedulerDependencies["runInternalTask"], tmallStoreKeys: readonly string[] = defaultTmallStoreKeys): { deps: SchedulerDependencies; logs: string[] } {
  const logs: string[] = [];
  return { deps: { helperPort: 15791, request, log: message => logs.push(message), runInternalTask, tmallStoreKeys }, logs };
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
  const inFlight: InFlightAttempts = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  // Both tasks were claimed and started running in the same tick (neither
  // awaited the other to finish) -- the claim loop never blocks on a task's
  // own run, matching the fire-and-forget design (方案.md §3 item 3).
  assert.deepEqual(new Set(started), new Set(["autoimport-run-jd-run-jd-attempt", "autoimport-run-tmall-lili-run-tmall-lili-attempt"]));
  assert.equal(inFlight.size, 2);
  assert.ok(inFlight.has("run-jd-attempt"));
  assert.ok(inFlight.has("run-tmall-lili-attempt"));
  // Finish both and confirm each attempt's own entry is cleared.
  finishLater.get("autoimport-run-jd-run-jd-attempt")!();
  finishLater.get("autoimport-run-tmall-lili-run-tmall-lili-attempt")!();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(inFlight.size, 0);
});

test("唤醒等待: mayClaim 在 health 读取之后为 false 时，pollOnce 不发 claim 请求", async () => {
  const { request, calls } = fakeRequest({ healthQueue: [healthBody()], claimQueue: [task({ logicalRunId: "run-jd", browserGroup: "jd" })] });
  const { deps: schedulerDeps } = deps(request, async () => ({ status: "granted", response: { status: 200, body: {} } }));
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set(), () => false);
  assert.equal(calls.some(call => call.url.endsWith("/health")), true);
  assert.equal(calls.some(call => call.url.endsWith("/claim")), false);
});

test("并行调度 反审 可选2: a new attempt for the same browserGroup is tracked independently of an earlier still-running attempt for that group", async () => {
  // Simulates the backend's own 15-minute heartbeat-stale reclaim returning
  // a logical run to pending_claim while this process's original
  // runClaimedTask call for that attempt is still stuck (e.g. a hung HTTP
  // call that never resolves) -- a later tick claims a *new* attempt for
  // the *same* group. Tracking by attemptId (not group) means both get
  // their own entry, and the first attempt's eventual finish only removes
  // its own entry, never the second's.
  const finishLater = new Map<string, () => void>();
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    await new Promise<void>(resolve => { finishLater.set(identity.executionId, resolve); });
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request } = fakeRequest({
    healthQueue: [healthBody()],
    claimQueue: [task({ logicalRunId: "run-jd-1", browserGroup: "jd" }), null],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  const inFlight: InFlightAttempts = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  assert.equal(inFlight.size, 1);
  assert.ok(inFlight.has("run-jd-1-attempt"));
  // A second tick claims a *new* attempt for the same "jd" group while the
  // first is still stuck -- a fresh fakeRequest since claimIndex is per-instance.
  const { request: secondRequest } = fakeRequest({
    healthQueue: [healthBody()],
    claimQueue: [task({ logicalRunId: "run-jd-2", browserGroup: "jd" }), null],
  });
  const { deps: secondDeps } = deps(secondRequest, runInternalTask);
  await pollOnce(secondDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  // Both attempts are tracked: inFlight grew to 2, not stuck at 1.
  assert.equal(inFlight.size, 2);
  assert.ok(inFlight.has("run-jd-1-attempt"));
  assert.ok(inFlight.has("run-jd-2-attempt"));
  // Finishing the second attempt only removes its own entry -- the first,
  // still-stuck attempt's entry survives.
  finishLater.get("autoimport-run-jd-2-run-jd-2-attempt")!();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(inFlight.size, 1);
  assert.ok(inFlight.has("run-jd-1-attempt"));
  // Finish the first too, for cleanliness.
  finishLater.get("autoimport-run-jd-1-run-jd-1-attempt")!();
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
  const inFlight: InFlightAttempts = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  assert.equal(inFlight.size, maxConcurrentTasks);
});

test("并行调度 反审 应修1 / 反审 2026-12 第 2 轮 应修6: a legacy slot held by a real n8n workflow excludes the jd group AND every Tmall store's own group from the claim request itself -- no claim, no abandon for either", async () => {
  // 反审 2026-12 第 2 轮 应修6 correction: a non-task-queue legacy slot
  // (tools/tmall-isolated-helper.ts's decide()) blocks every Tmall store's
  // claim too, not only jd's -- there is no "a different group still
  // claims" case while the legacy slot is held by a real (non-task-queue)
  // n8n workflow; this test previously (incorrectly) expected a Tmall
  // group to still claim here. It no longer does.
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    // The legacy slot is occupied by a real n8n jackyun execution (taskQueue
    // absent) -- the jd group must be excluded from the claim request body
    // itself, never claimed and then abandoned.
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun", taskQueue: false }] })],
    claimQueue: [
      task({ logicalRunId: "run-jd", browserGroup: "jd" }),
      task({ logicalRunId: "run-tmall-lili", browserGroup: "tmall-lili", chain: "tmall_daily", accountKey: "tmall-lili" }),
      null,
    ],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const claimCalls = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/claim"));
  assert.ok(claimCalls.every(call => (call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("jd")));
  assert.ok(claimCalls.every(call => (call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("tmall-lili")));
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, []); // No abandon call at all: neither task was ever claimed in the first place.
  assert.deepEqual(started, []); // Neither the jd-group task nor the Tmall-group task was ever run.
});

test("并行调度 反审 应修1: a jd-group task that is still returned despite exclusion (TOCTOU) is abandoned as helper_busy, not run", async () => {
  // Simulates the narrow race the exclusion prediction cannot fully close:
  // the backend still returns a jd task (e.g. a stale/racing claim) even
  // though this tick's own /health read said the legacy slot was busy with
  // non-task-queue work -- here forced by a fake backend that ignores
  // excludeBrowserGroups entirely. runInternalTask's own "waiting" response
  // (the real helper pool refusing the claim) must fall through to the
  // existing abandon(helper_busy) fallback in runClaimedTask, never be
  // treated as "granted".
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "waiting", reason: "legacy_workflow_active" };
  };
  const calls: Array<{ url: string; body: unknown }> = [];
  let claimed = false;
  const request = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, body });
    if (url.endsWith("/health")) return jsonResponse(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun", taskQueue: false }] }));
    if (url.endsWith("/api/workflow/autoimport/claim")) {
      // Returns the one task exactly once, then null (matching a real
      // backend after this logical run is `running`) -- pollOnce's own
      // while loop would otherwise spin forever reclaiming an unbounded
      // stream of "due" tasks the backend never actually stops offering.
      if (claimed) return jsonResponse({ task: null });
      claimed = true;
      return jsonResponse({ task: task({ logicalRunId: "run-jd", browserGroup: "jd" }) });
    }
    if (url.endsWith("/api/workflow/autoimport/report")) return jsonResponse({ status: "pending_claim" });
    throw new Error(`unexpected url: ${url}`);
  }) as unknown as typeof fetch;
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  assert.deepEqual(started, ["autoimport-run-jd-run-jd-attempt"]); // runInternalTask was called but never reached "granted".
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, [{ url: "http://localhost:3000/api/workflow/autoimport/report", body: { kind: "abandon", logicalRunId: "run-jd", attemptId: "run-jd-attempt", reason: "helper_busy" } }]);
});

test("并行调度 反审 应修1: a Tmall slot held by this scheduler's own task-queue work (taskQueue=true) does not exclude the jd group", async () => {
  // Unlike a legacy slot (singular -- only one execution can ever hold it,
  // so any legacy slot at all always excludes a *new* jd claim, see
  // jdGroupClaimWouldBeRefused's own test), a Tmall-store slot is a
  // different resource; the carve-out means a task-queue-origin Tmall slot
  // must not exclude jd.
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: "tmall-lili", workflow: "tmall", taskQueue: true }] })],
    claimQueue: [task({ logicalRunId: "run-jd", browserGroup: "jd" }), null],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const claimCalls = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/claim"));
  // "jd" itself is not excluded by a task-queue-origin Tmall slot (the
  // carve-out this test is named for) -- tmall-daily-task-queue-20261205 §4
  // item 2 separately excludes that exact busy store's own group
  // ("tmall-lili"), which is correct and orthogonal to this test's claim:
  // this scenario's queued task is for "jd" regardless.
  assert.ok(claimCalls.every(call => !(call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("jd")));
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, []);
  assert.deepEqual(started, ["autoimport-run-jd-run-jd-attempt"]);
});

test("jdGroupClaimWouldBeRefused: blocked by any legacy slot regardless of taskQueue, and by a non-task-queue Tmall slot", () => {
  assert.equal(jdGroupClaimWouldBeRefused(healthBody()), false);
  // Case 1: any legacy slot at all blocks, even one this scheduler's own
  // different jd task put there (a different execution still occupying it,
  // e.g. waiting out the idle reaper) -- this is the exact case the old
  // "claim then abandon" pattern missed.
  assert.equal(jdGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun" }] })), true);
  assert.equal(jdGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jd-logistics", taskQueue: true }] })), true);
  // Case 2: a Tmall slot without taskQueue=true (real n8n Tmall workflow) blocks.
  assert.equal(jdGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: "tmall-lili", workflow: "tmall" }] })), true);
  // A Tmall slot that IS task-queue-origin does not block (the carve-out).
  assert.equal(jdGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: "tmall-lili", workflow: "tmall", taskQueue: true }] })), false);
});

test("tmallGroupClaimWouldBeRefused: blocked by this exact store's own slot, or a non-task-queue legacy slot", () => {
  assert.equal(tmallGroupClaimWouldBeRefused(healthBody(), "tmall-lili"), false);
  // Case 1: this exact store's slot already exists (any origin).
  assert.equal(tmallGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: "tmall-lili", workflow: "tmall", taskQueue: true }] }), "tmall-lili"), true);
  // A different store's slot does not block this store.
  assert.equal(tmallGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: "tmall-yijiu", workflow: "tmall", taskQueue: true }] }), "tmall-lili"), false);
  // Case 2: legacy slot held by a real n8n workflow (no taskQueue) blocks.
  assert.equal(tmallGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun" }] }), "tmall-lili"), true);
  // Legacy slot held by this scheduler's own jd task-queue work does not block.
  assert.equal(tmallGroupClaimWouldBeRefused(healthBody({ storeExecutions: [{ storeKey: null, workflow: "jd-logistics", taskQueue: true }] }), "tmall-lili"), false);
});

test("并行调度 (tmall-daily-task-queue-20261205 §4 item 2): a busy Tmall store slot excludes exactly that store's own browserGroup from the claim request, a different store's group still claims", async () => {
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    // tmall-yijiu's own real n8n execution already holds that store's slot
    // (taskQueue absent) -- its own browserGroup ("tmall-yijiu") must be
    // excluded from the claim request itself, the same TOCTOU-avoidance the
    // "jd" group already gets from jdGroupClaimWouldBeRefused.
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: "tmall-yijiu", workflow: "tmall", taskQueue: false }] })],
    claimQueue: [
      task({ logicalRunId: "run-tmall-yijiu", browserGroup: "tmall-yijiu", chain: "tmall_daily", accountKey: "tmall-yijiu" }),
      task({ logicalRunId: "run-tmall-lili", browserGroup: "tmall-lili", chain: "tmall_daily", accountKey: "tmall-lili" }),
      null,
    ],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const claimCalls = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/claim"));
  assert.ok(claimCalls.every(call => (call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("tmall-yijiu")));
  assert.ok(claimCalls.every(call => !(call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("tmall-lili")));
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, []); // The excluded store's task was never offered by the fake backend at all; nothing to abandon.
  assert.deepEqual(started, ["autoimport-run-tmall-lili-run-tmall-lili-attempt"]);
});

test("并行调度: a Tmall store with no slot at all in /health is never excluded (tmallGroupClaimWouldBeRefused's own step 1 requires an existing slot)", async () => {
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    healthQueue: [healthBody()], // No store slots at all.
    claimQueue: [task({ logicalRunId: "run-tmall-yijiu", browserGroup: "tmall-yijiu", chain: "tmall_daily", accountKey: "tmall-yijiu" }), null],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const claimCalls = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/claim"));
  assert.ok(claimCalls.every(call => !(call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.length));
  assert.deepEqual(started, ["autoimport-run-tmall-yijiu-run-tmall-yijiu-attempt"]);
});

test("反审 2026-12 第 2 轮 应修6: a legacy slot held by a non-task-queue n8n workflow (jackyun) excludes EVERY configured Tmall store's group, even one with no slot at all yet in /health", async () => {
  // tools/tmall-isolated-helper.ts's decide(): for a Tmall identity, `others`
  // is `[legacy slot]` when one exists; any non-task-queue slot in `others`
  // blocks -- this refuses every Tmall store's claim at the pool level, not
  // only stores /health already happens to report a slot for. Before 应修6,
  // the scheduler's own prediction only checked storeKeys already present
  // in storeExecutions, so a store with no slot yet would still be claimed
  // and then abandoned(helper_busy) -- this test asserts that never happens.
  const started: string[] = [];
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async identity => {
    started.push(identity.executionId);
    return { status: "granted", response: { status: 200, body: { outcome: "finished" } } };
  };
  const { request, calls } = fakeRequest({
    // No Tmall store has any slot at all -- only the legacy slot, held by a
    // real n8n jackyun execution (taskQueue absent).
    healthQueue: [healthBody({ storeExecutions: [{ storeKey: null, workflow: "jackyun", taskQueue: false }] })],
    claimQueue: [
      task({ logicalRunId: "run-tmall-yijiu", browserGroup: "tmall-yijiu", chain: "tmall_daily", accountKey: "tmall-yijiu" }),
      task({ logicalRunId: "run-tmall-lili", browserGroup: "tmall-lili", chain: "tmall_daily", accountKey: "tmall-lili" }),
      task({ logicalRunId: "run-jd", browserGroup: "jd" }),
      null,
    ],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), new Set());
  const claimCalls = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/claim"));
  for (const storeKey of defaultTmallStoreKeys) {
    assert.ok(claimCalls.every(call => (call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes(storeKey)), storeKey);
  }
  assert.ok(claimCalls.every(call => (call.body as { excludeBrowserGroups?: string[] }).excludeBrowserGroups?.includes("jd")));
  const abandoned = calls.filter(call => call.url.endsWith("/api/workflow/autoimport/report"));
  assert.deepEqual(abandoned, []); // Nothing was ever claimed in the first place -- no abandon call for any excluded group.
  assert.deepEqual(started, []); // Every due task this tick's fake backend had queued belonged to an excluded group.
});

test("并行调度: maintenance drain stops the claim loop entirely, even with in-flight budget remaining", async () => {
  const runInternalTask: SchedulerDependencies["runInternalTask"] = async () => ({ status: "granted", response: { status: 200, body: {} } });
  const { request, calls } = fakeRequest({
    healthQueue: [healthBody({ drain: { reason: "maintenance" } })],
    claimQueue: [task({ logicalRunId: "run-jd", browserGroup: "jd" })],
  });
  const { deps: schedulerDeps } = deps(request, runInternalTask);
  const inFlight: InFlightAttempts = new Set();
  await pollOnce(schedulerDeps, "http://localhost:3000", newClaimBackoffState(), inFlight);
  assert.equal(calls.some(call => call.url.endsWith("/api/workflow/autoimport/claim")), false);
  assert.equal(inFlight.size, 0);
});
