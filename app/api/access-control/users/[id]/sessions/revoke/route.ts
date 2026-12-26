import { NextResponse } from "next/server";
import { requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoAccessControlService } from "@/lib/django/access-control-service";
import { handleAccessControlError, requireSameOriginWrite } from "@/app/api/access-control/route-helpers";

export const dynamic = "force-dynamic";

export async function POST(request: Request, context: { params: Promise<{ id: string }> }) {
  try {
    requireSameOriginWrite(request);
    const principal = await requireAppPrincipal(["admin"]);
    if (principal.scope !== null) {
      return NextResponse.json({ error: "仅允许数据范围不受限的管理员" }, { status: 403 });
    }
    const { id } = await context.params;
    const email = decodeURIComponent(id).trim().toLowerCase();
    const result = await createDjangoAccessControlService().request(principal, {
      method: "POST",
      path: `/api/access-control/users/${encodeURIComponent(email)}/sessions/revoke`,
      service: "writer",
      payload: {},
    });
    return NextResponse.json(result.data, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    return handleAccessControlError(error, "全部踢下线失败");
  }
}
