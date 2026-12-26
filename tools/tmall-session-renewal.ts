import type { BrowserContext, Page } from "playwright-core";

import { authenticateMacVaultSession } from "../lib/jackyun/mac-vault";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { ensureTmallSellerSession, isTmallSellerBusinessUrl, launchStoreChrome, tmallAutomationProjectRoot, TMALL_SELLER_ON_SALE_URL, waitForTmallSellerBusinessUrl } from "./tmall-product-master-export";
import { describeTmallLoginRefusal, markTmallSessionRenewalTried, observeTmallSession, readTmallSessionDigest, readTmallSessionState, tmallSessionRenewalDue, tmallSessionRenewalWaiting } from "./tmall-session-state";
import { runTmallVaultLoginWithSlider, tmallSliderFailureMessage, tmallSliderUnconfirmedMessage, type TmallSliderSolver } from "./tmall-slider-assist";

/** Shows the sign-in form even while the current login is still valid. */
export const tmallSellerLoginUrl = "https://loginmyseller.taobao.com/?from=&f=top&style=&sub=true&redirect_url=https%3A%2F%2Fmyseller.taobao.com%2Fhome.htm%2FQnworkbenchHome%2F";
const formWaitMs = 20_000;
const pause = (milliseconds: number) => new Promise<void>(resolve => setTimeout(resolve, milliseconds));

export type TmallSessionRenewalResult =
  | { status: "not_due" | "skipped" | "no_form" | "renewed" }
  /** Tried before without success: only a person can renew this login, the password is not submitted again. */
  | { status: "waiting" }
  | { status: "needs_human"; error: unknown };

async function openLoginPage(store: TmallStore) {
  const { launched } = await launchStoreChrome(store);
  if (!launched) return null; // Somebody else is using this store's browser.
  const browser = await connectPlaywrightBrowser(store.browser.debugPort);
  const context = browser.contexts()[0];
  if (!context) throw new Error(`${store.shopName} 独立 Chromium 没有可用上下文`);
  // A single tab, so the vault tool cannot attach to a leftover one.
  const page = await openOwnedJdPage(browser);
  await page.goto(tmallSellerLoginUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
  return { context, page };
}

async function loginFormVisible(page: Page) {
  const found = await Promise.all(page.frames().map(frame => frame.locator("#fm-login-password").isVisible().catch(() => false)));
  return found.some(Boolean);
}

/** Signs in again before the current login runs out. Runs only after the day's
 * import is finished and its browser closed, so a refusal costs no data and
 * leaves a day to act. One login is renewed at most once: the saved password is
 * submitted a single time and never repeated, whatever the answer. */
export async function renewTmallSellerSession(store: TmallStore, options: {
  closeBrowser: (store: TmallStore) => Promise<unknown>;
  root?: string; now?: () => Date;
  open?: (store: TmallStore) => Promise<{ context: BrowserContext; page: Page } | null>;
  formVisible?: (page: Page) => Promise<boolean>; signIn?: typeof authenticateMacVaultSession;
  confirm?: (page: Page, store: TmallStore) => Promise<unknown>; wait?: (milliseconds: number) => Promise<void>;
  /** Tests inject a deterministic slider result; production uses the Playwright implementation. */
  solveSlider?: TmallSliderSolver;
  /** Bounded wait for Taobao's redirect after the slider passes. */
  businessUrlWaitMs?: number;
}): Promise<TmallSessionRenewalResult> {
  if (store.loginMode !== "macos_workflow_vault") return { status: "skipped" };
  const root = options.root ?? tmallAutomationProjectRoot, now = options.now ?? (() => new Date()), wait = options.wait ?? pause;
  const state = await readTmallSessionState(root, store.storeKey);
  if (tmallSessionRenewalWaiting(state, now())) return { status: "waiting" };
  if (!tmallSessionRenewalDue(state, now())) return { status: "not_due" };
  const opened = await (options.open ?? openLoginPage)(store);
  if (!opened) return { status: "skipped" };
  const { context, page } = opened;
  try {
    let visible = false;
    for (let waited = 0; waited <= formWaitMs && !visible; waited += 500) {
      visible = await (options.formVisible ?? loginFormVisible)(page);
      if (!visible) await wait(500);
    }
    // Recorded before the submit: a crash afterwards must not submit again tomorrow.
    await markTmallSessionRenewalTried(root, store.storeKey);
    if (!visible) return { status: "no_form" };
    const attempt = await runTmallVaultLoginWithSlider(page, store.storeKey, {
      vaultOptions: { launchIfNeeded: false, waitSeconds: 20, afterSubmitWaitSeconds: 30 },
      signIn: options.signIn,
      solveSlider: options.solveSlider,
      debugPort: store.browser.debugPort,
    });
    if (attempt.status === "slider_failed") {
      return { status: "needs_human", error: new Error(tmallSliderFailureMessage()) };
    }
    if (attempt.status === "slider_solved") {
      // The slider passed, but only a real seller page proves the login was renewed.
      if (!await waitForTmallSellerBusinessUrl(page, options.businessUrlWaitMs ?? 15_000, wait)) {
        return { status: "needs_human", error: new Error(tmallSliderUnconfirmedMessage()) };
      }
    } else if (attempt.status === "vault_failed") {
      await wait(2_500); // Taobao's silent check can still pass by itself.
      if (!isTmallSellerBusinessUrl(page.url())) return { status: "needs_human", error: await describeTmallLoginRefusal(root, store.storeKey, page, attempt.error, now()) };
    }
    await page.goto(TMALL_SELLER_ON_SALE_URL, { waitUntil: "domcontentloaded", timeout: 60_000 });
    await (options.confirm ?? ensureTmallSellerSession)(page, store);
    const digest = await readTmallSessionDigest(context);
    // A seller page alone proves nothing here: the previous login is still valid.
    if (digest === state!.session) return { status: "waiting" };
    if (digest) await observeTmallSession(root, store.storeKey, digest, true, now());
    return { status: "renewed" };
  } finally {
    await options.closeBrowser(store).catch(() => undefined);
  }
}
