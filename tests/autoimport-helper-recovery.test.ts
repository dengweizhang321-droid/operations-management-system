import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";

import { alertRetryMs, createHelperRecovery, endThisProcess, projectChildProcesses, restartWindowMs, stuckAlertAfterMs,
  type HelperRecoveryDependencies } from "../tools/autoimport/helper-recovery";
import type { NeedsHumanTask } from "../tools/autoimport/needs-human-alert";
import { hasOpenTmallLoginRequest } from "../tools/autoimport/tmall-login-assist";

const quarantined = { storeKey: null, status: "quarantined" };

async function fixture(t: TestContext, overrides: Partial<HelperRecoveryDependencies> = {}, runningCopy = true) {
  const root = await mkdtemp(path.join(os.tmpdir(), "helper-recovery-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(path.join(root, ".runtime", ...(runningCopy ? ["mac-pg-runtime"] : [])), { recursive: true });
  const stateFile = path.join(root, ".runtime", "autoimport-helper-recovery.json");
  const state = { at: Date.parse("2026-12-26T02:00:00Z"), slots: [quarantined] as Array<{ storeKey: string | null; status: string }>,
    drain: false, pending: 0, window: false, sent: true };
  const events: string[] = [], alerts: NeedsHumanTask[] = [], inFlight = new Set<string>();
  const recovery = createHelperRecovery({
    root, platform: "darwin", signInStoreKeys: [], now: () => state.at, slots: () => state.slots,
    draining: () => state.drain, pendingClaims: () => state.pending, signInWindowOpen: async () => state.window,
    listProcesses: async () => { events.push(`list:${await readFile(stateFile, "utf8").then(() => "recorded", () => "unrecorded")}`); return []; },
    kill: () => { throw new Error("nothing to kill"); }, isAlive: () => false, sleep: async () => undefined,
    exit: () => { events.push("exit"); }, alert: async task => { alerts.push(task); return state.sent; },
    ...overrides,
  });
  const tick = async (times = 1) => {
    for (let index = 0; index < times; index += 1) await recovery.tick(inFlight);
    await new Promise(resolve => setImmediate(resolve)); // Let a started alert settle.
  };
  return { root, stateFile, state, events, alerts, inFlight, recovery, tick };
}

test("two ticks in a row, then the restart is recorded before children are ended and the process exits", async t => {
  const f = await fixture(t);
  await f.tick();
  assert.deepEqual([f.events, f.recovery.holdsClaims()], [[], false]);
  f.state.slots = [];
  await f.tick();
  f.state.slots = [quarantined];
  await f.tick(); // The streak starts again after a release.
  assert.deepEqual(f.events, []);
  await f.tick();
  assert.deepEqual(f.events, ["list:recorded", "exit"]);
  assert.equal(f.recovery.holdsClaims(), true);
  await f.tick(3);
  assert.equal(f.events.length, 2);
  assert.equal(JSON.parse(await readFile(f.stateFile, "utf8")).restarts.length, 1);
});

test("claiming resumes when the stuck slot is released after all", async t => {
  const f = await fixture(t);
  f.inFlight.add("attempt");
  await f.tick(2);
  assert.equal(f.recovery.holdsClaims(), true);
  f.state.slots = [];
  await f.tick();
  assert.deepEqual([f.events, f.recovery.holdsClaims()], [[], false]);
  // A later incident starts from zero, with its own thirty minutes.
  f.state.at += stuckAlertAfterMs;
  f.state.slots = [quarantined];
  await f.tick(2);
  assert.deepEqual([f.alerts.length, f.recovery.holdsClaims()], [0, true]);
});

test("a quarantined Tmall slot alone never restarts", async t => {
  const f = await fixture(t);
  f.state.slots = [{ storeKey: "tmall-lili", status: "quarantined" }];
  await f.tick(3);
  assert.deepEqual([f.events, f.recovery.holdsClaims()], [[], false]);
});

test("each unfinished thing delays the restart while claiming is held back", async t => {
  const f = await fixture(t);
  const blockers: Array<[() => void, () => void]> = [
    [() => { f.state.drain = true; }, () => { f.state.drain = false; }],
    [() => { f.state.slots = [quarantined, { storeKey: "tmall-lili", status: "running" }]; }, () => { f.state.slots = [quarantined]; }],
    [() => { f.inFlight.add("attempt"); }, () => { f.inFlight.clear(); }],
    [() => { f.state.pending = 1; }, () => { f.state.pending = 0; }],
    [() => { f.state.window = true; }, () => { f.state.window = false; }],
  ];
  blockers[0]![0]();
  await f.tick(2);
  for (let index = 0; index < blockers.length; index += 1) {
    await f.tick();
    assert.deepEqual([f.events, f.recovery.holdsClaims()], [[], true], `blocker ${index}`);
    blockers[index + 1]?.[0]();
    blockers[index]![1]();
  }
  await f.tick();
  assert.equal(f.events.at(-1), "exit");
});

test("open and requested sign-in windows of looked-after stores count, finished ones do not", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "helper-recovery-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const directory = path.join(root, ".runtime", "tmall-login-assist");
  await mkdir(directory, { recursive: true });
  for (const [phase, expected] of [["requested", true], ["open", true], ["done", false]] as const) {
    await writeFile(path.join(directory, "tmall-lili.json"), JSON.stringify({ version: 1, storeKey: "tmall-lili", phase }));
    assert.equal(await hasOpenTmallLoginRequest(root, ["tmall-lili", "tmall-yijiu"]), expected);
    assert.equal(await hasOpenTmallLoginRequest(root, ["tmall-yijiu"]), false);
  }
});

test("at most three restarts in six hours; then one alert and no more holding", async t => {
  const f = await fixture(t);
  const at = (hoursAgo: number) => new Date(f.state.at - hoursAgo * 3_600_000).toISOString();
  await writeFile(f.stateFile, JSON.stringify({ version: 1, restarts: [at(5), at(2), at(1)] }));
  await f.tick(4);
  assert.deepEqual([f.events, f.alerts.length, f.recovery.holdsClaims()], [["list:recorded"], 1, false]); // Only leftover children are ended.
  f.state.at += 2 * 3_600_000; // The oldest restart has left the window.
  await f.tick();
  assert.equal(f.events.at(-1), "exit");
  assert.equal(f.alerts.length, 1);
  const { restarts } = JSON.parse(await readFile(f.stateFile, "utf8"));
  assert.equal(restarts.length, 3);
  assert.ok(restarts.every((item: string) => f.state.at - Date.parse(item) < restartWindowMs));
});

test("after thirty minutes without a chance to restart: one alert, claiming resumes, restart still happens later", async t => {
  const f = await fixture(t);
  f.state.window = true;
  await f.tick(2);
  f.state.at += stuckAlertAfterMs - 1;
  await f.tick();
  assert.deepEqual([f.alerts.length, f.recovery.holdsClaims()], [0, true]);
  f.state.at += 1;
  await f.tick(3);
  assert.deepEqual([f.alerts.length, f.recovery.holdsClaims()], [1, false]);
  assert.equal(f.alerts[0]!.ruleKey, "autoimport-helper");
  assert.equal(f.alerts[0]!.planDate, "2026-12-26");
  f.state.window = false;
  await f.tick();
  assert.equal(f.events.at(-1), "exit");
});

test("a failed alert is retried every ten minutes with the same identity, six times at most, and stops once sent", async t => {
  for (const succeedOn of [3, Infinity]) {
    const f = await fixture(t);
    f.state.window = true; f.state.sent = false;
    await f.tick(2);
    f.state.at += stuckAlertAfterMs;
    await f.tick(2);
    assert.equal(f.alerts.length, 1);
    for (let round = 2; round <= 12; round += 1) {
      f.state.at += alertRetryMs;
      f.state.sent = round >= succeedOn;
      await f.tick(2);
    }
    assert.equal(f.alerts.length, succeedOn === 3 ? 3 : 7);
    assert.equal(new Set(f.alerts.map(item => `${item.planDate}|${item.logicalRunId}|${item.attemptId}`)).size, 1);
  }
});

test("a state file that cannot be written or read means no restart", async t => {
  const unwritable = await fixture(t, { writeState: async () => { throw new Error("read-only"); } });
  await unwritable.tick(4);
  assert.deepEqual([unwritable.events, unwritable.alerts.length, unwritable.recovery.holdsClaims()], [[], 1, false]);
  const corrupt = await fixture(t);
  await writeFile(corrupt.stateFile, "{");
  await corrupt.tick(4);
  assert.deepEqual([corrupt.events, corrupt.alerts.length, corrupt.recovery.holdsClaims()], [["list:recorded"], 1, false]);
});

test("leftover children get SIGTERM, then SIGKILL if they stay", async t => {
  const signals: string[] = [];
  const root: { value: string } = { value: "" };
  const f = await fixture(t, {
    listProcesses: async () => [
      { pid: 900001, ppid: process.pid, args: `node --import tsx tools/jdsz-product-detail-export.ts` },
      { pid: 900002, ppid: process.pid, args: `node ${root.value}/tools/jackyun-ware-export.ts` },
    ],
    kill: (pid, signal) => { signals.push(`${pid}:${signal}`); },
    isAlive: pid => pid === 900002,
  });
  root.value = f.root;
  await f.tick(2);
  assert.deepEqual(signals, ["900001:SIGTERM", "900002:SIGTERM", "900002:SIGKILL"]);
  assert.deepEqual(f.events, ["exit"]);
});

test("only the project's own Node scripts below this process are selected", () => {
  const root = "/live/系统 源码", node = "/Users/x/Application Support/TeruisiMac/tools/node/bin/node";
  const processes = [
    { pid: 10, ppid: 1, args: `${node} --import tsx tools/tmall-sycm-cookie-pipeline.ts serve` },
    { pid: 11, ppid: 10, args: `${node} --import tsx tools/jdsz-product-detail-export.ts --store-key a` },
    { pid: 12, ppid: 10, args: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless" },
    { pid: 13, ppid: 12, args: `node ${root}/tools/jackyun-ware-export.ts` },
    { pid: 14, ppid: 10, args: `${node} ${root}/tools/needs-human-alert-mac.mjs --execute` },
    { pid: 15, ppid: 10, args: "/usr/bin/caffeinate -i -w 10" },
    { pid: 16, ppid: 10, args: `${node} /Users/x/Application Support/TeruisiMac/tools/bin/dws chat` },
    { pid: 17, ppid: 10, args: `${node} /elsewhere/tools/other.ts` },
    { pid: 18, ppid: 1, args: `${node} --import tsx tools/jdsz-product-detail-export.ts` },
  ];
  assert.deepEqual(projectChildProcesses(processes, 10, root, node), [11, 13]);
});

test("does nothing outside the running copy or off macOS", async t => {
  for (const f of [await fixture(t, {}, false), await fixture(t, { platform: "win32" })]) {
    f.state.at += stuckAlertAfterMs;
    await f.tick(5);
    assert.deepEqual([f.events, f.alerts, f.recovery.holdsClaims()], [[], [], false]);
  }
});

test("the process ends even while a worker thread is stuck in a system call", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "helper-recovery-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const pipe = path.join(root, "pipe");
  execFileSync("mkfifo", [pipe]); // Opening it for reading blocks until somebody writes.
  const child = spawn(process.execPath, ["-e", `
    const { Worker } = require("node:worker_threads");
    new Worker('const { workerData, parentPort } = require("node:worker_threads"); parentPort.postMessage(1); require("node:fs").readFileSync(workerData);', { eval: true, workerData: ${JSON.stringify(pipe)} })
      .once("message", () => setTimeout(() => (${endThisProcess.toString()})(), 300));
  `], { stdio: "ignore" });
  const guard = setTimeout(() => child.kill("SIGTERM"), 15_000);
  const signal = await new Promise(resolve => child.once("exit", (_code, name) => resolve(name)));
  clearTimeout(guard);
  assert.equal(signal, "SIGKILL");
});

test("at the limit, leftover children are ended once, and only while nothing runs", async t => {
  const f = await fixture(t);
  const recent = new Date(f.state.at - 60_000).toISOString();
  await writeFile(f.stateFile, JSON.stringify({ version: 1, restarts: [recent, recent, recent] }));
  f.inFlight.add("attempt");
  await f.tick(3);
  assert.deepEqual(f.events, []);
  f.inFlight.clear();
  await f.tick(3);
  assert.deepEqual(f.events, ["list:recorded"]);
});
