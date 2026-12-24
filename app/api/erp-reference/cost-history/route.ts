import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoErpReferenceService,
  ERP_REFERENCE_COST_HISTORY_PATH,
  getErpReferenceBackendMode,
} from "@/lib/django/erp-reference-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 256 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "ERP历史成本");
    await getErpReferenceBackendMode();
    const rawQuery = new URL(request.url).searchParams.toString();
    const result = await createDjangoErpReferenceService().requestJson<JsonRecord>(
      principal,
      { method: "GET", path: ERP_REFERENCE_COST_HISTORY_PATH, service: "reader", rawQuery },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-erp-reference-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取ERP货品历史成本失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

async function handleWrite(request: Request, method: "POST" | "PUT") {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "ERP历史成本写入");
    await getErpReferenceBackendMode();
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await createDjangoErpReferenceService().requestJson<JsonRecord>(
      principal,
      { method, path: ERP_REFERENCE_COST_HISTORY_PATH, service: "writer", payload },
      { signal: request.signal },
    );
    const headers: Record<string, string> = {
      "cache-control": "no-store",
      "x-erp-reference-data-revision": result.revision,
    };
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "保存ERP货品历史成本失败", {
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
