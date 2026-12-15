"use client";

import { useEffect, useRef, useState } from "react";
import type { PiFile } from "./ai-pi-agent-view";
import { ComparisonPane } from "./ai-codex-preview";
import { formatAttachmentSize } from "./ai-image-attachments";
import { canReadPiFile, PiFileDownload } from "./ai-codex-download";

type Cell = {
  sheet: string; cell: string; before: string; after: string;
  beforeFormula?: string; afterFormula?: string;
};
type Comparison = {
  file: PiFile; parent: PiFile;
  changes: {
    kind: "metadata" | "xlsx"; contentChanged: boolean; sizeDelta: number;
    changedCells: number | null; cells: Cell[]; addedSheets: string[]; removedSheets: string[];
    packageChanges?: {label: string; before: number; after: number}[];
    truncated: boolean; limitations: string[];
  };
};

function VersionSummary({file, preview}: {file: PiFile; preview: (file: PiFile) => void}) {
  return <section>
    <strong>第 {file.version ?? 1} 版</strong>
    <span>{file.fileName}</span>
    <small>{formatAttachmentSize(file.sizeBytes)} · SHA-256 {file.sha256.slice(0,12)}…</small>
    <div><button type="button" className="ai-workbench-text" onClick={() => preview(file)}>查看</button>
      <PiFileDownload compact file={file}/></div>
  </section>;
}

export function CodexVersions({file, onClose, onDenied, preview}: {
  file: PiFile; onClose: () => void; onDenied: () => void; preview: (file: PiFile) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [result, setResult] = useState<Comparison>();
  const [failure, setFailure] = useState("");
  const [paired, setPaired] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const {signal} = controller;
    setResult(undefined);
    setFailure("");
    async function load() {
      const res = await fetch("/api/ai/pi/files/" + encodeURIComponent(file.id) + "?compare=1", {
        cache: "no-store", signal,
      });
      if (signal.aborted) return;
      if (res.status === 401 || res.status === 403) { onDenied(); return; }
      if (res.status === 404) { setFailure("没有可访问的上一版。请刷新历史文件。"); return; }
      if (res.status === 409) { setFailure("文件校验尚未完成，请稍后重试。"); return; }
      if (!res.ok) throw Error();
      const data = await res.json() as Comparison;
      if (signal.aborted) return;
      if (!data.file || !data.parent || !data.changes || !file.parentId ||
          data.file.id !== file.id || data.file.sha256 !== file.sha256 ||
          data.parent.id !== file.parentId || data.file.parentId !== file.parentId ||
          !canReadPiFile(data.file) || !canReadPiFile(data.parent) ||
          !Array.isArray(data.changes.cells) || data.changes.cells.length > 40) throw Error();
      setResult(data);
    }
    void load().catch(() => { if (!signal.aborted) setFailure("无法读取这两版文件，请重试。"); });
    return () => controller.abort();
  }, [file.id, file.sha256, file.parentId, retry, onDenied]);

  const changes = result?.changes;
  const supportsPair = result && [result.parent, result.file].every(item =>
    item.validationStatus === "passed" && /\.(docx|pptx|pdf|xlsx|png|jpe?g|webp|csv|tsv|txt|md)$/i.test(item.fileName) &&
    (!/\.(docx|pptx|xlsx)$/i.test(item.fileName) || item.previewStatus === "ready"));
  return <dialog className={"cx-versions" + (supportsPair && paired ? " cx-versions-wide" : "")} ref={dialog} aria-label="版本对比"
    onCancel={onClose} onKeyDown={e => { if (e.key === "Escape") e.stopPropagation(); }}>
    <header><strong>版本对比</strong><button className="ai-workbench-text" type="button" onClick={onClose}>关闭</button></header>
    {failure ? <div role="alert">{failure} <button className="ai-workbench-text" type="button"
      onClick={() => setRetry(v => v + 1)}>重试</button></div> : !result && <p role="status">正在核对两个版本…</p>}
    {result && changes && <>
      <div className="cx-version-pair">
        <VersionSummary file={result.parent} preview={preview}/>
        <VersionSummary file={result.file} preview={preview}/>
      </div>
      <p>{changes.contentChanged ? "两个版本的文件内容不同" : "两个版本的文件摘要相同"}
        {changes.sizeDelta !== 0 && " · " + (changes.sizeDelta > 0 ? "增加" : "减少") + formatAttachmentSize(Math.abs(changes.sizeDelta))}</p>
      {supportsPair && <button type="button" className="ai-workbench-text" aria-expanded={paired}
        onClick={() => setPaired(v => !v)}>{paired ? "收起双版预览" : "同时查看两版"}</button>}
      {supportsPair && paired && <div className="cx-compare-panes">
        {[result.parent, result.file].map(item => <section className="cx-preview" key={item.id}
          aria-label={"第 " + (item.version ?? 1) + " 版预览"}>
          <strong>第 {item.version ?? 1} 版</strong>
          <ComparisonPane file={item} onDenied={onDenied}/>
        </section>)}
      </div>}
      {changes.kind === "xlsx" && <>
        {changes.packageChanges && <p>{changes.packageChanges.length
          ? "发生变化的部件　" + changes.packageChanges.map(c =>
            c.label + (c.before === c.after ? "（内容或名称）" : "（" + c.before + " → " + c.after + "）")).join("、")
          : "样式与主题、图表、绘图、媒体及工作表部件摘要一致。"}</p>}
        {changes.addedSheets.length > 0 && <p>新增工作表　{changes.addedSheets.join("、")}</p>}
        {changes.removedSheets.length > 0 && <p>移除工作表　{changes.removedSheets.join("、")}</p>}
        {changes.changedCells !== null && <p>同名工作表的预览范围内有 {changes.changedCells} 处变化</p>}
        {changes.cells.length > 0 && <div className="cx-diff-grid"><table data-column-filter-scope="none">
          <thead><tr><th>单元格</th><th>上一版</th><th>当前版</th></tr></thead>
          <tbody>{changes.cells.map(cell => <tr key={cell.sheet+"!"+cell.cell}>
            <th scope="row">{cell.sheet} · {cell.cell}</th>
            <td>{cell.before || "（空）"}{cell.beforeFormula && <code>{cell.beforeFormula}</code>}</td>
            <td>{cell.after || "（空）"}{cell.afterFormula && <code>{cell.afterFormula}</code>}</td>
          </tr>)}</tbody>
        </table></div>}
      </>}
      {changes.truncated && <p>只列出部分变化。完整内容请核对原件。</p>}
      {changes.limitations.map((note,i) => <small key={i}>{note}</small>)}
      <small>图形和版式请对照两版核实，预览分页可能与本机不同。</small>
    </>}
  </dialog>;
}
