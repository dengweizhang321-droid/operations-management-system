"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { loadPanoramaContext, loadStorePanorama } from "../panorama/data";
import type { PanoramaB2bSummary } from "../panorama/contract";
import StatisticalPeriodPicker from "../../statistical-period-picker";
import { shanghaiIsoToday, type CurrentUser } from "../../module-view-shared";
import { DashboardGridSkeleton } from "../../ui/skeleton";
import {
  NETSHOP_SERIES_PALETTE,
  NetshopHorizontalBars,
  NetshopScopePopover,
  NetshopStackedShareBar,
  type NetshopHBarItem,
  type NetshopShareSegment,
} from "../shared/redesign-primitives";
import "./b2b.css";

const fmtCnyCompact = (cents: number | null | undefined) => {
  if (cents === null || cents === undefined || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) {
    return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
  }
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

const fmtCny = (cents: number | null | undefined) =>
  cents === null || cents === undefined || !Number.isFinite(cents)
    ? "—"
    : `¥${(cents / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const fmtInt = (v: number | null | undefined) =>
  v === null || v === undefined || !Number.isFinite(v) ? "—" : Math.round(v).toLocaleString("zh-CN");

const fmtPct = (v: number | null | undefined) =>
  v === null || v === undefined || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(2)}%`;

type ShopB2bEntry = {
  shopKey: string;
  shopName: string;
  b2b: PanoramaB2bSummary | null;
  shopPaymentCents: number | null;
};

/** Pure-platform Enterprise Purchase (jd_b2b) Analysis — Plan A. Strictly a subset of store sales. */
export default function B2bAnalysisView({
  startDate,
  endDate,
  periodKind,
  onApplyPeriod,
  currentUser,
  onOpenImport,
  onOpenShopAnalysis,
}: {
  startDate: string;
  endDate: string;
  periodKind: string;
  onApplyPeriod?: (start: string, end: string, intent?: "rolling" | "quarter") => void;
  currentUser: CurrentUser | null;
  onOpenImport?: () => void;
  onOpenShopAnalysis?: (platform: "京东" | "天猫", shopKey: string) => void;
}) {
  const [dateOpen, setDateOpen] = useState(false);
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [selectedShopKey, setSelectedShopKey] = useState<string>("");
  const [leftTab, setLeftTab] = useState<"bu" | "province">("bu");
  const [searchQuery, setSearchQuery] = useState("");
  const dateWrapRef = useRef<HTMLDivElement>(null);

  const [state, setState] = useState<{
    key: string;
    loading: boolean;
    error: string;
    shops: ShopB2bEntry[];
  }>({ key: "", loading: true, error: "", shops: [] });

  const principal = JSON.stringify([
    currentUser?.email ?? "edge-local",
    currentUser?.role ?? "edge-local",
    currentUser?.scopeRestricted ?? false,
  ]);
  const readKey = `${principal}|${startDate}|${endDate}|${periodKind}|${refreshNonce}`;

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
    const controller = new AbortController();
    setState({ key: readKey, loading: true, error: "", shops: [] });
    void (async () => {
      try {
        const dirQuery = new URLSearchParams({
          platform: "京东",
          dimension: "spu",
          startDate,
          endDate,
          periodKind,
        });
        const ctx = await loadPanoramaContext(dirQuery, controller.signal);
        if (controller.signal.aborted) return;
        const jdShopKeys = ctx.effectiveScope.shopKeys.filter((k) => k.startsWith("京东\u001f")).slice(0, 12);
        if (!jdShopKeys.length) {
          setState({ key: readKey, loading: false, error: "", shops: [] });
          return;
        }
        const results = await Promise.allSettled(
          jdShopKeys.map(async (shopKey): Promise<ShopB2bEntry> => {
            const q = new URLSearchParams({
              platform: "京东",
              outlet: shopKey,
              dimension: "spu",
              startDate,
              endDate,
              periodKind,
              section: "performance",
              q: "",
              page: "1",
              pageSize: "5",
              grain: "day",
            });
            const res = await loadStorePanorama(q, controller.signal);
            const shopPayment =
              res.sources.products.state === "ready" &&
              res.sources.products.data.sections.summary.payment.status === "available"
                ? res.sources.products.data.sections.summary.payment.value
                : null;
            return {
              shopKey,
              shopName: shopKey.split("\u001f")[1] ?? shopKey,
              b2b: res.shopInsights?.b2bSummary ?? null,
              shopPaymentCents: shopPayment,
            };
          }),
        );
        if (controller.signal.aborted) return;
        const entries: ShopB2bEntry[] = results
          .filter((r): r is PromiseFulfilledResult<ShopB2bEntry> => r.status === "fulfilled")
          .map((r) => r.value)
          .sort((a, b) => (b.b2b?.paymentCents ?? -1) - (a.b2b?.paymentCents ?? -1));
        setState({ key: readKey, loading: false, error: "", shops: entries });
      } catch (err) {
        if (!controller.signal.aborted) {
          setState({
            key: readKey,
            loading: false,
            error: err instanceof Error ? err.message : "企业购数据读取失败",
            shops: [],
          });
        }
      }
    })();
    return () => controller.abort();
  }, [readKey, startDate, endDate, periodKind]);

  const shops = useMemo(
    () => (state.key === readKey ? state.shops : []),
    [state.key, state.shops, readKey],
  );
  const loading = state.key === readKey ? state.loading : true;
  const error = state.key === readKey ? state.error : "";

  const activeEntries = useMemo(() => {
    if (!selectedShopKey) return shops;
    const found = shops.filter((s) => s.shopKey === selectedShopKey);
    return found.length ? found : shops;
  }, [shops, selectedShopKey]);

  const aggregated = useMemo(() => {
    const withData = activeEntries.filter((e): e is ShopB2bEntry & { b2b: PanoramaB2bSummary } => e.b2b !== null);
    if (!withData.length) return null;

    let paymentCents = 0;
    let orders = 0;
    let quantity = 0;
    let customers = 0;
    let totalShopPayment = 0;
    let allHaveShopPayment = true;
    let coveredDaysMax = 0;
    let requestedDays = withData[0].b2b.requestedDays;

    const buMap = new Map<string, { bu: string; paymentCents: number; orders: number; quantity: number; customers: number }>();
    const provMap = new Map<string, { province: string; paymentCents: number; orders: number; quantity: number }>();
    const prodMap = new Map<string, { skuId: string; productName: string; category: string; shopName: string; paymentCents: number; orders: number; quantity: number; customers: number }>();
    const catMap = new Map<string, { category: string; paymentCents: number; orders: number; quantity: number }>();

    withData.forEach((entry) => {
      const b = entry.b2b;
      paymentCents += b.paymentCents;
      orders += b.orders;
      quantity += b.quantity;
      customers += b.customers;
      coveredDaysMax = Math.max(coveredDaysMax, b.coveredDays);
      requestedDays = b.requestedDays;
      if (entry.shopPaymentCents !== null) totalShopPayment += entry.shopPaymentCents;
      else allHaveShopPayment = false;

      b.byBu.forEach((r) => {
        const cur = buMap.get(r.bu) ?? { bu: r.bu, paymentCents: 0, orders: 0, quantity: 0, customers: 0 };
        cur.paymentCents += r.paymentCents;
        cur.orders += r.orders;
        cur.quantity += r.quantity;
        cur.customers += r.customers;
        buMap.set(r.bu, cur);
      });

      b.topProvinces.forEach((r) => {
        const cur = provMap.get(r.province) ?? { province: r.province, paymentCents: 0, orders: 0, quantity: 0 };
        cur.paymentCents += r.paymentCents;
        cur.orders += r.orders;
        cur.quantity += r.quantity;
        provMap.set(r.province, cur);
      });

      b.topProducts.forEach((p) => {
        const key = `${entry.shopName}:${p.skuId}:${p.productName}`;
        const cur = prodMap.get(key) ?? {
          skuId: p.skuId,
          productName: p.productName,
          category: p.category,
          shopName: entry.shopName,
          paymentCents: 0,
          orders: 0,
          quantity: 0,
          customers: 0,
        };
        cur.paymentCents += p.paymentCents;
        cur.orders += p.orders;
        cur.quantity += p.quantity;
        cur.customers += p.customers;
        prodMap.set(key, cur);

        const catName = p.category || "未分类";
        const catCur = catMap.get(catName) ?? { category: catName, paymentCents: 0, orders: 0, quantity: 0 };
        catCur.paymentCents += p.paymentCents;
        catCur.orders += p.orders;
        catCur.quantity += p.quantity;
        catMap.set(catName, catCur);
      });
    });

    const singleShare = withData.length === 1 ? withData[0].b2b.shareOfShopPayment : null;
    const shareOfShopPayment =
      singleShare !== null
        ? singleShare
        : allHaveShopPayment && totalShopPayment > 0
          ? paymentCents / totalShopPayment
          : null;

    return {
      coveredDays: coveredDaysMax,
      requestedDays,
      paymentCents,
      orders,
      quantity,
      customers,
      shareOfShopPayment,
      byBu: [...buMap.values()].sort((a, b) => b.paymentCents - a.paymentCents),
      topProvinces: [...provMap.values()].sort((a, b) => b.paymentCents - a.paymentCents),
      topProducts: [...prodMap.values()].sort((a, b) => b.paymentCents - a.paymentCents),
      byCategory: [...catMap.values()].sort((a, b) => b.paymentCents - a.paymentCents),
    };
  }, [activeEntries]);

  const filteredProducts = useMemo(() => {
    const list = aggregated?.topProducts ?? [];
    const q = searchQuery.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (item) =>
        item.productName.toLowerCase().includes(q) ||
        item.skuId.toLowerCase().includes(q) ||
        item.category.toLowerCase().includes(q) ||
        item.shopName.toLowerCase().includes(q),
    );
  }, [aggregated, searchQuery]);

  const buSegments: NetshopShareSegment[] = (aggregated?.byBu ?? []).map((row, idx) => ({
    key: row.bu,
    label: row.bu,
    value: row.paymentCents,
    amountText: fmtCnyCompact(row.paymentCents),
    color: NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length],
  }));

  const leftBars: NetshopHBarItem[] =
    leftTab === "bu"
      ? (aggregated?.byBu ?? []).map((row) => ({
          key: row.bu,
          label: row.bu,
          sublabel: `${fmtInt(row.orders)} 单 · ${fmtInt(row.quantity)} 件 · ${fmtInt(row.customers)} 人次`,
          value: row.paymentCents,
          primaryText: fmtCnyCompact(row.paymentCents),
          secondaryText:
            aggregated && aggregated.paymentCents > 0
              ? `${((row.paymentCents / aggregated.paymentCents) * 100).toFixed(1)}%`
              : "—",
          tone: "brand",
        }))
      : (aggregated?.topProvinces ?? []).slice(0, 10).map((row) => ({
          key: row.province,
          label: row.province,
          sublabel: `${fmtInt(row.orders)} 单 · ${fmtInt(row.quantity)} 件`,
          value: row.paymentCents,
          primaryText: fmtCnyCompact(row.paymentCents),
          secondaryText:
            aggregated && aggregated.paymentCents > 0
              ? `${((row.paymentCents / aggregated.paymentCents) * 100).toFixed(1)}%`
              : "—",
          tone: "amber",
        }));

  const rightBars: NetshopHBarItem[] =
    !selectedShopKey && shops.filter((s) => s.b2b).length > 1
      ? shops
          .filter((s) => s.b2b)
          .map((entry) => ({
            key: entry.shopKey,
            label: entry.shopName,
            sublabel: `${fmtInt(entry.b2b!.orders)} 单 · ${fmtInt(entry.b2b!.quantity)} 件${
              entry.b2b!.shareOfShopPayment !== null ? ` · 占该店 ${fmtPct(entry.b2b!.shareOfShopPayment)}` : ""
            }`,
            value: entry.b2b!.paymentCents,
            primaryText: fmtCnyCompact(entry.b2b!.paymentCents),
            secondaryText:
              entry.b2b!.shareOfShopPayment !== null ? fmtPct(entry.b2b!.shareOfShopPayment) : undefined,
            tone: "brand",
            onClick: () => setSelectedShopKey(entry.shopKey),
          }))
      : (aggregated?.byCategory ?? []).slice(0, 10).map((cat) => ({
          key: cat.category,
          label: cat.category,
          sublabel: `${fmtInt(cat.orders)} 单 · ${fmtInt(cat.quantity)} 件`,
          value: cat.paymentCents,
          primaryText: fmtCnyCompact(cat.paymentCents),
          secondaryText:
            aggregated && aggregated.paymentCents > 0
              ? `${((cat.paymentCents / aggregated.paymentCents) * 100).toFixed(1)}%`
              : "—",
          tone: "brand",
        }));

  const today = shanghaiIsoToday();
  const maxDate = endDate > today ? endDate : today;

  return (
    <div className="netshop-b2b nr-root" data-column="b2b">
      {/* 1. Single-Row Top Context Bar */}
      <section className="nr-context-bar" aria-label="企业购分析筛选条件">
        <div className="nr-context-title">
          <h1>企业购分析</h1>
          <span className="nr-context-badge">京东商智 · 独立子集</span>
        </div>

        <select
          className="nr-select"
          aria-label="选择企业购店铺"
          value={selectedShopKey}
          onChange={(e) => setSelectedShopKey(e.target.value)}
        >
          <option value="">全部京东授权店 ({shops.length})</option>
          {shops.map((s) => (
            <option key={s.shopKey} value={s.shopKey}>
              京东 · {s.shopName}
            </option>
          ))}
        </select>

        <div className="nr-date-wrap date-selector" ref={dateWrapRef}>
          <button
            type="button"
            className="nr-date-btn"
            aria-label="选择企业购统计日期"
            aria-expanded={dateOpen}
            disabled={!onApplyPeriod}
            onClick={() => setDateOpen((v) => !v)}
          >
            {startDate} — {endDate} ▾
          </button>
          {dateOpen && onApplyPeriod && (
            <StatisticalPeriodPicker
              minDate={`${Number(today.slice(0, 4)) - 1}-01-01`}
              maxDate={maxDate}
              startDate={startDate}
              endDate={endDate}
              periodIntent={periodKind === "rolling" || periodKind === "quarter" ? periodKind : undefined}
              onCancel={() => setDateOpen(false)}
              onApply={(s, e, intent) => {
                setDateOpen(false);
                onApplyPeriod(s, e, intent);
              }}
            />
          )}
        </div>

        <div className="nr-context-spacer">
          {selectedShopKey && onOpenShopAnalysis && (
            <button
              type="button"
              className="nr-btn"
              onClick={() => onOpenShopAnalysis("京东", selectedShopKey)}
            >
              进入该店店铺分析 →
            </button>
          )}
          <button type="button" className="nr-btn" onClick={() => setRefreshNonce((v) => v + 1)}>
            ↻ 刷新
          </button>
          <NetshopScopePopover label="平台口径" title="企业购分析 · 数据来源与口径边界">
            <div className="nr-popover-section">
              <h4>数据来源（jd_b2b）</h4>
              <div className="nr-popover-kv">
                <span>统计期间</span>
                <strong>
                  {startDate} — {endDate}
                </strong>
              </div>
              {aggregated && (
                <div className="nr-popover-kv">
                  <span>最高店日覆盖</span>
                  <strong>
                    {aggregated.coveredDays} / {aggregated.requestedDays} 天
                  </strong>
                </div>
              )}
            </div>
            <div className="nr-popover-section">
              <h4>口径红线（不含财务 / ERP）</h4>
              <ul className="nr-popover-list">
                <li>企业购出库金额、单量与件数来源于京东商智企业购明细（jd_b2b）。</li>
                <li>企业购属于全店成交的子集，仅做渗透占比与结构分析，绝不与全店成交重复累加。</li>
                <li>企业购出库人数为日报累计口径，非跨日去重企业客户数。</li>
              </ul>
            </div>
            {onOpenImport && (
              <div style={{ display: "flex", justifyContent: "flex-end" }}>
                <button type="button" className="nr-btn" onClick={onOpenImport}>
                  前往导入企业购数据 →
                </button>
              </div>
            )}
          </NetshopScopePopover>
        </div>
      </section>

      {/* Compact JD Shop Strip */}
      {shops.length > 0 && (
        <section className="nr-shop-strip-wrap" aria-label="京东企业购店铺快速切换">
          <div className="nr-shop-strip">
            <button
              type="button"
              className={`nr-shop-card${!selectedShopKey ? " active" : ""}`}
              onClick={() => setSelectedShopKey("")}
            >
              <div className="nr-shop-card-top">
                <span className="nr-platform-pill" data-platform="京东">京东</span>
                <span className="nr-shop-card-name">全部京东授权店 ({shops.length})</span>
              </div>
              <div className="nr-shop-card-bottom">
                <span className="nr-shop-card-val">
                  {fmtCnyCompact(shops.reduce((acc, s) => acc + (s.b2b?.paymentCents ?? 0), 0))}
                </span>
                <span style={{ fontSize: 11, color: "#6e7e74" }}>独立子集</span>
              </div>
            </button>
            {shops.map((entry) => (
              <button
                key={entry.shopKey}
                type="button"
                className={`nr-shop-card${selectedShopKey === entry.shopKey ? " active" : ""}`}
                onClick={() => setSelectedShopKey((cur) => (cur === entry.shopKey ? "" : entry.shopKey))}
              >
                <div className="nr-shop-card-top">
                  <span className="nr-platform-pill" data-platform="京东">京东</span>
                  <span className="nr-shop-card-name" title={entry.shopName}>{entry.shopName}</span>
                </div>
                <div className="nr-shop-card-bottom">
                  <span className="nr-shop-card-val">{fmtCnyCompact(entry.b2b?.paymentCents ?? null)}</span>
                  <span style={{ fontSize: 11, color: "#6e7e74" }}>
                    {entry.b2b?.shareOfShopPayment !== null && entry.b2b?.shareOfShopPayment !== undefined
                      ? `占比 ${fmtPct(entry.b2b.shareOfShopPayment)}`
                      : entry.b2b
                        ? `${fmtInt(entry.b2b.orders)}单`
                        : "未导入"}
                  </span>
                </div>
              </button>
            ))}
          </div>
          <div className="nr-shop-strip-note">
            <span>企业购数据属于全店成交的子集，仅用于观察 B 端渗透与商品/区域结构，不与全店成交重复相加。</span>
          </div>
        </section>
      )}

      {error ? (
        <div className="nr-alert-banner" role="alert">
          <span>企业购数据读取失败：{error}</span>
          <button type="button" className="nr-btn" onClick={() => setRefreshNonce((v) => v + 1)}>
            重试
          </button>
        </div>
      ) : loading ? (
        <DashboardGridSkeleton
          title="正在读取企业购（jd_b2b）数据"
          note="同步授权京东店铺的企业购出库金额、业务类型、区域分布与 TOP 商品…"
          kpiCount={4}
          tableRows={5}
          showChart={false}
        />
      ) : !aggregated ? (
        <div className="nr-card">
          <div className="nr-empty-box">
            <strong>当前所选店铺和周期尚未导入企业购（jd_b2b）明细</strong>
            <p style={{ marginTop: 6 }}>
              请在「数据导入」同步京东商智企业购报表后查看出库金额、全店渗透率、业务类型与区域分布。
            </p>
            {onOpenImport && (
              <button type="button" className="nr-btn nr-btn-primary" style={{ marginTop: 12 }} onClick={onOpenImport}>
                前往数据导入 →
              </button>
            )}
          </div>
        </div>
      ) : (
        <>
          {/* 2. Four Pure-Platform KPI Cards */}
          <section className="b2b-kpi-grid" aria-label="企业购核心指标">
            <article className="nr-kpi-card active">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">企业购出库金额</span>
                <span className="nr-kpi-tag">
                  {aggregated.shareOfShopPayment !== null
                    ? `占全店 ${fmtPct(aggregated.shareOfShopPayment)}`
                    : "全店子集"}
                </span>
              </div>
              <strong className="nr-kpi-value">{fmtCnyCompact(aggregated.paymentCents)}</strong>
              <div className="nr-kpi-foot">
                <span>覆盖 {aggregated.coveredDays}/{aggregated.requestedDays} 天 · jd_b2b</span>
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">企业购出库单量</span>
                <span className="nr-kpi-tag">出库口径</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(aggregated.orders)}</strong>
              <div className="nr-kpi-foot">
                <span>
                  单均 {aggregated.orders > 0 ? fmtCny(Math.round(aggregated.paymentCents / aggregated.orders)) : "—"}
                </span>
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">企业购出库件数</span>
                <span className="nr-kpi-tag">件均单价</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(aggregated.quantity)}</strong>
              <div className="nr-kpi-foot">
                <span>
                  件均 {aggregated.quantity > 0 ? fmtCny(Math.round(aggregated.paymentCents / aggregated.quantity)) : "—"}
                </span>
              </div>
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">企业购出库人数</span>
                <span className="nr-kpi-tag">日报累计</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(aggregated.customers)}</strong>
              <div className="nr-kpi-foot">
                <span>按日报表累计（非跨日去重）</span>
              </div>
            </article>
          </section>

          {/* 3. BU Share Bar + 2-Column Structural Split */}
          {buSegments.length > 1 && (
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>企业购业务类型（BU）构成</h2>
                  <p className="nr-card-sub">按出库金额汇总各 B 端业务线占比</p>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopStackedShareBar segments={buSegments} />
              </div>
            </section>
          )}

          <div className="nr-grid-2">
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>{leftTab === "bu" ? "业务类型（BU）明细" : "区域省份分布 TOP"}</h2>
                  <p className="nr-card-sub">
                    {leftTab === "bu" ? "按京东企业购业务类型拆分出库表现" : "按收货省份统计企业购出库金额与单量"}
                  </p>
                </div>
                <div className="nr-seg" role="tablist">
                  <button type="button" role="tab" aria-selected={leftTab === "bu"} onClick={() => setLeftTab("bu")}>
                    业务类型
                  </button>
                  <button type="button" role="tab" aria-selected={leftTab === "province"} onClick={() => setLeftTab("province")}>
                    区域省份
                  </button>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopHorizontalBars items={leftBars} emptyText="当前范围暂无该维度企业购分布明细。" />
              </div>
            </section>

            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>
                    {!selectedShopKey && shops.filter((s) => s.b2b).length > 1
                      ? "各京东店铺企业购分布"
                      : "企业购商品类目渗透"}
                  </h2>
                  <p className="nr-card-sub">
                    {!selectedShopKey && shops.filter((s) => s.b2b).length > 1
                      ? "点击单店聚焦查看该店企业购结构与商品"
                      : "按企业购 TOP 商品类目汇总出库金额与件数"}
                  </p>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopHorizontalBars items={rightBars} emptyText="当前范围暂无类目/店铺分布明细。" />
              </div>
            </section>
          </div>

          {/* 4. Enterprise Purchase TOP Products Table */}
          <section className="nr-card">
            <header className="nr-card-head">
              <div>
                <h2>企业购出库 TOP 商品结构</h2>
                <p className="nr-card-sub">
                  共 {filteredProducts.length} 条记录 · 展示企业购核心热销 SKU、单量、件数与件均单价
                </p>
              </div>
              <input
                type="search"
                className="nr-search-input"
                aria-label="搜索企业购商品或SKU"
                placeholder="搜索商品名称 / SKU / 类目..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
            </header>
            <div className="nr-table-wrap">
              <table className="nr-table">
                <thead>
                  <tr>
                    <th className="left">排名</th>
                    <th className="left">商品 / SKU</th>
                    <th className="left">店铺 / 类目</th>
                    <th>出库金额 & 占比</th>
                    <th>出库单量</th>
                    <th>出库件数</th>
                    <th>出库人数</th>
                    <th>件均单价</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredProducts.map((item, idx) => {
                    const share = aggregated.paymentCents > 0 ? item.paymentCents / aggregated.paymentCents : 0;
                    return (
                      <tr key={`${item.shopName}:${item.skuId}:${item.productName}`}>
                        <td className="left">
                          <span className={`nr-rank${idx < 3 ? ` top-${idx + 1}` : ""}`}>{idx + 1}</span>
                        </td>
                        <td className="left">
                          <div style={{ maxWidth: 320 }}>
                            <strong
                              style={{
                                display: "block",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                              title={item.productName}
                            >
                              {item.productName}
                            </strong>
                            <small style={{ color: "#6e7e74" }}>SKU {item.skuId}</small>
                          </div>
                        </td>
                        <td className="left">
                          <div>{item.shopName}</div>
                          <small style={{ color: "#6e7e74" }}>{item.category || "未提供类目"}</small>
                        </td>
                        <td>
                          <div className="nr-share-mini">
                            <div>
                              <strong>{fmtCny(item.paymentCents)}</strong>
                              <small style={{ display: "block", color: "#6e7e74" }}>
                                {(share * 100).toFixed(1)}%
                              </small>
                            </div>
                            <span className="nr-share-track" aria-hidden="true">
                              <span style={{ width: `${Math.min(100, Math.max(4, share * 100)).toFixed(0)}%` }} />
                            </span>
                          </div>
                        </td>
                        <td>{fmtInt(item.orders)}</td>
                        <td>{fmtInt(item.quantity)}</td>
                        <td>{fmtInt(item.customers)}</td>
                        <td>{item.quantity > 0 ? fmtCny(Math.round(item.paymentCents / item.quantity)) : "—"}</td>
                      </tr>
                    );
                  })}
                  {filteredProducts.length === 0 && (
                    <tr>
                      <td colSpan={8}>
                        <div className="nr-empty-box">没有匹配当前搜索条件的企业购商品。</div>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
