import { bytesToBase64 } from "./ai-image-attachments";
import type { PiFile } from "./ai-pi-agent-view";

export async function sha256(bytes: ArrayBuffer) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, "0")).join("");
}

/** Resume only on explicit reselection of the same file and the same session. */
export async function transferInput(
  request: <T>(path: string, init?: RequestInit) => Promise<T>,
  file: File, sessionKey: string, sessionId: string, current: () => boolean, progress: (text: string) => void,
) {
  const check = () => { if (!current()) throw Error("会话已变更，上传已停止。"); };
  const post = <T,>(path: string, body: unknown) => {
    check();
    return request<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  };
  const hash = await sha256(await file.arrayBuffer());
  const key = sessionKey + ":upload:" + await sha256(new TextEncoder().encode(JSON.stringify([file.name, file.type, hash])).buffer);
  let clientRequestId: string;
  try {
    clientRequestId = localStorage.getItem(key) || crypto.randomUUID();
    localStorage.setItem(key, clientRequestId);
  } catch { throw Error("无法保存分片上传凭据，未发起上传。请先恢复浏览器本地存储。"); }
  const { transferId, received } = await post<{ transferId: string; received: number[] }>(`sessions/${encodeURIComponent(sessionId)}/transfers`, {
    clientRequestId, fileName: file.name, mimeType: file.type || "application/octet-stream", sizeBytes: file.size, sha256: hash,
  });
  const base = `transfers/${encodeURIComponent(transferId)}`;
  const size = 512 * 1024;
  for (let seq = 0; seq * size < file.size; seq++) {
    check();
    if (received.includes(seq)) continue;
    progress(`上传 ${file.name} · ${seq + 1}/${Math.ceil(file.size / size)}`);
    const part = await file.slice(seq * size, (seq + 1) * size).arrayBuffer();
    await post(`${base}/parts/${seq}`, { base64: bytesToBase64(new Uint8Array(part)), sha256: await sha256(part) });
  }
  const result = await post<{ file: PiFile }>(`${base}/complete`, {});
  if (result.file.sha256 !== hash) throw Error("文件摘要不匹配，请重新核对原件。");
  try { localStorage.removeItem(key); } catch { /* The original receipt remains idempotent. */ }
  return result.file;
}
