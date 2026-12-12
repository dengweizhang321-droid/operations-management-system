import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test, { type TestContext } from "node:test";
import { chromium, type Page } from "playwright-core";
import { alimamaSignInUrl, ensureAlimamaLogin } from "../tools/tmall-alimama-login";
import { inspectTmallLoginPageState } from "../tools/tmall-saved-login";

const chrome = process.env.CHROME_PATH ?? [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(existsSync) ?? "";
const browserTest = { skip: !existsSync(chrome), timeout: 60_000 };
const alimama = "https://one.alimama.com/index.html";
const login = "https://login.taobao.com/member/login.jhtml";
const store = { storeKey: "tmall-yijiu", loginMode: "macos_workflow_vault" as const };

const target = "#!/report/download-list";
const loginRoute = `#!/login/index?mxredirectUrl=${encodeURIComponent(target)}`;
const refused = `<p>你已登录，该页面暂不支持子账号访问</p><input name="fm-login-id"><input type="password">`;

/** `whole` answers Taobao's login opened as the whole page, `embedded` the one inside Alimama.
 * Every request is answered here; nothing reaches the real sites. */
async function open(t: TestContext, embedded: string, options: { style?: string; whole?: "accepted" | "password" | "broken" } = {}) {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  const state = { wholePage: 0, returnTo: "" };
  await context.route("**/*", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const html = (body: string) => route.fulfill({ contentType: "text/html; charset=utf-8", body });
    if (url.href === login) return html(embedded);
    if (url.origin + url.pathname === login) {
      state.wholePage += 1;
      state.returnTo = url.searchParams.get("redirectURL") ?? "";
      if (options.whole === "broken") return route.abort();
      return options.whole === "password" ? html('<input name="fm-login-id"><input type="password">')
        : html(`<script>location.replace(${JSON.stringify(state.returnTo)})</script>`);
    }
    if (url.pathname === "/redirect.action") return html(`<script>location.replace(${JSON.stringify(`${alimama}?in=1${target}`)})</script>`);
    if (url.origin + url.pathname === alimama) return html(url.searchParams.get("in") ? "<p>志高亿玖专卖店</p>" : `<iframe style="${options.style ?? ""}" src="${login}"></iframe>`);
    return route.abort();
  });
  const page = await context.newPage();
  await page.goto(alimama + loginRoute);
  return { page, state };
}
const identity = (page: Page) => async () => {
  if (!(await page.locator("body").innerText()).includes("志高亿玖专卖店")) throw new Error("waiting_login");
};

test("the sign-in address returns to the interrupted page and nowhere else", () => {
  const back = (url: string) => new URL(new URL(alimamaSignInUrl(url)).searchParams.get("redirectURL")!);
  assert.equal(new URL(alimamaSignInUrl(alimama)).origin, "https://login.taobao.com");
  assert.equal(back(alimama + loginRoute).origin, "https://one.alimama.com");
  assert.equal(back(alimama + loginRoute).searchParams.get("redirectURL"), alimama + target);
  for (const bad of [alimama, "not a url", `${alimama}#!/login/index?mxredirectUrl=https%3A%2F%2Fevil.example`, `${alimama}#!/login/index?mxredirectUrl=%23!%2Fa%3Fb%3Dc`]) {
    assert.equal(back(bad).searchParams.get("redirectURL"), alimama, bad);
  }
});

test("a sub-account refused by the embedded login enters through the whole-page login without credentials", browserTest, async (t) => {
  const { page, state } = await open(t, refused);
  await ensureAlimamaLogin(page, store, identity(page), {
    waitForLoginSettled: async () => assert.fail("must not prepare a credential submission"),
    macVaultLogin: async () => assert.fail("must not use credentials"),
  });
  assert.equal(state.wholePage, 1);
  assert.equal(new URL(page.url()).hash, target);
});

test("the whole-page login is also used when the login frame reports no URL", browserTest, async (t) => {
  const { page } = await open(t, refused);
  const frames = page.frames.bind(page);
  page.frames = () => frames().filter((frame) => frame === page.mainFrame());
  await ensureAlimamaLogin(page, store, identity(page), { macVaultLogin: async () => assert.fail("must not use credentials") });
});

test("signed out, the whole page shows the password form and the vault fills that tab once", browserTest, async (t) => {
  const { page, state } = await open(t, refused, { whole: "password" });
  const calls: unknown[] = [];
  await ensureAlimamaLogin(page, store, identity(page), {
    waitForLoginSettled: async () => "settled",
    macVaultLogin: (async (_key: string, options: { targetUrl?: string }) => {
      calls.push([options.targetUrl, await page.locator('input[type="password"]').isVisible()]);
      await page.goto(`${alimama}?in=1`);
    }) as never,
  });
  assert.deepEqual([calls, state.wholePage], [[["login.taobao.com", true]], 1]);
});

test("a broken redirect goes back to Alimama instead of staying on an error page", browserTest, async (t) => {
  const { page, state } = await open(t, refused, { whole: "broken" });
  let vaultPage = "";
  await assert.rejects(ensureAlimamaLogin(page, store, identity(page), {
    waitForLoginSettled: async () => "settled",
    macVaultLogin: async () => { vaultPage = page.url(); throw new Error("waiting_login：x（needs_human:login_form_missing）"); },
  }), /（needs_human:login_form_missing，login_view:sub_account_refused）/);
  assert.equal(new URL(vaultPage).origin, "https://one.alimama.com");
  assert.equal(state.wholePage, 1);
});

test("a failed vault login names the login view that was on screen", browserTest, async (t) => {
  for (const [body, style, view] of [
    [`<input name="fm-login-id"><input type="password">`, "", "password"],
    [`<input type="password">`, "display:none", "hidden"],
    ["<p>loading</p>", "", "other"],
    [refused, "", "sub_account_refused"],
  ] as const) {
    const { page } = await open(t, body, { style });
    await assert.rejects(ensureAlimamaLogin(page, store, async () => { throw new Error("waiting_login"); }, {
      openSignIn: async () => {},
      waitForLoginSettled: async () => "settled",
      macVaultLogin: async () => { throw new Error("waiting_login：x（needs_human:login_form_missing）"); },
    }), new RegExp(`（needs_human:login_form_missing，login_view:${view}）`));
  }
});

test("text of a login frame that is not displayed is not a challenge or a rejection", browserTest, async (t) => {
  const wording = "<p>请完成安全验证</p><p>账密错误，操作频繁</p>";
  const hidden = await open(t, wording, { style: "display:none" });
  const shown = await open(t, wording);
  const flags = async ({ page }: typeof hidden) => {
    const state = await inspectTmallLoginPageState(page);
    return [state.challengePresent, state.credentialRejected, state.temporarilyLocked];
  };
  assert.deepEqual(await flags(hidden), [false, false, false]);
  assert.deepEqual(await flags(shown), [true, true, true]);
});
