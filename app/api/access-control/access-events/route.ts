import { env } from "cloudflare:workers";
import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { isPageId } from "@/lib/auth/page-catalog";
import {
  STAFF_IP_HEADER,
  STAFF_SESSION_COOKIE_NAME,
  getStaffPublicOrigin,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  readCookieValue,
} from "@/lib/auth/staff-entry";
import {
  ACCESS_CONTROL_ACCESS_EVENTS_PATH,
  ACCESS_CONTROL_SESSION_RESOLVE_PATH,
  AccessControlServiceError,
  createDjangoAccessControlService,
} from "@/lib/django/access-control-service";
import { accessControlErrorResponse, boundedAccessQuery } from "@/app/api/access-control/route-helpers";
import { isSameOriginWriteRequest } from "@/lib/http/same-origin";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "登录与访问记录", "读取");
    const query = boundedAccessQuery(request, ["page", "pageSize", "userEmail", "eventType"]);
    const result = await createDjangoAccessControlService().request<Record<string, unknown>>(
      principal,
      {
        method: "GET",
        path: ACCESS_CONTROL_ACCESS_EVENTS_PATH,
        service: "reader",
        query,
      },
      { signal: request.signal },
    );
    return Response.json(result.data, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    return accessControlErrorResponse(error, "读取登录与访问记录失败");
  }
}

export async function POST(request: Request) {
  const runtimeEnv = env as Record<string, unknown>;
  if (!isStaffEntryMode(runtimeEnv)) {
    return Response.json({ error: "Not found" }, { status: 404, headers: { "cache-control": "no-store" } });
  }
  if (isStaffEntryMisconfigured(runtimeEnv)) {
    return Response.json({ error: "员工入口配置不安全" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
  const publicOrigin = getStaffPublicOrigin(runtimeEnv);
  if (!publicOrigin) {
    return Response.json({ error: "员工入口来源地址未配置" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
  if (!isSameOriginWriteRequest(request, { expectedOrigin: publicOrigin })) {
    return Response.json({ error: "非法来源请求" }, { status: 403, headers: { "cache-control": "no-store" } });
  }
  const token = readCookieValue(request.headers.get("cookie"), STAFF_SESSION_COOKIE_NAME);
  if (!token) {
    return Response.json({ error: "请先登录" }, { status: 401, headers: { "cache-control": "no-store" } });
  }
  let body: { page?: unknown };
  try {
    body = (await request.json()) as { page?: unknown };
  } catch {
    return Response.json({ error: "请求格式无效" }, { status: 400, headers: { "cache-control": "no-store" } });
  }
  const page = typeof body?.page === "string" ? body.page.trim() : "";
  if (!isPageId(page)) {
    return Response.json({ error: "页面标识无效" }, { status: 400, headers: { "cache-control": "no-store" } });
  }
  try {
    const service = createDjangoAccessControlService();
    const resolved = await service.request<{ user?: Record<string, unknown> }>(
      { email: "staff-session@teruisi.internal", displayName: "Staff Session", role: "viewer", scope: null },
      {
        method: "POST",
        path: ACCESS_CONTROL_SESSION_RESOLVE_PATH,
        service: "reader",
        payload: { token },
        staffAuth: true,
      },
      { signal: request.signal },
    );
    const user = resolved.data.user;
    if (!user || typeof user.email !== "string") {
      return Response.json({ error: "登录已失效" }, { status: 401, headers: { "cache-control": "no-store" } });
    }
    const pages = Array.isArray(user.pages) ? user.pages.filter(isPageId) : [];
    if (!pages.includes(page)) {
      return Response.json({ error: "无权记录未授权页面" }, { status: 403, headers: { "cache-control": "no-store" } });
    }
    const scope = user.scope as { stores?: unknown } | null;
    const storeKeys = Array.isArray(scope?.stores) ? scope.stores.filter((v): v is string => typeof v === "string") : [];
    const ip = (request.headers.get(STAFF_IP_HEADER) ?? "").trim().slice(0, 64);
    await service.request<Record<string, unknown>>(
      { email: "staff-session@teruisi.internal", displayName: "Staff Session", role: "viewer", scope: null },
      {
        method: "POST",
        path: ACCESS_CONTROL_ACCESS_EVENTS_PATH,
        service: "writer",
        payload: {
          eventType: "page_view",
          userEmail: user.email,
          displayName: typeof user.displayName === "string" ? user.displayName : "",
          page,
          storeKeys,
          reason: "",
          ip,
        },
        staffAuth: true,
      },
      { signal: request.signal },
    );
    return Response.json({ ok: true }, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    if (error instanceof AccessControlServiceError && (error.status === 401 || error.status === 403)) {
      return Response.json({ error: "登录已失效" }, { status: 401, headers: { "cache-control": "no-store" } });
    }
    return Response.json({ error: "访问记录写入失败" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
}
