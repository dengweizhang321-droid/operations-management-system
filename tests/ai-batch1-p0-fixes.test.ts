import assert from "node:assert/strict";
import test from "node:test";
import { recoverAiWorkspaceRequest } from "../lib/ai/workspace-recovery";
import { executeToolCallWithRegistry, type AiToolEntry } from "../lib/ai/tool-registry-contract";
import { PublicApiError } from "../lib/http/api-error";
import { parseCanvasNumber, renderMarkdownReportBodyHtml } from "../app/ai-artifact-canvas";

const json = (value: unknown) => new Response(JSON.stringify(value), { headers: { "content-type": "application/json" } });

test("dispatched failed chat receipt returns deterministic failure without unlocking unknown status", async () => {
  const input = {
    clientRequestId: "req-failed-dispatched",
    module: "sales" as const,
    signal: new AbortController().signal,
    isCurrent: () => true,
  };
  const dispatchedFailure = { status: "failed", dispatchState: "dispatched", conversationId: "c1" };
  const result = await recoverAiWorkspaceRequest({
    ...input,
    fetcher: (async () => json({ request: dispatchedFailure })) as typeof fetch,
  });
  assert.deepEqual(result, dispatchedFailure);
});

test("canvas number parser scales 万/亿/千 units and HTML export renders structured markdown", () => {
  assert.equal(parseCanvasNumber("12.5万"), 125_000);
  assert.equal(parseCanvasNumber("¥12.5万元"), 125_000);
  assert.equal(parseCanvasNumber("8,500元"), 8_500);
  assert.equal(parseCanvasNumber("1.2亿元"), 120_000_000);
  assert.equal(parseCanvasNumber("-3.5万件"), -35_000);
  assert.equal(parseCanvasNumber("24.8%"), 24.8);

  const html = renderMarkdownReportBodyHtml("## 销售总览\n\n| 店铺 | 销售额 |\n|---|---|\n| 旗舰店 | **12.5万** |\n\n- 重点关注 `SKU-1`");
  assert.match(html, /<h3>销售总览<\/h3>/);
  assert.match(html, /<table><thead><tr><th>店铺<\/th><th>销售额<\/th><\/tr><\/thead>/);
  assert.match(html, /<strong>12\.5万<\/strong>/);
  assert.match(html, /<ul><li>重点关注 <code>SKU-1<\/code><\/li><\/ul>/);
  assert.doesNotMatch(html, /<script/i);
});

test("tool registry preserves safe 4xx PublicApiError messages while still masking unexpected 5xx/generic errors", async () => {
  const makeTool = (name: string, handler: AiToolEntry["handler"]): AiToolEntry => ({
    name,
    title: name,
    description: name,
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    allowedRoles: ["admin"],
    scopePolicy: "metadata_safe",
    risk: "read_only",
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    execution: {
      environment: "worker_inline",
      mode: "direct",
      allowedSurfaces: ["ai_chat"],
      timeoutMs: 5000,
      maxResultCharacters: 4000,
      maxCallsPerRequest: 4,
    },
    handler,
  });
  const entries = [
    makeTool("bad_param_tool", async () => {
      throw new PublicApiError(400, "invalid_request", "分析页超过工具容量，请减小 limit 后重试");
    }),
    makeTool("secret_crash_tool", async () => {
      throw new Error("postgresql://secret_password@127.0.0.1/db");
    }),
  ];
  const ctx = {
    principal: { email: "admin@example.invalid", displayName: "Admin", role: "admin" as const, scope: null },
    surface: "ai_chat" as const,
    requestId: "req-1",
  };
  const badRes = await executeToolCallWithRegistry("bad_param_tool", {}, ctx, { entries, audit: async () => undefined });
  assert.equal(badRes.ok, false);
  assert.equal(badRes.error.code, "invalid_request");
  assert.match(badRes.error.message, /请减小 limit/);

  const crashRes = await executeToolCallWithRegistry("secret_crash_tool", {}, ctx, { entries, audit: async () => undefined });
  assert.equal(crashRes.ok, false);
  assert.equal(crashRes.error.code, "tool_execution_failed");
  assert.equal(crashRes.error.message, "工具执行失败");
  assert.doesNotMatch(crashRes.error.message, /secret_password/);
});
