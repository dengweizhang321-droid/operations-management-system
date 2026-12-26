import type { Page } from "playwright-core";

import {
  jdMonotonicNow,
  type JdCaptchaOptions,
  type JdCaptchaResult,
} from "./jd-captcha-vision";
import { findJdIcon, trySolveJdIcon } from "./jd-icon-assist";
import { findJdSlider, trySolveJdSlider } from "./jd-slider-assist";

export type JdLoginCaptchaResult = {
  status: "solved" | "failed" | "not_found";
  slider: JdCaptchaResult;
  icon: JdCaptchaResult;
  detail: string;
};

export type JdLoginCaptchaOptions = JdCaptchaOptions & {
  /** 拼图通过后京东可能接着弹图标点选；给它一个短的等待窗口。 */
  iconWaitS?: number;
};

/** 只探测当前 DOM，不等待、不拖动；用于区分京东 jcap 与其他验证码。 */
export async function hasJdCaptcha(page: Page): Promise<boolean> {
  return Boolean(await findJdSlider(page)) || Boolean(await findJdIcon(page));
}

/**
 * 京东登录验证：先拼图、后图标点选。拼图没过时页面也可能换成点选题，所以两个都试。
 * 只有至少一种通过且没有失败项才算 solved；其他验证码返回 not_found。
 */
export async function solveJdLoginCaptcha(page: Page, options: JdLoginCaptchaOptions = {}): Promise<JdLoginCaptchaResult> {
  const now = options.now ?? jdMonotonicNow;
  const deadline = options.deadline ?? now() + 30_000;
  const maxAttempts = options.maxAttempts ?? 2;
  const slider = await trySolveJdSlider(page, {
    ...options,
    waitS: options.waitS ?? 2,
    maxAttempts,
    deadline,
  });
  const icon = await trySolveJdIcon(page, {
    ...options,
    waitS: options.iconWaitS ?? 3,
    maxAttempts,
    deadline,
  });
  let status: JdLoginCaptchaResult["status"];
  if (icon.status === "solved") status = "solved";
  else if (slider.status === "solved" && icon.status === "not_found") status = "solved";
  else if (slider.status === "failed" || icon.status === "failed") status = "failed";
  else status = "not_found";
  const detail = [slider, icon]
    .filter((result) => result.status !== "not_found")
    .map((result) => `${result.status}:${result.detail}`)
    .join("; ");
  return { status, slider, icon, detail };
}
