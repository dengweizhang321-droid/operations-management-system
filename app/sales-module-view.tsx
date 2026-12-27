"use client";
import { StableReadContent } from "./ui/stable-read-content";
import { HintBadge } from "./ui/hover-tip";
import { DashboardGridSkeleton } from "./ui/skeleton";
import { formatSnapshotAge, readViewSnapshot, writeViewSnapshot } from "@/lib/http/view-cache";
import type { ReactNode } from "react";
import { useAiPageDetails } from "./ai-page-context-provider";
import { useCallback, useEffect, useMemo, useRef, useState, Suspense } from "react";
import { fetchWithTransientRetry } from "@/lib/http/transient-retry";
import { parseProductQueries, parseProductQueriesStrict } from "@/lib/sales/read-contract";
import { validSalesSummary, type SalesSummaryProjection } from "@/lib/sales/summary-response";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import type { FinanceAnalysisView as FinanceAnalysisComponent, FinanceTargetSettingsView as FinanceTargetComponent } from "./sales-finance-views";
import { ProductSalesTrend, ShopSalesDistribution } from "./module-view-business-ui";
import SalesDetailDrawer, { detailRowProps, SalesSparkline } from "./sales-detail-drawer";
import type { DetailTarget } from "@/lib/sales/detail-response";
import { InteractiveDonutChart } from "./ui/charts/InteractiveDonutChart";
import { BcgQuadrantChart, CompositionStackBar, type CompositionSegment, type QuadrantDatum } from "./ui/analytics/analytics-primitives";
import { chartColorAt } from "./ui/charts/chart-utils";
import { createReloadableLazy } from "./shell/reloadable-lazy";
import SalesFilterBar, { readSalesSharedFilters, writeSalesSharedFilters,
  type SalesSharedFilterOptions, type SalesSharedFilters } from "./sales-filter-bar";
import { type CurrentUser, canManageFinanceTargets, type SalesRangeLabel, type SalesStats, type SalesChannel,
  salesRangeMap, channelTones, channelColors, formatCurrencyFromCents, formatCount,
  rateAsPercent, formatRate, formatNetSalesYearOverYear, netSalesYearOverYearTone,
  useDebouncedValue, formatChange, comparisonHint, Dot, MetricCard, SectionHeader } from "./module-view-shared";

const { Component: FinanceAnalysisView } = createReloadableLazy<Parameters<typeof FinanceAnalysisComponent>[0]>("sales", () => import("./sales-finance-views").then((module) => ({ default: module.FinanceAnalysisView })));
const { Component: FinanceTargetSettingsView } = createReloadableLazy<Parameters<typeof FinanceTargetComponent>[0]>("sales", () => import("./sales-finance-views").then((module) => ({ default: module.FinanceTargetSettingsView })));
const { Component: SalesCategoryView } = createReloadableLazy("sales", () => import("./sales-category-view"));

type SalesTab = ModuleViewKey<"sales">;
type ChannelDimension = "shop" | "channel" | "platform";

function SalesSubnav({ active, onChange }: { active: SalesTab; onChange: (tab: SalesTab) => void }) {
  return (
    <div className="subnav inventory-subnav sales-subnav" role="tablist" aria-label="销售分析子版块">
      <button type="button" role="tab" aria-selected={active === "overview"} className={active === "overview" ? "active" : ""} onClick={() => onChange("overview")}>销售总览</button>
      <button type="button" role="tab" aria-selected={active === "channel"} className={active === "channel" ? "active" : ""} onClick={() => onChange("channel")}>渠道分析</button>
      <button type="button" role="tab" aria-selected={active === "category"} className={active === "category" ? "active" : ""} onClick={() => onChange("category")}>品类分析</button>
      <button type="button" role="tab" aria-selected={active === "finance"} className={active === "finance" ? "active" : ""} onClick={() => onChange("finance")}>财报分析</button>
      <button type="button" role="tab" aria-selected={active === "targets"} className={active === "targets" ? "active" : ""} onClick={() => onChange("targets")}>目标进度情况</button>
    </div>
  );
}

function ChannelAnalysisView({
  shops, onOpenShop, dimension, setDimension,
  channels,
  platforms,
  current,
  pagination,
}: {
  shops: SalesChannel[];
  onOpenShop: (item: SalesChannel) => void;
  dimension: ChannelDimension;
  setDimension: (dimension: ChannelDimension) => void;
  channels: SalesChannel[];
  platforms: SalesChannel[];
  current: SalesStats;
  pagination?: {
    shop?: { total: number; returned: number; truncated: boolean };
    channel?: { total: number; returned: number; truncated: boolean };
    platform?: { total: number; returned: number; truncated: boolean };
  };
}) {
  const rows = useMemo(
    () => [...(dimension === "shop" ? shops : dimension === "channel" ? channels : platforms)].sort((a, b) => b.netSalesCents - a.netSalesCents),
    [shops, channels, dimension, platforms],
  );

  if (!rows.length) {
    return (
      <section className="panel data-state channel-empty-state">
        <span className="state-symbol" aria-hidden="true">渠</span>
        <strong>暂未识别到渠道数据</strong>
        <p>当前销售明细已有成交记录，但渠道字段为空。请检查导入文件中的渠道或平台映射。</p>
      </section>
    );
  }

  const topChannel = rows[0];
  const marginLeader = rows.reduce((best, item) => item.grossMarginRate > best.grossMarginRate ? item : best, rows[0]);
  const refundLeader = rows.reduce((highest, item) => {
    const itemRate = item.grossSalesCents === 0 ? 0 : item.refundAmountCents / item.grossSalesCents;
    const highestRate = highest.grossSalesCents === 0 ? 0 : highest.refundAmountCents / highest.grossSalesCents;
    return itemRate > highestRate ? item : highest;
  }, rows[0]);
  const topThreeShare = Math.min(1, Math.max(0, rows.slice(0, 3).reduce((sum, item) => sum + item.shareRate, 0)));
  const concentrationLabel = topThreeShare >= .75 ? "集中度较高" : topThreeShare >= .5 ? "集中度适中" : "渠道较均衡";
  const dimensionLabel = dimension === "shop" ? "店铺" : dimension === "channel" ? "销售渠道" : "平台";
  const dimensionPagination = dimension === "shop" ? pagination?.shop : dimension === "channel" ? pagination?.channel : pagination?.platform;
  const refundLeaderRate = refundLeader.grossSalesCents === 0 ? 0 : refundLeader.refundAmountCents / refundLeader.grossSalesCents;

  const mixSegments: CompositionSegment[] = (() => {
    const topRows = rows.slice(0, 5);
    const list: CompositionSegment[] = topRows.map((item, idx) => ({
      key: item.groupKey || item.name || String(idx),
      label: item.name || "未分类",
      value: Math.max(0, item.netSalesCents),
      shareRate: Math.max(0, item.shareRate),
      displayValue: `${formatCurrencyFromCents(item.netSalesCents)}（${formatRate(item.shareRate)}）`,
      subText: `毛利 ${formatRate(item.grossMarginRate)}`,
      color: chartColorAt(idx),
    }));
    const rest = rows.slice(5);
    if (rest.length > 0) {
      const restNet = rest.reduce((sum, item) => sum + item.netSalesCents, 0);
      const restShare = Math.max(0, rest.reduce((sum, item) => sum + item.shareRate, 0));
      if (restShare > 0) {
        list.push({
          key: "__other__",
          label: `其余 ${rest.length} 个${dimensionLabel}`,
          value: Math.max(0, restNet),
          shareRate: restShare,
          displayValue: `${formatCurrencyFromCents(restNet)}（${formatRate(restShare)}）`,
          color: "#8aa394",
        });
      }
    }
    return list;
  })();

  const quadrantItems: QuadrantDatum[] = rows.slice(0, 14).map((item, index) => {
    const refundRate = item.grossSalesCents === 0 ? 0 : item.refundAmountCents / item.grossSalesCents;
    const needsAttention = item.grossMarginRate < current.grossMarginRate - .05 || refundRate > current.refundRate + .03;
    const isCore = index < 3 && item.shareRate >= .1;
    return {
      key: item.groupKey || item.name || String(index),
      label: item.name || "未分类",
      subLabel: dimension === "shop" ? item.platform : undefined,
      xValue: Math.max(0, item.netSalesCents),
      yValue: item.grossMarginRate,
      sizeValue: refundRate,
      xFormatted: `${formatCurrencyFromCents(item.netSalesCents)}（占比 ${formatRate(item.shareRate)}）`,
      yFormatted: formatRate(item.grossMarginRate),
      sizeFormatted: formatRate(refundRate),
      status: needsAttention ? "warn" : isCore ? "core" : "steady",
      onClick: dimension === "shop" ? () => onOpenShop(item) : undefined,
    };
  });

  return (
    <div className="ar-root">
      <section className="ar-ctx-bar" aria-label="渠道分析维度">
        <div className="ar-ctx-left">
          <span className="ar-live-dot" aria-hidden="true" />
          <h2 className="ar-ctx-title">规模 × 毛利诊断舱</h2>
          <span className="ar-badge ar-badge-brand">有效{dimensionLabel} {formatCount(rows.length)} 个</span>
          <span className="ar-badge ar-badge-neutral">Top 3 集中度 {formatRate(topThreeShare)}（{concentrationLabel}）</span>
          <span className="ar-ctx-meta">头部：{topChannel.name || "未分类"} {formatCurrencyFromCents(topChannel.netSalesCents)} · 综合毛利 {formatRate(current.grossMarginRate)}</span>
        </div>
        <div className="ar-ctx-right">
          <div className="segmented" role="group" aria-label="渠道分析口径">
            <button type="button" className={dimension === "shop" ? "active" : ""} aria-pressed={dimension === "shop"} onClick={() => setDimension("shop")}>店铺明细</button>
            <button type="button" className={dimension === "channel" ? "active" : ""} aria-pressed={dimension === "channel"} onClick={() => setDimension("channel")}>销售渠道</button>
            <button type="button" className={dimension === "platform" ? "active" : ""} aria-pressed={dimension === "platform"} onClick={() => setDimension("platform")}>平台汇总</button>
          </div>
        </div>
      </section>

      <section className="ar-panel" aria-label={`${dimensionLabel}净销售额占比色带`}>
        <div className="ar-panel-head">
          <div>
            <h3>{dimensionLabel}净额份额分布</h3>
            <p>按销售净额 100% 堆叠展示头部贡献与长尾格局，悬停可查金额与大毛利率</p>
          </div>
          <span className="ar-ctx-meta">综合大毛利率 {formatRate(current.grossMarginRate)} · 综合退货率 {formatRate(current.refundRate)} · 订单量 {formatCount(current.orderCount)}</span>
        </div>
        <CompositionStackBar segments={mixSegments} ariaLabel={`${dimensionLabel}净额占比分布条`} />
      </section>

      <section className="ar-split-main">
        <article className="ar-panel">
          <div className="ar-panel-head">
            <div>
              <h3>{dimensionLabel}规模 × 大毛利率四象限</h3>
              <p>横轴为销售净额、纵轴为大毛利率、气泡面积映射退货率；{dimension === "shop" ? "点击店铺气泡可直接下钻经营明细抽屉" : "虚线为当前周期综合大毛利率基准"}</p>
            </div>
            <span className="ar-badge ar-badge-ok">基准毛利 {formatRate(current.grossMarginRate)}</span>
          </div>
          <BcgQuadrantChart
            items={quadrantItems}
            yBenchmark={current.grossMarginRate}
            yBenchmarkLabel={`综合毛利 ${formatRate(current.grossMarginRate)}`}
            ariaLabel={`${dimensionLabel}规模与大毛利率四象限气泡图`}
          />
        </article>

        <article className="ar-panel channel-insight-panel">
          <SectionHeader title="质量分化洞察" note="基于当前周期自动识别核心、高利与退货风险" />
          <div className="channel-insight-list">
            <article>
              <span className="insight-badge blue">集中度</span>
              <div><strong>{concentrationLabel}（Top 3 占 {formatRate(topThreeShare)}）</strong><p>头部{dimensionLabel}「{topChannel.name || "未分类"}」净销 {formatCurrencyFromCents(topChannel.netSalesCents)}，占比 {formatRate(topChannel.shareRate)}。</p></div>
            </article>
            <article>
              <span className="insight-badge green">利润标杆</span>
              <div><strong title={marginLeader.name}>{marginLeader.name || "未分类"} · {formatRate(marginLeader.grossMarginRate)}</strong><p>高于综合大毛利率 {formatRate(marginLeader.grossMarginRate - current.grossMarginRate)}，净销 {formatCurrencyFromCents(marginLeader.netSalesCents)}。</p></div>
            </article>
            <article>
              <span className="insight-badge orange">退货风险</span>
              <div><strong title={refundLeader.name}>{refundLeader.name || "未分类"} · {formatRate(refundLeaderRate)}</strong><p>为当前{dimensionLabel}退货率最高项，较综合水平 {refundLeaderRate >= current.refundRate ? `高 ${formatRate(refundLeaderRate - current.refundRate)}` : `低 ${formatRate(current.refundRate - refundLeaderRate)}`}。</p></div>
            </article>
          </div>
          <div className="channel-benchmark">
            <div><span>综合毛利率</span><strong>{formatRate(current.grossMarginRate)}</strong></div>
            <div><span>综合退货率</span><strong>{formatRate(current.refundRate)}</strong></div>
            <div><span>订单总量</span><strong>{formatCount(current.orderCount)}</strong></div>
          </div>
        </article>
      </section>

      <section className="panel table-panel channel-detail-panel">
        <div className="table-toolbar">
          <div className="title-with-hint"><h2>{dimensionLabel}经营明细</h2><HintBadge content="按销售净额从高到低排列，数据随顶部统计周期同步更新。" label={`${dimensionLabel}经营明细说明`} /></div>
          <span className="soft-tag">共 {formatCount(rows.length)} 个{dimensionLabel}</span>
        </div>
        <div className="data-table-wrap">
          <table className="data-table channel-data-table" data-column-filter-scope={dimensionPagination?.truncated === false ? "full" : "none"}>
            <thead><tr><th>排名</th><th>{dimensionLabel}</th><th>销售额（GMV）</th><th>销售净额</th><th>净额占比</th><th>净销售同比</th><th>订单毛利</th><th>毛利率</th><th>订单量</th><th>退货率</th><th>经营状态</th>{dimension === "shop" && <th>走势（近30天）</th>}</tr></thead>
            <tbody>{rows.map((item, index) => {
              const refundRate = item.grossSalesCents === 0 ? 0 : item.refundAmountCents / item.grossSalesCents;
              const needsAttention = item.grossMarginRate < current.grossMarginRate - .05 || refundRate > current.refundRate + .03;
              const isCore = index < 3 && item.shareRate >= .1;
              const statusText = needsAttention ? "需要关注" : isCore ? "核心渠道" : "经营稳健";
              const statusTone = needsAttention ? "warning" : "success";
              return <tr key={item.groupKey || item.name || index} {...(dimension === "shop" ? detailRowProps(() => onOpenShop(item)) : {})}>
                <td><span className={`table-rank ${index < 3 ? `top-${index + 1}` : ""}`}>{index + 1}</span></td>
                <td>{dimension === "shop" && <span className="sales-detail-chevron" aria-hidden="true">›</span>}<div className="channel-name-cell"><span>{(item.name || "未").slice(0, 1)}</span><strong title={dimension === "shop" ? `${item.platform} · ${item.name}` : item.name}>{item.name || "未分类"}</strong>{dimension === "shop" && item.platform && <small>{item.platform}</small>}</div></td>
                <td>{formatCurrencyFromCents(item.grossSalesCents)}</td>
                 <td><strong>{formatCurrencyFromCents(item.netSalesCents)}</strong></td>
                 <td><div className="share-cell"><strong>{formatRate(item.shareRate)}</strong><span><i style={{ width: `${Math.max(0, Math.min(100, rateAsPercent(item.shareRate)))}%` }} /></span></div></td>
                 <td className={netSalesYearOverYearTone(item.salesYearOverYearRate)}>{formatNetSalesYearOverYear(item.salesYearOverYearRate)}</td>
                 <td>{formatCurrencyFromCents(item.grossProfitCents)}</td>
                <td className={item.grossMarginRate < current.grossMarginRate ? "orange-text" : "green-text"}><strong>{formatRate(item.grossMarginRate)}</strong></td>
                <td>{formatCount(item.orderCount)}</td>
                <td className={refundRate > current.refundRate ? "orange-text" : ""}>{formatRate(refundRate)}</td>
                <td><span className={`status status-${statusTone}`}><Dot tone={statusTone === "warning" ? "orange" : "green"} />{statusText}</span></td>
                {dimension === "shop" && <td><SalesSparkline points={item.daily} label="本期最近30天净销售走势" /></td>}
              </tr>;
            })}</tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

export default function SalesView({ range, customStartDate, customEndDate, currentUser, moduleView, onModuleViewChange, channelDimensionIntent }: { range: SalesRangeLabel; customStartDate: string; customEndDate: string; currentUser: CurrentUser | null; moduleView: SalesTab; onModuleViewChange: (view: SalesTab) => void; channelDimensionIntent?: { id: number; dimension: ChannelDimension } | null }) {
  const apiRange = salesRangeMap[range];
  const [detailTarget, setDetailTarget] = useState<DetailTarget | null>(null);
  const [channelDimension, setChannelDimension] = useState<ChannelDimension>(() => channelDimensionIntent?.dimension ?? "channel");
  const appliedChannelIntentRef = useRef<number>(channelDimensionIntent?.id ?? 0);
  useEffect(() => {
    if (channelDimensionIntent && channelDimensionIntent.id !== appliedChannelIntentRef.current) {
      appliedChannelIntentRef.current = channelDimensionIntent.id;
      setChannelDimension(channelDimensionIntent.dimension);
    }
  }, [channelDimensionIntent]);
  useEffect(() => { if (moduleView !== "channel") setDetailTarget(null); }, [moduleView]);
  const activeTab = moduleView;
  const usesSalesSummary = activeTab === "overview" || activeTab === "channel";
  const canManageTargets = canManageFinanceTargets(currentUser);
  const [coreResult, setCoreResult] = useState<{ key: string; revision: string; payload: SalesSummaryProjection } | null>(null);
  const [fullResult, setFullResult] = useState<{ key: string; revision: string; payload: SalesSummaryProjection } | null>(null);
  const [readStatus, setReadStatus] = useState("正在读取核心指标");
  const generationRef = useRef(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryKey, setRetryKey] = useState(0);
  const [filters, setFilters] = useState<SalesSharedFilters>(readSalesSharedFilters);
  const [financeFilterOptions, setFinanceFilterOptions] = useState<SalesSharedFilterOptions | null>(null);
  const filterMetadataKey = JSON.stringify([apiRange, customStartDate, customEndDate, currentUser]);
  const categoryOptionsKey = JSON.stringify([customStartDate, customEndDate, currentUser]);
  const [categoryOptions, setCategoryOptions] = useState<{ key: string; payload: SalesSharedFilterOptions } | null>(null);
  const publishCategoryOptions = useCallback((payload: SalesSharedFilterOptions) => {
    setCategoryOptions({ key: categoryOptionsKey, payload });
  }, [categoryOptionsKey]);
  const debouncedProductQuery = useDebouncedValue(filters.productQuery);
  const principalKey = currentUser?.email
    ? JSON.stringify([currentUser.email, currentUser.role, currentUser.scopeRestricted, currentUser.displayName])
    : "";
  const summaryKey = JSON.stringify([apiRange, customStartDate, customEndDate, filters.productQuery,
    filters.platforms, filters.outletKeys, filters.categories, currentUser]);
  const cachedSummaryEntry = useMemo(
    () => (principalKey ? readViewSnapshot<{ revision: string; payload: SalesSummaryProjection }>(principalKey, "sales-summary", summaryKey) : null),
    [principalKey, summaryKey],
  );
  const core = coreResult?.key === summaryKey ? coreResult : null;
  const full = fullResult?.key === summaryKey && (!core || (core.revision === fullResult.revision
    && core.payload.startDate === fullResult.payload.startDate && core.payload.endDate === fullResult.payload.endDate)) ? fullResult : null;
  const cachedSummary = cachedSummaryEntry?.value.payload ?? null;
  const cachedMatchesCore = Boolean(cachedSummary) && (!core || (
    cachedSummaryEntry?.value.revision === core.revision
    && cachedSummary?.startDate === core.payload.startDate
    && cachedSummary?.endDate === core.payload.endDate
  ));
  const liveSummary = full?.payload ?? core?.payload ?? null;
  const coreSummary = liveSummary ?? cachedSummary;
  const detailSummary = full?.payload ?? (cachedMatchesCore ? cachedSummary : null);
  const showingCachedSummary = (!liveSummary && Boolean(cachedSummary)) || (!full && cachedMatchesCore);
  useEffect(() => {
    if (full && principalKey) {
      writeViewSnapshot(principalKey, "sales-summary", summaryKey, { revision: full.revision, payload: full.payload }, 90_000);
    }
  }, [full, principalKey, summaryKey]);
  // Only full projections carry filterOptions; core returns empty arrays and must
  // never overwrite retained dropdown metadata while full is still loading.
  const fullFilterOptions = full?.payload.filterOptions ?? cachedSummary?.filterOptions ?? null;
  const [filterMetadata, setFilterMetadata] = useState<{ key: string; options: SalesSharedFilterOptions } | null>(null);
  useEffect(() => {
    if (fullFilterOptions) setFilterMetadata({ key: filterMetadataKey, options: fullFilterOptions });
  }, [filterMetadataKey, fullFilterOptions]);
  const productQueries = useMemo(() => parseProductQueries(debouncedProductQuery), [debouncedProductQuery]);
  useAiPageDetails("sales", {
    period: activeTab === "targets" ? null : { startDate: customStartDate, endDate: customEndDate },
    filters: activeTab === "targets" ? {} : { query: debouncedProductQuery.trim(), platforms: filters.platforms, outletKeys: filters.outletKeys, categories: filters.categories },
  }, activeTab !== "category" && activeTab !== "finance");


  const updateFilters = useCallback((next: SalesSharedFilters) => {
    setFilters(next);
    writeSalesSharedFilters(next);
  }, []);

  const updateFinanceDimensionFilters = useCallback((platforms: string[], outletKeys: string[]) => {
    updateFilters({ ...filters, platforms, outletKeys });
  }, [filters, updateFilters]);

  useEffect(() => {
    setFinanceFilterOptions(null);
  }, [customEndDate, customStartDate, currentUser]);

  const changeSalesTab = useCallback((tab: SalesTab) => {
    onModuleViewChange(tab);
  }, [onModuleViewChange]);

  useEffect(() => {
    const onPopState = () => setFilters(readSalesSharedFilters());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  useEffect(() => {
    if (!usesSalesSummary) return;
    if (filters.productQuery !== debouncedProductQuery) {
      setLoading(true);
      setError("");
      setReadStatus("正在更新商品筛选…");
      return;
    }
    const controller = new AbortController();
    const generation = ++generationRef.current;
    const live = () => !controller.signal.aborted && generation === generationRef.current;
    setLoading(true);
    setError("");
    setReadStatus("正在读取核心指标");
    const timeout = window.setTimeout(() => {
      if (!live()) return;
      setError("销售读取超时，请重试；已成功的同范围结果仍保留。");
      setLoading(false);
      controller.abort();
    }, 30_000);
    let retryRemaining = 1;
    void (async () => {
      try {
        const query = new URLSearchParams({ range: apiRange });
        if (apiRange === "custom") { query.set("startDate", customStartDate); query.set("endDate", customEndDate); }
        const queries = parseProductQueriesStrict(debouncedProductQuery);
        if (queries.length) query.set("productQuery", queries.join(","));
        filters.platforms.forEach((value) => query.append("platform", value));
        filters.outletKeys.forEach((value) => query.append("outlet", value));
        filters.categories.forEach((value) => query.append("category", value));
        const read = async (projection: "core" | "full", revision?: string) => {
          const params = new URLSearchParams(query);
          if (projection === "core") params.set("view", "core");
          if (revision) params.set("expectedRevision", revision);
          if (projection === "full") params.set("includeOutletTrend", "1");
          let attempt = 0;
          const response = await fetchWithTransientRetry(`/api/sales/summary?${params}`, { cache: "no-store", signal: controller.signal }, {
            delaysMs: retryRemaining > 0 ? [1_000] : [],
            fetchImpl: async (input, init) => {
              if (attempt++ && live()) setReadStatus("读取失败，正在自动重试（1/1）");
              try {
                const response = await fetch(input, init);
                if ([500, 502, 503, 504].includes(response.status) && attempt === 1 && retryRemaining > 0 && live()) {
                  retryRemaining -= 1;
                  setReadStatus("服务暂时不可用，1 秒后自动重试（1/1）");
                }
                return response;
              } catch (reason) {
                if (attempt === 1 && retryRemaining > 0 && live()) {
                  retryRemaining -= 1;
                  setReadStatus("连接失败，1 秒后自动重试（1/1）");
                }
                throw reason;
              }
            },
          });
          const payload = await response.json().catch(() => null);
          if (response.status === 409) return null;
          if (!response.ok) throw new Error(payload?.error || payload?.message || `销售读取失败（${response.status}）`);
          const token = response.headers.get("x-sales-data-revision");
          if (!validSalesSummary(payload, projection) || !token || !/^\d+:\d+$/.test(token)
            || payload.range !== apiRange || (apiRange === "custom"
              && (payload.requestedStartDate !== customStartDate || payload.requestedEndDate !== customEndDate))) throw new Error("销售响应、周期或版本不完整，请重试。");
          return { key: summaryKey, revision: token, payload };
        };
        // At most one complete re-read if a writer commits between regions.
        for (let round = 0; round < 2; round++) {
          const initial = await read("core");
          if (!live()) return;
          if (!initial) throw new Error("销售核心指标版本变化，请重试。");
          setCoreResult(initial);
          setReadStatus("核心指标已就绪，正在读取趋势和渠道明细");
          const complete = await read("full", initial.revision);
          if (!live()) return;
          if (complete && complete.revision === initial.revision
            && complete.payload.startDate === initial.payload.startDate && complete.payload.endDate === initial.payload.endDate) { setFullResult(complete); return; }
          setReadStatus("数据版本已变化，正在重新读取（1/1）");
        }
        throw new Error("销售数据持续变化，请重试。");
      } catch (reason) {
        if (live()) setError(reason instanceof Error ? reason.message : "销售读取失败");
      } finally {
        window.clearTimeout(timeout);
        if (live()) setLoading(false);
      }
    })();
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [summaryKey, retryKey, usesSalesSummary, apiRange, customStartDate, customEndDate,
    debouncedProductQuery, filters.productQuery, filters.platforms, filters.outletKeys, filters.categories]);

  const detailQuery = new URLSearchParams({ startDate: coreSummary?.startDate ?? "", endDate: coreSummary?.endDate ?? "", identityMode: "summary" });
  if (coreSummary?.previousStartDate && coreSummary.previousEndDate) {
    detailQuery.set("previousStartDate", coreSummary.previousStartDate); detailQuery.set("previousEndDate", coreSummary.previousEndDate);
  }
  filters.platforms.forEach(value => detailQuery.append("platform", value));
  filters.outletKeys.forEach(value => detailQuery.append("outlet", value));
  filters.categories.forEach(value => detailQuery.append("scopeCategory", value));
  if (filters.productQuery.trim()) detailQuery.set("productQuery", filters.productQuery.trim());
  const current = coreSummary?.current;
  const previous = coreSummary?.previous;
  const yearAgo = coreSummary?.yearAgo;
  const channels = useMemo(() => detailSummary?.channels ?? [], [detailSummary?.channels]);
  const salesChannels = detailSummary?.shops?.length ? detailSummary.shops : channels;
  const platforms = detailSummary?.platforms?.length ? detailSummary.platforms : channels;
  const salesFilterOptions = activeTab === "category" && categoryOptions?.key === categoryOptionsKey
    ? categoryOptions.payload : fullFilterOptions ?? (filterMetadata?.key === filterMetadataKey ? filterMetadata.options : { platforms: [], shops: [], categories: [] });
  const [hoveredChannelIndex, setHoveredChannelIndex] = useState<number | null>(null);
  const hasData = Boolean(current && (current.lineCount > 0 || current.orderCount > 0 || current.grossSalesCents !== 0 || current.netSalesCents !== 0));
  const hasActiveFilters = filters.platforms.length > 0 || filters.outletKeys.length > 0 || filters.categories.length > 0 || productQueries.length > 0;
  const channelDonutSlices = useMemo(() => channels.map((channel, index) => ({
    key: channel.groupKey || channel.name || String(index),
    label: channel.name || "未分类",
    value: Math.max(0, channel.netSalesCents),
    color: channelColors[index % channelColors.length],
    centerValue: formatRate(channel.shareRate),
    centerSublabel: channel.name || "未分类",
    centerBadge: formatCurrencyFromCents(channel.netSalesCents),
    tooltip: `${channel.name || "未分类"}：${formatCurrencyFromCents(channel.netSalesCents)}（${formatRate(channel.shareRate)}）`,
  })), [channels]);
  const salesSubnav = <SalesSubnav active={activeTab} onChange={changeSalesTab} />;
  const sharedFilterBar = (capabilities?: { categories?: boolean; product?: boolean }, options: SalesSharedFilterOptions = salesFilterOptions) => <SalesFilterBar filters={filters} scopeKey={filterMetadataKey} key="sales-shared-filters" options={options} capabilities={capabilities} updating={usesSalesSummary && loading} scopeLabel={activeTab === "finance" ? "财报分析" : activeTab === "category" ? "品类分析" : activeTab === "channel" ? "渠道分析" : "销售总览"} onChange={updateFilters} />;

  if (activeTab === "category") return <>{salesSubnav}{sharedFilterBar()}<Suspense fallback={<section className="panel data-state" role="status">正在打开品类分析…</section>}><SalesCategoryView identity={currentUser} range={apiRange} key={JSON.stringify(currentUser)} startDate={customStartDate} endDate={customEndDate} filters={filters} onFiltersChange={updateFilters} onFilterOptionsChange={publishCategoryOptions} /></Suspense></>;
  if (activeTab === "finance") return <>{salesSubnav}{sharedFilterBar({ categories: false, product: false }, financeFilterOptions ?? salesFilterOptions)}<Suspense fallback={<section className="panel data-state" role="status">正在打开财报分析…</section>}><FinanceAnalysisView identity={currentUser} key={JSON.stringify(currentUser)} customStartDate={customStartDate} customEndDate={customEndDate} selectedPlatforms={filters.platforms} selectedShopKeys={filters.outletKeys} onDimensionFiltersChange={updateFinanceDimensionFilters} onFilterOptionsChange={setFinanceFilterOptions} /></Suspense></>;
  if (activeTab === "targets") return <>{salesSubnav}<Suspense fallback={<section className="panel data-state" role="status">正在打开目标进度…</section>}><FinanceTargetSettingsView key={JSON.stringify(currentUser)} canManageTargets={canManageTargets} /></Suspense></>;

  const stableOwner = JSON.stringify([activeTab, apiRange, customStartDate, customEndDate, currentUser]);
  const rangeNote = coreSummary?.startDate && coreSummary?.endDate
    ? `${coreSummary.startDate} 至 ${coreSummary.endDate}`
    : `${range}实时汇总`;
  const comparisonPeriodNote = coreSummary?.previousStartDate && coreSummary?.previousEndDate
    ? `环比：${coreSummary.previousStartDate} 至 ${coreSummary.previousEndDate}`
    : "";
  const sourceNote = [comparisonPeriodNote, coreSummary?.latestBatch?.fileName ? `最近批次：${coreSummary.latestBatch.fileName}` : ""]
    .filter(Boolean)
    .join(" · ");

  let coreContent: ReactNode;
  let detailContent: ReactNode = null;
  if (!coreSummary && !error) {
    coreContent = (
      <DashboardGridSkeleton
        title={`正在读取${range}销售数据`}
        note={`${customStartDate} 至 ${customEndDate} · ${readStatus}`}
        kpiCount={activeTab === "channel" ? 0 : 4}
        tableRows={0}
        showChart={false}
      />
    );
    detailContent = (
      <DashboardGridSkeleton
        title=""
        kpiCount={0}
        tableRows={activeTab === "channel" ? 6 : 5}
        showChart={activeTab !== "channel"}
      />
    );
  } else if (error && !coreSummary) {
    coreContent = (
      <section className="panel data-state sales-data-state data-state-error" role="alert">
        <span className="state-symbol" aria-hidden="true">!</span>
        <strong>销售数据加载失败</strong>
        <p>{error}</p>
        <button className="secondary-button" onClick={() => setRetryKey((key) => key + 1)}>重新加载</button>
      </section>
    );
  } else if (!hasData || !current) {
    coreContent = (
      <section className="panel data-state sales-data-state">
        <span className="state-symbol" aria-hidden="true">∅</span>
        <strong>{range}暂无销售数据</strong>
        <p>{hasActiveFilters ? "当前筛选条件在该统计周期内没有销售记录，可调整或点击“恢复默认”清空上方公共筛选。" : "请先在“数据导入”中上传吉客云销售单明细账，或切换其他统计周期。"}</p>
      </section>
    );
  } else {
    coreContent = <>
      <div className="sales-period-note sales-status-strip" role="status" aria-live="polite">
        <div className="sales-status-strip-left">
          <span><Dot tone="green" />已加载真实明细</span>
          <strong>{rangeNote}</strong>
          {sourceNote && <small title={sourceNote}>{sourceNote}</small>}
        </div>
        <div className="sales-status-strip-right">
          {showingCachedSummary && loading && <span className="swr-refresh-pill"><i className="swr-refresh-dot" aria-hidden="true" />上次结果（{formatSnapshotAge(cachedSummaryEntry?.savedAt)}）· 后台同步中</span>}
          <span className="sales-sync-state">{loading ? readStatus : error ? "更新未完成" : "全部区域已更新"}</span>
          <button type="button" className="row-action" disabled={loading} onClick={() => setRetryKey((value) => value + 1)}>刷新销售数据</button>
        </div>
      </div>
      {error && <section className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>销售数据刷新失败</strong><p>{error}；已成功的同范围区域仍保留。</p></div><button className="row-action" onClick={() => setRetryKey((key) => key + 1)}>重试</button></section>}
      {activeTab !== "channel" && <>
        <section className="metrics-grid sales-metrics-grid sales-metrics-primary data-refresh-region" aria-busy={loading}>
          <MetricCard label="销售净额" value={formatCurrencyFromCents(current.netSalesCents)} change={formatChange(current.netSalesCents, previous?.netSalesCents)} hint={comparisonHint(current.netSalesCents, previous?.netSalesCents, yearAgo?.netSalesCents)} tone="green" />
          <MetricCard label="销售额（GMV）" value={formatCurrencyFromCents(current.grossSalesCents)} change={formatChange(current.grossSalesCents, previous?.grossSalesCents)} hint={comparisonHint(current.grossSalesCents, previous?.grossSalesCents, yearAgo?.grossSalesCents)} tone="blue" />
          <MetricCard label="订单毛利" value={formatCurrencyFromCents(current.grossProfitCents)} change={formatChange(current.grossProfitCents, previous?.grossProfitCents)} hint={comparisonHint(current.grossProfitCents, previous?.grossProfitCents, yearAgo?.grossProfitCents)} tone="purple" />
          <MetricCard label="大毛利率" value={formatRate(current.grossMarginRate)} change={formatChange(rateAsPercent(current.grossMarginRate), rateAsPercent(previous?.grossMarginRate))} hint={comparisonHint(rateAsPercent(current.grossMarginRate), rateAsPercent(previous?.grossMarginRate), rateAsPercent(yearAgo?.grossMarginRate))} tone="green" />
        </section>
        <section className="sales-secondary-ribbon data-refresh-region" aria-label="销售辅助诊断指标" aria-busy={loading}>
          {[
            { label: "净销量", value: formatCount(current.netQuantity), change: formatChange(current.netQuantity, previous?.netQuantity), hint: comparisonHint(current.netQuantity, previous?.netQuantity, yearAgo?.netQuantity) },
            { label: "客单价", value: formatCurrencyFromCents(current.averageOrderValueCents), change: formatChange(current.averageOrderValueCents, previous?.averageOrderValueCents), hint: comparisonHint(current.averageOrderValueCents, previous?.averageOrderValueCents, yearAgo?.averageOrderValueCents) },
            { label: "退货金额", value: formatCurrencyFromCents(current.refundAmountCents), change: formatChange(current.refundAmountCents, previous?.refundAmountCents), hint: comparisonHint(current.refundAmountCents, previous?.refundAmountCents, yearAgo?.refundAmountCents) },
            { label: "退货率", value: formatRate(current.refundRate), change: formatChange(rateAsPercent(current.refundRate), rateAsPercent(previous?.refundRate)), hint: comparisonHint(rateAsPercent(current.refundRate), rateAsPercent(previous?.refundRate), rateAsPercent(yearAgo?.refundRate)) },
          ].map((metric) => (
            <article key={metric.label} className="sales-ribbon-item">
              <div>
                <span>{metric.label}</span>
                <strong>{metric.value}</strong>
              </div>
              <div className="sales-ribbon-meta">
                {metric.change && <b className={metric.change.startsWith("-") ? "down" : metric.change.startsWith("+") ? "up" : ""}>{metric.change}</b>}
                <small>{metric.hint}</small>
              </div>
            </article>
          ))}
        </section>
      </>}
    </>;
    detailContent = activeTab === "channel" ? (
      <div className="data-refresh-region" aria-busy={loading}>{detailSummary ? <ChannelAnalysisView dimension={channelDimension} setDimension={setChannelDimension} shops={detailSummary.outlets ?? []} onOpenShop={item => { const [platform, shop] = item.groupKey.split("\u001f"); if (platform && shop) setDetailTarget({ kind: "shop", platform, shop }); }} channels={salesChannels} platforms={platforms} current={current} pagination={{ shop: detailSummary.groupPagination?.outlets, channel: detailSummary.groupPagination?.shops, platform: detailSummary.groupPagination?.platforms }} /> : <DashboardGridSkeleton title="核心指标已就绪，正在读取渠道明细…" kpiCount={0} tableRows={6} showChart={false} />}</div>
    ) : detailSummary ? <><section className="split-panels data-refresh-region" aria-busy={loading}>
      <article className="panel">
        <SectionHeader title="渠道销售构成" note="按销售净额统计渠道占比，并展示各渠道净销售同比" />
        <div className="channel-chart">
          <InteractiveDonutChart
            slices={channelDonutSlices}
            size={180}
            strokeWidth={24}
            defaultCenterValue={(current.netSalesCents / 1000000).toFixed(1)}
            defaultCenterLabel="万元净额"
            activeIndex={hoveredChannelIndex}
            onActiveIndexChange={setHoveredChannelIndex}
            ariaLabel="渠道销售构成环形图"
          />
          <div className="channel-list channel-sales-list" onPointerLeave={() => setHoveredChannelIndex(null)}>
            <div className="channel-list-head"><span>渠道</span><strong>净销售额</strong><em>占比</em><small>净销售同比</small></div>
            {channels.map((item, index) => {
              const color = channelColors[index % channelColors.length];
              const isActive = hoveredChannelIndex === index;
              const isDim = hoveredChannelIndex !== null && !isActive;
              return (
                <div
                  key={item.groupKey || item.name || index}
                  className={`ui-sync-row${isActive ? " is-active" : isDim ? " is-dim" : ""}`}
                  onPointerEnter={() => setHoveredChannelIndex(index)}
                >
                  <span><i className="dot" style={{ background: color }} />{item.name || "未分类"}</span>
                  <strong>{formatCurrencyFromCents(item.netSalesCents)}</strong>
                  <em>{formatRate(item.shareRate)}</em>
                  <small className={netSalesYearOverYearTone(item.salesYearOverYearRate)}>{formatNetSalesYearOverYear(item.salesYearOverYearRate)}</small>
                </div>
              );
            })}
          </div>
        </div>
      </article>
      <article className="panel">
        <SectionHeader title="渠道毛利表现" note="平台大毛利率、净销售同比与退货率" />
        <div className="progress-list">{channels.map((item, index) => {
          const margin = Math.max(0, Math.min(rateAsPercent(item.grossMarginRate), 100));
          const tone = channelTones[index % channelTones.length];
          const color = channelColors[index % channelColors.length];
          return <div key={item.groupKey || item.name || index}><div><span>{item.name || "未分类"}<small>净销售同比 {formatNetSalesYearOverYear(item.salesYearOverYearRate)} · 退货率 {formatRate(item.refundRate)}</small></span><strong className="platform-margin"><b>{formatRate(item.grossMarginRate)}</b><small>大毛利率</small></strong></div><span className="progress-track"><i className={`bg-${tone}`} style={{ width: `${margin}%`, background: color, animationDelay: `${index * 60}ms` }} /></span></div>;
        })}</div>
        <div className="insight-card"><span>数据口径</span><p>渠道构成与订单行数来自当前周期销售明细；大毛利率统一按（分摊后金额 − 货品成本）÷ 分摊后金额计算，不扣费用分摊。</p></div>
      </article>
    </section>
    <section className="product-situation-grid data-refresh-region" aria-busy={loading}><ProductSalesTrend daily={detailSummary.daily ?? []} selectedProductCount={productQueries.length} /><ShopSalesDistribution shops={detailSummary.outlets ?? []} /></section></> : <DashboardGridSkeleton title={error ? "趋势与渠道读取未完成，请重试。" : "核心指标已就绪，正在读取趋势与渠道…"} kpiCount={0} tableRows={0} showChart />;
  }

  // 分区稳定保护：核心 KPI 区仅保留自身高度（preserveViewport={false}），
  // 避免筛选更新后撑出整屏空白把下方图表挤出视口；图表区独立保留旧结果直到 full 完成。
  const showDetailRegion = hasData || (!coreSummary && !error);
  const detailPending = hasData ? (loading && !detailSummary) : (loading && !coreSummary);
  const detailComplete = hasData ? Boolean(detailSummary) : Boolean(coreSummary);
  return (
    <>
      {salesSubnav}
      {sharedFilterBar()}
      <StableReadContent
        owner={`${stableOwner}:core`}
        identity={currentUser}
        pending={loading && !coreSummary}
        complete={Boolean(coreSummary)}
        error={Boolean(error)}
        preserveViewport={false}
        preserveBlockHeight
      >
        {coreContent}
      </StableReadContent>
      {detailTarget && activeTab === "channel" && coreSummary && <SalesDetailDrawer target={detailTarget} query={detailQuery.toString()} identity={currentUser} onClose={() => setDetailTarget(null)} />}
      {showDetailRegion && <StableReadContent
        owner={`${stableOwner}:detail`}
        identity={currentUser}
        pending={detailPending}
        complete={detailComplete}
        error={Boolean(error)}
        notice={coreSummary ? "核心指标已更新，趋势与渠道明细正在按新筛选同步，下方暂时显示上次结果。" : false}
      >
        {detailContent}
      </StableReadContent>}
    </>
  );
}
