import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import {
  createDjangoWorkflowService,
  getWorkflowBackendMode,
  WORKFLOW_AUTOIMPORT_CLAIM_PATH,
  WORKFLOW_AUTOIMPORT_HEARTBEAT_PATH,
  WORKFLOW_AUTOIMPORT_REPORT_PATH,
  WORKFLOW_AUTOIMPORT_REQUEUE_PATH,
} from "@/lib/django/workflow-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { requireWorkflowJsonObject, workflowServiceResponse } from "@/lib/workflow/django-api";

/**
 * Plan B (docs/jd-logistics-task-queue-20261203/方案.md §7) task-queue actions.
 * action is a fixed whitelist, never forwarded verbatim as a path segment.
 *
 * Authorization note: this route uses the same requireAppPrincipal() gate as
 * every other /api/workflow/* write route (operator-or-above; admin-only for
 * requeue). The brief that produced this file asked for "helper 调用时走本机
 * 直连身份（参考 app/api/inventory/jd-logistics/route.ts 怎么允许 helper 的
 * 本机调用）" -- but that reference route does not actually grant helper any
 * special path: it calls the same requireAppPrincipal() with no loopback or
 * service-account bypass, and `decideLocalDirectAccess` (lib/auth/local-
 * direct-access.ts) only ever returns "allowed" when TERUISI_RUNTIME_ENV is
 * literally "development", which production must not set. So there is
 * currently no reviewed, production-safe way for a background helper process
 * to carry a real AppPrincipal through this gate, and this file does not
 * invent one on its own authority -- doing so would be a new security
 * decision (loosening requireAppPrincipal's fail-closed boundary), which is
 * exactly the kind of change docs/规范/安全与AI工具.md reserves for explicit
 * user approval, not something an implementing agent should decide alone.
 * See this unit's report for the question this leaves open for the user.
 */

const ACTIONS = {
  claim: WORKFLOW_AUTOIMPORT_CLAIM_PATH,
  heartbeat: WORKFLOW_AUTOIMPORT_HEARTBEAT_PATH,
  report: WORKFLOW_AUTOIMPORT_REPORT_PATH,
  requeue: WORKFLOW_AUTOIMPORT_REQUEUE_PATH,
} as const;
type Action = keyof typeof ACTIONS;

const REQUEUE_ONLY_ROLES = ["admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

type RouteContext = { params: Promise<{ action: string }> };

function resolvePath(action: string): string {
  if (!Object.hasOwn(ACTIONS, action)) {
    throw new PublicApiError(404, "not_found", "未知的自动导入任务动作。");
  }
  return ACTIONS[action as Action];
}

export async function POST(request: Request, context: RouteContext) {
  try {
    const { action } = await context.params;
    const path = resolvePath(action);
    const principal = await requireAppPrincipal(action === "requeue" ? REQUEUE_ONLY_ROLES : WRITE_ROLES);
    await getWorkflowBackendMode();
    const payload = requireWorkflowJsonObject(await request.json().catch(() => null), "自动导入请求必须是有效的 JSON 对象。");
    return workflowServiceResponse(
      await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
        principal,
        { method: "POST", path, service: "writer", payload },
        { signal: request.signal },
      ),
    );
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "自动导入请求失败。");
  }
}
