import type { AppPrincipal } from "@/lib/auth/authorization";
import { aiEnvironment, aiHeaders } from "./ai-service";
import { PUBLIC_AI_ERROR_CODES, PublicApiError } from "@/lib/http/api-error";

export async function requestDjangoAiStream(principal: AppPrincipal, payload: Record<string, unknown>, options: {
  signal?: AbortSignal; environment?: Record<string, string | undefined>; fetchImpl?: typeof fetch;
} = {}): Promise<Response> {
  const unavailable = () => new PublicApiError(503, "service_unavailable", "AI 流式连接中断，请核对原请求结果。");
  const environment = options.environment ?? await aiEnvironment();
  let base: URL;
  try { base = new URL(environment.TERUISI_DJANGO_AI_WRITER_BASE_URL ?? ""); } catch { throw unavailable(); }
  if (!/^https?:$/.test(base.protocol) || base.username || base.password || base.search || base.hash || base.pathname !== "/"
    || base.protocol === "http:" && !["127.0.0.1", "localhost", "[::1]"].includes(base.hostname)
    || environment.TERUISI_DJANGO_AI_READER_BASE_URL === environment.TERUISI_DJANGO_AI_WRITER_BASE_URL) throw unavailable();
  const body = JSON.stringify(payload);
  if (new TextEncoder().encode(body).length > 1024 * 1024) throw new PublicApiError(413, "payload_too_large", "AI 请求超过传输上限。");
  const headers = await aiHeaders({ secret: environment.TERUISI_DJANGO_INTERNAL_SECRET ?? "", principal, method: "POST", path: "/api/ai/chat", query: "", body, requestId: crypto.randomUUID() });
  headers.set("accept", "text/event-stream");
  const controller = new AbortController();
  const abort = () => controller.abort();
  const cleanup = () => { options.signal?.removeEventListener("abort", abort); };
  options.signal?.addEventListener("abort", abort, { once: true });
  if (options.signal?.aborted) { abort(); cleanup(); throw unavailable(); }
  let upstream: Response;
  try {
    upstream = await (options.fetchImpl ?? fetch)(new URL("/api/ai/chat", base), { method: "POST", body, headers, cache: "no-store", redirect: "manual", signal: controller.signal });
    if (!upstream.ok && upstream.body && /application\/json/i.test(upstream.headers.get("content-type") ?? "") && [400, 401, 403, 404, 405, 409, 413, 415, 422, 429, 499, 503].includes(upstream.status)) {
      const errorReader = upstream.body.getReader(); const decoder = new TextDecoder(); let text = ""; let size = 0;
      try {
        while (true) {
          const part = await errorReader.read(); if (part.done) break;
          size += part.value.byteLength; if (size > 16384) throw unavailable();
          text += decoder.decode(part.value, { stream: true });
        }
        text += decoder.decode();
        const parsed = JSON.parse(text) as { error?: string; code?: string };
        if (typeof parsed.error !== "string") throw unavailable();
        const status = upstream.status === 401 ? 403 : upstream.status === 405 ? 400 : upstream.status;
        if (!PUBLIC_AI_ERROR_CODES.has(parsed.code ?? "")) {
          if (status >= 500) throw unavailable();
          const fallbackCode: PublicApiError["code"] = status === 403 ? "access_denied" : status === 429 ? "rate_limited" : status === 409 ? "conflict" : "invalid_request";
          throw new PublicApiError(status as PublicApiError["status"], fallbackCode, parsed.error);
        }
        throw new PublicApiError(status as PublicApiError["status"], parsed.code as PublicApiError["code"], parsed.error);
      } finally { await errorReader.cancel().catch(() => undefined); errorReader.releaseLock(); }
    }
    if (!upstream.ok || !upstream.body || !/^text\/event-stream\b/i.test(upstream.headers.get("content-type") ?? "") || !/^(?:0|[1-9]\d{0,18})$/.test(upstream.headers.get("x-ai-revision") ?? "")) {
      await upstream.body?.cancel();
      throw unavailable();
    }
  } catch (error) { cleanup(); controller.abort(); if (error instanceof PublicApiError) throw error; throw unavailable(); }
  const reader = upstream.body!.getReader(); let bytes = 0; let cancelled = false;
  const release = () => { try { reader.releaseLock(); } catch { /* already released */ } };
  const bodyStream = new ReadableStream<Uint8Array>({
    async pull(output) {
      if (cancelled) return;
      try {
        const part = await reader.read();
        if (cancelled) { release(); return; }
        if (part.done) { cleanup(); release(); output.close(); return; }
        bytes += part.value.byteLength;
        if (bytes > 32 * 1024 * 1024) throw unavailable();
        output.enqueue(part.value);
      } catch {
        abort(); cleanup();
        await reader.cancel().catch(() => undefined);
        release();
        if (!cancelled) output.error(unavailable());
      }
    },
    async cancel() { cancelled = true; abort(); cleanup(); await reader.cancel().catch(() => undefined); release(); },
  });
  return new Response(bodyStream, { headers: { "content-type": "text/event-stream; charset=utf-8", "cache-control": "private, no-store, no-transform", "x-content-type-options": "nosniff", "x-accel-buffering": "no", "x-ai-revision": upstream.headers.get("x-ai-revision")! } });
}
