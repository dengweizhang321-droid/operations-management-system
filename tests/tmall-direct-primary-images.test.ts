import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { deflateSync } from "node:zlib";

import { parseXlsxFirstSheet } from "../lib/imports/xlsx";
import { extractTmallProductAssetImages } from "../lib/netshop/product-image-assets";
import {
  buildTmallProductAssetsWorkbook,
  extractTmallMtopPrimaryImages,
  ingestTmallDirectPrimaryImages,
  normalizeTmallMtopImageUrl,
} from "../tools/tmall-direct-product-master-export";

function makeValidPngBytes(): Buffer {
  function chunk(type: string, data: Buffer) {
    const len = Buffer.alloc(4);
    len.writeUInt32BE(data.length, 0);
    return Buffer.concat([len, Buffer.from(type, "ascii"), data, Buffer.alloc(4)]);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(1, 0);
  ihdr.writeUInt32BE(1, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  const idat = deflateSync(Buffer.from([0, 255, 0, 0]));
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", idat),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

test("extractTmallMtopPrimaryImages normalizes public URLs, deduplicates itemIds, and blocks SSRF hosts", () => {
  assert.equal(normalizeTmallMtopImageUrl("//img.alicdn.com/foo.jpg"), "https://img.alicdn.com/foo.jpg");
  assert.equal(normalizeTmallMtopImageUrl("http://127.0.0.1/secret.png"), "");
  assert.equal(normalizeTmallMtopImageUrl("http://192.168.1.10/secret.png"), "");
  assert.equal(normalizeTmallMtopImageUrl("file:///etc/passwd"), "");

  const items = extractTmallMtopPrimaryImages([
    { itemId: "10001", catId: "500", title: "直饮机A", price: "1299.00", pic: "//img.alicdn.com/a.png" },
    { itemId: "10001", catId: "500", title: "直饮机A重复", pic: "https://img.alicdn.com/a2.png" },
    { itemId: "10002", catId: "500", itemInfo: { title: "直饮机B", picUrl: "https://img.alicdn.com/b.png" } },
    { itemId: "10003", catId: "500", title: "内网拦截", pic: "http://10.0.0.1/x.png" },
  ]);

  assert.equal(items.length, 2);
  assert.equal(items[0]?.itemId, "10001");
  assert.equal(items[0]?.imageUrl, "https://img.alicdn.com/a.png");
  assert.equal(items[1]?.itemId, "10002");
  assert.equal(items[1]?.imageUrl, "https://img.alicdn.com/b.png");
});

test("buildTmallProductAssetsWorkbook produces valid tmall_product_assets XLSX readable by extractTmallProductAssetImages", async () => {
  const png = makeValidPngBytes();
  const sha = createHash("sha256").update(png).digest("hex");
  const metas = extractTmallMtopPrimaryImages([
    { itemId: "20001", catId: "500", title: "商品1", price: "500.00", pic: "https://img.alicdn.com/p1.png" },
    { itemId: "20002", catId: "500", title: "商品2", price: "600.00", pic: "https://img.alicdn.com/p2.png" },
  ]);
  const workbook = buildTmallProductAssetsWorkbook({
    shopName: "天猫测试旗舰店",
    entries: metas.map((meta) => ({ meta, bytes: png, extension: "png", sha256: sha })),
  });

  const parsed = parseXlsxFirstSheet(workbook);
  assert.equal(parsed.sheetName, "商品图");
  assert.equal(parsed.rows.length, 3);
  assert.deepEqual(parsed.rows[0]?.cells, ["主图", "ID", "标题", "商品价格", "付款人数", "店铺", "链接"]);

  const extracted = await extractTmallProductAssetImages(workbook);
  assert.equal(extracted.size, 2);
  assert.equal(extracted.get(2)?.contentHash, sha);
  assert.equal(extracted.get(3)?.contentHash, sha);
});

test("ingestTmallDirectPrimaryImages deduplicates by content SHA-256, skips oversized/failed images, and uploads via chunks", async () => {
  const png = makeValidPngBytes();
  const metas = extractTmallMtopPrimaryImages([
    { itemId: "30001", catId: "500", title: "商品1", pic: "https://img.alicdn.com/same1.png" },
    { itemId: "30002", catId: "500", title: "商品2", pic: "https://img.alicdn.com/same2.png" },
    { itemId: "30003", catId: "500", title: "坏图", pic: "https://img.alicdn.com/broken.png" },
    { itemId: "30004", catId: "500", title: "超大图", pic: "https://img.alicdn.com/huge.png" },
  ]);

  const chunkRequests: Array<{ method: string; action?: string }> = [];
  const result = await ingestTmallDirectPrimaryImages({
    baseUrl: "http://127.0.0.1:3000",
    shopName: "天猫测试旗舰店",
    snapshotDate: "2026-12-23",
    items: metas,
    imageRequest: async (url) => {
      const target = String(url);
      if (target.endsWith("broken.png")) return new Response("not found", { status: 404 });
      if (target.endsWith("huge.png")) {
        return new Response(new Uint8Array(10), {
          status: 200,
          headers: { "content-length": String(7 * 1024 * 1024) },
        });
      }
      return new Response(new Uint8Array(png), { status: 200 });
    },
    request: async (url, init) => {
      assert.equal(String(url), "http://127.0.0.1:3000/api/netshop/import/chunks");
      const method = init?.method ?? "GET";
      if (method === "PUT") {
        chunkRequests.push({ method });
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      const body = JSON.parse(String(init?.body)) as { action?: string };
      chunkRequests.push({ method, action: body.action });
      if (body.action === "init") {
        return new Response(JSON.stringify({ ok: true, upload: { id: "11111111-1111-4111-8111-111111111111" } }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true, status: "imported", batch: { id: "batch-img-1" } }), { status: 200 });
    },
  });

  assert.equal(result.status, "imported");
  assert.equal(result.batchId, "batch-img-1");
  assert.equal(result.totalItems, 2);
  assert.equal(result.uniqueImages, 1);
  assert.equal(result.dedupedCount, 1);
  assert.equal(result.skippedCount, 2);
  assert.deepEqual(chunkRequests, [
    { method: "POST", action: "init" },
    { method: "PUT" },
    { method: "POST", action: "complete" },
  ]);
});

test("jd-self-operated and market monthly-coverage route contracts include all M4 additions", async () => {
  const [selfopRoute, monthlyCovRoute] = await Promise.all([
    readFile(new URL("../app/api/inventory/jd-self-operated/route.ts", import.meta.url), "utf8"),
    readFile(new URL("../app/api/market/monthly-coverage/route.ts", import.meta.url), "utf8"),
  ]);
  for (const token of [
    "logistics_bills",
    "logistics_reconciliation",
    "product_master",
    "billType",
    "feeType",
    "billNo",
    "poNo",
    "import_logistics_bills",
    "import_product_master",
  ]) {
    assert.ok(selfopRoute.includes(token), `Missing ${token} in jd-self-operated route`);
  }
  assert.match(monthlyCovRoute, /requireAppPrincipal/);
  assert.match(monthlyCovRoute, /requestMarketMonthlyCoverage/);
});
