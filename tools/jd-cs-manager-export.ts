import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { buildCsv, decimalCell, importNetshopCsv, readNetshopSourceDateCoverage } from "./jdsz-shop-insights-export";

/** 客服管家三项（接待绩效 / 促成订单 / 推荐订单），数据全部来自店铺自己的京麦客服数据接口。
 * 隐私：订单明细里的顾客账号（customer）在页面内就被删除，从不进入 CSV、raw 或日志。 */

export type JdCsManagerBatch = {
  source: "jd_cs_reception" | "jd_cs_promoted_orders" | "jd_cs_recommended_orders";
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  filePath: string;
};

export type JdCsManagerImportResult = {
  status: "imported" | "duplicate";
  /** The reception batch (the one coverage is judged by). */
  batchId: string;
  /** Sum of the rows of all imported batches. */
  rowCount: number;
  batches: JdCsManagerBatch[];
};

const ENTRY_URL = "https://shop.jd.com/jdm/kefu/kf-manage-lite/#/DataAnalysis/ReceptionData";
const DIM_URL = "https://kf.jd.com/jingmai/T1/queryIndicatorDim";
const SUG_URL = "https://kf.jd.com/api/waitersugsale/indicators/query";
const GATEWAY_URL = "https://api.m.jd.com/client.action";
const PROMOTED_FN = "kf_orderDetail_queryList";
const RECOMMENDED_FN = "kf_sug_managementData_detail";
const DIM_PAGE_SIZE = 100;
const ORDER_PAGE_SIZE = 50;
const MAX_PAGES = 100;
/** Probed 2026-12-21: after a few back-to-back calls the api.m.jd.com order lists answered 403
 * while kf.jd.com kept working, so gateway calls are spaced 4 s apart. A 403/429 is never repeated:
 * the runner closes this source for the day. */
const FORM_CALL_GAP_MS = 800;
const GATEWAY_CALL_GAP_MS = 4_000;

export const JD_CS_RECEPTION_HEADERS = [
  "日期", "行类型", "客服账号", "咨询量", "接待量", "售前接待人数", "促成下单人数", "促成下单订单数",
  "促成下单商品件数", "促成下单商品金额", "售前下单转化率", "平均响应时长秒", "首次平均响应时间秒",
  "30秒应答率", "3分钟人工回复率", "应答率", "满意率", "评价数", "好评数", "差评数", "留言量", "值班客服数",
  "推荐人数", "推荐下单人数", "推荐下单订单数", "推荐下单金额", "推荐转化率",
] as const;
export const JD_CS_PROMOTED_HEADERS = [
  "日期", "订单编号", "商品SKU", "商品名称", "数量", "单价", "金额", "客服账号", "客服组", "咨询时间", "下单时间", "订单状态",
] as const;
export const JD_CS_RECOMMENDED_HEADERS = [
  "日期", "订单编号", "商品SKU", "商品名称", "数量", "商品金额", "实付金额", "客服账号", "客服组", "推荐时间", "下单时间", "支付时间", "订单状态码",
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

export function shanghaiTimestamp(value: unknown): string {
  const ms = typeof value === "number" ? value : Number(String(value ?? "").trim());
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return new Date(ms + 8 * 3_600_000).toISOString().slice(0, 19).replace("T", " ");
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

export function promotedOrderRow(day: string, item: Rec): string[] {
  const qty = Number(item.num);
  const price = Number(item.singlePrice);
  return [
    day,
    plain(item.strOrderId ?? item.orderId),
    plain(item.strPid ?? item.pid),
    plain(item.goodsName),
    plain(item.num),
    plain(item.singlePrice),
    Number.isFinite(qty) && Number.isFinite(price) ? decimalCell(qty * price, 2) : "",
    plain(item.service),
    plain(item.groupName),
    plain(item.consultationDate),
    plain(item.orderDate),
    plain(item.stateDesc),
  ];
}

export function recommendedOrderRow(day: string, item: Rec): string[] {
  return [
    day,
    plain(item.orderId),
    plain(item.sku),
    plain(item.skuName),
    plain(item.saleQtty),
    plain(item.skuAmount),
    plain(item.payAmount),
    plain(item.waiter),
    plain(item.groupName),
    shanghaiTimestamp(item.msgTime),
    shanghaiTimestamp(item.ordTime),
    shanghaiTimestamp(item.payTime),
    plain(item.orderStatus),
  ];
}

function dedupe(rows: string[][], keyOf: (row: string[]) => string): string[][] {
  const seen = new Set<string>();
  const result: string[][] = [];
  for (const row of rows) {
    const key = keyOf(row);
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(row);
  }
  return result;
}

type CallResult = { status: number; json: Rec | null; loginRedirect: boolean };

/** One in-page request. Order lists lose their `customer` field inside the page, before anything is returned. */
async function callInPage(
  page: import("playwright-core").Page,
  kind: "form" | "gateway",
  url: string,
  payload: string,
): Promise<CallResult> {
  return withJdPageRequestTimeout("JD_CS_MANAGER", page.evaluate(
    async ([callKind, target, body]) => {
      const res = await fetch(target, {
        method: "POST",
        credentials: "include",
        headers: callKind === "form"
          ? { "content-type": "application/x-www-form-urlencoded; charset=UTF-8", "x-requested-with": "XMLHttpRequest" }
          : { "content-type": "application/x-www-form-urlencoded" },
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
      if (json) {
        for (const list of [json.orderDetailList, json.data]) {
          if (!Array.isArray(list)) continue;
          for (const entry of list) {
            if (entry && typeof entry === "object") delete (entry as Record<string, unknown>).customer;
          }
        }
      }
      return { status: res.status, json, loginRedirect };
    },
    [kind, url, payload] as const,
  ));
}

/** One call, then spaced from the next call. */
async function pacedCall(
  page: import("playwright-core").Page,
  kind: "form" | "gateway",
  url: string,
  payload: string,
): Promise<CallResult> {
  const result = await callInPage(page, kind, url, payload);
  await page.waitForTimeout(kind === "gateway" ? GATEWAY_CALL_GAP_MS : FORM_CALL_GAP_MS);
  return result;
}

function assertOk(step: string, result: CallResult): Rec {
  if (result.loginRedirect) throw new Error("JD_CS_MANAGER_LOGIN_REQUIRED: 客服数据接口跳转到登录页，需要人工完成登录验证");
  if (result.status !== 200 || !result.json || result.json.code !== "success") {
    throw new Error(`JD_CS_MANAGER_${step}_HTTP_${result.status}`);
  }
  return result.json;
}

function gatewayBody(functionId: string, body: Rec): string {
  return `appid=im-h5&loginType=3&functionId=${functionId}&body=${encodeURIComponent(JSON.stringify(body))}&client=wh5&clientVersion=1.0.0`;
}

async function fetchWaiterRows(page: import("playwright-core").Page, day: string): Promise<Rec[]> {
  const rows: Rec[] = [];
  for (let pageNum = 1; pageNum <= MAX_PAGES; pageNum += 1) {
    const json = assertOk("RECEPTION", await pacedCall(
      page, "form", DIM_URL,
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
    page, "form", DIM_URL,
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
  const json = assertOk("SUGGEST", await pacedCall(page, "form", SUG_URL, `startTime=${day}&endTime=${day}`));
  const all = json.sugAll;
  return all && typeof all === "object" ? (all as Rec) : {};
}

async function fetchPromotedOrders(page: import("playwright-core").Page, day: string): Promise<string[][]> {
  const items: Rec[] = [];
  let expected = 0;
  for (let pageNum = 1; pageNum <= MAX_PAGES; pageNum += 1) {
    const json = assertOk("PROMOTED", await pacedCall(
      page, "gateway", `${GATEWAY_URL}?functionId=${PROMOTED_FN}`,
      gatewayBody(PROMOTED_FN, { startTime: day, endTime: day, page: pageNum, pageSize: ORDER_PAGE_SIZE }),
    ));
    expected = Number(json.totalRecordNum ?? 0);
    const list = Array.isArray(json.orderDetailList) ? (json.orderDetailList as Rec[]) : [];
    items.push(...list);
    const totalPage = Number(json.totalPage ?? 0);
    if (list.length === 0 || items.length >= expected || pageNum >= totalPage) break;
    await page.waitForTimeout(500);
  }
  if (items.length !== expected) throw new Error("JD_CS_MANAGER_ORDER_COUNT_MISMATCH");
  return dedupe(items.map((item) => promotedOrderRow(day, item)), (row) => `${row[1]}\u0001${row[2]}\u0001${row[7]}`);
}

async function fetchRecommendedOrders(page: import("playwright-core").Page, day: string): Promise<string[][]> {
  const items: Rec[] = [];
  let expected = 0;
  for (let pageNum = 1; pageNum <= MAX_PAGES; pageNum += 1) {
    const json = assertOk("RECOMMENDED", await pacedCall(
      page, "gateway", `${GATEWAY_URL}?functionId=${RECOMMENDED_FN}`,
      gatewayBody(RECOMMENDED_FN, { startTime: day, endTime: day, page: pageNum, pageSize: ORDER_PAGE_SIZE }),
    ));
    expected = Number(json.total ?? 0);
    const list = Array.isArray(json.data) ? (json.data as Rec[]) : [];
    items.push(...list);
    if (list.length === 0 || items.length >= expected) break;
    await page.waitForTimeout(500);
  }
  if (items.length !== expected) throw new Error("JD_CS_MANAGER_RECOMMEND_COUNT_MISMATCH");
  return dedupe(items.map((item) => recommendedOrderRow(day, item)), (row) => `${row[1]}\u0001${row[2]}\u0001${row[7]}\u0001${row[9]}`);
}

export type JdCsManagerImportStep = { source: JdCsManagerBatch["source"]; fileName: string; headers: readonly string[]; rows: string[][]; skipWhenEmpty: boolean };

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

export async function runJdCsManagerExportAndImport(options: {
  store: JdStore;
  dates: readonly string[];
  baseUrl: string;
  request?: typeof fetch;
  /** Days before this one are never written as zero rows: an empty one counts as not available. */
  noZeroBefore?: string;
}): Promise<JdCsManagerImportResult> {
  if (options.dates.length === 0) throw new Error("JD_CS_MANAGER_NO_DATES");
  const newestFirst = [...new Set(options.dates)].sort().reverse();
  const finishedDates: string[] = [];
  let receptionRows: string[][] = [];
  let promotedRows: string[][] = [];
  let recommendedRows: string[][] = [];
  await withJdChromiumRunLock(
    `jd-cs-manager-${options.store.storeKey}`,
    withJdCollectDeadline("JD_CS_MANAGER", options.store.browser.debugPort, async () => {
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
          if (/passport\.jd\.com|login/i.test(page.url())) {
            throw new Error("JD_CS_MANAGER_LOGIN_REQUIRED: 京麦客服数据页跳转到登录页，需要人工完成登录验证");
          }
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
            // Checked before the two rate-limited gateway order lists of this day.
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
            const dayPromoted = await fetchPromotedOrders(page, day);
            await page.waitForTimeout(500);
            const dayRecommended = await fetchRecommendedOrders(page, day);
            await page.waitForTimeout(800);
            // Prepended: the files keep their days ascending.
            receptionRows = dayReception.concat(receptionRows);
            promotedRows = dayPromoted.concat(promotedRows);
            recommendedRows = dayRecommended.concat(recommendedRows);
            finishedDates.unshift(day);
          }
        } finally {
          await browser.close();
        }
      } finally {
        await closeChromeBrowser(options.store.browser.debugPort).catch(() => {});
      }
    }),
  );

  const startDate = finishedDates[0]!;
  const endDate = finishedDates[finishedDates.length - 1]!;
  const downloadDir = path.join(options.store.browser.downloadDir, "cs_manager");
  await mkdir(downloadDir, { recursive: true });
  const shop = options.store.shopName;
  const range = `${startDate}_${endDate}`;
  const plan = jdCsManagerImportPlan(shop, range, { promotedRows, recommendedRows, receptionRows });
  const batches: JdCsManagerBatch[] = [];
  for (const item of plan) {
    if (item.skipWhenEmpty && item.rows.length === 0) continue;
    const bytes = Buffer.from(buildCsv(item.headers, item.rows), "utf8");
    const filePath = path.join(downloadDir, item.fileName);
    await writeFile(filePath, bytes);
    const imported = await importNetshopCsv({
      baseUrl: options.baseUrl,
      request: options.request,
      source: item.source,
      shopName: options.store.shopName,
      startDate,
      endDate,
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
  const reception = batches.find((batch) => batch.source === "jd_cs_reception");
  if (!reception) throw new Error("JD_CS_MANAGER_RECEPTION_IMPORT_FAILED");
  return {
    status: batches.some((batch) => batch.status === "imported") ? "imported" : "duplicate",
    batchId: reception.batchId,
    rowCount: batches.reduce((sum, batch) => sum + batch.rowCount, 0),
    batches,
  };
}
