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

const { aiToolRegistry, getToolsForPrincipal } = await import("../lib/ai/tool-registry");

const L1_ADMIN_TOOLS = [
  "query_dingtalk_workspace",
  "prepare_dingtalk_action_draft",
  "generate_business_file",
  "get_system_autoimport_status",
  "get_daily_work_traces",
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

test("L1 admin sees all 5 DingTalk/file/system/work-trace tools on ai_chat & dingtalk_chat; L2/L3 see zero", () => {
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
  for (const blockedSurface of ["codex_mcp", "pi_agent", "ai_agent"] as const) {
    const names = new Set(getToolsForPrincipal(l1Admin, blockedSurface).map((t) => t.name));
    assert.ok(
      !names.has("get_daily_work_traces"),
      `SURFACE LEAK: get_daily_work_traces must never be exposed on ${blockedSurface}`,
    );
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

const BUSINESS_DRAFT_TOOLS = [
  ["prepare_inventory_plan_action_draft", "execute_inventory_plan_action"],
  ["prepare_workflow_operation_action_draft", "execute_workflow_operation_action"],
  ["prepare_auxiliary_config_action_draft", "execute_auxiliary_config_action"],
] as const;

test("DingTalk business drafts share the web schemas and stay L1-only, draft-only", () => {
  const byName = new Map(aiToolRegistry.map((entry) => [entry.name, entry]));
  let subActions = 0;
  for (const [draftName, executeName] of BUSINESS_DRAFT_TOOLS) {
    const draft = byName.get(draftName);
    const execute = byName.get(executeName);
    assert.ok(draft && execute, `${draftName} must be registered`);
    assert.equal(draft.inputSchema, execute.inputSchema);
    assert.deepEqual(draft.execution.allowedSurfaces, ["dingtalk_chat"]);
    assert.deepEqual(execute.execution.allowedSurfaces, ["pi_business"]);
    assert.equal(draft.execution.mode, "direct");
    assert.equal(draft.scopePolicy, "unscoped_only");
    subActions += (draft.inputSchema as { properties: { subAction: { enum: string[] } } }).properties.subAction.enum.length;
    for (const surface of ["ai_chat", "dingtalk_chat", "pi_agent", "pi_business"] as const) {
      for (const actor of [l1Admin, l2Operator, l2ScopedAdmin, l3Colleague]) {
        const visible = getToolsForPrincipal(actor, surface).some((t) => t.name === draftName);
        assert.equal(visible, actor === l1Admin && surface === "dingtalk_chat", `${draftName} ${actor.email} ${surface}`);
      }
    }
  }
  assert.equal(subActions, 27);
  const dingtalk = getToolsForPrincipal(l1Admin, "dingtalk_chat").map((t) => t.name);
  assert.equal(new Set(dingtalk).size, dingtalk.length);
  assert.ok(dingtalk.length <= 100, `dingtalk_chat catalog has ${dingtalk.length} tools`);
  assert.ok(!dingtalk.some((name) => name.startsWith("execute_") || name.includes("browser")));
});

test("DingTalk business draft handler refuses other surfaces and extra arguments", async () => {
  const handler = aiToolRegistry.find((entry) => entry.name === "prepare_workflow_operation_action_draft")!.handler;
  const args = { subAction: "create_work_plan", title: "t", data: { title: "t" } };
  const contextOn = (surface: "ai_chat" | "dingtalk_chat") =>
    ({ principal: l1Admin, surface }) as unknown as NonNullable<Parameters<typeof handler>[1]>;
  await assert.rejects(
    async () => handler(args, contextOn("ai_chat")),
    /只用于钉钉对话/,
  );
  await assert.rejects(
    async () => handler({ ...args, sourceConversationId: "cid-x" }, contextOn("dingtalk_chat")),
  );
});
