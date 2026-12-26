import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { ACCESS_CONTROL_ACCESS_EVENTS_PATH, createDjangoAccessControlService } from "@/lib/django/access-control-service";
import { accessControlErrorResponse, boundedAccessQuery } from "@/app/api/access-control/route-helpers";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "登录与访问记录", "读取");
    const query = boundedAccessQuery(request, ["page", "pageSize", "userEmail", "eventType"]);
    const result = await createDjangoAccessControlService().request<Record<string, unknown>>(
      principal,
      {
        method: "GET",
        path: ACCESS_CONTROL_ACCESS_EVENTS_PATH,
        service: "reader",
        query,
      },
      { signal: request.signal },
    );
    return Response.json(result.data, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    return accessControlErrorResponse(error, "读取登录与访问记录失败");
  }
}
