import { env } from "cloudflare:workers";
import { loadAnnotationImage, type AnnotationImageCacheReference } from "./annotation-cached-image";
import { imagesShowTheSame } from "./annotation-image-compare";

import {
  optimizeAnnotationImageForModel,
  type AnnotationImageForModel,
  type AnnotationImagesBinding,
} from "@/lib/market/annotation-model-image";

export function annotationImagesBinding() {
  const binding = env.IMAGES as AnnotationImagesBinding | undefined;
  return binding && typeof binding.input === "function" ? binding : undefined;
}

export function optimizeAnnotationImageWithRuntime<T extends AnnotationImageForModel>(image: T) {
  return optimizeAnnotationImageForModel(image, annotationImagesBinding());
}

const PREVIOUS_IMAGE_COMPARE_MS = 15_000;

/** Whether the new image still shows what the SKU's previous image showed. Any failure means "compare again with the model". */
export async function previousImageStillMatches(input: {
  imageUrl: string; imageContentSha256: string; cache: AnnotationImageCacheReference | null;
  previousImageUrl: string; previousCache: AnnotationImageCacheReference; deadlineAt: number;
}) {
  const deadlineAt = Math.min(input.deadlineAt, Date.now() + PREVIOUS_IMAGE_COMPARE_MS);
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      (async () => {
        const [current, previous] = await Promise.all([
          loadAnnotationImageWithRuntime({ imageUrl: input.imageUrl, imageContentSha256: input.imageContentSha256, cache: input.cache, deadlineAt }),
          loadAnnotationImageWithRuntime({ imageUrl: input.previousImageUrl, imageContentSha256: input.previousCache.contentSha256, cache: input.previousCache, deadlineAt }),
        ]);
        return imagesShowTheSame(current, previous, env.IMAGES);
      })(),
      new Promise<false>((resolve) => { timer = setTimeout(() => resolve(false), Math.max(1, deadlineAt - Date.now())); }),
    ]);
  } catch {
    return false;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

export function loadAnnotationImageWithRuntime(input: Omit<Parameters<typeof loadAnnotationImage>[0], "bucket">) {
  return loadAnnotationImage({ ...input, bucket: env.SALES_IMPORT_FILES });
}
