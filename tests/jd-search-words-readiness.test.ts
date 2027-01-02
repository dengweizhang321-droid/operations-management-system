import assert from "node:assert/strict";
import test from "node:test";

import { failureCode } from "../tools/autoimport/failure-reason";
import {
  runJdProductsAutoimportTask,
  type JdProductsAutoimportTask,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
} from "../tools/autoimport/jd-products-runner";
import {
  buildSearchWordsReplayHeaders,
  JDSZ_NOT_READY_MARKER,
  jdszInsightCapturePattern,
  jdszSearchWordsHeaderErrorCode,
  parseSearchWordsSceneResponse,
  tryCaptureJdszPostRequest,
  waitForSearchWordsReadyDates,
} from "../tools/jdsz-shop-insights-export";
import type { JdStore } from "../lib/jd/store-registry";

const stubStore: JdStore = {
  storeKey: "jd-yiyong-director",
  accountLabel: "志高亿用-总监",
  shopName: "志高商用设备旗舰店",
  shopId: "100001",
  platform: "京东",
  enabled: true,
  loginMode: "macos_workflow_vault",
  browser: {
    executablePath: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    userDataDir: "/tmp/unused",
    profileDir: "/tmp/unused/Default",
    profileName: "Default",
    debugPort: 9403,
    downloadDir: "/tmp/unused-dl",
  },
};

test("search_words 请求捕获：仅接受精确路径且带合法 JSON 对象体的 POST，不被非 POST/脏请求锁死", () => {
  const pattern = jdszInsightCapturePattern("search_words");
  assert.equal(pattern, "searchKeywordAnalysis/offlineKeywordRank/table.ajax");

  const captured: { headers: Record<string, string> | null; body: Record<string, unknown> | null } = {
    headers: null,
    body: null,
  };
  const makeReq = (url: string, method: string, postData: string | null, headers: Record<string, string> = {}) => ({
    url: () => url,
    method: () => method,
    postData: () => postData,
    headers: () => headers,
  });

  // 同后缀但非 searchKeywordAnalysis（如 rankLocation）不得误匹配
  assert.equal(
    tryCaptureJdszPostRequest(pattern, makeReq("https://szgateway.jd.com/api/squidajax/paasf/v1/rankLocation/offlineKeywordRank/table.ajax", "POST", '{"filters":{}}'), captured),
    false,
  );
  // 非 POST / 空体 / 非法 JSON / 非对象数组体均不得提前锁死 captured.headers
  const url = "https://szgateway.jd.com/api/squidajax/paasf/v1/searchKeywordAnalysis/offlineKeywordRank/table.ajax";
  assert.equal(tryCaptureJdszPostRequest(pattern, makeReq(url, "GET", null, { "user-mnp": "bad" }), captured), false);
  assert.equal(tryCaptureJdszPostRequest(pattern, makeReq(url, "POST", null, { "user-mnp": "empty" }), captured), false);
  assert.equal(tryCaptureJdszPostRequest(pattern, makeReq(url, "POST", "{bad-json", { "user-mnp": "bad" }), captured), false);
  assert.equal(tryCaptureJdszPostRequest(pattern, makeReq(url, "POST", "[1,2,3]", { "user-mnp": "arr" }), captured), false);
  assert.equal(captured.headers, null);
  assert.equal(captured.body, null);

  // 随后到达的真实 POST JSON 对象请求成功捕获
  assert.equal(
    tryCaptureJdszPostRequest(
      pattern,
      makeReq(url, "POST", JSON.stringify({ filters: { validEndDay: { value: "2026-12-31", operator: "eq" } } }), { "user-mnp": "ok", "p-pin": "pin-1" }),
      captured,
    ),
    true,
  );
  assert.equal(captured.headers?.["user-mnp"], "ok");
  assert.equal(captured.headers?.["p-pin"], "pin-1");
  assert.deepEqual(captured.body, { filters: { validEndDay: { value: "2026-12-31", operator: "eq" } } });

  // 已捕获后不再被后续请求覆盖
  assert.equal(
    tryCaptureJdszPostRequest(pattern, makeReq(url, "POST", JSON.stringify({ filters: {} }), { "user-mnp": "second" }), captured),
    false,
  );
  assert.equal(captured.headers?.["user-mnp"], "ok");
});

test("search_words 请求头保留 p-pin 与捕获头，不注入空字符串的签名头", () => {
  const withCaptured = buildSearchWordsReplayHeaders({
    "user-mnp": "mnp-val",
    "user-mup": "mup-val",
    uuid: "uuid-val",
    "p-pin": "pin-val",
    model: "customModel",
    cookie: "must-not-copy",
  });
  assert.equal(withCaptured["user-mnp"], "mnp-val");
  assert.equal(withCaptured["user-mup"], "mup-val");
  assert.equal(withCaptured.uuid, "uuid-val");
  assert.equal(withCaptured["p-pin"], "pin-val");
  assert.equal(withCaptured.model, "customModel");
  assert.equal(withCaptured.menucode, "searchKeywordAnalysis");
  assert.equal(withCaptured.resappkey, "sr-squid");
  assert.equal("cookie" in withCaptured, false);

  const withoutCaptured = buildSearchWordsReplayHeaders(null);
  assert.equal("user-mnp" in withoutCaptured, false);
  assert.equal("user-mup" in withoutCaptured, false);
  assert.equal("uuid" in withoutCaptured, false);
  assert.equal(withoutCaptured.model, "offlineKeywordRank");
});

test("search_words 等待初始请求捕获：延迟捕获、仅 headers 无 body 拒放行、超期未捕获、登录跳转与 validEndDay", async () => {
  // 1. 轮询第 3 次同时捕获到 headers 与 body，且 validEndDay 仅覆盖较早一天
  let ticks = 0;
  let capturedHeaders = false;
  let capturedBody: Record<string, unknown> | null = null;
  const partial = await waitForSearchWordsReadyDates({
    sortedDates: ["2026-12-31", "2027-01-01"],
    hasCapturedHeaders: () => capturedHeaders,
    getCapturedBody: () => capturedBody,
    getPageUrl: () => "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
    wait: async () => {
      ticks += 1;
      if (ticks === 3) {
        capturedHeaders = true;
        capturedBody = { filters: { validEndDay: { value: "2026-12-31", operator: "eq" } } };
      }
    },
    maxWaitMs: 5_000,
    pollIntervalMs: 500,
  });
  assert.deepEqual(partial, ["2026-12-31"]);
  assert.equal(ticks, 3);

  // 2. 只有 headers 没有 body 不能绕过等待与 validEndDay -> 超时报 CAPTURE_MISSING
  await assert.rejects(
    waitForSearchWordsReadyDates({
      sortedDates: ["2027-01-01"],
      hasCapturedHeaders: () => true,
      getCapturedBody: () => null,
      getPageUrl: () => "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
      wait: async () => undefined,
      maxWaitMs: 1_000,
      pollIntervalMs: 500,
    }),
    /^Error: JDSZ_SEARCH_WORDS_CAPTURE_MISSING$/,
  );

  // 3. 全部目标日期均晚于 validEndDay -> 抛 _NOT_READY
  await assert.rejects(
    waitForSearchWordsReadyDates({
      sortedDates: ["2027-01-01"],
      hasCapturedHeaders: () => true,
      getCapturedBody: () => ({ filters: { validEndDay: { value: "2026-12-31", operator: "eq" } } }),
      getPageUrl: () => "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
      wait: async () => undefined,
    }),
    (err: Error) => err.message === `JDSZ_SEARCH_WORDS${JDSZ_NOT_READY_MARKER}`,
  );

  // 4. 请求体不含 validEndDay 时保持全部目标日期
  const noValidEnd = await waitForSearchWordsReadyDates({
    sortedDates: ["2027-01-01"],
    hasCapturedHeaders: () => true,
    getCapturedBody: () => ({ filters: {} }),
    getPageUrl: () => "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
    wait: async () => undefined,
  });
  assert.deepEqual(noValidEnd, ["2027-01-01"]);

  // 5. 等满超时仍未捕获 -> 抛 CAPTURE_MISSING，且经 failureCode 保持合规大写码；pollIntervalMs <= 0 不死循环
  let waitCount = 0;
  const captureErr = await waitForSearchWordsReadyDates({
    sortedDates: ["2027-01-01"],
    hasCapturedHeaders: () => false,
    getCapturedBody: () => null,
    getPageUrl: () => "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
    wait: async () => { waitCount += 1; },
    maxWaitMs: 1_500,
    pollIntervalMs: 0,
  }).catch((e: unknown) => e);
  assert.equal(waitCount, 3);
  assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", captureErr), "JD_PRODUCTS_SEARCH_WORDS_CAPTURE_MISSING");

  // 6. 首轮前已在登录页 -> 0 次等待直接报 LOGIN_REQUIRED
  let immediateWaits = 0;
  await assert.rejects(
    waitForSearchWordsReadyDates({
      sortedDates: ["2027-01-01"],
      hasCapturedHeaders: () => false,
      getCapturedBody: () => null,
      getPageUrl: () => "https://passport.jd.com/new/login.aspx",
      wait: async () => { immediateWaits += 1; },
      maxWaitMs: 10_000,
      pollIntervalMs: 500,
    }),
    /JD_SHOP_INSIGHTS_LOGIN_REQUIRED/,
  );
  assert.equal(immediateWaits, 0);

  // 7. 等待期间页面延迟跳到登录页 -> 立即报 LOGIN_REQUIRED 不空等
  let loginWaits = 0;
  await assert.rejects(
    waitForSearchWordsReadyDates({
      sortedDates: ["2027-01-01"],
      hasCapturedHeaders: () => false,
      getCapturedBody: () => null,
      getPageUrl: () => (loginWaits >= 1 ? "https://passport.jd.com/new/login.aspx" : "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html"),
      wait: async () => { loginWaits += 1; },
      maxWaitMs: 10_000,
      pollIntervalMs: 500,
    }),
    /JD_SHOP_INSIGHTS_LOGIN_REQUIRED/,
  );
  assert.equal(loginWaits, 1);
});

test("search_words 响应 header.code 校验：正负整数、数字字符串、超大整数与非有限值均映射为合规失败码", () => {
  assert.equal(jdszSearchWordsHeaderErrorCode({ header: { code: 0 }, body: [] }), null);
  assert.equal(jdszSearchWordsHeaderErrorCode({ header: { code: "0" }, body: [] }), null);
  assert.equal(jdszSearchWordsHeaderErrorCode({ header: { code: "0000" }, body: [] }), null);
  assert.equal(jdszSearchWordsHeaderErrorCode({ header: { code: "" }, body: [] }), null);
  assert.equal(jdszSearchWordsHeaderErrorCode({ body: [] }), null);

  const negCode = jdszSearchWordsHeaderErrorCode({ header: { code: -407, message: "不安全的请求" }, body: [] });
  assert.equal(negCode, "JDSZ_SEARCH_WORDS_API_CODE_NEG_407");
  assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", new Error(negCode!)), "JD_PRODUCTS_SEARCH_WORDS_API_CODE_NEG_407");

  const strNeg = jdszSearchWordsHeaderErrorCode({ header: { code: "-1" } });
  assert.equal(strNeg, "JDSZ_SEARCH_WORDS_API_CODE_NEG_1");
  assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", new Error(strNeg!)), "JD_PRODUCTS_SEARCH_WORDS_API_CODE_NEG_1");

  const posCode = jdszSearchWordsHeaderErrorCode({ header: { code: 500 } });
  assert.equal(posCode, "JDSZ_SEARCH_WORDS_API_CODE_500");
  assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", new Error(posCode!)), "JD_PRODUCTS_SEARCH_WORDS_API_CODE_500");

  // 超大整数字符串、非有限值、非数字字符串、布尔值绝不退化为 UNCLASSIFIED
  for (const weird of ["1000000000000000000000", 1e25, Number.NaN, Number.POSITIVE_INFINITY, "AUTH_DENIED", false]) {
    const code = jdszSearchWordsHeaderErrorCode({ header: { code: weird } });
    assert.equal(code, "JDSZ_SEARCH_WORDS_API_ERROR");
    assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", new Error(code!)), "JD_PRODUCTS_SEARCH_WORDS_API_ERROR");
  }
});

test("parseSearchWordsSceneResponse 区分 HTTP 错、业务码错、空数组与正常解析", () => {
  assert.throws(
    () => parseSearchWordsSceneResponse({ status: 502, data: null }, "2027-01-01", "店外搜索"),
    /^Error: JDSZ_SEARCH_WORDS_HTTP_502$/,
  );
  assert.throws(
    () => parseSearchWordsSceneResponse({ status: 200, data: null }, "2027-01-01", "店外搜索"),
    /^Error: JDSZ_SEARCH_WORDS_HTTP_200$/,
  );
  assert.throws(
    () => parseSearchWordsSceneResponse({ status: 200, data: { header: { code: -407, message: "不安全的请求" }, body: [] } }, "2027-01-01", "店外搜索"),
    /^Error: JDSZ_SEARCH_WORDS_API_CODE_NEG_407$/,
  );

  const empty = parseSearchWordsSceneResponse({ status: 200, data: { header: { code: "   " }, body: [] } }, "2027-01-01", "店外搜索");
  assert.deepEqual(empty, { rows: [], listLength: 0, headerCode: null });

  const ok = parseSearchWordsSceneResponse(
    {
      status: 200,
      data: {
        header: { code: 0 },
        content: {
          data: [
            { uv: 10 }, // 无 keyword 的脏项应忽略
            { keyword: "商用洗碗机", uv: 120, skuExpoNum: 340, dealOrdAmt: 5600 },
          ],
        },
      },
    },
    "2027-01-01",
    "店外搜索",
  );
  assert.equal(ok.listLength, 2);
  assert.equal(ok.rows.length, 1);
  assert.equal(ok.rows[0]![0], "2027-01-01");
  assert.equal(ok.rows[0]![1], "店外搜索");
  assert.equal(ok.rows[0]![2], "商用洗碗机");
  assert.equal(ok.rows[0]![3], "120");
  assert.equal(ok.rows[0]![4], "340");
  assert.equal(ok.rows[0]![8], "5600");
});

test("jd-products-runner 收到 JDSZ_SEARCH_WORDS_NOT_READY 后温和收尾为 not_ready，不阻断当日任务", async () => {
  const reports: Array<ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent> = [];
  const task: JdProductsAutoimportTask = {
    logicalRunId: "run-sw-not-ready",
    attemptId: "att-sw-not-ready",
    ruleKey: "jd-products-equipment-daily",
    chain: "jd_products",
    accountKey: stubStore.storeKey,
    planDate: "2027-01-02",
    sources: ["search_words"],
    completedSources: [],
    scope: "daily",
  };
  const result = await runJdProductsAutoimportTask(task, {
    root: "/tmp/jd-search-words-readiness-test",
    store: stubStore,
    now: new Date("2027-01-02T02:05:00Z"),
    heartbeat: async () => undefined,
    report: async (event) => { reports.push(event); },
    readShopInsightCoverage: async () => ({
      coveredDates: [],
      missingDates: ["2026-12-28", "2027-01-01"],
    }),
    runShopInsight: async () => {
      throw new Error(`JDSZ_SEARCH_WORDS${JDSZ_NOT_READY_MARKER}`);
    },
  });
  assert.equal(result.outcome, "finished");
  assert.equal(result.failedSources, false);
  const sourceEvent = reports.find((item): item is ReportSourceEvent => item.kind === "source");
  assert.equal(sourceEvent?.source, "search_words");
  assert.equal(sourceEvent?.status, "duplicate");
  assert.equal(sourceEvent?.stage, "not_ready");
  assert.deepEqual(sourceEvent?.historyMissingDates, ["2026-12-28"]);
});
