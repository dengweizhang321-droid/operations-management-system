import test from "node:test";
import assert from "node:assert/strict";
import { piLiveText } from "../lib/ai/pi-live-text";

const event = (type: string, data: Record<string, unknown>, operationId = "op") => ({ type, data, operationId });
test("Pi replays one public preview, ignores duplicates, and replaces it with the runner answer", () => {
  const events = [
    event("provider_text_delta", { messageId: "r1", offset: 0, text: "别人的结果" }, "other"),
    event("assistant_message", { text: "第一轮" }),
    event("provider_text_delta", { messageId: "r2", offset: 0, text: "中😀" }),
    event("provider_text_delta", { messageId: "r2", offset: 0, text: "中😀" }),
    event("provider_text_delta", { messageId: "r2", offset: 3, text: "文" }),
  ];
  assert.equal(piLiveText(events, "op"), "中😀文");
  events.push(event("provider_text_end", { messageId: "r2" }), event("text_delta", { text: "中😀文" }));
  assert.equal(piLiveText(events, "op"), "中😀文");
  events.push(event("assistant_message", { messageId: "r2", text: "中😀文" }));
  assert.equal(piLiveText(events, "op"), "");
});

test("an earlier runner result never clears the next dispatch preview", () => {
  const events = [event("provider_text_delta", { messageId: "a", offset: 0, text: "A" }),
    event("provider_text_end", { messageId: "a" })];
  assert.equal(piLiveText(events, "op"), "A");
  events.push(event("provider_text_delta", { messageId: "b", offset: 0, text: "B" }),
    event("text_delta", { text: "A" }), event("assistant_message", { messageId: "a", text: "A" }));
  assert.equal(piLiveText(events, "op"), "B");
});

test("without options, piLiveText behaves exactly as before (regression)", () => {
  const events = [
    event("provider_text_delta", { messageId: "r2", offset: 0, text: "中😀" }),
    event("provider_text_delta", { messageId: "r2", offset: 3, text: "文" }),
  ];
  assert.equal(piLiveText(events, "op"), piLiveText(events, "op", undefined));
  assert.equal(piLiveText(events, "op"), "中😀文");
  // An unbound answer leaves an in-progress preview untouched when the option is absent.
  events.push(event("assistant_message", { text: "不同回合的无绑定答案" }));
  assert.equal(piLiveText(events, "op"), "中😀文");
  assert.equal(piLiveText(events, "op"), piLiveText(events, "op", {}));
});

test("clearOnUnboundAnswer clears the preview when an assistant_message has no matching messageId", () => {
  const events = [
    event("provider_text_delta", { messageId: "r2", offset: 0, text: "中😀" }),
    event("provider_text_delta", { messageId: "r2", offset: 3, text: "文" }),
  ];
  assert.equal(piLiveText(events, "op", { clearOnUnboundAnswer: true }), "中😀文");
  events.push(event("assistant_message", { text: "未绑定 messageId 的正式答案" }));
  assert.equal(piLiveText(events, "op", { clearOnUnboundAnswer: true }), "");
  // A bound answer still clears normally with the option on.
  const bound = [
    event("provider_text_delta", { messageId: "r3", offset: 0, text: "已绑定" }),
    event("assistant_message", { messageId: "r3", text: "已绑定" }),
  ];
  assert.equal(piLiveText(bound, "op", { clearOnUnboundAnswer: true }), "");
});
