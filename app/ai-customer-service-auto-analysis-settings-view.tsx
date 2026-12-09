"use client";

import { useCallback, useEffect, useState } from "react";
import { requestJson } from "@/lib/http/api-client";

type Config = { autoAnalysisEnabled: boolean; backlogEnabled: boolean; version: number; updatedBy: string; updatedAt: string | null };
const endpoint = "/api/ai/customer-service-auto-analysis-settings";

const when = (value: string | null) => value ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value)) : "尚未设置";

export default function AiCustomerServiceAutoAnalysisSettingsView() {
  const [draft, setDraft] = useState<Config | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const load = useCallback(async () => {
    setBusy(true); setError(""); setNotice("");
    try { setDraft((await requestJson<{ config: Config }>(endpoint)).config); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "客服自动分析开关读取失败"); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const save = async (change: Partial<Pick<Config, "autoAnalysisEnabled" | "backlogEnabled">>) => {
    if (!draft || busy) return;
    const next = { ...draft, ...change };
    setBusy(true); setError(""); setNotice("");
    try {
      const { config } = await requestJson<{ config: Config }>(endpoint, {
        method: "PATCH",
        body: { autoAnalysisEnabled: next.autoAnalysisEnabled, backlogEnabled: next.backlogEnabled, expectedVersion: draft.version },
      });
      setDraft(config);
      setNotice("客服自动分析开关已保存。");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "保存失败"); await load(); }
    finally { setBusy(false); }
  };
  return <section className="panel ai-admin-card ai-cs-auto-analysis-settings" aria-label="客服自动分析开关" aria-busy={busy}>
    <div className="section-header"><div><h3>客服自动分析</h3><p>管理员开关，控制定时任务是否自动分析新导入的客服会话；关闭后定时任务跳过分析，已在进行的批次不受影响。</p></div><button type="button" className="secondary-button" onClick={() => void load()} disabled={busy}>刷新状态</button></div>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!draft && !busy && !error && <p>正在加载…</p>}
    {draft && <fieldset disabled={busy}>
      <label className="ai-check-field"><input type="checkbox" checked={draft.autoAnalysisEnabled} onChange={(event) => void save({ autoAnalysisEnabled: event.target.checked, backlogEnabled: event.target.checked ? draft.backlogEnabled : false })} /><span>启用客服自动分析（主开关）</span></label>
      <label className="ai-check-field"><input type="checkbox" checked={draft.backlogEnabled} disabled={busy || !draft.autoAnalysisEnabled} onChange={(event) => void save({ backlogEnabled: event.target.checked })} /><span>同时分析历史积压会话</span></label>
      <small>最近更新：{draft.updatedBy ? `${draft.updatedBy} · ${when(draft.updatedAt)}` : "尚无记录（默认关闭）"}</small>
    </fieldset>}
  </section>;
}
