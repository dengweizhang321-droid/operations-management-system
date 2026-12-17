"use client";

import { useEffect, useId, useRef, useState } from "react";
import type { PiEvent, PiSession } from "./ai-pi-agent-view";

import { changeOf, splitMetricChanges, type Chart, type ChartSeries, type Data, type Point } from "@/lib/ai/codex-analysis";
import { buildExcelWorkbookBytes } from "@/lib/ai/ux-helpers";
export type AnalysisAccess = {session: PiSession; event: PiEvent; onDenied?: () => void};
export type AnalysisOptions = {waiting?: boolean; truncated?: boolean; access?: AnalysisAccess; allowLocalExport?: boolean; followUp?: (question: string) => void};

const display = (value: Point["value"] | string) => value === null ? "缺测" : typeof value === "number" ?
  value.toLocaleString("zh-CN", {maximumSignificantDigits: 17}) : value;

const displayMetric = (value: Point["value"] | string, unit?: string) => {
  if (typeof value === "number" && (unit === "万元" || unit === "%")) {
    return value.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  return display(value);
};

const SERIES_PALETTE = [
  { color: "#396149", barTop: "#4d7f62", barHover: "#558c6c", areaRgb: "57, 97, 73" },
  { color: "#2d8a7e", barTop: "#3ba194", barHover: "#46b3a5", areaRgb: "45, 138, 126" },
  { color: "#7c6bb8", barTop: "#8e7ec9", barHover: "#9c8ed4", areaRgb: "124, 107, 184" },
  { color: "#c27a34", barTop: "#d48d47", barHover: "#df9b58", areaRgb: "194, 122, 52" },
];

const METRIC_ACCENTS = [
  { color: "#396149", tint: "rgba(57, 97, 73, 0.055)" },
  { color: "#2d8a7e", tint: "rgba(45, 138, 126, 0.055)" },
  { color: "#c97a32", tint: "rgba(201, 122, 50, 0.055)" },
  { color: "#7c6bb8", tint: "rgba(124, 107, 184, 0.055)" },
];

function metricAccent(label: string, index: number) {
  if (/退货|退款|售后|异常|取消/i.test(label)) return METRIC_ACCENTS[2]!;
  if (/毛利|利润率|费率|roi|转化/i.test(label)) return METRIC_ACCENTS[3]!;
  if (/销量|件数|数量|订单|单量/i.test(label)) return METRIC_ACCENTS[1]!;
  if (/销售|营收|金额|成交|收入/i.test(label)) return METRIC_ACCENTS[0]!;
  return METRIC_ACCENTS[index % METRIC_ACCENTS.length]!;
}

function seriesStyle(series: ChartSeries, index: number) {
  if (/毛利|利润率|退货率|margin|rate/i.test(series.key + series.label)) return SERIES_PALETTE[2]!;
  if (/销量|件数|数量|订单|qty|quantity/i.test(series.key + series.label)) return SERIES_PALETTE[1]!;
  if (/销售|营收|金额|sales|amount/i.test(series.key + series.label)) return SERIES_PALETTE[0]!;
  return SERIES_PALETTE[index % SERIES_PALETTE.length]!;
}

function smoothSvgPath(coords: Array<{ x: number; y: number }>, tension = 0.2): string {
  if (!coords.length) return "";
  if (coords.length === 1) return `M ${coords[0]!.x.toFixed(1)} ${coords[0]!.y.toFixed(1)}`;
  const parts = [`M ${coords[0]!.x.toFixed(1)} ${coords[0]!.y.toFixed(1)}`];
  for (let i = 0; i < coords.length - 1; i += 1) {
    const p0 = coords[Math.max(0, i - 1)]!;
    const p1 = coords[i]!;
    const p2 = coords[i + 1]!;
    const p3 = coords[Math.min(coords.length - 1, i + 2)]!;
    const cp1x = p1.x + (p2.x - p0.x) * tension;
    const cp1y = p1.y + (p2.y - p0.y) * tension;
    const cp2x = p2.x - (p3.x - p1.x) * tension;
    const cp2y = p2.y - (p3.y - p1.y) * tension;
    parts.push(`C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`);
  }
  return parts.join(" ");
}

function seriesSegments(coords: Array<{ x: number; y: number } | null>): Array<Array<{ x: number; y: number }>> {
  const result: Array<Array<{ x: number; y: number }>> = [];
  let current: Array<{ x: number; y: number }> = [];
  for (const pt of coords) {
    if (pt) current.push(pt);
    else if (current.length) { result.push(current); current = []; }
  }
  if (current.length) result.push(current);
  return result;
}

function columns(chart: Chart) {
  if (chart.series?.length) {
    return [chart.dimension ?? "日期", ...chart.series.map(s => `${s.label}${s.unit ? `（${s.unit}）` : ""}`)];
  }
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
  if (match && signIndex > 0) {
    const prefix = value.slice(0, signIndex).trim();
    const rest = value.slice(signIndex).trim();
    const numericText = /[↑↓]/.test(rest) ? rest : `${up ? "↑ " : "↓ "}${rest}`;
    if (prefix) {
      return <span className="cx-change" data-direction={direction}><em>{prefix}</em><b>{numericText}</b></span>;
    }
  }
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
  const rows = chart.series?.length
    ? [header, ...points.map((p, idx) => [p.label, ...chart.series!.map(s => s.values[idx] ?? null)])]
    : header.length === 4 ? [header, ...all.map(p => cells(p,true))]
    : [[header[0], chart.title, "单位"], ...all.map(p => [p.label, p.value, chart.unit ?? "未提供"])];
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
  const rows = chart.series?.length
    ? points.map((p, idx) => [p.label, ...chart.series!.map(s => formatCell(s.values[idx] ?? null))])
    : header.length === 4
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
  const multiSeries = trend && chart.series && chart.series.length >= 2 ? chart.series : null;
  const header = columns(chart);
  const values = points.flatMap(p => p.value === null ? [] : [p.value]);
  const min = Math.min(0,...values), max = Math.max(0,...values);
  const fraction = (n: number) => (n - min) / (max - min || 1);
  const [selected, select] = useState(points.length-1);
  const [chartMode, setChartMode] = useState<"combo" | "smooth">("combo");
  const [activeKeys, setActiveKeys] = useState<string[]>(() => multiSeries ? multiSeries.map(s => s.key) : []);
  const uid = useId().replace(/:/g, "");
  const barGradId = `cx-bar-grad-${uid}`;
  const areaTealId = `cx-area-teal-${uid}`;
  const areaForestId = `cx-area-forest-${uid}`;
  const safeSelected = selected >= 0 && selected < points.length ? selected : Math.max(0, points.length - 1);
  const focus = points[safeSelected] ?? points[0];
  const toggleSeries = (key: string) => setActiveKeys(cur =>
    cur.includes(key) ? (cur.length === 1 ? cur : cur.filter(k => k !== key)) : [...cur, key],
  );

  // Unified TERUISI combo / smooth SVG coordinates (viewBox 640 x 216)
  const plotLeft = 36, plotRight = 616, plotTop = 22, plotBottom = 178;
  const plotW = plotRight - plotLeft, plotH = plotBottom - plotTop;
  const slotW = plotW / Math.max(1, points.length);
  const effectiveSeries = multiSeries
    ? multiSeries.filter(s => activeKeys.includes(s.key))
    : null;
  const barSeries = effectiveSeries && chartMode === "combo"
    ? (effectiveSeries.find(s => s.kind === "bar") ?? effectiveSeries[0])
    : null;
  const xAt = (i: number) => points.length <= 1
    ? (plotLeft + plotRight) / 2
    : barSeries
      ? plotLeft + slotW * (i + 0.5)
      : plotLeft + (plotW * i) / (points.length - 1);
  const labelStep = Math.max(1, Math.ceil(points.length / 7));

  const singleCoords = points.map((p, i) => p.value === null ? null : {
    x: xAt(i),
    y: plotBottom - fraction(p.value) * plotH,
  });
  const singleSegs = seriesSegments(singleCoords);
  const missing = points.length - values.length;

  return <figure className="cx-plot">
    <figcaption className="cx-plot-head">
      <div className="cx-plot-title">
        <strong>{chart.title}</strong>
        <span>{multiSeries ? `共 ${points.length} 个数据点 · 可单独或组合查看` : `单位 · ${chart.unit ?? "未提供"}`}</span>
      </div>
      {multiSeries && <div className="cx-plot-controls">
        <div className="cx-series-toggles" role="group" aria-label="趋势指标选择">
          {multiSeries.map((s, idx) => {
            const st = seriesStyle(s, idx);
            const on = activeKeys.includes(s.key);
            return <button key={s.key} type="button" className={on ? "active" : ""} aria-pressed={on} onClick={() => toggleSeries(s.key)}>
              <i style={{ background: st.color }} />{s.label}
            </button>;
          })}
        </div>
        <div className="cx-mode-toggles" role="group" aria-label="图表样式切换">
          <button type="button" className={chartMode === "combo" ? "active" : ""} aria-pressed={chartMode === "combo"} onClick={() => setChartMode("combo")}>柱折组合</button>
          <button type="button" className={chartMode === "smooth" ? "active" : ""} aria-pressed={chartMode === "smooth"} onClick={() => setChartMode("smooth")}>平滑曲线</button>
        </div>
      </div>}
    </figcaption>
    {!multiSeries && missing > 0 && <small>{missing} 项缺测，未按零值计算</small>}
    {(!multiSeries && values.length < 2) || (multiSeries && points.length < 2) ? <small>有效数据不足两项，仅展示明细。</small> : trend ? <>
      <svg viewBox="0 0 640 216" role="img" aria-label={chart.title + "，各点数值见明细"}>
        <defs>
          <linearGradient id={barGradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#4d7f62" />
            <stop offset="100%" stopColor="#396149" />
          </linearGradient>
          <linearGradient id={areaTealId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#2d8a7e" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#2d8a7e" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={areaForestId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#396149" stopOpacity="0.16" />
            <stop offset="100%" stopColor="#396149" stopOpacity="0" />
          </linearGradient>
        </defs>
        {[0, 0.25, 0.5, 0.75, 1].map((ratio, idx) => {
          const gy = plotTop + plotH * ratio;
          return <line key={idx} x1={plotLeft} x2={plotRight} y1={gy} y2={gy} stroke="#e4eae6" strokeDasharray="3 4" />;
        })}
        {/* Active vertical hover band + crosshair */}
        <rect x={xAt(safeSelected) - Math.max(12, Math.min(26, slotW / 2))} y={plotTop - 4}
          width={Math.max(24, Math.min(52, slotW))} height={plotH + 8} fill="rgba(57, 97, 73, 0.065)" rx="4" />
        <line x1={xAt(safeSelected)} x2={xAt(safeSelected)} y1={plotTop} y2={plotBottom} stroke="#abc4b4" strokeDasharray="4 3" strokeWidth="1.2" />

        {multiSeries && effectiveSeries ? <>
          {/* Primary bar series in combo mode */}
          {barSeries && (() => {
            const vals = barSeries.values.filter((v): v is number => v !== null);
            const sMin = Math.min(0, ...vals), sMax = Math.max(0, ...vals) * 1.08;
            const sSpan = sMax - sMin || 1;
            const barW = Math.max(8, Math.min(26, slotW * 0.52));
            return barSeries.values.map((v, i) => {
              if (v === null) return null;
              const h = Math.max(2, ((v - sMin) / sSpan) * plotH);
              const y = plotBottom - h;
              const isAct = i === safeSelected;
              return <rect key={i} x={xAt(i) - barW / 2} y={y} width={barW} height={h} rx="4"
                fill={`url(#${barGradId})`} opacity={isAct ? 0.96 : 0.84} />;
            });
          })()}
          {/* Smooth curve & dashed series */}
          {effectiveSeries.filter(s => s !== barSeries).map((s, lineIdx) => {
            const origIdx = multiSeries.indexOf(s);
            const st = seriesStyle(s, origIdx);
            const vals = s.values.filter((v): v is number => v !== null);
            const sMin = Math.min(0, ...vals), sMax = Math.max(0, ...vals) * 1.08;
            const sSpan = sMax - sMin || 1;
            const coords = s.values.map((v, i) => v === null ? null : {
              x: xAt(i),
              y: plotBottom - ((v - sMin) / sSpan) * plotH,
            });
            const segs = seriesSegments(coords);
            const isDashed = s.kind === "dashed" || (lineIdx > 0 && /毛利|率|margin|rate/i.test(s.key + s.label));
            return <g key={s.key}>
              {lineIdx === 0 && segs.map((seg, si) => seg.length >= 2 && (
                <path key={`a-${si}`}
                  d={`${smoothSvgPath(seg)} L ${seg.at(-1)!.x.toFixed(1)} ${plotBottom} L ${seg[0]!.x.toFixed(1)} ${plotBottom} Z`}
                  fill={st.color === "#2d8a7e" ? `url(#${areaTealId})` : `url(#${areaForestId})`} />
              ))}
              {segs.map((seg, si) => seg.length >= 2 && (
                <path key={`p-${si}`} d={smoothSvgPath(seg)} fill="none" stroke={st.color}
                  strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"
                  strokeDasharray={isDashed ? "6 4" : undefined} />
              ))}
              {coords.map((pt, i) => pt && <g key={i}>
                {i === safeSelected && <circle cx={pt.x} cy={pt.y} r="8.5" fill={`rgba(${st.areaRgb}, 0.22)`} />}
                <circle cx={pt.x} cy={pt.y} r={i === safeSelected ? 4.8 : 3.2} fill="#ffffff" stroke={st.color} strokeWidth={i === safeSelected ? 2.4 : 2} />
              </g>)}
            </g>;
          })}
        </> : <>
          {/* Single-series smooth forest-green curve */}
          {singleSegs.map((seg, si) => seg.length >= 2 && (
            <path key={`a-${si}`}
              d={`${smoothSvgPath(seg)} L ${seg.at(-1)!.x.toFixed(1)} ${plotBottom} L ${seg[0]!.x.toFixed(1)} ${plotBottom} Z`}
              fill={`url(#${areaForestId})`} />
          ))}
          {singleSegs.map((seg, si) => seg.length >= 2 && (
            <path key={`p-${si}`} d={smoothSvgPath(seg)} fill="none" stroke="#396149" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
          ))}
          {singleCoords.map((pt, i) => pt && <g key={i}>
            {i === safeSelected && <circle cx={pt.x} cy={pt.y} r="8.5" fill="rgba(57, 97, 73, 0.2)" />}
            <circle cx={pt.x} cy={pt.y} r={i === safeSelected ? 4.8 : 3.3} fill="#ffffff" stroke="#396149" strokeWidth={i === safeSelected ? 2.4 : 2} />
          </g>)}
        </>}

        {/* X-axis labels */}
        {points.map((p, i) => (i % labelStep === 0 || i === points.length - 1) && (
          <text key={`x-${i}`} x={xAt(i)} y={plotBottom + 24} textAnchor="middle" fill="#6e7e74" fontSize="11.5">{p.label}</text>
        ))}

        {/* Transparent hover hit targets */}
        {points.map((p, i) => (
          <rect key={`hit-${i}`} x={xAt(i) - slotW / 2} y={plotTop - 6} width={Math.max(14, slotW)} height={plotH + 34}
            fill="transparent" style={{ cursor: "pointer" }} onMouseEnter={() => select(i)} onClick={() => select(i)}>
            <title>{`${p.label}${multiSeries ? " · " + multiSeries.map(s => `${s.label} ${display(s.values[i] ?? null)}${s.unit ?? ""}`).join(" / ") : ` · ${display(p.value)}${chart.unit ?? ""}`}`}</title>
          </rect>
        ))}
      </svg>

      {multiSeries ? (
        <div className="cx-combo-focus" aria-live="polite">
          <small>{focus.label} 对应数据</small>
          <div className="cx-combo-focus-items">
            {multiSeries.map((s, idx) => {
              const st = seriesStyle(s, idx);
              const val = s.values[safeSelected] ?? null;
              return <div key={s.key} className={activeKeys.includes(s.key) ? "" : "is-muted"}>
                <span><i style={{ background: st.color }} />{s.label}</span>
                <strong>{display(val)}{val !== null && s.unit ? ` ${s.unit}` : ""}</strong>
              </div>;
            })}
          </div>
        </div>
      ) : (
        <div className="cx-axis">
          <span>{points[0].label}</span>
          <strong aria-live="polite">{focus.label} · {display(focus.value)}{focus.value !== null && chart.unit ? ` ${chart.unit}` : ""}</strong>
          <span>{points.at(-1)!.label}</span>
        </div>
      )}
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
          {multiSeries
            ? <><td>{p.label}</td>{multiSeries.map(s => <td key={s.key}>{display(s.values[i] ?? null)}</td>)}</>
            : <Row point={p} comparison={header.length === 4}/>}
        </tr>)}</tbody>
        {!multiSeries && chart.total && <tfoot><tr><Row point={chart.total} comparison={header.length === 4}/></tr></tfoot>}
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
    {!!data.metrics.length && <div className="cx-metrics" data-count={data.metrics.length}>{data.metrics.map((m,i) => {
      const delta = m.value !== null ? splitMetricChanges(m) : {};
      const accent = metricAccent(m.label, i);
      return <div key={i} style={{ ["--cx-accent" as string]: accent.color, ["--cx-accent-tint" as string]: accent.tint }}>
        <div className="cx-metric-head">
          <i className="cx-metric-dot" aria-hidden="true" />
          <span className="cx-metric-label">{m.label}</span>
        </div>
        <strong>{displayMetric(m.value, m.unit)}{m.unit && m.value !== null && <small>{m.unit}</small>}</strong>
        {(delta.bottom || delta.top) && <div className="cx-metric-sub">
          {delta.bottom && <Change value={delta.bottom}/>}
          {delta.top && <Change value={delta.top}/>}
        </div>}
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
