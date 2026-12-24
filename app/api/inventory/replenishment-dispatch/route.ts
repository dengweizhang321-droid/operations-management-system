import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_REPLENISHMENT_DISPATCH_CONFIRM_PATH,
  INVENTORY_REPLENISHMENT_SUMMARY_PATH,
} from "@/lib/django/inventory-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 2 * 1024 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "自营补货汇总");
    const rawQuery = new URL(request.url).searchParams.toString();
    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      { method: "GET", path: INVENTORY_REPLENISHMENT_SUMMARY_PATH, service: "reader", rawQuery },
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取自营补货汇总失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "自营补货汇总与确认派单");
    const params = new URL(request.url).searchParams;
    const hasJsonContent = Boolean(request.headers.get("content-type")?.includes("application/json"));
    const contentLength = request.headers.get("content-length");
    const rawPayload: JsonRecord = (!hasJsonContent && (!contentLength || contentLength === "0"))
      ? {}
      : await readBoundedJsonObject(request, MAX_BODY_BYTES);

    const action = (params.get("action") ?? (typeof rawPayload.action === "string" ? rawPayload.action : "")).trim().toLowerCase();
    if (action && action !== "summary" && action !== "confirm") {
      throw new PublicApiError(400, "invalid_request", "action 仅支持 summary 或 confirm");
    }
    const isSummary = action === "summary" || (!action && !("items" in rawPayload) && !("planIds" in rawPayload));
    const { action: _action, ...payload } = rawPayload;
    void _action;

    const result = await createDjangoInventoryService().requestJson<JsonRecord>(
      principal,
      {
        method: "POST",
        path: isSummary ? INVENTORY_REPLENISHMENT_SUMMARY_PATH : INVENTORY_REPLENISHMENT_DISPATCH_CONFIRM_PATH,
        service: "writer",
        payload,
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "执行自营补货汇总或确认派单失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
