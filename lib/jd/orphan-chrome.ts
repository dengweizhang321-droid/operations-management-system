import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { connect } from "node:net";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export type ChromeProcessInfo = { pid: number; args: string };
export type JdBrowserProfile = { key: string; userDataDir: string; debugPort: number };
export type TerminateDeps = {
  kill: (pid: number, signal: NodeJS.Signals) => void;
  isAlive: (pid: number) => boolean;
  portClosed: (port: number) => Promise<boolean>;
  sleep: (ms: number) => Promise<void>;
  now: () => number;
};
export type ReclaimDeps = {
  loadProfiles: (root: string) => Promise<JdBrowserProfile[]>;
  listProcesses: () => Promise<ChromeProcessInfo[]>;
  terminate: (pid: number, port: number) => Promise<boolean>;
  log: (line: string) => void;
};

export async function listChromeProcesses(): Promise<ChromeProcessInfo[]> {
  if (process.platform === "win32") return [];
  const { stdout } = await execFileAsync("ps", ["-axww", "-o", "pid=,args="], { maxBuffer: 16 * 1024 * 1024 });
  const processes: ChromeProcessInfo[] = [];
  for (const line of stdout.split("\n")) {
    const match = /^\s*(\d+)\s+(.*)$/.exec(line);
    if (match) processes.push({ pid: Number(match[1]), args: match[2].trim() });
  }
  return processes;
}

/** True when `flag` occurs in `args` followed by whitespace or the end. */
function hasExactFlag(args: string, flag: string) {
  for (let from = args.indexOf(flag); from !== -1; from = args.indexOf(flag, from + 1)) {
    const next = args[from + flag.length];
    if (next === undefined || /\s/.test(next)) return true;
  }
  return false;
}

export function isOrphanJdChromeCandidate(proc: ChromeProcessInfo, profile: JdBrowserProfile) {
  const { args } = proc;
  return !args.includes("--type=")
    && /(?:^|\s)--headless(?:=new)?(?=\s|$)/.test(args)
    && hasExactFlag(args, `--remote-debugging-port=${profile.debugPort}`)
    && hasExactFlag(args, `--user-data-dir=${profile.userDataDir}`);
}

const defaultTerminateDeps: TerminateDeps = {
  kill: (pid, signal) => { process.kill(pid, signal); },
  isAlive: pid => {
    try { process.kill(pid, 0); return true; }
    catch (error) { return (error as NodeJS.ErrnoException).code !== "ESRCH"; }
  },
  portClosed: port => new Promise(resolve => {
    const socket = connect({ host: "127.0.0.1", port });
    const finish = (closed: boolean) => { socket.destroy(); resolve(closed); };
    socket.setTimeout(1500, () => finish(false));
    socket.once("connect", () => finish(false));
    socket.once("error", (error: NodeJS.ErrnoException) => finish(error.code === "ECONNREFUSED"));
  }),
  sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
  now: () => Date.now(),
};

export async function terminateChromeProcess(pid: number, port: number, deps: Partial<TerminateDeps> = {}): Promise<boolean> {
  const d = { ...defaultTerminateDeps, ...deps };
  const gone = async () => !d.isAlive(pid) && await d.portClosed(port);
  const send = (signal: NodeJS.Signals) => {
    try { d.kill(pid, signal); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== "ESRCH") throw error; }
  };
  const waitGone = async (limitMs: number) => {
    const deadline = d.now() + limitMs;
    while (true) {
      if (await gone()) return true;
      if (d.now() >= deadline) return false;
      await d.sleep(250);
    }
  };
  try {
    send("SIGTERM");
    if (await waitGone(10_000)) return true;
    send("SIGKILL");
    return await waitGone(5_000);
  } catch { return false; }
}

async function readEntries(root: string, file: string, listKey: string, nameKey: string, read: typeof readFile) {
  let parsed: unknown;
  try { parsed = JSON.parse(await read(path.join(root, "config", file), "utf8")); }
  catch { return []; }
  const list = (parsed as Record<string, unknown> | null)?.[listKey];
  if (!Array.isArray(list)) return [];
  const profiles: JdBrowserProfile[] = [];
  for (const entry of list) {
    const key = entry?.[nameKey], browser = entry?.browser;
    if (typeof key !== "string" || !browser || typeof browser.userDataDir !== "string" || !path.isAbsolute(browser.userDataDir)) continue;
    const port = browser.debugPort;
    if (!Number.isInteger(port) || port < 1024 || port > 65535) continue;
    profiles.push({ key, userDataDir: browser.userDataDir, debugPort: port });
  }
  return profiles;
}

export async function loadJdBrowserProfiles(root: string, read: typeof readFile = readFile): Promise<JdBrowserProfile[]> {
  return [
    ...await readEntries(root, "jd-store-accounts.json", "stores", "storeKey", read),
    ...await readEntries(root, "jd-self-operated-accounts.json", "accounts", "accountKey", read),
  ];
}

/** Callers hold the JD Chromium run lock, so any headless Chrome on a JD store
 * profile is a leftover from an earlier run, never a live owner. */
export async function reclaimOrphanJdHeadlessChromes(root: string, deps: Partial<ReclaimDeps> = {}) {
  const d: ReclaimDeps = { loadProfiles: loadJdBrowserProfiles, listProcesses: listChromeProcesses,
    terminate: (pid, port) => terminateChromeProcess(pid, port), log: line => console.error(line), ...deps };
  const done: Array<{ pid: number; port: number; key: string; terminated: boolean }> = [];
  try {
    const profiles = await d.loadProfiles(root);
    if (!profiles.length) return done;
    const processes = await d.listProcesses();
    for (const profile of profiles) {
      for (const proc of processes) {
        if (!isOrphanJdChromeCandidate(proc, profile)) continue;
        const terminated = await d.terminate(proc.pid, profile.debugPort);
        done.push({ pid: proc.pid, port: profile.debugPort, key: profile.key, terminated });
        d.log(`[jd-chromium] reclaimed orphan headless Chrome pid=${proc.pid} port=${profile.debugPort} store=${profile.key} terminated=${terminated}`);
      }
    }
  } catch (error) {
    try { d.log(`[jd-chromium] orphan Chrome reclaim failed: ${error instanceof Error ? error.message : String(error)}`); } catch { /* best effort */ }
  }
  return done;
}
