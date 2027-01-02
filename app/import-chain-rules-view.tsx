"use client";

import { useEffect, useRef, useState } from "react";
import fullCatalog from "@/lib/imports/chain-catalog.generated.json";
import { describeSchedule } from "@/lib/imports/run-presentation";
import { requestJson } from "@/lib/http/api-client";
import {
  formatChainStatusTime,
  isCurrentChainDay,
  validateTodayStatus,
  type ChainTodayItem,
  type ChainTodayResponse,
} from "@/lib/imports/chain-status";
import {
  successRateLabel,
  successRateTone,
  sumChainSuccess,
  validateChainSuccess,
  type ChainSuccessCounts,
  type ChainSuccessResponse,
} from "@/lib/imports/chain-success";
import {
  attemptProgressLabel,
  browserGroupClass,
  browserGroupLabel,
  canPauseTrialToday,
  canRequeueBucket,
  classifyChainItem,
  isAbnormalBucket,
  isTrialPausedToday,
  isTrialRule,
  matchesBrowserGroupFilter,
  missingSourceLabels,
  phaseTone,
  queuedStatus,
  retryLimitLabel,
  shortRunId,
  sourceLabel,
  sourceResultStateLabel,
  trialBadgeLabel,
  type AutoimportSummaryBucket,
  type AutoimportTrialState,
} from "@/lib/imports/autoimport-presentation";
import { type CurrentUser } from "./module-view-shared";

type Rule = typeof fullCatalog.rules[number];
type Chain = typeof fullCatalog.chains[number];
type ViewMode = "matrix" | "timeline";

export type QueueJumpTarget = {
  ruleKey?: string;
  chainKey?: string;
  logicalRunId?: string;
};

export type AutomationPlatformFilter = "全部" | "天猫" | "京东" | "抖音" | "拼多多" | "ERP";

type Props = {
  currentUser: CurrentUser | null;
  initialView?: ViewMode;
  chainKey?: string;
  ruleKey?: string;
  platformFilter?: AutomationPlatformFilter;
  platformLabel?: string;
  onOpenQueueRecord?: (target: QueueJumpTarget) => void;
  onOpenBatches?: () => void;
};

function displayPlatformName(value: string): string {
  return value === "ERP" ? "ERP平台" : value;
}

function sourceProgressCounts(rule: Rule, item?: ChainTodayItem) {
  const total = rule.sources.length;
  const results = item?.sourceResults ?? [];
  const done = results.filter((r) => r.importStatus === "succeeded" || r.businessState === "verified").length;
  return { total, done };
}

function progressSummaryText(rule: Rule, item: ChainTodayItem | undefined, timezone: ChainTodayResponse["timezone"] | undefined) {
  const status = classifyChainItem(item, rule.retry.maxAttempts);
  const { total, done } = sourceProgressCounts(rule, item);
  if (status.bucket === "disabled") return "规则已停用";
  if (status.bucket === "not_due") return `预计今日 ${rule.scheduleAt} 自动入队`;
  if (status.bucket === "completed") {
    const at = formatChainStatusTime(item?.completedAt, timezone);
    const tries = item?.attemptCount ? `第 ${item.attemptCount} 次 · ` : "";
    return `${at} 完成（${tries}${done}/${total} 项）`;
  }
  if (status.bucket === "active") {
    if (item?.overallStatus === "running" || item?.state === "running") {
      const start = formatChainStatusTime(item?.startedAt, timezone);
      return `第 ${attemptProgressLabel(item?.attemptCount ?? 1, rule.retry.maxAttempts)} 次 · ${start} 开始（${done}/${total} 项）`;
    }
    const queued = queuedStatus(item?.notBeforeAt).label;
    if (queued === "今日已停") return `已完成 ${done}/${total} 项 · 今日不再执行`;
    return queued === "排队待认领" ? "已进入队列 · 等待 10 秒轮询认领" : `已完成 ${done}/${total} 项 · 未到执行时间`;
  }
  if (status.bucket === "partial") {
    if (item?.auxEmptyStopped) {
      return `已完成 ${done}/${total} 项 · 辅源空返已止损（今日停重试）`;
    }
    return item?.nextRetryAt
      ? `已完成 ${done}/${total} 项 · 预计 ${formatChainStatusTime(item.nextRetryAt, timezone)} 重试`
      : `已完成 ${done}/${total} 项 · 今日不再自动重试`;
  }
  if (status.bucket === "needs_human") {
    return `已暂停并推送钉钉${item?.lastErrorClass ? ` · ${item.lastErrorClass}` : ""}`;
  }
  if (item?.nextRetryAt) {
    return `第 ${attemptProgressLabel(item.attemptCount ?? 0, rule.retry.maxAttempts)} 次失败 · 预计 ${formatChainStatusTime(item.nextRetryAt, timezone)} 重试`;
  }
  return `失败${item?.lastErrorClass ? ` · ${item.lastErrorClass}` : ""}`;
}

function SuccessRate({ label, success, total }: { label: string; success: number; total: number }) {
  return <span className={`import-success-rate ${successRateTone(success, total)}`}>
    {label} <b>{successRateLabel(success, total)}</b>{total > 0 ? <small>{success}/{total}</small> : null}
  </span>;
}

function RuleSuccess({ counts }: { counts?: ChainSuccessCounts }) {
  if (!counts || counts.recordedDays === 0) return <span className="import-monitor-muted">暂无记录</span>;
  return <>
    <SuccessRate label="自动完成" success={counts.finalSuccess} total={counts.finalTotal} />
    <SuccessRate label="首次" success={counts.firstSuccess} total={counts.firstTotal} />
  </>;
}

export default function ImportChainRulesView({ currentUser, initialView = "timeline", onOpenQueueRecord, onOpenBatches, chainKey, ruleKey, platformFilter, platformLabel }: Props) {
  const controlledPlatform = platformFilter !== undefined;
  const activePlatformLabel = platformLabel || (platformFilter ? displayPlatformName(platformFilter) : "全部");
  const baseRules = fullCatalog.rules.filter((r) => {
    if (chainKey && r.chainKey !== chainKey) return false;
    if (ruleKey && r.ruleKey !== ruleKey) return false;
    if (platformFilter && platformFilter !== "全部") {
      const entity = fullCatalog.entities.find((e) => e.key === r.entityKeys[0]);
      const chain = fullCatalog.chains.find((c) => c.key === r.chainKey);
      if (entity?.platform !== platformFilter && chain?.platform !== platformFilter) return false;
    }
    return true;
  });
  const scoped = Boolean(chainKey || (platformFilter && platformFilter !== "全部"));
  const catalog = scoped ? {
    rules: baseRules,
    chains: fullCatalog.chains.filter((c) => {
      if (chainKey && c.key !== chainKey) return false;
      if (platformFilter && platformFilter !== "全部" && c.platform !== platformFilter) return false;
      return true;
    }),
    entities: fullCatalog.entities.filter((e) => baseRules.some((r) => r.entityKeys.includes(e.key))),
  } : fullCatalog;
  const [viewMode, setViewMode] = useState<ViewMode>(initialView);
  const [platform, setPlatform] = useState("全部");
  const [selectedChainKey, setSelectedChainKey] = useState("");
  const [browserGroup, setBrowserGroup] = useState("全部");
  const [onlyAbnormal, setOnlyAbnormal] = useState(false);
  const [summaryBucket, setSummaryBucket] = useState<AutoimportSummaryBucket>("all");
  const [selection, setSelection] = useState<{ rule: Rule; entityKey: string } | null>(null);
  const [requeueTarget, setRequeueTarget] = useState<{ rule: Rule; logicalRunId: string; entityName: string } | null>(null);
  const [requeueBusy, setRequeueBusy] = useState(false);
  const [pausingRuleKey, setPausingRuleKey] = useState<string | null>(null);
  const [resumingRuleKey, setResumingRuleKey] = useState<string | null>(null);
  const [trialState, setTrialState] = useState<AutoimportTrialState | null>(null);
  const [actionFeedback, setActionFeedback] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const [status, setStatus] = useState<ChainTodayResponse | null>(null);
  const [statusError, setStatusError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [success, setSuccess] = useState<ChainSuccessResponse | null>(null);
  const [successError, setSuccessError] = useState(false);
  const [successRefresh, setSuccessRefresh] = useState(0);
  const dialog = useRef<HTMLDialogElement>(null);
  const confirmDialog = useRef<HTMLDialogElement>(null);

  const isAdmin = currentUser?.role === "admin";
  const canOperateTrial = currentUser?.role === "operator" || currentUser?.role === "admin";
  const trialRuleKeys = new Set(trialState?.trialRuleKeys ?? []);
  const pausedTrialRules = new Set(trialState?.trialPausedRules ?? []);
  const currentStatus = isCurrentChainDay(status) ? status : null;
  const itemByWorkflowId = new Map((currentStatus?.items ?? []).map((item) => [item.workflowId, item]));
  const successByWorkflowId = new Map((success?.items ?? []).map((item) => [item.workflowId, item]));
  const entityByKey = new Map(catalog.entities.map((e) => [e.key, e]));
  const chainByKey = new Map<string, Chain>(catalog.chains.map((c) => [c.key, c]));
  const scopedSummary = (() => {
    if (!currentStatus) return null;
    let totalSources = 0;
    let succeededSources = 0;
    let partialAuxEmpty = 0;
    for (const rule of catalog.rules) {
      const item = itemByWorkflowId.get(rule.workflowId);
      if (item?.active === false || item?.completionTier === "disabled") continue;
      if (item?.sourceSummary) {
        totalSources += item.sourceSummary.total;
        succeededSources += item.sourceSummary.succeeded;
      } else {
        const progress = sourceProgressCounts(rule, item);
        totalSources += progress.total;
        succeededSources += Math.min(progress.done, progress.total);
      }
      if (item?.completionTier === "partial_aux_empty" || item?.auxEmptyStopped === true) {
        partialAuxEmpty += 1;
      }
    }
    return { totalSources, succeededSources, partialAuxEmpty };
  })();

  useEffect(() => {
    if (catalog.rules.length === 0) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12_000);
    let disposed = false;
    async function load() {
      setLoading(true);
      try {
        const payload = await requestJson<ChainTodayResponse>("/api/imports/chain-status", { signal: controller.signal });
        if (!payload || !validateTodayStatus(payload) || !isCurrentChainDay(payload)) {
          throw new Error("状态响应无效或日期已变化，请重新读取。");
        }
        if (!disposed) {
          setStatus(payload);
          setStatusError("");
        }
      } catch (error) {
        if (!disposed) {
          setStatus(null);
          setStatusError(error instanceof Error ? error.message : "无法核实今天状态");
        }
      } finally {
        clearTimeout(timeout);
        if (!disposed) setLoading(false);
      }
    }
    void load();
    return () => { disposed = true; clearTimeout(timeout); controller.abort(); };
  }, [refresh, currentUser?.email, currentUser?.role, catalog.rules.length]);

  useEffect(() => {
    if (catalog.rules.length === 0) return;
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
  }, [refresh, currentUser?.email, currentUser?.role, catalog.rules.length]);

  useEffect(() => {
    if (catalog.rules.length === 0) return;
    const controller = new AbortController();
    requestJson<ChainSuccessResponse>("/api/imports/chain-success", { signal: controller.signal }).then((payload) => {
      if (controller.signal.aborted) return;
      const valid = validateChainSuccess(payload);
      setSuccess(valid ? payload : null);
      setSuccessError(!valid);
    }).catch(() => {
      if (controller.signal.aborted) return;
      setSuccess(null);
      setSuccessError(true);
    });
    return () => controller.abort();
  }, [successRefresh, currentUser?.email, currentUser?.role, catalog.rules.length]);

  // A 30-day rate moves slowly; it does not need the 30-second status polling.
  useEffect(() => {
    const timer = setInterval(() => { if (!document.hidden) setSuccessRefresh((value) => value + 1); }, 300_000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    const reload = () => { if (!document.hidden) setRefresh((value) => value + 1); };
    const timer = setInterval(reload, 30_000);
    document.addEventListener("visibilitychange", reload);
    return () => { clearInterval(timer); document.removeEventListener("visibilitychange", reload); };
  }, []);

  useEffect(() => {
    if (selection) dialog.current?.showModal();
    else dialog.current?.close();
  }, [selection]);

  useEffect(() => {
    if (requeueTarget) confirmDialog.current?.showModal();
    else confirmDialog.current?.close();
  }, [requeueTarget]);

  const counts = { all: catalog.rules.length, completed: 0, active: 0, partial: 0, needs_human: 0, failed: 0, disabled: 0, not_due: 0 };
  for (const rule of catalog.rules) {
    const item = itemByWorkflowId.get(rule.workflowId);
    const bucket = classifyChainItem(item, rule.retry.maxAttempts).bucket;
    if (bucket in counts) counts[bucket as keyof typeof counts] += 1;
  }

  const effectivePlatform = controlledPlatform ? "全部" : platform;
  const filteredRules = catalog.rules.filter((rule) => {
    const entity = entityByKey.get(rule.entityKeys[0]);
    const item = itemByWorkflowId.get(rule.workflowId);
    const bucket = classifyChainItem(item, rule.retry.maxAttempts).bucket;
    if (effectivePlatform !== "全部" && entity?.platform !== effectivePlatform) return false;
    if (selectedChainKey && rule.chainKey !== selectedChainKey) return false;
    if (!matchesBrowserGroupFilter(rule.browserGroup, browserGroup)) return false;
    if (onlyAbnormal && !isAbnormalBucket(bucket)) return false;
    if (summaryBucket !== "all" && bucket !== summaryBucket) return false;
    return true;
  });

  const visibleChains = catalog.chains.filter((c) => {
    if (effectivePlatform !== "全部" && c.platform !== effectivePlatform) return false;
    if (selectedChainKey && c.key !== selectedChainKey) return false;
    return true;
  });
  const visibleEntities = catalog.entities.filter((e) => {
    if (effectivePlatform !== "全部" && e.platform !== effectivePlatform) return false;
    if (selectedChainKey || onlyAbnormal || summaryBucket !== "all" || browserGroup !== "全部") {
      return filteredRules.some((r) => r.entityKeys.includes(e.key));
    }
    return true;
  });

  const browserGroupOptions = [
    catalog.rules.some((r) => r.browserGroup === "jd") ? { value: "jd", label: "jd（京东串行）" } : null,
    catalog.rules.some((r) => r.browserGroup === "jackyun") ? { value: "jackyun", label: "jackyun（吉客云）" } : null,
    catalog.rules.some((r) => r.browserGroup.startsWith("tmall-")) ? { value: "tmall", label: "tmall-*（天猫独立组）" } : null,
    catalog.rules.some((r) => r.browserGroup === "warehouse") ? { value: "warehouse", label: "天猫入仓" } : null,
  ].filter((item): item is { value: string; label: string } => item !== null);

  const runningRules = catalog.rules.filter((rule) => {
    const item = itemByWorkflowId.get(rule.workflowId);
    return item?.overallStatus === "running" || item?.state === "running";
  });

  const timelineRules = [...filteredRules].sort((a, b) => a.scheduleAt.localeCompare(b.scheduleAt));
  const successGroupDefs: Array<{ key: string; label: string }> = chainKey
    ? [{ key: "全部", label: "全部" }]
    : platformFilter && platformFilter !== "全部"
      ? [{ key: platformFilter, label: activePlatformLabel }]
      : [
          { key: "全部", label: "全部" },
          { key: "天猫", label: "天猫" },
          { key: "京东", label: "京东" },
          { key: "ERP", label: "ERP平台" },
        ];
  const successGroups = successGroupDefs.map(({ key, label }) => ({
    name: label,
    counts: sumChainSuccess(catalog.rules
      .filter((rule) => key === "全部" || entityByKey.get(rule.entityKeys[0])?.platform === key)
      .map((rule) => successByWorkflowId.get(rule.workflowId))),
  }));
  const selectedChain = selection ? chainByKey.get(selection.rule.chainKey) : undefined;
  const selectedEntity = selection ? entityByKey.get(selection.entityKey) : undefined;
  const selectedStatus = selection ? itemByWorkflowId.get(selection.rule.workflowId) : undefined;
  const selectedVisual = selection ? classifyChainItem(selectedStatus, selection.rule.retry.maxAttempts) : undefined;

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
    } catch (error) {
      setActionFeedback({ tone: "error", text: error instanceof Error ? error.message : "今日停试操作失败，请稍后重试。" });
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
    } catch (error) {
      setActionFeedback({ tone: "error", text: error instanceof Error ? error.message : "恢复今日试用失败，请稍后重试。" });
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
      setActionFeedback({ tone: "success", text: `已将「${requeueTarget.entityName}」重新排队，等待调度器 10 秒轮询认领。` });
      setRequeueTarget(null);
      setSelection(null);
      setRefresh((v) => v + 1);
    } catch (error) {
      setActionFeedback({ tone: "error", text: error instanceof Error ? error.message : "重新排队失败，请稍后重试。" });
      setRequeueTarget(null);
    } finally {
      setRequeueBusy(false);
    }
  }

  const summaryItems: Array<{ key: AutoimportSummaryBucket; label: string; value: number; toneClass: string }> = [
    { key: "all", label: "全部规则", value: counts.all, toneClass: "" },
    { key: "completed", label: "完整完成", value: counts.completed, toneClass: "is-success" },
    { key: "active", label: "执行中 / 排队", value: counts.active, toneClass: "is-pending" },
    { key: "partial", label: "部分完成 / 辅源止损", value: counts.partial, toneClass: "is-warning" },
    { key: "needs_human", label: "需人工介入", value: counts.needs_human, toneClass: "is-danger" },
    { key: "failed", label: "失败", value: counts.failed, toneClass: "is-danger" },
    { key: "disabled", label: "已停用", value: counts.disabled, toneClass: "" },
    { key: "not_due", label: "未到点", value: counts.not_due, toneClass: "" },
  ];

  if (catalog.rules.length === 0) {
    return <div className="import-monitor">
      <section className="panel data-state" role="status">
        <span className="state-symbol">{activePlatformLabel.slice(0, 1) || "流"}</span>
        <strong>「{activePlatformLabel}」平台暂未配置自动化工作流</strong>
        <p>当前尚未接入该平台的自动采集与导入规则。后续在后端任务表新增对应平台工作流后，将在此统一展示排程时间轴、矩阵视图、今日执行状态及近 30 天自动完成率。</p>
      </section>
    </div>;
  }

  return <div className="import-monitor">
    <div className="import-monitor-note" role="note">
      <strong>后端任务表统一调度模式（北京时间）· {catalog.chains.length} 条链路</strong>
      <p>调度器每 10 秒轮询认领到期任务；同浏览器组严格串行、跨组可并行（全局上限 3 路）；普通失败与部分完成按规则自动重试至 23:00，仅重跑未成功来源；登录/验证码/凭据风险等需人工介入项立即暂停并推送钉钉提醒，人工处理后可在本页或「数据导入 › 运行记录 › 任务队列运行记录」重新排队。</p>
    </div>

    {actionFeedback && <div className={`import-inline-banner ${actionFeedback.tone === "error" ? "is-error" : ""}`} role="status">{actionFeedback.text}</div>}

    <div className="import-summary-strip" role="group" aria-label="今日任务表规则状态汇总">
      {summaryItems.map((chip) => (
        <button
          key={chip.key}
          type="button"
          className={`import-summary-chip ${chip.toneClass} ${summaryBucket === chip.key ? "active" : ""}`}
          onClick={() => {
            setSummaryBucket((prev) => (prev === chip.key ? "all" : chip.key));
            if (chip.key !== "all") setOnlyAbnormal(false);
          }}
        >
          <span>{chip.label}</span>
          <b>{loading && !currentStatus && chip.key !== "all" ? "—" : chip.value}</b>
        </button>
      ))}
    </div>

    <section className="panel table-panel import-chain-panel">
      <div className="import-monitor-toolbar">
        <div>
          <h2>{controlledPlatform ? `${activePlatformLabel}工作流` : "工作流规则"}</h2>
          <span className="import-monitor-muted">
            {catalog.chains.length} 条链路 · {catalog.rules.length} 条任务表规则 · {currentStatus?.date || "本地日期待核实"}
            {scopedSummary && scopedSummary.totalSources > 0 ? ` · 子源验真 ${scopedSummary.succeededSources}/${scopedSummary.totalSources}${scopedSummary.partialAuxEmpty > 0 ? ` · ${scopedSummary.partialAuxEmpty} 项辅源空返已止损` : ""}` : ""}
            {currentStatus?.source === "synthetic_n8n" ? " · 合成状态演示" : ""}
          </span>
        </div>
        <div className="import-chain-actions">
          {!chainKey && !controlledPlatform && <label>平台
            <select aria-label="链路平台" value={platform} onChange={(e) => setPlatform(e.target.value)}>
              {["全部", "天猫", "京东", "抖音", "拼多多", "ERP"].map((p) => <option key={p} value={p}>{displayPlatformName(p)}</option>)}
            </select>
          </label>}
          {!chainKey && catalog.chains.length > 1 && <label>链路
            <select aria-label="工作流链路" value={selectedChainKey} onChange={(e) => setSelectedChainKey(e.target.value)}>
              <option value="">全部链路（{catalog.chains.length}）</option>
              {catalog.chains.map((c) => <option key={c.key} value={c.key}>{c.label}</option>)}
            </select>
          </label>}
          {!chainKey && browserGroupOptions.length > 1 && <label>浏览器组
            <select aria-label="浏览器组" value={browserGroup} onChange={(e) => setBrowserGroup(e.target.value)}>
              <option value="全部">全部组</option>
              {browserGroupOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select>
          </label>}
          <label className={`import-checkbox-pill ${onlyAbnormal ? "is-checked" : ""}`}>
            <input
              type="checkbox"
              checked={onlyAbnormal}
              onChange={(e) => {
                setOnlyAbnormal(e.target.checked);
                if (e.target.checked) setSummaryBucket("all");
              }}
            />
            仅看异常
          </label>
          <div className="import-view-switcher" role="group" aria-label="切换链路规则展示视图">
            <button type="button" className={viewMode === "timeline" ? "active" : ""} aria-pressed={viewMode === "timeline"} onClick={() => setViewMode("timeline")}>排程时间轴</button>
            <button type="button" className={viewMode === "matrix" ? "active" : ""} aria-pressed={viewMode === "matrix"} onClick={() => setViewMode("matrix")}>矩阵视图</button>
          </div>
          <button type="button" className="text-button" disabled={loading} onClick={() => { setRefresh((v) => v + 1); setSuccessRefresh((v) => v + 1); }}>
            {loading ? "读取中…" : "刷新状态 ↻"}
          </button>
        </div>
      </div>

      {statusError && <div className="import-monitor-error" role="alert">今日状态暂时无法核实：{statusError}</div>}

      <div className={`import-success-strip${successGroups.length === 1 ? " is-single" : ""}`} role="group" aria-label="最近 30 天自动完成率">
        <div className="import-success-head">
          <strong>最近 30 天自动完成率</strong>
          <span className="import-monitor-muted">
            {successError ? "暂时无法读取"
              : !success ? "读取中…"
              : success.recordedFrom ? `${success.dateFrom} 至 ${success.dateTo}，任务记录从 ${success.recordedFrom} 开始` : "暂无任务记录"}
          </span>
          <span className="import-monitor-muted">自动完成：当天全部完成（含自动重试），全程不需要人工；停在“需人工”或手动重新排队的不算。首次：第一次执行就全部完成。没有任务记录的日期不计入。</span>
        </div>
        {successGroups.map(({ name, counts }) => (
          <div className="import-success-tile" key={name}>
            <span>{name}</span>
            <b className={successRateTone(counts.finalSuccess, counts.finalTotal)}>{successRateLabel(counts.finalSuccess, counts.finalTotal)}</b>
            <small>自动完成 {counts.finalSuccess}/{counts.finalTotal} · 首次 {successRateLabel(counts.firstSuccess, counts.firstTotal)}</small>
          </div>
        ))}
      </div>

      {viewMode === "matrix" ? (
        <div className="data-table-wrap import-matrix-scroll" tabIndex={0} role="region" aria-label="链路与主体规则矩阵，可横向滚动">
          <table className="data-table import-chain-matrix" data-column-filter-scope="none">
            <thead>
              <tr>
                <th rowSpan={2} scope="col">吉客云 / 店铺 / 事业部主体</th>
                <th colSpan={visibleChains.length} scope="colgroup" className="import-matrix-group">后端任务表链路</th>
              </tr>
              <tr>
                {visibleChains.map((chain) => (
                  <th scope="col" key={chain.key}>
                    <strong>{chain.label}</strong>
                    <small>{chain.modules.length} 个模块 · 超时上限 {chain.timeoutMinutes} 分钟</small>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visibleEntities.length === 0 ? (
                <tr><td colSpan={visibleChains.length + 1} className="import-monitor-muted">当前筛选条件下没有匹配的链路规则。</td></tr>
              ) : visibleEntities.map((entity) => (
                <tr key={entity.key}>
                  <th scope="row"><strong>{entity.name}</strong><small>{displayPlatformName(entity.platform)}</small></th>
                  {visibleChains.map((chain) => {
                    const matched = filteredRules.filter((r) => r.chainKey === chain.key && r.entityKeys.includes(entity.key));
                    if (!matched.length) {
                      const configured = catalog.rules.some((r) => r.chainKey === chain.key && r.entityKeys.includes(entity.key));
                      return <td key={chain.key}>
                        <span className="import-monitor-muted" title={configured ? "已被当前筛选条件隐藏" : entity.platform === chain.platform ? "未为此主体配置该链路" : "此链路不适用于该平台"}>
                          {configured ? "已筛选隐藏" : entity.platform === chain.platform ? "未配置" : "—"}
                        </span>
                      </td>;
                    }
                    return <td key={chain.key}>{matched.map((rule) => {
                      const item = itemByWorkflowId.get(rule.workflowId);
                      const visual = classifyChainItem(item, rule.retry.maxAttempts);
                      const cellClass = visual.bucket === "needs_human" || visual.bucket === "failed"
                        ? "is-alert" : visual.bucket === "partial" ? "is-partial" : visual.bucket === "active" ? "is-running" : "";
                      const canRequeue = isAdmin && canRequeueBucket(visual.bucket) && Boolean(item?.executionId);
                      const ruleIsTrial = isTrialRule(rule as Rule & { trial?: boolean }, trialRuleKeys);
                      const rulePausedToday = isTrialPausedToday(rule.ruleKey, pausedTrialRules);
                      const showPauseTrial = canPauseTrialToday(ruleIsTrial, rulePausedToday, canOperateTrial);
                      const showResumeTrial = canOperateTrial && ruleIsTrial && rulePausedToday;
                      const missingLabels = visual.bucket === "partial" ? missingSourceLabels(item) : [];
                      return <div className={`import-rule-cell ${cellClass}`} key={rule.workflowId}>
                        <span className={`import-run-badge is-${visual.tone}`}>{loading && !currentStatus ? "读取今天状态…" : visual.label}</span>
                        {ruleIsTrial && <span className={`import-run-badge ${rulePausedToday ? "is-neutral" : "is-warning"}`}>{trialBadgeLabel(rulePausedToday)}</span>}
                        <div className="import-cell-progress">{loading && !currentStatus ? `每日 ${rule.scheduleAt}` : progressSummaryText(rule, item, currentStatus?.timezone)}</div>
                        {missingLabels.length > 0 && (
                          <div className="import-missing-sources">
                            缺子表：{missingLabels.join("、")}{item?.auxEmptyStopped ? "（连续2次空返，已止损停重试）" : ""}
                          </div>
                        )}
                        <div className="import-cell-schedule">每日 {rule.scheduleAt} · {rule.retry.intervalMinutes}m重试至 {rule.retry.until}（{retryLimitLabel(rule.retry.maxAttempts)}）</div>
                        <div className="import-rule-success" title="最近 30 天自动完成率与首次完成率">近30天 <RuleSuccess counts={successByWorkflowId.get(rule.workflowId)} /></div>
                        <span className={`import-group-tag ${browserGroupClass(rule.browserGroup)}`}>{browserGroupLabel(rule.browserGroup)}</span>
                        <div className="import-cell-actions">
                          <button type="button" className="text-button" onClick={() => setSelection({ rule, entityKey: entity.key })}>查看规则与进度 →</button>
                          {showPauseTrial && (
                            <button
                              type="button"
                              className="secondary-button"
                              disabled={pausingRuleKey === rule.ruleKey}
                              onClick={() => void pauseTrialToday(rule.ruleKey, entity.name)}
                            >{pausingRuleKey === rule.ruleKey ? "停试中…" : "今日停试"}</button>
                          )}
                          {showResumeTrial && (
                            <button
                              type="button"
                              className="secondary-button"
                              disabled={resumingRuleKey === rule.ruleKey}
                              onClick={() => void resumeTrialToday(rule.ruleKey, entity.name)}
                            >{resumingRuleKey === rule.ruleKey ? "恢复中…" : "恢复今日试用"}</button>
                          )}
                          {canRequeue && item?.executionId && (
                            <button
                              type="button"
                              className="import-danger-button"
                              onClick={() => setRequeueTarget({ rule, logicalRunId: item.executionId!, entityName: entity.name })}
                            >重新排队</button>
                          )}
                        </div>
                      </div>;
                    })}</td>;
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="import-timeline-wrap">
          <div className="import-timeline-list">
            {timelineRules.length === 0 ? (
              <div className="import-monitor-muted">当前筛选条件下没有匹配的排程规则。</div>
            ) : timelineRules.map((rule) => {
              const entity = entityByKey.get(rule.entityKeys[0]);
              const chain = chainByKey.get(rule.chainKey);
              const item = itemByWorkflowId.get(rule.workflowId);
              const visual = classifyChainItem(item, rule.retry.maxAttempts);
              const { total, done } = sourceProgressCounts(rule, item);
              const cardClass = visual.bucket === "needs_human" || visual.bucket === "failed"
                ? "is-alert" : visual.bucket === "partial" ? "is-partial" : visual.bucket === "active" ? "is-running" : visual.bucket === "completed" ? "is-done" : "";
              const canRequeue = isAdmin && canRequeueBucket(visual.bucket) && Boolean(item?.executionId);
              const ruleIsTrial = isTrialRule(rule as Rule & { trial?: boolean }, trialRuleKeys);
              const rulePausedToday = isTrialPausedToday(rule.ruleKey, pausedTrialRules);
              const showPauseTrial = canPauseTrialToday(ruleIsTrial, rulePausedToday, canOperateTrial);
              const showResumeTrial = canOperateTrial && ruleIsTrial && rulePausedToday;
              const missingLabels = visual.bucket === "partial" ? missingSourceLabels(item) : [];

              return <article className={`import-timeline-card ${cardClass}`} key={rule.workflowId}>
                <div className="import-timeline-time">{rule.scheduleAt}<small>北京时间</small></div>
                <div className="import-timeline-main">
                  <strong>{entity?.name} · {chain?.label}</strong>
                  <div className="import-timeline-meta">
                    <span className={`import-group-tag ${browserGroupClass(rule.browserGroup)}`}>{browserGroupLabel(rule.browserGroup)}</span>
                    {ruleIsTrial && <span className={`import-run-badge ${rulePausedToday ? "is-neutral" : "is-warning"}`}>{trialBadgeLabel(rulePausedToday)}</span>}
                    <span className="import-mono">{rule.ruleKey}</span>
                    <span>重试：每{rule.retry.intervalMinutes}m 至 {rule.retry.until}（{retryLimitLabel(rule.retry.maxAttempts)}）</span>
                  </div>
                </div>
                <div className="import-source-bar-wrap">
                  <div className="import-source-bar-label">
                    <span>来源进度</span>
                    <strong>{done} / {total} 项验真</strong>
                  </div>
                  <div className="import-source-bar">
                    {rule.sources.map((srcKey) => {
                      const sr = item?.sourceResults?.find((x) => x.source === srcKey);
                      const segTone = sr?.importStatus === "succeeded" || sr?.businessState === "verified"
                        ? "is-verified"
                        : sr?.evidenceSource === "aux_empty_stopped"
                          ? "is-warning"
                          : sr?.downloadStatus === "running" || sr?.importStatus === "running"
                            ? "is-running"
                            : sr?.importStatus === "failed" || sr?.businessState === "gap_remaining"
                              ? "is-failed" : "";
                      const segTitle = sr?.evidenceSource === "aux_empty_stopped"
                        ? `${sourceLabel(srcKey)}：${sourceResultStateLabel(sr.businessState, sr.evidenceSource)}${sr.errorClass ? `（${sr.errorClass}）` : ""}`
                        : `${sourceLabel(srcKey)}：${sr?.errorClass || sourceResultStateLabel(sr?.businessState, sr?.evidenceSource)}`;
                      return <span key={srcKey} className={`import-source-seg ${segTone}`} title={segTitle} />;
                    })}
                  </div>
                  <div className="import-monitor-muted">{progressSummaryText(rule, item, currentStatus?.timezone)}</div>
                  {missingLabels.length > 0 && (
                    <div className="import-missing-sources">
                      缺子表：{missingLabels.join("、")}{item?.auxEmptyStopped ? "（连续2次空返，已止损停重试）" : ""}
                    </div>
                  )}
                </div>
                <div className="import-timeline-success">
                  <span className="import-monitor-muted">近30天</span>
                  <RuleSuccess counts={successByWorkflowId.get(rule.workflowId)} />
                </div>
                <div className="import-timeline-right">
                  <span className={`import-run-badge is-${visual.tone}`}>{loading && !currentStatus ? "读取今天状态…" : visual.label}</span>
                  <div className="import-timeline-right-actions">
                    {showPauseTrial && (
                      <button
                        type="button"
                        className="secondary-button"
                        disabled={pausingRuleKey === rule.ruleKey}
                        onClick={() => void pauseTrialToday(rule.ruleKey, entity?.name || rule.ruleKey)}
                      >{pausingRuleKey === rule.ruleKey ? "停试中…" : "今日停试"}</button>
                    )}
                    {showResumeTrial && (
                      <button
                        type="button"
                        className="secondary-button"
                        disabled={resumingRuleKey === rule.ruleKey}
                        onClick={() => void resumeTrialToday(rule.ruleKey, entity?.name || rule.ruleKey)}
                      >{resumingRuleKey === rule.ruleKey ? "恢复中…" : "恢复今日试用"}</button>
                    )}
                    {canRequeue && item?.executionId && (
                      <button
                        type="button"
                        className="import-danger-button"
                        onClick={() => setRequeueTarget({ rule, logicalRunId: item.executionId!, entityName: entity?.name || rule.ruleKey })}
                      >重新排队</button>
                    )}
                    <button type="button" className="text-button" onClick={() => setSelection({ rule, entityKey: rule.entityKeys[0] })}>规则详情 →</button>
                  </div>
                </div>
              </article>;
            })}
          </div>

          <div className="import-concurrency-bar">
            <div className="import-concurrency-item">
              <strong>
                全局并发槽位上限：3 路
                <span className="import-slot-dots" aria-label={`当前并发 ${runningRules.length} / 3`}>
                  {[0, 1, 2].map((idx) => <span key={idx} className={`import-slot-dot ${idx < runningRules.length ? "is-busy" : ""}`} />)}
                </span>
              </strong>
              <p>
                {runningRules.length > 0
                  ? `当前执行中 ${runningRules.length} / 3 路：${runningRules.map((r) => `${entityByKey.get(r.entityKeys[0])?.name || r.ruleKey}（${r.browserGroup}）`).join("、")}`
                  : "当前执行中 0 / 3 路（不同浏览器组并行调度，天猫每槽内存上限 512MB）"}
              </p>
            </div>
            <div className="import-concurrency-item">
              <strong>legacy 共享槽位（<span className="import-mono">jd</span> + <span className="import-mono">jackyun</span>）</strong>
              <p>全部京东规则共用 <span className="import-mono">jd</span> 登录目录严格串行；吉客云（<span className="import-mono">jackyun</span>）目录独立但在 helper 层共用 legacy 槽（00:10 错峰）。</p>
            </div>
            <div className="import-concurrency-item">
              <strong>天猫 6 店独立并行组（<span className="import-mono">tmall-*</span>）</strong>
              <p>每店独立浏览器组、独立 Profile 与调试端口；不同天猫店之间可并行，也与京东组并行。</p>
            </div>
          </div>
        </div>
      )}

      <footer className="import-monitor-footer">
        <span>规则来自 <span className="import-mono">backend/workflow/autoimport_rules.json</span>，状态实时读取后端任务表；任务表完成不替代各业务批次行数与日期覆盖验收。</span>
        <span>{currentStatus ? `最近核查 ${formatChainStatusTime(currentStatus.checkedAt, currentStatus.timezone)}` : "尚未取得今天状态"}</span>
      </footer>
    </section>

    <dialog ref={dialog} className="import-rule-dialog" aria-labelledby="import-rule-title" onClose={() => setSelection(null)} onCancel={() => setSelection(null)}>
      {selection && selectedChain && selectedVisual && <>
        <header>
          <div>
            <span className="import-monitor-muted">工作流规则详情 · <span className="import-mono">{selection.rule.ruleKey}</span></span>
            <h2 id="import-rule-title">{selectedChain.label}</h2>
            <p>{selectedEntity?.name}（{selectedEntity ? displayPlatformName(selectedEntity.platform) : ""} · 账号 <span className="import-mono">{selection.rule.accountKey}</span>）</p>
          </div>
          <button type="button" className="secondary-button" onClick={() => setSelection(null)} aria-label="关闭规则详情">关闭</button>
        </header>
        <div className="import-rule-dialog-body">
          {selectedVisual.bucket === "needs_human" && (
            <div className="import-rule-callout">
              <strong>需要人工介入：</strong>
              {selectedStatus?.lastErrorClass ? `错误码 ${selectedStatus.lastErrorClass}；` : ""}
              {selectedStatus?.noAutoRetry ? "已标记凭据风险（noAutoRetry），" : ""}
              {selectedChain.humanRule}
            </div>
          )}
          {selectedVisual.bucket === "partial" && (
            <div className="import-rule-callout is-info">
              {selectedStatus?.auxEmptyStopped ? (
                <>
                  <strong>部分完成 · 辅源空返已止损：</strong>
                  主表已入库，{selectedStatus.auxEmptyStopReason || "辅助子源连续 2 次平台无数据，已停止当日自动重试以保护登录态"}。如需人工补采，可由管理员点击「重新排队」。
                </>
              ) : (
                <>
                  <strong>部分完成自动续跑：</strong>
                  已完成 {sourceProgressCounts(selection.rule, selectedStatus).done}/{selection.rule.sources.length} 项；
                  {selectedStatus?.nextRetryAt ? `预计 ${formatChainStatusTime(selectedStatus.nextRetryAt, currentStatus?.timezone)} 自动重试未完成来源。` : "今日不再自动重试，可由管理员重新排队补跑未完成来源。"}
                </>
              )}
            </div>
          )}

          <section className="import-dialog-section">
            <div className="import-dialog-section-head">
              <span>A. 规则配置（静态权威契约）</span>
              <span className={`import-group-tag ${browserGroupClass(selection.rule.browserGroup)}`}>{browserGroupLabel(selection.rule.browserGroup)}</span>
            </div>
            <dl className="import-run-facts">
              <div><dt>规则名称 / 键</dt><dd>{selection.rule.name}<div className="import-mono">{selection.rule.ruleKey}</div></dd></div>
              <div><dt>调度时间（北京时间）</dt><dd>{selection.rule.schedules.map(describeSchedule).join("、")}（每日 {selection.rule.scheduleAt} 自动入队）</dd></div>
              <div><dt>自动重试策略</dt><dd>间隔 {selection.rule.retry.intervalMinutes} 分钟 · 截止 {selection.rule.retry.until} · 当日 {retryLimitLabel(selection.rule.retry.maxAttempts)}<div className="import-monitor-muted">抢锁放弃冷却 5m 不计次数；超 15m 无心跳自动回收计次数</div></dd></div>
              <div><dt>并发与单次超时</dt><dd>单次上限 {selectedChain.timeoutMinutes} 分钟<div className="import-monitor-muted">{selectedChain.slotNote}</div></dd></div>
            </dl>
          </section>

          <section className="import-dialog-section">
            <div className="import-dialog-section-head">
              <span>B. 今日运行态与数据源进度（{currentStatus?.date || "今天"}）</span>
              <span className={`import-run-badge is-${selectedVisual.tone}`}>{selectedVisual.label}</span>
            </div>
            <dl className="import-run-facts">
              <div><dt>逻辑运行 ID</dt><dd className="import-mono" title={selectedStatus?.executionId || ""}>{selectedStatus?.executionId ? shortRunId(selectedStatus.executionId) : "今日尚未创建（未到点）"}</dd></div>
              <div><dt>已尝试次数</dt><dd>{attemptProgressLabel(selectedStatus?.attemptCount ?? 0, selection.rule.retry.maxAttempts)} 次</dd></div>
              <div><dt>最近开始 / 结束</dt><dd>{selectedStatus?.startedAt ? formatChainStatusTime(selectedStatus.startedAt, currentStatus?.timezone) : "—"} / {selectedStatus?.finishedAt ? formatChainStatusTime(selectedStatus.finishedAt, currentStatus?.timezone) : (selectedStatus?.overallStatus === "running" ? "运行中" : "—")}</dd></div>
              <div><dt>最近 30 天完成率</dt><dd className="import-rule-success"><RuleSuccess counts={successByWorkflowId.get(selection.rule.workflowId)} /></dd></div>
              <div><dt>最近心跳 / 下次重试</dt><dd>{selectedStatus?.heartbeatAt ? formatChainStatusTime(selectedStatus.heartbeatAt, currentStatus?.timezone) : "—"} / {selectedStatus?.nextRetryAt ? formatChainStatusTime(selectedStatus.nextRetryAt, currentStatus?.timezone) : "无"}</dd></div>
            </dl>
            <table className="import-mini-table">
              <thead><tr><th>数据来源</th><th>四阶段状态</th><th>业务状态</th><th>批次 ID / 错误码</th></tr></thead>
              <tbody>
                {selection.rule.sources.map((srcKey) => {
                  const sr = selectedStatus?.sourceResults?.find((x) => x.source === srcKey);
                  return <tr key={srcKey}>
                    <td><strong>{sourceLabel(srcKey)}</strong><div className="import-mono">{srcKey}</div></td>
                    <td>
                      <div className="import-phase-dots">
                        <span className={`import-phase-dot ${phaseTone(sr?.downloadStatus)}`}>下载</span>
                        <span className={`import-phase-dot ${phaseTone(sr?.validateStatus)}`}>校验</span>
                        <span className={`import-phase-dot ${phaseTone(sr?.importStatus)}`}>导入</span>
                        <span className={`import-phase-dot ${phaseTone(sr?.verifyStatus)}`}>回查</span>
                      </div>
                    </td>
                    <td>{sourceResultStateLabel(sr?.businessState, sr?.evidenceSource)}</td>
                    <td className="import-mono">{sr?.errorClass ? <span className="import-run-failure">{sr.errorClass}</span> : (sr?.batchId || sr?.reusedBatchId || "—")}</td>
                  </tr>;
                })}
              </tbody>
            </table>
          </section>

          <section className="import-dialog-section">
            <div className="import-dialog-section-head"><span>C. 业务范围与异常分级规则</span></div>
            <ul className="import-rule-bullets">
              <li><strong>采集范围：</strong>{selectedChain.scopeRule}</li>
              <li><strong>断点续跑：</strong>{selectedChain.resumeRule}</li>
              <li><strong>需人工介入边界：</strong>{selectedChain.humanRule}</li>
            </ul>
          </section>

          <details className="import-rule-provenance">
            <summary>D. 配置来源与核验边界</summary>
            <p>配置文件：<span className="import-mono">{selection.rule.definitionFile}</span> · 后端链路：<span className="import-mono">{selection.rule.backendChain}</span></p>
            <p>规则随系统发版生效；任务表状态只读查询数据库，不替代「数据导入 › 运行记录 › 业务报表」的落库行数与日期覆盖验收。</p>
          </details>
        </div>
        <footer>
          <div className="import-chain-actions">
            {onOpenQueueRecord && (
              <button
                type="button"
                className="secondary-button"
                onClick={() => {
                  const target: QueueJumpTarget = {
                    ruleKey: selection.rule.ruleKey,
                    chainKey: selection.rule.backendChain,
                    logicalRunId: selectedStatus?.executionId || undefined,
                  };
                  setSelection(null);
                  onOpenQueueRecord(target);
                }}
              >在运行记录查看任务队列明细 →</button>
            )}
            {onOpenBatches && (
              <button type="button" className="secondary-button" onClick={() => { setSelection(null); onOpenBatches(); }}>
                查看业务导入批次
              </button>
            )}
          </div>
          <div>
            {canPauseTrialToday(
              isTrialRule(selection.rule as Rule & { trial?: boolean }, trialRuleKeys),
              isTrialPausedToday(selection.rule.ruleKey, pausedTrialRules),
              canOperateTrial,
            ) && (
              <button
                type="button"
                className="secondary-button"
                disabled={pausingRuleKey === selection.rule.ruleKey}
                onClick={() => void pauseTrialToday(selection.rule.ruleKey, selectedEntity?.name || selection.rule.ruleKey)}
              >{pausingRuleKey === selection.rule.ruleKey ? "停试中…" : "今日停试"}</button>
            )}
            {canOperateTrial
              && isTrialRule(selection.rule as Rule & { trial?: boolean }, trialRuleKeys)
              && isTrialPausedToday(selection.rule.ruleKey, pausedTrialRules) && (
              <button
                type="button"
                className="secondary-button"
                disabled={resumingRuleKey === selection.rule.ruleKey}
                onClick={() => void resumeTrialToday(selection.rule.ruleKey, selectedEntity?.name || selection.rule.ruleKey)}
              >{resumingRuleKey === selection.rule.ruleKey ? "恢复中…" : "恢复今日试用"}</button>
            )}
            {isAdmin && canRequeueBucket(selectedVisual.bucket) && selectedStatus?.executionId ? (
              <button
                type="button"
                className="primary-button"
                onClick={() => setRequeueTarget({
                  rule: selection.rule,
                  logicalRunId: selectedStatus.executionId!,
                  entityName: selectedEntity?.name || selection.rule.ruleKey,
                })}
              >管理员重新排队</button>
            ) : (
              <span className="import-monitor-muted">
                {canRequeueBucket(selectedVisual.bucket)
                  ? "仅管理员可执行重新排队"
                  : "任务表运行 · 运行记录见数据导入 › 运行记录"}
              </span>
            )}
          </div>
        </footer>
      </>}
    </dialog>

    <dialog ref={confirmDialog} className="import-confirm-dialog" aria-labelledby="import-requeue-title" onClose={() => !requeueBusy && setRequeueTarget(null)}>
      {requeueTarget && <>
        <header><h3 id="import-requeue-title">确认重新排队</h3></header>
        <div className="import-confirm-body">
          <p>即将对 <strong>{requeueTarget.entityName}</strong>（<span className="import-mono">{requeueTarget.rule.ruleKey}</span>）执行重新排队：</p>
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
