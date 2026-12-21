import assert from "node:assert/strict";
import test from "node:test";

import { childFailureMessage, failureCode } from "../tools/autoimport/failure-reason";

const reason = (message: string) => failureCode("X", "S", new Error(message)).slice("X_S_".length);

test("失败原因：真实文案归到固定词表", () => {
  const cases: Record<string, string> = {
    "京东商智静默模式拒绝复用未受本次执行所有权控制的 Chromium 实例。": "BROWSER_BUSY",
    "吉客云已有任务正在执行：runId=x，purpose=product-master，pid=1234。": "BROWSER_BUSY",
    "page.goto: Target page, context or browser has been closed": "BROWSER_CLOSED",
    "waiting_login：志高商用厨电旗舰店 macOS 钥匙串自动登录未完成，请人工检查": "LOGIN_NOT_COMPLETED",
    "waiting_login：志高商用厨电旗舰店 本机加密凭据未被平台接受，请重新配置并人工核验": "LOGIN_CREDENTIAL_REJECTED",
    "waiting_login：志高商用厨电旗舰店 登录操作受限或过于频繁，需要稍后人工检查": "LOGIN_LOCKED",
    "结束日期 2026-12-12 点击后未获得严格日期回显，已禁止重试点击。": "DATE_NOT_SELECTED",
    "日期 2026-12-12 尚未开放，已禁止点击日历单元格。": "SOURCE_NOT_READY",
    "Ambiguous JD product-detail download task rows; refusing to choose one.": "DOWNLOAD_TASK_UNCLEAR",
    "京东下载中心任务在 10 分钟内未生成完成。": "DOWNLOAD_TASK_TIMEOUT",
    "阿里妈妈商品报表任务 12345 在 7 分钟内未完成": "DOWNLOAD_TASK_TIMEOUT",
    "阿里妈妈商品报表任务 12345 失败（status=9）": "DOWNLOAD_TASK_FAILED",
    "京准通推广导入失败 (HTTP 503)": "HTTP_5XX",
    "京准通自动导入复核的文件哈希、行数或账户集合与导出结果不一致": "UNCLASSIFIED",
    "导入后行数不一致：期望 10，实际 9。": "IMPORT_FAILED",
    "京东 SKU 下载文件没有商品数据行，拒绝导入。": "DOWNLOAD_FILE_INVALID",
    "locator.waitFor: Timeout 10000ms exceeded.": "PAGE_TIMEOUT",
    "导出查询商品入口不唯一。": "PAGE_CHANGED",
    "": "UNCLASSIFIED",
  };
  for (const [message, expected] of Object.entries(cases)) assert.equal(reason(message), expected, message);
});

test("失败原因：自有固定码原样保留，其余文字、网址、账号一律不进错误码", () => {
  assert.equal(failureCode("TMALL_DAILY", "TASK", new Error("TMALL_DAILY_AUTOIMPORT_BACKEND_CALL_FAILED")), "TMALL_DAILY_AUTOIMPORT_BACKEND_CALL_FAILED");
  assert.equal(failureCode("JACKYUN_DAILY", "EXPORT", "API_ARCHIVE_CHANGED"), "JACKYUN_DAILY_EXPORT_API_ARCHIVE_CHANGED");
  assert.equal(failureCode("JACKYUN_DAILY", "IMPORT", "FILE_BINDING_FAILED: /Users/someone/private.xlsx"), "JACKYUN_DAILY_IMPORT_FILE_BINDING_FAILED");
  for (const text of ["页面提示 13800138000 https://a.example/x?token=abc", "SECRET", "账号 boss@example.com 异常", undefined, { message: "x" }]) {
    assert.match(failureCode("X", "S", text), /^X_S_[A-Z0-9_]+$/);
    assert.equal(failureCode("X", "S", text), "X_S_UNCLASSIFIED");
  }
});

test("子进程失败原因：取最后的报错，不取进度行和堆栈；Playwright 报错不以 Error: 开头也能识别", () => {
  // The shape behind all 39 unexplained SKU/SPU failures of 2026-12-11 to 12-13.
  const playwright = [
    "locator.waitFor: Timeout 10000ms exceeded.", "Call log:", "  - waiting for locator('td[data-event-content=\"x\"]') to be visible", "",
    "    at selectDay (/app/tools/jdsz-product-detail-export.ts:320:16)", "    at async selectDateRange (/app/tools/jdsz-product-detail-export.ts:368:3)",
  ].join("\n");
  assert.equal(failureCode("JD_PRODUCTS", "SKU_DAILY", childFailureMessage(playwright)), "JD_PRODUCTS_SKU_DAILY_DATE_NOT_SELECTED");
  assert.equal(failureCode("JD_PRODUCTS", "SKU_DAILY", childFailureMessage(playwright.replace(/selectDay|selectDateRange/g, "openDownloadCenter"))), "JD_PRODUCTS_SKU_DAILY_PAGE_TIMEOUT");
  assert.equal(childFailureMessage("正在登录\nError: 京东下载中心任务在 10 分钟内未生成完成。\n    at run (/app/x.ts:1:1)\n"), "京东下载中心任务在 10 分钟内未生成完成。");
  assert.equal(childFailureMessage(undefined), "");
});

test("失败原因：采集器自有码里重复的步骤名被去掉，只留原因", () => {
  assert.equal(failureCode("JD_PRODUCTS", "RANK_LOCATE", "JDSZ_RANK_LOCATE_EMPTY"), "JD_PRODUCTS_RANK_LOCATE_EMPTY");
  assert.equal(failureCode("JD_PRODUCTS", "CS_MANAGER", "JD_CS_MANAGER_ORDER_COUNT_MISMATCH: 12 != 13"), "JD_PRODUCTS_CS_MANAGER_ORDER_COUNT_MISMATCH");
  assert.equal(failureCode("JD_PRODUCTS", "HOT_KEYWORDS", "JDSZ_HOT_KEYWORDS_STORE_NOT_MARKET_ACCOUNT"), "JD_PRODUCTS_HOT_KEYWORDS_STORE_NOT_MARKET_ACCOUNT");
  assert.equal(failureCode("JD_PRODUCTS", "SEARCH_WORDS", "JDSZ_SEARCH_WORDS_HTTP_403"), "JD_PRODUCTS_SEARCH_WORDS_HTTP_403");
  // A code that does not repeat the step is kept whole.
  assert.equal(failureCode("JD_PRODUCTS", "SKU_DAILY", "JD_CHROME_PORT_BUSY: 端口 9224"), "JD_PRODUCTS_SKU_DAILY_JD_CHROME_PORT_BUSY");
});
