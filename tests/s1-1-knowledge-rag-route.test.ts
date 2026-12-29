import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import type { AppPrincipal } from "../lib/auth/authorization";
import {
  executeToolCallWithRegistry,
  getToolsForPrincipal,
  validateToolArguments,
  validateToolRegistry,
  type AiToolEntry,
} from "../lib/ai/tool-registry-contract";
import { aiConsumer } from "../lib/django/ai-service";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env={};", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const { aiToolRegistry } = await import("../lib/ai/tool-registry");

const admin: AppPrincipal = {
  email: "admin@example.invalid",
  displayName: "Admin",
  role: "admin",
  scope: null,
};

const viewer: AppPrincipal = {
  email: "viewer@example.invalid",
  displayName: "Viewer",
  role: "viewer",
  scope: { warehouses: [], channels: [], platforms: ["京东"] },
};

const environment = {
  TERUISI_DJANGO_INTERNAL_SECRET: "Isolated-hmac-transport-secret-0123456789",
  TERUISI_DJANGO_AI_READER_BASE_URL: "http://127.0.0.1:18111",
  TERUISI_DJANGO_AI_WRITER_BASE_URL: "http://127.0.0.1:18112",
};

const okJson = (payload: unknown) =>
  Response.json(payload, { status: 200, headers: { "x-ai-revision": "42" } });

test("S1-1: aiConsumer routes operation=knowledge to writer port while reader operations stay on reader port", async () => {
  const calls: Array<{ url: string; body: Record<string, unknown>; requestId: string | null; signed: boolean }> = [];
  const fetchImpl: typeof fetch = async (input, init) => {
    const req = new Request(input, init);
    const body = JSON.parse(await req.text()) as Record<string, unknown>;
    calls.push({
      url: req.url,
      body,
      requestId: req.headers.get("x-teruisi-request-id"),
      signed: req.headers.has("x-teruisi-signature"),
    });
    return okJson({ query: body.query ?? "", items: [] });
  };

  await aiConsumer(
    viewer,
    {
      operation: "knowledge",
      query: "ZG-70L 额定功率",
      limit: 4,
      category: "直饮机",
      brand: "志高",
      product_code: "ZG-70L",
      sku_id: "100088001",
      doc_kind: "structured_table",
    },
    { environment, fetchImpl, requestId: "s1-1-knowledge-req-1" },
  );

  assert.equal(new URL(calls[0].url).port, "18112", "operation=knowledge must route to ai_writer");
  assert.equal(calls[0].signed, true);
  assert.equal(calls[0].requestId, "s1-1-knowledge-req-1");
  assert.equal(calls[0].body.category, "直饮机");
  assert.equal(calls[0].body.brand, "志高");
  assert.equal(calls[0].body.product_code, "ZG-70L");
  assert.equal(calls[0].body.sku_id, "100088001");
  assert.equal(calls[0].body.doc_kind, "structured_table");

  for (const readerOp of ["memory-recall", "datasets-describe", "skill-reference-read"]) {
    await aiConsumer(admin, { operation: readerOp }, { environment, fetchImpl });
    assert.equal(new URL(calls.at(-1)!.url).port, "18111", `${readerOp} must remain on ai_reader`);
  }
});

test("S1-1: search_system_knowledge schema exposes structured filters, forwards to writer, and remains excluded from dingtalk_chat", async (t) => {
  validateToolRegistry(aiToolRegistry);

  const entry: AiToolEntry | undefined = aiToolRegistry.find((item) => item.name === "search_system_knowledge");
  assert.ok(entry, "search_system_knowledge must be registered");
  assert.match(entry.description, /产品知识库/);
  assert.match(entry.description, /Hybrid RAG/);
  assert.deepEqual(entry.inputSchema.required, ["query"]);
  assert.equal(entry.inputSchema.additionalProperties, false);

  const props = entry.inputSchema.properties as Record<string, Record<string, unknown>>;
  assert.equal(props.query.minLength, 2);
  assert.equal(props.query.maxLength, 80);
  assert.equal(props.limit.minimum, 1);
  assert.equal(props.limit.maximum, 8);
  assert.equal(props.limit.default, 4);
  assert.equal(props.category.maxLength, 100);
  assert.equal(props.brand.maxLength, 100);
  assert.equal(props.product_code.maxLength, 120);
  assert.equal(props.sku_id.maxLength, 120);
  assert.deepEqual(props.doc_kind.enum, ["structured_table", "manual_doc", "after_sales_qa", "policy_doc"]);

  validateToolArguments(
    {
      query: "ZG-70L 功率",
      limit: 5,
      category: "直饮机",
      brand: "志高",
      product_code: "ZG-70L",
      sku_id: "100088001",
      doc_kind: "structured_table",
    },
    entry.inputSchema,
  );
  assert.throws(
    () => validateToolArguments({ query: "ZG-70L 功率", doc_kind: "unknown_kind" }, entry.inputSchema),
    /doc_kind.*允许值/,
  );
  assert.throws(
    () => validateToolArguments({ query: "ZG-70L 功率", extraField: "nope" }, entry.inputSchema),
    /extraField|未声明|额外|不支持/,
  );

  // DingTalk surface must strictly keep search_system_knowledge and search_personal_memory disabled
  const dingTalkNames = getToolsForPrincipal(admin, "dingtalk_chat", aiToolRegistry).map((item) => item.name);
  assert.equal(dingTalkNames.includes("search_system_knowledge"), false);
  assert.equal(dingTalkNames.includes("search_personal_memory"), false);

  // Execute tool through registry and verify writer port + requestId propagation + structured filters
  const prevEnv = Object.fromEntries(Object.keys(environment).map((k) => [k, process.env[k]]));
  const prevFetch = globalThis.fetch;
  Object.assign(process.env, environment);
  const seen: Array<{ url: string; body: Record<string, unknown>; requestId: string | null }> = [];
  globalThis.fetch = (async (input, init) => {
    const req = new Request(input, init);
    const body = JSON.parse(await req.text()) as Record<string, unknown>;
    seen.push({ url: req.url, body, requestId: req.headers.get("x-teruisi-request-id") });
    return okJson({
      query: body.query,
      matchMode: "deterministic_lexical",
      returned: 0,
      truncated: false,
      items: [],
      productKnowledge: {
        matchMode: "hybrid_rrf",
        degradedToLexical: false,
        reranked: true,
        filtersApplied: { category: "直饮机", brand: "志高", product_code: "ZG-70L", sku_id: "100088001", doc_kind: "structured_table" },
        items: [{ productCode: "ZG-70L", content: "3000W" }],
      },
    });
  }) as typeof fetch;
  t.after(() => {
    globalThis.fetch = prevFetch;
    for (const [k, v] of Object.entries(prevEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  });

  const result = await executeToolCallWithRegistry(
    "search_system_knowledge",
    {
      query: "ZG-70L 功率",
      limit: 4,
      category: "直饮机",
      brand: "志高",
      product_code: "ZG-70L",
      sku_id: "100088001",
      doc_kind: "structured_table",
    },
    {
      principal: viewer,
      surface: "ai_chat",
      requestId: "chat-req-1",
      invocationId: "inv-s1-1-kb-99",
    },
    { entries: aiToolRegistry, audit: async () => undefined },
  );

  assert.equal(result.ok, true);
  assert.equal(seen.length, 1);
  assert.equal(new URL(seen[0].url).port, "18112");
  assert.equal(seen[0].requestId, "inv-s1-1-kb-99");
  assert.deepEqual(seen[0].body, {
    operation: "knowledge",
    query: "ZG-70L 功率",
    limit: 4,
    category: "直饮机",
    brand: "志高",
    product_code: "ZG-70L",
    sku_id: "100088001",
    doc_kind: "structured_table",
  });
});
