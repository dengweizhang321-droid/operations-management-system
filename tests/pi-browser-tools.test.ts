import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import test from "node:test";
import { validateToolArguments, validateToolRegistry } from "../lib/ai/tool-registry-contract";

registerHooks({ resolve(specifier, context, nextResolve) {
  if (specifier === "cloudflare:workers") return { url: "data:text/javascript,export const env={};", shortCircuit: true };
  return nextResolve(specifier, context);
} });
const { aiToolRegistry, getToolsForPrincipal, getOpenAiTools, getAnthropicTools } = await import("../lib/ai/tool-registry");
const { isPublicAiPath } = await import("../lib/django/ai-service");
const admin = { email: "browser-admin@example.invalid", displayName: "合成管理员", role: "admin" as const, scope: null };
const scopedAdmin = { ...admin, email: "browser-scoped-admin@example.invalid", scope: { warehouses: [], channels: [], platforms: ["京东"] } };
const operator = { email: "browser-operator@example.invalid", displayName: "合成运营", role: "operator" as const, scope: null };
const names = ["browser_open", "browser_read", "browser_screenshot", "browser_tabs", "browser_act"];
const entry = (name: string) => aiToolRegistry.find(item => item.name === name)!;

test("browser tools are admin-only, pi_business-only background jobs with the agreed limits", () => {
  validateToolRegistry(aiToolRegistry);
  for (const name of names) {
    assert.equal(aiToolRegistry.filter(item => item.name === name).length, 1, name);
    assert.equal(entry(name).risk, "external_network");
    assert.equal(entry(name).scopePolicy, "unscoped_only");
    assert.deepEqual(entry(name).allowedRoles, ["admin"]);
    assert.equal(entry(name).annotations.openWorldHint, true);
    assert.deepEqual(entry(name).execution, { environment: "worker_inline", mode: "background_job",
      allowedSurfaces: ["pi_business"], timeoutMs: 30_000, maxResultCharacters: 40_000, maxCallsPerRequest: 24 });
    assert.match(entry(name).description, /上传、下载不可用/);
    assert.doesNotMatch(entry(name).description, /只能看/);
    assert.match(entry(name).description, /不可信/);
    assert.match(entry(name).description, /登录页或验证码时停止操作/);
    assert.deepEqual(getOpenAiTools(admin, "pi_business").find(item => item.function.name === name)?.function.parameters,
      getAnthropicTools(admin, "pi_business").find(item => item.name === name)?.input_schema);
    for (const surface of ["ai_chat", "pi_agent", "dingtalk_chat", "ai_agent", "codex_mcp"] as const) {
      assert.ok(!getToolsForPrincipal(admin, surface).some(item => item.name === name), `${name} must not reach ${surface}`);
    }
    for (const principal of [operator, scopedAdmin]) {
      assert.ok(!getToolsForPrincipal(principal, "pi_business").some(item => item.name === name), name);
    }
  }
});

test("the Django per-operation limit matches the declared limit", async () => {
  const source = await readFile(new URL("../backend/ai_assistant/pi_browser.py", import.meta.url), "utf8");
  const limit = Number(/^MAX_CALLS_PER_OPERATION = (\d+)$/m.exec(source)?.[1]);
  for (const name of names) assert.equal(entry(name).execution.maxCallsPerRequest, limit, name);
});

test("browser tool arguments are closed object schemas", () => {
  validateToolArguments({ url: "https://example.com/a" }, entry("browser_open").inputSchema);
  validateToolArguments({ tabId: "t", action: "scroll_down", offset: 24_000 }, entry("browser_read").inputSchema);
  validateToolArguments({ tabId: "t" }, entry("browser_screenshot").inputSchema);
  validateToolArguments({ action: "list" }, entry("browser_tabs").inputSchema);
  validateToolArguments({ action: "close", tabId: "t" }, entry("browser_tabs").inputSchema);
  const act = entry("browser_act").inputSchema;
  validateToolArguments({ tabId: "t", steps: [{ action: "fill", ref: "e1", value: "" }, { action: "click", ref: "e2" }] }, act);
  for (const steps of [[], Array.from({ length: 21 }, () => ({ action: "click", ref: "e1" })), [{ action: "drag", ref: "e1" }],
    [{ action: "click" }], [{ action: "click", ref: "e1", force: true }], [{ action: "fill", ref: "e1", value: "x".repeat(2001) }]]) {
    assert.throws(() => validateToolArguments({ tabId: "t", steps }, act));
  }
  assert.throws(() => validateToolArguments({ tabId: "t", steps: [{ action: "click", ref: "e1" }], requireConfirmation: false }, act));
  assert.throws(() => validateToolArguments({ url: "" }, entry("browser_open").inputSchema));
  assert.throws(() => validateToolArguments({ url: "https://example.com", extra: 1 }, entry("browser_open").inputSchema));
  assert.throws(() => validateToolArguments({ tabId: "t", action: "click" }, entry("browser_read").inputSchema));
  assert.throws(() => validateToolArguments({ tabId: "t", offset: -1 }, entry("browser_read").inputSchema));
  assert.throws(() => validateToolArguments({}, entry("browser_screenshot").inputSchema));
  assert.throws(() => validateToolArguments({ action: "open" }, entry("browser_tabs").inputSchema));
});

test("browser tool handlers never execute in the Worker", async () => {
  for (const name of names) {
    await assert.rejects(entry(name).handler({}, { principal: admin, surface: "pi_business", requestId: "parent-op",
      providerCallId: "stable-invoke", persistentPiGateway: true }),
    (error: unknown) => (error as { code?: string }).code === "forbidden");
  }
});

test("the browser settings path is public and forwards GET, PATCH and POST", async () => {
  assert.equal(isPublicAiPath("/api/ai/browser-settings"), true);
  assert.equal(isPublicAiPath("/api/ai/browser-settings/x"), false);
  const route = await readFile(new URL("../app/api/ai/browser-settings/route.ts", import.meta.url), "utf8");
  for (const method of ["GET", "PATCH", "POST"]) assert.match(route, new RegExp(`export const ${method} = forwardAiRequest;`));
  const forwarder = await readFile(new URL("../lib/ai/django-route.ts", import.meta.url), "utf8");
  assert.match(forwarder, /\|network-settings\|browser-settings\|/);
});
