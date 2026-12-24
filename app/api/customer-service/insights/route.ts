import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoCustomerService,
  CUSTOMER_SERVICE_INSIGHTS_PATH,
  getCustomerServiceBackendMode,
} from "@/lib/django/customer-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";

type JsonRecord = Record<string, unknown>;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "客服洞察与慢响应周报");
    await getCustomerServiceBackendMode();
    const rawQuery = new URL(request.url).searchParams.toString();
    const result = await createDjangoCustomerService().requestJson<JsonRecord>(
      principal,
      { method: "GET", path: CUSTOMER_SERVICE_INSIGHTS_PATH, service: "reader", rawQuery },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-customer-service-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取客服洞察与慢响应周报失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
