"use client";

import { piLiveText } from "@/lib/ai/pi-live-text";

import { useCallback, useEffect, useRef, useState, type ChangeEvent, type ClipboardEvent, type DragEvent, type FormEvent, type ReactNode } from "react";
import type { AppCurrentUser } from "./shell/view-contract";
import { SearchableSelect } from "./ui/searchable-select";
import { AiMarkdown } from "./ai-chat-workbench";
import AiPiBusinessActions from "./ai-pi-business-actions";
import AiPiWorkspace, { commandFromDraft, type PiComposerStatus, type WorkspaceHandle, type WorkspacePanel } from "./ai-pi-workspace";
import { ComposerAttachControls, ComposerOptions, ComposerPopover, Icon, ModelThinkingControl, thinkingLabel, type AiIconName } from "./ai-composer-controls";
import { AiConversationComposer, useConversationNav, useConversationSurface } from "./ai-conversation-shell";
import { bytesToBase64, extractClipboardImages, formatAttachmentSize, hasFileTransfer, isImageFile, prepareImageAttachment } from "./ai-image-attachments";
import { ComposerSuggestionMenu, detectComposerTrigger, type ComposerSuggestion } from "./ai-composer-mentions";
import AiPiSkillDistillation from "./ai-pi-skill-distillation";

type PiShopSelection = { platform: "京东" | "天猫"; shop: string };
export type PiEngine = "pi" | "codex";
type PiSession = { id: string; title: string; status: string; latestOperationStatus?: string; epoch: number; generation: number; scope?: PiScope; shopSelection?: PiShopSelection | null; activeOperationId?: string | null; createClientRequestId?: string; updatedAt: string; engine?: PiEngine };
type PiOperation = { id: string; clientRequestId?: string; status: string; kind: string; errorCode?: string; modelId?: string; modelVersion?: number; skills?: { id: string; version: string; packageVersion?: string; sha256: string }[]; skillsLoaded?: boolean; businessIntents?: { actionId: string; actionType: string; expiresAt?: string }[] };
type PiFile = { id: string; operationId?: string; clientRequestId?: string; fileName: string; mimeType: string; sizeBytes: number; sha256: string; direction: string; manifest?: unknown };
export type PiEvent = { eventSeq: number; type: string; operationId: string; data: Record<string, unknown>; createdAt: string };
type PiSkillRef = { id: string; packageVersion: string; sha256: string };
type PiSkill = PiSkillRef & { name: string; description: string; status: string; reason?: string; version: string };
const skillRef = ({ id, packageVersion, sha256 }: PiSkillRef): PiSkillRef => ({ id, packageVersion, sha256 });
const sameSkill = (a: PiSkillRef, b: PiSkillRef) => a.id === b.id && a.packageVersion === b.packageVersion && a.sha256 === b.sha256;
const selectableSkill = (skill: PiSkill) => ["enabled", "ready", "available"].includes(skill.status);
type PiModel = { id: string; name: string; modelName: string; isDefault?: boolean; supportedThinkingLevels?: string[]; codexEligible?: boolean };
type PiDetail = { session: PiSession; operations: PiOperation[]; files: PiFile[]; controlRequests?: { clientRequestId: string; operationId: string; status: string }[] };
type PiScope = Record<"warehouses" | "channels" | "platforms", string[]> | null;
export type PiPending = { clientRequestId: string; sessionId: string; kind: "create" | "message" | "abort" | "file" };
const labels: Record<string, string> = { ready: "可用", available: "可用", idle: "就绪", active: "就绪", queued: "排队中", running: "执行中", completed: "已完成", succeeded: "已完成", failed: "失败", cancelled: "已停止", canceled: "已停止", aborted: "已停止", aborting: "正在停止", canceling: "正在停止", unknown: "结果待核实", frozen: "环境已冻结", revoked: "权限已变更", disabled: "未启用", enabled: "可用", unavailable: "不可用" };
const stateLabel = (value: string) => labels[value] ?? value;
export const piFailureLabel = (code?: string) => ({
  invalid_provider_response: "模型响应校验失败，执行已暂停。",
  provider_output_limit: "模型输出达到配置上限，执行已暂停。",
  provider_empty_response: "模型未返回正文或工具调用，执行已暂停。",
  provider_timeout: "等待模型响应超时，执行已暂停。",
  ai_context_budget_exceeded: "对话上下文超过模型配置预算，执行已暂停。",
  ai_cancellation_check_unavailable: "任务状态暂时无法核验，结果待核实。请保留原任务，不要重复提交。",
} as Record<string, string>)[code ?? ""];
export function piEventDetail(data: Record<string, unknown>) {
  const code = typeof data.code === "string" ? data.code : typeof data.errorCode === "string" ? data.errorCode : "";
  if (code) {
    const diagnostics = data.responseDiagnostics as Record<string, unknown> | undefined;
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
/**
 * C4 option B (pre-warm): create the session as soon as the user starts
 * typing a brand-new conversation's first draft, instead of waiting for
 * send(), so the container create (runner:create, ~1.65s observed) finishes
 * before the user actually clicks send. Flip to false to disable without
 * removing the wiring.
 */
const PI_PREWARM_NEW_SESSION_ENABLED = true;
/** Idle time after the draft becomes non-empty before pre-warm fires. */
const PI_PREWARM_DEBOUNCE_MS = 800;
/** Safety ceiling (G5, reviewer finding): clears a stuck `prewarming` lock
 * even if `detail` never loads at all (e.g. the create response arrived but
 * the very next poll keeps failing) -- without this the composer could stay
 * locked forever on an error path this component cannot otherwise observe. */
const PI_PREWARM_SAFETY_TIMEOUT_MS = 20_000;
/**
 * G1 (reviewer finding): decides whether to fire the background "tree"
 * workspace control that actually starts runner:create ahead of the user's
 * first prompt. Pure so the decision is covered without mounting the
 * component. All five conditions are required:
 *  - `pageCreated`: this exact session id was created by this page (via
 *    either the explicit "新建任务"/"新建对话" buttons or the draft-debounce
 *    pre-warm below) -- never true for a session merely opened from
 *    history, which must never be pre-warmed regardless of its own
 *    operation count (a stale, genuinely-never-prompted session from
 *    history would otherwise also match `operationsCount === 0`).
 *  - `operationsCount === 0`: genuinely never prompted yet.
 *  - `!isCodexSession` (S1): Runner's own control() unconditionally rejects
 *    every control for a CodexSession (backend/pi_runner/workspace.py:1082,
 *    `engine_unsupported`) before even inspecting the command -- unlike the
 *    Django-level gate (CODEX_ALLOWED_COMMANDS), which happens to allow
 *    "tree" as a READ_COMMAND and would let the request reach Runner only to
 *    be rejected there, marking the control (and the session) `unknown` and
 *    freezing it.
 *  - `!frozen`: AiPiWorkspace is unmounted while frozen; nothing to submit
 *    through.
 *  - `!alreadyFired`: at most once per session id (G2) -- the caller is
 *    responsible for marking fired *before* the submit resolves, not after,
 *    so a retried/cancelled attempt can never submit "tree" twice for the
 *    same session.
 */
export function shouldPrewarmTreeControl(params: { pageCreated: boolean; operationsCount: number; isCodexSession: boolean; frozen: boolean; alreadyFired: boolean }): boolean {
  return params.pageCreated && params.operationsCount === 0 && !params.isCodexSession && !params.frozen && !params.alreadyFired;
}
/**
 * G1/S1/G3 (reviewer findings): decides whether the draft-debounce timer
 * should create a brand-new session ahead of send(). Pure so the engine
 * restriction (S1: Pi only, never Codex -- see shouldPrewarmTreeControl's
 * own S1 note) and every other guard are covered without mounting the
 * component or faking timers. `engine` is read by the caller from a ref at
 * the moment the debounce timer actually fires (G3), not captured in this
 * effect's own closure over a stale value from when the timer was scheduled.
 */
export function shouldSchedulePrewarmCreate(params: { enabled: boolean; sessionId: string; draft: string; alreadyAttempted: boolean; canWrite: boolean; storageReady: boolean; busy: boolean; createPending: boolean; engine: PiEngine }): boolean {
  return params.enabled && !params.sessionId && params.draft.trim().length > 0 && !params.alreadyAttempted
    && params.canWrite && params.storageReady && !params.busy && !params.createPending && params.engine === "pi";
}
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
      <strong>系统数据：{tool}</strong>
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
    return <span className="ai-pi-process-notice">{message}</span>;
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
  in_progress: "进行中", completed: "已完成", failed: "失败",
};

const AGENT_STARTER_CHIPS: { icon: AiIconName; label: string; prompt: string }[] = [
  { icon: "doc", label: "生成周度复盘 Excel", prompt: "帮我拉取近 7 天重点店铺销售和推广数据，生成带毛利对比的复盘表格" },
  { icon: "box", label: "排查广东仓缺货 SKU", prompt: "核对广东仓近 14 天动销与可售天数，列出紧急补货清单" },
  { icon: "chart", label: "诊断旗舰店推广投入", prompt: "针对京东重点旗舰店近 7 天推广花费与投产比做分 SKU 诊断" },
];
type AgentPermissionChoice = "plan" | "execute" | "full_access";
const AGENT_PERM_LABELS: Record<AgentPermissionChoice, string> = {
  plan: "先计划后执行",
  execute: "授权内自动执行",
  full_access: "完全访问权限",
};

export default function AiPiAgentView({ currentUser, initialContextPrompt = "", handoffTask = null, onHandoffApplied, embedded = false, composerModeControl }: { currentUser: AppCurrentUser | null; initialContextPrompt?: string; /** B3: set by AiConversationWorkspace when a Chat "交给 Agent" card is pressed. Appended (never overwriting) to any draft already in progress, then onHandoffApplied clears it on the caller's side so the same handoff (same nonce) cannot be applied twice even if this component remounts. Never auto-sent. */ handoffTask?: { text: string; nonce: number } | null; onHandoffApplied?: () => void; embedded?: boolean; composerModeControl?: ReactNode }) {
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
  // C4 pre-warm: true from the moment pre-warm has fired (or is in flight)
  // for the current new-conversation draft until `detail` for that session
  // loads. While true the composer stays locked exactly like `busy` --
  // send()'s own "!detail -> create a session" branch must never run while
  // sessionId is already set from a pre-warm create but detail has not
  // loaded yet, or it would create a second, duplicate session with its own
  // random clientRequestId (create_session's idempotency is keyed on that
  // id, not on session content, so it cannot recognize this as the same
  // intent). Reset in selectSession, the same place every other per-session
  // ref is reset, so switching conversations always clears it.
  const prewarmingRef = useRef(false);
  const [prewarming, setPrewarming] = useState(false);
  const prewarmedForDraftRef = useRef(false);
  // G5 (reviewer finding): `prewarmGenerationRef` is bumped every time a new
  // pre-warm cycle starts and captured by that cycle's own safety timeout
  // closure -- the timeout only actually clears `prewarming` if the
  // generation is still the one it was scheduled for, so a *later* cycle's
  // own in-flight prewarm (new session, new draft, after this one already
  // settled and started another) can never be clobbered by an earlier
  // cycle's stale 20s timer firing after the fact. `prewarmSafetyTimerRef`
  // holds the live handle so every path that clears `prewarming` early
  // (settle, frozen, session switch, failed create) also cancels the timer
  // instead of leaving it to fire uselessly later.
  const prewarmGenerationRef = useRef(0);
  const prewarmSafetyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearPrewarming = useCallback(() => {
    prewarmGenerationRef.current++;
    if (prewarmSafetyTimerRef.current !== null) { clearTimeout(prewarmSafetyTimerRef.current); prewarmSafetyTimerRef.current = null; }
    prewarmingRef.current = false; setPrewarming(false);
  }, []);
  const [detail, setDetail] = useState<PiDetail | null>(null);
  const [events, setEvents] = useState<PiEvent[]>([]);
  const [eventsCaughtUp, setEventsCaughtUp] = useState(false);
  const [skills, setSkills] = useState<PiSkill[]>([]);
  const [models, setModels] = useState<PiModel[]>([]);
  const [modelId, setModelId] = useState("");
  const [skillRefs, setSkillRefs] = useState<PiSkillRef[]>([]);
  const [fileIds, setFileIds] = useState<string[]>([]);
  const [businessActions, setBusinessActions] = useState<string[]>([]);
  const [draft, setDraft] = useState(initialContextPrompt);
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
  const [error, setError] = useState("");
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
  const [stagedFiles, setStagedFiles] = useState<{ id: string; fileName: string; mimeType: string; sizeBytes: number; base64: string; previewUrl?: string }[]>([]);
  const [serverSearch, setServerSearch] = useState("");
  const [mentionIndex, setMentionIndex] = useState(0);
  const [mentionDismissed, setMentionDismissed] = useState(false);
  const [agentPermPref, setAgentPermPref] = useState<AgentPermissionChoice>("plan");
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
  const pointerScrolling = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  useEffect(() => { pinned.current = true; }, [sessionId]);
  // B3: append a Chat handoff to whatever draft is already there (never
  // overwrite it), then let the caller clear handoffTask -- that is what
  // stops this effect from re-applying the same handoff, including across a
  // remount that would reset an in-component ref back to its initial value.
  // Never sends.
  useEffect(() => {
    if (!handoffTask) return;
    setDraft(current => current.trim() ? `${current}\n\n——以下为 Chat 交接的任务——\n\n${handoffTask.text}` : handoffTask.text);
    setPanel("chat");
    draftInputRef.current?.focus();
    onHandoffApplied?.();
  }, [handoffTask, onHandoffApplied]);
  useEffect(() => {
    const body = messageBody.current;
    if (!body) return;
    const observer = new ResizeObserver(() => {
      if (pinned.current && scroll.current?.clientHeight) scroll.current.scrollTop = scroll.current.scrollHeight;
    });
    observer.observe(body);
    return () => observer.disconnect();
  }, []);

  const persistPending = useCallback((items: PiPending[]) => {
    localStorage.setItem(`${storageKey}:pending`, JSON.stringify(items));
    pendingRef.current = items;
    setPending(items);
  }, [storageKey]);
  // S2 (reviewer finding): called with `preserveComposer: true` only by the
  // draft-debounce pre-warm's own create (below) -- that create happens
  // *while the user is mid-draft*, so clearing skillRefs/businessActions/
  // thinkingOverride/scope/shop here the same way every other session
  // switch does would silently discard selections the user already made
  // for this exact draft, the moment pre-warm fires in the background.
  // Every other caller (opening a session from history, the explicit
  // "新建任务"/"新建对话" buttons, pre-warm's own fallback paths) switches to
  // a session the user has not configured anything for yet, so the
  // original clear-everything behavior is unchanged for them.
  const selectSession = useCallback((id: string, options?: { preserveComposer?: boolean }) => {
    if (id === selectedRef.current) return;
    // G5 (reviewer finding): every switch away from the session the
    // current pre-warm cycle is tracking must clear `prewarming` -- except
    // the one transition that *is* that cycle's own success path
    // (`preserveComposer`, passed only by the draft-debounce pre-warm's own
    // create just below), which must leave `prewarming` true so the
    // composer stays locked until the tree control it is about to submit
    // actually finishes (S5). A plain `useEffect` cleanup keyed on
    // `sessionId` cannot tell these two cases apart (it fires on every
    // change, including this exact one), so the reset lives here instead,
    // where the caller's own intent is already explicit.
    if (prewarmingRef.current && !options?.preserveComposer) clearPrewarming();
    generation.current++;
    parametersRestoredRef.current = "";
    selectedRef.current = id;
    setSessionId(id); setDetail(null); setEvents([]); setFileIds([]); setForbidden(false); setError(""); setNotice("");
    setMentionDismissed(true); setMentionIndex(0);
    if (!options?.preserveComposer) {
      setBusinessActions([]); setSkillRefs([]); setScope({ warehouses: "", channels: "", platforms: "" }); setShopName(""); setThinkingOverride(null);
      setDraft(cur => /^\/(技能)?\s*$/.test(cur) ? "" : cur);
    }
    try { localStorage.setItem(`${storageKey}:session`, id); } catch { /* Reads remain available. */ }
  }, [storageKey, clearPrewarming]);

  useEffect(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(`${storageKey}:pending`) || "[]");
      if (!Array.isArray(saved) || !saved.every(item => item && typeof item.clientRequestId === "string" && typeof item.sessionId === "string" && ["create", "message", "abort", "file"].includes(item.kind))) throw Error("invalid storage");
      pendingRef.current = saved; setPending(saved); setStorageReady(true);
      const id = localStorage.getItem(`${storageKey}:session`) || "";
      if (/^[A-Za-z0-9_-]{1,160}$/.test(id)) selectSession(id);
    } catch { setError("无法读取本机请求凭据。为避免重复执行，已禁止发送；仍可只读查看服务端记录。"); }
  }, [storageKey, selectSession]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void Promise.all([
      piJson<{ items: PiSession[]; hasMore?: boolean }>(`sessions?limit=${listLimit}${serverSearch ? `&q=${encodeURIComponent(serverSearch)}` : ""}`, { signal: controller.signal }),
      piJson<{ items: PiSkill[]; models: PiModel[]; scope?: PiScope }>("skills", { signal: controller.signal }),
    ]).then(([list, catalog]) => {
      if (controller.signal.aborted) return;
      setSessions(list.items); setHasMoreSessions(!!list.hasMore); setSkills(catalog.items); setModels(catalog.models);
      setAllowedScope(catalog.scope ?? null);
      setModelId(current => catalog.models.some(item => item.id === current) ? current : parametersRestoredRef.current ? "" : catalog.models.find(item => item.isDefault)?.id ?? catalog.models[0]?.id ?? "");
      const createPending = pendingRef.current.find(item => item.kind === "create");
      const recovered = createPending && list.items.find(item => item.createClientRequestId === createPending.clientRequestId);
      if (recovered) { persistPending(pendingRef.current.filter(item => item !== createPending)); if (!selectedRef.current) selectSession(recovered.id); }
    }).catch(cause => { if (!controller.signal.aborted) setError(cause.message); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [revision, listLimit, serverSearch, persistPending, selectSession]);

  useEffect(() => {
    if (!sessionId) return;
    setEventsCaughtUp(false);
    const controller = new AbortController();
    const currentGeneration = generation.current;
    let cursor = 0;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const snapshot = await piJson<PiDetail>(`sessions/${encodeURIComponent(sessionId)}`, { signal: controller.signal });
        const page = await piJson<{ items: PiEvent[]; after: number; hasMore: boolean; session?: PiSession }>(`sessions/${encodeURIComponent(sessionId)}/events?after=${cursor}&limit=100`, { signal: controller.signal });
        if (controller.signal.aborted || generation.current !== currentGeneration) return;
        const effective = page.session ?? snapshot.session;
        const environment = `${sessionId}:${effective.epoch}:${effective.generation}`;
        if (["frozen", "revoked"].includes(effective.status)) {
          setDetail({ session: effective, operations: [], files: [] }); setEvents([]); setFileIds([]); setSkillRefs([]); setDraft("");
          setScope({ warehouses: "", channels: "", platforms: "" }); setShopName("");
          environmentRef.current = environment; cursor = 0;
          timer = setTimeout(() => { void refresh(); }, 2500);
          return;
        }
        if (effective.epoch !== snapshot.session.epoch || effective.generation !== snapshot.session.generation) {
          setDetail(null); setEvents([]); setFileIds([]); cursor = 0;
          timer = setTimeout(() => { void refresh(); }, 100);
          return;
        }
        const environmentChanged = !!environmentRef.current && environmentRef.current !== environment;
        if (environmentChanged) setFileIds([]);
        environmentRef.current = environment;
        setDetail(snapshot);
        setSessions(items => items.map(item => item.id === sessionId ? { ...snapshot.session, latestOperationStatus: snapshot.operations[0]?.status } : item));
        for (const operation of snapshot.operations) {
          if (operation.clientRequestId && submittedMessages.current[operation.clientRequestId] !== undefined) { clearSubmittedDraft(submittedMessages.current[operation.clientRequestId]); delete submittedMessages.current[operation.clientRequestId]; }
        }
        // S1 (reviewer finding, 2026-12-07): a queued Codex follow-up that
        // gets discarded (stop/fail/freeze, never resumed) carries its own
        // clientRequestId on the resulting "notice" event
        // (data.discardedClientRequestId) -- the only signal for it, since
        // a discarded entry never becomes a PiOperation. Cleared here the
        // same way a settled operation's own submittedMessages entry is
        // cleared just above, so a draft re-submitted after this exact
        // discard is never silently swallowed by clearSubmittedDraft's own
        // "still matches what was submitted" check against stale text.
        for (const event of page.items) {
          const discardedClientRequestId = event.type === "notice" && typeof event.data.discardedClientRequestId === "string" ? event.data.discardedClientRequestId : null;
          if (discardedClientRequestId && submittedMessages.current[discardedClientRequestId] !== undefined) {
            clearSubmittedDraft(submittedMessages.current[discardedClientRequestId]);
            delete submittedMessages.current[discardedClientRequestId];
          }
        }
        const remaining = reconcilePiPending(pendingRef.current, snapshot, page.items);
        if (remaining.length !== pendingRef.current.length) persistPending(remaining);
        setEvents(items => mergePiEvents(environmentChanged ? [] : items, page.items));
        setEventsCaughtUp(!page.hasMore);
        cursor = Math.max(cursor, ...page.items.map(item => item.eventSeq));
        setError("");
        timer = setTimeout(() => { void refresh(); }, page.hasMore ? 100 : 2500);
      } catch (cause) {
        if (controller.signal.aborted || generation.current !== currentGeneration) return;
        setError(cause instanceof Error ? cause.message : "读取环境失败。");
        // G5 (reviewer finding): a pre-warmed session's own first detail
        // fetch failing outright is exactly the case `prewarming` must not
        // survive silently until the 20s safety timeout -- unlocking the
        // composer immediately once the failure is already known is
        // strictly better than making the user wait out the ceiling.
        if (prewarmingRef.current) clearPrewarming();
        if (cause instanceof PiRequestError && cause.status === 403) { setForbidden(true); setDetail(null); setEvents([]); setFileIds([]); setDraft(""); setScope({ warehouses: "", channels: "", platforms: "" }); setShopName(""); return; }
        timer = setTimeout(() => { void refresh(); }, 5000);
      }
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [sessionId, revision, persistPending, clearSubmittedDraft, clearPrewarming]);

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

  const currentPending = pending.some(item => item.sessionId === sessionId && item.kind !== "create");
  const frozen = forbidden || ["frozen", "revoked", "unknown"].includes(detail?.session.status ?? "") || !!detail?.operations.some(op => op.status === "unknown");
  const active = !!detail?.session.activeOperationId || !!detail?.operations.some(op => piOperationBlocksSend(op.status));
  // G5 (reviewer finding): `prewarming` must never get stuck true forever.
  // Cleared on every switch *away* from the session the current pre-warm
  // cycle is tracking (inside selectSession itself, not a useEffect
  // cleanup -- see its own comment for why a cleanup cannot tell that
  // transition apart from pre-warm's own intended one into the session it
  // just created), the moment this session becomes frozen, and by the
  // safety timeout scheduled alongside the create itself (see the
  // draft-debounce effect). Detail load failure is handled inline in the
  // polling effect's own catch block (unlocking immediately rather than
  // waiting out the full 20s is strictly better once that specific failure
  // is already known).
  useEffect(() => { if (frozen && prewarmingRef.current) clearPrewarming(); }, [frozen, clearPrewarming]);
  const prewarmInitFiredRef = useRef("");
  // S5: set once the "tree" submit below has actually resolved (success or
  // retries exhausted) for this exact session id -- the one signal that
  // tells the release effect further down "an operation may now exist
  // server-side even if this client's own next poll has not shown it yet"
  // apart from "pre-warm never got a chance to fire at all" (handled by
  // prewarmInitFiredRef itself, checked first).
  const prewarmControlSettledRef = useRef("");
  // S1/G1/G2 (reviewer findings): once the pre-warm-created session's own
  // `detail` has loaded (zero operations -- genuinely never prompted),
  // issue the cheapest read-only workspace control ("tree", already used by
  // the existing "读取会话树" button) to trigger control()'s own
  // needs_init/_create_environment path (backend/ai_assistant/
  // pi_workspace.py:855-868: `not operation` alone already forces
  // needs_init for ANY command on a session with no operation yet, even a
  // READ_COMMAND) -- this is the one thing that actually starts
  // runner:create (container create/start, ~1.65s observed) ahead of the
  // user's first real prompt.
  //
  // Gated through shouldPrewarmTreeControl (S1: Pi engine only, never for a
  // CodexSession -- Runner's own control() unconditionally rejects every
  // control for one regardless of command, which would mark this control
  // -- and the whole session -- "unknown"/frozen; G1: only a session this
  // page itself created, never one merely opened from history or left over
  // with stale zero-operation history).
  //
  // G2: `prewarmInitFiredRef` is set to this session id *before* the first
  // submit call even resolves (not after, and not only on success) so a
  // cancelled/overlapping attempt (this effect re-runs on every ~1.5-2.5s
  // detail poll while deps are unchanged in value but re-created in
  // identity) can never submit "tree" twice for the same session -- the
  // retry loop below still retries the *dispatch* (AiPiWorkspace readiness
  // race) under the same already-claimed id, not a second independent fire.
  useEffect(() => {
    if (!PI_PREWARM_NEW_SESSION_ENABLED || !detail) return;
    if (!shouldPrewarmTreeControl({ pageCreated: pageCreatedSessionIdsRef.current.has(detail.session.id), operationsCount: detail.operations.length, isCodexSession: detail.session.engine === "codex", frozen, alreadyFired: prewarmInitFiredRef.current === detail.session.id })) return;
    const sessionAtSchedule = detail.session.id;
    prewarmInitFiredRef.current = sessionAtSchedule;
    let cancelled = false;
    // AiPiWorkspace's own `ready` (gates submit()) is set from its own
    // mount effect reading localStorage -- usually already true by the
    // time this runs in the same commit, but retried a few times over
    // ~1.5s in case it is not, since a transient miss here would otherwise
    // throw away the one real pre-warm opportunity for this session.
    const attempt = async (triesLeft: number) => {
      if (cancelled || prewarmInitFiredRef.current !== sessionAtSchedule) return;
      const ok = await workspaceRef.current?.submit("tree", {}, undefined, { silent: true });
      if (cancelled) return;
      if (ok || triesLeft <= 0) { prewarmControlSettledRef.current = sessionAtSchedule; return; }
      setTimeout(() => { void attempt(triesLeft - 1); }, 300);
    };
    void attempt(4);
    return () => { cancelled = true; };
  }, [detail, frozen]);
  // S5 (reviewer finding): `prewarming` must stay true across detail load
  // (never cleared merely because `detail` arrived -- that was the old,
  // unsafe behavior) until the tree control this page just submitted has
  // actually finished (prewarmControlSettledRef) AND polling confirms no
  // workspace:init operation is still active. Sending while the container
  // create is still in flight hits either a 409 (pi_operation_active) or
  // the steer/follow_up branch against an environment that is not actually
  // ready yet.
  //
  // Checking prewarmControlSettledRef first (not just "no workspace:init
  // operation visible yet") matters because the submit's own await can
  // resolve server-side (operation already created and persisted) before
  // *this* client's own next ~1.5-2.5s detail poll has caught up locally --
  // an empty `operations` array at that exact moment means "not polled
  // since" here, never "pre-warm never ran" (prewarmInitFiredRef, checked
  // first, already rules that case out).
  useEffect(() => {
    if (!prewarmingRef.current || !detail) return;
    if (prewarmInitFiredRef.current !== detail.session.id) return;
    if (prewarmControlSettledRef.current !== detail.session.id) return;
    const stillInitializing = detail.operations.some(op => op.kind === "workspace:init" && piOperationBlocksSend(op.status));
    if (stillInitializing) return;
    clearPrewarming();
  }, [detail, clearPrewarming]);
  // `prewarming` is folded in here, exactly like `busy`: C4 pre-warm's own
  // window between createSession() and detail loading is the one time
  // sessionId is set but detail is not, and send()'s own `if (!detail)`
  // branch (unchanged) would create a second, duplicate session if it ran
  // during that window. Locking the whole composer the same way any other
  // in-flight mutation already does avoids touching that branch at all.
  const writable = canWrite && storageReady && !busy && !currentPending && !frozen && !prewarming;
  const currentScope = detail?.session.scope ?? allowedScope;
  const desiredScope = piScopeFromDraft(scope, currentScope);
  const scopeChanged = desiredScope !== undefined && (["warehouses", "channels", "platforms"] as const).some(key => JSON.stringify(desiredScope[key]) !== JSON.stringify(currentScope?.[key] ?? []));
  const shopSelection = shopName.trim() ? { platform: shopPlatform, shop: shopName.trim() } : undefined;
  const shopChanged = shopSelection !== undefined && (shopSelection.platform !== detail?.session.shopSelection?.platform || shopSelection.shop !== detail?.session.shopSelection?.shop);
  const attachmentEnvironmentChanged = scopeChanged || shopChanged;

  // S4/G2 (reviewer findings): `silent` is used only by the draft-debounce
  // pre-warm create. It still takes busyRef's own mutex (no concurrent
  // mutate can run underneath it) and still persists the pending ledger
  // entry the same durable way, but skips `setBusy` entirely -- `busy`
  // feeds the textarea's own `disabled`, and pre-warm must never blur the
  // textarea or drop characters the user is still typing while its
  // background create is in flight -- and skips `setError` on failure,
  // since a failed pre-warm is not a user-initiated action and must not
  // show an error banner for something the user never asked for (G2).
  const mutate = async <T,>(kind: PiPending["kind"], path: string, payload: Record<string, unknown>, options?: { silent?: boolean }): Promise<T | null> => {
    if (busyRef.current || !storageReady || !canWrite) return null;
    busyRef.current = true; if (!options?.silent) { setBusy(true); setError(""); }
    const intent: PiPending = { clientRequestId: crypto.randomUUID(), sessionId: kind === "create" ? "" : selectedRef.current, kind };
    let persisted = false;
    try {
      // Persist before POST. Reload and reconnect only perform GET; an unknown POST is never replayed.
      persistPending([...pendingRef.current, intent]); persisted = true;
      if (kind === "message" && typeof payload.message === "string") submittedMessages.current[intent.clientRequestId] = payload.message;
      const result = await piJson<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ ...payload, clientRequestId: intent.clientRequestId }) });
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
      return result;
    } catch (cause) {
      if (!persisted) { setStorageReady(false); if (!options?.silent) setError("无法持久化请求凭据，未发送。请恢复本机存储后再操作。"); }
      else if (cause instanceof PiRequestError && cause.status >= 400 && cause.status < 500) {
        delete submittedMessages.current[intent.clientRequestId];
        persistPending(pendingRef.current.filter(item => item.clientRequestId !== intent.clientRequestId));
        if (!options?.silent) setError(cause.message);
      }
      else if (!options?.silent) setError(`${cause instanceof Error ? cause.message : "请求失败。"} 请求已保留，请只读刷新核实原结果；不要重复提交。`);
      return null;
    } finally { busyRef.current = false; if (!options?.silent) setBusy(false); setRevision(value => value + 1); }
  };
  // G1 (reviewer finding): sessions created by this page -- via either the
  // explicit "新建任务"/"新建对话" buttons or the draft-debounce pre-warm
  // below -- are tracked here so the tree pre-warm effect can tell them
  // apart from a session merely opened from history (never pre-warmed) or
  // one with stale zero-operation history. Pi-engine only (S1): a Codex
  // session is never added, so the tree pre-warm effect can never fire for
  // one even if some other check regresses.
  const pageCreatedSessionIdsRef = useRef<Set<string>>(new Set());
  const createSession = async (engine: PiEngine = "pi", options?: { silent?: boolean }) => {
    if (pendingRef.current.some(item => item.kind === "create")) { if (!options?.silent) setError("新建环境的结果尚未核实，请先刷新环境列表。"); return null; }
    const result = await mutate<{ session: PiSession }>("create", "sessions", { ...(frozen ? {} : { scope: piScopeFromDraft(scope, allowedScope), shopSelection }), ...(engine === "codex" ? { engine } : {}) }, options);
    if (result) {
      if (engine === "pi") pageCreatedSessionIdsRef.current.add(result.session.id);
      selectSession(result.session.id, { preserveComposer: !!options?.silent });
    }
    return result;
  };
  // C4 pre-warm (option B): create the session as soon as the user has been
  // idle for PI_PREWARM_DEBOUNCE_MS with a non-empty draft in a brand-new
  // conversation (no sessionId yet), instead of waiting for send() to do it.
  //
  // G3 (reviewer finding): `newSessionEngine` is read from a ref updated on
  // every render, not captured in this effect's own closure -- the old code
  // read the value from the effect's dependency array at the moment the
  // *effect last ran*, which can be stale by the time the debounce timer's
  // own callback actually fires if the user changes the engine picker
  // during the 800ms window; this way the callback always reads whatever
  // was selected right up to the moment it fires.
  //
  // S1 (reviewer finding): shouldSchedulePrewarmCreate requires engine
  // "pi" -- a Codex session must never be pre-warmed (see
  // shouldPrewarmTreeControl's own note on why). The engine picker is
  // disabled once sessionId is set (see the two SearchableSelect call
  // sites below) so the user cannot pick a different engine for an
  // already pre-warmed session and have it silently not apply.
  //
  // Fires at most once per new-conversation attempt: prewarmedForDraftRef
  // blocks a retry loop hammering the create endpoint if it fails, and is
  // only released by clearing the draft back to empty (a deliberate restart)
  // or by selectSession (switching conversations, including pre-warm's own
  // success, which moves off sessionId="" and makes the `!sessionId` guard
  // below redundant with it anyway).
  const newSessionEngineRef = useRef(newSessionEngine);
  useEffect(() => { newSessionEngineRef.current = newSessionEngine; }, [newSessionEngine]);
  useEffect(() => {
    if (!shouldSchedulePrewarmCreate({ enabled: PI_PREWARM_NEW_SESSION_ENABLED, sessionId, draft, alreadyAttempted: prewarmedForDraftRef.current, canWrite, storageReady, busy, createPending: pendingRef.current.some(item => item.kind === "create"), engine: newSessionEngineRef.current })) return;
    const timer = setTimeout(() => {
      const engine = newSessionEngineRef.current;
      if (!shouldSchedulePrewarmCreate({ enabled: PI_PREWARM_NEW_SESSION_ENABLED, sessionId, draft, alreadyAttempted: prewarmedForDraftRef.current, canWrite, storageReady, busy: busyRef.current, createPending: pendingRef.current.some(item => item.kind === "create"), engine })) return;
      prewarmedForDraftRef.current = true;
      prewarmingRef.current = true; setPrewarming(true);
      // G5: safety ceiling in case `detail` for the created session never
      // loads at all (e.g. the create response itself arrived but the
      // session row never becomes readable) -- without this `prewarming`
      // could otherwise stay true, and the composer locked, forever. Guarded
      // by `prewarmGenerationRef` so this timer only ever clears *this*
      // cycle's own `prewarming` -- never a later cycle's (new draft/session
      // started after this one already settled normally).
      const generation = ++prewarmGenerationRef.current;
      prewarmSafetyTimerRef.current = setTimeout(() => {
        if (prewarmGenerationRef.current !== generation) return;
        prewarmSafetyTimerRef.current = null;
        prewarmingRef.current = false; setPrewarming(false);
      }, PI_PREWARM_SAFETY_TIMEOUT_MS);
      // S4/G2: `silent: true` keeps this create off `busy` (never disables
      // or blurs the textarea) and off the visible error banner on failure.
      void createSession(engine, { silent: true }).then(result => {
        if (!result && prewarmGenerationRef.current === generation) clearPrewarming();
      });
    }, PI_PREWARM_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  // createSession/clearPrewarming are intentionally omitted: both are
  // redefined every render (not memoized), and including them would reset
  // this debounce timer on every keystroke instead of only on the listed
  // state changes -- the same reason the pre-pre-warm-fix version of this
  // effect already omitted createSession/selectSession here.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft, sessionId, canWrite, storageReady, busy]);
  useEffect(() => { if (!draft.trim()) prewarmedForDraftRef.current = false; }, [draft]);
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
  const send = async (event: FormEvent) => {
    event.preventDefault();
    if (stopAndEditInFlight.current) return;
    const submitted = draft.trim() || (stagedFiles.length ? "请查看并分析附带的文件" : "");
    if (!writable || !submitted || !modelId) return;
    const sendEngine: PiEngine = detail?.session.engine ?? newSessionEngine;
    const curSupported = (models.find(m => m.id === modelId)?.supportedThinkingLevels ?? []).filter(l => l !== "off" && (sendEngine !== "codex" || CODEX_THINKING_LEVELS.includes(l)));
    let id = sessionId;
    let uploadedIds = [...fileIds];
    const hadDetailOnEntry = !!detail;
    if (!detail) {
      if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
      const title = Array.from(submitted).slice(0, 40).join("") || "新对话";
      const created = await mutate<{ session: PiSession }>("create", "sessions", { title, scope: piScopeFromDraft(scope, allowedScope), shopSelection, ...(newSessionEngine === "codex" ? { engine: newSessionEngine } : {}) });
      if (!created) return;
      id = created.session.id;
      selectSession(id);
    }
    // S3 (reviewer finding): pre-session attachments are staged (not yet
    // uploaded) until a session id exists -- originally only true inside
    // the `!detail` branch just above, which created that session itself.
    // With pre-warm, `detail` can already be loaded by the time the user
    // sends (the session was created in the background while they were
    // still typing), so that branch is skipped entirely and stagedFiles
    // would otherwise never be uploaded at all. Uploading here,
    // unconditionally whenever stagedFiles is non-empty regardless of which
    // branch ran above, covers both cases with the same code.
    if (stagedFiles.length) {
      const nextIds: string[] = [];
      const previews: Record<string, string> = {};
      for (const item of stagedFiles) {
        const uploaded = await mutate<{ file: PiFile }>("file", `sessions/${encodeURIComponent(id)}/files`, { fileName: item.fileName, mimeType: item.mimeType, base64: item.base64 });
        if (!uploaded) return;
        nextIds.push(uploaded.file.id);
        if (item.previewUrl) previews[uploaded.file.id] = item.previewUrl;
      }
      uploadedIds = [...uploadedIds, ...nextIds];
      setStagedFiles([]);
      setFilePreviews(cur => ({ ...cur, ...previews }));
    }
    if (!hadDetailOnEntry) {
      const chosenThinking = draftThinking && curSupported.includes(draftThinking) ? draftThinking : "";
      const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(chosenThinking ? { thinkingLevel: chosenThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
      if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); }
      return;
    }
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
    if (isCodexSession && active) {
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
      const result = await mutate<{ queued?: boolean; replaced?: boolean }>("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
      if (result && selectedRef.current === id) {
        setDraft(""); setFileIds([]); setBusinessActions([]); setThinkingOverride(null);
        // Suggestion item (2026-12-07 review): distinguishes a fresh queue
        // from one that overwrote an already-pending message.
        if (result.queued) setNotice(result.replaced ? "已替换上一条排队消息。" : "已排队，本轮结束后处理。");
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
        const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
        if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setThinkingOverride(null); }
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
    const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(nextThinking !== undefined ? { thinkingLevel: nextThinking } : {}), ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
    if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setThinkingOverride(null); }
  };
  const performAbort = async () => {
    abortInFlight.current = true; setBusy(true);
    try { await workspaceRef.current?.submit("clear_queue"); await mutate("abort", `sessions/${encodeURIComponent(sessionId)}/abort`, {}); }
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
    if (!window.confirm("关闭后此 Codex 会话不能继续，环境会被清理。")) return;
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
      setNotice("Codex 环境已关闭。");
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
    if (!previewImage) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setPreviewImage(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [previewImage]);

  const canAttachFile = Boolean(writable && !active && (!detail || !attachmentEnvironmentChanged));

  const uploadSingleFile = async (file: File) => {
    if (!writable || active || (detail && attachmentEnvironmentChanged)) {
      if (detail && attachmentEnvironmentChanged) setError("更换范围或店铺后需先新建环境再上传附件。");
      return;
    }
    const id = sessionId;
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
        setError(reason instanceof Error ? reason.message : "图片处理失败。");
        return;
      }
    } else {
      if (file.size > 512 * 1024) { setError("单个附件不能超过 512 KiB。"); return; }
      const bytes = new Uint8Array(await file.arrayBuffer());
      base64 = bytesToBase64(bytes);
    }
    if (!detail) {
      const staged = { id: `staged-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, fileName, mimeType, sizeBytes: Math.round((base64.length * 3) / 4), base64, previewUrl: previewUrl || undefined };
      setStagedFiles(items => [...items.slice(0, 7), staged]);
      setNotice(`已暂存“${fileName}”，发送任务时将自动创建环境并上传。`);
      return;
    }
    if (selectedRef.current !== id || busyRef.current) return;
    const result = await mutate<{ file: PiFile }>("file", `sessions/${encodeURIComponent(id)}/files`, { fileName, mimeType, base64 });
    if (result && selectedRef.current === id) {
      setFileIds(items => items.includes(result.file.id) ? items : [...items, result.file.id]);
      if (previewUrl) setFilePreviews(current => ({ ...current, [result.file.id]: previewUrl }));
      if (compressed) setNotice(`图片“${fileName}”已自动压缩并附带到本轮任务。`);
    }
  };

  const uploadFiles = async (files: File[]) => {
    for (const file of files) {
      await uploadSingleFile(file);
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
  const displayStatus = frozen ? detail?.operations.some(op => op.status === "unknown") ? "unknown" : detail?.session.status ?? "frozen" : latest?.status ?? detail?.session.status ?? "idle";
  const finalAnswerSeq = eventsCaughtUp ? messages.filter(item => item.type === "assistant_message" && item.operationId === latest?.id).at(-1)?.eventSeq : undefined;
  const nav = useConversationNav();
  const rootRef = useRef<HTMLElement>(null);
  const [piStatus, setPiStatus] = useState<PiComposerStatus | null>(null);
  useEffect(() => {
    if (!detailsOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) setDetailsOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [detailsOpen]);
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
  const effectivePerm: AgentPermissionChoice = !status?.mode
    // Codex sessions never offer "plan" (contract 5.2); before a real
    // status arrives, fall straight to "execute" instead of briefly showing
    // agentPermPref's own default ("先计划后执行") for an option that isn't
    // in the list.
    ? (isCodexSession ? (agentPermPref === "full_access" ? "full_access" : "execute") : agentPermPref)
    : status.mode === "plan"
      ? "plan"
      : (agentPermPref === "full_access" ? "full_access" : "execute");
  const modeValue = status?.transition && status.transition !== "stable" ? "切换中" : AGENT_PERM_LABELS[effectivePerm];
  const frozenErrorCode = detail?.operations.find(operation => operation.status === "unknown")?.errorCode;
  const budgetExceeded = frozen && frozenErrorCode === "ai_context_budget_exceeded";
  const shownPiCtxPercent = budgetExceeded ? 100 : isBlank ? 0 : (status?.contextPercent ?? piStatus?.contextPercent ?? 0);
  const connLabel = displayStatus === "running"
    ? "执行中"
    : displayStatus === "queued"
      ? "排队中"
      : (!status?.workspaceStatus || ["可用", "就绪", "尚未启动", "连接中", "已完成"].includes(status.workspaceStatus))
        ? "已连接"
        : status.workspaceStatus;

  const permissionControl = <ComposerPopover label="权限" value={modeValue} icon={<Icon name="shield" />} disabled={!writable} title={`智能体执行权限：${modeValue}`} align="left" compactLabel active={effectivePerm === "full_access"} wide>
    {close => <>
      <h4>智能体执行权限</h4>
      <ComposerOptions
        label="执行权限"
        value={effectivePerm}
        options={[
          // Codex sessions are fixed to execute (contract 5.2): no plan mode.
          ...(isCodexSession ? [] : [{ value: "plan", label: "先计划后执行", hint: "先生成可执行计划，经您确认后再执行", disabled: Boolean(status?.mode && status.transition !== "stable") }]),
          { value: "execute", label: "授权内自动执行", hint: "在账号授权范围内执行已批准步骤" },
          { value: "full_access", label: "完全访问权限", hint: "自动规划并连续执行文件、分析与多步工具调用，无需逐步确认" },
        ]}
        onSelect={value => {
          const next = value as AgentPermissionChoice;
          setAgentPermPref(next);
          if (status && next === "plan" && status.mode !== "plan") {
            void workspaceRef.current?.submit("mode_set", { mode: "plan", modeRevision: status.modeRevision, treeVersion: status.treeVersion });
          }
          close();
        }}
      />
      <div className="ai-composer-pop-foot">
        <span>所有模式均在当前账号授权范围内执行</span>
      </div>
    </>}
  </ComposerPopover>;

  const headerSlot = detail && !frozen ? (
    <div className="ai-pi-header-inline">
      {status?.targetAgentLabel && <span className="ai-pi-header-target">目标：{status.targetAgentLabel}</span>}
      {status?.hasRunningBash && <button type="button" className="ai-workbench-text" disabled={!writable || busy} onClick={() => { void workspaceRef.current?.submit("abort_bash"); }}>停止 bash</button>}
      {isCodexSession && <button type="button" className="ai-workbench-text ai-pi-close-env" disabled={!canWrite || !storageReady || busy} onClick={() => { void closeCodexEnvironment(); }}>关闭环境</button>}
      <button type="button" className="ai-pi-conn-pill" title={`连接状态：${connLabel}，点击刷新同步`} onClick={() => workspaceRef.current?.reconnect()}>
        <i aria-hidden="true" />
        <span>{connLabel}</span>
      </button>
    </div>
  ) : undefined;
  const headerKey = detail && !frozen ? `${connLabel}:${status?.targetAgentLabel ?? ""}:${status?.hasRunningBash ? 1 : 0}` : "";
  const shared = useConversationSurface("agent", { title: detail?.session.title || "新对话", titleBadge: isCodexSession ? "Codex" : undefined, selectedId: sessionId,
    entries: sessions.map(item => ({ id: item.id, title: item.title, badge: item.engine === "codex" ? "Codex" : undefined, updatedAt: item.updatedAt, status: stateLabel(item.latestOperationStatus ?? item.status) })),
    canNew: canWrite && storageReady && !busy && !pending.some(item => item.kind === "create"), busy,
    loading, hasMore: hasMoreSessions && listLimit < 100, headerKey, headerSlot,
    // The real "新建对话" button (AiConversationShell) always creates with
    // whatever engine is currently picked in newMenu below -- same selector,
    // same state, as the component's own aside (which is hidden here, see
    // app/ai-pi-agent.css:126). This picker only ever affects a session that
    // does not exist yet, so it is disabled once sessionId is set (C4
    // pre-warm, batch item): without this, changing it after pre-warm has
    // already created (and thus fixed the engine of) the current draft's
    // session would look like it retargets that session, but silently has
    // no effect -- same as it already had no effect on any other existing
    // session, just newly reachable mid-draft now that pre-warm can create
    // one before the user sends.
    newMenuKey: newSessionEngine,
    newMenu: <SearchableSelect ariaLabel="新任务引擎" className="ai-pi-new-session-engine" value={newSessionEngine} onChange={value => setNewSessionEngine(value === "codex" ? "codex" : "pi")} disabled={!!sessionId} options={[{ value: "pi", label: "Pi（默认）" }, { value: "codex", label: "Codex（试点）" }]} />,
    onNew: () => { void createSession(newSessionEngine); }, onOpen: selectSession,
    onRename: renameSession, onSearch: q => setServerSearch(q),
    onMore: () => setListLimit(value => Math.min(100, value + 30)), onRefresh: () => setRevision(value => value + 1),
    onDetails: () => setDetailsOpen(value => !value) });
  const visibleProcess = shared ? process.filter(item => item.type !== "session_created") : process;
  const piComposerEditable = canWrite && !frozen && !busy && !currentPending;
  // Codex sessions never offer /skill triggers (contract 5.2: Codex has no
  // skill selection at all); @-mentions are plain text templates, unrelated
  // to skills, and stay available.
  const rawPiTrigger = !mentionDismissed && piComposerEditable ? detectComposerTrigger(draft) : null;
  const activePiTrigger = isCodexSession && rawPiTrigger?.trigger === "/" ? null : rawPiTrigger;
  const dismissPiMention = () => {
    setMentionDismissed(true);
    setMentionIndex(0);
    setDraft(cur => /^\/(技能)?\s*$/.test(cur) ? "" : cur);
  };
  const applyPiSuggestion = (item: ComposerSuggestion, startIndex: number) => {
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
    if (item.apply.kind === "replace") setDraft(item.apply.text);
    else if (item.apply.kind === "insert") setDraft(`${draft.slice(0, startIndex)}${item.apply.text} `);
    draftInputRef.current?.focus();
  };
  const triggerSlashSkill = () => {
    if (activePiTrigger?.trigger === "/") {
      dismissPiMention();
      return;
    }
    setDraft("/技能");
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
          <button type="button" className="ai-secondary-link" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>
            或先创建一个空白任务环境
          </button>
        </div>
      )}
    </div>
  ) : undefined;

  return <section ref={rootRef} className={`ai-workbench ai-pi${embedded ? " ai-pi-embedded" : ""} ${shared ? "ai-conversation-controller" : ""} ${detailsOpen ? "is-details-open" : ""}`} aria-label="Pi Agent 工作区">
    {!shared && <header className="ai-workbench-top"><div><strong>小特 · 智能体</strong><span className="ai-workbench-subtitle">技能 · 数据 · 持久执行环境</span></div><button type="button" className="ai-workbench-text" onClick={() => setRevision(value => value + 1)}>刷新</button></header>}
    <div className="ai-workbench-layout">
      <aside className="ai-workbench-history" aria-label="执行环境">
        <div className="ai-pi-new-session-row">
          <button type="button" className="ai-workbench-new" onClick={() => { void createSession(newSessionEngine); }} disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")}>＋ 新建任务</button>
          <SearchableSelect ariaLabel="新任务引擎" className="ai-pi-new-session-engine" value={newSessionEngine} onChange={value => setNewSessionEngine(value === "codex" ? "codex" : "pi")} disabled={!!sessionId} options={[{ value: "pi", label: "Pi（默认）" }, { value: "codex", label: "Codex（试点）" }]} />
        </div>
        <div className="ai-workbench-history-title">任务记录 <small>{sessions.length}</small></div>
        <label className="ai-workbench-search"><input aria-label="搜索已加载任务标题" placeholder="搜索任务标题" value={sessionQuery} onChange={event => setSessionQuery(event.target.value)} /></label>
        <div className="ai-workbench-history-list">{sessions.filter(item => item.title.toLowerCase().includes(sessionQuery.toLowerCase())).map(item => <div key={item.id} className={`ai-workbench-history-row ${item.id === sessionId ? "is-selected" : ""}`}><button type="button" disabled={busy} onClick={() => selectSession(item.id)}><span><strong>{item.engine === "codex" && <span className="ai-pi-engine-badge">Codex</span>}{item.title || "未命名任务"}</strong><small>{stateLabel(item.latestOperationStatus ?? item.status)}</small></span></button></div>)}{!sessions.length && <p>{loading ? "正在加载…" : "暂无记录，发送任务后自动创建。"}</p>}</div>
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
              <span>{canAttachFile ? "支持图片（大图自动压缩）与常见表格/文档，单文件 ≤ 512 KiB" : "请先等待当前任务结束或新建对话后再拖入"}</span>
            </div>
          </div>
        )}
        {!shared && <div className="ai-workbench-conversation-title ai-pi-conversation-meta"><h2>{isCodexSession && <span className="ai-pi-engine-badge">Codex</span>}{detail?.session.title || "新建智能体任务"}</h2>{detail && <span>{stateLabel(displayStatus)} · 环境代际 {detail.session.epoch} / {detail.session.generation} · {currentScope ? (Object.entries(currentScope).map(([key, values]) => `${({ warehouses: "仓库", channels: "渠道", platforms: "平台" } as Record<string, string>)[key]}：${values.join("、") || "未选择"}`).join("；")) : "当前账号授权范围"}</span>}</div>}
        {detail && (!shared || detail.session.shopSelection) && <div className={`ai-pi-shop-current${detail.session.shopSelection ? " is-restricted" : ""}`}>{detail.session.shopSelection ? `仅该店：${detail.session.shopSelection.platform} / ${detail.session.shopSelection.shop}` : "当前环境未限定店铺，查询仍受账号数据权限约束"}</div>}
        {!!detail?.operations[0]?.skills?.length && <p className="ai-workbench-subtitle ai-pi-loaded-skills" role="status">本轮技能{detail.operations[0].skillsLoaded ? "已加载" : "等待加载"}：{detail.operations[0].skills.map(skill => `${skill.id} v${skill.version}`).join("、")}</p>}
        {error && <div className="ai-workbench-feedback is-error" role="alert">{error}</div>}
        {notice && <div className="ai-workbench-feedback" role="status">{notice}</div>}
        {frozen && (
          budgetExceeded ? (
            <div className="ai-workbench-feedback is-error ai-pi-frozen-banner" role="alert">
              <span>对话上下文超过模型配置预算（工具定义与查询结果超出「上下文窗口 − 最大输出预留」），执行已暂停。请新建对话缩小查询范围，或在模型配置中调大「上下文窗口」/ 调小「最大输出 Token」。</span>
              <span className="ai-pi-frozen-actions">
                {nav.canManage && nav.openView && <button type="button" className="ai-workbench-text" onClick={() => nav.openView?.("management")}>去模型配置</button>}
                {isCodexSession && <button type="button" className="ai-workbench-text ai-pi-close-env" disabled={!canWrite || !storageReady || busy} onClick={() => { void closeCodexEnvironment(); }}>关闭环境</button>}
                <button type="button" className="ai-vision-switch-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>新建对话</button>
              </span>
            </div>
          ) : (
            <div className="ai-workbench-feedback is-error ai-pi-frozen-banner" role="alert">
              <span>{piFailureLabel(frozenErrorCode) ?? "当前环境因权限变化或未知结果被冻结，不能继续执行。"}{detail?.session.status === "unknown" || detail?.operations.some(operation => operation.status === "unknown") ? "请先核实原操作，不要重发原任务。" : "请创建新对话，并重新选择当前授权范围。"}</span>
              <span className="ai-pi-frozen-actions">
                {isCodexSession && <button type="button" className="ai-workbench-text ai-pi-close-env" disabled={!canWrite || !storageReady || busy} onClick={() => { void closeCodexEnvironment(); }}>关闭环境</button>}
                <button type="button" className="ai-vision-switch-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>新建对话</button>
              </span>
            </div>
          )
        )}
        {currentPending && <div className="ai-workbench-feedback" role="status">原请求正在核实中。请使用刷新记录查看；当前任务暂不接收新消息。</div>}
        {detail && !frozen && !isCodexSession && (!shared || latest?.status === "succeeded") && <AiPiSkillDistillation key={`${storageKey}:${sessionId}`} operations={detail.operations} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} models={models} />}
        {detail && !frozen && <AiPiWorkspace ref={workspaceRef} sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} active={active} panel={shared ? "chat" : panel} onPanel={next => setPanel(shared ? "chat" : next)} onEditorText={value => { setDraft(value); setPanel("chat"); }} onModelChange={setModelId} onDraftSettled={clearSubmittedDraft} onStatus={setPiStatus} onOpenSession={selectSession} models={models} files={detail.files} parentSkills={latest?.skills} businessIntents={latest?.businessIntents} hideTopBar={shared} hideDiagnostics={shared || isCodexSession} />}
        {detail && !isCodexSession && <AiPiBusinessActions sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !forbidden && !["frozen", "revoked"].includes(detail.session.status)} />}
        <div className="ai-workbench-scroll" hidden={!shared && panel !== "chat"} ref={scroll}
          onWheel={event => { if (event.deltaY < 0) pinned.current = false; }}
          onTouchMove={() => { pinned.current = false; }}
          onPointerDown={() => { pointerScrolling.current = true; }} onPointerUp={() => { pointerScrolling.current = false; }} onPointerCancel={() => { pointerScrolling.current = false; }} onPointerLeave={() => { pointerScrolling.current = false; }}
          onKeyDown={event => { if (["ArrowUp", "PageUp", "Home"].includes(event.key)) pinned.current = false; if (event.key === "End") pinned.current = true; }}
          onScroll={() => { const element = scroll.current; if (element?.clientHeight) { if (element.scrollHeight - element.scrollTop - element.clientHeight < 80) pinned.current = true; else if (pointerScrolling.current) pinned.current = false; } }}><div className="ai-workbench-messages" ref={messageBody}>
          {isBlank && <div className="ai-workbench-empty ai-empty-hero ai-pi-empty"><span className="ai-workbench-brand"><Icon name="spark" /></span><h3>交给我来分步完成</h3><p>描述复杂分析任务或拖入表格文件，系统会自动准备运行环境并输出报告或表格。</p>{!shared && !detail && <button type="button" className="ai-pi-empty-new-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>或先创建一个空白任务环境</button>}</div>}
          {!shared && !detail && detailsOpen && <div className="ai-workbench-feedback" role="status">尚未创建环境：已选模型 {selectedPiModel?.name || "未选择"}、技能 {skillRefs.length} 项、权限 {AGENT_PERM_LABELS[effectivePerm]}。直接发送任务将自动创建环境。</div>}
          {messages.map(item => <article key={item.eventSeq} ref={item.eventSeq === finalAnswerSeq ? lastAnswer : undefined} className={`ai-workbench-message ai-workbench-${item.type === "user_message" ? "user" : "assistant"}`}>
            {item.type === "assistant_message" && <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · 智能体</strong></div>}
            <div className="ai-workbench-message-content">{item.type === "user_message" ? <p>{eventText(item)}</p> : <><AiMarkdown content={eventText(item)} /><div className="ai-workbench-message-actions"><button type="button" className="ai-workbench-text" onClick={() => { void navigator.clipboard.writeText(eventText(item)).then(() => setCopiedSeq(item.eventSeq)).catch(() => undefined); }}><Icon name={copiedSeq === item.eventSeq ? "check" : "copy"} /><span>{copiedSeq === item.eventSeq ? "已复制" : "复制"}</span></button></div></>}</div>
          </article>)}
          {liveText && <article className="ai-workbench-message ai-workbench-assistant" aria-live="polite"><div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · 智能体</strong><span className="ai-workbench-stage"><i className="ai-workbench-spinner" />正在执行</span></div><div className="ai-workbench-message-content"><AiMarkdown content={liveText} partial /><span className="ai-workbench-cursor" /></div></article>}
          {latest?.status === "succeeded" && !frozen && <div className="ai-pi-completed" role="status"><strong>任务已完成</strong><button type="button" className="ai-workbench-text" disabled={finalAnswerSeq === undefined} onClick={() => lastAnswer.current?.scrollIntoView({ block: "start" })}>{finalAnswerSeq === undefined ? eventsCaughtUp ? "本轮未返回正文" : "正在恢复结果…" : "跳至结论"}</button>{completedFiles.map(file => <a key={file.id} href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`} download>{file.fileName}</a>)}</div>}
          {!!visibleProcess.length && <details className="ai-workbench-execution"><summary>执行步骤 ({visibleProcess.length})</summary><ol className="ai-pi-events">{visibleProcess.map(item => <li key={item.eventSeq}><strong>#{item.eventSeq} {({ status: "状态", tool_start: "工具开始", tool_end: "工具完成", error: "执行异常", file_ready: "文件就绪", usage: "用量", notice: "提示", reasoning_summary: "思考摘要", subagent: "子代理" } as Record<string, string>)[item.type] || item.type}</strong><PiProcessEntry item={item} isCodex={isCodexSession} /></li>)}</ol></details>}
          {!!detail?.files.length && <section className="ai-pi-files" aria-label="附件与产物"><h3>附件与产物</h3>{detail.files.map(file => <div key={file.id}><a href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`} download>{file.fileName}</a><small>{file.direction === "input" ? "上传" : "产物"} · {file.sizeBytes.toLocaleString()} 字节</small>{file.direction === "input" && <label><input type="checkbox" checked={fileIds.includes(file.id)} disabled={!writable || active || attachmentEnvironmentChanged} onChange={() => setFileIds(items => items.includes(file.id) ? items.filter(id => id !== file.id) : [...items, file.id])} />本轮使用</label>}<details><summary>来源清单与校验</summary><pre>{safeManifest(file.manifest)}</pre><code>SHA-256: {file.sha256}</code></details></div>)}</section>}
        </div></div>
        <form className="ai-pi-composer" hidden={!shared && panel !== "chat"} onSubmit={event => { void send(event); }}>
          <input ref={imageInput} type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple hidden onChange={event => { void upload(event); }} />
          <input ref={fileInput} type="file" multiple hidden onChange={event => { void upload(event); }} />
          <AiConversationComposer
            dragActive={dragActive}
            options={activePiTrigger ? <ComposerSuggestionMenu draft={draft} extraSkills={skills} activeIndex={mentionIndex} onSelect={applyPiSuggestion} onDismiss={dismissPiMention} /> : undefined}
            context={!!(skillRefs.length || fileIds.length || stagedFiles.length) && <div className="ai-composer-tray">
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
                      <button type="button" className="ai-composer-image-remove" aria-label={`移除暂存附件 ${item.fileName}`} onClick={() => setStagedFiles(items => items.filter(x => x.id !== item.id))}>×</button>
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
              {(skillRefs.length > 0 || fileIds.some(id => !filePreviews[id]) || stagedFiles.some(f => !f.previewUrl)) && (
                <div className="ai-composer-selection" aria-label="本轮已选内容">
                  {skillRefs.map(ref => <button type="button" key={ref.id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setSkillRefs(items => items.filter(item => !sameSkill(item, ref)))}>{skills.find(skill => sameSkill(skill, ref))?.name ?? ref.id} · 包 {ref.packageVersion}{skills.some(skill => sameSkill(skill, ref) && selectableSkill(skill)) ? "" : " · 已变更或撤回"} ×</button>)}
                  {stagedFiles.filter(f => !f.previewUrl).map(item => <button type="button" key={item.id} className="ai-composer-chip-btn" onClick={() => setStagedFiles(items => items.filter(x => x.id !== item.id))}>{item.fileName}（待上传） ×</button>)}
                  {fileIds.filter(id => !filePreviews[id]).map(id => <button type="button" key={id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setFileIds(ids => ids.filter(value => value !== id))}>{detail?.files.find(file => file.id === id)?.fileName || "附件"} ×</button>)}
                </div>
              )}
            </div>}
            input={<textarea ref={draftInputRef} id="pi-agent-prompt" aria-label="智能体任务" value={draft} onChange={event => { setDraft(event.target.value); setMentionDismissed(false); setMentionIndex(0); }} onPaste={handlePaste} placeholder={isCodexSession ? "描述需要分步执行的任务…  @ 引用数据" : "描述需要分步执行的任务…  输入 /技能 调用技能，@ 引用数据"} rows={1} maxLength={200000} disabled={!canWrite || frozen || busy || currentPending} onKeyDown={event => {
              if (activePiTrigger) {
                if (event.key === "Escape") { event.preventDefault(); dismissPiMention(); return; }
                if (event.key === "ArrowDown") { event.preventDefault(); setMentionIndex(i => i + 1); return; }
                if (event.key === "ArrowUp") { event.preventDefault(); setMentionIndex(i => i - 1); return; }
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  const option = document.querySelector<HTMLButtonElement>(".ai-composer-mentions [aria-selected='true']");
                  if (option) { event.preventDefault(); option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })); return; }
                }
              }
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && !event.repeat) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); }
            }} />}
            tools={<>
              <ComposerAttachControls
                canAttachImage={canAttachFile}
                canAttachFile={canAttachFile}
                imageTitle="添加图片（支持拖拽或粘贴，大图自动压缩）"
                fileTitle="添加文件（支持 Excel / CSV / 文档，单文件 ≤ 512 KiB）"
                onPickImage={() => imageInput.current?.click()}
                onPickFile={() => fileInput.current?.click()}
              />
              {composerModeControl}
              {!isCodexSession && <button type="button" className={`ai-composer-trigger${activePiTrigger?.trigger === "/" ? " is-active" : ""}`} data-slash-trigger="true" aria-expanded={activePiTrigger?.trigger === "/"} title="点击打开或关闭 /技能 快捷菜单" disabled={!canWrite || frozen || busy || currentPending} onClick={triggerSlashSkill}>
                <span>/技能</span>
              </button>}
              {permissionControl}
            </>}
            actions={<>
              <span className={`ai-context-meter${shownPiCtxPercent >= 80 ? " is-high" : ""}`} title={`当前任务估算上下文占用约 ${shownPiCtxPercent}%`}>
                上下文 {shownPiCtxPercent}%
              </span>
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
                  //
                  // G4 (reviewer finding): gated on `hasPromptOperation`, not
                  // `detail?.operations.length` -- a pre-warmed session's
                  // own silent "tree" control already creates a
                  // workspace:init PiOperation before the user ever sends a
                  // real prompt, so `operations.length` alone can no longer
                  // tell "never prompted yet" apart from "already running".
                  // That distinction matters here because pi_workspace.py's
                  // own needs_init check forces a full _create_environment
                  // rebuild for every idle model_set call regardless of
                  // whether an operation already exists -- changing the
                  // model before the first prompt must stay purely local
                  // (exactly like it already was before any operation
                  // existed at all), not pay for a rebuild of an environment
                  // the user has not actually used yet.
                  if (!isCodexSession && hasPromptOperation && workspaceRef.current && !frozen) { void workspaceRef.current.submit("model_set", { modelId: value }).then(ok => { if (ok) setModelId(value); }); } else setModelId(value);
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
                  //
                  // G4 (reviewer finding): gated on `hasPromptOperation`
                  // instead of the bare `status` truthiness check -- `status`
                  // (piStatus) already reflects the native workspace state
                  // once AiPiWorkspace is mounted and polling, which is true
                  // for a pre-warmed session (zero prompts) just as much as
                  // for one mid-conversation. Submitting thinking_set before
                  // any prompt exists would bind workspace.model_id early
                  // for no reason; staying local until the first prompt
                  // keeps this change free, exactly like model_set above.
                  if (hasPromptOperation && level && !isCodexSession) void workspaceRef.current?.submit("thinking_set", { level });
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
                {/* S5 (reviewer finding): while `prewarming` is true the send
                    button stays disabled (already covered by `writable`
                    folding in `!prewarming`) but shows "环境准备中" instead of
                    the generic disabled look, so the user understands why
                    Enter/click currently does nothing rather than assuming
                    it is broken. Typing itself stays enabled throughout --
                    only this button and its own label change. */}
                <button type="submit" className="ai-workbench-send" aria-label={prewarming ? "环境准备中" : "发送任务"} title={prewarming ? "环境准备中，请稍候再发送" : "发送任务（Enter）"} disabled={!writable || (!draft.trim() && !stagedFiles.length) || !modelId || (!active && staleSkillSelection)}>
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
              <button type="button" className="ai-workbench-text" disabled={!writable || active} onClick={() => { void createSession(); setDetailsOpen(false); }}>新建空白对话</button>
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
