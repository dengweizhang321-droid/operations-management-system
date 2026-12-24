import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoFinanceService,
  FINANCE_DRIVE_INGEST_CONFIRM_PATH,
  FINANCE_DRIVE_INGEST_POLL_PATH,
  getFinanceBackendMode,
} from "@/lib/django/finance-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 12 * 1024 * 1024;

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "钉盘财报轮询与导入");
    await getFinanceBackendMode();

    const params = new URL(request.url).searchParams;
    const hasJsonContent = Boolean(request.headers.get("content-type")?.includes("application/json"));
    const contentLength = request.headers.get("content-length");
    const rawPayload: JsonRecord = (!hasJsonContent && (!contentLength || contentLength === "0"))
      ? {}
      : await readBoundedJsonObject(request, MAX_BODY_BYTES);

    const explicitAction = (params.get("action") ?? (typeof rawPayload.action === "string" ? rawPayload.action : "")).trim().toLowerCase();
    if (explicitAction && explicitAction !== "poll" && explicitAction !== "confirm") {
      throw new PublicApiError(400, "invalid_request", "action 仅支持 poll 或 confirm");
    }
    const isConfirm = explicitAction === "confirm" || (!explicitAction && "normalizedPayload" in rawPayload);
    const { action: _action, ...payload } = rawPayload;
    void _action;

    const result = await createDjangoFinanceService().request<JsonRecord>(
      principal,
      {
        method: "POST",
        path: isConfirm ? FINANCE_DRIVE_INGEST_CONFIRM_PATH : FINANCE_DRIVE_INGEST_POLL_PATH,
        service: "writer",
        payload,
      },
      { signal: request.signal },
    );
    const headers: Record<string, string> = { "cache-control": "no-store" };
    if (result.revision) headers["x-finance-data-revision"] = result.revision;
    if (result.replayed) headers["x-teruisi-write-replay"] = "1";
    return Response.json(result.data, { status: result.status, headers });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "钉盘财报轮询或确认导入失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
