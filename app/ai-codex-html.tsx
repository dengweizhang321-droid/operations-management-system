"use client";

import { useMemo, useState } from "react";
import { CodexReport } from "./ai-codex-report";

// Parse into inert template contents. Rebuild only passive layout, not file
// scripts, controls, navigation, external media, namespaced links or URLs.
const layout = new Set(("main header footer nav section article div span p br hr h1 h2 h3 h4 h5 h6 aside " +
  "figure figcaption blockquote ol ul li dl dt dd small strong em b i u s mark time sup sub code pre " +
  "table thead tbody tfoot caption colgroup col tr th td details summary style svg g path rect circle " +
  "ellipse line polyline polygon text tspan title desc defs linearGradient radialGradient stop").split(" "));
const attributes = new Set(("class id style lang dir open colspan rowspan scope width height viewBox x y cx cy r rx ry " +
  "d points transform x1 x2 y1 y2 fill stroke stroke-width stroke-linecap stroke-dasharray fill-opacity opacity " +
  "text-anchor font-size font-weight offset stop-color").split(" "));
const escapeText = (s:string) => s.replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
function passivePage(root: DocumentFragment) {
  let remaining = 30000;
  function render(node: Node, depth:number): string {
    if (--remaining < 0 || depth > 80) throw Error("layout limit");
    if (node.nodeType === Node.TEXT_NODE) return escapeText(node.textContent ?? "");
    if (!(node instanceof Element)) return "";
    const tag = node.localName;
    if (["script","noscript","template","iframe","object","embed","form","title","textarea","button","select","math"].includes(tag)) return "";
    if (tag === "style") return "<style>" + (node.textContent ?? "").replaceAll("<","") + "</style>";
    const content = Array.from(node.childNodes, c => render(c, depth+1)).join("");
    if (!layout.has(tag)) return content;
    const attrs = Array.from(node.attributes).filter(a => attributes.has(a.name))
      .map(a => ' '+a.name+'="'+escapeText(a.value)+'"').join("");
    return "<"+tag+attrs+">"+content+(["br","hr","col"].includes(tag) ? "" : "</"+tag+">");
  }
  return '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">' +
    '<style>body{overflow-wrap:anywhere;background:white}</style>' + Array.from(root.childNodes, n => render(n,0)).join("");
}

type Cell = string | number | null;
type Row = Record<string, Cell>;
type Dashboard = {
  summary: Row[]; periods: string[][]; lead: string; notes: string[];
  daily: Row[]; channels: Row[]; shops: Row[]; products: Row[];
};
const groups = {daily:"日趋势",channels:"渠道",shops:"店铺",products:"商品"};
type Group = keyof typeof groups;
const money = (n:Cell) => typeof n === "number" ? n / 100 : null;
const rate = (n:Cell) => typeof n === "number" ? (n*100).toFixed(2)+"%" : null;
const day = (v:unknown) => typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v);
function dashboard(root:DocumentFragment): Dashboard | undefined {
  // This sales layout stores CNY cents. Require evidence of that scale,
  // as generic files might already contain yuan. No script is evaluated.
  const sets = root.querySelectorAll('script[type="application/json"][id="dataset"]');
  if (sets.length !== 1 || !Array.from(root.querySelectorAll("script:not([type])")).some(s =>
    /\byuan\s*=.{0,150}\/\s*100\b/.test(s.textContent ?? ""))) return;
  const d = JSON.parse(sets[0].textContent || "null");
  if (!d || typeof d.lead !== "string" || d.lead.length > 4000 ||
      !Array.isArray(d.notes) || d.notes.length > 30 || !d.notes.every((n:unknown) => typeof n==="string" && n.length<=2000)
      || !Array.isArray(d.periods?.[0]) || d.periods[0].length!==2 || !d.periods[0].every(day)) return;
  for (const key of ["summary",...Object.keys(groups)]) {
    const rows = d[key];
    if (!Array.isArray(rows) || rows.length>2000 || (key==="summary" && !rows.length) ||
        !rows.every((row: Row) => row && typeof row==="object" && !Array.isArray(row) &&
          Object.keys(row).length<=80 && Object.values(row).every(v=>v===null || typeof v==="number" && Number.isFinite(v)
            || typeof v==="string" && v.length<=1024) && Number.isSafeInteger(row.net) &&
          (key==="summary" || (key==="daily" ? day(row.date) : typeof row.name==="string")))) return;
  }
  return d;
}

function parsePage(raw:string) {
  if (raw.length > 2_000_000 || (raw.match(/</g)?.length ?? 0) > 65000) return {};
  const template = document.createElement("template");
  template.innerHTML = raw;
  const root = template.content;
  try {
    const data = dashboard(root);
    if (data) return {data};
  } catch { /* Unknown data contract. Only show the passive document. */ }
  try { return {page:passivePage(root), scripted:!!root.querySelector("script")}; }
  catch { return {}; }
}

type Props = {source:string; fileId:string; sha256:string; onDenied?:()=>void};
function SalesView({data, ...props}: Props & {data:Dashboard}) {
  const [group, select] = useState<Group>("daily");
  const [from,to] = data.periods[0];
  const [start,setStart] = useState(from), [end,setEnd] = useState(to);
  const [filter,setFilter] = useState("");
  const [metric,setMetric] = useState("net");
  const field = group==="shops"?"platform":group==="products"?"category":"";
  const options = field ? [...new Set(data[group].map(r=>r[field]).filter((v):v is string=>typeof v==="string" && !!v))] : [];
  const items = data[group].filter(r=>group==="daily" ? (!start || String(r.date)>=start) && (!end || String(r.date)<=end) :
    !field || !filter || r[field]===filter);
  const first = data.summary[0];
  const cards = [["净销售额",money(first.net)],["退款金额",money(first.refund)],["利润",money(first.profit)],["利润率",rate(first.margin)]] as const;
  const daily = group==="daily";
  const cols = [daily?"日期":groups[group],"净销售额（元）","退款金额（元）","退款金额率",
    ...(group==="products"?["品类","货号","销量（件）"]:group==="shops"?["平台","有记录天数","最近记录"]:daily?["去年同期净销售额（元）"]:["前期净销售额（元）","去年同期净销售额（元）"])];
  const rows = items.map(r=>[daily?r.date:r.name,money(r.net),money(r.refund),rate(r.refundRate),
    ...(group==="products"?[r.category,r.code,r.quantity]:group==="shops"?[r.platform,r.presentDays,r.lastDate]:
    daily?[money(r.yearNet)]:[money(r.previousNet),money(r.yearNet)])].map(v=>v??null));
  const y=metric==="net"?1:2;
  return <section className="cx-sales-view">
    <h3>经营看板 · {from} 至 {to}</h3>
    <p>{data.lead}</p>
    <div className="cx-sale-cards">{cards.map(([label,v])=><div key={label}>{label}
      <strong>{typeof v==="number"?v.toLocaleString("zh-CN",{minimumFractionDigits:2})+" 元":v??"—"}</strong></div>)}</div>
    <div className="cx-preview-toolbar">{(Object.keys(groups) as Group[]).map(k=>
      <button key={k} type="button" className="ai-workbench-text" aria-pressed={group===k}
        onClick={()=>{select(k);setFilter("");}}>{groups[k]}</button>)}
      <select aria-label="图表指标" value={metric} onChange={e=>setMetric(e.target.value)}>
        <option value="net">净销售额</option><option value="refund">退款金额</option></select>
      {daily && <><input type="date" aria-label="开始日期" min={from} max={to} value={start} onChange={e=>setStart(e.target.value)}/>
        至<input type="date" aria-label="结束日期" min={from} max={to} value={end} onChange={e=>setEnd(e.target.value)}/>
        <button className="ai-workbench-text" type="button" onClick={()=>{setStart(from);setEnd(to);}}>重置日期</button></>}
      {field && <select aria-label="按分类筛选" value={filter} onChange={e=>setFilter(e.target.value)}>
        <option value="">全部{field==="category"?"品类":"平台"}</option>{options.map(v=><option key={v}>{v}</option>)}</select>}
    </div>
    <CodexReport {...props} key={JSON.stringify([group,start,end,filter])} report={{
      title:groups[group], source:"文件内嵌数据", asOf:to, scope:"金额为人民币元，顶部指标为完整区间",
      summary:"",columns:cols,rows,notes:data.notes,
      chart:rows.length<=100 && rows.every(r=>typeof r[y]==="number") ? {kind:daily?"line":"bar",x:0,y,reference:daily && metric==="net"?4:undefined}:undefined,
    }}/>
  </section>;
}

export function CustomHtml(props: Props) {
  const [raw, show] = useState(false);
  const view = useMemo(()=>parsePage(props.source),[props.source]);
  if (view.data) return <SalesView {...props} data={view.data}/>;
  return <>
    <div className="cx-preview-toolbar"><button type="button" className="ai-workbench-text"
      onClick={()=>show(!raw)}>{raw?"查看页面":"查看源码"}</button>
      <small>隔离预览 · 已禁用脚本和外部资源。{view.scripted && "动态内容可能不完整，可下载原件查看。"}</small></div>
    {raw ? <pre>{props.source.slice(0,500000)}</pre> : view.page ?
      <iframe title="HTML 隔离预览" className="cx-pdf" sandbox="" referrerPolicy="no-referrer" srcDoc={view.page}/> :
      <p role="status">页面过大或结构过于复杂，请下载原件查看。</p>}
  </>;
}
