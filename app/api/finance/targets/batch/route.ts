import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoFinanceService,
  FINANCE_TARGET_BATCH_PATH,
} from "@/lib/django/finance-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "经营目标", "批量管理");
    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return Response.json(
        { error: "请求内容不是有效 JSON" },
        { status: 400, headers: { "cache-control": "no-store" } },
      );
    }
    const result = await createDjangoFinanceService().request<Record<string, unknown>>(
      principal,
      {
        method: "POST",
        path: FINANCE_TARGET_BATCH_PATH,
        payload: body as Record<string, unknown>,
        service: "writer",
      },
      { signal: request.signal },
    );
    const headers = new Headers({ "cache-control": "no-store" });
    if (result.replayed) headers.set("x-teruisi-write-replay", "1");
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "批量操作经营目标失败。", {
      headers: { "cache-control": "no-store" },
    });
  }
}
