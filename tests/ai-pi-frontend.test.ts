import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { isPublicAiPath, requestDjangoAi } from "../lib/django/ai-service";
import { mergePiEvents, piOperationBlocksSend, piScopeFromDraft, reconcilePiPending, piFailureLabel, piEventDetail, shouldPrewarmTreeControl, shouldSchedulePrewarmCreate, type PiEvent, type PiPending, type PiEngine } from "../app/ai-pi-agent-view";
import { commandFromDraft, reconcileWorkspaceIntents } from "../app/ai-pi-workspace";

const principal = { email: "pi-fixture@example.invalid", displayName: "镜像", role: "analyst" as const, scope: { platforms: ["京东"], warehouses: [], channels: [] } };
const environment = { TERUISI_DJANGO_INTERNAL_SECRET: "Isolated-Pi-hmac-secret-at-least-32-bytes", TERUISI_DJANGO_AI_READER_BASE_URL: "http://127.0.0.1:18111", TERUISI_DJANGO_AI_WRITER_BASE_URL: "http://127.0.0.1:18112" };
const paths = ["skills", "sessions", "sessions/s_1", "sessions/s_1/messages", "sessions/s_1/events", "sessions/s_1/abort", "sessions/s_1/files", "sessions/s_1/workspace", "files/f_1", "files/f_1/content"];

test("workspace controls recover only registered stable IDs and preserve native bash context semantics", () => {
  assert.deepEqual(commandFromDraft("! printf one"), { command: "bash", payload: { command: "printf one", excludeFromContext: false } });
  assert.deepEqual(commandFromDraft("!! printf two"), { command: "bash", payload: { command: "printf two", excludeFromContext: true } });
  assert.equal(commandFromDraft("普通消息"), null);
  const intents = [{ clientRequestId: "received", command: "steer" }, { clientRequestId: "unknown", command: "terminal_input" }];
  assert.deepEqual(reconcileWorkspaceIntents(intents, [{ id: "control-1", clientRequestId: "received", controlSeq: 3, command: "steer", status: "queued" }]), intents.slice(1));
  assert.deepEqual(reconcileWorkspaceIntents(intents, []), intents);
});

test("shouldPrewarmTreeControl fires only for a page-created, never-prompted, Pi-engine, unfrozen, not-yet-fired session (prewarm batch S1/G1/G2)", () => {
  const base = { pageCreated: true, operationsCount: 0, isCodexSession: false, frozen: false, alreadyFired: false };
  assert.equal(shouldPrewarmTreeControl(base), true);
  // G1: never for a session not created by this page (opened from history,
  // or a stale zero-operation session from some other source).
  assert.equal(shouldPrewarmTreeControl({ ...base, pageCreated: false }), false);
  // Already has at least one operation -- no longer "genuinely never prompted".
  assert.equal(shouldPrewarmTreeControl({ ...base, operationsCount: 1 }), false);
  // S1: never for a Codex session -- Runner rejects every control for one
  // regardless of command (engine_unsupported), independent of Django's own
  // CODEX_ALLOWED_COMMANDS gate, which happens to allow "tree" itself.
  assert.equal(shouldPrewarmTreeControl({ ...base, isCodexSession: true }), false);
  assert.equal(shouldPrewarmTreeControl({ ...base, frozen: true }), false);
  // G2: at most once per session -- already fired must never fire again.
  assert.equal(shouldPrewarmTreeControl({ ...base, alreadyFired: true }), false);
});

test("shouldSchedulePrewarmCreate fires only for a brand-new Pi-engine draft with no competing create in flight (prewarm batch S1/G3)", () => {
  const base = { enabled: true, sessionId: "", draft: "帮我查一下", alreadyAttempted: false, canWrite: true, storageReady: true, busy: false, createPending: false, engine: "pi" as PiEngine };
  assert.equal(shouldSchedulePrewarmCreate(base), true);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, enabled: false }), false);
  // Already has a session -- send()'s own existing create path owns this case.
  assert.equal(shouldSchedulePrewarmCreate({ ...base, sessionId: "s1" }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, draft: "   " }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, draft: "" }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, alreadyAttempted: true }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, canWrite: false }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, storageReady: false }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, busy: true }), false);
  assert.equal(shouldSchedulePrewarmCreate({ ...base, createPending: true }), false);
  // S1: never for Codex -- pre-warm is Pi-only end to end.
  assert.equal(shouldSchedulePrewarmCreate({ ...base, engine: "codex" }), false);
});

test("Pi failure cause is visible ahead of unknown status, including after refresh", () => {
  const data = JSON.parse(JSON.stringify({code: "invalid_provider_response", status: "unknown", responseDiagnostics: { reason: "tool_arguments_bounds" }}));
  assert.match(piEventDetail(data), /模型响应校验失败.*tool_arguments_bounds/);
  assert.equal(piEventDetail({ errorCode: "legacy_code", status: "unknown" }), "legacy_code");
  assert.match(piEventDetail({ errorCode: "ai_cancellation_check_unavailable", status: "unknown" }), /任务状态暂时无法核验.*不要重复提交/);
  assert.equal(piEventDetail({status: "running"}), "执行中");
  assert.equal(piFailureLabel("invalid_provider_response"), "模型响应校验失败，执行已暂停。");
  assert.equal(piOperationBlocksSend("unknown"), true);
});

test("Pi recovery only reconciles the exact durable request and keeps unknown operations fenced", () => {
  for (const status of ["queued", "running", "canceling", "unknown", "new-unrecognized-status"]) assert.equal(piOperationBlocksSend(status), true);
  for (const status of ["succeeded", "failed", "canceled"]) assert.equal(piOperationBlocksSend(status), false);
  const pending: PiPending[] = [{ kind: "message", sessionId: "s1", clientRequestId: "lost" }, { kind: "message", sessionId: "s2", clientRequestId: "other-session" }, { kind: "file", sessionId: "s1", clientRequestId: "upload" }];
  const detail = { session: { id: "s1", title: "", status: "running", epoch: 1, generation: 1, updatedAt: "" }, operations: [{ id: "op1", kind: "prompt", status: "unknown", clientRequestId: "lost" }], files: [] };
  assert.deepEqual(reconcilePiPending(pending, detail), pending.slice(1));
  assert.deepEqual(reconcilePiPending(pending, { ...detail, operations: [] }), pending);
  assert.equal(piScopeFromDraft({ warehouses: "", channels: "", platforms: "" }), undefined);
  assert.deepEqual(piScopeFromDraft({ warehouses: "广东仓，广东仓", channels: "", platforms: "京东,天猫" }), { warehouses: ["广东仓"], channels: [], platforms: ["京东", "天猫"] });
  assert.deepEqual(piScopeFromDraft({ warehouses: "", channels: "", platforms: "京东" }, { warehouses: ["广东仓"], channels: ["销售"], platforms: ["京东", "天猫"] }), { warehouses: ["广东仓"], channels: ["销售"], platforms: ["京东"] });
  assert.deepEqual(reconcilePiPending([{ kind: "abort", sessionId: "s1", clientRequestId: "stop" }], { ...detail, controlRequests: [{ clientRequestId: "stop", operationId: "op1", status: "completed" }] }), []);
  const event = (seq: number, text: string): PiEvent => ({ eventSeq: seq, type: "assistant_message", operationId: "op", data: { text }, createdAt: "" });
  assert.deepEqual(mergePiEvents([event(2, "old")], [event(1, "first"), event(2, "canonical")]).map(item => item.data.text), ["first", "canonical"]);
});

test("Pi queued Codex follow-up discard notice clears the exact pending entry, scoped to its own session, never a bare no-events regression", () => {
  // S1 (reviewer finding, 2026-12-07): a queued Codex follow-up message
  // (pi_service._queue_codex_follow_up) never becomes a PiOperation when
  // it is later discarded (stop/fail/freeze) rather than resumed -- the
  // only signal reconcilePiPending has for that case is a "notice" event
  // carrying data.discardedClientRequestId. Without the `events` argument
  // (every pre-existing call site/test above), behavior must stay exactly
  // what it was -- a notice with no matching operation/file/control must
  // never clear a pending entry on its own.
  const pending: PiPending[] = [
    { kind: "message", sessionId: "s1", clientRequestId: "queued-1" },
    { kind: "message", sessionId: "s2", clientRequestId: "queued-same-id-other-session" },
  ];
  const detail = { session: { id: "s1", title: "", status: "running", epoch: 1, generation: 1, updatedAt: "" }, operations: [], files: [] };
  const notice = (clientRequestId: string): PiEvent => ({ eventSeq: 1, type: "notice", operationId: "op1", data: { message: "排队消息已丢弃：本轮已停止", discardedClientRequestId: clientRequestId }, createdAt: "" });
  // No events argument at all: identical to every pre-existing call site --
  // neither entry is cleared merely because the operation list is empty.
  assert.deepEqual(reconcilePiPending(pending, detail), pending);
  // A notice for a clientRequestId that is not pending at all changes nothing.
  assert.deepEqual(reconcilePiPending(pending, detail, [notice("not-pending")]), pending);
  // A notice naming queued-1 clears only that entry, in session s1 -- the
  // second entry (a different session, s2) that happens to carry the exact
  // same clientRequestId string by coincidence is session-scoped and must
  // survive untouched (every other reconcilePiPending check above already
  // scopes by item.sessionId === detail.session.id the same way).
  assert.deepEqual(reconcilePiPending(pending, detail, [notice("queued-1")]), pending.slice(1));
  // A non-"notice" event, or a notice with no discardedClientRequestId at
  // all (every ordinary Codex config/deprecation notice, batch 1 item 2),
  // must never be treated as a discard signal.
  assert.deepEqual(reconcilePiPending(pending, detail, [{ eventSeq: 1, type: "notice", operationId: "op1", data: { message: "一条普通提示" }, createdAt: "" }]), pending);
  assert.deepEqual(reconcilePiPending(pending, detail, [{ eventSeq: 1, type: "status", operationId: "op1", data: { discardedClientRequestId: "queued-1" }, createdAt: "" }]), pending);
});

test("Pi public paths are exact and all reads use their writer owner", async () => {
  for (const suffix of paths) {
    const path = `/api/ai/pi/${suffix}`;
    assert.equal(isPublicAiPath(path), true, path);
    let endpoint = "";
    await requestDjangoAi(principal, { path }, { environment, fetchImpl: async (url) => { endpoint = String(url); return Response.json({}, { headers: { "x-ai-revision": "1" } }); } });
    assert.equal(new URL(endpoint).port, "18112");
    await assert.rejects(requestDjangoAi(principal, { path, service: "reader" }, { environment }), /writer/);
  }
  for (const suffix of ["", "skills/", "skills/run", "sessions/s_1/internal", "sessions/s_1/messages/retry", "files/f_1/content/extra", `sessions/${"a".repeat(161)}`]) assert.equal(isPublicAiPath(`/api/ai/pi/${suffix}`), false, suffix);
});

test("Pi operations paths (evidence, stages, feedback, feedback withdraw) are public and writer-owned", async () => {
  const operationPaths = ["operations/op_1/evidence", "operations/op_1/stages", "operations/op_1/feedback", "operations/op_1/feedback/fb_1/withdraw"];
  for (const suffix of operationPaths) {
    const path = `/api/ai/pi/${suffix}`;
    assert.equal(isPublicAiPath(path), true, path);
    let endpoint = "";
    await requestDjangoAi(principal, { path }, { environment, fetchImpl: async (url) => { endpoint = String(url); return Response.json({}, { headers: { "x-ai-revision": "1" } }); } });
    assert.equal(new URL(endpoint).port, "18112");
    await assert.rejects(requestDjangoAi(principal, { path, service: "reader" }, { environment }), /writer/);
  }
  // Rejected variants: wrong segment count, path traversal, extra suffixes, and the one
  // Django does not expose ("events" was never the real segment name - it is "stages").
  for (const suffix of [
    "operations", "operations/", "operations/op_1", "operations/op_1/", "operations/op_1/events",
    "operations/op_1/evidence/extra", "operations/op_1/stages/extra", "operations/op_1/feedback/extra",
    "operations/op_1/feedback/fb_1", "operations/op_1/feedback/fb_1/withdraw/extra",
    "operations/../sessions", "operations/op_1/../files/f_1", "operations/op_1/feedback/../evidence",
    `operations/${"a".repeat(161)}/evidence`, `operations/op_1/feedback/${"a".repeat(161)}/withdraw`,
    "operations/op 1/evidence", "operations/op_1/Evidence",
  ]) assert.equal(isPublicAiPath(`/api/ai/pi/${suffix}`), false, suffix);
});

test("Pi passive file transport accommodates an 8 MiB file base64 envelope and remains bounded", async () => {
  const payload = { base64: Buffer.alloc(8 * 1024 * 1024, 97).toString("base64"), fileName: "fixture.bin", mimeType: "application/octet-stream" };
  const result = await requestDjangoAi<typeof payload>(principal, { path: "/api/ai/pi/files/f_1/content" }, { environment, fetchImpl: async () => Response.json(payload, { headers: { "x-ai-revision": "1" } }) });
  assert.equal(result.data.base64.length, payload.base64.length);
  await assert.rejects(requestDjangoAi(principal, { path: "/api/ai/pi/files/f_1/content" }, { environment, fetchImpl: async () => Response.json({}, { headers: { "x-ai-revision": "1", "content-length": String(12 * 1024 * 1024 + 1) } }) }), /不可用/);
  await assert.rejects(requestDjangoAi(principal, { path: "/api/ai/reports/r_1/content" }, { environment, fetchImpl: async () => Response.json({}, { headers: { "x-ai-revision": "1", "content-length": String(9 * 1024 * 1024 + 1) } }) }), /不可用/);
});

test("Pi event transport preserves complete large UTF-8 replies within its independent bound", async () => {
  const payload = { items: [{ eventSeq: 1, type: "assistant_message", data: { text: "字".repeat(900_000) } }], hasMore: false };
  const result = await requestDjangoAi<typeof payload>(principal, { path: "/api/ai/pi/sessions/s_1/events" }, { environment, fetchImpl: async () => Response.json(payload, { headers: { "x-ai-revision": "1" } }) });
  assert.equal(result.data.items[0].data.text.length, 900_000);
  await assert.rejects(requestDjangoAi(principal, { path: "/api/ai/pi/sessions/s_1/events" }, { environment, fetchImpl: async () => Response.json({}, { headers: { "x-ai-revision": "1", "content-length": String(4 * 1024 * 1024 + 1) } }) }), /不可用/);
});

test("Pi route files expose only the intended passive GET and explicit POST", async () => {
  const routes = { "skills": ["GET"], "sessions": ["GET", "POST"], "sessions/[id]": ["GET"], "sessions/[id]/messages": ["POST"], "sessions/[id]/events": ["GET"], "sessions/[id]/abort": ["POST"], "sessions/[id]/files": ["POST"], "sessions/[id]/workspace": ["GET", "POST"], "files/[id]": ["GET"], "files/[id]/content": ["GET"], "operations/[id]/evidence": ["GET"], "operations/[id]/stages": ["GET"], "operations/[id]/feedback": ["GET", "POST"], "operations/[id]/feedback/[fid]/withdraw": ["POST"] };
  for (const [path, methods] of Object.entries(routes)) {
    const source = await readFile(`app/api/ai/pi/${path}/route.ts`, "utf8");
    assert.deepEqual([...source.matchAll(/export const (\w+) = forwardAiRequest/g)].map(match => match[1]), methods);
  }
});

test("Pi thin route keeps origin, roles and bounded upload parsing, and forces passive downloads", async () => {
  const bundle = await build({ entryPoints: ["lib/ai/django-route.ts"], bundle: true, write: false, platform: "node", format: "esm", plugins: [{ name: "pi-boundaries", setup(builder) {
    builder.onResolve({ filter: /^@\/lib\/(?:auth\/authorization|django\/(?:ai-service|ai-stream))$/ }, args => ({ path: args.path, namespace: "fixture" }));
    builder.onLoad({ filter: /.*/, namespace: "fixture" }, args => ({ loader: "js", contents: args.path.includes("authorization") ? `
      export const requireAppPrincipal = async (roles) => {globalThis.__piRoles=roles;return {role:'analyst',scope:null}};
      export const requireUnrestrictedDataScope = () => {};
      export const authorizationErrorResponse = () => null;`
      : args.path.includes("ai-stream") ? `export const requestDjangoAiStream = () => {throw Error('no SSE')}`
      : `export const isPublicAiPath = () => true;
      export const requestDjangoAi = async (_,input) => {globalThis.__piInput=input;return {status:200,revision:'1',data:input.path.endsWith('/content') ? {base64:'PGgxPnJldmlldzwvaDE+',mimeType:'text/html',fileName:'报告.html'} : {ok:true}}};` }));
  } }] });
  const { forwardAiRequest } = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`);
  const request = (path: string, body: unknown, origin = "https://fixture.invalid") => new Request(`https://fixture.invalid/api/ai/pi/${path}`, { method: "POST", headers: { "content-type": "application/json", origin }, body: JSON.stringify(body) });
  const uploaded = await forwardAiRequest(request("sessions/s_1/files", { clientRequestId: "fixture", fileName: "fixture.txt", mimeType: "text/plain", base64: "YQ==".repeat(160000) }));
  assert.equal(uploaded.status, 200);
  assert.deepEqual((globalThis as unknown as { __piRoles: string[] }).__piRoles, ["admin", "operator", "analyst"]);
  assert.equal((await forwardAiRequest(request("sessions/s_1/files", { base64: "a".repeat(740000) }))).status, 413);
  assert.equal((await forwardAiRequest(request("sessions/s_1/messages", { message: "只读分析".repeat(15000) }))).status, 200);
  assert.equal((await forwardAiRequest(request("sessions/s_1/messages", {}, "https://cross-site.invalid"))).status, 403);
  assert.equal((await forwardAiRequest(request("operations/op_1/feedback", { targetKind: "field", targetRef: "x", newValue: "y" }))).status, 200);
  assert.equal((await forwardAiRequest(request("operations/op_1/feedback", {}, "https://cross-site.invalid"))).status, 403);
  assert.equal((await forwardAiRequest(request("operations/op_1/feedback/fb_1/withdraw", { expectedVersion: 1 }))).status, 200);
  assert.equal((await forwardAiRequest(request("operations/op_1/feedback/fb_1/withdraw", {}, "https://cross-site.invalid"))).status, 403);
  const attachment = await forwardAiRequest(new Request("https://fixture.invalid/api/ai/pi/files/f_1/content"));
  assert.match(attachment.headers.get("content-disposition"), /^attachment;/);
  assert.equal(attachment.headers.get("x-content-type-options"), "nosniff");
  assert.match(attachment.headers.get("content-security-policy"), /sandbox/);
  assert.match(attachment.headers.get("cache-control"), /no-store/);
  assert.equal(await attachment.text(), "<h1>review</h1>");
});
