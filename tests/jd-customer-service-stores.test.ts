import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import * as XLSX from "xlsx";
import type { Page } from "playwright-core";
import { customerServiceStore, customerServiceStoreContextError, jdCustomerServiceStores, resolveCustomerServiceImportShop } from "../lib/jd/customer-service-stores";
import { customerServicePeriod } from "../lib/jd/customer-service-workflow";
import { assertCustomerServiceShop } from "../tools/jd-customer-service-export";
import { buildCustomerServiceDailyFiles } from "../tools/jd-customer-service-daily-files";
import { importCustomerServiceDay, verifyCustomerServiceBatch } from "../tools/jd-customer-service-import";

test("四店身份精确匹配原注册表，缺省仅兼容设备店，未知/重复头不回退", async () => {
  const registry = JSON.parse(await readFile(new URL("../config/jd-store-accounts.json", import.meta.url), "utf8"));
  for (const store of jdCustomerServiceStores) {
    const actual = registry.stores.filter((item: {storeKey: string}) => item.storeKey === store.storeKey);
    assert.equal(actual.length, 1);
    assert.equal(actual[0].shopId, store.shopId);
    assert.equal(actual[0].shopName, store.shopName);
    for (const other of jdCustomerServiceStores) {
      assert.equal(customerServiceStoreContextError(store.storeKey, other.storeKey) === null, store === other);
    }
  }
  assert.equal(customerServiceStore().storeKey, jdCustomerServiceStores[0].storeKey);
  assert.ok(customerServiceStoreContextError(undefined, jdCustomerServiceStores[1].storeKey));
  for (const value of [null, "", "../other", "unknown", [jdCustomerServiceStores[0].storeKey]]) {
    assert.throws(() => customerServiceStore(value));
    assert.ok(customerServiceStoreContextError(value));
  }
});

test("客服页头必须是选定店铺，另一注册店铺也必须失败关闭", async () => {
  for (const expected of jdCustomerServiceStores) for (const actual of jdCustomerServiceStores) {
    const header = { filter() { return this; }, waitFor: async () => {}, count: async () => 1,
      getAttribute: async () => actual.shopName, innerText: async () => actual.shopName };
    const page = { url: () => "https://shop.jd.com/jdm/kefu/kf-manage-lite/#/UtilsSetting/ChatLog", locator: () => header } as unknown as Page;
    if (expected === actual) await assertCustomerServiceShop(page, false, expected.storeKey);
    else await assert.rejects(assertCustomerServiceShop(page, false, expected.storeKey), /IDENTITY_MISMATCH/);
  }
});

test("共用客服名称不改写显式店铺；每店导入及精确回查拒绝跨店回执", async () => {
  const book = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(book, XLSX.utils.aoa_to_sheet([
    ["咨询时间", "客服", "顾客", "cid"], ["2026-10-07 10:00:00", "志高厨电-合成", "synthetic", "fixture"],
  ]), "会话");
  const bytes = new Uint8Array(XLSX.write(book, { type: "array", bookType: "xlsx" }));
  const log = new TextEncoder().encode("/*****************以下为一通会话************************************/\nsynthetic 2026-10-07 10:00:00\n合成内容\n");
  const period = customerServicePeriod(new Date("2026-10-08T01:00:00Z"));
  assert.throws(() => resolveCustomerServiceImportShop("旧交互店铺", undefined), /STORE_REQUIRED/);
  for (const store of jdCustomerServiceStores) {
    assert.equal(resolveCustomerServiceImportShop(store.shopName, store.storeKey), store.shopName);
    assert.throws(() => resolveCustomerServiceImportShop("另一店铺", store.storeKey));
    const day = buildCustomerServiceDailyFiles(bytes, log, period, store.storeKey).files[0];
    const batch = { id: `cs_${"a".repeat(64)}`, fileHash: "b".repeat(64), shopName: store.shopName,
      status: "completed", completedAt: "2026-10-08T01:00:00Z", conversationCount: day.conversationCount,
      matchedCount: day.summary.matchedCount + day.summary.timeOnlyMatchedCount, sessionOnlyCount: day.summary.sessionOnlyCount,
      chatOnlyCount: day.summary.chatOnlyCount, ambiguousCount: day.summary.ambiguousCount, warningTotalCount: 0 };
    let calls = 0;
    const request = (async (_url, init) => {
      calls++;
      const form = init?.body as FormData;
      assert.equal(form.get("storeKey"), store.storeKey);
      assert.equal(resolveCustomerServiceImportShop(String(form.get("shopName")), form.get("storeKey")), store.shopName);
      return Response.json({ ok: true, status: "imported", batch }, { status: 201 });
    }) as typeof fetch;
    const proof = await importCustomerServiceDay(day, "http://localhost:3000", request, store.storeKey);
    assert.equal(calls, 1);
    const history = (shopName: string) => (async () => Response.json({ items: [{ ...batch, shopName }],
      pagination: { page: 1, pageSize: 100, total: 1, returned: 1, truncated: false } })) as typeof fetch;
    await verifyCustomerServiceBatch(proof, "http://localhost:3000", history(store.shopName), store.storeKey);
    for (const other of jdCustomerServiceStores.filter(item => item !== store)) {
      await assert.rejects(verifyCustomerServiceBatch(proof, "http://localhost:3000", history(other.shopName), store.storeKey), /IDENTITY_MISMATCH/);
      await assert.rejects(verifyCustomerServiceBatch(proof, "http://localhost:3000", history(other.shopName), other.storeKey), /IDENTITY_MISMATCH/);
    }
    await assert.rejects(importCustomerServiceDay(day, "http://localhost:3000", (async () => Response.json({ ok: true, status: "imported", batch: { ...batch, shopName: "wrong" } }, { status: 201 })) as typeof fetch, store.storeKey), /IDENTITY_MISMATCH/);
  }
});

