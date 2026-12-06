import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { jackyunModuleOrder } from "../lib/jackyun/post-download";
import {
  getJackyunProfileStatus,
  normalizeJackyunLocalBaseUrl,
} from "../tools/jackyun-n8n-pipeline";

async function createFixture() {
  const root = await mkdtemp(path.join(tmpdir(), "jackyun-n8n-test-"));
  const profileDirectory = path.join(root, ".runtime", "jackyun-chrome-profile");
  await mkdir(path.join(profileDirectory, "Default"), { recursive: true });
  await writeFile(path.join(profileDirectory, "Local State"), "{}\n", "utf8");
  await mkdir(path.join(root, "config"), { recursive: true });
  await writeFile(path.join(root, "config", "jackyun-daily-policy.json"), JSON.stringify({
    version: "test-policy",
    moduleOrder: jackyunModuleOrder,
    browser: { controller: { profileDirectory } },
  }), "utf8");
  return { root, profileDirectory };
}

test("Jackyun profile status reads the dedicated Chrome profile and base URL stays local-only", async () => {
  const fixture = await createFixture();
  try {
    assert.equal(normalizeJackyunLocalBaseUrl("http://127.0.0.1:3000/"), "http://127.0.0.1:3000");
    assert.throws(() => normalizeJackyunLocalBaseUrl("https://example.com"), /只允许连接本机/);
    assert.equal(await getJackyunProfileStatus(fixture.profileDirectory, fixture.root), "ready");
    assert.equal(await getJackyunProfileStatus(path.join(fixture.root, "missing-profile"), fixture.root), "missing");
  } finally {
    await rm(fixture.root, { recursive: true, force: true });
  }
});
