import assert from "node:assert/strict";
import test from "node:test";

import {
  beginNetworkActivity,
  endNetworkActivity,
  getActiveNetworkCount,
  subscribeNetworkActivity,
} from "../lib/http/network-activity";
import {
  clearViewCache,
  readViewSnapshot,
  syncViewCachePrincipal,
  writeViewSnapshot,
} from "../lib/http/view-cache";

test("network activity counter tracks concurrent requests without going negative", () => {
  const seen: number[] = [];
  const unsubscribe = subscribeNetworkActivity((count) => seen.push(count));
  try {
    assert.equal(getActiveNetworkCount(), 0);
    beginNetworkActivity();
    beginNetworkActivity();
    assert.equal(getActiveNetworkCount(), 2);
    endNetworkActivity();
    endNetworkActivity();
    endNetworkActivity();
    assert.equal(getActiveNetworkCount(), 0);
    assert.deepEqual(seen, [0, 1, 2, 1, 0, 0]);
  } finally {
    unsubscribe();
  }
});

test("view snapshot cache enforces principal isolation and bounded LRU capacity", () => {
  clearViewCache();
  const alice = JSON.stringify(["alice@example.com", "admin", false, "Alice"]);
  const bob = JSON.stringify(["bob@example.com", "viewer", true, "Bob"]);

  writeViewSnapshot(alice, "bi-cockpit", "range=month", { total: 100 });
  assert.deepEqual(readViewSnapshot<{ total: number }>(alice, "bi-cockpit", "range=month")?.value, { total: 100 });

  // Switching principal immediately evicts previous principal's snapshots.
  syncViewCachePrincipal(bob);
  assert.equal(readViewSnapshot(alice, "bi-cockpit", "range=month"), null);

  for (let index = 0; index < 30; index += 1) {
    writeViewSnapshot(bob, "sales-summary", `k-${index}`, { index });
  }
  assert.equal(readViewSnapshot(bob, "sales-summary", "k-0"), null);
  assert.deepEqual(readViewSnapshot<{ index: number }>(bob, "sales-summary", "k-29")?.value, { index: 29 });

  clearViewCache();
});
