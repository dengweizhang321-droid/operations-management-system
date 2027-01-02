"use client";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { useAiPageDetails } from "./ai-page-context-provider";
import FinanceAnnualProgressView, {
  type BatchDeleteTargetsRequest,
  type BatchMutationResult,
  type BatchUpdateManagerRequest,
  type TargetColumnKey,
} from "./finance-annual-progress-view";
import { StableReadContent } from "./ui/stable-read-content";
import { SearchableSelect } from "./ui/searchable-select";
import { buildSmoothAreaPath, buildSmoothPath } from "./ui/charts/chart-utils";
import { AnalyticsSlideDrawer, ProportionalWaterfallChart, type WaterfallStep } from "./ui/analytics/analytics-primitives";
import { validFinanceAnalysis, validTargetList, validTargetOptions } from "@/lib/sales/view-response";
import {
  decideFinanceDimensionReconciliation, financeAnalysisPayloadForRequest,
  financeDimensionOptionsToSalesOptions, parseFinanceDimensionFilterIssues,
  reconcileFinanceDimensionFilters, salesOutletKeyToFinanceKey, type SalesSharedFilterOptions,
} from "./sales-filter-bar";
import {
  validateFinanceTargetDeletionReason, type FinanceActualMetrics, type FinanceTarget,
  type FinanceAnalysisResponse, type FinanceTargetOptions, formatCurrencyFromCents, formatCount, Dot,
} from "./module-view-shared";
import { TARGET_BASIS_NOTE } from "@/lib/finance/target-basis-note";

const formatFinanceBps = (value: number | null | undefined) => value === null || value === undefined ? "—" : `${(value / 100).toFixed(1)}%`;
const formatFinanceChange = (current: number, comparison: number | null | undefined, points = false) => {
  if (comparison === null || comparison === undefined) return "暂无可比数据";
  if (points) {
    const difference = (current - comparison) / 100;
    return `${difference >= 0 ? "+" : ""}${difference.toFixed(1)} 个百分点`;
  }
  if (comparison === 0) return "基期为 0";
  const rate = (current - comparison) / Math.abs(comparison);
  return `${rate >= 0 ? "+" : ""}${(rate * 100).toFixed(1)}%`;
};
const financeChangeTone = (current: number, comparison: number | null | undefined, inverse = false) => {
  if (comparison === null || comparison === undefined || current === comparison) return "muted-text";
  const positive = current > comparison;
  return positive !== inverse ? "green-text" : "red-text";
};
const financeMonthLabel = (month: string) => `${month.slice(0, 4)}年${Number(month.slice(5))}月`;
const formatFinanceWan = (value: number) => new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 }).format(value / 1_000_000);
const financeProgressWidth = (value: number | null) => `${Math.max(0, Math.min(100, (value ?? 0) * 100))}%`;

function FinanceTrendChart({ rows }: { rows: Array<{ month: string } & FinanceActualMetrics> }) {
  const [hoveredIndex, setHoveredIndex] = useState<number | null>(null);
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const width = Math.max(760, rows.length * 92);
  const height = 296;
  const plot = { left: 42, right: width - 24, top: 48, bottom: 232 };
  const valuesFor = (key: "netSalesCents" | "profitCents") => rows.map((row) => row[key]);
  const coordinateSeries = (key: "netSalesCents" | "profitCents") => {
    const values = valuesFor(key);
    const minimum = Math.min(0, ...values);
    const maximum = Math.max(0, ...values);
    const span = maximum - minimum || 1;
    return values.map((value, index) => ({
      x: rows.length <= 1 ? (plot.left + plot.right) / 2 : plot.left + (plot.right - plot.left) * index / (rows.length - 1),
      y: plot.bottom - (value - minimum) / span * (plot.bottom - plot.top),
      value,
    }));
  };
  const salesPoints = coordinateSeries("netSalesCents");
  const profitPoints = coordinateSeries("profitCents");
  const salesPath = buildSmoothPath(salesPoints);
  const profitPath = buildSmoothPath(profitPoints);
  const salesArea = buildSmoothAreaPath(salesPoints, plot.bottom);
  const profitArea = buildSmoothAreaPath(profitPoints, plot.bottom);
  const activeRow = hoveredIndex !== null ? rows[hoveredIndex] : null;
  const activeX = hoveredIndex !== null ? salesPoints[hoveredIndex]?.x ?? plot.left : plot.left;
  const activeXPercent = (activeX / width) * 100;
  const flipTipLeft = activeXPercent > 62;
  const slotW = rows.length <= 1 ? (plot.right - plot.left) : (plot.right - plot.left) / (rows.length - 1);
  const animKey = `${rows[0]?.month ?? ""}-${rows.at(-1)?.month ?? ""}-${rows.length}`;

  return <div className="finance-trend-chart ui-chart-stage" onPointerLeave={() => setHoveredIndex(null)}>
    <div className="finance-chart-legend"><span><i className="blue" />净销售额（万）</span><span><i className="green" />利润（万）</span></div>
    <svg key={animKey} viewBox={`0 0 ${width} ${height}`} style={{ minWidth: `${width}px` }} role="img" aria-label="月度净销售额与利润趋势，节点单位万元">
      <defs>
        <linearGradient id={`fin-sales-${uid}`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#396149" stopOpacity="0.2" />
          <stop offset="100%" stopColor="#396149" stopOpacity="0.01" />
        </linearGradient>
        <linearGradient id={`fin-profit-${uid}`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#2d8a7e" stopOpacity="0.16" />
          <stop offset="100%" stopColor="#2d8a7e" stopOpacity="0.01" />
        </linearGradient>
      </defs>
      {[0, 1, 2, 3, 4].map((index) => { const y = plot.top + (plot.bottom - plot.top) * index / 4; return <line key={index} x1={plot.left} x2={plot.right} y1={y} y2={y} className={index === 4 ? "ui-chart-zero-axis" : "finance-grid-line ui-chart-grid"} />; })}
      {hoveredIndex !== null && <line className="ui-chart-crosshair" x1={activeX} x2={activeX} y1={plot.top - 6} y2={plot.bottom} />}
      {salesArea && <path d={salesArea} fill={`url(#fin-sales-${uid})`} className="ui-chart-area-anim" />}
      {profitArea && <path d={profitArea} fill={`url(#fin-profit-${uid})`} className="ui-chart-area-anim" />}
      {salesPath && <path d={salesPath} pathLength={100} className="finance-line sales ui-chart-line-anim" />}
      {profitPath && <path d={profitPath} pathLength={100} className="finance-line profit ui-chart-line-anim" />}
      {salesPoints.map((point, index) => <g key={`sales-${rows[index].month}`}><circle cx={point.x} cy={point.y} r={hoveredIndex === index ? 6 : 4} className="finance-point sales ui-chart-point-anim" style={{ animationDelay: `${Math.min(340, index * 36)}ms` }}><title>{`${financeMonthLabel(rows[index].month)} 净销售额 ${formatCurrencyFromCents(point.value)}`}</title></circle><text x={point.x} y={Math.max(22, point.y - 11)} textAnchor="middle" className="finance-node-label sales">{formatFinanceWan(point.value)}</text></g>)}
      {profitPoints.map((point, index) => <g key={`profit-${rows[index].month}`}><circle cx={point.x} cy={point.y} r={hoveredIndex === index ? 6 : 4} className="finance-point profit ui-chart-point-anim" style={{ animationDelay: `${120 + Math.min(340, index * 36)}ms` }}><title>{`${financeMonthLabel(rows[index].month)} 利润 ${formatCurrencyFromCents(point.value)}`}</title></circle><text x={point.x} y={Math.min(256, point.y + 21)} textAnchor="middle" className="finance-node-label profit">{formatFinanceWan(point.value)}</text></g>)}
      {rows.map((row, index) => {
        const x = salesPoints[index].x;
        return <g key={row.month}>
          <text x={x} y="278" textAnchor="middle" className="finance-axis-label">{row.month.slice(2)}</text>
          <rect className="ui-chart-hit" x={Math.max(plot.left - 16, x - slotW / 2)} y={plot.top - 10} width={Math.max(24, slotW)} height={plot.bottom - plot.top + 36} onPointerEnter={() => setHoveredIndex(index)} />
        </g>;
      })}
    </svg>
    {activeRow && (
      <div
        className="ui-chart-tip"
        style={
          flipTipLeft
            ? { left: `calc(${activeXPercent.toFixed(2)}% - 14px)`, transform: "translateX(-100%)", top: 36 }
            : { left: `calc(${activeXPercent.toFixed(2)}% + 14px)`, top: 36 }
        }
      >
        <span className="ui-chart-tip-title">{financeMonthLabel(activeRow.month)}</span>
        <div className="ui-chart-tip-row">
          <span className="ui-chart-tip-label"><i className="ui-chart-tip-dot" style={{ background: "#396149" }} />净销售额</span>
          <span className="ui-chart-tip-value">{formatCurrencyFromCents(activeRow.netSalesCents)}</span>
        </div>
        <div className="ui-chart-tip-row">
          <span className="ui-chart-tip-label"><i className="ui-chart-tip-dot" style={{ background: "#2d8a7e" }} />利润</span>
          <span className="ui-chart-tip-value">{formatCurrencyFromCents(activeRow.profitCents)}</span>
        </div>
        <div className="ui-chart-tip-note">利润率 {formatFinanceBps(activeRow.profitMarginBps)} · 大毛利率 {formatFinanceBps(activeRow.grossMarginBps)}</div>
      </div>
    )}
  </div>;
}

function FinanceKpiCard({ label, value, targetLabel, progress, mom, yoy, tone, icon, warnWhenOverTarget = false }: {
  label: string;
  value: string;
  targetLabel: string;
  progress: number | null;
  mom: { text: string; tone: string };
  yoy: { text: string; tone: string };
  tone: "blue" | "green" | "purple" | "orange" | "cyan" | "red";
  icon?: string;
  warnWhenOverTarget?: boolean;
}) {
  const isWarn = warnWhenOverTarget && progress !== null && progress > 1;
  const iconTone = tone === "green" || tone === "cyan" ? "teal" : tone === "purple" ? "purple" : tone === "orange" ? "warn" : tone === "red" ? "danger" : "";
  return <article className={`ar-fin-kcard${isWarn ? " warn" : ""}`}>
    <div className="ar-fin-kcard-head">
      <span>{label}</span>
      <i className={`ar-fin-kcard-icon ${iconTone}`}>{icon ?? (tone === "blue" ? "销" : tone === "green" ? "利" : tone === "purple" ? "毛" : "费")}</i>
    </div>
    <strong className="ar-fin-kcard-val" title={value}>{value}</strong>
    <div className="ar-fin-kcard-comp"><small className={mom.tone}>环比 {mom.text}</small><small className={yoy.tone}>同比 {yoy.text}</small></div>
    <div className="ar-fin-kcard-foot"><span>{targetLabel}</span>{progress !== null && <b>{(progress * 100).toFixed(1)}%</b>}</div>
    {progress !== null && <div className="ar-fin-track"><i style={{ width: financeProgressWidth(progress), background: isWarn ? "var(--color-warning)" : undefined }} /></div>}
  </article>;
}

type FinanceFilterOption = string | { value: string; label: string };

function FinanceMultiFilterSelect({ label, allLabel, options, selected, onChange }: {
  label: string;
  allLabel: string;
  options: FinanceFilterOption[];
  selected: string[] | null;
  onChange: (next: string[] | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const closeWhenOutside = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", closeWhenOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeWhenOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [open]);
  const normalizedOptions = options.map((option) => typeof option === "string" ? { value: option, label: option } : option);
  const visibleOptions = normalizedOptions.filter((option) => option.label.toLowerCase().includes(search.trim().toLowerCase()));
  const isAll = selected === null;
  const selectedValues = selected ?? [];
  const summary = isAll ? allLabel : `已选 ${formatCount(selectedValues.length)} 个${label}`;
  const toggleOption = (value: string) => {
    if (isAll) {
      onChange([value]);
      return;
    }
    const next = selectedValues.includes(value) ? selectedValues.filter((item) => item !== value) : [...selectedValues, value];
    if (next.length === 0 || next.length === normalizedOptions.length) onChange(null);
    else onChange(next);
  };
  return <div ref={rootRef} className={`multi-filter-select finance-multi-filter ${open ? "open" : ""}`}>
    <button type="button" className="multi-filter-trigger" aria-label={`${label}多选`} aria-haspopup="listbox" aria-expanded={open} onClick={() => { setOpen((value) => !value); setSearch(""); }}><span title={summary}>{summary}</span><i>⌄</i></button>
    {open && <div className="multi-filter-menu" role="listbox" aria-label={`${label}多选`} aria-multiselectable="true">
      <div className="multi-filter-menu-head"><strong>{label}筛选</strong><button type="button" onClick={() => onChange(null)} disabled={isAll}>全选</button></div>
      <label className="multi-filter-search">⌕<input type="search" value={search} onChange={(event) => setSearch(event.target.value)} placeholder={`搜索${label}`} aria-label={`搜索${label}`} /></label>
      <button type="button" className={isAll ? "selected" : ""} role="option" aria-selected={isAll} onClick={() => onChange(null)}><i>{isAll ? "✓" : ""}</i><span>{allLabel}</span></button>
      {visibleOptions.map((option) => { const checked = isAll || selectedValues.includes(option.value); return <button type="button" key={option.value} className={checked ? "selected" : ""} role="option" aria-selected={checked} onClick={() => toggleOption(option.value)}><i>{checked ? "✓" : ""}</i><span title={option.label}>{option.label}</span></button>; })}
      {visibleOptions.length === 0 && <p className="multi-filter-menu-empty">没有匹配项</p>}
    </div>}
  </div>;
}

type FinanceExpenseSortKey = "name" | "current" | "feeRateBps" | "previous" | "momRate" | "yearAgo" | "yearAgoFeeRateBps" | "yoyRate" | "abnormal";

function FinanceSortButton({ label, column, activeColumn, direction, onSort }: {
  label: string;
  column: FinanceExpenseSortKey;
  activeColumn: FinanceExpenseSortKey;
  direction: "asc" | "desc";
  onSort: (column: FinanceExpenseSortKey) => void;
}) {
  const active = column === activeColumn;
  return <button type="button" className={`finance-sort-button ${active ? "active" : ""}`} onClick={() => onSort(column)} title={active ? (direction === "desc" ? "当前从高到低，点击切换为从低到高" : "当前从低到高，点击切换为从高到低") : `按${label}排序`}><span>{label}</span><i aria-hidden="true">{active ? (direction === "desc" ? "↓" : "↑") : "⇅"}</i></button>;
}

function isoMonthsBetween(startDate: string, endDate: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(startDate) || !/^\d{4}-\d{2}-\d{2}$/.test(endDate) || startDate > endDate) return [];
  const [startYear, startMonth] = startDate.split("-").map(Number);
  const [endYear, endMonth] = endDate.split("-").map(Number);
  const values: string[] = [];
  for (let year = startYear, month = startMonth; year < endYear || (year === endYear && month <= endMonth);) {
    values.push(`${year}-${String(month).padStart(2, "0")}`);
    month += 1;
    if (month > 12) { year += 1; month = 1; }
  }
  return values.slice(0, 24);
}

export function FinanceAnalysisView({
  identity,
  customStartDate,
  customEndDate,
  selectedPlatforms,
  selectedShopKeys,
  onDimensionFiltersChange,
  onFilterOptionsChange,
}: {
  identity?: unknown;
  customStartDate: string;
  customEndDate: string;
  selectedPlatforms: string[];
  selectedShopKeys: string[];
  onDimensionFiltersChange: (platforms: string[], outletKeys: string[]) => void;
  onFilterOptionsChange: (options: SalesSharedFilterOptions) => void;
}) {
  const globalMonths = useMemo(() => isoMonthsBetween(customStartDate, customEndDate), [customEndDate, customStartDate]);
  const [selectedMonths, setSelectedMonths] = useState<string[] | null>(globalMonths);
  const [allowInitialMonthFallback, setAllowInitialMonthFallback] = useState(true);
  const [bridgeMode, setBridgeMode] = useState<"formula" | "waterfall">("formula");
  const [expenseQuickFilter, setExpenseQuickFilter] = useState<"all" | "abnormal" | "promotion" | "non_promotion">("all");
  const [flashedExpense, setFlashedExpense] = useState<string | null>(null);
  const flashTimersRef = useRef<number[]>([]);
  const [expenseSearch, setExpenseSearch] = useState("");
  const [expenseSort, setExpenseSort] = useState<{ column: FinanceExpenseSortKey; direction: "asc" | "desc" }>({ column: "current", direction: "desc" });
  const [dataResult, setDataResult] = useState<{ requestSignature: string; payload: FinanceAnalysisResponse } | null>(null);
  // Filter options survive a refresh; financial results still require an exact request signature.
  const [monthOptions, setMonthOptions] = useState<Array<{ value: string; label: string }>>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [filterReconciliationNotice, setFilterReconciliationNotice] = useState("");
  const [pendingDimensionChange, setPendingDimensionChange] = useState<{
    platforms: string[];
    outletKeys: string[];
    notice: string;
  } | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  const analysisRequestGenerationRef = useRef(0);
  const reconciledDimensionSignatureRef = useRef<string | null>(null);
  const dimensionSignature = JSON.stringify([selectedPlatforms, selectedShopKeys]);
  const requestSignature = JSON.stringify([
    globalMonths,
    selectedMonths,
    allowInitialMonthFallback,
    selectedPlatforms,
    selectedShopKeys,
  ]);
  const data = financeAnalysisPayloadForRequest(dataResult, requestSignature);
  useAiPageDetails("sales", {
    period: null,
    filters: { dataset: "finance_analysis", months: data?.selection?.months ?? data?.selectedMonths ?? (selectedMonths === null ? ["*"] : selectedMonths), platforms: selectedPlatforms, outletKeys: selectedShopKeys },
  });


  useEffect(() => {
    setSelectedMonths(globalMonths);
    setAllowInitialMonthFallback(true);
  }, [globalMonths]);

  useEffect(() => {
    if (filterReconciliationNotice && reconciledDimensionSignatureRef.current !== dimensionSignature) {
      reconciledDimensionSignatureRef.current = null;
      setFilterReconciliationNotice("");
    }
  }, [dimensionSignature, filterReconciliationNotice]);

  useEffect(() => {
    const controller = new AbortController();
    const generation = ++analysisRequestGenerationRef.current;
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || generation !== analysisRequestGenerationRef.current) return;
      setError("财报读取超时，请重试。"); setLoading(false); controller.abort();
    }, 30_000);
    void (async () => {
      setLoading(true);
      setError("");
      setPendingDimensionChange(null);
      try {
        const query = new URLSearchParams();
        if (selectedMonths === null) query.append("month", "*");
        else selectedMonths.forEach((month) => query.append("month", month));
        if (allowInitialMonthFallback && selectedMonths !== null && selectedMonths.length > 0) {
          query.set("initialMonthFallback", "latest_completed");
        }
        const validSelectedShopKeys = selectedShopKeys.filter((shopKey) => salesOutletKeyToFinanceKey(shopKey) !== null);
        if (validSelectedShopKeys.length !== selectedShopKeys.length) {
          const removedCount = selectedShopKeys.length - validSelectedShopKeys.length;
          setPendingDimensionChange({
            platforms: selectedPlatforms,
            outletKeys: validSelectedShopKeys,
            notice: `已按你的确认从当前链接移除 ${removedCount} 个无法识别的店铺筛选；财报仍按平台与店铺复合身份严格校验。`,
          });
          setError(`当前链接包含 ${removedCount} 个无法识别的店铺筛选。为避免未经服务端确认扩大查询范围，系统没有自动清除。`);
          return;
        }
        selectedPlatforms.forEach((platform) => query.append("platform", platform));
        validSelectedShopKeys.map(salesOutletKeyToFinanceKey).filter((value): value is string => value !== null).forEach((shop) => query.append("shop", shop));
        const queryText = query.toString();
        const response = await fetch(`/api/finance/analysis${queryText ? `?${queryText}` : ""}`, { cache: "no-store", signal: controller.signal });
        const payload = await response.json().catch(() => null) as (FinanceAnalysisResponse & { code?: string }) | null;
        const isDimensionFailure = response.status === 400 && payload?.code === "finance_dimension_filter_out_of_scope";
        if (isDimensionFailure && (selectedPlatforms.length > 0 || validSelectedShopKeys.length > 0)) {
          const issues = parseFinanceDimensionFilterIssues(payload);
          if (!issues) throw new Error("财报筛选校验响应格式不完整，请重试。");
          const reconciliation = reconcileFinanceDimensionFilters(
            selectedPlatforms,
            validSelectedShopKeys,
            issues,
          );
          const decision = decideFinanceDimensionReconciliation(reconciliation);
          if (decision === "reject") {
            throw new Error(payload.error || "财报筛选与当前财务期间不一致，请清空筛选后重试。");
          }
          if (controller.signal.aborted || generation !== analysisRequestGenerationRef.current) return;
          const removedParts = [
            reconciliation.removedPlatforms.length ? `平台“${reconciliation.removedPlatforms.join("、")}”` : "",
            reconciliation.removedShops.length ? `店铺“${reconciliation.removedShops.join("、")}”` : "",
          ].filter(Boolean);
          const reconciliationNotice = `${removedParts.join("及")}不在当前财报范围，已同步从公共筛选和当前链接中移除。`;
          if (decision === "require_confirmation") {
            setPendingDimensionChange({
              platforms: reconciliation.platforms,
              outletKeys: reconciliation.outletKeys,
              notice: reconciliationNotice,
            });
            setError(`${payload.error || "当前筛选不在财报范围。"} 为避免自动扩大到全部财报，系统没有自动清除；请确认后再继续。`);
            return;
          }
          reconciledDimensionSignatureRef.current = JSON.stringify([reconciliation.platforms, reconciliation.outletKeys]);
          setFilterReconciliationNotice(reconciliationNotice);
          onDimensionFiltersChange(reconciliation.platforms, reconciliation.outletKeys);
          return;
        }
        if (!response.ok || !payload) throw new Error(payload?.error || `财报分析读取失败（${response.status}）`);
        if (!validFinanceAnalysis(payload)) throw new Error("财报响应不完整，请重试。");
        if (payload.hasData && payload.selection) {
          const same = (left: string[], right: string[]) => JSON.stringify([...left].sort()) === JSON.stringify([...right].sort());
          const wantedShops = validSelectedShopKeys.map(salesOutletKeyToFinanceKey).filter((value): value is string => value !== null);
          if (!same(payload.selection.platforms, selectedPlatforms) || !same(payload.selection.shops, wantedShops)
            || (payload.selection.fallbackApplied && !allowInitialMonthFallback)
            || (selectedMonths !== null && !same(payload.selection.fallbackApplied ? payload.selection.requestedMonths ?? [] : payload.selection.months, selectedMonths))) {
            throw new Error("财报响应范围与当前选择不一致，请重试。");
          }
        }
        if (controller.signal.aborted || generation !== analysisRequestGenerationRef.current) return;
        if (payload.filters) onFilterOptionsChange(financeDimensionOptionsToSalesOptions(payload.filters));
        setMonthOptions(payload.months.map((item) => ({ value: item.month, label: financeMonthLabel(item.month) })));
        setDataResult({ requestSignature, payload });
      } catch (requestError) {
        if (controller.signal.aborted || generation !== analysisRequestGenerationRef.current
          || (requestError instanceof DOMException && requestError.name === "AbortError")) return;
        setError(requestError instanceof Error ? requestError.message : "暂时无法读取财报分析");
      } finally {
        window.clearTimeout(timeout);
        if (!controller.signal.aborted && generation === analysisRequestGenerationRef.current) setLoading(false);
      }
    })();
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [allowInitialMonthFallback, onDimensionFiltersChange, onFilterOptionsChange, requestSignature, retryKey, selectedMonths, selectedPlatforms, selectedShopKeys]);

  const confirmPendingDimensionChange = () => {
    if (!pendingDimensionChange) return;
    reconciledDimensionSignatureRef.current = JSON.stringify([
      pendingDimensionChange.platforms,
      pendingDimensionChange.outletKeys,
    ]);
    setFilterReconciliationNotice(pendingDimensionChange.notice);
    setPendingDimensionChange(null);
    setError("");
    setDataResult(null);
    onDimensionFiltersChange(pendingDimensionChange.platforms, pendingDimensionChange.outletKeys);
  };

  const resultState = !data && (loading || !error) ? <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在生成财报分析</strong><p>可继续搜索并多选月份、店铺，结果按最新选择更新。</p></section>
    : error && !data ? <section className="panel data-state data-state-error" role="alert"><span className="state-symbol">!</span><strong>财报分析加载失败</strong><p>{error}</p>{pendingDimensionChange
    ? <button className="secondary-button" onClick={confirmPendingDimensionChange}>{pendingDimensionChange.platforms.length || pendingDimensionChange.outletKeys.length ? "移除异常筛选并继续" : "清除筛选并查看全部财报"}</button>
    : <button className="secondary-button" onClick={() => setRetryKey((key) => key + 1)}>重新加载</button>}</section>
    : !data?.hasData || !data.current || !data.targets || !data.progress || !data.yearToDate ? <section className="panel data-state finance-empty-state"><span className="state-symbol">财</span><strong>当前筛选没有月度财报数据</strong><p>可调整月份和店铺筛选，或到“数据导入”上传月度财报。</p></section> : null;

  const current = data?.current;
  const previous = data?.previous;
  const yearAgo = data?.yearAgo;
  const targets = data?.targets?.month;
  const progress = data?.progress?.month;
  const selectedPeriodName = !data?.selectedMonth ? "等待所选期间结果" : data.selectedMonths && data.selectedMonths.length > 1
    ? `${financeMonthLabel(data.selectedMonths[0])}—${financeMonthLabel(data.selectedMonths.at(-1)!)}（${data.selectedMonths.length}个月）`
    : financeMonthLabel(data.selectedMonth!);
  const activeMonthSelection = allowInitialMonthFallback && data?.selection?.fallbackApplied
    ? data.selectedMonths ?? selectedMonths
    : selectedMonths;
  const clearFlashTimers = useCallback(() => {
    flashTimersRef.current.forEach((id) => window.clearTimeout(id));
    flashTimersRef.current = [];
  }, []);
  useEffect(() => () => clearFlashTimers(), [clearFlashTimers]);
  useEffect(() => {
    clearFlashTimers();
    setFlashedExpense(null);
  }, [clearFlashTimers, requestSignature]);

  const normalizedExpenseSearch = expenseSearch.trim().toLocaleLowerCase("zh-CN");
  const allExpenses = data?.expenses ?? [];
  const abnormalExpenseCount = allExpenses.filter((item) => item.abnormal).length;
  const isPromotionExpense = (name: string) => name.startsWith("销售费用_推广费用_");
  const promotionExpenseCount = allExpenses.filter((item) => isPromotionExpense(item.name)).length;
  const nonPromotionExpenseCount = allExpenses.length - promotionExpenseCount;
  const maxExpenseFeeBps = Math.max(100, ...allExpenses.map((item) => Math.max(0, item.feeRateBps ?? 0)));
  const expenseRows = allExpenses.filter((item) => {
    if (expenseQuickFilter === "abnormal" && !item.abnormal) return false;
    if (expenseQuickFilter === "promotion" && !isPromotionExpense(item.name)) return false;
    if (expenseQuickFilter === "non_promotion" && isPromotionExpense(item.name)) return false;
    if (!normalizedExpenseSearch) return true;
    const displayName = item.name.replace(/^销售费用_/, "").replaceAll("_", " / ");
    return `${item.name} ${displayName}`.toLocaleLowerCase("zh-CN").includes(normalizedExpenseSearch);
  }).sort((left, right) => {
    if (expenseSort.column === "name") {
      const result = left.name.localeCompare(right.name, "zh-CN");
      return expenseSort.direction === "asc" ? result : -result;
    }
    const leftValue = left[expenseSort.column];
    const rightValue = right[expenseSort.column];
    if (leftValue === null && rightValue === null) return 0;
    if (leftValue === null) return 1;
    if (rightValue === null) return -1;
    const result = Number(leftValue) - Number(rightValue);
    return expenseSort.direction === "asc" ? result : -result;
  });
  const jumpToExpenseFilter = (filter: "all" | "abnormal" | "promotion" | "non_promotion", targetName?: string) => {
    setExpenseQuickFilter(filter);
    clearFlashTimers();
    if (targetName) {
      setExpenseSearch("");
      setFlashedExpense(targetName);
      const t1 = window.setTimeout(() => {
        document.getElementById(`fin-exp-${encodeURIComponent(targetName)}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
      }, 60);
      const t2 = window.setTimeout(() => setFlashedExpense((cur) => cur === targetName ? null : cur), 2600);
      flashTimersRef.current = [t1, t2];
    } else {
      document.getElementById("finance-expense-section")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };
  const matchAnomalyExpense = (title: string, detail: string) => {
    const combined = `${title} ${detail}`.toLocaleLowerCase("zh-CN");
    // Match longest normalized subject name first so multi-level Kingdee names (with `_`) match accurately.
    const candidates = [...allExpenses].sort((a, b) => b.name.length - a.name.length);
    return candidates.find((exp) => {
      const rawLower = exp.name.toLocaleLowerCase("zh-CN");
      const strippedUnderscore = exp.name.replace(/^销售费用_/, "").toLocaleLowerCase("zh-CN");
      const strippedSlash = strippedUnderscore.replaceAll("_", " / ");
      const strippedSpace = strippedUnderscore.replaceAll("_", " ");
      return combined.includes(rawLower) || combined.includes(strippedUnderscore) || combined.includes(strippedSlash) || combined.includes(strippedSpace);
    }) ?? null;
  };
  const bridgeScale = Math.max(1, current ? Math.abs(current.netSalesCents) : 1, current ? Math.abs(current.grossProfitCents) : 1);
  const bridgeBarPct = (cents: number) => `${Math.max(3, Math.min(100, Math.abs(cents) / bridgeScale * 100)).toFixed(1)}%`;
  const bridgeGapBeforeGross = current ? current.grossProfitCents - (current.netSalesCents - current.netCostCents) : 0;
  const bridgeGapBeforeSmall = current ? current.smallProfitCents - (current.grossProfitCents - current.sellingExpenseCents) : 0;
  const bridgeGapBeforeProfit = current ? current.profitCents - (current.smallProfitCents - current.otherExpenseCents) : 0;
  const waterfallSteps: WaterfallStep[] = current ? [
    { key: "netSales", label: "净销售额", subLabel: "100.0%", valueCents: current.netSalesCents, kind: "total", tone: "brand" },
    { key: "cogs", label: "实际发货成本", subLabel: current.netSalesCents ? `占 ${formatFinanceBps(Math.round(current.netCostCents / current.netSalesCents * 10_000))}` : undefined, valueCents: -current.netCostCents, kind: "delta", tone: "muted" },
    ...(Math.abs(bridgeGapBeforeGross) >= 100 ? [{ key: "otherIncome", label: "其他业务收支", subLabel: "大毛利调整", valueCents: bridgeGapBeforeGross, kind: "delta" as const, tone: bridgeGapBeforeGross >= 0 ? "teal" as const : "warn" as const }] : []),
    { key: "grossProfit", label: "大毛利", subLabel: `毛利率 ${formatFinanceBps(current.grossMarginBps)}`, valueCents: current.grossProfitCents, kind: "subtotal", tone: "teal" },
    { key: "selling", label: "销售费用", subLabel: current.netSalesCents ? `费率 ${formatFinanceBps(Math.round(current.sellingExpenseCents / current.netSalesCents * 10_000))}` : undefined, valueCents: -current.sellingExpenseCents, kind: "delta", tone: "warn" },
    ...(Math.abs(bridgeGapBeforeSmall) >= 100 ? [{ key: "smallGap", label: "小毛利调整", subLabel: "口径差额", valueCents: bridgeGapBeforeSmall, kind: "delta" as const, tone: bridgeGapBeforeSmall >= 0 ? "teal" as const : "warn" as const }] : []),
    { key: "smallProfit", label: "小毛利", subLabel: `小毛利率 ${formatFinanceBps(current.smallMarginBps)}`, valueCents: current.smallProfitCents, kind: "subtotal", tone: "teal" },
    { key: "other", label: "其他费用", subLabel: "管理/财务/税费", valueCents: -current.otherExpenseCents, kind: "delta", tone: "danger" },
    ...(Math.abs(bridgeGapBeforeProfit) >= 100 ? [{ key: "nonOperating", label: "营业外收支", subLabel: "利润前调整", valueCents: bridgeGapBeforeProfit, kind: "delta" as const, tone: bridgeGapBeforeProfit >= 0 ? "teal" as const : "danger" as const }] : []),
    { key: "profit", label: "利润", subLabel: `利润率 ${formatFinanceBps(current.profitMarginBps)}`, valueCents: current.profitCents, kind: "subtotal", tone: current.profitCents < 0 ? "danger" : "brand" },
  ] : [];
  const updateExpenseSort = (column: FinanceExpenseSortKey) => setExpenseSort((currentSort) => ({
    column,
    direction: currentSort.column === column ? (currentSort.direction === "desc" ? "asc" : "desc") : column === "name" ? "asc" : "desc",
  }));
  const selectMonthsStrictly = (months: string[] | null) => {
    setAllowInitialMonthFallback(false);
    setSelectedMonths(months);
  };
  const resetMonthsStrictly = () => {
    setAllowInitialMonthFallback(false);
    setSelectedMonths(globalMonths);
  };

  const stableProps = { owner: JSON.stringify([customStartDate, customEndDate]), identity, pending: loading || !data, complete: Boolean(data), error: Boolean(error) };
  return <div className="finance-analysis-page ar-root">
    <section className="ar-ctx-bar" aria-label="财报分析控制条">
      <div className="ar-ctx-left">
        <span className="ar-live-dot" aria-hidden="true" />
        <h2 className="ar-ctx-title">财报经营分析</h2>
        <span className="ar-badge ar-badge-brand">{selectedPeriodName}</span>
        <span className="ar-badge ar-badge-neutral">数据截止 {data?.sync?.dataCutoffMonth ?? "—"}</span>
        <span className="ar-ctx-meta">平台与店铺继承销售分析公共筛选 · 全局 {customStartDate} 至 {customEndDate}</span>
      </div>
      <div className="ar-ctx-right">
        <FinanceMultiFilterSelect label="月份" allLabel="全部月份" options={monthOptions} selected={activeMonthSelection} onChange={selectMonthsStrictly} />
        <button type="button" className="row-action" disabled={loading} onClick={() => setRetryKey((key) => key + 1)}>刷新财报</button>
      </div>
    </section>
    <StableReadContent {...stableProps} preserveViewport={false} preserveBlockHeight>
    {resultState}
    {loading && data && <div className="inline-feedback" role="status">正在刷新当前财报范围，成功结果仍保留。</div>}
    {error && data && <div className="inline-feedback error" role="alert">财报刷新失败：{error}<button type="button" className="row-action" onClick={() => setRetryKey((key) => key + 1)}>重试</button></div>}
    {allowInitialMonthFallback && data?.selection?.fallbackApplied && <div className="inline-feedback warning" role="status"><strong>已显示最新可用财报</strong><span>全局月份 {data.selection.requestedMonths?.join("、") || globalMonths.join("、")} 尚未导入，已安全回退至 {data.selectedMonth}；手动选择月份后将严格按选择读取。</span></div>}
    {filterReconciliationNotice && <div className="inline-feedback warning" role="status"><strong>已调整财报筛选</strong><span>{filterReconciliationNotice}</span></div>}
    {data && data.selection?.truncated && <div className="inline-feedback warning" role="status"><strong>分析范围已设上限</strong><span>当前共有 {data.selection.availableMonthCount} 个可用月份，“全部月份”仅分析最近 {data.selection.months.length} 个月；如需更早月份，请在月份筛选中明确选择。</span></div>}
    {data?.hasData && current && targets && progress && data.yearToDate && <>
    {Boolean(data.targets?.legacyCompatibility?.excluded) && <div className="inline-feedback warning" role="status"><strong>旧目标缺少平台身份</strong><span>{data.targets?.legacyCompatibility?.reason} 当前有 {data.targets?.legacyCompatibility?.excluded} 项未参与本次 KPI。</span></div>}
    <section className="ar-fin-kpi-grid">
      <FinanceKpiCard label="净销售额" value={formatCurrencyFromCents(current.netSalesCents)} targetLabel={targets.salesTargetCents > 0 ? `目标 ${formatCurrencyFromCents(targets.salesTargetCents)}` : "尚未设置销售目标"} progress={progress.sales} mom={{ text: formatFinanceChange(current.netSalesCents, previous?.netSalesCents), tone: financeChangeTone(current.netSalesCents, previous?.netSalesCents) }} yoy={{ text: formatFinanceChange(current.netSalesCents, yearAgo?.netSalesCents), tone: financeChangeTone(current.netSalesCents, yearAgo?.netSalesCents) }} tone="blue" />
      <FinanceKpiCard label="利润" value={formatCurrencyFromCents(current.profitCents)} targetLabel={targets.profitTargetCents > 0 ? `目标 ${formatCurrencyFromCents(targets.profitTargetCents)}` : "尚未设置利润目标"} progress={progress.profit} mom={{ text: formatFinanceChange(current.profitCents, previous?.profitCents), tone: financeChangeTone(current.profitCents, previous?.profitCents) }} yoy={{ text: formatFinanceChange(current.profitCents, yearAgo?.profitCents), tone: financeChangeTone(current.profitCents, yearAgo?.profitCents) }} tone="green" />
      <FinanceKpiCard label="大毛利率" value={formatFinanceBps(current.grossMarginBps)} targetLabel="大毛利 ÷ 净销售额" progress={null} mom={{ text: formatFinanceChange(current.grossMarginBps, previous?.grossMarginBps, true), tone: financeChangeTone(current.grossMarginBps, previous?.grossMarginBps) }} yoy={{ text: formatFinanceChange(current.grossMarginBps, yearAgo?.grossMarginBps, true), tone: financeChangeTone(current.grossMarginBps, yearAgo?.grossMarginBps) }} tone="cyan" icon="大" />
      <FinanceKpiCard label="小毛利率" value={formatFinanceBps(current.smallMarginBps)} targetLabel={targets.smallMarginBps > 0 ? `目标 ${formatFinanceBps(targets.smallMarginBps)}` : "尚未设置小毛利率目标"} progress={targets.smallMarginBps > 0 ? current.smallMarginBps / targets.smallMarginBps : null} mom={{ text: formatFinanceChange(current.smallMarginBps, previous?.smallMarginBps, true), tone: financeChangeTone(current.smallMarginBps, previous?.smallMarginBps) }} yoy={{ text: formatFinanceChange(current.smallMarginBps, yearAgo?.smallMarginBps, true), tone: financeChangeTone(current.smallMarginBps, yearAgo?.smallMarginBps) }} tone="purple" />
      <FinanceKpiCard label="推广费占比" value={formatFinanceBps(current.promotionFeeRatioBps)} targetLabel={targets.promotionFeeRatioBps > 0 ? `目标不高于 ${formatFinanceBps(targets.promotionFeeRatioBps)}` : "尚未设置推广费占比目标"} progress={targets.promotionFeeRatioBps > 0 ? current.promotionFeeRatioBps / targets.promotionFeeRatioBps : null} mom={{ text: formatFinanceChange(current.promotionFeeRatioBps, previous?.promotionFeeRatioBps, true), tone: financeChangeTone(current.promotionFeeRatioBps, previous?.promotionFeeRatioBps, true) }} yoy={{ text: formatFinanceChange(current.promotionFeeRatioBps, yearAgo?.promotionFeeRatioBps, true), tone: financeChangeTone(current.promotionFeeRatioBps, yearAgo?.promotionFeeRatioBps, true) }} tone="orange" warnWhenOverTarget />
      <FinanceKpiCard label="退货率" value={formatFinanceBps(current.returnRateBps)} targetLabel={`退货额 ${formatCurrencyFromCents(current.returnAmountCents)}`} progress={null} mom={{ text: formatFinanceChange(current.returnRateBps, previous?.returnRateBps, true), tone: financeChangeTone(current.returnRateBps, previous?.returnRateBps, true) }} yoy={{ text: formatFinanceChange(current.returnRateBps, yearAgo?.returnRateBps, true), tone: financeChangeTone(current.returnRateBps, yearAgo?.returnRateBps, true) }} tone="red" icon="退" />
    </section>
    <section className="ar-panel" aria-label="利润结构">
      <div className="ar-panel-head">
        <div>
          <h3>利润结构桥（大毛利 → 小毛利 → 利润）</h3>
          <p>{bridgeMode === "formula" ? "保留 5 步损益勾稽公式并内置等比比例条；点击销售费用可直达下方金蝶销售费用明细" : "损益阶梯瀑布图按财报实际发货成本、费用及收支调整项逐级还原最终利润"}</p>
        </div>
        <div className="ar-pills" role="group" aria-label="利润结构展示视图">
          <button type="button" className={bridgeMode === "formula" ? "active" : ""} aria-pressed={bridgeMode === "formula"} onClick={() => setBridgeMode("formula")}>5步公式桥</button>
          <button type="button" className={bridgeMode === "waterfall" ? "active" : ""} aria-pressed={bridgeMode === "waterfall"} onClick={() => setBridgeMode("waterfall")}>损益阶梯瀑布图</button>
        </div>
      </div>
      {bridgeMode === "formula" ? (
        <>
        <div className="ar-fin-bridge">
          <div className="ar-fin-bridge-step">
            <span>大毛利</span>
            <strong>{formatCurrencyFromCents(current.grossProfitCents)}</strong>
            <small>大毛利率 {formatFinanceBps(current.grossMarginBps)}</small>
            <div className="ar-inline-bar" style={{ maxWidth: "100%" }}><i style={{ width: bridgeBarPct(current.grossProfitCents) }} /></div>
          </div>
          <i className="ar-fin-bridge-op">−</i>
          <div className="ar-fin-bridge-step interactive" role="button" tabIndex={0} onClick={() => jumpToExpenseFilter("all")} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); jumpToExpenseFilter("all"); } }}>
            <span>销售费用（点查金蝶明细）</span>
            <strong>{formatCurrencyFromCents(current.sellingExpenseCents)}</strong>
            <small>占净销售 {current.netSalesCents ? formatFinanceBps(Math.round(current.sellingExpenseCents / current.netSalesCents * 10_000)) : "—"}</small>
            <div className="ar-inline-bar" style={{ maxWidth: "100%" }}><i style={{ width: bridgeBarPct(current.sellingExpenseCents), background: "var(--color-warning)" }} /></div>
          </div>
          <i className="ar-fin-bridge-op">=</i>
          <div className="ar-fin-bridge-step">
            <span>小毛利</span>
            <strong>{formatCurrencyFromCents(current.smallProfitCents)}</strong>
            <small>小毛利率 {formatFinanceBps(current.smallMarginBps)}</small>
            <div className="ar-inline-bar" style={{ maxWidth: "100%" }}><i style={{ width: bridgeBarPct(current.smallProfitCents), background: "var(--chart-2)" }} /></div>
          </div>
          <i className="ar-fin-bridge-op">−</i>
          <div className="ar-fin-bridge-step">
            <span>其他费用</span>
            <strong>{formatCurrencyFromCents(current.otherExpenseCents)}</strong>
            <small>管理、财务及税费（汇总口径）</small>
            <div className="ar-inline-bar" style={{ maxWidth: "100%" }}><i style={{ width: bridgeBarPct(current.otherExpenseCents), background: "var(--color-danger)" }} /></div>
          </div>
          <i className="ar-fin-bridge-op">=</i>
          <div className={`ar-fin-bridge-step ${current.profitCents < 0 ? "loss" : "profit"}`}>
            <span>利润</span>
            <strong>{formatCurrencyFromCents(current.profitCents)}</strong>
            <small>利润率 {formatFinanceBps(current.profitMarginBps)}</small>
            <div className="ar-inline-bar" style={{ maxWidth: "100%" }}><i style={{ width: bridgeBarPct(current.profitCents), background: current.profitCents < 0 ? "var(--color-danger)" : "var(--color-success)" }} /></div>
          </div>
        </div>
        {Math.abs(bridgeGapBeforeProfit) >= 100 && (
          <p className="ar-ctx-meta" style={{ margin: "8px 0 0" }}>注：财报利润还包含营业外及其他收支调整 {formatCurrencyFromCents(bridgeGapBeforeProfit)}，切至「损益阶梯瀑布图」可查看完整勾稽。</p>
        )}
        </>
      ) : (
        <ProportionalWaterfallChart steps={waterfallSteps} formatAmount={formatCurrencyFromCents} ariaLabel="损益阶梯瀑布图" />
      )}
    </section>
    <section className="finance-overview-grid">
      <article className="panel finance-trend-panel"><div className="finance-panel-heading"><div><span className="eyebrow">MONTHLY TREND</span><h2>销售与利润趋势</h2><p>每个节点直接展示净销售额与利润，数值单位为万元。</p></div><span className="soft-tag">{data.timeline.length} 个月</span></div><FinanceTrendChart rows={data.timeline} /><div className="ar-ytd-ribbon"><div><span>本年累计净销售</span><strong>{formatCurrencyFromCents(data.yearToDate.netSalesCents)}</strong></div><div><span>本年累计利润</span><strong>{formatCurrencyFromCents(data.yearToDate.profitCents)}</strong></div><div><span>累计小毛利率</span><strong>{formatFinanceBps(data.yearToDate.smallMarginBps)}</strong></div></div></article>
      <article className="panel finance-anomaly-panel"><div className="finance-panel-heading"><div><span className="eyebrow">EXCEPTION WATCH</span><h2>{selectedPeriodName}异常雷达</h2><p>按利润、目标差距及费用环比阈值自动识别；费用类异常点击可定位至下方金蝶科目。</p></div><span className="soft-tag">{data.anomalies.length} 项</span></div><div className="finance-anomaly-list">{data.anomalies.map((item, index) => {
        const matchedExpense = matchAnomalyExpense(item.title, item.detail);
        return matchedExpense ? (
          <div className={`finance-anomaly ${item.level}`} key={`${item.title}-${index}`} role="button" tabIndex={0} style={{ cursor: "pointer" }} onClick={() => jumpToExpenseFilter("all", matchedExpense.name)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); jumpToExpenseFilter("all", matchedExpense.name); } }}>
            <i>{item.level === "critical" ? "!" : item.level === "warning" ? "△" : "i"}</i>
            <span><strong>{item.title}</strong><small>{item.detail} · 点击定位科目 ›</small></span>
          </div>
        ) : (
          <div className={`finance-anomaly ${item.level}`} key={`${item.title}-${index}`}>
            <i>{item.level === "critical" ? "!" : item.level === "warning" ? "△" : "i"}</i>
            <span><strong>{item.title}</strong><small>{item.detail}</small></span>
          </div>
        );
      })}</div></article>
    </section>
    </>}
    </StableReadContent>
    <section id="finance-expense-section" className="panel finance-expense-panel">
      <div className="finance-panel-heading"><div><span className="eyebrow">DYNAMIC EXPENSES</span><h2>金蝶销售费用同环比与异常点</h2><p>字段直接来自金蝶销售费用科目；同名科目已合并，推广费用按「销售费用_推广费用_」与顶部 KPI 同口径。</p></div><span className="soft-tag">{expenseSearch.trim() || expenseQuickFilter !== "all" ? `显示 ${expenseRows.length} / ${allExpenses.length} 项` : `共 ${expenseRows.length} 项`}</span></div>
      <div className="finance-expense-filter-bar" aria-label="费用明细筛选">
        <div className="ar-pills" role="group" aria-label="费用快速筛选">
          <button type="button" className={expenseQuickFilter === "all" ? "active" : ""} aria-pressed={expenseQuickFilter === "all"} onClick={() => setExpenseQuickFilter("all")}>全部 ({allExpenses.length})</button>
          <button type="button" className={expenseQuickFilter === "abnormal" ? "active" : ""} aria-pressed={expenseQuickFilter === "abnormal"} onClick={() => setExpenseQuickFilter("abnormal")}>波动异常 ({abnormalExpenseCount})</button>
          <button type="button" className={expenseQuickFilter === "promotion" ? "active" : ""} aria-pressed={expenseQuickFilter === "promotion"} onClick={() => setExpenseQuickFilter("promotion")}>推广费用 ({promotionExpenseCount})</button>
          <button type="button" className={expenseQuickFilter === "non_promotion" ? "active" : ""} aria-pressed={expenseQuickFilter === "non_promotion"} onClick={() => setExpenseQuickFilter("non_promotion")}>非推广科目 ({nonPromotionExpenseCount})</button>
        </div>
        <FinanceMultiFilterSelect label="月份" allLabel="全部月份" options={monthOptions} selected={activeMonthSelection} onChange={selectMonthsStrictly} />
        <button type="button" className="finance-filter-reset" onClick={resetMonthsStrictly}>重置月份</button>
      </div>
      <StableReadContent {...stableProps}>
      {data?.hasData && <div className="data-table-wrap finance-expense-scroll">
        <table className="data-table finance-expense-table" data-column-filter-scope={data.expensePagination?.truncated === false ? "full" : "none"}>
          <thead><tr>
            <th><div className="finance-expense-name-head"><FinanceSortButton label="费用科目" column="name" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /><label className="finance-expense-name-search"><span aria-hidden="true">⌕</span><input type="search" value={expenseSearch} onChange={(event) => setExpenseSearch(event.target.value)} placeholder="搜索费用名称" aria-label="搜索费用名称" /></label></div></th>
            <th><FinanceSortButton label={(data.selectedMonths?.length ?? 1) > 1 ? "所选期间金额" : "本月金额"} column="current" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="费用率" column="feeRateBps" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label={(data.selectedMonths?.length ?? 1) > 1 ? "上期金额" : "上月金额"} column="previous" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="环比" column="momRate" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="去年同期" column="yearAgo" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="同期费率" column="yearAgoFeeRateBps" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="同比" column="yoyRate" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
            <th><FinanceSortButton label="状态" column="abnormal" activeColumn={expenseSort.column} direction={expenseSort.direction} onSort={updateExpenseSort} /></th>
          </tr></thead>
          <tbody>{expenseRows.map((item) => <tr id={`fin-exp-${encodeURIComponent(item.name)}`} className={flashedExpense === item.name ? "ar-row-flash" : undefined} key={item.name}>
            <td><strong title={item.name}>{item.name.replace(/^销售费用_/, "").replaceAll("_", " / ")}</strong></td>
            <td>{formatCurrencyFromCents(item.current)}</td>
            <td><strong className="finance-fee-rate">{formatFinanceBps(item.feeRateBps)}</strong><div className="ar-inline-bar" style={{ maxWidth: 88 }}><i style={{ width: `${Math.max(2, Math.min(100, Math.max(0, item.feeRateBps ?? 0) / maxExpenseFeeBps * 100)).toFixed(1)}%`, background: item.abnormal ? "var(--color-warning)" : undefined }} /></div></td>
            <td>{item.previous === null ? "—" : formatCurrencyFromCents(item.previous)}</td>
            <td className={item.momRate === null ? "muted-text" : item.momRate > 0 ? "orange-text" : "green-text"}>{item.momRate === null ? "—" : `${item.momRate >= 0 ? "+" : ""}${(item.momRate * 100).toFixed(1)}%`}</td>
            <td>{item.yearAgo === null ? "—" : formatCurrencyFromCents(item.yearAgo)}</td>
            <td><strong className="finance-fee-rate">{item.yearAgoFeeRateBps === null ? "—" : formatFinanceBps(item.yearAgoFeeRateBps)}</strong></td>
            <td className={item.yoyRate === null ? "muted-text" : item.yoyRate > 0 ? "orange-text" : "green-text"}>{item.yoyRate === null ? "—" : `${item.yoyRate >= 0 ? "+" : ""}${(item.yoyRate * 100).toFixed(1)}%`}</td>
            <td><span className={`status ${item.abnormal ? "status-warning" : "status-success"}`}><Dot tone={item.abnormal ? "orange" : "green"} />{item.abnormal ? "波动异常" : "正常"}</span></td>
          </tr>)}</tbody>
        </table>
      </div>}
      </StableReadContent>
    </section>

  </div>;
}

type FinanceTargetFormState = {
  id: string;
  expectedVersion: number | null;
  periodType: "month" | "year" | "project";
  periodKey: string;
  shopKey: string;
  platform: string;
  shopName: string;
  category: string;
  manager: string;
  salesTarget: string;
  profitTarget: string;
  grossMargin: string;
  smallMargin: string;
  inventoryCleanupTarget: string;
  promotionFeeRatio: string;
  stagnantInventoryTarget: string;
};

const COMPANY_SCOPE = "company";
const currentShanghaiMonth = () => new Date(Date.now() + 8 * 60 * 60 * 1000).toISOString().slice(0, 7);
const emptyFinanceTargetForm = (): FinanceTargetFormState => ({
  id: "",
  expectedVersion: null,
  periodType: "year",
  periodKey: currentShanghaiMonth().slice(0, 4),
  shopKey: "",
  platform: "",
  shopName: "",
  category: "",
  manager: "",
  salesTarget: "",
  profitTarget: "",
  grossMargin: "",
  smallMargin: "",
  inventoryCleanupTarget: "",
  promotionFeeRatio: "",
  stagnantInventoryTarget: "",
});

export function FinanceTargetSettingsView({ canManageTargets }: { canManageTargets: boolean }) {
  const [storedItems, setItems] = useState<FinanceTarget[]>([]);
  const [itemsKey, setItemsKey] = useState("");
  const [options, setOptions] = useState<FinanceTargetOptions>({ shops: [], categories: [], projects: ["8系列"] });
  const [form, setForm] = useState<FinanceTargetFormState>(emptyFinanceTargetForm);
  const [targetPage, setTargetPage] = useState(1);
  const [targetYear, setTargetYear] = useState(() => currentShanghaiMonth().slice(0, 4));
  const [ledgerMonth, setLedgerMonth] = useState("");
  const ledgerPeriodKey = ledgerMonth || targetYear;
  const [annualRefresh, setAnnualRefresh] = useState(0);
  const [storedPagination, setTargetPagination] = useState({ page: 1, pageSize: 100, total: 0, returned: 0, truncated: false });
  const [loading, setLoading] = useState(true);
  const [targetLoadError, setTargetLoadError] = useState("");
  const [storedTargetsLoaded, setTargetsLoaded] = useState(false);
  const listKey = `${ledgerPeriodKey}:${targetPage}`;
  const targetsLoaded = storedTargetsLoaded && itemsKey === listKey;
  const items = targetsLoaded ? storedItems : [];
  const targetPagination = targetsLoaded ? storedPagination : { page: targetPage, pageSize: 100, total: 0, returned: 0, truncated: false };
  const [optionsLoading, setOptionsLoading] = useState(false);
  const [optionsError, setOptionsError] = useState("");
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const [deletingTargetId, setDeletingTargetId] = useState<string | null>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [visibleTargetColumns, setVisibleTargetColumns] = useState<TargetColumnKey[]>([]);
  const [stickyExtendedFields, setStickyExtendedFields] = useState<{ smallMargin: boolean; inventoryCleanup: boolean; stagnantInventory: boolean }>({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
  const [sessionAudits, setSessionAudits] = useState<Array<{ id: string; time: string; action: string; tone: "danger" | "brand"; scope: string; reason: string }>>([]);
  const [message, setMessage] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const auditSeqRef = useRef(0);
  const targetRequestGenerationRef = useRef(0);
  const targetRequestControllerRef = useRef<AbortController | null>(null);
  const optionsRequestGenerationRef = useRef(0);
  const optionsRequestControllerRef = useRef<AbortController | null>(null);
  const optionsLoadedRef = useRef(false);
  const annualTargetFileRef = useRef<HTMLInputElement | null>(null);

  const loadTargets = useCallback(async () => {
    targetRequestControllerRef.current?.abort();
    const controller = new AbortController();
    targetRequestControllerRef.current = controller;
    const generation = ++targetRequestGenerationRef.current;
    setLoading(true);
    setTargetLoadError("");
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || generation !== targetRequestGenerationRef.current) return;
      setTargetLoadError("目标列表读取超时，请重试。"); setLoading(false); controller.abort();
    }, 30_000);
    controller.signal.addEventListener("abort", () => window.clearTimeout(timeout), { once: true });
    try {
      const response = await fetch(`/api/finance/targets?view=items&page=${targetPage}&pageSize=100&periodType=${ledgerMonth ? "month" : "year"}&periodKey=${ledgerPeriodKey}`, { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as { items?: FinanceTarget[]; pagination?: { page: number; pageSize: number; total: number; returned: number; truncated: boolean }; error?: string } | null;
      if (!response.ok || !validTargetList(payload, ledgerPeriodKey, targetPage) || !payload?.items || !payload.pagination) throw new Error(payload?.error || "目标进度情况响应不完整");
      if (controller.signal.aborted || generation !== targetRequestGenerationRef.current) return;
      setItems(payload.items);
      setItemsKey(listKey);
      setTargetPagination(payload.pagination);
      setTargetsLoaded(true);
    } catch (error) {
      if (controller.signal.aborted || generation !== targetRequestGenerationRef.current) return;
      setTargetLoadError(error instanceof Error ? error.message : "目标进度情况读取失败");
    } finally {
      window.clearTimeout(timeout);
      if (!controller.signal.aborted && generation === targetRequestGenerationRef.current) {
        setLoading(false);
        if (targetRequestControllerRef.current === controller) targetRequestControllerRef.current = null;
      }
    }
  }, [targetPage, ledgerMonth, ledgerPeriodKey, listKey]);

  const loadOptions = useCallback(async () => {
    if (!canManageTargets) return;
    optionsRequestControllerRef.current?.abort();
    const controller = new AbortController();
    optionsRequestControllerRef.current = controller;
    const generation = ++optionsRequestGenerationRef.current;
    setOptionsLoading(true);
    setOptionsError("");
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || generation !== optionsRequestGenerationRef.current) return;
      setOptionsError("管理选项读取超时，请重试。"); setOptionsLoading(false); controller.abort();
    }, 30_000);
    controller.signal.addEventListener("abort", () => window.clearTimeout(timeout), { once: true });
    try {
      const response = await fetch("/api/finance/targets?view=options", { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as { options?: FinanceTargetOptions; error?: string } | null;
      if (!response.ok || !payload?.options || !validTargetOptions(payload.options)) {
        throw new Error(payload?.error || "目标管理选项读取失败");
      }
      if (controller.signal.aborted || generation !== optionsRequestGenerationRef.current) return;
      setOptions(payload.options);
      optionsLoadedRef.current = true;
    } catch (error) {
      if (controller.signal.aborted || generation !== optionsRequestGenerationRef.current) return;
      setOptionsError(error instanceof Error ? error.message : "目标管理选项读取失败");
    } finally {
      window.clearTimeout(timeout);
      if (!controller.signal.aborted && generation === optionsRequestGenerationRef.current) {
        setOptionsLoading(false);
        if (optionsRequestControllerRef.current === controller) optionsRequestControllerRef.current = null;
      }
    }
  }, [canManageTargets]);

  useEffect(() => { void loadTargets(); return () => targetRequestControllerRef.current?.abort(); }, [loadTargets]);
  useEffect(() => {
    if (!canManageTargets) {
      optionsRequestControllerRef.current?.abort();
      optionsLoadedRef.current = false;
      setOptionsLoading(false);
      setOptionsError("");
      return;
    }
    if (optionsLoadedRef.current) return;
    void loadOptions();
    return () => optionsRequestControllerRef.current?.abort();
  }, [canManageTargets, loadOptions]);
  const showLedgerPeriod = (month: string) => { setTargetPage(1); setLedgerMonth(month); };
  const defaultMonthKey = () => targetYear === currentShanghaiMonth().slice(0, 4) ? currentShanghaiMonth() : `${targetYear}-01`;
  const patchForm = (patch: Partial<FinanceTargetFormState>) => setForm((current) => ({ ...current, ...patch }));
  const toCents = (value: string) => Number.isFinite(Number(value)) ? Math.max(0, Math.round(Number(value) * 100)) : 0;
  const toBps = (value: string) => Number.isFinite(Number(value)) ? Math.max(0, Math.round(Number(value) * 100)) : 0;
  const saveTarget = async () => {
    if (!canManageTargets || saving || importing || deletingTargetId !== null) return;
    if (batchBusy) return;
    setSaving(true);
    setMessage(null);
    try {
      const response = await fetch("/api/finance/targets", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          id: form.id || undefined,
          expectedVersion: form.id ? form.expectedVersion : undefined,
          periodType: form.periodType,
          periodKey: form.periodKey,
          platform: form.platform,
          shopName: form.shopName,
          category: form.category,
          manager: form.manager,
          salesTargetCents: toCents(form.salesTarget),
          profitTargetCents: toCents(form.profitTarget),
          grossMarginBps: toBps(form.grossMargin),
          smallMarginBps: toBps(form.smallMargin),
          inventoryCleanupTargetCents: toCents(form.inventoryCleanupTarget),
          promotionFeeRatioBps: toBps(form.promotionFeeRatio),
          stagnantInventoryTargetCents: toCents(form.stagnantInventoryTarget),
        }),
      });
      const payload = await response.json().catch(() => null) as { item?: FinanceTarget; error?: string } | null;
      if (!response.ok || !payload?.item) {
        if (response.status === 409 || response.status === 404) {
          await loadTargets();
          setAnnualRefresh((value) => value + 1);
          if (response.status === 404) throw new Error(payload?.error || "经营目标不存在或已被删除，列表已刷新。");
          if (!form.id) throw new Error(payload?.error || "同周期、同范围的目标已存在，请在台账中编辑。");
          throw new Error("目标已被其他人更新，列表已刷新；请重新进入编辑后再保存。");
        }
        throw new Error(payload?.error || "目标保存失败");
      }
      const savedYear = form.periodType === "year" ? form.periodKey : targetYear;
      const yearChanged = form.periodType === "year" && form.periodKey !== targetYear;
      setMessage({
        tone: "success",
        text: form.periodType === "month"
          ? `${form.periodKey} 月度目标已保存。`
          : yearChanged
            ? `${savedYear} 全年目标已保存，已自动切换至 ${savedYear} 年查看。`
            : "全年目标已保存，年累计进度已同步更新。",
      });
      setAnnualRefresh((value) => value + 1);
      setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
      setForm({ ...emptyFinanceTargetForm(), periodKey: savedYear });
      setEditorOpen(false);
      if (yearChanged) {
        setLedgerMonth("");
        setItems([]);
        setTargetsLoaded(false);
        setTargetPagination({ page: 1, pageSize: 100, total: 0, returned: 0, truncated: false });
        setTargetYear(savedYear);
        setTargetPage(1);
      } else {
        const savedMonth = form.periodType === "month" ? form.periodKey : "";
        if (savedMonth === ledgerMonth) await loadTargets();
        else showLedgerPeriod(savedMonth);
      }
    } catch (error) {
      setMessage({ tone: "error", text: error instanceof Error ? error.message : "目标保存失败" });
    } finally {
      setSaving(false);
    }
  };
  const editTarget = (item: FinanceTarget) => {
    if (!canManageTargets || saving || importing || deletingTargetId !== null) return;
    if (batchBusy) return;
    setStickyExtendedFields({
      smallMargin: item.smallMarginBps > 0,
      inventoryCleanup: item.inventoryCleanupTargetCents > 0,
      stagnantInventory: item.stagnantInventoryTargetCents > 0,
    });
    setForm({
      id: item.id,
      expectedVersion: item.version,
      periodType: item.periodType,
      periodKey: item.periodKey,
      shopKey: item.platform && item.shopName ? JSON.stringify([item.platform, item.shopName]) : item.periodType !== "project" && !item.platform && !item.shopName ? COMPANY_SCOPE : "",
      platform: item.platform,
      shopName: item.shopName,
      category: item.category,
      manager: item.manager,
      salesTarget: item.salesTargetCents ? String(item.salesTargetCents / 100) : "",
      profitTarget: item.profitTargetCents ? String(item.profitTargetCents / 100) : "",
      grossMargin: item.grossMarginBps ? String(item.grossMarginBps / 100) : "",
      smallMargin: item.smallMarginBps ? String(item.smallMarginBps / 100) : "",
      inventoryCleanupTarget: item.inventoryCleanupTargetCents ? String(item.inventoryCleanupTargetCents / 100) : "",
      promotionFeeRatio: item.promotionFeeRatioBps ? String(item.promotionFeeRatioBps / 100) : "",
      stagnantInventoryTarget: item.stagnantInventoryTargetCents ? String(item.stagnantInventoryTargetCents / 100) : "",
    });
    setEditorOpen(true);
  };
  const removeTarget = async (item: FinanceTarget) => {
    if (!canManageTargets || saving || importing || deletingTargetId !== null) return;
    if (batchBusy) return;
    const confirmed = window.confirm(`确认删除“${item.periodKey}”经营目标？此操作不可撤销。`);
    if (!confirmed) return;
    const providedReason = window.prompt("请输入删除原因（1—200 个字符）：", "");
    const reasonResult = validateFinanceTargetDeletionReason(providedReason);
    if (reasonResult.status === "cancelled") return;
    if (reasonResult.status === "invalid") {
      setMessage({ tone: "error", text: "删除原因必填，且长度必须为 1—200 个字符。" });
      return;
    }

    const query = new URLSearchParams({
      id: item.id,
      expectedVersion: String(item.version),
      reason: reasonResult.reason,
    });
    setDeletingTargetId(item.id);
    setMessage(null);
    try {
      const response = await fetch(`/api/finance/targets?${query.toString()}`, { method: "DELETE" });
      const payload = await response.json().catch(() => null) as { error?: string } | null;
      if (!response.ok) {
        if (response.status === 409 || response.status === 404) {
          await loadTargets();
          setAnnualRefresh((value) => value + 1);
          setMessage({ tone: "error", text: response.status === 404 ? "目标不存在或已被删除，列表已刷新。" : "目标已被其他人更新，列表已刷新；请核对最新内容后重试。" });
          return;
        }
        setMessage({ tone: "error", text: payload?.error || "目标删除失败" });
        return;
      }
      setMessage({ tone: "success", text: "目标已删除。" });
      if (form.id === item.id) {
        setForm({ ...emptyFinanceTargetForm(), periodKey: targetYear });
        setEditorOpen(false);
      }
      setAnnualRefresh((value) => value + 1);
      if (items.length === 1 && targetPage > 1) setTargetPage((value) => value - 1);
      else await loadTargets();
    } catch (error) {
      setMessage({ tone: "error", text: error instanceof Error ? error.message : "目标删除失败" });
    } finally {
      setDeletingTargetId(null);
    }
  };

  const importAnnualTargets = async (file: File) => {
    if (!canManageTargets || importing || saving || deletingTargetId !== null) return;
    if (batchBusy) return;
    if (!/\.xlsx$/i.test(file.name)) {
      setMessage({ tone: "error", text: "年度目标仅支持 .xlsx 文件。" });
      return;
    }
    if (file.size <= 0 || file.size > 2 * 1024 * 1024) {
      setMessage({ tone: "error", text: "年度目标文件必须大于 0 且不超过 2MB。" });
      return;
    }
    setImporting(true);
    setMessage(null);
    try {
      const body = new FormData();
      body.set("year", targetYear);
      body.set("file", file);
      const response = await fetch("/api/finance/targets/import", { method: "POST", body });
      const payload = await response.json().catch(() => null) as {
        importedCount?: number; createdCount?: number; updatedCount?: number; skippedCount?: number; error?: string;
      } | null;
      if (!response.ok || !Number.isSafeInteger(payload?.importedCount)) {
        throw new Error(payload?.error || "年度目标导入失败");
      }
      setMessage({
        tone: "success",
        text: `${targetYear} 年目标已导入 ${payload?.importedCount ?? 0} 家店铺（新增 ${payload?.createdCount ?? 0}、更新 ${payload?.updatedCount ?? 0}、空白或汇总行跳过 ${payload?.skippedCount ?? 0}）。未出现在文件中的原目标保持不变。`,
      });
      setAnnualRefresh((value) => value + 1);
      if (targetPage !== 1) setTargetPage(1);
      else await loadTargets();
    } catch (error) {
      setMessage({ tone: "error", text: error instanceof Error ? error.message : "年度目标导入失败" });
    } finally {
      setImporting(false);
    }
  };

  const exportAnnualTargets = async () => {
    if (exporting || saving || importing || batchBusy || deletingTargetId !== null) return;
    setExporting(true);
    setMessage(null);
    try {
      const response = await fetch(`/api/finance/targets/export?year=${targetYear}`, { cache: "no-store" });
      if (!response.ok) {
        const payload = await response.json().catch(() => null) as { error?: string } | null;
        throw new Error(payload?.error || "年度目标导出失败");
      }
      const blob = await response.blob();
      const disposition = response.headers.get("content-disposition") ?? "";
      const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
      const fileName = match ? decodeURIComponent(match[1]) : `${targetYear}年度目标导出.xlsx`;
      const url = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = fileName;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
      } finally {
        URL.revokeObjectURL(url);
      }
      setMessage({ tone: "success", text: `${targetYear} 年度目标已导出。` });
    } catch (error) {
      setMessage({ tone: "error", text: error instanceof Error ? error.message : "年度目标导出失败" });
    } finally {
      setExporting(false);
    }
  };

  const appendSessionAudit = (action: string, tone: "danger" | "brand", scope: string, reason: string) => {
    const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    const seq = ++auditSeqRef.current;
    setSessionAudits((prev) => [{ id: `AUD-${seq}`, time, action, tone, scope, reason }, ...prev].slice(0, 50));
  };

  const batchDeleteTargets = async (request: BatchDeleteTargetsRequest): Promise<BatchMutationResult> => {
    if (!canManageTargets || saving || importing || batchBusy || deletingTargetId !== null) {
      return { ok: false, error: "当前存在其他进行中的操作，请稍后再试。" };
    }
    setBatchBusy(true);
    setMessage(null);
    try {
      const payload = request.scope === "ids"
        ? { action: "delete_targets", scope: "ids", targets: request.targets, reason: request.reason }
        : request.scope === "platform"
          ? { action: "delete_targets", scope: "platform", periodType: request.periodType, periodKey: request.periodKey, platform: request.platform, expectedRevision: request.expectedRevision, reason: request.reason }
          : { action: "delete_targets", scope: "all_period", periodType: request.periodType, periodKey: request.periodKey, confirmPhrase: request.confirmPhrase, expectedRevision: request.expectedRevision, reason: request.reason };
      const response = await fetch("/api/finance/targets/batch", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch(() => null) as { deletedCount?: number; error?: string } | null;
      if (!response.ok || !Number.isSafeInteger(result?.deletedCount)) {
        if (response.status === 409 || response.status === 404) {
          await loadTargets();
          setAnnualRefresh((value) => value + 1);
          const conflictMsg = result?.error || "部分目标已被其他人修改或删除，列表已刷新；请重试。";
          setMessage({ tone: "error", text: conflictMsg });
          return { ok: false, error: conflictMsg };
        }
        throw new Error(result?.error || "批量删除目标失败");
      }
      const deletedCount = result?.deletedCount ?? 0;
      appendSessionAudit("批量删除目标", "danger", `${request.label}（${deletedCount} 条）`, request.reason);
      setMessage({ tone: "success", text: deletedCount > 0 ? `已删除 ${deletedCount} 条经营目标并写入删除审计。` : "所选范围内当前没有已设目标。" });
      setAnnualRefresh((value) => value + 1);
      await loadTargets();
      return { ok: true };
    } catch (error) {
      const msg = error instanceof Error ? error.message : "批量删除目标失败";
      setMessage({ tone: "error", text: msg });
      return { ok: false, error: msg };
    } finally {
      setBatchBusy(false);
    }
  };

  const batchUpdateManager = async (request: BatchUpdateManagerRequest): Promise<BatchMutationResult> => {
    if (!canManageTargets || saving || importing || batchBusy || deletingTargetId !== null) {
      return { ok: false, error: "当前存在其他进行中的操作，请稍后再试。" };
    }
    setBatchBusy(true);
    setMessage(null);
    try {
      const payload = request.scope === "ids"
        ? { action: "update_manager", scope: "ids", targets: request.targets, manager: request.manager }
        : { action: "update_manager", scope: "by_manager", periodType: request.periodType, periodKey: request.periodKey, fromManager: request.fromManager, toManager: request.toManager, expectedRevision: request.expectedRevision };
      const response = await fetch("/api/finance/targets/batch", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch(() => null) as { updatedCount?: number; error?: string } | null;
      if (!response.ok || !Number.isSafeInteger(result?.updatedCount)) {
        if (response.status === 409 || response.status === 404) {
          await loadTargets();
          setAnnualRefresh((value) => value + 1);
          const conflictMsg = result?.error || "部分目标已被其他人修改或删除，列表已刷新；请重试。";
          setMessage({ tone: "error", text: conflictMsg });
          return { ok: false, error: conflictMsg };
        }
        throw new Error(result?.error || "批量更新负责人失败");
      }
      const updatedCount = result?.updatedCount ?? 0;
      appendSessionAudit("负责人变更", "brand", `${request.label}（${updatedCount} 条）`, "目标进度情况页批量更新负责人");
      setMessage({ tone: "success", text: `已更新 ${updatedCount} 条目标的负责人信息。` });
      setAnnualRefresh((value) => value + 1);
      await loadTargets();
      return { ok: true };
    } catch (error) {
      const msg = error instanceof Error ? error.message : "批量更新负责人失败";
      setMessage({ tone: "error", text: msg });
      return { ok: false, error: msg };
    } finally {
      setBatchBusy(false);
    }
  };

  const anyBusy = saving || importing || batchBusy || deletingTargetId !== null;
  const showSmallMarginField = visibleTargetColumns.includes("smallMargin") || stickyExtendedFields.smallMargin || Boolean(form.smallMargin);
  const showCleanupField = visibleTargetColumns.includes("inventoryCleanup") || stickyExtendedFields.inventoryCleanup || Boolean(form.inventoryCleanupTarget);
  const showStagnantField = visibleTargetColumns.includes("stagnantInventory") || stickyExtendedFields.stagnantInventory || Boolean(form.stagnantInventoryTarget);

  const formatYuanToWanHint = (value: string) => {
    const num = Number(value);
    if (!value.trim() || !Number.isFinite(num) || num <= 0) return "";
    return `≈ ${(num / 10_000).toFixed(2)} 万元`;
  };

  const shopSelectOptions = useMemo(() => {
    const base = options.shops.map((item) => ({ value: item.key, label: `${item.platform} · ${item.name}` }));
    if (form.shopKey && form.platform && form.shopName && !base.some((opt) => opt.value === form.shopKey)) {
      return [{ value: form.shopKey, label: `${form.platform} · ${form.shopName}` }, ...base];
    }
    return base;
  }, [options.shops, form.shopKey, form.platform, form.shopName]);

  const handleTargetYearChange = (nextYear: string) => {
    if (anyBusy || nextYear === targetYear) return;
    setLedgerMonth("");
    setItems([]);
    setTargetsLoaded(false);
    setTargetPagination({ page: 1, pageSize: 100, total: 0, returned: 0, truncated: false });
    setTargetYear(nextYear);
    setTargetPage(1);
    setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
    setForm({ ...emptyFinanceTargetForm(), periodKey: nextYear });
    setEditorOpen(false);
  };

  const quickYears = useMemo(() => {
    const base = ["2025", "2026", "2027", "2028"];
    if (!base.includes(targetYear)) return [...base, targetYear].sort();
    return base;
  }, [targetYear]);

  const selectableYears = useMemo(() => {
    const set = new Set<string>(Array.from({ length: 16 }, (_, idx) => String(2020 + idx)));
    set.add(targetYear);
    return Array.from(set).sort();
  }, [targetYear]);

  return <div className="finance-target-page">
    <section className="ar-ctx-bar" aria-label="年度目标进度控制条">
      <div className="ar-ctx-left">
        <span className="ar-live-dot" aria-hidden="true" />
        <h2 className="ar-ctx-title">目标进度情况</h2>
        <div className="ar-year-switcher" role="group" aria-label="快速切换目标年份">
          <div className="ar-pills">
            {quickYears.map((y) => (
              <button
                key={y}
                type="button"
                className={targetYear === y ? "active" : ""}
                disabled={anyBusy}
                onClick={() => handleTargetYearChange(y)}
              >
                {y} 年
              </button>
            ))}
          </div>
          <select
            aria-label="目标年份"
            className="ar-year-select"
            value={targetYear}
            disabled={anyBusy}
            onChange={(event) => handleTargetYearChange(event.target.value)}
          >
            {selectableYears.map((year) => <option key={year} value={year}>{year} 年</option>)}
          </select>
        </div>
        <span className="ar-ctx-meta">点击任意店铺可查看 1—12 月销售与利润趋势</span>
      </div>
      <div className="ar-ctx-right">
        <a className="secondary-button" href="/api/finance/targets/import" download>下载导入模板</a>
        <button type="button" className="secondary-button" disabled={anyBusy || exporting} onClick={() => void exportAnnualTargets()}>{exporting ? "导出中…" : "导出年度目标"}</button>
        {canManageTargets && <><input ref={annualTargetFileRef} className="file-input-hidden" type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" onChange={(event) => { const file = event.currentTarget.files?.[0]; event.currentTarget.value = ""; if (file) void importAnnualTargets(file); }} /><button type="button" className="secondary-button" disabled={anyBusy} onClick={() => annualTargetFileRef.current?.click()}>{importing ? "导入中…" : "导入年度目标"}</button><button type="button" className="primary-button" disabled={anyBusy} onClick={() => { setMessage(null); setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false }); setForm({ ...emptyFinanceTargetForm(), periodKey: targetYear }); setEditorOpen(true); }}>+ 新增目标</button></>}
      </div>
    </section>
    {message && !editorOpen && <div className={`inline-feedback ${message.tone}`}><strong>{message.tone === "success" ? "操作成功" : "操作失败"}</strong><span>{message.text}</span></div>}
    {!canManageTargets && <div className="inline-feedback warning" role="status"><strong>当前为只读模式</strong><span>仅管理员可新增、编辑或删除经营目标；你仍可查看全部目标并使用分页。</span></div>}
    {canManageTargets && optionsLoading && <div className="inline-feedback" role="status"><strong>管理选项加载中</strong><span>目标列表已独立读取；正在后台加载店铺和品类选项…</span></div>}
    {canManageTargets && optionsError && <div className="inline-feedback error" role="alert"><strong>管理选项加载失败</strong><span>{optionsError}</span><button type="button" className="row-action" onClick={() => void loadOptions()}>重试加载</button></div>}
    {options.pagination?.shops.truncated && <div className="inline-feedback warning" role="status"><strong>店铺选项已设上限</strong><span>当前展示 {options.pagination.shops.returned} / {options.pagination.shops.total} 个平台店铺，请先在财报数据中核对目标店铺或缩小历史数据范围。</span></div>}
    <FinanceAnnualProgressView
      key={targetYear}
      year={targetYear}
      refreshKey={annualRefresh}
      canManageTargets={canManageTargets}
      busy={anyBusy}
      onYearChange={handleTargetYearChange}
      onEdit={(row) => {
        if (anyBusy) return;
        setMessage(null);
        if (row.target) editTarget(row.target);
        else {
          setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
          setForm({ ...emptyFinanceTargetForm(), periodKey: targetYear, shopKey: row.key, platform: row.platform, shopName: row.shopName });
          setEditorOpen(true);
        }
      }}
      onEditCompanyTarget={(companyTarget, defaults) => {
        if (anyBusy) return;
        setMessage(null);
        if (companyTarget) {
          editTarget(companyTarget);
          return;
        }
        setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
        setForm({
          ...emptyFinanceTargetForm(),
          periodType: "year",
          periodKey: targetYear,
          shopKey: COMPANY_SCOPE,
          platform: "",
          shopName: "",
          salesTarget: defaults.salesTargetCents > 0 ? String(defaults.salesTargetCents / 100) : "",
          profitTarget: defaults.profitTargetCents > 0 ? String(defaults.profitTargetCents / 100) : "",
          grossMargin: defaults.grossMarginBps > 0 ? String(defaults.grossMarginBps / 100) : "",
          promotionFeeRatio: defaults.promotionFeeRatioBps > 0 ? String(defaults.promotionFeeRatioBps / 100) : "",
        });
        setEditorOpen(true);
      }}
      onDeleteCompanyTarget={(companyTarget) => { void removeTarget(companyTarget); }}
      onCreateForPlatform={(platform) => {
        if (anyBusy) return;
        setMessage(null);
        setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false });
        setForm({ ...emptyFinanceTargetForm(), periodKey: targetYear, platform });
        setEditorOpen(true);
      }}
      onDelete={(row) => { if (!row.target) return; void removeTarget(row.target); }}
      onBatchDeleteTargets={batchDeleteTargets}
      onBatchUpdateManager={batchUpdateManager}
      onVisibleColumnsChange={setVisibleTargetColumns}
    />
    <AnalyticsSlideDrawer
      open={editorOpen}
      narrow
      title={form.id ? "编辑目标" : "新增目标"}
      subtitle="金额输入单位为「元」，右侧自动换算为万元；每项均可点击「清空」单字段清零。"
      onClose={() => { if (!anyBusy) setEditorOpen(false); }}
    >
      {message && <div className={`inline-feedback ${message.tone}`} role={message.tone === "error" ? "alert" : "status"} style={{ marginBottom: 12 }}><strong>{message.tone === "success" ? "操作成功" : "保存失败"}</strong><span>{message.text}</span></div>}
      {canManageTargets ? <section className="panel finance-target-form-panel">
        <div id="annual-target-editor" className="finance-panel-heading"><div><span className="eyebrow">{form.id ? "EDIT TARGET" : "NEW TARGET"}</span><h2>{form.id ? "编辑目标" : "新增目标"}</h2><p>金额单位为元；同周期、同平台、同店铺只设置一组目标。{TARGET_BASIS_NOTE}</p></div>{form.id && <button type="button" className="secondary-button" disabled={anyBusy} onClick={() => { setMessage(null); setStickyExtendedFields({ smallMargin: false, inventoryCleanup: false, stagnantInventory: false }); setForm({ ...emptyFinanceTargetForm(), periodKey: targetYear }); }}>重置为新增</button>}</div>
        <div className="finance-target-form-grid" style={{ gridTemplateColumns: "1fr" }}>
          <label><span>目标周期</span><select aria-label="目标周期类型" value={form.periodType} disabled={saving || Boolean(form.id)} onChange={(event) => patchForm(event.target.value === "month" ? { periodType: "month", periodKey: defaultMonthKey() } : { periodType: "year", periodKey: targetYear })}><option value="year">年度目标</option><option value="month">月度目标（销售日报使用）</option></select></label>
          {form.periodType === "month"
            ? <label><span>目标月份</span><select aria-label="目标月份" value={form.periodKey} disabled={saving || Boolean(form.id)} onChange={(event) => patchForm({ periodKey: event.target.value })}>{Array.from({ length: 12 }, (_, index) => `${targetYear}-${String(index + 1).padStart(2, "0")}`).map((month) => <option key={month} value={month}>{month}</option>)}</select></label>
            : !form.id && form.periodType === "year"
              ? <label><span>目标年份</span><select aria-label="编辑目标年份" value={form.periodKey} disabled={saving} onChange={(event) => patchForm({ periodKey: event.target.value })}>{selectableYears.map((y) => <option key={y} value={y}>{y} 年</option>)}</select></label>
              : <label><span>{form.periodType === "project" ? "项目名称" : "目标年份"}</span><input type="text" value={form.periodKey} readOnly /></label>}
          <label><span>平台 · 店铺</span><SearchableSelect value={form.shopKey} onChange={(value) => { if (value === COMPANY_SCOPE) { patchForm({ shopKey: value, platform: "", shopName: "", category: "" }); return; } const selected = options.shops.find((item) => item.key === value); patchForm({ shopKey: value, platform: selected?.platform ?? form.platform, shopName: selected?.name ?? form.shopName }); }} ariaLabel="经营目标平台与店铺" searchPlaceholder="搜索平台或店铺" options={[{ value: COMPANY_SCOPE, label: "公司整体 · 全项目整盘目标" }, ...shopSelectOptions]} /></label>
          <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>店长 / 负责人{form.manager && <button type="button" className="ar-field-clear" onClick={() => patchForm({ manager: "" })}>清空</button>}</span><input value={form.manager} onChange={(event) => patchForm({ manager: event.target.value })} placeholder="输入姓名" /></label>
          <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>{form.periodType === "month" ? "月度" : "全年"}销售目标（元） {formatYuanToWanHint(form.salesTarget) && <b className="ar-wan-hint">{formatYuanToWanHint(form.salesTarget)}</b>}{form.salesTarget && <button type="button" className="ar-field-clear" onClick={() => patchForm({ salesTarget: "" })}>清空</button>}</span><input type="number" min="0" step="0.01" value={form.salesTarget} onChange={(event) => patchForm({ salesTarget: event.target.value })} /></label>
          <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>{form.periodType === "month" ? "月度" : "全年"}利润目标（元） {formatYuanToWanHint(form.profitTarget) && <b className="ar-wan-hint">{formatYuanToWanHint(form.profitTarget)}</b>}{form.profitTarget && <button type="button" className="ar-field-clear" onClick={() => patchForm({ profitTarget: "" })}>清空</button>}</span><input type="number" min="0" step="0.01" value={form.profitTarget} onChange={(event) => patchForm({ profitTarget: event.target.value })} /></label>
          <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>大毛利率目标（%）{form.grossMargin && <button type="button" className="ar-field-clear" onClick={() => patchForm({ grossMargin: "" })}>清空</button>}</span><input type="number" min="0" max="100" step="0.01" value={form.grossMargin} onChange={(event) => patchForm({ grossMargin: event.target.value })} /></label>
          <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>推广费目标（%）{form.promotionFeeRatio && <button type="button" className="ar-field-clear" onClick={() => patchForm({ promotionFeeRatio: "" })}>清空</button>}</span><input type="number" min="0" max="100" step="0.01" value={form.promotionFeeRatio} onChange={(event) => patchForm({ promotionFeeRatio: event.target.value })} /></label>
          {showSmallMarginField && <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>小毛利率目标（%）{form.smallMargin && <button type="button" className="ar-field-clear" onClick={() => patchForm({ smallMargin: "" })}>清空</button>}</span><input type="number" min="0" max="100" step="0.01" value={form.smallMargin} onChange={(event) => patchForm({ smallMargin: event.target.value })} /></label>}
          {showCleanupField && <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>库存清理目标（元） {formatYuanToWanHint(form.inventoryCleanupTarget) && <b className="ar-wan-hint">{formatYuanToWanHint(form.inventoryCleanupTarget)}</b>}{form.inventoryCleanupTarget && <button type="button" className="ar-field-clear" onClick={() => patchForm({ inventoryCleanupTarget: "" })}>清空</button>}</span><input type="number" min="0" step="0.01" value={form.inventoryCleanupTarget} onChange={(event) => patchForm({ inventoryCleanupTarget: event.target.value })} /></label>}
          {showStagnantField && <label><span style={{ display: "flex", alignItems: "center", gap: 6 }}>呆滞库存目标（元） {formatYuanToWanHint(form.stagnantInventoryTarget) && <b className="ar-wan-hint">{formatYuanToWanHint(form.stagnantInventoryTarget)}</b>}{form.stagnantInventoryTarget && <button type="button" className="ar-field-clear" onClick={() => patchForm({ stagnantInventoryTarget: "" })}>清空</button>}</span><input type="number" min="0" step="0.01" value={form.stagnantInventoryTarget} onChange={(event) => patchForm({ stagnantInventoryTarget: event.target.value })} /></label>}
        </div>
        <datalist id="finance-category-options">{options.categories.map((item) => <option key={item} value={item} />)}</datalist><datalist id="finance-project-options">{options.projects.map((item) => <option key={item} value={item} />)}</datalist>
        <div className="finance-target-actions"><span>整店目标不区分品类；实际完成值按各页面标注口径读取</span><div style={{ display: "flex", gap: 8 }}><button type="button" className="secondary-button" disabled={anyBusy} onClick={() => setEditorOpen(false)}>取消</button><button type="button" className="primary-button" disabled={anyBusy || (form.periodType !== "project" && !form.shopKey)} onClick={() => void saveTarget()}>{saving ? "保存中…" : form.id ? "保存修改" : "保存目标"}</button></div></div>
      </section> : null}
    </AnalyticsSlideDrawer>
    <details className="panel finance-target-list-panel data-refresh-region" aria-busy={loading}>
      <summary style={{ cursor: "pointer", fontWeight: 700, color: "var(--color-text-primary)", listStyle: "none", display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
        <span>展开已设置目标原始台账（本页 {targetPagination.returned} / 共 {targetPagination.total} 项）</span>
        <span className="ar-ctx-meta">点击展开查看年度与月度目标台账</span>
      </summary>
      <div style={{ marginTop: 12 }}>
        {targetLoadError && <div className="inline-feedback error" role="alert">{targetLoadError}<button type="button" className="row-action" onClick={() => void loadTargets()}>重试目标列表</button></div>}
        <div className="finance-panel-heading"><div><span className="eyebrow">TARGET LIST</span><h2>已设置目标</h2><p>{TARGET_BASIS_NOTE}上方进度表与导出仅含年度整店目标。</p></div><div className="ar-ctx-right"><select aria-label="台账周期" value={ledgerMonth} disabled={anyBusy} onChange={(event) => showLedgerPeriod(event.target.value)}><option value="">{targetYear} 年度</option>{Array.from({ length: 12 }, (_, index) => `${targetYear}-${String(index + 1).padStart(2, "0")}`).map((month) => <option key={month} value={month}>{month} 月度</option>)}</select><span className="soft-tag">本页 {targetPagination.returned} / 共 {targetPagination.total} 项</span><button type="button" className="row-action" disabled={loading} onClick={() => { void loadTargets(); setAnnualRefresh((value) => value + 1); }}>刷新目标列表</button></div></div>
        {loading && targetsLoaded && <div className="table-state" role="status">正在刷新当前目标列表，成功结果仍保留…</div>}
        {!targetsLoaded ? <div className="table-state" role="status">{targetLoadError ? "目标列表未完成读取。" : "正在读取目标…"}</div> : <>
          <div className="data-table-wrap"><table className="data-table finance-target-table"><thead><tr><th>目标周期</th><th>范围</th><th>负责人</th><th>销售目标</th><th>利润目标</th><th>大毛利率目标</th><th>推广费目标</th><th>{canManageTargets ? "操作" : "权限"}</th></tr></thead><tbody>
            {items.map((item) => <tr key={item.id}><td><strong>{item.periodType === "month" ? "月度" : item.periodType === "year" ? "年度" : "项目"}</strong><small>{item.periodKey}</small></td><td><strong>{item.periodType === "project" ? item.periodKey : !item.platform && !item.shopName ? "公司整体" : item.shopName}</strong><small>{item.periodType === "project" ? "呆滞库存" : !item.platform && !item.shopName ? "全项目整盘目标" : `${item.platform || "旧目标 · 平台待确认"}${item.category ? ` · ${item.category}` : " · 整店"}`}</small></td><td>{item.manager || "—"}</td><td>{item.periodType === "project" ? "—" : formatCurrencyFromCents(item.salesTargetCents)}</td><td>{item.periodType === "project" ? "—" : formatCurrencyFromCents(item.profitTargetCents)}</td><td>{item.periodType === "project" || item.grossMarginBps <= 0 ? "—" : `${(item.grossMarginBps / 100).toFixed(1)}%`}</td><td>{item.periodType === "project" || item.promotionFeeRatioBps <= 0 ? "—" : `${(item.promotionFeeRatioBps / 100).toFixed(1)}%`}</td><td>{canManageTargets ? <div className="finance-target-row-actions"><button type="button" disabled={anyBusy} onClick={() => editTarget(item)}>编辑</button><button type="button" className="danger" disabled={anyBusy} onClick={() => void removeTarget(item)}>{deletingTargetId === item.id ? "删除中…" : "删除"}</button></div> : <span className="soft-text">只读</span>}</td></tr>)}
            {items.length === 0 && <tr><td colSpan={8}><div className="table-state">{canManageTargets ? "该周期还没有目标，可在上方新增；年度店铺目标也支持导入。" : "当前没有可查看的经营目标。"}</div></td></tr>}
          </tbody></table></div>
          {(targetPage > 1 || targetPagination.truncated) && <div className="customer-service-pagination"><button type="button" className="row-action" disabled={targetPage <= 1} onClick={() => setTargetPage((value) => value - 1)}>上一页</button><span>第 {targetPage} 页 · 每页最多 100 项</span><button type="button" className="row-action" disabled={!targetPagination.truncated} onClick={() => setTargetPage((value) => value + 1)}>下一页</button></div>}
        </>}
        {sessionAudits.length > 0 && (
          <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px dashed var(--color-border-default)" }}>
            <div className="finance-panel-heading"><div><span className="eyebrow">SESSION AUDIT TRAIL</span><h2>本次会话批量删除与变更记录</h2></div><span className="soft-tag">{sessionAudits.length} 条</span></div>
            <div className="data-table-wrap"><table className="data-table"><thead><tr><th>时间</th><th>动作</th><th>影响范围</th><th>原因说明</th></tr></thead><tbody>
              {sessionAudits.map((row) => <tr key={row.id}><td>{row.time}</td><td><span className={`ar-badge ${row.tone === "brand" ? "ar-badge-brand" : "ar-badge-danger"}`}>{row.action}</span></td><td><strong>{row.scope}</strong></td><td>{row.reason}</td></tr>)}
            </tbody></table></div>
          </div>
        )}
      </div>
    </details>
  </div>;
}

