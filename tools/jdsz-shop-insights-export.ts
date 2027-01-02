import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";
import { readNetshopImportBatches, type NetshopImportBatchPage } from "./netshop-import-batches";

export type JdszShopInsightKind = "trade_overview" | "traffic_source" | "search_words" | "rank_locate";

export type JdszShopInsightImportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  rawFileSha256: string;
  filePath: string;
};

const SOURCE_BY_KIND: Record<JdszShopInsightKind, "jd_shop_overview" | "jd_traffic_source" | "jd_search_words" | "jd_rank_locate"> = {
  trade_overview: "jd_shop_overview",
  traffic_source: "jd_traffic_source",
  search_words: "jd_search_words",
  rank_locate: "jd_rank_locate",
};

const PAGE_URL_BY_KIND: Record<JdszShopInsightKind, string> = {
  trade_overview: "https://jdsz.jd.com/szweb/view/tradeAnalysis/tradeSummary.html",
  traffic_source: "https://jdsz.jd.com/szweb/view/view-source/view-flow.html",
  search_words: "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
  rank_locate: "https://jdsz.jd.com/squidweb/view/flow/rankLocation.html",
};

export function csvEscape(value: string) {
  if (/[",\r\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

export function listIsoDates(startDate: string, endDate: string): string[] {
  const result: string[] = [];
  const cursor = new Date(`${startDate}T00:00:00Z`);
  const end = new Date(`${endDate}T00:00:00Z`);
  while (cursor <= end) {
    result.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  return result;
}

/** Date coverage of one netshop source for one shop, from the completed import batches'
 * date ranges (the same rule every first-batch JDSZ source uses). */
export async function readNetshopSourceDateCoverage(options: {
  baseUrl: string;
  shopName: string;
  source: string;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
  errorPrefix: string;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  const request = options.request ?? fetch;
  const batches = await readNetshopImportBatches(async (page) => {
    const params = new URLSearchParams({
      source: options.source,
      platform: "京东",
      shop: options.shopName,
      page: String(page),
      pageSize: "100",
    });
    const response = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import?${params}`, {
      signal: AbortSignal.timeout(30_000),
    });
    if (!response.ok) {
      throw new Error(`${options.errorPrefix}_HTTP_${response.status}`);
    }
    return (await response.json()) as NetshopImportBatchPage;
  }, `${options.errorPrefix}_TRUNCATED`);
  const expected = listIsoDates(options.startDate, options.endDate);
  const covered = new Set<string>();
  for (const batch of batches) {
    if (batch.status !== "completed" || !batch.rowCount || !batch.dateMin || !batch.dateMax) continue;
    for (const day of expected) {
      if (day >= batch.dateMin && day <= batch.dateMax) covered.add(day);
    }
  }
  return {
    coveredDates: expected.filter((day) => covered.has(day)),
    missingDates: expected.filter((day) => !covered.has(day)),
  };
}

export async function readJdszShopInsightCoverage(options: {
  baseUrl: string;
  store: Pick<JdStore, "shopName">;
  kind: JdszShopInsightKind;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  return readNetshopSourceDateCoverage({
    baseUrl: options.baseUrl,
    shopName: options.store.shopName,
    source: SOURCE_BY_KIND[options.kind],
    startDate: options.startDate,
    endDate: options.endDate,
    request: options.request,
    errorPrefix: "JDSZ_INSIGHT_COVERAGE",
  });
}

export function buildCsv(headers: readonly string[], rows: readonly (readonly (string | number | null | undefined)[])[]): string {
  const lines = [headers.join(",")];
  for (const row of rows) {
    lines.push(row.map((cell) => csvEscape(cell === null || cell === undefined ? "" : String(cell).trim())).join(","));
  }
  return `\uFEFF${lines.join("\n")}\n`;
}

function unwrapMetricValue(raw: unknown): string {
  if (raw === null || raw === undefined) return "";
  if (typeof raw === "number" || typeof raw === "string") return String(raw).trim();
  if (typeof raw === "object") {
    const obj = raw as Record<string, unknown>;
    for (const key of ["value", "val", "curVal", "currentValue", "amount", "num"]) {
      if (obj[key] !== undefined && obj[key] !== null) return String(obj[key]).trim();
    }
  }
  return "";
}

async function verifyJdszShopIdentity(page: import("playwright-core").Page, store: JdStore): Promise<void> {
  const url = page.url();
  if (/passport\.jd\.com|login/i.test(url)) {
    throw new Error("JD_SHOP_INSIGHTS_LOGIN_REQUIRED: 商智页面跳转到登录页，需要人工完成登录验证");
  }
  const identity = await page.evaluate(() => {
    const links = Array.from(document.querySelectorAll<HTMLAnchorElement>("a[href*='mall.jd.com/index-']"));
    const href = links[0]?.getAttribute("href") ?? "";
    const match = /index-(\d+)\.html/.exec(href);
    const text = (links[0]?.textContent ?? "").trim();
    return { shopId: match?.[1] ?? "", shopName: text };
  });
  if (store.shopId && identity.shopId && identity.shopId !== String(store.shopId)) {
    throw new Error(`JD_SHOP_IDENTITY_MISMATCH: 期望店铺ID ${store.shopId}，实际页面为 ${identity.shopId} (${identity.shopName})`);
  }
}

async function fetchTradeOverviewRow(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  const hdrs = captured?.headers ?? {};
  const prevDate = previousIsoDate(targetDate);
  const raw = await withJdPageRequestTimeout("JDSZ_TRADE_OVERVIEW", page.evaluate(
    async ([day, prev, h, baseBody]) => {
      const res = await fetch("https://szgateway.jd.com/api/lowcode/tradeSummary/summary/getSummary.ajax", {
        method: "POST",
        credentials: "include",
        headers: {
          "content-type": "application/json",
          accept: "application/json, text/plain, */*",
          "x-requested-with": "XMLHttpRequest",
          "user-mnp": h["user-mnp"] ?? "",
          "user-mup": h["user-mup"] ?? "",
          uuid: h["uuid"] ?? "",
        },
        body: JSON.stringify({
          ...(baseBody ?? {}),
          realtime: false,
          interval: "DAY",
          dateType: "day",
          channel: "all",
          startDate: day,
          endDate: day,
          compareStartDate: prev,
          compareEndDate: prev,
          compareType: "hb",
        }),
      });
      return { status: res.status, data: await res.json().catch(() => null) };
    },
    [targetDate, prevDate, hdrs, captured?.body ?? null] as const,
  ));
  if (raw.status !== 200 || !raw.data) {
    throw new Error(`JDSZ_TRADE_OVERVIEW_HTTP_${raw.status}`);
  }
  const payload = raw.data as {
    body?: { data?: unknown[] };
    content?: Record<string, unknown>;
    data?: Record<string, unknown>;
  };
  const firstBodyRow = Array.isArray(payload.body?.data) && payload.body!.data![0] && typeof payload.body!.data![0] === "object"
    ? (payload.body!.data![0] as Record<string, unknown>)
    : null;
  const content = firstBodyRow ?? payload.content ?? payload.data ?? (raw.data as Record<string, unknown>);
  if (!content || typeof content !== "object") {
    throw new Error("JDSZ_TRADE_OVERVIEW_EMPTY");
  }
  const values = [
    unwrapMetricValue(content["jdr_sch_traffic_enter_shop__browse_page_qtty_shop_last_src"] ?? content.PV ?? content.pv ?? content.pageViews),
    unwrapMetricValue(content["jdr_sch_traffic_enter_shop__browse_page_cnt_shop_last_src"] ?? content.UV ?? content.uv ?? content.visitors),
    unwrapMetricValue(content["jdr_sch_trade_deal_ord_ord_amt_sz_trade_deal_snapshot"] ?? content.OrdAmt ?? content.ordAmt ?? content.transactionAmount ?? content.gmv),
    unwrapMetricValue(content["jdr_sch_user_deal_ord_user_cnt_sz_user_deal_snapshot"] ?? content.OrdCustNum ?? content.ordCustNum ?? content.buyers),
    unwrapMetricValue(content["jdr_sch_trade_deal_ord_ord_qtty_sz_trade_deal_snapshot"] ?? content.OrdNum ?? content.ordNum ?? content.orders),
    unwrapMetricValue(content["jdr_sch_trade_deal_ord_sku_qtty_sz_trade_deal_snapshot"] ?? content.OrdProNum ?? content.ordProNum ?? content.quantity),
    unwrapMetricValue(content["jdr_sch_sku_add_cart_sku_user_qtty_product_user_cart_add_minus_sz_bsg_shoppingcart@increase"] ?? content.AddCartCustNum ?? content.addCartCustNum),
    unwrapMetricValue(content["jdr_sch_sku_add_cart_sku_sku_piece_shopping_cart"] ?? content.AddCartProNum ?? content.addCartProNum),
    unwrapMetricValue(content["fo_jdr_sch_traffic_enter_shop__browse_page_avg_duration_shop_last_src"] ?? content.AvgStayTime ?? content.avgStayTime),
    unwrapMetricValue(content["fo_jdr_sch_shop_deal_rate"] ?? content.OrdRate ?? content.ordRate ?? content.conversionRate),
    unwrapMetricValue(content["jdr_sch_trade_deal_ord_ord_amt_sz_trade_shop_cate_and_level_snapshot##industry"] ?? content.IndAvgOrdAmt ?? content.indAvgOrdAmt ?? content.industryAvg),
  ];
  if (values.every((v) => !v)) {
    throw new Error("JDSZ_TRADE_OVERVIEW_EMPTY");
  }
  return [targetDate, ...values];
}

function previousIsoDate(day: string): string {
  const ts = Date.parse(`${day}T00:00:00Z`);
  return Number.isFinite(ts) ? new Date(ts - 86_400_000).toISOString().slice(0, 10) : day;
}

function parseLeadingNumber(text: string): string {
  const match = text.replace(/[,￥¥]/g, "").match(/^-?\d+(?:\.\d+)?/);
  return match ? match[0] : "";
}

function parseLeadingPercent(text: string): string {
  const match = text.replace(/,/g, "").match(/^-?\d+(?:\.\d+)?%/);
  return match ? match[0] : "";
}

async function fetchTrafficSourceRows(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  // Primary path: read rendered offline yesterday table when targetDate matches yesterday,
  // or replay signed flowSource API with captured anti-CSRF headers and spuIds: [].
  const yesterday = new Date(Date.now() + 8 * 3600_000 - 86_400_000).toISOString().slice(0, 10);
  if (targetDate === yesterday) {
    await page.evaluate(() => {
      for (const el of Array.from(document.querySelectorAll(".jd-modal-wrap, .jd-modal-mask"))) {
        el.remove();
      }
    }).catch(() => {});
    const yBtn = page.locator("li[data-event-content=\"当前时间_昨天\"]").first();
    if (await yBtn.count()) {
      await yBtn.click({ timeout: 5_000 }).catch(() => {});
      await page.waitForTimeout(3_500);
      const rawTable = await page.evaluate(() =>
        Array.from(document.querySelectorAll("table tbody tr")).map((tr) =>
          Array.from(tr.querySelectorAll("td")).map((td) => (td.textContent ?? "").replace(/\s+/g, " ").trim()),
        ),
      );
      const seen = new Set<string>();
      const domRows: string[][] = [];
      for (const cols of rawTable) {
        if (cols.length < 8) continue;
        const ch = cols[0] ?? "";
        if (!ch || ch === "流量来源" || ch === "站内场域" || seen.has(ch)) continue;
        seen.add(ch);
        domRows.push([
          targetDate,
          ch,
          parseLeadingNumber(cols[1] ?? ""),
          parseLeadingNumber(cols[2] ?? ""),
          parseLeadingNumber(cols[4] ?? ""),
          parseLeadingNumber(cols[5] ?? ""),
          parseLeadingPercent(cols[6] ?? ""),
          parseLeadingNumber(cols[7] ?? ""),
        ]);
      }
      if (domRows.length > 0) return domRows;
    }
  }
  const hdrs = captured?.headers ?? {};
  const prevDate = previousIsoDate(targetDate);
  const raw = await withJdPageRequestTimeout("JDSZ_TRAFFIC_SOURCE", page.evaluate(
    async ([day, prev, h, baseBody]) => {
      const res = await fetch("https://szgateway.jd.com/api/lowcode/flowSource/sourceTable/table.ajax", {
        method: "POST",
        credentials: "include",
        headers: {
          "content-type": "application/json",
          accept: "application/json, text/plain, */*",
          "x-requested-with": "XMLHttpRequest",
          "user-mnp": h["user-mnp"] ?? "",
          "user-mup": h["user-mup"] ?? "",
          uuid: h["uuid"] ?? "",
        },
        body: JSON.stringify({
          ...(baseBody ?? {}),
          realtime: false,
          interval: "DAY",
          dateType: "day",
          channel: "app",
          spuIds: [],
          startDate: day,
          endDate: day,
          compareStartDate: prev,
          compareEndDate: prev,
          compareType: "hb",
          groups: ["jdr_sch_traffic_cha_last_field_src_rmad_sz_2"],
          attributes: ["jdr_sch_traffic_cha_last_field_src_rmad_sz_2"],
          flowSrcId1: ["2"],
          pageIndex: 1,
          pageSize: 100,
        }),
      });
      return { status: res.status, data: await res.json().catch(() => null) };
    },
    [targetDate, prevDate, hdrs, captured?.body ?? null] as const,
  ));
  if (raw.status !== 200 || !raw.data) {
    throw new Error(`JDSZ_TRAFFIC_SOURCE_HTTP_${raw.status}`);
  }
  const payload = raw.data as {
    body?: { data?: unknown[] };
    content?: { data?: unknown[]; rows?: unknown[] };
    data?: unknown[];
  };
  const list = Array.isArray(payload.body?.data)
    ? payload.body!.data!
    : Array.isArray(payload.content?.data)
      ? payload.content!.data!
      : Array.isArray(payload.content?.rows)
        ? payload.content!.rows!
        : Array.isArray(payload.data)
          ? payload.data!
          : [];
  const rows: string[][] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const name = unwrapMetricValue(
      rec.channelName ?? rec.sourceName ?? rec.flowSourceName ?? rec.name
      ?? rec.jdr_sch_traffic_cha_last_field_src_rmad_sz_2 ?? rec.jdr_sch_traffic_cha_last_field_src_rmad_sz_1 ?? rec["流量来源"],
    );
    if (!name) continue;
    rows.push([
      targetDate,
      name,
      unwrapMetricValue(rec.jdr_sch_traffic_brow_sku_qtty_jd_unified_attribution_sz ?? rec.pv ?? rec.PV ?? rec.detailPv ?? rec["引入商详浏览量"]),
      unwrapMetricValue(rec.jdr_sch_traffic_brow_sku_cnt_jd_unified_attribution_sz ?? rec.uv ?? rec.UV ?? rec.detailUv ?? rec["引入商详访客数"]),
      unwrapMetricValue(rec.jdr_sch_traffic_intr_ord_ord_cnt_jd_unified_attribution_trade_deal_snapshot_sz ?? rec.ordCustNum ?? rec.OrdCustNum ?? rec["引入成交客户数"]),
      unwrapMetricValue(rec.jdr_sch_traffic_intr_ord_ord_amt_jd_unified_attribution_trade_deal_snapshot_sz ?? rec.ordAmt ?? rec.OrdAmt ?? rec["引入成交金额"]),
      unwrapMetricValue(rec.fo_jdr_sch_fo_jdr_sch_traffic_intr_ord_cvr_deal_sz ?? rec.ordRate ?? rec.OrdRate ?? rec["访客-成交转化率"]),
      unwrapMetricValue(rec.fo_jdr_sch_traffic_uv_value_jd_unified_attribution_sz ?? rec.uvValue ?? rec.UVValue ?? rec["UV价值"]),
    ]);
  }
  if (rows.length === 0) throw new Error("JDSZ_TRAFFIC_SOURCE_EMPTY");
  return rows;
}

export function jdszInsightCapturePattern(kind: JdszShopInsightKind): string {
  if (kind === "trade_overview") return "tradeSummary/summary/getSummary.ajax";
  if (kind === "traffic_source") return "flowSource/sourceTable/table.ajax";
  if (kind === "rank_locate") return "rankLocation/offlineKeywordRank/table.ajax";
  return "searchKeywordAnalysis/offlineKeywordRank/table.ajax";
}

export function tryCaptureJdszPostRequest(
  capturePattern: string,
  req: { url(): string; method(): string; headers(): Record<string, string>; postData(): string | null },
  captured: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
): boolean {
  if (captured.headers && captured.body) return false;
  if (req.method().toUpperCase() !== "POST") return false;
  if (!req.url().includes(capturePattern)) return false;
  const rawPost = req.postData();
  if (!rawPost) return false;
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawPost);
  } catch {
    return false;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return false;
  captured.headers = req.headers();
  captured.body = parsed as Record<string, unknown>;
  return true;
}

export function buildSearchWordsReplayHeaders(captured: Record<string, string> | null | undefined): Record<string, string> {
  return {
    model: "offlineKeywordRank",
    menucode: "searchKeywordAnalysis",
    resappkey: "sr-squid",
    ...jdszReplayHeaders(captured),
  };
}

export function jdszSearchWordsHeaderErrorCode(payload: unknown): string | null {
  if (!payload || typeof payload !== "object") return null;
  const header = (payload as { header?: unknown }).header;
  if (!header || typeof header !== "object") return null;
  const rawCode = (header as { code?: unknown }).code;
  if (rawCode === undefined || rawCode === null) return null;
  if (typeof rawCode === "number") {
    if (!Number.isFinite(rawCode)) return "JDSZ_SEARCH_WORDS_API_ERROR";
    if (rawCode === 0) return null;
    const intCode = Math.trunc(rawCode);
    if (intCode === 0 || !Number.isSafeInteger(intCode)) return "JDSZ_SEARCH_WORDS_API_ERROR";
    return intCode < 0
      ? `JDSZ_SEARCH_WORDS_API_CODE_NEG_${Math.abs(intCode)}`
      : `JDSZ_SEARCH_WORDS_API_CODE_${intCode}`;
  }
  if (typeof rawCode === "string") {
    const trimmed = rawCode.trim();
    if (!trimmed) return null;
    if (/^-?\d+$/.test(trimmed)) {
      const intCode = Number(trimmed);
      if (intCode === 0) return null;
      if (!Number.isSafeInteger(intCode)) return "JDSZ_SEARCH_WORDS_API_ERROR";
      return intCode < 0
        ? `JDSZ_SEARCH_WORDS_API_CODE_NEG_${Math.abs(intCode)}`
        : `JDSZ_SEARCH_WORDS_API_CODE_${intCode}`;
    }
    return "JDSZ_SEARCH_WORDS_API_ERROR";
  }
  return "JDSZ_SEARCH_WORDS_API_ERROR";
}

export function parseSearchWordsSceneResponse(
  raw: { status: number; data: unknown },
  targetDate: string,
  sceneName: string,
): { rows: string[][]; listLength: number; headerCode: string | number | null } {
  if (raw.status !== 200 || !raw.data || typeof raw.data !== "object") {
    throw new Error(`JDSZ_SEARCH_WORDS_HTTP_${raw.status}`);
  }
  const headerError = jdszSearchWordsHeaderErrorCode(raw.data);
  if (headerError) throw new Error(headerError);
  const payload = raw.data as {
    header?: { code?: unknown };
    body?: unknown[];
    content?: { data?: unknown[]; list?: unknown[] };
    data?: { list?: unknown[] } | unknown[];
  };
  const list = Array.isArray(payload.body)
    ? payload.body
    : Array.isArray(payload.content?.data)
      ? payload.content!.data!
      : Array.isArray(payload.content?.list)
        ? payload.content!.list!
        : Array.isArray(payload.data)
          ? payload.data!
          : Array.isArray((payload.data as { list?: unknown[] } | undefined)?.list)
            ? (payload.data as { list: unknown[] }).list
            : [];
  const rows: string[][] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const keyword = unwrapMetricValue(rec.keyword ?? rec.searchWord ?? rec.word ?? rec["搜索词"]);
    if (!keyword) continue;
    rows.push([
      targetDate,
      sceneName,
      keyword,
      unwrapMetricValue(rec.uv ?? rec.searchUsers ?? rec.searchUv ?? rec["搜索人数"]),
      unwrapMetricValue(rec.skuExpoNum ?? rec.impressions ?? rec.expoPv ?? rec["曝光次数"]),
      unwrapMetricValue(rec.expoUv ?? rec["曝光人数"]),
      unwrapMetricValue(rec.clickPv ?? rec.clicks ?? rec["点击次数"]),
      unwrapMetricValue(rec.clickUv ?? rec["点击人数"]),
      unwrapMetricValue(rec.dealOrdAmt ?? rec.ordAmt ?? rec.transactionAmount ?? rec["成交金额"]),
      unwrapMetricValue(rec.subOrderNumCj ?? rec.ordNum ?? rec.transactionOrders ?? rec["成交单量"]),
      unwrapMetricValue(rec.dealOrdSkuNum ?? rec.ordProNum ?? rec.transactionQuantity ?? rec["成交件数"]),
      unwrapMetricValue(rec.dealOrdUv ?? rec.ordCustNum ?? rec.transactionCustomers ?? rec["成交人数"]),
      unwrapMetricValue(rec.ctr ?? rec.searchCtr ?? rec["搜索点击率"]),
      unwrapMetricValue(rec.cvrCj ?? rec.cvr ?? rec.searchCvr ?? rec["搜索转化率"]),
      unwrapMetricValue(rec.pctCj ?? rec.avgPrice ?? rec.orderAvgPrice ?? rec["成交客单价"]),
    ]);
  }
  const rawHeaderCode = payload.header?.code;
  const headerCode = typeof rawHeaderCode === "number" && Number.isFinite(rawHeaderCode)
    ? rawHeaderCode
    : typeof rawHeaderCode === "string" && /^-?0+$/.test(rawHeaderCode.trim())
      ? "0"
      : null;
  return { rows, listLength: list.length, headerCode };
}

export async function waitForSearchWordsReadyDates(options: {
  sortedDates: readonly string[];
  hasCapturedHeaders: () => boolean;
  getCapturedBody: () => Record<string, unknown> | null;
  getPageUrl: () => string;
  wait: (ms: number) => Promise<unknown>;
  maxWaitMs?: number;
  pollIntervalMs?: number;
}): Promise<string[]> {
  const maxWaitMs = options.maxWaitMs ?? 12_000;
  const pollIntervalMs = options.pollIntervalMs && options.pollIntervalMs > 0 ? options.pollIntervalMs : 500;
  const isCaptured = () => options.hasCapturedHeaders() && options.getCapturedBody() !== null;
  for (let waited = 0; waited < maxWaitMs && !isCaptured(); waited += pollIntervalMs) {
    if (/passport\.jd\.com|login/i.test(options.getPageUrl())) {
      throw new Error("JD_SHOP_INSIGHTS_LOGIN_REQUIRED: 商智页面跳转到登录页，需要人工完成登录验证");
    }
    await options.wait(pollIntervalMs);
  }
  if (/passport\.jd\.com|login/i.test(options.getPageUrl())) {
    throw new Error("JD_SHOP_INSIGHTS_LOGIN_REQUIRED: 商智页面跳转到登录页，需要人工完成登录验证");
  }
  if (!isCaptured()) {
    throw new Error("JDSZ_SEARCH_WORDS_CAPTURE_MISSING");
  }
  const readyDates = jdszReadyDates(options.sortedDates, options.getCapturedBody());
  if (readyDates.length === 0) {
    throw new Error(`JDSZ_SEARCH_WORDS${JDSZ_NOT_READY_MARKER}`);
  }
  return readyDates;
}

async function fetchSearchWordsRows(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  const hdrs = buildSearchWordsReplayHeaders(captured?.headers);
  const prevDate = previousIsoDate(targetDate);
  const rows: string[][] = [];
  const sceneDiagnostics: Array<{ sceneCode: number; status: number; headerCode: string | number | null; listLength: number; parsedRows: number }> = [];
  for (const [sceneCode, sceneName] of [[1, "店外搜索"], [2, "店内搜索"]] as const) {
    const raw = await withJdPageRequestTimeout("JDSZ_SEARCH_WORDS", page.evaluate(
      async ([day, prev, sc, h, baseBody]) => {
        const baseFilters = (baseBody && typeof baseBody.filters === "object" && baseBody.filters !== null)
          ? (baseBody.filters as Record<string, unknown>)
          : {
              statisticsType: { value: "defined", operator: "eq" },
              keywordType: { value: [-1, 1, 3, 5, 7, 9, 11, 13, 15], operator: "in" },
            };
        const res = await fetch("https://szgateway.jd.com/api/squidajax/paasf/v1/searchKeywordAnalysis/offlineKeywordRank/table.ajax", {
          method: "POST",
          credentials: "include",
          headers: h,
          body: JSON.stringify({
            ...(baseBody ?? {}),
            filters: {
              ...baseFilters,
              originalStartDate: { value: day, operator: "eq" },
              originalEndDate: { value: day, operator: "eq" },
              comparisonStartDate: { value: prev, operator: "eq" },
              comparisonEndDate: { value: prev, operator: "eq" },
              dateType: { value: "day", operator: "eq" },
              searchScene: { value: sc, operator: "eq" },
            },
            metrics: ["uv", "skuExpoNum", "expoUv", "clickPv", "clickUv", "dealOrdAmt", "subOrderNumCj", "dealOrdSkuNum", "dealOrdUv", "ctr", "cvrCj", "pctCj"],
            outputDimensions: ["keyword"],
            orderBy: [{ desc: true, name: "skuExpoNum" }],
            pageNum: 1,
            pageSize: 500,
          }),
        });
        return { status: res.status, data: await res.json().catch(() => null) };
      },
      [targetDate, prevDate, sceneCode, hdrs, captured?.body ?? null] as const,
    ));
    const parsed = parseSearchWordsSceneResponse(raw, targetDate, sceneName);
    sceneDiagnostics.push({
      sceneCode,
      status: raw.status,
      headerCode: parsed.headerCode,
      listLength: parsed.listLength,
      parsedRows: parsed.rows.length,
    });
    rows.push(...parsed.rows);
  }
  if (rows.length === 0) {
    const validEndDay = extractValidEndDay(captured?.body);
    console.warn(`[jdsz-search-words] empty ${JSON.stringify({
      date: targetDate,
      capturedHeaders: captured?.headers !== null && captured?.headers !== undefined,
      capturedBody: captured?.body !== null && captured?.body !== undefined,
      validEndDay,
      scenes: sceneDiagnostics,
    })}`);
    throw new Error("JDSZ_SEARCH_WORDS_EMPTY");
  }
  return rows;
}

/** 商智 index_range cells ({median,left,right,leftUnit,rightUnit}) -> readable "left~right" text. */
export function indexRangeText(cell: unknown): string {
  if (!cell || typeof cell !== "object") return "";
  const rec = cell as Record<string, unknown>;
  const left = rec.left === undefined || rec.left === null ? "" : String(rec.left).trim();
  const right = rec.right === undefined || rec.right === null ? "" : String(rec.right).trim();
  if (!left && !right) return "";
  const leftUnit = rec.leftUnit === undefined || rec.leftUnit === null ? "" : String(rec.leftUnit).trim();
  const rightUnit = rec.rightUnit === undefined || rec.rightUnit === null ? "" : String(rec.rightUnit).trim();
  return right ? `${left}${leftUnit}~${right}${rightUnit}` : `${left}${leftUnit}`;
}

export function indexMedian(cell: unknown): number | null {
  if (cell && typeof cell === "object") {
    const median = (cell as Record<string, unknown>).median;
    if (typeof median === "number" && Number.isFinite(median)) return median;
    if (typeof median === "string" && median.trim() && Number.isFinite(Number(median))) return Number(median);
  }
  return null;
}

/** A plain number cell; ratios stay decimal fractions (0.169 = 16.9%), rounded to 6 digits. */
export function decimalCell(value: unknown, digits = 6): string {
  if (value === null || value === undefined || value === "") return "";
  const numeric = typeof value === "number" ? value : Number(String(value).replace(/,/g, "").trim());
  if (!Number.isFinite(numeric)) return "";
  const factor = 10 ** digits;
  return String(Math.round(numeric * factor) / factor);
}

/** Headers the 商智 gateway needs on a replay; cookies and browser-controlled headers are never copied. */
export function jdszReplayHeaders(captured: Record<string, string> | null | undefined): Record<string, string> {
  const result: Record<string, string> = {};
  for (const key of ["user-mnp", "user-mup", "uuid", "p-pin", "menucode", "resappkey", "model"]) {
    const value = captured?.[key];
    if (value) result[key] = value;
  }
  result["content-type"] = "application/json";
  result["accept"] = "application/json, text/plain, */*";
  result["x-requested-with"] = "XMLHttpRequest";
  return result;
}

/** Thrown when every requested date is newer than the last day 商智 has published (`validEndDay`).
 * The runner treats it as "not out yet", not as a failure: the day is picked up by a later backfill. */
export const JDSZ_NOT_READY_MARKER = "_NOT_READY";

function extractValidEndDay(capturedBody: Record<string, unknown> | null | undefined): string | null {
  const filters = capturedBody && typeof capturedBody.filters === "object" && capturedBody.filters !== null
    ? capturedBody.filters as Record<string, unknown>
    : null;
  const cell = filters?.validEndDay as Record<string, unknown> | undefined;
  return typeof cell?.value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(cell.value) ? cell.value : null;
}

/** Dates the 商智 page says are queryable: those on or before its own request's `filters.validEndDay`.
 * When the captured request has no usable `validEndDay`, every date is kept (behaviour unchanged). */
export function jdszReadyDates(dates: readonly string[], capturedBody: Record<string, unknown> | null | undefined): string[] {
  const validEnd = extractValidEndDay(capturedBody);
  return validEnd ? dates.filter((day) => day <= validEnd) : [...dates];
}

const RANK_LOCATE_PAGE_SIZE = 500;
const RANK_LOCATE_MAX_PAGES = 20;

async function fetchRankLocateRows(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  const hdrs = jdszReplayHeaders(captured?.headers);
  const rows: string[][] = [];
  const seen = new Set<string>();
  for (let pageNum = 1; pageNum <= RANK_LOCATE_MAX_PAGES; pageNum += 1) {
    const rowsBeforePage = rows.length;
    const raw = await withJdPageRequestTimeout("JDSZ_RANK_LOCATE", page.evaluate(
      async ([day, num, size, h, baseBody]) => {
        const base = (baseBody ?? {}) as Record<string, unknown>;
        const baseFilters = (typeof base.filters === "object" && base.filters !== null ? base.filters : {}) as Record<string, unknown>;
        const res = await fetch("https://szgateway.jd.com/api/squidajax/paasf/v1/rankLocation/offlineKeywordRank/table.ajax", {
          method: "POST",
          credentials: "include",
          headers: h,
          body: JSON.stringify({
            metrics: ["keywordUv", "skuExpoNumRank", "skuExpoNum", "clickPv", "dealOrdAmt", "dealOrdSkuNum", "skuExpoTotalNum", "skuExpoTotalNumChange", "skuExpoNumRankChange", "skuExpoNumRatio", "keywordUvChange", "analysisFlag"],
            orderBy: [{ desc: true, name: "skuExpoTotalNum" }, { desc: true, name: "skuExpoNumRatio" }],
            ...base,
            filters: {
              ...baseFilters,
              originalStartDate: { value: day, operator: "eq" },
              originalEndDate: { value: day, operator: "eq" },
              dateType: { value: "day", operator: "eq" },
            },
            outputDimensions: ["skuId", "keyword"],
            pageNum: num,
            pageSize: size,
          }),
        });
        return { status: res.status, data: await res.json().catch(() => null) };
      },
      [targetDate, pageNum, RANK_LOCATE_PAGE_SIZE, hdrs, captured?.body ?? null] as const,
    ));
    if (raw.status !== 200 || !raw.data) throw new Error(`JDSZ_RANK_LOCATE_HTTP_${raw.status}`);
    const payload = raw.data as { header?: { code?: number }; body?: unknown[] };
    if (payload.header && typeof payload.header.code === "number" && payload.header.code !== 0) {
      throw new Error(`JDSZ_RANK_LOCATE_HTTP_${payload.header.code}`);
    }
    const list = Array.isArray(payload.body) ? payload.body : [];
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      const sku = item as Record<string, unknown>;
      const skuId = unwrapMetricValue(sku.skuId);
      if (!skuId || !Array.isArray(sku.values)) continue;
      for (const entry of sku.values) {
        if (!entry || typeof entry !== "object") continue;
        const rec = entry as Record<string, unknown>;
        const keyword = unwrapMetricValue(rec.keyword);
        if (!keyword || seen.has(`${skuId}\u0001${keyword}`)) continue;
        seen.add(`${skuId}\u0001${keyword}`);
        rows.push([
          targetDate,
          skuId,
          unwrapMetricValue(sku.skuName),
          unwrapMetricValue(sku.skuImg),
          keyword,
          decimalCell(rec.skuExpoNumRank),
          decimalCell(rec.skuExpoNum),
          decimalCell(rec.skuExpoTotalNum),
          decimalCell(rec.skuExpoNumRatio),
          decimalCell(rec.clickPv),
          decimalCell(rec.dealOrdAmt, 2),
          decimalCell(rec.dealOrdSkuNum),
          decimalCell(indexMedian(rec.keywordUv)),
          indexRangeText(rec.keywordUv),
          decimalCell(rec.skuExpoNumRankChange),
        ]);
      }
    }
    // A full page can be a truncated page: only a short page proves there is nothing more.
    if (list.length < RANK_LOCATE_PAGE_SIZE) break;
    // Probed 2026-12-21: the endpoint returned all 398 SKUs for pageSize 10, so it may ignore
    // paging. A page that adds nothing new is the same list again; stop instead of refetching it.
    if (rows.length === rowsBeforePage) break;
    await page.waitForTimeout(600);
  }
  if (rows.length === 0) throw new Error("JDSZ_RANK_LOCATE_EMPTY");
  return rows;
}

/** Collects day by day, newest first: JD may no longer serve the oldest days asked for. When a
 * later (older) day is refused or empty, the finished days are returned; stopping there keeps them
 * one run with no skipped day, which the batch's date range needs. A failure on the first day, and
 * any other kind of failure (login, closed browser, timeout), is thrown. */
export async function collectRankLocateDays(options: {
  dates: readonly string[];
  fetchDay: (day: string) => Promise<string[][]>;
  wait: (ms: number) => Promise<unknown>;
}): Promise<{ rows: string[][]; dates: string[] }> {
  let rows: string[][] = [];
  const dates: string[] = [];
  for (const day of [...options.dates].sort().reverse()) {
    let dayRows: string[][];
    try {
      dayRows = await options.fetchDay(day);
    } catch (error) {
      const code = error instanceof Error ? /^JDSZ_RANK_LOCATE_(?:EMPTY|HTTP_-?\d+)/.exec(error.message)?.[0] : undefined;
      if (!code || dates.length === 0) throw error;
      console.warn(`[jdsz-rank-locate] ${day} 失败：${code}，已取完 ${dates.length} 天`);
      break;
    }
    rows = dayRows.concat(rows);
    dates.unshift(day);
    await options.wait(600);
  }
  return { rows, dates };
}

export async function runJdszShopInsightExportAndImport(options: {
  store: JdStore;
  kind: JdszShopInsightKind;
  dates: readonly string[];
  baseUrl: string;
  request?: typeof fetch;
}): Promise<JdszShopInsightImportResult> {
  if (options.dates.length === 0) throw new Error("JDSZ_SHOP_INSIGHTS_NO_DATES");
  const sortedDates = [...new Set(options.dates)].sort();
  let fetchDates = sortedDates;
  const source = SOURCE_BY_KIND[options.kind];
  const request = options.request ?? fetch;

  const collectedRows: string[][] = [];
  await withJdChromiumRunLock(
    `jdsz-${options.kind}-${options.store.storeKey}`,
    withJdCollectDeadline(`JDSZ_${options.kind.toUpperCase()}`, options.store.browser.debugPort, async () => {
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
          const captured = {
            headers: null as Record<string, string> | null,
            body: null as Record<string, unknown> | null,
          };
          const capturePattern = jdszInsightCapturePattern(options.kind);
          if (capturePattern) {
            page.on("request", (req) => {
              tryCaptureJdszPostRequest(capturePattern, req, captured);
            });
          }
          await page.goto(PAGE_URL_BY_KIND[options.kind], { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(3500);
          await verifyJdszShopIdentity(page, options.store);
          if (options.kind === "rank_locate") {
            // The page sends its own table request a few seconds after load; replays are based on it.
            for (let waited = 0; waited < 12_000 && !captured.headers; waited += 500) await page.waitForTimeout(500);
            // The rank page itself defaults to the day before yesterday: yesterday may not be out at 10:00.
            fetchDates = jdszReadyDates(sortedDates, captured.body);
            if (fetchDates.length === 0) throw new Error(`JDSZ_RANK_LOCATE${JDSZ_NOT_READY_MARKER}`);
          } else if (options.kind === "search_words") {
            fetchDates = await waitForSearchWordsReadyDates({
              sortedDates,
              hasCapturedHeaders: () => captured.headers !== null,
              getCapturedBody: () => captured.body,
              getPageUrl: () => page.url(),
              wait: (ms) => page.waitForTimeout(ms),
            });
          }
          if (options.kind === "rank_locate") {
            const collected = await collectRankLocateDays({
              dates: fetchDates,
              fetchDay: (day) => fetchRankLocateRows(page, day, captured),
              wait: (ms) => page.waitForTimeout(ms),
            });
            collectedRows.push(...collected.rows);
            fetchDates = collected.dates;
          } else for (const day of fetchDates) {
            if (options.kind === "trade_overview") {
              collectedRows.push(await fetchTradeOverviewRow(page, day, captured));
            } else if (options.kind === "traffic_source") {
              collectedRows.push(...(await fetchTrafficSourceRows(page, day, captured)));
            } else {
              collectedRows.push(...(await fetchSearchWordsRows(page, day, captured)));
            }
          }
        } finally {
          await browser.close();
        }
      } finally {
        await closeChromeBrowser(options.store.browser.debugPort).catch(() => {});
      }
    }),
  );

  const headers = options.kind === "trade_overview"
    ? ["日期", "浏览量", "访客数", "成交金额", "成交客户数", "成交单量", "成交商品件数", "加购客户数", "加购商品件数", "平均停留时长", "成交转化率", "同行同级均值"]
    : options.kind === "traffic_source"
      ? ["日期", "流量来源", "引入商详浏览量", "引入商详访客数", "引入成交客户数", "引入成交金额", "访客-成交转化率", "UV价值"]
      : options.kind === "rank_locate"
        ? ["日期", "商品SKU", "商品名称", "商品主图", "关键词", "商品排名", "曝光量", "关键词总曝光", "曝光占比", "点击量", "成交金额", "成交件数", "搜索人气指数", "搜索人气区间", "商智排名变化"]
        : ["日期", "场景", "搜索词", "搜索人数", "曝光次数", "曝光人数", "点击次数", "点击人数", "成交金额", "成交单量", "成交件数", "成交人数", "搜索点击率", "搜索转化率", "成交客单价"];

  const startDate = fetchDates[0]!;
  const endDate = fetchDates[fetchDates.length - 1]!;
  const csvText = buildCsv(headers, collectedRows);
  const bytes = Buffer.from(csvText, "utf8");
  const rawFileSha256 = createHash("sha256").update(bytes).digest("hex");
  const downloadDir = path.join(options.store.browser.downloadDir, options.kind);
  await mkdir(downloadDir, { recursive: true });
  const fileName = `${source}_${startDate}_${endDate}.csv`;
  const filePath = path.join(downloadDir, fileName);
  await writeFile(filePath, bytes);

  const imported = await importNetshopCsv({
    baseUrl: options.baseUrl,
    request,
    source,
    shopName: options.store.shopName,
    startDate,
    endDate,
    fileName,
    bytes,
    failureCode: `JDSZ_${options.kind.toUpperCase()}_IMPORT_FAILED`,
  });
  return {
    status: imported.status,
    batchId: imported.batchId,
    rowCount: imported.rowCount ?? collectedRows.length,
    rawFileSha256,
    filePath,
  };
}

/** POSTs one CSV to the local netshop import and requires an `imported`/`duplicate` result with a batch id. */
export async function importNetshopCsv(options: {
  baseUrl: string;
  request?: typeof fetch;
  source: string;
  shopName: string;
  startDate: string;
  endDate: string;
  fileName: string;
  bytes: Uint8Array;
  failureCode: string;
}): Promise<{ status: "imported" | "duplicate"; batchId: string; rowCount: number | undefined }> {
  const request = options.request ?? fetch;
  const form = new FormData();
  form.set("source", options.source);
  form.set("platform", "京东");
  form.set("shop_name", options.shopName);
  form.set("expected_start_date", options.startDate);
  form.set("expected_end_date", options.endDate);
  form.set("file", new File([options.bytes as BlobPart], options.fileName, { type: "text/csv;charset=utf-8" }));

  const response = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import`, {
    method: "POST",
    body: form,
    signal: AbortSignal.timeout(120_000),
  });
  const body = (await response.json().catch(() => null)) as {
    ok?: boolean;
    status?: string;
    message?: string;
    batch?: { id?: string; rowCount?: number };
  } | null;
  if (!response.ok || !body?.ok || (body.status !== "imported" && body.status !== "duplicate") || !body.batch?.id) {
    throw new Error(`${options.failureCode}: ${body?.message ?? `HTTP ${response.status}`}`);
  }
  return { status: body.status, batchId: body.batch.id, rowCount: body.batch.rowCount };
}
