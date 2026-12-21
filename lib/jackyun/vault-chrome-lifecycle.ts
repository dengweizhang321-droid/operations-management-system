import { readChromeUserAgent } from "./cdp-client";
import { getMacVaultChromeStatus, stopMacVaultChrome } from "./mac-vault";
import { terminateChromeProcess } from "../jd/orphan-chrome";

export type VaultChromeDeps = {
  status: typeof getMacVaultChromeStatus;
  stop: typeof stopMacVaultChrome;
  userAgent: (port: number) => Promise<string>;
  terminate: (pid: number, port: number) => Promise<boolean>;
  log: (line: string) => void;
};

const defaultDeps: VaultChromeDeps = {
  status: getMacVaultChromeStatus,
  stop: stopMacVaultChrome,
  userAgent: readChromeUserAgent,
  terminate: (pid, port) => terminateChromeProcess(pid, port),
  log: line => console.error(line),
};

/** Stops the account's vault Chrome: workflow-vault first, then the pid it
 * reports for the bound profile and port. True once nothing is left running. */
export async function stopVaultChrome(accountKey: string, deps: Partial<VaultChromeDeps> = {}) {
  const d = { ...defaultDeps, ...deps };
  if (await d.stop(accountKey).catch(() => false)) return true;
  const state = await d.status(accountKey).catch(() => null);
  if (!state) return false;
  if (!state.running) return true;
  if (state.portOccupiedByOther || !state.pid) return false;
  return d.terminate(state.pid, state.port);
}

/** Callers hold the Jackyun run lock, so a headless vault Chrome already on the
 * account's port is a leftover from an earlier run (it may sit on a stale login
 * page). It is stopped and a fresh one launched, never reused. A visible window
 * belongs to a person and is refused as before. */
export async function prepareVaultChrome(accountKey: string, port: number, useHeadless: boolean, deps: Partial<VaultChromeDeps> = {}) {
  const d = { ...defaultDeps, ...deps };
  let state = await d.status(accountKey);
  if (state.portOccupiedByOther) throw new Error(`waiting_login：吉客云专用调试端口 ${port} 已被其他进程占用，拒绝接管。`);
  if (state.running && useHeadless) {
    if (!/HeadlessChrome/i.test(await d.userAgent(state.port))) {
      throw new Error("waiting_login：吉客云后台任务检测到专用浏览器的可见窗口，请关闭该窗口后重试。");
    }
    const stopped = await stopVaultChrome(accountKey, d);
    d.log(`[jackyun] reclaimed leftover headless Chrome pid=${state.pid ?? "unknown"} port=${state.port} account=${accountKey} stopped=${stopped}`);
    state = stopped ? await d.status(accountKey) : state;
    if (!stopped || state.running || state.portOccupiedByOther) {
      throw new Error(`waiting_login：吉客云专用浏览器上一轮留下的后台实例无法关闭（端口 ${port}），拒绝接管。`);
    }
  }
  return { launchedByUs: !state.running };
}
