import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import { MARKET_COMMANDS_PATH, requestDjangoMarketService } from "@/lib/django/market-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";
import { isMarketMaintenanceRequest, marketMaintenanceDomain } from "@/lib/market/maintenance-contract";
import { runPromptTrial } from "@/lib/market/prompt-trial";

/**
 * One-off maintenance for tools/market-review-maintenance.ts, which runs in Node and so cannot prove
 * a same-origin page. The path is exempt from the Worker's same-origin gate; in exchange it accepts
 * only the listed actions and requires a custom header, which another website cannot send without a
 * CORS preflight that this application never grants.
 */
export async function POST(request: Request) {
  try {
    if (!isMarketMaintenanceRequest(request.headers)) {
      throw new PublicApiError(403, "access_denied", "此地址只供本机维护工具使用");
    }
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "市场数据维护", "修改");
    const command = await readBoundedJsonObject(request, 64 * 1024);
    const domain = marketMaintenanceDomain(command);
    if (!domain) throw new PublicApiError(400, "invalid_request", "不支持的市场维护操作");
    if (domain === "trial") return Response.json(await runPromptTrial(principal, command), { headers: { "cache-control": "no-store" } });
    const result = await requestDjangoMarketService<{ ok: boolean; result: unknown }>(
      principal,
      { path: MARKET_COMMANDS_PATH, service: "writer", payload: { contractVersion: "market-command-v1", domain, command } },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      headers: { "cache-control": "no-store", "x-market-data-revision": result.revision },
    });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    return safeApiErrorResponse(error, "市场数据维护失败", { headers: { "cache-control": "no-store" } });
  }
}
