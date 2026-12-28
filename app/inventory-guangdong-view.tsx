"use client";

import { useAiPageDetails } from "./ai-page-context-provider";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import InventoryFilterBar, { type InventorySharedFilters } from "./inventory-filter-bar";
import { formatCount, formatRate, useDebouncedValue } from "./module-view-shared";
import type {
  GuangdongCategoryRules,
  GuangdongIdentity,
  GuangdongItem,
  GuangdongMonitor,
  GuangdongPreview,
  GuangdongSelfOperated,
  GuangdongStatusTagCode,
  GuangdongTagDistributionItem,
  GuangdongWatchInputRow,
  GuangdongWatchRow,
} from "@/lib/inventory/guangdong-contract";
import styles from "./inventory-guangdong.module.css";

import { StableReadContent } from "./ui/stable-read-content";
import { HintBadge, HoverTip } from "./ui/hover-tip";
import Dialog from "./ui/dialog";
import InventoryRegionNotice from "./inventory-region-notice";
import { readInventoryRegions, mergeInventoryRegion, type InventoryRegionState, type InventoryReadSection } from "@/lib/inventory/read-regions";

const BASE = "/api/inventory/guangdong-monitor";
type Watchlist = { version: string; items: Array<GuangdongWatchRow & GuangdongIdentity> };
type Cycles = { version: string; items: Array<{ supplier: string; leadDays: number | null; bufferDays: number }> };
type ColumnPreset = "all" | "core" | "channels";
type TableDensity = "standard" | "compact";

const numberText = (value: number | null) => value === null ? "—" : formatCount(value);
const daysText = (value: number | null) => value === null ? "—" : `${value.toFixed(1)} 天`;
const riskOptions = [
  ["no_stock", "无库存可用"],
  ["urgent", "紧急补货"],
  ["warning", "补货预警"],
  ["unknown", "积压风险"],
  ["stale", "低周转"],
  ["healthy", "库存健康"],
] as const;

const STATUS_TAG_META: ReadonlyArray<{
  code: GuangdongStatusTagCode;
  tag: string;
  label: string;
  shortLabel: string;
  hint: string;
}> = [
  { code: "no_stock", tag: "缺", label: "无库存可用", shortLabel: "无库存", hint: "广东仓可用库存 ≤ 0 且未在备货跟进中" },
  { code: "urgent", tag: "紧急", label: "紧急补货", shortLabel: "紧急补货", hint: "销售周转 ≤ 生产周期且未在备货跟进中" },
  { code: "followup", tag: "跟进", label: "已备货跟进（缺货）", shortLabel: "已备货缺货", hint: "已下备货计划但广东仓仍处于缺货/紧缺状态（每日定时监控自动剔除）" },
  { code: "warning", tag: "预警", label: "补货预警", shortLabel: "补货预警", hint: "销售周转低于生产周期与安全天数之和" },
  { code: "stale", tag: "低周转", label: "低周转", shortLabel: ">180天", hint: "库存周转严格大于 180 天" },
  { code: "unknown", tag: "积压", label: "积压风险", shortLabel: "积压风险", hint: "近 30 日无正向出库、销量未匹配或周期缺失" },
  { code: "healthy", tag: "", label: "库存健康", shortLabel: "库存健康", hint: "可售天数充足，库存状态健康" },
];

const STATUS_TAG_MAP = new Map(STATUS_TAG_META.map((item) => [item.code, item]));
const VALID_TAG_CODES = new Set<string>(STATUS_TAG_META.map((item) => item.code));

function resolveItemTagCode(item: GuangdongItem): GuangdongStatusTagCode {
  if (item.statusTagCode && VALID_TAG_CODES.has(item.statusTagCode)) {
    return item.statusTagCode;
  }
  const isShort = (item.availableQuantity !== null && item.availableQuantity <= 0)
    || item.autoRisk === "no_stock"
    || item.autoRisk === "urgent"
    || item.autoRisk === "warning"
    || item.risk === "no_stock"
    || item.risk === "urgent"
    || item.risk === "warning";
  if ((item.replenished || item.riskSource === "备货跟进") && isShort) {
    return "followup";
  }
  return item.risk;
}

function resolveItemTagText(item: GuangdongItem): string {
  if (typeof item.statusTag === "string") return item.statusTag;
  return STATUS_TAG_MAP.get(resolveItemTagCode(item))?.tag ?? "";
}

function buildFallbackTagDistribution(data: GuangdongMonitor): GuangdongTagDistributionItem[] {
  if (Array.isArray(data.tagDistribution) && data.tagDistribution.length > 0) {
    return data.tagDistribution;
  }
  const total = data.distribution.reduce((sum, row) => sum + row.itemCount, 0);
  const byRisk = new Map(data.distribution.map((row) => [row.risk, row.itemCount]));
  return STATUS_TAG_META.map((meta) => {
    const count = meta.code === "followup" ? 0 : (byRisk.get(meta.code) ?? 0);
    return {
      code: meta.code,
      tag: meta.tag,
      label: meta.label,
      itemCount: count,
      itemRate: total > 0 ? count / total : 0,
    };
  });
}

function selfOperatedHint(value: GuangdongSelfOperated | undefined) {
  const caliber = "京东自营库存为自营仓可用库存，在途为采购未到货，出库为自营仓近 7 / 14 / 30 日出库。广东仓发往自营的补货已计入广东仓出库，所以自营不计入汇总，也不参与风险判定。";
  if (!value?.businessDate) return `${caliber}目前没有可用的自营报表。`;
  if (!value.mappingDate) return `${caliber}吉客云网店商品对应表暂不可用，自营数据未能对应到型号。`;
  const unmatched = value.unmatchedSkus.slice(0, 5).map((row) => `${row.goodsCode}（库存 ${numberText(row.selfOperatedStockQuantity)}，30 日出库 ${numberText(row.selfOperatedOutbound30dQuantity)}）`).join("、");
  return `${caliber}自营共 ${value.skuCount} 个商品，${value.linkedSkuCount} 个对应到本清单型号${value.unmatchedSkuCount ? `；${value.unmatchedSkuCount} 个在吉客云网店商品中未匹配货品编码：${unmatched}${value.unmatchedSkuCount > 5 ? " 等" : ""}，在吉客云完成匹配后自动显示。` : "。"}`;
}

async function jsonRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(BASE + path, { cache: "no-store", ...init });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "广东监控请求失败");
  return data as T;
}
const jsonBody = (value: unknown, method = "POST") => ({ method, headers: { "content-type": "application/json" }, body: JSON.stringify(value) });

export default function GuangdongInventoryView({ identity, canManage, filters, onFiltersChange, onAskAi, onCreatePlan, planActionId = "", planSaving = false, refreshKey = 0 }: {
  onCreatePlan?: (productCode: string) => void; planActionId?: string; planSaving?: boolean; refreshKey?: number;
  identity?: unknown; canManage: boolean; filters: InventorySharedFilters; onFiltersChange: (value: InventorySharedFilters) => void; onAskAi: (prompt: string) => void;
}) {
  const [dataState, setDataState] = useState<InventoryRegionState<GuangdongMonitor> | null>(null);
  const [regionErrors, setRegionErrors] = useState<Partial<Record<InventoryReadSection, string>>>({});
  const [retrySection, setRetrySection] = useState<{ query: string; section: InventoryReadSection } | undefined>(undefined);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [risk, setRisk] = useState(() => {
    if (typeof window === "undefined") return "";
    const raw = new URL(window.location.href).searchParams.get("inventoryGuangdongRisk") || "";
    return VALID_TAG_CODES.has(raw) ? raw : "";
  });
  const [columnPreset, setColumnPreset] = useState<ColumnPreset>("all");
  const [density, setDensity] = useState<TableDensity>("standard");
  const [pageState, setPageState] = useState({ scope: "", page: 1 });
  const [panel, setPanel] = useState<"watchlist" | "suppliers" | "category_rules" | null>(null);
  const [list, setList] = useState<Watchlist | null>(null);
  const [cycles, setCycles] = useState<Cycles | null>(null);
  const [categoryRules, setCategoryRules] = useState<GuangdongCategoryRules | null>(null);
  const [ruleDraft, setRuleDraft] = useState<string[]>([]);
  const [ruleSearch, setRuleSearch] = useState("");
  const [customCategory, setCustomCategory] = useState("");
  const [paste, setPaste] = useState("");
  const [preview, setPreview] = useState<GuangdongPreview | null>(null);
  const [source, setSource] = useState({ name: "页面维护", rawHash: "" });
  const [productQuery, setProductQuery] = useState("");
  const [products, setProducts] = useState<GuangdongIdentity[]>([]);
  const [listQuery, setListQuery] = useState("");
  const [listPage, setListPage] = useState(1);
  const [editing, setEditing] = useState<GuangdongItem | null>(null);
  const [editingVersion, setEditingVersion] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const regionRef = useRef(dataState);
  useEffect(() => { regionRef.current = dataState; }, [dataState]);
  const generation = useRef(0);
  const managementGeneration = useRef(0);
  const searchGeneration = useRef(0);
  const productSearch = useDebouncedValue(filters.productQuery, 250);
  useAiPageDetails("inventory", {
    period: null,
    filters: { dataset: "inventory_guangdong", query: productSearch.trim(), warehouses: ["广东仓"], brands: filters.brands, categories: filters.categories, suppliers: filters.suppliers, risk },
  });

  const params = new URLSearchParams();
  if (productSearch.trim()) params.set("q", productSearch.trim());
  filters.brands.forEach((value) => params.append("brand", value));
  filters.categories.forEach((value) => params.append("category", value));
  filters.suppliers.forEach((value) => params.append("supplier", value));
  if (risk) params.set("tag", risk);
  const scope = params.toString();
  const page = pageState.scope === scope ? pageState.page : 1;
  params.set("page", String(page));
  const query = params.toString();
  const data = filters.productQuery.trim() === productSearch.trim() && dataState?.key === query ? dataState.value : null;

  useEffect(() => {
    const controller = new AbortController(); const id = ++generation.current;
    const timer = window.setTimeout(() => {
      setLoading(true); setError("");
      setRegionErrors(current => retrySection?.query === query ? { ...current, [retrySection.section]: "" } : {});
      void readInventoryRegions<GuangdongMonitor>(`${BASE}?${query}`, {
        signal: controller.signal, section: retrySection?.query === query ? retrySection.section : undefined, previous: regionRef.current?.key === query ? regionRef.current : null,
        validate: value => { if (!Array.isArray(value.items) || !Array.isArray(value.distribution) || !value.metrics || !value.sync) throw new Error("广东监控响应格式不完整"); },
        onData: value => { if (id === generation.current && !controller.signal.aborted) { setDataState(previous => mergeInventoryRegion(previous, query, value)); setRegionErrors(current => ({ ...current, [value.readSection]: "" })); } },
        onError: (section, message) => { if (id === generation.current && !controller.signal.aborted) setRegionErrors(current => ({ ...current, [section]: message })); },
        onReset: () => { if (id === generation.current && !controller.signal.aborted) setDataState(null); },
      }).finally(() => { if (!controller.signal.aborted && id === generation.current) setLoading(false); });
    }, 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [query, refresh, refreshKey, retrySection]);
  useEffect(() => {
    const restore = () => {
      const raw = new URL(window.location.href).searchParams.get("inventoryGuangdongRisk") || "";
      setRisk(VALID_TAG_CODES.has(raw) ? raw : "");
    };
    window.addEventListener("popstate", restore); return () => window.removeEventListener("popstate", restore);
  }, []);
  const changeRisk = (value: string) => {
    setRisk(value); const url = new URL(window.location.href);
    if (value) url.searchParams.set("inventoryGuangdongRisk", value); else url.searchParams.delete("inventoryGuangdongRisk");
    window.history.replaceState(window.history.state, "", url);
  };
  const run = async (operation: () => Promise<void>) => {
    setBusy(true); setError(""); setNotice("");
    try { await operation(); } catch (err) { setError(err instanceof Error ? err.message : "操作失败"); }
    finally { setBusy(false); }
  };
  const loadManagement = useCallback(async (next: "watchlist" | "suppliers" | "category_rules") => {
    const id = ++managementGeneration.current;
    if (next === "watchlist") {
      const result = await jsonRequest<Watchlist>("/watchlist");
      if (id === managementGeneration.current) setList(result);
    } else if (next === "suppliers") {
      const result = await jsonRequest<Cycles>("/suppliers");
      if (id === managementGeneration.current) setCycles(result);
    } else {
      const result = await jsonRequest<GuangdongCategoryRules>("/category-rules");
      if (id === managementGeneration.current) {
        setCategoryRules(result);
        setRuleDraft(result.supplementCategories);
      }
    }
  }, []);
  const openPanel = (next: "watchlist" | "suppliers" | "category_rules") => {
    setPanel(next); setPreview(null);
    void run(() => loadManagement(next));
  };
  const closePanel = () => {
    setPanel(null);
    managementGeneration.current++;
  };
  const prepare = async (rows: GuangdongWatchInputRow[], name = "页面维护", rawHash = "") => {
    setPreview(null);
    setPreview(await jsonRequest<GuangdongPreview>("/preview", jsonBody({ rows })));
    setSource({ name, rawHash });
  };
  const toggleDraftCategory = (category: string) => {
    setRuleDraft((current) => current.includes(category) ? current.filter((item) => item !== category) : [...current, category].sort());
  };
  const addCustomCategory = () => {
    const value = customCategory.trim();
    if (!value) return;
    if (value.length > 120) { setError("品类名称不能超过120字"); return; }
    setRuleDraft((current) => current.includes(value) ? current : [...current, value].sort());
    setCustomCategory("");
  };
  const saveCategoryRules = () => void run(async () => {
    if (!categoryRules) return;
    const pending = customCategory.trim();
    if (pending.length > 120) throw new Error("品类名称不能超过120字");
    const nextCategories = pending && !ruleDraft.includes(pending)
      ? [...ruleDraft, pending].sort()
      : ruleDraft;
    if (pending) {
      setRuleDraft(nextCategories);
      setCustomCategory("");
    }
    const result = await jsonRequest<{ status: string }>("/category-rules", jsonBody({
      action: "category_rules",
      supplementCategories: nextCategories,
      version: categoryRules.version,
    }, "PATCH"));
    setNotice(result.status === "unchanged" ? "补充品类规则未变化，已核验一致。" : "补充品类规则已保存并回查。");
    await loadManagement("category_rules");
    setRetrySection(undefined);
    setRefresh((value) => value + 1);
  });
  const commit = () => void run(async () => {
    if (!preview?.valid) return;
    const result = await jsonRequest<{ status: string }>("/import", jsonBody({ action: "import", rows: preview.items.map(({ productCode, active, notes }) => ({ productCode, active, notes })), version: preview.version, contentHash: preview.contentHash, source: source.name, rawHash: source.rawHash }));
    setPreview(null); setNotice(result.status === "unchanged" ? "清单内容未变化，已核验一致。" : "监控清单已保存并回查。");
    await loadManagement("watchlist"); setRetrySection(undefined); setRefresh((value) => value + 1);
  });
  const download = (kind: "template" | "watchlist" | "monitor") => void run(async () => {
    let path = "/template";
    if (kind !== "template") {
      const token = kind === "watchlist" ? (list ?? await jsonRequest<Watchlist>("/watchlist")).version : data?.version;
      if (!token) throw new Error("请先刷新监控数据");
      const exportParams = new URLSearchParams(kind === "monitor" ? query : "");
      exportParams.set("kind", kind); exportParams.set("version", token);
      path = `/export?${exportParams}`;
    }
    const response = await fetch(BASE + path);
    if (!response.ok) throw new Error((await response.json()).error || "导出失败");
    const url = URL.createObjectURL(await response.blob()); const link = document.createElement("a");
    link.href = url; link.download = kind === "template" ? "广东监控清单模板.xlsx" : kind === "watchlist" ? "广东监控清单.xlsx" : "广东入仓监控.xlsx";
    link.click(); window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  const visibleList = (list?.items ?? []).filter((row) => `${row.productCode} ${row.productName}`.toLowerCase().includes(listQuery.toLowerCase()));
  const ruleOptions = Array.from(new Set([...(categoryRules?.availableCategories ?? []), ...ruleDraft])).sort();
  const visibleRuleOptions = ruleOptions.filter((value) => !ruleSearch.trim() || value.toLowerCase().includes(ruleSearch.trim().toLowerCase()));
  const activeSupplementCategories = data?.categoryRules?.supplementCategories ?? [];
  const tagDistribution = useMemo(() => (data ? buildFallbackTagDistribution(data) : []), [data]);
  const totalScopedCount = useMemo(() => tagDistribution.reduce((sum, row) => sum + row.itemCount, 0), [tagDistribution]);
  const activeTagMeta = risk ? STATUS_TAG_MAP.get(risk as GuangdongStatusTagCode) : undefined;

  const showOwnerCols = columnPreset === "all" || columnPreset === "core";
  const showChannelCols = columnPreset === "all" || columnPreset === "channels";
  const showPlanCols = columnPreset === "all" || columnPreset === "core";
  const visibleColCount = 2 // 商品, 规格编码
    + (showOwnerCols ? 3 : 0) // 供应商, 运营负责人, 采购负责人
    + 3 // 库存/在途, 7/15/30日出库, 销售周转/库龄
    + (showChannelCols ? 5 : 0) // 天猫, 京东, 京东自营, 库存汇总, 销量汇总
    + (showPlanCols ? 3 : 0) // 生产周期, 建议下单, 备货数量/剩余
    + 2; // 风险及原因, 操作

  const saveItem = (form: HTMLFormElement) => void run(async () => {
    if (!editing || !editingVersion) return;
    const values = new FormData(form);
    const leadText = String(values.get("lead") ?? "").trim();
    const bufferText = String(values.get("buffer") ?? "").trim();
    const riskText = String(values.get("risk") ?? "").trim();
    const riskReason = String(values.get("riskReason") ?? "").trim();
    if (!!leadText !== !!bufferText) throw new Error("生产周期和安全天数必须同时填写或同时留空");
    if (!!riskText !== !!riskReason) throw new Error("手工风险和原因说明必须同时填写或同时留空");
    await jsonRequest("/items", jsonBody({
      action: "item", productCode: editing.productCode,
      leadDays: leadText ? Number(leadText) : null, bufferDays: bufferText ? Number(bufferText) : null,
      operatorName: String(values.get("operatorName") ?? ""), buyer: String(values.get("buyer") ?? ""),
      risk: riskText, riskReason,
      version: editingVersion,
    }, "PATCH"));
    setEditing(null); setNotice("型号设置已保存并回查。"); setRetrySection(undefined); setRefresh((value) => value + 1);
  });

  const panelTitle = panel === "watchlist" ? "监控清单管理" : panel === "category_rules" ? "补充品类规则配置" : "供应商备货周期";

  return <div className={styles.root}>
    <section className={`inventory-sync-bar ${styles.commandHeader}`}>
      <div className={styles.titleBlock}>
        <div className={styles.titleRow}>
          <h2>广东入仓库存监控</h2>
          <span className={styles.warehouseChip}>固定：广东仓</span>
          {data && <span className={styles.countChip}>启用 {data.watchCount} 型号</span>}
        </div>
        <div className={styles.syncMeta}>
          <span>库存快照 <b>{data?.sync.inventoryAsOf ?? "—"}</b></span>
          <span>库龄快照 <b>{data?.sync.inventoryAgeAsOf ?? "—"}</b></span>
          <span>销售截至 <b>{data?.sync.salesThrough ?? "—"}</b></span>
          <span>京东自营 <b>{data?.selfOperated?.businessDate ?? "—"}</b></span>
        </div>
      </div>
      <div className={styles.headerActionGroups}>
        <div className={styles.configGroup} role="group" aria-label="监控配置入口">
          <HoverTip content="维护纳入广东仓监控的货品清单，支持搜索添加、Excel 导入及批量粘贴（支持吉客云编码或吉客云名称）">
            <button type="button" className={`${styles.groupButton} ${panel === "watchlist" ? styles.groupButtonActive : ""}`} disabled={busy} onClick={() => openPanel("watchlist")}>
              监控清单{data ? <em className={styles.btnBadge}>{data.watchCount}</em> : null}
            </button>
          </HoverTip>
          <HoverTip content="配置补充品类规则：顶部按品牌筛选（如志高）时，监控清单中属于所配置品类的型号（如滤芯、配件）即使品牌为空或非所选品牌，也会一并展示">
            <button type="button" className={`${styles.groupButton} ${panel === "category_rules" ? styles.groupButtonActive : ""}`} disabled={busy} onClick={() => openPanel("category_rules")}>
              品类规则{activeSupplementCategories.length > 0 ? <em className={styles.btnBadge}>{activeSupplementCategories.length}</em> : null}
            </button>
          </HoverTip>
          <HoverTip content="填写从下单到可用入库的完整生产周期；同一供应商共用设置，安全天数默认 7 天">
            <button type="button" className={`${styles.groupButton} ${panel === "suppliers" ? styles.groupButtonActive : ""}`} disabled={busy} onClick={() => openPanel("suppliers")}>
              供应商备货周期
            </button>
          </HoverTip>
        </div>
        <div className={styles.utilityGroup}>
          <HoverTip content="重新拉取广东仓库存、销量及备货跟进状态">
            <button type="button" className={`secondary-button ${styles.utilityBtn}`} disabled={busy || loading} onClick={() => { setRetrySection(undefined); setRefresh((value) => value + 1); }}>
              {loading ? "刷新中…" : "刷新"}
            </button>
          </HoverTip>
          <HoverTip content="带着当前筛选范围向 AI 助理咨询广东仓风险分析（只读，不自动建单）">
            <button type="button" className={styles.aiButton} onClick={() => onAskAi(`请使用广东入仓监控只读工具分析当前风险。货品搜索：${filters.productQuery || "全部"}；品牌：${filters.brands.join("、") || "全部"}；品类：${filters.categories.join("、") || "全部"}；供应商：${filters.suppliers.join("、") || "全部"}；状态：${activeTagMeta?.label || risk || "全部"}。不要创建备货计划。`)}>
              ✦ 问问 AI 助理
            </button>
          </HoverTip>
        </div>
      </div>
    </section>

    {error && <div className="inventory-feedback inventory-feedback-error" role="alert">{error}<button className="row-action" onClick={() => { setRetrySection(undefined); setRefresh((value) => value + 1); }}>重新读取</button></div>}
    {notice && <div className={styles.noticeBar} role="status"><span>{notice}</span><button type="button" className={styles.noticeClose} aria-label="关闭提示" onClick={() => setNotice("")}>×</button></div>}

    <InventoryFilterBar
      activeTab="guangdong"
      filters={filters}
      onChange={onFiltersChange}
      updating={loading}
      extraFilterActive={Boolean(risk)}
      onResetExtra={() => changeRisk("")}
      options={{ warehouses: ["广东仓"], brands: data?.filters.brands ?? [], categories: data?.filters.categories ?? [], suppliers: data?.filters.suppliers ?? [], ageBuckets: [] }}
    />

    {filters.brands.length > 0 && activeSupplementCategories.length > 0 && (
      <div className={styles.ruleBanner} role="status">
        <span>已启用补充品类规则：<strong>{activeSupplementCategories.join("、")}</strong>（当前按品牌筛选时额外纳入 <strong>{data?.categoryRules?.appliedCount ?? 0}</strong> 个非所选品牌/无品牌型号）</span>
        <button type="button" className="row-action" disabled={busy} onClick={() => openPanel("category_rules")}>调整品类规则</button>
      </div>
    )}

    <StableReadContent notice={false} preserveViewport={false} owner="guangdong" identity={identity} pending={loading || !data || !dataState?.summary || !dataState?.detail} complete={Boolean(data && dataState?.summary && dataState?.detail)} error={Boolean(error || Object.values(regionErrors).some(Boolean))}>
      <InventoryRegionNotice summary={Boolean(data && dataState?.summary)} detail={Boolean(data && dataState?.detail)} errors={regionErrors} onRetry={section => { setRetrySection({ query, section }); setRefresh(v => v + 1); }} />
      {data?.sync.inventoryStale && <p className={styles.warning}>库存快照待更新：风险与建议下单日期是基于所示快照的估算。</p>}
      {!data && !error && <section className="panel data-state" role="status">正在读取广东仓监控数据…</section>}
    </StableReadContent>

    <StableReadContent owner="guangdong" identity={identity} pending={loading || !data || !dataState?.summary || !dataState?.detail} complete={Boolean(data && dataState?.summary && dataState?.detail)} error={Boolean(error || Object.values(regionErrors).some(Boolean))}>
      {data && <>
        {data.watchCount === 0 ? (
          <section className="panel data-state">
            <h3>还没有启用的监控型号</h3>
            <p>添加吉客云货品编码或名称后，将自动关联广东仓库存、出库和供应商。</p>
            <button className="primary-button" onClick={() => openPanel("watchlist")}>{canManage ? "添加或导入监控型号" : "查看监控清单"}</button>
          </section>
        ) : <>
          <section hidden={!dataState?.summary} style={dataState?.summary ? undefined : { display: "none" }} className={`panel ${styles.healthPanel}`}>
            <div className={styles.statusHeader}>
              <div className="title-with-hint">
                <h3>风险库存健康分布</h3>
                <HintBadge content={`按 缺 → 紧急 → 跟进 → 预警 → 低周转 → 积压 → 健康 顺序排列；点击状态标签筛选明细。生产周期包含下单至可用入库，安全天数默认 7 天。每日定时发送的广东仓监控会自动剔除已备货（含跟进中）商品。当前缺库存记录 ${data.metrics.missingStockCount} 个型号。`} label="风险库存健康分布说明" />
              </div>
              <div className={styles.statusHeaderRight}>
                <span className={styles.orderHint}>排序：缺 → 紧急 → 跟进 → 预警 → 低周转 → 积压 → 健康</span>
                <HoverTip content="清空当前状态筛选，展示全部监控型号">
                  <button type="button" className="row-action" disabled={!risk} onClick={() => changeRisk("")}>全部风险</button>
                </HoverTip>
              </div>
            </div>
            <div className={styles.statusStrip} role="tablist" aria-label="广东仓状态快捷筛选">
              <button
                type="button"
                aria-pressed={!risk}
                className={`${styles.statusPill} ${styles.status_all}`}
                onClick={() => changeRisk("")}
              >
                <span className={styles.statusPillTop}>
                  <strong>全部</strong>
                </span>
                <span className={styles.statusPillMetric}>
                  <b>{totalScopedCount}</b>
                  <small>100%</small>
                </span>
                <span className={styles.statusBarTrack}><i style={{ width: "100%" }} /></span>
              </button>
              {tagDistribution.map((item) => {
                const meta = STATUS_TAG_MAP.get(item.code);
                const pressed = risk === item.code;
                return (
                  <HoverTip key={item.code} content={meta?.hint ?? item.label} className={styles.statusPillTip}>
                    <button
                      type="button"
                      aria-pressed={pressed}
                      className={`${styles.statusPill} ${styles[`status_${item.code}`]}`}
                      onClick={() => changeRisk(pressed ? "" : item.code)}
                    >
                      <span className={styles.statusPillTop}>
                        {item.tag ? <span className={`${styles.tagBadge} ${styles[`tag_${item.code}`]}`}>{item.tag}</span> : <span className={styles.healthyDot} />}
                        <strong>{meta?.shortLabel ?? item.label}</strong>
                      </span>
                      <span className={styles.statusPillMetric}>
                        <b>{item.itemCount}</b>
                        <small>{formatRate(item.itemRate)}</small>
                      </span>
                      <span className={styles.statusBarTrack}><i style={{ width: `${Math.min(100, item.itemRate * 100).toFixed(1)}%` }} /></span>
                    </button>
                  </HoverTip>
                );
              })}
            </div>
          </section>

          <section hidden={!dataState?.detail} style={dataState?.detail ? undefined : { display: "none" }} className="panel table-panel">
            <div className={styles.tableToolbar}>
              <div className={styles.tableToolbarLeft}>
                <div className="title-with-hint">
                  <h3>广东入仓型号明细</h3>
                  <HintBadge content={selfOperatedHint(data.selfOperated)} label="京东自营数据说明" />
                </div>
                <span className={styles.tableCount}>{data.pagination.total} 条 · 第 {page} / {Math.max(1, data.pagination.totalPages)} 页</span>
                {activeTagMeta && (
                  <button type="button" className={styles.activeFilterChip} onClick={() => changeRisk("")} title="点击清除状态筛选">
                    状态：{activeTagMeta.tag || activeTagMeta.shortLabel} <span>×</span>
                  </button>
                )}
              </div>
              <div className={styles.tableToolbarRight}>
                <div className={styles.segmentedControl} role="group" aria-label="列视图预设">
                  <button type="button" aria-pressed={columnPreset === "all"} className={columnPreset === "all" ? styles.segmentActive : ""} onClick={() => setColumnPreset("all")}>全部列</button>
                  <button type="button" aria-pressed={columnPreset === "core"} className={columnPreset === "core" ? styles.segmentActive : ""} onClick={() => setColumnPreset("core")}>核心补货</button>
                  <button type="button" aria-pressed={columnPreset === "channels"} className={columnPreset === "channels" ? styles.segmentActive : ""} onClick={() => setColumnPreset("channels")}>多仓对照</button>
                </div>
                <div className={styles.segmentedControl} role="group" aria-label="表格行距">
                  <button type="button" aria-pressed={density === "standard"} className={density === "standard" ? styles.segmentActive : ""} onClick={() => setDensity("standard")}>标准</button>
                  <button type="button" aria-pressed={density === "compact"} className={density === "compact" ? styles.segmentActive : ""} onClick={() => setDensity("compact")}>紧凑</button>
                </div>
                <div className={styles.inlinePager}>
                  <button type="button" className="row-action" disabled={page <= 1 || loading} onClick={() => setPageState({ scope, page: page - 1 })}>上一页</button>
                  <button type="button" className="row-action" disabled={page >= data.pagination.totalPages || loading} onClick={() => setPageState({ scope, page: page + 1 })}>下一页</button>
                </div>
                <HoverTip content="按当前搜索、品牌、品类、供应商与状态条件导出全部匹配结果（含状态标注列）">
                  <button type="button" className={`primary-button ${styles.exportBtn}`} disabled={busy || !data || loading || !!error} onClick={() => download("monitor")}>
                    导出全部筛选结果
                  </button>
                </HoverTip>
              </div>
            </div>

            <div className="data-table-wrap" aria-busy={loading}>
              <table className={`data-table ${styles.detailTable} ${density === "compact" ? styles.compactTable : ""}`}>
                <thead>
                  <tr>
                    <th>商品</th>
                    <th>规格编码</th>
                    {showOwnerCols && <>
                      <th>供应商</th>
                      <th>运营负责人</th>
                      <th>采购负责人</th>
                    </>}
                    <th>库存 / 在途</th>
                    <th>7 / 15 / 30日出库</th>
                    <th>销售周转 / 库龄</th>
                    {showChannelCols && <>
                      <th>天猫仓总库存 / 7·15·30日销量</th>
                      <th>京东仓总库存 / 7·15·30日销量</th>
                      <th>京东自营库存 / 在途 / 7·14·30日出库</th>
                      <th>库存 / 在途汇总</th>
                      <th>销量汇总 7 / 15 / 30日</th>
                    </>}
                    {showPlanCols && <>
                      <th>生产周期 / 安全天数</th>
                      <th>建议下单</th>
                      <th>备货数量 / 下单剩余库存</th>
                    </>}
                    <th>风险及原因</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((item) => {
                    const tagCode = resolveItemTagCode(item);
                    const tagText = resolveItemTagText(item);
                    return (
                      <tr key={item.productCode} className={styles[`row_${tagCode}`]}>
                        <td>
                          <div className={styles.productCell}>
                            {tagText && <span className={`${styles.tagBadge} ${styles[`tag_${tagCode}`]}`}>{tagText}</span>}
                            <strong>{item.productName}</strong>
                          </div>
                        </td>
                        <td>
                          <strong>{item.productCode}</strong>
                          <small className="cell-note">{item.specification || "无规格"}</small>
                        </td>
                        {showOwnerCols && <>
                          <td>{item.supplier}<small className="cell-note">{item.supplierSource}</small></td>
                          <td>{item.operatorName || "—"}<small className="cell-note">{item.operatorNameSource}</small></td>
                          <td>{item.buyer || "—"}<small className="cell-note">{item.buyerSource}</small></td>
                        </>}
                        <td>{numberText(item.availableQuantity)}<small className="cell-note">在途 {numberText(item.inTransitQuantity)}</small></td>
                        <td>{numberText(item.outbound7dQuantity)} / {numberText(item.outbound15dQuantity)} / {numberText(item.outbound30dQuantity)}</td>
                        <td>{daysText(item.turnoverDays)}<small className="cell-note">库龄 {numberText(item.inventoryAgeDays)} 天</small></td>
                        {showChannelCols && <>
                          <td>{numberText(item.tmallStockQuantity)}<small className="cell-note">销量 {numberText(item.tmallOutbound7dQuantity)} / {numberText(item.tmallOutbound15dQuantity)} / {numberText(item.tmallOutbound30dQuantity)}</small></td>
                          <td>{numberText(item.jdStockQuantity)}<small className="cell-note">销量 {numberText(item.jdOutbound7dQuantity)} / {numberText(item.jdOutbound15dQuantity)} / {numberText(item.jdOutbound30dQuantity)}</small></td>
                          <td title={(item.selfOperatedSkus ?? []).length ? `京东自营商品 ${(item.selfOperatedSkus ?? []).join("、")}` : "最新自营报表中没有对应该型号的商品"}>{numberText(item.selfOperatedStockQuantity ?? null)}<small className="cell-note">在途 {numberText(item.selfOperatedInTransitQuantity ?? null)}</small><small className="cell-note">出库 {numberText(item.selfOperatedOutbound7dQuantity ?? null)} / {numberText(item.selfOperatedOutbound14dQuantity ?? null)} / {numberText(item.selfOperatedOutbound30dQuantity ?? null)}</small></td>
                          <td title="计入库存的全部仓库可用库存与在途合计，不含京东自营">{numberText(item.allStockQuantity ?? null)}<small className="cell-note">在途 {numberText(item.allInTransitQuantity ?? null)}</small></td>
                          <td title="全部仓库正向出库合计，不含刷刷仓">{numberText(item.allOutbound7dQuantity)} / {numberText(item.allOutbound15dQuantity)} / {numberText(item.allOutbound30dQuantity)}</td>
                        </>}
                        {showPlanCols && <>
                          <td>{item.leadDays === null ? "待设置" : `${item.leadDays} 天`}<small className="cell-note">安全 {item.bufferDays} 天 · {item.cycleSource}</small></td>
                          <td>{item.latestOrderDate ?? "—"}</td>
                          <td title={item.replenishmentRemainingReason || `下单日期 ${item.latestReplenishmentOrderDate ?? "—"}；下单后累计增库 ${numberText(item.replenishmentStockIncreaseQuantity)}；剩余=备货数量−累计增库`}>
                            {numberText(item.replenishmentQuantity)}
                            <small className="cell-note">下单时间 {item.latestReplenishmentOrderDate ?? "—"}</small>
                            <small className="cell-note">剩余 {item.replenishmentRemainingQuantity == null ? "待核算" : numberText(item.replenishmentRemainingQuantity)}</small>
                          </td>
                        </>}
                        <td className={styles.reason}>
                          <div className={styles.riskCellHeader}>
                            {tagText && <span className={`${styles.tagBadge} ${styles[`tag_${tagCode}`]}`}>{tagText}</span>}
                            <strong>{tagCode === "followup" ? "已备货跟进" : item.riskLabel}</strong>
                          </div>
                          <small className="cell-note">{item.riskSource} · {item.riskReasons.join("；") || "可售天数充足"}</small>
                          {item.unseenArrivalPlainNote && <small className="cell-note stock-wait" style={{ maxWidth: "none" }}>{item.unseenArrivalPlainNote}</small>}
                        </td>
                        <td>
                          {canManage ? (
                            <div className={styles.rowActionsCell}>
                              {onCreatePlan && (
                                <button
                                  type="button"
                                  className={`row-action ${styles.rowPlanBtn}`}
                                  disabled={busy || planSaving || Boolean(planActionId)}
                                  onClick={() => onCreatePlan(item.productCode)}
                                >
                                  {planActionId === item.productCode ? "读取中…" : "创建备货计划"}
                                </button>
                              )}
                              <button
                                type="button"
                                className="row-action"
                                aria-label={`${item.productCode}编辑型号设置`}
                                disabled={busy}
                                onClick={() => { setEditing(item); setEditingVersion(data.version); }}
                              >
                                编辑
                              </button>
                            </div>
                          ) : "—"}
                        </td>
                      </tr>
                    );
                  })}
                  {data.items.length === 0 && <tr><td colSpan={visibleColCount}>当前筛选没有监控结果。</td></tr>}
                </tbody>
              </table>
            </div>

            <footer className="jd-sku-pagination">
              <span>共 {data.pagination.total} 条 · 第 {page} / {Math.max(1, data.pagination.totalPages)} 页</span>
              <div className={styles.actions}>
                <button className="row-action" disabled={page <= 1 || loading} onClick={() => setPageState({ scope, page: page - 1 })}>上一页</button>
                <button className="row-action" disabled={page >= data.pagination.totalPages || loading} onClick={() => setPageState({ scope, page: page + 1 })}>下一页</button>
              </div>
            </footer>
          </section>
        </>}
      </>}
    </StableReadContent>

    <Dialog
      open={Boolean(panel)}
      onClose={closePanel}
      dialogId="guangdong-config-drawer"
      ariaLabel={panelTitle}
      className={styles.drawerDialog}
    >
      <div className={styles.drawerHeader}>
        <div>
          <h3>{panelTitle}</h3>
          <p className={styles.drawerSub}>配置实时回查落库，可随时切换页签连续维护</p>
        </div>
        <button type="button" className="row-action" onClick={closePanel}>收起</button>
      </div>
      <div className={styles.drawerTabs} role="tablist" aria-label="广东监控配置页签">
        <button type="button" role="tab" aria-selected={panel === "watchlist"} className={panel === "watchlist" ? styles.drawerTabActive : ""} disabled={busy} onClick={() => openPanel("watchlist")}>
          监控清单
        </button>
        <button type="button" role="tab" aria-selected={panel === "category_rules"} className={panel === "category_rules" ? styles.drawerTabActive : ""} disabled={busy} onClick={() => openPanel("category_rules")}>
          品类规则{activeSupplementCategories.length > 0 ? ` (${activeSupplementCategories.length})` : ""}
        </button>
        <button type="button" role="tab" aria-selected={panel === "suppliers"} className={panel === "suppliers" ? styles.drawerTabActive : ""} disabled={busy} onClick={() => openPanel("suppliers")}>
          供应商备货周期
        </button>
      </div>
      <div className={styles.drawerBody}>
        {error && <div className="inventory-feedback inventory-feedback-error" role="alert">{error}</div>}
        {notice && <div className={styles.noticeBar} role="status"><span>{notice}</span><button type="button" className={styles.noticeClose} aria-label="关闭提示" onClick={() => setNotice("")}>×</button></div>}
        {panel === "watchlist" ? <>
          <div className={styles.drawerCard}>
            <div className={styles.drawerCardHead}>
              <strong>Excel 导入与模板</strong>
              <div className={styles.actions}>
                <button type="button" className="row-action" disabled={busy} onClick={() => download("template")}>下载Excel模板</button>
                <button type="button" className="row-action" disabled={busy} onClick={() => download("watchlist")}>导出完整清单</button>
                {canManage && <button type="button" className="primary-button" disabled={busy} onClick={() => fileRef.current?.click()}>导入Excel</button>}
              </div>
            </div>
            <p className={styles.note}>导入和粘贴均同时支持吉客云货品编码或吉客云货品名称（精确匹配唯一编码自动转换；重名多编码会在预览列出候选编码由人工确认）。兼容新模板「货品编码或名称」、原「货品编码」、单独「货品名称」及四列「货品编码+货品名称」表头。</p>
            <input ref={fileRef} type="file" accept=".xlsx" hidden onChange={(event) => {
              const file = event.target.files?.[0]; event.target.value = ""; if (!file) return;
              void run(async () => {
                setPreview(null); if (file.size > 4 * 1024 * 1024) throw new Error("Excel文件不能超过4MiB");
                const result = await jsonRequest<GuangdongPreview & { rawHash: string }>("/file-preview", { method: "POST", body: file });
                setPreview(result); setSource({ name: file.name, rawHash: result.rawHash });
              });
            }} />
          </div>

          {canManage && (
            <div className={styles.drawerCard}>
              <strong>搜索添加或批量粘贴</strong>
              <form className={styles.actions} onSubmit={(event) => { event.preventDefault(); const id = ++searchGeneration.current; void run(async () => { const result = await jsonRequest<{ items: GuangdongIdentity[] }>(`/products?q=${encodeURIComponent(productQuery)}`); if (id === searchGeneration.current) setProducts(result.items); }); }}>
                <input className={styles.growInput} aria-label="添加货品搜索" value={productQuery} maxLength={100} placeholder="搜索编码或品名，选定后添加" onChange={(event) => { setProductQuery(event.target.value); searchGeneration.current++; setProducts([]); }} />
                <button className="secondary-button" disabled={busy || !productQuery.trim()}>搜索</button>
              </form>
              {products.length > 0 && <div className={styles.searchResults}>{products.map((item) => <button className="row-action" key={item.productCode} disabled={busy} onClick={() => void run(() => prepare([{ productCode: item.productCode, active: true, notes: list?.items.find((row) => row.productCode === item.productCode)?.notes ?? "" }]))}>{item.productCode} · {item.productName} · 添加到预览</button>)}</div>}
              <label className={styles.fieldLabel}>
                从Excel粘贴多行（支持吉客云编码或吉客云名称、启用/暂停、备注；也可只粘贴一列编码或名称）
                <textarea aria-label="批量粘贴监控型号" rows={4} value={paste} onChange={(event) => { setPaste(event.target.value); setPreview(null); }} placeholder={"001234\t启用\t重点关注\n通用20寸滤芯\t启用\t配件按名称录入\n005678\t暂停\t季节型号"} />
              </label>
              <div>
                <button type="button" className="secondary-button" disabled={busy || !paste.trim()} onClick={() => void run(async () => {
                  const { parseWatchPaste } = await import("@/lib/inventory/guangdong-workbook");
                  const bytes = new TextEncoder().encode(paste); const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map((v) => v.toString(16).padStart(2, "0")).join("");
                  await prepare(parseWatchPaste(paste), "粘贴多行", hash);
                })}>预览批量变更</button>
              </div>
            </div>
          )}

          {preview && (
            <div className={styles.preview}>
              <h4>导入预览：新增 {preview.counts.added} · 更新 {preview.counts.updated} · 未变化 {preview.counts.unchanged}</h4>
              <p>只更新本次提供的型号；清单中其他型号保持原状。</p>
              {preview.errors.slice(0, 50).map((item, index) => (
                <div className={styles.previewError} key={index}>
                  <p role="alert">{item.row ? `第${item.row}行` : item.productCode}：{item.error}</p>
                  {item.candidates && item.candidates.length > 0 && (
                    <div className={styles.candidateList}>
                      {item.candidates.map((candidate) => (
                        <button type="button" className="row-action" key={candidate.productCode} disabled={busy || !canManage} onClick={() => void run(() => prepare([{ productCode: candidate.productCode, active: true, notes: list?.items.find((row) => row.productCode === candidate.productCode)?.notes ?? "" }]))}>
                          选用 {candidate.productCode} · {candidate.productName}{candidate.specification ? `（${candidate.specification}）` : ""}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              ))}
              <div className={styles.searchResults}>{preview.items.slice(0, 50).map((item) => <span key={item.productCode}>{item.productCode}{item.productName && item.productName !== item.productCode ? ` · ${item.productName}` : ""}{item.matchedBy === "productName" ? " [按名称匹配]" : ""} · {item.active ? "启用" : "暂停"}{item.notes ? ` · ${item.notes}` : ""}</span>)}</div>
              <p>预览前50条，共{preview.items.length}条；错误{preview.errors.length}条。</p>
              <div className={styles.actions}>
                <button type="button" className="primary-button" disabled={!preview.valid || busy || !canManage} onClick={commit}>确认保存清单</button>
                <button type="button" className="row-action" onClick={() => setPreview(null)}>取消预览</button>
              </div>
            </div>
          )}

          <div className={styles.drawerCard}>
            <div className={styles.drawerCardHead}>
              <strong>已监控型号（{visibleList.length}）</strong>
              <input aria-label="筛选监控清单" placeholder="筛选已添加编码或品名" value={listQuery} onChange={(event) => { setListQuery(event.target.value); setListPage(1); }} />
            </div>
            <div className="data-table-wrap">
              <table className="data-table">
                <thead><tr><th>编码 / 品名</th><th>状态</th><th>备注</th><th>操作</th></tr></thead>
                <tbody>
                  {visibleList.slice((listPage - 1) * 50, listPage * 50).map((row) => (
                    <tr key={`${row.productCode}:${list?.version}`}>
                      <td>{row.productCode}<small className="cell-note">{row.productName}</small></td>
                      <td>{row.active ? "启用" : "暂停"}</td>
                      <td colSpan={2}>
                        <form className={styles.actions} onSubmit={(event) => { event.preventDefault(); const form = new FormData(event.currentTarget); void run(() => prepare([{ productCode: row.productCode, active: row.active, notes: String(form.get("notes") ?? "") }])); }}>
                          <input name="notes" aria-label={`${row.productCode}备注`} defaultValue={row.notes} maxLength={1000} disabled={!canManage || busy} />
                          {canManage && <>
                            <button className="row-action" disabled={busy}>预览备注</button>
                            <button type="button" className="row-action" disabled={busy} onClick={() => void run(() => prepare([{ productCode: row.productCode, active: !row.active, notes: row.notes }]))}>{row.active ? "暂停" : "恢复"}</button>
                          </>}
                        </form>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className={styles.actions}>
              <span>共 {visibleList.length} 个型号</span>
              <button type="button" className="row-action" disabled={listPage <= 1} onClick={() => setListPage((v) => v - 1)}>上一页</button>
              <button type="button" className="row-action" disabled={listPage * 50 >= visibleList.length} onClick={() => setListPage((v) => v + 1)}>下一页</button>
            </div>
          </div>
        </> : panel === "category_rules" ? <>
          <p className={styles.note}>当顶部按品牌筛选（例如「志高」）时，广东入仓监控清单中属于以下补充品类的型号即使品牌为空或非所选品牌，也会一并保留在风险分布、明细和导出中；未筛选品牌时全部监控清单型号均正常展示。</p>
          <div className={styles.drawerCard}>
            <strong>当前已配置补充品类（{ruleDraft.length} 项）</strong>
            {ruleDraft.length === 0 ? <p className={styles.note}>暂未配置补充品类；可从下方已知品类中点选，或手动输入品类名称添加。</p> : (
              <div className={styles.ruleChipList}>
                {ruleDraft.map((category) => (
                  <span key={category} className={styles.ruleChip}>
                    {category}
                    {canManage && <button type="button" aria-label={`移除补充品类${category}`} disabled={busy} onClick={() => toggleDraftCategory(category)}>×</button>}
                  </span>
                ))}
              </div>
            )}
            {canManage && (
              <form className={styles.actions} onSubmit={(event) => { event.preventDefault(); addCustomCategory(); }}>
                <input className={styles.growInput} aria-label="手动添加补充品类" value={customCategory} maxLength={120} placeholder="输入品类名称（如：滤芯、配件）" onChange={(event) => setCustomCategory(event.target.value)} disabled={busy} />
                <button type="submit" className="secondary-button" disabled={busy || !customCategory.trim()}>添加品类</button>
              </form>
            )}
          </div>
          <div className={styles.drawerCard}>
            <div className={styles.drawerCardHead}>
              <strong>可选系统品类</strong>
              <input aria-label="筛选系统品类" value={ruleSearch} maxLength={80} placeholder="搜索品类名称" onChange={(event) => setRuleSearch(event.target.value)} />
            </div>
            {visibleRuleOptions.length === 0 ? <p className={styles.note}>没有匹配的系统品类。</p> : (
              <div className={styles.ruleOptionGrid}>
                {visibleRuleOptions.map((category) => {
                  const selected = ruleDraft.includes(category);
                  return (
                    <button key={category} type="button" aria-pressed={selected} className={`${styles.ruleOption} ${selected ? styles.ruleOptionSelected : ""}`} disabled={!canManage || busy} onClick={() => toggleDraftCategory(category)}>
                      <span>{selected ? "✓" : "+"}</span>
                      <span>{category}</span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
          <div className={styles.drawerFooter}>
            {canManage && <>
              <button type="button" className="primary-button" disabled={busy || !categoryRules} onClick={saveCategoryRules}>保存品类规则</button>
              <button type="button" className="row-action" disabled={busy || ruleDraft.length === 0} onClick={() => setRuleDraft([])}>清空全部</button>
            </>}
            {categoryRules?.updatedAt && <small className={styles.note}>最近更新：{categoryRules.updatedBy || "系统"} · {categoryRules.updatedAt.slice(0, 19).replace("T", " ")}</small>}
          </div>
        </> : <>
          <p className={styles.note}>填写从下单到可用入库的完整生产周期。同一供应商共用设置，安全天数默认 7 天。</p>
          {cycles?.items.length === 0 && <p className={styles.note}>清单暂无已映射供应商，请先添加型号并补齐ERP供应商。</p>}
          <div className="data-table-wrap">
            <table className="data-table">
              <thead><tr><th>供应商</th><th>生产周期（天） / 安全天数</th></tr></thead>
              <tbody>
                {cycles?.items.map((item) => (
                  <tr key={`${item.supplier}:${cycles.version}`}>
                    <td>{item.supplier}</td>
                    <td>
                      <form className={styles.actions} onSubmit={(event) => { event.preventDefault(); const form = new FormData(event.currentTarget); void run(async () => { await jsonRequest("/suppliers", jsonBody({ action: "supplier", supplier: item.supplier, leadDays: Number(form.get("lead")), bufferDays: Number(form.get("buffer")), version: cycles.version }, "PATCH")); setNotice("供应商周期已保存并回查。"); await loadManagement("suppliers"); setRetrySection(undefined); setRefresh((value) => value + 1); }); }}>
                        <input name="lead" aria-label={`${item.supplier}生产周期`} type="number" min={1} max={365} step={1} required defaultValue={item.leadDays ?? ""} placeholder="待设置" disabled={!canManage || busy} />
                        <input name="buffer" aria-label={`${item.supplier}安全天数`} type="number" min={0} max={365} step={1} required defaultValue={item.bufferDays} disabled={!canManage || busy} />
                        {canManage && <button className="primary-button" disabled={busy}>保存</button>}
                      </form>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>}
      </div>
    </Dialog>

    <Dialog
      open={Boolean(editing)}
      onClose={() => { if (!busy) setEditing(null); }}
      dialogId="guangdong-item-editor-dialog"
      ariaLabel={editing ? `${editing.productCode}型号设置` : "型号设置"}
      className={styles.modalDialog}
    >
      {editing && data && (
        <>
          <div className={styles.drawerHeader}>
            <div>
              <h3>编辑型号设置：{editing.productCode}</h3>
              <p className={styles.drawerSub}>{editing.productName} · 留空后自动使用默认来源</p>
            </div>
            <button type="button" className="row-action" disabled={busy} onClick={() => setEditing(null)}>取消</button>
          </div>
          <form key={`${editing.productCode}:${data.version}`} className={styles.modalForm} onSubmit={(event) => { event.preventDefault(); saveItem(event.currentTarget); }}>
            {error && <div className="inventory-feedback inventory-feedback-error" role="alert">{error}</div>}
            <div className={styles.editorGrid}>
              <label>生产周期（天）<input name="lead" aria-label="型号生产周期" type="number" min={1} max={365} step={1} defaultValue={editing.leadDaysOverride ?? ""} placeholder={editing.supplierLeadDays === null ? "供应商未设置" : `供应商默认 ${editing.supplierLeadDays}`} disabled={busy} /></label>
              <label>安全天数<input name="buffer" aria-label="型号安全天数" type="number" min={0} max={365} step={1} defaultValue={editing.bufferDaysOverride ?? ""} placeholder={`供应商默认 ${editing.supplierBufferDays}`} disabled={busy} /></label>
              <label>运营负责人<input name="operatorName" aria-label="型号运营负责人" maxLength={200} defaultValue={editing.operatorNameOverride ?? ""} placeholder={editing.planOperatorName || "最新备货计划未设置"} disabled={busy} /></label>
              <label>采购负责人<input name="buyer" aria-label="型号采购负责人" maxLength={200} defaultValue={editing.buyerOverride ?? ""} placeholder={editing.planBuyer || "最新备货计划未设置"} disabled={busy} /></label>
              <label>风险判定<select name="risk" aria-label="型号风险判定" defaultValue={editing.riskOverride ?? ""} disabled={busy}><option value="">系统自动判定</option>{riskOptions.map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
              <label className={styles.reasonField}>原因说明<textarea name="riskReason" aria-label="型号风险原因说明" rows={3} maxLength={1000} defaultValue={editing.riskReasonOverride ?? ""} placeholder={`系统当前判定：${editing.autoRiskLabel}`} disabled={busy} /></label>
            </div>
            <div className={styles.modalFooter}>
              <small>周期留空继承供应商设置；负责人留空继承最新未取消备货计划；风险与原因都留空时恢复系统判定。</small>
              <div className={styles.actions}>
                <button type="button" className="secondary-button" disabled={busy} onClick={() => setEditing(null)}>取消</button>
                <button type="submit" className="primary-button" disabled={busy}>保存</button>
              </div>
            </div>
          </form>
        </>
      )}
    </Dialog>
  </div>;
}
