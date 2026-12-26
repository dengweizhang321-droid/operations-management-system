import { NextResponse } from "next/server";
import { requireAppPrincipal } from "@/lib/auth/authorization";
import { ACCESS_CONTROL_ACCESS_EVENTS_PATH, createDjangoAccessControlService } from "@/lib/django/access-control-service";
import { handleAccessControlError, positiveInteger } from "@/app/api/access-control/route-helpers";

export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    if (principal.scope !== null) {
      return NextResponse.json({ error: "仅允许数据范围不受限的管理员" }, { status: 403 });
    }
    const url = new URL(request.url);
    const query = new URLSearchParams({
      page: String(positiveInteger(url.searchParams.get("page"), 1, 10_000)),
      pageSize: String(positiveInteger(url.searchParams.get("pageSize"), 50, 100)),
    });
    const userEmail = url.searchParams.get("userEmail")?.trim();
    const eventType = url.searchParams.get("eventType")?.trim();
    if (userEmail) query.set("userEmail", userEmail);
    if (eventType) query.set("eventType", eventType);
    const result = await createDjangoAccessControlService().request(principal, {
      method: "GET",
      path: ACCESS_CONTROL_ACCESS_EVENTS_PATH,
      service: "reader",
      query,
    });
    return NextResponse.json(result.data, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    return handleAccessControlError(error, "读取登录与访问记录失败");
  }
}
