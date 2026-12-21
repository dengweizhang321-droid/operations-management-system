import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { JackyunHttpSession, type JackyunSession } from "../lib/jackyun/direct-http";
import { buildJackyunShopGoodsCsv, fetchJackyunShopGoods, runJackyunShopGoodsExportAndImport } from "../tools/jackyun-shop-goods-export";

type Call = { operation: string; data: Record<string, unknown>; moduleCode: string };

function fakeSession(pages: unknown[]) {
  const calls: Call[] = [];
  const http = {
    async request<T>(operation: string, data: Record<string, unknown>, moduleCode = "") {
      calls.push({ operation, data, moduleCode });
      const page = pages[calls.length - 1];
      if (page === undefined) throw new Error("unexpected extra page");
      return page as T;
    },
  } as Pick<JackyunHttpSession, "request">;
  return { http, calls };
}

const item = (n: number) => ({
  matchId: 1000 + n, shopId: 7, shopName: "京东-志高店", platValue: 2, platGoodsId: `P${n}`, platSkuId: `S${n}`, platSkuOuterId: `O${n}`,
  platSkuName: "名", platSkuPrice: "1349.0000", platSkuQuantity: 5, platGoodsStatusDesc: "已上架", matchStatusStr: "已匹配",
  erpGoodsNo: `G${n}`, erpGoodsName: `货${n}`, erpSkuName: "规格",
});

test("shop goods are read through the signed shopGoods operation, page by page", async () => {
  const full = Array.from({ length: 200 }, (_, i) => item(i));
  const { http, calls } = fakeSession([{ data: full }, { data: [item(900)] }]);
  const rows = await fetchJackyunShopGoods(http);
  assert.equal(rows.length, 201);
  assert.deepEqual(calls.map((c) => [c.operation, c.moduleCode, c.data.pageIndex, c.data.pageSize]), [
    ["shopGoods", "shop_goodsearch", 0, 200],
    ["shopGoods", "shop_goodsearch", 1, 200],
  ]);
  assert.equal(rows[200].goodsNo, "G900");
  assert.equal(rows[0].platform, "京东");
});

test("an empty list says which result fields came back", async () => {
  const { http } = fakeSession([{ data: [], pageInfo: { total: 0 } }]);
  await assert.rejects(fetchJackyunShopGoods(http), /^Error: JACKYUN_SHOP_GOODS_EMPTY: .*resultFields=data,pageInfo/);
});

test("rows without any known identity field are not read as an empty list", async () => {
  const { http } = fakeSession([{ rows: [{ foo: "1", bar: "2" }] }]);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_FIELDS_UNRECOGNIZED: rows=1; rowFields=foo,bar/);
});

test("rows are mapped from the real field names, unmatched rows are kept", async () => {
  const unmatched = { ...item(2), shopName: "京东- 特睿思官方旗舰店", erpGoodsNo: "", erpGoodsName: "", erpSkuName: "", matchStatusStr: "未匹配", platGoodsStatusDesc: "" };
  const noPrefix = { ...item(3), shopName: "丽力淘工厂", platValue: 114 };
  const { http } = fakeSession([{ data: [item(1), unmatched, noPrefix] }]);
  const rows = await fetchJackyunShopGoods(http);
  assert.equal(rows.length, 3);
  assert.equal(rows[0].platform, "京东");
  assert.equal(rows[1].platform, "京东");
  assert.equal(rows[1].shopName, "京东- 特睿思官方旗舰店");
  assert.equal(rows[1].goodsNo, "");
  assert.equal(rows[2].platform, "其他");
  const lines = buildJackyunShopGoodsCsv(rows).replace("\uFEFF", "").trim().split("\n");
  assert.equal(lines[0], "平台,网店名称,网店商品ID,网店SKU_ID,网店规格编码,货品编号,货品名称,规格,固定成本价,可销库存,状态,平台编码,网店售价,网店库存,匹配状态");
  assert.equal(lines[1], "京东,京东-志高店,P1,S1,O1,G1,货1,规格,,,已上架,2,1349.0000,5,已匹配");
  assert.equal(lines[3], "其他,丽力淘工厂,P3,S3,O3,G3,货3,规格,,,已上架,114,1349.0000,5,已匹配");
});

test("rows where no record carries erpGoodsNo are refused", async () => {
  const bare = (n: number) => ({ ...item(n), erpGoodsNo: "" });
  const { http } = fakeSession([{ data: [bare(1), bare(2)] }]);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_FIELDS_UNRECOGNIZED: rows=2; rowFields=matchId,shopId,shopName/);
});

test("one platform SKU matched to two ERP goods is two rows, not a drift", async () => {
  const { http } = fakeSession([{ data: [item(1), { ...item(1), matchId: 9001, erpGoodsNo: "G1-B" }] }]);
  const rows = await fetchJackyunShopGoods(http);
  assert.deepEqual(rows.map((row) => row.goodsNo), ["G1", "G1-B"]);
});

test("a row repeated on a later page means the pagination drifted", async () => {
  const full = Array.from({ length: 200 }, (_, i) => item(i));
  const { http } = fakeSession([{ data: full }, { data: [item(5)] }]);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_PAGINATION_CHANGED: page=1/);
});

test("an unknown response shape fails loudly", async () => {
  const { http } = fakeSession([{ list: [] }]);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_RESPONSE_UNRECOGNIZED: resultFields=list/);
});

test("a list that never ends is refused instead of importing part of it", async () => {
    const pages = Array.from({ length: 250 }, (_, p) => ({ data: Array.from({ length: 200 }, (_, i) => item(p * 200 + i)) }));
  const { http, calls } = fakeSession(pages);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_TRUNCATED/);
  assert.equal(calls.length, 250);
});

test("a rejected read keeps the HTTP status and platform codes, never the message", async () => {
  const session: JackyunSession = { accessToken: "fixture-access", refreshToken: "fixture-refresh", appkey: "fixture-app", signingSecret: "fixture-secret" };
  let seen: { url: string; moduleCode: string; body: string } | undefined;
  const client = new JackyunHttpSession(session, {
    publishSession: async () => {},
    fetch: (async (url: string, init: RequestInit) => {
      seen = { url, moduleCode: (init.headers as Record<string, string>).module_code, body: String(init.body) };
      return new Response(JSON.stringify({ code: 500, subCode: "0012", msg: "secret detail https://x" }), { status: 200, headers: { "content-type": "application/json" } });
    }) as typeof fetch,
  });
  await assert.rejects(client.request("shopGoods", { pageIndex: 0, pageSize: 200, jsonStr: {} }, "shop_goodsearch"), (error: Error) => {
    assert.equal(error.message, "JACKYUN_HTTP_REQUEST_REJECTED: status=200; code=500; subCode=0012");
    return true;
  });
  assert.equal(seen?.url, "https://web.jackyun.com/jkyun/omsapi-business/online/goods/queryPageSkuModel");
  assert.equal(seen?.moduleCode, "shop_goodsearch");
  const form = new URLSearchParams(seen?.body);
  assert.equal(form.get("jsonStr"), "{}");
  assert.ok(form.get("sign"));
});

test("the export writes the CSV and imports it through the netshop import", async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), "jackyun-shop-goods-"));
  try {
    const { http } = fakeSession([{ data: [item(1)] }]);
    let posted: FormData | undefined;
    const result = await runJackyunShopGoodsExportAndImport({
      planDate: "2026-12-21",
      runId: "autoimport-jackyun-2026-12-21",
      downloadDirectory: dir,
      withSession: (callback) => callback(http as JackyunHttpSession),
      request: (async (_url: string, init: RequestInit) => {
        posted = init.body as FormData;
        return new Response(JSON.stringify({ ok: true, status: "imported", batch: { id: "b1", rowCount: 1 } }), { status: 200 });
      }) as typeof fetch,
    });
    assert.equal(result.batchId, "b1");
    assert.equal(posted?.get("source"), "jackyun_shop_goods");
    const csv = await readFile(result.filePath, "utf8");
    assert.match(csv, /G1/);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
