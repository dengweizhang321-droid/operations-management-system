import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoFinanceService,
  FINANCE_TARGET_MONTHLY_PATH,
} from "@/lib/django/finance-service";
import { requireDjangoRecord } from "@/lib/django/response-contract";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "经营目标");
    const params = new URL(request.url).searchParams;
    const years = params.getAll("year");
    if (years.length !== 1 || !/^(?:19|20|21)\d{2}$/.test(years[0])) {
      throw new PublicApiError(400, "invalid_request", "月度趋势必须提供唯一有效年份 YYYY");
    }
    const result = await createDjangoFinanceService().request<Record<string, unknown>>(
      principal,
      { method: "GET", path: FINANCE_TARGET_MONTHLY_PATH, query: params, service: "reader" },
      { signal: request.signal },
    );
    const headers = new Headers({ "cache-control": "no-store" });
    if (result.revision) headers.set("x-finance-data-revision", result.revision);
    return Response.json(requireDjangoRecord(result.data), { headers });
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "月度销售与利润趋势读取失败。", {
      headers: { "cache-control": "no-store" },
    });
  }
}
