import assert from "node:assert/strict";
import test from "node:test";
import { filterModelThinkingOptions, modelThinkingTriggerLabel, type ModelThinkingOption } from "../app/ai-composer-controls";

const options: ModelThinkingOption[] = [
  { id: "m-sonnet", label: "Sonnet 5.5 · 默认" },
  { id: "m-gpt", label: "GPT-5 Vision", searchText: "openai gpt5" },
  { id: "m-plain", label: "Plain Text · 纯文本" },
];

test("filterModelThinkingOptions matches label or searchText, case/locale-insensitive, same as SearchableSelect", () => {
  assert.deepEqual(filterModelThinkingOptions(options, ""), options);
  assert.deepEqual(filterModelThinkingOptions(options, "   "), options);
  assert.deepEqual(filterModelThinkingOptions(options, "sonnet"), [options[0]]);
  assert.deepEqual(filterModelThinkingOptions(options, "SONNET"), [options[0]]);
  assert.deepEqual(filterModelThinkingOptions(options, "纯文本"), [options[2]]);
  // Matches via searchText even when the query is absent from label itself.
  assert.deepEqual(filterModelThinkingOptions(options, "openai"), [options[1]]);
  assert.deepEqual(filterModelThinkingOptions(options, "没有这个模型"), []);
});

test("modelThinkingTriggerLabel pairs model and thinking level, Auto for unset/off, placeholder when no model", () => {
  assert.equal(modelThinkingTriggerLabel("Sonnet 5.5", "high"), "Sonnet 5.5 · High");
  assert.equal(modelThinkingTriggerLabel("Sonnet 5.5", ""), "Sonnet 5.5 · Auto");
  assert.equal(modelThinkingTriggerLabel("Sonnet 5.5", null), "Sonnet 5.5 · Auto");
  assert.equal(modelThinkingTriggerLabel("Sonnet 5.5", undefined), "Sonnet 5.5 · Auto");
  // "off" is never shown distinctly in the live picker (matches ThinkingControl's
  // existing thinkingShortLabel semantics) -- only ExecutionPopover's historical
  // effective-level display shows "关闭" for a literal recorded "off".
  assert.equal(modelThinkingTriggerLabel("Sonnet 5.5", "off"), "Sonnet 5.5 · Auto");
  assert.equal(modelThinkingTriggerLabel(undefined, "high"), "未选择模型");
  assert.equal(modelThinkingTriggerLabel(undefined, "high", "没有可用模型"), "没有可用模型");
});
