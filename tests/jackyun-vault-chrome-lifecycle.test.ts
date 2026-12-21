import assert from "node:assert/strict";
import test from "node:test";

import type { MacVaultChromeStatusResult } from "../lib/jackyun/mac-vault";
import { prepareVaultChrome, stopVaultChrome, type VaultChromeDeps } from "../lib/jackyun/vault-chrome-lifecycle";

const port = 9401;
const running = (extra: Partial<MacVaultChromeStatusResult> = {}): MacVaultChromeStatusResult =>
  ({ ok: true, running: true, accountKey: "jackyun", port, pid: 4242, ...extra });
const stopped = (): MacVaultChromeStatusResult => ({ ok: true, running: false, accountKey: "jackyun", port });

function fakes(statuses: MacVaultChromeStatusResult[], options: { stop?: boolean | Error; userAgent?: string; terminate?: boolean } = {}) {
  const calls: string[] = [];
  const queue = [...statuses];
  const deps: VaultChromeDeps = {
    status: async () => { calls.push("status"); return queue.length > 1 ? queue.shift()! : queue[0]; },
    stop: async () => {
      calls.push("stop");
      if (options.stop instanceof Error) throw options.stop;
      return options.stop ?? true;
    },
    userAgent: async () => { calls.push("userAgent"); return options.userAgent ?? "Mozilla/5.0 HeadlessChrome/159.0.0.0"; },
    terminate: async (pid, target) => { calls.push(`terminate:${pid}:${target}`); return options.terminate ?? true; },
    log: line => { calls.push(`log:${line}`); },
  };
  return { deps, calls };
}

test("no running vault Chrome: launch a fresh one, nothing stopped", async () => {
  const { deps, calls } = fakes([stopped()]);
  assert.deepEqual(await prepareVaultChrome("jackyun", port, true, deps), { launchedByUs: true });
  assert.deepEqual(calls, ["status"]);
});

test("leftover headless vault Chrome is stopped and replaced, never reused", async () => {
  const { deps, calls } = fakes([running(), stopped()]);
  assert.deepEqual(await prepareVaultChrome("jackyun", port, true, deps), { launchedByUs: true });
  assert.deepEqual(calls.filter(call => !call.startsWith("log:")), ["status", "userAgent", "stop", "status"]);
  assert.ok(calls.some(call => call.startsWith("log:[jackyun] reclaimed leftover headless Chrome pid=4242 port=9401")));
});

test("leftover that workflow-vault cannot stop is killed by its pid", async () => {
  const { deps, calls } = fakes([running(), running(), stopped()], { stop: false });
  assert.deepEqual(await prepareVaultChrome("jackyun", port, true, deps), { launchedByUs: true });
  assert.ok(calls.includes(`terminate:4242:${port}`));
});

test("leftover that survives every stop fails as waiting_login and is not reused", async () => {
  const { deps } = fakes([running()], { stop: new Error("vault failed"), terminate: false });
  await assert.rejects(prepareVaultChrome("jackyun", port, true, deps), /waiting_login：吉客云专用浏览器上一轮留下的后台实例无法关闭/);
});

test("a visible window belongs to a person: refused, never stopped", async () => {
  const { deps, calls } = fakes([running()], { userAgent: "Mozilla/5.0 Chrome/159.0.0.0" });
  await assert.rejects(prepareVaultChrome("jackyun", port, true, deps), /可见窗口/);
  assert.equal(calls.includes("stop"), false);
});

test("a port held by another process is refused before anything else", async () => {
  const { deps, calls } = fakes([{ ...stopped(), portOccupiedByOther: true }]);
  await assert.rejects(prepareVaultChrome("jackyun", port, true, deps), /已被其他进程占用/);
  assert.deepEqual(calls, ["status"]);
});

test("visible debug mode keeps reusing a running browser", async () => {
  const { deps, calls } = fakes([running()]);
  assert.deepEqual(await prepareVaultChrome("jackyun", port, false, deps), { launchedByUs: false });
  assert.deepEqual(calls, ["status"]);
});

test("stopVaultChrome: vault stop, then pid fallback, and no pid means failure", async () => {
  assert.equal(await stopVaultChrome("jackyun", fakes([running()]).deps), true);
  const fallback = fakes([running()], { stop: false });
  assert.equal(await stopVaultChrome("jackyun", fallback.deps), true);
  assert.ok(fallback.calls.includes(`terminate:4242:${port}`));
  assert.equal(await stopVaultChrome("jackyun", fakes([stopped()], { stop: false }).deps), true);
  assert.equal(await stopVaultChrome("jackyun", fakes([running({ pid: undefined })], { stop: false }).deps), false);
  assert.equal(await stopVaultChrome("jackyun", fakes([running({ portOccupiedByOther: true })], { stop: false }).deps), false);
});
