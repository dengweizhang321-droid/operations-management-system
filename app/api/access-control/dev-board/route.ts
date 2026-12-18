import { requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { DEV_BOARD_PATH, createDjangoAccessControlService } from "@/lib/django/access-control-service";
import { accessControlErrorResponse, boundedAccessQuery, readAccessControlJson, requireSameOriginWrite } from "../route-helpers";

async function handle(request: Request, write: boolean) {
  try {
    if (write) requireSameOriginWrite(request);
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "开发管理");
    const result = await createDjangoAccessControlService().request<Record<string, unknown>>(principal,
      write
        ? { method: "POST", path: DEV_BOARD_PATH, service: "writer", payload: await readAccessControlJson(request, 2048) }
        : { method: "GET", path: DEV_BOARD_PATH, service: "reader", query: boundedAccessQuery(request, ["q", "view", "state", "page", "plan"]) },
      { signal: request.signal });
    return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store" } });
  } catch (error) {
    return accessControlErrorResponse(error, "开发看板暂时不可用");
  }
}

export const GET = (request: Request) => handle(request, false);
export const POST = (request: Request) => handle(request, true);
