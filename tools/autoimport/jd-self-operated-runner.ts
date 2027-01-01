import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import * as XLSX from "xlsx";
import { isJdChromiumRunLockBusyError, withJdChromiumRunLock } from "../../lib/jd/chromium-run-lock";
import { isJdInteractiveBrowserFailure } from "../../lib/jd/browser-mode";
import { openOwnedJdPage } from "../../lib/jd/owned-page";
import { getJdSelfOperatedAccount } from "../../lib/jd/self-operated-registry";
import { closeChromeBrowser, launchDedicatedChrome } from "../../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "../jd-n8n-pipeline";
import { runJdSelfOperatedExport, type JdSelfOperatedExportOptions, type JdSelfOperatedExportResult } from "../jd-self-operated-export";
import { runJdVcPurchaseExportAndImport } from "../jd-vc-purchase-export";
import { runJdVcReconciliationExportAndImport } from "../jd-vc-reconciliation-export";
import { readJdszB2bCoverage, runJdszB2bExportAndImport } from "../jdsz-b2b-export";
import { jdLoginGateReason } from "../jd-saved-login";
import { failureCode } from "./failure-reason";
import { withNeedsHumanAlert } from "./needs-human-alert";

export const jdSelfOperatedAutoimportRoute = "/jd-self-operated/autoimport-run";
export const jdSelfOperatedAutoimportTaskHeader = "x-teruisi-jd-self-operated-task";

export const jdSelfOperatedSources = [
  "supply_chain_inventory",
  "purchase_orders",
  "reconciliation",
  "enterprise_sales",
  "vc_product_master",
] as const;
export type JdSelfOperatedSource = (typeof jdSelfOperatedSources)[number];
export const JD_VC_PRODUCT_MASTER_URL = "https://wares-jdm.jd.com/ware/wareList?businessModel=1&activeTab=AllWare";

export function jdSelfOperatedHelperRequestError(
  stage: string,
  busy: boolean,
  route: string,
  executionId: string | null,
  owner: string | null,
) {
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return { error: "missing_or_invalid_execution_id" };
  if (!owner) return { error: "execution_not_claimed" };
  if (owner !== executionId) return { error: "execution_mismatch" };
  if (busy) return { error: "pipeline_busy" };
  if (route === jdSelfOperatedAutoimportRoute && stage === "ready") return null;
  return { error: "jd_self_operated_stage_mismatch" };
}

export type JdSelfOperatedAutoimportTask = {
  logicalRunId: string;
  attemptId: string;
  ruleKey: string;
  chain: "jd_self_operated";
  accountKey: string;
  browserGroup: string;
  planDate: string;
  sources: JdSelfOperatedSource[];
  completedSources: JdSelfOperatedSource[];
};

export type JdSelfOperatedReportEvent =
  | {
    kind: "source";
    source: JdSelfOperatedSource;
    status: "imported" | "duplicate" | "failed";
    stage: string;
    errorClass?: string;
    batchId?: string;
    rowCount?: number;
    rawFileSha256?: string;
  }
  | {
    kind: "final";
    outcome: "finished" | "failed" | "needs_human";
    errorClass?: string;
    verify?: unknown;
  }
  | {
    kind: "abandon";
    reason: "lock_busy";
  };

class Superseded extends Error {}

function isValidSourceList(value: unknown): value is JdSelfOperatedSource[] {
  if (!Array.isArray(value) || value.length > jdSelfOperatedSources.length) return false;
  const seen = new Set<string>();
  for (const item of value) {
    if (typeof item !== "string" || !jdSelfOperatedSources.includes(item as JdSelfOperatedSource) || seen.has(item)) {
      return false;
    }
    seen.add(item);
  }
  return true;
}

export function parseJdSelfOperatedTaskHeader(header: unknown, executionId: string): JdSelfOperatedAutoimportTask | null {
  if (typeof header !== "string" || !header.trim()) return null;
  let task: Record<string, unknown>;
  try {
    task = JSON.parse(Buffer.from(header, "base64url").toString("utf8")) as Record<string, unknown>;
  } catch {
    return null;
  }
  if (
    !task
    || typeof task !== "object"
    || task.chain !== "jd_self_operated"
    || typeof task.ruleKey !== "string" || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(task.ruleKey)
    || typeof task.accountKey !== "string" || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(task.accountKey)
    || typeof task.browserGroup !== "string" || !/^[a-z][a-z0-9_-]{0,63}$/.test(task.browserGroup)
    || typeof task.planDate !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(task.planDate)
    || typeof task.logicalRunId !== "string" || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId)
    || typeof task.attemptId !== "string" || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.attemptId)
    || !isValidSourceList(task.sources)
    || task.sources.length === 0
    || (task.completedSources !== undefined && !isValidSourceList(task.completedSources))
    || executionId !== `autoimport-${task.logicalRunId}-${task.attemptId}`
  ) {
    return null;
  }
  const completedSources = (task.completedSources ?? []) as JdSelfOperatedSource[];
  if (completedSources.some((src) => (task.sources as JdSelfOperatedSource[]).includes(src))) {
    return null;
  }
  return {
    logicalRunId: task.logicalRunId,
    attemptId: task.attemptId,
    ruleKey: task.ruleKey,
    chain: "jd_self_operated",
    accountKey: task.accountKey,
    browserGroup: task.browserGroup,
    planDate: task.planDate,
    sources: task.sources,
    completedSources,
  };
}

/** Which source failures stop the whole attempt for a person.
 *
 * Login-gate failures (`jdLoginGateReason`) need a person only when the reason is
 * `challenge_present`, `credential_rejected`, `temporarily_locked` or
 * `post_submit_unconfirmed`. The last one means the password was already
 * submitted: JD rules have no daily retry limit, so retrying would submit it
 * again every hour. `surface_pending`/`session_absent`/`login_form_missing`/
 * `login_control_unusable` are ordinary, retryable timing/contract issues (a
 * page that never rendered raises them too). Same list as
 * jd-customer-service-runner's `sessionNeedsHuman`.
 *
 * A login-gate failure is decided by its reason alone and returns before the
 * message checks: several of the retryable messages say 尚未登录/请…登录, which
 * `isJdInteractiveBrowserFailure` would read as needing a person. That text
 * fallback, and the explicit `JD_SELF_OPERATED_LOGIN_MANUAL_ACTION` code the
 * VC/B2B collectors throw on a login redirect, still apply to plain errors. */
export function classifyJdSelfOperatedError(error: unknown): { needsHuman: boolean; errorClass: string } {
  const loginReason = jdLoginGateReason(error);
  if (loginReason === "credential_rejected") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED" };
  }
  if (loginReason === "temporarily_locked") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_LOCKED" };
  }
  if (loginReason === "post_submit_unconfirmed") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_SUBMISSION_UNKNOWN" };
  }
  if (loginReason === "challenge_present") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION" };
  }
  if (loginReason) {
    return { needsHuman: false, errorClass: failureCode("JD_SELF_OPERATED", "RUN", error) };
  }
  const message = error instanceof Error ? error.message : String(error);
  if (/JD_SELF_OPERATED_LOGIN_MANUAL_ACTION/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_MANUAL_ACTION" };
  }
  if (/JD_SELF_OPERATED_IDENTITY_MISMATCH|JD_SELF_OPERATED_DOWNLOAD_SUPPLIER_MISMATCH/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_IDENTITY_MISMATCH" };
  }
  if (/JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH" };
  }
  if (/JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR" };
  }
  if (isJdInteractiveBrowserFailure(error)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_MANUAL_ACTION" };
  }
  return { needsHuman: false, errorClass: failureCode("JD_SELF_OPERATED", "RUN", error) };
}

export type JdVcProductMasterRow = {
  spuId: string;
  skuId: string;
  granularity: "sku" | "spu";
  productName: string;
  brand: string;
  category: string;
  salesman: string;
  status: string;
  imageUrl: string;
  skuCount: number;
  priceCents: number;
};

export type JdVcProductMasterExportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  departmentId: string;
  rowCount: number;
  spuCount: number;
  snapshotDate: string;
  rawFileSha256: string;
  filePath: string;
};

function cleanVcText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

function normalizeVcImageUrl(raw: unknown): string {
  const text = cleanVcText(raw);
  if (!text) return "";
  if (/^https?:\/\//i.test(text)) return text;
  if (text.startsWith("//")) return `https:${text}`;
  const trimmed = text.replace(/^\/+/, "");
  return `https://img10.360buyimg.com/n1/${trimmed}`;
}

export function mapJdVcWareProductRow(item: Record<string, unknown>): JdVcProductMasterRow | null {
  const spuId = cleanVcText(item.productId ?? item.wareId ?? item.spuId);
  if (!spuId) return null;
  const skuId = cleanVcText(item.skuId ?? item.wareSkuId);
  const brandVo = (item.brandVO && typeof item.brandVO === "object" ? item.brandVO : {}) as Record<string, unknown>;
  const shopCategories = Array.isArray(item.shopCategoryPath)
    ? item.shopCategoryPath.map((v) => cleanVcText(v)).filter(Boolean)
    : [];
  const rawPrice = Number(String(item.jdPrice ?? item.marketPrice ?? item.price ?? "0").replace(/[¥￥,\s]/g, "").trim());
  const priceCents = Number.isFinite(rawPrice) ? Math.round(rawPrice * 100) : 0;
  const skuCountRaw = Number(item.skuNum ?? item.skuCount ?? 1);
  const skuCount = Number.isFinite(skuCountRaw) && skuCountRaw >= 0 ? Math.round(skuCountRaw) : 1;
  return {
    spuId,
    skuId,
    granularity: skuId ? "sku" : "spu",
    productName: cleanVcText(item.productName ?? item.wareName ?? item.title),
    brand: cleanVcText(brandVo.brandName ?? item.brandName),
    category: shopCategories.join(" / ") || cleanVcText(item.categoryName ?? item.cid3Name),
    salesman: cleanVcText(item.salerName ?? item.purchaser ?? item.salesman),
    status: cleanVcText(item.wareStatusName ?? item.productStateName ?? item.productState) || "在售",
    imageUrl: normalizeVcImageUrl(item.logo ?? item.mainPic ?? item.imageUrl),
    skuCount,
    priceCents,
  };
}

/** Expands a VC wareList entry into child SKU rows when nested `skus`/`skuList`/`wareSkus`/`skuVOList`
 * are present; falls back to an explicit `granularity: "spu"` row preserving `spuId` when only SPU-level. */
export function expandJdVcWareProductRows(item: Record<string, unknown>): JdVcProductMasterRow[] {
  const base = mapJdVcWareProductRow(item);
  if (!base) return [];
  const rawChildList = [item.skus, item.skuList, item.wareSkus, item.skuVOList].find((v) => Array.isArray(v) && v.length > 0);
  if (!Array.isArray(rawChildList)) {
    return [base];
  }
  const seenSkus = new Set<string>();
  const expanded: JdVcProductMasterRow[] = [];
  for (const childRaw of rawChildList) {
    if (!childRaw || typeof childRaw !== "object" || Array.isArray(childRaw)) continue;
    const child = childRaw as Record<string, unknown>;
    const childSkuId = cleanVcText(child.skuId ?? child.wareSkuId ?? child.sku ?? child.id);
    if (!childSkuId || seenSkus.has(childSkuId)) continue;
    seenSkus.add(childSkuId);
    const childPriceRaw = child.jdPrice ?? child.marketPrice ?? child.price;
    const parsedChildPrice = childPriceRaw !== undefined && childPriceRaw !== null && String(childPriceRaw).trim() !== ""
      ? Number(String(childPriceRaw).replace(/[¥￥,\s]/g, "").trim())
      : Number.NaN;
    const priceCents = Number.isFinite(parsedChildPrice) ? Math.round(parsedChildPrice * 100) : base.priceCents;
    const childName = cleanVcText(child.skuName ?? child.productName ?? child.wareName ?? child.title) || base.productName;
    const childStatus = cleanVcText(child.skuStatusName ?? child.wareStatusName ?? child.statusName ?? child.productStateName) || base.status;
    const childImg = normalizeVcImageUrl(child.logo ?? child.mainPic ?? child.imageUrl ?? child.imgUrl) || base.imageUrl;
    expanded.push({
      ...base,
      skuId: childSkuId,
      granularity: "sku",
      productName: childName,
      status: childStatus,
      imageUrl: childImg,
      priceCents,
    });
  }
  if (expanded.length === 0) {
    return [base];
  }
  const effectiveSkuCount = Math.max(base.skuCount, expanded.length);
  return expanded.map((r) => ({ ...r, skuCount: effectiveSkuCount }));
}

export async function runJdVcProductMasterExportAndImport(options: {
  root: string;
  accountKey: string;
  planDate: string;
  artifactDir: string;
  baseUrl: string;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
}): Promise<JdVcProductMasterExportResult> {
  const account = await getJdSelfOperatedAccount(options.accountKey, options.root);
  const fetcher = options.request ?? fetch;
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl);

  const rows = await withJdChromiumRunLock("jd-vc-product-master", async () => {
    const launched = await launchDedicatedChrome({
      executablePath: account.browser.executablePath,
      profileDirectory: account.browser.userDataDir || account.browser.profileDir,
      profileName: account.browser.profileName,
      port: account.browser.debugPort,
      headless: true,
      startUrl: "about:blank",
    });
    if (!launched) {
      throw new Error(`JD_CHROME_PORT_BUSY: 端口 ${account.browser.debugPort} 已被占用`);
    }
    try {
      const browser = await connectPlaywrightBrowser(account.browser.debugPort);
      try {
        const page = await openOwnedJdPage(browser);
        try {
          const collected = new Map<string, JdVcProductMasterRow>();
          const collectedSpus = new Set<string>();
          let totalCount = 0;
          let responseCounter = 0;
          const capture = async (res: { url: () => string; json: () => Promise<unknown> }) => {
            if (!/queryValidProductList/i.test(res.url())) return;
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
                  for (const mapped of expandJdVcWareProductRows(item)) {
                    collectedSpus.add(mapped.spuId);
                    const rowIdentity = `${mapped.spuId}::${mapped.skuId}`;
                    if (!collected.has(rowIdentity)) {
                      collected.set(rowIdentity, mapped);
                    }
                  }
                }
                responseCounter += 1;
              }
            } catch {
              /* ignore non-JSON */
            }
          };

          page.on("response", capture);
          await page.setViewportSize({ width: 1440, height: 1000 });
          await page.goto(JD_VC_PRODUCT_MASTER_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          for (let waitTick = 0; waitTick < 60; waitTick += 1) {
            if (responseCounter > 0) break;
            if (/passport\.jd\.com|login\.jd\.com/i.test(page.url())) break;
            await page.waitForTimeout(500);
          }
          if (/passport\.jd\.com|login\.jd\.com/i.test(page.url())) {
            throw new Error(`JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: VC 商品列表未登录 (${page.url()})`);
          }

          for (let step = 0; step < 60; step += 1) {
            if (options.onProgress) await options.onProgress();
            if (totalCount > 0 && collectedSpus.size >= totalCount) break;
            const nextBtn = page.locator("button.btn-next:not([disabled])").first();
            if ((await nextBtn.count()) === 0) break;
            const prev = responseCounter;
            await nextBtn.click().catch(() => undefined);
            for (let tick = 0; tick < 30; tick += 1) {
              if (responseCounter > prev) break;
              await page.waitForTimeout(200);
            }
            if (responseCounter === prev) break;
            await page.waitForTimeout(250);
          }
          page.off("response", capture);
          if (collected.size === 0) {
            throw new Error("JD_SELF_OPERATED_VC_MASTER_EMPTY: 未获取到 VC 自营商品主数据");
          }
          return [...collected.values()];
        } finally {
          await page.close().catch(() => undefined);
        }
      } finally {
        await browser.close().catch(() => undefined);
      }
    } finally {
      await closeChromeBrowser(account.browser.debugPort).catch(() => undefined);
    }
  });

  await mkdir(account.browser.downloadDir, { recursive: true });
  await mkdir(options.artifactDir, { recursive: true });
  const wb = XLSX.utils.book_new();
  const sheet = XLSX.utils.aoa_to_sheet([
    ["SPU编码", "SKU编码", "粒度", "商品名称", "品牌", "类目", "采销员", "状态", "SKU数", "价格(元)", "主图"],
    ...rows.map((r) => [
      r.spuId,
      r.skuId,
      r.granularity,
      r.productName,
      r.brand,
      r.category,
      r.salesman,
      r.status,
      r.skuCount,
      (r.priceCents / 100).toFixed(2),
      r.imageUrl,
    ]),
  ]);
  XLSX.utils.book_append_sheet(wb, sheet, "VC商品主数据");
  const fileName = `vc-product-master-${account.supplierCode}-${options.planDate}.xlsx`;
  const filePath = path.join(account.browser.downloadDir, fileName);
  const bytes = new Uint8Array(XLSX.write(wb, { type: "buffer", bookType: "xlsx" }));
  await writeFile(filePath, bytes);
  const rawFileHash = createHash("sha256").update(bytes).digest("hex");

  const importResponse = await fetcher(`${baseUrl}/api/inventory/jd-self-operated`, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(60_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl },
    body: JSON.stringify({
      operation: "import_product_master",
      supplierCode: account.supplierCode,
      supplierName: account.supplierName,
      snapshotDate: options.planDate,
      fileName,
      rawFileHash,
      rows,
    }),
  });
  const importJson = (await importResponse.json().catch(() => null)) as {
    success?: boolean;
    error?: string;
    data?: {
      batchId?: string;
      departmentId?: string;
      status?: "imported" | "duplicate";
      rowCount?: number;
      spuCount?: number;
      snapshotDate?: string;
    };
  } | null;
  if (!importResponse.ok || !importJson?.success || !importJson.data?.batchId) {
    throw new Error(importJson?.error ?? `JD_VC_PRODUCT_MASTER_IMPORT_FAILED_${importResponse.status}`);
  }
  return {
    status: importJson.data.status === "duplicate" ? "duplicate" : "imported",
    batchId: importJson.data.batchId,
    departmentId: importJson.data.departmentId ?? `jd-selfop-${account.supplierCode}`,
    rowCount: importJson.data.rowCount ?? rows.length,
    spuCount: importJson.data.spuCount ?? new Set(rows.map((r) => r.spuId)).size,
    snapshotDate: importJson.data.snapshotDate ?? options.planDate,
    rawFileSha256: rawFileHash,
    filePath,
  };
}

export type JdSelfOperatedRunnerDependencies = {
  baseUrl?: string;
  request?: typeof fetch;
  exporter?: (options: JdSelfOperatedExportOptions) => Promise<JdSelfOperatedExportResult>;
  purchaseExporter?: typeof runJdVcPurchaseExportAndImport;
  reconciliationExporter?: typeof runJdVcReconciliationExportAndImport;
  b2bExporter?: typeof runJdszB2bExportAndImport;
  b2bCoverageReader?: typeof readJdszB2bCoverage;
  vcProductMasterExporter?: typeof runJdVcProductMasterExportAndImport;
  reportOverride?: (event: JdSelfOperatedReportEvent) => Promise<void>;
  heartbeatOverride?: () => Promise<void>;
};

function previousIsoDay(isoDate: string, deltaDays = 1): string {
  const d = new Date(`${isoDate}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - deltaDays);
  return d.toISOString().slice(0, 10);
}

export async function runJdSelfOperatedAutoimportTask(
  header: unknown,
  root: string,
  executionId: string,
  deps: JdSelfOperatedRunnerDependencies = {},
) {
  const task = parseJdSelfOperatedTaskHeader(header, executionId);
  if (!task) throw new Error("INVALID_JD_SELF_OPERATED_TASK");

  const identity = { logicalRunId: task.logicalRunId, attemptId: task.attemptId };
  const baseUrl = (deps.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000").replace(/\/$/, "");
  const fetcher = deps.request ?? fetch;

  async function post(endpoint: "heartbeat" | "report", event?: JdSelfOperatedReportEvent) {
    const response = await fetcher(`${baseUrl}/api/workflow/autoimport/${endpoint}`, {
      method: "POST",
      redirect: "manual",
      signal: AbortSignal.timeout(30_000),
      headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl },
      body: JSON.stringify({ ...identity, ...event }),
    });
    if (response.status === 409) {
      const body = await response.json().catch(() => null) as { upstreamCode?: unknown } | null;
      if (body?.upstreamCode === "attempt_not_current") throw new Superseded();
    }
    if (!response.ok) throw new Error(`JD_SELF_OPERATED_QUEUE_CALL_FAILED_${response.status}`);
  }

  const heartbeat = deps.heartbeatOverride ?? (() => post("heartbeat"));
  const baseReport = deps.reportOverride ?? ((event: JdSelfOperatedReportEvent) => post("report", event));
  const report = deps.reportOverride
    ? baseReport
    : withNeedsHumanAlert<JdSelfOperatedReportEvent>(task, baseReport, {});

  try {
    await heartbeat();
    const artifactDir = path.join(root, "outputs", "autoimport", "jd-self-operated", task.logicalRunId);
    let anySucceeded = false;
    let anyRealProgress = false;
    let firstErrorClass: string | undefined;
    let needsHumanErrorClass: string | undefined;
    const verifySummary: Record<string, unknown> = {};
    let primaryBatchId = "";
    let primaryBusinessDate = task.planDate;

    for (const source of task.sources) {
      if (needsHumanErrorClass) {
        await report({
          kind: "source",
          source,
          status: "failed",
          stage: "skipped_needs_human",
          errorClass: needsHumanErrorClass,
        });
        continue;
      }

      try {
        if (source === "supply_chain_inventory") {
          const result = await (deps.exporter ?? runJdSelfOperatedExport)({
            root,
            accountKey: task.accountKey,
            planDate: task.planDate,
            artifactDir,
            baseUrl,
            autoImport: true,
            interactiveLogin: false,
            visibleRecovery: false,
            request: deps.request,
            onProgress: heartbeat,
          });
          if (!result.verified || !result.importReceipt) {
            const errorClass = "JD_SELF_OPERATED_RUN_IMPORT_FAILED";
            firstErrorClass ??= errorClass;
            await report({ kind: "source", source, status: "failed", stage: "verify", errorClass });
            continue;
          }
          anySucceeded = true;
          anyRealProgress = true;
          primaryBatchId = result.importReceipt.batchId;
          primaryBusinessDate = result.businessDate;
          verifySummary[source] = {
            batchId: result.importReceipt.batchId,
            businessDate: result.businessDate,
            granularity: result.granularity,
            rowCount: result.rowCount,
            warehouseCount: result.warehouseCount,
            nationalMismatches: result.nationalMismatches,
          };
          await report({
            kind: "source",
            source,
            status: result.importReceipt.status,
            stage: "verified",
            batchId: result.importReceipt.batchId,
            rowCount: result.importReceipt.rowCount,
            rawFileSha256: result.rawFileSha256,
          });
        } else if (source === "purchase_orders") {
          const result = await (deps.purchaseExporter ?? runJdVcPurchaseExportAndImport)({
            root,
            accountKey: task.accountKey,
            planDate: task.planDate,
            artifactDir: path.join(artifactDir, "purchase-orders"),
            baseUrl,
            request: deps.request,
            onProgress: heartbeat,
          });
          anySucceeded = true;
          anyRealProgress = true;
          verifySummary[source] = {
            batchId: result.batchId,
            rowCount: result.rowCount,
            poCount: result.poCount,
            rangeStart: result.rangeStart,
            rangeEnd: result.rangeEnd,
          };
          await report({
            kind: "source",
            source,
            status: result.status,
            stage: "verified",
            batchId: result.batchId,
            rowCount: result.rowCount,
            rawFileSha256: result.rawFileSha256,
          });
        } else if (source === "reconciliation") {
          const result = await (deps.reconciliationExporter ?? runJdVcReconciliationExportAndImport)({
            root,
            accountKey: task.accountKey,
            planDate: task.planDate,
            artifactDir: path.join(artifactDir, "reconciliation"),
            baseUrl,
            request: deps.request,
            onProgress: heartbeat,
          });
          anySucceeded = true;
          anyRealProgress = true;
          verifySummary[source] = {
            batchId: result.batchId,
            rowCount: result.rowCount,
            netAmountCents: result.netAmountCents,
            listAmountCents: result.listAmountCents,
            rangeStart: result.rangeStart,
            rangeEnd: result.rangeEnd,
          };
          await report({
            kind: "source",
            source,
            status: result.status,
            stage: "verified",
            batchId: result.batchId,
            rowCount: result.rowCount,
            rawFileSha256: result.rawFileSha256,
          });
        } else if (source === "enterprise_sales") {
          const account = await getJdSelfOperatedAccount(task.accountKey, root);
          const yesterday = previousIsoDay(task.planDate, 1);
          const startDate = previousIsoDay(yesterday, 6);
          const coverage = await (deps.b2bCoverageReader ?? readJdszB2bCoverage)({
            baseUrl,
            startDate,
            endDate: yesterday,
            request: deps.request,
          }).catch(() => ({ coveredDates: [] as string[], missingDates: [yesterday] }));
          const missing = coverage.missingDates;
          if (missing.length === 0) {
            anySucceeded = true;
            verifySummary[source] = { status: "no_gap", endDate: yesterday };
            await report({ kind: "source", source, status: "duplicate", stage: "no_gap", rowCount: 0 });
            continue;
          }
          const result = await (deps.b2bExporter ?? runJdszB2bExportAndImport)({
            account,
            startDate: missing[0]!,
            endDate: missing[missing.length - 1]!,
            baseUrl,
            artifactDir: path.join(artifactDir, "b2b"),
            request: deps.request,
            onProgress: heartbeat,
          });
          anySucceeded = true;
          anyRealProgress = true;
          verifySummary[source] = {
            batchId: result.batchId,
            shopName: result.shopName,
            rowCount: result.rowCount,
            coveredDates: result.coveredDates,
          };
          await report({
            kind: "source",
            source,
            status: result.status === "imported" ? "imported" : "duplicate",
            stage: result.status === "empty" ? "empty_window" : "verified",
            ...(result.batchId ? { batchId: result.batchId } : {}),
            rowCount: result.rowCount,
            ...(result.rawFileSha256 ? { rawFileSha256: result.rawFileSha256 } : {}),
          });
        } else if (source === "vc_product_master") {
          const result = await (deps.vcProductMasterExporter ?? runJdVcProductMasterExportAndImport)({
            root,
            accountKey: task.accountKey,
            planDate: task.planDate,
            artifactDir: path.join(artifactDir, "vc-product-master"),
            baseUrl,
            request: deps.request,
            onProgress: heartbeat,
          });
          anySucceeded = true;
          anyRealProgress = true;
          verifySummary[source] = {
            batchId: result.batchId,
            rowCount: result.rowCount,
            spuCount: result.spuCount,
            snapshotDate: result.snapshotDate,
          };
          await report({
            kind: "source",
            source,
            status: result.status,
            stage: "verified",
            batchId: result.batchId,
            rowCount: result.rowCount,
            rawFileSha256: result.rawFileSha256,
          });
        }
      } catch (error) {
        if (error instanceof Superseded) throw error;
        if (isJdChromiumRunLockBusyError(error) && !anyRealProgress) {
          await report({ kind: "abandon", reason: "lock_busy" });
          return { outcome: "abandoned" as const, reason: "lock_busy" as const };
        }
        const classified = classifyJdSelfOperatedError(error);
        firstErrorClass ??= classified.errorClass;
        if (classified.needsHuman) needsHumanErrorClass = classified.errorClass;
        await report({
          kind: "source",
          source,
          status: "failed",
          stage: "export_or_import",
          errorClass: classified.errorClass,
        });
      }
    }

    const finalOutcome = needsHumanErrorClass
      ? ("needs_human" as const)
      : firstErrorClass === undefined
        ? ("finished" as const)
        : anySucceeded
          ? ("finished" as const)
          : ("failed" as const);
    const finalErrorClass = needsHumanErrorClass ?? firstErrorClass;
    await report({
      kind: "final",
      outcome: finalOutcome,
      ...(finalErrorClass ? { errorClass: finalErrorClass } : {}),
      ...(Object.keys(verifySummary).length > 0 ? { verify: verifySummary } : {}),
    });
    return {
      outcome: finalOutcome,
      ...(finalErrorClass ? { errorClass: finalErrorClass } : {}),
      ...(primaryBatchId ? { batchId: primaryBatchId, businessDate: primaryBusinessDate } : {}),
    };
  } catch (error) {
    if (error instanceof Superseded) return { outcome: "abandoned_attempt_not_current" as const };
    throw error;
  }
}
