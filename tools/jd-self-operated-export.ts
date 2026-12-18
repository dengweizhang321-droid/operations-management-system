import { createHash } from "node:crypto";
import { mkdir, readdir, readFile, rm, stat } from "node:fs/promises";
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
import {
  assertSelfOperatedHeaderIdentity,
  assertSelfOperatedTaskManifest,
  buildMyReportRowFingerprint,
  extractGeneratedReportName,
  granularityOptionLabel,
  JD_SELF_OPERATED_DETAIL_URL,
  JD_SELF_OPERATED_MY_REPORT_URL,
  selectMyReportTaskRow,
  shanghaiIsoDay,
  validateSelfOperatedDownloadedWorkbook,
  type JdMyReportRow,
  type JdSelfOperatedHeaderIdentity,
  type JdSelfOperatedTaskManifest,
} from "../lib/jd/self-operated-export-policy";
import { getJdSelfOperatedAccount, type JdSelfOperatedAccount } from "../lib/jd/self-operated-registry";
import { ensureJdStoreAuthenticatedSession, isJdLoginSurface, JdLoginGateError } from "./jd-saved-login";

const defaultProjectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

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

function manifestFilePath(artifactDir: string, accountKey: string, planDate: string): string {
  if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(accountKey) || !/^\d{4}-\d{2}-\d{2}$/.test(planDate)) {
    throw new Error("JD_SELF_OPERATED_CONFIG_INVALID: 清单路径参数无效");
  }
  const resolved = path.resolve(artifactDir, `task-${accountKey}-${planDate}.json`);
  if (path.relative(artifactDir, resolved).startsWith("..") || path.dirname(resolved) !== path.resolve(artifactDir)) {
    throw new Error("JD_SELF_OPERATED_CONFIG_INVALID: 清单路径越界");
  }
  return resolved;
}

function normalizeBaseUrl(raw: string): string {
  const parsed = new URL(raw);
  if (parsed.protocol !== "http:" || !["localhost", "127.0.0.1"].includes(parsed.hostname)) {
    throw new Error("JD_SELF_OPERATED_CONFIG_INVALID: 运营管理系统接口地址仅允许本机回环地址");
  }
  return parsed.origin;
}

async function saveFailureScreenshot(page: Page, artifactDir: string, label: string) {
  await mkdir(artifactDir, { recursive: true });
  await page.screenshot({ path: path.join(artifactDir, `${label}-${Date.now()}.png`), fullPage: false }).catch(() => undefined);
}

async function readAndAssertHeaderIdentity(
  page: Page,
  account: Pick<JdSelfOperatedAccount, "accountName">,
  allowReload = false,
) {
  const maxPasses = allowReload ? 2 : 1;
  let lastCandidates: JdSelfOperatedHeaderIdentity[] = [];
  for (let pass = 0; pass < maxPasses; pass += 1) {
    if (pass > 0) {
      await page.reload({ waitUntil: "domcontentloaded", timeout: 45_000 }).catch(() => undefined);
    }
    const deadline = Date.now() + 25_000;
    while (Date.now() < deadline) {
      lastCandidates = await page.evaluate(() => {
        const nodes = Array.from(document.querySelectorAll(".page-top-header-right .user-info .shop-name"));
        const out: Array<{ accountName: string; roleText: string }> = [];
        for (const node of nodes) {
          const rect = node.getBoundingClientRect();
          if (rect.width < 2 || rect.height < 2) continue;
          const nameNode = node.querySelector(".user-name");
          const accountName = (nameNode?.textContent || "").replace(/\s+/g, " ").trim();
          const roleText = (node.textContent || "").replace(/\s+/g, " ").trim();
          if (accountName) out.push({ accountName, roleText });
        }
        return out;
      }).catch(() => []);
      if (lastCandidates.length > 0) {
        const expectedName = account.accountName.replace(/\s+/g, " ").trim();
        const hasDifferentAccount = lastCandidates.some((item) => item.accountName !== expectedName);
        const hasSupplierBadge = lastCandidates.some((item) => item.roleText.includes("供应商"));
        // JDSZ header renders `.user-name` before the async `供应商` tag mounts;
        // fail fast on a different account name, otherwise keep polling until the role tag appears.
        if (hasDifferentAccount || hasSupplierBadge) {
          return assertSelfOperatedHeaderIdentity(lastCandidates, account);
        }
      }
      const bodyText = await page.locator("body").innerText({ timeout: 2_000 }).catch(() => "");
      if (hasJdInteractivePageGate(bodyText)) {
        throw new JdLoginGateError("waiting_login：京东自营商智出现验证码或安全验证，需要人工处理", "challenge_present");
      }
      if (await isJdLoginSurface(page)) {
        throw new JdLoginGateError("waiting_login：京东自营商智登录态已失效，需要人工处理", "session_absent");
      }
      await page.waitForTimeout(400);
    }
  }
  if (lastCandidates.length > 0) {
    return assertSelfOperatedHeaderIdentity(lastCandidates, account);
  }
  throw new Error("JD_SELF_OPERATED_PAGE_TIMEOUT: 商智页面加载超时，页头账号区域尚未渲染完成");
}

async function readMyReportRows(page: Page): Promise<JdMyReportRow[]> {
  return page.evaluate(() => {
    const rows: Array<{
      reportName: string;
      reportType: string;
      createdAt: string;
      status: string;
      hasDownloadAction: boolean;
    }> = [];
    const trs = Array.from(document.querySelectorAll("table tbody tr"));
    for (const tr of trs) {
      const tds = Array.from(tr.querySelectorAll("td"));
      if (tds.length < 5) continue;
      const reportName = (tds[0]?.innerText || "").replace(/\s+/g, " ").trim();
      const reportType = (tds[1]?.innerText || "").replace(/\s+/g, " ").trim();
      const createdAt = (tds[2]?.innerText || "").replace(/\s+/g, " ").trim();
      const status = (tds[3]?.innerText || "").replace(/\s+/g, " ").trim();
      if (!reportName || reportName === "报表名称") continue;
      const actionSpans = Array.from(tds[4]?.querySelectorAll(".grid-operator-btn span, a, button") ?? []);
      const hasDownloadAction = actionSpans.some((el) => (el.textContent || "").replace(/\s+/g, "").trim() === "下载");
      rows.push({ reportName, reportType, createdAt, status, hasDownloadAction });
    }
    return rows;
  });
}

async function waitForStableMyReportBaseline(page: Page, timeoutMs = 20_000): Promise<JdMyReportRow[]> {
  const deadline = Date.now() + timeoutMs;
  let previousSignature = "";
  let emptyConfirmed = false;
  while (Date.now() < deadline) {
    const ready = await page.evaluate(() => {
      const text = document.body?.innerText || "";
      return text.includes("我的报表") && (text.includes("报表名称") || text.includes("暂无数据"));
    }).catch(() => false);
    if (ready) {
      const rows = await readMyReportRows(page);
      const signature = JSON.stringify(rows.map(buildMyReportRowFingerprint));
      if (rows.length > 0 && signature === previousSignature) return rows;
      if (rows.length === 0) {
        if (emptyConfirmed) return [];
        emptyConfirmed = true;
      } else {
        emptyConfirmed = false;
      }
      previousSignature = signature;
    }
    await page.waitForTimeout(500);
  }
  throw new Error("JD_SELF_OPERATED_PAGE_TIMEOUT: 我的报表列表加载超时，无法建立下载基线");
}

async function dismissSafeSurveyIfPresent(page: Page) {
  const closeSurvey = page.locator(".ux-close-btn").filter({ visible: true });
  if (await closeSurvey.count() === 1) {
    await closeSurvey.click().catch(() => undefined);
    await page.waitForTimeout(300);
  }
}

async function configureReportAndSubmit(
  page: Page,
  account: JdSelfOperatedAccount,
  manifestPath: string,
  planDate: string,
  baselineFingerprints: string[],
  now: () => Date,
): Promise<{ manifest: JdSelfOperatedTaskManifest; sourceAsOf: string }> {
  await page.goto(JD_SELF_OPERATED_DETAIL_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
  await readAndAssertHeaderIdentity(page, account, true);

  // Wait for report preview filter bar, time selector & download button to finish async mount
  const targetEventContent = account.timeMode === "realtime" ? "realtime" : "day";
  const timeTag = page.locator(`.jmtd-date-picker-combo-tag[data-event-content="${targetEventContent}"]`).filter({ visible: true }).first();
  await page.locator(".jmtd-form-group-form-item-field-isRdc").first().waitFor({ state: "visible", timeout: 30_000 });
  await page.locator(".jmtd-form-group-form-item-field-brandId").first().waitFor({ state: "visible", timeout: 30_000 });
  await timeTag.waitFor({ state: "visible", timeout: 30_000 });
  await page.locator("button.download-dropdown").first().waitFor({ state: "visible", timeout: 30_000 });
  await dismissSafeSurveyIfPresent(page);

  // 1. Time mode: realtime vs day
  if (await timeTag.count() !== 1) {
    throw new Error(`JD_SELF_OPERATED_PAGE_CHANGED: 未找到时间维度标签（${account.timeMode}）`);
  }
  const alreadySelected = await timeTag.evaluate((el) => el.classList.contains("jmtd-date-picker-combo-tag-primary"));
  if (!alreadySelected) {
    await timeTag.click();
    await page.waitForTimeout(1_500);
    const verified = await timeTag.evaluate((el) => el.classList.contains("jmtd-date-picker-combo-tag-primary"));
    if (!verified) {
      throw new Error(`JD_SELF_OPERATED_DATE_NOT_SELECTED: 切换时间维度（${account.timeMode}）未生效`);
    }
  }

  const echoLocator = page.locator(".jmtd-date-picker-combo-tag-echo .jmtd-label").filter({ visible: true }).first();
  const sourceAsOf = (await echoLocator.innerText({ timeout: 10_000 })).replace(/\s+/g, " ").trim();
  if (!/^\d{4}-\d{2}-\d{2}/.test(sourceAsOf)) {
    throw new Error(`JD_SELF_OPERATED_DATE_NOT_SELECTED: 页面时间回显异常（${sourceAsOf}）`);
  }

  // 2. Verify brand / category / listing status are all "全部"
  const filterState = await page.evaluate(() => {
    const reader = {
      text(selector: string) {
        const el = document.querySelector(selector);
        return el ? (el.textContent || "").replace(/\s+/g, " ").trim() : "";
      },
    };
    return {
      brand: reader.text(".jmtd-form-group-form-item-field-brandId .jmtd-form-item-content"),
      category: reader.text(".jmtd-form-group-form-item-field-category .jmtd-form-item-content"),
      skuStatus: reader.text(".jmtd-form-group-form-item-field-skuStatusCd .jmtd-form-item-content"),
      granularity: reader.text(".jmtd-form-group-form-item-field-isRdc .jmtd-form-item-content"),
    };
  });
  if (filterState.brand !== "全部" || filterState.category !== "全部" || filterState.skuStatus !== "全部") {
    throw new Error(
      `JD_SELF_OPERATED_PAGE_CHANGED: 品牌/类目/上下柜状态必须为“全部”（当前：${filterState.brand}/${filterState.category}/${filterState.skuStatus}）`,
    );
  }

  // 3. Ensure 中小件数据粒度 matches configured granularity (配送中心 or RDC汇总)
  const wantedGranularityLabel = granularityOptionLabel(account.granularity);
  if (filterState.granularity !== wantedGranularityLabel) {
    const selectTrigger = page.locator(".jmtd-form-group-form-item-field-isRdc .jmtd-select").filter({ visible: true }).first();
    await selectTrigger.click();
    await page.waitForTimeout(500);
    const options = page.locator(".jmtd-dropdown-option").filter({ hasText: new RegExp(`^\\s*${wantedGranularityLabel}\\s*$`) }).filter({ visible: true });
    if (await options.count() !== 1) {
      throw new Error(`JD_SELF_OPERATED_PAGE_CHANGED: 中小件数据粒度下拉选项“${wantedGranularityLabel}”不唯一`);
    }
    await options.first().click();
    const deadline = Date.now() + 15_000;
    let currentGranularity = "";
    while (Date.now() < deadline) {
      currentGranularity = (await page.locator(".jmtd-form-group-form-item-field-isRdc .jmtd-form-item-content").first().innerText().catch(() => "")).replace(/\s+/g, " ").trim();
      if (currentGranularity === wantedGranularityLabel) break;
      await page.waitForTimeout(300);
    }
    if (currentGranularity !== wantedGranularityLabel) {
      throw new Error(`JD_SELF_OPERATED_PAGE_CHANGED: 切换中小件数据粒度为“${wantedGranularityLabel}”未生效（当前：${currentGranularity}）`);
    }
    await page.waitForTimeout(1_500);
  }

  // Wait for preview table to finish loading (at least 1 supplier row or no loading spinner)
  const previewReady = await page.waitForFunction(() => {
    const text = document.body?.innerText || "";
    const hasTable = document.querySelectorAll("table tbody tr").length > 0;
    return hasTable && text.includes("供应链库存-商品明细日报表");
  }, { timeout: 25_000 }).then(() => true).catch(() => false);
  if (!previewReady) {
    throw new Error("JD_SELF_OPERATED_SOURCE_NOT_READY: 供应链库存明细预览表未就绪");
  }

  // 4. Re-verify header identity and write submitting manifest before clicking download
  await readAndAssertHeaderIdentity(page, account);
  const submittedAt = now().toISOString();
  const manifest: JdSelfOperatedTaskManifest = {
    protocolVersion: "jd-self-operated-v1",
    accountKey: account.accountKey,
    accountName: account.accountName,
    supplierCode: account.supplierCode,
    granularity: account.granularity,
    timeMode: account.timeMode,
    planDate,
    stage: "submitting",
    submittedAt,
    updatedAt: submittedAt,
    sourceAsOf,
    baselineFingerprints,
  };
  await writeJsonAtomic(manifestPath, manifest);

  // 5. Open 下载数据 dropdown and click 全部纵版 once
  const downloadBtn = page.locator("button.download-dropdown").filter({ visible: true }).first();
  await downloadBtn.hover();
  await page.waitForTimeout(400);
  let option = page.locator(".jmtd-dropdown-option").filter({ hasText: /^\s*全部纵版\s*$/ }).filter({ visible: true });
  if (await option.count() === 0) {
    await downloadBtn.click();
    await page.waitForTimeout(500);
    option = page.locator(".jmtd-dropdown-option").filter({ hasText: /^\s*全部纵版\s*$/ }).filter({ visible: true });
  }
  if (await option.count() !== 1) {
    throw new Error("JD_SELF_OPERATED_PAGE_CHANGED: 下载菜单中“全部纵版”选项缺失或不唯一");
  }
  await option.first().click();

  // 6. Wait for confirmation modal “下载数据已生成” and capture exact report name
  const modalDeadline = Date.now() + 30_000;
  let expectedReportName: string | null = null;
  while (Date.now() < modalDeadline) {
    const modalText = await page.locator(".jmtd-modal-tips-content").filter({ visible: true }).first().innerText().catch(() => "");
    if (modalText.includes("下载数据已生成")) {
      expectedReportName = extractGeneratedReportName(modalText);
      break;
    }
    await page.waitForTimeout(400);
  }
  const updated: JdSelfOperatedTaskManifest = {
    ...manifest,
    stage: "submitted",
    updatedAt: now().toISOString(),
    ...(expectedReportName ? { expectedReportName } : {}),
  };
  await writeJsonAtomic(manifestPath, updated);
  return { manifest: updated, sourceAsOf };
}

async function waitForAndDownloadMyReportTask(
  page: Page,
  account: JdSelfOperatedAccount,
  manifest: JdSelfOperatedTaskManifest,
  manifestPath: string,
  now: () => Date,
  onProgress?: () => Promise<void>,
): Promise<{ filePath: string; fileName: string; fileSizeBytes: number; collectedAt: string; manifest: JdSelfOperatedTaskManifest }> {
  await page.goto(JD_SELF_OPERATED_MY_REPORT_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
  await readAndAssertHeaderIdentity(page, account);
  await waitForStableMyReportBaseline(page, 20_000);

  const pollDeadline = Date.now() + 240_000;
  let selectedRow: JdMyReportRow | null = null;
  let selectedFingerprint = manifest.matchedRowFingerprint ?? "";
  while (Date.now() < pollDeadline) {
    await onProgress?.();
    await readAndAssertHeaderIdentity(page, account);
    const rows = await readMyReportRows(page);
    const selection = selectMyReportTaskRow(rows, {
      expectedReportName: manifest.expectedReportName,
      granularity: manifest.granularity,
      timeMode: manifest.timeMode,
      baselineFingerprints: manifest.baselineFingerprints,
      submittedAtIso: manifest.submittedAt,
      matchedRowFingerprint: selectedFingerprint || undefined,
    });
    if (selection.kind === "ambiguous") {
      throw new Error(`JD_SELF_OPERATED_DOWNLOAD_TASK_UNCLEAR: 我的报表中命中 ${selection.count} 条候选任务，已停止并保留恢复清单`);
    }
    if (selection.kind === "failed") {
      await rm(manifestPath, { force: true });
      throw new Error("JD_SELF_OPERATED_DOWNLOAD_TASK_FAILED: 京东商智后台报表生成失败");
    }
    if (selection.kind === "ready") {
      selectedRow = selection.row;
      selectedFingerprint = selection.fingerprint;
      if (manifest.matchedRowFingerprint !== selectedFingerprint) {
        manifest = { ...manifest, matchedRowFingerprint: selectedFingerprint, updatedAt: now().toISOString() };
        await writeJsonAtomic(manifestPath, manifest);
      }
      break;
    }
    if (selection.kind === "pending" && manifest.matchedRowFingerprint !== selection.fingerprint) {
      selectedFingerprint = selection.fingerprint;
      manifest = { ...manifest, matchedRowFingerprint: selectedFingerprint, updatedAt: now().toISOString() };
      await writeJsonAtomic(manifestPath, manifest);
    }
    const refreshBtn = page.locator(".content-fresh").filter({ visible: true }).first();
    if (await refreshBtn.count() === 1) {
      await refreshBtn.click().catch(() => undefined);
    } else {
      await page.reload({ waitUntil: "domcontentloaded", timeout: 30_000 });
    }
    await page.waitForTimeout(5_000);
  }
  if (!selectedRow) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_TASK_TIMEOUT: 我的报表等待任务生成完成超时");
  }

  // Prepare download directory and click 下载 once on the exact matched row
  await mkdir(account.browser.downloadDir, { recursive: true });
  const beforeFiles = new Set(await readdir(account.browser.downloadDir));
  const rowIndex = await page.evaluate((targetFp: string) => {
    const trs = Array.from(document.querySelectorAll("table tbody tr"));
    const matches: number[] = [];
    for (let index = 0; index < trs.length; index += 1) {
      const tds = Array.from(trs[index]!.querySelectorAll("td"));
      if (tds.length < 5) continue;
      const name = (tds[0]?.innerText || "").replace(/\s+/g, " ").trim();
      const type = (tds[1]?.innerText || "").replace(/\s+/g, " ").trim();
      const created = (tds[2]?.innerText || "").replace(/\s+/g, " ").trim();
      if (`${name}|${type}|${created}` === targetFp) matches.push(index);
    }
    return matches;
  }, selectedFingerprint);
  if (rowIndex.length !== 1) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_TASK_UNCLEAR: 点击下载前无法唯一定位目标报表行");
  }
  const downloadSpan = page.locator("table tbody tr").nth(rowIndex[0]!).locator(".grid-operator-btn span").filter({ hasText: /^\s*下载\s*$/ });
  if (await downloadSpan.count() !== 1) {
    throw new Error("JD_SELF_OPERATED_PAGE_CHANGED: 目标报表行缺少唯一“下载”按钮");
  }
  await downloadSpan.first().click();

  // Wait for downloaded XLSX file in account.browser.downloadDir
  const reportPrefix = selectedRow.reportName.replace(/\.xlsx$/i, "");
  let deadline = Date.now() + 120_000;
  let extendedForCrdownload = false;
  let stableFile: { fileName: string; filePath: string; size: number } | null = null;
  let lastSize = -1;
  let lastCandidate = "";
  while (Date.now() < deadline) {
    await onProgress?.();
    const entries = await readdir(account.browser.downloadDir);
    const added = entries.filter((entry) => !beforeFiles.has(entry));
    const hasTemp = added.some((entry) => entry.endsWith(".crdownload") || entry.endsWith(".tmp"));
    if (hasTemp && !extendedForCrdownload) {
      extendedForCrdownload = true;
      deadline = Math.max(deadline, Date.now() + 300_000);
    }
    const matchingXlsx = added.filter(
      (entry) => /\.xlsx$/i.test(entry) && entry.startsWith(reportPrefix) && !entries.includes(`${entry}.crdownload`),
    );
    if (matchingXlsx.length === 1 && !hasTemp) {
      const candidate = matchingXlsx[0]!;
      const filePath = path.join(account.browser.downloadDir, candidate);
      const info = await stat(filePath).catch(() => null);
      if (info && info.isFile() && info.size > 0) {
        if (candidate === lastCandidate && info.size === lastSize) {
          stableFile = { fileName: candidate, filePath, size: info.size };
          break;
        }
        lastCandidate = candidate;
        lastSize = info.size;
      }
    }
    await page.waitForTimeout(800);
  }
  if (!stableFile) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 下载文件未在限定时间内落盘或仍未完成");
  }
  const collectedAt = now().toISOString();
  const updated: JdSelfOperatedTaskManifest = {
    ...manifest,
    stage: "downloaded",
    downloadedFileName: stableFile.fileName,
    updatedAt: collectedAt,
  };
  await writeJsonAtomic(manifestPath, updated);
  return {
    filePath: stableFile.filePath,
    fileName: stableFile.fileName,
    fileSizeBytes: stableFile.size,
    collectedAt,
    manifest: updated,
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
    throw new Error("JD_SELF_OPERATED_IMPORT_FAILED: 导入后精确批次回查未找到对应批次");
  }
  const batch = items[0]!;
  if (
    batch.batchId !== batchId
    || batch.departmentId !== departmentId
    || batch.businessDate !== options.parsed.businessDate
    || batch.rowCount !== options.parsed.rows.length
    || batch.status !== status
  ) {
    throw new Error("JD_SELF_OPERATED_IMPORT_FAILED: 精确批次回查结果与导入回执不一致");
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

export async function runJdSelfOperatedExport(options: JdSelfOperatedExportOptions): Promise<JdSelfOperatedExportResult> {
  const root = path.resolve(options.root ?? defaultProjectRoot);
  const now = options.now ?? (() => new Date());
  const planDate = options.planDate ?? shanghaiIsoDay(now());
  const account = await getJdSelfOperatedAccount(options.accountKey, root);
  if (!account.enabled) {
    throw new Error(`JD_SELF_OPERATED_CONFIG_INVALID: 账号 ${account.accountKey} 未启用`);
  }
  const artifactDir = path.resolve(options.artifactDir ?? path.join(root, "outputs", "jd-self-operated-export"));
  await mkdir(artifactDir, { recursive: true });
  const manifestPath = manifestFilePath(artifactDir, account.accountKey, planDate);
  const interactiveLogin = options.interactiveLogin === true;
  const visibleRecovery = options.visibleRecovery !== false;
  const autoImport = options.autoImport !== false;
  const baseUrl = normalizeBaseUrl(options.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000");

  return withJdChromiumRunLock("jd-self-operated-export", async () => {
    let browser: Awaited<ReturnType<typeof connectPlaywrightBrowser>> | null = null;
    let ownsBrowser = false;
    let activePage: Page | null = null;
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
        throw new Error("JD_SELF_OPERATED_BROWSER_BUSY: 京东自营静默模式拒绝复用未受本次执行所有权控制的 Chromium 实例");
      }
      await waitForChrome(account.browser.debugPort);
      browser = await connectPlaywrightBrowser(account.browser.debugPort);
      const { page, client } = await connectPlaywrightJackyunTarget(browser, {
        ownedPage: ownsBrowser && !interactiveLogin ? await openOwnedJdPage(browser) : undefined,
        startUrl: JD_SELF_OPERATED_MY_REPORT_URL,
        workerName: "codex-jd-self-operated-worker",
        targetUrlPattern: /jdsz\.jd\.com/i,
      });
      activePage = page;
      if (!interactiveLogin) {
        await page.setViewportSize({ width: 1440, height: 900 }).catch(() => undefined);
      }

      await ensureJdStoreAuthenticatedSession(page, {
        storeKey: account.accountKey,
        shopName: account.accountName,
        loginMode: account.loginMode,
      });
      await client.send("Browser.setDownloadBehavior", {
        behavior: "allow",
        downloadPath: account.browser.downloadDir,
        eventsEnabled: true,
      }).catch(async () => client.send("Page.setDownloadBehavior", {
        behavior: "allow",
        downloadPath: account.browser.downloadDir,
      }));

      let manifest = await readJsonFileOr<JdSelfOperatedTaskManifest | null>(manifestPath, null);
      let taskReused = false;
      let sourceAsOf = "";
      if (manifest && manifest.stage !== "completed") {
        assertSelfOperatedTaskManifest(manifest, { ...account, planDate });
        taskReused = true;
        sourceAsOf = manifest.sourceAsOf ?? "";
      } else {
        if (!page.url().includes("my-report-temp.html")) {
          await page.goto(JD_SELF_OPERATED_MY_REPORT_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
        }
        await readAndAssertHeaderIdentity(page, account, true);
        const baselineRows = await waitForStableMyReportBaseline(page);
        const baselineFingerprints = baselineRows.map(buildMyReportRowFingerprint);
        const submitted = await configureReportAndSubmit(page, account, manifestPath, planDate, baselineFingerprints, now);
        manifest = submitted.manifest;
        sourceAsOf = submitted.sourceAsOf;
      }

      const downloaded = await waitForAndDownloadMyReportTask(
        page, account, manifest, manifestPath, now, options.onProgress,
      );
      const rawBytes = await readFile(downloaded.filePath);
      const rawFileSha256 = createHash("sha256").update(rawBytes).digest("hex");
      const parsed = parseJdSelfOperatedWorkbook(rawBytes, downloaded.fileName);
      validateSelfOperatedDownloadedWorkbook(parsed, account, planDate);

      let importReceipt: JdSelfOperatedImportReceipt | undefined;
      if (autoImport) {
        importReceipt = await importAndVerifyJdSelfOperatedFile({
          baseUrl,
          filePath: downloaded.filePath,
          fileName: downloaded.fileName,
          collectedAt: downloaded.collectedAt,
          parsed,
          rawBytes,
          rawFileSha256,
          request: options.request,
        });
      }

      await writeJsonAtomic(manifestPath, {
        ...downloaded.manifest,
        stage: "completed",
        rawFileSha256,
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
        rawFileSha256,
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
