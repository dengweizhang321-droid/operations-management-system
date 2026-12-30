"use client";

import { useAiPageDetails } from "./ai-page-context-provider";
import "./sales-category.css";

import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { requestJson } from "@/lib/http/api-client";
import { SearchableSelect } from "./ui/searchable-select";
import { validCategoryAnalysis, validCategorySubdivisions } from "@/lib/sales/category-response";
import { StableReadContent } from "./ui/stable-read-content";
import { HintBadge } from "./ui/hover-tip";
import type { ReactNode } from "react";
import SalesDetailDrawer, { detailRowProps } from "./sales-detail-drawer";
import type { SalesSharedFilters, SalesSharedFilterOptions } from "./sales-filter-bar";
import { AnalyticsSlideDrawer, CompositionStackBar, formatAxisMoneyCents, type CompositionSegment } from "./ui/analytics/analytics-primitives";
import { buildSmoothAreaPath, buildSmoothPath, chartColorAt } from "./ui/charts/chart-utils";

type CategoryMetric = {
  category: string;
  grossSalesCents: number;
  refundAmountCents: number;
  netSalesCents: number;
  costAmountCents: number | null;
  shareRate: number;
  positiveQuantity: number;
  returnQuantity: number;
  netQuantity: number;
  refundRate: number;
  grossProfitCents: number | null;
  grossMarginRate: number | null;
  productCount: number;
  lineCount: number;
  currentWeekNetSalesCents: number;
  previousWeekNetSalesCents: number;
  yearAgoNetSalesCents: number;
  weekOverWeekRate: number | null;
  yearOverYearRate: number | null;
};

type CategoryDetailMetric = CategoryMetric & {
  trend: {
    points: Array<{ period: string; netSalesCents: number }>;
    changeRate: number | null;
    direction: "up" | "down" | "flat" | "insufficient";
  };
};

type EffectivePeriod = {
  effectiveRange: { startDate: string; endDate: string; endExclusive: string; timezone: string };
  periodAdjustedToDataCutoff: boolean;
};

type CategoryAnalysisResponse = EffectivePeriod & {
  costHidden?: boolean;
  range: { startDate: string; endDate: string; endExclusive: string; timezone: string };
  comparisonPeriods: {
    weekOverWeek: {
      current: { startDate: string; endDate: string };
      previous: { startDate: string; endDate: string };
    };
    yearAgo: { startDate: string; endDate: string };
  };
  dataCutoffDate: string | null;
  categoryHierarchy: {
    currentLevel: 1;
    levels: Array<{ level: 1; key: string; label: string }>;
    supportsDrilldown: boolean;
    source: { primary: string; fallback: string; joinKey: string; unmatchedLabel: string };
  };
  filtersApplied: { dataScope: { mode: "unrestricted" | "restricted" } };
  summary: {
    grossSalesCents: number; refundAmountCents: number; netSalesCents: number;
    positiveQuantity: number; returnQuantity: number; netQuantity: number;
    costAmountCents: number | null; grossProfitCents: number | null; grossMarginRate: number | null; productCount: number;
    lineCount: number; categoryCount: number;
  };
  uncategorized: { category: string; productCount: number; netSalesCents: number; shareRate: number; visible: boolean };
  structure: { items: Array<CategoryMetric & { rank: number }>; otherNetSalesCents: number; otherShareRate: number; contributionRateTotal: number };
  ranking: Array<CategoryMetric & { rank: number }>;
  trend: {
    granularity: CategoryGranularity;
    categoryLimit: number;
    returned: number;
    truncated: boolean;
    items: Array<{ period: string; category: string; netSalesCents: number; grossProfitCents: number | null; positiveQuantity: number; returnQuantity: number; refundAmountCents: number }>;
  };
  details: {
    items: CategoryDetailMetric[];
    pagination: { page: number; pageSize: number; total: number; returned: number; truncated: boolean };
    sort: { by: CategorySortKey; direction: SortDirection };
    trend: { granularity: CategoryGranularity; periodLimit: number };
  };
  filterOptions: {
    categories: string[];
    channels: string[];
    platforms: string[];
    outlets: Array<{ key: string; platform: string; name: string }>;
    totals: { categories: number; channels: number; platforms: number; outlets: number };
    truncated: boolean;
    limit: number;
  };
};

type SubdivisionProduct = {
  productCode: string;
  productName: string;
  erpCategory: string;
  matchedBy: "manual" | "code" | "name_to_code" | "sales_name_to_code" | "name" | "none";
  netSalesCents: number;
  netQuantity: number;
  grossMarginRate: number | null;
};

type SubdivisionMetric = CategoryDetailMetric & {
  subdivision: string;
  labelSource?: "static" | "custom";
  parent?: string;
  products: SubdivisionProduct[];
  productsTruncated: boolean;
};

type CategorySubdivisionsResponse = EffectivePeriod & {
  costHidden?: boolean;
  range: { startDate: string; endDate: string; endExclusive: string; timezone: string };
  comparisonPeriods: CategoryAnalysisResponse["comparisonPeriods"];
  dataCutoffDate: string | null;
  mapping: {
    sources: Array<{ fileName: string; sha256: string; rowCount: number }>;
    coveredCategories: string[];
    matchOrder: string[];
    normalization: string;
    candidateRule: string;
    unclassifiedLabel: string;
    selectedMajorCategory: string;
    configVersion: string;
    majorCategories: Array<{ name: string; coveredCategories: string[]; hasLevels?: boolean; labels: Array<{ name: string; source: "static" | "custom"; sortOrder: number; parent?: string }> }>;
  };
  level?: SubdivisionLevel;
  summary: {
    grossSalesCents: number; refundAmountCents: number; netSalesCents: number;
    positiveQuantity: number; returnQuantity: number; netQuantity: number;
    costAmountCents: number | null; grossProfitCents: number | null; grossMarginRate: number | null; productCount: number;
    lineCount: number; subdivisionCount: number;
    shareRate: number | null; yearOverYearRate: number | null; weekOverWeekRate: number | null;
    yearAgoNetSalesCents: number; currentWeekNetSalesCents: number; previousWeekNetSalesCents: number;
  };
  coverage: Record<"manual" | "code" | "name_to_code" | "sales_name_to_code" | "name" | "unclassified", { productCount: number; netSalesCents: number }>;
  unclassified: CategoryMetric & { subdivision: string; visible: boolean; products: SubdivisionProduct[]; productsTruncated: boolean };
  details: {
    items: SubdivisionMetric[];
    pagination: { page: number; pageSize: number; total: number; returned: number; truncated: boolean };
    sort: { by: SubdivisionSortKey; direction: SortDirection };
    trend: { granularity: CategoryGranularity; periodLimit: number };
  };
};

const matchedByLabel: Record<SubdivisionProduct["matchedBy"], string> = {
  manual: "手动归类", code: "规格代码", name_to_code: "名称转代码", sales_name_to_code: "名称转代码（销售明细）", name: "名称兜底（吉客云未找到）", none: "未匹配",
};

type CategoryGranularity = "day" | "week" | "month";
type SortDirection = "asc" | "desc";
type SubdivisionSortKey = CategorySortKey | "subdivision" | "productCount";
type CategorySortKey = "netSalesCents" | "shareRate" | "netQuantity" | "refundRate" | "refundAmountCents" | "grossProfitCents" | "grossMarginRate" | "weekOverWeekRate" | "yearOverYearRate";

type CategoryUrlState = {
  granularity: CategoryGranularity;
  sortBy: CategorySortKey;
  direction: SortDirection;
  page: number;
  pageSize: number;
};

type CategoryTab = "operations" | "subdivision";

const categoryOwnedUrlKeys = [
  "salesCategoryLevel", "salesGranularity", "salesSort", "salesDirection", "salesPage", "salesPageSize", "salesCategoryTab",
] as const;
// The shell owns `module` and `view=category`; this component only serializes its bounded analysis state.
const validGranularities = new Set<CategoryGranularity>(["day", "week", "month"]);
const validSortKeys = new Set<CategorySortKey>(["netSalesCents", "shareRate", "netQuantity", "refundRate", "refundAmountCents", "grossProfitCents", "grossMarginRate", "weekOverWeekRate", "yearOverYearRate"]);
const chartColors = ["#396149", "#2d8a7e", "#d48a29", "#c84b58"];

function positiveInteger(value: string | null, fallback: number, maximum: number) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? Math.min(maximum, Math.trunc(parsed)) : fallback;
}

function readCategoryUrl(): CategoryUrlState {
  const params = typeof window === "undefined" ? new URLSearchParams() : new URL(window.location.href).searchParams;
  const granularity = params.get("salesGranularity") as CategoryGranularity | null;
  const sortParam = params.get("salesSort");
  const sortBy = (sortParam === "monthOverMonthRate" ? "weekOverWeekRate" : sortParam) as CategorySortKey | null;
  return {
    granularity: granularity && validGranularities.has(granularity) ? granularity : "day",
    sortBy: sortBy && validSortKeys.has(sortBy) ? sortBy : "netSalesCents",
    direction: params.get("salesDirection") === "asc" ? "asc" : "desc",
    page: positiveInteger(params.get("salesPage"), 1, 100_000),
    pageSize: positiveInteger(params.get("salesPageSize"), 20, 100),
  };
}

function readCategoryTab(): CategoryTab {
  const params = typeof window === "undefined" ? new URLSearchParams() : new URL(window.location.href).searchParams;
  return params.get("salesCategoryTab") === "subdivision" ? "subdivision" : "operations";
}

function writeCategoryUrl(state: CategoryUrlState, tab: CategoryTab, mode: "push" | "replace") {
  const url = new URL(window.location.href);
  for (const key of categoryOwnedUrlKeys) url.searchParams.delete(key);
  url.searchParams.set("salesCategoryLevel", "1");
  if (tab === "subdivision") url.searchParams.set("salesCategoryTab", "subdivision");
  if (state.granularity !== "day") url.searchParams.set("salesGranularity", state.granularity);
  if (state.sortBy !== "netSalesCents") url.searchParams.set("salesSort", state.sortBy);
  if (state.direction !== "desc") url.searchParams.set("salesDirection", state.direction);
  if (state.page !== 1) url.searchParams.set("salesPage", String(state.page));
  if (state.pageSize !== 20) url.searchParams.set("salesPageSize", String(state.pageSize));
  const next = `${url.pathname}${url.search}${url.hash}`;
  window.history[mode === "push" ? "pushState" : "replaceState"](null, "", next);
}

function formatCurrency(cents: number) {
  return new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY", minimumFractionDigits: 0, maximumFractionDigits: 0 }).format(cents / 100);
}

function formatCount(value: number) {
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(value);
}

function formatRate(value: number) {
  return `${(value * 100).toFixed(1)}%`;
}

function formatComparison(value: number | null) {
  if (value === null) return "—";
  return `${value > 0 ? "+" : ""}${formatRate(value)}`;
}

// Alignment ends the period on the sales data cutoff, so the effective end is that cutoff.
function alignedPeriodNote(data: EffectivePeriod | null) {
  if (!data?.periodAdjustedToDataCutoff) return "";
  const { startDate, endDate } = data.effectiveRange;
  return `（销售数据截止 ${endDate}，实际统计 ${startDate} 至 ${endDate}）`;
}

function comparisonTone(value: number | null) {
  return value === null || value === 0 ? "muted-text" : value > 0 ? "green-text" : "red-text";
}

function CategoryDetailTrend({ item }: { item: CategoryDetailMetric }) {
  const values = item.trend.points.map((point) => point.netSalesCents);
  if (values.length === 0) return <span className="category-detail-trend-empty">—</span>;
  const minimum = Math.min(...values);
  const maximum = Math.max(...values);
  const span = Math.max(1, maximum - minimum);
  const x = (index: number) => values.length === 1 ? 52 : 3 + index / (values.length - 1) * 98;
  const y = (value: number) => 25 - (value - minimum) / span * 22;
  const points = values.map((value, index) => `${x(index)},${y(value)}`).join(" ");
  const tone = item.trend.direction === "up" ? "up" : item.trend.direction === "down" ? "down" : "flat";
  return <div className={`category-detail-trend ${tone}`} title={`${item.trend.points[0]?.period} 至 ${item.trend.points.at(-1)?.period}：${formatComparison(item.trend.changeRate)}`}>
    <svg viewBox="0 0 104 28" role="img" aria-label={`${item.category}品类趋势 ${formatComparison(item.trend.changeRate)}`}>
      {values.length === 1
        ? <circle cx="52" cy="14" r="2.5" />
        : <polyline points={points} fill="none" strokeWidth="2.2" strokeLinejoin="round" strokeLinecap="round" />}
    </svg>
    <small>{formatComparison(item.trend.changeRate)}</small>
  </div>;
}

function MultiFilter({ label, values, selected, onChange, display }: {
  label: string;
  values: string[];
  selected: string[];
  onChange: (values: string[]) => void;
  display?: (value: string) => string;
}) {
  const [query, setQuery] = useState("");
  const matches = values.filter((value) => !query.trim() || (display?.(value) ?? value).toLocaleLowerCase("zh-CN").includes(query.trim().toLocaleLowerCase("zh-CN")));
  return <details className="category-filter-menu">
    <summary><span>{label}</span><strong>{selected.length ? `已选 ${selected.length}` : "全部"}</strong></summary>
    <div className="category-filter-popover">
      <label className="category-filter-search">⌕<input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={`搜索${label}`} aria-label={`搜索${label}`} /></label>
      <div className="category-filter-options">
        {matches.slice(0, 200).map((value) => <label key={value} className={selected.includes(value) ? "selected" : ""}>
          <input type="checkbox" checked={selected.includes(value)} onChange={() => onChange(selected.includes(value) ? selected.filter((item) => item !== value) : [...selected, value])} />
          <span title={display?.(value) ?? value}>{display?.(value) ?? value}</span>
        </label>)}
        {matches.length === 0 && <p>没有匹配选项</p>}
      </div>
      {selected.length > 0 && <button type="button" onClick={() => onChange([])}>清空{label}</button>}
    </div>
  </details>;
}

function CategoryTrend({ data }: { data: CategoryAnalysisResponse }) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);
  const categories = data.ranking.slice(0, 4).map((item) => item.category);
  const periods = [...new Set(data.trend.items.map((item) => item.period))];
  const visibleValues = data.trend.items.filter((item) => categories.includes(item.category)).map((item) => item.netSalesCents);
  const minimum = Math.min(0, ...visibleValues);
  const maximum = Math.max(0, ...visibleValues);
  const span = Math.max(1, maximum - minimum);
  const padL = 46;
  const padR = 16;
  const padT = 18;
  const padB = 30;
  const width = 660;
  const height = 228;
  const pw = width - padL - padR;
  const ph = height - padT - padB;
  const x = (index: number) => periods.length <= 1 ? padL + pw / 2 : padL + (index / (periods.length - 1)) * pw;
  const y = (value: number) => padT + ((maximum - value) / span) * ph;
  const zeroY = y(0);
  const yTicks = [0, 0.33, 0.66, 1].map((t) => minimum + span * t);
  const maxAbsY = Math.max(Math.abs(minimum), Math.abs(maximum));

  const seriesData = categories.map((category, categoryIndex) => {
    const map = new Map(data.trend.items.filter((item) => item.category === category).map((item) => [item.period, item.netSalesCents]));
    const pts = periods.map((period, index) => ({ x: x(index), y: y(map.get(period) ?? 0), value: map.get(period) ?? 0 }));
    return { category, color: chartColors[categoryIndex % chartColors.length], pts };
  });

  const safeHoveredIdx = hoveredIdx !== null && hoveredIdx < periods.length ? hoveredIdx : null;
  const activePeriod = safeHoveredIdx !== null ? periods[safeHoveredIdx] : null;
  return <article className="ar-panel category-trend-panel">
    <div className="category-section-heading">
      <div>
        <h2>品类统计周期趋势</h2>
        <p>按{data.trend.granularity === "day" ? "日" : data.trend.granularity === "week" ? "自然周" : "自然月"}汇总净销售额，展示前 {categories.length} 个品类，悬停准星同步对比</p>
      </div>
      <div className="category-trend-legend">{categories.map((category, index) => <span key={category}><i style={{ background: chartColors[index % chartColors.length] }} />{category}</span>)}</div>
    </div>
    {periods.length > 0 ? <div className="ar-chart-stage category-trend-chart" onPointerLeave={() => setHoveredIdx(null)}>
      <svg className="ar-chart-svg" viewBox={`0 0 ${width} ${height}`} role="img" aria-label="品类净销售额统计周期趋势">
        {yTicks.map((yv, idx) => (
          <g key={`yt-${idx}`}>
            <line x1={padL} y1={y(yv)} x2={width - padR} y2={y(yv)} className="category-chart-axis" strokeDasharray="3 3" />
            <text x={padL - 6} y={y(yv) + 3.5} textAnchor="end">{formatAxisMoneyCents(yv, maxAbsY)}</text>
          </g>
        ))}
        <line x1={padL} y1={zeroY} x2={width - padR} y2={zeroY} className="category-chart-axis" />
        {seriesData[0] && seriesData[0].pts.length >= 2 && (
          <path d={buildSmoothAreaPath(seriesData[0].pts, zeroY)} fill={seriesData[0].color} fillOpacity="0.11" />
        )}
        {seriesData.map((series) => (
          series.pts.length === 1
            ? <circle key={series.category} cx={series.pts[0].x} cy={series.pts[0].y} r="4" fill={series.color} />
            : <path key={series.category} d={buildSmoothPath(series.pts)} fill="none" stroke={series.color} strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
        ))}
        {safeHoveredIdx !== null && (
          <>
            <line x1={x(safeHoveredIdx)} y1={padT} x2={x(safeHoveredIdx)} y2={padT + ph} stroke="#396149" strokeDasharray="3 3" strokeWidth="1.2" />
            {seriesData.map((series) => {
              const pt = series.pts[safeHoveredIdx];
              return pt ? <circle key={`dot-${series.category}`} cx={pt.x} cy={pt.y} r="4.2" fill={series.color} stroke="#fff" strokeWidth="1.6" /> : null;
            })}
          </>
        )}
        {periods.map((period, index) => {
          const hitW = periods.length <= 1 ? pw : pw / periods.length;
          return <rect key={`hit-${period}`} x={Math.max(padL, x(index) - hitW / 2)} y={padT} width={Math.max(6, hitW)} height={ph} fill="transparent" className="ar-chart-hit" onPointerEnter={() => setHoveredIdx(index)} />;
        })}
        {periods.map((period, index) => {
          const step = periods.length <= 8 ? 1 : Math.ceil(periods.length / 8);
          const minEndGap = step <= 1 ? 1 : Math.max(2, Math.ceil(step * 0.55));
          const showTick = index === periods.length - 1 || (index % step === 0 && periods.length - 1 - index >= minEndGap);
          return showTick && <text key={period} x={x(index)} y={height - 8} textAnchor="middle">{period.slice(5)}</text>;
        })}
      </svg>
      {activePeriod && safeHoveredIdx !== null && (
        <div className="ar-chart-tooltip" style={{ right: 12, top: 8 }}>
          <strong>{activePeriod}</strong>
          {seriesData.map((series) => (
            <div className="ar-chart-tooltip-row" key={series.category}>
              <span><i style={{ display: "inline-block", width: 7, height: 7, borderRadius: "50%", background: series.color, marginRight: 5 }} />{series.category}</span>
              <b>{formatCurrency(series.pts[safeHoveredIdx]?.value ?? 0)}</b>
            </div>
          ))}
        </div>
      )}
    </div> : <div className="table-state" role="status">当前筛选下没有可绘制的品类趋势。</div>}
  </article>;
}

const sortableColumns: Array<{ key: CategorySortKey; label: string }> = [
  { key: "netSalesCents", label: "净销售额（含配件）" },
  { key: "shareRate", label: "贡献率" },
  { key: "netQuantity", label: "净销量" },
  { key: "refundRate", label: "退货率" },
  { key: "refundAmountCents", label: "退款金额" },
  { key: "grossProfitCents", label: "毛利额" },
  { key: "grossMarginRate", label: "毛利率" },
  { key: "yearOverYearRate", label: "同比" },
  { key: "weekOverWeekRate", label: "环比上周" },
];

/** "parent" rolls 三级 labels up into their 二级类目; single-level majors look the same either way. */
type SubdivisionLevel = "parent" | "leaf";

function CategorySubdivisionTab({ identity, range, startDate, endDate, filters, onFiltersChange, channelOptions, workspaceSwitch }: {
  identity?: unknown; range?: string; startDate: string; endDate: string; filters: SalesSharedFilters;
  onFiltersChange: (filters: SalesSharedFilters) => void; channelOptions: string[]; workspaceSwitch: ReactNode;
}) {
  const scopeKey = JSON.stringify([range, startDate, endDate, filters.channels, filters.platforms, filters.outletKeys, filters.productQuery.trim()]);
  const [view, setView] = useState<{ majorCategory: string; level: SubdivisionLevel; sortBy: SubdivisionSortKey; direction: SortDirection; page: number; scope: string }>(
    { majorCategory: "直饮机", level: "parent", sortBy: "netSalesCents", direction: "desc", page: 1, scope: scopeKey });
  // A changed filter scope always starts from the first page without an extra effect.
  const page = view.scope === scopeKey ? view.page : 1;
  const pageSize = 20;
  const { majorCategory, level, sortBy, direction } = view;
  const requestKey = JSON.stringify([scopeKey, majorCategory, level, sortBy, direction, page]);
  const [result, setResult] = useState<{ key: string; payload: CategorySubdivisionsResponse } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryKey, setRetryKey] = useState(0);
  const [drawerState, setDrawerState] = useState<{ scope: string; title: string; subtitle: string; products: SubdivisionProduct[]; truncated: boolean } | null>(null);
  const drawerItem = drawerState?.scope === requestKey ? drawerState : null;
  const [editing, setEditing] = useState("");
  const [newLabel, setNewLabel] = useState("");
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState("");
  const generationRef = useRef(0);
  const data = result?.key === requestKey ? result.payload : null;
  const shown = data ?? (error ? result?.payload ?? null : null);
  const role = identity && typeof identity === "object" && "role" in identity ? (identity as { role?: unknown }).role : undefined;
  const canEdit = role === "admin";

  useEffect(() => {
    const controller = new AbortController();
    const generation = ++generationRef.current;
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setError("品类细分读取超时，请重试。"); setLoading(false); controller.abort();
    }, 30_000);
    void (async () => {
      setLoading(true);
      setError("");
      try {
        const query = new URLSearchParams({ startDate, endDate, majorCategory, level, sortBy, direction, page: String(page), pageSize: String(pageSize) });
        if (range) query.set("range", range);
        filters.channels.forEach((value) => query.append("channel", value));
        filters.platforms.forEach((value) => query.append("platform", value));
        filters.outletKeys.forEach((value) => query.append("outlet", value));
        if (filters.productQuery.trim()) query.append("productQuery", filters.productQuery.trim());
        const payload = await requestJson<CategorySubdivisionsResponse>(`/api/sales/category-analysis/subdivisions?${query}`, { signal: controller.signal });
        if (controller.signal.aborted || generation !== generationRef.current) return;
        if (!validCategorySubdivisions(payload, { startDate, endDate, page, pageSize, sortBy, direction })) throw new Error("品类细分响应不完整，请重试。");
        setResult({ key: requestKey, payload });
      } catch (reason) {
        if (controller.signal.aborted || generation !== generationRef.current) return;
        setError(reason instanceof Error ? reason.message : "暂时无法读取品类细分");
      } finally {
        window.clearTimeout(timeout);
        if (!controller.signal.aborted && generation === generationRef.current) setLoading(false);
      }
    })();
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [range, startDate, endDate, filters.channels, filters.platforms, filters.outletKeys, filters.productQuery, majorCategory, level, sortBy, direction, page, retryKey, requestKey]);

  const patchView = (patch: Partial<typeof view>) => setView({ ...view, page: 1, ...patch, scope: scopeKey });
  const openProductsDrawer = (item: SubdivisionMetric) => {
    setEditing("");
    setDrawerState({
      scope: requestKey,
      title: `${majorCategory} · ${item.subdivision}`,
      subtitle: `净销售额 ${formatCurrency(item.netSalesCents)} · 净销量 ${formatCount(item.netQuantity)} · 共 ${formatCount(item.productCount)} 个货品`,
      products: item.products,
      truncated: item.productsTruncated,
    });
  };
  const toggleEditing = (label: string) => {
    setEditing((value) => value === label ? "" : label);
    setNewLabel(""); setEditError("");
  };
  const submitEdit = async (payload: Record<string, string>, failure: string) => {
    if (saving) return;
    setSaving(true); setEditError("");
    try {
      await requestJson("/api/settings/product-subdivisions", { method: "POST", body: payload });
      setNewLabel(""); setEditing("");
      setRetryKey((value) => value + 1);
    } catch (reason) {
      setEditError(reason instanceof Error ? reason.message : failure);
    } finally {
      setSaving(false);
    }
  };
  const deleteLabel = (item: SubdivisionMetric) => {
    if (!window.confirm(`确定删除细分“${item.subdivision}”吗？\n\n删除后，该细分下当前周期有销售的 ${formatCount(item.productCount)} 个货品将转为“未归类”，可在 系统设置 › 货品细分映射 重新归类。`)) return;
    void submitEdit({ action: "delete_label", majorCategory, name: item.subdivision }, "删除细分失败");
  };
  const addLabel = () => {
    const name = newLabel.trim();
    if (!name) { setEditError("请输入新细分名称"); return; }
    void submitEdit({ action: "add_label", majorCategory, name }, "新增细分失败");
  };
  const majorOptions = (shown?.mapping.majorCategories ?? []).map((item) => ({ value: item.name, label: item.name }));
  // 二级/三级 only matter for a map with a 三级 level (开水器); add/delete edits the finest labels, so only there.
  const hasLevels = Boolean(shown?.mapping.majorCategories.find((item) => item.name === majorCategory)?.hasLevels);
  const shownLevel: SubdivisionLevel = shown?.level ?? level;
  const canEditLabels = canEdit && (!hasLevels || shownLevel === "leaf");
  const levelName = !hasLevels ? "细分" : shownLevel === "parent" ? "二级类目" : "三级类目";
  const sortHeader = (key: SubdivisionSortKey, label: string) => {
    const active = sortBy === key;
    return <th key={key} aria-sort={active ? (direction === "desc" ? "descending" : "ascending") : "none"}>
      <button type="button" onClick={() => patchView({ sortBy: key, direction: active && direction === "desc" ? "asc" : "desc" })}>{label} {active ? (direction === "desc" ? "↓" : "↑") : "↕"}</button>
    </th>;
  };

  const settingsPanel = <section className="ar-ctx-bar category-workspace-bar" aria-label="品类细分设置">
    <div className="ar-ctx-left">
      {workspaceSwitch}
      <SearchableSelect ariaLabel="大类目" className="category-major-select" value={majorCategory}
        options={majorOptions.length > 0 ? majorOptions : [{ value: majorCategory, label: majorCategory }]}
        onChange={(value) => { setDrawerState(null); setEditing(""); patchView({ majorCategory: value }); }} />
      {hasLevels && <div className="segmented category-subdivision-level" role="group" aria-label="细分层级">
        {([["parent", "按二级"], ["leaf", "按三级"]] as const).map(([key, label]) => <button type="button" key={key} className={level === key ? "active" : ""} aria-pressed={level === key}
          onClick={() => { setDrawerState(null); setEditing(""); patchView({ level: key }); }}>{label}</button>)}
      </div>}
      <span className="ar-ctx-meta">{startDate} 至 {endDate}{alignedPeriodNote(data)} · 按货品细分映射归集，手动优先</span>
    </div>
    <div className="ar-ctx-right">
      <div className="category-inline-filter">
        <MultiFilter label="渠道" values={channelOptions} selected={filters.channels} onChange={(channels) => onFiltersChange({ ...filters, channels })} />
      </div>
      {filters.channels.length > 0 && <button type="button" className="secondary-button category-filter-reset" onClick={() => onFiltersChange({ ...filters, channels: [] })}>清空渠道</button>}
      <button type="button" className="row-action" disabled={loading} onClick={() => setRetryKey((value) => value + 1)}>刷新品类细分</button>
    </div>
    {(loading || error) && <div className={`category-filter-note ${error ? "error" : ""}`} role={error ? "alert" : "status"}>{error ? `${error}${shown ? "；当前仍显示上一次成功结果。" : ""}` : "正在读取当前范围，数据通过校验后显示。"}</div>}
  </section>;

  const subCostHidden = Boolean(shown?.costHidden);
  const visibleSubColumns = subCostHidden
    ? sortableColumns.filter((column) => column.key !== "grossProfitCents" && column.key !== "grossMarginRate")
    : sortableColumns;
  const subColSpan = subCostHidden ? 12 : 14;
  const productTable = (products: SubdivisionProduct[], truncated: boolean) => products.length === 0
    ? <p className="muted-text">当前周期没有货品明细。</p>
    : <><table className="data-table" data-column-filter-scope={truncated ? "none" : "full"}><thead><tr><th>规格代码</th><th>货品名称</th><th>吉客云分类</th><th>匹配方式</th><th>净销售额（含配件）</th><th>净销量</th>{!subCostHidden && <th>毛利率</th>}</tr></thead><tbody>
      {products.map((product) => <tr key={`${product.productCode}|${product.productName}|${product.erpCategory}`}><td>{product.productCode || "—"}</td><td>{product.productName || "—"}</td><td>{product.erpCategory || "—"}</td><td>{matchedByLabel[product.matchedBy]}</td><td>{formatCurrency(product.netSalesCents)}</td><td>{formatCount(product.netQuantity)}</td>{!subCostHidden && <td className={(product.grossMarginRate ?? 0) < 0 ? "orange-text" : "green-text"}>{formatRate(product.grossMarginRate ?? 0)}</td>}</tr>)}
    </tbody></table>{truncated && <p className="muted-text">仅显示前 50 个货品。</p>}</>;

  const body = !shown
    ? <section className="panel data-state sales-data-state" role={error ? "alert" : "status"}>
      <strong>{error ? "品类细分加载失败" : "正在汇总品类细分数据"}</strong><p>{error || "正在按货品细分映射汇总销售和退款…"}</p>
      {error && <button className="secondary-button" onClick={() => setRetryKey((value) => value + 1)}>重新加载</button>}
    </section>
    : (() => {
      const summary = shown.summary;
      const unclassified = shown.unclassified;
      const coverage = shown.coverage;
      const covered = shown.mapping.coveredCategories.join("、");
      const nameToCodeCount = coverage.name_to_code.productCount + coverage.sales_name_to_code.productCount;
      const mappedProducts = coverage.manual.productCount + coverage.code.productCount + nameToCodeCount + coverage.name.productCount;
      const totalMatchedProducts = Math.max(1, mappedProducts + coverage.unclassified.productCount);
      const coverageSegments: CompositionSegment[] = [
        { key: "manual", label: "手动归类", value: coverage.manual.productCount, shareRate: coverage.manual.productCount / totalMatchedProducts, displayValue: `${formatCount(coverage.manual.productCount)} 款`, color: "#396149" },
        { key: "code", label: "规格代码", value: coverage.code.productCount, shareRate: coverage.code.productCount / totalMatchedProducts, displayValue: `${formatCount(coverage.code.productCount)} 款`, color: "#2d8a7e" },
        { key: "name_to_code", label: "名称转代码", value: nameToCodeCount, shareRate: nameToCodeCount / totalMatchedProducts, displayValue: `${formatCount(nameToCodeCount)} 款`, color: "#6c9a5e" },
        { key: "name", label: "名称兜底", value: coverage.name.productCount, shareRate: coverage.name.productCount / totalMatchedProducts, displayValue: `${formatCount(coverage.name.productCount)} 款`, color: "#d48a29" },
        { key: "unclassified", label: "未归类", value: coverage.unclassified.productCount, shareRate: coverage.unclassified.productCount / totalMatchedProducts, displayValue: `${formatCount(coverage.unclassified.productCount)} 款`, color: "#c84b58" },
      ];
      return <>
        <section className="category-kpi-grid">
          <article><span>细分净销售额（含配件）</span><strong>{formatCurrency(summary.netSalesCents)}</strong><small>共 {formatCount(summary.subdivisionCount)} 个细分，退款以负值参与</small></article>
          <article><span>净销量</span><strong>{formatCount(summary.netQuantity)}</strong><small>退货 {formatCount(summary.returnQuantity)} 件 · 退款 {formatCurrency(summary.refundAmountCents)}</small></article>
          {!subCostHidden && <article><span>毛利额</span><strong>{formatCurrency(summary.grossProfitCents ?? 0)}</strong><small>毛利率 {formatRate(summary.grossMarginRate ?? 0)}</small></article>}
          <article><span>已归类货品</span><strong>{formatCount(mappedProducts)}</strong><small>映射覆盖率 {formatRate(mappedProducts / totalMatchedProducts)}</small></article>
          <article className={unclassified.visible ? "warning" : ""}><span>未归类货品</span><strong>{formatCount(coverage.unclassified.productCount)}</strong><small>{formatCurrency(unclassified.netSalesCents)} · 相当于已归类净额的 {formatRate(unclassified.shareRate)}</small></article>
        </section>

        <section className="ar-panel" aria-label="细分映射归集覆盖结构">
          <div className="ar-panel-head">
            <div>
              <h3>货品细分归集覆盖条</h3>
              <p>覆盖分类：{covered} · 手动归类优先，按吉客云规格代码与名称兜底匹配</p>
            </div>
            {unclassified.visible && (
              <button
                type="button"
                className="category-detail-button"
                onClick={() => setDrawerState({
                  scope: requestKey,
                  title: `${majorCategory} · 未归类货品`,
                  subtitle: `共 ${formatCount(coverage.unclassified.productCount)} 个未归类货品 · 净销售额 ${formatCurrency(unclassified.netSalesCents)}（未计入细分合计）`,
                  products: unclassified.products,
                  truncated: unclassified.productsTruncated,
                })}
              >
                抽屉查看未归类货品（{formatCount(coverage.unclassified.productCount)}）
              </button>
            )}
          </div>
          <CompositionStackBar segments={coverageSegments} compact ariaLabel="货品细分匹配方式分布" />
        </section>

        {shown.details.pagination.total === 0 ? <section className="panel data-state" role="status"><span className="state-symbol">∅</span><strong>该大类目下还没有细分</strong><p>可在 系统设置 › 货品细分映射 查看映射；系统不会用模拟数据填充空结果。</p></section> : <section className="panel table-panel category-detail-panel">
          <div className="table-toolbar"><div className="title-with-hint"><h2>品类细分明细</h2><HintBadge content="贡献率以已归类细分合计为分母，未归类不计入；同比为去年同期净销售额变化；环比上周按截止日近 7 天对比此前 7 天；退货率按退款金额 ÷ 正向销售额计算。点击表头可在降序、升序间切换。" label="品类细分明细说明" /></div><span className="soft-tag">显示 {formatCount(shown.details.pagination.returned)} / {formatCount(shown.details.pagination.total)}{shown.details.pagination.truncated ? " · 后续页未加载" : ""}</span></div>
          <div className="data-table-wrap"><table className="data-table category-detail-table"><thead><tr><th>排名</th>{sortHeader("subdivision", levelName)}{visibleSubColumns.map((column) => sortHeader(column.key, column.label))}<th>细分趋势</th>{sortHeader("productCount", "货品数")}<th>操作</th></tr></thead><tbody>
            {shown.details.items.map((item, index) => {
              const editingRow = editing === item.subdivision;
              return <Fragment key={item.subdivision}>
                <tr><td>{(shown.details.pagination.page - 1) * shown.details.pagination.pageSize + index + 1}</td><td><strong>{item.subdivision}</strong>{hasLevels && shownLevel === "leaf" && item.parent && item.parent !== item.subdivision && <small className="cell-note">二级：{item.parent}</small>}</td><td><strong>{formatCurrency(item.netSalesCents)}</strong></td><td>{formatRate(item.shareRate)}</td><td>{formatCount(item.netQuantity)}</td><td>{formatRate(item.refundRate)}</td><td>{formatCurrency(item.refundAmountCents)}</td>{!subCostHidden && <><td>{formatCurrency(item.grossProfitCents ?? 0)}</td><td className={(item.grossMarginRate ?? 0) < 0 ? "orange-text" : "green-text"}>{formatRate(item.grossMarginRate ?? 0)}</td></>}<td className={comparisonTone(item.yearOverYearRate)} title={`去年同期 ${formatCurrency(item.yearAgoNetSalesCents)}`}>{formatComparison(item.yearOverYearRate)}</td><td className={comparisonTone(item.weekOverWeekRate)} title={`近7天 ${formatCurrency(item.currentWeekNetSalesCents)}；此前7天 ${formatCurrency(item.previousWeekNetSalesCents)}`}>{formatComparison(item.weekOverWeekRate)}</td><td><CategoryDetailTrend item={item} /></td><td>{formatCount(item.productCount)}</td><td><div className="category-subdivision-actions"><button type="button" className="category-detail-button" onClick={() => openProductsDrawer(item)}>查看货品</button>{canEditLabels && <button type="button" className="category-detail-button" aria-expanded={editingRow} onClick={() => toggleEditing(item.subdivision)}>{editingRow ? "收起编辑" : "编辑"}</button>}</div></td></tr>
                {editingRow && <tr className="category-subdivision-products category-subdivision-edit"><td colSpan={subColSpan}>
                  <p>细分：<strong>{item.subdivision}</strong>（{item.labelSource === "custom" ? "自定义" : "静态"}）</p>
                  <div className="category-subdivision-edit-row">
                    <button type="button" className="secondary-button" disabled={saving} onClick={() => deleteLabel(item)}>删除该细分</button>
                    <label><span>新增细分</span><input value={newLabel} maxLength={40} placeholder="输入新细分名称" aria-label="新增细分名称" disabled={saving} onChange={(event) => setNewLabel(event.target.value)} /></label>
                    <button type="button" className="primary-button" disabled={saving} onClick={addLabel}>{saving ? "保存中…" : "添加"}</button>
                  </div>
                  {editError && <p className="category-subdivision-edit-error" role="alert">{editError}</p>}
                </td></tr>}
              </Fragment>;
            })}
          </tbody>
          <tfoot><tr className="category-subdivision-total"><td>合计</td><td>共 {formatCount(summary.subdivisionCount)} 个细分</td><td><strong>{formatCurrency(summary.netSalesCents)}</strong></td><td>{summary.shareRate === null ? "—" : formatRate(summary.shareRate)}</td><td>{formatCount(summary.netQuantity)}</td><td>{formatRate(summary.grossSalesCents === 0 ? 0 : summary.refundAmountCents / summary.grossSalesCents)}</td><td>{formatCurrency(summary.refundAmountCents)}</td>{!subCostHidden && <><td>{formatCurrency(summary.grossProfitCents ?? 0)}</td><td className={(summary.grossMarginRate ?? 0) < 0 ? "orange-text" : "green-text"}>{formatRate(summary.grossMarginRate ?? 0)}</td></>}<td className={comparisonTone(summary.yearOverYearRate)} title={`去年同期 ${formatCurrency(summary.yearAgoNetSalesCents)}`}>{formatComparison(summary.yearOverYearRate)}</td><td className={comparisonTone(summary.weekOverWeekRate)} title={`近7天 ${formatCurrency(summary.currentWeekNetSalesCents)}；此前7天 ${formatCurrency(summary.previousWeekNetSalesCents)}`}>{formatComparison(summary.weekOverWeekRate)}</td><td></td><td>{formatCount(summary.productCount)}</td><td></td></tr></tfoot></table></div>
          <footer className="category-pagination"><span>第 {shown.details.pagination.page} 页 · 每页 {shown.details.pagination.pageSize} 条 · 合计为全部细分，不是当前页</span><div><button type="button" disabled={page <= 1 || loading} onClick={() => patchView({ page: Math.max(1, page - 1) })}>上一页</button><button type="button" disabled={!shown.details.pagination.truncated || loading} onClick={() => patchView({ page: page + 1 })}>下一页</button></div></footer>
        </section>}

        <section className="category-source-note"><strong>数据来源与口径</strong>
          <span>映射来源：{shown.mapping.sources.map((source) => `${source.fileName}（SHA-256 前 8 位 ${source.sha256.slice(0, 8)}，${formatCount(source.rowCount)} 条）`).join("；")}。</span>
          <span>按吉客云规格代码归集；只有名称的映射条目先按名称在吉客云货品档案中找规格代码，找不到再到吉客云历史销售明细中按名称精确查找；仍找不到的按名称兜底计入；手动归类优先。净销售额含配件；趋势按日。覆盖分类：{covered}，其中未进映射的货品归“{shown.mapping.unclassifiedLabel}”。</span>
          <span>同比：{shown.comparisonPeriods.yearAgo.startDate} 至 {shown.comparisonPeriods.yearAgo.endDate}；环比上周：近 7 天 {shown.comparisonPeriods.weekOverWeek.current.startDate} 至 {shown.comparisonPeriods.weekOverWeek.current.endDate}，对比此前 7 天 {shown.comparisonPeriods.weekOverWeek.previous.startDate} 至 {shown.comparisonPeriods.weekOverWeek.previous.endDate}。</span>
          <span>趋势：按日展示最近 {shown.details.trend.periodLimit} 个有数据日；数据截止 {shown.dataCutoffDate ?? "暂无"}。</span></section>
      </>;
    })();

  return <>
    {settingsPanel}
    <StableReadContent owner={JSON.stringify([range, startDate, endDate])} identity={identity} pending={loading || !data} complete={Boolean(data)} error={Boolean(error)}>{body}</StableReadContent>
    <AnalyticsSlideDrawer
      open={Boolean(drawerItem)}
      title={drawerItem?.title ?? ""}
      subtitle={drawerItem?.subtitle}
      onClose={() => setDrawerState(null)}
      footer={<span>按当前统计周期与筛选汇总 · 最多展示前 50 款货品{canEdit ? "，更多可在「系统设置 › 货品细分映射」查看" : ""}</span>}
    >
      {drawerItem && <div className="data-table-wrap">{productTable(drawerItem.products, drawerItem.truncated)}</div>}
    </AnalyticsSlideDrawer>
  </>;
}

export default function SalesCategoryView({ identity, range, startDate, endDate, filters, onFiltersChange, onFilterOptionsChange }: { identity?: unknown; range?: string; startDate: string; endDate: string; filters: SalesSharedFilters; onFiltersChange: (filters: SalesSharedFilters) => void; onFilterOptionsChange?: (options: SalesSharedFilterOptions) => void }) {
  const userCannotViewCost = Boolean(identity && typeof identity === "object" && "canViewCost" in identity && (identity as { canViewCost?: unknown }).canViewCost === false);
  const [urlState, setUrlState] = useState<CategoryUrlState>(readCategoryUrl);
  const [tab, setTab] = useState<CategoryTab>(readCategoryTab);
  const filterScopeKey = JSON.stringify([range, startDate, endDate, filters]);
  const [pageScope, setPageScope] = useState(filterScopeKey);
  const [popStateHref, setPopStateHref] = useState("");
  const isPopStateSync = Boolean(popStateHref) && typeof window !== "undefined" && popStateHref === window.location.href;
  const effectivePage = (pageScope === filterScopeKey || isPopStateSync) ? urlState.page : 1;
  const sanitizedSortBy: CategorySortKey = userCannotViewCost && (urlState.sortBy === "grossMarginRate" || urlState.sortBy === "grossProfitCents")
    ? "netSalesCents"
    : urlState.sortBy;
  const effectiveUrlState = useMemo(
    () => (effectivePage === urlState.page && sanitizedSortBy === urlState.sortBy ? urlState : { ...urlState, page: effectivePage, sortBy: sanitizedSortBy }),
    [effectivePage, sanitizedSortBy, urlState],
  );
  const [result, setResult] = useState<{ key: string; payload: CategoryAnalysisResponse } | null>(null);
  const optionsScopeKey = JSON.stringify([range, startDate, endDate, identity]);
  const [retainedOptions, setRetainedOptions] = useState<{ key: string; options: CategoryAnalysisResponse["filterOptions"] } | null>(null);
  const requestKey = JSON.stringify([range, startDate, endDate, filters, effectiveUrlState]);
  const data = result?.key === requestKey ? result.payload : null;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryKey, setRetryKey] = useState(0);
  const [detailCategory, setDetailCategory] = useState<string | null>(null);
  const requestGenerationRef = useRef(0);
  const tabRef = useRef(tab);
  useEffect(() => { tabRef.current = tab; }, [tab]);

  useAiPageDetails("sales", {
    // The days the page really shows, so an answer covers the same ones.
    period: { startDate: data?.effectiveRange.startDate ?? startDate, endDate: data?.effectiveRange.endDate ?? endDate },
    filters: { dataset: "sales_category", query: filters.productQuery.trim(), platforms: filters.platforms, outletKeys: filters.outletKeys, channels: filters.channels, categories: detailCategory ? [detailCategory] : filters.categories },
  });


  const closeCategoryDetail = useCallback(() => {
    setDetailCategory(null);
  }, []);

  const updateUrlState = useCallback((patch: Partial<CategoryUrlState>, mode: "push" | "replace" = "push") => {
    const next = { ...effectiveUrlState, ...patch, page: patch.page ?? 1 };
    writeCategoryUrl(next, tab, mode);
    setPageScope(filterScopeKey);
    setUrlState(next);
  }, [effectiveUrlState, filterScopeKey, tab]);

  const selectTab = useCallback((next: CategoryTab) => {
    if (next === tab) return;
    writeCategoryUrl(effectiveUrlState, next, "push");
    setTab(next);
  }, [effectiveUrlState, tab]);

  useEffect(() => {
    if (isPopStateSync) {
      setPageScope(filterScopeKey);
      setPopStateHref("");
      return;
    }
    if (pageScope === filterScopeKey) return;
    setPageScope(filterScopeKey);
    if (urlState.page !== 1) {
      const next = { ...urlState, page: 1 };
      writeCategoryUrl(next, tab, "replace");
      setUrlState(next);
    }
  }, [filterScopeKey, isPopStateSync, pageScope, tab, urlState]);

  useEffect(() => {
    const onPopState = () => {
      setPopStateHref(window.location.href);
      setUrlState(readCategoryUrl());
      setTab(readCategoryTab());
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const generation = ++requestGenerationRef.current;
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || generation !== requestGenerationRef.current) return;
      setError("品类读取超时，请重试。"); setLoading(false); controller.abort();
    }, 30_000);
    void (async () => {
      setLoading(true);
      setError("");
      try {
        const query = new URLSearchParams({
          startDate,
          endDate,
          level: "1",
          granularity: effectiveUrlState.granularity,
          sortBy: effectiveUrlState.sortBy,
          direction: effectiveUrlState.direction,
          page: String(effectiveUrlState.page),
          pageSize: String(effectiveUrlState.pageSize),
        });
        if (range) query.set("range", range);
        filters.categories.forEach((value) => query.append("category", value));
        filters.channels.forEach((value) => query.append("channel", value));
        filters.platforms.forEach((value) => query.append("platform", value));
        filters.outletKeys.forEach((value) => query.append("outlet", value));
        if (filters.productQuery.trim()) query.append("productQuery", filters.productQuery.trim());
        const payload = await requestJson<CategoryAnalysisResponse>(`/api/sales/category-analysis?${query}`, { signal: controller.signal });
        if (controller.signal.aborted || generation !== requestGenerationRef.current) return;
        if (!validCategoryAnalysis(payload, { startDate, endDate, ...effectiveUrlState })) throw new Error("品类响应不完整，请重试。");
        setResult({ key: requestKey, payload });
        setRetainedOptions({ key: optionsScopeKey, options: payload.filterOptions });
        onFilterOptionsChange?.({ platforms: payload.filterOptions.platforms, shops: payload.filterOptions.outlets, categories: payload.filterOptions.categories });
      } catch (reason) {
        if (controller.signal.aborted || generation !== requestGenerationRef.current) return;
        const msg = reason instanceof Error ? reason.message : "暂时无法读取品类分析";
        if ((effectiveUrlState.sortBy === "grossMarginRate" || effectiveUrlState.sortBy === "grossProfitCents")
          && (msg.includes("无权") || msg.includes("403") || msg.includes("成本") || msg.includes("毛利"))) {
          const fallbackState = { ...effectiveUrlState, sortBy: "netSalesCents" as const, page: 1 };
          writeCategoryUrl(fallbackState, tabRef.current, "replace");
          setUrlState(fallbackState);
          return;
        }
        setError(msg);
      } finally {
        window.clearTimeout(timeout);
        if (!controller.signal.aborted && generation === requestGenerationRef.current) setLoading(false);
      }
    })();
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [range, endDate, filters.categories, filters.channels, filters.outletKeys, filters.platforms, filters.productQuery, retryKey, startDate, effectiveUrlState, requestKey, optionsScopeKey, onFilterOptionsChange]);

  const filterOptions = data?.filterOptions
    ?? (retainedOptions?.key === optionsScopeKey ? retainedOptions.options : { categories: [], channels: [], platforms: [], outlets: [], totals: { categories: 0, channels: 0, platforms: 0, outlets: 0 }, truncated: false, limit: 200 });
  const hasChannelFilter = filters.channels.length > 0;

  const workspaceSwitch = <div className="segmented" role="tablist" aria-label="品类分析工作区">{([["operations", "品类经营"], ["subdivision", "品类细分"]] as const).map(([key, label]) => <button type="button" key={key} role="tab" aria-selected={tab === key} className={tab === key ? "active" : ""} onClick={() => selectTab(key)}>{label}</button>)}</div>;
  const settingsPanel = (<section className="ar-ctx-bar category-workspace-bar" aria-label="品类分析设置">
      <div className="ar-ctx-left">
        {workspaceSwitch}
        <span className="ar-badge ar-badge-brand">一级品类（ERP主数据）</span>
        <span className="ar-ctx-meta">{startDate} 至 {endDate}{alignedPeriodNote(data)}</span>
        <span className="soft-tag">{data?.filtersApplied.dataScope.mode === "restricted" ? "已应用账号数据范围" : "全部授权范围"}</span>
      </div>
      <div className="ar-ctx-right">
        <div className="category-inline-filter">
          <MultiFilter label="渠道" values={filterOptions.channels} selected={filters.channels} onChange={(channels) => onFiltersChange({ ...filters, channels })} />
        </div>
        <div className="segmented category-granularity" role="group" aria-label="品类趋势统计粒度">{(["day", "week", "month"] as const).map((value) => <button key={value} type="button" className={urlState.granularity === value ? "active" : ""} onClick={() => updateUrlState({ granularity: value })}>{value === "day" ? "按日" : value === "week" ? "按周" : "按月"}</button>)}</div>
        {hasChannelFilter && <button type="button" className="secondary-button category-filter-reset" onClick={() => onFiltersChange({ ...filters, channels: [] })}>清空渠道</button>}
        <button type="button" className="row-action" disabled={loading} onClick={() => setRetryKey((value) => value + 1)}>刷新品类</button>
      </div>
      {(filterOptions.truncated || loading || error) && <div className={`category-filter-note ${error ? "error" : ""}`} role={error ? "alert" : "status"}>{error || (loading ? "正在读取当前范围，数据通过校验后显示。" : `筛选选项每类最多返回 ${filterOptions.limit} 个，当前已截断。`)}</div>}
    </section>);
  // The drawer totals must cover the same days as the table it was opened from.
  const detailPeriod = data?.effectiveRange ?? { startDate, endDate };
  const detailQuery = new URLSearchParams({ startDate: detailPeriod.startDate, endDate: detailPeriod.endDate, identityMode: "category" });
  if (range && range !== "custom") detailQuery.set("range", range);
  filters.channels.forEach(value => detailQuery.append("channel", value));
  filters.platforms.forEach(value => detailQuery.append("platform", value));
  filters.outletKeys.forEach(value => detailQuery.append("outlet", value));
  filters.categories.forEach(value => detailQuery.append("scopeCategory", value));
  if (filters.productQuery.trim()) detailQuery.set("productQuery", filters.productQuery.trim());
  const drawer = detailCategory && <SalesDetailDrawer target={{ kind: "category", category: detailCategory }}
    query={detailQuery.toString()} identity={identity} onClose={closeCategoryDetail} />;
  const withContent = (content: ReactNode) => <div className="sales-category-view ar-root">{settingsPanel}<StableReadContent owner={JSON.stringify([range, startDate, endDate])} identity={identity} pending={loading || !data} complete={Boolean(data)} error={Boolean(error)}>{content}</StableReadContent>{drawer}</div>;
  if (tab === "subdivision") return <div className="sales-category-view ar-root"><CategorySubdivisionTab identity={identity} range={range} startDate={startDate} endDate={endDate} filters={filters} onFiltersChange={onFiltersChange} channelOptions={filterOptions.channels} workspaceSwitch={workspaceSwitch} /></div>;
  if (!data) return withContent(<section className="panel data-state sales-data-state" role={error ? "alert" : "status"}>
    <strong>{error ? "品类分析加载失败" : "正在汇总品类经营数据"}</strong><p>{error || "正在按当前范围汇总销售、退款和毛利…"}</p>
    {error && <button className="secondary-button" onClick={() => setRetryKey((value) => value + 1)}>重新加载</button>}
  </section>);
  const summary = data.summary;
  const costHidden = Boolean(data.costHidden);
  const visibleColumns = costHidden
    ? sortableColumns.filter((column) => column.key !== "grossProfitCents" && column.key !== "grossMarginRate")
    : sortableColumns;
  const extraTopItems = data.structure.items.slice(6);
  const combinedOtherNetSalesCents = data.structure.otherNetSalesCents + extraTopItems.reduce((sum, item) => sum + item.netSalesCents, 0);
  const combinedOtherShareRate = Math.max(0, data.structure.otherShareRate + extraTopItems.reduce((sum, item) => sum + item.shareRate, 0));
  const mixSegments: CompositionSegment[] = [
    ...data.structure.items.slice(0, 6).map((item, idx) => ({
      key: item.category,
      label: item.category,
      value: Math.max(0, item.netSalesCents),
      shareRate: Math.max(0, item.shareRate),
      displayValue: `${formatCurrency(item.netSalesCents)}（${formatRate(item.shareRate)}）`,
      subText: !costHidden ? `毛利 ${formatRate(item.grossMarginRate ?? 0)}` : undefined,
      color: chartColorAt(idx),
    })),
    ...(combinedOtherShareRate > 0 ? [{
      key: "__other_cat__",
      label: extraTopItems.length > 0 ? `其余品类（含第7起）` : "其他品类",
      value: Math.max(0, combinedOtherNetSalesCents),
      shareRate: combinedOtherShareRate,
      displayValue: `${formatCurrency(combinedOtherNetSalesCents)}（${formatRate(combinedOtherShareRate)}）`,
      color: "#8aa394",
    }] : []),
  ];
  return withContent(<>
    <section className="category-kpi-grid">
      <article><span>品类净销售额（含配件）</span><strong>{formatCurrency(summary.netSalesCents)}</strong><small>销售额扣除退款，退款以负值参与</small></article>
      <article><span>正向销量</span><strong>{formatCount(summary.positiveQuantity)}</strong><small>仅数量大于 0 的销售行</small></article>
      <article><span>退货量 / 退款</span><strong>{formatCount(summary.returnQuantity)} <em>件</em></strong><small>{formatCurrency(summary.refundAmountCents)}</small></article>
      {!costHidden && <article><span>品类毛利额</span><strong>{formatCurrency(summary.grossProfitCents ?? 0)}</strong><small>毛利率 {formatRate(summary.grossMarginRate ?? 0)}</small></article>}
      <article className={data.uncategorized.visible ? "warning" : ""}><span>未分类商品</span><strong>{formatCount(data.uncategorized.productCount)}</strong><small>{formatCurrency(data.uncategorized.netSalesCents)} · 占 {formatRate(data.uncategorized.shareRate)}</small></article>
    </section>

    {data.uncategorized.visible && <section className="category-unclassified-notice" role="note"><span>!</span><div><strong>存在未匹配品类的商品</strong><p>{formatCount(data.uncategorized.productCount)} 个商品未在 ERP 商品主数据或销售明细中找到品类，已统一归入“未分类”并参与总计、贡献率、趋势和明细核对。</p></div></section>}

    {summary.categoryCount === 0 ? <section className="panel data-state" role="status"><span className="state-symbol">∅</span><strong>当前筛选没有品类销售数据</strong><p>可清空筛选或切换顶部统计周期；系统不会用模拟数据填充空结果。</p></section> : <>
      <section className="ar-split-main">
        <article className="ar-panel category-structure-panel">
          <div className="category-section-heading">
            <div>
              <h2>{costHidden ? "品类结构与销售排行" : "品类结构与毛利排行"}</h2>
              <p>合并占比与净额排行（合计贡献率 {formatRate(data.structure.contributionRateTotal)}），点击品类行可打开下钻抽屉</p>
            </div>
          </div>
          <div style={{ marginTop: 10 }}>
            <CompositionStackBar segments={mixSegments} compact showLegend={false} ariaLabel="品类净销售额构成条" />
          </div>
          <div className="category-structure-list">
            {data.structure.items.map((item, index) => (
              <div
                key={item.category}
                className="category-merged-row"
                role="button"
                tabIndex={0}
                onClick={() => setDetailCategory(item.category)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    setDetailCategory(item.category);
                  }
                }}
              >
                <span className={`table-rank ${index < 3 ? `top-${index + 1}` : ""}`}>{item.rank}</span>
                <div>
                  <strong>{item.category}</strong>
                  <small>
                    {formatCurrency(item.netSalesCents)} · {formatRate(item.shareRate)}
                    {!costHidden ? ` · 毛利 ${formatRate(item.grossMarginRate ?? 0)}` : ""}
                  </small>
                  <i><b style={{ width: `${Math.max(0, Math.min(100, item.shareRate * 100))}%`, background: chartColorAt(index) }} /></i>
                </div>
              </div>
            ))}
            {data.structure.otherNetSalesCents !== 0 && (
              <div>
                <span className="table-rank">+</span>
                <div>
                  <strong>其他品类</strong>
                  <small>{formatCurrency(data.structure.otherNetSalesCents)} · {formatRate(data.structure.otherShareRate)}</small>
                  <i><b style={{ width: `${Math.max(0, Math.min(100, data.structure.otherShareRate * 100))}%`, background: "#8aa394" }} /></i>
                </div>
              </div>
            )}
          </div>
        </article>
        <CategoryTrend data={data} />
      </section>
      <section className="panel table-panel category-detail-panel">
        <div className="table-toolbar"><div className="title-with-hint"><h2>品类经营明细</h2><HintBadge content="同比为去年同期净销售额变化；环比上周按截止日近 7 天对比此前 7 天；退货率按退款金额 ÷ 正向销售额计算。" label="品类经营明细说明" /></div><span className="soft-tag">显示 {formatCount(data.details.pagination.returned)} / {formatCount(data.details.pagination.total)}{data.details.pagination.truncated ? " · 后续页未加载" : ""}</span></div>
        <div className="data-table-wrap"><table className="data-table category-detail-table"><thead><tr><th>排名</th><th>品类</th>{visibleColumns.map((column) => <th key={column.key}><button type="button" onClick={() => updateUrlState({ sortBy: column.key, direction: urlState.sortBy === column.key && urlState.direction === "desc" ? "asc" : "desc" })}>{column.label}{urlState.sortBy === column.key ? (urlState.direction === "desc" ? " ↓" : " ↑") : ""}</button></th>)}<th>品类趋势</th><th>详情</th></tr></thead><tbody>{data.details.items.map((item, index) => <tr key={item.category} {...detailRowProps(() => setDetailCategory(item.category))}><td>{(data.details.pagination.page - 1) * data.details.pagination.pageSize + index + 1}</td><td><strong>{item.category}</strong><span className="sales-detail-chevron" aria-hidden="true">›</span>{item.category === "未分类" && <small className="category-unclassified-tag">需补充映射</small>}</td><td><strong>{formatCurrency(item.netSalesCents)}</strong></td><td>{formatRate(item.shareRate)}</td><td>{formatCount(item.netQuantity)}</td><td>{formatRate(item.refundRate)}</td><td>{formatCurrency(item.refundAmountCents)}</td>{!costHidden && <><td>{formatCurrency(item.grossProfitCents ?? 0)}</td><td className={(item.grossMarginRate ?? 0) < 0 ? "orange-text" : "green-text"}>{formatRate(item.grossMarginRate ?? 0)}</td></>}<td className={comparisonTone(item.yearOverYearRate)} title={`去年同期 ${formatCurrency(item.yearAgoNetSalesCents)}`}>{formatComparison(item.yearOverYearRate)}</td><td className={comparisonTone(item.weekOverWeekRate)} title={`近7天 ${formatCurrency(item.currentWeekNetSalesCents)}；此前7天 ${formatCurrency(item.previousWeekNetSalesCents)}`}>{formatComparison(item.weekOverWeekRate)}</td><td><CategoryDetailTrend item={item} /></td><td><button type="button" className="category-detail-button" onClick={(event) => { event.stopPropagation(); setDetailCategory(item.category); }}>查看详情</button></td></tr>)}</tbody></table></div>
        <footer className="category-pagination"><span>第 {data.details.pagination.page} 页 · 每页 {data.details.pagination.pageSize} 条</span><div><button type="button" disabled={effectiveUrlState.page <= 1 || loading} onClick={() => updateUrlState({ page: Math.max(1, effectiveUrlState.page - 1) })}>上一页</button><button type="button" disabled={!data.details.pagination.truncated || loading} onClick={() => updateUrlState({ page: effectiveUrlState.page + 1 })}>下一页</button></div></footer>
      </section>
    </>}
    <section className="category-source-note"><strong>数据来源与口径</strong><span>品类：ERP 商品主数据优先，销售明细品类兜底，以商品编码关联；未命中归“未分类”。</span><span>销售：吉客云销售单明细账，排除“刷刷仓”；净销售额含配件；净销量与客单价沿用销售总览口径，排除配件、赠品配件、补差价专用和销售行未分类，退货率 = 退款金额 / 正向销售额。</span><span>同比：{data.comparisonPeriods.yearAgo.startDate} 至 {data.comparisonPeriods.yearAgo.endDate}；环比上周：近 7 天 {data.comparisonPeriods.weekOverWeek.current.startDate} 至 {data.comparisonPeriods.weekOverWeek.current.endDate}，对比此前 7 天 {data.comparisonPeriods.weekOverWeek.previous.startDate} 至 {data.comparisonPeriods.weekOverWeek.previous.endDate}。</span><span>品类趋势：按当前{data.details.trend.granularity === "day" ? "日" : data.details.trend.granularity === "week" ? "周" : "月"}粒度展示最近 {data.details.trend.periodLimit} 个有数据周期；数据截止 {data.dataCutoffDate ?? "暂无"}。</span></section>
  </>);
}
