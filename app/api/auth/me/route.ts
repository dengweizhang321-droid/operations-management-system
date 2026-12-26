import { env } from "cloudflare:workers";
import {
  authorizationErrorResponse,
  requireAppPrincipal,
} from "@/lib/auth/authorization";
import {
  STAFF_SESSION_COOKIE_NAME,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  readCookieValue,
} from "@/lib/auth/staff-entry";
import {
  ACCESS_CONTROL_SESSION_RESOLVE_PATH,
  AccessControlServiceError,
  createDjangoAccessControlService,
} from "@/lib/django/access-control-service";

export const dynamic = "force-dynamic";

const roleLabels = {
  viewer: "查看者",
  analyst: "分析员",
  operator: "运营人员",
  admin: "管理员",
} as const;

export async function GET(request?: Request) {
  const runtimeEnv = env as Record<string, unknown>;
  if (isStaffEntryMode(runtimeEnv)) {
    if (isStaffEntryMisconfigured(runtimeEnv)) {
      return Response.json({ error: "员工入口配置不安全" }, { status: 503, headers: { "cache-control": "no-store" } });
    }
    const token = readCookieValue(request?.headers.get("cookie"), STAFF_SESSION_COOKIE_NAME);
    if (!token) {
      return Response.json({ error: "请先使用钉钉扫码登录" }, { status: 401, headers: { "cache-control": "no-store" } });
    }
    try {
      const result = await createDjangoAccessControlService().request<{ user: Record<string, unknown>; expiresAt: string }>(
        { email: "staff-session@teruisi.internal", displayName: "Staff Session", role: "viewer", scope: null },
        {
          method: "POST",
          path: ACCESS_CONTROL_SESSION_RESOLVE_PATH,
          service: "reader",
          payload: { token },
          staffAuth: true,
        },
      );
      const user = result.data.user;
      return Response.json(
        {
          displayName: user.displayName,
          jobLabel: user.jobLabel ?? "",
          scope: user.scope,
          pages: user.pages ?? [],
          canViewCost: user.canViewCost === true,
          expiresAt: result.data.expiresAt,
        },
        { headers: { "cache-control": "no-store" } },
      );
    } catch (error) {
      if (error instanceof AccessControlServiceError && (error.status === 401 || error.status === 403)) {
        return Response.json({ error: "登录已失效，请重新扫码登录" }, { status: 401, headers: { "cache-control": "no-store" } });
      }
      return Response.json({ error: "登录验证服务暂时不可用" }, { status: 503, headers: { "cache-control": "no-store" } });
    }
  }

  try {
    const principal = await requireAppPrincipal();
    return Response.json(
      {
        user: {
          email: principal.email,
          displayName: principal.displayName,
          role: principal.role,
          roleLabel: roleLabels[principal.role],
          scopeRestricted: principal.scope !== null,
        },
      },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return Response.json(
      { error: "读取登录身份失败" },
      { status: 500, headers: { "cache-control": "no-store" } },
    );
  }
}
