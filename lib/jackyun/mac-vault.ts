import { readChromeBrowserProcessId } from "./cdp-client";
import { execFile } from "node:child_process";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export const defaultWorkflowVaultBinary = path.join(
  os.homedir(),
  "Documents",
  "Codex",
  "工作流账户密码",
  "bin",
  "workflow-vault",
);

export function resolveWorkflowVaultBinary() {
  return process.env.TERUISI_WORKFLOW_VAULT_BIN?.trim() || defaultWorkflowVaultBinary;
}

export type MacVaultStatusResult = {
  ok: boolean;
  ready: boolean;
  status: string;
  accountKey: string;
  label?: string;
  reason?: string;
};

export type MacVaultChromeStatusResult = {
  ok: boolean;
  running: boolean;
  portOccupiedByOther?: boolean;
  accountKey: string;
  port: number;
  pid?: number;
  userDataDir?: string;
  browser?: string;
};

export type MacVaultAutoLoginResult = {
  ok: boolean;
  accountKey: string;
  label: string;
  status: "authenticated" | "submitted";
  authentication: "existing_session" | "macos_keychain_vault";
  verificationMode: string;
  chromePort: number;
  chromePid: number;
  safeOriginPath: string;
};

type VaultErrorPayload = {
  ok?: boolean;
  code?: string;
  message?: string;
  ready?: boolean;
  status?: string;
  reason?: string;
};

function parseVaultOutput(stdout: string): Record<string, unknown> {
  const trimmed = stdout.trim();
  if (!trimmed) return {};
  try {
    const parsed = JSON.parse(trimmed);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

async function execWorkflowVault(
  args: string[],
  timeoutMs: number,
  signal?: AbortSignal,
): Promise<{ ok: boolean; exitCode: number; payload: Record<string, unknown> }> {
  const bin = resolveWorkflowVaultBinary();
  try {
    const { stdout } = await execFileAsync(bin, args, {
      encoding: "utf8",
      timeout: timeoutMs,
      maxBuffer: 256 * 1024,
      signal,
    });
    const payload = parseVaultOutput(stdout);
    return { ok: payload.ok === true, exitCode: 0, payload };
  } catch (error) {
    const err = error as { stdout?: string; code?: number | string; killed?: boolean };
    const payload = typeof err.stdout === "string" ? parseVaultOutput(err.stdout) : {};
    const exitCode = typeof err.code === "number" ? err.code : 1;
    return { ok: false, exitCode, payload };
  }
}

export async function checkMacVaultCredentialStatus(
  accountKey: string,
  signal?: AbortSignal,
): Promise<MacVaultStatusResult> {
  const res = await execWorkflowVault(["status", accountKey], 15_000, signal);
  const p = res.payload as VaultErrorPayload;
  return {
    ok: res.ok && p.ready === true,
    ready: p.ready === true,
    status: typeof p.status === "string" ? p.status : res.ok ? "ready" : "blocked",
    accountKey,
    reason: typeof p.reason === "string" ? p.reason : typeof p.message === "string" ? p.message : undefined,
  };
}

export async function setupMacVaultCredential(
  accountKey: string,
  signal?: AbortSignal,
): Promise<MacVaultStatusResult> {
  const res = await execWorkflowVault(["setup", accountKey], 15 * 60_000, signal);
  const p = res.payload as VaultErrorPayload;
  if (!res.ok) {
    const msg = typeof p.message === "string" ? p.message : "macOS 钥匙串凭据录入未完成。";
    throw new Error(`waiting_login：${msg}`);
  }
  return {
    ok: true,
    ready: p.ready === true,
    status: typeof p.status === "string" ? p.status : "stored",
    accountKey,
  };
}

export async function getMacVaultChromeStatus(
  accountKey: string,
  signal?: AbortSignal,
): Promise<MacVaultChromeStatusResult> {
  const res = await execWorkflowVault(["chrome", "status", accountKey], 10_000, signal);
  const p = res.payload;
  if (!res.ok) {
    const msg = typeof p.message === "string" ? p.message : "无法检查独立 Chrome 状态。";
    throw new Error(`waiting_login：${msg}`);
  }
  return {
    ok: true,
    running: p.running === true,
    portOccupiedByOther: p.portOccupiedByOther === true,
    accountKey,
    port: Number(p.port ?? 0),
    pid: typeof p.pid === "number" ? p.pid : undefined,
    userDataDir: typeof p.userDataDir === "string" ? p.userDataDir : undefined,
    browser: typeof p.browser === "string" ? p.browser : undefined,
  };
}

export async function authenticateMacVaultSession(
  accountKey: string,
  options: {
    launchIfNeeded?: boolean;
    headless?: boolean;
    waitSeconds?: number;
    afterSubmitWaitSeconds?: number;
    targetUrl?: string;
    submitOnly?: boolean;
    signal?: AbortSignal;
  } = {},
): Promise<MacVaultAutoLoginResult> {
  const waitSec = options.waitSeconds ?? 25;
  const afterSubmitSec = options.afterSubmitWaitSeconds ?? 35;
  const args = [
    "auto-login",
    accountKey,
    "--wait",
    String(waitSec),
    "--after-submit-wait",
    String(afterSubmitSec),
  ];
  if (options.launchIfNeeded !== false) args.push("--launch-if-needed");
  if (options.headless) args.push("--headless");
  if (options.targetUrl) args.push("--target-url", options.targetUrl);
  if (options.submitOnly) args.push("--submit-only");

  const timeoutMs = (waitSec + afterSubmitSec + 30) * 1000;
  const res = await execWorkflowVault(args, timeoutMs, options.signal);
  const p = res.payload as VaultErrorPayload & Partial<MacVaultAutoLoginResult>;
  const acceptedStatus = p.status === "authenticated" || (options.submitOnly === true && p.status === "submitted");
  if (!res.ok || !acceptedStatus || typeof p.chromePort !== "number") {
    const code = typeof p.code === "string" ? p.code : "auto_login_failed";
    const msg = typeof p.message === "string" ? p.message : "macOS 钥匙串自动登录失败。";
    throw new Error(`waiting_login：${msg}（${code}）`);
  }
  return {
    ok: true,
    accountKey,
    label: String(p.label ?? accountKey),
    status: p.status === "submitted" ? "submitted" : "authenticated",
    authentication: p.authentication === "existing_session" ? "existing_session" : "macos_keychain_vault",
    verificationMode: String(p.verificationMode ?? "explicit_selector_or_url"),
    chromePort: p.chromePort,
    chromePid: Number(p.chromePid ?? 0),
    safeOriginPath: String(p.safeOriginPath ?? ""),
  };
}

export async function stopMacVaultChrome(accountKey: string): Promise<boolean> {
  const res = await execWorkflowVault(["chrome", "stop", accountKey], 15_000);
  return res.ok && res.payload.stopped === true;
}

/** Verify vault ownership and the live CDP listener before using an existing session. */
export async function assertMacChromeOwner(key: string, port: number, directory: string) {
  const state = await getMacVaultChromeStatus(key);
  if (!state.running || state.portOccupiedByOther || state.port !== port
      || state.userDataDir !== directory || !state.pid || state.pid !== await readChromeBrowserProcessId(port)) {
    throw new Error("waiting_login：钥匙串浏览器与账号、目录或端口绑定不一致。");
  }
  return state.pid;
}
