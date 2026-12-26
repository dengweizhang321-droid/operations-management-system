import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { chromium } from "playwright-core";
import { closeChromeBrowser, waitForChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser, connectPlaywrightJackyunTarget } from "../lib/jackyun/playwright-client";
import { openOwnedJdPage } from "../lib/jd/owned-page";

const chrome = process.env.CHROME_PATH ?? [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(existsSync) ?? "";
const browserTest = { skip: !existsSync(chrome), timeout: 60_000 };
// The real stale tab: a login page whose ReturnUrl mentions the wanted site.
const staleLogin = "data:text/html,<title>stale</title>#https://passport.jd.com/new/login.aspx?ReturnUrl=https://jdsz.jd.com/szweb";

test("an owned JD page replaces every other tab and is never a stale login tab", browserTest, async t => {
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext();
  for (const url of ["about:blank", "about:blank", staleLogin]) {
    const tab = await context.newPage();
    await tab.goto(url);
    await tab.evaluate(() => { window.name = "fixture-worker"; });
  }
  // Without ownership the picker really does take the stale login tab.
  const picked = await connectPlaywrightJackyunTarget(browser, { workerName: "other", targetUrlPattern: /jdsz\.jd\.com/i });
  assert.equal(picked.page.url(), staleLogin);

  const page = await openOwnedJdPage(browser);
  assert.deepEqual(context.pages(), [page]);
  assert.equal(page.url(), "about:blank");
  const owned = await connectPlaywrightJackyunTarget(browser, { workerName: "fixture-worker", targetUrlPattern: /jdsz\.jd\.com/i, requireMini: false, ownedPage: page });
  assert.equal(owned.page, page);
  assert.equal(await page.evaluate(() => window.name), "fixture-worker");
});

test("tabs Chromium restores from the last session are closed before a JD run continues", browserTest, async (t: TestContext) => {
  const profile = await mkdtemp(path.join(os.tmpdir(), "jd-owned-page-"));
  const port = 9790 + Math.floor(Math.random() * 100);
  const start = async (...extra: string[]) => {
    spawn(chrome, ["--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`, "--use-mock-keychain", "--no-first-run", ...extra, "about:blank"], { stdio: "ignore" });
    await waitForChrome(port);
    return connectPlaywrightBrowser(port);
  };
  t.after(async () => {
    await closeChromeBrowser(port).catch(() => undefined);
    await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  });
  const first = await start();
  for (const name of ["one", "two", "three"]) {
    const tab = await first.contexts()[0].newPage();
    await tab.goto(`data:text/html,<title>${name}</title>${name}`);
  }
  await new Promise(resolve => setTimeout(resolve, 3_000)); // Chromium writes the session file with a delay.
  await first.close().catch(() => undefined);
  await closeChromeBrowser(port);

  const second = await start("--restore-last-session");
  await new Promise(resolve => setTimeout(resolve, 500));
  assert.ok(second.contexts()[0].pages().length > 1, "fixture must really restore tabs");
  const page = await openOwnedJdPage(second);
  assert.deepEqual(second.contexts()[0].pages(), [page]);
  await second.close().catch(() => undefined);
});

test("every JD task that launches its own browser uses an owned page", async () => {
  for (const file of ["jd-logistics-export.ts", "jd-customer-service-n8n-pipeline.ts", "jdsz-product-detail-export.ts", "jackyun-ware-export.ts",
    "jd-promotion-export.ts", "jd-market-ranking-daily.ts", "jd-market-image-repair.ts", "autoimport/jd-market-runner.ts"]) {
    const source = await readFile(path.join(process.cwd(), "tools", file), "utf8");
    assert.match(source, /await openOwnedJdPage\(browser\)/, file);
  }
});

test("a Tmall run that launched the store Chromium starts from one owned page", async () => {
  const source = await readFile(path.join(process.cwd(), "tools", "tmall-product-master-export.ts"), "utf8");
  const session = source.slice(source.indexOf("export async function ensureTmallStoreAuthenticatedSession"), source.indexOf("export async function launchTmallProductMasterLogin"));
  assert.match(session, /launched && store\.loginMode === "macos_workflow_vault"\s*\? await openOwnedJdPage\(browser\)/);
  assert.ok(session.indexOf("openOwnedJdPage(browser)") < session.indexOf("page.goto("));
});
