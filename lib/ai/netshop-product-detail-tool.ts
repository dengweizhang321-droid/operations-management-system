import {
  decodeProductDetail,
  ProductResponseError,
  productSections,
  productSources,
  validateProductQuery,
  type ProductDetailResponse,
} from "@/app/netshop/products/contract";
import { AuthorizationError } from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  DjangoNetshopServiceResponseError,
  NETSHOP_PRODUCT_INSIGHTS_DETAIL_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import {
  netshopOutletsForPrincipal,
  netshopPlatformsForPrincipal,
  requireSupportedInsightScope,
} from "@/lib/netshop/access";
import { periodKinds } from "@/lib/netshop/insights-contract";
import { NetshopQueryError, netshopOutletKey } from "@/lib/netshop/query-contract";
import { aiEnvelopeLength } from "./netshop-ai-compaction";
import {
  RegistryToolError,
  validateToolArguments,
  type AiToolExecutionContext,
  type JsonSchema,
} from "./tool-registry-contract";

export const NETSHOP_PRODUCT_DETAIL_TOOL_NAME = "get_netshop_product_detail";
export const NETSHOP_PRODUCT_DETAIL_AI_TIMEOUT_MS = 30_000;
export const NETSHOP_PRODUCT_DETAIL_AI_MAX_CHARACTERS = 40_000;

export const netshopProductDetailInputSchema = {
  type: "object",
  properties: {
    platform: { type: "string", enum: ["京东", "天猫"], description: "精确平台。" },
    shopName: { type: "string", minLength: 1, maxLength: 100, description: "精确店铺名称。" },
    dimension: { type: "string", enum: ["sku", "spu"], default: "spu", description: "京东支持 sku/spu，天猫仅支持 spu。" },
    productId: { type: "string", minLength: 1, maxLength: 200, description: "精确商品 ID（SKU ID 或 SPU ID），先从商品列表或目录获取，不可猜测。" },
    startDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
    endDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
    periodKind: { type: "string", enum: [...periodKinds], default: "custom" },
    section: {
      type: "string",
      enum: [...productSections],
      default: "overview",
      description: "详情分区：overview(综合概览)、catalog(主数据档案)、promotion(联动推广)、erp(联动ERP毛利退货)、sku(SPU下历史SKU贡献)、daily(按日明细)、trends(趋势)。",
    },
    source: {
      type: "string",
      enum: [...productSources],
      description: "仅 section 为 daily 或 trends 时允许指定：platform(平台日表现)、promotion(推广)、erp(ERP销售)。",
    },
    page: { type: "integer", minimum: 1, maximum: 10_000, default: 1 },
    pageSize: { type: "integer", minimum: 1, maximum: 20, default: 10 },
    snapshotToken: { type: "string", pattern: "^[a-f0-9]{64}$" },
    sectionToken: { type: "string", pattern: "^[a-f0-9]{64}$" },
  },
  required: ["platform", "shopName", "productId", "startDate", "endDate"],
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "单品详情读取已取消");
}

function projectProductDetail(data: ProductDetailResponse, requestedSection: string): Record<string, unknown> {
  const base = {
    schemaVersion: data.schemaVersion,
    identity: data.identity,
    sectionToken: data.sectionToken,
    tableScope: data.tableScope,
    consistency: data.consistency,
    periods: data.context.periods,
    effectiveScope: data.context.effectiveScope,
    coverageBySource: data.context.coverageBySource,
    sections: {
      performance: data.sections.performance,
      catalog: data.sections.catalog,
      promotion: data.sections.promotion,
      erp: data.sections.erp,
      visitorValue: data.sections.visitorValue,
      visitorValueComparisons: data.sections.visitorValueComparisons,
      ...(requestedSection === "daily" && data.sections.daily ? { daily: data.sections.daily } : {}),
      ...(requestedSection === "trends" && data.sections.trends ? { trends: data.sections.trends } : {}),
      ...(requestedSection === "sku" ? { skuContribution: data.sections.skuContribution } : {}),
      ...(requestedSection === "overview" ? { extras: data.sections.extras, skuContributionStatus: { status: data.sections.skuContribution.status, reasonCode: data.sections.skuContribution.reasonCode, total: data.sections.skuContribution.pagination.total } } : {}),
      metadata: {
        summaryScope: data.sections.metadata.summaryScope,
        categoryBasis: data.sections.metadata.categoryBasis,
        priceBasis: data.sections.metadata.priceBasis,
        limitations: data.sections.metadata.limitations,
      },
    },
  };
  if (aiEnvelopeLength(NETSHOP_PRODUCT_DETAIL_TOOL_NAME, base) <= NETSHOP_PRODUCT_DETAIL_AI_MAX_CHARACTERS) {
    return base;
  }
  const focusedSections: Record<string, unknown> = {
    performance: data.sections.performance,
    metadata: { limitations: data.sections.metadata.limitations },
  };
  const omitted: string[] = [];
  if (requestedSection === "catalog") focusedSections.catalog = data.sections.catalog;
  else omitted.push("sections.catalog");
  if (requestedSection === "promotion") focusedSections.promotion = data.sections.promotion;
  else omitted.push("sections.promotion");
  if (requestedSection === "erp") focusedSections.erp = data.sections.erp;
  else omitted.push("sections.erp");
  if (requestedSection === "daily" && data.sections.daily) focusedSections.daily = data.sections.daily;
  if (requestedSection === "trends" && data.sections.trends) focusedSections.trends = data.sections.trends;
  if (requestedSection === "sku") focusedSections.skuContribution = data.sections.skuContribution;
  if (requestedSection === "overview") {
    focusedSections.catalog = data.sections.catalog;
    focusedSections.promotion = data.sections.promotion;
    focusedSections.erp = data.sections.erp;
    omitted.length = 0;
    omitted.push("sections.extras", "sections.skuContribution");
  }
  const compact = {
    ...base,
    sections: focusedSections,
    aiCompaction: { applied: true, omitted, note: "已按请求分区精简其他未请求分区，如需其他分区请切换 section 参数重读。" },
  };
  if (aiEnvelopeLength(NETSHOP_PRODUCT_DETAIL_TOOL_NAME, compact) <= NETSHOP_PRODUCT_DETAIL_AI_MAX_CHARACTERS) {
    return compact;
  }
  throw new RegistryToolError("tool_result_too_large", "单品详情超过 40000 字符上限，请缩小日期范围、减小 pageSize 或改用更聚焦的 section。");
}

export async function getNetshopProductDetailForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  let requestedSection = "overview";
  try {
    validateToolArguments(args, netshopProductDetailInputSchema);
    requireSupportedInsightScope(context.principal);
    const platform = String(args.platform);
    const shopName = String(args.shopName).trim();
    const dimension = String(args.dimension ?? "spu");
    const productId = String(args.productId).trim();
    requestedSection = String(args.section ?? "overview");
    query.append("platform", platform);
    query.append("outlet", netshopOutletKey(platform, shopName));
    query.set("dimension", dimension);
    query.set("startDate", String(args.startDate));
    query.set("endDate", String(args.endDate));
    query.set("periodKind", String(args.periodKind ?? "custom"));
    query.set("section", requestedSection);
    if (args.source !== undefined) query.set("source", String(args.source));
    query.set("page", String(args.page ?? 1));
    query.set("pageSize", String(args.pageSize ?? 10));
    query.set("productIdentity", JSON.stringify([platform, shopName, dimension, productId]));
    for (const key of ["snapshotToken", "sectionToken"] as const) {
      if (args[key] !== undefined) query.set(key, String(args[key]));
    }
    const spec = validateProductQuery(query, true);
    netshopPlatformsForPrincipal(context.principal, spec.shared.platforms);
    netshopOutletsForPrincipal(context.principal, spec.shared.shops, spec.shared.platforms);
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) throw new RegistryToolError("forbidden", "当前账号范围无权读取该单品详情");
    if (error instanceof NetshopQueryError) throw new RegistryToolError("invalid_arguments", error.message);
    throw new RegistryToolError("invalid_arguments", "单品详情参数无效");
  }

  let result;
  try {
    result = await createDjangoNetshopService().request<unknown>(
      context.principal,
      { method: "GET", path: NETSHOP_PRODUCT_INSIGHTS_DETAIL_PATH, query, service: "reader" },
      { signal: context.signal, insightsTimeoutMs: NETSHOP_PRODUCT_DETAIL_AI_TIMEOUT_MS },
    );
  } catch (error) {
    requireNotCancelled(context.signal);
    if (error instanceof PublicApiError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "取数期间账号或权限已变化");
      if (error.status === 404) throw new RegistryToolError("not_found", "当前范围未找到该商品身份");
      if (error.status === 409) throw new RegistryToolError("version_conflict", "单品范围或来源版本已变化，请重新读取");
      if (error.status === 413 || (error instanceof DjangoNetshopServiceResponseError && error.upstreamCode === "quality_incomplete")) {
        throw new RegistryToolError("tool_result_too_large", "单品详情超过来源预算，请缩小日期或每页行数");
      }
      if (error.status === 400 || error.status === 422) {
        throw new RegistryToolError("invalid_arguments", "单品参数未通过所属 reader 校验");
      }
    }
    throw new RegistryToolError("service_unavailable", "单品详情读取失败，请稍后重试");
  }
  requireNotCancelled(context.signal);
  let data: ProductDetailResponse;
  try {
    data = decodeProductDetail(result.data, query, result.revision);
  } catch (error) {
    if (error instanceof ProductResponseError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "单品基期读取权限失效，请重新读取");
      throw new RegistryToolError("version_conflict", "单品来源版本变化，请完整重读");
    }
    throw new RegistryToolError("invalid_tool_result", "单品详情回执或来源版本校验失败");
  }
  requireNotCancelled(context.signal);
  return projectProductDetail(data, requestedSection);
}
