"use client";

import { useEffect, useState } from "react";
import { actionLabel, describeAuditChange } from "@/lib/auth/access-form";

type Audit = { sequence: number; actorEmail: string; targetEmail: string; action: string; before: unknown; after: unknown; reason: string; occurredAt: string };

function formatTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(date);
}

export default function AuditPane({ accounts, roleName, storeName, onRefresh }: {
  accounts: Array<{ email: string; displayName: string }>;
  roleName: (code: string) => string;
  storeName: (storeKey: string) => string;
  /** The accounts are read again together with the audits, as the earlier page did. */
  onRefresh: () => void;
}) {
  const [target, setTarget] = useState("");
  const [reload, setReload] = useState(0);
  const [result, setResult] = useState<{ key: string; items: Audit[]; error: string } | null>(null);
  const key = `${target}\n${reload}`;
  const loading = result?.key !== key;

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const query = new URLSearchParams({ page: "1", pageSize: "30", ...(target ? { targetEmail: target } : {}) });
        const response = await fetch(`/api/access-control/audits?${query}`, { cache: "no-store", signal: controller.signal });
        const payload = await response.json().catch(() => null) as { items?: unknown; error?: unknown } | null;
        if (!response.ok) throw new Error(typeof payload?.error === "string" ? payload.error : "权限审计加载失败");
        if (!Array.isArray(payload?.items)) throw new Error("权限服务返回格式无效");
        setResult({ key, items: payload.items as Audit[], error: "" });
      } catch (reason) {
        // An aborted request belongs to a filter the person has already left.
        if (!controller.signal.aborted) setResult({ key, items: [], error: reason instanceof Error ? reason.message : "权限审计加载失败" });
      }
    })();
    return () => controller.abort();
  }, [key, target]);

  return <section className="panel access-control-audits">
      <div className="section-header">
        <div><h2>权限审计</h2><p>最近 30 条追加式变更记录；审计不可从页面修改或删除</p></div>
        <div className="perm-toolbar">
          <select aria-label="只看某个账号" value={target} onChange={(event) => setTarget(event.target.value)}>
            <option value="">全部账号</option>
            {accounts.map((account) => <option key={account.email} value={account.email}>{account.displayName}</option>)}
          </select>
          <button type="button" className="secondary-button" disabled={loading} onClick={() => { setReload((value) => value + 1); onRefresh(); }}>刷新</button>
        </div>
      </div>
      <div className="access-control-audit-list">
        {!loading && result.items.map((audit) => <article key={audit.sequence}>
          <time>{formatTime(audit.occurredAt)}</time>
          <strong>{audit.targetEmail || "权限域"}</strong>
          <span>{actionLabel(audit.action)}<br /><small>{describeAuditChange(audit.before, audit.after, { role: roleName, store: storeName })}</small></span>
          <small>{audit.actorEmail}{audit.reason ? ` · ${audit.reason}` : ""}</small>
        </article>)}
        {loading && <p className="soft-text">正在读取审计…</p>}
        {!loading && result.error && <p className="soft-text" role="alert">{result.error}</p>}
        {!loading && !result.error && result.items.length === 0 && <p className="soft-text">{target ? "这个账号暂无权限变更审计。" : "暂无权限变更审计。"}</p>}
      </div>
    </section>;
}
