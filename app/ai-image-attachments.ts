"use client";

export type ChatImageMimeType = "image/png" | "image/jpeg" | "image/webp";

export type ChatImagePayload = {
  name: string;
  mimeType: ChatImageMimeType;
  base64: string;
};

export type PendingChatImage = ChatImagePayload & {
  id: string;
  sizeBytes: number;
  previewUrl: string;
  width?: number;
  height?: number;
  compressed?: boolean;
};

export const CHAT_IMAGE_MAX_COUNT = 4;
export const CHAT_IMAGE_MAX_BYTES = 512 * 1024;
export const CHAT_IMAGE_TOTAL_BYTES = 720 * 1024;

const DIRECT_MIME_TYPES = new Set<string>(["image/png", "image/jpeg", "image/webp"]);
const IMAGE_NAME_RE = /\.(?:png|jpe?g|webp|gif|bmp|avif)$/i;

export function isImageFile(file: File): boolean {
  return file.type.startsWith("image/") || IMAGE_NAME_RE.test(file.name);
}

export function formatAttachmentSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  return btoa(binary);
}

function normalizeImageName(rawName: string, mimeType: ChatImageMimeType): string {
  const ext = mimeType === "image/png" ? "png" : mimeType === "image/jpeg" ? "jpg" : "webp";
  const cleaned = rawName.trim().replace(/[\\/:*?"<>|\u0000-\u001f]+/g, "_");
  const base = cleaned || `pasted-image.${ext}`;
  const replaced = /\.[A-Za-z0-9]{1,8}$/.test(base) ? base.replace(/\.[A-Za-z0-9]{1,8}$/, `.${ext}`) : `${base}.${ext}`;
  return replaced.slice(0, 120);
}

function loadImageBitmapSource(file: Blob): Promise<{ img: HTMLImageElement; revoke: () => void }> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => resolve({ img, revoke: () => URL.revokeObjectURL(url) });
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("无法解析该图片文件，请尝试 PNG、JPG 或 WebP 格式。"));
    };
    img.src = url;
  });
}

function canvasToBlob(canvas: HTMLCanvasElement, mimeType: ChatImageMimeType, quality?: number): Promise<Blob | null> {
  return new Promise((resolve) => canvas.toBlob((blob) => resolve(blob), mimeType, quality));
}

async function compressImageToLimit(file: File, maxBytes: number): Promise<{ bytes: Uint8Array; mimeType: ChatImageMimeType; width: number; height: number }> {
  const { img, revoke } = await loadImageBitmapSource(file);
  try {
    const origW = img.naturalWidth || img.width || 1;
    const origH = img.naturalHeight || img.height || 1;
    const maxEdges = [1600, 1280, 960, 720];
    const attempts: Array<{ mime: ChatImageMimeType; quality: number }> = [
      { mime: "image/webp", quality: 0.86 },
      { mime: "image/jpeg", quality: 0.84 },
      { mime: "image/webp", quality: 0.72 },
      { mime: "image/jpeg", quality: 0.70 },
      { mime: "image/jpeg", quality: 0.54 },
    ];
    for (const maxEdge of maxEdges) {
      const scale = Math.min(1, maxEdge / Math.max(origW, origH));
      const width = Math.max(1, Math.round(origW * scale));
      const height = Math.max(1, Math.round(origH * scale));
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      if (!ctx) throw new Error("浏览器画布不可用，无法压缩图片。");
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, width, height);
      ctx.drawImage(img, 0, 0, width, height);
      for (const attempt of attempts) {
        const blob = await canvasToBlob(canvas, attempt.mime, attempt.quality);
        if (!blob || !DIRECT_MIME_TYPES.has(blob.type)) continue;
        if (blob.size > 0 && blob.size <= maxBytes) {
          return {
            bytes: new Uint8Array(await blob.arrayBuffer()),
            mimeType: blob.type as ChatImageMimeType,
            width,
            height,
          };
        }
      }
    }
    throw new Error(`图片“${file.name || "未命名"}”压缩后仍超过 ${formatAttachmentSize(maxBytes)}，请裁剪后再试。`);
  } finally {
    revoke();
  }
}

export async function prepareImageAttachment(
  file: File,
  options: { maxBytes?: number; targetBytes?: number } = {},
): Promise<PendingChatImage> {
  if (!isImageFile(file)) {
    throw new Error(`“${file.name || "文件"}”不是受支持的图片格式（支持 PNG / JPG / WebP）。`);
  }
  const maxBytes = options.maxBytes ?? CHAT_IMAGE_MAX_BYTES;
  const targetBytes = Math.min(maxBytes, options.targetBytes ?? 380 * 1024);
  if (DIRECT_MIME_TYPES.has(file.type) && file.size > 0 && file.size <= targetBytes) {
    const bytes = new Uint8Array(await file.arrayBuffer());
    const mimeType = file.type as ChatImageMimeType;
    const base64 = bytesToBase64(bytes);
    return {
      id: `img-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`,
      name: normalizeImageName(file.name, mimeType),
      mimeType,
      base64,
      sizeBytes: bytes.byteLength,
      previewUrl: `data:${mimeType};base64,${base64}`,
      compressed: false,
    };
  }
  const compressed = await compressImageToLimit(file, maxBytes);
  const base64 = bytesToBase64(compressed.bytes);
  return {
    id: `img-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`,
    name: normalizeImageName(file.name, compressed.mimeType),
    mimeType: compressed.mimeType,
    base64,
    sizeBytes: compressed.bytes.byteLength,
    previewUrl: `data:${compressed.mimeType};base64,${base64}`,
    width: compressed.width,
    height: compressed.height,
    compressed: true,
  };
}

export function extractClipboardImages(clipboardData: DataTransfer | null): File[] {
  if (!clipboardData) return [];
  const files: File[] = [];
  for (const item of Array.from(clipboardData.items ?? [])) {
    if (item.kind === "file" && item.type.startsWith("image/")) {
      const file = item.getAsFile();
      if (file) files.push(file);
    }
  }
  if (!files.length && clipboardData.files?.length) {
    for (const file of Array.from(clipboardData.files)) {
      if (isImageFile(file)) files.push(file);
    }
  }
  return files;
}

export function hasFileTransfer(dataTransfer: DataTransfer | null): boolean {
  if (!dataTransfer) return false;
  if (Array.from(dataTransfer.types ?? []).includes("Files")) return true;
  return (dataTransfer.files?.length ?? 0) > 0;
}
