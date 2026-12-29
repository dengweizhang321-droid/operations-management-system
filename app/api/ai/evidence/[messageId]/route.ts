import { requireAppPrincipal } from "@/lib/auth/authorization";
import { requestDjangoAi } from "@/lib/django/ai-service";
import { isCostSensitiveColumnName } from "@/lib/ai/handoff-builder";
import type { AiEvidenceItem, AiMessageEvidenceResponse } from "@/lib/ai/model-generation";
import {
  aiJsonResponse,
  aiRouteErrorResponse,
  requireAiId,
} from "@/app/api/ai/route-helpers";
import { PublicApiError } from "@/lib/http/api-error";

const EVIDENCE_ID_RE = /^#?[Ee][1-9]\d{0,2}$/;

function redactCostInWorker(response: AiMessageEvidenceResponse): AiMessageEvidenceResponse {
  const safeItems: AiEvidenceItem[] = (Array.isArray(response.items) ? response.items : []).map((item) => {
    const safeMetrics = (Array.isArray(item.metrics) ? item.metrics : []).filter(
      (metric) =>
        !metric.isCostSensitive
        && !isCostSensitiveColumnName((metric as { key?: string }).key || "")
        && !isCostSensitiveColumnName(metric.label || "")
        && !isCostSensitiveColumnName(metric.numeratorLabel || "")
        && !isCostSensitiveColumnName(metric.denominatorLabel || ""),
    );
    const safeColumns = (Array.isArray(item.columns) ? item.columns : []).filter(
      (col) => !isCostSensitiveColumnName(col),
    );
    const safeRows = (Array.isArray(item.sampleRows) ? item.sampleRows : []).map((row) => {
      const next: Record<string, string | number | null> = {};
      for (const [k, v] of Object.entries(row)) {
        if (!isCostSensitiveColumnName(k)) next[k] = v;
      }
      return next;
    });
    const safeFilters: Record<string, string> = {};
    for (const [k, v] of Object.entries(item.filtersApplied ?? {})) {
      if (!isCostSensitiveColumnName(k)) safeFilters[k] = v;
    }
    return {
      ...item,
      metrics: safeMetrics,
      columns: safeColumns,
      sampleRows: safeRows,
      filtersApplied: safeFilters,
      costRedacted: true,
    };
  });

  return {
    ...response,
    canViewCost: false,
    costRedacted: true,
    redactionNotice:
      response.redactionNotice
      || "当前账号无成本查看权限，已自动隐藏并拦截成本、毛利额及毛利率相关列。",
    items: safeItems,
  };
}

export async function GET(
  request: Request,
  context: { params: Promise<{ messageId: string }> },
) {
  try {
    const principal = await requireAppPrincipal();
    const { messageId: rawMessageId } = await context.params;
    const messageId = requireAiId(rawMessageId, "messageId");

    const url = new URL(request.url);
    const params = url.searchParams;
    for (const key of params.keys()) {
      if (params.getAll(key).length > 1) {
        throw new PublicApiError(400, "invalid_request", `查询参数 ${key} 不能重复。`);
      }
    }

    const query = new URLSearchParams();
    const rawEvidenceId = params.get("evidenceId");
    if (rawEvidenceId !== null && rawEvidenceId !== "") {
      const trimmed = rawEvidenceId.trim();
      if (!EVIDENCE_ID_RE.test(trimmed)) {
        throw new PublicApiError(400, "invalid_request", "evidenceId 必须为 #E1 / E1 格式。");
      }
      query.set("evidenceId", trimmed);
    }

    // Explicit double-defense: forward live canViewCost=0 whenever principal lacks cost permission.
    const canViewCost = principal.canViewCost !== false;
    if (!canViewCost) {
      query.set("canViewCost", "0");
    }

    const result = await requestDjangoAi<AiMessageEvidenceResponse>(
      principal,
      {
        path: `/api/ai/evidence/${encodeURIComponent(messageId)}`,
        method: "GET",
        query,
        service: "reader",
      },
      { signal: request.signal },
    );

    const payload =
      !canViewCost || result.data.canViewCost === false || result.data.costRedacted
        ? redactCostInWorker(result.data)
        : result.data;

    return aiJsonResponse(payload, {
      status: result.status,
      headers: { "x-ai-revision": result.revision },
    });
  } catch (error) {
    return aiRouteErrorResponse(error, "原始依据读取暂时不可用");
  }
}
