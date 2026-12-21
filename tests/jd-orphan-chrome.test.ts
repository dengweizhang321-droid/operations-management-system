import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { isOrphanJdChromeCandidate, loadJdBrowserProfiles, reclaimOrphanJdHeadlessChromes, terminateChromeProcess,
  type ChromeProcessInfo, type JdBrowserProfile } from "../lib/jd/orphan-chrome";

const dir = "/Users/x/Library/Application Support/WorkflowVault/chrome-profiles/jd-yiyong-director";
const profile: JdBrowserProfile = { key: "yiyong", userDataDir: dir, debugPort: 9403 };
const chrome = (extra = "", port = "9403", userDir = dir): ChromeProcessInfo => ({ pid: 100,
  args: `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless=new --remote-debugging-port=${port} --user-data-dir=${userDir} ${extra}`.trim() });

test("candidate matching is exact on headless flag, port and profile directory", () => {
  assert.equal(isOrphanJdChromeCandidate(chrome(), profile), true);
  assert.equal(isOrphanJdChromeCandidate({ pid: 1, args: chrome().args.replace("--headless=new", "--headless") }, profile), true);
  assert.equal(isOrphanJdChromeCandidate(chrome("--type=renderer"), profile), false);
  assert.equal(isOrphanJdChromeCandidate({ pid: 1, args: chrome().args.replace("--headless=new ", "") }, profile), false);
  assert.equal(isOrphanJdChromeCandidate(chrome("", "94031"), profile), false);
  assert.equal(isOrphanJdChromeCandidate(chrome("", "9403", `${dir}2`), profile), false);
  assert.equal(isOrphanJdChromeCandidate({ pid: 1, args: chrome().args + " --remote-debugging-port=9403" }, profile), true);
});

function fakeTerminate(options: { diesOn?: "SIGTERM" | "SIGKILL" | "never"; killError?: string; portOpenUntil?: number }) {
  let time = 0, alive = true; const signals: string[] = [];
  return { signals, deps: {
    kill: (_pid: number, signal: NodeJS.Signals) => {
      signals.push(signal);
      if (options.killError) throw Object.assign(new Error("kill"), { code: options.killError });
      if (options.diesOn === signal) alive = false;
    },
    isAlive: () => alive,
    portClosed: async () => time >= (options.portOpenUntil ?? 0),
    sleep: async (ms: number) => { time += ms; },
    now: () => time,
  } };
}

test("terminate stops with TERM when the process exits", async () => {
  const f = fakeTerminate({ diesOn: "SIGTERM" });
  assert.equal(await terminateChromeProcess(1, 9403, f.deps), true);
  assert.deepEqual(f.signals, ["SIGTERM"]);
});
test("terminate escalates to KILL when TERM is ignored", async () => {
  const f = fakeTerminate({ diesOn: "SIGKILL" });
  assert.equal(await terminateChromeProcess(1, 9403, f.deps), true);
  assert.deepEqual(f.signals, ["SIGTERM", "SIGKILL"]);
});
test("terminate treats ESRCH as already gone", async () => {
  const f = fakeTerminate({ killError: "ESRCH", diesOn: "never" });
  const deps = { ...f.deps, isAlive: () => false };
  assert.equal(await terminateChromeProcess(1, 9403, deps), true);
});
test("terminate reports false when the process never dies, and never throws", async () => {
  const f = fakeTerminate({ diesOn: "never" });
  assert.equal(await terminateChromeProcess(1, 9403, f.deps), false);
  assert.deepEqual(f.signals, ["SIGTERM", "SIGKILL"]);
  const broken = fakeTerminate({ killError: "EPERM", diesOn: "never" });
  assert.equal(await terminateChromeProcess(1, 9403, broken.deps), false);
});
test("terminate keeps polling while the port is still open after the process is gone", async () => {
  const f = fakeTerminate({ diesOn: "SIGTERM", portOpenUntil: 3000 });
  assert.equal(await terminateChromeProcess(1, 9403, f.deps), true);
  assert.deepEqual(f.signals, ["SIGTERM"]);
  const stuck = fakeTerminate({ diesOn: "SIGTERM", portOpenUntil: 60_000 });
  assert.equal(await terminateChromeProcess(1, 9403, stuck.deps), false);
});

test("profiles load from both configs and ignore missing, broken or invalid entries", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-orphan-profiles-"));
  try {
    assert.deepEqual(await loadJdBrowserProfiles(root), []);
    await mkdir(path.join(root, "config"));
    await writeFile(path.join(root, "config", "jd-store-accounts.json"), JSON.stringify({ stores: [
      { storeKey: "a", browser: { userDataDir: "/abs/a", debugPort: 9403 } },
      { storeKey: "rel", browser: { userDataDir: "rel/a", debugPort: 9404 } },
      { storeKey: "low", browser: { userDataDir: "/abs/low", debugPort: 80 } },
      { storeKey: "float", browser: { userDataDir: "/abs/f", debugPort: 9405.5 } },
      { storeKey: "nobrowser" }, null,
    ] }));
    assert.deepEqual(await loadJdBrowserProfiles(root), [{ key: "a", userDataDir: "/abs/a", debugPort: 9403 }]);
    await writeFile(path.join(root, "config", "jd-self-operated-accounts.json"), JSON.stringify({ accounts: [
      { accountKey: "self", browser: { userDataDir: "/abs/self", debugPort: 9410 } }] }));
    assert.deepEqual((await loadJdBrowserProfiles(root)).map(item => item.key), ["a", "self"]);
    await writeFile(path.join(root, "config", "jd-self-operated-accounts.json"), "{not json");
    await writeFile(path.join(root, "config", "jd-store-accounts.json"), JSON.stringify({ stores: "wrong" }));
    assert.deepEqual(await loadJdBrowserProfiles(root), []);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("reclaim terminates only matching headless candidates and logs each", async () => {
  const terminated: Array<[number, number]> = [], logs: string[] = [];
  const result = await reclaimOrphanJdHeadlessChromes("/root", {
    loadProfiles: async () => [profile],
    listProcesses: async () => [{ ...chrome(), pid: 11 }, { ...chrome("--type=gpu-process"), pid: 12 },
      { ...chrome("", "9999"), pid: 13 }, { pid: 14, args: "/usr/bin/vim" }],
    terminate: async (pid, port) => { terminated.push([pid, port]); return true; },
    log: line => logs.push(line),
  });
  assert.deepEqual(terminated, [[11, 9403]]);
  assert.deepEqual(result, [{ pid: 11, port: 9403, key: "yiyong", terminated: true }]);
  assert.deepEqual(logs, ["[jd-chromium] reclaimed orphan headless Chrome pid=11 port=9403 store=yiyong terminated=true"]);
});
test("reclaim skips listing without profiles and never throws", async () => {
  let listed = false;
  assert.deepEqual(await reclaimOrphanJdHeadlessChromes("/root", { loadProfiles: async () => [], listProcesses: async () => { listed = true; return []; } }), []);
  assert.equal(listed, false);
  const logs: string[] = [];
  assert.deepEqual(await reclaimOrphanJdHeadlessChromes("/root", { loadProfiles: async () => [profile],
    listProcesses: async () => { throw new Error("ps failed"); }, log: line => logs.push(line) }), []);
  assert.equal(logs.length, 1);
  assert.deepEqual(await reclaimOrphanJdHeadlessChromes("/root", { loadProfiles: async () => { throw new Error("x"); }, log: () => { throw new Error("log"); } }), []);
});
