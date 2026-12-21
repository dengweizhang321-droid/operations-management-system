import { readFile, mkdir, stat } from "node:fs/promises";
import { boundDownloadResumeMessage, JackyunDownloadFailure } from "../lib/jackyun/download-failure";
import { createHash } from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";
import { closeChromeBrowser, launchDedicatedChrome, readChromeUserAgent } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser, PlaywrightPageClient } from "../lib/jackyun/playwright-client";
import { readJackyunLoginConfig } from "../lib/jackyun/windows-dpapi";
import { authenticateMacVaultSession, getMacVaultChromeStatus, stopMacVaultChrome } from "../lib/jackyun/mac-vault";
import { inspectJackyunLoginSurface, submitJackyunDpapiLogin, verifyJackyunBrowserBinding, waitForJackyunDpapiSession, isJackyunLoginOrigin, resolveJackyunChromiumExecutable } from "../lib/jackyun/dpapi-login";
import { createDirectSession, readDirectTasks } from "../lib/jackyun/direct-export";
import { apiTaskWindowObserved, apiTaskWindowStart, assertApiServerClock } from "../lib/jackyun/api-clock";
import type { JackyunServerClock, JackyunHttpSession } from "../lib/jackyun/direct-http";
import { apiSha, jackyunApiTransport, readApiScope, prepareApiExport, buildApiParameters, type ApiTemplates } from "../lib/jackyun/api-plan";
import { validateDirectExportPayload } from "../lib/jackyun/direct-export";
import { selectNewWebSessionTask } from "../lib/jackyun/web-session-export";
import { downloadSignedOssExport } from "../lib/jackyun/oss-download";
import { assertBoundDownloadProvenance, type JackyunDownloadProvenance } from "../lib/jackyun/download-provenance";
import type { JackyunExportTaskBinding } from "../lib/jackyun/export-task";
import { jackyunCaptureDate, jackyunExportFirstPolicyVersion, jackyunExportOrder, type JackyunCurrentSnapshotEvidence, jackyunDateContext, type JackyunDateContext } from "../lib/jackyun/run-contract";
import { jackyunModuleOrder, type JackyunModule } from "../lib/jackyun/post-download";
import calibratedTemplates from "../config/jackyun-api-templates.json";
import { readJsonDurableOr as readJsonFileOr, writeJsonDurable as writeJsonAtomic } from "../lib/jackyun/json-file";
import type { BrowserHandoff } from "./jackyun-daily-runner";
import { jackyunSalesPeriod } from "../lib/jackyun/sales-period";

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
type ModuleState = { status: "prepared" | "submit_intent" | "submitted" | "handed_off"; preflightStartedAt: string; queryIntentAt: string; queryCompletedAt: string;
  sourceRows: number; payloadSha256: string; querySha256: string; permissionSha256: string; templateSha256: string; baselineIds: string[];
  serverClock?: JackyunServerClock; exportIntentAt?: string; pendingTaskId?: string; binding?: JackyunExportTaskBinding; filePath?: string; provenance?: JackyunDownloadProvenance; handoffSha256?: string;
  attachmentObjectSha256?: string; readyObservedAt?: string; refreshedBindings?: JackyunExportTaskBinding[] };
type ApiState = JackyunDateContext & { version: 1 | 2; runId: string; tenantId?: string; transport: typeof jackyunApiTransport; runDate: string; asOfDate: string; salesStartDate?: string; templateSha256: string; modules: Partial<Record<JackyunModule, ModuleState>> };
export type ApiExportOptions = JackyunDateContext & { runId: string; runDate: string; asOfDate: string; outputRoot: string; eventRoot: string; downloadDirectory: string;
  salesStartDate?: string;
  assertOwned?: () => Promise<void>;
  controllerVersion?: 2;
  beforeModule?: (module: JackyunModule, continuationOnly?: boolean) => Promise<void>; afterModule?: (module: JackyunModule) => Promise<void>; signal?: AbortSignal;
  resumeTaskBinding?: JackyunExportTaskBinding };

type LoginPage = { url(): string };
type LoginPageContext<T extends LoginPage> = { pages(): T[] };

/**
 * Wait for the dedicated browser's eligible page set to settle before using it.
 * A crashed or still-navigating profile can transiently expose zero or multiple
 * pages; returning immediately turns that transient state into a false login
 * failure and an unsafe retry loop.
 */
export async function waitForUniqueJackyunLoginPage<T extends LoginPage>(
  context: LoginPageContext<T>,
  { timeoutMs = 15_000, settleMs = 250 }: { timeoutMs?: number; settleMs?: number } = {},
) {
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1_000 || timeoutMs > 60_000
    || !Number.isSafeInteger(settleMs) || settleMs < 100 || settleMs > 2_000) {
    throw new Error("吉客云登录页面等待参数无效。");
  }
  const deadline = Date.now() + timeoutMs;
  let previousSignature = "";
  let previousPage: T | undefined;
  let stableSamples = 0;
  let counts = { eligible: 0, total: 0, blank: 0, jackyun: 0, other: 0 };
  while (Date.now() < deadline) {
    const pages = context.pages();
    const eligible = pages.filter((page) => page.url() === "about:blank" || isJackyunLoginOrigin(page.url()));
    const blank = pages.filter(page => page.url() === "about:blank").length;
    counts = { eligible: eligible.length, total: pages.length, blank, jackyun: eligible.length - blank, other: pages.length - eligible.length };
    const signature = eligible.map((page) => page.url()).join("\u0000");
    if (eligible.length === 1) {
      if (eligible[0] === previousPage && signature === previousSignature) stableSamples += 1;
      else stableSamples = 1;
      previousPage = eligible[0];
      previousSignature = signature;
      if (stableSamples >= 2) return eligible[0];
    } else {
      stableSamples = 0;
      previousPage = undefined;
      previousSignature = signature;
    }
    await new Promise((resolve) => setTimeout(resolve, settleMs));
  }
  // URLs may carry session tokens. Only bounded counts leave this function.
  const count = (value: number) => Math.min(value, 999999);
  throw new Error(`API_LOGIN_PAGE_NOT_UNIQUE: eligible=${count(counts.eligible)}; total=${count(counts.total)}; blank=${count(counts.blank)}; jackyun=${count(counts.jackyun)}; other=${count(counts.other)}`);
}

/** Caller owns the profile/run lock. Browser is used only for authentication and token publication. */
export async function withJackyunApiSession<T>(callback: (http: JackyunHttpSession, tenantId: string) => Promise<T>): Promise<T> {
  const login = await readJackyunLoginConfig(projectRoot);
  if (login.loginMode === "macos_workflow_vault") {
    const accountKey = login.vaultAccountKey ?? "jackyun";
    const before = await getMacVaultChromeStatus(accountKey);
    if (before.portOccupiedByOther) {
      throw new Error(`waiting_login：吉客云专用调试端口 ${login.debuggingPort} 已被其他进程占用，拒绝接管。`);
    }
    const launchedByUs = !before.running;
    const useHeadless = process.env.TERUISI_JACKYUN_VISIBLE !== "1";
    if (before.running && useHeadless && !/HeadlessChrome/i.test(await readChromeUserAgent(before.port))) {
      throw new Error("waiting_login：吉客云后台任务检测到专用浏览器的可见窗口，请关闭该窗口后重试。");
    }
    // The browser workflow-vault starts for us is stopped even when its login
    // fails: a headless window left on the login page helps nobody and holds
    // the dedicated port.
    try {
      const auth = await authenticateMacVaultSession(accountKey, {
        launchIfNeeded: launchedByUs,
        headless: useHeadless,
        waitSeconds: Math.max(10, Math.round(login.initialWaitMs / 1000)),
        afterSubmitWaitSeconds: Math.max(15, Math.round(login.afterSubmitWaitMs / 1000)),
      });
      if (auth.chromePort !== login.debuggingPort) {
        throw new Error(`waiting_login：workflow-vault 返回端口 ${auth.chromePort} 与配置端口 ${login.debuggingPort} 不一致。`);
      }
      const browser = await connectPlaywrightBrowser(login.debuggingPort);
      const context = browser.contexts()[0];
      let client: PlaywrightPageClient | undefined;
      try {
        if (!context) throw new Error("API_LOGIN_PAGE_NOT_UNIQUE: no_context");
        const page = await waitForUniqueJackyunLoginPage(context);
        if (!page.url().includes("mainframe_web_horizontal.html")) {
          await page.goto("https://web.jackyun.com/home/mainframe_web_horizontal.html", { waitUntil: "domcontentloaded", timeout: 60000 });
        }
        // Wait for Jackyun main shell + tenant label + signing utility to finish booting
        await page.waitForFunction(
          (expectedTenant: string) => {
            const sn = document.querySelector("#jlink-sn")?.textContent?.trim();
            const hasSign = typeof (window as unknown as { jkUtils?: { jkGetSign?: unknown } }).jkUtils?.jkGetSign === "function";
            return location.origin === "https://web.jackyun.com" && sn === expectedTenant && hasSign;
          },
          login.tenantId,
          { timeout: Math.max(15_000, login.initialWaitMs) },
        );
        client = new PlaywrightPageClient(page, await context.newCDPSession(page));
        await context.setOffline(true);
        return await callback(await createDirectSession(client, login.tenantId), login.tenantId);
      } finally {
        await context?.setOffline(false);
        client?.close();
        await browser.close();
      }
    } finally {
      if (launchedByUs) {
        await stopMacVaultChrome(accountKey).catch(() => {});
      }
    }
  }
  const chromePath = resolveJackyunChromiumExecutable();
  if (!(await stat(chromePath).catch(() => null))?.isFile()) {
    throw new Error("waiting_login：独立 Chromium 未安装，自动任务已停止。");
  }
  const launched = await launchDedicatedChrome({ executablePath: chromePath, profileDirectory: login.profileDirectory, port: login.debuggingPort,
    startUrl: "https://web.jackyun.com/home/mainframe_web_horizontal.html", headless: true });
  if (!launched) throw new Error("waiting_login：专用浏览器端口已占用，自动任务不会接管已打开的浏览器。");
  let ownedBrowserVerified = false;
  try {
    await verifyJackyunBrowserBinding({ chromePath, profileDirectory: login.profileDirectory, port: login.debuggingPort, headless: true, processId: launched.pid });
    ownedBrowserVerified = true;
    const browser = await connectPlaywrightBrowser(login.debuggingPort);
    const context = browser.contexts()[0];
    let client: PlaywrightPageClient | undefined;
    try {
      if (!context) throw new Error("API_LOGIN_PAGE_NOT_UNIQUE: no_context");
      const page = await waitForUniqueJackyunLoginPage(context);
      if (page.url() === "about:blank") await page.goto("https://web.jackyun.com/home/mainframe_web_horizontal.html", { waitUntil: "domcontentloaded", timeout: 60000 });
      await waitForJackyunDpapiSession({ inspect: () => inspectJackyunLoginSurface(page, login.tenantId), submit: () => submitJackyunDpapiLogin(page, login), initialWaitMs: login.initialWaitMs, afterSubmitWaitMs: login.afterSubmitWaitMs });
      client = new PlaywrightPageClient(page, await context.newCDPSession(page));
      await context.setOffline(true);
      return await callback(await createDirectSession(client, login.tenantId), login.tenantId);
    } finally {
      await context?.setOffline(false); client?.close(); await browser.close();
    }
  } finally {
    if (ownedBrowserVerified) await closeChromeBrowser(login.debuggingPort);
    else launched.kill();
  }
}

export async function runApiExports(options: ApiExportOptions, deps: { http?: JackyunHttpSession; tenantId?: string; templates?: ApiTemplates; taskTimeoutMs?: number; pollIntervalMs?: number; download?: Parameters<typeof downloadSignedOssExport>[1] } = {}) {
  // Whole-request task-wait cut-off. 20 minutes plus one 5-minute bound download
  // and the pre-export checks stays inside the 30-minute n8n B timeout; a pending
  // task then returns the normal recovery wait instead of an n8n timeout.
  const requestTaskDeadline = Date.now() + (deps.taskTimeoutMs === undefined ? 20 * 60_000 : Number.POSITIVE_INFINITY);
  const salesPeriod = jackyunSalesPeriod(options.asOfDate, options.salesStartDate);
  if (!/^[A-Za-z0-9._-]{1,96}$/.test(options.runId)
    || new Date(Date.parse(options.runDate + "T00:00:00Z") - 86400000).toISOString().slice(0, 10) !== options.asOfDate) throw new Error("API_RUN_SCOPE_INVALID");
  const templates = deps.templates ?? calibratedTemplates as ApiTemplates;
  const templateSha256 = apiSha(JSON.stringify(templates));
  const runDirectory = path.join(options.outputRoot, options.runId), eventDirectory = path.join(options.eventRoot, options.runId);
  const statePath = path.join(runDirectory, "api-controller-state.json");
  const state = await readJsonFileOr<ApiState>(statePath, { ...jackyunDateContext(options), version: options.controllerVersion ?? 1, runId: options.runId, transport: jackyunApiTransport, runDate: options.runDate, asOfDate: options.asOfDate, ...(options.salesStartDate !== undefined ? { salesStartDate: options.salesStartDate } : {}), templateSha256, modules: {} });
  if (![1, 2].includes(state.version) || state.runId !== options.runId || state.transport !== jackyunApiTransport || state.templateSha256 !== templateSha256
    || state.runDate !== options.runDate || state.asOfDate !== options.asOfDate || state.salesStartDate !== options.salesStartDate || !isDeepStrictEqual(jackyunDateContext(state), jackyunDateContext(options))) throw new Error("API_RUN_BINDING_CHANGED");
  const allowedHosts = ["jackyun-shortterm.oss-cn-zhangjiakou.aliyuncs.com"];
  const assertOwned = options.assertOwned ?? (async () => undefined);
  await assertOwned();
  const persist = async (target: string, value: unknown) => { await assertOwned(); await writeJsonAtomic(target, value); await assertOwned(); };
  const execute = async (session: JackyunHttpSession, tenantId: string) => {
    // Preserve the session object/private fields while fencing every local HTTP
    // action and its returned result. A late former owner cannot write progress.
    const http = { get serverClock() { return session.serverClock; }, request: async (...args: Parameters<JackyunHttpSession["request"]>) => {
      await assertOwned(); const result = await session.request(...args); await assertOwned(); return result;
    } } as unknown as JackyunHttpSession;
    if (state.tenantId !== undefined ? state.tenantId !== tenantId : Object.keys(state.modules).length > 0) throw new Error("API_TENANT_BINDING_CHANGED");
    state.tenantId = tenantId;
    const scope = await readApiScope(http, templates, tenantId);
    let pendingSeen = false;
    for (const moduleKey of jackyunExportOrder) {
      const entry = state.modules[moduleKey];
      if (pendingSeen && entry) throw new Error("API_STATE_MODULE_ORDER_INVALID");
      if (entry?.status !== "handed_off") pendingSeen = true;
    }
    for (const [key, entry] of Object.entries(state.modules)) {
      if (!jackyunExportOrder.includes(key as JackyunModule) || !entry || !["prepared", "submit_intent", "submitted", "handed_off"].includes(entry.status)
        || entry.permissionSha256 !== scope.permissionSha256 || entry.templateSha256 !== templateSha256
        || !Number.isSafeInteger(entry.sourceRows) || entry.sourceRows <= 0 || entry.sourceRows > 500000
        || ![entry.payloadSha256, entry.querySha256].every(value => /^[a-f0-9]{64}$/.test(value))
        || !Array.isArray(entry.baselineIds) || new Set(entry.baselineIds).size !== entry.baselineIds.length || !entry.baselineIds.every(value => /^sys-\d{1,20}$/.test(value))
        || entry.status !== "prepared" && !entry.exportIntentAt) throw new Error("API_STATE_EVIDENCE_INVALID");
      if (entry.exportIntentAt) apiTaskWindowStart(entry.serverClock, entry.exportIntentAt);
      if (state.version === 1 && ["attachmentObjectSha256", "readyObservedAt", "refreshedBindings"].some(field => Object.hasOwn(entry, field))) throw new Error("API_LEGACY_STATE_SCHEMA_CHANGED");
      const currentParameters = buildApiParameters(key as JackyunModule, templates.modules[key as JackyunModule], scope, options.asOfDate, options.salesStartDate);
      currentParameters.data.exportTotal = String(entry.sourceRows);
      const payload = validateDirectExportPayload(key as JackyunModule, new URLSearchParams(currentParameters.data).toString(), currentParameters.moduleCode, options.asOfDate, options.salesStartDate);
      if (payload.payloadSha256 !== entry.payloadSha256 || apiSha(JSON.stringify(currentParameters.query)) !== entry.querySha256) throw new Error("JACKYUN_API_SCOPE_MANUAL_ACTION：原模块参数或授权范围变化，禁止混合新旧文件。");
    }
    if (options.resumeTaskBinding) {
      const firstIncomplete = jackyunExportOrder.find(moduleKey => state.modules[moduleKey]?.status !== "handed_off");
      const entry = firstIncomplete ? state.modules[firstIncomplete] : undefined;
      const taskAlreadyBound = entry?.pendingTaskId === options.resumeTaskBinding.taskId
        && isDeepStrictEqual(entry.binding, options.resumeTaskBinding);
      const hasStoredBinding = entry?.pendingTaskId !== undefined || entry?.binding !== undefined;
      if (!firstIncomplete || options.resumeTaskBinding.module !== firstIncomplete || entry?.status !== "submitted"
        || hasStoredBinding && !taskAlreadyBound
        || entry.filePath || entry.provenance || entry.handoffSha256
        || options.resumeTaskBinding.sourceRows !== entry.sourceRows || entry.baselineIds.includes(options.resumeTaskBinding.taskId)) {
        throw new Error("API_RESUME_BINDING_INVALID");
      }
    }
    for (const moduleKey of jackyunExportOrder) {
      options.signal?.throwIfAborted();
      const stored = state.modules[moduleKey];
      const readyAt = stored?.readyObservedAt ?? (stored?.binding && stored.serverClock
        ? new Date(Date.parse(stored.binding.observedAt) - Date.parse(stored.serverClock.serverDate) + Date.parse(stored.serverClock.receivedAt)).toISOString() : undefined);
      const continuationOnly = stored?.status === "handed_off" || Boolean(stored?.binding && readyAt && jackyunCaptureDate(readyAt, options) === options.runDate)
        || moduleKey === "sales" && Boolean(stored?.exportIntentAt);
      if (jackyunCaptureDate(new Date().toISOString(), options) !== options.runDate && !continuationOnly) throw new Error("JACKYUN_CAPTURE_GENERATION_REQUIRED_MANUAL_ACTION：旧任务没有原采集日的完成附件证明；须协调旧请求后建立新实际采集日计划，不能标成旧快照。");
      if (state.version === 2 && stored?.status === "submit_intent" && !stored.pendingTaskId && !stored.binding) throw new Error("JACKYUN_SUBMIT_UNKNOWN_MANUAL_ACTION：原导出提交缺少受理回执和唯一任务绑定，需核查原请求；空列表或任务暂不可见均不能证明未执行。");
      await options.beforeModule?.(moduleKey, continuationOnly);
      const eventPath = path.join(eventDirectory, `${String(jackyunModuleOrder.indexOf(moduleKey) + 1).padStart(2, "0")}-${moduleKey}.json`);
      let entry = state.modules[moduleKey];
      if (entry?.status === "handed_off") {
        if (!entry.filePath || !entry.provenance || !entry.handoffSha256) throw new Error("API_ARCHIVE_INCOMPLETE");
        assertBoundDownloadProvenance(entry.provenance, allowedHosts, { runId: options.runId, module: moduleKey, policyVersion: jackyunExportFirstPolicyVersion });
        if (apiSha(await readFile(eventPath, "utf8")) !== entry.handoffSha256) throw new Error("API_ARCHIVE_CHANGED");
        // File SHA is over bytes, never decoded text.
        const bytes = await readFile(entry.filePath);
        if (createHash("sha256").update(bytes).digest("hex") !== entry.provenance.sha256 || bytes.length !== entry.provenance.bytes) throw new Error("API_ARCHIVE_CHANGED");
        await options.afterModule?.(moduleKey); continue;
      }
      if (!entry?.exportIntentAt) {
        if (jackyunCaptureDate(new Date().toISOString(), options) !== options.runDate) throw new Error("API_CAPTURE_DATE_CHANGED");
        const preflightStartedAt = new Date().toISOString();
        const prepared = await prepareApiExport(http, templates, scope, moduleKey, options.runDate, options.asOfDate, options.salesStartDate, options);
        const validationData = { ...prepared.data }; delete validationData.isSyn;
        const validation = await http.request<{ data: unknown; noPrivilegeItem: unknown; desensitizationItem: unknown }>("validateExport", validationData, prepared.moduleCode);
        if (validation.data !== null || validation.noPrivilegeItem !== null || validation.desensitizationItem !== null) throw new Error("API_EXPORT_VALIDATION_CHANGED");
        const baseline = await readDirectTasks(http, moduleKey);
        const serverClock = http.serverClock;
        // Reject a drifted local clock before writing anything. This failure is
        // purely local and needs an operator to fix the clock, so it must leave
        // no run directory or controller behind: those artifacts would otherwise
        // read as a possibly-submitted export and block every recovery route.
        assertApiServerClock(serverClock);
        entry = { status: "prepared", serverClock, preflightStartedAt, queryIntentAt: prepared.queryIntentAt, queryCompletedAt: prepared.queryCompletedAt, sourceRows: prepared.sourceRows,
          payloadSha256: prepared.payloadSha256, querySha256: prepared.querySha256, permissionSha256: scope.permissionSha256, templateSha256, baselineIds: baseline.records.map(row => row.taskId) };
        state.modules[moduleKey] = entry;
        await mkdir(runDirectory, { recursive: true });
        await persist(statePath, state);
        if (jackyunCaptureDate(new Date().toISOString(), options) !== options.runDate) throw new Error("API_CAPTURE_DATE_CHANGED");
        // Validate the server clock before recording any submit intent. A clock
        // failure means no POST was sent, so it must not leave submit_intent or
        // exportIntentAt behind: those mark a possibly-submitted export and would
        // block every zero-effect recovery route for an entirely local failure.
        const exportIntentAt = new Date().toISOString();
        apiTaskWindowStart(entry.serverClock, exportIntentAt);
        entry.status = "submit_intent"; entry.exportIntentAt = exportIntentAt;
        await persist(statePath, state);
        // Never replay this POST, including after an uncertain response/process restart.
        await http.request("submitExport", prepared.data, prepared.moduleCode);
        entry.status = "submitted";
        await persist(statePath, state);
      }
      const taskWindowStartAt = apiTaskWindowStart(entry.serverClock, entry.exportIntentAt!);
      // Absorb a slow platform export queue inside this request: up to twelve
      // minutes per module, never past the whole-request cut-off above.
      const deadline = Math.min(Date.now() + (deps.taskTimeoutMs ?? 720000), requestTaskDeadline);
      let selected: ReturnType<typeof selectNewWebSessionTask>["result"] = null;
      while (Date.now() < deadline) {
        options.signal?.throwIfAborted();
        const snapshot = await readDirectTasks(http, moduleKey, taskWindowStartAt);
        const resumed = options.resumeTaskBinding?.module === moduleKey ? options.resumeTaskBinding : undefined;
        const task = selectNewWebSessionTask(snapshot, { module: moduleKey, sourceRows: entry.sourceRows, exportIntentAt: taskWindowStartAt,
          observedAt: apiTaskWindowObserved(entry.serverClock, new Date().toISOString()), allowedHosts,
          baselineIds: entry.baselineIds, pendingTaskId: entry.pendingTaskId ?? resumed?.taskId,
          binding: state.version === 2 && entry.attachmentObjectSha256 ? undefined : entry.binding ?? resumed });
        if (task.taskId && !entry.pendingTaskId) { entry.pendingTaskId = task.taskId; await persist(statePath, state); }
        if (task.result) {
          if (state.version === 2) {
            const object = new URL(task.result.url), objectSha = apiSha(object.origin + object.pathname);
            if (entry.attachmentObjectSha256 && entry.attachmentObjectSha256 !== objectSha
              || entry.binding && ["taskId", "label", "createdAt", "module", "sourceRows"].some(key => entry.binding![key as keyof JackyunExportTaskBinding] !== task.result!.binding[key as keyof JackyunExportTaskBinding])) {
              throw new Error("JACKYUN_ATTACHMENT_CHANGED_MANUAL_ACTION：原任务附件对象或身份变化，禁止拼入原校验集合。");
            }
            if (entry.binding && entry.binding.sourceUrlHash !== task.result.binding.sourceUrlHash) {
              const history = entry.refreshedBindings ?? [];
              if (history.length >= 8) throw new Error("原附件链接刷新预算已用尽，需要人工核查。");
              entry.refreshedBindings = [...history, entry.binding];
            }
            entry.attachmentObjectSha256 = objectSha;
            entry.readyObservedAt ??= new Date().toISOString();
          }
          selected = task.result; break;
        }
        await new Promise(resolve => setTimeout(resolve, deps.pollIntervalMs ?? 1500));
      }
      if (!selected) throw new Error("API_ORIGINAL_EXPORT_TASK_PENDING");
      entry.binding = selected.binding; await persist(statePath, state);
      const downloaded = await downloadSignedOssExport({ url: selected.url, downloadDirectory: options.downloadDirectory, runId: options.runId, module: moduleKey,
        policyVersion: jackyunExportFirstPolicyVersion, exportIntentAt: entry.exportIntentAt!, allowedHosts, timeoutMs: 300000, assertOwned }, deps.download).catch(error => {
          // One cross-execution recovery is supported only for the first bound
          // inventory task. Other phases retain their existing operator path.
          if (error instanceof JackyunDownloadFailure && error.retryable && moduleKey === "inventory"
            && !options.resumeTaskBinding && Object.keys(state.modules).length === 1) {
            throw new Error(boundDownloadResumeMessage(error));
          }
          throw error;
        });
      entry.filePath = downloaded.filePath; entry.provenance = downloaded.provenance;
      const snapshotEvidence: JackyunCurrentSnapshotEvidence | undefined = moduleKey === "inventory" || moduleKey === "inventory_age" ? {
        ...jackyunDateContext(options), version: 1, module: moduleKey, runId: options.runId, source: "current_query", targetDate: options.runDate, queryIntentAt: entry.queryIntentAt,
        queryRefreshSource: "module_network_request", queryRefreshCompletedAt: entry.queryCompletedAt, tableStableAt: entry.queryCompletedAt,
      } : undefined;
      const fieldChecks = moduleKey === "sales" ? [{ field: "统计时间类型", value: "发货时间", verifiedAt: entry.queryCompletedAt }, { field: "日期区间", value: `${salesPeriod.startDate} 00:00:00 至 ${options.asOfDate} 23:59:59`, verifiedAt: entry.queryCompletedAt }]
        : moduleKey === "products" ? [{ field: "模式", value: "规格模式(SKU)", verifiedAt: entry.queryCompletedAt }] : [];
      const handoff: BrowserHandoff = {
        ...jackyunDateContext(options), schemaVersion: 2, runId: options.runId, module: moduleKey, policyVersion: jackyunExportFirstPolicyVersion, filePath: downloaded.filePath,
        // Compatibility names in the existing importer envelope: no DOM navigation/table events are claimed.
        navigationIntentAt: entry.preflightStartedAt, queryIntentAt: entry.queryIntentAt, tableStableAt: entry.queryCompletedAt,
        exportIntentAt: entry.exportIntentAt!, downloadEventAt: downloaded.provenance.completedAt, expectedSourceRows: entry.sourceRows,
        downloadProvenance: downloaded.provenance, snapshotEvidence, fieldChecks,
        evidence: { controller: "authenticated_http_api", exportTransport: jackyunApiTransport, taskQuerySource: "direct_http_api", directPayloadSha256: entry.payloadSha256,
          apiPreflightStartedAt: entry.preflightStartedAt, apiQueryCompletedAt: entry.queryCompletedAt, apiQuerySha256: entry.querySha256,
          serverClock: entry.serverClock, permissionSha256: entry.permissionSha256, templateSha256, sourceUrlHash: downloaded.provenance.sourceUrlHash, exportTaskBinding: selected.binding },
      };
      await assertOwned();
      await mkdir(eventDirectory, { recursive: true }); await persist(eventPath, handoff);
      entry.handoffSha256 = apiSha(await readFile(eventPath, "utf8")); entry.status = "handed_off"; await persist(statePath, state);
      await options.afterModule?.(moduleKey);
      console.log(JSON.stringify({ module: moduleKey, status: "handed_off", rows: entry.sourceRows, elapsedMs: Date.now() - Date.parse(entry.preflightStartedAt) }));
    }
    return { status: "exported" as const, runId: options.runId, transport: jackyunApiTransport, statePath };
  };
  return deps.http && deps.tenantId ? execute(deps.http, deps.tenantId) : withJackyunApiSession(execute);
}

