"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { normalizeAiPageContext, type AiPageModule, type AiPageContext } from "@/lib/ai/page-context";
import { recoverAiWorkspaceRequest, requestAiChatStop, type AiChatRequestReceipt } from "@/lib/ai/workspace-recovery";
import { ApiError } from "@/lib/http/api-error";
import type { AppCurrentUser } from "./shell/view-contract";
import { SearchableSelect } from "./ui/searchable-select";
import AiChatWorkbench, { type LiveAiAnswer } from "./ai-chat-workbench";
import { CHAT_IMAGE_MAX_COUNT, CHAT_IMAGE_TOTAL_BYTES, formatAttachmentSize, prepareImageAttachment, type ChatImagePayload, type PendingChatImage } from "./ai-image-attachments";
import { CHAT_DOCUMENT_MAX_COUNT, CHAT_DOCUMENT_TOTAL_BYTES, prepareDocumentAttachment, type ChatDocumentPayload, type PendingChatDocument } from "./ai-document-attachments";
import { DEFAULT_CHAT_SETTINGS, chatSettingsKey, chatSettingsRequestFields, normalizeChatSettings, readChatSettings, removeChatSettings, writeChatSettings, type ChatComposerSettings } from "./ai-composer-controls";
import { readAiChatStream, AiChatStreamError } from "@/lib/ai/chat-stream";

import AiModelGenerationFields from "./ai-model-generation-fields";
import {
  DEFAULT_AI_GENERATION,
  MAX_AI_REPLY_CHARACTERS,
  type AiCanvasEditSpec,
  type AiGenerationOptions,
  type AiExecutionInfo,
  type AiMessageVersionGroup,
  type AiProjectScopeSummary,
  type AiRewriteSpec,
  type AiSelectionQuote,
  type AiSentenceEffectScope,
  type AiSentenceErrorReason,
  type AiSentenceFeedbackItem,
  type AiStagedAttachmentSummary,
  type AiToolStepInfo,
} from "@/lib/ai/model-generation";
import {
  PROJECT_CHAT_EVENT,
  buildStructuredHandoff,
  fitHandoffContextWithinBytes,
  formatStructuredHandoffPrompt,
  parseProjectChatIntent,
  projectChatStorageKey,
  shouldReleasePendingAiChatRequest,
  type AiStructuredHandoffPayload,
} from "@/lib/ai/handoff-builder";
import { probeAttempt } from "@/lib/ai/model-probe-request";
import type { CanvasPayload } from "./ai-artifact-canvas";
import {
  formatArtifactColumnHeader,
  formatArtifactDisplayCell,
  formatArtifactRowSummary,
  formatArtifactToolTitle,
  isCentsColumn,
  isIdentifierColumn,
  isRateOrPctColumn,
  presentArtifactForCanvas,
} from "@/lib/ai/artifact-format";

export { shouldReleasePendingAiChatRequest };

type CurrentUser = AppCurrentUser;
type AiModelProtocol = "openai_compatible" | "anthropic";
type AiModelType = "text" | "vision" | "embedding" | "rerank";
type AiModelStatus = "enabled" | "disabled";
type AiModelReasoningMode = "auto" | "disabled";
type AiChannelKind = "dingtalk_group_bot" | "dingtalk_app" | "wechat_work_group_bot" | "wechat_work_app";
type AiArtifactCell = string | number | boolean | null;
type AiTableArtifact = { id: string; kind: "table"; title: string; sourceTool: string; columns: string[]; rows: AiArtifactCell[][]; rowCount: number; truncated: boolean; fileName: string; mimeType: "text/csv; charset=utf-8"; contentDigest: string; downloadUrl: string; createdAt: string };
type AiConversationMessage = { execution?: AiExecutionInfo; versionGroup?: AiMessageVersionGroup; id: string; conversationId: string; role: "user" | "assistant"; content: string; messageKind: "message" | "context_reset" | "help"; createdAt: string; artifacts: AiTableArtifact[]; contentBytes: number; contentTruncated: boolean };
type AiAvailableChatModel = { id: string; name: string; protocol: AiModelProtocol; modelType: AiModelType; modelName: string; isDefault: boolean; supportedThinkingLevels?: string[] };
type AiConversationPagination = { page: number; pageSize: number; total: number; returned: number; truncated: boolean; hasMore: boolean };
type AiMessagePagination = { pageSize: number; total: number; returned: number; truncated: boolean; hasMore: boolean; nextBefore: number | null };
type AiConfigurationState = "idle" | "loading" | "ready" | "error";
type AiFetch = (input: string, init?: RequestInit) => Promise<Response>;

type AiCapabilityProbeStatus = "passed" | "failed" | "inconclusive" | "expired" | "unverified";
const capabilityProbeLabel = (status?: AiCapabilityProbeStatus) => ({ passed: "通过", failed: "失败", inconclusive: "未取得结论", expired: "已过期，需重测", unverified: "未验证" }[status || "unverified"]);

type AiModelRecord = {
  id: string;
  version: number;
  name: string;
  protocol: AiModelProtocol;
  modelType: AiModelType;
  modelName: string;
  baseUrl: string;
  apiKeySuffix: string;
  isDefaultTextModel: boolean;
  status: AiModelStatus;
  maxTokens: number;
  generationOptions: AiGenerationOptions;
  capabilityProbe?: { adapterVersion: string; connection: { status: AiCapabilityProbeStatus }; nonStreaming: { status: AiCapabilityProbeStatus }; sse: { status: AiCapabilityProbeStatus }; structuredOutput?: { status: AiCapabilityProbeStatus } };
  // New capability_probes "thinking_levels" mode: real per-level requests, kept separate from capabilityProbe's four fixed slots.
  thinkingLevelsProbe?: {
    testedAt: string; stoppedEarly: boolean; suspectedIgnored: boolean; suspectedIgnoredReason?: string;
    levels: Array<{ level: string; status: "ok" | "rejected" | "error" | "truncated"; reasoningTokens?: number | null; errorCode?: string; httpStatus?: number | null; durationMs: number }>;
  };
  reasoningMode: AiModelReasoningMode;
  temperatureMilli: number;
  maxToolRounds: number;
  maxTotalToolCalls: number;
  lastTestResult: string | null;
  lastTestedAt: string | null;
  createdAt: string;
  updatedAt: string;
};

// B2: GET /api/ai/model-costs -- read-only last-N-days cost-by-model rollup (model_cost_summary.py).
type AiModelCostSummaryItem = {
  modelId: string; modelName: string; chatTurns: number; piDispatches: number;
  chatPricedCalls: number; chatUnpricedCalls: number; piPricedCalls: number; piUnpricedCalls: number;
  inputTokens: number; outputTokens: number; cachedInputTokens: number; costCents: number;
};
type AiModelCostSummary = {
  days: number; timezone: string; truncated: boolean; rowCap: number;
  scope: { onlySucceededCalls: boolean; chatUnit: string; piUnit: string };
  items: AiModelCostSummaryItem[];
};

type AiChannelRecord = {
  id: string;
  name: string;
  kind: AiChannelKind;
  status: "enabled" | "disabled";
  sendEnabled: boolean;
  callbackEnabled: boolean;
  webhookUrlMasked: string;
  callbackTokenMasked: string;
  aesKeyMasked: string;
  receiverId: string;
  lastTestResult: string | null;
  lastTestedAt: string | null;
  createdAt: string;
  updatedAt: string;
};

type AiConversationRecord = {
  id: string;
  title: string;
  modelId: string | null;
  createdBy: string;
  archivedAt?: string | null;
  createdAt: string;
  updatedAt: string;
  workspaceModule?: AiPageModule;
  pageContext?: AiPageContext | null;
  projectId?: string | null;
  ephemeral?: boolean;
  ephemeralExpiresAt?: string | null;
  stagedAttachments?: AiStagedAttachmentSummary[];
  projectScopeSummary?: AiProjectScopeSummary | null;
};

type AiModelDraft = {
  id?: string;
  expectedVersion?: number;
  name: string;
  protocol: AiModelProtocol;
  modelType: AiModelType;
  modelName: string;
  baseUrl: string;
  apiKey: string;
  status: AiModelStatus;
  isDefaultTextModel: boolean;
  maxTokens: number;
  generationOptions: AiGenerationOptions;
  reasoningMode: AiModelReasoningMode;
  temperatureMilli: number;
  maxToolRounds: number;
  maxTotalToolCalls: number;
};

type AiChannelDraft = {
  id?: string;
  name: string;
  kind: AiChannelKind;
  status: "enabled" | "disabled";
  sendEnabled: boolean;
  callbackEnabled: boolean;
  webhookUrl: string;
  callbackToken: string;
  aesKey: string;
  receiverId: string;
};

type AiChatSkill = { id: string; name: string; description?: string };

type AiConversationPagePayload = {
  items?: AiConversationRecord[];
  archivedCount?: number;
  models?: AiAvailableChatModel[];
  skills?: AiChatSkill[];
  pagination?: AiConversationPagination;
  error?: string;
  code?: string;
};

type AiConversationPageRequestOptions = {
  workspaceModule?: AiPageModule;
  page?: number;
  pageSize?: number;
  q?: string;
  archived?: boolean;
  signal?: AbortSignal;
};

type AiIdentityPayload = {
  user?: Pick<CurrentUser, "email">;
};

export type AiChatPostPayload = {
  workspaceModule?: AiPageModule;
  conversationId?: string;
  modelId?: string;
  message: string;
  title: string;
  pageContext?: AiPageContext | null;
  // Non-default per-conversation settings; stored with the pending request so a replay is byte-identical.
  thinkingLevel?: string;
  promptPreset?: string;
  extraInstructions?: string;
  images?: ChatImagePayload[];
  documents?: ChatDocumentPayload[];
  projectId?: string | null;
  ephemeral?: boolean;
  handoffContext?: AiStructuredHandoffPayload | null;
  selectionQuote?: AiSelectionQuote | null;
  rewriteSpec?: AiRewriteSpec | null;
  canvasEditSpec?: AiCanvasEditSpec | null;
  replaceMessageId?: string | null;
  activeVersionMessageId?: string | null;
};

export type PendingAiChatRequest = {
  clientRequestId: string;
  intentKey: string;
  requestPayload: AiChatPostPayload;
  response?: { conversationId: string; assistantMessageId: string };
  synchronized: { conversation: boolean; message: boolean };
};

function imageIntentSignature(images?: ChatImagePayload[]): string {
  if (!images?.length) return "";
  return images.map((item) => `${item.name}:${item.mimeType}:${item.base64.length}:${item.base64.slice(0, 24)}:${item.base64.slice(-24)}`).join("|");
}

function documentIntentSignature(documents?: ChatDocumentPayload[]): string {
  if (!documents?.length) return "";
  return documents.map((item) => `${item.name}:${item.mimeType}:${item.base64.length}:${item.base64.slice(0, 24)}:${item.base64.slice(-24)}`).join("|");
}

export function resolveLatestActiveVersionMessageId(
  messages: ReadonlyArray<{ id: string; conversationId: string; messageKind: string }>,
  conversationId: string,
): string | null {
  if (!conversationId) return null;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const m = messages[i]!;
    if (m.conversationId === conversationId && m.messageKind === "message" && !m.id.startsWith("pending-")) {
      return m.id;
    }
  }
  return null;
}

export function resolvePendingAiChatRequest(
  current: PendingAiChatRequest | null,
  candidate: AiChatPostPayload,
  createId: () => string = () => `web-chat-v1-${Date.now()}-${crypto.randomUUID()}`,
): PendingAiChatRequest {
  // Conversation/model state can change after a lost response. The user's message and explicit
  // new-topic/model actions control rotation; otherwise retain the exact originally billed payload.
  // Never reuse a request that already received a durable response for a new turn or different scope.
  const imagesKey = imageIntentSignature(candidate.images);
  const docsKey = documentIntentSignature(candidate.documents);
  const intentKey = JSON.stringify([
    candidate.message,
    candidate.title,
    candidate.pageContext ?? null,
    imagesKey,
    docsKey,
    Boolean(candidate.ephemeral),
    candidate.projectId ?? null,
    candidate.selectionQuote ?? null,
    candidate.rewriteSpec ?? null,
    candidate.canvasEditSpec ?? null,
    candidate.replaceMessageId ?? null,
    candidate.activeVersionMessageId ?? null,
  ]);
  if (current && !current.response) {
    const sameOrNewlyCreatedConv = !current.requestPayload.conversationId
      || current.requestPayload.conversationId === (candidate.conversationId ?? "");
    const sameB3Scope = Boolean(current.requestPayload.ephemeral) === Boolean(candidate.ephemeral)
      && (current.requestPayload.projectId ?? null) === (candidate.projectId ?? null)
      && JSON.stringify(current.requestPayload.selectionQuote ?? null) === JSON.stringify(candidate.selectionQuote ?? null)
      && JSON.stringify(current.requestPayload.rewriteSpec ?? null) === JSON.stringify(candidate.rewriteSpec ?? null)
      && JSON.stringify(current.requestPayload.canvasEditSpec ?? null) === JSON.stringify(candidate.canvasEditSpec ?? null)
      && (current.requestPayload.replaceMessageId ?? null) === (candidate.replaceMessageId ?? null)
      && (current.requestPayload.activeVersionMessageId ?? null) === (candidate.activeVersionMessageId ?? null);
    if (sameOrNewlyCreatedConv && sameB3Scope && candidate.workspaceModule && current.requestPayload.workspaceModule === candidate.workspaceModule
      && current.requestPayload.message === candidate.message
      && imageIntentSignature(current.requestPayload.images) === imagesKey
      && documentIntentSignature(current.requestPayload.documents) === docsKey) return current;
    if (sameOrNewlyCreatedConv && current.intentKey === intentKey) return current;
  }
  return {
    clientRequestId: createId(),
    intentKey,
    requestPayload: { ...candidate },
    synchronized: { conversation: false, message: false },
  };
}

export function attachPendingAiChatResponse(
  current: PendingAiChatRequest,
  response: { conversationId: string; assistantMessageId: string },
): PendingAiChatRequest {
  const sameResponse = current.response?.conversationId === response.conversationId
    && current.response.assistantMessageId === response.assistantMessageId;
  return {
    ...current,
    response,
    synchronized: sameResponse ? current.synchronized : { conversation: false, message: false },
  };
}

export function markPendingAiChatSynchronized(
  current: PendingAiChatRequest | null,
  evidence:
    | { kind: "conversation"; conversationId: string }
    | { kind: "message"; conversationId: string; assistantMessageId: string },
): PendingAiChatRequest | null {
  if (!current?.response || current.response.conversationId !== evidence.conversationId) return current;
  if (evidence.kind === "message" && current.response.assistantMessageId !== evidence.assistantMessageId) return current;
  const synchronized = { ...current.synchronized, [evidence.kind]: true };
  return synchronized.conversation && synchronized.message ? null : { ...current, synchronized };
}

export async function requestAiConversationPage(
  options: AiConversationPageRequestOptions = {},
  fetcher: AiFetch = (input, init) => fetch(input, init),
): Promise<AiConversationPagePayload> {
  const page = options.page ?? 1;
  const pageSize = options.pageSize ?? 30;
  const qParam = options.q?.trim() ? `&q=${encodeURIComponent(options.q.trim())}` : "";
  const archivedParam = options.archived ? "&archived=1" : "";
  const response = await requestAiInitializationResponse(
    () => fetcher(`/api/ai/conversations?page=${page}&pageSize=${pageSize}${options.workspaceModule ? `&workspaceModule=${options.workspaceModule}` : ""}${qParam}${archivedParam}`, {
      cache: "no-store",
      signal: options.signal,
    }),
  );
  const payload = await response.json().catch(() => null) as AiConversationPagePayload | null;
  if (!response.ok) {
    throw new ApiError({
      status: response.status,
      code: payload?.code,
      message: payload?.error || "读取对话记录失败",
    });
  }
  return payload ?? {};
}

export async function requestAiConversationPageWithIdentityRecovery(
  options: AiConversationPageRequestOptions & { currentUser: CurrentUser | null },
  fetcher: AiFetch = (input, init) => fetch(input, init),
): Promise<AiConversationPagePayload> {
  const { currentUser, ...requestOptions } = options;
  return requestAiInitializationWithIdentityRecovery(
    currentUser,
    requestOptions.signal,
    fetcher,
    () => requestAiConversationPage(requestOptions, fetcher),
  );
}

export async function requestAiAssistantConfiguration(
  signal?: AbortSignal,
  fetcher: AiFetch = (input, init) => fetch(input, init),
): Promise<{ models: AiModelRecord[]; channels: AiChannelRecord[] }> {
  const [modelsResponse, channelsResponse] = await requestAiInitializationResponse(() => Promise.all([
    fetcher("/api/ai/models", { cache: "no-store", signal }),
    fetcher("/api/ai/channels", { cache: "no-store", signal }),
  ]));
  const [modelsPayload, channelsPayload] = await Promise.all([
    modelsResponse.json().catch(() => null) as Promise<{ items?: AiModelRecord[]; error?: string; code?: string } | null>,
    channelsResponse.json().catch(() => null) as Promise<{ items?: AiChannelRecord[]; error?: string; code?: string } | null>,
  ]);
  if (!modelsResponse.ok) {
    throw new ApiError({
      status: modelsResponse.status,
      code: modelsPayload?.code,
      message: modelsPayload?.error || "读取模型配置失败",
    });
  }
  if (!channelsResponse.ok) {
    throw new ApiError({
      status: channelsResponse.status,
      code: channelsPayload?.code,
      message: channelsPayload?.error || "读取渠道配置失败",
    });
  }
  return { models: modelsPayload?.items ?? [], channels: channelsPayload?.items ?? [] };
}

export async function requestAiAssistantConfigurationWithIdentityRecovery(
  options: { currentUser: CurrentUser | null; signal?: AbortSignal },
  fetcher: AiFetch = (input, init) => fetch(input, init),
): Promise<{ models: AiModelRecord[]; channels: AiChannelRecord[] }> {
  return requestAiInitializationWithIdentityRecovery(
    options.currentUser,
    options.signal,
    fetcher,
    () => requestAiAssistantConfiguration(options.signal, fetcher),
  );
}

async function requestAiInitializationResponse<T>(operation: () => Promise<T>): Promise<T> {
  try {
    return await operation();
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") throw error;
    throw new ApiError({
      status: 0,
      code: "network_error",
      message: "网络请求失败",
      cause: error,
    });
  }
}

async function requestAiInitializationWithIdentityRecovery<T>(
  currentUser: CurrentUser | null,
  signal: AbortSignal | undefined,
  fetcher: AiFetch,
  operation: () => Promise<T>,
): Promise<T> {
  try {
    return await operation();
  } catch (error) {
    if (!currentUser || signal?.aborted || !isRecoverableAiInitializationError(error)) throw error;
    const identityMatches = await revalidateAiInitializationIdentity(currentUser, signal, fetcher);
    if (!identityMatches) throw error;
    return operation();
  }
}

function isRecoverableAiInitializationError(error: unknown): boolean {
  return error instanceof ApiError
    && (error.status === 0 || error.status === 401 || error.status >= 500);
}

async function revalidateAiInitializationIdentity(
  currentUser: CurrentUser,
  signal: AbortSignal | undefined,
  fetcher: AiFetch,
): Promise<boolean> {
  try {
    const response = await fetcher("/api/auth/me", { cache: "no-store", signal });
    if (!response.ok) return false;
    const payload = await response.json().catch(() => null) as AiIdentityPayload | null;
    return payload?.user?.email.trim().toLowerCase() === currentUser.email.trim().toLowerCase();
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") throw error;
    return false;
  }
}


const formatDateTime = (value?: string | null) => {
  if (!value) return "—";
  const normalized = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value)
    ? `${value.replace(" ", "T")}Z`
    : value;
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
};

function newAiModelDraft(): AiModelDraft {
  return {
    name: "",
    protocol: "openai_compatible",
    modelType: "text",
    modelName: "",
    baseUrl: "",
    apiKey: "",
    status: "enabled",
    isDefaultTextModel: false,
    maxTokens: 65536,
    generationOptions: { ...DEFAULT_AI_GENERATION, temperatureMode: "default" },
    reasoningMode: "auto",
    temperatureMilli: 200,
    maxToolRounds: 6,
    maxTotalToolCalls: 12,
  };
}

function aiModelTypeLabel(type: AiModelType): string {
  if (type === "vision") return "视觉识别（读取图片）";
  if (type === "embedding") return "向量 Embedding（产品知识库）";
  if (type === "rerank") return "重排 Rerank（检索精排）";
  return "文本对话";
}

function newAiChannelDraft(): AiChannelDraft {
  return { name: "", kind: "dingtalk_group_bot", status: "enabled", sendEnabled: true, callbackEnabled: false, webhookUrl: "", callbackToken: "", aesKey: "", receiverId: "" };
}

function channelKindLabel(kind: AiChannelKind): string {
  return ({ dingtalk_group_bot: "钉钉群机器人", wechat_work_group_bot: "企业微信群机器人", dingtalk_app: "钉钉应用（暂未启用）", wechat_work_app: "企业微信应用回调" })[kind];
}

export function AiMessageArtifacts({ artifacts, onOpenCanvas }: { artifacts: AiTableArtifact[]; onOpenCanvas?: (payload: CanvasPayload) => void }) {
  if (artifacts.length === 0) return null;
  return <div className="ai-artifact-list" aria-label="本条回复的数据产物">
    {artifacts.map((artifact) => {
      const displayTitle = formatArtifactToolTitle(artifact.sourceTool, artifact.title);
      const rowSummary = formatArtifactRowSummary(artifact);
      const displayHeaders = artifact.columns.map((column) => formatArtifactColumnHeader(column));
      const numericColumns = artifact.columns.map((column, columnIndex) =>
        !isIdentifierColumn(column) && (
          isCentsColumn(column)
          || isRateOrPctColumn(column)
          || artifact.rows.some((row) => typeof row[columnIndex] === "number" && Number.isFinite(row[columnIndex] as number))
        ),
      );
      const stopSummaryToggle = (event: { stopPropagation: () => void }) => {
        event.stopPropagation();
      };
      const stopSummaryKey = (event: { key: string; stopPropagation: () => void }) => {
        if (event.key === "Enter" || event.key === " ") event.stopPropagation();
      };
      return <details key={artifact.id} className="ai-artifact-card ai-artifact-fold">
        <summary className="ai-artifact-fold-summary">
          <span className="ai-artifact-fold-title">
            <span className="ai-artifact-fold-title-text">附带原始数据表 · {displayTitle} · {rowSummary}</span>
          </span>
          <span className="ai-artifact-card-actions" onClick={stopSummaryToggle} onKeyDown={stopSummaryKey}>
            {onOpenCanvas && <button type="button" className="ai-workbench-text" onClick={(event) => { event.stopPropagation(); onOpenCanvas({ kind: "table", artifact: presentArtifactForCanvas(artifact) }); }}>图表/画布</button>}
            <a href={artifact.downloadUrl} download={artifact.fileName} onClick={stopSummaryToggle}>下载 CSV</a>
          </span>
        </summary>
        <div className="ai-artifact-table-wrap">
          <table data-column-filter-scope={artifact.truncated ? "none" : "full"} data-column-filter-total={artifact.rowCount}>
            <thead>
              <tr>{displayHeaders.map((header, columnIndex) => <th key={`${artifact.columns[columnIndex]}-${columnIndex}`} scope="col" className={numericColumns[columnIndex] ? "is-numeric" : undefined}>{header}</th>)}</tr>
            </thead>
            <tbody>
              {artifact.rows.map((row, rowIndex) => (
                <tr key={`${artifact.id}-${rowIndex}`}>
                  {artifact.columns.map((column, columnIndex) => (
                    <td key={`${column}-${columnIndex}`} className={numericColumns[columnIndex] ? "is-numeric" : undefined}>
                      {formatArtifactDisplayCell(column, row[columnIndex] ?? null)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>;
    })}
  </div>;
}

function AiPromotionReportLinks({ message }: { message: AiConversationMessage }) {
  const [busy, setBusy] = useState<"html" | "xlsx" | null>(null);
  const [error, setError] = useState("");
  const locator = message.execution?.promotionReport;
  if (message.role !== "assistant" || !locator || !locator.shopName?.trim() || locator.shopName.length > 100
    || !/^20\d\d-\d\d-\d\d$/.test(locator.startDate)
    || !/^20\d\d-\d\d-\d\d$/.test(locator.endDate)
    || !/^\d+:[0-9a-f]{12}$/.test(locator.sourceRevision)) return null;
  const query = new URLSearchParams({ conversationId: message.conversationId, messageId: message.id });
  const link = (format: "html" | "xlsx") => `/api/netshop/promotion-diagnostic/chat-report?${query.toString()}&format=${format}`;
  async function download(format: "html" | "xlsx") {
    if (!locator || busy) return;
    setBusy(format); setError("");
    try {
      const response = await fetch(link(format), { cache: "no-store" });
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { error?: string } | null;
        throw new Error(body?.error || `下载失败（${response.status}），请重新生成诊断。`);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `${locator.shopName}_${locator.startDate}_${locator.endDate}_推广诊断.${format}`;
      document.body.appendChild(anchor); anchor.click(); anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1_000);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "下载失败，请刷新并核对来源。");
    } finally { setBusy(null); }
  }
  return <section className="ai-artifact-card" aria-label="本条回复的推广诊断报告">
    <header><div><strong>京东推广深度诊断报告</strong><small>{locator.shopName} · {locator.startDate} 至 {locator.endDate} · 来源修订 {locator.sourceRevision}</small></div>
      <span><button type="button" className="secondary-button" disabled={busy !== null} onClick={() => void download("html")}>{busy === "html" ? "正在下载…" : "下载 HTML"}</button>{" "}<button type="button" className="secondary-button" disabled={busy !== null} onClick={() => void download("xlsx")}>{busy === "xlsx" ? "正在下载…" : "下载 XLSX"}</button></span></header>
    <p className="muted">文件由系统已导入数据生成；下载时重新核对权限与来源修订。来源变更后请重新发起诊断。</p>
    {error && <p role="alert" className="inventory-feedback inventory-feedback-error">{error}</p>}
  </section>;
}

const promotionEvidenceColumns = [
  ["name", "对象"], ["state", "对照状态"], ["spendCurrent", "本期花费（元）"],
  ["spendPrevious", "前期花费（元）"], ["clicksCurrent", "本期点击"],
  ["clicksPrevious", "前期点击"], ["ordersCurrent", "本期归因订单行"],
  ["ordersPrevious", "前期归因订单行"], ["orderRateCurrent", "本期点击→订单行率（%）"],
  ["orderRatePrevious", "前期点击→订单行率（%）"], ["roasCurrent", "本期归因 ROAS"],
  ["planKey", "计划来源键"], ["planId", "计划 ID"], ["skuId", "SKU"],
  ["keyword", "关键词"], ["searchTerm", "搜索词"], ["groupKey", "来源键"],
] as const;

function PromotionEvidenceRows({ rows }: { rows: Array<Record<string, string | number | null>> }) {
  if (!rows.length) return <p className="muted">当前证据页没有匹配行。</p>;
  const columns = promotionEvidenceColumns.filter(([key]) => rows.some((row) => Object.hasOwn(row, key)));
  return <div className="ai-artifact-table-wrap"><table><thead><tr>{columns.map(([key, label]) => <th key={key} scope="col">{label}</th>)}</tr></thead>
    <tbody>{rows.map((row, index) => <tr key={index}>{columns.map(([key]) => <td key={key}>{formatAiArtifactCell(row[key])}</td>)}</tr>)}</tbody></table></div>;
}

function AiAgentHandoffCard({ message, onHandoff }: { message: AiConversationMessage; onHandoff?: (card: { task: string; reason: string }, anchorMessageId: string) => void }) {
  const card = message.execution?.agentHandoff;
  if (message.role !== "assistant" || !card || !card.task.trim() || !card.reason.trim() || !onHandoff) return null;
  return <section className="ai-artifact-card" aria-label="交给 Agent 的建议">
    <header><div><strong>建议交给智能体 Agent</strong><small>{card.reason}</small></div></header>
    <p className="muted">{card.task}</p>
    <button type="button" className="secondary-button" onClick={() => onHandoff(card, message.id)}>交给 Agent</button>
  </section>;
}

function AiPromotionEvidenceCard({ message }: { message: AiConversationMessage }) {
  const evidence = message.execution?.promotionEvidence;
  if (message.role !== "assistant" || !evidence || !evidence.shopName?.trim() || evidence.shopName.length > 100
    || !/^20\d\d-\d\d-\d\d$/.test(evidence.startDate) || !/^20\d\d-\d\d-\d\d$/.test(evidence.endDate)
    || !/^\d+:[0-9a-f]{12}$/.test(evidence.sourceRevision)) return null;
  return <section className="ai-artifact-card" aria-label="本条回复的推广对象依据"><details>
    <summary>查看本条回答的对象依据 · {evidence.startDate} 至 {evidence.endDate} · 来源修订 {evidence.sourceRevision}</summary>
    {evidence.mode === "table" ? <>
      <p className="muted">{evidence.title || evidence.tableKey} · 第 {evidence.page ?? 1} 页 · 展示最多 5 行 / 匹配 {evidence.totalRows ?? 0} 行{evidence.hasMore ? "；其余可继续追问分页" : ""}</p>
      <PromotionEvidenceRows rows={evidence.rows ?? []} />
    </> : <>
      <p className="muted">精确对象：{evidence.target?.tableKey} · {evidence.target?.groupKey}。关联仅表示同一来源行的真实关系，各视角不可相加。</p>
      <PromotionEvidenceRows rows={evidence.targetEvidence ? [evidence.targetEvidence] : []} />
      {evidence.relationCoverage === "previous_only_not_queried" && <p role="status" className="muted">此对象仅在前期存在；本期关系不适用，前期 SKU/词关系未查询，不能把空列表当作没有关联。</p>}
      {(evidence.relations ?? []).map((item, index) => <div key={`${item.tableKey}-${index}`}>
        <p className="muted">{item.label} · 展示最多 2 行 / 匹配 {item.totalRows} 行</p><PromotionEvidenceRows rows={item.rows} />
      </div>)}
    </>}
  </details></section>;
}

function formatAiArtifactCell(value: AiArtifactCell | undefined) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

function AiAssistantView({
  currentUser,
  initialContextPrompt = "",
  initialPageContext = null,
  workspace = "chat",
  workspaceModule,
  compact = false,
  contextRequestId = 0,
  contextError = "",
  composerModeControl,
  onHandoffToAgent,
}: {
  currentUser: CurrentUser | null;
  initialContextPrompt?: string;
  initialPageContext?: AiPageContext | null;
  workspace?: "chat" | "management";
  workspaceModule?: AiPageModule;
  compact?: boolean;
  contextRequestId?: number;
  contextError?: string;
  composerModeControl?: import("react").ReactNode;
  /** B3: called with the handoff card plus a trailing summary of the most
   * recent Chat turns when the user presses "交给 Agent". AiConversationWorkspace
   * supplies this; it is absent (and the card's button hidden) everywhere else
   * AiAssistantView is mounted standalone. */
  onHandoffToAgent?: (payload: { task: string; reason: string; preferredEngine?: "codex"; files?: File[]; structuredHandoff?: AiStructuredHandoffPayload }) => void;
}) {
  const showChat = workspace === "chat";
  const showManagement = workspace === "management";
  const isAdmin = currentUser?.role === "admin" && !currentUser.scopeRestricted;
  const canChat = Boolean(currentUser && currentUser.role !== "viewer");
  const [modelItems, setModelItems] = useState<AiModelRecord[]>([]);
  const [availableChatModels, setAvailableChatModels] = useState<AiAvailableChatModel[]>([]);
  const [availableChatSkills, setAvailableChatSkills] = useState<AiChatSkill[]>([]);
  const [channelItems, setChannelItems] = useState<AiChannelRecord[]>([]);
  const [conversationItems, setConversationItems] = useState<AiConversationRecord[]>([]);
  const [conversationLoaded, setConversationLoaded] = useState(false);
  const [conversationPagination, setConversationPagination] = useState<AiConversationPagination>({ page: 1, pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false });
  const [activeConversationId, setActiveConversationId] = useState("");
  const [messages, setMessages] = useState<AiConversationMessage[]>([]);
  const [messagePagination, setMessagePagination] = useState<AiMessagePagination>({ pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false, nextBefore: null });
  const [messageDraft, setMessageDraft] = useState("");
  const [queuedFollowUp, setQueuedFollowUp] = useState<{ conversationKey: string; turnGeneration: number; text: string } | null>(null);
  const [pendingStoppedAsk, setPendingStoppedAsk] = useState<{ conversationKey: string; text: string } | null>(null);
  const [autoSendPending, setAutoSendPending] = useState<{ conversationId: string; conversationKey: string; turnGeneration: number; text: string } | null>(null);
  const [attachedImages, setAttachedImages] = useState<PendingChatImage[]>([]);
  const [attachedDocuments, setAttachedDocuments] = useState<PendingChatDocument[]>([]);
  const [stagedAttachments, setStagedAttachments] = useState<AiStagedAttachmentSummary[]>([]);
  const [activeProjectScope, setActiveProjectScope] = useState<AiProjectScopeSummary | null>(null);
  const [ephemeralMode, setEphemeralMode] = useState(false);
  const [selectionQuote, setSelectionQuote] = useState<AiSelectionQuote | null>(null);
  const [sentenceFeedbacks, setSentenceFeedbacks] = useState<AiSentenceFeedbackItem[]>([]);
  const pendingHandoffContextRef = useRef<AiStructuredHandoffPayload | null>(null);
  const explicitBlankConversationRef = useRef(false);
  const [preparingImages, setPreparingImages] = useState(false);
  const [archivedCount, setArchivedCount] = useState(0);
  const [showingArchived, setShowingArchived] = useState(false);
  const showingArchivedRef = useRef(false);
  const [pageContext, setPageContext] = useState<AiPageContext | null>(initialPageContext);
  const [selectedModelId, setSelectedModelId] = useState("");
  const [chatSettings, setChatSettings] = useState<ChatComposerSettings>(DEFAULT_CHAT_SETTINGS);
  const [modelDraft, setModelDraft] = useState<AiModelDraft>(() => newAiModelDraft());
  const [modelBaseUrlDirty, setModelBaseUrlDirty] = useState(false);
  const [channelDraft, setChannelDraft] = useState<AiChannelDraft>(() => newAiChannelDraft());
  const [chatLoading, setChatLoading] = useState(showChat);
  const [configurationState, setConfigurationState] = useState<AiConfigurationState>("idle");
  const [configurationLoaded, setConfigurationLoaded] = useState(false);
  const [configurationError, setConfigurationError] = useState("");
  const [configurationNotice, setConfigurationNotice] = useState("");
  const [costSummaryState, setCostSummaryState] = useState<AiConfigurationState>("idle");
  const [costSummary, setCostSummary] = useState<AiModelCostSummary | null>(null);
  const [costSummaryError, setCostSummaryError] = useState("");
  const [sending, setSending] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [liveAnswer, setLiveAnswer] = useState<LiveAiAnswer | null>(null);
  const [busyConversationId, setBusyConversationId] = useState("");
  const [switchingModel, setSwitchingModel] = useState(false);
  const [savingModel, setSavingModel] = useState(false);
  // B2 review point 4: input/output pricing must be both-empty or both-filled;
  // a mixed state must actually block submission, not just show an inline note.
  const [pricingValid, setPricingValid] = useState(true);
  const [savingChannel, setSavingChannel] = useState(false);
  const [busyConfigId, setBusyConfigId] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [loadingMoreConversations, setLoadingMoreConversations] = useState(false);
  const [loadingOlderMessages, setLoadingOlderMessages] = useState(false);
  const sendControllerRef = useRef<AbortController | null>(null);
  const stopRequestRef = useRef<{ controller: AbortController; active: boolean; cancelPoll?: () => void } | null>(null);
  const refreshControllerRef = useRef<AbortController | null>(null);
  const conversationControllerRef = useRef<AbortController | null>(null);
  const messageControllerRef = useRef<AbortController | null>(null);
  const expandControllerRef = useRef<AbortController | null>(null);
  const configurationControllerRef = useRef<AbortController | null>(null);
  const costSummaryControllerRef = useRef<AbortController | null>(null);
  const pendingChatRequestRef = useRef<PendingAiChatRequest | null>(null);
  const queuedFollowUpRef = useRef<{ conversationKey: string; turnGeneration: number; text: string } | null>(null);
  const pendingStoppedAskRef = useRef<{ conversationKey: string; text: string } | null>(null);
  const pendingReplaceDraftRef = useRef("");
  const turnGenerationRef = useRef(0);
  const readyToAutoSendRef = useRef<{ conversationId: string; conversationKey: string; turnGeneration: number; text: string } | null>(null);
  const refreshGenerationRef = useRef(0);
  const conversationGenerationRef = useRef(0);
  const messageGenerationRef = useRef(0);
  const configurationGenerationRef = useRef(0);
  const costSummaryGenerationRef = useRef(0);
  const knownTitlesRef = useRef<Map<string, string>>(new Map());
  const appliedContextPromptRef = useRef("");
  const mountedRef = useRef(true);
  const [recoveryBlocked, setRecoveryBlockedState] = useState(false);
  const recoveryBlockedRef = useRef(false);
  const setRecoveryBlocked = useCallback((blocked: boolean) => {
    recoveryBlockedRef.current = blocked;
    setRecoveryBlockedState(blocked);
  }, []);
  const [activatingConversation, setActivatingConversation] = useState(false);
  const conversationMutationRef = useRef(false);
  const conversationLoadedRef = useRef(false);
  const navigationGenerationRef = useRef(0);
  const searchQueryRef = useRef("");
  const skipAutoLoadConversationRef = useRef("");
  const pendingUrlConversationIdRef = useRef<string | null>(
    showChat && (workspaceModule ?? "ai") === "ai" && typeof window !== "undefined"
      ? (new URLSearchParams(window.location.search).get("conversationId")?.trim() || null)
      : null,
  );
  const urlConversationFallbackRef = useRef<{ requestedId: string; fallbackId: string } | null>(null);
  const dismissedContextKeyRef = useRef("");
  const currentContextRef = useRef(initialPageContext);
  useEffect(() => { currentContextRef.current = initialPageContext; }, [initialPageContext]);
  const conversationBusy = sending || stopping || chatLoading || activatingConversation || switchingModel || Boolean(busyConversationId);
  const chatModule = workspaceModule ?? "ai";
  const currentConversationKey = `${chatModule}:${activeConversationId || "__new__"}`;
  const clearQueuedFollowUp = useCallback((advanceTurn = false) => {
    if (advanceTurn) turnGenerationRef.current += 1;
    queuedFollowUpRef.current = null;
    readyToAutoSendRef.current = null;
    pendingReplaceDraftRef.current = "";
    pendingStoppedAskRef.current = null;
    setQueuedFollowUp(null);
    setAutoSendPending(null);
    setPendingStoppedAsk(null);
  }, []);
  const parkPendingStoppedAsk = useCallback((conversationKey: string, text: string) => {
    const item = { conversationKey, text };
    pendingStoppedAskRef.current = item;
    setPendingStoppedAsk(item);
    setMessageDraft("");
  }, []);
  const scheduleAutoSend = useCallback((conversationId: string, text: string) => {
    const conversationKey = `${chatModule}:${conversationId || "__new__"}`;
    const turnGeneration = turnGenerationRef.current;
    const item = { conversationKey, turnGeneration, text };
    queuedFollowUpRef.current = item;
    setQueuedFollowUp(item);
    const pendingNext = { conversationId, conversationKey, turnGeneration, text };
    readyToAutoSendRef.current = pendingNext;
    setAutoSendPending(pendingNext);
  }, [chatModule]);
  const restorePendingStoppedAskToDraft = useCallback((reasonNotice?: string) => {
    const parked = pendingStoppedAskRef.current;
    if (!parked) return false;
    pendingStoppedAskRef.current = null;
    setPendingStoppedAsk(null);
    setMessageDraft((current) => {
      if (!current.trim()) return parked.text;
      if (current.trim() === parked.text) return current;
      return `${parked.text}\n${current}`;
    });
    if (reasonNotice) setNotice(reasonNotice);
    return true;
  }, []);
  const restoreQueuedFollowUpToDraft = useCallback((reasonNotice: string) => {
    const queued = queuedFollowUpRef.current;
    readyToAutoSendRef.current = null;
    setAutoSendPending(null);
    if (!queued) return false;
    queuedFollowUpRef.current = null;
    setQueuedFollowUp(null);
    setMessageDraft((current) => {
      if (!current.trim()) return queued.text;
      if (current.trim() === queued.text) return current;
      return `${queued.text}\n${current}`;
    });
    setNotice(reasonNotice);
    return true;
  }, []);
  const previousChatModuleRef = useRef(chatModule);
  useEffect(() => {
    if (previousChatModuleRef.current !== chatModule) {
      previousChatModuleRef.current = chatModule;
      clearQueuedFollowUp(true);
    }
  }, [chatModule, clearQueuedFollowUp]);
  // Only the unified conversation shell (it passes the mode control) has these controls; drawers never read, write or send them.
  const settingsEnabled = composerModeControl != null;
  const settingsOwner = currentUser?.email;
  // A first message that created a conversation hands over the settings it was actually sent with.
  const adoptDraftSettings = useCallback((payload: AiChatPostPayload | undefined, conversationId: string) => {
    if (!settingsEnabled || !payload || payload.conversationId) return;
    writeChatSettings(chatSettingsKey(settingsOwner, chatModule, conversationId), normalizeChatSettings(payload));
    removeChatSettings(chatSettingsKey(settingsOwner, chatModule, ""));
  }, [settingsEnabled, settingsOwner, chatModule]);
  const recoveryKey = currentUser ? `teruisi.ai.pending.v1:${currentUser.email.toLowerCase()}:${chatModule}` : "";
  const rememberPending = useCallback((id: string | null) => {
    if (!recoveryKey) return;
    try { if (id) sessionStorage.setItem(recoveryKey, id); else sessionStorage.removeItem(recoveryKey); } catch { /* Server receipts remain authoritative. */ }
  }, [recoveryKey]);
  useEffect(() => {
    if (!initialPageContext) return;
    const key = JSON.stringify(initialPageContext);
    if (dismissedContextKeyRef.current && dismissedContextKeyRef.current === key) return;
    dismissedContextKeyRef.current = "";
    setPageContext(initialPageContext);
  }, [initialPageContext]);

  useEffect(() => {
    const prompt = Array.from(initialContextPrompt.trim()).slice(0, 4_000).join("");
    const contextKey = JSON.stringify(initialPageContext ?? null);
    const applicationKey = `${prompt}\n${contextRequestId || contextKey}`;
    if (!prompt || sending || applicationKey === appliedContextPromptRef.current) return;
    appliedContextPromptRef.current = applicationKey;
    setMessageDraft(prompt);
    setPageContext(initialPageContext);
    setNotice(initialPageContext
      ? `已带入“${initialPageContext.moduleLabel} / ${initialPageContext.view}”页面上下文；请确认问题后发送。`
      : "已带入页面问题草稿；请确认后发送。");
  }, [initialContextPrompt, initialPageContext, contextRequestId, sending]);

  const loadConfiguration = useCallback(async () => {
    const generation = ++configurationGenerationRef.current;
    configurationControllerRef.current?.abort();
    if (!isAdmin) {
      setModelItems([]);
      setChannelItems([]);
      setConfigurationLoaded(false);
      setConfigurationState("idle");
      setConfigurationError("");
      return;
    }
    const controller = new AbortController();
    configurationControllerRef.current = controller;
    setConfigurationState("loading");
    setConfigurationError("");
    try {
      const payload = await requestAiAssistantConfigurationWithIdentityRecovery({
        currentUser,
        signal: controller.signal,
      });
      if (controller.signal.aborted || generation !== configurationGenerationRef.current) return;
      setModelItems(payload.models);
      setChannelItems(payload.channels);
      setConfigurationLoaded(true);
      setConfigurationState("ready");
    } catch (reason) {
      if (controller.signal.aborted || generation !== configurationGenerationRef.current) return;
      setConfigurationError(reason instanceof Error ? reason.message : "读取 AI 配置失败");
      setConfigurationState("error");
    } finally {
      if (configurationControllerRef.current === controller) configurationControllerRef.current = null;
    }
  }, [currentUser, isAdmin]);

  const loadCostSummary = useCallback(async () => {
    if (!isAdmin) { setCostSummary(null); setCostSummaryState("idle"); setCostSummaryError(""); return; }
    const generation = ++costSummaryGenerationRef.current;
    costSummaryControllerRef.current?.abort();
    const controller = new AbortController();
    costSummaryControllerRef.current = controller;
    setCostSummaryState("loading"); setCostSummaryError("");
    try {
      const response = await fetch("/api/ai/model-costs", { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as (AiModelCostSummary & { error?: string }) | null;
      if (controller.signal.aborted || generation !== costSummaryGenerationRef.current) return;
      if (!response.ok || !payload) throw new Error(payload?.error || "读取费用汇总失败");
      setCostSummary(payload);
      setCostSummaryState("ready");
    } catch (reason) {
      if (controller.signal.aborted || generation !== costSummaryGenerationRef.current) return;
      setCostSummaryError(reason instanceof Error ? reason.message : "读取费用汇总失败");
      setCostSummaryState("error");
    } finally {
      if (costSummaryControllerRef.current === controller) costSummaryControllerRef.current = null;
    }
  }, [isAdmin]);

  const loadConversations = useCallback(async (options: { page?: number; append?: boolean; q?: string; archived?: boolean; signal?: AbortSignal } = {}) => {
    const page = options.page ?? 1;
    const generation = ++conversationGenerationRef.current;
    conversationControllerRef.current?.abort();
    const controller = new AbortController();
    conversationControllerRef.current = controller;
    const relayAbort = () => controller.abort();
    if (options.signal?.aborted) controller.abort();
    else options.signal?.addEventListener("abort", relayAbort, { once: true });
    try {
      const effectiveQuery = options.q !== undefined ? options.q : searchQueryRef.current;
      const effectiveArchived = options.archived !== undefined ? options.archived : showingArchivedRef.current;
      const payload = await requestAiConversationPageWithIdentityRecovery({
        currentUser,
        workspaceModule,
        page,
        pageSize: 30,
        q: effectiveQuery || undefined,
        archived: effectiveArchived,
        signal: controller.signal,
      });
      if (controller.signal.aborted || generation !== conversationGenerationRef.current) return;
      const items = payload.items ?? [];
      if (typeof payload.archivedCount === "number") setArchivedCount(payload.archivedCount);
      items.forEach((item) => {
        if (item.id && item.title) knownTitlesRef.current.set(item.id, item.title);
      });
      const models = payload.models ?? [];
      const firstLoad = !conversationLoadedRef.current;
      if (!options.append) { setConversationLoaded(true); conversationLoadedRef.current = true; }
      setConversationItems((current) => {
        if (!options.append) return items;
        const merged = new Map(current.map((item) => [item.id, item]));
        items.forEach((item) => merged.set(item.id, item));
        return Array.from(merged.values());
      });
      setConversationPagination(payload.pagination ?? { page, pageSize: 30, total: items.length, returned: items.length, truncated: false, hasMore: false });
      setAvailableChatModels(models);
      setAvailableChatSkills(payload.skills ?? []);
      setSelectedModelId((current) => models.some((model) => model.id === current) ? current : models.find((model) => model.isDefault)?.id || models[0]?.id || "");
      const requestedUrlConversationId = !options.append && firstLoad ? pendingUrlConversationIdRef.current : null;
      if (requestedUrlConversationId) {
        pendingUrlConversationIdRef.current = null;
        if (typeof window !== "undefined") {
          const nextUrl = new URL(window.location.href);
          if (nextUrl.searchParams.has("conversationId")) {
            nextUrl.searchParams.delete("conversationId");
            window.history.replaceState(window.history.state, "", `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`);
          }
        }
        urlConversationFallbackRef.current = {
          requestedId: requestedUrlConversationId,
          fallbackId: items.find((item) => item.id !== requestedUrlConversationId)?.id || "",
        };
      }
      if (!options.append && firstLoad && !explicitBlankConversationRef.current) {
        setActiveConversationId(current => requestedUrlConversationId || current || items[0]?.id || "");
      }
      const pending = pendingChatRequestRef.current;
      if (pending?.response && items.some((item) => item.id === pending.response!.conversationId)) {
        const synchronized = markPendingAiChatSynchronized(pending, {
          kind: "conversation",
          conversationId: pending.response.conversationId,
        });
        pendingChatRequestRef.current = synchronized;
        if (!synchronized) { rememberPending(null); setRecoveryBlocked(false); setNotice("消息已发送并完成服务端同步。"); }
      }
    } catch (reason) {
      if (controller.signal.aborted || generation !== conversationGenerationRef.current) return;
      throw reason;
    } finally {
      options.signal?.removeEventListener("abort", relayAbort);
      if (conversationControllerRef.current === controller) conversationControllerRef.current = null;
    }
  }, [currentUser, workspaceModule, rememberPending, setRecoveryBlocked]);

  const loadMessages = useCallback(async (conversationId: string, options: { before?: number | null; appendOlder?: boolean } = {}) => {
    const generation = ++messageGenerationRef.current;
    messageControllerRef.current?.abort();
    const controller = new AbortController();
    messageControllerRef.current = controller;
    try {
      const params = new URLSearchParams({ conversationId, pageSize: "30" });
      if (workspaceModule) params.set("workspaceModule", workspaceModule);
      if (options.before) params.set("before", String(options.before));
      const response = await fetch(`/api/ai/chat?${params.toString()}`, { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as { items?: AiConversationMessage[]; conversation?: AiConversationRecord; pagination?: AiMessagePagination; error?: string; code?: string } | null;
      if (!response.ok) {
        throw new ApiError({
          status: response.status,
          code: payload?.code,
          message: payload?.error || "读取对话失败",
        });
      }
      if (controller.signal.aborted || generation !== messageGenerationRef.current) return;
      const items = payload?.items ?? [];
      if ((workspaceModule && payload?.conversation?.id !== conversationId)
        || items.some(item => item.conversationId !== conversationId)) throw new Error("会话响应不匹配");
      if (!currentContextRef.current && !options.appendOlder) setPageContext(normalizeAiPageContext(payload?.conversation?.pageContext));
      const loadedConversation = payload?.conversation;
      if (loadedConversation?.id && loadedConversation.title) {
        knownTitlesRef.current.set(loadedConversation.id, loadedConversation.title);
      }
      if (!options.appendOlder && loadedConversation?.id === conversationId) {
        const isUrlDeepLink = urlConversationFallbackRef.current?.requestedId === conversationId;
        if (isUrlDeepLink) {
          urlConversationFallbackRef.current = null;
          setConversationItems((current) => (
            current.some((item) => item.id === loadedConversation.id)
              ? current
              : [loadedConversation, ...current]
          ));
        }
      }
      if (!options.appendOlder && payload?.conversation) {
        const isEph = Boolean(payload.conversation.ephemeral || payload.conversation.ephemeralExpiresAt);
        setEphemeralMode(isEph);
        setActiveProjectScope(isEph ? null : (payload.conversation.projectScopeSummary ?? null));
        setStagedAttachments(Array.isArray(payload.conversation.stagedAttachments) ? payload.conversation.stagedAttachments : []);
      }
      setMessages((current) => {
        if (!options.appendOlder) return items;
        const merged = new Map<string, AiConversationMessage>();
        items.forEach((item) => merged.set(item.id, item));
        current.forEach((item) => merged.set(item.id, item));
        return Array.from(merged.values());
      });
      setMessagePagination(payload?.pagination ?? { pageSize: 30, total: items.length, returned: items.length, truncated: false, hasMore: false, nextBefore: null });
      const pending = pendingChatRequestRef.current;
      if (pending?.response && pending.response.conversationId === conversationId
        && items.some((item) => item.id === pending.response!.assistantMessageId)) {
        const synchronized = markPendingAiChatSynchronized(pending, {
          kind: "message",
          conversationId,
          assistantMessageId: pending.response.assistantMessageId,
        });
        pendingChatRequestRef.current = synchronized;
        if (!synchronized) { rememberPending(null); setRecoveryBlocked(false); setNotice("消息已发送并完成服务端同步。"); }
      }
      void fetch(`/api/ai/chat-feedback?conversationId=${encodeURIComponent(conversationId)}`, { cache: "no-store" })
        .then(async (fbRes) => {
          if (!fbRes.ok || !mountedRef.current || generation !== messageGenerationRef.current) return;
          const fbPayload = await fbRes.json().catch(() => null) as { items?: AiSentenceFeedbackItem[] } | null;
          if (Array.isArray(fbPayload?.items) && mountedRef.current && generation === messageGenerationRef.current) {
            setSentenceFeedbacks(fbPayload.items);
          }
        })
        .catch(() => undefined);
    } catch (reason) {
      if (controller.signal.aborted || generation !== messageGenerationRef.current) return;
      throw reason;
    } finally {
      if (messageControllerRef.current === controller) messageControllerRef.current = null;
    }
  }, [workspaceModule, rememberPending, setRecoveryBlocked]);

  const expandMessage = async (id: string) => {
    const conversationId = activeConversationId;
    const generation = messageGenerationRef.current;
    expandControllerRef.current?.abort();
    const controller = new AbortController();
    expandControllerRef.current = controller;
    try {
      const params = new URLSearchParams({ conversationId, messageId: id });
      if (workspaceModule) params.set("workspaceModule", workspaceModule);
      const response = await fetch(`/api/ai/chat?${params}`, { cache: "no-store", signal: controller.signal });
      const payload = await response.json() as { items?: AiConversationMessage[]; error?: string };
      if (controller.signal.aborted) return;
      if (!response.ok) throw new Error(payload.error || "读取完整回复失败");
      const item = payload.items?.find(message => message.id === id && message.conversationId === conversationId);
      if (!item) throw new Error("消息响应不匹配");
      if (mountedRef.current && generation === messageGenerationRef.current) setMessages(current => current.map(message => message.id === id ? item : message));
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (mountedRef.current && generation === messageGenerationRef.current) setError(reason instanceof Error ? reason.message : "读取失败");
    } finally {
      if (expandControllerRef.current === controller) expandControllerRef.current = null;
    }
  };

  const showUnfinishedReceipt = useCallback((receipt: AiChatRequestReceipt) => {
    const notDispatched = receipt.status === "failed" && receipt.dispatchState === "not_sent";
    const dispatchedFailed = receipt.status === "failed" && receipt.dispatchState === "dispatched";
    const terminal = receipt.status === "cancelled" || receipt.status === "stopped" || notDispatched || dispatchedFailed;
    let restoredStoppedAsk = false;
    if (terminal) {
      if (!pendingReplaceDraftRef.current) {
        restoreQueuedFollowUpToDraft("上一轮未完成，排队消息已退回输入框草稿");
        restoredStoppedAsk = restorePendingStoppedAskToDraft();
      } else {
        clearQueuedFollowUp(true);
      }
      if (notDispatched || dispatchedFailed || receipt.status === "cancelled" || receipt.status === "stopped") rememberPending(null);
      if (receipt.conversationId) adoptDraftSettings(pendingChatRequestRef.current?.requestPayload, receipt.conversationId);
      pendingChatRequestRef.current = null;
      setRecoveryBlocked(false);
      setLiveAnswer(null);
      if (receipt.conversationId) setActiveConversationId(receipt.conversationId);
    } else {
      setRecoveryBlocked(true);
    }
    const restoredSuffix = restoredStoppedAsk ? " 暂存的新问题已退回输入框草稿。" : "";
    switch (receipt.status) {
      case "cancelled":
        setNotice(`已保存停止请求，未向模型发送。${restoredSuffix}`);
        break;
      case "stopped":
        setNotice(`已停止后续生成。已结束的模型调用和工具查询记录仍保留。${restoredSuffix}`);
        break;
      case "failed":
        setNotice(
          (notDispatched
            ? "原请求已经结束，未向模型发送。"
            : dispatchedFailed
              ? "原请求已发送至模型但执行失败，未自动重发。已解除锁定，可重新提问或新建对话。"
              : "原请求未确认，刷新可核对，也可新建对话。") + restoredSuffix,
        );
        break;
      case "stopping":
        setNotice("已保存停止请求，正在核对可能已发送的模型调用。刷新可查看状态，也可新建对话。");
        break;
      case "unknown":
        setNotice((receipt.cancelRequested ? "已保存停止请求。" : "") + "供应商执行结果未知。刷新可核对原请求，也可新建对话。");
        break;
      default:
        setNotice("停止尚未确认。已保留原请求号，请刷新核对，也可新建对话。");
    }
  }, [rememberPending, setRecoveryBlocked, adoptDraftSettings, clearQueuedFollowUp, restoreQueuedFollowUpToDraft, restorePendingStoppedAskToDraft]);

  const recoverPending = useCallback(async (signal: AbortSignal, explicitId?: string) => {
    let id = explicitId ?? null;
    if (!id && recoveryKey) {
      try { id = sessionStorage.getItem(recoveryKey); } catch { return; }
    }
    if (!id) return;
    const generation = navigationGenerationRef.current;
    const isCurrent = () => {
      if (!mountedRef.current || generation !== navigationGenerationRef.current) return false;
      if (explicitId) return pendingChatRequestRef.current?.clientRequestId === explicitId;
      try { return sessionStorage.getItem(recoveryKey) === id; } catch { return false; }
    };
    setRecoveryBlocked(true);
    const recovered = await recoverAiWorkspaceRequest({ clientRequestId: id, module: chatModule, signal, isCurrent });
    if (signal.aborted || !isCurrent()) return;
    if (recovered && "status" in recovered) {
      showUnfinishedReceipt(recovered);
    } else if (recovered) {
      const originalPrompt = pendingChatRequestRef.current?.requestPayload.message ?? "";
      rememberPending(null);
      adoptDraftSettings(pendingChatRequestRef.current?.requestPayload, recovered.conversationId);
      pendingChatRequestRef.current = null;
      const restoredStoppedAsk = restorePendingStoppedAskToDraft("原回复已同步完成，暂存的新问题已退回输入框草稿。");
      clearQueuedFollowUp(true);
      setRecoveryBlocked(false);
      setLiveAnswer(null);
      if (!restoredStoppedAsk) {
        setMessageDraft((current) => (originalPrompt && current.trim() === originalPrompt.trim() ? "" : current));
      }
      setMessages([]);
      setActiveConversationId(recovered.conversationId);
      await loadMessages(recovered.conversationId);
      if (signal.aborted || !mountedRef.current || generation !== navigationGenerationRef.current) return;
      setNotice(restoredStoppedAsk ? "原回复已同步完成，暂存的新问题已退回输入框草稿。" : "上次回复已恢复，可继续提问。");
    } else setNotice("上次请求尚未确认完成。刷新可核对原请求，也可新建对话。");
  }, [recoveryKey, chatModule, rememberPending, loadMessages, showUnfinishedReceipt, setRecoveryBlocked, adoptDraftSettings, clearQueuedFollowUp, restorePendingStoppedAskToDraft]);

  const refresh = useCallback(async () => {
    if (sendControllerRef.current || stopRequestRef.current?.active || conversationMutationRef.current) return;
    const generation = ++refreshGenerationRef.current;
    refreshControllerRef.current?.abort();
    const controller = new AbortController();
    refreshControllerRef.current = controller;
    setChatLoading(true); setError("");
    try {
      await loadConversations({ signal: controller.signal });
      await recoverPending(controller.signal);
    } catch (reason) {
      if (!controller.signal.aborted && generation === refreshGenerationRef.current) setError(reason instanceof Error ? reason.message : "AI 助理加载失败");
    } finally {
      if (refreshControllerRef.current === controller) refreshControllerRef.current = null;
      if (generation === refreshGenerationRef.current) setChatLoading(false);
    }
  }, [loadConversations, recoverPending]);

  useEffect(() => {
    if (!showChat) return;
    const timer = window.setTimeout(() => void refresh(), 0);
    return () => window.clearTimeout(timer);
  }, [refresh, showChat]);

  useEffect(() => {
    if (!showManagement || !isAdmin || configurationState !== "idle") return;
    void loadConfiguration();
  }, [configurationState, isAdmin, loadConfiguration, showManagement]);

  useEffect(() => {
    if (!showManagement || !isAdmin || costSummaryState !== "idle") return;
    void loadCostSummary();
  }, [costSummaryState, isAdmin, loadCostSummary, showManagement]);

  useEffect(() => {
    if (!showChat) return;
    if (!activeConversationId) {
      messageControllerRef.current?.abort();
      messageGenerationRef.current += 1;
      const timer = window.setTimeout(() => {
        setMessages([]);
        setMessagePagination({ pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false, nextBefore: null });
      }, 0);
      return () => window.clearTimeout(timer);
    }
    if (skipAutoLoadConversationRef.current === activeConversationId) {
      skipAutoLoadConversationRef.current = "";
      return;
    }
    if (urlConversationFallbackRef.current && urlConversationFallbackRef.current.requestedId !== activeConversationId) {
      urlConversationFallbackRef.current = null;
    }
    void loadMessages(activeConversationId)
      .catch((reason: unknown) => {
        if (reason instanceof Error && reason.name === "AbortError") return;
        const pendingFallback = urlConversationFallbackRef.current;
        if (
          pendingFallback
          && pendingFallback.requestedId === activeConversationId
          && reason instanceof ApiError
          && (reason.status === 404 || reason.status === 403)
        ) {
          urlConversationFallbackRef.current = null;
          setError("");
          setNotice(
            pendingFallback.fallbackId
              ? "链接指向的对话不存在或无权访问（可能属于其他管理员账号），已为你切换回默认对话。"
              : "链接指向的对话不存在或无权访问（可能属于其他管理员账号）。",
          );
          setActiveConversationId(pendingFallback.fallbackId);
          return;
        }
        setError(reason instanceof Error ? reason.message : "读取对话失败");
      });
    return () => {
      messageControllerRef.current?.abort();
      messageGenerationRef.current += 1;
    };
  }, [activeConversationId, loadMessages, showChat]);

  useEffect(() => {
    const activeConversation = conversationItems.find((item) => item.id === activeConversationId);
    if (!activeConversation?.modelId || !availableChatModels.some((model) => model.id === activeConversation.modelId)) return;
    const timer = window.setTimeout(() => setSelectedModelId(activeConversation.modelId ?? ""), 0);
    return () => window.clearTimeout(timer);
  }, [activeConversationId, availableChatModels, conversationItems]);

  useEffect(() => { mountedRef.current = true; return () => {
    mountedRef.current = false;
    stopRequestRef.current?.cancelPoll?.();
    sendControllerRef.current?.abort();
    refreshControllerRef.current?.abort();
    conversationControllerRef.current?.abort();
    messageControllerRef.current?.abort();
    expandControllerRef.current?.abort();
    configurationControllerRef.current?.abort();
    configurationGenerationRef.current += 1;
    costSummaryControllerRef.current?.abort();
    costSummaryGenerationRef.current += 1;
  }; }, []);

  const stopMessage = async (options?: { replaceDraft?: string }) => {
    const controller = sendControllerRef.current;
    const pending = pendingChatRequestRef.current;
    if (!controller || !pending || stopRequestRef.current?.active) return;
    const replaceDraft = options?.replaceDraft?.trim() || pendingReplaceDraftRef.current.trim();
    const hasReplaceDraft = Boolean(replaceDraft);
    const targetConversationKey = currentConversationKey;
    const stopNavGeneration = navigationGenerationRef.current;
    const moduleForStop = pending.requestPayload.workspaceModule ?? chatModule;
    const restoredQueued = !hasReplaceDraft && restoreQueuedFollowUpToDraft("上一轮未完成，排队消息已退回输入框草稿");
    const stop: { controller: AbortController; active: boolean; cancelPoll?: () => void } = { controller, active: true };
    stopRequestRef.current = stop;
    setStopping(true);
    setNotice(hasReplaceDraft
      ? "正在停止当前回复，停止完成后将自动发送新问题…"
      : restoredQueued
        ? "正在保存停止请求… 上一轮未完成，排队消息已退回输入框草稿。"
        : "正在保存停止请求…");
    // Abort the local SSE stream immediately for instant UI responsiveness while the server persists the stop receipt.
    controller.abort();
    const current = () => mountedRef.current && stopRequestRef.current === stop
      && pendingChatRequestRef.current?.clientRequestId === pending.clientRequestId;
    const stopStillCurrent = () => current() && navigationGenerationRef.current === stopNavGeneration;
    const finalizeReplacedSend = (resolvedConvId: string | null | undefined) => {
      if (!hasReplaceDraft) return;
      const nextConvId = resolvedConvId ?? activeConversationId ?? "";
      if (!mountedRef.current || stopRequestRef.current !== stop || navigationGenerationRef.current !== stopNavGeneration) return;
      if (recoveryBlockedRef.current || !canChat || (contextError && pageContext)) {
        setMessageDraft(replaceDraft);
        setNotice(contextError && pageContext
          ? "上一轮已停止，因当前页面上下文异常，新问题已保留在输入框草稿。"
          : "上一轮已停止，新问题已保留在输入框草稿，确认后可点击发送。");
        return;
      }
      scheduleAutoSend(nextConvId, replaceDraft);
      setMessageDraft("");
      setNotice("已停止上一轮回复，正在自动发送新问题…");
    };
    try {
      let receipt = await requestAiChatStop(pending.clientRequestId, pending.requestPayload.workspaceModule ?? "ai");
      if (!current()) return;

      if (hasReplaceDraft && receipt.status === "stopping") {
        setNotice("正在等待当前回复停止完成，随后将自动发送新问题…");
        const pollController = new AbortController();
        stop.cancelPoll = () => pollController.abort();
        const maxPolls = 8;
        let recoveredSuccessConvId: string | null = null;
        for (let attempt = 0; attempt < maxPolls; attempt += 1) {
          await new Promise<void>((resolve) => {
            const timer = window.setTimeout(resolve, 400);
            const onAbort = () => {
              window.clearTimeout(timer);
              resolve();
            };
            pollController.signal.addEventListener("abort", onAbort, { once: true });
            if (pollController.signal.aborted) onAbort();
          });
          if (!stopStillCurrent() || pollController.signal.aborted) return;
          try {
            const recovered = await recoverAiWorkspaceRequest({
              clientRequestId: pending.clientRequestId,
              module: moduleForStop,
              signal: pollController.signal,
              isCurrent: stopStillCurrent,
            });
            if (!stopStillCurrent() || pollController.signal.aborted) return;
            if (recovered && "status" in recovered) {
              receipt = recovered;
              if (receipt.status !== "stopping") break;
            } else if (recovered && !("status" in recovered)) {
              recoveredSuccessConvId = recovered.conversationId;
              break;
            }
          } catch {
            if (!stopStillCurrent() || pollController.signal.aborted) return;
            // Ignore transient poll errors and keep bounded polling until attempts are exhausted.
          }
        }
        stop.cancelPoll = undefined;
        if (recoveredSuccessConvId) {
          rememberPending(null);
          adoptDraftSettings(pendingChatRequestRef.current?.requestPayload, recoveredSuccessConvId);
          pendingChatRequestRef.current = null;
          clearQueuedFollowUp(true);
          setRecoveryBlocked(false);
          setLiveAnswer(null);
          setMessages([]);
          if (recoveredSuccessConvId !== activeConversationId) skipAutoLoadConversationRef.current = recoveredSuccessConvId;
          setActiveConversationId(recoveredSuccessConvId);
          await loadMessages(recoveredSuccessConvId).catch(() => undefined);
          finalizeReplacedSend(recoveredSuccessConvId);
          return;
        }
      }

      if (receipt.status === "succeeded") {
        if (!hasReplaceDraft) {
          await recoverPending(new AbortController().signal, pending.clientRequestId);
          return;
        }
        const pollController = new AbortController();
        stop.cancelPoll = () => pollController.abort();
        let recoveredSuccessConvId: string | null = null;
        try {
          const recovered = await recoverAiWorkspaceRequest({
            clientRequestId: pending.clientRequestId,
            module: moduleForStop,
            signal: pollController.signal,
            isCurrent: stopStillCurrent,
          });
          if (!stopStillCurrent()) return;
          if (recovered && "status" in recovered) {
            receipt = recovered;
          } else if (recovered && !("status" in recovered)) {
            recoveredSuccessConvId = recovered.conversationId;
          }
        } catch {
          if (!stopStillCurrent()) return;
        } finally {
          stop.cancelPoll = undefined;
        }
        if (recoveredSuccessConvId) {
          rememberPending(null);
          adoptDraftSettings(pendingChatRequestRef.current?.requestPayload, recoveredSuccessConvId);
          pendingChatRequestRef.current = null;
          clearQueuedFollowUp(true);
          setRecoveryBlocked(false);
          setLiveAnswer(null);
          setMessages([]);
          if (recoveredSuccessConvId !== activeConversationId) skipAutoLoadConversationRef.current = recoveredSuccessConvId;
          setActiveConversationId(recoveredSuccessConvId);
          await loadMessages(recoveredSuccessConvId).catch(() => undefined);
          finalizeReplacedSend(recoveredSuccessConvId);
          return;
        }
        if (receipt.status === "succeeded") {
          setRecoveryBlocked(true);
          parkPendingStoppedAsk(targetConversationKey, replaceDraft);
          setNotice("原回复结果待核实（已保留原请求号）。可将新问题在新对话发送，或稍后刷新核对原请求。");
          return;
        }
      }

      const notDispatched = receipt.status === "failed" && receipt.dispatchState === "not_sent";
      const dispatchedFailed = receipt.status === "failed" && receipt.dispatchState === "dispatched";
      const terminal = receipt.status === "cancelled" || receipt.status === "stopped" || notDispatched || dispatchedFailed;
      if (hasReplaceDraft && terminal && receipt.conversationId && receipt.conversationId !== activeConversationId) {
        skipAutoLoadConversationRef.current = receipt.conversationId;
      }
      showUnfinishedReceipt(receipt);
      if ((receipt.status === "cancelled" || receipt.status === "stopped")
        && receipt.conversationId && receipt.conversationId === activeConversationId) {
        await loadMessages(receipt.conversationId).catch(() => undefined);
      } else if (hasReplaceDraft && terminal && receipt.conversationId) {
        await loadMessages(receipt.conversationId).catch(() => undefined);
      }
      if (hasReplaceDraft) {
        if (terminal) {
          finalizeReplacedSend(receipt.conversationId);
        } else if (stopStillCurrent()) {
          parkPendingStoppedAsk(targetConversationKey, replaceDraft);
        }
      }
    } catch {
      if (!current()) return;
      setRecoveryBlocked(true);
      if (hasReplaceDraft) {
        parkPendingStoppedAsk(targetConversationKey, replaceDraft);
        setNotice("已停止等待，停止请求尚未确认。原对话已锁定防重复扣费，可将新问题在新对话发送。");
      } else {
        setNotice("已停止等待，停止请求尚未确认。请刷新核对原请求，也可新建对话。");
      }
    } finally {
      stop.cancelPoll = undefined;
      pendingReplaceDraftRef.current = "";
      stop.active = false;
      if (mountedRef.current && stopRequestRef.current === stop) setStopping(false);
    }
  };

  const queueFollowUp = (text: string): boolean => {
    const trimmed = text.trim();
    if (!trimmed || !canChat || recoveryBlockedRef.current || !sending || stopping || !sendControllerRef.current || stopRequestRef.current?.active) return false;
    const replacing = Boolean(queuedFollowUpRef.current);
    const item = {
      conversationKey: currentConversationKey,
      turnGeneration: turnGenerationRef.current,
      text: trimmed,
    };
    queuedFollowUpRef.current = item;
    setQueuedFollowUp(item);
    setMessageDraft("");
    setNotice(replacing ? "已更新排队消息，当前回复完成后自动发送。" : "已排入下一轮，当前回复完成后自动发送。");
    return true;
  };

  const editQueuedFollowUp = () => {
    const queued = queuedFollowUpRef.current;
    if (!queued) return;
    queuedFollowUpRef.current = null;
    readyToAutoSendRef.current = null;
    setAutoSendPending(null);
    setQueuedFollowUp(null);
    setMessageDraft((current) => current.trim() ? `${queued.text}\n${current}` : queued.text);
  };

  const cancelQueuedFollowUp = () => {
    if (!queuedFollowUpRef.current) return;
    queuedFollowUpRef.current = null;
    readyToAutoSendRef.current = null;
    setAutoSendPending(null);
    setQueuedFollowUp(null);
    setNotice("已撤回排队消息。");
  };

  const stopAndAsk = (nextText: string) => {
    const trimmed = nextText.trim();
    if (!trimmed) return;
    const canStop = Boolean(sendControllerRef.current && pendingChatRequestRef.current && !stopRequestRef.current?.active);
    if (!canStop) {
      pendingReplaceDraftRef.current = "";
      return;
    }
    pendingReplaceDraftRef.current = trimmed;
    setMessageDraft(trimmed);
    queuedFollowUpRef.current = null;
    readyToAutoSendRef.current = null;
    pendingStoppedAskRef.current = null;
    setAutoSendPending(null);
    setQueuedFollowUp(null);
    setPendingStoppedAsk(null);
    void stopMessage({ replaceDraft: trimmed });
  };

  // Per-conversation settings live in this browser only; they are re-read when the conversation changes.
  useEffect(() => { if (settingsEnabled) setChatSettings(readChatSettings(chatSettingsKey(settingsOwner, chatModule, activeConversationId))); }, [settingsEnabled, settingsOwner, chatModule, activeConversationId]);
  const supportedThinking = availableChatModels.find(model => model.id === selectedModelId)?.supportedThinkingLevels ?? [];
  // A saved level that the selected model does not list falls back to the model's own configuration.
  const effectiveThinkingLevel = chatSettings.thinkingLevel && supportedThinking.includes(chatSettings.thinkingLevel) ? chatSettings.thinkingLevel : "";
  const changeChatSettings = (patch: Partial<ChatComposerSettings>) => {
    if (!settingsEnabled) return;
    // A stored thinking level is only replaced when the patch sets it explicitly.
    const next = { ...chatSettings, ...patch };
    setChatSettings(next);
    writeChatSettings(chatSettingsKey(settingsOwner, chatModule, activeConversationId), next);
  };

  const addImages = async (files: File[]) => {
    if (!files.length || !canChat || sending || stopping || preparingImages) return;
    setError("");
    setPreparingImages(true);
    try {
      const next = [...attachedImages];
      let totalBytes = next.reduce((sum, item) => sum + item.sizeBytes, 0);
      let compressedCount = 0;
      const warnings: string[] = [];
      for (const file of files) {
        if (next.length >= CHAT_IMAGE_MAX_COUNT) {
          warnings.push(`单条消息最多附带 ${CHAT_IMAGE_MAX_COUNT} 张图片。`);
          break;
        }
        try {
          const remaining = CHAT_IMAGE_TOTAL_BYTES - totalBytes;
          const prepared = await prepareImageAttachment(file, {
            maxBytes: Math.min(512 * 1024, Math.max(96 * 1024, remaining)),
            targetBytes: Math.min(340 * 1024, Math.max(96 * 1024, remaining)),
          });
          if (totalBytes + prepared.sizeBytes > CHAT_IMAGE_TOTAL_BYTES) {
            warnings.push(`图片总大小不能超过 ${formatAttachmentSize(CHAT_IMAGE_TOTAL_BYTES)}，已跳过“${file.name || "未命名"}”。`);
            continue;
          }
          totalBytes += prepared.sizeBytes;
          if (prepared.compressed) compressedCount += 1;
          next.push(prepared);
        } catch (reason) {
          warnings.push(reason instanceof Error ? reason.message : "图片处理失败。");
        }
      }
      if (!mountedRef.current) return;
      setAttachedImages(next);
      if (warnings.length) setError(warnings[0]!);
      else if (next.length > attachedImages.length) {
        const selectedModel = availableChatModels.find((item) => item.id === selectedModelId);
        const visionHint = selectedModel && selectedModel.modelType !== "vision" ? " 若当前模型不支持识图，请在下方切换带“视觉”标记的模型。" : "";
        setNotice(`${compressedCount > 0 ? "已自动压缩并添加图片。" : "已添加图片到本条消息。"}${visionHint}`);
      }
    } finally {
      if (mountedRef.current) setPreparingImages(false);
    }
  };

  const removeImage = (id: string) => {
    setAttachedImages((current) => current.filter((item) => item.id !== id));
  };

  const addDocuments = async (files: File[]) => {
    if (!files.length || !canChat || sending || stopping || preparingImages) return;
    setError("");
    setPreparingImages(true);
    try {
      const next = [...attachedDocuments];
      let totalBytes = next.reduce((sum, item) => sum + item.sizeBytes, 0);
      const warnings: string[] = [];
      for (const file of files) {
        if (next.length >= CHAT_DOCUMENT_MAX_COUNT) {
          warnings.push(`单条消息最多附带 ${CHAT_DOCUMENT_MAX_COUNT} 份直读文档。`);
          break;
        }
        try {
          const prepared = await prepareDocumentAttachment(file);
          if (totalBytes + prepared.sizeBytes > CHAT_DOCUMENT_TOTAL_BYTES) {
            warnings.push(`单条消息文档总大小不能超过 ${formatAttachmentSize(CHAT_DOCUMENT_TOTAL_BYTES)}，已跳过“${file.name || "未命名"}”。`);
            continue;
          }
          totalBytes += prepared.sizeBytes;
          next.push(prepared);
        } catch (reason) {
          warnings.push(reason instanceof Error ? reason.message : "文档处理失败。");
        }
      }
      if (!mountedRef.current) return;
      setAttachedDocuments(next);
      if (warnings.length) setError(warnings[0]!);
      else if (next.length > attachedDocuments.length) {
        setNotice(`已添加 ${next.length - attachedDocuments.length} 份文档到本条消息，发送后将自动解析正文与表格。`);
      }
    } finally {
      if (mountedRef.current) setPreparingImages(false);
    }
  };

  const removeDocument = (id: string) => {
    setAttachedDocuments((current) => current.filter((item) => item.id !== id));
  };

  const sendMessage = async (
    overrideMessage?: string,
    turnOptions?: {
      selectionQuote?: AiSelectionQuote | null;
      rewriteSpec?: AiRewriteSpec | null;
      replaceMessageId?: string | null;
      activeVersionMessageId?: string | null;
    },
  ) => {
    const text = (overrideMessage !== undefined ? overrideMessage : messageDraft).trim();
    const sentDraft = overrideMessage === undefined ? messageDraft : "";
    const sentImages = overrideMessage === undefined ? attachedImages : [];
    const sentDocuments = overrideMessage === undefined ? attachedDocuments : [];
    const activeRewrite = turnOptions?.rewriteSpec ?? null;
    const activeReplaceId = turnOptions?.replaceMessageId ?? null;
    const consumedDraftQuote = turnOptions?.selectionQuote === undefined && overrideMessage === undefined && !activeReplaceId && !activeRewrite;
    const activeQuote = turnOptions?.selectionQuote !== undefined
      ? turnOptions.selectionQuote
      : (consumedDraftQuote ? selectionQuote : null);
    const activeVersionId = turnOptions?.activeVersionMessageId ?? resolveLatestActiveVersionMessageId(messages, activeConversationId);
    const hasImages = sentImages.length > 0;
    const hasDocuments = sentDocuments.length > 0;
    if ((!text && !hasImages && !hasDocuments && !activeRewrite) || conversationBusy || preparingImages || conversationMutationRef.current || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current || (contextError && pageContext) || !canChat) return;
    const startedConversationId = activeConversationId;
    const thisTurnGeneration = ++turnGenerationRef.current;
    queuedFollowUpRef.current = null;
    readyToAutoSendRef.current = null;
    pendingReplaceDraftRef.current = "";
    pendingStoppedAskRef.current = null;
    setQueuedFollowUp(null);
    setAutoSendPending(null);
    setPendingStoppedAsk(null);
    if (overrideMessage === undefined) {
      setMessageDraft("");
      setAttachedImages([]);
      setAttachedDocuments([]);
    }
    // Only clear composer selectionQuote when THIS send actually consumed it.
    if (consumedDraftQuote && activeQuote) {
      setSelectionQuote(null);
    }
    const displayPrompt = text || (activeRewrite ? "按指定方式轻量重写" : (hasDocuments && !hasImages ? "请阅读并分析附带的文档" : "请查看并分析附带的图片"));
    const imagePayloads: ChatImagePayload[] | undefined = hasImages
      ? sentImages.map(({ name, mimeType, base64 }) => ({ name, mimeType, base64 }))
      : undefined;
    const documentPayloads: ChatDocumentPayload[] | undefined = hasDocuments
      ? sentDocuments.map(({ name, mimeType, base64 }) => ({ name, mimeType, base64 }))
      : undefined;
    const previewImages = hasImages
      ? sentImages.map(({ name, previewUrl, sizeBytes }) => ({ name, previewUrl, sizeBytes }))
      : undefined;
    const sentHandoffContext = pendingHandoffContextRef.current
      ? fitHandoffContextWithinBytes(pendingHandoffContextRef.current, 7500)
      : null;
    const requestPayload = {
      conversationId: activeConversationId || undefined,
      modelId: selectedModelId || undefined,
      message: text,
      title: Array.from(text || sentDocuments[0]?.name || sentImages[0]?.name || "新对话").slice(0, 40).join(""),
      workspaceModule,
      pageContext: workspaceModule ? pageContext : pageContext ?? undefined,
      ...(settingsEnabled ? chatSettingsRequestFields({ ...chatSettings, thinkingLevel: effectiveThinkingLevel }) : {}),
      ...(imagePayloads ? { images: imagePayloads } : {}),
      ...(documentPayloads ? { documents: documentPayloads } : {}),
      ...(ephemeralMode ? { ephemeral: true } : activeProjectScope ? { projectId: activeProjectScope.projectId } : {}),
      ...(sentHandoffContext ? { handoffContext: sentHandoffContext } : {}),
      ...(activeQuote && !activeRewrite ? { selectionQuote: activeQuote } : {}),
      ...(activeRewrite ? { rewriteSpec: activeRewrite } : {}),
      ...(activeReplaceId ? { replaceMessageId: activeReplaceId } : {}),
      ...(activeVersionId && startedConversationId && !activeReplaceId && !activeRewrite ? { activeVersionMessageId: activeVersionId } : {}),
    } satisfies AiChatPostPayload;
    pendingHandoffContextRef.current = null;
    const pendingRequest = resolvePendingAiChatRequest(pendingChatRequestRef.current, requestPayload);
    rememberPending(pendingRequest.clientRequestId);
    pendingChatRequestRef.current = pendingRequest;
    const clientRequestId = pendingRequest.clientRequestId;
    const controller = new AbortController();
    sendControllerRef.current = controller;
    stopRequestRef.current = null;
    const stopWasRequested = () => stopRequestRef.current?.controller === controller;
    setSending(true); setError(""); setNotice("");
    setLiveAnswer({ prompt: displayPrompt, images: previewImages, content: "", stage: "正在连接", tools: [], toolSteps: [], progressNotes: [] });
    let deltaBuffer = "";
    let deltaTimer: ReturnType<typeof setTimeout> | undefined;
    let hasFlushedDelta = false;
    const flushDelta = () => {
      clearTimeout(deltaTimer); deltaTimer = undefined;
      const content = deltaBuffer; deltaBuffer = "";
      if (content && mountedRef.current) {
        hasFlushedDelta = true;
        setLiveAnswer(current => current ? { ...current, content: (current.content + content).slice(0, MAX_AI_REPLY_CHARACTERS) } : null);
      }
    };
    try {
      const response = await fetch("/api/ai/chat", {
        method: "POST",
        headers: { "content-type": "application/json", accept: "text/event-stream" },
        body: JSON.stringify({ ...pendingRequest.requestPayload, clientRequestId }),
        signal: controller.signal,
      });
      const payload = (response.ok && response.headers.get("content-type")?.includes("text/event-stream")
        ? await readAiChatStream(response, (event, value) => {
          if (!mountedRef.current || stopWasRequested()) return;
          if (event === "delta") {
            deltaBuffer += value.content as string;
            if (!hasFlushedDelta) {
              flushDelta();
            } else if (!deltaTimer) {
              deltaTimer = setTimeout(flushDelta, 32);
            }
            return;
          }
          if (event === "reset") { clearTimeout(deltaTimer); deltaTimer = undefined; deltaBuffer = ""; hasFlushedDelta = false; }
          else { flushDelta(); }
          setLiveAnswer(current => {
            if (!current) return current;
            if (event === "reset") {
              const note = typeof value.progressNote === "string" ? value.progressNote.trim().slice(0, 300) : "";
              const existingNotes = current.progressNotes ?? [];
              const nextNotes = note && !existingNotes.includes(note)
                ? [...existingNotes, note].slice(-4)
                : existingNotes;
              return {
                ...current,
                content: "",
                stage: typeof value.stage === "string" ? value.stage : "正在生成",
                thinking: false,
                progressNotes: nextNotes,
              };
            }
            if (event === "status") return {
              ...current,
              stage: typeof value.stage === "string" ? value.stage : current.stage,
              thinking: value.phase === "thinking" ? true : value.phase ? false : current.thinking,
            };
            if (event === "tool" && typeof value.title === "string") {
              const step: AiToolStepInfo = {
                id: typeof value.id === "string" ? value.id : undefined,
                name: typeof value.name === "string" ? value.name : value.title,
                title: value.title,
                status: value.status === "running" ? "running" : value.ok === true ? "succeeded" : "failed",
                ok: value.ok === true,
                durationMs: typeof value.durationMs === "number" ? value.durationMs : undefined,
                summary: typeof value.summary === "string" ? value.summary : undefined,
                rowCount: typeof value.rowCount === "number" ? value.rowCount : undefined,
                truncated: value.truncated === true ? true : undefined,
              };
              const existingSteps = current.toolSteps ?? [];
              const idx = step.id ? existingSteps.findIndex(item => item.id === step.id) : -1;
              const nextSteps = idx >= 0
                ? existingSteps.map((item, i) => (i === idx ? step : item))
                : [...existingSteps, step].slice(0, 24);
              const nextTools = value.ok === true && !current.tools.includes(value.title)
                ? [...current.tools, value.title].slice(0, 74)
                : current.tools;
              return { ...current, tools: nextTools, toolSteps: nextSteps, thinking: false };
            }
            return current;
          });
        }, controller.signal)
        : await response.json().catch(() => null)) as {
        conversationId?: string;
        assistantMessageId?: string;
        reply?: string;
        execution?: AiExecutionInfo;
        modelId?: string | null;
        outcome?: AiConversationMessage["messageKind"] | "answered";
        artifacts?: AiTableArtifact[];
        error?: string;
        code?: string;
      } | null;
      if (!mountedRef.current) return;
      if (!response.ok) {
        throw new AiChatStreamError(payload?.error || "发送失败", payload?.code || "service_unavailable");
      }
      if (!payload?.conversationId || !payload.assistantMessageId || typeof payload.reply !== "string") {
        throw new Error("模型已响应，但服务端消息回执不完整；已保留请求号，请刷新后确认。");
      }
      const conversationId = payload.conversationId;
      pendingChatRequestRef.current = attachPendingAiChatResponse(pendingRequest, {
        conversationId,
        assistantMessageId: payload.assistantMessageId,
      });
      clearTimeout(deltaTimer); deltaBuffer = "";
      setLiveAnswer(null);
      if (payload?.execution?.stagedAttachments) {
        setStagedAttachments(payload.execution.stagedAttachments);
      }
      if (payload?.execution?.ephemeral?.enabled) {
        setEphemeralMode(true);
        setActiveProjectScope(null);
      } else if (payload?.execution?.projectScopeSummary) {
        setActiveProjectScope(payload.execution.projectScopeSummary);
      }
      if (payload?.modelId) setSelectedModelId(payload.modelId);
      adoptDraftSettings(pendingRequest.requestPayload, conversationId);
      if (conversationId !== activeConversationId) {
        skipAutoLoadConversationRef.current = conversationId;
      }
      const currentQueued = queuedFollowUpRef.current as { conversationKey: string; turnGeneration: number; text: string } | null;
      if (!startedConversationId && thisTurnGeneration === turnGenerationRef.current && currentQueued?.conversationKey === `${chatModule}:__new__` && currentQueued.turnGeneration === thisTurnGeneration) {
        const promotedEarly = { ...currentQueued, conversationKey: `${chatModule}:${conversationId}` };
        queuedFollowUpRef.current = promotedEarly;
        setQueuedFollowUp(promotedEarly);
      }
      setActiveConversationId(conversationId);
      const visibleMessage: AiConversationMessage = {
        id: payload.assistantMessageId,
        conversationId,
        role: "assistant",
        content: payload.reply,
        messageKind: payload.outcome === "context_reset" || payload.outcome === "help" ? payload.outcome : "message",
        createdAt: new Date().toISOString(),
        artifacts: payload.artifacts ?? [],
        execution: payload.execution,
        contentBytes: new TextEncoder().encode(payload.reply).byteLength,
        contentTruncated: false,
      };
      const reqPayload = pendingRequest.requestPayload;
      const isReplacingAssistant = Boolean(
        reqPayload.rewriteSpec?.replaceAsVersion
        || (reqPayload.replaceMessageId && messages.some((m) => m.id === reqPayload.replaceMessageId && m.role === "assistant")),
      );
      const optimisticUserMessage: AiConversationMessage | null = reqPayload.message && !isReplacingAssistant
        ? {
            id: `pending-user-${clientRequestId}`,
            conversationId,
            role: "user",
            content: reqPayload.message,
            messageKind: "message",
            createdAt: new Date().toISOString(),
            artifacts: [],
            contentBytes: new TextEncoder().encode(pendingRequest.requestPayload.message).byteLength,
            contentTruncated: false,
          }
        : null;
      setMessages((current) => {
        const scoped = current.every((item) => item.conversationId === conversationId) ? current : [];
        const withUser = optimisticUserMessage && !scoped.some((item) => item.role === "user" && item.content === optimisticUserMessage.content)
          ? [...scoped, optimisticUserMessage]
          : scoped;
        return withUser.some((item) => item.id === visibleMessage.id) ? withUser : [...withUser, visibleMessage];
      });
      setNotice("消息已发送，正在核对服务端对话记录；核对完成前会保留原请求号。");
      await Promise.allSettled([
        loadConversations(),
        loadMessages(conversationId),
      ]);
      const sameTurn = thisTurnGeneration === turnGenerationRef.current;
      const queued = queuedFollowUpRef.current;
      const exactConversationKey = `${chatModule}:${conversationId}`;
      const matchesConversation = Boolean(
        queued && queued.turnGeneration === thisTurnGeneration && (
          queued.conversationKey === exactConversationKey
          || (!startedConversationId && queued.conversationKey === `${chatModule}:__new__`)
        ),
      );
      if (pendingChatRequestRef.current?.clientRequestId === clientRequestId) {
        if (sameTurn && queued) {
          restoreQueuedFollowUpToDraft("上一轮未完成，排队消息已退回输入框草稿。");
        } else {
          setNotice("消息已发送，但服务端同步尚未完整确认；原请求号已保留，再试只会读取原结果，不会重复调用模型。");
        }
      } else if (sameTurn && queued && !stopWasRequested() && !recoveryBlockedRef.current && !pendingChatRequestRef.current) {
        if (matchesConversation) {
          const promoted = queued.conversationKey === exactConversationKey
            ? queued
            : { ...queued, conversationKey: exactConversationKey };
          queuedFollowUpRef.current = promoted;
          setQueuedFollowUp(promoted);
          const pendingNext = {
            conversationId,
            conversationKey: exactConversationKey,
            turnGeneration: thisTurnGeneration,
            text: promoted.text,
          };
          readyToAutoSendRef.current = pendingNext;
          setAutoSendPending(pendingNext);
        } else {
          restoreQueuedFollowUpToDraft("会话已切换，排队消息已退回输入框草稿。");
        }
      }
    } catch (reason) {
      if (!mountedRef.current) { clearTimeout(deltaTimer); return; }
      flushDelta();
      const sameTurn = thisTurnGeneration === turnGenerationRef.current;
      if (stopWasRequested()) {
        setLiveAnswer(current => current ? { ...current, stage: "正在保存停止请求…" } : null);
        return;
      }
      const shouldRelease = reason instanceof AiChatStreamError && shouldReleasePendingAiChatRequest(reason.code);
      if (shouldRelease) {
        setLiveAnswer(current => current && current.content.trim()
          ? { ...current, incomplete: false, stage: "本次回复未保存，可直接重试" }
          : null);
        pendingChatRequestRef.current = null;
        rememberPending(null);
        if (sentHandoffContext && !pendingHandoffContextRef.current) {
          pendingHandoffContextRef.current = sentHandoffContext;
        }
      } else {
        setLiveAnswer(current => current ? { ...current, incomplete: true, stage: "连接已结束" } : null);
        // The browser cannot infer a durable outcome from a transport or
        // stream error. Keep this request fenced until recovery or New.
        setRecoveryBlocked(true);
      }
      const restoredQueued = sameTurn && queuedFollowUpRef.current
        ? restoreQueuedFollowUpToDraft(
            shouldRelease
              ? "上一轮未完成，排队消息已退回输入框草稿。"
              : "原请求结果尚未确认，排队消息已退回输入框草稿；请刷新核对原请求，也可新建对话。",
          )
        : false;
      if (!shouldRelease && !restoredQueued) {
        setNotice("原请求结果尚未确认。刷新可核对原请求，也可新建对话。");
      }
      if (shouldRelease && overrideMessage === undefined && (sentDraft || sentImages.length || sentDocuments.length || (consumedDraftQuote && activeQuote))) {
        if (sentDraft && !restoredQueued) {
          setMessageDraft((current) => current.trim() ? current : sentDraft);
        }
        if (sentImages.length) {
          setAttachedImages((current) => current.length ? current : sentImages);
        }
        if (sentDocuments.length) {
          setAttachedDocuments((current) => current.length ? current : sentDocuments);
        }
        if (consumedDraftQuote && activeQuote) {
          setSelectionQuote((prev) => prev ?? activeQuote);
        }
      }
      if (!controller.signal.aborted && !(reason instanceof AiChatStreamError && reason.code === "ai_chat_result_unknown")) {
        setError(reason instanceof Error ? reason.message : "发送失败");
      }
    } finally {
      if (sendControllerRef.current === controller) sendControllerRef.current = null;
      if (mountedRef.current) setSending(false);
    }
  };

  useEffect(() => {
    if (!autoSendPending) return;
    const ready = readyToAutoSendRef.current;
    if (!ready || ready.turnGeneration !== autoSendPending.turnGeneration || ready.conversationKey !== autoSendPending.conversationKey) return;
    if (sending || stopping || chatLoading || activatingConversation || switchingModel || busyConversationId || preparingImages) return;
    if (ready.turnGeneration !== turnGenerationRef.current || ready.conversationId !== activeConversationId || ready.conversationKey !== currentConversationKey) return;
    if (recoveryBlocked || recoveryBlockedRef.current || !canChat || (contextError && pageContext)) {
      readyToAutoSendRef.current = null;
      setAutoSendPending(null);
      restoreQueuedFollowUpToDraft(
        contextError && pageContext
          ? "当前页面上下文异常，排队消息已退回输入框草稿。"
          : "当前无法自动发送，排队消息已退回输入框草稿。",
      );
      return;
    }
    if (conversationMutationRef.current || pendingChatRequestRef.current || sendControllerRef.current || stopRequestRef.current?.active) return;
    const queued = queuedFollowUpRef.current;
    if (!queued || queued.turnGeneration !== ready.turnGeneration || queued.conversationKey !== ready.conversationKey) {
      readyToAutoSendRef.current = null;
      setAutoSendPending(null);
      return;
    }
    readyToAutoSendRef.current = null;
    setAutoSendPending(null);
    queuedFollowUpRef.current = null;
    setQueuedFollowUp(null);
    void sendMessage(ready.text);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoSendPending, sending, stopping, recoveryBlocked, chatLoading, activatingConversation, switchingModel, busyConversationId, preparingImages, activeConversationId, currentConversationKey, canChat, contextError, pageContext, restoreQueuedFollowUpToDraft]);

  const handleSelectClarification = (_messageId: string, answerText: string): boolean => {
    const trimmed = answerText.trim();
    if (!trimmed || !canChat || recoveryBlockedRef.current || stopping || stopRequestRef.current?.active || (contextError && pageContext)) return false;
    if (sending && sendControllerRef.current) {
      return queueFollowUp(trimmed);
    }
    if (conversationBusy || preparingImages || conversationMutationRef.current || sendControllerRef.current) return false;
    void sendMessage(trimmed);
    return true;
  };

  const resetToNewConversation = useCallback((opts?: { keepProjectScope?: boolean; keepEphemeral?: boolean }) => {
    explicitBlankConversationRef.current = true;
    pendingHandoffContextRef.current = null;
    navigationGenerationRef.current += 1;
    clearQueuedFollowUp(true);
    rememberPending(null);
    setRecoveryBlocked(false);
    messageControllerRef.current?.abort();
    messageGenerationRef.current += 1;
    setActiveConversationId("");
    setMessages([]);
    setLiveAnswer(null);
    setMessagePagination({ pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false, nextBefore: null });
    setMessageDraft("");
    setAttachedImages([]);
    setAttachedDocuments([]);
    setStagedAttachments([]);
    setSelectionQuote(null);
    setSentenceFeedbacks([]);
    if (!opts?.keepProjectScope) setActiveProjectScope(null);
    if (!opts?.keepEphemeral) setEphemeralMode(false);
    dismissedContextKeyRef.current = "";
    setPageContext(currentContextRef.current ?? null);
    pendingChatRequestRef.current = null;
    setError("");
    setNotice("");
    setSelectedModelId(availableChatModels.find((model) => model.isDefault)?.id || availableChatModels[0]?.id || "");
    if (settingsEnabled) {
      setChatSettings(readChatSettings(chatSettingsKey(settingsOwner, chatModule, "")));
    }
  }, [availableChatModels, chatModule, clearQueuedFollowUp, rememberPending, setRecoveryBlocked, settingsEnabled, settingsOwner]);

  const isPrimaryChatSurface = showChat && !compact && (!workspaceModule || workspaceModule === "ai");

  const applyProjectChatIntent = useCallback((rawIntent: unknown) => {
    const intent = parseProjectChatIntent(rawIntent);
    if (!intent) return;
    if (sendControllerRef.current || pendingChatRequestRef.current) {
      setNotice(`收到切换至专题项目《${intent.projectName}》的请求；当前仍有在途回复未收口，请待完成后再点击「在项目内开启对话」。`);
      return;
    }
    resetToNewConversation({ keepProjectScope: false, keepEphemeral: false });
    setEphemeralMode(false);
    setActiveProjectScope({
      projectId: intent.projectId,
      projectName: intent.projectName,
      hasInstructions: intent.hasInstructions,
      instructionsChars: intent.instructionsChars,
      fileCount: intent.fileCount,
      fileNames: intent.fileNames,
      noteCount: intent.noteCount,
    });
    setNotice(`已进入专题项目《${intent.projectName}》对话空间，发送后将自动引用项目指令与资料。`);
  }, [resetToNewConversation]);

  useEffect(() => {
    if (!isPrimaryChatSurface) return;
    const key = projectChatStorageKey(currentUser?.email);
    try {
      const saved = sessionStorage.getItem(key);
      if (saved) {
        // Synchronously block refresh()'s firstLoad auto-select before deferring applyProjectChatIntent.
        explicitBlankConversationRef.current = true;
        sessionStorage.removeItem(key);
        const parsed = JSON.parse(saved) as unknown;
        window.setTimeout(() => applyProjectChatIntent(parsed), 0);
      }
    } catch { /* Ignore malformed storage. */ }
    if (typeof window === "undefined" || typeof window.addEventListener !== "function") return;
    const onProjectEvent = (event: Event) => {
      const custom = event as CustomEvent<unknown>;
      try { sessionStorage.removeItem(key); } catch { /* ignore */ }
      applyProjectChatIntent(custom.detail);
    };
    window.addEventListener(PROJECT_CHAT_EVENT, onProjectEvent);
    return () => window.removeEventListener?.(PROJECT_CHAT_EVENT, onProjectEvent);
  }, [isPrimaryChatSurface, currentUser?.email, applyProjectChatIntent]);

  const toggleEphemeralMode = () => {
    if (conversationBusy || conversationMutationRef.current) return;
    if (!ephemeralMode) {
      resetToNewConversation({ keepProjectScope: false, keepEphemeral: true });
      setActiveProjectScope(null);
      setEphemeralMode(true);
      setNotice("已开启临时对话：不读取个人记忆与项目资料，不留长期历史，24 小时后自动清理。");
    } else if (activeConversationId) {
      resetToNewConversation({ keepProjectScope: false, keepEphemeral: false });
      setNotice("已退出临时会话并切换为新的常规空白对话。");
    } else {
      setEphemeralMode(false);
      setNotice("已关闭临时对话，恢复常规会话模式。");
    }
  };

  const startNewConversation = () => {
    if (conversationBusy || conversationMutationRef.current) return;
    resetToNewConversation();
  };

  const sendPendingStoppedAskInNew = () => {
    const parked = pendingStoppedAskRef.current;
    const nextText = parked?.text.trim() ?? "";
    if (!nextText || conversationBusy || conversationMutationRef.current || sendControllerRef.current || stopRequestRef.current?.active || !canChat) return;
    resetToNewConversation();
    scheduleAutoSend("", nextText);
  };

  const dismissPendingStoppedAsk = () => {
    pendingStoppedAskRef.current = null;
    setPendingStoppedAsk(null);
  };

  const openConversation = async (conversationId: string) => {
    if (conversationBusy || conversationMutationRef.current || conversationId === activeConversationId) return;
    conversationMutationRef.current = true;
    setActivatingConversation(true);
    navigationGenerationRef.current += 1;
    messageControllerRef.current?.abort();
    messageGenerationRef.current += 1;
    setError("");
    if (!recoveryBlockedRef.current) setNotice("");
    try {
      if (workspaceModule && canChat) {
        const response = await fetch("/api/ai/conversations", {
          method: "PATCH", headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "activate", conversationId, workspaceModule }),
        });
        if (!response.ok) throw new Error("未能保存本次会话选择，请重试。");
      }
      if (!mountedRef.current) return;
      clearQueuedFollowUp(true);
      explicitBlankConversationRef.current = false;
      pendingHandoffContextRef.current = null;
      if (recoveryBlockedRef.current) {
        setMessageDraft("");
      } else {
        pendingChatRequestRef.current = null;
        rememberPending(null);
      }
      setMessages([]);
      setAttachedImages([]);
      setAttachedDocuments([]);
      setStagedAttachments([]);
    setSelectionQuote(null);
    setSentenceFeedbacks([]);
      const targetConv = conversationItems.find((c) => c.id === conversationId);
      const targetIsEph = Boolean(targetConv?.ephemeral || targetConv?.ephemeralExpiresAt);
      setEphemeralMode(targetIsEph);
      if (targetIsEph) setActiveProjectScope(null);
      else if (targetConv?.projectScopeSummary !== undefined) setActiveProjectScope(targetConv.projectScopeSummary ?? null);
      else setActiveProjectScope(null);
      setMessagePagination({ pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false, nextBefore: null });
      setActiveConversationId(conversationId);
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "打开对话失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setActivatingConversation(false);
    }
  };

  const loadMoreConversations = async () => {
    if (conversationBusy || !conversationPagination.hasMore || loadingMoreConversations) return;
    setLoadingMoreConversations(true); setError("");
    try {
      await loadConversations({ page: conversationPagination.page + 1, append: true });
    } catch (reason) {
      if (!(reason instanceof Error && reason.name === "AbortError")) setError(reason instanceof Error ? reason.message : "读取更多对话失败");
    } finally {
      setLoadingMoreConversations(false);
    }
  };

  const loadOlderMessages = async () => {
    if (!activeConversationId || !messagePagination.hasMore || !messagePagination.nextBefore || loadingOlderMessages) return;
    setLoadingOlderMessages(true); setError("");
    try {
      await loadMessages(activeConversationId, { before: messagePagination.nextBefore, appendOlder: true });
    } catch (reason) {
      if (!(reason instanceof Error && reason.name === "AbortError")) setError(reason instanceof Error ? reason.message : "读取更早消息失败");
    } finally {
      setLoadingOlderMessages(false);
    }
  };

  const changeConversationModel = async (modelId: string) => {
    if (conversationBusy || conversationMutationRef.current || recoveryBlocked || recoveryBlockedRef.current) return;
    pendingChatRequestRef.current = null;
    rememberPending(null);
    if (!activeConversationId) {
      setSelectedModelId(modelId);
      return;
    }
    conversationMutationRef.current = true;
    setSwitchingModel(true); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ conversationId: activeConversationId, modelId }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiConversationRecord; error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok || !payload?.item || payload.item.id !== activeConversationId) throw new Error(payload?.error || "切换对话模型失败");
      setSelectedModelId(modelId);
      setConversationItems((items) => items.map((item) => item.id === payload.item?.id ? payload.item : item));
      setNotice(`本对话后续消息将使用“${availableChatModels.find((model) => model.id === modelId)?.name || "所选模型"}”。`);
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "切换对话模型失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setSwitchingModel(false);
    }
  };

  const renameConversation = async (conversationId: string, title: string) => {
    const trimmed = title.trim();
    if (!trimmed || conversationBusy || conversationMutationRef.current || !canChat) return;
    conversationMutationRef.current = true;
    setBusyConversationId(conversationId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "rename", conversationId, title: trimmed }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiConversationRecord; error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok || !payload?.item) throw new Error(payload?.error || "重命名对话失败");
      setConversationItems((items) => items.map((item) => item.id === payload.item?.id ? payload.item : item));
      setNotice(`对话已重命名为“${payload.item.title}”。`);
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "重命名对话失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const toggleArchivedView = () => {
    const next = !showingArchivedRef.current;
    showingArchivedRef.current = next;
    setShowingArchived(next);
    void loadConversations({ page: 1, archived: next }).catch((reason: unknown) => {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "切换归档列表失败");
    });
  };

  const archiveConversation = async (conversationId: string, shouldArchive: boolean) => {
    if (conversationBusy || conversationMutationRef.current || !canChat) return;
    conversationMutationRef.current = true;
    setBusyConversationId(conversationId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: shouldArchive ? "archive" : "unarchive", conversationId }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiConversationRecord; error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok || !payload?.item) throw new Error(payload?.error || (shouldArchive ? "归档对话失败" : "恢复对话失败"));
      setNotice(shouldArchive ? `对话「${payload.item.title}」已移入归档夹。` : `对话「${payload.item.title}」已恢复至活跃列表。`);
      if (activeConversationId === conversationId && shouldArchive && !showingArchivedRef.current) {
        clearQueuedFollowUp(true);
        setActiveConversationId("");
        setMessages([]);
        setEphemeralMode(false);
        setActiveProjectScope(null);
        setStagedAttachments([]);
    setSelectionQuote(null);
    setSentenceFeedbacks([]);
        setAttachedImages([]);
        setAttachedDocuments([]);
        pendingHandoffContextRef.current = null;
      }
      await loadConversations({ page: 1, archived: showingArchivedRef.current });
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "更新归档状态失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const rewindToMessage = async (messageId: string, inclusive: boolean = false): Promise<boolean> => {
    if (!activeConversationId || conversationBusy || conversationMutationRef.current || !canChat) return false;
    conversationMutationRef.current = true;
    setBusyConversationId(activeConversationId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "rewind", conversationId: activeConversationId, messageId, inclusive }),
      });
      const payload = await response.json().catch(() => null) as { supersededCount?: number; error?: string } | null;
      if (!mountedRef.current) return false;
      if (!response.ok) throw new Error(payload?.error || "回退消息失败");
      await loadMessages(activeConversationId);
      if (!inclusive) {
        setNotice(`已回退至该节点（隐藏 ${payload?.supersededCount ?? 0} 条后续消息，计费与审计记录完整保留）。`);
      }
      return true;
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "回退消息失败");
      return false;
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const editAndResendMessage = async (messageId: string, nextContent: string) => {
    const trimmed = nextContent.trim();
    if (!trimmed || !activeConversationId || conversationBusy || preparingImages || conversationMutationRef.current
      || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current || Boolean(contextError && pageContext) || !canChat) return;
    pendingChatRequestRef.current = null;
    rememberPending(null);
    await sendMessage(trimmed, { replaceMessageId: messageId, selectionQuote: null });
  };

  const regenerateMessage = async (messageId: string) => {
    if (!activeConversationId || conversationBusy || preparingImages || conversationMutationRef.current
      || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current || Boolean(contextError && pageContext) || !canChat) return;
    const idx = messages.findIndex((m) => m.id === messageId && m.conversationId === activeConversationId);
    const pairedUser = idx >= 0
      ? messages.slice(0, idx).reverse().find((m) => m.role === "user")
      : undefined;
    pendingChatRequestRef.current = null;
    rememberPending(null);
    await sendMessage(pairedUser?.content || "请重新回答上一个问题", { replaceMessageId: messageId, selectionQuote: null });
  };

  const rewriteMessage = async (spec: AiRewriteSpec) => {
    if (!activeConversationId || conversationBusy || preparingImages || conversationMutationRef.current
      || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current || Boolean(contextError && pageContext) || !canChat) return;
    const modeLabel = {
      concise: "精简",
      expand: "展开",
      to_table: "转表格",
      for_store_manager: "改给店长看",
    }[spec.mode];
    pendingChatRequestRef.current = null;
    rememberPending(null);
    await sendMessage(
      spec.selectedText ? `请将所选段落按「${modeLabel}」重写` : `请将上一条回复按「${modeLabel}」重写`,
      { rewriteSpec: spec, selectionQuote: null },
    );
  };

  const switchVersion = async (targetMessageId: string) => {
    if (!activeConversationId || conversationBusy || conversationMutationRef.current
      || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current || !canChat) return;
    const convId = activeConversationId;
    const navGen = navigationGenerationRef.current;
    let fallbackLabel = "";
    for (const msg of messages) {
      const hit = msg.versionGroup?.versions.find((v) => v.messageId === targetMessageId);
      if (hit?.versionLabel) { fallbackLabel = hit.versionLabel; break; }
    }
    conversationMutationRef.current = true;
    setBusyConversationId(convId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "switch_version", conversationId: convId, messageId: targetMessageId }),
      });
      const payload = await response.json().catch(() => null) as { error?: string; versionLabel?: string } | null;
      if (!mountedRef.current || navGen !== navigationGenerationRef.current) return;
      if (!response.ok) throw new Error(payload?.error || "切换回答版本失败");
      clearQueuedFollowUp(true);
      setSelectionQuote(null);
      await loadMessages(convId);
      if (!mountedRef.current || navGen !== navigationGenerationRef.current) return;
      setNotice(`已切换至「${payload?.versionLabel || fallbackLabel || "目标版本"}」，后续追问将绑定当前所看版本。`);
    } catch (reason) {
      if (mountedRef.current && navGen === navigationGenerationRef.current) {
        setError(reason instanceof Error ? reason.message : "切换回答版本失败");
      }
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const requestCanvasPartialEdit = async (spec: AiCanvasEditSpec): Promise<string | null> => {
    if (!activeConversationId || !canChat || conversationBusy || conversationMutationRef.current
      || sendControllerRef.current || stopRequestRef.current?.active
      || recoveryBlocked || recoveryBlockedRef.current) {
      throw new Error("当前会话正在处理或存在待核实请求，请稍后再发起局部续改。");
    }
    const convId = activeConversationId;
    const navGen = navigationGenerationRef.current;
    conversationMutationRef.current = true;
    setBusyConversationId(convId);
    try {
      const clientRequestId = `web-canvas-edit-${Date.now()}-${crypto.randomUUID()}`;
      const response = await fetch("/api/ai/chat", {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify({
          clientRequestId,
          conversationId: convId,
          modelId: selectedModelId || undefined,
          message: spec.instruction,
          title: (conversationItems.find((c) => c.id === convId)?.title || "报告局部续改").slice(0, 40),
          workspaceModule,
          canvasEditSpec: spec,
          ...(ephemeralMode ? { ephemeral: true } : activeProjectScope ? { projectId: activeProjectScope.projectId } : {}),
        }),
      });
      const payload = await response.json().catch(() => null) as { reply?: string; error?: string } | null;
      if (!mountedRef.current || navGen !== navigationGenerationRef.current) return null;
      if (!response.ok) {
        throw new Error(payload?.error || "局部续改失败，已保留原内容。");
      }
      return typeof payload?.reply === "string" ? payload.reply : null;
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const submitSentenceFeedback = async (input: {
    messageId: string;
    selectedSentence: string;
    errorReason: AiSentenceErrorReason;
    effectScope: AiSentenceEffectScope;
    correctionNote?: string;
  }): Promise<{ ok: boolean; error?: string }> => {
    if (!activeConversationId) return { ok: false, error: "当前无活跃会话" };
    if (ephemeralMode && input.effectScope !== "this_turn") {
      return { ok: false, error: "临时对话不落跨会话偏好或项目规则，仅支持「仅本次」。" };
    }
    if (!activeProjectScope && input.effectScope === "this_project") {
      return { ok: false, error: "当前对话未绑定专题项目，无法设为「本项目」生效。" };
    }
    const convId = activeConversationId;
    const navGen = navigationGenerationRef.current;
    try {
      const response = await fetch("/api/ai/chat-feedback", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          action: "submit",
          conversationId: convId,
          messageId: input.messageId,
          selectedSentence: input.selectedSentence,
          errorReason: input.errorReason,
          effectScope: input.effectScope,
          ...(input.correctionNote ? { correctionNote: input.correctionNote } : {}),
        }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiSentenceFeedbackItem; error?: string; code?: string } | null;
      if (!mountedRef.current || navGen !== navigationGenerationRef.current) {
        return { ok: false, error: "会话已切换，已忽略过期响应。" };
      }
      if (!response.ok) {
        return {
          ok: false,
          error: payload?.error || (response.status === 422 ? "公司统一业务口径受最高层保护，不会被个人反馈篡改。" : "提交句级纠偏失败"),
        };
      }
      if (payload?.item) {
        setSentenceFeedbacks((cur) => [payload.item!, ...cur.filter((x) => x.id !== payload.item!.id)]);
        setNotice("已记录句级错因反馈，可随时撤回。");
      }
      return { ok: true };
    } catch (reason) {
      return { ok: false, error: reason instanceof Error ? reason.message : "提交失败" };
    }
  };

  const withdrawSentenceFeedback = async (feedbackId: string): Promise<{ ok: boolean; error?: string }> => {
    if (!activeConversationId) return { ok: false, error: "当前无活跃会话" };
    const convId = activeConversationId;
    const navGen = navigationGenerationRef.current;
    try {
      const response = await fetch("/api/ai/chat-feedback", {
        method: "POST",
        headers: { "content-type": "application/json" },
        // Backend strictly allows only { action, conversationId, feedbackId } for withdraw.
        body: JSON.stringify({
          action: "withdraw",
          conversationId: convId,
          feedbackId,
        }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiSentenceFeedbackItem; error?: string } | null;
      if (!mountedRef.current || navGen !== navigationGenerationRef.current) {
        return { ok: false, error: "会话已切换，已忽略过期响应。" };
      }
      if (!response.ok) {
        const msg = payload?.error || "撤回反馈失败";
        setError(msg);
        return { ok: false, error: msg };
      }
      if (payload?.item) {
        setSentenceFeedbacks((cur) => [payload.item!, ...cur.filter((x) => x.id !== payload.item!.id)]);
      } else {
        setSentenceFeedbacks((cur) => {
          const exists = cur.some((x) => x.id === feedbackId);
          if (exists) return cur.map((x) => (x.id === feedbackId ? { ...x, status: "withdrawn" } : x));
          for (const msg of messages) {
            const hit = msg.execution?.sentenceFeedbacks?.find((x) => x.id === feedbackId);
            if (hit) return [{ ...hit, messageId: hit.messageId || msg.id, status: "withdrawn" }, ...cur];
          }
          return cur;
        });
      }
      setNotice("已撤回该条句级纠偏反馈。");
      return { ok: true };
    } catch (reason) {
      return { ok: false, error: reason instanceof Error ? reason.message : "撤回失败" };
    }
  };

  const forkFromMessage = async (messageId: string) => {
    if (!activeConversationId || conversationBusy || conversationMutationRef.current || !canChat) return;
    conversationMutationRef.current = true;
    setBusyConversationId(activeConversationId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "fork", conversationId: activeConversationId, messageId }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiConversationRecord; copiedMessages?: number; error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok || !payload?.item) throw new Error(payload?.error || "分叉新会话失败");
      const newConv = payload.item;
      if (showingArchivedRef.current) {
        showingArchivedRef.current = false;
        setShowingArchived(false);
      }
      clearQueuedFollowUp(true);
      setActiveConversationId(newConv.id);
      setSentenceFeedbacks([]);
      setSelectionQuote(null);
      setNotice(`已从此处创建分支会话「${newConv.title}」（继承 ${payload.copiedMessages ?? 0} 条消息）。`);
      await Promise.allSettled([loadConversations({ page: 1, archived: false }), loadMessages(newConv.id)]);
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "分叉新会话失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const compressConversationContext = async () => {
    if (!activeConversationId || conversationBusy || conversationMutationRef.current || !canChat) return;
    conversationMutationRef.current = true;
    setBusyConversationId(activeConversationId); setError(""); setNotice("");
    try {
      const response = await fetch("/api/ai/conversations", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "compress", conversationId: activeConversationId }),
      });
      const payload = await response.json().catch(() => null) as { compressedCount?: number; error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok) throw new Error(payload?.error || "压缩上下文失败");
      await loadMessages(activeConversationId);
      setNotice(`已将前 ${payload?.compressedCount ?? 0} 条消息压缩为保数字摘要断点，释放后续上下文空间。`);
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "压缩上下文失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const searchConversations = (q: string) => {
    searchQueryRef.current = q;
    void loadConversations({ page: 1, q }).catch(() => undefined);
  };

  const saveMemoryFromChat = async (draftMemory: { kind: "preference" | "glossary" | "business_context"; key: string; content: string }) => {
    if (ephemeralMode) {
      throw new Error("临时对话模式下不保存长期个人记忆。");
    }
    setError(""); setNotice("");
    const response = await fetch("/api/ai/memories", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ confirmed: true, kind: draftMemory.kind, key: draftMemory.key, content: draftMemory.content }),
    });
    const payload = await response.json().catch(() => null) as { item?: { key: string }; duplicate?: boolean; error?: string } | null;
    if (!response.ok) throw new Error(payload?.error || "保存个人记忆失败");
    if (mountedRef.current) {
      setNotice(payload?.duplicate ? "相同个人记忆已存在，未重复写入。" : `已保存为个人记忆（仅自己生效）“${payload?.item?.key ?? draftMemory.key}”，后续提问自动生效。`);
    }
  };

  // B2-1: Lossless structured handoff (replaces legacy 3-turn x 300-char truncation).
  const handleHandoff = (card: { task: string; reason: string }, anchorMessageId: string) => {
    if (!onHandoffToAgent) return;
    const anchorIndex = messages.findIndex(item => item.id === anchorMessageId);
    const scopedMessages = anchorIndex >= 0 ? messages.slice(0, anchorIndex + 1) : messages;
    const structuredHandoff = buildStructuredHandoff({
      messages: scopedMessages.map(m => ({
        id: m.id,
        role: m.role,
        content: m.content,
        messageKind: m.messageKind,
        evidenceItems: m.execution?.evidenceItems,
      })),
      draftInput: messageDraft,
      stagedAttachments,
      projectScopeSummary: ephemeralMode ? null : activeProjectScope,
      targetMode: "agent",
      initialGoal: card.task,
    });
    const task = formatStructuredHandoffPrompt(structuredHandoff);
    onHandoffToAgent({ task, reason: card.reason, structuredHandoff });
  };

  const handleStructuredHandoff = (payload: AiStructuredHandoffPayload, extraFiles?: File[]) => {
    if (payload.targetMode === "research") {
      if (sendControllerRef.current || pendingChatRequestRef.current) {
        setNotice("当前仍有在途回复未收口，请待完成后再发起深度研究交接。");
        return;
      }
      const nextPrompt = formatStructuredHandoffPrompt(payload);
      resetToNewConversation({ keepProjectScope: !ephemeralMode, keepEphemeral: false });
      pendingHandoffContextRef.current = payload;
      setMessageDraft(nextPrompt);
      setNotice("已建立深度研究新会话并载入结构化交接上下文（首轮发送将随 handoffContext 一并核验，审批权限保持默认只读）。");
      return;
    }
    if (!onHandoffToAgent) return;
    onHandoffToAgent({
      task: formatStructuredHandoffPrompt(payload),
      reason: "复杂任务结构化交接",
      preferredEngine: payload.targetMode === "agent" || extraFiles?.length ? "codex" : undefined,
      files: extraFiles,
      structuredHandoff: payload,
    });
  };

  const deleteConversation = async (item: AiConversationRecord) => {
    if (conversationBusy || conversationMutationRef.current || !canChat || !window.confirm(`确定删除对话“${item.title}”吗？对话消息和生成的数据产物将一并删除，此操作无法撤销。`)) return;
    conversationMutationRef.current = true;
    setBusyConversationId(item.id); setError(""); setNotice("");
    try {
      const response = await fetch(`/api/ai/conversations?id=${encodeURIComponent(item.id)}`, { method: "DELETE" });
      const payload = await response.json().catch(() => null) as { error?: string } | null;
      if (!mountedRef.current) return;
      if (!response.ok) throw new Error(payload?.error || "删除对话失败");
      const remaining = conversationItems.filter((conversation) => conversation.id !== item.id);
      setConversationItems(current => current.filter(conversation => conversation.id !== item.id));
      if (activeConversationId === item.id) {
        clearQueuedFollowUp(true);
        messageControllerRef.current?.abort();
        messageGenerationRef.current += 1;
        const nextConv = remaining[0];
        setActiveConversationId(nextConv?.id || "");
        setMessages([]);
        setMessagePagination({ pageSize: 30, total: 0, returned: 0, truncated: false, hasMore: false, nextBefore: null });
        const nextIsEph = Boolean(nextConv?.ephemeral || nextConv?.ephemeralExpiresAt);
        setEphemeralMode(nextConv ? nextIsEph : false);
        setActiveProjectScope(nextConv && !nextIsEph ? (nextConv.projectScopeSummary ?? null) : null);
        setStagedAttachments([]);
    setSelectionQuote(null);
    setSentenceFeedbacks([]);
        setAttachedImages([]);
        setAttachedDocuments([]);
        pendingHandoffContextRef.current = null;
      }
      setNotice(`对话“${item.title}”已删除。`);
      await loadConversations();
    } catch (reason) {
      if (mountedRef.current) setError(reason instanceof Error ? reason.message : "删除对话失败");
    } finally {
      conversationMutationRef.current = false;
      if (mountedRef.current) setBusyConversationId("");
    }
  };

  const saveModel = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!pricingValid) { setConfigurationError("输入单价和输出单价必须同时填写，不能只填一项；请修正后再保存。"); return; }
    setSavingModel(true); setConfigurationError(""); setConfigurationNotice("");
    try {
      const { baseUrl, ...draftWithoutBaseUrl } = modelDraft;
      const requestPayload = modelDraft.id && !modelBaseUrlDirty
        ? draftWithoutBaseUrl
        : { ...draftWithoutBaseUrl, baseUrl };
      const response = await fetch("/api/ai/models", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(requestPayload) });
      const payload = await response.json().catch(() => null) as { item?: AiModelRecord; error?: string } | null;
      if (!response.ok || !payload?.item) throw new Error(payload?.error || "保存模型失败");
      setConfigurationNotice(`模型“${payload.item.name}”已保存。`);
      setModelDraft(newAiModelDraft());
      setModelBaseUrlDirty(false);
      await loadConfiguration();
    } catch (reason) { setConfigurationError(reason instanceof Error ? reason.message : "保存模型失败"); }
    finally { setSavingModel(false); }
  };

  const saveChannel = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSavingChannel(true); setConfigurationError(""); setConfigurationNotice("");
    try {
      const response = await fetch("/api/ai/channels", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(channelDraft) });
      const payload = await response.json().catch(() => null) as { item?: AiChannelRecord; error?: string } | null;
      if (!response.ok || !payload?.item) throw new Error(payload?.error || "保存渠道失败");
      setConfigurationNotice(`渠道“${payload.item.name}”已保存。`);
      setChannelDraft(newAiChannelDraft());
      await loadConfiguration();
    } catch (reason) { setConfigurationError(reason instanceof Error ? reason.message : "保存渠道失败"); }
    finally { setSavingChannel(false); }
  };

  const testConfiguration = async (type: "model" | "channel", id: string, testMode = "connection", expectedVersion?: number) => {
    const native = type === "model" && testMode === "structured_output";
    if (native && !window.confirm("确认测试 Skill 原生 JSON Schema？供应商可能对这次合成请求计费。")) return;
    if (type === "model" && testMode === "thinking_levels" && !window.confirm("测思考档会对该模型支持的每个思考档位各发一次真实请求（每档最多约 2048 个输出 token，最多 8 档），产生真实供应商费用，确认继续？")) return;
    setBusyConfigId(`${type}:${id}`); setConfigurationError(""); setConfigurationNotice("");
    try {
      const attempt = native ? await probeAttempt(currentUser?.email ?? "", `schema:${id}:${expectedVersion}`) : null;
      const response = await fetch(type === "model" ? "/api/ai/models" : "/api/ai/channels", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ action: "test", id, ...(type === "model" ? { testMode } : {}), ...(attempt ? { expectedVersion, clientRequestId: attempt.clientRequestId } : {}) }) });
      const payload = await response.json().catch(() => null) as { ok?: boolean; message?: string; error?: string; code?: string } | null;
      if (!response.ok) {
        if (response.status < 500 && (response.status !== 409 || payload?.code === "conflict")) attempt?.finish();
        throw new Error(payload?.error || "连通性测试失败");
      }
      if (attempt) {
        if (typeof payload?.ok !== "boolean") throw new Error("未取得模型测试回执");
        attempt.finish();
        if (!payload.ok) throw new Error(payload.message || "Skill 原生 JSON Schema 测试未通过");
      }
      setConfigurationNotice(payload?.message || "连通性测试成功。");
      await loadConfiguration();
    } catch (reason) { setConfigurationError(reason instanceof Error ? reason.message : "能力测试失败"); await loadConfiguration(); }
    finally { setBusyConfigId(""); }
  };

  const deleteConfiguration = async (type: "model" | "channel", id: string, name: string, expectedVersion?: number) => {
    if (busyConfigId || !window.confirm(type === "model"
      ? `确定删除模型“${name}”吗？密钥和配置将被删除，历史对话和执行记录会保留。原对话继续使用时需重新选择模型。`
      : `确定删除“${name}”吗？已保存的密钥和回调配置将一并删除。`)) return;
    setBusyConfigId(`${type}:${id}`); setConfigurationError(""); setConfigurationNotice("");
    try {
      const query = type === "model"
        ? `?id=${encodeURIComponent(id)}&expectedVersion=${encodeURIComponent(String(expectedVersion))}`
        : `?id=${encodeURIComponent(id)}`;
      const response = await fetch(`${type === "model" ? "/api/ai/models" : "/api/ai/channels"}${query}`, { method: "DELETE" });
      const payload = await response.json().catch(() => null) as { error?: string } | null;
      if (!response.ok) throw new Error(payload?.error || "删除失败");
      if (type === "model" && modelDraft.id === id) {
        setModelDraft(newAiModelDraft());
        setModelBaseUrlDirty(false);
      }
      setConfigurationNotice(`“${name}”已删除。`);
      await loadConfiguration();
    } catch (reason) { setConfigurationError(reason instanceof Error ? reason.message : "删除失败"); }
    finally { setBusyConfigId(""); }
  };

  const setDefaultModel = async (item: AiModelRecord) => {
    if (busyConfigId) return;
    setBusyConfigId(`model:${item.id}`); setConfigurationError(""); setConfigurationNotice("");
    try {
      const response = await fetch("/api/ai/models", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "set_default", id: item.id, expectedVersion: item.version }),
      });
      const payload = await response.json().catch(() => null) as { item?: AiModelRecord; error?: string } | null;
      if (!response.ok || !payload?.item || payload.item.id !== item.id) throw new Error(payload?.error || "设置默认模型失败");
      const saved = payload.item;
      setModelDraft(current => current.id === saved.id
        ? { ...current, expectedVersion: saved.version, isDefaultTextModel: saved.isDefaultTextModel }
        : current);
      setConfigurationNotice(`“${saved.name}”已设为默认对话模型。`);
      await loadConfiguration();
    } catch (reason) { setConfigurationError(reason instanceof Error ? reason.message : "设置默认模型失败"); }
    finally { setBusyConfigId(""); }
  };

  const editModel = (item: AiModelRecord) => {
    setModelBaseUrlDirty(false);
    setModelDraft({
      id: item.id,
      expectedVersion: item.version,
      name: item.name,
      protocol: item.protocol,
      modelType: item.modelType,
      modelName: item.modelName,
      baseUrl: item.baseUrl,
      apiKey: "",
      status: item.status,
      isDefaultTextModel: item.isDefaultTextModel,
      maxTokens: item.maxTokens,
      generationOptions: item.generationOptions ?? { ...DEFAULT_AI_GENERATION, taskTimeoutMs: 260000 },
      reasoningMode: item.reasoningMode,
      temperatureMilli: item.temperatureMilli,
      maxToolRounds: item.maxToolRounds,
      maxTotalToolCalls: item.maxTotalToolCalls,
    });
  };
  const editChannel = (item: AiChannelRecord) => setChannelDraft({ id: item.id, name: item.name, kind: item.kind, status: item.status, sendEnabled: item.sendEnabled, callbackEnabled: item.callbackEnabled, webhookUrl: "", callbackToken: "", aesKey: "", receiverId: item.receiverId });

  const isEditingModel = Boolean(modelDraft.id);
  const isEditingChannel = Boolean(channelDraft.id);
  const channelSupportsOutbound = channelDraft.kind === "dingtalk_group_bot" || channelDraft.kind === "wechat_work_group_bot";
  const channelNeedsWebhook = channelDraft.kind === "dingtalk_group_bot" || channelDraft.kind === "wechat_work_group_bot" || channelDraft.sendEnabled;
  if (showChat && chatLoading && !conversationLoaded) return <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在读取 AI 助理</strong><p>正在加载可用对话…</p></section>;

  return <section className={`ai-assistant-grid${compact ? " ai-chat-compact" : ""}`}>
    {contextError && pageContext && <p className="inventory-feedback inventory-feedback-error" role="alert">{contextError}</p>}
    {showChat && <AiChatWorkbench
      composerModeControl={composerModeControl}
      settings={{ ...chatSettings, thinkingLevel: effectiveThinkingLevel }} onSettings={changeChatSettings}
      compact={compact} currentTitle={conversationItems.find(item => item.id === activeConversationId)?.title || (activeConversationId ? knownTitlesRef.current.get(activeConversationId) || "" : "")}
      activeConversationId={activeConversationId} conversations={conversationItems} conversationTotal={conversationPagination.total}
      hasMoreConversations={conversationPagination.hasMore} loadingMoreConversations={loadingMoreConversations}
      messages={messages} hasOlderMessages={messagePagination.hasMore} loadingOlderMessages={loadingOlderMessages}
      models={availableChatModels} skills={availableChatSkills} selectedModelId={selectedModelId} canChat={canChat} busy={conversationBusy || preparingImages}
      sending={sending} stopping={stopping} loading={chatLoading} recoveryBlocked={recoveryBlocked} draft={messageDraft}
      images={attachedImages} onAddImages={files => void addImages(files)} onRemoveImage={removeImage}
      documents={attachedDocuments} onAddDocuments={files => void addDocuments(files)} onRemoveDocument={removeDocument}
      archivedCount={archivedCount} showingArchived={showingArchived} onToggleArchived={toggleArchivedView}
      onArchive={(id, archive) => archiveConversation(id, archive)}
      onRewind={(messageId) => void rewindToMessage(messageId, false)}
      onEditAndResend={(messageId, nextContent) => void editAndResendMessage(messageId, nextContent)}
      onRewriteMessage={(spec) => void rewriteMessage(spec)}
      onRegenerateMessage={(messageId) => void regenerateMessage(messageId)}
      onSwitchVersion={(messageId) => void switchVersion(messageId)}
      onRequestCanvasPartialEdit={requestCanvasPartialEdit}
      selectionQuote={selectionQuote}
      onSelectionQuote={setSelectionQuote}
      sentenceFeedbacks={sentenceFeedbacks}
      onSubmitSentenceFeedback={submitSentenceFeedback}
      onWithdrawSentenceFeedback={withdrawSentenceFeedback}
      onFork={(messageId) => void forkFromMessage(messageId)}
      onCompressContext={() => void compressConversationContext()}
      error={error} notice={notice} context={pageContext} contextError={contextError} liveAnswer={liveAnswer}
      queuedFollowUp={queuedFollowUp && queuedFollowUp.conversationKey === currentConversationKey ? queuedFollowUp.text : ""}
      pendingStoppedAsk={pendingStoppedAsk && pendingStoppedAsk.conversationKey === currentConversationKey ? pendingStoppedAsk.text : ""}
      onQueueFollowUp={queueFollowUp}
      onCancelQueuedFollowUp={cancelQueuedFollowUp}
      onEditQueuedFollowUp={editQueuedFollowUp}
      onStopAndAsk={stopAndAsk}
      onSendPendingStoppedAskInNew={sendPendingStoppedAskInNew}
      onDismissPendingStoppedAsk={dismissPendingStoppedAsk}
      onSelectClarification={handleSelectClarification}
      onDraft={setMessageDraft} onSend={() => void sendMessage()} onStop={() => void stopMessage()}
      onNew={startNewConversation} onOpen={id => { setLiveAnswer(null); void openConversation(id); }}
      onDelete={id => {
        const item = conversationItems.find(entry => entry.id === id);
        if (item) {
          void deleteConversation(item);
        } else if (id) {
          void deleteConversation({
            id,
            title: knownTitlesRef.current.get(id) || "当前临时对话",
            modelId: null,
            createdBy: currentUser?.email || "",
            createdAt: "",
            updatedAt: "",
          });
        }
      }}
      onRename={(id, title) => renameConversation(id, title)}
      onSearch={searchConversations}
      onSaveMemory={saveMemoryFromChat}
      ephemeralMode={ephemeralMode}
      onToggleEphemeral={toggleEphemeralMode}
      activeProjectScope={ephemeralMode ? null : activeProjectScope}
      onClearProjectScope={() => {
        if (activeConversationId) {
          if (conversationBusy || conversationMutationRef.current || sending) return;
          resetToNewConversation({ keepProjectScope: false, keepEphemeral: false });
          setNotice("已退出项目对话并切换为新的常规空白对话。");
        } else {
          setActiveProjectScope(null);
          setNotice("已退出项目上下文绑定。");
        }
      }}
      stagedAttachments={stagedAttachments}
      hasHandoffTarget={Boolean(onHandoffToAgent)}
      onStructuredHandoff={onHandoffToAgent ? handleStructuredHandoff : undefined}
      onSwitchToAgentLargeFile={onHandoffToAgent ? (fileName, rawFiles) => {
        const structuredHandoff = buildStructuredHandoff({
          messages: messages.map(m => ({
            id: m.id,
            role: m.role,
            content: m.content,
            messageKind: m.messageKind,
            evidenceItems: m.execution?.evidenceItems,
          })),
          draftInput: messageDraft,
          stagedAttachments,
          extraFiles: rawFiles?.map(f => ({ name: f.name || fileName, sizeBytes: f.size })),
          projectScopeSummary: ephemeralMode ? null : activeProjectScope,
          targetMode: "agent",
          initialGoal: `深度分析文件「${fileName}」`,
        });
        onHandoffToAgent({
          task: formatStructuredHandoffPrompt(structuredHandoff),
          reason: "大文件与深度表格分析",
          preferredEngine: "codex",
          files: rawFiles,
          structuredHandoff,
        });
      } : undefined}
      onModel={id => void changeConversationModel(id)} onMore={() => void loadMoreConversations()}
      onExpand={id => void expandMessage(id)} onOlder={() => void loadOlderMessages()} onRefresh={() => { setLiveAnswer(null); void refresh(); }}
      onRemoveContext={() => { dismissedContextKeyRef.current = JSON.stringify(currentContextRef.current ?? pageContext ?? null); setPageContext(null); }}
      renderArtifacts={(id, openCanvas) => { const message = messages.find(item => item.id === id); return <><AiMessageArtifacts artifacts={message?.artifacts ?? []} onOpenCanvas={openCanvas} />{message && <><AiPromotionEvidenceCard message={message} /><AiPromotionReportLinks message={message} /><AiAgentHandoffCard message={message} onHandoff={onHandoffToAgent ? handleHandoff : undefined} /></>}</>; }}
    />}
    {showManagement && (isAdmin ? <>
      <article className="panel ai-permission-card">
        <div className="section-header"><div><h2>AI 管理</h2><p>集中维护对话模型与聊天渠道；密钥始终加密保存，列表仅显示脱敏信息。</p></div><button type="button" className="secondary-button" onClick={() => void loadConfiguration()} disabled={configurationState === "loading"}>{configurationState === "loading" ? "刷新中…" : "刷新配置"}</button></div>
      </article>
      {!configurationLoaded && (configurationState === "idle" || configurationState === "loading") && <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在读取模型与渠道配置</strong><p>正在加载脱敏后的管理配置…</p></section>}
      {!configurationLoaded && configurationState === "error" && <section className="panel data-state data-state-error" role="alert"><span className="state-symbol">!</span><strong>配置管理暂时不可用</strong><p>{configurationError}</p><button type="button" className="secondary-button" onClick={() => void loadConfiguration()}>重新加载配置</button></section>}
      {(configurationState === "ready" || configurationLoaded) && <>
      <article className="panel ai-admin-card data-refresh-region" aria-busy={configurationState === "loading"}>
        {(configurationError || configurationNotice) && <div className={`inventory-feedback ${configurationError ? "inventory-feedback-error" : "inventory-feedback-success"}`} role={configurationError ? "alert" : "status"}><span>{configurationError ? "!" : "✓"}</span><div><strong>{configurationError ? "配置操作失败" : "配置操作成功"}</strong><p>{configurationError || configurationNotice}</p></div></div>}
        <div className="section-header"><div><h3>{isEditingModel ? "编辑模型配置" : "新增模型配置"}</h3><p>支持 OpenAI 兼容接口和 Anthropic Messages 接口。密钥加密保存，列表只显示末四位。</p></div>{isEditingModel && <button type="button" className="text-button" onClick={() => { setModelDraft(newAiModelDraft()); setModelBaseUrlDirty(false); }}>取消编辑</button>}</div>
        <form className="ai-config-form" onSubmit={(event) => void saveModel(event)}>
          <label><span>配置名称</span><input value={modelDraft.name} required maxLength={100} onChange={(event) => setModelDraft((current) => ({ ...current, name: event.target.value }))} placeholder="例如：生产文本模型" /></label>
          <label><span>协议</span><SearchableSelect value={modelDraft.protocol} onChange={(value) => setModelDraft((current) => ({ ...current, protocol: value as AiModelProtocol, generationOptions: { ...current.generationOptions, openaiApiMode: value === "anthropic" ? undefined : current.generationOptions.openaiApiMode }, reasoningMode: value === "openai_compatible" ? current.reasoningMode : "auto" }))} ariaLabel="模型协议" searchPlaceholder="搜索模型协议" options={[{ value: "openai_compatible", label: "OpenAI 兼容" }, { value: "anthropic", label: "Anthropic" }]} /></label>
          <label><span>能力类型</span><SearchableSelect value={modelDraft.modelType} onChange={(value) => setModelDraft((current) => ({ ...current, modelType: value as AiModelType }))} ariaLabel="模型能力类型" searchPlaceholder="搜索模型能力" options={[{ value: "text", label: "文本对话（不读取图片）" }, { value: "vision", label: "视觉识别（读取图片）" }, { value: "embedding", label: "向量 Embedding（产品知识库 RAG）" }, { value: "rerank", label: "重排 Rerank（知识检索精排）" }]} /><small>市场主图价格识别选择“视觉识别”；产品知识库向量化选择“向量 Embedding”（不会进入对话模型下拉）。</small></label>
          <label><span>模型标识</span><input value={modelDraft.modelName} required maxLength={100} onChange={(event) => setModelDraft((current) => ({ ...current, modelName: event.target.value }))} placeholder="例如：gpt-4.1-mini" /></label>
          <label className="ai-form-wide"><span>API 地址</span><input value={modelDraft.baseUrl} required type="url" onChange={(event) => { setModelBaseUrlDirty(true); setModelDraft((current) => ({ ...current, baseUrl: event.target.value })); }} placeholder="https://api.example.com/v1" /><small>生产环境仅接受 HTTPS，且地址查询参数不能携带 API Key 或 Token；编辑时未修改地址会保留原配置。OpenCode Go 可填 https://opencode.ai/zen/go，系统自动补全 /v1；其他自定义来源须由管理员加入来源白名单。</small></label>
          <label><span>API Key</span><input value={modelDraft.apiKey} type="password" autoComplete="new-password" onChange={(event) => setModelDraft((current) => ({ ...current, apiKey: event.target.value }))} placeholder={isEditingModel ? "同一协议与 origin 可留空保留" : "输入模型密钥"} /><small>{isEditingModel ? "更换协议或服务 origin 时必须同时填写新密钥；原密钥不会转发。" : "保存后仅显示掩码。"}</small></label>
          <label><span>状态</span><SearchableSelect value={modelDraft.status} onChange={(value) => setModelDraft((current) => ({ ...current, status: value as AiModelStatus, isDefaultTextModel: value === "enabled" && current.isDefaultTextModel }))} ariaLabel="模型状态" searchPlaceholder="搜索模型状态" options={[{ value: "enabled", label: "启用" }, { value: "disabled", label: "停用" }]} /></label>
          <label><span>最大输出 Token</span><input type="number" min={1} step={1} value={modelDraft.maxTokens} onChange={(event) => setModelDraft((current) => ({ ...current, maxTokens: Number(event.target.value) }))} /><small>可自由填写，按供应商端点的输出能力配置。</small></label>
          <label><span>推理开关</span><SearchableSelect value={modelDraft.reasoningMode} onChange={(value) => setModelDraft((current) => ({ ...current, reasoningMode: value as AiModelReasoningMode }))} ariaLabel="文本推理模式" searchPlaceholder="搜索推理模式" disabled={modelDraft.protocol !== "openai_compatible"} options={[{ value: "auto", label: "跟随供应商默认" }, { value: "disabled", label: "关闭推理（端点须支持）" }]} /><small>仅在端点明确支持时关闭；需要更多思考空间可调整输出额度与下方推理参数。</small></label>
          <AiModelGenerationFields key={modelDraft.id || "new"} value={modelDraft.generationOptions} protocol={modelDraft.protocol} maxTokens={modelDraft.maxTokens} onMaxTokensChange={maxTokens => setModelDraft(current => ({ ...current, maxTokens }))} temperatureMilli={modelDraft.temperatureMilli} onTemperatureChange={temperatureMilli => setModelDraft(current => ({ ...current, temperatureMilli }))} onChange={generationOptions => setModelDraft(current => ({ ...current, generationOptions }))} onPricingValidityChange={setPricingValid} fallbackCandidates={modelItems.filter(m => m.status === "enabled" && m.id !== modelDraft.id).map(m => ({ id: m.id, name: m.name }))} />
          <label><span>最大工具轮数</span><input type="number" min={1} step={1} value={modelDraft.maxToolRounds} onChange={(event) => setModelDraft((current) => ({ ...current, maxToolRounds: Number(event.target.value) }))} /><small>按复杂推理需要自由填写，不设固定轮数上限。</small></label>
          <label><span>工具调用总数</span><input type="number" min={1} step={1} value={modelDraft.maxTotalToolCalls} onChange={(event) => setModelDraft((current) => ({ ...current, maxTotalToolCalls: Number(event.target.value) }))} /><small>按填写值执行，不设固定总数上限；每项工具仍遵守权限、取消和自身资源保护。</small></label>
          <label className="ai-check-field"><input type="checkbox" checked={modelDraft.isDefaultTextModel} disabled={modelDraft.status !== "enabled"} onChange={(event) => setModelDraft((current) => ({ ...current, isDefaultTextModel: event.target.checked }))} /><span>设为默认对话模型</span></label>
          <div className="ai-form-actions"><button type="submit" className="primary-button" disabled={savingModel || !pricingValid} title={!pricingValid ? "输入单价和输出单价必须同时填写，不能只填一项" : undefined}>{savingModel ? "保存中…" : isEditingModel ? "保存修改" : "新增模型"}</button></div>
        </form>
        <div className="ai-config-list">{modelItems.length === 0 && <p className="soft-text">暂无模型配置。新增并测试成功后，AI 助理才能对话。</p>}{modelItems.map((item) => <div key={item.id} className="ai-config-card"><div><strong>{item.name}</strong><small>{aiModelTypeLabel(item.modelType)} · {item.protocol === "anthropic" ? "Anthropic" : item.generationOptions?.openaiApiMode === "responses" ? "OpenAI Responses" : "OpenAI 兼容"} · {item.modelName} · 密钥 {item.apiKeySuffix || "未配置"}</small>{<small>输出 {item.maxTokens} · 上下文 {(item.generationOptions?.contextWindowTokens ?? DEFAULT_AI_GENERATION.contextWindowTokens).toLocaleString()} · 推理 {item.reasoningMode === "disabled" ? "关闭" : item.generationOptions?.reasoningFormat && item.generationOptions.reasoningFormat !== "default" ? "自定义" : "供应商默认"} · 温度 {item.generationOptions?.temperatureMode === "default" ? "供应商默认" : (item.temperatureMilli / 1000).toFixed(2)} · 工具 {item.maxToolRounds} 轮/{item.maxTotalToolCalls} 次</small>}<small>{item.isDefaultTextModel ? "默认对话模型 · " : ""}{item.lastTestedAt ? `最近测试：${formatDateTime(item.lastTestedAt)} · ${item.lastTestResult || "完成"}` : "尚未测试"}</small><small>非流式工具闭环：{capabilityProbeLabel(item.capabilityProbe?.nonStreaming.status)} · SSE 工具闭环：{capabilityProbeLabel(item.capabilityProbe?.sse.status)}。</small><small>Skill 原生 JSON Schema：{capabilityProbeLabel(item.capabilityProbe?.structuredOutput?.status)}</small>{item.thinkingLevelsProbe && <small className={item.thinkingLevelsProbe.suspectedIgnored ? "ai-thinking-levels-warning" : undefined}>逐档思考实测（{formatDateTime(item.thinkingLevelsProbe.testedAt)}）：{item.thinkingLevelsProbe.levels.map(entry => `${entry.level}=${entry.status === "ok" ? (entry.reasoningTokens ?? "—") : entry.status === "truncated" ? "输出上限截断" : entry.status === "rejected" ? "拒绝" : "未知"}`).join("、")}{item.thinkingLevelsProbe.stoppedEarly && "（已在未知结果处停止）"}{item.thinkingLevelsProbe.suspectedIgnored && `；疑似未生效：${item.thinkingLevelsProbe.suspectedIgnoredReason ?? ""}`}</small>}</div><span className={`status ${item.status === "enabled" ? "status-success" : "status-warning"}`}>{item.status === "enabled" ? "启用" : "停用"}</span><div className="ai-card-actions"><button type="button" className="row-action" onClick={() => editModel(item)}>编辑</button><button type="button" className="row-action" disabled={Boolean(busyConfigId) || item.status !== "enabled" || item.isDefaultTextModel} onClick={() => void setDefaultModel(item)}>{item.isDefaultTextModel ? "当前默认" : "设为默认"}</button><button type="button" className="row-action" disabled={busyConfigId === `model:${item.id}`} onClick={() => void testConfiguration("model", item.id)}>{busyConfigId === `model:${item.id}` ? "测试中…" : item.modelType === "vision" ? "测试图片识别" : "测试普通连接"}</button><button type="button" className="row-action" disabled={Boolean(busyConfigId)} onClick={() => void testConfiguration("model", item.id, "tool_roundtrip_json")}>测试非流式工具闭环</button><button type="button" className="row-action" disabled={Boolean(busyConfigId)} onClick={() => void testConfiguration("model", item.id, "tool_roundtrip_sse")}>测试 SSE 工具闭环</button><button type="button" className="row-action" disabled={Boolean(busyConfigId) || item.status !== "enabled" || item.generationOptions?.structuredOutputSupport !== "json_schema"} onClick={() => void testConfiguration("model", item.id, "structured_output", item.version)}>测试 Skill 原生 JSON Schema</button><button type="button" className="row-action" disabled={Boolean(busyConfigId) || item.status !== "enabled"} title="会对每个档位各发一次请求，产生真实供应商费用" onClick={() => void testConfiguration("model", item.id, "thinking_levels")}>{busyConfigId === `model:${item.id}` ? "测试中…" : "测思考档"}</button><button type="button" className="row-action danger" disabled={busyConfigId === `model:${item.id}`} onClick={() => void deleteConfiguration("model", item.id, item.name, item.version)}>删除</button></div></div>)}</div>
      </article>
      <article className="panel ai-admin-card data-refresh-region" aria-busy={costSummaryState === "loading"}>
        <div className="section-header"><div><h3>近 7 天费用（按模型）</h3><p>只读汇总，来自 Django 模型派发账本与 Pi 用量记录。只统计成功完成的轮次或派发；失败或中断的轮次费用不计入。Chat 按“轮”计（一次完整的 Chat 回答，可能内部多次调用模型但只有一个总金额），Pi 按“次派发”计（单次模型调用）；未计价的模型或调用计入“未计价次数”。</p></div><button type="button" className="secondary-button" onClick={() => void loadCostSummary()} disabled={costSummaryState === "loading"}>{costSummaryState === "loading" ? "刷新中…" : "刷新费用"}</button></div>
        {costSummaryState === "error" && <p role="alert" className="inventory-feedback inventory-feedback-error">{costSummaryError}</p>}
        {costSummary && (
          <table className="ai-cost-summary-table">
            <thead><tr><th>模型</th><th>Chat 轮数</th><th>Pi 派发数</th><th>输入 Token</th><th>输出 Token</th><th>缓存 Token</th><th>金额（元）</th><th>Chat 未计价</th><th>Pi 未计价</th></tr></thead>
            <tbody>
              {costSummary.items.length === 0 && <tr><td colSpan={9} className="soft-text">近 {costSummary.days} 天内没有可统计的调用。</td></tr>}
              {costSummary.items.map(item => <tr key={item.modelId}>
                <td>{item.modelName}</td>
                <td>{item.chatTurns.toLocaleString()}</td>
                <td>{item.piDispatches.toLocaleString()}</td>
                <td>{item.inputTokens.toLocaleString()}</td>
                <td>{item.outputTokens.toLocaleString()}</td>
                <td>{item.cachedInputTokens.toLocaleString()}</td>
                <td>{item.chatPricedCalls + item.piPricedCalls > 0 ? (item.costCents / 100).toFixed(2) : "—"}</td>
                <td>{item.chatUnpricedCalls.toLocaleString()}</td>
                <td>{item.piUnpricedCalls.toLocaleString()}</td>
              </tr>)}
            </tbody>
          </table>
        )}
        {costSummary?.truncated && <p className="soft-text">数据量较大，仅统计最近 {costSummary.rowCap.toLocaleString()} 条调用记录（{costSummary.timezone}）。</p>}
      </article>
      <article className="panel ai-admin-card data-refresh-region" aria-busy={configurationState === "loading"}>
        <div className="section-header"><div><h3>{isEditingChannel ? "编辑聊天渠道" : "新增聊天渠道"}</h3><p>钉钉和企业微信群机器人可主动发送测试消息；企业微信应用回调会验签、解密并只记录去重凭据，不会自动执行消息内容。</p></div>{isEditingChannel && <button type="button" className="text-button" onClick={() => setChannelDraft(newAiChannelDraft())}>取消编辑</button>}</div>
        <form className="ai-config-form" onSubmit={(event) => void saveChannel(event)}>
          <label><span>渠道名称</span><input value={channelDraft.name} required maxLength={100} onChange={(event) => setChannelDraft((current) => ({ ...current, name: event.target.value }))} placeholder="例如：运营群通知" /></label>
          <label><span>渠道类型</span><SearchableSelect value={channelDraft.kind} onChange={(value) => { const kind = value as AiChannelKind; setChannelDraft((current) => ({ ...current, kind, sendEnabled: kind === "dingtalk_group_bot" || kind === "wechat_work_group_bot" ? current.sendEnabled : false, callbackEnabled: kind === "wechat_work_app" ? current.callbackEnabled : false })); }} ariaLabel="渠道类型" searchPlaceholder="搜索渠道类型" options={[{ value: "dingtalk_group_bot", label: "钉钉群机器人" }, { value: "wechat_work_group_bot", label: "企业微信群机器人" }, { value: "wechat_work_app", label: "企业微信应用回调" }]} /></label>
          <label><span>状态</span><SearchableSelect value={channelDraft.status} onChange={(value) => setChannelDraft((current) => ({ ...current, status: value as "enabled" | "disabled" }))} ariaLabel="渠道状态" searchPlaceholder="搜索渠道状态" options={[{ value: "enabled", label: "启用" }, { value: "disabled", label: "停用" }]} /></label>
          <label className="ai-check-field"><input type="checkbox" checked={channelDraft.sendEnabled} disabled={!channelSupportsOutbound} onChange={(event) => setChannelDraft((current) => ({ ...current, sendEnabled: event.target.checked }))} /><span>{channelSupportsOutbound ? "允许主动发送" : "应用回调不支持主动发送"}</span></label>
          <label className="ai-check-field"><input type="checkbox" checked={channelDraft.callbackEnabled} disabled={channelDraft.kind !== "wechat_work_app"} onChange={(event) => setChannelDraft((current) => ({ ...current, callbackEnabled: event.target.checked }))} /><span>{channelDraft.kind === "wechat_work_app" ? "启用企业微信签名回调" : "企业微信应用可启用回调"}</span></label>
          <label className="ai-form-wide"><span>Webhook 地址{channelNeedsWebhook ? "（必填）" : "（可选）"}</span><input value={channelDraft.webhookUrl} required={channelNeedsWebhook && !isEditingChannel} type="url" onChange={(event) => setChannelDraft((current) => ({ ...current, webhookUrl: event.target.value }))} placeholder={isEditingChannel ? "留空保留现有 Webhook" : "https://..."} /><small>{isEditingChannel ? "当前地址已掩码保存；留空不会覆盖。" : "仅接受 HTTPS，群机器人或启用主动发送时必须配置。"}</small></label>
          <label><span>签名密钥 / 回调 Token</span><input value={channelDraft.callbackToken} type="password" autoComplete="new-password" onChange={(event) => setChannelDraft((current) => ({ ...current, callbackToken: event.target.value }))} placeholder={isEditingChannel ? "留空保留现有密钥" : "按平台填写"} /></label>
          <label><span>企业微信 EncodingAESKey</span><input value={channelDraft.aesKey} type="password" autoComplete="new-password" onChange={(event) => setChannelDraft((current) => ({ ...current, aesKey: event.target.value }))} placeholder={isEditingChannel ? "留空保留现有密钥" : "企业微信回调时填写"} /></label>
          <label><span>接收方 ID</span><input value={channelDraft.receiverId} maxLength={160} onChange={(event) => setChannelDraft((current) => ({ ...current, receiverId: event.target.value }))} placeholder="企业微信 CorpID / SuiteID" /></label>
          {channelDraft.callbackEnabled && channelDraft.id && <div className="ai-callback-path"><strong>回调地址</strong><code>/api/ai/webhooks/{channelDraft.id}</code><small>将完整站点域名与该路径填入聊天平台；回调需使用同一渠道的 Token/AESKey。</small></div>}
          <div className="ai-form-actions"><button type="submit" className="primary-button" disabled={savingChannel}>{savingChannel ? "保存中…" : isEditingChannel ? "保存修改" : "新增渠道"}</button></div>
        </form>
        <div className="ai-config-list">{channelItems.length === 0 && <p className="soft-text">暂无聊天渠道配置。</p>}{channelItems.map((item) => <div key={item.id} className="ai-config-card"><div><strong>{item.name}</strong><small>{channelKindLabel(item.kind)} · {item.webhookUrlMasked} · {item.sendEnabled ? "允许发送" : "仅回调"}</small><small>{item.callbackEnabled ? `回调：/api/ai/webhooks/${item.id}` : "未启用回调"}{item.lastTestedAt ? ` · 最近测试：${formatDateTime(item.lastTestedAt)} · ${item.lastTestResult || "完成"}` : ""}</small></div><span className={`status ${item.status === "enabled" ? "status-success" : "status-warning"}`}>{item.status === "enabled" ? "启用" : "停用"}</span><div className="ai-card-actions"><button type="button" className="row-action" onClick={() => editChannel(item)}>编辑</button><button type="button" className="row-action" disabled={!item.sendEnabled || busyConfigId === `channel:${item.id}`} onClick={() => void testConfiguration("channel", item.id)}>{busyConfigId === `channel:${item.id}` ? "测试中…" : "测试发送"}</button><button type="button" className="row-action danger" disabled={busyConfigId === `channel:${item.id}`} onClick={() => void deleteConfiguration("channel", item.id, item.name)}>删除</button></div></div>)}</div>
      </article>
      </>}
    </> : <article className="panel ai-permission-card"><h2>AI 管理</h2><p>仅无数据范围限制的管理员可查看和维护模型密钥、Webhook 及聊天平台回调。</p></article>)}
  </section>;
}


export default AiAssistantView;
