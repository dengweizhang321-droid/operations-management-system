"use client";

import { Fragment, useEffect, useRef, useState, type FormEvent } from "react";
import { requestJson, type RequestJsonInit } from "@/lib/http/api-client";
import { jdInventoryHealthLabels, jdInventoryHealthStates, type JdInventoryHealthFilter } from "@/lib/inventory/jd-logistics-contract";
import {
  JD_SELF_OPERATED_PATH, JD_SELF_OPERATED_REPORT_URL, jdSelfOperatedMatrixMetrics, jdSelfOperatedQuantityLabels, jdSelfOperatedSorts,
  type JdSelfOperatedBatch, type JdSelfOperatedItem, type JdSelfOperatedMatrixMetric, type JdSelfOperatedMetrics, type JdSelfOperatedNetwork,
  type JdSelfOperatedMonitor, type JdSelfOperatedSort, type JdSelfOperatedTrend, type JdSelfOperatedView as ViewMode,
  type JdSelfOperatedPurchaseOrdersResponse, type JdSelfOperatedReconciliationResponse,
} from "@/lib/inventory/jd-self-operated-contract";
import { InventoryKpiCard } from "./module-view-business-ui";
import { addIsoDays, shanghaiIsoToday, type CurrentUser } from "./module-view-shared";
import { AnimatedBarTrendChart } from "./ui/charts/AnimatedBarTrendChart";
import Dialog from "./ui/dialog";
import { HintBadge } from "./ui/hover-tip";
import { SearchableSelect } from "./ui/searchable-select";
import "./jd-logistics.css";
import "./jd-self-operated.css";

type Filters = { departmentId: string; shopName: string; warehouseName: string; category: string; networkType: string; q: string; healthState: JdInventoryHealthFilter; view: ViewMode; sort: JdSelfOperatedSort; page: number };
const initialFilters: Filters = { departmentId: "", shopName: "", warehouseName: "", category: "", networkType: "", q: "", healthState: "all", view: "matrix", sort: "risk", page: 1 };
const PAGE_SIZE = 50;
const views: ReadonlyArray<readonly [ViewMode, string]> = [["matrix", "分仓总表"], ["warehouse", "按仓"], ["product", "按商品"]];
const matrixKeys = Object.keys(jdSelfOperatedMatrixMetrics) as JdSelfOperatedMatrixMetric[];
const networkLabel = (value: string) => value.replace(/^自营/, "") || "未标明类型";

const count = (value: number | null | undefined) => value == null ? "—" : value.toLocaleString("zh-CN", { maximumFractionDigits: 1 });
const money = (cents: number | null | undefined, signed = false) => {
  if (cents == null) return "—";
  const prefix = signed && cents > 0 ? "+" : cents < 0 ? "-" : "";
  return `${prefix}¥${(Math.abs(cents) / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};
const days = (value: number | null | undefined) => value == null ? "—" : `${count(value)} 天`;
const rate = (value: number | null) => value == null ? "—" : `${value > 0 ? "+" : ""}${(value * 100).toFixed(1)}%`;
const trendClass = (value: number | null) => value == null || value === 0 ? "" : value > 0 ? "jd-selfop-up" : "jd-selfop-down";
const timeFormat = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const moment = (value: string) => Number.isFinite(Date.parse(value)) ? timeFormat.format(new Date(value)) : "—";
/** datetime-local 固定按北京时间填写，与电脑时区无关。 */
const shanghaiInput = (time: number) => new Date(time + 8 * 3_600_000).toISOString().slice(0, 16);

async function selfOperatedJson<T>(query: URLSearchParams | null, init?: RequestJsonInit): Promise<T> {
  const envelope = await requestJson<{ success: boolean; data: T }>(query ? `${JD_SELF_OPERATED_PATH}?${query}` : JD_SELF_OPERATED_PATH, { ...init, cache: "no-store" });
  if (envelope?.success !== true || !envelope.data || typeof envelope.data !== "object") throw new Error("京东自营入仓响应格式不完整");
  return envelope.data;
}
const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;

function Health({ metrics }: { metrics: JdSelfOperatedMetrics }) {
  const state = metrics.inventoryHealthState;
  const tone = state === "stockout" ? "status-danger" : state === "healthy" || state === "in_transit_cover" ? "status-success" : "status-warning";
  return <span className={`status ${tone}`}>{jdInventoryHealthLabels[state]}</span>;
}

function TrendPanel({ departmentId, goodsCode, shopName, networkType, warehouseName, refresh, compact = false }: { departmentId: string; goodsCode?: string; shopName?: string; networkType?: string; warehouseName?: string; refresh: number; compact?: boolean }) {
  const [trend, setTrend] = useState<JdSelfOperatedTrend | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController(), query = new URLSearchParams({ operation: "trend", departmentId });
    if (goodsCode) query.set("goodsCode", goodsCode);
    if (shopName) query.set("shopName", shopName);
    if (networkType) query.set("networkType", networkType);
    if (warehouseName) query.set("warehouseName", warehouseName);
    selfOperatedJson<JdSelfOperatedTrend>(query, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) { setTrend(value); setError(""); } })
      .catch(reason => { if (!controller.signal.aborted) setError(message(reason, "趋势读取失败")); });
    return () => controller.abort();
  }, [departmentId, goodsCode, shopName, networkType, warehouseName, refresh]);
  if (error) return <p className="jd-selfop-note" role="alert">{error}</p>;
  if (!trend) return <p className="jd-selfop-note" role="status">正在读取趋势…</p>;
  const truncated = Boolean((trend as { truncated?: boolean } | null)?.truncated);
  const truncatedNotice = truncated ? (
    <div className="inventory-feedback inventory-feedback-warning" role="status">
      <div>
        <strong>趋势数据已截断</strong>
        <p>数据量超过单次趋势汇总上限，当前仅展示部分完整日期，请缩小店铺或仓库筛选范围。</p>
      </div>
    </div>
  ) : null;
  if (trend.points.length < 2) return <>{truncatedNotice}<p className="jd-selfop-note">每天导入一次报表后形成趋势，目前有 {trend.points.length} 天数据。</p></>;
  const chart = (key: "outbound1dQuantity" | "availableQuantity", label: string) => {
    const known = trend.points.filter(point => point[key] != null), step = Math.max(1, Math.ceil(known.length / 8)), lastTick = Math.floor((known.length - 1) / step) * step;
    // 末日标签总会显示；与它相邻的刻度标签留空，避免重叠。
    const items = known.flatMap((point, index) => point[key] == null ? [] : [{ key: point.date, label: index === lastTick && index !== known.length - 1 ? "" : point.date.slice(5), value: point[key], tooltipTitle: point.date, tooltipValue: `${count(point[key])} 件` }]);
    return <figure><figcaption>{label}</figcaption>{items.length ? <AnimatedBarTrendChart items={items} ariaLabel={`${label}，${trend.points[0].date} 至 ${trend.points.at(-1)!.date}`} seriesLabel={label} height={compact ? 130 : 170} formatAxisValue={value => count(Math.round(value))} /> : <p className="jd-selfop-note">报表未提供该指标</p>}</figure>;
  };
  return <>{truncatedNotice}<div className="jd-selfop-trends">{chart("outbound1dQuantity", "每日出库（件）")}{chart("availableQuantity", "可用库存（件）")}</div></>;
}

/** 商品为行、仓为列，按仓网类型分表；合计行取完整筛选范围，不是当前页。 */
function WarehouseMatrix({ network, items, metrics, onWarehouse }: { network: JdSelfOperatedNetwork; items: JdSelfOperatedItem[]; metrics: JdSelfOperatedMatrixMetric[]; onWarehouse: (networkType: string, warehouseName: string) => void }) {
  const cells = (metric: JdSelfOperatedMatrixMetric, rows: Map<string, JdSelfOperatedMetrics>, total: JdSelfOperatedMetrics, flag = false) => <Fragment key={metric}>
    {network.warehouses.map((warehouse, index) => {
      const row = rows.get(warehouse.warehouseName), value = row ? row[metric] : metric === "availableDays" ? null : 0;
      const alert = flag && metric === "availableQuantity" && row?.hasStockout;
      return <td key={warehouse.key} className={`${index ? "" : "jd-selfop-block"}${alert ? " jd-selfop-alert" : ""}${value ? "" : " jd-selfop-zero"}`} title={alert ? `${warehouse.warehouseName}缺货：近30日出库 ${count(row?.outbound30dQuantity)} 件` : undefined}>{count(value)}</td>;
    })}<td className="jd-selfop-total">{count(total[metric])}</td></Fragment>;
  return <section className="jd-selfop-network"><header><h3>{networkLabel(network.networkType)}</h3><span>{network.warehouses.length} 个仓 · {items.length} 个商品</span></header>
    <div className="data-table-wrap"><table className="data-table jd-logistics-table jd-selfop-matrix" data-column-filter-scope="none"><thead>
      <tr><th rowSpan={2}>商品</th>{metrics.map(metric => <th key={metric} className="jd-selfop-block" colSpan={network.warehouses.length + 1}>{jdSelfOperatedMatrixMetrics[metric]}</th>)}</tr>
      <tr>{metrics.map(metric => <Fragment key={metric}>{network.warehouses.map((warehouse, index) => <th key={warehouse.key} className={index ? "" : "jd-selfop-block"}><button type="button" title={`查看${warehouse.warehouseName}仓的完整监控`} onClick={() => onWarehouse(network.networkType, warehouse.warehouseName)}>{warehouse.warehouseName}</button></th>)}<th className="jd-selfop-total">合计</th></Fragment>)}</tr>
    </thead><tbody>
      <tr className="jd-selfop-sum"><td>全部商品合计</td>{metrics.map(metric => cells(metric, new Map(network.warehouses.map(row => [row.warehouseName, row])), network.totals))}</tr>
      {items.map(item => { const rows = new Map((item.warehouses ?? []).map(row => [row.warehouseName, row])); return <tr key={item.key}><td><strong title={item.goodsName}>{item.goodsName || item.goodsCode}</strong><small className="cell-note">{item.goodsCode}{item.sellOutOnly ? " · 售完即止" : ""}{item.listingStatus === "下柜" ? " · 已下柜" : ""}</small></td>{metrics.map(metric => cells(metric, rows, item, true))}</tr>; })}
    </tbody></table></div></section>;
}

function ProductDetail({ item, departmentId, refresh }: { item: JdSelfOperatedItem; departmentId: string; refresh: number }) {
  return <div className="jd-cwarehouse-expanded jd-selfop-detail">
    <TrendPanel departmentId={departmentId} goodsCode={item.goodsCode} shopName={item.shopName} refresh={refresh} compact />
    <div className="data-table-wrap"><table className="data-table"><thead><tr>
      <th>仓</th><th>状态</th><th>现货</th><th>可用</th><th>采购未到货</th><th>内配在途</th><th>昨日出库</th><th>近7日</th><th>环比前7日</th><th>近30日</th><th>30日有货</th><th>30天周转</th><th>补货后库存</th><th>建议补货</th>
    </tr></thead><tbody>{item.warehouses?.map(row => <tr key={row.warehouseName}>
      <td>{row.warehouseName}{row.regionName && row.regionName !== row.warehouseName && <small className="cell-note">{row.regionName}</small>}</td><td><Health metrics={row} /></td>
      <td>{count(row.spotQuantity)}</td><td><strong>{count(row.availableQuantity)}</strong></td><td>{count(row.purchaseInTransitQuantity)}</td><td>{count(row.transferInTransitQuantity)}</td>
      <td>{count(row.outbound1dQuantity)}</td><td>{count(row.outbound7dQuantity)}</td><td className={trendClass(row.change7dRate)}>{rate(row.change7dRate)}</td><td>{count(row.outbound30dQuantity)}</td>
      <td>{days(row.inStockDays30)}</td><td>{days(row.availableDays)}</td><td>{count(row.postReplenishmentQuantity)}</td><td><strong>{count(row.suggestedReplenishmentQuantity)}</strong></td>
    </tr>)}</tbody></table></div>
  </div>;
}

function ImportDialog({ open, canImport, departmentId, onClose, onImported }: { open: boolean; canImport: boolean; departmentId: string; onClose: () => void; onImported: (departmentId: string) => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [collectedAt, setCollectedAt] = useState("");
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error: boolean } | null>(null);
  const [records, setRecords] = useState<JdSelfOperatedBatch[] | null>(null);
  const [version, setVersion] = useState(0);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController(), query = new URLSearchParams({ operation: "batches", pageSize: "10" });
    if (departmentId) query.set("departmentId", departmentId);
    selfOperatedJson<{ items: JdSelfOperatedBatch[] }>(query, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setRecords(value.items); })
      .catch(reason => { if (!controller.signal.aborted) setFeedback({ text: message(reason, "导入记录读取失败"), error: true }); });
    return () => controller.abort();
  }, [open, departmentId, version]);
  const choose = (next: File | null) => { setFile(next); setFeedback(null); setCollectedAt(next ? shanghaiInput(next.lastModified) : ""); };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!file || !collectedAt || busy || !canImport) return;
    setBusy(true); setFeedback(null);
    try {
      const form = new FormData(); form.append("file", file); form.append("collectedAt", `${collectedAt}:00+08:00`);
      const result = await selfOperatedJson<JdSelfOperatedBatch>(null, { method: "POST", body: form });
      const missing = result.missingColumns.length ? `；报表没有这些列，页面显示为 —：${result.missingColumns.join("、")}` : "";
      const mismatch = result.nationalMismatches.length ? `。与报表“全国”行不一致，请核对：${result.nationalMismatches.join("；")}` : "";
      setFeedback({ error: Boolean(mismatch), text: result.status === "duplicate" ? `${result.businessDate} 的相同内容已导入过，未重复写入。` : `已导入 ${result.businessDate}：${count(result.productCount)} 个商品、${count(result.warehouseCount)} 个仓，共 ${count(result.rowCount)} 条明细（未计入汇总行 ${count(result.summaryRowCount)} 条、无库存无出库行 ${count(result.emptyRowCount)} 条）${missing}${mismatch}。` });
      setFile(null); setCollectedAt(""); setVersion(value => value + 1); onImported(result.departmentId);
    } catch (reason) { setFeedback({ text: message(reason, "导入失败，请查看导入记录后再试"), error: true }); }
    finally { setBusy(false); }
  };
  return <Dialog open={open} dialogId="jd-self-operated-import" ariaLabel="导入商智自营库存报表" className="panel jd-logistics-dialog jd-selfop-dialog" onClose={() => { if (!busy) onClose(); }}>
    <form onSubmit={submit}><header><h2>导入商智自营库存报表</h2><button type="button" className="row-action" disabled={busy} onClick={onClose}>关闭</button></header>
      <ol><li>打开<a href={JD_SELF_OPERATED_REPORT_URL} target="_blank" rel="noreferrer">商智 · 供应链库存商品明细日报表</a>，品牌、类目和上下柜状态保持“全部”。</li><li>“中小件数据粒度”可选配送中心或 RDC 汇总，建议每天保持同一种。</li><li>“下载数据”选<strong>全部纵版</strong>，生成后下载原始 XLSX。</li></ol>
      {!canImport && <p role="note">仅管理员可导入，当前账号可查看监控和导入记录。</p>}
      <div className="jd-logistics-fields"><label><span>原始 Excel</span><input type="file" accept=".xlsx" disabled={busy || !canImport} key={version} onChange={event => choose(event.target.files?.[0] ?? null)} /></label>
        <label><span>下载时间（北京时间）</span><input type="datetime-local" required value={collectedAt} disabled={busy || !canImport || !file} onChange={event => setCollectedAt(event.target.value)} /></label></div>
      {feedback && <p role={feedback.error ? "alert" : "status"} className={feedback.error ? "jd-logistics-error" : ""}>{feedback.text}</p>}
      <footer><small>同一天重复导入会替换当天数据，其他日期不受影响。</small><button type="submit" className="primary-button" disabled={busy || !canImport || !file || !collectedAt}>{busy ? "导入中…" : "校验并导入"}</button></footer>
    </form>
    <h3>最近导入</h3>
    {records?.length ? <div className="data-table-wrap"><table className="data-table"><thead><tr><th>数据日</th><th>下载时间</th><th>文件</th><th>明细</th><th>结果</th></tr></thead><tbody>{records.map(row => <tr key={row.batchId}><td>{row.businessDate}</td><td>{moment(row.collectedAt)}</td><td>{row.fileName}</td><td>{count(row.rowCount)}</td><td>{row.status === "duplicate" ? "内容重复" : "已导入"}</td></tr>)}</tbody></table></div> : <p>{records ? "还没有导入记录。" : "正在读取…"}</p>}
  </Dialog>;
}

type SelfOperatedSection = "inventory" | "purchase_orders" | "reconciliation";

function PurchaseOrdersPanel({ departmentId, refresh }: { departmentId: string; refresh: number }) {
  const [orderStatus, setOrderStatus] = useState("");
  const [dcName, setDcName] = useState("");
  const [diffOnly, setDiffOnly] = useState(false);
  const [q, setQ] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [page, setPage] = useState(1);
  const [data, setData] = useState<JdSelfOperatedPurchaseOrdersResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ operation: "purchase_orders", page: String(page), pageSize: "25" });
    if (departmentId) query.set("departmentId", departmentId);
    if (orderStatus) query.set("orderStatus", orderStatus);
    if (dcName) query.set("dcName", dcName);
    if (diffOnly) query.set("diffOnly", "1");
    if (q) query.set("q", q);
    setLoading(true);
    setError("");
    selfOperatedJson<JdSelfOperatedPurchaseOrdersResponse>(query, { signal: controller.signal })
      .then((res) => { if (!controller.signal.aborted) setData(res); })
      .catch((err) => { if (!controller.signal.aborted) setError(message(err, "自营采购订单明细读取失败")); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [departmentId, orderStatus, dcName, diffOnly, q, page, refresh]);

  const choices = (values: string[], all: string) => [{ value: "", label: all }, ...values.map((v) => ({ value: v, label: v }))];
  if (error) return <section className="inventory-feedback inventory-feedback-error" role="alert"><div><strong>读取失败</strong><p>{error}</p></div></section>;
  if (!data && loading) return <section className="panel data-state" role="status">正在读取自营采购订单明细…</section>;
  if (data && !data.hasData) {
    return <section className="panel data-state"><strong>还没有自营采购订单明细数据</strong><p>自动化中心「京东自营」任务每日采集 VC《采购订单明细导出（非图书）》后将自动展示。</p></section>;
  }
  if (!data) return null;
  const s = data.summary;
  return <>
    <section className="panel jd-logistics-filters jd-selfop-filters" aria-label="采购订单筛选">
      <label><span>订单状态</span><SearchableSelect ariaLabel="订单状态" value={orderStatus} options={choices(data.options.statuses, "全部状态")} onChange={(v) => { setOrderStatus(v); setPage(1); }} /></label>
      <label><span>配送中心</span><SearchableSelect ariaLabel="配送中心" value={dcName} options={choices(data.options.dcs, "全部配送中心")} onChange={(v) => { setDcName(v); setPage(1); }} /></label>
      <label style={{ flexDirection: "row", alignItems: "center", gap: 6, paddingTop: 18 }}>
        <input type="checkbox" checked={diffOnly} onChange={(e) => { setDiffOnly(e.target.checked); setPage(1); }} />
        <span>仅看实收差异（实收 &lt; 采购）</span>
      </label>
      <form onSubmit={(e) => { e.preventDefault(); setQ(searchInput.trim()); setPage(1); }}>
        <label><span>单号/SKU/商品搜索，Enter 确认</span><input type="search" maxLength={100} placeholder="采购单号、商品编号、名称或货号" value={searchInput} onChange={(e) => setSearchInput(e.target.value)} /></label>
      </form>
    </section>
    <section className="inventory-kpi-grid jd-selfop-kpis" aria-busy={loading}>
      <InventoryKpiCard label="采购单数" value={count(s.poCount)} note={`共 ${count(s.lineCount)} 条商品明细行（按单×SKU）`} tone="blue" icon="单" />
      <InventoryKpiCard label="采购数量 / 实收数量" value={`${count(s.totalPurchaseQty)} / ${count(s.totalReceivedQty)}`} note={`未到货/差额 ${count(s.pendingQty)} 件 · ${count(s.diffLineCount)} 行有差异`} tone={s.diffLineCount > 0 ? "orange" : "green"} icon="量" />
      <InventoryKpiCard label="采购金额" value={money(s.totalPurchaseAmountCents)} note={data.snapshot ? `窗口 ${data.snapshot.rangeStart} 至 ${data.snapshot.rangeEnd}` : ""} tone="purple" icon="采" />
      <InventoryKpiCard label="实收金额" value={money(s.totalReceivedAmountCents)} note={`与采购差额 ${money(s.totalPurchaseAmountCents - s.totalReceivedAmountCents)}`} tone="green" icon="收" />
    </section>
    <section className="panel table-panel" aria-busy={loading}>
      <div className="table-toolbar">
        <span className="jd-selfop-note">{data.notes.join(" ")}</span>
      </div>
      <div className="data-table-wrap">
        <table className="data-table jd-logistics-table" data-column-filter-scope="none">
          <thead>
            <tr>
              <th>采购单号</th>
              <th>商品（SKU / 名称）</th>
              <th>状态</th>
              <th>配送中心 / 仓库</th>
              <th>订购时间</th>
              <th>入库时间</th>
              <th>采购数</th>
              <th>实收数</th>
              <th>差异</th>
              <th>采购金额</th>
              <th>实收金额</th>
              <th>采购员</th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((row) => (
              <tr key={`${row.poId}:${row.skuId}`}>
                <td><strong>{row.poId}</strong>{row.channelName ? <small className="cell-note">{row.channelName}</small> : null}</td>
                <td>
                  <strong title={row.skuName}>{row.skuName || row.skuId}</strong>
                  <small className="cell-note">{row.skuId}{row.vendorSkuId ? ` · ${row.vendorSkuId}` : ""}{row.model ? ` · ${row.model}` : ""}</small>
                </td>
                <td>{row.orderStatus || "—"}</td>
                <td>{row.dcName || "—"}{row.storeName ? <small className="cell-note">{row.storeName}</small> : null}</td>
                <td>{row.orderTime || "—"}</td>
                <td>{row.inStoreTime || "—"}</td>
                <td>{count(row.purchaseQty)}</td>
                <td><strong>{count(row.receivedQty)}</strong></td>
                <td className={row.diffQty > 0 ? "jd-selfop-up" : ""}>{row.diffQty > 0 ? `+${count(row.diffQty)}` : "0"}</td>
                <td>{money(row.purchaseAmountCents)}</td>
                <td>{money(row.receivedAmountCents)}</td>
                <td>{row.purchaser || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!data.items.length && <div className="table-state">当前筛选条件下无采购订单明细。</div>}
      <footer className="jd-sku-pagination">
        <span>共 {count(data.total)} 条商品明细 · 第 {data.page} / {Math.max(1, Math.ceil(data.total / data.pageSize))} 页</span>
        <div>
          <button type="button" className="row-action" disabled={loading || data.page <= 1} onClick={() => setPage((p) => p - 1)}>上一页</button>
          <button type="button" className="row-action" disabled={loading || data.page * data.pageSize >= data.total} onClick={() => setPage((p) => p + 1)}>下一页</button>
        </div>
      </footer>
    </section>
  </>;
}

function ReconciliationPanel({ departmentId, refresh }: { departmentId: string; refresh: number }) {
  const [rootType, setRootType] = useState("");
  const [settlementState, setSettlementState] = useState("");
  const [confirmStatus, setConfirmStatus] = useState("");
  const [verifyStatus, setVerifyStatus] = useState("");
  const [q, setQ] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [page, setPage] = useState(1);
  const [data, setData] = useState<JdSelfOperatedReconciliationResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ operation: "reconciliation", page: String(page), pageSize: "25" });
    if (departmentId) query.set("departmentId", departmentId);
    if (rootType) query.set("rootType", rootType);
    if (settlementState) query.set("settlementState", settlementState);
    if (confirmStatus) query.set("confirmStatus", confirmStatus);
    if (verifyStatus) query.set("verifyStatus", verifyStatus);
    if (q) query.set("q", q);
    setLoading(true);
    setError("");
    selfOperatedJson<JdSelfOperatedReconciliationResponse>(query, { signal: controller.signal })
      .then((res) => { if (!controller.signal.aborted) setData(res); })
      .catch((err) => { if (!controller.signal.aborted) setError(message(err, "自营对账列表读取失败")); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [departmentId, rootType, settlementState, confirmStatus, verifyStatus, q, page, refresh]);

  const choices = (values: string[], all: string) => [{ value: "", label: all }, ...values.map((v) => ({ value: v, label: v }))];
  if (error) return <section className="inventory-feedback inventory-feedback-error" role="alert"><div><strong>读取失败</strong><p>{error}</p></div></section>;
  if (!data && loading) return <section className="panel data-state" role="status">正在读取自营结算对账列表…</section>;
  if (data && !data.hasData) {
    return <section className="panel data-state"><strong>还没有自营结算对账数据</strong><p>自动化中心「京东自营」任务每日采集 VC《自营对账列表》后将自动展示。</p></section>;
  }
  if (!data) return null;
  const s = data.summary;
  return <>
    <section className="panel jd-logistics-filters jd-selfop-filters" aria-label="对账列表筛选">
      <label><span>单据类型</span><SearchableSelect ariaLabel="单据类型" value={rootType} options={choices(data.options.rootTypes, "全部类型")} onChange={(v) => { setRootType(v); setPage(1); }} /></label>
      <label><span>结算状态</span><SearchableSelect ariaLabel="结算状态" value={settlementState} options={choices(data.options.settlementStates, "全部结算状态")} onChange={(v) => { setSettlementState(v); setPage(1); }} /></label>
      <label><span>对账状态</span><SearchableSelect ariaLabel="对账状态" value={confirmStatus} options={choices(data.options.confirmStatuses, "全部对账状态")} onChange={(v) => { setConfirmStatus(v); setPage(1); }} /></label>
      <label><span>核销状态</span><SearchableSelect ariaLabel="核销状态" value={verifyStatus} options={choices(data.options.verifyStatuses, "全部核销状态")} onChange={(v) => { setVerifyStatus(v); setPage(1); }} /></label>
      <form onSubmit={(e) => { e.preventDefault(); setQ(searchInput.trim()); setPage(1); }}>
        <label><span>单据/采购单/结算单搜索，Enter 确认</span><input type="search" maxLength={100} placeholder="单据编号、采购单号、结算单号" value={searchInput} onChange={(e) => setSearchInput(e.target.value)} /></label>
      </form>
    </section>
    <section className="inventory-kpi-grid jd-selfop-kpis" aria-busy={loading}>
      <InventoryKpiCard label="净应付金额（带符号）" value={money(s.netAmountCents, true)} note={`共 ${count(s.docCount)} 张业务单据${data.snapshot?.listAmountCents != null ? ` · VC汇总 ${money(data.snapshot.listAmountCents)}` : ""}`} tone="purple" icon="净" />
      <InventoryKpiCard label="正向应付合计" value={money(s.positiveAmountCents, true)} note={`${count(s.positiveCount)} 张正向单据（采购/销售正向等）`} tone="green" icon="正" />
      <InventoryKpiCard label="负向扣款 / 退货合计" value={money(s.negativeAmountCents, true)} note={`${count(s.negativeCount)} 张负向单据（退货/返利/扣费等）`} tone="orange" icon="负" />
      <InventoryKpiCard label="未结算金额" value={money(s.unsettledAmountCents, true)} note={`未结算 ${count(s.unsettledCount)} 张 · 未核销 ${count(s.unverifiedCount)} 张（状态≠到账）`} tone="blue" icon="待" />
    </section>
    {s.byType.length > 0 && (
      <section className="panel jd-cwarehouse-health-filter">
        <div className="jd-cwarehouse-health-tabs" role="group" aria-label="按单据类型快捷筛选">
          <button type="button" className={rootType === "" ? "active" : ""} onClick={() => { setRootType(""); setPage(1); }}>
            <span>全部单据</span><strong>{count(s.docCount)}</strong>
          </button>
          {s.byType.slice(0, 10).map((t) => (
            <button type="button" key={t.rootType} className={rootType === t.rootType ? "active" : ""} onClick={() => { setRootType(t.rootType); setPage(1); }}>
              <span>{t.rootType}</span><strong>{money(t.netAmountCents, true)}</strong>
            </button>
          ))}
        </div>
      </section>
    )}
    <section className="panel table-panel" aria-busy={loading}>
      <div className="table-toolbar">
        <span className="jd-selfop-note">{data.notes.join(" ")}</span>
      </div>
      <div className="data-table-wrap">
        <table className="data-table jd-logistics-table" data-column-filter-scope="none">
          <thead>
            <tr>
              <th>单据编号 / ID</th>
              <th>单据类型 / 子类型</th>
              <th>带符号金额</th>
              <th>采购单号</th>
              <th>单据日期</th>
              <th>可结算日期</th>
              <th>结算单号</th>
              <th>结算 / 对账 / 核销</th>
              <th>部门 / 合同主体</th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((row) => (
              <tr key={row.docId}>
                <td><strong>{row.docCode}</strong><small className="cell-note">ID: {row.docId}</small></td>
                <td>{row.rootType}{row.subType ? <small className="cell-note">{row.subType}</small> : null}</td>
                <td className={row.amountCents < 0 ? "jd-selfop-down" : "jd-selfop-up"}><strong>{money(row.amountCents, true)}</strong></td>
                <td>{row.purchaseNumber || <span className="cell-note">无采购单号</span>}</td>
                <td>{row.bizDate || "—"}{row.enteredAt ? <small className="cell-note">入账 {row.enteredAt.slice(0, 10)}</small> : null}</td>
                <td>{row.canSettleDate || "—"}</td>
                <td>{row.settlementId || "—"}</td>
                <td>{row.settlementState || "—"}<small className="cell-note">{[row.confirmStatus, row.verifyStatus].filter(Boolean).join(" · ") || "—"}</small></td>
                <td>{row.departmentName || "—"}{row.ouName ? <small className="cell-note">{row.ouName}</small> : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!data.items.length && <div className="table-state">当前筛选条件下无自营对账单据。</div>}
      <footer className="jd-sku-pagination">
        <span>共 {count(data.total)} 张业务单据 · 第 {data.page} / {Math.max(1, Math.ceil(data.total / data.pageSize))} 页</span>
        <div>
          <button type="button" className="row-action" disabled={loading || data.page <= 1} onClick={() => setPage((p) => p - 1)}>上一页</button>
          <button type="button" className="row-action" disabled={loading || data.page * data.pageSize >= data.total} onClick={() => setPage((p) => p + 1)}>下一页</button>
        </div>
      </footer>
    </section>
  </>;
}

export default function JdSelfOperatedView({ currentUser }: { currentUser: CurrentUser | null }) {
  const [section, setSection] = useState<SelfOperatedSection>("inventory");
  const [filters, setFilters] = useState(initialFilters);
  const [search, setSearch] = useState("");
  const [data, setData] = useState<JdSelfOperatedMonitor | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const [metric, setMetric] = useState<JdSelfOperatedMatrixMetric | "all">("all");
  const [importing, setImporting] = useState(false);
  const [cycleDraft, setCycleDraft] = useState<string | null>(null);
  const [cycleError, setCycleError] = useState("");
  const [saving, setSaving] = useState(false);
  const generation = useRef(0);
  const canManage = currentUser?.role === "admin";
  useEffect(() => {
    const controller = new AbortController(), id = ++generation.current;
    const query = new URLSearchParams({ operation: "monitor", pageSize: String(PAGE_SIZE) });
    for (const [key, value] of Object.entries(filters)) if (value) query.set(key, String(value));
    setLoading(true); setError("");
    selfOperatedJson<JdSelfOperatedMonitor>(query, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted || id !== generation.current) return;
      if (!Array.isArray(value.items) || !Number.isSafeInteger(value.total) || !value.totals || !value.options) throw new Error("京东自营入仓响应格式不完整");
      setData(value);
    }).catch(reason => { if (!controller.signal.aborted && id === generation.current) setError(message(reason, "自营库存读取失败")); })
      .finally(() => { if (!controller.signal.aborted && id === generation.current) setLoading(false); });
    return () => controller.abort();
  }, [filters, refresh]);
  const update = (patch: Partial<Filters>) => { setFilters(current => ({ ...current, page: 1, ...patch })); setExpanded(new Set()); };
  const toggle = (key: string) => setExpanded(current => { const next = new Set(current); if (!next.delete(key)) next.add(key); return next; });
  const department = data?.departments.find(row => row.id === data.departmentId);
  const saveCycle = async (event: FormEvent) => {
    event.preventDefault();
    if (!department || cycleDraft == null || saving) return;
    setSaving(true); setCycleError("");
    try {
      await selfOperatedJson(null, { method: "PATCH", body: { departmentId: department.id, expectedRevision: department.revision, replenishmentCycleDays: Number(cycleDraft) } });
      setCycleDraft(null); setRefresh(value => value + 1);
    } catch (reason) { setCycleError(message(reason, "补货周期保存失败")); }
    finally { setSaving(false); }
  };
  const totals = data?.totals, snapshot = data?.snapshot;
  const stale = snapshot && snapshot.businessDate < addIsoDays(shanghaiIsoToday(), -1);
  const partial = (key: string) => totals?.partialMetrics.includes(key) ? " · 部分明细缺值" : "";
  const choices = (values: string[], all: string) => [{ value: "", label: all }, ...values.map(value => ({ value, label: value }))];
  const openWarehouse = (networkType: string, warehouseName: string) => update({ networkType, warehouseName, view: "product" });
  const importButton = <button type="button" className="primary-button" onClick={() => setImporting(true)}>导入商智报表</button>;
  const metricCells = (item: JdSelfOperatedItem) => <>
    <td><Health metrics={item} />{item.stockoutCount > 0 && <small className="cell-note">{data?.view !== "warehouse" ? `${item.stockoutCount} 个仓缺货` : `${item.stockoutCount} 个商品缺货`}</small>}</td>
    <td>{count(item.spotQuantity)}</td><td><strong>{count(item.availableQuantity)}</strong></td><td>{count(item.purchaseInTransitQuantity)}</td><td>{count(item.transferInTransitQuantity)}</td>
    <td>{count(item.outbound1dQuantity)}</td><td>{count(item.outbound7dQuantity)}</td><td className={trendClass(item.change7dRate)}>{rate(item.change7dRate)}</td><td>{count(item.outbound30dQuantity)}</td>
    <td>{days(item.availableDays)}</td><td><strong>{count(item.suggestedReplenishmentQuantity)}</strong></td></>;
  return <div className="jd-logistics-module jd-selfop">
    <section className="panel jd-logistics-heading"><div><div className="title-with-hint"><h2>自营入仓监控</h2>{data && <HintBadge label="自营入仓口径" content={data.notes.join(" ")} />}</div>
      {snapshot && <p>销量截至 {snapshot.businessDate} · 库存为 {snapshot.realtime ? `${moment(snapshot.collectedAt)} 下载时点` : `${snapshot.businessDate} 日末`} · {snapshot.granularity === "RDC" ? "RDC 粒度" : "配送中心粒度"} · {snapshot.supplierName}</p>}</div>
      <div className="jd-logistics-heading-actions">
        <div className="jd-cwarehouse-window" role="tablist" aria-label="自营业务视图">
          {([["inventory", "库存与补货"], ["purchase_orders", "采购订单跟踪"], ["reconciliation", "自营结算对账"]] as const).map(([key, label]) => (
            <button type="button" role="tab" key={key} aria-selected={section === key} className={section === key ? "active" : ""} onClick={() => setSection(key)}>{label}</button>
          ))}
        </div>
        {section === "inventory" && department && <button type="button" className="secondary-button" disabled={!canManage} title={canManage ? "设置建议补货的目标覆盖天数" : "仅管理员可调整"} onClick={() => { setCycleError(""); setCycleDraft(String(department.replenishmentCycleDays)); }}>补货周期 {department.replenishmentCycleDays} 天</button>}
        <button type="button" className="secondary-button" disabled={loading} onClick={() => setRefresh(value => value + 1)}>刷新</button>
        {section === "inventory" && importButton}
      </div></section>
    {section === "purchase_orders" && <PurchaseOrdersPanel departmentId={data?.departmentId ?? filters.departmentId} refresh={refresh} />}
    {section === "reconciliation" && <ReconciliationPanel departmentId={data?.departmentId ?? filters.departmentId} refresh={refresh} />}
    {section === "inventory" && <>
    {stale && <section className="inventory-feedback inventory-feedback-warning" role="status"><div><strong>数据不是最新</strong><p>当前数据日为 {snapshot.businessDate}，请导入最新报表后再安排补货。</p></div></section>}
    {error && <section className="inventory-feedback inventory-feedback-error" role="alert"><div><strong>读取失败</strong><p>{error}</p></div><button type="button" className="secondary-button" onClick={() => setRefresh(value => value + 1)}>重试</button></section>}
    {!data && loading && <section className="panel data-state" role="status">正在读取自营库存…</section>}
    {data && !data.hasData && <section className="panel data-state"><strong>还没有自营库存数据</strong><p>从商智下载“供应链库存-商品明细日报表”（全部纵版），导入后即可查看库存与销量。</p>{importButton}</section>}
    {data?.hasData && totals && <>
      <section className="panel jd-logistics-filters jd-selfop-filters" aria-label="自营入仓筛选">
        {data.departments.length > 1 && <label><span>供应商</span><SearchableSelect ariaLabel="供应商" value={data.departmentId} options={data.departments.map(row => ({ value: row.id, label: row.name }))} onChange={departmentId => update({ ...initialFilters, departmentId, view: filters.view, sort: filters.sort })} /></label>}
        {data.options.shops.length > 1 && <label><span>店铺</span><SearchableSelect ariaLabel="店铺" value={filters.shopName} options={choices(data.options.shops, "全部店铺")} onChange={shopName => update({ shopName })} /></label>}
        {data.options.networkTypes.length > 1 && <label><span>仓网类型</span><SearchableSelect ariaLabel="仓网类型" value={filters.networkType} options={choices(data.options.networkTypes, "全部类型")} onChange={networkType => update({ networkType, warehouseName: "" })} /></label>}
        <label><span>仓</span><SearchableSelect ariaLabel="仓" value={filters.warehouseName} options={choices(data.options.warehouses, "全部仓")} onChange={warehouseName => update({ warehouseName })} /></label>
        <label><span>三级类目</span><SearchableSelect ariaLabel="三级类目" value={filters.category} options={choices(data.options.categories, "全部类目")} onChange={category => update({ category })} /></label>
        <form onSubmit={event => { event.preventDefault(); update({ q: search.trim() }); }}><label><span>商品搜索，Enter 确认</span><input type="search" maxLength={100} placeholder="SKU 或商品名称" value={search} onChange={event => setSearch(event.target.value)} /></label></form>
      </section>
      {filters.warehouseName && <section className="panel jd-selfop-scope"><span>正在查看 <strong>{filters.networkType ? `${networkLabel(filters.networkType)} · ` : ""}{filters.warehouseName}仓</strong> 的库存监控</span><button type="button" className="row-action" onClick={() => update({ networkType: "", warehouseName: "", view: "matrix" })}>返回全部仓</button></section>}
      <section className="panel jd-cwarehouse-health-filter"><div className="jd-cwarehouse-health-tabs" role="tablist" aria-label="库存健康筛选">{(["all", ...jdInventoryHealthStates] as const).map(state => <button type="button" role="tab" key={state} aria-selected={filters.healthState === state} className={filters.healthState === state ? "active" : ""} onClick={() => update({ healthState: state })}><span>{jdInventoryHealthLabels[state]}</span><strong>{count(data.healthCounts[state])}</strong></button>)}</div></section>
      <section className="inventory-kpi-grid jd-selfop-kpis" aria-busy={loading}>
        <InventoryKpiCard label="可用库存" value={count(totals.availableQuantity)} note={`现货 ${count(totals.spotQuantity)} 件，30天周转 ${days(totals.availableDays)}${partial("availableQuantity")}`} tone="green" icon="仓" />
        <InventoryKpiCard label="采购未到货" value={count(totals.purchaseInTransitQuantity)} note={`内配在途 ${count(totals.transferInTransitQuantity)} 件${partial("purchaseInTransitQuantity")}`} tone="purple" icon="途" />
        <InventoryKpiCard label="昨日出库" value={count(totals.outbound1dQuantity)} note={`月至今 ${count(totals.outboundMtdQuantity)} 件${partial("outbound1dQuantity")}`} tone="blue" icon="昨" />
        <InventoryKpiCard label="近7日出库" value={count(totals.outbound7dQuantity)} note={`前7日 ${count(totals.previous7dQuantity)} 件，环比 ${rate(totals.change7dRate)}`} tone="blue" icon="周" />
        <InventoryKpiCard label="近30日出库" value={count(totals.outbound30dQuantity)} note={`${count(data.productCount)} 个商品 · ${count(data.warehouseCount)} 个仓`} tone="blue" icon="月" />
        <InventoryKpiCard label="建议补货" value={count(totals.suggestedReplenishmentQuantity)} note={`${count(totals.stockoutCount)} 个商品仓缺货，${count(totals.replenishCount)} 个需补${partial("suggestedReplenishmentQuantity")}`} tone="orange" icon="补" />
      </section>
      <section className="panel jd-selfop-trend-panel"><div className="title-with-hint"><h2>近30日走势{filters.warehouseName ? ` · ${filters.networkType ? `${networkLabel(filters.networkType)} ` : ""}${filters.warehouseName}仓` : filters.networkType ? ` · ${networkLabel(filters.networkType)}` : ""}</h2><HintBadge label="走势说明" content="取每个数据日最后一次有效导入，随仓网类型、仓和店铺筛选变化，不随类目、搜索和库存状态变化。没有导入的日期不补值。" /></div><TrendPanel departmentId={data.departmentId} shopName={filters.shopName} networkType={filters.networkType} warehouseName={filters.warehouseName} refresh={refresh} /></section>
      <section className="panel table-panel" aria-busy={loading}><div className="table-toolbar"><div className="jd-cwarehouse-window jd-selfop-switch"><div role="group" aria-label="汇总方式">{views.map(([view, label]) => <button type="button" key={view} aria-pressed={filters.view === view} className={filters.view === view ? "active" : ""} onClick={() => update({ view })}>{label}</button>)}</div></div>
        <label className="jd-selfop-sort">排序<select value={filters.sort} onChange={event => update({ sort: event.target.value as JdSelfOperatedSort })}>{Object.entries(jdSelfOperatedSorts).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label></div>
        {data.view === "matrix" ? <div className="jd-selfop-matrix-wrap"><div className="jd-cwarehouse-health-tabs" role="group" aria-label="分仓总表指标">{(["all", ...matrixKeys] as const).map(key => <button type="button" key={key} aria-pressed={metric === key} className={metric === key ? "active" : ""} onClick={() => setMetric(key)}>{key === "all" ? "全部指标" : jdSelfOperatedMatrixMetrics[key]}</button>)}</div>
          <p className="jd-selfop-note">红底表示该商品在该仓缺货：可用库存为 0，但近30日有出库。点仓名可查看该仓的完整监控。</p>
          {data.networks.map(network => <WarehouseMatrix key={network.networkType} network={network} items={data.items.filter(item => item.networkType === network.networkType)} metrics={metric === "all" ? matrixKeys : [metric]} onWarehouse={openWarehouse} />)}</div>
        : <div className="data-table-wrap jd-cwarehouse-matrix-wrap"><table className="data-table jd-logistics-table jd-selfop-table" data-column-filter-scope="none"><thead><tr><th>{data.view === "product" ? "商品" : "仓"}</th><th>状态</th><th>现货</th><th>{jdSelfOperatedQuantityLabels.availableQuantity}</th><th>{jdSelfOperatedQuantityLabels.purchaseInTransitQuantity}</th><th>{jdSelfOperatedQuantityLabels.transferInTransitQuantity}</th><th>昨日出库</th><th>近7日出库</th><th>环比前7日</th><th>近30日出库</th><th>30天周转</th><th>建议补货</th></tr></thead>
          <tbody>{data.items.map(item => data.view === "product" ? <Fragment key={item.key}><tr>
            <td><div className="jd-cwarehouse-product-identity"><button type="button" className="jd-cwarehouse-expand" aria-expanded={expanded.has(item.key)} aria-label={`${expanded.has(item.key) ? "收起" : "展开"} ${item.goodsName || item.goodsCode} 的分仓明细`} onClick={() => toggle(item.key)}>{expanded.has(item.key) ? "−" : "+"}</button><div><strong className="jd-cwarehouse-short-title" title={item.goodsName}>{item.goodsName || item.goodsCode}</strong><small title={item.category}>{item.goodsCode}{item.sellOutOnly ? " · 售完即止" : ""}{item.listingStatus === "下柜" ? " · 已下柜" : ""} · {item.warehouseCount} 个仓{item.category ? ` · ${item.category}` : ""}</small></div></div></td>{metricCells(item)}</tr>
            {expanded.has(item.key) && <tr className="jd-cwarehouse-details-row"><td colSpan={12}><ProductDetail item={item} departmentId={data.departmentId} refresh={refresh} /></td></tr>}</Fragment>
            : <tr key={item.key}><td><button type="button" className="row-action" title="查看该仓的商品" onClick={() => openWarehouse(item.networkType ?? "", item.warehouseName ?? "")}>{item.warehouseName}</button><small className="cell-note">{networkLabel(item.networkType ?? "")} · {item.productCount} 个商品{item.regionName && item.regionName !== item.warehouseName ? ` · ${item.regionName}` : ""}</small></td>{metricCells(item)}</tr>)}</tbody></table></div>}
        {!data.items.length && <div className="table-state">{filters.warehouseName && !filters.q && !filters.category && filters.healthState === "all" ? "该仓当日没有库存、在途和出库。" : "当前条件下没有商品，可调整筛选。"}</div>}
        <footer className="jd-sku-pagination"><span>共 {count(data.total)} 个{data.view === "warehouse" ? "仓" : "商品"} · 第 {data.page} / {Math.max(1, Math.ceil(data.total / data.pageSize))} 页</span><div><button type="button" className="row-action" disabled={loading || data.page <= 1} onClick={() => update({ page: filters.page - 1 })}>上一页</button><button type="button" className="row-action" disabled={loading || data.page * data.pageSize >= data.total} onClick={() => update({ page: filters.page + 1 })}>下一页</button></div></footer>
      </section>
    </>}
    </>}
    <ImportDialog open={importing} canImport={canManage} departmentId={data?.departmentId ?? ""} onClose={() => setImporting(false)} onImported={departmentId => { update({ ...initialFilters, departmentId, view: filters.view, sort: filters.sort }); setSearch(""); setRefresh(value => value + 1); }} />
    <Dialog open={cycleDraft != null} dialogId="jd-self-operated-cycle" ariaLabel="补货周期设置" className="panel jd-logistics-dialog" onClose={() => { if (!saving) setCycleDraft(null); }}>
      <form onSubmit={saveCycle}><header><h2>补货周期设置</h2><button type="button" className="row-action" disabled={saving} onClick={() => setCycleDraft(null)}>关闭</button></header>
        <p>建议补货按此天数备足库存，默认 30 天，只影响当前供应商。</p><div className="jd-logistics-fields"><label><span>目标覆盖天数</span><input type="number" min="1" max="3650" step="1" required disabled={saving} value={cycleDraft ?? ""} onChange={event => setCycleDraft(event.target.value)} /></label></div>
        {cycleError && <p role="alert" className="jd-logistics-error">{cycleError}</p>}<footer><span /><button type="submit" className="primary-button" disabled={saving}>{saving ? "保存中…" : "保存"}</button></footer></form>
    </Dialog>
  </div>;
}
