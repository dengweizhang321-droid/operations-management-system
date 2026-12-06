import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { jackyunModuleOrder, type JackyunModule } from "../lib/jackyun/post-download";
import { jackyunSalesPeriod } from "../lib/jackyun/sales-period";

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

export type JackyunProfileStatus = "ready" | "missing" | "invalid";

type RuntimePaths = {
  root: string;
  artifactDirectory: string;
  eventDirectory: string;
  outputRoot: string;
  policyPath: string;
};

type VerifiedModuleEvidence = {
  module: JackyunModule;
  status: string;
  batchId: string;
  rowCount: number;
  warningCount: number;
  outputSha256: string;
  salesPolicyVersion?: string;
  djangoReceipt?: { contentHash: string; rawFileHash: string };
};

function pathsFor(root = projectRoot): RuntimePaths {
  const resolvedRoot = path.resolve(root);
  return {
    root: resolvedRoot,
    artifactDirectory: path.join(resolvedRoot, "outputs", "jackyun-n8n-pipeline"),
    eventDirectory: path.join(resolvedRoot, "outputs", "jackyun-browser-events"),
    outputRoot: path.join(resolvedRoot, "outputs", "jackyun-import-runs"),
    policyPath: path.join(resolvedRoot, "config", "jackyun-daily-policy.json"),
  };
}

async function readPolicy(paths: RuntimePaths) {
  const policy = JSON.parse(await readFile(paths.policyPath, "utf8")) as {
    version?: string;
    moduleOrder?: JackyunModule[];
    browser?: { controller?: { profileDirectory?: string } };
  };
  if (!policy.version || !Array.isArray(policy.moduleOrder)
    || policy.moduleOrder.length !== jackyunModuleOrder.length
    || policy.moduleOrder.some((moduleKey, index) => moduleKey !== jackyunModuleOrder[index])) {
    throw new Error("吉客云每日策略缺少版本或五类顺序不匹配");
  }
  return policy;
}

export async function getJackyunProfileStatus(profileDirectory?: string, root = projectRoot): Promise<JackyunProfileStatus> {
  const paths = pathsFor(root);
  const policy = await readPolicy(paths).catch(() => null);
  const configured = profileDirectory ?? policy?.browser?.controller?.profileDirectory;
  if (!configured) return "missing";
  const resolved = path.resolve(configured);
  const profile = await stat(resolved).catch(() => null);
  if (!profile) return "missing";
  if (!profile.isDirectory()) return "invalid";
  const [localState, defaultProfile] = await Promise.all([
    stat(path.join(resolved, "Local State")).catch(() => null),
    stat(path.join(resolved, "Default")).catch(() => null),
  ]);
  return localState?.isFile() && defaultProfile?.isDirectory() ? "ready" : "invalid";
}

export function normalizeJackyunLocalBaseUrl(value: string) {
  const url = new URL(value);
  if (url.protocol !== "http:" || !["localhost", "127.0.0.1"].includes(url.hostname)
    || (url.pathname !== "/" && url.pathname !== "") || url.username || url.password) {
    throw new Error("吉客云 n8n 工作流只允许连接本机运营系统根地址");
  }
  return url.toString().replace(/\/$/, "");
}

async function readPublishedItems(request: typeof fetch, url: string) {
  const response = await request(url, { cache: "no-store", signal: AbortSignal.timeout(30_000) });
  const body = await response.json().catch(() => null) as { items?: unknown[]; error?: string } | null;
  if (!response.ok || !Array.isArray(body?.items)) {
    throw new Error(body?.error ?? `吉客云落库批次回查失败：HTTP ${response.status}`);
  }
  return body.items.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object"));
}

export async function verifyPublishedJackyunBatches(options: {
  baseUrl: string;
  asOfDate: string;
  salesStartDate?: string;
  snapshotDate?: string;
  modules: readonly VerifiedModuleEvidence[];
  request?: typeof fetch;
}) {
  const baseUrl = normalizeJackyunLocalBaseUrl(options.baseUrl);
  const request = options.request ?? fetch;
  const salesPeriod = jackyunSalesPeriod(options.asOfDate, options.salesStartDate);
  const byModule = new Map(options.modules.map((item) => [item.module, item]));
  if (byModule.size !== jackyunModuleOrder.length || jackyunModuleOrder.some((moduleKey) => !byModule.has(moduleKey))) {
    throw new Error("吉客云落库回查缺少完整五类批次。");
  }
  const [products, inventory, inventoryAge, combos, salesResponse] = await Promise.all([
    readPublishedItems(request, `${baseUrl}/api/imports/erp?${new URLSearchParams({
      source: "products", batchId: byModule.get("products")!.batchId,
    })}`),
    readPublishedItems(request, `${baseUrl}/api/imports/inventory?${new URLSearchParams({
      batchId: byModule.get("inventory")!.batchId,
    })}`),
    readPublishedItems(request, `${baseUrl}/api/imports/erp?${new URLSearchParams({
      source: "inventory_age", batchId: byModule.get("inventory_age")!.batchId,
    })}`),
    readPublishedItems(request, `${baseUrl}/api/imports/erp?${new URLSearchParams({
      source: "combos", batchId: byModule.get("combos")!.batchId,
    })}`),
    request(`${baseUrl}/api/imports/sales/verify?${new URLSearchParams({
      startDate: salesPeriod.startDate,
      endDate: options.asOfDate,
      batchId: byModule.get("sales")!.batchId,
    })}`, { cache: "no-store", signal: AbortSignal.timeout(30_000) }),
  ]);
  const publishedLists: Partial<Record<JackyunModule, Record<string, unknown>[]>> = {
    products,
    inventory,
    inventory_age: inventoryAge,
    combos,
  };
  for (const moduleKey of ["products", "inventory", "inventory_age", "combos"] as const) {
    const expected = byModule.get(moduleKey)!;
    const batch = publishedLists[moduleKey]!.find((item) => item.id === expected.batchId);
    const excludedCount = moduleKey === "inventory" ? 0 : Number(batch?.excludedCount);
    const expectedOwnedRows = expected.rowCount - excludedCount;
    if (!batch || batch.status !== "completed" || Number(batch.rowCount) !== expected.rowCount
      || !Number.isSafeInteger(excludedCount) || excludedCount < 0 || expectedOwnedRows <= 0
      || Number(batch.ownedRowCount) !== expectedOwnedRows
      || (moduleKey === "inventory" && batch.isCurrent !== true)) {
      throw new Error(`吉客云 ${moduleKey} 精确批次未在运营系统落库历史中完成。`);
    }
    const snapshotDate = batch.snapshotDate;
    if (expected.djangoReceipt) {
      const totals = batch.totals as Record<string, unknown> | undefined;
      if (totals?.contentHash !== expected.djangoReceipt.contentHash || totals?.rawFileHash !== expected.djangoReceipt.rawFileHash) {
        throw new Error(`吉客云 ${moduleKey} Django 当前批次摘要与本轮回执不一致。`);
      }
    }
    if ((moduleKey === "inventory" || moduleKey === "inventory_age") && snapshotDate !== (options.snapshotDate ?? options.asOfDate)) {
      throw new Error(`吉客云 ${moduleKey} 落库批次快照日期不一致。`);
    }
    if ((moduleKey === "products" || moduleKey === "combos") && snapshotDate !== null) {
      throw new Error(`吉客云 ${moduleKey} 落库批次不应携带快照日期。`);
    }
  }

  const sales = await salesResponse.json().catch(() => null) as {
    policyVersion?: string;
    period?: { startDate?: string; endDate?: string };
    batch?: {
      id?: string;
      status?: string;
      rowCount?: number;
      totals?: {
        rawFileHash?: string;
        systemCost?: { sourceBatchId?: string };
      };
    } | null;
    stats?: { rowCount?: number; excludedWarehouseRows?: number; rowsNotOwnedByBatch?: number | null };
    nonWhitelistChannels?: unknown;
    error?: string;
  } | null;
  const expectedSales = byModule.get("sales")!;
  if (!salesResponse.ok || !sales || typeof sales.policyVersion !== "string" || !sales.policyVersion
    || (expectedSales.salesPolicyVersion !== undefined && sales.policyVersion !== expectedSales.salesPolicyVersion)
    || sales.period?.startDate !== salesPeriod.startDate || sales.period.endDate !== options.asOfDate
    || sales.batch?.id !== expectedSales.batchId || sales.batch.status !== "completed"
    || sales.batch.rowCount !== expectedSales.rowCount || sales.stats?.rowCount !== expectedSales.rowCount
    || sales.batch.totals?.rawFileHash !== expectedSales.outputSha256
    || (sales.batch.totals?.systemCost?.sourceBatchId !== undefined
      && sales.batch.totals.systemCost.sourceBatchId !== byModule.get("inventory")!.batchId)
    || sales.stats.excludedWarehouseRows !== 0 || sales.stats.rowsNotOwnedByBatch !== 0
    || !Array.isArray(sales.nonWhitelistChannels) || sales.nonWhitelistChannels.length > 0) {
    throw new Error(sales?.error ?? "吉客云 sales 精确批次或期间数据未通过独立落库回查。");
  }
  return { ok: true, modules: jackyunModuleOrder.map((moduleKey) => byModule.get(moduleKey)!) };
}
