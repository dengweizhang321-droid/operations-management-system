"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { insightBudget, type MetricComparison, type MetricValue } from "@/lib/netshop/insights-contract";
import { resolveNetshopPeriods } from "@/lib/netshop/periods";
import { shanghaiIsoToday } from "../../module-view-shared";
import StatisticalPeriodPicker from "../../statistical-period-picker";
import { comparisonMetricKeys as publicComparisonMetricKeys, type ComparisonPresentationPrefs } from "../../shell/shop-comparison-prefs";
import { SearchableMultiSelect } from "../../ui/searchable-select";
import type { NetshopColumnProps } from "../shared/module-slots";
import { InsightListPagination, InsightReadState, InsightSourceCoverage } from "../shared/components";
import { InsightReadError, useScopedRead } from "../shared/request-state";
import {
  NETSHOP_SERIES_PALETTE,
  NetshopDeltaPill,
  NetshopHorizontalBars,
  NetshopMultiSeriesChart,
  NetshopScopePopover,
  NetshopStackedShareBar,
  type NetshopMultiSeriesItem,
  type NetshopShareSegment,
} from "../shared/redesign-primitives";
import { DashboardGridSkeleton } from "../../ui/skeleton";
import {
  comparisonSorts,
  defaultComparisonScope,
  type ComparisonCategory,
  type ComparisonIntent,
  type ComparisonMetric,
  type ComparisonMetricKey,
  type ComparisonPrefs,
  type ComparisonResponse,
  type ComparisonRow,
} from "./contract";
import { loadComparisonInsights } from "./data";
import { comparisonMetricLabels, comparisonObjectLabel, comparisonReason } from "./ComparisonPrimitives";
import { formatComparisonMetric } from "./ComparisonFormatting";
import "./comparison.css";

const PLATFORM_METRIC_KEYS: readonly ComparisonMetricKey[] = [
  "payment",
  "quantity",
  "visitors",
  "customers",
  "conversion",
  "visitorValue",
  "transactionOrders",
  "spend",
  "attributedPayment",
  "roas",
  "ctr",
  "cpc",
  "spendRate",
];

const QUICK_TREND_METRICS: ReadonlyArray<{ key: ComparisonMetricKey; label: string }> = [
  { key: "payment", label: "成交额" },
  { key: "conversion", label: "转化率" },
  { key: "visitors", label: "访客累计" },
  { key: "spend", label: "推广花费" },
  { key: "roas", label: "推广 ROI" },
];

const DEFAULT_COLUMNS: ComparisonMetricKey[] = [
  "payment",
  "quantity",
  "visitors",
  "conversion",
  "visitorValue",
  "spend",
  "spendRate",
  "roas",
];

const defaultPrefs: ComparisonPrefs = {
  schemaVersion: "comparison-ui-v1",
  metricKey: "payment",
  chartObjectKeys: [],
  columnKeys: DEFAULT_COLUMNS,
  sort: "value_desc",
};

const sortLabels: Record<(typeof comparisonSorts)[number], string> = {
  value_desc: "本期从高到低",
  value_asc: "本期从低到高",
  growth_desc: "增长贡献优先",
  decline_desc: "下降拖累优先",
  name_asc: "对象名称排序",
};

/** Business intent stays in the shared shell URL. Display preferences use its account-bound history. */
export function buildComparisonQuery(
  props: Pick<NetshopColumnProps, "startDate" | "endDate" | "periodKind" | "context">,
  intent: ComparisonIntent,
  prefs: ComparisonPrefs,
) {
  const { context } = props;
  const { selectedBaseline, ...comparisonScope } = intent;
  const query = new URLSearchParams({
    startDate: props.startDate,
    endDate: props.endDate,
    periodKind: props.periodKind,
    dimension: context.dimension,
    comparisonScope: JSON.stringify(comparisonScope),
    selectedBaseline: JSON.stringify(selectedBaseline),
    chartObjectKeys: JSON.stringify(prefs.chartObjectKeys),
    metricKey: prefs.metricKey,
    trendGrain: context.grain,
    page: String(context.page),
    pageSize: String(context.pageSize),
    sort: prefs.sort,
  });
  (context.platforms.length ? context.platforms : ["京东", "天猫"]).forEach((platform) =>
    query.append("platform", platform),
  );
  context.outlets.forEach((outlet) => query.append("outlet", outlet));
  return query;
}

function metricNumeric(metric: ComparisonMetric | null | undefined): number | null {
  if (!metric || metric.value === null || !Number.isFinite(metric.value)) return null;
  if (metric.status !== "available" && metric.status !== "partial") return null;
  return metric.value;
}

function indexedValue(metric: ComparisonMetric, basis: ComparisonMetric): number | null {
  const cur = metricNumeric(metric);
  const base = metricNumeric(basis);
  if (cur === null || base === null || base <= 0) return null;
  return (cur / base) * 100;
}

function fmtCmpValue(value: number | null, unit: MetricValue["unit"] | "CNY_CENT_PER_COUNT" | "INDEX"): string {
  if (value === null || !Number.isFinite(value)) return "—";
  if (unit === "INDEX") return value.toFixed(1);
  if (unit === "CNY_CENT" || unit === "CNY_CENT_PER_COUNT") {
    const yuan = value / 100;
    if (Math.abs(yuan) >= 10000) {
      return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
    }
    return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (unit === "RATIO") return `${(value * 100).toFixed(2)}%`;
  if (unit === "MULTIPLE") return `${value.toFixed(2)}x`;
  return Math.round(value).toLocaleString("zh-CN");
}

function fmtCmpAxis(value: number, unit: MetricValue["unit"] | "CNY_CENT_PER_COUNT" | "INDEX"): string {
  if (unit === "INDEX") return value.toFixed(0);
  if (unit === "CNY_CENT" || unit === "CNY_CENT_PER_COUNT") {
    const yuan = value / 100;
    if (Math.abs(yuan) >= 10000) return `${(yuan / 10000).toFixed(1)}万`;
    return yuan.toFixed(0);
  }
  if (unit === "RATIO") return `${(value * 100).toFixed(1)}%`;
  if (unit === "MULTIPLE") return `${value.toFixed(1)}x`;
  return Math.round(value).toLocaleString("zh-CN");
}

function fmtCnyCompact(cents: number | null): string {
  if (cents === null || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) {
    return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
  }
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function deltaFromComparison(c: MetricComparison | null | undefined): { value: number | null; kind: "ratio" | "points" } {
  if (!c || c.status !== "available" || c.value === null) return { value: null, kind: "ratio" };
  return { value: c.value, kind: c.method === "percentage_points" ? "points" : "ratio" };
}

/** Pure-platform Channel & Store Comparison (New Plan A — zero ERP / zero Finance). */
export default function ComparisonColumn(props: NetshopColumnProps) {
  const context = props.context;
  const change = props.onContextChange;
  const drill = props.onDrill;

  // Enforce pure-platform metricSource in UI (never query/render ERP in 网店分析)
  const rawIntent = context.comparisonIntent ?? {
    ...defaultComparisonScope,
    mode: "platform" as const,
    selectedBaseline: { kind: "previous" as const },
  };
  const intent: ComparisonIntent = { ...rawIntent, metricSource: "platform" };

  const savedPrefs = context.comparisonPrefs ?? defaultPrefs;
  const validMetricKey: ComparisonMetricKey = PLATFORM_METRIC_KEYS.includes(savedPrefs.metricKey as ComparisonMetricKey)
    ? (savedPrefs.metricKey as ComparisonMetricKey)
    : "payment";
  const validColumns = savedPrefs.columnKeys.filter((k): k is ComparisonMetricKey =>
    PLATFORM_METRIC_KEYS.includes(k as ComparisonMetricKey),
  );
  const prefs: ComparisonPrefs = {
    ...savedPrefs,
    metricKey: validMetricKey,
    columnKeys: validColumns.length ? validColumns : DEFAULT_COLUMNS,
  };

  const [dateOpen, setDateOpen] = useState<"current" | "baseline" | null>(null);
  const [indexed, setIndexed] = useState(false);
  const [trendPeriod, setTrendPeriod] = useState<"current" | "baseline">("current");
  const [structureTab, setStructureTab] = useState<"priceBands" | "categories" | "distribution">("priceBands");
  const [structurePeriod, setStructurePeriod] = useState<"current" | "baseline">("current");
  const [showBaselineValues, setShowBaselineValues] = useState(true);
  const [colMenuOpen, setColMenuOpen] = useState(false);
  const dateContainerRef = useRef<HTMLDivElement>(null);
  const colMenuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!dateOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!dateContainerRef.current?.contains(e.target as Node)) setDateOpen(null);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDateOpen(null);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [dateOpen]);

  useEffect(() => {
    if (!colMenuOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!colMenuRef.current?.contains(e.target as Node)) setColMenuOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setColMenuOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [colMenuOpen]);

  const serialized = String(buildComparisonQuery(props, intent, prefs));
  const principal = JSON.stringify([
    props.currentUser?.email ?? "edge-local",
    props.currentUser?.role ?? "edge-local",
    props.currentUser?.scopeRestricted ?? false,
  ]);
  const family = new URLSearchParams(serialized);
  family.delete("page");
  const familyKey = `${principal}:${family}`;
  const readKey = `${principal}:${serialized}`;
  const token = useRef<{ key: string; snapshotToken: string; sectionToken: string } | null>(null);

  const load = useCallback(
    async (signal: AbortSignal) => {
      for (let attempt = 0; attempt < insightBudget.attempts; attempt++) {
        const next = new URLSearchParams(serialized);
        if (token.current?.key === familyKey) {
          next.set("snapshotToken", token.current.snapshotToken);
          next.set("sectionToken", token.current.sectionToken);
        }
        try {
          const response = await loadComparisonInsights(next, signal);
          if (!signal.aborted) {
            token.current = {
              key: familyKey,
              snapshotToken: response.currentContext.snapshotToken,
              sectionToken: response.sectionToken,
            };
          }
          return response;
        } catch (error) {
          if (signal.aborted) throw error;
          token.current = null;
          if (error instanceof InsightReadError && error.code.endsWith("revision_changed") && attempt + 1 < insightBudget.attempts) {
            continue;
          }
          throw error;
        }
      }
      throw new InsightReadError("comparison_revision_changed", "比较来源版本持续变化，请重新读取");
    },
    [familyKey, serialized],
  );

  const read = useScopedRead<ComparisonResponse>(readKey, load, undefined, {
    retainKey: principal,
    cache: { principalKey: principal, namespace: "netshop-comparison", scopeKey: serialized },
  });
  const data = read.data;

  const publicPrefs = (value: ComparisonPrefs): ComparisonPresentationPrefs => ({
    ...value,
    metricKey: publicComparisonMetricKeys.find((key) => key === value.metricKey) ?? "payment",
  });
  const applyIntent = (patch: Partial<ComparisonIntent>) =>
    change({ comparisonIntent: { ...intent, ...patch, metricSource: "platform" }, page: 1 });
  const applyPrefs = (patch: Partial<ComparisonPrefs>, resetPage = true) =>
    change({ comparisonPrefs: publicPrefs({ ...prefs, ...patch }), ...(resetPage ? { page: 1 } : {}) });

  const today = shanghaiIsoToday();
  const maxDate = props.endDate > today ? props.endDate : today;
  const defaultMinDate = `${Number(today.slice(0, 4)) - 1}-01-01`;
  const minimumDate = props.startDate < defaultMinDate ? props.startDate : defaultMinDate;

  const localPeriods = useMemo(() => {
    try {
      return resolveNetshopPeriods(props.startDate, props.endDate, props.periodKind);
    } catch {
      return null;
    }
  }, [props.startDate, props.endDate, props.periodKind]);

  const baselineWindow =
    data?.baselineContext.periods.current ??
    (intent.selectedBaseline.kind === "custom"
      ? intent.selectedBaseline
      : intent.selectedBaseline.kind === "yearAgo"
        ? localPeriods?.yearAgo
        : localPeriods?.previous);

  const population = data?.sections.comparability.items ?? [];
  const selectedChartKeys = data?.chartObjectKeys ?? prefs.chartObjectKeys;
  const shopOptions = [
    ...new Set([
      ...(data?.currentContext.effectiveScope.shopKeys ?? []),
      ...(data?.baselineContext.effectiveScope.shopKeys ?? []),
      ...context.outlets,
    ]),
  ];

  const categories =
    data?.sections.structure.categoryOptions.filter(
      (item) => item.status === "label_only" && item.platform && item.sourceId && item.label && item.version,
    ) ?? [];
  const categorySelections: ComparisonCategory[] = [
    { mode: "all" },
    { mode: "unknown" },
    ...categories.map((item) => ({
      mode: "label_only" as const,
      platform: item.platform!,
      sourceId: item.sourceId!,
      label: item.label!,
      evidenceVersion: item.version!,
    })),
  ];
  const selectedCategory = JSON.stringify(
    intent.category.mode === "label_only"
      ? {
          mode: "label_only",
          platform: intent.category.platform,
          sourceId: intent.category.sourceId,
          label: intent.category.label,
          evidenceVersion: intent.category.evidenceVersion,
        }
      : { mode: intent.category.mode },
  );

  const objectLabel = (key: string) => {
    const row = population.find((item) => item.objectKey === key);
    return row ? comparisonObjectLabel(row) : key;
  };

  const onObjectClick = (row: ComparisonRow) => {
    if (row.kind === "platform") {
      change({
        platforms: [row.platform],
        outlets: context.outlets.filter((key) => key.startsWith(`${row.platform}\u001f`)),
        comparisonIntent: {
          ...intent,
          mode: "shop",
          category:
            intent.category.mode === "label_only" && intent.category.platform !== row.platform
              ? { mode: "all" }
              : intent.category,
        },
        comparisonPrefs: publicPrefs({ ...prefs, chartObjectKeys: [] }),
        page: 1,
      });
    } else {
      drill("analysis", null, "", { platforms: [row.platform], outlets: row.shopKeys });
    }
  };

  const scaleRows = data?.sections.scale.items ?? [];
  const canIndex = data?.sections.trends.items.some((item) => item.indexBasis.status === "available") ?? false;
  const showIndex = indexed && canIndex;

  // Build 100% Stacked Share Bar segments from current page/full objects
  const shareSegments: NetshopShareSegment[] = scaleRows
    .filter((row) => {
      const v = metricNumeric(row.current.payment);
      return v !== null && v > 0;
    })
    .slice(0, 6)
    .map((row, idx) => ({
      key: row.objectKey,
      label: comparisonObjectLabel(row),
      value: metricNumeric(row.current.payment) ?? 0,
      amountText: fmtCnyCompact(metricNumeric(row.current.payment)),
      color: NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length],
      onClick: () => onObjectClick(row),
    }));

  // Build Multi-Series Trend Chart items
  const trendUnit: MetricValue["unit"] | "CNY_CENT_PER_COUNT" | "INDEX" = showIndex
    ? "INDEX"
    : (data?.sections.trends.items
        .flatMap((it) => it[trendPeriod])
        .find((pt) => metricNumeric(pt.metric) !== null)?.metric.unit as
        | MetricValue["unit"]
        | "CNY_CENT_PER_COUNT"
        | undefined) ?? "CNY_CENT";

  const multiSeriesItems: NetshopMultiSeriesItem[] = (data?.sections.trends.items ?? []).flatMap((item, idx) => {
    if (showIndex && item.indexBasis.status !== "available") return [];
    const pts = item[trendPeriod].map((pt) => ({
      label: pt.date,
      value: showIndex ? indexedValue(pt.metric, item.indexBasis[trendPeriod]) : metricNumeric(pt.metric),
    }));
    return [
      {
        key: `${item.objectKey}:${trendPeriod}`,
        label: objectLabel(item.objectKey),
        color: NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length],
        points: pts,
      },
    ];
  });

  // Build grouped Price Bands / Category structure comparison across objects
  const structureItems = data?.sections.structure.items ?? [];
  const groupedBuckets = (() => {
    if (structureTab === "distribution") return [];
    const bucketNames: string[] = [];
    const seen = new Set<string>();
    const objectPayTotals = new Map<string, number>();
    structureItems.forEach((item) => {
      const list = structureTab === "priceBands" ? item[structurePeriod].priceBands : item[structurePeriod].categories;
      const sumPay = list.reduce((acc, b) => acc + Math.max(0, metricNumeric(b.payment) ?? 0), 0);
      objectPayTotals.set(item.objectKey, sumPay);
      list.slice(0, 8).forEach((b) => {
        if (!seen.has(b.label)) {
          seen.add(b.label);
          bucketNames.push(b.label);
        }
      });
    });
    const built = bucketNames.slice(0, 8).map((bucketLabel) => {
      let maxPay = 0;
      const entries = structureItems.map((item, idx) => {
        const list = structureTab === "priceBands" ? item[structurePeriod].priceBands : item[structurePeriod].categories;
        const found = list.find((b) => b.label === bucketLabel);
        const share = found ? metricNumeric(found.share) : null;
        const pay = found ? metricNumeric(found.payment) : null;
        if (pay !== null && pay > maxPay) maxPay = pay;
        const totalPay = objectPayTotals.get(item.objectKey) ?? 0;
        const fallbackRatio = share === null && pay !== null && pay > 0 && totalPay > 0 ? pay / totalPay : 0;
        const payText = fmtCnyCompact(pay);
        const barRatio = share !== null ? share : fallbackRatio;
        const displayText = share !== null ? `${(share * 100).toFixed(1)}%` : pay !== null && pay > 0 ? payText : "—";
        const tooltip =
          share !== null
            ? `${payText}（占比 ${(share * 100).toFixed(1)}%）`
            : pay !== null && pay > 0 && totalPay > 0
              ? `已覆盖成交 ${payText}（约占已覆盖 ${((pay / totalPay) * 100).toFixed(1)}%）`
              : payText;
        return {
          objectKey: item.objectKey,
          objectName: objectLabel(item.objectKey),
          color: NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length],
          barRatio,
          displayText,
          tooltip,
        };
      });
      return { label: bucketLabel, maxPay, entries };
    });
    return built.sort((a, b) => {
      const aUnknown = a.label.includes("未知") ? 1 : 0;
      const bUnknown = b.label.includes("未知") ? 1 : 0;
      if (aUnknown !== bUnknown) return aUnknown - bUnknown;
      return b.maxPay - a.maxPay;
    });
  })();

  const pagination = data?.sections.scale.pagination;
  const activeCols = prefs.columnKeys.filter((k): k is ComparisonMetricKey =>
    PLATFORM_METRIC_KEYS.includes(k as ComparisonMetricKey),
  );

  return (
    <div className="netshop-comparison nr-root" data-column="comparison">
      {/* 1. Single-row Top Context Bar */}
      <section className="nr-context-bar" aria-label="平台对比筛选条件">
        <div className="nr-context-title">
          <h1>平台对比</h1>
          <span className="nr-context-badge">纯平台口径</span>
        </div>

        <div className="nr-seg" role="tablist" aria-label="对比模式">
          <button
            type="button"
            role="tab"
            aria-selected={intent.mode === "platform"}
            onClick={() =>
              change({
                outlets: [],
                comparisonIntent: { ...intent, mode: "platform" },
                comparisonPrefs: publicPrefs({ ...prefs, chartObjectKeys: [] }),
                page: 1,
              })
            }
          >
            平台对比
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={intent.mode === "shop"}
            onClick={() =>
              change({
                comparisonIntent: { ...intent, mode: "shop" },
                comparisonPrefs: publicPrefs({ ...prefs, chartObjectKeys: [] }),
                page: 1,
              })
            }
          >
            店铺对比
          </button>
        </div>

        <div className="nr-control-group">
          <SearchableMultiSelect
            values={context.platforms}
            options={[
              { value: "京东", label: "京东" },
              { value: "天猫", label: "天猫" },
            ]}
            ariaLabel="对比平台"
            allLabel="全部平台"
            onChange={(values) =>
              change({
                platforms: values.filter((v): v is "京东" | "天猫" => v === "京东" || v === "天猫"),
                outlets:
                  intent.mode === "platform"
                    ? []
                    : context.outlets.filter((key) => !values.length || values.includes(key.split("\u001f")[0])),
                dimension: !values.length || values.includes("天猫") ? "spu" : context.dimension,
                comparisonIntent: { ...intent, category: { mode: "all" } },
                comparisonPrefs: publicPrefs({ ...prefs, chartObjectKeys: [] }),
                page: 1,
              })
            }
          />
          {intent.mode === "shop" && (
            <SearchableMultiSelect
              values={context.outlets}
              options={shopOptions.map((value) => ({ value, label: value.replace("\u001f", " · ") }))}
              ariaLabel="对比店铺"
              allLabel="全部店铺"
              maxSelections={50}
              onChange={(outlets) =>
                change({ outlets, comparisonPrefs: publicPrefs({ ...prefs, chartObjectKeys: [] }), page: 1 })
              }
            />
          )}
        </div>

        <div className="nr-control-group" ref={dateContainerRef}>
          <div className="nr-date-wrap date-selector">
            <button
              type="button"
              className="nr-date-btn"
              aria-label="选择对比本期"
              aria-expanded={dateOpen === "current"}
              disabled={!props.onApplyPeriod}
              onClick={() => setDateOpen((v) => (v === "current" ? null : "current"))}
            >
              本期 {props.startDate} — {props.endDate} ▾
            </button>
            {dateOpen === "current" && props.onApplyPeriod && (
              <StatisticalPeriodPicker
                minDate={minimumDate}
                maxDate={maxDate}
                startDate={props.startDate}
                endDate={props.endDate}
                periodIntent={
                  props.periodKind === "rolling" || props.periodKind === "quarter"
                    ? props.periodKind
                    : undefined
                }
                onCancel={() => setDateOpen(null)}
                onApply={(start, end, periodIntent) => {
                  setDateOpen(null);
                  props.onApplyPeriod?.(start, end, periodIntent);
                }}
              />
            )}
          </div>

          <select
            className="nr-select"
            aria-label="对比基期规则"
            value={intent.selectedBaseline.kind}
            onChange={(event) => {
              const kind = event.target.value;
              if (kind === "custom") setDateOpen("baseline");
              else {
                setDateOpen(null);
                applyIntent({ selectedBaseline: { kind: kind === "yearAgo" ? "yearAgo" : "previous" } });
              }
            }}
          >
            <option value="previous">对比环比前期</option>
            <option value="yearAgo">对比去年同期</option>
            <option value="custom">自定义基期</option>
          </select>

          {intent.selectedBaseline.kind === "custom" && baselineWindow && (
            <div className="nr-date-wrap date-selector">
              <button
                type="button"
                className="nr-date-btn"
                aria-label="选择对比独立基期"
                aria-expanded={dateOpen === "baseline"}
                onClick={() => setDateOpen((v) => (v === "baseline" ? null : "baseline"))}
              >
                基期 {baselineWindow.startDate} — {baselineWindow.endDate} ▾
              </button>
              {dateOpen === "baseline" && (
                <StatisticalPeriodPicker
                  minDate={minimumDate < baselineWindow.startDate ? minimumDate : baselineWindow.startDate}
                  maxDate={baselineWindow.endDate > maxDate ? baselineWindow.endDate : maxDate}
                  startDate={baselineWindow.startDate}
                  endDate={baselineWindow.endDate}
                  onCancel={() => setDateOpen(null)}
                  onApply={(startDate, endDate) => {
                    setDateOpen(null);
                    applyIntent({ selectedBaseline: { kind: "custom", startDate, endDate } });
                  }}
                />
              )}
            </div>
          )}
        </div>

        <select
          className="nr-select"
          aria-label="对比分类"
          value={selectedCategory}
          onChange={(event) => {
            const cat = categorySelections.find((item) => JSON.stringify(item) === event.target.value);
            if (cat) applyIntent({ category: cat });
          }}
        >
          <option value={JSON.stringify({ mode: "all" })}>全部来源类目</option>
          <option value={JSON.stringify({ mode: "unknown" })}>未知来源类目</option>
          {categories.map((item) => (
            <option
              key={`${item.platform}:${item.sourceId}:${item.label}:${item.version}`}
              value={JSON.stringify({
                mode: "label_only",
                platform: item.platform,
                sourceId: item.sourceId,
                label: item.label,
                evidenceVersion: item.version,
              })}
            >
              {item.platform} · {item.label}
            </option>
          ))}
        </select>

        <div className="nr-context-spacer">
          {context.returnTo && (
            <button type="button" className="nr-btn" onClick={props.onReturn}>
              ← 返回原范围
            </button>
          )}
          {(() => {
            const latestCutoff = (data?.currentContext.freshness ?? [])
              .map((f) => f.dataThrough)
              .filter((d): d is string => Boolean(d))
              .sort()[0] ?? null;
            return latestCutoff && props.endDate > latestCutoff && props.startDate <= latestCutoff && props.onApplyPeriod ? (
              <button
                type="button"
                className="nr-btn"
                data-tone="brand"
                title={`当前所选截止日 ${props.endDate} 晚于最新数据日 ${latestCutoff}，对齐后可恢复完整可比资格与比率`}
                onClick={() => props.onApplyPeriod?.(props.startDate, latestCutoff)}
              >
                数据截至 {latestCutoff.slice(5)} · 对齐
              </button>
            ) : null;
          })()}
          <button type="button" className="nr-btn" onClick={read.refresh}>
            ↻ 刷新
          </button>
          <NetshopScopePopover label="平台口径" title="平台对比 · 纯平台口径与可比资格">
            {data ? (
              <>
                <div className="nr-popover-section">
                  <h4>两期范围</h4>
                  <div className="nr-popover-kv">
                    <span>本期</span>
                    <strong>
                      {data.currentContext.periods.current.startDate} — {data.currentContext.periods.current.endDate} (
                      {data.currentContext.periods.current.days}天)
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>基期</span>
                    <strong>
                      {data.baselineContext.periods.current.startDate} — {data.baselineContext.periods.current.endDate} (
                      {data.baselineContext.periods.current.days}天)
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>完整可比对象</span>
                    <strong>
                      {data.sections.comparability.counts.comparable} / {data.sections.comparability.counts.candidates}
                    </strong>
                  </div>
                </div>
                <div className="nr-popover-section">
                  <h4>覆盖筛选</h4>
                  <select
                    className="nr-select"
                    aria-label="对比覆盖状态"
                    value={intent.coverageFilter}
                    onChange={(event) =>
                      applyIntent({
                        coverageFilter:
                          event.target.value === "complete"
                            ? "complete"
                            : event.target.value === "partial"
                              ? "partial"
                              : "all",
                      })
                    }
                  >
                    <option value="all">全部对象（标明可比资格）</option>
                    <option value="complete">仅两期完整覆盖</option>
                    <option value="partial">仅部分覆盖</option>
                  </select>
                </div>
                <div className="nr-popover-section">
                  <h4>逐源覆盖</h4>
                  {Object.entries(data.currentContext.coverageBySource)
                    .filter(([k]) => k.endsWith(":current"))
                    .map(([k, cov]) => (
                      <InsightSourceCoverage key={k} coverage={cov} label={k.replace(/:current$/, "")} />
                    ))}
                </div>
                <div className="nr-popover-section">
                  <h4>纯平台对比说明（不含财务 / ERP）</h4>
                  <ul className="nr-popover-list">
                    <li>比率（转化率、费率、ROAS）按拥有方合计分子分母计算，不直接平均店铺比率。</li>
                    <li>京东与天猫访客口径存在差异，跨平台看规模/转化变化趋势更具参考价值。</li>
                    <li>价格带按本期成交均价划分，类目为各平台原始来源标签。</li>
                  </ul>
                </div>
              </>
            ) : (
              <p style={{ fontSize: 12, color: "#6e7e74" }}>等待对比数据就绪…</p>
            )}
          </NetshopScopePopover>
        </div>
      </section>

      {intent.mode === "platform" && context.outlets.length > 0 && (
        <div className="nr-alert-banner" role="status">
          <span>
            当前沿用了前序页面的店铺筛选（仅含 {context.outlets.length} 家店），平台对比将只汇总已选店铺；多平台同时对比时请先恢复全店。
          </span>
          <button type="button" className="nr-btn" onClick={() => change({ outlets: [], page: 1 })}>
            恢复全平台全部店铺
          </button>
        </div>
      )}

      {intent.category.mode !== "all" && (
        <div className="nr-alert-banner" role="status">
          当前按本期来源类目标签筛选商品集合（非跨平台统一官方类目字典）。
          <button type="button" className="nr-btn" onClick={() => applyIntent({ category: { mode: "all" } })}>
            恢复全部类目
          </button>
        </div>
      )}

      {!data ? (
        read.status === "loading" ? (
          <DashboardGridSkeleton
            title="正在读取纯平台对比数据"
            note="核验平台/店铺两期覆盖、走势序列与价格带/类目结构…"
            kpiCount={4}
            tableRows={5}
            showChart
          />
        ) : (
          <InsightReadState status={read.status} error={read.error} onRetry={read.refresh} />
        )
      ) : (
        <>
          {/* 2. 100% Stacked Channel/Object Composition Bar */}
          <section className="nr-card">
            <header className="nr-card-head">
              <div>
                <h2>{intent.mode === "platform" ? "平台成交占比构成" : "核心店铺成交占比构成"}</h2>
                <p className="nr-card-sub">
                  本期 {data.currentContext.periods.current.startDate} — {data.currentContext.periods.current.endDate} ·
                  总额 {formatComparisonMetric(data.sections.scale.summary.current.payment)} · 点击色块下钻
                </p>
              </div>
              <div className="nr-card-actions">
                <span className="nr-context-badge">
                  完整可比 {data.sections.comparability.counts.comparable}/{data.sections.comparability.counts.candidates}
                </span>
              </div>
            </header>
            <div className="nr-card-body">
              <NetshopStackedShareBar segments={shareSegments} />
            </div>
          </section>

          {/* 3. Channel / Object Summary Cards Strip */}
          {scaleRows.length > 0 && (
            <section className="nc-summary-cards" aria-label="核心对比对象速览">
              {scaleRows.slice(0, 4).map((row, idx) => {
                const payDelta = deltaFromComparison(row.comparisons.payment);
                const color = NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
                return (
                  <article
                    key={row.objectKey}
                    className="nr-kpi-card"
                    style={{ borderTop: `3px solid ${color}` }}
                  >
                    <div className="nr-kpi-head">
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                        <span className="nr-platform-pill" data-platform={row.platform}>
                          {row.platform}
                        </span>
                        <span className="nr-kpi-label" title={comparisonObjectLabel(row)}>
                          {comparisonObjectLabel(row)}
                        </span>
                      </span>
                      <span className="nr-kpi-tag">
                        占比 {formatComparisonMetric(row.share.current)}
                      </span>
                    </div>
                    <div className="nr-kpi-main">
                      <strong className="nr-kpi-value">
                        {fmtCnyCompact(metricNumeric(row.current.payment))}
                      </strong>
                      <NetshopDeltaPill value={payDelta.value} kind={payDelta.kind} />
                    </div>
                    <div className="nc-summary-subgrid">
                      <span>
                        转化 <b>{formatComparisonMetric(row.current.conversion)}</b>
                      </span>
                      <span>
                        ROI <b>{formatComparisonMetric(row.current.roas)}</b>
                      </span>
                      <span>
                        费率 <b>{formatComparisonMetric(row.current.spendRate)}</b>
                      </span>
                    </div>
                    <div className="nr-kpi-foot" style={{ justifyContent: "space-between", marginTop: 2 }}>
                      <span>
                        {row.kind === "platform" ? `${row.shopKeys.length} 家授权店铺` : row.qualification.comparable ? "两期完整可比" : "部分覆盖"}
                      </span>
                      <button
                        type="button"
                        className="nr-btn-ghost"
                        onClick={() => onObjectClick(row)}
                      >
                        {row.kind === "platform" ? "拆店铺 →" : "进店铺分析 →"}
                      </button>
                    </div>
                  </article>
                );
              })}
            </section>
          )}

          {/* 4. Middle 2-Column Interactive Chart Pair */}
          <div className="nr-grid-2">
            {/* Left: Multi-Series Trend Overlay / Index=100 */}
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>多对象核心走势对比</h2>
                  <p className="nr-card-sub">
                    {comparisonMetricLabels[prefs.metricKey]} · {showIndex ? "基准=100 归一比较增速" : "绝对值对比"}
                  </p>
                </div>
                <div className="nr-card-actions">
                  <div className="nr-seg" role="group" aria-label="趋势指标快速切换">
                    {QUICK_TREND_METRICS.map((item) => (
                      <button
                        key={item.key}
                        type="button"
                        aria-pressed={prefs.metricKey === item.key}
                        onClick={() => applyPrefs({ metricKey: item.key })}
                      >
                        {item.label}
                      </button>
                    ))}
                  </div>
                </div>
              </header>
              <div className="nr-card-body">
                <div className="nc-chart-toolbar">
                  <div className="nr-seg" role="group" aria-label="对比趋势粒度">
                    {(
                      [
                        ["day", "按日"],
                        ["week", "自然周"],
                        ["month", "自然月"],
                      ] as const
                    ).map(([g, label]) => (
                      <button
                        key={g}
                        type="button"
                        aria-pressed={context.grain === g}
                        onClick={() => change({ grain: g })}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                  <div className="nr-seg" role="group" aria-label="绝对值与归一切换">
                    <button type="button" aria-pressed={!showIndex} onClick={() => setIndexed(false)}>
                      绝对值
                    </button>
                    <button
                      type="button"
                      aria-pressed={showIndex}
                      disabled={!canIndex}
                      onClick={() => setIndexed(true)}
                    >
                      基准=100
                    </button>
                  </div>
                  <div className="nr-seg" role="group" aria-label="本期或基期趋势">
                    <button type="button" aria-pressed={trendPeriod === "current"} onClick={() => setTrendPeriod("current")}>
                      本期
                    </button>
                    <button type="button" aria-pressed={trendPeriod === "baseline"} onClick={() => setTrendPeriod("baseline")}>
                      基期
                    </button>
                  </div>
                  <SearchableMultiSelect
                    values={selectedChartKeys}
                    options={population.map((row) => ({
                      value: row.objectKey,
                      label: `${comparisonObjectLabel(row)}${row.qualification.comparable ? "" : " · 部分覆盖"}`,
                    }))}
                    ariaLabel="对比主图对象"
                    allLabel="默认前 4 对象"
                    maxSelections={4}
                    onChange={(chartObjectKeys) => applyPrefs({ chartObjectKeys }, false)}
                  />
                </div>

                <NetshopMultiSeriesChart
                  series={multiSeriesItems}
                  formatValue={(v) => fmtCmpValue(v, trendUnit)}
                  formatAxis={(v) => fmtCmpAxis(v, trendUnit)}
                />
              </div>
            </section>

            {/* Right: Price Band / Category Structure / Full Distribution Grouped Comparison */}
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>
                    {structureTab === "priceBands"
                      ? "成交价格带结构对比"
                      : structureTab === "categories"
                        ? "来源类目结构对比"
                        : "全集候选对象指标分布"}
                  </h2>
                  <p className="nr-card-sub">
                    {structureTab === "priceBands"
                      ? "按本期成交均价划分价格带，对比各平台/店铺占比差异"
                      : structureTab === "categories"
                        ? "按平台来源类目标签统计成交占比与集中度"
                        : `完整候选集合（共 ${data.sections.efficiency.distribution.length} 个对象）按 ${comparisonMetricLabels[prefs.metricKey]} 排序`}
                  </p>
                </div>
                <div className="nr-card-actions">
                  <div className="nr-seg" role="tablist" aria-label="结构对比维度">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={structureTab === "priceBands"}
                      onClick={() => setStructureTab("priceBands")}
                    >
                      价格带
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={structureTab === "categories"}
                      onClick={() => setStructureTab("categories")}
                    >
                      品类结构
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={structureTab === "distribution"}
                      onClick={() => setStructureTab("distribution")}
                    >
                      全集分布
                    </button>
                  </div>
                  {structureTab !== "distribution" && (
                    <div className="nr-seg" role="group" aria-label="结构期间">
                      <button
                        type="button"
                        aria-pressed={structurePeriod === "current"}
                        onClick={() => setStructurePeriod("current")}
                      >
                        本期
                      </button>
                      <button
                        type="button"
                        aria-pressed={structurePeriod === "baseline"}
                        onClick={() => setStructurePeriod("baseline")}
                      >
                        基期
                      </button>
                    </div>
                  )}
                </div>
              </header>
              <div className="nr-card-body">
                {structureTab === "distribution" ? (
                  <NetshopHorizontalBars
                    items={data.sections.efficiency.distribution.slice(0, 10).map((pt) => ({
                      key: pt.objectKey,
                      label: objectLabel(pt.objectKey),
                      sublabel: pt.qualification.comparable ? "两期完整可比" : "部分覆盖 / 不可比",
                      value: metricNumeric(pt.metric) ?? 0,
                      primaryText: formatComparisonMetric(pt.metric),
                    }))}
                  />
                ) : groupedBuckets.length > 0 ? (
                  <>
                    {/* Concentration pills */}
                    <div className="nc-concentration-strip">
                      {structureItems.map((item, idx) => (
                        <span key={item.objectKey} className="nr-sharebar-item">
                          <i
                            className="nr-sharebar-dot"
                            style={{ background: NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length] }}
                          />
                          <span>{objectLabel(item.objectKey)}</span>
                          <small style={{ color: "#6e7e74" }}>
                            TOP5 {formatComparisonMetric(item[structurePeriod].top5Share)}
                          </small>
                        </span>
                      ))}
                    </div>
                    <div className="nr-gbar-list">
                      {groupedBuckets.map((bucket) => (
                        <div className="nr-gbar-group" key={bucket.label}>
                          <div className="nr-gbar-title">
                            <span>{bucket.label}</span>
                          </div>
                          <div className="nr-gbar-rows">
                            {bucket.entries.map((entry) => (
                              <div className="nr-gbar-line" key={`${bucket.label}:${entry.objectKey}`}>
                                <span
                                  style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                                  title={entry.objectName}
                                >
                                  {entry.objectName}
                                </span>
                                <div className="nr-gbar-track">
                                  <div
                                    className="nr-gbar-fill"
                                    style={{
                                      width: `${Math.min(100, Math.max(entry.barRatio > 0 ? 3 : 0, entry.barRatio * 100)).toFixed(1)}%`,
                                      background: entry.color,
                                    }}
                                  />
                                </div>
                                <span className="nr-gbar-val" title={entry.tooltip}>
                                  {entry.displayText}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  </>
                ) : (
                  <div className="nr-empty-box">当前对比对象暂无可展示的结构分组数据。</div>
                )}
              </div>
            </section>
          </div>

          {/* 5. Full Pure-Platform Comparison Matrix */}
          <section className="nr-card">
            <header className="nr-card-head">
              <div>
                <h2>全指标对比矩阵</h2>
                <p className="nr-card-sub">
                  规模、效率与推广一站对比 · 点击对象可下钻「店铺分析 / 商品表现 / 推广分析」
                </p>
              </div>
              <div className="nr-card-actions">
                <label className="nr-check-pill">
                  <input
                    type="checkbox"
                    checked={showBaselineValues}
                    onChange={(event) => setShowBaselineValues(event.target.checked)}
                  />
                  <span>显示对比期数值</span>
                </label>
                <select
                  className="nr-select"
                  aria-label="对比排名排序"
                  value={prefs.sort}
                  onChange={(event) => {
                    const sort = comparisonSorts.find((s) => s === event.target.value);
                    if (sort) applyPrefs({ sort });
                  }}
                >
                  {comparisonSorts.map((sort) => (
                    <option key={sort} value={sort}>
                      {sortLabels[sort]}
                    </option>
                  ))}
                </select>
                <div className="nr-popover-wrap" ref={colMenuRef}>
                  <button
                    type="button"
                    className="nr-btn"
                    aria-haspopup="dialog"
                    aria-expanded={colMenuOpen}
                    onClick={() => setColMenuOpen((v) => !v)}
                  >
                    列设置 ({activeCols.length})
                  </button>
                  {colMenuOpen && (
                    <div className="nr-popover-panel" style={{ width: 280 }} role="dialog" aria-label="对比矩阵列设置">
                      <div className="nr-popover-head">
                        <strong>显示纯平台指标列</strong>
                        <button type="button" className="nr-popover-close" onClick={() => setColMenuOpen(false)}>
                          ×
                        </button>
                      </div>
                      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 6 }}>
                        {PLATFORM_METRIC_KEYS.map((key) => {
                          const checked = activeCols.includes(key);
                          return (
                            <label key={key} style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12 }}>
                              <input
                                type="checkbox"
                                checked={checked}
                                disabled={checked && activeCols.length === 1}
                                onChange={(event) =>
                                  applyPrefs(
                                    {
                                      columnKeys: event.target.checked
                                        ? [...activeCols, key]
                                        : activeCols.filter((c) => c !== key),
                                    },
                                    false,
                                  )
                                }
                              />
                              <span>{comparisonMetricLabels[key]}</span>
                            </label>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>
              </div>
            </header>

            <div className="nr-table-wrap">
              <table className="nr-table">
                <thead>
                  <tr>
                    <th className="left">对比对象</th>
                    <th>占比</th>
                    {activeCols.map((key) => (
                      <th key={key}>{comparisonMetricLabels[key]}</th>
                    ))}
                    <th className="left">可比资格</th>
                    <th>快速下钻</th>
                  </tr>
                </thead>
                {[true, false].map((comparable) => {
                  const groupRows = scaleRows.filter((row) => row.qualification.comparable === comparable);
                  if (!groupRows.length) return null;
                  return (
                    <tbody key={String(comparable)}>
                      {scaleRows.some((r) => !r.qualification.comparable) && (
                        <tr className="total-row">
                          <td className="left" colSpan={activeCols.length + 4} style={{ fontSize: 11, color: "#4e6456" }}>
                            {comparable ? "两期完整可比对象" : "部分覆盖 / 不可比查看对象（不参与完整排名）"}
                          </td>
                        </tr>
                      )}
                      {groupRows.map((row) => (
                        <tr key={row.objectKey} className="clickable" onClick={() => onObjectClick(row)}>
                          <td className="left">
                            <div style={{ display: "flex", alignItems: "center", gap: 7 }}>
                              <span className="nr-platform-pill" data-platform={row.platform}>
                                {row.platform}
                              </span>
                              <div>
                                <strong>{comparisonObjectLabel(row)}</strong>
                                <small style={{ display: "block", color: "#6e7e74", fontSize: 11 }}>
                                  {row.kind === "platform" ? `${row.shopKeys.length} 家子店` : "精确单店"}
                                </small>
                              </div>
                            </div>
                          </td>
                          <td>
                            <div className="nr-cell-stack">
                              <strong>{formatComparisonMetric(row.share.current)}</strong>
                              {showBaselineValues && (
                                <span className="nr-cell-baseline">
                                  基期 {formatComparisonMetric(row.share.baseline)}
                                </span>
                              )}
                            </div>
                          </td>
                          {activeCols.map((key) => {
                            const cmp = deltaFromComparison(row.comparisons[key]);
                            return (
                              <td key={key}>
                                <div className="nr-cell-stack">
                                  <strong>{formatComparisonMetric(row.current[key])}</strong>
                                  {showBaselineValues && (
                                    <span className="nr-cell-baseline">
                                      基期 {formatComparisonMetric(row.baseline[key])}
                                    </span>
                                  )}
                                  {cmp.value !== null && <NetshopDeltaPill value={cmp.value} kind={cmp.kind} />}
                                </div>
                              </td>
                            );
                          })}
                          <td className="left">
                            <span
                              className="nr-health-pill"
                              data-tone={row.qualification.comparable ? "steady" : "watch"}
                              title={row.exclusionReasons.map(comparisonReason).join("；")}
                            >
                              {row.qualification.comparable ? "两期可比" : "部分覆盖"}
                            </span>
                          </td>
                          <td>
                            <div style={{ display: "inline-flex", gap: 6 }}>
                              <button
                                type="button"
                                className="nr-btn-ghost"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  drill("products", null, "overview", {
                                    platforms: [row.platform],
                                    outlets: row.shopKeys,
                                  });
                                }}
                              >
                                商品
                              </button>
                              <button
                                type="button"
                                className="nr-btn-ghost"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  drill("promotion", null, "", {
                                    platforms: [row.platform],
                                    outlets: row.shopKeys,
                                  });
                                }}
                              >
                                推广
                              </button>
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  );
                })}
              </table>
            </div>
            {pagination && (
              <div style={{ padding: "0 16px 8px" }}>
                <InsightListPagination
                  pagination={pagination}
                  busy={read.status === "loading"}
                  onPage={(page) => change({ page })}
                />
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}
