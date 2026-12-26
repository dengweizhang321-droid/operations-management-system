import { mkdir, readFile, readdir } from "node:fs/promises";
import path from "node:path";

import { closeChromeBrowser, listChromeTargets, readChromeUserAgent } from "../../lib/jackyun/cdp-client";
import { writeJsonAtomic } from "../../lib/jackyun/json-file";
import type { TmallStore } from "../../lib/netshop/tmall-store-registry";
import { observeTmallSession, readTmallSessionState, readTmallWindowSessionDigest } from "../tmall-session-state";
import { hasChromeWindow, tmallLoginWindowOpenCode } from "../tmall-login-window";

/** After a Tmall task stops at a login that a person has to clear, opens that
 * store's own browser window and, once the person is signed in, closes it and
 * puts the task back in the queue. The window is never driven: only the
 * addresses of its tabs are read. Worker threads leave a request file; the
 * helper's main thread owns the window. */
type Request = {
  version: 1; storeKey: string; planDate: string;
  /** Null for a failed early renewal: there is no task to continue. */
  logicalRunId: string | null;
  /** The seller login can be recognised by address; Alimama's cannot, so there the closed window is the signal. */
  surface: "seller" | "alimama";
  phase: "requested" | "open" | "done";
  requestedAt: string; openedAt?: string; signedInTicks?: number;
  /** Consecutive passes that found Chrome running without any page. */
  emptyTicks?: number;
  /** Opened by a person, not by this module: never closed while it has pages. */
  foreign?: true;
  /** Automatic continuations already used by this task. */
  resumes: number;
  /** Early renewal only: the login to be replaced. It still opens every seller
   * page, so only a different one shows that the person signed in. */
  previousSession?: string;
};

/** Codes a person clears by signing in. A locked or wrong-store login is not among them. */
const assistedCodes = new Set(["MANUAL_ACTION_CHALLENGE", "MANUAL_ACTION_LOGIN_PENDING", "MANUAL_ACTION_SESSION_ABSENT", "MANUAL_ACTION_CREDENTIAL"]);
export const tmallSessionRenewalFailedCode = "TMALL_SESSION_RENEWAL_FAILED";
export const maxAutomaticResumes = 2;
const settleMs = 15_000;
const launchPatienceMs = 5 * 60_000;
/** An open window blocks the store's hourly backfill, and a renewal is not urgent: it is offered again tomorrow. */
const renewalPatienceMs = 45 * 60_000;

const directory = (root: string) => path.join(root, ".runtime", "tmall-login-assist");
function requestFile(root: string, storeKey: string) {
  if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(storeKey)) throw new Error("天猫店铺键无效");
  return path.join(directory(root), `${storeKey}.json`);
}
async function read(file: string): Promise<Request | null> {
  try {
    const value = JSON.parse(await readFile(file, "utf8")) as Request;
    return value?.version === 1 && typeof value.storeKey === "string" && typeof value.phase === "string" ? value : null;
  } catch { return null; }
}

/** Whether a sign-in window is waiting to open or still open for one of these stores. */
export async function hasOpenTmallLoginRequest(root: string, storeKeys: readonly string[]) {
  for (const storeKey of storeKeys) {
    const request = await read(requestFile(root, storeKey));
    if (request?.phase === "requested" || request?.phase === "open") return true;
  }
  return false;
}

export async function requestTmallLoginAssist(root: string, input: {
  storeKey: string; planDate: string; logicalRunId: string | null; surface: Request["surface"]; now?: Date;
}) {
  const file = requestFile(root, input.storeKey), previous = await read(file);
  const previousSession = input.logicalRunId ? undefined : (await readTmallSessionState(root, input.storeKey))?.session;
  const resumes = input.logicalRunId && previous?.logicalRunId === input.logicalRunId ? previous.resumes : 0;
  await mkdir(directory(root), { recursive: true });
  await writeJsonAtomic(file, { version: 1, storeKey: input.storeKey, planDate: input.planDate, logicalRunId: input.logicalRunId,
    surface: input.surface, phase: "requested", requestedAt: (input.now ?? new Date()).toISOString(), resumes,
    ...(previousSession ? { previousSession } : {}) } satisfies Request);
}

/** A task met a window that is still open: that window now continues the task.
 * The purpose of one a person opened is unknown, so there closing it is the
 * signal, as with Alimama. */
async function continueAfterOpenWindow(root: string, input: { storeKey: string; planDate: string; logicalRunId: string }) {
  const file = requestFile(root, input.storeKey), previous = await read(file), now = new Date().toISOString();
  const open: Request = previous && previous.phase !== "done" ? previous
    : { version: 1, storeKey: input.storeKey, planDate: input.planDate, logicalRunId: null, surface: "alimama", phase: "open", requestedAt: now, openedAt: now, resumes: 0, foreign: true };
  if (open.logicalRunId && open.logicalRunId !== input.logicalRunId && open.planDate === input.planDate) return; // An earlier task of today already waits for it.
  await mkdir(directory(root), { recursive: true });
  await writeJsonAtomic(file, { ...open, planDate: input.planDate, logicalRunId: input.logicalRunId,
    resumes: previous?.logicalRunId === input.logicalRunId ? previous.resumes : 0 } satisfies Request);
}

type ReportedEvent = { kind: string; source?: string; status?: string; outcome?: string; errorClass?: string };
/** Leaves a request once the backend has accepted a needs_human final that a sign-in can clear. */
export function withTmallLoginAssist<Event extends ReportedEvent>(
  root: string, task: { accountKey: string; planDate: string; logicalRunId: string }, report: (event: Event) => Promise<void>,
): (event: Event) => Promise<void> {
  const failed = new Set<string>();
  return async event => {
    await report(event);
    if (event.kind === "source" && event.source && event.status === "failed") failed.add(event.source);
    if (event.kind === "final" && event.outcome === "needs_human" && event.errorClass === tmallLoginWindowOpenCode) {
      await continueAfterOpenWindow(root, { storeKey: task.accountKey, planDate: task.planDate, logicalRunId: task.logicalRunId }).catch(() => undefined);
      return;
    }
    if (event.kind !== "final" || event.outcome !== "needs_human" || !assistedCodes.has(event.errorClass ?? "")) return;
    await requestTmallLoginAssist(root, { storeKey: task.accountKey, planDate: task.planDate, logicalRunId: task.logicalRunId,
      // Product data needs the seller login; promotion alone failing means Alimama asked for its own.
      surface: failed.has("promotion_daily") && !failed.has("product_daily") ? "alimama" : "seller" }).catch(() => undefined);
  };
}

type AssistDependencies = {
  root: string; stores: readonly TmallStore[];
  /** `signIn` shows the sign-in form even while the current login is valid. */
  openWindow: (store: TmallStore, signIn: boolean) => Promise<unknown>;
  requeue: (logicalRunId: string) => Promise<"queued" | "refused">;
  /** The store's task thread has not finished its own cleanup yet. */
  taskRunning?: (storeKey: string) => boolean;
  log?: (message: string) => void; now?: () => Date;
  listTargets?: (port: number) => Promise<Array<{ type?: string; url?: string }>>;
  userAgent?: (port: number) => Promise<string>; closeWindow?: (port: number) => Promise<unknown>;
  readSession?: (port: number) => Promise<string | null>;
};

const beijing = (date: Date) => new Date(date.getTime() + 8 * 3_600_000).toISOString();
const inSeller = (url = "") => { try { return new URL(url).hostname === "myseller.taobao.com"; } catch { return false; } };

async function advance(request: Request, store: TmallStore, deps: AssistDependencies): Promise<Request> {
  const now = deps.now?.() ?? new Date(), port = store.browser.debugPort;
  const targets = await (deps.listTargets ?? listChromeTargets)(port).catch(() => null);
  const close = () => (deps.closeWindow ?? closeChromeBrowser)(port);
  const agent = () => (deps.userAgent ?? readChromeUserAgent)(port).catch(() => null);
  const empty = targets !== null && !hasChromeWindow(targets);
  const finish = async (why: string, resume: boolean): Promise<Request> => {
    deps.log?.(`[autoimport] tmall login window done store=${store.storeKey} result=${why}`);
    if (!resume || !request.logicalRunId) return { ...request, phase: "done" };
    // Counted before the call, so a lost answer can never loop.
    const result = await deps.requeue(request.logicalRunId);
    deps.log?.(`[autoimport] tmall task continued after sign-in store=${store.storeKey} logicalRunId=${request.logicalRunId} result=${result}`);
    return { ...request, phase: "done", resumes: request.resumes + 1 };
  };
  // Tomorrow's run needs the browser, and the queue stops at 23:00.
  const expired = beijing(now).slice(0, 10) !== request.planDate || beijing(now).slice(11, 16) >= "22:45";

  if (request.phase === "requested") {
    if (expired) return finish("expired", false);
    // The thread that asked for the window still closes its own browser; a window opened before that would be in its way.
    if (deps.taskRunning?.(store.storeKey)) return request;
    if (targets) {
      // Still the task's own headless browser closing, or a window the person opened already.
      if (/HeadlessChrome/i.test(await agent() ?? "HeadlessChrome")) {
        return now.getTime() - Date.parse(request.requestedAt) > launchPatienceMs ? finish("browser_busy", false) : request;
      }
      // Chrome left over without a window would keep the new one from opening.
      if (empty) {
        if (!request.emptyTicks) return { ...request, emptyTicks: 1 };
        await close();
        await deps.openWindow(store, !!request.previousSession);
      }
    } else await deps.openWindow(store, !!request.previousSession);
    deps.log?.(`[autoimport] tmall login window opened store=${store.storeKey} surface=${request.surface}`);
    return { ...request, phase: "open", openedAt: now.toISOString(), signedInTicks: 0, emptyTicks: 0 };
  }

  // Closed by the person. Having seen the login, or with Alimama, that means "done"; otherwise it means "not now".
  // A task that only met a renewal window had a valid login all along: it continues either way.
  const closedByPerson = () => finish("window_closed", (!!request.previousSession || request.surface === "alimama" || (request.signedInTicks ?? 0) > 0) && request.resumes < maxAutomaticResumes);
  if (!targets) return closedByPerson();
  const userAgent = await agent();
  if (userAgent === null) return request; // Starting or quitting; the next pass knows.
  // The window is gone and the task, queued again by hand, already runs its own browser.
  if (/HeadlessChrome/i.test(userAgent)) return finish("task_running", false);
  if (expired) { if (!request.foreign || empty) await close(); return finish("expired", false); }
  const settling = now.getTime() - Date.parse(request.openedAt ?? request.requestedAt) < settleMs;
  if (empty) {
    // Chrome outlives its last window on macOS. Twice in a row and not while starting, then it is closed properly.
    if (settling || !request.emptyTicks) return request.emptyTicks ? request : { ...request, emptyTicks: 1 };
    await close();
    return closedByPerson();
  }
  if (request.emptyTicks) request = { ...request, emptyTicks: 0 };
  if (request.previousSession && now.getTime() - Date.parse(request.openedAt ?? request.requestedAt) >= renewalPatienceMs) {
    await close();
    return finish("not_renewed", request.resumes < maxAutomaticResumes);
  }
  if (request.surface === "alimama" || settling) return request;
  const session = request.previousSession ? await (deps.readSession ?? readTmallWindowSessionDigest)(port).catch(() => null) : null;
  if (request.previousSession && (!session || session === request.previousSession)) return request;
  // A seller page is also shown for a moment before the jump to the login page, hence two ticks in a row.
  const signedInTicks = targets.some(target => target.type === "page" && inSeller(target.url)) ? (request.signedInTicks ?? 0) + 1 : 0;
  if (signedInTicks < 2) return signedInTicks === (request.signedInTicks ?? 0) ? request : { ...request, signedInTicks };
  await close();
  if (session) await observeTmallSession(deps.root, store.storeKey, session, true, now);
  return finish(session ? "renewed" : "signed_in", request.resumes < maxAutomaticResumes);
}

/** One pass over all open requests; every failure is logged and left for the next pass or the manual button. */
export function createTmallLoginAssistTick(deps: AssistDependencies) {
  let running = false;
  return async () => {
    if (running) return;
    running = true;
    try {
      const names = await readdir(directory(deps.root)).catch(() => [] as string[]);
      for (const name of names.filter(item => item.endsWith(".json"))) {
        const store = deps.stores.find(item => `${item.storeKey}.json` === name);
        const file = path.join(directory(deps.root), name), request = store ? await read(file) : null;
        if (!store || !request || request.phase === "done") continue;
        try {
          const next = await advance(request, store, deps);
          if (next !== request) await writeJsonAtomic(file, next);
        } catch (error) {
          deps.log?.(`[autoimport] tmall login window failed store=${store.storeKey}: ${error instanceof Error ? error.name : "unknown"}`);
          await writeJsonAtomic(file, { ...request, phase: "done" } satisfies Request).catch(() => undefined);
        }
      }
    } finally { running = false; }
  };
}

export async function requeueAutoimportTask(baseUrl: string, logicalRunId: string, request: typeof fetch = fetch): Promise<"queued" | "refused"> {
  const response = await request(`${baseUrl}/api/workflow/autoimport/requeue`, {
    method: "POST", redirect: "manual", signal: AbortSignal.timeout(15_000),
    headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl }, body: JSON.stringify({ logicalRunId }),
  });
  return response.ok ? "queued" : "refused"; // Refused mostly means the person already pressed the button.
}
