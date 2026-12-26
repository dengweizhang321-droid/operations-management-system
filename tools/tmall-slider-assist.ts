import { spawn } from "node:child_process";
import path from "node:path";

import type { Page } from "playwright-core";

import { authenticateMacVaultSession, type MacVaultAutoLoginResult } from "../lib/jackyun/mac-vault";
import { resolveSliderVisionPython, sliderVisionProjectRoot } from "./slider-vision-python";

/**
 * 天猫登录滑块适配器。
 *
 * 滑块本身直接运行新包里的最新 `tools/slider_vision/slider_assist.py`（原样保留），
 * 由 `tmall_slider_runner.py` 通过店铺 Chrome 的 loopback CDP 端口接管现有页面。
 * 本文件只负责：启动 runner、解析短 JSON、把保管工具的 challenge_present 接到滑块上。
 * 旧的 TypeScript 滑块实现已移除。
 */

const tmallSliderRunner = path.join(sliderVisionProjectRoot, "tools", "slider_vision", "tmall_slider_runner.py");

export type TmallSliderStatus = "solved" | "failed" | "not_found";
export type TmallSliderResult = {
  status: TmallSliderStatus;
  attempts: number;
  detail: string;
};
export type TmallSliderPage = Pick<Page, "url">;
export type TmallSliderOptions = {
  /** 店铺 Chrome 的 loopback CDP 端口；由受控店铺注册表提供。 */
  debugPort?: number;
  waitS?: number;
  maxAttempts?: number;
  /** Tests may point at a fake executable; production uses the runtime venv. */
  python?: string;
  timeoutMs?: number;
};
export type TmallSliderSolver = (page: TmallSliderPage, options?: TmallSliderOptions) => Promise<TmallSliderResult>;

function failedResult(detail: string): TmallSliderResult {
  return { status: "failed", attempts: 0, detail };
}

/** 调用最新 slider_assist.py；没有可用端口或没有该滑块时返回 not_found，由调用方保持原处理。 */
export async function trySolve(page: TmallSliderPage, options: TmallSliderOptions = {}): Promise<TmallSliderResult> {
  const port = options.debugPort;
  if (!Number.isInteger(port) || port! <= 0 || port! > 65_535) return { status: "not_found", attempts: 0, detail: "" };
  let targetUrl = "";
  try {
    targetUrl = page.url();
  } catch {
    targetUrl = "";
  }
  const python = options.python ?? resolveSliderVisionPython();
  const args = [
    tmallSliderRunner,
    "--port", String(port),
    "--wait-s", String(options.waitS ?? 0),
    "--max-attempts", String(options.maxAttempts ?? 2),
  ];
  if (targetUrl) args.push("--target-url", targetUrl);
  return await new Promise<TmallSliderResult>((resolve) => {
    const child = spawn(python, args, {
      cwd: sliderVisionProjectRoot,
      env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    let stdout = "";
    let settled = false;
    const finish = (result: TmallSliderResult) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      finish(failedResult("天猫滑块处理超时"));
    }, options.timeoutMs ?? 30_000);
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      stdout += chunk;
      if (stdout.length > 100_000) {
        child.kill("SIGKILL");
        finish(failedResult("天猫滑块处理响应异常"));
      }
    });
    child.stderr.on("data", () => { /* patchright/slider warnings are not logged or returned. */ });
    child.on("error", () => finish(failedResult("天猫滑块处理不可用")));
    child.on("close", (code) => {
      if (code !== 0) {
        finish(failedResult("天猫滑块处理异常"));
        return;
      }
      try {
        const parsed = JSON.parse(stdout.trim()) as { ok?: unknown; result?: Partial<TmallSliderResult> };
        const status = String(parsed?.result?.status ?? "");
        if (parsed?.ok !== true || !["solved", "failed", "not_found"].includes(status)) {
          finish(failedResult("天猫滑块处理异常"));
          return;
        }
        finish({
          status: status as TmallSliderStatus,
          attempts: Number.isInteger(parsed.result?.attempts) ? Number(parsed.result?.attempts) : 0,
          detail: String(parsed.result?.detail ?? ""),
        });
      } catch {
        finish(failedResult("天猫滑块处理异常"));
      }
    });
  });
}

/** 文案必须保留「滑块」二字：每日任务执行器据此归为 MANUAL_ACTION_CHALLENGE，而不是普通登录未确认。 */
export function tmallSliderFailureMessage(shopName?: string) {
  return `waiting_login：${shopName ? `${shopName} ` : ""}天猫登录滑块验证未通过，需要人工处理`;
}

export function tmallSliderUnconfirmedMessage(shopName?: string) {
  return `waiting_login：${shopName ? `${shopName} ` : ""}天猫登录滑块验证已通过但登录尚未确认，需要人工处理`;
}

export const tmallAlimamaSliderFailureMessage = "waiting_login：阿里妈妈登录出现天猫滑块验证且未通过，需要人工处理";

/** 保管工具返回的 challenge_present 才是滑块可能出现的信号；其他错误原样保留。 */
export function isTmallVaultChallengeError(error: unknown): boolean {
  return error instanceof Error && /needs_human:challenge_present|（challenge_present）/.test(error.message);
}

export type TmallSliderAssistResult =
  | { status: "not_applicable" }
  | { status: "not_found"; slider: TmallSliderResult }
  | { status: "solved"; slider: TmallSliderResult }
  | { status: "failed"; slider: TmallSliderResult };

/**
 * 保管工具报 challenge_present 后，只尝试这一种全文滑块。
 * not_found 表示是别的验证（拼图/短信/扫码等），调用方继续按原规则转人工。
 */
export async function assistTmallSliderAfterVaultChallenge(
  page: TmallSliderPage,
  vaultError: unknown,
  options: { solve?: TmallSliderSolver; debugPort?: number } = {},
): Promise<TmallSliderAssistResult> {
  if (!isTmallVaultChallengeError(vaultError)) return { status: "not_applicable" };
  const slider = await (options.solve ?? trySolve)(page, { waitS: 2, maxAttempts: 2, debugPort: options.debugPort });
  if (slider.status === "solved") return { status: "solved", slider };
  if (slider.status === "failed") return { status: "failed", slider };
  return { status: "not_found", slider };
}

export type TmallVaultLoginAttempt =
  | { status: "vault_ok"; vault: MacVaultAutoLoginResult }
  | { status: "slider_solved"; slider: TmallSliderResult }
  | { status: "slider_failed"; slider: TmallSliderResult }
  | { status: "vault_failed"; error: unknown; slider?: TmallSliderResult };

export type TmallVaultLoginOptions = NonNullable<Parameters<typeof authenticateMacVaultSession>[1]>;

/**
 * 天猫千牛登录：先交给保管工具提交并判断登录态；只有它明确报 challenge_present
 * 时才调用最新 slider_assist.py。不在调用保管工具前预拖动，避免干扰淘宝的静默风控判断。
 * 保管工具报 challenge_present 后绝不再调用保管工具，避免密码被二次提交；若滑块
 * 出现在凭据提交之前、保管工具因此没有提交，本次只清除滑块，不重新提交密码。
 * 调用方必须继续核验真实登录态（进入千牛/店铺身份）。
 */
export async function runTmallVaultLoginWithSlider(
  page: TmallSliderPage,
  storeKey: string,
  options: {
    vaultOptions: TmallVaultLoginOptions;
    signIn?: typeof authenticateMacVaultSession;
    solveSlider?: TmallSliderSolver;
    debugPort?: number;
  },
): Promise<TmallVaultLoginAttempt> {
  const solve = options.solveSlider ?? trySolve;
  try {
    const vault = await (options.signIn ?? authenticateMacVaultSession)(storeKey, options.vaultOptions);
    return { status: "vault_ok", vault };
  } catch (error) {
    const assisted = await assistTmallSliderAfterVaultChallenge(page, error, { solve, debugPort: options.debugPort });
    if (assisted.status === "failed") return { status: "slider_failed", slider: assisted.slider };
    if (assisted.status === "solved") return { status: "slider_solved", slider: assisted.slider };
    return { status: "vault_failed", error, ...(assisted.status === "not_found" ? { slider: assisted.slider } : {}) };
  }
}
