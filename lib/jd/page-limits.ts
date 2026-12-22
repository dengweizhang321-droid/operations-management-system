import { closeChromeBrowser } from "../jackyun/cdp-client";
import { withJackyunBrowserTimeout } from "../jackyun/playwright-client";

/** `page.evaluate` has no timeout of its own, and neither does a `fetch` inside the page. The
 * runner's heartbeat keeps ticking on a timer, so an unanswered request held the whole JD queue
 * (2026-12-22, 27 minutes) without ever looking stale. These two limits turn that into a failure. */
export const JD_PAGE_REQUEST_TIMEOUT_MS = 60_000;
export const JD_COLLECT_TIMEOUT_MS = 10 * 60_000;
const SETTLE_AFTER_CLOSE_MS = 15_000;

/** Limits one in-page request. `code` is the collector's own prefix, e.g. `JDSZ_RANK_LOCATE`. */
export function withJdPageRequestTimeout<T>(code: string, request: Promise<T>, timeoutMs = JD_PAGE_REQUEST_TIMEOUT_MS): Promise<T> {
  return withJackyunBrowserTimeout(request, timeoutMs, `${code}_REQUEST_TIMEOUT: 页面内请求`);
}

/** Wraps a collector's whole browser stage (run it inside the Chromium lock). On expiry the
 * store's Chrome is closed, which rejects whatever still waits on it, and the stage gets a short
 * while to run its own cleanup before the lock is released. */
export function withJdCollectDeadline<T>(
  code: string,
  port: number,
  work: () => Promise<T>,
  options: { timeoutMs?: number; settleMs?: number; closeBrowser?: (port: number) => Promise<unknown> } = {},
): () => Promise<T> {
  const timeoutMs = options.timeoutMs ?? JD_COLLECT_TIMEOUT_MS;
  const settleMs = options.settleMs ?? SETTLE_AFTER_CLOSE_MS;
  return async () => {
    const running = work();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const expired = new Promise<"expired">((resolve) => { timer = setTimeout(() => resolve("expired"), timeoutMs); });
    try {
      const first = await Promise.race([running.then((value) => ({ value })), expired]);
      if (first !== "expired") return first.value;
    } finally {
      clearTimeout(timer);
    }
    let settleTimer: ReturnType<typeof setTimeout> | undefined;
    const cleanup = Promise.resolve()
      .then(() => (options.closeBrowser ?? closeChromeBrowser)(port))
      .catch(() => undefined)
      .then(() => running)
      .then(() => undefined, () => undefined);
    await Promise.race([cleanup, new Promise<void>((resolve) => { settleTimer = setTimeout(resolve, settleMs); })]);
    clearTimeout(settleTimer);
    throw new Error(`${code}_TOTAL_TIMEOUT: 采集超过 ${Math.round(timeoutMs / 1000)} 秒，已关闭浏览器`);
  };
}
