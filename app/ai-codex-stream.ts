import type { PiEvent, PiSession } from "./ai-pi-agent-view";

export type EventPage = { items: PiEvent[]; after: number; hasMore: boolean; session?: PiSession };
export class StreamGenerationError extends Error {}
export class StreamAccessError extends Error {}

/** One Worker lease. A reconnect is always a read, never a replay of a prompt. */
export async function readCodexStream(path: string, streamKey: string, parent: AbortSignal, receive: (page: EventPage) => boolean, onBusy?: () => void) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  const hide = () => { if (document.hidden) abort(); };
  parent.addEventListener("abort", abort, { once: true });
  document.addEventListener("visibilitychange", hide);
  const timeout = setTimeout(abort, 15_000);
  try {
    if (parent.aborted || document.hidden) return false;
    const response = await fetch("/api/ai/pi/" + path, {
      signal: controller.signal, headers: { Accept: "text/event-stream", "X-Codex-Stream-Key": streamKey }, cache: "no-store",
    });
    if ([401, 403, 404].includes(response.status)) throw new StreamAccessError("当前会话已不可访问。");
    if (response.status === 409) throw new StreamGenerationError();
    if (response.status === 429) onBusy?.();
    if (!response.ok || !response.body) return false;
    const type = response.headers.get("content-type")?.toLowerCase();
    // A valid JSON page means the Worker feature is off. Consume it and
    // keep using polling for this mount instead of probing on each refresh.
    if (type?.startsWith("application/json")) {
      const page = await response.json() as EventPage;
      if (!page?.session || !Array.isArray(page.items) || !Number.isSafeInteger(page.after)) return false;
      if (!controller.signal.aborted) receive(page);
      return "poll" as const;
    }
    if (!type?.startsWith("text/event-stream")) return false;
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "", received = false;
    try {
      while (!controller.signal.aborted) {
        const { done, value } = await reader.read();
        if (done) return received && !buffer.trim();
        buffer += value;
        if (buffer.length > 6 * 1024 * 1024) return false;
        const frames = buffer.split(/\r?\n\r?\n/);
        buffer = frames.pop()!;
        for (const frame of frames) {
          const lines = frame.split(/\r?\n/);
          const json = lines.filter(s => s.startsWith("data:")).map(s => s.slice(5)).join("\n");
          if (!json) continue;
          const page = JSON.parse(json);
          if (page?.status === 429) { onBusy?.(); return false; }
          if (page?.status === 409) throw new StreamGenerationError();
          if ([401, 403, 404].includes(page?.status)) throw new StreamAccessError("当前会话已不可访问。");
          if (!page?.session || !Array.isArray(page.items) || !Number.isSafeInteger(page.after)) return false;
          if (controller.signal.aborted || !receive(page)) return true;
          received = true;
        }
      }
    } finally { await reader.cancel().catch(() => {}); }
  } finally {
    clearTimeout(timeout);
    abort();
    parent.removeEventListener("abort", abort);
    document.removeEventListener("visibilitychange", hide);
  }
  return false;
}
