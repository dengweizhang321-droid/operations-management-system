import type { AnnotationImageForModel } from "./annotation-model-image";

/**
 * Local check whether a SKU's new main image still shows the same product, price and
 * promotion as its previous one. It never calls a model.
 *
 * Both images are drawn at 400 x 400 and compared in overlapping 10 x 10 blocks; the
 * largest average block difference decides. Calibrated on 5,276 real image changes
 * (docs/market-sku-image-reuse-20261213): re-encoded images mostly stay below 20, the
 * smallest real one-digit price change measured 74.9, and a synthetic one-digit change
 * in 24 px text on an 800 px image measured 20.4. Anything unclear counts as different.
 */
export const IMAGE_COMPARE_SIZE = 400;
const BLOCK = 10;
export const IMAGE_SAME_MAX_BLOCK_DIFFERENCE = 20;

export type ComparableImage = { width: number; height: number; rgb: Uint8Array };
type CompareBinding = {
  input(stream: ReadableStream): {
    transform(options: { width: number; height: number; fit: "pad" }): {
      output(options: { format: "image/png" }): Promise<{ response(): Response }>;
    };
  };
};

/** Minimal decoder for the 8-bit, non-interlaced PNG the image service returns; null for anything else. */
export async function decodePng(bytes: Uint8Array): Promise<ComparableImage | null> {
  const signature = [137, 80, 78, 71, 13, 10, 26, 10];
  if (bytes.length < 33 || signature.some((value, index) => bytes[index] !== value)) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let width = 0, height = 0, channels = 0;
  const parts: Uint8Array[] = [];
  for (let offset = 8; offset + 12 <= bytes.length;) {
    const length = view.getUint32(offset);
    const type = String.fromCharCode(...bytes.subarray(offset + 4, offset + 8));
    const start = offset + 8;
    if (start + length + 4 > bytes.length) return null;
    if (type === "IHDR") {
      width = view.getUint32(start); height = view.getUint32(start + 4);
      channels = ({ 0: 1, 2: 3, 4: 2, 6: 4 } as Record<number, number>)[bytes[start + 9]!] ?? 0;
      if (bytes[start + 8] !== 8 || bytes[start + 12] !== 0 || !channels || !width || !height || width * height > 4_000_000) return null;
    } else if (type === "IDAT") parts.push(bytes.slice(start, start + length));
    else if (type === "IEND") break;
    offset = start + length + 4;
  }
  if (!channels || !parts.length) return null;
  const inflated = new Uint8Array(await new Response(new Blob(parts as BlobPart[]).stream().pipeThrough(new DecompressionStream("deflate"))).arrayBuffer());
  const stride = width * channels;
  if (inflated.length !== (stride + 1) * height) return null;
  const raw = new Uint8Array(stride * height);
  for (let y = 0; y < height; y += 1) {
    const filter = inflated[y * (stride + 1)]!;
    if (filter > 4) return null;
    for (let x = 0; x < stride; x += 1) {
      const at = y * stride + x;
      const left = x >= channels ? raw[at - channels]! : 0;
      const up = y ? raw[at - stride]! : 0;
      const corner = y && x >= channels ? raw[at - stride - channels]! : 0;
      let predictor = 0;
      if (filter === 1) predictor = left;
      else if (filter === 2) predictor = up;
      else if (filter === 3) predictor = (left + up) >> 1;
      else if (filter === 4) {
        const p = left + up - corner, a = Math.abs(p - left), b = Math.abs(p - up), c = Math.abs(p - corner);
        predictor = a <= b && a <= c ? left : b <= c ? up : corner;
      }
      raw[at] = (inflated[y * (stride + 1) + 1 + x]! + predictor) & 255;
    }
  }
  const rgb = new Uint8Array(width * height * 3);
  for (let index = 0; index < width * height; index += 1) {
    const source = index * channels;
    const alpha = channels === 2 || channels === 4 ? raw[source + channels - 1]! / 255 : 1;
    for (let color = 0; color < 3; color += 1) {
      rgb[index * 3 + color] = Math.round(raw[source + (channels > 2 ? color : 0)]! * alpha + 255 * (1 - alpha));
    }
  }
  return { width, height, rgb };
}

/** Largest average colour difference of any block, 0-255. Different sizes are never the same. */
export function maxBlockDifference(a: ComparableImage, b: ComparableImage) {
  if (a.width !== b.width || a.height !== b.height || a.width < BLOCK || a.height < BLOCK) return 255;
  let largest = 0;
  for (let top = 0; top + BLOCK <= a.height; top += BLOCK / 2) {
    for (let left = 0; left + BLOCK <= a.width; left += BLOCK / 2) {
      let sum = 0;
      for (let y = top; y < top + BLOCK; y += 1) {
        for (let x = left; x < left + BLOCK; x += 1) {
          const at = (y * a.width + x) * 3;
          sum += Math.max(Math.abs(a.rgb[at]! - b.rgb[at]!), Math.abs(a.rgb[at + 1]! - b.rgb[at + 1]!), Math.abs(a.rgb[at + 2]! - b.rgb[at + 2]!));
        }
      }
      if (sum > largest) largest = sum;
    }
  }
  return largest / (BLOCK * BLOCK);
}

async function comparable(image: AnnotationImageForModel, binding: CompareBinding) {
  const output = await binding.input(new Blob([image.bytes as BlobPart]).stream())
    .transform({ width: IMAGE_COMPARE_SIZE, height: IMAGE_COMPARE_SIZE, fit: "pad" }).output({ format: "image/png" });
  const response = output.response();
  return response.ok ? decodePng(new Uint8Array(await response.arrayBuffer())) : null;
}

/** False whenever the comparison cannot be made, so the normal recognition runs. */
export async function imagesShowTheSame(current: AnnotationImageForModel, previous: AnnotationImageForModel, binding: unknown) {
  if (!binding || typeof (binding as CompareBinding).input !== "function") return false;
  const [a, b] = await Promise.all([comparable(current, binding as CompareBinding), comparable(previous, binding as CompareBinding)]);
  return Boolean(a && b && maxBlockDifference(a, b) < IMAGE_SAME_MAX_BLOCK_DIFFERENCE);
}
