"use client";

import { useState } from "react";
import type { PiFile } from "./ai-pi-agent-view";
import { PiFileDownload, canReadPiFile } from "./ai-codex-download";
import { CodexThumbnail } from "./ai-codex-preview";
import { formatAttachmentSize } from "./ai-image-attachments";

export type CodexFileActions = {
  revalidate?: (file: PiFile) => Promise<void>;
  preview: (file: PiFile) => void;
  compare: (file: PiFile) => void;
  select: (files: PiFile[]) => void;
  canSelect: (file: PiFile) => boolean;
  selected: string[];
  onDenied: () => void;
};

function pathOf(file: PiFile) {
  const manifest = file.manifest as {sourcePath?: unknown} | undefined;
  return typeof manifest?.sourcePath === "string" ? manifest.sourcePath : file.fileName;
}

function outputFolder(file: PiFile) {
  return (file.manifest as {outputFolder?: unknown} | undefined)?.outputFolder ?? null;
}

export function localFile(href: string, files: PiFile[]) {
  if (!href || href.length > 1500) return;
  let path: string;
  try { path = decodeURIComponent(href.replace(/^sandbox:(?=\/)/, "")); } catch { return; }
  if (/^\/\/|[\\?#:\u0000-\u001f\u007f]/.test(path)) return;
  path = path.replace(/^(?:\/workspace\/outputs\/|\/mnt\/data\/|outputs\/|\.\/)/, "");
  if (!path || path.split("/").some(p => !p || p === ".." || p === ".")) return;
  const matches = files.filter(file => {
    const folder = outputFolder(file);
    const source = pathOf(file);
    if (typeof folder === "string" && /^codex-[a-f0-9]{32}$/.test(folder) && path === folder + "/" + source) return true;
    if (/^codex-[a-f0-9]{32}\//.test(path)) return false;
    return path === source || path === file.fileName || path === source.split("/").at(-1);
  });
  if (matches.length === 1 && canReadPiFile(matches[0]!)) return matches[0];
}

function RetryValidation({file, run, refreshed}: {
  file: PiFile; run: NonNullable<CodexFileActions["revalidate"]>; refreshed?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function retry() {
    if (busy) return;
    setBusy(true); setError("");
    try {
      await run(file);
      refreshed?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "请刷新核对校验状态");
      setBusy(false);
    }
  }
  return <><button type="button" className="ai-workbench-text" disabled={busy} onClick={() => void retry()}
    title="校验已有原件，不重新生成或发送消息">{busy ? "正在核对状态…" : "重新校验"}</button>
    {error && <small role="alert">{error}</small>}</>;
}

export function FileCommands({file, actions, siblings, compact, refreshed}: {
  refreshed?: () => void;
  file: PiFile; actions: CodexFileActions; siblings: PiFile[]; compact?: boolean;
}) {
  if (!canReadPiFile(file)) return file.validationStatus === "failed" && file.retryAttempt != null && actions.revalidate
    ? <RetryValidation key={file.retryAttempt} file={file} run={actions.revalidate} refreshed={refreshed}/> : null;
  const selected = actions.selected.includes(file.id);
  const targets = file.operationId && !pathOf(file).endsWith(".recipe.json")
    ? siblings.filter(v => v.operationId === file.operationId && outputFolder(v) === outputFolder(file) && pathOf(v) === pathOf(file) + ".recipe.json")
    : [];
  const recipe = targets.length === 1 && targets[0];
  return <>
    <button type="button" className="ai-workbench-text" onClick={() => actions.preview(file)}>预览</button>
    {file.parentId && <button type="button" className="ai-workbench-text" onClick={() => actions.compare(file)}>版本对比</button>}
    {!compact && actions.canSelect(file) && <>
      <button type="button" className="ai-workbench-text" aria-pressed={selected}
        onClick={() => actions.select([file])}>{selected ? "取消引用" : "引用文件"}</button>
      {recipe && actions.canSelect(recipe) &&
        <button type="button" className="ai-workbench-text" disabled={selected && actions.selected.includes(recipe.id)}
          onClick={() => {
            if (window.confirm("追改将同时引用原件和生成配方。配方可能包含原始数据。确认加入本轮附件？")) actions.select([file,recipe]);
          }}>引用原件与配方</button>}
    </>}
  </>;
}

// Only present allowlisted receipt fields. Historical manifests can contain
// identity, internal request metadata and fields unrelated to the current turn.
function DatasetReceipt({file}: {file: PiFile}) {
  if (file.direction !== "export" || !canReadPiFile(file)) return null;
  const proof = file.manifest as Record<string, unknown> | null;
  if (!proof || proof.complete !== true || proof.sha256 !== file.sha256 ||
      typeof proof.querySha256 !== "string" || !/^[a-f0-9]{64}$/.test(proof.querySha256) ||
      typeof proof.rows !== "number" || !Number.isSafeInteger(proof.rows) || proof.rows <= 0 ||
      typeof proof.dataCutoffDate !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(proof.dataCutoffDate)) return null;
  const source = proof.dataset === "pi_erp_sales" ? "ERP 发货销售" :
    proof.dataset === "pi_netshop_promotion" ? "网店推广" :
    proof.dataset === "pi_netshop_product_daily" ? "网店商品" : null;
  if (!source) return null;
  const version = Array.isArray(proof.domainRevisions) && proof.domainRevisions.length === 1
    && typeof proof.domainRevisions[0] === "string" ? proof.domainRevisions[0].slice(0,64) : "未提供";
  return <details className="cx-source-proof">
    <summary>{source} · {proof.rows.toLocaleString("zh-CN")} 行 · 截至 {proof.dataCutoffDate}</summary>
    {typeof proof.grain === "string" && <small>统计粒度　{proof.grain.slice(0,100)}</small>}
    <small>来源版本　{version}</small>
    <small>文件 SHA-256　{file.sha256}</small>
    {proof.snapshotComplete !== true && <small>已逐页核对，跨页读取期间未锁定数据库快照。</small>}
  </details>;
}

function fileInfo(file: PiFile) {
  const ext = file.fileName.split(".").at(-1)?.toUpperCase() ?? "";
  const manifest = file.manifest as {previewCount?: unknown; reportTemplate?: unknown} | undefined;
  const count = manifest?.previewCount;
  const known = file.chunked && file.validationStatus === "passed" && typeof count === "number"
    && Number.isInteger(count) && count > 0 && count <= 1000;
  const report = file.chunked && file.validationStatus === "passed" && manifest?.reportTemplate === true
    && ["HTML","HTM"].includes(ext);
  const detail = report ? "交互看板" : known && ext === "XLSX" && count <= 128 ? count + " 张表"
    : known && ["DOCX","PPTX","PDF"].includes(ext) ? (ext === "PDF" ? "" : "预览 ") + count + " 页" : "";
  const color = ["XLSX","CSV","TSV"].includes(ext) ? "#148263" :
    ["HTML","HTM","PPTX","PDF"].includes(ext) ? "#b4592a" : "#3966bd";
  return {ext: /^[A-Z0-9]{1,8}$/.test(ext) ? ext : "文件", color, detail};
}

export function TurnFiles({files, title, actions}: {files: PiFile[]; title: string; actions?: CodexFileActions}) {
  if (!files.length) return null;
  return <div className="cx-turn-files cx-file-grid" aria-label={title}>
    <small>{title}</small>
    {files.map(file => {
      const readable = canReadPiFile(file);
      const isImage = file.validationStatus === "passed" && /^image\/(png|jpeg|webp)$/.test(file.mimeType);
      const {ext, color, detail} = fileInfo(file);
      return <div className="cx-attachment" key={file.id}>
        {!isImage && <svg aria-hidden="true" width="24" height="28" viewBox="0 0 24 28" fill="none"
          stroke={color} strokeWidth="1.8" strokeLinejoin="round" strokeLinecap="round">
          <path d="M4 2h10l6 6v18H4zM14 2v7h6M8 14h8M8 19h5"/>
        </svg>}
        {isImage && actions && <button type="button" aria-label={"查看原图 " + file.fileName}
          className="cx-thumb-button" onClick={() => actions.preview(file)}>
          <CodexThumbnail file={file} onDenied={actions.onDenied}/>
        </button>}
        <div className="cx-file-label">
          {readable && actions ? <button className="cx-file-title" type="button" title={"预览 " + file.fileName}
            onClick={() => actions.preview(file)}>{file.fileName}</button> : <PiFileDownload file={file}/>}
          <small>{ext}{detail && " · " + detail} · {formatAttachmentSize(file.sizeBytes)}
            {file.version && file.version > 1 ? " · 第 " + file.version + " 版" : ""}
            {file.validationStatus === "passed" ? " · 校验通过" : ""}
            {file.previewStatus === "failed" && readable ? " · 预览不可用，可下载原件" : ""}
            {pathOf(file).endsWith(".recipe.json") ? " · 生成配方，可能含原始数据" : ""}
          </small>
          <DatasetReceipt file={file}/>
        </div>
        {(readable || (actions?.revalidate && file.retryAttempt != null)) && <div className="cx-file-commands">
          {actions && <FileCommands file={file} actions={actions} siblings={files}/>}
          {readable && <PiFileDownload file={file} compact/>}
          {file.previewStatus === "ready" &&
            <a download href={"/api/ai/pi/files/" + encodeURIComponent(file.id) + "/content?preview=1"}>下载预览件</a>}
        </div>}
      </div>;
    })}
  </div>;
}
