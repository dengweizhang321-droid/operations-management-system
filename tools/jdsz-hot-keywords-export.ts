import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import {
  buildCsv,
  decimalCell,
  importNetshopCsv,
  indexMedian,
  indexRangeText,
  jdszReplayHeaders,
  readNetshopSourceDateCoverage, JDSZ_NOT_READY_MARKER, jdszReadyDates } from "./jdsz-shop-insights-export";

/** 商智·热门关键词: 7 个市场类目 × 热搜榜/飙升榜，只在市场榜单账号所在店采集。 */

export type JdszHotKeywordsImportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  rawFileSha256: string;
  filePath: string;
};

export type JdMarketAccountConfig = {
  storeKey: string;
  categories: Array<{ key: string; systemCategory: string; secondIndId: string; thirdIndId: string }>;
};

const HOT_KEYWORDS_PAGE_URL = "https://jdsz.jd.com/squidweb/view/industry/hotKeywords.html";
const HOT_LIST_URL = "https://szgateway.jd.com/api/squidajax/paasf/v1/hotKeywords/searchKeywordHotList/table.ajax";
const SOAR_LIST_URL = "https://szgateway.jd.com/api/squidajax/paasf/v1/hotKeywords/searchKeywordSoarList/table.ajax";
const SOURCE = "jd_hot_keywords";
const PAGE_SIZE = 100;

const CSV_HEADERS = [
  "日期", "类目键", "类目名称", "榜单", "排名", "搜索词",
  "搜索人气指数", "搜索人气区间", "点击人气指数", "点击率", "点击率区间",
  "成交金额指数", "成交转化率", "快车参考价", "飙升值", "词所属类目",
] as const;

/** Reads the market-ranking account and its 7 categories. The project root is passed in
 *, so this module also bundles into the worker helper. */
export async function readJdMarketAccountConfig(root: string = process.cwd()): Promise<JdMarketAccountConfig> {
  const parsed = JSON.parse(await readFile(path.join(root, "config", "jd-market-ranking-daily.json"), "utf8")) as {
    storeKey?: unknown;
    categories?: unknown;
  };
  if (typeof parsed.storeKey !== "string" || !parsed.storeKey || !Array.isArray(parsed.categories)) {
    throw new Error("JDSZ_HOT_KEYWORDS_CONFIG_INVALID");
  }
  const categories = parsed.categories.map((item) => {
    const rec = (item ?? {}) as Record<string, unknown>;
    const entry = {
      key: String(rec.key ?? ""),
      systemCategory: String(rec.systemCategory ?? ""),
      secondIndId: String(rec.secondIndId ?? ""),
      thirdIndId: String(rec.thirdIndId ?? ""),
    };
    if (!entry.key || !entry.systemCategory || !entry.secondIndId || !entry.thirdIndId) {
      throw new Error("JDSZ_HOT_KEYWORDS_CONFIG_INVALID");
    }
    return entry;
  });
  if (categories.length === 0) throw new Error("JDSZ_HOT_KEYWORDS_CONFIG_INVALID");
  return { storeKey: parsed.storeKey, categories };
}

export async function readJdszHotKeywordsCoverage(options: {
  baseUrl: string;
  store: Pick<JdStore, "shopName">;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  return readNetshopSourceDateCoverage({
    baseUrl: options.baseUrl,
    shopName: options.store.shopName,
    source: SOURCE,
    startDate: options.startDate,
    endDate: options.endDate,
    request: options.request,
    errorPrefix: "JDSZ_HOT_KEYWORDS_COVERAGE",
  });
}

type ListKind = "hot" | "soar";

async function fetchHotKeywordList(
  page: import("playwright-core").Page,
  day: string,
  category: JdMarketAccountConfig["categories"][number],
  listKind: ListKind,
  captured: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
): Promise<string[][]> {
  const hdrs = jdszReplayHeaders(captured.headers);
  const raw = await withJdPageRequestTimeout("JDSZ_HOT_KEYWORDS", page.evaluate(
    async ([url, h, baseBody, dayText, second, third, kind, size]) => {
      const base = baseBody as Record<string, unknown>;
      const baseFilters = (typeof base.filters === "object" && base.filters !== null ? base.filters : {}) as Record<string, unknown>;
      const orderTail = [{ name: "clickUv", desc: true }, { name: "gmvCj", desc: true }, { name: "keyword", desc: true }];
      const res = await fetch(url, {
        method: "POST",
        credentials: "include",
        headers: h,
        body: JSON.stringify({
          ...base,
          filters: {
            ...baseFilters,
            originalStartDate: { value: dayText, operator: "eq" },
            originalEndDate: { value: dayText, operator: "eq" },
            dateType: { value: "day", operator: "eq" },
            chanType: { value: -999, operator: "eq" },
            shopIndCate2: { value: second, operator: "eq" },
            shopIndCate3: { value: third, operator: "eq" },
            cidLevel: { value: 3, operator: "eq" },
            keywordType: { value: "1", operator: "eq" },
          },
          metrics: kind === "soar"
            ? ["soarValue", "uv", "clickUv", "clickRate", "gmvCj", "cvrCj", "expressBidPrice"]
            : ["uv", "clickUv", "clickRate", "gmvCj", "cvrCj", "expressBidPrice"],
          outputDimensions: ["keyword", "firstHcCid3"],
          orderBy: [{ name: kind === "soar" ? "soarValue" : "uv", desc: true }, ...orderTail],
          pageNum: 1,
          pageSize: size,
        }),
      });
      return { status: res.status, data: await res.json().catch(() => null) };
    },
    [listKind === "soar" ? SOAR_LIST_URL : HOT_LIST_URL, hdrs, captured.body, day, category.secondIndId, category.thirdIndId, listKind, PAGE_SIZE] as const,
  ));
  if (raw.status !== 200 || !raw.data) throw new Error(`JDSZ_HOT_KEYWORDS_HTTP_${raw.status}`);
  const payload = raw.data as { header?: { code?: number }; body?: unknown[] };
  if (payload.header && typeof payload.header.code === "number" && payload.header.code !== 0) {
    throw new Error(`JDSZ_HOT_KEYWORDS_HTTP_${payload.header.code}`);
  }
  const list = Array.isArray(payload.body) ? payload.body : [];
  const rows: string[][] = [];
  const seen = new Set<string>();
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const keyword = typeof rec.keyword === "string" ? rec.keyword.trim() : "";
    if (!keyword || seen.has(keyword)) continue;
    seen.add(keyword);
    const clickRate = rec.clickRate as Record<string, unknown> | undefined;
    rows.push([
      day,
      category.key,
      category.systemCategory,
      listKind === "soar" ? "飙升榜" : "热搜榜",
      String(rows.length + 1),
      keyword,
      decimalCell(indexMedian(rec.uv)),
      indexRangeText(rec.uv),
      decimalCell(indexMedian(rec.clickUv)),
      decimalCell(clickRate ? indexMedian(clickRate) : null),
      indexRangeText(clickRate),
      decimalCell(indexMedian(rec.gmvCj)),
      decimalCell(indexMedian(rec.cvrCj)),
      decimalCell(rec.expressBidPrice, 4),
      listKind === "soar" ? decimalCell(rec.soarValue) : "",
      typeof rec.firstHcCid3Name === "string" ? rec.firstHcCid3Name.trim() : "",
    ]);
  }
  return rows;
}

/** Opens the 飙升榜 tab until the page has sent its own soar request, clicking a second time if the
 * first click sent nothing. A blocked click and a click without a request get different codes, and
 * the log names the element on top of the tab (tag, id and class only, never page text). */
export async function openSoarTab(page: Pick<import("playwright-core").Page, "getByText" | "waitForTimeout">, sent: () => boolean) {
  const tab = page.getByText("飙升榜", { exact: true }).first();
  let clicked = false;
  for (let attempt = 1; attempt <= 2; attempt += 1) {
    const failure = await tab.click({ timeout: 10_000 }).then(() => null, (error: unknown) => error);
    clicked ||= failure === null;
    for (let waited = 0; waited < 10_000 && !sent(); waited += 500) await page.waitForTimeout(500);
    if (sent()) return;
    const covering = await tab.evaluate((el) => {
      const box = el.getBoundingClientRect();
      const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      if (!top) return "none";
      if (top === el || el.contains(top) || top.contains(el)) return "tab";
      return `${top.tagName.toLowerCase()}#${top.id}.${String(top.getAttribute("class") ?? "").slice(0, 80)}`;
    }, undefined, { timeout: 3_000 }).catch(() => "unknown");
    const reason = failure instanceof Error ? failure.name : failure === null ? "clicked" : "unknown";
    console.warn(`[jdsz-hot-keywords] 飙升榜第 ${attempt} 次点击后未见请求：click=${reason} covering=${covering}`);
  }
  throw new Error(clicked ? "JDSZ_HOT_KEYWORDS_SOAR_CAPTURE_MISSING" : "JDSZ_HOT_KEYWORDS_SOAR_TAB_CLICK_FAILED");
}

const SERVER_ERROR_RETRY_DELAYS_MS = [3_000, 8_000];
/** No further day starts after this long, so finished days are saved well inside JD_COLLECT_TIMEOUT_MS. */
const NEW_DAY_BUDGET_MS = 6 * 60_000;

/** Collects day by day, newest first: JD may no longer serve the oldest days asked for. 商智 answers
 * slowly at times (15-30 s) and now and then with a 5xx (2026-12-22): that request is repeated
 * twice. Refusals (403, -407) and timeouts are not repeated. When a later (older) day still fails,
 * the finished days are returned (ascending) and the rest stays missing for the next round; a
 * failure on the first day is thrown. */
export async function collectHotKeywordDays<Category extends { key: string }>(options: {
  dates: readonly string[];
  categories: readonly Category[];
  fetchList: (day: string, category: Category, listKind: ListKind) => Promise<string[][]>;
  wait: (ms: number) => Promise<unknown>;
  now?: () => number;
}): Promise<{ rows: string[][]; dates: string[] }> {
  const now = options.now ?? Date.now;
  const startedAt = now();
  const rows: string[][] = [];
  const dates: string[] = [];
  for (const day of [...options.dates].sort().reverse()) {
    if (dates.length > 0 && now() - startedAt > NEW_DAY_BUDGET_MS) {
      console.warn(`[jdsz-hot-keywords] 京东响应慢，本轮先保存 ${dates.length} 天，${day} 及更早日期下次再取`);
      break;
    }
    const dayRows: string[][] = [];
    let request = "";
    try {
      for (const category of options.categories) {
        for (const listKind of ["hot", "soar"] as const) {
          request = `${category.key}/${listKind}`;
          for (let attempt = 0; ; attempt += 1) {
            try {
              dayRows.push(...(await options.fetchList(day, category, listKind)));
              break;
            } catch (error) {
              const delay = SERVER_ERROR_RETRY_DELAYS_MS[attempt];
              if (delay === undefined || !(error instanceof Error) || !/^JDSZ_HOT_KEYWORDS_HTTP_5\d\d\b/.test(error.message)) throw error;
              await options.wait(delay);
            }
          }
          await options.wait(700);
        }
      }
      if (dayRows.length === 0) throw new Error("JDSZ_HOT_KEYWORDS_EMPTY");
    } catch (error) {
      const code = error instanceof Error ? /^JDSZ_HOT_KEYWORDS_[A-Z0-9_-]+/.exec(error.message)?.[0] : undefined;
      if (code) console.warn(`[jdsz-hot-keywords] ${day} ${request} 失败：${code}，已取完 ${dates.length} 天`);
      if (!code || dates.length === 0) throw error;
      break;
    }
    rows.push(...dayRows);
    dates.push(day);
  }
  // Days ascending in the file (the sort is stable, so each day keeps its own row order).
  return { rows: rows.sort((left, right) => left[0]!.localeCompare(right[0]!)), dates: dates.sort() };
}

export async function runJdszHotKeywordsExportAndImport(options: {
  store: JdStore;
  dates: readonly string[];
  baseUrl: string;
  request?: typeof fetch;
  /** Project root holding `config/jd-market-ranking-daily.json`. */
  root?: string;
  /** Injected for tests. */
  marketAccount?: JdMarketAccountConfig;
}): Promise<JdszHotKeywordsImportResult> {
  if (options.dates.length === 0) throw new Error("JDSZ_HOT_KEYWORDS_NO_DATES");
  const market = options.marketAccount ?? await readJdMarketAccountConfig(options.root);
  if (options.store.storeKey !== market.storeKey) {
    throw new Error("JDSZ_HOT_KEYWORDS_STORE_NOT_MARKET_ACCOUNT");
  }
  const sortedDates = [...new Set(options.dates)].sort();
  let fetchDates = sortedDates;

  let collectedRows: string[][] = [];
  await withJdChromiumRunLock(
    `jdsz-hot-keywords-${options.store.storeKey}`,
    withJdCollectDeadline("JDSZ_HOT_KEYWORDS", options.store.browser.debugPort, async () => {
      const launched = await launchDedicatedChrome({
        executablePath: options.store.browser.executablePath,
        profileDirectory: options.store.browser.userDataDir || options.store.browser.profileDir,
        profileName: options.store.browser.profileName,
        port: options.store.browser.debugPort,
        headless: true,
        startUrl: "about:blank",
      });
      if (!launched) {
        throw new Error(`JD_CHROME_PORT_BUSY: 端口 ${options.store.browser.debugPort} 已被占用`);
      }
      try {
        const browser = await connectPlaywrightBrowser(options.store.browser.debugPort);
        try {
          const page = await openOwnedJdPage(browser);
          // 商智 binds its check headers to the endpoint: the hot list's headers are refused
          // (-407 不安全的请求) on the soar list, so each list replays its own captured request.
          const captured: Record<ListKind, { headers: Record<string, string> | null; body: Record<string, unknown> | null }> = {
            hot: { headers: null, body: null },
            soar: { headers: null, body: null },
          };
          page.on("request", (req) => {
            const kind: ListKind | null = req.url().includes("hotKeywords/searchKeywordHotList/table.ajax")
              ? "hot"
              : req.url().includes("hotKeywords/searchKeywordSoarList/table.ajax") ? "soar" : null;
            if (!kind || captured[kind].headers) return;
            captured[kind].headers = req.headers();
            try {
              captured[kind].body = JSON.parse(req.postData() ?? "{}");
            } catch {
              captured[kind].body = null;
            }
          });
          await page.goto(HOT_KEYWORDS_PAGE_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(3500);
          if (/passport\.jd\.com|login/i.test(page.url())) {
            throw new Error("JD_HOT_KEYWORDS_LOGIN_REQUIRED: 商智页面跳转到登录页，需要人工完成登录验证");
          }
          for (let waited = 0; waited < 15_000 && !captured.hot.body; waited += 500) await page.waitForTimeout(500);
          if (!captured.hot.headers || !captured.hot.body) throw new Error("JDSZ_HOT_KEYWORDS_CAPTURE_MISSING");
          // Open the 飙升榜 tab once so the page sends (and we capture) its own soar request.
          await openSoarTab(page, () => captured.soar.body !== null);
          fetchDates = jdszReadyDates(sortedDates, captured.hot.body);
          if (fetchDates.length === 0) throw new Error(`JDSZ_HOT_KEYWORDS${JDSZ_NOT_READY_MARKER}`);

          const collected = await collectHotKeywordDays({
            dates: fetchDates,
            categories: market.categories,
            fetchList: (day, category, listKind) => fetchHotKeywordList(page, day, category, listKind, captured[listKind]),
            wait: (ms) => page.waitForTimeout(ms),
          });
          collectedRows = collected.rows;
          fetchDates = collected.dates;
        } finally {
          await browser.close();
        }
      } finally {
        await closeChromeBrowser(options.store.browser.debugPort).catch(() => {});
      }
    }),
  );

  const startDate = fetchDates[0]!;
  const endDate = fetchDates[fetchDates.length - 1]!;
  const bytes = Buffer.from(buildCsv(CSV_HEADERS, collectedRows), "utf8");
  const rawFileSha256 = createHash("sha256").update(bytes).digest("hex");
  const downloadDir = path.join(options.store.browser.downloadDir, "hot_keywords");
  await mkdir(downloadDir, { recursive: true });
  const fileName = `${SOURCE}_${startDate}_${endDate}.csv`;
  const filePath = path.join(downloadDir, fileName);
  await writeFile(filePath, bytes);

  const imported = await importNetshopCsv({
    baseUrl: options.baseUrl,
    request: options.request,
    source: SOURCE,
    shopName: options.store.shopName,
    startDate,
    endDate,
    fileName,
    bytes,
    failureCode: "JDSZ_HOT_KEYWORDS_IMPORT_FAILED",
  });
  return {
    status: imported.status,
    batchId: imported.batchId,
    rowCount: imported.rowCount ?? collectedRows.length,
    rawFileSha256,
    filePath,
  };
}
