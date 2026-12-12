import { chmod, mkdir, readdir, rm } from "node:fs/promises";
import path from "node:path";
import type { Frame, Page } from "playwright-core";

/** `not_applicable`: no JD merchant login page here, nothing was waited for.
 * `timeout`: never observed as ready within the bounded wait. */
export type JdLoginPageReadiness = "ready" | "timeout" | "not_applicable";

export const jdLoginFailureScreenshotDirectory = path.join(path.resolve(process.cwd()), "outputs", "autoimport", "jd-login-failures");
const keptScreenshots = 20;

function isMerchantLoginUrl(value: string) {
  try {
    const url = new URL(value);
    return url.origin === "https://passport.shop.jd.com" && url.pathname.startsWith("/login/");
  } catch { return false; }
}

function isPassportUrl(value: string) {
  try { return ["https://passport.jd.com", "https://passport.shop.jd.com"].includes(new URL(value).origin); }
  catch { return false; }
}

/**
 * Identifies the current document when its login form can really be submitted,
 * otherwise null. JD renders an enabled login button before its init request
 * (public key, session id, captcha config) returns; a click in that gap skips
 * the captcha step, shows no error and never logs in. A resource entry only
 * exists once the request has finished, and a page reload starts a new list.
 * Field values are never read.
 */
async function readyDocument(frame: Frame): Promise<number | null> {
  return frame.evaluate(() => {
    const initialized = performance.getEntriesByType("resource").some((entry) => {
      const status = (entry as PerformanceResourceTiming).responseStatus;
      return entry.name.startsWith("https://passport.jd.com/login/component/v1/init") && (!status || status === 200);
    });
    const captchaLoaded = typeof (window as unknown as { captchaLoadJS?: unknown }).captchaLoadJS === "function";
    const formVisible = Array.from(document.querySelectorAll('input[type="password"]')).some((input) => {
      const rect = input.getBoundingClientRect();
      return rect.width > 2 && rect.height > 2;
    });
    return initialized && captchaLoaded && formVisible ? performance.timeOrigin : null;
  });
}

/**
 * Bounded wait before the one allowed credential submission. The same document
 * must be ready in two samples so JD's own reload cannot slip in between. A
 * timeout is not an error: the caller submits as before, so a future change of
 * JD's page only costs this wait instead of blocking every login.
 */
export async function waitForJdLoginPageReady(
  page: Pick<Page, "frames" | "waitForTimeout">,
  timeoutMs = 15_000,
): Promise<JdLoginPageReadiness> {
  const deadline = Date.now() + Math.max(0, timeoutMs);
  let previous: number | null = null;
  do {
    const frame = page.frames().find((candidate) => isMerchantLoginUrl(candidate.url()));
    if (!frame) return "not_applicable";
    const current = await readyDocument(frame).catch(() => null);
    if (current !== null && current === previous) return "ready";
    previous = current;
    await page.waitForTimeout(300);
  } while (Date.now() < deadline);
  return "timeout";
}

/**
 * Best-effort picture of a login page that did not complete, for diagnosis
 * only. Taken solely on JD passport pages, with every input and login QR code
 * covered. Never throws, so the original failure is always the one reported.
 */
export async function captureJdLoginFailure(
  page: Page,
  storeKey: string,
  readiness: JdLoginPageReadiness,
  directory = jdLoginFailureScreenshotDirectory,
): Promise<string | null> {
  try {
    if (!isPassportUrl(page.url()) || !/^[A-Za-z0-9_-]{1,64}$/.test(storeKey)) return null;
    await mkdir(directory, { recursive: true, mode: 0o700 });
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    const filePath = path.join(directory, `${stamp}_${storeKey}_${readiness}.png`);
    await page.screenshot({ path: filePath, fullPage: false, timeout: 5_000, animations: "disabled",
      mask: page.frames().map((frame) => frame.locator('input, textarea, [class*="qrcode" i]')) });
    await chmod(filePath, 0o600);
    const files = (await readdir(directory)).filter((name) => name.endsWith(".png")).sort();
    for (const name of files.slice(0, -keptScreenshots)) await rm(path.join(directory, name), { force: true });
    return filePath;
  } catch { return null; }
}
