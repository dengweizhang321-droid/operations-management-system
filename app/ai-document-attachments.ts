"use client";

import { bytesToBase64, formatAttachmentSize } from "./ai-image-attachments";

export type ChatDocumentPayload = {
  name: string;
  mimeType: string;
  base64: string;
};

export type PendingChatDocument = ChatDocumentPayload & {
  id: string;
  sizeBytes: number;
  extLabel: string;
  rawFile: File;
};

export const CHAT_DOCUMENT_MAX_COUNT = 3;
export const CHAT_DOCUMENT_MAX_BYTES = 2 * 1024 * 1024;
export const CHAT_DOCUMENT_TOTAL_BYTES = 4 * 1024 * 1024;

const SUPPORTED_DOC_RE = /\.(pdf|docx|xlsx|csv|tsv|txt|md|markdown|json|yaml|yml|log)$/i;

const EXT_MIME_MAP: Record<string, string> = {
  pdf: "application/pdf",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  csv: "text/csv",
  tsv: "text/tab-separated-values",
  txt: "text/plain",
  md: "text/markdown",
  markdown: "text/markdown",
  json: "application/json",
  yaml: "application/x-yaml",
  yml: "application/x-yaml",
  log: "text/plain",
};

export function isSupportedChatDocument(file: File): boolean {
  return SUPPORTED_DOC_RE.test(file.name);
}

export function documentExtLabel(name: string): string {
  const m = name.match(/\.([A-Za-z0-9]+)$/);
  return (m?.[1] || "FILE").toUpperCase();
}

export async function prepareDocumentAttachment(
  file: File,
  maxBytes: number = CHAT_DOCUMENT_MAX_BYTES,
): Promise<PendingChatDocument> {
  if (!isSupportedChatDocument(file)) {
    throw new Error(`「${file.name || "文件"}」暂不支持在对话中直读，请切换至智能体工作区处理。`);
  }
  if (file.size <= 0) {
    throw new Error(`文件「${file.name || "未命名"}」为空文件。`);
  }
  if (file.size > maxBytes) {
    throw new Error(
      `文件「${file.name || "未命名"}」（${formatAttachmentSize(file.size)}）超过对话直读上限 ${formatAttachmentSize(maxBytes)}，请一键转入智能体分析。`,
    );
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  const ext = (file.name.match(/\.([A-Za-z0-9]+)$/)?.[1] || "").toLowerCase();
  const mimeType = EXT_MIME_MAP[ext] || file.type || "application/octet-stream";
  const cleanedName = (file.name || `document.${ext || "txt"}`)
    .trim()
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, "_")
    .slice(0, 120);
  return {
    id: `doc-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`,
    name: cleanedName,
    mimeType,
    base64: bytesToBase64(bytes),
    sizeBytes: bytes.byteLength,
    extLabel: documentExtLabel(cleanedName),
    rawFile: file,
  };
}
