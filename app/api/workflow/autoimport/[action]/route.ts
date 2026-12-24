import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  createDjangoWorkflowService,
  DjangoWorkflowServiceResponseError,
  getWorkflowBackendMode,
  WORKFLOW_AUTOIMPORT_CLAIM_PATH,
  WORKFLOW_AUTOIMPORT_HEARTBEAT_PATH,
  WORKFLOW_AUTOIMPORT_PAUSE_TRIAL_TODAY_PATH,
  WORKFLOW_AUTOIMPORT_REPORT_PATH,
  WORKFLOW_AUTOIMPORT_REQUEUE_PATH,
  WORKFLOW_AUTOIMPORT_RESUME_TRIAL_TODAY_PATH,
  WORKFLOW_AUTOIMPORT_TRIAL_STATE_PATH,
} from "@/lib/django/workflow-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { requireWorkflowJsonObject, workflowServiceResponse } from "@/lib/workflow/django-api";

/**
 * Plan B (docs/jd-logistics-task-queue-20261203/方案.md §7) task-queue actions.
 * action is a fixed whitelist, never forwarded verbatim as a path segment.
 *
 * Authorization note: this route uses the same requireAppPrincipal() gate as
 * every other /api/workflow/* write route (operator-or-above; admin-only for
 * requeue). It grants helper no bespoke bypass of its own -- the helper
 * reaches this gate the same way any other same-machine caller does: through
 * `decideLocalDirectAccess`'s existing "local direct access" branch
 * (lib/auth/local-direct-access.ts). On this host's resident Worker, that
 * branch is actually "allowed": the request's Host header is the loopback
 * address helper always calls (OPERATIONS_SYSTEM_URL=http://localhost:3000),
 * and the running service's own runtime bindings already carry
 * TERUISI_LOCAL_DIRECT_ACCESS=true with TERUISI_RUNTIME_ENV=development (plus
 * the local-build stamp) -- confirmed by directly probing the resident
 * service, not merely read off its launcher scripts. That is the single-
 * machine deployment shape this whole stack runs in (one Django + one Next/
 * Worker + one helper, all on the same host; there is no separate "production"
 * host for this app), so "development" here names the real always-on runtime
 * identity, not a build mode that must never reach production.
 */

const ACTIONS = {
  claim: WORKFLOW_AUTOIMPORT_CLAIM_PATH,
  heartbeat: WORKFLOW_AUTOIMPORT_HEARTBEAT_PATH,
  report: WORKFLOW_AUTOIMPORT_REPORT_PATH,
  requeue: WORKFLOW_AUTOIMPORT_REQUEUE_PATH,
  "pause-trial-today": WORKFLOW_AUTOIMPORT_PAUSE_TRIAL_TODAY_PATH,
  "resume-trial-today": WORKFLOW_AUTOIMPORT_RESUME_TRIAL_TODAY_PATH,
} as const;
type Action = keyof typeof ACTIONS;

const REQUEUE_ONLY_ROLES = ["admin"] as const;
const READ_ROLES = ["viewer", "analyst", "operator", "admin"] as const;
const WRITE_ROLES = ["operator", "admin"] as const;

type RouteContext = { params: Promise<{ action: string }> };

function resolvePath(action: string): string {
  if (!Object.hasOwn(ACTIONS, action)) {
    throw new PublicApiError(404, "not_found", "未知的自动导入任务动作。");
  }
  return ACTIONS[action as Action];
}

export async function GET(request: Request, context: RouteContext) {
  try {
    const { action } = await context.params;
    if (action !== "trial-state") {
      throw new PublicApiError(404, "not_found", "未知的自动导入只读接口。");
    }
    if (new URL(request.url).search) {
      return Response.json({ error: "此接口不接受查询参数。" }, { status: 400, headers: { "cache-control": "no-store" } });
    }
    const principal = await requireAppPrincipal(READ_ROLES);
    requireUnrestrictedDataScope(principal, "自动导入试用规则状态");
    await getWorkflowBackendMode();
    return workflowServiceResponse(
      await createDjangoWorkflowService().requestJson<Record<string, unknown>>(
        principal,
        { method: "GET", path: WORKFLOW_AUTOIMPORT_TRIAL_STATE_PATH, service: "reader" },
        { signal: request.signal },
      ),
    );
  } catch (error) {
    const authorizationResponse = authorizationErrorResponse(error);
    if (authorizationResponse) return authorizationResponse;
    return safeApiErrorResponse(error, "读取自动导入试用规则状态失败。");
  }
}

export async function POST(request: Request, context: RouteContext) {
  try {
    const { action } = await context.params;
    const path = resolvePath(action);
    const principal = await requireAppPrincipal(action === "requeue" ? REQUEUE_ONLY_ROLES : WRITE_ROLES);
    requireUnrestrictedDataScope(principal, "自动导入任务操作");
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
    const authorizationResponse = authorizationErrorResponse(error);
    if (authorizationResponse) return authorizationResponse;
    const safeResponse = safeApiErrorResponse(error, "自动导入请求失败。");
    // 建议修3 / 阻断1 (任务指令): safeApiErrorResponse's public `code` field is
    // a fixed normalized vocabulary (PublicApiErrorCode) shared by every
    // /api/* route -- 409 always normalizes to "conflict" and 503 always
    // normalizes to "service_unavailable" there, regardless of which Django
    // WorkflowApiError code actually produced the response. Two callers need
    // the real upstream code to tell cases apart that share one normalized
    // HTTP status: the helper's own 409 handling must only ever abandon-and-
    // stop on the specific `attempt_not_current` case (every other 409 is an
    // ordinary reportable failure, not a silent abort), and the helper's
    // poller must recognize the specific `autoimport_not_provisioned` 503
    // (database roles not yet granted -- see 授权下发步骤.md) to log it only
    // on first occurrence and on recovery, not every 10-second poll. Threading
    // Django's own error code through as a *new, additive* field (never
    // overwriting the existing `error`/`code` shape every other caller of
    // this response already relies on) is the smallest way to make that
    // distinction observable without touching the shared, non-additive
    // PublicApiErrorCode vocabulary itself.
    if (error instanceof DjangoWorkflowServiceResponseError) {
      const body = await safeResponse.clone().json().catch(() => null) as Record<string, unknown> | null;
      if (body) {
        return Response.json({ ...body, upstreamCode: error.upstreamCode }, {
          status: safeResponse.status, headers: safeResponse.headers,
        });
      }
    }
    return safeResponse;
  }
}
