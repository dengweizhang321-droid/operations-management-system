import { lstatSync, readFileSync } from "node:fs";
import path from "node:path";

export const automationDrainProtocol = "teruisi-automation-drain-v1";
// The Mac launcher runs from the active checkout. Do not look up a Windows
// drive relative to cwd, or inherit a maintenance path from another checkout.
export const automationRuntime = process.platform === "darwin"
  ? path.resolve(".runtime/mac-pg-runtime")
  : "D:\\teruisi-runtime\\django-sales";

// Includes the gap between starting a backend claim and reserving a slot,
// as well as final/abandon reports after the slot is released.
let pending = 0;
export function beginClaim() {
  if (readAutomationDrain()) return null;
  pending++;
  return () => { pending--; };
}
export const pendingClaims = () => pending;

export function readAutomationDrain(runtime = automationRuntime): { id: string; phase: string } | null {
  const file = path.join(runtime, "run", "automation-drain.json");
  try {
    for (let cursor = file; ; cursor = path.dirname(cursor)) {
      const info = lstatSync(cursor);
      if (info.isSymbolicLink() || (cursor === file && (!info.isFile() || info.nlink !== 1 || info.size > 4096))) {
        throw new Error("invalid_automation_drain_path");
      }
      if (path.dirname(cursor) === cursor) break;
    }
    const gate = JSON.parse(readFileSync(file, "utf8").replace(/^\uFEFF/, ""));
    if (gate.version !== automationDrainProtocol || !/^[a-f0-9]{32}$/.test(gate.id)
      || !["helpers", "requests"].includes(gate.phase)
      || typeof gate.runtimeRoot !== "string" || path.resolve(gate.runtimeRoot).toLowerCase() !== path.resolve(runtime).toLowerCase()) {
      throw new Error("invalid_automation_drain_record");
    }
    return { id: gate.id, phase: gate.phase };
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}
