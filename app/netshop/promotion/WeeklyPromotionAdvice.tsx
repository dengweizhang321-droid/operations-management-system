"use client";

import { useEffect, useMemo, useState } from "react";
import { buildWeeklyAdviceAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "../../ai-page-context-provider";

import { ApiError } from "@/lib/http/api-error";
import { requestJson } from "@/lib/http/api-client";
import "./weekly-promotion-advice.css";

/**
 * 每周推广建议。用到财报和仓库数据，是网店分析里唯一例外的一块；页面其他部分仍只放平台数据。
 * 自己取数，不用页面已读的数据。能不能看由后端决定；账号变化时由调用方换 key 清掉已读结果。
 */
type Access = { allowed: boolean; shops: string[]; otherShops?: string[] };
type Item = {
  kind: "reduce" | "stock_hold" | "add" | "unclear"; spuId: string; productName: string; reason: string;
  spendCents: number; roi: number | null; orders: number; recentSpendCents: number; stockText: string;
};
type ShopReport = {
  shopName: string; state: "done" | "partial" | "missing"; notes: string[]; items: Item[]; unclearCount: number;
  window: { start: string; end: string } | null;
  total: { spendCents: number; roi: number | null } | null;
  breakeven: { low: number | null; high: number | null; months: string[] } | null;
  unassigned: { note: string } | null;
  nextDayDates: number | null;
};
type Advice = { shops: ShopReport[]; peakNote: string; stockDate: string | null; stockUsable: boolean };
type Loaded = Omit<Advice, "shops"> & { shops: Record<string, ShopReport> };

const NOTHING: Loaded = { shops: {}, peakNote: "", stockDate: null, stockUsable: false };
const GROUPS = [
  { kind: "reduce", label: "建议减", badge: "reduce", note: () => "先看搜索词，把不相关的词否掉；一周后没好转再降预算。" },
  { kind: "stock_hold", label: "先别加", badge: "hold", note: () => "快断货了，加了也没货卖。" },
  { kind: "add", label: "可以考虑加", badge: "add", note: (high: number | null) => `ROI 比 ${high} 高两成以上，而且至少 5 单。` },
  { kind: "unclear", label: "看不准", badge: "unclear", note: () => "还不到建议减或加的条件，先不动。" },
] as const;

const yuan = (cents: number) => `${Math.round(cents / 100).toLocaleString("zh-CN")} 元`;
const ratio = (value: number | null) => value === null ? "—" : value.toFixed(1);
const day = (value: string) => `${Number(value.slice(5, 7))} 月 ${Number(value.slice(8, 10))} 日`;

function monthsText(months: string[]) {
  const first = months[0], last = months[months.length - 1];
  const month = (value: string) => Number(value.slice(5, 7));
  if (first === last) return `${month(first)} 月`;
  return first.slice(0, 4) === last.slice(0, 4) ? `${month(first)}–${month(last)} 月` : `${month(first)} 月–${month(last)} 月`;
}

/** 看的是哪 30 天、其中几天的数据是第二天取的；和群消息的说法一致。 */
function windowNote(computed: ShopReport[]) {
  const span = computed[0].window!;
  const text = `这里看的是 ${day(span.start)}–${day(span.end)}`;
  const counts = computed.map(report => report.nextDayDates ?? 0);
  if (!counts.some(Boolean)) return `${text}。`;
  const parts = new Set(counts).size === 1 ? `其中 ${counts[0]} 天`
    : computed.map((report, index) => `${report.shopName} ${counts[index]} 天`).join("、");
  return `${text}，${parts}的数据是第二天取的，之后补上的成交没算进来，ROI 可能偏低。`;
}

function ShopCard({ report }: { report: ShopReport }) {
  const [showUnclear, setShowUnclear] = useState(false);
  const warnings = [...report.notes, report.unassigned?.note ?? ""].filter(Boolean);
  const { total, breakeven } = report;
  const rows = (kind: Item["kind"]) => report.items.filter(item => item.kind === kind);
  const actionable = GROUPS.some(group => group.kind !== "unclear" && rows(group.kind).length);
  return <article className="weekly-advice-shop">
    <header>
      <h3>{report.shopName}</h3>
      {total && <p>30 天花了 <b>{yuan(total.spendCents)}</b>，ROI <b>{ratio(total.roi)}</b>。
        {breakeven?.low != null && <>按财报算，ROI 到 <b>{breakeven.low}</b> 才保本{breakeven.high != null && <>，算上管理等费用要到 <b>{breakeven.high}</b></>}。</>}</p>}
    </header>
    {warnings.map(text => <div className="weekly-advice-warn" key={text}>{text}</div>)}
    {report.state !== "missing" && <div className="data-table-wrap"><table className="data-table" data-column-filter-scope="none">
      <thead><tr><th>商品（各规格合在一起）</th><th>建议</th><th className="num">30 天花费</th><th className="num">ROI</th><th className="num">成交单</th><th className="num">近 7 天花费</th><th>广东仓库存</th><th>为什么</th></tr></thead>
      <tbody>
        {!actionable && <tr><td colSpan={8} className="weekly-advice-empty">这周没有要调整的。</td></tr>}
        {GROUPS.filter(group => group.kind !== "unclear" || showUnclear).flatMap(group => {
          const items = rows(group.kind);
          if (!items.length) return [];
          const cost = group.kind === "reduce" ? `，30 天共花 ${yuan(items.reduce((sum, item) => sum + item.spendCents, 0))}` : "";
          return [
            <tr className="advice-group" key={group.kind}><td colSpan={8}><strong>{group.label}（{items.length} 个{cost}）</strong><span>{group.note(breakeven?.high ?? null)}</span></td></tr>,
            ...items.map(item => <tr key={item.spuId}>
              <td>{item.productName || item.spuId}</td>
              <td><span className={`advice-badge ${group.badge}`}>{group.label}</span></td>
              <td className="num">{yuan(item.spendCents)}</td><td className="num">{ratio(item.roi)}</td>
              <td className="num">{item.orders}</td><td className="num">{yuan(item.recentSpendCents)}</td>
              <td>{item.stockText}</td><td className="why">{item.reason}</td>
            </tr>),
          ];
        })}
      </tbody>
    </table></div>}
    {report.unclearCount > 0 && <div className="weekly-advice-foot"><button type="button" className="row-action" aria-expanded={showUnclear} onClick={() => setShowUnclear(value => !value)}>{showUnclear ? "收起看不准的" : `还有 ${report.unclearCount} 个看不准，展开看`}</button></div>}
  </article>;
}

function Body({ loaded, names }: { loaded: Loaded; names: string[] }) {
  const reports = names.map(name => loaded.shops[name]).filter(Boolean);
  const computed = reports.filter(report => report.state !== "missing" && report.window);
  const span = computed[0]?.window ?? null;
  const months = [...new Set(reports.flatMap(report => report.breakeven?.months ?? []))].sort();
  const stock = loaded.stockUsable && loaded.stockDate
    ? `仓库数据：广东仓监控，${day(loaded.stockDate)}，不是平台数据。`
    : loaded.stockDate ? `仓库数据：广东仓监控，只到 ${day(loaded.stockDate)}，这次没用。` : "仓库数据：广东仓监控，这次没读到。";
  return <div className="weekly-advice-body">
    <div className="weekly-advice-source">
      <div><b>花费、成交、ROI</b>平台数据：京准通。{span && `固定看 ${day(span.start)}–${day(span.end)}，`}不跟上面选的日期走，所以和下面的卡片对不上是正常的。</div>
      <div className="is-outside"><b>保本线</b>{months.length ? `财报数据：${monthsText(months)}财报的全店平均，不是平台数据。单个商品会有高低。` : "财报数据：这次没算出保本线，原因见各店。"}</div>
      <div className="is-outside"><b>库存</b>{stock}</div>
    </div>
    {reports.map(report => <ShopCard report={report} key={report.shopName}/>)}
    {span && <div className="promotion-caption">{names.length > 1 && "每家店分开算，不加总。"}{windowNote(computed)}{loaded.peakNote}</div>}
  </div>;
}

export default function WeeklyPromotionAdvice({ platform, shopKeys }: { platform: string; shopKeys: readonly string[] }) {
  const [access, setAccess] = useState<Access | null>(null);
  const [accessError, setAccessError] = useState<"hidden" | "failed" | null>(null);
  const [accessAttempt, setAccessAttempt] = useState(0);
  const [open, setOpen] = useState(false);
  const [loaded, setLoaded] = useState<Loaded>(NOTHING);
  const [failed, setFailed] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    requestJson<Access>("/api/workflow/jzt-advice/access", { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) { setAccess(value); setAccessError(null); } })
      .catch(error => {
        if (controller.signal.aborted) return;
        setAccessError(error instanceof ApiError && (error.status === 401 || error.status === 403) ? "hidden" : "failed");
      });
    return () => controller.abort();
  }, [accessAttempt]);

  const selected = shopKeys.map(key => key.slice(key.indexOf("\u001f") + 1));
  const shops = access?.shops ?? [];
  const names = platform !== "京东" ? [] : selected.length ? selected.filter(name => shops.includes(name)) : shops;
  const without = selected.length ? selected.filter(name => !shops.includes(name)) : access?.otherShops ?? [];
  const missing = open ? names.filter(name => !loaded.shops[name]) : [];
  const wanted = missing.join("\u001e");
  const request = `${wanted}|${attempt}`;
  const activeSpan = names
    .map(name => loaded.shops[name])
    .find(report => report && report.state !== "missing" && report.window)?.window ?? null;
  const adviceAiDetails = useMemo(
    () => buildWeeklyAdviceAiPageDetails({
      platform,
      names,
      span: activeSpan,
      stockDate: loaded.stockDate,
    }),
    [activeSpan, loaded.stockDate, names, platform],
  );
  useAiPageDetails("shop", adviceAiDetails, open && names.length > 0, 2);

  // 换到没有建议的平台或店铺就收起，回来时不自动重算。
  if (open && access && !names.length) { setOpen(false); setLoaded(NOTHING); }

  useEffect(() => {
    if (!wanted) return;
    const controller = new AbortController();
    const query = new URLSearchParams();
    wanted.split("\u001e").forEach(name => query.append("shopName", name));
    requestJson<Advice>(`/api/workflow/jzt-advice?${query}`, { signal: controller.signal })
      .then(value => {
        if (controller.signal.aborted) return;
        setLoaded(current => ({ ...value, shops: { ...current.shops, ...Object.fromEntries(value.shops.map(report => [report.shopName, report])) } }));
        setFailed(null);
      })
      .catch(() => { if (!controller.signal.aborted) setFailed(`${wanted}|${attempt}`); });
    return () => controller.abort();
  }, [wanted, attempt]);

  if (accessError === "hidden" || access?.allowed === false) return null;
  if (!access) return accessError === "failed" ? <section className="panel weekly-advice" aria-label="每周推广建议">
    <div className="weekly-advice-head"><div><h2>每周推广建议</h2><p role="alert">推广建议暂时读不到</p></div><button type="button" className="secondary-button" onClick={() => { setAccessError(null); setAccessAttempt(value => value + 1); }}>重试</button></div>
  </section> : null;

  const who = names.length === 1 && selected.length === 1 ? "这家店" : names.length === 1 ? names[0] : "切肉机店和设备店";
  const noText = without.length === 1 ? `${without[0]}没有京准通数据，没有建议。` : without.length ? `另外 ${without.length} 家店没有京准通数据，没有建议。` : "";
  const description = platform !== "京东" ? "目前只做京东的切肉机店和设备店，天猫店还没有推广建议。"
    : !names.length ? (selected.length === 1 ? "这家店没有京准通数据，没有推广建议。" : "选中的店都没有京准通数据，没有推广建议。")
      : `看${who}哪些商品的推广在亏、哪些快断货先别加、哪些可以考虑加。只是建议，系统不会改京准通。`;
  return <section className="panel weekly-advice" aria-label="每周推广建议">
    <div className="weekly-advice-head">
      <div>
        <h2>每周推广建议</h2>{names.length > 0 && <span className="weekly-advice-tag">用到财报和仓库数据</span>}
        <p>{description}{names.length > 0 && noText && <><br/>{noText}</>}</p>
      </div>
      {names.length > 0 && !open && <button type="button" className="primary-button" onClick={() => { setFailed(null); setOpen(true); }}>查看本周建议</button>}
      {open && !wanted && <button type="button" className="secondary-button" onClick={() => { setOpen(false); setLoaded(NOTHING); }}>收起</button>}
    </div>
    {open && wanted && (failed === request
      ? <div className="weekly-advice-line" role="alert"><div className="weekly-advice-warn">本周推广建议没算出来，下面的平台数据不受影响。<button type="button" className="row-action" onClick={() => setAttempt(value => value + 1)}>重试</button></div></div>
      : <div className="weekly-advice-line" role="status">正在算本周建议，可能要几十秒。下面的页面可以照常看。</div>)}
    {open && !wanted && <Body loaded={loaded} names={names}/>}
  </section>;
}
