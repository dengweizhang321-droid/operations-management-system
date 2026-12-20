import assert from "node:assert/strict";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";

// Loaded first: the runner and the pipeline import each other, and the helper enters through the pipeline.
import { closeTmallWorkflowBrowser, releaseTmallStoreBrowser } from "../tools/tmall-sycm-cookie-pipeline";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { classifyTmallDailyFailure, runTmallDailyAutoimportTask, type TmallDailyAutoimportTask } from "../tools/autoimport/tmall-daily-runner";
import { clearTmallLoginWindow, hasChromeWindow, TmallLoginWindowOpenError, tmallLoginWindowOpenCode } from "../tools/tmall-login-window";
import { launchStoreChrome } from "../tools/tmall-product-master-export";

const macOnly = { skip: process.platform !== "darwin" };
const visible = "Mozilla/5.0 Chrome/151.0.0.0", headless = "Mozilla/5.0 HeadlessChrome/151.0.0.0";
const page = { type: "page", url: "https://loginmyseller.taobao.com/" };
const task: TmallDailyAutoimportTask = {
  logicalRunId: "11111111-1111-4111-8111-111111111111", attemptId: "22222222-2222-4222-8222-222222222222", ruleKey: "tmall-test-daily",
  chain: "tmall_daily", accountKey: "tmall-test", planDate: "2026-12-20", sources: ["product_daily", "promotion_daily", "product_master"], completedSources: [],
};

/** A stand-in for the store's Chrome (its debug endpoint) and for the vault tool's `chrome status`. No real browser or store. */
async function withChrome(world: { agent: string; targets: Array<{ type: string; url?: string }> }, run: (store: TmallStore) => Promise<void>) {
  const root = await mkdtemp(path.join(os.tmpdir(), "tmall-window-"));
  const server = createServer((request, response) => {
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify(request.url === "/json/list" ? world.targets : { "User-Agent": world.agent }));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as AddressInfo).port, vault = path.join(root, "vault"), previous = process.env.TERUISI_WORKFLOW_VAULT_BIN;
  await writeFile(vault, `#!/bin/sh\necho '{"ok":true,"running":true,"port":${port}}'\n`);
  await chmod(vault, 0o755);
  process.env.TERUISI_WORKFLOW_VAULT_BIN = vault;
  try {
    await run({ storeKey: "tmall-test", shopName: "天猫-测试店", loginMode: "macos_workflow_vault", initialStartDate: "2026-07-28", browser: {
      executablePath: "/usr/bin/false", userDataDir: root, profileName: "Default", profileDir: path.join(root, "Default"), debugPort: port, downloadDir: root,
    } } as unknown as TmallStore);
  } finally {
    if (previous === undefined) delete process.env.TERUISI_WORKFLOW_VAULT_BIN; else process.env.TERUISI_WORKFLOW_VAULT_BIN = previous;
    server.closeAllConnections(); server.close();
    await rm(root, { recursive: true, force: true });
  }
}
const caught = (work: Promise<unknown>) => work.then(() => null, (error: unknown) => error);

test("an open sign-in window makes the task wait for the person instead of failing", macOnly, async () =>
  withChrome({ agent: visible, targets: [page] }, async store => {
    // What happened on 2026-12-20 11:24: the launch refused the visible Chrome and the task failed with a 500.
    const launch = await caught(launchStoreChrome(store));
    assert.equal(classifyTmallDailyFailure(launch, "SESSION").errorClass, "TMALL_DAILY_SESSION_BROWSER_BUSY");
    const events: unknown[] = [];
    let signIns = 0;
    const result = await runTmallDailyAutoimportTask({ ...task }, { root: os.tmpdir(), store, heartbeat: async () => undefined,
      report: async event => { events.push(event); }, ensureSession: async () => { signIns++; throw new Error("unexpected"); } });
    assert.deepEqual([result.outcome, result.errorClass, signIns], ["needs_human", tmallLoginWindowOpenCode, 0]);
    assert.deepEqual(events, [{ kind: "final", logicalRunId: task.logicalRunId, attemptId: task.attemptId, outcome: "needs_human", errorClass: tmallLoginWindowOpenCode }]);
  }));

test("a window in use is left alone and does not hold the slot", macOnly, async () =>
  withChrome({ agent: visible, targets: [page] }, async store => {
    const closed: number[] = [], forced: string[] = [];
    const close = () => closeTmallWorkflowBrowser(store, async port => { closed.push(port); return true; }, async item => { forced.push(item.storeKey); return true; });
    assert.ok(await caught(close()) instanceof TmallLoginWindowOpenError);
    await releaseTmallStoreBrowser(store, close);
    assert.deepEqual([closed, forced], [[], []]);
  }));

test("an unconfirmed cleanup still reports failure, so the slot stays quarantined", async () => {
  for (const message of ["天猫专用浏览器端口归属无法确认。", "专用 Chrome 未在 10000ms 内退出，拒绝同时打开同一 profile。"]) {
    await assert.rejects(releaseTmallStoreBrowser({ storeKey: "tmall-test" } as TmallStore, async () => { throw new Error(message); }), { message });
  }
});

test("a Chrome without any page is closed normally, never by force; a headless one stays the caller's", macOnly, async () => {
  const store = { storeKey: "tmall-test", loginMode: "macos_workflow_vault", browser: { debugPort: 9412 } } as unknown as TmallStore;
  const world = { running: true, port: 9412, agent: visible, reads: [] as Array<Array<{ type: string }>>, closed: 0 };
  const clear = (closeBrowser = async () => { world.closed++; return true; }) => clearTmallLoginWindow(store, { wait: async () => undefined, closeBrowser,
    status: async () => ({ ok: true, accountKey: store.storeKey, running: world.running, port: world.port }),
    userAgent: async () => world.agent, listTargets: async () => world.reads.shift() ?? [] });
  world.reads = [[], [], [{ type: "page" }]]; // Only starting.
  await assert.rejects(clear(), TmallLoginWindowOpenError);
  assert.equal(world.closed, 0);
  assert.equal(await clear(), "closed");
  assert.equal(world.closed, 1);
  await assert.rejects(clear(async () => { throw new Error("still running"); }), /still running/);
  world.agent = headless; assert.equal(await clear(), "headless");
  world.port = 9413; await assert.rejects(clear(), /端口归属无法确认/);
  world.port = 9412; world.running = false; assert.equal(await clear(), "closed");
  assert.equal(world.closed, 1);
});

test("a Chrome the person quits during the check is simply closed", macOnly, async () => {
  let running = true;
  assert.equal(await clearTmallLoginWindow({ storeKey: "tmall-test", loginMode: "macos_workflow_vault", browser: { debugPort: 9412 } } as unknown as TmallStore, {
    wait: async () => undefined, status: async () => ({ ok: true, accountKey: "tmall-test", running, port: 9412 }),
    userAgent: async () => { running = false; throw new Error("ECONNREFUSED"); } }), "closed");
});

test("only targets known to have no window are ignored", () => {
  assert.equal(hasChromeWindow([]), false);
  assert.equal(hasChromeWindow([{ type: "service_worker" }, { type: "background_page" }]), false);
  assert.equal(hasChromeWindow([{ type: "page" }]), true);
  assert.equal(hasChromeWindow([{ type: "other" }]), true);
});
