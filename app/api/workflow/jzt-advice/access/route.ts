import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoWorkflowService, getWorkflowBackendMode, WORKFLOW_JZT_ADVICE_ACCESS_PATH } from "@/lib/django/workflow-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { workflowServiceResponse } from "@/lib/workflow/django-api";

/** 页面打开时先问能不能看、哪些店有数据；只看身份和配置。 */
export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    await getWorkflowBackendMode();
    return workflowServiceResponse(await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
      principal,
      { method: "GET", path: WORKFLOW_JZT_ADVICE_ACCESS_PATH, service: "reader" },
      { signal: request.signal },
    ));
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "推广建议读取失败。");
  }
}
