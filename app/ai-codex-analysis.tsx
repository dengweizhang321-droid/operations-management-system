"use client";

import { useEffect, useRef, useState } from "react";
import type { PiEvent, PiSession } from "./ai-pi-agent-view";

import { changeOf, splitMetricChanges, type Chart, type Data, type Point } from "@/lib/ai/codex-analysis";
import { buildExcelWorkbookBytes } from "@/lib/ai/ux-helpers";
export type AnalysisAccess = {session: PiSession; event: PiEvent; onDenied?: () => void};
export type AnalysisOptions = {waiting?: boolean; truncated?: boolean; access?: AnalysisAccess; allowLocalExport?: boolean; followUp?: (question: string) => void};

const display = (value: Point["value"] | string) => value === null ? "缺测" : typeof value === "number" ?
  value.toLocaleString("zh-CN", {maximumSignificantDigits: 17}) : value;

function columns(chart: Chart) {
  const unit = chart.unit ? "（" + chart.unit + "）" : "";
  const first = chart.dimension ?? "项目";
  const previous = chart.points.some(p => p.previous !== undefined) || chart.total?.previous !== undefined;
  return previous ? [first, (chart.previousLabel ?? "上期")+unit, (chart.currentLabel ?? "本期")+unit, chart.changeLabel ?? "变动"]
    : [first,(chart.currentLabel ?? chart.title)+unit];
}

function cells(p: Point, comparison: boolean) {
  return comparison ? [p.label,p.previous ?? null,p.value,changeOf(p) ?? "—"] : [p.label,p.value];
}

function Change({value}: {value: string}) {
  const match = /(?:^|[^0-9~～/])([+＋↑↓−－-])\s*\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|％|个?百分点|pp|pct|万?元|件|台|单|人|次|$)/i.exec(value);
  const signIndex = match ? match.index + match[0].indexOf(match[1]!) : -1;
  const up = Boolean(match && "+＋↑".includes(match[1]!));
  const direction = match ? (up ? "up" : "down") : undefined;
  return <span className="cx-change" data-direction={direction}>{match && signIndex >= 0 && !/[↑↓]/.test(value)
    ? value.slice(0, signIndex) + (up ? "↑ " : "↓ ") + value.slice(signIndex) : value}</span>;
}

function download(chart: Chart, points: Point[]) {
  const quote = (v: string | number | null) => {
    let s = v === null ? "缺测" : String(v);
    if (typeof v === "string" && /^[\s\u200b-\u200f\u2060]*[=+@\-＝＋＠－]/.test(s)) s = "'" + s;
    return '"' + s.replaceAll('"','""') + '"';
  };
  const header = columns(chart);
  const all = chart.total ? [...points, chart.total] : points;
  const rows = header.length === 4 ? [header, ...all.map(p => cells(p,true))] :
    [[header[0], chart.title, "单位"], ...all.map(p => [p.label, p.value, chart.unit ?? "未提供"])];
  const csv = rows.map(r => r.map(quote).join(",")).join("\r\n");
  const a = document.createElement("a");
  const url = URL.createObjectURL(new Blob(["\uFEFF",csv], {type: "text/csv;charset=utf-8"}));
  a.href = url; a.download = "图表明细.csv";
  try { a.click(); } finally { setTimeout(() => URL.revokeObjectURL(url), 3000); }
}

function Export({access, chart, points}: {access: AnalysisAccess; chart: Chart; points: Point[]}) {
  const pending = useRef<AbortController | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => () => pending.current?.abort(), []);
  const save = async () => {
    if (pending.current || document.hidden || !button.current?.getClientRects().length) return;
    const {event, session} = access;
    const controller = new AbortController();
    const hide = () => { if (document.hidden) controller.abort(); };
    pending.current = controller;
    setBusy(true); setError("");
    const timeout = setTimeout(() => controller.abort(), 12_000);
    document.addEventListener("visibilitychange", hide);
    try {
      // No data from the model may grant export access. Recheck the exact
      // visible reply against Django's scoped event read on each user click.
      const url = "/api/ai/pi/sessions/" + encodeURIComponent(session.id) + "/events?after=" + (event.eventSeq-1) + "&limit=1";
      const response = await fetch(url, {signal: controller.signal, cache: "no-store", redirect: "error"});
      if (controller.signal.aborted) throw Error();
      if ([401,403,404].includes(response.status)) access.onDenied?.();
      if (!response.ok || Number(response.headers.get("content-length")) > 2 * 1024 * 1024) throw Error();
      const {items, session: latest} = await response.json();
      const row = Array.isArray(items) && items.length === 1 ? items[0] : null;
      if (latest?.id !== session.id || latest.engine !== session.engine || latest.retired
        || latest.generation !== session.generation
        || latest.epoch !== session.epoch || ["frozen","revoked","unknown"].includes(latest.status)
        || row?.eventSeq !== event.eventSeq || row.operationId !== event.operationId || row.type !== "assistant_message"
        || row.data?.phase !== event.data.phase || row.data?.text !== event.data.text
        || document.hidden || controller.signal.aborted || !button.current?.getClientRects().length) throw Error();
      download(chart, points);
    } catch { setError("无法重新确认此回复的访问权限，未导出。"); }
    finally {
      clearTimeout(timeout); document.removeEventListener("visibilitychange", hide);
      pending.current = null; setBusy(false);
    }
  };
  return <><button ref={button} type="button" className="ai-workbench-text" disabled={busy} onClick={() => void save()}>
    {busy ? "正在核对权限…" : "导出图表 CSV"}
  </button>{error && <span role="alert">{error}</span>}</>;
}

function downloadXlsx(chart: Chart, points: Point[]) {
  const header = columns(chart);
  const all = chart.total ? [...points, chart.total] : points;
  const formatCell = (v: string | number | null) => (v === null ? "缺测" : v);
  const rows = header.length === 4
    ? all.map(p => cells(p, true).map(formatCell))
    : all.map(p => [p.label, formatCell(p.value)]);
  const bytes = buildExcelWorkbookBytes(header, rows, chart.title || "图表明细");
  const safeBuffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
  const a = document.createElement("a");
  const url = URL.createObjectURL(new Blob([safeBuffer], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }));
  const safeName = (chart.title || "图表明细").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40);
  a.href = url;
  a.download = `${safeName}_${new Date().toISOString().slice(0, 10)}.xlsx`;
  try { a.click(); } finally { setTimeout(() => URL.revokeObjectURL(url), 3000); }
}

function Plot({chart, access, allowLocalExport, originalTable}: {chart: Chart; access?: AnalysisAccess; allowLocalExport?: boolean; originalTable?: boolean}) {
  const trend = chart.type === "trend";
  const points = chart.points;
  const header = columns(chart);
  const values = points.flatMap(p => p.value === null ? [] : [p.value]);
  const min = Math.min(0,...values), max = Math.max(0,...values);
  const fraction = (n: number) => (n - min) / (max - min || 1);
  const x = (i: number) => 68 + 500 * i / (points.length-1);
  const y = (v: number) => 136 - 118 * fraction(v);
  const missing = points.length-values.length;
  const [selected, select] = useState(points.length-1);
  const safeSelected = selected >= 0 && selected < points.length ? selected : Math.max(0, points.length - 1);
  const focus = points[safeSelected] ?? points[0];
  const yTicks = Array.from(new Set([min, max, 0])).filter((n) => {
    if (n !== 0) return true;
    return (min === 0 || Math.abs(y(0) - y(min)) >= 14) && (max === 0 || Math.abs(y(0) - y(max)) >= 14);
  });
  return <figure className="cx-plot">
    <figcaption><strong>{chart.title}</strong><span>单位 · {chart.unit ?? "未提供"}</span></figcaption>
    {missing > 0 && <small>{missing} 项缺测，未按零值计算</small>}
    {values.length < 2 ? <small>有效数据不足两项，仅展示明细。</small> : trend ? <>
      <svg viewBox="0 0 588 155" role="img" aria-label={chart.title + "，各点数值见明细"}>
        {yTicks.map(n => <g key={n}>
          <line x1="68" x2="568" y1={y(n)} y2={y(n)} stroke="currentColor" opacity=".16"/>
          <text x="60" y={y(n)+4} textAnchor="end">{String(Number(n.toPrecision(4)))}</text>
        </g>)}
        {points.map((p,i) => {
          const prev = points[i-1]?.value;
          return <g key={i} onMouseEnter={() => select(i)} onClick={() => select(i)}>
            <title>{`${p.label} · ${display(p.value)}`}</title>
            {p.value === null ? <path d={"M" + (x(i)-4) + " 69l8 8m0-8l-8 8"} stroke="currentColor" strokeWidth="2"/> :
              <>
                {prev != null && <line x1={x(i-1)} x2={x(i)} y1={y(prev)} y2={y(p.value)} stroke="currentColor" strokeWidth="2.5"/>}
                <circle cx={x(i)} cy={y(p.value)} r={i === safeSelected ? 5 : 3.3} fill="currentColor"/>
              </>}
            <rect x={x(i)-250/(points.length-1)} y="0" width={500/(points.length-1)} height="155" fill="transparent"/>
          </g>;
        })}
      </svg>
      <div className="cx-axis"><span>{points[0].label}</span><strong aria-live="polite">{focus.label} · {display(focus.value)}</strong><span>{points.at(-1)!.label}</span></div>
    </> : <div className="cx-ranks">
      {points.map((p,i) => <div key={i}>
        <span>{p.label}</span><div>{p.value !== null && <i style={{left: Math.min(fraction(0), fraction(p.value))*100+"%", width: Math.abs(fraction(0)-fraction(p.value))*100+"%"}}/>}</div>
        <strong>{display(p.value)}</strong>
      </div>)}
    </div>}
    {!originalTable && <div className="cx-chart-table">
      <table data-column-filter-scope="none">
        <thead><tr>{header.map((label,i) => <th scope="col" key={i}>{label}</th>)}</tr></thead>
        <tbody>{points.map((p,i) => <tr key={i} onMouseEnter={() => select(i)}>
          <Row point={p} comparison={header.length === 4}/>
        </tr>)}</tbody>
        {chart.total && <tfoot><tr><Row point={chart.total} comparison={header.length === 4}/></tr></tfoot>}
      </table>
    </div>}
    {access && <Export access={access} chart={chart} points={points}/>}
    {!access && allowLocalExport && !originalTable && (
      <div className="cx-chart-actions">
        <button type="button" className="ai-workbench-text" onClick={() => downloadXlsx(chart, points)}>导出图表 XLSX</button>
        <button type="button" className="ai-workbench-text" onClick={() => download(chart, points)}>导出图表 CSV</button>
      </div>
    )}
  </figure>;
}

function Row({point, comparison}: {point: Point; comparison: boolean}) {
  return <>{cells(point,comparison).map((v,i) => <td key={i}>{i === 3 && typeof v === "string" ?
    <Change value={v}/> : display(v)}</td>)}</>;
}

export function Analysis({data, access, allowLocalExport, followUp, originalTable}: AnalysisOptions & {data: Data; originalTable?: boolean}) {
  return <section className="cx-analysis" aria-label="分析摘要">
    {!!data.metrics.length && <div className="cx-metrics">{data.metrics.map((m,i) => {
      const delta = m.value !== null ? splitMetricChanges(m) : {};
      return <div key={i}>
        <div className="cx-metric-head">
          <span>{m.label}</span>
          {delta.top && <Change value={delta.top}/>}
        </div>
        <strong>{display(m.value)}{m.unit && m.value !== null && <small>{m.unit}</small>}</strong>
        {delta.bottom && <div className="cx-metric-sub"><Change value={delta.bottom}/></div>}
      </div>;
    })}</div>}
    {data.chart && <Plot chart={data.chart} access={access} allowLocalExport={allowLocalExport} originalTable={originalTable}/>}
    {!originalTable && <div className="cx-provenance">
      <span>来源　{data.source ?? "未提供"}</span>{data.version && <span>版本　{data.version}</span>}
      <span>截至　{data.asOf ?? "未提供"}</span><span>筛选　{data.filters ?? "未提供"}</span>
    </div>}
    {data.next && <AnalysisQuestion question={data.next} followUp={followUp}/>}
  </section>;
}

export function AnalysisQuestion({question,followUp}: Pick<AnalysisOptions,"followUp"> & {question:string}) {
  return <div className="cx-next"><strong>可继续追问</strong>
    {followUp ? <button type="button" title="添加到输入框" onClick={() => followUp(question)}>{question}</button> : question}
  </div>;
}
