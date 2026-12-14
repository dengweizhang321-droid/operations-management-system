"use client";

import { useRef, useState, type ReactNode } from "react";
import { renderAnalysis } from "./ai-codex-analysis";
import type { PiFile } from "./ai-pi-agent-view";
import Markdown, { defaultUrlTransform } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkCjkFriendly from "remark-cjk-friendly/parseOnly";
import remarkCjkFriendlyGfmStrikethrough from "remark-cjk-friendly-gfm-strikethrough/parseOnly";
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
        {expand && <button type="button" className="ai-table-copy-btn" onClick={() => dialog.current?.showModal()}>放大表格</button>}
        {expand && <dialog ref={dialog} className="cx-table-dialog">
          <button type="button" className="ai-table-copy-btn" onClick={() => dialog.current?.close()}>关闭</button>
          <TableBlock>{children}</TableBlock>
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

export type CodexMarkup = { files: PiFile[]; open: (file: PiFile) => void };

function localLink(href: string | undefined, children: ReactNode, codex: CodexMarkup) {
  const raw = (href ?? "").replace(/^sandbox:/, "");
  if (/^https?:\/\//i.test(raw)) return <a href={raw} target="_blank" rel="noopener noreferrer">{children}</a>;
  let path: string;
  try { path = decodeURIComponent(raw); } catch { return <span>{children}</span>; }
  const name = path.replace(/^(?:\/workspace\/outputs\/|\/mnt\/data\/|outputs\/|\.\/)/, "");
  if (!name || /(^|\/)\.\.?(\/|$)|[\\?#:]|^\//.test(name)) return <span>{children}</span>;
  const matches = codex.files.filter(f => {
    const source = (f.manifest as {sourcePath?:unknown} | null)?.sourcePath;
    return f.fileName === name || source === name || source === path;
  });
  return matches.length === 1 ? <button type="button" className="cx-inline-file" onClick={() => codex.open(matches[0]!)}>{children}</button> : <span>{children}</span>;
}

export default function AiMarkdown({ content, partial = false, codex }: { content: string; partial?: boolean; codex?: CodexMarkup }) {
  return (
    <div className="ai-workbench-markdown">
      <Markdown
        remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkCjkFriendlyGfmStrikethrough]}
        skipHtml
        urlTransform={url => codex && url.startsWith("sandbox:/") ? url : defaultUrlTransform(url)}
        components={{
          table: ({ children }) => <TableBlock expand={!!codex && !partial}>{children}</TableBlock>,
          pre: ({ children }) => {
            const first = Array.isArray(children) ? children[0] : children;
            if (first && typeof first === "object" && "props" in first) {
              const codeProps = (first as { props?: { className?: string; children?: ReactNode } }).props;
              if (codex && codeProps?.className === "language-analysis") {
                if (partial) return <span className="ai-workbench-stage">正在整理图表…</span>;
                const analysis = renderAnalysis(extractText(codeProps.children));
                if (analysis) return analysis;
              }
              return <CodeBlock className={codeProps?.className}>{codeProps?.children}</CodeBlock>;
            }
            return <pre>{children}</pre>;
          },
          a: ({ href, children }) => codex ? localLink(href, children, codex) : <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
          img: ({ alt, src }) => codex ? localLink(typeof src === "string" ? src : "", alt || "查看图片", codex) : <span className="ai-workbench-image-note">[图片：{alt || "请查看关联产物"}]</span>,
        }}
      >
        {visibleAiMarkdown(content, partial)}
      </Markdown>
    </div>
  );
}
