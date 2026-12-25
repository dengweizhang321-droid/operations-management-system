import type { Frame, Page } from "playwright-core";

import { assertJdProductDetailStoreIdentity, parseJdProductDetailStoreIdentity } from "../jd/product-detail-store-identity";
import { normalizeJdMarketRepairImageUrl, type MarketImageFillCandidate, type MarketImageFillMapping } from "./image-repair-contract";

// Shared by tools/jd-market-image-repair.ts and tools/jd-market-ranking-daily.ts. It must stay free of
// module-URL based path lookups so the immutable Worker helper bundle can include it.
/** The only supported ranking page. JD retired industry-product-rank-temp.html on 2026-09-15. */
export const jdMarketRankingPageUrl = "https://jdsz.jd.com/szweb/view/industry/industry-top.html";

export function isJdMarketRankingPageUrl(value: string) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === "jdsz.jd.com"
      && url.pathname === "/szweb/view/industry/industry-top.html"
      && !url.search && !url.hash;
  } catch {
    return false;
  }
}

export type MarketImageCacheRequest = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

type CandidatePage = { items: MarketImageFillCandidate[]; pagination: { page: number; pageSize: number; pageCount: number; total: number } };

export type JdMarketImageFillResult = {
  candidateIdentityCount: number;
  requestedSkuCount: number;
  resolvedSkuCount: number;
  unresolvedSkuCount: number;
  entriesFilled: number;
  snapshotsFilled: number;
  skippedIdentityCount: number;
  truncated: boolean;
  /** Where images came from, plus the shape of the page's own APIs; never contains response values. */
  source?: JdMarketImageSourceReport;
};

export type JdMarketImageEndpoint = { endpoint: string; status: number; imageCount: number; keys: string[] };
export type JdMarketImageSourceReport = { pageResponses: number; imageApi: number; imageApiError: string; endpoints: JdMarketImageEndpoint[] };

const FILL_POST_BATCH_SIZE = 200;
/** Above the 2026-12 backlog (about 8,200): candidates keep a fixed order, so a lower cap could starve the tail. */
export const JD_MARKET_IMAGE_FILL_MAX_SKUS = 10_000;
/** Each page recomputes the candidate set server-side, so keep the number of calls small. */
export const FILL_CANDIDATE_PAGE_SIZE = 1_000;
const JD_MARKET_IMAGE_FILL_DEADLINE_MS = 10 * 60_000;

export function normalizeBaseUrl(value: string) {
  const url = new URL(value);
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(url.hostname) || (url.pathname !== "/" && url.pathname !== "")) {
    throw new Error("市场图片修复只允许访问本机智能管理系统根地址");
  }
  return url.toString().replace(/\/$/, "");
}

export async function jsonRequest<T>(url: string, init?: RequestInit, request: MarketImageCacheRequest = fetch) {
  const timeoutSignal = AbortSignal.timeout(120_000);
  const signal = init?.signal ? AbortSignal.any([init.signal, timeoutSignal]) : timeoutSignal;
  const response = await request(url, { ...init, signal });
  const body = await response.json().catch(() => null) as (T & { error?: string }) | null;
  if (!response.ok || !body) throw new Error(body?.error || `智能管理系统请求失败：HTTP ${response.status}`);
  return body;
}

/** Identities whose sku_code has no non-empty image_url in any ranking row; bounded by distinct SKU count. */
export async function readFillCandidates(baseUrl: string, maxSkus: number, request: MarketImageCacheRequest = fetch) {
  const items: MarketImageFillCandidate[] = [];
  const skus = new Set<string>();
  let truncated = false;
  for (let page = 1; ; page += 1) {
    const body = await jsonRequest<CandidatePage>(`${baseUrl}/api/market/images/repair?mode=fill&page=${page}&pageSize=${FILL_CANDIDATE_PAGE_SIZE}`, undefined, request);
    for (const item of body.items) {
      if (!skus.has(item.skuCode) && skus.size >= maxSkus) { truncated = true; continue; }
      skus.add(item.skuCode);
      items.push(item);
    }
    if (page >= body.pagination.pageCount) break;
    if (skus.size >= maxSkus) { truncated = true; break; }
  }
  return { items, truncated };
}

async function applyFills(baseUrl: string, fills: MarketImageFillMapping[], request: MarketImageCacheRequest = fetch) {
  const totals = { entriesFilled: 0, snapshotsFilled: 0, skipped: 0 };
  for (let index = 0; index < fills.length; index += FILL_POST_BATCH_SIZE) {
    const body = await jsonRequest<{ result: typeof totals }>(`${baseUrl}/api/market/images/repair`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ fills: fills.slice(index, index + FILL_POST_BATCH_SIZE) }),
    }, request);
    for (const key of Object.keys(totals) as Array<keyof typeof totals>) totals[key] += Number(body.result[key] ?? 0);
  }
  return totals;
}

export async function assertStoreIdentity(page: Page, expected: { shopId: string; shopName: string }) {
  const links = page.locator('a[href*="mall.jd.com/index-"]').filter({ visible: true });
  await links.first().waitFor({ state: "visible", timeout: 30_000 });
  const candidates: Array<{ href: string | null; text: string }> = [];
  for (let index = 0; index < await links.count(); index += 1) {
    const link = links.nth(index);
    candidates.push({ href: await link.getAttribute("href"), text: await link.innerText() });
  }
  return assertJdProductDetailStoreIdentity(parseJdProductDetailStoreIdentity(candidates), expected);
}

/** One answer of the page's own ranking API, with the request that asked for it. */
type RankingImageResponse = { at: number; images: Map<string, string>; ids: string[]; dates: string[] };
type PageImageCapture = { rankings: RankingImageResponse[]; images: Map<string, string>; endpoints: Map<string, JdMarketImageEndpoint>; headers: Record<string, string>; pending: Set<Promise<void>> };
const pageImageCaptures = new WeakMap<object, PageImageCapture>();
const replayableHeaderNames = new Set(["accept", "p-pin", "user-mnp", "user-mup", "uuid", "x-requested-with"]);
const MAX_CAPTURED_BODY_BYTES = 5 * 1024 * 1024;
const MAX_CAPTURED_ENDPOINTS = 30;
const MAX_CAPTURED_RANKINGS = 20;
const RANKING_API_PATH = "/api/lowcode/industryTop/indProductRank/productRank.ajax";

/**
 * Category ids and days a ranking request names, whatever its field names are: startDate and endDate
 * when present, otherwise every date in the request. The page also sends compareStartDate and
 * compareEndDate, the day it compares with; those never count. Values are only compared, never logged or stored.
 */
export function rankingRequestIdentity(url: string, postData: string) {
  const source = `${decodeURIComponent(new URL(url).search.replace(/\+/g, " "))}\n${/%[0-9a-f]{2}/i.test(postData) ? decodeURIComponent(postData.replace(/\+/g, " ")) : postData}`;
  const day = (value: string) => value.length === 8 ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6)}` : value;
  const pattern = "20\\d{2}-?[01]\\d-?[0-3]\\d";
  const named = [...source.matchAll(new RegExp(`(?<![a-z])(?:startDate|endDate)\\W{1,6}(${pattern})(?!\\d)`, "gi"))].map((match) => day(match[1]!));
  const dates = named.length ? named : [...source.matchAll(new RegExp(`(?<!\\d)${pattern}(?!\\d)`, "g"))].map((match) => day(match[0]));
  return { dates: [...new Set(dates)], ids: [...new Set(source.match(/(?<!\d)\d{3,9}(?!\d)/g) ?? [])] };
}

/** SKU -> main image pairs found in one JSON body. Only explicit SKU keys count, never SPU or generic ids. */
export function collectJdPageImages(body: unknown) {
  const images = new Map<string, string>();
  const keys = new Set<string>();
  const visit = (value: unknown, depth: number) => {
    if (depth > 12 || !value || typeof value !== "object") return;
    if (Array.isArray(value)) { for (const item of value) visit(item, depth + 1); return; }
    const row = value as Record<string, unknown>;
    let image = "";
    for (const [key, item] of Object.entries(row)) {
      if (keys.size < 60) keys.add(key.slice(0, 40));
      if (!image && typeof item === "string" && /img|image|pic|photo/i.test(key)) image = normalizeJdMarketRepairImageUrl(item);
      visit(item, depth + 1);
    }
    const skuId = String(row.skuId ?? row.skuID ?? row.sku_id ?? row.sku ?? row.skuCode ?? "").trim();
    if (image && /^\d{5,20}$/.test(skuId)) images.set(skuId, image);
  };
  visit(body, 0);
  return { images, keys: [...keys] };
}

/** Passively records what the ranking page itself loads. Call once, before the first navigation. */
export function installMarketImageCapture(page: Pick<Page, "on">) {
  if (pageImageCaptures.has(page)) return;
  const capture: PageImageCapture = { rankings: [], images: new Map(), endpoints: new Map(), headers: {}, pending: new Set() };
  pageImageCaptures.set(page, capture);
  page.on("response", (response) => {
    const work = (async () => {
      const url = new URL(response.url());
      if (url.protocol !== "https:" || !/(^|\.)jd\.com$/.test(url.hostname) || !/\.ajax$|\/api\//.test(url.pathname)
        || !/json|javascript|text\/plain/i.test(response.headers()["content-type"] ?? "")) return;
      if (url.hostname === "jdsz.jd.com" && url.pathname.startsWith("/sz/api/")) {
        capture.headers = Object.fromEntries(Object.entries(response.request().headers())
          .filter(([name]) => replayableHeaderNames.has(name.toLowerCase())));
      }
      const text = await response.text();
      if (text.length > MAX_CAPTURED_BODY_BYTES) return;
      const found = collectJdPageImages(JSON.parse(text) as unknown);
      for (const [skuId, imageUrl] of found.images) capture.images.set(skuId, imageUrl);
      if (url.pathname === RANKING_API_PATH && found.images.size) {
        capture.rankings.push({ at: Date.now(), images: found.images, ...rankingRequestIdentity(response.url(), response.request().postData() ?? "") });
        capture.rankings.splice(0, capture.rankings.length - MAX_CAPTURED_RANKINGS);
      }
      const endpoint = `${url.hostname}${url.pathname}`;
      if (capture.endpoints.has(endpoint) || capture.endpoints.size < MAX_CAPTURED_ENDPOINTS) {
        capture.endpoints.set(endpoint, { endpoint, status: response.status(),
          imageCount: Math.max(found.images.size, capture.endpoints.get(endpoint)?.imageCount ?? 0), keys: found.keys });
      }
    })().catch(() => undefined);
    capture.pending.add(work);
    void work.finally(() => capture.pending.delete(work));
  });
}

export type JdRankingDayImageResult = {
  /** Rows of the day, and how many of them carry a main image afterwards. */
  rows: number; withImage: number; entriesFilled: number; snapshotsFilled: number; unmatchedImages: number;
  /** Images the page returned for exactly this category and day. */
  pageImages: number;
};

/**
 * Write the main images the ranking page itself returned for one category and day onto that day's
 * import batch. Only answers to a request naming exactly this category and day count, so an image can
 * never land on another day; with no such answer the rows stay empty.
 */
export async function applyRankingDayImages(
  page: object,
  day: { baseUrl: string; batchId: string; thirdIndId: string; date: string; since: number },
  request: MarketImageCacheRequest = fetch,
): Promise<JdRankingDayImageResult> {
  const capture = pageImageCaptures.get(page);
  let timer: ReturnType<typeof setTimeout> | undefined;
  await Promise.race([Promise.allSettled([...capture?.pending ?? []]), new Promise((resolve) => { timer = setTimeout(resolve, 5_000); })]);
  clearTimeout(timer);
  const images = new Map<string, string>();
  for (const answer of capture?.rankings ?? []) {
    if (answer.at < day.since || answer.dates.length !== 1 || answer.dates[0] !== day.date || !answer.ids.includes(day.thirdIndId)) continue;
    for (const [skuCode, imageUrl] of answer.images) images.set(skuCode, imageUrl);
  }
  if (!images.size) throw new Error("榜单页没有返回该类目该日期的主图");
  const body = await jsonRequest<{ result: Omit<JdRankingDayImageResult, "pageImages"> }>(`${normalizeBaseUrl(day.baseUrl)}/api/market/images/repair`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ rankingImages: { batchId: day.batchId, images: [...images].map(([skuCode, imageUrl]) => ({ skuCode, imageUrl })) } }),
  }, request);
  return { ...body.result, pageImages: images.size };
}

/** Stays on the ranking page the caller already verified; only a standalone run navigates and verifies here. */
async function ensureRankingPage(page: Page, expectedStore: { shopId: string; shopName: string }) {
  if (isJdMarketRankingPageUrl(page.url())) return;
  installMarketImageCapture(page);
  await page.goto(jdMarketRankingPageUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
  if (!isJdMarketRankingPageUrl(page.url())) throw new Error("waiting_login：京东商智行业榜单未打开，店铺登录可能已失效，请先登录后再补图");
  await assertStoreIdentity(page, expectedStore);
}

export function recordValue(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

export function parseJdMarketRepairImageResponse(body: unknown) {
  const root = recordValue(body);
  const content = recordValue(root?.content);
  const candidate = content?.data ?? root?.data ?? root?.content;
  const rows: Array<Record<string, unknown>> = [];
  if (Array.isArray(candidate)) {
    for (const value of candidate) {
      const row = recordValue(value);
      if (row) rows.push(row);
    }
  } else {
    const keyed = recordValue(candidate);
    if (keyed) {
      for (const [skuId, value] of Object.entries(keyed)) {
        const row = recordValue(value);
        rows.push(row ? { skuId, ...row } : { skuId, imgSrc: value });
      }
    }
  }
  const images = new Map<string, string>();
  for (const row of rows) {
    const skuId = String(row.skuId ?? row.skuID ?? row.sku ?? row.id ?? "").trim();
    const imageUrl = normalizeJdMarketRepairImageUrl(row.imgSrc ?? row.imageUrl ?? row.imgUrl);
    if (skuId && imageUrl) images.set(skuId, imageUrl);
  }
  return images;
}

export function summarizeJdMarketRepairImageResponse(body: unknown) {
  const root = recordValue(body);
  const content = recordValue(root?.content);
  return {
    rootKeys: Object.keys(root ?? {}).slice(0, 12),
    contentKeys: Object.keys(content ?? {}).slice(0, 12),
    code: String(root?.code ?? root?.errorCode ?? content?.code ?? content?.errorCode ?? "").slice(0, 80),
    status: String(root?.status ?? content?.status ?? "").slice(0, 80),
    message: String(root?.message ?? content?.message ?? "").replace(/[\r\n]+/g, " ").slice(0, 160),
    success: root?.success ?? content?.success ?? null,
  };
}

type FetchJdImagesOptions = {
  /** Pause after each batch; the repair tool historically used 100 ms. */
  delayMs?: number;
  /** Skip batches with no verifiable image instead of failing the whole run (stops after 3 in a row). */
  tolerateEmptyBatches?: boolean;
  deadlineAt?: number;
  /** Out-parameter: set when the loop stopped before every SKU was asked about. */
  state?: { stoppedEarly: boolean; emptyReason?: string };
  /** Out-parameter: filled batch by batch, so a later failure does not lose earlier images. */
  images?: Map<string, string>;
};

export async function fetchJdImages(frame: Pick<Frame, "evaluate" | "waitForTimeout">, skuIds: string[], headers: Record<string, string>, options: FetchJdImagesOptions = {}) {
  const images = options.images ?? new Map<string, string>();
  const requestedBatchSize = Number(process.env.JD_MARKET_IMAGE_REPAIR_BATCH_SIZE ?? 50);
  const batchSize = Number.isInteger(requestedBatchSize) && requestedBatchSize >= 1 && requestedBatchSize <= 50 ? requestedBatchSize : 50;
  let emptyInARow = 0;
  for (let index = 0; index < skuIds.length; index += batchSize) {
    if (options.deadlineAt !== undefined && Date.now() >= options.deadlineAt) {
      if (options.state) options.state.stoppedEarly = true;
      break;
    }
    const chunk = skuIds.slice(index, index + batchSize);
    const body = await frame.evaluate(async ({ ids, requestHeaders }) => {
      const response = await fetch(`/sz/api/industry/getImageURL.ajax?ids=${ids.join(",")}`, {
        credentials: "include",
        headers: requestHeaders,
      });
      const value = await response.json();
      if (!response.ok) throw new Error(`京东商品图片接口请求失败：HTTP ${response.status}`);
      return value as unknown;
    }, { ids: chunk, requestHeaders: headers });
    const parsed = parseJdMarketRepairImageResponse(body);
    if (parsed.size === 0) {
      if (!options.tolerateEmptyBatches) {
        throw new Error(`京东商品图片接口未返回可验证主图：${JSON.stringify(summarizeJdMarketRepairImageResponse(body))}`);
      }
      emptyInARow += 1;
      if (emptyInARow >= 3) {
        if (options.state) {
          options.state.stoppedEarly = true;
          const { code, status, message } = summarizeJdMarketRepairImageResponse(body);
          options.state.emptyReason = `连续 3 批无图片 code=${code} status=${status} message=${message}`.slice(0, 200);
        }
        break;
      }
    } else {
      emptyInARow = 0;
    }
    for (const [skuId, imageUrl] of parsed) images.set(skuId, imageUrl);
    await frame.waitForTimeout(options.delayMs ?? 100);
  }
  return images;
}

export function boundedInteger(value: number | undefined, fallback: number, minimum: number, maximum: number, label: string) {
  const candidate = value ?? fallback;
  if (!Number.isInteger(candidate) || candidate < minimum || candidate > maximum) {
    throw new Error(`${label} 必须是 ${minimum}–${maximum} 的整数`);
  }
  return candidate;
}

function emptyFillResult(overrides: Partial<JdMarketImageFillResult> = {}): JdMarketImageFillResult {
  return {
    candidateIdentityCount: 0, requestedSkuCount: 0, resolvedSkuCount: 0, unresolvedSkuCount: 0,
    entriesFilled: 0, snapshotsFilled: 0, skippedIdentityCount: 0, truncated: false, ...overrides,
  };
}

/**
 * Fill empty image_url values for SKUs that never had an image, using an ALREADY-OPEN
 * jdsz page. It never takes the Chromium run lock: the caller either holds it
 * (daily ranking run) or wraps this call in it (standalone repair tool).
 */
export async function fillMissingImagesOnOpenPage(
  page: Page,
  expectedStore: { shopId: string; shopName: string },
  options: {
    baseUrl: string;
    request?: MarketImageCacheRequest;
    maxSkus?: number;
    delayMs?: number;
    deadlineMs?: number;
  },
): Promise<JdMarketImageFillResult> {
  const baseUrl = normalizeBaseUrl(options.baseUrl);
  const maxSkus = boundedInteger(options.maxSkus, JD_MARKET_IMAGE_FILL_MAX_SKUS, 1, 100_000, "图片补全 SKU 上限");
  const deadlineAt = Date.now() + boundedInteger(options.deadlineMs, JD_MARKET_IMAGE_FILL_DEADLINE_MS, 1_000, 3_600_000, "图片补全时限");
  const { items, truncated: candidatesTruncated } = await readFillCandidates(baseUrl, maxSkus, options.request);
  if (!items.length) return emptyFillResult({ truncated: candidatesTruncated });
  const skuIds = [...new Set(items.map((candidate) => candidate.skuCode))];
  await ensureRankingPage(page, expectedStore);
  const capture = pageImageCaptures.get(page);
  await Promise.race([Promise.allSettled([...capture?.pending ?? []]), new Promise((resolve) => setTimeout(resolve, 5_000))]);
  const wanted = new Set(skuIds);
  const images = new Map([...capture?.images ?? []].filter(([skuId]) => wanted.has(skuId)));
  const source: JdMarketImageSourceReport = { pageResponses: images.size, imageApi: 0, imageApiError: "", endpoints: [...capture?.endpoints.values() ?? []] };
  const state: NonNullable<FetchJdImagesOptions["state"]> = { stoppedEarly: false };
  const remaining = skuIds.filter((skuId) => !images.has(skuId));
  if (remaining.length) {
    const fetched = new Map<string, string>();
    try {
      const headers = { accept: "application/json, text/plain, */*", "x-requested-with": "XMLHttpRequest", ...capture?.headers };
      await fetchJdImages(page.mainFrame(), remaining, headers, { delayMs: options.delayMs, tolerateEmptyBatches: true, deadlineAt, state, images: fetched });
      source.imageApiError = state.emptyReason ?? "";
    } catch (error) {
      // Keep the images the page already showed; the failure stays visible in the report.
      state.stoppedEarly = true;
      source.imageApiError = (error instanceof Error ? error.message : String(error)).replace(/\s+/g, " ").slice(0, 200);
    }
    for (const skuId of remaining) {
      const imageUrl = fetched.get(skuId);
      if (imageUrl) { images.set(skuId, imageUrl); source.imageApi += 1; }
    }
  }
  const fills: MarketImageFillMapping[] = items.flatMap((candidate) => {
    const imageUrl = images.get(candidate.skuCode);
    return imageUrl ? [{
      category: candidate.category, scope: candidate.scope, rankingDimension: candidate.rankingDimension,
      skuCode: candidate.skuCode, imageUrl,
    }] : [];
  });
  const applied = fills.length ? await applyFills(baseUrl, fills, options.request) : { entriesFilled: 0, snapshotsFilled: 0, skipped: 0 };
  const resolvedSkuCount = new Set(fills.map((fill) => fill.skuCode)).size;
  return {
    candidateIdentityCount: items.length,
    requestedSkuCount: skuIds.length,
    resolvedSkuCount,
    unresolvedSkuCount: skuIds.length - resolvedSkuCount,
    entriesFilled: applied.entriesFilled,
    snapshotsFilled: applied.snapshotsFilled,
    skippedIdentityCount: applied.skipped,
    truncated: candidatesTruncated || state.stoppedEarly,
    source,
  };
}
