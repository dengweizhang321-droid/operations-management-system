import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  browserBannerText, browserChoiceAfterSend, browserNetworkPayload, browserSwitch, browserSwitchReason, browserToolName,
  browserWanted, toggleBrowserChoice, type BrowserChoice,
  isBrowserNotice, selectBrowserBanner, type AiBrowserStatus,
} from "../app/ai-browser-control";
import { browserCardStatusText } from "../app/ai-browser-settings-view";

const status: AiBrowserStatus = { configured: true, reachable: true, enabled: true, running: false, busy: false };
const event = (eventSeq: number, type: string, data: Record<string, unknown>, operationId = "op2") => ({ eventSeq, type, data, operationId });
const start = (seq: number, data: Record<string, unknown> = { name: "browser_open" }) => event(seq, "tool_start", data);
const end = (seq: number, data: Record<string, unknown> = { name: "browser_open" }) => event(seq, "tool_end", data);
const notice = (seq: number, code: string, host = "example.com", op = "op2") => event(seq, "notice", { code, host, message: "提示文字" }, op);
const running = [{ id: "op2", status: "running" }, { id: "op1", status: "succeeded" }];
const done = [{ id: "op2", status: "succeeded" }];

test("switch reason covers each unavailable case", () => {
  const reason = (patch: Partial<Parameters<typeof browserSwitchReason>[0]>) =>
    browserSwitchReason({ planMode: false, shopSelected: false, status, ...patch });
  assert.equal(reason({}), "");
  assert.match(reason({ planMode: true }), /计划模式/);
  assert.match(reason({ shopSelected: true }), /单店铺/);
  assert.match(reason({ status: null }), /正在读取/);
  assert.match(reason({ status: { ...status, reachable: false, enabled: false } }), /没有运行/);
  assert.match(reason({ status: { ...status, enabled: false } }), /已停用/);
});

test("network payload is unchanged while the browser switch is off", () => {
  const base = { available: true, search: false, image: false, imageProfileId: "p", imageSize: "1024x1024", browser: false };
  // The expression used before the switch existed; compare serialized bytes.
  for (const available of [true, false]) for (const search of [true, false]) for (const image of [true, false]) {
    const before = available && (search || image)
      ? { network: { search, fetch: search, image, ...(image ? { imageProfileId: "p", imageSize: "1024x1024" } : {}) } }
      : {};
    assert.equal(JSON.stringify(browserNetworkPayload({ ...base, available, search, image })), JSON.stringify(before));
  }
  assert.deepEqual(browserNetworkPayload({ ...base, browser: true }), { network: { search: false, fetch: false, image: false, browser: true } });
  // `available` only gates search and images; the browser passed its own checks.
  assert.deepEqual(browserNetworkPayload({ ...base, available: false, search: true, image: true, browser: true }),
    { network: { search: false, fetch: false, image: false, browser: true } });
});

test("tool names come from data.name for Pi and data.tool for Codex", () => {
  assert.equal(browserToolName({ name: "browser_read" }), "browser_read");
  assert.equal(browserToolName({ name: "system_tool", tool: "browser_tabs" }), "browser_tabs");
  assert.equal(browserToolName({ name: "system_tool", tool: "web_fetch" }), null);
  assert.equal(browserToolName({ name: "toString" }), null);
  assert.equal(isBrowserNotice({ code: "browser_busy" }), true);
  assert.equal(isBrowserNotice({ message: "other" }), false);
});

test("in use: only while the newest operation runs and a browser tool is open", () => {
  assert.deepEqual(selectBrowserBanner([start(1)], running), { kind: "using" });
  assert.equal(selectBrowserBanner([start(1), end(2)], running), null);
  assert.equal(selectBrowserBanner([start(1)], done), null);
  const codex = { name: "system_tool", tool: "browser_read" };
  assert.deepEqual(selectBrowserBanner([start(1, codex)], running), { kind: "using" });
  // Parallel calls: one finished, one still open.
  assert.deepEqual(selectBrowserBanner([start(1), start(2), end(3)], running), { kind: "using" });
  // Repeated and out-of-order delivery is normalised by eventSeq.
  assert.equal(selectBrowserBanner([end(2), start(1), start(1)], running), null);
  assert.equal(selectBrowserBanner([start(1)], undefined), null);
  assert.equal(selectBrowserBanner([start(1)], []), null);
});

test("login and verification stay for the operation; busy and blocked end with the next call", () => {
  for (const code of ["browser_needs_login", "browser_needs_verification"]) {
    assert.deepEqual(selectBrowserBanner([start(1), notice(2, code), end(3), start(4), end(5)], done),
      { kind: code, host: "example.com", seq: 2 });
  }
  for (const code of ["browser_busy", "browser_url_blocked"]) {
    const shown = { kind: code, host: "example.com", seq: 2 };
    assert.deepEqual(selectBrowserBanner([start(1), notice(2, code), end(3)], done), shown);
    assert.equal(selectBrowserBanner([start(1), notice(2, code), end(3), start(4), end(5)], done), null);
    // The failing call's own tool events collected after the notice do not hide it.
    assert.deepEqual(selectBrowserBanner([notice(2, code), start(3), end(4)], done), shown);
  }
});

test("only the newest operation counts", () => {
  const old = notice(1, "browser_needs_login", "example.com", "op1");
  assert.equal(selectBrowserBanner([old], running), null);
  assert.equal(selectBrowserBanner([old, event(2, "notice", { message: "普通提示" })], running), null);
});

test("what is sent for every choice, full-auto state and reason", () => {
  const reasons = [
    browserSwitchReason({ planMode: false, shopSelected: false, status }),
    browserSwitchReason({ planMode: true, shopSelected: false, status }),
    browserSwitchReason({ planMode: false, shopSelected: true, status }),
    browserSwitchReason({ planMode: false, shopSelected: false, status: null }),
    browserSwitchReason({ planMode: false, shopSelected: false, status: { ...status, enabled: false } }),
    browserSwitchReason({ planMode: false, shopSelected: false, status: { ...status, reachable: false } }),
  ];
  for (const choice of [null, true, false] as BrowserChoice[]) for (const fullAuto of [true, false]) for (const reason of reasons) {
    const wanted = choice === null ? !fullAuto : choice;
    assert.equal(browserWanted(choice, fullAuto), wanted);
    const view = browserSwitch({ choice, fullAuto, reason });
    assert.equal(view.on, wanted && !reason);
    if (reason) assert.deepEqual([view.label, view.title], ["浏览器", reason]);
    else assert.equal(view.label, fullAuto ? "本轮浏览器" : wanted ? "浏览器：自动" : "浏览器：关");
  }
  assert.match(browserSwitch({ choice: null, fullAuto: true, reason: "" }).title, /默认不用浏览器/);
  assert.match(browserSwitch({ choice: null, fullAuto: false, reason: "" }).title, /点一下可在本对话关闭/);
  assert.match(browserSwitch({ choice: false, fullAuto: false, reason: "" }).title, /点一下恢复自动/);
});

test("click and after-send rules", () => {
  // Normal conversation: automatic <-> off, and off lasts.
  assert.equal(toggleBrowserChoice(null, false), false);
  assert.equal(toggleBrowserChoice(false, false), null);
  assert.equal(toggleBrowserChoice(true, false), false);
  // Full-auto: off until clicked; a click covers one message.
  assert.equal(toggleBrowserChoice(null, true), true);
  assert.equal(toggleBrowserChoice(false, true), true);
  assert.equal(toggleBrowserChoice(true, true), null);
  assert.equal(browserChoiceAfterSend(false), false);
  assert.equal(browserChoiceAfterSend(true), null);
  assert.equal(browserChoiceAfterSend(null), null);
});

test("banner text names the site, with a fallback", () => {
  const login = { kind: "browser_needs_login", host: "example.com", seq: 1 } as const;
  const auto = { choice: null, fullAuto: false };
  const sentence = "example.com 需要登录。请打开 AI 浏览器登录，完成后回到这里发“继续”。";
  assert.equal(browserBannerText(login, auto), sentence);
  assert.equal(browserBannerText(login, { choice: false, fullAuto: false }), `${sentence}发送前请打开浏览器开关。`);
  for (const choice of [null, true, false] as BrowserChoice[]) {
    assert.equal(browserBannerText(login, { choice, fullAuto: true }), `${sentence}发送前请重新打开“本轮浏览器”开关。`);
  }
  assert.equal(browserBannerText(login, { choice: true, fullAuto: false }), sentence);
  assert.match(browserBannerText({ kind: "browser_needs_verification", host: "", seq: 1 }, auto), /^这个网站要求验证/);
  assert.equal(browserCardStatusText({ ...status, busy: true }), "状态：已启用，AI 正在使用。");
});

test("the browser choice survives the draft's own session and is settled after each send", async () => {
  const view = await readFile(new URL("../app/ai-pi-agent-view.tsx", import.meta.url), "utf8");
  const count = (value: string) => view.split(value).length - 1;
  assert.equal(count("setNetworkEnabled(false)"), 5);
  assert.equal(count("setNetworkEnabled(false); setImageGenEnabled(false); setBrowserChoice(browserChoiceAfterSend);"), 4);
  // Another conversation starts undecided; the first send keeps the draft's choice.
  assert.equal(count("if (!keepBrowserChoice) setBrowserChoice(null);"), 1);
  assert.equal(count("selectSession(id, true);"), 1);
  assert.equal(count("selectSession(recovered.id, true)"), 1);
});

test("the AI browser card leads the management page and has its own quick entry", async () => {
  const view = await readFile(new URL("../app/ai-module-view.tsx", import.meta.url), "utf8");
  const panel = view.slice(view.indexOf('id="ai-panel-management"'));
  // Its own Suspense closes before the slow management page starts.
  assert.match(panel, /<Suspense[^\n]*>\s*<AiBrowserSettingsView \/>\s*<\/Suspense>\s*<Suspense[^\n]*>\s*<AiAssistantView [^\n]*workspace="management"/);
  assert.equal(view.split("<AiBrowserSettingsView />").length - 1, 1);
  assert.match(view, /\{ id: "ai-browser", [^\n]*zone: "AI 管理", view: "management", adminOnly: true,[^\n]*\n\s*\{ id: "management",/);
});

test("a forbidden step shows in the banner; card results are steps only and hide nothing", () => {
  const forbidden = notice(2, "browser_action_forbidden");
  const shown = { kind: "browser_action_forbidden", host: "example.com", seq: 2 } as const;
  assert.deepEqual(selectBrowserBanner([start(1), forbidden, end(3), start(4), end(5)], done), shown);
  assert.equal(browserBannerText(shown, { choice: null, fullAuto: false }), "这一步需要你自己操作。请打开 AI 浏览器在 example.com 上完成，然后回到这里发“继续”。");
  for (const code of ["browser_action_done", "browser_action_failed", "browser_action_rejected"]) {
    assert.equal(isBrowserNotice({ code }), true);
    assert.equal(selectBrowserBanner([notice(1, code)], done), null);
    assert.deepEqual(selectBrowserBanner([notice(1, "browser_needs_login"), notice(2, code)], done), { kind: "browser_needs_login", host: "example.com", seq: 1 });
  }
  assert.equal(browserToolName({ name: "browser_act" }), "browser_act");
});

test("switch titles and the settings card say what can and cannot be done", async () => {
  for (const [choice, fullAuto] of [[null, false], [true, true]] as const) {
    const title = browserSwitch({ choice, fullAuto, reason: "" }).title;
    assert.match(title, /先请你确认/);
    assert.doesNotMatch(title, /只能看|不能点击/);
  }
  const card = await readFile(new URL("../app/ai-browser-settings-view.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(card, /只看不操作|不能点击/);
  assert.match(card, /不付款、不填密码/);
});
