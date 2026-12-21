import { randomUUID } from "node:crypto";
import { stat } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { withJackyunRunLock } from "../jackyun/run-lock";
import { reclaimOrphanJdHeadlessChromes } from "./orphan-chrome";
import { assertNoJdManualVerifyWindowOpen, jdManualVerifyWindowMarkerPath } from "./manual-verify-window";

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

export function defaultJdChromiumRunLockDirectory(root = projectRoot) {
  return path.join(root, ".runtime", "jd-chromium-global.lock");
}

export function defaultJdManualVerifyWindowMarkerPath(root?: string) {
  return jdManualVerifyWindowMarkerPath(defaultJdChromiumRunLockDirectory(root));
}

/** `lib/jackyun/run-lock.ts`'s `acquireJackyunRunLock` has no dedicated error
 * class or code for "could not take the lock because something else already
 * holds it (or the lock state cannot be safely recovered)" -- it only ever
 * throws a plain `Error` with one of these three fixed Chinese message
 * prefixes, all of them raised *before* the caller's `operation` ever runs
 * (see that function's catch block). Matching on the stable literal prefix
 * (not a translated/paraphrased string) is deliberately narrower than
 * catching every Error from this call: any failure inside `operation` itself
 * (the real export work) must never be mistaken for a lock-busy abandon. */
// Exported so `tools/autoimport/jd-products-runner.ts` can recognize the same
// fixed prefixes inside a *child process's* stderr text (its own subprocess
// takes this lock itself and prints an uncaught rejection's `.stack` --
// "Error: <message>\n    at ..." -- to stderr on exit, never a structured
// `Error` object the parent process could `instanceof`-check directly).
export const lockBusyMessagePrefixes = [
  "吉客云已有任务正在执行：",
  "吉客云执行锁损坏、仍在初始化或包含无法验证的恢复证据，已拒绝自动运行。",
  "吉客云执行锁获取失败。",
];

export function isJdChromiumRunLockBusyError(error: unknown) {
  return error instanceof Error && lockBusyMessagePrefixes.some(prefix => error.message.startsWith(prefix));
}

/** The lock lives at `<root>/.runtime/jd-chromium-global.lock`. Only the Mac
 * running copy (the root that also holds `.runtime/mac-pg-runtime`) may reclaim:
 * a worktree or test run holds a different lock, so a headless Chrome on a store
 * profile there may still be a live production owner. */
async function defaultReclaim(lockDirectory: string) {
  if (process.env.NODE_TEST_CONTEXT || path.basename(path.dirname(lockDirectory)) !== ".runtime") return;
  const runtime = path.dirname(lockDirectory);
  if (!(await stat(path.join(runtime, "mac-pg-runtime")).then(entry => entry.isDirectory(), () => false))) return;
  await reclaimOrphanJdHeadlessChromes(path.dirname(runtime));
}

export async function withJdChromiumRunLock<T>(
  purpose: string,
  operation: () => Promise<T>,
  lockDirectory = defaultJdChromiumRunLockDirectory(),
  reclaim: (lockDirectory: string) => Promise<unknown> = defaultReclaim,
) {
  return withJackyunRunLock({
    runId: `jd-chromium-${process.pid}-${randomUUID()}`,
    purpose,
    lockDirectory,
  }, async () => {
    // A visible manual-verification window shares the Chromium user-data root;
    // no automated stage may launch Chromium until it is closed or expires.
    await assertNoJdManualVerifyWindowOpen(jdManualVerifyWindowMarkerPath(lockDirectory));
    // A headless Chrome left on a store profile by an earlier run would hold its debug port.
    await Promise.resolve().then(() => reclaim(lockDirectory)).catch(() => undefined);
    return operation();
  });
}
