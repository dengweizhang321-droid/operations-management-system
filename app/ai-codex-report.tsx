"use client";

import { useEffect, useMemo, useRef, useState } from "react";

type Cell = number | string | null;
type Report = {
  title: string; source: string; asOf: string; scope: string; summary: string;
  columns: string[]; rows: Cell[][]; notes?: string[];
  chart?: { kind: "bar" | "line"; x: number; y: number; reference?: number };
};

/** This marker is not a trust boundary. Parse only the bounded JSON payload.
 * Never attach, parse as DOM, execute or grant downloads to the original HTML. */
export function readReport(raw: string): Report | null {
  const tag = '<script type="application/json" id="codex-report-v1">';
  const index = raw.indexOf(tag);
  if (index < 0 || index !== raw.lastIndexOf(tag)) return null;
  const end = raw.indexOf("</script><title>", index + tag.length);
  const cellsTag = "<script>const cells=";
  const cellsStart = raw.indexOf(cellsTag, end);
  const cellsEnd = raw.indexOf(";\n", cellsStart);
  if (!raw.startsWith('<!doctype html><html lang="zh-CN"><meta charset="utf-8">') ||
      !raw.endsWith("</script></html>") || !raw.startsWith("</style>", index - 8) ||
      end < 0 || end - index > 12 * 1024 * 1024 || cellsStart < 0 || cellsEnd < 0 ||
      raw.indexOf("<script") !== index || raw.indexOf("<script", end) !== cellsStart ||
      raw.lastIndexOf("<script") !== cellsStart) return null;
  const validText = (s: unknown, max: number) => typeof s === "string" && s.length <= max && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(s);
  try {
    const d = JSON.parse(raw.slice(index + tag.length, end));
    if (!d || (d.version != null && d.version !== 1) || !["title","source","asOf","summary","scope"].every(k => validText(d[k],600) && d[k].trim())) return null;
    const {columns, rows, notes, chart} = d;
    if (!Array.isArray(columns) || !columns.length || columns.length > 128 || new Set(columns).size !== columns.length ||
        !columns.every(c => validText(c,120) && c.trim()) || !Array.isArray(rows) || !rows.length || rows.length * columns.length > 30000) return null;
    if (!rows.every(row => Array.isArray(row) && row.length === columns.length &&
      row.every(v => v === null || (Number.isFinite(v) && Math.abs(v) < 1e15) || validText(v,4096)))) return null;
    if (notes != null && (!Array.isArray(notes) || notes.length > 20 || !notes.every(s => validText(s,400)))) return null;
    if (chart != null && (rows.length > 100 || !["bar","line"].includes(chart.kind) || chart.x === chart.y ||
      ![chart.x,chart.y].every(i => Number.isInteger(i) && i >= 0 && i < columns.length) ||
      !rows.every(row => row[chart.x] != null && Number.isFinite(row[chart.y])))) return null;
    // office.py includes the same data twice. Check the export copy as
    // JSON too, without interpreting the surrounding script or HTML.
    const exported = JSON.parse(raw.slice(cellsStart + cellsTag.length, cellsEnd));
    if (!Array.isArray(exported) || exported.length !== rows.length + 1 ||
      !exported.every((row, i) => Array.isArray(row) && row.length === columns.length &&
        row.every((v, j) => v === templateCell(i ? rows[i - 1][j] : columns[j])))) return null;
    return { title: d.title, source: d.source, asOf: d.asOf, summary: d.summary, scope: d.scope,
      rows, columns, notes, chart: chart && {kind:chart.kind, x:chart.x, y:chart.y} };
  } catch { return null; }
}

function templateCell(v: Cell) {
  return typeof v === "string" && (/^\s*[=+@\-＝＋＠－]/.test(v) || /^[\t\n\r]/.test(v)) ? "'" + v : v;
}

function exportCsv(data: Cell[][]) {
  const quote = (v: Cell) => {
    const s = String(v ?? "");
    const safe = typeof v === "string" && (/^[\s\u200b-\u200f\u202a-\u202e\u2060-\u2069]*[=+@\-＝＋＠－]/.test(s) || /^[\t\n\r]/.test(s)) ? "'" + s : s;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  const body = data.map(row => row.map(quote).join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob(["\uFEFF",body],{type:"text/csv;charset=utf-8"}));
  const a = document.createElement("a");
  a.href = url; a.download = "筛选明细.csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function ReportPlot({ chart, columns, rows }: { chart: NonNullable<Report["chart"]>; columns: string[]; rows: Cell[][] }) {
  const values = rows.map(row => Number(row[chart.y]));
  const reference = chart.reference != null && rows.every(r => Number.isFinite(r[chart.reference!]))
    ? rows.map(r => Number(r[chart.reference!])) : [];
  const min = Math.min(0, ...values, ...reference), max = Math.max(0, ...values, ...reference);
  const step = 620 / rows.length;
  const x = (i: number) => 65 + (i + 0.5) * step;
  const y = (n: number) => 154 - (n - min) / (max - min || 1) * 136;
  const line = chart.kind === "line";
  return <figure>
    <figcaption>{columns[chart.y]} · {line ? "折线图" : "柱状图"}
      {reference.length>0 && " · 虚线为去年同期"}</figcaption>
    <svg viewBox="0 0 720 190" role="img" aria-label={columns[chart.y] + "，数值见下方明细"}>
      <line x1={65} x2={685} y1={y(0)} y2={y(0)} stroke="currentColor" opacity=".4"/>
      {Array.from(new Set([max, 0, min])).map(n => <text key={n} x={58} y={y(n)+4} textAnchor="end">
        {String(Number(n.toPrecision(4)))}
      </text>)}
      {reference.length>0 && <polyline stroke="#b27730" strokeDasharray="5 4" fill="none" strokeWidth={2}
        points={reference.map((n,i) => x(i) + "," + y(n)).join(" ")}/>}
      {line && <polyline stroke="currentColor" fill="none" strokeWidth={2}
        points={values.map((n,i) => x(i) + "," + y(n)).join(" ")}/>}
      {values.map((n,i) => <g key={i}>
        <title>{String(rows[i][chart.x])} · {n}</title>
        {line ? <circle cx={x(i)} cy={y(n)} r={3}/> :
          <rect x={x(i) - Math.min(35, step * .3)} width={Math.min(70, step * .6)}
            y={Math.min(y(n), y(0))} height={Math.abs(y(n)-y(0))} rx={2}/>}
        {i % Math.ceil(rows.length / 6) === 0 && <text x={x(i)} y={177} textAnchor="middle">
          {Array.from(String(rows[i][chart.x])).slice(line && /^\d{4}-\d\d-\d\d$/.test(String(rows[i][chart.x])) ? 5 : 0).slice(0,7).join("")}
        </text>}
      </g>)}
    </svg>
  </figure>;
}

export function CodexReport({report, source, fileId, sha256, onDenied}: {
  report: Report; source: string; fileId: string; sha256: string; onDenied?: () => void;
}) {
  const request = useRef<AbortController | null>(null);
  const [exporting, setExporting] = useState(false);
  const [problem, setProblem] = useState("");
  useEffect(() => () => { request.current?.abort(); request.current = null; }, []);
  async function exportFiltered() {
    if (request.current || !rows.length) return;
    const controller = new AbortController();
    request.current = controller;
    const timeout = setTimeout(() => controller.abort(), 15_000);
    setProblem(""); setExporting(true);
    try {
      // Fetch only current metadata. Never accept an export command or URL from the uploaded HTML.
      const response = await fetch("/api/ai/pi/files/" + encodeURIComponent(fileId), {
        signal: controller.signal, cache: "no-store", redirect: "error",
      });
      if (controller.signal.aborted) throw Error();
      if ([401,403,404].includes(response.status)) { onDenied?.(); return; }
      if (!response.ok) throw Error();
      const {file} = await response.json();
      if (controller.signal.aborted || file?.id !== fileId || file.sha256 !== sha256 ||
          file.validationStatus !== "passed" || file.mimeType !== "text/html") throw Error();
      exportCsv([columns, ...rows]);
    } catch {
      if (request.current === controller) setProblem("无法核对当前文件和权限，未导出。请重新打开文件。");
    } finally {
      clearTimeout(timeout);
      if (request.current === controller) { request.current = null; setExporting(false); }
    }
  }
  const [raw, setRaw] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const rows = useMemo(() => {
    const key = query.trim().toLocaleLowerCase();
    return key ? report.rows.filter(row => row.some(v => String(v ?? "").toLocaleLowerCase().includes(key))) : report.rows;
  }, [report,query]);
  const {chart, columns} = report;
  return <div className="cx-report">
    <button className="ai-workbench-text" type="button" disabled={exporting} onClick={() => setRaw(!raw)}>{raw ? "查看看板" : "查看源码"}</button>
    {raw ? <pre>{source}</pre> : <>
      <small>仅按结构化数据重绘，未运行文件脚本。</small>
      <h3>{report.title}</h3><p>{report.summary}</p>
      <p>来源　{report.source}　截至 {report.asOf}　{report.scope}</p>
      <div className="cx-preview-toolbar">
        <input type="search" disabled={exporting} aria-label="按关键词筛选明细" placeholder="按关键词筛选明细" maxLength={120} value={query} onChange={e => {setPage(0);setQuery(e.target.value);}}/>
        <button className="ai-workbench-text" type="button" disabled={!rows.length || exporting} onClick={() => void exportFiltered()}>
          {exporting ? "核对文件权限…" : "导出筛选结果"}</button>
        {problem && <span role="alert">{problem}</span>}
      </div>
      {chart && rows.length > 0 && <ReportPlot chart={chart} columns={columns} rows={rows}/>}
      <div className="cx-preview-toolbar">
        {rows.length} / {report.rows.length} 条
        <button type="button" className="ai-workbench-text" disabled={page <= 0} onClick={() => setPage(n => n - 1)}>上一页</button>
        第 {page+1} 页
        <button type="button" className="ai-workbench-text" disabled={(page+1)*50 >= rows.length} onClick={() => setPage(n => n + 1)}>下一页</button>
      </div>
      <div className="cx-table-wrap"><table data-column-filter-scope="none"><thead><tr>{columns.map((col,i) => <th key={i}>{col}</th>)}</tr></thead>
        <tbody>{rows.slice(page*50,page*50+50).map((row,i)=><tr key={i}>{row.map((cell,j)=><td key={j}>{cell ?? "—"}</td>)}</tr>)}</tbody>
      </table></div>
      {report.notes?.map((note,i)=><p key={i}>{note}</p>)}
    </>}
  </div>;
}
