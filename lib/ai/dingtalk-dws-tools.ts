import { requestDjangoAi } from "@/lib/django/ai-service";
import { PublicApiError } from "@/lib/http/api-error";
import {
  RegistryToolError,
  validateToolArguments,
  type AiToolExecutionContext,
  type JsonSchema,
} from "./tool-registry-contract";

export const QUERY_DINGTALK_WORKSPACE_TOOL_NAME = "query_dingtalk_workspace";
export const PREPARE_DINGTALK_ACTION_DRAFT_TOOL_NAME = "prepare_dingtalk_action_draft";
export const DINGTALK_DWS_TIMEOUT_MS = 28_000;
export const DINGTALK_DWS_MAX_CHARACTERS = 38_000;

export const queryDingtalkWorkspaceInputSchema = {
  type: "object",
  properties: {
    command: {
      type: "string",
      enum: ["doc.recent", "doc.search", "doc.read", "calendar.list", "todo.list", "minutes.read"],
      description:
        "只读操作类型：doc.recent=最近访问/编辑文档列表；doc.search=按标题关键词搜索在线文档；doc.read=按 nodeId/URL 或精确标题读取文档内容；calendar.list=查询日程；todo.list=查询待办；minutes.read=读取 AI 听记。",
    },
    query: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "搜索关键词（用于 doc.search、todo.list 关键词搜索，或 doc.read 未传 nodeId 时的精确文档标题）。",
    },
    nodeId: {
      type: "string",
      minLength: 1,
      maxLength: 500,
      description: "钉钉文档 nodeId 或 alidocs 完整 URL（用于 doc.read，优先于 query）。",
    },
    scope: {
      type: "string",
      enum: ["full", "outline", "keyword"],
      description: "doc.read 读取范围：full=全文（默认），outline=章节大纲，keyword=按 keyword 搜索片段。",
    },
    keyword: {
      type: "string",
      minLength: 1,
      maxLength: 120,
      description: "doc.read 当 scope=keyword 时的正文检索词。",
    },
    operateType: {
      type: "string",
      enum: ["0", "1"],
      description: "doc.recent 类型：0=最近访问（默认），1=最近编辑。",
    },
    preset: {
      type: "string",
      enum: ["today", "week", "custom"],
      description: "calendar.list 时间快捷预设：today=今天日程，week=本周日程，custom=按 start/end 查询。",
    },
    start: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "calendar.list 开始时间（ISO-8601 带时区，如 2026-12-18T00:00:00+08:00）。",
    },
    end: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "calendar.list 结束时间（ISO-8601 带时区，晚于 start）。",
    },
    status: {
      type: "string",
      enum: ["false", "true"],
      description: "todo.list 状态过滤：false=未完成（常用于查当前待办），true=已完成。",
    },
    minuteId: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "minutes.read 的 AI 听记 ID。",
    },
    limit: {
      type: "integer",
      minimum: 1,
      maximum: 50,
      default: 15,
      description: "返回条数上限（默认 15）。",
    },
  },
  required: ["command"],
  additionalProperties: false,
} satisfies JsonSchema;

export const prepareDingtalkActionDraftInputSchema = {
  type: "object",
  properties: {
    actionKind: {
      type: "string",
      enum: [
        "dingtalk_calendar_draft",
        "dingtalk_todo_draft",
        "dingtalk_doc_draft",
        "dingtalk_reminder_draft",
      ],
      description:
        "待确认草稿类型：dingtalk_calendar_draft=新建钉钉日程/会议；dingtalk_todo_draft=新建钉钉待办；dingtalk_doc_draft=新建钉钉在线文档；dingtalk_reminder_draft=新建钉钉提醒。",
    },
    title: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "日程主题、待办标题或在线文档名称（必填）。",
    },
    summary: {
      type: "string",
      maxLength: 600,
      description: "展示在确认卡片上的人工核对摘要（如起止时间、截止时间、指派对象或文档用途）。",
    },
    start: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "新建日程必填：开始时间（ISO-8601 带东八区时区，如 2026-12-18T15:00:00+08:00）。",
    },
    end: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "新建日程必填：结束时间（ISO-8601 带东八区时区，如 2026-12-18T16:00:00+08:00）。",
    },
    location: {
      type: "string",
      maxLength: 200,
      description: "新建日程可选：地点说明。",
    },
    with: {
      type: "string",
      maxLength: 300,
      description: "新建日程可选：参会人姓名（多人用英文逗号分隔，不填则仅创建本人日程）。",
    },
    dueAt: {
      type: "string",
      minLength: 10,
      maxLength: 64,
      description: "新建待办或提醒可选：截止时间（ISO-8601 带时区，如 2026-12-18T18:00:00+08:00）。",
    },
    assignTo: {
      type: "string",
      maxLength: 100,
      description: "新建待办可选：指派给某位同事的姓名；省略则默认创建给当前本人。",
    },
    description: {
      type: "string",
      maxLength: 2000,
      description: "日程详细描述或待办补充说明。",
    },
    content: {
      type: "string",
      maxLength: 15000,
      description: "新建钉钉在线文档（dingtalk_doc_draft）的 Markdown 正文内容。",
    },
    message: {
      type: "string",
      maxLength: 800,
      description: "新建钉钉提醒（dingtalk_reminder_draft）的提醒内容。",
    },
  },
  required: ["actionKind", "title"],
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "钉钉工作区工具调用已取消");
}

function mapDwsError(error: unknown, fallback: string): never {
  if (error instanceof RegistryToolError) throw error;
  if (error instanceof PublicApiError) {
    if (error.status === 403) throw new RegistryToolError("forbidden", error.message || "当前账号无权调用钉钉工作区工具");
    if (error.status === 400 || error.status === 422) throw new RegistryToolError("invalid_arguments", error.message || fallback);
    if (error.status === 409) throw new RegistryToolError("version_conflict", error.message || "草稿状态冲突");
    throw new RegistryToolError("service_unavailable", error.message || fallback);
  }
  throw new RegistryToolError("service_unavailable", fallback);
}

function compactPayload(value: Record<string, unknown>, maxChars = 34_000): Record<string, unknown> {
  const serialized = JSON.stringify(value);
  if (serialized.length <= maxChars) return value;
  return {
    ok: value.ok ?? true,
    command: value.command,
    truncated: true,
    totalCharacters: serialized.length,
    preview: serialized.slice(0, maxChars - 400),
    hint: "文档内容较长已按安全上限截断，可改用 scope='outline' 查看章节大纲或 scope='keyword' 精准检索段落。",
  };
}

export async function queryDingtalkWorkspaceForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  validateToolArguments(args, queryDingtalkWorkspaceInputSchema);
  const command = String(args.command);
  if (command === "doc.read" && !args.nodeId && !args.query) {
    throw new RegistryToolError("invalid_arguments", "doc.read 必须提供 nodeId（文档 ID/URL）或 query（文档标题）");
  }
  if (command === "minutes.read" && !args.minuteId) {
    throw new RegistryToolError("invalid_arguments", "minutes.read 必须提供 minuteId");
  }
  const params: Record<string, unknown> = {};
  for (const key of ["query", "nodeId", "scope", "keyword", "operateType", "preset", "start", "end", "status", "minuteId", "limit"] as const) {
    if (args[key] !== undefined) params[key] = args[key];
  }
  const query = new URLSearchParams({
    action: "dws_readonly",
    command,
    params: JSON.stringify(params),
  });
  try {
    const res = await requestDjangoAi<Record<string, unknown>>(
      context.principal,
      { path: "/api/ai/action-drafts", method: "GET", query, service: "reader" },
      { signal: context.signal, requestId: `dws-ro-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    return compactPayload(res.data);
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "钉钉工作区只读查询失败，请确认本机 DWS 桥与钉钉 CLI 登录状态");
  }
}

export async function prepareDingtalkActionDraftForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  validateToolArguments(args, prepareDingtalkActionDraftInputSchema);
  const actionKind = String(args.actionKind);
  const title = String(args.title).trim();
  if (actionKind === "dingtalk_calendar_draft" && (!args.start || !args.end)) {
    throw new RegistryToolError("invalid_arguments", "新建钉钉日程草稿（dingtalk_calendar_draft）必须提供带时区的 start 和 end（如 2026-12-18T15:00:00+08:00）");
  }
  const payload: Record<string, unknown> = { title };
  for (const key of ["start", "end", "location", "with", "dueAt", "assignTo", "description", "content", "message"] as const) {
    if (typeof args[key] === "string" && args[key].trim()) {
      payload[key] = args[key].trim();
    }
  }
  const autoSummary =
    typeof args.summary === "string" && args.summary.trim()
      ? args.summary.trim()
      : actionKind === "dingtalk_calendar_draft"
        ? `日程时间：${String(args.start)} 至 ${String(args.end)}${args.with ? ` · 参会人：${String(args.with)}` : ""}${args.location ? ` · 地点：${String(args.location)}` : ""}`
        : actionKind === "dingtalk_todo_draft"
          ? `${args.assignTo ? `指派给：${String(args.assignTo)}` : "个人待办"}${args.dueAt ? ` · 截止：${String(args.dueAt)}` : ""}${args.description ? ` · ${String(args.description).slice(0, 120)}` : ""}`
          : actionKind === "dingtalk_doc_draft"
            ? `新建钉钉在线文档（正文长度 ${typeof args.content === "string" ? args.content.length : 0} 字）`
            : `提醒内容：${typeof args.message === "string" ? args.message : title}`;

  try {
    const res = await requestDjangoAi<{ item: Record<string, unknown> }>(
      context.principal,
      {
        path: "/api/ai/action-drafts",
        method: "POST",
        service: "writer",
        payload: {
          action: "create",
          actionKind,
          title,
          summary: autoSummary,
          payload,
        },
      },
      { signal: context.signal, requestId: `dws-draft-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    return {
      status: "pending_user_confirmation",
      executedExternally: false,
      draft: res.data.item,
      instructionForAssistant:
        "已成功生成待确认卡片（尚未向钉钉写入）。请明确告知用户：确认卡片已显示在当前对话界面上方，核对时间/标题无误后点击【确认执行】即可正式写入钉钉。",
    };
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "生成钉钉待确认草稿失败");
  }
}
