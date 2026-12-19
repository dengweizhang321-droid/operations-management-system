import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";

export type JdszShopInsightKind = "trade_overview" | "traffic_source" | "search_words";

export type JdszShopInsightImportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  rawFileSha256: string;
  filePath: string;
};

const SOURCE_BY_KIND: Record<JdszShopInsightKind, "jd_shop_overview" | "jd_traffic_source" | "jd_search_words"> = {
  trade_overview: "jd_shop_overview",
  traffic_source: "jd_traffic_source",
  search_words: "jd_search_words",
};

const PAGE_URL_BY_KIND: Record<JdszShopInsightKind, string> = {
  trade_overview: "https://jdsz.jd.com/szweb/view/tradeAnalysis/tradeSummary.html",
  traffic_source: "https://jdsz.jd.com/szweb/view/view-source/view-flow.html",
  search_words: "https://jdsz.jd.com/squidweb/view/flow/searchKeywordAnalysis.html",
};

function csvEscape(value: string) {
  if (/[",\r\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

function listIsoDates(startDate: string, endDate: string): string[] {
  const result: string[] = [];
  const cursor = new Date(`${startDate}T00:00:00Z`);
  const end = new Date(`${endDate}T00:00:00Z`);
  while (cursor <= end) {
    result.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  return result;
}

export async function readJdszShopInsightCoverage(options: {
  baseUrl: string;
  store: Pick<JdStore, "shopName">;
  kind: JdszShopInsightKind;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  const source = SOURCE_BY_KIND[options.kind];
  const request = options.request ?? fetch;
  const params = new URLSearchParams({
    source,
    platform: "京东",
    shop: options.store.shopName,
    page: "1",
    pageSize: "100",
  });
  const response = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import?${params}`, {
    signal: AbortSignal.timeout(30_000),
  });
  if (!response.ok) {
    throw new Error(`JDSZ_INSIGHT_COVERAGE_HTTP_${response.status}`);
  }
  const body = (await response.json()) as {
    batches?: Array<{ status?: string; dateMin?: string | null; dateMax?: string | null; rowCount?: number }>;
  };
  const expected = listIsoDates(options.startDate, options.endDate);
  const covered = new Set<string>();
  for (const batch of body.batches ?? []) {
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

function buildCsv(headers: readonly string[], rows: readonly (readonly (string | number | null | undefined)[])[]): string {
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

async function fetchTradeOverviewRow(page: import("playwright-core").Page, targetDate: string) {
  const raw = await page.evaluate(async (day: string) => {
    const res = await fetch("https://szgateway.jd.com/api/lowcode/tradeSummary/summary/getSummary.ajax", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json;charset=UTF-8" },
      body: JSON.stringify({
        realtime: false,
        interval: "DAY",
        dateType: "day",
        channel: "all",
        startDate: day,
        endDate: day,
        date: day,
      }),
    });
    return { status: res.status, data: await res.json().catch(() => null) };
  }, targetDate);
  if (raw.status !== 200 || !raw.data) {
    throw new Error(`JDSZ_TRADE_OVERVIEW_HTTP_${raw.status}`);
  }
  const content = (raw.data as { content?: Record<string, unknown>; data?: Record<string, unknown> }).content
    ?? (raw.data as { data?: Record<string, unknown> }).data
    ?? (raw.data as Record<string, unknown>);
  if (!content || typeof content !== "object") {
    throw new Error("JDSZ_TRADE_OVERVIEW_EMPTY");
  }
  return [
    targetDate,
    unwrapMetricValue(content.PV ?? content.pv ?? content.pageViews),
    unwrapMetricValue(content.UV ?? content.uv ?? content.visitors),
    unwrapMetricValue(content.OrdAmt ?? content.ordAmt ?? content.transactionAmount ?? content.gmv),
    unwrapMetricValue(content.OrdCustNum ?? content.ordCustNum ?? content.buyers),
    unwrapMetricValue(content.OrdNum ?? content.ordNum ?? content.orders),
    unwrapMetricValue(content.OrdProNum ?? content.ordProNum ?? content.quantity),
    unwrapMetricValue(content.AddCartCustNum ?? content.addCartCustNum),
    unwrapMetricValue(content.AddCartProNum ?? content.addCartProNum),
    unwrapMetricValue(content.AvgStayTime ?? content.avgStayTime),
    unwrapMetricValue(content.OrdRate ?? content.ordRate ?? content.conversionRate),
    unwrapMetricValue(content.IndAvgOrdAmt ?? content.indAvgOrdAmt ?? content.industryAvg),
  ];
}

async function fetchTrafficSourceRows(page: import("playwright-core").Page, targetDate: string) {
  const raw = await page.evaluate(async (day: string) => {
    const res = await fetch("https://szgateway.jd.com/api/lowcode/flowSource/sourceTable/table.ajax", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json;charset=UTF-8" },
      body: JSON.stringify({
        realtime: false,
        interval: "DAY",
        dateType: "day",
        channel: "all",
        startDate: day,
        endDate: day,
        date: day,
        pageIndex: 1,
        pageSize: 100,
      }),
    });
    return { status: res.status, data: await res.json().catch(() => null) };
  }, targetDate);
  if (raw.status !== 200 || !raw.data) {
    throw new Error(`JDSZ_TRAFFIC_SOURCE_HTTP_${raw.status}`);
  }
  const payload = raw.data as { content?: { data?: unknown[]; rows?: unknown[] }; data?: unknown[] };
  const list = Array.isArray(payload.content?.data)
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
    const name = unwrapMetricValue(rec.channelName ?? rec.sourceName ?? rec.flowSourceName ?? rec.name ?? rec["流量来源"]);
    if (!name) continue;
    rows.push([
      targetDate,
      name,
      unwrapMetricValue(rec.pv ?? rec.PV ?? rec.detailPv ?? rec["引入商详浏览量"]),
      unwrapMetricValue(rec.uv ?? rec.UV ?? rec.detailUv ?? rec["引入商详访客数"]),
      unwrapMetricValue(rec.ordCustNum ?? rec.OrdCustNum ?? rec["引入成交客户数"]),
      unwrapMetricValue(rec.ordAmt ?? rec.OrdAmt ?? rec["引入成交金额"]),
      unwrapMetricValue(rec.ordRate ?? rec.OrdRate ?? rec["访客-成交转化率"]),
      unwrapMetricValue(rec.uvValue ?? rec.UVValue ?? rec["UV价值"]),
    ]);
  }
  if (rows.length === 0) throw new Error("JDSZ_TRAFFIC_SOURCE_EMPTY");
  return rows;
}

async function fetchSearchWordsRows(page: import("playwright-core").Page, targetDate: string) {
  const raw = await page.evaluate(async (day: string) => {
    const res = await fetch("https://szgateway.jd.com/api/squidajax/paasf/v1/searchKeywordAnalysis/offlineKeywordRank/table.ajax", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json;charset=UTF-8" },
      body: JSON.stringify({
        dateType: "day",
        startDate: day,
        endDate: day,
        date: day,
        channel: "all",
        pageNo: 1,
        pageSize: 200,
      }),
    });
    return { status: res.status, data: await res.json().catch(() => null) };
  }, targetDate);
  if (raw.status !== 200 || !raw.data) {
    throw new Error(`JDSZ_SEARCH_WORDS_HTTP_${raw.status}`);
  }
  const payload = raw.data as { content?: { data?: unknown[]; list?: unknown[] }; data?: { list?: unknown[] } | unknown[] };
  const list = Array.isArray(payload.content?.data)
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
      unwrapMetricValue(rec.sceneName ?? rec.scene ?? rec.wordType ?? rec["场景"]) || "店外搜索",
      keyword,
      unwrapMetricValue(rec.searchUsers ?? rec.searchUv ?? rec["搜索人数"]),
      unwrapMetricValue(rec.impressions ?? rec.expoPv ?? rec["曝光次数"]),
      unwrapMetricValue(rec.expoUv ?? rec["曝光人数"]),
      unwrapMetricValue(rec.clicks ?? rec.clickPv ?? rec["点击次数"]),
      unwrapMetricValue(rec.clickUv ?? rec["点击人数"]),
      unwrapMetricValue(rec.ordAmt ?? rec.transactionAmount ?? rec["成交金额"]),
      unwrapMetricValue(rec.ordNum ?? rec.transactionOrders ?? rec["成交单量"]),
      unwrapMetricValue(rec.ordProNum ?? rec.transactionQuantity ?? rec["成交件数"]),
      unwrapMetricValue(rec.ordCustNum ?? rec.transactionCustomers ?? rec["成交人数"]),
      unwrapMetricValue(rec.ctr ?? rec.searchCtr ?? rec["搜索点击率"]),
      unwrapMetricValue(rec.cvr ?? rec.searchCvr ?? rec["搜索转化率"]),
      unwrapMetricValue(rec.avgPrice ?? rec.orderAvgPrice ?? rec["成交客单价"]),
    ]);
  }
  if (rows.length === 0) throw new Error("JDSZ_SEARCH_WORDS_EMPTY");
  return rows;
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
  const startDate = sortedDates[0]!;
  const endDate = sortedDates[sortedDates.length - 1]!;
  const source = SOURCE_BY_KIND[options.kind];
  const request = options.request ?? fetch;

  const collectedRows: string[][] = [];
  await withJdChromiumRunLock(
    `jdsz-${options.kind}-${options.store.storeKey}`,
    async () => {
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
          await page.goto(PAGE_URL_BY_KIND[options.kind], { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(2500);
          await verifyJdszShopIdentity(page, options.store);
          for (const day of sortedDates) {
            if (options.kind === "trade_overview") {
              collectedRows.push(await fetchTradeOverviewRow(page, day));
            } else if (options.kind === "traffic_source") {
              collectedRows.push(...(await fetchTrafficSourceRows(page, day)));
            } else {
              collectedRows.push(...(await fetchSearchWordsRows(page, day)));
            }
          }
        } finally {
          await browser.close();
        }
      } finally {
        await closeChromeBrowser(options.store.browser.debugPort).catch(() => {});
      }
    },
  );

  const headers = options.kind === "trade_overview"
    ? ["日期", "浏览量", "访客数", "成交金额", "成交客户数", "成交单量", "成交商品件数", "加购客户数", "加购商品件数", "平均停留时长", "成交转化率", "同行同级均值"]
    : options.kind === "traffic_source"
      ? ["日期", "流量来源", "引入商详浏览量", "引入商详访客数", "引入成交客户数", "引入成交金额", "访客-成交转化率", "UV价值"]
      : ["日期", "场景", "搜索词", "搜索人数", "曝光次数", "曝光人数", "点击次数", "点击人数", "成交金额", "成交单量", "成交件数", "成交人数", "搜索点击率", "搜索转化率", "成交客单价"];

  const csvText = buildCsv(headers, collectedRows);
  const bytes = Buffer.from(csvText, "utf8");
  const rawFileSha256 = createHash("sha256").update(bytes).digest("hex");
  const downloadDir = path.join(options.store.browser.downloadDir, options.kind);
  await mkdir(downloadDir, { recursive: true });
  const fileName = `${source}_${startDate}_${endDate}.csv`;
  const filePath = path.join(downloadDir, fileName);
  await writeFile(filePath, bytes);

  const form = new FormData();
  form.set("source", source);
  form.set("platform", "京东");
  form.set("shop_name", options.store.shopName);
  form.set("expected_start_date", startDate);
  form.set("expected_end_date", endDate);
  form.set("file", new File([bytes], fileName, { type: "text/csv;charset=utf-8" }));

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
    throw new Error(`JDSZ_${options.kind.toUpperCase()}_IMPORT_FAILED: ${body?.message ?? `HTTP ${response.status}`}`);
  }
  return {
    status: body.status,
    batchId: body.batch.id,
    rowCount: body.batch.rowCount ?? collectedRows.length,
    rawFileSha256,
    filePath,
  };
}
