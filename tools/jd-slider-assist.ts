import type { Frame } from "playwright-core";

import {
  defaultJdRng,
  fetchJdImageBytes,
  jdErrorName,
  jdFrameOffset,
  jdMonotonicNow,
  jdOutcomeText,
  jdPageText,
  jdSafePageUrl,
  jdSleep,
  runJdVision,
  type JdCaptchaOptions,
  type JdCaptchaPage,
  type JdCaptchaResult,
  type JdCaptchaRng,
  type JdClock,
  type JdSleep,
  type JdSliderVisionResult,
} from "./jd-captcha-vision";

/** 松手后等判定文字的上限（秒）。 */
export const JD_SLIDER_RESULT_WAIT_SEC = 7.0;
/** 失败后重新刷出下一题的上限（秒）。 */
export const JD_SLIDER_REFRESH_WAIT_SEC = 4.0;

/** 与现场 DOM 对拿过：实际命中的就是这个组件。 */
const JD_SLIDER_HANDLE_SELECTOR = "img.move-img, #slider, #slider-div";

const JD_SLIDER_STATE_JS = `((sel) => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden'
      && cs.opacity !== '0';
  };
  const main = document.querySelector('#main_img');
  const slot = document.querySelector('#slot_img');
  if (!visible(main) || !visible(slot)) return null;
  const handles = Array.from(document.querySelectorAll(sel || '')).filter(visible);
  if (!handles.length) return null;
  const h = handles[0];
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height};
  };
  return {
    main: {src: main.src, nw: main.naturalWidth, nh: main.naturalHeight, box: box(main)},
    slot: {src: slot.src, nw: slot.naturalWidth, nh: slot.naturalHeight, box: box(slot)},
    handle: {box: box(h)}
  };
})(${JSON.stringify(JD_SLIDER_HANDLE_SELECTOR)})`;

const JD_REFRESH_JS = `(() => {
  const b = document.querySelector('#captcha_dom [aria-label="刷新"], #captcha_dom .jcap_refresh');
  if (b) b.click();
})()`;

type JdBox = { x: number; y: number; w: number; h: number };
type JdImageState = { src: string; nw: number; nh: number; box: JdBox };
export type JdSliderState = { main: JdImageState; slot: JdImageState; handle: { box: JdBox } };

function finite(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : Number.NaN;
}

function readBox(value: unknown): JdBox | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const box = { x: finite(raw.x), y: finite(raw.y), w: finite(raw.w), h: finite(raw.h) };
  return Object.values(box).every(Number.isFinite) ? box : null;
}

function readImage(value: unknown): JdImageState | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const nw = finite(raw.nw);
  const nh = finite(raw.nh);
  const box = readBox(raw.box);
  if (!(nw > 0) || !(nh > 0) || !box || !(box.w > 0) || !(box.h > 0)) return null;
  return { src: String(raw.src ?? ""), nw, nh, box };
}

async function readJdSliderState(frame: Frame): Promise<JdSliderState | null> {
  let raw: unknown;
  try {
    raw = await frame.evaluate(JD_SLIDER_STATE_JS);
  } catch {
    return null; // frame 在导航 / 被替换
  }
  if (!raw || typeof raw !== "object") return null;
  const state = raw as Record<string, unknown>;
  const main = readImage(state.main);
  const slot = readImage(state.slot);
  const handle = state.handle && typeof state.handle === "object"
    ? readBox((state.handle as Record<string, unknown>).box) : null;
  if (!main || !slot || !handle || !(handle.w > 0) || !(handle.h > 0)) return null;
  return { main, slot, handle: { box: handle } };
}

/** 在所有 frame 里找第一套可见的 JD 拖拽拼图。 */
export async function findJdSlider(page: Pick<JdCaptchaPage, "frames">): Promise<{ frame: Frame; state: JdSliderState } | null> {
  let frames: Frame[];
  try {
    frames = page.frames();
  } catch {
    return null;
  }
  for (const frame of frames) {
    const state = await readJdSliderState(frame);
    if (state) return { frame, state };
  }
  return null;
}

/** 背景图原始像素 → 页面 CSS 像素下的位移（含当前已经拖过的偏移）。 */
export function jdSliderCssDelta(state: JdSliderState, x0: number) {
  const main = state.main;
  const scale = main.box.w / main.nw;
  const targetX = x0 * scale;
  const current = state.slot.box.x - main.box.x;
  return targetX - current;
}

export type JdSliderTrackPoint = readonly [dx: number, dy: number, delaySeconds: number];

/**
 * 三次贝塞尔（P1/P2 随机偏置）+ smoothstep 采样：起步慢、中段快、收尾慢。
 * x 单调不减且末点精确到 distance（京东的 list 末项就是位移答案）。
 */
export function buildJdSliderTrack(distance: number, rng: JdCaptchaRng = defaultJdRng): JdSliderTrackPoint[] {
  if (!(distance > 0)) return [];
  const n = rng.randint(45, 90);
  const x3 = distance;
  const y3 = rng.uniform(-1.5, 1.5);
  const x1 = x3 * rng.uniform(0.18, 0.30);
  const y1 = rng.uniform(-6.0, 6.0);
  const x2 = x3 * rng.uniform(0.72, 0.88);
  const y2 = rng.uniform(-5.0, 2.0);
  const track: Array<[number, number, number]> = [];
  const pauseAt = new Set([
    rng.randint(4, Math.max(5, Math.floor(n / 3))),
    rng.randint(Math.max(6, Math.floor(n / 3)), Math.max(7, Math.floor(2 * n / 3))),
  ]);
  for (let i = 1; i <= n; i += 1) {
    const s = i / n;
    const t = s * s * (3 - 2 * s); // smoothstep：两端密、中间快
    const u = 1 - t;
    const x = 3 * u * u * t * x1 + 3 * u * t * t * x2 + t ** 3 * x3;
    const y = 3 * u * u * t * y1 + 3 * u * t * t * y2 + t ** 3 * y3;
    let delay = rng.uniform(0.010, 0.024);
    if (pauseAt.has(i) && i < n) delay += rng.uniform(0.030, 0.070);
    track.push([i === n ? x : Math.round(x * 10) / 10, Math.round(y * 10) / 10, delay]);
  }
  const last = track[track.length - 1]!;
  track[track.length - 1] = [x3, Math.round(y3 * 10) / 10, last[2]];
  return track;
}

async function waitJdSliderOutcome(
  page: JdCaptchaPage,
  urlBefore: string | null,
  deadline: number,
  now: JdClock,
  sleep: JdSleep,
): Promise<"solved" | "failed" | "pending"> {
  let goneAt: number | null = null;
  const end = Math.min(deadline, now() + JD_SLIDER_RESULT_WAIT_SEC * 1000);
  while (now() < end) {
    await sleep(200);
    const out = jdOutcomeText(await jdPageText(page));
    if (out) return out;
    const found = await findJdSlider(page);
    if (!found) {
      if (goneAt === null) goneAt = now();
      if (jdSafePageUrl(page) !== urlBefore || now() - goneAt > 1200) return "solved";
    } else {
      goneAt = null;
    }
  }
  return "pending";
}

async function dragJdSlider(
  page: JdCaptchaPage,
  frame: Frame,
  state: JdSliderState,
  distance: number,
  deadline: number,
  rng: JdCaptchaRng,
  now: JdClock,
  sleep: JdSleep,
): Promise<"solved" | "failed" | "pending"> {
  const hb = state.handle.box;
  const offset = await jdFrameOffset(frame);
  const sx = offset.x + hb.x + hb.w * rng.uniform(0.42, 0.58);
  const sy = offset.y + hb.y + hb.h * rng.uniform(0.42, 0.58);
  const urlBefore = jdSafePageUrl(page);

  // 先靠近再按下：不在把手上凭空出现一次 mousedown。
  await page.mouse.move(sx - rng.uniform(35, 110), sy + rng.uniform(-24, 24));
  await sleep(rng.uniform(0.05, 0.12) * 1000);
  await page.mouse.move(sx + rng.uniform(-1, 1), sy + rng.uniform(-1, 1));
  await sleep(rng.uniform(0.08, 0.18) * 1000);
  await page.mouse.down();
  try {
    await sleep(rng.uniform(0.09, 0.16) * 1000); // 按下后的停顿
    for (const [dx, dy, delay] of buildJdSliderTrack(distance, rng)) {
      if (now() >= deadline) break;
      await page.mouse.move(sx + dx, sy + dy);
      await sleep(delay * 1000);
    }
    await page.mouse.move(sx + distance, sy + rng.uniform(-0.8, 0.8));
    await sleep(rng.uniform(0.04, 0.10) * 1000);
  } finally {
    await page.mouse.up();
  }
  return await waitJdSliderOutcome(page, urlBefore, deadline, now, sleep);
}

async function refreshJdSlider(
  page: JdCaptchaPage,
  frame: Frame,
  oldSrc: string,
  deadline: number,
  now: JdClock,
  sleep: JdSleep,
): Promise<{ frame: Frame; state: JdSliderState } | null> {
  const end = Math.min(deadline, now() + JD_SLIDER_REFRESH_WAIT_SEC * 1000);
  let clicked = false;
  while (now() < end) {
    await sleep(250);
    const found = await findJdSlider(page);
    if (found && found.state.main.src !== oldSrc) return found;
    if (!clicked && now() > end - JD_SLIDER_REFRESH_WAIT_SEC * 1000 + 1200) {
      clicked = true;
      try {
        await frame.evaluate(JD_REFRESH_JS);
      } catch {
        // 刷新按钮不存在或 frame 已变化，继续等到超时。
      }
    }
  }
  return null;
}

/** 看到京东「拖动箭头填充拼图」就试拖；没有就 not_found。 */
export async function trySolveJdSlider(page: JdCaptchaPage, options: JdCaptchaOptions = {}): Promise<JdCaptchaResult> {
  const rng = options.rng ?? defaultJdRng;
  const now = options.now ?? jdMonotonicNow;
  const sleep = options.sleep ?? jdSleep;
  const vision = options.vision ?? runJdVision;
  const waitS = options.waitS ?? 0;
  const maxAttempts = options.maxAttempts ?? 2;
  const started = now();
  const deadline = options.deadline ?? started + waitS * 1000 + JD_SLIDER_RESULT_WAIT_SEC * 1000 + 3000 * Math.max(1, maxAttempts);
  let found = await findJdSlider(page);
  if (!found && waitS > 0) {
    const end = Math.min(deadline, started + waitS * 1000);
    while (!found && now() < end) {
      await sleep(250);
      found = await findJdSlider(page);
    }
  }
  if (!found) return { status: "not_found", attempts: 0, detail: "" };

  let attempts = 0;
  let detail = "";
  while (attempts < Math.max(1, maxAttempts) && now() < deadline) {
    attempts += 1;
    let background: Buffer;
    let piece: Buffer;
    let recognized: JdSliderVisionResult;
    try {
      background = await fetchJdImageBytes(page, found.state.main.src);
      piece = await fetchJdImageBytes(page, found.state.slot.src);
      recognized = await vision({
        action: "slide_match",
        slot_png_base64: piece.toString("base64"),
        bg_png_base64: background.toString("base64"),
        slot_width: found.state.slot.nw,
        slot_height: found.state.slot.nh,
      }) as JdSliderVisionResult;
    } catch (error) {
      return { status: "failed", attempts, detail: `京东拼图取图/识别异常：${jdErrorName(error)}` };
    }
    if (!recognized) return { status: "failed", attempts, detail: "京东拼图缺口识别不可信，未拖动" };
    const { x0, y0 } = recognized;
    if (Math.abs(y0) > 4) return { status: "failed", attempts, detail: "京东拼图缺口 y 对不上，未拖动" };
    let distance: number;
    try {
      distance = jdSliderCssDelta(found.state, x0);
    } catch {
      return { status: "failed", attempts, detail: "京东拼图位移换算失败" };
    }
    const maxDistance = found.state.main.box.w - found.state.slot.box.w;
    if (distance <= 2 || distance > maxDistance + 2) {
      return { status: "failed", attempts, detail: `京东拼图位移越界（${distance.toFixed(1)}px）` };
    }

    const out = await dragJdSlider(page, found.frame, found.state, distance, deadline, rng, now, sleep);
    if (out === "solved") return { status: "solved", attempts, detail: "京东拖动箭头填充拼图已通过" };
    if (out === "pending") {
      detail = "京东拼图松手后等不到判定";
      break;
    }
    if (attempts >= maxAttempts) break;
    const oldSrc = found.state.main.src;
    const next = await refreshJdSlider(page, found.frame, oldSrc, deadline, now, sleep);
    if (!next) {
      detail = "京东拼图未通过，且没等到刷新";
      break;
    }
    found = next;
  }
  return { status: "failed", attempts, detail: detail || "京东拖动箭头填充拼图未通过" };
}
