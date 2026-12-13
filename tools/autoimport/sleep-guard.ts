import { spawn, type ChildProcess } from "node:child_process";

/** The poller ticks every 10 seconds while the computer is awake, so a longer
 * silence means it slept. macOS also wakes for a few seconds at a time on its
 * own; a task started in such a wake is cut off half way (2026-12-13 08:51 and
 * 09:18). After a silence, nothing is claimed until the ticks have kept coming
 * for `settleMs`; another silence starts the wait again. */
export const sleepGapMs = 30_000;
export const wakeSettleMs = 120_000;

export type WakeGuard = { mayClaim: () => boolean };

export function createWakeGuard(options: { now?: () => number; log?: (message: string) => void } = {}): WakeGuard {
  const now = options.now ?? Date.now;
  let lastTickAt: number | null = null;
  let settledAt = 0;
  return {
    /** Call once per tick, before anything else. */
    mayClaim: () => {
      const at = now();
      const gap = lastTickAt === null ? 0 : at - lastTickAt;
      lastTickAt = at;
      if (gap > sleepGapMs) {
        settledAt = at + wakeSettleMs;
        options.log?.(`[autoimport] resumed after ${Math.round(gap / 1000)}s without polling; claiming again after ${wakeSettleMs / 1000}s awake`);
      }
      return at >= settledAt;
    },
  };
}

type KeepAwakeChild = Pick<ChildProcess, "once" | "unref" | "kill">;
export type KeepAwake = { set: (active: boolean) => void };

/** Holds off idle sleep while tasks run, through macOS's own `caffeinate`; no
 * power setting is changed. `-w` ties it to this process, so a crashed helper
 * never leaves it behind. It cannot stop a closed lid or a manual sleep. */
export function createKeepAwake(options: {
  platform?: NodeJS.Platform; log?: (message: string) => void;
  spawn?: (command: string, args: readonly string[], options: { stdio: "ignore" }) => KeepAwakeChild;
} = {}): KeepAwake {
  let child: KeepAwakeChild | null = null;
  return {
    set: (active) => {
      if ((options.platform ?? process.platform) !== "darwin" || active === (child !== null)) return;
      if (!active) { child?.kill(); child = null; return; }
      const started = (options.spawn ?? spawn)("/usr/bin/caffeinate", ["-i", "-w", String(process.pid)], { stdio: "ignore" });
      child = started;
      const ended = () => { if (child === started) child = null; }; // The next tick starts a new one.
      started.once("error", () => { ended(); options.log?.("[autoimport] caffeinate could not start; the computer may sleep during a task"); });
      started.once("exit", ended);
      started.unref();
    },
  };
}
