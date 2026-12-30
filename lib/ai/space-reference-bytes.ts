import { AuthorizationError, requireUnrestrictedDataScope, type AppPrincipal } from "@/lib/auth/authorization";
import { MARKET_QUERIES_PATH, requestDjangoMarketService } from "@/lib/django/market-service";
import {
  createDjangoNetshopService,
  NETSHOP_VERIFY_JD_PRODUCT_IMAGE_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import {
  netshopPlatformOptionsForPrincipal,
  netshopPlatformsForPrincipal,
  requireSupportedInsightScope,
} from "@/lib/netshop/access";
import {
  normalizeAllowedJdProductImageUrl,
  readNetshopProductImageObject,
  sniffNetshopProductImage,
  type StoredNetshopProductImage,
} from "@/lib/netshop/product-image-assets";
import { aiSha256 } from "@/lib/django/ai-service";

const MARKET_IMAGE_RE = /^\/api\/market\/images\/([a-f0-9]{64})$/;
const NETSHOP_IMAGE_RE = /^\/api\/netshop\/product-images\/([a-f0-9]{64})$/;
const ALLOWED_MIME = new Set(["image/png", "image/jpeg", "image/webp"]);
const MAX_REF_COUNT = 4;
const MAX_SINGLE_BYTES = 1536 * 1024;
const MAX_TOTAL_BYTES = 5632 * 1024;
const JD_CDN_FETCH_TIMEOUT_MS = 10_000;

export type HydratedSpaceReferencePayload = {
  source: "own_sku" | "market_competitor" | "custom";
  imageUrl: string;
  label: string;
  mimeType: string;
  sha256: string;
  byteSize: number;
  base64: string;
};

export type HydrateSpaceReferenceOptions = {
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  netshopService?: ReturnType<typeof createDjangoNetshopService>;
  readProductImageObject?: typeof readNetshopProductImageObject;
};

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

async function readR2Object(objectKey: string): Promise<Uint8Array> {
  let bucket: { get(key: string): Promise<{ arrayBuffer(): Promise<ArrayBuffer>; size: number } | null> } | undefined;
  try {
    const mod = await import("cloudflare:workers");
    bucket = (mod.env as unknown as Record<string, typeof bucket>).SALES_IMPORT_FILES;
  } catch {
    bucket = undefined;
  }
  if (!bucket) {
    throw new PublicApiError(503, "service_unavailable", "参考图对象存储不可用，请稍后重试。");
  }
  const obj = await bucket.get(objectKey);
  if (!obj) {
    throw new PublicApiError(404, "not_found", "参考图缓存文件缺失，请重新拉取参考图。");
  }
  return new Uint8Array(await obj.arrayBuffer());
}

async function readResponseBodyWithLimit(
  response: Response,
  maxBytes: number,
): Promise<Uint8Array | null> {
  if (!response.body) {
    const bytes = new Uint8Array(await response.arrayBuffer());
    return bytes.byteLength <= maxBytes ? bytes : null;
  }

  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      totalBytes += value.byteLength;
      if (totalBytes > maxBytes) {
        await reader.cancel().catch(() => undefined);
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return combined;
}

async function fetchVerifiedJdProductImage(
  jdUrl: string,
  options: { signal?: AbortSignal; fetchImpl?: typeof fetch; timeoutMs?: number },
): Promise<{ bytes: Uint8Array; mimeType: string }> {
  const fetcher = options.fetchImpl ?? globalThis.fetch;
  if (!fetcher) {
    throw new PublicApiError(503, "service_unavailable", "京东商品参考图拉取服务不可用，请稍后重试。");
  }
  const timeoutMs = options.timeoutMs ?? JD_CDN_FETCH_TIMEOUT_MS;
  const controller = new AbortController();
  const onAbort = () => controller.abort(options.signal?.reason);
  if (options.signal) {
    if (options.signal.aborted) {
      controller.abort(options.signal.reason);
    } else {
      options.signal.addEventListener("abort", onAbort, { once: true });
    }
  }
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    let response: Response;
    try {
      response = await fetcher(jdUrl, {
        method: "GET",
        redirect: "manual",
        headers: { accept: "image/jpeg,image/png,image/webp" },
        signal: controller.signal,
      });
    } catch {
      if (controller.signal.aborted) {
        throw new PublicApiError(503, "service_unavailable", "京东商品参考图拉取超时，请稍后重试。");
      }
      throw new PublicApiError(503, "service_unavailable", "京东商品参考图拉取失败，请稍后重试。");
    }

    if (response.status >= 300 && response.status < 400) {
      await response.body?.cancel().catch(() => undefined);
      throw new PublicApiError(400, "invalid_request", "京东商品参考图发生重定向，已安全拦截。");
    }
    if (!response.ok) {
      await response.body?.cancel().catch(() => undefined);
      if (response.status === 404) {
        throw new PublicApiError(404, "not_found", "京东商品参考图原图不存在或已失效。");
      }
      throw new PublicApiError(503, "service_unavailable", "京东商品参考图暂时无法读取，请稍后重试。");
    }

    const contentLength = response.headers.get("content-length");
    if (contentLength !== null) {
      const normalizedLength = contentLength.trim();
      if (/^\d+$/.test(normalizedLength) && Number(normalizedLength) > MAX_SINGLE_BYTES) {
        await response.body?.cancel().catch(() => undefined);
        throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
      }
    }

    let bytes: Uint8Array | null;
    try {
      bytes = await readResponseBodyWithLimit(response, MAX_SINGLE_BYTES);
    } catch {
      if (controller.signal.aborted) {
        throw new PublicApiError(503, "service_unavailable", "京东商品参考图拉取超时，请稍后重试。");
      }
      throw new PublicApiError(503, "service_unavailable", "京东商品参考图读取失败，请稍后重试。");
    }
    if (bytes === null) {
      throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
    }
    if (bytes.byteLength === 0) {
      throw new PublicApiError(400, "invalid_request", "京东商品参考图格式无效或图片结构损坏。");
    }

    let mimeType: string;
    try {
      const sniffed = sniffNetshopProductImage(bytes);
      if (!ALLOWED_MIME.has(sniffed.mimeType)) {
        throw new Error("unsupported mime");
      }
      mimeType = sniffed.mimeType;
    } catch {
      throw new PublicApiError(400, "invalid_request", "京东商品参考图格式无效或图片结构损坏。");
    }

    return { bytes, mimeType };
  } finally {
    clearTimeout(timer);
    if (options.signal) {
      options.signal.removeEventListener("abort", onAbort);
    }
  }
}

export async function hydrateSpaceReferencePayloads(
  principal: AppPrincipal,
  rawRefs: unknown[],
  signal?: AbortSignal,
  options: HydrateSpaceReferenceOptions = {},
): Promise<HydratedSpaceReferencePayload[]> {
  if (rawRefs.length > MAX_REF_COUNT) {
    throw new PublicApiError(400, "invalid_request", `参考图最多选择 ${MAX_REF_COUNT} 张。`);
  }
  const hydrated: HydratedSpaceReferencePayload[] = [];
  let totalBytes = 0;

  for (const raw of rawRefs) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      throw new PublicApiError(400, "invalid_request", "参考图格式无效。");
    }
    const item = raw as Record<string, unknown>;
    const imageUrl = typeof item.imageUrl === "string" ? item.imageUrl.trim() : "";
    const label = typeof item.label === "string" ? item.label.trim().slice(0, 120) : "";
    const source: HydratedSpaceReferencePayload["source"] =
      item.source === "market_competitor" || item.source === "custom" ? item.source : "own_sku";

    const marketMatch = MARKET_IMAGE_RE.exec(imageUrl);
    const netshopMatch = NETSHOP_IMAGE_RE.exec(imageUrl);

    let bytes: Uint8Array;
    let mimeType: string;
    let resolvedImageUrl = imageUrl;

    if (marketMatch) {
      requireUnrestrictedDataScope(principal, "市场商品参考图");
      const contentHash = marketMatch[1]!;
      const metaRes = await requestDjangoMarketService<{
        contentSha256: string;
        objectKey: string;
        mimeType: string;
        sizeBytes: number;
      }>(
        principal,
        {
          path: MARKET_QUERIES_PATH,
          service: "reader",
          payload: { operation: "image_metadata", contentHash },
        },
        { signal },
      );
      const meta = metaRes.data;
      if (!meta?.objectKey || !ALLOWED_MIME.has(meta.mimeType) || meta.contentSha256 !== contentHash) {
        throw new PublicApiError(400, "invalid_request", "市场竞品参考图元数据无效或格式不支持。");
      }
      if (meta.sizeBytes <= 0 || meta.sizeBytes > MAX_SINGLE_BYTES) {
        throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
      }
      bytes = await readR2Object(meta.objectKey);
      mimeType = meta.mimeType;
    } else if (netshopMatch) {
      requireSupportedInsightScope(principal);
      const allowedPlatforms = netshopPlatformOptionsForPrincipal(principal);
      if (allowedPlatforms.length === 0) {
        throw new AuthorizationError(403, "access_denied", "当前账号没有可读取的网店平台范围");
      }
      const hash = netshopMatch[1]!;
      const netshopService = options.netshopService ?? createDjangoNetshopService();
      const metaRes = await netshopService.request<{ item?: StoredNetshopProductImage | null }>(
        principal,
        {
          method: "GET",
          path: `/api/netshop/product-images/${hash}/metadata`,
          service: "reader",
          acceptedErrorStatuses: [404],
        },
        { signal },
      );
      const meta = metaRes.status === 404 ? null : metaRes.data?.item;
      if (!meta) {
        throw new PublicApiError(404, "not_found", "自家商品参考图元数据不存在，请重新拉取。");
      }
      const readObject = options.readProductImageObject ?? readNetshopProductImageObject;
      const stored = await readObject(meta);
      if (!stored || !ALLOWED_MIME.has(stored.mimeType)) {
        throw new PublicApiError(400, "invalid_request", "自家商品参考图缓存不可用或格式不支持。");
      }
      if (stored.sizeBytes <= 0 || stored.sizeBytes > MAX_SINGLE_BYTES) {
        throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
      }
      bytes = new Uint8Array(await new Response(stored.object.body).arrayBuffer());
      mimeType = stored.mimeType;
    } else {
      const jdUrl = normalizeAllowedJdProductImageUrl(imageUrl);
      if (!jdUrl) {
        throw new PublicApiError(
          400,
          "invalid_request",
          "多参考图生图仅支持站内已缓存的自家商品图、已入库京东商品主图或市场竞品图，不支持任意外部链接。",
        );
      }
      requireSupportedInsightScope(principal);
      netshopPlatformsForPrincipal(principal, ["京东"]);
      const netshopService = options.netshopService ?? createDjangoNetshopService();
      const verifyRes = await netshopService.request<{ item?: { imageUrl: string } | null }>(
        principal,
        {
          method: "GET",
          path: NETSHOP_VERIFY_JD_PRODUCT_IMAGE_PATH,
          query: new URLSearchParams({ imageUrl: jdUrl }),
          service: "reader",
          acceptedErrorStatuses: [404],
        },
        { signal },
      );
      if (verifyRes.status === 404 || !verifyRes.data?.item) {
        throw new PublicApiError(
          404,
          "not_found",
          "京东商品参考图未在当前授权店铺商品库中找到，请重新选择。",
        );
      }
      const fetched = await fetchVerifiedJdProductImage(jdUrl, {
        signal,
        fetchImpl: options.fetchImpl,
        timeoutMs: options.timeoutMs,
      });
      bytes = fetched.bytes;
      mimeType = fetched.mimeType;
      resolvedImageUrl = jdUrl;
    }

    if (bytes.byteLength === 0 || bytes.byteLength > MAX_SINGLE_BYTES) {
      throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
    }
    totalBytes += bytes.byteLength;
    if (totalBytes > MAX_TOTAL_BYTES) {
      throw new PublicApiError(413, "payload_too_large", "所选参考图总大小不能超过 5.5 MB。");
    }
    const sha256 = await aiSha256(bytes);
    hydrated.push({
      source,
      imageUrl: resolvedImageUrl,
      label,
      mimeType,
      sha256,
      byteSize: bytes.byteLength,
      base64: bytesToBase64(bytes),
    });
  }

  return hydrated;
}
