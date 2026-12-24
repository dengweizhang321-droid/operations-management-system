import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoCustomerService,
  CUSTOMER_SERVICE_SETTINGS_PATH,
  getCustomerServiceBackendMode,
} from "@/lib/django/customer-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 128 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "店铺客服配置读取");
    await getCustomerServiceBackendMode();
    const rawQuery = new URL(request.url).searchParams.toString();
    const result = await createDjangoCustomerService().requestJson<JsonRecord>(
      principal,
      { method: "GET", path: CUSTOMER_SERVICE_SETTINGS_PATH, service: "reader", rawQuery },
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取店铺客服配置失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

async function handleWrite(request: Request, method: "POST" | "PUT") {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "店铺客服配置修改");
    await getCustomerServiceBackendMode();
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await createDjangoCustomerService().requestJson<JsonRecord>(
      principal,
      { method, path: CUSTOMER_SERVICE_SETTINGS_PATH, service: "writer", payload },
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "保存店铺客服配置失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export function POST(request: Request) {
  return handleWrite(request, "POST");
}

export function PUT(request: Request) {
  return handleWrite(request, "PUT");
}
