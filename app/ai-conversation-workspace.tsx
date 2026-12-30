"use client";

import { Component, lazy, Suspense, useCallback, useEffect, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { AiConversationShell } from "./ai-conversation-shell";
import { AiPendingDraftsBar } from "./ai-pending-drafts-bar";
import type { BrowserContinueHandler } from "./ai-browser-action-card";
import { PROJECT_CHAT_EVENT, projectChatStorageKey, type AiStructuredHandoffPayload } from "@/lib/ai/handoff-builder";
import type { ModuleViewKey } from "./shell/navigation-catalog";

const Chat = lazy(() => import("./ai-assistant-view"));
const Agent = lazy(() => import("./ai-pi-agent-view"));
type Mode = "chat" | "agent";
class ModeBoundary extends Component<{ children: ReactNode; control: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div role="alert"><p>此模式暂时无法打开，已保存的任务与记录仍保留。</p>{this.props.control}<button type="button" onClick={() => this.setState({ failed: false })}>重新打开此模式</button></div> : this.props.children;
  }
}

/** Each mode keeps its own controller, drafts and server request identities. */
export default function AiConversationWorkspace({ onModuleViewChange, requestedMode, ...props }: ComponentProps<typeof Chat> & {
  onModuleViewChange?: (view: ModuleViewKey<"ai">) => void;
  requestedMode?: { mode: "chat" | "agent"; nonce: number } | null;
}) {
  const [mode, setMode] = useState<Mode>("chat");
  const [agentVisited, setAgentVisited] = useState(false);
  // B3: set only by a Chat "交给 Agent" card. Agent appends it to (never
  // overwrites) whatever draft the user already has, then calls
  // handoffApplied below, which clears this back to null -- that clearing,
  // not a nonce comparison inside Agent, is what prevents the same handoff
  // from being applied twice. Never sent automatically.
  const [handoffTask, setHandoffTask] = useState<{ text: string; nonce: number; owner: string; preferredEngine?: "codex"; files?: File[]; structuredHandoff?: AiStructuredHandoffPayload } | null>(null);
  const storageKey = `ai-conversation-mode:${props.currentUser?.email ?? "anonymous"}`;
  const agentKey = JSON.stringify([storageKey, props.currentUser?.role, !!props.currentUser?.scopeRestricted]);
  useEffect(() => {
    try {
      const pendingProjectIntent = sessionStorage.getItem(projectChatStorageKey(props.currentUser?.email));
      const urlHasConversationId = typeof window !== "undefined"
        && Boolean(new URLSearchParams(window.location.search).get("conversationId")?.trim());
      if (pendingProjectIntent || urlHasConversationId) {
        setMode("chat");
        return;
      }
      if (localStorage.getItem(storageKey) === "agent") { setMode("agent"); setAgentVisited(true); }
    } catch { /* Switching remains available without local preferences. */ }
  }, [storageKey, props.currentUser?.email]);
  const changeMode = useCallback((next: Mode) => {
    setMode(next);
    if (next === "agent") setAgentVisited(true);
    try { localStorage.setItem(storageKey, next); } catch { /* No request state is stored here. */ }
  }, [storageKey]);
  const lastRequestedModeNonce = useRef<number | null>(null);
  useEffect(() => {
    if (!requestedMode || lastRequestedModeNonce.current === requestedMode.nonce) return;
    lastRequestedModeNonce.current = requestedMode.nonce;
    changeMode(requestedMode.mode);
  }, [requestedMode, changeMode]);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.addEventListener !== "function") return;
    const onOpenProjectChat = () => changeMode("chat");
    window.addEventListener(PROJECT_CHAT_EVENT, onOpenProjectChat);
    return () => window.removeEventListener?.(PROJECT_CHAT_EVENT, onOpenProjectChat);
  }, [changeMode]);
  const handoffToAgent = (payload: { task: string; reason: string; preferredEngine?: "codex"; files?: File[]; structuredHandoff?: AiStructuredHandoffPayload }) => {
    setHandoffTask({ text: payload.task, nonce: Date.now(), owner: agentKey, preferredEngine: payload.preferredEngine, files: payload.files, structuredHandoff: payload.structuredHandoff });
    changeMode("agent");
  };
  // Tracking "applied" here (not in a ref inside Agent) survives Agent
  // remounting -- e.g. after ModeBoundary recovers from an error -- which
  // would otherwise reset an in-component ref back to null and let the same
  // nonce be applied a second time.
  const handoffApplied = useCallback(() => setHandoffTask(null), []);
  // Lets the pending bar ask the open agent conversation to carry on after a confirmed browser action.
  const browserContinueRef = useRef<BrowserContinueHandler | null>(null);
  const control = <div className="ai-conversation-mode" role="group" aria-label="对话模式">
    <button type="button" aria-pressed={mode === "chat"} onClick={() => changeMode("chat")}>对话</button>
    <button type="button" aria-pressed={mode === "agent"} onClick={() => changeMode("agent")}>智能体</button>
  </div>;
  const canUseDwsDrafts = props.currentUser?.role === "admin" && !props.currentUser?.scopeRestricted;
  return <div className="ai-conversation-workspace"><AiConversationShell key={storageKey} mode={mode} onMode={changeMode} currentUser={props.currentUser} onModuleViewChange={onModuleViewChange}>
    <AiPendingDraftsBar enabled={Boolean(canUseDwsDrafts)} continueRef={browserContinueRef} />
    <div className="ai-conversation-surface" hidden={mode !== "chat"}>
      <ModeBoundary control={control}><Suspense fallback={<p role="status">正在恢复对话…</p>}><Chat {...props} composerModeControl={control} onHandoffToAgent={handoffToAgent} /></Suspense></ModeBoundary>
    </div>
    {agentVisited && <div className="ai-conversation-surface" hidden={mode !== "agent"}>
      <ModeBoundary control={control}><Suspense fallback={<p role="status">正在恢复智能体…</p>}><Agent key={agentKey} foreground={mode === "agent"} currentUser={props.currentUser} initialContextPrompt={props.initialContextPrompt} initialPageContext={props.initialPageContext} contextRequestId={props.contextRequestId} handoffTask={handoffTask?.owner === agentKey ? handoffTask : null} onHandoffApplied={handoffApplied} browserContinueRef={browserContinueRef} embedded composerModeControl={control} /></Suspense></ModeBoundary>
    </div>}
  </AiConversationShell></div>;
}
