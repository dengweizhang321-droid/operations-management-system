import { authorizationErrorResponse, requireAppPrincipal, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { analyzeCustomerServiceConversations } from "@/lib/customer-service/analysis";
import { resolveChatModel } from "@/lib/ai/assistant-service";
import {
  deriveCustomerServiceAutoAnalysisStatus,
  readCustomerServiceAutoAnalysisSettings,
  readLastCustomerServiceAutoAnalysisRun,
} from "@/lib/customer-service/auto-analysis-scheduled";
import { readCustomerServiceAutoAnalysisSwitch } from "@/lib/django/ai-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";

export async function GET() {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "客服 AI 分析");
    const autoAnalysis = await readCustomerServiceAutoAnalysisSettings();
    // The env hard override and the admin DB switch both gate the scheduled lane; a switch read
    // failure here is display-only (the scheduler itself treats it as OFF), so fall back to OFF.
    const switchState = autoAnalysis.enabled ? await readCustomerServiceAutoAnalysisSwitch().catch(() => null) : null;
    const configured = Boolean(await resolveChatModel(principal));
    const effectiveEnabled = autoAnalysis.enabled && switchState?.autoAnalysisEnabled === true;
    const effectiveBacklogEnabled = effectiveEnabled && autoAnalysis.backlogEnabled && switchState?.backlogEnabled === true;
    const lastRun = readLastCustomerServiceAutoAnalysisRun();
    const status = deriveCustomerServiceAutoAnalysisStatus({
      envEnabled: autoAnalysis.enabled,
      switchState,
      configured,
      lastRun,
      backlogEnabled: effectiveBacklogEnabled,
    });
    return Response.json(
      {
        configured,
        autoAnalysis: {
          enabled: effectiveEnabled,
          dailyLimit: autoAnalysis.dailyLimit,
          backlogEnabled: effectiveBacklogEnabled,
          backlogDailyLimit: autoAnalysis.backlogDailyLimit,
          backlogLockedByDefault: autoAnalysis.backlogLockedByDefault,
          windowHours: 72,
          skipped: status.skipped,
          skipReasonLabel: status.skipReasonLabel,
          lastRun,
        },
      },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (error) {
    const auth = authorizationErrorResponse(error); if (auth) return auth;
    return safeApiErrorResponse(error, "读取 AI 分析状态失败。", { headers: { "cache-control": "no-store" } });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "客服 AI 分析", "修改");
    const body = await request.json().catch(() => null) as { ids?: unknown } | null;
    const result = await analyzeCustomerServiceConversations(body?.ids, principal);
    const partial = result.incomplete > 0;
    return Response.json(
      { ok: !partial, ...result },
      { status: partial ? 207 : 200, headers: { "cache-control": "no-store" } },
    );
  } catch (error) {
    const auth = authorizationErrorResponse(error); if (auth) return auth;
    return safeApiErrorResponse(error, "AI 客服分析失败。", { headers: { "cache-control": "no-store" } });
  }
}
