import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
  type AppPrincipal,
} from "@/lib/auth/authorization";
import {
  MARKET_COMMANDS_PATH,
  MARKET_QUERIES_PATH,
  DjangoMarketServiceResponseError,
  requestDjangoMarketService,
  requestAnnotationControl,
} from "@/lib/django/market-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";
import {
  listAnnotationModels,
  listPromptTextModels,
  runPromptTextCompletion,
  runVisionAnnotation,
} from "@/lib/market/annotation-model";
import { runClaimedDjangoMarketVisionTask } from "@/lib/market/django-annotation-runner";
import { annotationFailure } from "@/lib/market/annotation-failure";
import { annotationControlCommand } from "@/lib/market/annotation-control-contract";

type JsonRecord = Record<string, unknown>;
const MARKET_ANNOTATION_BODY_BYTES_MAX = 256 * 1024;
const ADMIN_ACTIONS = new Set([
  "commit",
  "commit_selected",
  "rebuild_stale_selected",
  "activate_prompt",
  "rollback_prompt",
  "delete_prompt",
  "delete_job",
  "create_agent",
  "revoke_agent",
  "mark_gold",
  "trial_prompt",
  "save_validation_samples",
  "remove_validation_sample",
  "set_auto_classification",
  "hide_duplicate_reviews",
  "restore_hidden_reviews",
  "set_auto_annotation",
]);

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function integerParam(params: URLSearchParams, key: string, fallback: number) {
  const value = params.get(key);
  if (value === null || value === "") return fallback;
  if (!/^\d+$/.test(value)) {
    throw new PublicApiError(400, "invalid_request", `${key} 必须是整数`);
  }
  return Number(value);
}

function annotationParams(params: URLSearchParams): JsonRecord {
  return {
    jobId: params.get("jobId")?.trim() ?? "",
    aggregateJobs: params.get("aggregateJobs") === "1",
    itemCategory: params.get("itemCategory")?.trim() ?? "",
    itemCategories: params.getAll("itemCategory"),
    q: params.get("q")?.trim() ?? "",
    page: integerParam(params, "page", 1),
    pageSize: integerParam(params, "pageSize", 30),
    itemPage: integerParam(params, "itemPage", 1),
    itemPageSize: integerParam(params, "itemPageSize", 20),
    itemSegments: params.getAll("itemSegment"),
    storageStatuses: params.getAll("storageStatus")
      .filter((value) => value === "pending" || value === "committed"),
    recognitionSources: params.getAll("recognitionSource")
      .filter((value) => value === "ai" || value === "non_ai"),
    reviewQueue: params.get("reviewQueue")?.trim() ?? "",
    priceTypes: params.getAll("priceType"),
    itemQuery: params.get("itemQuery")?.trim() ?? "",
    includeCatalog: params.get("includeCatalog") === "1",
    deferSelectionCounts: params.get("deferSelectionCounts") === "1",
  };
}

async function marketQuery<T extends JsonRecord>(
  principal: AppPrincipal,
  view: string,
  params: JsonRecord,
  signal?: AbortSignal,
) {
  return requestDjangoMarketService<T>(
    principal,
    {
      path: MARKET_QUERIES_PATH,
      service: "reader",
      payload: { operation: "annotations", view, params },
    },
    { signal },
  );
}

async function marketCommand<T extends JsonRecord>(
  principal: AppPrincipal,
  command: JsonRecord,
  signal?: AbortSignal,
) {
  return requestDjangoMarketService<{ ok: boolean; result: T }>(
    principal,
    {
      path: MARKET_COMMANDS_PATH,
      service: "writer",
      payload: {
        contractVersion: "market-command-v1",
        domain: "annotations",
        command,
      },
    },
    { signal },
  );
}

async function generatedPromptCommand(
  principal: AppPrincipal,
  command: JsonRecord,
  mode: "generate" | "evolve",
  signal?: AbortSignal,
) {
  const category = text(command.category);
  const segments = Array.isArray(command.segments)
    ? command.segments.filter((item): item is string => typeof item === "string")
    : [];
  if (!category || segments.length < 1) {
    throw new PublicApiError(400, "invalid_request", "生成 Prompt 缺少类目或细分品类枚举");
  }
  let parentBody = "";
  const parentId = text(command.parentId);
  if (mode === "evolve" && parentId) {
    const workspace = await marketQuery<JsonRecord>(
      principal,
      "workspace_fast",
      { ...annotationParams(new URLSearchParams()), includeCatalog: false },
      signal,
    );
    const prompts = Array.isArray(workspace.data.prompts) ? workspace.data.prompts : [];
    const parent = prompts.find(
      (item) => item && typeof item === "object" && !Array.isArray(item)
        && text((item as JsonRecord).id) === parentId,
    ) as JsonRecord | undefined;
    parentBody = text(parent?.promptBody);
  }
  const instruction = mode === "evolve"
    ? `你是视觉分类 Prompt 工程师。请仅根据通用品类规则改进下面的 Prompt，保持可审计、可复用，只输出完整新 Prompt 正文，不要代码围栏，也不要写价格规则、输出格式、JSON 或占位符，这些由系统统一追加。不得请求、推断或复述冻结 holdout 的金标、预测或错误信息。\n三级类目：${category}\n固定枚举：${segments.join("、")}\n旧 Prompt：\n${parentBody}`
    : `你是电商视觉分类 Prompt 工程师。为三级类目“${category}”编写完整 Prompt。固定枚举：${segments.join("、")}。要求：以京东主图中的商品本体为准，商品名只作辅助；按先后顺序编号，每条写成“编号. 品类：判据”，每个枚举都要有判据，先符合的优先。不要写价格规则、输出格式、JSON 或占位符，这些由系统统一追加。只输出 Prompt 正文。`;
  const promptBody = await runPromptTextCompletion(
    text(command.textModelId),
    instruction,
    principal,
  );
  const saved = await marketCommand<JsonRecord>(
    principal,
    {
      action: "record_generated_prompt",
      category,
      segments,
      promptBody,
      parentId,
      source: mode === "evolve" ? "evolved" : "ai_generated",
      changeNote: text(command.changeNote)
        || (mode === "evolve" ? "AI 生成候选版本" : "AI 生成初始版本"),
    },
    signal,
  );
  return mode === "evolve"
    ? { ...saved, data: { ok: true, result: { prompt: saved.data.result, validation: null } } }
    : saved;
}

type ValidationClaim = { done?: boolean; waiting?: boolean; run: JsonRecord; task?: {
  resultId: string; token: string; modelId: string; promptBody: string; segments: string[]; skuCode: string; productName: string; brand: string;
  imageUrl: string; imageContentSha256: string; imageCache: Parameters<typeof runVisionAnnotation>[0]["imageCache"];
} };

/** Claim one frozen sample, ask the model, and report it. Prices are ignored: only the subcategory is measured. */
async function runNextValidation(principal: AppPrincipal, runId: string, signal?: AbortSignal) {
  const claim = (await marketCommand<ValidationClaim & JsonRecord>(principal, { action: "claim_validation", runId }, signal)).data.result;
  const { task } = claim;
  if (!task) return claim;
  const report: JsonRecord = { action: "complete_validation", runId, resultId: task.resultId, token: task.token };
  let waiting = false;
  try {
    const prediction = await runVisionAnnotation({ ...task, principal });
    Object.assign(report, { segment: prediction.segment, confidenceBps: prediction.confidenceBps, reason: prediction.reason });
  } catch (error) {
    const failure = annotationFailure(error);
    waiting = failure.failureKind === "rate_limit";
    Object.assign(report, { error: failure.failureMessage || "识别失败", rateLimited: waiting });
  }
  const completed = (await marketCommand<JsonRecord>(principal, report)).data.result;
  return { ...completed, waiting };
}

/** One recognition with an unsaved prompt, to compare before activating it. Calls the model, stores nothing. */
async function trialPrompt(principal: AppPrincipal, command: JsonRecord) {
  const segments = Array.isArray(command.segments) ? command.segments.filter((item): item is string => typeof item === "string" && Boolean(item.trim())) : [];
  const imageUrl = text(command.imageUrl);
  if (!text(command.modelId) || !text(command.promptBody) || !segments.length || !/^https:\/\/img\d+\.360buyimg\.com\//i.test(imageUrl)) {
    throw new PublicApiError(400, "invalid_request", "试跑缺少模型、Prompt、细分品类或京东主图地址");
  }
  const result = await runVisionAnnotation({
    principal, modelId: text(command.modelId), promptBody: text(command.promptBody), segments, imageUrl,
    skuCode: text(command.skuCode), productName: text(command.productName), brand: text(command.brand),
  });
  return { ok: true, result: { segment: result.segment, priceType: result.priceType, imagePriceCents: result.imagePriceCents,
    confidenceBps: result.confidenceBps, reason: result.reason } };
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal();
    requireUnrestrictedDataScope(principal, "市场 SKU AI 标注");
    const params = new URL(request.url).searchParams;
    const view = params.get("view") ?? "workspace";
    if (view === "control_operation") {
      const operator = await requireAppPrincipal(["operator", "admin"]);
      requireUnrestrictedDataScope(operator, "市场 SKU AI 标注", "修改");
      if (Array.from(params.keys()).some((key) => !["view", "jobId", "state", "expectedControlVersion", "operationId"].includes(key))
          || Array.from(params.keys()).some((key) => params.getAll(key).length !== 1)) {
        throw new PublicApiError(400, "invalid_request", "控制回执查询字段无效");
      }
      let command;
      try { command = annotationControlCommand({ action: "set_cloud_run_state", jobId: params.get("jobId"), state: params.get("state"), expectedControlVersion: params.get("expectedControlVersion"), operationId: params.get("operationId") }); }
      catch { throw new PublicApiError(400, "invalid_request", "控制回执查询身份或版本无效"); }
      const result = await requestAnnotationControl<JsonRecord>(operator, command, true, { signal: request.signal });
      return Response.json(result.data, { headers: { "cache-control": "no-store", "x-market-data-revision": result.revision } });
    }
    if (!["workspace", "workspace_fast", "progress", "progress_light", "candidate_counts", "review", "review_selection_counts", "catalog"].includes(view)) {
      throw new PublicApiError(400, "invalid_request", "不支持的市场标注视图");
    }
    const result = await marketQuery<JsonRecord>(
      principal,
      view,
      view === "progress_light" ? { jobId: params.get("jobId")?.trim() ?? "" } : annotationParams(params),
      request.signal,
    );
    let payload = result.data;
    if (view === "workspace" || view === "workspace_fast") {
      const [models, textModels] = await Promise.all([
        listAnnotationModels(principal),
        listPromptTextModels(principal),
      ]);
      payload = { ...payload, models, textModels, principal };
    }
    return Response.json(payload, {
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    if (error instanceof DjangoMarketServiceResponseError && error.status === 503 && error.upstreamCode === "maintenance_wait") {
      return Response.json({ code: "maintenance_wait", error: "系统正在维护或排空，请等待服务恢复。" }, { status: 503, headers: { "cache-control": "no-store" } });
    }
    return safeApiErrorResponse(error, "读取 SKU AI 标注工作台失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const preliminary = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(preliminary, "市场 SKU AI 标注", "修改");
    const command = await readBoundedJsonObject(request, MARKET_ANNOTATION_BODY_BYTES_MAX);
    const action = text(command.action);
    const principal = ADMIN_ACTIONS.has(action)
      ? await requireAppPrincipal(["admin"])
      : preliminary;
    requireUnrestrictedDataScope(principal, "市场 SKU AI 标注", "修改");
    if (action === "set_cloud_run_state") {
      let control;
      try { control = annotationControlCommand(command); }
      catch { throw new PublicApiError(400, "invalid_request", "控制请求身份或版本无效"); }
      const result = await requestAnnotationControl<JsonRecord>(principal, control, false, { signal: request.signal });
      return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store", "x-market-data-revision": result.revision } });
    }
    if (action === "trial_prompt") return Response.json(await trialPrompt(principal, command), { headers: { "cache-control": "no-store" } });
    if (action === "claim_validation" || action === "complete_validation") {
      throw new PublicApiError(400, "invalid_request", "验证只能通过 run_validation_next 运行");
    }
    if (action === "run_validation_next") {
      return Response.json({ ok: true, result: await runNextValidation(principal, text(command.runId), request.signal) }, { headers: { "cache-control": "no-store" } });
    }
    const result = action === "run_next" || action === "run_batch"
      ? await runClaimedDjangoMarketVisionTask({
          principal,
          jobId: text(command.jobId),
          signal: request.signal,
        })
      : action === "generate_prompt"
        ? await generatedPromptCommand(principal, command, "generate", request.signal)
        : action === "evolve_prompt"
          ? await generatedPromptCommand(principal, command, "evolve", request.signal)
          : await marketCommand<JsonRecord>(principal, command, request.signal);
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
        ...(result.replayed ? { "x-teruisi-write-replay": "1" } : {}),
      },
    });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    return safeApiErrorResponse(error, "SKU AI 标注操作失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
