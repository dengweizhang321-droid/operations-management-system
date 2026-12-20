import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import * as XLSX from "xlsx";

import { getJdSelfOperatedAccount, type JdSelfOperatedAccount } from "../lib/jd/self-operated-registry";
import { withJdChromiumRunLock } from "../lib/jd/chromium-run-lock";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { closeChromeBrowser, launchDedicatedChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { normalizeJdLocalBaseUrl } from "./jd-n8n-pipeline";

export type JdVcPurchaseOrderLine = {
  poId: string;
  skuId: string;
  skuName: string;
  vendorSkuId: string;
  model: string;
  orderStatus: string;
  dcName: string;
  storeName: string;
  channelName: string;
  purchaser: string;
  orderTime: string;
  inStoreTime: string;
  reserveTime: string;
  originalQty: number;
  purchaseQty: number;
  receivedQty: number;
  unitPriceCents: number;
  purchaseAmountCents: number;
  receivedAmountCents: number;
  remark: string;
};

export type JdVcPurchaseExportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  departmentId: string;
  rowCount: number;
  poCount: number;
  rangeStart: string;
  rangeEnd: string;
  rawFileSha256: string;
  filePath: string;
};

const PO_MANAGE_URL = "https://procurement.jd.com/po/PoManage";
const TASK_CENTER_URL = "https://shop-portal-module.jd.com/task-center";
const GET_FIELDS_API = "https://procurement.jd.com/api/procurement/export/getExportFields";
const SAVE_CUSTOM_API = "https://procurement.jd.com/api/procurement/poCommon/saveCustomAction";
const DYNAMIC_EXPORT_API = "https://procurement.jd.com/api/procurement/export/dynamicFieldExport";
const TASK_LIST_API = "https://sff.jd.com/api?v=1.0&appId=AO8CEKIMH3PZ9IHCVLSU&api=dsm.delphi.task.ITaskViewVendorJsfService.getTaskList";

function cleanText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value).trim();
}

function intVal(value: unknown): number {
  const n = Number(String(value ?? "").replace(/,/g, "").trim());
  return Number.isFinite(n) ? Math.round(n) : 0;
}

function moneyCents(value: unknown): number {
  const n = Number(String(value ?? "").replace(/[¥￥,\s]/g, "").trim());
  return Number.isFinite(n) ? Math.round(n * 100) : 0;
}

function shiftIsoDays(isoDate: string, deltaDays: number): string {
  const d = new Date(`${isoDate}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + deltaDays);
  return d.toISOString().slice(0, 10);
}

function formatCellTime(value: unknown): string {
  if (typeof value === "number" && Number.isFinite(value) && value > 20_000 && value < 80_000) {
    // Excel serial date
    const ms = Math.round((value - 25569) * 86_400_000);
    const iso = new Date(ms).toISOString();
    return `${iso.slice(0, 10)} ${iso.slice(11, 19)}`;
  }
  const raw = cleanText(value);
  if (raw.length <= 40) return raw;
  // Multi-booking reserve times are comma-separated; keep deduplicated latest timestamp within 40 chars.
  const parts = [...new Set(raw.split(",").map((s) => s.trim()).filter(Boolean))];
  if (parts.length > 0) {
    const joined = parts.join(", ");
    if (joined.length <= 40) return joined;
    return parts[parts.length - 1]!.slice(0, 40);
  }
  return raw.slice(0, 40);
}

/**
 * Parses VC 《采购订单明细导出（非图书）》 XLSX strictly at (采购单号, 商品编号) granularity.
 * Never collapses multiple SKUs belonging to the same purchase order.
 */
export function parseJdVcPurchaseWorkbook(bytes: Uint8Array): JdVcPurchaseOrderLine[] {
  const wb = XLSX.read(bytes, { type: "array", raw: true });
  const sheetName = wb.SheetNames[0];
  if (!sheetName) throw new Error("JD_VC_PO_EMPTY_WORKBOOK: 导出文件不包含工作表");
  const ws = wb.Sheets[sheetName]!;
  const matrix = XLSX.utils.sheet_to_json<unknown[]>(ws, { header: 1, defval: "" });
  if (matrix.length < 2) throw new Error("JD_VC_PO_EMPTY_ROWS: 采购订单明细导出为空");

  let headerIndex = -1;
  for (let i = 0; i < Math.min(matrix.length, 10); i++) {
    const row = (matrix[i] ?? []).map((cell) => cleanText(cell));
    if (row.includes("采购单号") && (row.includes("商品编号") || row.includes("SKU") || row.includes("商品编码"))) {
      headerIndex = i;
      break;
    }
  }
  if (headerIndex < 0) {
    throw new Error("JD_VC_PO_HEADER_NOT_FOUND: 未在采购订单明细表中找到「采购单号」和「商品编号」列");
  }

  const headers = (matrix[headerIndex] ?? []).map((cell) => cleanText(cell));
  const colIndex = (candidates: readonly string[]) => {
    for (const name of candidates) {
      const idx = headers.indexOf(name);
      if (idx >= 0) return idx;
    }
    return -1;
  };

  const idxPo = colIndex(["采购单号"]);
  const idxSku = colIndex(["商品编号", "SKU", "商品编码"]);
  const idxName = colIndex(["商品名称", "名称"]);
  const idxVendorSku = colIndex(["货品编码", "货号", "商家编码"]);
  const idxModel = colIndex(["型号"]);
  const idxStatus = colIndex(["订单状态", "采购状态", "状态"]);
  const idxDc = colIndex(["配送中心"]);
  const idxStore = colIndex(["京东仓库", "京东库房", "库房"]);
  const idxChannel = colIndex(["采购渠道"]);
  const idxPurchaser = colIndex(["采购员"]);
  const idxOrderTime = colIndex(["订购时间", "下单时间", "创建时间"]);
  const idxInStoreTime = colIndex(["入库时间", "完成时间"]);
  const idxReserveTime = colIndex(["预约时间"]);
  const idxOrigQty = colIndex(["原始采购数量"]);
  const idxPurchaseQty = colIndex(["采购数量"]);
  const idxReceivedQty = colIndex(["实收数量", "验收数量"]);
  const idxUnitPrice = colIndex(["采购价格", "采购单价"]);
  const idxPurchaseAmt = colIndex(["采购金额"]);
  const idxReceivedAmt = colIndex(["实收金额"]);
  const idxRemark = colIndex(["备注"]);

  const dedup = new Map<string, JdVcPurchaseOrderLine>();
  for (let i = headerIndex + 1; i < matrix.length; i++) {
    const row = matrix[i] ?? [];
    const poId = idxPo >= 0 ? cleanText(row[idxPo]) : "";
    const skuId = idxSku >= 0 ? cleanText(row[idxSku]) : "";
    if (!poId || !skuId) continue;
    const key = `${poId}\x1f${skuId}`;
    const line: JdVcPurchaseOrderLine = {
      poId,
      skuId,
      skuName: idxName >= 0 ? cleanText(row[idxName]) : "",
      vendorSkuId: idxVendorSku >= 0 ? cleanText(row[idxVendorSku]) : "",
      model: idxModel >= 0 ? cleanText(row[idxModel]) : "",
      orderStatus: idxStatus >= 0 ? cleanText(row[idxStatus]) : "",
      dcName: idxDc >= 0 ? cleanText(row[idxDc]) : "",
      storeName: idxStore >= 0 ? cleanText(row[idxStore]) : "",
      channelName: idxChannel >= 0 ? cleanText(row[idxChannel]) : "",
      purchaser: idxPurchaser >= 0 ? cleanText(row[idxPurchaser]) : "",
      orderTime: idxOrderTime >= 0 ? formatCellTime(row[idxOrderTime]) : "",
      inStoreTime: idxInStoreTime >= 0 ? formatCellTime(row[idxInStoreTime]) : "",
      reserveTime: idxReserveTime >= 0 ? formatCellTime(row[idxReserveTime]) : "",
      originalQty: idxOrigQty >= 0 ? intVal(row[idxOrigQty]) : 0,
      purchaseQty: idxPurchaseQty >= 0 ? intVal(row[idxPurchaseQty]) : 0,
      receivedQty: idxReceivedQty >= 0 ? intVal(row[idxReceivedQty]) : 0,
      unitPriceCents: idxUnitPrice >= 0 ? moneyCents(row[idxUnitPrice]) : 0,
      purchaseAmountCents: idxPurchaseAmt >= 0 ? moneyCents(row[idxPurchaseAmt]) : 0,
      receivedAmountCents: idxReceivedAmt >= 0 ? moneyCents(row[idxReceivedAmt]) : 0,
      remark: idxRemark >= 0 ? cleanText(row[idxRemark]) : "",
    };
    const existing = dedup.get(key);
    if (existing) {
      // Same (poId, skuId) split across batches/rows in rare multi-receiving cases: sum quantities & amounts.
      existing.originalQty += line.originalQty;
      existing.purchaseQty += line.purchaseQty;
      existing.receivedQty += line.receivedQty;
      existing.purchaseAmountCents += line.purchaseAmountCents;
      existing.receivedAmountCents += line.receivedAmountCents;
      if (!existing.inStoreTime && line.inStoreTime) existing.inStoreTime = line.inStoreTime;
    } else {
      dedup.set(key, line);
    }
  }
  const rows = [...dedup.values()];
  if (rows.length === 0) throw new Error("JD_VC_PO_NO_VALID_LINES: 采购订单明细导出未解析到有效行");
  return rows;
}

export async function runJdVcPurchaseExportAndImport(options: {
  root: string;
  accountKey: string;
  planDate: string;
  artifactDir: string;
  baseUrl: string;
  windowDays?: number;
  account?: JdSelfOperatedAccount;
  request?: typeof fetch;
  onProgress?: () => Promise<void>;
}): Promise<JdVcPurchaseExportResult> {
  const account = options.account ?? await getJdSelfOperatedAccount(options.accountKey, options.root);
  const fetcher = options.request ?? fetch;
  const baseUrl = normalizeJdLocalBaseUrl(options.baseUrl);
  const windowDays = Math.min(90, Math.max(7, options.windowDays ?? 89));
  const rangeEnd = options.planDate;
  const rangeStart = shiftIsoDays(rangeEnd, -windowDays);

  const downloaded = await withJdChromiumRunLock("jd-vc-po", async () => {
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
          await page.goto(PO_MANAGE_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(4_000);
          if (/passport\.jd\.com|login\.jd\.com/i.test(page.url())) {
            throw new Error(`JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: VC 采购单管理未登录 (${page.url()})`);
          }
          if (options.onProgress) await options.onProgress();

          // 1. Ensure all standard detail columns are enabled for procurement_regular_export
          const fieldsResp = await page.request.post(GET_FIELDS_API, {
            headers: { "content-type": "application/json;charset=UTF-8", referer: PO_MANAGE_URL },
            data: [{ exportCode: "procurement_regular_export", source: "2" }],
            timeout: 30_000,
          });
          if (fieldsResp.ok()) {
            const fieldsJson = (await fieldsResp.json().catch(() => null)) as {
              data?: { data?: Array<Array<{ sortIndex: number; title: string; key: string }>> };
            } | null;
            const flatFields = (fieldsJson?.data?.data ?? []).flat().map((f) => ({
              sortIndex: f.sortIndex,
              title: f.title,
              key: f.key,
              checked: true,
            }));
            if (flatFields.length > 0) {
              await page.request.post(SAVE_CUSTOM_API, {
                headers: { "content-type": "application/json;charset=UTF-8", referer: PO_MANAGE_URL },
                data: [
                  {
                    customActionType: "vc_purchaseOrderManage_poDetail_customExport",
                    customActionConfig: { configJson: JSON.stringify(flatFields) },
                    source: "2",
                  },
                ],
                timeout: 30_000,
              });
            }
          }

          // 2. Submit dynamic detail export task (rolling <=90d window)
          const paramPayload = {
            poCreateDate: [`${rangeStart}T00:00:00.000Z`, `${rangeEnd}T23:59:59.000Z`],
            yn: "1",
            queryInboundType: 1,
            customerIdList: null,
            poIdList: null,
            skuList: null,
            backStateList: null,
            queryErpList: null,
            outChannelList: null,
            vcBackState: null,
            vcAsnState: null,
            vcMergeState: null,
            poCreateDateStart: `${rangeStart} 00:00:00`,
            poCreateDateEnd: `${rangeEnd} 23:59:59`,
            inStoreTimeStart: null,
            inStoreTimeEnd: null,
            poBookDateStart: null,
            poBookDateEnd: null,
            brandIdList: null,
            cateThreeIdList: null,
            receiveExcepFlag: null,
          };
          const exportResp = await page.request.post(DYNAMIC_EXPORT_API, {
            headers: { "content-type": "application/json;charset=UTF-8", referer: PO_MANAGE_URL },
            data: [{ paramJson: JSON.stringify(paramPayload), exportCode: "procurement_regular_export", source: "2" }],
            timeout: 30_000,
          });
          if (!exportResp.ok()) {
            throw new Error(`JD_VC_PO_EXPORT_SUBMIT_HTTP_${exportResp.status()}`);
          }
          const exportJson = (await exportResp.json()) as { data?: { code?: string; data?: string; message?: string } };
          const taskId = cleanText(exportJson?.data?.data);
          if (!taskId) {
            throw new Error(`JD_VC_PO_EXPORT_NO_TASK_ID: ${exportJson?.data?.message ?? "未返回导出任务ID"}`);
          }

          // 3. Poll VC 任务管理 (vc_p002) until taskId completes and download XLSX
          let taskListHeaders: Record<string, string> = {};
          const captureTaskHeaders = (req: { url: () => string; headers: () => Record<string, string> }) => {
            if (/ITaskViewVendorJsfService\.getTaskList/i.test(req.url()) && Object.keys(taskListHeaders).length === 0) {
              const h = { ...req.headers() };
              delete h.cookie;
              delete h.host;
              delete h["content-length"];
              taskListHeaders = h;
            }
          };
          page.on("request", captureTaskHeaders);
          await page.goto(TASK_CENTER_URL, { waitUntil: "domcontentloaded", timeout: 45_000 });
          await page.waitForTimeout(4_000);
          page.off("request", captureTaskHeaders);
          const dateFrom = `${shiftIsoDays(rangeEnd, -3)} 00:00:00`;
          const dateTo = `${shiftIsoDays(rangeEnd, 1)} 00:00:00`;
          let downloadUrl = "";
          let remoteFileName = `采购订单明细导出_${rangeStart}_${rangeEnd}.xlsx`;

          for (let attempt = 0; attempt < 45; attempt++) {
            if (options.onProgress) await options.onProgress();
            const listResp = await page.request.post(TASK_LIST_API, {
              headers: {
                accept: "application/json, text/plain, */*",
                "content-type": "application/json;charset=UTF-8",
                "dsm-lang": "zh_CN",
                "dsm-platform": "pc",
                "x-requested-with": "XMLHttpRequest",
                origin: "https://shop-portal-module.jd.com",
                referer: TASK_CENTER_URL,
                ...taskListHeaders,
              },
              data: {
                condition: {
                  taskType: -1,
                  pageNo: 1,
                  pageSize: 20,
                  taskName: "",
                  projectId: "vc_p002",
                  taskStatus: -1,
                  dateFrom,
                  dateTo,
                },
              },
              timeout: 30_000,
            });
            if (listResp.ok()) {
              const listJson = (await listResp.json()) as {
                data?: { taskViewList?: Array<Record<string, unknown>> };
              };
              const tasks = listJson?.data?.taskViewList ?? [];
              const hit = tasks.find((t) => cleanText(t.taskId) === taskId || cleanText(t.bizId) === taskId);
              if (hit) {
                const status = Number(hit.status ?? 0);
                const rawUrl = cleanText(hit.downLoadUrl ?? hit.fileURL);
                if (status === 3 && rawUrl) {
                  downloadUrl = rawUrl.startsWith("//") ? `https:${rawUrl}` : rawUrl;
                  if (cleanText(hit.fileName)) remoteFileName = cleanText(hit.fileName);
                  break;
                }
                if (status === 4 || status === 5) {
                  throw new Error(`JD_VC_PO_EXPORT_TASK_FAILED: 任务 ${taskId} 状态=${status}`);
                }
              }
            }
            await page.waitForTimeout(2_000);
          }

          if (!downloadUrl) {
            throw new Error(`JD_VC_PO_EXPORT_TIMEOUT: 等待采购订单导出任务 ${taskId} 超时`);
          }

          const fileResp = await page.request.get(downloadUrl, { timeout: 60_000 });
          if (!fileResp.ok()) {
            throw new Error(`JD_VC_PO_DOWNLOAD_HTTP_${fileResp.status()}`);
          }
          const bytes = new Uint8Array(await fileResp.body());
          return { bytes, remoteFileName, taskId };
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

  await mkdir(options.artifactDir, { recursive: true });
  const fileName = `vc-po-detail-${account.supplierCode}-${rangeStart}_${rangeEnd}.xlsx`;
  const filePath = path.join(options.artifactDir, fileName);
  await writeFile(filePath, downloaded.bytes);
  const rawFileHash = createHash("sha256").update(downloaded.bytes).digest("hex");

  const rows = parseJdVcPurchaseWorkbook(downloaded.bytes);
  const importResp = await fetcher(`${baseUrl}/api/inventory/jd-self-operated`, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(120_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl },
    body: JSON.stringify({
      operation: "import_purchase_orders",
      supplierCode: account.supplierCode,
      supplierName: account.supplierName,
      rangeStart,
      rangeEnd,
      fileName,
      rawFileHash,
      collectedAt: new Date().toISOString(),
      rows,
    }),
  });
  const importPayload = (await importResp.json().catch(() => null)) as {
    success?: boolean;
    data?: Record<string, unknown>;
    error?: string;
  } | null;
  if (!importResp.ok || importPayload?.success !== true || !importPayload.data) {
    throw new Error(`JD_VC_PO_IMPORT_FAILED: HTTP ${importResp.status} ${importPayload?.error ?? "导入失败"}`);
  }

  return {
    status: importPayload.data.status === "duplicate" ? "duplicate" : "imported",
    batchId: cleanText(importPayload.data.batchId),
    departmentId: cleanText(importPayload.data.departmentId),
    rowCount: Number(importPayload.data.rowCount ?? rows.length),
    poCount: Number(importPayload.data.poCount ?? 0),
    rangeStart,
    rangeEnd,
    rawFileSha256: rawFileHash,
    filePath,
  };
}
