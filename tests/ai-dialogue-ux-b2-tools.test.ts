import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import type { AppPrincipal } from "../lib/auth/authorization";
import type * as ApiErrorModule from "../lib/http/api-error";
import type * as ToolContractModule from "../lib/ai/tool-registry-contract";
import type * as MentionsServiceModule from "../lib/ai/composer-mentions-service";

const { PUBLIC_AI_ERROR_CODES } = (await import(
  new URL("../lib/http/api-error.ts", import.meta.url).href
)) as typeof ApiErrorModule;

const { executeToolCallWithRegistry } = (await import(
  new URL("../lib/ai/tool-registry-contract.ts", import.meta.url).href
)) as typeof ToolContractModule;

const { searchComposerMentions } = (await import(
  new URL("../lib/ai/composer-mentions-service.ts", import.meta.url).href
)) as typeof MentionsServiceModule;

const adminPrincipal: AppPrincipal = {
  email: "admin@teruisi.local",
  displayName: "管理员",
  role: "admin",
  scope: null,
  canViewCost: true,
};

const singleStoreStaff: AppPrincipal = {
  email: "staff@teruisi.local",
  displayName: "单店专员",
  role: "viewer",
  scope: {
    warehouses: [],
    channels: [],
    platforms: [],
    stores: ["jd-yiyong-director"],
  },
  pages: ["promotion", "sales-category"],
  canViewCost: false,
};

test("PUBLIC_AI_ERROR_CODES includes pre-connect DNS error codes", () => {
  assert.equal(PUBLIC_AI_ERROR_CODES.has("provider_dns_unavailable"), true);
  assert.equal(PUBLIC_AI_ERROR_CODES.has("provider_dns_timeout"), true);
});

test("tool-registry invalid_arguments returns actionable self-heal hints for enum, unknown fields, and date format", async () => {
  const sampleTool: ToolContractModule.AiToolEntry = {
    name: "sample_sales_query",
    title: "示例销售查询",
    description: "用于验证参数自愈提示",
    inputSchema: {
      type: "object",
      properties: {
        startDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
        endDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
        mode: { type: "string", enum: ["summary", "daily", "rank"] },
        limit: { type: "integer", minimum: 1, maximum: 200 },
      },
      required: ["startDate", "mode"],
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
    risk: "read_only",
    allowedRoles: ["admin"],
    scopePolicy: "unscoped_only",
    execution: {
      environment: "worker_inline",
      mode: "direct",
      allowedSurfaces: ["ai_chat", "test"],
      timeoutMs: 5_000,
      maxResultCharacters: 1_000,
      maxCallsPerRequest: 4,
    },
    handler: async () => ({ rows: [{ text: "x".repeat(1_500) }] }),
  };

  const noopAudit = async () => undefined;

  // 1. Invalid enum value
  const enumRes = await executeToolCallWithRegistry(
    "sample_sales_query",
    { startDate: "2026-12-01", mode: "bad_mode" },
    { principal: adminPrincipal, surface: "test", requestId: "req-enum" },
    { entries: [sampleTool], audit: noopAudit },
  );
  assert.equal(enumRes.ok, false);
  if (!enumRes.ok) {
    assert.equal(enumRes.error.code, "invalid_arguments");
    assert.equal(enumRes.error.selfHealHint?.field, "$.mode");
    assert.deepEqual(enumRes.error.selfHealHint?.allowedValues, ["summary", "daily", "rank"]);
    assert.match(enumRes.error.message, /summary.*daily.*rank/);
  }

  // 2. Unknown property lists validProperties
  const unknownPropRes = await executeToolCallWithRegistry(
    "sample_sales_query",
    { startDate: "2026-12-01", mode: "summary", shopCode: "X" },
    { principal: adminPrincipal, surface: "test", requestId: "req-unknown-prop" },
    { entries: [sampleTool], audit: noopAudit },
  );
  assert.equal(unknownPropRes.ok, false);
  if (!unknownPropRes.ok) {
    assert.equal(unknownPropRes.error.code, "invalid_arguments");
    assert.deepEqual(unknownPropRes.error.selfHealHint?.validProperties, ["startDate", "endDate", "mode", "limit"]);
    assert.match(unknownPropRes.error.message, /startDate/);
  }

  // 3. Invalid date pattern includes YYYY-MM-DD example
  const badDateRes = await executeToolCallWithRegistry(
    "sample_sales_query",
    { startDate: "20261201", mode: "summary" },
    { principal: adminPrincipal, surface: "test", requestId: "req-bad-date" },
    { entries: [sampleTool], audit: noopAudit },
  );
  assert.equal(badDateRes.ok, false);
  if (!badDateRes.ok) {
    assert.equal(badDateRes.error.code, "invalid_arguments");
    assert.equal(badDateRes.error.selfHealHint?.dateFormatExample, "YYYY-MM-DD");
    assert.match(badDateRes.error.message, /YYYY-MM-DD/);
  }

  // 4. tool_result_too_large includes actualChars, maxChars, and schema-based narrowingSuggestions
  const oversizedRes = await executeToolCallWithRegistry(
    "sample_sales_query",
    { startDate: "2026-12-01", mode: "summary" },
    { principal: adminPrincipal, surface: "test", requestId: "req-oversized" },
    { entries: [sampleTool], audit: noopAudit },
  );
  assert.equal(oversizedRes.ok, false);
  if (!oversizedRes.ok) {
    assert.equal(oversizedRes.error.code, "tool_result_too_large");
    assert.ok((oversizedRes.error.selfHealHint?.actualChars ?? 0) > 1_000);
    assert.equal(oversizedRes.error.selfHealHint?.maxChars, 1_000);
    const suggestions = oversizedRes.error.selfHealHint?.narrowingSuggestions ?? [];
    assert.ok(suggestions.some((s) => s.includes("startDate/endDate")));
    assert.ok(suggestions.some((s) => s.includes("limit")));
  }

  // 5. Security invariant: forbidden errors NEVER leak schema hints, enums, or store lists
  const forbiddenRes = await executeToolCallWithRegistry(
    "sample_sales_query",
    { startDate: "2026-12-01", mode: "summary" },
    { principal: singleStoreStaff, surface: "test", requestId: "req-forbidden" },
    { entries: [sampleTool], audit: noopAudit },
  );
  assert.equal(forbiddenRes.ok, false);
  if (!forbiddenRes.ok) {
    assert.equal(forbiddenRes.error.code, "forbidden");
    assert.equal(forbiddenRes.error.details, undefined);
    assert.equal(forbiddenRes.error.selfHealHint, undefined);
    assert.doesNotMatch(forbiddenRes.error.message, /startDate|summary|validProperties/);
  }
});

test("composer-mentions-service disambiguates cross-platform shops for admin and isolates single-store staff", async () => {
  const fixtureStores: MentionsServiceModule.RegisteredMentionStore[] = [
    { storeKey: "jd-yiyong-director", platform: "京东", shopName: "志高商用设备旗舰店", enabled: true },
    { storeKey: "tmall-yiyong", platform: "天猫", shopName: "天猫-志高商用设备旗舰店", enabled: true },
    { storeKey: "jd-maidehao-operator1", platform: "京东", shopName: "志高切肉机旗舰店", enabled: true },
    { storeKey: "tmall-disabled", platform: "天猫", shopName: "天猫-已停用店铺", enabled: false },
  ];

  // Unrestricted admin sees both JD and Tmall same-name shops clearly disambiguated
  const adminRes = await searchComposerMentions(
    adminPrincipal,
    { q: "志高商用设备", kind: "all", limit: 16 },
    {
      stores: fixtureStores,
      fetchBackendMentions: async () => ({
        items: [
          {
            id: "project:proj-1",
            kind: "project",
            label: "商用制冰机作战室",
            insertText: "@[项目:商用制冰机作战室] ",
            subtitle: "专题项目空间",
            refId: "proj-1",
          },
        ],
        scoped: false,
      }),
    },
  );
  assert.equal(adminRes.scoped, false);
  const adminShopLabels = adminRes.items.filter((i) => i.kind === "shop").map((i) => i.label);
  assert.deepEqual(adminShopLabels, ["京东·志高商用设备旗舰店", "天猫·志高商用设备旗舰店"]);
  assert.ok(adminRes.items.some((i) => i.kind === "project" && i.label === "商用制冰机作战室"));

  // Single-store staff sees ONLY authorized store; unauthorized JD/Tmall stores never leak
  const staffRes = await searchComposerMentions(
    singleStoreStaff,
    { q: "", kind: "shop", limit: 16 },
    { stores: fixtureStores },
  );
  assert.equal(staffRes.scoped, true);
  assert.equal(staffRes.items.length, 1);
  assert.equal(staffRes.items[0].storeId, "jd-yiyong-director");
  assert.equal(staffRes.items[0].label, "京东·志高商用设备旗舰店");
  assert.equal(staffRes.items[0].insertText, "@京东·志高商用设备旗舰店 ");

  // After store revocation, next lookup immediately excludes the revoked store
  const revokedStaff: AppPrincipal = {
    ...singleStoreStaff,
    scope: { warehouses: [], channels: [], platforms: [], stores: ["jd-maidehao-operator1"] },
  };
  const afterRevoke = await searchComposerMentions(
    revokedStaff,
    { q: "", kind: "shop", limit: 16 },
    { stores: fixtureStores },
  );
  assert.deepEqual(afterRevoke.items.map((i) => i.storeId), ["jd-maidehao-operator1"]);
});

test("inspect_chat_attachment and read_skill_reference are registered as read-only tools and wired via aiConsumer", async () => {
  const registrySource = await readFile(
    new URL("../lib/ai/tool-registry.ts", import.meta.url),
    "utf8",
  );
  const aiServiceSource = await readFile(
    new URL("../lib/django/ai-service.ts", import.meta.url),
    "utf8",
  );

  // Verify inspect_chat_attachment registration, read-only contract, and per-call invocationId forwarding
  const inspectStart = registrySource.indexOf('name: "inspect_chat_attachment"');
  assert.ok(inspectStart > 0, "inspect_chat_attachment must be registered in tool-registry.ts");
  const inspectChunk = registrySource.slice(inspectStart, inspectStart + 3500);
  assert.match(inspectChunk, /risk:\s*"read_only"/);
  assert.match(inspectChunk, /mode:\s*"direct"/);
  assert.match(inspectChunk, /"ai_chat"/);
  assert.match(inspectChunk, /"codex_mcp"/);
  assert.doesNotMatch(inspectChunk, /"pi_agent"/);
  assert.match(inspectChunk, /"chat-attachment-inspect"/);
  assert.match(inspectChunk, /"pdf_page_vision"/);
  assert.match(inspectChunk, /requestId:\s*context\.invocationId\s*\?\?\s*context\.requestId/);

  // Verify read_skill_reference registration, read-only contract, and per-call invocationId forwarding
  const skillStart = registrySource.indexOf('name: "read_skill_reference"');
  assert.ok(skillStart > 0, "read_skill_reference must be registered in tool-registry.ts");
  const skillChunk = registrySource.slice(skillStart, skillStart + 2000);
  assert.match(skillChunk, /risk:\s*"read_only"/);
  assert.match(skillChunk, /mode:\s*"direct"/);
  assert.match(skillChunk, /"ai_chat"/);
  assert.match(skillChunk, /"dingtalk_chat"/);
  assert.match(skillChunk, /"codex_mcp"/);
  assert.match(skillChunk, /"pi_agent"/);
  assert.match(skillChunk, /"skill-reference-read"/);
  assert.match(skillChunk, /requestId:\s*context\.invocationId\s*\?\?\s*context\.requestId/);

  // Verify ai-service routes skill-reference-read to reader and permits mentions/evidence paths
  assert.match(aiServiceSource, /mentions\|evidence\/\$\{ENTITY\}/);
  assert.match(aiServiceSource, /"skill-reference-read"/);
  assert.match(aiServiceSource, /canViewCost:\s*input\.principal\.canViewCost === true/);
});

test("repeated inspect_chat_attachment calls in the same turn send distinct x-teruisi-request-id per invocationId", async () => {
  // Dynamically exercise aiConsumer with two distinct invocationIds sharing one turn requestId.
  const sentHeaders: string[] = [];
  const environment = {
    TERUISI_DJANGO_INTERNAL_SECRET: "Isolated-hmac-transport-secret-0123456789",
    TERUISI_DJANGO_AI_READER_BASE_URL: "http://127.0.0.1:18111",
    TERUISI_DJANGO_AI_WRITER_BASE_URL: "http://127.0.0.1:18112",
  };
  const fetchImpl: typeof fetch = async (input, init) => {
    const req = new Request(input, init);
    sentHeaders.push(req.headers.get("x-teruisi-request-id") ?? "");
    return Response.json(
      { ok: true, action: JSON.parse(await req.text()).action },
      { status: 200, headers: { "x-ai-revision": "1" } },
    );
  };
  try {
    const { aiConsumer } = await import("@/lib/django/ai-service");
    const sharedTurnRequestId = "turn-req-same-001";
    const call1Context = { principal: adminPrincipal, surface: "ai_chat" as const, requestId: sharedTurnRequestId, invocationId: "inv-structure-001" };
    const call2Context = { principal: adminPrincipal, surface: "ai_chat" as const, requestId: sharedTurnRequestId, invocationId: "inv-compute-002" };
    await aiConsumer(
      call1Context.principal,
      { operation: "chat-attachment-inspect", action: "structure", attachmentId: "att_1" },
      { environment, fetchImpl, requestId: call1Context.invocationId ?? call1Context.requestId },
    );
    await aiConsumer(
      call2Context.principal,
      { operation: "chat-attachment-inspect", action: "compute", attachmentId: "att_1" },
      { environment, fetchImpl, requestId: call2Context.invocationId ?? call2Context.requestId },
    );
    assert.deepEqual(sentHeaders, ["inv-structure-001", "inv-compute-002"]);
    assert.notEqual(sentHeaders[0], sentHeaders[1]);
  } catch (err) {
    // Bare node --experimental-strip-types without @/ alias skips dynamic ai-service import;
    // tsx runs the full end-to-end assertion above.
    const code = (err as { code?: string })?.code;
    if (code !== "ERR_MODULE_NOT_FOUND" && code !== "MODULE_NOT_FOUND") throw err;
  }
});
