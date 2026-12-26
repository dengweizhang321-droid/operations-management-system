import { AuthorizationError, authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoNetshopService } from "@/lib/django/netshop-service";
import { netshopAuthorizedStoresForPrincipal, netshopPlatformsForPrincipal, netshopOutletsForPrincipal, requireSupportedInsightScope } from "@/lib/netshop/access";
import { netshopQueryErrorPayload } from "@/lib/netshop/query-contract";
import { decodeProductDetail, decodeProductInsights, ProductResponseError, validateProductQuery } from "./contract";

/** Product-owned adapter. I registers both fixed paths in the common gateway. */
export async function readProductApi(request: Request, detail = false) {
  try {
    const principal = await requireAppPrincipal(undefined, { storeScoped: { page: "product-performance" } });
    requireSupportedInsightScope(principal);
    const query = new URLSearchParams(new URL(request.url).searchParams);
    const authorized = netshopAuthorizedStoresForPrincipal(principal);
    if (authorized) {
      const allowedPlatforms = [...new Set(authorized.map((s) => s.platform))];
      const allowedOutlets = new Set(authorized.map((s) => `${s.platform}\x1f${s.netshopShopName}`));
      for (const p of query.getAll("platform")) {
        if (!allowedPlatforms.includes(p as "京东" | "天猫")) throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的网店平台");
      }
      for (const o of query.getAll("outlet")) {
        if (!allowedOutlets.has(o)) throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的店铺");
      }
      if (!query.getAll("platform").length) for (const p of allowedPlatforms) query.append("platform", p);
      if (!query.getAll("outlet").length) {
        const effPlatforms = new Set(query.getAll("platform"));
        for (const s of authorized) if (effPlatforms.has(s.platform)) query.append("outlet", `${s.platform}\x1f${s.netshopShopName}`);
      }
    }
    const spec = validateProductQuery(query, detail);
    netshopPlatformsForPrincipal(principal, spec.shared.platforms);
    netshopOutletsForPrincipal(principal, spec.shared.shops, spec.shared.platforms);
    const result = await createDjangoNetshopService().request<unknown>(principal, {
      method: "GET", path: detail ? "/api/netshop/product-insights/detail" : "/api/netshop/product-insights", query, service: "reader",
    }, { signal: request.signal, insightsTimeoutMs: 90_000 });
    const current = await requireAppPrincipal(undefined, { storeScoped: { page: "product-performance" } });
    if (JSON.stringify([principal.email, principal.role, principal.scope]) !== JSON.stringify([current.email, current.role, current.scope])) throw new AuthorizationError(403, "access_denied", "取数期间账号权限已变化，请重新读取");
    const data = detail ? decodeProductDetail(result.data, query, result.revision) : decodeProductInsights(result.data, query, result.revision);
    return Response.json(data, { headers: { "cache-control": "no-store", "X-Netshop-Data-Revision": result.revision! } });
  } catch (error) {
    if (error instanceof ProductResponseError) return Response.json({ code: error.code, error: error.message }, { status: error.status, headers: { "cache-control": "no-store" } });
    const auth = authorizationErrorResponse(error); if (auth) return auth;
    const failure = netshopQueryErrorPayload(error, "商品来源读取失败");
    return Response.json(failure.body, { status: failure.status, headers: { "cache-control": "no-store" } });
  }
}
