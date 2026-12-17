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

const L1_ADMIN_TOOLS = [
  "query_dingtalk_workspace",
  "prepare_dingtalk_action_draft",
  "generate_business_file",
  "get_system_autoimport_status",
] as const;

const l1Admin: AppPrincipal = {
  email: "boss@teruisi.local",
  displayName: "Boss",
  role: "admin",
  scope: null,
};
const l2Operator: AppPrincipal = {
  email: "op@teruisi.local",
  displayName: "Operator",
  role: "operator",
  scope: { warehouses: ["主仓"], channels: [], platforms: ["京东"] },
};
const l2ScopedAdmin: AppPrincipal = {
  email: "scoped-admin@teruisi.local",
  displayName: "Scoped Admin",
  role: "admin",
  scope: { warehouses: ["主仓"], channels: [], platforms: ["京东"] },
};
const l3Colleague: AppPrincipal = {
  email: "colleague-staff99@dingtalk.local",
  displayName: "Colleague",
  role: "viewer",
  scope: { warehouses: [], channels: [], platforms: [] },
};

test("L1 admin sees all 4 DingTalk/file/system tools on ai_chat & dingtalk_chat; L2/L3 see zero", () => {
  for (const surface of ["ai_chat", "dingtalk_chat"] as const) {
    const l1Names = new Set(getToolsForPrincipal(l1Admin, surface).map((t) => t.name));
    for (const name of L1_ADMIN_TOOLS) {
      assert.ok(l1Names.has(name), `L1 admin missing ${name} on ${surface}`);
    }
    for (const [label, actor] of [
      ["L2 operator", l2Operator],
      ["L2 scoped admin", l2ScopedAdmin],
      ["L3 colleague viewer", l3Colleague],
    ] as const) {
      const names = new Set(getToolsForPrincipal(actor, surface).map((t) => t.name));
      for (const name of L1_ADMIN_TOOLS) {
        assert.ok(!names.has(name), `RBAC LEAK: ${label} saw ${name} on ${surface}`);
      }
    }
  }
});

test("DingTalk action draft schema never exposes personal chat send", () => {
  const draftTool = getToolsForPrincipal(l1Admin, "dingtalk_chat").find(
    (t) => t.name === "prepare_dingtalk_action_draft",
  );
  assert.ok(draftTool, "prepare_dingtalk_action_draft must be registered");
  const kinds = (draftTool.inputSchema as { properties: { actionKind: { enum: string[] } } }).properties.actionKind.enum;
  assert.ok(kinds.includes("dingtalk_bot_notify_draft"), "Enterprise bot notify draft must exist");
  assert.ok(kinds.includes("dingtalk_oa_approve_draft"));
  assert.ok(kinds.includes("dingtalk_mail_draft"));
  assert.ok(kinds.includes("system_autoimport_trigger_draft"));
  assert.ok(!kinds.some((k) => k.includes("personal_dm") || k.includes("chat_send")));
});
