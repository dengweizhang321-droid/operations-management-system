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

// 到货核销：清理清单与明细（GET）、批量结单和重算（POST）、人工改到货数（PATCH）。字段校验在 Django。

function errorResponse(status: number, message: string) {
  return Response.json({ ok: false, message }, { status, headers: { "cache-control": "no-store" } });
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "备货计划");
    const params = new URL(request.url).searchParams;
    const cleanup = params.get("view") === "cleanup";
    const planId = params.get("planId");
    if ([...params.keys()].length !== 1 || (!cleanup && !/^[A-Za-z0-9_-]{1,128}$/.test(planId ?? ""))) {
      return errorResponse(400, "到货核销查询须指定 view=cleanup 或 planId");
    }
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(
      principal,
      { method: "GET", path: INVENTORY_REPLENISHMENT_ARRIVALS_PATH, service: "reader", rawQuery: params.toString() },
      { signal: request.signal },
    );
    return Response.json(result.data, { headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision } });
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "读取到货核销数据失败。", { headers: { "cache-control": "no-store" } });
  }
}

async function write(request: Request, method: "POST" | "PATCH", failure: string) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "备货计划", "修改");
    const body = await request.json().catch(() => null) as Record<string, unknown> | null;
    if (!body || typeof body !== "object" || Array.isArray(body)) return errorResponse(400, "请求内容无效");
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(
      principal,
      { method, path: INVENTORY_REPLENISHMENT_ARRIVALS_PATH, service: "writer", payload: body },
      { signal: request.signal },
    );
    return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision } });
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, failure, { headers: { "cache-control": "no-store" } });
  }
}

export async function POST(request: Request) {
  return write(request, "POST", "批量处理备货计划失败。");
}

export async function PATCH(request: Request) {
  return write(request, "PATCH", "修改到货数量失败。");
}
