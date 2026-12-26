"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  encodeProductIdentity,
  formatDerivedMoneyPerCount,
  formatMetric,
  type DerivedMoneyPerCountV1,
  type MetricComparison,
  type MetricValue,
} from "@/lib/netshop/insights-contract";
import type { NetshopColumnProps } from "../shared/module-slots";
import { InsightListPagination } from "../shared/components";
import {
  NetshopDeltaPill,
  NetshopHorizontalBars,
  NetshopQuadrantScatter,
  NetshopSlideDrawer,
  type NetshopHBarItem,
  type NetshopScatterPoint,
} from "../shared/redesign-primitives";
import type { ProductInsightsResponse, ProductRow } from "./contract";
import { ProductPicture } from "./ProductsPrimitives";
import { KeywordRanksPanel } from "./KeywordRanksPanel";
import { ProductsPeriodTable } from "./ProductsPeriodTable";
import { productSortOptions, type ProductsUiChange, type ProductsUiState } from "./ui-state";
import "./integrated-performance.css";

export type ProductsTableMode = "products" | "period" | "category";

export type LocalProductGroup = {
  id: string;
  name: string;
  tokens: string[];
};

export type ActiveProductGroupFilter =
  | null
  | { kind: "watchlist" }
  | { kind: "custom"; group: LocalProductGroup };

type AnyMetric = MetricValue | DerivedMoneyPerCountV1;

function metricNum(m: AnyMetric | null | undefined): number | null {
  if (!m || m.value === null || !Number.isFinite(m.value)) return null;
  if (m.status !== "available" && m.status !== "partial") return null;
  return m.value;
}

function fmtAny(m: AnyMetric | null | undefined): string {
  if (!m) return "—";
  return m.unit === "CNY_CENT_PER_COUNT" ? formatDerivedMoneyPerCount(m) : formatMetric(m);
}

function fmtCnyCompact(cents: number | null | undefined): string {
  if (cents === null || cents === undefined || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) {
    return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
  }
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function cmpVal(c: MetricComparison | null | undefined): { value: number | null; kind: "ratio" | "points" } {
  if (!c || c.status !== "available" || c.value === null) return { value: null, kind: "ratio" };
  return { value: c.value, kind: c.method === "percentage_points" ? "points" : "ratio" };
}

function ProductSearch({ query, onApply }: { query: string; onApply: (query: string) => void }) {
  const [draft, setDraft] = useState(query);
  const composing = useRef(false);
  useEffect(() => setDraft(query), [query]);
  return (
    <form
      style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
      onSubmit={(event) => {
        event.preventDefault();
        if (!composing.current) onApply(draft);
      }}
    >
      <input
        className="nr-search-input"
        aria-label="表内搜索商品名称、ID或商家码"
        maxLength={120}
        value={draft}
        placeholder="名称、ID、商家码 · Enter 搜索"
        onChange={(event) => setDraft(event.target.value)}
        onCompositionStart={() => {
          composing.current = true;
        }}
        onCompositionEnd={() => {
          composing.current = false;
        }}
        onKeyDown={(event) => {
          if (
            event.key === "Enter" &&
            (composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229)
          ) {
            event.preventDefault();
          }
        }}
      />
      <button type="submit" className="nr-btn">
        搜索
      </button>
      {query && (
        <button
          type="button"
          className="nr-btn"
          onClick={() => {
            setDraft("");
            onApply("");
          }}
        >
          清空
        </button>
      )}
    </form>
  );
}

/** Pure-platform Products Performance (Finalized Plan A + Screenshot Dual Red Boxes — zero ERP/Finance). */
export function IntegratedProductsPerformance({
  data,
  props,
  ui,
  onUi,
  onRefresh,
  warnings,
  onSelect,
  tableMode = "products",
  showBaselineValues = false,
  groupFilter = null,
  onClearGroupFilter,
  onRegisterExport,
}: {
  data: ProductInsightsResponse;
  props: NetshopColumnProps;
  ui: ProductsUiState;
  onUi: ProductsUiChange;
  onRefresh: () => void;
  warnings: ReactNode;
  renderRows: (rows: ProductRow[], showDelta?: boolean) => ReactNode;
  onSelect: (row: ProductRow) => void;
  tableMode?: ProductsTableMode;
  showBaselineValues?: boolean;
  groupFilter?: ActiveProductGroupFilter;
  onClearGroupFilter?: () => void;
  onRegisterExport?: (fn: (() => void) | null) => void;
}) {
  const { sections } = data;
  const [drawerRow, setDrawerRow] = useState<ProductRow | null>(null);

  const rawRows: ProductRow[] = sections.items;
  const watchlistRows = useMemo<ProductRow[]>(
    () => sections.efficiency?.watchlist ?? [],
    [sections.efficiency?.watchlist],
  );

  // Apply Phase-1 smart/local group filter cleanly on client view without breaking server pagination
  const displayedRows = useMemo<ProductRow[]>(() => {
    if (!groupFilter) return rawRows;
    if (groupFilter.kind === "watchlist") return watchlistRows;
    const tokens = groupFilter.group.tokens.map((t) => t.trim().toLowerCase()).filter(Boolean);
    if (!tokens.length) return rawRows;
    return rawRows.filter((row) => {
      const haystack = `${row.identity.id} ${row.title} ${row.category ?? ""}`.toLowerCase();
      return tokens.some((tok) => haystack.includes(tok));
    });
  }, [groupFilter, rawRows, watchlistRows]);

  // Register CSV download callback for top-right「下载明细」button
  useEffect(() => {
    if (!onRegisterExport) return;
    onRegisterExport(() => {
      const headers = [
        "平台",
        "店铺",
        "口径",
        "商品ID",
        "商品名称",
        "来源类目",
        "平台成交额(元)",
        "成交件数",
        "访客累计",
        "转化率(%)",
        "加购率(%)",
        "平台退款(元)",
      ];
      const csvEscape = (val: string) => `"${val.replace(/"/g, '""')}"`;
      const lines = [
        headers.map(csvEscape).join(","),
        ...displayedRows.map((row) => {
          const pay = metricNum(row.metrics.payment);
          const qty = metricNum(row.metrics.quantity);
          const vis = metricNum(row.metrics.visitors);
          const cvr = metricNum(row.metrics.conversion);
          const cart = metricNum(row.metrics.addCartRate);
          const ref = metricNum(row.metrics.refundPayment);
          return [
            row.identity.platform,
            row.identity.shopName,
            row.identity.dimension.toUpperCase(),
            row.identity.id,
            row.title,
            row.category ?? "",
            pay !== null ? (pay / 100).toFixed(2) : "",
            qty !== null ? String(qty) : "",
            vis !== null ? String(vis) : "",
            cvr !== null ? (cvr * 100).toFixed(2) : "",
            cart !== null ? (cart * 100).toFixed(2) : "",
            ref !== null ? (ref / 100).toFixed(2) : "",
          ]
            .map(csvEscape)
            .join(",");
        }),
      ];
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `商品表现明细_${props.startDate}_${props.endDate}.csv`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    });
    return () => onRegisterExport(null);
  }, [displayedRows, onRegisterExport, props.endDate, props.startDate]);

  // Build 流量 × 转化 BCG 4-quadrant scatter points
  const scatterPoints = useMemo<NetshopScatterPoint[]>(() => {
    const rules = sections.efficiency?.rules;
    const minV = rules?.minimumVisitors ?? 200;
    const maxC = rules?.maximumConversion ?? 0.02;
    return displayedRows
      .filter((row) => {
        const v = metricNum(row.metrics.visitors);
        const c = metricNum(row.metrics.conversion);
        return v !== null && v > 0 && c !== null;
      })
      .map((row) => {
        const visitors = metricNum(row.metrics.visitors) ?? 0;
        const conversion = metricNum(row.metrics.conversion) ?? 0;
        const paymentCents = metricNum(row.metrics.payment) ?? 0;
        return {
          key: encodeProductIdentity(row.identity),
          title: row.title,
          subtitle: `${row.identity.platform} · ${row.identity.shopName} · ${row.identity.dimension.toUpperCase()} ${row.identity.id}`,
          visitors,
          conversion,
          paymentCents,
          watch: visitors >= minV && conversion < maxC,
          onSelect: () => setDrawerRow(row),
        };
      });
  }, [displayedRows, sections.efficiency?.rules]);

  // Build「环比增量从哪来」Top 5 risers + Top 3 decliners from full paired growth items
  const deltaDrivers = useMemo(() => {
    const items: ProductRow[] = sections.growth.state === "ready" ? sections.growth.data.items : [];
    const withDelta = items
      .map((row) => ({ row, delta: metricNum(row.paymentDelta) }))
      .filter((x): x is { row: ProductRow; delta: number } => x.delta !== null && x.delta !== 0);
    const risers = withDelta
      .filter((x) => x.delta > 0)
      .sort((a, b) => b.delta - a.delta)
      .slice(0, 5);
    const decliners = withDelta
      .filter((x) => x.delta < 0)
      .sort((a, b) => a.delta - b.delta)
      .slice(0, 3);
    const toBar = (entry: { row: ProductRow; delta: number }): NetshopHBarItem => ({
      key: encodeProductIdentity(entry.row.identity),
      label: entry.row.title,
      sublabel: `${entry.row.identity.shopName} · 本期 ${fmtAny(entry.row.metrics.payment)}`,
      value: entry.delta,
      primaryText: `${entry.delta > 0 ? "+" : ""}${fmtCnyCompact(entry.delta)}`,
      secondaryText: entry.delta > 0 ? "拉动" : "拖累",
      tone: entry.delta > 0 ? "up" : "down",
      onClick: () => setDrawerRow(entry.row),
    });
    const risersTotal = risers.reduce((acc, x) => acc + x.delta, 0);
    const declinersTotal = decliners.reduce((acc, x) => acc + x.delta, 0);
    return {
      bars: [...risers.map(toBar), ...decliners.map(toBar)],
      shownCount: risers.length + decliners.length,
      totalCount: sections.growth.state === "ready" ? sections.growth.data.pagination.total : 0,
      risersTotal,
      declinersTotal,
      sampleNet: risersTotal + declinersTotal,
    };
  }, [sections.growth]);

  const payCents = metricNum(sections.summary.payment);
  const refundCents = metricNum(sections.summary.refundPayment);
  const refundRate = payCents && payCents > 0 && refundCents !== null ? refundCents / payCents : null;
  const searchScope = JSON.stringify([
    props.startDate,
    props.endDate,
    props.context.platforms,
    props.context.outlets,
    props.context.dimension,
    props.context.category,
  ]);

  const payPrev = cmpVal(sections.comparisons.payment.previous);
  const payYoy = cmpVal(sections.comparisons.payment.yearAgo);
  const visPrev = cmpVal(sections.comparisons.visitors.previous);
  const visYoy = cmpVal(sections.comparisons.visitors.yearAgo);
  const cvrPrev = cmpVal(sections.comparisons.conversion.previous);
  const cvrYoy = cmpVal(sections.comparisons.conversion.yearAgo);
  const uvPrev = cmpVal(sections.efficiency?.visitorValueComparisons.previous);
  const uvYoy = cmpVal(sections.efficiency?.visitorValueComparisons.yearAgo);
  const refPrev = cmpVal(sections.comparisons.refundPayment.previous);

  const changes = sections.structure?.changes;
  const showDeltaCol = ui.sort === "growth_desc" || ui.sort === "decline_desc";

  return (
    <div className="nr-root np-redesign">
      {warnings}

      {groupFilter && (
        <div className="nr-alert-banner" style={{ background: "#edf5f0", borderColor: "#abc4b4", color: "#2a3b31" }}>
          <span>
            <strong>当前应用商品分组：</strong>
            {groupFilter.kind === "watchlist"
              ? `高访客低转化关注清单（共 ${watchlistRows.length} 款）`
              : `${groupFilter.group.name}（条件：${groupFilter.group.tokens.join("、")}，当前页命中 ${displayedRows.length} 款）`}
          </span>
          {onClearGroupFilter && (
            <button type="button" className="nr-btn" onClick={onClearGroupFilter}>
              清除分组
            </button>
          )}
        </div>
      )}

      {/* 1. Five Pure-Platform KPI Cards */}
      <section className="nr-kpi-grid" aria-label="商品核心平台指标">
        <article className="nr-kpi-card active">
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">成交金额</span>
            <span className="nr-kpi-tag">
              成交 {fmtAny(sections.counts.tradedProducts)} / {fmtAny(sections.counts.dataProducts)} 款
            </span>
          </div>
          <strong className="nr-kpi-value">{fmtCnyCompact(payCents)}</strong>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={payPrev.value} kind={payPrev.kind} />}
            {props.context.yearAgo && <NetshopDeltaPill label="同比" value={payYoy.value} kind={payYoy.kind} />}
            <span>销量 {fmtAny(sections.summary.quantity)}</span>
          </div>
        </article>

        <article className="nr-kpi-card">
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">
              访客（{props.context.dimension.toUpperCase()} 人次）
            </span>
            <span className="nr-kpi-tag">商品×日累计</span>
          </div>
          <strong className="nr-kpi-value">{fmtAny(sections.summary.visitors)}</strong>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={visPrev.value} kind={visPrev.kind} />}
            {props.context.yearAgo && <NetshopDeltaPill label="同比" value={visYoy.value} kind={visYoy.kind} />}
          </div>
        </article>

        <article className="nr-kpi-card">
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">转化率</span>
            <span className="nr-kpi-tag">加购率 {fmtAny(sections.summary.addCartRate)}</span>
          </div>
          <strong className="nr-kpi-value">{fmtAny(sections.summary.conversion)}</strong>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={cvrPrev.value} kind={cvrPrev.kind} />}
            {props.context.yearAgo && <NetshopDeltaPill label="同比" value={cvrYoy.value} kind={cvrYoy.kind} />}
          </div>
        </article>

        <article className="nr-kpi-card">
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">UV 价值</span>
            <span className="nr-kpi-tag">成交额 / 访客</span>
          </div>
          {(() => {
            const uvMetric = sections.efficiency?.visitorValue;
            const uvVal = metricNum(uvMetric);
            const fullText = uvMetric ? fmtAny(uvMetric) : "—";
            return (
              <strong className="nr-kpi-value" title={fullText}>
                {uvVal !== null ? (
                  <>
                    ¥{(uvVal / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                    <small>元/访客</small>
                  </>
                ) : (
                  "—"
                )}
              </strong>
            );
          })()}
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={uvPrev.value} kind={uvPrev.kind} />}
            {props.context.yearAgo && <NetshopDeltaPill label="同比" value={uvYoy.value} kind={uvYoy.kind} />}
          </div>
        </article>

        <article className="nr-kpi-card">
          <div className="nr-kpi-head">
            <span className="nr-kpi-label">平台退款金额</span>
            <span className="nr-kpi-tag">
              {refundRate !== null ? `退款占比 ${(refundRate * 100).toFixed(1)}%` : "平台口径"}
            </span>
          </div>
          <strong className="nr-kpi-value">{fmtCnyCompact(refundCents)}</strong>
          <div className="nr-kpi-foot">
            {props.context.previous && <NetshopDeltaPill label="环比" value={refPrev.value} kind={refPrev.kind} />}
            <span>TOP5 集中度 {sections.structure ? fmtAny(sections.structure.top5Share) : "—"}</span>
          </div>
        </article>
      </section>

      {/* 2. Middle 2-Column Diagnostic Split (Screenshot Bottom Half + Plan A) */}
      <div className="nr-grid-2">
        {/* Left: 流量 × 转化 BCG 4-Quadrant Bubble Scatter */}
        <section className="nr-card">
          <header className="nr-card-head">
            <div>
              <h2>
                流量 × 转化{" "}
                <span className="nr-context-badge">{props.context.dimension.toUpperCase()}</span>
              </h2>
              <p className="nr-card-sub">
                点大小 = 成交金额，点击气泡右侧抽屉查看详情 · 虚线为关注阈值
              </p>
            </div>
            {sections.efficiency && (
              <span className="nr-kpi-tag">
                高流低转命中 {sections.efficiency.qualified} / 扫描 {sections.efficiency.scanned}
              </span>
            )}
          </header>
          <div className="nr-card-body">
            <NetshopQuadrantScatter
              points={scatterPoints}
              minVisitorsThreshold={sections.efficiency?.rules.minimumVisitors ?? 200}
              maxConversionThreshold={sections.efficiency?.rules.maximumConversion ?? 0.02}
            />
          </div>
        </section>

        {/* Right: 环比增量从哪来 (Top 5 Risers + Top 3 Decliners + Paired Net Summary) */}
        <section className="nr-card">
          <header className="nr-card-head">
            <div>
              <h2>环比增量从哪来</h2>
              <p className="nr-card-sub">
                按 {props.context.dimension.toUpperCase()} 全集配对 · 前 5 个拉动 + 前 3 个拖累逐个列出
              </p>
            </div>
            {changes && (
              metricNum(changes.netChange) !== null ? (
                <span className="nr-context-badge">净增 {fmtAny(changes.netChange)}</span>
              ) : deltaDrivers.shownCount > 0 ? (
                <span className="nr-context-badge" title="所选周期内全集基期覆盖不足，仅展示已配对商品 TOP 异动合计">
                  已展示异动 {deltaDrivers.sampleNet > 0 ? "+" : ""}{fmtCnyCompact(deltaDrivers.sampleNet)}
                </span>
              ) : (
                <span className="nr-context-badge">净增 —</span>
              )
            )}
          </header>
          <div className="nr-card-body">
            {changes && (
              metricNum(changes.netChange) !== null ? (
                <div className="np-delta-banner">
                  <div>
                    <span>可比上期</span>
                    <strong>{fmtCnyCompact(metricNum(changes.pairedPreviousPayment))}</strong>
                  </div>
                  <div>
                    <span>可比本期</span>
                    <strong>{fmtCnyCompact(metricNum(changes.pairedCurrentPayment))}</strong>
                  </div>
                  <div>
                    <span>正向拉动</span>
                    <strong style={{ color: "var(--nr-up)" }}>{fmtCnyCompact(metricNum(changes.growthPayment))}</strong>
                  </div>
                  <div>
                    <span>负向拖累</span>
                    <strong style={{ color: "var(--nr-down)" }}>{fmtCnyCompact(metricNum(changes.declinePayment))}</strong>
                  </div>
                </div>
              ) : deltaDrivers.shownCount > 0 ? (
                <div className="np-delta-banner">
                  <div>
                    <span>已展示拉动（TOP5）</span>
                    <strong style={{ color: "var(--nr-up)" }}>+{fmtCnyCompact(deltaDrivers.risersTotal)}</strong>
                  </div>
                  <div>
                    <span>已展示拖累（TOP3）</span>
                    <strong style={{ color: "var(--nr-down)" }}>{fmtCnyCompact(deltaDrivers.declinersTotal)}</strong>
                  </div>
                  <div style={{ gridColumn: "span 2" }}>
                    <span>口径提示</span>
                    <strong style={{ fontSize: 11, fontWeight: 500, color: "var(--nr-muted)" }}>
                      全集基期局部缺日，暂不合并全店净增；以下为已配对 TOP 异动
                    </strong>
                  </div>
                </div>
              ) : (
                <div className="np-delta-banner">
                  <div>
                    <span>可比上期</span>
                    <strong>—</strong>
                  </div>
                  <div>
                    <span>可比本期</span>
                    <strong>—</strong>
                  </div>
                  <div>
                    <span>正向拉动</span>
                    <strong>—</strong>
                  </div>
                  <div>
                    <span>负向拖累</span>
                    <strong>—</strong>
                  </div>
                </div>
              )
            )}

            <NetshopHorizontalBars
              items={deltaDrivers.bars}
              emptyText="两期逐个商品成交没有可列出的可比拉动 / 拖累明细（可能基期覆盖不足或两期无变化）。"
            />
            {deltaDrivers.totalCount > deltaDrivers.shownCount && (
              <p style={{ marginTop: 8, fontSize: 11, color: "#6e7e74" }}>
                已展示前 {deltaDrivers.shownCount} 条核心异动（全集共 {deltaDrivers.totalCount} 条可比变化）；在下方商品表切换「增长贡献 / 下降贡献」排序可查看全部。
              </p>
            )}
          </div>
        </section>
      </div>

      {/* 3. Bottom Table Card — Switches cleanly by Red Box 1「表：商品 | 分期 | 品类」 */}
      <section className="nr-card">
        <header className="nr-card-head">
          <div>
            <h2>
              {tableMode === "products"
                ? "商品经营明细"
                : tableMode === "period"
                  ? `分期经营明细（按${props.context.grain === "day" ? "日" : props.context.grain === "week" ? "自然周" : "自然月"}）`
                  : "来源类目汇总表"}
            </h2>
            <p className="nr-card-sub">
              {tableMode === "products"
                ? "点击任意行右侧抽屉快速诊断（不丢失当前滚动位置）；搜索仅筛选商品表，不改变顶部整期汇总"
                : tableMode === "period"
                  ? "按顶部日期与粒度汇总平台商品日报与推广表现"
                  : "按平台来源类目标签汇总完整集合成交额与占比，点击行直接筛选该类目"}
            </p>
          </div>
          {tableMode === "products" && (
            <div className="nr-card-actions">
              <ProductSearch
                key={searchScope}
                query={props.context.q}
                onApply={(q) => props.onContextChange({ q, page: 1 })}
              />
              <select
                className="nr-select"
                aria-label="商品明细排序"
                value={ui.sort}
                onChange={(event) => onUi({ ...ui, sort: event.target.value as ProductsUiState["sort"] }, { page: 1 })}
              >
                {productSortOptions.map(([key, label]) => (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ))}
              </select>
              <select
                className="nr-select"
                aria-label="商品明细每页条数"
                value={props.context.pageSize}
                onChange={(event) => props.onContextChange({ pageSize: Number(event.target.value), page: 1 })}
              >
                {[10, 20, 50, 100].map((size) => (
                  <option key={size} value={size}>
                    {size} 条/页
                  </option>
                ))}
              </select>
              <button type="button" className="nr-btn" onClick={onRefresh}>
                ↻ 刷新
              </button>
            </div>
          )}
        </header>

        {tableMode === "period" ? (
          <ProductsPeriodTable props={props} showBaselineValues={showBaselineValues} />
        ) : tableMode === "category" ? (
          <div className="nr-table-wrap">
            <table className="nr-table">
              <thead>
                <tr>
                  <th className="left">来源类目标签</th>
                  <th>平台成交额</th>
                  <th>成交占比</th>
                  <th>商品数</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {(() => {
                  const catRows = sections.structure?.categories ?? [];
                  const totalCatPay = catRows.reduce((acc, c) => acc + Math.max(0, metricNum(c.payment) ?? 0), 0);
                  return catRows.map((cat, idx) => {
                    const shareNum = metricNum(cat.share);
                    const payVal = metricNum(cat.payment);
                    const approxShare = shareNum === null && payVal !== null && totalCatPay > 0 ? payVal / totalCatPay : null;
                    const barPct = shareNum ?? approxShare;
                    return (
                      <tr
                        key={`${cat.label}:${idx}`}
                        className="clickable"
                        onClick={() => props.onContextChange({ category: cat.categoryEvidence?.label ?? cat.label, page: 1 })}
                      >
                        <td className="left"><strong>{cat.label}</strong></td>
                        <td><strong>{fmtAny(cat.payment)}</strong></td>
                        <td>
                          <div className="nr-share-mini" title={approxShare !== null ? "所选周期存在缺日，此处按已覆盖成交额估算相对比重" : undefined}>
                            <span>
                              {shareNum !== null
                                ? fmtAny(cat.share)
                                : approxShare !== null
                                  ? `约 ${(approxShare * 100).toFixed(1)}%`
                                  : "—"}
                            </span>
                            {barPct !== null && (
                              <span className="nr-share-track" aria-hidden="true">
                                <span style={{ width: `${Math.min(100, Math.max(4, barPct * 100)).toFixed(0)}%` }} />
                              </span>
                            )}
                          </div>
                        </td>
                        <td>{fmtAny(cat.products)}</td>
                        <td>
                          <button
                            type="button"
                            className="nr-btn-ghost"
                            onClick={(e) => {
                              e.stopPropagation();
                              props.onContextChange({ category: cat.categoryEvidence?.label ?? cat.label, page: 1 });
                            }}
                          >
                            筛此品类 →
                          </button>
                        </td>
                      </tr>
                    );
                  });
                })()}
                {(!sections.structure?.categories || sections.structure.categories.length === 0) && (
                  <tr>
                    <td colSpan={5}><div className="nr-empty-box">当前范围暂无来源类目结构汇总。</div></td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        ) : (
          <>
            <div className="nr-table-wrap">
              <table className="nr-table">
                <thead>
                  <tr>
                    <th className="left">商品 / 精确 ID</th>
                    <th>平台成交额</th>
                    <th>成交件数</th>
                    <th>访客累计</th>
                    <th>转化率</th>
                    <th>加购率</th>
                    <th>平台退款</th>
                    {props.context.previous && <th>环比（成交额）</th>}
                    {props.context.yearAgo && <th>同比（成交额）</th>}
                    {showDeltaCol && <th>变化金额</th>}
                    <th>诊断</th>
                  </tr>
                </thead>
                <tbody>
                  {displayedRows.map((row) => {
                    const pCmp = cmpVal(row.comparisons.payment.previous);
                    const yCmp = cmpVal(row.comparisons.payment.yearAgo);
                    const vPrev = row.baselineMetrics.previous.visitors;
                    const cPrev = row.baselineMetrics.previous.conversion;
                    const payPrevVal = row.baselineMetrics.previous.payment;
                    const payYoyVal = row.baselineMetrics.yearAgo.payment;
                    const deltaVal = metricNum(row.paymentDelta);
                    return (
                      <tr
                        key={encodeProductIdentity(row.identity)}
                        className="clickable"
                        onClick={() => setDrawerRow(row)}
                      >
                        <td className="left">
                          <div className="nr-product-cell">
                            <ProductPicture title={row.title} url={row.imageUrl} imageStatus={row.imageStatus} />
                            <div className="nr-product-meta">
                              <button
                                type="button"
                                className="nr-product-title"
                                title={row.title}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setDrawerRow(row);
                                }}
                              >
                                {row.title}
                              </button>
                              <small>
                                {row.identity.platform} · {row.identity.shopName} · {row.identity.dimension.toUpperCase()} {row.identity.id}
                              </small>
                            </div>
                          </div>
                        </td>
                        <td>
                          <div className="nr-cell-stack">
                            <strong>{fmtAny(row.metrics.payment)}</strong>
                            {showBaselineValues && props.context.previous && (
                              <span className="nr-cell-baseline">上期 {fmtAny(payPrevVal)}</span>
                            )}
                            {showBaselineValues && props.context.yearAgo && (
                              <span className="nr-cell-baseline">同期 {fmtAny(payYoyVal)}</span>
                            )}
                          </div>
                        </td>
                        <td>
                          <div className="nr-cell-stack">
                            <span>{fmtAny(row.metrics.quantity)}</span>
                            {showBaselineValues && props.context.previous && (
                              <span className="nr-cell-baseline">上期 {fmtAny(row.baselineMetrics.previous.quantity)}</span>
                            )}
                          </div>
                        </td>
                        <td>
                          <div className="nr-cell-stack">
                            <span>{fmtAny(row.metrics.visitors)}</span>
                            {showBaselineValues && props.context.previous && (
                              <span className="nr-cell-baseline">上期 {fmtAny(vPrev)}</span>
                            )}
                          </div>
                        </td>
                        <td>
                          <div className="nr-cell-stack">
                            <span>{fmtAny(row.metrics.conversion)}</span>
                            {showBaselineValues && props.context.previous && (
                              <span className="nr-cell-baseline">上期 {fmtAny(cPrev)}</span>
                            )}
                          </div>
                        </td>
                        <td>{fmtAny(row.metrics.addCartRate)}</td>
                        <td>{fmtAny(row.metrics.refundPayment)}</td>
                        {props.context.previous && (
                          <td>
                            <NetshopDeltaPill value={pCmp.value} kind={pCmp.kind} />
                          </td>
                        )}
                        {props.context.yearAgo && (
                          <td>
                            <NetshopDeltaPill value={yCmp.value} kind={yCmp.kind} />
                          </td>
                        )}
                        {showDeltaCol && (
                          <td>
                            {deltaVal !== null ? (
                              <strong style={{ color: deltaVal >= 0 ? "var(--nr-up)" : "var(--nr-down)" }}>
                                {deltaVal > 0 ? "+" : ""}
                                {fmtCnyCompact(deltaVal)}
                              </strong>
                            ) : (
                              "—"
                            )}
                          </td>
                        )}
                        <td>
                          <button
                            type="button"
                            className="nr-btn-ghost"
                            onClick={(e) => {
                              e.stopPropagation();
                              setDrawerRow(row);
                            }}
                          >
                            详情 →
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                  {displayedRows.length === 0 && (
                    <tr>
                      <td colSpan={11}>
                        <div className="nr-empty-box">当前筛选条件下没有匹配的商品记录。</div>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
            {!groupFilter && (
              <div style={{ padding: "0 16px 8px" }}>
                <InsightListPagination
                  pagination={sections.pagination}
                  onPage={(page) => props.onContextChange({ page })}
                />
              </div>
            )}
          </>
        )}
      </section>

      {/* Right Slide-Over Single-Product Platform Diagnostic Drawer */}
      <NetshopSlideDrawer
        open={drawerRow !== null}
        title={drawerRow ? drawerRow.title : ""}
        subtitle={
          drawerRow
            ? `${drawerRow.identity.platform} · ${drawerRow.identity.shopName} · ${drawerRow.identity.dimension.toUpperCase()} ${drawerRow.identity.id}`
            : undefined
        }
        onClose={() => setDrawerRow(null)}
        footer={
          drawerRow ? (
            <>
              <span style={{ fontSize: 11, color: "#6e7e74" }}>
                纯平台商品诊断（不含 ERP 成本与库存）
              </span>
              <button
                type="button"
                className="nr-btn nr-btn-primary"
                onClick={() => {
                  const target = drawerRow;
                  setDrawerRow(null);
                  onSelect(target);
                }}
              >
                打开完整单品页 →
              </button>
            </>
          ) : undefined
        }
      >
        {drawerRow && (
          <>
            <div style={{ display: "flex", gap: 12, alignItems: "center" }}>
              <ProductPicture
                title={drawerRow.title}
                url={drawerRow.imageUrl}
                imageStatus={drawerRow.imageStatus}
              />
              <div style={{ fontSize: 12, color: "#4e6456", display: "grid", gap: 3 }}>
                <div>来源类目：{drawerRow.category ?? "来源未提供"}</div>
                <div>
                  数据覆盖：{drawerRow.metrics.payment.status === "available" ? "本期字段完整" : "存在缺日或字段受限"}
                </div>
              </div>
            </div>

            <div className="nr-drawer-kpis">
              <div className="nr-drawer-kpi">
                <span>平台成交额</span>
                <strong>{fmtAny(drawerRow.metrics.payment)}</strong>
                <small>
                  上期 {fmtAny(drawerRow.baselineMetrics.previous.payment)} ·{" "}
                  <NetshopDeltaPill
                    value={cmpVal(drawerRow.comparisons.payment.previous).value}
                    kind={cmpVal(drawerRow.comparisons.payment.previous).kind}
                  />
                </small>
              </div>
              <div className="nr-drawer-kpi">
                <span>成交件数</span>
                <strong>{fmtAny(drawerRow.metrics.quantity)}</strong>
                <small>上期 {fmtAny(drawerRow.baselineMetrics.previous.quantity)}</small>
              </div>
              <div className="nr-drawer-kpi">
                <span>访客累计</span>
                <strong>{fmtAny(drawerRow.metrics.visitors)}</strong>
                <small>上期 {fmtAny(drawerRow.baselineMetrics.previous.visitors)}</small>
              </div>
              <div className="nr-drawer-kpi">
                <span>转化率 / 加购率</span>
                <strong>
                  {fmtAny(drawerRow.metrics.conversion)} / {fmtAny(drawerRow.metrics.addCartRate)}
                </strong>
                <small>平台退款 {fmtAny(drawerRow.metrics.refundPayment)}</small>
              </div>
            </div>

            {drawerRow.identity.platform === "京东" && drawerRow.identity.dimension === "sku" && (
              <KeywordRanksPanel
                shopName={drawerRow.identity.shopName}
                skuId={drawerRow.identity.id}
                endDate={props.endDate}
              />
            )}
          </>
        )}
      </NetshopSlideDrawer>
    </div>
  );
}
