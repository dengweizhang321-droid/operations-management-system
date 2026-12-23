import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import { requestMarketMonthlyCoverage } from "@/lib/django/market-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场月榜覆盖");
    const incoming = new URL(request.url).searchParams;
    const query = new URLSearchParams({
      category: incoming.get("category") ?? "",
      scope: incoming.get("scope") ?? "",
      rankingDimension: (incoming.get("rankingDimension") ?? "").toUpperCase(),
      priceBandFilter: incoming.get("priceBandFilter") ?? "全部",
      startDate: incoming.get("startDate") ?? "",
      endDate: incoming.get("endDate") ?? "",
    });
    const result = await requestMarketMonthlyCoverage<Record<string, unknown>>(
      principal,
      query,
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取市场月榜覆盖失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
