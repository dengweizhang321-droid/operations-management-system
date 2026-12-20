import { createHash } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";

import type { BrowserContext, Page } from "playwright-core";

import { connectChromeBrowser } from "../lib/jackyun/cdp-client";
import { writeJsonAtomic } from "../lib/jackyun/json-file";

/** What this computer knows about one store's Qianniu login. Never holds a
 * cookie, an account name or a password: `session` is a one-way digest that only
 * tells one login from the next. */
export type TmallSessionState = {
  version: 1; storeKey: string;
  session: string;
  /** The latest moment this login can have started no earlier than; null when unknown. */
  loginAt: string | null;
  lastSeenAt: string;
  /** The login for which an early renewal was already tried; it is never tried twice. */
  renewalTriedFor?: string;
  lastRefusal?: { at: string; message: string };
};

/** A Qianniu login lasted up to 2 d 22 h and was gone after 3 d 10 h (2026-12).
 * The daily run is 24 h apart, so a login this old would not safely reach the
 * next-but-one run. */
export const tmallSessionRenewalAgeMs = 40 * 3_600_000;

export function tmallSessionStatePath(root: string, storeKey: string) {
  if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(storeKey)) throw new Error("天猫店铺键无效");
  return path.join(root, ".runtime", "tmall-session", `${storeKey}.json`);
}

export async function readTmallSessionState(root: string, storeKey: string): Promise<TmallSessionState | null> {
  try {
    const value = JSON.parse(await readFile(tmallSessionStatePath(root, storeKey), "utf8")) as TmallSessionState;
    return value?.version === 1 && value.storeKey === storeKey && typeof value.session === "string" ? value : null;
  } catch { return null; } // Missing or damaged: the login counts as one of unknown age.
}

async function save(root: string, state: TmallSessionState) {
  const file = tmallSessionStatePath(root, state.storeKey);
  await mkdir(path.dirname(file), { recursive: true });
  await writeJsonAtomic(file, state);
}

/** Taobao issues a new `csg` at every login and keeps it until the next one. */
export async function readTmallSessionDigest(context: Pick<BrowserContext, "cookies">) {
  const cookies = await context.cookies("https://myseller.taobao.com/");
  const value = cookies.find(cookie => cookie.name === "csg")?.value;
  return value ? createHash("sha256").update(value).digest("hex") : null;
}

/** The same digest, read from a window a person uses. Null when the login cannot be told. */
export async function readTmallWindowSessionDigest(port: number) {
  const browser = await connectChromeBrowser(port);
  try {
    const { cookies } = await browser.send<{ cookies?: Array<{ name: string; value: string; domain: string }> }>("Storage.getCookies", {}, 5_000);
    const value = cookies?.find(cookie => cookie.name === "csg" && ["taobao.com", "myseller.taobao.com"].includes(cookie.domain.replace(/^\./, "")))?.value;
    return value ? createHash("sha256").update(value).digest("hex") : null;
  } finally { browser.close(); }
}

/** Records the login in use. A login first met now may be as old as the last
 * time the previous one was seen, so that older moment is kept. */
export async function observeTmallSession(root: string, storeKey: string, session: string, signedInNow: boolean, now = new Date()) {
  const previous = await readTmallSessionState(root, storeKey);
  const same = previous?.session === session;
  await save(root, {
    version: 1, storeKey, session,
    loginAt: signedInNow ? now.toISOString() : same ? previous.loginAt : previous?.lastSeenAt ?? null,
    lastSeenAt: now.toISOString(),
    ...(previous?.renewalTriedFor ? { renewalTriedFor: previous.renewalTriedFor } : {}),
    ...(previous?.lastRefusal ? { lastRefusal: previous.lastRefusal } : {}),
  });
}

export function tmallSessionRenewalDue(state: TmallSessionState | null, now = new Date()) {
  if (!state || state.renewalTriedFor === state.session) return false;
  return state.loginAt === null || now.getTime() - Date.parse(state.loginAt) >= tmallSessionRenewalAgeMs;
}

/** The saved password was already submitted once for this old login, and nobody has signed in since. */
export function tmallSessionRenewalWaiting(state: TmallSessionState | null, now = new Date()) {
  return !!state && state.renewalTriedFor === state.session
    && (state.loginAt === null || now.getTime() - Date.parse(state.loginAt) >= tmallSessionRenewalAgeMs);
}

export async function markTmallSessionRenewalTried(root: string, storeKey: string) {
  const state = await readTmallSessionState(root, storeKey);
  if (state) await save(root, { ...state, renewalTriedFor: state.session });
}

const refusalLine = /错误|不正确|不存在|失败|频繁|受限|锁定|冻结|异常|验证/;
const explicitPassword = /账密错误|密码[^\s]{0,6}(?:错误|不正确)|(?:账[号户]|会员|用户)名?[^\s]{0,6}(?:不存在|错误|不正确)/;

/** The one line of a login page that says why it refused, without any digits. */
export function tmallRefusalMessage(texts: readonly string[]) {
  const line = texts.flatMap(text => text.split(/\n+/)).map(item => item.replace(/\s+/g, " ").trim())
    .find(item => item.length > 0 && item.length <= 60 && refusalLine.test(item));
  return line ? line.replace(/\d/g, "*") : null;
}

/** Turns the vault tool's single "credential_rejected" back into what the page
 * said. The tool uses it for a plain 登录失败 too, which is no reason to ask
 * anyone for a new password. Other failures pass through unchanged. */
export async function describeTmallLoginRefusal(root: string, storeKey: string, page: Pick<Page, "frames">, error: unknown, now = new Date()): Promise<unknown> {
  const texts = await Promise.all(page.frames().map(frame => frame.evaluate(() => document.body?.innerText ?? "").catch(() => "")));
  const message = tmallRefusalMessage(texts);
  if (message) {
    const state = await readTmallSessionState(root, storeKey);
    await save(root, { ...(state ?? { version: 1, storeKey, session: "", loginAt: null, lastSeenAt: now.toISOString() }),
      lastRefusal: { at: now.toISOString(), message } }).catch(() => undefined);
  }
  if (!(error instanceof Error) || !/credential_rejected/.test(error.message) || !message || explicitPassword.test(message)) return error;
  return new Error("waiting_login：平台提示登录失败，没有说明账号或密码有误（login_refused）");
}
