import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, readdir, rm } from "node:fs/promises";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { terminalAlertReasons } from "../tools/n8n-hourly-retry-policy.mjs";
import { needsHumanMessage, needsHumanReasonKinds, needsHumanRuleNames, notifyNeedsHuman, withNeedsHumanAlert,
  type NeedsHumanTask } from "../tools/autoimport/needs-human-alert";
// Enter through the helper, matching the existing runner tests: the helper
// imports both the scheduler and runner, whose existing cycle needs this order.
import { TmallPipelineError } from "../tools/tmall-sycm-cookie-pipeline";
import { runTmallDailyAutoimportTask, type TmallDailyAutoimportTask, type ReportSourceEvent,
  type ReportFinalEvent, type ReportAbandonEvent } from "../tools/autoimport/tmall-daily-runner";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";

const now = () => new Date("2026-12-05T02:03:04Z");
const task: NeedsHumanTask = { ruleKey: "tmall-yijiu-daily", planDate: "2026-12-05", logicalRunId: "run-1", attemptId: "attempt-1" };
const human = { kind: "final", outcome: "needs_human", errorClass: "MANUAL_ACTION_CHALLENGE" };

async function stateDirectory(t: TestContext) {
  const parent = path.join(process.cwd(), ".runtime", "autoimport-alert-tests");
  await mkdir(parent, { recursive: true });
  const root = await mkdtemp(path.join(parent, "case-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}

test("all registered ruleKeys have Chinese names matching their real store registry", async () => {
  const rules = JSON.parse(await readFile("backend/workflow/autoimport_rules.json", "utf8")).rules as Array<{ ruleKey: string; accountKey: string }>;
  const stores = (await Promise.all(["config/jd-store-accounts.json", "config/tmall-store-accounts.json"].map(async file =>
    JSON.parse(await readFile(file, "utf8")).stores as Array<{ storeKey: string; shopName: string }>))).flat();
  assert.ok(rules.length >= 18);
  for (const rule of rules) {
    const store = stores.find(item => item.storeKey === rule.accountKey);
    assert.ok(store, rule.accountKey);
    assert.ok(Object.hasOwn(needsHumanRuleNames, rule.ruleKey), rule.ruleKey);
    assert.ok(needsHumanRuleNames[rule.ruleKey].includes(store.shopName), rule.ruleKey);
    assert.ok(needsHumanMessage({ ...task, ...rule }, human.errorClass, now()).includes(store.shopName));
  }
});

test("covers every current Tmall reason and logistics login throw code, plus collapsed JD causes", async () => {
  for (const [code] of terminalAlertReasons as Array<[string, string]>) {
    assert.ok(Object.hasOwn(needsHumanReasonKinds, code.toUpperCase()), code);
  }
  const logistics = await readFile("tools/jd-logistics-session.ts", "utf8");
  for (const match of logistics.matchAll(/"(LOGIN_[A-Z_]+)"/g)) {
    assert.ok(Object.hasOwn(needsHumanReasonKinds, `JD_LOGISTICS_${match[1]}`), match[1]);
  }
  for (const code of ["TERMINAL_MANUAL_ACTION", "JD_PROMOTION_LOGIN_MANUAL_ACTION", "JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION",
    "JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_MANUAL_ACTION", "JD_MARKET_LOGIN_MANUAL_ACTION", "JD_PRODUCTS_LOGIN_MANUAL_ACTION",
    "PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION", "STORE_REGISTRY_MISMATCH_MANUAL_ACTION", "PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION",
    "JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION", "LOGIN_GATE_MANUAL_ACTION"]) {
    assert.ok(Object.hasOwn(needsHumanReasonKinds, code), code);
  }
});

test("one alert per rule/date/attempt survives wrapper recreation; operator requeue may alert again", async t => {
  const stateRoot = await stateDirectory(t);
  const messages: string[] = [];
  const deps = { stateRoot, now, send: async (text: string) => { messages.push(text); } };
  await withNeedsHumanAlert(task, async () => {}, deps)(human);
  await withNeedsHumanAlert(task, async () => {}, deps)({ ...human, errorClass: "MANUAL_ACTION_LOCKED" });
  assert.equal(messages.length, 1);
  // Backend requeue retains rule/date/logicalRunId; the next claim creates an attempt.
  await withNeedsHumanAlert({ ...task, attemptId: "attempt-after-requeue" }, async () => {}, deps)(human);
  assert.equal(messages.length, 2);
  assert.equal((await readdir(stateRoot)).length, 2);
  const stateText = await readFile(path.join(stateRoot, (await readdir(stateRoot))[0]), "utf8");
  assert.ok(!stateText.includes("专卖店"));
});

test("concurrent helper workers reserve a single send; other dates and rules are independent", async t => {
  const stateRoot = await stateDirectory(t);
  let sends = 0;
  const deps = { stateRoot, send: async () => { sends += 1; } };
  await Promise.all(Array.from({ length: 8 }, () => notifyNeedsHuman(task, human, deps)));
  assert.equal(sends, 1);
  await notifyNeedsHuman({ ...task, planDate: "2026-12-06" }, human, deps);
  await notifyNeedsHuman({ ...task, ruleKey: "jd-products-equipment-daily" }, human, deps);
  assert.equal(sends, 3);
});

test("only accepted needs_human finals notify: no source/abandon/finished/ordinary failure or 23:00 exhaustion", async t => {
  const root = await stateDirectory(t);
  const stateRoot = path.join(root, "must-not-exist");
  let sends = 0;
  const report = withNeedsHumanAlert(task, async () => {}, { stateRoot, send: async () => { sends += 1; } });
  for (const event of [
    { ...human, kind: "source" }, { ...human, kind: "abandon" }, { ...human, outcome: "finished" },
    { kind: "final", outcome: "failed", errorClass: "SOURCE_NOT_READY" },
    { kind: "final", outcome: "failed", errorClass: "TMALL_DAILY_SOURCE_NOT_READY" },
    { ...human, outcome: "failed", retryExhausted: true, at: "23:00" },
  ]) await report(event);
  assert.equal(sends, 0);
  assert.deepEqual(await readdir(root), []);
  const stale = new Error("attempt_not_current");
  await assert.rejects(withNeedsHumanAlert(task, async () => { throw stale; }, {
    stateRoot, send: async () => { sends += 1; },
  })(human), error => error === stale);
  assert.equal(sends, 0);
  assert.deepEqual(await readdir(root), []);
});

test("send failure preserves accepted final and suppresses retry, including broken logging", async t => {
  const stateRoot = await stateDirectory(t);
  const accepted: unknown[] = [];
  const logs: string[] = [];
  let sends = 0;
  const deps = { stateRoot, send: async () => { sends += 1; throw new Error("sensitive-webhook-secret"); }, log: (text: string) => { logs.push(text); } };
  const report = withNeedsHumanAlert(task, async event => { accepted.push(event); }, deps);
  await report(human);
  await report(human);
  assert.equal(sends, 1);
  assert.deepEqual(accepted, [human, human]);
  assert.equal(logs.length, 1);
  assert.ok(!logs.join().includes("sensitive-webhook-secret"));
  await withNeedsHumanAlert<typeof human>({ ...task, attemptId: "requeued" }, async event => { accepted.push(event); }, {
    ...deps, log: () => { throw new Error("broken log"); },
  })(human);
  assert.equal(accepted.length, 3);
});

test("filesystem failure is logged without sending or failing the accepted task", async t => {
  const stateRoot = await stateDirectory(t);
  let sends = 0;
  const logs: string[] = [];
  await withNeedsHumanAlert(task, async () => {}, {
    stateRoot: path.join(stateRoot, "invalid\0path"), send: async () => { sends += 1; }, log: text => { logs.push(text); },
  })(human);
  assert.equal(sends, 0);
  assert.equal(logs.length, 1);
});

test("mock sender receives Shanghai task-table wording and generic unknowns without raw exception/identity text", async t => {
  const stateRoot = await stateDirectory(t);
  const messages: string[] = [];
  const deps = { stateRoot, now, send: async (text: string) => { messages.push(text); } };
  const exceptionText = "raw_exception_CUSTOMER_PRIVATE_DATA_webhook_secret";
  await notifyNeedsHuman(task, { ...human, rawError: exceptionText } as typeof human, deps);
  await notifyNeedsHuman({ ...task, ruleKey: "jd-promotion-cutmeat-daily" }, { ...human, errorClass: "JD_PROMOTION_LOGIN_MANUAL_ACTION" }, deps);
  await notifyNeedsHuman({ ...task, ruleKey: exceptionText }, { ...human, errorClass: exceptionText }, deps);
  assert.equal(messages.length, 3);
  assert.ok(messages[0].includes("天猫-志高亿玖专卖店"));
  assert.ok(messages[1].includes("志高切肉机旗舰店"));
  assert.ok(messages[2].includes("自动导入任务（未登记链路/店铺）"));
  assert.ok(messages[2].includes("本轮任务已暂停，需要人工核查"));
  for (const message of messages) {
    assert.ok(message.includes("上海时间：2026-12-05 10:03:04"));
    assert.ok(message.includes("处理后到 运行记录 点「重新排队」"));
    assert.ok(!message.includes(exceptionText));
    assert.doesNotMatch(message, /n8n|execution|等下一轮定时|不要手动重跑/iu);
  }
  assert.ok(needsHumanMessage({ ...task, ruleKey: "__proto__" }, "constructor", now()).includes("未登记链路"));
});

test("real Tmall runner keeps its needs_human result when the mock sender throws; SOURCE_NOT_READY never sends", async t => {
  const stateRoot = await stateDirectory(t);
  const store = { storeKey: "tmall-yijiu", platform: "天猫", shopName: "天猫-志高亿玖专卖店", enabled: true,
    loginMode: "windows_dpapi_credentials", initialStartDate: "2026-07-28" } as TmallStore;
  const runnerTask: TmallDailyAutoimportTask = { ...task, chain: "tmall_daily", accountKey: store.storeKey,
    sources: ["product_daily", "promotion_daily"], completedSources: [] };
  let sends = 0;
  const events: (ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent)[] = [];
  const report = withNeedsHumanAlert<ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent>(runnerTask,
    async event => { events.push(event); }, { stateRoot, send: async () => { sends += 1; throw new Error("fake failure"); }, log: () => {} });
  const deps = {
    root: process.cwd(), store, report, heartbeat: async () => {},
    ensureSession: async () => ({ ok: true as const, status: "authenticated" as const, authentication: "existing_session" as const, storeKey: store.storeKey, shopName: store.shopName }),
    fetchCoverage: async () => ({ productDailyDates: [], promotionDates: [] }),
    closeBrowser: async () => ({ ok: true, status: "closed" }) as never,
  };
  const result = await runTmallDailyAutoimportTask(runnerTask, {
    ...deps, plan: async () => { throw new Error("shop_identity_mismatch：raw_exception_PRIVATE"); },
  });
  assert.equal(result.outcome, "needs_human");
  assert.equal(sends, 1);
  assert.equal((events.at(-1) as ReportFinalEvent).outcome, "needs_human");
  const failed = await runTmallDailyAutoimportTask(runnerTask, {
    ...deps, plan: async () => { throw new TmallPipelineError("SOURCE_NOT_READY", "SOURCE_NOT_READY：NO_DATA_ROWS"); },
  });
  assert.equal(failed.outcome, "failed");
  assert.equal((events.at(-1) as ReportFinalEvent).outcome, "failed");
  assert.equal(sends, 1);
});
