import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_PURCHASE_SHEET_PATH,
} from "@/lib/django/inventory-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";

const ALLOWED_QUERY_KEYS = new Set(["supplier", "warehouse"]);
const PURCHASE_SHEET_ROLES = ["operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(PURCHASE_SHEET_ROLES);
    requireUnrestrictedDataScope(principal, "采购清单汇总");
    const params = new URL(request.url).searchParams;
    for (const key of params.keys()) {
      if (!ALLOWED_QUERY_KEYS.has(key)) {
        throw new PublicApiError(400, "invalid_request", `采购清单汇总包含未知查询参数：${key}`);
      }
      if (params.getAll(key).length > 1) {
        throw new PublicApiError(400, "invalid_request", `查询参数 ${key} 不能重复。`);
      }
    }
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(
      principal,
      { method: "GET", path: INVENTORY_PURCHASE_SHEET_PATH, service: "reader", rawQuery: params.toString() },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-inventory-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取采购清单汇总失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
