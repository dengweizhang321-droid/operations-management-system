"use client";

/** Confirmation card for a `browser_action_draft` (ai-browser-act contract 3.3 and 4).
 *  Every string that came from a web page is untrusted: it is rendered as text only,
 *  with invisible and direction-changing characters removed. */
import { useEffect, useRef, useState, type RefObject } from "react";

export const BROWSER_ACTION_KIND = "browser_action_draft";
export const BROWSER_CONTINUE_MESSAGE = "我已确认并执行，请核对页面结果后继续。";
export const BROWSER_EXPIRED_TEXT = "已过期，请让 AI 重新操作";
export const BROWSER_UNCERTAIN_TEXT = "结果不确定，请先在 AI 浏览器里核对，不要直接重做";
/** How long an expired card stays on screen before it is hidden. */
export const BROWSER_EXPIRED_SHOW_MS = 10_000;

/* ---------- untrusted text ---------- */

// Control, bidi, zero-width and tag characters. U+200D is kept: emoji need it.
const INVISIBLE = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F\u00AD\u061C\u180E\u200B\u200C\u200E\u200F\u202A-\u202E\u2060-\u2064\u2066-\u206F\uFEFF\u{E0000}-\u{E007F}]/gu;

/** One line: newlines and runs of space collapse, long text is cut. */
export function cleanLine(value: unknown, max = 160) {
  if (typeof value !== "string") return "";
  const chars = Array.from(value.replace(/\s+/g, " ").replace(INVISIBLE, "").trim());
  return chars.length > max ? `${chars.slice(0, max).join("")}…` : chars.join("");
}
/** The content to be typed: complete, newlines kept. `altered` = something invisible was taken out. */
export function cleanBlock(value: string) {
  const plain = value.replace(/\r\n?|\u2028|\u2029/g, "\n");
  const text = plain.replace(INVISIBLE, "");
  return { text, altered: text !== plain };
}

/* ---------- payload ---------- */

export type BrowserBox = { x: number; y: number; width: number; height: number };
export type BrowserStep = { action: string; role: string; name: string; value: string | null; context: string; box: BrowserBox | null };
export type BrowserActionView = {
  sessionId: string; operationId: string; host: string; pageTitle: string; formHost: string; steps: BrowserStep[];
  screenshotFileId: string; screenshotWidth: number; screenshotHeight: number;
};

const ACTIONS = ["click", "press", "fill", "select", "check"];
const record = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
function readBox(value: unknown): BrowserBox | null {
  const box = record(value);
  if (!box || !finite(box.x) || !finite(box.y) || !finite(box.width) || !finite(box.height)) return null;
  return box.width > 0 && box.height > 0 ? { x: box.x, y: box.y, width: box.width, height: box.height } : null;
}

/** Null when anything needed to judge the action is missing: such a card cannot be confirmed. */
export function readBrowserAction(payload: unknown): BrowserActionView | null {
  const data = record(payload);
  if (!data || !Array.isArray(data.steps) || !data.steps.length) return null;
  const steps: BrowserStep[] = [];
  for (const item of data.steps) {
    const step = record(item);
    if (!step || typeof step.action !== "string" || !ACTIONS.includes(step.action)) return null;
    const value = typeof step.value === "string" ? step.value : null;
    // What will be typed, chosen or pressed must be shown, so it cannot be absent.
    if (step.action !== "click" && value === null) return null;
    steps.push({ action: step.action, role: cleanLine(step.role, 40), name: cleanLine(step.name, 120), value,
      context: cleanLine(step.context, 160), box: readBox(step.box) });
  }
  const host = cleanLine(data.host, 300);
  const fileId = typeof data.screenshotFileId === "string" && /^[A-Za-z0-9_-]{1,160}$/.test(data.screenshotFileId) ? data.screenshotFileId : "";
  if (!host || !fileId) return null;
  return {
    sessionId: typeof data.sessionId === "string" ? data.sessionId : "",
    operationId: typeof data.operationId === "string" ? data.operationId : "",
    host, pageTitle: cleanLine(data.pageTitle, 200), formHost: cleanLine(data.formHost, 300), steps,
    screenshotFileId: fileId,
    screenshotWidth: finite(data.screenshotWidth) && data.screenshotWidth > 0 ? data.screenshotWidth : 0,
    screenshotHeight: finite(data.screenshotHeight) && data.screenshotHeight > 0 ? data.screenshotHeight : 0,
  };
}

/* ---------- words ---------- */

const ROLE_WORDS: Record<string, string> = {
  button: "按钮", link: "链接", textbox: "输入框", searchbox: "搜索框", combobox: "下拉框", listbox: "下拉框",
  checkbox: "勾选框", radio: "单选框", tab: "页签", menuitem: "菜单项", option: "选项", switch: "开关",
};
export function browserActionWord(step: Pick<BrowserStep, "action" | "value">) {
  if (step.action === "fill") return "填写";
  if (step.action === "select") return "选择";
  if (step.action === "check") return step.value === "off" ? "取消勾选" : "勾选";
  if (step.action === "press") return step.value === "Escape" ? "按 Esc 键（关闭）" : "按回车键";
  return "点击";
}
export function browserNamelessText(role: string) {
  return `没有文字的${ROLE_WORDS[role] ?? "按钮"}，请看截图`;
}
export const browserRoleWord = (role: string) => ROLE_WORDS[role] ?? "";

/* ---------- state ---------- */

export type BrowserCardPhase = "open" | "expired" | "gone";
/** A card without a readable expiry counts as expired, never as open. */
export function browserCardPhase(expiresAt: string | null | undefined, now: number): BrowserCardPhase {
  const end = Date.parse(expiresAt ?? "");
  if (!Number.isFinite(end)) return "expired";
  if (now < end) return "open";
  return now < end + BROWSER_EXPIRED_SHOW_MS ? "expired" : "gone";
}
export function browserRemainingText(expiresAt: string | null | undefined, now: number) {
  const left = Math.ceil((Date.parse(expiresAt ?? "") - now) / 1000);
  if (!(left > 0)) return BROWSER_EXPIRED_TEXT;
  const minutes = Math.floor(left / 60);
  return `还剩 ${minutes ? `${minutes} 分 ` : ""}${left % 60} 秒`;
}
export type BrowserShot = "loading" | "loaded" | "failed";
export function browserConfirmEnabled({ phase, shot, busy, attempted, readable }: {
  phase: BrowserCardPhase; shot: BrowserShot; busy: boolean; attempted: boolean; readable: boolean;
}) {
  return readable && phase === "open" && shot === "loaded" && !busy && !attempted;
}

export type BrowserOutcome = { id: string; tone: "ok" | "failed" | "info"; text: string };
/** What to say after a confirm request. `continueSession` is set only when this request is the one that ran it. */
export function browserConfirmOutcome(httpStatus: number | null, data: unknown, title: string): { tone: BrowserOutcome["tone"]; text: string; executed: boolean } {
  const body = record(data);
  const error = typeof body?.error === "string" ? body.error : "";
  const item = record(body?.item);
  if (httpStatus !== null && httpStatus >= 200 && httpStatus < 300 && item?.status === "executed") {
    if (body?.replayed === true) return { tone: "info", text: `「${title}」之前已经执行过了，这次没有再做。`, executed: false };
    const receipt = record(item.receipt);
    const notes = [
      receipt?.needsLogin ? "网站现在要求登录，请打开 AI 浏览器处理。" : "",
      receipt?.needsVerification ? "网站现在要求验证，请打开 AI 浏览器处理。" : "",
      cleanLine(receipt?.note, 300),
    ].filter(Boolean).join(" ");
    return { tone: "ok", text: `已执行：「${title}」。${notes}`, executed: true };
  }
  // 4xx: the server refused before doing anything, and its sentence says why.
  if (httpStatus !== null && httpStatus >= 400 && httpStatus < 500)
    return { tone: "failed", text: `「${title}」没有执行：${error || "请让 AI 重新操作。"}`, executed: false };
  // Anything else may have run. A generic gateway sentence alone would not tell the user that.
  const unsure = !error ? BROWSER_UNCERTAIN_TEXT : error.includes("不确定") ? error : `${error} ${BROWSER_UNCERTAIN_TEXT}`;
  return { tone: "failed", text: `「${title}」：${unsure}`, executed: false };
}

/* ---------- continuing the conversation ---------- */

/** Registered by the agent view; resolves true once the follow-up message is accepted.
 *  `operationId` is the turn that made the card; `onWaiting` fires once if that turn is still running. */
export type BrowserContinueHandler = (sessionId: string, operationId: string, onWaiting?: () => void) => Promise<boolean>;
export const BROWSER_CONTINUE_HINT = "发“继续”让 AI 往下做。";
export const BROWSER_CONTINUE_WAITING = "AI 说完这句就接着往下做。";
export const BROWSER_CONTINUE_LIMIT_MS = 90_000;
const BROWSER_CONTINUE_CHECK_MS = 500;

export type BrowserContinueState = {
  /** The agent view is the mode on screen. */
  foreground: boolean;
  /** The card's conversation is the one that is open and loaded. */
  sameSession: boolean;
  writable: boolean;
  /** A send, stop or upload the user started is in flight. */
  busy: boolean; hasText: boolean; hasAttachments: boolean;
  /** A queued message, an edit, a stop, or per-message options the user has set but not sent. */
  hasPending: boolean;
  browserAvailable: boolean; hasModel: boolean;
};
export function browserShouldContinue(state: BrowserContinueState) {
  return state.foreground && state.sameSession && state.writable && !state.busy && !state.hasText
    && !state.hasAttachments && !state.hasPending && state.browserAvailable && state.hasModel;
}

/** ready = send now; wait = only the card's own turn is unfinished; no = give up. */
export type BrowserContinueVerdict = "ready" | "wait" | "no";
/** `operations` is newest first. A newer turn than the card's means someone already carried on. */
export function browserTurnVerdict(operations: readonly { id: string; status: string }[], activeOperationId: string | null | undefined, operationId: string): BrowserContinueVerdict {
  if (!operationId) return "no";
  const index = operations.findIndex(operation => operation.id === operationId);
  if (index < 0) return "wait"; // not read by this page yet
  if (index > 0 || (activeOperationId && activeOperationId !== operationId)) return "no";
  const status = operations[0]!.status;
  if (status === "queued" || status === "running") return "wait";
  if (status !== "succeeded" && status !== "completed") return "no";
  return activeOperationId ? "wait" : "ready";
}

export type BrowserContinuePort<T> = {
  /** From what the view already has on screen. */
  check: (sessionId: string, operationId: string) => BrowserContinueVerdict;
  read: (sessionId: string) => Promise<T>;
  /** The same question asked of a fresh read: another tab may have moved the conversation on. */
  confirm: (fresh: T, sessionId: string, operationId: string) => BrowserContinueVerdict;
  post: (sessionId: string) => Promise<boolean>;
};
export type BrowserContinueClock = { now: () => number; sleep: (ms: number) => Promise<void> };
const realClock: BrowserContinueClock = { now: () => Date.now(), sleep: ms => new Promise(resolve => setTimeout(resolve, ms)) };

/** Posts at most once. While the verdict is "wait" it looks again, up to the limit; anything else ends it. */
export async function runBrowserContinue<T>(port: () => BrowserContinuePort<T> | null, sessionId: string, operationId: string,
  onWaiting?: () => void, clock: BrowserContinueClock = realClock) {
  const deadline = clock.now() + BROWSER_CONTINUE_LIMIT_MS;
  let told = false;
  for (;;) {
    const current = port();
    const seen = current?.check(sessionId, operationId) ?? "no";
    if (!current || seen === "no") return false;
    if (seen === "ready") {
      const fresh = await current.read(sessionId);
      const latest = port();
      const again = latest?.check(sessionId, operationId) ?? "no";
      const server = latest?.confirm(fresh, sessionId, operationId) ?? "no";
      if (!latest || again === "no" || server === "no") return false;
      if (again === "ready" && server === "ready") return latest.post(sessionId);
    }
    if (clock.now() >= deadline) return false;
    if (!told) { told = true; onWaiting?.(); }
    await clock.sleep(BROWSER_CONTINUE_CHECK_MS);
  }
}

/** Registers the agent view as the one that can carry on; it is withdrawn when the view unmounts. */
export function useBrowserContinue<T>(handlerRef: RefObject<BrowserContinueHandler | null> | undefined, port: BrowserContinuePort<T>) {
  const latest = useRef<BrowserContinuePort<T> | null>(null);
  useEffect(() => { latest.current = port; });
  useEffect(() => {
    if (!handlerRef) return;
    let mounted = true;
    const handler: BrowserContinueHandler = (sessionId, operationId, onWaiting) => runBrowserContinue(() => mounted ? latest.current : null, sessionId, operationId, onWaiting);
    handlerRef.current = handler;
    return () => { mounted = false; if (handlerRef.current === handler) handlerRef.current = null; };
  }, [handlerRef]);
}

/* ---------- view ---------- */

/** The number sits beside its frame, never on it: a small icon button would be hidden. */
export function browserBadgeSide(box: BrowserBox, width: number) {
  if (box.x / width >= 0.08) return "";
  return (box.x + box.width) / width <= 0.92 ? " is-right" : " is-inside";
}
const percent = (value: number, total: number) => `${Math.min(100, Math.max(0, value / total * 100))}%`;

export type BrowserActionCardViewProps = {
  title: string; view: BrowserActionView | null; phase: BrowserCardPhase; remaining: string; shot: BrowserShot;
  screenshotUrl: string; attempt?: number; busy: boolean; busyHere: boolean; attempted: boolean; zoomed: boolean;
  onConfirm?: () => void; onReject?: () => void; onShot?: (shot: BrowserShot) => void; onReload?: () => void; onZoom?: () => void;
};

export function AiBrowserActionCardView({ title, view, phase, remaining, shot, screenshotUrl, attempt = 0, busy, busyHere, attempted, zoomed, onConfirm, onReject, onShot, onReload, onZoom }: BrowserActionCardViewProps) {
  const enabled = browserConfirmEnabled({ phase, shot, busy, attempted, readable: !!view });
  const hint = !view ? "这张卡的内容不完整，不能确认。请让 AI 重新操作。"
    : attempted && !busyHere ? "这张卡已经提交过，不能再点。"
    : phase !== "open" ? BROWSER_EXPIRED_TEXT
    : shot === "failed" ? "截图没有加载出来，不能确认。"
    : shot === "loading" ? "截图加载出来后才能确认。"
    : "请对照截图核对无误后再确认。";
  const scale = view && view.screenshotWidth && view.screenshotHeight ? view : null;
  return <article className="ai-browser-action" aria-label="网页操作确认" aria-busy={busyHere}>
    <header>
      <span className="report-badge">网页操作确认</span>
      <strong dir="auto"><bdi>{cleanLine(title) || "网页操作"}</bdi></strong>
      <span className={`ai-browser-action-time${phase === "open" ? "" : " is-expired"}`}>{remaining}</span>
    </header>
    {view && <>
      <dl className="ai-browser-action-site">
        <dt>网站</dt><dd className="ai-browser-action-host"><bdi>{view.host}</bdi></dd>
        <dt>页面</dt><dd><bdi>{view.pageTitle || "（没有标题）"}</bdi></dd>
      </dl>
      {view.formHost && <p className="ai-browser-action-warning" role="alert">注意：内容会提交到 <b><bdi>{view.formHost}</bdi></b>，和上面的网站不是同一个。</p>}
      <div className="ai-browser-action-columns">
        <ol className="ai-browser-action-steps">
          {view.steps.map((step, index) => {
            const content = step.value !== null && (step.action === "fill" || step.action === "select") ? cleanBlock(step.value) : null;
            return <li key={index}>
              <span className="ai-browser-action-number" aria-hidden="true">{index + 1}</span>
              <div>
                <p><b>{browserActionWord(step)}</b>{" "}
                  {step.name ? <>{browserRoleWord(step.role)}「<bdi>{step.name}</bdi>」</> : <em>{browserNamelessText(step.role)}</em>}</p>
                {step.context && <small>所在位置：<bdi>{step.context}</bdi></small>}
                {content && (content.text
                  ? <>
                    <pre className="ai-browser-action-value" dir="auto" tabIndex={0} aria-label={`第 ${index + 1} 步的内容`}>{content.text}</pre>
                    <small>{step.action === "fill" ? "会覆盖原内容，" : ""}共 {Array.from(content.text).length} 个字{content.text.includes("\n") ? `、${content.text.split("\n").length} 行` : ""}</small>
                  </>
                  : <small>内容为空（会清掉原来的内容）</small>)}
                {content?.altered && <small className="ai-browser-action-odd">内容里有看不见的特殊字符，上面没有显示出来。</small>}
                {!step.box && <small>截图上标不出它的位置。</small>}
              </div>
            </li>;
          })}
        </ol>
        <figure className="ai-browser-action-shot">
          <div className="ai-browser-action-frame">
            <div className={`ai-browser-action-canvas${zoomed ? " is-zoomed" : ""}`}>
              {/* eslint-disable-next-line @next/next/no-img-element -- a private session file, not an optimisable asset */}
              {shot !== "failed" && <img key={attempt} src={screenshotUrl} alt="执行前的网页截图"
                width={view.screenshotWidth || undefined} height={view.screenshotHeight || undefined}
                onLoad={() => onShot?.("loaded")} onError={() => onShot?.("failed")} />}
              {shot === "loaded" && scale && view.steps.map((step, index) => step.box &&
                <span key={index} className={`ai-browser-action-box${browserBadgeSide(step.box, scale.screenshotWidth)}`} aria-hidden="true" style={{
                  left: percent(step.box.x, scale.screenshotWidth), top: percent(step.box.y, scale.screenshotHeight),
                  width: percent(step.box.width, scale.screenshotWidth), height: percent(step.box.height, scale.screenshotHeight),
                }}><i>{index + 1}</i></span>)}
            </div>
          </div>
          <figcaption>
            {shot === "loading" && <span role="status">正在加载截图…</span>}
            {shot === "failed" && <><span role="alert">截图加载失败。</span><button type="button" className="text-button" onClick={onReload}>重新加载</button></>}
            {shot === "loaded" && <><span>红框是要操作的位置。</span><button type="button" className="text-button" aria-pressed={zoomed} onClick={onZoom}>{zoomed ? "缩小截图" : "放大截图"}</button></>}
          </figcaption>
        </figure>
      </div>
    </>}
    <footer>
      <span>{hint}</span>
      <button type="button" className="primary-button" disabled={!enabled} onClick={onConfirm}>{busyHere ? "执行中…" : "确认执行"}</button>
      <button type="button" className="secondary-button" disabled={busy || attempted || phase !== "open"} onClick={onReject}>不执行</button>
    </footer>
  </article>;
}

/** Give it `key={draft.id}` so that the screenshot state never carries over. */
export function AiBrowserActionCard({ title, payload, expiresAt, now, busy, busyHere, attempted, onConfirm, onReject }: {
  title: string; payload: unknown; expiresAt?: string | null; now: number; busy: boolean; busyHere: boolean; attempted: boolean;
  onConfirm: () => void; onReject: () => void;
}) {
  const [shot, setShot] = useState<BrowserShot>("loading");
  const [attempt, setAttempt] = useState(0);
  const [zoomed, setZoomed] = useState(false);
  const view = readBrowserAction(payload);
  // Same session-file URL the agent view uses for downloads; an <img> ignores the attachment header.
  // The endpoint rejects any query parameter, so a reload remounts the <img> instead.
  const screenshotUrl = view ? `/api/ai/pi/files/${encodeURIComponent(view.screenshotFileId)}/content` : "";
  return <AiBrowserActionCardView title={title} view={view} phase={browserCardPhase(expiresAt, now)} remaining={browserRemainingText(expiresAt, now)}
    shot={shot} screenshotUrl={screenshotUrl} attempt={attempt} busy={busy} busyHere={busyHere} attempted={attempted} zoomed={zoomed}
    onConfirm={onConfirm} onReject={onReject} onShot={setShot} onZoom={() => setZoomed(value => !value)}
    onReload={() => { setShot("loading"); setAttempt(value => value + 1); }} />;
}

export function AiBrowserActionResult({ outcome, onClose }: { outcome: BrowserOutcome; onClose?: () => void }) {
  return <div className={`ai-browser-action-result is-${outcome.tone}`} role={outcome.tone === "failed" ? "alert" : "status"}>
    <strong dir="auto">{outcome.text}</strong>
    <button type="button" className="text-button" onClick={onClose}>关闭</button>
  </div>;
}
