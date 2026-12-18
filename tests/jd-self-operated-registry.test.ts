import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { loadJdSelfOperatedAccounts, validateJdSelfOperatedRegistry } from "../lib/jd/self-operated-registry";
import { loadJdStores } from "../lib/jd/store-registry";

const repoRoot = path.resolve(process.cwd());

test("checked-in JD self-operated account registry is valid and isolated from POP stores", async () => {
  const accounts = await loadJdSelfOperatedAccounts(repoRoot);
  assert.equal(accounts.length, 1);
  const masitu = accounts[0]!;
  assert.equal(masitu.accountKey, "jd-self-operated-masitu");
  assert.equal(masitu.accountName, "志高商用自营");
  assert.equal(masitu.supplierCode, "fssmst");
  assert.equal(masitu.granularity, "配送中心");
  assert.equal(masitu.timeMode, "realtime");
  assert.equal(masitu.loginMode, "macos_workflow_vault");
  assert.equal(masitu.browser.debugPort, 9424);

  const popStores = await loadJdStores();
  const popPorts = new Set(popStores.map((s) => s.browser.debugPort));
  const popProfiles = new Set(popStores.map((s) => s.browser.profileDir.toLowerCase()));
  const popDownloads = new Set(popStores.map((s) => s.browser.downloadDir.toLowerCase()));
  for (const account of accounts) {
    assert.equal(popPorts.has(account.browser.debugPort), false, "自营端口不得与 POP 冲突");
    assert.equal(popProfiles.has(account.browser.profileDir.toLowerCase()), false, "自营 Profile 不得与 POP 冲突");
    assert.equal(popDownloads.has(account.browser.downloadDir.toLowerCase()), false, "自营下载目录不得与 POP 冲突");
  }
});

test("self-operated registry rejects secrets, mismatched profileDir and duplicate ports", async () => {
  const base = JSON.parse(await readFile(path.join(repoRoot, "config", "jd-self-operated-accounts.json"), "utf8"));
  assert.throws(() => validateJdSelfOperatedRegistry({
    version: 1,
    accounts: [{ ...base.accounts[0], password: "nope" }],
  }, repoRoot), /不得保存敏感字段/);

  assert.throws(() => validateJdSelfOperatedRegistry({
    version: 1,
    accounts: [{
      ...base.accounts[0],
      browser: { ...base.accounts[0].browser, profileDir: "/tmp/other/Profile 1" },
    }],
  }, repoRoot), /profileDir 必须精确等于/);

  assert.throws(() => validateJdSelfOperatedRegistry({
    version: 1,
    accounts: [
      base.accounts[0],
      {
        ...base.accounts[0],
        accountKey: "jd-self-operated-other",
        supplierCode: "other1",
        browser: {
          ...base.accounts[0].browser,
          userDataDir: "/tmp/other-profile",
          profileDir: "/tmp/other-profile/Default",
          downloadDir: "/tmp/other-dl",
        },
      },
    ],
  }, repoRoot), /重复键、供应商简码、端口/);
});
