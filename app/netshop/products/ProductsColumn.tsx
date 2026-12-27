"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type InsightsContext } from "@/lib/netshop/insights-contract";
import { resolveNetshopPeriods } from "@/lib/netshop/periods";
import { SearchableMultiSelect } from "../../ui/searchable-select";
import StatisticalPeriodPicker from "../../statistical-period-picker";
import { shanghaiIsoToday } from "../../module-view-shared";
import type { NetshopColumnProps } from "../shared/module-slots";
import { InsightFilterBar, InsightSourceCoverage } from "../shared/components";
import { useNetshopIntegratedLayout } from "../shared/integrated-layout";
import { NetshopScopePopover } from "../shared/redesign-primitives";
import { ProductDetail } from "./ProductDetail";
import { ProductsCatalog } from "./ProductsCatalog";
import { ProductsPerformance } from "./ProductsPerformance";
import { ProductsRankingTab } from "./ProductsRankingTab";
import { PeriodContext } from "./ProductsPrimitives";
import { productPrincipalKey } from "./ProductsRead";
import type { ActiveProductGroupFilter, LocalProductGroup, ProductsTableMode } from "./integrated-performance";
import { decodeProductsPresentationPrefs, type ProductsPresentationPrefs } from "../../shell/shop-products-prefs";
import {
  decodeProductsUiState,
  defaultProductsUiState,
  productsUiStorageKey,
  type ProductsUiChange,
  type ProductsUiState,
} from "./ui-state";
import "./products.css";

const LOCAL_GROUPS_STORAGE_KEY = "teruisi.netshop.product-groups.v1";

function readLocalGroups(): LocalProductGroup[] {
  try {
    const raw = localStorage.getItem(LOCAL_GROUPS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (item): item is LocalProductGroup =>
        Boolean(item) &&
        typeof item === "object" &&
        typeof (item as LocalProductGroup).id === "string" &&
        typeof (item as LocalProductGroup).name === "string" &&
        Array.isArray((item as LocalProductGroup).tokens),
    );
  } catch {
    return [];
  }
}

function saveLocalGroups(groups: LocalProductGroup[]) {
  try {
    localStorage.setItem(LOCAL_GROUPS_STORAGE_KEY, JSON.stringify(groups));
  } catch {
    /* Browser local storage is optional. */
  }
}

function usePresentation(
  key: string,
  sharedPrefs: ProductsPresentationPrefs | null | undefined,
  onContextChange: NetshopColumnProps["onContextChange"],
) {
  const rawShared = sharedPrefs ? JSON.stringify(sharedPrefs) : null;
  const bound = useMemo(() => decodeProductsPresentationPrefs(rawShared), [rawShared]);
  const [stored, setStored] = useState<{ key: string; value: ProductsUiState }>({
    key: "",
    value: defaultProductsUiState,
  });
  useEffect(() => {
    if (bound) return;
    let raw: string | null = null;
    try {
      raw = sessionStorage.getItem(key);
    } catch {
      /* Blocked browser storage only affects presentation restoration. */
    }
    setStored({ key, value: decodeProductsUiState(raw) });
  }, [bound, key]);
  const save: ProductsUiChange = (value, patch) => {
    const normalized = decodeProductsUiState(JSON.stringify(value));
    setStored({ key, value: normalized });
    try {
      sessionStorage.setItem(key, JSON.stringify(normalized));
    } catch {
      /* No business results are stored. */
    }
    onContextChange({ ...patch, productsPrefs: { schemaVersion: "products-ui-v1", ...normalized } });
  };
  const selected = bound
    ? {
        sort: bound.sort,
        columns: bound.columns,
        gallery: bound.gallery,
        detailSource: bound.detailSource,
        topic: bound.topic,
        catalogFilters: bound.catalogFilters ?? { status: "all", quality: "all", mapping: "all" },
      }
    : stored.key === key
      ? stored.value
      : defaultProductsUiState;
  return [selected, save] as const;
}

/** Registered as the active products slot. Pure-platform Plan A + Screenshot Dual Red Boxes. */
export function ProductsColumn(props: NetshopColumnProps) {
  const integrated = useNetshopIntegratedLayout();
  const principal = productPrincipalKey(props);
  const localKey = productsUiStorageKey(props.context, props.startDate, props.endDate, principal, props.periodKind);
  const [ui, onUi] = usePresentation(localKey, props.context.productsPrefs, props.onContextChange);
  const [dateOpen, setDateOpen] = useState(false);
  const [tableMode, setTableMode] = useState<ProductsTableMode>("products");
  const [showBaselineValues, setShowBaselineValues] = useState(false);
  const [groupPopoverOpen, setGroupPopoverOpen] = useState(false);
  const [groupPopoverTab, setGroupPopoverTab] = useState<"groups" | "category" | "item">("groups");
  const [localGroups, setLocalGroups] = useState<LocalProductGroup[]>(() =>
    typeof window !== "undefined" ? readLocalGroups() : [],
  );
  const [newGroupName, setNewGroupName] = useState("");
  const [newGroupTokens, setNewGroupTokens] = useState("");
  const [groupFilter, setGroupFilter] = useState<ActiveProductGroupFilter>(null);
  const [itemSearchDraft, setItemSearchDraft] = useState(props.context.q);
  const [copiedLink, setCopiedLink] = useState(false);

  const exportFnRef = useRef<(() => void) | null>(null);
  const dateWrapRef = useRef<HTMLDivElement>(null);
  const groupWrapRef = useRef<HTMLDivElement>(null);

  const [options, setOptions] = useState<{ principal: string; shops: string[]; categories: string[] }>({
    principal: "",
    shops: [],
    categories: [],
  });
  const [readContext, setReadContext] = useState<{ key: string; value: InsightsContext } | null>(null);

  const onContextAvailable = useCallback(
    (value: InsightsContext, categories: string[]) => {
      setReadContext({ key: localKey, value });
      setOptions((before) => ({
        principal,
        shops: [...new Set([...(before.principal === principal ? before.shops : []), ...value.effectiveScope.shopKeys])],
        categories: [...new Set([...(before.principal === principal ? before.categories : []), ...categories])],
      }));
    },
    [localKey, principal],
  );
  const onShops = useCallback(
    (shops: string[]) =>
      setOptions((before) => ({
        principal,
        shops: [...new Set([...(before.principal === principal ? before.shops : []), ...shops])],
        categories: before.principal === principal ? before.categories : [],
      })),
    [principal],
  );

  useEffect(() => {
    setItemSearchDraft(props.context.q);
  }, [props.context.q]);

  useEffect(() => {
    if (!dateOpen) return;
    const onDown = (e: PointerEvent) => {
      if (!dateWrapRef.current?.contains(e.target as Node)) setDateOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDateOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [dateOpen]);

  useEffect(() => {
    if (!groupPopoverOpen) return;
    const onDown = (e: PointerEvent) => {
      if (!groupWrapRef.current?.contains(e.target as Node)) setGroupPopoverOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setGroupPopoverOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [groupPopoverOpen]);

  const registerExport = useCallback((fn: (() => void) | null) => {
    exportFnRef.current = fn;
  }, []);

  const availableShops = [
    ...new Set([
      ...(props.authorizedShops ?? []),
      ...(options.principal === principal ? options.shops : []),
      ...props.context.outlets,
    ]),
  ];
  const jdShops = availableShops.filter((k) => k.startsWith("京东\u001f"));
  const availableCategories = options.principal === principal ? options.categories : [];

  const view = props.context.product
    ? "detail"
    : props.context.section === "catalog"
      ? "catalog"
      : props.context.section === "ranks"
        ? "ranks"
        : "performance";

  const currentPeriods = useMemo(() => {
    if (readContext?.key === localKey) return readContext.value.periods;
    try {
      return resolveNetshopPeriods(props.startDate, props.endDate, props.periodKind);
    } catch {
      return null;
    }
  }, [localKey, props.endDate, props.periodKind, props.startDate, readContext]);

  const latestFreshnessDate = useMemo(() => {
    const list = readContext?.key === localKey ? readContext.value.freshness : [];
    const dates = list.map((f) => f.dataThrough).filter((d): d is string => Boolean(d)).sort();
    return dates.at(-1) ?? null;
  }, [localKey, readContext]);

  const today = shanghaiIsoToday();
  const maxDate = props.endDate > today ? props.endDate : today;
  const minimumDate = `${Number(today.slice(0, 4)) - 1}-01-01`;

  const compareMode: "previous" | "yearAgo" | "none" =
    props.context.previous ? "previous" : props.context.yearAgo ? "yearAgo" : "none";

  const activeFilterCount =
    (groupFilter ? 1 : 0) + (props.context.category ? 1 : 0) + (props.context.q ? 1 : 0);

  const handleCopyLink = () => {
    if (typeof window === "undefined") return;
    void navigator.clipboard?.writeText(window.location.href).then(() => {
      setCopiedLink(true);
      window.setTimeout(() => setCopiedLink(false), 1800);
    });
  };

  const handleCreateLocalGroup = () => {
    const name = newGroupName.trim();
    const tokens = newGroupTokens
      .split(/[\n,，、\s]+/)
      .map((t) => t.trim())
      .filter(Boolean);
    if (!name || !tokens.length) return;
    const created: LocalProductGroup = { id: `grp-${Date.now()}`, name, tokens };
    const next = [created, ...localGroups];
    setLocalGroups(next);
    saveLocalGroups(next);
    setGroupFilter({ kind: "custom", group: created });
    setNewGroupName("");
    setNewGroupTokens("");
    setGroupPopoverOpen(false);
  };

  const handleDeleteLocalGroup = (id: string) => {
    const next = localGroups.filter((g) => g.id !== id);
    setLocalGroups(next);
    saveLocalGroups(next);
    if (groupFilter?.kind === "custom" && groupFilter.group.id === id) setGroupFilter(null);
  };

  if (integrated) {
    return (
      <div className="netshop-products np-integrated nr-root" data-column="products">
        {/* Top Sub-Tabs Bar + Utility Actions (Screenshot Top Row) */}
        <div className="nr-subtabs-bar">
          <nav className="nr-subtabs" role="tablist" aria-label="商品二级页">
            <button
              type="button"
              role="tab"
              aria-selected={view === "performance"}
              className={`nr-subtab${view === "performance" ? " active" : ""}`}
              onClick={() => {
                if (props.context.product && props.context.returnTo) props.onReturn();
                else props.onContextChange({ product: null, section: "", page: 1 });
              }}
            >
              商品明细
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === "ranks"}
              className={`nr-subtab${view === "ranks" ? " active" : ""}`}
              onClick={() => props.onContextChange({ product: null, section: "ranks", page: 1 })}
            >
              排名定位
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === "catalog"}
              className={`nr-subtab${view === "catalog" ? " active" : ""}`}
              onClick={() => props.onContextChange({ product: null, section: "catalog", page: 1 })}
            >
              货品档案
            </button>
            {view === "detail" && (
              <button type="button" role="tab" aria-selected className="nr-subtab active">
                单品详情
              </button>
            )}
          </nav>

          <div className="nr-card-actions">
            {latestFreshnessDate && (
              <span className="nr-freshness-dot">
                <i aria-hidden="true" />
                商智 / 生意参谋数据截至 {latestFreshnessDate}
              </span>
            )}
            {latestFreshnessDate && props.endDate > latestFreshnessDate && props.startDate <= latestFreshnessDate && props.onApplyPeriod && (
              <button
                type="button"
                className="nr-cutoff-chip"
                title={`当前所选截止日 ${props.endDate} 晚于最新数据日 ${latestFreshnessDate}，对齐后可恢复完整转化率与环比`}
                onClick={() => props.onApplyPeriod?.(props.startDate, latestFreshnessDate)}
              >
                对齐至 {latestFreshnessDate.slice(5)}
              </button>
            )}
            <button type="button" className="nr-btn" onClick={handleCopyLink}>
              {copiedLink ? "✓ 已复制链接" : "🔗 复制带筛选的链接"}
            </button>
            {view === "performance" && tableMode === "products" && (
              <button
                type="button"
                className="nr-btn nr-btn-primary"
                onClick={() => exportFnRef.current?.()}
              >
                ⬇ 下载明细
              </button>
            )}
            <NetshopScopePopover label="平台口径" title="商品表现 · 纯平台口径与来源覆盖">
              <div className="nr-popover-section">
                <h4>统计范围</h4>
                {currentPeriods ? (
                  <>
                    <div className="nr-popover-kv">
                      <span>本期</span>
                      <strong>
                        {currentPeriods.current.startDate} — {currentPeriods.current.endDate}
                      </strong>
                    </div>
                    <div className="nr-popover-kv">
                      <span>环比基期</span>
                      <strong>
                        {currentPeriods.previous.startDate} — {currentPeriods.previous.endDate}
                      </strong>
                    </div>
                    <div className="nr-popover-kv">
                      <span>同比基期</span>
                      <strong>
                        {currentPeriods.yearAgo.startDate} — {currentPeriods.yearAgo.endDate}
                      </strong>
                    </div>
                  </>
                ) : (
                  <p style={{ fontSize: 12, color: "#6e7e74" }}>等待周期范围</p>
                )}
              </div>
              {readContext?.key === localKey && (
                <div className="nr-popover-section">
                  <h4>来源截止日与覆盖</h4>
                  {readContext.value.freshness.map((f, idx) => (
                    <div className="nr-popover-kv" key={`${f.sourceId}:${idx}`}>
                      <span>{f.sourceId}</span>
                      <strong>{f.dataThrough ?? "未导入"}</strong>
                    </div>
                  ))}
                  {Object.entries(readContext.value.coverageBySource)
                    .filter(([k]) => k.endsWith(":current"))
                    .map(([k, cov]) => (
                      <InsightSourceCoverage key={k} coverage={cov} label={k.replace(/:current$/, "")} />
                    ))}
                </div>
              )}
              <div className="nr-popover-section">
                <h4>纯平台口径说明（不含财务 / ERP）</h4>
                <ul className="nr-popover-list">
                  <li>访客与成交客户为商品×日去重累计（SPU/SKU 合计高于全店去重 UV，差额是跨商品人次）。</li>
                  <li>京东与天猫访客口径不同，全部店时不合计跨平台访客。</li>
                  <li>本地自定义商品分组保存在当前浏览器，不修改系统数据（团队共享版二期接入）。</li>
                </ul>
              </div>
              <div style={{ display: "flex", justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="nr-btn"
                  onClick={() =>
                    props.onNavigate(
                      "import",
                      props.context.dimension === "sku"
                        ? "jd_sku_daily"
                        : props.context.platforms.length === 1 && props.context.platforms[0] === "京东"
                          ? "jd_spu_daily"
                          : "tmall_product_daily",
                    )
                  }
                >
                  前往数据导入 →
                </button>
              </div>
            </NetshopScopePopover>
          </div>
        </div>

        {/* Screenshot Red Box 1 + Red Box 2 Single-Row Toolbar */}
        {view !== "catalog" && (
          <section className="nr-context-bar" aria-label="商品表现核心筛选栏">
            {/* Red Box 1: 日期区间 | 粒度 | 对比 | 口径 | 表 */}
            <div className="nr-date-wrap date-selector" ref={dateWrapRef}>
              <button
                type="button"
                className="nr-date-btn"
                aria-label="选择商品统计期间"
                aria-expanded={dateOpen}
                disabled={!props.onApplyPeriod}
                onClick={() => setDateOpen((v) => !v)}
              >
                {props.startDate} → {props.endDate} ▾
              </button>
              {dateOpen && props.onApplyPeriod && (
                <StatisticalPeriodPicker
                  minDate={minimumDate}
                  maxDate={maxDate}
                  startDate={props.startDate}
                  endDate={props.endDate}
                  periodIntent={
                    props.periodKind === "rolling" || props.periodKind === "quarter"
                      ? props.periodKind
                      : undefined
                  }
                  onCancel={() => setDateOpen(false)}
                  onApply={(start, end, intent) => {
                    setDateOpen(false);
                    props.onApplyPeriod?.(start, end, intent);
                  }}
                />
              )}
            </div>

            <div className="nr-control-group">
              <span className="nr-control-label">粒度</span>
              <div className="nr-seg" role="group" aria-label="商品趋势与分期粒度">
                {(
                  [
                    ["day", "日"],
                    ["week", "周"],
                    ["month", "月"],
                  ] as const
                ).map(([g, label]) => (
                  <button
                    key={g}
                    type="button"
                    aria-pressed={props.context.grain === g}
                    onClick={() => props.onContextChange({ grain: g })}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            <div className="nr-control-group">
              <span className="nr-control-label">对比</span>
              <div className="nr-seg" role="group" aria-label="商品对比模式">
                <button
                  type="button"
                  aria-pressed={compareMode === "previous"}
                  onClick={() => props.onContextChange({ previous: true, yearAgo: false })}
                >
                  环比
                </button>
                <button
                  type="button"
                  aria-pressed={compareMode === "yearAgo"}
                  onClick={() => props.onContextChange({ previous: false, yearAgo: true })}
                >
                  同比
                </button>
                <button
                  type="button"
                  aria-pressed={compareMode === "none"}
                  onClick={() => props.onContextChange({ previous: false, yearAgo: false })}
                >
                  不对比
                </button>
              </div>
            </div>

            <div className="nr-control-group">
              <span className="nr-control-label">口径</span>
              <div className="nr-seg" role="group" aria-label="商品口径维度">
                <button
                  type="button"
                  aria-pressed={props.context.dimension === "spu"}
                  onClick={() => props.onContextChange({ dimension: "spu", product: null, page: 1 })}
                >
                  SPU
                </button>
                <button
                  type="button"
                  aria-pressed={props.context.dimension === "sku"}
                  disabled={props.context.platforms.length === 0 || props.context.platforms.includes("天猫")}
                  title={
                    props.context.platforms.length === 0 || props.context.platforms.includes("天猫")
                      ? "选择京东平台或京东单店后可切换 SKU 口径"
                      : undefined
                  }
                  onClick={() => props.onContextChange({ dimension: "sku", product: null, page: 1 })}
                >
                  SKU
                </button>
              </div>
            </div>

            {view === "performance" && (
              <div className="nr-control-group">
                <span className="nr-control-label">表</span>
                <div className="nr-seg" role="group" aria-label="底表视角切换">
                  {(
                    [
                      ["products", "商品"],
                      ["period", "分期"],
                      ["category", "品类"],
                    ] as const
                  ).map(([m, label]) => (
                    <button
                      key={m}
                      type="button"
                      aria-pressed={tableMode === m}
                      onClick={() => setTableMode(m)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Red Box 2: ＋ 网店商品分组 · 类目 · 货品 + 表格里同时显示对比期数值 */}
            {view === "performance" && (
              <div className="nr-context-spacer">
                <div className="nr-popover-wrap" ref={groupWrapRef}>
                  <button
                    type="button"
                    className={`nr-btn${activeFilterCount > 0 ? " nr-btn-primary" : ""}`}
                    aria-haspopup="dialog"
                    aria-expanded={groupPopoverOpen}
                    onClick={() => setGroupPopoverOpen((v) => !v)}
                  >
                    ＋ 网店商品分组 · 类目 · 货品{activeFilterCount > 0 ? ` (${activeFilterCount})` : ""}
                  </button>
                  {groupPopoverOpen && (
                    <div className="nr-popover-panel wide" role="dialog" aria-label="网店商品分组、类目与货品筛选">
                      <div className="nr-popover-head">
                        <strong>网店商品分组 · 类目 · 货品筛选</strong>
                        <button
                          type="button"
                          className="nr-popover-close"
                          onClick={() => setGroupPopoverOpen(false)}
                        >
                          ×
                        </button>
                      </div>

                      <div className="nr-seg" role="tablist">
                        <button
                          type="button"
                          role="tab"
                          aria-selected={groupPopoverTab === "groups"}
                          onClick={() => setGroupPopoverTab("groups")}
                        >
                          网店商品分组
                        </button>
                        <button
                          type="button"
                          role="tab"
                          aria-selected={groupPopoverTab === "category"}
                          onClick={() => setGroupPopoverTab("category")}
                        >
                          来源类目 ({availableCategories.length})
                        </button>
                        <button
                          type="button"
                          role="tab"
                          aria-selected={groupPopoverTab === "item"}
                          onClick={() => setGroupPopoverTab("item")}
                        >
                          指定货品
                        </button>
                      </div>

                      {groupPopoverTab === "groups" && (
                        <>
                          <div className="nr-popover-section">
                            <h4>内置智能分组</h4>
                            <div className="nr-chip-wrap">
                              <button
                                type="button"
                                className={`nr-chip${groupFilter === null && ui.sort === "payment_desc" ? " active" : ""}`}
                                onClick={() => {
                                  setGroupFilter(null);
                                  onUi({ ...ui, sort: "payment_desc" }, { page: 1 });
                                  setGroupPopoverOpen(false);
                                }}
                              >
                                全部商品
                              </button>
                              <button
                                type="button"
                                className={`nr-chip${groupFilter?.kind === "watchlist" ? " active" : ""}`}
                                onClick={() => {
                                  setGroupFilter({ kind: "watchlist" });
                                  setGroupPopoverOpen(false);
                                }}
                              >
                                高访客低转化关注
                              </button>
                              <button
                                type="button"
                                className={`nr-chip${groupFilter === null && ui.sort === "growth_desc" ? " active" : ""}`}
                                onClick={() => {
                                  setGroupFilter(null);
                                  onUi({ ...ui, sort: "growth_desc" }, { page: 1 });
                                  setGroupPopoverOpen(false);
                                }}
                              >
                                增长贡献 TOP
                              </button>
                              <button
                                type="button"
                                className={`nr-chip${groupFilter === null && ui.sort === "decline_desc" ? " active" : ""}`}
                                onClick={() => {
                                  setGroupFilter(null);
                                  onUi({ ...ui, sort: "decline_desc" }, { page: 1 });
                                  setGroupPopoverOpen(false);
                                }}
                              >
                                下滑拖累 TOP
                              </button>
                            </div>
                          </div>

                          <div className="nr-popover-section">
                            <h4>我的本地分组（保存在当前浏览器，团队共享版二期接入）</h4>
                            {localGroups.length > 0 && (
                              <div style={{ display: "grid", gap: 6, marginBottom: 6 }}>
                                {localGroups.map((grp) => {
                                  const active = groupFilter?.kind === "custom" && groupFilter.group.id === grp.id;
                                  return (
                                    <div className="np-group-row" key={grp.id}>
                                      <button
                                        type="button"
                                        className={`nr-chip${active ? " active" : ""}`}
                                        onClick={() => {
                                          setGroupFilter(active ? null : { kind: "custom", group: grp });
                                          setGroupPopoverOpen(false);
                                        }}
                                      >
                                        {grp.name} ({grp.tokens.length}项)
                                      </button>
                                      <button
                                        type="button"
                                        className="nr-btn-ghost"
                                        onClick={() => handleDeleteLocalGroup(grp.id)}
                                      >
                                        删除
                                      </button>
                                    </div>
                                  );
                                })}
                              </div>
                            )}
                            <div className="np-group-editor">
                              <input
                                placeholder="新建分组名称，例如：核心爆款、季节主推"
                                value={newGroupName}
                                onChange={(e) => setNewGroupName(e.target.value)}
                              />
                              <textarea
                                rows={2}
                                placeholder="输入 SPU/SKU ID 或标题关键词，用空格、逗号或换行分隔"
                                value={newGroupTokens}
                                onChange={(e) => setNewGroupTokens(e.target.value)}
                              />
                              <div style={{ display: "flex", justifyContent: "flex-end" }}>
                                <button
                                  type="button"
                                  className="nr-btn nr-btn-primary"
                                  disabled={!newGroupName.trim() || !newGroupTokens.trim()}
                                  onClick={handleCreateLocalGroup}
                                >
                                  保存并应用分组
                                </button>
                              </div>
                            </div>
                          </div>
                        </>
                      )}

                      {groupPopoverTab === "category" && (
                        <div className="nr-popover-section">
                          <h4>按平台来源类目标签筛选</h4>
                          <div className="nr-chip-wrap">
                            <button
                              type="button"
                              className={`nr-chip${!props.context.category ? " active" : ""}`}
                              onClick={() => {
                                props.onContextChange({ category: "", page: 1 });
                                setGroupPopoverOpen(false);
                              }}
                            >
                              全部类目
                            </button>
                            {availableCategories.map((cat) => (
                              <button
                                key={cat}
                                type="button"
                                className={`nr-chip${props.context.category === cat ? " active" : ""}`}
                                onClick={() => {
                                  props.onContextChange({ category: cat, page: 1 });
                                  setGroupPopoverOpen(false);
                                }}
                              >
                                {cat}
                              </button>
                            ))}
                          </div>
                          {availableCategories.length === 0 && (
                            <p style={{ fontSize: 12, color: "#6e7e74" }}>当前范围暂无可用类目标签。</p>
                          )}
                        </div>
                      )}

                      {groupPopoverTab === "item" && (
                        <div className="nr-popover-section">
                          <h4>指定 SPU / SKU ID 或商品标题</h4>
                          <div style={{ display: "flex", gap: 6 }}>
                            <input
                              className="nr-search-input"
                              style={{ flex: 1 }}
                              placeholder="输入精确 ID、标题或商家编码"
                              value={itemSearchDraft}
                              onChange={(e) => setItemSearchDraft(e.target.value)}
                            />
                            <button
                              type="button"
                              className="nr-btn nr-btn-primary"
                              onClick={() => {
                                props.onContextChange({ q: itemSearchDraft.trim(), page: 1 });
                                setGroupPopoverOpen(false);
                              }}
                            >
                              应用
                            </button>
                            {props.context.q && (
                              <button
                                type="button"
                                className="nr-btn"
                                onClick={() => {
                                  setItemSearchDraft("");
                                  props.onContextChange({ q: "", page: 1 });
                                }}
                              >
                                清空
                              </button>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>

                <label className="nr-check-pill">
                  <input
                    type="checkbox"
                    checked={showBaselineValues}
                    onChange={(e) => setShowBaselineValues(e.target.checked)}
                  />
                  <span>表格里同时显示对比期数值</span>
                </label>
              </div>
            )}
          </section>
        )}

        {/* Compact Shop Selector Strip (matches screenshot hint) */}
        {view !== "detail" && availableShops.length > 0 && (
          <section className="nr-shop-strip-wrap" aria-label="商品表现店铺快速切换">
            <div className="nr-shop-strip">
              <button
                type="button"
                className={`nr-chip${props.context.outlets.length === 0 ? " active" : ""}`}
                onClick={() =>
                  props.onContextChange({
                    platforms: [],
                    outlets: [],
                    dimension: "spu",
                    product: null,
                    page: 1,
                  })
                }
              >
                看全部店 ({availableShops.length})
              </button>
              {availableShops.map((shopKey) => {
                const [plat, name] = shopKey.split("\u001f");
                const selected = props.context.outlets.length === 1 && props.context.outlets[0] === shopKey;
                return (
                  <button
                    key={shopKey}
                    type="button"
                    className={`nr-chip${selected ? " active" : ""}`}
                    onClick={() =>
                      props.onContextChange({
                        platforms: [plat as "京东" | "天猫"],
                        outlets: [shopKey],
                        dimension: plat === "天猫" ? "spu" : props.context.dimension,
                        product: null,
                        page: 1,
                      })
                    }
                  >
                    <span className="nr-platform-pill" data-platform={plat}>
                      {plat}
                    </span>
                    <span>{name}</span>
                  </button>
                );
              })}
            </div>
            <div className="nr-shop-strip-note">
              <span>
                点「看全部店」看全部授权网店，点具体店铺切换单店；京东与天猫访客口径不同，全部店时访客累计请按单店/单平台对比。
              </span>
              {props.context.category && (
                <span style={{ color: "var(--nr-brand)", fontWeight: 600 }}>
                  当前类目：{props.context.category}{" "}
                  <button
                    type="button"
                    className="nr-btn-ghost"
                    onClick={() => props.onContextChange({ category: "", page: 1 })}
                  >
                    ×
                  </button>
                </span>
              )}
            </div>
          </section>
        )}

        {/* Active Sub-View */}
        {view === "performance" ? (
          <ProductsPerformance
            props={props}
            ui={ui}
            onUi={onUi}
            onContextAvailable={onContextAvailable}
            tableMode={tableMode}
            showBaselineValues={showBaselineValues}
            groupFilter={groupFilter}
            onClearGroupFilter={() => setGroupFilter(null)}
            onRegisterExport={registerExport}
          />
        ) : view === "ranks" ? (
          <ProductsRankingTab props={props} jdShops={jdShops} />
        ) : view === "detail" ? (
          <ProductDetail
            key={JSON.stringify(props.context.product)}
            props={props}
            ui={ui}
            onUi={onUi}
            onContextAvailable={onContextAvailable}
          />
        ) : (
          <ProductsCatalog props={props} ui={ui} onUi={onUi} onShops={onShops} />
        )}
      </div>
    );
  }

  return (
    <div className="netshop-products" data-column="products">
      <div className="np-title-row">
        <div>
          <div className="np-eyebrow">均衡经营台</div>
          <h1>商品表现</h1>
          <p className="np-subtitle">经营表现、单品详情与货品档案</p>
        </div>
        <div className="np-toolbar">
          <button
            type="button"
            onClick={() =>
              props.onNavigate(
                "import",
                props.context.dimension === "sku"
                  ? "jd_sku_daily"
                  : props.context.platforms.length === 1 && props.context.platforms[0] === "京东"
                    ? "jd_spu_daily"
                    : "tmall_product_daily",
              )
            }
          >
            数据导入
          </button>
        </div>
      </div>
      <nav className="np-tabs" aria-label="商品二级页">
        <button
          type="button"
          className={view === "performance" ? "np-active" : ""}
          aria-pressed={view === "performance"}
          onClick={() => {
            if (props.context.product && props.context.returnTo) props.onReturn();
            else props.onContextChange({ product: null, section: "", page: 1 });
          }}
        >
          经营表现
        </button>
        <button
          type="button"
          className={view === "detail" ? "np-active" : ""}
          aria-pressed={view === "detail"}
          disabled={!props.context.product}
        >
          单品详情
        </button>
        <button
          type="button"
          className={view === "catalog" ? "np-active" : ""}
          aria-pressed={view === "catalog"}
          onClick={() => props.onContextChange({ product: null, section: "catalog", page: 1 })}
        >
          货品档案
        </button>
      </nav>
      <InsightFilterBar sticky={false} label="商品经营范围">
        <div className="np-filters">
          <label>
            平台
            <SearchableMultiSelect
              values={props.context.platforms}
              options={[
                { value: "京东", label: "京东" },
                { value: "天猫", label: "天猫" },
              ]}
              ariaLabel="商品平台"
              allLabel="全部授权平台"
              onChange={(values) =>
                props.onContextChange({
                  platforms: values as typeof props.context.platforms,
                  outlets: props.context.outlets.filter(
                    (outlet) => !values.length || values.includes(outlet.split("\u001f")[0]),
                  ),
                  dimension: values.includes("天猫") || values.length === 0 ? "spu" : props.context.dimension,
                  product: null,
                  page: 1,
                })
              }
            />
          </label>
          <label>
            店铺
            <SearchableMultiSelect
              values={props.context.outlets}
              options={availableShops
                .filter(
                  (key) =>
                    !props.context.platforms.length ||
                    props.context.platforms.includes(key.split("\u001f")[0] as "京东" | "天猫"),
                )
                .map((key) => ({ value: key, label: key.replace("\u001f", " · ") }))}
              ariaLabel="商品店铺"
              allLabel="全部授权店铺"
              maxSelections={50}
              onChange={(outlets) => props.onContextChange({ outlets, product: null, page: 1 })}
            />
          </label>
          <label className="np-date-label date-selector">
            本期
            <button
              type="button"
              aria-label="选择商品统计期间"
              aria-expanded={dateOpen}
              disabled={!props.onApplyPeriod}
              onClick={() => setDateOpen((value) => !value)}
            >
              {props.startDate} — {props.endDate}
            </button>
            {dateOpen && props.onApplyPeriod && (
              <StatisticalPeriodPicker
                minDate={minimumDate}
                maxDate={maxDate}
                startDate={props.startDate}
                endDate={props.endDate}
                periodIntent={
                  props.periodKind === "rolling" || props.periodKind === "quarter"
                    ? props.periodKind
                    : undefined
                }
                onCancel={() => setDateOpen(false)}
                onApply={(start, end, intent) => {
                  setDateOpen(false);
                  props.onApplyPeriod?.(start, end, intent);
                }}
              />
            )}
          </label>
          {view !== "catalog" && (
            <label>
              商品维度
              <select
                aria-label="商品经营维度"
                value={props.context.dimension}
                onChange={(event) =>
                  props.onContextChange({ dimension: event.target.value as "sku" | "spu", product: null, page: 1 })
                }
              >
                <option value="spu">SPU</option>
                <option
                  value="sku"
                  disabled={props.context.platforms.length === 0 || props.context.platforms.includes("天猫")}
                >
                  京东SKU
                </option>
              </select>
            </label>
          )}
        </div>
      </InsightFilterBar>
      {view !== "catalog" &&
        (currentPeriods ? (
          <PeriodContext
            periods={currentPeriods}
            previous={props.context.previous}
            yearAgo={props.context.yearAgo}
            dimension={props.context.dimension}
          />
        ) : (
          <p className="np-notice" role="status">
            所选本期 {props.startDate} — {props.endDate} 超出新商品经营的日期范围或期间规则。
          </p>
        ))}
      {view === "performance" ? (
        <ProductsPerformance props={props} ui={ui} onUi={onUi} onContextAvailable={onContextAvailable} />
      ) : view === "detail" ? (
        <ProductDetail
          key={JSON.stringify(props.context.product)}
          props={props}
          ui={ui}
          onUi={onUi}
          onContextAvailable={onContextAvailable}
        />
      ) : (
        <ProductsCatalog props={props} ui={ui} onUi={onUi} onShops={onShops} />
      )}
    </div>
  );
}

export default ProductsColumn;
