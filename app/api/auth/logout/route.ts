import { env } from "cloudflare:workers";
import { NextResponse } from "next/server";
import {
  STAFF_IP_HEADER,
  STAFF_SESSION_COOKIE_NAME,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  readCookieValue,
} from "@/lib/auth/staff-entry";
import {
  ACCESS_CONTROL_SESSION_REVOKE_PATH,
  createDjangoAccessControlService,
} from "@/lib/django/access-control-service";

export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const runtimeEnv = env as Record<string, unknown>;
  if (!isStaffEntryMode(runtimeEnv)) {
    return NextResponse.json({ error: "仅在员工入口模式下可用" }, { status: 404, headers: { "cache-control": "no-store" } });
  }
  if (isStaffEntryMisconfigured(runtimeEnv)) {
    return NextResponse.json({ error: "员工入口配置不安全" }, { status: 503, headers: { "cache-control": "no-store" } });
  }
  const token = readCookieValue(request.headers.get("cookie"), STAFF_SESSION_COOKIE_NAME);
  if (token) {
    try {
      await createDjangoAccessControlService().request(
        { email: "staff-session@teruisi.internal", displayName: "Staff Session", role: "viewer", scope: null },
        {
          method: "POST",
          path: ACCESS_CONTROL_SESSION_REVOKE_PATH,
          service: "writer",
          payload: { token, sourceIp: request.headers.get(STAFF_IP_HEADER) ?? "" },
          staffAuth: true,
        },
      );
    } catch {
      // Always clear cookie even if upstream revocation is temporarily unavailable.
    }
  }
  const res = NextResponse.json({ ok: true }, { headers: { "cache-control": "no-store" } });
  res.cookies.set(STAFF_SESSION_COOKIE_NAME, "", {
    httpOnly: true,
    secure: true,
    sameSite: "lax",
    path: "/",
    maxAge: 0,
  });
  return res;
}
