import { AuthorizationError, authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoNetshopService, NETSHOP_FRESHNESS_PATH } from "@/lib/django/netshop-service";
import { netshopPlatformsForPrincipal, requireSupportedInsightScope } from "@/lib/netshop/access";
import { NetshopQueryError, netshopQueryErrorPayload } from "@/lib/netshop/query-contract";

export async function GET(request: Request) {
  const signal = AbortSignal.any([request.signal, AbortSignal.timeout(15_000)]);
  try {
    const principal = await requireAppPrincipal();
    requireSupportedInsightScope(principal);
    const url = new URL(request.url);
    const requested = url.searchParams.getAll("platform");
    for (const key of new Set(url.searchParams.keys())) {
      if (key !== "platform") throw new NetshopQueryError("invalid_request", "查询参数未知");
    }
    const allowed = netshopPlatformsForPrincipal(principal, requested);
    const query = new URLSearchParams();
    allowed.forEach((p) => query.append("platform", p));
    const result = await createDjangoNetshopService().request<unknown>(
      principal,
      { method: "GET", path: NETSHOP_FRESHNESS_PATH, query, service: "reader" },
      { signal },
    );
    const current = await requireAppPrincipal();
    if (JSON.stringify([principal.email, principal.role, principal.scope]) !== JSON.stringify([current.email, current.role, current.scope])) {
      throw new AuthorizationError(403, "access_denied", "读取期间账号权限已变化");
    }
    return Response.json(result.data, {
      headers: { "cache-control": "no-store", "X-Netshop-Data-Revision": result.revision ?? "" },
    });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    const payload = netshopQueryErrorPayload(error, "网店数据截至日读取失败");
    return Response.json(payload.body, { status: payload.status, headers: { "cache-control": "no-store" } });
  }
}
