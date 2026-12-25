import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoWorkflowService, getWorkflowBackendMode, WORKFLOW_SHOP_FOLLOWUP_PATH } from "@/lib/django/workflow-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { workflowServiceResponse } from "@/lib/workflow/django-api";

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    await getWorkflowBackendMode();
    return workflowServiceResponse(await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
      principal,
      { method: "GET", path: WORKFLOW_SHOP_FOLLOWUP_PATH, service: "reader", rawQuery: new URL(request.url).searchParams.toString() },
      { signal: request.signal },
    ));
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取问题跟进失败。");
  }
}
