import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  NETSHOP_JZT_CONFIG_PATH,
  NETSHOP_JZT_CONFIRM_PATH,
  NETSHOP_JZT_PATROL_PATH,
  NETSHOP_JZT_STATUS_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 512 * 1024;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;
const ALLOWED_ACTIONS = new Set(["config", "confirm", "patrol"] as const);
type JztRouteAction = "config" | "confirm" | "patrol";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(READ_ROLES);
    const query = new URL(request.url).searchParams;
    const result = await createDjangoNetshopService().request<JsonRecord>(
      principal,
      { method: "GET", path: NETSHOP_JZT_STATUS_PATH, service: "reader", query },
      { signal: request.signal },
    );
    const headers: Record<string, string> = { "cache-control": "no-store" };
    if (result.revision) headers["x-netshop-data-revision"] = result.revision;
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取京准通托管状态失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "京准通托管与巡检操作");
    const params = new URL(request.url).searchParams;
    const hasJsonContent = Boolean(request.headers.get("content-type")?.includes("application/json"));
    const contentLength = request.headers.get("content-length");
    const rawPayload: JsonRecord = (!hasJsonContent && (!contentLength || contentLength === "0"))
      ? {}
      : await readBoundedJsonObject(request, MAX_BODY_BYTES);

    const queryActionRaw = params.get("action");
    const queryAction = queryActionRaw !== null ? queryActionRaw.trim().toLowerCase() : "";
    if (queryActionRaw !== null && !ALLOWED_ACTIONS.has(queryAction as JztRouteAction)) {
      throw new PublicApiError(400, "invalid_request", "京准通操作 action 无效，仅支持 config、confirm 或 patrol。");
    }

    let bodyAction = "";
    if (rawPayload.action !== undefined) {
      if (typeof rawPayload.action !== "string" || !rawPayload.action.trim()) {
        throw new PublicApiError(400, "invalid_request", "请求体中的 action 必须是非空字符串。");
      }
      bodyAction = rawPayload.action.trim().toLowerCase();
      if (!queryAction && !ALLOWED_ACTIONS.has(bodyAction as JztRouteAction)) {
        throw new PublicApiError(400, "invalid_request", "京准通操作 action 无效，仅支持 config、confirm 或 patrol。");
      }
      if (queryAction && ALLOWED_ACTIONS.has(bodyAction as JztRouteAction) && bodyAction !== queryAction) {
        throw new PublicApiError(400, "invalid_request", "查询参数与请求体中的 action 不一致。");
      }
    }

    const resolvedAction: JztRouteAction = (queryAction || bodyAction || "confirm") as JztRouteAction;
    let targetPath: string;
    let payload: JsonRecord = rawPayload;
    if (resolvedAction === "patrol") {
      targetPath = NETSHOP_JZT_PATROL_PATH;
      const { action: _action, ...rest } = rawPayload;
      void _action;
      payload = rest;
    } else if (resolvedAction === "config") {
      targetPath = NETSHOP_JZT_CONFIG_PATH;
      if (bodyAction === "config") {
        const { action: _action, ...rest } = rawPayload;
        void _action;
        payload = rest;
      }
    } else {
      targetPath = NETSHOP_JZT_CONFIRM_PATH;
      if (bodyAction === "confirm") {
        const { action: _action, ...rest } = rawPayload;
        void _action;
        payload = rest;
      }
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
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "执行京准通托管或巡检操作失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
