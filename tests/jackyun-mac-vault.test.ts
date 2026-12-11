import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { writeJsonDurable, readJsonDurableOr } from "../lib/jackyun/json-file";
import { assertJackyunLoginConfig } from "../lib/jackyun/windows-dpapi";

test("assertJackyunLoginConfig accepts pure-Mac workflow-vault config and rejects invalid keys", () => {
  const valid = assertJackyunLoginConfig({
    version: 1,
    loginMode: "macos_workflow_vault",
    vaultAccountKey: "jackyun",
    tenantId: "771168",
    profileDirectory: "/Users/zhang/Library/Application Support/WorkflowVault/chrome-profiles/jackyun",
    debuggingPort: 9401,
    initialWaitMs: 30000,
    afterSubmitWaitMs: 45000,
  });
  assert.equal(valid.loginMode, "macos_workflow_vault");
  assert.equal(valid.vaultAccountKey, "jackyun");

  assert.throws(() => assertJackyunLoginConfig({
    version: 1,
    loginMode: "macos_workflow_vault",
    vaultAccountKey: "BAD KEY!",
    tenantId: "771168",
    profileDirectory: "/tmp/jackyun",
    debuggingPort: 9401,
    initialWaitMs: 30000,
    afterSubmitWaitMs: 45000,
  }));

  assert.throws(() => assertJackyunLoginConfig({
    version: 1,
    loginMode: "macos_workflow_vault",
    vaultAccountKey: "jackyun",
    tenantId: "771168",
    profileDirectory: "relative/path",
    debuggingPort: 9401,
    initialWaitMs: 30000,
    afterSubmitWaitMs: 45000,
  }));
});

test("writeJsonDurable works under macOS os.tmpdir() (/var -> /private/var)", async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), "jackyun-mac-durable-"));
  try {
    const file = path.join(dir, "state.json");
    await writeJsonDurable(file, { ok: true, mode: "mac" }, true);
    const loaded = await readJsonDurableOr<Record<string, unknown>>(file, {});
    assert.deepEqual(loaded, { ok: true, mode: "mac" });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
