"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { requestJson } from "@/lib/http/api-client";

type Config = { autoAnalysisEnabled: boolean; backlogEnabled: boolean; version: number; updatedBy: string; updatedAt: string | null };
const endpoint = "/api/ai/customer-service-auto-analysis-settings";

const when = (value: string | null) => value ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value)) : "尚未设置";

// The scheduler also honours the CUSTOMER_SERVICE_AUTO_ANALYSIS / _BACKLOG_ANALYSIS env hard
// override (see auto-analysis-scheduled.ts); this admin switch alone cannot turn the lane back
// on while the env override is off. /api/customer-service/analyze already folds both gates into
// one effective state for the customer-service page, so it is reused here instead of exposing a
// second effective-state surface.
type LastRunSummary = {
  at: string;
  skipped: string | null;
  skipReasonLabel: string;
  lane?: "new" | "backlog";
  analyzed?: number;
  requested?: number;
  conflicts?: number;
  failed?: number;
  pendingCount?: number;
};

type EffectiveState = {
  enabled: boolean;
  dailyLimit: number | null;
  backlogEnabled: boolean;
  backlogDailyLimit: number | null;
  backlogLockedByDefault: boolean;
  windowHours: number | null;
  skipped: string | null;
  skipReasonLabel: string;
  lastRun: LastRunSummary | null;
} | null;

type AnalyzeAutoPayload = {
  enabled?: unknown;
  dailyLimit?: unknown;
  backlogEnabled?: unknown;
  backlogDailyLimit?: unknown;
  backlogLockedByDefault?: unknown;
  windowHours?: unknown;
  skipped?: unknown;
  skipReasonLabel?: unknown;
  lastRun?: unknown;
};

function parseLastRun(value: unknown): LastRunSummary | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  if (typeof raw.at !== "string" || typeof raw.skipReasonLabel !== "string") return null;
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : undefined);
  return {
    at: raw.at,
    skipped: typeof raw.skipped === "string" ? raw.skipped : null,
    skipReasonLabel: raw.skipReasonLabel,
    ...(raw.lane === "new" || raw.lane === "backlog" ? { lane: raw.lane } : {}),
    ...(num(raw.analyzed) !== undefined ? { analyzed: num(raw.analyzed) } : {}),
    ...(num(raw.requested) !== undefined ? { requested: num(raw.requested) } : {}),
    ...(num(raw.conflicts) !== undefined ? { conflicts: num(raw.conflicts) } : {}),
    ...(num(raw.failed) !== undefined ? { failed: num(raw.failed) } : {}),
    ...(num(raw.pendingCount) !== undefined ? { pendingCount: num(raw.pendingCount) } : {}),
  };
}

async function loadEffectiveState(signal: AbortSignal): Promise<EffectiveState> {
  const response = await fetch("/api/customer-service/analyze", { cache: "no-store", signal });
  if (!response.ok) return null;
  const payload = await response.json().catch(() => null) as { autoAnalysis?: AnalyzeAutoPayload } | null;
  const auto = payload?.autoAnalysis;
  if (typeof auto?.enabled !== "boolean") return null;
  return {
    enabled: auto.enabled,
    dailyLimit: typeof auto.dailyLimit === "number" && Number.isFinite(auto.dailyLimit) ? auto.dailyLimit : null,
    backlogEnabled: auto.backlogEnabled === true,
    backlogDailyLimit: typeof auto.backlogDailyLimit === "number" && Number.isFinite(auto.backlogDailyLimit) ? auto.backlogDailyLimit : null,
    backlogLockedByDefault: auto.backlogLockedByDefault === true,
    windowHours: typeof auto.windowHours === "number" && Number.isFinite(auto.windowHours) ? auto.windowHours : null,
    skipped: typeof auto.skipped === "string" ? auto.skipped : null,
    skipReasonLabel: typeof auto.skipReasonLabel === "string" ? auto.skipReasonLabel : "",
    lastRun: parseLastRun(auto.lastRun),
  };
}

export default function AiCustomerServiceAutoAnalysisSettingsView() {
  const [draft, setDraft] = useState<Config | null>(null);
  const [effective, setEffective] = useState<EffectiveState>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const controllerRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);
  const load = useCallback(async (options: { preserveError?: boolean } = {}) => {
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusy(true);
    if (!options.preserveError) setError("");
    setNotice("");
    try {
      const [config, nextEffective] = await Promise.all([
        requestJson<{ config: Config }>(endpoint, { signal: controller.signal }).then((result) => result.config),
        loadEffectiveState(controller.signal).catch(() => null),
      ]);
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setDraft(config);
      setEffective(nextEffective);
    } catch (reason) {
      if (!controller.signal.aborted && generation === generationRef.current && !options.preserveError) {
        setError(reason instanceof Error ? reason.message : "客服自动分析开关读取失败");
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (generation === generationRef.current) setBusy(false);
    }
  }, []);
  useEffect(() => {
    void load();
    return () => {
      controllerRef.current?.abort();
      generationRef.current += 1;
    };
  }, [load]);
  // The env override can only ever turn the lane OFF despite an ON admin switch, never the
  // reverse (the scheduler requires both the admin switch and the env override), so a mismatch
  // on an enabled switch unambiguously points at the env override.
  const envOverridesMain = draft?.autoAnalysisEnabled === true && effective?.enabled === false;
  const envOverridesBacklog = !envOverridesMain && draft?.autoAnalysisEnabled === true && draft?.backlogEnabled === true && effective?.backlogEnabled === false;
  const save = async (change: Partial<Pick<Config, "autoAnalysisEnabled" | "backlogEnabled">>) => {
    if (!draft || busy) return;
    const next = { ...draft, ...change };
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusy(true); setError(""); setNotice("");
    try {
      const { config } = await requestJson<{ config: Config }>(endpoint, {
        method: "PATCH",
        body: { autoAnalysisEnabled: next.autoAnalysisEnabled, backlogEnabled: next.backlogEnabled, expectedVersion: draft.version },
        signal: controller.signal,
      });
      if (controller.signal.aborted || generation !== generationRef.current) return;
      const nextEffective = await loadEffectiveState(controller.signal).catch(() => null);
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setDraft(config);
      setEffective(nextEffective);
      setNotice("客服自动分析开关已保存。");
    } catch (reason) {
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setError(reason instanceof Error ? reason.message : "保存失败");
      await load({ preserveError: true });
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (generation === generationRef.current) setBusy(false);
    }
  };
  return <section className="panel ai-admin-card ai-cs-auto-analysis-settings" aria-label="客服自动分析开关" aria-busy={busy}>
    <div className="section-header"><div><h3>客服自动分析</h3><p>管理员开关，控制定时任务是否自动分析新导入的客服会话；关闭后定时任务跳过分析，已在进行的批次不受影响。</p></div><button type="button" className="secondary-button" onClick={() => void load()} disabled={busy}>刷新状态</button></div>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!draft && !busy && !error && <p>正在加载…</p>}
    {envOverridesMain && <p role="alert">环境变量 CUSTOMER_SERVICE_AUTO_ANALYSIS 已强制关闭自动分析，此开关当前不生效；需运维调整环境变量后才会生效。</p>}
    {envOverridesBacklog && <p role="alert">环境变量 CUSTOMER_SERVICE_BACKLOG_ANALYSIS 已强制关闭历史积压分析，此开关当前不生效；需运维调整环境变量后才会生效。</p>}
    {effective?.backlogLockedByDefault && (
      <div
        role="note"
        style={{
          margin: "8px 0 12px",
          padding: "10px 12px",
          borderRadius: "8px",
          border: "1px solid #fedf89",
          background: "#fffaeb",
          color: "#93370d",
          fontSize: "13px",
          lineHeight: 1.55,
        }}
      >
        <strong>安全默认锁定（历史积压防爆）：</strong>
        历史积压队列已默认锁定，防止误放开冲爆约 11.5 万条历史会话；当前仅受控分析近 {effective.windowHours ?? 72} 小时有正文新会话，并保护已有手工标注不被覆盖。如需解锁历史积压，须运维显式设置环境变量 <code>CUSTOMER_SERVICE_BACKLOG_ANALYSIS=on</code>（默认每日上限 {effective.backlogDailyLimit ?? 200} 条）。
      </div>
    )}
    {draft && <fieldset disabled={busy}>
      <label className="ai-check-field"><input type="checkbox" checked={draft.autoAnalysisEnabled} onChange={(event) => void save({ autoAnalysisEnabled: event.target.checked, backlogEnabled: event.target.checked ? draft.backlogEnabled : false })} /><span>启用客服自动分析（主开关）</span></label>
      <label className="ai-check-field"><input type="checkbox" checked={draft.backlogEnabled} disabled={busy || !draft.autoAnalysisEnabled} onChange={(event) => void save({ backlogEnabled: event.target.checked })} /><span>同时分析历史积压会话</span></label>
      <small>最近更新：{draft.updatedBy ? `${draft.updatedBy} · ${when(draft.updatedAt)}` : "尚无记录（默认关闭）"}</small>
      <small>实际生效状态：{effective ? (effective.enabled ? `已生效${effective.backlogEnabled ? "（含历史积压）" : "（不含历史积压）"}` : "未生效") : "未知（读取失败）"}</small>
      {effective?.skipReasonLabel && (
        <small>
          最近调度/生效诊断：{effective.skipReasonLabel}
          {effective.skipped && <> <code style={{ marginLeft: "4px" }}>{effective.skipped}</code></>}
        </small>
      )}
      {effective?.lastRun && (
        <small>
          最近一次定时执行：{when(effective.lastRun.at)} ·{" "}
          {effective.lastRun.skipped
            ? `已跳过（${effective.lastRun.skipReasonLabel}）`
            : `已分析 ${effective.lastRun.analyzed ?? 0}/${effective.lastRun.requested ?? 0} 条（冲突 ${effective.lastRun.conflicts ?? 0}、失败 ${effective.lastRun.failed ?? 0}）`}
        </small>
      )}
    </fieldset>}
  </section>;
}
