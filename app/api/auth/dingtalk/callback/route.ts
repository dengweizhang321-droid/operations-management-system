import { env } from "cloudflare:workers";
import { NextResponse } from "next/server";
import {
  STAFF_IP_HEADER,
  STAFF_NONCE_COOKIE_NAME,
  STAFF_SESSION_COOKIE_NAME,
  getStaffPublicOrigin,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  readCookieValue,
} from "@/lib/auth/staff-entry";
import {
  ACCESS_CONTROL_LOGIN_COMPLETE_PATH,
  AccessControlServiceError,
  createDjangoAccessControlService,
} from "@/lib/django/access-control-service";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const runtimeEnv = env as Record<string, unknown>;
  if (!isStaffEntryMode(runtimeEnv)) {
    return NextResponse.json({ error: "仅在员工入口模式下可用" }, { status: 404, headers: { "cache-control": "no-store" } });
  }
  if (isStaffEntryMisconfigured(runtimeEnv)) {
    return NextResponse.json({ error: "员工入口配置不安全" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
  const publicOrigin = getStaffPublicOrigin(runtimeEnv) ?? "https://placeholder.invalid";
  const url = new URL(request.url);
  const code = url.searchParams.get("code") ?? "";
  const state = url.searchParams.get("state") ?? "";
  const nonce = readCookieValue(request.headers.get("cookie"), STAFF_NONCE_COOKIE_NAME) ?? "";
  const deny = (reason: string) => {
    const res = NextResponse.redirect(new URL(`/staff-login?error=${reason}`, publicOrigin), { status: 302 });
    res.headers.set("cache-control", "no-store");
    res.cookies.set(STAFF_NONCE_COOKIE_NAME, "", { httpOnly: true, secure: true, sameSite: "lax", path: "/", maxAge: 0 });
    return res;
  };
  if (!code || !state || !nonce) return deny("denied");
  try {
    const result = await createDjangoAccessControlService().request<{ sessionToken: string }>(
      { email: "staff-login@teruisi.internal", displayName: "Staff Login", role: "viewer", scope: null },
      {
        method: "POST",
        path: ACCESS_CONTROL_LOGIN_COMPLETE_PATH,
        service: "writer",
        payload: {
          code,
          state,
          nonce,
          sourceIp: request.headers.get(STAFF_IP_HEADER) ?? "",
          userAgent: request.headers.get("user-agent") ?? "",
        },
        staffAuth: true,
      },
    );
    const res = NextResponse.redirect(new URL("/", publicOrigin), { status: 302 });
    res.headers.set("cache-control", "no-store");
    res.cookies.set(STAFF_NONCE_COOKIE_NAME, "", { httpOnly: true, secure: true, sameSite: "lax", path: "/", maxAge: 0 });
    res.cookies.set(STAFF_SESSION_COOKIE_NAME, result.data.sessionToken, {
      httpOnly: true,
      secure: true,
      sameSite: "lax",
      path: "/",
      maxAge: 12 * 60 * 60,
    });
    return res;
  } catch (error) {
    if (error instanceof AccessControlServiceError && error.status >= 500) return deny("unavailable");
    return deny("denied");
  }
}
