import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { JackyunHttpSession, type JackyunSession } from "../lib/jackyun/direct-http";
import { fetchJackyunShopGoods, runJackyunShopGoodsExportAndImport } from "../tools/jackyun-shop-goods-export";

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

const item = (n: number) => ({ goodsNo: `G${n}`, platGoodsId: `P${n}`, platSkuId: `S${n}`, shopName: "店铺", platTypeName: "京东" });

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

test("an unknown response shape fails loudly", async () => {
  const { http } = fakeSession([{ list: [] }]);
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_RESPONSE_UNRECOGNIZED: resultFields=list/);
});

test("a list that never ends is refused instead of importing part of it", async () => {
  const full = { data: Array.from({ length: 200 }, (_, i) => item(i)) };
  const { http, calls } = fakeSession(Array.from({ length: 50 }, () => full));
  await assert.rejects(fetchJackyunShopGoods(http), /JACKYUN_SHOP_GOODS_TRUNCATED/);
  assert.equal(calls.length, 50);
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
