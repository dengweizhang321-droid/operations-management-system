import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";

export type JdszB2bAccountBrowser = {
  executablePath: string;
  userDataDir: string;
  profileDir?: string;
  profileName: string;
  debugPort: number;
  downloadDir?: string;
};

export type JdszB2bAccount = {
  accountKey: string;
  accountName: string;
  supplierCode: string;
  supplierName: string;
  browser: JdszB2bAccountBrowser;
};

export type JdszB2bRow = {
  businessDate: string;
  shopName: string;
  shopType: string;
  skuId: string;
  productName: string;
  brand: string;
  category1: string;
  category2: string;
  category3: string;
  province: string;
  city: string;
  bu: string;
  dealUsers: number;
  dealOrders: number;
  dealQuantity: number;
  dealAmount: number;
};

export type JdszB2bImportResult = {
  status: "imported" | "duplicate" | "empty";
  shopName: string;
  batchId: string;
  rowCount: number;
  rawFileSha256: string;
  filePath: string;
  coveredDates: string[];
};

const B2B_RECOMMEND_LIST_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-temp.html";
const B2B_REPORT_PAGE_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-detail-temp.html?reportName=enterprisesPro&brand=%2Fbrand%2FreportCenter%2FdownLoadReport.html";
const B2B_API_BASE =
  "https://jdsz.jd.com/brand/reportCenter/recommendReport/getEnterprisesProPreviewData.ajax";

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

function numVal(value: unknown): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const parsed = Number(String(value ?? "").replace(/,/g, "").trim());
  return Number.isFinite(parsed) ? parsed : 0;
}

function textVal(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

export function buildJdszB2bCsv(rows: readonly JdszB2bRow[]): string {
  const headers = [
    "日期",
    "店铺名称",
    "店铺类型",
    "SKU",
    "商品名称",
    "品牌",
    "一级类目",
    "二级类目",
    "三级类目",
    "省份",
    "城市",
    "业务类型",
    "出库人数",
    "出库单量",
    "出库商品件数",
    "出库金额",
  ];
  const lines = [headers.join(",")];
  for (const row of rows) {
    lines.push(
      [
        row.businessDate,
        row.shopName,
        row.shopType,
        row.skuId,
        row.productName,
        row.brand,
        row.category1,
        row.category2,
        row.category3,
        row.province,
        row.city,
        row.bu,
        String(row.dealUsers),
        String(row.dealOrders),
        String(row.dealQuantity),
        row.dealAmount.toFixed(2),
      ]
        .map(csvEscape)
        .join(","),
    );
  }
  return `\uFEFF${lines.join("\n")}\n`;
}

export async function readJdszB2bCoverage(options: {
  baseUrl: string;
  shopName?: string;
  startDate: string;
  endDate: string;
  request?: typeof fetch;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  const request = options.request ?? fetch;
  const params = new URLSearchParams({
    source: "jd_b2b",
    platform: "京东",
    page: "1",
    pageSize: "100",
  });
  if (options.shopName) params.set("shop", options.shopName);
  const response = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import?${params}`, {
    signal: AbortSignal.timeout(30_000),
  });
  if (!response.ok) {
    throw new Error(`JDSZ_B2B_COVERAGE_HTTP_${response.status}`);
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

export function parseJdszB2bApiRows(raw: unknown, fallbackDate: string, fallbackShopName: string): JdszB2bRow[] {
  const obj = raw as { content?: { Data?: Array<Record<string, unknown>> }; data?: Array<Record<string, unknown>> };
  const list = Array.isArray(obj?.content?.Data)
    ? obj.content.Data
    : Array.isArray(obj?.data)
      ? obj.data
      : [];
  const rows: JdszB2bRow[] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const skuId = textVal(item.SKU ?? item.sku ?? item.skuId);
    const productName = textVal(item.ProName ?? item.proName ?? item.productName);
    if (!skuId && !productName) continue;
    const rawTime = textVal(item.Time ?? item.date ?? item.businessDate);
    const dateMatch = rawTime.match(/(\d{4}-\d{2}-\d{2})/);
    rows.push({
      businessDate: dateMatch ? dateMatch[1]! : fallbackDate,
      shopName: textVal(item.ShopName ?? item.shopName) || fallbackShopName,
      shopType: textVal(item.ShopType ?? item.shopType) || "自营",
      skuId,
      productName,
      brand: textVal(item.Brand ?? item.brand),
      category1: textVal(item.FirstCategoryName ?? item.firstCategoryName),
      category2: textVal(item.SecondCategoryName ?? item.secondCategoryName),
      category3: textVal(item.ThirdCategoryName ?? item.thirdCategoryName),
      province: textVal(item.ProvinceName ?? item.provinceName),
      city: textVal(item.CityName ?? item.cityName),
      bu: textVal(item.BU ?? item.bu),
      dealUsers: Math.round(numVal(item.DealUser ?? item.dealUser)),
      dealOrders: Math.round(numVal(item.DealNum ?? item.dealNum)),
      dealQuantity: Math.round(numVal(item.DealProNum ?? item.dealProNum)),
      dealAmount: Math.round(numVal(item.DealAmt ?? item.dealAmt) * 100) / 100,
    });
  }
  return rows;
}

export async function runJdszB2bExportAndImport(options: {
  account: JdszB2bAccount;
  startDate: string;
  endDate: string;
  baseUrl: string;
  artifactDir: string;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
}): Promise<JdszB2bImportResult> {
  const dates = listIsoDates(options.startDate, options.endDate);
  if (!dates.length) throw new Error("JDSZ_B2B_EMPTY_DATE_RANGE");
  const request = options.request ?? fetch;
  const fallbackShopName = options.account.accountName || "志高商用厨电京东自营旗舰店";

  const collected = await withJdChromiumRunLock("jd-b2b", async () => {
    const launched = await launchDedicatedChrome({
      executablePath: options.account.browser.executablePath,
      profileDirectory: options.account.browser.userDataDir || options.account.browser.profileDir || "",
      profileName: options.account.browser.profileName,
      port: options.account.browser.debugPort,
      headless: true,
      startUrl: "about:blank",
    });
    if (!launched) {
      throw new Error(`JD_CHROME_PORT_BUSY: 端口 ${options.account.browser.debugPort} 已被占用`);
    }
    try {
      const browser = await connectPlaywrightBrowser(options.account.browser.debugPort);
      try {
        const ctx = browser.contexts()[0];
        const page = await openOwnedJdPage(browser);
        let detailPage: typeof page | null = null;
        try {
          await page.setViewportSize({ width: 1440, height: 1000 });
          await page.goto(B2B_RECOMMEND_LIST_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(4_500);
          const currentUrl = page.url();
          if (/passport\.jd\.com|login\.jd\.com/i.test(currentUrl)) {
            throw new Error(`JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: 商智企业购未登录 (${currentUrl})`);
          }

          let capturedUrl = "";
          let capturedHeaders: Record<string, string> = {};
          const captureRequest = (req: { url: () => string; headers: () => Record<string, string> }) => {
            if (/getEnterprisesProPreviewData\.ajax/i.test(req.url()) && !capturedUrl) {
              capturedUrl = req.url();
              const headers = { ...req.headers() };
              delete headers.cookie;
              delete headers.host;
              delete headers["content-length"];
              capturedHeaders = headers;
            }
          };

          const recommendFrame = page.frames().find((f) => f.url().includes("recommendReport.html"));
          if (recommendFrame && ctx) {
            const popupPromise = ctx.waitForEvent("page", { timeout: 10_000 }).catch(() => null);
            await recommendFrame.evaluate(() => {
              const cards = document.querySelectorAll(".report-container-list");
              for (let i = 0; i < cards.length; i += 1) {
                const text = cards[i]?.textContent || "";
                if (text.includes("企业购") && text.includes("商品明细报表")) {
                  const nodes = cards[i]!.querySelectorAll("button, a, span, div");
                  for (let j = nodes.length - 1; j >= 0; j -= 1) {
                    if ((nodes[j]?.textContent || "").trim() === "查看详情") {
                      (nodes[j] as HTMLElement).click();
                      return;
                    }
                  }
                }
              }
            });
            detailPage = await popupPromise;
          }

          const activePage = detailPage ?? page;
          activePage.on("request", captureRequest);
          if (detailPage) {
            await detailPage.waitForTimeout(5_500);
            if (!capturedUrl) {
              await detailPage.reload({ waitUntil: "domcontentloaded", timeout: 45_000 });
              await detailPage.waitForTimeout(5_000);
            }
          } else {
            await page.goto(B2B_REPORT_PAGE_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
            await page.waitForTimeout(5_000);
          }

          const allRows: JdszB2bRow[] = [];
          for (const date of dates) {
            if (options.onProgress) await options.onProgress();
            let requestUrl: string;
            if (capturedUrl) {
              const parsed = new URL(capturedUrl);
              parsed.searchParams.set("startDate", date);
              parsed.searchParams.set("endDate", date);
              parsed.searchParams.set("date", date);
              requestUrl = parsed.toString();
            } else {
              const params = new URLSearchParams({
                startDate: date,
                endDate: date,
                date,
                brandId: "all",
                thirdCategoryId: "all",
                provinceId: "all",
                cityId: "all",
                formFlag: "",
                projectId: "100146",
                secondSourceId: "2002",
                skuId: "",
                firstBuTypeId: "",
                secondBuTypeId: "",
                isRdc: "0",
                saleChannal: "1",
                proType: "SKU",
                dateType: "",
              });
              requestUrl = `${B2B_API_BASE}?${params.toString()}`;
            }
            const response = await activePage.request.get(requestUrl, {
              headers: {
                accept: "*/*",
                referer: "https://jdsz.jd.com/brand/reportCenter/downLoadReport.html",
                "x-requested-with": "XMLHttpRequest",
                ...capturedHeaders,
              },
              timeout: 30_000,
            });
            if (!response.ok()) {
              throw new Error(`JDSZ_B2B_API_HTTP_${response.status()}_${date}`);
            }
            const body = (await response.json()) as { status?: number; message?: string; content?: { Data?: unknown[] } };
            if (body?.status !== undefined && body.status !== 0 && body.status !== 200) {
              throw new Error(`JDSZ_B2B_API_ERROR_${body.status}_${body.message ?? "unknown"}`);
            }
            allRows.push(...parseJdszB2bApiRows(body, date, fallbackShopName));
          }
          return allRows;
        } finally {
          await detailPage?.close().catch(() => undefined);
          await page.close().catch(() => undefined);
        }
      } finally {
        await browser.close().catch(() => undefined);
      }
    } finally {
      await closeChromeBrowser(options.account.browser.debugPort).catch(() => undefined);
    }
  });

  await mkdir(options.artifactDir, { recursive: true });
  const fileName = `jdsz-b2b-${options.account.accountKey}-${options.startDate}_${options.endDate}.csv`;
  const filePath = path.join(options.artifactDir, fileName);

  if (collected.length === 0) {
    return {
      status: "empty",
      shopName: fallbackShopName,
      batchId: "",
      rowCount: 0,
      rawFileSha256: "",
      filePath,
      coveredDates: [],
    };
  }

  // Group by actual ShopName returned by JDSZ brand report (normally single shop: 志高商用厨电京东自营旗舰店).
  const byShop = new Map<string, JdszB2bRow[]>();
  for (const row of collected) {
    const key = row.shopName || fallbackShopName;
    const list = byShop.get(key) ?? [];
    list.push(row);
    byShop.set(key, list);
  }

  let primaryShop = fallbackShopName;
  let lastStatus: "imported" | "duplicate" = "duplicate";
  let lastBatchId = "";
  let totalRows = 0;
  let lastSha = "";

  for (const [shopName, rows] of byShop.entries()) {
    primaryShop = shopName;
    const csvText = buildJdszB2bCsv(rows);
    const bytes = Buffer.from(csvText, "utf8");
    const sha = createHash("sha256").update(bytes).digest("hex");
    await writeFile(filePath, bytes);

    const form = new FormData();
    form.append("file", new Blob([bytes], { type: "text/csv" }), fileName);
    form.append("source", "jd_b2b");
    form.append("platform", "京东");
    form.append("shop_name", shopName);
    form.append("expected_start_date", options.startDate);
    form.append("expected_end_date", options.endDate);
    form.append("note", `autoimport jd_b2b ${options.startDate}..${options.endDate}`);

    const importResp = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import`, {
      method: "POST",
      body: form,
      signal: AbortSignal.timeout(60_000),
    });
    const importJson = (await importResp.json().catch(() => null)) as {
      status?: string;
      batchId?: string;
      rowCount?: number;
      error?: string;
      message?: string;
    } | null;
    if (!importResp.ok) {
      throw new Error(`JDSZ_B2B_IMPORT_HTTP_${importResp.status}: ${importJson?.message ?? importJson?.error ?? "failed"}`);
    }
    const status = importJson?.status === "duplicate" ? "duplicate" : "imported";
    if (status === "imported") lastStatus = "imported";
    lastBatchId = String(importJson?.batchId ?? "");
    totalRows += Number(importJson?.rowCount ?? rows.length);
    lastSha = sha;
  }

  return {
    status: lastStatus,
    shopName: primaryShop,
    batchId: lastBatchId,
    rowCount: totalRows,
    rawFileSha256: lastSha,
    filePath,
    coveredDates: [...new Set(collected.map((row) => row.businessDate))].sort(),
  };
}
