"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import type { AppCurrentUser } from "./shell/view-contract";
import { Icon } from "./ai-composer-controls";

export type ConversationMode = "chat" | "agent";
export type ConversationSurface = {
  title: string; selectedId: string;
  // `badge` is a small tag rendered next to a title (here and in each entry
  // below), never concatenated into the title text itself -- so renaming an
  // entry (which seeds its draft from `entry.title`) never round-trips a
  // "[Codex] " prefix back into storage.
  titleBadge?: string;
  entries: { id: string; title: string; updatedAt?: string; status?: string; badge?: string; archivedAt?: string | null }[];
  canNew: boolean; canDelete?: boolean; busy?: boolean; loading?: boolean; hasMore?: boolean;
  archivedCount?: number; showingArchived?: boolean; onToggleArchived?: () => void;
  onArchive?: (id: string, archive: boolean) => Promise<void> | void;
  headerKey?: string; headerSlot?: ReactNode;
  headerMenuKey?: string;
  headerMenu?: (close: () => void) => ReactNode;
  headerStatusNote?: string;
  // Rendered inside the header "更多" menu (e.g. an engine picker for a new
  // session); `onNew` keeps its existing single-click meaning for every
  // other surface and caller.
  newMenu?: ReactNode;
  // Changes whenever newMenu's state changes, so the shell re-renders it.
  newMenuKey?: string;
  onNew: () => void; onOpen: (id: string) => void; onDelete?: (id: string) => void;
  onRename?: (id: string, title: string) => Promise<void> | void;
  onSearch?: (query: string) => void;
  onMore?: () => void; onRefresh: () => void; onDetails?: () => void;
};
type Registration = { signature: string; read: () => ConversationSurface };
const SurfaceContext = createContext<{ publish: (mode: ConversationMode, signature: string, read: () => ConversationSurface) => void } | null>(null);

/** Share presentation, never merge the two execution ledgers or request identities. */
export function useConversationSurface(mode: ConversationMode, surface: ConversationSurface) {
  const host = useContext(SurfaceContext);
  const latest = useRef(surface); latest.current = surface;
  const signature = JSON.stringify([surface.title, surface.titleBadge ?? "", surface.selectedId, surface.entries, surface.canNew,
    surface.canDelete, surface.busy, surface.loading, surface.hasMore, !!surface.onDetails, surface.headerKey ?? "", surface.headerMenuKey ?? "", surface.headerStatusNote ?? "", surface.newMenuKey ?? "",
    surface.archivedCount ?? 0, Boolean(surface.showingArchived)]);
  const publish = host?.publish;
  useEffect(() => { publish?.(mode, signature, () => latest.current); }, [publish, mode, signature]);
  return !!host;
}

type AiView = ModuleViewKey<"ai">;
type NavContextValue = { canManage: boolean; openView?: (view: AiView) => void };
const NavContext = createContext<NavContextValue>({ canManage: false });
/** Lets composer controls reach AI module views (for example 配置设置) without owning navigation. */
export function useConversationNav() { return useContext(NavContext); }

const featureItems: { view: AiView; label: string; admin?: boolean; path: string }[] = [
  { view: "space", label: "AI 空间", path: "M3 7h18v13H3zM3 7l3-4h12l3 4" },
  { view: "agents", label: "Agent 工作流", path: "M6 3v6m0 6v6M18 3v18M6 9h12M6 15h12" },
  { view: "memory", label: "个人记忆", path: "M12 3a7 7 0 0 0-4 12.7V20h8v-4.3A7 7 0 0 0 12 3Z" },
  { view: "reports", label: "报告模板", admin: true, path: "M6 2h9l5 5v15H6zM14 2v6h6" },
  { view: "skills", label: "技能库", admin: true, path: "m12 2 3 7h7l-5.5 4.5L18.5 21 12 16.5 5.5 21l2-7.5L2 9h7z" },
  { view: "scheduled", label: "定时任务", admin: true, path: "M12 5a8 8 0 1 0 0 16 8 8 0 0 0 0-16ZM12 9v4l2.5 2M9 2h6" },
];
const groupOrder = ["置顶", "今天", "昨天", "近 7 天", "更早"] as const;
function timeGroup(updatedAt: string | undefined, now: Date): (typeof groupOrder)[number] {
  const time = updatedAt ? new Date(updatedAt) : null;
  if (!time || Number.isNaN(time.getTime())) return "更早";
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const day = new Date(time.getFullYear(), time.getMonth(), time.getDate()).getTime();
  const age = Math.round((today - day) / 86_400_000);
  return age <= 0 ? "今天" : age === 1 ? "昨天" : age < 7 ? "近 7 天" : "更早";
}
function statusTone(status?: string): "running" | "warn" | "idle" {
  if (!status) return "idle";
  if (status.includes("执行") || status.includes("排队") || status.includes("正在")) return "running";
  if (status.includes("失败") || status.includes("核实") || status.includes("冻结")) return "warn";
  return "idle";
}
const featuresKey = (email: string) => `ai-conversation-features-collapsed:v2:${email}`;
const pinsKey = (email: string) => `ai-conversation-pins:v1:${email}`;
function readList(key: string): string[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(key) || "[]");
    return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string").slice(0, 500) : [];
  } catch { return []; }
}

function HeaderMoreMenu({ surface }: { surface?: ConversationSurface }) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => { if (!rootRef.current?.contains(event.target as Node)) setOpen(false); };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape, true);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape, true);
    };
  }, [open]);

  if (!surface) return null;
  return (
    <div className="ai-header-more" ref={rootRef}>
      <button
        type="button"
        className={`ai-workbench-icon${open ? " is-active" : ""}`}
        aria-label="更多操作"
        title="更多操作"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen(v => !v)}
      >
        <Icon name="more" />
      </button>
      {open && (
        <div className="ai-header-menu" role="menu" aria-label="会话更多操作">
          {surface.headerStatusNote && (
            <>
              <div className="ai-header-menu-status">{surface.headerStatusNote}</div>
              <div className="ai-header-menu-sep" />
            </>
          )}
          <button
            type="button"
            role="menuitem"
            className="ai-header-menu-item"
            disabled={surface.loading}
            onClick={() => { close(); surface.onRefresh(); }}
          >
            <Icon name="refresh" />
            <span>刷新同步</span>
          </button>
          {surface.onDetails && (
            <button
              type="button"
              role="menuitem"
              className="ai-header-menu-item"
              onClick={() => { close(); surface.onDetails?.(); }}
            >
              <Icon name="info" />
              <span>对话详情</span>
            </button>
          )}
          {surface.headerMenu?.(close)}
          {surface.newMenu && (
            <>
              <div className="ai-header-menu-sep" />
              <div className="ai-header-menu-engine">
                <span>新建任务引擎</span>
                {surface.newMenu}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

export function AiConversationShell({ mode, onMode, currentUser, onModuleViewChange, children }: {
  mode: ConversationMode; onMode: (mode: ConversationMode) => void;
  currentUser?: AppCurrentUser | null; onModuleViewChange?: (view: AiView) => void; children: ReactNode;
}) {
  const [registered, setRegistered] = useState<Partial<Record<ConversationMode, Registration>>>({});
  const [query, setQuery] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [sideCollapsed, setSideCollapsed] = useState(false);
  const [narrow, setNarrow] = useState(false);
  const [featuresCollapsed, setFeaturesCollapsed] = useState(true);
  const [pins, setPins] = useState<string[]>([]);
  const [renamingKey, setRenamingKey] = useState<string>("");
  const [renameDraft, setRenameDraft] = useState<string>("");
  const [previewAgentEntries, setPreviewAgentEntries] = useState<{ id: string; title: string; updatedAt?: string; status?: string; badge?: string }[]>([]);
  const lastSearchByModeRef = useRef<Record<ConversationMode, string>>({ chat: "", agent: "" });
  const email = currentUser?.email ?? "anonymous";
  const agentRegistered = Boolean(registered.agent);
  useEffect(() => {
    if (agentRegistered || !currentUser) return;
    const controller = new AbortController();
    void fetch("/api/ai/pi/sessions?limit=30", { cache: "no-store", signal: controller.signal })
      .then(async (res) => (res.ok ? await res.json().catch(() => null) : null))
      .then((payload: { items?: { id: string; title?: string; engine?: string; updatedAt?: string; status?: string; latestOperationStatus?: string; retired?: boolean }[] } | null) => {
        if (controller.signal.aborted || !Array.isArray(payload?.items)) return;
        const statusMap: Record<string, string> = {
          file_failed: "文件校验失败", file_pending: "正在校验文件", idle: "就绪", active: "就绪",
          queued: "排队中", running: "执行中", succeeded: "已完成", completed: "已完成",
          failed: "失败", canceled: "已停止", cancelled: "已停止", aborted: "已中止",
          aborting: "正在停止", canceling: "正在停止", frozen: "已冻结", revoked: "已撤回", unknown: "结果待核实",
        };
        setPreviewAgentEntries(payload.items.map(item => ({
          id: item.id,
          title: item.title || "新对话",
          badge: item.engine === "codex" ? "Codex" : undefined,
          updatedAt: item.updatedAt,
          status: item.retired ? "已退役·只读" : statusMap[item.latestOperationStatus ?? item.status ?? ""] ?? item.latestOperationStatus ?? item.status,
        })));
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [agentRegistered, currentUser]);
  const canManage = currentUser?.role === "admin" && !currentUser.scopeRestricted;
  const publish = useCallback((key: ConversationMode, signature: string, read: () => ConversationSurface) => {
    setRegistered(current => current[key]?.signature === signature ? current : { ...current, [key]: { signature, read } });
  }, []);
  const context = useMemo(() => ({ publish }), [publish]);
  const nav = useMemo<NavContextValue>(() => ({ canManage: !!canManage, openView: onModuleViewChange }), [canManage, onModuleViewChange]);
  useEffect(() => {
    const media = window.matchMedia("(max-width:760px)");
    const update = () => setNarrow(media.matches);
    update(); media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    setPins(readList(pinsKey(email)));
    try { setFeaturesCollapsed(localStorage.getItem(featuresKey(email)) !== "0"); } catch { /* Defaults to collapsed for clean sidebar. */ }
  }, [email]);
  const togglePin = (id: string) => setPins(current => {
    const next = current.includes(id) ? current.filter(item => item !== id) : [id, ...current].slice(0, 200);
    try { localStorage.setItem(pinsKey(email), JSON.stringify(next)); } catch { /* Pins are a browser-side convenience. */ }
    return next;
  });
  const toggleFeatures = () => setFeaturesCollapsed(current => {
    try { localStorage.setItem(featuresKey(email), current ? "0" : "1"); } catch { /* Convenience only. */ }
    return !current;
  });
  useEffect(() => {
    const trimmed = query.trim();
    const pendingModes = (["chat", "agent"] as const).filter(
      key => Boolean(registered[key]?.read().onSearch) && lastSearchByModeRef.current[key] !== trimmed,
    );
    if (!pendingModes.length) return;
    const delay = pendingModes.every(key => lastSearchByModeRef.current[key] === "" && trimmed !== "") &&
      (["chat", "agent"] as const).some(key => lastSearchByModeRef.current[key] === trimmed)
      ? 0 : 320;
    const timer = window.setTimeout(() => {
      pendingModes.forEach(key => {
        lastSearchByModeRef.current[key] = trimmed;
        registered[key]?.read().onSearch?.(trimmed);
      });
    }, delay);
    return () => window.clearTimeout(timer);
  }, [query, registered]);

  const commitRename = async (entryMode: ConversationMode, entryId: string) => {
    const nextTitle = renameDraft.trim();
    setRenamingKey("");
    if (!nextTitle) return;
    await registered[entryMode]?.read().onRename?.(entryId, nextTitle);
  };

  const toggleSide = () => { if (narrow) setHistoryOpen(value => !value); else setSideCollapsed(value => !value); };
  const sideExpanded = narrow ? historyOpen : !sideCollapsed;
  const surface = registered[mode]?.read();
  const entries = [
    ...(registered.chat?.read().entries ?? []).map(entry => ({ ...entry, mode: "chat" as const })),
    ...(registered.agent ? registered.agent.read().entries : previewAgentEntries).map(entry => ({ badge: undefined as string | undefined, archivedAt: undefined as string | null | undefined, ...entry, mode: "agent" as const })),
  ];
  entries.sort((a, b) => (b.updatedAt ?? "").localeCompare(a.updatedAt ?? ""));
  const trimmedQuery = query.trim();
  // When server-side search has already returned matching conversations (including message-body matches),
  // avoid re-filtering chat entries by title only, which would drop valid body-matched conversations.
  const serverSearched = trimmedQuery !== "" && trimmedQuery === lastSearchByModeRef.current.chat;
  const filtered = entries.filter(entry =>
    !trimmedQuery
    || (serverSearched && entry.mode === "chat" && Boolean(registered.chat?.read().onSearch))
    || entry.title.toLocaleLowerCase().includes(trimmedQuery.toLocaleLowerCase()),
  );
  const now = new Date();
  const groups = groupOrder
    .map(name => ({ name, items: filtered.filter(entry => (pins.includes(`${entry.mode}:${entry.id}`) ? "置顶" : timeGroup(entry.updatedAt, now)) === name) }))
    .filter(group => group.items.length);
  const features = onModuleViewChange ? featureItems.filter(item => !item.admin || canManage) : [];
  const regularFeatures = features.filter(item => !item.admin);
  const adminFeatures = features.filter(item => item.admin);

  return <SurfaceContext.Provider value={context}><NavContext.Provider value={nav}><article className="ai-workbench ai-unified-chat" aria-label="统一 AI 对话工作台">
    <div className={`ai-workbench-layout ai-unified-layout ${historyOpen ? "is-history-open" : ""} ${sideCollapsed ? "is-side-collapsed" : ""}`}>
      {narrow && historyOpen && <button type="button" className="ai-unified-backdrop" aria-label="关闭会话栏" onClick={() => setHistoryOpen(false)} />}
      <aside className="ai-workbench-history ai-claude-sidebar" aria-label="历史对话与扩展工具" hidden={!narrow && sideCollapsed}>
        <div className="ai-sidebar-top-row">
          <button type="button" className="ai-workbench-new ai-claude-new" aria-label="新建对话" disabled={!surface?.canNew} onClick={() => { registered[mode]?.read().onNew(); setHistoryOpen(false); }}>
            <Icon name="plus" /><span>新建对话</span>
          </button>
          <button type="button" className="ai-workbench-icon" aria-label="显示或收起会话栏" title="收起侧边栏" aria-expanded={sideExpanded} onClick={toggleSide}><Icon name="panel" /></button>
        </div>
        <label className="ai-workbench-search ai-claude-search">
          <Icon name="search" />
          <input aria-label="搜索历史对话" placeholder="搜索历史对话" value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <div className="ai-workbench-history-scroll">
          {!!features.length && <section className="ai-workbench-features" aria-label="扩展工具">
            <button
              type="button"
              className={`ai-tools-accordion-btn${!featuresCollapsed ? " is-open" : ""}`}
              aria-expanded={!featuresCollapsed}
              onClick={toggleFeatures}
            >
              <Icon name="grid" />
              <span>工作区工具与配置</span>
              <span className="ai-tools-accordion-chev" aria-hidden="true"><Icon name="chevron" /></span>
            </button>
            {!featuresCollapsed && <div className="ai-workbench-feature-list">
              {regularFeatures.map(item => <button key={item.view} type="button" onClick={() => onModuleViewChange?.(item.view)}>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={item.path} /></svg>
                <span>{item.label}</span>
              </button>)}
              {!!adminFeatures.length && <>
                <div className="ai-workbench-feature-divider">管理配置</div>
                {adminFeatures.map(item => <button key={item.view} type="button" onClick={() => onModuleViewChange?.(item.view)}>
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={item.path} /></svg>
                  <span>{item.label}</span>
                </button>)}
              </>}
            </div>}
          </section>}
          <div className="ai-workbench-history-title">
            <span>{registered.chat?.read().showingArchived ? "已归档对话" : "历史对话"}</span>
            <span className="ai-history-title-right">
              {registered.chat?.read().onToggleArchived && (
                <button
                  type="button"
                  className={`ai-workbench-text ai-archive-toggle${registered.chat?.read().showingArchived ? " is-active" : ""}`}
                  onClick={() => registered.chat?.read().onToggleArchived?.()}
                >
                  {registered.chat?.read().showingArchived
                    ? "返回活跃"
                    : `归档夹${registered.chat?.read().archivedCount ? ` (${registered.chat?.read().archivedCount})` : ""}`}
                </button>
              )}
            </span>
          </div>
          <div className="ai-workbench-history-list">{groups.map(group => <section key={group.name} aria-label={group.name}>
            <h4 className="ai-workbench-history-group">{group.name}</h4>
            {group.items.map(entry => {
              const owner = registered[entry.mode]?.read();
              const pinId = `${entry.mode}:${entry.id}`;
              const pinned = pins.includes(pinId);
              const tone = statusTone(entry.status);
              const isRenaming = renamingKey === pinId;
              return <div key={pinId} className={`ai-workbench-history-row ${entry.mode === mode && entry.id === surface?.selectedId ? "is-selected" : ""} ${pinned ? "is-pinned-row" : ""}`}>
                {isRenaming ? (
                  <form className="ai-history-rename-form" onSubmit={(e) => { e.preventDefault(); void commitRename(entry.mode, entry.id); }}>
                    <input
                      aria-label={`重命名对话 ${entry.title}`}
                      value={renameDraft}
                      maxLength={120}
                      autoFocus
                      onChange={e => setRenameDraft(e.target.value)}
                      onBlur={() => void commitRename(entry.mode, entry.id)}
                      onKeyDown={e => { if (e.key === "Escape") { e.preventDefault(); setRenamingKey(""); } }}
                    />
                  </form>
                ) : (
                  <button type="button" title={entry.badge ? `${entry.title || "新对话"} · ${entry.badge}` : (entry.title || "新对话")} disabled={owner?.busy} onClick={() => {
                    if (entry.mode === "agent" && !owner) {
                      try { localStorage.setItem(`ai-pi-v1:${email}:session`, entry.id); } catch { /* ignore */ }
                    } else {
                      // The composer can change without republishing the sidebar (e.g. staged files).
                      registered[entry.mode]?.read().onOpen(entry.id);
                    }
                    onMode(entry.mode);
                    setHistoryOpen(false);
                  }}>
                    <span className="ai-history-row-text">
                      <span className="ai-history-row-title-line">
                        {tone !== "idle" && <i className={`ai-history-status-dot is-${tone}`} aria-hidden="true" />}
                        {entry.badge && <em className={`ai-history-badge${entry.badge === "临时" ? " is-ephemeral" : ""}`}>{entry.badge}</em>}
                        <strong>{entry.title || "新对话"}</strong>
                      </span>
                    </span>
                  </button>
                )}
                {!isRenaming && <div className="ai-history-row-actions">
                  {owner?.onRename && <button type="button" className="ai-workbench-rename" aria-label={`重命名对话 ${entry.title}`} title="重命名" disabled={owner.busy} onClick={() => { setRenamingKey(pinId); setRenameDraft(entry.title || ""); }}><Icon name="edit" /></button>}
                  {owner?.onArchive && <button type="button" className="ai-workbench-rename" aria-label={`${entry.archivedAt ? "恢复" : "归档"}对话 ${entry.title}`} title={entry.archivedAt ? "移出归档" : "归档"} disabled={owner.busy} onClick={() => void owner.onArchive?.(entry.id, !entry.archivedAt)}><Icon name="box" /></button>}
                  <button type="button" className={`ai-workbench-pin ${pinned ? "is-pinned" : ""}`} aria-pressed={pinned} aria-label={`${pinned ? "取消置顶" : "置顶"}对话 ${entry.title}`} title={pinned ? "取消置顶" : "置顶"} onClick={() => togglePin(pinId)}><Icon name={pinned ? "star-filled" : "star"} /></button>
                  {owner?.canDelete && <button type="button" className="ai-workbench-delete" aria-label={`删除对话 ${entry.title}`} title="删除" disabled={owner.busy} onClick={() => owner.onDelete?.(entry.id)}><Icon name="trash" /></button>}
                </div>}
              </div>;
            })}
          </section>)}{!filtered.length && <p className="ai-history-empty">{query ? "未找到匹配的对话标题。" : "发送第一条消息后，对话会自动保存在这里。"}</p>}</div>
          {(["chat", "agent"] as const).filter(key => registered[key]?.read().hasMore).map(key => <button key={key} type="button" className="ai-workbench-text ai-history-more" disabled={registered[key]?.read().loading} onClick={() => registered[key]?.read().onMore?.()}>加载更多{key === "chat" ? "对话" : "智能体"}记录</button>)}
        </div>
        <div className="ai-workbench-history-foot ai-workbench-account">
          <span className="ai-workbench-user-avatar" aria-hidden="true">{(currentUser?.displayName || currentUser?.email || "我").slice(0, 1)}</span>
          <div><strong>{currentUser?.displayName || currentUser?.email || "未登录"}</strong>{(currentUser?.roleLabel || currentUser?.scopeRestricted !== undefined) && <small>{[currentUser?.roleLabel, currentUser?.scopeRestricted === true ? "限定范围" : currentUser?.scopeRestricted === false ? "全店范围" : ""].filter(Boolean).join(" · ")}</small>}</div>
          {canManage && onModuleViewChange && <button type="button" className="ai-workbench-icon" aria-label="AI 配置设置" title="配置设置" onClick={() => onModuleViewChange("configuration")}><Icon name="gear" /></button>}
        </div>
      </aside>
      <div className="ai-unified-main">
        <header className="ai-unified-header">
          <div className="ai-unified-header-left">
            {(sideCollapsed || narrow) && <button type="button" className="ai-workbench-icon" aria-label="显示或收起会话栏" title="展开侧边栏" aria-expanded={sideExpanded} onClick={toggleSide}><Icon name="panel" /></button>}
            <h2 className="ai-unified-title" title={surface?.title || "新对话"}>{surface?.title || "新对话"}</h2>
            {surface?.titleBadge && <em className={`ai-history-badge${surface.titleBadge === "临时" ? " is-ephemeral" : ""}`}>{surface.titleBadge}</em>}
            <span className={`ai-unified-mode-badge${mode === "agent" ? " is-agent" : ""}`}>{mode === "chat" ? "对话" : "智能体"}</span>
          </div>
          {surface?.headerSlot && <div className="ai-unified-header-center">{surface.headerSlot}</div>}
          <div className="ai-unified-header-right">
            <HeaderMoreMenu surface={surface} />
          </div>
        </header>
        <div className="ai-unified-surfaces">
          {children}
        </div>
      </div>
    </div>
  </article></NavContext.Provider></SurfaceContext.Provider>;
}

export function AiConversationComposer({
  input,
  tools,
  actions,
  context,
  options,
  afterCard,
  dragActive = false,
}: {
  input: ReactNode;
  leading?: ReactNode;
  primaryAction?: ReactNode;
  tools?: ReactNode;
  actions?: ReactNode;
  context?: ReactNode;
  options?: ReactNode;
  afterCard?: ReactNode;
  note?: ReactNode;
  dragActive?: boolean;
}) {
  return <div className="ai-workbench-composer-area ai-conversation-composer">
    {options}
    <div className={`ai-workbench-composer ai-composer-card ai-composer-unified${dragActive ? " is-drag-active" : ""}`}>
      {context}
      <div className="ai-composer-field-wrap">{input}</div>
      {(tools || actions) && (
        <div className="ai-composer-foot">
          <div className="ai-conversation-tools">{tools}</div>
          <div className="ai-conversation-send-tools">{actions}</div>
        </div>
      )}
    </div>
    {afterCard}
  </div>;
}
