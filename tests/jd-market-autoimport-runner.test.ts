import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import type { JdStore } from "../lib/jd/store-registry";
import { JdLoginGateError } from "../tools/jd-saved-login";
import {
  AttemptNotCurrent,
  browserLevelFailure,
  categoryKeyToSource,
  categorySourceMap,
  errorCode,
  jdMarketAutoimportAccountKeyHeader,
  jdMarketAutoimportAttemptIdHeader,
  jdMarketAutoimportChainHeader,
  jdMarketAutoimportCompletedSourcesHeader,
  jdMarketAutoimportLogicalRunIdHeader,
  jdMarketAutoimportPlanDateHeader,
  jdMarketAutoimportRuleKeyHeader,
  jdMarketAutoimportSourcesHeader,
  parseJdMarketAutoimportTaskHeaders,
  runJdMarketAutoimportTask,
  runOneCategory,
  extraScopeErrorClass,
  sessionNeedsHuman,
  type CategoryOutcome,
  type JdMarketAutoimportTask,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
  type RunnerSession,
} from "../tools/autoimport/jd-market-runner";
import { JdMarketScopeUnavailableError, type JdMarketDailyConfig } from "../tools/jd-market-ranking-daily";

const realConfig = JSON.parse(
  await readFile(new URL("../config/jd-market-ranking-daily.json", import.meta.url), "utf8"),
) as JdMarketDailyConfig;

const expectedSourceOrder = [
  "commercial_water_purifier",
  "commercial_water_boiler_milk_foamer",
  "commercial_cooking_machine",
  "commercial_meat_cutter",
  "commercial_vegetable_cutter",
  "commercial_dishwasher",
  "commercial_grinder_pulverizer",
];

function store(overrides: Partial<JdStore> = {}): JdStore {
  return {
    storeKey: "jd-cuizhiwang-dengweizhang",
    accountLabel: "志高崔志旺-邓伟章",
    platform: "京东",
    shopName: "志高商用洗碗机旗舰店",
    shopId: "711743",
    enabled: true,
    browser: {
      executablePath: "unused/chromium.exe",
      userDataDir: "unused/user-data",
      profileName: "Profile 3",
      profileDir: "unused/user-data/Profile 3",
      debugPort: 9227,
      downloadDir: "unused/downloads",
    },
    ...overrides,
  } as JdStore;
}

function task(overrides: Partial<JdMarketAutoimportTask> = {}): JdMarketAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-market-ranking-daily",
    chain: "jd_market",
    accountKey: "jd-cuizhiwang-dengweizhang",
    planDate: "2026-12-04",
    sources: [...expectedSourceOrder],
    completedSources: [],
    ...overrides,
  };
}

type RecordedEvent = ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent;

type Harness = {
  events: RecordedEvent[];
  report: (event: RecordedEvent) => Promise<void>;
  heartbeat: () => Promise<void>;
  heartbeatCount: () => number;
};

function harness(): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  const report = async (event: RecordedEvent) => { events.push(event); };
  const heartbeat = async () => { heartbeatCount += 1; };
  return { events, report, heartbeat, heartbeatCount: () => heartbeatCount };
}

/** A `RunnerSession` fake that never touches Playwright/Chromium: it builds
 * each category's outcome from a caller-supplied table, calling the real
 * `heartbeat` once per category (so AttemptNotCurrent-from-heartbeat tests
 * still exercise the real propagation path) without opening any page. */
function fakeSession(outcomeFor: (source: string) => CategoryOutcome, options: { haltAfter?: string } = {}): RunnerSession {
  return async (input) => {
    const outcomesBySource = new Map<string, CategoryOutcome>();
    let haltReason: { kind: "human" | "browser"; errorClass: string } | undefined;
    for (const item of input.work) {
      if (haltReason) break;
      if (item.missingDates.length === 0) { outcomesBySource.set(item.source, { status: "imported", stage: "no_gap", rowCount: 0 }); continue; }
      await input.heartbeat(); // Propagates AttemptNotCurrent exactly like the real session would.
      const outcome = outcomeFor(item.source);
      outcomesBySource.set(item.source, outcome);
      if (options.haltAfter === item.source) haltReason = { kind: "human", errorClass: "JD_MARKET_LOGIN_MANUAL_ACTION" };
    }
    return { outcomesBySource, haltReason };
  };
}

function requestWithCoverage(missingBySource: Map<string, string[]>, config: JdMarketDailyConfig) {
  const bySystemCategory = new Map(config.categories.map((category) => [category.systemCategory, categoryKeyToSource(category.key)]));
  const request: typeof fetch = async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/market/daily-coverage") {
      const systemCategory = url.searchParams.get("category")!;
      const source = bySystemCategory.get(systemCategory)!;
      return Response.json({ ok: true, presentDates: [], missingDates: missingBySource.get(source) ?? [], cutoffDate: null, rowCounts: {} });
    }
    throw new Error(`unexpected fetch ${url}`);
  };
  return request;
}

test("京东市场榜单自动导入：类目键到来源键的映射与配置一一对应", () => {
  const map = categorySourceMap(realConfig);
  assert.equal(map.size, 7);
  assert.deepEqual([...map.keys()], expectedSourceOrder);
  assert.deepEqual(realConfig.categories.map((category) => categoryKeyToSource(category.key)), expectedSourceOrder);
  for (const category of realConfig.categories) {
    assert.equal(map.get(categoryKeyToSource(category.key)), category);
  }
});

test("京东市场榜单自动导入：映射键不是一一对应时拒绝加载", () => {
  const broken: JdMarketDailyConfig = {
    ...realConfig,
    categories: [
      { ...realConfig.categories[0]!, key: "duplicate-key" },
      { ...realConfig.categories[1]!, key: "duplicate_key" }, // collides with the first after hyphen->underscore mapping.
    ],
  };
  assert.throws(() => categorySourceMap(broken), /一一对应/);
});

test("京东市场榜单自动导入：header 解析只接受受控来源且 completedSources 与 sources 不重叠", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [jdMarketAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jdMarketAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jdMarketAutoimportRuleKeyHeader]: "jd-market-ranking-daily",
    [jdMarketAutoimportChainHeader]: "jd_market",
    [jdMarketAutoimportAccountKeyHeader]: "jd-cuizhiwang-dengweizhang",
    [jdMarketAutoimportPlanDateHeader]: "2026-12-04",
    [jdMarketAutoimportSourcesHeader]: "commercial_water_purifier,commercial_cooking_machine",
    [jdMarketAutoimportCompletedSourcesHeader]: "commercial_meat_cutter",
  };
  const parsed = parseJdMarketAutoimportTaskHeaders(headers, expectedSourceOrder);
  assert.ok(parsed);
  assert.deepEqual(parsed?.sources, ["commercial_water_purifier", "commercial_cooking_machine"]);
  assert.deepEqual(parsed?.completedSources, ["commercial_meat_cutter"]);
  assert.equal(parseJdMarketAutoimportTaskHeaders({ ...headers, [jdMarketAutoimportSourcesHeader]: "not_a_real_source" }, expectedSourceOrder), null);
  assert.equal(parseJdMarketAutoimportTaskHeaders({ ...headers, [jdMarketAutoimportChainHeader]: "jd_logistics" }, expectedSourceOrder), null);
  assert.equal(parseJdMarketAutoimportTaskHeaders({ ...headers, [jdMarketAutoimportCompletedSourcesHeader]: "commercial_water_purifier" }, expectedSourceOrder), null);
  assert.equal(parseJdMarketAutoimportTaskHeaders({ ...headers, [jdMarketAutoimportLogicalRunIdHeader]: undefined }, expectedSourceOrder), null);
});

test("京东市场榜单自动导入：全部类目无缺口时直接完成，不启动浏览器", async () => {
  const h = harness();
  const missing = new Map<string, string[]>();
  let sessionCalled = false;
  const result = await runJdMarketAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig),
    report: h.report, heartbeat: h.heartbeat,
    session: async () => { sessionCalled = true; return { outcomesBySource: new Map() }; },
  });
  assert.equal(sessionCalled, false); // No-gap short-circuit skips the session entirely.
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 7);
  assert.ok(sourceEvents.every((event) => event.status === "duplicate" && event.stage === "no_gap"));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "finished");
  assert.equal(h.heartbeatCount(), 0);
});

test("京东市场榜单自动导入：部分类目有缺口时只为有缺口的类目调用会话，其余报 duplicate/no_gap", async () => {
  const h = harness();
  const targetSource = expectedSourceOrder[0]!;
  const missing = new Map<string, string[]>([[targetSource, ["2026-12-01"]]]);
  let seenSources: string[] = [];
  const result = await runJdMarketAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig),
    report: h.report, heartbeat: h.heartbeat,
    session: async (input) => {
      seenSources = input.work.map((item) => item.source);
      const outcomesBySource = new Map<string, CategoryOutcome>();
      for (const item of input.work) {
        outcomesBySource.set(item.source, item.missingDates.length === 0
          ? { status: "imported", stage: "no_gap", rowCount: 0 }
          : { status: "imported", stage: "2026-12-01", rowCount: 1, batchId: "batch-1" });
      }
      return { outcomesBySource };
    },
  });
  assert.deepEqual(seenSources, expectedSourceOrder); // Every source still passed to the session (it decides per-category what to skip).
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 7);
  const targetEvent = sourceEvents.find((event) => event.source === targetSource);
  assert.equal(targetEvent?.status, "imported");
  assert.equal(targetEvent?.batchId, "batch-1");
  for (const event of sourceEvents.filter((candidate) => candidate.source !== targetSource)) {
    assert.equal(event.status, "duplicate");
    assert.equal(event.stage, "no_gap");
  }
});

test("京东市场榜单自动导入：会话级需人工时未尝试的来源不报，final needs_human", async () => {
  const h = harness();
  const missing = new Map<string, string[]>(expectedSourceOrder.map((source) => [source, ["2026-12-01"]]));
  const haltAt = expectedSourceOrder[2]!;
  const session = fakeSession((source) => source === haltAt
    ? { status: "failed", stage: "select_category", errorClass: "JD_MARKET_LOGIN_MANUAL_ACTION", rowCount: 0 }
    : { status: "imported", stage: "2026-12-01", rowCount: 1 }, { haltAfter: haltAt });
  const result = await runJdMarketAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig),
    report: h.report, heartbeat: h.heartbeat,
    session,
  });
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "JD_MARKET_LOGIN_MANUAL_ACTION");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  const haltIndex = expectedSourceOrder.indexOf(haltAt);
  // Every source up to and including haltAt was attempted and reported; nothing after it was.
  assert.deepEqual(sourceEvents.map((event) => event.source), expectedSourceOrder.slice(0, haltIndex + 1));
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "needs_human");
});

test("京东市场榜单自动导入：单个类目失败不影响其余类目，final 部分成功仍 finished", async () => {
  const h = harness();
  const missing = new Map<string, string[]>(expectedSourceOrder.map((source) => [source, ["2026-12-01"]]));
  const failingSource = expectedSourceOrder[1]!;
  const session = fakeSession((source) => source === failingSource
    ? { status: "failed", stage: "2026-12-01", errorClass: "JD_MARKET_AUTOIMPORT_FAILED", rowCount: 0 }
    : { status: "imported", stage: "2026-12-01", rowCount: 1 });
  const result = await runJdMarketAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig),
    report: h.report, heartbeat: h.heartbeat,
    session,
  });
  assert.equal(result.outcome, "finished");
  assert.deepEqual(result.failedSources, [failingSource]);
  assert.equal(result.importedSources.length, 6);
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 7);
  assert.equal(sourceEvents.find((event) => event.source === failingSource)?.status, "failed");
});

test("京东市场榜单自动导入：Chromium 锁忙且本次尚未报告任何来源时 abandon lock_busy", async () => {
  const h = harness();
  const missing = new Map<string, string[]>([[expectedSourceOrder[0]!, ["2026-12-01"]]]);
  const result = await runJdMarketAutoimportTask(task({ sources: [expectedSourceOrder[0]!] }), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig),
    report: h.report, heartbeat: h.heartbeat,
    session: async () => { throw new Error("吉客云已有任务正在执行：另一工作流持有 Chromium 所有权锁"); },
  });
  assert.deepEqual(result, { outcome: "abandoned", reason: "lock_busy" });
  const abandonEvents = h.events.filter((event): event is ReportAbandonEvent => event.kind === "abandon");
  assert.equal(abandonEvents.length, 1);
  assert.equal(abandonEvents[0]?.reason, "lock_busy");
  assert.equal(h.events.some((event) => event.kind === "final"), false);
});

test("京东市场榜单自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  const missing = new Map<string, string[]>([[expectedSourceOrder[0]!, ["2026-12-01"]]]);
  await assert.rejects(
    () => runJdMarketAutoimportTask(task({ sources: [expectedSourceOrder[0]!] }), {
      root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
      request: requestWithCoverage(missing, realConfig),
      report: h.report,
      heartbeat: async () => { throw new AttemptNotCurrent(); },
      session: fakeSession(() => { throw new Error("不应到达，heartbeat 应先抛出"); }),
    }),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

// 反审 应修2 (2026-12-04): sessionNeedsHuman must only recognize a real
// JdLoginGateError or one of the specific session-level message phrases --
// never a bare "店铺身份"/"登录" substring, which would wrongly catch an
// ordinary page/navigation failure or a not-yet-rendered identity link.
test("京东市场榜单自动导入：sessionNeedsHuman 识别 JdLoginGateError 与具体会话级短语", () => {
  assert.equal(sessionNeedsHuman(new JdLoginGateError("waiting_login：志高商用洗碗机旗舰店 出现验证码或安全验证，需要人工处理", "challenge_present")), true);
  assert.equal(sessionNeedsHuman(new Error("京东新版行业榜单登录身份不一致：预期...")), true);
  assert.equal(sessionNeedsHuman(new Error("京东商智店铺身份不一致：预期 志高商用洗碗机旗舰店（711743），实际 其他店（999999）。")), true);
});

test("京东市场榜单自动导入：sessionNeedsHuman 不把普通导航/链接未渲染失败误判为需人工", () => {
  assert.equal(sessionNeedsHuman(new Error("京东商品榜单登录后目标页面导航失败：HTTP 502")), false);
  assert.equal(sessionNeedsHuman(new Error("京东商品榜单登录后未回到唯一受控榜单地址。")), false);
  assert.equal(sessionNeedsHuman(new Error("京东商智店铺身份链接应唯一可见，实际识别 0 个。")), false);
});

// 反审 应修5: browserLevelFailure must match Playwright's real wording.
test("京东市场榜单自动导入：browserLevelFailure 匹配 Playwright 真实报错文本", () => {
  assert.equal(browserLevelFailure(new Error("Target page, context or browser has been closed")), true);
  assert.equal(browserLevelFailure(new Error("Browser has disconnected (pid=1234)")), true);
  assert.equal(browserLevelFailure(new Error("Target crashed")), true);
  assert.equal(browserLevelFailure(new Error("京东新版行业榜单目标日期查询后仍在加载")), false);
});

// 反审 应修6: errorCode subdivides the ordinary-failure codes the legacy
// n8n path's own throw sites already distinguish.
test("京东市场榜单自动导入：errorCode 细分日期未开放、暂无数据、超时、契约变化", () => {
  assert.equal(errorCode(new Error("京东新版行业榜单日期 2026-12-01 尚未开放")), "JD_MARKET_DATE_NOT_OPEN");
  assert.equal(errorCode(new Error("京东新版行业榜单 2026-12-01 的 SKU 查询结果暂无数据")), "JD_MARKET_NO_DATA");
  assert.equal(errorCode(new Error("下载请求超时")), "JD_MARKET_DOWNLOAD_TIMEOUT");
  assert.equal(errorCode(new Error("京东商品榜单下拉控件真实触发层不唯一或契约已变化")), "JD_MARKET_PAGE_CONTRACT_CHANGED");
  assert.equal(errorCode(new Error("某个从未见过的报错文本")), "JD_MARKET_AUTOIMPORT_FAILED");
  assert.equal(errorCode(new Error("JD_MARKET_SOME_SPECIFIC_CODE")), "JD_MARKET_SOME_SPECIFIC_CODE");
});

// 反审 阻断1: the real session must install the native-download request
// capture before it ever navigates, the same order the legacy n8n path
// uses (tools/jd-market-ranking-daily.ts's runJdMarketDailyPlan) -- without
// this, downloadRankingWorkbook's own read of the captured request always
// misses and every real download throws "未捕获到...原生下载请求". Verified
// at the source-text level (same technique tests/jd-market-ranking-daily.
// test.ts's own "follows the new seven UI steps" test uses), since exercising
// this against a live Chromium session is out of scope for a unit test.
test("京东市场榜单自动导入：默认会话在首次导航前调用 installRequestCapture（与旧路径顺序一致）", async () => {
  const runner = await readFile(new URL("../tools/autoimport/jd-market-runner.ts", import.meta.url), "utf8");
  const sessionBody = runner.slice(runner.indexOf("async function defaultJdMarketSession"), runner.indexOf("async function runOneCategory"));
  assert.match(sessionBody, /installRequestCapture\(page\)/);
  const captureIndex = sessionBody.indexOf("installRequestCapture(page)");
  const firstGotoIndex = sessionBody.indexOf("page.goto(jdMarketRankingPageUrl");
  assert.ok(captureIndex >= 0 && firstGotoIndex >= 0 && captureIndex < firstGotoIndex,
    "installRequestCapture must run before the first page.goto, matching the legacy n8n path's own order");
});

// Found on the live page 2026-12-20: it keeps the previous category's date, so the wanted day's answer
// arrives while the category is being chosen. A window opened later loses six of seven categories.
test("the image window opens before the category is chosen", async () => {
  const runner = await readFile(new URL("../tools/autoimport/jd-market-runner.ts", import.meta.url), "utf8");
  const body = runner.slice(runner.indexOf("async function runOneCategory"));
  assert.equal(body.match(/const since = Date\.now\(\);/g)?.length, 1);
  assert.ok(body.indexOf("const since = Date.now();") < body.indexOf("await selectRankingIdentity("));
});

// 2026-12-24: the new 自营 step failed on every category and took POP down with it.
async function runScopes(missing: { pop: string[]; self: string[] }, select: (scope: string) => unknown) {
  const category = realConfig.categories[0]!;
  const tried: string[] = [];
  const result = await runOneCategory({} as never, {
    source: expectedSourceOrder[0]!, category, missingDates: [...missing.pop, ...missing.self],
    scopeWorks: (["pop", "self"] as const).map((scope) => ({ scope, startDate: "2026-12-01", missingDates: missing[scope] })),
  }, {
    store: store(), config: realConfig, baseUrl: "http://127.0.0.1:3000", runDirectory: "/nonexistent", work: [], endDate: "2026-12-23",
    heartbeat: async () => {}, log: () => {}, identify: (async () => {}) as never,
    select: (async (_page: unknown, _category: unknown, scope: string) => { tried.push(scope); return select(scope); }) as never,
    request: async (input) => Response.json({ missingDates: missing[new URL(String(input)).searchParams.get("scope") as "pop" | "self"] }),
  }, undefined);
  return { ...result, tried };
}

test("京东市场榜单自动导入：账号没有自营选项时跳过自营，不影响该类目", async () => {
  const result = await runScopes({ pop: [], self: ["2026-12-23"] }, () => { throw new JdMarketScopeUnavailableError("自营"); });
  assert.deepEqual(result.tried, ["self"]);
  assert.equal(result.outcome.status, "imported");
  assert.equal(result.outcome.stage, "no_gap");
  assert.equal(result.outcome.errorClass, undefined);
  assert.match(result.outcome.notes?.[0] ?? "", /自营/);
  assert.equal(result.haltReason, undefined);
});

test("京东市场榜单自动导入：自营真实出错只留提醒，类目不算失败", async () => {
  const result = await runScopes({ pop: [], self: ["2026-12-23"] }, () => { throw new Error("京东新版行业榜单经营模式下拉不唯一"); });
  assert.equal(result.outcome.status, "imported");
  assert.equal(result.outcome.errorClass, extraScopeErrorClass);
});

test("京东市场榜单自动导入：POP 出错时类目仍算失败，并留下具体原因", async () => {
  const result = await runScopes({ pop: ["2026-12-23"], self: ["2026-12-23"] }, (scope) => {
    throw scope === "pop" ? new Error("京东商品榜单筛选未生效：POP") : new JdMarketScopeUnavailableError("自营");
  });
  assert.deepEqual(result.tried, ["pop", "self"]);
  assert.equal(result.outcome.status, "failed");
  assert.equal(result.outcome.errorClass, "JD_MARKET_PAGE_CONTRACT_CHANGED");
  assert.match(result.outcome.notes?.[0] ?? "", /^select_category_pop: .*POP/);
});

test("京东市场榜单自动导入：自营遇到登录问题仍需人工", async () => {
  const result = await runScopes({ pop: [], self: ["2026-12-23"] }, () => { throw new Error("页面要求安全验证"); });
  assert.equal(result.haltReason?.kind, "human");
  assert.equal(result.outcome.status, "failed");
});

test("京东市场榜单自动导入：具体原因随结果返回，才能进辅助服务日志", async () => {
  const h = harness();
  const missing = new Map<string, string[]>(expectedSourceOrder.map((source) => [source, ["2026-12-01"]]));
  const result = await runJdMarketAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-04T03:00:00+08:00"), store: store(), config: realConfig,
    request: requestWithCoverage(missing, realConfig), report: h.report, heartbeat: h.heartbeat,
    session: fakeSession(() => ({ status: "failed", stage: "select_category_pop", errorClass: "X", rowCount: 0, notes: ["select_category_pop: 原因"] })),
  });
  assert.deepEqual((result as { notes?: Record<string, string[]> }).notes?.[expectedSourceOrder[0]!], ["select_category_pop: 原因"]);
});
