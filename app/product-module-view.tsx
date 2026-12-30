"use client";

import { StableReadContent } from "./ui/stable-read-content";
import { HintBadge } from "./ui/hover-tip";
import { useAiPageDetails } from "./ai-page-context-provider";

import {
  buildDefaultCalculatorDraft,
  evaluateProductCalculator,
  getCalculatorFieldHint,
  parseCalculatorDraft,
  type ProductCalculatorDraft,
  type ProductCalculatorField,
} from "@/lib/products/calculator";
import { ProductComponentsTable } from "./product-components-table";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PRODUCT_SUMMARY_QUERY_MAX_LENGTH } from "@/lib/products/query-contract";
import { decodeProductRead } from "@/lib/products/read-contract";
import { validateProductDetail } from "@/lib/products/detail-contract";
import type { ProductSummaryInitialPageResponse, ProductSummaryOverviewResponse, ProductSummaryFullResponse as ProductSummaryResponse } from "@/lib/products/summary";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import { SearchableMultiSelect, SearchableSelect } from "./ui/searchable-select";
import { AutomaticFilterFeedback, confirmFilterText, useAutomaticFilter, useFilterDraft } from "./ui/filter-draft";
import { InventoryKpiCard, MultiFilterSelect, ProductPlatformSalesShare, ProductSalesTrend, ShopSalesDistribution } from "./module-view-business-ui";
import {
  type SalesRangeLabel,
  type SalesSummaryResponse,
  type ProductSummaryItem,
  snapshotTokenPattern,
  claimSnapshotRestart,
  effectivePageForScope,
  formatCurrency,
  formatCurrencyFromCents,
  formatExactCurrencyFromCents,
  formatCount,
  formatRate,
  useDebouncedValue,
  Dot,
  SectionHeader,
} from "./module-view-shared";

type ProductTab = ModuleViewKey<"product">;
type ProductMarginFilter = "低于38%" | "38%-42%" | "42%-46%" | "46%以上" | "暂无有效毛利率";
type ProductDetailSnapshot = { requestKey: string; detail: SalesSummaryResponse };

function ComboComponentsMaskedTable({ item }: { item: ProductSummaryItem }) {
  return <div className="product-components"><p>以下数据仅为分配到该组合装的子件数据，已包含在整套金额中；当前账号无成本查看权限，货品成本、订单毛利（扣费用）与实际大毛利率（不扣费用）已隐藏。</p>
    <div className="data-table-wrap"><table className="data-table" aria-label={`${item.productCode}组合装构成及数据`}>
      <thead><tr><th>子件编号</th><th>子件名称</th><th>每套数量（件）</th><th>净销量（件）</th><th>销售净额</th><th>货品成本</th><th>分摊费用</th><th>订单毛利（扣费用）</th><th>实际大毛利率（不扣费用）</th></tr></thead>
      <tbody>{item.components?.map(child => <tr key={child.productCode}><td>{child.productCode}</td><td>{child.productName || child.productCode}</td><td>{formatCount(child.quantity)}</td>
        <td>{child.sales ? formatCount(child.sales.netQuantity) : "—"}</td>
        <td>{child.sales ? formatExactCurrencyFromCents(child.sales.netSalesCents) : "—"}</td>
        <td>已隐藏</td>
        <td>{child.sales ? formatExactCurrencyFromCents(child.sales.feeCents) : "—"}</td>
        <td>已隐藏</td>
        <td>已隐藏</td></tr>)}</tbody>
    </table></div>{item.components?.some(child => child.sales === null) && <p>包含直接按组合装代码开单的记录，源数据未提供子件金额分配，子件经营数据暂不可用。</p>}
  </div>;
}

function ComboDetailView({ item, onBack, hideCost = false }: { item: ProductSummaryItem; onBack: () => void; hideCost?: boolean }) {
  return <section className="panel product-filter-panel">
    <div className="table-toolbar"><div><button type="button" className="product-detail-back" onClick={onBack}>← 返回商品经营</button><h2>{item.productName} · 组合装构成</h2><p>组合装编号：{item.productCode}。以下为当前配比；历史订单也按当前配比推断。订单明细没有组合装编号，暂不提供逐日趋势。</p></div></div>
    {hideCost ? <ComboComponentsMaskedTable item={item} /> : <ProductComponentsTable item={item} />}
  </section>;
}
// 与 app/api/products/summary 和 backend/products/query.py 的上限一致；超过会被整页拒绝。
const PRODUCT_FILTER_LIMITS = { categories: 10, platforms: 8, shops: 4 } as const;
const productSortLabels = {
  netSalesCents: "销售净额", grossProfitCents: "订单毛利（扣费用）", grossMarginRate: "实际大毛利率（不扣费用）",
  refundRate: "退货率", stockValueCents: "库存货值", netQuantity: "净销量",
};

function ProductDetailView({
  item,
  detail,
  loading,
  error,
  rangeLabel,
  onBack,
  onRetry,
  waitingForSummary,
  emptyRange,
  hideCost = false,
}: {
  item: ProductSummaryItem;
  detail: SalesSummaryResponse | null;
  loading: boolean;
  error: string;
  rangeLabel: string;
  onBack: () => void;
  onRetry: () => void;
  waitingForSummary: boolean;
  emptyRange: boolean;
  hideCost?: boolean;
}) {
  return <div className="data-refresh-region" aria-busy={loading}>
    <section className="panel product-detail-heading">
      <button type="button" className="product-detail-back" onClick={onBack}>← 返回商品经营</button>
      <div className="product-detail-heading-main"><div className="product-thumb gradient-thumb">{item.productName.slice(0, 1) || "货"}</div><div><span className="eyebrow">SPECIFICATION DETAIL</span><h2 title={item.productName}>{item.productName}</h2><p><b>规格代码：{item.productCode}</b>{item.specification ? ` · ${item.specification}` : " · 默认规格"}</p></div></div>
      <div className="product-detail-heading-meta"><strong>{rangeLabel}</strong><span>{detail ? `${detail.startDate} 至 ${detail.endDate}` : "正在载入统计周期"}</span><small>可通过上方周期切换查看趋势；此处按规格原始订单统计，包含作为组合装子件的销量</small></div>
    </section>

    {waitingForSummary && <section className="panel data-state product-detail-state" role="status"><strong>等待当前范围的商品快照</strong><p>快照校验完成后读取规格详情。</p><button className="secondary-button" onClick={onRetry}>重新加载</button></section>}
    {emptyRange && <section className="panel data-state product-detail-state" role="status"><strong>当前统计周期没有销售覆盖</strong><p>请选择有销售覆盖的日期查看规格详情。</p></section>}
    {loading && !detail && !waitingForSummary && !emptyRange && <section className="panel data-state product-detail-state" role="status"><span className="state-spinner" /><strong>正在汇总该规格的销售明细</strong><p>正在读取销量、销售额、平台和店铺分布…</p></section>}
    {!loading && !detail && !waitingForSummary && !emptyRange && <section className="panel data-state data-state-error product-detail-state" role="alert"><span className="state-symbol">!</span><strong>规格详情加载失败</strong><p>{error || "暂时无法读取该规格的销售明细"}</p><button className="secondary-button" onClick={onRetry}>重新加载</button></section>}

    {detail && <>
      {error && <section className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>详情刷新失败</strong><p>{error}</p></div><button className="row-action" onClick={onRetry}>重试</button></section>}
      <section className="inventory-kpi-grid product-detail-kpi-grid">
        <InventoryKpiCard label={`${rangeLabel}销量`} value={`${formatCount(detail.current.netQuantity)} 件`} note="按净销量统计，已扣除退货数量" tone="blue" icon="量" />
        <InventoryKpiCard label="销售额（GMV）" value={formatCurrencyFromCents(detail.current.grossSalesCents)} note="正向销售金额，未扣除退货" tone="purple" icon="销" />
        <InventoryKpiCard label="销售净额" value={formatCurrencyFromCents(detail.current.netSalesCents)} note={`退货金额 ${formatCurrencyFromCents(detail.current.refundAmountCents)}`} tone="green" icon="净" />
        <InventoryKpiCard label="退货率" value={formatRate(detail.current.refundRate)} note={hideCost ? "实际大毛利率（不扣费用） 已隐藏" : `实际大毛利率（不扣费用） ${formatRate(detail.current.grossMarginRate)}`} tone="orange" icon="退" />
      </section>
      <section className="product-detail-insights-grid"><ProductSalesTrend daily={detail.daily ?? []} selectedProductCount={1} hideCost={hideCost} /><ProductPlatformSalesShare platforms={detail.platforms ?? []} /></section>
      <section className="product-detail-store-section"><ShopSalesDistribution shops={detail.outlets ?? []} /></section>
    </>}
  </div>;
}

export default function ProductView({ range, customStartDate, customEndDate, moduleView, onModuleViewChange, identity }: { identity?: unknown; range: SalesRangeLabel; customStartDate: string; customEndDate: string; moduleView: ProductTab; onModuleViewChange: (view: ProductTab) => void }) {
  const userCannotViewCost = Boolean(identity && typeof identity === "object" && "canViewCost" in identity && (identity as { canViewCost?: unknown }).canViewCost === false);
  const activeTab = moduleView;
  const [storedSummary, setSummary] = useState<ProductSummaryInitialPageResponse | ProductSummaryResponse | null>(null);
  const summaryRef = useRef<ProductSummaryInitialPageResponse | ProductSummaryResponse | null>(null);
  const [summaryScope, setSummaryScope] = useState("");
  const [overview, setOverview] = useState<ProductSummaryOverviewResponse | null>(null);
  const [overviewScope, setOverviewScope] = useState("");
  const overviewReadyKeyRef = useRef("");
  const [overviewLoading, setOverviewLoading] = useState(true);
  const [overviewError, setOverviewError] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [expandedCombos, setExpandedCombos] = useState<string[]>([]);
  const [productKind, setProductKind] = useState<"single" | "combo">("single");
  const effectiveProductKind = productKind;
  const [categoryFilters, setCategoryFilters] = useState<string[]>([]);
  const [platformFilters, setPlatformFilters] = useState<string[]>([]);
  const [shopFilters, setShopFilters] = useState<string[]>([]);
  const [marginFilters, setMarginFilters] = useState<ProductMarginFilter[]>([]);
  const [sortBy, setSortBy] = useState("sales");
  const [selectedCode, setSelectedCode] = useState("");
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailItem, setDetailItem] = useState<ProductSummaryItem | null>(null);
  const [detailProductCode, setDetailProductCode] = useState("");
  const [calculatorDrafts, setCalculatorDrafts] = useState<Record<string, ProductCalculatorDraft>>({});
  const [productDetailSnapshot, setProductDetailSnapshot] = useState<ProductDetailSnapshot | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailLoadingKey, setDetailLoadingKey] = useState("");
  const [detailError, setDetailError] = useState("");
  const [detailErrorKey, setDetailErrorKey] = useState("");
  const [detailRefreshKey, setDetailRefreshKey] = useState(0);
  const [productPage, setProductPage] = useState(1);
  const [productSummarySnapshotRecoveryKey, setProductSummarySnapshotRecoveryKey] = useState(0);
  const productSummaryGenerationRef = useRef(0);
  const productSummaryControllerRef = useRef<AbortController | null>(null);
  const productSummaryBootstrapKeyRef = useRef("");
  const productSummarySnapshotTokenRef = useRef("");
  const productSummaryRestartedTokensRef = useRef(new Set<string>());
  const productDetailGenerationRef = useRef(0);
  const productDetailControllerRef = useRef<AbortController | null>(null);
  const debouncedProductQuery = useDebouncedValue(query);
  const marginFilterKeys = useMemo(() => (userCannotViewCost ? [] : marginFilters.map((value) => ({
    "低于38%": "below38",
    "38%-42%": "38to42",
    "42%-46%": "42to46",
    "46%以上": "atLeast46",
    "暂无有效毛利率": "unavailable",
  }[value]))), [marginFilters, userCannotViewCost]);
  const effectiveSortBy = userCannotViewCost && (sortBy === "margin" || sortBy === "profit") ? "sales" : sortBy;
  const productPageScopeKey = useMemo(() => JSON.stringify({
    productKind: effectiveProductKind,
    startDate: customStartDate,
    endDate: customEndDate,
    query: debouncedProductQuery.trim(),
    categories: [...categoryFilters].sort(),
    marginBands: [...marginFilterKeys].sort(),
    platforms: [...platformFilters].sort(),
    shops: [...shopFilters].sort(),
    sortBy: effectiveSortBy,
  }), [effectiveProductKind, categoryFilters, customEndDate, customStartDate, debouncedProductQuery, marginFilterKeys, platformFilters, shopFilters, effectiveSortBy]);
  const [committedProductPageScopeKey, setCommittedProductPageScopeKey] = useState(productPageScopeKey);
  const effectiveProductPage = effectivePageForScope(productPage, productPageScopeKey, committedProductPageScopeKey);
  const bootstrapKey = useMemo(() => JSON.stringify({
    productKind: effectiveProductKind,
    startDate: customStartDate, endDate: customEndDate, query: debouncedProductQuery.trim(),
    categories: [...categoryFilters].sort(), marginBands: [...marginFilterKeys].sort(),
    platforms: [...platformFilters].sort(), shops: [...shopFilters].sort(),
  }), [effectiveProductKind, customStartDate, customEndDate, debouncedProductQuery, categoryFilters, marginFilterKeys, platformFilters, shopFilters]);
  useEffect(() => { setExpandedCombos([]); }, [bootstrapKey]);
  // Hide old scopes synchronously, before the effect starts the next request.
  const summary = summaryScope === bootstrapKey ? storedSummary : null;
  const currentOverview = summary && overviewScope === bootstrapKey && overview?.snapshotToken === summary.snapshotToken ? overview : null;
  const filterMetadataKey = JSON.stringify([customStartDate, customEndDate]);
  const [filterMetadata, setFilterMetadata] = useState<{ key: string; filters: ProductSummaryOverviewResponse["filters"] } | null>(null);
  useEffect(() => {
    if (currentOverview) setFilterMetadata({ key: filterMetadataKey, filters: currentOverview.filters });
  }, [currentOverview, filterMetadataKey]);
  const filterOptions = currentOverview?.filters ?? (filterMetadata?.key === filterMetadataKey ? filterMetadata.filters : null);
  const { draft, setDraft, pending, key: filterDraftKey } = useFilterDraft({ query, categoryFilters, platformFilters, shopFilters, marginFilters }, JSON.stringify([activeTab, filterMetadataKey]));
  const text = useFilterDraft(query, JSON.stringify([activeTab, filterMetadataKey]));
  const applyFilters = (confirmedQuery = query) => {
    setQuery(confirmedQuery); setCategoryFilters(draft.categoryFilters);
    setPlatformFilters(draft.platformFilters); setShopFilters(draft.shopFilters);
    setMarginFilters(draft.marginFilters); setProductPage(1);
  };
  const automatic = useAutomaticFilter({ draft, pending, scope: filterDraftKey, onApply: () => applyFilters() });
  const resetFilters = () => {
    setProductKind("single");
    setDraft({ query: "", categoryFilters: [], platformFilters: [], shopFilters: [], marginFilters: [] });
    text.setDraft(""); setQuery(""); setCategoryFilters([]); setPlatformFilters([]);
    setShopFilters([]); setMarginFilters([]); setProductPage(1);
  };
  const changeDraftPlatforms = (values: string[]) => {
    setDraft({ ...draft, platformFilters: values, shopFilters: draft.shopFilters.filter(shop => !values.length || values.includes(shop.split("\u001f")[0])) });
  };

  const loadSummary = useCallback(async (forceFull = false, overviewOnly = false) => {
    const expectedSnapshotToken = productSummarySnapshotTokenRef.current;
    const pageOnly = !forceFull
      && productSummaryBootstrapKeyRef.current === bootstrapKey
      && snapshotTokenPattern.test(expectedSnapshotToken);
    const generation = productSummaryGenerationRef.current + 1;
    productSummaryGenerationRef.current = generation;
    productSummaryControllerRef.current?.abort();
    const controller = new AbortController();
    productSummaryControllerRef.current = controller;
    if (!overviewOnly) { setLoading(true); setError(""); }
    let needsOverview = !pageOnly || forceFull || overviewOnly || overviewReadyKeyRef.current !== `${bootstrapKey}:${expectedSnapshotToken}`;
    if (needsOverview) { setOverviewLoading(true); setOverviewError(""); }
    let recoveringSnapshot = false;
    const restart = (token: string) => {
      if (!claimSnapshotRestart(productSummaryRestartedTokensRef.current, token)) return false;
      recoveringSnapshot = true;
      productSummaryBootstrapKeyRef.current = "";
      productSummarySnapshotTokenRef.current = "";
      summaryRef.current = null;
      setSummary(null); setOverview(null); setSelectedCode("");
      setProductPage(1);
      setProductSummarySnapshotRecoveryKey((value) => value + 1);
      return true;
    };
    try {
      const params = new URLSearchParams({ range: "custom", startDate: customStartDate, endDate: customEndDate, page: String(effectiveProductPage), pageSize: "50" });
      if (effectiveProductKind) params.set("productKind", effectiveProductKind);
      if (debouncedProductQuery.trim()) params.set("q", debouncedProductQuery.trim());
      categoryFilters.forEach((category) => params.append("category", category));
      marginFilterKeys.forEach((margin) => params.append("marginBand", margin));
      params.set("sortBy", effectiveSortBy === "margin" ? "grossMarginRate" : effectiveSortBy === "profit" ? "grossProfitCents" : effectiveSortBy === "refund" ? "refundRate" : "netSalesCents");
      params.set("direction", "desc");
      platformFilters.forEach((platform) => params.append("platform", platform));
      shopFilters.forEach((shop) => params.append("shop", shop));
      if (pageOnly && !forceFull) {
        params.set("view", "page");
        params.set("snapshotToken", expectedSnapshotToken);
      } else {
        params.set("view", "initial-page");
      }
      const active = () => !controller.signal.aborted && generation === productSummaryGenerationRef.current;
      const read = async (query: URLSearchParams) => {
        const response = await fetch(`/api/products/summary?${query}`, { cache: "no-store", signal: controller.signal });
        const raw = await response.json().catch(() => null);
        if (!active()) return null;
        if (raw?.code === "version_conflict" || (response.ok && query.has("snapshotToken") && raw?.snapshotToken !== query.get("snapshotToken"))) {
          if (restart(query.get("snapshotToken") ?? expectedSnapshotToken)) return null;
        }
        if (!response.ok) throw new Error(raw?.error || `商品数据读取失败（${response.status}）`);
        return decodeProductRead(raw, query);
      };
      let next = summaryRef.current;
      if (!overviewOnly || !next || productSummaryBootstrapKeyRef.current !== bootstrapKey) {
        let payload;
        try {
          payload = await read(params);
        } catch (pageError) {
          // A page/refresh failure must not strand an interrupted overview.
          // Only the already validated same-scope snapshot can supply its
          // dependency; a first/new-scope failure still requires a bootstrap.
          if (!active()) return;
          if (!next || productSummaryBootstrapKeyRef.current !== bootstrapKey
            || !snapshotTokenPattern.test(next.snapshotToken)) throw pageError;
          setError(pageError instanceof Error ? pageError.message : "商品明细读取失败");
        }
        if (!active()) return;
        if (!payload && recoveringSnapshot) return;
        if (payload) {
          if (payload.projection === "page") {
            if (!next || next.snapshotToken !== expectedSnapshotToken || payload.salesSourceRevision !== next.salesSourceRevision || productSummaryBootstrapKeyRef.current !== bootstrapKey) throw new Error("商品分页缺少同范围汇总");
            next = { ...next, sort: payload.sort, pagination: payload.pagination, items: payload.items };
          } else if (payload.projection === "initial-page" || payload.projection === "full") {
            next = payload;
            productSummaryBootstrapKeyRef.current = bootstrapKey;
            productSummarySnapshotTokenRef.current = payload.snapshotToken;
            if (summaryRef.current?.snapshotToken !== payload.snapshotToken) setOverview(null);
            if (payload.projection === "full") {
              setOverview({ ...payload, projection: "overview" }); setOverviewScope(bootstrapKey);
              overviewReadyKeyRef.current = `${bootstrapKey}:${payload.snapshotToken}`;
              needsOverview = false;
            }
          } else throw new Error("商品明细响应视图无效");
          summaryRef.current = next;
          setSummary(next); setSummaryScope(bootstrapKey);
          setSelectedCode((current) => next!.items.some((item) => item.productCode === current) ? current : next!.items[0]?.productCode || "");
        }
      }
      setLoading(false);
      if (needsOverview && next) {
        params.set("view", "overview"); params.set("snapshotToken", next.snapshotToken);
        // Regions have a real dependency on the validated shared snapshot.
        // Show the page before reading the lighter full-set statistics.
        try {
          const payload = await read(params);
          if (!payload || !active()) return;
          if (payload.projection !== "overview" || payload.pagination.total !== next.pagination.total || payload.salesSourceRevision !== next.salesSourceRevision) throw new Error("商品分布与明细全集合不一致");
          setOverview(payload); setOverviewScope(bootstrapKey);
          overviewReadyKeyRef.current = `${bootstrapKey}:${payload.snapshotToken}`;
        } catch (regionError) {
          if (active()) setOverviewError(regionError instanceof Error ? regionError.message : "毛利分布读取失败");
        }
      }
    } catch (requestError) {
      if (!controller.signal.aborted && generation === productSummaryGenerationRef.current) setError(requestError instanceof Error ? requestError.message : "暂时无法读取商品数据");
    } finally {
      if (!controller.signal.aborted && generation === productSummaryGenerationRef.current) {
        if (!recoveringSnapshot) { setLoading(false); setOverviewLoading(false); }
        if (productSummaryControllerRef.current === controller) productSummaryControllerRef.current = null;
      }
    }
  }, [effectiveProductKind, bootstrapKey, categoryFilters, customEndDate, customStartDate, debouncedProductQuery, effectiveProductPage, marginFilterKeys, platformFilters, shopFilters, effectiveSortBy]);

  const queryConfirmationPending = query !== debouncedProductQuery;
  useEffect(() => {
    const timer = queryConfirmationPending ? null : window.setTimeout(() => void loadSummary(), 0);
    return () => {
      if (timer !== null) window.clearTimeout(timer);
      productSummaryGenerationRef.current += 1;
      productSummaryControllerRef.current?.abort();
    };
  }, [loadSummary, productSummarySnapshotRecoveryKey, queryConfirmationPending]);

  useEffect(() => {
    setCommittedProductPageScopeKey(productPageScopeKey);
    setProductPage((current) => current === 1 ? current : 1);
  }, [productPageScopeKey]);

  const selectedProduct = useMemo(
    () => summary?.items.find((item) => item.productCode === selectedCode) ?? null,
    [selectedCode, summary?.items],
  );
  const selectedDetailItem = useMemo(
    () => summary?.items.find((item) => item.productCode === detailProductCode)
      ?? (detailItem?.productCode === detailProductCode ? detailItem : null),
    [detailItem, detailProductCode, summary?.items],
  );
  const detailStartDate = summary?.sync.salesWindowStart ?? "";
  const detailEndDate = summary?.sync.salesThrough ?? "";
  const detailSalesRevision = summary?.salesSourceRevision ?? "";
  const detailRequestKey = JSON.stringify({ productCode: detailProductCode,
    requestedStart: customStartDate, requestedEnd: customEndDate,
    start: detailStartDate, end: detailEndDate, snapshot: summary?.snapshotToken ?? "" });
  const productDetail = productDetailSnapshot?.requestKey === detailRequestKey
    ? productDetailSnapshot.detail : null;
  const currentDetailError = detailErrorKey === detailRequestKey ? detailError : "";
  const detailBusy = detailLoading && detailLoadingKey === detailRequestKey && !!detailStartDate && !!detailEndDate;
  useAiPageDetails("product", {
    period: detailOpen ? (detailStartDate && detailEndDate ? { startDate: detailStartDate, endDate: detailEndDate } : null) : { startDate: customStartDate, endDate: customEndDate },
    filters: detailOpen
      ? { dataset: "sales_summary", productCodes: detailProductCode ? [detailProductCode] : [] }
      : { dataset: "product_performance", productKind: effectiveProductKind, query: debouncedProductQuery.trim(), platforms: platformFilters, shops: shopFilters, categories: categoryFilters, marginFilterKeys,
        ...(activeTab === "calculator" && selectedProduct ? { selectedIds: [selectedProduct.productCode] } : {}) },
  });

  const loadProductDetail = useCallback(async () => {
    if (detailItem?.productKind === "combo" || !detailProductCode || !detailStartDate || !detailEndDate) return;
    const requestedProductCode = detailProductCode;
    const requestedStartDate = detailStartDate;
    const requestedEndDate = detailEndDate;
    const generation = productDetailGenerationRef.current + 1;
    productDetailGenerationRef.current = generation;
    productDetailControllerRef.current?.abort();
    const controller = new AbortController();
    productDetailControllerRef.current = controller;
    setDetailLoading(true);
    setDetailLoadingKey(detailRequestKey);
    setDetailError("");
    setDetailErrorKey(detailRequestKey);
    try {
      const params = new URLSearchParams({
        range: "custom",
        startDate: requestedStartDate,
        endDate: requestedEndDate,
        productCodes: requestedProductCode,
      });
      const response = await fetch(`/api/sales/summary?${params}`, { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as (SalesSummaryResponse & { error?: string }) | null;
      if (!response.ok || !payload || !payload.current || !Array.isArray(payload.daily)) {
        throw new Error(payload?.error || `规格详情读取失败（${response.status}）`);
      }
      if (!detailSalesRevision || response.headers.get("x-sales-source-revision") !== detailSalesRevision
        || response.headers.get("x-sales-data-revision") !== detailSalesRevision) {
        throw new Error("规格详情与商品快照的销售版本不一致，请同步数据后重试");
      }
      validateProductDetail(payload, requestedProductCode, requestedStartDate, requestedEndDate);
      if (!controller.signal.aborted && generation === productDetailGenerationRef.current) {
        setProductDetailSnapshot({ requestKey: detailRequestKey, detail: payload });
      }
    } catch (requestError) {
      if (!controller.signal.aborted && generation === productDetailGenerationRef.current) setDetailError(requestError instanceof Error ? requestError.message : "暂时无法读取规格详情");
    } finally {
      if (!controller.signal.aborted && generation === productDetailGenerationRef.current) {
        setDetailLoading(false);
        if (productDetailControllerRef.current === controller) productDetailControllerRef.current = null;
      }
    }
  }, [detailItem?.productKind, detailEndDate, detailProductCode, detailStartDate, detailRequestKey, detailSalesRevision]);
  useEffect(() => {
    if (!detailOpen || !detailProductCode || !detailStartDate || !detailEndDate) return;
    void loadProductDetail();
    return () => {
      productDetailGenerationRef.current += 1;
      productDetailControllerRef.current?.abort();
    };
  }, [detailEndDate, detailOpen, detailProductCode, detailStartDate, loadProductDetail, detailRefreshKey]);

  useEffect(() => { setDetailOpen(false); }, [activeTab]);

  const calculatorOverrideKey = selectedProduct ? `${userCannotViewCost ? "masked" : "full"}:${selectedProduct.productCode}` : "";
  const defaultCalculatorDraft = useMemo(
    () => buildDefaultCalculatorDraft(selectedProduct, { hideCost: userCannotViewCost }),
    [selectedProduct, userCannotViewCost],
  );
  const calculatorDraft = selectedProduct
    ? (calculatorDrafts[calculatorOverrideKey] ?? defaultCalculatorDraft)
    : defaultCalculatorDraft;
  const calculator = useMemo(
    () => parseCalculatorDraft(calculatorDraft),
    [calculatorDraft],
  );

  const categories = useMemo(
    () => filterOptions?.categories ?? [],
    [filterOptions?.categories],
  );
  const platformOptions = useMemo(
    () => filterOptions?.platforms ?? [],
    [filterOptions?.platforms],
  );
  const shopOptions = useMemo(
    () => (filterOptions?.shops ?? [])
      .filter((outlet) => draft.platformFilters.length === 0 || draft.platformFilters.includes(outlet.platform))
      .map((outlet) => ({ value: outlet.key, label: `${outlet.platform} · ${outlet.shop}` })),
    [draft.platformFilters, filterOptions?.shops],
  );
  useEffect(() => {
    if (!currentOverview) return;
    setShopFilters((current) => {
      const next = current.filter(item => currentOverview.filters.shops.some(shop => shop.key === item && (!platformFilters.length || platformFilters.includes(shop.platform))));
      return next.length === current.length ? current : next;
    });
  }, [platformFilters, currentOverview]);
  const productItems = summary?.items ?? [];
  const multiCodeQueryCount = useMemo(
    () => (summary?.filtersApplied.query ?? "").split(/[\s,，;；]+/).filter(Boolean).length,
    [summary?.filtersApplied.query],
  );
  const rangeLabel = range;
  const appliedScope = useMemo(() => {
    const applied = summary?.filtersApplied;
    if (!applied || (applied.platforms.length === 0 && applied.shops.length === 0)) return "全渠道、全部店铺";
    const shops = applied.shops.map((shop) => `${shop.platform} · ${shop.shop}`);
    return shops.length > 0 ? shops.join("；") : applied.platforms.join("、");
  }, [summary?.filtersApplied]);
  const marginBuckets = currentOverview?.productMarginMetrics?.marginBuckets ?? {
    below38Count: 0,
    between38And42Count: 0,
    between42And46Count: 0,
    atLeast46Count: 0,
  };
  const kindLabel = productKind === "combo" ? "组合装" : "单品";
  const marginBucketCards: Array<{ filter: ProductMarginFilter; label: string; value: number; note: string; tone: "blue" | "green" | "orange" | "purple"; icon: string }> = [
    { filter: "低于38%", label: "实际大毛利率低于38%", value: marginBuckets.below38Count, note: `按${kindLabel}统计，包含低毛利与亏损${kindLabel}`, tone: "orange", icon: "<38" },
    { filter: "38%-42%", label: "实际大毛利率38%–42%", value: marginBuckets.between38And42Count, note: `按当前统计周期${kindLabel}实际大毛利率`, tone: "blue", icon: "38" },
    { filter: "42%-46%", label: "实际大毛利率42%–46%", value: marginBuckets.between42And46Count, note: `按当前统计周期${kindLabel}实际大毛利率`, tone: "green", icon: "42" },
    { filter: "46%以上", label: "实际大毛利率46%以上", value: marginBuckets.atLeast46Count, note: `按当前统计周期${kindLabel}实际大毛利率`, tone: "purple", icon: "46" },
  ];

  const calculatorEvaluation = useMemo(
    () => evaluateProductCalculator(calculator, {
      hideCost: userCannotViewCost,
      source: selectedProduct,
      formatMoney: formatCurrency,
    }),
    [calculator, selectedProduct, userCannotViewCost],
  );
  const { estimatedFee, estimatedProfit, estimatedMargin, decision: calculatorDecision } = calculatorEvaluation;
  const salePriceHint = selectedProduct ? getCalculatorFieldHint("salePrice", calculator, selectedProduct, { hideCost: userCannotViewCost }) : null;
  const unitCostHint = selectedProduct ? getCalculatorFieldHint("unitCost", calculator, selectedProduct, { hideCost: userCannotViewCost }) : null;
  const feeRateHint = selectedProduct ? getCalculatorFieldHint("feeRate", calculator, selectedProduct, { hideCost: userCannotViewCost }) : null;
  const promotionCostHint = selectedProduct ? getCalculatorFieldHint("promotionCost", calculator, selectedProduct, { hideCost: userCannotViewCost }) : null;
  const updateCalculator = (field: ProductCalculatorField, rawValue: string) => {
    if (!selectedProduct) return;
    const key = calculatorOverrideKey;
    const baseDraft = defaultCalculatorDraft;
    setCalculatorDrafts((current) => ({
      ...current,
      [key]: { ...(current[key] ?? baseDraft), [field]: rawValue },
    }));
  };
  const sortOptions = userCannotViewCost
    ? [{ value: "sales", label: "按销售净额" }, { value: "refund", label: "按退货率" }]
    : [
        { value: "sales", label: "按销售净额" },
        { value: "profit", label: "按订单毛利（扣费用）" },
        { value: "margin", label: "按实际大毛利率（不扣费用）" },
        { value: "refund", label: "按退货率" },
      ];
  const openProductDetail = (productCode: string) => {
    const item = summary?.items.find((candidate) => candidate.productCode === productCode);
    if (!item) return;
    setSelectedCode(productCode);
    setDetailItem(item);
    setDetailProductCode(productCode);
    setDetailLoading(item.productKind !== "combo");
    setDetailError("");
    setDetailOpen(true);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };
  const changeProductTab = (view: ProductTab) => {
    setDetailOpen(false);
    onModuleViewChange(view);
  };
  const changeProductPage = (page: number) => {
    if (effectiveProductPage === page) void loadSummary();
    else setProductPage(page);
  };
  const refreshProduct = () => {
    void loadSummary(true);
    if (detailOpen) setDetailRefreshKey((value) => value + 1);
  };
  const subnav = <div className="subnav product-subnav" role="tablist" aria-label="商品管理子版块"><button type="button" role="tab" aria-selected={activeTab === "overview" && !detailOpen} className={activeTab === "overview" && !detailOpen ? "active" : ""} onClick={() => changeProductTab("overview")}>商品经营</button><button type="button" role="tab" aria-selected={activeTab === "calculator" && !detailOpen} className={activeTab === "calculator" && !detailOpen ? "active" : ""} onClick={() => changeProductTab("calculator")}>毛利测算</button>{detailOpen && <button type="button" role="tab" aria-selected className="active">{detailItem?.productKind === "combo" ? "组合装构成" : "规格详情"}</button>}</div>;

  const viewOwner = JSON.stringify([activeTab, detailOpen, effectiveProductKind, customStartDate, customEndDate]);
  return (
    <>
      {subnav}
      <section className="product-search-hero product-live-hero"><div><span className="eyebrow">商品经营中心</span><h2>商品表现与实际毛利实时汇总</h2><p>全局统计周期 {customStartDate} 至 {customEndDate} · {summary ? `实际数据 ${summary.sync.salesWindowStart ?? "无覆盖"} 至 ${summary.sync.salesThrough ?? "无覆盖"} · 库存快照 ${summary.sync.inventoryAsOf ?? "未同步"}` : "正在核验当前范围的销售与库存快照…"}</p></div><div className="product-hero-actions"><span className="global-period-badge">{range} · 全局同步</span><button className="secondary-button product-refresh" onClick={refreshProduct} disabled={loading || overviewLoading || (detailOpen && detailItem?.productKind !== "combo" && detailBusy)}>{loading || overviewLoading || (detailOpen && detailItem?.productKind !== "combo" && detailBusy) ? "同步中…" : "↻ 同步数据"}</button></div></section>

      {summary && !summary.hasSales && <section className="panel" role="status">还没有可用于毛利测算的销售明细，请先在“数据导入”同步销售单明细账。</section>}

      {activeTab === "overview" && !detailOpen ? <>
        <div className="product-kind-bar"><strong>经营维度</strong><div className="segmented product-kind-toggle" role="tablist" aria-label="商品类型"><button type="button" role="tab" aria-selected={productKind === "single"} className={productKind === "single" ? "active" : ""} onClick={() => { setProductKind("single"); setProductPage(1); }}>单品</button><button type="button" role="tab" aria-selected={productKind === "combo"} className={productKind === "combo" ? "active" : ""} onClick={() => { setProductKind("combo"); setProductPage(1); }}>组合装</button></div><span>统计卡片随所选类型切换</span></div>
<StableReadContent owner={viewOwner} identity={identity} pending={overviewLoading || !currentOverview} complete={Boolean(currentOverview)} error={Boolean(error || overviewError)} preserveViewport={false}>
        <section className="inventory-kpi-grid product-kpi-grid data-refresh-region" aria-busy={overviewLoading || (!currentOverview && !error && !overviewError)} aria-label={`${kindLabel}实际大毛利率分布`}>
          {marginBucketCards.map((bucket) => <button type="button" disabled={!currentOverview || userCannotViewCost} aria-pressed={!userCannotViewCost && marginFilters.includes(bucket.filter)} onClick={() => { if (userCannotViewCost) return; setProductPage(1); setMarginFilters(current => current.includes(bucket.filter) ? current.filter(value => value !== bucket.filter) : [...current, bucket.filter]); }} className={`inventory-kpi-card summary-filter-card product-margin-kpi ${!userCannotViewCost && marginFilters.includes(bucket.filter) ? "active" : ""}`} key={bucket.filter}><div><span>{bucket.label}</span><i className={`inventory-kpi-icon ${bucket.tone}`}>{bucket.icon}</i></div><strong>{userCannotViewCost ? "已隐藏" : currentOverview ? `${formatCount(bucket.value)} 个${kindLabel}` : "—"}</strong><p>{userCannotViewCost ? "当前账号无成本查看权限，已隐藏实际大毛利率分布" : bucket.note}</p><span className="summary-filter-hint">{userCannotViewCost ? "无成本查看权限" : !currentOverview ? overviewError ? "加载失败，可重试" : error && !overviewLoading ? "等待明细快照恢复" : "正在加载全量分布…" : overviewLoading ? "正在更新…" : marginFilters.includes(bucket.filter) ? "取消筛选" : "加入筛选 →"}</span></button>)}
        </section>
        </StableReadContent>

        <section className="panel product-filter-panel">
          <div className="table-toolbar"><div className="title-with-hint"><h2>商品经营明细</h2><HintBadge content={`${summary ? `已按 ${appliedScope} 汇总；净销量已扣除退货。` : "正在更新条件，当前范围的明细尚未就绪。"}快递费率来自最近一次“SKU累计”全量导入，其余金额与毛利来自订单明细。订单毛利为导入明细毛利字段合计（已扣费用分摊）；实际大毛利率 =（销售净额 − 货品成本）÷ 销售净额（不扣费用分摊），二者口径不同，请勿直接用订单毛利 ÷ 销售净额核算大毛利率。`} label="商品经营明细说明" /></div><span className="soft-tag">{multiCodeQueryCount > 1 ? `已查询 ${formatCount(multiCodeQueryCount)} 个规格代码 · ` : ""}显示 {formatCount(productItems.length)} / {summary ? formatCount(summary.pagination.total) : "—"}</span></div>
          <div className="filter-row product-filter-row" {...automatic.compositionHandlers}><div className="search-box compact product-multi-query">⌕ <textarea rows={1} maxLength={PRODUCT_SUMMARY_QUERY_MAX_LENGTH} value={text.draft} onChange={event => text.setDraft(event.target.value)} onKeyDown={event => confirmFilterText(event, { composing: automatic.isComposing(), onConfirm: () => applyFilters(text.draft) })} placeholder="输入或粘贴货品规格代码、名称或规格（空格、逗号或换行分隔，最多1000字符）" aria-label="搜索一个或多个货品规格代码、名称、品牌、供应商、规格或品类" /></div><button type="button" className="primary-button" onClick={() => applyFilters(text.draft)}>查询</button><div className="product-select-row"><fieldset disabled={!filterOptions} className="product-dependent-filters" aria-label="依赖数据的筛选"><legend>{filterOptions ? "销售范围筛选" : overviewError ? "筛选选项加载失败" : error && !overviewLoading ? "请先恢复明细快照" : "筛选选项正在加载"}</legend><MultiFilterSelect label="品类" allLabel="全部品类" ariaLabel="商品品类" maxSelections={PRODUCT_FILTER_LIMITS.categories} options={categories} selected={draft.categoryFilters} onChange={values => setDraft({ ...draft, categoryFilters: values })} /><MultiFilterSelect label="平台" allLabel="全部平台" ariaLabel="销售平台" maxSelections={PRODUCT_FILTER_LIMITS.platforms} options={platformOptions} selected={draft.platformFilters} onChange={changeDraftPlatforms} /><MultiFilterSelect label="店铺" allLabel="全部店铺" ariaLabel="销售店铺" maxSelections={PRODUCT_FILTER_LIMITS.shops} options={shopOptions} selected={draft.shopFilters} onChange={values => setDraft({ ...draft, shopFilters: values })} /></fieldset>{!userCannotViewCost && <SearchableMultiSelect className="filter-select" values={draft.marginFilters} onChange={values => setDraft({ ...draft, marginFilters: values as ProductMarginFilter[] })} ariaLabel="实际大毛利率区间" allLabel="全部毛利" searchPlaceholder="搜索毛利率区间" options={["低于38%", "38%-42%", "42%-46%", "46%以上", "暂无有效毛利率"].map((value) => ({ value, label: value }))} />}<SearchableSelect className="filter-select" value={effectiveSortBy} onChange={setSortBy} ariaLabel="排序方式" searchPlaceholder="搜索排序方式" options={sortOptions} /></div></div>
          <div className="product-filter-apply"><button type="button" className="secondary-button" onClick={resetFilters}>恢复默认</button><AutomaticFilterFeedback pending={pending} textPending={text.pending} composing={automatic.composing} /></div>
          <p className="product-kind-note">订单毛利为导入明细毛利字段合计（已扣费用分摊）；实际大毛利率 =（销售净额 − 货品成本）÷ 销售净额（不扣费用分摊），二者口径不同，请勿直接用订单毛利 ÷ 销售净额核算大毛利率。上方区间卡片按当前所选商品类型统计。{productKind === "combo" ? "组合装按套统计，金额为整套金额；未凑成套的单品同时列出，按件统计。子件单买恰好凑满配比也会被识别为组合装。" : "单品按件统计，按单一规格汇总该规格的全部订单，不扣除被组合装凑走的部分。"}数量不能与另一类型直接相加。按行筛选命中组合装时显示整套金额，明细合计可能高于相同筛选下的原始规格汇总。{userCannotViewCost ? "当前账号无成本查看权限，已隐藏货品成本、订单毛利（扣费用）与实际大毛利率（不扣费用）。" : ""}</p>
          <details className="product-kind-note"><summary>组合装计算口径</summary><p>优先按订单明细中的网店规格编码归集吉客云组合装（含仓库替换子件或少发赠品），未标注组合码时按同一店铺、渠道、网店订单号凑满当前配比；共用子件优先分给子件种类更多的组合装，再按组合装编号排序，子件只分配一次。同一订单（含跨期退货）发生部分子件退货时，金额与成本回冲原组合装，其中退回主设备子件同步扣减套数，只退底座/配件/赠品不减套数。组合装母件缺少货品档案时，自动沿用主设备子件的品类、品牌与供应商。此维度不显示“其余 N 个”合计行。</p><p>货品监控的组合装出库属于上限估计，会包含瓶颈子件单卖部分；组合装与子件同时监控时相加会重复计算。</p></details>
          {error && <div className="inventory-feedback inventory-feedback-error" role="alert"><div><strong>商品明细刷新失败</strong><p>{error}{summary ? " · 保留上次成功明细" : ""}</p></div><button className="row-action" disabled={loading} onClick={() => void loadSummary(!summary)}>重试明细</button></div>}
          {(loading || query.trim() !== debouncedProductQuery.trim()) && <p role="status" className="product-list-progress">{query.trim() !== debouncedProductQuery.trim() ? "搜索条件正在应用；当前显示上次成功范围。" : summary ? `正在更新明细；当前保留上次成功第 ${summary.pagination.page} 页（${productSortLabels[summary.sort.by]}）` : "正在加载当前范围的商品明细…"}</p>}
        {overviewError && <section className="inventory-feedback inventory-feedback-error" role="alert"><div><strong>毛利分布与筛选刷新失败</strong><p>{overviewError}{currentOverview ? " · 保留上次成功统计" : ""}</p></div><button className="row-action" disabled={!summary || loading || overviewLoading} onClick={() => void loadSummary(false, true)}>重试分布与筛选</button></section>}
<StableReadContent owner={viewOwner} identity={identity} pending={loading || !summary} complete={Boolean(summary)} error={Boolean(error)}>
          <div className="data-table-wrap data-refresh-region product-list-region" aria-busy={loading}><table className="data-table product-live-table"><thead><tr><th>{productKind === "combo" ? "货品 / 组合装代码 / 单品代码" : "货品 / 单品代码"}</th><th>品牌</th><th>供应商</th><th>品类</th><th>{rangeLabel}销量（{productKind === "combo" ? "套 / 件" : "件"}）</th><th>销售净额</th><th>均价 / 均成本</th><th>订单毛利（扣费用）</th><th>实际大毛利率（不扣费用）</th><th>退货率</th><th>快递费率</th><th>操作</th></tr></thead><tbody>
            {productItems.map((item) => { const loss = !userCannotViewCost && item.grossProfitCents < 0; const bigLoss = !userCannotViewCost && item.grossMarginRate !== null && item.grossMarginRate < 0; return <Fragment key={item.productCode}><tr><td><div className="product-cell"><span className="product-thumb gradient-thumb">{item.productName.slice(0, 1) || "货"}</span>{item.productKind === "combo" && <button type="button" className="product-combo-expand" aria-label={`${expandedCombos.includes(item.productCode) ? "收起" : "展开"}${item.productCode}组合装构成`} aria-expanded={expandedCombos.includes(item.productCode)} onClick={() => setExpandedCombos(current => current.includes(item.productCode) ? current.filter(code => code !== item.productCode) : [...current, item.productCode])}>{expandedCombos.includes(item.productCode) ? "−" : "+"}</button>}<span><strong title={item.productName}>{item.productName}</strong><small>{item.productKind === "combo" ? "组合装代码" : "单品代码"}：{item.productCode}{item.specification ? ` · ${item.specification}` : " · 默认规格"}</small></span></div></td><td><span className="product-dimension" title={item.brand || "品牌未同步"}>{item.brand || "—"}</span></td><td><span className="product-dimension" title={item.supplierName || "供应商未同步"}>{item.supplierName || "—"}</span></td><td><span className="soft-tag">{item.category}</span></td><td>{formatCount(item.netQuantity)} {item.productKind === "combo" ? "套" : "件"}</td><td><strong>{formatCurrencyFromCents(item.netSalesCents)}</strong></td><td><div className="product-money-pair"><strong>{item.averageSalePriceCents === null ? "—" : formatCurrencyFromCents(item.averageSalePriceCents)}</strong><small>成本 {userCannotViewCost ? "已隐藏" : item.averageCostCents === null ? "—" : formatCurrencyFromCents(item.averageCostCents)}</small></div></td><td className={userCannotViewCost ? "" : loss ? "red-text" : "green-text"}><strong>{userCannotViewCost ? "已隐藏" : formatCurrencyFromCents(item.grossProfitCents)}</strong></td><td>{userCannotViewCost ? <span className="product-margin">已隐藏</span> : <span className={`product-margin ${bigLoss ? "loss" : item.grossMarginRate !== null && item.grossMarginRate < 0.38 ? "low" : ""}`}>{item.grossMarginRate === null ? "—" : formatRate(item.grossMarginRate)}</span>}</td><td className={item.refundRate > 0.1 ? "orange-text" : ""}><strong>{formatRate(item.refundRate)}</strong></td><td className={item.shippingRate !== null && (item.shippingRate < 0 || item.shippingRate > 1) ? "orange-text" : ""}><strong>{item.shippingRate === null ? "—" : formatRate(item.shippingRate)}</strong></td><td><button className="row-action" onClick={() => openProductDetail(item.productCode)}>{item.productKind === "combo" ? "查看构成" : "详情"}</button></td></tr>{item.productKind === "combo" && expandedCombos.includes(item.productCode) && <tr className="product-component-row"><td colSpan={12}>{userCannotViewCost ? <ComboComponentsMaskedTable item={item} /> : <ProductComponentsTable item={item} />}</td></tr>}</Fragment>; })}
            {productItems.length === 0 && <tr><td colSpan={12}><div className="table-state">{!summary ? error ? "明细加载失败，请重试。" : "正在读取完整授权集合，明细就绪后显示…" : "没有符合当前筛选条件的商品。"}</div></td></tr>}
          </tbody></table></div>
          {summary && <footer className="jd-sku-pagination"><span>第 {summary.pagination.page} / {Math.max(1, summary.pagination.totalPages)} 页</span><div><button type="button" className="row-action" disabled={loading || summary.pagination.page <= 1} onClick={() => changeProductPage(Math.max(1, summary.pagination.page - 1))}>上一页</button><button type="button" className="row-action" disabled={loading || summary.pagination.page >= Math.max(1, summary.pagination.totalPages)} onClick={() => changeProductPage(summary.pagination.page + 1)}>下一页</button></div></footer>}
          </StableReadContent>
        </section>
      </> : detailOpen && selectedDetailItem?.productKind === "combo" ? summary?.items.some(item => item.productCode === detailProductCode) ? <ComboDetailView item={selectedDetailItem} onBack={() => setDetailOpen(false)} hideCost={userCannotViewCost} /> : <section className="panel data-state"><button type="button" className="product-detail-back" onClick={() => setDetailOpen(false)}>← 返回商品经营</button><p>{summary ? "当前范围没有该组合装的推断结果，请返回重新选择。" : error || "正在更新当前范围的组合装构成…"}</p></section> : detailOpen && selectedDetailItem ? <ProductDetailView item={selectedDetailItem} detail={productDetail} loading={!!detailStartDate && !!detailEndDate && (detailBusy || (!productDetail && !currentDetailError))} error={currentDetailError} waitingForSummary={!summary} emptyRange={!!summary && (!detailStartDate || !detailEndDate)} rangeLabel={rangeLabel} onBack={() => setDetailOpen(false)} onRetry={() => summary ? void loadProductDetail() : void loadSummary(true)} hideCost={userCannotViewCost} /> : !summary ? <section className="panel data-state" role="status">{error || "正在准备毛利测算的商品数据…"}</section> : <>
        {userCannotViewCost && <section className="panel" role="note" style={{ marginBottom: 12 }}>当前账号无成本查看权限，已隐藏历史均成本、订单毛利（扣费用）与实际大毛利率（不扣费用）；测算器不会带入真实历史成本，仅支持手动输入模拟单位成本试算。</section>}
        <section className="product-calculator-grid data-refresh-region" aria-busy={loading}>
          <article className="panel calculator-input-panel"><SectionHeader title="毛利测算" note={userCannotViewCost ? "已隐藏真实历史成本，仅带入均价与费用率；可手动输入模拟成本试算" : "默认带入所选商品近期开单均价、历史均成本与费用率；缺少历史依据时留空提示，绝不静默按 0 计算"} /><div className="calculator-fields"><label><span>选择商品</span><SearchableSelect value={selectedCode} onChange={setSelectedCode} ariaLabel="选择用于测算的商品" searchPlaceholder="搜索商品名称或规格代码" options={summary.items.map((item) => ({ value: item.productCode, label: `${item.productName} · ${item.productCode}`, searchText: `${item.productName} ${item.productCode} ${item.specification}` }))} /></label><label><span>预计成交价（元）</span><input type="text" inputMode="decimal" placeholder="请输入预计成交价" value={calculatorDraft.salePrice} onChange={(event) => updateCalculator("salePrice", event.target.value)} />{salePriceHint && <small style={{ display: "block", marginTop: 4, fontSize: 12, color: "#9c7028" }}>{salePriceHint}</small>}</label><label><span>{userCannotViewCost ? "模拟单位成本（元）" : "单位成本（元）"}</span><input type="text" inputMode="decimal" placeholder={userCannotViewCost ? "请手动输入模拟成本" : "缺历史均成本时请手动输入"} value={calculatorDraft.unitCost} onChange={(event) => updateCalculator("unitCost", event.target.value)} />{unitCostHint && <small style={{ display: "block", marginTop: 4, fontSize: 12, color: "#9c7028" }}>{unitCostHint}</small>}</label><label><span>平台综合费率（%）</span><input type="text" inputMode="decimal" placeholder="缺历史费率时请手动输入" value={calculatorDraft.feeRate} onChange={(event) => updateCalculator("feeRate", event.target.value)} />{feeRateHint && <small style={{ display: "block", marginTop: 4, fontSize: 12, color: "#9c7028" }}>{feeRateHint}</small>}</label><label><span>单件促销/履约成本（元）</span><input type="text" inputMode="decimal" placeholder="无此项成本可填 0" value={calculatorDraft.promotionCost} onChange={(event) => updateCalculator("promotionCost", event.target.value)} />{promotionCostHint && <small style={{ display: "block", marginTop: 4, fontSize: 12, color: "#9c7028" }}>{promotionCostHint}</small>}</label></div><div className="calculator-source"><Dot tone="blue" /><span>{!selectedProduct ? "请选择商品" : userCannotViewCost ? `${selectedProduct.productName} · 当前账号无成本查看权限，已隐藏历史均成本、订单毛利（扣费用）与实际大毛利率（不扣费用）` : `${selectedProduct.productName} · 最近实际大毛利率（不扣费用） ${selectedProduct.grossMarginRate === null ? "—" : formatRate(selectedProduct.grossMarginRate)} · 订单毛利（扣费用） ${formatCurrencyFromCents(selectedProduct.grossProfitCents)}`}</span></div></article>
          <article className="panel calculator-result-panel"><SectionHeader title="预计单件收益" note="成交价 − 单位成本 − 平台费 − 促销/履约成本" /><div className="calculator-result"><div><span>预计单件毛利</span><strong className={estimatedProfit === null ? "" : estimatedProfit < 0 ? "red-text" : "green-text"}>{estimatedProfit === null ? "—" : formatCurrency(estimatedProfit)}</strong></div><div><span>预计毛利率</span><strong className={estimatedMargin === null ? "" : estimatedMargin < 0 ? "red-text" : "green-text"}>{estimatedMargin === null ? "—" : formatRate(estimatedMargin)}</strong></div><div><span>预计平台费用</span><strong>{estimatedFee === null ? "—" : formatCurrency(estimatedFee)}</strong></div></div><div className={`calculator-decision ${calculatorDecision.tone}`}><strong>{calculatorDecision.title}</strong><p>{calculatorDecision.description}</p></div></article>
        </section>
        <section className="panel product-reference-panel data-refresh-region" aria-busy={loading}><SectionHeader title="实际经营参考" note="订单毛利为导入明细毛利字段合计（已扣费用分摊）；实际大毛利率 =（销售净额 − 货品成本）÷ 销售净额（不扣费用分摊），二者口径不同" /><div className="product-reference-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(160px, 1fr))" }}><div><span>{rangeLabel}销售净额</span><strong>{selectedProduct ? formatCurrencyFromCents(selectedProduct.netSalesCents) : "—"}</strong></div><div><span>{rangeLabel}订单毛利（扣费用）</span><strong className={!userCannotViewCost && selectedProduct && selectedProduct.grossProfitCents < 0 ? "red-text" : !userCannotViewCost && selectedProduct ? "green-text" : ""}>{userCannotViewCost ? "已隐藏" : selectedProduct ? formatCurrencyFromCents(selectedProduct.grossProfitCents) : "—"}</strong></div><div><span>{rangeLabel}实际大毛利率（不扣费用）</span><strong>{userCannotViewCost ? "已隐藏" : !selectedProduct || selectedProduct.grossMarginRate === null ? "—" : formatRate(selectedProduct.grossMarginRate)}</strong></div><div><span>实际平台费用率</span><strong>{selectedProduct?.observedFeeRate === null || !selectedProduct ? "—" : formatRate(selectedProduct.observedFeeRate)}</strong></div><div><span>当前可用库存</span><strong>{selectedProduct?.availableQuantity === null || !selectedProduct ? "未同步" : `${formatCount(selectedProduct.availableQuantity)} 件`}</strong></div></div></section>
      </>}
    </>
  );
}
