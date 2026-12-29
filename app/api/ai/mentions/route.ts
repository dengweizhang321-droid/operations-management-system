import { requireAppPrincipal } from "@/lib/auth/authorization";
import { searchComposerMentions } from "@/lib/ai/composer-mentions-service";
import {
  aiJsonResponse,
  aiRouteErrorResponse,
  optionalAiId,
  parseAiPositiveInteger,
} from "@/app/api/ai/route-helpers";
import { PublicApiError } from "@/lib/http/api-error";

const ALLOWED_KINDS = new Set(["all", "shop", "product", "project", "file"]);

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal();
    const url = new URL(request.url);
    const params = url.searchParams;
    for (const key of params.keys()) {
      if (params.getAll(key).length > 1) {
        throw new PublicApiError(400, "invalid_request", `查询参数 ${key} 不能重复。`);
      }
    }
    const rawKind = (params.get("kind") ?? "all").trim().toLowerCase();
    if (!ALLOWED_KINDS.has(rawKind)) {
      throw new PublicApiError(400, "invalid_request", "kind 必须为 all / shop / product / project / file 之一。");
    }
    const q = (params.get("q") ?? "").slice(0, 80);
    const conversationId = optionalAiId(params.get("conversationId"), "conversationId");
    const limit = parseAiPositiveInteger(params, "limit", 16, 30);

    const result = await searchComposerMentions(
      principal,
      { q, kind: rawKind, conversationId, limit },
      { signal: request.signal },
    );
    return aiJsonResponse(result);
  } catch (error) {
    return aiRouteErrorResponse(error, "AI 引用检索暂时不可用");
  }
}
