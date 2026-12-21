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
  platformCode: string;
  platSkuPrice: string;
  platSkuQuantity: string;
  matchStatus: string;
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
    "平台编码",
    "网店售价",
    "网店库存",
    "匹配状态",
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
      row.platformCode,
      row.platSkuPrice,
      row.platSkuQuantity,
      row.matchStatus,
    ].map((cell) => csvEscape(String(cell ?? "").trim())).join(","));
  }
  return `\uFEFF${lines.join("\n")}\n`;
}

function normalizeRecord(item: Record<string, unknown>): JackyunShopGoodsRow | null {
  const pick = (key: string) => {
    const val = item[key];
    return val !== null && val !== undefined ? String(val).trim() : "";
  };
  const platGoodsId = pick("platGoodsId");
  const platSkuId = pick("platSkuId");
  // Unmatched rows have no erpGoodsNo and are legitimate; identity is the platform ids.
  if (!platGoodsId && !platSkuId) return null;
  const shopName = pick("shopName");
  const dash = shopName.indexOf("-");
  return {
    platform: dash >= 0 ? shopName.slice(0, dash).trim() || "其他" : "其他",
    shopName,
    platGoodsId,
    platSkuId,
    outerSkuId: pick("platSkuOuterId"),
    goodsNo: pick("erpGoodsNo"),
    goodsName: pick("erpGoodsName"),
    specName: pick("erpSkuName"),
    // This endpoint provides neither a cost price nor an ERP sellable stock.
    costPrice: "",
    availableInventory: "",
    status: pick("platGoodsStatusDesc"),
    platformCode: pick("platValue"),
    platSkuPrice: pick("platSkuPrice"),
    platSkuQuantity: pick("platSkuQuantity"),
    matchStatus: pick("matchStatusStr"),
  };
}

const SHOP_GOODS_PAGE_SIZE = 200;
const SHOP_GOODS_MAX_PAGES = 250;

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
  // pageInfo.total is always 0 on this endpoint, so completeness rests on the
  // short last page plus this duplicate check (a drifting page order repeats rows).
  const seenKeys = new Set<string>();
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
      if (item && typeof item === "object" && !Array.isArray(item)) {
        const record = item as Record<string, unknown>;
        // matchId keeps two legitimate matches of one platform SKU apart; a page
        // served twice repeats the whole record, matchId included.
        const key = `${record.matchId}|${record.shopId}|${record.platGoodsId}|${record.platSkuId}|${record.platSkuOuterId}`;
        if (seenKeys.has(key)) throw new Error(`JACKYUN_SHOP_GOODS_PAGINATION_CHANGED: page=${pageIndex}`);
        seenKeys.add(key);
        captured.push(record);
      }
    }
    if (rows.length < SHOP_GOODS_PAGE_SIZE) {
      if (captured.length > 0) {
        const first = captured[0];
        const hasShapeKeys = "shopName" in first && "platGoodsId" in first;
        const normalized: JackyunShopGoodsRow[] = [];
        for (const item of captured) {
          const row = normalizeRecord(item);
          if (row) normalized.push(row);
        }
        if (!hasShapeKeys || !normalized.some((row) => row.goodsNo)) {
          throw new Error(`JACKYUN_SHOP_GOODS_FIELDS_UNRECOGNIZED: rows=${captured.length}; rowFields=${fieldNames(first)}`);
        }
        return normalized;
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
