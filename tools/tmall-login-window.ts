import { closeChromeBrowser, listChromeTargets, readChromeUserAgent } from "../lib/jackyun/cdp-client";
import { getMacVaultChromeStatus } from "../lib/jackyun/mac-vault";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";

/** A task that met a sign-in window in use stops with this code and waits for the person. */
export const tmallLoginWindowOpenCode = "TMALL_DAILY_SESSION_LOGIN_WINDOW_OPEN";

/** The store's own Chrome, verified by port and profile, is open as a window
 * with pages. A task never opens one on this Mac (its browser is headless), and
 * one profile runs in one Chrome only, so nothing of the task is left either. */
export class TmallLoginWindowOpenError extends Error {
  constructor() {
    super("天猫专用浏览器处于人工操作模式，请关闭可见窗口后重试。");
    this.name = "TmallLoginWindowOpenError";
  }
}

/** On macOS Chrome keeps running after its last window is closed. Only targets
 * known to live without a window are ignored; anything else counts as one. */
const windowlessTargets = new Set(["service_worker", "shared_worker", "worker", "background_page"]);
export function hasChromeWindow(targets: ReadonlyArray<{ type?: string }>) {
  return targets.some(target => !windowlessTargets.has(target.type ?? ""));
}

/** A starting Chrome has no page for a moment; a closed one stays without. */
const emptyConfirmMs = 6_000;

export type TmallWindowDependencies = {
  status?: typeof getMacVaultChromeStatus; userAgent?: (port: number) => Promise<string>;
  listTargets?: (port: number) => Promise<Array<{ type?: string }>>; closeBrowser?: (port: number) => Promise<boolean>;
  wait?: (milliseconds: number) => Promise<void>;
};

/** Makes sure no visible Chrome holds this store's profile: one without any
 * page is closed normally, one with pages is never touched and throws. A
 * headless browser is only reported; closing it stays with the caller. */
export async function clearTmallLoginWindow(store: TmallStore, deps: TmallWindowDependencies = {}): Promise<"closed" | "headless"> {
  if (process.platform !== "darwin" || store.loginMode !== "macos_workflow_vault") return "closed";
  const port = store.browser.debugPort;
  const wait = deps.wait ?? ((milliseconds: number) => new Promise<void>(resolve => setTimeout(resolve, milliseconds)));
  const look = async () => {
    const status = await (deps.status ?? getMacVaultChromeStatus)(store.storeKey);
    if (status.port !== port || status.portOccupiedByOther) throw new Error("天猫专用浏览器端口归属无法确认。");
    if (!status.running) return "closed" as const;
    if (/HeadlessChrome/i.test(await (deps.userAgent ?? readChromeUserAgent)(port))) return "headless" as const;
    for (let waited = 0; ; waited += 500) {
      if (hasChromeWindow(await (deps.listTargets ?? listChromeTargets)(port))) return "window" as const;
      if (waited >= emptyConfirmMs) return "empty" as const;
      await wait(500);
    }
  };
  // One more look, for a Chrome the person quits at this very moment.
  const state = await look().catch(async () => { await wait(1_000); return look(); });
  if (state === "window") throw new TmallLoginWindowOpenError();
  if (state === "empty") {
    await (deps.closeBrowser ?? closeChromeBrowser)(port); // Never by force: it throws when Chrome stays.
    return "closed";
  }
  return state;
}
