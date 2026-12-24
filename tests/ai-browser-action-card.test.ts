import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  AiBrowserActionCardView, BROWSER_CONTINUE_LIMIT_MS, BROWSER_CONTINUE_MESSAGE, BROWSER_EXPIRED_SHOW_MS, BROWSER_EXPIRED_TEXT, BROWSER_UNCERTAIN_TEXT,
  browserActionWord, browserBadgeSide, browserCardPhase, browserConfirmEnabled, browserConfirmOutcome, browserRemainingText, browserShouldContinue,
  browserTurnVerdict, cleanBlock, cleanLine, readBrowserAction, runBrowserContinue, type BrowserActionCardViewProps, type BrowserContinuePort,
  type BrowserContinueState, type BrowserContinueVerdict,
} from "../app/ai-browser-action-card";

const payload = {
  sessionId: "s1", operationId: "o1", tabId: "t1", proposalId: "p1", fingerprint: "f".repeat(64), host: "example.com",
  url: "https://example.com/form", pageTitle: "合成页面", formHost: null as string | null,
  steps: [{ action: "click", role: "button", name: "提交", value: null as string | null, context: "反馈表单", box: { x: 100, y: 50, width: 200, height: 40 } }],
  screenshotFileId: "file_1", screenshotWidth: 1000, screenshotHeight: 500,
};

test("untrusted names lose newlines, bidi and invisible characters and are cut", () => {
  assert.equal(cleanLine("确认\n\n  删除\u202E txt\u200B\u2066x\u0007"), "确认 删除 txtx");
  assert.equal(cleanLine("a".repeat(200), 10), `${"a".repeat(10)}…`);
  assert.equal(cleanLine(null), "");
  assert.deepEqual(cleanBlock("第一行\r\n第二行\t。"), { text: "第一行\n第二行\t。", altered: false });
  assert.deepEqual(cleanBlock("收款人\u202E甲\u{E0041}"), { text: "收款人甲", altered: true });
  // Emoji joiners are content, not decoration.
  assert.equal(cleanBlock("👨\u200D👩").altered, false);
});

test("a payload that cannot be judged cannot be confirmed", () => {
  assert.equal(readBrowserAction(payload)?.host, "example.com");
  for (const broken of [null, {}, { ...payload, steps: [] }, { ...payload, host: "" }, { ...payload, screenshotFileId: "../x" },
    { ...payload, steps: [{ action: "upload" }] }, { ...payload, steps: [{ action: "fill", role: "textbox", name: "a" }] }]) {
    assert.equal(readBrowserAction(broken), null, JSON.stringify(broken));
  }
  assert.equal(readBrowserAction({ ...payload, steps: [{ ...payload.steps[0], box: { x: 1, y: 1, width: 0, height: 4 } }] })?.steps[0]?.box, null);
});

test("expiry: open, then a short expired notice, then hidden", () => {
  const end = Date.parse("2026-12-24T10:05:00Z");
  const at = "2026-12-24T10:05:00Z";
  assert.equal(browserCardPhase(at, end - 1), "open");
  assert.equal(browserCardPhase(at, end), "expired");
  assert.equal(browserCardPhase(at, end + BROWSER_EXPIRED_SHOW_MS), "gone");
  assert.equal(browserCardPhase(null, end), "expired");
  assert.equal(browserRemainingText(at, end - 272_000), "还剩 4 分 32 秒");
  assert.equal(browserRemainingText(at, end - 9_000), "还剩 9 秒");
  assert.equal(browserRemainingText(at, end), BROWSER_EXPIRED_TEXT);
});

test("confirm needs a loaded screenshot, time left, nothing in flight and no earlier attempt", () => {
  const ok = { phase: "open", shot: "loaded", busy: false, attempted: false, readable: true } as const;
  assert.equal(browserConfirmEnabled(ok), true);
  for (const patch of [{ shot: "loading" }, { shot: "failed" }, { phase: "expired" }, { busy: true }, { attempted: true }, { readable: false }] as const) {
    assert.equal(browserConfirmEnabled({ ...ok, ...patch }), false, JSON.stringify(patch));
  }
});

test("only the request that ran the action continues; failures keep the server's words", () => {
  const done = { item: { status: "executed", receipt: { host: "example.com", needsLogin: true, note: "跳转到了别的网站" } }, replayed: false };
  const ok = browserConfirmOutcome(200, done, "点击「提交」");
  assert.equal(ok.executed, true);
  assert.match(ok.text, /^已执行：「点击「提交」」。.*要求登录.*跳转到了别的网站$/);
  assert.doesNotMatch(ok.text, /钉钉/);
  // Another tab (or a double submit) already ran it.
  assert.equal(browserConfirmOutcome(200, { ...done, replayed: true }, "x").executed, false);
  assert.deepEqual(browserConfirmOutcome(410, { error: "已过期" }, "x"), { tone: "failed", text: "「x」没有执行：已过期", executed: false });
  assert.equal(browserConfirmOutcome(504, { error: BROWSER_UNCERTAIN_TEXT }, "x").text, `「x」：${BROWSER_UNCERTAIN_TEXT}`);
  assert.equal(browserConfirmOutcome(503, { error: "AI 服务暂时不可用。" }, "x").text, `「x」：AI 服务暂时不可用。 ${BROWSER_UNCERTAIN_TEXT}`);
  for (const [status, data] of [[null, null], [502, {}], [200, { item: { status: "confirmed" } }]] as const) {
    const unknown = browserConfirmOutcome(status, data, "x");
    assert.equal(unknown.executed, false);
    assert.match(unknown.text, /结果不确定/);
  }
});

const idle: BrowserContinueState = { foreground: true, sameSession: true, writable: true, busy: false, hasText: false,
  hasAttachments: false, hasPending: false, browserAvailable: true, hasModel: true };

test("auto-continue only into an open, idle, empty conversation", () => {
  assert.equal(browserShouldContinue(idle), true);
  for (const key of Object.keys(idle) as (keyof BrowserContinueState)[]) {
    assert.equal(browserShouldContinue({ ...idle, [key]: !idle[key] }), false, key);
  }
  assert.equal(BROWSER_CONTINUE_MESSAGE, "我已确认并执行，请核对页面结果后继续。");
});

test("turn verdict: wait for the card's own turn only; success is the only way forward", () => {
  const ops = (status: string) => [{ id: "o1", status }, { id: "o0", status: "succeeded" }];
  assert.equal(browserTurnVerdict(ops("succeeded"), null, "o1"), "ready");
  for (const status of ["queued", "running"]) assert.equal(browserTurnVerdict(ops(status), "o1", "o1"), "wait");
  for (const status of ["canceling", "canceled", "cancelled", "aborted", "failed", "unknown", "frozen"]) assert.equal(browserTurnVerdict(ops(status), null, "o1"), "no", status);
  // Session not yet released, and the card's turn not yet read by this page.
  assert.equal(browserTurnVerdict(ops("succeeded"), "o1", "o1"), "wait");
  assert.equal(browserTurnVerdict([{ id: "o0", status: "succeeded" }], null, "o1"), "wait");
  // Another tab, or the user, already started a newer turn.
  assert.equal(browserTurnVerdict([{ id: "o2", status: "running" }, ...ops("succeeded")], "o2", "o1"), "no");
  assert.equal(browserTurnVerdict(ops("succeeded"), "o9", "o1"), "no");
  assert.equal(browserTurnVerdict(ops("succeeded"), null, ""), "no");
});

type Fresh = { verdict: BrowserContinueVerdict };
/** Fake clock: each sleep advances time and runs `tick` to change what the view shows. */
async function carryOn(setup: { seen: BrowserContinueVerdict; server?: BrowserContinueVerdict; tick?: (state: { seen: BrowserContinueVerdict; server: BrowserContinueVerdict; mounted: boolean }, time: number) => void; onRead?: (state: { seen: BrowserContinueVerdict }) => void }) {
  const state = { seen: setup.seen, server: setup.server ?? "ready" as BrowserContinueVerdict, mounted: true };
  let time = 0, posts = 0, waits = 0;
  const port: BrowserContinuePort<Fresh> = {
    check: () => state.seen,
    read: async () => { const fresh = { verdict: state.server }; setup.onRead?.(state); return fresh; },
    confirm: fresh => fresh.verdict,
    post: async () => { posts++; return true; },
  };
  const sent = await runBrowserContinue(() => state.mounted ? port : null, "s1", "o1", () => { waits++; },
    { now: () => time, sleep: async ms => { time += ms; setup.tick?.(state, time); } });
  return { sent, posts, waits, time };
}

test("auto-continue re-checks after a fresh read and posts once", async () => {
  assert.deepEqual(await carryOn({ seen: "ready" }), { sent: true, posts: 1, waits: 0, time: 0 });
  assert.equal((await carryOn({ seen: "no" })).posts, 0);
  assert.equal((await carryOn({ seen: "ready", server: "no" })).posts, 0);
  // The user switched or started typing while the conversation was being read.
  assert.equal((await carryOn({ seen: "ready", onRead: state => { state.seen = "no"; } })).posts, 0);
  assert.equal(await runBrowserContinue(() => null, "s1", "o1"), false);
});

test("confirmed while the turn is still running: waits, then continues once", async () => {
  const done = await carryOn({ seen: "wait", tick: (state, time) => { if (time >= 3_000) state.seen = "ready"; } });
  assert.deepEqual(done, { sent: true, posts: 1, waits: 1, time: 3_000 });
  // The page says finished before the server does.
  const late = await carryOn({ seen: "ready", server: "wait", tick: (state, time) => { if (time >= 1_000) state.server = "ready"; } });
  assert.deepEqual([late.sent, late.posts, late.waits], [true, 1, 1]);
  // Canceled or failed turn, typing, a switched conversation and an unmounted view all end the wait at once.
  for (const change of [{ seen: "no" }, { mounted: false }] as const) {
    const gave = await carryOn({ seen: "wait", tick: (state, time) => { if (time >= 1_000) Object.assign(state, change); } });
    assert.deepEqual([gave.sent, gave.posts, gave.time], [false, 0, 1_000], JSON.stringify(change));
  }
  const never = await carryOn({ seen: "wait" });
  assert.deepEqual(never, { sent: false, posts: 0, waits: 1, time: BROWSER_CONTINUE_LIMIT_MS });
  assert.equal(BROWSER_CONTINUE_LIMIT_MS, 90_000);
});

const render = (patch: Partial<BrowserActionCardViewProps> = {}, data: unknown = payload) => renderToStaticMarkup(createElement(AiBrowserActionCardView, {
  title: "点击「提交」", view: readBrowserAction(data), phase: "open", remaining: "还剩 5 分 0 秒", shot: "loaded",
  screenshotUrl: "/api/ai/pi/files/file_1/content", busy: false, busyHere: false, attempted: false, zoomed: false, ...patch,
}));
const confirmButton = (html: string) => html.match(/<button[^>]*class="primary-button"[^>]*>/)![0];

test("card markup: text only, warnings, box position and no technical values", () => {
  const html = render({}, {
    ...payload, formHost: "pay.other.example", pageTitle: "<img src=x onerror=alert(1)>",
    steps: [{ action: "fill", role: "textbox", name: "姓名", value: "<script>x</script>\n第二行", context: "", box: null }, ...payload.steps,
      { action: "click", role: "button", name: "", value: null, context: "", box: null }],
  });
  assert.doesNotMatch(html, /<script>|<img src=x/);
  assert.match(html, /&lt;script&gt;x&lt;\/script&gt;\n第二行/);
  assert.match(html, /内容会提交到 <b><bdi>pay\.other\.example/);
  assert.match(html, /没有文字的按钮，请看截图/);
  assert.match(html, /left:10%;top:10%;width:20%;height:8%/);
  assert.doesNotMatch(html, /f{64}|SHA|确认码|p1</);
  assert.doesNotMatch(confirmButton(html), /disabled/);
  assert.equal(browserActionWord({ action: "check", value: "off" }), "取消勾选");
  assert.doesNotMatch(render(), /内容会提交到/);
});

test("confirm is disabled while loading, after expiry, while busy and on an unreadable card", () => {
  for (const patch of [{ shot: "loading" }, { shot: "failed" }, { phase: "expired" }, { busy: true, busyHere: true }, { attempted: true }] as const) {
    assert.match(confirmButton(render(patch)), /disabled/, JSON.stringify(patch));
  }
  assert.match(confirmButton(render({ view: null })), /disabled/);
  assert.match(render({ phase: "expired", remaining: BROWSER_EXPIRED_TEXT }), /已过期，请让 AI 重新操作/);
});

test("the bar and the agent view are wired through one explicit channel", async () => {
  const source = async (name: string) => readFile(new URL(`../app/${name}`, import.meta.url), "utf8");
  const workspace = await source("ai-conversation-workspace.tsx");
  assert.match(workspace, /<AiPendingDraftsBar [^\n]*continueRef=\{browserContinueRef\}/);
  assert.match(workspace, /<Agent [^\n]*browserContinueRef=\{browserContinueRef\}/);
  const bar = await source("ai-pending-drafts-bar.tsx");
  assert.match(bar, /if \(browserLock\.current \|\| attempted\.current\.has\(draft\.id\)\) return;/);
  // No global event or storage key that another page could raise.
  for (const file of [bar, await source("ai-browser-action-card.tsx")]) assert.doesNotMatch(file, /dispatchEvent|CustomEvent|BroadcastChannel|localStorage|postMessage/);
});

test("the number is placed beside the frame, inside only when neither side has room", () => {
  const box = (x: number, width: number) => ({ x, y: 0, width, height: 10 });
  assert.equal(browserBadgeSide(box(500, 20), 1000), "");
  assert.equal(browserBadgeSide(box(5, 20), 1000), " is-right");
  assert.equal(browserBadgeSide(box(0, 1000), 1000), " is-inside");
});
