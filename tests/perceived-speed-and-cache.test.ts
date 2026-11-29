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

test("view snapshot cache persists across in-memory reload via sessionStorage with strict principal isolation", () => {
  const backing = new Map<string, string>();
  const fakeStorage: Storage = {
    get length() { return backing.size; },
    clear() { backing.clear(); },
    getItem(key: string) { return backing.has(key) ? backing.get(key)! : null; },
    key(index: number) { return Array.from(backing.keys())[index] ?? null; },
    removeItem(key: string) { backing.delete(key); },
    setItem(key: string, value: string) { backing.set(key, value); },
  };
  const previousWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = { sessionStorage: fakeStorage };
  try {
    clearViewCache();
    const alice = JSON.stringify(["alice@example.com", "admin", false, "Alice"]);
    const bob = JSON.stringify(["bob@example.com", "viewer", true, "Bob"]);

    writeViewSnapshot(alice, "bi-cockpit", "range=month", { total: 520 }, 300_000);
    assert.equal(backing.size, 1);

    // 模拟同会话 F5 刷新后内存缓存清空，但 sessionStorage 保留 Alice 的快照。
    const savedRaw = Array.from(backing.entries());
    clearViewCache();
    for (const [k, v] of savedRaw) backing.set(k, v);

    // 同账号 Alice 落定时应从 sessionStorage 恢复快照。
    syncViewCachePrincipal(alice);
    assert.deepEqual(readViewSnapshot<{ total: number }>(alice, "bi-cockpit", "range=month")?.value, { total: 520 });

    // 切换到 Bob 时，Alice 的 sessionStorage 快照必须被立刻清空，绝不泄露。
    syncViewCachePrincipal(bob);
    assert.equal(backing.size, 0);
    assert.equal(readViewSnapshot(alice, "bi-cockpit", "range=month"), null);

    // 显式退出（空身份）清空所有快照。
    writeViewSnapshot(bob, "bi-flow", "range=month", { visitors: 99 }, 300_000);
    assert.equal(backing.size, 1);
    syncViewCachePrincipal("");
    assert.equal(backing.size, 0);
  } finally {
    clearViewCache();
    if (previousWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = previousWindow;
    }
  }
});
