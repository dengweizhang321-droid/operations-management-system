import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_BULK_HOLD_AGE_LOCK_PATH,
  INVENTORY_BULK_HOLDS_PATH,
} from "@/lib/django/inventory-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 512 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "库存停补名单");
    const rawQuery = new URL(request.url).searchParams.toString();
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      { method: "GET", path: INVENTORY_BULK_HOLDS_PATH, service: "reader", rawQuery },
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取库存停补名单失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "库存停补名单写入");
    const params = new URL(request.url).searchParams;
    const rawPayload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const action = (params.get("action") ?? (typeof rawPayload.action === "string" ? rawPayload.action : "")).trim().toLowerCase();
    const isAgeLock = action === "age-lock" || action === "age_lock";
    const { action: _action, ...payload } = rawPayload;
    void _action;
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      {
        method: "POST",
        path: isAgeLock ? INVENTORY_BULK_HOLD_AGE_LOCK_PATH : INVENTORY_BULK_HOLDS_PATH,
        service: "writer",
        payload: isAgeLock ? payload : rawPayload,
      },
      { signal: request.signal },
    );
    const headers: Record<string, string> = {
      "cache-control": "no-store",
      "x-inventory-data-revision": result.revision,
    };
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "新增库存停补名单或执行库龄锁仓失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function PATCH(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "库存停补名单修改");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      { method: "PATCH", path: INVENTORY_BULK_HOLDS_PATH, service: "writer", payload },
      { signal: request.signal },
    );
    const headers: Record<string, string> = {
      "cache-control": "no-store",
      "x-inventory-data-revision": result.revision,
    };
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "更新库存停补名单失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function DELETE(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "库存停补名单移出");
    const params = new URL(request.url).searchParams;
    let payload: JsonRecord;
    if (params.get("id") && !request.headers.get("content-type")?.includes("application/json")) {
      const rawId = params.get("id")!.trim();
      payload = { ids: [/^\d+$/.test(rawId) ? Number(rawId) : rawId] };
    } else {
      payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    }
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      { method: "DELETE", path: INVENTORY_BULK_HOLDS_PATH, service: "writer", payload },
      { signal: request.signal },
    );
    const headers: Record<string, string> = {
      "cache-control": "no-store",
      "x-inventory-data-revision": result.revision,
    };
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "移出库存停补名单失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
