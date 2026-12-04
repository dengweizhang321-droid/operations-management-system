"use client";

import { Component, lazy, Suspense, useEffect, useState, type ComponentProps, type ReactNode } from "react";
import { AiConversationShell } from "./ai-conversation-shell";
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
export default function AiConversationWorkspace({ onModuleViewChange, ...props }: ComponentProps<typeof Chat> & { onModuleViewChange?: (view: ModuleViewKey<"ai">) => void }) {
  const [mode, setMode] = useState<Mode>("chat");
  const [agentVisited, setAgentVisited] = useState(false);
  // B3: set only by a Chat "交给 Agent" card; Agent applies it once (via its
  // own effect keyed on this value) and never again overwrites a draft the
  // user is editing. Not sent automatically.
  const [handoffTask, setHandoffTask] = useState<{ text: string; nonce: number } | null>(null);
  const storageKey = `ai-conversation-mode:${props.currentUser?.email ?? "anonymous"}`;
  useEffect(() => {
    try {
      if (localStorage.getItem(storageKey) === "agent") { setMode("agent"); setAgentVisited(true); }
    } catch { /* Switching remains available without local preferences. */ }
  }, [storageKey]);
  const changeMode = (next: Mode) => {
    setMode(next);
    if (next === "agent") setAgentVisited(true);
    try { localStorage.setItem(storageKey, next); } catch { /* No request state is stored here. */ }
  };
  const handoffToAgent = (payload: { task: string; reason: string }) => {
    setHandoffTask({ text: payload.task, nonce: Date.now() });
    changeMode("agent");
  };
  const control = <div className="ai-conversation-mode" role="group" aria-label="对话模式">
    <button type="button" aria-pressed={mode === "chat"} onClick={() => changeMode("chat")}>对话</button>
    <button type="button" aria-pressed={mode === "agent"} onClick={() => changeMode("agent")}>智能体</button>
  </div>;
  return <div className="ai-conversation-workspace"><AiConversationShell key={storageKey} mode={mode} onMode={changeMode} currentUser={props.currentUser} onModuleViewChange={onModuleViewChange}>
    <div className="ai-conversation-surface" hidden={mode !== "chat"}>
      <ModeBoundary control={control}><Suspense fallback={<p role="status">正在恢复对话…</p>}><Chat {...props} composerModeControl={control} onHandoffToAgent={handoffToAgent} /></Suspense></ModeBoundary>
    </div>
    {agentVisited && <div className="ai-conversation-surface" hidden={mode !== "agent"}>
      <ModeBoundary control={control}><Suspense fallback={<p role="status">正在恢复智能体…</p>}><Agent currentUser={props.currentUser} initialContextPrompt={props.initialContextPrompt} handoffTask={handoffTask} embedded composerModeControl={control} /></Suspense></ModeBoundary>
    </div>}
  </AiConversationShell></div>;
}
