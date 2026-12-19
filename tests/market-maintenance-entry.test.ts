import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { isMarketMaintenanceRequest, marketMaintenanceDomain } from "../lib/market/maintenance-contract";
import { runMarketReviewMaintenance } from "../tools/market-review-maintenance";
import { evaluateSameOriginWriteGate } from "../worker/same-origin-write-gate";

const url = "http://127.0.0.1:3000/api/market/maintenance";

test("only the exact maintenance path passes the gate; the general market paths stay protected", () => {
  const write = (target: string) => evaluateSameOriginWriteGate(new Request(target, { method: "POST" }));
  assert.equal(write(url), null);
  for (const other of [`${url}/x`, "http://127.0.0.1:3000/api/market/master", "http://127.0.0.1:3000/api/market/annotations"]) {
    assert.equal(write(other)?.status, 403, other);
  }
});

test("the route refuses other websites and requests without its header before doing anything", async () => {
  for (const headers of [{}, { "x-teruisi-market-maintenance": "1", origin: "https://evil.example" }, { "x-teruisi-market-maintenance": "1", "sec-fetch-site": "cross-site" }]) {
    assert.equal(isMarketMaintenanceRequest(new Headers(headers as Record<string, string>)), false);
  }
  assert.equal(isMarketMaintenanceRequest(new Headers({ "x-teruisi-market-maintenance": "1" })), true);
  const route = await readFile(new URL("../app/api/market/maintenance/route.ts", import.meta.url), "utf8");
  assert.ok(route.indexOf("isMarketMaintenanceRequest(request.headers)") < route.indexOf('requireAppPrincipal(["admin"])'));
  for (const action of ["confirm_price", "commit", "activate_prompt", "constructor", undefined]) assert.equal(marketMaintenanceDomain(action), undefined);
});

test("the tool previews by default, pages to the end, and keeps one run id while hiding", async () => {
  const directory = await mkdtemp(path.join(tmpdir(), "market-maintenance-"));
  const sent: Array<Record<string, unknown>> = [];
  let remaining = 3;
  const request = (async (target: string, init: RequestInit) => {
    assert.equal(target, url);
    assert.equal(new Headers(init.headers).get("x-teruisi-market-maintenance"), "1");
    const command = JSON.parse(String(init.body)) as Record<string, unknown>;
    assert.ok(marketMaintenanceDomain(command.action));
    sent.push(command);
    return Response.json({ result: command.action === "hide_duplicate_reviews"
      ? { hidden: 5, remaining: remaining -= 1, runId: "dup-1" } : { fillable: 2, nextAfterId: command.afterId ? null : 9 } });
  }) as typeof fetch;
  try {
    const preview = await runMarketReviewMaintenance(["backfill", "--start", "2026-09-01", "--end", "2026-12-31"], request, directory);
    assert.deepEqual([preview.dryRun, preview.fillable], [true, 4]);
    assert.ok(sent.every((command) => command.dryRun === true));
    const hidden = await runMarketReviewMaintenance(["dedupe", "--category", "A", "--apply"], request, directory);
    assert.deepEqual([hidden.hidden, sent.at(-1)?.runId], [15, "dup-1"]);
  } finally { await rm(directory, { recursive: true, force: true }); }
});
