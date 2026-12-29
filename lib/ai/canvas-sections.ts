import {
  formatArtifactColumnHeader,
  isCentsColumn,
  isInternalTechnicalHeader,
  isPctColumn,
  isRateColumn,
} from "./artifact-format";
import { containsRawStructuredJsonLeak, parseAnalysisBlock, renderAnalysisFencesToReadableMarkdown } from "./codex-analysis";

export type CanvasBlockKind =
  | "title"
  | "heading"
  | "paragraph"
  | "table"
  | "chart"
  | "list"
  | "quote"
  | "code";

export type CanvasSectionBlock = {
  id: string;
  kind: CanvasBlockKind;
  paragraphOrdinal?: number;
  label: string;
  rawMarkdown: string;
  locked: boolean;
  handEdited: boolean;
};

export type CanvasReportTable = {
  title: string;
  columns: string[];
  rows: Array<Array<string | number | null>>;
  sourceKind: "analysis_chart" | "markdown_table";
};

export type DeliverablePrecheckItem = {
  id: "header" | "totals" | "formula_cache" | "html_view";
  label: string;
  passed: boolean;
  issues: string[];
};

export type DeliverablePrecheckResult = {
  ok: boolean;
  summary: string;
  checks: DeliverablePrecheckItem[];
  issues: string[];
};

export const GFM_SEPARATOR_RE = /^\s*\|?\s*:?-{1,}:?(?:\s*\|\s*:?-{1,}:?)+\s*\|?\s*$/;
const SUMMARY_ROW_RE = /^(?:合计|总计|小计|汇总|总和|全部合计|全渠道合计|total|subtotal|grand\s*total|summary)$/i;
const NON_ADDITIVE_HEADER_RE = /(?:率|占比|份额|roi|roas|客单|均价|单价|访客|买家|人数|库存|快照|天数|周转|排名|名次|同比|环比|增幅|变动|变化|指数)/i;

export function parseGfmRow(line: string): string[] {
  const trimmed = line.trim();
  const inner = trimmed.startsWith("|") ? trimmed.slice(1) : trimmed;
  const withoutTrailing = inner.endsWith("|") && !inner.endsWith("\\|") ? inner.slice(0, -1) : inner;
  const cells: string[] = [];
  let buf = "";
  for (let i = 0; i < withoutTrailing.length; i += 1) {
    const ch = withoutTrailing[i]!;
    if (ch === "\\" && withoutTrailing[i + 1] === "|") {
      buf += "|";
      i += 1;
      continue;
    }
    if (ch === "|") {
      cells.push(buf.trim());
      buf = "";
      continue;
    }
    buf += ch;
  }
  cells.push(buf.trim());
  return cells;
}

function summarizeLabel(text: string, fallback: string): string {
  const cleaned = text.replace(/^#+\s*/, "").replace(/\*\*/g, "").replace(/\s+/g, " ").trim();
  return cleaned ? cleaned.slice(0, 28) : fallback;
}

/**
 * Parse a Markdown report into deterministic, independently lockable/editable blocks.
 * Paragraph ordinals (1, 2, 3...) count `paragraph` blocks strictly in reading order.
 */
export function parseMarkdownIntoCanvasBlocks(markdown: string): CanvasSectionBlock[] {
  const normalized = (markdown || "").replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  const blocks: CanvasSectionBlock[] = [];
  let i = 0;
  let seenTitle = false;
  let paragraphOrdinal = 0;
  let blockSeq = 0;

  const pushBlock = (kind: CanvasBlockKind, rawLines: string[], label: string) => {
    const rawMarkdown = rawLines.join("\n").trim();
    if (!rawMarkdown) return;
    blockSeq += 1;
    let ordinal: number | undefined;
    if (kind === "paragraph") {
      paragraphOrdinal += 1;
      ordinal = paragraphOrdinal;
    }
    blocks.push({
      id: `blk-${blockSeq}`,
      kind,
      ...(ordinal !== undefined ? { paragraphOrdinal: ordinal } : {}),
      label: ordinal !== undefined ? `第 ${ordinal} 段 · ${label}` : label,
      rawMarkdown,
      locked: false,
      handEdited: false,
    });
  };

  while (i < lines.length) {
    const line = lines[i] ?? "";
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code / analysis / clarify block (allow any info string such as ```c++ or ``` analysis)
    const fenceOpen = /^(`{3,}|~{3,})[ \t]*([^\n]*)$/.exec(trimmed);
    if (fenceOpen) {
      const fenceChar = fenceOpen[1]![0]!;
      const fenceLen = fenceOpen[1]!.length;
      const infoToken = (fenceOpen[2] ?? "").trim().split(/\s+/)[0]?.toLowerCase() ?? "";
      const chunk: string[] = [line];
      i += 1;
      while (i < lines.length) {
        const cur = lines[i] ?? "";
        chunk.push(cur);
        const curTrim = cur.trim();
        if (curTrim.length >= fenceLen && curTrim === fenceChar.repeat(curTrim.length)) {
          i += 1;
          break;
        }
        i += 1;
      }
      const isChart = infoToken === "analysis";
      pushBlock(
        isChart ? "chart" : "code",
        chunk,
        isChart ? "图表与指标卡" : (infoToken ? `代码块 (${infoToken})` : "代码块"),
      );
      continue;
    }

    // Heading
    const headingMatch = /^(#{1,6})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1]!.length;
      const isTitle = level === 1 && !seenTitle;
      if (isTitle) seenTitle = true;
      pushBlock(isTitle ? "title" : "heading", [line], summarizeLabel(headingMatch[2]!, isTitle ? "主标题" : "章节标题"));
      i += 1;
      continue;
    }

    // GFM table
    if (trimmed.includes("|") && i + 1 < lines.length && GFM_SEPARATOR_RE.test(lines[i + 1] ?? "")) {
      const chunk: string[] = [line, lines[i + 1]!];
      i += 2;
      while (i < lines.length && (lines[i] ?? "").trim().includes("|")) {
        chunk.push(lines[i]!);
        i += 1;
      }
      const headers = parseGfmRow(line);
      pushBlock("table", chunk, summarizeLabel(headers.slice(0, 3).join(" / "), "数据表格"));
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const chunk: string[] = [];
      while (i < lines.length && (lines[i] ?? "").trim().startsWith(">")) {
        chunk.push(lines[i]!);
        i += 1;
      }
      pushBlock("quote", chunk, summarizeLabel(chunk[0]!.replace(/^\s*>\s?/, ""), "引用说明"));
      continue;
    }

    // List (keep indented sub-items and continuation lines inside the same list block)
    if (/^[-*+]\s+/.test(trimmed) || /^\d+\.\s+/.test(trimmed)) {
      const ordered = /^\d+\.\s+/.test(trimmed);
      const chunk: string[] = [];
      while (i < lines.length) {
        const curLine = lines[i] ?? "";
        const curTrim = curLine.trim();
        if (!curTrim) break;
        const isSameListItem = ordered ? /^\d+\.\s+/.test(curTrim) : /^[-*+]\s+/.test(curTrim);
        const isIndentedContinuation = /^(?:[ ]{2,}|\t+)\S/.test(curLine);
        if (!isSameListItem && !isIndentedContinuation) break;
        chunk.push(curLine);
        i += 1;
      }
      pushBlock("list", chunk, summarizeLabel(chunk[0]!.replace(/^\s*(?:[-*+]|\d+\.)\s+/, ""), "要点列表"));
      continue;
    }

    // Paragraph
    const chunk: string[] = [line];
    i += 1;
    while (i < lines.length) {
      const next = lines[i] ?? "";
      const nextTrim = next.trim();
      if (
        !nextTrim
        || /^(?:#{1,6}\s+|[-*+]\s+|\d+\.\s+|>|`{3,}|~{3,})/.test(nextTrim)
        || (nextTrim.includes("|") && i + 1 < lines.length && GFM_SEPARATOR_RE.test(lines[i + 1] ?? ""))
      ) {
        break;
      }
      chunk.push(next);
      i += 1;
    }
    pushBlock("paragraph", chunk, summarizeLabel(chunk[0]!, "正文段落"));
  }

  return blocks;
}

export function joinCanvasBlocksToMarkdown(blocks: readonly CanvasSectionBlock[]): string {
  return blocks.map((b) => b.rawMarkdown.trim()).filter(Boolean).join("\n\n");
}

function parseChineseOrdinal(token: string): number | null {
  const digits: Record<string, number> = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
  };
  if (/^\d+$/.test(token)) {
    const n = Number(token);
    return Number.isInteger(n) && n >= 1 ? n : null;
  }
  if (token in digits) return digits[token]!;
  if (token.startsWith("十") && token.length === 2 && token[1]! in digits) {
    return 10 + digits[token[1]!]!;
  }
  return null;
}

/**
 * Resolve which canvas block a user partial-edit instruction targets.
 */
export function resolveTargetBlockFromInstruction(
  blocks: readonly CanvasSectionBlock[],
  instruction: string,
  explicitBlockId?: string,
): CanvasSectionBlock | null {
  if (explicitBlockId) {
    return blocks.find((b) => b.id === explicitBlockId) ?? null;
  }
  const text = (instruction || "").trim();
  if (!text || !blocks.length) return null;

  // Paragraph ordinal: "第3段", "第三段", "第 2 段"
  const paraMatch = /第\s*(\d+|[一二两三四五六七八九十]{1,2})\s*段/.exec(text);
  if (paraMatch) {
    const ord = parseChineseOrdinal(paraMatch[1]!);
    if (ord !== null) {
      const target = blocks.find((b) => b.kind === "paragraph" && b.paragraphOrdinal === ord);
      if (target) return target;
    }
  }

  // Table / chart ordinal
  const tableMatch = /第\s*(\d+|[一二两三四五六七八九十]{1,2})\s*(?:个)?(?:表格|表)/.exec(text);
  if (tableMatch) {
    const ord = parseChineseOrdinal(tableMatch[1]!);
    const tables = blocks.filter((b) => b.kind === "table");
    if (ord !== null && tables[ord - 1]) return tables[ord - 1]!;
  }
  const chartMatch = /第\s*(\d+|[一二两三四五六七八九十]{1,2})\s*(?:个)?(?:图表|图)/.exec(text);
  if (chartMatch) {
    const ord = parseChineseOrdinal(chartMatch[1]!);
    const charts = blocks.filter((b) => b.kind === "chart");
    if (ord !== null && charts[ord - 1]) return charts[ord - 1]!;
  }

  // Title / heading keywords
  if (/(?:主标题|大标题|改标题)/.test(text)) {
    const titleBlock = blocks.find((b) => b.kind === "title");
    if (titleBlock) return titleBlock;
  }
  if (/(?:结论段|最后一段|结尾段|总结段)/.test(text)) {
    const conclusionIdx = blocks.findIndex((b) => (b.kind === "heading" || b.kind === "paragraph") && /结论|总结/.test(b.rawMarkdown));
    if (conclusionIdx >= 0) {
      if (blocks[conclusionIdx]!.kind === "paragraph") return blocks[conclusionIdx]!;
      const nextPara = blocks.slice(conclusionIdx + 1).find((b) => b.kind === "paragraph");
      if (nextPara) return nextPara;
    }
    const paras = blocks.filter((b) => b.kind === "paragraph");
    if (paras.length) return paras[paras.length - 1]!;
  }
  if (/(?:第一段|首段|开头段)/.test(text)) {
    const firstPara = blocks.find((b) => b.kind === "paragraph" && b.paragraphOrdinal === 1);
    if (firstPara) return firstPara;
  }

  // Direct label match
  const matchedHeading = blocks.find((b) => b.kind === "heading" && b.label && text.includes(b.label.slice(0, 6)));
  if (matchedHeading) {
    const idx = blocks.indexOf(matchedHeading);
    return blocks[idx + 1]?.kind === "paragraph" ? blocks[idx + 1]! : matchedHeading;
  }

  return null;
}

/**
 * Replace strictly one unlocked block while keeping every other block
 * byte-for-byte intact. Strips any redundant outer H1 title attached by the model.
 */
export function applyCanvasPartialPatch(
  blocks: readonly CanvasSectionBlock[],
  targetBlockId: string,
  replacementMarkdown: string,
  options?: { allowOverwriteHandEdited?: boolean },
): { blocks: CanvasSectionBlock[]; markdown: string; previousMarkdown: string } {
  const index = blocks.findIndex((b) => b.id === targetBlockId);
  if (index < 0) {
    throw new Error(`未找到目标画布块（${targetBlockId}），未执行任何覆盖。`);
  }
  const target = blocks[index]!;
  if (target.locked) {
    throw new Error(`该模块「${target.label}」已锁定保护，禁止局部改写覆盖。`);
  }
  if (target.handEdited && !options?.allowOverwriteHandEdited) {
    throw new Error(`该模块「${target.label}」已包含人工手改内容（默认受保护），请先确认或解锁后再改写。`);
  }
  const previousMarkdown = joinCanvasBlocksToMarkdown(blocks);
  let cleaned = (replacementMarkdown || "").replace(/\r\n/g, "\n").trim();
  // Strip redundant outer main title when patching a non-title block
  if (target.kind !== "title") {
    const lines = cleaned.split("\n");
    if (lines.length >= 2 && /^#\s+\S/.test((lines[0] ?? "").trim())) {
      lines.shift();
      while (lines.length && !(lines[0] ?? "").trim()) lines.shift();
      cleaned = lines.join("\n").trim();
    }
  }
  if (!cleaned) {
    throw new Error("局部改写结果为空，已取消替换以保护原内容。");
  }
  const nextBlocks = blocks.map((b, i) => {
    if (i !== index) return b;
    return {
      ...b,
      rawMarkdown: cleaned,
      handEdited: b.handEdited,
    };
  });
  return {
    blocks: nextBlocks,
    markdown: joinCanvasBlocksToMarkdown(nextBlocks),
    previousMarkdown,
  };
}

function parseCellValue(raw: string): string | number | null {
  const trimmed = raw.trim();
  if (!trimmed || /^(?:—|--|N\/A|缺测|暂无)$/i.test(trimmed)) return null;
  if (/^0\d+$/.test(trimmed) || /^\d{12,}$/.test(trimmed)) return trimmed;
  const cleaned = trimmed.replace(/[¥￥,]/g, "").replace(/\s*(?:元|万元|件|台|单|人|次)$/, "");
  if (/^[+-]?\d+(?:\.\d+)?$/.test(cleaned)) {
    const num = Number(cleaned);
    if (Number.isFinite(num)) return num;
  }
  return trimmed;
}

/**
 * Extract native numeric tables from ```analysis chart fences and GFM tables
 * for native XLSX export and pre-delivery verification.
 */
export function extractReportTablesForXlsx(
  markdown: string,
  fallbackTitle = "报告数据",
  options?: { preserveRawHeaders?: boolean },
): CanvasReportTable[] {
  const tables: CanvasReportTable[] = [];
  const normalized = (markdown || "").replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  let i = 0;
  const preserveRaw = options?.preserveRawHeaders === true;

  while (i < lines.length) {
    const line = lines[i] ?? "";
    const open = /^(\s*)(`{3,}|~{3,})[ \t]*analysis(?:[ \t]+[^\n]*)?$/i.exec(line);
    if (open) {
      const fenceChar = open[2]![0]!;
      const fenceLen = open[2]!.length;
      const blockLines = [line];
      const bodyLines: string[] = [];
      i += 1;
      let closed = false;
      while (i < lines.length) {
        const cur = lines[i] ?? "";
        blockLines.push(cur);
        const trimmed = cur.trim();
        if (trimmed.length >= fenceLen && trimmed === fenceChar.repeat(trimmed.length)) {
          closed = true;
          i += 1;
          break;
        }
        bodyLines.push(cur);
        i += 1;
      }
      if (closed) {
        const parsed = parseAnalysisBlock(blockLines.join("\n"), bodyLines.join("\n"));
        if (parsed?.chart) {
          const c = parsed.chart;
          const rawDim = c.dimension ?? (c.series?.length ? "日期" : "项目");
          const dim = preserveRaw ? rawDim : formatArtifactColumnHeader(rawDim);
          const allPts = c.total ? [...c.points, c.total] : c.points;
          if (c.series?.length) {
            const cols = [
              dim,
              ...c.series.map((s) => {
                const base = preserveRaw ? s.label : formatArtifactColumnHeader(s.label);
                return s.unit && !/[（(]/.test(base) ? `${base}（${s.unit}）` : base;
              }),
            ];
            const rows = c.points.map((p, idx) => [
              p.label,
              ...c.series!.map((s) => {
                const rawVal = s.values[idx];
                if (rawVal === null || rawVal === undefined) return null;
                const sUnit = (s.unit || "").trim();
                const explicitYuan = sUnit === "元" || sUnit === "万元";
                const explicitPct = sUnit === "%";
                if (isCentsColumn(s.key || s.label) && !explicitYuan) return Number((rawVal / 100).toFixed(2));
                if (isRateColumn(s.key || s.label) && !explicitPct) return Number((rawVal * 100).toFixed(2));
                if (isPctColumn(s.key || s.label) || explicitPct) return Number(rawVal.toFixed(2));
                return rawVal;
              }),
            ]);
            tables.push({ title: c.title || fallbackTitle, columns: cols, rows, sourceKind: "analysis_chart" });
          } else {
            const unitSuffix = c.unit && !/[（(]/.test(c.currentLabel ?? "") ? `（${c.unit}）` : "";
            const hasPrev = allPts.some((p) => p.previous !== undefined);
            if (hasPrev) {
              const prevBase = preserveRaw ? (c.previousLabel ?? "上期") : formatArtifactColumnHeader(c.previousLabel ?? "上期");
              const curBase = preserveRaw ? (c.currentLabel ?? "本期") : formatArtifactColumnHeader(c.currentLabel ?? "本期");
              tables.push({
                title: c.title || fallbackTitle,
                columns: [
                  dim,
                  /[（(]/.test(prevBase) ? prevBase : `${prevBase}${unitSuffix}`,
                  /[（(]/.test(curBase) ? curBase : `${curBase}${unitSuffix}`,
                  c.changeLabel ?? "变动",
                ],
                rows: allPts.map((p) => [p.label, p.previous ?? null, p.value ?? null, p.change ?? null]),
                sourceKind: "analysis_chart",
              });
            } else {
              const curBase = preserveRaw ? (c.currentLabel ?? c.title) : formatArtifactColumnHeader(c.currentLabel ?? c.title);
              tables.push({
                title: c.title || fallbackTitle,
                columns: [dim, /[（(]/.test(curBase) ? curBase : `${curBase}${unitSuffix}`],
                rows: allPts.map((p) => [p.label, p.value ?? null]),
                sourceKind: "analysis_chart",
              });
            }
          }
        } else {
          // Fallback for loose/uppercase/extended analysis fences: convert to readable GFM then extract tables.
          const fallbackMd = renderAnalysisFencesToReadableMarkdown(blockLines.join("\n"));
          if (fallbackMd && fallbackMd !== blockLines.join("\n")) {
            const nested = extractReportTablesForXlsx(fallbackMd, fallbackTitle, options);
            for (const t of nested) tables.push(t);
          }
        }
      }
      continue;
    }

    if (line.trim().includes("|") && i + 1 < lines.length && GFM_SEPARATOR_RE.test(lines[i + 1] ?? "")) {
      const rawHeaders = parseGfmRow(line);
      const headers = preserveRaw ? rawHeaders : rawHeaders.map((h) => formatArtifactColumnHeader(h));
      i += 2;
      const rows: Array<Array<string | number | null>> = [];
      while (i < lines.length && (lines[i] ?? "").trim().includes("|")) {
        const rawCells = parseGfmRow(lines[i]!);
        rows.push(rawHeaders.map((h, idx) => {
          const val = parseCellValue(rawCells[idx] ?? "");
          if (typeof val === "number" && !preserveRaw) {
            if (isCentsColumn(h)) return Number((val / 100).toFixed(2));
            if (isRateColumn(h)) return Number((val * 100).toFixed(2));
            if (isPctColumn(h)) return Number(val.toFixed(2));
          }
          return val;
        }));
        i += 1;
      }
      if (headers.length && rows.length) {
        tables.push({
          title: `${fallbackTitle}${tables.length ? `_${tables.length + 1}` : ""}`,
          columns: headers,
          rows,
          sourceKind: "markdown_table",
        });
      }
      continue;
    }
    i += 1;
  }

  return tables;
}

export type DeliverablePrecheckInput = {
  markdown?: string;
  html?: string;
  tables?: Array<{ title?: string; columns: string[]; rows: Array<Array<string | number | boolean | null | undefined>> }>;
  formulaCells?: Array<{ cell: string; formula: string; cachedValue: string | number | null | undefined }>;
};

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === "number" && Number.isFinite(val)) return val;
  if (typeof val === "string") {
    const cleaned = val.trim().replace(/[¥￥,]/g, "").replace(/\s*(?:元|万元|件|台|单|人|次|%)$/, "");
    if (/^[+-]?\d+(?:\.\d+)?$/.test(cleaned)) {
      const n = Number(cleaned);
      if (Number.isFinite(n)) return n;
    }
  }
  return null;
}

/**
 * Run the 4 deterministic pre-delivery quality gates before exporting MD/HTML/XLSX:
 * header, totals, formula cache, and HTML view cleanliness.
 */
export function runDeliverablePrecheck(input: DeliverablePrecheckInput): DeliverablePrecheckResult {
  const readableMd = input.markdown ? renderAnalysisFencesToReadableMarkdown(input.markdown) : "";
  // Inspect RAW untranslated GFM headers so bare technical column names like `netSalesCents` are caught!
  const derivedTables = input.tables ?? (input.markdown ? extractReportTablesForXlsx(readableMd, "报告数据", { preserveRawHeaders: true }) : []);

  // 1. Header check
  const headerIssues: string[] = [];
  for (const tbl of derivedTables) {
    for (const col of tbl.columns) {
      if (isInternalTechnicalHeader(col)) {
        headerIssues.push(`表格「${tbl.title || "数据表"}」含未翻译内部列名：${col}`);
      }
    }
  }

  // 2. Totals & non-additive check
  const totalsIssues: string[] = [];
  for (const tbl of derivedTables) {
    const totalRowIndices = tbl.rows
      .map((row, idx) => (typeof row[0] === "string" && SUMMARY_ROW_RE.test(row[0].replace(/\*\*/g, "").trim()) ? idx : -1))
      .filter((idx) => idx >= 0);
    if (!totalRowIndices.length) continue;
    const totalIdx = totalRowIndices[totalRowIndices.length - 1]!;
    const detailRows = tbl.rows.filter((_, idx) => !totalRowIndices.includes(idx));
    const totalRow = tbl.rows[totalIdx]!;
    for (let c = 1; c < tbl.columns.length; c += 1) {
      const header = tbl.columns[c] ?? "";
      const reportedTotal = toFiniteNumber(totalRow[c]);
      if (reportedTotal === null) continue;
      const detailNums = detailRows.map((r) => toFiniteNumber(r[c])).filter((n): n is number => n !== null);
      if (detailNums.length < 2) continue;
      const naiveSum = detailNums.reduce((acc, n) => acc + n, 0);
      if (NON_ADDITIVE_HEADER_RE.test(header)) {
        if (Math.abs(reportedTotal - naiveSum) <= 0.01 && Math.abs(naiveSum) > 0) {
          totalsIssues.push(`「${header}」为不可直接相加指标，合计行疑为简单求和（${reportedTotal}）`);
        }
        continue;
      }
      if (detailNums.length === detailRows.length && Math.abs(reportedTotal - naiveSum) > 0.05) {
        totalsIssues.push(`「${header}」合计行（${reportedTotal}）与明细求和（${Number(naiveSum.toFixed(2))}）不一致`);
      }
    }
  }

  // 3. Formula cache check
  const formulaIssues: string[] = [];
  if (input.formulaCells?.length) {
    for (const fc of input.formulaCells) {
      if (fc.formula && (fc.cachedValue === null || fc.cachedValue === undefined || fc.cachedValue === "")) {
        formulaIssues.push(`公式单元格 ${fc.cell}（${fc.formula}）缺少缓存值`);
      }
    }
  }

  // 4. HTML view & raw JSON check
  const htmlIssues: string[] = [];
  const checkTarget = input.html ?? readableMd;
  if (containsRawStructuredJsonLeak(checkTarget)) {
    htmlIssues.push("检测到未转换的裸露 ```analysis / ```clarify 或原始 JSON 数据");
  }
  if (/\[object Object\]/.test(checkTarget)) {
    htmlIssues.push("检测到 [object Object] 异常占位符");
  }
  if (/\b(?:NaN|Infinity|-Infinity)\b/.test(checkTarget)) {
    htmlIssues.push("检测到 NaN / Infinity 异常数值");
  }
  if (/\bundefined\b/.test(checkTarget)) {
    htmlIssues.push("检测到 undefined 未渲染占位");
  }
  if (input.html && /<svg\b[^>]*>\s*<\/svg>/i.test(input.html)) {
    htmlIssues.push("检测到空 <svg> 图表容器");
  }

  const checks: DeliverablePrecheckItem[] = [
    { id: "header", label: "表头", passed: headerIssues.length === 0, issues: headerIssues },
    { id: "totals", label: "合计", passed: totalsIssues.length === 0, issues: totalsIssues },
    { id: "formula_cache", label: "公式缓存", passed: formulaIssues.length === 0, issues: formulaIssues },
    { id: "html_view", label: "看版", passed: htmlIssues.length === 0, issues: htmlIssues },
  ];
  const allIssues = checks.flatMap((c) => c.issues);
  return {
    ok: allIssues.length === 0,
    summary: allIssues.length === 0
      ? "已通过交付自检（表头·合计·数值·看版）"
      : `交付自检发现 ${allIssues.length} 项待核对`,
    checks,
    issues: allIssues,
  };
}
