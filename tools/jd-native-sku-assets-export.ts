import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { type JdStore } from "../lib/jd/store-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";

export type JdNativeSkuAssetRow = {
  skuId: string;
  spuId: string;
  productName: string;
  merchantSku: string;
  imageUrl: string;
  color: string;
  saleAttribute: string;
  model: string;
  brand: string;
  category: string;
  status: string;
  jdPrice: string;
  arrivalPrice: string;
  stockNum: string;
  shortTitle: string;
  itemUrl: string;
  goodRate: string;
  commentCount: string;
  healthScore: string;
};

export type JdNativeSkuAssetsImportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  spuCount: number;
  rawFileSha256: string;
  filePath: string;
};

const WARE_LIST_URL = "https://wares-jdm.jd.com/ware/wareList?activeTab=OnsaleWare&businessModel=0";

function csvEscape(value: string) {
  if (/[",\r\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

function cleanText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

export function normalizeJdImageUrl(raw: unknown): string {
  const text = cleanText(raw);
  if (!text) return "";
  if (/^https?:\/\//i.test(text)) return text;
  if (text.startsWith("//")) return `https:${text}`;
  const trimmed = text.replace(/^\/+/, "");
  if (trimmed.startsWith("jfs/")) {
    return `https://img10.360buyimg.com/n1/${trimmed}`;
  }
  return `https://img10.360buyimg.com/n1/${trimmed}`;
}

export function buildJdNativeSkuAssetsCsv(rows: readonly JdNativeSkuAssetRow[]): string {
  const headers = [
    "SKU",
    "SPU",
    "商品名称",
    "商家SKU",
    "商品主图",
    "颜色",
    "销售属性",
    "型号",
    "品牌",
    "商品类目",
    "商品状态",
    "京东价",
    "到手价",
    "库存",
    "短标题",
    "商品链接",
    "好评率",
    "评价数",
    "信息质量分",
  ];
  const lines = [headers.join(",")];
  for (const row of rows) {
    lines.push(
      [
        row.skuId,
        row.spuId,
        row.productName,
        row.merchantSku,
        row.imageUrl,
        row.color,
        row.saleAttribute,
        row.model,
        row.brand,
        row.category,
        row.status,
        row.jdPrice,
        row.arrivalPrice,
        row.stockNum,
        row.shortTitle,
        row.itemUrl,
        row.goodRate,
        row.commentCount,
        row.healthScore,
      ]
        .map(csvEscape)
        .join(","),
    );
  }
  return `\uFEFF${lines.join("\n")}\n`;
}

function formatStatusLabel(code: unknown): string {
  const text = cleanText(code);
  if (text === "4") return "在售";
  if (text === "2") return "待售";
  if (text === "1") return "草稿";
  if (text === "8") return "回收站";
  return text || "在售";
}

function extractSaleAliases(sku: Record<string, unknown>): string[] {
  if (Array.isArray(sku.saleAttrAlias) && sku.saleAttrAlias.length > 0) {
    return sku.saleAttrAlias.map((v) => cleanText(v)).filter(Boolean);
  }
  if (Array.isArray(sku.saleAttrs)) {
    const out: string[] = [];
    for (const attr of sku.saleAttrs) {
      if (!attr || typeof attr !== "object") continue;
      const aliases = (attr as { attrValueAlias?: unknown[] }).attrValueAlias;
      if (Array.isArray(aliases)) {
        for (const a of aliases) {
          const t = cleanText(a);
          if (t) out.push(t);
        }
      }
    }
    return out;
  }
  return [];
}

export function mapJdSkuItemToAssetRow(
  spu: Record<string, unknown>,
  sku: Record<string, unknown>,
): JdNativeSkuAssetRow | null {
  const skuId = cleanText(sku.skuId);
  const spuId = cleanText(sku.productId ?? spu.productId);
  if (!skuId) return null;
  const aliases = extractSaleAliases(sku);
  const priceDetail = (sku.priceDetailVO && typeof sku.priceDetailVO === "object"
    ? sku.priceDetailVO
    : {}) as Record<string, unknown>;
  const featureMap = (sku.skuFeatureMap && typeof sku.skuFeatureMap === "object"
    ? sku.skuFeatureMap
    : {}) as Record<string, unknown>;
  const commentSummary = (sku.commentSummaryVO && typeof sku.commentSummaryVO === "object"
    ? sku.commentSummaryVO
    : {}) as Record<string, unknown>;
  const healthScore = (sku.healthScoreVO && typeof sku.healthScoreVO === "object"
    ? sku.healthScoreVO
    : {}) as Record<string, unknown>;
  const brandVo = (spu.brandVO && typeof spu.brandVO === "object"
    ? spu.brandVO
    : {}) as Record<string, unknown>;
  const shopCategories = Array.isArray(spu.shopCategoryPath)
    ? spu.shopCategoryPath.map((v) => cleanText(v)).filter(Boolean)
    : [];

  return {
    skuId,
    spuId,
    productName: cleanText(sku.skuName) || cleanText(spu.productName),
    merchantSku: cleanText(sku.outerId) || cleanText(sku.itemNum) || cleanText(spu.itemNum),
    imageUrl: normalizeJdImageUrl(sku.skuImage ?? spu.logo),
    color: aliases[0] ?? "",
    saleAttribute: aliases.join(" / "),
    model: cleanText(spu.model),
    brand: cleanText(brandVo.brandName),
    category: shopCategories[0] ?? "",
    status: formatStatusLabel(sku.skuStatus ?? spu.productState),
    jdPrice: cleanText(priceDetail.jdPrice ?? sku.jdPrice),
    arrivalPrice: cleanText(priceDetail.inclusiveArrivalPrice),
    stockNum: cleanText(sku.stockNum),
    shortTitle: cleanText(featureMap.shortTitle),
    itemUrl: `https://item.jd.com/${skuId}.html`,
    goodRate: cleanText(commentSummary.goodRate),
    commentCount: cleanText(commentSummary.commentCount),
    healthScore: cleanText(healthScore.score),
  };
}

export async function runJdNativeSkuAssetsExportAndImport(options: {
  store: JdStore;
  baseUrl: string;
  artifactDir?: string;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
}): Promise<JdNativeSkuAssetsImportResult> {
  const request = options.request ?? fetch;
  const today = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());

  const { allSpus } = await withJdChromiumRunLock("jd-sku-assets", async () => {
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
        try {
          const collectedSpus = new Map<string, Record<string, unknown>>();
          let totalCount = 0;
          let wareResponseCounter = 0;

          const captureResponse = async (res: { url: () => string; json: () => Promise<unknown> }) => {
            const url = res.url();
            if (/queryValidProductList/i.test(url)) {
              try {
                const json = (await res.json()) as {
                  code?: number;
                  data?: { totalCount?: number; data?: Array<Record<string, unknown>> };
                };
                if (json?.code === 200 && Array.isArray(json?.data?.data)) {
                  if (typeof json.data.totalCount === "number" && json.data.totalCount > totalCount) {
                    totalCount = json.data.totalCount;
                  }
                  for (const item of json.data.data) {
                    const pid = cleanText(item.productId);
                    if (pid && !collectedSpus.has(pid)) {
                      collectedSpus.set(pid, { ...item, productState: "4" });
                    }
                  }
                  wareResponseCounter += 1;
                }
              } catch {
                /* ignore non-JSON */
              }
            }
          };

          page.on("response", captureResponse);
          await page.setViewportSize({ width: 1440, height: 1000 });
          await page.goto(WARE_LIST_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          for (let waitInit = 0; waitInit < 60; waitInit += 1) {
            if (wareResponseCounter > 0) break;
            if (/passport\.jd\.com|login\.jd\.com/i.test(page.url())) break;
            await page.waitForTimeout(500);
          }
          await page.waitForTimeout(500);
          const currentUrl = page.url();
          if (/passport\.jd\.com|login\.jd\.com/i.test(currentUrl)) {
            throw new Error(`JD_PRODUCTS_LOGIN_MANUAL_ACTION: 京麦商品页未登录 (${currentUrl})`);
          }

          // Try switching page size to 100条/页 to reduce pagination round-trips.
          try {
            const sizeTrigger = page.locator(".jd-pagination__sizes").first();
            if ((await sizeTrigger.count()) > 0) {
              const prevCount = wareResponseCounter;
              await sizeTrigger.click({ timeout: 3_000 });
              await page.waitForTimeout(300);
              const opt100 = page.locator("li, span").filter({ hasText: /^100条\/页$/ }).last();
              if ((await opt100.count()) > 0) {
                await opt100.click({ timeout: 3_000 });
                for (let t = 0; t < 20; t += 1) {
                  if (wareResponseCounter > prevCount) break;
                  await page.waitForTimeout(200);
                }
              }
            }
          } catch {
            /* keep default page size */
          }

          // Pure browser-driven pagination over queryValidProductList (avoids anti-bot-gated querySkuList).
          for (let pageStep = 0; pageStep < 60; pageStep += 1) {
            if (options.onProgress) await options.onProgress();
            if (totalCount > 0 && collectedSpus.size >= totalCount) break;
            const nextBtn = page.locator("button.btn-next:not([disabled])").first();
            if ((await nextBtn.count()) === 0) break;
            const prevWareResponses = wareResponseCounter;
            await nextBtn.click().catch(() => undefined);
            for (let waitTick = 0; waitTick < 30; waitTick += 1) {
              if (wareResponseCounter > prevWareResponses) break;
              await page.waitForTimeout(200);
            }
            if (wareResponseCounter === prevWareResponses) break;
            await page.waitForTimeout(250);
          }

          page.off("response", captureResponse);

          if (collectedSpus.size === 0) {
            throw new Error("JD_SKU_ASSETS_EMPTY_SPU_LIST: 未查询到店铺在售商品");
          }

          return { allSpus: collectedSpus };
        } finally {
          await page.close().catch(() => undefined);
        }
      } finally {
        await browser.close().catch(() => undefined);
      }
    } finally {
      await closeChromeBrowser(options.store.browser.debugPort).catch(() => undefined);
    }
  });

  // Combine SPU-level official JD main images with this store's already-imported jd_product_master child SKUs.
  const skuMap = new Map<string, JdNativeSkuAssetRow>();
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl);
  const masterItems: Array<{
    spuId?: string;
    skuId?: string;
    productName?: string;
    saleAttribute?: string;
    category?: string;
    brand?: string;
    price?: number | string | null;
    status?: string;
    productUrl?: string;
  }> = [];
  try {
    const outlet = `京东\u001f${options.store.shopName}`;
    for (let p = 1; p <= 100; p += 1) {
      const qs = new URLSearchParams({
        platform: "京东",
        outlet,
        pageSize: "50",
        page: String(p),
      });
      const resp = await request(`${baseUrl}/api/netshop/products?${qs.toString()}`, {
        signal: AbortSignal.timeout(15_000),
      });
      if (!resp.ok) break;
      const body = (await resp.json().catch(() => null)) as {
        items?: typeof masterItems;
        pagination?: { page?: number; pageSize?: number; total?: number; returned?: number; hasMore?: boolean; totalPages?: number };
      } | null;
      const batch = Array.isArray(body?.items) ? body.items : [];
      if (batch.length === 0) break;
      masterItems.push(...batch);
      const total = Number(body?.pagination?.total ?? 0);
      const pageSize = Number(body?.pagination?.pageSize ?? batch.length);
      if (total > 0 && masterItems.length >= total) break;
      if (body?.pagination?.hasMore === false) break;
      if (pageSize > 0 && batch.length < pageSize) break;
    }
  } catch {
    /* fallback cleanly to SPU primary SKU when master catalog is unavailable */
  }

  for (const item of masterItems) {
    const spuId = cleanText(item.spuId);
    const skuId = cleanText(item.skuId);
    const spu = spuId ? allSpus.get(spuId) : undefined;
    if (!spu || !skuId || skuMap.has(skuId)) continue;
    const baseRow = mapJdSkuItemToAssetRow(spu, {
      skuId,
      productId: spuId,
      skuName: cleanText(item.productName) || spu.productName,
      skuImage: spu.logo,
      skuStatus: 4,
    });
    if (!baseRow) continue;
    const priceText = item.price !== null && item.price !== undefined && String(item.price).trim() !== ""
      ? String(item.price).trim()
      : baseRow.jdPrice;
    skuMap.set(skuId, {
      ...baseRow,
      saleAttribute: cleanText(item.saleAttribute) || baseRow.saleAttribute,
      category: cleanText(item.category) || baseRow.category,
      brand: cleanText(item.brand) || baseRow.brand,
      jdPrice: priceText,
      status: cleanText(item.status) || baseRow.status,
      itemUrl: cleanText(item.productUrl)
        ? (cleanText(item.productUrl).startsWith("http") ? cleanText(item.productUrl) : `https://${cleanText(item.productUrl)}`)
        : baseRow.itemUrl,
    });
  }

  for (const spu of allSpus.values()) {
    const skuInfo = (spu.productSkuInfoVO && typeof spu.productSkuInfoVO === "object"
      ? spu.productSkuInfoVO
      : {}) as Record<string, unknown>;
    const primarySkuId = cleanText(skuInfo.skuId);
    if (primarySkuId && !skuMap.has(primarySkuId)) {
      const mapped = mapJdSkuItemToAssetRow(spu, {
        skuId: primarySkuId,
        productId: spu.productId,
        skuName: spu.productName,
        skuImage: spu.logo,
        skuStatus: 4,
      });
      if (mapped) skuMap.set(mapped.skuId, mapped);
    }
  }

  const rows = [...skuMap.values()];
  const spuCount = allSpus.size;

  if (rows.length === 0) {
    throw new Error("JD_SKU_ASSETS_EMPTY_SKU_LIST: 未采集到任何 SKU 主图与属性记录");
  }

  const outDir = options.artifactDir ?? options.store.browser.downloadDir;
  await mkdir(outDir, { recursive: true });
  const fileName = `jd-native-sku-assets-${options.store.storeKey}-${today}.csv`;
  const filePath = path.join(outDir, fileName);
  const csvText = buildJdNativeSkuAssetsCsv(rows);
  const bytes = Buffer.from(csvText, "utf8");
  const sha = createHash("sha256").update(bytes).digest("hex");
  await writeFile(filePath, bytes);

  const form = new FormData();
  form.append("file", new Blob([bytes], { type: "text/csv" }), fileName);
  form.append("source", "jd_yimei_sku");
  form.append("platform", "京东");
  form.append("shop_name", options.store.shopName);
  form.append("note", `autoimport jd_yimei_sku (native ware api) ${today}`);

  const importResp = await request(`${normalizeJdLocalBaseUrl(options.baseUrl)}/api/netshop/import`, {
    method: "POST",
    body: form,
    signal: AbortSignal.timeout(60_000),
  });
  const importJson = (await importResp.json().catch(() => null)) as {
    status?: string;
    id?: string;
    batchId?: string;
    batch?: { id?: string };
    rowCount?: number;
    error?: string;
    message?: string;
  } | null;
  if (!importResp.ok) {
    throw new Error(`JD_SKU_ASSETS_IMPORT_HTTP_${importResp.status}: ${importJson?.message ?? importJson?.error ?? "failed"}`);
  }

  return {
    status: importJson?.status === "duplicate" ? "duplicate" : "imported",
    batchId: String(importJson?.batchId ?? importJson?.batch?.id ?? importJson?.id ?? ""),
    rowCount: Number(importJson?.rowCount ?? rows.length),
    spuCount,
    rawFileSha256: sha,
    filePath,
  };
}
