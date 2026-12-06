import assert from "node:assert/strict";
import test from "node:test";
import { assertJackyunHistoricalSnapshotEvidence, assertJackyunSnapshotEvidence,
  jackyunExportFirstPolicyVersion, type JackyunCurrentSnapshotEvidence } from "../lib/jackyun/run-contract";
import { jackyunDjangoImportReceipt } from "../lib/jackyun/django-import-receipt";
import { stableRowCount, type QueryRefreshTracking } from "../tools/jackyun-browser-controller";
import type { BrowserAutomationClient } from "../lib/jackyun/cdp-client";

const at = (seconds: number) => new Date(Date.UTC(2026, 8, 6, 1, 0, seconds)).toISOString();
const currentEvidence: JackyunCurrentSnapshotEvidence = { version: 1, module: "inventory", runId: "test-run",
  source: "current_query", targetDate: "2026-09-06", queryIntentAt: at(2), queryRefreshSource: "module_network_request",
  queryRefreshCompletedAt: at(3), tableStableAt: at(4) };
test("live captures cannot claim yesterday, cross midnight, or enter the historical protocol", () => {
  const expected = { module: "inventory" as const, runId: "test-run", snapshotDate: "2026-09-06", policyVersion: jackyunExportFirstPolicyVersion,
    navigationIntentAt: at(1), exportIntentAt: at(5) };
  assert.doesNotThrow(() => assertJackyunSnapshotEvidence(currentEvidence, expected));
  assert.throws(() => assertJackyunSnapshotEvidence(currentEvidence, { ...expected, snapshotDate: "2026-09-05" }));
  assert.throws(() => assertJackyunSnapshotEvidence({ ...currentEvidence, tableStableAt: "2026-09-06T16:00:01Z" }, expected));
  assert.throws(() => assertJackyunHistoricalSnapshotEvidence(currentEvidence, expected));
  assert.throws(() => assertJackyunSnapshotEvidence(currentEvidence, { ...expected, policyVersion: "2026-08-06.2" }));
  assert.throws(() => assertJackyunSnapshotEvidence({ ...currentEvidence, module: "inventory_age" }, expected));
});
test("Django returned content batches support a duplicate with different XLSX bytes", () => {
  const incoming = "a".repeat(64);
  const response = { ok: true, status: "duplicate", batch: { id: `products:${"b".repeat(64)}`, sourceKey: "products",
    status: "completed", totals: { rawFileHash: "c".repeat(64), contentHash: "d".repeat(64) } } };
  const receipt = jackyunDjangoImportReceipt("products", incoming, response);
  assert.equal(receipt.batchId, response.batch.id);
  assert.equal(receipt.inputSha256, incoming);
  assert.throws(() => jackyunDjangoImportReceipt("combos", incoming, response));
  assert.throws(() => jackyunDjangoImportReceipt("products", incoming, { ...response, status: "imported" }));
  assert.throws(() => jackyunDjangoImportReceipt("products", incoming, { ...response, batch: { ...response.batch, totals: {} } }));
});
test("current inventory still requires a completed module network query", async () => {
  const tracking: QueryRefreshTracking = { token: "test-query", module: "inventory", queryIntentAt: at(1), currentCapture: true,
    pageProbeArmed: true, pageStartedAt: at(2), pageCompletedAt: at(3) };
  const client = { send: async () => ({ result: { value: { text: "共 20000 条", gridTotals: [20000], anyGridLoading: false, probes: [] } } }) } as unknown as BrowserAutomationClient;
  const policy = { browser: { tableStableTimeoutMs: 1000, pageTimeoutMs: 1000, stableSamples: 2, pollIntervalMs: 1, fastPollIntervalMs: 1 } } as Parameters<typeof stableRowCount>[1];
  await assert.rejects(stableRowCount(client, policy, [], tracking));
  tracking.networkStartedAt = at(2); tracking.networkCompletedAt = at(3);
  assert.equal(await stableRowCount(client, policy, [], tracking), 20000);
});
