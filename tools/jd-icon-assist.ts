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
  type JdIconVisionResult,
  type JdSleep,
} from "./jd-captcha-vision";

/** 松手点击后等判定的上限（秒）。 */
export const JD_ICON_RESULT_WAIT_SEC = 7.0;
/** 失败后等下一题刷出的上限（秒）。 */
export const JD_ICON_REFRESH_WAIT_SEC = 4.0;

const JD_ICON_STATE_JS = `(() => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
  };
  const img = document.querySelector('#cpc_img');
  const overlay = document.querySelector('.cpc-img-overlay');
  const tip = document.querySelector('#captcha_dom .tip_pic');
  if (!visible(img) || !visible(overlay) || !visible(tip)) return null;
  const text = document.body ? (document.body.innerText || '') : '';
  if (text.indexOf('请点击上图中的') < 0 && text.indexOf('請點擊上圖中的') < 0) return null;
  if (!img.naturalWidth || !img.naturalHeight) return null;
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height};
  };
  return {
    img: {src: img.src, nw: img.naturalWidth, nh: img.naturalHeight, box: box(img)},
    overlay: {box: box(overlay)},
    tip: {src: tip.src, nw: tip.naturalWidth, nh: tip.naturalHeight, box: box(tip)}
  };
})()`;

const JD_REFRESH_JS = `(() => {
  const b = document.querySelector('#captcha_dom [aria-label="刷新"], #captcha_dom .jcap_refresh');
  if (b) b.click();
})()`;

type JdBox = { x: number; y: number; w: number; h: number };
type JdIconImage = { src: string; nw: number; nh: number; box: JdBox };
export type JdIconState = { img: JdIconImage; overlay: { box: JdBox }; tip: JdIconImage };

function finite(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : Number.NaN;
}

function readBox(value: unknown): JdBox | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const box = { x: finite(raw.x), y: finite(raw.y), w: finite(raw.w), h: finite(raw.h) };
  return Object.values(box).every(Number.isFinite) ? box : null;
}

function readImage(value: unknown): JdIconImage | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const nw = finite(raw.nw);
  const nh = finite(raw.nh);
  const box = readBox(raw.box);
  if (!(nw > 0) || !(nh > 0) || !box || !(box.w > 0) || !(box.h > 0)) return null;
  return { src: String(raw.src ?? ""), nw, nh, box };
}

async function readJdIconState(frame: Frame): Promise<JdIconState | null> {
  let raw: unknown;
  try {
    raw = await frame.evaluate(JD_ICON_STATE_JS);
  } catch {
    return null;
  }
  if (!raw || typeof raw !== "object") return null;
  const state = raw as Record<string, unknown>;
  const img = readImage(state.img);
  const tip = readImage(state.tip);
  const overlay = state.overlay && typeof state.overlay === "object"
    ? readBox((state.overlay as Record<string, unknown>).box) : null;
  if (!img || !tip || !overlay || !(overlay.w > 0) || !(overlay.h > 0)) return null;
  return { img, overlay: { box: overlay }, tip };
}

/** 所有 frame 里找第一张可见的「请点击上图中的：」。 */
export async function findJdIcon(page: Pick<JdCaptchaPage, "frames">): Promise<{ frame: Frame; state: JdIconState } | null> {
  let frames: Frame[];
  try {
    frames = page.frames();
  } catch {
    return null;
  }
  for (const frame of frames) {
    const state = await readJdIconState(frame);
    if (state) return { frame, state };
  }
  return null;
}

async function waitJdIconOutcome(
  page: JdCaptchaPage,
  urlBefore: string | null,
  deadline: number,
  now: JdClock,
  sleep: JdSleep,
): Promise<"solved" | "failed" | "pending"> {
  let goneAt: number | null = null;
  const end = Math.min(deadline, now() + JD_ICON_RESULT_WAIT_SEC * 1000);
  while (now() < end) {
    await sleep(200);
    const out = jdOutcomeText(await jdPageText(page));
    if (out === "failed") return "failed";
    if (out === "solved") {
      // 看到「验证成功」时弹窗/提示还在；等它收掉再回 solved，避免残留文案被当成未通过。
      const closeEnd = Math.min(end, now() + 2000);
      while (now() < closeEnd) {
        const found = await findJdIcon(page);
        if (!found) break;
        await sleep(100);
      }
      return "solved";
    }
    const found = await findJdIcon(page);
    if (!found) {
      if (goneAt === null) goneAt = now();
      if (jdSafePageUrl(page) !== urlBefore || now() - goneAt > 1200) return "solved";
    } else {
      goneAt = null;
    }
  }
  return "pending";
}

async function clickJdIconPoint(
  page: JdCaptchaPage,
  frame: Frame,
  state: JdIconState,
  point: { x: number; y: number },
  rng: JdCaptchaRng,
  sleep: JdSleep,
) {
  const img = state.img;
  const box = img.box;
  const scale = box.w / img.nw;
  const offset = await jdFrameOffset(frame);
  const x = offset.x + box.x + point.x * scale;
  const y = offset.y + box.y + point.y * scale;
  await page.mouse.move(x + rng.uniform(-18, 18), y + rng.uniform(-12, 12));
  await sleep(rng.uniform(0.04, 0.10) * 1000);
  await page.mouse.move(x, y);
  await sleep(rng.uniform(0.06, 0.14) * 1000);
  await page.mouse.click(x, y);
  return { x, y };
}

async function refreshJdIcon(
  page: JdCaptchaPage,
  frame: Frame,
  oldSrc: string,
  deadline: number,
  now: JdClock,
  sleep: JdSleep,
): Promise<{ frame: Frame; state: JdIconState } | null> {
  const end = Math.min(deadline, now() + JD_ICON_REFRESH_WAIT_SEC * 1000);
  let clicked = false;
  while (now() < end) {
    await sleep(250);
    const found = await findJdIcon(page);
    if (found && found.state.img.src !== oldSrc) return found;
    if (!clicked && now() > end - JD_ICON_REFRESH_WAIT_SEC * 1000 + 1200) {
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

/** 看到「请点击上图中的：」就定位图标点一下；没有就 not_found。 */
export async function trySolveJdIcon(page: JdCaptchaPage, options: JdCaptchaOptions = {}): Promise<JdCaptchaResult> {
  const rng = options.rng ?? defaultJdRng;
  const now = options.now ?? jdMonotonicNow;
  const sleep = options.sleep ?? jdSleep;
  const vision = options.vision ?? runJdVision;
  const waitS = options.waitS ?? 0;
  const maxAttempts = options.maxAttempts ?? 2;
  const started = now();
  const deadline = options.deadline ?? started + waitS * 1000 + JD_ICON_RESULT_WAIT_SEC * 1000 + 3000 * Math.max(1, maxAttempts);
  let found = await findJdIcon(page);
  if (!found && waitS > 0) {
    const end = Math.min(deadline, started + waitS * 1000);
    while (!found && now() < end) {
      await sleep(250);
      found = await findJdIcon(page);
    }
  }
  if (!found) return { status: "not_found", attempts: 0, detail: "" };

  let attempts = 0;
  let detail = "";
  while (attempts < Math.max(1, maxAttempts) && now() < deadline) {
    attempts += 1;
    let point: JdIconVisionResult;
    try {
      const mainPng = await fetchJdImageBytes(page, found.state.img.src);
      const tipPng = await fetchJdImageBytes(page, found.state.tip.src);
      point = await vision({
        action: "icon_locate",
        main_png_base64: mainPng.toString("base64"),
        tip_png_base64: tipPng.toString("base64"),
      }) as JdIconVisionResult;
    } catch (error) {
      return { status: "failed", attempts, detail: `京东点选图标识别异常：${jdErrorName(error)}` };
    }
    if (!point) {
      detail = "京东点选图标定位失败，未点击";
      break;
    }
    const urlBefore = jdSafePageUrl(page);
    await clickJdIconPoint(page, found.frame, found.state, point, rng, sleep);
    const out = await waitJdIconOutcome(page, urlBefore, deadline, now, sleep);
    if (out === "solved") return { status: "solved", attempts, detail: "京东点选图标已通过" };
    if (out === "pending") {
      detail = "京东点选图标后等不到判定";
      break;
    }
    if (attempts >= maxAttempts) break;
    const oldSrc = found.state.img.src;
    const next = await refreshJdIcon(page, found.frame, oldSrc, deadline, now, sleep);
    if (!next) {
      detail = "京东点选图标未通过，且没等到刷新";
      break;
    }
    found = next;
  }
  return { status: "failed", attempts, detail: detail || "京东点选图标未通过" };
}
