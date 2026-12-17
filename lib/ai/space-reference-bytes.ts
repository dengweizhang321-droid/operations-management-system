import { requireUnrestrictedDataScope, type AppPrincipal } from "@/lib/auth/authorization";
import { MARKET_QUERIES_PATH, requestDjangoMarketService } from "@/lib/django/market-service";
import { createDjangoNetshopService } from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import { netshopPlatformsForPrincipal } from "@/lib/netshop/access";
import { readNetshopProductImageObject, type StoredNetshopProductImage } from "@/lib/netshop/product-image-assets";
import { aiSha256 } from "@/lib/django/ai-service";

const MARKET_IMAGE_RE = /^\/api\/market\/images\/([a-f0-9]{64})$/;
const NETSHOP_IMAGE_RE = /^\/api\/netshop\/product-images\/([a-f0-9]{64})$/;
const ALLOWED_MIME = new Set(["image/png", "image/jpeg", "image/webp"]);
const MAX_REF_COUNT = 4;
const MAX_SINGLE_BYTES = 1536 * 1024;
const MAX_TOTAL_BYTES = 5632 * 1024;

export type HydratedSpaceReferencePayload = {
  source: "own_sku" | "market_competitor" | "custom";
  imageUrl: string;
  label: string;
  mimeType: string;
  sha256: string;
  byteSize: number;
  base64: string;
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

export async function hydrateSpaceReferencePayloads(
  principal: AppPrincipal,
  rawRefs: unknown[],
  signal?: AbortSignal,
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
      netshopPlatformsForPrincipal(principal, ["天猫"]);
      const hash = netshopMatch[1]!;
      const metaRes = await createDjangoNetshopService().request<{ item?: StoredNetshopProductImage | null }>(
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
      const stored = await readNetshopProductImageObject(meta);
      if (!stored || !ALLOWED_MIME.has(stored.mimeType)) {
        throw new PublicApiError(400, "invalid_request", "自家商品参考图缓存不可用或格式不支持。");
      }
      if (stored.sizeBytes <= 0 || stored.sizeBytes > MAX_SINGLE_BYTES) {
        throw new PublicApiError(413, "payload_too_large", "单张参考图不能超过 1.5 MB。");
      }
      bytes = new Uint8Array(await new Response(stored.object.body).arrayBuffer());
      mimeType = stored.mimeType;
    } else {
      throw new PublicApiError(
        400,
        "invalid_request",
        "多参考图生图仅支持站内已缓存的自家商品图或市场竞品图，不支持任意外部链接。",
      );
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
      imageUrl,
      label,
      mimeType,
      sha256,
      byteSize: bytes.byteLength,
      base64: bytesToBase64(bytes),
    });
  }

  return hydrated;
}
