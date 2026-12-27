import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import type { Page } from "playwright-core";

// Loaded first: the runner and the pipeline import each other, and the helper enters through the pipeline.
import "../tools/tmall-sycm-cookie-pipeline";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { classifyTmallDailyFailure } from "../tools/autoimport/tmall-daily-runner";
import { createTmallLoginAssistTick, requestTmallLoginAssist, withTmallLoginAssist } from "../tools/autoimport/tmall-login-assist";
import { buildTaskQueueAlert } from "../tools/needs-human-alert-mac.mjs";
import { isTmallLoginChallengeText, waitForTmallSellerBusinessUrl, waitForTmallSellerSurface } from "../tools/tmall-product-master-export";
import { tmallLoginWindowOpenCode } from "../tools/tmall-login-window";
import { renewTmallSellerSession } from "../tools/tmall-session-renewal";
import { tmallAlimamaSliderFailureMessage, tmallSliderFailureMessage, tmallSliderUnconfirmedMessage, type TmallSliderOptions, type TmallSliderResult } from "../tools/tmall-slider-assist";
import { describeTmallLoginRefusal, observeTmallSession, readTmallSessionState, tmallRefusalMessage, tmallSessionRenewalDue } from "../tools/tmall-session-state";

const store = { storeKey: "tmall-lili", shopName: "天猫-志高丽力专卖店", loginMode: "macos_workflow_vault", browser: { debugPort: 9411 } } as unknown as TmallStore;
const at = (hours: number) => new Date(Date.parse("2026-12-19T03:10:00Z") + hours * 3_600_000); // 11:10 Beijing
const seller = "https://myseller.taobao.com/home.htm/QnworkbenchHome/", login = "https://loginmyseller.taobao.com/";
async function withRoot(run: (root: string) => Promise<void>) {
  const root = await mkdtemp(path.join(os.tmpdir(), "tmall-login-"));
  try { await run(root); } finally { await rm(root, { recursive: true, force: true }); }
}
const refusingPage = (text: string, url = login) => ({ url: () => url, goto: async () => null, frames: () => [{ evaluate: async () => text }] }) as unknown as Page;

test("a slow list inside Qianniu reloads once and stays retryable; leaving Qianniu still needs a person", async () => {
  let reloads = 0;
  const waits: string[] = [];
  const wait = (failures: number) => async (_ms: number, _probe: () => Promise<boolean>, message: string) => { waits.push(message); if (waits.length <= failures) throw new Error(message); };
  const page = (url: string) => ({ url: () => url, reload: async () => { reloads++; return null; } });
  await waitForTmallSellerSurface(page(seller), async () => false, wait(1));
  assert.equal(reloads, 1);
  waits.length = 0;
  const slow = await waitForTmallSellerSurface(page(seller), async () => false, wait(2)).then(() => null, error => error);
  assert.equal(classifyTmallDailyFailure(slow, "PRODUCT_MASTER").needsHuman, false);
  waits.length = 0; reloads = 0;
  const away = await waitForTmallSellerSurface(page("https://login.taobao.com/x"), async () => false, wait(2)).then(() => null, error => error);
  assert.equal(classifyTmallDailyFailure(away).needsHuman, true);
  assert.equal(reloads, 0);
});

test("seller login recognises the full-slider wording as a challenge surface", () => {
  for (const text of ["请按住滑块，拖动到最右边", "向右滑动验证", "请完成安全验证", "动态验证码"]) {
    assert.equal(isTmallLoginChallengeText(text), true, text);
  }
  assert.equal(isTmallLoginChallengeText("出售中 商品管理"), false);
});

test("a passed slider only counts once the seller origin is reached", async () => {
  let url = login;
  const waits: number[] = [];
  assert.equal(await waitForTmallSellerBusinessUrl({ url: () => url }, 1_000, async (milliseconds) => { waits.push(milliseconds); url = seller; }), true);
  assert.deepEqual(waits, [500]);
  assert.equal(await waitForTmallSellerBusinessUrl({ url: () => login }, 0), false);
});

test("only an explicit wrong password asks for a new one; the page's own words are kept without digits", async () => withRoot(async root => {
  const rejected = new Error("waiting_login：目标站点提示账号或密码错误（needs_human:credential_rejected）");
  const wrong = await describeTmallLoginRefusal(root, store.storeKey, refusingPage("密码登录\n账号名或登录密码不正确\n忘记密码"), rejected);
  assert.equal(classifyTmallDailyFailure(wrong).errorClass, "MANUAL_ACTION_CREDENTIAL");
  assert.equal((await readTmallSessionState(root, store.storeKey))?.lastRefusal?.message, "账号名或登录密码不正确");
  const vague = await describeTmallLoginRefusal(root, store.storeKey, refusingPage("登录失败，请稍后再试 13800138000"), rejected);
  const classified = classifyTmallDailyFailure(vague);
  assert.deepEqual([classified.errorClass, classified.needsHuman], ["MANUAL_ACTION_LOGIN_PENDING", true]);
  assert.equal((await readTmallSessionState(root, store.storeKey))?.lastRefusal?.message, "登录失败，请稍后再试 ***********");
  assert.equal(tmallRefusalMessage(["扫码登录更便捷\n密码登录短信登录\n忘记密码忘记账号\n登录"]), null);
}));

test("a login of unknown start counts from when the previous one was last seen", async () => withRoot(async root => {
  await observeTmallSession(root, store.storeKey, "a", true, at(0));
  assert.equal(tmallSessionRenewalDue(await readTmallSessionState(root, store.storeKey), at(24)), false);
  await observeTmallSession(root, store.storeKey, "a", false, at(24));
  assert.equal(tmallSessionRenewalDue(await readTmallSessionState(root, store.storeKey), at(48)), true);
  await observeTmallSession(root, store.storeKey, "b", false, at(48)); // Signed in by hand at some point since.
  assert.equal((await readTmallSessionState(root, store.storeKey))?.loginAt, at(24).toISOString());
}));

test("one login is renewed once: the password is submitted a single time, refused or not", async () => withRoot(async root => {
  await observeTmallSession(root, store.storeKey, "a", true, at(0));
  let submits = 0, closes = 0, csg = "old", url = login;
  const page = { ...refusingPage("账号名或登录密码不正确"), url: () => url } as unknown as Page;
  const options = (signIn: () => Promise<never>) => ({ root, now: () => at(48), wait: async () => undefined, confirm: async () => undefined, signIn,
    closeBrowser: async () => { closes++; }, formVisible: async () => true,
    open: async () => ({ page, context: { cookies: async () => [{ name: "csg", value: csg }] } as never }) });
  const refuse = async () => { submits++; throw new Error("waiting_login：x（needs_human:credential_rejected）"); };
  const first = await renewTmallSellerSession(store, options(refuse));
  assert.equal(first.status, "needs_human");
  assert.equal((await renewTmallSellerSession(store, options(refuse))).status, "waiting"); // Asks the person again, never the password.
  assert.deepEqual([submits, closes], [1, 1]);
  await observeTmallSession(root, store.storeKey, "c", true, at(0));
  const renewed = await renewTmallSellerSession(store, options((async () => { submits++; csg = "cookie-value"; url = seller; }) as never));
  assert.equal(renewed.status, "renewed");
  const state = await readTmallSessionState(root, store.storeKey);
  assert.equal(state?.loginAt, at(48).toISOString());
  assert.equal(JSON.stringify(state).includes("cookie-value"), false);
  // A seller page opened by the login still in use is not a renewal.
  await observeTmallSession(root, store.storeKey, state!.session, true, at(0));
  const unchanged = await renewTmallSellerSession(store, options((async () => { submits++; }) as never));
  assert.equal(unchanged.status, "waiting");
  assert.equal((await readTmallSessionState(root, store.storeKey))?.loginAt, at(0).toISOString());
}));

test("a slider shown after the vault submits is solved once and renewal continues only after the seller page appears", async () => withRoot(async root => {
  await observeTmallSession(root, store.storeKey, "a", true, at(0));
  let submits = 0, closes = 0, confirms = 0, csg = "old", url = login;
  const page = { ...refusingPage("请按住滑块，拖动到最右边"), url: () => url } as unknown as Page;
  const challenge = new Error("waiting_login：检测到验证码、滑块或安全验证（needs_human:challenge_present）");
  const waits: Array<number | undefined> = [];
  const options = (solveSlider: (target: Page, options?: TmallSliderOptions) => Promise<TmallSliderResult>) => ({
    root, now: () => at(48), wait: async () => undefined,
    confirm: async () => { confirms++; },
    signIn: async () => { submits++; throw challenge; },
    solveSlider: async (target: Page, sliderOptions?: TmallSliderOptions) => { waits.push(sliderOptions?.waitS); return solveSlider(target, sliderOptions); },
    closeBrowser: async () => { closes++; },
    formVisible: async () => true,
    open: async () => ({ page, context: { cookies: async () => [{ name: "csg", value: csg }] } as never }),
  });
  const solved = await renewTmallSellerSession(store, options(async () => {
    url = seller;
    csg = "cookie-value";
    return { status: "solved", attempts: 1, detail: "ok" };
  }));
  assert.equal(solved.status, "renewed");
  assert.deepEqual([submits, closes, confirms], [1, 1, 1]);
  assert.deepEqual(waits, [2]); // only after the vault reported the challenge; never pre-dragged
  assert.equal((await readTmallSessionState(root, store.storeKey))?.loginAt, at(48).toISOString());
}));

test("a failed slider or a slider that passes without a seller page stops renewal for a person", async () => withRoot(async root => {
  await observeTmallSession(root, store.storeKey, "a", true, at(0));
  let submits = 0, closes = 0, confirms = 0;
  const page = { ...refusingPage("请按住滑块，拖动到最右边"), url: () => login } as unknown as Page;
  const challenge = new Error("waiting_login：检测到验证码、滑块或安全验证（needs_human:challenge_present）");
  const options = (solveSlider: (target: Page, options?: TmallSliderOptions) => Promise<TmallSliderResult>) => ({
    root, now: () => at(48), wait: async () => undefined, businessUrlWaitMs: 0,
    confirm: async () => { confirms++; },
    signIn: async () => { submits++; throw challenge; },
    solveSlider,
    closeBrowser: async () => { closes++; },
    formVisible: async () => true,
    open: async () => ({ page, context: { cookies: async () => [{ name: "csg", value: "old" }] } as never }),
  });
  const failed = await renewTmallSellerSession(store, options(async () => ({ status: "failed", attempts: 2, detail: "no" })));
  assert.equal(failed.status, "needs_human");
  assert.match(failed.status === "needs_human" ? String(failed.error) : "", /滑块验证未通过/);
  assert.deepEqual([submits, closes, confirms], [1, 1, 0]);
  if (failed.status === "needs_human") {
    const classified = classifyTmallDailyFailure(failed.error);
    assert.deepEqual([classified.errorClass, classified.needsHuman], ["MANUAL_ACTION_CHALLENGE", true]);
  }

  await observeTmallSession(root, store.storeKey, "b", true, at(0));
  const stuck = await renewTmallSellerSession(store, options(async () => ({ status: "solved", attempts: 1, detail: "ok" })));
  assert.equal(stuck.status, "needs_human");
  assert.match(stuck.status === "needs_human" ? String(stuck.error) : "", /已通过但登录尚未确认/);
  assert.deepEqual([submits, closes, confirms], [2, 2, 0]);
  if (stuck.status === "needs_human") {
    const classified = classifyTmallDailyFailure(stuck.error);
    assert.deepEqual([classified.errorClass, classified.needsHuman], ["MANUAL_ACTION_CHALLENGE", true]);
  }
}));

test("slider failure wording is classified as a challenge, not ordinary login pending", () => {
  for (const message of [
    tmallSliderFailureMessage("天猫-志高丽力专卖店"),
    tmallSliderUnconfirmedMessage("天猫-志高丽力专卖店"),
    tmallSliderFailureMessage(),
    tmallSliderUnconfirmedMessage(),
    tmallAlimamaSliderFailureMessage,
  ]) {
    const classified = classifyTmallDailyFailure(new Error(message));
    assert.deepEqual([classified.errorClass, classified.needsHuman], ["MANUAL_ACTION_CHALLENGE", true], message);
  }
});

function assist(root: string) {
  const world = { targets: null as null | Array<{ type: string; url: string }>, agent: "Chrome", running: false, session: null as string | null, signIn: [] as boolean[], opened: 0, closed: 0, requeued: [] as string[], now: at(0) };
  const tick = createTmallLoginAssistTick({ root, stores: [store], now: () => world.now,
    openWindow: async (_store, signIn) => { world.opened++; world.signIn.push(signIn); world.targets = [{ type: "page", url: login }]; },
    requeue: async id => { world.requeued.push(id); return "queued"; }, taskRunning: () => world.running,
    listTargets: async () => { if (!world.targets) throw new Error("closed"); return world.targets; },
    userAgent: async () => world.agent, readSession: async () => world.session, closeWindow: async () => { world.closed++; world.targets = null; } });
  const pass = async (seconds = 10) => { world.now = new Date(world.now.getTime() + seconds * 1_000); await tick(); };
  return { world, pass };
}
const task = { storeKey: store.storeKey, planDate: "2026-12-19", logicalRunId: "run-1", surface: "seller" as const, now: at(0) };

test("signing in closes the window and continues the task, at most twice", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  for (let round = 1; round <= 3; round++) {
    await requestTmallLoginAssist(root, task);
    await pass(); await pass(); await pass();
    assert.deepEqual([world.opened, world.closed], [round, round - 1]); // Waiting for the person, nothing closed yet.
    world.targets = [{ type: "page", url: seller }, { type: "page", url: login }];
    await pass(); await pass(); await pass();
    assert.equal(world.closed, round);
  }
  assert.deepEqual(world.requeued, ["run-1", "run-1"]);
}));

test("a window closed without signing in, a renewal and the end of the day never queue anything", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, task);
  await pass(); world.targets = null; await pass(); await pass();
  assert.deepEqual([world.opened, world.requeued.length], [1, 0]);
  await requestTmallLoginAssist(root, { ...task, logicalRunId: null });
  await pass(); world.targets = [{ type: "page", url: seller }]; await pass(20); await pass(); await pass();
  assert.deepEqual([world.opened, world.closed, world.requeued.length], [2, 1, 0]);
  await requestTmallLoginAssist(root, task);
  await pass(); world.now = new Date("2026-12-19T14:46:00Z"); await pass();
  assert.deepEqual([world.closed, world.requeued.length], [2, 0]);
}));

test("a renewal window counts as signed in only once the login itself is a new one", async () => withRoot(async root => {
  await observeTmallSession(root, store.storeKey, "old", true, at(-48));
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, { ...task, logicalRunId: null });
  await pass(); world.targets = [{ type: "page", url: seller }]; world.session = "old";
  await pass(20); await pass(); await pass(); // 2026-12-20: closed here as signed_in although nobody had signed in.
  assert.deepEqual([world.signIn, world.closed], [[true], 0]);
  world.session = "new"; await pass(); await pass();
  assert.equal(world.closed, 1);
  const state = await readTmallSessionState(root, store.storeKey);
  assert.deepEqual([state?.session, state?.loginAt], ["new", world.now.toISOString()]);
  // Nobody there: the window goes away before the hourly backfill, and a task that met it continues.
  await requestTmallLoginAssist(root, { ...task, logicalRunId: null, now: world.now });
  await pass(); await pass(44 * 60); assert.equal(world.closed, 1);
  await pass(60); assert.deepEqual([world.closed, world.requeued.length], [2, 0]);
}));

test("Alimama waits for the person to close the window; the task's own browser is never mistaken for it", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, { ...task, surface: "alimama" });
  world.targets = [{ type: "page", url: seller }]; world.agent = "HeadlessChrome";
  await pass(); assert.equal(world.opened, 0);
  world.targets = null; world.agent = "Chrome"; await pass();
  world.targets = [{ type: "page", url: seller }]; await pass(30); await pass();
  assert.equal(world.closed, 0);
  world.targets = null; await pass();
  assert.deepEqual(world.requeued, ["run-1"]);
}));

test("Chrome left running without any page counts as a closed window, but not while it starts", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, task);
  await pass(); world.targets = []; await pass(); // 2026-12-20: stayed "open" from 11:20 on.
  assert.equal(world.closed, 0);
  world.targets = [{ type: "page", url: login }]; await pass(); await pass(); // It was only starting.
  world.targets = [{ type: "service_worker", url: login }]; await pass();
  assert.equal(world.closed, 0);
  await pass(); await pass();
  assert.deepEqual([world.closed, world.opened, world.requeued.length], [1, 1, 0]);
  await requestTmallLoginAssist(root, { ...task, surface: "alimama" });
  await pass(); world.targets = []; await pass(20); await pass();
  assert.deepEqual([world.closed, world.requeued], [2, ["run-1"]]); // Closed before the task is queued again.
}));

test("a leftover Chrome without a window is replaced by a visible one", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, task);
  world.targets = []; await pass();
  assert.deepEqual([world.opened, world.closed], [0, 0]);
  await pass(); await pass();
  assert.deepEqual([world.opened, world.closed], [1, 1]);
}));

test("the window waits for the task's own cleanup, and the task's own browser is never closed", async () => withRoot(async root => {
  const { world, pass } = assist(root);
  await requestTmallLoginAssist(root, task);
  world.running = true; await pass(); assert.equal(world.opened, 0);
  world.running = false; await pass(); assert.equal(world.opened, 1);
  // Window closed and the task queued again by hand within one pass.
  world.agent = "HeadlessChrome"; world.targets = [{ type: "page", url: seller }];
  await pass(20); await pass(); await pass();
  assert.deepEqual([world.closed, world.requeued.length], [0, 0]);
}));

test("a task that met the open window is continued by that same window", async () => withRoot(async root => {
  const planDate = new Date(Date.now() + 8 * 3_600_000).toISOString().slice(0, 10);
  const stopped = (logicalRunId: string) => withTmallLoginAssist(root, { accountKey: store.storeKey, planDate, logicalRunId }, async () => undefined)(
    { kind: "final", outcome: "needs_human", errorClass: tmallLoginWindowOpenCode });
  const { world, pass } = assist(root);
  world.now = new Date(`${planDate}T11:10:00+08:00`);
  // A window opened for the early renewal (no task of its own) continues the task and keeps its own sign-in signal.
  await requestTmallLoginAssist(root, { ...task, planDate, logicalRunId: null });
  await pass(); await stopped("run-2"); await stopped("run-3");
  world.targets = [{ type: "page", url: seller }]; await pass(20); await pass();
  assert.deepEqual([world.opened, world.closed, world.requeued], [1, 1, ["run-2"]]);
  // A window a person opened: seen signed in, or at the end of the day, it is never closed for them.
  world.targets = [{ type: "page", url: seller }];
  await stopped("run-4"); await pass(20); await pass(); await pass();
  assert.deepEqual([world.opened, world.closed], [1, 1]);
  world.targets = null; await pass();
  assert.deepEqual(world.requeued, ["run-2", "run-4"]);
  world.targets = [{ type: "page", url: seller }];
  await stopped("run-5"); world.now = new Date(`${planDate}T22:46:00+08:00`); await pass(); await pass();
  assert.deepEqual([world.closed, world.requeued.length], [1, 2]);
}));

test("only sign-in problems open a window, and only after the backend accepted the report", async () => withRoot(async root => {
  const identity = { accountKey: store.storeKey, planDate: "2026-12-19", logicalRunId: "run-1" };
  const file = path.join(root, ".runtime", "tmall-login-assist", "tmall-lili.json");
  const exists = () => readFile(file, "utf8").then(JSON.parse, () => null);
  await withTmallLoginAssist(root, identity, async () => undefined)({ kind: "final", outcome: "needs_human", errorClass: "MANUAL_ACTION_LOCKED" });
  await assert.rejects(withTmallLoginAssist(root, identity, async () => { throw new Error("stale"); })({ kind: "final", outcome: "needs_human", errorClass: "MANUAL_ACTION_CHALLENGE" }));
  assert.equal(await exists(), null);
  const report = withTmallLoginAssist(root, identity, async () => undefined);
  await report({ kind: "source", source: "product_daily", status: "imported" });
  await report({ kind: "source", source: "promotion_daily", status: "failed" });
  await report({ kind: "final", outcome: "needs_human", errorClass: "MANUAL_ACTION_LOGIN_PENDING" });
  assert.equal((await exists()).surface, "alimama");
}));

test("the alert tells the person about the window for Tmall stores only", () => {
  const alert = (ruleKey: string, errorClass: string) => buildTaskQueueAlert(Buffer.from(JSON.stringify({ ruleKey, errorClass, planDate: "2026-12-19",
    logicalRunId: "11111111-1111-4111-8111-111111111111", attemptId: "22222222-2222-4222-8222-222222222222" })).toString("base64")).message as string;
  assert.match(alert("tmall-lili-daily", "MANUAL_ACTION_CHALLENGE"), /弹出该店铺的窗口[\s\S]*自动接着跑/);
  assert.match(alert("tmall-lili-daily", "TMALL_SESSION_RENEWAL_FAILED"), /今天的数据已导完[\s\S]*不需要重新排队/);
  assert.match(alert("tmall-lili-daily", tmallLoginWindowOpenCode), /窗口还开着[\s\S]*自动接着跑/);
  assert.match(alert("jackyun-daily", "MANUAL_ACTION_CHALLENGE"), /处理后到 运行记录 点「重新排队」/);
});

test("tmall daily pipeline no longer triggers early session renewal after task completion", async () => {
  const pipelineSource = await readFile(new URL("../tools/tmall-sycm-cookie-pipeline.ts", import.meta.url), "utf8");
  assert.equal(pipelineSource.includes("renewTmallSellerSession"), false);
  assert.equal(pipelineSource.includes("afterFinished"), false);
  assert.equal(pipelineSource.includes("tmallSessionRenewalFailedCode"), false);
});
