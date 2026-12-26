#!/usr/bin/env node
/**
 * Loopback HMAC service that lets the AI look at and, within graded limits, operate web pages
 * in its own Chrome. Contracts: docs/ai-browser-control-20261223 §2, docs/ai-browser-act-20261224 §2.
 */
import { execFile, spawn } from "node:child_process";
import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import dns from "node:dns/promises";
import { readFileSync } from "node:fs";
import { chmod, mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";
import {
  Occupancy, ServiceError, classifyStep, createResolver, createUrlGate, hostResolverRules, isInternalHost, isLoginAddress,
  isOwnBrowserCommand, isSensitiveElement, maskSnapshot, parsePublicHost, parseSteps, parseWebUrl, probeElement, redactQuery,
  refsToInspect, scrubSecrets, sliceText, testKeychainArguments,
} from "./ai_browser_policy.mjs";

const SELF = fileURLToPath(import.meta.url);
const HERE = path.dirname(SELF);
const CODE_FILES = [SELF, path.join(HERE, "ai_browser_policy.mjs"), path.resolve(HERE, "../../config/ai-browser-policy.json")];
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const MAX_BODY = 64 * 1024;
const MAX_IMAGE = 5 * 1024 * 1024;
const MAX_TABS = 5;
const BROWSER_IDLE_MS = 30 * 60_000;

const env = process.env;
const PORT = Number(env.TERUISI_AI_BROWSER_PORT || 5793);
const CDP_PORT = Number(env.TERUISI_AI_BROWSER_CDP_PORT || 9450);
const SECRET = (env.TERUISI_AI_BROWSER_SECRET || "").trim();
const DATA_DIR = env.TERUISI_AI_BROWSER_DATA_DIR ? path.resolve(env.TERUISI_AI_BROWSER_DATA_DIR) : "";
const STATE_PATH = env.TERUISI_AI_BROWSER_STATE || "";
const HEADLESS = env.TERUISI_AI_BROWSER_HEADLESS === "1";

/** Test switches only work without a window. */
function testAllowOrigin() {
  const url = HEADLESS ? parseWebUrl(env.TERUISI_AI_BROWSER_TEST_ALLOW_ORIGIN || "") : null;
  return url && (url.hostname === "127.0.0.1" || url.hostname === "[::1]") ? url.origin : null;
}
const TEST_ORIGIN = testAllowOrigin();
const COMMAND_MS = (HEADLESS && Number(env.TERUISI_AI_BROWSER_TEST_TIMEOUT_MS)) || 20_000;
const PROPOSAL_MS = (HEADLESS && Number(env.TERUISI_AI_BROWSER_TEST_PROPOSAL_MS)) || 5 * 60_000;

const codeDigest = CODE_FILES.reduce((hash, file) => hash.update(readFileSync(file)), createHash("sha256")).digest("hex");
const BLOCKED_HOSTS = JSON.parse(readFileSync(CODE_FILES[2], "utf8")).blockedDocumentHosts
  .map((host) => String(host).toLowerCase());
if (!Array.isArray(BLOCKED_HOSTS) || !BLOCKED_HOSTS.length) throw new Error("ai-browser-policy.json is empty");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const fail = (code, status, message) => new ServiceError(code, status, message);
const blockedUrl = () => fail("browser_url_blocked", 403, "该网址不允许打开（内部地址，或店铺后台、推广、支付、网银等受限网站）。");
const pageFailed = (message = "网页打开或读取失败。") => fail("browser_page_failed", 502, message);
const unavailable = (message = "AI 浏览器暂时无法使用。") => fail("browser_unavailable", 502, message);
const timedOut = () => fail("browser_timeout", 504, "浏览器操作超时。");
const switchedOff = () => fail("browser_disabled", 409, "AI 浏览器控制已关闭。");
const badRequest = (message = "请求参数不正确。") => fail("invalid_request", 400, message);
const changed = (message = "页面上的元素已变化或不存在，请重新读取页面。") => fail("browser_element_changed", 409, message);
const expired = () => fail("browser_proposal_expired", 410, "这次操作已过期或已经用过，没有执行。");
const forbidden = (message, pageUrl) => new ServiceError("browser_action_forbidden", 403, message, { host: new URL(pageUrl).hostname });
const resultUnknown = () => fail("browser_result_unknown", 504, "操作已经发出，但结果不明，请在 AI 浏览器里核对。");

// ---------------------------------------------------------------- address rules

const resolvesInternal = createResolver({ lookup: (host) => dns.lookup(host, { all: true }) });
const allowedUrl = createUrlGate({ blockedHosts: BLOCKED_HOSTS, testOrigin: TEST_ORIGIN, resolvesInternal });

/** Guard for WebSocket/WebTransport in documents, which request interception cannot see. */
const socketGuard = `(() => {
  const internal = ${isInternalHost.toString()};
  const allowed = ${JSON.stringify(TEST_ORIGIN ? new URL(TEST_ORIGIN).host : null)};
  for (const name of ["WebSocket", "WebTransport"]) {
    const Original = globalThis[name];
    if (!Original) continue;
    globalThis[name] = new Proxy(Original, { construct(target, args, newTarget) {
      let url = null;
      try { url = new URL(args[0], location.href); } catch {}
      if (url && url.host !== allowed && internal(url.hostname)) throw new DOMException("blocked", "SecurityError");
      return Reflect.construct(target, args, newTarget);
    } });
  }
})()`;

// ---------------------------------------------------------------- own Chrome process

const run = (file, args) => new Promise((resolve) => {
  execFile(file, args, { env: { LC_ALL: "en_US.UTF-8" }, timeout: 5000 }, (_error, stdout) => resolve(stdout || ""));
});
const listeners = async () => (await run("/usr/sbin/lsof", ["-nP", "-t", `-iTCP:${CDP_PORT}`, "-sTCP:LISTEN"]))
  .split(/\s+/).filter(Boolean).map(Number);
const ownsPid = async (pid) => isOwnBrowserCommand(
  (await run("/bin/ps", ["-ww", "-p", String(pid), "-o", "command="])).trim(), DATA_DIR, CDP_PORT);
/** Every main process of our Chrome, listening or not. */
const ownProcesses = async () => (await run("/bin/ps", ["-axww", "-o", "pid=,command="])).split("\n")
  .map((line) => /^\s*(\d+) (.*)$/.exec(line))
  .filter((match) => match && isOwnBrowserCommand(match[2].trim(), DATA_DIR, CDP_PORT))
  .map((match) => Number(match[1]));
const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };

/** Pids of our Chrome on the CDP port; throws when anybody else listens there. */
async function ownListeners() {
  const pids = await listeners();
  for (const pid of pids) {
    if (!await ownsPid(pid)) throw unavailable("AI 浏览器端口被其他程序占用。");
  }
  return pids;
}

async function waitExit(pid, ms) {
  const end = Date.now() + ms;
  while (alive(pid) && Date.now() < end) await sleep(100);
  return !alive(pid);
}

async function killOwn(pid) {
  // SIGTERM lets Chrome write cookies out; SIGKILL only after it had a fair time to do so.
  for (const [signal, grace] of [["SIGTERM", 5000], ["SIGKILL", 2000]]) {
    if (!alive(pid) || !await ownsPid(pid)) return;
    try { process.kill(pid, signal); } catch { return; }
    if (await waitExit(pid, grace)) return;
  }
}

function launchArguments() {
  const args = [
    `--remote-debugging-port=${CDP_PORT}`,
    `--user-data-dir=${DATA_DIR}`,
    "--remote-debugging-address=127.0.0.1",
    "--restore-last-session",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-session-crashed-bubble",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    `--host-resolver-rules=${hostResolverRules(TEST_ORIGIN ? new URL(TEST_ORIGIN).hostname.replace(/^\[|\]$/g, "") : null)}`,
  ];
  if (HEADLESS) args.push("--headless=new");
  args.push(...testKeychainArguments(env, HEADLESS));
  return args;
}

async function launch() {
  const child = HEADLESS
    ? spawn(CHROME, launchArguments(), { stdio: "ignore", detached: true })
    : spawn("/usr/bin/open", ["-g", "-n", "-a", "Google Chrome", "--args", ...launchArguments()], { stdio: "ignore" });
  child.on("error", () => {});
  child.unref();
}

const debuggerUrl = () => fetch(`http://127.0.0.1:${CDP_PORT}/json/version`, { signal: AbortSignal.timeout(1000) })
  .then((response) => response.json()).then((data) => data.webSocketDebuggerUrl, () => null);

/** Minimal CDP client on the browser endpoint (Playwright cannot intercept browser-wide). */
function openSocket(url, onEvent) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(url);
    const pending = new Map();
    let next = 0;
    const link = {
      alive: false,
      send(method, params = {}, sessionId) {
        if (!link.alive) return Promise.reject(unavailable());
        const id = ++next;
        return new Promise((done, broke) => {
          const timer = setTimeout(() => { pending.delete(id); broke(unavailable()); }, 5000);
          pending.set(id, { done, broke, timer });
          socket.send(JSON.stringify({ id, method, params, sessionId }));
        });
      },
      close() { link.alive = false; socket.close(); },
      onClose: () => {},
    };
    socket.onopen = () => { link.alive = true; resolve(link); };
    socket.onerror = () => reject(unavailable());
    socket.onclose = () => {
      const was = link.alive;
      link.alive = false;
      for (const item of pending.values()) { clearTimeout(item.timer); item.broke(unavailable()); }
      pending.clear();
      if (was) link.onClose();
    };
    socket.onmessage = (event) => {
      const data = JSON.parse(event.data);
      if (data.id === undefined) return onEvent(data.method, data.params);
      const item = pending.get(data.id);
      if (!item) return;
      pending.delete(data.id);
      clearTimeout(item.timer);
      if (data.error) item.broke(pageFailed()); else item.done(data.result);
    };
  });
}

// ---------------------------------------------------------------- browser session

/** Starting, closing and reaping the browser never overlap. */
let lifecycle = Promise.resolve();
function locked(task) {
  const result = lifecycle.then(task);
  lifecycle = result.catch(() => {});
  return result;
}
// Raised by every switch-off; work that started before it must not bring a browser back.
let epoch = 0;
let forcedOff = false;

let session = null; // { link, browser, context, pid, targets, ai, shown, blocked }
const tabs = new Map(); // tabId -> { holder, targetId, page, snapshot }
const occupancy = new Occupancy();
let lastActivity = Date.now();

const pageTargets = (current) => [...current.targets.values()].filter((info) => info.type === "page");

async function isUserFrame(current, frameId) {
  if (current.ai.has(frameId)) return false;
  const users = pageTargets(current).filter((info) => !current.ai.has(info.targetId));
  if (users.some((info) => info.targetId === frameId)) return true;
  const contains = (tree) => tree.frame.id === frameId || (tree.childFrames || []).some(contains);
  for (const info of users) {
    try {
      const { sessionId } = await current.link.send("Target.attachToTarget", { targetId: info.targetId, flatten: true });
      const { frameTree } = await current.link.send("Page.getFrameTree", {}, sessionId);
      await current.link.send("Target.detachFromTarget", { sessionId });
      if (contains(frameTree)) return true;
    } catch { /* unknown frames get the stricter AI rules */ }
  }
  return false;
}

async function judgeRequest(current, event) {
  const { requestId, request, resourceType, frameId } = event;
  let allowed = false;
  try {
    const aiDocument = resourceType === "Document" && !await isUserFrame(current, frameId);
    allowed = await allowedUrl(request.url, { aiDocument });
  } catch {
    allowed = false; // fail closed
  }
  if (!allowed && resourceType === "Document") current.blocked.add(frameId);
  await current.link.send(allowed ? "Fetch.continueRequest" : "Fetch.failRequest",
    allowed ? { requestId } : { requestId, errorReason: "BlockedByClient" }).catch(() => {});
}

function onTarget(current, info) {
  current.targets.set(info.targetId, info);
  // Anything an AI tab opens is closed at once and judged by the AI rules until it is gone.
  if (info.type === "page" && info.openerId && current.ai.has(info.openerId) && !current.ai.has(info.targetId)) {
    current.ai.add(info.targetId);
    current.popups += 1;
    current.link.send("Target.closeTarget", { targetId: info.targetId }).catch(() => {});
  }
}

function forget(current) {
  if (session !== current) return;
  session = null;
  tabs.clear();
  current.link.close();
  current.browser?.close().catch(() => {});
}

async function connect(url) {
  const current = { targets: new Map(), ai: new Set(), shown: new Set(), blocked: new Set(), popups: 0, browser: null, context: null };
  current.link = await openSocket(url, (method, params) => {
    if (method === "Fetch.requestPaused") void judgeRequest(current, params);
    else if (method === "Target.targetCreated" || method === "Target.targetInfoChanged") onTarget(current, params.targetInfo);
    else if (method === "Target.targetDestroyed") {
      current.targets.delete(params.targetId);
      current.ai.delete(params.targetId);
      current.shown.delete(params.targetId);
      for (const [tabId, tab] of tabs) if (tab.targetId === params.targetId) tabs.delete(tabId);
    }
  });
  try {
    await current.link.send("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
    await current.link.send("Target.setDiscoverTargets", { discover: true });
    current.browser = await chromium.connectOverCDP(url, { timeout: 8000 });
    current.context = current.browser.contexts()[0];
    await current.context.addInitScript({ content: socketGuard });
    // After Playwright, which otherwise accepts downloads into its own folder.
    await current.link.send("Browser.setDownloadBehavior", { behavior: "deny" });
  } catch (error) {
    current.link.close();
    current.browser?.close().catch(() => {});
    throw error;
  }
  current.link.onClose = () => {
    // Without the link nothing is intercepted any more: do not leave that browser running.
    // A person quitting it gets time to save logins; the next command waits for the exit.
    const pid = current.pid;
    forget(current);
    if (pid) void locked(async () => { if (!await waitExit(pid, 5000)) await killOwn(pid); });
  };
  return current;
}

const ensureBrowser = (ctx) => locked(() => startBrowser(ctx));

async function startBrowser(ctx) {
  guard(ctx);
  if (session?.link.alive) return session;
  if (session) forget(session);
  await mkdir(DATA_DIR, { recursive: true, mode: 0o700 });
  await chmod(DATA_DIR, 0o700);
  let pids = await ownListeners();
  guard(ctx);
  if (!pids.length) {
    await launch();
    // Waited out even when switched off meanwhile: the new process must be found to be ended.
    const end = Date.now() + 10_000;
    while (!(pids = await ownListeners()).length && Date.now() < end) await sleep(150);
  }
  let url = null;
  for (let i = 0; i < 20 && pids.length && ctx.epoch === epoch && !(url = await debuggerUrl()); i += 1) await sleep(150);
  if (ctx.epoch !== epoch) {
    await shutBrowser();
    throw switchedOff();
  }
  if (!url) throw unavailable("AI 浏览器启动失败。");
  pids = await ownListeners();
  try {
    session = await connect(url);
  } catch {
    for (const pid of pids) await killOwn(pid); // never leave a browser without interception
    throw unavailable("AI 浏览器连接失败。");
  }
  session.pid = pids[0];
  if (ctx.epoch !== epoch) {
    await shutBrowser();
    throw switchedOff();
  }
  return session;
}

async function closeTarget(targetId) {
  await session?.link.send("Target.closeTarget", { targetId }).catch(() => {});
}

async function closeTab(tabId) {
  const tab = tabs.get(tabId);
  if (!tab) return;
  tabs.delete(tabId);
  await closeTarget(tab.targetId);
}

async function closeHolderTabs(holder) {
  for (const [tabId, tab] of [...tabs]) if (holder === undefined || tab.holder === holder) await closeTab(tabId);
}

const closeBrowser = () => locked(shutBrowser);

async function shutBrowser() {
  const current = session;
  await closeHolderTabs();
  if (current?.link.alive) {
    for (let i = 0; i < 20 && pageTargets(current).some((info) => current.ai.has(info.targetId)); i += 1) await sleep(50);
    current.link.onClose = () => forget(current);
    await current.link.send("Browser.close").catch(() => {});
    if (current.pid) await waitExit(current.pid, 2500);
  }
  if (current) forget(current);
  for (const pid of await ownProcesses()) await killOwn(pid);
}

async function createTab(holder, ctx) {
  const current = session;
  const { targetId } = await current.link.send("Target.createTarget", { url: "about:blank", background: true });
  current.ai.add(targetId);
  ctx.targets.add(targetId);
  const end = Date.now() + 3000;
  const checked = new Set();
  while (Date.now() < end && !ctx.aborted) {
    for (const page of current.context.pages()) {
      if (checked.has(page)) continue;
      checked.add(page);
      try {
        const cdp = await current.context.newCDPSession(page);
        const { targetInfo } = await cdp.send("Target.getTargetInfo");
        await cdp.detach();
        if (targetInfo.targetId !== targetId) continue;
      } catch { continue; }
      await current.link.send("Browser.setDownloadBehavior", { behavior: "deny" });
      return { holder, targetId, page, snapshot: null };
    }
    await sleep(50);
  }
  await closeTarget(targetId);
  guard(ctx);
  throw unavailable();
}

// ---------------------------------------------------------------- page reading

const guard = (ctx) => {
  if (ctx.aborted) throw ctx.reason;
  if (ctx.epoch !== epoch) throw switchedOff();
};
const left = (ctx) => Math.max(500, ctx.deadline - Date.now() - 500);

/** Closes the tab and fails when the page is no longer on an allowed address. */
async function requireAllowed(tabId, tab, ctx) {
  const url = tab.page.url();
  const current = session;
  if (current?.blocked.has(tab.targetId) && !parseWebUrl(url)) {
    await closeTab(tabId);
    throw blockedUrl();
  }
  if (!parseWebUrl(url)) {
    await closeTab(tabId);
    throw pageFailed();
  }
  if (!await allowedUrl(url, { aiDocument: true })) {
    await closeTab(tabId);
    throw blockedUrl();
  }
  guard(ctx);
}

const COLLECT = `(() => {
  const sensitive = ${isSensitiveElement.toString()};
  const values = [];
  let password = false;
  const walk = (root) => {
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) walk(el.shadowRoot);
      if (!sensitive(el)) continue;
      if (el.type === "password") password = true;
      if (el.value !== undefined && el.value !== "") values.push(String(el.value));
      else if (el.isContentEditable && el.innerText) values.push(el.innerText);
      for (const option of el.selectedOptions || []) values.push(option.label);
    }
  };
  walk(document);
  return { values, password };
})()`;

async function sensitiveFacts(page) {
  const facts = { values: [], password: false, unsure: false };
  for (const frame of page.frames()) {
    try {
      const found = await frame.evaluate(COLLECT);
      facts.values.push(...found.values);
      facts.password ||= found.password;
    } catch {
      if (!frame.isDetached()) facts.unsure = true;
    }
  }
  return facts;
}

async function takeSnapshot(tab, ctx) {
  const before = await sensitiveFacts(tab.page);
  let raw = await tab.page.locator("body").ariaSnapshot({ mode: "ai", timeout: left(ctx) });
  const hiddenRefs = new Set();
  const refs = refsToInspect(raw);
  for (let i = 0; i < refs.length; i += 25) {
    guard(ctx);
    await Promise.all(refs.slice(i, i + 25).map(async (ref) => {
      try {
        if (await tab.page.locator(`aria-ref=${ref}`).evaluate(isSensitiveElement, undefined, { timeout: 1000 })) hiddenRefs.add(ref);
      } catch {
        hiddenRefs.add(ref);
      }
    }));
  }
  const after = await sensitiveFacts(tab.page);
  const secrets = [...before.values, ...after.values];
  const title = await tab.page.title();
  guard(ctx);
  const text = redactQuery(maskSnapshot(raw, { hiddenRefs, secrets, hideAllInputs: before.unsure || after.unsure }));
  // A GET form puts the value into the address percent- or plus-encoded.
  const encoded = secrets.flatMap((value) => [new URLSearchParams({ v: value }).toString().slice(2), encodeURIComponent(value.toWellFormed())]);
  const url = redactQuery(scrubSecrets(tab.page.url(), encoded.concat(secrets)));
  const needsLogin = before.password || after.password || isLoginAddress(tab.page.url());
  const needsVerification = /验证码|滑块|安全验证|拖动.{0,8}验证|captcha|verify you are human|\/verify\b/i.test(`${title}\n${tab.page.url()}\n${text.slice(0, 4000)}`);
  return { url, title: redactQuery(scrubSecrets(title, secrets)), text, needsLogin, needsVerification };
}

function pageResult(tabId, snapshot, offset) {
  const { text, ...rest } = snapshot;
  return { tabId, ...rest, ...sliceText(text, offset) };
}

async function screenshot(tabId, tab, ctx) {
  const masks = [];
  for (const frame of tab.page.frames()) {
    const fields = frame.locator("input, textarea, select, [contenteditable]");
    try {
      const count = await fields.count();
      for (let i = 0; i < count; i += 1) {
        guard(ctx);
        const field = fields.nth(i);
        if (await field.evaluate(isSensitiveElement, undefined, { timeout: 1000 }).catch(() => true)) masks.push(field);
      }
    } catch (error) {
      if (error instanceof ServiceError) throw error;
      if (!frame.isDetached()) throw pageFailed("页面内容无法确认是否含敏感信息，未截图。");
    }
  }
  const image = await tab.page.screenshot({ type: "png", scale: "css", mask: masks, timeout: left(ctx) });
  await requireAllowed(tabId, tab, ctx);
  if (image.length > MAX_IMAGE) throw pageFailed("截图超过大小上限。");
  const { values } = await sensitiveFacts(tab.page);
  return {
    tabId,
    url: redactQuery(scrubSecrets(tab.page.url(), values)),
    title: redactQuery(scrubSecrets(await tab.page.title(), values)),
    mimeType: "image/png",
    dataBase64: image.toString("base64"),
    width: image.readUInt32BE(16),
    height: image.readUInt32BE(20),
  };
}

// ---------------------------------------------------------------- commands

async function readEnabled() {
  if (forcedOff) return false;
  try { return JSON.parse(await readFile(STATE_PATH, "utf8")).enabled === true; } catch { return false; }
}

let stateWrites = Promise.resolve();
/** In order of arrival; a switch-on overtaken by a switch-off is not written. */
function writeEnabled(enabled, since) {
  const result = stateWrites.then(async () => {
    if (enabled && since !== epoch) throw switchedOff();
    await mkdir(path.dirname(STATE_PATH), { recursive: true, mode: 0o700 });
    await writeFile(`${STATE_PATH}.tmp`, JSON.stringify({ enabled }) + "\n", { mode: 0o600 });
    await rename(`${STATE_PATH}.tmp`, STATE_PATH);
    if (enabled && since === epoch) forcedOff = false;
  });
  stateWrites = result.catch(() => {});
  return result;
}

/** Read-only and never queued, so it answers while a command is running. */
async function status() {
  const running = Boolean(session?.link.alive) || (await ownProcesses()).length > 0;
  return { enabled: await readEnabled(), running, busy: occupancy.busy, tabs: tabs.size };
}

/** The emergency stop: not queued, and successful once the state is written. */
async function switchOff() {
  epoch += 1;
  forcedOff = true;
  for (const ctx of live) ctx.abort(switchedOff());
  occupancy.clear();
  proposal = null;
  const written = writeEnabled(false);
  const closed = closeBrowser().catch(() => {});
  await written;
  await Promise.race([closed, sleep(2000)]);
  return status();
}

async function expireOccupancy() {
  const holder = occupancy.expire();
  if (holder === null) return;
  if (proposal?.holder === holder) proposal = null;
  await closeHolderTabs(holder);
}

function ownTab(holder, tabId) {
  const tab = typeof tabId === "string" ? tabs.get(tabId) : null;
  if (!tab || tab.holder !== holder) throw fail("browser_tab_not_found", 404, "标签页不存在或已关闭。");
  return tab;
}

// ---------------------------------------------------------------- operations

/** The one pending confirmation card; in memory only. */
let proposal = null;

const PROBE = new Function("el", "mode", `return (${probeElement})(el, (${isSensitiveElement}), mode)`);

async function resolveStep(tab, step) {
  if (!tab.snapshot?.text.includes(`[ref=${step.ref}]`)) throw changed("请先读取页面，再用其中的 ref 操作。");
  try {
    const [found] = await tab.page.locator(`aria-ref=${step.ref}`).elementHandles();
    const handle = found && (await found.evaluateHandle(PROBE, "target")).asElement();
    if (handle) return { step, handle };
  } catch { /* gone */ }
  throw changed();
}

/** Live facts of one element, the grade they give and what identifies it. */
async function inspect(tab, item) {
  const { page } = tab;
  const { step, handle } = item;
  let facts, frame;
  try {
    frame = await handle.ownerFrame();
    facts = await handle.evaluate(PROBE, "facts");
  } catch {
    throw changed();
  }
  if (!frame || !facts?.connected || !facts.nearest) throw changed();
  // An embedded document obeys the blocked-site list as well as the page around it.
  let pageUrl = null;
  for (let at = frame; at; at = at.parentFrame()) {
    if (!parseWebUrl(at.url())) continue;
    pageUrl ??= at.url();
    if (at !== page.mainFrame() && !await allowedUrl(at.url(), { aiDocument: true })) throw blockedUrl();
  }
  if (!pageUrl) throw changed();
  Object.assign(facts, { pageUrl, topUrl: page.url() });
  const host = new URL(pageUrl).host;
  const core = [step.action, step.value ?? "", facts.role, facts.label, facts.tag, facts.type,
    facts.href, facts.formAction, facts.formPost];
  // `key` adds what our own filling may legitimately change: every name and the row or dialog around it.
  return { facts, frame, verdict: classifyStep(facts, step), core: JSON.stringify(core), key: JSON.stringify([core, facts.names, facts.identity]),
    embedded: frame !== page.mainFrame() && host !== new URL(page.url()).host ? host : null };
}

/** Refuses what no confirmation can allow and values the element cannot take. */
function requireUsable({ step }, { facts, verdict }) {
  if (verdict.tier === "forbid") throw forbidden(verdict.reason, facts.topUrl);
  if (["iframe", "frame", "object", "embed"].includes(facts.tag)) throw badRequest("请使用嵌入页面里面元素的 ref。");
  if (step.action === "fill") {
    if (!facts.editable) throw badRequest("这个元素不能输入文字。");
    if (!facts.multiline && /[\r\n]/.test(step.value)) throw badRequest("只有多行输入框可以换行。");
  } else if (step.action === "select") {
    optionIndex(facts, step.value);
  } else if (step.action === "check") {
    if (facts.tag !== "input" || !["checkbox", "radio"].includes(facts.type)) throw badRequest("check 只用于复选框和单选框。");
    if (facts.type === "radio" && step.value === "off") throw badRequest("单选框不能取消勾选。");
  }
}

function optionIndex(facts, value) {
  const wanted = value.replace(/\s+/g, " ").trim();
  const found = facts.options.flatMap((option, index) => (option.label === wanted && !option.disabled ? [index] : []));
  if (facts.tag !== "select" || found.length !== 1) throw badRequest("下拉框里没有这个选项，或有多个同名选项。");
  return found[0];
}

const fingerprintOf = (url, keys) => createHash("sha256").update(JSON.stringify([url.split("#")[0], keys])).digest("hex");

/** Records dialogs, navigations and popups while something is being done to the page. */
function watch(page) {
  const current = session;
  const popups = current.popups;
  const dialogs = [];
  const pending = new Set();
  const listeners = {
    dialog: (dialog) => {
      if (dialogs.length < 5) dialogs.push({ type: dialog.type(), message: dialog.message() });
      dialog.dismiss().catch(() => {});
    },
    // Listening is what keeps a native file chooser from opening.
    filechooser: () => {},
    request: (request) => { if (request.isNavigationRequest()) pending.add(request); },
    requestfinished: (request) => pending.delete(request),
    requestfailed: (request) => pending.delete(request),
  };
  for (const [name, listener] of Object.entries(listeners)) page.on(name, listener);
  return {
    pending,
    popupBlocked: () => current.popups > popups,
    dialogs: (secrets) => dialogs.map(({ type, message }) => ({ type, message: redactQuery(scrubSecrets(message, secrets)).slice(0, 200) })),
    stop: () => { for (const [name, listener] of Object.entries(listeners)) page.off(name, listener); },
  };
}

/** Waits for what the action started, then judges the address and reads the page as `read` does. */
async function settle(tabId, tab, watcher, ctx) {
  await sleep(400);
  while (watcher.pending.size && ctx.deadline - Date.now() > 4000) await sleep(100);
  guard(ctx);
  if (session?.blocked.has(tab.targetId)) await sleep(300);
  const load = () => tab.page.waitForLoadState("load", { timeout: Math.min(3000, left(ctx) / 2) }).catch(() => {});
  await load();
  await requireAllowed(tabId, tab, ctx);
  try {
    tab.snapshot = await takeSnapshot(tab, ctx);
  } catch (error) {
    guard(ctx);
    if (error instanceof ServiceError) throw error;
    await sleep(500); // the page was replaced while it was being read
    await load();
    await requireAllowed(tabId, tab, ctx);
    tab.snapshot = await takeSnapshot(tab, ctx);
  }
  await requireAllowed(tabId, tab, ctx);
  return pageResult(tabId, tab.snapshot, 0);
}

/**
 * One step on the judged element. `recheck` runs after the element is known to be ready
 * and returns fresh facts; `send` marks the point after which it may have happened.
 */
async function applyStep(tab, item, ctx, recheck, send = () => {}) {
  const { step, handle } = item;
  const { page } = tab;
  const timeout = () => Math.min(3000, left(ctx));
  let now = await recheck();
  if (now === null) return false;
  if (!(step.action === "click" && now.verdict.goto)) {
    if (step.action === "click") await handle.click({ trial: true, timeout: timeout() });
    else if (step.action === "check") await handle.setChecked(step.value === "on", { trial: true, timeout: timeout() });
    else if (step.action !== "press") {
      await handle.waitForElementState("visible", { timeout: timeout() });
      await handle.waitForElementState(step.action === "fill" ? "editable" : "enabled", { timeout: timeout() });
    } else {
      await handle.focus();
      // Enter goes to whatever has the focus, so it has to be the judged element.
      if (step.value === "Enter" && !await handle.evaluate((el) => el.getRootNode().activeElement === el)) {
        throw changed("无法在这个元素上按回车。");
      }
    }
    now = await recheck(); // waiting may have taken a while
    if (now === null) return false;
  }
  const { facts, verdict, frame } = now;
  guard(ctx);
  if (step.action === "click" && verdict.goto) {
    const to = parseWebUrl(facts.href);
    if (!to || !await allowedUrl(to.href, { aiDocument: true })) throw blockedUrl();
    const from = new URL(facts.pageUrl);
    const referer = from.href.split("#")[0] === to.href.split("#")[0] ? undefined // same document
      : from.origin === to.origin ? facts.pageUrl.split("#")[0]
      : from.protocol === "https:" && to.protocol === "http:" ? undefined : `${from.origin}/`;
    const inFrame = frame !== page.mainFrame() && ["", "_self"].includes(facts.target.toLowerCase());
    guard(ctx);
    send();
    await (inFrame ? frame : page).goto(to.href, { waitUntil: "domcontentloaded", timeout: left(ctx), referer });
    return true;
  }
  send();
  const options = { timeout: Math.min(5000, left(ctx)) };
  if (step.action === "click") await handle.click(options);
  else if (step.action === "press") await page.keyboard.press(step.value);
  else if (step.action === "fill") await handle.fill(step.value, options);
  else if (step.action === "select") await handle.selectOption({ index: optionIndex(facts, step.value) }, options);
  else await handle.setChecked(step.value === "on", options);
  return true;
}

const notDone = (filled, error) => {
  const message = error instanceof ServiceError ? error.message : "页面上的元素现在无法操作，请重新读取页面。";
  const full = filled ? `${message}（已填写 ${filled} 项，未执行最后一步）` : message;
  return error instanceof ServiceError ? new ServiceError(error.code, error.status, full, error.extra) : changed(full);
};

/** Builds the confirmation card from the page as it is now. */
async function propose(tabId, tab, items, holder, ctx) {
  const url = tab.page.url();
  const judged = [];
  for (const item of items) {
    const now = await inspect(tab, item);
    requireUsable(item, now);
    judged.push(now);
  }
  await items.at(-1).handle.scrollIntoViewIfNeeded({ timeout: 2000 }).catch(() => {});
  const shot = await screenshot(tabId, tab, ctx);
  const { values } = await sensitiveFacts(tab.page);
  const clean = (text) => redactQuery(scrubSecrets(text, values));
  const steps = [];
  for (const [index, { step, handle }] of items.entries()) {
    const { facts, embedded } = judged[index];
    const rect = await handle.boundingBox().catch(() => null);
    const inView = rect && rect.width > 0 && rect.height > 0 && rect.x < shot.width && rect.y < shot.height
      && rect.x + rect.width > 0 && rect.y + rect.height > 0;
    const context = [embedded ? `位于嵌入页面 ${embedded}` : "", clean(facts.context)].filter(Boolean).join("：");
    steps.push({ action: step.action, role: facts.role.slice(0, 40), name: clean(facts.label).slice(0, 120).toWellFormed(),
      value: step.value ?? "", context: context.slice(0, 160).toWellFormed(),
      box: inView ? { x: rect.x, y: rect.y, width: rect.width, height: rect.height } : null });
  }
  if (tab.page.url() !== url) throw changed();
  guard(ctx);

  const { step } = items.at(-1);
  const { facts } = judged.at(-1);
  const submitting = facts.hasForm && ((step.action === "click" && facts.submit)
    || (step.action === "press" && step.value === "Enter" && (facts.submit || facts.tag === "input")));
  const host = new URL(url).host;
  const action = submitting ? URL.parse(facts.formAction) : null;
  const formHost = !action || ["javascript:", "about:"].includes(action.protocol) || action.host === host
    ? null : action.host || action.protocol;
  proposal = {
    id: `prop_${randomBytes(16).toString("hex")}`, holder, tabId, url, expiresAt: Date.now() + PROPOSAL_MS,
    fingerprint: fingerprintOf(url, judged.map((now) => now.key)),
    items: items.map((item, index) => ({ ...item, key: judged[index].key, core: judged[index].core })),
  };
  return {
    performed: false,
    proposal: {
      proposalId: proposal.id, fingerprint: proposal.fingerprint, expiresAt: new Date(proposal.expiresAt).toISOString(),
      host, url: shot.url, title: shot.title, steps, formHost, screenshot: shot,
    },
  };
}

async function act({ holder, params, ctx }) {
  if (Object.keys(params).some((key) => !["tabId", "steps", "requireConfirmation"].includes(key))
    || !["undefined", "boolean"].includes(typeof params.requireConfirmation)) throw badRequest();
  const steps = parseSteps(params.steps);
  const tab = ownTab(holder, params.tabId);
  ctx.targets.add(tab.targetId);
  await requireAllowed(params.tabId, tab, ctx);
  const items = [];
  for (const step of steps) items.push(await resolveStep(tab, step));
  const judged = [];
  for (const item of items) judged.push(await inspect(tab, item));
  // Forbidden wins over every other complaint.
  for (const { verdict, facts } of judged) if (verdict.tier === "forbid") throw forbidden(verdict.reason, facts.topUrl);
  items.forEach((item, index) => requireUsable(item, judged[index]));
  const ask = () => propose(params.tabId, tab, items, holder, ctx);
  if (params.requireConfirmation || judged.some((now) => now.verdict.tier !== "direct")) return ask();

  session.blocked.delete(tab.targetId);
  const watcher = watch(tab.page);
  try {
    const { values } = await sensitiveFacts(tab.page);
    let sent = false;
    let filled = 0;
    for (const item of items) {
      let raised = false;
      const recheck = async () => {
        const now = await inspect(tab, item);
        requireUsable(item, now);
        raised = now.verdict.tier !== "direct";
        return raised ? null : now;
      };
      try {
        const done = await applyStep(tab, item, ctx, recheck, () => { sent = true; tab.snapshot = null; });
        if (!done) return await ask();
      } catch (error) {
        guard(ctx);
        if (!sent) throw notDone(filled, error);
        if (error instanceof ServiceError) throw error;
        if (session?.blocked.has(tab.targetId)) { await closeTab(params.tabId); throw blockedUrl(); }
        if (/Download is starting/.test(error.message)) throw pageFailed("AI 浏览器不下载文件。");
        throw error.name === "TimeoutError" ? timedOut() : pageFailed("操作没有完成，请重新读取页面。");
      }
      sent = false;
      filled += 1;
    }
    const page = await settle(params.tabId, tab, watcher, ctx);
    return { performed: true, page, dialogs: watcher.dialogs(values.concat((await sensitiveFacts(tab.page)).values)), popupBlocked: watcher.popupBlocked() };
  } finally {
    watcher.stop();
  }
}

async function perform({ holder, params, ctx }) {
  const card = proposal;
  if (!card || card.id !== params.proposalId) throw expired();
  proposal = null; // before anything else: a card runs at most once
  if (Date.now() >= card.expiresAt || card.holder !== holder || occupancy.holder !== holder
    || card.fingerprint !== params.fingerprint) throw expired();
  const tab = tabs.get(card.tabId);
  if (!tab || tab.holder !== holder) throw expired();
  ctx.targets.add(tab.targetId);
  await requireAllowed(card.tabId, tab, ctx);

  const verify = async (item, same = "key") => {
    if (tab.page.url() !== card.url) throw changed("页面地址已变化。");
    const now = await inspect(tab, item);
    requireUsable(item, now);
    if (now[same] !== item[same]) throw changed();
    return now;
  };
  for (const item of card.items) await verify(item);

  session.blocked.delete(tab.targetId);
  const watcher = watch(tab.page);
  const { values } = await sensitiveFacts(tab.page);
  let sent = false;
  let filled = 0;
  // The answer once the last step was sent: never "not done".
  const afterwards = (error) => {
    if (error?.code === "browser_url_blocked" || session?.blocked.has(tab.targetId)) {
      return "操作已执行，但页面转到了不允许 AI 打开的网站，看不到结果，请自行核对。";
    }
    return "操作已执行，但没能读取结果页面，请在 AI 浏览器里核对。";
  };
  const report = (page, note) => ({ performed: true, page, dialogs: watcher.dialogs(values), popupBlocked: watcher.popupBlocked(), note });
  try {
    for (const [index, item] of card.items.entries()) {
      const last = index === card.items.length - 1;
      try {
        // Once we have filled something, counters and hints around the elements may move.
        await applyStep(tab, item, ctx, () => verify(item, filled ? "core" : "key"), () => {
          tab.snapshot = null;
          if (!last) return;
          sent = true;
          ctx.outcome = () => { throw resultUnknown(); };
        });
      } catch (error) {
        if (!sent) { guard(ctx); throw notDone(filled, error); }
        if (session?.blocked.has(tab.targetId)) return report(null, afterwards(error));
        throw resultUnknown();
      }
      filled += 1;
    }
    ctx.outcome = () => report(null, afterwards());
    try {
      const page = await settle(card.tabId, tab, watcher, ctx);
      if (watcher.pending.size) return report(null, "操作已执行，页面还在加载，请稍后在 AI 浏览器里核对结果。");
      return report(page, watcher.popupBlocked() ? "网页打开的新窗口已被关闭，请核对操作是否生效。" : "");
    } catch (error) {
      // An error page instead of the answer: the request may or may not have arrived.
      if (error.code === "browser_page_failed" && !session?.blocked.has(tab.targetId)) throw resultUnknown();
      return report(null, afterwards(error));
    }
  } finally {
    watcher.stop();
  }
}

const HANDLERS = {
  status,
  act,
  perform,

  /** Switching on only; switching off never reaches the queue. */
  async set_enabled({ ctx }) {
    await writeEnabled(true, ctx.epoch);
    return status();
  },

  async show({ params, ctx }) {
    // Judged before any browser is started.
    let address = "about:blank";
    if (params.host !== undefined) {
      const host = parsePublicHost(params.host);
      if (host === null) throw badRequest("网站名无效。");
      if (await resolvesInternal(host)) throw blockedUrl();
      address = `https://${host}/`;
    }
    const current = await ensureBrowser(ctx);
    guard(ctx);
    // Returns once the tab exists, without waiting for the site. The tab is the person's:
    // the AI gets no id for it, and only the internal-address rules apply to it.
    const { targetId } = await current.link.send("Target.createTarget", { url: address });
    current.shown.add(targetId);
    await current.link.send("Target.activateTarget", { targetId });
    if (!HEADLESS && current.pid) {
      // Activates this process only; `open -a` could raise the user's everyday Chrome instead.
      await run("/usr/bin/osascript", ["-l", "JavaScript", "-e",
        `ObjC.import("AppKit"); $.NSRunningApplication.runningApplicationWithProcessIdentifier(${Number(current.pid)}).activateWithOptions(3)`]);
    }
    return status();
  },

  async release({ holder }) {
    if (proposal?.holder === holder) proposal = null;
    await closeHolderTabs(holder);
    occupancy.release(holder);
    return status();
  },

  async tabs({ holder, params }) {
    if (params.action === "close") {
      ownTab(holder, params.tabId);
      await closeTab(params.tabId);
    } else if (params.action !== "list") throw badRequest();
    const list = [];
    for (const [tabId, tab] of [...tabs]) {
      if (tab.holder !== holder) continue;
      const url = tab.page.url();
      if (!await allowedUrl(url, { aiDocument: true })) { await closeTab(tabId); continue; }
      const title = await tab.page.title().catch(() => "");
      const { values } = await sensitiveFacts(tab.page);
      list.push({ tabId, url: redactQuery(scrubSecrets(url, values)), title: redactQuery(scrubSecrets(title, values)) });
    }
    return { tabs: list };
  },

  async open({ holder, params, ctx }) {
    const url = parseWebUrl(params.url);
    if (!url) throw typeof params.url === "string" && params.url ? blockedUrl() : badRequest();
    if (!await allowedUrl(url.href, { aiDocument: true })) throw blockedUrl();
    if ([...tabs.values()].filter((tab) => tab.holder === holder).length >= MAX_TABS) {
      throw fail("browser_step_limit", 409, `最多同时打开 ${MAX_TABS} 个标签页，请先关闭一个。`);
    }
    await ensureBrowser(ctx);
    guard(ctx);
    const tab = await createTab(holder, ctx);
    const tabId = `tab_${randomBytes(12).toString("hex")}`;
    tabs.set(tabId, tab);
    try {
      guard(ctx);
      try {
        await tab.page.goto(url.href, { waitUntil: "domcontentloaded", timeout: left(ctx) });
      } catch (error) {
        guard(ctx);
        if (session?.blocked.has(tab.targetId)) throw blockedUrl();
        if (/Download is starting/.test(error.message)) throw pageFailed("AI 浏览器不下载文件。");
        if (error.name === "TimeoutError") throw timedOut();
        throw pageFailed();
      }
      await tab.page.waitForLoadState("load", { timeout: Math.min(3000, left(ctx) / 2) }).catch(() => {});
      await requireAllowed(tabId, tab, ctx);
      tab.snapshot = await takeSnapshot(tab, ctx);
      await requireAllowed(tabId, tab, ctx);
      return pageResult(tabId, tab.snapshot, 0);
    } catch (error) {
      await closeTab(tabId);
      throw error;
    }
  },

  async read({ holder, params, ctx }) {
    const action = params.action ?? "none";
    const offset = params.offset ?? 0;
    if (!["none", "scroll_down", "scroll_up", "top", "bottom", "back", "reload"].includes(action)
      || !Number.isSafeInteger(offset) || offset < 0 || (offset > 0 && action !== "none")) throw badRequest();
    const tab = ownTab(holder, params.tabId);
    ctx.targets.add(tab.targetId);
    await requireAllowed(params.tabId, tab, ctx);
    if (offset > 0) {
      if (!tab.snapshot) throw badRequest("请先从头读取页面。");
      return pageResult(params.tabId, tab.snapshot, offset);
    }
    tab.snapshot = null;
    session?.blocked.delete(tab.targetId);
    const { page } = tab;
    try {
      if (action === "back") {
        await page.goBack({ waitUntil: "domcontentloaded", timeout: left(ctx) });
        if (page.url() === "about:blank") {
          await page.goForward({ waitUntil: "domcontentloaded", timeout: left(ctx) });
          throw badRequest("没有可返回的上一页。");
        }
      } else if (action === "reload") {
        await page.reload({ waitUntil: "domcontentloaded", timeout: left(ctx) });
      } else if (action !== "none") {
        await page.evaluate((kind) => {
          const step = Math.round(window.innerHeight * 0.85);
          if (kind === "top") window.scrollTo(0, 0);
          else if (kind === "bottom") window.scrollTo(0, document.documentElement.scrollHeight);
          else window.scrollBy(0, kind === "scroll_down" ? step : -step);
        }, action);
        await sleep(300);
      }
    } catch (error) {
      guard(ctx);
      if (error instanceof ServiceError) throw error;
      if (session?.blocked.has(tab.targetId)) { await closeTab(params.tabId); throw blockedUrl(); }
      throw error.name === "TimeoutError" ? timedOut() : pageFailed();
    }
    guard(ctx);
    await requireAllowed(params.tabId, tab, ctx);
    tab.snapshot = await takeSnapshot(tab, ctx);
    await requireAllowed(params.tabId, tab, ctx);
    return pageResult(params.tabId, tab.snapshot, 0);
  },

  async screenshot({ holder, params, ctx }) {
    const tab = ownTab(holder, params.tabId);
    ctx.targets.add(tab.targetId);
    await requireAllowed(params.tabId, tab, ctx);
    return screenshot(params.tabId, tab, ctx);
  },
};

const OCCUPYING = new Set(["open", "read", "screenshot", "tabs", "act"]);

async function dispatch(request, ctx) {
  const { command, params, holder, operationId } = request;
  await expireOccupancy();
  if (session && !session.link.alive) forget(session);
  // `perform` needs the browser already held: it neither takes it over nor counts a step.
  const uses = OCCUPYING.has(command) || command === "perform";
  if ((uses || command === "show") && !await readEnabled()) throw switchedOff();
  guard(ctx); // a switch-off may have cleared the occupancy while we were reading
  if (OCCUPYING.has(command)) {
    occupancy.acquire(holder, operationId);
    occupancy.countStep(operationId);
  }
  lastActivity = Date.now();
  try {
    return await HANDLERS[command]({ holder, params, ctx });
  } finally {
    if (uses && occupancy.holder === holder) occupancy.touch();
    lastActivity = Date.now();
  }
}

let queue = Promise.resolve();
function enqueue(task) {
  const result = queue.then(task);
  queue = result.catch(() => {});
  return result;
}

const live = new Set(); // queued and running commands, for the switch-off

/** One command: 20 s from arrival including the queue, and nothing of it keeps running. */
function submit(request, deadline) {
  const ctx = { aborted: false, reason: null, epoch, deadline, targets: new Set(), started: false };
  let cancel, drop;
  ctx.cancelled = new Promise((resolve) => { cancel = resolve; });
  const dropped = new Promise((_resolve, reject) => { drop = reject; });
  ctx.abort = (reason) => {
    if (ctx.aborted) return;
    ctx.aborted = true;
    ctx.reason = reason;
    cancel();
    if (!ctx.started) drop(reason); // still queued: answer now
  };
  live.add(ctx);
  const timer = setTimeout(() => ctx.abort(timedOut()), Math.max(0, deadline - Date.now()));
  const turn = enqueue(() => execute(request, ctx));
  return Promise.race([turn, dropped]).finally(() => { clearTimeout(timer); live.delete(ctx); });
}

async function execute(request, ctx) {
  guard(ctx);
  ctx.started = true;
  const work = dispatch(request, ctx);
  const settled = work.then(() => true, () => true);
  await Promise.race([settled, ctx.cancelled]);
  if (!ctx.aborted) return work;
  for (const targetId of ctx.targets) {
    for (const [tabId, tab] of tabs) if (tab.targetId === targetId) tabs.delete(tabId);
    await closeTarget(targetId);
  }
  const off = ctx.epoch !== epoch;
  const stopped = await Promise.race([settled, sleep(off ? 1000 : 3000).then(() => false)]);
  if (!stopped && !off) void closeBrowser().catch(() => {});
  if (ctx.outcome) return ctx.outcome(); // the last step was already sent
  throw ctx.reason;
}

async function sweep() {
  await expireOccupancy();
  if (!session?.link.alive || occupancy.holder !== null || Date.now() - lastActivity < BROWSER_IDLE_MS) return;
  const userTabs = session.shown.size > 0 && pageTargets(session).some((info) => !session.ai.has(info.targetId)
    && (session.shown.has(info.targetId) || !/^(about:blank|chrome:\/\/newtab\/?)$/.test(info.url)));
  if (!userTabs) await closeBrowser();
}

// ---------------------------------------------------------------- HTTP

function verified(timestamp, signature, body) {
  if (!/^\d{1,12}$/.test(timestamp) || Math.abs(Date.now() / 1000 - Number(timestamp)) > 120) return false;
  if (!/^[0-9a-f]{64}$/i.test(signature)) return false;
  const expected = createHmac("sha256", SECRET).update(`${timestamp}\n`).update(body).digest();
  return timingSafeEqual(expected, Buffer.from(signature, "hex"));
}

function send(response, status, payload) {
  const raw = Buffer.from(JSON.stringify(payload));
  response.writeHead(status, { "content-type": "application/json; charset=utf-8", "content-length": raw.length });
  response.end(raw);
}

const readBody = (request) => new Promise((resolve, reject) => {
  const chunks = [];
  let size = 0;
  request.on("data", (chunk) => {
    size += chunk.length;
    if (size <= MAX_BODY) chunks.push(chunk);
  });
  request.on("end", () => (size > MAX_BODY ? reject(badRequest("请求内容过大。")) : resolve(Buffer.concat(chunks))));
  request.on("error", () => reject(badRequest()));
});

function parseRequest(body) {
  let data;
  try { data = JSON.parse(body.toString("utf8")); } catch { throw badRequest(); }
  const command = data?.command;
  if (!Object.hasOwn(HANDLERS, command)) throw badRequest("不支持的浏览器命令。");
  const params = data.params ?? {};
  if (typeof params !== "object" || Array.isArray(params)) throw badRequest();
  if (command === "set_enabled" && typeof params.enabled !== "boolean") throw badRequest();
  const id = (value) => typeof value === "string" && value.length > 0 && value.length <= 200;
  if ((OCCUPYING.has(command) || command === "perform" || command === "release") && !(id(data.holder) && id(data.operationId))) throw badRequest();
  if (command === "perform" && !(Object.keys(params).length === 2 && id(params.proposalId) && id(params.fingerprint))) throw badRequest();
  return { command, params, holder: data.holder, operationId: data.operationId };
}

async function handle(request, response) {
  const started = Date.now();
  let command = "unknown";
  try {
    const hosts = [`127.0.0.1:${PORT}`, `localhost:${PORT}`];
    if (request.headers.origin !== undefined || !hosts.includes(request.headers.host)) {
      throw fail("invalid_signature", 403, "请求来源不被接受。");
    }
    if (request.method === "GET" && request.url === "/health") {
      return send(response, 200, { ok: true, pid: process.pid, port: PORT, codeDigest });
    }
    if (request.method !== "POST" || request.url !== "/v1/browser") return send(response, 404, { ok: false, error: { code: "invalid_request", message: "接口不存在。" } });
    const body = await readBody(request);
    if (!verified(String(request.headers["x-teruisi-timestamp"] ?? ""), String(request.headers["x-teruisi-signature"] ?? ""), body)) {
      throw fail("invalid_signature", 403, "请求签名无效。");
    }
    const parsed = parseRequest(body);
    command = parsed.command;
    // status and the switch-off must not wait behind a running command.
    let result;
    if (command === "status") result = await status();
    else if (command === "set_enabled" && !parsed.params.enabled) result = await switchOff();
    else result = await submit(parsed, started + COMMAND_MS);
    send(response, 200, { ok: true, result });
    log(command, started, "ok");
  } catch (error) {
    const known = error instanceof ServiceError;
    const problem = known ? error : unavailable();
    send(response, problem.status, { ok: false, error: { code: problem.code, message: problem.message, ...problem.extra } });
    log(command, started, problem.code);
  }
}

/** Command name, duration and result code only: never addresses, titles or page text. */
function log(command, started, code) {
  console.log(JSON.stringify({ time: new Date().toISOString(), command, ms: Date.now() - started, code }));
}

async function main() {
  if (SECRET.length < 32) throw new Error("TERUISI_AI_BROWSER_SECRET must be set (>= 32 chars).");
  if (!DATA_DIR || !STATE_PATH) throw new Error("TERUISI_AI_BROWSER_DATA_DIR and TERUISI_AI_BROWSER_STATE are required.");
  await mkdir(DATA_DIR, { recursive: true, mode: 0o700 });
  await chmod(DATA_DIR, 0o700);
  // A crashed predecessor leaves a browser without interception: end it before any command.
  void enqueue(() => locked(async () => { for (const pid of await ownProcesses()) await killOwn(pid); })).catch(() => {});
  const server = createServer((request, response) => void handle(request, response));
  server.on("error", () => { console.error("AI browser service cannot listen on its port"); process.exit(1); });
  server.listen(PORT, "127.0.0.1", () => console.log(`AI browser service on 127.0.0.1:${PORT}`));
  setInterval(() => void enqueue(sweep).catch(() => {}), 15_000).unref();
  let stopping = false;
  const stop = () => {
    if (stopping) return;
    stopping = true;
    setTimeout(() => process.exit(1), 8000).unref();
    server.close();
    epoch += 1;
    for (const ctx of live) ctx.abort(switchedOff());
    closeBrowser().catch(() => {}).finally(() => process.exit(0));
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
  process.on("unhandledRejection", () => console.error("AI browser service: unhandled rejection"));
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
