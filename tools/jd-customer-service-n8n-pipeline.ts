import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { jdCustomerServiceWorkflow as contract, JdCustomerServiceWorkflowError, type CustomerServicePeriod } from "../lib/jd/customer-service-workflow";
import { defaultJdChromiumRunLockDirectory } from "../lib/jd/chromium-run-lock";
import type { validateJdStoreRegistry } from "../lib/jd/store-registry";
import { launchDedicatedChrome, closeChromeBrowser } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { allowJdAutomaticVerificationWindow, jdBrowserLaunchMode, isJdManualVerificationFailure, revealJdBrowserForInteractiveFailure } from "../lib/jd/browser-mode";
import { isJdManualVerifyWindowOpenError, jdManualVerifyWindowMarkerPath, jdManualVerifyWindowOpenCode } from "../lib/jd/manual-verify-window";
import { ensureJdStoreAuthenticatedSession, jdLoginGateReason } from "./jd-saved-login";
import { assertCustomerServiceShop, exportCustomerServiceView, openCustomerServicePage, type CustomerServiceExportCheckpoint } from "./jd-customer-service-export";
import { buildCustomerServiceDailyFiles } from "./jd-customer-service-daily-files";
import { importCustomerServiceDay, verifyCustomerServiceBatch, type CustomerServiceBatchProof } from "./jd-customer-service-import";

function reject(code: string): never { throw new JdCustomerServiceWorkflowError(code); }
export function customerServiceFailureCode(error: unknown) {
  if (error instanceof JdCustomerServiceWorkflowError) return error.code;
  if (isJdManualVerifyWindowOpenError(error)) return jdManualVerifyWindowOpenCode;
  if (error instanceof Error) {
    if (error.name === "TimeoutError") return /page\.(?:goto|reload)/.test(error.message) ? "CUSTOMER_SERVICE_NAVIGATION_TIMEOUT" : "CUSTOMER_SERVICE_CONTROL_TIMEOUT";
    if (/登录状态在有界等待后仍无法确认/.test(error.message)) return "CUSTOMER_SERVICE_LOGIN_PENDING";
    if (/waiting_login：/.test(error.message)) return "LOGIN_GATE_MANUAL_ACTION";
  }
  return "CUSTOMER_SERVICE_FAILED_MANUAL_ACTION";
}
/**
 * `LOGIN_GATE_MANUAL_ACTION` collapses nine distinct login-gate causes, and the
 * message that distinguishes them is deliberately dropped so page text and
 * signed URLs cannot leak. Carry the throw site's fixed reason token instead: it
 * is a closed vocabulary with no remote text, so an operator can tell a captcha
 * (go and clear it) from a slow surface (it retries itself) without reading the
 * original page. Returns undefined when the failure is not a login gate.
 */
export function customerServiceFailureReason(error: unknown) {
  return jdLoginGateReason(error) ?? (error instanceof JdCustomerServiceWorkflowError ? error.detailCode : undefined);
}
export function customerServiceHelperError(stage: string, busy: boolean, route: string, executionId: string | null, owner: string | null) {
  if (!executionId || !/^[A-Za-z0-9_-]{1,96}$/.test(executionId)) return { error: "invalid_execution_id" };
  if (!owner || executionId !== owner) return { error: "execution_mismatch" };
  if (busy) return { error: "pipeline_busy" };
  // Single self-contained call (task-queue autoimport, mirroring
  // jd-logistics-runner's/jd-promotion-runner's/jd-market-runner's own
  // "autoimport-run" admission): only a fresh claim is admitted.
  if (route !== "/jd/customer-service/autoimport-run") return { error: "customer_service_route_removed" };
  return stage === "ready"
    ? null
    : { error: "invalid_stage" as const, expected: "ready", actual: stage };
}
/**
 * Opens the store's dedicated Chromium profile, authenticates, verifies the
 * shop, and exports both views (list then messages) into `downloadDirectory`.
 * Must be called from inside `withJdChromiumRunLock("jd-customer-service", ...)`
 * -- it does not take the lock itself, since the caller
 * (`tools/autoimport/jd-customer-service-runner.ts`'s session) needs the lock held across this call and the split+import step that
 * follows it.
 *
 * `onStep`/`onCheckpoint` let the caller persist whatever state it tracks
 * without
 * this function knowing about plan files. `revealVerifyWindowOn` controls
 * whether a manual-verification failure opens a visible window for the
 * operator (default true); the autoimport runner must decide this itself based on its own
 * needs_human classification, so it is injectable rather than hardcoded true.
 *
 * Extracted from the retired n8n plan/run step's browser segment (registry check, launchDedicatedChrome with
 * jdBrowserLaunchMode(false), ownsBrowser check, single-context check,
 * viewport, openCustomerServicePage with ensureJdStoreAuthenticatedSession,
 * assertCustomerServiceShop, both views via exportCustomerServiceView,
 * revealJdBrowserForInteractiveFailure on a manual-verification failure at
 * open, closing only the browser this call launched) -- only parameterized.
 */
export async function exportCustomerServicePair(input: {
  root: string; store: Awaited<ReturnType<typeof validateJdStoreRegistry>>[number];
  storeKey: string; period: CustomerServicePeriod; downloadDirectory: string;
  onStep: (step: string) => void;
  onCheckpoint: (view: "list" | "messages", checkpoint: CustomerServiceExportCheckpoint) => Promise<void>;
  revealVerifyWindowOnManualVerification?: boolean;
  /** Mirrors the old inline `browserClosed` bookkeeping (false once this call
   * owns a launched browser, true only after it was actually closed). */
  onBrowserClosedChange?: (closed: boolean) => void;
}) {
  const { root, store, storeKey, period, downloadDirectory } = input;
  const revealVerifyWindow = input.revealVerifyWindowOnManualVerification ?? true;
  let ownsBrowser = false;
  let browser: Awaited<ReturnType<typeof connectPlaywrightBrowser>> | undefined;
  let browserClosed = true;
  let step = "browser_start";
  let revealVerifyWindowThisRun = false;
  try {
    ownsBrowser = Boolean(await launchDedicatedChrome({ executablePath: store.browser.executablePath,
      profileDirectory: store.browser.userDataDir, profileName: store.browser.profileName,
      port: store.browser.debugPort, startUrl: "about:blank", ...jdBrowserLaunchMode(false) }));
    if (!ownsBrowser) reject("DEDICATED_BROWSER_ALREADY_IN_USE_MANUAL_ACTION");
    browserClosed = false; input.onBrowserClosedChange?.(false);
    browser = await connectPlaywrightBrowser(store.browser.debugPort);
    const contexts = browser.contexts();
    if (contexts.length !== 1) reject("BROWSER_CONTEXT_AMBIGUOUS_MANUAL_ACTION");
    const page = await openOwnedJdPage(browser);
    await page.setViewportSize({ width: 1920, height: 1080 });
    step = "open_customer_service_page"; input.onStep(step);
    await openCustomerServicePage(page, () => ensureJdStoreAuthenticatedSession(page, store), storeKey);
    const assertStore = async () => { await assertCustomerServiceShop(page, false, storeKey); };
    for (const view of ["list", "messages"] as const) {
      step = `export_${view}`; input.onStep(step);
      await exportCustomerServiceView({ page, period, view, downloadDirectory, assertStore,
        checkpoint: async checkpoint => { await input.onCheckpoint(view, checkpoint); } });
    }
  } catch (error) {
    revealVerifyWindowThisRun = revealVerifyWindow && ownsBrowser && step === "open_customer_service_page" && isJdManualVerificationFailure(error);
    throw error;
  } finally {
    try { await browser?.close(); }
    finally { if (ownsBrowser) { await closeChromeBrowser(store.browser.debugPort); browserClosed = true; input.onBrowserClosedChange?.(true); } }
    if (allowJdAutomaticVerificationWindow && revealVerifyWindowThisRun && browserClosed) {
      // Only for the operator to clear verification; the run still fails
      // and nothing attaches to this window. Opening it is best effort.
      await revealJdBrowserForInteractiveFailure({ executablePath: store.browser.executablePath,
        profileDirectory: store.browser.userDataDir, profileName: store.browser.profileName,
        port: store.browser.debugPort, startUrl: contract.entryUrl, storeKey: store.storeKey, shopName: store.shopName,
        markerPath: jdManualVerifyWindowMarkerPath(defaultJdChromiumRunLockDirectory(root)) }).catch(() => undefined);
    }
  }
  return { browserClosed, step };
}

export type CustomerServiceCountEvidence = {
  version: 1; outcome: "accepted_by_list_total" | "rejected";
  listPromptCount?: number; messagesPromptCount?: number; listTotal?: number; fileSessionCount?: number;
  observedAt: string;
};
/** Counts only, no customer content. Written only when the counts disagree. */
async function recordCountEvidence(downloadDirectory: string, value: Omit<CustomerServiceCountEvidence, "version" | "observedAt">) {
  const evidence: CustomerServiceCountEvidence = { version: 1, ...value, observedAt: new Date().toISOString() };
  await mkdir(downloadDirectory, { recursive: true });
  await writeFile(path.join(downloadDirectory, "count-evidence.json"), JSON.stringify(evidence, null, 2));
}

/**
 * Splits an already-exported, already-paired session+chat file into daily
 * files (`buildCustomerServiceDailyFiles`), writes each day's pair under
 * `downloadDirectory` with flag "wx" (never overwrites), imports it
 * (`importCustomerServiceDay`) and re-verifies the published batch
 * (`verifyCustomerServiceBatch`), parameterized on `downloadDirectory` and
 * `baseUrl`.
 *
 * `onDaily`/`onDayStart`/`onDayImported`/`onDayVerified` let the caller
 * observe each step; the runner heartbeats and reports once per claimed
 * source, not per day.
 */
export async function importCustomerServiceDailyPair(input: {
  storeKey: string; period: CustomerServicePeriod; downloadDirectory: string; baseUrl: string;
  sessionCheckpoint: CustomerServiceExportCheckpoint; chatCheckpoint: CustomerServiceExportCheckpoint;
  /** Defaults to the real global fetch; injectable only so tests can exercise this against a fake HTTP
   * layer without a real Django server on :3000. */
  request?: typeof fetch;
  onDaily?: (daily: ReturnType<typeof buildCustomerServiceDailyFiles>) => Promise<void>;
  onDayStart?: (date: string) => Promise<void>;
  onDayImported?: (proof: CustomerServiceBatchProof) => Promise<void>;
  onDayVerified?: (date: string) => Promise<void>;
}) {
  const { storeKey, period, downloadDirectory, baseUrl, sessionCheckpoint: sessions, chatCheckpoint: chats, request = fetch } = input;
  if (!sessions?.savedPath || !chats?.savedPath || sessions.phase !== "downloaded" || chats.phase !== "downloaded")
    reject("PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION");
  const counts = { listPromptCount: sessions.sourceCount, messagesPromptCount: chats.sourceCount, listTotal: sessions.listTotal };
  if (sessions.sourceCount !== chats.sourceCount) {
    await recordCountEvidence(downloadDirectory, { outcome: "rejected", ...counts });
    reject("PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION");
  }
  const sourceSessionBytes = await readFile(sessions.savedPath); const sourceChatBytes = await readFile(chats.savedPath);
  const daily = buildCustomerServiceDailyFiles(sourceSessionBytes, sourceChatBytes, period, storeKey, { negativeDurationToMissing: true });
  if (daily.sourceSessionSha256 !== sessions.sha256 || daily.sourceChatSha256 !== chats.sha256)
    reject("SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION");
  // JD's export prompt can disagree with its own list for the same filters
  // (2026-12-14 cutmeat store: prompt 5180, list total and file both 5179).
  // The file must then equal the list total exactly; there is no tolerance.
  const fileSessionCount = daily.summary.sessionCount;
  if (fileSessionCount !== sessions.sourceCount) {
    const accepted = fileSessionCount === sessions.listTotal;
    await recordCountEvidence(downloadDirectory, { outcome: accepted ? "accepted_by_list_total" : "rejected", ...counts, fileSessionCount });
    if (!accepted) reject("SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION");
  }
  await mkdir(downloadDirectory, { recursive: true });
  await input.onDaily?.(daily);
  const proofs: CustomerServiceBatchProof[] = [];
  for (const day of daily.files) {
    await writeFile(path.join(downloadDirectory, `${day.date}.xlsx`), day.sessionBytes, { flag: "wx" });
    await writeFile(path.join(downloadDirectory, `${day.date}.log`), day.chatBytes, { flag: "wx" });
    await input.onDayStart?.(day.date);
    const proof = await importCustomerServiceDay(day, baseUrl, request, storeKey);
    proofs.push(proof);
    await input.onDayImported?.(proof);
    await verifyCustomerServiceBatch(proof, baseUrl, request, storeKey);
    await input.onDayVerified?.(day.date);
  }
  return { daily, proofs };
}
