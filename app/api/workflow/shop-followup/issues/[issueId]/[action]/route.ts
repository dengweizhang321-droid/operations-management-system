import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoWorkflowService, getWorkflowBackendMode, WORKFLOW_SHOP_FOLLOWUP_PATH } from "@/lib/django/workflow-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { requireWorkflowJsonObject, workflowServiceResponse } from "@/lib/workflow/django-api";

type RouteContext = { params: Promise<{ issueId: string; action: string }> };
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const ACTIONS = new Set(["ignore", "resume", "feedback"]);

export async function POST(request: Request, context: RouteContext) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    await getWorkflowBackendMode();
    const { issueId, action } = await context.params;
    if (!UUID_RE.test(issueId) || !ACTIONS.has(action)) throw new PublicApiError(400, "invalid_request", "问题操作无效。");
    const payload = requireWorkflowJsonObject(await request.json().catch(() => null), "问题操作内容必须是 JSON 对象。");
    return workflowServiceResponse(await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
      principal,
      { method: "POST", path: `${WORKFLOW_SHOP_FOLLOWUP_PATH}/issues/${issueId.toLowerCase()}/${action}`, service: "writer", payload },
      { signal: request.signal },
    ));
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "保存问题操作失败。");
  }
}
