"use client";

import { useMemo, useState } from "react";
import {
  formatDerivedMoneyPerCount,
  formatMetric,
  type DerivedMoneyPerCountV1,
  type MetricComparison,
  type MetricValue,
} from "@/lib/netshop/insights-contract";
import { restoreProductScopeSeriesMetric, type ProductSeriesColumnKey } from "@/lib/netshop/product-scope-series-contract";
import type { ProductRow } from "../products/contract";
import { ProductPicture } from "../products/ProductsPrimitives";
import type { NetshopColumnProps } from "../shared/module-slots";
import {
  NetshopDeltaPill,
  NetshopDualAxisChart,
  NetshopHorizontalBars,
  NetshopSlideDrawer,
  NetshopSparkline,
  type NetshopChartPoint,
  type NetshopHBarItem,
} from "../shared/redesign-primitives";
import {
  panoramaGrainChange,
  panoramaPageButtons,
  panoramaPageSizeChange,
  panoramaPageSizes,
  panoramaSearchChange,
  panoramaSeriesColumnLabels,
  panoramaSeriesRows,
} from "./ui-state";
import type { PanoramaSectionKey, StorePanoramaResponse } from "./contract";
import "./integrated-panorama.css";

const SERIES_TABLE_COLUMNS: ProductSeriesColumnKey[] = [
  "payment",
  "quantity",
  "visitors",
  "customers",
  "conversion",
  "visitorValue",
  "refundPayment",
];

type ActiveKpi = "payment" | "visitors" | "conversion" | "promotion" | "refund";
type LeftTab = "traffic" | "search" | "category";
type RightTab = "changes" | "watchlist" | "ranks";
type DrawerState =
  | null
  | { kind: "product"; row: ProductRow }
  | { kind: "b2b" }
  | { kind: "workflow" }
  | { kind: "series"; focusDate?: string };

const fmtCny = (cents: number | null | undefined, compact = false) => {
  if (cents === null || cents === undefined || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  if (compact && Math.abs(yuan) >= 10000) {
    return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
  }
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

const fmtWanAxis = (cents: number) => {
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) return `${(yuan / 10000).toFixed(1)}万`;
  return yuan.toFixed(0);
};

const fmtInt = (v: number | null | undefined) =>
  v === null || v === undefined || !Number.isFinite(v) ? "—" : Math.round(v).toLocaleString("zh-CN");

const fmtPct = (v: number | null | undefined) =>
  v === null || v === undefined || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(2)}%`;

const fmtRoas = (v: number | null | undefined) =>
  v === null || v === undefined || !Number.isFinite(v) ? "—" : `${v.toFixed(2)}x`;

type AnyMetric = MetricValue | DerivedMoneyPerCountV1;

function metricNum(metric: AnyMetric | null | undefined): number | null {
  if (!metric || metric.value === null || !Number.isFinite(metric.value)) return null;
  if (metric.status !== "available" && metric.status !== "partial") return null;
  return metric.value;
}

function fmtAnyMetric(metric: AnyMetric | null | undefined): string {
  if (!metric) return "—";
  return metric.unit === "CNY_CENT_PER_COUNT"
    ? formatDerivedMoneyPerCount(metric)
    : formatMetric(metric);
}

function cmpVal(c: MetricComparison | null | undefined): { value: number | null; kind: "ratio" | "points" } {
  if (!c || c.status !== "available" || c.value === null) return { value: null, kind: "ratio" };
  return {
    value: c.value,
    kind: c.method === "percentage_points" ? "points" : "ratio",
  };
}

function RankChangeBadge({ change }: { change: number | null }) {
  if (change === null) return <span className="nr-delta" data-dir="flat">—</span>;
  if (change === 0) return <span className="nr-delta" data-dir="flat">持平</span>;
  return (
    <span className="nr-delta" data-dir={change > 0 ? "up" : "down"}>
      {change > 0 ? `▲ ${change}` : `▼ ${Math.abs(change)}`}
    </span>
  );
}

/** Pure-platform Store Analysis cockpit (zero ERP / zero Finance). */
export default function IntegratedStoreOverview({
  data,
  props,
  onSelect,
  onPromotion,
  onProducts,
  onRetry,
}: {
  data: StorePanoramaResponse;
  props: NetshopColumnProps;
  onSelect: (row: Pick<ProductRow, "identity">) => void;
  onPromotion: () => void;
  onProducts: () => void;
  onChapter: (id: PanoramaSectionKey) => void;
  onRetry: () => void;
}) {
  const product = data.sources.products.state === "ready" ? data.sources.products.data : null;
  const series = data.sources.productSeries.state === "ready" ? data.sources.productSeries.data : null;
  const promotion = data.sources.promotion.state === "ready" ? data.sources.promotion.data : null;
  const workflow = data.sources.workflow.state === "ready" ? data.sources.workflow.data : null;
  const insights = data.shopInsights ?? null;
  const trade = insights?.tradeOverview ?? null;
  const traffic = insights?.trafficSources ?? null;
  const searchWords = insights?.searchWords ?? null;
  const b2b = insights?.b2bSummary ?? null;
  const keywordRanks = insights?.keywordRanks ?? null;

  const [activeKpi, setActiveKpi] = useState<ActiveKpi>("payment");
  const [showBaseline, setShowBaseline] = useState(true);
  const [leftTabChoice, setLeftTabChoice] = useState<LeftTab | null>(null);
  const [rightTabChoice, setRightTabChoice] = useState<RightTab>("changes");
  const [wordQuery, setWordQuery] = useState("");
  const [wordScene, setWordScene] = useState("");
  const [searchDraft, setSearchDraft] = useState({ q: props.context.q, value: props.context.q });
  const [searchError, setSearchError] = useState("");
  const [drawer, setDrawer] = useState<DrawerState>(null);

  const searchInputValue = searchDraft.q === props.context.q ? searchDraft.value : props.context.q;
  const leftTab: LeftTab =
    leftTabChoice ?? (traffic?.items.length ? "traffic" : searchWords?.items.length ? "search" : "category");

  // Extract pure-platform sparkline series from productSeries & promotion trend
  const sparklines = useMemo(() => {
    const readSeries = (col: ProductSeriesColumnKey) =>
      series
        ? series.series.current.map((pt) => metricNum(restoreProductScopeSeriesMetric(series, pt, col)))
        : [];
    return {
      payment: readSeries("payment"),
      visitors: readSeries("visitors"),
      conversion: readSeries("conversion"),
      refund: readSeries("refundPayment"),
      spend: promotion ? promotion.sections.trend.items.map((pt) => metricNum(pt.metrics.spend)) : [],
    };
  }, [series, promotion]);

  // Build interactive chart points for the active KPI
  const chartSpec = (() => {
    if (activeKpi === "promotion") {
      const items = promotion?.sections.trend.items ?? [];
      const points: NetshopChartPoint[] = items.map((pt) => ({
        key: pt.startDate,
        label: pt.endDate !== pt.startDate ? `${pt.startDate} — ${pt.endDate}` : pt.startDate,
        shortLabel: pt.startDate.slice(5),
        primary: metricNum(pt.metrics.spend),
        secondary: metricNum(pt.metrics.roas),
        note: `归因成交 ${fmtAnyMetric(pt.metrics.attributedPayment)} · CPC ${fmtAnyMetric(pt.metrics.cpc)}`,
      }));
      return {
        title: "推广投入与归因回报走势",
        subtitle: "左轴推广花费（柱）× 右轴平台归因 ROAS（折线）· 同周期平台推广源",
        mode: "bar-line" as const,
        points,
        primaryLabel: "推广花费（元）",
        secondaryLabel: "推广 ROAS（倍）",
        baselineLabel: undefined,
        primaryColor: "#396149",
        secondaryColor: "#7c6bb8",
        formatPrimary: (v: number | null) => fmtCny(v),
        formatPrimaryAxis: fmtWanAxis,
        formatSecondary: (v: number | null) => fmtRoas(v),
        formatSecondaryAxis: (v: number) => `${v.toFixed(1)}x`,
      };
    }

    const cur = series?.series.current ?? [];
    const prev = series?.series.previous ?? [];
    const makePoints = (
      primaryCol: ProductSeriesColumnKey,
      secondaryCol?: ProductSeriesColumnKey,
    ): NetshopChartPoint[] =>
      cur.map((pt, idx) => {
        const pMetric = restoreProductScopeSeriesMetric(series!, pt, primaryCol);
        const sMetric = secondaryCol ? restoreProductScopeSeriesMetric(series!, pt, secondaryCol) : null;
        const bPt = showBaseline && props.context.previous ? prev[idx] : undefined;
        const bMetric = bPt ? restoreProductScopeSeriesMetric(series!, bPt, primaryCol) : null;
        return {
          key: pt.date,
          label: pt.endDate !== pt.date ? `${pt.date} — ${pt.endDate}` : pt.date,
          shortLabel: pt.date.slice(5),
          primary: metricNum(pMetric),
          secondary: sMetric ? metricNum(sMetric) : undefined,
          baseline: bMetric ? metricNum(bMetric) : undefined,
          baselineDate: bPt ? bPt.date.slice(5) : null,
        };
      });

    if (activeKpi === "payment") {
      return {
        title: "平台成交额（柱）× 转化率（折线）双轴走势",
        subtitle: `按${props.context.grain === "day" ? "日" : props.context.grain === "week" ? "自然周" : "自然月"}汇总 · 平台商品日报序列 · 缺日保持断点`,
        mode: "bar-line" as const,
        points: series ? makePoints("payment", "conversion") : [],
        primaryLabel: "平台成交额",
        secondaryLabel: "商品累计转化率",
        baselineLabel: showBaseline && props.context.previous ? "环比基期成交额" : undefined,
        primaryColor: "#396149",
        secondaryColor: "#d48a29",
        formatPrimary: (v: number | null) => fmtCny(v),
        formatPrimaryAxis: fmtWanAxis,
        formatSecondary: (v: number | null) => fmtPct(v),
        formatSecondaryAxis: (v: number) => `${(v * 100).toFixed(1)}%`,
      };
    }

    if (activeKpi === "visitors") {
      return {
        title: "商品访客累计走势",
        subtitle: "商品×日访客累计序列（全店去重 UV 见上方商智卡片）",
        mode: "area" as const,
        points: series ? makePoints("visitors") : [],
        primaryLabel: "商品访客累计（人次）",
        secondaryLabel: undefined,
        baselineLabel: showBaseline && props.context.previous ? "环比基期访客" : undefined,
        primaryColor: "#2d8a7e",
        secondaryColor: "#d48a29",
        formatPrimary: (v: number | null) => (v === null ? "—" : `${fmtInt(v)} 人次`),
        formatPrimaryAxis: (v: number) => fmtInt(v),
        formatSecondary: undefined,
        formatSecondaryAxis: undefined,
      };
    }

    if (activeKpi === "conversion") {
      return {
        title: "商品累计转化率走势",
        subtitle: "按汇总成交客户 / 汇总访客计算（周/月使用合计分子分母）",
        mode: "area" as const,
        points: series ? makePoints("conversion") : [],
        primaryLabel: "商品累计转化率",
        secondaryLabel: undefined,
        baselineLabel: showBaseline && props.context.previous ? "环比基期转化率" : undefined,
        primaryColor: "#d48a29",
        secondaryColor: "#396149",
        formatPrimary: (v: number | null) => fmtPct(v),
        formatPrimaryAxis: (v: number) => `${(v * 100).toFixed(1)}%`,
        formatSecondary: undefined,
        formatSecondaryAxis: undefined,
      };
    }

    return {
      title: "平台成功退款走势",
      subtitle: "平台商品日报退款金额（与 ERP 退货分口径）",
      mode: "area" as const,
      points: series ? makePoints("refundPayment") : [],
      primaryLabel: "平台退款金额",
      secondaryLabel: undefined,
      baselineLabel: showBaseline && props.context.previous ? "环比基期退款" : undefined,
      primaryColor: "#c84b58",
      secondaryColor: "#396149",
      formatPrimary: (v: number | null) => fmtCny(v),
      formatPrimaryAxis: fmtWanAxis,
      formatSecondary: undefined,
      formatSecondaryAxis: undefined,
    };
  })();

  // Compute platform refund ratio when both payment and refundPayment are available
  const paymentCents = metricNum(product?.sections.summary.payment);
  const refundCents = metricNum(product?.sections.summary.refundPayment);
  const refundRate =
    paymentCents !== null && paymentCents > 0 && refundCents !== null ? refundCents / paymentCents : null;

  // Filtered search words
  const filteredWords = useMemo(() => {
    if (!searchWords) return [];
    const q = wordQuery.trim().toLowerCase();
    return searchWords.items
      .filter((item) => {
        if (wordScene && item.scene !== wordScene) return false;
        if (q && !item.keyword.toLowerCase().includes(q)) return false;
        return true;
      })
      .slice(0, 12);
  }, [searchWords, wordQuery, wordScene]);

  // Build Plausible-style horizontal bars for Left Card
  const leftBars = useMemo<NetshopHBarItem[]>(() => {
    if (leftTab === "traffic") {
      return (traffic?.items ?? []).slice(0, 10).map((item) => ({
        key: item.channel,
        label: item.channel,
        sublabel: `访客 ${fmtInt(item.visitors)} · 转化 ${fmtPct(item.conversionRate)} · UV价值 ${fmtCny(item.uvValueCents)}`,
        value: item.transactionAmountCents ?? item.visitors ?? 0,
        primaryText: fmtCny(item.transactionAmountCents, true),
        secondaryText: fmtPct(item.conversionRate),
        tone: "brand",
      }));
    }
    if (leftTab === "search") {
      return filteredWords.map((item) => ({
        key: `${item.keyword}:${item.scene}`,
        label: item.keyword,
        sublabel: `${item.scene || "搜索"} · 点击 ${fmtInt(item.clicks)} · CTR ${fmtPct(item.ctr)} · CVR ${fmtPct(item.cvr)}`,
        value: item.transactionAmountCents ?? item.clicks ?? 0,
        primaryText: fmtCny(item.transactionAmountCents, true),
        secondaryText: `${fmtInt(item.transactionOrders)}单`,
        tone: "amber",
      }));
    }
    return (product?.sections.structure.categories ?? []).slice(0, 10).map((row, index) => ({
      key: `${row.label}:${index}`,
      label: row.label,
      sublabel: "来源类目标签占比",
      value: metricNum(row.payment) ?? 0,
      primaryText: formatMetric(row.payment),
      secondaryText: formatMetric(row.share),
      tone: "brand",
    }));
  }, [leftTab, traffic, filteredWords, product]);

  // Build growth/decline bars for Right Card
  const growthItems = useMemo<ProductRow[]>(
    () => (product?.sections.growth.state === "ready" ? (product.sections.growth.data.items as ProductRow[]).slice(0, 8) : []),
    [product],
  );
  const growthBars = useMemo<NetshopHBarItem[]>(() => {
    return growthItems.map((row) => {
      const delta = metricNum(row.paymentDelta);
      const prevCmp = cmpVal(row.comparisons.payment.previous);
      const dir = delta !== null ? (delta >= 0 ? "up" : "down") : "brand";
      return {
        key: JSON.stringify(row.identity),
        label: row.title,
        sublabel: `${row.identity.dimension.toUpperCase()} · ${row.identity.id} · 本期 ${formatMetric(row.metrics.payment)}`,
        value: delta ?? 0,
        primaryText:
          delta !== null
            ? `${delta > 0 ? "+" : ""}${fmtCny(delta, true)}`
            : formatMetric(row.metrics.payment),
        secondaryText:
          prevCmp.value !== null
            ? `${prevCmp.value > 0 ? "+" : ""}${(prevCmp.value * 100).toFixed(1)}%`
            : "—",
        tone: dir === "brand" ? "brand" : dir,
        onClick: () => setDrawer({ kind: "product", row }),
      };
    });
  }, [growthItems]);

  const growthSampleStats = useMemo(() => {
    let pos = 0;
    let neg = 0;
    let count = 0;
    for (const row of growthItems) {
      const delta = metricNum(row.paymentDelta);
      if (delta === null || delta === 0) continue;
      count += 1;
      if (delta > 0) pos += delta;
      else neg += delta;
    }
    return { pos, neg, net: pos + neg, count };
  }, [growthItems]);

  const seriesDetailRows = useMemo(
    () => (series ? panoramaSeriesRows(series, "current", SERIES_TABLE_COLUMNS, "payment") : []),
    [series],
  );

  const submitProductSearch = () => {
    try {
      props.onContextChange(panoramaSearchChange(searchInputValue));
      setSearchError("");
    } catch (error) {
      setSearchError(error instanceof Error ? error.message : "搜索内容无效");
    }
  };

  const pagination = product?.sections.pagination;
  const pageNumbers = pagination
    ? panoramaPageButtons(pagination.page, pagination.total, pagination.pageSize)
    : [];
  const rows: ProductRow[] = (product?.sections.items as ProductRow[] | undefined) ?? [];
  const watchlistRows: ProductRow[] = (product?.sections.efficiency.watchlist as ProductRow[] | undefined) ?? [];
  const changes = product?.sections.structure.changes;
  const efficiency = product?.sections.efficiency;
  const shopNameDisplay = data.context.effectiveScope.shopKeys
    .map((key) => key.replace("\u001f", " · "))
    .join("、");

  // Match keyword ranks for drawer product
  const drawerProductRanks = useMemo(() => {
    if (drawer?.kind !== "product" || !keywordRanks) return [];
    const pid = drawer.row.identity.id;
    return keywordRanks.items.filter(
      (item) => item.skuId === pid || (item.productName && drawer.row.title.includes(item.productName)),
    );
  }, [drawer, keywordRanks]);

  const payPrev = cmpVal(product?.sections.comparisons.payment.previous);
  const payYoy = cmpVal(product?.sections.comparisons.payment.yearAgo);
  const visPrev =
    trade && trade.visitors !== null
      ? { value: trade.visitorsChangeRatio, kind: "ratio" as const }
      : cmpVal(product?.sections.comparisons.visitors.previous);
  const visYoy = cmpVal(product?.sections.comparisons.visitors.yearAgo);
  const cvrPrev =
    trade && trade.conversionRate !== null
      ? {
          value: trade.conversionChangePoints !== null ? trade.conversionChangePoints * 100 : null,
          kind: "points" as const,
        }
      : cmpVal(product?.sections.comparisons.conversion.previous);
  const cvrYoy = cmpVal(product?.sections.comparisons.conversion.yearAgo);
  const spendPrev = cmpVal(promotion?.sections.comparisons.spend.previous);
  const roasVal = metricNum(promotion?.sections.summary.roas);
  const spendRateVal = metricNum(promotion?.sections.summary.spendRate);
  const refundPrev = cmpVal(product?.sections.comparisons.refundPayment.previous);

  return (
    <div className="nr-root si-redesign">
      {/* Platform source errors only (zero ERP/Finance errors shown) */}
      {(["products", "productSeries", "promotion"] as const).map((key) =>
        data.sources[key].state === "error" ? (
          <div className="nr-alert-banner" role="alert" key={key}>
            <span>
              <strong>
                {key === "products" ? "平台商品源" : key === "productSeries" ? "平台日序列" : "平台推广源"}读取失败：
              </strong>
              {data.sources[key].message}
            </span>
            <button type="button" className="nr-btn" onClick={onRetry}>
              重新读取
            </button>
          </div>
        ) : null,
      )}

      {/* 1. Five Dub-style clickable KPI cards */}
      <section className="nr-kpi-grid" aria-label="核心平台经营指标">
        <button
          type="button"
          className={`nr-kpi-card${activeKpi === "payment" ? " active" : ""}`}
          aria-pressed={activeKpi === "payment"}
          onClick={() => setActiveKpi("payment")}
        >
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">平台成交额</span>
            <span className="nr-kpi-tag">主图 · 柱线双轴</span>
          </div>
          <div className="nr-kpi-main">
            <strong className="nr-kpi-value">{fmtCny(paymentCents, true)}</strong>
            <NetshopSparkline values={sparklines.payment} color="#396149" label="成交额走势" />
          </div>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={payPrev.value} kind={payPrev.kind} />}
            {props.context.yearAgo && <NetshopDeltaPill label="同比" value={payYoy.value} kind={payYoy.kind} />}
            <span>件数 {product ? formatMetric(product.sections.summary.quantity) : "—"}</span>
          </div>
        </button>

        <button
          type="button"
          className={`nr-kpi-card${activeKpi === "visitors" ? " active" : ""}`}
          aria-pressed={activeKpi === "visitors"}
          onClick={() => setActiveKpi("visitors")}
        >
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">{trade?.visitors !== null && trade ? "全店去重 UV" : "商品访客累计"}</span>
            <span className="nr-kpi-tag">{trade?.visitors !== null && trade ? "商智全店" : "商品×日累计"}</span>
          </div>
          <div className="nr-kpi-main">
            <strong className="nr-kpi-value">
              {trade?.visitors !== null && trade
                ? fmtInt(trade.visitors)
                : product
                  ? fmtInt(metricNum(product.sections.summary.visitors))
                  : "—"}
            </strong>
            <NetshopSparkline values={sparklines.visitors} color="#2d8a7e" label="访客走势" />
          </div>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={visPrev.value} kind={visPrev.kind} />}
            {!trade?.visitors && props.context.yearAgo && (
              <NetshopDeltaPill label="同比" value={visYoy.value} kind={visYoy.kind} />
            )}
            <span>
              {trade?.visitors !== null && trade
                ? `覆盖 ${trade.coveredDays}/${trade.requestedDays} 天`
                : `UV价值 ${product ? fmtAnyMetric(product.sections.efficiency.visitorValue) : "—"}`}
            </span>
          </div>
        </button>

        <button
          type="button"
          className={`nr-kpi-card${activeKpi === "conversion" ? " active" : ""}`}
          aria-pressed={activeKpi === "conversion"}
          onClick={() => setActiveKpi("conversion")}
        >
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">
              {trade?.conversionRate !== null && trade ? "全店转化率" : "商品累计转化率"}
            </span>
            <span className="nr-kpi-tag">{trade?.conversionRate !== null && trade ? "商智全店" : "商品累计"}</span>
          </div>
          <div className="nr-kpi-main">
            <strong className="nr-kpi-value">
              {trade?.conversionRate !== null && trade
                ? fmtPct(trade.conversionRate)
                : fmtPct(metricNum(product?.sections.summary.conversion))}
            </strong>
            <NetshopSparkline values={sparklines.conversion} color="#d48a29" label="转化率走势" />
          </div>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={cvrPrev.value} kind={cvrPrev.kind} />}
            {!trade?.conversionRate && props.context.yearAgo && (
              <NetshopDeltaPill label="同比" value={cvrYoy.value} kind={cvrYoy.kind} />
            )}
            <span>
              {trade?.avgStaySeconds !== null && trade?.avgStaySeconds !== undefined
                ? `停留 ${trade.avgStaySeconds.toFixed(1)}s`
                : `加购率 ${fmtPct(metricNum(product?.sections.summary.addCartRate))}`}
            </span>
          </div>
        </button>

        <button
          type="button"
          className={`nr-kpi-card${activeKpi === "promotion" ? " active" : ""}`}
          aria-pressed={activeKpi === "promotion"}
          onClick={() => setActiveKpi("promotion")}
        >
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">推广花费 / ROI</span>
            <span className="nr-kpi-tag">ROAS {fmtRoas(roasVal)}</span>
          </div>
          <div className="nr-kpi-main">
            <strong className="nr-kpi-value">
              {fmtCny(metricNum(promotion?.sections.summary.spend), true)}
            </strong>
            <NetshopSparkline values={sparklines.spend} color="#7c6bb8" label="推广花费走势" />
          </div>
          <div className="nr-kpi-foot">
            {props.context.previous && (
              <NetshopDeltaPill label="环比" value={spendPrev.value} kind={spendPrev.kind} />
            )}
            <span>费率 {fmtPct(spendRateVal)}</span>
          </div>
        </button>

        <button
          type="button"
          className={`nr-kpi-card${activeKpi === "refund" ? " active" : ""}`}
          aria-pressed={activeKpi === "refund"}
          onClick={() => setActiveKpi("refund")}
        >
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">平台退款</span>
            <span className="nr-kpi-tag">
              {refundRate !== null ? `占比 ${(refundRate * 100).toFixed(1)}%` : "平台口径"}
            </span>
          </div>
          <div className="nr-kpi-main">
            <strong className="nr-kpi-value">{fmtCny(refundCents, true)}</strong>
            <NetshopSparkline values={sparklines.refund} color="#c84b58" label="平台退款走势" />
          </div>
          <div className="nr-kpi-foot">
            {props.context.previous && (
              <NetshopDeltaPill label="环比" value={refundPrev.value} kind={refundPrev.kind} />
            )}
            <span>商品日报成功退款</span>
          </div>
        </button>
      </section>

      {/* 2. Primary Interactive Dual-Axis Trend Chart with inline Day/Week/Month switcher */}
      <section className="nr-card">
        <header className="nr-card-head">
          <div>
            <h2>{chartSpec.title}</h2>
            <p className="nr-card-sub">
              {shopNameDisplay} · {chartSpec.subtitle}
            </p>
          </div>
          <div className="nr-card-actions">
            <div className="nr-seg" role="group" aria-label="经营主趋势时间粒度">
              {(
                [
                  ["day", "按日"],
                  ["week", "自然周"],
                  ["month", "自然月"],
                ] as const
              ).map(([grain, label]) => (
                <button
                  key={grain}
                  type="button"
                  aria-pressed={props.context.grain === grain}
                  onClick={() => props.onContextChange(panoramaGrainChange(grain))}
                >
                  {label}
                </button>
              ))}
            </div>
            {activeKpi !== "promotion" && props.context.previous && (
              <label className="nr-check-pill">
                <input
                  type="checkbox"
                  checked={showBaseline}
                  onChange={(event) => setShowBaseline(event.target.checked)}
                />
                <span>环比虚线</span>
              </label>
            )}
            {series && (
              <button
                type="button"
                className="nr-btn"
                onClick={() => setDrawer({ kind: "series" })}
              >
                分期明细 ({seriesDetailRows.length})
              </button>
            )}
            {activeKpi === "promotion" && (
              <button type="button" className="nr-btn nr-btn-primary" onClick={onPromotion}>
                推广专题 →
              </button>
            )}
          </div>
        </header>
        <div className="nr-card-body">
          <NetshopDualAxisChart
            mode={chartSpec.mode}
            points={chartSpec.points}
            primaryLabel={chartSpec.primaryLabel}
            secondaryLabel={chartSpec.secondaryLabel}
            baselineLabel={chartSpec.baselineLabel}
            primaryColor={chartSpec.primaryColor}
            secondaryColor={chartSpec.secondaryColor}
            formatPrimary={chartSpec.formatPrimary}
            formatPrimaryAxis={chartSpec.formatPrimaryAxis}
            formatSecondary={chartSpec.formatSecondary}
            formatSecondaryAxis={chartSpec.formatSecondaryAxis}
            onSelectPoint={
              activeKpi !== "promotion" && series
                ? (point) => setDrawer({ kind: "series", focusDate: point.key })
                : undefined
            }
          />
        </div>
      </section>

      {/* 3. Middle 2-Column Diagnostic Split */}
      <div className="nr-grid-2">
        {/* Left: Plausible-style Traffic Sources / Search Words / Category Share */}
        <section className="nr-card">
          <header className="nr-card-head">
            <div>
              <h2>
                {leftTab === "traffic"
                  ? "流量来源分布"
                  : leftTab === "search"
                    ? "进店搜索词 TOP"
                    : "来源类目成交结构"}
              </h2>
              <p className="nr-card-sub">
                {leftTab === "traffic"
                  ? traffic
                    ? `商智全端渠道 · 覆盖 ${traffic.coveredDays}/${traffic.requestedDays} 天 · 跨渠道访客不可直接相加`
                    : "当前平台或周期暂无商智流量来源明细"
                  : leftTab === "search"
                    ? searchWords
                      ? `商智搜索词 · 共 ${searchWords.totalKeywords} 词 · 按成交/点击排序`
                      : "当前平台或周期暂无商智进店搜索词明细"
                    : "按平台来源类目标签汇总完整集合成交占比"}
              </p>
            </div>
            <div className="nr-seg" role="tablist" aria-label="流量与结构视角">
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === "traffic"}
                onClick={() => setLeftTabChoice("traffic")}
              >
                流量来源
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === "search"}
                onClick={() => setLeftTabChoice("search")}
              >
                搜索词
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === "category"}
                onClick={() => setLeftTabChoice("category")}
              >
                类目
              </button>
            </div>
          </header>
          <div className="nr-card-body">
            {leftTab === "search" && searchWords && (
              <div style={{ display: "flex", gap: 8, marginBottom: 10, flexWrap: "wrap" }}>
                <input
                  type="search"
                  className="nr-search-input"
                  style={{ flex: 1, minWidth: 140 }}
                  aria-label="筛选进店搜索词"
                  placeholder="输入关键词快速过滤..."
                  value={wordQuery}
                  onChange={(event) => setWordQuery(event.target.value)}
                />
                {searchWords.scenes.length > 0 && (
                  <select
                    className="nr-select"
                    aria-label="搜索词场景"
                    value={wordScene}
                    onChange={(event) => setWordScene(event.target.value)}
                  >
                    <option value="">全部场景</option>
                    {searchWords.scenes.map((scene) => (
                      <option key={scene} value={scene}>
                        {scene}
                      </option>
                    ))}
                  </select>
                )}
              </div>
            )}
            <NetshopHorizontalBars
              items={leftBars}
              emptyText={
                leftTab === "traffic"
                  ? "当前店铺/周期未导入商智流量来源报表，可切换至「类目」查看成交结构。"
                  : leftTab === "search"
                    ? "暂无匹配的进店搜索词记录。"
                    : "暂无来源类目成交贡献数据。"
              }
            />
          </div>
        </section>

        {/* Right: Comparable Product Growth/Decline Contributors & Watchlist & Keyword Ranks */}
        <section className="nr-card">
          <header className="nr-card-head">
            <div>
              <h2>
                {rightTabChoice === "changes"
                  ? "可比商品涨跌贡献"
                  : rightTabChoice === "watchlist"
                    ? "高访客低转化关注"
                    : "主推款关键词排名"}
              </h2>
              <p className="nr-card-sub">
                {rightTabChoice === "changes"
                  ? product
                    ? metricNum(changes?.netChange) !== null
                      ? `全集配对 ${product.sections.structure.qualification.paired} 款 · 净变化 ${changes ? formatMetric(changes.netChange) : "—"}`
                      : growthSampleStats.count > 0
                        ? `全集基期局部缺日，已展示 ${growthSampleStats.count} 款核心涨跌贡献（非全店净增）`
                        : `全集配对 ${product.sections.structure.qualification.paired} 款 · 净变化 —`
                    : "等待平台商品比较数据"
                  : rightTabChoice === "watchlist"
                    ? efficiency
                      ? `访客 ≥ ${efficiency.rules.minimumVisitors} 且转化 < ${(efficiency.rules.maximumConversion * 100).toFixed(2)}% · 命中 ${efficiency.qualified}/${efficiency.scanned}`
                      : "等待流量转化关注规则"
                    : keywordRanks
                      ? `截至 ${keywordRanks.latestDate} · 前 ${keywordRanks.summary.topRankThreshold} 名 ${keywordRanks.summary.inTopLatest} 组`
                      : "当前店铺暂无商智排名定位数据"}
              </p>
            </div>
            <div className="nr-seg" role="tablist" aria-label="异动诊断视角">
              <button
                type="button"
                role="tab"
                aria-selected={rightTabChoice === "changes"}
                onClick={() => setRightTabChoice("changes")}
              >
                涨跌贡献
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={rightTabChoice === "watchlist"}
                onClick={() => setRightTabChoice("watchlist")}
              >
                转化关注{efficiency && efficiency.qualified > 0 ? ` (${efficiency.qualified})` : ""}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={rightTabChoice === "ranks"}
                onClick={() => setRightTabChoice("ranks")}
              >
                排名定位
              </button>
            </div>
          </header>
          <div className="nr-card-body">
            {rightTabChoice === "changes" && (
              <>
                {changes && (
                  metricNum(changes.netChange) !== null ? (
                    <div className="si-change-summary">
                      <div>
                        <span>正向拉动</span>
                        <strong className="si-tone-up">{formatMetric(changes.growthPayment)}</strong>
                      </div>
                      <div>
                        <span>负向拖累</span>
                        <strong className="si-tone-down">{formatMetric(changes.declinePayment)}</strong>
                      </div>
                      <div>
                        <span>可比净增</span>
                        <strong>{formatMetric(changes.netChange)}</strong>
                      </div>
                    </div>
                  ) : growthSampleStats.count > 0 ? (
                    <div className="si-change-summary">
                      <div>
                        <span>已展示拉动</span>
                        <strong className="si-tone-up">+{fmtCny(growthSampleStats.pos, true)}</strong>
                      </div>
                      <div>
                        <span>已展示拖累</span>
                        <strong className="si-tone-down">{fmtCny(growthSampleStats.neg, true)}</strong>
                      </div>
                      <div>
                        <span>已展示合计</span>
                        <strong title="因全集基期局部缺日，此处仅合计下方已配对异动商品">
                          {growthSampleStats.net > 0 ? "+" : ""}
                          {fmtCny(growthSampleStats.net, true)}
                        </strong>
                      </div>
                    </div>
                  ) : (
                    <div className="si-change-summary">
                      <div>
                        <span>正向拉动</span>
                        <strong className="si-tone-up">—</strong>
                      </div>
                      <div>
                        <span>负向拖累</span>
                        <strong className="si-tone-down">—</strong>
                      </div>
                      <div>
                        <span>可比净增</span>
                        <strong>—</strong>
                      </div>
                    </div>
                  )
                )}
                <NetshopHorizontalBars
                  items={growthBars}
                  emptyText="当前范围没有可比两期商品涨跌贡献明细。"
                />
              </>
            )}

            {rightTabChoice === "watchlist" && (
              <NetshopHorizontalBars
                items={watchlistRows.slice(0, 8).map((row) => ({
                  key: JSON.stringify(row.identity),
                  label: row.title,
                  sublabel: `${row.identity.dimension.toUpperCase()} · ${row.identity.id} · 成交 ${formatMetric(row.metrics.payment)}`,
                  value: metricNum(row.metrics.visitors) ?? 0,
                  primaryText: `${formatMetric(row.metrics.visitors)} 访客`,
                  secondaryText: formatMetric(row.metrics.conversion),
                  tone: "amber",
                  onClick: () => setDrawer({ kind: "product", row }),
                }))}
                emptyText="当前范围没有命中高访客低转化关注阈值的商品。"
              />
            )}

            {rightTabChoice === "ranks" &&
              (keywordRanks && keywordRanks.items.length > 0 ? (
                <div className="nr-table-wrap">
                  <table className="nr-table">
                    <thead>
                      <tr>
                        <th className="left">关键词 / 商品</th>
                        <th>排名</th>
                        <th>较昨日</th>
                        <th>近 7 天</th>
                      </tr>
                    </thead>
                    <tbody>
                      {keywordRanks.items.slice(0, 8).map((item) => (
                        <tr key={`${item.skuId}:${item.keyword}`}>
                          <td className="left">
                            <div style={{ fontWeight: 600 }}>{item.keyword}</div>
                            <small style={{ color: "#6e7e74" }}>
                              {item.productName || item.skuId}
                            </small>
                          </td>
                          <td>
                            <strong>{item.latestRank ?? "—"}</strong>
                          </td>
                          <td>
                            <RankChangeBadge change={item.changeVsYesterday} />
                          </td>
                          <td>
                            <NetshopSparkline
                              values={item.series.map((v) => (v === null ? null : -v))}
                              color="#396149"
                              width={68}
                              height={20}
                              label={`${item.keyword}近7天排名`}
                            />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="nr-empty-box">当前店铺暂无商智排名定位记录（仅京东商智支持）。</div>
              ))}
          </div>
        </section>
      </div>

      {/* 4. Platform Synergy 3-Pill Strip */}
      <section className="nr-synergy-strip" aria-label="平台协同速览">
        <button
          type="button"
          className="nr-synergy-pill"
          onClick={() => setDrawer({ kind: "b2b" })}
        >
          <div className="nr-synergy-meta">
            <span>企业购子集（jd_b2b · 不重复相加）</span>
            <strong>
              {b2b
                ? `${fmtCny(b2b.paymentCents, true)}${b2b.shareOfShopPayment !== null ? ` · 占全店 ${fmtPct(b2b.shareOfShopPayment)}` : ""}`
                : "当前周期未导入企业购明细"}
            </strong>
            <small>
              {b2b ? `${fmtInt(b2b.orders)} 单 / ${fmtInt(b2b.quantity)} 件 / ${fmtInt(b2b.customers)} 人次` : "支持 JD 企业购出库商品与区域分布"}
            </small>
          </div>
          <span className="nr-synergy-arrow">详情 →</span>
        </button>

        <button
          type="button"
          className="nr-synergy-pill"
          onClick={onPromotion}
        >
          <div className="nr-synergy-meta">
            <span>平台推广归因（同店同周期）</span>
            <strong>
              {promotion
                ? `归因成交 ${formatMetric(promotion.sections.summary.attributedPayment)} · ROAS ${fmtRoas(roasVal)}`
                : "当前周期暂无推广数据"}
            </strong>
            <small>
              {promotion
                ? `点击 ${fmtAnyMetric(promotion.sections.summary.clicks)} · CTR ${fmtAnyMetric(promotion.sections.summary.ctr)} · CPC ${fmtAnyMetric(promotion.sections.summary.cpc)}`
                : "点击进入推广分析排查计划与关键词"}
            </small>
          </div>
          <span className="nr-synergy-arrow">推广分析 →</span>
        </button>

        <button
          type="button"
          className="nr-synergy-pill"
          onClick={() => setDrawer({ kind: "workflow" })}
        >
          <div className="nr-synergy-meta">
            <span>本店经营事件记录</span>
            <strong>
              {workflow && workflow.items.length > 0
                ? `${workflow.pagination.total} 条记录 · ${workflow.items[0].title}`
                : "本期暂无登记经营事件"}
            </strong>
            <small>
              {workflow && workflow.items.length > 0
                ? `最近：${workflow.items[0].occurredAt.slice(0, 10)} · ${workflow.items[0].eventType}`
                : "记录与趋势并列参考，不作为因果推断"}
            </small>
          </div>
          <span className="nr-synergy-arrow">查看 →</span>
        </button>
      </section>

      {/* 5. Bottom Focus Products TOP Table (Full-width + server search & pagination + right drawer) */}
      <section className="nr-card">
        <header className="nr-card-head">
          <div>
            <h2>重点商品经营明细</h2>
            <p className="nr-card-sub">
              {product
                ? `共 ${fmtInt(product.sections.counts.dataProducts.value)} 款有数据商品（成交 ${fmtInt(product.sections.counts.tradedProducts.value)} 款 · TOP5 占比 ${formatMetric(product.sections.structure.top5Share)}）· 点击行右侧抽屉快速诊断`
                : "平台商品明细当前不可用"}
            </p>
          </div>
          <div className="nr-card-actions">
            <form
              onSubmit={(event) => {
                event.preventDefault();
                submitProductSearch();
              }}
              style={{ display: "inline-flex", gap: 6, alignItems: "center" }}
            >
              <input
                type="search"
                className="nr-search-input"
                data-panorama-focus="search"
                aria-label="搜索商品ID或标题名称"
                placeholder="搜索商品 ID / 标题..."
                maxLength={120}
                value={searchInputValue}
                onChange={(event) => {
                  setSearchError("");
                  setSearchDraft({ q: props.context.q, value: event.target.value });
                }}
              />
              <button type="submit" className="nr-btn">
                搜索
              </button>
              {props.context.q && (
                <button
                  type="button"
                  className="nr-btn"
                  onClick={() => {
                    setSearchError("");
                    setSearchDraft({ q: "", value: "" });
                    props.onContextChange(panoramaSearchChange(""));
                  }}
                >
                  清空
                </button>
              )}
            </form>
            <button type="button" className="nr-btn nr-btn-primary" onClick={onProducts}>
              进入商品表现 ↗
            </button>
          </div>
        </header>
        {searchError && (
          <div className="nr-alert-banner" style={{ margin: "10px 16px 0" }} role="alert">
            {searchError}
          </div>
        )}
        <div className="nr-table-wrap">
          <table className="nr-table">
            <thead>
              <tr>
                <th className="left">商品 / 精确 ID</th>
                <th className="left">来源类目</th>
                <th>平台成交额</th>
                <th>成交件数</th>
                <th>访客累计</th>
                <th>累计转化率</th>
                <th>变化金额</th>
                {props.context.previous && <th>成交环比</th>}
                <th>平台退款</th>
                <th>诊断</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const prev = cmpVal(row.comparisons.payment.previous);
                const delta = metricNum(row.paymentDelta);
                return (
                  <tr
                    key={JSON.stringify(row.identity)}
                    className="clickable"
                    onClick={() => setDrawer({ kind: "product", row })}
                  >
                    <td className="left">
                      <div className="nr-product-cell">
                        <ProductPicture title={row.title} url={row.imageUrl} imageStatus={row.imageStatus} />
                        <div className="nr-product-meta">
                          <button
                            type="button"
                            className="nr-product-title"
                            title={row.title}
                            onClick={(event) => {
                              event.stopPropagation();
                              setDrawer({ kind: "product", row });
                            }}
                          >
                            {row.title}
                          </button>
                          <small>
                            {row.identity.dimension.toUpperCase()} · {row.identity.id}
                          </small>
                        </div>
                      </div>
                    </td>
                    <td className="left" style={{ color: "#6e7e74" }}>
                      {row.category ?? "—"}
                    </td>
                    <td>
                      <strong>{formatMetric(row.metrics.payment)}</strong>
                    </td>
                    <td>{formatMetric(row.metrics.quantity)}</td>
                    <td>{formatMetric(row.metrics.visitors)}</td>
                    <td>{formatMetric(row.metrics.conversion)}</td>
                    <td>
                      {delta !== null ? (
                        <span className={delta > 0 ? "si-tone-up" : delta < 0 ? "si-tone-down" : ""}>
                          {delta > 0 ? "+" : ""}
                          {fmtCny(delta, true)}
                        </span>
                      ) : (
                        "—"
                      )}
                    </td>
                    {props.context.previous && (
                      <td>
                        <NetshopDeltaPill value={prev.value} kind={prev.kind} />
                      </td>
                    )}
                    <td>{formatMetric(row.metrics.refundPayment)}</td>
                    <td>
                      <button
                        type="button"
                        className="nr-btn-ghost"
                        onClick={(event) => {
                          event.stopPropagation();
                          setDrawer({ kind: "product", row });
                        }}
                      >
                        详情 →
                      </button>
                    </td>
                  </tr>
                );
              })}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={props.context.previous ? 10 : 9}>
                    <div className="nr-empty-box">
                      {pagination && pagination.total > 0
                        ? "当前页没有商品，请调整页码。"
                        : data.tableScope.q
                          ? "没有匹配当前 ID 或标题名称的商品。"
                          : "当前范围没有商品经营记录。"}
                    </div>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {pagination && (
          <footer className="nr-table-footer" aria-label="重点商品底部分页">
            <span>
              第 {pagination.page} / {Math.max(1, Math.ceil(pagination.total / pagination.pageSize))} 页 · 共{" "}
              {fmtInt(pagination.total)} 款 · 本页 {pagination.returned} 款（搜索仅过滤商品表，不改变顶部全店汇总）
            </span>
            <div className="nr-pager">
              <select
                className="nr-select"
                aria-label="全景商品每页条数"
                data-panorama-focus="pageSize"
                value={pagination.pageSize}
                onChange={(event) => props.onContextChange(panoramaPageSizeChange(Number(event.target.value)))}
              >
                {panoramaPageSizes.map((size) => (
                  <option key={size} value={size}>
                    {size} 条/页
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="nr-btn"
                disabled={pagination.page <= 1}
                onClick={() => props.onContextChange({ page: pagination.page - 1, section: "products" })}
              >
                上一页
              </button>
              {pageNumbers.map((page, idx) =>
                page === null ? (
                  <span key={`g-${idx}`} aria-hidden="true">
                    …
                  </span>
                ) : (
                  <button
                    key={page}
                    type="button"
                    className={`nr-btn${page === pagination.page ? " nr-btn-primary" : ""}`}
                    aria-current={page === pagination.page ? "page" : undefined}
                    onClick={() => props.onContextChange({ page, section: "products" })}
                  >
                    {page}
                  </button>
                ),
              )}
              <button
                type="button"
                className="nr-btn"
                disabled={!pagination.hasMore || pagination.page >= 10000}
                onClick={() => props.onContextChange({ page: pagination.page + 1, section: "products" })}
              >
                下一页
              </button>
            </div>
          </footer>
        )}
      </section>

      {/* Slide-Over Diagnostic Drawers */}
      <NetshopSlideDrawer
        open={drawer?.kind === "product"}
        title={drawer?.kind === "product" ? drawer.row.title : ""}
        subtitle={
          drawer?.kind === "product"
            ? `${drawer.row.identity.platform} · ${drawer.row.identity.shopName} · ${drawer.row.identity.dimension.toUpperCase()} ${drawer.row.identity.id}`
            : undefined
        }
        onClose={() => setDrawer(null)}
        footer={
          drawer?.kind === "product" ? (
            <>
              <span style={{ fontSize: 11, color: "#6e7e74" }}>保留当前店铺与统计周期</span>
              <button
                type="button"
                className="nr-btn nr-btn-primary"
                onClick={() => {
                  const target = drawer.row;
                  setDrawer(null);
                  onSelect(target);
                }}
              >
                进入商品表现深度诊断 →
              </button>
            </>
          ) : undefined
        }
      >
        {drawer?.kind === "product" && (
          <>
            <div style={{ display: "flex", gap: 12, alignItems: "center" }}>
              <ProductPicture
                title={drawer.row.title}
                url={drawer.row.imageUrl}
                imageStatus={drawer.row.imageStatus}
              />
              <div style={{ fontSize: 12, color: "#4e6456" }}>
                <div>来源类目：{drawer.row.category ?? "来源未提供"}</div>
                <div>
                  成交覆盖：{drawer.row.metrics.payment.status === "available" ? "本期完整" : "存在缺日或字段受限"}
                </div>
              </div>
            </div>
            <div className="nr-drawer-kpis">
              <div className="nr-drawer-kpi">
                <span>平台成交额</span>
                <strong>{formatMetric(drawer.row.metrics.payment)}</strong>
                <small>
                  <NetshopDeltaPill
                    label="环比"
                    value={cmpVal(drawer.row.comparisons.payment.previous).value}
                    kind={cmpVal(drawer.row.comparisons.payment.previous).kind}
                  />
                </small>
              </div>
              <div className="nr-drawer-kpi">
                <span>成交件数</span>
                <strong>{formatMetric(drawer.row.metrics.quantity)}</strong>
                <small>
                  变化额 {drawer.row.paymentDelta ? formatMetric(drawer.row.paymentDelta) : "—"}
                </small>
              </div>
              <div className="nr-drawer-kpi">
                <span>商品访客累计</span>
                <strong>{formatMetric(drawer.row.metrics.visitors)}</strong>
                <small>商品×日累计（非去重）</small>
              </div>
              <div className="nr-drawer-kpi">
                <span>商品累计转化率</span>
                <strong>{formatMetric(drawer.row.metrics.conversion)}</strong>
                <small>平台退款 {formatMetric(drawer.row.metrics.refundPayment)}</small>
              </div>
            </div>
            {drawerProductRanks.length > 0 && (
              <div className="nr-drawer-section">
                <h4>匹配到的关键词曝光排名（商智排名定位）</h4>
                <div className="nr-table-wrap">
                  <table className="nr-table">
                    <thead>
                      <tr>
                        <th className="left">关键词</th>
                        <th>当前排名</th>
                        <th>较昨日</th>
                      </tr>
                    </thead>
                    <tbody>
                      {drawerProductRanks.map((r) => (
                        <tr key={`${r.skuId}:${r.keyword}`}>
                          <td className="left">{r.keyword}</td>
                          <td>
                            <strong>{r.latestRank ?? "—"}</strong>
                          </td>
                          <td>
                            <RankChangeBadge change={r.changeVsYesterday} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </>
        )}
      </NetshopSlideDrawer>

      <NetshopSlideDrawer
        open={drawer?.kind === "b2b"}
        title="企业购子集明细（jd_b2b）"
        subtitle={
          b2b
            ? `已覆盖 ${b2b.coveredDays}/${b2b.requestedDays} 天 · 属于全店成交子集，不重复相加`
            : "当前周期暂无企业购记录"
        }
        onClose={() => setDrawer(null)}
      >
        {b2b ? (
          <>
            <div className="nr-drawer-kpis">
              <div className="nr-drawer-kpi">
                <span>企业购出库金额</span>
                <strong>{fmtCny(b2b.paymentCents, true)}</strong>
                <small>
                  {b2b.shareOfShopPayment !== null
                    ? `占全店 ${fmtPct(b2b.shareOfShopPayment)}`
                    : "占比待全店覆盖完整"}
                </small>
              </div>
              <div className="nr-drawer-kpi">
                <span>出库单量 / 件数</span>
                <strong>
                  {fmtInt(b2b.orders)} 单 / {fmtInt(b2b.quantity)} 件
                </strong>
                <small>出库人数累计 {fmtInt(b2b.customers)}</small>
              </div>
            </div>
            {b2b.byBu.length > 0 && (
              <div className="nr-drawer-section">
                <h4>业务类型分布</h4>
                <NetshopHorizontalBars
                  items={b2b.byBu.map((row) => ({
                    key: row.bu,
                    label: row.bu,
                    sublabel: `${fmtInt(row.orders)} 单 · ${fmtInt(row.quantity)} 件`,
                    value: row.paymentCents,
                    primaryText: fmtCny(row.paymentCents, true),
                  }))}
                />
              </div>
            )}
            {b2b.topProducts.length > 0 && (
              <div className="nr-drawer-section">
                <h4>企业购 TOP 商品</h4>
                <div className="nr-table-wrap">
                  <table className="nr-table">
                    <thead>
                      <tr>
                        <th className="left">商品 / SKU</th>
                        <th>出库金额</th>
                        <th>件数</th>
                      </tr>
                    </thead>
                    <tbody>
                      {b2b.topProducts.map((item) => (
                        <tr key={`${item.skuId}:${item.productName}`}>
                          <td className="left">
                            <div>{item.productName}</div>
                            <small style={{ color: "#6e7e74" }}>{item.skuId}</small>
                          </td>
                          <td>
                            <strong>{fmtCny(item.paymentCents)}</strong>
                          </td>
                          <td>{fmtInt(item.quantity)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
            {b2b.topProvinces.length > 0 && (
              <div className="nr-drawer-section">
                <h4>区域分布 TOP</h4>
                <NetshopHorizontalBars
                  items={b2b.topProvinces.map((row) => ({
                    key: row.province,
                    label: row.province,
                    sublabel: `${fmtInt(row.orders)} 单 · ${fmtInt(row.quantity)} 件`,
                    value: row.paymentCents,
                    primaryText: fmtCny(row.paymentCents, true),
                  }))}
                />
              </div>
            )}
          </>
        ) : (
          <div className="nr-empty-box">当前店铺和日期范围内尚未导入企业购（jd_b2b）明细。</div>
        )}
      </NetshopSlideDrawer>

      <NetshopSlideDrawer
        open={drawer?.kind === "workflow"}
        title="本店经营事件记录"
        subtitle="按事件原发生时间筛选，与经营走势并列参考，不作为自动因果结论"
        onClose={() => setDrawer(null)}
        footer={
          <button
            type="button"
            className="nr-btn"
            onClick={() => {
              setDrawer(null);
              props.onNavigate("workflow");
            }}
          >
            前往运营事务中心 →
          </button>
        }
      >
        {workflow && workflow.items.length > 0 ? (
          <div style={{ display: "grid", gap: 8 }}>
            {workflow.items.map((item) => (
              <div key={item.id} className="nr-drawer-kpi">
                <span>
                  {item.occurredAt.slice(0, 16).replace("T", " ")} · {item.eventType} · {item.status}
                </span>
                <strong style={{ fontSize: 13 }}>{item.title}</strong>
              </div>
            ))}
          </div>
        ) : (
          <div className="nr-empty-box">当前周期内本店暂无已登记的经营事件。</div>
        )}
      </NetshopSlideDrawer>

      <NetshopSlideDrawer
        open={drawer?.kind === "series"}
        title={`平台分${props.context.grain === "day" ? "日" : props.context.grain === "week" ? "周" : "月"}序列明细`}
        subtitle={
          series
            ? `实际范围 ${series.context.periods.current.startDate} — ${series.context.periods.current.endDate} · 共 ${seriesDetailRows.length} 个桶`
            : undefined
        }
        onClose={() => setDrawer(null)}
      >
        <div className="nr-table-wrap">
          <table className="nr-table">
            <thead>
              <tr>
                <th className="left">日期 / 截段</th>
                {SERIES_TABLE_COLUMNS.map((col) => (
                  <th key={col}>{panoramaSeriesColumnLabels[col]}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {seriesDetailRows.map((row) => (
                <tr
                  key={row.date}
                  className={drawer?.kind === "series" && drawer.focusDate === row.date ? "selected" : undefined}
                >
                  <td className="left">
                    <strong>{row.date}</strong>
                    {row.endDate !== row.date && <small style={{ display: "block", color: "#6e7e74" }}>至 {row.endDate}</small>}
                  </td>
                  {row.metrics.map(({ key, metric }) => (
                    <td key={key}>{fmtAnyMetric(metric)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </NetshopSlideDrawer>
    </div>
  );
}
