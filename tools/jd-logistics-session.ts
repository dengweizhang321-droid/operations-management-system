import type { Frame, Page } from "playwright-core";
import type { JdStore } from "../lib/jd/store-registry";
import { jdLogisticsSourceUrls } from "../lib/jd/logistics-policy";
import { jdCustomerServiceWorkflow } from "../lib/jd/customer-service-workflow";
import type { JdLogisticsSource } from "../lib/inventory/jd-logistics-contract";
import { autoLoginJdWithWindowsDpapiCredential, inspectJdLoginPageState, waitForJdLoginCaptchaCleared, waitForJdSessionSurface } from "./jd-saved-login";
import { hasJdCaptcha, solveJdLoginCaptcha } from "./jd-captcha-assist";
import { authenticateMacVaultSession } from "../lib/jackyun/mac-vault";
import { readJdRuntimeCredential } from "./jd-secure-credential";
import { captureJdLoginFailure, waitForJdLoginPageReady, type JdLoginPageReadiness } from "./jd-login-page";

const businessFrames: Record<JdLogisticsSource, RegExp> = {
  flow: /^https:\/\/scsw\.jdl\.com\/stockBusiness\/warehouseInventoryRunningQuery(?:New)?(?:$|[/?#])/,
  shop_products: /^https:\/\/scsw\.jdl\.com\/storeGoods\/list(?:$|[/?#])/,
  realtime_inventory: /^https:\/\/kadashboard\.jdl\.com\/Storage\/RealInventory(?:$|[/?#])/,
  inventory_snapshot: /^https:\/\/kadashboard\.jdl\.com\/Storage\/OfflineInventorySmall(?:$|[/?#])/,
};
// Existing JD passport origins only. An unobserved logistics password form
// must be reviewed before it can receive the merchant account's credentials.
const loginOrigins = new Set(["https://passport.jd.com", "https://passport.shop.jd.com"]);
function origin(url: string) { try { return new URL(url).origin; } catch { return ""; } }
function fail(code: string): never { throw new Error(`JD_LOGISTICS_${code}`); }

export function isJdLogisticsLoginOrigin(url: string) {
  try {
    const parsed = new URL(url);
    return !parsed.username && !parsed.password && loginOrigins.has(parsed.origin);
  } catch { return false; }
}

/** Allowed non-credential-submission bounce origins while SSO redirects settle.
 * Never used to authorize credential entry; loginOrigins remains exact. */
export function isJdLogisticsRedirectTransitionOrigin(url: string) {
  if (url === "about:blank") return true;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port) return false;
    const host = parsed.hostname.toLowerCase();
    return host === "jdl.com" || host.endsWith(".jdl.com") || host === "jd.com" || host.endsWith(".jd.com");
  } catch { return false; }
}

/** One browser operation, one credential attempt. Never retries an export or
 * treats the generic merchant shell as logistics authentication evidence. */
export function createJdLogisticsSessionGuard(
  store: Pick<JdStore, "storeKey" | "enabled" | "loginMode">,
  assertOwner: () => Promise<void>,
  dependencies: {
    login: typeof autoLoginJdWithWindowsDpapiCredential;
    inspect: typeof inspectJdLoginPageState;
    load: typeof readJdRuntimeCredential;
    surface?: typeof waitForJdSessionSurface;
    vaultLogin?: typeof authenticateMacVaultSession;
    loginPageReady?: typeof waitForJdLoginPageReady;
    captureFailure?: typeof captureJdLoginFailure;
    solveCaptcha?: typeof solveJdLoginCaptcha;
  } = { login: autoLoginJdWithWindowsDpapiCredential, inspect: inspectJdLoginPageState, load: readJdRuntimeCredential },
) {
  const solveCaptcha = dependencies.solveCaptcha ?? solveJdLoginCaptcha;
  let attempted = false;
  let readiness: JdLoginPageReadiness | undefined; // Set only by a macOS vault login.
  const capture = async (page: Page) => {
    if (readiness) await (dependencies.captureFailure ?? captureJdLoginFailure)(page, store.storeKey, readiness);
  };
  let merchantAuthentication: "existing_session" | "windows_dpapi_credentials" | "macos_workflow_vault" | undefined;
  return async (page: Page, kind: JdLogisticsSource): Promise<Frame> => {
    await assertOwner();
    let merchantPhase = !merchantAuthentication;
    const merchantUrl = jdCustomerServiceWorkflow.entryUrl;
    const targetUrl = () => merchantPhase ? merchantUrl : jdLogisticsSourceUrls[kind];
    // Browser reads can reject when the page closes during prelogin. Keep
    // those failures inside the same pre-business code boundary. Ownership
    // checks stay outside this wrapper and retain their own failure.
    const browserStep = async <T>(action: () => T | Promise<T>): Promise<T> => {
      try { return await action(); }
      catch (error) {
        if (error instanceof Error && /^JD_LOGISTICS_[A-Z_]+$/.test(error.message)) throw error;
        return fail(attempted ? "LOGIN_NOT_COMPLETED_MANUAL_ACTION" : "LOGIN_FORM_NOT_READY_MANUAL_ACTION");
      }
    };
    const navigate = async () => {
      await assertOwner();
      await browserStep(() => page.goto(targetUrl(), { waitUntil: "domcontentloaded", timeout: 60000 }));
    };
    // The guard owns navigation so even the first logistics request follows
    // merchant authentication. JH cold returns reuse it without another login.
    await navigate();
    let restoredTarget = false;
    let transitionHops = 0;
    let captchaAttempted = false;
    for (let attempt = 0; attempt < 100; attempt++) {
      const expectedPortal = origin(targetUrl());
      const state = await browserStep(() => dependencies.inspect(page));
      if (state.challengePresent) {
        if (attempted && !captchaAttempted && await browserStep(() => hasJdCaptcha(page))) {
          captchaAttempted = true;
          const captcha = await solveCaptcha(page, { waitS: 0, iconWaitS: 2 }).catch(() => null);
          if (captcha?.status === "solved" && await browserStep(() => waitForJdLoginCaptchaCleared(page, 15_000))) continue;
        }
        fail("LOGIN_CHALLENGE_MANUAL_ACTION");
      }
      if (state.credentialRejected) fail("LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION");
      if (state.temporarilyLocked) fail("LOGIN_LOCKED_MANUAL_ACTION");
      const frames = await browserStep(() => page.frames());
      // Any passport frame means the page is a login surface, but the real login page also carries
      // hidden passport frames (e.g. the mobile login). Only visible ones are login controls.
      const passports = frames.filter(frame => isJdLogisticsLoginOrigin(frame.url()));
      const logins: Frame[] = [];
      for (const frame of passports) if (await frame.locator("body").isVisible().catch(() => false)) logins.push(frame);
      const businesses = frames.filter(frame => businessFrames[kind].test(frame.url()));
      if (logins.length > 1) fail("LOGIN_CONTROL_AMBIGUOUS");
      if (businesses.length > 1) fail("BUSINESS_FRAME_AMBIGUOUS");
      if (passports.length) {
        if (logins.length && !attempted) {
          if (!store.enabled || (store.loginMode !== "windows_dpapi_credentials" && store.loginMode !== "macos_workflow_vault")) fail("LOGIN_REQUIRED");
          const selected = logins[0];
          attempted = true; // Includes missing/rejected/unknown submission: never resubmit.
          const authorize = async (frame: Frame) => {
            await assertOwner();
            const current = await browserStep(() => dependencies.inspect(page));
            if (current.challengePresent) fail("LOGIN_CHALLENGE_MANUAL_ACTION");
            if (current.credentialRejected) fail("LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION");
            if (current.temporarilyLocked) fail("LOGIN_LOCKED_MANUAL_ACTION");
            if (frame !== selected || !isJdLogisticsLoginOrigin(frame.url()) || !(await browserStep(() => page.frames())).includes(frame)
              || ![expectedPortal, ...loginOrigins].includes(origin(page.url()))) fail("LOGIN_ORIGIN_REJECTED");
          };
          if (store.loginMode === "macos_workflow_vault") {
            await authorize(selected);
            readiness = await browserStep(() => (dependencies.loginPageReady ?? waitForJdLoginPageReady)(page));
            // The wait can span a page reload or a lost lease: authorize again.
            await authorize(selected);
            try {
              await (dependencies.vaultLogin ?? authenticateMacVaultSession)(store.storeKey, {
                launchIfNeeded: false,
                waitSeconds: 20,
                afterSubmitWaitSeconds: 35,
              });
            } catch (error) {
              const msg = error instanceof Error ? error.message : String(error);
              if (msg.includes("needs_human:challenge_present")) {
                // Leave the challenge to the bounded loop below, which may try the JD jcap once.
              } else if (msg.includes("needs_human:credential_rejected")) fail("LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION");
              else if (msg.includes("needs_human:temporarily_locked")) fail("LOGIN_LOCKED_MANUAL_ACTION");
              else if (msg.includes("needs_human:credential_not_ready")) fail("LOGIN_CREDENTIAL_UNAVAILABLE_MANUAL_ACTION");
              else if (!msg.includes("needs_human:post_submit_unconfirmed")) {
                await capture(page);
                fail("LOGIN_SUBMISSION_UNKNOWN_MANUAL_ACTION");
              }
            }
          } else {
            let result;
            try { result = await dependencies.login(page, store.storeKey, async key => {
              if (key !== store.storeKey) fail("LOGIN_STORE_MISMATCH");
              await authorize(selected);
              try { return await dependencies.load(key); } catch { return fail("LOGIN_CREDENTIAL_UNAVAILABLE_MANUAL_ACTION"); }
            }, 20_000, authorize); }
            catch (error) {
              if (error instanceof Error && /^JD_LOGISTICS_[A-Z_]+$/.test(error.message)) throw error;
              return fail("LOGIN_SUBMISSION_UNKNOWN_MANUAL_ACTION");
            }
            if (!result.submitted) {
              if (result.reason === "challenge_present") fail("LOGIN_CHALLENGE_MANUAL_ACTION");
              if (result.reason === "login_control_ambiguous") fail("LOGIN_CONTROL_AMBIGUOUS");
              fail("LOGIN_FORM_NOT_READY_MANUAL_ACTION");
            }
          }
        }
      } else {
        if (merchantPhase && page.url() === merchantUrl
          && await browserStep(() => (dependencies.surface ?? waitForJdSessionSurface)(page, 0)) === "authenticated") {
          merchantAuthentication = attempted
            ? (store.loginMode === "macos_workflow_vault" ? "macos_workflow_vault" : "windows_dpapi_credentials")
            : "existing_session";
          merchantPhase = false;
          restoredTarget = false;
          await navigate();
          attempt = -1; // Each surface retains the original bounded wait.
          continue;
        }
        const text = await page.locator("body").innerText({ timeout: 1000 }).catch(() => "");
        // Re-inspect an allowed passport redirect that arrived during the
        // preceding asynchronous frame/body reads, before any credential action.
        if (merchantPhase && isJdLogisticsLoginOrigin(page.url())) {
          await browserStep(() => page.waitForTimeout(400));
          continue;
        }
        if (/验证码|扫码登录|短信验证|安全验证|密码登录/.test(text)) fail("LOGIN_REQUIRED");
        if (origin(page.url()) !== expectedPortal) {
          if (isJdLogisticsRedirectTransitionOrigin(page.url()) && ++transitionHops <= 15) {
            await browserStep(() => page.waitForTimeout(400));
            continue;
          }
          fail("LOGIN_ORIGIN_REJECTED");
        }
        transitionHops = 0;
        if (!merchantPhase && businesses.length === 1 && await businesses[0].locator("body").isVisible().catch(() => false)) {
          // Existing precise department identity verification still follows.
          await assertOwner();
          return businesses[0];
        }
        if (attempted && !restoredTarget && text.trim() && page.url() !== targetUrl()) {
          restoredTarget = true;
          await navigate();
          // The post-login redirect and this restore used up part of the budget;
          // the restored page gets the full bounded wait to render (once per surface).
          attempt = -1;
        }
      }
      await browserStep(() => page.waitForTimeout(400));
    }
    await capture(page);
    return fail(attempted ? "LOGIN_NOT_COMPLETED_MANUAL_ACTION" : merchantPhase ? "LOGIN_FORM_NOT_READY_MANUAL_ACTION" : "BUSINESS_FRAME_NOT_READY");
  };
}
