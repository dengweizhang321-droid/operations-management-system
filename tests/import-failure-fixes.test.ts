import assert from "node:assert/strict";
import test from "node:test";

import { classifyChainItem, classifyLogicalRunStatus, isHistoryBackfillOngoing, queuedStatus } from "../lib/imports/autoimport-presentation";
import { describeJhTaskPage, settleJhTaskPage } from "../tools/jd-logistics-export";
import { downloadTmallProductWorkbook } from "../tools/tmall-direct-product-master-export";
import { readNetshopSourceDateCoverage } from "../tools/jdsz-shop-insights-export";
import { fetchTmallKeywordCoverage } from "../tools/tmall-direct-keyword-export";

test("an incomplete task list is read again and leaves numbers only; other failures stop at once", async () => {
  const records: Array<Record<string, unknown>[]> = [];
  const settle = (failures: number, code = "JD_LOGISTICS_JH_TASK_PAGE_INCOMPLETE") => {
    let reads = 0;
    return settleJhTaskPage(async () => { if (++reads <= failures) throw new Error(code); return reads; }, { wait: async () => undefined,
      record: async value => { records.push(structuredClone(value)); },
      describe: () => describeJhTaskPage({ success: true, total: 30, pages: 3, pageNum: 1, pageSize: 10, data: [{ filesName: "秘密文件", filesUrl: "https://x" }] }, { pageNum: 1, pageSize: 10 }) });
  };
  assert.equal(await settle(2), 3);
  assert.deepEqual([records.at(-1)!.length, records.at(-1)![0].rows, records.at(-1)![0].total], [2, 1, 30]);
  assert.equal(JSON.stringify(records).includes("秘密文件"), false);
  await assert.rejects(settle(4), /PAGE_INCOMPLETE/);
  records.length = 0;
  await assert.rejects(settle(1, "JD_LOGISTICS_JH_TASK_LIST_UNAVAILABLE"), /UNAVAILABLE/);
  assert.equal(records.length, 0);
});

test("a dropped connection is downloaded again at once, an answer is not", async () => {
  const file = new Uint8Array([0x50, 0x4b, 3, 4, 5]);
  const run = async (answers: Array<() => Response>) => {
    let calls = 0;
    const result = await downloadTmallProductWorkbook("https://example.invalid/a.xlsx", (async () => answers[calls++]()) as typeof fetch, async () => undefined).then(bytes => bytes.length, error => (error as Error).message);
    return [calls, result];
  };
  const drop = () => { throw new TypeError("fetch failed"); }, good = () => new Response(file);
  const cut = () => new Response(new ReadableStream({ start(controller) { controller.enqueue(file); controller.error(new TypeError("terminated")); } }));
  assert.deepEqual(await run([drop, cut, good]), [3, 5]);
  assert.deepEqual(await run([drop, drop, drop, drop, good]), [4, "fetch failed"]);
  assert.deepEqual(await run([() => new Response("", { status: 403 }), good]), [1, "天猫商品 XLSX 下载失败（HTTP 403）"]);
  assert.equal((await run([() => new Response("<html>"), good]))[0], 1);
});

test("only a backfill that merely has days left is shown as ongoing", () => {
  const run = { triggerSource: "backfill", overallStatus: "finished", finalOutcome: "partial", lastErrorClass: "TMALL_DAILY_HISTORY_GAP_REMAINING" };
  assert.equal(isHistoryBackfillOngoing(run), true);
  assert.equal(isHistoryBackfillOngoing({ ...run, lastErrorClass: "TMALL_DAILY_PROMOTION_NETWORK_FAILED" }), false);
  assert.equal(isHistoryBackfillOngoing({ ...run, triggerSource: "schedule" }), false);
  assert.equal(isHistoryBackfillOngoing({ ...run, overallStatus: "needs_human" }), false);
});

test("a queued task that may not start yet does not read as about to be claimed", () => {
  const now = Date.parse("2026-12-22T17:00:00+08:00");
  assert.equal(queuedStatus(null, now).label, "排队待认领");
  assert.equal(queuedStatus("2026-12-22T16:59:00+08:00", now).label, "排队待认领");
  assert.equal(queuedStatus("2026-12-22T09:05:00+00:00", now).label, "等待中 · 17:05 后执行");
  assert.equal(queuedStatus("2026-12-23T00:00:00+08:00", now).label, "今日已停");
  const later = "2999-01-01T00:00:00+08:00";
  assert.equal(classifyLogicalRunStatus("pending_claim", null, 5, null, later).label, "今日已停");
  assert.equal(classifyChainItem({ state: "pending", overallStatus: "pending_claim", notBeforeAt: later } as never).label, "今日已停");
});

test("batch coverage reads every page, takes a response without pagination as one, and refuses a cut list", async (t) => {
  const batch = (day: string) => ({ status: "completed", rowCount: 1, dateMin: day, dateMax: day });
  const pages: string[] = [];
  const answer = (body: (page: string) => unknown) => (async (input: unknown) => {
    const page = new URL(String(input)).searchParams.get("page")!;
    pages.push(page);
    return Response.json(body(page));
  }) as typeof fetch;
  const range = { baseUrl: "http://localhost:3000", shopName: "店", startDate: "2026-12-01", endDate: "2026-12-02" };
  const read = (request: typeof fetch) => readNetshopSourceDateCoverage({ ...range, source: "jd_hot_keywords", errorPrefix: "X", request });
  const twoPages = (page: string) => ({ items: [batch(page === "1" ? "2026-12-02" : "2026-12-01")], pagination: { truncated: page === "1" } });
  assert.deepEqual((await read(answer(twoPages))).missingDates, []);
  assert.deepEqual(pages.splice(0), ["1", "2"]);
  assert.deepEqual((await read(answer(() => ({ items: [batch("2026-12-02")] })))).missingDates, ["2026-12-01"]);
  assert.deepEqual(pages.splice(0), ["1"]);
  await assert.rejects(read(answer(() => ({ items: [], pagination: { truncated: true } }))), /X_TRUNCATED/);
  assert.equal(pages.splice(0).length, 50);
  t.mock.method(globalThis, "fetch", answer(twoPages));
  assert.deepEqual((await fetchTmallKeywordCoverage(range)).missingDates, []);
  assert.deepEqual(pages, ["1", "2"]);
});
