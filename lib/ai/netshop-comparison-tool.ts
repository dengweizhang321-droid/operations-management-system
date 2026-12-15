import {
  comparisonMetricKeys,
  ComparisonResponseError,
  comparisonSorts,
  decodeComparisonInsights,
  validateComparisonQuery,
  type ComparisonResponse,
} from "@/app/netshop/comparison/contract";
import { AuthorizationError } from "@/lib/auth/authorization";
import {
  createDjangoNetshopService,
  DjangoNetshopServiceResponseError,
  NETSHOP_COMPARISON_INSIGHTS_PATH,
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

export const NETSHOP_COMPARISON_TOOL_NAME = "get_netshop_erp_comparison";
export const NETSHOP_COMPARISON_AI_TIMEOUT_MS = 30_000;
export const NETSHOP_COMPARISON_AI_MAX_CHARACTERS = 40_000;

const COMPARISON_AI_VIEWS = ["summary", "rankings", "trends", "comparability"] as const;
type ComparisonAiView = (typeof COMPARISON_AI_VIEWS)[number];

export const netshopComparisonInputSchema = {
  type: "object",
  properties: {
    platforms: { type: "array", minItems: 1, maxItems: 2, uniqueItems: true, items: { type: "string", enum: ["京东", "天猫"] } },
    shops: {
      type: "array",
      minItems: 1,
      maxItems: 50,
      uniqueItems: true,
      items: {
        type: "object",
        properties: {
          platform: { type: "string", enum: ["京东", "天猫"] },
          shopName: { type: "string", minLength: 1, maxLength: 100 },
        },
        required: ["platform", "shopName"],
        additionalProperties: false,
      },
      description: "可选，精确店铺清单；省略时读取授权平台下全部店铺。",
    },
    dimension: { type: "string", enum: ["sku", "spu"], default: "spu" },
    startDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
    endDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$" },
    periodKind: { type: "string", enum: [...periodKinds], default: "custom" },
    mode: { type: "string", enum: ["shop", "platform"], default: "shop", description: "按店铺(shop)或按平台(platform)横向对比。" },
    metricSource: { type: "string", enum: ["platform", "erp"], default: "platform", description: "platform=平台口径，erp=ERP 净销售/毛利/退货口径。" },
    coverageFilter: { type: "string", enum: ["all", "complete", "partial"], default: "all" },
    baselineKind: { type: "string", enum: ["previous", "yearAgo", "custom"], default: "previous" },
    baselineStartDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "仅 baselineKind=custom 时必填。" },
    baselineEndDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "仅 baselineKind=custom 时必填。" },
    metricKey: { type: "string", enum: [...comparisonMetricKeys], description: "对比主指标；须与 metricSource 匹配（erp 时使用 erpNetSales/largeMargin 等）。" },
    sort: { type: "string", enum: [...comparisonSorts], default: "value_desc" },
    trendGrain: { type: "string", enum: ["day", "week", "month"], default: "day" },
    chartObjectKeys: {
      type: "array",
      maxItems: 4,
      uniqueItems: true,
      items: { type: "string", maxLength: 210 },
      description: "可选，趋势图精确对象键（如 shop:京东\\u001f店名 或 platform:京东），最多 4 个。",
    },
    view: {
      type: "string",
      enum: [...COMPARISON_AI_VIEWS],
      default: "summary",
      description: "summary(默认)=两期汇总、增量拆解与可比口径；rankings=当前页店铺/平台对比排行；trends=选中对象两期趋势；comparability=候选完整性与ERP映射证据。",
    },
    page: { type: "integer", minimum: 1, maximum: 10_000, default: 1 },
    pageSize: { type: "integer", minimum: 1, maximum: 20, default: 10 },
    snapshotToken: { type: "string", pattern: "^[a-f0-9]{64}$" },
    sectionToken: { type: "string", pattern: "^[a-f0-9]{64}$" },
  },
  required: ["platforms", "startDate", "endDate"],
  additionalProperties: false,
} satisfies JsonSchema;

function requireNotCancelled(signal?: AbortSignal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof RegistryToolError) throw signal.reason;
  throw new RegistryToolError("tool_cancelled", "跨店/ERP 对比读取已取消");
}

function projectComparison(data: ComparisonResponse, view: ComparisonAiView): Record<string, unknown> {
  const base = {
    schemaVersion: data.schemaVersion,
    view,
    sectionToken: data.sectionToken,
    comparisonScope: data.comparisonScope,
    selectedBaseline: data.selectedBaseline,
    metricKey: data.metricKey,
    sort: data.sort,
    trendGrain: data.trendGrain,
    consistency: data.consistency,
    periods: {
      current: data.currentContext.periods.current,
      baseline: data.baselineContext.periods.current,
      relationship: data.sections.comparability.periodRelationship,
    },
    comparabilitySummary: {
      counts: data.sections.comparability.counts,
      erpState: data.sections.comparability.erpState,
      promotionSourceStates: data.sections.promotion.sourceStates,
      limitations: data.sections.comparability.limitations,
    },
  };

  let projected: Record<string, unknown>;
  if (view === "rankings") {
    projected = {
      ...base,
      pagination: data.sections.scale.pagination,
      items: data.sections.scale.items,
      efficiencyDefinitions: data.sections.efficiency.definitions,
    };
  } else if (view === "trends") {
    projected = {
      ...base,
      chartObjectKeys: data.chartObjectKeys,
      trends: data.sections.trends,
    };
  } else if (view === "comparability") {
    projected = {
      ...base,
      population: data.sections.comparability.population,
      candidates: data.sections.comparability.items,
      erpMappings: data.sections.comparability.erpEvidence.mappings,
      erpTemporalState: data.sections.comparability.erpEvidence.temporalState,
    };
  } else {
    projected = {
      ...base,
      summary: data.sections.scale.summary,
      contributions: data.sections.scale.contributions,
      pagination: data.sections.scale.pagination,
      topObjectsPreview: data.sections.scale.items.slice(0, 5).map((item) => ({
        objectKey: item.objectKey,
        platform: item.platform,
        shopName: item.shopName,
        qualification: item.qualification,
        currentValue: item.current[data.metricKey],
        baselineValue: item.baseline[data.metricKey],
        comparison: item.comparisons[data.metricKey],
        delta: item.delta,
        share: item.share,
      })),
    };
  }

  if (aiEnvelopeLength(NETSHOP_COMPARISON_TOOL_NAME, projected) <= NETSHOP_COMPARISON_AI_MAX_CHARACTERS) {
    return projected;
  }
  if (view === "rankings" && Array.isArray(projected.items) && projected.items.length > 0) {
    const compactItems = data.sections.scale.items.map((item) => ({
      objectKey: item.objectKey,
      kind: item.kind,
      platform: item.platform,
      shopName: item.shopName,
      qualification: item.qualification,
      exclusionReasons: item.exclusionReasons,
      currentMetric: item.current[data.metricKey],
      baselineMetric: item.baseline[data.metricKey],
      comparison: item.comparisons[data.metricKey],
      delta: item.delta,
      share: item.share,
    }));
    const compact = {
      ...projected,
      items: compactItems,
      aiCompaction: { applied: true, note: "仅保留当前 metricKey 与可比资格；需要全指标请减小 pageSize。" },
    };
    if (aiEnvelopeLength(NETSHOP_COMPARISON_TOOL_NAME, compact) <= NETSHOP_COMPARISON_AI_MAX_CHARACTERS) {
      return compact;
    }
  }
  throw new RegistryToolError("tool_result_too_large", "对比结果超过 40000 字符上限，请缩小店铺范围、改用 summary 视图或减小 pageSize。");
}

export async function getNetshopErpComparisonForAi(
  args: Record<string, unknown>,
  context: AiToolExecutionContext,
): Promise<Record<string, unknown>> {
  requireNotCancelled(context.signal);
  const query = new URLSearchParams();
  let view: ComparisonAiView = "summary";
  try {
    validateToolArguments(args, netshopComparisonInputSchema);
    requireSupportedInsightScope(context.principal);
    view = (args.view ?? "summary") as ComparisonAiView;
    for (const platform of args.platforms as string[]) query.append("platform", platform);
    const shops = (args.shops ?? []) as Array<{ platform: string; shopName: string }>;
    for (const shop of shops) query.append("outlet", netshopOutletKey(shop.platform, shop.shopName));
    query.set("dimension", String(args.dimension ?? "spu"));
    query.set("periodKind", String(args.periodKind ?? "custom"));
    query.set("startDate", String(args.startDate));
    query.set("endDate", String(args.endDate));
    const metricSource = (args.metricSource ?? "platform") as "platform" | "erp";
    const comparisonScope = {
      schemaVersion: "comparison-scope-v1",
      mode: (args.mode ?? "shop") as "shop" | "platform",
      metricSource,
      category: { mode: "all" as const },
      coverageFilter: (args.coverageFilter ?? "all") as "all" | "complete" | "partial",
    };
    query.set("comparisonScope", JSON.stringify(comparisonScope));
    const baselineKind = (args.baselineKind ?? "previous") as "previous" | "yearAgo" | "custom";
    const selectedBaseline = baselineKind === "custom"
      ? { kind: "custom", startDate: String(args.baselineStartDate ?? ""), endDate: String(args.baselineEndDate ?? "") }
      : { kind: baselineKind };
    query.set("selectedBaseline", JSON.stringify(selectedBaseline));
    if (args.metricKey !== undefined) query.set("metricKey", String(args.metricKey));
    if (args.sort !== undefined) query.set("sort", String(args.sort));
    if (args.trendGrain !== undefined) query.set("trendGrain", String(args.trendGrain));
    if (args.chartObjectKeys !== undefined) query.set("chartObjectKeys", JSON.stringify(args.chartObjectKeys));
    query.set("page", String(args.page ?? 1));
    query.set("pageSize", String(args.pageSize ?? 10));
    for (const key of ["snapshotToken", "sectionToken"] as const) {
      if (args[key] !== undefined) query.set(key, String(args[key]));
    }
    const spec = validateComparisonQuery(query);
    if (spec.shared.shops.length !== shops.length) {
      throw new RegistryToolError("invalid_arguments", "店铺身份规范化后不能重复");
    }
    netshopPlatformsForPrincipal(context.principal, spec.shared.platforms);
    netshopOutletsForPrincipal(context.principal, spec.shared.shops, spec.shared.platforms);
  } catch (error) {
    if (error instanceof RegistryToolError) throw error;
    if (error instanceof AuthorizationError) throw new RegistryToolError("forbidden", "当前账号范围无权读取跨店/ERP 对比");
    if (error instanceof NetshopQueryError) throw new RegistryToolError("invalid_arguments", error.message);
    throw new RegistryToolError("invalid_arguments", "跨店/ERP 对比参数无效");
  }

  let result;
  try {
    result = await createDjangoNetshopService().request<unknown>(
      context.principal,
      { method: "GET", path: NETSHOP_COMPARISON_INSIGHTS_PATH, query, service: "reader" },
      { signal: context.signal, insightsTimeoutMs: NETSHOP_COMPARISON_AI_TIMEOUT_MS },
    );
  } catch (error) {
    requireNotCancelled(context.signal);
    if (error instanceof PublicApiError) {
      if (error.status === 403) throw new RegistryToolError("forbidden", "取数期间账号或权限已变化");
      if (error.status === 409) throw new RegistryToolError("version_conflict", "对比来源版本已变化，请重新读取");
      if (error.status === 413 || (error instanceof DjangoNetshopServiceResponseError && error.upstreamCode === "quality_incomplete")) {
        throw new RegistryToolError("tool_result_too_large", "对比来源超过预算，请缩小店铺或日期范围");
      }
      if (error.status === 400 || error.status === 422) {
        throw new RegistryToolError("invalid_arguments", "对比筛选未通过所属 reader 校验");
      }
    }
    throw new RegistryToolError("service_unavailable", "跨店/ERP 对比读取失败，请稍后重试");
  }
  requireNotCancelled(context.signal);
  let data: ComparisonResponse;
  try {
    data = await decodeComparisonInsights(result.data, query, result.revision ?? null);
  } catch (error) {
    if (error instanceof ComparisonResponseError) {
      throw new RegistryToolError("invalid_tool_result", error.message);
    }
    throw new RegistryToolError("invalid_tool_result", "跨店/ERP 对比回执校验失败");
  }
  requireNotCancelled(context.signal);
  return projectComparison(data, view);
}
