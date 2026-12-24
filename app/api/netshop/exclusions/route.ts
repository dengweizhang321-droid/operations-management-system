import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  NETSHOP_EXCLUSIONS_CONFIRM_PATH,
  NETSHOP_EXCLUSIONS_PATH,
  NETSHOP_EXCLUSIONS_PROPOSE_PATH,
  NETSHOP_EXCLUSIONS_SCAN_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 512 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    const query = new URL(request.url).searchParams;
    const result = await createDjangoNetshopService().request<JsonRecord>(
      principal,
      { method: "GET", path: NETSHOP_EXCLUSIONS_PATH, service: "reader", query },
      { signal: request.signal },
    );
    const headers: Record<string, string> = { "cache-control": "no-store" };
    if (result.revision) headers["x-netshop-data-revision"] = result.revision;
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取网店异常剔除记录失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "网店异常单剔除操作");
    const params = new URL(request.url).searchParams;
    const hasJsonContent = Boolean(request.headers.get("content-type")?.includes("application/json"));
    const contentLength = request.headers.get("content-length");
    const rawPayload: JsonRecord = (!hasJsonContent && (!contentLength || contentLength === "0"))
      ? {}
      : await readBoundedJsonObject(request, MAX_BODY_BYTES);

    const action = (params.get("action") ?? (typeof rawPayload.action === "string" ? rawPayload.action : "")).trim().toLowerCase();
    if (action && !["propose", "confirm", "revert", "scan"].includes(action)) {
      throw new PublicApiError(400, "invalid_request", "action 仅支持 propose、confirm、revert 或 scan");
    }

    let targetPath = NETSHOP_EXCLUSIONS_CONFIRM_PATH;
    let payload: JsonRecord = rawPayload;
    if (action === "propose") {
      targetPath = NETSHOP_EXCLUSIONS_PROPOSE_PATH;
      const { action: _action, ...rest } = rawPayload;
      void _action;
      payload = rest;
    } else if (action === "scan") {
      targetPath = NETSHOP_EXCLUSIONS_SCAN_PATH;
      const { action: _action, ...rest } = rawPayload;
      void _action;
      payload = rest;
    } else if (action === "revert") {
      targetPath = NETSHOP_EXCLUSIONS_CONFIRM_PATH;
      payload = { ...rawPayload, action: "revert" };
    } else if (action === "confirm") {
      targetPath = NETSHOP_EXCLUSIONS_CONFIRM_PATH;
      const { action: _action, ...rest } = rawPayload;
      void _action;
      payload = rest;
    }

    const result = await createDjangoNetshopService().request<JsonRecord>(
      principal,
      { method: "POST", path: targetPath, service: "writer", payload },
      { signal: request.signal },
    );
    const headers: Record<string, string> = { "cache-control": "no-store" };
    if (result.revision) headers["x-netshop-data-revision"] = result.revision;
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "执行网店异常单剔除请求失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
