import {
  authorizationErrorResponse,
  type AppPrincipal,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";
import {
  MARKET_BENCHMARK_GROUPS_PATH,
  requestMarketBenchmarkGroups,
} from "@/lib/django/market-service";
import {
  createMarketGatewayAuthHeaders,
  salesGatewayBodySha256,
} from "@/lib/django/sales-gateway";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 256 * 1024;
const MAX_IMAGE_BYTES = 6 * 1024 * 1024;
const encoder = new TextEncoder();

type R2ObjectLike = { arrayBuffer(): Promise<ArrayBuffer> };
type R2BucketLike = { get(key: string): Promise<R2ObjectLike | null> };
type ImagesBindingLike = {
  input(stream: ReadableStream<Uint8Array>): {
    output(opts: { format: string }): Promise<{ response(): Response }>;
  };
};

function decodeBase64(b64: string): Uint8Array<ArrayBuffer> {
  const binary = atob(b64);
  const buffer = new ArrayBuffer(binary.length);
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function encodeBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    const slice = bytes.subarray(offset, offset + chunkSize);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

function sniffImageKind(bytes: Uint8Array): "jpeg" | "png" | "webp" | null {
  if (bytes.length >= 4 && bytes[0] === 0xff && bytes[1] === 0xd8) return "jpeg";
  if (
    bytes.length >= 8
    && bytes[0] === 0x89
    && bytes[1] === 0x50
    && bytes[2] === 0x4e
    && bytes[3] === 0x47
    && bytes[4] === 0x0d
    && bytes[5] === 0x0a
    && bytes[6] === 0x1a
    && bytes[7] === 0x0a
  ) {
    return "png";
  }
  if (
    bytes.length >= 12
    && bytes[0] === 0x52
    && bytes[1] === 0x49
    && bytes[2] === 0x46
    && bytes[3] === 0x46
    && bytes[8] === 0x57
    && bytes[9] === 0x45
    && bytes[10] === 0x42
    && bytes[11] === 0x50
  ) {
    return "webp";
  }
  return null;
}

async function resolveWorkerExportEnv(): Promise<{
  bucket?: R2BucketLike;
  images?: ImagesBindingLike;
  readerBaseUrl: string;
  internalSecret: string;
}> {
  let cfEnv: Record<string, unknown> = {};
  try {
    const cloudflare = await import("cloudflare:workers");
    cfEnv = (cloudflare.env ?? {}) as unknown as Record<string, unknown>;
  } catch {
    // Local / test runtime without cloudflare:workers module
  }
  const procEnv = ((globalThis as unknown as { process?: { env?: Record<string, string | undefined> } }).process?.env) ?? {};
  const bucket = cfEnv.SALES_IMPORT_FILES && typeof (cfEnv.SALES_IMPORT_FILES as R2BucketLike).get === "function"
    ? (cfEnv.SALES_IMPORT_FILES as R2BucketLike)
    : undefined;
  const images = cfEnv.IMAGES && typeof (cfEnv.IMAGES as ImagesBindingLike).input === "function"
    ? (cfEnv.IMAGES as ImagesBindingLike)
    : undefined;
  const readerBaseUrl = String(cfEnv.TERUISI_DJANGO_MARKET_READER_BASE_URL ?? procEnv.TERUISI_DJANGO_MARKET_READER_BASE_URL ?? "");
  const internalSecret = String(cfEnv.TERUISI_DJANGO_INTERNAL_SECRET ?? procEnv.TERUISI_DJANGO_INTERNAL_SECRET ?? "");
  return { bucket, images, readerBaseUrl, internalSecret };
}

async function loadEmbeddableR2ImagesForGroup(
  principal: AppPrincipal,
  groupId: string,
  bucket: R2BucketLike,
  images?: ImagesBindingLike,
  signal?: AbortSignal,
): Promise<Record<string, string>> {
  const detailQuery = new URLSearchParams({ groupId });
  const detailRes = await requestMarketBenchmarkGroups<JsonRecord>(
    principal,
    { method: "GET", query: detailQuery },
    { signal },
  );
  const item = detailRes.data.item;
  if (!item || typeof item !== "object" || Array.isArray(item)) return {};
  const members = Array.isArray((item as JsonRecord).members) ? ((item as JsonRecord).members as unknown[]) : [];
  const imagesBySku: Record<string, string> = {};

  for (const rawMember of members.slice(0, 50)) {
    if (!rawMember || typeof rawMember !== "object") continue;
    const member = rawMember as JsonRecord;
    const skuCode = typeof member.skuCode === "string" ? member.skuCode.trim() : "";
    const objectKey = typeof member.imageObjectKey === "string" ? member.imageObjectKey.trim() : "";
    if (!skuCode || !objectKey) continue;
    try {
      const obj = await bucket.get(objectKey);
      if (!obj) continue;
      const rawBuf = await obj.arrayBuffer();
      if (!rawBuf.byteLength || rawBuf.byteLength > MAX_IMAGE_BYTES) continue;
      let bytes = new Uint8Array(rawBuf);
      let kind = sniffImageKind(bytes);
      if (kind === "webp") {
        if (!images) {
          // Never pass raw WebP into OOXML xl/media/ (corrupts Microsoft Excel workbooks)
          continue;
        }
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(bytes);
            controller.close();
          },
        });
        const transformed = await images.input(stream).output({ format: "image/png" });
        const pngBuf = await transformed.response().arrayBuffer();
        if (!pngBuf.byteLength || pngBuf.byteLength > MAX_IMAGE_BYTES) continue;
        bytes = new Uint8Array(pngBuf);
        kind = sniffImageKind(bytes);
      }
      if (kind === "png" || kind === "jpeg") {
        imagesBySku[skuCode] = encodeBase64(bytes);
      }
    } catch {
      // Single thumbnail failure never aborts workbook export
    }
  }
  return imagesBySku;
}

function normalizeReaderBaseUrl(value: string): URL | null {
  if (!value.trim()) return null;
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  const hostname = parsed.hostname.toLowerCase();
  const loopback = hostname === "localhost" || hostname === "127.0.0.1"
    || hostname === "::1" || hostname === "[::1]";
  if (
    !/^https?:$/.test(parsed.protocol)
    || (parsed.protocol === "http:" && !loopback)
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
    || (parsed.pathname !== "" && parsed.pathname !== "/")
  ) {
    return null;
  }
  return parsed;
}

async function requestReaderBenchmarkExportWithImages(
  principal: AppPrincipal,
  query: URLSearchParams,
  imagesBySku: Record<string, string>,
  readerBaseUrl: string,
  internalSecret: string,
  signal?: AbortSignal,
): Promise<{ data: JsonRecord; revision: string }> {
  const validatedBase = normalizeReaderBaseUrl(readerBaseUrl);
  if (!validatedBase) {
    throw new PublicApiError(503, "service_unavailable", "对标组嵌图导出服务地址配置无效");
  }
  const rawQuery = query.toString();
  const body = encoder.encode(JSON.stringify({ imagesBySku }));
  const bodySha256 = await salesGatewayBodySha256(body);
  const headers = await createMarketGatewayAuthHeaders({
    secret: internalSecret,
    principal,
    method: "POST",
    path: MARKET_BENCHMARK_GROUPS_PATH,
    rawQuery,
    bodySha256,
    timestamp: Math.floor(Date.now() / 1_000),
    requestId: crypto.randomUUID(),
  });
  headers.set("content-type", "application/json; charset=utf-8");
  const target = new URL(MARKET_BENCHMARK_GROUPS_PATH, validatedBase);
  target.search = rawQuery;
  const { response, data } = await fetchBoundedJson({
    url: target.toString(),
    init: { method: "POST", headers, body, cache: "no-store", redirect: "manual" },
    timeoutMs: 30_000,
    maxBytes: 16 * 1024 * 1024,
    signal,
  });
  if (!response.ok || !data || typeof data !== "object" || Array.isArray(data)) {
    throw new PublicApiError(503, "service_unavailable", "对标组嵌图导出服务暂时不可用");
  }
  const revision = response.headers.get("x-market-data-revision") ?? "";
  return { data: data as JsonRecord, revision };
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组");
    const params = new URL(request.url).searchParams;
    const isExport = params.get("export")?.trim().toLowerCase() === "xlsx";
    const groupId = params.get("groupId")?.trim() ?? "";

    if (isExport && groupId) {
      const workerEnv = await resolveWorkerExportEnv();
      let exportData: JsonRecord | null = null;
      let revision = "";
      if (workerEnv.bucket && normalizeReaderBaseUrl(workerEnv.readerBaseUrl) && workerEnv.internalSecret.length >= 32) {
        try {
          const imagesBySku = await loadEmbeddableR2ImagesForGroup(
            principal,
            groupId,
            workerEnv.bucket,
            workerEnv.images,
            request.signal,
          );
          if (Object.keys(imagesBySku).length > 0) {
            const posted = await requestReaderBenchmarkExportWithImages(
              principal,
              params,
              imagesBySku,
              workerEnv.readerBaseUrl,
              workerEnv.internalSecret,
              request.signal,
            );
            exportData = posted.data;
            revision = posted.revision;
          }
        } catch {
          if (request.signal.aborted) {
            throw new PublicApiError(503, "service_unavailable", "对标组导出请求已取消");
          }
          // Fall back gracefully to unembedded GET export if image-embedded POST fails
          exportData = null;
          revision = "";
        }
      }
      if (!exportData) {
        const fallback = await requestMarketBenchmarkGroups<JsonRecord>(
          principal,
          { method: "GET", query: params },
          { signal: request.signal },
        );
        exportData = fallback.data;
        revision = fallback.revision;
      }
      const base64 = typeof exportData.base64 === "string" ? exportData.base64 : "";
      const fileName = typeof exportData.fileName === "string" ? exportData.fileName : "benchmark-group.xlsx";
      if (!base64) {
        throw new PublicApiError(503, "service_unavailable", "对标组导出文件生成为空");
      }
      const bytes = decodeBase64(base64);
      const safeAsciiName = fileName.replace(/[^A-Za-z0-9._-]/g, "_");
      return new Response(bytes, {
        status: 200,
        headers: {
          "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          "content-disposition": `attachment; filename="${safeAsciiName}"; filename*=UTF-8''${encodeURIComponent(fileName)}`,
          "cache-control": "no-store",
          "x-market-data-revision": revision,
        },
      });
    }

    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "GET", query: params },
      { signal: request.signal },
    );
    if (isExport) {
      const base64 = typeof result.data.base64 === "string" ? result.data.base64 : "";
      const fileName = typeof result.data.fileName === "string" ? result.data.fileName : "benchmark-group.xlsx";
      if (!base64) {
        throw new PublicApiError(503, "service_unavailable", "对标组导出文件生成为空");
      }
      const bytes = decodeBase64(base64);
      const safeAsciiName = fileName.replace(/[^A-Za-z0-9._-]/g, "_");
      return new Response(bytes, {
        status: 200,
        headers: {
          "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          "content-disposition": `attachment; filename="${safeAsciiName}"; filename*=UTF-8''${encodeURIComponent(fileName)}`,
          "cache-control": "no-store",
          "x-market-data-revision": result.revision,
        },
      });
    }
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组写入");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "POST", payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "创建市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function PATCH(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组更新");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "PATCH", payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "更新市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function DELETE(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组删除");
    const params = new URL(request.url).searchParams;
    let payload: JsonRecord | undefined;
    if (!params.get("groupId")) {
      payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    }
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "DELETE", query: params, payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "删除市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
