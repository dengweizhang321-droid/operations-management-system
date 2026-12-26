import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { IsolatedHelperSlots, isolatedRequestIdentity, runBounded, spawnIsolatedHelper, type HelperSlot, type SlotIdentity } from "../tools/tmall-isolated-helper";

function identity(storeKey: string, executionId: string): SlotIdentity {
  return { key: storeKey, storeKey, workflow: "tmall", executionId };
}
function fixture() {
  const finishes = new Map<string, (clean: boolean) => void>();
  const starts: string[] = [];
  const allowed = new Set(["tmall-lili", "tmall-yijiu", "tmall-yiyong", "tmall-tuofeng", "tmall-cuizhiwang", "tmall-masitu"]);
  const pool = new IsolatedHelperSlots(allowed, async (owner, finish) => {
    starts.push(owner.key); finishes.set(owner.key, finish);
    return { port: 12345, token: "synthetic", stop: async () => undefined };
  });
  return { pool, finishes, starts, allowed };
}

test("six independent Tmall slots start without waiting for another store", async () => {
  const { pool, allowed, starts } = fixture();
  const decisions = [...allowed].map((key, index) => pool.claim(identity(key, String(index))));
  assert.ok(decisions.every(item => item.status === "granted"));
  await Promise.all(decisions.map(item => item.slot!.ready));
  assert.equal(new Set(starts).size, 6);
  assert.equal(pool.summary().length, 6);
});

test("simultaneous same-store claims reserve synchronously and spawn once", async () => {
  const { pool, starts } = fixture();
  const first = pool.claim(identity("tmall-lili", "100"));
  assert.equal(pool.claim(identity("tmall-lili", "101")).status, "waiting");
  assert.equal(pool.claim(identity("tmall-lili", "100")).slot, first.slot);
  assert.equal(pool.claim(identity("tmall-yijiu", "100")).reason, "execution_store_context_mismatch");
  await first.slot!.ready;
  assert.deepEqual(starts, ["tmall-lili"]);
  assert.equal(pool.lookup(identity("tmall-lili", "101")), null);
});

test("one failed/finished store releases only itself, and late callbacks cannot remove a replacement", async () => {
  const { pool, finishes } = fixture();
  const first = pool.claim(identity("tmall-lili", "100"));
  const other = pool.claim(identity("tmall-yijiu", "200"));
  await Promise.all([first.slot!.ready, other.slot!.ready]);
  const finish = finishes.get("tmall-lili")!;
  assert.equal(pool.admitBusiness(identity("tmall-lili", "100")), first.slot);
  finish(true);
  assert.equal(pool.lookup(identity("tmall-yijiu", "200")), other.slot);
  assert.equal(pool.claim(identity("tmall-lili", "100")).reason, "execution_already_finished");
  const retry = pool.claim(identity("tmall-lili", "101"));
  await retry.slot!.ready;
  finish(true);
  assert.equal(pool.lookup(identity("tmall-lili", "101")), retry.slot);
});

test("clean idle release of a claim-only slot does not retire the execution, so the same id can re-claim", async () => {
  const diagnostics: Array<Record<string, unknown>> = [];
  const finishes = new Map<string, (clean: boolean) => void>();
  const pool = new IsolatedHelperSlots(new Set(["tmall-masitu"]), async (owner, finish) => {
    finishes.set(owner.key, finish);
    return { port: 12345, token: "synthetic", stop: async () => undefined };
  }, () => false, diagnostic => { diagnostics.push(diagnostic); });
  const first = pool.claim(identity("tmall-masitu", "300"));
  await first.slot!.ready;
  assert.equal(first.slot!.businessForwarded, false);
  finishes.get("tmall-masitu")!(true);
  assert.equal(pool.slots.size, 0);
  const again = pool.claim(identity("tmall-masitu", "300"));
  assert.equal(again.status, "granted");
  assert.notEqual(again.slot, first.slot);
  await again.slot!.ready;
  assert.deepEqual(diagnostics, [{ event: "helper_idle_release_not_retired", workflow: "tmall", storeKey: "tmall-masitu", executionId: "300", reason: "claim_only_idle_release" }]);
});

test("clean release after a business route was forwarded still retires the execution, and rejection is reported", async () => {
  const diagnostics: Array<Record<string, unknown>> = [];
  const finishes = new Map<string, (clean: boolean) => void>();
  const pool = new IsolatedHelperSlots(new Set(["tmall-masitu"]), async (owner, finish) => {
    finishes.set(owner.key, finish);
    return { port: 12345, token: "synthetic", stop: async () => undefined };
  }, () => false, diagnostic => { diagnostics.push(diagnostic); });
  const first = pool.claim(identity("tmall-masitu", "301"));
  await first.slot!.ready;
  assert.equal(pool.admitBusiness(identity("tmall-masitu", "301")), first.slot);
  finishes.get("tmall-masitu")!(true);
  const again = pool.claim(identity("tmall-masitu", "301"));
  assert.equal(again.reason, "execution_already_finished");
  assert.deepEqual(diagnostics, [{ event: "helper_claim_rejected", workflow: "tmall", storeKey: "tmall-masitu", executionId: "301", reason: "execution_already_finished" }]);
});

test("admitBusiness marks only a matching running slot; a mismatched identity leaves a claim-only slot re-claimable", async () => {
  const { pool, finishes } = fixture();
  const claimed = pool.claim(identity("tmall-lili", "400"));
  await claimed.slot!.ready;
  assert.equal(pool.admitBusiness(identity("tmall-lili", "999")), null);
  assert.equal(claimed.slot!.businessForwarded, false);
  finishes.get("tmall-lili")!(true);
  const again = pool.claim(identity("tmall-lili", "400"));
  assert.equal(again.status, "granted");
  assert.notEqual(again.slot, claimed.slot);
  await again.slot!.ready;
  assert.equal(pool.admitBusiness(identity("tmall-lili", "400")), again.slot);
  assert.equal(again.slot!.businessForwarded, true);
  finishes.get("tmall-lili")!(true);
  assert.equal(pool.claim(identity("tmall-lili", "400")).reason, "execution_already_finished");
});

test("unclean exit of a claim-only slot releases it without retiring the execution", async () => {
  const { pool, finishes } = fixture();
  await pool.claim(identity("tmall-lili", "302")).slot!.ready;
  finishes.get("tmall-lili")!(false);
  assert.equal(pool.slots.size, 0);
  assert.equal(pool.claim(identity("tmall-lili", "302")).status, "granted");
});

test("a start timeout releases the slot once the thread exits, in either order, and never touches a newer slot", async () => {
  for (const exitFirst of [false, true]) {
    const diagnostics: string[] = [];
    let finish!: (clean: boolean) => void, fail!: (error: Error) => void;
    const pool = new IsolatedHelperSlots(new Set(), (_owner, done) => new Promise<HelperSlot>((_resolve, reject) => {
      finish = done; fail = reject;
    }), () => false, item => { diagnostics.push(item.reason); });
    const legacy = { key: "legacy", storeKey: null, workflow: "jd", executionId: "1" };
    const first = pool.claim(legacy);
    await Promise.resolve();
    const exit = finish;
    if (exitFirst) { fail(new Error("helper_slot_start_timeout")); exit(false); }
    else fail(new Error("helper_slot_start_timeout"));
    await assert.rejects(first.slot!.ready);
    if (!exitFirst) {
      assert.equal(first.slot!.status, "quarantined"); // The thread may still be alive.
      exit(false);
    }
    assert.equal(pool.slots.size, 0);
    if (exitFirst) assert.notEqual(first.slot!.status, "quarantined"); // A released slot is not set back.
    const next = pool.claim({ ...legacy, executionId: "2" });
    assert.equal(next.status, "granted");
    exit(false); // A late callback of the released slot.
    assert.equal(pool.slots.get("legacy"), next.slot);
    assert.equal(next.slot!.status, "starting");
    assert.deepEqual(diagnostics, ["never_started_release"]);
  }
});

test("a crash after business was forwarded stays quarantined", async () => {
  const { pool, finishes } = fixture();
  await pool.claim(identity("tmall-lili", "303")).slot!.ready;
  pool.admitBusiness(identity("tmall-lili", "303"));
  finishes.get("tmall-lili")!(false);
  assert.equal(pool.claim(identity("tmall-lili", "303")).reason, "helper_slot_cleanup_requires_manual_action");
  assert.equal(pool.slots.get("tmall-lili")!.status, "quarantined");
});

test("a worker that cannot be created leaves no slot behind", async () => {
  const pool = new IsolatedHelperSlots(new Set(), (owner, finish) => spawnIsolatedHelper("not-a-worker-path", owner, finish, () => undefined));
  const legacy = { key: "legacy", storeKey: null, workflow: "jd", executionId: "1" };
  await assert.rejects(pool.claim(legacy).slot!.ready, /helper_slot_worker_failed/);
  assert.equal(pool.slots.size, 0);
  assert.equal(pool.claim(legacy).status, "granted");
  await assert.rejects(pool.slots.get("legacy")!.ready);
});

test("the time limit terminates a legacy worker but not a Tmall one", async () => {
  for (const [key, expected] of [["legacy", 1], ["tmall-lili", 0]] as const) {
    let stops = 0;
    const slot = { key, status: "running" as "running" | "quarantined", stage: "ready", ready: Promise.resolve({ port: 1, token: "synthetic", stop: async () => { stops += 1; } }) };
    assert.deepEqual(await runBounded(slot, new Promise<never>(() => undefined), 1), { timedOut: true });
    assert.equal(slot.status, key === "legacy" ? "quarantined" : "running"); // Without waiting for the thread to exit.
    await slot.ready;
    assert.equal(stops, expected);
    assert.deepEqual(await runBounded(slot, Promise.resolve("done"), 1000), { timedOut: false, value: "done" });
    assert.equal(stops, expected);
  }
});

test("time asleep does not count towards the limit", async t => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const slot = { key: "legacy", status: "running" as "running" | "quarantined", stage: "ready", ready: Promise.resolve({ port: 1, token: "synthetic", stop: async () => undefined }) };
  let at = 0;
  // Every 10-second tick finds that an hour has passed: at most 20 seconds of it count.
  const outcome = runBounded(slot, new Promise<never>(() => undefined), 60_000, () => at += 3_600_000);
  for (const expected of ["running", "running", "quarantined"]) {
    t.mock.timers.tick(10_000);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(slot.status, expected);
  }
  assert.deepEqual(await outcome, { timedOut: true });
});

test("unknown termination quarantines that store while other Tmall stores run", async () => {
  const { pool, finishes } = fixture();
  await pool.claim(identity("tmall-lili", "100")).slot!.ready;
  pool.admitBusiness(identity("tmall-lili", "100"));
  finishes.get("tmall-lili")!(false);
  assert.match(pool.claim(identity("tmall-lili", "101")).reason!, /manual_action/);
  assert.equal(pool.claim(identity("tmall-yijiu", "200")).status, "granted");
});

test("legacy workflows retain shared exclusion; disabled/unknown stores cannot allocate", async () => {
  const { pool, starts } = fixture();
  assert.equal(pool.claim(identity("tmall-ledu", "1")).status, "rejected");
  const legacy = { key: "legacy", storeKey: null, workflow: "jd", executionId: "2" };
  const first = pool.claim(legacy);
  await first.slot!.ready;
  assert.equal(pool.claim(identity("tmall-lili", "3")).status, "waiting");
  assert.equal(pool.claim({ ...legacy, workflow: "jackyun", executionId: "4" }).status, "waiting");
  assert.deepEqual(starts, ["legacy"]);
});

test("并行调度: two task-queue-origin slots (legacy jd + a Tmall store) run side by side", async () => {
  const { pool, starts } = fixture();
  const legacyTaskQueue = { key: "legacy", storeKey: null, workflow: "jd-logistics", executionId: "autoimport-1", taskQueue: true };
  const first = pool.claim(legacyTaskQueue);
  assert.equal(first.status, "granted");
  await first.slot!.ready;
  const tmallTaskQueue = { key: "tmall-lili", storeKey: "tmall-lili", workflow: "tmall", executionId: "autoimport-2", taskQueue: true };
  const second = pool.claim(tmallTaskQueue);
  assert.equal(second.status, "granted");
  await second.slot!.ready;
  assert.deepEqual(new Set(starts), new Set(["legacy", "tmall-lili"]));
});

test("并行调度: a task-queue-origin legacy slot still blocks an n8n-origin Tmall claim (no taskQueue flag)", async () => {
  const { pool } = fixture();
  const legacyTaskQueue = { key: "legacy", storeKey: null, workflow: "jd-logistics", executionId: "autoimport-1", taskQueue: true };
  const first = pool.claim(legacyTaskQueue);
  await first.slot!.ready;
  // The Tmall claim here is n8n-origin (no taskQueue: true) -- the historical
  // exclusion must still apply even though the legacy slot is task-queue-origin.
  assert.equal(pool.claim(identity("tmall-lili", "100")).status, "waiting");
});

test("并行调度: an n8n-origin legacy slot still blocks a task-queue-origin Tmall claim", async () => {
  const { pool } = fixture();
  const legacyN8n = { key: "legacy", storeKey: null, workflow: "jackyun", executionId: "500" };
  const first = pool.claim(legacyN8n);
  await first.slot!.ready;
  const tmallTaskQueue = { key: "tmall-lili", storeKey: "tmall-lili", workflow: "tmall", executionId: "autoimport-2", taskQueue: true };
  assert.equal(pool.claim(tmallTaskQueue).status, "waiting");
});

test("并行调度: a task-queue-origin Tmall slot still blocks an n8n-origin legacy claim", async () => {
  const { pool } = fixture();
  const tmallTaskQueue = { key: "tmall-lili", storeKey: "tmall-lili", workflow: "tmall", executionId: "autoimport-2", taskQueue: true };
  const first = pool.claim(tmallTaskQueue);
  await first.slot!.ready;
  const legacyN8n = { key: "legacy", storeKey: null, workflow: "jd", executionId: "2" };
  assert.equal(pool.claim(legacyN8n).status, "waiting");
});

test("并行调度: summary() surfaces taskQueue (true for a task-queue-origin slot, false for an n8n-origin one)", async () => {
  const { pool } = fixture();
  const legacyTaskQueue = { key: "legacy", storeKey: null, workflow: "jd-logistics", executionId: "autoimport-1", taskQueue: true };
  await pool.claim(legacyTaskQueue).slot!.ready;
  const legacyN8nSummary = pool.summary();
  assert.deepEqual(legacyN8nSummary.map(slot => ({ storeKey: slot.storeKey, taskQueue: slot.taskQueue })), [{ storeKey: null, taskQueue: true }]);
});

test("router rejects missing/array identities and never infers Tmall from a legacy route", () => {
  const headers = { "x-teruisi-n8n-execution-id": "123", "x-teruisi-tmall-store-key": "tmall-lili", "x-teruisi-workflow-key": "tmall" };
  assert.deepEqual(isolatedRequestIdentity("/coordination/claim", headers), identity("tmall-lili", "123"));
  assert.deepEqual(isolatedRequestIdentity("/product-master-direct-v1", headers), identity("tmall-lili", "123"));
  for (const route of ["/unknown", "/product-master-direct-v1?store=other", "/health"]) assert.equal(isolatedRequestIdentity(route, headers), null);
  assert.equal(isolatedRequestIdentity("/plan", { ...headers, "x-teruisi-tmall-store-key": ["tmall-lili", "tmall-yijiu"] }), null);
  assert.equal(isolatedRequestIdentity("/plan", { ...headers, "x-teruisi-n8n-execution-id": "" }), null);
  assert.equal(isolatedRequestIdentity("/jd/plan", headers)?.key, "legacy");
});

test("real worker exits release only a clean store; a crash quarantines only its own store", async () => {
  const children: HelperSlot[] = [];
  const exits = new Map<string, Promise<boolean>>();
  const pool = new IsolatedHelperSlots(new Set(["tmall-lili", "tmall-yijiu", "tmall-yiyong"]), async (owner, finish) => {
    let exited!: (clean: boolean) => void;
    exits.set(owner.executionId, new Promise(resolve => { exited = resolve; }));
    const child = await spawnIsolatedHelper(fileURLToPath(new URL("fixtures/tmall-isolated-worker.mjs", import.meta.url)), owner, clean => { finish(clean); exited(clean); });
    children.push(child);
    return child;
  });
  async function send(child: HelperSlot, route: string) {
    const response = await fetch(`http://127.0.0.1:${child.port}${route}`, { headers: { "x-teruisi-helper-slot-token": child.token, connection: "close" }, signal: AbortSignal.timeout(5000) });
    assert.equal(response.status, 200);
    await response.text();
  }
  async function exited(id: string) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try { return await Promise.race([exits.get(id)!, new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error("fixture exit timeout")), 5000); })]); }
    finally { clearTimeout(timer); }
  }
  try {
    const lili = pool.claim(identity("tmall-lili", "lili-first"));
    const yijiu = pool.claim(identity("tmall-yijiu", "yijiu-first"));
    const [first, other] = await Promise.all([lili.slot!.ready, yijiu.slot!.ready]);
    await send(first, "/finish");
    assert.equal(await exited("lili-first"), true);
    assert.equal(pool.lookup(identity("tmall-yijiu", "yijiu-first")), yijiu.slot);
    const retry = pool.claim(identity("tmall-lili", "lili-retry"));
    assert.equal(retry.status, "granted");
    await retry.slot!.ready;
    pool.admitBusiness(identity("tmall-yijiu", "yijiu-first"));
    await send(other, "/crash");
    assert.equal(await exited("yijiu-first"), false);
    assert.equal(pool.claim(identity("tmall-yijiu", "yijiu-retry")).status, "rejected");
    assert.equal(pool.lookup(identity("tmall-lili", "lili-retry")), retry.slot);
    const third = pool.claim(identity("tmall-yiyong", "yiyong-first"));
    assert.equal(third.status, "granted");
    await third.slot!.ready;
  } finally { await Promise.all(children.map(child => child.stop())); }
});
