"use client";

import { useMemo, useState } from "react";
import { AnimatedBarTrendChart, type BarTrendItem } from "./ui/charts/AnimatedBarTrendChart";
import { InteractiveDonutChart, type DonutSlice } from "./ui/charts/InteractiveDonutChart";
import { chartColorAt } from "./ui/charts/chart-utils";
import AiMarkdown from "./ai-markdown";

export type CanvasArtifactCell = string | number | boolean | null;
export type CanvasTableArtifact = {
  id: string;
  title: string;
  sourceTool: string;
  columns: string[];
  rows: CanvasArtifactCell[][];
  rowCount: number;
  truncated: boolean;
  fileName: string;
  downloadUrl: string;
};

export type CanvasPayload =
  | { kind: "report"; title: string; content: string; createdAt?: string }
  | { kind: "table"; artifact: CanvasTableArtifact };

function toNumber(cell: CanvasArtifactCell | undefined): number | null {
  if (typeof cell === "number" && Number.isFinite(cell)) return cell;
  if (typeof cell === "string") {
    const cleaned = cell.replace(/[,¥￥%\s元万件单]/g, "");
    if (!cleaned) return null;
    const parsed = Number(cleaned);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function formatNum(value: number): string {
  const abs = Math.abs(value);
  if (abs >= 10000) return `${(value / 10000).toFixed(2)}万`;
  if (Number.isInteger(value)) return value.toLocaleString("zh-CN");
  return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function downloadBlob(content: string, fileName: string, mimeType: string) {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = fileName;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export default function AiArtifactCanvas({
  payload,
  onClose,
}: {
  payload: CanvasPayload;
  onClose: () => void;
}) {
  const [viewMode, setViewMode] = useState<"table" | "bar" | "donut">("bar");
  const [selectedMetricIndex, setSelectedMetricIndex] = useState<number>(-1);
  const [copied, setCopied] = useState(false);

  const tableAnalysis = useMemo(() => {
    if (payload.kind !== "table") return null;
    const { columns, rows } = payload.artifact;
    const numericCols: number[] = [];
    let labelCol = 0;
    for (let colIdx = 0; colIdx < columns.length; colIdx += 1) {
      let numCount = 0;
      let nonEmpty = 0;
      for (const row of rows.slice(0, 50)) {
        const val = row[colIdx];
        if (val !== null && val !== undefined && val !== "") {
          nonEmpty += 1;
          if (toNumber(val) !== null) numCount += 1;
        }
      }
      if (nonEmpty > 0 && numCount / nonEmpty >= 0.7) {
        numericCols.push(colIdx);
      }
    }
    for (let colIdx = 0; colIdx < columns.length; colIdx += 1) {
      if (!numericCols.includes(colIdx)) {
        labelCol = colIdx;
        break;
      }
    }
    const metricCol = selectedMetricIndex >= 0 && numericCols.includes(selectedMetricIndex)
      ? selectedMetricIndex
      : (numericCols[0] ?? -1);
    const barItems: BarTrendItem[] = [];
    const donutSlices: DonutSlice[] = [];
    if (metricCol >= 0) {
      const sample = rows.slice(0, 24);
      let positiveTotal = 0;
      sample.forEach((row, index) => {
        const num = toNumber(row[metricCol]);
        if (num === null) return;
        const label = String(row[labelCol] ?? `第${index + 1}项`).slice(0, 22);
        barItems.push({
          key: `${label}-${index}`,
          label,
          value: num,
          tooltipTitle: label,
          tooltipValue: formatNum(num),
        });
        if (num > 0) positiveTotal += num;
      });
      sample.slice(0, 10).forEach((row, index) => {
        const num = toNumber(row[metricCol]);
        if (num === null || num <= 0) return;
        const label = String(row[labelCol] ?? `第${index + 1}项`).slice(0, 18);
        const pct = positiveTotal > 0 ? `${((num / positiveTotal) * 100).toFixed(1)}%` : "";
        donutSlices.push({
          key: `${label}-${index}`,
          label,
          value: num,
          color: chartColorAt(index),
          centerValue: formatNum(num),
          centerSublabel: label,
          centerBadge: pct,
          tooltip: `${label}：${formatNum(num)}（${pct}）`,
        });
      });
    }
    return { numericCols, labelCol, metricCol, barItems, donutSlices };
  }, [payload, selectedMetricIndex]);

  const effectiveMode = payload.kind === "table" && tableAnalysis && tableAnalysis.barItems.length > 0
    ? viewMode
    : "table";

  const copyReport = async () => {
    if (payload.kind !== "report") return;
    try {
      await navigator.clipboard.writeText(payload.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* ignore */ }
  };

  const exportReportHtml = () => {
    if (payload.kind !== "report") return;
    const title = payload.title || "AI 分析报告";
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>${escapeHtml(title)}</title><style>body{margin:0;padding:32px;background:#f7f9f7;color:#1e2f26;font:14px/1.75 system-ui,"Microsoft YaHei",sans-serif}article{max-width:880px;margin:0 auto;background:#fff;border:1px solid #d7e2da;border-radius:14px;padding:28px 34px;box-shadow:0 8px 24px rgba(31,58,44,.06)}h1{margin:0 0 8px;color:#1f4331;font-size:20px}small{color:#65786c;display:block;margin-bottom:20px}pre{white-space:pre-wrap;word-break:break-word;background:#f4f7f5;padding:16px;border-radius:10px;border:1px solid #dce6df;font-family:inherit}</style></head><body><article><h1>${escapeHtml(title)}</h1><small>由运营管理系统 AI 助理导出 · 请结合来源与统计口径复核</small><pre>${escapeHtml(payload.content)}</pre></article></body></html>`;
    downloadBlob(html, `${title.replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40)}.html`, "text/html; charset=utf-8");
  };

  return (
    <aside className="ai-artifact-canvas" role="complementary" aria-label="AI 产物与报告画布">
      <header className="ai-canvas-header">
        <div className="ai-canvas-title-wrap">
          <span className="ai-canvas-badge">{payload.kind === "table" ? "数据产物" : "报告画布"}</span>
          <strong>{payload.kind === "table" ? payload.artifact.title : payload.title}</strong>
        </div>
        <div className="ai-canvas-actions">
          {payload.kind === "report" ? (
            <>
              <button type="button" className="ai-workbench-text" onClick={() => void copyReport()}>{copied ? "已复制" : "复制"}</button>
              <button type="button" className="ai-workbench-text" onClick={() => downloadBlob(payload.content, `${(payload.title || "报告").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40)}.md`, "text/markdown; charset=utf-8")}>导出 MD</button>
              <button type="button" className="ai-workbench-text" onClick={exportReportHtml}>导出 HTML</button>
            </>
          ) : (
            <a className="ai-workbench-text" href={payload.artifact.downloadUrl} download={payload.artifact.fileName}>下载 CSV</a>
          )}
          <button type="button" className="ai-workbench-icon" aria-label="关闭画布" title="关闭画布" onClick={onClose}>×</button>
        </div>
      </header>

      {payload.kind === "table" && tableAnalysis && (
        <div className="ai-canvas-toolbar">
          <div className="ai-canvas-tabs" role="tablist" aria-label="产物视图切换">
            <button type="button" role="tab" aria-selected={effectiveMode === "bar"} disabled={!tableAnalysis.barItems.length} onClick={() => setViewMode("bar")}>趋势/对比图</button>
            <button type="button" role="tab" aria-selected={effectiveMode === "donut"} disabled={!tableAnalysis.donutSlices.length} onClick={() => setViewMode("donut")}>占比分布</button>
            <button type="button" role="tab" aria-selected={effectiveMode === "table"} onClick={() => setViewMode("table")}>明细表</button>
          </div>
          {tableAnalysis.numericCols.length > 1 && effectiveMode !== "table" && (
            <label className="ai-canvas-metric-select">
              <span>指标</span>
              <select
                value={tableAnalysis.metricCol}
                onChange={(e) => setSelectedMetricIndex(Number(e.target.value))}
              >
                {tableAnalysis.numericCols.map((colIdx) => (
                  <option key={colIdx} value={colIdx}>{payload.artifact.columns[colIdx]}</option>
                ))}
              </select>
            </label>
          )}
        </div>
      )}

      <div className="ai-canvas-body">
        {payload.kind === "report" ? (
          <div className="ai-canvas-report">
            <AiMarkdown content={payload.content} />
          </div>
        ) : effectiveMode === "bar" && tableAnalysis && tableAnalysis.barItems.length > 0 ? (
          <div className="ai-canvas-chart-card">
            <p className="ai-canvas-meta">
              指标：{payload.artifact.columns[tableAnalysis.metricCol]} · 展示前 {tableAnalysis.barItems.length} 项（共 {payload.artifact.rowCount} 行{payload.artifact.truncated ? "，已截断" : ""}）
            </p>
            <AnimatedBarTrendChart
              items={tableAnalysis.barItems}
              ariaLabel={`${payload.artifact.title} 柱状趋势图`}
              seriesLabel={payload.artifact.columns[tableAnalysis.metricCol] ?? "数值"}
              height={240}
              formatAxisValue={formatNum}
            />
          </div>
        ) : effectiveMode === "donut" && tableAnalysis && tableAnalysis.donutSlices.length > 0 ? (
          <div className="ai-canvas-chart-card ai-canvas-donut-wrap">
            <p className="ai-canvas-meta">
              指标：{payload.artifact.columns[tableAnalysis.metricCol]} · 正向 Top {tableAnalysis.donutSlices.length} 占比分布
            </p>
            <InteractiveDonutChart
              slices={tableAnalysis.donutSlices}
              size={208}
              strokeWidth={28}
              defaultCenterValue={formatNum(tableAnalysis.donutSlices.reduce((sum, s) => sum + s.value, 0))}
              defaultCenterLabel={payload.artifact.columns[tableAnalysis.metricCol] ?? "合计"}
              ariaLabel={`${payload.artifact.title} 占比环形图`}
            />
            <ul className="ai-canvas-legend">
              {tableAnalysis.donutSlices.map((slice) => (
                <li key={slice.key}>
                  <i style={{ background: slice.color }} aria-hidden="true" />
                  <span>{slice.label}</span>
                  <strong>{slice.centerValue}</strong>
                  <small>{slice.centerBadge}</small>
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <div className="ai-canvas-table-wrap">
            <p className="ai-canvas-meta">来源工具：{payload.artifact.sourceTool} · 展示 {payload.artifact.rows.length}/{payload.artifact.rowCount} 行{payload.artifact.truncated ? " · 已截断" : ""}</p>
            <div className="ai-artifact-table-wrap">
              <table>
                <thead>
                  <tr>{payload.artifact.columns.map((col) => <th key={col} scope="col">{col}</th>)}</tr>
                </thead>
                <tbody>
                  {payload.artifact.rows.map((row, rIdx) => (
                    <tr key={rIdx}>{payload.artifact.columns.map((_, cIdx) => <td key={cIdx}>{row[cIdx] == null ? "—" : String(row[cIdx])}</td>)}</tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </aside>
  );
}
