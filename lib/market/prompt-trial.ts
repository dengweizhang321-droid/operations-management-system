import type { AppPrincipal } from "@/lib/auth/authorization";
import { PublicApiError } from "@/lib/http/api-error";
import { runVisionAnnotation, VisionAnnotationExecutionError } from "@/lib/market/annotation-model";

const text = (value: unknown) => typeof value === "string" ? value.trim() : "";

/** One recognition with an unsaved prompt, to compare before activating it. Calls the model, stores nothing. */
export async function runPromptTrial(principal: AppPrincipal, command: Record<string, unknown>) {
  const segments = Array.isArray(command.segments) ? command.segments.filter((item): item is string => typeof item === "string" && Boolean(item.trim())) : [];
  const imageUrl = text(command.imageUrl);
  if (!text(command.modelId) || !text(command.promptBody) || !segments.length || !/^https:\/\/img\d+\.360buyimg\.com\//i.test(imageUrl)) {
    throw new PublicApiError(400, "invalid_request", "试跑缺少模型、Prompt、细分品类或京东主图地址");
  }
  const result = await runVisionAnnotation({
    // The provider requires a task identity with every call; a trial belongs to no annotation job.
    principal, jobId: `prompt-trial/${crypto.randomUUID()}`, modelId: text(command.modelId), promptBody: text(command.promptBody), segments, imageUrl,
    skuCode: text(command.skuCode), productName: text(command.productName), brand: text(command.brand),
  }).catch((error: unknown) => {
    // The message is already sanitized; without it the tool could only report a generic failure.
    throw error instanceof VisionAnnotationExecutionError ? new PublicApiError(503, "service_unavailable", error.message) : error;
  });
  return { ok: true, result: { segment: result.segment, priceType: result.priceType, imagePriceCents: result.imagePriceCents,
    confidenceBps: result.confidenceBps, reason: result.reason } };
}
