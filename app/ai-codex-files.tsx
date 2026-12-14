"use client";

import { useEffect, useRef, useState } from "react";
import type { PiFile } from "./ai-pi-agent-view";
import { formatAttachmentSize } from "./ai-image-attachments";
import { readReport, CodexReport } from "./ai-codex-report";
import { sha256 } from "./ai-codex-transfer";

export type FileActions = {
  open: (file: PiFile) => void; select: (file: PiFile) => void;
  selected: string[]; writable: boolean; allowOutputs: boolean; writableChunks: boolean;
};
export const canRead = (file: PiFile) => file.chunked ? file.validationStatus === "passed" : !file.validationStatus;
const url = (file: PiFile, preview = false) => "/api/ai/pi/files/" + encodeURIComponent(file.id) + "/content" + (preview ? "?preview=1" : "");
const suffix = (file: PiFile) => file.fileName.split(".").at(-1)?.toLowerCase() ?? "";
const status = (file: PiFile) => !file.chunked ? "历史文件" : file.validationStatus === "failed" ? "校验失败" : canRead(file) ? "已校验" : "校验中";
const picture = (file: PiFile) => file.chunked === true && file.validationStatus === "passed" && /^(png|jpg|jpeg|webp)$/.test(suffix(file));

const imageMime = (file: PiFile) => suffix(file) === "png" ? "image/png" : suffix(file) === "webp" ? "image/webp" : "image/jpeg";

async function content(file: PiFile, derived: boolean, signal: AbortSignal) {
  const expectedSize = derived ? file.previewSize : file.sizeBytes;
  const digest = derived ? file.previewSha256 : file.sha256;
  if (!canRead(file) || !expectedSize || expectedSize > 20 * 1024 * 1024 || !digest) throw Error("文件尚未通过校验。");
  const r = await fetch(url(file, derived), { cache: "no-store", signal });
  if (!r.ok) throw Error("无法读取文件，请检查权限或稍后重试。");
  const bytes = await r.arrayBuffer();
  if (bytes.byteLength !== expectedSize || await sha256(bytes) !== digest) throw Error("文件校验未通过。");
  return bytes;
}

function Thumbnail({file}: {file: PiFile}) {
  const ref = useRef<HTMLSpanElement>(null);
  const [src, setSrc] = useState("");
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === "undefined") return;
    let link = "";
    const controller = new AbortController();
    const observer = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      observer.disconnect();
      void content(file, false, controller.signal).then(bytes => {
        if (controller.signal.aborted) return;
        link = URL.createObjectURL(new Blob([bytes], { type: imageMime(file) }));
        setSrc(link);
      }).catch(() => {});
    });
    observer.observe(ref.current);
    return () => { observer.disconnect(); controller.abort(); if (link) URL.revokeObjectURL(link); };
  }, [file.id, file.sha256]);
  return <span ref={ref}>{src ? <img alt="" src={src}/> : suffix(file).toUpperCase()}</span>;
}

export function CodexFileCard({file, actions}: {file: PiFile; actions: FileActions}) {
  const available = canRead(file);
  const eligible = (actions.allowOutputs || file.direction === "input") && (!file.chunked || actions.writableChunks);
  return <div className="cx-file">
    <button type="button" className="cx-file-name" onClick={() => actions.open(file)}>
      {picture(file) && file.sizeBytes < 2 * 1024 * 1024 ? <Thumbnail file={file}/> : <span>{suffix(file).toUpperCase().slice(0, 5)}</span>}
      <div><strong>{file.fileName}</strong>
        <small>{file.direction === "input" ? "上传" : "产物"} · {formatAttachmentSize(file.sizeBytes)}{file.version ? " · v" + file.version : ""} · {status(file)}</small>
      </div>
    </button>
    <div className="cx-file-actions">
      {available && eligible && <button type="button" className="ai-workbench-text" disabled={!actions.writable} onClick={() => actions.select(file)}>
        {actions.selected.includes(file.id) ? "移除引用" : "引用"}
      </button>}
      {available && <a href={url(file)} download={file.fileName}>下载</a>}
    </div>
  </div>;
}

function address(row: number, col: number) {
  let label = "";
  for (let n = col + 1; n; n = Math.floor((n - 1) / 26)) label = String.fromCharCode(65 + (n - 1) % 26) + label;
  return label + (row + 1);
}

type Sheet = {name: string; formulas?: Record<string,string>; rows: (string|number|null)[][]; truncated: boolean};
type Preview = { report?: ReturnType<typeof readReport>; src?: string; text?: string; sheets?: Sheet[]; error?: string };

function csvRows(raw: string) {
  const rows: string[][] = [];
  let row: string[] = [], cell = "", quoted = false;
  for (let i = 0; i <= raw.length; i++) {
    const ch = raw[i];
    if (ch === '"') {
      if (quoted && raw[i + 1] === '"') { cell += '"'; ++i; }
      else quoted = !quoted;
    } else if (ch === undefined || !quoted && (ch === "," || ch === "\n" || ch === "\r")) {
      if (row.length < 80) row.push(cell);
      cell = "";
      if (ch !== ",") {
        if (ch === "\r" && raw[i+1] === "\n") i++;
        rows.push(row);
        row = [];
        if (rows.length === 200) break;
      }
    } else cell += ch;
  }
  return rows;
}

function Sheets({sheets}: {sheets: Sheet[]}) {
  const [index, setIndex] = useState(0);
  const sheet = sheets[index];
  const [cell, setCell] = useState("");
  if (!sheet) return <p>未返回工作表。</p>;
  return <div className="cx-sheet">
    <select aria-label="工作表" value={index} onChange={e => {setIndex(Number(e.target.value)); setCell("");}}>
      {sheets.map((s,i) => <option key={i} value={i}>{s.name}</option>)}
    </select>
    {(sheet.truncated || sheet.rows.length > 500 || sheet.rows.some(row => row.length > 100)) && <small>仅预览部分区域，完整内容请下载。</small>}
    {cell && <pre>{cell}</pre>}
    <div><table data-column-filter-scope="none"><tbody>
      {sheet.rows.slice(0, 500).map((row,i)=><tr key={i}>{row.slice(0,100).map((v,j) => <td key={j}>
        <button type="button" title={address(i,j)} onClick={() => {
          const key = address(i,j);
          const formula = sheet.formulas?.[key];
          setCell(`${sheet.name} · ${key}　${v ?? ""}` + (typeof formula === "string" ? "\n公式　" + formula : ""));
        }}>{v ?? "　"}</button>
      </td>)}</tr>)}
    </tbody></table></div>
  </div>;
}

function FilePreview({file}: {file: PiFile}) {
  const [preview, setPreview] = useState<Preview>({});
  const [zoom, setZoom] = useState(100);
  const ext = suffix(file);
  const derived = ["docx","xlsx","pptx","zip"].includes(ext);
  const image = picture(file);
  const pdf = ext === "pdf" || derived && file.previewMime === "application/pdf";
  const asText = ["csv","tsv","txt","md","json","html","htm"].includes(ext);
  const readable = canRead(file);
  const previewable = (derived && file.previewStatus === "ready") || image || asText || (pdf && file.validationStatus === "passed");
  useEffect(() => {
    if (!readable || !previewable) return;
    let link = "";
    const controller = new AbortController();
    void content(file, derived, controller.signal).then(bytes => {
      if (controller.signal.aborted) return;
      if (image || pdf) {
        link = URL.createObjectURL(new Blob([bytes], { type: pdf ? "application/pdf" : imageMime(file) }));
        setPreview({src:link});
      } else {
        const raw = new TextDecoder().decode(bytes);
        if (ext === "xlsx" || ext === "zip") {
          const {sheets} = JSON.parse(raw);
          if (!Array.isArray(sheets) || !sheets.every(s => s && typeof s.name === "string" && Array.isArray(s.rows) &&
            s.rows.every((r: unknown) => Array.isArray(r) && r.every(v => v == null || ["number","string"].includes(typeof v))))) throw Error("工作表预览格式有误。");
          setPreview({sheets});
        } else if (ext === "csv") {
          setPreview({sheets: [{name:"CSV 前 200 行，最多 80 列", rows: csvRows(raw.slice(0, 500000)), truncated:true}]});
        } else setPreview({report: ext === "html" && file.validationStatus === "passed" ? readReport(raw) : null, text:raw.slice(0, 500000) + (raw.length > 500000 ? "\n…预览已截断" : "")});
      }
    }).catch(e => { if (!controller.signal.aborted) setPreview({error:e.message}); });
    return () => { controller.abort(); if (link) URL.revokeObjectURL(link); };
  }, [file.id, file.sha256, file.previewSha256, previewable, readable, derived, ext, image, pdf]);
  if (!readable) return <p>{file.validationReason || "校验尚未完成，请稍后查看。"}</p>;
  if (!previewable) return <p>{file.previewStatus === "pending" ? "正在制作预览。" : "暂无可用预览，请下载原件查看。"}</p>;
  if (preview.error) return <p role="alert">{preview.error}</p>;
  if (preview.src && pdf) return <iframe className="cx-pdf" src={preview.src} title={file.fileName} referrerPolicy="no-referrer"/>;
  if (preview.src && image) return <>
    <label>缩放 {zoom}% <input type="range" min="25" max="300" value={zoom} onChange={e => setZoom(+e.target.value)}/></label>
    <div className="cx-image"><img src={preview.src} alt={file.fileName} style={{width:zoom+"%"}}/></div>
  </>;
  if (preview.sheets) return <Sheets sheets={preview.sheets}/>;
  if (preview.report) return <CodexReport report={preview.report} source={preview.text ?? ""}/>;
  if (preview.text !== undefined) return <>{["html", "htm"].includes(ext) && <small>仅显示源码，未执行网页脚本。</small>}<pre>{preview.text}</pre></>;
  return <p role="status">正在读取并校验内容…</p>;
}

type HistoryPage = { items: PiFile[]; nextCursor: string | null };
type PanelProps = {
  sessionId: string; file: PiFile | null; actions: FileActions; history: boolean; files: PiFile[];
  back: () => void; close: () => void; locate: (id: string) => void;
};
export function CodexFilesPanel({sessionId, file, actions, history, files, back, close, locate}: PanelProps) {
  const [q, setQ] = useState("");
  const [format, setFormat] = useState("");
  const [pages, setPages] = useState<(string | null)[]>([null]);
  const [page, setPage] = useState<HistoryPage | null>(null);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [width, setWidth] = useState(48);
  const closeButton = useRef<HTMLButtonElement>(null);
  const parentRequest = useRef<AbortController | null>(null);
  const selectedId = file?.id;
  useEffect(() => {
    closeButton.current?.focus();
    setError("");
    return () => parentRequest.current?.abort();
  }, [selectedId]);
  useEffect(() => {
    if (selectedId || !history) return;
    setPage(null); setError("");
    const c = new AbortController();
    const timer = setTimeout(async () => {
      const params = new URLSearchParams({limit:"50"});
      if (q.trim()) params.set("q", q.trim());
      if (format) params.set("format", format);
      const cursor = pages.at(-1);
      if (cursor) params.set("cursor", cursor);
      try {
        const response = await fetch(`/api/ai/pi/sessions/${encodeURIComponent(sessionId)}/artifacts?${params}`, {cache:"no-store",signal:c.signal});
        const result = await response.json();
        if (!response.ok) throw Error(result.error || "暂时无法读取历史文件。");
        if (!c.signal.aborted) setPage(result);
      } catch (cause) {
        if (!c.signal.aborted) setError(cause instanceof Error ? cause.message : "读取失败。");
      }
    }, q ? 220 : 0);
    return () => { clearTimeout(timer); c.abort(); };
  }, [selectedId,history,sessionId,pages,q,format,reload]);
  const items = history ? page?.items : files;
  const prior = async (id: string) => {
    parentRequest.current?.abort();
    const c = new AbortController();
    parentRequest.current = c;
    try {
      const r = await fetch("/api/ai/pi/files/" + encodeURIComponent(id), { cache:"no-store",signal:c.signal });
      if (!r.ok) throw Error();
      const data = await r.json();
      if (!c.signal.aborted && data.file?.id === id) actions.open(data.file);
    } catch { if (!c.signal.aborted) setError("旧版本暂时不可用。"); }
  };
  return <aside className="cx-panel" style={{width:width+"%"}} aria-label="会话文件" onKeyDown={e=>{if (e.key==="Escape") close();}}>
    <div className="cx-resize" role="separator" aria-orientation="vertical" aria-label="预览宽度" tabIndex={0} aria-valuenow={width} aria-valuemin={32} aria-valuemax={70}
      onKeyDown={e => {
        if (e.key === "ArrowLeft" || e.key === "ArrowRight") setWidth(w => Math.max(32, Math.min(70,w + (e.key==="ArrowLeft" ? 2 : -2))));
      }}
      onPointerDown={e=>e.currentTarget.setPointerCapture(e.pointerId)}
      onPointerMove={e=>{
        if (!e.currentTarget.hasPointerCapture(e.pointerId)) return;
        const rect=e.currentTarget.parentElement?.parentElement?.getBoundingClientRect();
        if (rect?.width) setWidth(Math.min(70, Math.max(32, (rect.right-e.clientX)/rect.width*100)));
      }}/>
    <header>
      {file ? <button type="button" className="ai-workbench-text" onClick={back}>← 全部文件</button> : <strong>会话文件</strong>}
      <button type="button" className="ai-workbench-text" ref={closeButton} onClick={close}>关闭 ×</button>
    </header>
    {error && <p role="alert">{error}</p>}
    {file ? <>
      <CodexFileCard file={file} actions={actions}/>
      <div className="cx-file-actions">
        {file.operationId && <button type="button" className="ai-workbench-text" onClick={() => locate(file.operationId!)}>回到所属回答</button>}
        {file.parentId && <button type="button" className="ai-workbench-text" onClick={() => void prior(file.parentId!)}>上一版</button>}
      </div>
      {file.validationReason && <p role="status">{file.validationReason}</p>}
      <details><summary>来源与校验</summary><pre>{JSON.stringify(file.manifest,null,2)?.slice(0,32000)}{"\n"}SHA-256 {file.sha256}</pre></details>
      <FilePreview key={[file.id, file.previewStatus, file.validationStatus].join(":")} file={file}/>
    </> : <>
      {history && <div className="cx-search">
        <input type="search" maxLength={160} aria-label="搜索文件名" placeholder="搜索文件名" value={q} onChange={e=>{setQ(e.target.value);setPages([null]);}}/>
        <select aria-label="文件格式" value={format} onChange={e=>{setFormat(e.target.value);setPages([null]);}}>
          <option value="">所有格式</option>{["docx","xlsx","pptx","pdf","html","csv","png","jpg","jpeg","webp","md","txt","json","zip"].map(fmt=><option key={fmt}>{fmt}</option>)}
        </select>
        <button type="button" className="ai-workbench-text" onClick={() => {setPages([null]);setReload(r=>r+1);}}>刷新</button>
      </div>}
      <div className="cx-list">
        {!items && !error && <p>正在加载…</p>}{items?.length===0 && <p>暂无匹配文件。</p>}
        {items?.map(record => <CodexFileCard key={record.id} file={files.find(item=>item.id===record.id) ?? record} actions={actions}/>)}
      </div>
      {history && <div className="cx-file-actions">
        <button type="button" className="ai-workbench-text" disabled={pages.length<=1} onClick={() => setPages(p => p.slice(0,-1))}>上一页</button>
        第 {pages.length} 页
        <button type="button" className="ai-workbench-text" disabled={!page?.nextCursor} onClick={() => setPages(p=>[...p,page!.nextCursor])}>下一页</button>
      </div>}
    </>}
  </aside>;
}
