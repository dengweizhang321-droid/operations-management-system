"use client";

import { Fragment, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { buildShopFollowupAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "./ai-page-context-provider";
import { ApiError } from "@/lib/http/api-error";
import { requestJson } from "@/lib/http/api-client";
import type { CurrentUser } from "./module-view-shared";
import "./import-monitor.css";
import "./shop-followup.css";

type Tone = "success" | "warning" | "danger" | "pending" | "neutral";

export type FollowupIssue = {
  id: string; version: number; title: string; sub: string; age: number;
  latest: string; latestDate: string; latestValue: string; latestValueDate: string; first: string; firstDate: string;
  next: string; noticeLabel: string; noticeTone: Tone; ignored: boolean; ignoreReason: string;
  found: string[]; checked: string[]; unknown: string[]; summary: string; history: string[];
  feedback: "" | "useful" | "useless"; markNote: string;
};

export type FollowupOverview = {
  stores: Array<{ storeKey: string; shopName: string; openCount: number }>;
  storeKey: string;
  today: null | {
    isToday: boolean; checkDate: string; checkedAtText: string; footer: string;
    rows: Array<{ label: string; text: string; tag: { label: string; tone: Tone } }>;
  };
  issues: FollowupIssue[];
  openCount: number;
  pagination: { page: number; pageSize: number; total: number; truncated: boolean };
  feedbackStats: { useful: number; useless: number; unmarked: number };
  allStoresStats: null | {
    shops: number; useful: number; useless: number; unmarked: number; allTime: { useful: number; useless: number };
  };
  warnings: string[];
};

type ListView = "open" | "closed";
type Loaded = { key: string; data: FollowupOverview };

const PAGE_SIZE = 20;

export function resolveFollowupClosedDisplay(
  issue: Pick<FollowupIssue, "latest" | "latestDate" | "next">,
): { latest: string; latestDate: string } {
  const latestDate = issue.latestDate || "";
  if (
    issue.next === "—"
    && (
      issue.latest === "已安排备货"
      || (
        issue.latest === "已恢复"
        && (latestDate === "已有备货计划" || latestDate.startsWith("已有备货计划"))
      )
    )
  ) {
    return {
      latest: "已安排备货",
      latestDate: "已有备货计划（实际到货以库存恢复为准）",
    };
  }
  return { latest: issue.latest, latestDate: issue.latestDate };
}

function Badge({ tone, label }: { tone: Tone; label: string }) {
  return <span className={`import-run-badge is-${tone}`}>{label}</span>;
}

export default function ShopFollowupView({ currentUser }: { currentUser: CurrentUser | null }) {
  const canEdit = currentUser?.role === "operator" || currentUser?.role === "admin";
  const [storeKey, setStoreKey] = useState("");
  const [view, setView] = useState<ListView>("open");
  const [page, setPage] = useState(1);
  const [refresh, setRefresh] = useState(0);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [loading, setLoading] = useState(true);
  const [readError, setReadError] = useState<{ message: string; forbidden: boolean; config: boolean } | null>(null);
  const [conflict, setConflict] = useState(false);
  const [expanded, setExpanded] = useState("");
  const [busy, setBusy] = useState("");
  const [toast, setToast] = useState("");
  const [ignoring, setIgnoring] = useState<FollowupIssue | null>(null);
  const [reason, setReason] = useState("");
  const [reasonError, setReasonError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const announceRefresh = useRef(false);
  const requestKey = `${storeKey}|${view}|${page}`;

  useEffect(() => {
    // 切换店铺或列表时取消旧请求，旧结果不能盖住新的。
    const controller = new AbortController();
    const query = new URLSearchParams({ view, page: String(page), pageSize: String(PAGE_SIZE) });
    if (storeKey) query.set("storeKey", storeKey);
    setLoading(true);
    requestJson<FollowupOverview>(`/api/workflow/shop-followup?${query}`, { signal: controller.signal })
      .then((data) => {
        if (controller.signal.aborted) return;
        setLoaded({ key: requestKey, data });
        setReadError(null);
        setLoading(false);
        if (announceRefresh.current) setToast("已重新读取。");
        announceRefresh.current = false;
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        announceRefresh.current = false;
        setReadError({
          message: error instanceof Error ? error.message : "读取失败",
          forbidden: error instanceof ApiError && error.status === 403,
          config: error instanceof ApiError && error.message.startsWith("配置写错"),
        });
        setLoading(false);
      });
    return () => controller.abort();
  }, [requestKey, storeKey, view, page, refresh, currentUser?.email, currentUser?.role]);

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(""), 3200);
    return () => clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (ignoring && !element.open) element.showModal();
    if (!ignoring && element.open) element.close();
  }, [ignoring]);

  const data = loaded?.data ?? null;
  const current = loaded?.key === requestKey ? loaded.data : null;
  // 换了店铺但还没读到时，不把上一家店的数字挂在新店铺名下；下拉框仍用上次的店铺清单。
  const shown = data && (!storeKey || data.storeKey === storeKey) ? data : null;
  const today = shown?.today ?? null;
  const effectiveStoreKey = storeKey || data?.storeKey || "";
  const matchedShopName = data?.stores.find((store) => store.storeKey === effectiveStoreKey)?.shopName ?? "";
  const followupAiDetails = useMemo(
    () => buildShopFollowupAiPageDetails({
      view,
      matchedShopName,
      expanded,
      checkDate: today?.checkDate,
    }),
    [expanded, matchedShopName, today?.checkDate, view],
  );
  useAiPageDetails("n8n_workflows", followupAiDetails);
  const columns = canEdit ? 6 : 5;
  const reload = () => { announceRefresh.current = true; setConflict(false); setRefresh((value) => value + 1); };

  async function act(issue: FollowupIssue, action: "ignore" | "resume" | "feedback", body: Record<string, string>, done = "") {
    setBusy(issue.id);
    setConflict(false);
    try {
      await requestJson(`/api/workflow/shop-followup/issues/${issue.id}/${action}`, {
        method: "POST", body: { version: issue.version, ...body },
      });
      if (done) setToast(done);
      setIgnoring(null);
      setRefresh((value) => value + 1);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        setIgnoring(null);
        setToast("");
        setConflict(true);
        setRefresh((value) => value + 1);
      } else {
        const message = error instanceof Error ? error.message : "保存失败，请重试。";
        if (action === "ignore") setReasonError(message);
        else setToast(message);
      }
    } finally {
      setBusy("");
    }
  }

  function submitIgnore(event: FormEvent) {
    event.preventDefault();
    if (!ignoring) return;
    if (reason.trim().length < 2) {
      setReasonError("请写原因，至少 2 个字。");
      return;
    }
    void act(ignoring, "ignore", { reason: reason.trim() }, "已忽略，仍会每天复查。");
  }

  const switchList = (next: ListView) => { setView(next); setPage(1); setExpanded(""); };
  const stats = shown?.feedbackStats;
  const all = shown?.allStoresStats;
  const whenText = !shown ? (loading ? "正在读取…" : "")
    : !today ? ""
      : today.isToday ? today.checkedAtText : `今天还没检查，13:00 开始。上次检查：${today.checkDate}`;

  const strip = (
    <div className="followup-strip">
      <label>店铺{" "}
        <select value={storeKey || data?.storeKey || ""} disabled={!data}
          onChange={(event) => { setStoreKey(event.target.value); setPage(1); setExpanded(""); }}>
          {data?.stores.map((store) => <option key={store.storeKey} value={store.storeKey}>{store.shopName}（没结案 {store.openCount}）</option>)}
        </select>
      </label>
      <span role="status">{whenText}</span>
      <button type="button" className="secondary-button" onClick={reload}>刷新</button>
    </div>
  );

  const errorNotice = readError && (
    <div className="followup-notice" role="alert">
      {readError.forbidden ? readError.message
        : readError.config ? `${readError.message}。`
        : data ? "读取失败，请重试。下面是上次读到的内容，可能不是最新。" : "读取失败，请重试。"}
      {!readError.forbidden && <button type="button" className="row-action" onClick={reload}>重试</button>}
    </div>
  );

  if (shown && !today && shown.openCount === 0 && shown.pagination.total === 0) {
    return <div className="followup">{strip}{errorNotice}{shown.warnings.map((warning) => <div key={warning} className="followup-notice is-warning">{warning}。</div>)}<section className="panel followup-empty">还没有检查记录。到“AI 助理 → 定时任务”建好任务后才会检查。</section></div>;
  }

  return (
    <div className="followup">
      {strip}
      {errorNotice}
      {!canEdit && currentUser && <div className="followup-notice is-warning">当前账号只能查看；忽略和标记需要运营或管理员账号。</div>}
      {shown?.warnings.map((warning) => <div key={warning} className="followup-notice is-warning">{warning}。</div>)}

      <section className="panel followup-panel">
        <div className="followup-toolbar"><h2>今天查了哪些</h2></div>
        <div className="data-table-wrap">
          <table className="data-table followup-checks">
            <thead><tr><th>查了什么</th><th>数字</th><th>结果</th></tr></thead>
            <tbody>
              {!shown ? <tr><td colSpan={3} className="followup-blank">{loading ? "正在读取…" : "没有读到"}</td></tr>
                : !today?.isToday ? <tr><td colSpan={3} className="followup-blank">今天还没检查</td></tr>
                  : today.rows.map((row) => (
                    <tr key={row.label}>
                      <td><strong>{row.label}</strong></td>
                      <td className="followup-wrap">{row.text}</td>
                      <td><Badge tone={row.tag.tone} label={row.tag.label} /></td>
                    </tr>
                  ))}
            </tbody>
          </table>
        </div>
        {today?.isToday && <div className="followup-foot">{today.footer}</div>}
      </section>

      <section className="panel followup-panel">
        <div className="followup-toolbar">
          <h2>还没结案</h2>
          <div className="followup-toggle" role="group" aria-label="问题范围">
            <button type="button" className={view === "open" ? "active" : ""} aria-pressed={view === "open"} onClick={() => switchList("open")}>没结案{shown ? ` ${shown.openCount}` : ""}</button>
            <button type="button" className={view === "closed" ? "active" : ""} aria-pressed={view === "closed"} onClick={() => switchList("closed")}>近 14 天已结案</button>
          </div>
        </div>
        <div className="data-table-wrap followup-scroll">
          <table className="data-table followup-issues">
            <thead><tr><th>问题</th><th>第几天</th><th>最近数据</th><th>下次复查</th><th>通知</th>{canEdit && <th>操作</th>}</tr></thead>
            <tbody>
              {!current ? <tr><td colSpan={columns} className="followup-blank">{loading ? "正在读取…" : "没有读到"}</td></tr>
                : !current.issues.length ? <tr><td colSpan={columns} className="followup-blank">{view === "open" ? "没有还没结案的问题" : "近 14 天没有结案的问题"}</td></tr>
                  : current.issues.map((issue) => {
                    const open = expanded === issue.id;
                    const display = resolveFollowupClosedDisplay(issue);
                    return (
                      <Fragment key={issue.id}>
                        <tr>
                          <td className="followup-wrap">
                            <button type="button" className="followup-title" aria-expanded={open} onClick={() => setExpanded(open ? "" : issue.id)}>{issue.title}</button>
                            {issue.sub && <small>{issue.sub}</small>}
                            {issue.ignored && <Badge tone="neutral" label="已忽略" />}
                          </td>
                          <td>第 {issue.age} 天</td>
                          <td>{display.latest}<small>{display.latestDate}</small></td>
                          <td>{issue.next}</td>
                          <td><Badge tone={issue.noticeTone} label={issue.noticeLabel} /></td>
                          {canEdit && (
                            <td>
                              {(["useful", "useless"] as const).map((value) => (
                                <button key={value} type="button" className={`row-action followup-mark ${issue.feedback === value ? "active" : ""}`}
                                  aria-pressed={issue.feedback === value} disabled={busy === issue.id}
                                  onClick={() => void act(issue, "feedback", { value })}>{value === "useful" ? "有用" : "没用"}</button>
                              ))}
                              {view === "open" && (issue.ignored
                                ? <button type="button" className="row-action" disabled={busy === issue.id} onClick={() => void act(issue, "resume", {}, "已恢复跟进。")}>恢复跟进</button>
                                : <button type="button" className="row-action" disabled={busy === issue.id} onClick={() => { setReason(""); setReasonError(""); setIgnoring(issue); }}>忽略</button>)}
                              {issue.markNote && <small>{issue.markNote}</small>}
                            </td>
                          )}
                        </tr>
                        {open && (
                          <tr className="followup-detail">
                            <td colSpan={columns}>
                              <div className="followup-detail-body">
                                <div className="followup-columns">
                                  <div><h4>现象和数字</h4><ul>{issue.found.map((line) => <li key={line}>{line}</li>)}</ul></div>
                                  <div><h4>已经查到什么</h4><ul>{issue.checked.map((line) => <li key={line}>{line}</li>)}</ul></div>
                                  <div><h4>没查清什么</h4><ul className="followup-unknown">{issue.unknown.map((line) => <li key={line}>{line}</li>)}</ul></div>
                                </div>
                                {issue.summary && <p className="followup-box"><strong>小结：</strong>{issue.summary}</p>}
                                {issue.ignoreReason && <p className="followup-box">忽略原因：{issue.ignoreReason}</p>}
                                <p className="followup-box"><strong>首次</strong>（{issue.firstDate}）：{issue.first}　<strong>最新</strong>（{issue.latestValueDate}）：{issue.latestValue}</p>
                                <h4>经过</h4>
                                <ul>{issue.history.map((line, index) => <li key={`${index}-${line}`}>{line}</li>)}</ul>
                              </div>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    );
                  })}
            </tbody>
          </table>
        </div>
        {stats && <div className="followup-foot">近 14 天标了 {stats.useful + stats.useless} 条，有用 {stats.useful} 条；还有 {stats.unmarked} 条没标（不算有用）。</div>}
        {all && <div className="followup-foot">{all.shops} 家合计：近 14 天标了 {all.useful + all.useless} 条，有用 {all.useful} 条，还有 {all.unmarked} 条没标；开始至今标了 {all.allTime.useful + all.allTime.useless} 条，有用 {all.allTime.useful} 条。</div>}
        {current && current.pagination.total > current.pagination.pageSize && (
          <div className="followup-foot followup-pages">
            <span>共 {current.pagination.total} 条，第 {current.pagination.page} 页</span>
            <button type="button" className="row-action" disabled={page <= 1} onClick={() => { setPage(page - 1); setExpanded(""); }}>上一页</button>
            <button type="button" className="row-action" disabled={!current.pagination.truncated} onClick={() => { setPage(page + 1); setExpanded(""); }}>下一页</button>
          </div>
        )}
      </section>

      <dialog ref={dialog} className="import-confirm-dialog" aria-labelledby="followup-ignore-title" onClose={() => setIgnoring(null)}>
        <form onSubmit={submitIgnore}>
          <header><h3 id="followup-ignore-title">忽略这个问题</h3></header>
          <div className="import-confirm-body">
            <p>会继续复查，但不再发消息。恢复后再次出现，会当成新问题。</p>
            <textarea className="followup-reason" maxLength={200} value={reason} placeholder="原因必填，2 到 200 字" aria-label="忽略原因"
              onChange={(event) => { setReason(event.target.value); setReasonError(""); }} />
            <p className="followup-reason-error" role="alert">{reasonError}</p>
          </div>
          <footer>
            <button type="button" className="secondary-button" onClick={() => setIgnoring(null)}>取消</button>
            <button type="submit" className="primary-button" disabled={busy !== ""}>忽略</button>
          </footer>
        </form>
      </dialog>
      {toast && <div className="followup-toast" role="status">{toast}</div>}
      {conflict && <div className="followup-notice is-warning is-floating" role="alert">这条问题刚被改过，已重新读取，请再操作一次。</div>}
    </div>
  );
}
