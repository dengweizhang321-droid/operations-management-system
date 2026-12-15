"use client";

import { useRef, useState, type ReactNode } from "react";
import Markdown, { defaultUrlTransform } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";
import remarkCjkFriendlyGfmStrikethrough from "remark-cjk-friendly-gfm-strikethrough/parseOnly";
import { Analysis, renderAnalysis, type AnalysisOptions } from "./ai-codex-analysis";
import { fromTable } from "@/lib/ai/codex-analysis";
import { visibleAiMarkdown } from "@/lib/ai/stream-markdown";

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

function TableBlock({ children, expand }: { children?: ReactNode; expand?: boolean }) {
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
  return (
    <div className="ai-workbench-table-wrap">
      <div className="ai-workbench-table-tools">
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

export default function AiMarkdown({ content, partial = false, expandTables = false, codex, analysis }: {
  content: string; partial?: boolean; expandTables?: boolean; codex?: CodexLinks; analysis?: AnalysisOptions;
}) {
  return (
    <div className="ai-workbench-markdown">
      <Markdown
        remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkCjkFriendlyGfmStrikethrough]}
        urlTransform={url => codex && url.startsWith("sandbox:/") ? url : defaultUrlTransform(url)}
        skipHtml
        components={{
          table: ({ children, node }) => {
            const start = node?.position?.start.offset;
            const end = node?.position?.end.offset;
            const data = analysis && !analysis.waiting && codex && !partial && start != null && end != null && !/^(?:`{3,}|~{3,})analysis\s*$/m.test(content)
              ? fromTable(content.slice(start,end)) : null;
            return <>
              {data && <Analysis data={data} {...analysis} originalTable/>}
              <TableBlock expand={expandTables && !partial}>{children}</TableBlock>
            </>;
          },
          pre: ({ children, node }) => {
            const first = Array.isArray(children) ? children[0] : children;
            if (first && typeof first === "object" && "props" in first) {
              const codeProps = (first as { props?: { className?: string; children?: ReactNode } }).props;
              if (codex && codeProps?.className === "language-analysis") {
                if (partial || analysis?.waiting) return <span className="ai-workbench-stage">正在整理图表…</span>;
                const start = node?.position?.start.offset;
                const end = node?.position?.end.offset;
                if (analysis && start != null && end != null && end - start <= 65_000) {
                  const card = renderAnalysis(content.slice(start, end), extractText(codeProps.children), analysis);
                  if (card) return card;
                }
              }
              return <CodeBlock className={codeProps?.className}>{codeProps?.children}</CodeBlock>;
            }
            return <pre>{children}</pre>;
          },
          a: ({ href, children }) => codex ? codexLink(codex, href ?? "", children) : <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
          img: ({ alt, src }) => codex ? codexLink(codex, typeof src === "string" ? src : "", alt || "查看图片", true) : <span className="ai-workbench-image-note">[图片：{alt || "请查看关联产物"}]</span>,
        }}
      >
        {visibleAiMarkdown(content, partial)}
      </Markdown>
    </div>
  );
}
