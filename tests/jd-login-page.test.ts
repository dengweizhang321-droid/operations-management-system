import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { chromium, type Frame, type Page } from "playwright-core";
import { jdCustomerServiceWorkflow } from "../lib/jd/customer-service-workflow";
import type { authenticateMacVaultSession } from "../lib/jackyun/mac-vault";
import { captureJdLoginFailure, waitForJdLoginPageReady } from "../tools/jd-login-page";
import { createJdLogisticsSessionGuard } from "../tools/jd-logistics-session";
import { autoLoginJdWithWindowsDpapiCredential, ensureJdStoreAuthenticatedSession, jdLoginGateReason, inspectJdLoginPageState } from "../tools/jd-saved-login";

const chrome = process.env.CHROME_PATH ?? [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(existsSync) ?? "";
const browserTest = { skip: !existsSync(chrome), timeout: 30_000 };
const loginUrl = "https://passport.shop.jd.com/login/index.action/jdm";
const initUrl = "https://passport.jd.com/login/component/v1/init";
const store = { storeKey: "fixture-equipment", shopName: "合成店铺", enabled: true, loginMode: "macos_workflow_vault" as const };
type VaultLogin = typeof authenticateMacVaultSession;

/** Synthetic login page: enabled button at once, init answered after `initDelay`. */
async function loginPage(t: TestContext, initDelay: number, reloadOnce = false) {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  const state = { initAnsweredAt: 0, loads: 0 };
  await context.route("**/*", async route => {
    const url = route.request().url();
    if (url === loginUrl) {
      state.loads++;
      const reload = reloadOnce && state.loads === 1 ? `setTimeout(() => location.reload(), 250);` : "";
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: `<input id="loginname" value="synthetic-user">
        <input type="password" value="synthetic-password"><button>登录</button>
        <script>window.captchaLoadJS = () => {}; fetch("${initUrl}", { method: "POST" }); ${reload}</script>` });
    }
    if (url === initUrl) {
      await new Promise(resolve => setTimeout(resolve, initDelay));
      state.initAnsweredAt = Date.now();
      return route.fulfill({ headers: { "access-control-allow-origin": "*" }, contentType: "application/json", body: "{}" }).catch(() => undefined);
    }
    return route.abort();
  });
  const page = await context.newPage();
  await page.goto(loginUrl);
  return { page, state };
}

test("JD login page is not ready while its init request is pending, even though the button is enabled", browserTest, async t => {
  const { page, state } = await loginPage(t, 1_500);
  assert.equal(await page.locator("button").isEnabled(), true);
  assert.equal(await waitForJdLoginPageReady(page, 10_000), "ready");
  assert.ok(state.initAnsweredAt > 0 && Date.now() >= state.initAnsweredAt);
});

test("JD login page readiness restarts after the page reloads itself", browserTest, async t => {
  const { page, state } = await loginPage(t, 100, true);
  assert.equal(await waitForJdLoginPageReady(page, 10_000), "ready");
  assert.equal(state.loads, 2);
});

test("JD login page readiness is bounded and does not wait on other pages", browserTest, async t => {
  const { page } = await loginPage(t, 60_000);
  assert.equal(await waitForJdLoginPageReady(page, 900), "timeout");
  const other = { frames: () => [{ url: () => "https://passport.jd.com/new/login.aspx" }] as Frame[],
    waitForTimeout: async () => { throw new Error("must not wait"); } };
  assert.equal(await waitForJdLoginPageReady(other), "not_applicable");
});

test("JD login failure screenshot hides every field, stays private, keeps the newest 20 and ignores other pages", browserTest, async t => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "jd-login-failures-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  for (let index = 0; index < 22; index++) await writeFile(path.join(directory, `2000-01-01T00-00-${String(index).padStart(2, "0")}_old.png`), "");
  const { page } = await loginPage(t, 0);
  const first = await captureJdLoginFailure(page, store.storeKey, "timeout", directory);
  assert.ok(first);
  assert.match(path.basename(first), /_fixture-equipment_timeout\.png$/);
  if (process.platform !== "win32") assert.equal((await stat(first)).mode & 0o777, 0o600);
  assert.equal((await readdir(directory)).length, 20);
  // Different typed values must give the same picture: nothing typed is visible.
  await page.locator("#loginname").fill("another-account-name");
  await page.locator('input[type="password"]').fill("x");
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  const second = await captureJdLoginFailure(page, store.storeKey, "timeout", directory);
  assert.ok(second);
  assert.deepEqual(await readFile(second), await readFile(first));
  assert.equal(await captureJdLoginFailure(page, "../escape", "timeout", directory), null);
  await page.goto("about:blank");
  assert.equal(await captureJdLoginFailure(page, store.storeKey, "timeout", directory), null);
});

test("logistics vault login waits for readiness, re-checks ownership, submits once and records an unfinished login", async () => {
  const order: string[] = [];
  const login = { url: () => loginUrl, locator: () => ({ isVisible: async () => true }) } as unknown as Frame;
  const page = { url: () => loginUrl, frames: () => [login], goto: async () => null, waitForTimeout: async () => undefined,
    locator: () => ({ innerText: async () => "" }) } as unknown as Page;
  const guard = createJdLogisticsSessionGuard(store, async () => { order.push("owner"); }, {
    login: (async () => assert.fail("DPAPI login must not run")) as typeof autoLoginJdWithWindowsDpapiCredential,
    load: async () => assert.fail("credential must not be read here"),
    inspect: async () => ({ challengePresent: false, credentialRejected: false, temporarilyLocked: false }),
    surface: async () => "login",
    loginPageReady: async () => { order.push("ready"); return "ready"; },
    vaultLogin: (async () => { order.push("submit"); throw new Error("waiting_login：x（needs_human:post_submit_unconfirmed）"); }) as VaultLogin,
    captureFailure: async (_page, storeKey, readiness) => { order.push(`capture:${storeKey}:${readiness}`); return null; },
  });
  await assert.rejects(guard(page, "flow"), /^Error: JD_LOGISTICS_LOGIN_NOT_COMPLETED_MANUAL_ACTION$/);
  assert.deepEqual(order.slice(-5), ["owner", "ready", "owner", "submit", "capture:fixture-equipment:ready"]);
  assert.equal(order.filter(step => step === "submit").length, 1);
});

test("shared JD vault login waits for readiness before its only submission and records an unfinished login", async () => {
  const order: string[] = [];
  let url = loginUrl;
  const frame = { url: () => url, evaluate: async () => ({ challengePresent: false, credentialRejected: false, temporarilyLocked: false }),
    locator: () => ({ innerText: async () => url === loginUrl ? "" : "聊天记录 列表视图 消息视图 查询 重置", count: async () => 0 }) } as unknown as Frame;
  const page = { frames: () => [frame], waitForTimeout: async () => undefined } as unknown as Page;
  const dependencies = (vaultLogin: VaultLogin) => ({ vaultLogin,
    loginPageReady: async () => { order.push("ready"); return "timeout" as const; },
    captureFailure: async () => { order.push("capture"); return null; } });

  await assert.rejects(ensureJdStoreAuthenticatedSession(page, store, 5, dependencies((async () => {
    order.push("submit"); throw new Error("waiting_login：x（needs_human:post_submit_unconfirmed）");
  }) as VaultLogin)), /自动提交后仍未完成登录/);
  assert.deepEqual(order, ["ready", "submit", "capture"]);

  // The password may already be out: not a form problem that is retried hourly.
  for (const code of ["needs_human:submit_uncertain", "auto_login_failed"]) {
    await assert.rejects(ensureJdStoreAuthenticatedSession(page, store, 5, dependencies((async () => {
      throw new Error(`waiting_login：x（${code}）`);
    }) as VaultLogin)), (error: unknown) => jdLoginGateReason(error) === "post_submit_unconfirmed");
  }
  await assert.rejects(ensureJdStoreAuthenticatedSession(page, store, 5, dependencies((async () => {
    throw new Error("waiting_login：x（needs_human:login_form_missing）");
  }) as VaultLogin)), (error: unknown) => jdLoginGateReason(error) === "login_form_missing");

  order.length = 0;
  const result = await ensureJdStoreAuthenticatedSession(page, store, 1_000, dependencies((async () => {
    order.push("submit"); url = jdCustomerServiceWorkflow.entryUrl;
    return { authentication: "macos_keychain_vault" };
  }) as unknown as VaultLogin));
  assert.deepEqual(result, { status: "authenticated", authentication: "macos_workflow_vault" });
  assert.deepEqual(order, ["ready", "submit"]);
});

test("JD login gates are read from displayed JD login pages only", browserTest, async t => {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  const phoneLogin = "https://passport.jd.com/common/mobile/loginPage";
  const bodies = {
    [loginUrl]: `<input id="loginname"><input type="password"><button>登录</button>`,
    [phoneLogin]: `<input placeholder="请输入验证码"><button>获取验证码</button>`,
    "https://wl.jdl.com/login": `<p>京东物流</p><iframe src="${loginUrl}"></iframe><div style="display:none"><iframe src="${phoneLogin}"></iframe></div>`,
    "https://shop.jd.com/chat": "<p>客户：提示密码错误、操作频繁，验证码也收不到</p>",
    "https://passport.jd.com/slider": "<p>请拖动滑块完成安全验证</p>",
    "https://passport.jd.com/rejected": "<p>账号名与密码不匹配，请重新输入</p>",
    "https://passport.jd.com/locked": "<p>登录过于频繁，请稍后再试</p>",
  } as Record<string, string>;
  await context.route("**/*", route => {
    const body = bodies[route.request().url()];
    return body === undefined ? route.abort() : route.fulfill({ contentType: "text/html; charset=utf-8", body });
  });
  const page = await context.newPage();
  const gates = async (url: string) => {
    await page.goto(url);
    return Object.entries(await inspectJdLoginPageState(page)).filter(([, present]) => present).map(([name]) => name);
  };
  for (const url of [loginUrl, "https://wl.jdl.com/login", "https://shop.jd.com/chat"]) assert.deepEqual(await gates(url), [], url);
  assert.deepEqual(await gates("https://passport.jd.com/slider"), ["challengePresent"]);
  assert.deepEqual(await gates("https://passport.jd.com/rejected"), ["credentialRejected"]);
  assert.deepEqual(await gates("https://passport.jd.com/locked"), ["temporarilyLocked"]);
});
