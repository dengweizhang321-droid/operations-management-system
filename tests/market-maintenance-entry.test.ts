import assert from "node:assert/strict";
import { mkdtemp, readdir, readFile, rm } from "node:fs/promises";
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
  for (const action of ["confirm_price", "commit", "commit_selected", "delete_prompt", "constructor", undefined]) assert.equal(marketMaintenanceDomain({ action }), undefined);
  assert.equal(marketMaintenanceDomain({ action: "save_subcategory_settings", renames: [], additions: ["A"] }), "master");
  for (const renames of [undefined, [{ from: "A", to: "B" }]]) assert.equal(marketMaintenanceDomain({ action: "save_subcategory_settings", renames }), undefined);
});

test("the tool previews by default, pages to the end, and keeps one run id while hiding", async () => {
  const directory = await mkdtemp(path.join(tmpdir(), "market-maintenance-"));
  const sent: Array<Record<string, unknown>> = [];
  let remaining = 3;
  const request = (async (target: string, init: RequestInit) => {
    assert.equal(target, url);
    assert.equal(new Headers(init.headers).get("x-teruisi-market-maintenance"), "1");
    const command = JSON.parse(String(init.body)) as Record<string, unknown>;
    assert.ok(marketMaintenanceDomain(command));
    sent.push(command);
    return Response.json({ result: command.action === "hide_duplicate_reviews"
      ? { hidden: 5, remaining: remaining -= 1, runId: "dup-1" } : { fillable: 2, nextAfterId: command.afterId ? null : 9 } });
  }) as typeof fetch;
  try {
    const preview = await runMarketReviewMaintenance(["backfill", "--start", "2026-09-01", "--end", "2026-12-31"], request, directory) as Record<string, unknown>;
    assert.deepEqual([preview.dryRun, preview.fillable], [true, 4]);
    assert.ok(sent.every((command) => command.dryRun === true));
    const hidden = await runMarketReviewMaintenance(["dedupe", "--category", "A", "--apply"], request, directory) as Record<string, unknown>;
    assert.deepEqual([hidden.hidden, sent.at(-1)?.runId], [15, "dup-1"]);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("prompts, trial and rerecognize write only through the maintenance path", async () => {
  const directory = await mkdtemp(path.join(tmpdir(), "market-maintenance-"));
  const sent: string[] = [];
  const review = { id: "r1", version: 1, skuCode: "1", productName: "n", brand: "b", sourceImageUrl: "https://img10.360buyimg.com/a.jpg",
    imageContentSha256: "a", status: "review_pending", reviewedBy: "", aiSegment: "其他", reviewedSegment: "", reviewedPriceType: "", reviewedImagePriceCents: null };
  const request = (async (target: string, init?: RequestInit) => {
    if (init?.method !== "POST") {
      return Response.json(target.includes("view=workspace") ? { prompts: [] } : { items: [review], itemPagination: { pageCount: 1 } });
    }
    assert.equal(target, url);
    const command = JSON.parse(String(init.body)) as Record<string, unknown>;
    assert.ok(marketMaintenanceDomain(command), String(command.action));
    sent.push(String(command.action));
    // Without a passed accuracy run Django accepts an activation only as a recorded administrator decision.
    if (command.action === "activate_prompt") assert.ok(command.explicitOverride === true && String(command.reason).length >= 6);
    return Response.json({ result: { id: "p1", segment: "其他", rejected: 1 } });
  }) as typeof fetch;
  const category = ["--category", "商用净水设备"];
  try {
    for (const argv of [["prompts", ...category], ["trial", ...category, "--model", "m"], ["rerecognize", ...category]]) await runMarketReviewMaintenance(argv, request, directory);
    assert.deepEqual(sent, []);
    for (const argv of [["prompts", ...category], ["prompts", "--rollback", "p0"], ["trial", ...category, "--model", "m"], ["rerecognize", ...category]]) {
      await runMarketReviewMaintenance([...argv, "--apply"], request, directory);
    }
    assert.deepEqual(sent, ["save_subcategory_settings", "create_prompt", "activate_prompt", "rollback_prompt", "trial_prompt", "reject_reviews"]);
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("a trial stops after three failures in a row and keeps the reason in its receipt", async () => {
  const directory = await mkdtemp(path.join(tmpdir(), "market-maintenance-"));
  let calls = 0;
  const items = Array.from({ length: 10 }, (_, index) => ({ id: `r${index}`, version: 1, skuCode: String(index), productName: "n", brand: "b",
    sourceImageUrl: "https://img10.360buyimg.com/a.jpg", imageContentSha256: String(index), status: "review_pending", reviewedBy: "", aiSegment: "其他",
    reviewedSegment: "", reviewedPriceType: "", reviewedImagePriceCents: null }));
  const request = (async (_target: string, init?: RequestInit) => {
    if (init?.method !== "POST") return Response.json({ items, itemPagination: { pageCount: 1 } });
    calls += 1;
    return Response.json({ error: "限流" }, { status: 503 });
  }) as typeof fetch;
  try {
    await assert.rejects(runMarketReviewMaintenance(["trial", "--category", "商用净水设备", "--model", "m", "--apply"], request, directory), /连续 3 次试跑失败.*限流/);
    assert.equal(calls, 3);
    const [name] = await readdir(directory);
    const saved = JSON.parse(await readFile(path.join(directory, name!), "utf8")) as { pages: Array<{ changed: boolean; after: { failure: string } }> };
    assert.deepEqual(saved.pages.map((page) => [page.changed, page.after.failure]), Array(3).fill([false, "限流"]));
  } finally { await rm(directory, { recursive: true, force: true }); }
});
