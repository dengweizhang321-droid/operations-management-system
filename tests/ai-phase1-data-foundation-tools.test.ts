import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";

registerHooks({
  resolve(specifier, context, nextResolve) {
    return specifier === "cloudflare:workers"
      ? { url: "data:text/javascript,export const env={};", shortCircuit: true }
      : nextResolve(specifier, context);
  },
});

const { getToolsForPrincipal } = await import("../lib/ai/tool-registry");

const admin: AppPrincipal = {
  email: "admin@example.invalid",
  displayName: "Admin",
  role: "admin",
  scope: null,
};
const analyst: AppPrincipal = { ...admin, email: "analyst@example.invalid", role: "analyst" };
const viewer: AppPrincipal = { ...admin, email: "viewer@example.invalid", role: "viewer" };

test("Phase 1 new tools are registered on ai_chat/pi_agent/codex_mcp and excluded from dingtalk_chat", () => {
  const newReadTools = [
    "get_sales_subdivision_analysis",
    "get_product_subdivision_mapping",
    "get_netshop_sku_attributes",
  ];
  for (const surface of ["ai_chat", "ai_agent", "pi_agent", "codex_mcp"] as const) {
    const names = new Set(getToolsForPrincipal(admin, surface).map((entry) => entry.name));
    for (const tool of newReadTools) {
      assert.equal(names.has(tool), true, `${tool} should be visible on ${surface}`);
    }
  }
  const dingtalkNames = new Set(getToolsForPrincipal(admin, "dingtalk_chat").map((entry) => entry.name));
  for (const tool of newReadTools) {
    assert.equal(dingtalkNames.has(tool), false, `${tool} must not auto-open on dingtalk_chat`);
  }
  const viewerNames = new Set(getToolsForPrincipal(viewer, "ai_chat").map((entry) => entry.name));
  for (const tool of newReadTools) {
    assert.equal(viewerNames.has(tool), false, `${tool} must not be exposed to viewer`);
  }
});

test("request_codex_domain_dataset is restricted to unscoped admin on pi_agent only", () => {
  const piAdmin = new Set(getToolsForPrincipal(admin, "pi_agent").map((e) => e.name));
  assert.equal(piAdmin.has("request_codex_domain_dataset"), true);
  const piAnalyst = new Set(getToolsForPrincipal(analyst, "pi_agent").map((e) => e.name));
  assert.equal(piAnalyst.has("request_codex_domain_dataset"), false);
  const chatAdmin = new Set(getToolsForPrincipal(admin, "ai_chat").map((e) => e.name));
  assert.equal(chatAdmin.has("request_codex_domain_dataset"), false);
});
