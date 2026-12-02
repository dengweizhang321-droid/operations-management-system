"use client";

import { piLiveText } from "@/lib/ai/pi-live-text";

import { useCallback, useEffect, useRef, useState, type ChangeEvent, type ClipboardEvent, type DragEvent, type FormEvent, type ReactNode } from "react";
import type { AppCurrentUser } from "./shell/view-contract";
import { SearchableSelect } from "./ui/searchable-select";
import { AiMarkdown } from "./ai-chat-workbench";
import AiPiBusinessActions, { piBusinessChoices } from "./ai-pi-business-actions";
import AiPiWorkspace, { commandFromDraft, type PiComposerStatus, type WorkspaceHandle, type WorkspacePanel } from "./ai-pi-workspace";
import { ComposerOptions, ComposerPopover, Icon, thinkingLabel } from "./ai-composer-controls";
import { AiConversationComposer, useConversationSurface } from "./ai-conversation-shell";
import { bytesToBase64, extractClipboardImages, formatAttachmentSize, hasFileTransfer, isImageFile, prepareImageAttachment } from "./ai-image-attachments";
import { ComposerSuggestionMenu, detectComposerTrigger, type ComposerSuggestion } from "./ai-composer-mentions";
import AiPiSkillDistillation from "./ai-pi-skill-distillation";

type PiShopSelection = { platform: "京东" | "天猫"; shop: string };
type PiSession = { id: string; title: string; status: string; latestOperationStatus?: string; epoch: number; generation: number; scope?: PiScope; shopSelection?: PiShopSelection | null; activeOperationId?: string | null; createClientRequestId?: string; updatedAt: string };
type PiOperation = { id: string; clientRequestId?: string; status: string; kind: string; errorCode?: string; modelId?: string; modelVersion?: number; skills?: { id: string; version: string; packageVersion?: string; sha256: string }[]; skillsLoaded?: boolean; businessIntents?: { actionId: string; actionType: string; expiresAt?: string }[] };
type PiFile = { id: string; operationId?: string; clientRequestId?: string; fileName: string; mimeType: string; sizeBytes: number; sha256: string; direction: string; manifest?: unknown };
export type PiEvent = { eventSeq: number; type: string; operationId: string; data: Record<string, unknown>; createdAt: string };
type PiSkillRef = { id: string; packageVersion: string; sha256: string };
type PiSkill = PiSkillRef & { name: string; description: string; status: string; reason?: string; version: string };
const skillRef = ({ id, packageVersion, sha256 }: PiSkillRef): PiSkillRef => ({ id, packageVersion, sha256 });
const sameSkill = (a: PiSkillRef, b: PiSkillRef) => a.id === b.id && a.packageVersion === b.packageVersion && a.sha256 === b.sha256;
const selectableSkill = (skill: PiSkill) => ["enabled", "ready", "available"].includes(skill.status);
type PiModel = { id: string; name: string; modelName: string; isDefault?: boolean; supportedThinkingLevels?: string[] };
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
export function reconcilePiPending(pending: PiPending[], detail: PiDetail) {
  return pending.filter(item => !(
    item.kind === "create" && detail.session.createClientRequestId === item.clientRequestId
    || item.sessionId === detail.session.id && detail.operations.some(op => op.clientRequestId === item.clientRequestId)
    || item.sessionId === detail.session.id && detail.files.some(file => file.clientRequestId === item.clientRequestId)
    || item.sessionId === detail.session.id && detail.controlRequests?.some(control => control.clientRequestId === item.clientRequestId && control.status === "completed")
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

export default function AiPiAgentView({ currentUser, initialContextPrompt = "", embedded = false, composerModeControl }: { currentUser: AppCurrentUser | null; initialContextPrompt?: string; embedded?: boolean; composerModeControl?: ReactNode }) {
  const canWrite = !!currentUser && currentUser.role !== "viewer";
  const storageKey = `ai-pi-v1:${currentUser?.email ?? "anonymous"}`;
  const [sessions, setSessions] = useState<PiSession[]>([]);
  const [listLimit, setListLimit] = useState(30);
  const [hasMoreSessions, setHasMoreSessions] = useState(false);
  const [sessionId, setSessionId] = useState("");
  const selectedRef = useRef("");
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
  const [shopPlatform, setShopPlatform] = useState<"京东" | "天猫">("京东");
  const [shopName, setShopName] = useState("");
  const [pending, setPending] = useState<PiPending[]>([]);
  const pendingRef = useRef<PiPending[]>([]);
  const submittedMessages = useRef<Record<string, string>>({});
  const clearSubmittedDraft = useCallback((text: string) => setDraft(value => value.trim() === text.trim() ? "" : value), []);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const abortInFlight = useRef(false);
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
  const dragDepthRef = useRef(0);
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
  useEffect(() => { pinned.current = true; }, [sessionId]);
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
  const selectSession = useCallback((id: string) => {
    if (id === selectedRef.current) return;
    generation.current++;
    parametersRestoredRef.current = "";
    selectedRef.current = id;
    setSessionId(id); setBusinessActions([]); setDetail(null); setEvents([]); setFileIds([]); setSkillRefs([]); setScope({ warehouses: "", channels: "", platforms: "" }); setShopName(""); setForbidden(false); setError("");
    try { localStorage.setItem(`${storageKey}:session`, id); } catch { /* Reads remain available. */ }
  }, [storageKey]);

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
        const remaining = reconcilePiPending(pendingRef.current, snapshot);
        if (remaining.length !== pendingRef.current.length) persistPending(remaining);
        setEvents(items => mergePiEvents(environmentChanged ? [] : items, page.items));
        setEventsCaughtUp(!page.hasMore);
        cursor = Math.max(cursor, ...page.items.map(item => item.eventSeq));
        setError("");
        timer = setTimeout(() => { void refresh(); }, page.hasMore ? 100 : 2500);
      } catch (cause) {
        if (controller.signal.aborted || generation.current !== currentGeneration) return;
        setError(cause instanceof Error ? cause.message : "读取环境失败。");
        if (cause instanceof PiRequestError && cause.status === 403) { setForbidden(true); setDetail(null); setEvents([]); setFileIds([]); setDraft(""); setScope({ warehouses: "", channels: "", platforms: "" }); setShopName(""); return; }
        timer = setTimeout(() => { void refresh(); }, 5000);
      }
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [sessionId, revision, persistPending, clearSubmittedDraft]);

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
  const writable = canWrite && storageReady && !busy && !currentPending && !frozen;
  const currentScope = detail?.session.scope ?? allowedScope;
  const desiredScope = piScopeFromDraft(scope, currentScope);
  const scopeChanged = desiredScope !== undefined && (["warehouses", "channels", "platforms"] as const).some(key => JSON.stringify(desiredScope[key]) !== JSON.stringify(currentScope?.[key] ?? []));
  const shopSelection = shopName.trim() ? { platform: shopPlatform, shop: shopName.trim() } : undefined;
  const shopChanged = shopSelection !== undefined && (shopSelection.platform !== detail?.session.shopSelection?.platform || shopSelection.shop !== detail?.session.shopSelection?.shop);
  const attachmentEnvironmentChanged = scopeChanged || shopChanged;

  const mutate = async <T,>(kind: PiPending["kind"], path: string, payload: Record<string, unknown>): Promise<T | null> => {
    if (busyRef.current || !storageReady || !canWrite) return null;
    busyRef.current = true; setBusy(true); setError("");
    const intent: PiPending = { clientRequestId: crypto.randomUUID(), sessionId: kind === "create" ? "" : selectedRef.current, kind };
    let persisted = false;
    try {
      // Persist before POST. Reload and reconnect only perform GET; an unknown POST is never replayed.
      persistPending([...pendingRef.current, intent]); persisted = true;
      if (kind === "message" && typeof payload.message === "string") submittedMessages.current[intent.clientRequestId] = payload.message;
      const result = await piJson<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ ...payload, clientRequestId: intent.clientRequestId }) });
      if (kind === "create" || kind === "file") persistPending(pendingRef.current.filter(item => item.clientRequestId !== intent.clientRequestId));
      return result;
    } catch (cause) {
      if (!persisted) { setStorageReady(false); setError("无法持久化请求凭据，未发送。请恢复本机存储后再操作。"); }
      else if (cause instanceof PiRequestError && cause.status >= 400 && cause.status < 500) {
        delete submittedMessages.current[intent.clientRequestId];
        persistPending(pendingRef.current.filter(item => item.clientRequestId !== intent.clientRequestId));
        setError(cause.message);
      }
      else setError(`${cause instanceof Error ? cause.message : "请求失败。"} 请求已保留，请只读刷新核实原结果；不要重复提交。`);
      return null;
    } finally { busyRef.current = false; setBusy(false); setRevision(value => value + 1); }
  };
  const createSession = async () => {
    if (pendingRef.current.some(item => item.kind === "create")) { setError("新建环境的结果尚未核实，请先刷新环境列表。"); return; }
    const result = await mutate<{ session: PiSession }>("create", "sessions", frozen ? {} : { scope: piScopeFromDraft(scope, allowedScope), shopSelection });
    if (result) { selectSession(result.session.id); setNotice("新环境已创建。请填写本轮任务。"); }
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
  const send = async (event: FormEvent) => {
    event.preventDefault();
    const submitted = draft.trim() || (stagedFiles.length ? "请查看并分析附带的文件" : "");
    if (!writable || !submitted || !modelId) return;
    let id = sessionId;
    let uploadedIds = [...fileIds];
    if (!detail) {
      if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
      const title = Array.from(submitted).slice(0, 40).join("") || "新对话";
      const created = await mutate<{ session: PiSession }>("create", "sessions", { title, scope: piScopeFromDraft(scope, allowedScope), shopSelection });
      if (!created) return;
      id = created.session.id;
      selectSession(id);
      if (stagedFiles.length) {
        const nextIds: string[] = [];
        const previews: Record<string, string> = {};
        for (const item of stagedFiles) {
          const uploaded = await mutate<{ file: PiFile }>("file", `sessions/${encodeURIComponent(id)}/files`, { fileName: item.fileName, mimeType: item.mimeType, base64: item.base64 });
          if (!uploaded) return;
          nextIds.push(uploaded.file.id);
          if (item.previewUrl) previews[uploaded.file.id] = item.previewUrl;
        }
        uploadedIds = nextIds;
        setStagedFiles([]);
        setFilePreviews(cur => ({ ...cur, ...previews }));
      }
      const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
      if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setNotice("已自动创建 Agent 环境并接收任务，执行过程由服务端持续保存。"); }
      return;
    }
    const command = commandFromDraft(submitted);
    const targetAgentId = workspaceRef.current?.targetAgentId;
    if (command || active || targetAgentId) {
      const target = workspaceRef.current?.targetAgent;
      if (targetAgentId && (!target || ["unknown", "frozen", "canceling", "closed"].includes(target.status))) { setError("目标代理状态尚未就绪，请核实原代理记录。"); return; }
      const controlCommand = command?.command ?? (targetAgentId ? piTargetMessageCommand(target, queueMode) : queueMode);
      const success = await workspaceRef.current?.submit(controlCommand, command?.payload ?? { message: submitted, ...(targetAgentId ? controlCommand === "agent_follow_up" ? { agentId: targetAgentId } : { targetAgentId } : {}) }, submitted);
      if (success && selectedRef.current === id) { clearSubmittedDraft(submitted); setNotice(command ? "命令已登记，请查看对应 bash 回执。" : "插话已登记；模型实际处理状态见控制回执。"); }
      return;
    }
    if (staleSkillSelection) { setError("所选 Pi 技能包版本已变更或撤回，请移除旧选择或选择当前审核版本。"); return; }
    const result = await mutate("message", `sessions/${encodeURIComponent(id)}/messages`, { message: submitted, modelId, skillRefs, scope: desiredScope, shopSelection, fileIds: uploadedIds, ...(businessActions.length ? { businessExecution: { allowedActions: businessActions } } : {}) });
    if (result && selectedRef.current === id) { setDraft(""); setFileIds([]); setBusinessActions([]); setNotice("任务已接收，执行过程由服务端持续保存。"); }
  };
  const abort = async () => {
    if (!canWrite || !active || busy || frozen || abortInFlight.current || pendingRef.current.some(item => item.sessionId === sessionId && item.kind === "abort")) return;
    abortInFlight.current = true; setBusy(true);
    try { await workspaceRef.current?.submit("clear_queue"); await mutate("abort", `sessions/${encodeURIComponent(sessionId)}/abort`, {}); }
    finally { abortInFlight.current = false; setBusy(false); }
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
  const liveText = latest?.status === "running" ? piLiveText(events, latest.id) : "";
  const process = events.filter(item => !["user_message", "assistant_message", "text_delta", "provider_text_delta", "provider_text_end"].includes(item.type));
  const completedFiles = latest?.status === "succeeded" ? detail?.files.filter(file => file.operationId === latest.id && file.direction === "output") ?? [] : [];
  const displayStatus = frozen ? detail?.operations.some(op => op.status === "unknown") ? "unknown" : detail?.session.status ?? "frozen" : latest?.status ?? detail?.session.status ?? "idle";
  const finalAnswerSeq = eventsCaughtUp ? messages.filter(item => item.type === "assistant_message" && item.operationId === latest?.id).at(-1)?.eventSeq : undefined;
  const rootRef = useRef<HTMLElement>(null);
  const [piStatus, setPiStatus] = useState<PiComposerStatus | null>(null);
  // Fallback for steps that need the existing confirmation flow: reveal the original folded section.
  const openSection = (name: "mode" | "thinking") => {
    setDetailsOpen(true);
    window.requestAnimationFrame(() => {
      const element = rootRef.current?.querySelector<HTMLDetailsElement>(`[data-pi-section="${name}"]`);
      if (!element) return;
      element.open = true; element.scrollIntoView({ block: "nearest" }); element.querySelector("summary")?.focus();
    });
  };
  const status = detail && !frozen ? piStatus : null;
  const thinkingLevels = status?.supported ?? [];
  const requestedThinking = status?.requested && thinkingLevels.includes(status.requested) ? status.requested : "";
  const modeValue = !status?.mode ? "—" : status.transition && status.transition !== "stable" ? "切换中" : status.mode === "plan" ? "计划后确认" : "授权内执行";
  const thinkingControl = <ComposerPopover label="思考" value={requestedThinking ? thinkingLabel(requestedThinking) : "默认"} icon={<Icon name="think" />} disabled={!writable || !status} title="思考强度" align="right" wide>
    {close => <>
      <h4>思考强度</h4>
      {thinkingLevels.length ? <ComposerOptions label="思考强度" value={requestedThinking} options={thinkingLevels.map(level => ({ value: level, label: thinkingLabel(level) }))}
        onSelect={level => { void workspaceRef.current?.submit("thinking_set", { level }); close(); }} /> : <p className="ai-composer-note">当前模型没有可调档位，沿用模型配置。</p>}
      <p className="ai-composer-note">请求档：{status?.requested ? thinkingLabel(status.requested) : "未记录"}；实际档：{status?.effective ? thinkingLabel(status.effective) : "未确认"}；待生效：{status?.pending && status.pending !== "无" ? thinkingLabel(status.pending) : "无"}。在安全点生效，不显示私有思考。</p>
      <div className="ai-composer-pop-foot"><span>更多会话历史操作在“会话与运行”</span><button type="button" onClick={() => { close(); openSection("thinking"); }}>打开 ›</button></div>
    </>}
  </ComposerPopover>;
  const permissionControl = <ComposerPopover label="权限" value={modeValue} icon={<Icon name="shield" />} disabled={!writable || !status} title="本对话执行权限" align="right" wide>
    {close => <>
      <h4>本对话执行权限</h4>
      <ComposerOptions label="执行权限" value={status?.mode ?? ""}
        options={[
          { value: "plan", label: "计划后确认", hint: "计划模式：先形成计划，经你确认后才执行", disabled: !status?.mode || status.transition !== "stable" || status.mode === "plan" },
          { value: "execute", label: "授权内执行", hint: "执行模式：在账号授权范围内执行已批准的计划；切换须在“执行模式与计划”中确认当前计划", disabled: status?.mode === "execute" },
        ]}
        onSelect={value => {
          if (value === "plan") void workspaceRef.current?.submit("mode_set", { mode: "plan", modeRevision: status?.modeRevision, treeVersion: status?.treeVersion });
          else openSection("mode");
          close();
        }} />
      <div className="ai-composer-pop-foot"><span>所有模式都不超出账号数据范围</span><button type="button" onClick={() => { close(); openSection("mode"); }}>执行模式与计划 ›</button></div>
    </>}
  </ComposerPopover>;
  const headerSlot = detail && !frozen ? (
    <div className="ai-pi-header-inline">
      <nav aria-label="工作区面板" className="ai-pi-header-tabs">
        {([["chat", "对话"], ["files", "文件"], ["terminal", "终端"]] as const).map(([id, name]) => (
          <button type="button" key={id} aria-current={panel === id ? "page" : undefined} className={panel === id ? "active" : ""} onClick={() => setPanel(id)}>{name}</button>
        ))}
      </nav>
      {status?.targetAgentLabel && <span className="ai-pi-header-target">目标：{status.targetAgentLabel}</span>}
      {status?.hasRunningBash && <button type="button" className="ai-workbench-text" disabled={!writable || busy} onClick={() => { void workspaceRef.current?.submit("abort_bash"); }}>停止 bash</button>}
      <button type="button" className="ai-pi-header-reconnect" title={`环境：${status?.workspaceStatus || "连接中"}，点击重新连接`} onClick={() => workspaceRef.current?.reconnect()}>重新连接</button>
    </div>
  ) : undefined;
  const headerKey = detail && !frozen ? `${panel}:${status?.workspaceStatus ?? ""}:${status?.targetAgentLabel ?? ""}:${status?.hasRunningBash ? 1 : 0}` : "";
  const shared = useConversationSurface("agent", { title: detail?.session.title || "新对话", selectedId: sessionId,
    entries: sessions.map(item => ({ id: item.id, title: item.title, updatedAt: item.updatedAt, status: stateLabel(item.latestOperationStatus ?? item.status) })),
    canNew: canWrite && storageReady && !busy && !pending.some(item => item.kind === "create"), busy,
    loading, hasMore: hasMoreSessions && listLimit < 100, headerKey, headerSlot, onNew: () => { void createSession(); }, onOpen: selectSession,
    onRename: renameSession, onSearch: q => setServerSearch(q),
    onMore: () => setListLimit(value => Math.min(100, value + 30)), onRefresh: () => setRevision(value => value + 1),
    onDetails: () => setDetailsOpen(value => !value) });
  const activePiTrigger = !mentionDismissed ? detectComposerTrigger(draft) : null;
  const applyPiSuggestion = (item: ComposerSuggestion, startIndex: number) => {
    setMentionIndex(0);
    setMentionDismissed(false);
    if (item.apply.kind === "replace") setDraft(item.apply.text);
    else if (item.apply.kind === "insert") setDraft(`${draft.slice(0, startIndex)}${item.apply.text} `);
    draftInputRef.current?.focus();
  };

  return <section ref={rootRef} className={`ai-workbench ai-pi${embedded ? " ai-pi-embedded" : ""} ${shared ? "ai-conversation-controller" : ""} ${detailsOpen ? "is-details-open" : ""}`} aria-label="Pi Agent 工作区">
    {!shared && <header className="ai-workbench-top"><div><strong>Pi Agent</strong><span className="ai-workbench-subtitle">技能 · 数据 · 持久执行环境</span></div><button type="button" className="ai-workbench-text" onClick={() => setRevision(value => value + 1)}>刷新</button></header>}
    <div className="ai-workbench-layout">
      <aside className="ai-workbench-history" aria-label="执行环境">
        <button type="button" className="ai-workbench-new" onClick={() => { void createSession(); }} disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")}>＋ 新建环境</button>
        <div className="ai-workbench-history-title">执行环境 <small>{sessions.length}</small></div>
        <label className="ai-workbench-search"><input aria-label="搜索已加载 Agent 会话标题" placeholder="搜索会话标题" value={sessionQuery} onChange={event => setSessionQuery(event.target.value)} /></label>
        <div className="ai-workbench-history-list">{sessions.filter(item => item.title.toLowerCase().includes(sessionQuery.toLowerCase())).map(item => <div key={item.id} className={`ai-workbench-history-row ${item.id === sessionId ? "is-selected" : ""}`}><button type="button" disabled={busy} onClick={() => selectSession(item.id)}><span><strong>{item.title || "未命名环境"}</strong><small>{stateLabel(item.latestOperationStatus ?? item.status)}</small></span></button></div>)}{!sessions.length && <p>{loading ? "正在加载…" : "暂无环境，请创建后开始。"}</p>}</div>
        {hasMoreSessions && (listLimit < 100 ? <button type="button" className="ai-workbench-text" onClick={() => setListLimit(value => Math.min(100, value + 30))}>加载更多环境</button> : <p>仅展示最近 100 个环境，列表已截断。</p>)}
        <p className="ai-workbench-history-foot">刷新与断线只恢复已存记录。结果待核实时保留原请求，不自动重新执行。</p>
      </aside>
      <div
        className={`ai-workbench-conversation${dragActive ? " is-drag-over" : ""}`}
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        {dragActive && (
          <div className="ai-drop-overlay" role="status" aria-live="polite">
            <div className="ai-drop-overlay-card">
              <Icon name="image" />
              <strong>{canAttachFile ? "松开鼠标即可上传图片或附件" : "当前环境暂不可上传附件"}</strong>
              <span>{canAttachFile ? "支持图片（大图自动压缩）与常见文档，单文件 ≤ 512 KiB" : "请先选择/新建空闲环境后再拖入"}</span>
            </div>
          </div>
        )}
        <div className="ai-workbench-conversation-title ai-pi-conversation-meta"><h2>{detail?.session.title || "选择或新建执行环境"}</h2>{detail && <span>{stateLabel(displayStatus)} · 环境代际 {detail.session.epoch} / {detail.session.generation} · {currentScope ? (Object.entries(currentScope).map(([key, values]) => `${({ warehouses: "仓库", channels: "渠道", platforms: "平台" } as Record<string, string>)[key]}：${values.join("、") || "未选择"}`).join("；")) : "当前账号授权范围"}</span>}</div>
        {detail && <div className={`ai-pi-shop-current${detail.session.shopSelection ? " is-restricted" : ""}`}>{detail.session.shopSelection ? `仅该店：${detail.session.shopSelection.platform} / ${detail.session.shopSelection.shop}` : "当前环境未限定店铺，查询仍受账号数据权限约束"}</div>}
        {!!detail?.operations[0]?.skills?.length && <p className="ai-workbench-subtitle ai-pi-loaded-skills" role="status">本轮技能{detail.operations[0].skillsLoaded ? "已加载" : "等待加载"}：{detail.operations[0].skills.map(skill => `${skill.id} v${skill.version}`).join("、")}</p>}
        {error && <div className="ai-workbench-feedback is-error" role="alert">{error}</div>}
        {notice && <div className="ai-workbench-feedback" role="status">{notice}</div>}
        {frozen && <div className="ai-workbench-feedback is-error" role="alert">{piFailureLabel(detail?.operations.find(operation => operation.status === "unknown")?.errorCode) ?? "当前环境因权限变化或未知结果被冻结，不能继续执行。"}{detail?.session.status === "unknown" || detail?.operations.some(operation => operation.status === "unknown") ? "请先核实原操作，不要重发原任务。" : "请创建新环境，并重新选择当前授权范围。"}</div>}
        {currentPending && <div className="ai-workbench-feedback" role="status">原请求正在核实中。请使用刷新记录查看；同一环境暂不接收新消息。</div>}
        {detail && !frozen && <AiPiSkillDistillation key={`${storageKey}:${sessionId}`} operations={detail.operations} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} models={models} />}
        {detail && !frozen && <AiPiWorkspace ref={workspaceRef} sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !frozen} active={active} panel={panel} onPanel={setPanel} onEditorText={value => { setDraft(value); setPanel("chat"); }} onModelChange={setModelId} onDraftSettled={clearSubmittedDraft} onStatus={setPiStatus} onOpenSession={selectSession} models={models} files={detail.files} parentSkills={latest?.skills} businessIntents={latest?.businessIntents} hideTopBar={shared} />}
        {detail && <AiPiBusinessActions sessionId={sessionId} epoch={detail.session.epoch} generation={detail.session.generation} ownerKey={storageKey} writable={canWrite && storageReady && !forbidden && !["frozen", "revoked"].includes(detail.session.status)} />}
        <div className="ai-workbench-scroll" hidden={panel !== "chat"} ref={scroll}
          onWheel={event => { if (event.deltaY < 0) pinned.current = false; }}
          onTouchMove={() => { pinned.current = false; }}
          onPointerDown={() => { pointerScrolling.current = true; }} onPointerUp={() => { pointerScrolling.current = false; }} onPointerCancel={() => { pointerScrolling.current = false; }} onPointerLeave={() => { pointerScrolling.current = false; }}
          onKeyDown={event => { if (["ArrowUp", "PageUp", "Home"].includes(event.key)) pinned.current = false; if (event.key === "End") pinned.current = true; }}
          onScroll={() => { const element = scroll.current; if (element?.clientHeight) { if (element.scrollHeight - element.scrollTop - element.clientHeight < 80) pinned.current = true; else if (pointerScrolling.current) pinned.current = false; } }}><div className="ai-workbench-messages" ref={messageBody}>
          {!messages.length && <div className="ai-workbench-empty ai-pi-empty"><span className="ai-workbench-brand"><Icon name="spark" /></span><h3>{detail ? "Agent 执行环境已就绪" : "随时开始 Agent 任务"}</h3><p>{detail ? "输入任务或直接拖拽图片/表格文件进入工作区，也可用 /skill:技能标识 指定技能。" : "直接输入任务或拖入图片/文件即可自动创建隔离执行环境，也可先手动新建空闲环境。"}</p>{!detail && <button type="button" className="ai-pi-empty-new-btn" disabled={!canWrite || !storageReady || busy || pending.some(item => item.kind === "create")} onClick={() => { void createSession(); }}>＋ 手动新建空闲环境</button>}</div>}
          {!detail && detailsOpen && <div className="ai-workbench-feedback" role="status">尚未创建环境：已选模型 {models.find(m => m.id === modelId)?.name || "未选择"}、技能 {skillRefs.length} 项。直接发送任务将按当前配置自动建环境。</div>}
          {messages.map(item => <article key={item.eventSeq} ref={item.eventSeq === finalAnswerSeq ? lastAnswer : undefined} className={`ai-workbench-message ai-workbench-${item.type === "user_message" ? "user" : "assistant"}`}>
            {item.type === "assistant_message" && <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · Agent</strong></div>}
            <div className="ai-workbench-message-content">{item.type === "user_message" ? <p>{eventText(item)}</p> : <><AiMarkdown content={eventText(item)} /><div className="ai-workbench-message-actions"><button type="button" className="ai-workbench-text" onClick={() => { void navigator.clipboard.writeText(eventText(item)).then(() => setCopiedSeq(item.eventSeq)).catch(() => undefined); }}>{copiedSeq === item.eventSeq ? "已复制" : "复制"}</button></div></>}</div>
          </article>)}
          {liveText && <article className="ai-workbench-message ai-workbench-assistant" aria-live="polite"><div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · Agent</strong><span className="ai-workbench-stage"><i className="ai-workbench-spinner" />正在执行</span></div><div className="ai-workbench-message-content"><AiMarkdown content={liveText} partial /><span className="ai-workbench-cursor" /></div></article>}
          {latest?.status === "succeeded" && !frozen && <div className="ai-pi-completed" role="status"><strong>主代理本轮已完成</strong><button type="button" className="ai-workbench-text" disabled={finalAnswerSeq === undefined} onClick={() => lastAnswer.current?.scrollIntoView({ block: "start" })}>{finalAnswerSeq === undefined ? eventsCaughtUp ? "本轮未返回正文" : "正在恢复结果…" : "查看分析结果"}</button>{completedFiles.map(file => <a key={file.id} href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`} download>{file.fileName}</a>)}</div>}
          {!!process.length && <details className="ai-workbench-execution"><summary>执行过程 · {process.length} 条事件</summary><ol className="ai-pi-events">{process.map(item => <li key={item.eventSeq}><strong>#{item.eventSeq} {({ status: "状态", tool_start: "工具开始", tool_end: "工具完成", error: "执行异常", file_ready: "文件就绪" } as Record<string, string>)[item.type] || item.type}</strong><span>{piEventDetail(item.data)}</span></li>)}</ol></details>}
          {!!detail?.files.length && <section className="ai-pi-files" aria-label="附件与来源"><h3>附件与来源</h3>{detail.files.map(file => <div key={file.id}><a href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`} download>{file.fileName}</a><small>{file.direction === "input" ? "上传" : "产物"} · {file.sizeBytes.toLocaleString()} 字节</small>{file.direction === "input" && <label><input type="checkbox" checked={fileIds.includes(file.id)} disabled={!writable || active || attachmentEnvironmentChanged} onChange={() => setFileIds(items => items.includes(file.id) ? items.filter(id => id !== file.id) : [...items, file.id])} />本轮使用</label>}<details><summary>来源清单与校验</summary><pre>{safeManifest(file.manifest)}</pre><code>SHA-256: {file.sha256}</code></details></div>)}</section>}
        </div></div>
        <form className="ai-pi-composer" hidden={panel !== "chat"} onSubmit={event => { void send(event); }}>
          <AiConversationComposer
            dragActive={dragActive}
            options={activePiTrigger ? <ComposerSuggestionMenu draft={draft} extraSkills={skills} activeIndex={mentionIndex} onSelect={applyPiSuggestion} /> : undefined}
            context={!!(skillRefs.length || fileIds.length || stagedFiles.length || businessActions.length) && <div className="ai-composer-tray">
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
              {(skillRefs.length > 0 || businessActions.length > 0 || fileIds.some(id => !filePreviews[id]) || stagedFiles.some(f => !f.previewUrl)) && (
                <div className="ai-composer-selection" aria-label="本轮已选内容">
                  {skillRefs.map(ref => <button type="button" key={ref.id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setSkillRefs(items => items.filter(item => !sameSkill(item, ref)))}>{skills.find(skill => sameSkill(skill, ref))?.name ?? ref.id} · 包 {ref.packageVersion}{skills.some(skill => sameSkill(skill, ref) && selectableSkill(skill)) ? "" : " · 已变更或撤回"} ×</button>)}
                  {stagedFiles.filter(f => !f.previewUrl).map(item => <button type="button" key={item.id} className="ai-composer-chip-btn" onClick={() => setStagedFiles(items => items.filter(x => x.id !== item.id))}>{item.fileName}（待上传） ×</button>)}
                  {fileIds.filter(id => !filePreviews[id]).map(id => <button type="button" key={id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setFileIds(ids => ids.filter(value => value !== id))}>{detail?.files.find(file => file.id === id)?.fileName || "附件"} ×</button>)}
                  {businessActions.map(id => <button type="button" key={id} className="ai-composer-chip-btn" disabled={!writable || active} onClick={() => setBusinessActions(ids => ids.filter(value => value !== id))}>{piBusinessChoices.find(choice => choice.value === id)?.label} ×</button>)}
                </div>
              )}
            </div>}
            leading={<>
              <button type="button" className="ai-composer-add-btn" aria-label="添加图片或附件" title="添加图片或附件（支持拖拽或 Ctrl+V 粘贴图片，≤512 KiB）" onClick={() => fileInput.current?.click()} disabled={!canAttachFile}>
                <Icon name="plus" />
              </button>
              <input ref={fileInput} type="file" multiple hidden onChange={event => { void upload(event); }} />
            </>}
            input={<textarea ref={draftInputRef} id="pi-agent-prompt" aria-label="Agent 任务" value={draft} onChange={event => { setDraft(event.target.value); setMentionDismissed(false); setMentionIndex(0); }} onPaste={handlePaste} placeholder="描述任务或提出问题，输入 / 选技能、@ 引用模块，支持拖拽图片/文件、!命令" rows={1} maxLength={200000} disabled={!canWrite || frozen || busy || currentPending} onKeyDown={event => {
              if (activePiTrigger) {
                if (event.key === "Escape") { event.preventDefault(); setMentionDismissed(true); return; }
                if (event.key === "ArrowDown") { event.preventDefault(); setMentionIndex(i => i + 1); return; }
                if (event.key === "ArrowUp") { event.preventDefault(); setMentionIndex(i => i - 1); return; }
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  const option = document.querySelector<HTMLButtonElement>(".ai-composer-mentions [aria-selected='true']");
                  if (option) { event.preventDefault(); option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })); return; }
                }
              }
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && !event.repeat) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); }
            }} />}
            primaryAction={<div className="ai-composer-primary-group">
              {detail?.operations[0] && ["running", "queued"].includes(detail.operations[0].status) && (
                <select className="ai-composer-queue-select" aria-label="运行中发送方式" value={queueMode} onChange={event => setQueueMode(event.target.value)}>
                  <option value="steer">插话</option>
                  <option value="follow_up">排队</option>
                </select>
              )}
              {active && !frozen && (
                <button type="button" className="ai-workbench-send is-stop" aria-label="停止" title="停止当前任务" onClick={() => { void abort(); }} disabled={!canWrite || busy || pending.some(item => item.sessionId === sessionId && item.kind === "abort")}>
                  <Icon name="stop" />
                </button>
              )}
              <button type="submit" className="ai-workbench-send" aria-label="发送任务" title="发送任务（Enter）" disabled={!writable || (!draft.trim() && !stagedFiles.length) || !modelId || (!active && staleSkillSelection)}>
                <Icon name="send" />
              </button>
            </div>}
            tools={<>
              {composerModeControl}
              <ComposerPopover label="技能与上下文" value={skillRefs.length ? String(skillRefs.length) : undefined} icon={<Icon name="spark" />} title="技能、范围与店铺设置" wide>
                {() => <div className="ai-pi-popover-scroll">
                  <fieldset disabled={!writable || active}>
                    <legend>受管 Pi 技能包（每轮最多3项）</legend>
                    {skills.length ? skills.map(skill => {
                      const checked = skillRefs.some(ref => sameSkill(ref, skill));
                      const atLimit = skillRefs.length >= 3 && !skillRefs.some(ref => ref.id === skill.id);
                      return <label key={skill.id} className="ai-pi-skill">
                        <input type="checkbox" checked={checked} disabled={!selectableSkill(skill) || atLimit}
                          onChange={() => setSkillRefs(items => checked
                            ? items.filter(ref => !sameSkill(ref, skill))
                            : [...items.filter(ref => ref.id !== skill.id), skillRef(skill)])} />
                        <span><strong>{skill.name}</strong> · {stateLabel(skill.status)}
                          <small>{skill.description}{skill.reason ? ` · ${skill.reason}` : ""}</small>
                          <small>/skill:{skill.id} · 包 {skill.packageVersion} · {skill.sha256.slice(0, 12)}</small>
                        </span>
                      </label>;
                    }) : <p>未发现已部署技能。请检查 Runner 与技能清单。</p>}
                  </fieldset>
                  <fieldset disabled={!writable || active}><legend>本轮数据范围</legend><p>空白沿用当前环境与账号授权；填写后仅可进一步收窄。改变范围会隔离旧消息与附件；需要附件时，请先以所选范围新建环境。多个值用逗号分隔。</p>{([['warehouses', '仓库'], ['channels', '渠道'], ['platforms', '平台']] as const).map(([key, label]) => <label key={key}>{label}<input value={scope[key]} onChange={event => { setScope(values => ({ ...values, [key]: event.target.value })); setFileIds([]); }} /></label>)}</fieldset><fieldset disabled={!writable || active}><legend>本轮店铺</legend><div className="ai-pi-shop"><SearchableSelect ariaLabel="本轮店铺平台" value={shopPlatform} onChange={value => { setShopPlatform(value as "京东" | "天猫"); setFileIds([]); }} options={[{ value: "京东", label: "京东" }, { value: "天猫", label: "天猫" }]} disabled={!writable || active} /><label>精确店铺名称<input value={shopName} maxLength={200} onChange={event => { setShopName(event.target.value); setFileIds([]); }} placeholder="输入完整精确店名" /></label></div><p>{shopSelection ? `本轮仅该店：${shopSelection.platform} / ${shopSelection.shop}` : "留空沿用当前环境店铺。新建环境时留空则不额外限定店铺。"}</p><p>更换店铺会建立新环境代际，隔离旧消息与附件；需要附件时，先选择店铺并新建环境。</p></fieldset>
                </div>}
              </ComposerPopover>
              {currentUser && ["operator", "admin"].includes(currentUser.role) && (
                <ComposerPopover label="本轮动作" value={businessActions.length ? String(businessActions.length) : undefined} icon={<Icon name="bolt" />} title="本轮业务执行动作" wide>
                  {() => <div className="ai-pi-popover-scroll">
                    <fieldset className="ai-pi-business-choice" disabled={!writable || active || !!shopSelection || !!detail?.session.shopSelection}>
                      <legend>本轮业务动作</legend>
                      <p>首批业务需要未限定单店的执行环境及领域允许的数据权限；在任务中明确填写真实业务店铺。只选择你明确要求执行的事项。工作计划和补货草稿参数完整后直接保存；补缺及投递先展示预览，再确认一次。</p>
                      {piBusinessChoices.map(choice => <label key={choice.value}><input type="checkbox" checked={businessActions.includes(choice.value)} onChange={() => setBusinessActions(items => items.includes(choice.value) ? items.filter(item => item !== choice.value) : [...items, choice.value])} />{choice.label}</label>)}
                    </fieldset>
                  </div>}
                </ComposerPopover>
              )}
              <button type="button" className="ai-composer-trigger" onClick={() => setDetailsOpen(value => !value)}><Icon name="sliders" /><span>会话与运行</span></button>
            </>}
            actions={<>
              <div className="ai-workbench-model"><SearchableSelect ariaLabel="Pi Agent 模型" value={modelId} onChange={value => { if (detail?.operations.length && workspaceRef.current && !frozen) { void workspaceRef.current.submit("model_set", { modelId: value }).then(ok => { if (ok) setModelId(value); }); } else setModelId(value); }} disabled={!writable || active} options={models.map(model => ({ value: model.id, label: model.name || model.modelName }))} placeholder="暂无可用模型" /></div>
              {thinkingControl}
              {permissionControl}
            </>}
            note={<><span>{!canWrite ? "当前角色仅可查看" : frozen ? "结果待核实时保留原任务，不重新发送" : active ? "运行中可插话或排队；停止会清除待执行队列" : "支持拖拽/粘贴图片或附件（≤512 KiB）· 按 Enter 发送"}</span><span>Shift + Enter 换行</span></>} />
        </form>
      </div>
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
