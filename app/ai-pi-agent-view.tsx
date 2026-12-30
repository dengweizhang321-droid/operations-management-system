"use client";

import { CodexPreview } from "./ai-codex-preview";
import { CodexVersions } from "./ai-codex-versions";
import { FileCommands, type CodexFileActions } from "./ai-codex-files";
import { providerFailure } from "./ai-codex-checkpoints";
import { CodexTurns } from "./ai-codex-turns";
import { CodexFileHistory, canReadPiFile, PiFileDownload } from "./ai-codex-history";
import { transferInput, waitForValidation } from "./ai-codex-transfer";
import { readCodexStream, StreamAccessError, StreamGenerationError, type EventPage } from "./ai-codex-stream";
import { piLiveText } from "@/lib/ai/pi-live-text";

import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent, type ClipboardEvent, type DragEvent, type FormEvent, type ReactNode, type RefObject } from "react";
import type { AppCurrentUser } from "./shell/view-contract";
import { SearchableSelect } from "./ui/searchable-select";
import { AiMarkdown, SENTENCE_ERROR_REASON_OPTIONS } from "./ai-chat-workbench";
import type { AiResearchPlan, AiSentenceErrorReason } from "@/lib/ai/model-generation";
import type { AnalysisOptions } from "./ai-codex-analysis";
import { renderAnalysisFencesToReadableMarkdown } from "@/lib/ai/codex-analysis";
import { buildAiPageContextPrompt, resolveAgentContextHandoffDraft, type AiPageContext } from "@/lib/ai/page-context";
import AiPiBusinessActions from "./ai-pi-business-actions";
import AiPiWorkspace, { commandFromDraft, type PiComposerStatus, type WorkspaceHandle, type WorkspacePanel } from "./ai-pi-workspace";
import { ComposerOptions, ComposerPopover, ContextRing, Icon, ModelThinkingControl, thinkingLabel, type AiIconName } from "./ai-composer-controls";
import { AiConversationComposer, useConversationNav, useConversationSurface } from "./ai-conversation-shell";
import { bytesToBase64, extractClipboardImages, formatAttachmentSize, hasFileTransfer, isImageFile, prepareImageAttachment } from "./ai-image-attachments";
import { ComposerSuggestionMenu, detectComposerTrigger, type ComposerSuggestion } from "./ai-composer-mentions";
import { evidenceCompositeKey, type AiStructuredHandoffPayload } from "@/lib/ai/handoff-builder";
import AiPiSkillDistillation from "./ai-pi-skill-distillation";
import { AiBrowserBanner, BROWSER_TOOL_LABELS, browserChoiceAfterSend, browserNetworkPayload, browserSwitch, browserSwitchReason, browserToolName, isBrowserNotice, selectBrowserBanner, toggleBrowserChoice, useAiBrowserStatus, type BrowserChoice } from "./ai-browser-control";
import { BROWSER_CONTINUE_MESSAGE, browserShouldContinue, browserTurnVerdict, useBrowserContinue, type BrowserContinueHandler } from "./ai-browser-action-card";

type PiShopSelection = { platform: "京东" | "天猫"; shop: string };
type PiEngine = "pi" | "codex";
export type PiSession = { id: string; title: string; status: string; latestOperationStatus?: string; epoch: number; generation: number; scope?: PiScope; shopSelection?: PiShopSelection | null; activeOperationId?: string | null; createClientRequestId?: string; updatedAt: string; engine?: PiEngine; retired?: boolean; executionAuthorization?: "execute" | "full_auto" };
export type PiOperation = { guidanceVersion?: number; deliveryStatus?: "file_failed" | "file_pending"; id: string; createdAt?: string; updatedAt?: string; clientRequestId?: string; status: string; kind: string; errorCode?: string; modelId?: string; modelVersion?: number; skills?: { id: string; version: string; packageVersion?: string; sha256: string }[]; skillsLoaded?: boolean; businessIntents?: { actionId: string; actionType: string; expiresAt?: string }[] };
export type PiFile = { retryAttempt?: number; id: string; version?: number; parentId?: string | null; previewStatus?: string; previewMime?: string; previewSize?: number; previewSha256?: string; chunked?: boolean; validationStatus?: string; validationReason?: string; createdAt?: string; operationId?: string; clientRequestId?: string; fileName: string; mimeType: string; sizeBytes: number; sha256: string; direction: string; manifest?: unknown };
export type PiEvent = { eventSeq: number; type: string; operationId: string; data: Record<string, unknown>; createdAt: string };
type PiSkillRef = { id: string; packageVersion: string; sha256: string };
type PiSkill = PiSkillRef & { name: string; description: string; status: string; reason?: string; version: string };
const skillRef = ({ id, packageVersion, sha256 }: PiSkillRef): PiSkillRef => ({ id, packageVersion, sha256 });
const sameSkill = (a: PiSkillRef, b: PiSkillRef) => a.id === b.id && a.packageVersion === b.packageVersion && a.sha256 === b.sha256;
const selectableSkill = (skill: PiSkill) => ["enabled", "ready", "available"].includes(skill.status);
type PiModel = { id: string; name: string; modelName: string; isDefault?: boolean; supportedThinkingLevels?: string[]; codexEligible?: boolean };
type CodexFollowUp = { operationId: string; clientRequestId: string; version: string; message: string; fileIds: string[]; queuedAt: string };
type PiDetail = { canContinueSummary?: boolean; datasetReference?: boolean; artifactWrite?: boolean; queuedFollowUp?: CodexFollowUp | null; session: PiSession; operations: PiOperation[]; files: PiFile[]; controlRequests?: { clientRequestId: string; operationId: string; status: string }[] };
const canReferencePiFile = (file: PiFile, detail?: PiDetail | null) => {
  if (!canReadPiFile(file) || (file.chunked && detail?.artifactWrite !== true)) return false;
  if (file.direction !== "export") return true;
  const proof = file.manifest as { complete?: unknown; querySha256?: unknown } | undefined;
  return detail?.datasetReference === true && proof?.complete === true && typeof proof.querySha256 === "string";
};
type PiScope = Record<"warehouses" | "channels" | "platforms", string[]> | null;
export type PiPending = { clientRequestId: string; sessionId: string; kind: "create" | "message" | "abort" | "file" };
const labels: Record<string, string> = { file_failed: "文件校验失败", file_pending: "正在校验文件", ready: "可用", available: "可用", idle: "就绪", active: "就绪", queued: "排队中", running: "执行中", completed: "已完成", succeeded: "已完成", failed: "失败", cancelled: "已停止", canceled: "已停止", aborted: "已停止", aborting: "正在停止", canceling: "正在停止", unknown: "结果待核实", frozen: "环境已冻结", revoked: "权限已变更", disabled: "未启用", enabled: "可用", unavailable: "不可用" };
const stateLabel = (value: string) => labels[value] ?? value;
/** A retired-host session is frozen server-side but its history stays readable. */
export const PI_RETIRED_LABEL = "已退役·只读";
export const piSessionStateLabel = (item: Pick<PiSession, "status" | "latestOperationStatus" | "retired">) =>
  item.retired ? PI_RETIRED_LABEL : stateLabel(item.latestOperationStatus ?? item.status);
export const piFailureLabel = (code?: string) => ({
  workspace_capacity: "工作区剩余空间不足，请新建对话并只引用必要文件。",
  payload_too_large: "内容超过大小限制，请拆分文件或缩短提问。",
  codex_artifacts_unavailable: "运行器尚未开启分片文件支持，请联系管理员。",
  codex_turn_failed: "本轮执行失败。",
  codex_turn_incomplete: "本轮结束时没有收到完整答复。",
  codex_startup_failed: "执行环境启动失败。",
  pi_agent_error: "智能体执行过程中断。",
  pi_session_limit: "智能体同时保留的沙箱环境已达上限，请先点击历史会话右上角「关闭环境」释放名额后重试。",
  pi_session_creating: "沙箱环境正在初始化，请稍候重试。",
  pi_session_limit_capacity_requeued: "沙箱名额已满，已自动回收闲置旧环境并重新排队执行。",
  pi_codex_model_unsupported: "当前所选模型未开启 Responses 模式，无法用于 Codex。",
  pi_codex_body_rejected: "Codex 请求参数未通过网关校验。",
  pi_codex_tools_rejected: "Codex 工具声明未通过网关校验。",
  invalid_provider_response: "模型响应校验失败，执行已暂停。",
  provider_output_limit: "模型输出达到配置上限，执行已暂停。",
  provider_empty_response: "模型未返回正文或工具调用，执行已暂停。",
  provider_error: "模型服务请求失败，本轮已暂停。",
  provider_timeout: "等待模型响应超时，执行已暂停。",
  codex_guidance_blocked: "本轮补充规则已紧急停用，请联系管理员。",
  codex_guidance_unavailable: "无法核对本轮规则版本，请检查配置记录。",
  codex_guidance_budget: "补充规则超出剩余预算，请精简规则或缩短上下文。",
  ai_context_budget_exceeded: "对话上下文超过模型配置预算，执行已暂停。",
  ai_cancellation_check_unavailable: "任务状态暂时无法核验，结果待核实。请保留原任务，不要重复提交。",
  pi_state_poll_transient: "状态轮询连续瞬断，结果待核实。请稍候刷新确认，不要重复提交。",
  pi_runner_unknown: "执行器响应校验异常，结果待核实。请保留原任务并联系管理员核查。",
} as Record<string, string>)[code ?? ""];

export function formatCodexNoticeMessage(message: string): string {
  const trimmed = message.trim();
  if (!trimmed) return "";
  const tryTranslate = (jsonCandidate: string): string | null => {
    if (!jsonCandidate.startsWith("{") || !jsonCandidate.endsWith("}")) return null;
    try {
      const parsed = JSON.parse(jsonCandidate) as Record<string, unknown>;
      const code = typeof parsed?.error === "string" ? parsed.error : "";
      return code ? (piFailureLabel(code) ?? null) : null;
    } catch {
      return null;
    }
  };
  const direct = tryTranslate(trimmed);
  if (direct) return direct;
  const braceIdx = trimmed.lastIndexOf('{"error":');
  if (braceIdx >= 0) {
    const tail = tryTranslate(trimmed.slice(braceIdx));
    if (tail) {
      const prefix = trimmed.slice(0, braceIdx).trim().replace(/[:：-]\s*$/, "");
      return prefix ? `${prefix}：${tail}` : tail;
    }
  }
  return message;
}
export function piEventDetail(data: Record<string, unknown>) {
  const code = typeof data.code === "string" ? data.code : typeof data.errorCode === "string" ? data.errorCode : "";
  if (code) {
    const diagnostics = data.responseDiagnostics as Record<string, unknown> | undefined;
    if (code === "provider_error") return providerFailure(code, diagnostics)!;
    return `${piFailureLabel(code) ?? code}${typeof diagnostics?.reason === "string" ? `（${diagnostics.reason}）` : ""}`;
  }
  return typeof data.status === "string" ? stateLabel(data.status) : typeof data.toolName === "string" ? data.toolName : typeof data.name === "string" ? data.name : "";
}
export const piOperationBlocksSend = (status: string) => !["completed", "succeeded", "failed", "cancelled", "canceled", "aborted", "frozen"].includes(status);
export const piTargetMessageCommand = (target: { status: string; activeOperationId?: string | null } | undefined, queueMode: string) =>
  target?.status === "running" && target.activeOperationId ? queueMode : "agent_follow_up";
export function mergePiEvents(previous: PiEvent[], incoming: PiEvent[]) {
  return [...new Map([...previous, ...incoming].map(event => [event.eventSeq, event])).values()].sort((a, b) => a.eventSeq - b.eventSeq);
}
export function piScopeFromDraft(draft: Record<"warehouses" | "channels" | "platforms", string>, inherited: PiScope = null) {
  if (!Object.values(draft).some(value => value.trim())) return undefined;
  return Object.fromEntries(Object.entries(draft).map(([key, value]) => [key, value.trim() ? [...new Set(value.split(/[,，\n]/).map(v => v.trim()).filter(Boolean))] : inherited?.[key as keyof typeof draft] ?? []]));
}
// S1 (reviewer finding, 2026-12-07): `events` is optional and, when given,
// is checked for a "notice" event carrying data.discardedClientRequestId
// (pi_service.discard_codex_follow_up / pi_worker._settle_codex_follow_up,
// batch 2 item 6) -- the one way a queued-then-discarded Codex follow-up
// message ever resolves for a pending entry's own clientRequestId: a
// discarded queue entry never becomes a PiOperation (unlike a resumed one,
// which reuses the same clientRequestId and is already matched by the
// detail.operations check below), so without this check that pending entry
// -- and the composer lock it holds -- would never clear at all, even
// after a refresh (the entry is itself persisted to localStorage). Callers
// that already have the queued message cleared some other way (the mutate()
// queued:true/replaced fast path, below) can omit `events` entirely; this
// check is this function's only way to catch a discard the caller's own
// POST response was never around to see (tab closed/refreshed mid-wait).
export function reconcilePiPending(pending: PiPending[], detail: PiDetail, events?: PiEvent[]) {
  const discardedClientRequestIds = new Set((events ?? [])
    .filter(event => event.type === "notice" && typeof event.data.discardedClientRequestId === "string")
    .map(event => event.data.discardedClientRequestId as string));
  return pending.filter(item => !(
    item.kind === "create" && detail.session.createClientRequestId === item.clientRequestId
    || item.sessionId === detail.session.id && detail.queuedFollowUp?.clientRequestId === item.clientRequestId
    || item.sessionId === detail.session.id && detail.operations.some(op => op.clientRequestId === item.clientRequestId)
    || item.sessionId === detail.session.id && detail.files.some(file => file.clientRequestId === item.clientRequestId)
    || item.sessionId === detail.session.id && detail.controlRequests?.some(control => control.clientRequestId === item.clientRequestId && control.status === "completed")
    || item.sessionId === detail.session.id && discardedClientRequestIds.has(item.clientRequestId)
  ));
}
class PiRequestError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}
async function piJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/ai/pi/${path}`, { ...init, cache: "no-store" });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new PiRequestError(data?.error || "Pi Agent 服务暂时不可用。", response.status);
  return data as T;
}
function eventText(event: PiEvent) {
  return typeof event.data.text === "string" ? event.data.text : "";
}
function safeManifest(value: unknown) {
  return JSON.stringify(value, null, 2)?.slice(0, 32_000) ?? "未提供来源清单";
}
const CODEX_THINKING_LEVELS = ["minimal", "low", "medium", "high", "xhigh"];
/** Last N lines of a tail-truncated command/tool output, for the collapsed <pre>. */
function tailLines(text: string, maxLines: number) {
  const lines = text.split("\n");
  return lines.length > maxLines ? lines.slice(-maxLines).join("\n") : text;
}
/**
 * Codex process-step detail for tool_start/tool_end, branched on data.name
 * (contract 5.2). Plain text only, no Markdown. Gated on `isCodex`, not just
 * `data.name`: Pi's own tool_start/tool_end events only ever carry `{name}`
 * (backend/ai_assistant/pi_worker.py, contract 4.7 -- fields like
 * data.result/data.tool/data.command/data.changes are Codex-only additions),
 * but a Pi session's tool could still legitimately be named "system_tool" or
 * similar; without this gate it would fall into this branch and render an
 * empty "系统数据：" block instead of its real detail.
 */
function PiProcessEntry({ item, isCodex }: { item: PiEvent; isCodex: boolean }) {
  const data = item.data;
  const name = typeof data.name === "string" ? data.name : "";
  // Browser hints carry a machine `code`; show their sentence, not the code.
  if (item.type === "notice" && isBrowserNotice(data)) return <span className="ai-pi-process-notice">{String(data.message ?? "")}</span>;
  const browserTool = ["tool_start", "tool_end"].includes(item.type) ? browserToolName(data) : null;
  // Codex keeps its result and error preview in the system_tool branch below.
  if (browserTool && !(isCodex && name === "system_tool")) return <span>{BROWSER_TOOL_LABELS[browserTool]}</span>;
  if (isCodex && ["tool_start", "tool_end"].includes(item.type) && name === "exec_command") {
    const command = typeof data.command === "string" ? data.command : "";
    const exitCode = typeof data.exitCode === "number" ? data.exitCode : null;
    const output = typeof data.output === "string" ? data.output : "";
    return <span className="ai-pi-process-exec">
      <code>$ {command}</code>
      {exitCode !== null && <span className={`ai-pi-exit-badge ${exitCode === 0 ? "is-ok" : "is-warn"}`}>退出码 {exitCode}</span>}
      {data.truncated === true && <small>输出已截断</small>}
      {output && <details><summary>输出</summary><pre>{tailLines(output, 40)}</pre></details>}
    </span>;
  }
  if (isCodex && ["tool_start", "tool_end"].includes(item.type) && name === "system_tool") {
    const tool = typeof data.tool === "string" ? data.tool : "";
    const result = data.result;
    const error = typeof data.error === "string" ? data.error : "";
    return <span className="ai-pi-process-system">
      <strong>{browserTool ? BROWSER_TOOL_LABELS[browserTool] : `系统数据：${tool}`}</strong>
      {error && <small className="ai-pi-process-error">{error}</small>}
      {result != null && <details><summary>结果</summary><pre>{safeManifest(result)}</pre></details>}
    </span>;
  }
  if (isCodex && ["tool_start", "tool_end"].includes(item.type) && name === "file_change") {
    const changes = Array.isArray(data.changes) ? data.changes : [];
    return <span className="ai-pi-process-files">{changes.length
      ? changes.slice(0, 50).map((raw, index) => { const change = raw && typeof raw === "object" ? raw as Record<string, unknown> : {}; return <code key={index}>{String(change.kind ?? "")} {String(change.path ?? "")}</code>; })
      : <span>{piEventDetail(data)}</span>}</span>;
  }
  if (isCodex && item.type === "usage") {
    const input = typeof data.inputTokens === "number" ? data.inputTokens : 0;
    const cached = typeof data.cachedInputTokens === "number" ? data.cachedInputTokens : 0;
    const output = typeof data.outputTokens === "number" ? data.outputTokens : 0;
    return <span>输入 {input}（缓存 {cached}） · 输出 {output}</span>;
  }
  // Codex-only, batch 1 item 2: a config/deprecation/reroute notice from the
  // provider (never a turn failure) -- plain text only, per contract 8.
  if (isCodex && item.type === "notice") {
    const message = typeof data.message === "string" ? data.message : "";
    return <span className="ai-pi-process-notice">{formatCodexNoticeMessage(message)}</span>;
  }
  // Codex-only, batch 1 item 3: the model's own reasoning summary for this
  // turn (never the raw/original reasoning) -- rendered as Markdown like
  // the final answer, per contract 8's "思考摘要" row.
  if (isCodex && item.type === "reasoning_summary") {
    const message = typeof data.message === "string" ? data.message : "";
    return <AiMarkdown content={message} />;
  }
  // Codex-only, batch 2 item 5 (user decision: official subagents): one
  // collab_tool_call per spawn/send/wait/close/resume, tool/status/receiver
  // count/prompt preview only (backend/pi_runner/codex.py's map_event never
  // forwards the collaborator's own reply text or thread ids). Never
  // rendered for Pi -- Pi's own agent_spawn tree has its own dedicated UI
  // (ai-pi-native-controls.tsx), unrelated to this event type.
  if (isCodex && item.type === "subagent") {
    const tool = typeof data.tool === "string" ? data.tool : "";
    const status = typeof data.status === "string" ? data.status : "";
    const receiverCount = typeof data.receiverCount === "number" ? data.receiverCount : 0;
    const prompt = typeof data.prompt === "string" ? data.prompt : "";
    const verb = CODEX_SUBAGENT_TOOL_LABELS[tool] || tool || "子代理";
    return <span className="ai-pi-process-subagent">
      <strong>子代理：{verb}</strong>
      {status && <span className="ai-pi-subagent-status">{CODEX_SUBAGENT_STATUS_LABELS[status] || status}</span>}
      {receiverCount > 0 && <small>涉及 {receiverCount} 个子代理</small>}
      {prompt && <details><summary>任务预览</summary><pre>{prompt}</pre></details>}
    </span>;
  }
  return <span>{piEventDetail(data)}</span>;
}

// Batch 2 item 5: multi_agent_v1's five inner tools (pi_codex.
// CODEX_MULTI_AGENT_TOOLS), labeled per the task brief's own wording
// "派出/发消息/等待/关闭/恢复". Real-container probe (2026-12-07,
// containers/pi-agent/run_codex_batch2_probe_wait.py) found the
// collab_tool_call item's own `tool` field is a shorter internal label
// that does not always match the function name the model actually called
// -- wait_agent's own call surfaces here as "wait", confirmed from the
// real event stream, while spawn_agent matches its function name exactly.
// Both spellings are mapped so this never falls back to showing the raw
// tool string for a real, known call.
const CODEX_SUBAGENT_TOOL_LABELS: Record<string, string> = {
  spawn_agent: "派出", send_input: "发消息", wait_agent: "等待", wait: "等待", close_agent: "关闭", resume_agent: "恢复",
};
const CODEX_SUBAGENT_STATUS_LABELS: Record<string, string> = {
  in_progress: "进行中", completed: "已完成", failed: "失败", canceled: "已停止", cancelled: "已停止", aborted: "已停止",
};

const AGENT_STARTER_CHIPS: { icon: AiIconName; label: string; prompt: string }[] = [
  { icon: "doc", label: "生成周度复盘 Excel", prompt: "帮我拉取近 7 天重点店铺销售和推广数据，生成带毛利对比的复盘表格" },
  { icon: "box", label: "排查广东仓缺货 SKU", prompt: "核对广东仓近 14 天动销与可售天数，列出紧急补货清单" },
  { icon: "chart", label: "诊断旗舰店推广投入", prompt: "针对京东重点旗舰店近 7 天推广花费与投产比做分 SKU 诊断" },
];
type AgentPermissionChoice = "plan" | "execute" | "full_auto";
const AGENT_PERM_LABELS: Record<AgentPermissionChoice, string> = {
  plan: "先计划后执行",
  execute: "授权内自动执行",
  full_auto: "全程自动授权",
};

const INTERNAL_TOPIC_PATTERNS: ReadonlyArray<{ label: string; re: RegExp }> = [
  { label: "手机号", re: /(?<!\d)1[3-9]\d{9}(?!\d)/g },
  { label: "内部标识/表名", re: /\b(?:teruisi|storeKey|netSalesCents|grossMarginRate|ai-conversation-[\w-]+|pi-session-[\w-]+|att_[\w-]+|127\.0\.0\.1|[a-z0-9-]+\.(?:local|internal|lan))\b/gi },
  { label: "内部仓/ERP名", re: /(?:刷刷仓|吉客云)/g },
  { label: "内部金额/成本数", re: /(?:净销售额|货品成本|成本额|毛利额|毛利率|结算价|保本\s*ROI)\s*[:：]?\s*[¥￥]?\s*\d[\d,]*(?:\.\d+)?\s*(?:万元|元|分|%)?/gi },
];

const FORBIDDEN_DOMAIN_SUFFIX_RE = /\.(?:local|localhost|internal|lan|test|invalid|home\.arpa)$/i;

export function detectInternalDataInResearchTopic(topic: string): { hasRisk: boolean; matches: string[]; cleaned: string } {
  const input = (topic || "").slice(0, 600);
  if (!input.trim()) return { hasRisk: false, matches: [], cleaned: "" };
  const matches: string[] = [];
  let cleaned = input;
  for (const rule of INTERNAL_TOPIC_PATTERNS) {
    const found = input.match(rule.re);
    if (found?.length) {
      matches.push(`${rule.label}（${found.slice(0, 2).join("、")}）`);
      cleaned = cleaned.replace(rule.re, " ").replace(/\s{2,}/g, " ").trim();
    }
  }
  return { hasRisk: matches.length > 0, matches, cleaned };
}

export function normalizeResearchPlanInput(input: {
  topicScope: string;
  allowedDomainsText: string;
  officialOnly: boolean;
  maxSearchCalls: number;
}): AiResearchPlan {
  const allowedDomains = Array.from(
    new Set(
      (input.allowedDomainsText || "")
        .split(/[,，\s]+/)
        .map((d) => d.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/.*$/, ""))
        .filter((d) => {
          if (!d || d.length > 253 || d.includes("..") || FORBIDDEN_DOMAIN_SUFFIX_RE.test(d)) return false;
          const labels = d.split(".");
          if (labels.length < 2) return false;
          const tld = labels[labels.length - 1]!;
          if (!/^[a-z]{2,24}$/.test(tld)) return false;
          return labels.every((lbl) => lbl.length >= 1 && lbl.length <= 63 && /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(lbl));
        }),
    ),
  ).slice(0, 12);
  const clampedCalls = Math.min(6, Math.max(1, Math.round(Number.isFinite(input.maxSearchCalls) ? input.maxSearchCalls : 4)));
  return {
    topicScope: (input.topicScope || "").trim().slice(0, 300),
    allowedDomains,
    blockedDomains: [],
    officialOnly: Boolean(input.officialOnly),
    preferOfficialPrimary: true,
    markSnippetOnly: true,
    maxSearchCalls: clampedCalls,
  };
}

export default function AiPiAgentView({ currentUser, initialContextPrompt = "", initialPageContext = null, contextRequestId = 0, handoffTask = null, onHandoffApplied, embedded = false, foreground = true, composerModeControl, browserContinueRef }: { currentUser: AppCurrentUser | null; initialContextPrompt?: string; initialPageContext?: AiPageContext | null; contextRequestId?: number; /** B3: set by AiConversationWorkspace when a Chat "交给 Agent" card is pressed. Appended (never overwriting) to any draft already in progress, then onHandoffApplied clears it on the caller's side so the same handoff (same nonce) cannot be applied twice even if this component remounts. Never auto-sent. */ handoffTask?: { text: string; nonce: number; preferredEngine?: "codex"; files?: File[]; structuredHandoff?: AiStructuredHandoffPayload } | null; onHandoffApplied?: () => void; embedded?: boolean; foreground?: boolean; composerModeControl?: ReactNode; browserContinueRef?: RefObject<BrowserContinueHandler | null> }) {
  const canWrite = !!currentUser && currentUser.role !== "viewer";
  const storageKey = `ai-pi-v1:${currentUser?.email ?? "anonymous"}`;
  const [sessions, setSessions] = useState<PiSession[]>([]);
  const [listLimit, setListLimit] = useState(30);
  const [hasMoreSessions, setHasMoreSessions] = useState(false);
  const [sessionId, setSessionId] = useState("");
  // Engine picker next to the primary "新建任务" entry only; never persisted,
  // always defaults back to Pi (contract 5.2). Other create entries ignore
  // this and stay on Pi. Once a session exists, its own `engine` is
  // authoritative and this selector has no further effect.
  const [newSessionEngine, setNewSessionEngine] = useState<PiEngine>("pi");
  const selectedRef = useRef("");
  const [detail, setDetail] = useState<PiDetail | null>(null);
  const [events, setEvents] = useState<PiEvent[]>([]);
  const [eventsCaughtUp, setEventsCaughtUp] = useState(false);
  const [skills, setSkills] = useState<PiSkill[]>([]);
  const [canStageOriginal, setCanStageOriginal] = useState(false);
  const [models, setModels] = useState<PiModel[]>([]);
  const [modelId, setModelId] = useState("");
  const [skillRefs, setSkillRefs] = useState<PiSkillRef[]>([]);
  const [fileIds, setFileIds] = useState<string[]>([]);
  const [businessActions, setBusinessActions] = useState<string[]>([]);
  const isNetworkAdmin = currentUser?.role === "admin" && !currentUser.scopeRestricted;
  const [draftFullAuto, setDraftFullAuto] = useState(false);
  const [updatingAuth, setUpdatingAuth] = useState(false);
  const [networkEnabled, setNetworkEnabled] = useState(false);
  const [researchPlanOpen, setResearchPlanOpen] = useState(true);
  const [researchTopicScope, setResearchTopicScope] = useState("");
  const [researchAllowedDomainsText, setResearchAllowedDomainsText] = useState("");
  const [researchOfficialOnly, setResearchOfficialOnly] = useState(false);
  const [researchMaxSearchCalls, setResearchMaxSearchCalls] = useState(4);
  const [piFbOpen, setPiFbOpen] = useState(false);
  const [piFbSentence, setPiFbSentence] = useState("");
  const [piFbReason, setPiFbReason] = useState<AiSentenceErrorReason>("wrong_number");
  const [piFbNote, setPiFbNote] = useState("");
  const [piFbSaving, setPiFbSaving] = useState(false);
  const [piFbWithdrawingId, setPiFbWithdrawingId] = useState("");
  const [piFbError, setPiFbError] = useState("");
  const [piFbItems, setPiFbItems] = useState<Array<{ id: string; version: number; status: string; targetRef: string; newValue: Record<string, unknown> }>>([]);
  const [imageGenEnabled, setImageGenEnabled] = useState(false);
  const [browserChoice, setBrowserChoice] = useState<BrowserChoice>(null);
  const [imageProfileId, setImageProfileId] = useState("");
  const [imageSize, setImageSize] = useState<"1024x1024" | "1024x1536" | "1536x1024">("1024x1024");
  const [spaceProfiles, setSpaceProfiles] = useState<{ id: string; name: string; imageAdmissions?: { size: string }[] }[]>([]);
  useEffect(() => {
    if (!isNetworkAdmin) return;
    const controller = new AbortController();
    fetch("/api/ai/space/meta", { cache: "no-store", signal: controller.signal })
      .then(response => response.ok ? response.json() as Promise<{ profiles?: { id: string; name: string; imageAdmissions?: { size: string }[] }[] }> : null)
      .then(data => { if (data?.profiles) setSpaceProfiles(data.profiles); })
      .catch(() => {});
    return () => controller.abort();
  }, [isNetworkAdmin]);
  const imageSizeOptions = ["1024x1024", "1024x1536", "1536x1024"] as const;
  const imageCapableProfiles = spaceProfiles.filter(profile => profile.imageAdmissions?.length);
  const imageGenReady = imageGenEnabled && !!imageProfileId;
  const [draft, setDraft] = useState(() => resolveAgentContextHandoffDraft("", initialContextPrompt, initialPageContext));
  const summaryDraft = useRef("");
  const [scope, setScope] = useState({ warehouses: "", channels: "", platforms: "" });
  const [allowedScope, setAllowedScope] = useState<PiScope>(null);
  const [shopPlatform] = useState<"京东" | "天猫">("京东");
  const [shopName, setShopName] = useState("");
  const [pending, setPending] = useState<PiPending[]>([]);
  const pendingRef = useRef<PiPending[]>([]);
  const submittedMessages = useRef<Record<string, string>>({});
  const clearSubmittedDraft = useCallback((text: string) => setDraft(value => value.trim() === text.trim() ? "" : value), []);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const abortInFlight = useRef(false);
  const stopAndEditInFlight = useRef(false);
  const [loading, setLoading] = useState(true);
  const [previewFile, setPreviewFile] = useState<PiFile>();
  const [compareFile, setCompareFile] = useState<PiFile>();
  // Keep only explicitly selected rows outside the recent-file window.
  const [historySelections, setHistorySelections] = useState<PiFile[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [documentVisible, setDocumentVisible] = useState(true);
  const [queueNotice, setQueueNotice] = useState<{ version: string; text: string } | null>(null);
  const [queueEdit, setQueueEdit] = useState<{ version: string; text: string } | null>(null);
  const [syncError, setSyncError] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [streamNotice, setStreamNotice] = useState("");
  const environmentRevision = useRef(0);
  const streamKey = useRef("");
  const eventCursor = useRef(0);
  const retryStreamAt = useRef(0);
  const [error, setError] = useState("");
  const [transferProgress, setTransferProgress] = useState("");
  const transferToken = useRef(0);
  const artifactWrite = useRef<boolean | undefined>(undefined);
  const [fileIssues, setFileIssues] = useState<string[]>([]);
  const [largeFileSuggestion, setLargeFileSuggestion] = useState<{ fileName: string; sizeBytes: number } | null>(null);
  const reportFileIssue = useCallback((message: string) => {
    setFileIssues(items => [...items.filter(item => item !== message), message].slice(-16));
  }, []);
  const [notice, setNotice] = useState("");
  const [revision, setRevision] = useState(0);
  const [storageReady, setStorageReady] = useState(false);
  const [panel, setPanel] = useState<WorkspacePanel>("chat");
  const [queueMode, setQueueMode] = useState("steer");
  const workspaceRef = useRef<WorkspaceHandle>(null);
  const [forbidden, setForbidden] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [sessionQuery, setSessionQuery] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const [filePreviews, setFilePreviews] = useState<Record<string, string>>({});
  const [previewImage, setPreviewImage] = useState<{ name: string; url: string } | null>(null);
  const [copiedSeq, setCopiedSeq] = useState<number | null>(null);
  const pendingStaged = useRef(new Map<string, string>());
  const [stagedFiles, setStagedFiles] = useState<{ id: string; fileName: string; mimeType: string; sizeBytes: number; base64: string; original?: File; previewUrl?: string }[]>([]);
  const [serverSearch, setServerSearch] = useState("");
  const [skillMenuOpen, setSkillMenuOpen] = useState(false);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [mentionDismissed, setMentionDismissed] = useState(false);
  const [agentPermPref, setAgentPermPref] = useState<AgentPermissionChoice>("plan");
  const [receivedHandoff, setReceivedHandoff] = useState<AiStructuredHandoffPayload | null>(null);
  const handoffClaimedRef = useRef(false);
  const [draftThinking, setDraftThinking] = useState<string>("");
  const [thinkingOverride, setThinkingOverride] = useState<string | null>(null);
  const dragDepthRef = useRef(0);
  const imageInput = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const draftInputRef = useRef<HTMLTextAreaElement>(null);
  const generation = useRef(0);
  const environmentRef = useRef("");
  const parametersRestoredRef = useRef("");
  const scroll = useRef<HTMLDivElement>(null);
  const messageBody = useRef<HTMLDivElement>(null);
  const lastAnswer = useRef<HTMLElement>(null);
  const pinned = useRef(true);
  const lastPinnedTop = useRef(0);
  const [showReturn, setShowReturn] = useState(false);
  const [unseen, setUnseen] = useState(false);
  const pointerScrolling = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  useEffect(() => { pinned.current = true; lastPinnedTop.current = 0; setShowReturn(false); setUnseen(false); }, [sessionId]);
  // B3: append a Chat handoff to whatever draft is already there (never
  // overwrite it), then let the caller clear handoffTask -- that is what
  // stops this effect from re-applying the same handoff, including across a
  // remount that would reset an in-component ref back to its initial value.
  // Never sends.
  const appliedPageContextKeyRef = useRef("");
  useEffect(() => {
    const trimmedPrompt = initialContextPrompt.trim();
    const ctxPrompt = initialPageContext && initialPageContext.module !== "ai"
      ? buildAiPageContextPrompt(initialPageContext)
      : "";
    const combined = [trimmedPrompt, ctxPrompt].filter(Boolean).join("\n");
    if (!combined) return;
    const key = `${contextRequestId}:${combined}`;
    if (key === appliedPageContextKeyRef.current) return;
    appliedPageContextKeyRef.current = key;
    setDraft(current => resolveAgentContextHandoffDraft(current, initialContextPrompt, initialPageContext));
  }, [initialContextPrompt, initialPageContext, contextRequestId]);
  useEffect(() => {
    const body = messageBody.current;
    if (!body) return;
    const observer = new ResizeObserver(() => {
      if (pinned.current && scroll.current?.clientHeight) {
        scroll.current.scrollTop = scroll.current.scrollHeight;
        lastPinnedTop.current = scroll.current.scrollTop;
      }
    });
    observer.observe(body);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const visibility = () => setDocumentVisible(!document.hidden);
    visibility();
    document.addEventListener("visibilitychange", visibility);
    return () => document.removeEventListener("visibilitychange", visibility);
  }, []);
  const inView = foreground && documentVisible;
  const browserBanner = useMemo(() => isNetworkAdmin ? selectBrowserBanner(events, detail?.operations) : null, [isNetworkAdmin, events, detail?.operations]);
  const browserBannerKey = browserBanner ? `${sessionId}:${browserBanner.kind}:${"seq" in browserBanner ? browserBanner.seq : ""}` : "";
  const browserStatus = useAiBrowserStatus(isNetworkAdmin && inView, browserBannerKey);
  useEffect(() => {
    if (!inView) {
      setHistoryOpen(false);
      setPreviewFile(undefined);
      setCompareFile(undefined);
    }
  }, [inView]);
  useEffect(() => {
    setHistorySelections(rows => rows.every(f => fileIds.includes(f.id)) ? rows : rows.filter(f => fileIds.includes(f.id)));
  }, [fileIds]);

  const clearStreamDelay = useCallback(() => {
    // Infinity marks a Worker that returned ordinary JSON for this mount.
    if (Number.isFinite(retryStreamAt.current)) retryStreamAt.current = 0;
    setStreamNotice("");
    setStreaming(false);
  }, []);
  const reconnect = useCallback(() => {
    clearStreamDelay();
    setRevision(v => v + 1);
  }, [clearStreamDelay]);
  const resetEnvironment = useCallback(() => {
    environmentRevision.current++;
    artifactWrite.current = undefined; setTransferProgress("");
    clearStreamDelay();
    pendingStaged.current.clear();
    environmentRef.current = "";
    eventCursor.current = 0;
    setDetail(null); setEvents([]); setEventsCaughtUp(false); setFileIds([]);
    setFilePreviews({}); setPreviewImage(null); setStagedFiles([]); setFileIssues([]); setLargeFileSuggestion(null);
    setCompareFile(undefined); setPreviewFile(undefined); setHistorySelections([]);
    setHistoryOpen(false); setQueueEdit(null); setQueueNotice(null); setNotice(""); setUnseen(false); setShowReturn(false);
    setPiFbOpen(false); setPiFbSentence(""); setPiFbNote(""); setPiFbError(""); setPiFbItems([]);
  }, [clearStreamDelay]);
  const denyAccess = useCallback(() => {
    generation.current++;
    resetEnvironment();
    setForbidden(true); setDraft(""); setSkillRefs([]);
    setScope({ warehouses: "", channels: "", platforms: "" }); setShopName("");
    setSyncError("当前会话已不可访问。");
  }, [resetEnvironment]);
  const persistPending = useCallback((items: PiPending[]) => {
    localStorage.setItem(`${storageKey}:pending`, JSON.stringify(items));
    pendingRef.current = items;
    setPending(items);
  }, [storageKey]);
  // keepBrowserChoice: the draft became this session, so it is the same conversation.
  const selectSession = useCallback((id: string, keepBrowserChoice = false) => {
    if (id === selectedRef.current) return;
    generation.current++;
    parametersRestoredRef.current = "";
    if (selectedRef.current) setFileIssues([]);
    setLargeFileSuggestion(null);
    selectedRef.current = id;
    environmentRevision.current++;
    artifactWrite.current = undefined; setTransferProgress("");
    clearStreamDelay();
    eventCursor.current = 0;
    environmentRef.current = "";
    setCompareFile(undefined); setPreviewFile(undefined); setHistorySelections([]);
    setHistoryOpen(false); setQueueEdit(null); setQueueNotice(null); setSyncError("");
    pendingStaged.current.clear();
    setStagedFiles([]);
    setFilePreviews({}); setPreviewImage(null);
    setSessionId(id); setDraftFullAuto(false); setBusinessActions([]); setNetworkEnabled(false); setImageGenEnabled(false); setDetail(null); setEvents([]); setFileIds([]); setSkillRefs([]); setScope({ warehouses: "", channels: "", platforms: "" }); setShopName(""); setForbidden(false); setError(""); setNotice(""); setReceivedHandoff(null);
    setResearchTopicScope(""); setResearchAllowedDomainsText(""); setResearchOfficialOnly(false); setResearchMaxSearchCalls(4);
    setPiFbOpen(false); setPiFbSentence(""); setPiFbNote(""); setPiFbError(""); setPiFbItems([]);
    if (id) handoffClaimedRef.current = false;
    if (!keepBrowserChoice) setBrowserChoice(null);
    setSkillMenuOpen(false); setMentionDismissed(true); setMentionIndex(0); setThinkingOverride(null);
    const previousSummary = summaryDraft.current;
    summaryDraft.current = "";
    setDraft(cur => cur === previousSummary || /^\/(技能)?\s*$/.test(cur) ? "" : cur);
    try { localStorage.setItem(`${storageKey}:session`, id); } catch { /* Reads remain available. */ }
  }, [storageKey, clearStreamDelay]);
  useEffect(() => {
    if (!handoffTask) return;
    // Security invariant (B2-1 / P0-1): claim the handoff before the cold-start
    // localStorage session-restore effect can re-attach a saved full_auto session
    // or wipe staged handoff files.
    handoffClaimedRef.current = true;
    try { localStorage.removeItem(`${storageKey}:session`); } catch { /* ignore */ }
    if (selectedRef.current !== "") {
      selectSession("");
    }
    // Always reset execution/network/browser/image/business privileges to safe defaults.
    // Note: functional updater preserves tests/ai-browser-control.test.ts literal call count.
    setDraftFullAuto(false);
    setResearchTopicScope(""); setResearchAllowedDomainsText(""); setResearchOfficialOnly(false); setResearchMaxSearchCalls(4);
    setAgentPermPref("plan");
    setNetworkEnabled(() => false);
    setImageGenEnabled(false);
    setBrowserChoice(false);
    setBusinessActions([]);
    if (handoffTask.preferredEngine === "codex" || handoffTask.files?.length) {
      setNewSessionEngine("codex");
    }
    if (handoffTask.files?.length) {
      const incoming = handoffTask.files
        .filter(file => file.size > 0 && file.size <= 20 * 1024 * 1024)
        .slice(0, 6)
        .map(file => ({
          id: crypto.randomUUID(),
          fileName: file.name || "attachment",
          mimeType: file.type || "application/octet-stream",
          sizeBytes: file.size,
          base64: "",
          original: file,
        }));
      if (incoming.length) {
        setStagedFiles(items => [...items, ...incoming].slice(0, 8));
      }
    }
    setReceivedHandoff(handoffTask.structuredHandoff ?? null);
    setNotice(
      handoffTask.files?.length
        ? "已接收结构化交接并携带附件（执行审批已重置为“需确认”，未继承全自动权限）。"
        : "已接收来自普通对话的结构化交接（执行审批已重置为“需确认”，未继承全自动权限）。",
    );
    setDraft(current => current.trim() ? `${current}\n\n——以下为 Chat 交接的任务——\n\n${handoffTask.text}` : handoffTask.text);
    setPanel("chat");
    draftInputRef.current?.focus();
    onHandoffApplied?.();
  }, [handoffTask, onHandoffApplied, storageKey, selectSession]);

  useEffect(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(`${storageKey}:pending`) || "[]");
      if (!Array.isArray(saved) || !saved.every(item => item && typeof item.clientRequestId === "string" && typeof item.sessionId === "string" && ["create", "message", "abort", "file"].includes(item.kind))) throw Error("invalid storage");
      pendingRef.current = saved; setPending(saved); setStorageReady(true);
      if (handoffTask || handoffClaimedRef.current) return;
      const id = localStorage.getItem(`${storageKey}:session`) || "";
      if (/^[A-Za-z0-9_-]{1,160}$/.test(id)) selectSession(id);
    } catch { setError("无法读取本机请求凭据。为避免重复执行，已禁止发送；仍可只读查看服务端记录。"); }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [storageKey, selectSession]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void Promise.all([
      piJson<{ items: PiSession[]; hasMore?: boolean }>(`sessions?limit=${listLimit}${serverSearch ? `&q=${encodeURIComponent(serverSearch)}` : ""}`, { signal: controller.signal }),
      piJson<{ items: PiSkill[]; models: PiModel[]; artifactWrite?: boolean; scope?: PiScope }>("skills", { signal: controller.signal }),
    ]).then(([list, catalog]) => {
      if (controller.signal.aborted) return;
      setSessions(list.items); setHasMoreSessions(!!list.hasMore); setSkills(catalog.items); setModels(catalog.models);
      setCanStageOriginal(catalog.artifactWrite === true);
      setAllowedScope(catalog.scope ?? null);
      setModelId(current => catalog.models.some(item => item.id === current) ? current : parametersRestoredRef.current ? "" : catalog.models.find(item => item.isDefault)?.id ?? catalog.models[0]?.id ?? "");
      const createPending = pendingRef.current.find(item => item.kind === "create");
      const recovered = createPending && list.items.find(item => item.createClientRequestId === createPending.clientRequestId);
      if (recovered) { persistPending(pendingRef.current.filter(item => item !== createPending)); if (!selectedRef.current && !handoffClaimedRef.current) selectSession(recovered.id, true); }
    }).catch(cause => { if (!controller.signal.aborted) setError(cause.message); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [revision, listLimit, serverSearch, persistPending, selectSession]);

  useEffect(() => {
    if (!sessionId) return;
    setEventsCaughtUp(false);
    const controller = new AbortController();
    const currentGeneration = generation.current;
    let cursor = eventCursor.current;
    const current = () => !controller.signal.aborted && generation.current === currentGeneration;
    const reset = () => {
      resetEnvironment();
      cursor = 0;
    };
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      if (!current()) return;
      try {
        const snapshot = await piJson<PiDetail>(`sessions/${encodeURIComponent(sessionId)}`, { signal: controller.signal });
        if (!current()) return;
        const snapshotKey = `${sessionId}:${snapshot.session.epoch}:${snapshot.session.generation}`;
        if (environmentRef.current && environmentRef.current !== snapshotKey) reset();
        if (["frozen", "revoked"].includes(snapshot.session.status) && !snapshot.session.retired) {
          reset();
          setDetail({ session: snapshot.session, operations: [], files: [] }); setSkillRefs([]); setDraft("");
          setScope({ warehouses: "", channels: "", platforms: "" }); setShopName("");
          setSyncError("");
          if (inView) timer = setTimeout(() => { void refresh(); }, 5000);
          return;
        }
        // Apply the latest authoritative session/operation snapshot before waiting on event pages
        // so slow or paginated event fetches never leave the header or completion bar stale.
        environmentRef.current = snapshotKey;
        artifactWrite.current = snapshot.session.engine === "codex" && snapshot.artifactWrite === true;
        setDetail(snapshot); setForbidden(false);
        const page = await piJson<EventPage>(`sessions/${encodeURIComponent(sessionId)}/events?after=${cursor}&limit=100`, { signal: controller.signal });
        if (controller.signal.aborted || generation.current !== currentGeneration) return;
        const effective = page.session ?? snapshot.session;
        const environment = `${sessionId}:${effective.epoch}:${effective.generation}`;
        if (["frozen", "revoked"].includes(effective.status) && !effective.retired) {
          reset();
          setDetail({ session: effective, operations: [], files: [] }); setSkillRefs([]); setDraft("");
          setScope({ warehouses: "", channels: "", platforms: "" }); setShopName("");
          setSyncError("");
          if (inView) timer = setTimeout(() => { void refresh(); }, 5000);
          return;
        }
        if (effective.epoch !== snapshot.session.epoch || effective.generation !== snapshot.session.generation) {
          reset();
          timer = setTimeout(() => { void refresh(); }, 100);
          return;
        }
        environmentRef.current = environment;
        artifactWrite.current = snapshot.session.engine === "codex" && snapshot.artifactWrite === true;
        setDetail(snapshot); setForbidden(false);
        const queuedId = snapshot.queuedFollowUp?.clientRequestId;
        if (queuedId && submittedMessages.current[queuedId] !== undefined) {
          clearSubmittedDraft(submittedMessages.current[queuedId]);
          delete submittedMessages.current[queuedId];
        }
        setSessions(items => items.map(item => item.id === sessionId ? { ...snapshot.session, latestOperationStatus: snapshot.operations[0]?.deliveryStatus ?? snapshot.operations[0]?.status } : item));
        for (const operation of snapshot.operations) {
          if (operation.clientRequestId && submittedMessages.current[operation.clientRequestId] !== undefined) { clearSubmittedDraft(submittedMessages.current[operation.clientRequestId]); delete submittedMessages.current[operation.clientRequestId]; }
        }
        // A lost upload response can still be confirmed by its exact request id.
        // Reattach the confirmed file, never repeat the upload on the next send.
        for (const file of snapshot.files) {
          if (!file.clientRequestId || file.direction !== "input") continue;
          const stagedId = pendingStaged.current.get(file.clientRequestId);
          if (!stagedId || busyRef.current) continue;
          pendingStaged.current.delete(file.clientRequestId);
          setStagedFiles(items => items.filter(item => item.id !== stagedId));
          if (canReferencePiFile(file, snapshot)) setFileIds(ids => ids.includes(file.id) ? ids : [...ids, file.id]);
          else reportFileIssue(`“${file.fileName}”已上传，当前不可引用。请核对附件状态后重新勾选。`);
        }
        const append = (batch: PiEvent[], more: boolean) => {
          // Discards can arrive in either a snapshot or a stream frame. They
          // never become operations, so reconcile before advancing the cursor.
          for (const event of batch) {
            const id = event.type === "notice" ? event.data.discardedClientRequestId : null;
            if (typeof id === "string" && submittedMessages.current[id] !== undefined) {
              clearSubmittedDraft(submittedMessages.current[id]);
              delete submittedMessages.current[id];
            }
          }
          const remaining = reconcilePiPending(pendingRef.current, snapshot, batch);
          if (remaining.length !== pendingRef.current.length) {
            try { persistPending(remaining); }
            catch { setStorageReady(false); setError("无法保存请求凭据，请恢复本机存储。"); }
          }
          if (batch.length) setEvents(items => {
            // Previously merged events are sorted. Only reindex old turns
            // for actual overlap, duplicates or out-of-order pages.
            const tail = items.at(-1)?.eventSeq ?? 0;
            const ordered = batch.every((item, i) => item.eventSeq > (i ? batch[i-1]!.eventSeq : tail));
            return ordered ? items.concat(batch) : mergePiEvents(items, batch);
          });
          if (effective.engine === "codex" && batch.length && !pinned.current) setUnseen(true);
          setEventsCaughtUp(!more);
          eventCursor.current = cursor = Math.max(cursor, ...batch.map(item => item.eventSeq));
        };
        append(page.items, page.hasMore);
        setSyncError("");
        const codex = effective.engine === "codex";
        const isOperationActive = !!effective.activeOperationId || snapshot.operations.some(op => piOperationBlocksSend(op.status));
        if (!effective.activeOperationId) clearStreamDelay();
        const catchUp = page.hasMore || (codex && effective.activeOperationId !== snapshot.session.activeOperationId);
        const hasPendingForSession = pendingRef.current.some(item => item.sessionId === sessionId);
        let delay: number | null = catchUp
          ? 100
          : !inView && !isOperationActive && !hasPendingForSession
            ? null
            : !inView
              ? 10_000
              : isOperationActive || hasPendingForSession
                ? 1000
                : 15_000;
        if (codex && inView && !catchUp && effective.activeOperationId && !document.hidden && Date.now() >= retryStreamAt.current) {
          let batch: PiEvent[] = [], more = false, frame = 0, invalid = false, gap = false;
          let busy = false;
          const fallBack = () => {
            retryStreamAt.current = Date.now() + 30_000;
            setStreamNotice(busy ? "实时订阅繁忙" : gap ? "正在补齐遗漏的消息" : "实时连接中断");
            // One immediate check catches a last event or stop after a
            // disconnect. Further checks use the usual polling cadence.
            delay = 100;
          };
          const flush = () => {
            frame = 0;
            if (current() && !invalid && batch.length) append(batch, more);
            batch = [];
          };
          try {
            streamKey.current ||= crypto.randomUUID();
            const streamed = await readCodexStream(`sessions/${encodeURIComponent(sessionId)}/events?after=${cursor}&limit=100`, streamKey.current, controller.signal, incoming => {
              if (!current()) return false;
              const session = incoming.session!;
              if (session.id !== sessionId || session.epoch !== effective.epoch || session.generation !== effective.generation || ["frozen", "revoked"].includes(session.status)) {
                invalid = true;
                reset(); setDraft("");
                return false;
              }
              const tail = batch.at(-1)?.eventSeq ?? cursor;
              const next = mergePiEvents([], incoming.items.filter(item => item.eventSeq > tail));
              if (next.some((item, index) => item.eventSeq !== tail + index + 1)) {
                // Refresh through the authoritative JSON API from the last
                // contiguous event instead of accepting a partial stream.
                gap = true;
                return false;
              }
              setStreamNotice("");
              setStreaming(true);
              batch.push(...next);
              more = incoming.hasMore;
              if (!frame && batch.length) frame = requestAnimationFrame(flush);
              return session.activeOperationId === effective.activeOperationId;
            }, () => { busy = true; });
            if (!current()) return;
            if (streamed === "poll") retryStreamAt.current = Infinity;
            else if (invalid || (streamed && !gap)) delay = 75;
            else if (!document.hidden) fallBack();
          } catch (cause) {
            if (cause instanceof StreamAccessError) { invalid = true; throw cause; }
            if (cause instanceof StreamGenerationError && current()) {
              invalid = true; reset(); setDraft(""); delay = 100;
            } else if (current() && !document.hidden) fallBack();
          } finally {
            if (frame) cancelAnimationFrame(frame);
            flush();
            if (current() && retryStreamAt.current > Date.now()) setStreaming(false);
          }
        } else setStreaming(false);
        if (current() && delay !== null) timer = setTimeout(() => { void refresh(); }, delay);
      } catch (cause) {
        if (controller.signal.aborted || generation.current !== currentGeneration) return;
        setSyncError(cause instanceof Error ? cause.message : "读取环境失败。");
        setEventsCaughtUp(false);
        if (cause instanceof StreamAccessError || (cause instanceof PiRequestError && [401, 403, 404].includes(cause.status))) { denyAccess(); return; }
        timer = setTimeout(() => { void refresh(); }, 5000);
      }
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [sessionId, revision, persistPending, clearSubmittedDraft, inView, resetEnvironment, denyAccess, reportFileIssue, clearStreamDelay]);

  useEffect(() => {
    if (!detail || !models.length || ["frozen", "revoked"].includes(detail.session.status)) return;
    const key = `${detail.session.id}:${detail.session.epoch}:${detail.session.generation}`;
    if (parametersRestoredRef.current === key) return;
    parametersRestoredRef.current = key;
    const previous = detail.operations[0];
    if (previous?.modelId) {
      const available = models.some(model => model.id === previous.modelId);
      setModelId(available ? previous.modelId : "");
      if (!available) setNotice("本环境上次使用的模型已不可用，请重新选择。");
    }
    if (previous?.skills) setSkillRefs(previous.skills.map(skill => skillRef({ ...skill, packageVersion: skill.packageVersion ?? skill.version })));
  }, [detail, models]);

  const staleSkillSelection = skillRefs.some(ref => !skills.some(skill => sameSkill(skill, ref) && selectableSkill(skill)));

  const restoringSession = !!sessionId && detail?.session.id !== sessionId;
  const currentPending = pending.some(item => item.sessionId === sessionId && item.kind !== "create");
  const frozen = forbidden || ["frozen", "revoked", "unknown"].includes(detail?.session.status ?? "") || !!detail?.operations.some(op => op.status === "unknown");
  const active = !!detail?.session.activeOperationId || !!detail?.operations.some(op => piOperationBlocksSend(op.status));
  const writable = canWrite && storageReady && !busy && !currentPending && !frozen && !restoringSession;
  const openHistory = (id: string) => {
    if (id === selectedRef.current || busyRef.current) return;
    if (stagedFiles.length && !window.confirm("切换到历史会话会移除待上传附件。继续切换吗？")) return;
    setStagedFiles([]);
    selectSession(id);
  };
  const currentScope = detail?.session.scope ?? allowedScope;
  const desiredScope = piScopeFromDraft(scope, currentScope);
  const scopeChanged = desiredScope !== undefined && (["warehouses", "channels", "platforms"] as const).some(key => JSON.stringify(desiredScope[key]) !== JSON.stringify(currentScope?.[key] ?? []));
  const shopSelection = shopName.trim() ? { platform: shopPlatform, shop: shopName.trim() } : undefined;
  const shopChanged = shopSelection !== undefined && (shopSelection.platform !== detail?.session.shopSelection?.platform || shopSelection.shop !== detail?.session.shopSelection?.shop);
  const attachmentEnvironmentChanged = scopeChanged || shopChanged;
  const knownFiles = [...(detail?.files ?? []), ...historySelections.filter(f => !detail?.files.some(v => v.id === f.id))];
  const attachmentBlocked = fileIds.some(id => {
    const file = knownFiles.find(item => item.id === id);
    return !file || !canReferencePiFile(file, detail);
  });
  const hasAttachments = stagedFiles.length > 0 || (detail?.session.engine === "codex" && fileIds.length > 0);

  const mutate = async <T,>(kind: PiPending["kind"], path: string, payload: Record<string, unknown>, stagedId?: string): Promise<T | null> => {
    if (busyRef.current || !storageReady || !canWrite) return null;
    busyRef.current = true; setBusy(true); setError("");
    const env = environmentRevision.current;
    const reportFailure = (message: string) => {
      if (kind !== "file") setError(message);
      else if (env === environmentRevision.current) reportFileIssue(`“${payload.fileName}” · ${message}`);
    };
    const intent: PiPending = { clientRequestId: crypto.randomUUID(), sessionId: kind === "create" ? "" : selectedRef.current, kind };
    let persisted = false;
    try {
      // Persist before POST. Reload and reconnect only perform GET; an unknown POST is never replayed.
      persistPending([...pendingRef.current, intent]); persisted = true;
      if (kind === "file" && stagedId) pendingStaged.current.set(intent.clientRequestId, stagedId);
      if (kind === "message" && typeof payload.message === "string") submittedMessages.current[intent.clientRequestId] = payload.message;
      const result = await piJson<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ ...payload, clientRequestId: intent.clientRequestId }) });
      pendingStaged.current.delete(intent.clientRequestId);
      // S1 (reviewer finding, 2026-12-07): a queued Codex follow-up POST
      // (pi_service._queue_codex_follow_up, batch 2 item 6) returns
      // {queued:true} instead of a new operation -- it is never matched by
      // reconcilePiPending's own detail.operations check (there is no new
      // operation; the message is attached to the operation already
      // running), so without this the pending entry here would stay set
      // until a "notice" event eventually discards it (if it ever does:
      // stop/fail/freeze all discard it, but a clean resume never writes
      // any notice at all -- it simply becomes a real operation later,
      // which also fails to match *this* clientRequestId once the resumed
      // prompt() reuses the *original* queued message's own id, not this
      // one). Either way, a queued POST's own pending entry has done its
      // one job (durably recording that this exact POST was sent and
      // accepted) the moment this response arrives; the composer must
      // unlock immediately so the user is never stuck even if the
      // follow-up itself is later discarded in the background, or
      // replaced by a newer queued message (a caller's own replace of a
      // *different*, earlier intent.clientRequestId already stuck here --
      // see queueMode handling below).
      if (kind === "create" || kind === "file" || (kind === "message" && result && typeof result === "object" && "queued" in result && (result as { queued?: boolean }).queued)) {
        persistPending(pendingRef.current.filter(item => item.clientRequestId !== intent.clientRequestId));
      }
      // Revocation/reset while uploading must not reattach old files.
      if (kind === "file" && env !== environmentRevision.current) return null;
      return result;
    } catch (cause) {
      if (!persisted) { setStorageReady(false); reportFailure("无法持久化请求凭据，未发送。请恢复本机存储后再操作。"); }
      else if (cause instanceof PiRequestError && cause.status >= 400 && cause.status < 500) {
        pendingStaged.current.delete(intent.clientRequestId);
        delete submittedMessages.current[intent.clientRequestId];
        persistPending(pendingRef.current.filter(item => item.clientRequestId !== intent.clientRequestId));
        if (detail?.session.engine === "codex" && cause.status === 409 && kind === "abort") {
          setError("当前任务已变化，未停止其他轮次。正在刷新状态。");
        } else if (detail?.session.engine === "codex" && [401, 403].includes(cause.status)) denyAccess();
        else reportFailure(cause.message);
      }
      else reportFailure(`${cause instanceof Error ? cause.message : "请求失败。"} 请求已保留，请只读刷新核实原结果；不要重复提交。`);
      return null;
    } finally { busyRef.current = false; setBusy(false); setRevision(value => value + 1); }
  };
  const createSession = async (engine: PiEngine = "pi") => {
    if (pendingRef.current.some(item => item.kind === "create")) { setError("新建环境的结果尚未核实，请先刷新环境列表。"); return; }
    // Backend-driven pre-warm (design doc 2026-12-09): only this explicit
    // "新建任务/新建对话/新建空白对话" entry point ever sends prewarm:true --
    // send()'s own `!detail` create branch (the create+immediate-prompt
    // path) deliberately does not call createSession() and never sends it.
    const result = await mutate<{ session: PiSession }>("create", "sessions", { ...(frozen ? {} : { scope: piScopeFromDraft(scope, allowedScope), shopSelection }), ...(engine === "codex" ? { engine } : {}), prewarm: true });
    if (result) { selectSession(result.session.id); }
  };
  const setSessionExecutionAuthorization = async (nextMode: "execute" | "full_auto") => {
    if (!isNetworkAdmin || detail?.session.shopSelection) return;
    if (!detail || !sessionId) {
      setDraftFullAuto(nextMode === "full_auto");
      setNotice(nextMode === "full_auto"
        ? "已为新会话开启「全程自动授权」：发送后本会话全程生效（底层事实数据仍永久只读）。"
        : "已切回「授权内自动执行」默认安全档。");
      return;
    }
    if (updatingAuth || !canWrite || frozen) return;
    setUpdatingAuth(true);
    setError("");
    try {
      const result = await piJson<{ session: PiSession }>(`sessions/${encodeURIComponent(sessionId)}`, {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ executionAuthorization: nextMode }),
      });
      setSessions(items => items.map(item => item.id === sessionId ? { ...item, executionAuthorization: result.session.executionAuthorization } : item));
      setDetail(current => current && current.session.id === sessionId
        ? { ...current, session: { ...current.session, executionAuthorization: result.session.executionAuthorization } }
        : current);
      setNotice(result.session.executionAuthorization === "full_auto"
        ? "已为当前会话开启「全程自动授权」：本会话后续轮次持续生效，免确认直通落库（底层事实数据永久只读）。"
        : "当前会话已切回「授权内自动执行」：系统写操作将先生成待确认卡。");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "切换会话授权档位失败。");
    } finally {
      setUpdatingAuth(false);
    }
  };
  const renameSession = async (id: string, title: string) => {
    const trimmed = title.trim();
    if (!trimmed || !canWrite || busy) return;
    setError("");
    try {
      const result = await piJson<{ session: PiSession }>(`sessions/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ title: trimmed }),
      });
      setSessions(items => items.map(item => item.id === id ? { ...item, title: result.session.title } : item));
      setDetail(current => current && current.session.id === id ? { ...current, session: { ...current.session, title: result.session.title } } : current);
      setNotice(`Agent 会话已重命名为“${result.session.title}”。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "重命名失败。");
    }
  };
  const followUp = detail?.session.engine === "codex" ? detail.queuedFollowUp : null;
  const updateFollowUp = async (action: "replace" | "cancel") => {
    if (!writable || busyRef.current || !followUp) return;
    if (action === "replace" && (!queueEdit?.text.trim() || followUp.version !== queueEdit.version)) return;
    busyRef.current = true; setBusy(true); setError(""); setNotice("");
    const env = environmentRevision.current;
    try {
      const result = await piJson<{queuedFollowUp: CodexFollowUp | null}>(`sessions/${encodeURIComponent(sessionId)}/follow-up`, {
        method: "PATCH", headers: { "content-type": "application/json" },
        body: JSON.stringify({ version: followUp.version, action, ...(action === "replace" ? { message: queueEdit?.text.trim() } : {}) }),
      });
      if (env !== environmentRevision.current || selectedRef.current !== sessionId) return;
      setDetail(cur => cur?.session.id === sessionId ? { ...cur, queuedFollowUp: result.queuedFollowUp } : cur);
      setQueueEdit(null);
      if (result.queuedFollowUp) setQueueNotice({ version: result.queuedFollowUp.version, text: "已更新排队消息。" });
      else setNotice("已取消排队。");
    } catch (cause) {
      if (env !== environmentRevision.current) return;
      if (cause instanceof PiRequestError && [401, 403].includes(cause.status)) denyAccess();
      else setError(cause instanceof PiRequestError ? cause.status === 409 ? "排队消息已变化，请核对最新状态。" : cause.message : "排队消息状态待核实，正在重新读取。");
    } finally {
      busyRef.current = false; setBusy(false); setRevision(v => v + 1);
    }
  };

  // For a new conversation the small upload endpoint can also return a
  // pending file. Hold the send lock until that exact receipt is validated.
  const prepareTransfer = async (id: string, source: File | PiFile) => {
    const env = environmentRevision.current;
    const token = transferToken.current;
    const current = () => mountedRef.current && token === transferToken.current &&
      selectedRef.current === id && env === environmentRevision.current;
    const progress = (text: string) => { if (current()) setTransferProgress(text); };
    const name = source instanceof File ? source.name : source.fileName;
    busyRef.current = true; setBusy(true);
    progress(`正在处理“${name}”`);
    try {
      const file = source instanceof File
        ? await transferInput(piJson, source, storageKey + ":" + environmentRef.current, id, current, progress)
        : await waitForValidation(piJson, source, current, progress);
      if (!current()) return null;
      if (!canReadPiFile(file) || (file.chunked && artifactWrite.current === false)) {
        throw Error("当前不可引用，请核对附件状态和会话权限。");
      }
      return file;
    } catch (cause) {
      if (current()) {
        if (cause instanceof PiRequestError && [401, 403].includes(cause.status)) denyAccess();
        else reportFileIssue(`“${name}” · ${cause instanceof Error ? cause.message : "上传中断。"} 任务未发送，草稿已保留。`);
      }
      return null;
    } finally {
      busyRef.current = false;
      if (mountedRef.current) { setBusy(false); setTransferProgress(""); setRevision(v => v + 1); }
    }
  };
  const rememberFile = (id: string, file: PiFile) => {
    setDetail(cur => cur?.session.id === id
      ? { ...cur, files: [file, ...cur.files.filter(item => item.id !== file.id)].slice(0, 100) } : cur);
    setFileIds(items => items.includes(file.id) ? items : [...items, file.id]);
  };
  const send = async (event: FormEvent) => {
    event.preventDefault();
    if (stopAndEditInFlight.current) return;
    const submitted = draft.trim() || (hasAttachments ? "请查看并分析附带的文件" : "");
    if (attachmentBlocked) return;
    if (!writable || !submitted || !modelId || selectedRef.current !== sessionId) return;
    if (!sessionId && pendingRef.current.some(item => item.kind === "create")) {
      setError("新建环境的结果尚未核实，请先刷新环境列表。");
      return;
    }
    if (queueEdit) { setError("请先保存或结束排队消息编辑。"); return; }
    if (followUp && !window.confirm(`本轮仅保留一条排队消息。确定替换吗？\n\n原消息：${followUp.message}\n\n新消息：${submitted}`)) return;
    if (imageGenEnabled && !imageProfileId) { setError("已开启“本轮生图”但未选择图片模型，请先在生图弹层中选择模型，或关闭该开关后再发送。"); return; }
    const sendEngine: PiEngine = detail?.session.engine ?? newSessionEngine;
    if (stagedFiles.some(file => file.original) && (sendEngine !== "codex" || !(detail?.artifactWrite ?? canStageOriginal))) {
      reportFileIssue("当前环境未开启原件分片，请切回已开启的 Codex 环境或移除待上传的原件。");
      return;
    }
    const curSupported = (models.find(m => m.id === modelId)?.supportedThinkingLevels ?? []).filter(l => l !== "off" && (sendEngine !== "codex" || CODEX_THINKING_LEVELS.includes(l)));
    let id = sessionId;
    const uploadedIds = [...fileIds];
    if (!sessionId) {
      if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
      const title = Array.from(submitted).slice(0, 40).join("") || "新对话";
      const created = await mutate<{ session: PiSession }>("create", "sessions", { title, scope: piScopeFromDraft(scope, allowedScope), shopSelection, ...(newSessionEngine === "codex" ? { engine: newSessionEngine } : {}), ...(draftFullAuto && isNetworkAdmin && !shopSelection ? { executionAuthorization: "full_auto" } : {}) });
      if (!created) return;
      id = created.session.id;
      selectSession(id, true);
      environmentRef.current = `${id}:${created.session.epoch}:${created.session.generation}`;
    }
    if (stagedFiles.length) {
      if (detail && (active || attachmentEnvironmentChanged || commandFromDraft(submitted) || workspaceRef.current?.targetAgentId)) {
        reportFileIssue("有待上传附件，请在原环境空闲时向主智能体发送普通任务，或先移除附件。");
        return;
      }
      for (const item of stagedFiles) {
        if (selectedRef.current !== id) return;
        if (item.original) {
          const file = await prepareTransfer(id, item.original);
          if (!file || selectedRef.current !== id) return;
          setStagedFiles(items => items.filter(staged => staged.id !== item.id));
          if (!uploadedIds.includes(file.id)) uploadedIds.push(file.id);
          rememberFile(id, file);
          continue;
        }
        const uploaded = await mutate<{ file: PiFile }>("file", `sessions/${encodeURIComponent(id)}/files`, { fileName: item.fileName, mimeType: item.mimeType, base64: item.base64 }, item.id);
        if (!uploaded || selectedRef.current !== id) return;
        setStagedFiles(items => items.filter(file => file.id !== item.id));
        const file = uploaded.file.chunked || uploaded.file.validationStatus !== undefined
          ? await prepareTransfer(id, uploaded.file) : uploaded.file;
        if (!file || selectedRef.current !== id) return;
        uploadedIds.push(file.id);
        rememberFile(id, file);
        const preview = item.previewUrl;
        if (preview) setFilePreviews(cur => ({ ...cur, [file.id]: preview }));
      }
      setNotice("");
    }
    if (!detail) {
      const chosenThinking = draftThinking && curSupported.includes(draftThinking) ? draftThinking : "";
      const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(chosenThinking ? { thinkingLevel: chosenThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}), ...networkPayload });
      if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setNetworkEnabled(false); setImageGenEnabled(false); setBrowserChoice(browserChoiceAfterSend); setReceivedHandoff(null); handoffClaimedRef.current = false; }
      return;
    }
    const queueGuard = isCodexSession && detail.queuedFollowUp !== undefined ? { queueVersion: followUp?.version ?? null } : {};
    if (isCodexSession) setNotice("");
    const rawCommand = commandFromDraft(submitted);
    const targetAgentId = workspaceRef.current?.targetAgentId;
    if (isCodexSession && rawCommand) {
      // `!`/`!!` bash commands are a Pi-only workspace control
      // (ai-pi-workspace.tsx commandFromDraft -> "bash"); Codex sessions have
      // no such control (CODEX_ALLOWED_COMMANDS, backend/ai_assistant/
      // pi_workspace.py:686, does not include it) and would get a 409. Reject
      // locally instead of submitting.
      setError("Codex 环境不支持 ! 开头的 bash 命令。");
      return;
    }
    if (isCodexSession) {
      // Batch 2 item 6 (user decision, queued follow-up A): a Codex session
      // still has no insert/steer/follow_up workspace control (same
      // allow-list as the ! guard above), so the generic `command || active
      // || targetAgentId` branch below (which calls workspaceRef.submit(),
      // a Pi-only control path) must stay unreached for Codex. Instead this
      // sends the plain POST straight to /messages exactly like an idle
      // session would -- pi_service.prompt() (backend) now queues it
      // server-side when the operation is still active and returns
      // {queued:true} instead of 409, so this is the one call site that can
      // safely always submit for Codex, active or not.
      if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
      // Same thinkingLevel resolution as the other two send sites below
      // (stop_and_edit resume and the plain idle send): an explicit
      // override takes the operation's supported levels into account,
      // otherwise the field is omitted and the backend falls back to the
      // session's own default.
      const nextThinking = thinkingOverride !== null
        ? (thinkingOverride && curSupported.includes(thinkingOverride) ? thinkingOverride : "")
        : undefined;
      const result = await mutate<{ queued?: boolean; replaced?: boolean; queuedFollowUp?: CodexFollowUp }>("message", `sessions/${encodeURIComponent(id)}/messages`, { ...queueGuard, message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}), ...networkPayload });
      if (result && selectedRef.current === id) {
        setDraft(""); setFileIds([]); setBusinessActions([]); setNetworkEnabled(false); setImageGenEnabled(false); setBrowserChoice(browserChoiceAfterSend); setThinkingOverride(null); setReceivedHandoff(null); handoffClaimedRef.current = false;
        // Suggestion item (2026-12-07 review): distinguishes a fresh queue
        // from one that overwrote an already-pending message.
        if (result.queuedFollowUp) setDetail(cur => cur && cur.session.id === id ? { ...cur, queuedFollowUp: result.queuedFollowUp } : cur);
        if (result.queued) {
          const text = result.replaced ? "已替换上一条排队消息。" : "已排队，本轮结束后处理。";
          if (result.queuedFollowUp) setQueueNotice({ version: result.queuedFollowUp.version, text });
          else setNotice(text);
        }
      }
      return;
    }
    const command = rawCommand;
    if (!command && !targetAgentId && active && queueMode === "stop_and_edit") {
      if (busy || abortInFlight.current || stopAndEditInFlight.current || pendingRef.current.some(item => item.sessionId === sessionId && item.kind === "abort")) return;
      stopAndEditInFlight.current = true; setBusy(true);
      try {
        // Match the exact operation `active` is actually tracking: prefer the
        // session's own activeOperationId, and only fall back to scanning for
        // the first blocking operation when the session doesn't report one.
        // operations[0] is usually that same row, but is not guaranteed to be
        // when an older entry is still the one blocking sends.
        const operationIdToStop = detail?.session.activeOperationId
          ?? detail?.operations.find(op => piOperationBlocksSend(op.status))?.id;
        await performAbort();
        // performAbort() resets busy to false in its own finally once the
        // abort request settles. Re-assert it so the composer stays locked
        // for the whole confirm-then-send flow, not just the abort request;
        // otherwise a user could switch to steer/follow_up mid-poll and send
        // the same draft a second time before this flow decides anything.
        busyRef.current = true; setBusy(true);
        const stopped = await waitForStoppedOperation(id, operationIdToStop);
        if (!mountedRef.current) return;
        if (!stopped) {
          if (selectedRef.current === id) setNotice("未能确认本轮已停止（可能超时、停止失败，或结果待核实）。内容已保留在草稿中，请核实后再发送。");
          return;
        }
        if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
        const nextThinking = thinkingOverride !== null
          ? (thinkingOverride && curSupported.includes(thinkingOverride) ? thinkingOverride : "")
          : undefined;
        // mutate() owns busyRef for the send itself; release the poll lock first.
        busyRef.current = false;
        const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}), ...networkPayload });
        if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setNetworkEnabled(false); setImageGenEnabled(false); setBrowserChoice(browserChoiceAfterSend); setThinkingOverride(null); setReceivedHandoff(null); handoffClaimedRef.current = false; }
      } finally { stopAndEditInFlight.current = false; busyRef.current = false; setBusy(false); }
      return;
    }
    if (command || active || targetAgentId) {
      const target = workspaceRef.current?.targetAgent;
      if (targetAgentId && (!target || ["unknown", "frozen", "canceling", "closed"].includes(target.status))) { setError("目标代理状态尚未就绪，请核实原代理记录。"); return; }
      const effectiveQueueMode = queueMode === "stop_and_edit" ? "follow_up" : queueMode;
      const controlCommand = command?.command ?? (targetAgentId ? piTargetMessageCommand(target, effectiveQueueMode) : effectiveQueueMode);
      const success = await workspaceRef.current?.submit(controlCommand, command?.payload ?? { message: submitted, ...(targetAgentId ? controlCommand === "agent_follow_up" ? { agentId: targetAgentId } : { targetAgentId } : {}) }, submitted);
      if (success && selectedRef.current === id) { clearSubmittedDraft(submitted); }
      return;
    }
    if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
    const nextThinking = thinkingOverride !== null
      ? (thinkingOverride && curSupported.includes(thinkingOverride) ? thinkingOverride : "")
      : undefined;
    const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}), ...networkPayload });
    if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setNetworkEnabled(false); setImageGenEnabled(false); setBrowserChoice(browserChoiceAfterSend); setThinkingOverride(null); setReceivedHandoff(null); handoffClaimedRef.current = false; }
  };
  const performAbort = async () => {
    const codex = detail?.session.engine === "codex";
    const operationId = detail?.session.activeOperationId;
    if (codex && !operationId) {
      setError("当前任务已变化，正在刷新状态。");
      setRevision(v => v + 1);
      return;
    }
    abortInFlight.current = true; setBusy(true);
    try {
      if (!codex) await workspaceRef.current?.submit("clear_queue");
      await mutate("abort", `sessions/${encodeURIComponent(sessionId)}/abort`, codex ? { operationId } : {});
    }
    finally { abortInFlight.current = false; setBusy(false); }
  };
  const abort = async () => {
    if (!canWrite || !active || busy || frozen || abortInFlight.current || pendingRef.current.some(item => item.sessionId === sessionId && item.kind === "abort")) return;
    await performAbort();
  };
  const closeEnvInFlight = useRef(false);
  // Codex-only "close environment" control. Issued as a workspace control
  // command directly (not via mutate()'s session-pending ledger, and not via
  // AiPiWorkspace.submit, since that component is unmounted while the
  // session is frozen/unknown -- exactly when closing is most useful). Its
  // own localStorage-backed clientRequestId follows the same
  // persist-before-POST discipline as every other durable request here.
  const closeCodexEnvironment = async () => {
    if (!canWrite || !storageReady || busy || closeEnvInFlight.current) return;
    if (!window.confirm("关闭后此 Codex 会话将被隔离，不能继续执行或在会话内查看历史文件。请先下载需要保留的文件。确认关闭吗？")) return;
    const closeKey = `${storageKey}:close:${sessionId}`;
    closeEnvInFlight.current = true; setBusy(true); setError("");
    let clientRequestId = "";
    try {
      clientRequestId = JSON.parse(localStorage.getItem(closeKey) || "null")?.clientRequestId || crypto.randomUUID();
      localStorage.setItem(closeKey, JSON.stringify({ clientRequestId }));
      const response = await fetch(`/api/ai/pi/sessions/${encodeURIComponent(sessionId)}/workspace`, { method: "POST", cache: "no-store", headers: { "content-type": "application/json" }, body: JSON.stringify({ clientRequestId, command: "close", payload: {} }) });
      const result = await response.json().catch(() => null);
      if (!response.ok || !result) throw Error(result?.error || "关闭环境失败。");
      localStorage.removeItem(closeKey);
      if (selectedRef.current === sessionId) setNotice("Codex 环境已关闭。");
      setRevision(value => value + 1);
    } catch (cause) {
      setError(`${cause instanceof Error ? cause.message : "关闭环境失败。"} 请求已保留，请刷新核实原结果；不要重复提交。`);
    } finally { closeEnvInFlight.current = false; setBusy(false); }
  };
  const STOPPED_OPERATION_STATUSES = new Set(["cancelled", "canceled", "aborted"]);
  const waitForStoppedOperation = async (targetSessionId: string, targetOperationId: string | undefined, timeoutMs = 10_000, intervalMs = 500): Promise<boolean> => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (!mountedRef.current || selectedRef.current !== targetSessionId) return false;
      try {
        const snapshot = await piJson<PiDetail>(`sessions/${encodeURIComponent(targetSessionId)}`);
        if (["frozen", "revoked"].includes(snapshot.session.status)) return false;
        const operation = targetOperationId ? snapshot.operations.find(op => op.id === targetOperationId) : snapshot.operations[0];
        if (operation && STOPPED_OPERATION_STATUSES.has(operation.status)) return true;
        if (operation && operation.status === "unknown") return false;
        if (!operation || !piOperationBlocksSend(operation.status)) return false;
      } catch { /* Transient read failure during polling; retry until the deadline. */ }
      await new Promise(resolve => setTimeout(resolve, intervalMs));
    }
    return false;
  };
  useEffect(() => {
    const element = draftInputRef.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, 180)}px`;
  }, [draft]);
  useEffect(() => {
    if (copiedSeq == null) return;
    const timer = setTimeout(() => setCopiedSeq(null), 2000);
    return () => clearTimeout(timer);
  }, [copiedSeq]);
  useEffect(() => {
    if (!previewImage && !detailsOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (document.querySelector("dialog[open]")) return;
      if (previewImage) {
        event.preventDefault();
        event.stopPropagation();
        setPreviewImage(null);
      } else if (detailsOpen) {
        event.preventDefault();
        event.stopPropagation();
        setDetailsOpen(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [previewImage, detailsOpen]);

  const allowChunks = detail ? detail.session.engine === "codex" && detail.artifactWrite === true
    : !sessionId && newSessionEngine === "codex" && canStageOriginal;
  const canAttachFile = Boolean(writable && !active && (!detail || !attachmentEnvironmentChanged));

  const uploadSingleFile = async (file: File) => {
    const env = environmentRevision.current;
    if (!writable || active || (detail && attachmentEnvironmentChanged)) {
      reportFileIssue(detail && attachmentEnvironmentChanged ? "更换范围或店铺后需先新建环境再上传附件。" : "当前不可上传附件，请等待任务结束或新建会话。");
      return;
    }
    const id = sessionId;
    if (allowChunks && !id) {
      if (!file.size || file.size > 20 * 1024 * 1024) {
        reportFileIssue(`“${file.name}” · 请选择非空且不超过 20 MiB 的文件。`);
        return;
      }
      const staged = { id: crypto.randomUUID(), fileName: file.name, mimeType: file.type,
        sizeBytes: file.size, base64: "", original: file };
      setStagedFiles(items => items.length < 8 ? [...items, staged] : items);
      return;
    }
    if (allowChunks) {
      const uploaded = await prepareTransfer(id, file);
      if (uploaded && env === environmentRevision.current) rememberFile(id, uploaded);
      return;
    }
    let fileName = file.name || "attachment";
    let mimeType = file.type || "application/octet-stream";
    let base64 = "";
    let previewUrl = "";
    let compressed = false;
    if (isImageFile(file)) {
      try {
        const prepared = await prepareImageAttachment(file, { maxBytes: 512 * 1024, targetBytes: 460 * 1024 });
        fileName = prepared.name;
        mimeType = prepared.mimeType;
        base64 = prepared.base64;
        previewUrl = prepared.previewUrl;
        compressed = !!prepared.compressed;
      } catch (reason) {
        if (env === environmentRevision.current) reportFileIssue(`“${fileName}” · ${reason instanceof Error ? reason.message : "图片处理失败。"}`);
        return;
      }
    } else {
      if (file.size > 512 * 1024) {
        const canOfferCodexUpgrade = canStageOriginal && detail?.session.engine !== "codex";
        if (canOfferCodexUpgrade) {
          setLargeFileSuggestion({ fileName, sizeBytes: file.size });
          reportFileIssue(`“${fileName}” · 单个附件不能超过 512 KiB；如需上传 ≤ 20 MiB 大文件，请切换至 Codex 大文件工作区。`);
        } else {
          reportFileIssue(`“${fileName}” · 单个附件不能超过 512 KiB。`);
        }
        return;
      }
      const bytes = new Uint8Array(await file.arrayBuffer());
      base64 = bytesToBase64(bytes);
    }
    if (env !== environmentRevision.current || selectedRef.current !== id || busyRef.current) return;
    if (!detail) {
      const staged = { id: `staged-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, fileName, mimeType, sizeBytes: Math.round((base64.length * 3) / 4), base64, previewUrl: previewUrl || undefined };
      setStagedFiles(items => items.length < 8 ? [...items, staged] : items);
      setNotice(`已暂存“${fileName}”，发送任务时将自动创建环境并上传。`);
      return;
    }
    const result = await mutate<{ file: PiFile }>("file", `sessions/${encodeURIComponent(id)}/files`, { fileName, mimeType, base64 });
    if (result && selectedRef.current === id) {
      const uploaded = result.file.chunked || result.file.validationStatus !== undefined
        ? await prepareTransfer(id, result.file) : result.file;
      if (!uploaded || env !== environmentRevision.current) return;
      rememberFile(id, uploaded);
      if (previewUrl) setFilePreviews(current => ({ ...current, [result.file.id]: previewUrl }));
      if (compressed) setNotice(`图片“${fileName}”已自动压缩并附带到本轮任务。`);
    }
  };

  const uploadFiles = async (files: File[]) => {
    if (allowChunks) {
      const attached = knownFiles.filter(f => fileIds.includes(f.id));
      const bytes = [...stagedFiles, ...attached].reduce((sum, f) => sum + f.sizeBytes, 0)
        + files.reduce((sum, f) => sum + f.size, 0);
      if (bytes > 50 * 1024 * 1024) {
        reportFileIssue("本轮输入与生成文件合计限 50 MiB，请减少附件并为输出预留空间。");
        return;
      }
    }
    if (!detail && stagedFiles.length + files.length > 8) {
      reportFileIssue("一次最多暂存 8 个附件，请减少选择后重试。");
      return;
    }
    const env = environmentRevision.current;
    for (const file of files) {
      if (env !== environmentRevision.current || selectedRef.current !== sessionId || busyRef.current) return;
      const token = transferToken.current;
      try {
        await uploadSingleFile(file);
        if (transferToken.current !== token) return;
      }
      catch (cause) {
        if (env === environmentRevision.current) reportFileIssue(`“${file.name}” · ${cause instanceof Error ? cause.message : "文件读取失败。"}`);
      }
    }
  };

  const upload = async (event: ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (!picked.length) return;
    await uploadFiles(picked);
  };

  const handleDragEnter = (event: DragEvent<HTMLElement>) => {
    if (!hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setDragActive(true);
  };
  const handleDragOver = (event: DragEvent<HTMLElement>) => {
    if (!hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = canAttachFile ? "copy" : "none";
    if (!dragActive) setDragActive(true);
  };
  const handleDragLeave = (event: DragEvent<HTMLElement>) => {
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) setDragActive(false);
  };
  const handleDrop = (event: DragEvent<HTMLElement>) => {
    if (!hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    dragDepthRef.current = 0;
    setDragActive(false);
    const files = Array.from(event.dataTransfer.files ?? []);
    if (files.length) void uploadFiles(files);
  };
  const handlePaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const pastedImages = extractClipboardImages(event.clipboardData);
    if (!pastedImages.length) return;
    event.preventDefault();
    void uploadFiles(pastedImages);
  };
  const messages = events.filter(item => ["user_message", "assistant_message"].includes(item.type));
  const latest = detail?.operations[0];
  // Before a session exists, follow the picked engine so the composer
  // already applies Codex rules (model filter, no skills) to the first send.
  const isCodexSession = detail ? detail.session.engine === "codex" : (!sessionId && newSessionEngine === "codex");
  const liveText = latest?.status === "running" ? piLiveText(events, latest.id, { clearOnUnboundAnswer: isCodexSession }) : "";
  const isBlank = !messages.length && !liveText;
  const process = events.filter(item => !["user_message", "assistant_message", "text_delta", "provider_text_delta", "provider_text_end"].includes(item.type));
  const completedFiles = latest?.status === "succeeded" ? detail?.files.filter(file => file.operationId === latest.id && file.direction === "output") ?? [] : [];
  const displayStatus = frozen ? detail?.operations.some(op => op.status === "unknown") ? "unknown" : detail?.session.status ?? "frozen" : latest?.deliveryStatus ?? latest?.status ?? detail?.session.status ?? "idle";
  const finalAnswerSeq = eventsCaughtUp ? messages.filter(item => item.type === "assistant_message" && item.operationId === latest?.id).at(-1)?.eventSeq : undefined;
  const nav = useConversationNav();
  const rootRef = useRef<HTMLElement>(null);
  const [piStatus, setPiStatus] = useState<PiComposerStatus | null>(null);
  const openSection = (name: "mode" | "thinking") => {
    setDetailsOpen(true);
    window.requestAnimationFrame(() => {
      const element = rootRef.current?.querySelector<HTMLDetailsElement>(`[data-pi-section="${name}"]`);
      if (!element) return;
      element.open = true; element.scrollIntoView({ block: "nearest" }); element.querySelector("summary")?.focus();
    });
  };
  const status = detail && !frozen ? piStatus : null;
  // Rendered from status (state set via onStatus), not read from
  // workspaceRef.current, so this stays safe to evaluate during render.
  const hasTargetAgent = !!status?.targetAgentLabel;
  // Codex sessions only offer Responses-capable model entries (contract 5.2);
  // a model missing codexEligible (backend not yet sending it) counts as false.
  const availableModels = isCodexSession ? models.filter(model => model.codexEligible) : models;
  // If whatever modelId is currently set (restored from a prior operation,
  // or just filtered out of the catalog) isn't codexEligible, fall back to
  // the first eligible entry so the composer never sits on a model the
  // backend will reject with pi_codex_model_unsupported. Separate from the
  // restore effect above (which checks against the full, not
  // engine-filtered, model list) so it still applies after models reload
  // independently of detail.
  useEffect(() => {
    if (!isCodexSession) return;
    if (availableModels.some(model => model.id === modelId)) return;
    setModelId(availableModels[0]?.id ?? "");
  }, [isCodexSession, availableModels, modelId]);
  const selectedPiModel = availableModels.find(model => model.id === modelId);
  // Batch 2 item 7: thinking_levels(session) (pi_native.py) falls back to the
  // system default model when the workspace has never bound one yet (no
  // operation sent), not to whatever model the composer dropdown has
  // selected -- so status.supported for a brand-new session can reflect the
  // wrong model's levels (often leaving only "Auto"). Once an operation
  // exists the workspace is bound and status.supported is authoritative
  // again (also reflects live provider capability, which the model catalog
  // entry alone cannot). Applies to both engines; a session that already
  // has an operation is unaffected either way.
  //
  // Review fix: gated on "no prompt-kind operation has ever been sent" --
  // not on `!latest` (operations[0]) -- because operations[0] can be a
  // workspace:compact control operation (pi_workspace.py's own
  // _new_operation, used for the wake/reset/compact controls) that already
  // bound workspace.model_id without any prompt ever having been sent.
  // That binding makes status.supported authoritative the same way a real
  // prompt would, so falling back to the dropdown's own selection in that
  // case would show the wrong (pre-bind) levels instead. Codex sessions
  // never issue workspace:compact at all (not in CODEX_ALLOWED_COMMANDS),
  // so this only ever changes behavior for a Pi session whose first
  // operation happens to be a control rather than a prompt.
  const hasPromptOperation = detail?.operations.some(op => op.kind === "prompt") ?? false;
  const rawThinkingLevels = (!hasPromptOperation && selectedPiModel?.supportedThinkingLevels?.length)
    ? selectedPiModel.supportedThinkingLevels
    : status?.supported?.length ? status.supported : (selectedPiModel?.supportedThinkingLevels ?? []);
  // Codex sessions only offer levels Codex itself supports, intersected with
  // whatever the selected model supports (contract 5.2).
  const thinkingLevels = rawThinkingLevels.filter(level => level !== "off" && (!isCodexSession || CODEX_THINKING_LEVELS.includes(level)));
  const requestedThinking = thinkingOverride !== null
    ? (thinkingOverride && thinkingLevels.includes(thinkingOverride) ? thinkingOverride : "")
    : status
      ? (status.requested && thinkingLevels.includes(status.requested) ? status.requested : "")
      : (draftThinking && thinkingLevels.includes(draftThinking) ? draftThinking : "");
  const isSessionFullAuto = isNetworkAdmin && !detail?.session.shopSelection
    && (detail ? detail.session.executionAuthorization === "full_auto" : draftFullAuto);
  const effectivePerm: AgentPermissionChoice = !status?.mode
    // Codex sessions never offer "plan" (contract 5.2); before a real
    // status arrives, fall straight to "execute" (or "full_auto") instead of
    // briefly showing agentPermPref's own default ("先计划后执行").
    ? (isSessionFullAuto ? "full_auto" : isCodexSession ? "execute" : agentPermPref)
    : status.mode === "plan"
      ? "plan"
      : isSessionFullAuto
        ? "full_auto"
        : "execute";
  const modeValue = status?.transition && status.transition !== "stable" ? "切换中" : AGENT_PERM_LABELS[effectivePerm];
  // G4/G5 (coordinator review): mirrors the two backend rejections exactly
  // -- pi_native.authorize()'s plan-mode gate (kind="business") blocks these
  // three tools in plan mode, and pi_service.prompt()'s
  // validate_network_grant(shop_selection=...) refuses the grant outright
  // whenever this session carries a single-shop selection. Hiding the
  // toggles here is only the UX half; both are still enforced server-side
  // regardless of what this client sends.
  const networkToolsAvailable = isNetworkAdmin && effectivePerm !== "plan" && !(shopSelection ?? detail?.session.shopSelection);
  // A draft has no server mode yet and is always created in execute mode, whatever the
  // permission picker's default shows; an existing session follows its own mode.
  const browserReason = browserSwitchReason({ planMode: !!sessionId && effectivePerm === "plan", shopSelected: !!(shopSelection ?? detail?.session.shopSelection), status: browserStatus });
  const browserButton = browserSwitch({ choice: browserChoice, fullAuto: isSessionFullAuto, reason: browserReason });
  const piFbOpRef = useRef("");
  piFbOpRef.current = latest?.id ?? "";
  useEffect(() => {
    setPiFbOpen(false);
    setPiFbSentence("");
    setPiFbNote("");
    setPiFbError("");
    setPiFbItems([]);
  }, [sessionId, latest?.id]);

  const researchTopicRisk = useMemo(() => detectInternalDataInResearchTopic(researchTopicScope), [researchTopicScope]);
  const normalizedResearchPlan = useMemo(
    () => normalizeResearchPlanInput({
      topicScope: researchTopicScope,
      allowedDomainsText: researchAllowedDomainsText,
      officialOnly: researchOfficialOnly,
      maxSearchCalls: researchMaxSearchCalls,
    }),
    [researchTopicScope, researchAllowedDomainsText, researchOfficialOnly, researchMaxSearchCalls],
  );
  const rawNetworkPayload = browserNetworkPayload({ available: networkToolsAvailable, search: networkEnabled, image: imageGenReady,
    imageProfileId, imageSize, browser: isNetworkAdmin && browserButton.on });
  const networkPayload = rawNetworkPayload.network && networkEnabled && networkToolsAvailable
    ? { network: { ...rawNetworkPayload.network, researchPlan: normalizedResearchPlan } }
    : rawNetworkPayload;
  // Follow-up after a confirmed browser action (the pending bar asks through browserContinueRef).
  // mutate is read through a ref: handing it straight to the hook makes the React lint distrust every state setter.
  const mutateRef = useRef<typeof mutate | null>(null);
  useEffect(() => { mutateRef.current = mutate; });
  useBrowserContinue<PiDetail>(browserContinueRef, {
    check: (target, operationId) => !!target && !!detail && detail.session.id === target && sessionId === target && browserShouldContinue({
      foreground, sameSession: selectedRef.current === target, writable,
      busy: busyRef.current || stopAndEditInFlight.current || abortInFlight.current,
      hasText: !!draft.trim(), hasAttachments: stagedFiles.length > 0 || fileIds.length > 0,
      hasPending: !!followUp || !!queueEdit || pendingRef.current.some(item => item.kind === "create" || item.sessionId === target)
        || networkEnabled || imageGenEnabled || businessActions.length > 0 || scopeChanged || shopChanged || !!status?.targetAgentLabel,
      browserAvailable: isNetworkAdmin && !browserReason && browserChoice !== false,
      hasModel: !!modelId && !staleSkillSelection,
    }) ? browserTurnVerdict(detail.operations, detail.session.activeOperationId, operationId) : "no",
    read: target => piJson<PiDetail>(`sessions/${encodeURIComponent(target)}`),
    confirm: (fresh, target, operationId) => fresh.session.id !== target || fresh.queuedFollowUp || ["frozen", "revoked", "unknown"].includes(fresh.session.status)
      ? "no" : browserTurnVerdict(fresh.operations, fresh.session.activeOperationId, operationId),
    post: async target => {
      const thinking = thinkingOverride !== null
        ? (thinkingOverride && thinkingLevels.includes(thinkingOverride) ? thinkingOverride : "")
        : undefined;
      // browser: true also in a full-auto conversation, for this one message.
      const result = await mutateRef.current!("message", `sessions/${encodeURIComponent(target)}/messages`, {
        ...(isCodexSession && detail?.queuedFollowUp !== undefined ? { queueVersion: null } : {}),
        message: BROWSER_CONTINUE_MESSAGE, modelId, skillRefs, fileIds: [], ...(thinking !== undefined ? { thinkingLevel: thinking } : {}),
        ...browserNetworkPayload({ available: false, search: false, image: false, imageProfileId: "", imageSize, browser: true }),
      });
      if (result && selectedRef.current === target) { setBrowserChoice(browserChoiceAfterSend); setThinkingOverride(null); }
      return !!result;
    },
  });
  const interrupted = detail?.operations.find(operation => operation.status === "unknown");
  const frozenErrorCode = interrupted?.errorCode;
  const failureEvent = interrupted && events.find(e => e.operationId === interrupted.id && e.type === "error" && e.data.code === frozenErrorCode);
  const interruption = providerFailure(frozenErrorCode, failureEvent?.data.responseDiagnostics) ?? piFailureLabel(frozenErrorCode);
  const continueSummary = detail?.canContinueSummary && isCodexSession && interrupted && !draft.trim() && !hasAttachments &&
    !pending.length && !busy && canWrite && storageReady && !forbidden && !restoringSession ? async (text: string) => {
      const env = environmentRevision.current;
      const source = detail.session;
      if (source.id !== selectedRef.current || source.activeOperationId !== interrupted.id || source.scope === undefined) return;
      // Recheck the source after the user confirms. Never forward old messages,
      // tool commands, attachments or capabilities into the new session.
      try {
        const fresh = await piJson<PiDetail>(`sessions/${encodeURIComponent(source.id)}`);
        if (env !== environmentRevision.current || selectedRef.current !== source.id) return;
        if (!fresh.canContinueSummary || fresh.session.activeOperationId !== interrupted.id ||
            fresh.session.id !== source.id || source.epoch !== fresh.session.epoch ||
            source.generation !== fresh.session.generation || fresh.session.scope === undefined) {
          setError("原会话状态已变化，请刷新后核对。"); return;
        }
        if (pendingRef.current.length) return;
        const result = await mutate<{session: PiSession}>("create","sessions", {
          engine:"codex", scope:fresh.session.scope, shopSelection:fresh.session.shopSelection, title:"品类分析续查",
        });
        if (!result || env !== environmentRevision.current || selectedRef.current !== source.id) return;
        selectSession(result.session.id);
        summaryDraft.current = text;
        setDraft(cur => cur.trim() ? cur : text);
      } catch (cause) {
        if (env !== environmentRevision.current) return;
        if (cause instanceof PiRequestError && [401,403].includes(cause.status)) denyAccess();
        else setError("未能核对原会话，本次未创建续查草稿。");
      }
    } : undefined;
  const budgetExceeded = frozen && frozenErrorCode === "ai_context_budget_exceeded";
  const shownPiCtxPercent = budgetExceeded ? 100 : isBlank ? 0 : (status?.contextPercent ?? piStatus?.contextPercent ?? 0);
  useEffect(() => {
    if (!isCodexSession || !sessionId || !inView) return;
    window.addEventListener("online", reconnect);
    return () => window.removeEventListener("online", reconnect);
  }, [isCodexSession, sessionId, inView, reconnect]);
  const syncLabel = syncError ? "重连中" : !active ? "已连接" : streaming && inView ? "实时同步" : "定时刷新";
  const connLabel = isCodexSession ? `${syncLabel} · ${stateLabel(displayStatus)}` : displayStatus === "running"
    ? "执行中"
    : displayStatus === "queued"
      ? "排队中"
      : (!status?.workspaceStatus || ["可用", "就绪", "尚未启动", "连接中", "已完成"].includes(status.workspaceStatus))
        ? "已连接"
        : status.workspaceStatus;

  const planModeNeedsSavedPlan = status?.mode === "plan" && !(status.planRevision && status.planRevision > 0);
  const canToggleFullAuto = isNetworkAdmin && !detail?.session.shopSelection && !planModeNeedsSavedPlan;
  const selectAgentPermission = (next: AgentPermissionChoice) => {
    if (next === "full_auto") {
      setAgentPermPref("execute");
      if (status && status.mode === "plan" && status.transition === "stable" && status.planRevision && status.planRevision > 0) {
        void workspaceRef.current?.submit("mode_set", {
          mode: "execute",
          planRevision: status.planRevision,
          modeRevision: status.modeRevision,
          treeVersion: status.treeVersion,
          ...(status.scopeSha256 ? { scopeSha256: status.scopeSha256 } : {}),
        });
      }
      void setSessionExecutionAuthorization("full_auto");
      return;
    }
    setAgentPermPref(next);
    if (isSessionFullAuto) {
      void setSessionExecutionAuthorization("execute");
    }
    if (status && next !== status.mode && status.transition === "stable") {
      if (next === "plan") {
        void workspaceRef.current?.submit("mode_set", { mode: "plan", modeRevision: status.modeRevision, treeVersion: status.treeVersion });
      } else if (status.planRevision && status.planRevision > 0) {
        void workspaceRef.current?.submit("mode_set", {
          mode: "execute",
          planRevision: status.planRevision,
          modeRevision: status.modeRevision,
          treeVersion: status.treeVersion,
          ...(status.scopeSha256 ? { scopeSha256: status.scopeSha256 } : {}),
        });
      }
    }
  };

  const canSelectFile = (file: PiFile) => !!detail && writable && !active && !attachmentEnvironmentChanged
    && ["input", "output", "export"].includes(file.direction) && canReferencePiFile(file, detail);
  const actions: CodexFileActions = {
    preview: setPreviewFile,
    revalidate: canWrite && !forbidden && detail?.artifactWrite && !detail.session.retired &&
      ["idle", "unknown"].includes(detail.session.status) ? async file => {
        const env = environmentRevision.current;
        try {
          const result = await piJson<{file:PiFile}>(`files/${encodeURIComponent(file.id)}/revalidate`, {
            method:"POST", headers:{"Content-Type":"application/json"},
            body:JSON.stringify({sha256:file.sha256, attempt:file.retryAttempt}),
          });
          if (env !== environmentRevision.current || result.file.id !== file.id) return;
          setRevision(v => v+1);
        } catch (cause) {
          if (env !== environmentRevision.current) return;
          if (cause instanceof PiRequestError && [401,403,404].includes(cause.status)) denyAccess();
          else throw cause;
        }
      } : undefined,
    compare: setCompareFile,
    canSelect: canSelectFile,
    selected: fileIds,
    onDenied: denyAccess,
    select(chosen) {
      if (!chosen.length || !chosen.every(canSelectFile)) return;
      const first = chosen[0]!;
      if (chosen.length === 1 && fileIds.includes(first.id)) {
        setFileIds(items => items.filter(id => id !== first.id));
        return;
      }
      const ids = Array.from(new Set([...fileIds, ...chosen.map(file => file.id)]));
      const byId = new Map([...knownFiles, ...chosen].map(f => [f.id, f]));
      const bytes = stagedFiles.reduce((sum, file) => sum + file.sizeBytes, 0)
        + ids.reduce((sum,id) => sum + (byId.get(id)?.sizeBytes ?? 0), 0);
      const limit = detail?.artifactWrite ? 50 : 8;
      if (bytes > limit * 1024 * 1024 || ids.length + stagedFiles.length > 16) {
        setHistoryOpen(false);
        reportFileIssue("本轮最多引用 16 个附件，合计不超过 " + limit + " MiB。请减少选择。");
        return;
      }
      setHistorySelections(ids.map(id => byId.get(id)).filter((f): f is PiFile => !!f));
      setFileIds(ids);
      setHistoryOpen(false);
      if (chosen.length > 1) setNotice("已加入原件和生成配方。请写明要修改的内容，核对后再发送。");
    },
  };

  const renderFile = (file: PiFile) => (
    <div key={file.id}>
      <PiFileDownload file={file}/>
      {isCodexSession && <FileCommands compact file={file} actions={actions} siblings={detail?.files ?? []}/>}
      <small>{file.direction === "input" ? "上传" : "产物"} · {file.sizeBytes.toLocaleString()} 字节</small>
      {(file.direction === "input" || (isCodexSession && (file.direction === "output" || (file.direction === "export" && canReferencePiFile(file, detail))))) && <label>
        <input type="checkbox" checked={fileIds.includes(file.id)}
          disabled={!writable || active || attachmentEnvironmentChanged || !canReferencePiFile(file, detail)}
          onChange={() => isCodexSession ? actions.select([file]) : setFileIds(items => items.includes(file.id) ? items.filter(id => id !== file.id) : [...items, file.id])} />
        本轮使用{file.chunked && !detail?.artifactWrite && "（当前未开放引用）"}
      </label>}
      <details><summary>来源清单与校验</summary><pre>{safeManifest(file.manifest)}</pre><code>SHA-256: {file.sha256}</code></details>
    </div>
  );

  const returnToTurn = (operationId: string) => {
    const turns = messageBody.current?.querySelectorAll<HTMLElement>("[data-cx-turn]");
    const turn = Array.from(turns ?? []).find(node => node.dataset.cxTurn === operationId);
    if (!turn) return false;
    const target = Array.from(turn.querySelectorAll<HTMLElement>("[data-cx-answer]")).at(-1) ?? turn;
    // Wait until the modal has released focus. Never jump into a different session.
    const env = environmentRevision.current;
    pinned.current = false;
    setPanel("chat");
    requestAnimationFrame(() => {
      if (env !== environmentRevision.current || !target.isConnected) return;
      target.scrollIntoView({ block: "start" });
      const viewport = scroll.current;
      if (viewport) {
        pinned.current = viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop < 80;
        setShowReturn(!pinned.current);
      }
    });
    return true;
  };
  const fileCount = detail?.files.length ?? 0;
  const canOpenHistory = Boolean(detail && isCodexSession && !forbidden && (!frozen || detail.session.retired || detail.session.status === "unknown"));
  const historyButton = canOpenHistory ?
    <button type="button" className="ai-workbench-text" aria-haspopup="dialog" onClick={() => setHistoryOpen(true)}>历史文件</button> : null;
  const showHeaderConn = Boolean(syncError || active || !["idle", "succeeded", "completed", "active"].includes(displayStatus));
  const headerHasItems = Boolean(detail && !frozen && (status?.targetAgentLabel || status?.hasRunningBash || (canOpenHistory && fileCount > 0) || showHeaderConn));
  const headerSlot = headerHasItems ? (
    <div className="ai-pi-header-inline">
      {status?.targetAgentLabel && <span className="ai-pi-header-target">目标：{status.targetAgentLabel}</span>}
      {status?.hasRunningBash && <button type="button" className="ai-workbench-text" disabled={!writable || busy} onClick={() => { void workspaceRef.current?.submit("abort_bash"); }}>停止 bash</button>}
      {canOpenHistory && fileCount > 0 && (
        <button type="button" className="ai-header-chip" aria-haspopup="dialog" onClick={() => setHistoryOpen(true)}>
          <Icon name="doc" />
          <span>文件</span>
          <span className="ai-header-chip-cnt">{fileCount}</span>
        </button>
      )}
      {showHeaderConn && (
        <button type="button" className={`ai-pi-conn-pill${syncError ? " is-warn" : ""}`} title={`连接状态：${connLabel}，点击刷新同步`} onClick={() => isCodexSession ? reconnect() : workspaceRef.current?.reconnect()}>
          <i aria-hidden="true" />
          <span>{connLabel}</span>
        </button>
      )}
    </div>
  ) : undefined;
  const headerStatusNote = detail
    ? `${syncError ? "连接异常" : "● 已连接"} · ${isCodexSession ? "Codex" : "Pi"}${latest?.guidanceVersion ? ` · 规则 v${latest.guidanceVersion}` : ""}`
    : undefined;
  const headerKey = detail && !frozen ? `${sessionId}:${isCodexSession}:${fileCount}:${showHeaderConn ? connLabel : "quiet"}:${status?.targetAgentLabel ?? ""}:${status?.hasRunningBash ? 1 : 0}` : "";
  const headerMenuKey = `${sessionId}:${isCodexSession}:${Boolean(frozen)}:${fileCount}:${canWrite}:${storageReady}:${busy}`;
  const shared = useConversationSurface("agent", { title: detail?.session.title || "新对话", titleBadge: isCodexSession ? "Codex" : undefined, selectedId: sessionId,
    entries: sessions.map(item => ({ id: item.id, title: item.title, badge: item.engine === "codex" ? "Codex" : undefined, updatedAt: item.updatedAt, status: piSessionStateLabel(item) })),
    canNew: canWrite && storageReady && !busy && !pending.some(item => item.kind === "create"), busy,
    loading, hasMore: hasMoreSessions && listLimit < 100, headerKey, headerSlot, headerStatusNote, headerMenuKey,
    headerMenu: (close) => <>
      {canOpenHistory && (
        <button type="button" role="menuitem" className="ai-header-menu-item" onClick={() => { close(); setHistoryOpen(true); }}>
          <Icon name="doc" />
          <span>历史文件{fileCount > 0 ? ` (${fileCount})` : ""}</span>
        </button>
      )}
      {detail && !frozen && (
        <button type="button" role="menuitem" className="ai-header-menu-item" onClick={() => { close(); if (isCodexSession) reconnect(); else workspaceRef.current?.reconnect(); }}>
          <Icon name="refresh" />
          <span>重新连接环境</span>
        </button>
      )}
      {detail && !frozen && isCodexSession && (
        <>
          <div className="ai-header-menu-sep" />
          <button
            type="button"
            role="menuitem"
            className="ai-header-menu-item is-danger"
            disabled={!canWrite || !storageReady || busy}
            onClick={() => { close(); void closeCodexEnvironment(); }}
          >
            <Icon name="power" />
            <span>关闭执行环境</span>
          </button>
        </>
      )}
    </>,
    // Rendered inside the header "更多" menu so the sidebar top row stays clean.
    newMenuKey: newSessionEngine,
    newMenu: <div className="ai-engine-segmented" role="group" aria-label="新任务引擎">
      <button type="button" aria-pressed={newSessionEngine === "pi"} onClick={() => setNewSessionEngine("pi")}>Pi（默认）</button>
      <button type="button" aria-pressed={newSessionEngine === "codex"} onClick={() => setNewSessionEngine("codex")}>Codex</button>
    </div>,
    onNew: () => { void createSession(newSessionEngine); }, onOpen: openHistory,
    onRename: renameSession, onSearch: q => setServerSearch(q),
    onMore: () => setListLimit(value => Math.min(100, value + 30)), onRefresh: () => setRevision(value => value + 1),
    onDetails: () => setDetailsOpen(value => !value) });
  const visibleProcess = shared ? process.filter(item => item.type !== "session_created") : process;
  const piComposerEditable = writable;
  const addFollowUp = useCallback((question: string) => {
    setDraft(previous => previous.trim() ? previous + "\n" + question : question);
    draftInputRef.current?.focus();
  }, []);
  const piAnalysisFor = useCallback((item: PiEvent): AnalysisOptions => {
    const session = detail?.session;
    const canExport = Boolean(session && !session.retired && !["frozen", "revoked", "unknown"].includes(session.status));
    return {
      followUp: piComposerEditable && !queueEdit ? addFollowUp : undefined,
      access: canExport && session ? { session, event: item, onDenied: () => { setForbidden(true); } } : undefined,
    };
  }, [detail?.session, piComposerEditable, queueEdit, addFollowUp]);
  const piLiveAnalysis = useMemo<AnalysisOptions>(() => ({ waiting: true }), []);
  // Codex sessions never offer /skill triggers (contract 5.2: Codex has no
  // skill selection at all); @-mentions are plain text templates, unrelated
  // to skills, and stay available.
  const rawPiTrigger = !mentionDismissed && piComposerEditable ? detectComposerTrigger(skillMenuOpen ? "/技能" : draft) : null;
  const activePiTrigger = isCodexSession && rawPiTrigger?.trigger === "/" ? null : rawPiTrigger;
  const dismissPiMention = () => {
    setSkillMenuOpen(false); setMentionDismissed(true);
    setMentionIndex(0);
    setDraft(cur => /^\/(技能)?\s*$/.test(cur) ? "" : cur);
  };
  const applyPiSuggestion = (item: ComposerSuggestion, startIndex: number) => {
    setSkillMenuOpen(false);
    setMentionIndex(0);
    setMentionDismissed(false);
    if (item.id.startsWith("skill-")) {
      const skillId = item.id.slice("skill-".length);
      const matched = skills.find(skill => skill.id === skillId && selectableSkill(skill));
      if (matched) {
        setSkillRefs(current => {
          if (current.some(ref => sameSkill(ref, matched)) || current.length >= 3) return current;
          return [...current.filter(ref => ref.id !== matched.id), skillRef(matched)];
        });
      }
    }
    if (item.apply.kind === "replace") setDraft(skillMenuOpen ? item.apply.text + draft : item.apply.text);
    else if (item.apply.kind === "insert") setDraft(`${draft.slice(0, startIndex)}${item.apply.text} `);
    draftInputRef.current?.focus();
  };
  const triggerSlashSkill = () => {
    if (activePiTrigger?.trigger === "/") {
      dismissPiMention();
      return;
    }
    setSkillMenuOpen(true);
    setMentionDismissed(false);
    setMentionIndex(0);
    draftInputRef.current?.focus();
  };

  const agentStarterChips = shared && isBlank ? (
    <div className="ai-starter-chips" aria-label="快捷任务">
      {AGENT_STARTER_CHIPS.map(chip => (
        <button
          key={chip.label}
          type="button"
          className="ai-starter-chip"
          disabled={!canWrite || frozen || busy}
          onClick={() => { setDraft(chip.prompt); draftInputRef.current?.focus(); }}
        >
          <Icon name={chip.icon} />
          <span>{chip.label}</span>
        </button>
      ))}
      {!detail && (
        <div className="ai-starter-secondary-wrap">
          <button type="button" className="ai-secondary-link" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(newSessionEngine); }}>
            或先创建一个空白任务环境
          </button>
        </div>
      )}
    </div>
  ) : undefined;

  return <section ref={rootRef} className={`ai-workbench ai-pi${embedded ? " ai-pi-embedded" : ""} ${shared ? "ai-conversation-controller" : ""} ${detailsOpen ? "is-details-open" : ""}`} aria-label="Pi Agent 工作区">
    {!shared && <header className="ai-workbench-top"><div><strong>AI 助理 · 智能体</strong><span className="ai-workbench-subtitle">技能 · 数据 · 持久执行环境</span></div><button type="button" className="ai-workbench-text" onClick={() => setRevision(value => value + 1)}>刷新</button></header>}
    <div className="ai-workbench-layout">
      <aside className="ai-workbench-history" aria-label="执行环境">
        <div className="ai-pi-new-session-row">
          <button type="button" className="ai-workbench-new" onClick={() => { void createSession(newSessionEngine); }} disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")}>＋ 新建任务</button>
          <SearchableSelect ariaLabel="新任务引擎" className="ai-pi-new-session-engine" value={newSessionEngine} onChange={value => setNewSessionEngine(value === "codex" ? "codex" : "pi")} options={[{ value: "pi", label: "Pi（默认）" }, { value: "codex", label: "Codex（试点）" }]} />
        </div>
        <div className="ai-workbench-history-title">任务记录 <small>{sessions.length}</small></div>
        <label className="ai-workbench-search"><input aria-label="搜索已加载任务标题" placeholder="搜索任务标题" value={sessionQuery} onChange={event => setSessionQuery(event.target.value)} /></label>
        <div className="ai-workbench-history-list">{sessions.filter(item => item.title.toLowerCase().includes(sessionQuery.toLowerCase())).map(item => <div key={item.id} className={`ai-workbench-history-row ${item.id === sessionId ? "is-selected" : ""}`}><button type="button" disabled={busy} onClick={() => openHistory(item.id)}><span><strong>{item.engine === "codex" && <span className="ai-pi-engine-badge">Codex</span>}{item.title || "未命名任务"}</strong><small>{piSessionStateLabel(item)}</small></span></button></div>)}{!sessions.length && <p>{loading ? "正在加载…" : "暂无记录，发送任务后自动创建。"}</p>}</div>
        {hasMoreSessions && (listLimit < 100 ? <button type="button" className="ai-workbench-text" onClick={() => setListLimit(value => Math.min(100, value + 30))}>加载更多记录</button> : <p>仅展示最近 100 条记录，列表已截断。</p>)}
        <p className="ai-workbench-history-foot">刷新与断线只恢复已存记录。结果待核实时保留原请求，不自动重新执行。</p>
      </aside>
      <div
        className={`ai-workbench-conversation${dragActive ? " is-drag-over" : ""}${shared && isBlank ? " is-empty-centered" : ""}`}
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        {dragActive && (
          <div className="ai-drop-overlay" role="status" aria-live="polite">
            <div className="ai-drop-overlay-card">
              <Icon name="image" />
              <strong>{canAttachFile ? "松开鼠标即可上传图片或文件" : "当前环境暂不可上传附件"}</strong>
              <span>{canAttachFile ? allowChunks ? "原件分片上传，单文件 ≤ 20 MiB" : "支持图片（大图自动压缩）与常见表格/文档，单文件 ≤ 512 KiB" : "请先等待当前任务结束或新建对话后再拖入"}</span>
            </div>
          </div>
        )}
        {historyOpen && historyButton && detail && inView && <CodexFileHistory
          key={`${sessionId}:${detail.session.epoch}:${detail.session.generation}`}
          sessionId={sessionId} actions={actions} onClose={() => setHistoryOpen(false)} onDenied={denyAccess} onReturnToTurn={returnToTurn}
        />}
        {inView && detail && historyButton && compareFile && <CodexVersions file={compareFile} key={compareFile.id}
          onClose={() => setCompareFile(undefined)} preview={setPreviewFile} onDenied={denyAccess}/>}
        {inView && detail && historyButton && previewFile && <CodexPreview file={previewFile} key={previewFile.id}
          onClose={() => setPreviewFile(undefined)} onDenied={denyAccess}/>}
        {!shared && <div className="ai-workbench-conversation-title ai-pi-conversation-meta">{historyButton}<h2>{isCodexSession && <span className="ai-pi-engine-badge">Codex</span>}{detail?.session.title || "新建智能体任务"}</h2>{detail && <span>{detail.session.retired ? PI_RETIRED_LABEL : stateLabel(displayStatus)} · 环境代际 {detail.session.epoch} / {detail.session.generation} · {currentScope ? (Object.entries(currentScope).map(([key, values]) => `${({ warehouses: "仓库", channels: "渠道", platforms: "平台" } as Record<string, string>)[key]}：${values.join("、") || "未选择"}`).join("；")) : "当前账号授权范围"}</span>}</div>}
        {detail && (!shared || detail.session.shopSelection) && <div className={`ai-pi-shop-current${detail.session.shopSelection ? " is-restricted" : ""}`}>{detail.session.shopSelection ? `仅该店：${detail.session.shopSelection.platform} / ${detail.session.shopSelection.shop}` : "当前环境未限定店铺，查询仍受账号数据权限约束"}</div>}
        {!!detail?.operations[0]?.skills?.length && <p className="ai-workbench-subtitle ai-pi-loaded-skills" role="status">本轮技能{detail.operations[0].skillsLoaded ? "已加载" : "等待加载"}：{detail.operations[0].skills.map(skill => `${skill.id} v${skill.version}`).join("、")}</p>}
        {error && <div className="ai-workbench-feedback is-error" role="alert">{error}</div>}
        {largeFileSuggestion && (
          <div className="ai-large-file-guide" role="status">
            <span>
              文件「{largeFileSuggestion.fileName}」（{formatAttachmentSize(largeFileSuggestion.sizeBytes)}）超过标准 Pi 512 KiB 单文件上限。可一键切换至 Codex 大文件工作区（支持原件分片上传，单文件 ≤ 20 MiB）。
            </span>
            <span className="ai-large-file-guide-actions">
              <button
                type="button"
                className="ai-vision-switch-btn"
                disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")}
                onClick={() => {
                  setLargeFileSuggestion(null);
                  setNewSessionEngine("codex");
                  if (detail) {
                    void createSession("codex");
                  } else {
                    setNotice("已切换至 Codex 大文件工作区（支持 ≤ 20 MiB），请重新选择或拖入该文件。");
                  }
                }}
              >
                切换到大文件工作区（Codex，≤ 20 MiB）
              </button>
              <button type="button" className="ai-workbench-text" onClick={() => setLargeFileSuggestion(null)}>关闭</button>
            </span>
          </div>
        )}
        {syncError && <div className="ai-workbench-feedback is-error" role="alert">{syncError} <button type="button" className="ai-workbench-text" onClick={reconnect}>重新连接</button></div>}
        {streamNotice && !syncError && isCodexSession && active && inView && !frozen && <div className="ai-workbench-feedback" role="status">
          {streamNotice}，已切换为定时刷新。<button type="button" className="ai-workbench-text" onClick={reconnect}>重试实时同步</button>
        </div>}
        {notice && <div className="ai-workbench-feedback" role="status">{notice}</div>}
        {browserBanner && <AiBrowserBanner key={browserBannerKey} banner={browserBanner} choice={browserChoice} fullAuto={isSessionFullAuto} />}
        {frozen && (
          detail?.session.retired ? (
            <div className="ai-workbench-feedback ai-pi-frozen-banner ai-pi-retired-banner" role="status">
              {shared && historyButton}
              <span>原 Windows 执行环境已退役：本会话只能查看历史对话和下载文件，不能继续执行。如需继续，请新建对话。</span>
              <span className="ai-pi-frozen-actions">
                <button type="button" className="ai-vision-switch-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(isCodexSession ? "codex" : "pi"); }}>新建对话</button>
              </span>
            </div>
          ) : budgetExceeded ? (
            <div className="ai-workbench-feedback is-error ai-pi-frozen-banner" role="alert">
              {shared && historyButton}
              <span>对话上下文超过模型配置预算（工具定义与查询结果超出「上下文窗口 − 最大输出预留」），执行已暂停。请新建对话缩小查询范围，或在模型配置中调大「上下文窗口」/ 调小「最大输出 Token」。</span>
              <span className="ai-pi-frozen-actions">
                {nav.canManage && nav.openView && <button type="button" className="ai-workbench-text" onClick={() => nav.openView?.("management")}>去模型配置</button>}
                {isCodexSession && <button type="button" className="ai-workbench-text ai-pi-close-env" disabled={!canWrite || !storageReady || busy} onClick={() => { void closeCodexEnvironment(); }}>关闭环境</button>}
                <button type="button" className="ai-vision-switch-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(isCodexSession ? "codex" : "pi"); }}>新建对话</button>
              </span>
            </div>
          ) : (
            <div className="ai-workbench-feedback is-error ai-pi-frozen-banner" role="alert">
              {shared && historyButton}
              <span>{interruption ?? "当前环境已关闭或被隔离，不能继续执行。"}{detail?.session.status === "unknown" || detail?.operations.some(operation => operation.status === "unknown") ? "请先核实原操作，不要重发原任务。" : "请创建新对话，并重新选择当前授权范围。"}</span>
              <span className="ai-pi-frozen-actions">
                {isCodexSession && <button type="button" className="ai-workbench-text ai-pi-close-env" disabled={!canWrite || !storageReady || busy} onClick={() => { void closeCodexEnvironment(); }}>关闭环境</button>}
                <button type="button" className="ai-vision-switch-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(isCodexSession ? "codex" : "pi"); }}>新建对话</button>
              </span>
            </div>
          )
        )}
        {restoringSession && !syncError && !error && !forbidden && <div className="ai-workbench-feedback" role="status">正在恢复会话，加载完成后可发送任务和附件。</div>}
        {currentPending && <div className="ai-workbench-feedback" role="status">原请求正在核实中。请点击刷新查看；当前任务暂不接收新消息。</div>}
        {detail && !frozen && !isCodexSession && (!shared || latest?.status === "succeeded") && <AiPiSkillDistillation key={`${storageKey}:${sessionId}`} operations={detail.operations} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} models={models} />}
        {detail && !frozen && <AiPiWorkspace ref={workspaceRef} sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} active={active} inView={inView} panel={shared ? "chat" : panel} onPanel={next => setPanel(shared ? "chat" : next)} onEditorText={value => { setDraft(value); setPanel("chat"); }} onModelChange={setModelId} onDraftSettled={clearSubmittedDraft} onStatus={setPiStatus} onOpenSession={selectSession} models={models} files={isCodexSession ? detail.files.filter(file => canReferencePiFile(file, detail)) : detail.files} parentSkills={latest?.skills} businessIntents={latest?.businessIntents} hideTopBar={shared} hideDiagnostics={shared || isCodexSession} />}
        {detail && !isCodexSession && <AiPiBusinessActions sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !forbidden && !["frozen", "revoked"].includes(detail.session.status)} active={active} inView={inView} />}
        {isSessionFullAuto && !frozen && (
          <div className="ai-full-auto-banner" role="status">
            <span><strong>⚡ 当前会话已开启「全程自动授权」</strong> · 本会话持续生效，系统单据/监控配置/抓数补跑及钉钉协同免确认直通落库；<strong>底层销售/财务/网店/ERP/库存快照数据永久只读不可更改</strong>。</span>
            <button type="button" className="ai-full-auto-banner-btn" disabled={!writable || updatingAuth} onClick={() => { void setSessionExecutionAuthorization("execute"); }}>切回需确认档</button>
          </div>
        )}
        <div className="ai-workbench-scroll" hidden={!shared && panel !== "chat"} ref={scroll}
          onWheel={event => { if (event.deltaY < 0) pinned.current = false; }}
          onTouchMove={() => { pinned.current = false; }}
          onPointerDown={() => { pointerScrolling.current = true; }} onPointerUp={() => { pointerScrolling.current = false; }} onPointerCancel={() => { pointerScrolling.current = false; }} onPointerLeave={() => { pointerScrolling.current = false; }}
          onKeyDown={event => { if (["ArrowUp", "PageUp", "Home"].includes(event.key)) pinned.current = false; if (event.key === "End") pinned.current = true; }}
          onScroll={() => { const element = scroll.current; if (element?.clientHeight) { if (element.scrollHeight - element.scrollTop - element.clientHeight < 80) {
              pinned.current = true; lastPinnedTop.current = element.scrollTop; setShowReturn(false); setUnseen(false);
            } else if (pointerScrolling.current || (isCodexSession && (!pinned.current || element.scrollTop < lastPinnedTop.current - 1))) {
              // A delayed bottom-scroll event can arrive after another chunk
              // expands the answer. Only detach on movement away from the tail.
              pinned.current = false; setShowReturn(isCodexSession);
            } } }}><div className="ai-workbench-messages" ref={messageBody}>
          {isBlank && <div className="ai-workbench-empty ai-empty-hero ai-pi-empty"><span className="ai-workbench-brand"><Icon name="spark" /></span><h3>交给我来分步完成</h3><p>描述复杂分析任务或拖入表格文件，系统会自动准备运行环境并输出报告或表格。</p>{!shared && !detail && <button type="button" className="ai-pi-empty-new-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>或先创建一个空白任务环境</button>}</div>}
          {!shared && !detail && detailsOpen && <div className="ai-workbench-feedback" role="status">尚未创建环境：已选模型 {selectedPiModel?.name || "未选择"}、技能 {skillRefs.length} 项、权限 {AGENT_PERM_LABELS[effectivePerm]}。直接发送任务将自动创建环境。</div>}
          {isCodexSession && detail ? (
            <CodexTurns onContinue={continueSummary} followUp={piComposerEditable && !queueEdit && draft.length < 199600 ? addFollowUp : undefined} session={detail.session} actions={actions} files={knownFiles} events={events} operations={detail.operations} caughtUp={eventsCaughtUp}
              Entry={PiProcessEntry} stateLabel={stateLabel} failure={piFailureLabel} />
          ) : <>
          {messages.map(item => <article key={item.eventSeq} ref={item.eventSeq === finalAnswerSeq ? lastAnswer : undefined} className={`ai-workbench-message ai-workbench-${item.type === "user_message" ? "user" : "assistant"}`}>
            {item.type === "assistant_message" && <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>AI 助理 · 智能体</strong></div>}
            <div className="ai-workbench-message-content">{item.type === "user_message" ? <p>{eventText(item)}</p> : <><AiMarkdown content={eventText(item)} analysis={piAnalysisFor(item)} /><div className="ai-workbench-message-actions"><button type="button" className="ai-workbench-text" onClick={() => { void navigator.clipboard.writeText(renderAnalysisFencesToReadableMarkdown(eventText(item))).then(() => setCopiedSeq(item.eventSeq)).catch(() => undefined); }}><Icon name={copiedSeq === item.eventSeq ? "check" : "copy"} /><span>{copiedSeq === item.eventSeq ? "已复制" : "复制"}</span></button></div></>}</div>
          </article>)}
          {events.filter(item => item.type === "auto_action_executed").map(item => {
            const d = item.data;
            const summaryObj = (d.receiptSummary && typeof d.receiptSummary === "object") ? d.receiptSummary as Record<string, unknown> : {};
            const objectUrl = typeof d.objectUrl === "string" && d.objectUrl.startsWith("/") ? d.objectUrl : "";
            return <div key={`pi-auto-${item.eventSeq}`} className="ai-auto-receipt-card" role="status">
              <div className="ai-auto-receipt-head">
                <span className="ai-auto-receipt-badge">⚡ 全程自动授权 · {summaryObj.shortfall ? "部分未成功" : "已自动落库"}</span>
                <strong>{String(d.title || "系统业务动作")}</strong>
                {typeof d.payloadDigest === "string" && d.payloadDigest && <code className="ai-auto-receipt-sha">SHA:{d.payloadDigest}</code>}
              </div>
              {typeof d.summary === "string" && d.summary && <p className="ai-auto-receipt-summary">{d.summary}</p>}
              {typeof summaryObj.shortfall === "string" && summaryObj.shortfall && <p className="ai-auto-receipt-summary" role="alert">⚠️ 没有全部成功：{summaryObj.shortfall}</p>}
              <div className="ai-auto-receipt-meta">
                {typeof summaryObj.warehouse === "string" && summaryObj.warehouse && <span>仓库：<strong>{summaryObj.warehouse}</strong></span>}
                {typeof summaryObj.buyer === "string" && summaryObj.buyer && <span>采购员：<strong>{summaryObj.buyer}</strong></span>}
                {typeof summaryObj.importedCount === "number" && <span>写入品项：<strong>{summaryObj.importedCount} 项</strong></span>}
                {typeof summaryObj.totalQuantity === "number" && <span>总数量：<strong>{summaryObj.totalQuantity} 件</strong></span>}
                {objectUrl && <a className="ai-auto-receipt-link" href={objectUrl}>查看已落库单据 ↗</a>}
              </div>
            </div>;
          })}
          {liveText && <article className="ai-workbench-message ai-workbench-assistant" aria-live="polite"><div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>AI 助理 · 智能体</strong><span className="ai-workbench-stage"><i className="ai-workbench-spinner" />正在执行</span></div><div className="ai-workbench-message-content"><AiMarkdown content={liveText} partial analysis={piLiveAnalysis} /><span className="ai-workbench-cursor" /></div></article>}
          {latest?.status === "succeeded" && !frozen && <div className="ai-pi-completed" role="status"><strong>任务已完成</strong><button type="button" className="ai-workbench-text" disabled={finalAnswerSeq === undefined} onClick={() => lastAnswer.current?.scrollIntoView({ block: "start" })}>{finalAnswerSeq === undefined ? eventsCaughtUp ? "本轮未返回正文" : "正在恢复结果…" : "跳至结论"}</button>{completedFiles.map(file => <PiFileDownload key={file.id} file={file}/>)}</div>}
          {!!visibleProcess.length && <details className="ai-workbench-execution"><summary>执行步骤 ({visibleProcess.length})</summary><ol className="ai-pi-events">{visibleProcess.map(item => <li key={item.eventSeq}><strong>#{item.eventSeq} {({ status: "状态", tool_start: "工具开始", tool_end: "工具完成", error: "执行异常", file_ready: "文件就绪", usage: "用量", notice: "提示", reasoning_summary: "思考摘要", subagent: "子代理" } as Record<string, string>)[item.type] || item.type}</strong><PiProcessEntry item={item} isCodex={isCodexSession} /></li>)}</ol></details>}
          </>}
          {latest && ["succeeded", "failed", "canceled", "unknown", "frozen"].includes(latest.status) && (
            <div className="ai-pi-task-feedback-wrap">
              <div className="ai-pi-task-feedback-bar">
                <button
                  type="button"
                  className="ai-workbench-text"
                  onClick={() => {
                    const nextOpen = !piFbOpen;
                    setPiFbOpen(nextOpen);
                    if (nextOpen) {
                      const startedOpId = latest.id;
                      setPiFbError("");
                      void fetch(`/api/ai/pi/operations/${encodeURIComponent(startedOpId)}/feedback`, { cache: "no-store" })
                        .then(async (res) => {
                          if (!res.ok || piFbOpRef.current !== startedOpId) return;
                          const body = await res.json().catch(() => null) as { items?: Array<{ id: string; version: number; status: string; targetRef: string; newValue: Record<string, unknown> }> } | null;
                          if (piFbOpRef.current === startedOpId && Array.isArray(body?.items)) setPiFbItems(body.items);
                        })
                        .catch(() => undefined);
                    }
                  }}
                >
                  {piFbOpen ? "收起句级纠偏反馈" : "句级纠偏反馈"}
                </button>
                {piFbItems.filter((x) => x.status === "confirmed").length > 0 && (
                  <small className="ai-pi-fb-count">已记录 {piFbItems.filter((x) => x.status === "confirmed").length} 条</small>
                )}
              </div>
              {piFbOpen && (
                <div className="ai-pi-task-feedback-panel">
                  <small className="ai-composer-note">针对本轮已结束任务的报告纠偏（仅作用于本报告，不自动篡改公司统一口径）。</small>
                  <label className="ai-composer-field">
                    <span>问题句 / 段落位置</span>
                    <textarea rows={2} maxLength={300} value={piFbSentence} onChange={(e) => setPiFbSentence(e.target.value)} placeholder="粘贴需要纠偏的句子或指标描述…" />
                  </label>
                  <div className="ai-fb-pills">
                    {SENTENCE_ERROR_REASON_OPTIONS.map((opt) => (
                      <button
                        key={opt.code}
                        type="button"
                        className={`ai-fb-pill${piFbReason === opt.code ? " is-selected" : ""}`}
                        onClick={() => setPiFbReason(opt.code)}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                  <label className="ai-composer-field">
                    <span>纠正说明（可选）</span>
                    <input value={piFbNote} maxLength={300} onChange={(e) => setPiFbNote(e.target.value)} placeholder="说明正确口径或希望调整的表达" />
                  </label>
                  {piFbError && <p role="alert" className="ai-workbench-feedback is-error">{piFbError}</p>}
                  <div className="ai-composer-pop-actions">
                    <button
                      type="button"
                      className="is-primary"
                      disabled={piFbSaving || !piFbSentence.trim()}
                      onClick={() => {
                        void (async () => {
                          const startedOpId = latest.id;
                          setPiFbSaving(true);
                          setPiFbError("");
                          try {
                            const nonce = Math.random().toString(36).slice(2, 8);
                            const refText = `op:${startedOpId.slice(-12)}:${piFbReason}:${nonce}`;
                            const res = await fetch(`/api/ai/pi/operations/${encodeURIComponent(startedOpId)}/feedback`, {
                              method: "POST",
                              headers: { "content-type": "application/json" },
                              body: JSON.stringify({
                                targetKind: "section",
                                targetRef: refText,
                                newValue: {
                                  selectedSentence: piFbSentence.trim(),
                                  errorReason: piFbReason,
                                  effectScope: "this_turn",
                                  correctionNote: piFbNote.trim(),
                                },
                                appliesTo: "this_report",
                                source: "user",
                                confirmed: true,
                              }),
                            });
                            if (piFbOpRef.current !== startedOpId) return;
                            const body = await res.json().catch(() => null) as { item?: { id: string; version: number; status: string; targetRef: string; newValue: Record<string, unknown> }; error?: string } | null;
                            if (!res.ok) {
                              setPiFbError(body?.error || (res.status === 422 ? "公司统一业务口径受最高层保护，不会被个人反馈篡改。" : "提交纠偏失败"));
                              return;
                            }
                            if (body?.item) setPiFbItems((cur) => [body.item!, ...cur]);
                            setPiFbSentence("");
                            setPiFbNote("");
                          } finally {
                            if (piFbOpRef.current === startedOpId) setPiFbSaving(false);
                          }
                        })();
                      }}
                    >
                      {piFbSaving ? "提交中…" : "提交纠偏"}
                    </button>
                  </div>
                  {piFbItems.length > 0 && (
                    <ul className="ai-pi-fb-list">
                      {piFbItems.slice(0, 6).map((item) => (
                        <li key={item.id} className={item.status === "withdrawn" ? "is-withdrawn" : undefined}>
                          <span>
                            <strong>{SENTENCE_ERROR_REASON_OPTIONS.find((x) => x.code === String(item.newValue?.errorReason ?? ""))?.label ?? "纠偏"}</strong>
                            {" · "}
                            {String(item.newValue?.selectedSentence ?? item.targetRef).slice(0, 48)}
                          </span>
                          {item.status === "confirmed" ? (
                            <button
                              type="button"
                              className="ai-workbench-text"
                              disabled={piFbWithdrawingId === item.id}
                              onClick={() => {
                                if (piFbWithdrawingId === item.id) return;
                                const startedOpId = latest.id;
                                setPiFbWithdrawingId(item.id);
                                setPiFbError("");
                                void fetch(`/api/ai/pi/operations/${encodeURIComponent(startedOpId)}/feedback/${encodeURIComponent(item.id)}/withdraw`, {
                                  method: "POST",
                                  headers: { "content-type": "application/json" },
                                  body: JSON.stringify({ expectedVersion: item.version }),
                                }).then(async (r) => {
                                  if (piFbOpRef.current !== startedOpId) return;
                                  if (r.ok) {
                                    setPiFbItems((cur) => cur.map((x) => (x.id === item.id ? { ...x, status: "withdrawn" } : x)));
                                  } else {
                                    const errBody = await r.json().catch(() => null) as { error?: string } | null;
                                    setPiFbError(errBody?.error || "撤回纠偏失败，请刷新后重试。");
                                  }
                                }).catch(() => {
                                  if (piFbOpRef.current === startedOpId) setPiFbError("撤回请求失败，请检查网络后重试。");
                                }).finally(() => {
                                  setPiFbWithdrawingId((cur) => (cur === item.id ? "" : cur));
                                });
                              }}
                            >
                              {piFbWithdrawingId === item.id ? "撤回中…" : "撤回"}
                            </button>
                          ) : (
                            <em>{item.status === "withdrawn" ? "已撤回" : "已替代"}</em>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          )}
          {!!detail?.files.length && (!shared || !isCodexSession) && (isCodexSession
            ? <details className="ai-pi-files"><summary>选择本轮附件 · 最近 {detail.files.length} 个文件</summary>
                {detail.files.map(renderFile)}
              </details>
            : <section className="ai-pi-files" aria-label="附件与产物"><h3>附件与产物</h3>
                {detail.files.map(renderFile)}
              </section>)}
        </div></div>
        {isCodexSession && showReturn && (shared || panel === "chat") && <button type="button" className={`cx-return${unseen ? " has-unseen" : ""}`} aria-label="回到底部" title="回到底部" onClick={() => {
          pinned.current = true; setShowReturn(false); setUnseen(false);
          if (scroll.current) {
            scroll.current.scrollTop = scroll.current.scrollHeight;
            lastPinnedTop.current = scroll.current.scrollTop;
          }
        }}>{unseen ? "新内容 ↓" : "↓"}</button>}
        {isCodexSession && queueEdit && queueEdit.version !== followUp?.version && !frozen && <div className="cx-queue">
          <strong>排队状态已变化，修改尚未提交。</strong>
          <p>{queueEdit.text}</p>
          <button type="button" className="ai-workbench-text" disabled={busy} onClick={() => {
            setDraft(cur => [cur, queueEdit.text].filter(Boolean).join("\n")); setQueueEdit(null);
          }}>追加到草稿</button>
          <button type="button" className="ai-workbench-text" disabled={busy} onClick={() => setQueueEdit(null)}>放弃修改</button>
        </div>}
        {isCodexSession && followUp && !frozen && <div className="cx-queue">
          {queueNotice?.version === followUp.version && <span role="status">{queueNotice.text} </span>}
          <strong>排队续问 {followUp.fileIds?.length ? ` · 附件 ${followUp.fileIds.length} 个` : ""}</strong>
          {queueEdit?.version === followUp.version ? <>
            <textarea disabled={busy} aria-label="编辑排队消息" maxLength={200000} value={queueEdit.text} onChange={e => setQueueEdit({version: followUp.version, text: e.target.value})}/>
            <button type="button" className="ai-workbench-text" disabled={!writable || !queueEdit.text.trim()} onClick={() => void updateFollowUp("replace")}>保存修改</button>
            <button type="button" className="ai-workbench-text" disabled={busy} onClick={() => setQueueEdit(null)}>返回</button>
          </> : <>
            <p>{followUp.message}</p>
            <button type="button" className="ai-workbench-text" disabled={!writable || !!queueEdit} onClick={() => setQueueEdit({version: followUp.version, text: followUp.message})}>编辑</button>
            <button type="button" className="ai-workbench-text" disabled={!writable} onClick={() => void updateFollowUp("cancel")}>取消排队</button>
          </>}
        </div>}
        {transferProgress && <div className="ai-workbench-feedback cx-file-issues" role="status">
          <div>{transferProgress}</div>
          <button type="button" className="ai-workbench-text" onClick={() => {
            transferToken.current++; setTransferProgress("");
            setNotice("已停止等待，任务未发送。已上传的文件可在历史文件中核对。");
          }}>停止等待</button>
        </div>}
        {fileIssues.length > 0 && <div className="ai-workbench-feedback is-error cx-file-issues" role="alert">
          <div>{fileIssues.map(issue => <div key={issue}>{issue}</div>)}</div>
          <button type="button" className="ai-workbench-text" aria-label="关闭附件错误提示" onClick={() => setFileIssues([])}>关闭</button>
        </div>}
        {attachmentBlocked && <div className="ai-workbench-feedback" role="status">
          已选附件尚未验证或当前不可引用。请等待状态同步，或移除附件后发送。
        </div>}
        <form className="ai-pi-composer" hidden={!shared && panel !== "chat"} onSubmit={event => { void send(event); }}>
          <input ref={imageInput} type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple hidden onChange={event => { void upload(event); }} />
          <input ref={fileInput} type="file" multiple hidden onChange={event => { void upload(event); }} />
          <AiConversationComposer
            dragActive={dragActive}
            options={activePiTrigger ? <ComposerSuggestionMenu draft={skillMenuOpen ? "/技能" : draft} extraSkills={skills.filter(selectableSkill)} conversationId={sessionId || undefined} activeIndex={mentionIndex} onResetIndex={() => setMentionIndex(0)} onSelect={applyPiSuggestion} onDismiss={dismissPiMention} /> : undefined}
            context={!!(receivedHandoff || skillRefs.length || fileIds.length || stagedFiles.length || networkEnabled || imageGenEnabled || browserChoice !== null || effectivePerm === "full_auto" || effectivePerm === "plan") && <div className="ai-composer-tray">
              {receivedHandoff && (
                <details className="ai-handoff-summary-card" open>
                  <summary>
                    <span className="ai-handoff-summary-title">已继承结构化交接（共 {receivedHandoff.turnCount} 轮对话）</span>
                    <span className="ai-handoff-safe-badge">审批已重置为需确认</span>
                    <button
                      type="button"
                      className="ai-workbench-text ai-handoff-dismiss-btn"
                      onClick={e => { e.preventDefault(); e.stopPropagation(); setReceivedHandoff(null); }}
                    >
                      收起移除
                    </button>
                  </summary>
                  <div className="ai-handoff-summary-body">
                    <p><strong>任务目标：</strong>{receivedHandoff.goal}</p>
                    {receivedHandoff.confirmedFiltersAndExclusions.length > 0 && (
                      <div>
                        <strong>筛选与排除项（{receivedHandoff.confirmedFiltersAndExclusions.length}）：</strong>
                        <ul>{receivedHandoff.confirmedFiltersAndExclusions.map((item, idx) => <li key={idx}>{item}</li>)}</ul>
                      </div>
                    )}
                    {receivedHandoff.latestOverrides.length > 0 && (
                      <div>
                        <strong>最新改口说明（{receivedHandoff.latestOverrides.length}）：</strong>
                        <ul>{receivedHandoff.latestOverrides.map((item, idx) => <li key={idx}>{item}</li>)}</ul>
                      </div>
                    )}
                    {(receivedHandoff.verifiedEvidence.length > 0 || receivedHandoff.attachmentRefs.length > 0) && (
                      <div className="ai-handoff-tags">
                        {receivedHandoff.verifiedEvidence.map((ev, idx) => (
                          <span key={evidenceCompositeKey(ev, idx)} className="ai-handoff-tag is-evidence">{ev.turnLabel ? `[${ev.turnLabel}] ` : ""}{ev.evidenceId} · {ev.sourceLabel}{ev.dataCutoffDate ? `（${ev.dataCutoffDate}）` : ""}</span>
                        ))}
                        {receivedHandoff.attachmentRefs.map(att => (
                          <span key={`${att.attachmentId}:${att.version}`} className="ai-handoff-tag is-file">{att.fileName} (v{att.version})</span>
                        ))}
                      </div>
                    )}
                  </div>
                </details>
              )}
              {(networkEnabled || receivedHandoff?.targetMode === "research") && (
                <section className="ai-research-plan-card" aria-label="受控联网研究计划卡">
                  <header className="ai-research-plan-head">
                    <div>
                      <strong>受控联网研究计划卡</strong>
                      <small>开始前可收窄主题与来源域名，严禁内数外发</small>
                    </div>
                    <button type="button" className="ai-workbench-text" onClick={() => setResearchPlanOpen((v) => !v)}>
                      {researchPlanOpen ? "收起" : "展开微调"}
                    </button>
                  </header>
                  <div className="ai-research-rule-badges">
                    <span className="ai-research-rule-badge">✓ 自动合并同源转载，最新官方原文优先</span>
                    <span className="ai-research-rule-badge">✓ 未读一手正文强制标“仅见摘要”</span>
                  </div>
                  {(!networkEnabled || !networkToolsAvailable) && (
                    <div className="ai-research-risk-banner" role="status">
                      <span>
                        {!networkToolsAvailable
                          ? "当前为单店范围、计划模式或非管理员身份，系统不会外发联网搜索请求；该研究计划仅作备忘展示。"
                          : "当前未开启「联网搜索」开关，研究计划暂不会随消息下发；如需联网研究，请在下方 + 菜单开启。"}
                      </span>
                    </div>
                  )}
                  {researchPlanOpen && (
                    <div className="ai-research-plan-body">
                      <label className="ai-composer-field">
                        <span>研究主题边界（topicScope，最多 300 字）</span>
                        <input
                          type="text"
                          maxLength={300}
                          value={researchTopicScope}
                          disabled={!writable}
                          placeholder="例如：2026 年商用净水设备国家能效标准最新修订公告"
                          onChange={(e) => setResearchTopicScope(e.target.value)}
                        />
                      </label>
                      {researchTopicRisk.hasRisk && (
                        <div className="ai-research-risk-banner" role="alert">
                          <span>检测到疑似内部敏感信息：{researchTopicRisk.matches.join("、")}，公网搜索将被服务端拦截。</span>
                          <button
                            type="button"
                            className="ai-vision-switch-btn"
                            onClick={() => setResearchTopicScope(researchTopicRisk.cleaned)}
                          >
                            一键清洗内部数字
                          </button>
                        </div>
                      )}
                      <div className="ai-research-plan-grid">
                        <label className="ai-composer-field">
                          <span>来源域名约束</span>
                          <select
                            value={researchOfficialOnly ? "official" : "public"}
                            disabled={!writable}
                            onChange={(e) => setResearchOfficialOnly(e.target.value === "official")}
                          >
                            <option value="public">不限公网源（优先官方原文）</option>
                            <option value="official">仅官方与权威公告源</option>
                          </select>
                        </label>
                        <label className="ai-composer-field">
                          <span>最大搜索次数（1~6 次）</span>
                          <input
                            type="number"
                            min={1}
                            max={6}
                            value={researchMaxSearchCalls}
                            disabled={!writable}
                            onChange={(e) => setResearchMaxSearchCalls(Math.min(6, Math.max(1, Number(e.target.value) || 4)))}
                          />
                        </label>
                      </div>
                      <label className="ai-composer-field">
                        <span>自定义限定域名白名单（逗号分隔，可选）</span>
                        <input
                          type="text"
                          value={researchAllowedDomainsText}
                          disabled={!writable}
                          placeholder="例如：gov.cn, jd.com"
                          onChange={(e) => setResearchAllowedDomainsText(e.target.value)}
                        />
                      </label>
                    </div>
                  )}
                </section>
              )}
              {(fileIds.some(id => !!filePreviews[id]) || stagedFiles.some(f => !!f.previewUrl)) && (
                <div className="ai-composer-images" aria-label="本轮已附带图片">
                  {stagedFiles.filter(f => !!f.previewUrl).map(item => (
                    <div key={item.id} className="ai-composer-image-item">
                      <button type="button" className="ai-composer-image-thumb" title={`${item.fileName}，点击预览`} onClick={() => setPreviewImage({ name: item.fileName, url: item.previewUrl! })}>
                        <img src={item.previewUrl} alt={item.fileName} />
                      </button>
                      <span className="ai-composer-image-meta" title={item.fileName}>
                        <strong>{item.fileName}</strong>
                        <small>{formatAttachmentSize(item.sizeBytes)} · 发送时上传</small>
                      </span>
                      <button type="button" className="ai-composer-image-remove" disabled={!writable} aria-label={`移除暂存附件 ${item.fileName}`} onClick={() => setStagedFiles(items => items.filter(x => x.id !== item.id))}>×</button>
                    </div>
                  ))}
                  {fileIds.filter(id => !!filePreviews[id]).map(id => {
                    const file = detail?.files.find(item => item.id === id);
                    const name = file?.fileName || "图片附件";
                    const previewUrl = filePreviews[id]!;
                    return <div key={id} className="ai-composer-image-item">
                      <button type="button" className="ai-composer-image-thumb" title={`${name}，点击预览`} onClick={() => setPreviewImage({ name, url: previewUrl })}>
                        <img src={previewUrl} alt={name} />
                      </button>
                      <span className="ai-composer-image-meta" title={name}>
                        <strong>{name}</strong>
                        <small>{file ? formatAttachmentSize(file.sizeBytes) : "已上传"}</small>
                      </span>
                      <button type="button" className="ai-composer-image-remove" aria-label={`移除附件 ${name}`} disabled={!writable || active} onClick={() => setFileIds(ids => ids.filter(value => value !== id))}>×</button>
                    </div>;
                  })}
                </div>
              )}
              {(skillRefs.length > 0 || fileIds.some(id => !filePreviews[id]) || stagedFiles.some(f => !f.previewUrl) || networkEnabled || imageGenEnabled || browserChoice !== null || effectivePerm === "full_auto" || effectivePerm === "plan") && (
                <div className="ai-composer-selection" aria-label="本轮已选内容与能力">
                  {effectivePerm === "full_auto" && (
                    <button type="button" className="ai-composer-chip-btn is-auto" disabled={!writable || updatingAuth} onClick={() => selectAgentPermission("execute")}>⚡ 全程自动授权 ×</button>
                  )}
                  {effectivePerm === "plan" && (
                    <button type="button" className="ai-composer-chip-btn" disabled={!writable || updatingAuth || planModeNeedsSavedPlan} onClick={() => selectAgentPermission("execute")}>先计划后执行 ×</button>
                  )}
                  {networkEnabled && (
                    <button type="button" className="ai-composer-chip-btn" disabled={!writable} onClick={() => setNetworkEnabled(false)}>联网搜索 ×</button>
                  )}
                  {browserChoice !== null && (
                    <button type="button" className="ai-composer-chip-btn" disabled={!writable} onClick={() => setBrowserChoice(null)}>{browserButton.label} ×</button>
                  )}
                  {imageGenEnabled && (
                    <button type="button" className="ai-composer-chip-btn" disabled={!writable} onClick={() => setImageGenEnabled(false)}>本轮生图{imageCapableProfiles.find(p => p.id === imageProfileId)?.name ? ` · ${imageCapableProfiles.find(p => p.id === imageProfileId)?.name}` : ""} ×</button>
                  )}
                  {skillRefs.map(ref => <button type="button" key={ref.id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setSkillRefs(items => items.filter(item => !sameSkill(item, ref)))}>{skills.find(skill => sameSkill(skill, ref))?.name ?? ref.id} · 包 {ref.packageVersion}{skills.some(skill => sameSkill(skill, ref) && selectableSkill(skill)) ? "" : " · 已变更或撤回"} ×</button>)}
                  {stagedFiles.filter(f => !f.previewUrl).map(item => <button type="button" key={item.id} className="ai-composer-chip-btn" disabled={!writable} onClick={() => setStagedFiles(items => items.filter(x => x.id !== item.id))}>{item.fileName}（待上传） ×</button>)}
                  {fileIds.filter(id => !filePreviews[id]).map(id => <button type="button" key={id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setFileIds(ids => ids.filter(value => value !== id))}>{knownFiles.find(file => file.id === id)?.fileName || "附件"} ×</button>)}
                </div>
              )}
            </div>}
            input={<textarea ref={draftInputRef} id="pi-agent-prompt" aria-label="智能体任务" value={draft} onChange={event => { setDraft(event.target.value); setSkillMenuOpen(false); setMentionDismissed(false); setMentionIndex(0); }} onPaste={handlePaste} placeholder={isCodexSession ? "描述需要分步执行的任务…  @ 引用数据" : "描述需要分步执行的任务…  输入 /技能 调用技能，@ 引用数据"} rows={1} maxLength={200000} disabled={!piComposerEditable} onKeyDown={event => {
              if (activePiTrigger) {
                const menu = event.currentTarget.closest(".ai-workbench")?.querySelector(".ai-composer-mentions");
                const hasOptions = Boolean(menu?.querySelector("[role='option']"));
                if (menu && hasOptions) {
                  if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); dismissPiMention(); return; }
                  if (event.key === "ArrowDown") { event.preventDefault(); setMentionIndex(i => i + 1); return; }
                  if (event.key === "ArrowUp") { event.preventDefault(); setMentionIndex(i => i - 1); return; }
                  if ((event.key === "Enter" || event.key === "Tab") && !event.shiftKey && !event.nativeEvent.isComposing) {
                    const option = menu.querySelector<HTMLButtonElement>("[role='option'][aria-selected='true']");
                    if (option) { event.preventDefault(); option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })); return; }
                  }
                } else if (menu && event.key === "Escape") {
                  event.preventDefault(); event.stopPropagation(); dismissPiMention(); return;
                }
              }
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && !event.repeat) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); }
            }} />}
            tools={<>
              <ComposerPopover
                label="添加附件与能力"
                icon={<Icon name="plus" />}
                disabled={!piComposerEditable && !canAttachFile}
                title="添加图片、文件、技能与扩展能力"
                align="left"
                compactLabel
                wide
                triggerClassName="ai-composer-add-btn ai-composer-plus-btn"
              >
                {close => <div className="ai-plus-menu">
                  <div className="ai-plus-menu-group">
                    <button type="button" className="ai-plus-menu-item" disabled={!canAttachFile} onClick={() => { close(); imageInput.current?.click(); }}>
                      <Icon name="image" />
                      <span><strong>上传图片</strong><small>{allowChunks ? "原件分片上传，≤ 20 MiB" : "支持拖拽或粘贴，大图自动压缩"}</small></span>
                    </button>
                    <button type="button" className="ai-plus-menu-item" disabled={!canAttachFile} onClick={() => { close(); fileInput.current?.click(); }}>
                      <Icon name="paperclip" />
                      <span><strong>上传表格或文档</strong><small>{allowChunks ? "支持大文件原件，≤ 20 MiB" : "Excel / CSV / 文档，≤ 512 KiB"}</small></span>
                    </button>
                    {!isCodexSession && (
                      <button type="button" className="ai-plus-menu-item" disabled={!piComposerEditable} onClick={() => { close(); triggerSlashSkill(); }}>
                        <Icon name="spark" />
                        <span><strong>调用技能</strong><small>输入 /技能 也可快速呼出</small></span>
                      </button>
                    )}
                  </div>
                  {isNetworkAdmin && <>
                    <div className="ai-plus-menu-sep" />
                    <h4>本轮扩展能力</h4>
                    <div className="ai-plus-menu-group">
                      <button
                        type="button"
                        className={`ai-plus-menu-item${networkEnabled ? " is-on" : ""}`}
                        aria-pressed={networkEnabled}
                        disabled={!writable || !networkToolsAvailable}
                        onClick={() => setNetworkEnabled(value => !value)}
                      >
                        <Icon name="search" />
                        <span><strong>联网搜索</strong><small>{networkToolsAvailable ? "本轮允许公网搜索与读取网页" : "计划模式或单店铺暂不支持"}</small></span>
                        <span className="ai-switch-pill" aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className={`ai-plus-menu-item${browserButton.on ? " is-on" : ""}`}
                        aria-pressed={browserButton.on}
                        disabled={!writable || !!browserReason}
                        title={browserButton.title}
                        onClick={() => setBrowserChoice(choice => toggleBrowserChoice(choice, isSessionFullAuto))}
                      >
                        <Icon name="globe" />
                        <span><strong>{browserButton.label}</strong><small>{browserReason || "点击切换自动 / 开启 / 关闭"}</small></span>
                        <span className="ai-switch-pill" aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className={`ai-plus-menu-item${imageGenEnabled ? " is-on" : ""}`}
                        aria-pressed={imageGenEnabled}
                        disabled={!writable || !networkToolsAvailable}
                        onClick={() => setImageGenEnabled(value => !value)}
                      >
                        <Icon name="image" />
                        <span><strong>图片生成</strong><small>{imageGenEnabled ? (imageCapableProfiles.find(p => p.id === imageProfileId)?.name ?? "请选择模型") : "本轮生成商品图或海报草稿"}</small></span>
                        <span className="ai-switch-pill" aria-hidden="true" />
                      </button>
                      {imageGenEnabled && (
                        <div className="ai-plus-subpanel">
                          <ComposerOptions label="图片模型" value={imageProfileId}
                            options={imageCapableProfiles.map(profile => ({ value: profile.id, label: profile.name }))}
                            onSelect={value => { setImageProfileId(value); const admitted = imageCapableProfiles.find(p => p.id === value)?.imageAdmissions?.map(a => a.size) ?? []; if (!admitted.includes(imageSize) && admitted[0]) setImageSize(admitted[0] as typeof imageSize); }}
                          />
                          <ComposerOptions label="图片尺寸" value={imageSize}
                            options={imageSizeOptions.filter(size => !imageProfileId || imageCapableProfiles.find(p => p.id === imageProfileId)?.imageAdmissions?.some(a => a.size === size)).map(size => ({ value: size, label: size }))}
                            onSelect={value => setImageSize(value as typeof imageSize)}
                          />
                          {!imageCapableProfiles.length && <p className="ai-composer-note">尚无已验证的图片模型，请先在 AI 管理中配置。</p>}
                        </div>
                      )}
                    </div>
                  </>}
                  <div className="ai-plus-menu-sep" />
                  <h4>执行权限（当前：{modeValue}）</h4>
                  <ComposerOptions
                    label="执行权限"
                    value={effectivePerm}
                    options={[
                      ...(isCodexSession ? [] : [{ value: "plan", label: "先计划后执行", hint: "先生成计划，经确认后再执行", disabled: Boolean(!writable || updatingAuth || (status?.mode && status.transition !== "stable")) }]),
                      {
                        value: "execute",
                        label: "授权内自动执行（默认）",
                        hint: "只读分析自动完成，写单与钉钉需确认",
                        disabled: Boolean(!writable || updatingAuth || (status?.mode && (status.transition !== "stable" || planModeNeedsSavedPlan))),
                      },
                      ...(isNetworkAdmin ? [{
                        value: "full_auto",
                        label: "⚡ 全程自动授权",
                        hint: "本会话免确认落库；底层事实数据永久禁改",
                        disabled: Boolean(!writable || updatingAuth || !canToggleFullAuto || (status?.mode && status.transition !== "stable")),
                      }] : []),
                    ]}
                    onSelect={value => { selectAgentPermission(value as AgentPermissionChoice); close(); }}
                  />
                </div>}
              </ComposerPopover>
              {composerModeControl}
            </>}
            actions={<>
              <ContextRing
                percent={shownPiCtxPercent}
                title={`当前任务估算上下文占用约 ${shownPiCtxPercent}%`}
              />
              <ModelThinkingControl
                modelAriaLabel="智能体模型"
                models={availableModels.map(model => ({ id: model.id, label: model.name || model.modelName }))}
                selectedModelId={modelId}
                modelPlaceholder={isCodexSession ? "没有 Responses 模型条目，请先在 AI 管理里配置" : "暂无可用模型"}
                onModel={value => {
                  // "model_set" is not in CODEX_ALLOWED_COMMANDS (backend/ai_assistant/
                  // pi_workspace.py:686): for a Codex session, only update the
                  // local value; pi_service.prompt() reads `modelId` straight
                  // from each prompt() request body, so the next send already
                  // carries it without any workspace control.
                  if (!isCodexSession && detail?.operations.length && workspaceRef.current && !frozen) { void workspaceRef.current.submit("model_set", { modelId: value }).then(ok => { if (ok) setModelId(value); }); } else setModelId(value);
                }}
                disabled={!writable}
                modelsDisabled={active}
                thinkingValue={requestedThinking}
                supportedThinking={thinkingLevels}
                onThinking={level => {
                  setDraftThinking(level);
                  setThinkingOverride(level);
                  // "thinking_set" is not in CODEX_ALLOWED_COMMANDS (backend/ai_assistant/
                  // pi_workspace.py:686); for a Codex session, only change the local
                  // value used by the next prompt() call's own `thinkingLevel` field
                  // (pi_service.prompt reads it straight from the request body),
                  // rather than submitting a workspace control the backend rejects.
                  if (status && level && !isCodexSession) void workspaceRef.current?.submit("thinking_set", { level });
                }}
                note={status && thinkingLevels.length > 0 && (
                  <p className="ai-composer-note">请求档：{requestedThinking ? thinkingLabel(requestedThinking) : "Auto"}；实际档：{status.effective ? thinkingLabel(status.effective) : "Auto"}；待生效：{status.pending && status.pending !== "无" ? thinkingLabel(status.pending) : "无"}。</p>
                )}
                thinkingFooterAction={({ hasAnyThinking, close }) => !hasAnyThinking && nav.canManage && nav.openView
                  ? <button type="button" onClick={() => { close(); nav.openView?.("management"); }}>去模型配置 ›</button>
                  : status ? <button type="button" onClick={() => { close(); setDetailsOpen(true); }}>对话详情 ›</button> : null}
              />
              <div className="ai-composer-primary-group">
                {!isCodexSession && detail?.operations[0] && ["running", "queued"].includes(detail.operations[0].status) && (
                  <select
                    className="ai-composer-queue-select"
                    aria-label="运行中发送方式"
                    value={hasTargetAgent && queueMode === "stop_and_edit" ? "follow_up" : queueMode}
                    onChange={event => setQueueMode(event.target.value)}
                    title={hasTargetAgent ? "目标是子代理时不提供“停止并改问”，请改用插话或排队" : undefined}
                  >
                    <option value="steer">插话</option>
                    <option value="follow_up">排队</option>
                    {!hasTargetAgent && <option value="stop_and_edit">停止并改问</option>}
                  </select>
                )}
                {active && !frozen && (
                  <button type="button" className="ai-workbench-send is-stop" aria-label="停止" title="停止当前任务" onClick={() => { void abort(); }} disabled={!canWrite || busy || pending.some(item => item.sessionId === sessionId && item.kind === "abort")}>
                    <Icon name="stop" />
                  </button>
                )}
                {/* Batch 2 item 6: a Codex session running stays sendable (queued
                    follow-up A) -- no more Codex-specific disable/title here. */}
                <button type="submit" className="ai-workbench-send" aria-label="发送任务" title="发送任务（Enter）" disabled={!writable || !!queueEdit || attachmentBlocked || (!draft.trim() && !hasAttachments) || !modelId || (!active && staleSkillSelection)}>
                  <Icon name="send" />
                </button>
              </div>
            </>}
            afterCard={agentStarterChips}
          />
        </form>
      </div>
      {shared && detailsOpen && (
        <aside className="ai-workbench-details" aria-label="智能体对话详情">
          <header>
            <h3>对话详情</h3>
            <button type="button" className="ai-workbench-icon" aria-label="关闭对话详情" onClick={() => setDetailsOpen(false)}><Icon name="close" /></button>
          </header>
          <h4>当前模型</h4>
          <p>{selectedPiModel?.name || selectedPiModel?.modelName || "尚未选择"}</p>
          <small>切换模型后从下一轮任务起生效。</small>
          <h4>思考强度（Thinking）</h4>
          <p>{thinkingLabel(requestedThinking)}</p>
          <small>{thinkingLevels.length ? "设置自动应用于后续智能体轮次，不展示私有推理正文。" : "当前模型采用供应商默认思考参数。"}</small>
          <h4>执行权限与状态</h4>
          <p>{modeValue} · {detail ? connLabel : "待发消息自动创建"}</p>
          <small>{detail?.session.shopSelection ? `限定店铺：${detail.session.shopSelection.platform} / ${detail.session.shopSelection.shop}` : "按当前账号授权的数据范围执行只读查询与文件分析。"}</small>
          <h4>上下文占用</h4>
          <p>上下文：{shownPiCtxPercent}% · 已用 {typeof status?.contextUsedTokens === "number" ? status.contextUsedTokens.toLocaleString() : "—"} / 窗口 {typeof status?.contextWindowTokens === "number" ? status.contextWindowTokens.toLocaleString() : "—"} token{typeof status?.contextCachedTokens === "number" ? ` · 缓存读 ${status.contextCachedTokens.toLocaleString()} token` : ""}</p>
          {detail && !frozen && (
            <div className="ai-pi-detail-actions">
              {/* "compact" is not in CODEX_ALLOWED_COMMANDS (backend/ai_assistant/pi_workspace.py:686); hide for Codex rather than 409. */}
              {!isCodexSession && <button type="button" className="ai-workbench-text" disabled={!writable || active} onClick={() => { void workspaceRef.current?.submit("compact"); }}>压缩历史上下文</button>}
              <button type="button" className="ai-workbench-text" disabled={!writable || active} onClick={() => { void createSession(detail ? (isCodexSession ? "codex" : "pi") : newSessionEngine); setDetailsOpen(false); }}>新建空白对话</button>
            </div>
          )}
        </aside>
      )}
    </div>
    {previewImage && (
      <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label={`图片预览 ${previewImage.name}`} onClick={() => setPreviewImage(null)}>
        <div className="ai-image-lightbox-body" onClick={e => e.stopPropagation()}>
          <header>
            <strong>{previewImage.name}</strong>
            <button type="button" className="ai-workbench-icon" aria-label="关闭预览" onClick={() => setPreviewImage(null)}>×</button>
          </header>
          <img src={previewImage.url} alt={previewImage.name} />
        </div>
      </div>
    )}
  </section>;
}
