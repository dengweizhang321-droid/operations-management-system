import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";
import { aiToolSurfaces } from "../lib/ai/tool-registry-contract";

registerHooks({ resolve(specifier, context, nextResolve) {
  return specifier === "cloudflare:workers" ? { url: "data:text/javascript,export const env={};", shortCircuit: true } : nextResolve(specifier, context);
} });
const { getToolsForPrincipal } = await import("../lib/ai/tool-registry");
const admin: AppPrincipal = { email: "synthetic@example.invalid", displayName: "Synthetic", role: "admin", scope: null };
const TOOL_NAME = "propose_agent_handoff";

// B3 review finding 5: propose_agent_handoff is a Chat-only suggestion tool
// with no write permission of its own (see tool-registry.ts's comment on the
// entry). It must never be visible on any other surface, in particular not
// dingtalk_chat (no Agent to hand off to there), ai_agent/pi_agent (Agent
// suggesting a handoff to itself would be meaningless) or codex_mcp (an
// external MCP client has no "交给 Agent" button to show).
test("propose_agent_handoff is only visible on the ai_chat surface", () => {
  assert.equal(getToolsForPrincipal(admin, "ai_chat").some(entry => entry.name === TOOL_NAME), true);
  for (const surface of aiToolSurfaces.filter(value => value !== "ai_chat" && value !== "test")) {
    assert.equal(getToolsForPrincipal(admin, surface).some(entry => entry.name === TOOL_NAME), false,
      `propose_agent_handoff must not be visible on surface ${surface}`);
  }
});
