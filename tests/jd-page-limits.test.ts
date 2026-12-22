import assert from "node:assert/strict";
import test from "node:test";

import { withJdCollectDeadline, withJdPageRequestTimeout } from "../lib/jd/page-limits";
import { failureCode } from "../tools/autoimport/failure-reason";
import { openSoarTab } from "../tools/jdsz-hot-keywords-export";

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
