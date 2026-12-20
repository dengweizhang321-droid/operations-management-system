import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { getJdSelfOperatedAccount, type JdSelfOperatedAccount } from "../lib/jd/self-operated-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";

export type JdVcReconciliationDoc = {
  docId: string;
  docCode: string;
  rootType: string;
  subType: string;
  purchaseNumber: string;
  bizDate: string;
  enteredAt: string;
  canSettleDate: string;
  settlementId: string;
  settlementState: string;
  confirmStatus: string;
  verifyStatus: string;
  channelName: string;
  departmentName: string;
  ouName: string;
  responsiblePerson: string;
  /** Signed amount in CNY cents; strictly preserves positive and negative signs. */
  amountCents: number;
};

export type JdVcReconciliationExportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  departmentId: string;
  rowCount: number;
  netAmountCents: number;
  listAmountCents: number | null;
  rangeStart: string;
  rangeEnd: string;
  rawFileSha256: string;
  filePath: string;
};

const PAYABLE_PAGE_URL = "https://vcnew.jd.com/finance/settleAccountsPayable";
const LIST_API = "https://vcf.jd.com/api/finance/expense/query/list";
const LIST_AMOUNT_API = "https://vcf.jd.com/api/finance/expense/query/listAmount";

const ALL_ROOT_EXPENSE_TYPES = [
  2, 6, 12, 22, 26, 27, 28, 31, 40, 41, 44, 45, 48, 55, 60, 70, 71, 80, 90, 100, 101,
  110, 120, 130, 131, 140, 141, 150, 160, 170, 180, 190, 200, 201, 202, 220, 222, 311,
  8075, 8076, 12224, 12225, 12049, 12043, 12230, 12240, 12250, 12260, 12270, 12290,
  161385, 12310, 12320, 162219, 162217, 162218,
];

function cleanText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

function shiftIsoDays(isoDate: string, deltaDays: number): string {
  const d = new Date(`${isoDate}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + deltaDays);
  return d.toISOString().slice(0, 10);
}

function formatShanghaiEpoch(value: unknown, dateOnly = false): string {
  if (typeof value === "number" && Number.isFinite(value) && value > 1_000_000_000_000) {
    const shifted = new Date(value + 8 * 3_600_000);
    const iso = shifted.toISOString();
    return dateOnly ? iso.slice(0, 10) : `${iso.slice(0, 10)} ${iso.slice(11, 19)}`;
  }
  const txt = cleanText(value);
  return dateOnly && txt.length >= 10 ? txt.slice(0, 10) : txt;
}

/**
 * Maps a raw VC `vcf.jd.com/api/finance/expense/query/list` document row.
 * Preserves exact signed amount (never takes abs) and preserves empty purchaseNumber as "".
 */
export function mapJdVcReconciliationRow(item: Record<string, unknown>): JdVcReconciliationDoc | null {
  const docId = cleanText(item.id ?? item.expenseId ?? item.code);
  if (!docId) return null;
  const rawAmt = typeof item.expenseAmount === "number"
    ? item.expenseAmount
    : Number(String(item.expenseAmountStr ?? item.expenseAmount ?? "0").replace(/,/g, "").trim());
  const amountCents = Number.isFinite(rawAmt) ? Math.round(rawAmt * 100) : 0;
  return {
    docId,
    docCode: cleanText(item.bizCode ?? item.code) || docId,
    rootType: cleanText(item.rootExpenseTypeName) || "未分类",
    subType: cleanText(item.expenseTypeName),
    purchaseNumber: cleanText(item.purchaseNumber),
    bizDate: formatShanghaiEpoch(item.bizTime, true),
    enteredAt: formatShanghaiEpoch(item.gmtCreate, false),
    canSettleDate: formatShanghaiEpoch(item.canSettleDate, true),
    settlementId: cleanText(item.settlementId ?? item.settlementNo),
    settlementState: cleanText(item.settlementBizStateName),
    confirmStatus: cleanText(item.confirmStatusName),
    verifyStatus: cleanText(item.invoiceVerifyStatusName),
    channelName: cleanText(item.channelName),
    departmentName: cleanText(item.departmentName),
    ouName: cleanText(item.ouName),
    responsiblePerson: cleanText(item.responsiblePersonName),
    amountCents,
  };
}

export async function runJdVcReconciliationExportAndImport(options: {
  root: string;
  accountKey: string;
  planDate: string;
  artifactDir: string;
  baseUrl: string;
  windowDays?: number;
  account?: JdSelfOperatedAccount;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
}): Promise<JdVcReconciliationExportResult> {
  const account = options.account ?? await getJdSelfOperatedAccount(options.accountKey, options.root);
  const fetcher = options.request ?? fetch;
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl);
  const windowDays = Math.min(365, Math.max(30, options.windowDays ?? 365));
  const rangeEnd = options.planDate;
  const rangeStart = shiftIsoDays(rangeEnd, -windowDays);

  const collected = await withJdChromiumRunLock("jd-vc-recon", async () => {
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
          await page.goto(PAYABLE_PAGE_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(4_000);
          if (/passport\.jd\.com|login\.jd\.com/i.test(page.url())) {
            throw new Error(`JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: VC 自营对账未登录 (${page.url()})`);
          }

          const baseQuery = {
            bizType: "4",
            bizTimeStart: `${rangeStart} 00:00:00`,
            bizTimeEnd: `${rangeEnd} 23:59:59`,
            rootExpenseTypeList: ALL_ROOT_EXPENSE_TYPES,
            settlementBizStateList: ["0", "1", "3", "6", "8"],
            invoiceVerifyStatusList: [-1],
            pageSize: 100,
            isNext: 1,
          };

          const commonHeaders = {
            accept: "application/json, text/plain, */*",
            "content-type": "application/json;charset=UTF-8",
            origin: "https://vcnew.jd.com",
            referer: PAYABLE_PAGE_URL,
          };

          let listAmountCents: number | null = null;
          const amountResp = await page.request.post(LIST_AMOUNT_API, {
            headers: commonHeaders,
            data: [baseQuery],
            timeout: 30_000,
          });
          if (amountResp.ok()) {
            const amountJson = (await amountResp.json().catch(() => null)) as { data?: { data?: number } } | null;
            if (typeof amountJson?.data?.data === "number" && Number.isFinite(amountJson.data.data)) {
              listAmountCents = Math.round(amountJson.data.data * 100);
            }
          }

          const byId = new Map<string, JdVcReconciliationDoc>();
          let lastId: string | undefined;
          for (let pageNo = 0; pageNo < 200; pageNo++) {
            if (options.onProgress) await options.onProgress();
            const reqBody = lastId ? [{ ...baseQuery, lastId }] : [baseQuery];
            const listResp = await page.request.post(LIST_API, {
              headers: commonHeaders,
              data: reqBody,
              timeout: 30_000,
            });
            if (!listResp.ok()) {
              throw new Error(`JD_VC_RECON_LIST_HTTP_${listResp.status()}_P${pageNo + 1}`);
            }
            const listJson = (await listResp.json()) as {
              success?: boolean;
              data?: { isHasNext?: number; list?: Array<Record<string, unknown>> };
            };
            const items = Array.isArray(listJson?.data?.list) ? listJson.data.list : [];
            if (items.length === 0) break;
            let nextLastId = "";
            for (const item of items) {
              const mapped = mapJdVcReconciliationRow(item);
              if (mapped) {
                byId.set(mapped.docId, mapped);
                nextLastId = mapped.docId;
              }
            }
            if (listJson?.data?.isHasNext !== 1 || !nextLastId || nextLastId === lastId) break;
            lastId = nextLastId;
          }

          return { rows: [...byId.values()], listAmountCents };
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

  if (collected.rows.length === 0) {
    throw new Error("JD_VC_RECON_EMPTY_ROWS: 未查询到自营对账单据记录");
  }

  await mkdir(options.artifactDir, { recursive: true });
  const fileName = `vc-reconciliation-${account.supplierCode}-${rangeStart}_${rangeEnd}.json`;
  const filePath = path.join(options.artifactDir, fileName);
  const rawBytes = Buffer.from(JSON.stringify({ rangeStart, rangeEnd, listAmountCents: collected.listAmountCents, rows: collected.rows }), "utf8");
  await writeFile(filePath, rawBytes);
  const rawFileHash = createHash("sha256").update(rawBytes).digest("hex");

  const importResp = await fetcher(`${baseUrl}/api/inventory/jd-self-operated`, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(120_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl },
    body: JSON.stringify({
      operation: "import_reconciliation",
      supplierCode: account.supplierCode,
      supplierName: account.supplierName,
      rangeStart,
      rangeEnd,
      fileName,
      rawFileHash,
      listAmountCents: collected.listAmountCents,
      collectedAt: new Date().toISOString(),
      rows: collected.rows,
    }),
  });
  const importPayload = (await importResp.json().catch(() => null)) as {
    success?: boolean;
    data?: Record<string, unknown>;
    error?: string;
  } | null;
  if (!importResp.ok || importPayload?.success !== true || !importPayload.data) {
    throw new Error(`JD_VC_RECON_IMPORT_FAILED: HTTP ${importResp.status} ${importPayload?.error ?? "导入失败"}`);
  }

  return {
    status: importPayload.data.status === "duplicate" ? "duplicate" : "imported",
    batchId: cleanText(importPayload.data.batchId),
    departmentId: cleanText(importPayload.data.departmentId),
    rowCount: Number(importPayload.data.rowCount ?? collected.rows.length),
    netAmountCents: Number(importPayload.data.netAmountCents ?? 0),
    listAmountCents: collected.listAmountCents,
    rangeStart,
    rangeEnd,
    rawFileSha256: rawFileHash,
    filePath,
  };
}
