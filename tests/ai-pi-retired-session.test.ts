import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { PI_RETIRED_LABEL, piSessionStateLabel } from "../app/ai-pi-agent-view";

test("retired-host sessions are labelled read-only instead of by their last operation", () => {
  assert.equal(piSessionStateLabel({ status: "frozen", latestOperationStatus: "succeeded", retired: true }), PI_RETIRED_LABEL);
  assert.equal(piSessionStateLabel({ status: "frozen", retired: false }), "环境已冻结");
  assert.equal(piSessionStateLabel({ status: "idle", latestOperationStatus: "succeeded" }), "已完成");
});

test("only retired sessions keep loading history while frozen; ordinary frozen sessions are still cleared", async () => {
  const source = await readFile(new URL("../app/ai-pi-agent-view.tsx", import.meta.url), "utf8");
  assert.match(source, /\["frozen", "revoked"\]\.includes\(effective\.status\) && !effective\.retired\) \{\s*reset\(\);\s*setDetail\(\{ session: effective, operations: \[\], files: \[\] \}\)/);
  // The retired banner offers only a new conversation, never "关闭环境" (no environment exists on the new host).
  const banner = source.slice(source.indexOf("ai-pi-retired-banner"), source.indexOf(") : budgetExceeded ? ("));
  assert.match(banner, /新建对话/);
  assert.doesNotMatch(banner, /关闭环境|closeCodexEnvironment/);
  // Composer and workspace stay disabled: retired sessions are still "frozen".
  assert.match(source, /const frozen = forbidden \|\| \["frozen", "revoked", "unknown"\]\.includes/);
});
