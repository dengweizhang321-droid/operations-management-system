"use client";

import { useEffect, useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { requestJson } from "@/lib/http/api-client";
import { validSalesDetail, type CategoryDetail, type DetailTarget, type SalesDrilldown, type SalesDetailPoint, type ShopDetail } from "@/lib/sales/detail-response";
import Dialog from "./ui/dialog";
import { AnimatedBarTrendChart } from "./ui/charts/AnimatedBarTrendChart";
import "./sales-detail-drawer.css";

const money = (n: number) => new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(n / 100);
const rate = (n: number | null) => n === null ? "不可比" : `${n > 0 ? "+" : ""}${(n * 100).toFixed(1)}%`;
const share = (n: number | null) => n === null ? "—" : `${(n * 100).toFixed(1)}%`;
const tone = (n: number | null) => n === null || n === 0 ? "" : n > 0 ? "sales-detail-up" : "sales-detail-down";
const shortDate = (value: string) => value.slice(5).replace("-", "/");

export function detailRowProps(open: () => void) {
  return { tabIndex: 0, "aria-haspopup": "dialog" as const, className: "sales-detail-row",
    onClick: (event: MouseEvent<HTMLTableRowElement>) => { event.currentTarget.focus(); open(); },
    onKeyDown: (event: KeyboardEvent<HTMLTableRowElement>) => {
      if (event.target !== event.currentTarget) return;
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    } };
}

export function SalesSparkline({ points, label = "本期每日净销售走势" }: { points?: SalesDetailPoint[] | null; label?: string }) {
  if (!points?.length) return <span title="走势未返回">—</span>;
  const values = points.map(p => p.netSalesCents), min = Math.min(...values), max = Math.max(...values), span = max-min || 1;
  return <svg className="sales-detail-spark" width="96" height="26" viewBox="0 0 96 26" role="img" aria-label={label}>
    <title>{label} · {points[0].date} 至 {points.at(-1)?.date}</title>
    <polyline points={values.map((v, i) => `${2+i/Math.max(1, values.length-1)*92},${23-(v-min)/span*20}`).join(" ")}
      fill="none" stroke={values.at(-1)! >= values[0] ? "var(--color-brand)" : "var(--color-danger, #c83e4d)"} strokeWidth="1.5" strokeLinejoin="round" />
  </svg>;
}

function DetailTrend({ data }: { data: SalesDrilldown }) {
  const [granularity, setGranularity] = useState<"day" | "week">("day");
  const step = granularity === "day" ? 1 : 7;
  const items = [];
  for (let i = 0; i < data.daily.length; i += step) {
    const current = data.daily.slice(i, i+step), previous = data.previousDaily.slice(i, i+current.length);
    const comparable = previous.length === current.length;
    const value = current.reduce((sum, p) => sum+p.netSalesCents, 0);
    const old = comparable ? previous.reduce((sum, p) => sum+p.netSalesCents, 0) : null;
    const dates = current.length === 1 ? current[0].date : `${current[0].date} — ${current.at(-1)?.date}`;
    items.push({ key: current[0].date, label: current[0].date.slice(5), value, tooltipTitle: dates,
      tooltipValue: `${money(value)} 元`, comparisonValue: old, comparisonTooltipValue: old === null ? "无对应日期" : `${money(old)} 元`,
      tooltipNote: previous.length ? `上期同位 ${previous[0].date} — ${previous.at(-1)?.date}` : "上期无对应日期" });
  }
  const previous = data.comparisonPeriods.previous;
  return <section className="sales-detail-trend">
    <div className="sales-detail-chart-heading">
      <div className="sales-detail-legend"><span><i className="bar" />净销售额</span><span><i className="line" />上期同位（{shortDate(previous.startDate)}—{shortDate(previous.endDate)}）</span></div>
      <div className="segmented" role="group" aria-label="详情趋势粒度">{(["day", "week"] as const).map(g => <button key={g} type="button" className={g === granularity ? "active" : ""} aria-pressed={g === granularity} onClick={() => setGranularity(g)}>{g === "day" ? "日" : "周"}</button>)}</div>
    </div>
    <AnimatedBarTrendChart items={items} ariaLabel="本期净销售与上期同位对比" seriesLabel="本期净销售" comparisonLabel="上期同位" height={220} formatAxisValue={money} />
  </section>;
}

export default function SalesDetailDrawer({ target, query, identity, onClose }: {
  target: DetailTarget; query: string; identity: unknown; onClose: () => void;
}) {
  const closeRef = useRef<HTMLButtonElement>(null), generation = useRef(0);
  const [result, setResult] = useState<{ key: string; value: ShopDetail | CategoryDetail } | null>(null);
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);
  const [pending, setPending] = useState<string | null>(null), [retry, setRetry] = useState(0);
  const targetKey = JSON.stringify(target);
  const params = new URLSearchParams(query);
  if (target.kind === "shop") { params.set("targetPlatform", target.platform); params.set("targetShop", target.shop); }
  else params.set("category", target.category);
  const start = params.get("startDate") ?? "", end = params.get("endDate") ?? "";
  const url = `/api/sales/${target.kind === "shop" ? "shop-detail" : "category-analysis/detail"}?${params}`;
  const requestKey = JSON.stringify([identity, url]);
  useEffect(() => {
    const controller = new AbortController(), attempt = ++generation.current;
    const requestedTarget = JSON.parse(targetKey) as DetailTarget;
    setPending(requestKey); setFailure(null);
    const timeout = window.setTimeout(() => {
      if (controller.signal.aborted || attempt !== generation.current) return;
      setFailure({ key: requestKey, message: "详情读取超时，请重试。" }); setPending(null); controller.abort();
    }, 30_000);
    void requestJson<unknown>(url, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted || attempt !== generation.current) return;
      if (!validSalesDetail(value, requestedTarget, start, end)) throw new Error("详情响应不完整，请重试。");
      setResult({ key: requestKey, value: value as ShopDetail | CategoryDetail });
    }).catch(reason => {
      if (!controller.signal.aborted && attempt === generation.current) setFailure({ key: requestKey, message: reason instanceof Error ? reason.message : "详情读取失败" });
    }).finally(() => {
      window.clearTimeout(timeout);
      if (!controller.signal.aborted && attempt === generation.current) setPending(null);
    });
    return () => { controller.abort(); window.clearTimeout(timeout); };
  }, [url, requestKey, targetKey, start, end, retry]);
  const value = result?.key === requestKey ? result.value : null;
  const error = failure?.key === requestKey ? failure.message : "";
  const loading = pending === requestKey || (!value && !error);
  const shop = target.kind === "shop" ? value as ShopDetail | null : null;
  const category = target.kind === "category" ? value as CategoryDetail | null : null;
  const detail = shop ?? category?.detail;
  const title = target.kind === "shop" ? `店铺详情 · ${target.platform} · ${target.shop}` : `品类详情 · ${target.category}`;
  const subtitle = target.kind === "shop" ? `${target.platform} · ${start} 至 ${end} · ERP日销售口径` : `${start} 至 ${end} · 吉客云货品分类 · ERP日销售口径`;
  const pagination = shop?.pagination ?? category?.pagination;
  const kpi = (label: string, main: string, sub: string, delta?: number | null) => <div><span>{label}</span><strong>{main}</strong>
    {delta !== undefined && <em className={tone(delta)}>{rate(delta)}</em>} <small>{sub}</small></div>;
  return <Dialog open onClose={onClose} dialogId="sales-detail-drawer" ariaLabel={title} initialFocusRef={closeRef} className={`sales-detail-drawer${target.kind === "category" ? " sales-detail-drawer-wide" : ""}`}>
    <header>
      <button ref={closeRef} className="sales-detail-close" type="button" onClick={onClose} aria-label="关闭详情">×</button>
      <div><h2>{title}</h2><p>{subtitle}</p></div>
      <button className="row-action sales-detail-refresh" type="button" disabled={loading} onClick={() => setRetry(n => n+1)}>{loading ? "读取中…" : "刷新详情"}</button>
    </header>
    <div className="sales-detail-body" aria-busy={loading}>
      {error && <div className="sales-detail-error" role="alert"><strong>{value ? "详情刷新失败，仍显示上次成功结果。" : "详情加载失败"}</strong><p>{error}</p><button className="row-action" type="button" onClick={() => setRetry(n => n+1)}>重试详情</button></div>}
      {loading && !value && <div className="sales-detail-state" role="status"><span className="state-spinner" />正在汇总详情…</div>}
      {detail && <>
        <section className="sales-detail-kpis">
          {kpi("净销售额", money(detail.current.netSalesCents), `上期 ${money(detail.previous.netSalesCents)}`, detail.mom)}
          {kpi("同比", rate(detail.yoy), `去年同期 ${money(detail.yearAgo.netSalesCents)}`)}
          {shop ? <>
            {!value?.costHidden && kpi("大毛利率", share(detail.current.grossMarginRate), `上期 ${share(detail.previous.grossMarginRate)}`)}
            {kpi("订单数", detail.current.orderCount.toLocaleString("zh-CN"), `客单价 ${money(detail.current.averageOrderValueCents)}`)}
          </> : <>
            {kpi("平台", `${category?.totals.platformCount ?? 0} 个`, "有销售的平台")}
            {kpi("店铺", `${category?.totals.shopCount ?? 0} 个`, "有销售的店铺")}
          </>}
        </section>
        <p className="sales-detail-share">占当前筛选范围净销售 {share(detail.shareRate)} · 退款已按负值计入{shop ? " · 店铺按“平台 + 店铺”区分" : ""}</p>
        <DetailTrend data={detail} />
        {shop && <section><h3>展开到类目 · 同一时间窗 · 按净销售额</h3>
          <div className="data-table-wrap"><table className="data-table" data-column-filter-scope={shop.pagination.truncated ? "none" : "full"}><thead><tr><th>类目</th><th className="num">净销售额</th><th className="num">占本店</th><th className="num">环比</th><th className="num">同比</th></tr></thead>
            <tbody>{shop.categories.map(row => <tr key={row.category}><td>{row.category}</td><td className="num">{money(row.netSalesCents)}</td><td className="num">{share(row.shareRate)}</td><td className={`num ${tone(row.mom)}`}>{rate(row.mom)}</td><td className={`num ${tone(row.yoy)}`}>{rate(row.yoy)}</td></tr>)}</tbody></table></div>
          {!shop.categories.length && <p>当前范围没有类目记录。</p>}</section>}
        {category && <section><h3>平台店铺分布 · 同一时间窗 · 按净销售额</h3>{category.platforms.map(platform => <section className="sales-detail-platform" key={platform.platform}>
          <div className="sales-detail-platform-heading"><strong>{platform.platform} · {platform.shopCount} 个店铺</strong><span>{money(platform.netSalesCents)} 元 · 贡献 {share(platform.shareRate)}{!category.costHidden ? ` · 大毛利率 ${share(platform.grossMarginRate)}` : ""}</span></div>
          <div className="data-table-wrap"><table className="data-table" data-column-filter-scope={category.pagination.truncated ? "none" : "full"}><thead><tr><th>店铺</th><th className="num">净销售额</th><th className="num">贡献率</th><th className="num">净销量</th><th className="num">退款金额</th><th className="num">退货率</th>{!category.costHidden && <><th className="num">毛利额</th><th className="num">毛利率</th></>}<th>走势</th></tr></thead>
            <tbody>{platform.shops.map(row => <tr key={row.shop}><td>{row.shop}</td><td className="num">{money(row.netSalesCents)}</td><td className="num">{share(row.shareRate)}</td><td className="num">{row.netQuantity.toLocaleString("zh-CN")}</td><td className="num">{money(row.refundAmountCents)}</td><td className="num">{share(row.refundRate)}</td>{!category.costHidden && <><td className="num">{money(row.grossProfitCents ?? 0)}</td><td className="num">{share(row.grossMarginRate)}</td></>}<td><SalesSparkline points={row.daily} /></td></tr>)}</tbody></table></div>
        </section>)}{!category.platforms.length && <p>当前范围没有平台或店铺记录。</p>}</section>}
      </>}
    </div>
    <footer>净销售额含负值退款，单位元；店铺按“平台 + 店铺”隔离；客单价为件均价（剔除配件净销售额 / 净数量）。{pagination?.truncated && `明细仅展示前 ${pagination.limit} 项，共 ${pagination.total} 项。`}{category?.shopTrendMeta.truncated && `走势仅返回前 ${category.shopTrendMeta.returned} 家店铺，其余显示 —。`}</footer>
  </Dialog>;
}
