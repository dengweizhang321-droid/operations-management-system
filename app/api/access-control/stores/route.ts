import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { listRegisteredStores } from "@/lib/auth/store-scope";
import { accessControlErrorResponse } from "../route-helpers";

export async function GET() {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "用户权限");
    return Response.json({ items: listRegisteredStores() }, { headers: { "cache-control": "no-store" } });
  } catch (error) {
    return accessControlErrorResponse(error, "店铺名单读取失败");
  }
}
