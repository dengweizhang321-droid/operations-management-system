import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoInventoryService,
  INVENTORY_REPLENISHMENT_APPROVAL_SETTINGS_PATH,
} from "@/lib/django/inventory-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { isSameOriginWriteRequest } from "@/lib/http/same-origin";

const ALLOWED_PATCH_KEYS = new Set(["enabled", "systemLaunch", "expectedVersion"]);

function invalidRequestResponse(message: string) {
  return Response.json(
    { error: message, code: "invalid_request" },
    { status: 400, headers: { "cache-control": "no-store" } },
  );
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "系统设置", "查看备货审批开关");
    const params = new URL(request.url).searchParams;
    if ([...params.keys()].length > 0) {
      return invalidRequestResponse("备货审批开关查询包含未知查询参数");
    }
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(
      principal,
      {
        method: "GET",
        path: INVENTORY_REPLENISHMENT_APPROVAL_SETTINGS_PATH,
        service: "reader",
      },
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
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "读取备货审批开关失败。", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function PATCH(request: Request) {
  if (!isSameOriginWriteRequest(request)) {
    return Response.json(
      { error: "跨站写入请求被拒绝。", code: "cross_site_request_rejected" },
      { status: 403, headers: { "cache-control": "no-store" } },
    );
  }
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "系统设置", "修改备货审批开关");
    const params = new URL(request.url).searchParams;
    if ([...params.keys()].length > 0) {
      return invalidRequestResponse("备货审批开关保存包含未知查询参数");
    }
    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return invalidRequestResponse("备货审批开关请求体必须是 JSON 对象");
    }
    const record = body as Record<string, unknown>;
    const keys = Object.keys(record);
    if (
      keys.length !== ALLOWED_PATCH_KEYS.size
      || keys.some((key) => !ALLOWED_PATCH_KEYS.has(key))
      || typeof record.enabled !== "boolean"
      || typeof record.systemLaunch !== "boolean"
      || typeof record.expectedVersion !== "number"
      || !Number.isSafeInteger(record.expectedVersion)
      || record.expectedVersion < 0
    ) {
      return invalidRequestResponse("备货审批开关请求参数无效");
    }
    if (record.enabled === false && record.systemLaunch === true) {
      return invalidRequestResponse("请先开启「备货自动提交审批」总开关，再开启「系统自动发起」");
    }
    const payload = {
      enabled: record.enabled,
      systemLaunch: record.systemLaunch,
      expectedVersion: record.expectedVersion,
    };
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(
      principal,
      {
        method: "PATCH",
        path: INVENTORY_REPLENISHMENT_APPROVAL_SETTINGS_PATH,
        service: "writer",
        payload,
      },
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
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "保存备货审批开关失败。", {
      headers: { "cache-control": "no-store" },
    });
  }
}
