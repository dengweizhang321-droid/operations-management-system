import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { notifyNeedsHuman, sendNeedsHumanAlert, withNeedsHumanAlert, type AlertSpawn, type NeedsHumanTask } from "../tools/autoimport/needs-human-alert";
import { TmallPipelineError } from "../tools/tmall-sycm-cookie-pipeline";
import { runTmallDailyAutoimportTask, type TmallDailyAutoimportTask, type ReportSourceEvent,
  type ReportFinalEvent, type ReportAbandonEvent } from "../tools/autoimport/tmall-daily-runner";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";

const task: NeedsHumanTask = { ruleKey: "tmall-yijiu-daily", planDate: "2026-12-05",
  logicalRunId: "11111111-1111-4111-8111-111111111111", attemptId: "22222222-2222-4222-8222-222222222222" };
const human = { kind: "final", outcome: "needs_human", errorClass: "MANUAL_ACTION_CHALLENGE" };

class FakeChild extends EventEmitter { unrefs = 0; unref() { this.unrefs += 1; } }
function harness() {
  const calls: { command: string; args: readonly string[]; options: unknown }[] = [];
  const children: FakeChild[] = [];
  const logs: string[] = [];
  const spawn: AlertSpawn = (command, args, options) => {
    calls.push({ command, args, options });
    const child = new FakeChild(); children.push(child);
    return child as unknown as ReturnType<AlertSpawn>;
  };
  return { calls, children, logs, deps: { platform: "win32" as NodeJS.Platform, spawn, log: (text: string) => { logs.push(text); } } };
}
function payload(args: readonly string[]) {
  return JSON.parse(Buffer.from(args[args.indexOf("-PayloadBase64") + 1], "base64").toString("utf8"));
}

test("launches the existing PS1/DWS transport with exact payload and hidden non-detached arguments", async () => {
  const h = harness();
  const order: string[] = [];
  await withNeedsHumanAlert(task, async () => { order.push("accepted"); }, {
    ...h.deps, spawn: (...args) => { order.push("spawn"); return h.deps.spawn(...args); },
  })(human);
  assert.deepEqual(order, ["accepted", "spawn"]);
  assert.equal(h.calls[0].command, "pwsh.exe");
  assert.deepEqual(h.calls[0].args.slice(0, 7), ["-NoProfile", "-NonInteractive", "-File",
    path.join(process.cwd(), "tools", "n8n-manual-action-alert.ps1"), "-TaskQueue", "-Execute", "-PayloadBase64"]);
  assert.deepEqual(h.calls[0].options, { windowsHide: true, stdio: "ignore" });
  assert.deepEqual(payload(h.calls[0].args), { ...task, errorClass: human.errorClass });
  assert.equal(h.children[0].unrefs, 1);
  assert.ok((await readFile(h.calls[0].args[3], "utf8")).includes("[switch]$TaskQueue"));
});

test("on macOS the same payload goes to the Mac alert script through the current Node", async () => {
  const h = harness();
  await notifyNeedsHuman(task, human, { ...h.deps, platform: "darwin" });
  assert.equal(h.calls[0].command, process.execPath);
  assert.equal(h.calls[0].args[0], path.join(process.cwd(), "tools", "needs-human-alert-mac.mjs"));
  assert.equal(h.calls[0].args.at(-1), "--execute");
  const encoded = h.calls[0].args[h.calls[0].args.indexOf("--payload-base64") + 1]!;
  assert.deepEqual(JSON.parse(Buffer.from(encoded, "base64").toString("utf8")), { ...task, errorClass: human.errorClass });
});

test("the awaited alert resolves from the process exit and starts the same command", async () => {
  for (const [end, expected] of [[["close", 0, null], true], [["close", 2, null], false], [["close", null, "SIGKILL"], false], [["error", new Error("x")], false]] as const) {
    const h = harness();
    const sent = sendNeedsHumanAlert(task, "AUTOIMPORT_HELPER_SLOT_STUCK", { ...h.deps, platform: "darwin" });
    h.children[0].emit(end[0], ...end.slice(1));
    assert.equal(await sent, expected);
    assert.equal(h.calls[0].args.at(-1), "--execute");
  }
  assert.equal(await sendNeedsHumanAlert(task, "X", { spawn: () => { throw new Error("no spawn"); } }), false);
});

test("alert script path resolves via import.meta.url, independently of process.cwd()", async () => {
  const h = harness();
  const previousCwd = process.cwd();
  process.chdir(path.parse(previousCwd).root);
  try {
    await notifyNeedsHuman(task, human, h.deps);
  } finally {
    process.chdir(previousCwd);
  }
  assert.equal(h.calls[0].args[3], path.join(previousCwd, "tools", "n8n-manual-action-alert.ps1"));
});

test("returns without waiting for spawn or exit; late failure only logs once and never alters accepted final", async () => {
  const h = harness();
  const accepted: unknown[] = [];
  await withNeedsHumanAlert(task, async event => { accepted.push(event); }, h.deps)(human);
  assert.equal(h.calls.length, 1); // Fake child has emitted neither spawn nor exit.
  assert.deepEqual(accepted, [human]);
  h.children[0].emit("error", new Error("private_payload_and_token"));
  h.children[0].emit("close", -2, null);
  assert.equal(h.calls.length, 1);
  assert.equal(h.logs.length, 1);
  assert.ok(!h.logs[0].includes("private_payload_and_token"));
  assert.deepEqual(accepted, [human]);
  const h2 = harness();
  await notifyNeedsHuman(task, human, h2.deps);
  h2.children[0].emit("close", 2, null);
  assert.equal(h2.logs.length, 1);
  const h3 = harness();
  await notifyNeedsHuman(task, human, h3.deps);
  h3.children[0].emit("close", 0, null);
  assert.equal(h3.logs.length, 0);
});

test("synchronous spawn failure and a broken logger do not fail the report and do not retry", async () => {
  let spawns = 0;
  const accepted: unknown[] = [];
  await withNeedsHumanAlert(task, async event => { accepted.push(event); }, {
    spawn: () => { spawns += 1; throw new Error("secret"); }, log: () => { throw new Error("broken logger"); },
  })(human);
  assert.equal(spawns, 1);
  assert.deepEqual(accepted, [human]);
});

test("stale/rejected final and source/abandon/finished/failed never launch an alert, including 23:00 exhaustion", async () => {
  const h = harness();
  const report = withNeedsHumanAlert(task, async () => {}, h.deps);
  for (const event of [{ ...human, kind: "source" }, { ...human, kind: "abandon" }, { ...human, outcome: "finished" },
    { ...human, outcome: "failed", errorClass: "SOURCE_NOT_READY" },
    { ...human, outcome: "failed", errorClass: "TMALL_DAILY_SOURCE_NOT_READY", retryExhausted: true, at: "23:00" }]) await report(event);
  const stale = new Error("attempt_not_current");
  await assert.rejects(withNeedsHumanAlert(task, async () => { throw stale; }, h.deps)(human), error => error === stale);
  assert.equal(h.calls.length, 0);
});

test("forwards only schema fields and preserves identity for PS1 dedup/requeue, never any rawError field", async () => {
  const h = harness();
  await notifyNeedsHuman(task, { ...human, rawError: "PRIVATE_EXCEPTION" } as typeof human, h.deps);
  await notifyNeedsHuman(task, human, h.deps);
  await notifyNeedsHuman({ ...task, attemptId: "33333333-3333-4333-8333-333333333333" }, human, h.deps);
  assert.deepEqual(payload(h.calls[0].args), payload(h.calls[1].args));
  assert.equal(payload(h.calls[2].args).logicalRunId, task.logicalRunId);
  assert.notEqual(payload(h.calls[2].args).attemptId, task.attemptId);
  assert.ok(!JSON.stringify(payload(h.calls[0].args)).includes("PRIVATE_EXCEPTION"));
  // Sending/sent/unknown suppression is exclusively in PS1; repeated launches
  // carry the same key material, and PS1 tests verify a single actual send.
  const unknown = harness();
  await notifyNeedsHuman({ ...task, ruleKey: "unknown-rule" }, { ...human, errorClass: undefined }, unknown.deps);
  assert.equal(payload(unknown.calls[0].args).errorClass, "UNKNOWN_REASON");
});

test("real Tmall runner retains final when spawn fails; SOURCE_NOT_READY does not spawn", async () => {
  const store = { storeKey: "tmall-yijiu", platform: "天猫", shopName: "天猫-志高亿玖专卖店", enabled: true,
    loginMode: "windows_dpapi_credentials", initialStartDate: "2026-07-28" } as TmallStore;
  const runnerTask: TmallDailyAutoimportTask = { ...task, chain: "tmall_daily", accountKey: store.storeKey,
    sources: ["product_daily", "promotion_daily"], completedSources: [] };
  let spawns = 0;
  const events: (ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent)[] = [];
  const report = withNeedsHumanAlert<ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent>(runnerTask,
    async event => { events.push(event); }, { spawn: () => { spawns += 1; throw new Error("fake failure"); }, log: () => {} });
  const deps = { root: process.cwd(), store, report, heartbeat: async () => {}, pendingPromotionDate: async () => null,
    ensureSession: async () => ({ ok: true as const, status: "authenticated" as const, authentication: "existing_session" as const, storeKey: store.storeKey, shopName: store.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never };
  const result = await runTmallDailyAutoimportTask(runnerTask, { ...deps, plan: async () => { throw new Error("shop_identity_mismatch：PRIVATE_EXCEPTION"); } });
  assert.equal(result.outcome, "needs_human");
  assert.equal(spawns, 1);
  assert.equal((events.at(-1) as ReportFinalEvent).outcome, "needs_human");
  const failed = await runTmallDailyAutoimportTask(runnerTask, { ...deps,
    plan: async () => { throw new TmallPipelineError("SOURCE_NOT_READY", "SOURCE_NOT_READY：NO_DATA_ROWS"); } });
  assert.equal(failed.outcome, "failed");
  assert.equal(spawns, 1);
});

test("real pwsh spawn with the production options runs the task-queue preview (no -Execute, nothing sent)", { skip: process.platform !== "win32" }, async () => {
  const { spawn } = await import("node:child_process");
  const script = path.join(process.cwd(), "tools", "n8n-manual-action-alert.ps1");
  const encoded = Buffer.from(JSON.stringify({ ...task, errorClass: "MANUAL_ACTION_CHALLENGE" }), "utf8").toString("base64");
  const child = spawn("pwsh.exe", ["-NoProfile", "-NonInteractive", "-File", script, "-TaskQueue", "-PayloadBase64", encoded],
    { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  child.stdout.on("data", chunk => { stdout += chunk; });
  const code = await new Promise<number | null>(resolve => child.once("close", resolve));
  assert.equal(code, 0);
  assert.match(stdout, /local_preview/);
});
