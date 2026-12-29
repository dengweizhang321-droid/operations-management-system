"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { AnimatedBarTrendChart, type BarTrendItem } from "./ui/charts/AnimatedBarTrendChart";
import { InteractiveDonutChart, type DonutSlice } from "./ui/charts/InteractiveDonutChart";
import { chartColorAt } from "./ui/charts/chart-utils";
import AiMarkdown from "./ai-markdown";
import type { AnalysisOptions } from "./ai-codex-analysis";
import { renderAnalysisFencesToReadableMarkdown } from "@/lib/ai/codex-analysis";
import {
  applyCanvasPartialPatch,
  extractReportTablesForXlsx,
  GFM_SEPARATOR_RE,
  joinCanvasBlocksToMarkdown,
  parseGfmRow,
  parseMarkdownIntoCanvasBlocks,
  resolveTargetBlockFromInstruction,
  runDeliverablePrecheck,
  type CanvasSectionBlock,
} from "@/lib/ai/canvas-sections";
import type { AiCanvasEditSpec } from "@/lib/ai/model-generation";
import { buildCsvContent, buildExcelWorkbookBytes, isSummaryTableRow, pickChartLabelColumn } from "@/lib/ai/ux-helpers";
import {
  formatArtifactColumnHeader,
  formatArtifactDisplayCell,
  formatArtifactRowSummary,
  formatArtifactToolTitle,
  isCentsColumn,
  isIdentifierColumn,
  isPctColumn,
  isRateColumn,
} from "@/lib/ai/artifact-format";

const REPORT_CANVAS_ANALYSIS: AnalysisOptions = { allowLocalExport: true };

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

const NON_METRIC_COL_RE = /^(?:排名|序号|名次|rank|no\.?|#|id|sku|spu|商品id|商品编码|货品编号|编码|代码|货号|条码|计划id|年份|月份|日期|周次|周期)$/i;
const NON_ADDITIVE_METRIC_RE = /(?:率|占比|份额|roi|roas|均价|客单|单价|天数|周转|指数|排名|同比|环比|增幅|变动|变化)/i;
const YUAN_HEADER_RE = /[（(]元[）)]$/;
const PCT_HEADER_RE = /[（(]%[）)]$/;

function formatCanvasPct(value: number): string {
  return `${value.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%`;
}

export function formatCanvasTableCell(
  rawColumn: string,
  displayHeader: string,
  value: CanvasArtifactCell | undefined,
): string {
  if (isCentsColumn(rawColumn) || isRateColumn(rawColumn) || isPctColumn(rawColumn)) {
    return formatArtifactDisplayCell(rawColumn, value);
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    if (YUAN_HEADER_RE.test(displayHeader.trim())) {
      return value.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (PCT_HEADER_RE.test(displayHeader.trim())) {
      return formatCanvasPct(value);
    }
  }
  return formatArtifactDisplayCell(rawColumn, value);
}

export function parseCanvasNumber(cell: CanvasArtifactCell | undefined): number | null {
  if (typeof cell === "number" && Number.isFinite(cell)) return cell;
  if (typeof cell === "string") {
    const trimmed = cell.trim();
    if (!trimmed) return null;
    const match = /^([+-]?)\s*[¥￥]?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:(亿|万|千))?\s*(?:元|件|单|台|套|笔|人|次|%)?$/.exec(trimmed);
    if (!match) return null;
    const sign = match[1] === "-" ? -1 : 1;
    const rawNum = Number(match[2]!.replaceAll(",", ""));
    if (!Number.isFinite(rawNum)) return null;
    const unit = match[3];
    const multiplier = unit === "亿" ? 1e8 : unit === "万" ? 1e4 : unit === "千" ? 1e3 : 1;
    return sign * rawNum * multiplier;
  }
  return null;
}

const toNumber = parseCanvasNumber;

function formatNum(value: number): string {
  const abs = Math.abs(value);
  if (abs >= 10000) return `${(value / 10000).toFixed(2)}万`;
  if (Number.isInteger(value)) return value.toLocaleString("zh-CN");
  return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function renderInlineMarkdownToHtml(text: string): string {
  return escapeHtml(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*]+)\*/g, "<em>$1</em>");
}

export function renderMarkdownReportBodyHtml(markdown: string): string {
  const lines = renderAnalysisFencesToReadableMarkdown(markdown).replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const trimmed = line.trim();
    if (!trimmed) { i += 1; continue; }
    const fenceOpen = /^(`{3,}|~{3,})[ \t]*([^\n]*)$/.exec(trimmed);
    if (fenceOpen) {
      const fenceChar = fenceOpen[1]![0]!;
      const fenceLen = fenceOpen[1]!.length;
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length) {
        const cur = lines[i] ?? "";
        const curTrim = cur.trim();
        if (curTrim.length >= fenceLen && curTrim === fenceChar.repeat(curTrim.length)) {
          i += 1;
          break;
        }
        codeLines.push(cur);
        i += 1;
      }
      out.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
      continue;
    }
    const heading = /^(#{1,6})\s+(.+)$/.exec(trimmed);
    if (heading) {
      const level = Math.min(6, heading[1]!.length + 1);
      out.push(`<h${level}>${renderInlineMarkdownToHtml(heading[2]!)}</h${level}>`);
      i += 1;
      continue;
    }
    if (trimmed.includes("|") && i + 1 < lines.length && GFM_SEPARATOR_RE.test(lines[i + 1] ?? "")) {
      const headers = parseGfmRow(trimmed);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && (lines[i] ?? "").trim().includes("|")) {
        rows.push(parseGfmRow(lines[i] ?? ""));
        i += 1;
      }
      out.push(
        `<div class="table-wrap"><table><thead><tr>${headers.map(h => `<th>${renderInlineMarkdownToHtml(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(r => `<tr>${headers.map((_, idx) => `<td>${renderInlineMarkdownToHtml(r[idx] ?? "")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`,
      );
      continue;
    }
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i] ?? "")) {
        items.push((lines[i] ?? "").replace(/^\s*[-*+]\s+/, ""));
        i += 1;
      }
      out.push(`<ul>${items.map(it => `<li>${renderInlineMarkdownToHtml(it)}</li>`).join("")}</ul>`);
      continue;
    }
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i] ?? "")) {
        items.push((lines[i] ?? "").replace(/^\s*\d+\.\s+/, ""));
        i += 1;
      }
      out.push(`<ol>${items.map(it => `<li>${renderInlineMarkdownToHtml(it)}</li>`).join("")}</ol>`);
      continue;
    }
    if (trimmed.startsWith(">")) {
      const quotes: string[] = [];
      while (i < lines.length && (lines[i] ?? "").trim().startsWith(">")) {
        quotes.push((lines[i] ?? "").trim().replace(/^>\s?/, ""));
        i += 1;
      }
      out.push(`<blockquote>${quotes.map(renderInlineMarkdownToHtml).join("<br>")}</blockquote>`);
      continue;
    }
    const para: string[] = [trimmed];
    i += 1;
    while (
      i < lines.length
      && (lines[i] ?? "").trim()
      && !/^(?:#{1,6}\s+|[-*+]\s+|\d+\.\s+|>|`{3,}|~{3,})/.test((lines[i] ?? "").trim())
      && !(i + 1 < lines.length && (lines[i] ?? "").includes("|") && GFM_SEPARATOR_RE.test(lines[i + 1] ?? ""))
    ) {
      para.push((lines[i] ?? "").trim());
      i += 1;
    }
    out.push(`<p>${para.map(renderInlineMarkdownToHtml).join("<br>")}</p>`);
  }
  return out.join("\n");
}

function downloadBlob(content: BlobPart, fileName: string, mimeType: string) {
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
  overlay = false,
  onRequestPartialEdit,
  onUpdateReportContent,
  partialEditBusy = false,
}: {
  payload: CanvasPayload;
  onClose: () => void;
  overlay?: boolean;
  onRequestPartialEdit?: (spec: AiCanvasEditSpec) => Promise<string | null | void> | string | null | void;
  onUpdateReportContent?: (nextMarkdown: string) => void;
  partialEditBusy?: boolean;
}) {
  const [viewMode, setViewMode] = useState<"table" | "bar" | "donut">("bar");
  const [selectedMetricIndex, setSelectedMetricIndex] = useState<number>(-1);
  const [copied, setCopied] = useState(false);
  const [reportTab, setReportTab] = useState<"read" | "blocks">("read");
  const [blocks, setBlocks] = useState<CanvasSectionBlock[]>(() =>
    payload.kind === "report" ? parseMarkdownIntoCanvasBlocks(payload.content) : [],
  );
  const [undoStack, setUndoStack] = useState<CanvasSectionBlock[][]>([]);
  const [selectedBlockId, setSelectedBlockId] = useState<string>("");
  const [editingBlockId, setEditingBlockId] = useState<string>("");
  const [editingBlockDraft, setEditingBlockDraft] = useState<string>("");
  const [partialInstruction, setPartialInstruction] = useState<string>("");
  const [partialStatus, setPartialStatus] = useState<{ kind: "ok" | "error" | "info"; text: string } | null>(null);
  const [submittingPartial, setSubmittingPartial] = useState(false);
  const [showPrecheckIssues, setShowPrecheckIssues] = useState(false);

  const blocksRef = useRef<CanvasSectionBlock[]>(blocks);
  blocksRef.current = blocks;
  const partialEditGenRef = useRef(0);
  const lastEmittedMarkdownRef = useRef<{ identity: string; markdown: string } | null>(null);
  const reportIdentity = payload.kind === "report" ? `${payload.title}::${payload.createdAt ?? ""}` : "";
  const activeReportIdentityRef = useRef(reportIdentity);
  activeReportIdentityRef.current = reportIdentity;

  const reportPayloadKey = payload.kind === "report" ? `${reportIdentity}::${payload.content}` : "";
  useEffect(() => {
    if (payload.kind !== "report") {
      partialEditGenRef.current += 1;
      setSubmittingPartial(false);
      lastEmittedMarkdownRef.current = null;
      blocksRef.current = [];
      setBlocks([]);
      setUndoStack([]);
      setSelectedBlockId("");
      setEditingBlockId("");
      setPartialStatus(null);
      return;
    }
    // Preserve locked / handEdited / undoStack ONLY when parent echoes back this exact report's own emitted markdown.
    const emitted = lastEmittedMarkdownRef.current;
    if (emitted && emitted.identity === reportIdentity && payload.content === emitted.markdown) {
      lastEmittedMarkdownRef.current = null;
      return;
    }
    lastEmittedMarkdownRef.current = null;
    partialEditGenRef.current += 1;
    setSubmittingPartial(false);
    const nextBlocks = parseMarkdownIntoCanvasBlocks(payload.content);
    blocksRef.current = nextBlocks;
    setBlocks(nextBlocks);
    setUndoStack([]);
    setSelectedBlockId("");
    setEditingBlockId("");
    setPartialStatus(null);
  }, [payload.kind, reportPayloadKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeReportMarkdown = useMemo(() => {
    if (payload.kind !== "report") return "";
    return blocks.length ? joinCanvasBlocksToMarkdown(blocks) : payload.content;
  }, [payload, blocks]);

  const reportTables = useMemo(() => {
    if (payload.kind !== "report") return [];
    return extractReportTablesForXlsx(activeReportMarkdown, payload.title || "报告数据");
  }, [payload, activeReportMarkdown]);

  const reportPrecheck = useMemo(() => {
    if (payload.kind !== "report") return null;
    const html = renderMarkdownReportBodyHtml(activeReportMarkdown);
    // Audit raw untranslated markdown tables so internal headers like `netSalesCents` are flagged.
    return runDeliverablePrecheck({
      markdown: activeReportMarkdown,
      html,
    });
  }, [payload, activeReportMarkdown]);

  const tableAnalysis = useMemo(() => {
    if (payload.kind !== "table") return null;
    const { columns, rows } = payload.artifact;
    const numericCols: number[] = [];
    let labelCol = 0;
    for (let colIdx = 0; colIdx < columns.length; colIdx += 1) {
      const header = String(columns[colIdx] ?? "").trim();
      if (NON_METRIC_COL_RE.test(header)) continue;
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
    const textCols: number[] = [];
    for (let colIdx = 0; colIdx < columns.length; colIdx += 1) {
      if (!numericCols.includes(colIdx)) textCols.push(colIdx);
    }
    const chartRows = rows.filter((row) => !isSummaryTableRow(row, textCols));
    const excludedSummaryCount = rows.length - chartRows.length;
    const effectiveRows = chartRows.length > 0 ? chartRows : rows;
    labelCol = pickChartLabelColumn(columns, effectiveRows, numericCols);
    const metricCol = selectedMetricIndex >= 0 && numericCols.includes(selectedMetricIndex)
      ? selectedMetricIndex
      : (numericCols[0] ?? -1);
    const barItems: BarTrendItem[] = [];
    const donutSlices: DonutSlice[] = [];
    const metricHeader = metricCol >= 0 ? String(columns[metricCol] ?? "").trim() : "";
    const isPctMetric = PCT_HEADER_RE.test(metricHeader);
    const formatChartValue = (value: number) => (isPctMetric ? formatCanvasPct(value) : formatNum(value));
    if (metricCol >= 0) {
      const sample = effectiveRows.slice(0, 24);
      sample.forEach((row, index) => {
        const num = toNumber(row[metricCol]);
        if (num === null) return;
        const label = String(row[labelCol] ?? `第${index + 1}项`).slice(0, 22);
        barItems.push({
          key: `${label}-${index}`,
          label,
          value: num,
          tooltipTitle: label,
          tooltipValue: formatChartValue(num),
        });
      });
      const allowDonut = !payload.artifact.truncated && !isPctMetric && !NON_ADDITIVE_METRIC_RE.test(metricHeader);
      const positiveRows = allowDonut
        ? effectiveRows.filter((row) => {
            const n = toNumber(row[metricCol]);
            return n !== null && n > 0;
          })
        : [];
      const donutTotal = positiveRows.reduce((acc, row) => acc + (toNumber(row[metricCol]) ?? 0), 0);
      const topRows = positiveRows.slice(0, 10);
      topRows.forEach((row, index) => {
        const num = toNumber(row[metricCol])!;
        const label = String(row[labelCol] ?? `第${index + 1}项`).slice(0, 18);
        const pct = donutTotal > 0 ? `${((num / donutTotal) * 100).toFixed(1)}%` : "";
        donutSlices.push({
          key: `${label}-${index}`,
          label,
          value: num,
          color: chartColorAt(index),
          centerValue: formatChartValue(num),
          centerSublabel: label,
          centerBadge: pct,
          tooltip: `${label}：${formatChartValue(num)}（${pct}）`,
        });
      });
      if (positiveRows.length > 10) {
        const restRows = positiveRows.slice(10);
        const restSum = restRows.reduce((acc, row) => acc + (toNumber(row[metricCol]) ?? 0), 0);
        if (restSum > 0) {
          const restLabel = `其他（${restRows.length} 项）`;
          const pct = donutTotal > 0 ? `${((restSum / donutTotal) * 100).toFixed(1)}%` : "";
          donutSlices.push({
            key: "__rest__",
            label: restLabel,
            value: restSum,
            color: chartColorAt(10),
            centerValue: formatChartValue(restSum),
            centerSublabel: restLabel,
            centerBadge: pct,
            tooltip: `${restLabel}：${formatChartValue(restSum)}（${pct}）`,
          });
        }
      }
    }
    return { numericCols, labelCol, metricCol, barItems, donutSlices, excludedSummaryCount, isPctMetric };
  }, [payload, selectedMetricIndex]);

  const effectiveMode = payload.kind === "table" && tableAnalysis && tableAnalysis.barItems.length > 0
    ? viewMode
    : "table";

  const copyReport = async () => {
    if (payload.kind !== "report") return;
    try {
      await navigator.clipboard.writeText(renderAnalysisFencesToReadableMarkdown(activeReportMarkdown));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* ignore */ }
  };

  const exportReportHtml = () => {
    if (payload.kind !== "report") return;
    const title = payload.title || "AI 分析报告";
    const bodyHtml = renderMarkdownReportBodyHtml(activeReportMarkdown);
    const check = runDeliverablePrecheck({ markdown: activeReportMarkdown, html: bodyHtml });
    if (!check.ok) {
      setShowPrecheckIssues(true);
      setPartialStatus({ kind: "error", text: `导出前自检发现 ${check.issues.length} 项提醒，已展开自检清单。` });
      if (typeof window !== "undefined" && !window.confirm(`导出前自检发现 ${check.issues.length} 项提醒：\n${check.issues.slice(0, 5).join("\n")}\n\n确认仍要继续导出 HTML 吗？`)) {
        return;
      }
    }
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${escapeHtml(title)}</title><style>body{margin:0;padding:32px 20px;background:#f4f7f5;color:#1e2f26;font:14px/1.75 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}article{max-width:920px;margin:0 auto;background:#fff;border:1px solid #d7e2da;border-radius:16px;padding:32px 38px;box-shadow:0 8px 24px rgba(31,58,44,.06)}h1{margin:0 0 6px;color:#173d2b;font-size:22px;line-height:1.35}small.meta{color:#65786c;display:block;margin-bottom:22px;padding-bottom:14px;border-bottom:1px solid #e6eee8}h2{margin:24px 0 10px;font-size:17px;color:#1d4a34;border-left:3px solid #2c5b43;padding-left:10px}h3{margin:18px 0 8px;font-size:15px;color:#274c39}h4,h5,h6{margin:14px 0 6px;font-size:14px;color:#345946}p{margin:8px 0}ul,ol{margin:8px 0;padding-left:22px}li{margin:4px 0}blockquote{margin:12px 0;padding:10px 14px;background:#f3f8f4;border-left:3px solid #2c5b43;border-radius:0 8px 8px 0;color:#334a3e}code{background:#eef4f0;padding:1px 5px;border-radius:4px;font:13px ui-monospace,SFMono-Regular,Menlo,monospace}pre{white-space:pre-wrap;word-break:break-word;background:#f4f7f5;padding:14px 16px;border-radius:10px;border:1px solid #dce6df;overflow-x:auto}.table-wrap{overflow-x:auto;margin:14px 0}table{width:100%;border-collapse:collapse;font-size:13px}th,td{border:1px solid #d8e3db;padding:8px 10px;text-align:left}th{background:#eef5f0;color:#1d4230;font-weight:600}tbody tr:nth-child(even){background:#fafcfa}</style></head><body><article><h1>${escapeHtml(title)}</h1><small class="meta">由智能管理系统 AI 助理导出 · ${escapeHtml(check.summary)} · 请结合来源与统计口径复核</small><section>${bodyHtml}</section></article></body></html>`;
    downloadBlob(html, `${title.replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40)}.html`, "text/html; charset=utf-8");
  };

  const exportReportXlsx = () => {
    if (payload.kind !== "report") return;
    if (!reportTables.length) {
      setPartialStatus({ kind: "info", text: "当前报告暂无可导出的结构化数据表，请使用导出 MD / HTML。" });
      return;
    }
    if (reportPrecheck && !reportPrecheck.ok) {
      setShowPrecheckIssues(true);
      setPartialStatus({ kind: "error", text: `导出前自检发现 ${reportPrecheck.issues.length} 项提醒，已展开自检清单。` });
      if (typeof window !== "undefined" && !window.confirm(`导出前自检发现 ${reportPrecheck.issues.length} 项提醒：\n${reportPrecheck.issues.slice(0, 5).join("\n")}\n\n确认仍要继续导出 XLSX 吗？`)) {
        return;
      }
    }
    const primary = reportTables[0]!;
    const bytes = buildExcelWorkbookBytes(primary.columns, primary.rows, primary.title || payload.title || "报告数据");
    const safeBuffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    const safeName = (payload.title || "报告数据").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40);
    downloadBlob(safeBuffer, `${safeName}.xlsx`, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    setPartialStatus({ kind: "ok", text: `已导出原生数值 XLSX（${primary.columns.length} 列 × ${primary.rows.length} 行，零裸露 JSON）。` });
  };

  const toggleBlockLock = (blockId: string) => {
    const next = blocksRef.current.map((b) => (b.id === blockId ? { ...b, locked: !b.locked } : b));
    blocksRef.current = next;
    setBlocks(next);
  };

  const emitReportContent = (joined: string) => {
    if (onUpdateReportContent) {
      lastEmittedMarkdownRef.current = { identity: activeReportIdentityRef.current, markdown: joined };
      onUpdateReportContent(joined);
    } else {
      lastEmittedMarkdownRef.current = null;
    }
  };

  const saveBlockHandEdit = (blockId: string) => {
    const nextText = editingBlockDraft.trim();
    if (!nextText) return;
    const snapshot = blocksRef.current;
    setUndoStack((stack) => [...stack.slice(-15), snapshot]);
    const nextBlocks = snapshot.map((b) =>
      b.id === blockId ? { ...b, rawMarkdown: nextText, handEdited: true, locked: true } : b,
    );
    blocksRef.current = nextBlocks;
    setBlocks(nextBlocks);
    setEditingBlockId("");
    setEditingBlockDraft("");
    emitReportContent(joinCanvasBlocksToMarkdown(nextBlocks));
    setPartialStatus({ kind: "ok", text: "已保存手改内容并自动加锁保护（防止后续局部续改误覆盖）。" });
  };

  const undoLastPartialEdit = () => {
    if (!undoStack.length) return;
    const prev = undoStack[undoStack.length - 1]!;
    setUndoStack((stack) => stack.slice(0, -1));
    blocksRef.current = prev;
    setBlocks(prev);
    emitReportContent(joinCanvasBlocksToMarkdown(prev));
    setPartialStatus({ kind: "info", text: "已撤销上次局部修改，其余模块未受影响。" });
  };

  const submitPartialEdit = async () => {
    if (payload.kind !== "report" || !partialInstruction.trim() || submittingPartial || partialEditBusy) return;
    const latestBlocks = blocksRef.current;
    const target = resolveTargetBlockFromInstruction(latestBlocks, partialInstruction, selectedBlockId || undefined);
    if (!target) {
      setPartialStatus({ kind: "error", text: "未能定位目标段落/模块，请切换至「分块续改」手动点选目标块，或写明如“只改第三段语气”。" });
      return;
    }
    if (target.locked) {
      setPartialStatus({ kind: "error", text: `目标「${target.label}」已锁定保护，请先解锁后再局部改写。` });
      return;
    }
    if (!onRequestPartialEdit) {
      setPartialStatus({ kind: "info", text: `已定位目标「${target.label}」；当前视图未接入在线局部续改通道，可点「手改」直接编辑该块。` });
      setReportTab("blocks");
      setSelectedBlockId(target.id);
      return;
    }
    const gen = ++partialEditGenRef.current;
    const startedIdentity = activeReportIdentityRef.current;
    const initialContent = target.rawMarkdown;
    setSubmittingPartial(true);
    setPartialStatus({ kind: "info", text: `正在仅改写「${target.label}」（其余标题、段落与图表保持不变）…` });
    try {
      const outline = latestBlocks.map((b) => `${b.locked ? "[锁定]" : "[可改]"} ${b.label}`).join(" / ");
      const patched = await onRequestPartialEdit({
        targetBlockId: target.id,
        blockKind: target.kind,
        blockTitle: target.label,
        targetMarkdown: target.rawMarkdown,
        surroundingOutline: outline.slice(0, 800),
        instruction: partialInstruction.trim(),
      });
      if (gen !== partialEditGenRef.current || startedIdentity !== activeReportIdentityRef.current) {
        return;
      }
      if (typeof patched === "string" && patched.trim()) {
        // Re-check against the FRESH blocksRef.current snapshot so concurrent lock/handEdit wins!
        const freshBlocks = blocksRef.current;
        const freshTarget = freshBlocks.find((b) => b.id === target.id);
        if (!freshTarget) {
          throw new Error(`未找到目标画布块（${target.id}），未执行任何覆盖。`);
        }
        if (freshTarget.locked) {
          throw new Error(`目标「${freshTarget.label}」已在等待期间被锁定，已取消覆盖以保护内容。`);
        }
        if (freshTarget.handEdited && freshTarget.rawMarkdown !== initialContent) {
          throw new Error(`目标「${freshTarget.label}」已在等待期间被人工手改，已取消覆盖以保护手改内容。`);
        }
        // If user explicitly unlocked a previously hand-edited block before requesting, allow patching it.
        const result = applyCanvasPartialPatch(freshBlocks, target.id, patched, { allowOverwriteHandEdited: !freshTarget.locked });
        setUndoStack((stack) => [...stack.slice(-15), freshBlocks]);
        blocksRef.current = result.blocks;
        setBlocks(result.blocks);
        emitReportContent(result.markdown);
        setPartialInstruction("");
        setPartialStatus({ kind: "ok", text: `已局部更新「${target.label}」，其余 ${freshBlocks.length - 1} 个模块逐字节原样保留。` });
      } else {
        setPartialStatus({ kind: "info", text: `已发起「${target.label}」局部续改请求。` });
      }
    } catch (reason) {
      if (gen === partialEditGenRef.current) {
        setPartialStatus({ kind: "error", text: reason instanceof Error ? reason.message : "局部改写失败，原内容未受影响。" });
      }
    } finally {
      if (gen === partialEditGenRef.current) setSubmittingPartial(false);
    }
  };

  const exportTableXlsx = () => {
    if (payload.kind !== "table") return;
    const { title, columns, rows } = payload.artifact;
    const bytes = buildExcelWorkbookBytes(columns, rows, title || "数据产物");
    const safeBuffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    const safeName = (title || "数据产物").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40);
    downloadBlob(
      safeBuffer,
      `${safeName}.xlsx`,
      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    );
  };

  const exportTableCsvFallback = () => {
    if (payload.kind !== "table") return;
    const { title, columns, rows, fileName } = payload.artifact;
    const csv = buildCsvContent(columns, rows);
    const safeName = fileName || `${(title || "数据产物").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40)}.csv`;
    downloadBlob(csv, safeName, "text/csv; charset=utf-8");
  };

  return (
    <aside className={`ai-artifact-canvas${overlay ? " is-overlay" : ""}`} role="complementary" aria-label="AI 产物与报告画布">
      <header className="ai-canvas-header">
        <div className="ai-canvas-title-wrap">
          <span className="ai-canvas-badge">{payload.kind === "table" ? "数据产物" : "报告画布"}</span>
          <strong>{payload.kind === "table" ? formatArtifactToolTitle(payload.artifact.sourceTool, payload.artifact.title) : payload.title}</strong>
        </div>
        <div className="ai-canvas-actions">
          {payload.kind === "report" ? (
            <>
              <button type="button" className="ai-workbench-text" onClick={() => void copyReport()}>{copied ? "已复制" : "复制"}</button>
              <button type="button" className="ai-workbench-text" onClick={() => downloadBlob(renderAnalysisFencesToReadableMarkdown(activeReportMarkdown), `${(payload.title || "报告").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 40)}.md`, "text/markdown; charset=utf-8")}>导出 MD</button>
              <button type="button" className="ai-workbench-text" onClick={exportReportHtml}>导出 HTML</button>
              <button type="button" className="ai-workbench-text" onClick={exportReportXlsx}>导出 XLSX</button>
            </>
          ) : (
            <>
              <button type="button" className="ai-workbench-text" onClick={exportTableXlsx}>导出 XLSX</button>
              {payload.artifact.downloadUrl ? (
                <a className="ai-workbench-text" href={payload.artifact.downloadUrl} download={payload.artifact.fileName}>下载 CSV</a>
              ) : (
                <button type="button" className="ai-workbench-text" onClick={exportTableCsvFallback}>导出 CSV</button>
              )}
            </>
          )}
          <button type="button" className="ai-workbench-icon" aria-label="关闭画布" title="关闭画布" onClick={onClose}>×</button>
        </div>
      </header>

      {payload.kind === "report" && (
        <div className="ai-canvas-toolbar">
          <div className="ai-canvas-tabs" role="tablist" aria-label="报告视图切换">
            <button type="button" role="tab" aria-selected={reportTab === "read"} onClick={() => setReportTab("read")}>整篇阅读</button>
            <button type="button" role="tab" aria-selected={reportTab === "blocks"} onClick={() => setReportTab("blocks")}>分块续改 / 锁定保护（{blocks.length}）</button>
          </div>
          <div className="ai-canvas-toolbar-right">
            {reportPrecheck && (
              <button
                type="button"
                className={`ai-canvas-precheck-badge${reportPrecheck.ok ? " is-ok" : " is-warn"}`}
                title={reportPrecheck.ok ? "表头、合计、公式缓存与 HTML 看版自检全部通过" : reportPrecheck.issues.join("\n")}
                onClick={() => setShowPrecheckIssues((v) => !v)}
              >
                {reportPrecheck.ok ? "✓ 已通过交付自检（表头·合计·数值·看版）" : `⚠ 自检 ${reportPrecheck.issues.length} 项提醒`}
              </button>
            )}
            {undoStack.length > 0 && (
              <button type="button" className="ai-workbench-text" onClick={undoLastPartialEdit}>撤销上次局部修改</button>
            )}
          </div>
        </div>
      )}

      {payload.kind === "report" && showPrecheckIssues && reportPrecheck && (
        <div className={`ai-canvas-precheck-panel${reportPrecheck.ok ? " is-ok" : " is-warn"}`} role="status">
          <div className="ai-canvas-precheck-pills">
            {reportPrecheck.checks.map((c) => (
              <span key={c.id} className={`ai-canvas-precheck-chip${c.passed ? " is-ok" : " is-warn"}`}>
                {c.passed ? "✓" : "⚠"} {c.label}
              </span>
            ))}
          </div>
          {!reportPrecheck.ok && (
            <ul>{reportPrecheck.issues.map((issue, idx) => <li key={idx}>{issue}</li>)}</ul>
          )}
        </div>
      )}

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
          reportTab === "read" ? (
            <div className="ai-canvas-report">
              <AiMarkdown content={activeReportMarkdown} analysis={REPORT_CANVAS_ANALYSIS} />
            </div>
          ) : (
            <div className="ai-canvas-blocks-list" aria-label="报告分块锁定与局部续改">
              {blocks.map((block) => {
                const isSelected = selectedBlockId === block.id;
                const isEditing = editingBlockId === block.id;
                return (
                  <section
                    key={block.id}
                    data-block-id={block.id}
                    className={`ai-canvas-block${block.locked ? " is-locked" : ""}${isSelected ? " is-selected" : ""}${block.handEdited ? " is-edited" : ""}`}
                  >
                    <header className="ai-canvas-block-head">
                      <span className="ai-canvas-block-label">
                        <em className="ai-canvas-block-kind">{block.kind === "title" ? "主标题" : block.kind === "heading" ? "小节" : block.kind === "paragraph" ? `第${block.paragraphOrdinal}段` : block.kind === "table" ? "表格" : block.kind === "chart" ? "图表" : block.kind === "list" ? "列表" : block.kind === "quote" ? "引用" : "代码"}</em>
                        <strong>{block.label}</strong>
                        {block.handEdited && <span className="ai-canvas-hand-badge">已手改</span>}
                      </span>
                      <span className="ai-canvas-block-btns">
                        <button type="button" className={`ai-canvas-mini-btn${block.locked ? " is-active" : ""}`} onClick={() => toggleBlockLock(block.id)}>
                          {block.locked ? "🔒 已锁定" : "🔓 锁定"}
                        </button>
                        <button type="button" className="ai-canvas-mini-btn" onClick={() => { setEditingBlockId(block.id); setEditingBlockDraft(block.rawMarkdown); }}>
                          ✎ 手改
                        </button>
                        <button
                          type="button"
                          className="ai-canvas-mini-btn"
                          disabled={block.locked}
                          onClick={() => {
                            setSelectedBlockId(block.id);
                            setPartialStatus({ kind: "info", text: `已选中「${block.label}」，请在下方输入局部修改指令。` });
                          }}
                        >
                          ✨ 局部改写
                        </button>
                      </span>
                    </header>
                    {isEditing ? (
                      <div className="ai-canvas-block-editor">
                        <textarea rows={4} value={editingBlockDraft} onChange={(e) => setEditingBlockDraft(e.target.value)} />
                        <div className="ai-canvas-block-editor-actions">
                          <button type="button" className="ai-workbench-text" onClick={() => setEditingBlockId("")}>取消</button>
                          <button type="button" className="ai-canvas-mini-btn is-active" onClick={() => saveBlockHandEdit(block.id)}>保存手改并锁定</button>
                        </div>
                      </div>
                    ) : (
                      <div className="ai-canvas-block-preview">
                        <AiMarkdown content={block.rawMarkdown} analysis={REPORT_CANVAS_ANALYSIS} />
                      </div>
                    )}
                  </section>
                );
              })}
            </div>
          )
        ) : effectiveMode === "bar" && tableAnalysis && tableAnalysis.barItems.length > 0 ? (
          <div className="ai-canvas-chart-card">
            <p className="ai-canvas-meta">
              指标：{payload.artifact.columns[tableAnalysis.metricCol]} · 维度：{payload.artifact.columns[tableAnalysis.labelCol]} · 展示前 {tableAnalysis.barItems.length} 项（{formatArtifactRowSummary(payload.artifact)}）{tableAnalysis.excludedSummaryCount > 0 ? " · 已自动排除合计行" : ""}
            </p>
            <AnimatedBarTrendChart
              items={tableAnalysis.barItems}
              ariaLabel={`${payload.artifact.title} 柱状趋势图`}
              seriesLabel={payload.artifact.columns[tableAnalysis.metricCol] ?? "数值"}
              height={240}
              formatAxisValue={tableAnalysis.isPctMetric ? formatCanvasPct : formatNum}
            />
          </div>
        ) : effectiveMode === "donut" && tableAnalysis && tableAnalysis.donutSlices.length > 0 ? (
          <div className="ai-canvas-chart-card ai-canvas-donut-wrap">
            <p className="ai-canvas-meta">
              指标：{payload.artifact.columns[tableAnalysis.metricCol]} · 维度：{payload.artifact.columns[tableAnalysis.labelCol]} · 正向占比分布{tableAnalysis.excludedSummaryCount > 0 ? "（已自动排除合计行）" : ""}
            </p>
            <InteractiveDonutChart
              slices={tableAnalysis.donutSlices}
              size={208}
              strokeWidth={28}
              defaultCenterValue={(tableAnalysis.isPctMetric ? formatCanvasPct : formatNum)(tableAnalysis.donutSlices.reduce((sum, s) => sum + s.value, 0))}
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
            <p className="ai-canvas-meta">来源工具：{formatArtifactToolTitle(payload.artifact.sourceTool, "")} · {formatArtifactRowSummary(payload.artifact)}</p>
            <div className="ai-artifact-table-wrap">
              <table>
                <thead>
                  <tr>
                    {payload.artifact.columns.map((col, colIdx) => {
                      const header = formatArtifactColumnHeader(col);
                      const isNumeric = !isIdentifierColumn(col) && !NON_METRIC_COL_RE.test(header.trim()) && (
                        isCentsColumn(col)
                        || isRateColumn(col)
                        || isPctColumn(col)
                        || YUAN_HEADER_RE.test(header.trim())
                        || PCT_HEADER_RE.test(header.trim())
                        || payload.artifact.rows.some((r) => typeof r[colIdx] === "number" && Number.isFinite(r[colIdx] as number))
                      );
                      return <th key={`${col}-${colIdx}`} scope="col" className={isNumeric ? "is-numeric" : undefined}>{header}</th>;
                    })}
                  </tr>
                </thead>
                <tbody>
                  {payload.artifact.rows.map((row, rIdx) => (
                    <tr key={rIdx}>
                      {payload.artifact.columns.map((col, cIdx) => {
                        const header = formatArtifactColumnHeader(col);
                        const isNumeric = !isIdentifierColumn(col) && !NON_METRIC_COL_RE.test(header.trim()) && (
                          isCentsColumn(col)
                          || isRateColumn(col)
                          || isPctColumn(col)
                          || YUAN_HEADER_RE.test(header.trim())
                          || PCT_HEADER_RE.test(header.trim())
                          || payload.artifact.rows.some((r) => typeof r[cIdx] === "number" && Number.isFinite(r[cIdx] as number))
                        );
                        return <td key={cIdx} className={isNumeric ? "is-numeric" : undefined}>{formatCanvasTableCell(col, header, row[cIdx])}</td>;
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>

      {payload.kind === "report" && (
        <footer className="ai-canvas-partial-bar" aria-label="局部增量续改指令栏">
          {partialStatus && (
            <p className={`ai-canvas-partial-status is-${partialStatus.kind}`} role="status">{partialStatus.text}</p>
          )}
          <div className="ai-canvas-partial-input-row">
            {selectedBlockId && (
              <span className="ai-canvas-target-chip">
                目标：{blocks.find((b) => b.id === selectedBlockId)?.label ?? selectedBlockId}
                <button type="button" aria-label="清除目标块" onClick={() => setSelectedBlockId("")}>×</button>
              </span>
            )}
            <input
              type="text"
              value={partialInstruction}
              placeholder="输入局部续改指令，如：只改第三段语气，改得更温和务实（零重写标题/锁定块）…"
              disabled={submittingPartial || partialEditBusy}
              onChange={(e) => setPartialInstruction(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void submitPartialEdit();
                }
              }}
            />
            <button
              type="button"
              className="ai-canvas-mini-btn is-active"
              disabled={!partialInstruction.trim() || submittingPartial || partialEditBusy}
              onClick={() => void submitPartialEdit()}
            >
              {submittingPartial || partialEditBusy ? "改写中…" : "局部续改"}
            </button>
          </div>
        </footer>
      )}
    </aside>
  );
}
