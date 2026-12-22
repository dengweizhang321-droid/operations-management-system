import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import type { APIRequestContext } from "playwright-core";

import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import {
  TMALL_DIRECT_PROMOTION_BIZ_CODES,
  discoverTmallAlimamaIdentifiers,
  safeSegment,
} from "./tmall-direct-promotion-export";
import {
  chooseTmallPromotionEntryPageIndex,
  installPromotionNativeDialogGuard,
} from "./tmall-promotion-export";
import { readNetshopImportBatches, type NetshopImportBatchPage } from "./netshop-import-batches";

const TMALL_ALIMAMA_QUERY_REPORT_URL = "https://one.alimama.com/report/query.json";
const MAX_ROWS_PER_DAY = 5_000;
const PAGE_SIZE = 100;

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

function csvCell(value: unknown): string {
  const text = value === null || value === undefined ? "" : String(value).trim();
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, "\"\"")}"` : text;
}

function buildCsv(headers: readonly string[], rows: readonly (readonly unknown[])[]): string {
  return `\uFEFF${[headers.map(csvCell).join(","), ...rows.map((r) => r.map(csvCell).join(","))].join("\r\n")}\r\n`;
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
  const batches = await readNetshopImportBatches(async (page) => {
    const url = new URL(`${baseUrl}/api/netshop/import`);
    url.searchParams.set("source", "tmall_promotion_keyword");
    url.searchParams.set("platform", "天猫");
    url.searchParams.set("shop", input.shopName);
    url.searchParams.set("page", String(page));
    url.searchParams.set("pageSize", "100");
    const response = await fetch(url, {
      headers: { accept: "application/json" },
      signal: AbortSignal.timeout(30_000),
    });
    const text = await response.text();
    if (!response.ok) {
      throw new Error(`查询天猫关键词报表覆盖失败（HTTP ${response.status}）: ${text.slice(0, 200)}`);
    }
    return JSON.parse(text) as NetshopImportBatchPage;
  }, "TMALL_KEYWORD_COVERAGE_TRUNCATED");
  const expected = listIsoDates(input.startDate, input.endDate);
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

async function queryKeywordRowsForDate(
  api: APIRequestContext,
  identifiers: { csrfId: string; loginPointId: string },
  businessDate: string,
  signal?: AbortSignal,
): Promise<string[][]> {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(businessDate)) {
    throw new Error("关键词报表日期必须是 YYYY-MM-DD");
  }
  const url = new URL(TMALL_ALIMAMA_QUERY_REPORT_URL);
  url.searchParams.set("csrfId", identifiers.csrfId);
  url.searchParams.set("bizCode", "universalBP");
  const rows: string[][] = [];
  let offset = 0;
  while (offset < MAX_ROWS_PER_DAY) {
    assertActive(signal);
    const response = await api.post(url.toString(), {
      data: {
        bizCode: "universalBP",
        from: "pcBaseReport",
        fromRealTime: false,
        splitType: "sum",
        startTime: businessDate,
        endTime: businessDate,
        unifyType: "last_click_by_effect_time",
        effectEqual: 15,
        bizCodeIn: [...TMALL_DIRECT_PROMOTION_BIZ_CODES],
        queryDomains: ["campaign", "adgroup", "bidword"],
        queryFieldIn: [
          "adPv",
          "click",
          "charge",
          "ctr",
          "ecpc",
          "alipayInshopAmt",
          "alipayInshopNum",
          "cvr",
          "cartInshopNum",
          "itemColInshopNum",
        ],
        pageSize: PAGE_SIZE,
        offset,
        csrfId: identifiers.csrfId,
        loginPointId: identifiers.loginPointId,
      },
      headers: {
        accept: "application/json, text/plain, */*",
        origin: "https://one.alimama.com",
        referer: "https://one.alimama.com/index.html",
      },
      timeout: 60_000,
    });
    const text = (await response.body()).toString("utf8");
    if (!response.ok() || !text) {
      throw new Error(`查询阿里妈妈关键词报表失败（HTTP ${response.status()}）`);
    }
    const payload = JSON.parse(text) as {
      data?: { list?: Array<Record<string, unknown>> };
      info?: { ok?: boolean; message?: string | null };
    };
    if (payload.info?.ok === false) {
      throw new Error(`阿里妈妈关键词报表返回失败：${payload.info.message ?? "未知错误"}`);
    }
    const list = Array.isArray(payload.data?.list) ? payload.data!.list! : [];
    for (const r of list) {
      rows.push([
        businessDate,
        String(r.campaignId ?? ""),
        String(r.campaignName ?? ""),
        String(r.adgroupId ?? ""),
        String(r.adgroupName ?? ""),
        String(r.bidword ?? r.word ?? r.originalSceneName ?? ""),
        String(r.matchScope ?? r.originalSceneName ?? ""),
        String(r.promotionId ?? r.itemId ?? ""),
        String(r.charge ?? 0),
        String(r.adPv ?? 0),
        String(r.click ?? 0),
        String(r.alipayInshopAmt ?? 0),
        String(r.alipayInshopNum ?? 0),
        String(r.cartInshopNum ?? 0),
        String(r.itemColInshopNum ?? 0),
      ]);
    }
    if (list.length < PAGE_SIZE) break;
    offset += list.length;
  }
  if (rows.length === 0) {
    throw new Error(`SOURCE_NOT_READY: 阿里妈妈关键词报表 ${businessDate} 无有效数据行`);
  }
  return rows;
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
  form.set("file", new Blob([new Uint8Array(input.bytes)], { type: "text/csv;charset=utf-8" }), input.fileName);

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
  const payload = JSON.parse(text) as {
    status?: string;
    batchId?: string;
    batch?: { id?: string; rowCount?: number };
    rowCount?: number;
    message?: string;
  };
  if (payload.status !== "imported" && payload.status !== "duplicate") {
    throw new Error(payload.message ?? `导入阿里妈妈关键词报表返回异常状态: ${text.slice(0, 200)}`);
  }
  return {
    status: payload.status,
    batchId: payload.batch?.id ?? payload.batchId,
    rowCount: typeof payload.batch?.rowCount === "number"
      ? payload.batch.rowCount
      : typeof payload.rowCount === "number"
        ? payload.rowCount
        : 0,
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
      const rows = await queryKeywordRowsForDate(context.request, identifiers, input.businessDate, input.signal);
      const headers = [
        "日期",
        "计划ID",
        "计划名称",
        "单元ID",
        "单元名称",
        "关键词",
        "匹配方式",
        "主体ID",
        "花费",
        "展现量",
        "点击量",
        "净成交金额",
        "净成交笔数",
        "总购物车数",
        "收藏宝贝数",
      ];
      const csvText = buildCsv(headers, rows);
      const bytes = Buffer.from(csvText, "utf8");
      const fileName = `${safeSegment(input.store.shopName)}_关键词报表_${input.businessDate}.csv`;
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
        rowCount: uploaded.rowCount || rows.length,
        filePath,
      };
    } finally {
      await dialogGuard.dispose().catch(() => undefined);
    }
  } finally {
    await browser.close().catch(() => undefined);
  }
}
