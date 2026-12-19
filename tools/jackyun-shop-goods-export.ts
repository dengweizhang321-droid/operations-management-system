import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import { closeChromeBrowser, launchDedicatedChrome, readChromeUserAgent } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { readJackyunLoginConfig } from "../lib/jackyun/windows-dpapi";
import { authenticateMacVaultSession, getMacVaultChromeStatus, stopMacVaultChrome } from "../lib/jackyun/mac-vault";
import {
  inspectJackyunLoginSurface,
  submitJackyunDpapiLogin,
  verifyJackyunBrowserBinding,
  waitForJackyunDpapiSession,
  resolveJackyunChromiumExecutable,
} from "../lib/jackyun/dpapi-login";
import { normalizeJackyunLocalBaseUrl } from "./jackyun-n8n-pipeline";
import { waitForUniqueJackyunLoginPage } from "./jackyun-api-export";

const projectRoot = process.env.TERUISI_HELPER_MUTABLE_ROOT || process.cwd();

export type JackyunShopGoodsRow = {
  platform: string;
  shopName: string;
  platGoodsId: string;
  platSkuId: string;
  outerSkuId: string;
  goodsNo: string;
  goodsName: string;
  specName: string;
  costPrice: string;
  availableInventory: string;
  status: string;
};

export type JackyunShopGoodsExportResult = {
  status: "imported" | "duplicate";
  batchId: string;
  rowCount: number;
  rawFileSha256: string;
  filePath: string;
};

function csvEscape(value: string) {
  if (/[",\r\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

export function buildJackyunShopGoodsCsv(rows: readonly JackyunShopGoodsRow[]): string {
  const headers = [
    "平台",
    "网店名称",
    "网店商品ID",
    "网店SKU_ID",
    "网店规格编码",
    "货品编号",
    "货品名称",
    "规格",
    "固定成本价",
    "可销库存",
    "状态",
  ];
  const lines = [headers.join(",")];
  for (const row of rows) {
    lines.push([
      row.platform,
      row.shopName,
      row.platGoodsId,
      row.platSkuId,
      row.outerSkuId,
      row.goodsNo,
      row.goodsName,
      row.specName,
      row.costPrice,
      row.availableInventory,
      row.status,
    ].map((cell) => csvEscape(String(cell ?? "").trim())).join(","));
  }
  return `\uFEFF${lines.join("\n")}\n`;
}

function normalizeRecord(item: Record<string, unknown>): JackyunShopGoodsRow | null {
  const pick = (...keys: string[]) => {
    for (const key of keys) {
      const val = item[key];
      if (val !== null && val !== undefined && String(val).trim()) return String(val).trim();
    }
    return "";
  };
  const goodsNo = pick("goodsNo", "skuNo", "systemGoodsNo", "goodsCode", "货品编号", "系统货品编号", "规格编号");
  const platGoodsId = pick("platGoodsId", "itemId", "numIid", "outerItemId", "spuId", "网店商品ID", "平台商品ID");
  const platSkuId = pick("platSkuId", "skuId", "outerSkuIdPlat", "网店SKU_ID", "平台SKUID");
  if (!goodsNo && !platGoodsId && !platSkuId) return null;
  return {
    platform: pick("platTypeName", "platName", "channelName", "platform", "平台") || "其他",
    shopName: pick("shopName", "platShopName", "网店名称", "店铺名称"),
    platGoodsId,
    platSkuId,
    outerSkuId: pick("outerSkuId", "outerId", "merchantCode", "网店规格编码", "网店商家编码"),
    goodsNo,
    goodsName: pick("goodsName", "systemGoodsName", "skuTitle", "title", "货品名称", "网店商品名称"),
    specName: pick("specName", "skuPropertiesName", "skuName", "规格"),
    costPrice: pick("retailPrice", "costPrice", "fixedCost", "固定成本价"),
    availableInventory: pick("canUseQuantity", "availableInventory", "stockQuantity", "可销库存"),
    status: pick("statusName", "approveStatus", "status", "状态"),
  };
}

async function fetchShopGoodsViaPage(page: import("playwright-core").Page): Promise<JackyunShopGoodsRow[]> {
  const captured: Record<string, unknown>[] = [];
  const onResponse = async (response: import("playwright-core").Response) => {
    const url = response.url();
    if (!/shop.*good|plat.*good|online.*good|goods.*match|shopgood/i.test(url)) return;
    if (response.status() < 200 || response.status() >= 300) return;
    try {
      const json = await response.json();
      const rows = Array.isArray(json?.result?.data)
        ? json.result.data
        : Array.isArray(json?.data)
          ? json.data
          : Array.isArray(json?.result?.rows)
            ? json.result.rows
            : [];
      for (const item of rows) {
        if (item && typeof item === "object") captured.push(item as Record<string, unknown>);
      }
    } catch {
      /* ignore non-JSON responses */
    }
  };
  page.on("response", onResponse);
  try {
    // Open the shop_goodsearch tab using Jackyun's own registered menu handler.
    await page.evaluate(() => {
      const win = window as unknown as {
        openMenuByCode?: (code: string) => void;
        jkyMenu?: { open?: (code: string) => void };
      };
      if (typeof win.openMenuByCode === "function") {
        win.openMenuByCode("shop_goodsearch");
        return;
      }
      if (typeof win.jkyMenu?.open === "function") {
        win.jkyMenu.open("shop_goodsearch");
        return;
      }
      const candidates = Array.from(document.querySelectorAll<HTMLElement>("a, li, span, div"));
      for (const node of candidates) {
        const text = (node.textContent ?? "").trim();
        if (text === "网店商品" || node.getAttribute("data-code") === "shop_goodsearch") {
          node.click();
          break;
        }
      }
    });
    await page.waitForTimeout(4500);
    // Trigger search inside any active shop_goodsearch iframe if initial auto-load returned 0 rows.
    if (captured.length === 0) {
      for (const frame of page.frames()) {
        if (!/shop_good|shopgood|platgood/i.test(frame.url())) continue;
        await frame.evaluate(() => {
          const buttons = Array.from(document.querySelectorAll<HTMLElement>("a, button, span"));
          for (const btn of buttons) {
            if ((btn.textContent ?? "").trim() === "查询") {
              btn.click();
              break;
            }
          }
        }).catch(() => {});
      }
      await page.waitForTimeout(4500);
    }
  } finally {
    page.off("response", onResponse);
  }
  const normalized: JackyunShopGoodsRow[] = [];
  for (const item of captured) {
    const row = normalizeRecord(item);
    if (row) normalized.push(row);
  }
  if (normalized.length === 0) {
    throw new Error("JACKYUN_SHOP_GOODS_EMPTY: 未从吉客云网店商品页面采集到任何有效映射记录");
  }
  return normalized;
}

export async function runJackyunShopGoodsExportAndImport(options: {
  root?: string;
  planDate: string;
  runId: string;
  downloadDirectory: string;
  baseUrl?: string;
  request?: typeof fetch;
}): Promise<JackyunShopGoodsExportResult> {
  const root = options.root ?? projectRoot;
  const baseUrl = normalizeJackyunLocalBaseUrl(options.baseUrl ?? "http://localhost:3000");
  const request = options.request ?? fetch;
  const login = await readJackyunLoginConfig(root);

  let rows: JackyunShopGoodsRow[] = [];
  if (login.loginMode === "macos_workflow_vault") {
    const accountKey = login.vaultAccountKey ?? "jackyun";
    const before = await getMacVaultChromeStatus(accountKey);
    if (before.portOccupiedByOther) {
      throw new Error(`waiting_login：吉客云专用调试端口 ${login.debuggingPort} 已被其他进程占用，拒绝接管。`);
    }
    const launchedByUs = !before.running;
    const useHeadless = process.env.TERUISI_JACKYUN_VISIBLE !== "1";
    if (before.running && useHeadless && !/HeadlessChrome/i.test(await readChromeUserAgent(before.port))) {
      throw new Error("waiting_login：吉客云后台任务检测到专用浏览器的可见窗口，请关闭该窗口后重试。");
    }
    const auth = await authenticateMacVaultSession(accountKey, {
      launchIfNeeded: launchedByUs,
      headless: useHeadless,
      waitSeconds: Math.max(10, Math.round(login.initialWaitMs / 1000)),
      afterSubmitWaitSeconds: Math.max(15, Math.round(login.afterSubmitWaitMs / 1000)),
    });
    if (auth.chromePort !== login.debuggingPort) {
      throw new Error(`waiting_login：workflow-vault 返回端口 ${auth.chromePort} 与配置端口 ${login.debuggingPort} 不一致。`);
    }
    try {
      const browser = await connectPlaywrightBrowser(login.debuggingPort);
      const context = browser.contexts()[0];
      try {
        if (!context) throw new Error("API_LOGIN_PAGE_NOT_UNIQUE: no_context");
        const page = await waitForUniqueJackyunLoginPage(context);
        if (!page.url().includes("mainframe_web_horizontal.html")) {
          await page.goto("https://web.jackyun.com/home/mainframe_web_horizontal.html", { waitUntil: "domcontentloaded", timeout: 60000 });
        }
        await page.waitForFunction(
          (expectedTenant: string) => {
            const sn = document.querySelector("#jlink-sn")?.textContent?.trim();
            return location.origin === "https://web.jackyun.com" && sn === expectedTenant;
          },
          login.tenantId,
          { timeout: Math.max(15_000, login.initialWaitMs) },
        );
        rows = await fetchShopGoodsViaPage(page);
      } finally {
        await browser.close();
      }
    } finally {
      if (launchedByUs) {
        await stopMacVaultChrome(accountKey).catch(() => {});
      }
    }
  } else {
    const chromePath = resolveJackyunChromiumExecutable();
    const launched = await launchDedicatedChrome({
      executablePath: chromePath,
      profileDirectory: login.profileDirectory,
      port: login.debuggingPort,
      startUrl: "https://web.jackyun.com/home/mainframe_web_horizontal.html",
      headless: true,
    });
    if (!launched) throw new Error("waiting_login：专用浏览器端口已占用，自动任务不会接管已打开的浏览器。");
    let verified = false;
    try {
      await verifyJackyunBrowserBinding({
        chromePath,
        profileDirectory: login.profileDirectory,
        port: login.debuggingPort,
        headless: true,
        processId: launched.pid,
      });
      verified = true;
      const browser = await connectPlaywrightBrowser(login.debuggingPort);
      const context = browser.contexts()[0];
      try {
        if (!context) throw new Error("API_LOGIN_PAGE_NOT_UNIQUE: no_context");
        const page = await waitForUniqueJackyunLoginPage(context);
        await waitForJackyunDpapiSession({
          inspect: () => inspectJackyunLoginSurface(page, login.tenantId),
          submit: () => submitJackyunDpapiLogin(page, login),
          initialWaitMs: login.initialWaitMs,
          afterSubmitWaitMs: login.afterSubmitWaitMs,
        });
        rows = await fetchShopGoodsViaPage(page);
      } finally {
        await browser.close();
      }
    } finally {
      if (verified) await closeChromeBrowser(login.debuggingPort);
      else launched.kill();
    }
  }

  const csvText = buildJackyunShopGoodsCsv(rows);
  const bytes = Buffer.from(csvText, "utf8");
  const rawFileSha256 = createHash("sha256").update(bytes).digest("hex");
  const outputDir = path.join(options.downloadDirectory, "jackyun", options.runId, "shop_goods");
  await mkdir(outputDir, { recursive: true });
  const fileName = `jackyun_shop_goods_${options.planDate}.csv`;
  const filePath = path.join(outputDir, fileName);
  await writeFile(filePath, bytes);

  const form = new FormData();
  form.set("source", "jackyun_shop_goods");
  form.set("platform", "吉客云");
  form.set("shop_name", "吉客云网店商品");
  form.set("snapshot_date", options.planDate);
  form.set("file", new File([bytes], fileName, { type: "text/csv;charset=utf-8" }));

  const response = await request(`${baseUrl}/api/netshop/import`, {
    method: "POST",
    body: form,
    signal: AbortSignal.timeout(120_000),
  });
  const body = (await response.json().catch(() => null)) as {
    ok?: boolean;
    status?: string;
    message?: string;
    batch?: { id?: string; rowCount?: number };
  } | null;
  if (!response.ok || !body?.ok || (body.status !== "imported" && body.status !== "duplicate") || !body.batch?.id) {
    throw new Error(`JACKYUN_SHOP_GOODS_IMPORT_FAILED: ${body?.message ?? `HTTP ${response.status}`}`);
  }
  return {
    status: body.status,
    batchId: body.batch.id,
    rowCount: body.batch.rowCount ?? rows.length,
    rawFileSha256,
    filePath,
  };
}
