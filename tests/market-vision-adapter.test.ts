import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { annotationFailure } from "../lib/market/annotation-failure";

const model = {
  id: "vision", name: "synthetic vision", protocol: "openai_compatible", model_type: "vision",
  model_name: "deepseek-v4.1-flash", base_url: "https://opencode.ai/zen/go",
  api_key_encrypted: "test-encrypted", status: "enabled", max_tokens: 65_536, reasoning_mode: "auto",
};
const image = { kind: "image", source: "imgzone", url: "https://img10.360buyimg.com/synthetic.jpg", mimeType: "image/png", bytes: new Uint8Array([1, 2, 3]), base64: "AQID", optimizedForModel: true };
let imageError = false;
let trial = false;
const globals = globalThis as typeof globalThis & { __marketVisionAdapter?: { model: typeof model; image: typeof image; load: (input: Record<string, unknown>) => Promise<typeof image> } };
globals.__marketVisionAdapter = { model, image, load: async (input) => {
  assert.equal(input.imageContentSha256, trial ? undefined : "a".repeat(64));
  if (imageError) { await new Promise((resolve) => setTimeout(resolve, 10)); throw new Error("图片身份已变化"); }
  return image;
} };
const endpointModule = new URL("../lib/ai/endpoint-security.ts", import.meta.url).href;
registerHooks({ resolve(specifier, context, next) {
  let source = "";
  if (specifier === "@/lib/django/ai-service") source = "export const aiConsumer = async () => ({model: globalThis.__marketVisionAdapter.model});";
  if (specifier === "@/lib/ai/crypto") source = "export const decryptSecret = async () => 'synthetic-key';";
  if (specifier === "@/lib/ai/endpoint-security") source = `export { resolveAiModelEndpointUrl } from ${JSON.stringify(endpointModule)}; export const loadAiEndpointSecurityContext = async () => ({runtimeEnvironment: 'test'});`;
  if (specifier === "./annotation-image-runtime" && context.parentURL?.includes("annotation-model")) source = "export const loadAnnotationImageWithRuntime = (...args) => globalThis.__marketVisionAdapter.load(...args);";
  if (source) return { url: `data:text/javascript,${encodeURIComponent(source)}`, shortCircuit: true };
  return next(specifier, context);
} });
const { runVisionAnnotation, probeVisionModelConnection, visionAnnotationTiming } = await import("../lib/market/annotation-model");
const { runPromptTrial } = await import("../lib/market/prompt-trial");
const prediction = { segment: "A", image_price_yuan: 99.5, price_type: "标准售价", price_low_yuan: null, price_high_yuan: null, confidence: 0.95, reason: "清晰标价" };
const input = { principal: { email: "owner@example.test", displayName: "Owner", role: "operator" as const, scope: null }, jobId: "server-job-1", modelId: model.id, promptBody: "synthetic classification rules", segments: ["A", "B"], skuCode: "synthetic", productName: "synthetic", brand: "test", imageUrl: image.url, imageContentSha256: "a".repeat(64) };
let requests: Array<{ url: string; init: RequestInit; body: Record<string, unknown> }> = [];
const originalFetch = globalThis.fetch;
const openAi = (value: unknown = prediction, finishReason: unknown = "stop") => ({ choices: [{ finish_reason: finishReason, message: { content: typeof value === "string" ? value : JSON.stringify(value) } }] });
function setup(response: unknown = openAi(), status = 200) {
  requests = [];
  model.protocol = "openai_compatible";
  model.model_name = "deepseek-v4.1-flash";
  model.base_url = "https://opencode.ai/zen/go";
  imageError = false;
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), init: init!, body: JSON.parse(String(init!.body)) });
    return new Response(JSON.stringify(response), { status, headers: { "retry-after": "2" } });
  };
}
test.after(() => { globalThis.fetch = originalFetch; delete globals.__marketVisionAdapter; });

test("actual market adapter uses stable server job session, honest client, common builder and independent non-thinking A/B policy", async () => {
  setup();
  const before = JSON.stringify(model);
  const a = await runVisionAnnotation(input);
  await runVisionAnnotation({ ...input, fixedSegment: "A" });
  await runVisionAnnotation({ ...input, jobId: "server-job-2" });
  assert.equal(requests.length, 3);
  assert.equal(a.imagePriceCents, 9950);
  assert.equal(a.timing.inputBytes, 3);
  assert.equal(JSON.stringify(model), before);
  const headers = requests.map((request) => new Headers(request.init.headers));
  const expected = createHash("sha256").update("xiaote/session/v1/market/job/server-job-1").digest("hex");
  assert.equal(headers[0].get("x-opencode-session"), expected);
  assert.equal(headers[1].get("x-opencode-session"), expected);
  assert.notEqual(headers[2].get("x-opencode-session"), expected);
  assert.equal(headers[0].get("user-agent"), "xiaote-market/1.0");
  assert.equal(requests[0].url, "https://opencode.ai/zen/go/v1/chat/completions");
  assert.equal(requests[0].body.max_tokens, 600);
  assert.equal(requests[1].body.max_tokens, 320);
  for (const request of requests) {
    assert.deepEqual(request.body.thinking, { type: "disabled" });
    assert.deepEqual(request.body.response_format, { type: "json_object" });
    const messages = request.body.messages as Array<{ content: Array<{ type: string; text?: string }> }>;
    const text = messages[0].content[0].text!;
    const schema = JSON.parse(text.split("结果必须符合以下 JSON Schema：")[1]);
    assert.equal(schema.additionalProperties, false);
    assert.deepEqual(schema.properties.segment.enum, request === requests[1] ? ["A"] : ["A", "B"]);
    assert.deepEqual(schema.required, ["segment", "image_price_yuan", "price_type", "price_low_yuan", "price_high_yuan", "confidence", "reason"]);
    assert.match(text, /只返回一个严格 JSON 对象/);
    assert.match(text, /不要 Markdown、推理文字或额外字段/);
    assert.equal(messages.length, 1);
    assert.equal(messages[0].content.filter((part) => part.type === "image_url").length, 1);
  }
  const bText = JSON.stringify(requests[1].body.messages);
  assert.match(bText, /不要重新分类/);
  assert.doesNotMatch(bText, /synthetic classification rules/);
  const djangoProvider = readFileSync(new URL("../backend/ai_assistant/provider.py", import.meta.url), "utf8");
  assert.match(djangoProvider, /origin\(base\) == "https:\/\/opencode.ai" and urlsplit\(base\).path == "\/zen\/go\/v1"/);
  assert.match(djangoProvider, /xiaote\/session\/v1\//);
});

test("exact OpenCode endpoint only: other routes and suppliers do not receive client/session headers", async () => {
  for (const base of ["https://api.openai.com/v1", "https://opencode.ai/zen/v1", "https://opencode.ai/zen/go/v1/extra"]) {
    setup(); model.base_url = base;
    await runVisionAnnotation({ ...input, jobId: undefined });
    const headers = new Headers(requests[0].init.headers);
    assert.equal(headers.get("x-opencode-session"), null);
    assert.equal(headers.get("user-agent"), null);
    assert.equal((requests[0].body.response_format as { type: string }).type, "json_schema");
    assert.doesNotMatch(JSON.stringify(requests[0].body.messages), /技术输出协议/);
  }
});

test("JSON-object selection requires exact DeepSeek model on exact OpenCode Go endpoint", async () => {
  for (const modelName of ["deepseek-v4.1-flash-extra", "deepseek-v4.1-pro", "doubao-seed-2"]) {
    setup(); model.model_name = modelName;
    await runVisionAnnotation(input);
    const format = requests[0].body.response_format as { type: string; json_schema: { strict: boolean } };
    assert.equal(format.type, "json_schema");
    assert.equal(format.json_schema.strict, true);
    assert.doesNotMatch(JSON.stringify(requests[0].body.messages), /技术输出协议/);
    assert.equal(requests.length, 1);
  }
});

test("OpenCode task without job identity refuses POST; capability probe has explicit independent session", async () => {
  setup();
  await assert.rejects(runVisionAnnotation({ ...input, jobId: undefined }), (error) => annotationFailure(error).failureCode === "model_configuration");
  assert.equal(requests.length, 0);
  setup(openAi({ ...prediction, segment: "红色", image_price_yuan: null, price_type: "无法判断" }));
  assert.equal(await probeVisionModelConnection(model), "图片识别成功");
  assert.match(new Headers(requests[0].init.headers).get("x-opencode-session")!, /^[a-f0-9]{64}$/);
});

test("invalid configured endpoint stops before POST", async () => {
  setup(); model.base_url = "http://untrusted.example.test/v1";
  await assert.rejects(runVisionAnnotation(input), (error) => annotationFailure(error).failureCode === "model_configuration");
  assert.equal(requests.length, 0);
});

for (const [name, envelope] of [
  ["empty body", openAi("")], ["whitespace body", openAi("  ")], ["valid JSON but truncated", openAi(prediction, "length")],
  ["missing finish reason", openAi(prediction, null)], ["unexpected tool finish", openAi(prediction, "tool_calls")],
  ["refusal", { choices: [{ finish_reason: "stop", message: { refusal: "blocked" } }] }],
  ["no choices", {}], ["multiple choices", { choices: [...openAi().choices, ...openAi().choices] }],
  ["null choice", { choices: [null] }],
  ["error HTTP200", { error: { message: "provider error" } }], ["non-text content", { choices: [{ finish_reason: "stop", message: { content: [{ type: "image", text: "invented" }] } }] }],
  ["invalid JSON", openAi("{broken")], ["fenced JSON", openAi("```json\n" + JSON.stringify(prediction) + "\n```")],
  ["unknown category", openAi({ ...prediction, segment: "invented" })], ["wrong B category", openAi({ ...prediction, segment: "B" })],
  ["unknown price type", openAi({ ...prediction, price_type: "invented" })], ["string price", openAi({ ...prediction, image_price_yuan: "99.5" })],
  ["string confidence", openAi({ ...prediction, confidence: "0.95" })], ["missing null", openAi({ ...prediction, price_low_yuan: undefined })],
  ["extra field", openAi({ ...prediction, reasoning_content: "not public" })],
] as const) {
  test(`actual market adapter rejects ${name}`, async () => {
    setup(envelope);
    await assert.rejects(runVisionAnnotation({ ...input, fixedSegment: name === "wrong B category" ? "A" : undefined }), (error) => {
      assert.equal(annotationFailure(error).failureCode, "model_response");
      assert.equal(visionAnnotationTiming(error).inputBytes, 3);
      return true;
    });
    assert.equal(requests.length, 1);
  });
}

test("actual market adapter preserves null price and no-price evidence rules", async () => {
  setup(openAi({ ...prediction, image_price_yuan: null, price_type: "明确无标价" }));
  assert.equal((await runVisionAnnotation(input)).imagePriceCents, null);
  setup(openAi({ ...prediction, image_price_yuan: null, price_type: "明确无标价", confidence: 0.5 }));
  assert.equal((await runVisionAnnotation(input)).priceType, "无法判断");
  setup(openAi({ ...prediction, image_price_yuan: 1999, price_type: "到手价", reason: "一体机。左下角印有“到手价¥1,999 起”" }));
  const starting = await runVisionAnnotation(input);
  assert.deepEqual([starting.priceType, starting.imagePriceCents], ["起售价", 199900]);
  setup(openAi({ ...prediction, image_price_yuan: 2999, price_type: "到手价", reason: "到手价¥2999，另有补贴100元起" }));
  assert.equal((await runVisionAnnotation(input)).priceType, "到手价");
  setup(openAi({ ...prediction, image_price_yuan: 0, price_type: "标准售价" }));
  const zero = await runVisionAnnotation(input);
  assert.deepEqual([zero.priceType, zero.imagePriceCents], ["无法判断", null]);
});

test("model-response validation emits only fixed field codes without offending values", async () => {
  const secretValue = "sensitive-field-value";
  for (const [value, finishReason, code] of [
    [{ ...prediction, segment: secretValue }, "stop", "segment_enum"],
    [{ ...prediction, price_type: secretValue }, "stop", "price_type_enum"],
    [{ ...prediction, image_price_yuan: secretValue }, "stop", "image_price_value"],
    [{ ...prediction, price_low_yuan: secretValue }, "stop", "price_low_value"],
    [{ ...prediction, price_high_yuan: secretValue }, "stop", "price_high_value"],
    [{ ...prediction, confidence: secretValue }, "stop", "confidence_value"],
    [{ ...prediction, reason: {} }, "stop", "reason_type"],
    [{ ...prediction, extra: secretValue }, "stop", "schema_fields"],
    [{ ...prediction, price_type: "明确无标价" }, "stop", "no_price_not_null"],
    [prediction, "length", "output_truncated"],
    [prediction, secretValue, "finish_reason"],
    ["", "stop", "empty_response"],
    ["{invalid", "stop", "invalid_json"],
  ] as const) {
    setup(openAi(value, finishReason));
    await assert.rejects(runVisionAnnotation(input), (error) => {
      const failure = annotationFailure(error);
      assert.equal(failure.failureCode, "model_response");
      assert.match(failure.failureMessage, new RegExp(`\\[validation_code=${code}\\]`));
      assert.doesNotMatch(failure.failureMessage, /sensitive-field-value|reasoning_content|base64/);
      return true;
    });
    assert.equal(requests.length, 1);
  }
});

for (const [status, message, code] of [
  [400, "missing x-opencode-session header", "model_configuration"],
  [400, "response_format json_schema is not supported", "model_configuration"],
  [400, "Upstream request failed: [invalid_request_error] This response_format type is unavailable now", "model_configuration"],
  [400, "response_format is not available", "model_configuration"],
  [404, "model_not_found", "model_configuration"], [401, "invalid credential", "model_configuration"],
  [400, "image format invalid", "image_fetch"], [400, "bad request", "annotation_failed"],
  [429, "rate limit", "provider_rate_limit"], [503, "temporarily unavailable", "model_network"],
  [429, "image request quota exceeded", "provider_rate_limit"],
] as const) {
  test(`actual market adapter HTTP ${status}: ${code} for ${message}`, async () => {
    setup({ error: { message, code: "synthetic" } }, status);
    await assert.rejects(runVisionAnnotation(input), (error) => annotationFailure(error).failureCode === code);
    assert.equal(requests.length, 1);
  });
}

test("issued POST transport uncertainty is isolated without automatic replay", async () => {
  for (const stage of ["request", "body"]) {
    setup();
    globalThis.fetch = async (url, init) => {
      requests.push({ url: String(url), init: init!, body: JSON.parse(String(init!.body)) });
      if (stage === "request") throw new Error("fetch failed token=secret-value");
      return new Response(new ReadableStream({ start(controller) { controller.error(new Error("socket reset")); } }));
    };
    await assert.rejects(runVisionAnnotation(input), (error) => {
      const failure = annotationFailure(error);
      assert.equal(failure.failureCode, "inference_result_unknown");
      assert.equal(failure.failureKind, "unknown");
      assert.doesNotMatch(failure.failureMessage, /secret-value/);
      return true;
    });
    assert.equal(requests.length, 1);
  }
});

test("HTTP200 confirmed protocol diagnostics stop the job; output body limits retain unknown protection", async () => {
  for (const message of ["unsupported response_format json_schema", "This response_format type is unavailable now"]) {
    setup({ error: { message } });
    await assert.rejects(runVisionAnnotation(input), (error) => annotationFailure(error).failureCode === "model_configuration");
    assert.equal(requests.length, 1);
  }
  for (const declared of [false, true]) {
    setup();
    globalThis.fetch = async (url, init) => {
      requests.push({ url: String(url), init: init!, body: JSON.parse(String(init!.body)) });
      return new Response("x".repeat(2 * 1024 * 1024 + 1), { headers: declared ? { "content-length": String(2 * 1024 * 1024 + 1) } : {} });
    };
    await assert.rejects(runVisionAnnotation(input), (error) => annotationFailure(error).failureCode === "inference_result_unknown");
    assert.equal(requests.length, 1);
  }
});

test("deadline before POST uses timeout class; deadline after issued POST is unknown", async () => {
  setup();
  await assert.rejects(runVisionAnnotation({ ...input, deadlineAt: Date.now() - 1 }), (error) => annotationFailure(error).failureCode === "model_timeout");
  assert.equal(requests.length, 0);
  setup();
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), init: init!, body: JSON.parse(String(init!.body)) });
    return new Promise<Response>((_resolve, reject) => init!.signal!.addEventListener("abort", () => reject(new Error("aborted")), { once: true }));
  };
  await assert.rejects(runVisionAnnotation({ ...input, deadlineAt: Date.now() + 50 }), (error) => {
    assert.equal(annotationFailure(error).failureCode, "inference_result_unknown");
    assert.ok(visionAnnotationTiming(error).modelCallMs >= 30);
    return true;
  });
  assert.equal(requests.length, 1);
});

test("pre-POST image identity failure records image-stage duration and never calls provider", async () => {
  setup(); imageError = true;
  await assert.rejects(runVisionAnnotation(input), (error) => {
    const timing = visionAnnotationTiming(error);
    assert.ok(timing.imageLoadMs >= 5);
    assert.ok(timing.totalMs >= timing.imageLoadMs);
    assert.equal(timing.modelCallMs, 0);
    assert.equal(annotationFailure(error).failureCode, "image_fetch");
    return true;
  });
  assert.equal(requests.length, 0);
});

test("supplier errors are bounded and redact credentials, URLs and inline images", async () => {
  setup({ error: { message: 'missing x-opencode-session authorization: Bearer private-secret api_key="other-secret" https://example.test/path?token=secret data:image/png;base64,AQID ' + "z".repeat(1000) } }, 400);
  await assert.rejects(runVisionAnnotation(input), (error) => {
    const failure = annotationFailure(error);
    assert.equal(failure.failureCode, "model_configuration");
    assert.ok(failure.failureMessage.length <= 300);
    assert.doesNotMatch(failure.failureMessage, /private-secret|other-secret|example.test|AQID/);
    return true;
  });
});

test("Anthropic uses one forced structured tool and rejects truncation or ambiguous results", async () => {
  for (const [stopReason, content, valid] of [
    ["tool_use", [{ type: "tool_use", name: "submit_market_sku_annotation", input: prediction }], true],
    ["max_tokens", [{ type: "tool_use", name: "submit_market_sku_annotation", input: prediction }], false],
    ["tool_use", [{ type: "tool_use", name: "other", input: prediction }], false],
    ["end_turn", [], false],
    ["tool_use", [{ type: "tool_use", name: "submit_market_sku_annotation", input: prediction }, { type: "tool_use", name: "other", input: prediction }], false],
  ] as const) {
    setup({ stop_reason: stopReason, content }); model.protocol = "anthropic"; model.base_url = "https://api.anthropic.com/v1";
    if (valid) assert.equal((await runVisionAnnotation(input)).segment, "A");
    else await assert.rejects(runVisionAnnotation(input), (error) => annotationFailure(error).failureCode === "model_response");
    assert.equal(requests.length, 1);
    assert.deepEqual(requests[0].body.tool_choice, { type: "tool", name: "submit_market_sku_annotation" });
    assert.equal(requests[0].body.thinking, undefined);
  }
});

test("a prompt trial sends its own task identity and reports the real, sanitized failure", async () => {
  trial = true;
  try {
    const command = { modelId: model.id, promptBody: "unsaved rules", segments: ["A", "B"], skuCode: "1", productName: "n", brand: "", imageUrl: image.url };
    setup();
    assert.equal((await runPromptTrial(input.principal, command)).result.segment, "A");
    assert.equal(requests.length, 1);
    assert.match(new Headers(requests[0].init.headers).get("x-opencode-session")!, /^[a-f0-9]{64}$/);
    setup({ error: { message: "quota used up Bearer private-secret" } }, 429);
    await assert.rejects(runPromptTrial(input.principal, command), (error: Error & { status?: number }) =>
      error.status === 503 && /状态码 429/.test(error.message) && !error.message.includes("private-secret"));
  } finally { trial = false; }
});
