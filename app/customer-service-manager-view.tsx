"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { buildCsManagerAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "./ai-page-context-provider";
import { addIsoDays, shanghaiIsoToday } from "./module-view-shared";
import { InventoryKpiCard } from "./module-view-business-ui";
import { SearchableSelect } from "./ui/searchable-select";
import type { AppCurrentUser } from "./shell/view-contract";
import {
  CS_MANAGER_PATH, decodeCsManager, JD_BATCH3_EMPTY_NOTE,
  type CsKpi, type CsManagerResponse, type CsWaiterRow,
} from "@/lib/netshop/jd-batch3-contract";
import "./customer-service-manager.css";

type Props = { currentUser: AppCurrentUser | null };
type OrderType = "promoted" | "recommended";
type WaiterSort = "promotedAmountCents" | "receptionCount" | "satisfiedRate";
const PAGE_SIZE = 20;
/** 推荐订单存状态码：1 待支付、2 已支付；其他数字码原样标出，不猜含义，文字状态照原样显示。 */
function orderStatusText(type: "promoted" | "recommended", status: string) {
  if (!status) return "—";
  if (type !== "recommended") return status;
  if (status === "1") return "待支付";
  if (status === "2") return "已支付";
  return /^\d+$/.test(status) ? `状态码 ${status}` : status;
}

const waiterSorts: ReadonlyArray<readonly [WaiterSort, string]> = [["promotedAmountCents", "促成金额"], ["receptionCount", "接待量"], ["satisfiedRate", "满意率"]];

const fmtInt = (v: number | null | undefined) => v == null ? "—" : Math.round(v).toLocaleString("zh-CN");
const fmtMoney = (cents: number | null | undefined) => cents == null ? "—" : `¥${(cents / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const fmtPct = (v: number | null | undefined) => v == null ? "—" : `${(v * 100).toFixed(1)}%`;
const fmtSeconds = (v: number | null | undefined) => v == null ? "—" : `${v.toFixed(1)} 秒`;

/** 环比：计数与金额按相对变化；比率与时长按差值，避免在小基数上放大。 */
function Delta({ kpi, kind }: { kpi: CsKpi; kind: "ratio" | "points" | "seconds" }) {
  if (kpi.value == null || kpi.previous == null) return <small>上一期无数据</small>;
  const diff = kind === "ratio" ? (kpi.changeRatio == null ? null : kpi.changeRatio * 100) : kind === "points" ? (kpi.value - kpi.previous) * 100 : kpi.value - kpi.previous;
  if (diff == null) return <small>上一期为 0</small>;
  const unit = kind === "ratio" ? "%" : kind === "points" ? " 个百分点" : " 秒";
  const worseWhenUp = kind === "seconds";
  const good = diff === 0 ? null : (diff > 0) !== worseWhenUp;
  return <small className={good === null ? "" : good ? "cs-manager-up" : "cs-manager-down"}>环比 {diff > 0 ? "+" : ""}{diff.toFixed(1)}{unit}</small>;
}

function DailyChart({ daily }: { daily: CsManagerResponse["daily"] }) {
  const top = Math.max(1, ...daily.map(d => Math.max(d.receptionCount ?? 0, d.promotedCustomers ?? 0)));
  return <>
    <div className="cs-manager-chart" role="img" aria-label="每日接待量与促成下单人数">
      {daily.map(d => <div className="cs-manager-day" key={d.date} data-covered={d.covered} title={d.covered ? `${d.date} 接待 ${fmtInt(d.receptionCount)}，促成下单 ${fmtInt(d.promotedCustomers)} 人，促成金额 ${fmtMoney(d.promotedAmountCents)}` : `${d.date} 暂无数据`}>
        <div className="cs-manager-bars"><i style={{ height: `${((d.receptionCount ?? 0) / top) * 100}%` }} /><i className="promoted" style={{ height: `${((d.promotedCustomers ?? 0) / top) * 100}%` }} /></div>
        <small>{d.date.slice(5)}</small>
      </div>)}
    </div>
    <div className="cs-manager-legend"><span><i />接待量</span><span><i className="promoted" />促成下单人数</span><span>灰色为当天尚无采集数据</span></div>
  </>;
}

function sortWaiters(items: CsWaiterRow[], key: WaiterSort) {
  return [...items].sort((a, b) => (b[key] ?? -1) - (a[key] ?? -1) || a.waiter.localeCompare(b.waiter, "zh-CN"));
}

export default function CustomerServiceManagerView({ currentUser }: Props) {
  const defaults = useMemo(() => { const end = addIsoDays(shanghaiIsoToday(), -1); return { start: addIsoDays(end, -6), end }; }, []);
  const [shop, setShop] = useState("");
  const [startDate, setStartDate] = useState(defaults.start);
  const [endDate, setEndDate] = useState(defaults.end);
  const [orderType, setOrderType] = useState<OrderType>("promoted");
  const [orderPage, setOrderPage] = useState(1);
  const [orderInput, setOrderInput] = useState("");
  const [orderKeyword, setOrderKeyword] = useState("");
  const [waiterSort, setWaiterSort] = useState<WaiterSort>("promotedAmountCents");
  const [reload, setReload] = useState(0);
  const [state, setState] = useState<{ data: CsManagerResponse | null; error: string; loading: boolean }>({ data: null, error: "", loading: true });
  const generation = useRef(0);
  const principal = currentUser?.email ?? "";

  const query = useMemo(() => {
    const params = new URLSearchParams({ startDate, endDate, orderType, orderPage: String(orderPage), orderPageSize: String(PAGE_SIZE) });
    if (shop) params.set("shop", shop);
    if (orderKeyword) params.set("orderKeyword", orderKeyword);
    return params.toString();
  }, [shop, startDate, endDate, orderType, orderPage, orderKeyword]);

  useEffect(() => {
    if (startDate > endDate) { setState(current => ({ ...current, loading: false, error: "开始日期不能晚于结束日期" })); return; }
    const controller = new AbortController(), mine = ++generation.current;
    setState(current => ({ ...current, loading: true, error: "" }));
    void (async () => {
      try {
        const response = await fetch(`${CS_MANAGER_PATH}?${query}`, { cache: "no-store", signal: controller.signal });
        const body = await response.json().catch(() => null) as { error?: string } | null;
        if (!response.ok) throw new Error(body?.error || `客服管家读取失败（${response.status}）`);
        const data = decodeCsManager(body);
        if (generation.current === mine && !controller.signal.aborted) setState({ data, error: "", loading: false });
      } catch (reason) {
        if (generation.current === mine && !controller.signal.aborted) setState(current => ({ ...current, loading: false, error: reason instanceof Error ? reason.message : "客服管家读取失败" }));
      }
    })();
    return () => controller.abort();
  }, [query, reload, principal, startDate, endDate]);

  const refresh = useCallback(() => setReload(value => value + 1), []);
  const { data, error, loading } = state;
  const effectiveShop = currentUser?.scopeStores?.length === 1 && (data?.stores?.length ?? 0) <= 1
    ? (data?.stores?.[0] ?? "")
    : shop;
  const csAiDetails = useMemo(
    () => buildCsManagerAiPageDetails({
      startDate,
      endDate,
      effectiveShop,
      orderType,
      waiterSort,
    }),
    [effectiveShop, endDate, orderType, startDate, waiterSort],
  );
  useAiPageDetails("customer_service", csAiDetails);
  const waiters = useMemo(() => data ? sortWaiters(data.waiters.items, waiterSort) : [], [data, waiterSort]);
  const hasAny = Boolean(data && (data.coverage.coveredDays > 0 || data.orders.total > 0 || data.waiters.total > 0));
  const k = data?.kpis;
  const pv = data?.promotedVsRecommended;
  const orderPages = data ? Math.max(1, Math.ceil(data.orders.total / PAGE_SIZE)) : 1;

  return <section className="customer-service-page cs-manager" aria-busy={loading}>
    <div className="customer-service-heading"><div><span className="eyebrow">客服分析 / 客服管家</span><h2>客服接待与转化绩效</h2><p>京东店铺后台客服管家数据（接待绩效、促成订单、推荐订单），随每日商品任务采集；顾客账号不入库、不展示。</p></div></div>
    <section className="panel cs-manager-filters" aria-label="客服管家筛选">
      <label><span>店铺</span>{currentUser?.scopeStores?.length === 1 && (data?.stores?.length ?? 0) <= 1 ? (
        <span className="cs-manager-single-store" aria-label="客服管家店铺">{data?.stores?.[0] ?? "本店"}</span>
      ) : (
        <SearchableSelect ariaLabel="客服管家店铺" value={shop} options={currentUser?.staffMode ? (data?.stores ?? []).map(name => ({ value: name, label: name })) : [{ value: "", label: "全部京东店" }, ...(data?.stores ?? []).map(name => ({ value: name, label: name }))]} onChange={value => { setShop(value); setOrderPage(1); }} />
      )}</label>
      <label><span>开始日期</span><input type="date" value={startDate} max={endDate} onChange={event => { setStartDate(event.target.value); setOrderPage(1); }} /></label>
      <label><span>结束日期</span><input type="date" value={endDate} min={startDate} max={addIsoDays(shanghaiIsoToday(), -1)} onChange={event => { setEndDate(event.target.value); setOrderPage(1); }} /></label>
      <button type="button" className="secondary-button" disabled={loading} onClick={refresh}>刷新</button>
      {data && <span className="cs-manager-meta">已采集 {data.coverage.coveredDays}/{data.coverage.requestedDays} 天{data.coverage.latestDate ? ` · 最近 ${data.coverage.latestDate}` : ""}</span>}
    </section>
    {error && <section className="customer-service-feedback error" role="alert">{error}<button type="button" className="row-action" onClick={refresh}>重新读取</button></section>}
    {!data && loading && <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在读取客服管家数据…</strong></section>}
    {data && !hasAny && <section className="panel data-state" role="status"><strong>{JD_BATCH3_EMPTY_NOTE}</strong><p>所选店铺和日期内还没有客服管家数据。</p></section>}
    {data && hasAny && k && pv && <>
      <section className="inventory-kpi-grid cs-manager-kpis" aria-label="客服核心指标">
        <InventoryKpiCard label="咨询量 / 接待量" value={`${fmtInt(k.consultCount.value)} / ${fmtInt(k.receptionCount.value)}`} note="" tone="blue" icon="询" />
        <InventoryKpiCard label="平均响应时长" value={fmtSeconds(k.responseAvgSeconds.value)} note={`首次响应 ${fmtSeconds(k.firstResponseAvgSeconds.value)}（按接待量加权）`} tone="green" icon="响" />
        <InventoryKpiCard label="30 秒应答率" value={fmtPct(k.response30sRate.value)} note="按接待量加权" tone="green" icon="答" />
        <InventoryKpiCard label="满意率" value={fmtPct(k.satisfiedRate.value)} note={`评价 ${fmtInt(k.evaluationCount.value)} · 差评 ${fmtInt(k.badEvaluationCount.value)}（按评价数加权）`} tone="orange" icon="评" />
        <InventoryKpiCard label="售前下单转化率" value={fmtPct(k.preSaleConversionRate.value)} note="促成下单人数 ÷ 售前接待人数" tone="purple" icon="转" />
        <InventoryKpiCard label="促成下单金额" value={fmtMoney(k.promotedAmountCents.value)} note={`促成订单 ${fmtInt(k.promotedOrders.value)}`} tone="purple" icon="促" />
      </section>
      <p className="cs-manager-meta">环比对照 {data.period.previousStartDate} 至 {data.period.previousEndDate}：
        咨询量 <Delta kpi={k.consultCount} kind="ratio" />　接待量 <Delta kpi={k.receptionCount} kind="ratio" />　平均响应 <Delta kpi={k.responseAvgSeconds} kind="seconds" />　30秒应答率 <Delta kpi={k.response30sRate} kind="points" />　满意率 <Delta kpi={k.satisfiedRate} kind="points" />　转化率 <Delta kpi={k.preSaleConversionRate} kind="points" />　促成金额 <Delta kpi={k.promotedAmountCents} kind="ratio" /></p>

      <section className="panel"><div className="table-toolbar"><div><h2>每日接待与促成</h2><p>每个日期一组柱：接待量与促成下单人数。</p></div></div><DailyChart daily={data.daily} /></section>

      <section className="panel"><div className="table-toolbar"><div><h2>推荐订单 vs 促成订单</h2><p>两张明细表口径不同，同一订单可能同时出现。明细按订单行计，含客服管家标为「推算」的归属，所以和上方「促成下单」指标卡（京东官方接待统计）的单数、金额可能不一致。</p></div></div>
        <div className="cs-manager-pair">
          <article><strong>促成订单（明细表）</strong><dl><dt>订单数</dt><dd>{fmtInt(pv.promoted.orderCount)}（{fmtInt(pv.promoted.lineCount)} 行）</dd><dt>促成金额</dt><dd>{fmtMoney(pv.promoted.amountCents)}</dd></dl></article>
          <article><strong>推荐订单（明细表）</strong><dl><dt>订单数</dt><dd>{fmtInt(pv.recommended.orderCount)}（{fmtInt(pv.recommended.lineCount)} 行）</dd><dt>推荐金额 / 实付</dt><dd>{fmtMoney(pv.recommended.amountCents)} / {pv.recommended.paidAmountCents == null && pv.recommended.orderCount > 0 ? "—（导出明细不含实付）" : fmtMoney(pv.recommended.paidAmountCents)}</dd><dt>推荐人数 / 下单人数</dt><dd>{fmtInt(pv.recommended.customers)} / {fmtInt(pv.recommended.orderCustomers)}</dd><dt>推荐转化率</dt><dd>{fmtPct(pv.recommended.conversionRate)}</dd></dl></article>
        </div>
        <p className="cs-manager-note">两表重合订单 {fmtInt(pv.overlapOrders)} 个，仅作提示。{pv.note}</p>
      </section>

      <section className="panel table-panel"><div className="table-toolbar"><div><h2>客服绩效排行</h2><p>共 {fmtInt(data.waiters.total)} 个客服账号{data.waiters.truncated ? `，展示前 ${data.waiters.returned} 个` : ""}。推荐订单按推荐明细归属统计。</p></div>
        <div className="cs-manager-tabs" role="group" aria-label="排行排序">{waiterSorts.map(([key, label]) => <button type="button" key={key} className="secondary-button" aria-pressed={waiterSort === key} onClick={() => setWaiterSort(key)}>按{label}</button>)}</div></div>
        <div className="data-table-wrap"><table className="data-table" data-column-filter-scope="none"><thead><tr><th>#</th><th>客服账号</th><th>店铺</th><th className="cs-manager-num">咨询量</th><th className="cs-manager-num">接待量</th><th className="cs-manager-num">平均响应</th><th className="cs-manager-num">30秒应答率</th><th className="cs-manager-num">满意率</th><th className="cs-manager-num">促成下单人数</th><th className="cs-manager-num">促成订单</th><th className="cs-manager-num">促成金额</th><th className="cs-manager-num">售前转化率</th><th className="cs-manager-num">推荐订单</th><th className="cs-manager-num">推荐金额</th></tr></thead>
          <tbody>{waiters.map((row, index) => <tr key={`${row.shopName}:${row.waiter}`}><td>{index + 1}</td><td>{row.waiter}</td><td>{row.shopName}</td><td className="cs-manager-num">{fmtInt(row.consultCount)}</td><td className="cs-manager-num">{fmtInt(row.receptionCount)}</td><td className="cs-manager-num">{fmtSeconds(row.responseAvgSeconds)}</td><td className="cs-manager-num">{fmtPct(row.response30sRate)}</td><td className="cs-manager-num">{fmtPct(row.satisfiedRate)}</td><td className="cs-manager-num">{fmtInt(row.promotedCustomers)}</td><td className="cs-manager-num">{fmtInt(row.promotedOrders)}</td><td className="cs-manager-num">{fmtMoney(row.promotedAmountCents)}</td><td className="cs-manager-num">{fmtPct(row.preSaleConversionRate)}</td><td className="cs-manager-num">{fmtInt(row.recommendOrders)}</td><td className="cs-manager-num">{fmtMoney(row.recommendAmountCents)}</td></tr>)}
            {!waiters.length && <tr><td colSpan={14}><p className="cs-manager-empty">暂无客服账号数据</p></td></tr>}</tbody></table></div></section>

      <section className="panel table-panel"><div className="table-toolbar"><div><h2>订单明细</h2><p>{orderType === "promoted" ? "促成订单" : "推荐订单"}共 {fmtInt(data.orders.total)} 行，服务端分页。</p></div>
        <div className="cs-manager-tabs"><div role="group" aria-label="订单类型" className="cs-manager-tabs">{([["promoted", "促成订单"], ["recommended", "推荐订单"]] as const).map(([key, label]) => <button type="button" key={key} className="secondary-button" aria-pressed={orderType === key} onClick={() => { setOrderType(key); setOrderPage(1); }}>{label}</button>)}</div>
          <form onSubmit={event => { event.preventDefault(); setOrderKeyword(orderInput.trim()); setOrderPage(1); }}><input type="search" maxLength={80} aria-label="订单关键词" placeholder="订单号、SKU、商品或客服，Enter 确认" value={orderInput} onChange={event => setOrderInput(event.target.value)} /></form></div></div>
        <div className="data-table-wrap"><table className="data-table" data-column-filter-scope="none"><thead><tr><th>订单编号</th><th>{orderType === "promoted" ? "咨询时间" : "推荐时间"}</th><th>下单时间</th>{orderType === "recommended" && <th>支付时间</th>}<th>客服</th><th>SKU / 商品</th><th className="cs-manager-num">数量</th><th className="cs-manager-num">金额</th>{orderType === "recommended" && <th className="cs-manager-num">实付</th>}<th>状态</th><th>另一张表</th></tr></thead>
          <tbody>{data.orders.items.map(row => <tr key={`${row.orderId}:${row.skuId}:${row.waiter}:${row.contactTime}`}><td>{row.orderId}</td><td>{row.contactTime || "—"}</td><td>{row.orderTime || "—"}</td>{orderType === "recommended" && <td>{row.payTime || "—"}</td>}<td>{row.waiter || "—"}</td><td><strong>{row.skuId}</strong><small className="cell-note">{row.productName}</small></td><td className="cs-manager-num">{fmtInt(row.quantity)}</td><td className="cs-manager-num">{fmtMoney(row.amountCents)}</td>{orderType === "recommended" && <td className="cs-manager-num">{fmtMoney(row.paidAmountCents)}</td>}<td>{orderStatusText(data.orders.type, row.status)}</td><td>{row.alsoInOther ? <span className="status status-warning">{orderType === "promoted" ? "也在推荐订单" : "也在促成订单"}</span> : "—"}</td></tr>)}
            {!data.orders.items.length && <tr><td colSpan={orderType === "recommended" ? 11 : 9}><p className="cs-manager-empty">{data.orders.total === 0 ? JD_BATCH3_EMPTY_NOTE : "本页没有订单"}</p></td></tr>}</tbody></table></div>
        <div className="cs-manager-pager"><button type="button" className="secondary-button" disabled={orderPage <= 1 || loading} onClick={() => setOrderPage(page => Math.max(1, page - 1))}>上一页</button><span>第 {orderPage} / {orderPages} 页</span><button type="button" className="secondary-button" disabled={orderPage >= orderPages || loading} onClick={() => setOrderPage(page => page + 1)}>下一页</button></div></section>
    </>}
  </section>;
}
