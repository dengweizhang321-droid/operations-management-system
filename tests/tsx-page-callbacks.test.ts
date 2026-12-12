import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile, readdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, type BrowserContext } from "playwright-core";
import ts from "typescript";
import { ensureAlimamaLogin } from "../tools/tmall-alimama-login";
import { inspectTmallLoginPageState } from "../tools/tmall-saved-login";

// The automation helper runs under `node --import tsx`, and so does this file.
// tsx wraps every named function in `__name(…)`; inside a callback sent to the
// page that throws "__name is not defined", often into a silent catch.
const root = fileURLToPath(new URL("..", import.meta.url));
const require = createRequire(import.meta.url);
const esbuild = createRequire(require.resolve("tsx/package.json"))("esbuild") as {
  transformSync(source: string, options: Record<string, unknown>): { code: string };
};
const pageMethods = new Set(["evaluate", "evaluateHandle", "evaluateAll", "$eval", "$$eval", "waitForFunction", "addInitScript"]);
/** Known broken and not fixed yet. Must stay accurate: a fixed entry fails too. */
const unfixed: string[] = ["tools/jd-saved-login.ts"];

/** Names that tsx wraps inside callbacks this source sends to the page. */
function wrappedInPage(source: string, loader: "ts" | "tsx") {
  const code = esbuild.transformSync(source, { loader, keepNames: true, format: "esm", target: "node22" }).code;
  const file = ts.createSourceFile("a.js", code, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
  const declared = new Map<string, ts.Node>();
  const callbacks: ts.Node[] = [];
  const visit = (node: ts.Node) => {
    if (ts.isFunctionDeclaration(node) && node.name) declared.set(node.name.text, node);
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) declared.set(node.name.text, node.initializer);
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)
      && pageMethods.has(node.expression.name.text) && node.arguments[0]) callbacks.push(node.arguments[0]);
    ts.forEachChild(node, visit);
  };
  visit(file);
  return callbacks.flatMap((callback) => {
    const target = ts.isIdentifier(callback) ? declared.get(callback.text) : callback;
    // `const read = () => …` becomes `__name(() => …, "read")`; that outer call runs in Node.
    const body = target && ts.isIdentifier(callback) && ts.isCallExpression(target) ? target.arguments[0] : target;
    return [...(body?.getText(file) ?? "").matchAll(/__name\([^]*?"([^"]+)"\)/g)].map((match) => match[1]!);
  });
}

test("no callback sent to a page contains a function that tsx wraps in __name", async () => {
  assert.deepEqual(wrappedInPage("page.evaluate(() => { const seen = () => 1; return seen(); });", "ts"), ["seen"]);
  assert.deepEqual(wrappedInPage("const read = () => { function inner() { return 1; } return inner(); }; page.evaluate(read);", "ts"), ["inner"]);
  assert.deepEqual(wrappedInPage("const read = () => 1; page.evaluate(read);", "ts"), []);
  assert.deepEqual(wrappedInPage("page.evaluate(() => { const { seen } = { seen() { return 1; } }; return seen(); });", "ts"), []);
  const affected: string[] = [];
  for (const directory of ["tools", "lib"]) {
    for (const entry of await readdir(path.join(root, directory), { recursive: true })) {
      if (!/\.tsx?$/.test(entry) || entry.endsWith(".d.ts")) continue;
      const file = path.posix.join(directory, entry.split(path.sep).join("/"));
      const source = await readFile(path.join(root, file), "utf8");
      if (wrappedInPage(source, entry.endsWith("x") ? "tsx" : "ts").length) affected.push(file);
    }
  }
  assert.deepEqual(affected.sort(), unfixed, "use object methods for helpers inside page callbacks");
});

const chrome = process.env.CHROME_PATH ?? [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(existsSync) ?? "";
const browserTest = { skip: !existsSync(chrome), timeout: 60_000 };
const alimama = "https://one.alimama.com/index.html";
const taobaoLogin = "https://login.taobao.com/member/login.jhtml";
const form = `<button>密码登录</button><button>短信登录</button><input name="fm-login-id" placeholder="账号名/邮箱/手机号">
  <input type="password" name="fm-login-password"><input style="display:none" id="nc_1_captcha_input"><button>登录</button>`;

/** Every request is answered here; nothing reaches the real sites. */
async function serve(context: BrowserContext, pages: Record<string, string>) {
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url());
    const body = pages[url.origin + url.pathname];
    return body === undefined ? route.abort() : route.fulfill({ contentType: "text/html; charset=utf-8", body });
  });
}

async function newContext(t: TestContext, pages: Record<string, string>) {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  await serve(context, pages);
  return context;
}

test("the challenge check works in pages, iframes, new tabs and after navigation", browserTest, async (t) => {
  const context = await newContext(t, {
    [alimama]: `<p>首页</p><iframe src="${taobaoLogin}"></iframe>`,
    [taobaoLogin]: form,
    "https://one.alimama.com/text": "<p>请完成安全验证</p>",
    "https://one.alimama.com/input": `<input placeholder="请输入验证码">`,
    "https://one.alimama.com/sms": `<button>密码登录</button><button>短信登录</button><input placeholder="请输入验证码">`,
    "https://one.alimama.com/punish": `<iframe src="https://one.alimama.com/_____tmd_____/punish"></iframe>`,
    "https://one.alimama.com/child": `<iframe src="https://one.alimama.com/text"></iframe>`,
  });
  const page = await context.newPage();
  const rules = async (url: string, target = page) => {
    await target.goto(url);
    const state = await inspectTmallLoginPageState(target);
    assert.equal(state.challengePresent, state.findings.length > 0);
    return state.findings.map((finding) => [finding.index, ...finding.rules]);
  };
  assert.deepEqual(await rules(alimama), [], "an ordinary login page is not a challenge");
  assert.deepEqual(await rules("https://one.alimama.com/sms"), [], "nor is the ordinary SMS login tab");
  assert.deepEqual(await rules("https://one.alimama.com/text"), [[0, "challenge.body"]]);
  assert.deepEqual(await rules("https://one.alimama.com/input"), [[0, "challenge.input"]]);
  assert.deepEqual(await rules("https://one.alimama.com/punish"), [[0, "challenge.iframe"]]);
  assert.deepEqual(await rules("https://one.alimama.com/child"), [[1, "challenge.body"]]);
  assert.deepEqual(await rules("https://one.alimama.com/text", await context.newPage()), [[0, "challenge.body"]]);
});

test("the challenge check works in a page that was open before connecting over CDP", browserTest, async (t) => {
  const port = await new Promise<number>((resolve, reject) => {
    const server = createServer().once("error", reject).listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });
  const owner = await chromium.launch({ executablePath: chrome, headless: true, args: [`--remote-debugging-port=${port}`] });
  t.after(() => owner.close());
  const opened = await owner.newPage();
  await opened.setContent("<p>请完成安全验证</p>");
  const attached = await chromium.connectOverCDP(`http://127.0.0.1:${port}`);
  const pages = attached.contexts().flatMap((context) => context.pages());
  const states = await Promise.all(pages.map((page) => inspectTmallLoginPageState(page)));
  assert.equal(states.filter((state) => state.challengePresent).length, 1);
});

test("macOS login switches the Taobao frame to the password tab before the vault is called", browserTest, async (t) => {
  const context = await newContext(t, {
    [alimama]: `<p>首页</p><iframe src="${taobaoLogin}"></iframe>`,
    [taobaoLogin]: `<button onclick="document.querySelector('form').hidden = false; document.querySelector('[placeholder]').remove()">密码登录</button><button>短信登录</button>
      <input placeholder="请输入验证码"><form hidden><input name="fm-login-id"><input type="password"></form>`,
  });
  const page = await context.newPage();
  await page.goto(alimama);
  const password = page.frameLocator("iframe").locator('input[type="password"]');
  assert.equal(await password.isVisible(), false);
  let passwordVisible = false;
  await ensureAlimamaLogin(page, { storeKey: "tmall-yijiu", loginMode: "macos_workflow_vault" }, async () => {
    if (!passwordVisible) throw new Error("waiting_login");
  }, {
    waitForLoginSettled: async () => "settled",
    macVaultLogin: (async () => { passwordVisible = await password.isVisible(); }) as never,
  });
  assert.equal(passwordVisible, true);
});
