import assert from "node:assert/strict";
import test from "node:test";

import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { failureCode } from "../tools/autoimport/failure-reason";
import { collectHotKeywordDays, openSoarTab } from "../tools/jdsz-hot-keywords-export";
import { collectRankLocateDays } from "../tools/jdsz-shop-insights-export";

const never = () => new Promise<never>(() => undefined);

test("页面内请求不回应时按来源报 REQUEST_TIMEOUT，正常结果原样返回", async () => {
  assert.equal(await withJdPageRequestTimeout("JDSZ_RANK_LOCATE", Promise.resolve(7), 50), 7);
  const error = await withJdPageRequestTimeout("JDSZ_RANK_LOCATE", never(), 10).catch((e: unknown) => e);
  assert.equal(failureCode("JD_PRODUCTS", "RANK_LOCATE", error), "JD_PRODUCTS_RANK_LOCATE_REQUEST_TIMEOUT");
});

test("采集总时限到点后先关浏览器，等采集清理完再报 TOTAL_TIMEOUT", async () => {
  const events: string[] = [];
  let reject: (error: Error) => void = () => undefined;
  const run = withJdCollectDeadline("JD_CS_MANAGER", 9423, async () => {
    try {
      await new Promise((_resolve, fail) => { reject = fail; });
    } finally {
      events.push("cleanup");
    }
  }, { timeoutMs: 10, settleMs: 1_000, closeBrowser: async (port) => { events.push(`close:${port}`); reject(new Error("Target closed")); } });
  const error = await run().catch((e: unknown) => e);
  events.push("released");
  assert.deepEqual(events, ["close:9423", "cleanup", "released"]);
  assert.equal(failureCode("JD_PRODUCTS", "CS_MANAGER", error), "JD_PRODUCTS_CS_MANAGER_TOTAL_TIMEOUT");
});

test("采集总时限：关不掉浏览器也会释放；未到点时结果和报错原样返回且不关浏览器", async () => {
  await assert.rejects(withJdCollectDeadline("JDSZ_HOT_KEYWORDS", 1, never, { timeoutMs: 5, settleMs: 10, closeBrowser: never })(), /^Error: JDSZ_HOT_KEYWORDS_TOTAL_TIMEOUT/);
  const closeBrowser = async () => { throw new Error("must not close"); };
  assert.equal(await withJdCollectDeadline("X", 1, async () => 3, { timeoutMs: 1_000, closeBrowser })(), 3);
  await assert.rejects(withJdCollectDeadline("X", 1, async () => { throw new Error("own"); }, { timeoutMs: 1_000, closeBrowser })(), /own/);
});

function soarPage(clicks: Array<"ok" | "blocked">, onClick: (n: number) => void) {
  let n = 0;
  const tab = {
    first: () => tab,
    click: async () => {
      n += 1;
      onClick(n);
      if (clicks[n - 1] === "blocked") throw new Error("Timeout 10000ms exceeded");
    },
    evaluate: async () => "div#mask.modal",
  };
  return { page: { getByText: () => tab, waitForTimeout: async () => undefined } as unknown as Parameters<typeof openSoarTab>[0], count: () => n };
}

test("飙升榜页签：第一次没发出请求就再点一次，两种失败用不同错误码", async (t) => {
  t.mock.method(console, "warn", () => undefined);
  let sent = false;
  const once = soarPage(["ok"], () => { sent = true; });
  await openSoarTab(once.page, () => sent);
  assert.equal(once.count(), 1);

  sent = false;
  const twice = soarPage(["blocked", "ok"], (n) => { sent = n === 2; });
  await openSoarTab(twice.page, () => sent);
  assert.equal(twice.count(), 2);

  await assert.rejects(openSoarTab(soarPage(["blocked", "blocked"], () => undefined).page, () => false), /SOAR_TAB_CLICK_FAILED/);
  await assert.rejects(openSoarTab(soarPage(["ok", "ok"], () => undefined).page, () => false), /SOAR_CAPTURE_MISSING/);
});

test("热门关键词：5xx 单次请求重试，403 不重试；后面某天失败时保留已取完的天", async (t) => {
  t.mock.method(console, "warn", () => undefined);
  const dates = ["2026-12-06", "2026-12-07", "2026-12-08"];
  const collect = async (fail: (day: string, call: number) => string | undefined, now?: () => number) => {
    const waits: number[] = [];
    let calls = 0;
    const result = await collectHotKeywordDays({
      dates, categories: [{ key: "a" }], now,
      wait: async (ms) => { if (ms !== 700) waits.push(ms); },
      fetchList: async (day, _category, kind) => {
        const code = fail(day, calls++);
        if (code) throw new Error(code);
        return [[day, kind]];
      },
    }).catch((error: Error) => error.message);
    return { result: typeof result === "string" ? result : [result.dates.length, result.rows.length], waits, calls };
  };
  assert.deepEqual(await collect((_day, call) => call === 1 ? "JDSZ_HOT_KEYWORDS_HTTP_500" : undefined), { result: [3, 6], waits: [3_000], calls: 7 });
  // Newest first; the second day keeps failing: the first is kept, its own half-collected rows are not.
  assert.deepEqual(await collect((day) => day === dates[1] ? "JDSZ_HOT_KEYWORDS_HTTP_502" : undefined), { result: [1, 2], waits: [3_000, 8_000], calls: 5 });
  assert.deepEqual(await collect(() => "JDSZ_HOT_KEYWORDS_HTTP_500"), { result: "JDSZ_HOT_KEYWORDS_HTTP_500", waits: [3_000, 8_000], calls: 3 });
  assert.deepEqual(await collect(() => "JDSZ_HOT_KEYWORDS_HTTP_403"), { result: "JDSZ_HOT_KEYWORDS_HTTP_403", waits: [], calls: 1 });
  assert.deepEqual((await collect((day) => day === dates[1] ? "Target closed" : undefined)).result, "Target closed");
  let clock = 0;
  assert.deepEqual((await collect(() => undefined, () => (clock += 4 * 60_000))).result, [2, 4]);
});

test("热门关键词与排名定位：从新到旧取数，较早日期失败时保留较新的天，结果按日期升序", async (t) => {
  t.mock.method(console, "warn", () => undefined);
  const dates = ["2026-12-06", "2026-12-07", "2026-12-08"];
  const hot = await collectHotKeywordDays({
    dates, categories: [{ key: "a" }], wait: async () => undefined,
    fetchList: async (day, _category, kind) => {
      if (day === dates[0]) throw new Error("JDSZ_HOT_KEYWORDS_EMPTY");
      return [[day, kind]];
    },
  });
  assert.deepEqual(hot, { dates: dates.slice(1), rows: [[dates[1], "hot"], [dates[1], "soar"], [dates[2], "hot"], [dates[2], "soar"]] });

  const rank = async (failing: string, message: string) => {
    const asked: string[] = [];
    const result = await collectRankLocateDays({
      dates, wait: async () => undefined,
      fetchDay: async (day) => { asked.push(day); if (day === failing) throw new Error(message); return [[day]]; },
    }).catch((error: Error) => error.message);
    return { asked, result };
  };
  assert.deepEqual(await rank(dates[0]!, "JDSZ_RANK_LOCATE_HTTP_-407"), { asked: [...dates].reverse(), result: { dates: dates.slice(1), rows: [[dates[1]], [dates[2]]] } });
  assert.deepEqual((await rank(dates[2]!, "JDSZ_RANK_LOCATE_EMPTY")).result, "JDSZ_RANK_LOCATE_EMPTY");
  assert.deepEqual((await rank(dates[1]!, "JDSZ_RANK_LOCATE_REQUEST_TIMEOUT")).result, "JDSZ_RANK_LOCATE_REQUEST_TIMEOUT");
  assert.deepEqual((await rank(dates[1]!, "Target closed")).result, "Target closed");
});
