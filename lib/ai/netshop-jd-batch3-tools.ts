import { AuthorizationError } from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  DjangoNetshopServiceResponseError,
  NETSHOP_CS_MANAGER_PATH,
  NETSHOP_HOT_KEYWORDS_PATH,
  NETSHOP_KEYWORD_RANKS_PATH,
} from "@/lib/django/netshop-service";
import { PublicApiError } from "@/lib/http/api-error";
import { netshopPlatformsForPrincipal, requireSupportedInsightScope } from "@/lib/netshop/access";
import { RegistryToolError, validateToolArguments, type AiToolExecutionContext, type JsonSchema } from "./tool-registry-contract";

/**
 * Bounded read-only AI tools over the third-batch JD readers
 * (backend/netshop/cs_manager.py, hot_keywords.py, keyword_ranks.py).
 * Same access rule as the web routes in lib/netshop/jd-batch3-read.ts:
 * JD platform scope, no channel/warehouse restriction. Each tool sends one
 * signed GET to the netshop reader and only trims list lengths it declares.
 */
export const JD_CS_MANAGER_TOOL_NAME = "get_jd_cs_manager";
export const JD_HOT_KEYWORDS_TOOL_NAME = "get_jd_hot_keywords";
export const JD_SKU_KEYWORD_RANKS_TOOL_NAME = "get_jd_sku_keyword_ranks";
export const JD_BATCH3_AI_TIMEOUT_MS = 15_000;
export const JD_BATCH3_AI_MAX_CHARACTERS = 40_000;

const isoDay = { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" } as const;
const shopName = { type: "string", minLength: 1, maxLength: 100 } as const;

export const jdCsManagerInputSchema = {
  type: "object",
  properties: {
    shop: { ...shopName, description: "可选，精确京东店铺名；省略时汇总全部已采集客服管家的京东店铺。可用店铺见返回的 stores。" },
    startDate: { ...isoDay, description: "统计起日 YYYY-MM-DD；省略时为 endDate 往前共 7 天。期间最多 92 天。" },
    endDate: { ...isoDay, description: "统计止日 YYYY-MM-DD；省略时为昨天。" },
    orderType: { type: "string", enum: ["promoted", "recommended"], default: "promoted", description: "订单明细页类型：promoted 促成订单，recommended 推荐订单。两类口径不同、可能重合，不能相加。" },
    orderPage: { type: "integer", minimum: 1, maximum: 500, default: 1, description: "订单明细页码，默认 1。" },
    orderPageSize: { type: "integer", minimum: 1, maximum: 20, default: 10, description: "订单明细每页条数，1-20，默认 10。" },
    orderKeyword: { type: "string", minLength: 1, maxLength: 80, description: "可选，按订单号、SKU、商品名或客服账号筛选订单明细。" },
    waiterLimit: { type: "integer", minimum: 1, maximum: 50, default: 20, description: "客服账号排行最多返回条数，1-50，默认 20（按促成金额、接待量降序）。" },
  },
  additionalProperties: false,
} satisfies JsonSchema;

export const jdHotKeywordsInputSchema = {
  type: "object",
  properties: {
    category: { type: "string", minLength: 1, maxLength: 64, description: "必填，类目 key、系统类目或类目名（市场排名账号每日任务配置的类目）；无效时报错，可用类目见返回的 categories。" },
    list: { type: "string", enum: ["hot", "soar"], default: "hot", description: "hot 热搜榜，soar 飙升榜，默认 hot。" },
    endDate: { ...isoDay, description: "可选，返回不晚于该日的最新一天；省略时取最新一天。" },
    limit: { type: "integer", minimum: 1, maximum: 100, default: 30, description: "最多返回条数（按榜单排名），1-100，默认 30。" },
  },
  required: ["category"],
  additionalProperties: false,
} satisfies JsonSchema;

export const jdSkuKeywordRanksInputSchema = {
  type: "object",
  properties: {
    shop: { ...shopName, description: "必填，精确京东店铺名。" },
    skuId: { type: "string", pattern: "^[A-Za-z0-9_-]{1,64}$", description: "必填，京东 SKU ID。" },
    endDate: { ...isoDay, description: "可选，取不晚于该日的最新排名日；省略时为昨天。" },
  },
  required: ["shop", "skuId"],
  additionalProperties: false,
} satisfies JsonSchema;

type ToolLabels = { name: string; invalid: string; failed: string; tooLarge: string };

function requireNotCancelled(signal: AbortSignal | undefined, label: string) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", `${label}已取消`);
}

function buildQuery(args: Record<string, unknown>, schema: JsonSchema, keys: readonly string[], labels: ToolLabels, context: AiToolExecutionContext) {
  try {
    validateToolArguments(args, schema);
    requireSupportedInsightScope(context.principal);
    netshopPlatformsForPrincipal(context.principal, ["京东"]);
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) throw new RegistryToolError("forbidden", "当前账号无权读取京东网店数据");
    throw new RegistryToolError("invalid_arguments", labels.invalid);
  }
  const query = new URLSearchParams();
  for (const key of keys) {
    const value = args[key];
    if (typeof value === "string" && value.trim()) query.set(key, value.trim());
    else if (typeof value === "number") query.set(key, String(value));
  }
  return query;
}

async function readOwning(path: string, query: URLSearchParams, labels: ToolLabels, context: AiToolExecutionContext) {
  requireNotCancelled(context.signal, labels.name);
  let result;
  try {
    result = await createDjangoNetshopService().request<Record<string, unknown>>(context.principal,
      { method: "GET", path, query, service: "reader" }, { signal: context.signal });
  } catch (error) {
    requireNotCancelled(context.signal, labels.name);
    if (error instanceof PublicApiError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "取数期间账号或权限已变化");
      if (error.status === 400 || error.status === 422) throw new RegistryToolError("invalid_arguments", error.message || labels.invalid);
      if (error instanceof DjangoNetshopServiceResponseError && error.upstreamCode === "service_unavailable") {
        throw new RegistryToolError("version_conflict", "网店数据版本正在变化，请重新读取");
      }
    }
    throw new RegistryToolError("service_unavailable", labels.failed);
  }
  requireNotCancelled(context.signal, labels.name);
  const payload = result.data;
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) throw new RegistryToolError("service_unavailable", labels.failed);
  return payload as Record<string, unknown>;
}

function withinBudget(payload: Record<string, unknown>, labels: ToolLabels) {
  if (JSON.stringify(payload).length > JD_BATCH3_AI_MAX_CHARACTERS) throw new RegistryToolError("tool_result_too_large", labels.tooLarge);
  return payload;
}

function trimList(block: unknown, limit: number) {
  if (!block || typeof block !== "object" || !Array.isArray((block as { items?: unknown }).items)) return block;
  const list = block as { items: unknown[]; truncated?: unknown };
  if (list.items.length <= limit) return block;
  return { ...list, items: list.items.slice(0, limit), returned: limit, truncated: true, aiTrimmedTo: limit };
}

const CS_LABELS: ToolLabels = {
  name: "客服管家查询",
  invalid: "客服管家查询参数无效",
  failed: "客服管家读取失败，请稍后重试",
  tooLarge: "客服管家结果超过预算，请缩短期间、减小 orderPageSize 或 waiterLimit",
};
const HOT_LABELS: ToolLabels = {
  name: "热门关键词查询",
  invalid: "热门关键词查询参数无效",
  failed: "热门关键词读取失败，请稍后重试",
  tooLarge: "热门关键词结果超过预算，请减小 limit",
};
const RANK_LABELS: ToolLabels = {
  name: "关键词搜索排名查询",
  invalid: "关键词搜索排名查询参数无效",
  failed: "关键词搜索排名读取失败，请稍后重试",
  tooLarge: "关键词搜索排名结果超过预算",
};

export async function getJdCsManagerForAi(args: Record<string, unknown>, context: AiToolExecutionContext): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal, CS_LABELS.name);
  const query = buildQuery(args, jdCsManagerInputSchema, ["shop", "startDate", "endDate", "orderType", "orderPage", "orderPageSize", "orderKeyword"], CS_LABELS, context);
  if (!query.has("orderPageSize")) query.set("orderPageSize", "10");
  const payload = await readOwning(NETSHOP_CS_MANAGER_PATH, query, CS_LABELS, context);
  const waiterLimit = typeof args.waiterLimit === "number" ? args.waiterLimit : 20;
  return withinBudget({ ...payload, waiters: trimList(payload.waiters, waiterLimit) }, CS_LABELS);
}

export async function getJdHotKeywordsForAi(args: Record<string, unknown>, context: AiToolExecutionContext): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal, HOT_LABELS.name);
  const query = buildQuery(args, jdHotKeywordsInputSchema, ["category", "list", "endDate"], HOT_LABELS, context);
  const payload = await readOwning(NETSHOP_HOT_KEYWORDS_PATH, query, HOT_LABELS, context);
  const limit = typeof args.limit === "number" ? args.limit : 30;
  return withinBudget(trimList(payload, limit) as Record<string, unknown>, HOT_LABELS);
}

export async function getJdSkuKeywordRanksForAi(args: Record<string, unknown>, context: AiToolExecutionContext): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal, RANK_LABELS.name);
  const query = buildQuery(args, jdSkuKeywordRanksInputSchema, ["shop", "skuId", "endDate"], RANK_LABELS, context);
  const payload = await readOwning(NETSHOP_KEYWORD_RANKS_PATH, query, RANK_LABELS, context);
  return withinBudget(payload, RANK_LABELS);
}
