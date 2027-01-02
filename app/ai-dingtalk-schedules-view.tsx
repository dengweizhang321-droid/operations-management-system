"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { scheduleErrorLabel } from "@/lib/ai/schedule-presentation";
import { consumeSchedulePrefillDraft, formatScheduleWeekday } from "@/lib/ai/ux-helpers";
import { isCurrentChainDay, validateTodayStatus, type ChainTodayResponse } from "@/lib/imports/chain-status";
import { ThinkingControl } from "./ai-composer-controls";
import AiDingTalkScheduleTimeline from "./ai-dingtalk-schedule-timeline";
import DingTalkDeliveryAlertBanner from "./dingtalk-delivery-alert-banner";

type DeterministicExecutionMode =
  | "ops_jackyun_link_check"
  | "inventory_replenishment_summary"
  | "market_benchmark_sentinel"
  | "daily_sales_report"
  | "ops_daily_gap_reconcile"
  | "jzt_daily_patrol"
  | "finance_drive_poll"
  | "netshop_weekly_report"
  | "cs_weekly_insights"
  | "shop_followup";

type ExecutionMode =
  | "open_analysis"
  | "guangdong_monitor"
  | "daily_work_trace"
  | "dingtalk_mention_archive"
  | DeterministicExecutionMode;

type DeliveryChannel = "dingtalk" | "ai_chat" | "both";

type WorkTraceTccStatus = {
  chromeReadable?: boolean;
  documentsReadable?: boolean;
  downloadsReadable?: boolean;
  desktopReadable?: boolean;
  businessDataReadable?: boolean;
  spotlightEnabled?: boolean;
};

type WorkTraceBridgeStatus = {
  configured: boolean;
  reachable: boolean;
  ok: boolean;
  tccStatus?: WorkTraceTccStatus;
  error?: string;
};

type Schedule = {
  id: string;
  name: string;
  prompt: string;
  cadence: "daily" | "weekly" | "monthly";
  hour: number;
  minute: number;
  day: number;
  modelId: string;
  executionMode: ExecutionMode;
  deliveryChannel: DeliveryChannel;
  thinkingLevel: string;
  contentType: "text" | "screenshot" | "report_file";
  sourceRef: string;
  targetType: "group" | "person";
  targetId: string;
  senderId: string;
  ownerEmail?: string;
  enabled: boolean;
  version: number;
  nextRunAt: string | null;
  lastRunAt: string | null;
};
type DeliveryObservation = {
  stage: string;
  outcome: string;
  elapsedMs?: number;
  platformCode?: string;
  platformCodeSha256?: string;
  requestIdSha256?: string;
  receiptSha256?: string;
  transport?: { httpStatus?: number };
};
type Run = {
  id: string;
  scheduleId: string;
  scheduledAt: string;
  status: string;
  errorCode: string;
  dataStatus: string;
  analysisStatus: string;
  deliveryStatus: string;
  stages: Record<string, { errorCode: string; startedAt?: string; completedAt?: string; observation?: DeliveryObservation }>;
  modelSnapshot: { name?: string; version?: number; adapterVersion?: string };
  conversationId?: string;
};
type Draft = Pick<
  Schedule,
  | "name"
  | "prompt"
  | "contentType"
  | "sourceRef"
  | "modelId"
  | "executionMode"
  | "deliveryChannel"
  | "thinkingLevel"
  | "cadence"
  | "hour"
  | "minute"
  | "day"
  | "targetType"
  | "targetId"
  | "senderId"
  | "enabled"
> & { id?: string; expectedVersion?: number };
type Model = { id: string; name: string; modelName?: string; status: string; modelType: string; isDefault?: boolean; supportedThinkingLevels?: string[] };
type Group = { id: string; name: string; enabled: boolean };
type Report = { id: string; name: string; status: string; dryRun: boolean };

type DeterministicPreset = {
  mode: DeterministicExecutionMode;
  optionLabel: string;
  badgeLabel: string;
  defaultName: string;
  defaultPrompt: string;
  cadence: "daily" | "weekly";
  day: number;
  hour: number;
  minute: number;
  timeHint: string;
  description: string;
  /** 只出现在执行模式下拉里，不进顶部快捷按钮条。 */
  hideQuickCreate?: boolean;
};

const DETERMINISTIC_PRESETS: readonly DeterministicPreset[] = [
  {
    mode: "ops_jackyun_link_check",
    optionLabel: "吉客云跨表断链体检（建议每日 00:45）",
    badgeLabel: "00:45 跨表断链体检",
    defaultName: "00:45 吉客云入库后跨表断链与异常单体检",
    defaultPrompt: "执行吉客云入库后跨表映射断链、缺失货品成本及特殊标记/刷刷仓异常单自动体检（确定性执行，不消耗 AI 模型额度；仅在发现新异常指纹时投递到已批准群）。",
    cadence: "daily",
    day: 1,
    hour: 0,
    minute: 45,
    timeHint: "建议每日 00:45（避开 00:10 吉客云五表导出窗口）",
    description: "核查销售明细、组合装 BOM 与网店映射的未入主档 ERP 编码、缺失成本及仓店断链；顺带扫描吉客云特殊旗标与刷刷仓异常订单并推送 4 位确认码剔除草稿。投递成功后才记录当日指纹。",
  },
  {
    mode: "inventory_replenishment_summary",
    optionLabel: "自营全仓补货核算与确认派单（建议每日 09:15）",
    badgeLabel: "09:15 自营补货派单",
    defaultName: "09:15 自营全仓补货核算与确认派单",
    defaultPrompt: "执行京东自营全仓补货缺口核算、>180天高龄锁仓检查，并生成 4 位确认码备货派单草稿（群内回复「@志高助手 确认 XXXX」即可落库派单）。",
    cadence: "daily",
    day: 1,
    hour: 9,
    minute: 15,
    timeHint: "建议每日 09:15（08:40 自营入仓采集完成后）",
    description: "汇总自营全仓补货缺口与停补/库龄锁仓状态；存在可派单 SKU 时自动创建 15 分钟有效的 4 位确认码草稿。",
  },
  {
    mode: "market_benchmark_sentinel",
    optionLabel: "竞品周报（建议每周一 10:55）",
    badgeLabel: "周一 10:55 竞品周报",
    defaultName: "周一 10:55 竞品周报",
    defaultPrompt: "已启用的竞品对标组每周比上周：名次和估算销额的明显变化、新冒出来的对手（没有变化不发；榜单数据不够时发一条说明）。",
    cadence: "weekly",
    day: 1,
    hour: 10,
    minute: 55,
    timeHint: "建议每周一 10:55（10:30 京东市场榜单导入完成后）",
    description: "最近 7 天和前 7 天比对标组的名次和估算销额，没有变化记为无预警跳过。榜单不带价格，价格不比。",
  },
  {
    mode: "daily_sales_report",
    optionLabel: "18 列销售日报长图播报（建议每日 12:00，最晚 12:30 出报）",
    badgeLabel: "12:00 销售日报长图",
    defaultName: "12:00 自品牌项目组销售额日报长图",
    defaultPrompt: "检查吉客云、京东商智、京准通及阿里妈妈数据齐备度；未齐备则每 15 分钟自动复查，12:30 截止时刻保底强制渲染并发送 18 列高清销售日报 PNG 长图。",
    cadence: "daily",
    day: 1,
    hour: 12,
    minute: 0,
    timeHint: "建议每日 12:00（未齐备自动每 15 分钟复查，12:30 准点保底出报）",
    description: "自动等待全平台昨日数据齐备；若至 12:30 仍有未出数来源，自动附带缺数提示保底渲染并发出日报长图，绝不跨日漏发。",
  },
  {
    mode: "ops_daily_gap_reconcile",
    optionLabel: "全店自动导入缺口指纹对账（建议每日 13:10）",
    badgeLabel: "13:10 抓数缺口对账",
    defaultName: "13:10 全店应导 vs 实入缺口指纹对账",
    defaultPrompt: "比对 autoimport_rules 启用规则与各业务库实际落库批次，区分真缺失、平台未出数、不适用与今日停试；仅当缺口指纹变化时告警，投递成功后落盘指纹。",
    cadence: "daily",
    day: 1,
    hour: 13,
    minute: 10,
    timeHint: "建议每日 13:10（上午天猫/京东日常采集轮次结束后，避开 12:50 的流程）",
    description: "全量核对各店铺昨日应导与实入批次覆盖；同一缺口指纹不重复刷屏，钉钉投递成功后才写入状态指纹。",
  },
  {
    mode: "jzt_daily_patrol",
    optionLabel: "京准通成熟窗巡检与影子账本（建议每日 13:00）",
    badgeLabel: "13:00 京准通巡检",
    defaultName: "13:00 京准通成熟归因巡检与否词草稿",
    defaultPrompt: "执行京准通成熟期 ROI 熔断评估、自然词/客服词保护过滤与影子账本记录；实盘模式下自动生成 4 位确认码否词工单草稿。",
    cadence: "daily",
    day: 1,
    hour: 13,
    minute: 0,
    timeHint: "建议每日 13:00",
    description: "按成熟归因窗口评估各店京准通 ROI 与无效花费词，影子模式仅记账验证，实盘模式推送 4 位确认码由运营/管理员确认。",
  },
  {
    mode: "finance_drive_poll",
    optionLabel: "钉盘财报与费率表轮询预检（建议每日 14:00）",
    badgeLabel: "14:00 钉盘财报预检",
    defaultName: "14:00 钉盘月度财报与快递费率轮询预检",
    defaultPrompt: "通过本机 5792 DWS 桥轮询钉盘新上传的月度财报与 SKU 快递费率表（可在下方补充 folderId=目录ID 或 query=财报），零写入预检通过后推送 4 位确认码，确认入库后自动回传核销 Excel。",
    cadence: "daily",
    day: 1,
    hour: 14,
    minute: 0,
    timeHint: "建议每日 14:00（可在执行内容中填写 folderId=钉盘目录ID 或 query=财报）",
    description: "零数据库写入完成财报/费率表 SHA-256 去重与结构预检；管理员在群内回复「@志高助手 确认 XXXX」后正式入库并随消息回传差异与返点核销表。",
  },
  {
    mode: "netshop_weekly_report",
    optionLabel: "原生图表网店周会 Excel 归档（建议每周一 12:15）",
    badgeLabel: "周一 12:15 网店周报",
    defaultName: "周一 12:15 网店周会原生图表 Excel 归档",
    defaultPrompt: "生成最近完整自然周的网店周会多店数据与原生图表 Excel 报表，自动归档至钉盘并播报归档目录路径、文件摘要与 SHA-256。",
    cadence: "weekly",
    day: 1,
    hour: 12,
    minute: 15,
    timeHint: "建议每周一 12:15（待周一上午周日各店销售与推广自动采集完成后出报）",
    description: "汇总最近完整周各网店销售、流量与推广指标，生成带原生 OOXML 图表的周会 Excel 并归档。",
  },
  {
    mode: "cs_weekly_insights",
    optionLabel: "客服 24h 慢响应与未转化周报（建议每周一 12:30）",
    badgeLabel: "周一 12:30 客服洞察",
    defaultName: "周一 12:30 客服 24h 慢响应与未转化周报",
    defaultPrompt: "重算排除内部账号后的客服真实首响，汇总上周 24h 慢响应会话与未转化高频问题榜并推送周报。",
    cadence: "weekly",
    day: 1,
    hour: 12,
    minute: 30,
    timeHint: "建议每周一 12:30（待周一上午周日客服会话自动采集完成后出报）",
    description: "自动剔除白名单/内部测试会话，输出上周慢响应会话剖析与未转化高频咨询问题周报。",
  },
  {
    mode: "shop_followup",
    optionLabel: "单店异常跟进（建议 13:00 和 18:00 各建一条）",
    badgeLabel: "单店异常跟进",
    hideQuickCreate: true,
    defaultName: "13:00 单店异常跟进",
    defaultPrompt: "检查已启用店铺的销售环比、同比下滑与广东仓缺货；数字、问题判定与小结均由程序生成，不调用 AI 模型。",
    cadence: "daily",
    day: 1,
    hour: 13,
    minute: 0,
    timeHint: "建议每日 13:00；再建一条 18:00 的补查缺数",
    description: "同一问题只开一条，每天复查，第 7 天提醒一次，恢复后结案。13:00 缺数只记录，再建一条 18:00 的任务（同一模式）补查并报缺数。没有要提醒的内容时不发消息、不调用 AI。请先发测试群聊。",
  },
] as const;

type PrivatePersonalMode = "daily_work_trace" | "dingtalk_mention_archive";

type PrivatePersonalPreset = {
  mode: PrivatePersonalMode;
  optionLabel: string;
  badgeLabel: string;
  defaultName: string;
  defaultPrompt: string;
  cadence: "daily";
  hour: number;
  minute: number;
  day: number;
  defaultDeliveryChannel: DeliveryChannel;
  timeHint: string;
  description: string;
  showWorkTraceBridge?: boolean;
};

const DAILY_WORK_TRACE_PRESET: PrivatePersonalPreset = {
  mode: "daily_work_trace",
  optionLabel: "每日工作痕迹与日志草稿（建议每日 08:45 · 仅本人私密）",
  badgeLabel: "08:45 工作痕迹日志",
  defaultName: "08:45 每日工作痕迹与日志草稿",
  defaultPrompt: "按昨日钉钉（11个工作群 + 备货计划群只计志高 + 全量工作私聊）、电脑4大工作目录、日常Chrome全部Profile及运营系统/发布回执整理6-10条工作日志草稿，严格区分已完成与仅查阅，自动排重前日已交日志，并同步归档本机每日台账。",
  cadence: "daily",
  hour: 8,
  minute: 45,
  day: 1,
  defaultDeliveryChannel: "ai_chat",
  timeHint: "建议每日 08:45（上海时间 · 仅本人私密）",
  description: "并发采集钉钉 11 个工作群、备货计划群（只计志高）、全量工作私聊、电脑 4 大工作目录、日常 Chrome 全部 Profile 与运营系统/发布回执，生成草稿并自动归档本机台账，不代交官方日志。",
  showWorkTraceBridge: true,
};

const DINGTALK_MENTION_ARCHIVE_PRESET: PrivatePersonalPreset = {
  mode: "dingtalk_mention_archive",
  optionLabel: "钉钉 @我 事项归档（建议每日 08:27 · 仅本人私密）",
  badgeLabel: "08:27 @我事项归档",
  defaultName: "08:27 钉钉 @我 事项归档（写入运营事务）",
  defaultPrompt: "扫描昨日钉钉群聊中 @我的消息，按可执行工作事项标准逐条筛选、合并同类并排除闲聊与空@，经运营事务接口幂等写入并逐项回查核验，单日上限 30 条，完成后输出归档汇总。",
  cadence: "daily",
  hour: 8,
  minute: 27,
  day: 1,
  defaultDeliveryChannel: "ai_chat",
  timeHint: "建议每日 08:27（上海时间 · 仅本人私密）",
  description: "扫描昨日钉钉群聊 @我 消息，按可执行标准筛选合并、排除闲聊与空@ 后幂等写入运营事务并逐项回查核验（单日上限 30 条）。默认汇总写入系统 AI 对话，也可改选同时或仅发本人钉钉单聊。",
};

const PRIVATE_PERSONAL_PRESETS: readonly PrivatePersonalPreset[] = [
  DINGTALK_MENTION_ARCHIVE_PRESET,
  DAILY_WORK_TRACE_PRESET,
];

const DELIVERY_CHANNEL_LABELS: Record<DeliveryChannel, string> = {
  ai_chat: "输出至 AI 对话",
  both: "AI 对话 + 钉钉",
  dingtalk: "钉钉",
};

function pickPreferredDeepModelId(models: readonly Model[]): string {
  const candidates = models.filter(model => model.status === "enabled" && model.modelType === "text");
  const label = (model: Model) => `${model.name} ${model.modelName ?? ""}`;
  const preferred =
    candidates.find(model => /GPT-6\.3/i.test(label(model)) && /Astra/i.test(label(model)))
    || candidates.find(model => /GPT-6\.3/i.test(label(model)))
    || candidates.find(model => /Astra/i.test(label(model)))
    || candidates.find(model => /Codex/i.test(label(model)));
  return preferred?.id || "";
}

const PRESET_BY_MODE = new Map<string, DeterministicPreset>(DETERMINISTIC_PRESETS.map(p => [p.mode, p]));
const PRIVATE_PRESET_BY_MODE = new Map<string, PrivatePersonalPreset>(PRIVATE_PERSONAL_PRESETS.map(p => [p.mode, p]));
const isDeterministicMode = (mode: ExecutionMode): mode is DeterministicExecutionMode => PRESET_BY_MODE.has(mode);
const isPrivatePersonalMode = (mode: ExecutionMode): mode is PrivatePersonalMode => PRIVATE_PRESET_BY_MODE.has(mode);
const isDailyWorkTraceMode = (mode: ExecutionMode): mode is "daily_work_trace" => mode === DAILY_WORK_TRACE_PRESET.mode;
const isMentionArchiveMode = (mode: ExecutionMode): mode is "dingtalk_mention_archive" => mode === DINGTALK_MENTION_ARCHIVE_PRESET.mode;

const pages = [
  ["workflow:launch-followup", "运营事务 · 上新跟进 · 钉钉周报完整表格（最近完整周）"],
  ["dashboard:overview", "BI 看板 · 总览"], ["shop:analysis", "网店分析 · 总览"],
  ["shop:products", "网店分析 · 商品"], ["shop:promotion", "网店分析 · 推广"],
  ["sales:overview", "销售分析 · 总览"], ["inventory:overview", "库存管理 · 总览"],
  ["inventory:guangdong", "库存管理 · 广东仓"], ["market:ranking", "市场分析 · 榜单"],
] as const;
const empty = (): Draft => ({
  name: "",
  prompt: "",
  contentType: "text",
  sourceRef: "",
  modelId: "",
  executionMode: "open_analysis",
  deliveryChannel: "dingtalk",
  thinkingLevel: "",
  cadence: "daily",
  hour: 9,
  minute: 0,
  day: 1,
  targetType: "person",
  targetId: "",
  senderId: "",
  enabled: false,
});
const stageLabels: Record<string, string> = { pending: "待执行", running: "进行中", succeeded: "完成", failed: "失败", unknown: "结果未知", not_required: "未执行或不适用" };
const labels: Record<string, string> = { queued: "等待接收器", running: "执行中", ready: "准备投递", sending: "发送请求处理中", sent: "历史发送完成记录", unknown: "结果未知，未自动重发", denied: "已拒绝或错过时段", failed: "执行失败" };
const deliveryLabels: Record<string, string> = { preparing: "准备投递", in_flight: "发送请求处理中", not_sent: "未发出消息请求", rejected: "平台拒绝投递", unknown: "平台受理结果未知，未自动重发", accepted: "平台已受理，送达及已读未核验" };
const deliveryStages: Record<string, string> = { preparation: "准备投递", credentials: "读取机器人凭据", token: "获取应用令牌", upload: "上传媒体", identity: "核验投递身份", send_request: "发送消息请求", receipt: "解析平台回执", ai_chat: "写入 AI 对话" };
const deliveryErrors: Record<string, string> = {
  bot_credentials_unavailable: "读取机器人凭据失败。",
  dingtalk_token_unavailable: "获取钉钉应用令牌失败。",
  dingtalk_upload_unavailable: "媒体上传未确认，未发送到收件人。",
  dingtalk_identity_unavailable: "发送前无法确认投递身份。",
  dingtalk_send_unavailable: "钉钉消息请求未发出。",
  dingtalk_send_rejected: "钉钉明确拒绝本次投递。",
  dingtalk_preparation_interrupted: "投递准备中断，未发出消息请求。",
  waiting_completeness: "来源数据尚未齐备，已安排 15 分钟后复查（12:30 截止保底出报）。",
  deterministic_execution: "系统确定性直连执行（免模型调用）。",
};
const errorLabel = (code: string) => deliveryErrors[code] || scheduleErrorLabel(code);
const digestPrefix = (value: string | undefined) => value?.slice(0, 12);

function DeliveryDetails({ observation }: { observation: DeliveryObservation }) {
  const parts = [
    deliveryStages[observation.stage],
    observation.elapsedMs != null && `${observation.elapsedMs} ms`,
    observation.transport?.httpStatus && `HTTP ${observation.transport.httpStatus}`,
    observation.platformCode || (observation.platformCodeSha256 && `平台错误摘要 ${digestPrefix(observation.platformCodeSha256)}`),
    observation.requestIdSha256 && `请求摘要 ${digestPrefix(observation.requestIdSha256)}`,
    observation.receiptSha256 && `回执摘要 ${digestPrefix(observation.receiptSha256)}`,
  ];
  return <small>{parts.filter(Boolean).join(" · ")}</small>;
}

function ScheduleRunDetails({ run, ownerEmail }: { run: Run; ownerEmail?: string }) {
  const observation = run.stages?.delivery?.observation;
  const delivery = observation && (
    observation.stage === "ai_chat" && observation.outcome === "accepted"
      ? "已写入系统 AI 对话"
      : deliveryLabels[observation.outcome]
  );
  const status = run.errorCode === "schedule_no_alerts" ? "无预警，无需发送"
    : run.errorCode === "waiting_completeness" ? "等待数据齐备（自动复查）"
    : run.errorCode === "caption_sent_image_unknown" ? "文案已发送，图片未确认，未重发"
    : delivery ? "" : labels[run.status] || run.status;
  const phases = [["data", "取数", run.dataStatus], ["analysis", "分析", run.analysisStatus], ["delivery", "投递", run.deliveryStatus]] as const;
  return <>
    {when(run.scheduledAt)}{status && ` · ${status}`}
    {run.modelSnapshot?.name && <small>实际模型：{run.modelSnapshot.name} · v{run.modelSnapshot.version}</small>}
    {Object.keys(run.stages || {}).length ? <div aria-label="分阶段执行状态">{phases.map(([key, title, phase]) => {
      const detail = run.stages[key];
      const withinAnalysis = key === "data" && detail?.errorCode === "data_within_open_analysis";
      const deterministicSkip = key === "analysis" && detail?.errorCode === "deterministic_execution";
      const noMentionsSkip = key === "analysis" && detail?.errorCode === "no_pending_mentions";
      const result = withinAnalysis ? "随开放分析查询"
        : deterministicSkip ? "系统确定性直算（免模型）"
        : noMentionsSkip ? "无新增待归档 @我 事项（跳过模型）"
        : key === "analysis" && phase === "succeeded" ? "已生成"
        : key === "delivery" && delivery ? delivery : stageLabels[phase] || phase;
      return <small key={key} title={[detail?.startedAt, detail?.completedAt].filter(Boolean).join(" → ")}>{title}：{result}
        {detail?.errorCode && detail.errorCode !== run.errorCode && !withinAnalysis && !deterministicSkip && !noMentionsSkip && ` · ${errorLabel(detail.errorCode)}`}</small>;
    })}</div> : <small>旧记录未分段</small>}
    {observation && <DeliveryDetails observation={observation} />}
    {run.conversationId && (
      <div style={{ marginTop: "4px" }}>
        <a
          className="row-action"
          href={`/?module=ai&conversationId=${encodeURIComponent(run.conversationId)}`}
          title={ownerEmail ? `由创建人账号（${ownerEmail}）打开该 AI 对话` : "由创建人账号打开该 AI 对话"}
        >
          打开 AI 对话
        </a>
      </div>
    )}
    {run.errorCode && !(delivery && run.errorCode === "delivery_unknown") && <small role="status">{errorLabel(run.errorCode)}</small>}
  </>;
}

function WorkTraceBridgeStatusBar({ status }: { status: WorkTraceBridgeStatus | null }) {
  const tcc = status?.tccStatus;
  const readableItems: Array<{ label: string; value: boolean | undefined }> = [
    { label: "Chrome", value: tcc?.chromeReadable },
    { label: "Documents", value: tcc?.documentsReadable },
    { label: "Downloads", value: tcc?.downloadsReadable },
    { label: "Desktop", value: tcc?.desktopReadable },
    { label: "运营管理系统业务数据", value: tcc?.businessDataReadable },
  ];
  const anyUnreadable = readableItems.some(item => item.value === false);
  const bridgeOnline = Boolean(status?.reachable && status?.configured && status?.ok);
  const bridgeSummary = !status
    ? "未检测到状态"
    : status.reachable && !status.configured
      ? "在线（密钥未配置）"
      : status.reachable && status.ok && status.configured
        ? "在线就绪"
        : status.reachable
          ? "在线但异常"
          : "离线 / 未安装";
  const badgeColor = (ok: boolean | undefined) => ok === true ? "#087443" : ok === false ? "#b42318" : "#475467";
  const statusText = (ok: boolean | undefined) => ok === true ? "可读" : ok === false ? "无权限" : "未检测";
  const showPermissionTip = !status || !status.reachable || !status.ok || anyUnreadable;

  return (
    <div
      className="ai-form-wide"
      role="status"
      aria-label="本机 5794 工作痕迹桥与 Mac 权限状态"
      style={{
        padding: "10px 12px",
        borderRadius: "8px",
        border: `1px solid ${bridgeOnline && !anyUnreadable ? "#abefc6" : "#fedf89"}`,
        background: bridgeOnline && !anyUnreadable ? "#f6fef9" : "#fffaeb",
        fontSize: "12px",
        lineHeight: 1.5,
      }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "8px" }}>
        <strong>本机 5794 工作痕迹桥与 Mac 权限状态</strong>
        <span style={{ color: bridgeOnline ? "#087443" : "#b42318", fontWeight: 600 }}>5794：{bridgeSummary}</span>
        {readableItems.map(item => (
          <span key={item.label} style={{ color: badgeColor(item.value) }}>
            {item.label}：{statusText(item.value)}
          </span>
        ))}
        {typeof tcc?.spotlightEnabled === "boolean" && (
          <span style={{ color: badgeColor(tcc.spotlightEnabled) }}>
            Spotlight：{tcc.spotlightEnabled ? "已启用" : "未启用"}
          </span>
        )}
      </div>
      {status?.error && !bridgeOnline && (
        <small style={{ display: "block", marginTop: "4px", color: "#b42318" }}>
          状态说明：{status.error}
        </small>
      )}
      {showPermissionTip && (
        <small style={{ display: "block", marginTop: "4px", color: "#93370d" }}>
          若尚未安装本机 5794 工作痕迹桥或任一目录/Chrome 显示无权限，请在「系统设置 › 隐私与安全性 › 完全磁盘访问权限」勾选 <code>TeruisiWorkTraceBridge.app</code>。
        </small>
      )}
    </div>
  );
}

const when = (value: string | null) => value ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value)) : "—";
async function json<T>(response: Response): Promise<T> { const payload = await response.json() as T & { error?: string }; if (!response.ok) throw new Error(payload.error || "定时任务请求失败"); return payload; }

export default function AiDingTalkSchedulesView() {
  const [items, setItems] = useState<Schedule[]>([]);
  const [runs, setRuns] = useState<Run[]>([]);
  const [workTraceBridge, setWorkTraceBridge] = useState<WorkTraceBridgeStatus | null>(null);
  const [groups, setGroups] = useState<Group[]>([]);
  const [reports, setReports] = useState<Report[]>([]);
  const [models, setModels] = useState<Model[]>([]);
  const [chainStatus, setChainStatus] = useState<ChainTodayResponse | null>(null);
  const [chainStatusError, setChainStatusError] = useState("");
  const [alertRefreshNonce, setAlertRefreshNonce] = useState(0);
  const [draft, setDraft] = useState<Draft>(empty);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const controller = useRef<AbortController | null>(null);
  const generation = useRef(0);
  const initialLoadedRef = useRef(false);
  const chainStatusController = useRef<AbortController | null>(null);
  const chainStatusGeneration = useRef(0);
  const loadChainStatus = useCallback(async () => {
    const current = ++chainStatusGeneration.current;
    chainStatusController.current?.abort();
    const next = new AbortController();
    chainStatusController.current = next;
    try {
      const response = await fetch("/api/imports/chain-status", { cache: "no-store", signal: next.signal });
      if (!response.ok) {
        if (current === chainStatusGeneration.current && !next.signal.aborted) {
          setChainStatus(null);
          setChainStatusError(`HTTP ${response.status}`);
        }
        return;
      }
      let payload: ChainTodayResponse;
      try {
        payload = (await response.json()) as ChainTodayResponse;
      } catch {
        if (current === chainStatusGeneration.current && !next.signal.aborted) {
          setChainStatus(null);
          setChainStatusError("采集状态返回非 JSON 内容");
        }
        return;
      }
      if (current !== chainStatusGeneration.current || next.signal.aborted) return;
      if (!validateTodayStatus(payload)) {
        setChainStatus(null);
        setChainStatusError("采集状态返回格式异常");
        return;
      }
      if (!isCurrentChainDay(payload)) {
        setChainStatus(null);
        setChainStatusError(`采集状态已过期（${payload.date}，非今日数据）`);
        return;
      }
      setChainStatus(payload);
      setChainStatusError("");
    } catch (reason) {
      if (!next.signal.aborted && current === chainStatusGeneration.current) {
        setChainStatus(null);
        setChainStatusError(reason instanceof Error ? reason.message : "无法读取实时采集状态");
      }
    }
  }, []);
  const load = useCallback(async (options?: { refreshChainStatus?: boolean }) => {
    const shouldRefreshChainStatus = options?.refreshChainStatus !== false;
    const current = ++generation.current;
    controller.current?.abort();
    const next = new AbortController(); controller.current = next;
    if (shouldRefreshChainStatus) void loadChainStatus();
    try {
      const [schedules, settings, reportList, modelList] = await Promise.all([
        fetch("/api/ai/dingtalk-schedules", { cache: "no-store", signal: next.signal }).then(json<{ items: Schedule[]; runs: Run[]; workTraceBridge?: WorkTraceBridgeStatus }>),
        fetch("/api/ai/dingtalk-settings", { cache: "no-store", signal: next.signal }).then(json<{ config: { groups: Group[] } }>),
        fetch("/api/ai/reports?page=1&pageSize=50", { cache: "no-store", signal: next.signal }).then(json<{ items: Report[] }>).catch(() => ({ items: [] as Report[] })),
        fetch("/api/ai/models", { cache: "no-store", signal: next.signal }).then(json<{ items: Model[] }>),
      ]);
      if (current !== generation.current || next.signal.aborted) return;
      setItems(schedules.items); setRuns(schedules.runs); setWorkTraceBridge(schedules.workTraceBridge ?? null); setGroups(settings.config.groups); setReports(reportList.items.filter(r => r.status === "completed" && !r.dryRun));
      setModels(modelList.items.filter(model => model.status === "enabled" && ["text", "vision"].includes(model.modelType)));
      if (initialLoadedRef.current) {
        setAlertRefreshNonce((n) => n + 1);
      } else {
        initialLoadedRef.current = true;
      }
    } catch (reason) { if (!next.signal.aborted && current === generation.current) setError(reason instanceof Error ? reason.message : "读取定时任务失败"); }
  }, [loadChainStatus]);
  useEffect(() => {
    void load();
    return () => {
      controller.current?.abort();
      chainStatusController.current?.abort();
    };
  }, [load]);
  useEffect(() => {
    const prefill = consumeSchedulePrefillDraft();
    if (!prefill) return;
    setDraft(current => ({ ...empty(), ...current, name: prefill.name, prompt: prefill.prompt, contentType: "text", enabled: false }));
    setEditing(true);
    setNotice("已带入对话中的分析指令，请核对推送时间、目标与执行账号后保存。");
  }, []);
  const modeBaselineRef = useRef<{
    targetType: Draft["targetType"];
    targetId: string;
    deliveryChannel: DeliveryChannel;
    cadence: Draft["cadence"];
    day: number;
    hour: number;
    minute: number;
    scheduleTouchedInLockedMode: boolean;
    deliveryChannelTouchedInLockedMode: boolean;
    lastEditableDeliveryChannel: DeliveryChannel | null;
  } | null>(null);
  const lastGroupTargetIdRef = useRef<string>("");
  const GUANGDONG_DEFAULT_NAME = "广东仓入仓监控风险播报";
  const GUANGDONG_DEFAULT_PROMPT = "请重点汇总广东仓缺货与低周转风险 SKU，按优先级列出跟进建议。";
  const isBuiltInDefaultName = (value: string) =>
    !value.trim()
    || value === GUANGDONG_DEFAULT_NAME
    || PRIVATE_PERSONAL_PRESETS.some(p => p.defaultName === value)
    || DETERMINISTIC_PRESETS.some(p => p.defaultName === value);
  const isBuiltInDefaultPrompt = (value: string) =>
    !value.trim()
    || value === GUANGDONG_DEFAULT_PROMPT
    || PRIVATE_PERSONAL_PRESETS.some(p => p.defaultPrompt === value)
    || DETERMINISTIC_PRESETS.some(p => p.defaultPrompt === value);

  useEffect(() => {
    if (!editing || draft.contentType !== "text" || !draft.thinkingLevel) return;
    if (isDeterministicMode(draft.executionMode)) {
      // Save payload strips modelId/thinkingLevel for deterministic modes; keep draft values intact
      // so inspecting a deterministic mode and switching back does not erase bound model settings.
      return;
    }
    const resolved = models.find(model => model.id === (draft.modelId || models.find(m => m.isDefault)?.id));
    const supported = (resolved?.supportedThinkingLevels ?? []).filter(level => level !== "off");
    if (!supported.includes(draft.thinkingLevel)) setDraft(current => ({ ...current, thinkingLevel: "" }));
  }, [editing, draft.contentType, draft.executionMode, draft.modelId, draft.thinkingLevel, models]);
  useEffect(() => {
    if (!runs.some(run => ["queued", "running", "ready", "sending"].includes(run.status))) return;
    const timer = window.setTimeout(() => void load({ refreshChainStatus: false }), 5000);
    return () => window.clearTimeout(timer);
  }, [runs, load]);

  const preferredApprovedGroupId = useCallback(() => {
    const testGroup = groups.find(g => g.enabled && g.name === "测试群聊");
    if (testGroup) return testGroup.id;
    return groups.find(g => g.enabled)?.id || "";
  }, [groups]);

  const captureBaselineBeforeLockedMode = (current: Draft) => {
    if (current.targetType === "group" && current.targetId) {
      lastGroupTargetIdRef.current = current.targetId;
    }
    if (modeBaselineRef.current === null) {
      modeBaselineRef.current = {
        targetType: current.targetType,
        targetId: current.targetId,
        deliveryChannel: current.deliveryChannel || (isPrivatePersonalMode(current.executionMode) ? "ai_chat" : "dingtalk"),
        cadence: current.cadence,
        day: current.day,
        hour: current.hour,
        minute: current.minute,
        scheduleTouchedInLockedMode: false,
        deliveryChannelTouchedInLockedMode: false,
        lastEditableDeliveryChannel: null,
      };
    }
  };

  const applyPresetToDraft = useCallback((preset: DeterministicPreset, overwriteAll: boolean) => {
    setDraft(current => {
      captureBaselineBeforeLockedMode(current);
      const shouldFillName = overwriteAll || isBuiltInDefaultName(current.name);
      const shouldFillPrompt = overwriteAll || isBuiltInDefaultPrompt(current.prompt);
      const targetGroupId =
        current.targetType === "group" && current.targetId
          ? current.targetId
          : (lastGroupTargetIdRef.current || preferredApprovedGroupId());
      const applyRecommendedTime = overwriteAll || (!current.id && !modeBaselineRef.current?.scheduleTouchedInLockedMode);
      return {
        ...current,
        contentType: "text",
        sourceRef: "",
        executionMode: preset.mode,
        deliveryChannel: "dingtalk",
        name: shouldFillName ? preset.defaultName : current.name,
        prompt: shouldFillPrompt ? preset.defaultPrompt : current.prompt,
        cadence: applyRecommendedTime ? preset.cadence : current.cadence,
        day: applyRecommendedTime ? preset.day : current.day,
        hour: applyRecommendedTime ? preset.hour : current.hour,
        minute: applyRecommendedTime ? preset.minute : current.minute,
        targetType: "group",
        targetId: targetGroupId,
      };
    });
  }, [preferredApprovedGroupId]);

  const applyPrivatePresetToDraft = useCallback((preset: PrivatePersonalPreset, overwriteAll: boolean) => {
    const preferredModelId = pickPreferredDeepModelId(models);
    setDraft(current => {
      captureBaselineBeforeLockedMode(current);
      const baseline = modeBaselineRef.current;
      const shouldFillName = overwriteAll || isBuiltInDefaultName(current.name);
      const shouldFillPrompt = overwriteAll || isBuiltInDefaultPrompt(current.prompt);
      const applyRecommendedTime = overwriteAll || (!current.id && !baseline?.scheduleTouchedInLockedMode);
      const applyDefaultChannel = overwriteAll || (!current.id && !baseline?.deliveryChannelTouchedInLockedMode);
      const nextDeliveryChannel: DeliveryChannel = applyDefaultChannel
        ? preset.defaultDeliveryChannel
        : baseline && !baseline.deliveryChannelTouchedInLockedMode
          ? (baseline.deliveryChannel ?? current.deliveryChannel)
          : isDeterministicMode(current.executionMode) && baseline?.lastEditableDeliveryChannel
            ? baseline.lastEditableDeliveryChannel
            : current.deliveryChannel;
      const nextModelId = overwriteAll ? (preferredModelId || current.modelId) : (current.modelId || preferredModelId);
      return {
        ...current,
        contentType: "text",
        sourceRef: "",
        executionMode: preset.mode,
        deliveryChannel: nextDeliveryChannel,
        modelId: nextModelId,
        thinkingLevel: nextModelId !== current.modelId ? "" : current.thinkingLevel,
        name: shouldFillName ? preset.defaultName : current.name,
        prompt: shouldFillPrompt ? preset.defaultPrompt : current.prompt,
        cadence: applyRecommendedTime ? preset.cadence : current.cadence,
        day: applyRecommendedTime ? preset.day : current.day,
        hour: applyRecommendedTime ? preset.hour : current.hour,
        minute: applyRecommendedTime ? preset.minute : current.minute,
        targetType: "person",
        targetId: current.senderId,
      };
    });
  }, [models]);

  const handleModeChange = (nextMode: ExecutionMode) => {
    const privatePreset = PRIVATE_PRESET_BY_MODE.get(nextMode);
    if (privatePreset) {
      applyPrivatePresetToDraft(privatePreset, false);
      return;
    }
    const preset = PRESET_BY_MODE.get(nextMode);
    if (preset) {
      applyPresetToDraft(preset, false);
      return;
    }
    setDraft(current => {
      const baseline = modeBaselineRef.current;
      modeBaselineRef.current = null;
      const clearBuiltInName = isBuiltInDefaultName(current.name);
      const clearBuiltInPrompt = isBuiltInDefaultPrompt(current.prompt);
      const restoredTarget = baseline
        ? {
            targetType: baseline.targetType,
            targetId: baseline.targetType === "person" ? current.senderId : baseline.targetId,
          }
        : {};
      const restoredChannel = baseline
        ? !baseline.deliveryChannelTouchedInLockedMode
          ? { deliveryChannel: baseline.deliveryChannel }
          : isDeterministicMode(current.executionMode) && baseline.lastEditableDeliveryChannel
            ? { deliveryChannel: baseline.lastEditableDeliveryChannel }
            : {}
        : {};
      const restoredSchedule = baseline && !baseline.scheduleTouchedInLockedMode
        ? {
            cadence: baseline.cadence,
            day: baseline.day,
            hour: baseline.hour,
            minute: baseline.minute,
          }
        : {};
      if (nextMode === "guangdong_monitor") {
        return {
          ...current,
          ...restoredTarget,
          ...restoredChannel,
          ...restoredSchedule,
          executionMode: nextMode,
          name: clearBuiltInName ? GUANGDONG_DEFAULT_NAME : current.name,
          prompt: clearBuiltInPrompt ? GUANGDONG_DEFAULT_PROMPT : current.prompt,
        };
      }
      return {
        ...current,
        ...restoredTarget,
        ...restoredChannel,
        ...restoredSchedule,
        executionMode: nextMode,
        name: clearBuiltInName ? "" : current.name,
        prompt: clearBuiltInPrompt ? "" : current.prompt,
      };
    });
  };

  const openQuickCreatePrivatePreset = (preset: PrivatePersonalPreset) => {
    modeBaselineRef.current = null;
    lastGroupTargetIdRef.current = "";
    const existingSender =
      items.find(i => i.executionMode === preset.mode)?.senderId
      || items.find(i => isPrivatePersonalMode(i.executionMode))?.senderId
      || items[0]?.senderId
      || "";
    setDraft({
      ...empty(),
      senderId: existingSender,
      targetType: "person",
      targetId: existingSender,
      executionMode: preset.mode,
      deliveryChannel: preset.defaultDeliveryChannel,
      modelId: pickPreferredDeepModelId(models),
      name: preset.defaultName,
      prompt: preset.defaultPrompt,
      cadence: preset.cadence,
      day: preset.day,
      hour: preset.hour,
      minute: preset.minute,
    });
    setEditing(true);
    setError("");
    setNotice(`已填入「${preset.defaultName}」推荐时间、深度模型与模板，默认写入系统 AI 对话；若改选钉钉投递则仅允许本人单聊，请核对 staffId 后保存。`);
  };

  const openQuickCreatePreset = (preset: DeterministicPreset) => {
    modeBaselineRef.current = null;
    lastGroupTargetIdRef.current = preferredApprovedGroupId();
    const existingSender = items[0]?.senderId || "";
    setDraft({
      ...empty(),
      senderId: existingSender,
      targetType: "group",
      targetId: preferredApprovedGroupId(),
      executionMode: preset.mode,
      deliveryChannel: "dingtalk",
      name: preset.defaultName,
      prompt: preset.defaultPrompt,
      cadence: preset.cadence,
      day: preset.day,
      hour: preset.hour,
      minute: preset.minute,
    });
    setEditing(true);
    setError("");
    setNotice(`已填入「${preset.defaultName}」推荐时间与模板，请确认目标群（测试群聊）和执行账号 staffId 后保存。`);
  };

  const save = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setError(""); setNotice("");
    try {
      const payload: Draft = draft.contentType !== "text"
        ? { ...draft, deliveryChannel: "dingtalk" }
        : isDeterministicMode(draft.executionMode)
          ? { ...draft, modelId: "", thinkingLevel: "", deliveryChannel: "dingtalk", targetType: "group" }
          : isPrivatePersonalMode(draft.executionMode)
            ? { ...draft, targetType: "person", targetId: draft.senderId, deliveryChannel: draft.deliveryChannel || "ai_chat" }
            : { ...draft, deliveryChannel: draft.deliveryChannel || "dingtalk" };
      await json(await fetch("/api/ai/dingtalk-schedules", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload) }));
      modeBaselineRef.current = null;
      setDraft(empty()); setEditing(false); setNotice("任务已保存；启用任务将在接收器运行且身份核验通过后执行。"); await load();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "保存失败"); } finally { setBusy(false); }
  };
  const run = async (item: Schedule) => {
    const channel: DeliveryChannel = item.deliveryChannel || "dingtalk";
    const destination = channel === "ai_chat"
      ? "你的系统「AI 对话」列表（不向钉钉外发消息）"
      : channel === "both"
        ? `你的系统「AI 对话」并发送到钉钉${item.targetType === "group" ? "群" : "个人"}`
        : `钉钉${item.targetType === "group" ? "群" : "个人"}`;
    const effect = item.contentType === "screenshot"
      ? (item.prompt ? "截取指定系统页面并由机器人发送一条标题与图片合并的图文消息" : "截取指定系统页面并由机器人发送图片")
      : item.contentType === "report_file"
        ? "读取已复核报告并由机器人发送 Excel 文件"
        : isDeterministicMode(item.executionMode)
          ? "执行系统确定性巡检/日报程序（不调用付费 AI 模型）并按规则由机器人投递"
          : isDailyWorkTraceMode(item.executionMode)
            ? "采集钉钉、本机 4 大工作目录、Chrome 与运营系统/发布回执并调用 AI 生成日志草稿，同时归档本机每日台账（不代交官方日志）"
            : isMentionArchiveMode(item.executionMode)
              ? "扫描昨日钉钉群聊 @我 消息，筛选合并后幂等写入运营事务并逐项回查核验（单日上限 30 条）"
              : "调用付费 AI 模型生成分析结果";
    if (!window.confirm(`确认立即执行“${item.name}”？将${effect}，结果输出至${destination}。`)) return;
    setBusy(true); setError(""); setNotice("");
    try {
      await json(await fetch("/api/ai/dingtalk-schedules/run", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id: item.id, expectedVersion: item.version }) }));
      setNotice("已入队；刷新可查看执行状态。结果不明时不会自动重发。"); await load();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "执行失败"); } finally { setBusy(false); }
  };
  const edit = (item: Schedule) => { modeBaselineRef.current = null; lastGroupTargetIdRef.current = item.targetType === "group" ? item.targetId : ""; setDraft({ id: item.id, expectedVersion: item.version, name: item.name, prompt: item.prompt, contentType: item.contentType || "text", sourceRef: item.sourceRef || "", modelId: item.modelId || "", executionMode: item.executionMode || "open_analysis", deliveryChannel: item.deliveryChannel || "dingtalk", thinkingLevel: item.thinkingLevel || "", cadence: item.cadence, hour: item.hour, minute: item.minute, day: item.day, targetType: item.targetType, targetId: item.targetId, senderId: item.senderId, enabled: item.enabled }); setEditing(true); };

  const activePreset = draft.contentType === "text" ? PRESET_BY_MODE.get(draft.executionMode) : undefined;
  const activePrivatePreset = draft.contentType === "text" ? PRIVATE_PRESET_BY_MODE.get(draft.executionMode) : undefined;
  const isPrivatePersonal = Boolean(activePrivatePreset);
  const canChooseDeliveryChannel = draft.contentType === "text" && !activePreset;
  const configuredModes = new Set(items.map(i => i.executionMode));

  return <section className="panel ai-admin-card ai-ding-schedules">
    <div className="section-header"><div><h3>AI定时任务</h3><p>按上海时间执行确定性巡检/日报播报、个人工作痕迹与 @我 归档、只读 AI 分析、系统页面截图或已复核 Excel 报告。文本非确定性任务支持直接写入系统「AI 对话」；工作流巡检与播报任务固定由「志高助手」发送到已批准群（测试群聊）。</p></div><div><button type="button" className="secondary-button" onClick={() => void load()} disabled={busy}>刷新状态</button><button type="button" className="secondary-button" onClick={() => { modeBaselineRef.current = null; lastGroupTargetIdRef.current = ""; setDraft(empty()); setEditing(true); }} disabled={busy}>新增任务</button></div></div>
    <DingTalkDeliveryAlertBanner currentUser={{ role: "admin", scopeRestricted: false }} refreshNonce={alertRefreshNonce} />
    <div className="ai-ding-preset-strip" aria-label="一键创建确定性自动化巡检与播报任务" style={{ display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center", marginBottom: "12px" }}>
      <small style={{ fontWeight: 600 }}>快捷新建标准巡检/日报：</small>
      {DETERMINISTIC_PRESETS.filter(preset => !preset.hideQuickCreate).map(preset => (
        <button
          key={preset.mode}
          type="button"
          className="secondary-button"
          disabled={busy}
          title={`${preset.optionLabel} — ${preset.description}`}
          onClick={() => openQuickCreatePreset(preset)}
        >
          {preset.badgeLabel}{configuredModes.has(preset.mode) ? "（已建）" : " +"}
        </button>
      ))}
      {PRIVATE_PERSONAL_PRESETS.map(preset => (
        <button
          key={preset.mode}
          type="button"
          className="secondary-button"
          disabled={busy}
          title={`${preset.optionLabel} — ${preset.description}`}
          onClick={() => openQuickCreatePrivatePreset(preset)}
        >
          {preset.badgeLabel}{configuredModes.has(preset.mode) ? "（已建）" : " +"}
        </button>
      ))}
    </div>
    <AiDingTalkScheduleTimeline
      schedules={items}
      groups={groups}
      chainStatus={chainStatus}
      chainStatusError={chainStatusError}
      onEditSchedule={edit}
      disabled={busy}
    />
    {(error || notice) && <p role={error ? "alert" : "status"} className={error ? "ai-ding-error" : "ai-ding-notice"}>{error || notice}</p>}
    <div className="ai-ding-table-wrap"><table><thead><tr><th>名称</th><th>周期</th><th>执行模式 / 内容</th><th>推送到</th><th>状态</th><th>下次执行</th><th>最近执行</th><th>操作</th></tr></thead><tbody>
      {items.map(item => {
        const latest = runs.find(run => run.scheduleId === item.id);
        const itemPreset = PRESET_BY_MODE.get(item.executionMode);
        const itemPrivatePreset = PRIVATE_PRESET_BY_MODE.get(item.executionMode);
        const itemBadge = itemPreset?.badgeLabel ?? itemPrivatePreset?.badgeLabel ?? "";
        const itemChannel: DeliveryChannel = item.deliveryChannel || "dingtalk";
        const targetLabel = item.targetType === "group" ? groups.find(g => g.id === item.targetId)?.name || item.targetId : `本人 · ${item.targetId}`;
        const badgeStyle = itemChannel === "ai_chat"
          ? { background: "#eff8ff", color: "#175cd3", border: "1px solid #b2ddff" }
          : itemChannel === "both"
            ? { background: "#f4f3ff", color: "#5925dc", border: "1px solid #d9d6fe" }
            : { background: "#f2f4f7", color: "#344054", border: "1px solid #d0d5dd" };
        return <tr key={item.id}><td>{item.name}</td><td>{item.cadence === "daily" ? "每天" : item.cadence === "weekly" ? `每${formatScheduleWeekday(item.day)}` : `每月${item.day}日`} {String(item.hour).padStart(2, "0")}:{String(item.minute).padStart(2, "0")}</td><td className="ai-ding-prompt" title={item.prompt || item.sourceRef}>{item.contentType === "screenshot" ? `图片：${pages.find(p => p[0] === item.sourceRef)?.[1] || item.sourceRef}${item.prompt ? `；文案：${item.prompt}` : ""}` : item.contentType === "report_file" ? `Excel 报告 · ${item.sourceRef}` : itemBadge ? `[${itemBadge}] ${item.prompt}` : item.prompt}</td><td><span style={{ display: "inline-block", padding: "1px 6px", borderRadius: "999px", fontSize: "11px", fontWeight: 600, marginRight: "6px", ...badgeStyle }}>{DELIVERY_CHANNEL_LABELS[itemChannel]}</span>{itemChannel === "ai_chat" ? <small>绑定：{item.senderId}</small> : targetLabel}</td><td>{item.enabled ? "启用" : "已停用（可随时重新启用）"}</td><td>{when(item.nextRunAt)}</td><td>{latest ? <ScheduleRunDetails run={latest} ownerEmail={item.ownerEmail} /> : "尚未执行"}</td><td><button type="button" className="row-action" onClick={() => edit(item)}>编辑</button><button type="button" className="row-action" disabled={!item.enabled || busy} onClick={() => void run(item)}>立即执行</button></td></tr>;
      })}
      {!items.length && <tr><td colSpan={8}>暂无定时任务；可点击上方快捷按钮 10 秒创建标准巡检/日报，核对目标群和执行账号后再启用。</td></tr>}
    </tbody></table></div>
    {editing && <div className="ai-ding-modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) setEditing(false); }}><div className="ai-ding-modal" role="dialog" aria-modal="true" aria-label={draft.id ? "编辑定时任务" : "新增定时任务"}>
      <div className="section-header"><h3>{draft.id ? "编辑定时任务" : "新增定时任务"}</h3><button type="button" className="text-button" onClick={() => setEditing(false)} aria-label="关闭">×</button></div>
      <form className="ai-config-form" onSubmit={event => void save(event)}>
        <label className="ai-form-wide"><span>任务名称</span><input required maxLength={100} value={draft.name} onChange={e => setDraft({ ...draft, name: e.target.value })} /></label>
        <label><span>发送内容</span><select value={draft.contentType} onChange={e => {
          const nextContentType = e.target.value as Draft["contentType"];
          const baseline = modeBaselineRef.current;
          modeBaselineRef.current = null;
          setDraft(current => ({
            ...current,
            ...(baseline ? {
              targetType: baseline.targetType,
              targetId: baseline.targetType === "person" ? current.senderId : baseline.targetId,
              ...(!baseline.scheduleTouchedInLockedMode ? {
                cadence: baseline.cadence,
                day: baseline.day,
                hour: baseline.hour,
                minute: baseline.minute,
              } : {}),
            } : {}),
            contentType: nextContentType,
            sourceRef: "",
            prompt: "",
            modelId: "",
            executionMode: "open_analysis",
            deliveryChannel: "dingtalk",
            thinkingLevel: "",
          }));
        }}><option value="text">文本巡检 / 只读 AI 文字 / 确定性日报</option><option value="screenshot">智能管理系统页面截图（可附文案）</option><option value="report_file">已复核的 Excel 报告</option></select></label>
        {draft.contentType === "text" && <>
          <label className={activePreset ? "ai-form-wide" : undefined}>
            <span>执行模式</span>
            <select value={draft.executionMode} onChange={e => handleModeChange(e.target.value as ExecutionMode)}>
              <optgroup label="AI 模型分析模式">
                <option value="open_analysis">开放分析 · 多轮工具与复杂推理</option>
                <option value="guangdong_monitor">广东仓监控 · 系统取数与风险计算后 AI 解读</option>
              </optgroup>
              <optgroup label="个人私密任务（仅本人单聊 / AI 对话 · 可选模型）">
                {PRIVATE_PERSONAL_PRESETS.map(preset => (
                  <option key={preset.mode} value={preset.mode}>{preset.optionLabel}</option>
                ))}
              </optgroup>
              <optgroup label="确定性巡检与自动播报（零模型费用 · 固定群聊）">
                {DETERMINISTIC_PRESETS.map(preset => (
                  <option key={preset.mode} value={preset.mode}>{preset.optionLabel}</option>
                ))}
              </optgroup>
            </select>
          </label>
          {activePrivatePreset && (
            <div className="ai-form-wide" role="note" style={{ padding: "10px 12px", borderRadius: "8px", border: "1px solid var(--line-subtle, #dbe3ec)", background: "var(--surface-muted, #f6f9fc)" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap" }}>
                <strong>{activePrivatePreset.timeHint}</strong>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => applyPrivatePresetToDraft(activePrivatePreset, true)}
                >
                  一键填入推荐时间与标题
                </button>
              </div>
              <small style={{ display: "block", marginTop: "6px" }}>{activePrivatePreset.description} 模型与思考强度保持可选。</small>
            </div>
          )}
          {activePrivatePreset?.showWorkTraceBridge && <WorkTraceBridgeStatusBar status={workTraceBridge} />}
          {activePreset ? (
            <div className="ai-form-wide" role="note" style={{ padding: "10px 12px", borderRadius: "8px", border: "1px solid var(--line-subtle, #dbe3ec)", background: "var(--surface-muted, #f6f9fc)" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap" }}>
                <strong>{activePreset.timeHint}</strong>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => applyPresetToDraft(activePreset, true)}
                >
                  一键填入推荐时间与标题
                </button>
              </div>
              <small style={{ display: "block", marginTop: "6px" }}>{activePreset.description} 无需绑定 AI 模型或思考强度，且严格锁定「志高助手 + 已批准群（测试群聊）」投递。</small>
            </div>
          ) : (
            <>
              <label><span>任务模型</span><select value={draft.modelId} onChange={e => setDraft({ ...draft, modelId: e.target.value, thinkingLevel: "" })}><option value="">每轮采用当前默认模型</option>{draft.modelId && !models.some(model => model.id === draft.modelId) && <option value={draft.modelId}>已绑定模型不可用（需重新选择）</option>}{models.map(model => <option key={model.id} value={model.id}>{model.name}</option>)}</select><small>独立于历史会话；沿用该模型配置的输出、上下文和时限。显式绑定失效时停止执行。</small></label>
              <label><span>思考强度</span><ThinkingControl value={draft.thinkingLevel} supported={models.find(model => model.id === (draft.modelId || models.find(m => m.isDefault)?.id))?.supportedThinkingLevels ?? []} disabled={busy} onSelect={level => setDraft({ ...draft, thinkingLevel: level })} note={!draft.modelId && !(models.find(m => m.isDefault)?.supportedThinkingLevels?.filter(level => level !== "off").length) && <small>当前默认模型未开放思考档位选择；将按该模型固定方式执行。</small>} /></label>
            </>
          )}
          {draft.executionMode === "guangdong_monitor" && <p className="ai-form-wide">只覆盖广东仓人工启用监控清单：自动剔除已备货（含备货跟进及仍有未到货剩余备货量）的商品，仅推送待处理缺货/急补/预警明细。沿用库存已有过期规则，并展示真实销售及库龄日期；AI不重算指标。来源、权限或配置变化时停止投递；不会自动发送基础简报。</p>}
        </>}
        {draft.contentType === "text" && <label className="ai-form-wide"><span>{activePreset ? "任务说明 / 附加参数（如财报轮询可填 folderId=目录ID）" : "执行内容（只读 AI 指令）"}</span><textarea required maxLength={4000} rows={activePreset ? 3 : 5} value={draft.prompt} onChange={e => setDraft({ ...draft, prompt: e.target.value })} /><small>{activePreset ? "确定性模式不调用大语言模型，由后端按系统固定口径执行；产生待确认草稿时可在群内回复「@志高助手 确认 XXXX」执行。" : "此类型生成文字回复。要发送表格截图，请将“发送内容”改为“智能管理系统页面截图”，再选择对应表格。"}</small></label>}
        {draft.contentType === "screenshot" && <label className="ai-form-wide"><span>截图页面</span><select required value={draft.sourceRef} onChange={e => setDraft({ ...draft, sourceRef: e.target.value })}><option value="">选择页面</option>{pages.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select><small>{draft.sourceRef === "workflow:launch-followup" ? "按上海时间取最近一个完整周（周一至周日），截取周报标题、产品图、趋势、全部行和累计周列；超出图片上限会报错，不会截掉内容。" : "使用专用已登录浏览器截取该页面当前内容。"} 登录账号必须与任务创建人一致。</small></label>}
        {draft.contentType === "screenshot" && <label className="ai-form-wide"><span>附带文案（可选）</span><textarea maxLength={4000} rows={4} placeholder="例如：新品周销量趋势数据" value={draft.prompt} onChange={e => setDraft({ ...draft, prompt: e.target.value })} /><small>每次将这段原文和最新完整截图合并为一条图文消息，标题在上、图片在下；留空只发图片。这里填写要发送的文案，不执行 AI 分析指令。编辑保存后从下一次执行生效。</small></label>}
        {draft.contentType === "report_file" && <label className="ai-form-wide"><span>报告文件</span><select required value={draft.sourceRef} onChange={e => setDraft({ ...draft, sourceRef: e.target.value })}><option value="">选择已复核报告</option>{draft.sourceRef && !reports.some(r => r.id === draft.sourceRef) && <option value={draft.sourceRef}>{draft.sourceRef}（不在最近 50 条列表中）</option>}{reports.map(report => <option key={report.id} value={report.id}>{report.name} · {report.id}</option>)}</select><small>每次发送从该报告已保存的证据生成 Excel；报告必须仍归任务创建人所有。</small></label>}
        <label><span>周期</span><select value={draft.cadence} onChange={e => { if (modeBaselineRef.current) modeBaselineRef.current.scheduleTouchedInLockedMode = true; setDraft({ ...draft, cadence: e.target.value as Draft["cadence"], day: 1 }); }}><option value="daily">每天</option><option value="weekly">每周</option><option value="monthly">每月（1–28日）</option></select></label>
        {draft.cadence === "weekly" && (
          <label>
            <span>星期</span>
            <select value={draft.day} onChange={e => { if (modeBaselineRef.current) modeBaselineRef.current.scheduleTouchedInLockedMode = true; setDraft({ ...draft, day: Number(e.target.value) }); }}>
              {[1, 2, 3, 4, 5, 6, 7].map(d => <option key={d} value={d}>{formatScheduleWeekday(d)}</option>)}
            </select>
          </label>
        )}
        {draft.cadence === "monthly" && <label><span>日期（1–28）</span><input type="number" min={1} max={28} value={draft.day} onChange={e => { if (modeBaselineRef.current) modeBaselineRef.current.scheduleTouchedInLockedMode = true; setDraft({ ...draft, day: Number(e.target.value) }); }} /></label>}
        <label><span>小时 · 上海时间</span><input type="number" min={0} max={23} value={draft.hour} onChange={e => { if (modeBaselineRef.current) modeBaselineRef.current.scheduleTouchedInLockedMode = true; setDraft({ ...draft, hour: Number(e.target.value) }); }} /></label>
        <label><span>分钟</span><input type="number" min={0} max={59} value={draft.minute} onChange={e => { if (modeBaselineRef.current) modeBaselineRef.current.scheduleTouchedInLockedMode = true; setDraft({ ...draft, minute: Number(e.target.value) }); }} /></label>
        <label className="ai-form-wide">
          <span>输出去向</span>
          {canChooseDeliveryChannel ? (
            <select
              value={draft.deliveryChannel}
              onChange={e => {
                const nextChannel = e.target.value as DeliveryChannel;
                if (modeBaselineRef.current) {
                  modeBaselineRef.current.deliveryChannelTouchedInLockedMode = true;
                  modeBaselineRef.current.lastEditableDeliveryChannel = nextChannel;
                }
                setDraft({ ...draft, deliveryChannel: nextChannel });
              }}
            >
              <option value="ai_chat">写入系统 AI 对话（推荐，不限字数且可继续追问）</option>
              <option value="both">同时写入系统 AI 对话 + 发送钉钉</option>
              <option value="dingtalk">仅发送钉钉</option>
            </select>
          ) : (
            <select value="dingtalk" disabled>
              <option value="dingtalk">仅发送钉钉</option>
            </select>
          )}
          {canChooseDeliveryChannel && draft.deliveryChannel === "ai_chat" ? (
            <small>结果将自动生成在你的「AI 对话」左侧列表中，不向钉钉外发消息（仍需保留执行账号绑定以校验本机采集与写入权限）。</small>
          ) : !canChooseDeliveryChannel ? (
            <small>确定性群播报任务与图片/文件任务固定仅发送钉钉。</small>
          ) : null}
        </label>
        <label>
          <span>投递目标</span>
          <select
            value={activePreset ? "group" : isPrivatePersonal ? "person" : draft.targetType}
            disabled={Boolean(activePreset) || isPrivatePersonal}
            onChange={e => setDraft({ ...draft, targetType: e.target.value as Draft["targetType"], targetId: e.target.value === "person" ? draft.senderId : preferredApprovedGroupId() })}
          >
            {!activePreset && <option value="person">执行账号本人私聊</option>}
            {!isPrivatePersonal && <option value="group">已批准的钉钉群</option>}
          </select>
          {isPrivatePersonal && <small>个人私密任务钉钉侧仅允许投递给执行账号本人单聊，防止工作痕迹或 @我 事项发入群聊。</small>}
        </label>
        {(activePreset || (!isPrivatePersonal && draft.targetType === "group")) && <label><span>目标群</span><select required value={draft.targetId} onChange={e => { lastGroupTargetIdRef.current = e.target.value; setDraft({ ...draft, targetId: e.target.value }); }}><option value="">选择已启用群</option>{draft.targetId && !groups.some(g => g.id === draft.targetId && g.enabled) && <option value={draft.targetId}>当前目标群不可用</option>}{groups.filter(g => g.enabled).map(g => <option key={g.id} value={g.id}>{g.name}</option>)}</select>{!groups.some(g => g.enabled) && <small>尚未配置已启用群，请先前往 <a href="/?module=settings&view=dingtalk">系统设置 → 钉钉机器人设置</a> 添加并启用机器人对话群（测试群聊）。</small>}</label>}
        <label className="ai-form-wide"><span>执行账号 staffId（必须已绑定系统账号）</span><input required maxLength={160} value={draft.senderId} onChange={e => setDraft({ ...draft, senderId: e.target.value, targetId: isPrivatePersonal || (!activePreset && draft.targetType === "person") ? e.target.value : draft.targetId })} /><small>{isPrivatePersonal ? "个人私密任务仅限当前无范围超级管理员本人 staffId 绑定执行，钉钉投递目标锁定为本人单聊。" : "文字与确定性巡检任务按此人的现行无范围管理员权限执行；工作流确定性任务严禁回退个人单聊。"}</small></label>
        <label className="ai-check-field"><input type="checkbox" checked={draft.enabled} onChange={e => setDraft({ ...draft, enabled: e.target.checked })} /><span>启用定时执行</span></label>
        <div className="ai-form-actions"><button type="button" className="secondary-button" onClick={() => setEditing(false)}>取消</button><button className="primary-button" disabled={busy}>{busy ? "保存中…" : "保存任务"}</button></div>
      </form>
    </div></div>}
  </section>;
}
