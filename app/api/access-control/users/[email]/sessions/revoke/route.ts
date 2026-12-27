import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { ACCESS_CONTROL_USERS_SESSIONS_REVOKE_PATH, createDjangoAccessControlService } from "@/lib/django/access-control-service";
import { accessControlErrorResponse, requireSameOriginWrite } from "@/app/api/access-control/route-helpers";

export const dynamic = "force-dynamic";

export async function POST(request: Request, context: { params: Promise<{ email: string }> }) {
  try {
    requireSameOriginWrite(request);
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "用户会话", "撤销");
    const { email } = await context.params;
    const normalized = decodeURIComponent(email).trim().toLowerCase();
    if (!normalized || normalized.length > 320 || normalized.includes("/")) {
      return Response.json({ error: "用户邮箱无效", code: "invalid_request" }, { status: 400, headers: { "cache-control": "no-store" } });
    }
    const result = await createDjangoAccessControlService().request<Record<string, unknown>>(
      principal,
      {
        method: "POST",
        path: ACCESS_CONTROL_USERS_SESSIONS_REVOKE_PATH,
        service: "writer",
        payload: { email: normalized },
      },
      { signal: request.signal },
    );
    return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store" } });
  } catch (error) {
    return accessControlErrorResponse(error, "全部踢下线失败");
  }
}
