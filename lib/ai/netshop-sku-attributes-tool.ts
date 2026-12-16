import { AuthorizationError } from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  DjangoNetshopServiceResponseError,
  NETSHOP_SKU_ATTRIBUTES_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import { netshopPlatformsForPrincipal, requireSupportedInsightScope } from "@/lib/netshop/access";
import {
  RegistryToolError,
  validateToolArguments,
  type AiToolExecutionContext,
  type JsonSchema,
} from "./tool-registry-contract";

export const NETSHOP_SKU_ATTRIBUTES_TOOL_NAME = "get_netshop_sku_attributes";
export const NETSHOP_SKU_ATTRIBUTES_TIMEOUT_MS = 12_000;
export const NETSHOP_SKU_ATTRIBUTES_MAX_CHARACTERS = 36_000;

export const netshopSkuAttributesInputSchema = {
  type: "object",
  properties: {
    skuIds: {
      type: "array",
      minItems: 1,
      maxItems: 30,
      uniqueItems: true,
      items: { type: "string", pattern: "^[A-Za-z0-9_-]{1,64}$" },
      description: "网店 SKU ID 列表（1-30 个），精确匹配最新商品主数据快照。",
    },
    spuIds: {
      type: "array",
      minItems: 1,
      maxItems: 10,
      uniqueItems: true,
      items: { type: "string", pattern: "^[A-Za-z0-9_-]{1,64}$" },
      description: "网店 SPU ID 列表（1-10 个），返回该 SPU 下的全部 SKU 属性与 ERP 映射。",
    },
    q: {
      type: "string",
      minLength: 1,
      maxLength: 100,
      description: "按商品名称、SKU/SPU ID 或商家编码模糊检索关键词；至少提供 skuIds、spuIds 或 q 之一。",
    },
    platform: {
      type: "string",
      enum: ["京东", "天猫"],
      description: "可选平台筛选；省略时返回当前账号有权查看的全部平台。",
    },
    shopName: {
      type: "string",
      minLength: 1,
      maxLength: 100,
      description: "可选精确店铺名。",
    },
    limit: {
      type: "integer",
      minimum: 1,
      maximum: 30,
      default: 20,
      description: "最多返回条数，1-30，默认 20。",
    },
  },
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "网店商品原始属性查询已取消");
}

export async function getNetshopSkuAttributesForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  try {
    validateToolArguments(args, netshopSkuAttributesInputSchema);
    const skuIds = Array.isArray(args.skuIds) ? (args.skuIds as string[]) : [];
    const spuIds = Array.isArray(args.spuIds) ? (args.spuIds as string[]) : [];
    const q = typeof args.q === "string" ? args.q.trim() : "";
    if (!skuIds.length && !spuIds.length && !q) {
      throw new RegistryToolError("invalid_arguments", "请至少提供 skuIds、spuIds 或 q 中的一项");
    }
    requireSupportedInsightScope(context.principal);
    const requestedPlatforms = typeof args.platform === "string" ? [args.platform] : ["京东", "天猫"];
    netshopPlatformsForPrincipal(context.principal, requestedPlatforms);
    for (const id of skuIds) query.append("skuId", id);
    for (const id of spuIds) query.append("spuId", id);
    if (q) query.set("q", q);
    if (typeof args.platform === "string") query.set("platform", args.platform);
    if (typeof args.shopName === "string") query.set("shopName", args.shopName.trim());
    if (typeof args.limit === "number") query.set("limit", String(args.limit));
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) {
      throw new RegistryToolError("forbidden", "当前账号无权读取该平台网店商品属性");
    }
    throw new RegistryToolError("invalid_arguments", "网店商品原始属性查询参数无效");
  }

  let result;
  try {
    result = await createDjangoNetshopService().request<Record<string, unknown>>(
      context.principal,
      { method: "GET", path: NETSHOP_SKU_ATTRIBUTES_PATH, query, service: "reader" },
      { signal: context.signal },
    );
  } catch (error) {
    requireNotCancelled(context.signal);
    if (error instanceof PublicApiError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "取数期间账号或权限已变化");
      if (error.status === 400 || error.status === 422) {
        throw new RegistryToolError("invalid_arguments", error.message || "网店商品原始属性查询参数无效");
      }
      if (error instanceof DjangoNetshopServiceResponseError && error.upstreamCode === "service_unavailable") {
        throw new RegistryToolError("version_conflict", "网店或ERP数据版本正在变化，请重新读取");
      }
    }
    throw new RegistryToolError("service_unavailable", "网店商品原始属性查询失败，请稍后重试");
  }
  requireNotCancelled(context.signal);
  const payload = result.data as Record<string, unknown>;
  if (JSON.stringify(payload).length > NETSHOP_SKU_ATTRIBUTES_MAX_CHARACTERS) {
    throw new RegistryToolError("tool_result_too_large", "网店商品原始属性结果超过预算，请减少 limit 或缩小查询范围");
  }
  return payload;
}
