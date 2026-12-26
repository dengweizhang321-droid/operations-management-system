import { spawn, type ChildProcess } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Immutable helper resource, not the mutable project root: build-worker-helper.mjs
// rewrites this declaration to a sibling-relative URL so the bundled helper
// always runs the exact script bytes it shipped with, never whatever a later
// release left behind in the mutable main checkout (TERUISI_HELPER_MUTABLE_ROOT).
// In dev/test (unbundled), this module's own URL is its real location under
// tools/autoimport/, so the relative path resolves to the real tools/ script.
const alertScript = fileURLToPath(new URL("../n8n-manual-action-alert.ps1", import.meta.url));
const macAlertScript = path.join(path.dirname(alertScript), "needs-human-alert-mac.mjs");

export type NeedsHumanTask = { ruleKey: string; planDate: string; logicalRunId: string; attemptId: string };
type ReportEvent = { kind: string; outcome?: string; errorClass?: string };
export type AlertSpawn = (command: string, args: readonly string[], options: {
  windowsHide: true; stdio: "ignore";
}) => Pick<ChildProcess, "once" | "unref">;
export type NeedsHumanAlertDependencies = {
  spawn?: AlertSpawn;
  log?: (message: string) => void;
  platform?: NodeJS.Platform;
};

function alertCommand(task: NeedsHumanTask, errorClass: string, platform: NodeJS.Platform = process.platform) {
  const payload = Buffer.from(JSON.stringify({
    ruleKey: task.ruleKey, planDate: task.planDate, logicalRunId: task.logicalRunId,
    attemptId: task.attemptId, errorClass,
  }), "utf8").toString("base64");
  return platform === "darwin"
    ? [process.execPath, [macAlertScript, "--payload-base64", payload, "--execute"]] as const
    : ["pwsh.exe", ["-NoProfile", "-NonInteractive", "-File", alertScript, "-TaskQueue", "-Execute", "-PayloadBase64", payload]] as const;
}

/** Same alert process, but reports whether it exited successfully, for a caller that tries again. */
export function sendNeedsHumanAlert(task: NeedsHumanTask, errorClass: string, deps: NeedsHumanAlertDependencies = {}): Promise<boolean> {
  return new Promise(resolve => {
    try {
      const [command, args] = alertCommand(task, errorClass, deps.platform);
      const child = (deps.spawn ?? spawn)(command, args, { windowsHide: true, stdio: "ignore" });
      child.once("error", () => resolve(false));
      child.once("close", (code, signal) => resolve(code === 0 && !signal));
      child.unref();
    } catch { resolve(false); }
  });
}

/** Spawn only. The alert script (Mac: needs-human-alert-mac.mjs, Windows: PS1) owns names, reason text, identity checks and the durable
 * sending/sent/unknown dedup state; no webhook credentials or TS state files.
 * This async signature stays compatible with the existing reporter wrapper,
 * but never waits for the child to start or exit. */
export async function notifyNeedsHuman(task: NeedsHumanTask, event: ReportEvent, deps: NeedsHumanAlertDependencies): Promise<void> {
  if (event.kind !== "final" || event.outcome !== "needs_human") return;
  let failureLogged = false;
  const logFailure = () => {
    if (failureLogged) return;
    failureLogged = true;
    // Never include payloads, exception text, recipient identities or stderr.
    try { (deps.log ?? console.error)("[autoimport] needs_human alert process failed; no automatic retry"); } catch { /* best effort */ }
  };
  try {
    const [command, args] = alertCommand(task, event.errorClass ?? "UNKNOWN_REASON", deps.platform);
    const child = (deps.spawn ?? spawn)(command, args, { windowsHide: true, stdio: "ignore" });
    child.once("error", logFailure);
    child.once("close", (code, signal) => { if (code !== 0 || signal) logFailure(); });
    child.unref();
  } catch { logFailure(); }
}

/** Only an accepted needs_human final may launch the alert process. A failed
 * or stale backend report propagates as before, without spawning anything. */
export function withNeedsHumanAlert<Event extends ReportEvent>(
  task: NeedsHumanTask, report: (event: Event) => Promise<void>, deps: NeedsHumanAlertDependencies,
): (event: Event) => Promise<void> {
  return async event => {
    await report(event);
    await notifyNeedsHuman(task, event, deps);
  };
}
