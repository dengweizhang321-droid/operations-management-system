import { authorizationErrorResponse, requireAppPrincipal, requireUnrestrictedDataScope, AuthorizationError } from "@/lib/auth/authorization";
import { requestDjangoBiInventory } from "@/lib/django/bi-service";
import { decodeBiInventoryReply } from "@/lib/bi/cockpit-contract";
import { safeApiErrorResponse } from "@/lib/http/api-error";

export async function GET(request: Request) {
  const started = performance.now();
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "BI库存健康");
    const rpcStarted = performance.now();
    const result = await requestDjangoBiInventory<unknown>(principal, new URL(request.url).searchParams.toString(), { signal: request.signal });
    const rpcDur = performance.now() - rpcStarted;
    const current = await requireAppPrincipal();
    if (JSON.stringify(current) !== JSON.stringify(principal)) throw new AuthorizationError(403, "access_denied", "读取期间账号权限已变化");
    const totalDur = performance.now() - started;
    return Response.json(decodeBiInventoryReply(result.data), {
      headers: {
        "cache-control": "no-store",
        "x-bi-data-revision": result.revision,
        "server-timing": `edge;dur=${totalDur.toFixed(1)}, inventory_rpc;dur=${rpcDur.toFixed(1)}`,
      },
    });
  } catch (error) { return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "库存健康读取失败"); }
}
