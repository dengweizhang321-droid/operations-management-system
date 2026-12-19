import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import {
  MARKET_COMMANDS_PATH,
  MARKET_QUERIES_PATH,
  requestDjangoMarketService,
} from "@/lib/django/market-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";
import type { MarketImageFillMapping, MarketImageRepairMapping } from "@/lib/market/image-repair";

const MARKET_IMAGE_REPAIR_BODY_BYTES_MAX = 512 * 1024;

function integerParam(value: string | null, fallback: number) {
  if (value === null || value === "") return fallback;
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed)) {
    throw new PublicApiError(400, "invalid_request", "分页参数必须是整数");
  }
  return parsed;
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "市场商品图片修复");
    const params = new URL(request.url).searchParams;
    const mode = params.get("mode");
    if (mode !== null && mode !== "fill") {
      throw new PublicApiError(400, "invalid_request", "图片修复清单模式无效");
    }
    const result = await requestDjangoMarketService<Record<string, unknown>>(
      principal,
      {
        path: MARKET_QUERIES_PATH,
        service: "reader",
        payload: {
          operation: mode === "fill" ? "image_fill_candidates" : "image_repair_candidates",
          params: {
            page: integerParam(params.get("page"), 1),
            pageSize: integerParam(params.get("pageSize"), 100),
          },
        },
      },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    return safeApiErrorResponse(error, "读取缺图商品失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "市场商品图片修复", "修改");
    const body = await readBoundedJsonObject(
      request,
      MARKET_IMAGE_REPAIR_BODY_BYTES_MAX,
    ) as {
      repairs?: MarketImageRepairMapping[];
      fills?: MarketImageFillMapping[];
      rankingImages?: { batchId?: unknown; images?: unknown };
      syncSnapshotImages?: { months?: unknown; dryRun?: unknown; limit?: unknown };
    };
    if (body.fills !== undefined && body.repairs !== undefined) {
      throw new PublicApiError(400, "invalid_request", "repairs 与 fills 不能同时提交");
    }
    if (body.syncSnapshotImages !== undefined && (body.fills !== undefined || body.repairs !== undefined)) {
      throw new PublicApiError(400, "invalid_request", "syncSnapshotImages 不能与 repairs、fills 同时提交");
    }
    const daily = body.rankingImages;
    if (daily !== undefined && (daily === null || typeof daily !== "object" || Array.isArray(daily)
      || body.fills !== undefined || body.repairs !== undefined || body.syncSnapshotImages !== undefined)) {
      throw new PublicApiError(400, "invalid_request", "rankingImages 必须单独提交");
    }
    const sync = body.syncSnapshotImages;
    if (sync !== undefined && (sync === null || typeof sync !== "object" || Array.isArray(sync))) {
      throw new PublicApiError(400, "invalid_request", "syncSnapshotImages 必须是对象");
    }
    const command = daily !== undefined
      ? { action: "apply_ranking_images", batchId: daily.batchId, images: daily.images }
      : sync !== undefined
      ? {
          action: "sync_snapshot_images_from_ranking",
          months: sync.months,
          dryRun: sync.dryRun,
          limit: sync.limit,
        }
      : body.fills !== undefined
        ? { action: "fill_missing_images", fills: body.fills }
        : { action: "apply_image_repairs", repairs: body.repairs ?? [] };
    const result = await requestDjangoMarketService<{
      ok: boolean;
      result: Record<string, unknown>;
    }>(
      principal,
      {
        path: MARKET_COMMANDS_PATH,
        service: "writer",
        payload: {
          contractVersion: "market-command-v1",
          domain: "images",
          command,
        },
      },
      { signal: request.signal },
    );
    return Response.json(
      { ok: true, result: result.data.result },
      {
        headers: {
          "cache-control": "no-store",
          "x-market-data-revision": result.revision,
        },
      },
    );
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    return safeApiErrorResponse(error, "修复商品图片失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
