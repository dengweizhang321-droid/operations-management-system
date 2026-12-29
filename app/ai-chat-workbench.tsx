"use client";

import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent, type ReactNode } from "react";
import type { AiPageContext } from "@/lib/ai/page-context";
import { aiPageFilterSummary } from "@/lib/ai/page-context";
import { SearchableSelect } from "./ui/searchable-select";
import { AiConversationComposer, useConversationNav, useConversationSurface } from "./ai-conversation-shell";
import {
  DEFAULT_CHAT_SETTINGS,
  EXTRA_INSTRUCTIONS_LIMIT,
  PROMPT_PRESETS,
  ComposerOptions,
  ComposerPopover,
  ContextRing,
  Icon,
  ModelThinkingControl,
  presetLabel,
  thinkingLabel,
  type AiIconName,
  type ChatComposerSettings,
  type PromptPreset,
} from "./ai-composer-controls";
import { CHAT_IMAGE_MAX_COUNT, extractClipboardImages, formatAttachmentSize, hasFileTransfer, isImageFile, type PendingChatImage } from "./ai-image-attachments";
import { CHAT_DOCUMENT_MAX_BYTES, CHAT_DOCUMENT_MAX_COUNT, isSupportedChatDocument, type PendingChatDocument } from "./ai-document-attachments";
import { ComposerSuggestionMenu, detectComposerTrigger, type ComposerSuggestion } from "./ai-composer-mentions";
import type { CanvasPayload } from "./ai-artifact-canvas";
import type { AnalysisOptions } from "./ai-codex-analysis";
import { renderAnalysisFencesToReadableMarkdown } from "@/lib/ai/codex-analysis";
import { detectMemoryRiskHint, saveSchedulePrefillDraft } from "@/lib/ai/ux-helpers";
import { useProgressiveStreamText } from "@/lib/ai/stream-reveal";

const MarkdownContent = lazy(() => import("./ai-markdown"));
const ArtifactCanvas = lazy(() => import("./ai-artifact-canvas"));

import type {
  AiCanvasEditSpec,
  AiClarification,
  AiDataFreshnessPreflight,
  AiExecutionInfo,
  AiMessageEvidenceResponse,
  AiMessageVersionGroup,
  AiProjectScopeSummary,
  AiReportVerificationSummary,
  AiRewriteMode,
  AiRewriteSpec,
  AiSelectionQuote,
  AiSentenceEffectScope,
  AiSentenceErrorReason,
  AiSentenceFeedbackItem,
  AiStagedAttachmentSummary,
  AiToolStepInfo,
} from "@/lib/ai/model-generation";
import {
  buildEvidenceTsv,
  buildStructuredHandoff,
  evidenceCompositeKey,
  formatStructuredHandoffCanvasMarkdown,
  isCostSensitiveColumnName,
  type AiHandoffTargetMode,
  type AiStructuredHandoffPayload,
} from "@/lib/ai/handoff-builder";

export const REWRITE_MODE_OPTIONS: ReadonlyArray<{ mode: AiRewriteMode; label: string; hint: string }> = [
  { mode: "concise", label: "精简", hint: "压缩冗余表述，保留核心结论与数字" },
  { mode: "expand", label: "展开", hint: "补充逻辑解释与执行细节（复用原数据）" },
  { mode: "to_table", label: "转表格", hint: "将要点整理为干净可读的中文表格" },
  { mode: "for_store_manager", label: "改给店长看", hint: "聚焦门店动作并强制剥离成本敏感字段" },
];

export const SENTENCE_ERROR_REASON_OPTIONS: ReadonlyArray<{ code: AiSentenceErrorReason; label: string }> = [
  { code: "off_topic", label: "答非所问" },
  { code: "wrong_number", label: "数字错" },
  { code: "too_long", label: "太长" },
  { code: "forgot_override", label: "忘改口" },
  { code: "attachment_incomplete", label: "附件未读全" },
  { code: "too_slow", label: "太慢" },
];

export const SENTENCE_EFFECT_SCOPE_OPTIONS: ReadonlyArray<{ code: AiSentenceEffectScope; label: string }> = [
  { code: "this_turn", label: "仅本次" },
  { code: "this_project", label: "本项目" },
  { code: "personal_preference", label: "个人偏好" },
];

export function extractSelectionQuoteFromText(
  rawText: string,
  sourceMessageId: string,
  opts?: { kind?: "paragraph" | "table_row"; rowHeaders?: string[]; rowCells?: string[] },
): AiSelectionQuote | null {
  const cleaned = (rawText || "").replace(/\s+/g, " ").trim();
  if (!sourceMessageId || cleaned.length < 4) return null;
  const text = cleaned.slice(0, 600);
  return {
    sourceMessageId,
    kind: opts?.kind ?? "paragraph",
    text,
    ...(opts?.rowHeaders?.length ? { rowHeaders: opts.rowHeaders.slice(0, 12) } : {}),
    ...(opts?.rowCells?.length ? { rowCells: opts.rowCells.slice(0, 12) } : {}),
  };
}

export function resolveReportVerificationBadge(
  rv: AiReportVerificationSummary | null | undefined,
): { visible: boolean; warn: boolean; subagentRan: boolean; label: string; title: string } | null {
  if (!rv || !(rv.checked || typeof rv.deterministicPassed === "boolean" || rv.subagentReviewed || rv.subagentTriggered)) {
    return null;
  }
  const subagentRan = Boolean(rv.subagentTriggered || rv.subagentReviewed);
  const resolvedByRevision = Boolean(
    rv.postRevisionPassed === true
    || (rv.subagentRevised === true && rv.postRevisionPassed !== false && rv.subagentVerdict !== "blocked")
    || rv.subagentVerdict === "revised",
  );
  const hasUnresolvedIssues =
    rv.postRevisionPassed === false
    || (rv.deterministicPassed === false && !resolvedByRevision);
  return {
    visible: true,
    warn: hasUnresolvedIssues,
    subagentRan,
    label: hasUnresolvedIssues
      ? "⚠ 检出核数差异待复核"
      : (subagentRan ? "✓ 已过确定性核数 + 只读独立复核" : "✓ 已过确定性核数"),
    title: rv.summary || (hasUnresolvedIssues ? "程序核数发现差异，请结合证据锚点复核" : "已完成确定性核数校验"),
  };
}

export function resolveVersionGroupZeroIndex(vg: AiMessageVersionGroup): number {
  if (!vg.versions?.length) return 0;
  const activeIdx = vg.versions.findIndex((v) => v.isActive);
  if (activeIdx >= 0) return activeIdx;
  const raw = typeof vg.currentIndex === "number" && Number.isFinite(vg.currentIndex) ? vg.currentIndex : 1;
  // Backend returns 1-based currentIndex (1..totalVersions). Convert safely to 0-based index.
  return Math.max(0, Math.min(vg.versions.length - 1, raw - 1));
}

export function isScopeOptionDisabled(
  scope: AiSentenceEffectScope,
  opts: { ephemeralMode: boolean; hasBoundProject: boolean },
): { disabled: boolean; reason?: string } {
  if (scope === "this_turn") return { disabled: false };
  if (opts.ephemeralMode) {
    return { disabled: true, reason: "临时对话不落跨会话偏好或项目规则" };
  }
  if (scope === "this_project" && !opts.hasBoundProject) {
    return { disabled: true, reason: "当前对话未绑定专题项目" };
  }
  return { disabled: false };
}

type Message = {
  execution?: AiExecutionInfo;
  versionGroup?: AiMessageVersionGroup;
  id: string;
  conversationId: string;
  role: "user" | "assistant";
  content: string;
  messageKind: string;
  createdAt: string;
  contentTruncated: boolean;
};
type Conversation = { id: string; title: string; updatedAt: string; archivedAt?: string | null; ephemeral?: boolean; ephemeralExpiresAt?: string | null; projectId?: string | null };
type ChatModel = { id: string; name: string; modelType: string; isDefault: boolean; supportedThinkingLevels?: string[] };
type ChatSkill = { id: string; name: string; description?: string };
export type LiveAiAnswer = { prompt: string; images?: { name: string; previewUrl: string; sizeBytes: number }[]; content: string; stage: string; thinking?: boolean; tools: string[]; toolSteps?: AiToolStepInfo[]; progressNotes?: string[]; incomplete?: boolean };
export type AiWorkbenchProps = {
  composerModeControl?: ReactNode;
  /** Per-conversation prompt/thinking settings (already reconciled with the selected model). */
  settings?: ChatComposerSettings; onSettings?: (patch: Partial<ChatComposerSettings>) => void;
  compact: boolean; currentTitle: string; activeConversationId: string;
  conversations: Conversation[]; conversationTotal: number; hasMoreConversations: boolean; loadingMoreConversations: boolean;
  archivedCount?: number; showingArchived?: boolean; onToggleArchived?: () => void;
  onArchive?: (id: string, archive: boolean) => Promise<void> | void;
  messages: Message[]; hasOlderMessages: boolean; loadingOlderMessages: boolean;
  models: ChatModel[]; skills?: ChatSkill[]; selectedModelId: string; canChat: boolean; busy: boolean; sending: boolean; stopping?: boolean; loading: boolean; recoveryBlocked: boolean;
  draft: string; images?: PendingChatImage[]; documents?: PendingChatDocument[]; error: string; notice: string; context: AiPageContext | null; contextError: string; liveAnswer: LiveAiAnswer | null;
  queuedFollowUp?: string;
  pendingStoppedAsk?: string;
  onQueueFollowUp?: (text: string) => void;
  onCancelQueuedFollowUp?: () => void;
  onEditQueuedFollowUp?: () => void;
  onStopAndAsk?: (text: string) => void;
  onSendPendingStoppedAskInNew?: () => void;
  onDismissPendingStoppedAsk?: () => void;
  onSelectClarification?: (messageId: string, answerText: string) => boolean | void;
  onDraft: (value: string) => void; onAddImages?: (files: File[]) => void; onRemoveImage?: (id: string) => void;
  onAddDocuments?: (files: File[]) => void; onRemoveDocument?: (id: string) => void;
  onSend: () => void; onStop: () => void; onNew: () => void;
  onOpen: (id: string) => void; onDelete: (id: string) => void; onModel: (id: string) => void;
  onRename?: (id: string, title: string) => Promise<void> | void;
  onSearch?: (query: string) => void;
  onSaveMemory?: (draft: { kind: "preference" | "glossary" | "business_context"; key: string; content: string }) => Promise<void>;
  onRewind?: (messageId: string) => void;
  onEditAndResend?: (messageId: string, nextContent: string) => void;
  onFork?: (messageId: string) => void;
  onCompressContext?: () => void;
  onSwitchToAgentLargeFile?: (fileName: string, files?: File[]) => void;
  onStructuredHandoff?: (payload: AiStructuredHandoffPayload, extraFiles?: File[]) => void;
  hasHandoffTarget?: boolean;
  ephemeralMode?: boolean;
  onToggleEphemeral?: () => void;
  activeProjectScope?: AiProjectScopeSummary | null;
  onClearProjectScope?: () => void;
  stagedAttachments?: AiStagedAttachmentSummary[];
  selectionQuote?: AiSelectionQuote | null;
  onSelectionQuote?: (quote: AiSelectionQuote | null) => void;
  onRewriteMessage?: (spec: AiRewriteSpec) => void;
  onRegenerateMessage?: (messageId: string) => void;
  onSwitchVersion?: (messageId: string) => void;
  onRequestCanvasPartialEdit?: (spec: AiCanvasEditSpec) => Promise<string | null | void> | string | null | void;
  sentenceFeedbacks?: AiSentenceFeedbackItem[];
  onSubmitSentenceFeedback?: (payload: {
    messageId: string;
    selectedSentence: string;
    errorReason: AiSentenceErrorReason;
    effectScope: AiSentenceEffectScope;
    correctionNote?: string;
  }) => Promise<{ ok: boolean; error?: string }>;
  onWithdrawSentenceFeedback?: (feedbackId: string, messageId?: string) => Promise<{ ok: boolean; error?: string }>;
  onExpand: (id: string) => void; onMore: () => void; onOlder: () => void; onRefresh: () => void; onRemoveContext: () => void;
  renderArtifacts: (messageId: string, onOpenCanvas?: (payload: CanvasPayload) => void) => ReactNode;
};

type CustomStarterChip = { id: string; label: string; prompt: string };
const CUSTOM_CHIPS_STORAGE_KEY = "ai-custom-starter-chips:v1";
function readCustomStarterChips(): CustomStarterChip[] {
  try {
    const raw = JSON.parse(localStorage.getItem(CUSTOM_CHIPS_STORAGE_KEY) || "[]");
    if (!Array.isArray(raw)) return [];
    return raw
      .filter((x): x is CustomStarterChip => Boolean(x && typeof x.id === "string" && typeof x.label === "string" && typeof x.prompt === "string" && x.label.trim() && x.prompt.trim()))
      .slice(0, 12);
  } catch {
    return [];
  }
}

const CHAT_STARTER_CHIPS: { icon: AiIconName; label: string; prompt: string }[] = [
  { icon: "chart", label: "经营复盘", prompt: "请复盘近期核心品类净销售额、销量与大毛利率变化" },
  { icon: "box", label: "库存预警", prompt: "盘点京东仓、天猫履约仓、广东仓与自营仓的紧急补货 SKU" },
  { icon: "spark", label: "页面解读", prompt: "结合当前页面筛选条件，先核对数据范围并找出表现异常的店铺和品类" },
  { icon: "image", label: "识图分析", prompt: "请结合我上传的商品主图或报表截图，分析卖点、价格带与核心异常" },
];

function greetingText() {
  const hour = new Date().getHours();
  if (hour < 12) return "上午好，今天想分析什么？";
  if (hour < 18) return "下午好，今天想分析什么？";
  return "晚上好，今天想分析什么？";
}

function Symbol({ name }: { name: "spark" | "plus" | "chat" | "arrow" | "stop" | "panel" | "copy" | "refresh" | "search" | "close" | "check" | "image" }) {
  const paths = { spark: "m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z", plus: "M12 5v14M5 12h14", chat: "M21 11a8 8 0 0 1-8 8H3l2-4A8 8 0 1 1 21 11Z", arrow: "M12 19V5m-6 6 6-6 6 6", stop: "M7 7h10v10H7Z", panel: "M3 4h18v16H3ZM9 4v16", copy: "M9 9h11v12H9ZM15 5V2H2v14h3", refresh: "M20 7A9 9 0 1 0 21 14M20 3v5h-5", search: "m21 21-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0", close: "m6 6 12 12M6 18 18 6", check: "m5 12 4 4L19 6", image: "M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1Zm0 11 4.5-4.5 3.5 3.5 3-3 5 5M9 9.5a1.2 1.2 0 1 0 0-.01" };
  return <svg width="16" height="16" viewBox="0 0 24 24" fill={name === "stop" ? "currentColor" : "none"} stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

export function AiMarkdown({ content, partial = false, analysis, onOpenTableCanvas, onSelectEvidence }: { content: string; partial?: boolean; analysis?: AnalysisOptions; onOpenTableCanvas?: (payload: CanvasPayload) => void; onSelectEvidence?: (evidenceId: string) => void }) {
  return <Suspense fallback={<span className="ai-workbench-stage" role="status">正在排版…</span>}><MarkdownContent content={content} partial={partial} analysis={analysis} onOpenTableCanvas={onOpenTableCanvas} onSelectEvidence={onSelectEvidence} /></Suspense>;
}

function DataFreshnessPreflightNote({ preflight }: { preflight?: AiDataFreshnessPreflight }) {
  if (!preflight?.executed) return null;
  const parts: string[] = [];
  if (preflight.salesCutoffDate) parts.push(`销售截至 ${preflight.salesCutoffDate}`);
  if (preflight.inventoryCutoffDate) parts.push(`库存截至 ${preflight.inventoryCutoffDate}`);
  return (
    <div className="ai-freshness-preflight" role="status" aria-label="分域数据水位提示">
      <span className="ai-freshness-badge">水位预检</span>
      <span className="ai-freshness-text">
        {parts.length ? `${parts.join(" · ")} · ` : ""}
        {preflight.boundaryNote || "仅代表销售与库存数据水位，不代表网店商智、市场榜单或财务同步至同日"}
      </span>
    </div>
  );
}

function AiHandoffPreviewModal({
  initialPayload,
  extraFiles,
  onClose,
  onConfirm,
}: {
  initialPayload: AiStructuredHandoffPayload;
  extraFiles?: File[];
  onClose: () => void;
  onConfirm: (payload: AiStructuredHandoffPayload, extraFiles?: File[]) => void;
}) {
  const [goal, setGoal] = useState(initialPayload.goal);
  const [filters, setFilters] = useState<string[]>(initialPayload.confirmedFiltersAndExclusions);
  const [newFilter, setNewFilter] = useState("");
  const [overrides, setOverrides] = useState<string[]>(initialPayload.latestOverrides);
  const [newOverride, setNewOverride] = useState("");
  const [selectedEvidenceKeys, setSelectedEvidenceKeys] = useState<Record<string, boolean>>(() =>
    Object.fromEntries(initialPayload.verifiedEvidence.map((item, idx) => [evidenceCompositeKey(item, idx), true])),
  );
  const [selectedAttachmentKeys, setSelectedAttachmentKeys] = useState<Record<string, boolean>>(() =>
    Object.fromEntries(initialPayload.attachmentRefs.map((item) => [`${item.attachmentId}:${item.version}`, true])),
  );
  const [userNote, setUserNote] = useState(initialPayload.userNote);

  const modeTitle =
    initialPayload.targetMode === "research"
      ? "转深度研究 · 交接确认"
      : initialPayload.targetMode === "canvas"
        ? "整理到右侧画布 · 交接确认"
        : "转复杂任务处理 · 交接确认";

  const addFilterRow = () => {
    const trimmed = newFilter.trim();
    if (!trimmed) return;
    setFilters((cur) => (cur.includes(trimmed) ? cur : [...cur, trimmed]));
    setNewFilter("");
  };
  const addOverrideRow = () => {
    const trimmed = newOverride.trim();
    if (!trimmed) return;
    setOverrides((cur) => [...cur, trimmed]);
    setNewOverride("");
  };

  const confirm = () => {
    const keptAttachments = initialPayload.attachmentRefs.filter(
      (item) => selectedAttachmentKeys[`${item.attachmentId}:${item.version}`] !== false,
    );
    const keptPendingNames = new Set(
      keptAttachments
        .filter((item) => item.attachmentId.startsWith("pending-"))
        .map((item) => item.fileName),
    );
    const nextExtraFiles = extraFiles?.filter((file) => keptPendingNames.has(file.name || "附件"));
    const nextPayload: AiStructuredHandoffPayload = {
      targetMode: initialPayload.targetMode,
      goal: goal.trim() || initialPayload.goal,
      confirmedFiltersAndExclusions: filters.map((item) => item.trim()).filter(Boolean),
      latestOverrides: overrides.map((item) => item.trim()).filter(Boolean),
      verifiedEvidence: initialPayload.verifiedEvidence.filter((item, idx) => selectedEvidenceKeys[evidenceCompositeKey(item, idx)] !== false),
      attachmentRefs: keptAttachments,
      mentionRefs: initialPayload.mentionRefs,
      userNote: userNote.trim(),
      turnCount: initialPayload.turnCount,
      createdAt: initialPayload.createdAt,
    };
    onConfirm(nextPayload, nextExtraFiles);
  };

  return (
    <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label={modeTitle} onClick={onClose}>
      <div className="ai-handoff-modal" onClick={(e) => e.stopPropagation()}>
        <header className="ai-handoff-modal-head">
          <div>
            <strong>{modeTitle}</strong>
            <small>已扫描全部 {initialPayload.turnCount} 轮对话，无损保留首轮排除项与后轮改口</small>
          </div>
          <button type="button" className="ai-workbench-icon" aria-label="关闭交接确认弹窗" onClick={onClose}><Symbol name="close" /></button>
        </header>

        <div className="ai-handoff-modal-body">
          <label className="ai-handoff-field">
            <span>1. 任务目标</span>
            <textarea rows={2} maxLength={1200} value={goal} onChange={(e) => setGoal(e.target.value)} />
          </label>

          <div className="ai-handoff-field">
            <span>2. 已确认筛选与排除项（{filters.length}）</span>
            <ul className="ai-handoff-list">
              {filters.map((item, idx) => (
                <li key={`${idx}-${item.slice(0, 16)}`}>
                  <input
                    value={item}
                    aria-label={`筛选排除项 ${idx + 1}`}
                    onChange={(e) => setFilters((cur) => cur.map((v, i) => (i === idx ? e.target.value : v)))}
                  />
                  <button type="button" className="ai-workbench-text" onClick={() => setFilters((cur) => cur.filter((_, i) => i !== idx))}>移除</button>
                </li>
              ))}
              {!filters.length && <li className="ai-handoff-empty-row">暂未检测到显式排除条件，可在下方补充</li>}
            </ul>
            <div className="ai-handoff-add-row">
              <input
                value={newFilter}
                placeholder="新增筛选或排除项（如：排除刷单与赠品单、只看京东自营）"
                onChange={(e) => setNewFilter(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); addFilterRow(); } }}
              />
              <button type="button" className="ai-workbench-text" onClick={addFilterRow}>+ 添加</button>
            </div>
          </div>

          <div className="ai-handoff-field">
            <span>3. 最新改口说明（{overrides.length}）</span>
            <ul className="ai-handoff-list">
              {overrides.map((item, idx) => (
                <li key={`${idx}-${item.slice(0, 16)}`}>
                  <input
                    value={item}
                    aria-label={`改口说明 ${idx + 1}`}
                    onChange={(e) => setOverrides((cur) => cur.map((v, i) => (i === idx ? e.target.value : v)))}
                  />
                  <button type="button" className="ai-workbench-text" onClick={() => setOverrides((cur) => cur.filter((_, i) => i !== idx))}>移除</button>
                </li>
              ))}
              {!overrides.length && <li className="ai-handoff-empty-row">暂无后轮改口记录</li>}
            </ul>
            <div className="ai-handoff-add-row">
              <input
                value={newOverride}
                placeholder="补充改口条件（如：[第 6 轮改口] 时间窗改为近 14 天）"
                onChange={(e) => setNewOverride(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); addOverrideRow(); } }}
              />
              <button type="button" className="ai-workbench-text" onClick={addOverrideRow}>+ 添加</button>
            </div>
          </div>

          <div className="ai-handoff-field">
            <span>4. 携带的证据编号与附件引用（可勾选移除）</span>
            <div className="ai-handoff-check-tags">
              {initialPayload.verifiedEvidence.map((ev, idx) => {
                const evKey = evidenceCompositeKey(ev, idx);
                const checked = selectedEvidenceKeys[evKey] !== false;
                return (
                  <label key={evKey} className={`ai-handoff-check-tag${checked ? " is-checked" : ""}`}>
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={(e) => setSelectedEvidenceKeys((cur) => ({ ...cur, [evKey]: e.target.checked }))}
                    />
                    <strong>{ev.turnLabel ? `[${ev.turnLabel}] ` : ""}{ev.evidenceId}</strong>
                    <span>{ev.sourceLabel}{ev.dataCutoffDate ? `（${ev.dataCutoffDate}）` : ""}</span>
                  </label>
                );
              })}
              {initialPayload.attachmentRefs.map((att) => {
                const key = `${att.attachmentId}:${att.version}`;
                const checked = selectedAttachmentKeys[key] !== false;
                return (
                  <label key={key} className={`ai-handoff-check-tag is-file${checked ? " is-checked" : ""}`}>
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={(e) => setSelectedAttachmentKeys((cur) => ({ ...cur, [key]: e.target.checked }))}
                    />
                    <strong>{att.fileName}</strong>
                    <span>{att.detail}</span>
                  </label>
                );
              })}
              {!initialPayload.verifiedEvidence.length && !initialPayload.attachmentRefs.length && (
                <small className="ai-handoff-empty-note">当前会话无额外证据编号或暂存附件引用</small>
              )}
            </div>
          </div>

          <label className="ai-handoff-field">
            <span>5. 补充交接备注</span>
            <textarea
              rows={2}
              maxLength={800}
              value={userNote}
              placeholder="可选：交代输出格式或需要重点核查的异常点…"
              onChange={(e) => setUserNote(e.target.value)}
            />
          </label>

          <div className="ai-handoff-security-banner" role="note">
            <strong>安全权限提示：</strong>接手模式将重新校验您当前的店铺与成本权限，执行审批默认重置为“需确认”（不会继承全自动、联网或浏览器特权）。
          </div>
        </div>

        <footer className="ai-handoff-modal-foot">
          <button type="button" className="ai-clarify-dismiss" onClick={onClose}>取消</button>
          <button type="button" className="ai-clarify-confirm" onClick={confirm}>确认交接并继续</button>
        </footer>
      </div>
    </div>
  );
}

function AiEvidenceSidebar({
  messageId,
  initialEvidenceId,
  overlay,
  onSelectEvidenceId,
  onClose,
}: {
  messageId: string;
  initialEvidenceId: string;
  overlay: boolean;
  onSelectEvidenceId: (evidenceId: string) => void;
  onClose: () => void;
}) {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [statusCode, setStatusCode] = useState<number | null>(null);
  const [data, setData] = useState<AiMessageEvidenceResponse | null>(null);
  const [copyState, setCopyState] = useState<"" | "ok" | "blocked" | "fail">("");
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setCopyState("");
  }, [initialEvidenceId]);

  useEffect(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError("");
    setStatusCode(null);
    setCopyState("");
    // Always re-fetch ALL evidence items live with no-store (no ?evidenceId= filter)
    // so multi-evidence tabs (#E1/#E2/...) always remain visible and cost/scope revocations take effect immediately.
    setData(null);

    void fetch(`/api/ai/evidence/${encodeURIComponent(messageId)}`, {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (res) => {
        setStatusCode(res.status);
        const payload = (await res.json().catch(() => null)) as (AiMessageEvidenceResponse & { error?: string }) | null;
        if (controller.signal.aborted) return;
        if (!res.ok || !payload) {
          setData(null);
          setError(
            res.status === 403
              ? payload?.error || "当前账号权限已变更，无权查看该条原始依据明细，已拦截展示与导出。"
              : payload?.error || "读取原始依据失败，请稍后重试。",
          );
          return;
        }
        setData(payload);
        setError("");
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setData(null);
        setError(reason instanceof Error ? reason.message : "网络请求失败，无法核验原始依据。");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [messageId]);

  const activeItem = data?.items?.find((item) => item.evidenceId === initialEvidenceId) ?? data?.items?.[0] ?? null;
  const isRedacted = Boolean(data && (data.costRedacted || !data.canViewCost || activeItem?.costRedacted));
  const forbidden = statusCode === 403;
  // Defensive client-side alignment with backend evidence.py cost filter (never render leaked cost fields)
  // and guard against _fit_execution Tier-5 trimmed items omitting columns/sampleRows/metrics.
  const rawMetrics = activeItem && Array.isArray(activeItem.metrics) ? activeItem.metrics : [];
  const rawColumns = activeItem && Array.isArray(activeItem.columns) ? activeItem.columns : [];
  const rawSampleRows = activeItem && Array.isArray(activeItem.sampleRows) ? activeItem.sampleRows : [];
  const safeMetrics = rawMetrics.filter((m) => !(isRedacted && (
    m.isCostSensitive
    || isCostSensitiveColumnName(m.label)
    || (m.numeratorLabel ? isCostSensitiveColumnName(m.numeratorLabel) : false)
    || (m.denominatorLabel ? isCostSensitiveColumnName(m.denominatorLabel) : false)
  )));
  const safeColumns = rawColumns.filter((col) => !(isRedacted && isCostSensitiveColumnName(col)));
  const canCopyTsv = !forbidden && Boolean(activeItem) && safeColumns.length > 0 && rawSampleRows.length > 0;

  const copyTsv = async () => {
    if (!canCopyTsv || !activeItem) {
      setCopyState("blocked");
      return;
    }
    // Always re-authorize live right before copying so revoked permissions are enforced
    // even if the sidebar remained open across a role/permission change.
    let freshData: AiMessageEvidenceResponse | null = null;
    try {
      const res = await fetch(`/api/ai/evidence/${encodeURIComponent(messageId)}`, { cache: "no-store" });
      if (res.status === 403) {
        setStatusCode(403);
        setData(null);
        setError("当前账号权限已变更，无权导出该条原始依据明细，已拦截复制。");
        setCopyState("blocked");
        return;
      }
      const payload = (await res.json().catch(() => null)) as (AiMessageEvidenceResponse & { error?: string }) | null;
      if (!res.ok || !payload) {
        setCopyState("fail");
        return;
      }
      freshData = payload;
      setData(payload);
      setStatusCode(res.status);
    } catch {
      setCopyState("fail");
      return;
    }
    const built = buildEvidenceTsv(freshData, activeItem.evidenceId);
    if (built.blocked || !built.tsv) {
      setCopyState("blocked");
      return;
    }
    const freshRedacted = Boolean(freshData.costRedacted || !freshData.canViewCost);
    try {
      await navigator.clipboard.writeText(built.tsv);
      setCopyState("ok");
      if (freshRedacted !== isRedacted) {
        window.setTimeout(() => setCopyState(""), 2000);
      } else {
        window.setTimeout(() => setCopyState(""), 2000);
      }
    } catch {
      setCopyState("fail");
    }
  };

  return (
    <aside className={`ai-evidence-sidebar${overlay ? " is-overlay" : ""}`} role="dialog" aria-label="结论原始依据核对">
      <header className="ai-evidence-sidebar-head">
        <div>
          <strong>原始依据核对</strong>
          <small>实时二次验权 · 数据不读取本地旧缓存</small>
        </div>
        <button type="button" className="ai-workbench-icon" aria-label="关闭原始依据侧栏" onClick={onClose}><Symbol name="close" /></button>
      </header>

      {loading && <div className="ai-evidence-state" role="status"><span className="ai-workbench-spinner" /><span>正在向服务端实时核权并拉取原始依据…</span></div>}

      {!loading && error && (
        <div className="ai-evidence-error" role="alert">
          <strong>{forbidden ? "权限校验未通过（已拦截导出）" : "加载失败"}</strong>
          <p>{error}</p>
        </div>
      )}

      {!loading && !error && data && (
        <div className="ai-evidence-body">
          {isRedacted && (
            <div className="ai-evidence-redaction-banner" role="alert">
              <strong>成本敏感字段已实时脱敏</strong>
              <p>{data.redactionNotice || "当前账号无成本查看权限，已剥离成本、毛利额、毛利率与采购单价等列（复制 TSV 同步脱敏）。"}</p>
            </div>
          )}

          {data.items.length > 1 && (
            <div className="ai-evidence-tabs" role="tablist" aria-label="切换证据项">
              {data.items.map((item) => (
                <button
                  key={item.evidenceId}
                  type="button"
                  role="tab"
                  aria-selected={activeItem?.evidenceId === item.evidenceId}
                  className={`ai-evidence-tab${activeItem?.evidenceId === item.evidenceId ? " is-active" : ""}`}
                  onClick={() => onSelectEvidenceId(item.evidenceId)}
                >
                  {item.evidenceId} · {item.sourceLabel}
                </button>
              ))}
            </div>
          )}

          {activeItem ? (
            <>
              <section className="ai-evidence-section">
                <h5>来源与版本水位</h5>
                <dl className="ai-evidence-meta-grid">
                  <div><dt>证据编号</dt><dd><span className="ai-evidence-inline-pill is-static">{activeItem.evidenceId}</span></dd></div>
                  <div><dt>数据源</dt><dd>{activeItem.sourceLabel}</dd></div>
                  <div><dt>所属域</dt><dd>{activeItem.sourceDomain || "—"}</dd></div>
                  <div><dt>调用工具</dt><dd><code>{activeItem.toolName}</code></dd></div>
                  {activeItem.sourceRevision && <div><dt>批次 / 版本</dt><dd><code>{activeItem.sourceRevision}</code></dd></div>}
                  <div><dt>数据截至日</dt><dd>{activeItem.dataCutoffDate || "以来源返回为准"}</dd></div>
                  {activeItem.period && (activeItem.period.startDate || activeItem.period.endDate) && (
                    <div>
                      <dt>统计周期</dt>
                      <dd>{activeItem.period.startDate || "—"} 至 {activeItem.period.endDate || "—"}{activeItem.period.days ? `（共 ${activeItem.period.days} 天）` : ""}</dd>
                    </div>
                  )}
                </dl>
                {Object.keys(activeItem.filtersApplied || {}).length > 0 && (
                  <div className="ai-evidence-filters">
                    {Object.entries(activeItem.filtersApplied).map(([k, v]) => (
                      <span key={k} className="ai-evidence-filter-chip">{k}：{v}</span>
                    ))}
                  </div>
                )}
              </section>

              {safeMetrics.length > 0 && (
                <section className="ai-evidence-section">
                  <h5>分子 / 分母与口径拆解</h5>
                  <div className="ai-evidence-metrics">
                    {safeMetrics.map((metric, idx) => (
                      <article key={`${metric.label}-${idx}`} className="ai-evidence-metric-card">
                        <span className="ai-evidence-metric-label">{metric.label}</span>
                        <strong className="ai-evidence-metric-val">
                          {metric.value}{metric.unit ? ` ${metric.unit}` : ""}
                        </strong>
                        {metric.numeratorValue !== undefined && metric.denominatorValue !== undefined && (
                          <div className="ai-evidence-ratio-formula">
                            {metric.numeratorLabel || "总分子"}（{metric.numeratorValue}） ÷ {metric.denominatorLabel || "总分母"}（{metric.denominatorValue}）
                          </div>
                        )}
                        {metric.formulaNote && <small>{metric.formulaNote}</small>}
                      </article>
                    ))}
                  </div>
                </section>
              )}

              <section className="ai-evidence-section">
                <div className="ai-evidence-section-head">
                  <h5>原始样本明细（{rawSampleRows.length} 行）</h5>
                  <button
                    type="button"
                    className="ai-table-copy-btn"
                    disabled={!canCopyTsv}
                    onClick={() => void copyTsv()}
                  >
                    {copyState === "ok"
                      ? (isRedacted ? "已复制脱敏 TSV" : "已复制明细 TSV")
                      : copyState === "blocked"
                        ? "权限受限已拦截"
                        : copyState === "fail"
                          ? "复制失败"
                          : "复制 TSV 明细"}
                  </button>
                </div>
                {safeColumns.length > 0 && rawSampleRows.length > 0 ? (
                  <div className="ai-workbench-table ai-evidence-table-wrap">
                    <table data-column-filter-scope="none">
                      <thead>
                        <tr>
                          {safeColumns.map((col) => (
                            <th key={col} scope="col">{col}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {rawSampleRows.map((row, rIdx) => (
                          <tr key={rIdx}>
                            {safeColumns.map((col) => {
                              const cellVal = row[col];
                              return (
                                <td key={col}>
                                  {cellVal == null ? "—" : typeof cellVal === "number" ? cellVal.toLocaleString("zh-CN") : String(cellVal)}
                                </td>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="ai-evidence-empty">当前证据项暂无可展示的样本明细行。</p>
                )}
              </section>
            </>
          ) : (
            <p className="ai-evidence-empty">未找到该消息对应的原始依据记录。</p>
          )}
        </div>
      )}
    </aside>
  );
}

export function ToolStepsTimeline({ steps, progressNotes, live = false }: { steps?: AiToolStepInfo[]; progressNotes?: string[]; live?: boolean }) {
  const cleanNotes = Array.isArray(progressNotes)
    ? progressNotes.filter((note): note is string => typeof note === "string").map(note => note.trim()).filter(Boolean)
    : [];
  const stepList = Array.isArray(steps)
    ? steps.filter((step): step is AiToolStepInfo => Boolean(step && typeof step === "object" && !Array.isArray(step)))
    : [];
  if (!stepList.length && !cleanNotes.length) return null;

  const isRunning = (s: AiToolStepInfo) => s.status === "running";
  const isFailed = (s: AiToolStepInfo) => !isRunning(s) && (s.status === "failed" || s.ok === false);
  const isSucceeded = (s: AiToolStepInfo) => !isRunning(s) && !isFailed(s) && (s.status === "succeeded" || s.ok === true);
  const succeededCount = stepList.filter(isSucceeded).length;
  const failedCount = stepList.filter(isFailed).length;
  const truncatedCount = stepList.filter(s => isSucceeded(s) && s.truncated === true).length;
  const runningCount = stepList.filter(isRunning).length;
  const doneCount = succeededCount + failedCount;
  const totalMs = stepList.reduce((sum, s) => sum + (typeof s.durationMs === "number" && Number.isFinite(s.durationMs) && s.durationMs > 0 ? s.durationMs : 0), 0);
  const timeSuffix = !live && totalMs > 0 ? ` · ${(totalMs / 1000).toFixed(2)}s` : "";
  const truncatedSuffix = truncatedCount > 0 ? `（${truncatedCount} 项预览）` : "";

  let summaryText = "";
  if (!stepList.length) {
    summaryText = live ? "过程说明（处理中）" : `过程说明（${cleanNotes.length} 条）`;
  } else if (live) {
    summaryText = `正在核实 · ${doneCount}/${stepList.length} 项${failedCount > 0 ? `（${failedCount} 次未成功）` : ""}`;
  } else if (failedCount > 0 && succeededCount > 0) {
    summaryText = `已核实 ${succeededCount} 项数据${truncatedSuffix} · ${failedCount} 次未成功${timeSuffix}`;
  } else if (failedCount > 0 && succeededCount === 0) {
    summaryText = `数据查询未成功（${failedCount} 次失败）${timeSuffix}`;
  } else if (runningCount > 0 && succeededCount === 0) {
    summaryText = `核实未完成（${runningCount} 项进行中）${timeSuffix}`;
  } else if (succeededCount === 0) {
    summaryText = `工具记录（${stepList.length} 项）${timeSuffix}`;
  } else {
    summaryText = `已核实 ${succeededCount} 项数据${truncatedSuffix}${timeSuffix}`;
  }

  return (
    <details className="ai-workbench-tools ai-tool-timeline" open={live}>
      <summary>{summaryText}</summary>
      {cleanNotes.length > 0 && (
        <ul className="ai-progress-notes-list" aria-label="过程说明">
          {cleanNotes.map((note, index) => (
            <li key={`note-${index}`} className="ai-progress-note-item">{note}</li>
          ))}
        </ul>
      )}
      {stepList.length > 0 && (
        <ul className="ai-tool-steps-list">
          {stepList.map((step, index) => {
            const running = isRunning(step);
            const succeeded = isSucceeded(step);
            const failed = isFailed(step);
            const rowClass = running ? "running" : succeeded ? "succeeded" : "failed";
            const rowStatusLabel = running ? "查询中…" : succeeded ? "完成" : failed ? "失败" : "状态未知";
            const stepTitle = typeof step.title === "string" && step.title.trim()
              ? step.title
              : typeof step.name === "string" && step.name.trim()
                ? step.name
                : "数据查询";
            const stepSummary = typeof step.summary === "string" ? step.summary.trim() : "";
            return (
              <li key={typeof step.id === "string" ? step.id : `${stepTitle}-${index}`} className={`ai-tool-step-item is-${rowClass}`}>
                <span className="ai-tool-step-dot" aria-hidden="true" />
                <div className="ai-tool-step-main">
                  <div className="ai-tool-step-head">
                    <strong>{stepTitle}</strong>
                    <span className="ai-tool-step-meta">
                      {rowStatusLabel}
                      {typeof step.durationMs === "number" && Number.isFinite(step.durationMs) && step.durationMs >= 0 ? ` · ${step.durationMs}ms` : ""}
                      {typeof step.rowCount === "number" && Number.isFinite(step.rowCount) && step.rowCount >= 0 ? ` · ${step.rowCount}行` : ""}
                      {step.truncated === true ? " · 已截断" : ""}
                    </span>
                  </div>
                  {stepSummary && <small className="ai-tool-step-args">{stepSummary}</small>}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </details>
  );
}

function formatDurationMs(ms: number) {
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

export function AiChatClarificationCard({
  messageId,
  clarification,
  resolved = false,
  dismissed = false,
  disabled = false,
  onConfirm,
  onDismiss,
}: {
  messageId: string;
  clarification: AiClarification;
  resolved?: boolean;
  dismissed?: boolean;
  disabled?: boolean;
  onConfirm?: (messageId: string, answerText: string) => void;
  onDismiss?: (messageId: string) => void;
}) {
  const [selectedLabel, setSelectedLabel] = useState("");
  const [freeform, setFreeform] = useState("");
  if (!clarification || typeof clarification !== "object" || Array.isArray(clarification)) return null;
  const question = typeof clarification.question === "string" ? clarification.question.trim() : "";
  const seenLabels = new Set<string>();
  const options = Array.isArray(clarification.options)
    ? clarification.options
        .filter((item): item is AiClarification["options"][number] => Boolean(item && typeof item === "object" && !Array.isArray(item) && typeof item.label === "string" && item.label.trim()))
        .map(item => ({
          label: item.label.trim(),
          description: typeof item.description === "string" ? item.description.trim() : "",
          recommended: item.recommended === true,
        }))
        .filter(item => {
          if (seenLabels.has(item.label)) return false;
          seenLabels.add(item.label);
          return true;
        })
        .slice(0, 4)
    : [];
  if (!question || options.length < 2) return null;

  if (resolved || dismissed) {
    return (
      <div className="ai-clarify-card is-collapsed" data-clarify-state={dismissed ? "dismissed" : "resolved"} aria-label="澄清范围已结束">
        <strong className="ai-clarify-question">{question}</strong>
        <span className="ai-clarify-state-tag">{dismissed ? "已忽略" : "已继续"}</span>
      </div>
    );
  }

  const trimmedFreeform = freeform.trim();
  const chosenText = trimmedFreeform
    ? (selectedLabel ? `${selectedLabel}；补充：${trimmedFreeform}` : trimmedFreeform)
    : selectedLabel;
  const allowFreeform = clarification.allowFreeform !== false;

  return (
    <section className="ai-clarify-card" data-clarify-state="active" aria-label="确认查询范围">
      <h4 className="ai-clarify-question">{question}</h4>
      <div className="ai-clarify-options" role="radiogroup" aria-label={question}>
        {options.map((option, index) => {
          const isSelected = selectedLabel === option.label;
          return (
            <button
              key={`${option.label}-${index}`}
              type="button"
              role="radio"
              aria-checked={isSelected}
              className={`ai-clarify-option${isSelected ? " is-selected" : ""}`}
              disabled={disabled}
              onClick={() => setSelectedLabel(cur => cur === option.label ? "" : option.label)}
            >
              <span className="ai-clarify-radio" aria-hidden="true" />
              <span className="ai-clarify-option-body">
                <span className="ai-clarify-option-head">
                  <strong>{option.label}</strong>
                  {option.recommended && <span className="ai-clarify-badge">推荐</span>}
                </span>
                {option.description && <small>{option.description}</small>}
              </span>
            </button>
          );
        })}
      </div>
      {allowFreeform && (
        <label className="ai-clarify-freeform">
          <span>其他 / 自由补充</span>
          <input
            type="text"
            maxLength={300}
            value={freeform}
            disabled={disabled}
            placeholder="可选：补充店铺、日期或其他范围条件"
            onChange={event => setFreeform(event.target.value)}
          />
        </label>
      )}
      <div className="ai-clarify-actions">
        <button
          type="button"
          className="ai-clarify-dismiss"
          disabled={disabled}
          onClick={() => onDismiss?.(messageId)}
        >
          忽略
        </button>
        <button
          type="button"
          className="ai-clarify-confirm"
          disabled={disabled || !chosenText}
          onClick={() => { if (chosenText) onConfirm?.(messageId, chosenText); }}
        >
          确认并继续
        </button>
      </div>
      <small className="ai-clarify-foot">用于明确查询范围，不代表授权执行业务写入</small>
    </section>
  );
}

export function computeExecPopoverBelow(spaceAbove: number, spaceBelow: number): boolean {
  return spaceAbove < 368 && spaceBelow > spaceAbove;
}

export function computeExecPopoverMaxHeight(availSpace: number): number {
  return Math.max(150, Math.min(360, Math.floor(availSpace - 12)));
}

export function ExecutionPopover({ value, open, below = false, maxHeight }: { value?: AiExecutionInfo; open: boolean; below?: boolean; maxHeight?: number }) {
  if (!open || (!value?.durationMs && !value?.providerCalls)) return null;
  const guidance = executionSelection(value.guidance, "rules");
  const skills = executionSelection(value.skills, "skills");
  const number = (n: number | null | undefined) => n == null ? "未报告" : n.toLocaleString();
  const stops: Record<string, string> = { stop: "正常完成", end_turn: "正常完成", completed: "正常完成", length: "达到输出上限", max_tokens: "达到输出上限", output_limit: "达到输出上限", shortcut: "快捷回复", stop_sequence: "停止序列", tool_calls: "工具调用", tool_use: "工具调用" };
  const timingParts: string[] = [];
  const validMs = (raw: number | null | undefined): raw is number => typeof raw === "number" && Number.isFinite(raw) && raw >= 0;
  if (value.stageTimings) {
    if (validMs(value.stageTimings.firstTokenMs)) timingParts.push(`首字 ${formatDurationMs(value.stageTimings.firstTokenMs)}`);
    if (validMs(value.stageTimings.providerMs)) timingParts.push(`模型推理 ${formatDurationMs(value.stageTimings.providerMs)}`);
    if (validMs(value.stageTimings.toolMs) && value.stageTimings.toolMs > 0) timingParts.push(`工具耗时 ${formatDurationMs(value.stageTimings.toolMs)}`);
    if (validMs(value.stageTimings.contextMs) && value.stageTimings.contextMs > 0) timingParts.push(`上下文 ${formatDurationMs(value.stageTimings.contextMs)}`);
    if (validMs(value.stageTimings.admitMs) && value.stageTimings.admitMs > 0) timingParts.push(`准入 ${formatDurationMs(value.stageTimings.admitMs)}`);
  }
  return (
    <div className={`ai-exec-pop${below ? " is-below" : ""}`} style={maxHeight != null ? { maxHeight } : undefined} role="dialog" aria-label="本轮执行与用量">
      <h5>本轮执行与用量</h5>
      <dl>
        <div><dt>状态与耗时</dt><dd>{value.outputTruncated ? "达到输出上限" : stops[value.stopReason ?? ""] ?? "已完成"} · {((value.durationMs ?? 0) / 1000).toFixed(1)}s</dd></div>
        {timingParts.length > 0 && <div><dt>分段耗时</dt><dd>{timingParts.join(" · ")}</dd></div>}
        <div><dt>输入 / 输出 Token</dt><dd>{number(value.inputTokens)} / {number(value.outputTokens)}</dd></div>
        {value.reasoningTokens != null && <div><dt>思考 Token</dt><dd>{number(value.reasoningTokens)}</dd></div>}
        {value.cachedInputTokens != null && <div><dt>缓存命中</dt><dd>{number(value.cachedInputTokens)}{value.inputTokens ? ` (${Math.min(100, Math.round((value.cachedInputTokens / Math.max(1, value.inputTokens)) * 100))}%)` : ""}</dd></div>}
        <div><dt>模型 / 工具调用</dt><dd>{value.providerCalls ?? 0} / {value.toolCalls ?? 0}</dd></div>
        {!!value.transientRetries && <div><dt>自动重试</dt><dd>首字节前重试 {value.transientRetries} 次</dd></div>}
        {value.fallbackModelName && <div><dt>备用模型</dt><dd>已切换至「{value.fallbackModelName}」</dd></div>}
        <div><dt>估算上下文</dt><dd>{number(value.context?.estimatedInputTokens)} / {number(value.context?.contextWindowTokens)}</dd></div>
        {!!value.context?.droppedMessages && <div><dt>已移出上下文旧消息</dt><dd>{value.context.droppedMessages} 条</dd></div>}
        <div><dt>配置版本</dt><dd>{guidance ? guidance.version === 0 ? "系统默认" : `v${guidance.version}` : "未记录"}</dd></div>
        {guidance && <div><dt>业务口径</dt><dd>{guidance.names.join("、") || "通用口径"}{selectionNote(guidance)}</dd></div>}
        {skills && <div><dt>命中技能 · v{skills.version}</dt><dd>{skills.names.join("、") || "未匹配技能"}</dd></div>}
        {value.conversationSettings && (() => {
          const requested = value.conversationSettings.thinkingLevel ?? null;
          // Replies saved before effectiveThinkingLevel existed only carry the
          // requested level; show that alone instead of a false mismatch.
          const recorded = value.conversationSettings.effectiveThinkingLevel;
          const effective = recorded === undefined ? requested : recorded ?? null;
          const label = (level: string | null) => level === "off" ? "关闭" : thinkingLabel(level);
          return (
            <div>
              <dt>思考</dt>
              <dd>{requested === effective
                ? label(requested)
                : <>请求 {label(requested)} · 实际 {label(effective)}</>}{value.conversationSettings.autoThinkingSelected ? " · 自动低档提速" : ""}</dd>
            </div>
          );
        })()}
      </dl>
      <small>上下文为估算值，实际用量以供应商返回为准。{(value.usageReportedCalls ?? 0) < (value.providerCalls ?? 0) ? "部分调用未报告完整用量。" : ""}</small>
    </div>
  );
}

// Scheduled and older replies can omit selection evidence or persist an empty object.
// Missing evidence must not be presented as the default configuration or an empty selection.
// A reply whose citations did not fit execution_json's 16384-byte CHECK carries
// `rulesOmitted` (prompt_settings.fit_evidence); the names below are shown to the
// user, so a shortened list must say so instead of reading as the whole list.
function executionSelection(value: unknown, key: "rules" | "skills"): { version: number; names: string[]; omitted: number | null; partial: boolean } | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const items = record[key];
  if (typeof record.version !== "number" || !Number.isSafeInteger(record.version) || record.version < 0 || !Array.isArray(items)) return null;
  const names: string[] = [];
  for (const item of items) {
    if (!item || typeof item !== "object" || typeof item.name !== "string") return null;
    names.push(item.name);
  }
  const recorded = key === "rules" ? record.rulesOmitted : undefined;
  const omitted = typeof recorded === "number" && Number.isSafeInteger(recorded) && recorded > 0 ? recorded : null;
  return { version: record.version, names, omitted, partial: recorded !== undefined && recorded !== false && recorded !== 0 };
}

function selectionNote(selection: { omitted: number | null; partial: boolean }) {
  if (!selection.partial) return "";
  return selection.omitted === null ? "（另有部分口径未记录）" : `（另有 ${selection.omitted} 条口径未记录）`;
}

function date(value: string) { const parsed = new Date(value); return Number.isNaN(parsed.getTime()) ? "" : parsed.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }); }

export default function AiChatWorkbench(props: AiWorkbenchProps) {
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyCollapsed, setHistoryCollapsed] = useState(false);
  const [narrow, setNarrow] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [copied, setCopied] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const [previewImage, setPreviewImage] = useState<{ name: string; url: string } | null>(null);
  const [canvasPayload, setCanvasPayload] = useState<CanvasPayload | null>(null);
  const [evidencePanel, setEvidencePanel] = useState<{ messageId: string; evidenceId: string } | null>(null);
  const [handoffModal, setHandoffModal] = useState<{ payload: AiStructuredHandoffPayload; extraFiles?: File[] } | null>(null);
  const [projectScopeOpen, setProjectScopeOpen] = useState(false);
  const [skillMenuOpen, setSkillMenuOpen] = useState(false);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [mentionDismissed, setMentionDismissed] = useState(false);
  const [openExecId, setOpenExecId] = useState("");
  const [openExecBelow, setOpenExecBelow] = useState(false);
  const [openExecMaxHeight, setOpenExecMaxHeight] = useState<number | undefined>(undefined);
  const [localNotice, setLocalNotice] = useState("");
  const [largeFileGuide, setLargeFileGuide] = useState<{ fileName: string; sizeBytes: number; files: File[] } | null>(null);
  const [memoryDialog, setMemoryDialog] = useState<{ kind: "preference" | "glossary" | "business_context"; key: string; content: string; saving?: boolean; error?: string } | null>(null);
  const [editingMsgId, setEditingMsgId] = useState("");
  const [editingMsgDraft, setEditingMsgDraft] = useState("");
  const [findOpen, setFindOpen] = useState(false);
  const [findQuery, setFindQuery] = useState("");
  const [findCursor, setFindCursor] = useState(0);
  const [customChips, setCustomChips] = useState<CustomStarterChip[]>([]);
  const [chipModalOpen, setChipModalOpen] = useState(false);
  const [chipLabelDraft, setChipLabelDraft] = useState("");
  const [chipPromptDraft, setChipPromptDraft] = useState("");
  const [dismissedClarifyIds, setDismissedClarifyIds] = useState<Record<string, boolean>>({});
  const [submittedClarifyIds, setSubmittedClarifyIds] = useState<Record<string, boolean>>({});
  const [floatingSelection, setFloatingSelection] = useState<AiSelectionQuote | null>(null);
  const [rewriteMenuMsgId, setRewriteMenuMsgId] = useState("");
  const [feedbackModal, setFeedbackModal] = useState<{
    messageId: string;
    selectedSentence: string;
    errorReason: AiSentenceErrorReason;
    effectScope: AiSentenceEffectScope;
    correctionNote: string;
    submitting?: boolean;
    error?: string;
  } | null>(null);
  const [withdrawingFbId, setWithdrawingFbId] = useState("");
  const findInputRef = useRef<HTMLInputElement>(null);
  const workbenchRef = useRef<HTMLElement>(null);
  const dragDepthRef = useRef(0);
  const imageInputRef = useRef<HTMLInputElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const settings = props.settings ?? DEFAULT_CHAT_SETTINGS;
  const onSettings = props.onSettings ?? (() => undefined);
  const images = props.images ?? [];
  const documents = props.documents ?? [];
  useEffect(() => { setCustomChips(readCustomStarterChips()); }, []);
  const scroll = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const pinned = useRef(true);
  useEffect(() => {
    const media = window.matchMedia("(max-width:760px)");
    const update = () => setNarrow(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    pinned.current = true;
    setOpenExecId("");
    setOpenExecBelow(false);
    setOpenExecMaxHeight(undefined);
    setCanvasPayload(null);
    setEvidencePanel(null);
    setHandoffModal(null);
    setProjectScopeOpen(false);
    setSkillMenuOpen(false); setMentionDismissed(true);
    setMentionIndex(0);
    setDismissedClarifyIds({});
    setSubmittedClarifyIds({});
    setFloatingSelection(null);
    setRewriteMenuMsgId("");
    setEditingMsgId("");
    setFeedbackModal(null);
    props.onSelectionQuote?.(null);
    if (/^\/(技能)?\s*$/.test(props.draft)) props.onDraft("");
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.activeConversationId]);
  useEffect(() => {
    if (!previewImage && !memoryDialog && !openExecId && !canvasPayload && !evidencePanel && !handoffModal && !detailsOpen && !findOpen && !chipModalOpen && !feedbackModal && !rewriteMenuMsgId && !floatingSelection) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (document.querySelector("dialog[open]")) return;
      if (previewImage) {
        event.preventDefault();
        event.stopPropagation();
        setPreviewImage(null);
      } else if (feedbackModal) {
        event.preventDefault();
        event.stopPropagation();
        if (!feedbackModal.submitting) setFeedbackModal(null);
      } else if (rewriteMenuMsgId) {
        event.preventDefault();
        event.stopPropagation();
        setRewriteMenuMsgId("");
      } else if (floatingSelection) {
        event.preventDefault();
        event.stopPropagation();
        setFloatingSelection(null);
      } else if (handoffModal) {
        event.preventDefault();
        event.stopPropagation();
        setHandoffModal(null);
      } else if (chipModalOpen) {
        event.preventDefault();
        event.stopPropagation();
        setChipModalOpen(false);
      } else if (findOpen) {
        event.preventDefault();
        event.stopPropagation();
        setFindOpen(false);
      } else if (memoryDialog) {
        event.preventDefault();
        event.stopPropagation();
        if (!memoryDialog.saving) setMemoryDialog(null);
      } else if (openExecId) {
        event.preventDefault();
        event.stopPropagation();
        setOpenExecId("");
      } else if (evidencePanel) {
        event.preventDefault();
        event.stopPropagation();
        setEvidencePanel(null);
      } else if (canvasPayload) {
        event.preventDefault();
        event.stopPropagation();
        setCanvasPayload(null);
      } else if (detailsOpen) {
        event.preventDefault();
        event.stopPropagation();
        setDetailsOpen(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [previewImage, memoryDialog, openExecId, canvasPayload, evidencePanel, handoffModal, detailsOpen, findOpen, chipModalOpen, feedbackModal, rewriteMenuMsgId, floatingSelection]);
  useEffect(() => {
    const onFindShortcut = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "f") return;
      const root = workbenchRef.current;
      if (!root || root.offsetParent === null) return;
      event.preventDefault();
      setFindOpen(true);
      window.setTimeout(() => findInputRef.current?.focus(), 0);
    };
    window.addEventListener("keydown", onFindShortcut);
    return () => window.removeEventListener("keydown", onFindShortcut);
  }, []);
  useEffect(() => {
    if (pinned.current && scroll.current && !props.loadingOlderMessages) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [props.messages, props.liveAnswer, props.activeConversationId, props.loadingOlderMessages]);
  useEffect(() => { if (!copied) return; const timer = setTimeout(() => setCopied(""), 2200); return () => clearTimeout(timer); }, [copied]);
  useEffect(() => { if (!localNotice) return; const timer = setTimeout(() => setLocalNotice(""), 4200); return () => clearTimeout(timer); }, [localNotice]);
  useEffect(() => {
    const element = input.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, props.compact ? 96 : 168)}px`;
  }, [props.draft, props.compact]);
  useEffect(() => {
    if (!openExecId && !rewriteMenuMsgId && !floatingSelection) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Element ? event.target : null;
      if (openExecId && !target?.closest(".ai-exec-pop, [data-exec-toggle]")) setOpenExecId("");
      if (rewriteMenuMsgId && !target?.closest(".ai-rewrite-menu-wrap")) setRewriteMenuMsgId("");
      if (floatingSelection && !target?.closest(".ai-selection-action-bar")) setFloatingSelection(null);
    };
    const onSelectionChange = () => {
      if (!floatingSelection || typeof window === "undefined") return;
      const sel = window.getSelection?.();
      if (!sel || sel.isCollapsed) setFloatingSelection(null);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("selectionchange", onSelectionChange);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("selectionchange", onSelectionChange);
    };
  }, [openExecId, rewriteMenuMsgId, floatingSelection]);

  const activeSend = props.sending || Boolean(props.stopping);
  const visible = props.messages.filter(m => m.conversationId === props.activeConversationId);
  const normalizedFind = findQuery.trim().toLocaleLowerCase();
  const findHitIds = useMemo(
    () => (normalizedFind ? visible.filter(m => m.content.toLocaleLowerCase().includes(normalizedFind)).map(m => m.id) : []),
    [visible, normalizedFind],
  );
  const activeFindId = findHitIds.length ? findHitIds[findCursor % findHitIds.length] : "";
  useEffect(() => {
    setFindCursor(0);
  }, [normalizedFind, props.activeConversationId]);
  useEffect(() => {
    if (!activeFindId || !scroll.current) return;
    const el = scroll.current.querySelector<HTMLElement>(`[data-message-id="${activeFindId}"]`);
    el?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [activeFindId, findCursor]);
  const isBlank = !visible.length && !props.liveAnswer;
  const lastMessage = visible.at(-1);
  const latestGuidance = executionSelection(visible.filter(m => m.role === "assistant").at(-1)?.execution?.guidance, "rules");
  const showPendingPrompt = lastMessage?.role !== "user" || lastMessage.content !== props.liveAnswer?.prompt;
  const liveStreamContent = useProgressiveStreamText(props.liveAnswer?.content ?? "", Boolean(props.liveAnswer && props.sending));
  const canAttach = Boolean(props.canChat && !activeSend && !props.recoveryBlocked && (props.onAddImages || props.onAddDocuments));
  const canSend = props.canChat && !props.busy && !activeSend && !props.recoveryBlocked && !(props.contextError && props.context) && (!!props.draft.trim() || images.length > 0 || documents.length > 0);
  function routeIncomingFiles(files: File[]) {
    const imageFiles = files.filter(isImageFile);
    const nonImages = files.filter(file => !isImageFile(file));
    const directDocs = nonImages.filter(file => isSupportedChatDocument(file) && file.size > 0 && file.size <= CHAT_DOCUMENT_MAX_BYTES);
    const oversizedOrUnsupported = nonImages.filter(file => !isSupportedChatDocument(file) || file.size > CHAT_DOCUMENT_MAX_BYTES);
    if (imageFiles.length) props.onAddImages?.(imageFiles);
    if (directDocs.length && props.onAddDocuments) {
      props.onAddDocuments(directDocs);
    } else if (directDocs.length) {
      oversizedOrUnsupported.push(...directDocs);
    }
    if (oversizedOrUnsupported.length) {
      const first = oversizedOrUnsupported[0]!;
      setLargeFileGuide({ fileName: first.name || "未命名文件", sizeBytes: first.size, files: oversizedOrUnsupported });
      setLocalNotice(`「${first.name || "文件"}」超过对话 2 MiB 直读上限或需脚本深度处理，可一键带原件转入智能体。`);
    }
  }
  function saveCustomChip() {
    const label = chipLabelDraft.trim().slice(0, 24);
    const prompt = chipPromptDraft.trim().slice(0, 600);
    if (!label || !prompt) return;
    const next = [...customChips, { id: `chip-${Date.now()}`, label, prompt }].slice(0, 12);
    setCustomChips(next);
    try { localStorage.setItem(CUSTOM_CHIPS_STORAGE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
    setChipLabelDraft("");
    setChipPromptDraft("");
  }
  function deleteCustomChip(id: string) {
    const next = customChips.filter(item => item.id !== id);
    setCustomChips(next);
    try { localStorage.setItem(CUSTOM_CHIPS_STORAGE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
  }
  async function copy(message: Message) {
    try { await navigator.clipboard.writeText(renderAnalysisFencesToReadableMarkdown(message.content)); setCopied(message.id); } catch { setCopied("failed"); }
  }
  function newChat() { setCanvasPayload(null); props.onNew(); setHistoryOpen(false); input.current?.focus(); }
  function suggest(value: string) { props.onDraft(value); input.current?.focus(); }
  function handleDragEnter(event: DragEvent<HTMLElement>) {
    if (!canAttach || !hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setDragActive(true);
  }
  function handleDragOver(event: DragEvent<HTMLElement>) {
    if (!canAttach || !hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    if (!dragActive) setDragActive(true);
  }
  function handleDragLeave(event: DragEvent<HTMLElement>) {
    if (!canAttach) return;
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) setDragActive(false);
  }
  function handleDrop(event: DragEvent<HTMLElement>) {
    if (!canAttach || !hasFileTransfer(event.dataTransfer)) return;
    event.preventDefault();
    dragDepthRef.current = 0;
    setDragActive(false);
    const files = Array.from(event.dataTransfer.files ?? []);
    if (!files.length) return;
    routeIncomingFiles(files);
  }
  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    if (!canAttach) return;
    const pastedImages = extractClipboardImages(event.clipboardData);
    if (!pastedImages.length) return;
    event.preventDefault();
    props.onAddImages?.(pastedImages);
  }

  const openHandoffModal = (targetMode: AiHandoffTargetMode, opts?: { initialGoal?: string; extraFiles?: File[] }) => {
    const payload = buildStructuredHandoff({
      messages: visible.map((m) => ({
        id: m.id,
        role: m.role,
        content: m.content,
        messageKind: m.messageKind,
        evidenceItems: m.execution?.evidenceItems,
      })),
      draftInput: props.draft,
      stagedAttachments: props.stagedAttachments,
      extraFiles: opts?.extraFiles?.map((f) => ({ name: f.name || "附件", sizeBytes: f.size })),
      projectScopeSummary: props.activeProjectScope,
      targetMode,
      initialGoal: opts?.initialGoal,
    });
    setHandoffModal({ payload, extraFiles: opts?.extraFiles });
  };

  const confirmHandoffModal = (payload: AiStructuredHandoffPayload, extraFiles?: File[]) => {
    setHandoffModal(null);
    if (payload.targetMode === "canvas") {
      openCanvas({
        kind: "report",
        title: payload.goal.slice(0, 48) || props.currentTitle || "结构化分析草稿",
        content: formatStructuredHandoffCanvasMarkdown(payload),
        createdAt: payload.createdAt,
      });
      return;
    }
    props.onStructuredHandoff?.(payload, extraFiles);
  };

  const shared = useConversationSurface("chat", { title: props.currentTitle || "新对话",
    titleBadge: props.ephemeralMode ? "临时" : undefined,
    selectedId: props.activeConversationId,
    entries: props.conversations.map((c) => ({ ...c, badge: c.ephemeral ? "临时" : undefined })),
    canNew: !props.busy, canDelete: props.canChat, busy: props.busy,
    loading: props.loading || props.loadingMoreConversations, hasMore: props.hasMoreConversations,
    archivedCount: props.archivedCount, showingArchived: props.showingArchived,
    onToggleArchived: props.onToggleArchived, onArchive: props.onArchive,
    headerKey: `${Boolean(props.ephemeralMode)}:${props.activeProjectScope?.projectId ?? ""}:${props.busy}:${activeSend}`,
    headerSlot: (props.onToggleEphemeral || props.activeProjectScope) ? (
      <div className="ai-header-b2-controls">
        {props.activeProjectScope && !props.ephemeralMode && (
          <span className="ai-header-project-badge" title={`所属专题项目：${props.activeProjectScope.projectName}`}>
            项目：{props.activeProjectScope.projectName}
          </span>
        )}
        {props.onToggleEphemeral && (
          <button
            type="button"
            className={`ai-ephemeral-toggle${props.ephemeralMode ? " is-on" : ""}`}
            aria-pressed={Boolean(props.ephemeralMode)}
            disabled={props.busy || activeSend}
            title="开启临时对话：不读取个人记忆与项目资料，不沉淀长期记忆，24小时后自动清理"
            onClick={props.onToggleEphemeral}
          >
            {props.ephemeralMode ? "临时对话 · 已开启" : "临时对话"}
          </button>
        )}
      </div>
    ) : undefined,
    headerMenuKey: `${isBlank}:${visible.length}`,
    headerMenu: (close) => (!isBlank ? (
      <>
        <button
          type="button"
          role="menuitem"
          className="ai-header-menu-item"
          onClick={() => { close(); setFindOpen(open => !open); window.setTimeout(() => findInputRef.current?.focus(), 0); }}
        >
          <Icon name="search" />
          <span>对话内查找 (⌘F)</span>
        </button>
        {props.ephemeralMode && props.activeConversationId && props.canChat && (
          <button
            type="button"
            role="menuitem"
            className="ai-header-menu-item is-danger"
            onClick={() => { close(); props.onDelete(props.activeConversationId); }}
          >
            <Icon name="trash" />
            <span>立即销毁此临时对话</span>
          </button>
        )}
      </>
    ) : null),
    onNew: newChat, onOpen: props.onOpen, onDelete: props.onDelete, onRename: props.onRename, onSearch: props.onSearch,
    onMore: props.onMore, onRefresh: props.onRefresh,
    onDetails: () => setDetailsOpen(value => { const next = !value; if (next) { setCanvasPayload(null); setEvidencePanel(null); } return next; }) });

  const nav = useConversationNav();
  const selectedModel = props.models.find(model => model.id === props.selectedModelId);
  const fallbackVisionModel = props.models.find(model => model.modelType === "vision");
  const showVisionGuard = images.length > 0 && selectedModel && selectedModel.modelType !== "vision";
  const latestCtx = visible.filter(m => m.role === "assistant").at(-1)?.execution?.context;
  const ctxPercent = latestCtx?.estimatedInputTokens && latestCtx?.contextWindowTokens
    ? Math.min(100, Math.round((latestCtx.estimatedInputTokens / latestCtx.contextWindowTokens) * 100))
    : null;
  const shownCtxPercent = isBlank ? 0 : (ctxPercent ?? 0);
  const composerEditable = props.canChat && !props.sending && !props.busy && !props.recoveryBlocked;
  const activeTrigger = !mentionDismissed && composerEditable ? detectComposerTrigger(skillMenuOpen ? "/技能" : props.draft) : null;
  const dismissMention = () => {
    setSkillMenuOpen(false); setMentionDismissed(true);
    setMentionIndex(0);
    if (/^\/(技能)?\s*$/.test(props.draft)) props.onDraft("");
  };
  const openCanvas = useCallback((payload: CanvasPayload) => { setDetailsOpen(false); setEvidencePanel(null); setCanvasPayload(payload); }, []);
  const openEvidence = useCallback((messageId: string, evidenceId: string) => {
    setDetailsOpen(false);
    setCanvasPayload(null);
    setEvidencePanel({ messageId, evidenceId });
  }, []);
  const draftRef = useRef(props.draft);
  draftRef.current = props.draft;
  const onDraftRef = useRef(props.onDraft);
  onDraftRef.current = props.onDraft;
  const addFollowUp = useCallback((question: string) => {
    const cur = draftRef.current.trim();
    onDraftRef.current(cur ? `${cur}\n${question}` : question);
    input.current?.focus();
  }, []);
  const chatAnalysis = useMemo<AnalysisOptions>(() => ({ followUp: addFollowUp, allowLocalExport: true }), [addFollowUp]);
  const liveAnalysis = useMemo<AnalysisOptions>(() => ({ waiting: true }), []);
  const applySuggestion = (item: ComposerSuggestion, startIndex: number) => {
    setSkillMenuOpen(false);
    setMentionIndex(0);
    setMentionDismissed(false);
    if (item.apply.kind === "preset") {
      onSettings({ promptPreset: item.apply.preset });
      props.onDraft("");
    } else if (item.apply.kind === "replace") {
      props.onDraft(skillMenuOpen ? item.apply.text + props.draft : item.apply.text);
    } else {
      const prefix = props.draft.slice(0, startIndex);
      props.onDraft(`${prefix}${item.apply.text} `);
    }
    input.current?.focus();
  };
  const triggerSlashSkill = () => {
    if (activeTrigger?.trigger === "/") {
      dismissMention();
      return;
    }
    setSkillMenuOpen(true);
    setMentionDismissed(false);
    setMentionIndex(0);
    input.current?.focus();
  };
  const submitMemoryDialog = async () => {
    if (!memoryDialog || !props.onSaveMemory || memoryDialog.saving) return;
    if (!memoryDialog.key.trim() || !memoryDialog.content.trim()) {
      setMemoryDialog(cur => cur ? { ...cur, error: "请填写记忆名称和稳定内容。" } : null);
      return;
    }
    setMemoryDialog(cur => cur ? { ...cur, saving: true, error: "" } : null);
    try {
      await props.onSaveMemory({ kind: memoryDialog.kind, key: memoryDialog.key.trim(), content: memoryDialog.content.trim() });
      setMemoryDialog(null);
    } catch (reason) {
      setMemoryDialog(cur => cur ? { ...cur, saving: false, error: reason instanceof Error ? reason.message : "保存失败" } : null);
    }
  };

  const imageTray = images.length > 0 && (
    <div className="ai-composer-images" aria-label="已添加图片">
      {images.map((item) => (
        <div key={item.id} className="ai-composer-image-item">
          <button type="button" className="ai-composer-image-thumb" title={`${item.name}（${formatAttachmentSize(item.sizeBytes)}），点击预览`} onClick={() => setPreviewImage({ name: item.name, url: item.previewUrl })}>
            <img src={item.previewUrl} alt={item.name} />
          </button>
          <span className="ai-composer-image-meta" title={item.name}>
            <strong>{item.name}</strong>
            <small>{formatAttachmentSize(item.sizeBytes)}{item.compressed ? " · 已压缩" : ""}</small>
          </span>
          {props.onRemoveImage && (
            <button type="button" className="ai-composer-image-remove" aria-label={`移除图片 ${item.name}`} disabled={props.sending} onClick={() => props.onRemoveImage?.(item.id)}>×</button>
          )}
        </div>
      ))}
    </div>
  );

  const documentTray = documents.length > 0 && (
    <div className="ai-composer-docs" aria-label="已添加直读文档">
      {documents.map((doc) => (
        <div key={doc.id} className="ai-doc-pill">
          <span className="ai-doc-pill-badge">{doc.extLabel}</span>
          <span className="ai-doc-pill-meta" title={doc.name}>
            <strong>{doc.name}</strong>
            <small>{formatAttachmentSize(doc.sizeBytes)} · 对话直读</small>
          </span>
          {(props.onSwitchToAgentLargeFile || props.onStructuredHandoff) && (
            <button
              type="button"
              className="ai-workbench-text"
              title="携带原件切换至智能体执行深度脚本计算"
              disabled={props.sending}
              onClick={() => {
                if (props.onStructuredHandoff) {
                  openHandoffModal("agent", { initialGoal: `深度分析文件「${doc.name}」`, extraFiles: [doc.rawFile] });
                } else {
                  props.onSwitchToAgentLargeFile?.(doc.name, [doc.rawFile]);
                }
              }}
            >
              转智能体
            </button>
          )}
          {props.onRemoveDocument && (
            <button type="button" className="ai-composer-image-remove" aria-label={`移除文档 ${doc.name}`} disabled={props.sending} onClick={() => props.onRemoveDocument?.(doc.id)}>×</button>
          )}
        </div>
      ))}
    </div>
  );

  const hasExtra = shared && !!settings.extraInstructions.trim();
  const hasCustomPreset = shared && settings.promptPreset !== "general";
  const queuedFollowUpText = props.queuedFollowUp?.trim() ?? "";
  const pendingStoppedAskText = props.pendingStoppedAsk?.trim() ?? "";
  const canQueueNextTurn = props.sending && !props.stopping && !props.recoveryBlocked;
  const stagedAttachments = props.stagedAttachments ?? [];
  const hasProjectScope = Boolean(props.activeProjectScope && !props.ephemeralMode);
  const hasEphemeralBar = Boolean(props.ephemeralMode);
  const hasSelectionQuote = Boolean(props.selectionQuote);
  const contextStrip = (hasSelectionQuote || hasEphemeralBar || hasProjectScope || stagedAttachments.length > 0 || pendingStoppedAskText || queuedFollowUpText || props.context || hasExtra || hasCustomPreset || images.length > 0 || documents.length > 0) ? (
    <div className="ai-composer-tray">
      {props.selectionQuote && (
        <div className="ai-selection-quote-pill" role="status" aria-label="已引用定向追问内容">
          <span className="ai-selection-quote-badge">{props.selectionQuote.kind === "table_row" ? "引用表格行" : "定向追问"}</span>
          <span className="ai-selection-quote-text" title={props.selectionQuote.text}>{props.selectionQuote.text}</span>
          <button
            type="button"
            className="ai-workbench-icon"
            aria-label="移除定向引用"
            onClick={() => props.onSelectionQuote?.(null)}
          >
            <Symbol name="close" />
          </button>
        </div>
      )}
      {hasEphemeralBar && (
        <div className="ai-ephemeral-banner" role="status" aria-live="polite">
          <span className="ai-ephemeral-banner-text">
            <strong>临时对话已开启：</strong>不读取个人记忆与项目资料，不沉淀长期记忆，24 小时后自动清理（安全与计费审计照常）
          </span>
          {props.activeConversationId && props.canChat && (
            <button
              type="button"
              className="ai-ephemeral-destroy-btn"
              disabled={props.busy || activeSend}
              onClick={() => props.onDelete(props.activeConversationId)}
            >
              立即销毁
            </button>
          )}
        </div>
      )}
      {hasProjectScope && props.activeProjectScope && (
        <div className="ai-project-context-bar" role="status">
          <span className="ai-project-context-text">
            所属专题项目：<strong>《{props.activeProjectScope.projectName}》</strong>
            {" · "}已纳入{props.activeProjectScope.hasInstructions ? "指令/" : ""}{props.activeProjectScope.fileCount}份文件/{props.activeProjectScope.noteCount}条笔记
          </span>
          <span className="ai-project-context-actions">
            <button type="button" className="ai-workbench-text" onClick={() => setProjectScopeOpen((v) => !v)}>
              {projectScopeOpen ? "收起范围" : "查看引用范围"}
            </button>
            {props.onClearProjectScope && (
              <button type="button" className="ai-workbench-text" onClick={props.onClearProjectScope}>
                退出项目上下文
              </button>
            )}
          </span>
          {projectScopeOpen && (
            <div className="ai-project-context-popover">
              <div>自定义指令：{props.activeProjectScope.hasInstructions ? `已配置 ${props.activeProjectScope.instructionsChars} 字` : "未配置"}</div>
              <div>项目资料（{props.activeProjectScope.fileCount} 份）：{props.activeProjectScope.fileNames.length ? props.activeProjectScope.fileNames.join("、") : "暂无文件"}</div>
              <div>置顶笔记：{props.activeProjectScope.noteCount} 条</div>
            </div>
          )}
        </div>
      )}
      {stagedAttachments.length > 0 && (
        <div className="ai-staged-attachments-bar" aria-label="本会话已暂存原件">
          <span className="ai-staged-attachments-label">本会话已暂存原件（跨轮免重传，7天自动清理）：</span>
          <div className="ai-staged-attachments-scroll">
            {stagedAttachments.map((att) => (
              <span key={`${att.attachmentId}:${att.version}`} className="ai-staged-attachment-pill" title={`${att.fileName} (v${att.version})`}>
                <strong>{att.fileName}</strong>
                <small>v{att.version}{att.totalRows != null ? ` · ${att.totalRows}行` : att.pageCount != null ? ` · ${att.pageCount}页` : ""}</small>
                {att.uncachedFormulaCount ? <em className="ai-staged-warn-dot" title={`含 ${att.uncachedFormulaCount} 个无缓存公式单元格`}>公式!</em> : null}
              </span>
            ))}
          </div>
        </div>
      )}
      {pendingStoppedAskText && (
        <div className="ai-pending-stopped-ask-bar" role="status" aria-live="polite">
          <span className="ai-pending-stopped-ask-text" title={pendingStoppedAskText}>
            原回复结果待核实（已保留原请求号，不会重复扣费）。新问题已暂存：「{pendingStoppedAskText}」
          </span>
          <span className="ai-pending-stopped-ask-actions">
            {props.onSendPendingStoppedAskInNew && (
              <button
                type="button"
                className="ai-pending-stopped-ask-primary"
                disabled={!props.canChat || props.busy || activeSend}
                onClick={props.onSendPendingStoppedAskInNew}
              >
                在新对话发送
              </button>
            )}
            {props.onDismissPendingStoppedAsk && (
              <button
                type="button"
                className="ai-workbench-text"
                onClick={props.onDismissPendingStoppedAsk}
              >
                放弃
              </button>
            )}
          </span>
        </div>
      )}
      {queuedFollowUpText && (
        <div className="ai-queued-followup-bar" role="status" aria-live="polite">
          <span className="ai-queued-followup-text" title={queuedFollowUpText}>
            <strong>已排队</strong>（当前回复完成后自动发送）：{queuedFollowUpText}
          </span>
          <span className="ai-queued-followup-actions">
            {props.onEditQueuedFollowUp && (
              <button type="button" className="ai-workbench-text" onClick={props.onEditQueuedFollowUp}>编辑</button>
            )}
            {props.onCancelQueuedFollowUp && (
              <button type="button" className="ai-workbench-text" onClick={props.onCancelQueuedFollowUp}>撤回</button>
            )}
          </span>
        </div>
      )}
      {imageTray}
      {documentTray}
      {(hasExtra || hasCustomPreset) && <div className="ai-composer-selection">
        {hasCustomPreset && <span className="ai-composer-chip">
          <span>提示词：{presetLabel(settings.promptPreset)}</span>
          <button type="button" aria-label="恢复默认提示词" disabled={!composerEditable} onClick={() => onSettings({ promptPreset: "general" })}><Symbol name="close" /></button>
        </span>}
        {hasExtra && <span className="ai-composer-chip">
          <span>已附加要求</span>
          <button type="button" aria-label="移除本对话附加要求" disabled={!composerEditable} onClick={() => onSettings({ extraInstructions: "" })}><Symbol name="close" /></button>
        </span>}
      </div>}
      {showVisionGuard && (
        <div className="ai-vision-guard-bar" role="status">
          <span>当前模型「{selectedModel.name}」为纯文本配置，直接发图可能报错。</span>
          {fallbackVisionModel && (
            <button type="button" className="ai-vision-switch-btn" disabled={props.busy} onClick={() => props.onModel(fallbackVisionModel.id)}>
              切换至「{fallbackVisionModel.name} · 视觉」
            </button>
          )}
        </div>
      )}
      {props.context && (
        <div className="ai-composer-selection">
          <span className="ai-composer-chip">
            <span>{props.context.moduleLabel}{props.context.period ? ` · ${props.context.period.startDate} 至 ${props.context.period.endDate}` : " · 日期以查询结果为准"}</span>
            <button type="button" aria-label="移除当前页面上下文" onClick={props.onRemoveContext} disabled={props.sending}><Symbol name="close" /></button>
          </span>
        </div>
      )}
    </div>
  ) : undefined;

  const hasDraftText = Boolean(props.draft.trim());
  const textareaElement = (
    <textarea
      ref={input}
      aria-label="输入 AI 问题"
      value={props.draft}
      maxLength={12000}
      rows={1}
      placeholder={props.canChat ? (activeSend ? (props.stopping ? "正在停止当前回复…" : "正在回复中，可先输入下一轮问题（Enter 排入下一轮）…") : shared ? "给 AI 助理发消息…  输入 /技能 调用技能，@ 引用数据" : "向 AI 助理提问，支持拖拽或粘贴图片…") : "登录并获得操作权限后可发送消息"}
      disabled={!props.canChat || Boolean(props.recoveryBlocked)}
      readOnly={Boolean(props.stopping)}
      onChange={e => { props.onDraft(e.target.value); setSkillMenuOpen(false); setMentionDismissed(false); setMentionIndex(0); }}
      onPaste={handlePaste}
      onKeyDown={e => {
        if (activeTrigger) {
          const menu = e.currentTarget.closest(".ai-workbench")?.querySelector(".ai-composer-mentions");
          const hasOptions = Boolean(menu?.querySelector("[role='option']"));
          if (menu && hasOptions) {
            if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); dismissMention(); return; }
            if (e.key === "ArrowDown") { e.preventDefault(); setMentionIndex(i => i + 1); return; }
            if (e.key === "ArrowUp") { e.preventDefault(); setMentionIndex(i => i - 1); return; }
            if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && !e.nativeEvent.isComposing) {
              const option = menu.querySelector<HTMLButtonElement>("[role='option'][aria-selected='true']");
              if (option) { e.preventDefault(); option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })); return; }
            }
          } else if (menu && e.key === "Escape") {
            e.preventDefault(); e.stopPropagation(); dismissMention(); return;
          }
        }
        if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && !e.repeat) {
          e.preventDefault();
          if (activeSend) {
            const nextText = props.draft.trim();
            if (canQueueNextTurn && nextText) props.onQueueFollowUp?.(nextText);
          } else if (canSend) {
            props.onSend();
          }
        }
      }}
    />
  );

  const attachInputs = props.onAddImages ? (
    <>
      <input
        ref={imageInputRef}
        type="file"
        accept="image/png,image/jpeg,image/webp"
        multiple
        hidden
        onChange={event => {
          const picked = Array.from(event.target.files ?? []);
          event.target.value = "";
          if (picked.length) props.onAddImages?.(picked);
        }}
      />
      <input
        ref={fileInputRef}
        type="file"
        accept=".pdf,.docx,.xlsx,.csv,.tsv,.txt,.md,.markdown,.json,.yaml,.yml,.log,image/png,image/jpeg,image/webp"
        multiple
        hidden
        onChange={event => {
          const picked = Array.from(event.target.files ?? []);
          event.target.value = "";
          if (!picked.length) return;
          routeIncomingFiles(picked);
        }}
      />
    </>
  ) : null;

  const compactImageButton = props.onAddImages ? (
    <button
      type="button"
      className="ai-composer-add-btn"
      aria-label="添加图片"
      title={`添加图片（最多 ${CHAT_IMAGE_MAX_COUNT} 张，支持拖拽或粘贴）`}
      disabled={!canAttach || images.length >= CHAT_IMAGE_MAX_COUNT}
      onClick={() => imageInputRef.current?.click()}
    >
      <Icon name="image" />
    </button>
  ) : null;

  const activeSendActions = activeSend && hasDraftText && (props.onQueueFollowUp || props.onStopAndAsk) ? (
    <span className="ai-queued-send-actions">
      {props.onQueueFollowUp && (
        <button
          type="button"
          className="ai-composer-queue-btn"
          title={props.stopping ? "正在停止当前回复，暂不可排入下一轮" : "等当前回复正常完成后自动发送此问题（Enter）"}
          disabled={!canQueueNextTurn}
          onClick={() => props.onQueueFollowUp?.(props.draft.trim())}
        >
          排入下一轮
        </button>
      )}
      {props.onStopAndAsk && (
        <button
          type="button"
          className="ai-composer-queue-btn is-stop-ask"
          title="立即停止当前回复；确认停止后自动发送新问题，若结果待核实则安全暂存供一键新开对话发送"
          disabled={!canQueueNextTurn}
          onClick={() => props.onStopAndAsk?.(props.draft.trim())}
        >
          停下改问
        </button>
      )}
    </span>
  ) : null;

  const sendButton = (
    <button
      type="button"
      className={`ai-workbench-send${activeSend ? " is-stop" : ""}`}
      aria-label={activeSend ? (props.stopping ? "正在停止…" : "停止生成") : "发送消息"}
      title={activeSend ? (props.stopping ? "正在保存停止请求…" : "停止生成") : "发送消息（Enter）"}
      disabled={activeSend ? Boolean(props.stopping) : !canSend}
      onClick={activeSend ? props.onStop : props.onSend}
    >
      <Symbol name={activeSend ? "stop" : "arrow"} />
    </button>
  );

  const starterChips = shared && isBlank ? (
    <div className="ai-starter-chips" aria-label="快捷提问">
      {CHAT_STARTER_CHIPS.map(chip => (
        <button
          key={chip.label}
          type="button"
          className="ai-starter-chip"
          disabled={!props.canChat || props.busy}
          onClick={() => suggest(chip.prompt)}
        >
          <Icon name={chip.icon} />
          <span>{chip.label}</span>
        </button>
      ))}
      {customChips.map(chip => (
        <button
          key={chip.id}
          type="button"
          className="ai-starter-chip is-custom"
          disabled={!props.canChat || props.busy}
          onClick={() => suggest(chip.prompt)}
          title={chip.prompt}
        >
          <Icon name="spark" />
          <span>{chip.label}</span>
        </button>
      ))}
      <button
        type="button"
        className="ai-starter-chip ai-custom-chip-btn"
        onClick={() => setChipModalOpen(true)}
        title="配置你的个人常用快捷指令"
      >
        <span>+ 自定义快捷指令</span>
      </button>
    </div>
  ) : undefined;

  const handleAssistantTextSelection = useCallback((messageId: string, eventTarget: EventTarget | null) => {
    if (typeof window === "undefined" || typeof document === "undefined") return;
    if (eventTarget instanceof Element && eventTarget.closest(".ai-selection-action-bar")) return;
    const sel = window.getSelection?.();
    if (!sel || sel.isCollapsed || !sel.anchorNode || !sel.focusNode) {
      setFloatingSelection((cur) => (cur?.sourceMessageId === messageId ? null : cur));
      return;
    }
    const anchorEl = sel.anchorNode instanceof Element ? sel.anchorNode : sel.anchorNode.parentElement;
    const focusEl = sel.focusNode instanceof Element ? sel.focusNode : sel.focusNode.parentElement;
    if (anchorEl?.closest("input, textarea") || focusEl?.closest("input, textarea")) {
      setFloatingSelection(null);
      return;
    }
    const container = (eventTarget instanceof Element ? eventTarget.closest(".ai-assistant-selectable-body") : null);
    if (!container || !container.contains(sel.anchorNode) || !container.contains(sel.focusNode)) {
      setFloatingSelection((cur) => (cur?.sourceMessageId === messageId ? null : cur));
      return;
    }
    const rawText = sel.toString();
    const trimmed = rawText.trim();
    if (trimmed.length >= 4) {
      let kind: "paragraph" | "table_row" = "paragraph";
      let rowHeaders: string[] | undefined;
      let rowCells: string[] | undefined;
      const anchorTr = anchorEl?.closest("tbody tr");
      const focusTr = focusEl?.closest("tbody tr");
      const table = anchorTr?.closest("table");
      if (anchorTr && anchorTr === focusTr && table) {
        kind = "table_row";
        rowHeaders = Array.from(table.querySelectorAll("thead th")).map((th) => (th.textContent || "").trim()).filter(Boolean).slice(0, 12);
        rowCells = Array.from(anchorTr.querySelectorAll("td")).map((td) => (td.textContent || "").trim()).slice(0, 12);
      }
      const quote = extractSelectionQuoteFromText(trimmed, messageId, { kind, rowHeaders, rowCells });
      setFloatingSelection(quote);
      return;
    }
    setFloatingSelection((cur) => (cur?.sourceMessageId === messageId ? null : cur));
  }, []);

  const submitFeedbackModal = async () => {
    if (!feedbackModal || !props.onSubmitSentenceFeedback || feedbackModal.submitting) return;
    const sentence = feedbackModal.selectedSentence.trim();
    if (!sentence) {
      setFeedbackModal((cur) => (cur ? { ...cur, error: "请先保留或填写需要纠偏的问题句。" } : null));
      return;
    }
    const scopeState = isScopeOptionDisabled(feedbackModal.effectScope, {
      ephemeralMode: Boolean(props.ephemeralMode),
      hasBoundProject: Boolean(props.activeProjectScope && !props.ephemeralMode),
    });
    if (scopeState.disabled) {
      setFeedbackModal((cur) => (cur ? { ...cur, error: scopeState.reason || "当前生效范围不可用。" } : null));
      return;
    }
    setFeedbackModal((cur) => (cur ? { ...cur, submitting: true, error: "" } : null));
    try {
      const res = await props.onSubmitSentenceFeedback({
        messageId: feedbackModal.messageId,
        selectedSentence: sentence.slice(0, 600),
        errorReason: feedbackModal.errorReason,
        effectScope: feedbackModal.effectScope,
        correctionNote: feedbackModal.correctionNote.trim() || undefined,
      });
      if (!res.ok) {
        setFeedbackModal((cur) => (cur ? { ...cur, submitting: false, error: res.error || "提交纠偏失败，请检查权限或口径保护规则。" } : null));
        return;
      }
      setFeedbackModal(null);
      setFloatingSelection(null);
    } catch (reason) {
      setFeedbackModal((cur) => (cur ? { ...cur, submitting: false, error: reason instanceof Error ? reason.message : "提交纠偏失败" } : null));
    }
  };

  const handleWithdrawFeedback = async (feedbackId: string, messageId?: string) => {
    if (!props.onWithdrawSentenceFeedback || withdrawingFbId) return;
    setWithdrawingFbId(feedbackId);
    try {
      await props.onWithdrawSentenceFeedback(feedbackId, messageId);
    } finally {
      setWithdrawingFbId("");
    }
  };

  const allConversationFeedbacks = props.sentenceFeedbacks ?? [];
  const feedbackByMessageId = useMemo(() => {
    const byMsgAndId = new Map<string, Map<string, AiSentenceFeedbackItem>>();
    for (const msg of visible) {
      const embedded = msg.execution?.sentenceFeedbacks;
      if (!embedded?.length) continue;
      const bucket = byMsgAndId.get(msg.id) ?? new Map<string, AiSentenceFeedbackItem>();
      for (const fb of embedded) bucket.set(fb.id, fb);
      byMsgAndId.set(msg.id, bucket);
    }
    // Live conversation feedback list overrides embedded snapshot entries with matching IDs.
    for (const fb of allConversationFeedbacks) {
      const bucket = byMsgAndId.get(fb.messageId) ?? new Map<string, AiSentenceFeedbackItem>();
      bucket.set(fb.id, fb);
      byMsgAndId.set(fb.messageId, bucket);
    }
    const map = new Map<string, AiSentenceFeedbackItem[]>();
    for (const [msgId, bucket] of byMsgAndId.entries()) {
      map.set(msgId, Array.from(bucket.values()));
    }
    return map;
  }, [allConversationFeedbacks, visible]);

  const feedbackText = props.error || props.notice || localNotice;
  const feedbackIsError = Boolean(props.error);

  return <article ref={workbenchRef} className={`ai-workbench ${props.compact ? "ai-workbench-compact" : ""} ${shared ? "ai-conversation-controller" : ""}`} aria-label="AI 对话工作台">
    {!shared && <header className="ai-workbench-top"><div><button type="button" className="ai-workbench-icon ai-workbench-history-toggle" aria-label="显示或收起对话记录" aria-expanded={props.compact || narrow ? historyOpen : !historyCollapsed} onClick={() => { if (props.compact || narrow) setHistoryOpen(!historyOpen); else setHistoryCollapsed(!historyCollapsed); }}><Symbol name="panel" /></button><span className="ai-workbench-brand"><Symbol name="spark" /></span><strong>AI 助理</strong><span className="ai-workbench-subtitle">{props.currentTitle || "新对话"}</span></div><div>{props.onToggleEphemeral && <button type="button" className={`ai-ephemeral-toggle${props.ephemeralMode ? " is-on" : ""}`} aria-pressed={Boolean(props.ephemeralMode)} disabled={props.busy || activeSend} onClick={props.onToggleEphemeral}>{props.ephemeralMode ? "临时对话 · 已开启" : "临时对话"}</button>}{!props.compact && <div className="ai-workbench-top-model"><SearchableSelect value={props.selectedModelId} onChange={props.onModel} ariaLabel="本对话模型" searchPlaceholder="搜索对话模型" disabled={props.busy || props.recoveryBlocked || !props.models.length} options={props.models.map(model => ({ value: model.id, label: `${model.name}${model.isDefault ? " · 默认" : ""}` }))} /></div>}<button type="button" className="ai-workbench-text" disabled={props.loading || activeSend} onClick={props.onRefresh}><Symbol name="refresh" />{props.loading ? "刷新中" : "刷新"}</button><button type="button" className="ai-workbench-text" aria-expanded={detailsOpen} onClick={() => setDetailsOpen(!detailsOpen)}><Symbol name="panel" />对话详情</button></div></header>}
    <div className="ai-workbench-layout">
      <aside className={`ai-workbench-history ${historyOpen ? "is-open" : ""} ${historyCollapsed ? "is-collapsed" : ""}`} aria-label="个人会话">
        <div className="ai-workbench-new-row">
          <button type="button" className="ai-workbench-new" onClick={newChat} disabled={props.busy}><Symbol name="plus" />新建对话</button>
          {props.onToggleEphemeral && (
            <button type="button" className={`ai-ephemeral-toggle is-compact${props.ephemeralMode ? " is-on" : ""}`} aria-pressed={Boolean(props.ephemeralMode)} disabled={props.busy || activeSend} title="临时对话（24小时自动清理）" onClick={props.onToggleEphemeral}>
              临时
            </button>
          )}
        </div>
        <div className="ai-workbench-history-title"><span>历史对话</span><small>{props.conversations.length} / {props.conversationTotal}</small></div>
        <label className="ai-workbench-search"><Symbol name="search" /><input aria-label="搜索历史对话" placeholder="搜索历史对话" value={query} onChange={e => setQuery(e.target.value)} /></label>
        <div className="ai-workbench-history-list">{props.conversations.filter(c => c.title.toLowerCase().includes(query.toLowerCase())).map(c => <div key={c.id} className={`ai-workbench-history-row ${c.id === props.activeConversationId ? "is-selected" : ""}`}><button type="button" disabled={props.busy} onClick={() => { props.onOpen(c.id); setHistoryOpen(false); }}><Symbol name="chat" /><span><strong>{c.ephemeral && <em className="ai-history-ephemeral-tag">临时</em>}{c.title}</strong><small>{date(c.updatedAt)}</small></span></button>{props.canChat && <button type="button" className="ai-workbench-delete" title={c.ephemeral ? "立即销毁此临时对话" : "删除对话"} aria-label={`${c.ephemeral ? "立即销毁临时对话" : "删除对话"} ${c.title}`} disabled={props.busy} onClick={() => props.onDelete(c.id)}><Symbol name="close" /></button>}</div>)}
          {!props.conversations.length && <p>发送第一条消息后，会自动保存到这里。</p>}{query && !props.conversations.some(c => c.title.toLowerCase().includes(query.toLowerCase())) && <p>已加载记录中没有匹配结果。</p>}
        </div>{props.hasMoreConversations && <button type="button" className="ai-workbench-text" disabled={props.loadingMoreConversations || props.busy} onClick={props.onMore}>{props.loadingMoreConversations ? "加载中…" : "加载更多对话"}</button>}
        <div className="ai-workbench-history-foot">个人会话 · 按账号权限查询</div>
      </aside>
      <section
        className={`ai-workbench-conversation${dragActive ? " is-drag-over" : ""}${shared && isBlank ? " is-empty-centered" : ""}`}
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        {dragActive && (
          <div className="ai-drop-overlay" role="status" aria-live="polite">
            <div className="ai-drop-overlay-card">
              <Symbol name="image" />
              <strong>松开鼠标即可添加图片或文档</strong>
              <span>图片支持 PNG/JPG/WebP（最多 {CHAT_IMAGE_MAX_COUNT} 张）；文档直读支持 PDF/DOCX/XLSX/CSV/MD/TXT（≤ 2 MiB，最多 {CHAT_DOCUMENT_MAX_COUNT} 份）</span>
            </div>
          </div>
        )}
        {findOpen && (
          <div className="ai-find-bar" role="search" aria-label="对话内查找">
            <Symbol name="search" />
            <input
              ref={findInputRef}
              value={findQuery}
              placeholder="在当前对话内查找关键词（Enter 下一条，Esc 关闭）…"
              onChange={e => setFindQuery(e.target.value)}
              onKeyDown={e => {
                if (e.key === "Enter" && findHitIds.length) {
                  e.preventDefault();
                  setFindCursor(c => e.shiftKey ? (c - 1 + findHitIds.length) % findHitIds.length : (c + 1) % findHitIds.length);
                } else if (e.key === "Escape") {
                  e.preventDefault();
                  setFindOpen(false);
                }
              }}
            />
            <span className="ai-find-count">
              {normalizedFind ? (findHitIds.length ? `${(findCursor % findHitIds.length) + 1} / ${findHitIds.length}` : "0 匹配") : ""}
            </span>
            <button type="button" className="ai-workbench-text" disabled={!findHitIds.length} onClick={() => setFindCursor(c => (c - 1 + findHitIds.length) % findHitIds.length)}>上一条</button>
            <button type="button" className="ai-workbench-text" disabled={!findHitIds.length} onClick={() => setFindCursor(c => (c + 1) % findHitIds.length)}>下一条</button>
            <button type="button" className="ai-workbench-icon" aria-label="关闭查找" onClick={() => setFindOpen(false)}><Symbol name="close" /></button>
          </div>
        )}
        {props.compact && <div className="ai-workbench-conversation-title"><h3>{props.currentTitle || "新对话"}</h3></div>}
        {largeFileGuide && (
          <div className="ai-large-file-guide" role="status">
            <span>
              文件「{largeFileGuide.fileName}」（{formatAttachmentSize(largeFileGuide.sizeBytes)}）超过对话 2 MiB 直读上限或需要 Python 全量计算。可一键携带原件切换至支持 ≤ 20 MiB 文件的 Codex 智能体工作区。
            </span>
            <span className="ai-large-file-guide-actions">
              {(props.onSwitchToAgentLargeFile || props.onStructuredHandoff) && (
                <button
                  type="button"
                  className="ai-vision-switch-btn"
                  onClick={() => {
                    const { fileName, files } = largeFileGuide;
                    setLargeFileGuide(null);
                    if (props.onStructuredHandoff) {
                      openHandoffModal("agent", { initialGoal: `深度分析大文件「${fileName}」`, extraFiles: files });
                    } else {
                      props.onSwitchToAgentLargeFile?.(fileName, files);
                    }
                  }}
                >
                  带原件转入 Codex 工作区（≤ 20 MiB）
                </button>
              )}
              <button type="button" className="ai-workbench-text" onClick={() => setLargeFileGuide(null)}>知道了</button>
            </span>
          </div>
        )}
        {feedbackText && <div className={`ai-workbench-feedback ${feedbackIsError ? "is-error" : ""}`} role={feedbackIsError ? "alert" : "status"}>{feedbackText}</div>}
        <div className="ai-workbench-scroll" ref={scroll} onScroll={() => { const element = scroll.current; if (element) pinned.current = element.scrollHeight - element.scrollTop - element.clientHeight < 80; if (floatingSelection) setFloatingSelection(null); }}>
          <div className="ai-workbench-messages">
            {props.hasOlderMessages && <button type="button" className="ai-workbench-older" disabled={props.loadingOlderMessages || props.sending} onClick={() => { pinned.current = false; props.onOlder(); }}>{props.loadingOlderMessages ? "加载中…" : "加载更早消息"}</button>}
            {isBlank && (shared ? (
              <div className="ai-workbench-empty ai-empty-hero">
                <span className="ai-workbench-brand"><Symbol name="spark" /></span>
                <h3>{greetingText()}</h3>
                <p>直接提问系统经营数据、拖入商品或报表截图识别分析。</p>
              </div>
            ) : (
              <div className="ai-workbench-empty">
                <span className="ai-workbench-brand"><Symbol name="spark" /></span>
                <h3>{greetingText()}</h3>
                <p>直接提问系统经营数据、拖入商品或报表截图识别分析。</p>
                <div>
                  {CHAT_STARTER_CHIPS.slice(0, 3).map(chip => (
                    <button key={chip.label} type="button" disabled={!props.canChat || props.busy} onClick={() => suggest(chip.prompt)}>
                      <Icon name={chip.icon} />
                      <strong>{chip.label}</strong>
                      <span>{chip.prompt}</span>
                    </button>
                  ))}
                </div>
              </div>
            ))}
            {visible.map((message, messageIdx) => {
              const attachments = message.execution?.attachments ?? [];
              const hasExec = Boolean(message.execution?.durationMs || message.execution?.providerCalls);
              const durationSec = ((message.execution?.durationMs ?? 0) / 1000).toFixed(1);
              const pairedUserPrompt = message.role === "assistant"
                ? visible.slice(0, messageIdx).reverse().find(item => item.role === "user")?.content ?? ""
                : "";
              const isSearchHit = findHitIds.includes(message.id);
              const isSearchActive = activeFindId === message.id;
              const isEditingThis = editingMsgId === message.id;
              const isSupersededByLaterMessage = messageIdx < visible.length - 1
                || visible.slice(messageIdx + 1).some(item => item.role === "user" || item.messageKind === "context_reset");
              return <div key={message.id} data-message-id={message.id} className={`ai-workbench-message ai-workbench-${message.role} ${message.messageKind === "context_reset" ? "ai-workbench-reset" : ""}${isSearchHit ? " is-search-hit" : ""}${isSearchActive ? " is-search-active" : ""}`}>
                {message.role === "assistant" && <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Symbol name="spark" /></span><strong>{message.messageKind === "context_reset" ? "上下文摘要断点" : "AI 助理"}</strong></div>}
                <div className="ai-workbench-message-content">
                  {message.role === "user" && attachments.length > 0 && (
                    <div className="ai-message-attachments" aria-label="附带附件">
                      {attachments.map((file, idx) => (
                        <span key={`${file.sha256}-${idx}`} className="ai-message-attachment-pill">
                          {file.kind === "document" ? <Icon name="doc" /> : <Symbol name="image" />}
                          <span>{file.name}</span>
                          <small>{file.summary ? `${file.summary} · ` : ""}{formatAttachmentSize(file.sizeBytes)}</small>
                        </span>
                      ))}
                    </div>
                  )}
                  {message.role === "assistant" && (
                    <>
                      <ToolStepsTimeline steps={message.execution?.toolSteps} progressNotes={message.execution?.progressNotes} />
                      <DataFreshnessPreflightNote preflight={message.execution?.dataFreshnessPreflight} />
                    </>
                  )}
                  {isEditingThis ? (
                    <div className="ai-message-edit-box">
                      <textarea
                        rows={3}
                        maxLength={12000}
                        value={editingMsgDraft}
                        onChange={e => setEditingMsgDraft(e.target.value)}
                      />
                      <div className="ai-message-edit-actions">
                        <button type="button" className="ai-workbench-text" onClick={() => setEditingMsgId("")}>取消</button>
                        <button
                          type="button"
                          className="ai-vision-switch-btn"
                          disabled={!editingMsgDraft.trim() || props.busy || activeSend}
                          onClick={() => {
                            const nextText = editingMsgDraft.trim();
                            setEditingMsgId("");
                            props.onEditAndResend?.(message.id, nextText);
                          }}
                        >
                          保存并生成新版本
                        </button>
                      </div>
                    </div>
                  ) : (
                    message.role === "assistant" ? (
                      <div
                        className="ai-assistant-selectable-body"
                        onMouseUp={(e) => handleAssistantTextSelection(message.id, e.target)}
                        onKeyUp={(e) => handleAssistantTextSelection(message.id, e.target)}
                      >
                        <AiMarkdown content={message.content} analysis={message.contentTruncated ? { ...chatAnalysis, truncated: true } : chatAnalysis} onOpenTableCanvas={openCanvas} onSelectEvidence={(evidenceId) => openEvidence(message.id, evidenceId)} />
                        {floatingSelection && floatingSelection.sourceMessageId === message.id && (
                          <div
                            className="ai-selection-action-bar"
                            role="toolbar"
                            aria-label="选段快捷操作"
                            onMouseDown={(e) => e.preventDefault()}
                            onPointerDown={(e) => e.stopPropagation()}
                            onMouseUp={(e) => e.stopPropagation()}
                            onKeyUp={(e) => e.stopPropagation()}
                          >
                            <span className="ai-selection-action-preview">已选：{floatingSelection.kind === "table_row" ? "表格行 · " : ""}{floatingSelection.text.slice(0, 26)}{floatingSelection.text.length > 26 ? "…" : ""}</span>
                            <button
                              type="button"
                              className="ai-selection-action-btn"
                              onClick={() => {
                                props.onSelectionQuote?.(floatingSelection);
                                setFloatingSelection(null);
                                input.current?.focus();
                              }}
                            >
                              定向追问
                            </button>
                            {props.onRewriteMessage && props.canChat && !activeSend && !props.busy && !props.recoveryBlocked && (
                              <button
                                type="button"
                                className="ai-selection-action-btn"
                                onClick={() => {
                                  props.onRewriteMessage?.({
                                    sourceMessageId: message.id,
                                    mode: "concise",
                                    selectedText: floatingSelection.text,
                                    replaceAsVersion: false,
                                  });
                                  setFloatingSelection(null);
                                }}
                              >
                                精简此段
                              </button>
                            )}
                            {props.onSubmitSentenceFeedback && props.canChat && (
                              <button
                                type="button"
                                className="ai-selection-action-btn is-warn"
                                onClick={() => {
                                  setFeedbackModal({
                                    messageId: message.id,
                                    selectedSentence: floatingSelection.text,
                                    errorReason: "wrong_number",
                                    effectScope: "this_turn",
                                    correctionNote: "",
                                  });
                                  setFloatingSelection(null);
                                }}
                              >
                                句级纠偏
                              </button>
                            )}
                            <button type="button" className="ai-workbench-icon" aria-label="关闭选段操作条" onClick={() => setFloatingSelection(null)}>×</button>
                          </div>
                        )}
                      </div>
                    ) : <p>{message.content}</p>
                  )}
                  {message.role === "assistant" && (() => {
                    const rvBadge = resolveReportVerificationBadge(message.execution?.reportVerification);
                    if (!message.execution?.rewriteMeta && !rvBadge) return null;
                    return (
                      <div className="ai-b3-meta-badges">
                        {message.execution?.rewriteMeta && (
                          <span className="ai-b3-badge is-rewrite" title="仅调整表达，零重查库、零外部写触发">
                            轻量重写 · {REWRITE_MODE_OPTIONS.find((x) => x.mode === message.execution?.rewriteMeta?.mode)?.label ?? message.execution.rewriteMeta.mode}（0 工具调用）
                          </span>
                        )}
                        {rvBadge && (
                          <span
                            className={`ai-b3-badge${rvBadge.warn ? " is-warn" : (rvBadge.subagentRan ? " is-verified" : " is-neutral")}`}
                            title={rvBadge.title}
                          >
                            {rvBadge.label}
                          </span>
                        )}
                      </div>
                    );
                  })()}
                  {message.role === "assistant" && (feedbackByMessageId.get(message.id)?.length ?? 0) > 0 && (
                    <div className="ai-msg-feedback-chips" aria-label="已记录句级纠偏">
                      {feedbackByMessageId.get(message.id)!.map((fb) => (
                        <div key={fb.id} className={`ai-msg-feedback-chip${fb.status === "withdrawn" ? " is-withdrawn" : ""}`}>
                          <span className="ai-msg-feedback-tag">
                            {SENTENCE_ERROR_REASON_OPTIONS.find((x) => x.code === fb.errorReason)?.label ?? fb.errorReason}
                            {" · "}
                            {SENTENCE_EFFECT_SCOPE_OPTIONS.find((x) => x.code === fb.effectScope)?.label ?? fb.effectScope}
                          </span>
                          <span className="ai-msg-feedback-text" title={fb.selectedSentence}>{fb.selectedSentence.slice(0, 32)}{fb.selectedSentence.length > 32 ? "…" : ""}</span>
                          {fb.status === "withdrawn" ? (
                            <em className="ai-msg-feedback-status">已撤回</em>
                          ) : props.onWithdrawSentenceFeedback ? (
                            <button
                              type="button"
                              className="ai-workbench-text"
                              disabled={withdrawingFbId === fb.id}
                              onClick={() => void handleWithdrawFeedback(fb.id, message.id)}
                            >
                              {withdrawingFbId === fb.id ? "撤回中…" : "撤回"}
                            </button>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  )}
                  {message.contentTruncated && <small role="status">历史消息较长。<button type="button" className="ai-workbench-text" onClick={() => props.onExpand(message.id)}>展开完整回复</button></small>}
                  {message.role === "assistant" && message.execution?.incompleteConclusion === true && (
                    <p className="ai-workbench-incomplete-conclusion" role="status">查询轮次已达上限，以上为阶段进展，尚未生成最终结论。</p>
                  )}
                  {props.renderArtifacts(message.id, openCanvas)}
                  {message.role === "assistant" && message.execution?.clarification && (
                    <AiChatClarificationCard
                      messageId={message.id}
                      clarification={message.execution.clarification}
                      resolved={isSupersededByLaterMessage || Boolean(submittedClarifyIds[message.id])}
                      dismissed={Boolean(dismissedClarifyIds[message.id])}
                      disabled={!props.canChat || Boolean(props.recoveryBlocked) || activeSend || props.busy || Boolean(props.contextError && props.context)}
                      onDismiss={id => setDismissedClarifyIds(cur => ({ ...cur, [id]: true }))}
                      onConfirm={(id, answerText) => {
                        const accepted = props.onSelectClarification ? props.onSelectClarification(id, answerText) : false;
                        if (accepted !== false) {
                          setSubmittedClarifyIds(cur => ({ ...cur, [id]: true }));
                        }
                      }}
                    />
                  )}
                  <div className="ai-workbench-message-actions">
                    <ExecutionPopover value={message.execution} open={openExecId === message.id} below={openExecBelow} maxHeight={openExecMaxHeight} />
                    {message.versionGroup && message.versionGroup.totalVersions > 1 && props.onSwitchVersion && (() => {
                      const vg = message.versionGroup;
                      const zeroIdx = resolveVersionGroupZeroIndex(vg);
                      const prevIdx = zeroIdx - 1;
                      const nextIdx = zeroIdx + 1;
                      const currentVer = vg.versions[zeroIdx];
                      return (
                        <span className="ai-version-switcher" aria-label="切换回答版本">
                          <button
                            type="button"
                            className="ai-version-btn"
                            aria-label="上一版本"
                            disabled={prevIdx < 0 || props.busy || activeSend || props.recoveryBlocked}
                            onClick={() => { if (vg.versions[prevIdx]) props.onSwitchVersion?.(vg.versions[prevIdx]!.messageId); }}
                          >
                            ‹
                          </button>
                          <span className="ai-version-label" title="后续追问将绑定当前所看版本">
                            {zeroIdx + 1}/{vg.totalVersions}{currentVer?.versionLabel ? ` · ${currentVer.versionLabel}` : ""}
                          </span>
                          <button
                            type="button"
                            className="ai-version-btn"
                            aria-label="下一版本"
                            disabled={nextIdx >= vg.versions.length || props.busy || activeSend || props.recoveryBlocked}
                            onClick={() => { if (vg.versions[nextIdx]) props.onSwitchVersion?.(vg.versions[nextIdx]!.messageId); }}
                          >
                            ›
                          </button>
                        </span>
                      );
                    })()}
                    {message.role === "user" && props.canChat && message.messageKind === "message" && props.onEditAndResend && !activeSend && !props.busy && !props.recoveryBlocked && (
                      <button type="button" className="ai-workbench-text" onClick={() => { setEditingMsgId(message.id); setEditingMsgDraft(message.content); }}><span>编辑重发</span></button>
                    )}
                    {message.role === "assistant" && props.canChat && message.messageKind === "message" && props.onRegenerateMessage && !activeSend && !props.busy && !props.recoveryBlocked && (
                      <button type="button" className="ai-workbench-text" title="保留原版本并生成新候选版本" onClick={() => props.onRegenerateMessage?.(message.id)}><span>重新回答</span></button>
                    )}
                    {message.role === "assistant" && props.canChat && message.messageKind === "message" && props.onRewriteMessage && !activeSend && !props.busy && !props.recoveryBlocked && (
                      <span className="ai-rewrite-menu-wrap">
                        <button
                          type="button"
                          className={`ai-workbench-text${rewriteMenuMsgId === message.id ? " is-active" : ""}`}
                          aria-expanded={rewriteMenuMsgId === message.id}
                          onClick={() => setRewriteMenuMsgId((cur) => (cur === message.id ? "" : message.id))}
                        >
                          <span>重写 ▾</span>
                        </button>
                        {rewriteMenuMsgId === message.id && (
                          <div className="ai-rewrite-popover" role="menu" aria-label="四档轻量重写">
                            <small className="ai-rewrite-hint">仅调整表达并复用已核实数据，不重查库、不触发外部动作</small>
                            {REWRITE_MODE_OPTIONS.map((opt) => (
                              <button
                                key={opt.mode}
                                type="button"
                                role="menuitem"
                                className="ai-rewrite-item"
                                onClick={() => {
                                  setRewriteMenuMsgId("");
                                  props.onRewriteMessage?.({
                                    sourceMessageId: message.id,
                                    mode: opt.mode,
                                    replaceAsVersion: true,
                                  });
                                }}
                              >
                                <strong>{opt.label}</strong>
                                <span>{opt.hint}</span>
                              </button>
                            ))}
                          </div>
                        )}
                      </span>
                    )}
                    {message.role === "assistant" && props.canChat && message.messageKind === "message" && props.onSubmitSentenceFeedback && (
                      <button
                        type="button"
                        className="ai-workbench-text"
                        title="选中问题句并记录错因（可限定生效范围与撤回）"
                        onClick={() => {
                          const defaultSentence = message.content.replace(/\s+/g, " ").trim().slice(0, 120);
                          setFeedbackModal({
                            messageId: message.id,
                            selectedSentence: defaultSentence,
                            errorReason: "wrong_number",
                            effectScope: "this_turn",
                            correctionNote: "",
                          });
                        }}
                      >
                        <span>纠偏反馈</span>
                      </button>
                    )}
                    {props.canChat && message.messageKind === "message" && props.onRewind && !activeSend && !props.busy && messageIdx < visible.length - 1 && (
                      <button type="button" className="ai-workbench-text" onClick={() => { if (window.confirm("回退到此处将隐藏该消息之后的回复（历史计费与审计账本保留），确认继续？")) props.onRewind?.(message.id); }}><span>回退至此</span></button>
                    )}
                    {props.canChat && !props.ephemeralMode && message.messageKind === "message" && props.onFork && !activeSend && !props.busy && (
                      <button type="button" className="ai-workbench-text" onClick={() => props.onFork?.(message.id)}><span>分叉新对话</span></button>
                    )}
                    {message.role === "assistant" && <button type="button" className="ai-workbench-text" onClick={() => void copy(message)}><Icon name={copied === message.id ? "check" : "copy"} /><span>{copied === message.id ? "已复制" : "复制"}</span></button>}
                    {message.role === "assistant" && (() => {
                      const evCount = message.execution?.evidenceItems?.length ?? 0;
                      const succeededTools = (message.execution?.toolSteps ?? []).filter((s) => s.status === "succeeded" || s.ok).length;
                      if (!evCount && !succeededTools) return null;
                      return (
                        <button
                          type="button"
                          className="ai-workbench-text ai-evidence-action-btn"
                          title="打开原始依据核对侧栏（实时二次验权）"
                          onClick={() => openEvidence(message.id, message.execution?.evidenceItems?.[0]?.evidenceId || "#E1")}
                        >
                          <span>原始依据{evCount > 0 ? ` (${evCount})` : ""}</span>
                        </button>
                      );
                    })()}
                    {message.role === "assistant" && message.content.length >= 120 && <button type="button" className="ai-workbench-text" onClick={() => openCanvas({ kind: "report", title: props.currentTitle || "AI 分析报告", content: message.content, createdAt: message.createdAt })}><Icon name="panel-right" /><span>右侧展开</span></button>}
                    {message.role === "assistant" && message.messageKind === "message" && (props.onStructuredHandoff || props.hasHandoffTarget) && (
                      <>
                        <button type="button" className="ai-workbench-text" title="预览并微调结构化交接，转入深度研究" onClick={() => openHandoffModal("research")}><span>转深度研究</span></button>
                        <button type="button" className="ai-workbench-text" title="预览并微调结构化交接，转入复杂任务智能体" onClick={() => openHandoffModal("agent")}><span>转复杂任务处理</span></button>
                        <button type="button" className="ai-workbench-text" title="预览并微调结构化交接，整理到右侧画布" onClick={() => openHandoffModal("canvas")}><span>整理到右侧画布</span></button>
                      </>
                    )}
                    {props.canChat && !props.ephemeralMode && props.onSaveMemory && message.messageKind === "message" && <button type="button" className="ai-workbench-text" onClick={() => setMemoryDialog({ kind: "preference", key: (props.currentTitle || "表达偏好").slice(0, 40), content: renderAnalysisFencesToReadableMarkdown(message.content).replace(/\s+/g, " ").trim().slice(0, 240) })}><Icon name="bookmark" /><span>记住这条</span></button>}
                    {message.role === "assistant" && message.messageKind === "message" && nav.canManage && nav.openView && pairedUserPrompt.trim() && (
                      <button
                        type="button"
                        className="ai-workbench-text"
                        title="将本条分析指令设为钉钉定时推送"
                        onClick={() => {
                          saveSchedulePrefillDraft({
                            name: (props.currentTitle || "AI 定时分析推送").slice(0, 80),
                            prompt: pairedUserPrompt.trim().slice(0, 4000),
                            createdAt: new Date().toISOString(),
                          });
                          nav.openView?.("scheduled");
                        }}
                      >
                        <span>设为定时推送</span>
                      </button>
                    )}
                    {message.role === "assistant" && hasExec && <button type="button" className="ai-workbench-text" data-exec-toggle={message.id} aria-expanded={openExecId === message.id} title="查看本轮执行与用量" onClick={event => {
                      if (openExecId === message.id) {
                        setOpenExecId("");
                        setOpenExecMaxHeight(undefined);
                        return;
                      }
                      const rect = event.currentTarget.getBoundingClientRect();
                      const containerRect = scroll.current ? scroll.current.getBoundingClientRect() : null;
                      const containerTop = containerRect ? Math.max(0, containerRect.top) : 0;
                      const containerBottom = containerRect ? Math.min(window.innerHeight, containerRect.bottom) : window.innerHeight;
                      const spaceAbove = rect.top - containerTop;
                      const spaceBelow = containerBottom - rect.bottom;
                      const below = computeExecPopoverBelow(spaceAbove, spaceBelow);
                      setOpenExecBelow(below);
                      setOpenExecMaxHeight(computeExecPopoverMaxHeight(below ? spaceBelow : spaceAbove));
                      setOpenExecId(message.id);
                    }}><Icon name="info" /><span>{durationSec}s</span></button>}
                    <time dateTime={message.createdAt}>{date(message.createdAt)}</time>
                  </div>
                </div>
              </div>;
            })}
            {props.liveAnswer && <>{showPendingPrompt && <div className="ai-workbench-message ai-workbench-user"><div className="ai-workbench-message-content">
              {!!props.liveAnswer.images?.length && <div className="ai-message-image-grid">
                {props.liveAnswer.images.map((img, idx) => <button key={`${img.name}-${idx}`} type="button" className="ai-message-image-card" onClick={() => setPreviewImage({ name: img.name, url: img.previewUrl })}><img src={img.previewUrl} alt={img.name} /><span>{img.name}</span></button>)}
              </div>}
              <p>{props.liveAnswer.prompt}</p></div></div>}<div className="ai-workbench-message ai-workbench-assistant"><div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Symbol name="spark" /></span><strong>AI 助理</strong><span className={`ai-workbench-stage${props.liveAnswer.thinking ? " is-thinking" : ""}`} role="status">{props.sending && <i className="ai-workbench-spinner" />}{props.liveAnswer.stage}</span></div><div className="ai-workbench-message-content">{props.liveAnswer.toolSteps?.length || props.liveAnswer.progressNotes?.length ? <ToolStepsTimeline steps={props.liveAnswer.toolSteps} progressNotes={props.liveAnswer.progressNotes} live /> : props.liveAnswer.tools.length > 0 && <details className="ai-workbench-tools"><summary>已查阅 {props.liveAnswer.tools.length} 项数据</summary><ul>{props.liveAnswer.tools.map((tool, index) => <li key={`${tool}-${index}`}>{tool}</li>)}</ul></details>}<AiMarkdown content={liveStreamContent} partial analysis={liveAnalysis} />{props.sending && <span className="ai-workbench-cursor" />}{props.liveAnswer.incomplete && <p className="ai-workbench-incomplete">部分内容尚未确认完整保存，请刷新核对服务端记录。</p>}</div></div></>}
          </div>
        </div>
        {attachInputs}
        {shared ? (
          <AiConversationComposer
            dragActive={dragActive}
            options={activeTrigger ? <ComposerSuggestionMenu draft={skillMenuOpen ? "/技能" : props.draft} extraSkills={props.skills} conversationId={props.activeConversationId || undefined} activeIndex={mentionIndex} onResetIndex={() => setMentionIndex(0)} onSelect={applySuggestion} onDismiss={dismissMention} /> : undefined}
            context={contextStrip}
            input={textareaElement}
            tools={<>
              <ComposerPopover
                label="添加附件与选项"
                icon={<Icon name="plus" />}
                disabled={!composerEditable && !canAttach}
                title="添加图片、文件、技能与本对话提示词"
                align="left"
                compactLabel
                wide
                triggerClassName="ai-composer-add-btn ai-composer-plus-btn"
              >
                {close => <div className="ai-plus-menu">
                  <div className="ai-plus-menu-group">
                    {props.onAddImages && (
                      <>
                        <button type="button" className="ai-plus-menu-item" disabled={!canAttach || images.length >= CHAT_IMAGE_MAX_COUNT} onClick={() => { close(); imageInputRef.current?.click(); }}>
                          <Icon name="image" />
                          <span><strong>上传图片</strong><small>最多 {CHAT_IMAGE_MAX_COUNT} 张，支持拖拽或粘贴</small></span>
                        </button>
                        <button type="button" className="ai-plus-menu-item" disabled={!canAttach} onClick={() => { close(); fileInputRef.current?.click(); }}>
                          <Icon name="paperclip" />
                          <span><strong>上传表格或文档</strong><small>PDF / DOCX / XLSX / CSV ≤ 2 MiB 直读</small></span>
                        </button>
                      </>
                    )}
                    <button type="button" className="ai-plus-menu-item" disabled={!composerEditable} onClick={() => { close(); triggerSlashSkill(); }}>
                      <Icon name="spark" />
                      <span><strong>调用技能</strong><small>输入 /技能 也可快速呼出</small></span>
                    </button>
                  </div>
                  <div className="ai-plus-menu-sep" />
                  <h4>本对话提示词（{presetLabel(settings.promptPreset)}）</h4>
                  <ComposerOptions
                    label="回答方式"
                    value={settings.promptPreset}
                    options={PROMPT_PRESETS}
                    onSelect={value => { onSettings({ promptPreset: value as PromptPreset }); close(); }}
                  />
                  <label className="ai-composer-field">
                    <span>附加要求</span>
                    <textarea
                      value={settings.extraInstructions}
                      maxLength={EXTRA_INSTRUCTIONS_LIMIT}
                      placeholder="例如：金额统一用万元、结论先行…"
                      disabled={!composerEditable}
                      onChange={event => onSettings({ extraInstructions: event.target.value })}
                    />
                  </label>
                  <div className="ai-composer-pop-foot">
                    <span>标准对话为只读查数；多步操作请切换「智能体」</span>
                  </div>
                </div>}
              </ComposerPopover>
              {props.composerModeControl}
            </>}
            actions={<>
              <ContextRing
                percent={shownCtxPercent}
                disabled={!props.onCompressContext || !props.activeConversationId || visible.length < 2 || props.busy || activeSend}
                title={visible.length >= 2 && props.onCompressContext ? `当前上下文占用约 ${shownCtxPercent}% · 点击压缩历史释放窗口` : `当前对话估算上下文占用约 ${shownCtxPercent}%`}
                onClick={props.onCompressContext ? () => { if (window.confirm("将当前活跃对话压缩为“保数字/日期/口径摘要断点”，后续提问轻装继续？（历史记录保留，不会删账本）")) props.onCompressContext?.(); } : undefined}
              />
              <ModelThinkingControl
                models={props.models.map(model => ({ id: model.id, label: `${model.name}${model.modelType === "vision" ? "" : " · 纯文本"}${model.isDefault ? " · 默认" : ""}` }))}
                selectedModelId={props.selectedModelId}
                onModel={props.onModel}
                modelSearchPlaceholder="搜索对话模型"
                modelAriaLabel="本对话模型"
                thinkingValue={settings.thinkingLevel}
                supportedThinking={props.models.find(model => model.id === props.selectedModelId)?.supportedThinkingLevels ?? []}
                disabled={props.busy || props.recoveryBlocked || !props.models.length}
                onThinking={level => onSettings({ thinkingLevel: level })}
                onConfigureModel={nav.canManage && nav.openView ? () => nav.openView?.("management") : undefined}
              />
              {activeSendActions}
              {sendButton}
            </>}
            afterCard={starterChips}
          />
        ) : (
          <AiConversationComposer
            dragActive={dragActive}
            context={contextStrip}
            input={textareaElement}
            tools={<>{compactImageButton}<button type="button" className="ai-workbench-text" onClick={() => setDetailsOpen(value => !value)}>上下文</button></>}
            actions={<>{props.composerModeControl}<ModelThinkingControl
              models={props.models.map(model => ({ id: model.id, label: `${model.name}${model.modelType === "vision" ? " · 视觉" : ""}${model.isDefault ? " · 默认" : ""}` }))}
              selectedModelId={props.selectedModelId}
              onModel={props.onModel}
              modelSearchPlaceholder="搜索对话模型"
              modelAriaLabel="本对话模型"
              thinkingValue={settings.thinkingLevel}
              supportedThinking={props.models.find(model => model.id === props.selectedModelId)?.supportedThinkingLevels ?? []}
              disabled={props.busy || props.recoveryBlocked || !props.models.length}
              onThinking={level => onSettings({ thinkingLevel: level })}
            />{activeSendActions}{sendButton}</>}
          />
        )}
      </section>
      {evidencePanel && (
        <AiEvidenceSidebar
          key={evidencePanel.messageId}
          messageId={evidencePanel.messageId}
          initialEvidenceId={evidencePanel.evidenceId}
          overlay={props.compact || narrow}
          onSelectEvidenceId={(evidenceId) => setEvidencePanel((cur) => cur ? { ...cur, evidenceId } : null)}
          onClose={() => setEvidencePanel(null)}
        />
      )}
      {canvasPayload && (
        <Suspense fallback={<aside className="ai-artifact-canvas"><p role="status">正在加载画布…</p></aside>}>
          <ArtifactCanvas
            key={canvasPayload.kind === "table" ? `table:${canvasPayload.artifact.id}` : `report:${canvasPayload.title}:${canvasPayload.createdAt ?? ""}`}
            payload={canvasPayload}
            overlay={props.compact || narrow}
            onRequestPartialEdit={props.onRequestCanvasPartialEdit}
            onUpdateReportContent={(nextMd) => setCanvasPayload((cur) => (cur && cur.kind === "report" ? { ...cur, content: nextMd } : cur))}
            partialEditBusy={activeSend}
            onClose={() => setCanvasPayload(null)}
          />
        </Suspense>
      )}
      {detailsOpen && <aside className="ai-workbench-details"><header><h3>对话详情</h3><button type="button" className="ai-workbench-icon" aria-label="关闭对话详情" onClick={() => setDetailsOpen(false)}><Symbol name="close" /></button></header><h4>当前模型</h4><p>{props.models.find(model => model.id === props.selectedModelId)?.name || "尚未选择"}</p><small>切换模型后从下一条消息起生效。</small><h4>思考强度（Thinking）</h4><p>{thinkingLabel(settings.thinkingLevel)}</p><small>设置保存在本浏览器，下一条消息起生效，不展示私有推理正文。</small><h4>页面上下文</h4>{props.context ? <><p>{props.context.moduleLabel}</p><ul>{aiPageFilterSummary(props.context.filters).map(item => <li key={item}>{item}</li>)}</ul><small>页面筛选不是查询结果，回复以实际读取的数据为准。</small></> : <p>未附加页面条件。</p>}<h4>最近回复采用的配置</h4>{latestGuidance ? <p>{latestGuidance.version === 0 ? "系统默认" : `版本 v${latestGuidance.version}`} · {latestGuidance.names.join("、") || "通用口径"}{selectionNote(latestGuidance)}</p> : <p>暂无配置版本记录。新回复将在执行用量中记录。</p>}<h4>会话与权限</h4><p>仅显示你有权访问的个人会话。查询按当前账号的数据范围执行。</p><small>断线后核对原请求回执，不自动重发模型请求。</small></aside>}
    </div>
    {copied === "failed" && <p role="status" className="ai-workbench-feedback">复制不可用，请选择正文手动复制。</p>}
    {memoryDialog && (
      <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label="保存为个人记忆" onClick={() => !memoryDialog.saving && setMemoryDialog(null)}>
        <div className="ai-memory-quick-modal" onClick={e => e.stopPropagation()}>
          <header>
            <strong>保存为个人记忆（仅自己生效）</strong>
            <button type="button" className="ai-workbench-icon" aria-label="关闭记忆窗口" disabled={memoryDialog.saving} onClick={() => setMemoryDialog(null)}><Symbol name="close" /></button>
          </header>
          <p className="ai-composer-note">仅保存你个人的稳定偏好、业务术语或背景，严禁包含密钥、客户原文或短期经营数字。保存时将经过服务端四道安全闸校验。</p>
          <label className="ai-composer-field">
            <span>记忆类型</span>
            <select value={memoryDialog.kind} disabled={memoryDialog.saving} onChange={e => setMemoryDialog(cur => cur ? { ...cur, kind: e.target.value as "preference" | "glossary" | "business_context" } : null)}>
              <option value="preference">个人偏好（每次对话自动生效）</option>
              <option value="glossary">业务术语（按提问相关性召回）</option>
              <option value="business_context">稳定业务背景（按范围隔离召回）</option>
            </select>
          </label>
          <label className="ai-composer-field">
            <span>记忆名称</span>
            <input value={memoryDialog.key} maxLength={80} disabled={memoryDialog.saving} onChange={e => setMemoryDialog(cur => cur ? { ...cur, key: e.target.value } : null)} placeholder="例如：金额单位偏好" />
          </label>
          <label className="ai-composer-field">
            <span>稳定内容</span>
            <textarea rows={4} value={memoryDialog.content} maxLength={2000} disabled={memoryDialog.saving} onChange={e => setMemoryDialog(cur => cur ? { ...cur, content: e.target.value } : null)} />
            {detectMemoryRiskHint(memoryDialog.content) && (
              <p className="ai-memory-risk-hint" role="status">{detectMemoryRiskHint(memoryDialog.content)}</p>
            )}
          </label>
          {memoryDialog.error && <p role="alert" className="ai-workbench-feedback is-error">{memoryDialog.error}</p>}
          <div className="ai-composer-pop-actions">
            <button type="button" disabled={memoryDialog.saving} onClick={() => setMemoryDialog(null)}>取消</button>
            <button type="button" className="is-primary" disabled={memoryDialog.saving} onClick={() => void submitMemoryDialog()}>{memoryDialog.saving ? "保存中…" : "确认保存"}</button>
          </div>
        </div>
      </div>
    )}
    {chipModalOpen && (
      <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label="自定义常用快捷指令" onClick={() => setChipModalOpen(false)}>
        <div className="ai-memory-quick-modal" onClick={e => e.stopPropagation()}>
          <header>
            <strong>自定义首页快捷指令（仅本浏览器生效）</strong>
            <button type="button" className="ai-workbench-icon" aria-label="关闭快捷指令窗口" onClick={() => setChipModalOpen(false)}><Symbol name="close" /></button>
          </header>
          <p className="ai-composer-note">把你高频使用的复盘、查数或选品指令存成按钮，点击即可填入输入框。</p>
          {customChips.length > 0 && (
            <ul className="ai-custom-chip-list">
              {customChips.map(chip => (
                <li key={chip.id}>
                  <div><strong>{chip.label}</strong><small>{chip.prompt}</small></div>
                  <button type="button" className="ai-workbench-text" onClick={() => deleteCustomChip(chip.id)}>删除</button>
                </li>
              ))}
            </ul>
          )}
          <label className="ai-composer-field">
            <span>按钮短标签</span>
            <input value={chipLabelDraft} maxLength={24} placeholder="例如：每周直饮机复盘" onChange={e => setChipLabelDraft(e.target.value)} />
          </label>
          <label className="ai-composer-field">
            <span>完整指令内容</span>
            <textarea rows={3} maxLength={600} value={chipPromptDraft} placeholder="例如：查直饮机近7天各细分品类净销售额、销量、大毛利率及退货率" onChange={e => setChipPromptDraft(e.target.value)} />
          </label>
          <div className="ai-composer-pop-actions">
            <button type="button" onClick={() => setChipModalOpen(false)}>关闭</button>
            <button type="button" className="is-primary" disabled={!chipLabelDraft.trim() || !chipPromptDraft.trim()} onClick={saveCustomChip}>添加指令</button>
          </div>
        </div>
      </div>
    )}
    {feedbackModal && (
      <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label="句级错因反馈与纠偏" onClick={() => !feedbackModal.submitting && setFeedbackModal(null)}>
        <div className="ai-memory-quick-modal ai-sentence-feedback-modal" onClick={(e) => e.stopPropagation()}>
          <header>
            <strong>句级错因反馈（可撤回）</strong>
            <button type="button" className="ai-workbench-icon" aria-label="关闭纠偏窗口" disabled={feedbackModal.submitting} onClick={() => setFeedbackModal(null)}><Symbol name="close" /></button>
          </header>
          <p className="ai-composer-note">公司统一业务口径受最高层保护，不会被个人反馈篡改。</p>
          <label className="ai-composer-field">
            <span>问题句（可微调范围）</span>
            <textarea
              rows={2}
              maxLength={600}
              disabled={feedbackModal.submitting}
              value={feedbackModal.selectedSentence}
              onChange={(e) => setFeedbackModal((cur) => (cur ? { ...cur, selectedSentence: e.target.value } : null))}
            />
          </label>
          <div className="ai-fb-group">
            <span className="ai-fb-group-label">错因（单选）</span>
            <div className="ai-fb-pills" role="radiogroup" aria-label="错因分类">
              {SENTENCE_ERROR_REASON_OPTIONS.map((opt) => (
                <button
                  key={opt.code}
                  type="button"
                  role="radio"
                  aria-checked={feedbackModal.errorReason === opt.code}
                  className={`ai-fb-pill${feedbackModal.errorReason === opt.code ? " is-selected" : ""}`}
                  disabled={feedbackModal.submitting}
                  onClick={() => setFeedbackModal((cur) => (cur ? { ...cur, errorReason: opt.code } : null))}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>
          <div className="ai-fb-group">
            <span className="ai-fb-group-label">生效范围（单选）</span>
            <div className="ai-fb-pills" role="radiogroup" aria-label="纠偏生效范围">
              {SENTENCE_EFFECT_SCOPE_OPTIONS.map((opt) => {
                const state = isScopeOptionDisabled(opt.code, {
                  ephemeralMode: Boolean(props.ephemeralMode),
                  hasBoundProject: Boolean(props.activeProjectScope && !props.ephemeralMode),
                });
                return (
                  <button
                    key={opt.code}
                    type="button"
                    role="radio"
                    aria-checked={feedbackModal.effectScope === opt.code}
                    title={state.reason || opt.label}
                    className={`ai-fb-pill${feedbackModal.effectScope === opt.code ? " is-selected" : ""}${state.disabled ? " is-disabled" : ""}`}
                    disabled={feedbackModal.submitting || state.disabled}
                    onClick={() => setFeedbackModal((cur) => (cur ? { ...cur, effectScope: opt.code } : null))}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
            {(props.ephemeralMode || !props.activeProjectScope) && (
              <small className="ai-fb-scope-hint">
                {props.ephemeralMode ? "临时对话不落跨会话偏好或项目规则，仅支持「仅本次」。" : "当前对话未绑定项目，「本项目」暂不可选。"}
              </small>
            )}
          </div>
          <label className="ai-composer-field">
            <span>纠正说明（可选）</span>
            <textarea
              rows={2}
              maxLength={400}
              disabled={feedbackModal.submitting}
              placeholder="例如：这里应按净销售额汇总，或下次只给一句话结论"
              value={feedbackModal.correctionNote}
              onChange={(e) => setFeedbackModal((cur) => (cur ? { ...cur, correctionNote: e.target.value } : null))}
            />
          </label>
          {feedbackModal.error && <p role="alert" className="ai-workbench-feedback is-error">{feedbackModal.error}</p>}
          <div className="ai-composer-pop-actions">
            <button type="button" disabled={feedbackModal.submitting} onClick={() => setFeedbackModal(null)}>取消</button>
            <button type="button" className="is-primary" disabled={feedbackModal.submitting || !feedbackModal.selectedSentence.trim()} onClick={() => void submitFeedbackModal()}>
              {feedbackModal.submitting ? "提交中…" : "提交纠偏"}
            </button>
          </div>
        </div>
      </div>
    )}
    {handoffModal && (
      <AiHandoffPreviewModal
        initialPayload={handoffModal.payload}
        extraFiles={handoffModal.extraFiles}
        onClose={() => setHandoffModal(null)}
        onConfirm={confirmHandoffModal}
      />
    )}
    {previewImage && (
      <div className="ai-image-lightbox" role="dialog" aria-modal="true" aria-label={`图片预览 ${previewImage.name}`} onClick={() => setPreviewImage(null)}>
        <div className="ai-image-lightbox-body" onClick={e => e.stopPropagation()}>
          <header>
            <strong>{previewImage.name}</strong>
            <button type="button" className="ai-workbench-icon" aria-label="关闭预览" onClick={() => setPreviewImage(null)}><Symbol name="close" /></button>
          </header>
          <img src={previewImage.url} alt={previewImage.name} />
        </div>
      </div>
    )}
  </article>;
}
