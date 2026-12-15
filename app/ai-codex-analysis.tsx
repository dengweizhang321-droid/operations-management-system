"use client";

import { useEffect, useRef, useState } from "react";
import type { PiEvent, PiSession } from "./ai-pi-agent-view";

type Point = {label: string; value: number | null};
type Metric = {label: string; value: number | string | null; unit?: string; change?: string};
type Chart = {type: "trend" | "rank"; title: string; unit?: string; points: Point[]};
type Data = {metrics: Metric[]; chart?: Chart; source?: string; version?: string; asOf?: string; filters?: string; next?: string};
export type AnalysisAccess = {session: PiSession; event: PiEvent; onDenied?: () => void};

const text = (v: unknown, max = 200) => typeof v === "string" && v.length <= max && !!v.trim()
  && !/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/.test(v);
const numeric = (v: unknown) => v === null || (typeof v === "number" && Number.isFinite(v) && Math.abs(v) <= Number.MAX_SAFE_INTEGER);
const fields = (v: unknown, keys: string): v is Record<string,unknown> => !!v && typeof v === "object" &&
  !Array.isArray(v) && Object.keys(v).every(k => keys.split(" ").includes(k));
const unit = (v: unknown) => v === undefined || text(v, 24);

function parse(raw: string): Data | null {
  if (raw.length > 64_000) return null;
  let d: unknown;
  try { d = JSON.parse(raw); } catch { return null; }
  if (!fields(d, "metrics chart source version asOf filters next")) return null;
  if (![d.source, d.version, d.asOf, d.filters, d.next].every(v => v === undefined || text(v, 400))) return null;
  const metrics = d.metrics === undefined ? [] : d.metrics;
  if (!Array.isArray(metrics) || metrics.length > 4 || (!metrics.length && !d.chart) ||
    !metrics.every(m => fields(m, "label value change unit") && text(m.label, 80) && (numeric(m.value) || text(m.value, 80)) &&
      unit(m.unit) && (m.change === undefined || text(m.change, 80)))) return null;
  const c = d.chart;
  if (c !== undefined && !(fields(c, "type title unit points") && (c.type === "rank" || c.type === "trend") &&
    text(c.title) && unit(c.unit) && Array.isArray(c.points) && c.points.length >= 2 && c.points.length <= 100 &&
    c.points.every(p => fields(p, "label value") && text(p.label, 100) && numeric(p.value)))) return null;
  return {...d, metrics} as Data;
}

// Markdown may close an unfinished fence at EOF. Require a literal matching
// closer from the final reply before interpreting even syntactically valid JSON.
export function renderAnalysis(block: string, raw: string, access?: AnalysisAccess) {
  const lines = block.trim().split(/\r?\n/);
  const open = /^(`{3,}|~{3,})analysis[ \t]*$/.exec(lines[0]);
  const close = lines.at(-1)?.trim();
  if (!open || !close || close.length < open[1].length || close !== open[1][0].repeat(close.length)) return null;
  const data = parse(raw);
  return data ? <Analysis data={data} access={access}/> : null;
}

const display = (value: Point["value"] | string) => value === null ? "缺测" : String(value);
function download(chart: Chart, points: Point[]) {
  const quote = (v: string | number | null) => {
    let s = display(v);
    if (typeof v === "string" && /^[\s\u200b-\u200f\u2060]*[=+@\-＝＋＠－]/.test(s)) s = "'" + s;
    return '"' + s.replaceAll('"','""') + '"';
  };
  const rows = [["项目", chart.title, "单位"], ...points.map(p => [p.label, p.value, chart.unit ?? "未提供"])];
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
      if (latest?.id !== session.id || latest.engine !== "codex" || latest.generation !== session.generation ||
        latest.epoch !== session.epoch || ["frozen","revoked","unknown"].includes(latest.status) ||
        row?.eventSeq !== event.eventSeq || row.operationId !== event.operationId || row.type !== "assistant_message" ||
        row.data?.phase !== event.data.phase || row.data?.text !== event.data.text ||
        document.hidden || controller.signal.aborted || !button.current?.getClientRects().length) throw Error();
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

function Plot({chart, access}: {chart: Chart; access?: AnalysisAccess}) {
  const trend = chart.type === "trend";
  const points = trend ? chart.points : [...chart.points].sort((a,b) => (b.value ?? -Infinity) - (a.value ?? -Infinity));
  const values = points.flatMap(p => p.value === null ? [] : [p.value]);
  const min = Math.min(0,...values), max = Math.max(0,...values);
  const fraction = (n: number) => (n - min) / (max - min || 1);
  const x = (i: number) => 68 + 500 * i / (points.length-1);
  const y = (v: number) => 136 - 118 * fraction(v);
  const missing = points.length-values.length;
  const [selected, select] = useState(points.length-1);
  const focus = points[selected] ?? points[0];
  return <figure className="cx-plot">
    <figcaption><strong>{chart.title}</strong><span>单位 · {chart.unit ?? "未提供"}</span></figcaption>
    {missing > 0 && <small>{missing} 项缺测，未按零值计算</small>}
    {trend ? <>
      <svg viewBox="0 0 588 155" role="img" aria-label={chart.title + "，各点数值见明细"}>
        {Array.from(new Set([min, max, 0])).map(n => <g key={n}>
          <line x1="68" x2="568" y1={y(n)} y2={y(n)} stroke="currentColor" opacity=".16"/>
          <text x="60" y={y(n)+4} textAnchor="end">{String(Number(n.toPrecision(4)))}</text>
        </g>)}
        {points.map((p,i) => {
          const prev = points[i-1]?.value;
          return <g key={i} onMouseEnter={() => select(i)} onClick={() => select(i)}>
            <title>{p.label} · {display(p.value)}</title>
            {p.value === null ? <path d={"M" + (x(i)-4) + " 69l8 8m0-8l-8 8"} stroke="currentColor" strokeWidth="2"/> :
              <>
                {prev != null && <line x1={x(i-1)} x2={x(i)} y1={y(prev)} y2={y(p.value)} stroke="currentColor" strokeWidth="2.5"/>}
                <circle cx={x(i)} cy={y(p.value)} r={i === selected ? 5 : 3.3} fill="currentColor"/>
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
    <details>
      <summary>查看图表明细 · {points.length} 项</summary>
      {access && <Export access={access} chart={chart} points={points}/>}
      <table data-column-filter-scope="none">
        <thead><tr><th>项目</th><th>{chart.title}{chart.unit && "（" + chart.unit + "）"}</th></tr></thead>
        <tbody>{points.map((p,i) => <tr key={i} onMouseEnter={() => select(i)}>
          <td>{p.label}</td><td>{display(p.value)}</td>
        </tr>)}</tbody>
      </table>
    </details>
  </figure>;
}

function Analysis({data, access}: {data: Data; access?: AnalysisAccess}) {
  return <section className="cx-analysis" aria-label="分析摘要">
    {!!data.metrics.length && <div className="cx-metrics">{data.metrics.map((m,i) => <div key={i}>
      <span>{m.label}</span><strong>{display(m.value)}{m.unit && m.value !== null && <small>{m.unit}</small>}</strong>
      {m.change && m.value !== null && <small>{m.change}</small>}
    </div>)}</div>}
    {data.chart && <Plot chart={data.chart} access={access}/>}
    <div className="cx-provenance">
      <span>来源　{data.source ?? "未提供"}</span><span>版本　{data.version ?? "未提供"}</span>
      <span>截至　{data.asOf ?? "未提供"}</span><span>筛选　{data.filters ?? "未提供"}</span>
    </div>
    {data.next && <div className="cx-next"><strong>建议追问</strong> {data.next}</div>}
  </section>;
}
