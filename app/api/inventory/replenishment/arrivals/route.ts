import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_REPLENISHMENT_ARRIVALS_PATH,
} from "@/lib/django/inventory-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 16 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

// 到货核销：查询参数和请求字段都在 Django 校验。

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "到货核销");
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      {
        method: "GET",
        path: INVENTORY_REPLENISHMENT_ARRIVALS_PATH,
        service: "reader",
        rawQuery: new URL(request.url).searchParams.toString(),
      },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取到货数失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "到货核销写入");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      { method: "POST", path: INVENTORY_REPLENISHMENT_ARRIVALS_PATH, service: "writer", payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "到货核销处理失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
