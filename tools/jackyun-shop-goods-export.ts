import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

import type { JackyunHttpSession } from "../lib/jackyun/direct-http";
import { normalizeJackyunLocalBaseUrl } from "./jackyun-n8n-pipeline";
import { withJackyunApiSession } from "./jackyun-api-export";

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

const SHOP_GOODS_PAGE_SIZE = 200;
const SHOP_GOODS_MAX_PAGES = 50;

/** Field names only (never values), so a changed response shape can be read from the error. */
function fieldNames(value: unknown) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return "-";
  const names = Object.keys(value).filter((key) => /^[A-Za-z][A-Za-z0-9_]{0,40}$/.test(key)).slice(0, 20);
  return names.length ? names.join(",") : "-";
}

/** Signed, paginated read of Jackyun's shop_goodsearch list through the same
 * authenticated website protocol the five tables use. Every rejection keeps
 * the HTTP status and platform codes (see `JackyunHttpSession.request`); a
 * page that comes back in an unknown shape or a list that never ends fails
 * loudly instead of being read as "no rows". */
export async function fetchJackyunShopGoods(http: Pick<JackyunHttpSession, "request">): Promise<JackyunShopGoodsRow[]> {
  const captured: Record<string, unknown>[] = [];
  let firstPageShape = "-";
  for (let pageIndex = 0; pageIndex < SHOP_GOODS_MAX_PAGES; pageIndex += 1) {
    const result = await http.request<Record<string, unknown>>(
      "shopGoods",
      { pageIndex, pageSize: SHOP_GOODS_PAGE_SIZE, jsonStr: {} },
      "shop_goodsearch",
    );
    if (pageIndex === 0) firstPageShape = fieldNames(result);
    const rows = Array.isArray(result.data) ? result.data : Array.isArray(result.rows) ? result.rows : null;
    if (!rows) throw new Error(`JACKYUN_SHOP_GOODS_RESPONSE_UNRECOGNIZED: resultFields=${fieldNames(result)}`);
    for (const item of rows) {
      if (item && typeof item === "object" && !Array.isArray(item)) captured.push(item as Record<string, unknown>);
    }
    if (rows.length < SHOP_GOODS_PAGE_SIZE) {
      const normalized: JackyunShopGoodsRow[] = [];
      for (const item of captured) {
        const row = normalizeRecord(item);
        if (row) normalized.push(row);
      }
      if (normalized.length > 0) return normalized;
      if (captured.length > 0) {
        throw new Error(`JACKYUN_SHOP_GOODS_FIELDS_UNRECOGNIZED: rows=${captured.length}; rowFields=${fieldNames(captured[0])}`);
      }
      throw new Error(`JACKYUN_SHOP_GOODS_EMPTY: 吉客云网店商品接口返回 0 行（resultFields=${firstPageShape}）`);
    }
  }
  throw new Error(`JACKYUN_SHOP_GOODS_TRUNCATED: 超过 ${SHOP_GOODS_MAX_PAGES} 页仍未取完，拒绝导入部分数据`);
}

export async function runJackyunShopGoodsExportAndImport(options: {
  /** Kept for callers; the signed session reads the login config from the helper root itself. */
  root?: string;
  planDate: string;
  runId: string;
  downloadDirectory: string;
  baseUrl?: string;
  request?: typeof fetch;
  /** Test seam; production always uses the five tables' own signed session. */
  withSession?: <T>(callback: (http: JackyunHttpSession) => Promise<T>) => Promise<T>;
}): Promise<JackyunShopGoodsExportResult> {
  const baseUrl = normalizeJackyunLocalBaseUrl(options.baseUrl ?? "http://localhost:3000");
  const request = options.request ?? fetch;
  const rows = await (options.withSession ?? withJackyunApiSession)((http) => fetchJackyunShopGoods(http));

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
