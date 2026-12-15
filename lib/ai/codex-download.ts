import type { AppPrincipal } from "@/lib/auth/authorization";
import { aiSha256, requestDjangoAi } from "@/lib/django/ai-service";
import { PublicApiError } from "@/lib/http/api-error";

const partSize = 512 * 1024;
function invalid(): never {
  throw new PublicApiError(503, "service_unavailable", "文件分片校验失败，请重新下载。");
}

// Django authorizes every part and verifies the whole digest on publication.
// Keep only the current part in memory. Abort promptly on scope changes.
export async function codexDownload(request: Request, principal: AppPrincipal, url: URL, first: Record<string, unknown>) {
  const { fileName, mimeType, sizeBytes, sha256 } = first;
  if (typeof fileName !== "string" || typeof mimeType !== "string" ||
      typeof sizeBytes !== "number" || !Number.isSafeInteger(sizeBytes) || sizeBytes < 1 || sizeBytes > 20 * 1024 * 1024 ||
      typeof sha256 !== "string" || !/^[0-9a-f]{64}$/.test(sha256)) invalid();
  const stop = new AbortController();
  const cancel = () => { stop.abort(); request.signal.removeEventListener("abort", cancel); };
  const query = new URLSearchParams(url.search);
  async function decode(data: Record<string, unknown>, part: number) {
    if (data.part !== part || data.sizeBytes !== sizeBytes || data.sha256 !== sha256 ||
        typeof data.base64 !== "string" || data.base64.length > 4 * Math.ceil(partSize / 3)) invalid();
    const bytes = Uint8Array.from(atob(data.base64), c => c.charCodeAt(0));
    if (bytes.length !== Math.min(partSize, Number(sizeBytes) - part * partSize) ||
        data.partSha256 !== await aiSha256(bytes)) invalid();
    return bytes;
  }
  const initial = await decode(first, 0);
  if (request.signal.aborted) invalid();
  request.signal.addEventListener("abort", cancel, { once: true });
  let next = 0;
  const stream = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        if (stop.signal.aborted) invalid();
        query.set("part", String(next));
        const bytes = next === 0 ? initial : await decode((await requestDjangoAi<Record<string, unknown>>(
          principal, { path: url.pathname, query }, { signal: stop.signal })).data, next);
        controller.enqueue(bytes);
        if (++next * partSize >= Number(sizeBytes)) { controller.close(); cancel(); }
      } catch (error) { cancel(); controller.error(error); }
    },
    cancel,
  });
  return new Response(stream, { headers: {
    "content-type": mimeType, "content-length": String(sizeBytes),
    "content-disposition": `attachment; filename*=UTF-8''${encodeURIComponent(fileName)}`,
    "cache-control": "private, no-store", "x-content-type-options": "nosniff", "x-ai-sha256": sha256,
    "content-security-policy": "default-src 'none'; sandbox", "x-ai-generated": "true", "x-ai-review-required": "true",
  } });
}
