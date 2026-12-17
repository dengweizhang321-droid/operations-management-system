import type { AppPrincipal } from "@/lib/auth/authorization";
import { aiEnvironment, requestDjangoAi } from "@/lib/django/ai-service";
import { PublicApiError } from "@/lib/http/api-error";

type Page = {
  after: number; hasMore: boolean; items: unknown[];
  session: { id: string; engine: string; epoch: number; generation: number; status: string; activeOperationId?: string };
};

// Local shedding only. The writer enforces its own budget across Worker isolates.
// Track only expiring reservation IDs. A terminated Worker request may
// lose its timers without executing a finally or cancel callback.
const active = new Map<symbol, number>();
const reading = new Map<symbol, number>();
function occupied(slots: Map<symbol, number>) {
  const now = Date.now();
  for (const [id, until] of slots) if (until <= now) slots.delete(id);
  return slots.size;
}
const encoder = new TextEncoder();
const busy = () => new PublicApiError(429, "rate_limited", "实时订阅繁忙，已切换为定时刷新。");

export async function codexStream(request: Request, principal: AppPrincipal, url: URL) {
  const environment = await aiEnvironment();
  if (environment.AI_CODEX_STREAM_ENABLED !== "true") return null;
  if (occupied(active) >= 8) throw busy();
  const query = new URLSearchParams(url.search);
  const key = request.headers.get("x-codex-stream-key") ?? crypto.randomUUID();
  if (!/^[0-9a-f-]{36}$/.test(key)) throw new PublicApiError(400, "invalid_request", "订阅标识无效。");
  query.set("streamKey", key);
  const abort = new AbortController();
  const slot = Symbol();
  const started = Date.now();
  let count = 0, lastRead = 0, released = false;
  const release = () => {
    if (released) return;
    released = true;
    active.delete(slot);
    abort.abort();
    clearTimeout(deadline);
    request.signal.removeEventListener("abort", release);
  };
  active.set(slot, started + 8000);
  const deadline = setTimeout(release, 8000);
  request.signal.addEventListener("abort", release, { once: true });
  async function read() {
    // Stagger bursts locally without occupying a Waitress thread. A request
    // owns its timer (never await another workerd request's pending promise).
    // The first signed read can pay Django's lazy import cost, especially
    // when eight tabs arrive together. Renewals keep the short queue budget.
    // A cold batch may require three waves (3 + 3 + 2). Queue only in
    // the Worker and keep the same 8 s total lease and 3 reader limit.
    const until = Math.min(started + 8000, Date.now() + (count === 0 ? 1200 : 125));
    while (occupied(reading) >= 3 && !released && Date.now() < until) {
      await new Promise(resolve => setTimeout(resolve, 12));
    }
    if (occupied(reading) >= 3 || released || Date.now() >= started + 8000) throw busy();
    reading.set(slot, started + 8000);
    count++;
    lastRead = Date.now();
    try {
      const { data } = await requestDjangoAi<Page>(principal, { path: url.pathname, query },
        { environment, signal: abort.signal });
      if (!Array.isArray(data.items) || !Number.isSafeInteger(data.after) || data.after < 0 ||
          data.session?.engine !== "codex" || !Number.isSafeInteger(data.session.epoch) || !Number.isSafeInteger(data.session.generation) ||
          data.session.id !== url.pathname.split("/")[5] || ["frozen", "revoked"].includes(data.session.status)) {
        throw new PublicApiError(403, "access_denied", "会话已失效。");
      }
      return data;
    } finally { reading.delete(slot); }
  }
  try {
    if (request.signal.aborted) throw busy();
    // Authorize before writing response headers so HTTP errors remain actionable.
    let first: Page | undefined = await read();
    let lastHadItems = first.items.length > 0 || first.hasMore;
    const {epoch, generation} = first.session;
    const stream = new ReadableStream<Uint8Array>({
      async pull(controller) {
        try {
          if (!first) {
            const cadence = lastHadItems ? 120 : 250;
            const wait = lastRead + cadence - Date.now();
            if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
          }
          if (released) { controller.close(); return; }
          const page = first ?? await read();
          first = undefined;
          lastHadItems = page.items.length > 0 || page.hasMore;
          if (released) { controller.close(); return; }
          if (page.session.epoch !== epoch || page.session.generation !== generation) {
            controller.enqueue(encoder.encode('data: {"status":409}\n\n'));
            controller.close();
            release();
            return;
          }
          query.set("after", String(page.after));
          controller.enqueue(encoder.encode(`id: ${page.after}\ndata: ${JSON.stringify(page)}\n\n`));
          if (count >= 60 || Date.now() - started >= 7750 || (!page.hasMore && !page.session.activeOperationId)) {
            controller.close();
            release();
          }
        } catch (error) {
          if (!released) {
            const status = error instanceof PublicApiError ? error.status : 503;
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ status })}\n\n`));
            release();
          }
          try { controller.close(); } catch { /* reader canceled */ }
        }
      },
      cancel: release,
    });
    return new Response(stream, { headers: {
      "content-type": "text/event-stream; charset=utf-8", "cache-control": "private, no-store, no-transform",
      "x-accel-buffering": "no", "x-content-type-options": "nosniff",
    } });
  } catch (error) { release(); throw error; }
}
