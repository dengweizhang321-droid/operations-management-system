import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { statSync } from "node:fs";
import path from "node:path";
import { promisify } from "node:util";

import { readJsonFileOr, writeJsonAtomic } from "../../lib/jackyun/json-file";
import { pendingClaims, readAutomationDrain } from "../automation-drain";
import { sendNeedsHumanAlert, type NeedsHumanTask } from "./needs-human-alert";
import { hasOpenTmallLoginRequest } from "./tmall-login-assist";

/** A quarantined legacy slot stops every JD, Jackyun and warehouse task, and only
 * a new process clears it: the browser locks name this process, so they stay live
 * until it ends. Once nothing else is running, this exits and the Mac supervisor
 * starts the helper again. */
export const restartLimit = 3;
export const restartWindowMs = 6 * 3_600_000;
export const stuckAlertAfterMs = 30 * 60_000;
export const alertRetryMs = 10 * 60_000;
export const alertMaxRetries = 6;

export type ProcessInfo = { pid: number; ppid: number; args: string };
export type HelperRecovery = {
  /** `inFlight` is the scheduler's own set of running attempts. */
  tick: (inFlight: { size: number }) => Promise<void>;
  /** True while the scheduler must not claim, so the helper becomes idle. */
  holdsClaims: () => boolean;
};
export type HelperRecoveryDependencies = {
  root: string;
  slots: () => ReadonlyArray<{ storeKey: string | null; status: string }>;
  /** Stores whose sign-in windows the login assist looks after. */
  signInStoreKeys: readonly string[];
  log?: (message: string) => void;
  now?: () => number;
  platform?: NodeJS.Platform;
  draining?: () => boolean;
  pendingClaims?: () => number;
  signInWindowOpen?: () => Promise<boolean>;
  listProcesses?: () => Promise<ProcessInfo[]>;
  kill?: (pid: number, signal: NodeJS.Signals) => void;
  isAlive?: (pid: number) => boolean;
  sleep?: (ms: number) => Promise<void>;
  exit?: () => void;
  alert?: (task: NeedsHumanTask) => Promise<boolean>;
  writeState?: (file: string, value: unknown) => Promise<void>;
};

async function listProcesses(): Promise<ProcessInfo[]> {
  const { stdout } = await promisify(execFile)("ps", ["-axww", "-o", "pid=,ppid=,args="], { maxBuffer: 16 * 1024 * 1024, timeout: 10_000 });
  return stdout.split("\n").flatMap(line => {
    const match = /^\s*(\d+)\s+(\d+)\s+(.*)$/.exec(line);
    return match ? [{ pid: Number(match[1]), ppid: Number(match[2]), args: match[3]!.trim() }] : [];
  });
}

/** `process.exit` waits for every worker thread, and one stuck in a system call
 * never ends: the process would stay, its port open, with nothing running in it. */
export function endThisProcess() { process.kill(process.pid, "SIGKILL"); }

/** Descendants of this process that run one of the project's own scripts with
 * Node. Chrome, caffeinate and the alert process are never among them. */
export function projectChildProcesses(processes: readonly ProcessInfo[], selfPid: number, root: string, execPath = process.execPath) {
  const script = new RegExp(`(?:^|\\s)(?:${root.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}/)?tools/\\S+\\.[cm]?[jt]s(?=\\s|$)`);
  const family = new Set([selfPid]);
  for (const parent of family) for (const item of processes) if (item.ppid === parent) family.add(item.pid); // A Set also visits what is added while iterating.
  return processes.filter(item => {
    if (item.pid === selfPid || !family.has(item.pid)) return false;
    // The Node path itself may contain spaces, so the helper's own is matched as a prefix.
    const rest = item.args.startsWith(`${execPath} `) ? item.args.slice(execPath.length) : /^(?:\S*\/)?node(\s.*)$/.exec(item.args)?.[1];
    return !!rest && script.test(rest) && !rest.includes("needs-human-alert-mac.mjs");
  }).map(item => item.pid);
}

function isRunningCopy(root: string) {
  try { return statSync(path.join(root, ".runtime", "mac-pg-runtime")).isDirectory(); } catch { return false; }
}

export function createHelperRecovery(deps: HelperRecoveryDependencies): HelperRecovery {
  // Same running-copy test as lib/jd/chromium-run-lock.ts: a worktree has no supervisor to bring it back.
  if ((deps.platform ?? process.platform) !== "darwin" || !isRunningCopy(deps.root)) {
    return { tick: async () => undefined, holdsClaims: () => false };
  }
  const stateFile = path.join(deps.root, ".runtime", "autoimport-helper-recovery.json");
  const now = deps.now ?? Date.now;
  const log = (message: string) => deps.log?.(`[autoimport] ${message}`);
  const draining = deps.draining ?? (() => { try { return readAutomationDrain() !== null; } catch { return true; } });
  const kill = deps.kill ?? ((pid, signal) => { process.kill(pid, signal); });
  const isAlive = deps.isAlive ?? (pid => { try { process.kill(pid, 0); return true; } catch { return false; } });
  const sleep = deps.sleep ?? (ms => new Promise<void>(resolve => setTimeout(resolve, ms)));

  let stuckTicks = 0, stuckSince: number | null = null, gaveUp = false, childrenEnded = false, restarting = false, ticking = false;
  let incident: NeedsHumanTask | null = null, alerted = false, alerting = false, alertAttempts = 0, nextAlertAt = 0;

  /** Restart times inside the window; null when the record cannot be trusted. */
  async function recentRestarts(): Promise<string[] | null> {
    try {
      const value = await readJsonFileOr<{ restarts?: unknown }>(stateFile, { restarts: [] });
      if (!Array.isArray(value?.restarts)) return null;
      return value.restarts.filter((at): at is string => typeof at === "string" && now() - Date.parse(at) < restartWindowMs);
    } catch { return null; }
  }

  /** Never waits for good: claiming is on hold meanwhile. */
  async function endChildren() {
    let timer: ReturnType<typeof setTimeout> | undefined;
    await Promise.race([
      endChildrenNow().catch(() => log("helper recovery could not end child processes")),
      new Promise<void>(resolve => { timer = setTimeout(resolve, 20_000); }),
    ]);
    clearTimeout(timer);
  }

  async function endChildrenNow() {
    const signal = (pid: number, name: NodeJS.Signals) => { try { kill(pid, name); } catch { /* already gone */ } };
    const children = projectChildProcesses(await (deps.listProcesses ?? listProcesses)(), process.pid, deps.root);
    for (const pid of children) signal(pid, "SIGTERM");
    for (let pass = 0; pass < 20 && children.some(isAlive); pass += 1) await sleep(250);
    for (const pid of children.filter(isAlive)) signal(pid, "SIGKILL");
    if (children.length) log(`helper recovery ended ${children.length} leftover child process(es)`);
  }

  async function restart(restarts: string[]) {
    restarting = true; // Set before the first await: nothing new may be claimed from here on.
    try {
      await (deps.writeState ?? writeJsonAtomic)(stateFile, { version: 1, restarts: [...restarts, new Date(now()).toISOString()] });
    } catch {
      restarting = false;
      return false;
    }
    await endChildren();
    log("restarting the helper to clear the stuck slot");
    (deps.exit ?? endThisProcess)();
    return true;
  }

  function sendAlert() {
    if (alerted || alerting || alertAttempts > alertMaxRetries || now() < nextAlertAt) return;
    alerting = true;
    alertAttempts += 1;
    // One identity per incident, so the alert script's at-most-once rule covers the retries.
    incident ??= { ruleKey: "autoimport-helper", planDate: new Date(now() + 8 * 3_600_000).toISOString().slice(0, 10),
      logicalRunId: randomUUID(), attemptId: randomUUID() };
    const send = deps.alert ?? (task => sendNeedsHumanAlert(task, "AUTOIMPORT_HELPER_SLOT_STUCK"));
    void send(incident).catch(() => false).then(sent => {
      alerted = sent; alerting = false; nextAlertAt = now() + alertRetryMs;
      if (!sent) log("helper stuck alert was not sent");
    });
  }

  async function check(inFlight: { size: number }) {
    if (!deps.slots().some(slot => slot.storeKey === null && slot.status === "quarantined")) {
      // Released after all: claiming must not stay on hold for a slot that is gone.
      stuckTicks = 0; stuckSince = null; gaveUp = false; childrenEnded = false;
      incident = null; alerted = false; alertAttempts = 0; nextAlertAt = 0;
      return;
    }
    if (++stuckTicks < 2) return; // A slot that failed to start is released a moment after it is marked.
    if (stuckSince === null) { stuckSince = now(); log("legacy helper slot is stuck; restarting once nothing else is running"); }
    const restarts = await recentRestarts();
    const allowed = restarts !== null && restarts.length < restartLimit;
    let cannotRecover = !allowed;
    const idle = () => inFlight.size === 0 && (deps.pendingClaims ?? pendingClaims)() === 0
      && deps.slots().every(slot => slot.status === "quarantined");
    // A leftover child can hold the browser lock with its own process id, also across a restart by hand.
    if (!allowed && !childrenEnded && idle()) {
      childrenEnded = true;
      await endChildren();
    }
    if (allowed) {
      const windowOpen = await (deps.signInWindowOpen ?? (() => hasOpenTmallLoginRequest(deps.root, deps.signInStoreKeys)))();
      // Checked after the last await, so nothing can start between these and the hold in restart().
      if (!windowOpen && !draining() && idle()) {
        if (await restart(restarts)) return;
        cannotRecover = true;
      }
    }
    if (!gaveUp && (cannotRecover || now() - stuckSince >= stuckAlertAfterMs)) {
      gaveUp = true;
      log("helper recovery has not succeeded; claiming other groups again");
    }
    if (gaveUp) sendAlert();
  }

  return {
    tick: async inFlight => {
      if (ticking || restarting) return;
      ticking = true;
      try { await check(inFlight); }
      catch (error) { log(`helper recovery error: ${error instanceof Error ? error.name : "unknown"}`); }
      finally { ticking = false; }
    },
    holdsClaims: () => restarting || (stuckSince !== null && !gaveUp),
  };
}
