import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test, { type TestContext } from "node:test";
import { chromium } from "playwright-core";
import { ensureAlimamaLogin } from "../tools/tmall-alimama-login";
import { inspectTmallLoginPageState } from "../tools/tmall-saved-login";

const chrome = process.env.CHROME_PATH ?? [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(existsSync) ?? "";
const browserTest = { skip: !existsSync(chrome), timeout: 60_000 };
const alimama = "https://one.alimama.com/index.html";
const login = "https://login.taobao.com/member/login.jhtml";
const store = { storeKey: "tmall-yijiu", loginMode: "macos_workflow_vault" as const };

/** Same markup as Taobao's "hasLogin" view: an account name, no password field. */
const signedInView = `<div id="quick"><div class="has-login-user">合成店铺</div>
  <button type="submit" class="fm-button fm-submit" onclick="parent.postMessage('quick', '*')">快速进入</button>
  <div class="other-account-login-link"><a href="javascript:void(0)" onclick="quick.remove(); form.hidden = false">使用其他账号登录</a></div></div>
  <form id="form" hidden><input name="fm-login-id"><input type="password"></form>`;

async function open(t: TestContext, frameBody: string, frameStyle = "") {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  const bodies: Record<string, string> = {
    [alimama]: `<script>window.quick = 0; onmessage = () => { window.quick++; };</script><iframe style="${frameStyle}" src="${login}"></iframe>`,
    [login]: frameBody,
  };
  // Every request is answered here; nothing reaches the real sites.
  await context.route("**/*", (route) => {
    const body = bodies[route.request().url()];
    return body === undefined ? route.abort() : route.fulfill({ contentType: "text/html; charset=utf-8", body });
  });
  const page = await context.newPage();
  await page.goto(alimama);
  return { page, quickClicks: () => page.evaluate(() => (window as unknown as { quick: number }).quick) };
}

test("a still signed-in Taobao account enters with one click and no credentials", browserTest, async (t) => {
  const { page, quickClicks } = await open(t, signedInView);
  await ensureAlimamaLogin(page, store, async () => { if (!await quickClicks()) throw new Error("waiting_login"); }, {
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async () => assert.fail("must not use credentials"),
  });
  assert.equal(await quickClicks(), 1);
});

test("when quick entry does not let the store in, the password form is opened for the vault once", browserTest, async (t) => {
  const { page, quickClicks } = await open(t, signedInView);
  const password = page.frameLocator("iframe").locator('input[type="password"]');
  let vaultCalls = 0;
  let entered = false;
  await ensureAlimamaLogin(page, store, async () => { if (!entered) throw new Error("waiting_login"); }, {
    waitForLoginSettled: async () => "settled",
    quickEntryWaitMs: 800,
    macVaultLogin: (async () => { vaultCalls += 1; entered = await password.isVisible(); }) as never,
  });
  assert.deepEqual([await quickClicks(), vaultCalls, entered], [1, 1, true]);
});

test("a failed vault login names the login view that was on screen", browserTest, async (t) => {
  for (const [body, style, view] of [
    [`<input name="fm-login-id"><input type="password">`, "", "password"],
    [`<input type="password">`, "display:none", "hidden"],
    ["<p>loading</p>", "", "other"],
  ] as const) {
    const { page } = await open(t, body, style);
    await assert.rejects(ensureAlimamaLogin(page, store, async () => { throw new Error("waiting_login"); }, {
      waitForLoginSettled: async () => "settled",
      macVaultLogin: async () => { throw new Error("waiting_login：x（needs_human:login_form_missing）"); },
    }), new RegExp(`（needs_human:login_form_missing，login_view:${view}）`));
  }
});

test("text of a login frame that is not displayed is not a challenge or a rejection", browserTest, async (t) => {
  const wording = "<p>请完成安全验证</p><p>账密错误，操作频繁</p>";
  const hidden = await open(t, wording, "display:none");
  const shown = await open(t, wording);
  const flags = async ({ page }: typeof hidden) => {
    const state = await inspectTmallLoginPageState(page);
    return [state.challengePresent, state.credentialRejected, state.temporarilyLocked];
  };
  assert.deepEqual(await flags(hidden), [false, false, false]);
  assert.deepEqual(await flags(shown), [true, true, true]);
});
