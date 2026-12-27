import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { isPublicAiPath, requestDjangoAi } from "@/lib/django/ai-service";
import { aiJsonResponse, aiRouteErrorResponse, readAiJsonObject, requireAiSameOriginWrite } from "@/app/api/ai/route-helpers";
import { PublicApiError } from "@/lib/http/api-error";
import { normalizeAiPageContext } from "@/lib/ai/page-context";
import { codexDownload } from "./codex-download";
import { codexStream } from "./codex-stream";
import { hydrateSpaceReferencePayloads } from "./space-reference-bytes";
import { requestDjangoAiStream } from "@/lib/django/ai-stream";

export async function forwardAiRequest(request: Request) {
  try {
    const url = new URL(request.url);
    if (!isPublicAiPath(url.pathname)) throw new PublicApiError(404, "not_found", "AI 接口不存在。");
    const read = request.method === "GET";
    const marketSourceQualification = /^\/api\/ai\/reports\/[A-Za-z0-9_-]{1,160}\/market-source-qualification$/.test(url.pathname);
    const datasetQuery = request.method === "POST" && /^\/api\/ai\/datasets\/[a-z][a-z0-9_]{0,63}\/query$/.test(url.pathname);
    if (!read) requireAiSameOriginWrite(request);
    const principal = await requireAppPrincipal(read || datasetQuery ? undefined : ["admin", "operator", "analyst"]);
    if (marketSourceQualification || /^\/api\/ai\/(?:business-plan|business-evidence|business-reports|market-v2-parked-reports|market-v2-cap-approvals)(?:\/|$)/.test(url.pathname)) {
      if (principal.role !== "admin") throw new PublicApiError(403, "access_denied", "经营分析仅允许管理员。");
      requireUnrestrictedDataScope(principal, "经营分析");
    }
    if (/^\/api\/ai\/market-v2-parked-reports(?:\/|$)/.test(url.pathname)) {
      const service = await import("@/lib/django/ai-service");
      if ((await service.aiEnvironment()).AI_MARKET_V2_PREVIEW_ENABLED !== "true")
        throw new PublicApiError(409, "conflict", "市场样本预览尚未启用。");
    }
    if (/^\/api\/ai\/market-v2-cap-approvals(?:\/|$)/.test(url.pathname)) {
      const service = await import("@/lib/django/ai-service");
      if ((await service.aiEnvironment()).AI_MARKET_V2_HUMAN_CAP_ENABLED !== "true")
        throw new PublicApiError(409, "conflict", "市场单报告费用上限审批尚未启用。");
    }
    if (/^\/api\/ai\/(?:report-library|skill-packages|codex-guidance|prompt-settings|network-settings|browser-settings|dingtalk-settings|dingtalk-schedules(?:\/run)?|customer-service-auto-analysis-settings|execution-guardrails|models|model-costs|channels|space\/(?:profiles|templates))$/.test(url.pathname)) {
      if (principal.role !== "admin") throw new PublicApiError(403, "access_denied", "AI 管理仅允许管理员。");
      requireUnrestrictedDataScope(principal, "AI 管理");
    }
    const chatPost = request.method === "POST" && url.pathname === "/api/ai/chat";
    const piUpload = request.method === "POST" && /^\/api\/ai\/pi\/sessions\/[A-Za-z0-9_-]{1,160}\/files$/.test(url.pathname);
    const piPart = request.method === "POST" && /^\/api\/ai\/pi\/transfers\/[A-Za-z0-9_-]{1,160}\/parts\/[0-9]{1,2}$/.test(url.pathname);
    const piMessage = request.method === "PATCH" && /^\/api\/ai\/pi\/sessions\/[A-Za-z0-9_-]{1,160}\/follow-up$/.test(url.pathname)
      || request.method === "POST" && /^\/api\/ai\/pi\/sessions\/[A-Za-z0-9_-]{1,160}\/messages$/.test(url.pathname);
    const piWorkspace = request.method === "POST" && /^\/api\/ai\/pi\/sessions\/[A-Za-z0-9_-]{1,160}\/workspace$/.test(url.pathname);
    const fileUploadRoute = request.method === "POST" && /^\/api\/ai\/(?:skill-packages|projects|knowledge-base)$/.test(url.pathname);
    const payload = read || request.method === "DELETE" && !request.headers.get("content-type") ? undefined : await readAiJsonObject(request, fileUploadRoute ? 16 * 1024 * 1024 : chatPost || url.pathname === "/api/ai/codex-guidance" ? 1024 * 1024 : piUpload || piPart ? 720 * 1024 : piMessage ? 800 * 1024 : piWorkspace ? 1600 * 1024 : undefined);
    if (url.pathname === "/api/ai/space/jobs" && request.method === "POST" && Array.isArray(payload?.referenceImages) && payload.referenceImages.length > 0) {
      payload.referenceImagePayloads = await hydrateSpaceReferencePayloads(principal, payload.referenceImages, request.signal);
    }
    if (url.pathname === "/api/ai/chat" && payload?.pageContext != null) {
      const context = normalizeAiPageContext(payload.pageContext);
      if (!context) throw new PublicApiError(400, "invalid_request", "AI 页面上下文无效。");
      payload.pageContext = context;
    }
    if (url.pathname === "/api/ai/chat" && request.method === "POST" && request.headers.get("accept")?.includes("text/event-stream")) {
      if (url.search || !payload || typeof payload.clientRequestId !== "string") throw new PublicApiError(400, "invalid_request", "AI 流式请求无效。");
      return await requestDjangoAiStream(principal, payload, { signal: request.signal });
    }
    if (read && /^\/api\/ai\/pi\/sessions\/[A-Za-z0-9_-]{1,160}\/events$/.test(url.pathname)) {
      if (url.searchParams.has("streamKey")) throw new PublicApiError(400, "invalid_request", "订阅参数无效。");
      if (request.headers.get("accept")?.includes("text/event-stream")) {
        const stream = await codexStream(request, principal, url);
        if (stream) return stream;
      }
    }
    const piContent = read && /^\/api\/ai\/pi\/files\/[A-Za-z0-9_-]{1,160}\/content$/.test(url.pathname);
    if (piContent && url.searchParams.has("part")) throw new PublicApiError(400, "invalid_request", "下载参数无效。");
    const chatStatus = read && url.pathname === "/api/ai/chat" && url.searchParams.has("clientRequestId");
    const result = await requestDjangoAi<Record<string, unknown>>(principal, { path: url.pathname, method: request.method as "GET" | "POST" | "PUT" | "PATCH" | "DELETE", query: url.searchParams, payload,
      // model-costs aggregates chat receipts and Pi dispatches, and the network-search and
      // customer-service switch settings tables are writer-only; the reader database role
      // cannot read them, so Django serves these admin GETs on the writer.
      ...(chatStatus || url.pathname === "/api/ai/execution-guardrails" || ((url.pathname === "/api/ai/models" || url.pathname === "/api/ai/model-costs" || url.pathname === "/api/ai/network-settings" || url.pathname === "/api/ai/customer-service-auto-analysis-settings") && read)
        ? { service: "writer" as const }
        : (marketSourceQualification || url.pathname === "/api/ai/business-plan/preview" || /^\/api\/ai\/(?:reports|business-evidence)\/[A-Za-z0-9_-]{1,160}\/budget-preview$/.test(url.pathname)) && request.method === "POST"
          ? { service: "reader" as const }
          : {}) }, { signal: request.signal });
    if (piContent && result.data.chunked === true) return await codexDownload(request, principal, url, result.data);
    const generatedContent = /^\/api\/ai\/(?:reports|space\/assets|pi\/files)\/[A-Za-z0-9_-]{1,160}\/content$/.test(url.pathname);
    if (url.pathname.startsWith("/api/ai/artifacts/") || generatedContent) {
      const file = result.data as { base64?: string; content?: string; mimeType: string; fileName: string };
      const bytes = file.base64 ? Uint8Array.from(atob(file.base64), c => c.charCodeAt(0)) : new TextEncoder().encode(file.content ?? "");
      return new Response(bytes, { headers: { "content-type": file.mimeType, "content-disposition": `attachment; filename*=UTF-8''${encodeURIComponent(file.fileName)}`, "cache-control": "private, no-store", "x-content-type-options": "nosniff", "content-security-policy": "default-src 'none'; sandbox", ...(generatedContent ? { "x-ai-generated": "true", "x-ai-review-required": "true" } : {}) } });
    }
    return aiJsonResponse(result.data, { status: result.status, headers: { "x-ai-revision": result.revision } });
  } catch (error) { return aiRouteErrorResponse(error, "AI 服务请求失败"); }
}
