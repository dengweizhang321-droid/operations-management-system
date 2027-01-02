"use client";

import { Fragment, useEffect, useRef, useState } from "react";
import catalog from "@/lib/imports/chain-catalog.generated.json";
import { requestJson } from "@/lib/http/api-client";
import {
  TRIGGER_SOURCE_LABELS,
  browserGroupClass,
  canPauseTrialToday,
  HISTORY_BACKFILL_STATUS,
  isHistoryBackfillOngoing,
  isTrialPausedToday,
  isTrialRule,
  classifyLogicalRunStatus,
  phaseTone,
  shanghaiIsoDate,
  shortRunId,
  sourceLabel,
  sourceResultStateLabel,
  trialBadgeLabel,
  type AutoimportTrialState,
} from "@/lib/imports/autoimport-presentation";
import { formatDateTime, type CurrentUser } from "./module-view-shared";
import type { QueueJumpTarget } from "./import-chain-rules-view";

type Pagination = {
  page: number;
  pageSize: number;
  total: number;
  returned: number;
  truncated: boolean;
  completeness: string;
};

type LogicalRunRow = {
  logicalRunId: string;
  chainKey: string;
  subjectKey: string;
  ruleKey: string | null;
  browserGroup: string | null;
  planDate: string;
  triggerSource: string;
  overallStatus: string;
  finalOutcome: string | null;
  lastErrorClass: string;
  auxEmptyStoppedSources?: string[];
  auxEmptyStopReason?: string;
  heartbeatAt: string | null;
  notBeforeAt?: string | null;
  noAutoRetry: boolean;
  /** Older days still missing; filled by the 历史补采 task, never part of the day's own result. */
  historyMissingDays?: number;
  moduleResultCount: number;
  verifiedModuleCount: number;
  attemptCount: number;
  countedAttemptCount: number;
  lastFinishedAt: string | null;
  createdAt: string;
  updatedAt: string;
};

type AttemptRow = {
  attemptId: string;
  nativeWorkflowId: string;
  nativeExecutionId: string;
  parentAttemptId: string | null;
  recoveryReason: string;
  stage: string;
  startedAt: string | null;
  finishedAt: string | null;
  errorClass: string;
  /** Codes per source of this attempt; recorded since 2026-12-21. */
  sourceErrors?: Array<{ source: string; errorClass: string }>;
  createdAt: string;
};

type ModuleResultRow = {
  id: number;
  moduleKey: string;
  dataset: string;
  dateRange: string;
  phaseStatus: {
    download: string;
    validate: string;
    import: string;
    verify: string;
    release: string;
  };
  axes: {
    executionState: string;
    businessState: string;
    deliveryState: string;
  };
  evidence: {
    evidenceSource?: string;
    netshopImportBatchId?: string | null;
    customerServiceImportBatchId?: string | null;
    reusedBatchId?: string | null;
  };
};

type RunDetailState = {
  loading: boolean;
  error: string;
  attempts: AttemptRow[];
  moduleResults: ModuleResultRow[];
};

type Props = {
  currentUser: CurrentUser | null;
  initialFocus?: QueueJumpTarget | null;
  onShowChains?: () => void;
  onShowBatches: () => void;
};

const ruleByKey = new Map(catalog.rules.map((r) => [r.ruleKey, r]));
const chainByBackend = new Map(catalog.chains.map((c) => [c.backendChain, c]));
const entityByKey = new Map(catalog.entities.map((e) => [e.key, e]));

export default function ImportAutomationQueueView({ currentUser, initialFocus, onShowChains, onShowBatches }: Props) {
  const isAdmin = currentUser?.role === "admin";
  const canOperateTrial = currentUser?.role === "operator" || currentUser?.role === "admin";
  const [planDate, setPlanDate] = useState(() => shanghaiIsoDate(0));
  const [chainKey, setChainKey] = useState(() => initialFocus?.chainKey ?? "");
  const [ruleKey, setRuleKey] = useState(() => initialFocus?.ruleKey ?? "");
  const [overallStatus, setOverallStatus] = useState("");
  const [browserGroup, setBrowserGroup] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [response, setResponse] = useState<{ items: LogicalRunRow[]; pagination: Pagination } | null>(null);
  const [loadedKey, setLoadedKey] = useState("");
  const [expandedRunId, setExpandedRunId] = useState<string | null>(() => initialFocus?.logicalRunId ?? null);
  const [detailByRunId, setDetailByRunId] = useState<Record<string, RunDetailState>>({});
  const [requeueTarget, setRequeueTarget] = useState<LogicalRunRow | null>(null);
  const [requeueBusy, setRequeueBusy] = useState(false);
  const [pausingRuleKey, setPausingRuleKey] = useState<string | null>(null);
  const [resumingRuleKey, setResumingRuleKey] = useState<string | null>(null);
  const [trialState, setTrialState] = useState<AutoimportTrialState | null>(null);
  const [actionFeedback, setActionFeedback] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const confirmDialog = useRef<HTMLDialogElement>(null);
  const generation = useRef(0);

  useEffect(() => {
    if (!initialFocus) return;
    setPlanDate(shanghaiIsoDate(0));
    setChainKey(initialFocus.chainKey ?? "");
    setRuleKey(initialFocus.ruleKey ?? "");
    setOverallStatus("");
    setBrowserGroup("");
    setPage(1);
    setExpandedRunId(initialFocus.logicalRunId ?? null);
  }, [initialFocus]);

  const queryKey = `${planDate}:${chainKey}:${ruleKey}:${overallStatus}:${browserGroup}:${page}:${pageSize}`;
  const active = loadedKey === queryKey;
  const loaded = response !== null && active;
  const rows = active ? response?.items ?? [] : [];
  const pagination = active ? response?.pagination : undefined;
  const total = pagination?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const currentPage = pagination?.page ?? page;

  useEffect(() => {
    const controller = new AbortController();
    requestJson<AutoimportTrialState>("/api/workflow/autoimport/trial-state", { signal: controller.signal }).then((payload) => {
      if (controller.signal.aborted) return;
      if (payload && Array.isArray(payload.trialRuleKeys) && Array.isArray(payload.trialPausedRules)) {
        setTrialState(payload);
      }
    }).catch(() => {
      if (!controller.signal.aborted) setTrialState(null);
    });
    return () => controller.abort();
  }, [refresh, currentUser?.email, currentUser?.role]);

  useEffect(() => {
    const reqGen = ++generation.current;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ page: String(page), pageSize: String(pageSize) });
    if (planDate) {
      params.set("planDateFrom", planDate);
      params.set("planDateTo", planDate);
    }
    if (chainKey) params.set("chainKey", chainKey);
    if (ruleKey) params.set("ruleKey", ruleKey);
    if (overallStatus) params.set("overallStatus", overallStatus);
    if (browserGroup) params.set("browserGroup", browserGroup);

    void requestJson<{ items: LogicalRunRow[]; pagination: Pagination }>(
      `/api/workflow/automation-runs?${params.toString()}`,
      { signal: controller.signal },
    ).then((result) => {
      if (controller.signal.aborted || generation.current !== reqGen || !result) return;
      setResponse(result);
      setLoadedKey(`${planDate}:${chainKey}:${ruleKey}:${overallStatus}:${browserGroup}:${result.pagination.page}:${pageSize}`);
      if (result.pagination.page !== page) setPage(result.pagination.page);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted && generation.current === reqGen) {
        setError(failure instanceof Error ? failure.message : "读取任务队列运行记录失败");
      }
    }).finally(() => {
      if (!controller.signal.aborted && generation.current === reqGen) setLoading(false);
    });
    return () => controller.abort();
  }, [planDate, chainKey, ruleKey, overallStatus, browserGroup, page, pageSize, refresh]);

  useEffect(() => {
    if (!expandedRunId) return;
    const controller = new AbortController();
    setDetailByRunId((prev) => ({
      ...prev,
      [expandedRunId]: { loading: true, error: "", attempts: prev[expandedRunId]?.attempts ?? [], moduleResults: prev[expandedRunId]?.moduleResults ?? [] },
    }));
    void Promise.all([
      requestJson<{ items: AttemptRow[] }>(`/api/workflow/automation-runs/${encodeURIComponent(expandedRunId)}/attempts?page=1&pageSize=50`, { signal: controller.signal }),
      requestJson<{ items: ModuleResultRow[] }>(`/api/workflow/automation-runs/${encodeURIComponent(expandedRunId)}/module-results?page=1&pageSize=50`, { signal: controller.signal }),
    ]).then(([attemptsRes, resultsRes]) => {
      if (controller.signal.aborted) return;
      setDetailByRunId((prev) => ({
        ...prev,
        [expandedRunId]: {
          loading: false,
          error: "",
          attempts: attemptsRes?.items ?? [],
          moduleResults: resultsRes?.items ?? [],
        },
      }));
    }).catch((err: unknown) => {
      if (controller.signal.aborted) return;
      setDetailByRunId((prev) => ({
        ...prev,
        [expandedRunId]: {
          loading: false,
          error: err instanceof Error ? err.message : "读取任务明细失败",
          attempts: [],
          moduleResults: [],
        },
      }));
    });
    return () => controller.abort();
  }, [expandedRunId, refresh]);

  useEffect(() => {
    if (requeueTarget) confirmDialog.current?.showModal();
    else confirmDialog.current?.close();
  }, [requeueTarget]);

  const trialRuleKeys = new Set(trialState?.trialRuleKeys ?? []);
  const pausedTrialRules = new Set(trialState?.trialPausedRules ?? []);

  async function pauseTrialToday(targetRuleKey: string, label: string) {
    setPausingRuleKey(targetRuleKey);
    setActionFeedback(null);
    try {
      const response = await requestJson<{ ruleKey: string; planDate: string; trialPausedRules: string[] }>(
        "/api/workflow/autoimport/pause-trial-today",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ ruleKey: targetRuleKey }),
        },
      );
      setTrialState((prev) => ({
        date: response?.planDate || prev?.date || "",
        trialRuleKeys: prev?.trialRuleKeys.includes(targetRuleKey)
          ? prev.trialRuleKeys
          : [...(prev?.trialRuleKeys ?? []), targetRuleKey],
        trialPausedRules: response?.trialPausedRules ?? [...new Set([...(prev?.trialPausedRules ?? []), targetRuleKey])],
      }));
      setActionFeedback({ tone: "success", text: `已将试用规则「${label}」今日停试（次日自动恢复）。` });
      setRefresh((v) => v + 1);
    } catch (err) {
      setActionFeedback({ tone: "error", text: err instanceof Error ? err.message : "今日停试操作失败，请稍后重试。" });
    } finally {
      setPausingRuleKey(null);
    }
  }

  async function resumeTrialToday(targetRuleKey: string, label: string) {
    setResumingRuleKey(targetRuleKey);
    setActionFeedback(null);
    try {
      const response = await requestJson<{ ruleKey: string; planDate: string; trialPausedRules: string[] }>(
        "/api/workflow/autoimport/resume-trial-today",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ ruleKey: targetRuleKey }),
        },
      );
      setTrialState((prev) => ({
        date: response?.planDate || prev?.date || "",
        trialRuleKeys: prev?.trialRuleKeys.includes(targetRuleKey)
          ? prev.trialRuleKeys
          : [...(prev?.trialRuleKeys ?? []), targetRuleKey],
        trialPausedRules: response?.trialPausedRules ?? (prev?.trialPausedRules ?? []).filter((key) => key !== targetRuleKey),
      }));
      setActionFeedback({ tone: "success", text: `已恢复试用规则「${label}」今日试用。` });
      setRefresh((v) => v + 1);
    } catch (err) {
      setActionFeedback({ tone: "error", text: err instanceof Error ? err.message : "恢复今日试用失败，请稍后重试。" });
    } finally {
      setResumingRuleKey(null);
    }
  }

  async function confirmRequeue() {
    if (!requeueTarget) return;
    setRequeueBusy(true);
    setActionFeedback(null);
    try {
      await requestJson("/api/workflow/autoimport/requeue", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ logicalRunId: requeueTarget.logicalRunId }),
      });
      setActionFeedback({ tone: "success", text: `已将任务 ${shortRunId(requeueTarget.logicalRunId)} 重新排队，等待调度器 10 秒轮询认领。` });
      setRequeueTarget(null);
      setRefresh((v) => v + 1);
    } catch (err) {
      setActionFeedback({ tone: "error", text: err instanceof Error ? err.message : "重新排队失败，请稍后重试。" });
      setRequeueTarget(null);
    } finally {
      setRequeueBusy(false);
    }
  }

  const hasFilters = Boolean(chainKey || ruleKey || overallStatus || browserGroup);

  function entityLabelForRow(row: LogicalRunRow): string {
    const rule = row.ruleKey ? ruleByKey.get(row.ruleKey) : undefined;
    const entKey = rule?.entityKeys[0] ?? row.subjectKey;
    return entityByKey.get(entKey)?.name ?? row.subjectKey;
  }

  return <div className="import-monitor">
    <div className="import-monitor-note" role="note">
      <strong>任务队列运行记录（逻辑任务 · 每次尝试 · 分来源进度）与业务导入批次分别核验</strong>
      <p>服务端按计划日、链路、状态与浏览器组分页查询 <span className="import-mono">AutomationLogicalRun / AutomationAttempt / AutomationModuleResult</span>。下载、登录、锁忙放弃、心跳回收与需人工暂停均在此追溯；管理员完成人工验证后可对「需人工 / 失败 / 部分完成」任务执行重新排队。</p>
    </div>

    {actionFeedback && <div className={`import-inline-banner ${actionFeedback.tone === "error" ? "is-error" : ""}`} role="status">{actionFeedback.text}</div>}

    <div className="import-monitor-filters">
      <label>计划日期
        <input
          type="date"
          aria-label="任务队列计划日期"
          value={planDate}
          max={shanghaiIsoDate(0)}
          onChange={(e) => { setPlanDate(e.target.value); setPage(1); setExpandedRunId(null); }}
        />
      </label>
      <label>链路
        <select aria-label="任务队列链路筛选" value={chainKey} onChange={(e) => { setChainKey(e.target.value); setRuleKey(""); setPage(1); setExpandedRunId(null); }}>
          <option value="">全部链路</option>
          {catalog.chains.map((c) => <option key={c.backendChain} value={c.backendChain}>{c.label}</option>)}
        </select>
      </label>
      <label>状态
        <select aria-label="任务队列状态筛选" value={overallStatus} onChange={(e) => { setOverallStatus(e.target.value); setPage(1); setExpandedRunId(null); }}>
          <option value="">全部状态</option>
          <option value="needs_human">需人工介入</option>
          <option value="failed">失败</option>
          <option value="partial">部分完成（含止损）</option>
          <option value="partial_aux_empty">部分完成 · 辅源空返已止损</option>
          <option value="running">执行中</option>
          <option value="pending_claim">排队待认领</option>
          <option value="finished">已完成</option>
        </select>
      </label>
      <label>浏览器组
        <select aria-label="任务队列浏览器组筛选" value={browserGroup} onChange={(e) => { setBrowserGroup(e.target.value); setPage(1); setExpandedRunId(null); }}>
          <option value="">全部组</option>
          <option value="jd">jd（京东串行组）</option>
          <option value="jackyun">jackyun（吉客云）</option>
          <option value="tmall">tmall-*（天猫独立组）</option>
        </select>
      </label>
      {hasFilters && (
        <button type="button" className="text-button" onClick={() => { setChainKey(""); setRuleKey(""); setOverallStatus(""); setBrowserGroup(""); setPage(1); setExpandedRunId(null); }}>
          清除筛选
        </button>
      )}
      {onShowChains && <button type="button" className="text-button import-filter-tail" onClick={onShowChains}>← 前往自动化中心</button>}
    </div>

    <section className="panel table-panel import-history-panel data-refresh-region" aria-busy={loading}>
      <div className="import-monitor-toolbar">
        <div>
          <h2>任务队列运行记录</h2>
          <span className="import-monitor-muted">
            {pagination ? `当前页 ${pagination.returned} 条 · 匹配总数 ${total} 条${pagination.truncated ? " · 分页结果未全部读取" : ""}` : "读取中…"}
            {ruleKey ? ` · 已定位规则 ${ruleKey}` : ""}
          </span>
        </div>
        <div className="import-chain-actions">
          <span className="import-monitor-muted">{isAdmin ? "当前为管理员：可对「需人工 / 失败 / 部分完成」任务重新排队" : "只读视角：重新排队仅对管理员开放"}</span>
          <button type="button" className="text-button" disabled={loading} onClick={() => setRefresh((v) => v + 1)}>
            {loading ? "读取中…" : "刷新 ↻"}
          </button>
        </div>
      </div>

      {error && <div className="import-monitor-error" role="alert">{error}</div>}

      <div className="data-table-wrap">
        <table className="data-table import-run-table" data-column-filter-scope="none">
          <thead>
            <tr>
              <th aria-label="展开详情" />
              <th>计划日 / 排程</th>
              <th>链路 / 规则与主体</th>
              <th>浏览器组</th>
              <th>任务状态</th>
              <th>来源进度</th>
              <th>尝试次数</th>
              <th>最近动态</th>
              <th>失败归类</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {loading && !loaded && (
              <tr><td colSpan={10}><div className="table-state" role="status"><span className="state-spinner" />正在读取任务队列运行记录…</div></td></tr>
            )}
            {!loading && loaded && !error && rows.length === 0 && (
              <tr><td colSpan={10}><div className="table-state">{hasFilters ? "没有符合筛选条件的任务队列记录。" : "所选日期暂无任务队列运行记录。"}</div></td></tr>
            )}
            {rows.map((row) => {
              const rule = row.ruleKey ? ruleByKey.get(row.ruleKey) : undefined;
              const chain = chainByBackend.get(row.chainKey);
              const maxAttempts = rule?.retry.maxAttempts;
              const backfilling = isHistoryBackfillOngoing(row);
              const visual = backfilling ? HISTORY_BACKFILL_STATUS : classifyLogicalRunStatus(row.overallStatus, row.finalOutcome, row.countedAttemptCount, maxAttempts, row.notBeforeAt);
              const open = expandedRunId === row.logicalRunId;
              const detail = detailByRunId[row.logicalRunId];
              const canRequeue = row.overallStatus === "needs_human" || row.overallStatus === "failed" || visual.bucket === "partial" || backfilling;
              const ruleIsTrial = isTrialRule({ trial: (row as LogicalRunRow & { trial?: boolean }).trial, ruleKey: row.ruleKey }, trialRuleKeys);
              const rulePausedToday = isTrialPausedToday(row.ruleKey, pausedTrialRules);
              const showPauseTrial = canPauseTrialToday(ruleIsTrial, rulePausedToday, canOperateTrial) && Boolean(row.ruleKey);
              const showResumeTrial = canOperateTrial && ruleIsTrial && rulePausedToday && Boolean(row.ruleKey);
              return <Fragment key={row.logicalRunId}>
                <tr className={open ? "import-run-expanded" : ""}>
                  <td>
                    <button
                      type="button"
                      className="import-expand-button"
                      aria-label={`${open ? "收起" : "展开"} ${row.ruleKey || row.logicalRunId}`}
                      aria-expanded={open}
                      onClick={() => setExpandedRunId(open ? null : row.logicalRunId)}
                    >{open ? "−" : "+"}</button>
                  </td>
                  <td className="import-time">
                    {row.planDate}
                    <small className="import-monitor-muted">{rule ? `排程 ${rule.scheduleAt} · ` : ""}{TRIGGER_SOURCE_LABELS[row.triggerSource] || row.triggerSource}</small>
                  </td>
                  <td className="import-run-subject">
                    <strong>{entityLabelForRow(row)}</strong>
                    <small>{chain?.label || row.chainKey}{row.ruleKey ? ` · ${row.ruleKey}` : ""}</small>
                  </td>
                  <td>
                    <span className={`import-group-tag ${browserGroupClass(row.browserGroup)}`}>{row.browserGroup || "—"}</span>
                  </td>
                  <td>
                    <span className={`import-run-badge is-${visual.tone}`}>{visual.label}</span>
                    {ruleIsTrial && <span className={`import-run-badge ${rulePausedToday ? "is-neutral" : "is-warning"}`}>{trialBadgeLabel(rulePausedToday)}</span>}
                    {row.finalOutcome === "partial_aux_empty" && row.auxEmptyStopReason && (
                      <small className="import-monitor-muted" style={{ display: "block", marginTop: "4px", maxWidth: "240px" }}>
                        {row.auxEmptyStopReason}
                      </small>
                    )}
                  </td>
                  <td className="import-mono"><strong>{row.verifiedModuleCount} / {row.moduleResultCount}</strong> 项验真
                    {row.historyMissingDays ? <small className="import-monitor-muted">旧缺口 {row.historyMissingDays} 天{row.triggerSource === "backfill" ? "待补" : ""}</small> : null}
                  </td>
                  <td className="import-mono" title={`含锁忙放弃共 ${row.attemptCount} 条尝试记录`}>
                    {row.countedAttemptCount}{maxAttempts ? ` / ${maxAttempts}` : ""}
                  </td>
                  <td className="import-time">
                    {row.lastFinishedAt ? `结束 ${formatDateTime(row.lastFinishedAt)}` : `更新 ${formatDateTime(row.updatedAt)}`}
                  </td>
                  <td className={row.lastErrorClass && !backfilling ? "import-run-failure" : "import-monitor-muted"}>
                    {backfilling ? "按计划分次补" : row.lastErrorClass ? <span className="import-mono">{row.lastErrorClass}</span> : "—"}
                    {row.noAutoRetry && <div>凭据风险（noAutoRetry）</div>}
                  </td>
                  <td>
                    <div className="import-cell-actions">
                      {showPauseTrial && row.ruleKey && (
                        <button
                          type="button"
                          className="secondary-button"
                          disabled={pausingRuleKey === row.ruleKey}
                          onClick={() => void pauseTrialToday(row.ruleKey!, entityLabelForRow(row))}
                        >{pausingRuleKey === row.ruleKey ? "停试中…" : "今日停试"}</button>
                      )}
                      {showResumeTrial && row.ruleKey && (
                        <button
                          type="button"
                          className="secondary-button"
                          disabled={resumingRuleKey === row.ruleKey}
                          onClick={() => void resumeTrialToday(row.ruleKey!, entityLabelForRow(row))}
                        >{resumingRuleKey === row.ruleKey ? "恢复中…" : "恢复今日试用"}</button>
                      )}
                      {canRequeue ? (
                        <button
                          type="button"
                          className="import-danger-button"
                          disabled={!isAdmin}
                          title={isAdmin ? "清除心跳与阻塞标记，回到待认领队列" : "仅管理员可执行重新排队"}
                          onClick={() => setRequeueTarget(row)}
                        >重新排队</button>
                      ) : (
                        <button type="button" className="text-button" onClick={onShowBatches}>看业务批次</button>
                      )}
                    </div>
                  </td>
                </tr>
                {open && <tr>
                  <td colSpan={10} className="import-run-detail">
                    <div>
                      <dl className="import-run-facts">
                        <div><dt>逻辑运行 ID</dt><dd className="import-mono">{row.logicalRunId}</dd></div>
                        <div><dt>创建时间 / 最近心跳</dt><dd>{formatDateTime(row.createdAt)} / {row.heartbeatAt ? formatDateTime(row.heartbeatAt) : "无"}</dd></div>
                      </dl>
                      {detail?.loading && <p className="import-monitor-muted">正在读取执行尝试与数据源明细…</p>}
                      {detail?.error && <p className="import-run-failure">{detail.error}</p>}
                      {detail && !detail.loading && !detail.error && (
                        <div className="import-detail-grid-2">
                          <div className="import-sub-card">
                            <h4>执行尝试记录（AutomationAttempt）<span>共 {detail.attempts.length} 条</span></h4>
                            {detail.attempts.length === 0 ? <p className="import-monitor-muted">暂无尝试记录。</p> : (
                              <table className="import-mini-table">
                                <thead><tr><th>序号</th><th>起止时间</th><th>计数</th><th>错误码 / 原因</th></tr></thead>
                                <tbody>
                                  {detail.attempts.map((a, idx) => {
                                    const abandoned = (a.errorClass || "").startsWith("ABANDONED_");
                                    return <tr key={a.attemptId}>
                                      <td className="import-mono">#{idx + 1}</td>
                                      <td className="import-mono">{a.startedAt ? formatDateTime(a.startedAt) : "—"} → {a.finishedAt ? formatDateTime(a.finishedAt) : "运行中"}</td>
                                      <td>{abandoned ? "不计次数（锁忙）" : "计入次数"}</td>
                                      <td className="import-mono">{a.sourceErrors?.length
                                        ? a.sourceErrors.map((item) => <div key={`${item.source}-${item.errorClass}`}>{sourceLabel(item.source)}：{item.errorClass}</div>)
                                        : a.errorClass || a.recoveryReason || "—"}</td>
                                    </tr>;
                                  })}
                                </tbody>
                              </table>
                            )}
                          </div>
                          <div className="import-sub-card">
                            <h4>数据源明细（AutomationModuleResult）<span>共 {detail.moduleResults.length} 项</span></h4>
                            {detail.moduleResults.length === 0 ? <p className="import-monitor-muted">暂无来源记录。</p> : (
                              <table className="import-mini-table">
                                <thead><tr><th>数据源</th><th>四阶段状态</th><th>业务状态</th><th>批次 ID</th></tr></thead>
                                <tbody>
                                  {detail.moduleResults.map((mr) => {
                                    const batchId = mr.evidence.netshopImportBatchId || mr.evidence.customerServiceImportBatchId || mr.evidence.reusedBatchId || "—";
                                    return <tr key={mr.id}>
                                      <td><strong>{sourceLabel(mr.dataset)}</strong><div className="import-mono">{mr.dataset}</div></td>
                                      <td>
                                        <div className="import-phase-dots">
                                          <span className={`import-phase-dot ${phaseTone(mr.phaseStatus.download)}`}>下载</span>
                                          <span className={`import-phase-dot ${phaseTone(mr.phaseStatus.validate)}`}>校验</span>
                                          <span className={`import-phase-dot ${phaseTone(mr.phaseStatus.import)}`}>导入</span>
                                          <span className={`import-phase-dot ${phaseTone(mr.phaseStatus.verify)}`}>回查</span>
                                        </div>
                                      </td>
                                      <td>{sourceResultStateLabel(mr.axes.businessState, mr.evidence.evidenceSource)}</td>
                                      <td className="import-mono">{batchId}</td>
                                    </tr>;
                                  })}
                                </tbody>
                              </table>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  </td>
                </tr>}
              </Fragment>;
            })}
          </tbody>
        </table>
      </div>

      <footer className="import-monitor-footer">
        <span>当前范围第 {rows.length ? (currentPage - 1) * pageSize + 1 : 0}–{rows.length ? (currentPage - 1) * pageSize + rows.length : 0} 条 · 抢锁放弃（<span className="import-mono">ABANDONED_*</span>）不计入当日重试次数</span>
        <div className="import-pagination">
          <label>每页
            <select aria-label="任务队列每页条数" value={pageSize} onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); setExpandedRunId(null); }}>
              {[20, 50, 100].map((n) => <option key={n} value={n}>{n} 条</option>)}
            </select>
          </label>
          <button type="button" className="secondary-button" disabled={loading || currentPage === 1} onClick={() => { setPage(currentPage - 1); setExpandedRunId(null); }}>上一页</button>
          <span>{currentPage} / {pages}</span>
          <button type="button" className="secondary-button" disabled={loading || !loaded || currentPage === pages} onClick={() => { setPage(currentPage + 1); setExpandedRunId(null); }}>下一页</button>
        </div>
      </footer>
    </section>

    <dialog ref={confirmDialog} className="import-confirm-dialog" aria-labelledby="queue-requeue-title" onClose={() => !requeueBusy && setRequeueTarget(null)}>
      {requeueTarget && <>
        <header><h3 id="queue-requeue-title">确认重新排队</h3></header>
        <div className="import-confirm-body">
          <p>即将对 <strong>{entityLabelForRow(requeueTarget)}</strong>（<span className="import-mono">{requeueTarget.ruleKey || shortRunId(requeueTarget.logicalRunId)}</span>）执行重新排队：</p>
          <ul className="import-rule-bullets">
            <li>任务状态将回到 <strong>排队待认领（pending_claim）</strong>，等待调度器下一次 10 秒轮询认领；</li>
            <li>清除心跳与 <span className="import-mono">noAutoRetry</span> 标记；仅重跑未成功的数据来源，已验真来源不会重复导入。</li>
          </ul>
        </div>
        <footer>
          <button type="button" className="secondary-button" disabled={requeueBusy} onClick={() => setRequeueTarget(null)}>取消</button>
          <button type="button" className="primary-button" disabled={requeueBusy} onClick={() => void confirmRequeue()}>
            {requeueBusy ? "提交中…" : "确认重新排队"}
          </button>
        </footer>
      </>}
    </dialog>
  </div>;
}
