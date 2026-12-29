"use client";

import { createContext, isValidElement, cloneElement, memo, useContext, useRef, useState, type ReactNode } from "react";
import Markdown, { defaultUrlTransform } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";
import remarkCjkFriendlyGfmStrikethrough from "remark-cjk-friendly-gfm-strikethrough/parseOnly";
import type { Root } from "mdast";
import { Analysis, AnalysisQuestion, type AnalysisOptions } from "./ai-codex-analysis";
import { fromTable, parseAnalysisBlock, type Data } from "@/lib/ai/codex-analysis";
import { visibleAiMarkdown } from "@/lib/ai/stream-markdown";
import { highlightTableChangeText, isChangeLabel } from "@/lib/ai/table-change-highlight";
import { buildExcelWorkbookBytes } from "@/lib/ai/ux-helpers";
import type { CanvasPayload } from "./ai-artifact-canvas";

type HastNode = { type?: string; tagName?: string; value?: string; children?: HastNode[] };
type TableMeta = { headers: string[] };
type RowMeta = { rowLabel: string; cellIndexes: WeakMap<object, number> };

const TableMetaContext = createContext<TableMeta>({ headers: [] });
const RowMetaContext = createContext<RowMeta>({ rowLabel: "", cellIndexes: new WeakMap() });

function hastText(node?: HastNode): string {
  if (!node) return "";
  if (node.type === "text" && typeof node.value === "string") return node.value;
  if (Array.isArray(node.children)) return node.children.map(hastText).join("");
  return "";
}

function extractHastHeaders(tableNode?: HastNode): string[] {
  if (!tableNode?.children) return [];
  const thead = tableNode.children.find((child) => child.type === "element" && child.tagName === "thead");
  const headerRow = thead?.children?.find((child) => child.type === "element" && child.tagName === "tr");
  if (!headerRow?.children) return [];
  return headerRow.children
    .filter((child) => child.type === "element" && (child.tagName === "th" || child.tagName === "td"))
    .map((cell) => hastText(cell).replace(/\s+/g, " ").trim());
}

function extractHastRowMeta(trNode?: HastNode): RowMeta {
  const cellIndexes = new WeakMap<object, number>();
  let rowLabel = "";
  if (trNode?.children) {
    let idx = 0;
    for (const child of trNode.children) {
      if (child.type === "element" && (child.tagName === "td" || child.tagName === "th")) {
        if (idx === 0) rowLabel = hastText(child).replace(/\s+/g, " ").trim();
        cellIndexes.set(child, idx);
        idx += 1;
      }
    }
  }
  return { rowLabel, cellIndexes };
}

function renderHighlightedCell(children: ReactNode, inChangeContext: boolean): ReactNode {
  if (typeof children === "string") {
    const segments = highlightTableChangeText(children, { inChangeContext });
    if (!segments) return children;
    return segments.map((seg, idx) =>
      seg.direction ? (
        <span
          key={idx}
          className="ai-delta-badge"
          data-direction={seg.direction}
          data-arrow={seg.hasArrow || seg.direction === "flat" ? "0" : "1"}
        >
          {seg.text}
        </span>
      ) : (
        seg.text
      ),
    );
  }
  if (Array.isArray(children)) {
    return children.map((child, idx) => {
      const rendered = renderHighlightedCell(child, inChangeContext);
      return isValidElement(rendered) ? cloneElement(rendered, { key: rendered.key ?? idx }) : rendered;
    });
  }
  if (isValidElement<{ children?: ReactNode }>(children) && children.props.children !== undefined) {
    const tag = typeof children.type === "string" ? children.type : "";
    if (tag === "code" || tag === "a") return children;
    const next = renderHighlightedCell(children.props.children, inChangeContext);
    return next === children.props.children ? children : cloneElement(children, undefined, next);
  }
  return children;
}

const EVIDENCE_TAG_RE = /\[#E([1-9]\d?)\]/g;

const EvidenceHandlerContext = createContext<((evidenceId: string) => void) | undefined>(undefined);
const CodexMapContext = createContext<CodexLinks | undefined>(undefined);

function MarkdownAnchor({
  href,
  children,
}: {
  href?: string;
  children?: ReactNode;
  node?: unknown;
}) {
  const codex = useContext(CodexMapContext);
  return codex ? codexLink(codex, href ?? "", children) : <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>;
}

function renderEvidenceInlineNodes(children: ReactNode, onSelectEvidence?: (evidenceId: string) => void): ReactNode {
  if (!onSelectEvidence) return children;
  if (typeof children === "string") {
    if (!children.includes("[#E")) return children;
    const parts: ReactNode[] = [];
    let lastIndex = 0;
    let match: RegExpExecArray | null;
    EVIDENCE_TAG_RE.lastIndex = 0;
    while ((match = EVIDENCE_TAG_RE.exec(children)) !== null) {
      if (match.index > lastIndex) parts.push(children.slice(lastIndex, match.index));
      const evidenceId = `#E${match[1]}`;
      parts.push(
        <button
          key={`ev-${match.index}-${evidenceId}`}
          type="button"
          className="ai-evidence-inline-pill"
          data-evidence-id={evidenceId}
          title={`核对原始依据 ${evidenceId}`}
          onClick={() => onSelectEvidence(evidenceId)}
        >
          {evidenceId}
        </button>,
      );
      lastIndex = match.index + match[0].length;
    }
    if (parts.length === 0) return children;
    if (lastIndex < children.length) parts.push(children.slice(lastIndex));
    return parts;
  }
  if (Array.isArray(children)) {
    return children.map((child, idx) => {
      const rendered = renderEvidenceInlineNodes(child, onSelectEvidence);
      return isValidElement(rendered) ? cloneElement(rendered, { key: rendered.key ?? idx }) : rendered;
    });
  }
  if (isValidElement<{ children?: ReactNode; node?: { tagName?: string } }>(children) && children.props.children !== undefined) {
    if (children.type === MarkdownAnchor || children.props.node?.tagName === "a") return children;
    const tag = typeof children.type === "string" ? children.type : "";
    if (tag === "code" || tag === "pre" || tag === "a" || tag === "button") return children;
    const next = renderEvidenceInlineNodes(children.props.children, onSelectEvidence);
    return next === children.props.children ? children : cloneElement(children, undefined, next);
  }
  return children;
}

function HighlightedTd({ children, node, ...rest }: { children?: ReactNode; node?: unknown } & Record<string, unknown>) {
  const { headers } = useContext(TableMetaContext);
  const { rowLabel, cellIndexes } = useContext(RowMetaContext);
  const onSelectEvidence = useContext(EvidenceHandlerContext);
  const colIdx = node && typeof node === "object" ? cellIndexes.get(node) : undefined;
  const header = colIdx !== undefined ? headers[colIdx] ?? "" : "";
  const inChangeContext = isChangeLabel(header) || (colIdx !== undefined && colIdx > 0 && isChangeLabel(rowLabel));
  const highlighted = renderHighlightedCell(children, inChangeContext);
  return <td {...rest}>{renderEvidenceInlineNodes(highlighted, onSelectEvidence)}</td>;
}

function extractText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractText).join("");
  if (node && typeof node === "object" && "props" in node) {
    const props = (node as { props?: { children?: ReactNode } }).props;
    return extractText(props?.children);
  }
  return "";
}

function CodeBlock({ className, children }: { className?: string; children?: ReactNode }) {
  const [copied, setCopied] = useState(false);
  const langMatch = /language-([a-zA-Z0-9_+-]+)/.exec(className || "");
  const language = langMatch ? langMatch[1]!.toLowerCase() : "";
  const raw = extractText(children).replace(/\n$/, "");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(raw);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* Clipboard unavailable in headless or restricted contexts. */ }
  };
  return (
    <div className="ai-code-block">
      <div className="ai-code-block-head">
        <span>{language || "代码"}</span>
        <button type="button" className="ai-code-copy-btn" onClick={() => void copy()}>
          {copied ? "已复制" : "复制代码"}
        </button>
      </div>
      <pre><code className={className}>{children}</code></pre>
    </div>
  );
}

function extractDomTable(table: HTMLTableElement | null): { columns: string[]; rows: string[][] } | null {
  if (!table) return null;
  const allRows = Array.from(table.querySelectorAll("tr")).map((tr) =>
    Array.from(tr.querySelectorAll("th,td")).map((cell) => (cell.textContent ?? "").replace(/\s+/g, " ").trim()),
  );
  if (allRows.length < 2) return null;
  const columns = allRows[0] ?? [];
  const rows = allRows.slice(1);
  if (!columns.length) return null;
  return { columns, rows };
}

function TableBlock({
  children,
  expand,
  onOpenCanvas,
}: {
  children?: ReactNode;
  expand?: boolean;
  onOpenCanvas?: (payload: CanvasPayload) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const tableRef = useRef<HTMLTableElement>(null);
  const [copied, setCopied] = useState(false);
  const copyTsv = async () => {
    const table = tableRef.current;
    if (!table) return;
    const rows = Array.from(table.querySelectorAll("tr")).map((tr) =>
      Array.from(tr.querySelectorAll("th,td"))
        .map((cell) => (cell.textContent ?? "").replace(/\s+/g, " ").trim().replace(/\t/g, " "))
        .join("\t"),
    );
    try {
      await navigator.clipboard.writeText(rows.join("\n"));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* Clipboard unavailable. */ }
  };
  const exportXlsx = () => {
    const extracted = extractDomTable(tableRef.current);
    if (!extracted) return;
    const bytes = buildExcelWorkbookBytes(extracted.columns, extracted.rows, "AI表格导出");
    const safeBuffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    const blob = new Blob([safeBuffer], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `AI表格_${new Date().toISOString().slice(0, 10)}.xlsx`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const openInCanvas = () => {
    if (!onOpenCanvas) return;
    const extracted = extractDomTable(tableRef.current);
    if (!extracted) return;
    onOpenCanvas({
      kind: "table",
      artifact: {
        id: `md-table-${Date.now()}`,
        title: `${extracted.columns[0] || "回复"}明细表`,
        sourceTool: "回复表格",
        columns: extracted.columns,
        rows: extracted.rows,
        rowCount: extracted.rows.length,
        truncated: false,
        fileName: `AI表格_${new Date().toISOString().slice(0, 10)}.csv`,
        downloadUrl: "",
      },
    });
  };
  return (
    <div className="ai-workbench-table-wrap">
      <div className="ai-workbench-table-tools">
        {onOpenCanvas && (
          <button type="button" className="ai-table-copy-btn" onClick={openInCanvas}>
            打开图表画布
          </button>
        )}
        <button type="button" className="ai-table-copy-btn" onClick={exportXlsx}>
          导出 XLSX
        </button>
        {expand && <button type="button" className="ai-table-copy-btn" onClick={() => { setExpanded(true); dialog.current?.showModal(); }}>放大表格</button>}
        {expand && <dialog ref={dialog} className="cx-table-dialog" aria-label="放大表格" onClose={() => setExpanded(false)}>
          <button type="button" className="ai-table-copy-btn" onClick={() => dialog.current?.close()}>关闭</button>
          {expanded && <TableBlock>{children}</TableBlock>}
        </dialog>}
        <button type="button" className="ai-table-copy-btn" onClick={() => void copyTsv()}>
          {copied ? "已复制表格（可粘贴 Excel）" : "复制表格"}
        </button>
      </div>
      <div className="ai-workbench-table">
        <table ref={tableRef} data-column-filter-scope="none">{children}</table>
      </div>
    </div>
  );
}

export type CodexLinks = { open: (url: string) => (() => void) | undefined };

function codexLink(links: CodexLinks, url: string, children: ReactNode, image = false) {
  if (!image && /^https?:\/\//i.test(url)) {
    return <a href={url} target="_blank" rel="noopener noreferrer">{children}</a>;
  }
  const open = links.open(url);
  return open ? <button className="cx-inline-file" type="button" onClick={open}>{children}</button>
    : <span>{children}</span>;
}

function AiMarkdownInner({ content, partial = false, expandTables = false, codex, analysis, onOpenTableCanvas, onSelectEvidence }: {
  content: string; partial?: boolean; expandTables?: boolean; codex?: CodexLinks; analysis?: AnalysisOptions; onOpenTableCanvas?: (payload: CanvasPayload) => void; onSelectEvidence?: (evidenceId: string) => void;
}) {
  // Inspect real Markdown nodes so an example inside another code block
  // cannot suppress a chart. Positions still point to the unmodified reply.
  const ready = Boolean(analysis && !analysis.waiting && !partial);
  const blocks = new Map<number, Data | null>();
  const summary = {hasChart:false};
  const inspectAnalysis = () => (tree: Root) => {
    if (!ready) return;
    const nodes = tree.children;
    let index = -1;
    nodes.forEach((node, i) => {
      if (node.type !== "code" || node.lang !== "analysis") return;
      const start = node.position?.start.offset, end = node.position?.end.offset;
      if (start == null || end == null || end - start > 65_000) return;
      const data = parseAnalysisBlock(content.slice(start,end), node.value);
      blocks.set(start, data);
      if (data?.chart) summary.hasChart = true;
      index = i;
    });
    // Place the single KPI card + trend analysis block right after the opening
    // heading and lead sentence (above summary tables, lists, and source notes)
    // so replies always follow the top-cards -> chart -> table executive layout.
    const first = nodes[0]?.type === "heading" ? 1 : 0;
    const leadEnd = nodes[first]?.type === "paragraph" ? first + 1 : first;
    const single = blocks.size === 1 ? blocks.values().next().value : undefined;
    if (single?.metrics.length && index > leadEnd) {
      const between = nodes.slice(leadEnd, index);
      if (between.every((n) => n.type === "table" || n.type === "list" || n.type === "paragraph" || n.type === "blockquote")) {
        nodes.splice(leadEnd, 0, ...nodes.splice(index, 1));
      }
    }
    // Keep a single suggested question at the end of a multi-part answer.
    // Supply a literal text node, never parse model text as HTML or Markdown.
    if (single?.next && nodes.at(-1)?.type !== "code") {
      nodes.push({type:"paragraph",data:{hName:"aside"},children:[{type:"text",value:single.next}]});
      delete single.next;
    }
  };
  return (
    <CodexMapContext.Provider value={codex}>
    <EvidenceHandlerContext.Provider value={partial ? undefined : onSelectEvidence}>
    <div className="ai-workbench-markdown">
      <Markdown
        remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkCjkFriendlyGfmStrikethrough, inspectAnalysis]}
        urlTransform={url => codex && url.startsWith("sandbox:/") ? url : defaultUrlTransform(url)}
        skipHtml
        components={{
          p: ({ children, node: _node, ...rest }) => { void _node; return <p {...rest}>{renderEvidenceInlineNodes(children, partial ? undefined : onSelectEvidence)}</p>; },
          li: ({ children, node: _node, ...rest }) => { void _node; return <li {...rest}>{renderEvidenceInlineNodes(children, partial ? undefined : onSelectEvidence)}</li>; },
          blockquote: ({ children, node: _node, ...rest }) => { void _node; return <blockquote {...rest}>{renderEvidenceInlineNodes(children, partial ? undefined : onSelectEvidence)}</blockquote>; },
          aside: ({ children }) => ready ? <aside className="cx-analysis">
            <AnalysisQuestion question={extractText(children)} followUp={analysis?.followUp}/>
          </aside> : <aside>{children}</aside>,
          table: ({ children, node }) => {
            const start = node?.position?.start.offset;
            const end = node?.position?.end.offset;
            const data = ready && start != null && end != null && !summary.hasChart
              ? fromTable(content.slice(start,end)) : null;
            const headers = extractHastHeaders(node as unknown as HastNode | undefined);
            return <>
              {data && <Analysis data={blocks.size ? {...data, metrics:[]} : data} {...analysis} originalTable/>}
              <TableMetaContext.Provider value={{ headers }}>
                <TableBlock expand={expandTables && !partial} onOpenCanvas={!partial ? onOpenTableCanvas : undefined}>{children}</TableBlock>
              </TableMetaContext.Provider>
            </>;
          },
          tr: ({ children, node }) => {
            const rowMeta = extractHastRowMeta(node as unknown as HastNode | undefined);
            return <RowMetaContext.Provider value={rowMeta}><tr>{children}</tr></RowMetaContext.Provider>;
          },
          td: ({ children, node, ...rest }) => <HighlightedTd node={node} {...rest}>{children}</HighlightedTd>,
          pre: ({ children, node }) => {
            const first = Array.isArray(children) ? children[0] : children;
            if (first && typeof first === "object" && "props" in first) {
              const codeProps = (first as { props?: { className?: string; children?: ReactNode } }).props;
              if (codeProps?.className === "language-clarify" && (partial || analysis?.waiting)) {
                return <span className="ai-workbench-stage">正在整理确认选项…</span>;
              }
              if (analysis && codeProps?.className === "language-analysis") {
                if (partial || analysis?.waiting) return <span className="ai-workbench-stage">正在整理图表…</span>;
                const start = node?.position?.start.offset;
                const end = node?.position?.end.offset;
                if (analysis && start != null && end != null && end - start <= 65_000) {
                  const data = blocks.has(start) ? blocks.get(start)
                    : parseAnalysisBlock(content.slice(start,end), extractText(codeProps.children));
                  if (data) return <Analysis data={data} {...analysis}/>;
                }
                if (analysis) return analysis.truncated ? (
                  <span className="ai-workbench-stage" role="status">历史消息较长，点击下方「展开完整回复」后展示图表。</span>
                ) : <details className="cx-analysis-error">
                  <summary>分析数据格式不完整，查看原文</summary>
                  <CodeBlock className={codeProps.className}>{codeProps.children}</CodeBlock>
                </details>;
              }
              return <CodeBlock className={codeProps?.className}>{codeProps?.children}</CodeBlock>;
            }
            return <pre>{children}</pre>;
          },
          a: MarkdownAnchor,
          img: ({ alt, src }) => codex ? codexLink(codex, typeof src === "string" ? src : "", alt || "查看图片", true) : <span className="ai-workbench-image-note">[图片：{alt || "请查看关联产物"}]</span>,
        }}
      >
        {visibleAiMarkdown(content, partial)}
      </Markdown>
    </div>
    </EvidenceHandlerContext.Provider>
    </CodexMapContext.Provider>
  );
}

const AiMarkdown = memo(AiMarkdownInner);
export default AiMarkdown;
