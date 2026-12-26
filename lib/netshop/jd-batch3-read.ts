import { AuthorizationError, authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import type { PageId } from "@/lib/auth/page-catalog";
import { createDjangoNetshopService } from "@/lib/django/netshop-service";
import { netshopPlatformsForPrincipal, netshopShopParamForPrincipal, requireSupportedInsightScope } from "@/lib/netshop/access";
import { NetshopQueryError, netshopQueryErrorPayload } from "@/lib/netshop/query-contract";

/**
 * Thin edge adapter shared by the third-batch JD read routes (客服管家、热门关键词、
 * 关键词排名). It only authenticates, whitelists query names and forwards one
 * GET to the netshop Django reader; all filtering, aggregation and limits live there.
 */
export async function readJdBatch3Api(
  request: Request,
  path: string,
  allowedKeys: ReadonlySet<string>,
  failure: string,
  options?: { storePage?: PageId },
) {
  const signal = AbortSignal.any([request.signal, AbortSignal.timeout(60_000)]);
  const requirement = options?.storePage ? { storeScoped: { page: options.storePage } } : {};
  try {
    const principal = await requireAppPrincipal(undefined, requirement);
    requireSupportedInsightScope(principal);
    netshopPlatformsForPrincipal(principal, ["京东"]);
    const query = new URLSearchParams(new URL(request.url).searchParams);
    for (const key of new Set(query.keys())) {
      if (!allowedKeys.has(key) || query.getAll(key).length !== 1) throw new NetshopQueryError("invalid_request", "查询参数未知或重复");
    }
    if (options?.storePage && principal.scope?.stores?.length) {
      const boundShop = netshopShopParamForPrincipal(principal, query.get("shop"), "京东");
      if (boundShop) query.set("shop", boundShop);
    }
    const result = await createDjangoNetshopService().request<unknown>(principal, { method: "GET", path, query, service: "reader" }, { signal });
    const current = await requireAppPrincipal(undefined, requirement);
    if (JSON.stringify([principal.email, principal.role, principal.scope]) !== JSON.stringify([current.email, current.role, current.scope])) {
      throw new AuthorizationError(403, "access_denied", "取数期间账号权限已变化，请重新读取");
    }
    return Response.json(result.data, { headers: { "cache-control": "no-store", "X-Netshop-Data-Revision": result.revision ?? "" } });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    const payload = netshopQueryErrorPayload(error, failure);
    return Response.json(payload.body, { status: payload.status, headers: { "cache-control": "no-store" } });
  }
}
