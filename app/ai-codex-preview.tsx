"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { PiFile } from "./ai-pi-agent-view";
import { canReadPiFile } from "./ai-codex-download";
import { sha256 } from "./ai-codex-transfer";
import { CustomHtml } from "./ai-codex-html";
import { readReport, CodexReport } from "./ai-codex-report";
import { formatAttachmentSize } from "./ai-image-attachments";

const MIB = 1024 * 1024;
const OFFICE = "application/vnd.openxmlformats-officedocument.";
const types = new Map<string, string>([
  ["docx", OFFICE + "wordprocessingml.document"], ["pptx", OFFICE + "presentationml.presentation"],
  ["xlsx", OFFICE + "spreadsheetml.sheet"], ["zip","application/zip"], ["pdf","application/pdf"],
  ["png","image/png"], ["jpg","image/jpeg"], ["jpeg","image/jpeg"], ["webp","image/webp"],
  ["html","text/html"], ["htm","text/html"], ["md","text/markdown"], ["txt","text/plain"],
  ["json","application/json"], ["csv","text/csv"], ["tsv","text/tab-separated-values"],
]);
const extension = (file: PiFile) => file.fileName.split(".").at(-1)?.toLowerCase() || "";
const mime = (value?: string | null) => value?.split(";")[0].trim().toLowerCase() ?? "";
type Resource = { id: string; url: string; type: string; size: number; digest: string; ext: string; approved: boolean };
type Sheet = { name: string; formulas?: Record<string, string>; rows: (string | number | null)[][]; truncated: boolean };
type View = { src?: string; text?: string; sheets?: Sheet[]; report?: ReturnType<typeof readReport>; error?: string };
class AccessDenied extends Error {}

// Only bounded text can be displayed from legacy files. The browser never
// decodes an unverified image/PDF or parses an Office/ZIP container itself.
function resource(file: PiFile): Resource | string {
  if (!canReadPiFile(file)) return file.validationReason || "文件尚未通过校验，请稍后重试。";
  const ext = extension(file);
  const expected = types.get(ext);
  const original = mime(file.mimeType);
  const derived = ["docx", "pptx", "xlsx", "zip"].includes(ext);
  const approved = file.validationStatus === "passed";
  if (!expected) return "此格式暂不支持预览。";
  if (!approved && (derived || ext === "pdf" || expected.startsWith("image/"))) return "历史文件未完成安全校验，仅支持下载原件。";
  if (original !== expected && !(expected.startsWith("text/") &&
      ["text/plain", "application/octet-stream", "application/vnd.ms-excel", "text/x-markdown"].includes(original))) {
    return "文件格式与内容类型不一致，无法预览。";
  }
  if (derived && file.previewStatus !== "ready") {
    return file.previewStatus === "pending" ? "正在制作预览，请稍后重试。" : file.validationReason || "暂时没有可用的预览，请下载原件。";
  }
  const type = derived ? mime(file.previewMime) : original;
  if (derived && type !== (["xlsx", "zip"].includes(ext) ? "application/json" : "application/pdf")) {
    return "预览类型不匹配。";
  }
  const size = derived ? file.previewSize : file.sizeBytes;
  const digest = derived ? file.previewSha256 : file.sha256;
  if (!size || !Number.isSafeInteger(size) || size < 1 || size > (derived ? 10 : 20) * MIB ||
      !digest || !/^[a-f0-9]{64}$/i.test(digest)) return "文件超出预览限制或缺少校验信息。";
  return { id: file.id, ext, type, size, digest: digest.toLowerCase(), approved,
    url: "/api/ai/pi/files/" + encodeURIComponent(file.id) + "/content" + (derived ? "?preview=1" : "") };
}

async function content(source: Resource, signal: AbortSignal) {
  const response = await fetch(source.url, { signal, cache: "no-store", redirect: "error" });
  if ([401, 403, 404].includes(response.status)) throw new AccessDenied("当前文件已不可访问。");
  if (!response.ok || !response.body) throw Error("读取文件失败，请稍后重试。");
  const reader = response.body.getReader();
  try {
    const length = response.headers.get("content-length");
    const digest = response.headers.get("x-ai-sha256");
    if (mime(response.headers.get("content-type")) !== source.type ||
        (length && !response.headers.get("content-encoding") && Number(length) !== source.size) ||
        (digest && digest.toLowerCase() !== source.digest)) throw Error("文件响应与记录不一致。");
    const bytes = new Uint8Array(source.size);
    let offset = 0;
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      if (offset + value.length > bytes.length) throw Error("文件超过预期大小。");
      bytes.set(value, offset);
      offset += value.length;
    }
    if (offset !== bytes.length || await sha256(bytes.buffer) !== source.digest) throw Error("文件完整性校验失败。");
    return bytes;
  } finally {
    await reader.cancel().catch(() => {});
  }
}

function sheetsFromJson(raw: string): Sheet[] {
  const sheets = JSON.parse(raw)?.sheets;
  if (!Array.isArray(sheets) || !sheets.length || sheets.length > 128 || !sheets.every(s =>
    s && typeof s.name === "string" && s.name.length <= 255 && Array.isArray(s.rows) && s.rows.length <= 2001 &&
    s.rows.every((row: unknown) => Array.isArray(row) && row.length <= 80 &&
      row.every(v => v === null || Number.isFinite(v) || (typeof v === "string" && v.length <= 65_535))) &&
    (s.formulas == null || (typeof s.formulas === "object" && !Array.isArray(s.formulas) &&
      Object.entries(s.formulas).every(([cell, value]) => /^[A-Z]{1,3}[1-9]\d{0,6}$/.test(cell)
        && typeof value === "string" && value.length <= 4096))))) throw Error("工作表预览格式有误。");
  return sheets;
}

// Parse a bounded window. Keep escaped quotes and quoted newlines intact.
function delimited(raw: string, ext: string): Sheet {
  const delimiter = ext === "tsv" ? "\t" : ",";
  const rows: string[][] = [];
  let row: string[] = [], cell = "", quoted = false, truncated = raw.length > 500_000;
  const limit = Math.min(raw.length, 500_000);
  for (let i = 0; i < limit; i++) {
    const ch = raw[i];
    if (ch === '"') {
      if (quoted && raw[i + 1] === '"') { cell += '"'; ++i; }
      else quoted = !quoted;
    } else if (!quoted && (ch === delimiter || ch === "\n" || ch === "\r")) {
      if (row.length < 80) row.push(cell);
      else truncated = true;
      cell = "";
      if (ch !== delimiter) {
        if (ch === "\r" && raw[i + 1] === "\n") ++i;
        rows.push(row); row = [];
        if (rows.length === 200) { truncated ||= i + 1 < raw.length; break; }
      }
    } else cell += ch;
  }
  if (row.length || cell || quoted) {
    if (row.length < 80) row.push(cell);
    else truncated = true;
    rows.push(row);
  }
  return { name: ext.toUpperCase(), rows, truncated };
}

function decode(source: Resource, bytes: Uint8Array<ArrayBuffer>): View {
  const {type, ext} = source;
  if (type === "application/pdf" || type.startsWith("image/")) {
    const head = String.fromCharCode(...bytes.subarray(0, 12));
    const matches = type === "application/pdf" ? head.startsWith("%PDF-") :
      type === "image/png" ? head.startsWith("\x89PNG\r\n\x1a\n") :
      type === "image/jpeg" ? head.startsWith("\xff\xd8\xff") :
      type === "image/webp" && head.startsWith("RIFF") && head.endsWith("WEBP");
    if (!matches) throw Error("文件标识与类型不一致。");
    return {src: URL.createObjectURL(new Blob([bytes], {type}))};
  }
  let raw: string;
  try { raw = new TextDecoder("utf-8", {fatal: true}).decode(bytes); }
  catch { throw Error("仅支持 UTF-8 编码的文本预览。"); }
  if (ext === "xlsx" || ext === "zip") return {sheets: sheetsFromJson(raw)};
  if (ext === "csv" || ext === "tsv") return {sheets: [delimited(raw, ext)]};
  const report = source.approved && type === "text/html" ? readReport(raw) : null;
  if (!report && source.approved && type === "text/html") return {text: raw};
  return {report, text: raw.slice(0, 500_000) + (raw.length > 500_000 ? "\n…仅显示前 50 万字符" : "")};
}

function usePreview(source: Resource | null, onDenied?: () => void) {
  const denied = useRef(onDenied);
  useEffect(() => { denied.current = onDenied; }, [onDenied]);
  const [view, setView] = useState<View>({});
  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 60_000);
    let disposed = false, src = "";
    void content(source, controller.signal).then(bytes => {
      if (disposed) return;
      const result = decode(source, bytes);
      src = result.src ?? "";
      setView(result);
    }).catch(cause => {
      if (disposed) return;
      if (cause instanceof AccessDenied) denied.current?.();
      setView({ error: controller.signal.aborted ? "读取文件超时，请稍后重试。" :
        cause instanceof Error ? cause.message : "预览失败。" });
    }).finally(() => clearTimeout(timer));
    return () => {
      disposed = true;
      clearTimeout(timer); controller.abort();
      if (src) URL.revokeObjectURL(src);
    };
  }, [source]);
  return view;
}

function column(index: number) {
  let label = "";
  for (let n = index + 1; n; n = Math.floor((n - 1) / 26)) label = String.fromCharCode(65 + (n - 1) % 26) + label;
  return label;
}

function Sheets({ sheets }: { sheets: Sheet[] }) {
  const [index, setIndex] = useState(0);
  const [page, setPage] = useState(0);
  const [cell, setCell] = useState("");
  const sheet = sheets[index];
  const offset = page * 50;
  const rows = sheet.rows.slice(offset, offset + 50);
  const width = Math.max(0, ...rows.map(r => r.length));
  return <div className="cx-sheet">
    <div className="cx-preview-toolbar">
      <select aria-label="工作表" value={index} onChange={e => {setIndex(Number(e.target.value)); setCell(""); setPage(0);}}>
        {sheets.map((s,i) => <option key={i} value={i}>{s.name}</option>)}
      </select>
      <span>{sheet.rows.length} 行{sheet.truncated && " · 部分预览"}</span>
      <button type="button" className="ai-workbench-text" disabled={!page} onClick={() => {setPage(page-1);setCell("");}}>上一页</button>
      第 {page+1} 页
      <button type="button" className="ai-workbench-text" disabled={offset+50 >= sheet.rows.length} onClick={() => {setPage(page+1);setCell("");}}>下一页</button>
    </div>
    <pre aria-live="polite">{cell || "选择单元格查看预览值和可用公式，完整内容请下载原件。"}</pre>
    <div className="cx-table-wrap" key={index + ":" + page}>
      <table data-column-filter-scope="none">
        <thead><tr><th>#</th>{Array.from({length: width}, (_, i) => <th key={i}>{column(i)}</th>)}</tr></thead>
        <tbody>{rows.map((row,i) => <tr key={i}><th scope="row">{offset + i + 1}</th>{row.map((value,j) => {
          const address = column(j) + (offset + i + 1);
          const formula = sheet.formulas?.[address];
          return <td key={j}><button type="button" title={address} className={formula ? "has-formula" : ""}
            onClick={() => setCell(sheet.name + " · " + address + "　" + (value ?? "") + (formula ? "\n公式　" + formula : ""))}>
            {value ?? "　"}
          </button></td>;
        })}</tr>)}</tbody>
      </table>
    </div>
  </div>;
}

// Keyed by the full immutable resource, so polling session metadata does not
// restart a request and a file change never paints the previous payload.
function Loaded({ resource, onDenied, thumbnail = false }: {
  resource: Resource; onDenied?: () => void; thumbnail?: boolean;
}) {
  const [source] = useState(resource);
  const [zoom, setZoom] = useState(100);
  const view = usePreview(source, onDenied);
  if (thumbnail) return view.src ? <img src={view.src} alt=""/> : <>{source.ext.toUpperCase()}</>;
  if (view.error) return <p role="alert">{view.error}</p>;
  if (view.src && source.type === "application/pdf") return <>
    <small>{source.ext === "docx" ? "预览分页可能与 WPS 不同，请按章节或表格标题定位。" : "使用浏览器 PDF 阅读器翻页。"}若无法显示，请下载原件查看。</small>
    <iframe className="cx-pdf" src={view.src + "#toolbar=1"} title="分页 PDF 预览" referrerPolicy="no-referrer"/>
  </>;
  if (view.src) return <>
    <label className="cx-preview-toolbar">缩放 {zoom}%
      <input type="range" min="25" max="300" step="5" value={zoom} onChange={e => setZoom(+e.target.value)}/>
    </label>
    <div className="cx-image"><img src={view.src} alt="图片原件" style={{width: zoom + "%"}}/></div>
  </>;
  if (view.sheets) return <Sheets sheets={view.sheets}/>;
  if (view.report) return <CodexReport report={view.report} source={view.text ?? ""}
    fileId={source.id} sha256={source.digest} onDenied={onDenied}/>;
  if (view.text !== undefined && source.approved && source.type === "text/html")
    return <CustomHtml source={view.text} fileId={source.id} sha256={source.digest} onDenied={onDenied}/>;
  if (view.text !== undefined) return <>
    {["html", "htm"].includes(source.ext) && <small>仅显示源码，未执行文件脚本。</small>}
    <pre>{view.text}</pre>
  </>;
  return <p role="status">正在读取并核对文件摘要…</p>;
}

// Use the exact same authorization, size, type and digest checks as a single preview.
// Never mount a report or execute an HTML preview while comparing files.
export function ComparisonPane({file, onDenied}: {file: PiFile; onDenied: () => void}) {
  const source = resource(file);
  if (typeof source === "string") return <p role="status">{source}</p>;
  if (!source.approved || !["docx","pptx","pdf","xlsx","png","jpeg","jpg","webp","csv","tsv","txt","md"].includes(source.ext)) {
    return <p>此版本不支持并排预览。</p>;
  }
  return <Loaded key={JSON.stringify(source)} resource={source} onDenied={onDenied}/>;
}

export function CodexThumbnail({ file, onDenied }: { file: PiFile; onDenied?: () => void }) {
  const node = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(false);
  const source = resource(file);
  const available = typeof source !== "string" && source.type.startsWith("image/") && source.size <= 2 * MIB;
  useEffect(() => {
    if (!available || !node.current || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(entries => setVisible(!!entries.at(-1)?.isIntersecting));
    observer.observe(node.current);
    return () => observer.disconnect();
  }, [available]);
  return <span className="cx-thumbnail" ref={node} aria-hidden="true">
    {available && visible ? <Loaded key={JSON.stringify(source)} resource={source} thumbnail onDenied={onDenied}/>
      : extension(file).toUpperCase().slice(0,5)}
  </span>;
}

export function CodexPreview({ file, onClose, onDenied }: {
  file: PiFile; onClose: () => void; onDenied: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const source = resource(file);
  useLayoutEffect(() => {
    const node = dialog.current!;
    const opener = document.activeElement;
    node.showModal();
    return () => {
      node.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({preventScroll: true});
    };
  }, []);
  return <dialog className="cx-preview" aria-label={"预览 " + file.fileName} ref={dialog}
    onCancel={e => { e.preventDefault(); onClose(); }}
    onKeyDown={e => {
      if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
      e.preventDefault(); e.stopPropagation(); onClose();
    }}>
    <header>
      <div><strong>{file.fileName}</strong>
        <small>{formatAttachmentSize(file.sizeBytes)}{file.version ? " · v" + file.version : ""}</small>
      </div>
      {canReadPiFile(file) && <a download href={`/api/ai/pi/files/${encodeURIComponent(file.id)}/content`}>下载原件</a>}
      <button type="button" className="ai-workbench-text" aria-label="关闭预览" onClick={onClose}>关闭</button>
    </header>
    {typeof source === "string" ? <p role="status">{source}</p>
      : <Loaded key={JSON.stringify(source)} resource={source} onDenied={onDenied}/>}
  </dialog>;
}
