import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { validateToolArguments, validateToolRegistry } from "../lib/ai/tool-registry-contract";

registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "cloudflare:workers") return { url: "data:text/javascript,export const env={};", shortCircuit: true };
  return nextResolve(specifier, context);
} });
const { aiToolRegistry, getToolsForPrincipal, getOpenAiTools, getAnthropicTools } = await import("../lib/ai/tool-registry");
const admin = { email: "network-admin@example.invalid", displayName: "合成管理员", role: "admin" as const, scope: null };
const scopedAdmin = { ...admin, email: "network-scoped-admin@example.invalid", scope: { warehouses: [], channels: [], platforms: ["京东"] } };
const operator = { email: "network-operator@example.invalid", displayName: "合成运营", role: "operator" as const, scope: null };
const names = ["web_search", "web_fetch", "image_generate"];

test("external-network tools are admin-only, pi_business-only background jobs with matching provider schemas", () => {
  validateToolRegistry(aiToolRegistry);
  const available = getToolsForPrincipal(admin, "pi_business").map(item => item.name);
  for (const name of names) {
    assert.ok(available.includes(name), name);
    const entry = aiToolRegistry.find(item => item.name === name)!;
    assert.equal(entry.risk, "external_network");
    assert.equal(entry.execution.mode, "background_job");
    assert.deepEqual(entry.execution.allowedSurfaces, ["pi_business"]);
    assert.deepEqual(entry.allowedRoles, ["admin"]);
    assert.equal(entry.scopePolicy, "unscoped_only");
    assert.equal(entry.annotations.openWorldHint, true);
    assert.deepEqual(getOpenAiTools(admin, "pi_business").find(item => item.function.name === name)?.function.parameters,
      getAnthropicTools(admin, "pi_business").find(item => item.name === name)?.input_schema);
    for (const surface of ["ai_chat", "pi_agent", "dingtalk_chat", "ai_agent", "codex_mcp"] as const) {
      assert.ok(!getToolsForPrincipal(admin, surface).some(item => item.name === name), `${name} must not reach ${surface}`);
    }
  }
});

test("external-network tools are invisible to a non-admin or a scope-restricted admin", () => {
  for (const name of names) {
    assert.ok(!getToolsForPrincipal(operator, "pi_business").some(item => item.name === name), name);
    assert.ok(!getToolsForPrincipal(scopedAdmin, "pi_business").some(item => item.name === name), name);
  }
});

test("web_search rejects a query over 200 characters and validates additionalProperties", () => {
  const entry = aiToolRegistry.find(item => item.name === "web_search")!;
  validateToolArguments({ query: "合成查询" }, entry.inputSchema);
  assert.throws(() => validateToolArguments({ query: "x".repeat(201) }, entry.inputSchema));
  assert.throws(() => validateToolArguments({ query: "合成查询", extra: "x" }, entry.inputSchema));
});

test("web_fetch accepts any public URL shape at the schema level (safety enforced server-side)", () => {
  const entry = aiToolRegistry.find(item => item.name === "web_fetch")!;
  validateToolArguments({ url: "https://example.com/any/path" }, entry.inputSchema);
  assert.throws(() => validateToolArguments({ url: "" }, entry.inputSchema));
});

test("image_generate requires only prompt; modelProfileId/size are optional but validated when given", () => {
  const entry = aiToolRegistry.find(item => item.name === "image_generate")!;
  validateToolArguments({ modelProfileId: "profile-1", prompt: "合成草稿", size: "1024x1024" }, entry.inputSchema);
  // S4 (coordinator review): the server always uses the operation's own
  // authorized profile/size, so the model does not have to restate them --
  // only `prompt` is required at the schema level. A restated value still
  // must be one of the known sizes; an unknown size is still rejected.
  validateToolArguments({ prompt: "合成草稿" }, entry.inputSchema);
  assert.throws(() => validateToolArguments({ modelProfileId: "profile-1", prompt: "合成草稿", size: "2048x2048" }, entry.inputSchema));
});

test("every network tool handler refuses a call outside the persistent Pi gateway", async () => {
  for (const name of names) {
    const entry = aiToolRegistry.find(item => item.name === name)!;
    for (const extra of [{ surface: "ai_chat" as const }, { persistentPiGateway: false }, { providerCallId: undefined }]) {
      await assert.rejects(entry.handler({}, { principal: admin, surface: "pi_business", requestId: "parent-op",
        providerCallId: "stable-invoke", persistentPiGateway: true, ...extra } as never),
      (error: unknown) => (error as { code?: string }).code === "forbidden");
    }
  }
});

test("a network tool handler still refuses even through the real Pi gateway shape (execution happens in Django, never here)", async () => {
  for (const name of names) {
    const entry = aiToolRegistry.find(item => item.name === name)!;
    await assert.rejects(entry.handler({}, { principal: admin, surface: "pi_business", requestId: "parent-op",
      providerCallId: "stable-invoke", persistentPiGateway: true }),
    (error: unknown) => (error as { code?: string }).code === "forbidden");
  }
});
