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
export const GENERATE_BUSINESS_FILE_TOOL_NAME = "generate_business_file";
export const GET_SYSTEM_AUTOIMPORT_STATUS_TOOL_NAME = "get_system_autoimport_status";
export const GET_DAILY_WORK_TRACES_TOOL_NAME = "get_daily_work_traces";

export const DINGTALK_DWS_TIMEOUT_MS = 30_000;
export const DINGTALK_DWS_MAX_CHARACTERS = 38_000;

export const queryDingtalkWorkspaceInputSchema = {
  type: "object",
  properties: {
    command: {
      type: "string",
      enum: [
        // Docs / Drive / Sheets / AITable / Wiki
        "doc.recent",
        "doc.search",
        "drive.search",
        "drive.list",
        "doc.read",
        "wiki.list",
        // Chat / Group history (read-only)
        "chat.recent",
        "chat.messages",
        "chat.search",
        "chat.at_me",
        "chat.unread",
        // Calendar / Todo / Minutes
        "calendar.list",
        "calendar.free_slots",
        "calendar.conflicts",
        "todo.list",
        "minutes.latest",
        "minutes.search",
        "minutes.read",
        // OA & Work Reports
        "oa.list",
        "oa.detail",
        "report.list",
        "report.latest",
        // Mail & Contacts
        "mail.list",
        "mail.search",
        "mail.read",
        "contact.search_person",
        "contact.dept_members",
        "contact.by_mobile",
      ],
      description:
        "钉钉全工作区只读命令：文档/云盘/表格/AI表格/知识库（doc.recent/doc.search/drive.search/drive.list/doc.read/wiki.list，doc.read 支持 adoc/axls/able/xlsx/xls/docx/pdf/csv/md）；群聊只读（chat.recent/chat.messages/chat.search/chat.at_me/chat.unread）；日程待办听记（calendar.list/calendar.free_slots/calendar.conflicts/todo.list/minutes.latest/minutes.search/minutes.read）；OA审批与工作日志（oa.list/oa.detail/report.list/report.latest）；钉钉邮箱与通讯录（mail.list/mail.search/mail.read/contact.search_person/contact.dept_members/contact.by_mobile）。",
    },
    query: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "搜索关键词（用于 doc.search/drive.search/chat.search/todo.list/minutes.search/mail.search/contact.search_person，或 doc.read 精确标题）。",
    },
    nodeId: {
      type: "string",
      minLength: 1,
      maxLength: 500,
      description: "钉钉文档/云盘节点 ID 或 alidocs 完整 URL（用于 doc.read 或 drive.list）。",
    },
    folderId: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "drive.list 指定目录节点 ID。",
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
    cid: {
      type: "string",
      minLength: 1,
      maxLength: 256,
      description: "chat.messages 的会话/群 cid。",
    },
    groupName: {
      type: "string",
      minLength: 1,
      maxLength: 120,
      description: "chat.messages 可选按群名查询。",
    },
    days: {
      type: "integer",
      minimum: 1,
      maximum: 30,
      description: "chat.at_me 回溯天数（1~30 天，默认 7）。",
    },
    preset: {
      type: "string",
      enum: ["today", "week", "custom"],
      description: "calendar.list 时间快捷预设：today=今天，week=本周，custom=按 start/end。",
    },
    date: {
      type: "string",
      minLength: 8,
      maxLength: 32,
      description: "calendar.free_slots 目标日期（YYYY-MM-DD）。",
    },
    duration: {
      type: "integer",
      minimum: 15,
      maximum: 480,
      description: "calendar.free_slots 会议时长（分钟，默认 30）。",
    },
    users: {
      type: "string",
      minLength: 1,
      maxLength: 300,
      description: "calendar.free_slots 参会人（逗号分隔姓名或 userId）。",
    },
    start: {
      type: "string",
      minLength: 8,
      maxLength: 64,
      description: "开始时间（ISO-8601 带时区，或用于 oa.list/report.list）。",
    },
    end: {
      type: "string",
      minLength: 8,
      maxLength: 64,
      description: "结束时间（ISO-8601 带时区）。",
    },
    status: {
      type: "string",
      enum: ["false", "true"],
      description: "todo.list 状态过滤：false=未完成，true=已完成。",
    },
    minuteId: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "minutes.read 的 AI 听记 ID。",
    },
    box: {
      type: "string",
      enum: ["pending", "submitted", "cc", "executed", "inbox", "outbox", "recent", "unread"],
      description: "oa.list（pending/submitted/cc/executed）、report.list（inbox/outbox）、mail.list（recent/unread）列表类型。",
    },
    instanceId: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "oa.detail 的审批实例 ID。",
    },
    messageId: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "mail.read 的邮件 ID。",
    },
    deptId: {
      type: "string",
      minLength: 1,
      maxLength: 64,
      description: "contact.dept_members 的部门 ID（默认 1 为根部门）。",
    },
    mobile: {
      type: "string",
      minLength: 6,
      maxLength: 32,
      description: "contact.by_mobile 的完整手机号。",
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
        "dingtalk_calendar_reschedule_draft",
        "dingtalk_calendar_cancel_draft",
        "dingtalk_todo_draft",
        "dingtalk_todo_complete_draft",
        "dingtalk_doc_draft",
        "dingtalk_sheet_draft",
        "dingtalk_aitable_upsert_draft",
        "dingtalk_reminder_draft",
        "dingtalk_bot_notify_draft",
        "dingtalk_oa_approve_draft",
        "dingtalk_oa_reject_draft",
        "dingtalk_mail_draft",
        "system_autoimport_trigger_draft",
        "system_space_image_draft",
        "system_knowledge_ingest_draft",
        "system_config_update_draft",
      ],
      description:
        "受控待确认写操作类型：钉钉日程（新建/改期/取消）、待办（新建/标记完成）、文档/在线表格/AI表格写入、提醒、以「志高助手」机器人身份主动通知同事或授权群（dingtalk_bot_notify_draft）、OA审批同意/拒绝、发邮件，以及系统动作（重新排队5791自动导入、AI空间生图、产品知识库入库、系统配置/开关变更）。严禁发个人身份聊天消息。",
    },
    title: {
      type: "string",
      minLength: 1,
      maxLength: 200,
      description: "确认卡片标题（必填）。",
    },
    summary: {
      type: "string",
      maxLength: 600,
      description: "人工核对摘要（如目标对象、起止时间、审批意见或系统变更内容）。",
    },
    payload: {
      type: "object",
      description: "可选的结构化载荷对象（适合 sheet/aitable/system_* 等复杂草稿，与下方扁平字段自动合并）。",
    },
    start: { type: "string", minLength: 10, maxLength: 64, description: "日程开始时间（ISO-8601 带东八区时区）。" },
    end: { type: "string", minLength: 10, maxLength: 64, description: "日程结束时间（ISO-8601 带东八区时区）。" },
    eventId: { type: "string", minLength: 1, maxLength: 200, description: "改期/取消日程的 eventId。" },
    taskId: { type: "string", minLength: 1, maxLength: 200, description: "完成待办或 OA 审批的 taskId。" },
    instanceId: { type: "string", minLength: 1, maxLength: 200, description: "OA 审批实例 instanceId。" },
    remark: { type: "string", maxLength: 500, description: "OA 审批意见备注。" },
    location: { type: "string", maxLength: 200, description: "日程地点。" },
    with: { type: "string", maxLength: 300, description: "参会人姓名（逗号分隔）。" },
    dueAt: { type: "string", minLength: 10, maxLength: 64, description: "待办/提醒截止时间（ISO-8601）。" },
    assignTo: { type: "string", maxLength: 100, description: "待办指派同事姓名。" },
    description: { type: "string", maxLength: 2000, description: "日程或待办描述。" },
    content: { type: "string", maxLength: 30000, description: "文档/邮件/机器人通知/知识库正文内容。" },
    message: { type: "string", maxLength: 800, description: "提醒正文。" },
    to: { type: "string", maxLength: 300, description: "邮件收件人邮箱（逗号分隔）。" },
    cc: { type: "string", maxLength: 300, description: "邮件抄送邮箱。" },
    subject: { type: "string", maxLength: 200, description: "邮件主题。" },
    targetKind: { type: "string", enum: ["staff", "group"], description: "dingtalk_bot_notify_draft 目标类型：staff=同事单聊，group=已授权群。" },
    targetId: { type: "string", maxLength: 256, description: "dingtalk_bot_notify_draft 目标 staffId 或群 openConversationId。" },
    targetLabel: { type: "string", maxLength: 120, description: "通知目标名称（便于确认核对）。" },
    logicalRunId: { type: "string", maxLength: 64, description: "system_autoimport_trigger_draft 待重新排队的任务 UUID。" },
    ruleKey: { type: "string", maxLength: 120, description: "system_autoimport_trigger_draft 规则键名。" },
    scene: { type: "string", enum: ["product_main", "detail_selling_point", "campaign_visual", "buyer_show_draft"], description: "AI 空间生图场景。" },
    productName: { type: "string", maxLength: 200, description: "AI 空间生图商品名称。" },
    brand: { type: "string", maxLength: 100, description: "品牌名。" },
    sku: { type: "string", maxLength: 120, description: "SKU 编码。" },
    sellingPoints: { type: "string", maxLength: 800, description: "商品卖点。" },
    additionalInstructions: { type: "string", maxLength: 800, description: "补充画面要求。" },
    category: { type: "string", maxLength: 80, description: "产品知识库分类。" },
    fileName: { type: "string", maxLength: 160, description: "知识库文件名。" },
    target: {
      type: "string",
      enum: ["dingtalk_colleagues", "dingtalk_schedule", "default_model", "replenishment_plan_note", "subdivision_mapping_note"],
      description: "system_config_update_draft 目标配置项。",
    },
  },
  required: ["actionKind", "title"],
  additionalProperties: false,
} satisfies JsonSchema;

export const generateBusinessFileInputSchema = {
  type: "object",
  properties: {
    format: {
      type: "string",
      enum: ["xlsx", "docx", "pdf", "html", "csv", "md"],
      description: "要生成的文件格式：xlsx=多Sheet Excel工作簿，docx=Word文档，pdf=PDF报告，html=独立交互网页报告，csv=UTF-8表格，md=Markdown文档。",
    },
    title: {
      type: "string",
      minLength: 1,
      maxLength: 180,
      description: "报告或文件主标题。",
    },
    fileName: {
      type: "string",
      maxLength: 120,
      description: "可选自定义文件名（如 2026年12月销售汇总.xlsx）。",
    },
    sheets: {
      type: "array",
      maxItems: 12,
      description: "用于 xlsx / csv 的结构化工作表数组：[{name, headers: string[], rows: (string|number)[][]}]。",
      items: {
        type: "object",
        properties: {
          name: { type: "string", maxLength: 40 },
          headers: { type: "array", items: { type: "string", maxLength: 120 } },
          rows: { type: "array", items: { type: "array", items: { type: ["string", "number", "boolean", "null"] } } },
        },
      },
    },
    sections: {
      type: "array",
      maxItems: 40,
      description: "用于 docx / pdf / html / md 的结构化章节数组：[{heading, paragraphs?: string[], bullets?: string[], table?: {headers, rows}}]。",
      items: {
        type: "object",
        properties: {
          heading: { type: "string", maxLength: 160 },
          paragraphs: { type: "array", items: { type: "string", maxLength: 4000 } },
          bullets: { type: "array", items: { type: "string", maxLength: 1000 } },
          table: {
            type: "object",
            properties: {
              headers: { type: "array", items: { type: "string", maxLength: 120 } },
              rows: { type: "array", items: { type: "array", items: { type: ["string", "number", "boolean", "null"] } } },
            },
          },
        },
      },
    },
    markdown: {
      type: "string",
      maxLength: 80000,
      description: "可选 Markdown 正文（用于 md 或自动转为 pdf/docx/html）。",
    },
    html: {
      type: "string",
      maxLength: 120000,
      description: "可选完整 HTML 内容（用于 html 或 pdf 渲染）。",
    },
    autoArchive: {
      type: "boolean",
      default: false,
      description: "用户要求存到钉盘时传 true（默认 false）：生成一张归档确认草稿，本人确认后才写入钉盘 /AI生成归档-YYYY-MM/。",
    },
    folderName: {
      type: "string",
      maxLength: 120,
      description: "可选指定钉盘归档目录名（默认 AI生成归档-YYYY-MM）。",
    },
  },
  required: ["format", "title"],
  additionalProperties: false,
} satisfies JsonSchema;

export const getSystemAutoimportStatusInputSchema = {
  type: "object",
  properties: {},
  additionalProperties: false,
} satisfies JsonSchema;

export const getDailyWorkTracesInputSchema = {
  type: "object",
  properties: {
    startDate: {
      type: "string",
      pattern: "^\\d{4}-\\d{2}-\\d{2}$",
      description: "可选，采集开始日期（YYYY-MM-DD，上海时区，默认昨日）。",
    },
    endDate: {
      type: "string",
      pattern: "^\\d{4}-\\d{2}-\\d{2}$",
      description: "可选，采集结束日期（YYYY-MM-DD，上海时区，默认同 startDate，跨度 1~7 天）。",
    },
    includeDocSnippets: {
      type: "boolean",
      default: true,
      description: "是否提取本机白名单目录下新建/修改文档的内容摘要片段（默认 true）。",
    },
  },
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "钉钉与系统工具调用已取消");
}

function mapDwsError(error: unknown, fallback: string): never {
  if (error instanceof RegistryToolError) throw error;
  if (error instanceof PublicApiError) {
    if (error.status === 403) throw new RegistryToolError("forbidden", error.message || "当前账号无权调用该工具");
    if (error.status === 400 || error.status === 422) throw new RegistryToolError("invalid_arguments", error.message || fallback);
    if (error.status === 409) throw new RegistryToolError("version_conflict", error.message || "状态冲突");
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
    hint: "返回内容较长已按安全上限截断，可缩小筛选或使用 scope='outline'/'keyword' 精准检索。",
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
  if (command === "oa.detail" && !args.instanceId) {
    throw new RegistryToolError("invalid_arguments", "oa.detail 必须提供 instanceId");
  }
  if (command === "mail.read" && !args.messageId) {
    throw new RegistryToolError("invalid_arguments", "mail.read 必须提供 messageId");
  }
  const params: Record<string, unknown> = {};
  for (const key of [
    "query", "nodeId", "folderId", "scope", "keyword", "operateType",
    "cid", "groupName", "days", "preset", "date", "duration", "users",
    "start", "end", "status", "minuteId", "box", "instanceId",
    "messageId", "deptId", "mobile", "limit",
  ] as const) {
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
    throw new RegistryToolError("invalid_arguments", "新建钉钉日程草稿必须提供带时区的 start 和 end");
  }
  const basePayload: Record<string, unknown> =
    args.payload && typeof args.payload === "object" && !Array.isArray(args.payload)
      ? { ...(args.payload as Record<string, unknown>) }
      : {};
  if (!basePayload.title) basePayload.title = title;
  for (const key of [
    "start", "end", "eventId", "taskId", "instanceId", "remark",
    "location", "with", "dueAt", "assignTo", "description", "content", "message",
    "to", "cc", "subject", "targetKind", "targetId", "targetLabel",
    "logicalRunId", "ruleKey", "scene", "productName", "brand", "sku",
    "sellingPoints", "additionalInstructions", "category", "fileName", "target",
  ] as const) {
    if (typeof args[key] === "string" && args[key].trim()) {
      basePayload[key] = args[key].trim();
    }
  }
  const autoSummary =
    typeof args.summary === "string" && args.summary.trim()
      ? args.summary.trim()
      : `${actionKind} · ${title}`;
  const sourceChannel = context.surface === "dingtalk_chat" ? "dingtalk" : "web";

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
          sourceChannel,
          payload: basePayload,
        },
      },
      { signal: context.signal, requestId: `dws-draft-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    const confirmCode = String(res.data.item?.confirmCode ?? "");
    // In DingTalk the reply's card carries the code; a long one is withheld, so the model gets none.
    const { confirmCode: _code, ...draft } = res.data.item ?? {};
    void _code;
    return {
      status: "pending_user_confirmation",
      executedExternally: false,
      draftId: String(res.data.item?.id ?? ""),
      ...(sourceChannel === "dingtalk" ? { draft } : { confirmCode, draft: res.data.item }),
      instructionForAssistant:
        sourceChannel === "dingtalk"
          ? "草稿已生成、尚未执行。系统会在回复末尾附上要做什么和回复方式；你只需简短说明已生成草稿，不要复述确认码，也不要让对方回复确认。"
          : `已成功生成待确认卡片（确认码 ${confirmCode}，尚未向钉钉或系统写入）。请告知用户核对摘要无误后，在对话上方点击【确认执行】即可生效。`,
    };
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "生成待确认动作草稿失败");
  }
}

/**
 * DingTalk entry for the web agent's business actions: same argument schema, but it only
 * writes a draft. Django checks the payload, writes the summary and the confirm code is
 * answered in the originating conversation. There is no full-auto path here.
 */
export function prepareBusinessActionDraftForAi(
  actionKind: "inventory_plan_action" | "workflow_operation_action" | "auxiliary_config_action",
  inputSchema: JsonSchema,
) {
  return async (
    args: Record<string, unknown>,
    context: AiToolExecutionContext,
  ): Promise<Record<string, unknown>> => {
    requireNotCancelled(context.signal);
    validateToolArguments(args, inputSchema);
    if (context.surface !== "dingtalk_chat") {
      throw new RegistryToolError("forbidden", "该草稿工具只用于钉钉对话");
    }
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
            title: String(args.title).trim(),
            sourceChannel: "dingtalk",
            payload: args,
          },
        },
        { signal: context.signal, requestId: `biz-draft-${crypto.randomUUID()}` },
      );
      requireNotCancelled(context.signal);
      const item = res.data.item ?? {};
      return {
        status: "pending_user_confirmation",
        executedExternally: false,
        draftId: String(item.id ?? ""),
        title: String(item.title ?? ""),
        instructionForAssistant:
          "草稿已生成、尚未执行。系统会在回复末尾附上完整摘要和确认码；你只需简短说明已生成草稿，不要复述确认码或明细，不要声称已执行。",
      };
    } catch (error) {
      requireNotCancelled(context.signal);
      mapDwsError(error, "生成业务动作确认草稿失败");
    }
  };
}

export async function generateBusinessFileForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  validateToolArguments(args, generateBusinessFileInputSchema);
  const payload: Record<string, unknown> = {
    action: "generate_file",
    format: String(args.format),
    title: String(args.title).trim(),
    autoArchive: args.autoArchive === true,
    sourceChannel: context.surface === "dingtalk_chat" ? "dingtalk" : "web",
  };
  for (const key of ["fileName", "sheets", "sections", "markdown", "html", "folderName"] as const) {
    if (args[key] !== undefined) payload[key] = args[key];
  }
  try {
    const res = await requestDjangoAi<Record<string, unknown>>(
      context.principal,
      {
        path: "/api/ai/action-drafts",
        method: "POST",
        service: "writer",
        payload,
      },
      { signal: context.signal, requestId: `ai-file-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    return res.data;
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "生成业务文件失败");
  }
}

export async function getSystemAutoimportStatusForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  validateToolArguments(args, getSystemAutoimportStatusInputSchema);
  const query = new URLSearchParams({ action: "autoimport_status" });
  try {
    const res = await requestDjangoAi<Record<string, unknown>>(
      context.principal,
      { path: "/api/ai/action-drafts", method: "GET", query, service: "reader" },
      { signal: context.signal, requestId: `sys-autoimport-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    return compactPayload(res.data, 24_000);
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "读取 5791 自动导入与抓数队列状态失败");
  }
}

export async function getDailyWorkTracesForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  validateToolArguments(args, getDailyWorkTracesInputSchema);
  const query = new URLSearchParams({ action: "work_traces" });
  if (typeof args.startDate === "string" && args.startDate.trim()) {
    query.set("startDate", args.startDate.trim());
  }
  if (typeof args.endDate === "string" && args.endDate.trim()) {
    query.set("endDate", args.endDate.trim());
  }
  if (typeof args.includeDocSnippets === "boolean") {
    query.set("includeDocSnippets", args.includeDocSnippets ? "true" : "false");
  }
  try {
    const res = await requestDjangoAi<Record<string, unknown>>(
      context.principal,
      { path: "/api/ai/action-drafts", method: "GET", query, service: "reader" },
      { signal: context.signal, requestId: `work-trace-${crypto.randomUUID()}` },
    );
    requireNotCancelled(context.signal);
    return compactPayload(res.data, 36_000);
  } catch (error) {
    requireNotCancelled(context.signal);
    mapDwsError(error, "采集每日工作痕迹失败，请确认本机 DWS 桥与 5794 工作痕迹桥运行状态");
  }
}
