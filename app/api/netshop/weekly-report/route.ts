import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  NETSHOP_WEEKLY_REPORT_ARCHIVE_PATH,
} from "@/lib/django/netshop-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 256 * 1024;
const WRITE_ROLES = ["operator", "admin"] as const;

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "网店周会报表生成与归档");
    const hasJsonContent = Boolean(request.headers.get("content-type")?.includes("application/json"));
    const contentLength = request.headers.get("content-length");
    const payload: JsonRecord = (!hasJsonContent && (!contentLength || contentLength === "0"))
      ? {}
      : await readBoundedJsonObject(request, MAX_BODY_BYTES);

    const result = await createDjangoNetshopService().request<JsonRecord>(
      principal,
      { method: "POST", path: NETSHOP_WEEKLY_REPORT_ARCHIVE_PATH, service: "writer", payload },
      { signal: request.signal },
    );
    const headers: Record<string, string> = { "cache-control": "no-store" };
    if (result.revision) headers["x-netshop-data-revision"] = result.revision;
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "生成并归档网店周会报表失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
