import { performance } from "node:perf_hooks";

import type { Frame, Page } from "playwright-core";

import { authenticateMacVaultSession, type MacVaultAutoLoginResult } from "../lib/jackyun/mac-vault";

/**
 * 天猫（阿里 NoCaptcha）「向右滑动验证」的自动处理。
 *
 * 只处理这一种：`#nc_1_n1z` 把手 + `#nc_1_n1t` 轨道、拖到最右端的全文滑块。
 * 它不是拼图缺口，也不处理短信、扫码、旋转、点选等其他验证。
 *
 * 从用户提供的 `小特天猫滑块/slider_assist.py`（2026-12-21）移植为 TypeScript，
 * 使用仓库现有的 playwright-core `Page`，不引入 Python 运行时。
 * 鼠标只走 Playwright `page.mouse`（CDP 可信输入），不 dispatch 合成 JS 事件。
 *
 * 返回很短的 dict（不落页面文字、不带 URL / cookie）：
 *   { status: "solved" | "failed" | "not_found", attempts, detail }
 * `failed` 表示看到了滑块但没拖过（或结果没等到），调用方应转人工；
 * `not_found` 表示当前没有这一种滑块，调用方保持原有处理。
 */

export const TMALL_SLIDER_HANDLE = "#nc_1_n1z";
export const TMALL_SLIDER_TRACK = "#nc_1_n1t";
export const TMALL_SLIDER_WRAPPER = "#nc_1_wrapper";

/** 一次拖动里按下的阶段目标时长（秒）与事件频率（次/秒）。 */
export const TMALL_SLIDER_DRAG_SECONDS = [0.62, 1.05] as const;
export const TMALL_SLIDER_DRAG_RATE = [38.0, 58.0] as const;
/** 松手后等 NoCaptcha 判定的上限（秒）。 */
export const TMALL_SLIDER_RESULT_WAIT_SEC = 10.0;

// Playwright JS evaluates a string as an expression (unlike Python, it does not call an arrow-function string).
const READ_WIDGET_JS = `(() => {
  const h = document.querySelector('#nc_1_n1z');
  const t = document.querySelector('#nc_1_n1t');
  const w = document.querySelector('#nc_1_wrapper');
  if (!h || !t) return null;
  const hr = h.getBoundingClientRect();
  const tr = t.getBoundingClientRect();
  const wr = w ? w.getBoundingClientRect() : null;
  const cs = window.getComputedStyle(h);
  const visible = hr.width > 0 && hr.height > 0
    && cs.display !== 'none' && cs.visibility !== 'hidden';
  const bodyText = document.body && document.body.innerText
    ? document.body.innerText.slice(0, 300) : '';
  return {x: hr.x, y: hr.y, w: hr.width, h: hr.height, track_w: tr.width,
          wx: wr ? wr.x : 0, wy: wr ? wr.y : 0, ww: wr ? wr.width : 0,
          wh: wr ? wr.height : 0, visible: visible, text: bodyText,
          cls: String(h.className || '')};
})()`;

const BODY_TEXT_JS = "document.body ? document.body.innerText.slice(0, 400) : ''";

const TMALL_SUCCESS_TEXT = ["验证通过", "验证成功", "验证完成"] as const;
const TMALL_FAIL_TEXT = ["验证失败", "点击框体重试", "点击重试", "click to retry", "something's wrong"] as const;
const TMALL_ERROR_CODE_RE = /error\s*[:：]\s*([A-Za-z0-9_-]+)/i;

/** 从「验证失败…(error:xxx)」里取失败码；没有就回空串。只取这个短标签，不回传整段文案。 */
export function tmallSliderErrorCode(text: string): string {
  return TMALL_ERROR_CODE_RE.exec(String(text ?? ""))?.[1] ?? "";
}

export type TmallSliderStatus = "solved" | "failed" | "not_found";
export type TmallSliderOutcome = "solved" | "failed" | "pending";

export type TmallSliderResult = {
  status: TmallSliderStatus;
  attempts: number;
  detail: string;
};

/** 与 Python `random` 模块同形的可注入随机源，方便单测固定轨迹。 */
export type TmallSliderRng = {
  random(): number;
  uniform(min: number, max: number): number;
  randint(min: number, max: number): number;
};

export type TmallSliderOptions = {
  /** 最多等多久让滑块出现（秒）。 */
  waitS?: number;
  /** 同一页面最多拖几次。 */
  maxAttempts?: number;
  /** 与 `now` 同一时钟的绝对截止时间（毫秒）。 */
  deadline?: number;
  rng?: TmallSliderRng;
  now?: () => number;
  sleep?: (milliseconds: number) => Promise<void>;
};

export type TmallSliderPage = Pick<Page, "frames" | "mouse" | "url">;
export type TmallSliderSolver = (page: TmallSliderPage, options?: TmallSliderOptions) => Promise<TmallSliderResult>;

type Sleep = (milliseconds: number) => Promise<void>;
type Clock = () => number;

const defaultRng: TmallSliderRng = {
  random: () => Math.random(),
  uniform: (min, max) => min + Math.random() * (max - min),
  randint: (min, max) => Math.floor(Math.random() * (max - min + 1)) + min,
};

const defaultSleep: Sleep = (milliseconds) => new Promise<void>((resolve) => setTimeout(resolve, milliseconds));
const monotonicNow: Clock = () => performance.now();

type RawWidget = {
  x?: unknown;
  y?: unknown;
  w?: unknown;
  h?: unknown;
  track_w?: unknown;
  wx?: unknown;
  wy?: unknown;
  ww?: unknown;
  wh?: unknown;
  visible?: unknown;
  text?: unknown;
  cls?: unknown;
};

type WidgetState = {
  x: number;
  y: number;
  w: number;
  h: number;
  track_w: number;
  wx: number;
  wy: number;
  ww: number;
  wh: number;
  text: string;
  cls: string;
};

function readWidget(frame: Frame): Promise<WidgetState | null> {
  return (async () => {
    let raw: unknown;
    try {
      raw = await frame.evaluate(READ_WIDGET_JS);
    } catch {
      return null; // frame 正在导航 / 被替换
    }
    if (!raw || typeof raw !== "object" || !(raw as RawWidget).visible) return null;
    const st = raw as RawWidget;
    const w = Number(st.w);
    const h = Number(st.h);
    const trackWidth = Number(st.track_w);
    let x = Number(st.x);
    let y = Number(st.y);
    let wx = Number(st.wx ?? 0);
    let wy = Number(st.wy ?? 0);
    if (![w, h, trackWidth, x, y, wx, wy].every(Number.isFinite)) return null;
    if (w <= 0 || h <= 0 || trackWidth - w <= 1) return null;
    let parent: Frame | null;
    try {
      parent = frame.parentFrame();
    } catch {
      return null;
    }
    if (parent !== null) {
      // getBoundingClientRect 在 iframe 里是 frame 自己的视口坐标，而 page.mouse
      // 吃的是主 frame 视口坐标；真天猫的滑块就在 havanalogin / punish iframe 里。
      try {
        const box = await (await frame.frameElement()).boundingBox();
        if (!box) return null;
        x += box.x;
        y += box.y;
        wx += box.x;
        wy += box.y;
      } catch {
        return null;
      }
    }
    const ww = Number(st.ww ?? 0);
    const wh = Number(st.wh ?? 0);
    return {
      x, y, w, h, track_w: trackWidth, wx, wy,
      ww: Number.isFinite(ww) ? ww : 0,
      wh: Number.isFinite(wh) ? wh : 0,
      text: String(st.text ?? ""),
      cls: String(st.cls ?? ""),
    };
  })();
}

async function findWidget(page: TmallSliderPage): Promise<{ frame: Frame; state: WidgetState } | null> {
  let frames: Frame[];
  try {
    frames = page.frames();
  } catch {
    return null;
  }
  for (const frame of frames) {
    const state = await readWidget(frame);
    if (state) return { frame, state };
  }
  return null;
}

/** 从控件文字/类名认 NoCaptcha 的结果：solved / failed / pending。 */
export function tmallSliderOutcomeText(text: string, cls = ""): TmallSliderOutcome {
  const normalizedText = String(text ?? "").toLowerCase();
  const normalizedClass = String(cls ?? "").toLowerCase();
  if (TMALL_FAIL_TEXT.some((item) => normalizedText.includes(item.toLowerCase()))) return "failed";
  // 真 nc.js 成功后把把手类名改成 nc_iconfont btn_ok（没有 "success" 字样）。
  if (TMALL_SUCCESS_TEXT.some((item) => normalizedText.includes(item.toLowerCase()))
    || normalizedClass.includes("success") || normalizedClass.includes("btn_ok")) return "solved";
  return "pending";
}

function outcomeOf(state: WidgetState): TmallSliderOutcome {
  return tmallSliderOutcomeText(state.text, state.cls);
}

async function frameOutcomeWithCode(frame: Frame): Promise<{ outcome: TmallSliderOutcome; code: string }> {
  const state = await readWidget(frame);
  if (state) {
    const out = outcomeOf(state);
    if (out !== "pending") return { outcome: out, code: tmallSliderErrorCode(state.text) };
  }
  let text = "";
  try {
    text = String(await frame.evaluate(BODY_TEXT_JS) ?? "");
  } catch {
    text = "";
  }
  return { outcome: tmallSliderOutcomeText(text), code: tmallSliderErrorCode(text) };
}

async function frameOutcome(frame: Frame): Promise<TmallSliderOutcome> {
  return (await frameOutcomeWithCode(frame)).outcome;
}

export type SliderTrackPoint = readonly [dx: number, dy: number, delaySeconds: number];

/**
 * 纯函数：把 `distance` 像素的拖动拆成 [(dx, dy, delay_s), ...]。
 * smoothstep 缓动 + y 轴小抖动 + 偶发 20~70ms 微停顿；约四成概率在末尾多推一点。
 * 不保证通过——能不能过由平台判。
 */
export function buildTrack(distance: number, rng: TmallSliderRng = defaultRng): SliderTrackPoint[] {
  if (!(distance > 0)) return [];
  const duration = rng.uniform(TMALL_SLIDER_DRAG_SECONDS[0], TMALL_SLIDER_DRAG_SECONDS[1]);
  const count = Math.max(6, Math.trunc(duration * rng.uniform(TMALL_SLIDER_DRAG_RATE[0], TMALL_SLIDER_DRAG_RATE[1])));
  const overshoot = rng.random() < 0.4 ? distance * rng.uniform(0.01, 0.12) : 0;
  const total = distance + overshoot;
  const phase = rng.uniform(0, Math.PI * 2);
  const amp = rng.uniform(0.6, 3.0);
  const track: Array<[number, number, number]> = [];
  for (let i = 1; i <= count; i += 1) {
    const t = i / count;
    const ease = t * t * (3 - 2 * t); // smoothstep
    const x = total * ease;
    const y = amp * Math.sin(i / 5.0 + phase) + rng.uniform(-0.8, 0.8);
    let delay = duration / count * rng.uniform(0.7, 1.3);
    if (i < count && rng.random() < 0.04) delay += rng.uniform(0.02, 0.07); // 偶发微停顿
    track.push([x, y, delay]);
  }
  const last = track[track.length - 1]!;
  track[track.length - 1] = [total, last[1], last[2]];
  return track;
}

async function approach(page: TmallSliderPage, sx: number, sy: number, rng: TmallSliderRng, sleep: Sleep) {
  // 先随意晃到把手附近再落下指针（不在把手上直接凭空按下）。
  const fx = sx - rng.uniform(60, 200);
  const fy = sy + rng.uniform(-80, 80);
  await page.mouse.move(fx, fy);
  await sleep(rng.uniform(0.04, 0.12) * 1000);
  const steps = rng.randint(4, 8);
  for (let i = 1; i <= steps; i += 1) {
    const t = i / steps;
    await page.mouse.move(
      fx + (sx - fx) * t + rng.uniform(-3, 3),
      fy + (sy - fy) * t + rng.uniform(-3, 3),
    );
    await sleep(rng.uniform(0.02, 0.07) * 1000);
  }
  await page.mouse.move(sx, sy);
  await sleep(rng.uniform(0.08, 0.28) * 1000);
}

function safePageUrl(page: TmallSliderPage): string | null {
  try {
    return page.url();
  } catch {
    return null;
  }
}

async function waitAfter(
  page: TmallSliderPage,
  initialFrame: Frame,
  deadline: number,
  urlBefore: string | null,
  now: Clock,
  sleep: Sleep,
): Promise<{ outcome: TmallSliderOutcome; code: string }> {
  // 松手后等判定。真页先显示「加载中...」，随后可能把 #nc_1_n1z 等节点整块换掉；
  // 控件暂时不见不能当成功，要靠文字/成功类认。frame 被销毁或页面回跳时由调用方
  // 再核验真实登录态，不能只凭这里的 solved 就认为已登录。
  let frame = initialFrame;
  const end = Math.min(deadline, now() + TMALL_SLIDER_RESULT_WAIT_SEC * 1000);
  while (now() < end) {
    await sleep(250);
    const out = await frameOutcomeWithCode(frame);
    if (out.outcome !== "pending") return out;
    const found = await findWidget(page);
    if (found) {
      frame = found.frame;
      const foundOutcome = outcomeOf(found.state);
      if (foundOutcome !== "pending") return { outcome: foundOutcome, code: tmallSliderErrorCode(found.state.text) };
      continue;
    }
    try {
      if (frame.isDetached()) return { outcome: "solved", code: "" };
    } catch {
      // 忽略：下一轮继续看页面状态。
    }
    if (urlBefore !== null && safePageUrl(page) !== urlBefore) return { outcome: "solved", code: "" };
  }
  return { outcome: "pending", code: "" };
}

async function attempt(
  page: TmallSliderPage,
  frame: Frame,
  state: WidgetState,
  deadline: number,
  rng: TmallSliderRng,
  now: Clock,
  sleep: Sleep,
): Promise<{ outcome: TmallSliderOutcome; code: string }> {
  const distance = state.track_w - state.w;
  const sx = state.x + state.w / 2.0;
  const sy = state.y + state.h / 2.0;
  await approach(page, sx, sy, rng, sleep);
  const track = buildTrack(distance, rng);
  if (!track.length || now() >= deadline) return { outcome: "pending", code: "" };
  await page.mouse.down();
  try {
    await sleep(rng.uniform(0.04, 0.12) * 1000);
    for (const [dx, dy, delay] of track) {
      if (now() >= deadline) return { outcome: "pending", code: "" };
      await page.mouse.move(sx + dx, sy + dy);
      if (delay > 0) await sleep(delay * 1000);
    }
    await sleep(rng.uniform(0.04, 0.16) * 1000);
  } finally {
    await page.mouse.up();
  }
  return await waitAfter(page, frame, deadline, safePageUrl(page), now, sleep);
}

async function retry(
  page: TmallSliderPage,
  previous: WidgetState,
  deadline: number,
  now: Clock,
  sleep: Sleep,
): Promise<{ frame: Frame; state: WidgetState } | null> {
  // 失败文案说「点击框体重试」：点拖动前的包装盒中间让它恢复，重新找到把手。
  if (!previous.ww || !previous.wh) return null;
  const cx = previous.wx + previous.ww / 2.0;
  const cy = previous.wy + previous.wh / 2.0;
  try {
    await page.mouse.click(cx, cy);
  } catch {
    return null;
  }
  const end = Math.min(deadline, now() + 3000);
  while (now() < end) {
    await sleep(200);
    const found = await findWidget(page);
    if (!found) continue;
    if (await frameOutcome(found.frame) !== "failed") return found;
  }
  return null;
}

/**
 * 看到天猫「向右滑动验证」就试拖；没有就 not_found。
 * 必须在拥有该 Page 的浏览器线程/事件循环上调用，不要跨线程共享 Playwright 对象。
 */
export async function trySolve(page: TmallSliderPage, options: TmallSliderOptions = {}): Promise<TmallSliderResult> {
  const rng = options.rng ?? defaultRng;
  const now = options.now ?? monotonicNow;
  const sleep = options.sleep ?? defaultSleep;
  const waitS = options.waitS ?? 0;
  const maxAttempts = options.maxAttempts ?? 2;
  const started = now();
  const deadline = options.deadline ?? started + waitS * 1000 + 4000 + 5000 * Math.max(1, maxAttempts);
  let found = await findWidget(page);
  if (!found && waitS > 0) {
    const end = Math.min(deadline, started + waitS * 1000);
    while (!found && now() < end) {
      await sleep(250);
      found = await findWidget(page);
    }
  }
  if (!found) return { status: "not_found", attempts: 0, detail: "" };

  let attempts = 0;
  const codes: string[] = [];
  let frame = found.frame;
  let state = found.state;
  while (attempts < Math.max(1, maxAttempts) && now() < deadline) {
    attempts += 1;
    const result = await attempt(page, frame, state, deadline, rng, now, sleep);
    if (result.code) codes.push(result.code);
    if (result.outcome === "solved") return { status: "solved", attempts, detail: "天猫向右滑动验证已通过" };
    if (result.outcome === "pending") break;
    if (attempts >= maxAttempts) break;
    const next = await retry(page, state, deadline, now, sleep);
    if (!next) break;
    frame = next.frame;
    state = next.state;
  }
  let detail = "天猫向右滑动验证未通过";
  if (codes.length) {
    const seen = [...new Set(codes)];
    detail += " (" + seen.map((code) => `error:${code}`).join(", ") + ")";
  }
  return { status: "failed", attempts, detail };
}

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
  options: { solve?: TmallSliderSolver } = {},
): Promise<TmallSliderAssistResult> {
  if (!isTmallVaultChallengeError(vaultError)) return { status: "not_applicable" };
  const slider = await (options.solve ?? trySolve)(page, { waitS: 2, maxAttempts: 2 });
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

/** 文案必须保留「滑块」二字：每日任务执行器据此归为 MANUAL_ACTION_CHALLENGE，而不是普通登录未确认。 */
export function tmallSliderFailureMessage(shopName?: string) {
  return `waiting_login：${shopName ? `${shopName} ` : ""}天猫登录滑块验证未通过，需要人工处理`;
}

export function tmallSliderUnconfirmedMessage(shopName?: string) {
  return `waiting_login：${shopName ? `${shopName} ` : ""}天猫登录滑块验证已通过但登录尚未确认，需要人工处理`;
}

export const tmallAlimamaSliderFailureMessage = "waiting_login：阿里妈妈登录出现天猫滑块验证且未通过，需要人工处理";

/**
 * 天猫千牛登录：先交给保管工具提交并判断登录态；只有它明确报 challenge_present
 * 时才尝试这一种全文滑块。不在调用保管工具前预拖动，避免干扰淘宝的静默风控判断。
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
  },
): Promise<TmallVaultLoginAttempt> {
  const solve = options.solveSlider ?? trySolve;
  try {
    const vault = await (options.signIn ?? authenticateMacVaultSession)(storeKey, options.vaultOptions);
    return { status: "vault_ok", vault };
  } catch (error) {
    const assisted = await assistTmallSliderAfterVaultChallenge(page, error, { solve });
    if (assisted.status === "failed") return { status: "slider_failed", slider: assisted.slider };
    if (assisted.status === "solved") return { status: "slider_solved", slider: assisted.slider };
    return { status: "vault_failed", error, ...(assisted.status === "not_found" ? { slider: assisted.slider } : {}) };
  }
}
