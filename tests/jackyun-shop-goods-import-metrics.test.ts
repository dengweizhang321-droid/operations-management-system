import assert from "node:assert/strict";
import test from "node:test";

import { prepareNormalizedNetshopImport } from "../lib/netshop/normalized-import";

const header = "平台,网店名称,网店商品ID,网店SKU_ID,网店规格编码,货品编号,货品名称,规格,固定成本价,可销库存,状态,平台编码,网店售价,网店库存,匹配状态";
const line = "京东,京东-志高店,3703268510940659882,3703268510940659883,12345678901234567890,G1,货1,规格,,,已上架,2,1349.0000,5,已匹配";

function csv() {
  const bytes = new TextEncoder().encode(`\uFEFF${header}\n${line}\n`);
  return { bytes, fileName: "jackyun_shop_goods_2026-12-21.csv", fileSizeBytes: bytes.length };
}

test("jackyun shop goods identifiers never become numeric metrics", async () => {
  const result = await prepareNormalizedNetshopImport({
    ...csv(), source: "jackyun_shop_goods", platform: "吉客云", shopName: "吉客云网店商品", snapshotDate: "2026-12-21",
  });
  assert.equal(result.disposition, "prepared", JSON.stringify(result.errors));
  const metrics = result.rows![0].metrics;
  for (const key of ["网店商品ID", "网店SKU_ID", "网店规格编码", "货品编号", "平台编码"]) assert.ok(!(key in metrics), key);
  for (const value of Object.values(metrics)) {
    if (typeof value === "number") assert.ok(Math.abs(value) <= Number.MAX_SAFE_INTEGER);
  }
  assert.equal(metrics["网店库存"], 5);
  assert.equal(result.rows![0].raw["网店商品ID"], "3703268510940659882");
});

test("other sources keep reading every numeric-looking cell as a metric", async () => {
  const bytes = new TextEncoder().encode("\uFEFF商品ID,商品名称,销量\n3703268510940659882,测,5\n");
  const result = await prepareNormalizedNetshopImport({
    bytes, fileName: "x-2026-12-21.csv", fileSizeBytes: bytes.length, source: "jd_product_master", platform: "京东", shopName: "甲店", snapshotDate: "2026-12-21",
  });
  assert.equal(result.disposition, "prepared", JSON.stringify(result.errors));
  assert.ok("商品ID" in result.rows![0].metrics);
});
