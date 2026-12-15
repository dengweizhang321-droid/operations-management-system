import { AuthorizationError, requireUnrestrictedDataScope } from "@/lib/auth/authorization";
import { createDjangoErpReferenceConsumerReader, type ErpReferenceConsumerReader } from "@/lib/django/erp-reference-consumer-reader";
import {
  RegistryToolError,
  validateToolArguments,
  type AiToolExecutionContext,
  type JsonSchema,
} from "./tool-registry-contract";

export const ERP_PRODUCT_MASTER_TOOL_NAME = "lookup_erp_product_master";

export const erpProductMasterInputSchema = {
  type: "object",
  properties: {
    mode: {
      type: "string",
      enum: ["product_search", "combo_search", "product_codes"],
      description: "product_search=按货品编码/名称/规格/条码/品牌/品类/供应商搜索ERP货品主数据；combo_search=按组合装编码或子件编码/名称查BOM展开；product_codes=按精确ERP货品编码批量查详情。",
    },
    query: { type: "string", minLength: 1, maxLength: 80, description: "mode 为 product_search 或 combo_search 时必填。" },
    codes: {
      type: "array",
      minItems: 1,
      maxItems: 50,
      uniqueItems: true,
      items: { type: "string", minLength: 1, maxLength: 120 },
      description: "mode 为 product_codes 时必填，精确 ERP 货品编码列表（最多 50 个）。",
    },
    offset: { type: "integer", minimum: 0, maximum: 100_000, default: 0 },
    limit: { type: "integer", minimum: 1, maximum: 50, default: 20 },
  },
  required: ["mode"],
  additionalProperties: false,
} satisfies JsonSchema;

export async function lookupErpProductMasterForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
  reader: ErpReferenceConsumerReader = createDjangoErpReferenceConsumerReader(),
): Promise<Record<string, unknown>> {
  try {
    validateToolArguments(args, erpProductMasterInputSchema);
    requireUnrestrictedDataScope(context.principal, "ERP 货品主数据与组合装");
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) throw new RegistryToolError("forbidden", error.message);
    throw new RegistryToolError("invalid_arguments", "ERP 主数据查询参数无效");
  }

  const mode = args.mode as "product_search" | "combo_search" | "product_codes";
  if (mode === "product_codes") {
    const rawCodes = Array.isArray(args.codes) ? args.codes : [];
    const codes = [...new Set(rawCodes.map((item) => String(item).trim()).filter(Boolean))];
    if (codes.length === 0 || codes.length > 50) {
      throw new RegistryToolError("invalid_arguments", "product_codes 模式必须提供 1 到 50 个非空货品编码");
    }
    const result = await reader.read(
      context.principal,
      { operation: "product_codes", codes },
      { signal: context.signal },
    );
    const found = new Set(result.data.items.map((item) => item.productCode));
    return {
      mode,
      requestedCount: codes.length,
      returned: result.data.items.length,
      missingCodes: codes.filter((code) => !found.has(code)),
      items: result.data.items,
      erpReferenceRevision: result.revision,
    };
  }

  const query = typeof args.query === "string" ? args.query.trim() : "";
  if (!query) {
    throw new RegistryToolError("invalid_arguments", `${mode} 模式必须提供非空 query`);
  }
  const offset = typeof args.offset === "number" ? args.offset : 0;
  const limit = typeof args.limit === "number" ? args.limit : 20;
  const result = await reader.read(
    context.principal,
    { operation: mode, query, offset, limit },
    { signal: context.signal },
  );
  return {
    mode,
    query,
    offset,
    limit,
    totalMatched: result.data.total,
    returned: result.data.items.length,
    truncated: result.data.truncated,
    items: result.data.items,
    erpReferenceRevision: result.revision,
  };
}
