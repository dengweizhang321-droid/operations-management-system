import { RegistryToolError, type AiToolExecutionContext, type JsonSchema } from "@/lib/ai/tool-registry-contract";

export const EXECUTE_INVENTORY_PLAN_TOOL_NAME = "execute_inventory_plan_action";
export const EXECUTE_WORKFLOW_OPERATION_TOOL_NAME = "execute_workflow_operation_action";
export const EXECUTE_AUXILIARY_CONFIG_TOOL_NAME = "execute_auxiliary_config_action";

export const executeInventoryPlanInputSchema = {
  type: "object",
  properties: {
    subAction: {
      type: "string",
      enum: [
        "batch_create_plans",
        "create_single_plan",
        "update_plan_status",
        "sync_plan_to_dingtalk",
        "notify_replenishment_group",
        "submit_replenishment",
        "update_guangdong_item",
        "update_guangdong_supplier",
        "update_guangdong_category_rules",
        "update_guangdong_watchlist",
        "update_inventory_settings",
      ],
      description:
        "库存备货计划与广东入仓监控辅助配置动作（严禁修改底层库存/库龄原始快照）：batch_create_plans=批量新建1-200项备货计划，create_single_plan=单条新建备货计划，update_plan_status=流转或调整已有备货计划状态/数量，sync_plan_to_dingtalk=同步备货计划至钉钉，notify_replenishment_group=发送备货计划汇总至备货群并@采购员，submit_replenishment=新建备货计划并提交钉钉审批再发备货群（仅钉钉私聊、必须本人输确认码，一次1-300条，同采购+运营+仓库+部门+是否验货时即使跨多家供应商也自动合并发起 1 张审批、1 条群消息、1 个确认码，切勿因超过 20 条或跨供应商而拆分多次调用，字段同 batch_create_plans；仅当用户明确要求“提交审批”时使用；只需用户提供货品编码、备货数量、采购员姓名、预计消耗天数即可直接生成草稿，仓库默认广东仓、部门默认志高项目组、下单日期默认当天、备货类型默认常规备货、对应运营默认发起人本人、默认不验货、近30天无销量按0、无品牌默认志高，均由系统自动补齐并在确认卡明示；用户口述任意项均以用户为准；若用户同时提供货品名称，须先核对与编码一致），update_guangdong_item/supplier/category_rules/watchlist=维护广东仓监控配置，update_inventory_settings=调整库存补货运营参数。",
    },
    title: { type: "string", minLength: 1, maxLength: 200, description: "操作标题（便于展示在回执卡或待确认卡）。" },
    summary: { type: "string", maxLength: 600, description: "操作摘要（仓库、采购员、品项数、总件数等）。" },
    warehouse: { type: "string", maxLength: 100, description: "入库库房，如“广东仓”。submit_replenishment 未指定时默认“广东仓”（系统自动补齐并在确认卡明示；用户口述则以用户为准）。" },
    productCode: { type: "string", maxLength: 200, description: "单条操作时的货品编码。" },
    plannedQuantity: { type: "integer", minimum: 1, maximum: 10000000, description: "单条建单或调整草稿时的计划补货数量。" },
    buyer: { type: "string", maxLength: 200, description: "对应采购员姓名，如“梁家明”。submit_replenishment 必填，须由用户明确提供。" },
    operatorName: { type: "string", maxLength: 200, description: "对应运营负责人姓名。submit_replenishment 未指定时默认发起人本人（系统自动补齐并在确认卡明示；用户口述则以用户为准）。" },
    department: { type: "string", maxLength: 200, description: "归属部门。submit_replenishment 未指定时默认“志高项目组”（系统自动补齐并在确认卡明示；用户口述则以用户为准）。" },
    planType: { type: "string", maxLength: 100, description: "备货类型，如“常规”“促销”“新品首单”“活动”。submit_replenishment 未指定时默认“常规备货”（系统自动补齐并在确认卡明示；用户口述则以用户为准）。" },
    orderDate: { type: "string", maxLength: 20, description: "下单日期 YYYY-MM-DD。submit_replenishment 未指定时默认当天（系统自动补齐并在确认卡明示；用户口述则以用户为准）。" },
    expectedArrivalDate: { type: "string", maxLength: 20, description: "预计到货日 YYYY-MM-DD。" },
    expectedConsumptionDays: { type: "number", minimum: 0, maximum: 3650, description: "预计消耗周期（天，最多1位小数）。submit_replenishment 必填，须由用户明确提供。" },
    status: { type: "string", enum: ["draft", "confirmed", "completed", "cancelled"], description: "备货计划状态：新建支持 draft/confirmed，流转支持 draft/confirmed/completed/cancelled。" },
    requiresInspection: { type: "boolean", description: "是否需要验货。" },
    acknowledgeStale: { type: "boolean", description: "库存快照过期时默认停下。只有用户看到过期说明后明确要求按过期库存继续建单，才设为 true；不得自行设置或因报错自动带上重试。设为 true 时即使全程自动授权也只生成确认卡，由用户点击确认。" },
    allowRepeat: { type: "boolean", description: "只用于 submit_replenishment。同一仓库的同一货品还没走完或 7 天内提交过时系统会停下并说明；只有用户明确说要再备一次才设为 true，不得自行设置或因报错自动带上重试。" },
    notes: { type: "string", maxLength: 1000, description: "备注说明。" },
    items: {
      type: "array",
      minItems: 1,
      maxItems: 300,
      description: "batch_create_plans 为 1–200 条、submit_replenishment 为 1–300 条备货品项明细。",
      items: {
        type: "object",
        properties: {
          productCode: { type: "string", minLength: 1, maxLength: 100 },
          plannedQuantity: { type: "integer", minimum: 1, maximum: 10000000 },
          warehouse: { type: "string", maxLength: 100 },
          buyer: { type: "string", maxLength: 200 },
          operatorName: { type: "string", maxLength: 200 },
          department: { type: "string", maxLength: 200 },
          planType: { type: "string", maxLength: 100 },
          orderDate: { type: "string", maxLength: 20 },
          expectedArrivalDate: { type: "string", maxLength: 20 },
          expectedConsumptionDays: { type: "number", minimum: 0, maximum: 3650 },
          status: { type: "string", enum: ["draft", "confirmed"] },
          requiresInspection: { type: "boolean" },
          notes: { type: "string", maxLength: 1000 },
        },
        required: ["productCode", "plannedQuantity"],
        additionalProperties: false,
      },
    },
    planId: { type: "string", maxLength: 128, description: "单条流转或同步钉钉时的备货计划 ID。" },
    planIds: { type: "array", minItems: 1, maxItems: 50, items: { type: "string", maxLength: 128 }, description: "批量流转、同步钉钉或发备货群通知时的备货计划 ID 列表。" },
    targetGroupName: { type: "string", maxLength: 120, description: "备货群名称（默认“志高/特睿思备货计划群”）。" },
    robotName: { type: "string", maxLength: 80, description: "机器人名称（默认“志高助手”）。" },
    supplier: { type: "string", maxLength: 512, description: "广东监控供应商名称。" },
    leadDays: { type: "integer", minimum: 1, maximum: 365, description: "生产周期天数。" },
    bufferDays: { type: "integer", minimum: 0, maximum: 365, description: "安全缓冲天数。" },
    risk: { type: "string", maxLength: 80, description: "广东监控手工风险标记。" },
    riskReason: { type: "string", maxLength: 1000, description: "手工风险原因说明。" },
    supplementCategories: { type: "array", maxItems: 100, items: { type: "string", maxLength: 100 }, description: "广东监控补充品类列表。" },
    rows: { type: "array", maxItems: 500, items: { type: "object" }, description: "广东监控清单导入行。" },
    settings: { type: "object", description: "update_inventory_settings 的补货运营设置对象。" },
  },
  required: ["subAction", "title"],
  additionalProperties: false,
} satisfies JsonSchema;

export const executeWorkflowOperationInputSchema = {
  type: "object",
  properties: {
    subAction: {
      type: "string",
      enum: [
        "create_work_plan",
        "update_work_plan",
        "add_task_comment",
        "add_task_reminder",
        "create_inventory_work_item",
        "create_operation_record",
        "update_operation_record",
        "create_launch_project",
        "update_launch_project",
        "update_launch_stage",
      ],
      description:
        "运营事务、工作计划、巡店记录与新品立项写入动作：create_work_plan/update_work_plan=新建或更新工作计划，add_task_comment/add_task_reminder=添加评论或提醒，create_inventory_work_item=已确认备货计划转采购执行事项，create_operation_record/update_operation_record=新建或更新巡店/评价运营记录，create_launch_project/update_launch_project/update_launch_stage=新建或更新新品立项与七阶段进度。",
    },
    title: { type: "string", minLength: 1, maxLength: 200, description: "操作标题。" },
    summary: { type: "string", maxLength: 600, description: "操作摘要。" },
    taskId: { type: "string", maxLength: 128, description: "更新工作计划或添加评论/提醒时的任务 ID。" },
    recordId: { type: "string", maxLength: 128, description: "更新运营记录时的记录 ID。" },
    projectId: { type: "string", maxLength: 64, description: "更新新品立项或七阶段时的项目 UUID。" },
    stageKey: {
      type: "string",
      enum: ["modeling", "pricing", "image", "video", "listing", "stocking", "review"],
      description: "新品七阶段键名。",
    },
    data: {
      type: "object",
      description: "提交给运营事务写入服务的业务字段对象（如 title、workContent、owner、shopName、startDate、due、priority、status 等）。",
    },
  },
  required: ["subAction", "title", "data"],
  additionalProperties: false,
} satisfies JsonSchema;

export const executeAuxiliaryConfigInputSchema = {
  type: "object",
  properties: {
    subAction: {
      type: "string",
      enum: [
        "update_cs_auto_analysis_settings",
        "update_new_product_weekly_report_config",
        "create_product_line",
        "update_product_line",
        "create_work_template",
        "update_work_template",
      ],
      description:
        "安全辅助配置写入动作（不触碰任何销售/财务/网店/ERP/库存快照/市场快照/客服原始会话底表）：update_cs_auto_analysis_settings=客服自动分析开关配置，update_new_product_weekly_report_config=新品周报配置，create_product_line/update_product_line=维护产品线，create_work_template/update_work_template=维护工作模板。",
    },
    title: { type: "string", minLength: 1, maxLength: 200, description: "操作标题。" },
    summary: { type: "string", maxLength: 600, description: "操作摘要。" },
    lineId: { type: "string", maxLength: 64, description: "更新产品线时的 UUID。" },
    templateId: { type: "string", maxLength: 128, description: "更新工作模板时的模板 ID。" },
    data: { type: "object", description: "提交给对应配置接口的参数对象。" },
  },
  required: ["subAction", "title", "data"],
  additionalProperties: false,
} satisfies JsonSchema;

/**
 * Gateway-only placeholder handler (mirrors callPiNetworkTool):
 * Real execution runs inside Django (`backend/ai_assistant/pi_full_auto.py`)
 * via `pi_gateway._tool()` / `pi_codex.mcp()`.
 */
export async function callPiFullAutoTool(
  name: string,
  _args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  void _args;
  if (context.surface !== "pi_business" || !context.persistentPiGateway || !context.providerCallId) {
    throw new RegistryToolError("forbidden", `${name} 只能通过受控智能体持久网关调用。`);
  }
  throw new RegistryToolError("forbidden", `${name} 由 Django 受控网关直接派发，不经过此注册表 handler。`);
}
