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
const SFF_BASE = "https://sff.jd.com/api?v=1.0&appId=3MC69M4R3HFKCQ4S01DN&api=";
const PRODUCT_LIST_API = `${SFF_BASE}dsm.product.manage.ProductInfoReadViewService.queryValidProductList`;
const SKU_LIST_API = `${SFF_BASE}dsm.product.manage.SkuInfoReadViewService.querySkuList`;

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

  const { rows, spuCount } = await withJdChromiumRunLock("jd-sku-assets", async () => {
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
          await page.goto(WARE_LIST_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(4_000);
          const currentUrl = page.url();
          if (/passport\.jd\.com|login\.jd\.com/i.test(currentUrl)) {
            throw new Error(`JD_PRODUCTS_LOGIN_MANUAL_ACTION: 京麦商品页未登录 (${currentUrl})`);
          }

          const postSff = async (url: string, body: Record<string, unknown>) => {
            const resp = await page.request.post(url, {
              headers: {
                accept: "application/json, text/plain, */*",
                "content-type": "application/json;charset=UTF-8",
                origin: "https://wares-jdm.jd.com",
                referer: WARE_LIST_URL,
              },
              data: body,
              timeout: 30_000,
            });
            if (!resp.ok()) {
              throw new Error(`JD_WARE_SFF_HTTP_${resp.status()}`);
            }
            const json = (await resp.json()) as { code?: number; msg?: string; data?: Record<string, unknown> };
            if (json?.code !== 200) {
              throw new Error(`JD_WARE_SFF_CODE_${json?.code ?? "unknown"}: ${json?.msg ?? ""}`);
            }
            return json.data ?? {};
          };

          const allSpus = new Map<string, Record<string, unknown>>();
          for (const productState of ["4", "2"] as const) {
            let pageNum = 1;
            let totalCount = Number.POSITIVE_INFINITY;
            while (pageNum <= 50 && (pageNum - 1) * 50 < totalCount) {
              if (options.onProgress) await options.onProgress();
              const data = await postSff(PRODUCT_LIST_API, {
                productListQueryReq: {
                  productName: null,
                  skuIdList: null,
                  categoryIdList: null,
                  productIdList: null,
                  salesVolume: null,
                  jdPrice: null,
                  shopCategory: null,
                  stockNum: null,
                  brandIdList: [],
                  itemNum: null,
                  onlineTime: null,
                  productType: null,
                  productState,
                  startOnlineTime: null,
                  endOnlineTime: null,
                  startOfflineTime: null,
                  endOfflineTime: null,
                  startCreated: null,
                  endCreated: null,
                  startModified: null,
                  endModified: null,
                  categoryIds: [],
                  minSalesVolume: null,
                  maxSalesVolume: null,
                  minJdPrice: null,
                  maxJdPrice: null,
                  minStockNum: null,
                  maxStockNum: null,
                  supplyProductIdList: null,
                  supplySkuIdList: null,
                  supplyIdList: null,
                  isbnList: null,
                  upcCodeList: null,
                  venderSkuId: null,
                  sortMap: { onlineTime: "desc" },
                  pageNum,
                  pageSize: 50,
                },
                accessContext: { source: "web", businessModel: "0", proxyBelongBizId: "", originType: null },
              });
              const items = Array.isArray(data.data) ? (data.data as Array<Record<string, unknown>>) : [];
              totalCount = Number(data.totalCount ?? items.length);
              if (items.length === 0) break;
              for (const item of items) {
                const pid = cleanText(item.productId);
                if (pid && !allSpus.has(pid)) {
                  allSpus.set(pid, { ...item, productState });
                }
              }
              if (items.length < 50) break;
              pageNum += 1;
            }
          }

          if (allSpus.size === 0) {
            throw new Error("JD_SKU_ASSETS_EMPTY_SPU_LIST: 未查询到店铺在售或待售商品");
          }

          const skuMap = new Map<string, JdNativeSkuAssetRow>();
          const spuList = [...allSpus.values()];
          const batchSize = 3;
          for (let index = 0; index < spuList.length; index += batchSize) {
            if (options.onProgress) await options.onProgress();
            const chunk = spuList.slice(index, index + batchSize);
            const results = await Promise.all(
              chunk.map(async (spu) => {
                const pidNum = Number(spu.productId);
                const statusNum = Number(spu.productState || 4);
                const data = await postSff(SKU_LIST_API, {
                  skuListQueryReq: {
                    productId: Number.isFinite(pidNum) ? pidNum : spu.productId,
                    skuName: null,
                    skuStatusList: [statusNum],
                    categoryIds: [],
                    brandIdList: [],
                    itemNum: null,
                    skuType: null,
                    startCreated: null,
                    endCreated: null,
                    startModified: null,
                    endModified: null,
                    sortMap: { created: "asc" },
                    supplyVenderId: null,
                  },
                  accessContext: { source: "web", businessModel: "0", proxyBelongBizId: "", originType: null },
                });
                const skus = Array.isArray(data.data) ? (data.data as Array<Record<string, unknown>>) : [];
                return { spu, skus };
              }),
            );
            for (const { spu, skus } of results) {
              for (const sku of skus) {
                const mapped = mapJdSkuItemToAssetRow(spu, sku);
                if (mapped && !skuMap.has(mapped.skuId)) {
                  skuMap.set(mapped.skuId, mapped);
                }
              }
            }
          }

          return { rows: [...skuMap.values()], spuCount: allSpus.size };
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
    batchId?: string;
    rowCount?: number;
    error?: string;
    message?: string;
  } | null;
  if (!importResp.ok) {
    throw new Error(`JD_SKU_ASSETS_IMPORT_HTTP_${importResp.status}: ${importJson?.message ?? importJson?.error ?? "failed"}`);
  }

  return {
    status: importJson?.status === "duplicate" ? "duplicate" : "imported",
    batchId: String(importJson?.batchId ?? ""),
    rowCount: Number(importJson?.rowCount ?? rows.length),
    spuCount,
    rawFileSha256: sha,
    filePath,
  };
}
