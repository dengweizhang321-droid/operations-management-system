import type { Frame, Page } from "playwright-core";
import { authenticateMacVaultSession } from "../lib/jackyun/mac-vault";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { autoLoginTmallWithWindowsDpapiCredential, inspectTmallLoginPageState, TmallAlimamaLoginInspectionError, trackTmallChallenge } from "./tmall-saved-login";

// Inspection payload and its error live in the leaf module so the helper
// pipeline can `instanceof` them without eagerly loading this file.
export { TmallAlimamaLoginInspectionError, type TmallAlimamaLoginInspection } from "./tmall-saved-login";

const attempts = new WeakMap<object, string>();
const wrongSessionResets = new WeakMap<object, string>();
const loginHosts = new Set(["login.taobao.com", "loginmyseller.taobao.com", "havanalogin.taobao.com"]);

export function trustedAlimamaLoginUrl(value: string, frame = false): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password && !url.port
      && (loginHosts.has(url.hostname) || (!frame && url.hostname === "one.alimama.com"));
  } catch { return false; }
}

export async function resetDedicatedAlimamaSession(page: Page) {
  if (new URL(page.url()).hostname !== "one.alimama.com") {
    throw new Error("unexpected_origin");
  }
  await page.evaluate(() => {
    localStorage.clear();
    sessionStorage.clear();
  });
  await page.context().clearCookies();
  try {
    await page.goto("https://one.alimama.com/index.html", {
      waitUntil: "domcontentloaded",
      timeout: 60_000,
    });
  } catch (error) {
    // Clearing the login cookies can make Alimama abort the navigation while it
    // redirects to Taobao login. The next loop still inspects the page, limits
    // credential submission to trusted login frames, and verifies store identity.
    if (!trustedAlimamaLoginUrl(page.url())) throw error;
  }
}

/** The page shows some text before the store name renders. Resetting clears every
 * cookie of the store profile, so a mismatch must persist this long first. */
const identityMismatchSettleMs = 15_000;
const loginSettleTimeoutMs = 20_000;
const loginSettleStableMs = 3_000;

/** After a reset, Alimama shows its login page and then navigates the whole tab
 * once more through login.taobao.com/jump. Credentials typed in between are lost,
 * so wait until neither the page nor the login frame has reloaded for a while. */
export async function waitForAlimamaLoginSettled(
  page: Page,
  options: { timeoutMs?: number; stableMs?: number; pollMs?: number } = {},
): Promise<"settled" | "timeout" | "left_login"> {
  const deadline = Date.now() + (options.timeoutMs ?? loginSettleTimeoutMs);
  const stableMs = options.stableMs ?? loginSettleStableMs;
  let stableKey = "";
  let stableSince = 0;
  while (Date.now() < deadline) {
    const frames = page.frames().filter((frame) => trustedAlimamaLoginUrl(frame.url(), true));
    if (!frames.length && stableKey) return "left_login";
    const documents = await Promise.all([page.mainFrame(), ...frames].map((frame) => frame.evaluate(
      () => document.readyState === "loading" ? "" : String(performance.timeOrigin),
    ).catch(() => "")));
    const key = frames.length && documents.every(Boolean) ? documents.join("|") : "";
    if (!key || key !== stableKey) {
      stableKey = key;
      stableSince = Date.now();
    } else if (Date.now() - stableSince >= stableMs) {
      return "settled";
    }
    await new Promise<void>((resolve) => setTimeout(resolve, options.pollMs ?? 300));
  }
  return "timeout";
}

const quickEntryWaitMs = 10_000;

/** Taobao shows this instead of the password form while it is still signed in,
 * which is the normal case here: the seller backend is always entered first. */
async function findQuickEntry(frames: Frame[]) {
  for (const frame of frames) {
    if (typeof frame.getByRole !== "function") continue;
    const button = frame.getByRole("button", { name: "快速进入", exact: true });
    if (await button.count().catch(() => 0) === 1 && await button.isVisible().catch(() => false)) {
      return { button, otherAccount: frame.locator(".other-account-login-link a") };
    }
  }
  return null;
}

/** Which login view is on screen, as one fixed word for the failure record. */
async function describeLoginView(page: Page) {
  const views = await Promise.all(page.frames().filter((frame) => trustedAlimamaLoginUrl(frame.url(), true)).map((frame) => (
    typeof frame.evaluate !== "function" ? "" : frame.evaluate(() => {
      if (window.innerWidth < 3 || window.innerHeight < 3) return "hidden";
      const { shown } = {
        shown(selector: string) {
          return Array.from(document.querySelectorAll(selector))
            .some((element) => element.getBoundingClientRect().width > 2 && element.getBoundingClientRect().height > 2);
        },
      };
      if (shown(".has-login-user")) return "quick_entry";
      if (shown('input[type="password"]')) return "password";
      return shown('input[placeholder*="验证码"]') ? "sms" : "other";
    }).catch(() => "unreadable")
  )));
  return views.filter(Boolean).join("+").slice(0, 60);
}

/** Only the vault's own short code, e.g. needs_human:login_form_missing. Its
 * free text and any other error may quote page or field content. */
function macVaultErrorCode(error: unknown) {
  const match = error instanceof Error ? /^waiting_login：[^]*（([a-z_]+(?::[a-z_]+)?)）$/u.exec(error.message) : null;
  return match && match[1]!.length <= 60 ? match[1]! : "";
}

/** Login only: never creates a report. An uncertain submission consumes the attempt. */
export async function ensureAlimamaLogin(
  page: Page,
  store: Pick<TmallStore, "storeKey" | "loginMode">,
  assertIdentity: () => Promise<void>,
  options: {
    timeoutMs?: number;
    wait?: () => Promise<void>;
    inspect?: typeof inspectTmallLoginPageState;
    login?: typeof autoLoginTmallWithWindowsDpapiCredential;
    macVaultLogin?: typeof authenticateMacVaultSession;
    resetWrongSession?: (page: Page) => Promise<void>;
    mismatchSettleMs?: number;
    challengeSettleMs?: number;
    quickEntryWaitMs?: number;
    waitForLoginSettled?: typeof waitForAlimamaLoginSettled;
  } = {},
) {
  const deadline = Date.now() + (options.timeoutMs ?? 60_000);
  const inspect = options.inspect ?? inspectTmallLoginPageState;
  const login = options.login ?? autoLoginTmallWithWindowsDpapiCredential;
  const mismatchSettleMs = options.mismatchSettleMs ?? identityMismatchSettleMs;
  const pause = options.wait ?? (() => new Promise<void>((resolve) => setTimeout(resolve, 500)));
  let submitted = false;
  let loginSettleChecked = false;
  let quickEntryAt: number | null = null;
  let mismatchSince: number | null = null;
  const challengePersisted = trackTmallChallenge(options.challengeSettleMs);
  do {
    if (!trustedAlimamaLoginUrl(page.url())) throw new Error("waiting_login：阿里妈妈登录页面来源未经许可");
    const state = await inspect(page);
    // A challenge that has not settled yet never stops a page that already
    // proves the store identity, but it does block every credential step below.
    if (challengePersisted(state.challengePresent) || state.credentialRejected || state.temporarilyLocked) {
      // Attribution is attached to the same inspection that decided to stop.
      // The page is never re-read after the fact: it may already have changed.
      // Message text is unchanged so existing matchers keep working.
      throw new TmallAlimamaLoginInspectionError({
        flags: {
          challengePresent: state.challengePresent,
          credentialRejected: state.credentialRejected,
          temporarilyLocked: state.temporarilyLocked,
        },
        frames: state.findings ?? [],
      });
    }
    let needsLogin = new URL(page.url()).hostname !== "one.alimama.com";
    try {
      // Never accept store-name text on a login origin as authenticated identity.
      if (new URL(page.url()).hostname === "one.alimama.com") {
        await assertIdentity();
        return;
      }
    } catch (error) {
      if (!(error instanceof Error) || !/^(waiting_login|shop_identity_mismatch)/.test(error.message)) throw error;
      if (state.challengePresent) {
        await pause();
        continue;
      }
      if (!error.message.startsWith("shop_identity_mismatch")) mismatchSince = null;
      if (error.message.startsWith("shop_identity_mismatch")) {
        const resetStoreKey = wrongSessionResets.get(page.context());
        const attemptStoreKey = attempts.get(page.context());
        const isAutomatedLogin = store.loginMode === "windows_dpapi_credentials" || store.loginMode === "macos_workflow_vault";
        mismatchSince ??= Date.now();
        // A still-loading page reports the same error as a wrong store.
        if (resetStoreKey !== store.storeKey && attemptStoreKey !== store.storeKey
          && Date.now() - mismatchSince < mismatchSettleMs) {
          await pause();
          continue;
        }
        if (!isAutomatedLogin
          || (attemptStoreKey && attemptStoreKey !== store.storeKey)
          || (resetStoreKey && resetStoreKey !== store.storeKey)) {
          throw new Error("waiting_login：阿里妈妈店铺身份不符且无法安全切换，请人工登录");
        }
        if (!resetStoreKey && !attemptStoreKey) {
          wrongSessionResets.set(page.context(), store.storeKey);
          try {
            await (options.resetWrongSession ?? resetDedicatedAlimamaSession)(page);
          } catch {
            throw new Error("waiting_login：阿里妈妈错店会话清理未确认成功，请人工登录");
          }
          if (Date.now() >= deadline) break;
          await pause();
          continue;
        }
        // The cleared page can briefly retain the old SPA identity while its
        // trusted Taobao login frame loads. After DPAPI submission the correct
        // identity text can also render after the main URL returns. Do not reset
        // or submit again; keep waiting behind the exact identity proof.
        needsLogin = true;
      } else {
        needsLogin = true;
      }
    }
    const frames = page.frames().filter((frame) => trustedAlimamaLoginUrl(frame.url(), true));
    if (needsLogin && !submitted && !state.challengePresent && frames.length) {
      const isAutomatedLogin = store.loginMode === "windows_dpapi_credentials" || store.loginMode === "macos_workflow_vault";
      if (!isAutomatedLogin || attempts.has(page.context())) {
        throw new Error("waiting_login：阿里妈妈自动登录不可用或本轮已尝试，请人工登录");
      }
      if (store.loginMode === "macos_workflow_vault" && !loginSettleChecked) {
        // Re-inspect afterwards: a silent sign-in may have finished by itself.
        loginSettleChecked = true;
        await (options.waitForLoginSettled ?? waitForAlimamaLoginSettled)(page, {
          timeoutMs: Math.min(loginSettleTimeoutMs, Math.max(0, deadline - Date.now())),
        });
        continue;
      }
      if (store.loginMode === "macos_workflow_vault") {
        // No credential is sent here, and the store identity is still checked above.
        const quickEntry = await findQuickEntry(frames);
        if (quickEntry && quickEntryAt === null) {
          quickEntryAt = Date.now();
          await quickEntry.button.click({ timeout: 5_000 }).catch(() => undefined);
        }
        if (quickEntryAt !== null && Date.now() - quickEntryAt < (options.quickEntryWaitMs ?? quickEntryWaitMs)) {
          if (Date.now() >= deadline) break;
          await pause();
          continue;
        }
        // Not let in: ask for the password form, which the vault can fill.
        if (quickEntry) await quickEntry.otherAccount.click({ timeout: 5_000 }).catch(() => undefined);
      }
      // Context-level fencing also prevents a second attempt from a different tab/store.
      attempts.set(page.context(), store.storeKey);
      try {
        if (store.loginMode === "macos_workflow_vault") {
          for (const frame of frames) {
            if (typeof frame.evaluate !== "function") continue;
            await frame.evaluate(() => {
              // Object method on purpose: see probeLoginFrame in tmall-saved-login.ts.
              const { visible } = {
                visible(el: Element) {
                  const rect = el.getBoundingClientRect();
                  const style = window.getComputedStyle(el);
                  return rect.width > 2 && rect.height > 2 && style.display !== "none" && style.visibility !== "hidden";
                },
              };
              const hasVisiblePassword = Array.from(document.querySelectorAll('input[type="password"]')).some(visible);
              if (hasVisiblePassword) return;
              const toggles = Array.from(document.querySelectorAll('button,a,[role="button"],[role="tab"]'))
                .filter(visible)
                .filter((el) => ["密码登录", "账号密码登录"].includes(String(el.textContent ?? "").replace(/\s+/g, "").trim()));
              if (toggles.length === 1) (toggles[0] as HTMLElement).click();
            }).catch(() => undefined);
          }
          await (options.macVaultLogin ?? authenticateMacVaultSession)(store.storeKey, {
            launchIfNeeded: false,
            targetUrl: new URL(page.url()).hostname,
            submitOnly: true,
            waitSeconds: 15,
            afterSubmitWaitSeconds: 20,
          });
          submitted = true;
        } else {
          // Existing helper only needs frames; prevent credentials from reaching arbitrary iframes.
          const scoped = { frames: () => trustedAlimamaLoginUrl(page.url())
            ? page.frames().filter((frame) => trustedAlimamaLoginUrl(frame.url(), true)) : [] } as unknown as Page;
          const result = await login(scoped, store.storeKey, undefined, undefined,
            (frame) => trustedAlimamaLoginUrl(page.url()) && trustedAlimamaLoginUrl(frame.url(), true));
          if (!result.submitted) throw new Error("not_submitted");
          submitted = true;
        }
      } catch (error) {
        // Playwright fill errors may include their argument. Never propagate them.
        const code = store.loginMode === "macos_workflow_vault" ? macVaultErrorCode(error) : "";
        const view = code ? await describeLoginView(page) : "";
        throw new Error(`waiting_login：阿里妈妈加密凭据登录未确认成功${code ? `（${code}${view ? `，login_view:${view}` : ""}）` : ""}，禁止自动重试`);
      }
    }
    if (Date.now() >= deadline) break;
    await pause();
  } while (Date.now() < deadline);
  throw new Error("waiting_login：阿里妈妈店铺身份未确认，未开始推广业务");
}
