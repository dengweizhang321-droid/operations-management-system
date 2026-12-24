"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { requestJson, type JsonValue } from "@/lib/http/api-client";

export type AiBrowserStatus = { configured: boolean; reachable: boolean; enabled: boolean; running: boolean; busy: boolean };
export const AI_BROWSER_ENDPOINT = "/api/ai/browser-settings";
export const AI_BROWSER_TIP = "本轮允许 AI 在专用浏览器里打开网页、搜索、翻页；提交、发送、删除等会先请你确认；不付款、不填密码";
const AUTO_TIP = "AI 需要时会自己打开网页，可以搜索、翻页；提交、发送、删除等会先请你确认；不付款、不填密码。点一下可在本对话关闭";
const OFF_TIP = "本对话不使用浏览器。点一下恢复自动";
const FULL_AUTO_OFF_TIP = "全程自动授权的对话默认不用浏览器，避免网页内容影响自动操作。点一下只对下一条消息生效";
const UNREACHABLE: AiBrowserStatus = { configured: false, reachable: false, enabled: false, running: false, busy: false };

export const BROWSER_TOOL_LABELS: Record<string, string> = {
  browser_open: "打开网页", browser_read: "阅读网页", browser_screenshot: "网页截图", browser_tabs: "查看标签页", browser_act: "操作网页",
};
/** Pi reports the tool in data.name; Codex in data.tool under name "system_tool". */
export function browserToolName(data: Record<string, unknown>): string | null {
  const name = data.name === "system_tool" ? data.tool : data.name;
  return typeof name === "string" && Object.hasOwn(BROWSER_TOOL_LABELS, name) ? name : null;
}

const BANNER_CODES = ["browser_needs_login", "browser_needs_verification", "browser_busy", "browser_url_blocked", "browser_action_forbidden"] as const;
/** Results of a confirmed or declined card: shown as process steps, never in the banner. */
const RESULT_CODES = ["browser_action_done", "browser_action_failed", "browser_action_rejected"];
export type BrowserNoticeCode = (typeof BANNER_CODES)[number];
const isBannerNotice = (data: Record<string, unknown>) => BANNER_CODES.includes(data.code as BrowserNoticeCode);
/** Any browser notice: its `message` is a sentence to show in place of the code. */
export function isBrowserNotice(data: Record<string, unknown>) {
  return isBannerNotice(data) || RESULT_CODES.includes(data.code as string);
}

/** The user's choice for this conversation; null = not chosen. */
export type BrowserChoice = boolean | null;
/** Automatic by default, except in a full-auto conversation: page content is untrusted and writes there are not confirmed. */
export function browserWanted(choice: BrowserChoice, fullAuto: boolean) {
  return choice ?? !fullAuto;
}
export function toggleBrowserChoice(choice: BrowserChoice, fullAuto: boolean): BrowserChoice {
  if (browserWanted(choice, fullAuto)) return fullAuto ? null : false;
  return fullAuto ? true : null;
}
/** "Off" lasts for the conversation; "on" set in a full-auto conversation covers one message. */
export function browserChoiceAfterSend(choice: BrowserChoice): BrowserChoice {
  return choice === false ? false : null;
}
export function browserSwitch({ choice, fullAuto, reason }: { choice: BrowserChoice; fullAuto: boolean; reason: string }) {
  const on = !reason && browserWanted(choice, fullAuto);
  if (reason) return { on, label: "浏览器", title: reason };
  if (fullAuto) return { on, label: "本轮浏览器", title: on ? AI_BROWSER_TIP : FULL_AUTO_OFF_TIP };
  return on ? { on, label: "浏览器：自动", title: AUTO_TIP } : { on, label: "浏览器：关", title: OFF_TIP };
}

/** Why the browser switch is unavailable; empty when it can be used. */
export function browserSwitchReason({ planMode, shopSelected, status }: { planMode: boolean; shopSelected: boolean; status: AiBrowserStatus | null }) {
  if (planMode) return "计划模式不支持 AI 浏览器";
  if (shopSelected) return "限定单店铺的对话不支持 AI 浏览器";
  if (!status) return "正在读取 AI 浏览器状态";
  if (!status.reachable) return "AI 浏览器服务没有运行，请检查本机服务";
  if (!status.enabled) return "AI 浏览器已停用，请到 AI 管理里启用";
  return "";
}

/**
 * The `network` part of a send body. With `browser` off it is exactly the body sent before the switch existed.
 * `available` gates web search and images; `browser` has already passed its own checks.
 */
export function browserNetworkPayload({ available, search, image, imageProfileId, imageSize, browser }: {
  available: boolean; search: boolean; image: boolean; imageProfileId: string; imageSize: string; browser: boolean;
}) {
  const web = available && search;
  const picture = available && image;
  return web || picture || browser
    ? { network: { search: web, fetch: web, image: picture,
        ...(picture ? { imageProfileId, imageSize } : {}),
        ...(browser ? { browser: true } : {}) } }
    : {};
}

export type BrowserBannerState =
  | { kind: "using" }
  | { kind: BrowserNoticeCode; host: string; seq: number };
type BannerEvent = { eventSeq: number; type: string; operationId?: string | null; data: Record<string, unknown> };

/** `operations` is newest first; only the newest one (including a capacity retry) is considered. */
export function selectBrowserBanner(events: readonly BannerEvent[], operations: readonly { id: string; status: string }[] | undefined): BrowserBannerState | null {
  const operation = operations?.[0];
  if (!operation) return null;
  const own = [...new Map(events.filter(event => event.operationId === operation.id).map(event => [event.eventSeq, event])).values()]
    .sort((a, b) => a.eventSeq - b.eventSeq);
  const tools = own.filter(event => (event.type === "tool_start" || event.type === "tool_end") && browserToolName(event.data));
  if (["queued", "running", "canceling"].includes(operation.status)) {
    let open = 0;
    for (const event of tools) open = event.type === "tool_start" ? open + 1 : Math.max(0, open - 1);
    if (open > 0) return { kind: "using" };
  }
  for (const event of own.filter(item => item.type === "notice" && isBannerNotice(item.data)).reverse()) {
    const kind = event.data.code as BrowserNoticeCode;
    if (kind === "browser_busy" || kind === "browser_url_blocked") {
      // Tool events are collected separately from the notice, so the failing
      // call's own start may arrive with a later eventSeq. Its end cannot be
      // earlier than the notice: only a start after that end is a new call.
      const ended = tools.find(tool => tool.eventSeq > event.eventSeq && tool.type === "tool_end");
      if (ended && tools.some(tool => tool.eventSeq > ended.eventSeq && tool.type === "tool_start")) continue;
    }
    return { kind, host: typeof event.data.host === "string" ? event.data.host : "", seq: event.eventSeq };
  }
  return null;
}

export function browserBannerText(banner: BrowserBannerState, { choice, fullAuto }: { choice: BrowserChoice; fullAuto: boolean }) {
  if (banner.kind === "using") return "AI 正在使用浏览器。需要中止时点输入框右侧的停止按钮。";
  if (banner.kind === "browser_busy") return "浏览器正在被另一个对话使用";
  if (banner.kind === "browser_url_blocked") return "这个网址不允许 AI 打开";
  const site = banner.host ? `${banner.host} ` : "这个网站";
  if (banner.kind === "browser_action_forbidden") {
    return `这一步需要你自己操作。请打开 AI 浏览器在${banner.host ? ` ${banner.host} ` : "这个网站"}上完成，然后回到这里发“继续”。${fullAuto ? "发送前请重新打开“本轮浏览器”开关。" : choice === false ? "发送前请打开浏览器开关。" : ""}`;
  }
  const reopen = fullAuto ? "发送前请重新打开“本轮浏览器”开关。" : choice === false ? "发送前请打开浏览器开关。" : "";
  return banner.kind === "browser_needs_login"
    ? `${site}需要登录。请打开 AI 浏览器登录，完成后回到这里发“继续”。${reopen}`
    : `${site}要求验证。请打开 AI 浏览器完成验证，然后回到这里发“继续”。${reopen}`;
}

export async function fetchBrowserStatus(signal: AbortSignal): Promise<AiBrowserStatus> {
  const value = await requestJson<AiBrowserStatus>(AI_BROWSER_ENDPOINT, { signal });
  return { configured: value?.configured === true, reachable: value?.reachable === true, enabled: value?.enabled === true,
    running: value?.running === true, busy: value?.busy === true };
}

/** Reads on entry, window focus and when `refreshKey` changes. No polling. A failed read counts as "not running". */
export function useAiBrowserStatus(active: boolean, refreshKey: string) {
  const [status, setStatus] = useState<AiBrowserStatus | null>(null);
  useEffect(() => {
    if (!active) return;
    let controller: AbortController | undefined;
    const load = () => {
      controller?.abort();
      const current = controller = new AbortController();
      fetchBrowserStatus(current.signal)
        .then(next => { if (!current.signal.aborted) setStatus(next); })
        .catch(() => { if (!current.signal.aborted) setStatus(UNREACHABLE); });
    };
    load();
    window.addEventListener("focus", load);
    return () => { window.removeEventListener("focus", load); controller?.abort(); };
  }, [active, refreshKey]);
  return status;
}

/** Give each banner its own key so that progress and errors do not carry over. */
export function AiBrowserBanner({ banner, choice, fullAuto }: { banner: BrowserBannerState; choice: BrowserChoice; fullAuto: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const host = "host" in banner ? banner.host : "";
  const open = useCallback(async () => {
    controller.current?.abort();
    const current = controller.current = new AbortController();
    setBusy(true); setError("");
    try {
      const body: Record<string, JsonValue> = host ? { action: "show", host } : { action: "show" };
      await requestJson(AI_BROWSER_ENDPOINT, { method: "POST", body, signal: current.signal });
    } catch (reason) {
      if (!current.signal.aborted) setError(reason instanceof Error ? reason.message : "打开 AI 浏览器失败");
    } finally {
      if (!current.signal.aborted) setBusy(false);
    }
  }, [host]);
  const failed = banner.kind === "browser_busy" || banner.kind === "browser_url_blocked";
  return <div className={`ai-workbench-feedback ai-browser-banner${failed || error ? " is-error" : ""}`} role={error ? "alert" : "status"}>
    <span>{browserBannerText(banner, { choice, fullAuto })}</span>
    {(banner.kind === "browser_needs_login" || banner.kind === "browser_needs_verification" || banner.kind === "browser_action_forbidden") &&
      <button type="button" className="secondary-button" disabled={busy} onClick={() => void open()}>打开 AI 浏览器</button>}
    {error && <span>{error}</span>}
  </div>;
}
