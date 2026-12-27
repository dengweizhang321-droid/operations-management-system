import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoWorkflowService, getWorkflowBackendMode, WORKFLOW_JZT_ADVICE_PATH } from "@/lib/django/workflow-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { workflowServiceResponse } from "@/lib/workflow/django-api";

/** 每周推广建议。成本权限由 Django 在读任何数据前判断；店铺账号不放行。 */
export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    await getWorkflowBackendMode();
    return workflowServiceResponse(await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
      principal,
      { method: "GET", path: WORKFLOW_JZT_ADVICE_PATH, service: "reader", rawQuery: new URL(request.url).searchParams.toString() },
      // 现算要读财报、库存和推广数据，最长约 55 秒。
      { signal: request.signal, timeoutMs: 60_000 },
    ));
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "推广建议读取失败。");
  }
}
