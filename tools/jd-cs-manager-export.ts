import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { groupJdCsDays, JD_CS_PROMOTED_HEADERS, JD_CS_RECOMMENDED_HEADERS } from "./jd-cs-orders-file";
import { assertJdCsLoggedIn, ensureJdCsOrdersPermission, exportJdCsOrders, withJdCsRawDir } from "./jd-cs-orders-page";
import { buildCsv, importNetshopCsv, readNetshopSourceDateCoverage } from "./jdsz-shop-insights-export";

export { JD_CS_PROMOTED_HEADERS, JD_CS_RECOMMENDED_HEADERS };

/** 客服管家三项（接待绩效 / 促成订单 / 推荐订单）：接待数据来自店铺自己的京麦客服数据接口，两张订单表
 * 用页面自带的“导出数据”。隐私：导出文件里的顾客账号不出解析器，原始下载读完即删，从不进入 CSV、raw 或日志。 */

export type JdCsManagerBatch = {
  source: "jd_cs_reception" | "jd_cs_promoted_orders" | "jd_cs_recommended_orders";
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  filePath: string;
};

export type JdCsSkippedEmptyOrderRange = {
  source: "jd_cs_promoted_orders" | "jd_cs_recommended_orders";
  startDate: string;
  endDate: string;
  filePath: string;
  reason: "empty_export_fail_closed";
};

export type JdCsManagerImportResult = {
  status: "imported" | "duplicate";
  /** The reception batch (the one coverage is judged by). */
  batchId: string;
  /** Sum of the rows of all imported batches. */
  rowCount: number;
  batches: JdCsManagerBatch[];
  /** Explicit audit of contiguous ranges where order export returned 0 rows and Netshop zero-row fail-closed skipped HTTP replacement. */
  skippedEmptyOrderRanges?: JdCsSkippedEmptyOrderRange[];
};

// The order page also serves the reception form calls, so a round navigates once.
const ENTRY_URL = "https://shop.jd.com/jdm/kefu/kf-manage-lite/#/DataAnalysis/MarketingData";
const DIM_URL = "https://kf.jd.com/jingmai/T1/queryIndicatorDim";
const SUG_URL = "https://kf.jd.com/api/waitersugsale/indicators/query";
const DIM_PAGE_SIZE = 100;
const MAX_PAGES = 100;
const FORM_CALL_GAP_MS = 800;

export const JD_CS_RECEPTION_HEADERS = [
  "日期", "行类型", "客服账号", "咨询量", "接待量", "售前接待人数", "促成下单人数", "促成下单订单数",
  "促成下单商品件数", "促成下单商品金额", "售前下单转化率", "平均响应时长秒", "首次平均响应时间秒",
  "30秒应答率", "3分钟人工回复率", "应答率", "满意率", "评价数", "好评数", "差评数", "留言量", "值班客服数",
  "推荐人数", "推荐下单人数", "推荐下单订单数", "推荐下单金额", "推荐转化率",
] as const;

type Rec = Record<string, unknown>;

export async function readJdCsManagerCoverage(options: {
  baseUrl: string;
  store: Pick<JdStore, "shopName">;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  return readNetshopSourceDateCoverage({
    baseUrl: options.baseUrl,
    shopName: options.store.shopName,
    source: "jd_cs_reception",
    startDate: options.startDate,
    endDate: options.endDate,
    request: options.request,
    errorPrefix: "JD_CS_MANAGER_COVERAGE",
  });
}

/** Percent strings ("25.0") become "25.0%" so the importer stores 0.25; "NaN"/empty stay empty. */
export function percentCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  const text = String(value).replace(/,/g, "").replace(/%$/, "").trim();
  if (!text || !Number.isFinite(Number(text))) return "";
  return `${text}%`;
}

function plain(value: unknown): string {
  if (value === null || value === undefined) return "";
  const text = String(value).trim();
  return text.toLowerCase() === "nan" ? "" : text;
}

export function receptionRow(day: string, rowType: "店铺合计" | "客服", account: string, r: Rec, extra: Rec = {}): string[] {
  const store = rowType === "店铺合计";
  return [
    day,
    rowType,
    account,
    plain(r.consultNum),
    plain(r.receiveNum),
    plain(r.beforeOrderCusNum),
    plain(r.orderCusNum),
    plain(r.orderNum),
    plain(r.orderWareNum),
    plain(r.orderSalePrice),
    percentCell(r.orderConversionRate),
    plain(r.responseAvgDuration),
    plain(r.responseAvgSpeed),
    percentCell(r.receiveNum30Rate),
    percentCell(r.mallPhaseNoMore180sResponseRate),
    percentCell(r.responseRate),
    percentCell(r.satisfiedRate),
    plain(r.evaluationNum),
    plain(r.goodEvaluationNum),
    plain(r.badEvaluationNum),
    store ? plain(r.leaveMsgNum) : "",
    store ? plain(r.dutyWaiterNum) : "",
    plain(extra.sugPeoNum),
    plain(extra.sugOrderPeoNum),
    plain(extra.orderNum),
    plain(extra.orderSalePrice),
    percentCell(extra.sugRate),
  ];
}

/** Every date must produce one 店铺合计 row, even an all-zero one, so coverage can tell the day was fetched. */
export function zeroStoreTotals(): Rec {
  return { consultNum: 0, receiveNum: 0, beforeOrderCusNum: 0, orderCusNum: 0, orderNum: 0, orderWareNum: 0, orderSalePrice: 0, evaluationNum: 0, goodEvaluationNum: 0, badEvaluationNum: 0 };
}

/** JD still answers for a day it no longer keeps, just with nothing in it; a zero row for such a
 * day would be stored as real data. */
export function isJdCsDayEmpty(waiters: readonly Rec[], totals: Rec | null): boolean {
  if (waiters.some((waiter) => plain(waiter.waiter))) return false;
  return !totals || Object.keys(zeroStoreTotals()).every((key) => {
    const value = plain(totals[key]);
    return value === "" || Number(value) === 0;
  });
}

type CallResult = { status: number; json: Rec | null; loginRedirect: boolean };

/** One in-page form request. */
async function callInPage(page: import("playwright-core").Page, url: string, payload: string): Promise<CallResult> {
  return withJdPageRequestTimeout("JD_CS_MANAGER", page.evaluate(
    async ([target, body]) => {
      const res = await fetch(target, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/x-www-form-urlencoded; charset=UTF-8", "x-requested-with": "XMLHttpRequest" },
        body,
      });
      const text = await res.text();
      let json: Record<string, unknown> | null = null;
      try {
        json = JSON.parse(text) as Record<string, unknown>;
      } catch {
        json = null;
      }
      const loginRedirect = json === null && /passport\.jd\.com|login/i.test(`${res.url} ${text.slice(0, 500)}`);
      return { status: res.status, json, loginRedirect };
    },
    [url, payload] as const,
  ));
}

/** One call, then spaced from the next call. */
async function pacedCall(page: import("playwright-core").Page, url: string, payload: string): Promise<CallResult> {
  const result = await callInPage(page, url, payload);
  await page.waitForTimeout(FORM_CALL_GAP_MS);
  return result;
}

function assertOk(step: string, result: CallResult): Rec {
  if (result.loginRedirect) throw new Error("JD_CS_MANAGER_LOGIN_REQUIRED: 客服数据接口跳转到登录页，需要人工完成登录验证");
  if (result.status !== 200 || !result.json || result.json.code !== "success") {
    throw new Error(`JD_CS_MANAGER_${step}_HTTP_${result.status}`);
  }
  return result.json;
}

async function fetchWaiterRows(page: import("playwright-core").Page, day: string): Promise<Rec[]> {
  const rows: Rec[] = [];
  for (let pageNum = 1; pageNum <= MAX_PAGES; pageNum += 1) {
    const json = assertOk("RECEPTION", await pacedCall(
      page, DIM_URL,
      `startTime=${day}&endTime=${day}&tabType=waiterDim&page=${pageNum}&pageSize=${DIM_PAGE_SIZE}`,
    ));
    const data = (json.pageData ?? {}) as Rec;
    const result = Array.isArray(data.result) ? (data.result as Rec[]) : [];
    rows.push(...result);
    const pageCount = Number(data.pageCount);
    if (data.lastPage === true || !Number.isFinite(pageCount) || pageNum >= pageCount || result.length === 0) break;
    await page.waitForTimeout(500);
  }
  return rows;
}

async function fetchStoreTotals(page: import("playwright-core").Page, day: string): Promise<Rec | null> {
  const json = assertOk("TOTAL", await pacedCall(
    page, DIM_URL,
    `startTime=${day}&endTime=${day}&tabType=dateDim&page=1&pageSize=${DIM_PAGE_SIZE}`,
  ));
  const data = (json.pageData ?? {}) as Rec;
  const result = Array.isArray(data.result) ? (data.result as Rec[]) : [];
  const exact = result.find((row) => row.sdate === day);
  if (exact) return exact;
  const total = json.total;
  return total && typeof total === "object" && !Array.isArray(total) ? (total as Rec) : null;
}

async function fetchRecommendSummary(page: import("playwright-core").Page, day: string): Promise<Rec> {
  const json = assertOk("SUGGEST", await pacedCall(page, SUG_URL, `startTime=${day}&endTime=${day}`));
  const all = json.sugAll;
  return all && typeof all === "object" ? (all as Rec) : {};
}

export type JdCsManagerImportStep = { source: JdCsManagerBatch["source"]; fileName: string; headers: readonly string[]; rows: string[][]; skipWhenEmpty: boolean };

/** Partitions fetched CS manager rows strictly by contiguous date ranges (`groupJdCsDays(finishedDates)`),
 * preventing non-contiguous backfill ranges from wiping un-fetched middle days in NetshopRow, while keeping
 * contiguous 7-day rolling windows together so days with 0 remaining orders are cleaned up whenever the
 * contiguous window contains >= 1 order row. */
export function partitionJdCsImportRanges(
  shop: string,
  finishedDates: readonly string[],
  rows: { promotedRows: string[][]; recommendedRows: string[][]; receptionRows: string[][] },
): Array<{ startDate: string; endDate: string; steps: JdCsManagerImportStep[] }> {
  const ranges = groupJdCsDays(finishedDates);
  const inRange = (r: string[], startDate: string, endDate: string) => {
    const day = (r[0] ?? "").slice(0, 10);
    return day >= startDate && day <= endDate;
  };
  return ranges.map(({ startDate, endDate }) => ({
    startDate,
    endDate,
    steps: jdCsManagerImportPlan(shop, `${startDate}_${endDate}`, {
      promotedRows: rows.promotedRows.filter((r) => inRange(r, startDate, endDate)),
      recommendedRows: rows.recommendedRows.filter((r) => inRange(r, startDate, endDate)),
      receptionRows: rows.receptionRows.filter((r) => inRange(r, startDate, endDate)),
    }),
  }));
}
/** Import order. Coverage is judged by jd_cs_reception alone, so it goes last: if an order import
 * fails, the day still reads as missing and the next attempt fetches all three again. */
export function jdCsManagerImportPlan(
  shop: string,
  range: string,
  rows: { promotedRows: string[][]; recommendedRows: string[][]; receptionRows: string[][] },
): JdCsManagerImportStep[] {
  return [
    { source: "jd_cs_promoted_orders", fileName: `促成订单_${shop}_${range}.csv`, headers: JD_CS_PROMOTED_HEADERS, rows: rows.promotedRows, skipWhenEmpty: true },
    { source: "jd_cs_recommended_orders", fileName: `推荐订单_${shop}_${range}.csv`, headers: JD_CS_RECOMMENDED_HEADERS, rows: rows.recommendedRows, skipWhenEmpty: true },
    { source: "jd_cs_reception", fileName: `会话记录_${shop}_${range}.csv`, headers: JD_CS_RECEPTION_HEADERS, rows: rows.receptionRows, skipWhenEmpty: false },
  ];
}

export const JD_CS_ROLLING_REFRESH_DAYS = 7;

export function shanghaiToday(now = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const part = (type: string) => parts.find((item) => item.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}

/** Rolling window [today - days .. today - 1] in Asia/Shanghai for retroactive settlement/response revisions. */
export function rollingCsManagerDates(now = new Date(), days = JD_CS_ROLLING_REFRESH_DAYS): string[] {
  if (!Number.isInteger(days) || days < 1 || days > 31) {
    throw new Error("JD_CS_MANAGER_INVALID_ROLLING_DAYS");
  }
  const todayMs = Date.parse(`${shanghaiToday(now)}T00:00:00Z`);
  const result: string[] = [];
  for (let offset = days; offset >= 1; offset -= 1) {
    result.push(new Date(todayMs - offset * 86_400_000).toISOString().slice(0, 10));
  }
  return result;
}

/** Expands daily pulls (containing yesterday or explicit rollingRefresh) to the 7-day rolling window
 * while keeping pure historical backfill date batches scoped to the requested older days. */
export function resolveCsManagerFetchDates(
  dates: readonly string[],
  options: { now?: Date; rollingRefresh?: boolean; rollingDays?: number } = {},
): string[] {
  const unique = [...new Set(dates)].sort();
  if (options.rollingRefresh === false) return unique;
  const rollingDays = options.rollingDays ?? JD_CS_ROLLING_REFRESH_DAYS;
  const windowDates = rollingCsManagerDates(options.now, rollingDays);
  const yesterday = windowDates.at(-1);
  if (options.rollingRefresh === true || (yesterday && unique.includes(yesterday))) {
    return [...new Set([...windowDates, ...unique])].sort();
  }
  return unique;
}

export async function runJdCsManagerExportAndImport(options: {
  store: JdStore;
  dates: readonly string[];
  baseUrl: string;
  request?: typeof fetch;
  /** Days before this one are never written as zero rows: an empty one counts as not available. */
  noZeroBefore?: string;
  /** Optional clock / rolling-window overrides for daily 7-day refresh (today - 7 .. today - 1). */
  now?: Date;
  rollingRefresh?: boolean;
  rollingDays?: number;
}): Promise<JdCsManagerImportResult> {
  const resolvedDates = resolveCsManagerFetchDates(options.dates, {
    now: options.now,
    rollingRefresh: options.rollingRefresh,
    rollingDays: options.rollingDays,
  });
  if (resolvedDates.length === 0) throw new Error("JD_CS_MANAGER_NO_DATES");
  const newestFirst = [...resolvedDates].sort().reverse();
  const finishedDates: string[] = [];
  let receptionRows: string[][] = [];
  let promotedRows: string[][] = [];
  let recommendedRows: string[][] = [];
  const downloadDir = path.join(options.store.browser.downloadDir, "cs_manager");
  const rawDir = path.join(downloadDir, ".raw");
  await withJdChromiumRunLock(
    `jd-cs-manager-${options.store.storeKey}`,
    () => withJdCsRawDir(rawDir, withJdCollectDeadline("JD_CS_MANAGER", options.store.browser.debugPort, async () => {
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
          await page.goto(ENTRY_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(7_000);
          assertJdCsLoggedIn(page);
          await ensureJdCsOrdersPermission(page);
          const pageText = await page.evaluate(() => document.body?.innerText ?? "");
          if (!pageText.includes(options.store.shopName)) {
            throw new Error("JD_CS_MANAGER_IDENTITY_MISMATCH: 客服数据页没有出现注册表中的店铺名");
          }

          // Newest first, so that stopping at an unavailable old day leaves no skipped day behind.
          for (const day of newestFirst) {
            const waiters = await fetchWaiterRows(page, day);
            await page.waitForTimeout(500);
            const totals = await fetchStoreTotals(page, day);
            await page.waitForTimeout(500);
            const recommend = await fetchRecommendSummary(page, day);
            await page.waitForTimeout(500);
            if (options.noZeroBefore && day < options.noZeroBefore && isJdCsDayEmpty(waiters, totals)) {
              if (finishedDates.length === 0) throw new Error("JD_CS_MANAGER_OLD_DAY_EMPTY");
              break;
            }
            const dayReception: string[][] = [];
            const accounts = new Set<string>();
            for (const waiter of waiters) {
              const account = plain(waiter.waiter);
              if (!account || accounts.has(account)) continue;
              accounts.add(account);
              dayReception.push(receptionRow(day, "客服", account, waiter));
            }
            dayReception.push(receptionRow(day, "店铺合计", "店铺合计", totals ?? zeroStoreTotals(), recommend));
            // Prepended: the files keep their days ascending.
            receptionRows = dayReception.concat(receptionRows);
            finishedDates.unshift(day);
          }

          // One export covers several days, so the order lists follow once the finished days are known.
          const orders = await exportJdCsOrders(page, { ranges: groupJdCsDays(finishedDates), rawDir });
          promotedRows = orders.promoted;
          recommendedRows = orders.recommended;
        } finally {
          await browser.close();
        }
      } finally {
        await closeChromeBrowser(options.store.browser.debugPort).catch(() => {});
      }
    })),
  );

  await mkdir(downloadDir, { recursive: true });
  const shop = options.store.shopName;
  const partitioned = partitionJdCsImportRanges(shop, finishedDates, { promotedRows, recommendedRows, receptionRows });
  const batches: JdCsManagerBatch[] = [];
  const skippedEmptyOrderRanges: JdCsSkippedEmptyOrderRange[] = [];
  for (const segment of partitioned) {
    for (const item of segment.steps) {
      const bytes = Buffer.from(buildCsv(item.headers, item.rows), "utf8");
      const filePath = path.join(downloadDir, item.fileName);
      await writeFile(filePath, bytes);
      if (item.skipWhenEmpty && item.rows.length === 0) {
        if (item.source === "jd_cs_promoted_orders" || item.source === "jd_cs_recommended_orders") {
          skippedEmptyOrderRanges.push({
            source: item.source,
            startDate: segment.startDate,
            endDate: segment.endDate,
            filePath,
            reason: "empty_export_fail_closed",
          });
          console.warn(
            `[jd-cs-manager] skipped empty order import source=${item.source} shop=${shop} range=${segment.startDate}..${segment.endDate} (saved header-only evidence at ${filePath}; netshop zero-row fail-closed preserves existing rows without authoritative empty-set proof)`,
          );
        }
        continue;
      }
      const imported = await importNetshopCsv({
        baseUrl: options.baseUrl,
        request: options.request,
        source: item.source,
        shopName: options.store.shopName,
        startDate: segment.startDate,
        endDate: segment.endDate,
        fileName: item.fileName,
        bytes,
        failureCode: `JD_CS_MANAGER_${item.source.replace(/^jd_cs_/, "").toUpperCase()}_IMPORT_FAILED`,
      });
      batches.push({
        source: item.source,
        status: imported.status,
        batchId: imported.batchId,
        rowCount: imported.rowCount ?? item.rows.length,
        filePath,
      });
    }
  }
  const reception = [...batches].reverse().find((batch) => batch.source === "jd_cs_reception");
  if (!reception) throw new Error("JD_CS_MANAGER_RECEPTION_IMPORT_FAILED");
  return {
    status: batches.some((batch) => batch.status === "imported") ? "imported" : "duplicate",
    batchId: reception.batchId,
    rowCount: batches.reduce((sum, batch) => sum + batch.rowCount, 0),
    batches,
    ...(skippedEmptyOrderRanges.length > 0 ? { skippedEmptyOrderRanges } : {}),
  };
}
