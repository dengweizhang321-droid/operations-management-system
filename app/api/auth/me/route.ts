import { env } from "cloudflare:workers";
import { NextResponse } from "next/server";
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

export async function GET(request: Request) {
  if (!isStaffEntryMode(env as Record<string, unknown>)) {
    return NextResponse.json({ error: "仅在员工入口模式下可用" }, { status: 404, headers: { "cache-control": "no-store" } });
  }
  if (isStaffEntryMisconfigured(env as Record<string, unknown>)) {
    return NextResponse.json({ error: "员工入口配置不安全" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
  const token = readCookieValue(request.headers.get("cookie"), STAFF_SESSION_COOKIE_NAME);
  if (!token) {
    return NextResponse.json({ error: "请先使用钉钉扫码登录" }, { status: 401, headers: { "cache-control": "no-store" } });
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
    return NextResponse.json(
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
      return NextResponse.json({ error: "登录已失效，请重新扫码登录" }, { status: 401, headers: { "cache-control": "no-store" } });
    }
    return NextResponse.json({ error: "登录验证服务暂时不可用" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
}
