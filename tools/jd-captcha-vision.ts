import { spawn } from "node:child_process";
import { performance } from "node:perf_hooks";
import path from "node:path";
import { fileURLToPath } from "node:url";

import type { Frame, Page } from "playwright-core";

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const visionWorker = path.join(projectRoot, "tools", "slider_vision", "vision_worker.py");

export type JdCaptchaStatus = "solved" | "failed" | "not_found";
export type JdCaptchaResult = { status: JdCaptchaStatus; attempts: number; detail: string };
export type JdCaptchaRng = {
  random(): number;
  uniform(min: number, max: number): number;
  randint(min: number, max: number): number;
};
export type JdSleep = (milliseconds: number) => Promise<void>;
export type JdClock = () => number;

export type JdSliderVisionResult = { x0: number; y0: number } | null;
export type JdIconVisionResult = {
  x: number; y: number; score: number; rank_score: number; hist: number; scale: number;
} | null;
export type JdVisionRequest =
  | { action: "slide_match"; slot_png_base64: string; bg_png_base64: string; slot_width: number; slot_height: number }
  | { action: "icon_locate"; main_png_base64: string; tip_png_base64: string };
export type JdVisionResult = JdSliderVisionResult | JdIconVisionResult;
export type JdVisionRunner = (request: JdVisionRequest) => Promise<JdVisionResult>;

export type JdCaptchaPage = Pick<Page, "frames" | "mouse" | "url" | "request">;
export type JdCaptchaOptions = {
  waitS?: number;
  maxAttempts?: number;
  deadline?: number;
  rng?: JdCaptchaRng;
  now?: JdClock;
  sleep?: JdSleep;
  /** Tests inject a deterministic recognizer; production uses the local Python worker. */
  vision?: JdVisionRunner;
};

export const defaultJdRng: JdCaptchaRng = {
  random: () => Math.random(),
  uniform: (min, max) => min + Math.random() * (max - min),
  randint: (min, max) => Math.floor(Math.random() * (max - min + 1)) + min,
};
export const jdSleep: JdSleep = (milliseconds) => new Promise<void>((resolve) => setTimeout(resolve, milliseconds));
export const jdMonotonicNow: JdClock = () => performance.now();

/** Runtime venv is the Mac publish target; tests may point at an isolated venv. */
export function resolveSliderVisionPython() {
  return process.env.TERUISI_SLIDER_PYTHON?.trim()
    || path.join(projectRoot, ".runtime", "mac-pg-runtime", "venv", "bin", "python");
}

export async function runJdVision(
  request: JdVisionRequest,
  options: { python?: string; timeoutMs?: number } = {},
): Promise<JdVisionResult> {
  const python = options.python ?? resolveSliderVisionPython();
  const payload = JSON.stringify(request);
  return await new Promise<JdVisionResult>((resolve, reject) => {
    const child = spawn(python, [visionWorker], {
      cwd: projectRoot,
      env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    let stdout = "";
    let settled = false;
    const finish = (action: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      action();
    };
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      finish(() => reject(new Error("slider_vision_timeout")));
    }, options.timeoutMs ?? 30_000);
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      stdout += chunk;
      if (stdout.length > 1_000_000) {
        child.kill("SIGKILL");
        finish(() => reject(new Error("slider_vision_output_too_large")));
      }
    });
    child.stderr.on("data", () => { /* ddddocr/onnxruntime warnings are not logged or returned. */ });
    child.stdin.on("error", () => undefined);
    child.on("error", () => finish(() => reject(new Error("slider_vision_spawn_failed"))));
    child.on("close", (code) => {
      finish(() => {
        if (code !== 0) {
          reject(new Error(`slider_vision_exit_${code ?? "unknown"}`));
          return;
        }
        try {
          const parsed = JSON.parse(stdout.trim()) as { ok?: unknown; result?: unknown; error?: unknown };
          if (parsed?.ok !== true) {
            reject(new Error(`slider_vision_failed_${String(parsed?.error ?? "unknown").slice(0, 60)}`));
            return;
          }
          resolve((parsed.result ?? null) as JdVisionResult);
        } catch {
          reject(new Error("slider_vision_invalid_response"));
        }
      });
    });
    child.stdin.end(payload);
  });
}

/** data: URL 直接解码；http(s) 用页面同一条请求上下文带 cookie 拿。 */
export async function fetchJdImageBytes(page: Pick<Page, "request">, src: string): Promise<Buffer> {
  const value = String(src ?? "");
  if (value.startsWith("data:")) {
    const comma = value.indexOf(",");
    if (comma < 0) throw new Error("invalid_data_url");
    const head = value.slice(0, comma);
    const data = value.slice(comma + 1);
    if (/;base64/i.test(head)) return Buffer.from(data, "base64");
    const bytes: number[] = [];
    for (let index = 0; index < data.length; index += 1) {
      if (data[index] === "%" && index + 2 < data.length) {
        const hex = data.slice(index + 1, index + 3);
        if (/^[0-9a-fA-F]{2}$/.test(hex)) {
          bytes.push(Number.parseInt(hex, 16));
          index += 2;
          continue;
        }
      }
      bytes.push(data.charCodeAt(index) & 0xff);
    }
    return Buffer.from(bytes);
  }
  const response = await page.request.get(value);
  if (!response.ok()) throw new Error(`image_http_${response.status()}`);
  return Buffer.from(await response.body());
}

/** frame 内 getBoundingClientRect 的坐标 → 主 frame 视口坐标（鼠标用的那套）。 */
export async function jdFrameOffset(frame: Frame): Promise<{ x: number; y: number }> {
  let parent: Frame | null;
  try {
    parent = frame.parentFrame();
  } catch {
    return { x: 0, y: 0 };
  }
  if (parent === null) return { x: 0, y: 0 };
  try {
    const box = await (await frame.frameElement()).boundingBox();
    if (!box) return { x: 0, y: 0 };
    return { x: box.x, y: box.y };
  } catch {
    return { x: 0, y: 0 };
  }
}

const JD_SUCCESS_TEXT = ["验证成功", "验证通过"] as const;
const JD_FAIL_TEXT = ["没有对齐", "验证失败", "请再来一次", "请重试"] as const;

/** 只看文案判结果：solved / failed / ""。页面正文可能混着别的内容，用关键词认。 */
export function jdOutcomeText(text: string): "solved" | "failed" | "" {
  const value = String(text ?? "");
  if (JD_SUCCESS_TEXT.some((item) => value.includes(item))) return "solved";
  if (JD_FAIL_TEXT.some((item) => value.includes(item))) return "failed";
  return "";
}

export async function jdPageText(page: Pick<Page, "frames">): Promise<string> {
  let frames: Frame[];
  try {
    frames = page.frames();
  } catch {
    return "";
  }
  const out: string[] = [];
  for (const frame of frames) {
    try {
      const text = await frame.evaluate("(document.body && document.body.innerText || '').slice(0, 1200)");
      if (text) out.push(String(text));
    } catch {
      // frame 正在导航 / 被替换
    }
  }
  return out.join("\n");
}

export function jdSafePageUrl(page: Pick<Page, "url">): string | null {
  try {
    return page.url();
  } catch {
    return null;
  }
}

export function jdErrorName(error: unknown): string {
  return error instanceof Error && error.name ? error.name : "Error";
}
