import { randomUUID } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import type { APIRequestContext, APIResponse } from "playwright-core";

import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import {
  TMALL_ALIMAMA_CREATE_REPORT_URL,
  TMALL_ALIMAMA_DOWNLOAD_URL,
  TMALL_ALIMAMA_FIND_REPORT_URL,
  TMALL_DIRECT_PROMOTION_BIZ_CODES,
  TMALL_DIRECT_PROMOTION_FIELDS,
  assertTmallSignedDownloadUrl,
  discoverTmallAlimamaIdentifiers,
  findTmallDirectPromotionTask,
  safeSegment,
  shanghaiDate,
  taskFailed,
  taskStatus,
  taskSucceeded,
} from "./tmall-direct-promotion-export";
import {
  chooseTmallPromotionEntryPageIndex,
  installPromotionNativeDialogGuard,
} from "./tmall-promotion-export";

const MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024;
const POLL_TIMEOUT_MS = 7 * 60_000;
const POLL_INTERVAL_MS = 8_000;

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function assertLocalBaseUrl(value: string): string {
  const url = new URL(value);
  if (url.protocol !== "http:" || !["localhost", "127.0.0.1"].includes(url.hostname)) {
    throw new Error("天猫关键词报表直连导入只允许连接本机运营系统");
  }
  return url.toString().replace(/\/$/, "");
}

function assertActive(signal?: AbortSignal) {
  if (signal?.aborted) {
    throw signal.reason instanceof Error ? signal.reason : new Error("天猫关键词报表直连阶段已终止");
  }
}

async function wait(delayMs: number, signal?: AbortSignal) {
  assertActive(signal);
  await new Promise<void>((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason instanceof Error ? signal.reason : new Error("天猫关键词报表直连阶段已终止"));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, delayMs);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

async function readJsonResponse(response: APIResponse, label: string): Promise<unknown> {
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

export function buildTmallDirectKeywordRequestBody(input: {
  date: string;
  reportName: string;
  csrfId: string;
  loginPointId: string;
}) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(input.date)) {
    throw new Error("关键词报表日期必须是 YYYY-MM-DD");
  }
  if (!input.reportName.trim() || input.reportName.length > 120) {
    throw new Error("关键词报表名称无效");
  }
  return {
    excelName: input.reportName,
    pageSize: 20,
    offset: 0,
    havingList: [],
    startTime: input.date,
    endTime: input.date,
    splitType: "day",
    fieldType: "all",
    byPage: false,
    fromRealTime: false,
    source: "async_dowdload",
    bizCode: "universalBP",
    csrfId: input.csrfId,
    loginPointId: input.loginPointId,
    vsType: "week",
    vsTime: input.date,
    from: "pcBaseReport",
    unifyType: "last_click_by_effect_time",
    effectEqual: 15,
    bizCodeIn: [...TMALL_DIRECT_PROMOTION_BIZ_CODES],
    queryFieldIn: [...TMALL_DIRECT_PROMOTION_FIELDS],
    searchValue: "",
    searchKey: "bidword",
    queryDomains: ["campaign", "adgroup", "bidword"],
    rptType: "bidword",
    parentAdcName: "report_frame_bidword",
  };
}

function listIsoDates(startDate: string, endDate: string): string[] {
  const result: string[] = [];
  let cursor = Date.parse(`${startDate}T00:00:00Z`);
  const end = Date.parse(`${endDate}T00:00:00Z`);
  while (Number.isFinite(cursor) && cursor <= end && result.length < 400) {
    result.push(new Date(cursor).toISOString().slice(0, 10));
    cursor += 86_400_000;
  }
  return result;
}

export async function fetchTmallKeywordCoverage(input: {
  baseUrl: string;
  shopName: string;
  startDate: string;
  endDate: string;
}): Promise<{ coveredDates: string[]; missingDates: string[] }> {
  const baseUrl = assertLocalBaseUrl(input.baseUrl);
  const url = new URL(`${baseUrl}/api/netshop/import`);
  url.searchParams.set("source", "tmall_promotion_keyword");
  url.searchParams.set("platform", "天猫");
  url.searchParams.set("shop", input.shopName);
  url.searchParams.set("page", "1");
  url.searchParams.set("pageSize", "100");
  const response = await fetch(url, {
    headers: { accept: "application/json" },
    signal: AbortSignal.timeout(30_000),
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`查询天猫关键词报表覆盖失败（HTTP ${response.status}）: ${text.slice(0, 200)}`);
  }
  const payload = JSON.parse(text) as {
    batches?: Array<{ status?: string; dateMin?: string | null; dateMax?: string | null; rowCount?: number }>;
  };
  const expected = listIsoDates(input.startDate, input.endDate);
  const covered = new Set<string>();
  for (const batch of payload.batches ?? []) {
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

async function createKeywordTask(
  api: APIRequestContext,
  identifiers: { csrfId: string; loginPointId: string },
  date: string,
  reportName: string,
): Promise<string> {
  const url = new URL(TMALL_ALIMAMA_CREATE_REPORT_URL);
  url.searchParams.set("csrfId", identifiers.csrfId);
  url.searchParams.set("bizCode", "universalBP");
  const response = await api.post(url.toString(), {
    data: buildTmallDirectKeywordRequestBody({ date, reportName, ...identifiers }),
    headers: {
      accept: "application/json, text/plain, */*",
      origin: "https://one.alimama.com",
      referer: "https://one.alimama.com/index.html",
    },
    timeout: 60_000,
  });
  const payload = asRecord(await readJsonResponse(response, "创建阿里妈妈关键词报表"));
  const taskId = String(asRecord(payload.data).taskId ?? "").trim();
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(taskId) || payload.success === false) {
    throw new Error(`阿里妈妈创建关键词报表未返回唯一 taskId: ${JSON.stringify(payload).slice(0, 200)}`);
  }
  return taskId;
}

async function waitForKeywordTask(
  api: APIRequestContext,
  taskId: string,
  signal?: AbortSignal,
): Promise<string> {
  const today = shanghaiDate();
  const deadline = Date.now() + POLL_TIMEOUT_MS;
  await wait(POLL_INTERVAL_MS, signal);
  while (Date.now() < deadline) {
    assertActive(signal);
    const findUrl = new URL(TMALL_ALIMAMA_FIND_REPORT_URL);
    findUrl.searchParams.set("relationType", "1");
    findUrl.searchParams.set("bizCode", "universalBP");
    findUrl.searchParams.set("startTime", today);
    findUrl.searchParams.set("endTime", today);
    findUrl.searchParams.set("pageSize", "20");
    findUrl.searchParams.set("offset", "0");
    const findResp = await api.get(findUrl.toString(), {
      headers: { accept: "application/json, text/plain, */*", referer: "https://one.alimama.com/index.html" },
      timeout: 60_000,
    });
    const row = findTmallDirectPromotionTask(await readJsonResponse(findResp, "查询阿里妈妈关键词报表任务"), taskId);
    if (row) {
      const status = taskStatus(row);
      if (taskFailed(status)) {
        throw new Error(`阿里妈妈关键词报表任务 ${taskId} 失败（status=${status}）`);
      }
      if (taskSucceeded(status)) {
        const dlUrl = new URL(TMALL_ALIMAMA_DOWNLOAD_URL);
        dlUrl.searchParams.set("taskId", taskId);
        dlUrl.searchParams.set("bizCode", "universalBP");
        const dlResp = await api.get(dlUrl.toString(), {
          headers: { accept: "application/json, text/plain, */*", referer: "https://one.alimama.com/index.html" },
          timeout: 60_000,
        });
        const dlPayload = await readJsonResponse(dlResp, "获取阿里妈妈关键词报表下载链接");
        const result = asRecord(asRecord(asRecord(dlPayload).data).result);
        return assertTmallSignedDownloadUrl(result.downloadUrl, "阿里妈妈关键词报表");
      }
    }
    await wait(POLL_INTERVAL_MS, signal);
  }
  throw new Error(`阿里妈妈关键词报表任务 ${taskId} 在 7 分钟内未完成`);
}

async function downloadBoundedBytes(url: string, signal?: AbortSignal): Promise<Buffer> {
  const response = await fetch(url, { redirect: "follow", signal });
  if (!response.ok || !response.body) {
    throw new Error(`下载阿里妈妈关键词报表失败（HTTP ${response.status}）`);
  }
  const declared = Number(response.headers.get("content-length") ?? 0);
  if (Number.isFinite(declared) && declared > MAX_DOWNLOAD_BYTES) {
    throw new Error("阿里妈妈关键词报表超过 25MB 上限");
  }
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  while (true) {
    assertActive(signal);
    const part = await reader.read();
    if (part.done) break;
    total += part.value.byteLength;
    if (total > MAX_DOWNLOAD_BYTES) {
      await reader.cancel();
      throw new Error("阿里妈妈关键词报表超过 25MB 上限");
    }
    chunks.push(part.value);
  }
  return Buffer.concat(chunks.map((c) => Buffer.from(c)));
}

async function uploadKeywordReport(input: {
  baseUrl: string;
  shopName: string;
  businessDate: string;
  fileName: string;
  bytes: Buffer;
}): Promise<{ status: "imported" | "duplicate"; batchId?: string; rowCount: number }> {
  const baseUrl = assertLocalBaseUrl(input.baseUrl);
  const form = new FormData();
  form.set("source", "tmall_promotion_keyword");
  form.set("platform", "天猫");
  form.set("shop_name", input.shopName);
  form.set("expectedStartDate", input.businessDate);
  form.set("expectedEndDate", input.businessDate);
  form.set("note", `阿里妈妈关键词报表自动导入 (${input.businessDate})`);
  const mime = /\.zip$/i.test(input.fileName) ? "application/zip" : "text/csv;charset=utf-8";
  form.set("file", new Blob([new Uint8Array(input.bytes)], { type: mime }), input.fileName);

  const response = await fetch(`${baseUrl}/api/netshop/import`, {
    method: "POST",
    headers: { accept: "application/json" },
    body: form,
    signal: AbortSignal.timeout(120_000),
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`导入阿里妈妈关键词报表失败（HTTP ${response.status}）: ${text.slice(0, 300)}`);
  }
  const payload = JSON.parse(text) as { status?: string; batchId?: string; rowCount?: number; message?: string };
  if (payload.status !== "imported" && payload.status !== "duplicate") {
    throw new Error(payload.message ?? `导入阿里妈妈关键词报表返回异常状态: ${text.slice(0, 200)}`);
  }
  return {
    status: payload.status,
    batchId: payload.batchId,
    rowCount: typeof payload.rowCount === "number" ? payload.rowCount : 0,
  };
}

export type TmallKeywordStageResult = {
  status: "imported" | "duplicate";
  businessDate: string;
  batchId?: string;
  rowCount: number;
  filePath: string;
};

export async function runTmallDirectKeywordExportForDate(input: {
  store: TmallStore;
  baseUrl: string;
  businessDate: string;
  signal?: AbortSignal;
}): Promise<TmallKeywordStageResult> {
  const baseUrl = assertLocalBaseUrl(input.baseUrl);
  const browser = await connectPlaywrightBrowser(input.store.browser.debugPort);
  try {
    const context = browser.contexts()[0];
    if (!context) throw new Error(`天猫店铺 ${input.store.storeKey} 缺少可用浏览器上下文`);
    const pages = context.pages();
    const index = chooseTmallPromotionEntryPageIndex(pages.map((p) => p.url()));
    const page = index >= 0 ? pages[index] : await context.newPage();
    const dialogGuard = installPromotionNativeDialogGuard(page);
    try {
      const identifiers = await discoverTmallAlimamaIdentifiers(page, input.store);
      const reportName = `teruisi-kw-${safeSegment(input.store.storeKey)}-${input.businessDate}-${randomUUID().slice(0, 6)}`;
      const taskId = await createKeywordTask(context.request, identifiers, input.businessDate, reportName);
      const signedUrl = await waitForKeywordTask(context.request, taskId, input.signal);
      const bytes = await downloadBoundedBytes(signedUrl, input.signal);
      const isZip = bytes.byteLength >= 4 && bytes[0] === 0x50 && bytes[1] === 0x4b;
      const ext = isZip ? "zip" : "csv";
      const fileName = `${safeSegment(input.store.shopName)}_关键词报表_${input.businessDate}.${ext}`;
      const downloadDir = path.resolve(input.store.browser.downloadDir);
      await mkdir(downloadDir, { recursive: true });
      const filePath = path.join(downloadDir, fileName);
      await writeFile(filePath, bytes);
      const uploaded = await uploadKeywordReport({
        baseUrl,
        shopName: input.store.shopName,
        businessDate: input.businessDate,
        fileName,
        bytes,
      });
      await dialogGuard.assertSafe();
      return {
        status: uploaded.status,
        businessDate: input.businessDate,
        batchId: uploaded.batchId,
        rowCount: uploaded.rowCount,
        filePath,
      };
    } finally {
      await dialogGuard.dispose().catch(() => undefined);
    }
  } finally {
    await browser.close().catch(() => undefined);
  }
}
