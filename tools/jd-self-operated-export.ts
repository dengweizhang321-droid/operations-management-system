import { createHash } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import type { Page } from "playwright-core";
import { closeChromeBrowser, launchDedicatedChrome, waitForChrome } from "../lib/jackyun/cdp-client";
import { readJsonFileOr, writeJsonAtomic } from "../lib/jackyun/json-file";
import { connectPlaywrightBrowser, connectPlaywrightJackyunTarget } from "../lib/jackyun/playwright-client";
import { parseJdSelfOperatedWorkbook, type JdSelfOperatedWorkbook } from "../lib/inventory/jd-self-operated-workbook";
import {
  allowJdAutomaticVerificationWindow,
  hasJdInteractivePageGate,
  isJdInteractiveBrowserFailure,
  isJdManualVerificationFailure,
  jdBrowserLaunchMode,
  revealJdBrowserForInteractiveFailure,
} from "../lib/jd/browser-mode";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { withJdPageRequestTimeout } from "../lib/jd/page-limits";
import {
  assertJdSelfOperatedDownloadUrl,
  assertSelfOperatedTaskManifest,
  buildSupplyChainProExportBody,
  JD_SELF_OPERATED_DOWNLOAD_ERP_API,
  JD_SELF_OPERATED_DOWNLOAD_LOGIC_API,
  JD_SELF_OPERATED_GLOBAL_INFO_API,
  JD_SELF_OPERATED_MY_REPORT_LIST_API,
  JD_SELF_OPERATED_MY_REPORT_URL,
  JD_SELF_OPERATED_PROTOCOL_VERSION,
  JD_SELF_OPERATED_STOCK_REALTIME_API,
  JD_SELF_OPERATED_TEMPLATE_LIST_API,
  JD_SELF_OPERATED_USER_TYPE_API,
  parseAndAssertSelfOperatedGlobalInfo,
  parseExportSubmissionResponse,
  parseMyReportApiList,
  parseStockRealTimePayload,
  parseUserTypePayload,
  safeReportFilenameSegment,
  selectAllVerticalTemplate,
  selectMyReportApiTask,
  shanghaiIsoDay,
  validateSelfOperatedDownloadedWorkbook,
  type JdMyReportApiItem,
  type JdSelfOperatedTaskManifest,
} from "../lib/jd/self-operated-export-policy";
import { getJdSelfOperatedAccount, type JdSelfOperatedAccount } from "../lib/jd/self-operated-registry";
import { ensureJdStoreAuthenticatedSession, isJdLoginSurface, JdLoginGateError } from "./jd-saved-login";

const defaultProjectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024;
const SESSION_HEADER_KEYS = ["user-mnp", "user-mup", "p-pin", "x-requested-with"] as const;

export type JdSelfOperatedExportOptions = {
  root?: string;
  accountKey: string;
  planDate?: string;
  artifactDir?: string;
  baseUrl?: string;
  autoImport?: boolean;
  interactiveLogin?: boolean;
  visibleRecovery?: boolean;
  debug?: boolean;
  now?: () => Date;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
};

export type JdSelfOperatedImportReceipt = {
  batchId: string;
  departmentId: string;
  status: "imported" | "duplicate";
  businessDate: string;
  fileName: string;
  rowCount: number;
  productCount: number;
  warehouseCount: number;
  granularity: string;
  realtime: boolean;
  collectedAt: string;
};

export type JdSelfOperatedExportResult = {
  accountKey: string;
  supplierCode: string;
  supplierName: string;
  planDate: string;
  businessDate: string;
  granularity: "配送中心" | "RDC";
  realtime: boolean;
  sourceAsOf: string;
  filePath: string;
  fileName: string;
  fileSizeBytes: number;
  rawFileSha256: string;
  rowCount: number;
  productCount: number;
  warehouseCount: number;
  nationalMismatches: string[];
  taskReused: boolean;
  importReceipt?: JdSelfOperatedImportReceipt;
  verified: boolean;
};

type SessionHeaderCapture = {
  headers: Record<string, string>;
  detach: () => void;
};

function manifestFilePath(artifactDir: string, accountKey: string, planDate: string): string {
  if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(accountKey) || !/^\d{4}-\d{2}-\d{2}$/.test(planDate)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_CONFIG_INVALID: 清单路径参数无效");
  }
  const resolved = path.resolve(artifactDir, `task-${accountKey}-${planDate}.json`);
  if (path.relative(artifactDir, resolved).startsWith("..") || path.dirname(resolved) !== path.resolve(artifactDir)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_CONFIG_INVALID: 清单路径越界");
  }
  return resolved;
}

function assertFileInsideDirectory(filePath: string, directory: string): string {
  const resolvedDir = path.resolve(directory);
  const resolvedFile = path.resolve(filePath);
  const rel = path.relative(resolvedDir, resolvedFile);
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel) || path.dirname(resolvedFile) !== resolvedDir) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 下载文件路径超出受控下载目录");
  }
  return resolvedFile;
}

function normalizeBaseUrl(raw: string): string {
  const parsed = new URL(raw);
  if (parsed.protocol !== "http:" || !["localhost", "127.0.0.1"].includes(parsed.hostname)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_CONFIG_INVALID: 运营管理系统接口地址仅允许本机回环地址");
  }
  return parsed.origin;
}

async function saveFailureScreenshot(page: Page, artifactDir: string, label: string) {
  await mkdir(artifactDir, { recursive: true });
  await page.screenshot({ path: path.join(artifactDir, `${label}-${Date.now()}.png`), fullPage: false }).catch(() => undefined);
}

function attachSessionHeaderCapture(page: Page): SessionHeaderCapture {
  const headers: Record<string, string> = {};
  const onRequest = (req: { url: () => string; headers: () => Record<string, string> }) => {
    const url = req.url();
    if (!/https:\/\/(?:jdsz|zhgateway)\.jd\.com\/(?:brand|inventoryajax)\//i.test(url)) return;
    const reqHeaders = req.headers();
    for (const key of SESSION_HEADER_KEYS) {
      if (reqHeaders[key]) headers[key] = reqHeaders[key]!;
    }
  };
  const onNavigated = (frame: { parentFrame: () => unknown; url: () => string }) => {
    if (frame.parentFrame() !== null) return;
    const url = frame.url();
    if (/(?:passport|ssa)\.jd\.com/i.test(url)) {
      for (const key of Object.keys(headers)) delete headers[key];
    }
  };
  page.on("request", onRequest);
  page.on("framenavigated", onNavigated);
  return {
    headers,
    detach: () => {
      page.off("request", onRequest);
      page.off("framenavigated", onNavigated);
    },
  };
}

function hasRequiredSessionHeaders(headers: Record<string, string>): boolean {
  return Boolean(headers["user-mnp"] && headers["user-mup"] && headers["p-pin"]);
}

async function waitForSessionHeaders(
  page: Page,
  capture: SessionHeaderCapture,
): Promise<Record<string, string>> {
  for (let pass = 0; pass < 2; pass += 1) {
    if (pass > 0) {
      await page.goto(JD_SELF_OPERATED_MY_REPORT_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
    }
    const deadline = Date.now() + 20_000;
    while (Date.now() < deadline) {
      if (hasRequiredSessionHeaders(capture.headers)) {
        return { "x-requested-with": "XMLHttpRequest", ...capture.headers };
      }
      const bodyText = await page.locator("body").innerText({ timeout: 2_000 }).catch(() => "");
      if (hasJdInteractivePageGate(bodyText)) {
        throw new JdLoginGateError("waiting_login：京东自营商智出现验证码或安全验证，需要人工处理", "challenge_present");
      }
      if (await isJdLoginSurface(page)) {
        throw new JdLoginGateError("waiting_login：京东自营商智登录态已失效，需要人工处理", "session_absent");
      }
      await page.waitForTimeout(300);
    }
  }
  throw new Error("JD_SELF_OPERATED_EXPORT_SESSION_HEADERS_TIMEOUT: 商智页面会话请求头未就绪");
}

async function jdszFetchJson(
  page: Page,
  sessionHeaders: Record<string, string>,
  request: { url: string; method?: "GET" | "POST"; body?: Record<string, unknown> },
): Promise<unknown> {
  // A timeout on the report POST leaves the "submitting" manifest, which the next run checks against JD first.
  const response = await withJdPageRequestTimeout("JD_SELF_OPERATED_EXPORT", page.evaluate(
    async (input: {
      url: string;
      method: "GET" | "POST";
      headers: Record<string, string>;
      bodyJson: string | null;
    }) => {
      const sep = input.url.includes("?") ? "&" : "?";
      const fullUrl = `${input.url}${sep}uuid=${crypto.randomUUID()}`;
      const res = await fetch(fullUrl, {
        method: input.method,
        credentials: "include",
        headers: {
          accept: "application/json, text/plain, */*",
          ...input.headers,
          ...(input.bodyJson ? { "content-type": "application/json;charset=UTF-8" } : {}),
        },
        ...(input.bodyJson ? { body: input.bodyJson } : {}),
      });
      const text = await res.text();
      return {
        ok: res.ok,
        status: res.status,
        redirected: res.redirected,
        finalUrl: res.url,
        contentType: res.headers.get("content-type") ?? "",
        text,
      };
    },
    {
      url: request.url,
      method: request.method ?? "GET",
      headers: sessionHeaders,
      bodyJson: request.body ? JSON.stringify(request.body) : null,
    },
  ));

  if (
    response.status === 401
    || response.status === 403
    || /(?:passport|ssa)\.jd\.com/i.test(response.finalUrl)
    || await isJdLoginSurface(page)
  ) {
    throw new JdLoginGateError("waiting_login：京东自营商智登录态已失效，需要人工处理", "session_absent");
  }
  if (hasJdInteractivePageGate(response.text.slice(0, 1000))) {
    throw new JdLoginGateError("waiting_login：京东自营商智出现验证码或安全验证，需要人工处理", "challenge_present");
  }
  if (!response.ok) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_API_FAILED: 商智接口 HTTP ${response.status}`);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(response.text);
  } catch {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智接口未返回合法 JSON");
  }
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const rec = parsed as Record<string, unknown>;
    const msg = String(rec.message ?? rec.msg ?? "");
    if (rec.status !== undefined && Number(rec.status) !== 0 && /未登录|登录失效|请登录|not login/i.test(msg)) {
      throw new JdLoginGateError("waiting_login：京东自营商智会话已过期，需要人工处理", "session_absent");
    }
  }
  return parsed;
}

async function verifySessionIdentity(
  page: Page,
  sessionHeaders: Record<string, string>,
  account: Pick<JdSelfOperatedAccount, "accountName" | "supplierCode" | "supplierName">,
) {
  const raw = await jdszFetchJson(page, sessionHeaders, { url: JD_SELF_OPERATED_GLOBAL_INFO_API });
  return parseAndAssertSelfOperatedGlobalInfo(raw, account);
}

async function fetchMyReportItems(page: Page, sessionHeaders: Record<string, string>): Promise<JdMyReportApiItem[]> {
  const raw = await jdszFetchJson(page, sessionHeaders, { url: JD_SELF_OPERATED_MY_REPORT_LIST_API });
  return parseMyReportApiList(raw);
}

async function readStableBaselineReportIds(page: Page, sessionHeaders: Record<string, string>): Promise<string[]> {
  let previousSignature = "";
  for (let attempt = 0; attempt < 6; attempt += 1) {
    const items = await fetchMyReportItems(page, sessionHeaders);
    const ids = items.map((item) => item.reportId);
    const signature = JSON.stringify(ids);
    if (attempt > 0 && signature === previousSignature) {
      return ids;
    }
    previousSignature = signature;
    await page.waitForTimeout(400);
  }
  throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 我的报表列表基线连续采样不稳定");
}

async function submitSupplyChainReportViaApi(
  page: Page,
  sessionHeaders: Record<string, string>,
  account: JdSelfOperatedAccount,
  manifestPath: string,
  planDate: string,
  baselineReportIds: string[],
  now: () => Date,
): Promise<{ manifest: JdSelfOperatedTaskManifest; sourceAsOf: string }> {
  await verifySessionIdentity(page, sessionHeaders, account);

  const userTypeRaw = await jdszFetchJson(page, sessionHeaders, { url: JD_SELF_OPERATED_USER_TYPE_API });
  const userType = parseUserTypePayload(userTypeRaw);
  const templateType = userType === 1 ? "erp" : "logic";
  const templateRaw = await jdszFetchJson(page, sessionHeaders, {
    url: `${JD_SELF_OPERATED_TEMPLATE_LIST_API}?type=${templateType}`,
  });
  const template = selectAllVerticalTemplate(templateRaw);

  const realtimeRaw = await jdszFetchJson(page, sessionHeaders, { url: JD_SELF_OPERATED_STOCK_REALTIME_API });
  const stockRealTime = parseStockRealTimePayload(realtimeRaw);

  const postBody = buildSupplyChainProExportBody({
    granularity: account.granularity,
    timeMode: account.timeMode,
    planDate,
    queryDate: stockRealTime.queryDate,
    templateId: template.id,
  });

  // Final identity verification & atomic submitting manifest write BEFORE sending POST
  await verifySessionIdentity(page, sessionHeaders, account);
  const submittedAt = now().toISOString();
  const submittingManifest: JdSelfOperatedTaskManifest = {
    protocolVersion: JD_SELF_OPERATED_PROTOCOL_VERSION,
    accountKey: account.accountKey,
    accountName: account.accountName,
    supplierCode: account.supplierCode,
    granularity: account.granularity,
    timeMode: account.timeMode,
    planDate,
    stage: "submitting",
    submittedAt,
    updatedAt: submittedAt,
    sourceAsOf: stockRealTime.stockRealTime,
    baselineReportIds,
  };
  await writeJsonAtomic(manifestPath, submittingManifest);

  const downloadEndpoint = userType === 1 ? JD_SELF_OPERATED_DOWNLOAD_ERP_API : JD_SELF_OPERATED_DOWNLOAD_LOGIC_API;
  const submitRaw = await jdszFetchJson(page, sessionHeaders, {
    url: downloadEndpoint,
    method: "POST",
    body: postBody,
  });
  const { taskName } = parseExportSubmissionResponse(submitRaw, {
    granularity: account.granularity,
    timeMode: account.timeMode,
  });

  const submittedManifest: JdSelfOperatedTaskManifest = {
    ...submittingManifest,
    stage: "submitted",
    expectedReportName: taskName,
    updatedAt: now().toISOString(),
  };
  await writeJsonAtomic(manifestPath, submittedManifest);
  return { manifest: submittedManifest, sourceAsOf: stockRealTime.stockRealTime };
}

async function resolveRecoveringSubmittingManifest(
  page: Page,
  sessionHeaders: Record<string, string>,
  account: JdSelfOperatedAccount,
  manifest: JdSelfOperatedTaskManifest,
  manifestPath: string,
  artifactDir: string,
  now: () => Date,
): Promise<JdSelfOperatedTaskManifest | null> {
  // Check My Report API for up to 20s to determine whether JD actually received the interrupted POST
  const settleDeadline = Date.now() + 20_000;
  while (Date.now() < settleDeadline) {
    await verifySessionIdentity(page, sessionHeaders, account);
    const items = await fetchMyReportItems(page, sessionHeaders);
    const selection = selectMyReportApiTask(items, {
      expectedReportName: manifest.expectedReportName,
      granularity: manifest.granularity,
      timeMode: manifest.timeMode,
      baselineReportIds: manifest.baselineReportIds,
      submittedAtIso: manifest.submittedAt,
      matchedReportId: manifest.matchedReportId,
    });
    if (selection.kind === "ambiguous") {
      throw new Error(`JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR: 恢复 submitting 清单时命中 ${selection.count} 条候选任务`);
    }
    if (selection.kind === "failed") {
      await rm(manifestPath, { force: true });
      throw new Error("JD_SELF_OPERATED_EXPORT_TASK_FAILED: 京东商智后台报表生成失败");
    }
    if (selection.kind === "ready" || selection.kind === "pending") {
      const promoted: JdSelfOperatedTaskManifest = {
        ...manifest,
        stage: "submitted",
        expectedReportName: manifest.expectedReportName ?? selection.item.reportName,
        matchedReportId: selection.item.reportId,
        updatedAt: now().toISOString(),
      };
      await writeJsonAtomic(manifestPath, promoted);
      return promoted;
    }
    await page.waitForTimeout(4_000);
  }

  // Confirmed absent on JD side after grace window: archive unaccepted submitting manifest and allow fresh submission
  const archiveName = `abandoned-submitting-${account.accountKey}-${manifest.planDate}-${Date.now()}.json`;
  await writeJsonAtomic(path.join(artifactDir, archiveName), {
    ...manifest,
    abandonedAt: now().toISOString(),
    abandonReason: "unaccepted_submitting_confirmed_absent_in_my_report",
  });
  await rm(manifestPath, { force: true });
  return null;
}

async function pollAndDownloadReportViaApi(
  page: Page,
  sessionHeaders: Record<string, string>,
  account: JdSelfOperatedAccount,
  manifest: JdSelfOperatedTaskManifest,
  manifestPath: string,
  now: () => Date,
  onProgress?: () => Promise<void>,
): Promise<{
  filePath: string;
  fileName: string;
  fileSizeBytes: number;
  rawBytes: Uint8Array;
  rawFileSha256: string;
  collectedAt: string;
  manifest: JdSelfOperatedTaskManifest;
}> {
  const pollDeadline = Date.now() + 240_000;
  let readyItem: JdMyReportApiItem | null = null;
  let boundReportId = manifest.matchedReportId ?? "";

  while (Date.now() < pollDeadline) {
    await onProgress?.();
    await verifySessionIdentity(page, sessionHeaders, account);
    const items = await fetchMyReportItems(page, sessionHeaders);
    const selection = selectMyReportApiTask(items, {
      expectedReportName: manifest.expectedReportName,
      granularity: manifest.granularity,
      timeMode: manifest.timeMode,
      baselineReportIds: manifest.baselineReportIds,
      submittedAtIso: manifest.submittedAt,
      matchedReportId: boundReportId || undefined,
    });
    if (selection.kind === "ambiguous") {
      throw new Error(`JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR: 我的报表接口命中 ${selection.count} 条候选任务，已停止并保留恢复清单`);
    }
    if (selection.kind === "failed") {
      await rm(manifestPath, { force: true });
      throw new Error("JD_SELF_OPERATED_EXPORT_TASK_FAILED: 京东商智后台报表生成失败");
    }
    if (selection.kind === "ready") {
      readyItem = selection.item;
      boundReportId = selection.item.reportId;
      if (manifest.matchedReportId !== boundReportId) {
        manifest = { ...manifest, matchedReportId: boundReportId, updatedAt: now().toISOString() };
        await writeJsonAtomic(manifestPath, manifest);
      }
      break;
    }
    if (selection.kind === "pending" && manifest.matchedReportId !== selection.item.reportId) {
      boundReportId = selection.item.reportId;
      manifest = { ...manifest, matchedReportId: boundReportId, updatedAt: now().toISOString() };
      await writeJsonAtomic(manifestPath, manifest);
    }
    await page.waitForTimeout(3_000);
  }

  if (!readyItem || !readyItem.downloadLink) {
    throw new Error("JD_SELF_OPERATED_EXPORT_TASK_TIMEOUT: 我的报表等待任务生成完成超时");
  }

  await verifySessionIdentity(page, sessionHeaders, account);
  const downloadUrl = assertJdSelfOperatedDownloadUrl(readyItem.downloadLink);
  const dlResponse = await page.context().request.get(downloadUrl, { timeout: 120_000 });
  if (!dlResponse.ok()) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 下载报表文件失败（HTTP ${dlResponse.status()}）`);
  }
  const buffer = await dlResponse.body();
  const rawBytes = new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength);
  if (rawBytes.byteLength === 0 || rawBytes.byteLength > MAX_DOWNLOAD_BYTES || rawBytes[0] !== 0x50 || rawBytes[1] !== 0x4b) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 下载内容为空、超限或不是合法 XLSX 文件");
  }

  await mkdir(account.browser.downloadDir, { recursive: true });
  const fileName = `${safeReportFilenameSegment(readyItem.reportName)}-${safeReportFilenameSegment(readyItem.reportId)}.xlsx`;
  const filePath = assertFileInsideDirectory(path.join(account.browser.downloadDir, fileName), account.browser.downloadDir);
  const tempPath = assertFileInsideDirectory(
    path.join(account.browser.downloadDir, `.${fileName}.${process.pid}.${Date.now()}.tmp`),
    account.browser.downloadDir,
  );
  await writeFile(tempPath, rawBytes);
  await rename(tempPath, filePath);

  const rawFileSha256 = createHash("sha256").update(rawBytes).digest("hex");
  const collectedAt = now().toISOString();
  const downloadedManifest: JdSelfOperatedTaskManifest = {
    ...manifest,
    stage: "downloaded",
    matchedReportId: readyItem.reportId,
    downloadedFileName: fileName,
    downloadedFilePath: filePath,
    collectedAt,
    rawFileSha256,
    updatedAt: collectedAt,
  };
  await writeJsonAtomic(manifestPath, downloadedManifest);

  return {
    filePath,
    fileName,
    fileSizeBytes: rawBytes.byteLength,
    rawBytes,
    rawFileSha256,
    collectedAt,
    manifest: downloadedManifest,
  };
}

export async function importAndVerifyJdSelfOperatedFile(options: {
  baseUrl: string;
  filePath: string;
  fileName: string;
  collectedAt: string;
  parsed: JdSelfOperatedWorkbook;
  rawBytes: Uint8Array;
  rawFileSha256: string;
  request?: typeof fetch;
}): Promise<JdSelfOperatedImportReceipt> {
  const fetcher = options.request ?? fetch;
  const baseUrl = normalizeBaseUrl(options.baseUrl);
  const form = new FormData();
  const copy = new Uint8Array(options.rawBytes.byteLength);
  copy.set(options.rawBytes);
  form.append("file", new Blob([copy], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }), options.fileName);
  form.append("collectedAt", options.collectedAt);

  const importResponse = await fetcher(`${baseUrl}/api/inventory/jd-self-operated`, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(120_000),
    headers: { accept: "application/json", origin: baseUrl },
    body: form,
  });
  const importPayload = await importResponse.json().catch(() => null) as { success?: boolean; data?: Record<string, unknown>; error?: string } | null;
  if (!importResponse.ok || importPayload?.success !== true || !importPayload.data) {
    throw new Error(`JD_SELF_OPERATED_IMPORT_FAILED: HTTP ${importResponse.status} ${importPayload?.error ?? "导入失败"}`);
  }
  const data = importPayload.data;
  const batchId = typeof data.batchId === "string" ? data.batchId : "";
  const departmentId = typeof data.departmentId === "string" ? data.departmentId : "";
  const status = data.status === "imported" || data.status === "duplicate" ? data.status : "";
  if (!batchId || !departmentId || !status || data.businessDate !== options.parsed.businessDate || data.rowCount !== options.parsed.rows.length) {
    throw new Error("JD_SELF_OPERATED_IMPORT_FAILED: 导入回执字段与本地解析不一致");
  }

  // Independent readback verification via GET ?operation=batches&departmentId=...&batchId=...
  const query = new URLSearchParams({ operation: "batches", departmentId, batchId, pageSize: "5" });
  const verifyResponse = await fetcher(`${baseUrl}/api/inventory/jd-self-operated?${query}`, {
    method: "GET",
    redirect: "manual",
    signal: AbortSignal.timeout(30_000),
    headers: { accept: "application/json" },
  });
  const verifyPayload = await verifyResponse.json().catch(() => null) as { success?: boolean; data?: { items?: Array<Record<string, unknown>> } } | null;
  const items = verifyPayload?.data?.items;
  if (!verifyResponse.ok || verifyPayload?.success !== true || !Array.isArray(items) || items.length !== 1) {
    throw new Error("JD_SELF_OPERATED_IMPORT_READBACK_FAILED: 导入后精确批次回查未找到对应批次");
  }
  const batch = items[0]!;
  if (
    batch.batchId !== batchId
    || batch.departmentId !== departmentId
    || batch.businessDate !== options.parsed.businessDate
    || batch.rowCount !== options.parsed.rows.length
    || batch.status !== status
  ) {
    throw new Error("JD_SELF_OPERATED_IMPORT_READBACK_FAILED: 精确批次回查结果与导入回执不一致");
  }

  return {
    batchId,
    departmentId,
    status,
    businessDate: String(batch.businessDate),
    fileName: String(batch.fileName ?? options.fileName),
    rowCount: Number(batch.rowCount),
    productCount: Number(batch.productCount ?? 0),
    warehouseCount: Number(batch.warehouseCount ?? 0),
    granularity: String(batch.granularity ?? options.parsed.granularity),
    realtime: batch.realtime === true,
    collectedAt: String(batch.collectedAt ?? options.collectedAt),
  };
}

async function resumeDownloadedManifestLocally(options: {
  manifest: JdSelfOperatedTaskManifest;
  manifestPath: string;
  account: JdSelfOperatedAccount;
  planDate: string;
  baseUrl: string;
  autoImport: boolean;
  now: () => Date;
  request?: typeof fetch;
}): Promise<JdSelfOperatedExportResult> {
  const { manifest, manifestPath, account, planDate, baseUrl, autoImport, now, request } = options;
  assertSelfOperatedTaskManifest(manifest, { ...account, planDate });
  if (!manifest.downloadedFilePath || !manifest.downloadedFileName || !manifest.rawFileSha256 || !manifest.collectedAt) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: downloaded 恢复清单缺少文件路径、哈希或下载时间");
  }
  const filePath = assertFileInsideDirectory(manifest.downloadedFilePath, account.browser.downloadDir);
  const rawBuffer = await readFile(filePath).catch(() => null);
  if (!rawBuffer || rawBuffer.byteLength === 0) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 已落盘报表文件缺失或为空");
  }
  const rawBytes = new Uint8Array(rawBuffer.buffer, rawBuffer.byteOffset, rawBuffer.byteLength);
  const actualSha = createHash("sha256").update(rawBytes).digest("hex");
  if (actualSha !== manifest.rawFileSha256) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 已落盘报表文件 SHA-256 校验不一致");
  }
  const parsed = parseJdSelfOperatedWorkbook(rawBytes, manifest.downloadedFileName);
  validateSelfOperatedDownloadedWorkbook(parsed, account, planDate);

  let importReceipt: JdSelfOperatedImportReceipt | undefined;
  if (autoImport) {
    importReceipt = await importAndVerifyJdSelfOperatedFile({
      baseUrl,
      filePath,
      fileName: manifest.downloadedFileName,
      collectedAt: manifest.collectedAt,
      parsed,
      rawBytes,
      rawFileSha256: actualSha,
      request,
    });
  }

  await writeJsonAtomic(manifestPath, {
    ...manifest,
    stage: "completed",
    ...(importReceipt ? { batchId: importReceipt.batchId } : {}),
    updatedAt: now().toISOString(),
  } satisfies JdSelfOperatedTaskManifest);

  return {
    accountKey: account.accountKey,
    supplierCode: parsed.supplierCode,
    supplierName: parsed.supplierName,
    planDate,
    businessDate: parsed.businessDate,
    granularity: parsed.granularity,
    realtime: parsed.realtime,
    sourceAsOf: manifest.sourceAsOf || manifest.collectedAt,
    filePath,
    fileName: manifest.downloadedFileName,
    fileSizeBytes: rawBytes.byteLength,
    rawFileSha256: actualSha,
    rowCount: parsed.rows.length,
    productCount: new Set(parsed.rows.map((row) => row.goodsCode)).size,
    warehouseCount: parsed.warehouses.length,
    nationalMismatches: parsed.nationalMismatches,
    taskReused: true,
    ...(importReceipt ? { importReceipt } : {}),
    verified: Boolean(importReceipt),
  };
}

export async function runJdSelfOperatedExport(options: JdSelfOperatedExportOptions): Promise<JdSelfOperatedExportResult> {
  const root = path.resolve(options.root ?? defaultProjectRoot);
  const now = options.now ?? (() => new Date());
  const planDate = options.planDate ?? shanghaiIsoDay(now());
  const account = await getJdSelfOperatedAccount(options.accountKey, root);
  if (!account.enabled) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_CONFIG_INVALID: 账号 ${account.accountKey} 未启用`);
  }
  const artifactDir = path.resolve(options.artifactDir ?? path.join(root, "outputs", "jd-self-operated-export"));
  await mkdir(artifactDir, { recursive: true });
  const manifestPath = manifestFilePath(artifactDir, account.accountKey, planDate);
  const interactiveLogin = options.interactiveLogin === true;
  const visibleRecovery = options.visibleRecovery !== false;
  const autoImport = options.autoImport !== false;
  const baseUrl = normalizeBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");

  // Fast local resume: if file is already downloaded & hash-verified on disk, finish import without launching Chromium
  const existingBeforeBrowser = await readJsonFileOr<JdSelfOperatedTaskManifest | null>(manifestPath, null);
  if (existingBeforeBrowser && existingBeforeBrowser.stage === "downloaded" && !interactiveLogin) {
    return resumeDownloadedManifestLocally({
      manifest: existingBeforeBrowser,
      manifestPath,
      account,
      planDate,
      baseUrl,
      autoImport,
      now,
      request: options.request,
    });
  }

  return withJdChromiumRunLock("jd-self-operated-export", async () => {
    let browser: Awaited<ReturnType<typeof connectPlaywrightBrowser>> | null = null;
    let ownsBrowser = false;
    let activePage: Page | null = null;
    let headerCapture: SessionHeaderCapture | null = null;
    try {
      const launchMode = jdBrowserLaunchMode(interactiveLogin);
      const launched = await launchDedicatedChrome({
        executablePath: account.browser.executablePath,
        profileDirectory: account.browser.userDataDir,
        profileName: account.browser.profileName,
        port: account.browser.debugPort,
        startUrl: JD_SELF_OPERATED_MY_REPORT_URL,
        ...launchMode,
      });
      ownsBrowser = Boolean(launched);
      if (!interactiveLogin && !visibleRecovery && !ownsBrowser) {
        throw new Error("JD_SELF_OPERATED_EXPORT_BROWSER_BUSY: 京东自营静默模式拒绝复用未受本次执行所有权控制的 Chromium 实例");
      }
      await waitForChrome(account.browser.debugPort);
      browser = await connectPlaywrightBrowser(account.browser.debugPort);
      const ownedPage = ownsBrowser && !interactiveLogin ? await openOwnedJdPage(browser) : undefined;
      if (ownedPage) {
        headerCapture = attachSessionHeaderCapture(ownedPage);
      }
      const { page } = await connectPlaywrightJackyunTarget(browser, {
        ownedPage,
        startUrl: JD_SELF_OPERATED_MY_REPORT_URL,
        workerName: "codex-jd-self-operated-worker",
        targetUrlPattern: /jdsz\.jd\.com/i,
      });
      activePage = page;
      if (!headerCapture) {
        headerCapture = attachSessionHeaderCapture(page);
      }
      if (!interactiveLogin) {
        await page.setViewportSize({ width: 1440, height: 900 }).catch(() => undefined);
      }

      await ensureJdStoreAuthenticatedSession(page, {
        storeKey: account.accountKey,
        shopName: account.accountName,
        loginMode: account.loginMode,
      });

      const sessionHeaders = await waitForSessionHeaders(page, headerCapture);
      await verifySessionIdentity(page, sessionHeaders, account);

      let manifest = await readJsonFileOr<JdSelfOperatedTaskManifest | null>(manifestPath, null);
      let taskReused = false;
      let sourceAsOf = "";

      if (manifest && manifest.stage === "downloaded") {
        // Race-safe re-check inside lock
        return await resumeDownloadedManifestLocally({
          manifest,
          manifestPath,
          account,
          planDate,
          baseUrl,
          autoImport,
          now,
          request: options.request,
        });
      }

      if (manifest && manifest.stage === "submitting") {
        assertSelfOperatedTaskManifest(manifest, { ...account, planDate });
        const recovered = await resolveRecoveringSubmittingManifest(
          page, sessionHeaders, account, manifest, manifestPath, artifactDir, now,
        );
        if (recovered) {
          manifest = recovered;
          taskReused = true;
          sourceAsOf = recovered.sourceAsOf ?? "";
        } else {
          manifest = null;
        }
      } else if (manifest && manifest.stage === "submitted") {
        assertSelfOperatedTaskManifest(manifest, { ...account, planDate });
        taskReused = true;
        sourceAsOf = manifest.sourceAsOf ?? "";
      }

      if (!manifest || manifest.stage === "completed") {
        const baselineReportIds = await readStableBaselineReportIds(page, sessionHeaders);
        const submitted = await submitSupplyChainReportViaApi(
          page, sessionHeaders, account, manifestPath, planDate, baselineReportIds, now,
        );
        manifest = submitted.manifest;
        sourceAsOf = submitted.sourceAsOf;
      }

      const downloaded = await pollAndDownloadReportViaApi(
        page, sessionHeaders, account, manifest, manifestPath, now, options.onProgress,
      );
      const parsed = parseJdSelfOperatedWorkbook(downloaded.rawBytes, downloaded.fileName);
      validateSelfOperatedDownloadedWorkbook(parsed, account, planDate);

      let importReceipt: JdSelfOperatedImportReceipt | undefined;
      if (autoImport) {
        importReceipt = await importAndVerifyJdSelfOperatedFile({
          baseUrl,
          filePath: downloaded.filePath,
          fileName: downloaded.fileName,
          collectedAt: downloaded.collectedAt,
          parsed,
          rawBytes: downloaded.rawBytes,
          rawFileSha256: downloaded.rawFileSha256,
          request: options.request,
        });
      }

      await writeJsonAtomic(manifestPath, {
        ...downloaded.manifest,
        stage: "completed",
        ...(importReceipt ? { batchId: importReceipt.batchId } : {}),
        updatedAt: now().toISOString(),
      } satisfies JdSelfOperatedTaskManifest);

      return {
        accountKey: account.accountKey,
        supplierCode: parsed.supplierCode,
        supplierName: parsed.supplierName,
        planDate,
        businessDate: parsed.businessDate,
        granularity: parsed.granularity,
        realtime: parsed.realtime,
        sourceAsOf: sourceAsOf || downloaded.collectedAt,
        filePath: downloaded.filePath,
        fileName: downloaded.fileName,
        fileSizeBytes: downloaded.fileSizeBytes,
        rawFileSha256: downloaded.rawFileSha256,
        rowCount: parsed.rows.length,
        productCount: new Set(parsed.rows.map((row) => row.goodsCode)).size,
        warehouseCount: parsed.warehouses.length,
        nationalMismatches: parsed.nationalMismatches,
        taskReused,
        ...(importReceipt ? { importReceipt } : {}),
        verified: Boolean(importReceipt),
      };
    } catch (error) {
      if (activePage) {
        await saveFailureScreenshot(activePage, artifactDir, `jd-self-operated-error-${account.accountKey}`);
      }
      const shouldReveal = allowJdAutomaticVerificationWindow
        && !interactiveLogin
        && (visibleRecovery ? isJdInteractiveBrowserFailure(error) : isJdManualVerificationFailure(error));
      if (shouldReveal) {
        await browser?.close().catch(() => undefined);
        browser = null;
        await revealJdBrowserForInteractiveFailure({
          executablePath: account.browser.executablePath,
          profileDirectory: account.browser.userDataDir,
          profileName: account.browser.profileName,
          port: account.browser.debugPort,
          startUrl: JD_SELF_OPERATED_MY_REPORT_URL,
          storeKey: account.accountKey,
          shopName: account.accountName,
        }).catch(() => undefined);
        ownsBrowser = false;
      }
      throw error;
    } finally {
      headerCapture?.detach();
      await browser?.close().catch(() => undefined);
      if (ownsBrowser && !interactiveLogin) {
        await closeChromeBrowser(account.browser.debugPort).catch(() => undefined);
      }
    }
  });
}

async function main() {
  const argv = process.argv.slice(2);
  const values = new Map<string, string>();
  const flags = new Set<string>();
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token?.startsWith("--")) continue;
    const next = argv[i + 1];
    if (next && !next.startsWith("--")) {
      values.set(token, next);
      i += 1;
    } else {
      flags.add(token);
    }
  }
  if (flags.has("--interactive-login") && flags.has("--no-visible-recovery")) {
    throw new Error("--interactive-login 不能与 --no-visible-recovery 同时使用");
  }
  const result = await runJdSelfOperatedExport({
    accountKey: values.get("--account-key") ?? "jd-self-operated-masitu",
    planDate: values.get("--plan-date"),
    baseUrl: values.get("--base-url"),
    autoImport: !flags.has("--no-auto-import"),
    interactiveLogin: flags.has("--interactive-login"),
    visibleRecovery: !flags.has("--no-visible-recovery"),
    debug: flags.has("--debug"),
  });
  console.log(JSON.stringify(result, null, 2));
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch((error) => {
    console.error(error instanceof Error ? error.stack || error.message : String(error));
    process.exit(1);
  });
}
