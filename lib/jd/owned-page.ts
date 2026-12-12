import type { Browser, Page } from "playwright-core";

/**
 * Gives a JD run its own page and closes every other tab. Call it only for a
 * browser this run launched, before any navigation.
 *
 * A store profile can be set to reopen its last tabs on startup. Those tabs
 * keep their URL and window.name, so page pickers and the external login tool
 * (which takes the first JD tab) can end up on a dead login page. The new page
 * opens first because Chromium exits when its last tab closes. Restored tabs
 * may still be appearing, so two consecutive clean samples are required.
 * Closing is bounded and best effort: the run never uses the other tabs.
 */
export async function openOwnedJdPage(browser: Pick<Browser, "contexts">, timeoutMs = 5_000): Promise<Page> {
  const context = browser.contexts()[0];
  if (!context) throw new Error("京东专用 Chromium 没有可用的浏览器上下文。");
  const page = await context.newPage();
  const deadline = Date.now() + timeoutMs;
  for (let clean = 0; clean < 2 && Date.now() < deadline;) {
    const others = context.pages().filter((candidate) => candidate !== page);
    clean = others.length ? 0 : clean + 1;
    await Promise.race([
      Promise.all(others.map((other) => other.close().catch(() => undefined))),
      page.waitForTimeout(2_000),
    ]);
    await page.waitForTimeout(200);
  }
  return page;
}
