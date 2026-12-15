"use client";

import { useEffect, useRef, useState } from "react";
import { FileCommands, type CodexFileActions } from "./ai-codex-files";
import type { PiFile } from "./ai-pi-agent-view";
import { formatAttachmentSize } from "./ai-image-attachments";

import { PiFileDownload } from "./ai-codex-download";
export { canReadPiFile, PiFileDownload } from "./ai-codex-download";

type HistoryPage = { items: PiFile[]; nextCursor: string | null };
type Query = { name: string; format: string; cursors: string[]; operationId?: string };
type Result = { query: Query; page?: HistoryPage; error?: string };

export function CodexFileHistory({ sessionId, onClose, onDenied, onReturnToTurn, actions }: {
  actions?: CodexFileActions;
  sessionId: string;
  onClose: () => void;
  onDenied: () => void;
  onReturnToTurn?: (operationId: string) => boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [query, setQuery] = useState<Query>({ name: "", format: "", cursors: [] });
  const [previous, setPrevious] = useState<Query>();
  const [result, setResult] = useState<Result>();
  const [missingTurn, setMissingTurn] = useState<{ query: Query; fileId: string }>();
  const current = result?.query === query ? result : undefined;
  const { name, format, cursors } = query;
  const next = current?.page?.nextCursor;
  useEffect(() => {
    if (!current?.page?.items.some(f => ["pending", "processing"].includes(f.validationStatus ?? ""))) return;
    const timer = setTimeout(() => setQuery(q => ({...q})), 2500);
    return () => clearTimeout(timer);
  }, [current]);

  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const load = async () => {
      const params = new URLSearchParams({ limit: "50" });
      if (query.operationId) params.set("operationId", query.operationId);
      if (name.trim()) params.set("q", name.trim());
      if (format.trim()) params.set("format", format.trim());
      const cursor = cursors.at(-1);
      if (cursor) params.set("cursor", cursor);
      try {
        const response = await fetch(`/api/ai/pi/sessions/${encodeURIComponent(sessionId)}/artifacts?${params}`, {
          signal: controller.signal, cache: "no-store",
        });
        if (controller.signal.aborted) return;
        if ([401, 403, 404].includes(response.status)) { onDenied(); return; }
        if (response.status === 409) throw Error("列表已变化，请刷新回到第一页。");
        if (!response.ok) throw Error("历史文件读取失败，请重试。");
        const page = await response.json() as HistoryPage;
        if (!Array.isArray(page?.items) || page.items.length > 50 ||
            (query.operationId && page.items.some(item => item.operationId !== query.operationId))) throw Error("文件列表格式有误。");
        if (!controller.signal.aborted) setResult({ query, page });
      } catch (cause) {
        if (!controller.signal.aborted) setResult({
          query, error: cause instanceof Error ? cause.message : "历史文件读取失败，请重试。",
        });
      }
    };
    if (format.trim() && !/^\.?[a-z0-9]+$/i.test(format.trim())) {
      setResult({ query, error: "请输入单个扩展名，例如 xlsx。" });
      return;
    }
    const timer = setTimeout(() => void load(), !cursors.length && (name || format) ? 220 : 0);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [query, name, format, cursors, sessionId, onDenied]);

  return <dialog className="cx-history" aria-label="历史文件" ref={dialog} onCancel={onClose}
    onKeyDown={event => {
      if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
      // Browsers otherwise use the first Escape to clear a search field.
      event.preventDefault();
      event.stopPropagation();
      onClose();
    }}>
    <header>
      <strong>历史文件</strong>
      <button type="button" className="ai-workbench-text" onClick={() => setQuery({ ...query, cursors: [] })}>刷新</button>
      <button type="button" className="ai-workbench-text" onClick={onClose}>关闭</button>
    </header>
    {query.operationId && previous && <div className="cx-history-filters">
      <span>只看本轮文件</span>
      <button type="button" className="ai-workbench-text" onClick={() => {
        setQuery(previous); setPrevious(undefined);
      }}>返回原列表</button>
    </div>}
    <div className="cx-history-filters">
      <input type="search" aria-label="按文件名搜索" placeholder="搜索文件名" maxLength={160} value={name}
        onChange={event => setQuery({ ...query, name: event.target.value, cursors: [] })}/>
      <input type="search" aria-label="按扩展名筛选" placeholder="格式，如 xlsx" maxLength={16} value={format}
        onChange={event => setQuery({ ...query, format: event.target.value, cursors: [] })}/>
    </div>
    <div className="cx-history-rows" aria-busy={!current}>
      {!current && <p role="status">正在读取文件…</p>}
      {current?.error && <p role="alert">{current.error}</p>}
      {current?.page?.items.length === 0 && <p role="status">{name || format ? "未找到匹配的文件。" : "本会话暂无文件。"}</p>}
      {current?.page?.items.map(file => <div className="cx-history-row" key={file.id}>
        <div>{file.fileName}<small>
          {file.direction === "input" ? "上传" : "产物"} · {formatAttachmentSize(file.sizeBytes)}
          {file.version && file.version > 1 ? " · 第 " + file.version + " 版" : ""}
          {file.createdAt && ` · ${new Date(file.createdAt).toLocaleString("zh-CN")}`}
        </small></div>
        <div className="cx-history-actions">
          {!query.operationId && file.operationId && <button type="button" className="ai-workbench-text"
            onClick={() => {
              setPrevious(query);
              setQuery({ name: "", format: "", cursors: [], operationId: file.operationId });
            }}>同轮文件</button>}
          {onReturnToTurn && file.operationId && <button type="button" className="ai-workbench-text"
            onClick={() => {
              if (file.operationId && onReturnToTurn(file.operationId)) onClose();
              else setMissingTurn({ query, fileId: file.id });
            }}>回到原回答</button>}
          {actions && <FileCommands file={file} actions={actions} siblings={current.page!.items} refreshed={() => setQuery(q => ({...q}))}/>}
          <PiFileDownload file={file} compact/>
          {missingTurn?.query === query && missingTurn.fileId === file.id &&
            <small role="status">原回答尚未加载，请等会话同步后重试。</small>}
        </div>
      </div>)}
    </div>
    <footer>
      <span>第 {cursors.length + 1} 页 · 每页至多 50 个</span>
      <button type="button" className="ai-workbench-text" disabled={!cursors.length}
        onClick={() => setQuery({ ...query, cursors: cursors.slice(0, -1) })}>上一页</button>
      <button type="button" className="ai-workbench-text" disabled={!next}
        onClick={() => next && setQuery({ ...query, cursors: [...cursors, next] })}>下一页</button>
    </footer>
  </dialog>;
}
