"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import Dialog from "@/app/ui/dialog";
import {
  EMPTY_FORM, boundStores, buildSubmission, dataText, formFromUser, needsUnrestrictedConfirm, newStaffEmail, unbindPayload,
  type AccessForm, type AccessUser,
} from "@/lib/auth/access-form";
import AuditPane from "./access-control/audit-pane";
import AccessEventsPane from "./access-control/access-events-pane";
import UnbindDialog from "./access-control/unbind-dialog";
import AccessUserForm, { storeNamer, type Role, type StoreOption } from "./access-control/user-form";
import "./access-control-management.css";

type Pane = "users" | "access" | "audit";
const PANES: ReadonlyArray<{ id: Pane; label: string; later?: boolean }> = [
  { id: "users", label: "账号与权限" },
  { id: "access", label: "登录与访问" },
  { id: "audit", label: "权限审计" },
];

type Prompt =
  | { kind: "blocked"; message: string; conflictEmail?: string }
  | { kind: "unrestricted"; name: string; payload: Record<string, unknown> }
  | { kind: "unbind" };

class SaveError extends Error {
  constructor(message: string, readonly code: string) { super(message); }
}

function errorMessage(payload: unknown, fallback: string) {
  return payload && typeof payload === "object" && "error" in payload && typeof payload.error === "string"
    ? payload.error
    : fallback;
}

async function sendUser(method: "POST" | "PUT", email: string, payload: Record<string, unknown>): Promise<AccessUser> {
  const url = method === "POST" ? "/api/access-control/users" : `/api/access-control/users/${encodeURIComponent(email)}`;
  const response = await fetch(url, { method, headers: { "content-type": "application/json" }, body: JSON.stringify(payload) });
  const result: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const code = (result as { code?: unknown } | null)?.code;
    throw new SaveError(errorMessage(result, "用户权限保存失败"), typeof code === "string" ? code : "");
  }
  const saved = (result as { user?: AccessUser }).user;
  if (!saved) throw new Error("权限服务未返回已保存用户");
  return saved;
}

export default function AccessControlManagement({ canManage }: { canManage: boolean }) {
  const [roles, setRoles] = useState<Role[]>([]);
  const [users, setUsers] = useState<AccessUser[]>([]);
  const [stores, setStores] = useState<StoreOption[]>([]);
  const [storeError, setStoreError] = useState("");
  const storeController = useRef<AbortController | null>(null);
  const [form, setForm] = useState<AccessForm>(EMPTY_FORM);
  // The account as last saved; null while a new one is being entered.
  const [saved, setSaved] = useState<AccessUser | null>(null);
  const [pane, setPane] = useState<Pane>("users");
  const [query, setQuery] = useState("");
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false);
  const [prompt, setPrompt] = useState<Prompt | null>(null);
  const [auditVersion, setAuditVersion] = useState(0);
  const generation = useRef(0);
  const requestController = useRef<AbortController | null>(null);
  const top = useRef<HTMLDivElement>(null);

  const load = useCallback(async (): Promise<AccessUser[] | null> => {
    if (!canManage) return null;
    const current = ++generation.current;
    setState("loading");
    setError("");
    requestController.current?.abort();
    const controller = new AbortController();
    requestController.current = controller;
    try {
      const responses = await Promise.all([
        "/api/access-control/roles", "/api/access-control/users?page=1&pageSize=100",
      ].map((url) => fetch(url, { cache: "no-store", signal: controller.signal })));
      const payloads = await Promise.all(responses.map((response) => response.json().catch(() => null))) as unknown[];
      const failed = responses.findIndex((response) => !response.ok);
      if (failed >= 0) throw new Error(errorMessage(payloads[failed], "权限数据加载失败"));
      if (current !== generation.current) return null;
      const [roleItems, userItems] = payloads.map((payload) => (payload as { items?: unknown }).items);
      if (!Array.isArray(roleItems) || !Array.isArray(userItems)) throw new Error("权限服务返回格式无效");
      setRoles(roleItems as Role[]);
      setUsers(userItems as AccessUser[]);
      setState("ready");
      return userItems as AccessUser[];
    } catch (reason) {
      if (current !== generation.current || controller.signal.aborted) return null;
      setError(reason instanceof Error ? reason.message : "权限数据加载失败");
      setState("error");
      return null;
    } finally {
      if (requestController.current === controller) requestController.current = null;
    }
  }, [canManage]);

  // Read on its own: without the store names everything else on the page still works.
  const loadStores = useCallback(async () => {
    if (!canManage) return;
    storeController.current?.abort();
    const controller = new AbortController();
    storeController.current = controller;
    setStoreError("");
    try {
      const response = await fetch("/api/access-control/stores", { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as { items?: unknown } | null;
      if (!response.ok) throw new Error(errorMessage(payload, "店铺名单读取失败"));
      if (!Array.isArray(payload?.items)) throw new Error("权限服务返回格式无效");
      if (!controller.signal.aborted) setStores(payload.items as StoreOption[]);
    } catch (reason) {
      if (!controller.signal.aborted) setStoreError(reason instanceof Error ? reason.message : "店铺名单读取失败");
    }
  }, [canManage]);

  useEffect(() => {
    const timer = window.setTimeout(() => { void load(); void loadStores(); }, 0);
    return () => { window.clearTimeout(timer); generation.current += 1; requestController.current?.abort(); storeController.current?.abort(); };
  }, [load, loadStores]);

  const visibleUsers = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return needle ? users.filter((user) => `${user.email}\n${user.displayName}`.toLowerCase().includes(needle)) : users;
  }, [query, users]);

  const storeName = useMemo(() => storeNamer(stores), [stores]);
  const roleName = useCallback((code: string) => roles.find((role) => role.code === code)?.label ?? code, [roles]);

  const select = (user: AccessUser | null) => {
    setSaved(user);
    setForm(user ? formFromUser(user) : EMPTY_FORM);
    setNotice("");
    setError("");
  };

  const finish = async (user: AccessUser, message: string) => {
    select(user);
    setNotice(message);
    setAuditVersion((value) => value + 1);
    top.current?.scrollIntoView({ block: "start" });
    await load();
  };

  const run = async (action: () => Promise<void>, email: string) => {
    if (!canManage || saving) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      await action();
      setPrompt(null);
    } catch (reason) {
      // Only a newer version is cured by reading again; other refusals keep what was typed.
      const conflict = reason instanceof SaveError && reason.code === "version_conflict" && saved !== null;
      setPrompt({ kind: "blocked", message: reason instanceof Error ? reason.message : "用户权限保存失败", ...(conflict ? { conflictEmail: email } : {}) });
    } finally {
      setSaving(false);
    }
  };

  const save = (payload: Record<string, unknown>) => {
    const email = String(payload.email);
    const creating = saved === null;
    return run(async () => {
      const user = await sendUser(creating ? "POST" : "PUT", email, payload);
      await finish(user, creating ? "用户已创建并写入权限审计。" : "用户角色、状态与数据范围已更新并写入权限审计。");
    }, email);
  };

  const submit = () => {
    const submission = buildSubmission(form, saved);
    if ("problem" in submission) setPrompt({ kind: "blocked", message: submission.problem });
    else if (needsUnrestrictedConfirm(form, saved)) setPrompt({ kind: "unrestricted", name: form.displayName.trim(), payload: submission.payload });
    else void save(submission.payload);
  };

  const unbind = (reason: string) => {
    if (!saved) return;
    void run(async () => {
      const user = await sendUser("PUT", saved.email, unbindPayload(saved, reason));
      await finish(user, "已解除店铺绑定并停用账号，已写入权限审计。");
    }, saved.email);
  };

  const revokeSessions = () => {
    if (!saved) return;
    void run(async () => {
      const resp = await fetch(`/api/access-control/users/${encodeURIComponent(saved.email)}/sessions/revoke`, { method: "POST" });
      const data = await resp.json().catch(() => null) as { revokedCount?: number; error?: string } | null;
      if (!resp.ok) throw new SaveError(errorMessage(data, "踢下线失败"), "");
      setNotice(`已踢下线 ${data?.revokedCount ?? 0} 个活跃会话。`);
    }, saved.email);
  };

  // Never retried automatically: the person looks at what changed and decides again.
  const reloadAccount = async (email: string) => {
    setPrompt(null);
    const fresh = (await load())?.find((user) => user.email === email);
    if (fresh) select(fresh);
  };

  const moveTab = (event: KeyboardEvent<HTMLButtonElement>, current: Pane) => {
    const step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const next = PANES[(PANES.findIndex((item) => item.id === current) + step + PANES.length) % PANES.length].id;
    setPane(next);
    document.getElementById(`access-tab-${next}`)?.focus();
  };

  if (!canManage) {
    return <section className="panel data-state data-state-error" role="alert">
      <span className="state-symbol" aria-hidden="true">!</span>
      <strong>需要无限制管理员权限</strong>
      <p>用户、角色、数据范围与权限审计仅允许数据范围不受限的管理员查看和修改。</p>
    </section>;
  }
  if (state === "loading" && users.length === 0) {
    return <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在读取权限权威数据</strong><p>从 Django/PostgreSQL 加载用户、角色与审计…</p></section>;
  }

  return <div ref={top}>
    <div className="subnav settings-master-subnav" role="tablist" aria-label="权限设置分段">
      {PANES.map((item) => <button type="button" key={item.id} id={`access-tab-${item.id}`} role="tab" className={pane === item.id ? "active" : ""}
        aria-selected={pane === item.id} tabIndex={pane === item.id ? 0 : -1} onClick={() => setPane(item.id)} onKeyDown={(event) => moveTab(event, item.id)}
      >{item.label}{item.later && <i className="perm-tag later">后续开放</i>}</button>)}
    </div>
    <div className="access-control-layout" role="tabpanel" aria-labelledby={`access-tab-${pane}`}>
      {(error || notice) && <section className={`inventory-feedback ${error ? "inventory-feedback-error" : "inventory-feedback-success"}`} role={error ? "alert" : "status"}>
        <span>{error ? "!" : "✓"}</span><div><strong>{error ? "处理失败" : "已完成"}</strong><p>{error || notice}</p></div>
        {error && state === "error" && <button type="button" className="secondary-button" onClick={() => void load()}>重试</button>}
      </section>}
      {storeError && <section className="inventory-feedback inventory-feedback-error" role="alert">
        <span>!</span><div><strong>店铺名单读取失败</strong><p>{storeError}。账号照常可看可改，暂时不能按店名选店。</p></div>
        <button type="button" className="secondary-button" onClick={() => void loadStores()}>重试</button>
      </section>}

      {pane === "users" && <>
        <section className="access-control-summary">
          {roles.map((role) => <article className="panel" key={role.code}>
            <small>{role.code}</small><strong>{role.label}</strong><p>{role.description}</p><em>{role.permissions.length} 项固定权限</em>
          </article>)}
        </section>
        <section className="settings-grid access-control-grid">
          <article className="panel settings-menu access-control-users">
            <div className="section-header"><div><h2>系统用户</h2><p>{users.length} 个已登记账号</p></div><button type="button" className="secondary-button" disabled={saving} onClick={() => select(null)}>新增用户</button></div>
            <input type="search" aria-label="搜索用户" placeholder="搜索邮箱或名称" value={query} onChange={(event) => setQuery(event.target.value)} />
            <div className="access-control-user-list">
              {visibleUsers.map((user) => {
                const listed = formFromUser(user);
                const hasStore = boundStores(user).length > 0;
                return <button type="button" key={user.email} disabled={saving} className={`perm-user ${saved?.email === user.email ? "active" : ""}`} onClick={() => select(user)}>
                  <span>{user.role.slice(0, 1).toUpperCase()}</span>
                  <div>
                    <strong>{user.displayName}{user.jobLabel && <i className="perm-tag job">{user.jobLabel}</i>}{listed.mode === "store" && !hasStore && <i className="perm-tag warn">未分配</i>}</strong>
                    <small>{user.email}</small>
                    <small className="sub">{dataText(listed, storeName)}{hasStore ? (user.canViewCost ? " · 能看成本" : " · 不看成本") : ""}</small>
                  </div>
                  <em className={user.status}>{user.status === "active" ? "启用" : "停用"}</em>
                </button>;
              })}
            </div>
          </article>
          <AccessUserForm form={form} saved={saved} roles={roles} stores={stores} saving={saving} onChange={setForm} onSave={submit}
            storesFailed={Boolean(storeError)} onRetryStores={() => void loadStores()}
            onUnbind={() => setPrompt({ kind: "unbind" })}
            onRevokeSessions={revokeSessions}
            onGenerateEmail={() => setForm((value) => ({ ...value, email: newStaffEmail(new Set(users.map((user) => user.email)), (length) => crypto.getRandomValues(new Uint8Array(length))) }))} />
        </section>
      </>}

      {pane === "access" && <AccessEventsPane storeName={storeName} />}

      {pane === "audit" && <AuditPane key={auditVersion} accounts={users} roleName={roleName} storeName={storeName} onRefresh={() => void load()} />}
    </div>

    {prompt?.kind === "blocked" && <Dialog open onClose={() => setPrompt(null)} dialogId="access-blocked-dialog" ariaLabel="还不能保存" className="perm-dialog">
      <h2>还不能保存</h2>
      {prompt.message}
      <div className="acts">
        {prompt.conflictEmail
          ? <><button type="button" className="secondary-button" onClick={() => setPrompt(null)}>取消</button>
            <button type="button" className="primary-button" onClick={() => void reloadAccount(prompt.conflictEmail!)}>刷新这个账号</button></>
          : <button type="button" className="primary-button" onClick={() => setPrompt(null)}>知道了</button>}
      </div>
    </Dialog>}
    {prompt?.kind === "unrestricted" && <Dialog open onClose={() => { if (!saving) setPrompt(null); }} dialogId="access-unrestricted-dialog" ariaLabel="改成不限制" className="perm-dialog">
      <h2>改成“不限制”？</h2>
      <b>{prompt.name}</b> 将能看全部店铺的数据，包括成本和毛利。给同事开账号一般不用这个。
      <div className="acts">
        <button type="button" className="secondary-button" disabled={saving} onClick={() => setPrompt(null)}>取消</button>
        <button type="button" className="perm-kill" disabled={saving} onClick={() => void save(prompt.payload)}>确认改成不限制</button>
      </div>
    </Dialog>}
    {prompt?.kind === "unbind" && saved && <UnbindDialog name={saved.displayName} storeNames={boundStores(saved).map(storeName).join("、")}
      busy={saving} onCancel={() => setPrompt(null)} onConfirm={unbind} />}
  </div>;
}
