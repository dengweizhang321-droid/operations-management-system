import { randomBytes } from "node:crypto";
import { createServer, request as httpRequest, type IncomingHttpHeaders, type IncomingMessage, type ServerResponse } from "node:http";
import { isMainThread, parentPort, Worker, workerData } from "node:worker_threads";
import { automationDrainProtocol, readAutomationDrain } from "./automation-drain";
import { readN8nRetryContext, readN8nFailureStreak, readN8nJackyunRecoveryEntry, readJackyunFailedStoppedAt, readAcceptedJackyunDispatch, n8nJackyunRequiresRecoveryHeader } from "../lib/jackyun/n8n-preflight-evidence";
import { reserveRetryDispatch } from "../lib/jackyun/retry-dispatch-reservation";
import { reserveJackyunFailureRetry } from "../lib/jackyun/retry-budget";
import { readJackyunRecoveryTarget, dispatchHumanJackyunRetry } from "../lib/jackyun/human-retry";
import { assertNoFreshRestart } from "../lib/jackyun/fresh-restart";
import { assertNoOperatorClosure } from "../lib/jackyun/operator-close-fence";
import { assertJackyunCloseAdmission } from "../lib/jackyun/operator-close-admission";
import { closeJackyunExecution, readJackyunCloseTarget, type CloseSlotCoordinator } from "../lib/jackyun/operator-close";
import { admitPiBusinessN8nNode } from "./pi-business-n8n-gate";

export const isolatedHelperProtocol = "tmall-store-isolation-v1";
export const isolatedHelperTokenHeader = "x-teruisi-helper-slot-token";
// Matches the Jackyun task wait budget (config taskWaitMinutes, max 360 minutes).
const waitReleaseLifetimeMs = 360 * 60_000;
const storeHeader = "x-teruisi-tmall-store-key";
const executionHeader = "x-teruisi-n8n-execution-id";
const workflowHeader = "x-teruisi-workflow-key";
const tmallRoutes = new Set(["/plan", "/plan-backfill", "/plan-seven-day-backfill-v1", "/next-day", "/fetch", "/import", "/promotion", "/promotion-direct-v1", "/product-master", "/product-master-direct-v1", "/tmall/autoimport-run"]);
const legacyPrefixes = ["/jd/", "/jd-market/", "/jd-promotion/", "/jd-promotion-cut-meat/", "/jd-logistics/", "/jd-products/", "/tmall-warehouse/", "/jackyun/"];
export type SlotIdentity = { key: string; storeKey: string | null; workflow: string; executionId: string; scheduledAt?: string;
  // True only for a slot opened through `runInternalTask` (the backend task-queue
  // scheduler, never a real n8n execution through the HTTP front door -- see
  // `isolatedRequestIdentity`, which never sets this). Used only to narrow the
  // legacy/Tmall mutual exclusion below for two task-queue slots running side by
  // side (方案.md tmall-daily-task-queue-20261205 §3 item 4); every n8n-origin
  // slot keeps the exact original exclusion regardless of this flag.
  taskQueue?: boolean };
/** Type of `serveIsolatedHelper`'s returned `runInternalTask` (see there for the
 * full admission contract). Exported so a main-thread caller outside this module
 * (the autoimport scheduler) can type its own dependency on it without importing
 * the whole `serveIsolatedHelper` return shape.
 *
 * `options.slot` selects which pool slot the task runs under: omitted (or
 * `{ workflow: "jd" }`-shaped, any non-"tmall" workflow) keeps the original
 * behaviour -- every jd_* autoimport chain shares the one `legacy` slot,
 * exactly as before this field existed. `{ workflow: "tmall", storeKey }`
 * (used by the Tmall daily task-queue runner) instead runs under that
 * store's own slot, keyed and reported the same way a real n8n Tmall
 * execution's slot already is (`storeKey` shows up in `/health`'s
 * `storeExecutions`, same as the admin helper's own closure-probe tooling
 * already reads for the n8n path). `options.timeoutMs` overrides the
 * hung-runner guard below (default unchanged: 40 minutes, matching jd's
 * existing callers). */
export type RunInternalTask = (
  identity: Omit<SlotIdentity, "key" | "storeKey" | "taskQueue">, route: string, headers: Record<string, string>,
  options?: { slot?: { workflow: "tmall"; storeKey: string }; timeoutMs?: number },
) => Promise<{ status: "granted"; response: { status: number; body: unknown } } | { status: "waiting" | "rejected"; reason?: string }>;
export type HelperSlot = { port: number; token: string; stop: () => Promise<unknown> };
export type SlotRecord = SlotIdentity & { status: "starting" | "running" | "closing" | "quarantined"; stage: string; ready: Promise<HelperSlot>;
  instanceId: string; exited: boolean; inFlight: number;
  // True once any business route (not /coordination/claim) was forwarded to this slot.
  businessForwarded: boolean };

const diagnosticPhases = new Set([
  "master_start", "master_audit_saved", "master_authentication", "master_browser_connect",
  "master_browser_connected", "master_template_capture", "master_template_navigation",
  "master_template_identity", "master_template_wait", "master_list_read", "master_list_ready",
]);

// Breadcrumbs contain fixed labels only; never page text, URLs or request data.
export function reportIsolatedHelperPhase(phase: string) {
  if (!isMainThread && workerData?.protocol === isolatedHelperProtocol && diagnosticPhases.has(phase)) {
    parentPort?.postMessage({ type: "diagnostic_phase", phase });
  }
}

export function isolatedHelperErrorDiagnostic(error: unknown) {
  const value = error instanceof Error ? error : new Error();
  const code = (value as NodeJS.ErrnoException).code;
  const category = code === "ERR_WORKER_OUT_OF_MEMORY" ? "worker_out_of_memory"
    : code === "ERR_ASSERTION" ? "assertion"
      : /^Duplicate target /.test(value.message) ? "duplicate_browser_target"
        : /Target page, context or browser has been closed/.test(value.message) ? "browser_target_closed"
          : /Protocol error/.test(value.message) ? "browser_protocol_error" : "other";
  const knownNames = ["Error", "TypeError", "ReferenceError", "RangeError", "SyntaxError", "AssertionError", "TimeoutError"];
  // Keep only source locations. Error text, function names, URL paths and any
  // arbitrary Error fields may contain credentials or platform identifiers.
  const frames = (value.stack ?? "").split("\n").slice(1, 25).flatMap(line => {
    const match = /^\s+at (?:[^\n]* \()?[^\n]*[\\/](tmall-workflow-helper\.mjs|coreBundle\.js|tmall-isolated-helper\.ts|tmall-direct-product-master-export\.ts):(\d{1,8}):(\d{1,8})\)?$/.exec(line);
    return match ? [{ file: match[1], line: Number(match[2]), column: Number(match[3]) }] : [];
  }).slice(0, 8);
  return { name: knownNames.includes(value.name) ? value.name : "Error", category, frames };
}

export type HelperThreadDiagnostic = {
  event: "helper_thread_error" | "helper_thread_unclean_exit";
  workflow: string; storeKey: string | null; executionId: string;
  phase: string; ready: boolean; exitCode?: number;
  error?: ReturnType<typeof isolatedHelperErrorDiagnostic>;
};

// Fixed labels only: no token, URL, header or credential ever enters this record.
export type HelperClaimDiagnostic = {
  event: "helper_claim_rejected" | "helper_idle_release_not_retired" | "helper_wait_release_resumable";
  workflow: string; storeKey: string | null; executionId: string; reason: string;
};

function scalar(headers: IncomingHttpHeaders, key: string) {
  const value = headers[key];
  return typeof value === "string" ? value : null;
}
export function isolatedRequestIdentity(route: string, headers: IncomingHttpHeaders): SlotIdentity | null {
  const executionId = scalar(headers, executionHeader);
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return null;
  const workflow = route === "/coordination/claim" ? scalar(headers, workflowHeader)
    : tmallRoutes.has(route) ? "tmall"
      : route.startsWith("/tmall-warehouse/") ? "tmall-warehouse"
      : route.startsWith("/jd-market/") ? "jd-market"
        : route.startsWith("/jd-logistics/") ? "jd-logistics"
        : route.startsWith("/jd-products/") ? "jd-products"
        : route.startsWith("/jd-promotion/") || route.startsWith("/jd-promotion-cut-meat/") ? "jd-promotion"
          : route.startsWith("/jd/") ? "jd" : route.startsWith("/jackyun/") ? "jackyun" : null;
  if (!workflow || !["tmall", "jd", "jd-market", "jd-promotion", "jd-logistics", "jd-products", "tmall-warehouse", "jackyun"].includes(workflow)) return null;
  if (route !== "/coordination/claim" && !tmallRoutes.has(route) && !legacyPrefixes.some(prefix => route.startsWith(prefix))) return null;
  const storeKey = workflow === "tmall" ? scalar(headers, storeHeader) : null;
  const scheduledAt = scalar(headers, "x-teruisi-scheduled-at");
  if (scheduledAt !== null && (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(scheduledAt)
    || !Number.isFinite(Date.parse(scheduledAt)) || new Date(scheduledAt).toISOString() !== scheduledAt)) return null;
  if (workflow === "tmall" && (!storeKey || !/^tmall-[a-z0-9-]+$/.test(storeKey))) return null;
  return { key: storeKey ?? "legacy", storeKey, workflow, executionId, ...(scheduledAt ? { scheduledAt } : {}) };
}

// One independently terminable JS runtime per Tmall store. A simple Map of
// plans in the original runtime is insufficient: its browser module has globals.
export class IsolatedHelperSlots {
  readonly slots = new Map<string, SlotRecord>();
  private readonly retired = new Set<string>();
  // Jackyun executions whose slot closed cleanly right after replying with a
  // durable recovery wait. The same n8n execution resumes after its Wait node;
  // the persisted plan/controller, not this map, prevents any export replay.
  private readonly waitReleased = new Map<string, { workflow: string; key: string; scheduledAt?: string; at: number }>();
  private closeReservation: string | null = null;
  constructor(private readonly allowedStores: ReadonlySet<string>, private readonly spawn: (
    identity: SlotIdentity, finish: (clean: boolean, waitRelease?: boolean) => void,
  ) => Promise<HelperSlot>, private readonly draining: () => boolean = () => false,
  private readonly report: (diagnostic: HelperClaimDiagnostic) => void = () => undefined,
  private readonly now: () => number = Date.now) {}

  private diagnose(event: HelperClaimDiagnostic["event"], identity: SlotIdentity, reason: string) {
    try {
      this.report({ event, workflow: identity.workflow, storeKey: identity.storeKey, executionId: identity.executionId, reason });
    } catch { /* Logging cannot change claim or release decisions. */ }
  }

  claim(identity: SlotIdentity): { status: "granted" | "waiting" | "rejected"; reason?: string; slot?: SlotRecord } {
    const decision = this.decide(identity);
    if (decision.status === "rejected") this.diagnose("helper_claim_rejected", identity, decision.reason ?? "unknown");
    return decision;
  }

  private decide(identity: SlotIdentity): { status: "granted" | "waiting" | "rejected"; reason?: string; slot?: SlotRecord } {
    if (this.closeReservation) return { status: "waiting", reason: "operator_close_in_progress" };
    if (identity.storeKey && !this.allowedStores.has(identity.storeKey)) return { status: "rejected", reason: "tmall_store_not_enabled_or_registered" };
    const active = this.slots.get(identity.key);
    if (active?.executionId === identity.executionId && active.scheduledAt !== identity.scheduledAt) return { status: "rejected", reason: "execution_plan_anchor_changed_manual_action" };
    if (active?.status === "quarantined") return { status: "rejected", reason: "helper_slot_cleanup_requires_manual_action" };
    if (this.retired.has(identity.executionId)) return { status: "rejected", reason: "execution_already_finished" };
    const released = this.waitReleased.get(identity.executionId);
    if (released) {
      // Bounded by the Jackyun task wait budget (360 minutes); older entries retire.
      if (this.now() - released.at > waitReleaseLifetimeMs) {
        this.waitReleased.delete(identity.executionId); this.retired.add(identity.executionId);
        return { status: "rejected", reason: "execution_already_finished" };
      }
      if (released.workflow !== identity.workflow || released.key !== identity.key || released.scheduledAt !== identity.scheduledAt) {
        return { status: "rejected", reason: "execution_plan_anchor_changed_manual_action" };
      }
    }
    for (const slot of this.slots.values()) {
      if (slot.executionId === identity.executionId && (slot.key !== identity.key || slot.workflow !== identity.workflow)) {
        return { status: "rejected", reason: "execution_store_context_mismatch" };
      }
    }
    if (active) return active.executionId === identity.executionId && active.workflow === identity.workflow && active.status !== "closing"
      ? { status: "granted", slot: active } : { status: "waiting", reason: "store_execution_active" };
    // Synchronous gate read and reservation: the controller observes /health
    // only after publishing the gate. Existing owners retain their whole chain.
    if (this.draining()) return identity.scheduledAt
      ? { status: "waiting", reason: "maintenance_wait" }
      : { status: "rejected", reason: "maintenance_requires_plan_anchor_manual_action" };
    // Preserve existing non-Tmall mutual exclusion for every n8n-origin slot
    // (legacy jd/jackyun workflows vs. Tmall n8n workflows). This change does
    // not relax that: it only additionally allows a task-queue-origin legacy
    // slot (a backend jd_* task, see runInternalTask below) and a
    // task-queue-origin Tmall store slot (reserved for the batch-2 Tmall
    // runner) to run side by side, since those two are a different resource
    // pair (two independent Chromium profiles) from the historical n8n
    // jackyun/jd <-> Tmall exclusion this check otherwise still enforces
    // (方案.md tmall-daily-task-queue-20261205 §3 item 4: "仅当...任务表来源...
    // 才允许同时存在，不要放宽 n8n 来源的互斥"). At this point `active` above is
    // already known falsy, so "a legacy slot exists" is exactly `this.slots.
    // has("legacy")` and "any slot exists" is exactly `this.slots.size > 0`,
    // same as the original unconditional checks -- the carve-out below only
    // ever skips a slot that is both task-queue-origin itself and paired
    // with a task-queue-origin `identity`; any n8n-origin slot on either
    // side still blocks exactly as before.
    const others = identity.key === "legacy" ? [...this.slots.values()] : (this.slots.has("legacy") ? [this.slots.get("legacy")!] : []);
    if (others.some(other => !(identity.taskQueue && other.taskQueue))) {
      return { status: "waiting", reason: "legacy_workflow_active" };
    }
    // Refuse new work rather than discard replay protection after a very long
    // service lifetime. A controlled idle restart can reset this bounded cache.
    if (this.retired.size + this.waitReleased.size >= 4096) return { status: "rejected", reason: "helper_replay_capacity_requires_manual_action" };
    const slot = { ...identity, status: "starting", stage: "ready", instanceId: randomBytes(24).toString("hex"), exited: false, inFlight: 0, businessForwarded: false } as SlotRecord;
    this.slots.set(identity.key, slot); // synchronous reservation, before awaits
    this.waitReleased.delete(identity.executionId); // single use: the new slot owns the execution again
    slot.ready = Promise.resolve().then(() => this.spawn(identity, (clean, waitRelease) => {
      if (this.slots.get(identity.key) !== slot) return;
      slot.exited = true; // finish is emitted only by the actual Worker.exit.
      if (!clean) { this.retired.add(identity.executionId); slot.status = "quarantined"; slot.stage = "failed"; return; }
      this.slots.delete(identity.key);
      if (slot.businessForwarded && waitRelease === true && identity.workflow === "jackyun") {
        // The last reply was a durable recovery wait: n8n resumes this same
        // execution after its Wait node, so keep it resumable instead of retired.
        this.waitReleased.set(identity.executionId, { workflow: identity.workflow, key: identity.key,
          ...(identity.scheduledAt ? { scheduledAt: identity.scheduledAt } : {}), at: this.now() });
        this.diagnose("helper_wait_release_resumable", identity, "recovery_wait_release");
        return;
      }
      // A slot that only ever saw /coordination/claim ran nothing: its idle
      // reaper closed it while n8n waited out a slow claim. Retiring the
      // execution would turn the same-execution re-claim into a manual-action 409.
      if (slot.businessForwarded) this.retired.add(identity.executionId);
      else this.diagnose("helper_idle_release_not_retired", identity, "claim_only_idle_release");
    })).then(child => {
      if (slot.status === "starting") slot.status = "running";
      return child;
    }).catch(error => {
      slot.status = "quarantined";
      slot.stage = "failed";
      throw error;
    });
    // A disconnecting HTTP client must not produce an unhandled rejection.
    void slot.ready.catch(() => undefined);
    return { status: "granted", slot };
  }

  lookup(identity: SlotIdentity) {
    const slot = this.slots.get(identity.key);
    return slot && slot.executionId === identity.executionId && slot.workflow === identity.workflow && slot.status === "running" ? slot : null;
  }
  // Business-route admission: lookup plus the synchronous mark that makes a later
  // clean exit retire the execution. Must run before any await in the caller.
  admitBusiness(identity: SlotIdentity) {
    const slot = this.lookup(identity);
    if (slot) slot.businessForwarded = true;
    return slot;
  }
  summary() {
    // taskQueue (additive field, 方案.md tmall-daily-task-queue-20261205 §3
    // item 3): lets a caller of /health (the autoimport scheduler) tell its
    // own task-queue-origin slot apart from a real n8n execution's slot --
    // e.g. the shared `legacy` slot being busy with a jackyun n8n workflow
    // (taskQueue=false/absent) still means "do not claim another jd_* task
    // this tick", but a legacy slot the scheduler itself put there
    // (taskQueue=true) is not a reason to abandon a *different* browserGroup's
    // claim. Always present (false, not omitted) so existing readers that
    // destructure every field keep seeing a stable shape.
    return [...this.slots.values()].map(({ storeKey, workflow, executionId, status, stage, taskQueue }) =>
      ({ storeKey, workflow, executionId, status, stage, taskQueue: taskQueue === true }));
  }
  operatorBusy() { return this.closeReservation !== null; }

  closeCoordinator(workflow = "jackyun"): CloseSlotCoordinator {
    const matching = (ids: string[]) => [...this.slots.values()].filter(slot => slot.workflow === workflow && ids.includes(slot.executionId));
    return {
      observe: ids => {
        const slots = matching(ids), other = [...this.slots.values()].some(slot => !slots.includes(slot));
        return { exited: slots.length === 1 && slots[0].exited && slots[0].inFlight === 0,
          blocked: other || slots.length > 1 || slots.some(slot => !slot.exited || slot.inFlight > 0) };
      },
      freeze: ids => {
        if (this.closeReservation) throw new Error("另一闭合正在协调，请刷新原请求。");
        const slots = matching(ids);
        if ([...this.slots.values()].some(slot => !slots.includes(slot)) || slots.length > 1 || slots.some(slot => !slot.exited || slot.inFlight > 0)) throw new Error("原任务执行资源仍在运行，暂不能闭合。");
        const token = randomBytes(24).toString("hex"); this.closeReservation = token;
        const slot = slots[0], previous = slot?.status;
        if (slot) slot.status = "closing";
        let completed = false;
        const assertExited = () => {
          if (this.closeReservation !== token || slot && (this.slots.get(slot.key) !== slot || !slot.exited || slot.inFlight !== 0 || slot.status !== "closing")) throw new Error("原执行单元退出见证已变化，暂不能闭合。");
        };
        return { assertExited, complete: () => { assertExited(); completed = true; if (slot) { this.retired.add(slot.executionId); this.slots.delete(slot.key); }
          // A closed execution must never resume from a recovery wait release.
          for (const id of ids) if (this.waitReleased.delete(id)) this.retired.add(id); },
          release: () => { if (this.closeReservation === token) { if (slot && !completed && this.slots.get(slot.key) === slot) slot.status = previous!; this.closeReservation = null; } } };
      },
    };
  }
}

export function spawnIsolatedHelper(
  entryFile: string, identity: SlotIdentity, finish: (clean: boolean, waitRelease?: boolean) => void,
  report: (diagnostic: HelperThreadDiagnostic) => void = diagnostic => {
    process.stderr.write(`${JSON.stringify(diagnostic)}\n`);
  },
): Promise<HelperSlot> {
  return new Promise((resolve, reject) => {
    const token = randomBytes(32).toString("hex");
    const worker = new Worker(entryFile, {
      workerData: { protocol: isolatedHelperProtocol, identity, token },
      stdout: true, stderr: true,
      ...(identity.storeKey ? { resourceLimits: { maxOldGenerationSizeMb: 512 } } : {}),
    });
    // Never forward task logs, URLs, credentials or workerData to n8n.
    worker.stdout?.resume(); worker.stderr?.resume();
    let ready = false;
    let clean = false;
    let waitRelease = false;
    let phase = "starting";
    let errorDiagnostic: ReturnType<typeof isolatedHelperErrorDiagnostic> | undefined;
    const diagnose = (event: HelperThreadDiagnostic["event"], exitCode?: number) => {
      try {
        report({ event, workflow: identity.workflow, storeKey: identity.storeKey,
          executionId: identity.executionId, phase, ready,
          ...(exitCode === undefined ? {} : { exitCode }),
          ...(errorDiagnostic ? { error: errorDiagnostic } : {}),
        });
      } catch { /* Logging cannot change quarantine, release or exit handling. */ }
    };
    const timer = setTimeout(() => {
      reject(new Error("helper_slot_start_timeout"));
      void worker.terminate();
    }, 30_000);
    worker.on("message", message => {
      if (message?.type === "ready" && !ready && Number.isInteger(message.port) && message.port > 0 && message.port <= 65535) {
        ready = true;
        phase = "ready";
        clearTimeout(timer);
        resolve({ port: message.port, token, stop: () => worker.terminate() });
      } else if (message?.type === "diagnostic_phase" && diagnosticPhases.has(message.phase)) {
        phase = message.phase;
      } else if (message?.type === "finished") {
        clean = message.clean === true;
        waitRelease = clean && message.waitRelease === true;
        // Abort late promises (including a timed-out promotion) before allowing
        // a replacement execution to own this store.
        void worker.terminate();
      }
    });
    worker.on("error", error => {
      errorDiagnostic = isolatedHelperErrorDiagnostic(error);
      diagnose("helper_thread_error");
      reject(new Error("helper_slot_worker_failed"));
    });
    worker.on("exit", code => {
      clearTimeout(timer);
      if (!clean) diagnose("helper_thread_unclean_exit", code);
      if (!ready) reject(new Error("helper_slot_start_failed"));
      finish(clean, waitRelease);
    });
  });
}

function reply(response: ServerResponse, status: number, payload: unknown, headers: Record<string, string> = {}) {
  if (response.destroyed || response.writableEnded) return;
  const body = JSON.stringify(payload);
  response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Content-Length": Buffer.byteLength(body), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", ...headers });
  response.end(body);
}

export async function forward(request: IncomingMessage, response: ServerResponse, record: SlotRecord) {
  record.inFlight += 1;
  try {
  const slot = await record.ready;
  if (record.status !== "running") throw new Error("helper_slot_not_running");
  await new Promise<void>((resolve, reject) => {
    const upstream = httpRequest({ hostname: "127.0.0.1", port: slot.port, path: request.url, method: "POST",
      headers: { ...request.headers, ...(record.scheduledAt ? { "x-teruisi-scheduled-at": record.scheduledAt } : {}), host: `127.0.0.1:${slot.port}`, connection: "close", [isolatedHelperTokenHeader]: slot.token },
    }, result => {
      const chunks: Buffer[] = [];
      let bytes = 0;
      result.on("data", (part: Buffer) => {
        bytes += part.length;
        if (bytes > 8 * 1024 * 1024) { result.destroy(new Error("helper_slot_response_too_large")); return; }
        chunks.push(part);
      });
      result.on("error", reject);
      result.on("end", () => {
        try {
          const data = JSON.parse(Buffer.concat(chunks).toString("utf8"));
          if (typeof data.stage === "string") record.stage = data.stage;
          reply(response, result.statusCode ?? 502, data);
          resolve();
        } catch { reject(new Error("helper_slot_invalid_response")); }
      });
    });
    upstream.on("error", reject);
    // The front door accepts header-only requests. Its IncomingMessage may
    // already be destroyed after a client deadline while this slot starts;
    // piping that dead stream never ends the upstream request. Finish it
    // explicitly, retaining the worker's timeout/cleanup after disconnection.
    upstream.end();
  });
  } finally { record.inFlight -= 1; }
}

/** Same upstream loopback call as `forward`, for a caller that is not an
 * `IncomingMessage`/`ServerResponse` pair (the in-process internal API below).
 * Returns the parsed JSON body and status instead of writing an HTTP response. */
export async function forwardInternal(route: string, headers: Record<string, string>, record: SlotRecord): Promise<{ status: number; body: unknown }> {
  record.inFlight += 1;
  try {
    const slot = await record.ready;
    if (record.status !== "running") throw new Error("helper_slot_not_running");
    return await new Promise<{ status: number; body: unknown }>((resolve, reject) => {
      const upstream = httpRequest({ hostname: "127.0.0.1", port: slot.port, path: route, method: "POST",
        headers: { ...headers, ...(record.scheduledAt ? { "x-teruisi-scheduled-at": record.scheduledAt } : {}), host: `127.0.0.1:${slot.port}`, connection: "close", [isolatedHelperTokenHeader]: slot.token },
      }, result => {
        const chunks: Buffer[] = [];
        let bytes = 0;
        result.on("data", (part: Buffer) => {
          bytes += part.length;
          if (bytes > 8 * 1024 * 1024) { result.destroy(new Error("helper_slot_response_too_large")); return; }
          chunks.push(part);
        });
        result.on("error", reject);
        result.on("end", () => {
          try {
            const data = JSON.parse(Buffer.concat(chunks).toString("utf8"));
            if (typeof data.stage === "string") record.stage = data.stage;
            resolve({ status: result.statusCode ?? 502, body: data });
          } catch { reject(new Error("helper_slot_invalid_response")); }
        });
      });
      upstream.on("error", reject);
      upstream.end();
    });
  } finally { record.inFlight -= 1; }
}

export async function serveIsolatedHelper(options: {
  port: number; entryFile: string; allowedStores: ReadonlySet<string>;
  mutableRoot: string;
  health: () => Promise<Record<string, unknown>>;
  cors: (origin: string | undefined, privateNetwork: boolean) => Record<string, string>;
}) {
  const pool = new IsolatedHelperSlots(options.allowedStores, (identity, finish) => spawnIsolatedHelper(options.entryFile, identity, finish), () => readAutomationDrain() !== null,
    diagnostic => { process.stderr.write(`${JSON.stringify(diagnostic)}\n`); });
  const closeCoordinator = pool.closeCoordinator();
  const server = createServer(async (request, response) => {
    const route = request.url ?? "";
    const cors = route === "/health" ? options.cors(request.headers.origin, request.headers["access-control-request-private-network"] === "true") : {};
    try {
      if (request.method === "OPTIONS" && route === "/health") {
        if (!cors["Access-Control-Allow-Origin"]) { reply(response, 403, { ok: false, error: "origin_not_allowed" }); return; }
        response.writeHead(204, cors); response.end(); return;
      }
      if (request.method === "GET" && route === "/health") {
        const slots = pool.summary();
        reply(response, 200, { ...(await options.health()), ok: true, stage: slots.length || pool.operatorBusy() ? "running" : "ready", busy: slots.length > 0 || pool.operatorBusy(),
          activeWorkflow: slots.some(slot => slot.workflow === "tmall") ? "tmall" : slots[0]?.workflow ?? null,
          isolationProtocol: isolatedHelperProtocol, storeExecutions: slots,
          drainProtocol: automationDrainProtocol, drain: readAutomationDrain() }, cors);
        return;
      }
      if (request.method === "GET" && (route === "/coordination/jackyun-recovery-target" || route.startsWith("/coordination/jackyun-recovery-target?"))) {
        const query = new URL(request.url!, "http://127.0.0.1").searchParams;
        if ([...query.keys()].some(key => key !== "logicalExecutionId") || query.getAll("logicalExecutionId").length > 1
          || query.has("logicalExecutionId") && !/^[1-9]\d{0,19}$/.test(query.get("logicalExecutionId") ?? "")) {
          reply(response, 400, { ok: false, error: "invalid_recovery_target_query" }); return;
        }
        reply(response, 200, await readJackyunRecoveryTarget(options.mutableRoot, query.get("logicalExecutionId") ?? undefined)); return;
      }
      if (request.method === "GET" && (route === "/coordination/jackyun-close-target" || route.startsWith("/coordination/jackyun-close-target?"))) {
        const query = new URL(route, "http://127.0.0.1").searchParams;
        if ([...query.keys()].some(k => k !== "requestId") || query.getAll("requestId").length > 1 || query.has("requestId") && !/^[a-f0-9-]{36}$/.test(query.get("requestId") ?? "")) { reply(response, 400, { ok: false, error: "invalid_close_query" }); return; }
        reply(response, 200, await readJackyunCloseTarget(options.mutableRoot, closeCoordinator, query.get("requestId") ?? undefined)); return;
      }
      if (request.method === "POST" && route === "/coordination/jackyun-close") {
        if (readAutomationDrain() !== null) { reply(response, 409, { ok: false, error: "maintenance_wait", message: "系统维护期间暂不能闭合。" }); return; }
        if (!request.headers["content-type"]?.startsWith("application/json") || Number(request.headers["content-length"] ?? 0) > 512) { reply(response, 400, { ok: false, error: "invalid_close_request" }); return; }
        const parts: Buffer[] = []; let size = 0;
        for await (const part of request) { size += part.length; if (size > 512) throw new Error("close_request_too_large"); parts.push(Buffer.from(part)); }
        const raw = Buffer.concat(parts).toString("utf8");
        if (!/^\s*\{\s*"authorizationId"\s*:\s*"[a-f0-9-]{36}"\s*\}\s*$/.test(raw)) { reply(response, 400, { ok: false, error: "invalid_close_identity" }); return; }
        try { reply(response, 200, await closeJackyunExecution(options.mutableRoot, JSON.parse(raw).authorizationId, closeCoordinator)); }
        catch (error) { reply(response, 409, { ok: false, error: "close_blocked", message: error instanceof Error ? error.message : "原任务暂不能闭合，请刷新原请求。" }); }
        return;
      }
      if (request.method === "POST" && route === "/coordination/jackyun-recovery-dispatch") {
        if (readAutomationDrain() !== null) { reply(response, 409, { ok: false, error: "maintenance_wait" }); return; }
        if (!request.headers["content-type"]?.startsWith("application/json") || Number(request.headers["content-length"] ?? 0) > 512) {
          reply(response, 400, { ok: false, error: "invalid_human_dispatch_request" }); return;
        }
        const parts: Buffer[] = []; let size = 0;
        for await (const part of request) { size += part.length; if (size > 512) throw new Error("human_dispatch_request_too_large"); parts.push(Buffer.from(part)); }
        const raw = Buffer.concat(parts).toString("utf8");
        if (!/^\s*\{\s*"authorizationId"\s*:\s*"[a-f0-9-]{36}"\s*\}\s*$/.test(raw)) {
          reply(response, 400, { ok: false, error: "invalid_human_dispatch_identity" }); return;
        }
        const value = JSON.parse(raw) as { authorizationId: string };
        reply(response, 200, await dispatchHumanJackyunRetry(options.mutableRoot, value.authorizationId)); return;
      }
      if (request.method === "POST" && route === "/coordination/retry-failure-streak") {
        // Read-only n8n execution-history query; no drain check and no file writes.
        if (request.headers["transfer-encoding"] !== undefined || Number(request.headers["content-length"] ?? 0) !== 0) {
          reply(response, 400, { ok: false, error: "invalid_retry_failure_streak_request" }); return;
        }
        try {
          reply(response, 200, { ok: true, ...readN8nFailureStreak(scalar(request.headers, "x-teruisi-source-workflow-id") ?? "", scalar(request.headers, "x-teruisi-failed-execution-id") ?? "") });
        } catch { reply(response, 409, { ok: false, error: "retry_failure_streak_unavailable" }); }
        return;
      }
      if (request.method === "POST" && ["/coordination/retry-context", "/coordination/reserve-retry"].includes(route)) {
        if (request.headers["transfer-encoding"] !== undefined || Number(request.headers["content-length"] ?? 0) !== 0) {
          reply(response, 400, { ok: false, error: "invalid_retry_context_request" }); return;
        }
        try {
          const reserve = route === "/coordination/reserve-retry";
          const retryExecutionId = scalar(request.headers, "x-teruisi-retry-execution-id") ?? "";
          const context = readN8nRetryContext(scalar(request.headers, "x-teruisi-source-workflow-id") ?? "", scalar(request.headers, "x-teruisi-failed-execution-id") ?? "", reserve ? retryExecutionId : undefined);
          let newJackyunProtocol = false;
          if (context.workflowId === "J8kY2mQ5vR7sT4pN") {
            assertNoOperatorClosure(options.mutableRoot, [context.originalExecutionId, context.failedExecutionId]);
            assertNoFreshRestart(options.mutableRoot, [context.originalExecutionId, context.failedExecutionId]);
            newJackyunProtocol = n8nJackyunRequiresRecoveryHeader(context.failedExecutionId, true);
            if (newJackyunProtocol) readN8nJackyunRecoveryEntry(context.failedExecutionId, { allowTerminal: true });
          }
          if (reserve && newJackyunProtocol) {
            const result = await reserveJackyunFailureRetry(options.mutableRoot, { workflowId: context.workflowId, failedExecutionId: context.failedExecutionId,
              originalExecutionId: context.originalExecutionId, originalScheduledAt: context.originalScheduledAt }, retryExecutionId,
              { failedStoppedAt: readJackyunFailedStoppedAt(context.failedExecutionId), acceptance: async intent =>
                readAcceptedJackyunDispatch(intent.context.originalExecutionId, intent.context.failedExecutionId, intent.dispatcherExecutionId) });
            reply(response, 200, result);
          } else reply(response, 200, reserve ? reserveRetryDispatch(options.mutableRoot, context, retryExecutionId) : { ok: true, ...context });
        } catch { reply(response, 409, { ok: false, error: "retry_context_unverified_manual_action" }); }
        return;
      }
      const identity = request.method === "POST" ? isolatedRequestIdentity(route, request.headers) : null;
      if (!identity) { reply(response, 400, { ok: false, error: "missing_or_invalid_helper_request_identity" }); return; }
      // Native Pi-origin executions recheck current application authorization
      // before every claim/dispatch. Retry descendants may not bypass the action.
      await admitPiBusinessN8nNode(identity.executionId);
      if (identity.workflow === "jackyun") assertJackyunCloseAdmission(options.mutableRoot, identity.executionId);
      // Existing helper contracts accept header-only requests. Refuse arbitrary
      // bodies and client-supplied internal slot credentials at the front door.
      if (request.headers[isolatedHelperTokenHeader] !== undefined || request.headers["transfer-encoding"] !== undefined
        || Number(request.headers["content-length"] ?? 0) !== 0) {
        reply(response, 400, { ok: false, error: "invalid_helper_request_body_or_internal_header" }); return;
      }
      if (route === "/coordination/claim") {
        const rawAttempt = request.headers["x-teruisi-coordination-attempt"];
        if (rawAttempt !== undefined && (typeof rawAttempt !== "string" || !/^\d{1,3}$/.test(rawAttempt))) {
          reply(response, 400, { ok: false, error: "missing_or_invalid_coordination_attempt" }); return;
        }
        const decision = pool.claim(identity);
        if (decision.status === "rejected") { reply(response, 409, { ok: false, error: decision.reason, message: "执行单元拒绝领取，需要人工核对原任务" }); return; }
        if (decision.status === "waiting") {
          const expired = Number(rawAttempt ?? 0) >= 72;
          reply(response, expired ? 409 : 200, { ok: !expired, ...(expired ? { error: "coordination_wait_expired" } : {}),
            coordinationStatus: "waiting", workflow: identity.workflow, reason: decision.reason, activeWorkflow: identity.workflow }); return;
        }
        await forward(request, response, decision.slot!);
      } else {
        // Plan anchor is owned by the admitted slot, never by later route input.
        const owner = pool.slots.get(identity.key);
        if (identity.scheduledAt && identity.scheduledAt !== owner?.scheduledAt) { reply(response, 409, { ok: false, error: "execution_plan_anchor_changed_manual_action" }); return; }
        const slot = pool.admitBusiness(identity);
        if (!slot) { reply(response, 409, { ok: false, error: "execution_not_claimed_or_store_mismatch" }); return; }
        await forward(request, response, slot);
      }
    } catch { reply(response, 503, { ok: false, error: "helper_slot_unavailable", message: "独立执行单元异常，需要人工核对原任务，禁止自动重建或跨店接管" }); }
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(options.port, "127.0.0.1", resolve);
  });
  return { ok: true, stage: "serve", address: "127.0.0.1", port: options.port, oneShot: false, isolationProtocol: isolatedHelperProtocol,
    /**
     * In-process entry point for a caller that already runs inside this helper's
     * main thread (the autoimport scheduler, see `tools/autoimport/scheduler.ts`) and
     * must obtain the *exact same* mutual exclusion as a real n8n execution without
     * impersonating one. This never goes through the loopback HTTP front door above:
     * it calls `pool.claim`/`pool.admitBusiness`/`forwardInternal` directly, so it is
     * not subject to `admitPiBusinessN8nNode` (which requires a numeric n8n execution
     * id resolvable in the local n8n SQLite database — meaningless for a backend task
     * id) or any other n8n-specific precondition in the HTTP handler above. Those
     * preconditions, and every byte of the HTTP handler's own behaviour, are
     * untouched by this addition.
     *
     * Admission semantics are identical to `/coordination/claim` for a `workflow`
     * other than "tmall"/"jackyun" (both callers end up at the same `pool.claim`):
     * same `legacy` slot, same mutual exclusion against a concurrent n8n execution
     * (or another internal caller), same drain check, same retired/waitReleased
     * bookkeeping on the slot's `finish` callback. Only the admission path (skip the
     * n8n gate) differs, not the resulting slot's lifecycle.
     */
    runInternalTask: (async (identity, route, headers, options) => {
      // 并行调度 (方案.md tmall-daily-task-queue-20261205 §3 item 4): a
      // `{ workflow: "tmall", storeKey }` caller (reserved for the batch-2
      // Tmall daily runner) runs under that store's own slot, keyed and
      // reported exactly like a real n8n Tmall execution's slot; every other
      // caller keeps running under the one shared `legacy` slot, unchanged.
      // `taskQueue: true` only narrows the legacy/Tmall exclusion above for
      // two task-queue-origin slots -- it never affects the n8n front door.
      const fullIdentity: SlotIdentity = options?.slot
        ? { ...identity, key: options.slot.storeKey, storeKey: options.slot.storeKey, workflow: "tmall", taskQueue: true }
        : { ...identity, key: "legacy", storeKey: null, taskQueue: true };
      const decision = pool.claim(fullIdentity);
      if (decision.status !== "granted") return { status: decision.status, reason: decision.reason };
      // Mirrors the HTTP front door's own `/coordination/claim` handling above
      // (`await forward(request, response, decision.slot!)`): that request blocks
      // on `record.ready` before the worker ever receives anything, so by the
      // time a real n8n client's claim call returns, `admitBusiness` is already
      // guaranteed to see a `running` slot on the next (business-route) request.
      // This caller has no second request to carry that wait, so it must await
      // readiness itself before calling `admitBusiness` -- otherwise a slot still
      // in `starting` would make `admitBusiness` report a false "not claimed".
      // Anything that fails before the business route is forwarded means the
      // task never started: report it as a rejection so the scheduler abandons
      // (5-minute backoff) instead of leaving the backend to a 15-minute reclaim.
      try { await decision.slot!.ready; } catch { return { status: "rejected", reason: "helper_slot_not_ready" }; }
      // The pool-level claim above only reserves the slot and starts the worker;
      // it never talks to the worker's own HTTP server. A real n8n client reaches
      // that worker-side state (`claimedJdLogisticsExecutionId` etc., set by the
      // worker's own `/coordination/claim` handler in `tools/tmall-sycm-cookie-
      // pipeline.ts`) through a *separate* HTTP call to this same route before its
      // business-route call. This caller must still make that worker-side claim
      // call -- skipping it would leave the worker's own stage machine thinking
      // no execution ever claimed it, and the business route would 409
      // `execution_not_claimed`.
      let claimResponse: { status: number; body: unknown };
      try { claimResponse = await forwardInternal("/coordination/claim", { ...headers, [workflowHeader]: identity.workflow, "x-teruisi-coordination-attempt": "0" }, decision.slot!); }
      catch { return { status: "rejected", reason: "worker_coordination_claim_failed" }; }
      const claimBody = claimResponse.body as { ok?: boolean; coordinationStatus?: string } | null;
      if (claimResponse.status < 200 || claimResponse.status >= 300 || !claimBody?.ok || claimBody.coordinationStatus !== "granted") {
        return { status: "rejected", reason: "worker_coordination_claim_failed" };
      }
      const slot = pool.admitBusiness(fullIdentity);
      if (!slot) return { status: "rejected", reason: "execution_not_claimed_or_store_mismatch" };
      // Bounded like the legacy n8n run call (30 min) plus headroom, so a hung
      // runner cannot hold its slot and the scheduler forever. Caller-overridable
      // (options?.timeoutMs) for a chain whose own single-attempt budget differs
      // from jd's 40-minute default (every existing jd_* caller is unaffected:
      // none passes this option today).
      let timer: ReturnType<typeof setTimeout> | undefined;
      const response = await Promise.race([
        forwardInternal(route, headers, slot),
        new Promise<{ status: number; body: unknown }>(resolve => { timer = setTimeout(() => resolve({ status: 504, body: { ok: false, error: "autoimport_internal_run_timeout" } }), options?.timeoutMs ?? 40 * 60_000); }),
      ]).finally(() => clearTimeout(timer));
      // Release the slot right away (same route n8n calls last) instead of
      // waiting for the 2-minute inactivity reaper. Best effort.
      if (identity.workflow === "jd-logistics") await forwardInternal("/jd-logistics/release", headers, slot).catch(() => undefined);
      return { status: "granted", response };
    }) satisfies RunInternalTask,
  };
}
