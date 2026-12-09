import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

const source = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("web search settings always send an explicit baseUrl so clearing it reaches the backend", async () => {
  const view = await source("../app/ai-network-tools-settings-view.tsx");
  // body.baseUrl must be assigned unconditionally inside the bocha/tavily branch: an
  // `if (draft.baseUrl.trim()) body.baseUrl = ...` guard would omit the field when the
  // admin clears the input, and web_search_settings.save() then keeps the previous
  // provider's stored base_url instead of resetting to the new provider's default.
  const saveBody = view.slice(view.indexOf("const body: Record<string, JsonValue>"), view.indexOf("const next = await requestJson<Settings>(endpoint, { method: \"PATCH\""));
  assert.match(saveBody, /body\.baseUrl = draft\.baseUrl\.trim\(\);/);
  assert.doesNotMatch(saveBody, /if \(draft\.baseUrl\.trim\(\)\) body\.baseUrl/);
});

test("switching the web search provider clears the draft base URL", async () => {
  const view = await source("../app/ai-network-tools-settings-view.tsx");
  assert.match(
    view,
    /onChange=\{\(event\) => setDraft\(\{ \.\.\.draft, provider: event\.target\.value as SearchProvider, apiKey: "", baseUrl: "" \}\)\}/,
  );
});
