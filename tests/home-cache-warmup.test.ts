import assert from "node:assert/strict";
import { test } from "node:test";
import {
  HOME_WARMUP_INTERVAL_MS,
  HOME_WARMUP_PATHS,
  resetHomeWarmupForTest,
  shouldWarmHome,
  warmHomeCaches,
} from "../worker/home-cache-warmup";

// 2026-12-01 10:00 Asia/Shanghai
const DAYTIME = Date.UTC(2026, 11, 1, 2, 0, 0);
// 2026-12-01 03:00 Asia/Shanghai
const NIGHT = Date.UTC(2026, 11, 0, 19, 0, 0);

test("home warm-up runs only in daytime, outside boot warm-up, at most every interval", () => {
  assert.equal(shouldWarmHome(DAYTIME, 0, false), true);
  assert.equal(shouldWarmHome(NIGHT, 0, false), false);
  assert.equal(shouldWarmHome(DAYTIME, 0, true), false);
  assert.equal(shouldWarmHome(DAYTIME, DAYTIME - HOME_WARMUP_INTERVAL_MS + 1, false), false);
  assert.equal(shouldWarmHome(DAYTIME, DAYTIME - HOME_WARMUP_INTERVAL_MS, false), true);
});

test("home warm-up replays the default home requests on the loopback host and tolerates failures", async () => {
  resetHomeWarmupForTest();
  const seen: Array<{ url: string; host: string | null; method: string }> = [];
  const scheduled = new Request("http://127.0.0.1:3000/_teruisi/local/market-annotation-scheduled", {
    method: "POST",
    headers: { host: "127.0.0.1:3000" },
  });
  const first = await warmHomeCaches(scheduled, async (request) => {
    seen.push({ url: request.url, host: request.headers.get("host"), method: request.method });
    if (seen.length === 2) throw new Error("flow down");
    return new Response("{}", { status: 200 });
  }, { now: DAYTIME });
  assert.deepEqual(first, { warmed: 2 });
  assert.deepEqual(seen.map((row) => row.url), HOME_WARMUP_PATHS.map((path) => `http://127.0.0.1:3000${path}`));
  assert.ok(seen.every((row) => row.method === "GET" && row.host === "127.0.0.1:3000"));
  const second = await warmHomeCaches(scheduled, async () => new Response("{}"), { now: DAYTIME + 60_000 });
  assert.deepEqual(second, { skipped: true });
});
