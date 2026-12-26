import { env } from "cloudflare:workers";
import { NextResponse } from "next/server";
import {
  STAFF_IP_HEADER,
  STAFF_NONCE_COOKIE_NAME,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
} from "@/lib/auth/staff-entry";
import {
  ACCESS_CONTROL_LOGIN_START_PATH,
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
  try {
    const sourceIp = request.headers.get(STAFF_IP_HEADER) ?? "";
    const result = await createDjangoAccessControlService().request<{ authorizeUrl: string; nonce: string }>(
      { email: "staff-login@teruisi.internal", displayName: "Staff Login", role: "viewer", scope: null },
      {
        method: "POST",
        path: ACCESS_CONTROL_LOGIN_START_PATH,
        service: "writer",
        payload: { sourceIp },
        staffAuth: true,
      },
    );
    const response = NextResponse.redirect(result.data.authorizeUrl, { status: 302 });
    response.headers.set("cache-control", "no-store");
    response.cookies.set(STAFF_NONCE_COOKIE_NAME, result.data.nonce, {
      httpOnly: true,
      secure: true,
      sameSite: "lax",
      path: "/",
      maxAge: 300,
    });
    return response;
  } catch {
    return NextResponse.redirect(new URL("/staff-login?error=unavailable", "https://placeholder.invalid").pathname + "?error=unavailable", { status: 302 });
  }
}
