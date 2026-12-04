import { isDeepStrictEqual } from "node:util";
import { inspectCustomerServiceRecovery, claimCustomerServiceRecovery, verifyCustomerServiceRecoveryClaim, type CustomerServiceSourceRecovery } from "./jd-customer-service-source-recovery";
import type { CustomerServiceDurationAnomaly } from "./jd-customer-service-duration-normalization";
import { createHash } from "node:crypto";
import { lstat, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { jdCustomerServiceWorkflow as contract, customerServicePeriod, assertCustomerServicePeriod, JdCustomerServiceWorkflowError, type CustomerServicePeriod } from "../lib/jd/customer-service-workflow";
import { customerServiceStore } from "../lib/jd/customer-service-stores";
import { withJdChromiumRunLock, defaultJdChromiumRunLockDirectory } from "../lib/jd/chromium-run-lock";
import { withJackyunRunLock } from "../lib/jackyun/run-lock";
import { writeJsonAtomic, writeJsonDurable } from "../lib/jackyun/json-file";
import { validateJdStoreRegistry } from "../lib/jd/store-registry";
import { launchDedicatedChrome, closeChromeBrowser } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { jdBrowserLaunchMode, isJdManualVerificationFailure, revealJdBrowserForInteractiveFailure } from "../lib/jd/browser-mode";
import { isJdManualVerifyWindowOpenError, jdManualVerifyWindowMarkerPath, jdManualVerifyWindowOpenCode } from "../lib/jd/manual-verify-window";
import { ensureJdStoreAuthenticatedSession, jdLoginGateReason } from "./jd-saved-login";
import { assertCustomerServiceShop, exportCustomerServiceView, openCustomerServicePage, type CustomerServiceExportCheckpoint } from "./jd-customer-service-export";
import { buildCustomerServiceDailyFiles } from "./jd-customer-service-daily-files";
import { importCustomerServiceDay, verifyCustomerServiceBatch, type CustomerServiceBatchProof } from "./jd-customer-service-import";
import { assertCustomerServiceSourceRecoveryNotClosed, consumeCustomerServiceOperatorClosure } from "./jd-customer-service-operator-reconcile";
import { closeCustomerServiceConfirmedPartialImport, closeCustomerServicePreSubmitFailure, confirmedPartialImportDeadlineMs, customerServiceControlBytes, isCustomerServiceConfirmedPartialImport } from "./jd-customer-service-failure-closure";
import { sealCustomerServiceExecutionEvidence } from "../lib/jackyun/n8n-preflight-evidence";

export type CustomerServiceN8nPlan = {
  storeKey?: string; shopId?: string; shopName?: string;
  version: 1; executionId: string; period: CustomerServicePeriod;
  createdAt: string; updatedAt: string;
  stage: "planned" | "running" | "executed" | "completed" | "failed";
  source: Partial<Record<"list" | "messages", CustomerServiceExportCheckpoint>>;
  sourceRecovery?: CustomerServiceSourceRecovery;
  derivedDirectory?: string;
  durationAnomalies?: CustomerServiceDurationAnomaly[];
  normalizedSessionSha256?: string;
  importingDate?: string;
  proofs: CustomerServiceBatchProof[];
  sourceSessionSha256?: string; sourceChatSha256?: string;
  sourceCounts?: { listRows: number; logSessions: number; ambiguous: number };
  dailyFiles?: Array<{ date: string; sessionSha256: string; chatSha256: string; contentSha256: string; conversationCount: number }>;
  failureCode?: string;
  failureBoundary?: { version: 1; browserClosed: boolean; step: string; preSubmitView?: "messages"; failureReason?: string };
  operatorVerification?: { authorizationId: string; originalPlanSha256: string; completedAt: string };
};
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
export function customerServicePlanFiles(root: string, executionId: string, storeKey = contract.storeKey as string) {
  const store = customerServiceStore(storeKey);
  if (!/^[A-Za-z0-9_-]{1,96}$/.test(executionId)) reject("INVALID_EXECUTION_ID");
  const base = path.join(root, "outputs", "jd-customer-service-pipeline");
  const directory = store.storeKey === contract.storeKey ? base : path.join(base, store.storeKey);
  return { directory, plan: path.join(directory, `${executionId}.json`), active: path.join(directory, "active.json"), lock: path.join(directory, "planning.lock") };
}
export function customerServiceHelperError(stage: string, busy: boolean, route: string, executionId: string | null, owner: string | null, restoreExecuted = false) {
  if (!executionId || !/^[A-Za-z0-9_-]{1,96}$/.test(executionId)) return { error: "invalid_execution_id" };
  if (!owner || executionId !== owner) return { error: "execution_mismatch" };
  if (busy) return { error: "pipeline_busy" };
  if (route === "/jd/customer-service/autoimport-run") {
    // Single self-contained call (plan B autoimport task, mirroring
    // jd-logistics-runner's/jd-promotion-runner's/jd-market-runner's own
    // "autoimport-run" admission): no plan/run/verify sequence, so it only
    // admits a fresh claim that has not started any of the legacy n8n steps.
    return stage === "ready"
      ? null
      : { error: "invalid_stage" as const, expected: "ready", actual: stage };
  }
  const expected = stage === "ready" ? restoreExecuted ? "verify" : "plan" : stage === "planned" ? "run" : stage === "executed" ? "verify" : null;
  return expected && route === `/jd/customer-service/${expected}` ? null : { error: "customer_service_stage_mismatch" };
}
export async function planCustomerServiceRun(root: string, executionId: string, now = new Date(), storeKey = contract.storeKey as string, recoverySha256?: string, clock: () => number = () => performance.now()) {
  const store = customerServiceStore(storeKey);
  const files = customerServicePlanFiles(root, executionId, store.storeKey);
  await mkdir(files.directory, { recursive: true });
  return withJackyunRunLock({ runId: `cs-plan-${executionId}`, purpose: "jd-customer-service-plan", lockDirectory: files.lock }, async () => {
    if (await lstat(files.plan).then(() => true, error => { if (error.code === "ENOENT") return false; throw error; })) reject("RUN_REPLAY_REQUIRES_RECONCILIATION_MANUAL_ACTION");
    let active: { executionId?: string } | undefined;
    try { active = JSON.parse((await customerServiceControlBytes(files.active)).toString("utf8")); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") reject("ACTIVE_PLAN_INVALID_MANUAL_ACTION"); }
    let recovered: Awaited<ReturnType<typeof inspectCustomerServiceRecovery>> | undefined;
    let recovery: CustomerServiceSourceRecovery | undefined;
    let closedPreviousBytes: Uint8Array | undefined;
    let closureDeadline: number | undefined;
    if (recoverySha256 && !active) reject("SOURCE_RECOVERY_REJECTED_MANUAL_ACTION");
    if (active) {
      if (typeof active.executionId !== "string") reject("ACTIVE_PLAN_INVALID_MANUAL_ACTION");
      const previousBytes = await customerServiceControlBytes(customerServicePlanFiles(root, active.executionId, store.storeKey).plan);
      const previous = JSON.parse(previousBytes.toString("utf8")) as CustomerServiceN8nPlan;
      if (previous.executionId !== active.executionId || previous.version !== 1) reject("ACTIVE_PLAN_INVALID_MANUAL_ACTION");
      assertCustomerServicePlanStore(previous, store.storeKey);
      if (recoverySha256) {
        await assertCustomerServiceSourceRecoveryNotClosed(root, previous, previousBytes);
        recovered = await inspectCustomerServiceRecovery({ root, storeKey: store.storeKey, executionId, approvalSha256: recoverySha256, previous, previousBytes, period: customerServicePeriod(now) });
        recovery = { approvalSha256: recoverySha256, originalExecutionId: previous.executionId, kind: recovered.approval.kind };
        await claimCustomerServiceRecovery(root, recovery, store.storeKey, executionId);
      } else if (previous.stage !== "completed") {
        // Best effort: copy the old execution's fixed metadata before n8n prunes it.
        try { sealCustomerServiceExecutionEvidence(files.directory, store.storeKey, previous.executionId); } catch { /* closure below remains authoritative */ }
        try {
          if (!await consumeCustomerServiceOperatorClosure(root, previous, previousBytes, executionId)) {
            // The partial-import closure is slow (live readback); n8n gives A 120s, so it carries its own 75s deadline.
            if (isCustomerServiceConfirmedPartialImport(previous)) {
              closureDeadline = clock() + confirmedPartialImportDeadlineMs;
              await closeCustomerServiceConfirmedPartialImport(root, previous, previousBytes, executionId, files.directory, { deadline: closureDeadline, now: clock });
            } else await closeCustomerServicePreSubmitFailure(root, previous, previousBytes, executionId, files.directory);
          }
        }
        catch (error) {
          // An open verification window only delays the closure; keep it retryable.
          if (isJdManualVerifyWindowOpenError(error)) throw error;
          reject("PREVIOUS_RUN_UNRESOLVED_MANUAL_ACTION");
        }
        closedPreviousBytes = previousBytes;
      }
    }
    const createdAt = new Date().toISOString();
    const plan: CustomerServiceN8nPlan = { version: 1, storeKey: store.storeKey, shopName: store.shopName, shopId: store.shopId, executionId, period: customerServicePeriod(now), createdAt, updatedAt: createdAt, stage: "planned", source: recovered?.source ?? {}, proofs: [], ...(recovery ? { sourceRecovery: recovery } : {}) };
    if (closedPreviousBytes && active) {
      // n8n may already have given up on A; never leave a stray planned plan behind.
      if (closureDeadline !== undefined && clock() >= closureDeadline) reject("PREVIOUS_RUN_UNRESOLVED_MANUAL_ACTION");
      if (!Buffer.from(await customerServiceControlBytes(customerServicePlanFiles(root, active.executionId!, store.storeKey).plan)).equals(closedPreviousBytes)
        || !isDeepStrictEqual(JSON.parse((await customerServiceControlBytes(files.active)).toString("utf8")), active)) reject("PREVIOUS_RUN_UNRESOLVED_MANUAL_ACTION");
      await writeJsonDurable(files.plan, plan, true);
      await writeJsonDurable(files.active, { executionId });
    } else {
      await writeFile(files.plan, JSON.stringify(plan), { flag: "wx" });
      await writeJsonAtomic(files.active, { executionId });
    }
    return plan;
  });
}
export function assertCustomerServicePlanStore(plan: CustomerServiceN8nPlan, expectedKey = plan.storeKey ?? contract.storeKey) {
  assertCustomerServicePeriod(plan.period);
  const store = customerServiceStore(expectedKey);
  if ((plan.storeKey ?? contract.storeKey) !== store.storeKey
    || (plan.storeKey !== undefined && (plan.shopName !== store.shopName || plan.shopId !== store.shopId))
    || (plan.storeKey === undefined && (plan.shopName !== undefined || plan.shopId !== undefined))) reject("PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION");
  return store;
}
/**
 * Opens the store's dedicated Chromium profile, authenticates, verifies the
 * shop, and exports both views (list then messages) into `downloadDirectory`.
 * Must be called from inside `withJdChromiumRunLock("jd-customer-service", ...)`
 * -- it does not take the lock itself, since the caller (the old n8n `run`
 * step below, or `tools/autoimport/jd-customer-service-runner.ts`'s session)
 * needs the lock held across this call and the split+import step that
 * follows it.
 *
 * `onStep`/`onCheckpoint` let the caller persist whatever state it tracks
 * (the old n8n plan's `save()`, or nothing at all for the new runner) without
 * this function knowing about plan files. `revealVerifyWindowOn` controls
 * whether a manual-verification failure opens a visible window for the
 * operator -- the old n8n path always does (silent automation, 方案 B-era);
 * the new autoimport runner must decide this itself based on its own
 * needs_human classification, so it is injectable rather than hardcoded true.
 *
 * Every step here is byte-for-byte the old `runCustomerServicePlan`'s own
 * browser segment (registry check, launchDedicatedChrome with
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
   * owns a launched browser, true only after it was actually closed), so the
   * old n8n path's failureBoundary stays exact even when this call throws. */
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
    const page = await contexts[0].newPage();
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
    if (revealVerifyWindowThisRun && browserClosed) {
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

/**
 * Splits an already-exported, already-paired session+chat file into daily
 * files (`buildCustomerServiceDailyFiles`), writes each day's pair under
 * `downloadDirectory` with flag "wx" (never overwrites), imports it
 * (`importCustomerServiceDay`) and re-verifies the published batch
 * (`verifyCustomerServiceBatch`) -- the same split/import/verify loop
 * `runCustomerServicePlan` always ran, now parameterized on
 * `downloadDirectory` and `baseUrl` instead of a plan's own fixed
 * `"http://localhost:3000"` and `store.browser.downloadDir`-derived path.
 *
 * `onDaily`/`onDayStart`/`onDayImported`/`onDayVerified` let the caller
 * persist whatever state it tracks per step (the old n8n plan's `save()`
 * calls at each of those points; nothing for the new runner, which instead
 * heartbeats and reports once per claimed source, not per day). The return
 * value carries everything the old plan needs to assign into its own fields
 * without this function importing the plan type.
 */
export async function importCustomerServiceDailyPair(input: {
  storeKey: string; period: CustomerServicePeriod; downloadDirectory: string; baseUrl: string;
  sessionCheckpoint: CustomerServiceExportCheckpoint; chatCheckpoint: CustomerServiceExportCheckpoint;
  /** Defaults to the real global fetch, matching the old plan's own fixed
   * calls -- injectable only so tests can exercise this against a fake HTTP
   * layer without a real Django server on :3000. */
  request?: typeof fetch;
  onDaily?: (daily: ReturnType<typeof buildCustomerServiceDailyFiles>) => Promise<void>;
  onDayStart?: (date: string) => Promise<void>;
  onDayImported?: (proof: CustomerServiceBatchProof) => Promise<void>;
  onDayVerified?: (date: string) => Promise<void>;
}) {
  const { storeKey, period, downloadDirectory, baseUrl, sessionCheckpoint: sessions, chatCheckpoint: chats, request = fetch } = input;
  if (!sessions?.savedPath || !chats?.savedPath || sessions.phase !== "downloaded" || chats.phase !== "downloaded"
    || sessions.sourceCount !== chats.sourceCount) reject("PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION");
  const sourceSessionBytes = await readFile(sessions.savedPath); const sourceChatBytes = await readFile(chats.savedPath);
  const daily = buildCustomerServiceDailyFiles(sourceSessionBytes, sourceChatBytes, period, storeKey, { negativeDurationToMissing: true });
  if (daily.sourceSessionSha256 !== sessions.sha256 || daily.sourceChatSha256 !== chats.sha256
    || daily.summary.sessionCount !== sessions.sourceCount) reject("SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION");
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

export async function runCustomerServicePlan(root: string, plan: CustomerServiceN8nPlan) {
  const identity = assertCustomerServicePlanStore(plan);
  if (plan.stage !== "planned" || plan.proofs.length || (!plan.sourceRecovery && Object.keys(plan.source).length)) reject("RUN_REPLAY_REQUIRES_RECONCILIATION_MANUAL_ACTION");
  const files = customerServicePlanFiles(root, plan.executionId, identity.storeKey);
  if (plan.sourceRecovery) {
    await verifyCustomerServiceRecoveryClaim(root, plan.sourceRecovery, identity.storeKey, plan.executionId);
    const previousBytes = await readFile(customerServicePlanFiles(root, plan.sourceRecovery.originalExecutionId, identity.storeKey).plan);
    const previous = JSON.parse(previousBytes.toString("utf8")) as CustomerServiceN8nPlan;
    const checked = await inspectCustomerServiceRecovery({ root, storeKey: identity.storeKey, executionId: plan.executionId, approvalSha256: plan.sourceRecovery.approvalSha256, previous, previousBytes, period: plan.period });
    if (!isDeepStrictEqual(checked.source, plan.source)) reject("SOURCE_RECOVERY_REJECTED_MANUAL_ACTION");
  }
  const save = () => { plan.updatedAt = new Date().toISOString(); return writeJsonAtomic(files.plan, plan); };
  plan.stage = "running"; await save();
  let browserClosed = true;
  let step = "browser_start";
  try {
    await withJdChromiumRunLock("jd-customer-service", async () => {
      const registry = JSON.parse(await readFile(path.join(root, "config", "jd-store-accounts.json"), "utf8"));
      const store = validateJdStoreRegistry(registry, root).find(item => item.storeKey === identity.storeKey);
      if (!store?.enabled || store.shopName !== identity.shopName || store.shopId !== identity.shopId) reject("STORE_REGISTRY_MISMATCH_MANUAL_ACTION");
      const downloadDirectory = path.join(store.browser.downloadDir, "customer-service", plan.executionId);
      if (plan.sourceRecovery?.kind !== "downloaded_pair") {
        const exported = await exportCustomerServicePair({
          root, store, storeKey: identity.storeKey, period: plan.period, downloadDirectory,
          onStep: value => { step = value; },
          onBrowserClosedChange: closed => { browserClosed = closed; },
          onCheckpoint: async (view, checkpoint) => { plan.source[view] = { ...checkpoint, observedAt: new Date().toISOString() }; await save(); },
        });
        browserClosed = exported.browserClosed;
      }
      if (plan.sourceRecovery?.kind === "downloaded_pair") plan.derivedDirectory = downloadDirectory;
      const sessions = plan.source.list; const chats = plan.source.messages;
      await importCustomerServiceDailyPair({
        storeKey: identity.storeKey, period: plan.period, downloadDirectory, baseUrl: "http://localhost:3000",
        sessionCheckpoint: sessions!, chatCheckpoint: chats!,
        onDaily: async value => {
          plan.durationAnomalies = value.durationAnomalies; plan.normalizedSessionSha256 = value.normalizedSessionSha256;
          plan.sourceSessionSha256 = value.sourceSessionSha256; plan.sourceChatSha256 = value.sourceChatSha256;
          plan.sourceCounts = { listRows: value.summary.sessionCount, logSessions: value.summary.chatSessionCount, ambiguous: value.summary.ambiguousCount };
          plan.dailyFiles = value.files.map(({ date, sessionSha256, chatSha256, contentSha256, conversationCount }) => ({ date, sessionSha256, chatSha256, contentSha256, conversationCount }));
          await save();
          // 方案保留 (tests/jd-customer-service-readback-closure.test.ts "failure
          // boundary becomes import_days only after dailyFiles is saved, never
          // earlier"): must be set strictly after plan.dailyFiles is both
          // assigned and persisted, and strictly before the per-day import loop
          // starts -- matching the pre-refactor source's own line order.
          step = "import_days";
        },
        onDayStart: async date => { plan.importingDate = date; await save(); },
        onDayImported: async proof => { plan.proofs.push(proof); await save(); },
        onDayVerified: async () => { delete plan.importingDate; await save(); },
      });
    }, defaultJdChromiumRunLockDirectory(root));
    plan.stage = "executed"; await save();
    return publicCustomerServicePlan(plan);
  } catch (error) {
    plan.stage = "failed";
    plan.failureCode = customerServiceFailureCode(error);
    const failureReason = customerServiceFailureReason(error);
    // `failureReason` rides inside the boundary on purpose:
    // `isCustomerServicePreSubmitFailure` rejects unknown top-level plan keys, so
    // a new sibling of `failureCode` would make every pre-submit failure
    // uncloseable and re-create the self-locking loop that stalled four stores.
    plan.failureBoundary = { version: 1, browserClosed, step,
      ...(failureReason ? { failureReason } : {}),
      ...(step === "export_messages" && !plan.source.messages && ["CHAT_PAGE_MISMATCH", "CHAT_PAGE_NOT_READY_MANUAL_ACTION"].includes(plan.failureCode) ? { preSubmitView: "messages" as const } : {}) };
    await save();
    // Do not let browser exceptions leak page text or signed download URLs.
    // The reason is a fixed token from a closed vocabulary, never remote text.
    // A run blocked by an open verification window stays an ordinary failure.
    if (plan.failureCode === jdManualVerifyWindowOpenCode) throw error;
    throw new JdCustomerServiceWorkflowError(plan.failureCode.endsWith("_MANUAL_ACTION") ? plan.failureCode : `${plan.failureCode}_MANUAL_ACTION`,
      failureReason, { cause: error });
  }
}
// Restore only the original C operation. The caller must already own this exact
// execution and store in the helper; no A/B, export or import is invoked here.
export async function restoreAndVerifyCustomerServicePlan(root: string, executionId: string, storeKey: string) {
  const store = customerServiceStore(storeKey);
  const files = customerServicePlanFiles(root, executionId, store.storeKey);
  return withJackyunRunLock({ runId: `cs-verify-${executionId}`, purpose: "jd-customer-service-verify", lockDirectory: files.lock }, async () => {
    const activeBytes = await customerServiceControlBytes(files.active);
    const active = JSON.parse(activeBytes.toString("utf8")) as { executionId?: string };
    const planBytes = await customerServiceControlBytes(files.plan);
    const plan = JSON.parse(planBytes.toString("utf8")) as CustomerServiceN8nPlan;
    if (active.executionId !== executionId || plan.executionId !== executionId || plan.version !== 1 || plan.stage !== "executed"
      || plan.storeKey !== store.storeKey || plan.shopId !== store.shopId || plan.shopName !== store.shopName) reject("EXECUTED_PLAN_RESTORE_REJECTED_MANUAL_ACTION");
    assertCustomerServicePlanStore(plan, store.storeKey);
    return verifyCustomerServicePlan(root, plan, { beforeComplete: async () => {
      if (!Buffer.from(await customerServiceControlBytes(files.active)).equals(activeBytes)
        || !Buffer.from(await customerServiceControlBytes(files.plan)).equals(planBytes)) reject("EXECUTED_PLAN_RESTORE_CHANGED_MANUAL_ACTION");
    } });
  });
}
export type CustomerServiceVerifyOptions = {
  beforeComplete?: () => Promise<void>;
  beforeCommit?: () => Promise<void>;
  operatorVerification?: NonNullable<CustomerServiceN8nPlan["operatorVerification"]>;
};
export async function verifyCustomerServicePlan(root: string, plan: CustomerServiceN8nPlan, options?: CustomerServiceVerifyOptions) {
  const identity = assertCustomerServicePlanStore(plan);
  if (plan.stage !== "executed" || plan.importingDate || !plan.dailyFiles?.length
    || plan.proofs.length !== plan.dailyFiles.length) reject("INCOMPLETE_PLAN_MANUAL_ACTION");
  const session = plan.source.list; const chat = plan.source.messages;
  if (!session?.savedPath || !chat?.savedPath) reject("SOURCE_FILES_MISSING_MANUAL_ACTION");
  const digest = async (file: string) => createHash("sha256").update(await readFile(file)).digest("hex");
  if (await digest(session.savedPath) !== plan.sourceSessionSha256 || await digest(chat.savedPath) !== plan.sourceChatSha256) reject("SOURCE_HASH_CHANGED_MANUAL_ACTION");
  const reparse = buildCustomerServiceDailyFiles(await readFile(session.savedPath), await readFile(chat.savedPath), plan.period, identity.storeKey, { negativeDurationToMissing: true });
  if (reparse.normalizedSessionSha256 !== (plan.normalizedSessionSha256 ?? plan.sourceSessionSha256)
    || !isDeepStrictEqual(reparse.durationAnomalies, plan.durationAnomalies ?? [])
    || !isDeepStrictEqual(reparse.files.map(({ date, sessionSha256, chatSha256, contentSha256, conversationCount }) => ({ date, sessionSha256, chatSha256, contentSha256, conversationCount })), plan.dailyFiles)) reject("DAILY_SOURCE_EQUIVALENCE_CHANGED_MANUAL_ACTION");
  for (let index = 0; index < plan.dailyFiles.length; index++) {
    const day = plan.dailyFiles[index]; const proof = plan.proofs[index];
    if (day.date !== proof.date || day.conversationCount !== proof.conversationCount) reject("DAILY_BATCH_SCOPE_MISMATCH_MANUAL_ACTION");
    const directory = plan.derivedDirectory ?? path.dirname(session.savedPath);
    if (await digest(path.join(directory, `${day.date}.xlsx`)) !== day.sessionSha256
      || await digest(path.join(directory, `${day.date}.log`)) !== day.chatSha256) reject("DAILY_FILE_HASH_CHANGED_MANUAL_ACTION");
    await verifyCustomerServiceBatch(proof, "http://localhost:3000", fetch, identity.storeKey);
  }
  await options?.beforeComplete?.();
  await options?.beforeCommit?.();
  plan.stage = "completed"; plan.updatedAt = new Date().toISOString();
  if (options?.operatorVerification) plan.operatorVerification = options.operatorVerification;
  await writeJsonDurable(customerServicePlanFiles(root, plan.executionId, identity.storeKey).plan, plan);
  return publicCustomerServicePlan(plan);
}
export function publicCustomerServicePlan(plan: CustomerServiceN8nPlan) {
  const store = assertCustomerServicePlanStore(plan);
  return { ok: true, stage: plan.stage, executionId: plan.executionId, storeKey: store.storeKey, shopName: store.shopName,
    period: plan.period, importedDays: plan.proofs.length,
    sourceCounts: plan.sourceCounts,
    sourceDurationAnomalyCount: plan.durationAnomalies?.length ?? 0,
    recoveredSourceExecutionId: plan.sourceRecovery?.originalExecutionId ?? null,
    conversationCount: plan.proofs.reduce((sum, proof) => sum + proof.conversationCount, 0),
    warningTotalCount: plan.proofs.reduce((sum, proof) => sum + proof.warningTotalCount, 0) };
}
