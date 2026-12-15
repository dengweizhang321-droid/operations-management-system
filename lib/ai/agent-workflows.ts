import type { AppPrincipal } from "@/lib/auth/authorization";
import { requestDjangoAi } from "@/lib/django/ai-service";
const list = async (
  path: string,
  params: { page: number; pageSize: number },
  principal: AppPrincipal,
  options: { signal?: AbortSignal } = {},
) =>
  (await requestDjangoAi<Record<string, unknown>>(
    principal,
    { path, query: new URLSearchParams({ page: String(params.page), pageSize: String(params.pageSize) }) },
    { signal: options.signal },
  )).data;
export const listAiAgentJobs = (
  params: { page: number; pageSize: number },
  principal: AppPrincipal,
  options: { signal?: AbortSignal } = {},
) => list("/api/ai/agent-jobs", params, principal, options);
export const listAiWorkflowRuns = (
  params: { page: number; pageSize: number },
  principal: AppPrincipal,
  options: { signal?: AbortSignal } = {},
) => list("/api/ai/workflow-runs", params, principal, options);
