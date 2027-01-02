import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { aiJsonResponse, aiRouteErrorResponse } from "@/app/api/ai/route-helpers";
import { requestDjangoAi } from "@/lib/django/ai-service";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "定时推送异常提醒");
    const url = new URL(request.url);
    const result = await requestDjangoAi<Record<string, unknown>>(
      principal,
      { path: "/api/ai/dingtalk-delivery-alerts", method: "GET", query: url.searchParams, service: "reader" },
      { signal: request.signal },
    );
    return aiJsonResponse(result.data, {
      status: result.status,
      headers: { "x-ai-revision": result.revision },
    });
  } catch (error) {
    return aiRouteErrorResponse(error, "读取定时推送异常提醒失败");
  }
}
