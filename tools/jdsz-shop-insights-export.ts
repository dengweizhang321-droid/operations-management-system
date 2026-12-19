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
    items?: Array<{ status?: string; dateMin?: string | null; dateMax?: string | null; rowCount?: number }>;
    batches?: Array<{ status?: string; dateMin?: string | null; dateMax?: string | null; rowCount?: number }>;
  };
  const expected = listIsoDates(options.startDate, options.endDate);
  const covered = new Set<string>();
  for (const batch of body.items ?? body.batches ?? []) {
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

async function fetchTradeOverviewRow(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  const hdrs = captured?.headers ?? {};
  const prevDate = previousIsoDate(targetDate);
  const raw = await page.evaluate(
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
  );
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
  const raw = await page.evaluate(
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
  );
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

async function fetchSearchWordsRows(
  page: import("playwright-core").Page,
  targetDate: string,
  captured?: { headers: Record<string, string> | null; body: Record<string, unknown> | null },
) {
  const hdrs = captured?.headers ?? {};
  const prevDate = previousIsoDate(targetDate);
  const rows: string[][] = [];
  for (const [sceneCode, sceneName] of [[1, "店外搜索"], [2, "店内搜索"]] as const) {
    const raw = await page.evaluate(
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
          headers: {
            "content-type": "application/json",
            accept: "application/json, text/plain, */*",
            "x-requested-with": "XMLHttpRequest",
            "user-mnp": h["user-mnp"] ?? "",
            "user-mup": h["user-mup"] ?? "",
            uuid: h["uuid"] ?? "",
            model: h["model"] ?? "offlineKeywordRank",
            menucode: h["menucode"] ?? "searchKeywordAnalysis",
            resappkey: h["resappkey"] ?? "sr-squid",
          },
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
    );
    if (raw.status !== 200 || !raw.data) {
      throw new Error(`JDSZ_SEARCH_WORDS_HTTP_${raw.status}`);
    }
    const payload = raw.data as {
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
          const captured = {
            headers: null as Record<string, string> | null,
            body: null as Record<string, unknown> | null,
          };
          const capturePattern = options.kind === "trade_overview"
            ? "tradeSummary/summary/getSummary.ajax"
            : options.kind === "traffic_source"
              ? "flowSource/sourceTable/table.ajax"
              : "offlineKeywordRank/table.ajax";
          if (capturePattern) {
            page.on("request", (req) => {
              if (req.url().includes(capturePattern) && !captured.headers) {
                captured.headers = req.headers();
                try {
                  captured.body = JSON.parse(req.postData() ?? "{}");
                } catch {
                  captured.body = null;
                }
              }
            });
          }
          await page.goto(PAGE_URL_BY_KIND[options.kind], { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(3500);
          await verifyJdszShopIdentity(page, options.store);
          for (const day of sortedDates) {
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
