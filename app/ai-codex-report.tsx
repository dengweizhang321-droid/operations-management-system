"use client";

import { useMemo, useState } from "react";
import { renderAnalysis } from "./ai-codex-analysis";

type Cell = number | string | null;
type Report = {
  title: string; source: string; asOf: string; scope: string; summary: string;
  columns: string[]; rows: Cell[][]; notes?: string[];
  chart?: { kind: "bar" | "line"; x: number; y: number };
};

/** This marker is not a trust boundary. Parse only the bounded JSON payload.
 * Never attach, parse as DOM, execute or grant downloads to the original HTML. */
export function readReport(raw: string): Report | null {
  const tag = '<script type="application/json" id="codex-report-v1">';
  const index = raw.indexOf(tag);
  if (index < 0 || index !== raw.lastIndexOf(tag)) return null;
  const end = raw.indexOf("</script>", index + tag.length);
  if (end < 0 || end - index > 12 * 1024 * 1024) return null;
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
    return d;
  } catch { return null; }
}

function exportCsv(data: Cell[][]) {
  const quote = (v: Cell) => {
    const s = String(v ?? "");
    const safe = typeof v === "string" && (/^\s*[=+@\-＝＋＠－]/.test(s) || /^[\t\n\r]/.test(s)) ? "'" + s : s;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  const body = data.map(row => row.map(quote).join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob(["\uFEFF",body],{type:"text/csv;charset=utf-8"}));
  const a = document.createElement("a");
  a.href = url; a.download = "筛选明细.csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export function CodexReport({report, source}: {report: Report; source: string}) {
  const [raw, setRaw] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const rows = useMemo(() => {
    const key = query.trim().toLocaleLowerCase();
    return key ? report.rows.filter(row => row.some(v => String(v ?? "").toLocaleLowerCase().includes(key))) : report.rows;
  }, [report,query]);
  const {chart, columns} = report;
  const plot = !raw && chart && rows.length >= 2 && renderAnalysis(JSON.stringify({
    metrics: [], chart: {
      type: chart.kind === "line" ? "trend" : "rank",
      title: columns[chart.y],
      points: rows.map(r => ({label:String(r[chart.x]), value:r[chart.y]})),
    },
  }));
  return <div className="cx-report">
    <button className="ai-workbench-text" type="button" onClick={() => setRaw(!raw)}>{raw ? "查看看板" : "查看源码"}</button>
    {raw ? <pre>{source}</pre> : <>
      <small>仅按结构化数据重绘，未运行文件脚本。</small>
      <h3>{report.title}</h3><p>{report.summary}</p>
      <p>来源　{report.source}　截至 {report.asOf}　{report.scope}</p>
      <div className="cx-search">
        <input type="search" aria-label="按关键词筛选明细" placeholder="按关键词筛选明细" maxLength={120} value={query} onChange={e => {setPage(0);setQuery(e.target.value);}}/>
        <button className="ai-workbench-text" type="button" disabled={!rows.length} onClick={() => exportCsv([columns,...rows])}>导出筛选结果</button>
      </div>
      {plot}
      <div className="cx-file-actions">
        {rows.length} / {report.rows.length} 条
        <button type="button" className="ai-workbench-text" disabled={page <= 0} onClick={() => setPage(n => n - 1)}>上一页</button>
        第 {page+1} 页
        <button type="button" className="ai-workbench-text" disabled={(page+1)*50 >= rows.length} onClick={() => setPage(n => n + 1)}>下一页</button>
      </div>
      <div><table data-column-filter-scope="none"><thead><tr>{columns.map((col,i) => <th key={i}>{col}</th>)}</tr></thead>
        <tbody>{rows.slice(page*50,page*50+50).map((row,i)=><tr key={i}>{row.map((cell,j)=><td key={j}>{cell ?? "—"}</td>)}</tr>)}</tbody>
      </table></div>
      {report.notes?.map((note,i)=><p key={i}>{note}</p>)}
    </>}
  </div>;
}
