"use client";

import { useEffect, useRef, useState } from "react";
import "./development-board.css";

const labels = {
  draft: "待补方案", todo: "待施工", doing: "施工中", blocked: "已阻塞", ready: "待合并",
  merged: "待上线", published: "待验收", accepted: "已验收", done: "合并交付",
};
const views = { plans: "施工方案", board: "开发看板", issues: "问题追踪", releases: "发布记录" };
type State = keyof typeof labels;
type View = keyof typeof views;
type Card = {
  id: string; title: string; owner?: string; state: State; branch?: string; parent?: string;
  reason?: string; commit?: string; version?: string; updated?: string; acceptedAt?: string;
};
type Plan = { id: string; title: string; completed: number; total: number; cards: Card[]; body?: string };
type Snapshot = {
  origin: string; release: { commit: string; at: string } | null; warnings: string[];
  counts: Record<State, number>; planCount: number; items: Plan[]; total: number; size: number; page: number;
};
const lanes: [string, State[]][] = [
  ["待施工", ["draft", "todo"]], ["施工中", ["doing", "blocked"]], ["待合并", ["ready"]],
  ["待上线", ["merged"]], ["待验收", ["published"]], ["已交付", ["accepted", "done"]],
];
const endpoint = "/api/access-control/dev-board";
const short = (s?: string) => s?.slice(0, 8) || "—";
const date = (s?: string) => s ? new Date(s).toLocaleString("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
}) : "—";

function Badge({ state }: { state: State }) {
  return <span className={"db-badge db-" + state}>{labels[state]}</span>;
}

function Milestones({ plan, accept, busy }: { plan: Plan; accept: (card: Card) => void; busy: boolean }) {
  return <div className="db-steps">{plan.cards.map(card => <div className="db-step" key={card.id}>
    <div>
      <strong>{card.parent ? "问题 · 关联 " + card.parent : card.id}　{card.title}</strong>
      <small>{[card.owner || "未分配", card.branch, card.commit && "提交 " + short(card.commit),
        card.acceptedAt ? "验收 " + date(card.acceptedAt) : card.updated && "更新 " + date(card.updated)].filter(Boolean).join(" · ")}</small>
      {card.reason && <p className="db-error">{card.reason}</p>}
    </div>
    <Badge state={card.state} />
    {card.state === "published" && <button type="button" className="primary-button" disabled={busy}
      onClick={() => accept(card)}>确认验收</button>}
  </div>)}</div>;
}

function overall(plan: Plan): State {
  const states = plan.cards.map(c => c.state);
  return (["draft", "blocked", "doing", "ready", "merged", "published", "todo", "accepted", "done"] as const)
    .find(s => states.includes(s)) || "todo";
}

export default function DevelopmentBoard({ canManage }: { canManage: boolean }) {
  const [view, setView] = useState<View>("plans");
  const [filter, setFilter] = useState("");
  const [input, setInput] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [detail, setDetail] = useState("");
  const [tick, setTick] = useState(0);
  const [result, setResult] = useState<{ key: string; data: Snapshot } | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const generation = useRef(0);
  const key = new URLSearchParams(detail ? { plan: detail } : { view, q, state: filter, page: String(page) }).toString();
  const data = result?.key === key ? result.data : null;

  useEffect(() => {
    if (!canManage) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") setTick(t => t + 1);
    }, 60000);
    return () => window.clearInterval(timer);
  }, [canManage]);

  useEffect(() => {
    if (!canManage) return;
    const id = ++generation.current;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    fetch(endpoint + "?" + key, { cache: "no-store", signal: controller.signal })
      .then(async response => {
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "读取看板失败");
        if (id === generation.current && !controller.signal.aborted) setResult({ key, data: payload });
      })
      .catch(reason => {
        if (id === generation.current && !controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : "读取失败，请刷新");
          setResult(null);
        }
      })
      .finally(() => { if (id === generation.current && !controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [key, tick, canManage]);

  const switchView = (next: View, state = "") => {
    setView(next); setFilter(state); setPage(1); setQ(""); setInput(""); setDetail(""); setNotice("");
  };
  async function accept(card: Card) {
    if (!card.version || saving || !window.confirm("确认已验收「" + card.title + "」？将记录当前管理员和版本。")) return;
    setSaving(true); setNotice("");
    try {
      const response = await fetch(endpoint, { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ plan: detail, task: card.id, version: card.version }) });
      const body = await response.json();
      setNotice(response.ok ? "已记录本次验收。" : body.error || "验收失败，请刷新核对。");
    } catch {
      setNotice("未收到验收回执，请核对状态后再操作。");
    } finally {
      setSaving(false); setTick(t => t + 1);
    }
  }
  if (!canManage) return <section className="panel">仅数据范围不受限的管理员可查看开发管理。</section>;
  const current = data?.items[0];
  const metrics = [
    ["施工方案", data?.planCount, ""], ["施工中", data?.counts.doing, "doing"],
    ["受阻任务", data?.counts.blocked, "blocked"], ["待合并", data?.counts.ready, "ready"],
    ["待上线", data?.counts.merged, "merged"], ["待验收", data?.counts.published, "published"],
  ] as const;
  return <div className="dev-board" aria-busy={loading}>
    <section className="panel db-top">
      <div className="db-header">
        <div><h2>开发管理</h2><small>主线 {short(data?.origin)}　·　{data?.release
          ? "最近发布 " + short(data.release.commit) + "　" + date(data.release.at) : "暂无可核对的发布回执"}</small></div>
        <button className="secondary-button" disabled={loading} onClick={() => setTick(t => t + 1)}>{loading ? "同步中…" : "刷新进度"}</button>
      </div>
      <div className="db-metrics">{metrics.map(([name, number, state]) =>
        <button key={name} type="button" onClick={() => switchView(state ? "board" : "plans", state)}
          className={(state === "blocked" && number ? "db-warn " : "") + (filter === state && state ? "selected" : "")}>
          <span>{name}</span><b>{number ?? "—"}</b></button>)}</div>
      {data && data.warnings.length > 0 && <details className="db-warning">
        <summary>{data.warnings.length} 项需要核对</summary>
        {data.warnings.map(w => <p key={w}>{w}</p>)}
      </details>}
    </section>
    {notice && <div role="status" className="db-warning">{notice}</div>}
    {error && <div role="alert" className="db-error">{error}</div>}
    {detail ? <section className="panel">
      <button type="button" className="db-link" onClick={() => { setDetail(""); setNotice(""); }}>← 返回{views[view]}</button>
      {current ? <>
        <div className="db-header"><h2>{current.title}</h2><strong>{current.completed} / {current.total} 已交付</strong></div>
        {current.body ? <details className="db-source"><summary>查看施工方案原文</summary><pre>{current.body}</pre></details>
          : <p>此分支尚未登记施工方案，请在对应工作树添加正式方案并关联任务。</p>}
        <Milestones plan={current} accept={accept} busy={saving || loading} />
      </> : !loading && !error && <p>该方案已变更，请返回列表。</p>}
    </section> : <section className="panel db-list">
      <div className="db-header">
        <nav aria-label="开发管理视图">{(Object.keys(views) as View[]).map(v =>
          <button type="button" key={v} aria-pressed={view === v} onClick={() => switchView(v)}>{views[v]}</button>)}</nav>
        <form onSubmit={e => { e.preventDefault(); setPage(1); setQ(input.trim()); }}>
          <select aria-label="任务状态" value={filter} onChange={e => { setFilter(e.target.value); setPage(1); }}>
            <option value="">全部状态</option>
            {Object.entries(labels).map(([value, title]) => <option key={value} value={value}>{title}</option>)}
          </select>
          <input type="search" placeholder="方案、负责人或分支" aria-label="查找任务" value={input} maxLength={120}
            onChange={e => { setInput(e.target.value); if (!e.target.value) { setQ(""); setPage(1); } }} />
          <button className="primary-button" type="submit">查询</button>
        </form>
      </div>
      {view === "plans" && <small>交付进度按已上线及无需上线的已合并任务计算，包含关联问题。验收单独记录。</small>}
      {view === "releases" && <small>列出各任务的合并提交及最近一次成功发布所覆盖的版本，合并交付项无需发布。</small>}
      {data && data.items.length > 0 && (view === "board" ? <div className="db-lanes">
        {lanes.map(([name, states]) => {
          const rows = data.items.filter(p => states.includes(p.cards[0].state));
          return <div className="db-lane" key={name}><h3>{name} <span>{rows.length}</span></h3>
            {rows.map(p => {
              const c = p.cards[0];
              return <button type="button" key={p.id + "/" + c.id} onClick={() => setDetail(p.id)}>
                <small>{p.title}</small><strong>{c.title}</strong>
                {c.reason && <p className="db-error">{c.reason}</p>}
                <Badge state={c.state} /><small>{c.owner || "未分配"}</small>
              </button>;
            })}</div>;
        })}
      </div> : <div className="db-table"><table>
        <thead><tr><th>{view === "plans" ? "施工方案" : "任务 / 施工方案"}</th><th>负责人</th>
          <th>{view === "plans" ? "交付进度" : view === "issues" ? "问题与阻塞" : "合并提交"}</th>
          <th>当前状态</th><th>最近更新</th><th /></tr></thead>
        <tbody>{data.items.map(p => {
          const c = p.cards[0];
          const percent = Math.round(100 * p.completed / p.total);
          const updated = p.cards.map(card => card.acceptedAt || card.updated || "").sort().pop();
          return <tr key={p.id + "/" + c.id}>
            <td><button type="button" className="db-link" onClick={() => setDetail(p.id)}>{view === "plans" ? p.title : c.title}</button>
              <small>{view === "plans" ? p.id : p.title}</small></td>
            <td>{Array.from(new Set(p.cards.map(card => card.owner).filter(Boolean))).join("、") || "—"}</td>
            <td>{view === "plans" ? <div className="db-progress"><progress max="100" value={percent} />
              <strong>{percent}%</strong><small>{p.completed} / {p.total}</small></div> :
              view === "issues" ? (c.reason || "关联阶段 " + c.parent) : <code>{short(c.commit)}</code>}</td>
            <td><Badge state={overall(p)} /></td><td>{date(updated)}</td>
            <td><button className="db-link" type="button" onClick={() => setDetail(p.id)}>详情 →</button></td>
          </tr>;
        })}</tbody>
      </table></div>)}
      {data && !data.items.length && <p className="db-empty">{q || filter ? "没有符合条件的任务" :
        view === "issues" ? "暂无关联问题或受阻任务" : view === "releases" ? "暂无交付记录" : "暂无任务。正式方案放入 docs/dev-board 后自动建卡。"}</p>}
      {data && <footer><small>共 {data.total} {view === "plans" ? "份方案（含待补）" : "项任务"}　·　每分钟同步</small>
        <div><button className="secondary-button" disabled={page === 1} onClick={() => setPage(page - 1)}>上一页</button>
          <span>{page} / {Math.max(1, Math.ceil(data.total / data.size))}</span>
          <button className="secondary-button" disabled={page * data.size >= data.total} onClick={() => setPage(page + 1)}>下一页</button></div>
      </footer>}
    </section>}
  </div>;
}
