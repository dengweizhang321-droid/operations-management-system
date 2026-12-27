"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  formatDerivedMoneyPerCount,
  formatMetric,
  type DerivedMoneyPerCountV1,
  type MetricComparison,
  type MetricValue,
} from "@/lib/netshop/insights-contract";
import {
  PROMOTION_SORTS,
  type PromotionInsightsResponse,
  type PromotionObjectKind,
  type PromotionObjectRow,
  type PromotionSort,
} from "@/lib/netshop/promotion-insights-contract";
import type { NetshopColumnProps } from "../shared/module-slots";
import { InsightListPagination, InsightSourceCoverage } from "../shared/components";
import {
  NetshopDeltaPill,
  NetshopDualAxisChart,
  NetshopHorizontalBars,
  NetshopScopePopover,
  NetshopSlideDrawer,
  NetshopSparkline,
  type NetshopChartPoint,
  type NetshopHBarItem,
} from "../shared/redesign-primitives";
import StatisticalPeriodPicker from "../../statistical-period-picker";
import { addIsoDays, shanghaiIsoToday } from "../../module-view-shared";
import { CapabilityGap, StoreLevelPromotionNote } from "./presentation";
import "./integrated-promotion.css";

type AnyMetric = MetricValue | DerivedMoneyPerCountV1;
type ObjectSelection = Pick<PromotionObjectRow, "rowKey" | "id" | "shopKey" | "objectKind" | "title">;

const TARGET_ROI_KEY = "teruisi.netshop.promo.targetRoi.v1";

const objectLabels: Record<PromotionObjectKind, string> = {
  product: "商品 / 跟单SKU",
  plan: "计划",
  unit: "单元",
  keyword: "关键词",
  search_term: "搜索词",
};

const identityLabels: Record<PromotionObjectRow["identityKind"], string> = {
  follow_order_sku: "跟单 SKU（分摊视角）",
  promotion_product: "推广商品 ID",
  plan: "计划 ID",
  unit: "单元 ID",
  keyword: "关键词原文",
  search_term: "搜索词原文",
};

const sortLabels: Record<PromotionSort, string> = {
  spend_desc: "花费从高到低",
  attributedPayment_desc: "归因成交从高到低",
  roas_desc: "ROI 从高到低",
  spend_change_desc: "花费增幅从高到低",
  spend_change_asc: "花费增幅从低到高",
};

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

function fmtWanAxis(cents: number): string {
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) return `${(yuan / 10000).toFixed(1)}万`;
  return yuan.toFixed(0);
}

function fmtInt(v: number | null | undefined): string {
  return v === null || v === undefined || !Number.isFinite(v) ? "—" : Math.round(v).toLocaleString("zh-CN");
}

function cmpVal(c: MetricComparison | null | undefined): { value: number | null; kind: "ratio" | "points" } {
  if (!c || c.status !== "available" || c.value === null) return { value: null, kind: "ratio" };
  return { value: c.value, kind: c.method === "percentage_points" ? "points" : "ratio" };
}

function readTargetRoi(): number {
  try {
    const raw = localStorage.getItem(TARGET_ROI_KEY);
    const n = raw ? Number(raw) : NaN;
    return Number.isFinite(n) && n > 0 && n <= 50 ? n : 3;
  } catch {
    return 3;
  }
}

/** Pure-platform Promotion Analysis (Finalized Plan A — zero ERP/Finance cost). */
export function IntegratedPromotionView({
  props,
  platform,
  objectKind,
  selectedShopKeys,
  focus,
  sort,
  data,
  readStateNotice,
  productFocusBanner,
  weeklyAdviceNode,
  selectedObject,
  objectDetailNode,
  diagnosticNode,
  onSelectPlatform,
  onSelectShopKeys,
  onSelectObjectKind,
  onSelectSort,
  onSelectTrendDate,
  onClearDateFocus,
  onChooseObject,
  onCloseDrawer,
  onRefresh,
}: {
  props: NetshopColumnProps;
  platform: "京东" | "天猫";
  objectKind: PromotionObjectKind;
  selectedShopKeys: readonly string[];
  focus: { startDate: string; endDate: string } | null;
  sort: PromotionSort;
  data: PromotionInsightsResponse | null;
  readStateNotice: ReactNode;
  productFocusBanner: ReactNode;
  weeklyAdviceNode: ReactNode;
  selectedObject: ObjectSelection | null;
  objectDetailNode: ReactNode;
  diagnosticNode: ReactNode;
  onSelectPlatform: (next: "京东" | "天猫") => void;
  onSelectShopKeys: (outlets: string[]) => void;
  onSelectObjectKind: (kind: PromotionObjectKind) => void;
  onSelectSort: (next: PromotionSort) => void;
  onSelectTrendDate: (from: string, to: string) => void;
  onClearDateFocus: () => void;
  onChooseObject: (item: ObjectSelection) => void;
  onCloseDrawer: () => void;
  onRefresh: () => void;
}) {
  const { context, startDate, endDate, periodKind, onContextChange } = props;
  const s = data?.sections;

  const [dateOpen, setDateOpen] = useState(false);
  const [shopPopoverOpen, setShopPopoverOpen] = useState(false);
  const [rightAxisMetric, setRightAxisMetric] = useState<"roas" | "attributedPayment" | "cpc">("roas");
  const [sideTab, setSideTab] = useState<"funnel" | "shops" | "contrib">("funnel");
  const [queryDraft, setQueryDraft] = useState(context.q);
  const [targetRoi, setTargetRoi] = useState<number>(() => (typeof window !== "undefined" ? readTargetRoi() : 3));
  const [diagOpen, setDiagOpen] = useState(false);

  const dateWrapRef = useRef<HTMLDivElement>(null);
  const shopWrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setQueryDraft(context.q);
  }, [context.q, objectKind]);

  useEffect(() => {
    if (!dateOpen) return;
    const onDown = (e: PointerEvent) => {
      if (!dateWrapRef.current?.contains(e.target as Node)) setDateOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDateOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [dateOpen]);

  useEffect(() => {
    if (!shopPopoverOpen) return;
    const onDown = (e: PointerEvent) => {
      if (!shopWrapRef.current?.contains(e.target as Node)) setShopPopoverOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setShopPopoverOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [shopPopoverOpen]);

  const today = shanghaiIsoToday();
  const isWithinT15 = endDate >= addIsoDays(today, -15);
  const amountLabel =
    s?.attribution.amountDefinition === "tmall_net_amount"
      ? "推广净成交（归因）"
      : s?.attribution.amountDefinition === "tmall_gross_amount"
        ? "总成交归因（含退前）"
        : "总订单金额（归因）";
  const orderLabel =
    s?.attribution.orderDefinition === "tmall_net_transactions"
      ? "归因净成交笔数"
      : s?.attribution.orderDefinition === "tmall_gross_transactions"
        ? "总成交笔数（含退前）"
        : "归因订单行";

  const spendSpark = useMemo(
    () => (s?.trend.items ?? []).map((pt) => metricNum(pt.metrics.spend)),
    [s?.trend.items],
  );
  const attrSpark = useMemo(
    () => (s?.trend.items ?? []).map((pt) => metricNum(pt.metrics.attributedPayment)),
    [s?.trend.items],
  );
  const roasSpark = useMemo(
    () => (s?.trend.items ?? []).map((pt) => metricNum(pt.metrics.roas)),
    [s?.trend.items],
  );

  const chartPoints = useMemo<NetshopChartPoint[]>(() => {
    return (s?.trend.items ?? []).map((pt) => ({
      key: pt.startDate,
      label: pt.endDate !== pt.startDate ? `${pt.startDate} — ${pt.endDate}` : pt.startDate,
      shortLabel: pt.startDate.slice(5),
      primary: metricNum(pt.metrics.spend),
      secondary:
        rightAxisMetric === "roas"
          ? metricNum(pt.metrics.roas)
          : rightAxisMetric === "attributedPayment"
            ? metricNum(pt.metrics.attributedPayment)
            : metricNum(pt.metrics.cpc),
      note: `归因成交 ${fmtAny(pt.metrics.attributedPayment)} · 点击 ${fmtAny(pt.metrics.clicks)} · CPC ${fmtAny(pt.metrics.cpc)}`,
    }));
  }, [s?.trend.items, rightAxisMetric]);

  const shopBars = useMemo<NetshopHBarItem[]>(() => {
    return (s?.shops.items ?? []).map((shop) => ({
      key: shop.shopKey,
      label: shop.shopName,
      sublabel: `花费占比 ${fmtAny(shop.spendShare)} · ROI ${fmtAny(shop.metrics.roas)} · 费率 ${fmtAny(shop.metrics.spendRate)}`,
      value: metricNum(shop.metrics.spend) ?? 0,
      primaryText: fmtCnyCompact(metricNum(shop.metrics.spend)),
      secondaryText: fmtAny(shop.metrics.roas),
      tone: "brand",
      onClick: () => onSelectShopKeys([shop.shopKey]),
    }));
  }, [s?.shops.items, onSelectShopKeys]);

  const contribBars = useMemo<NetshopHBarItem[]>(() => {
    if (!s?.contributions) return [];
    const inc = s.contributions.previous.spendIncrease.slice(0, 5);
    const dec = s.contributions.previous.spendDecrease.slice(0, 3);
    const toBar = (item: PromotionObjectRow, dir: "up" | "down"): NetshopHBarItem => ({
      key: `${dir}:${item.rowKey}`,
      label: item.title || item.id || "未命名对象",
      sublabel: `${item.shopName} · 本期花费 ${fmtAny(item.metrics.spend)} · ROI ${fmtAny(item.metrics.roas)}`,
      value: Math.abs(metricNum(item.changes.spend.previous) ?? 0),
      primaryText: fmtAny(item.changes.spend.previous),
      secondaryText: dir === "up" ? "加投" : "缩投",
      tone: dir,
      onClick: item.drillable && item.id ? () => onChooseObject(item) : undefined,
    });
    return [...inc.map((i) => toBar(i, "up")), ...dec.map((i) => toBar(i, "down"))];
  }, [s, onChooseObject]);

  const rateCoverage = data
    ? data.sections.coverage[data.sections.summary.spendRate.coverageRef] ??
      data.context.coverageBySource[data.sections.summary.spendRate.coverageRef]
    : null;

  const updateTargetRoi = (nextVal: number) => {
    if (!Number.isFinite(nextVal) || nextVal <= 0 || nextVal > 50) return;
    setTargetRoi(nextVal);
    try {
      localStorage.setItem(TARGET_ROI_KEY, String(nextVal));
    } catch {
      /* Browser storage is optional. */
    }
  };

  const impressionsVal = metricNum(s?.summary.impressions);
  const clicksVal = metricNum(s?.summary.clicks);
  const ordersVal = metricNum(s?.summary.orders);
  const attrPayVal = metricNum(s?.summary.attributedPayment);

  const objectCapability = s ? s.objectCapabilities[s.listScope.objectKind] : null;
  const activePromotionShops = useMemo(
    () =>
      (s?.shops.items ?? []).filter(
        (shop) => shop.metrics.spend.reasonCode !== "not_applicable" && shop.metrics.spend.reasonCode !== "no_records",
      ),
    [s?.shops.items],
  );
  const inactivePromotionShops = useMemo(
    () =>
      (s?.shops.items ?? []).filter(
        (shop) => shop.metrics.spend.reasonCode === "not_applicable" || shop.metrics.spend.reasonCode === "no_records",
      ),
    [s?.shops.items],
  );
  const latestCutoff = useMemo(() => {
    const dates = (data?.context.freshness ?? [])
      .map((f) => f.dataThrough)
      .filter((d): d is string => Boolean(d))
      .sort();
    return dates[0] ?? null;
  }, [data?.context.freshness]);

  return (
    <div className="promotion-insights promotion-integrated nr-root">
      {/* 1. Single-Row Top Context Bar */}
      <section className="nr-context-bar" aria-label="推广分析筛选条件">
        <div className="nr-context-title">
          <h1>推广分析</h1>
          <span className="nr-context-badge">纯平台归因</span>
        </div>

        <div className="nr-seg" role="tablist" aria-label="推广分析平台">
          {(["京东", "天猫"] as const).map((name) => (
            <button
              key={name}
              type="button"
              role="tab"
              aria-selected={platform === name}
              onClick={() => onSelectPlatform(name)}
            >
              {name}推广
            </button>
          ))}
        </div>

        <div className="nr-popover-wrap" ref={shopWrapRef}>
          <button
            type="button"
            className="nr-btn"
            aria-haspopup="dialog"
            aria-expanded={shopPopoverOpen}
            onClick={() => setShopPopoverOpen((v) => !v)}
          >
            {selectedShopKeys.length ? `已选 ${selectedShopKeys.length} 家店铺 ▾` : "全部有效店铺 ▾"}
          </button>
          {shopPopoverOpen && (
            <div className="nr-popover-panel" style={{ left: 0, right: "auto", width: 300 }} role="dialog" aria-label="推广店铺筛选">
              <div className="nr-popover-head">
                <strong>选择{platform}推广店铺</strong>
                <button type="button" className="nr-popover-close" onClick={() => setShopPopoverOpen(false)}>
                  ×
                </button>
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="nr-btn"
                  onClick={() => {
                    onSelectShopKeys([]);
                    setShopPopoverOpen(false);
                  }}
                >
                  查看全部有效店铺
                </button>
                {activePromotionShops.length > 0 && inactivePromotionShops.length > 0 && (
                  <button
                    type="button"
                    className="nr-btn"
                    data-tone="brand"
                    onClick={() => {
                      onSelectShopKeys(activePromotionShops.map((item) => item.shopKey));
                      setShopPopoverOpen(false);
                    }}
                  >
                    仅看在投店铺 ({activePromotionShops.length})
                  </button>
                )}
              </div>
              <div style={{ display: "grid", gap: 6, maxHeight: 220, overflowY: "auto" }}>
                {(s?.shops.items ?? []).map((shop) => {
                  const checked = !selectedShopKeys.length || selectedShopKeys.includes(shop.shopKey);
                  const shopTag =
                    shop.metrics.spend.reasonCode === "not_applicable"
                      ? "未开通推广"
                      : shop.metrics.spend.reasonCode === "no_records"
                        ? "当期无记录"
                        : null;
                  return (
                    <label key={shop.shopKey} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12 }}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(event) => {
                          const current = selectedShopKeys.length
                            ? [...selectedShopKeys]
                            : (s?.shops.items ?? []).map((item) => item.shopKey);
                          const next = event.target.checked
                            ? [...new Set([...current, shop.shopKey])]
                            : current.filter((k) => k !== shop.shopKey);
                          onSelectShopKeys(next);
                        }}
                      />
                      <span>{shop.shopName}</span>
                      {shopTag && (
                        <span style={{ marginLeft: "auto", fontSize: 11, color: "var(--nr-muted, #6b7280)" }}>
                          {shopTag}
                        </span>
                      )}
                    </label>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        <div className="nr-date-wrap date-selector" ref={dateWrapRef}>
          <button
            type="button"
            className="nr-date-btn"
            aria-label="选择推广统计日期"
            aria-expanded={dateOpen}
            onClick={() => setDateOpen((v) => !v)}
          >
            {startDate} — {endDate} ▾
          </button>
          {dateOpen && (
            <StatisticalPeriodPicker
              minDate={`${Number(today.slice(0, 4)) - 1}-01-01`}
              maxDate={today}
              startDate={startDate}
              endDate={endDate}
              periodIntent={
                periodKind === "quarter"
                  ? "quarter"
                  : ["rolling", "last7", "last15", "last30"].includes(periodKind)
                    ? "rolling"
                    : undefined
              }
              onCancel={() => setDateOpen(false)}
              onApply={(from, to, intent) => {
                setDateOpen(false);
                props.onApplyPeriod?.(from, to, intent);
              }}
            />
          )}
        </div>

        <div className="nr-seg" role="group" aria-label="推广趋势粒度">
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
              onClick={() => onContextChange({ grain: g, page: 1 })}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="nr-control-group">
          <label className="nr-check-pill">
            <input
              type="checkbox"
              checked={context.previous}
              onChange={(e) => onContextChange({ previous: e.target.checked })}
            />
            <span>环比</span>
          </label>
          <label className="nr-check-pill">
            <input
              type="checkbox"
              checked={context.yearAgo}
              onChange={(e) => onContextChange({ yearAgo: e.target.checked })}
            />
            <span>同比</span>
          </label>
        </div>

        <div className="nr-context-spacer">
          {context.returnTo && (
            <button type="button" className="nr-btn" onClick={props.onReturn}>
              ← 返回原列表
            </button>
          )}
          {selectedShopKeys.length === 0 &&
            activePromotionShops.length > 0 &&
            inactivePromotionShops.length > 0 &&
            s &&
            s.summary.spendRate.status !== "available" && (
              <button
                type="button"
                className="nr-btn"
                data-tone="brand"
                title="部分授权店铺未开通推广导致全店汇总比率按口径留空，点击仅看在投店铺即可恢复完整费率与 ROI"
                onClick={() => onSelectShopKeys(activePromotionShops.map((item) => item.shopKey))}
              >
                仅看 {activePromotionShops.length} 家在投店
              </button>
            )}
          {latestCutoff && endDate > latestCutoff && startDate <= latestCutoff && props.onApplyPeriod && (
            <button
              type="button"
              className="nr-btn"
              data-tone="brand"
              title={`当前所选截止日 ${endDate} 晚于最新数据日 ${latestCutoff}，对齐后可恢复完整费率、ROI 与环比`}
              onClick={() => props.onApplyPeriod?.(startDate, latestCutoff)}
            >
              数据截至 {latestCutoff.slice(5)} · 对齐
            </button>
          )}
          {isWithinT15 && (
            <span
              className="nr-health-pill"
              data-tone="watch"
              title="近 15 天内归因成交数据仍在平台归因回溯窗口内，请待 T-15 成熟后再做最终复盘"
            >
              ⏱ T-15 归因期
            </span>
          )}
          <button type="button" className="nr-btn" onClick={onRefresh}>
            ↻ 刷新
          </button>
          <NetshopScopePopover label="平台口径" title="推广分析 · 纯平台归因口径与覆盖">
            {data && s ? (
              <>
                <div className="nr-popover-section">
                  <h4>范围与比较窗口</h4>
                  <div className="nr-popover-kv">
                    <span>本期</span>
                    <strong>
                      {data.context.periods.current.startDate} — {data.context.periods.current.endDate} (
                      {data.context.periods.current.days}天)
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>环比基期</span>
                    <strong>
                      {data.context.periods.previous.startDate} — {data.context.periods.previous.endDate}
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>归因窗口</span>
                    <strong>{s.attribution.window ?? "来源未单独核验"}</strong>
                  </div>
                </div>
                {rateCoverage && (
                  <div className="nr-popover-section">
                    <h4>推广与商品店日配对覆盖</h4>
                    <InsightSourceCoverage coverage={rateCoverage} label="费率配对" />
                    {s.matchedRange && (
                      <div className="nr-popover-kv">
                        <span>辅助匹配费率 ({s.matchedRange.scopeLabel})</span>
                        <strong>{fmtAny(s.matchedRange.metrics.spendRate)}</strong>
                      </div>
                    )}
                  </div>
                )}
                <div className="nr-popover-section">
                  <h4>来源截止日</h4>
                  {data.context.freshness.map((f) => (
                    <div className="nr-popover-kv" key={f.sourceId}>
                      <span>{f.sourceId}</span>
                      <strong>{f.dataThrough ?? "未导入"}</strong>
                    </div>
                  ))}
                </div>
                <div className="nr-popover-section">
                  <h4>纯平台归因边界（不含 ERP 成本与毛利）</h4>
                  <ul className="nr-popover-list">
                    <li>
                      {s.attribution.amountDefinition === "jd_total_order_amount"
                        ? "京东归因金额为平台总订单金额，非退款后净额。"
                        : s.attribution.amountDefinition === "tmall_gross_amount"
                          ? "天猫推广报表无净成交字段时，采用阿里妈妈已导入的总成交归因（含退前）计算归因成交与 ROI。"
                          : "天猫归因金额为推广来源净成交金额。"}
                    </li>
                    <li>ROI = 平台归因成交 ÷ 推广花费（ROAS），目标 ROI 仅为页面参考线，不代表 ERP 保本线。</li>
                    <li>同一批事实的商品、计划、单元、关键词、搜索词 5 视角各自独立，切勿重复相加。</li>
                  </ul>
                </div>
              </>
            ) : (
              <p style={{ fontSize: 12, color: "#6e7e74" }}>等待推广数据加载…</p>
            )}
          </NetshopScopePopover>
        </div>
      </section>

      {productFocusBanner}
      {weeklyAdviceNode}
      {readStateNotice}

      {data && s && (
        <>
          {/* Tmall Store-Level Promotion Disclosure Banner (when present) */}
          <StoreLevelPromotionNote storeLevel={s.storeLevel} />

          {/* 2. 6-Card Pure-Platform KPI Strip */}
          <section className="np-promo-kpi-grid" aria-label="推广核心平台指标">
            <article className="nr-kpi-card active">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">推广花费</span>
                <span className="nr-kpi-tag">{platform}</span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">{fmtCnyCompact(metricNum(s.summary.spend))}</strong>
                <NetshopSparkline values={spendSpark} color="#396149" width={60} height={22} label="推广花费走势" />
              </div>
              <div className="nr-kpi-foot">
                {context.previous && (
                  <NetshopDeltaPill
                    label="环比"
                    value={cmpVal(s.comparisons.spend.previous).value}
                    kind={cmpVal(s.comparisons.spend.previous).kind}
                  />
                )}
                {context.yearAgo && (
                  <NetshopDeltaPill
                    label="同比"
                    value={cmpVal(s.comparisons.spend.yearAgo).value}
                    kind={cmpVal(s.comparisons.spend.yearAgo).kind}
                  />
                )}
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">{amountLabel}</span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">{fmtCnyCompact(attrPayVal)}</strong>
                <NetshopSparkline values={attrSpark} color="#2d8a7e" width={60} height={22} label="归因成交走势" />
              </div>
              <div className="nr-kpi-foot">
                {context.previous && (
                  <NetshopDeltaPill
                    label="环比"
                    value={cmpVal(s.comparisons.attributedPayment.previous).value}
                    kind={cmpVal(s.comparisons.attributedPayment.previous).kind}
                  />
                )}
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">推广 ROI (ROAS)</span>
                <span className="nr-kpi-tag">目标 ≥{targetRoi.toFixed(1)}x</span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">{fmtAny(s.summary.roas)}</strong>
                <NetshopSparkline values={roasSpark} color="#d48a29" width={60} height={22} label="ROI走势" />
              </div>
              <div className="nr-kpi-foot">
                {context.previous && (
                  <NetshopDeltaPill
                    label="环比"
                    value={cmpVal(s.comparisons.roas.previous).value}
                    kind={cmpVal(s.comparisons.roas.previous).kind}
                  />
                )}
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">推广费率</span>
                <span className="nr-kpi-tag">同日配对</span>
              </div>
              <strong className="nr-kpi-value">{fmtAny(s.summary.spendRate)}</strong>
              <div className="nr-kpi-foot">
                <span>
                  {s.matchedRange ? `匹配集 ${fmtAny(s.matchedRange.metrics.spendRate)}` : "花费 ÷ 平台成交"}
                </span>
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">点击成本 CPC</span>
                <span className="nr-kpi-tag">CTR {fmtAny(s.summary.ctr)}</span>
              </div>
              <strong className="nr-kpi-value">{fmtAny(s.summary.cpc)}</strong>
              <div className="nr-kpi-foot">
                {context.previous && (
                  <NetshopDeltaPill
                    label="环比"
                    value={cmpVal(s.comparisons.cpc.previous).value}
                    kind={cmpVal(s.comparisons.cpc.previous).kind}
                  />
                )}
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">点击 / {orderLabel}</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(clicksVal)}</strong>
              <div className="nr-kpi-foot">
                <span>{orderLabel} {fmtInt(ordersVal)}</span>
              </div>
            </article>
          </section>

          {/* 3. Middle 2-Column Split: Dual-Axis Spend x ROI + Ad Funnel / Shop Spend / Drivers */}
          <div className="nr-grid-2">
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>
                    推广花费（柱）×{" "}
                    {rightAxisMetric === "roas"
                      ? "推广 ROI（折线）"
                      : rightAxisMetric === "attributedPayment"
                        ? "归因成交（折线）"
                        : "CPC（折线）"}
                  </h2>
                  <p className="nr-card-sub">
                    点击任意日期柱定位下方对象表到该日期 · 顶部整期汇总保持不变
                  </p>
                </div>
                <div className="nr-seg" role="group" aria-label="推广图右轴指标">
                  <button
                    type="button"
                    aria-pressed={rightAxisMetric === "roas"}
                    onClick={() => setRightAxisMetric("roas")}
                  >
                    ROI
                  </button>
                  <button
                    type="button"
                    aria-pressed={rightAxisMetric === "attributedPayment"}
                    onClick={() => setRightAxisMetric("attributedPayment")}
                  >
                    归因成交
                  </button>
                  <button
                    type="button"
                    aria-pressed={rightAxisMetric === "cpc"}
                    onClick={() => setRightAxisMetric("cpc")}
                  >
                    CPC
                  </button>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopDualAxisChart
                  mode="bar-line"
                  points={chartPoints}
                  primaryLabel="推广花费"
                  secondaryLabel={
                    rightAxisMetric === "roas"
                      ? "推广 ROI (ROAS)"
                      : rightAxisMetric === "attributedPayment"
                        ? amountLabel
                        : "点击成本 CPC"
                  }
                  primaryColor="#396149"
                  secondaryColor={rightAxisMetric === "roas" ? "#d48a29" : rightAxisMetric === "attributedPayment" ? "#2d8a7e" : "#7c6bb8"}
                  formatPrimary={(v) => fmtCnyCompact(v)}
                  formatPrimaryAxis={fmtWanAxis}
                  formatSecondary={(v) =>
                    rightAxisMetric === "roas"
                      ? v === null
                        ? "—"
                        : `${v.toFixed(2)}x`
                      : fmtCnyCompact(v)
                  }
                  formatSecondaryAxis={(v) =>
                    rightAxisMetric === "roas" ? `${v.toFixed(1)}x` : fmtWanAxis(v)
                  }
                  onSelectPoint={(_, idx) => {
                    const pt = s.trend.items[idx];
                    if (pt) onSelectTrendDate(pt.startDate, pt.endDate);
                  }}
                />
              </div>
            </section>

            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>
                    {sideTab === "funnel"
                      ? "广告触达与转化漏斗"
                      : sideTab === "shops"
                        ? "店铺推广投入分布"
                        : "推广花费增减贡献"}
                  </h2>
                  <p className="nr-card-sub">
                    {sideTab === "funnel"
                      ? "展现 → 点击 → 归因订单 → 归因成交（点击不等同去重访客）"
                      : sideTab === "shops"
                        ? "点击单店直接下钻过滤推广对象"
                        : `完整可比集合 ${s.contributions.comparedObjectCount} 个对象（前 5 加投 + 前 3 缩投）`}
                  </p>
                </div>
                <div className="nr-seg" role="tablist" aria-label="推广效率视角">
                  <button type="button" role="tab" aria-selected={sideTab === "funnel"} onClick={() => setSideTab("funnel")}>
                    触达漏斗
                  </button>
                  <button type="button" role="tab" aria-selected={sideTab === "shops"} onClick={() => setSideTab("shops")}>
                    店铺投入
                  </button>
                  <button type="button" role="tab" aria-selected={sideTab === "contrib"} onClick={() => setSideTab("contrib")}>
                    增减贡献
                  </button>
                </div>
              </header>
              <div className="nr-card-body">
                {sideTab === "funnel" && (
                  <div className="np-promo-funnel">
                    <div className="np-funnel-step">
                      <div className="np-funnel-meta">
                        <span>① 广告展现</span>
                        <strong>{fmtInt(impressionsVal)}</strong>
                      </div>
                      <div className="np-funnel-bar"><span style={{ width: "100%", background: "#396149" }} /></div>
                    </div>
                    <div className="np-funnel-step">
                      <div className="np-funnel-meta">
                        <span>② 广告点击（CTR {fmtAny(s.summary.ctr)}）</span>
                        <strong>{fmtInt(clicksVal)}</strong>
                      </div>
                      <div className="np-funnel-bar">
                        <span
                          style={{
                            width: `${impressionsVal && clicksVal ? Math.min(100, Math.max(8, (clicksVal / impressionsVal) * 800)) : 35}%`,
                            background: "#2d8a7e",
                          }}
                        />
                      </div>
                    </div>
                    <div className="np-funnel-step">
                      <div className="np-funnel-meta">
                        <span>③ {orderLabel}（CPC {fmtAny(s.summary.cpc)}）</span>
                        <strong>{fmtInt(ordersVal)}</strong>
                      </div>
                      <div className="np-funnel-bar">
                        <span
                          style={{
                            width: `${clicksVal && ordersVal ? Math.min(100, Math.max(6, (ordersVal / clicksVal) * 400)) : 20}%`,
                            background: "#d48a29",
                          }}
                        />
                      </div>
                    </div>
                    <div className="np-funnel-step">
                      <div className="np-funnel-meta">
                        <span>④ {amountLabel}（ROI {fmtAny(s.summary.roas)}）</span>
                        <strong>{fmtCnyCompact(attrPayVal)}</strong>
                      </div>
                      <div className="np-funnel-bar">
                        <span style={{ width: "42%", background: "#7c6bb8" }} />
                      </div>
                    </div>
                    <p style={{ fontSize: 11, color: "#6e7e74", marginTop: 6 }}>
                      归因成交不等于平台全店成交，不通过相减推算自然流量。
                    </p>
                  </div>
                )}

                {sideTab === "shops" && (
                  <NetshopHorizontalBars
                    items={shopBars}
                    emptyText="当前为单店范围或暂无多店推广投入分布。"
                  />
                )}

                {sideTab === "contrib" && (
                  <NetshopHorizontalBars
                    items={contribBars}
                    emptyText="当前范围暂无可比两期的推广花费增减贡献明细。"
                  />
                )}
              </div>
            </section>
          </div>

          {/* 4. Bottom 5-Perspective Object Table Card */}
          <section className="nr-card" id="promotion-objects">
            <header className="nr-card-head">
              <div>
                <h2>投放结构与 5 视角对象明细</h2>
                <p className="nr-card-sub">
                  {focus ? `已按点击日期聚焦：${focus.startDate} — ${focus.endDate}` : `整期对象 ${startDate} — ${endDate}`} ·
                  5 视角分别独立阅读，切勿跨视角相加
                </p>
              </div>
              <div className="nr-card-actions">
                <div className="nr-seg" role="tablist" aria-label="推广对象5视角">
                  {(["product", "plan", "unit", "keyword", "search_term"] as const).map((kind) => (
                    <button
                      key={kind}
                      type="button"
                      role="tab"
                      disabled={!s.objectCapabilities[kind].canQuery}
                      title={s.objectCapabilities[kind].message}
                      aria-selected={objectKind === kind}
                      onClick={() => onSelectObjectKind(kind)}
                    >
                      {objectLabels[kind]}
                    </button>
                  ))}
                </div>
                {focus && (
                  <button type="button" className="nr-btn" onClick={onClearDateFocus}>
                    返回整期对象
                  </button>
                )}
              </div>
            </header>

            <div className="np-promo-table-tools">
              <form
                style={{ display: "inline-flex", gap: 6, alignItems: "center" }}
                onSubmit={(e) => {
                  e.preventDefault();
                  onContextChange({ q: queryDraft.trim(), page: 1 });
                }}
              >
                <input
                  className="nr-search-input"
                  aria-label="搜索推广对象"
                  placeholder="搜索名称 / ID / 关键词 · Enter"
                  maxLength={120}
                  value={queryDraft}
                  onChange={(e) => setQueryDraft(e.target.value)}
                />
                <button type="submit" className="nr-btn">搜索</button>
                {context.q && (
                  <button
                    type="button"
                    className="nr-btn"
                    onClick={() => {
                      setQueryDraft("");
                      onContextChange({ q: "", page: 1 });
                    }}
                  >
                    清空
                  </button>
                )}
              </form>

              <select
                className="nr-select"
                aria-label="推广对象排序"
                value={sort}
                onChange={(e) => onSelectSort(e.target.value as PromotionSort)}
              >
                {PROMOTION_SORTS.map((key) => (
                  <option key={key} value={key}>
                    {sortLabels[key]}
                  </option>
                ))}
              </select>

              <select
                className="nr-select"
                aria-label="推广每页条数"
                value={context.pageSize}
                onChange={(e) => onContextChange({ pageSize: Number(e.target.value), page: 1 })}
              >
                {[20, 50, 100].map((n) => (
                  <option key={n} value={n}>
                    {n} 条/页
                  </option>
                ))}
              </select>

              <label className="nr-check-pill" style={{ marginLeft: "auto" }} title="纯平台目标参考线，非 ERP 保本线">
                <span>目标 ROI 参考</span>
                <input
                  type="number"
                  min={0.5}
                  max={50}
                  step={0.5}
                  value={targetRoi}
                  onChange={(e) => updateTargetRoi(Number(e.target.value))}
                  style={{ width: 52, border: "1px solid #d5dfd9", borderRadius: 4, padding: "1px 4px", fontSize: 12 }}
                />
                <span>x</span>
              </label>
            </div>

            {s.listScope.productFocus?.status === "unavailable" ? (
              <div className="nr-card-body">
                <CapabilityGap reason={s.listScope.productFocus.message} />
              </div>
            ) : objectCapability && objectCapability.status !== "available" ? (
              <div className="nr-card-body">
                <CapabilityGap reason={objectCapability.message} />
              </div>
            ) : (
              <>
                <div className="nr-table-wrap">
                  <table className="nr-table">
                    <thead>
                      <tr>
                        <th className="left">对象 / 来源身份</th>
                        <th className="left">店铺</th>
                        <th>
                          {s.listScope.objectKind === "product" && s.attribution.amountDefinition === "jd_total_order_amount"
                            ? "跟单分摊花费"
                            : "推广花费"}{" "}
                          / 占比
                        </th>
                        <th>归因成交</th>
                        <th>ROI & 达标</th>
                        <th>点击 / {orderLabel}</th>
                        <th>CTR / CPC</th>
                        {context.previous && <th>花费环比</th>}
                        <th>诊断</th>
                      </tr>
                    </thead>
                    <tbody>
                      {s.items.map((item) => {
                        const roasNum = metricNum(item.metrics.roas);
                        const spendCmp = cmpVal(item.comparisons.spend.previous);
                        const meetsTarget = roasNum !== null && roasNum >= targetRoi;
                        const belowTarget = roasNum !== null && roasNum < targetRoi;
                        const isSearchTerm = item.objectKind === "keyword" || item.objectKind === "search_term";
                        const hasOrders = (metricNum(item.metrics.orders) ?? 0) > 0;
                        return (
                          <tr
                            key={item.rowKey}
                            className={item.id !== null && item.drillable ? "clickable" : undefined}
                            onClick={() => {
                              if (item.id !== null && item.drillable) onChooseObject(item);
                            }}
                          >
                            <td className="left">
                              <div style={{ maxWidth: 300 }}>
                                <strong
                                  style={{
                                    display: "block",
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                    whiteSpace: "nowrap",
                                  }}
                                  title={item.title || item.id || ""}
                                >
                                  {item.title || item.id || "未提供对象名称"}
                                </strong>
                                <small style={{ color: "#6e7e74", fontSize: 11 }}>
                                  {identityLabels[item.identityKind]} · {item.id ?? "缺ID"}
                                  {item.matchType ? ` · ${item.matchType}` : ""}
                                </small>
                              </div>
                            </td>
                            <td className="left">{item.shopName}</td>
                            <td>
                              <div className="nr-cell-stack">
                                <strong>{fmtAny(item.metrics.spend)}</strong>
                                <span className="nr-cell-baseline">占比 {fmtAny(item.spendShare)}</span>
                              </div>
                            </td>
                            <td><strong>{fmtAny(item.metrics.attributedPayment)}</strong></td>
                            <td className={belowTarget ? "warn-cell" : undefined}>
                              <div className="nr-cell-stack">
                                <strong>{fmtAny(item.metrics.roas)}</strong>
                                {roasNum !== null && (
                                  <span
                                    className="nr-health-pill"
                                    data-tone={meetsTarget ? "steady" : "watch"}
                                    style={{ fontSize: 10, padding: "0 6px" }}
                                  >
                                    {meetsTarget ? "达参考线" : isSearchTerm && hasOrders ? "有单慎否" : "低于参考"}
                                  </span>
                                )}
                              </div>
                            </td>
                            <td>
                              <div className="nr-cell-stack">
                                <span>{fmtAny(item.metrics.clicks)}</span>
                                <span className="nr-cell-baseline">{fmtAny(item.metrics.orders)} 单</span>
                              </div>
                            </td>
                            <td>
                              <div className="nr-cell-stack">
                                <span>{fmtAny(item.metrics.ctr)}</span>
                                <span className="nr-cell-baseline">{fmtAny(item.metrics.cpc)}</span>
                              </div>
                            </td>
                            {context.previous && (
                              <td>
                                <div className="nr-cell-stack">
                                  <NetshopDeltaPill value={spendCmp.value} kind={spendCmp.kind} />
                                  <span className="nr-cell-baseline">{fmtAny(item.changes.spend.previous)}</span>
                                </div>
                              </td>
                            )}
                            <td>
                              {item.id !== null && item.drillable ? (
                                <button
                                  type="button"
                                  className="nr-btn-ghost"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onChooseObject(item);
                                  }}
                                >
                                  详情 →
                                </button>
                              ) : (
                                <span style={{ fontSize: 11, color: "#6e7e74" }}>—</span>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                      {s.items.length === 0 && (
                        <tr>
                          <td colSpan={context.previous ? 9 : 8}>
                            <div className="nr-empty-box">当前筛选范围内没有推广对象记录。</div>
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
                <div style={{ padding: "0 16px 8px" }}>
                  <InsightListPagination
                    pagination={s.pagination}
                    onPage={(page) => onContextChange({ page })}
                  />
                </div>
              </>
            )}
          </section>

          {/* 5. Deep Diagnostic Report Strip (Collapsible, keeps existing HTML/XLSX diagnostic generator) */}
          <section className="nr-card">
            <header className="nr-card-head">
              <div>
                <h2>深度推广诊断报告（HTML / XLSX 导出）</h2>
                <p className="nr-card-sub">
                  支持京东单店 1—7 个完整自然日的深度诊断复盘与离线报告导出
                </p>
              </div>
              <button type="button" className="nr-btn" onClick={() => setDiagOpen((v) => !v)}>
                {diagOpen ? "收起诊断面板 ↑" : "展开深度诊断 ↓"}
              </button>
            </header>
            {diagOpen && <div className="nr-card-body">{diagnosticNode}</div>}
          </section>

          {/* Right Slide-Over Object Detail Drawer */}
          <NetshopSlideDrawer
            open={selectedObject !== null}
            title={selectedObject ? selectedObject.title || selectedObject.id || "推广对象详情" : ""}
            subtitle={
              selectedObject
                ? `${objectLabels[selectedObject.objectKind]} · ${selectedObject.shopKey.replace("\u001f", " · ")} · ID ${selectedObject.id}`
                : undefined
            }
            onClose={onCloseDrawer}
          >
            {objectDetailNode}
          </NetshopSlideDrawer>
        </>
      )}
    </div>
  );
}
