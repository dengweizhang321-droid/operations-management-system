import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import test from "node:test";
import { validateToolRegistry } from "../lib/ai/tool-registry-contract";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env={};", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const {
  aiToolRegistry,
  getAnthropicTools,
  getOpenAiTools,
  getToolsForPrincipal,
} = await import("../lib/ai/tool-registry");

const S1_2_ADMITTED_TOOLS = [
  "read_skill_reference",
  "get_jd_cs_manager",
  "get_jd_hot_keywords",
  "get_jd_sku_keyword_ranks",
] as const;

const REQUIRED_SURFACES = [
  "ai_chat",
  "dingtalk_chat",
  "pi_agent",
  "codex_mcp",
  "test",
] as const;

test("S1-2: read_skill_reference and JD batch3 read-only tools are admitted across ai_chat, dingtalk_chat, pi_agent, codex_mcp and test", () => {
  validateToolRegistry(aiToolRegistry);
  for (const name of S1_2_ADMITTED_TOOLS) {
    const entry = aiToolRegistry.find((item) => item.name === name);
    assert.ok(entry, `${name} must exist in aiToolRegistry`);
    assert.equal(entry.risk, "read_only");
    assert.equal(entry.annotations.readOnlyHint, true);
    assert.equal(entry.scopePolicy, "principal_scope");
    assert.equal(entry.execution.mode, "direct");
    assert.equal(entry.inputSchema.additionalProperties, false);
    for (const surface of REQUIRED_SURFACES) {
      assert.ok(
        (entry.execution.allowedSurfaces as readonly string[]).includes(surface),
        `${name} must allow surface ${surface}`,
      );
    }
    for (const role of ["viewer", "analyst", "operator", "admin"] as const) {
      const principal = { email: `${role}@example.invalid`, displayName: role, role, scope: null };
      for (const surface of REQUIRED_SURFACES) {
        const openAi = getOpenAiTools(principal, surface, aiToolRegistry).find((t) => t.function.name === name);
        const anthropic = getAnthropicTools(principal, surface, aiToolRegistry).find((t) => t.name === name);
        assert.ok(openAi, `${name} missing from OpenAI tools for ${role} on ${surface}`);
        assert.ok(anthropic, `${name} missing from Anthropic tools for ${role} on ${surface}`);
        assert.deepEqual(openAi.function.parameters, anthropic.input_schema);
      }
    }
  }
});

test("S1-2: security red lines on pi_agent and dingtalk_chat remain strictly enforced", () => {
  const admin = { email: "admin@example.invalid", displayName: "Admin", role: "admin" as const, scope: null };
  const piNames = new Set(getToolsForPrincipal(admin, "pi_agent", aiToolRegistry).map((t) => t.name));
  for (const forbidden of [
    "run_pandas_analysis",
    "get_customer_service_conversations",
    "get_workflow_page_data",
    "get_automation_run_status",
  ]) {
    assert.equal(piNames.has(forbidden), false, `pi_agent must NEVER expose ${forbidden}`);
  }

  const dingtalkNames = new Set(getToolsForPrincipal(admin, "dingtalk_chat", aiToolRegistry).map((t) => t.name));
  for (const forbidden of [
    "search_personal_memory",
    "search_system_knowledge",
    "web_search",
    "web_fetch",
    "prepare_pi_work_plan",
  ]) {
    assert.equal(dingtalkNames.has(forbidden), false, `dingtalk_chat must NEVER expose ${forbidden}`);
  }
});

test("S1-2: README reflects DingTalk and Pi Agent read-only admission for JD batch3 tools", async () => {
  const readme = await readFile(new URL("../README.md", import.meta.url), "utf8");
  assert.doesNotMatch(readme, /不对钉钉机器人和 Pi Agent 开放/);
  assert.match(readme, /get_jd_cs_manager.*get_jd_hot_keywords.*get_jd_sku_keyword_ranks/);
});
