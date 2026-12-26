import assert from "node:assert/strict";
import test from "node:test";
import { ACTION_CONFIRM_RELAY_TIMEOUT_MS, ACTION_CONFIRM_TIMEOUT_MS, confirmFailureText } from "../lib/ai/draft-confirm";

test("a confirm without an answer is never reported as not executed", () => {
  for (const [status, data] of [[null, null], [503, { error: "AI 服务暂时不可用。" }], [502, {}]] as const) {
    const text = confirmFailureText(status, data, "AB12");
    assert.match(text, /不要重新生成/);
    assert.match(text, /确认 AB12/);
  }
  assert.equal(confirmFailureText(503, { error: "结果不确定：请先到系统里核对" }, "AB12"), "结果不确定：请先到系统里核对");
  assert.equal(confirmFailureText(409, { error: "草稿内容已变化" }), "草稿内容已变化");
  // The page outwaits the relay, and the relay outwaits the slowest backend call (25s + 120s).
  assert.ok(ACTION_CONFIRM_TIMEOUT_MS > ACTION_CONFIRM_RELAY_TIMEOUT_MS && ACTION_CONFIRM_RELAY_TIMEOUT_MS > 145_000);
});
