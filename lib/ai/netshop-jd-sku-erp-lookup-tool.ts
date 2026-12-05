import { AuthorizationError } from "@/lib/auth/authorization";
import { createDjangoNetshopService, DjangoNetshopServiceResponseError, NETSHOP_JD_SKU_ERP_LOOKUP_PATH } from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import { netshopPlatformsForPrincipal } from "@/lib/netshop/access";
import { RegistryToolError, validateToolArguments, type AiToolExecutionContext, type JsonSchema } from "./tool-registry-contract";

export const NETSHOP_JD_SKU_ERP_LOOKUP_TOOL_NAME = "lookup_erp_goods_by_jd_sku";
export const NETSHOP_JD_SKU_ERP_LOOKUP_AI_TIMEOUT_MS = 12_000;
export const NETSHOP_JD_SKU_ERP_LOOKUP_AI_MAX_CHARACTERS = 20_000;
const MAX_SKU_IDS = 20;

export const netshopJdSkuErpLookupInputSchema = {
  type: "object",
  properties: {
    skuIds: {
      // uniqueItems is not implemented by this project's JSON Schema subset
      // (validateSchemaNode has no such check); duplicates are rejected
      // explicitly below instead of relying on a schema keyword that would
      // silently pass them through.
      type: "array", minItems: 1, maxItems: MAX_SKU_IDS,
      items: { type: "string", pattern: "^\\d{1,20}$" },
      description: "京东SKU ID，1-20个，每个仅限数字、长度1-20位，不能重复。",
    },
    shopName: { type: "string", minLength: 1, maxLength: 100, description: "可选，精确京东店铺名；省略时查当前账号可见的全部京东店铺，同一SKU在多店均有主数据时逐店返回。" },
  },
  required: ["skuIds"],
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "京东SKU对应ERP货品查询已取消");
}

/**
 * Exact-match-only lookup: JD product-master "SKU商家编码" (trimmed) against
 * ERP goods (ErpProductMaster.product_code) then ERP combo parents
 * (ErpComboItem.parent_code). Never infers or fabricates a code; an unmatched
 * or missing merchant code is reported as such, not guessed. Combo matches
 * list every child with its code, name and quantity.
 */
export async function lookupErpGoodsByJdSkuForAi(args: Record<string, unknown>, context: AiToolExecutionContext): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  try {
    validateToolArguments(args, netshopJdSkuErpLookupInputSchema);
    const skuIds = args.skuIds as string[];
    if (new Set(skuIds).size !== skuIds.length) throw new RegistryToolError("invalid_arguments", "skuIds 不能重复");
    netshopPlatformsForPrincipal(context.principal, ["京东"]);
    for (const skuId of skuIds) query.append("skuId", skuId);
    if (typeof args.shopName === "string") query.set("shopName", args.shopName);
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) throw new RegistryToolError("forbidden", "当前账号无权读取京东网店数据");
    throw new RegistryToolError("invalid_arguments", "京东SKU对应ERP货品查询参数无效");
  }

  let result;
  try {
    result = await createDjangoNetshopService().request<{ results: unknown[] }>(context.principal,
      { method: "GET", path: NETSHOP_JD_SKU_ERP_LOOKUP_PATH, query, service: "reader" },
      { signal: context.signal });
  } catch (error) {
    requireNotCancelled(context.signal);
    if (error instanceof PublicApiError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "取数期间账号或权限已变化");
      if (error.status === 400 || error.status === 422) throw new RegistryToolError("invalid_arguments", "skuIds 或 shopName 未通过所属reader校验");
      if (error instanceof DjangoNetshopServiceResponseError && error.upstreamCode === "service_unavailable") throw new RegistryToolError("version_conflict", "网店或ERP数据版本正在变化，请重新读取");
    }
    throw new RegistryToolError("service_unavailable", "京东SKU对应ERP货品查询失败，请重新读取");
  }
  requireNotCancelled(context.signal);
  const payload = result.data as Record<string, unknown>;
  const text = JSON.stringify(payload);
  if (text.length > NETSHOP_JD_SKU_ERP_LOOKUP_AI_MAX_CHARACTERS) {
    throw new RegistryToolError("tool_result_too_large", "京东SKU对应ERP货品查询结果超过预算，请减少skuIds数量");
  }
  return payload;
}
