"use client";

type Point = { label: string; value: number };
type Metric = { label: string; value: string | number; change?: string; unit?: string };

function compact(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 200;
}
function plain(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

/** The model provides display values only. Never run expressions or derive business metrics here. */
export function renderAnalysis(raw: string) {
  if (raw.length > 64_000) return null;
  let data: unknown;
  try { data = JSON.parse(raw); } catch { return null; }
  if (!plain(data) || !Array.isArray(data.metrics) || data.metrics.length > 4) return null;
  const metrics = data.metrics.filter((m): m is Metric => plain(m) && compact(m.label)
    && (compact(m.value) || Number.isFinite(m.value)) && (m.change == null || compact(m.change)) && (m.unit == null || compact(m.unit)));
  const c = data.chart;
  if (metrics.length !== data.metrics.length || (!metrics.length && !c)) return null;
  if (c != null && !(plain(c) && compact(c.title) && (c.type === "rank" || c.type === "trend") &&
    Array.isArray(c.points) && c.points.length >= 2 && c.points.length <= 100 &&
    c.points.every((p: unknown) => plain(p) && compact(p.label) && Number.isFinite(p.value)))) return null;
  const notes = [data.source, data.asOf, data.filters].filter(compact);
  return <div className="cx-analysis">
    <div className="cx-metrics">{metrics.map((m, i) => {
      const change = m.change?.trim();
      const sign = change?.match(/^[+−-]/)?.[0];
      return <div key={i}><span>{m.label}</span><strong>{m.value}{m.unit}</strong>
        {change && <small className={sign === "+" ? "is-up" : sign ? "is-down" : ""}>{sign === "+" ? "↑ " : sign ? "↓ " : ""}{change}</small>}
      </div>;
    })}</div>
    {plain(c) && <AnalysisPlot points={c.points as Point[]} trend={c.type === "trend"} title={String(c.title)} unit={compact(c.unit) ? c.unit : ""} />}
    {!!notes.length && <small>{notes.join(" · ")}</small>}
    {compact(data.next) && <p>可继续追问　{data.next}</p>}
  </div>;
}

function AnalysisPlot({ points, title, unit, trend }: { points: Point[]; title: string; unit: string; trend: boolean }) {
  const ordered = trend ? points : [...points].sort((a, b) => b.value - a.value);
  const min = Math.min(0, ...points.map(p => p.value)), max = Math.max(0, ...points.map(p => p.value));
  if (!Number.isFinite(max - min)) return null;
  const fraction = (n: number) => (n - min) / (max - min || 1);
  const x = (i: number) => 6 + i * 488 / (points.length - 1);
  const y = (v: number) => 132 - fraction(v) * 124;
  return <figure className="cx-plot">
    <figcaption>{title}{unit && `（${unit}）`}</figcaption>
    {trend ? <>
      <svg viewBox="0 0 500 140" role="img" aria-label={title}>
        <line x1="6" y1={y(0)} x2="494" y2={y(0)} stroke="currentColor" opacity=".25"/>
        <polyline fill="none" stroke="currentColor" strokeWidth={2} points={points.map((p, i) => x(i) + "," + y(p.value)).join(" ")}/>
        {points.map((p, i) => <circle key={i} cx={x(i)} cy={y(p.value)} r="3.5" fill="currentColor"><title>{p.label} · {p.value}{unit}</title></circle>)}
      </svg>
      <div className="cx-axis">{[points[0], points.at(-1)!].map((p, i) => <span key={i}>{p.label} · {p.value}{unit}</span>)}</div>
    </> : <div className="cx-ranks">{ordered.map((p, i) =>
      <div key={i}>{p.label}<div><i style={{left: Math.min(fraction(0), fraction(p.value)) * 100 + "%", width: Math.abs(fraction(0)-fraction(p.value))*100 + "%"}}/></div><span>{p.value}</span></div>
    )}</div>}
    <details><summary>查看图表数据 · {ordered.length}</summary>
      <table data-column-filter-scope="none"><tbody>{ordered.map((p,i)=><tr key={i}><th>{p.label}</th><td>{p.value}{unit}</td></tr>)}</tbody></table>
    </details>
  </figure>;
}
