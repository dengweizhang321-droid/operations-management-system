import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { deflateSync } from "node:zlib";

import { parseXlsxFirstSheet } from "../lib/imports/xlsx";
import { extractTmallProductAssetImages } from "../lib/netshop/product-image-assets";
import {
  TMALL_MTOP_MAX_ITEMS,
  buildTmallProductAssetsWorkbook,
  extractMtopCellText,
  extractTmallMtopPrimaryImages,
  ingestTmallDirectPrimaryImages,
  normalizeTmallMtopImageUrl,
} from "../tools/tmall-direct-product-master-export";
import { expandJdVcWareProductRows } from "../tools/autoimport/jd-self-operated-runner";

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

test("extractTmallMtopPrimaryImages supports componentized Qianniu MTOP cells, avoids [object Object], and allows up to 2000 items", () => {
  assert.equal(normalizeTmallMtopImageUrl("//img.alicdn.com/foo.jpg"), "https://img.alicdn.com/foo.jpg");
  assert.equal(normalizeTmallMtopImageUrl("http://127.0.0.1/secret.png"), "");
  assert.equal(normalizeTmallMtopImageUrl("http://192.168.1.10/secret.png"), "");
  assert.equal(normalizeTmallMtopImageUrl("file:///etc/passwd"), "");
  assert.equal(extractMtopCellText({ foo: "bar" }), "");
  assert.equal(TMALL_MTOP_MAX_ITEMS, 2000);

  const items = extractTmallMtopPrimaryImages([
    { itemId: "10001", catId: "500", title: "直饮机A", price: "1299.00", pic: "//img.alicdn.com/a.png" },
    { itemId: "10001", catId: "500", title: "直饮机A重复", pic: "https://img.alicdn.com/a2.png" },
    { itemId: "10002", catId: "500", itemInfo: { title: "直饮机B", picUrl: "https://img.alicdn.com/b.png" } },
    { itemId: "10003", catId: "500", title: "内网拦截", pic: "http://10.0.0.1/x.png" },
    // Componentized Qianniu MTOP cell objects: itemDesc.img + object title/price
    {
      itemId: { value: "10004", text: "10004" },
      catId: { value: "500" },
      itemDesc: {
        img: "//img.alicdn.com/component-d.jpg",
        url: "https://detail.tmall.com/item.htm?id=10004",
        desc: [{ text: "商用开水器D款" }],
      },
      price: { text: "¥2399.00", value: "2399.00" },
    },
    // Object cell with no recognized text key must become "" rather than "[object Object]"
    {
      itemId: "10005",
      catId: "500",
      title: { unknownNested: true },
      price: { unknownPriceObj: true },
      pic: { url: "//img.alicdn.com/obj-pic.png" },
    },
  ]);

  assert.equal(items.length, 4);
  assert.equal(items[0]?.itemId, "10001");
  assert.equal(items[0]?.imageUrl, "https://img.alicdn.com/a.png");
  assert.equal(items[1]?.itemId, "10002");
  assert.equal(items[1]?.imageUrl, "https://img.alicdn.com/b.png");
  assert.deepEqual(items[2], {
    itemId: "10004",
    title: "商用开水器D款",
    priceText: "2399.00",
    productUrl: "https://detail.tmall.com/item.htm?id=10004",
    imageUrl: "https://img.alicdn.com/component-d.jpg",
  });
  assert.equal(items[3]?.title, "");
  assert.equal(items[3]?.priceText, "");
  assert.equal(items[3]?.imageUrl, "https://img.alicdn.com/obj-pic.png");

  // Verify > 500 items are NOT truncated at 500 (supports up to 2000)
  const manyRows = Array.from({ length: 650 }, (_, idx) => ({
    itemId: String(900000 + idx),
    catId: "500",
    itemDesc: { img: `//img.alicdn.com/item-${idx}.jpg`, text: `商品${idx}` },
  }));
  const extractedMany = extractTmallMtopPrimaryImages(manyRows);
  assert.equal(extractedMany.length, 650);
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
  assert.ok(Array.isArray(result.warnings) && result.warnings.length === 2);
  assert.match(result.warnings.join(";"), /HTTP_404/);
  assert.match(result.warnings.join(";"), /OVERSIZED_HEADER/);
  assert.deepEqual(chunkRequests, [
    { method: "POST", action: "init" },
    { method: "PUT" },
    { method: "POST", action: "complete" },
  ]);
});

test("ingestTmallDirectPrimaryImages enforces bounded concurrency and deduplicates concurrent in-flight URLs", async () => {
  const png = makeValidPngBytes();
  const metas = Array.from({ length: 24 }, (_, idx) => ({
    itemId: String(50000 + idx),
    title: `商品${idx}`,
    priceText: "199.00",
    productUrl: `https://detail.tmall.com/item.htm?id=${50000 + idx}`,
    // 12 distinct URLs shared across 24 items
    imageUrl: `https://img.alicdn.com/concurrent-${idx % 12}.png`,
  }));
  let inflight = 0;
  let peakInflight = 0;
  let totalFetches = 0;
  const res = await ingestTmallDirectPrimaryImages({
    baseUrl: "http://127.0.0.1:3000",
    shopName: "天猫测试旗舰店",
    snapshotDate: "2026-12-23",
    items: metas,
    concurrency: 6,
    imageRequest: async () => {
      totalFetches += 1;
      inflight += 1;
      if (inflight > peakInflight) peakInflight = inflight;
      await new Promise((resolve) => setTimeout(resolve, 15));
      inflight -= 1;
      return new Response(new Uint8Array(png), { status: 200 });
    },
    request: async (_url, init) => {
      const method = init?.method ?? "GET";
      if (method === "PUT") return new Response(JSON.stringify({ ok: true }), { status: 200 });
      const body = JSON.parse(String(init?.body)) as { action?: string };
      if (body.action === "init") {
        return new Response(JSON.stringify({ ok: true, upload: { id: "22222222-2222-4222-8222-222222222222" } }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true, status: "imported", batch: { id: "batch-conc-1" } }), { status: 200 });
    },
  });
  assert.equal(res.status, "imported");
  assert.equal(res.totalItems, 24);
  assert.ok(peakInflight <= 6, `peakInflight ${peakInflight} exceeded concurrency=6`);
  assert.equal(totalFetches, 12, "identical URLs across items must share one in-flight download");
});

test("vc_product_master is mounted in autoimport_rules, presentation labels, and expands child SKUs or tags granularity=spu", async () => {
  const [rulesRaw, presentationRaw] = await Promise.all([
    readFile(new URL("../backend/workflow/autoimport_rules.json", import.meta.url), "utf8"),
    readFile(new URL("../lib/imports/autoimport-presentation.ts", import.meta.url), "utf8"),
  ]);
  const rules = JSON.parse(rulesRaw) as { rules: Array<{ ruleKey: string; sources: string[] }> };
  const selfOpRule = rules.rules.find((r) => r.ruleKey === "jd-self-operated-daily");
  assert.ok(selfOpRule?.sources.includes("vc_product_master"));
  assert.match(presentationRaw, /vc_product_master:\s*"VC 自营商品主档"/);

  // SPU-only wareList row -> explicit granularity: "spu", preserves spuId
  const spuOnly = expandJdVcWareProductRows({
    productId: "1000888999",
    wareName: "志高商用切片机",
    brandVO: { brandName: "志高" },
    jdPrice: "1599.00",
    skuNum: 2,
  });
  assert.equal(spuOnly.length, 1);
  assert.equal(spuOnly[0]?.spuId, "1000888999");
  assert.equal(spuOnly[0]?.skuId, "");
  assert.equal(spuOnly[0]?.granularity, "spu");

  // wareList row with nested skuList -> expands to SKU-level rows with granularity: "sku"
  const expanded = expandJdVcWareProductRows({
    productId: "1000888999",
    wareName: "志高商用切片机",
    brandVO: { brandName: "志高" },
    jdPrice: "1599.00",
    skuList: [
      { skuId: "2000111", skuName: "切片机2.5mm", jdPrice: "1599.00" },
      { skuId: "2000222", skuName: "切片机3.5mm", jdPrice: "1699.00" },
    ],
  });
  assert.equal(expanded.length, 2);
  assert.deepEqual(
    expanded.map((r) => ({ spuId: r.spuId, skuId: r.skuId, granularity: r.granularity, priceCents: r.priceCents })),
    [
      { spuId: "1000888999", skuId: "2000111", granularity: "sku", priceCents: 159900 },
      { spuId: "1000888999", skuId: "2000222", granularity: "sku", priceCents: 169900 },
    ],
  );
});

test("cs_manager daily schedule forwards `now`, refreshes 7d rolling window even when yesterday has rows, and partitions non-contiguous ranges safely", async () => {
  const { runJdProductsAutoimportTask } = await import("../tools/autoimport/jd-products-runner");
  const { partitionJdCsImportRanges, resolveCsManagerFetchDates } = await import("../tools/jd-cs-manager-export");

  const fixedNow = new Date("2026-12-23T10:00:00+08:00"); // yesterday = 2026-12-22
  let receivedNow: Date | undefined;
  let receivedRolling: boolean | undefined;
  let receivedDates: readonly string[] = [];

  await runJdProductsAutoimportTask(
    {
      logicalRunId: "33333333-3333-4333-8333-333333333333",
      attemptId: "44444444-4444-4444-8444-444444444444",
      ruleKey: "jd-products-equipment-daily",
      chain: "jd_products",
      accountKey: "jd-yiyong-director",
      planDate: "2026-12-23",
      sources: ["cs_manager"],
      completedSources: [],
      scope: "daily",
    },
    {
      root: process.cwd(),
      now: fixedNow,
      store: {
        storeKey: "jd-yiyong-director",
        accountLabel: "志高亿用-总监",
        platform: "京东",
        shopName: "志高商用设备旗舰店",
        shopId: "701455",
        enabled: true,
        browser: {
          executablePath: "/unused/chrome",
          userDataDir: "/unused/profile",
          profileName: "Default",
          profileDir: "/unused/profile/Default",
          debugPort: 9403,
          downloadDir: "/unused/downloads",
        },
      } as never,
      // Even when yesterday (2026-12-22) is already in coveredDates and missingDates is [], daily schedule must refresh!
      readCsManagerCoverage: (async () => ({ coveredDates: ["2026-12-22"], missingDates: [] })) as never,
      runCsManager: (async (opts: { dates: readonly string[]; now?: Date; rollingRefresh?: boolean }) => {
        receivedDates = opts.dates;
        receivedNow = opts.now;
        receivedRolling = opts.rollingRefresh;
        return { status: "imported", batchId: "batch-cs-refresh", rowCount: 21, batches: [] };
      }) as never,
      report: async () => undefined,
      heartbeat: async () => undefined,
    },
  );

  assert.equal(receivedNow, fixedNow);
  assert.equal(receivedRolling, true);
  assert.deepEqual(receivedDates, ["2026-12-22"]);
  assert.deepEqual(
    resolveCsManagerFetchDates(receivedDates, { now: receivedNow, rollingRefresh: receivedRolling }),
    ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20", "2026-12-21", "2026-12-22"],
  );

  // Non-contiguous backfill dates must partition into separate contiguous segments so middle days are never wiped
  const segments = partitionJdCsImportRanges("志高商用设备旗舰店", ["2026-12-10", "2026-12-15"], {
    promotedRows: [["2026-12-10", "ORD1"]],
    recommendedRows: [],
    receptionRows: [
      ["2026-12-10", "店铺合计"],
      ["2026-12-15", "店铺合计"],
    ],
  });
  assert.deepEqual(
    segments.map((s) => [s.startDate, s.endDate, s.steps[0]?.rows.length, s.steps[2]?.rows.length]),
    [
      ["2026-12-10", "2026-12-10", 1, 1],
      ["2026-12-15", "2026-12-15", 0, 1],
    ],
  );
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
