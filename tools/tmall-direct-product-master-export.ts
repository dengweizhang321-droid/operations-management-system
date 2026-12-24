import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { strToU8, zipSync } from "fflate";

import type { APIRequestContext, APIResponse, BrowserContext, Page } from "playwright-core";

import { writeJsonAtomic } from "../lib/jackyun/json-file";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { inspectTmallImportBytes } from "../lib/netshop/normalized-import";
import { getTmallStore, type TmallStore } from "../lib/netshop/tmall-store-registry";
import { mergeTmallPagewiseProductWorkbooks } from "./tmall-pagewise-product-master-export";
import {
  TMALL_SELLER_ON_SALE_URL,
  ensureTmallSellerSession,
  ensureTmallStoreAuthenticatedSession,
  importTmallProductMasterFile,
  inspectTmallMasterFile,
  tmallAutomationProjectRoot,
  type TmallProductMasterStageResult,
} from "./tmall-product-master-export";
import { assertTmallDirectMasterStore } from "./tmall-yijiu-direct-pm-contract";
import { reportIsolatedHelperPhase } from "./tmall-isolated-helper";
import { installPromotionNativeDialogGuard } from "./tmall-promotion-export";

export const TMALL_MTOP_URL = "https://h5api.m.taobao.com/h5/mtop.tmall.sell.pc.manage.async/1.0/";
export const TMALL_MTOP_API = "mtop.tmall.sell.pc.manage.async";
export const TMALL_MTOP_APP_KEY = "12574478";
export const TMALL_MTOP_LIST_PATH = "/tmall/manager/table.htm";
// This is intentionally the only write-like MTOP path in this module. The
// sibling operations under batchFastEdit can publish, unpublish or delete
// products, so this value must never become configuration or an argument.
export const TMALL_MTOP_EXPORT_PATH = "/tmall/manager/batchFastEdit.htm?optType=batchExportItem&action=submit";
export const TMALL_EXPORT_RECORDS_URL = "https://sell.publish.tmall.com/excel/manager/table.htm?tab=export";
export const TMALL_DIRECT_PRODUCT_MASTER_PROTOCOL = "tmall_mtop_batch_export_v1" as const;
export const TMALL_MTOP_PAGE_SIZE = 20;
export const TMALL_MTOP_MAX_PAGES = 100;
export const TMALL_MTOP_MAX_ITEMS = TMALL_MTOP_PAGE_SIZE * TMALL_MTOP_MAX_PAGES;
export const TMALL_PRIMARY_IMAGE_DEFAULT_CONCURRENCY = 6;

const defaultAuditDirectory = path.join(tmallAutomationProjectRoot, "outputs", "tmall-direct-product-master-export");
const pagewiseAuditDirectory = path.join(tmallAutomationProjectRoot, "outputs", "tmall-pagewise-product-master-export");
const productManagerAuditDirectory = path.join(tmallAutomationProjectRoot, "outputs", "tmall-product-master-export");
const maximumWorkbookBytes = 25 * 1024 * 1024;
const exportPollIntervalMs = 8_000;
const exportOverallTimeoutMs = 15 * 60_000;

type JsonRecord = Record<string, unknown>;
export type TmallMtopListTemplate = {
  tab: string;
  filtertab: string;
  filter: JsonRecord;
  table: JsonRecord;
};
export type TmallDirectProductItem = { itemId: string; catId: string | number };
export type TmallDirectPrimaryImageMeta = {
  itemId: string;
  title: string;
  priceText: string;
  productUrl: string;
  imageUrl: string;
};
export type TmallDirectPrimaryImageIngestResult = {
  status: "imported" | "duplicate" | "empty" | "skipped";
  totalItems: number;
  uniqueImages: number;
  dedupedCount: number;
  skippedCount: number;
  batchId?: string;
  error?: string;
  warnings?: string[];
};
export type TmallDirectProductBatch = {
  index: number;
  items: TmallDirectProductItem[];
  itemDigest: string;
};
export type TmallExportRecord = {
  id: string;
  rowCount: number;
  status: string;
  createdAt: string;
  reportUrl?: string;
};

type BatchFileEvidence = Awaited<ReturnType<typeof inspectTmallMasterFile>> & {
  productIds: string[];
};

type DirectBatchStage = "planned" | "submitting" | "submitted" | "downloading" | "downloaded";
type DirectBatchAudit = {
  index: number;
  itemIds: string[];
  itemDigest: string;
  expectedRows: number;
  stage: DirectBatchStage;
  baselineRecordIds?: string[];
  submittedAt?: string;
  traceId?: string;
  recordId?: string;
  file?: BatchFileEvidence;
};

type DirectMasterStage =
  | "planned"
  | "list_ready"
  | "batch_submitting"
  | "batch_submitted"
  | "downloading"
  | "downloaded"
  | "merged"
  | "importing"
  | "completed"
  | "failed";

type DirectMasterAudit = {
  version: 1;
  protocol: typeof TMALL_DIRECT_PRODUCT_MASTER_PROTOCOL;
  runId: string;
  storeKey: string;
  shopName: string;
  baseUrl: string;
  snapshotDate: string;
  startedAt: string;
  updatedAt: string;
  stage: DirectMasterStage;
  resumeStage?: Exclude<DirectMasterStage, "completed" | "failed">;
  listTemplateDigest?: string;
  itemDigest?: string;
  totalProducts?: number;
  batches: DirectBatchAudit[];
  mergedFile?: Awaited<ReturnType<typeof inspectTmallMasterFile>>;
  importResult?: { status: "imported" | "duplicate"; batchId: string; rowCount: number; warningCount: number };
  primaryImageIngest?: { status: string; totalItems: number; skippedCount: number; warning?: string };
  error?: string;
};

function asRecord(value: unknown): JsonRecord {
  return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {};
}

function safeSegment(value: string) {
  return value.replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_").replace(/\s+/g, "-").slice(0, 80);
}

function activeAuditPath(storeKey: string, directory: string) {
  return path.join(directory, `active-${safeSegment(storeKey)}.json`);
}

function digest(value: unknown) {
  return createHash("sha256").update(JSON.stringify(value)).digest("hex");
}

function normalizeLocalBaseUrl(value: string) {
  const url = new URL(value);
  if (url.protocol !== "http:" || !["localhost", "127.0.0.1"].includes(url.hostname)) {
    throw new Error("天猫 MTOP 货品导入只允许连接本机运营系统");
  }
  return url.toString().replace(/\/$/, "");
}

function shanghaiToday(now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((entry) => entry.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}

function isPlainJsonRecord(value: unknown) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function parseTmallMtopListRequest(input: { url: string; postData: string | null }): TmallMtopListTemplate | null {
  try {
    const url = new URL(input.url);
    if (url.protocol !== "https:" || url.hostname !== "h5api.m.taobao.com"
      || url.pathname !== "/h5/mtop.tmall.sell.pc.manage.async/1.0/"
      || url.searchParams.get("api") !== TMALL_MTOP_API || !input.postData) return null;
    const form = new URLSearchParams(input.postData);
    const rawOuter = form.get("data");
    if (!rawOuter || rawOuter.length > 100_000) return null;
    const outer = asRecord(JSON.parse(rawOuter));
    if (outer.url !== TMALL_MTOP_LIST_PATH || typeof outer.jsonBody !== "string") return null;
    const body = asRecord(JSON.parse(outer.jsonBody));
    const pagination = asRecord(body.pagination);
    if (Number(pagination.current) !== 1 || Number(pagination.pageSize) !== TMALL_MTOP_PAGE_SIZE
      || typeof body.tab !== "string" || body.tab.length > 64
      || typeof body.filtertab !== "string" || body.filtertab.length > 64
      || !isPlainJsonRecord(body.filter) || !isPlainJsonRecord(body.table)) return null;
    const filter = structuredClone(asRecord(body.filter));
    const table = structuredClone(asRecord(body.table));
    if (JSON.stringify({ filter, table }).length > 50_000) return null;
    return { tab: body.tab, filtertab: body.filtertab, filter, table };
  } catch {
    return null;
  }
}

export function buildTmallMtopListBody(template: TmallMtopListTemplate, current: number) {
  if (!Number.isInteger(current) || current < 1 || current > TMALL_MTOP_MAX_PAGES) {
    throw new Error("天猫 MTOP 商品页码无效");
  }
  return {
    tab: template.tab,
    pagination: { current, pageSize: TMALL_MTOP_PAGE_SIZE },
    filtertab: template.filtertab,
    filter: structuredClone(template.filter),
    table: structuredClone(template.table),
  };
}

export function buildTmallMtopSign(token: string, timestamp: string, data: string) {
  return createHash("md5").update(`${token}&${timestamp}&${TMALL_MTOP_APP_KEY}&${data}`).digest("hex");
}

function normalizeItem(value: unknown): TmallDirectProductItem {
  const row = asRecord(value);
  const itemId = extractMtopCellText(row.itemId, ["value", "text", "id"]);
  const catIdRaw = row.catId && typeof row.catId === "object"
    ? extractMtopCellText(row.catId, ["value", "text", "id"])
    : row.catId;
  if (!/^\d{1,32}$/.test(itemId) || !(typeof catIdRaw === "string" || typeof catIdRaw === "number")
    || !String(catIdRaw).trim() || String(catIdRaw).length > 64) {
    throw new Error("天猫 MTOP 商品列表存在无效 itemId/catId");
  }
  return { itemId, catId: catIdRaw };
}

/** Extracts scalar text from Qianniu MTOP componentized table cells (`{ text, value, title, desc }`),
 * strictly refusing to turn non-scalar objects into `"[object Object]"`. */
export function extractMtopCellText(
  value: unknown,
  preferredKeys: readonly string[] = ["text", "title", "value", "label", "name", "min", "price", "desc"],
  depth = 0,
): string {
  if (value === null || value === undefined || depth > 4) return "";
  if (typeof value === "string") return value.trim();
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  if (typeof value === "boolean") return "";
  if (Array.isArray(value)) {
    for (const entry of value) {
      const candidate = extractMtopCellText(entry, preferredKeys, depth + 1);
      if (candidate) return candidate;
    }
    return "";
  }
  if (typeof value === "object") {
    const rec = value as JsonRecord;
    for (const key of preferredKeys) {
      if (!(key in rec)) continue;
      const candidate = extractMtopCellText(rec[key], preferredKeys, depth + 1);
      if (candidate) return candidate;
    }
  }
  return "";
}

function isProductDetailHtmlUrl(urlString: string): boolean {
  try {
    const u = new URL(urlString);
    const host = u.hostname.toLowerCase();
    return ((host === "detail.tmall.com" || host === "item.taobao.com") && /\/item\.htm$/i.test(u.pathname));
  } catch {
    return false;
  }
}

function extractMtopImageUrlFromValue(value: unknown, allowUrlField: boolean, depth = 0): string {
  if (value === null || value === undefined || depth > 4) return "";
  if (typeof value === "string") {
    const normalized = normalizeTmallMtopImageUrl(value);
    return normalized && !isProductDetailHtmlUrl(normalized) ? normalized : "";
  }
  if (Array.isArray(value)) {
    for (const entry of value) {
      const candidate = extractMtopImageUrlFromValue(entry, allowUrlField, depth + 1);
      if (candidate) return candidate;
    }
    return "";
  }
  if (typeof value === "object") {
    const rec = value as JsonRecord;
    const directKeys = ["img", "imgUrl", "img_url", "pic", "picUrl", "pic_url", "image", "imageUrl", "image_url", "mainPic", "mainImgUrl", "auctionImg", "src", "thumb"];
    const keys = allowUrlField ? [...directKeys, "url", "value"] : directKeys;
    for (const key of keys) {
      if (!(key in rec)) continue;
      const candidate = extractMtopImageUrlFromValue(rec[key], true, depth + 1);
      if (candidate) return candidate;
    }
  }
  return "";
}

export function normalizeTmallMtopImageUrl(value: unknown): string {
  if (typeof value !== "string") return "";
  let text = value.trim();
  if (!text) return "";
  if (text.startsWith("//")) text = `https:${text}`;
  try {
    const parsed = new URL(text);
    if ((parsed.protocol !== "https:" && parsed.protocol !== "http:") || parsed.username || parsed.password) {
      return "";
    }
    const host = parsed.hostname.toLowerCase();
    if (!host || host === "localhost" || host.endsWith(".local")
      || /^(127\.|10\.|192\.168\.|169\.254\.|172\.(?:1[6-9]|2\d|3[01])\.)/.test(host)) {
      return "";
    }
    return parsed.toString();
  } catch {
    return "";
  }
}

export function extractTmallMtopPrimaryImages(
  rows: readonly unknown[],
  maxItems = TMALL_MTOP_MAX_ITEMS,
): TmallDirectPrimaryImageMeta[] {
  const seen = new Set<string>();
  const output: TmallDirectPrimaryImageMeta[] = [];
  const imageKeys = ["pic", "picUrl", "pic_url", "image", "imageUrl", "image_url", "img", "imgUrl", "img_url", "mainPic", "mainImgUrl", "auctionImg"] as const;
  const containerKeys = ["itemDesc", "itemInfo", "desc", "goods", "item"] as const;
  for (const rawRow of rows) {
    const row = asRecord(rawRow);
    const itemId = extractMtopCellText(row.itemId, ["value", "text", "id"]);
    if (!/^\d{1,32}$/.test(itemId) || seen.has(itemId)) continue;
    const itemDesc = asRecord(row.itemDesc);
    const info = asRecord(row.itemInfo);
    let imageUrl = "";
    for (const key of imageKeys) {
      imageUrl = extractMtopImageUrlFromValue(row[key], true);
      if (imageUrl) break;
    }
    if (!imageUrl) {
      for (const cKey of containerKeys) {
        imageUrl = extractMtopImageUrlFromValue(row[cKey], false);
        if (imageUrl) break;
      }
    }
    if (!imageUrl) continue;
    seen.add(itemId);
    const title = (
      extractMtopCellText(row.title)
      || extractMtopCellText(row.itemTitle)
      || extractMtopCellText(itemDesc, ["title", "text", "desc", "value", "label"])
      || extractMtopCellText(info, ["title", "text", "desc", "value", "label"])
    ).slice(0, 200);
    const rawPriceText = (
      extractMtopCellText(row.price, ["value", "text", "min", "price"])
      || extractMtopCellText(row.itemPrice, ["value", "text", "min", "price"])
      || extractMtopCellText(row.reservePrice, ["value", "text", "min", "price"])
      || extractMtopCellText(itemDesc.price, ["value", "text", "min", "price"])
      || extractMtopCellText(info.price, ["value", "text", "min", "price"])
    );
    const priceText = rawPriceText.replace(/^[¥￥]\s*/, "").trim().slice(0, 40);
    const productUrl = `https://detail.tmall.com/item.htm?id=${itemId}`;
    output.push({ itemId, title, priceText, productUrl, imageUrl });
    if (output.length >= maxItems) break;
  }
  return output;
}

function detectImageFormat(bytes: Uint8Array): { mimeType: "image/jpeg" | "image/png" | "image/webp"; extension: "jpg" | "png" | "webp" } | null {
  if (bytes.byteLength >= 32 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[bytes.byteLength - 2] === 0xff && bytes[bytes.byteLength - 1] === 0xd9) {
    return { mimeType: "image/jpeg", extension: "jpg" };
  }
  if (bytes.byteLength >= 45 && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47) {
    return { mimeType: "image/png", extension: "png" };
  }
  if (bytes.byteLength >= 30 && Buffer.from(bytes.subarray(0, 4)).toString("ascii") === "RIFF"
    && Buffer.from(bytes.subarray(8, 12)).toString("ascii") === "WEBP") {
    return { mimeType: "image/webp", extension: "webp" };
  }
  return null;
}

function xmlEscape(value: string) {
  return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&apos;");
}

function colLetters(colOneBased: number) {
  let n = colOneBased;
  let result = "";
  while (n > 0) {
    const rem = (n - 1) % 26;
    result = String.fromCharCode(65 + rem) + result;
    n = Math.floor((n - 1) / 26);
  }
  return result;
}

export function buildTmallProductAssetsWorkbook(input: {
  shopName: string;
  entries: ReadonlyArray<{
    meta: TmallDirectPrimaryImageMeta;
    bytes: Uint8Array;
    extension: "jpg" | "png" | "webp";
    sha256: string;
  }>;
}): Uint8Array {
  const headers = ["主图", "ID", "标题", "商品价格", "付款人数", "店铺", "链接"];
  const rowsXml: string[] = [];
  const rowCell = (col: number, row: number, val: string) =>
    `<c r="${colLetters(col)}${row}" t="inlineStr"><is><t>${xmlEscape(val)}</t></is></c>`;
  rowsXml.push(`<row r="1">${headers.map((h, i) => rowCell(i + 1, 1, h)).join("")}</row>`);

  const mediaByHash = new Map<string, { path: string; bytes: Uint8Array; rId: string; extension: string }>();
  const anchors: string[] = [];
  const drawingRels: string[] = [];
  const extensions = new Set<string>();

  input.entries.forEach((entry, idx) => {
    const rowNumber = idx + 2;
    rowsXml.push(
      `<row r="${rowNumber}">${[
        rowCell(1, rowNumber, ""),
        rowCell(2, rowNumber, entry.meta.itemId),
        rowCell(3, rowNumber, entry.meta.title || entry.meta.itemId),
        rowCell(4, rowNumber, entry.meta.priceText || "0"),
        rowCell(5, rowNumber, "0"),
        rowCell(6, rowNumber, input.shopName),
        rowCell(7, rowNumber, entry.meta.productUrl),
      ].join("")}</row>`,
    );
    let media = mediaByHash.get(entry.sha256);
    if (!media) {
      const rId = `rId${mediaByHash.size + 1}`;
      const mediaPath = `xl/media/image${mediaByHash.size + 1}.${entry.extension}`;
      media = { path: mediaPath, bytes: entry.bytes, rId, extension: entry.extension };
      mediaByHash.set(entry.sha256, media);
      extensions.add(entry.extension);
      drawingRels.push(
        `<Relationship Id="${rId}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image${mediaByHash.size}.${entry.extension}"/>`,
      );
    }
    const rowZero = rowNumber - 1;
    anchors.push(
      `<xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>${rowZero}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>`
      + `<xdr:to><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>${rowZero + 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>`
      + `<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="${idx + 1}" name="Pic${idx + 1}"/><xdr:cNvPicPr/></xdr:nvPicPr>`
      + `<xdr:blipFill><a:blip xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="${media.rId}"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>`
      + `<xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic><xdr:clientData/></xdr:twoCellAnchor>`,
    );
  });

  const extDefaults = [...extensions]
    .map((ext) => `<Default Extension="${ext}" ContentType="${ext === "png" ? "image/png" : ext === "webp" ? "image/webp" : "image/jpeg"}"/>`)
    .join("");
  const files: Record<string, Uint8Array> = {
    "[Content_Types].xml": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">`
      + `<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>`
      + `<Default Extension="xml" ContentType="application/xml"/>`
      + extDefaults
      + `<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>`
      + `<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`
      + `<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>`
      + `</Types>`,
    ),
    "_rels/.rels": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`
      + `<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>`
      + `</Relationships>`,
    ),
    "xl/workbook.xml": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">`
      + `<sheets><sheet name="商品图" sheetId="1" r:id="rId1"/></sheets></workbook>`,
    ),
    "xl/_rels/workbook.xml.rels": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`
      + `<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>`
      + `</Relationships>`,
    ),
    "xl/worksheets/sheet1.xml": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">`
      + `<sheetData>${rowsXml.join("")}</sheetData><drawing r:id="rId1"/></worksheet>`,
    ),
    "xl/worksheets/_rels/sheet1.xml.rels": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`
      + `<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>`
      + `</Relationships>`,
    ),
    "xl/drawings/drawing1.xml": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">`
      + `${anchors.join("")}</xdr:wsDr>`,
    ),
    "xl/drawings/_rels/drawing1.xml.rels": strToU8(
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`
      + `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`
      + `${drawingRels.join("")}</Relationships>`,
    ),
  };
  for (const media of mediaByHash.values()) {
    files[media.path] = media.bytes;
  }
  return zipSync(files, { level: 6 });
}

export async function ingestTmallDirectPrimaryImages(options: {
  baseUrl: string;
  shopName: string;
  snapshotDate: string;
  items: readonly TmallDirectPrimaryImageMeta[];
  request?: typeof fetch;
  imageRequest?: typeof fetch;
  concurrency?: number;
  maxItems?: number;
}): Promise<TmallDirectPrimaryImageIngestResult> {
  const MAX_SINGLE_BYTES = 6 * 1024 * 1024;
  const MAX_TOTAL_BYTES = 64 * 1024 * 1024;
  const CHUNK_BYTES = 2 * 1024 * 1024;
  const MAX_WARNING_SAMPLES = 20;
  const fetcher = options.request ?? fetch;
  const imgFetcher = options.imageRequest ?? fetch;
  const maxItems = Math.max(1, Math.min(TMALL_MTOP_MAX_ITEMS, Math.trunc(options.maxItems ?? TMALL_MTOP_MAX_ITEMS)));
  const concurrency = Math.max(1, Math.min(16, Math.trunc(options.concurrency ?? TMALL_PRIMARY_IMAGE_DEFAULT_CONCURRENCY)));
  if (options.items.length === 0) {
    return { status: "empty", totalItems: 0, uniqueImages: 0, dedupedCount: 0, skippedCount: 0 };
  }
  const targetItems = options.items.slice(0, maxItems);
  type DownloadedAsset =
    | { ok: true; bytes: Uint8Array; extension: "jpg" | "png" | "webp"; sha256: string }
    | { ok: false; reason: string };
  const inflightByUrl = new Map<string, Promise<DownloadedAsset>>();

  const fetchImageOnce = (url: string): Promise<DownloadedAsset> => {
    const existing = inflightByUrl.get(url);
    if (existing) return existing;
    const promise = (async (): Promise<DownloadedAsset> => {
      try {
        const resp = await imgFetcher(url, { redirect: "follow", signal: AbortSignal.timeout(15_000) });
        if (!resp.ok || !resp.body) {
          return { ok: false, reason: `HTTP_${resp.status}` };
        }
        const declared = Number(resp.headers.get("content-length") ?? 0);
        if (Number.isFinite(declared) && declared > MAX_SINGLE_BYTES) {
          return { ok: false, reason: `OVERSIZED_HEADER_${declared}` };
        }
        const buf = new Uint8Array(await resp.arrayBuffer());
        const fmt = detectImageFormat(buf);
        if (!fmt || buf.byteLength === 0 || buf.byteLength > MAX_SINGLE_BYTES) {
          return { ok: false, reason: buf.byteLength > MAX_SINGLE_BYTES ? `OVERSIZED_BODY_${buf.byteLength}` : "INVALID_IMAGE_FORMAT" };
        }
        const sha256 = createHash("sha256").update(buf).digest("hex");
        return { ok: true, bytes: buf, extension: fmt.extension, sha256 };
      } catch (err) {
        const msg = (err instanceof Error ? err.message : String(err)).replace(/\s+/g, " ").slice(0, 120);
        return { ok: false, reason: `FETCH_ERROR:${msg}` };
      }
    })();
    inflightByUrl.set(url, promise);
    return promise;
  };

  const fetchedResults = new Array<{ meta: TmallDirectPrimaryImageMeta; asset: DownloadedAsset }>(targetItems.length);
  let cursor = 0;
  const workerCount = Math.min(concurrency, targetItems.length);
  await Promise.all(
    Array.from({ length: workerCount }, async () => {
      while (true) {
        const idx = cursor;
        cursor += 1;
        if (idx >= targetItems.length) break;
        const meta = targetItems[idx]!;
        const url = normalizeTmallMtopImageUrl(meta.imageUrl);
        if (!url || isProductDetailHtmlUrl(url)) {
          fetchedResults[idx] = { meta, asset: { ok: false, reason: "INVALID_IMAGE_URL" } };
          continue;
        }
        const asset = await fetchImageOnce(url);
        fetchedResults[idx] = { meta, asset };
      }
    }),
  );

  const shaCache = new Map<string, { bytes: Uint8Array; extension: "jpg" | "png" | "webp"; sha256: string }>();
  const resolved: Array<{ meta: TmallDirectPrimaryImageMeta; bytes: Uint8Array; extension: "jpg" | "png" | "webp"; sha256: string }> = [];
  const warnings: string[] = [];
  let totalBytes = 0;
  let skippedCount = Math.max(0, options.items.length - targetItems.length);
  if (options.items.length > targetItems.length) {
    warnings.push(`ITEMS_CAPPED:${options.items.length}->${targetItems.length}`);
  }

  for (const entry of fetchedResults) {
    if (!entry.asset.ok) {
      skippedCount += 1;
      if (warnings.length < MAX_WARNING_SAMPLES) {
        warnings.push(`item=${entry.meta.itemId}:${entry.asset.reason}`);
      }
      continue;
    }
    let cached = shaCache.get(entry.asset.sha256);
    if (!cached) {
      if (totalBytes + entry.asset.bytes.byteLength > MAX_TOTAL_BYTES) {
        skippedCount += 1;
        if (warnings.length < MAX_WARNING_SAMPLES) {
          warnings.push(`item=${entry.meta.itemId}:TOTAL_BYTES_CAP_EXCEEDED`);
        }
        continue;
      }
      totalBytes += entry.asset.bytes.byteLength;
      cached = { bytes: entry.asset.bytes, extension: entry.asset.extension, sha256: entry.asset.sha256 };
      shaCache.set(entry.asset.sha256, cached);
    }
    resolved.push({ meta: entry.meta, ...cached });
  }

  if (skippedCount > 0) {
    console.warn(
      `[tmall-primary-images] shop=${options.shopName} snapshot=${options.snapshotDate} resolved=${resolved.length} skipped=${skippedCount} sample=${warnings.slice(0, 3).join("; ")}`,
    );
  }

  if (resolved.length === 0) {
    return {
      status: "skipped",
      totalItems: 0,
      uniqueImages: 0,
      dedupedCount: 0,
      skippedCount,
      ...(warnings.length > 0 ? { warnings } : {}),
    };
  }

  const workbookBytes = buildTmallProductAssetsWorkbook({ shopName: options.shopName, entries: resolved });
  const fileName = `${safeSegment(options.shopName)}-mtop-assets-${options.snapshotDate}.xlsx`;
  const fingerprint = createHash("sha256").update(workbookBytes).digest("hex");
  const chunkCount = Math.max(1, Math.ceil(workbookBytes.byteLength / CHUNK_BYTES));

  const initResp = await fetcher(`${options.baseUrl}/api/netshop/import/chunks`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      action: "init",
      source: "tmall_product_assets",
      fileName,
      fileSizeBytes: workbookBytes.byteLength,
      chunkCount,
      fingerprint,
      shopName: options.shopName,
      snapshotDate: options.snapshotDate,
    }),
    signal: AbortSignal.timeout(30_000),
  });
  const initPayload = await initResp.json().catch(() => null) as { ok?: boolean; upload?: { id?: string }; message?: string } | null;
  if (!initResp.ok || !initPayload?.ok || !initPayload.upload?.id) {
    throw new Error(initPayload?.message ?? `天猫主图分片初始化失败（HTTP ${initResp.status}）`);
  }
  const uploadId = initPayload.upload.id;

  for (let chunkIndex = 0; chunkIndex < chunkCount; chunkIndex += 1) {
    const slice = workbookBytes.subarray(chunkIndex * CHUNK_BYTES, Math.min(workbookBytes.byteLength, (chunkIndex + 1) * CHUNK_BYTES));
    const putResp = await fetcher(`${options.baseUrl}/api/netshop/import/chunks`, {
      method: "PUT",
      headers: {
        "content-type": "application/octet-stream",
        "x-upload-id": uploadId,
        "x-chunk-index": String(chunkIndex),
      },
      body: Buffer.from(slice),
      signal: AbortSignal.timeout(60_000),
    });
    if (!putResp.ok) {
      throw new Error(`天猫主图分片 ${chunkIndex + 1}/${chunkCount} 上传失败（HTTP ${putResp.status}）`);
    }
  }

  const completeResp = await fetcher(`${options.baseUrl}/api/netshop/import/chunks`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      action: "complete",
      source: "tmall_product_assets",
      uploadId,
      shopName: options.shopName,
      snapshotDate: options.snapshotDate,
    }),
    signal: AbortSignal.timeout(120_000),
  });
  const completePayload = await completeResp.json().catch(() => null) as { status?: string; batch?: { id?: string }; message?: string } | null;
  if (!completeResp.ok || !completePayload?.batch?.id) {
    throw new Error(completePayload?.message ?? `天猫主图合并入库失败（HTTP ${completeResp.status}）`);
  }
  return {
    status: completePayload.status === "duplicate" ? "duplicate" : "imported",
    batchId: completePayload.batch.id,
    totalItems: resolved.length,
    uniqueImages: shaCache.size,
    dedupedCount: resolved.length - shaCache.size,
    skippedCount,
    ...(warnings.length > 0 ? { warnings } : {}),
  };
}

export function makeTmallDirectProductBatches(items: readonly TmallDirectProductItem[]) {
  if (items.length < 1 || items.length > TMALL_MTOP_PAGE_SIZE * TMALL_MTOP_MAX_PAGES) {
    throw new Error("天猫出售中商品数量无效");
  }
  const ordered = [...items].sort((left, right) => left.itemId.localeCompare(right.itemId, "en"));
  if (new Set(ordered.map((item) => item.itemId)).size !== ordered.length) {
    throw new Error("天猫 MTOP 商品列表存在重复 itemId");
  }
  const batches: TmallDirectProductBatch[] = [];
  for (let offset = 0; offset < ordered.length; offset += TMALL_MTOP_PAGE_SIZE) {
    const batchItems = ordered.slice(offset, offset + TMALL_MTOP_PAGE_SIZE);
    batches.push({ index: batches.length + 1, items: batchItems, itemDigest: digest(batchItems) });
  }
  return batches;
}

function recordFromValue(value: unknown): TmallExportRecord | null {
  const row = asRecord(value);
  const id = String(row.id ?? "").trim();
  const rowCount = Number(row.rowCount ?? row.totalRows ?? row.totalRow ?? row.totalCount ?? row.recordCount
    ?? row.rowNum ?? row.totalNum ?? row.successTotal);
  const status = String(row.taskStatus ?? row.status ?? row.statusDesc ?? row.state ?? row.statusName ?? "").trim();
  const createdAt = String(row.gmtCreate ?? row.createdAt ?? row.createTime ?? "").trim();
  const reportUrl = [row.reportUrl, row.downloadUrl, row.fileUrl]
    .find((candidate) => typeof candidate === "string" && candidate.trim()) as string | undefined;
  if (!id || !Number.isInteger(rowCount) || rowCount < 0 || !status || !createdAt) return null;
  return { id, rowCount, status, createdAt, ...(reportUrl ? { reportUrl } : {}) };
}

export function extractTmallExportRecords(value: unknown) {
  const candidates: TmallExportRecord[][] = [];
  const recordContainerKeys = new Set(["dataSource", "records", "recordList", "list", "rows"]);
  const walk = (current: unknown, parentKey?: string) => {
    if (Array.isArray(current)) {
      if (current.length === 0 && parentKey && recordContainerKeys.has(parentKey)) {
        candidates.push([]);
      } else if (current.length > 0) {
        const records = current.map(recordFromValue);
        if (records.every((record) => record !== null)) candidates.push(records as TmallExportRecord[]);
      }
      for (const item of current) walk(item);
      return;
    }
    if (current && typeof current === "object") {
      for (const [key, child] of Object.entries(current as JsonRecord)) walk(child, key);
    }
  };
  walk(value);
  const unique = new Map(candidates.map((records) => [JSON.stringify(records), records]));
  if (unique.size !== 1) throw new Error(unique.size === 0
    ? "天猫导出记录响应中没有唯一记录数组"
    : "天猫导出记录响应中出现多个不同记录数组");
  return [...unique.values()][0]!;
}

export function resolveTmallDirectProductMasterSnapshotDate(
  requestedDate: string | undefined,
  activeDate: string | undefined,
  today = shanghaiToday(),
) {
  for (const value of [requestedDate, activeDate, today]) {
    if (value !== undefined && !/^\d{4}-\d{2}-\d{2}$/.test(value)) {
      throw new Error("天猫货品快照日期必须是 YYYY-MM-DD");
    }
  }
  if (requestedDate && activeDate && requestedDate !== activeDate) {
    throw new Error(`存在未完成的 MTOP 货品清单 ${activeDate}，拒绝覆盖为 ${requestedDate}`);
  }
  return activeDate ?? requestedDate ?? today;
}

function parseShanghaiTimestamp(value: string) {
  const conventional = value.match(/^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)$/);
  const parsed = conventional
    ? Date.parse(`${conventional[1]}T${conventional[2]!.length === 5 ? `${conventional[2]}:00` : conventional[2]}+08:00`)
    : Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function recordFailed(status: string) {
  return /FAIL|ERROR|CANCEL|失败|取消/i.test(status);
}

function recordCompleted(status: string) {
  return /已完成|成功|SUCCESS|FINISH|DONE/i.test(status);
}

export function selectNewTmallExportRecord(input: {
  records: readonly TmallExportRecord[];
  baselineRecordIds: readonly string[];
  expectedRows: number;
  submittedAt: string;
  now?: Date;
}) {
  const baseline = new Set(input.baselineRecordIds);
  const fresh = input.records.filter((record) => !baseline.has(record.id));
  if (fresh.length > 1) throw new Error("提交后出现多个新天猫导出记录，无法唯一认领本批任务");
  const record = fresh[0];
  if (!record) return null;
  if (record.rowCount !== input.expectedRows) {
    throw new Error(`天猫导出记录 ${record.id} 行数 ${record.rowCount} 与本批 ${input.expectedRows} 不一致`);
  }
  const createdAt = parseShanghaiTimestamp(record.createdAt);
  const submittedAt = Date.parse(input.submittedAt);
  const now = (input.now ?? new Date()).getTime();
  if (createdAt === null || !Number.isFinite(submittedAt)
    || createdAt < submittedAt - 2 * 60_000 || createdAt > now + 5 * 60_000) {
    throw new Error(`天猫导出记录 ${record.id} 创建时间不在本批安全时间窗`);
  }
  if (recordFailed(record.status)) throw new Error(`天猫导出记录 ${record.id} 已失败（${record.status}）`);
  return record;
}

export function assertTmallProductDownloadUrl(value: unknown) {
  if (typeof value !== "string") throw new Error("天猫商品导出记录缺少下载链接");
  const url = new URL(value);
  if (url.protocol !== "https:" || !/^excel-tmall-item\.oss-[a-z0-9-]+\.aliyuncs\.com$/i.test(url.hostname)
    || url.username || url.password) {
    throw new Error("天猫商品导出链接不在受控 HTTPS OSS 域名");
  }
  return url.toString();
}

export function parseTmallExportSubmitResult(value: unknown) {
  const result = asRecord(value);
  if (result.success !== true) throw new Error("天猫 MTOP 商品批量导出任务未明确返回 success=true");
  const traceId = String(result.traceId ?? asRecord(result.data).traceId ?? "").trim();
  if (!/^[A-Za-z0-9._:-]{1,256}$/.test(traceId)) throw new Error("天猫 MTOP 商品批量导出未返回安全 traceId");
  return { traceId };
}

async function readApiJson(response: APIResponse, label: string) {
  const bytes = await response.body();
  if (!response.ok() || bytes.byteLength === 0) {
    throw new Error(`${label}失败（HTTP ${response.status()}，响应为空或状态异常）`);
  }
  try {
    return JSON.parse(bytes.toString("utf8")) as unknown;
  } catch {
    throw new Error(`${label}未返回 JSON`);
  }
}

class TmallMtopClient {
  constructor(private readonly context: BrowserContext, private readonly api: APIRequestContext = context.request) {}

  private async token() {
    const cookies = await this.context.cookies("https://h5api.m.taobao.com");
    const raw = cookies.find((cookie) => cookie.name === "_m_h5_tk")?.value ?? "";
    return raw.split("_")[0] ?? "";
  }

  private async rawCall(data: string, label: string) {
    const token = await this.token();
    const timestamp = String(Date.now());
    const url = new URL(TMALL_MTOP_URL);
    url.searchParams.set("jsv", "2.7.4");
    url.searchParams.set("appKey", TMALL_MTOP_APP_KEY);
    url.searchParams.set("t", timestamp);
    url.searchParams.set("sign", buildTmallMtopSign(token, timestamp, data));
    url.searchParams.set("api", TMALL_MTOP_API);
    url.searchParams.set("v", "1.0");
    url.searchParams.set("type", "originaljson");
    url.searchParams.set("dataType", "json");
    const response = await this.api.post(url.toString(), {
      form: { data },
      headers: {
        accept: "application/json, text/plain, */*",
        origin: "https://myseller.taobao.com",
        referer: "https://myseller.taobao.com/",
      },
      timeout: 60_000,
    });
    return readApiJson(response, label);
  }

  async call(dataObject: JsonRecord, label: string) {
    const data = JSON.stringify(dataObject);
    let response = await this.rawCall(data, label);
    let ret = Array.isArray(asRecord(response).ret) ? (asRecord(response).ret as unknown[]).map(String) : [];
    const initialTokenFailure = ret.some((entry) => /TOKEN_EXOIRED|TOKEN_EMPTY/i.test(entry));
    if (initialTokenFailure) {
      response = await this.rawCall(data, `${label}（换 token 后单次重试）`);
      ret = Array.isArray(asRecord(response).ret) ? (asRecord(response).ret as unknown[]).map(String) : [];
    }
    const head = ret[0] ?? "";
    if (!head.startsWith("SUCCESS")) {
      const message = ret.join(" ");
      if (/SESSION_EXPIRED|NEED_LOGIN|ILLEGAL_ACCESS|TOKEN_/i.test(message)) {
        throw new Error(`waiting_login：天猫 MTOP 登录态无效（${message.slice(0, 180)}）`);
      }
      if (/RGV587|FLOW_LIMIT|风控|限流/i.test(message)) {
        throw new Error(`天猫 MTOP 触发风控或限流（${message.slice(0, 180)}）`);
      }
      throw new Error(`${label}业务失败（${message.slice(0, 180) || "缺少 ret"}）`);
    }
    const result = asRecord(asRecord(response).data).result;
    if (typeof result === "string") {
      try {
        return asRecord(JSON.parse(result));
      } catch {
        throw new Error(`${label}的 data.result 不是 JSON`);
      }
    }
    return asRecord(result);
  }
}

export async function captureTmallMtopListTemplate(page: Page, store: TmallStore) {
  reportIsolatedHelperPhase("master_template_capture");
  const requestPromise = page.waitForRequest((request) => parseTmallMtopListRequest({
    url: request.url(),
    postData: request.postData(),
  }) !== null, { timeout: 60_000 }).then(request => ({ request }), error => ({ error }));
  reportIsolatedHelperPhase("master_template_navigation");
  await page.goto(TMALL_SELLER_ON_SALE_URL, { waitUntil: "domcontentloaded", timeout: 60_000 });
  reportIsolatedHelperPhase("master_template_identity");
  await ensureTmallSellerSession(page, store);
  reportIsolatedHelperPhase("master_template_wait");
  const captured = await requestPromise;
  if ("error" in captured) throw captured.error;
  const request = captured.request;
  const template = parseTmallMtopListRequest({ url: request.url(), postData: request.postData() });
  if (!template) throw new Error("未捕获千牛出售中页面的 MTOP 列表请求模板");
  return template;
}

async function listAllItems(client: TmallMtopClient, template: TmallMtopListTemplate) {
  const items: TmallDirectProductItem[] = [];
  const rawRows: unknown[] = [];
  let expectedTotal: number | null = null;
  for (let current = 1; current <= TMALL_MTOP_MAX_PAGES; current += 1) {
    const result = await client.call({
      url: TMALL_MTOP_LIST_PATH,
      jsonBody: JSON.stringify(buildTmallMtopListBody(template, current)),
    }, `读取天猫出售中商品第 ${current} 页`);
    const data = asRecord(result.data);
    const pagination = asRecord(data.pagination);
    const total = Number(pagination.total);
    const pageSize = Number(pagination.pageSize);
    const responseCurrent = Number(pagination.current ?? current);
    const rows = asRecord(data.table).dataSource;
    if (!Number.isInteger(total) || total <= 0 || pageSize !== TMALL_MTOP_PAGE_SIZE
      || responseCurrent !== current || !Array.isArray(rows)) {
      throw new Error("天猫 MTOP 商品分页回显的 total/current/pageSize/table 无效");
    }
    if (expectedTotal === null) expectedTotal = total;
    if (total !== expectedTotal) throw new Error("天猫出售中商品总数在同一轮分页期间发生变化");
    const expectedRows = Math.min(TMALL_MTOP_PAGE_SIZE, total - items.length);
    if (rows.length !== expectedRows) {
      throw new Error(`天猫 MTOP 第 ${current} 页返回 ${rows.length} 行，期望 ${expectedRows} 行`);
    }
    items.push(...rows.map(normalizeItem));
    rawRows.push(...rows);
    if (items.length === total) break;
    await new Promise((resolve) => setTimeout(resolve, 1_200));
  }
  if (expectedTotal === null || items.length !== expectedTotal) {
    throw new Error(`天猫 MTOP 分页只取得 ${items.length} 个商品，未覆盖回显总数 ${expectedTotal ?? "未知"}`);
  }
  if (new Set(items.map((item) => item.itemId)).size !== items.length) {
    throw new Error("天猫 MTOP 跨页商品存在重复 itemId");
  }
  return { items, total: expectedTotal, primaryImages: extractTmallMtopPrimaryImages(rawRows) };
}

async function fetchExportRecords(api: APIRequestContext) {
  const response = await api.get(TMALL_EXPORT_RECORDS_URL, {
    headers: {
      accept: "application/json, text/plain, */*",
      referer: "https://sell.publish.tmall.com/excel/manager/render.htm?tab=export",
    },
    timeout: 60_000,
  });
  return extractTmallExportRecords(await readApiJson(response, "读取天猫商品导出记录"));
}

async function submitBatch(client: TmallMtopClient, batch: TmallDirectProductBatch) {
  const itemIds = batch.items.map((item) => item.itemId);
  const payload = {
    itemId: itemIds,
    jsonBody: {
      auctionids: itemIds,
      rowRecord: batch.items.map((item) => ({ catId: item.catId, itemId: item.itemId })),
    },
  };
  const result = await client.call({
    url: TMALL_MTOP_EXPORT_PATH,
    jsonBody: JSON.stringify(payload),
  }, `提交天猫商品导出第 ${batch.index} 批`);
  return parseTmallExportSubmitResult(result);
}

async function waitForNewRecord(input: {
  api: APIRequestContext;
  audit: DirectBatchAudit;
  deadline: number;
}) {
  if (!input.audit.baselineRecordIds || !input.audit.submittedAt) {
    throw new Error("天猫商品导出批次缺少提交前记录基线或提交时间");
  }
  while (Date.now() < input.deadline) {
    const records = await fetchExportRecords(input.api);
    const record = selectNewTmallExportRecord({
      records,
      baselineRecordIds: input.audit.baselineRecordIds,
      expectedRows: input.audit.expectedRows,
      submittedAt: input.audit.submittedAt,
    });
    if (record) {
      if (recordCompleted(record.status)) {
        assertTmallProductDownloadUrl(record.reportUrl);
        return record;
      }
    }
    await new Promise((resolve) => setTimeout(resolve, exportPollIntervalMs));
  }
  throw new Error(`天猫商品导出第 ${input.audit.index} 批在总计 15 分钟等待窗内未完成`);
}

async function reacquireRecord(api: APIRequestContext, batch: DirectBatchAudit) {
  if (!batch.recordId) throw new Error("天猫商品导出下载阶段缺少绑定的 recordId");
  const records = await fetchExportRecords(api);
  const matching = records.filter((record) => record.id === batch.recordId);
  if (matching.length !== 1) throw new Error(`无法从导出记录唯一恢复 recordId=${batch.recordId}`);
  const record = matching[0]!;
  if (record.rowCount !== batch.expectedRows || !recordCompleted(record.status) || recordFailed(record.status)) {
    throw new Error(`恢复的天猫导出记录 ${record.id} 状态或行数不一致`);
  }
  assertTmallProductDownloadUrl(record.reportUrl);
  return record;
}

/** A dropped connection (`fetch failed`, `terminated`) is a TypeError. Downloading
 * the finished file again changes nothing at Tmall, so it is repeated at once, up to
 * three times, instead of an hour later. An answer, a timeout or a wrong file is not. */
export async function downloadTmallProductWorkbook(url: string, request: typeof fetch = fetch,
  wait: (milliseconds: number) => Promise<void> = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds))) {
  for (let attempt = 0; ; attempt++) {
    try { return await boundedDownload(url, request); } catch (error) {
      if (!(error instanceof TypeError) || attempt >= 3) throw error;
      await wait(2_000 * 2 ** attempt);
    }
  }
}

async function boundedDownload(url: string, request: typeof fetch) {
  const response = await request(url, { redirect: "follow", signal: AbortSignal.timeout(180_000) });
  if (!response.ok || !response.body) throw new Error(`天猫商品 XLSX 下载失败（HTTP ${response.status}）`);
  const declared = Number(response.headers.get("content-length") ?? 0);
  if (Number.isFinite(declared) && declared > maximumWorkbookBytes) throw new Error("天猫商品 XLSX 超过 25MB 上限");
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  while (true) {
    const part = await reader.read();
    if (part.done) break;
    total += part.value.byteLength;
    if (total > maximumWorkbookBytes) {
      await reader.cancel();
      throw new Error("天猫商品 XLSX 超过 25MB 上限");
    }
    chunks.push(part.value);
  }
  const bytes = Buffer.concat(chunks.map((chunk) => Buffer.from(chunk)));
  if (bytes.byteLength < 4 || bytes[0] !== 0x50 || bytes[1] !== 0x4b) {
    throw new Error("天猫商品导出文件缺少 XLSX ZIP 魔数");
  }
  return bytes;
}

async function inspectBatchFile(input: {
  filePath: string;
  store: TmallStore;
  snapshotDate: string;
  expectedItemIds: readonly string[];
}) {
  const evidence = await inspectTmallMasterFile(input.filePath, input.store, input.snapshotDate);
  const bytes = new Uint8Array(await readFile(evidence.filePath));
  const inspection = await inspectTmallImportBytes({
    source: "tmall_product_master",
    bytes,
    fileName: evidence.fileName,
    fileSizeBytes: bytes.byteLength,
    platform: "天猫",
    shopName: input.store.shopName,
    snapshotDate: input.snapshotDate,
  });
  if (inspection.errors.length > 0) throw new Error("天猫分批商品 XLSX 二次解析失败");
  const productIds = inspection.rows.map((row) => String((row.raw as JsonRecord)["商品ID"] ?? "").trim());
  const expected = [...input.expectedItemIds].sort((left, right) => left.localeCompare(right, "en"));
  const actual = [...new Set(productIds)].sort((left, right) => left.localeCompare(right, "en"));
  if (productIds.some((itemId) => !itemId) || evidence.uniqueProductCount !== expected.length
    || JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw new Error("天猫分批商品 XLSX 的商品 ID 集合与提交批次不一致");
  }
  return { ...evidence, productIds: actual };
}

export async function assertNoLegacyMasterAction(
  store: Pick<TmallStore, "storeKey">,
  directories: readonly string[] = [pagewiseAuditDirectory, productManagerAuditDirectory],
) {
  for (const directory of directories) {
    const filePath = activeAuditPath(store.storeKey, directory);
    if (await stat(filePath).then(() => true).catch((error: NodeJS.ErrnoException) => {
      if (error.code === "ENOENT") return false;
      throw error;
    })) {
      throw new Error(`检测到原 M 节点活动清单 ${path.basename(directory)}，拒绝由 MTOP 直连候选接管`);
    }
  }
}

async function readAudit(store: TmallStore, directory: string) {
  const filePath = activeAuditPath(store.storeKey, directory);
  try {
    const audit = JSON.parse(await readFile(filePath, "utf8")) as DirectMasterAudit;
    if (audit.version !== 1 || audit.protocol !== TMALL_DIRECT_PRODUCT_MASTER_PROTOCOL
      || audit.storeKey !== store.storeKey || audit.shopName !== store.shopName || !audit.runId
      || !Array.isArray(audit.batches) || !audit.stage) {
      throw new Error("天猫 MTOP 货品活动清单结构或店铺身份无效");
    }
    return audit;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}

async function persistAudit(audit: DirectMasterAudit, directory: string) {
  audit.updatedAt = new Date().toISOString();
  await mkdir(directory, { recursive: true });
  await writeJsonAtomic(activeAuditPath(audit.storeKey, directory), audit);
}

function batchesMatchAudit(batches: readonly TmallDirectProductBatch[], audit: DirectMasterAudit) {
  return audit.batches.length === batches.length && audit.batches.every((saved, index) => {
    const current = batches[index];
    return current?.index === saved.index && current.itemDigest === saved.itemDigest
      && JSON.stringify(current.items.map((item) => item.itemId)) === JSON.stringify(saved.itemIds);
  });
}

export async function runTmallDirectProductMasterStage(options: {
  storeKey: string;
  baseUrl?: string;
  request?: typeof fetch;
  downloadRequest?: typeof fetch;
  snapshotDate?: string;
  auditDirectory?: string;
}): Promise<TmallProductMasterStageResult> {
  reportIsolatedHelperPhase("master_start");
  const store = await getTmallStore(options.storeKey);
  assertTmallDirectMasterStore(store.storeKey);
  const baseUrl = normalizeLocalBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");
  const auditDirectory = path.resolve(options.auditDirectory ?? defaultAuditDirectory);
  await assertNoLegacyMasterAction(store);
  await mkdir(auditDirectory, { recursive: true });
  let audit = await readAudit(store, auditDirectory);
  const snapshotDate = resolveTmallDirectProductMasterSnapshotDate(
    options.snapshotDate,
    audit?.snapshotDate,
  );
  const now = new Date().toISOString();
  audit ??= {
    version: 1,
    protocol: TMALL_DIRECT_PRODUCT_MASTER_PROTOCOL,
    runId: randomUUID(),
    storeKey: store.storeKey,
    shopName: store.shopName,
    baseUrl,
    snapshotDate,
    startedAt: now,
    updatedAt: now,
    stage: "planned",
    batches: [],
  };
  if (audit.baseUrl !== baseUrl) throw new Error("天猫 MTOP 货品活动清单的运营系统地址不一致");
  await persistAudit(audit, auditDirectory);
  reportIsolatedHelperPhase("master_audit_saved");
  reportIsolatedHelperPhase("master_authentication");
  await ensureTmallStoreAuthenticatedSession(store.storeKey);
  reportIsolatedHelperPhase("master_browser_connect");
  const browser = await connectPlaywrightBrowser(store.browser.debugPort);
  reportIsolatedHelperPhase("master_browser_connected");
  let dialogGuard: ReturnType<typeof installPromotionNativeDialogGuard> | undefined;
  try {
    const context = browser.contexts()[0];
    if (!context) throw new Error(`${store.shopName} 独立 Chromium 没有可用上下文`);
    const pages = context.pages();
    const page = pages.find((candidate) => /myseller\.taobao\.com/i.test(candidate.url())) ?? await context.newPage();
    page.setDefaultTimeout(15_000);
    dialogGuard = installPromotionNativeDialogGuard(page, "货品");
    const template = await captureTmallMtopListTemplate(page, store);
    await dialogGuard.assertSafe();
    const client = new TmallMtopClient(context);
    reportIsolatedHelperPhase("master_list_read");
    const listed = await listAllItems(client, template);
    await dialogGuard.assertSafe();
    reportIsolatedHelperPhase("master_list_ready");
    const batches = makeTmallDirectProductBatches(listed.items);
    const templateDigest = digest(template);
    const itemDigest = digest(batches.map((batch) => batch.itemDigest));
    if (audit.listTemplateDigest && audit.listTemplateDigest !== templateDigest) {
      throw new Error("千牛出售中页面的 MTOP 查询模板在恢复期间发生变化");
    }
    if (audit.itemDigest && (audit.itemDigest !== itemDigest || audit.totalProducts !== listed.total
      || !batchesMatchAudit(batches, audit))) {
      throw new Error("天猫出售中商品集合在 MTOP 导出恢复期间发生变化，拒绝继续补批");
    }
    if (!audit.itemDigest) {
      audit.listTemplateDigest = templateDigest;
      audit.itemDigest = itemDigest;
      audit.totalProducts = listed.total;
      audit.batches = batches.map((batch) => ({
        index: batch.index,
        itemIds: batch.items.map((item) => item.itemId),
        itemDigest: batch.itemDigest,
        expectedRows: batch.items.length,
        stage: "planned",
      }));
      audit.stage = "list_ready";
      await persistAudit(audit, auditDirectory);
    }
    if (audit.batches.some((batch) => batch.stage === "submitting")) {
      throw new Error("MTOP 商品导出停在提交响应未决阶段，必须人工核对导出记录，禁止自动重提");
    }
    const pollDeadline = Date.now() + exportOverallTimeoutMs;
    for (const [index, batch] of batches.entries()) {
      await dialogGuard.assertSafe();
      const saved = audit.batches[index]!;
      if (saved.stage === "downloaded" && saved.file) {
        const checked = await inspectBatchFile({
          filePath: saved.file.filePath,
          store,
          snapshotDate,
          expectedItemIds: saved.itemIds,
        });
        if (checked.sha256 !== saved.file.sha256 || checked.rowCount !== saved.file.rowCount) {
          throw new Error(`恢复时第 ${saved.index} 批商品文件与活动清单证据不一致`);
        }
        continue;
      }
      if (saved.stage === "planned") {
        const baseline = await fetchExportRecords(context.request);
        if (new Set(baseline.map((record) => record.id)).size !== baseline.length) {
          throw new Error("天猫商品导出记录基线存在重复 id");
        }
        await dialogGuard.assertSafe();
        saved.baselineRecordIds = baseline.map((record) => record.id);
        saved.submittedAt = new Date().toISOString();
        saved.stage = "submitting";
        audit.stage = "batch_submitting";
        await persistAudit(audit, auditDirectory);
        const submitted = await submitBatch(client, batch);
        saved.traceId = submitted.traceId;
        saved.stage = "submitted";
        audit.stage = "batch_submitted";
        await persistAudit(audit, auditDirectory);
      }
      const targetPath = path.resolve(store.browser.downloadDir,
        `${safeSegment(store.shopName)}-出售中-MTOP-${snapshotDate}-${safeSegment(audit.runId)}-batch-${saved.index}.xlsx`);
      if (saved.stage === "downloading" && await stat(targetPath).then(() => true).catch(() => false)) {
        saved.file = await inspectBatchFile({
          filePath: targetPath,
          store,
          snapshotDate,
          expectedItemIds: saved.itemIds,
        });
        saved.stage = "downloaded";
        audit.stage = audit.batches.every((candidate) => candidate.stage === "downloaded") ? "downloaded" : "batch_submitted";
        await persistAudit(audit, auditDirectory);
        continue;
      }
      let record: TmallExportRecord;
      if (saved.stage === "submitted") {
        record = await waitForNewRecord({ api: context.request, audit: saved, deadline: pollDeadline });
        saved.recordId = record.id;
        saved.stage = "downloading";
        audit.stage = "downloading";
        await persistAudit(audit, auditDirectory);
      } else if (saved.stage === "downloading") {
        record = await reacquireRecord(context.request, saved);
      } else {
        throw new Error(`MTOP 商品导出第 ${saved.index} 批阶段 ${saved.stage} 无法安全恢复`);
      }
      const exists = await stat(targetPath).then(() => true).catch(() => false);
      if (!exists) {
        const bytes = await downloadTmallProductWorkbook(assertTmallProductDownloadUrl(record.reportUrl), options.downloadRequest);
        await writeFile(targetPath, bytes, { flag: "wx" });
      }
      saved.file = await inspectBatchFile({
        filePath: targetPath,
        store,
        snapshotDate,
        expectedItemIds: saved.itemIds,
      });
      saved.stage = "downloaded";
      audit.stage = audit.batches.every((candidate) => candidate.stage === "downloaded") ? "downloaded" : "batch_submitted";
      await persistAudit(audit, auditDirectory);
      await new Promise((resolve) => setTimeout(resolve, 1_200));
    }
    if (!audit.totalProducts || audit.batches.some((batch) => batch.stage !== "downloaded" || !batch.file)) {
      throw new Error("MTOP 商品导出没有完整覆盖全部批次，拒绝合并导入");
    }
    let mergedFile = audit.mergedFile;
    if (!mergedFile) {
      const mergedPath = path.resolve(store.browser.downloadDir,
        `${safeSegment(store.shopName)}-出售中全部商品-MTOP-${snapshotDate}-${safeSegment(audit.runId)}.xlsx`);
      mergedFile = await mergeTmallPagewiseProductWorkbooks({
        sourceFiles: audit.batches.map((batch) => batch.file!.filePath),
        targetPath: mergedPath,
        store,
        snapshotDate,
        expectedProductCount: audit.totalProducts,
      });
      audit.mergedFile = mergedFile;
      audit.stage = "merged";
      await persistAudit(audit, auditDirectory);
    } else {
      const checked = await inspectTmallMasterFile(mergedFile.filePath, store, snapshotDate);
      if (checked.sha256 !== mergedFile.sha256 || checked.uniqueProductCount !== audit.totalProducts) {
        throw new Error("MTOP 恢复时合并货品文件与活动清单证据不一致");
      }
      mergedFile = checked;
    }
    await dialogGuard.assertSafe();
    audit.stage = "importing";
    await persistAudit(audit, auditDirectory);
    const imported = await importTmallProductMasterFile({
      baseUrl,
      store,
      snapshotDate,
      evidence: mergedFile,
      request: options.request,
    });
    if (listed.primaryImages.length > 0) {
      try {
        const imgRes = await ingestTmallDirectPrimaryImages({
          baseUrl,
          shopName: store.shopName,
          snapshotDate,
          items: listed.primaryImages,
          request: options.request,
          imageRequest: options.downloadRequest,
        });
        audit.primaryImageIngest = {
          status: imgRes.status,
          totalItems: imgRes.totalItems,
          skippedCount: imgRes.skippedCount,
          ...(imgRes.warnings?.length ? { warning: imgRes.warnings.slice(0, 3).join("; ") } : {}),
        };
      } catch (imgErr) {
        const warningMsg = (imgErr instanceof Error ? imgErr.message : String(imgErr)).replace(/\s+/g, " ").slice(0, 300);
        console.warn(`[tmall-primary-images] ingest failed shop=${store.shopName} snapshot=${snapshotDate} error=${warningMsg}`);
        audit.primaryImageIngest = {
          status: "failed",
          totalItems: 0,
          skippedCount: listed.primaryImages.length,
          warning: warningMsg,
        };
      }
    }
    audit.importResult = imported;
    audit.stage = "completed";
    delete audit.resumeStage;
    delete audit.error;
    await persistAudit(audit, auditDirectory);
    const finalAuditPath = path.join(auditDirectory, `run-${safeSegment(audit.runId)}.json`);
    await rename(activeAuditPath(store.storeKey, auditDirectory), finalAuditPath);
    return {
      ok: true,
      stage: "product_master",
      status: imported.status,
      storeKey: store.storeKey,
      shopName: store.shopName,
      snapshotDate,
      batchId: imported.batchId,
      rowCount: imported.rowCount,
      warningCount: imported.warningCount,
      auditPath: finalAuditPath,
      filePath: mergedFile.filePath,
    };
  } catch (error) {
    const current = audit.stage;
    audit.resumeStage = current === "failed" || current === "completed" ? audit.resumeStage : current;
    audit.stage = "failed";
    audit.error = (error instanceof Error ? error.message : String(error)).replace(/[\r\n]+/g, " ").slice(0, 500);
    await persistAudit(audit, auditDirectory).catch(() => undefined);
    throw error;
  } finally {
    await browser.close().catch(() => undefined);
    await dialogGuard?.dispose();
  }
}
