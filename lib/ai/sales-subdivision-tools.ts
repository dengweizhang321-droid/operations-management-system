import {
  requestSalesCategorySubdivisions,
  requestSalesProductSubdivisions,
} from "@/lib/django/sales-gateway";
import { PublicApiError } from "@/lib/http/api-error";
import {
  RegistryToolError,
  validateToolArguments,
  type AiToolExecutionContext,
  type JsonSchema,
} from "./tool-registry-contract";

export const SALES_SUBDIVISION_ANALYSIS_TOOL_NAME = "get_sales_subdivision_analysis";
export const PRODUCT_SUBDIVISION_MAPPING_TOOL_NAME = "get_product_subdivision_mapping";
export const SALES_SUBDIVISION_TIMEOUT_MS = 18_000;
export const SALES_SUBDIVISION_MAX_CHARACTERS = 38_000;

export const salesSubdivisionAnalysisInputSchema = {
  type: "object",
  properties: {
    startDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "开始日期（YYYY-MM-DD，包含当天）。" },
    endDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "结束日期（YYYY-MM-DD，包含当天，最多 366 天）。" },
    majorCategory: {
      type: "string",
      enum: ["直饮机", "净水器", "开水器"],
      description: "大类目筛选；省略时按默认大类目汇总。",
    },
    level: {
      type: "string",
      enum: ["leaf", "parent"],
      default: "leaf",
      description: "汇总层级：leaf=最细三级细分（默认），parent=按二级类目归并（开水器适用）。",
    },
    platforms: { type: "array", maxItems: 20, items: { type: "string", minLength: 1, maxLength: 100 } },
    channels: { type: "array", maxItems: 20, items: { type: "string", minLength: 1, maxLength: 100 } },
    outlets: { type: "array", maxItems: 20, items: { type: "string", minLength: 1, maxLength: 100 }, description: "精确平台与店铺复合键。" },
    productQueries: { type: "array", maxItems: 20, items: { type: "string", minLength: 1, maxLength: 100 } },
    sortBy: { type: "string", minLength: 1, maxLength: 40, default: "netSalesCents" },
    direction: { type: "string", enum: ["asc", "desc"], default: "desc" },
    page: { type: "integer", minimum: 1, maximum: 10_000, default: 1 },
    pageSize: { type: "integer", minimum: 1, maximum: 50, default: 20 },
  },
  required: ["startDate", "endDate"],
  additionalProperties: false,
} satisfies JsonSchema;

export const productSubdivisionMappingInputSchema = {
  type: "object",
  properties: {
    q: { type: "string", minLength: 1, maxLength: 100, description: "按吉客云规格代码、货品名称或供应链搜索。" },
    majorCategory: { type: "string", enum: ["直饮机", "净水器", "开水器"] },
    subdivision: { type: "string", minLength: 1, maxLength: 80, description: "精确细分名称筛选。" },
    parent: { type: "string", minLength: 1, maxLength: 80, description: "精确二级类目名称筛选。" },
    status: {
      type: "string",
      enum: ["all", "mapped", "unmapped", "manual", "combo", "not_found"],
      default: "all",
    },
    page: { type: "integer", minimum: 1, maximum: 10_000, default: 1 },
    pageSize: { type: "integer", minimum: 1, maximum: 50, default: 20 },
  },
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "销售品类细分查询已取消");
}

function mapSalesError(error: unknown, fallback: string): never {
  if (error instanceof RegistryToolError) throw error;
  if (error instanceof PublicApiError) {
    if (error.status === 403) throw new RegistryToolError("forbidden", error.message || "当前账号无权读取销售细分数据");
    if (error.status === 400 || error.status === 422) throw new RegistryToolError("invalid_arguments", error.message || fallback);
    if (error.status === 409) throw new RegistryToolError("version_conflict", error.message || "销售数据版本变化，请重试");
    if (error.status === 413) throw new RegistryToolError("tool_result_too_large", error.message || "返回结果超出大小上限，请缩小分页");
  }
  throw new RegistryToolError("service_unavailable", fallback);
}

export async function getSalesSubdivisionAnalysisForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  try {
    validateToolArguments(args, salesSubdivisionAnalysisInputSchema);
    query.set("startDate", String(args.startDate));
    query.set("endDate", String(args.endDate));
    if (typeof args.majorCategory === "string") query.set("majorCategory", args.majorCategory);
    if (typeof args.level === "string") query.set("level", args.level);
    if (typeof args.sortBy === "string") query.set("sortBy", args.sortBy);
    if (typeof args.direction === "string") query.set("direction", args.direction);
    if (typeof args.page === "number") query.set("page", String(args.page));
    if (typeof args.pageSize === "number") query.set("pageSize", String(args.pageSize));
    for (const v of (args.platforms as string[] | undefined) ?? []) query.append("platform", v);
    for (const v of (args.channels as string[] | undefined) ?? []) query.append("channel", v);
    for (const v of (args.outlets as string[] | undefined) ?? []) query.append("outlet", v);
    for (const v of (args.productQueries as string[] | undefined) ?? []) query.append("productQuery", v);
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    throw new RegistryToolError("invalid_arguments", "销售品类细分查询参数无效");
  }

  try {
    const payload = await requestSalesCategorySubdivisions(context.principal, query, { signal: context.signal });
    requireNotCancelled(context.signal);
    if (JSON.stringify(payload).length > SALES_SUBDIVISION_MAX_CHARACTERS) {
      throw new RegistryToolError("tool_result_too_large", "销售品类细分结果超出预算，请缩小 pageSize 或指定 majorCategory");
    }
    return payload;
  } catch (error) {
    requireNotCancelled(context.signal);
    mapSalesError(error, "销售品类细分查询失败");
  }
}

export async function getProductSubdivisionMappingForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  try {
    validateToolArguments(args, productSubdivisionMappingInputSchema);
    if (typeof args.q === "string") query.set("q", args.q);
    if (typeof args.majorCategory === "string") query.set("majorCategory", args.majorCategory);
    if (typeof args.subdivision === "string") query.set("subdivision", args.subdivision);
    if (typeof args.parent === "string") query.set("parent", args.parent);
    if (typeof args.status === "string") query.set("status", args.status);
    if (typeof args.page === "number") query.set("page", String(args.page));
    if (typeof args.pageSize === "number") query.set("pageSize", String(args.pageSize));
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    throw new RegistryToolError("invalid_arguments", "货品细分映射查询参数无效");
  }

  try {
    const payload = await requestSalesProductSubdivisions(context.principal, query, { signal: context.signal });
    requireNotCancelled(context.signal);
    if (JSON.stringify(payload).length > SALES_SUBDIVISION_MAX_CHARACTERS) {
      throw new RegistryToolError("tool_result_too_large", "货品细分映射结果超出预算，请缩小 pageSize 或增加筛选条件");
    }
    return payload;
  } catch (error) {
    requireNotCancelled(context.signal);
    mapSalesError(error, "货品细分映射查询失败");
  }
}
