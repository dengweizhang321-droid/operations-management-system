"use client";

import { TARGET_BASIS_NOTE } from "@/lib/finance/target-basis-note";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { requestJson } from "@/lib/http/api-client";
import { formatSnapshotAge, readViewSnapshot, writeViewSnapshot } from "@/lib/http/view-cache";
import { decodeBiCockpit, decodeBiFlowReply, decodeBiInventoryReply, flowData, inventoryData, operationsData, type BiCockpit, type BiMetric, type BiSource, type BiFlowMetric } from "@/lib/bi/cockpit-contract";
import { salesRangeMap, skuSalesPeriod, type SalesRangeLabel, type CurrentUser } from "./module-view-shared";
import { buildBiCockpitAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "./ai-page-context-provider";
import styles from "./bi-cockpit-view.module.css";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import type { ShopDrillScope } from "./shell/shop-context";
import type { InsightPlatform } from "@/lib/netshop/insights-contract";
import { netshopOutletKey } from "@/lib/netshop/query-contract";
import SalesDetailDrawer, { detailRowProps, SalesSparkline } from "./sales-detail-drawer";
import type { DetailTarget } from "@/lib/sales/detail-response";
import { AnimatedBarTrendChart } from "./ui/charts/AnimatedBarTrendChart";
import { SectionOutline, type SectionOutlineItem } from "./ui/section-outline";
import { BiCockpitSkeleton, SectionFlowSkeleton } from "./ui/skeleton";
import Dialog from "./ui/dialog";
import { AnalyticsScopePopover, BulletGoalBar, CompositionStackBar } from "./ui/analytics/analytics-primitives";

const count = (n: number | null | undefined) => n == null ? "—" : new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(n);
const money = (n: number | null | undefined) => n == null ? "—" : new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(n / 100);
const compactMoney = (n: number | null | undefined) => n == null ? "—" : Math.abs(n) >= 1_000_000 ? `${new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(n / 1_000_000)}万` : money(n);
const moneyWithUnit = (n: number | null | undefined) => n == null ? "—" : Math.abs(n) >= 1_000_000 ? `${new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(n / 1_000_000)}万元` : `${money(n)}元`;
const rate = (n: number | null | undefined) => n == null ? "不可比" : `${n > 0 ? "+" : ""}${(n * 100).toFixed(1)}%`;
const percent = (n: number | null | undefined) => n == null ? "—" : `${(n * 100).toFixed(1)}%`;

const BUCKET_COLORS = ["#396149", "#d48a29", "#7c6bb8", "#c84b58", "#c43a49", "#94a39b"];

function Card({ id, title, hint, badge, actions, children, platformZone = false }: {
  id?: string; title: string; hint?: string; badge?: ReactNode; actions?: ReactNode; children: ReactNode; platformZone?: boolean;
}) {
  return (
    <section id={id} className={`${styles.card} ui-reveal-section ${platformZone ? styles.platformZone : ""}`}>
      <header className={styles.heading}>
        <div>
          <h2>{title}</h2>
          {badge}
          {hint && <small>{hint}</small>}
        </div>
        {actions}
      </header>
      {children}
    </section>
  );
}

function Missing({ source, text }: { source?: BiSource; text?: string }) {
  const reason: Record<string, string> = {
    source_not_configured: "数据连接尚未完成",
    revision_changed: "数据更新中，请稍后刷新",
    sales_revision_changed: "销售数据正在更新，请刷新后核对",
    source_timeout: "读取超时，请稍后刷新",
    deferred: "正在加载",
    capacity_exceeded: "当前范围超过读取上限，请缩小范围",
  };
  return (
    <div className={styles.empty} role="status">
      {text ?? "暂时无法读取来源数据"}
      {source?.reasonCode && <small>{reason[source.reasonCode] ?? "请核对数据同步情况后重试"}</small>}
    </div>
  );
}

function Trend({ value }: { value: number | null }) {
  return <span className={`${styles.trendVal} ${value === null ? styles.muted : value < 0 ? styles.down : styles.up}`}>{rate(value)}</span>;
}

function relative(a: BiMetric, b: BiMetric, key: "netSalesCents" | "grossProfitCents" | "averageOrderValueCents") {
  const x = a[key], y = b[key];
  return x !== null && y !== null && y > 0 && a.coverage.dateComplete && b.coverage.dateComplete ? (x - y) / y : null;
}

function FlowValue({ metric, ratio = false }: { metric?: BiFlowMetric; ratio?: boolean }) {
  if (!metric || !["available", "partial"].includes(metric.status) || metric.value === null) {
    return <span className={styles.muted} title={metric?.reasonCode ?? "来源未覆盖"}>—</span>;
  }
  return (
    <>
      {ratio ? percent(metric.value) : metric.unit === "CNY_CENT" ? compactMoney(metric.value) : metric.unit === "MULTIPLE" ? metric.value.toFixed(2) : count(metric.value)}
      {metric.status === "partial" && <small className={styles.flowPartialTag} title="仅显示已覆盖的记录，不能当完整经营总量"> 部分覆盖</small>}
    </>
  );
}

function daysBetweenInclusive(startIso: string, endIso: string): number {
  const s = Date.parse(startIso);
  const e = Date.parse(endIso);
  if (!Number.isFinite(s) || !Number.isFinite(e) || e < s) return 0;
  return Math.round((e - s) / 86_400_000) + 1;
}

function calendarMonthEndIso(period: string): string | null {
  const match = /^(\d{4})-(\d{2})$/.exec(period);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  if (month < 1 || month > 12) return null;
  const lastDay = new Date(Date.UTC(year, month, 0)).getUTCDate();
  return `${match[1]}-${match[2]}-${String(lastDay).padStart(2, "0")}`;
}

function remainingDailyNeedHint(goal: BiCockpit["goals"]["periods"][number], asOfDate: string): string | null {
  if (goal.completion === null) return null;
  const diffPp = (goal.completion - goal.pace) * 100;
  if (diffPp >= 0) {
    return `领先时间进度 +${diffPp.toFixed(1)} 个百分点`;
  }
  let extra = "";
  if (goal.kind === "month" && goal.targetCents !== null && goal.actualCents !== null && goal.targetCents > goal.actualCents && asOfDate.startsWith(goal.period)) {
    const monthEnd = calendarMonthEndIso(goal.period);
    if (monthEnd) {
      const totalDays = daysBetweenInclusive(goal.startDate, monthEnd);
      const elapsedDays = daysBetweenInclusive(goal.startDate, asOfDate);
      const remDays = Math.max(0, totalDays - elapsedDays);
      if (remDays > 0) {
        extra = ` · 剩余 ${remDays} 天日均需冲 ${moneyWithUnit(Math.round((goal.targetCents - goal.actualCents) / remDays))}`;
      }
    }
  }
  return `滞后时间进度 ${Math.abs(diffPp).toFixed(1)} 个百分点${extra}`;
}

export type BiNavigateOptions = {
  salesChannelDimension?: "shop" | "channel" | "platform";
  shopScope?: ShopDrillScope;
};

function buildBiShopScope(rawPlatform: string, rawShopPair: string): ShopDrillScope | undefined {
  if (rawShopPair) {
    try {
      const [plat, shopName] = JSON.parse(rawShopPair) as [string, string];
      if ((plat === "京东" || plat === "天猫") && shopName) {
        return { platforms: [plat], outlets: [netshopOutletKey(plat, shopName)] };
      }
    } catch {
      // Ignore malformed option pair and fall back to platform check.
    }
  }
  if (rawPlatform === "京东" || rawPlatform === "天猫") {
    return { platforms: [rawPlatform], outlets: [] };
  }
  return undefined;
}

const GD_RISK_FILTER_OPTIONS = [
  ["all", "全部异常"],
  ["no_stock", "无库存"],
  ["urgent", "紧急补货"],
  ["warning", "补货预警"],
  ["unknown", "积压风险"],
  ["stale", "低周转"],
] as const;

function matchesGdFilter(row: { risk?: string | null; riskLabel: string }, filterKey: string): boolean {
  if (filterKey === "all") return true;
  if (row.risk) return row.risk === filterKey;
  const riskLabel = row.riskLabel;
  if (filterKey === "no_stock") return riskLabel.includes("无库存") || riskLabel.includes("断货");
  if (filterKey === "urgent") return riskLabel.includes("紧急");
  if (filterKey === "warning") return riskLabel.includes("预警");
  if (filterKey === "unknown") return riskLabel.includes("积压");
  if (filterKey === "stale") return riskLabel.includes("低周转") || riskLabel.includes("滞销");
  return true;
}

export default function BiCockpitView({ range, customStartDate, customEndDate, currentUser, authReady = true, onNavigate }: {
  range: SalesRangeLabel; customStartDate: string; customEndDate: string; currentUser?: CurrentUser | null; authReady?: boolean; onNavigate?: (module: "workflow" | "sales" | "inventory" | "shop", importSource?: undefined, view?: ModuleViewKey, options?: BiNavigateOptions) => void;
}) {
  const [platform, setPlatform] = useState(""), [shop, setShop] = useState(""), [mine, setMine] = useState(false);
  const [flowPlatform, setFlowPlatform] = useState(""), [flowShop, setFlowShop] = useState(""), [dimension, setDimension] = useState<"platform" | "shop">("shop");
  const [gdFilter, setGdFilter] = useState<string>("all");
  const [refresh, setRefresh] = useState(0), [result, setResult] = useState<{ key: string; data: BiCockpit; savedAt?: number; fromCache?: boolean } | null>(null);
  const [optionCache, setOptionCache] = useState<{ identity: string; items: BiCockpit["erp"]["options"] }>({ identity: "", items: [] }), [loading, setLoading] = useState(true), [error, setError] = useState("");
  const [detailTarget, setDetailTarget] = useState<DetailTarget | null>(null);
  const [editing, setEditing] = useState(false), [group, setGroup] = useState("");
  const [flowResult, setFlowResult] = useState<{ key: string; source: BiSource; window: { startDate: string; endDate: string } } | null>(null), [flowLoading, setFlowLoading] = useState(false), [flowError, setFlowError] = useState("");
  const [flowRetryNonce, setFlowRetryNonce] = useState(0);
  const [inventoryResult, setInventoryResult] = useState<{ key: string; source: BiSource; salesRevision: string } | null>(null), [inventoryLoading, setInventoryLoading] = useState(false), [inventoryError, setInventoryError] = useState("");
  const generation = useRef(0), flowGeneration = useRef(0), inventoryGeneration = useRef(0), apiRange = salesRangeMap[range];

  const query = useMemo(() => {
    const params = new URLSearchParams({ range: apiRange, mine: mine ? "1" : "0", deferFlow: "1", deferInventory: "1" });
    if (apiRange === "custom") { params.set("startDate", customStartDate); params.set("endDate", customEndDate); }
    if (platform) params.set("platform", platform);
    if (shop) params.set("shop", shop);
    return params.toString();
  }, [apiRange, customStartDate, customEndDate, platform, shop, mine]);

  const identity = JSON.stringify([currentUser?.email, currentUser?.role, currentUser?.scopeRestricted, currentUser?.displayName]);
  const principalKey = currentUser?.email ? identity : "";
  const requestKey = `${identity}:${query}`;
  const cachedEntry = useMemo(
    () => (principalKey ? readViewSnapshot<BiCockpit>(principalKey, "bi-cockpit", query) : null),
    [principalKey, query],
  );
  const options = optionCache.identity === identity ? optionCache.items : (cachedEntry?.value.erp.options ?? []);

  useEffect(() => {
    if (!authReady) return;
    const attempt = ++generation.current, controller = new AbortController();
    setLoading(true);
    setError("");
    void requestJson<unknown>(`/api/bi/cockpit?${query}`, { signal: controller.signal }).then((raw) => {
      const data = decodeBiCockpit(raw);
      if (controller.signal.aborted || attempt !== generation.current) return;
      if (principalKey) writeViewSnapshot(principalKey, "bi-cockpit", query, data, 300_000);
      setResult({ key: requestKey, data, savedAt: Date.now(), fromCache: false });
      setOptionCache({ identity, items: data.erp.options });
    }).catch((reason) => {
      if (!controller.signal.aborted && attempt === generation.current) setError(reason instanceof Error ? reason.message : "BI读取失败");
    }).finally(() => {
      if (attempt === generation.current) setLoading(false);
    });
    return () => controller.abort();
  }, [authReady, query, requestKey, identity, principalKey, refresh]);

  const data = result?.key === requestKey ? result.data : (cachedEntry?.value ?? null);
  const showingCached = result?.key !== requestKey && Boolean(cachedEntry);
  const biAiDetails = useMemo(
    () => buildBiCockpitAiPageDetails({
      window: data?.erp.periods.current ?? null,
      fallbackPeriod: skuSalesPeriod(range, customStartDate, customEndDate),
      periodKind: apiRange,
      platform,
      shop,
      mine,
      flowPlatform,
      flowShop,
      dimension,
      gdFilter,
      gdFilterLabel: GD_RISK_FILTER_OPTIONS.find(([key]) => key === gdFilter)?.[1],
    }),
    [apiRange, customEndDate, customStartDate, data?.erp.periods.current, dimension, flowPlatform, flowShop, gdFilter, mine, platform, range, shop],
  );
  useAiPageDetails("dashboard", biAiDetails);

  const flowQuery = useMemo(() => {
    const params = new URLSearchParams(query);
    params.delete("mine");
    if (flowPlatform) params.set("flowPlatform", flowPlatform);
    if (flowShop) params.set("flowShop", flowShop);
    return params.toString();
  }, [query, flowPlatform, flowShop]);
  const flowKey = `${identity}:${flowQuery}`;
  const cachedFlowEntry = useMemo(
    () => (principalKey ? readViewSnapshot<{ source: BiSource; window: { startDate: string; endDate: string } }>(principalKey, "bi-flow", flowQuery) : null),
    [principalKey, flowQuery],
  );

  useEffect(() => {
    if (!authReady) return;
    const attempt = ++flowGeneration.current, controller = new AbortController();
    setFlowLoading(true);
    setFlowError("");
    void requestJson<unknown>(`/api/bi/flow?${flowQuery}`, { signal: controller.signal }).then((raw) => {
      const reply = decodeBiFlowReply(raw);
      if (controller.signal.aborted || attempt !== flowGeneration.current) return;
      const entry = { source: reply.source, window: reply.window };
      if (principalKey) writeViewSnapshot(principalKey, "bi-flow", flowQuery, entry, 300_000);
      setFlowResult({ key: flowKey, ...entry });
    }).catch((reason) => {
      if (!controller.signal.aborted && attempt === flowGeneration.current) setFlowError(reason instanceof Error ? reason.message : "流量读取失败");
    }).finally(() => {
      if (attempt === flowGeneration.current) setFlowLoading(false);
    });
    return () => controller.abort();
  }, [authReady, flowQuery, flowKey, principalKey, refresh, flowRetryNonce]);

  const inventoryQuery = useMemo(() => {
    const params = new URLSearchParams(query);
    for (const key of ["mine", "platform", "shop", "deferFlow", "deferInventory"]) params.delete(key);
    return params.toString();
  }, [query]);
  const inventoryKey = `${identity}:${inventoryQuery}`;
  const cachedInventoryEntry = useMemo(
    () => (principalKey ? readViewSnapshot<{ source: BiSource; salesRevision: string }>(principalKey, "bi-inventory", inventoryQuery) : null),
    [principalKey, inventoryQuery],
  );

  useEffect(() => {
    if (!authReady) return;
    const attempt = ++inventoryGeneration.current, controller = new AbortController();
    setInventoryLoading(true);
    setInventoryError("");
    void requestJson<unknown>(`/api/bi/inventory?${inventoryQuery}`, { signal: controller.signal }).then((raw) => {
      const reply = decodeBiInventoryReply(raw);
      if (controller.signal.aborted || attempt !== inventoryGeneration.current) return;
      const entry = { source: reply.source, salesRevision: reply.salesRevision };
      if (principalKey && reply.source.status === "ready") writeViewSnapshot(principalKey, "bi-inventory", inventoryQuery, entry, 300_000);
      setInventoryResult({ key: inventoryKey, ...entry });
    }).catch((reason) => {
      if (!controller.signal.aborted && attempt === inventoryGeneration.current) setInventoryError(reason instanceof Error ? reason.message : "库存读取失败");
    }).finally(() => {
      if (attempt === inventoryGeneration.current) setInventoryLoading(false);
    });
    return () => controller.abort();
  }, [authReady, inventoryQuery, inventoryKey, principalKey, refresh]);

  const activeFlowRecord = flowResult?.key === flowKey ? flowResult : cachedFlowEntry?.value ?? null;
  const scopePopover = data && (
    <AnalyticsScopePopover label="口径与版本" title="BI 驾驶舱四域独立口径与修订号">
      <p style={{ margin: "0 0 6px" }}>• <strong>ERP 销售域</strong>：吉客云日销售明细（排除刷刷仓）；净销售额含配件，大毛利率 = (净销 − 货品成本) ÷ 净销（不扣费用），客单价 = 剔除配件净销 ÷ 净数量。</p>
      <p style={{ margin: "0 0 6px" }}>• <strong>经营主目标</strong>：{data.goals.disclosure}。时间进度竖针仅供对照，缺源不补零。</p>
      <p style={{ margin: "0 0 6px" }}>• <strong>库存域</strong>：仅计京东仓、天猫履约仓（菜鸟）、精确广东仓与自营仓，周转严格大于 180 天判低周转。</p>
      <p style={{ margin: 0 }}>• <strong>网店流量域</strong>：SPU 商品×日纯平台口径，访客累计不去重，跨平台推广归因不同不合并 ROI。</p>
    </AnalyticsScopePopover>
  );

  const controls = (
    <div className={styles.controls}>
      {showingCached && loading && (
        <span className="swr-refresh-pill" role="status">
          <i className="swr-refresh-dot" aria-hidden="true" />
          上次结果（{formatSnapshotAge(cachedEntry?.savedAt)}）· 后台同步中
        </span>
      )}
      <label>
        平台
        <select value={platform} onChange={(event) => { setPlatform(event.target.value); setShop(""); setFlowPlatform(""); setFlowShop(""); }}>
          <option value="">全部平台</option>
          {[...new Set(options.map((row) => row.platform))].map((value) => <option key={value}>{value}</option>)}
        </select>
      </label>
      <label>
        店铺
        <select value={shop} onChange={(event) => { setShop(event.target.value); setFlowPlatform(""); setFlowShop(""); }} disabled={!platform}>
          <option value="">全部店铺</option>
          {options.filter((row) => row.platform === platform).map((row) => <option key={row.shop}>{row.shop}</option>)}
        </select>
      </label>
      {scopePopover}
      <button onClick={() => setRefresh((n) => n + 1)} disabled={loading}>{loading ? "读取中…" : "刷新"}</button>
    </div>
  );

  if (!data) {
    if (error) {
      return (
        <div className={styles.root}>
          <div className={styles.toolbar}>{controls}</div>
          <section className={styles.empty} role="alert">
            <strong>BI经营驾驶舱暂不可用</strong>
            <p>{error}</p>
            <button onClick={() => setRefresh((n) => n + 1)}>重新读取</button>
          </section>
        </div>
      );
    }
    return (
      <div className={styles.root}>
        <div className={styles.toolbar}>{controls}</div>
        <BiCockpitSkeleton stageText={activeFlowRecord ? "网店流量已就绪，正在并行汇总 ERP 销售、目标、库存与待办…" : "正在并行读取 ERP 销售、经营目标、库存健康、运营待办与网店流量…"} />
      </div>
    );
  }

  const erp = data.erp, current = erp.sales.current;
  const flowWindowMismatch = Boolean(activeFlowRecord && (activeFlowRecord.window.startDate !== erp.periods.current.startDate || activeFlowRecord.window.endDate !== erp.periods.current.endDate));
  const localFlowSource: BiSource = flowWindowMismatch
    ? { source: "flow", status: "unavailable", revision: null, reasonCode: "revision_changed", data: null }
    : activeFlowRecord
      ? activeFlowRecord.source
      : { source: "flow", status: "unavailable", revision: null, reasonCode: flowLoading ? "deferred" : undefined, data: null };
  const effectiveFlowError = flowWindowMismatch ? "经营日期已变化，请刷新驾驶舱" : flowError;

  const activeInventoryRecord = inventoryResult?.key === inventoryKey ? inventoryResult : cachedInventoryEntry?.value ?? null;
  const localInventorySource: BiSource = activeInventoryRecord
    ? activeInventoryRecord.salesRevision === data.sourceRevisions.salesErp
      ? activeInventoryRecord.source
      : { source: "inventory", status: "unavailable", revision: null, reasonCode: inventoryLoading ? "deferred" : "sales_revision_changed", data: null }
    : { source: "inventory", status: "unavailable", revision: null, reasonCode: inventoryLoading ? "deferred" : inventoryError ? "source_unavailable" : undefined, data: null };

  const ops = operationsData(data.sources.operations), inventory = inventoryData(localInventorySource), flow = flowData(localFlowSource);
  const detailQuery = new URLSearchParams({
    startDate: erp.periods.current.startDate,
    endDate: erp.periods.current.endDate,
    previousStartDate: erp.periods.previous.startDate,
    previousEndDate: erp.periods.previous.endDate,
    identityMode: "category",
  });
  if (platform) detailQuery.set("platform", platform);
  if (shop) detailQuery.set("outlet", `${platform}\u001f${shop}`);

  const declines = erp.shops.filter((row) => row.yoy !== null && row.yoy < 0);
  const unknownShops = erp.shops.filter((row) => row.yoy === null).length;
  const defaultOpsGroup = ops?.groups.find((row) => row.total > 0) ?? ops?.groups[0];
  const activeGroup = ops?.groups.find((row) => row.key === group) ?? defaultOpsGroup;
  const flowRows = dimension === "shop"
    ? flow?.shops.map((row) => ({ name: row.shopName, platform: row.platform, metrics: row.metrics }))
    : flow?.platforms.map((row) => ({ name: row.platform, platform: row.platform, metrics: row.metrics }));

  const change = (key: "netSalesCents" | "grossProfitCents" | "averageOrderValueCents") => (
    <small>环比 <Trend value={relative(current, erp.sales.previous, key)} /> · 同比 <Trend value={relative(current, erp.sales.yearAgo, key)} /></small>
  );
  const action = <M extends "workflow" | "sales" | "inventory" | "shop">(module: M, text: string, view?: ModuleViewKey<M>, options?: BiNavigateOptions, secondary = false) =>
    onNavigate && <button type="button" className={`${styles.link}${secondary ? ` ${styles.linkSecondary}` : ""}`} onClick={() => onNavigate(module, undefined, view, options)}>{text} ›</button>;
  const activeFlowScope = buildBiShopScope(flowPlatform || platform, flowShop);
  const dailyBarItems = erp.sales.daily.map((day) => ({
    key: day.date,
    label: day.date.slice(5),
    value: day.netSalesCents ?? 0,
    tooltipTitle: day.date,
    tooltipValue: `${money(day.netSalesCents)} 元`,
  }));

  const flowSectionStatus: SectionOutlineItem["status"] = flowLoading && !flow
    ? "loading"
    : effectiveFlowError || (localFlowSource.status === "unavailable" && localFlowSource.reasonCode && localFlowSource.reasonCode !== "deferred")
      ? "error"
      : "ready";

  const outlineItems: SectionOutlineItem[] = [
    { id: "bi-sec-goals", label: "目标进度", status: data.sources.targets.status === "ready" ? "ready" : "idle" },
    { id: "bi-sec-sales", label: "本期经营与趋势", status: "ready" },
    { id: "bi-sec-shops", label: "店铺同比下滑", status: "ready" },
    { id: "bi-sec-guangdong", label: "广东仓异常", status: inventory ? "ready" : inventoryLoading ? "loading" : "error" },
    { id: "bi-sec-ops", label: "待处理", status: ops ? "ready" : "error" },
    { id: "bi-sec-categories", label: "类目经营表现", status: "ready" },
    { id: "bi-sec-inventory", label: "库存健康", status: inventory ? "ready" : inventoryLoading ? "loading" : "error" },
    { id: "bi-sec-flow", label: "网店流量与转化", status: flowSectionStatus },
  ];

  const totalBucketValue = inventory
    ? Math.max(1, inventory.buckets.reduce((sum, item) => sum + Math.max(0, item.knownStockValueCents ?? 0), 0))
    : 1;
  const inventorySegments = inventory
    ? inventory.buckets.map((row, idx) => ({
        key: row.label,
        label: row.label,
        value: Math.max(0, row.knownStockValueCents ?? 0),
        shareRate: Math.max(0, row.knownStockValueCents ?? 0) / totalBucketValue,
        displayValue: moneyWithUnit(row.knownStockValueCents),
        subText: `${row.positions}仓位`,
        color: BUCKET_COLORS[idx % BUCKET_COLORS.length],
      }))
    : [];

  const gdReturned = inventory ? (inventory.guangdong.returned ?? inventory.guangdong.items.length) : 0;
  const gdAnomalyTotal = inventory
    ? (inventory.guangdong.counts.no_stock ?? 0)
      + (inventory.guangdong.counts.urgent ?? 0)
      + (inventory.guangdong.counts.warning ?? 0)
      + (inventory.guangdong.counts.unknown ?? 0)
      + (inventory.guangdong.counts.stale ?? 0)
    : 0;
  const visibleGdItems = inventory
    ? inventory.guangdong.items.filter((row) => matchesGdFilter(row, gdFilter))
    : [];
  const activeGdFilterLabel = GD_RISK_FILTER_OPTIONS.find(([key]) => key === gdFilter)?.[1] ?? "全部异常";
  const activeGdFilterTotal = inventory
    ? (gdFilter === "all" ? gdAnomalyTotal : (inventory.guangdong.counts[gdFilter] ?? 0))
    : 0;

  const totalCatSales = (current.netSalesCents !== null && current.netSalesCents > 0)
    ? current.netSalesCents
    : Math.max(1, erp.categories.reduce((sum, row) => sum + Math.max(0, row.current.netSalesCents ?? 0), 0));

  return (
    <div className={styles.root} aria-busy={loading}>
      <div className={styles.toolbar}>
        <div className={styles.toolbarTitle}>
          <span className="ar-live-dot" aria-hidden="true" />
          <strong>综合经营驾驶舱</strong>
          <small>经营周期 {erp.periods.current.startDate} — {erp.periods.current.endDate} · ERP日销售口径</small>
        </div>
        {controls}
      </div>

      <SectionOutline items={outlineItems} ariaLabel="经营驾驶舱板块大纲" />
      {error && <p className={styles.notice} role="alert">{error}；当前仍显示本范围上一次成功结果。</p>}

      {/* 第一层：目标双轨子弹图 + 本期 ERP 5大KPI与日走势 */}
      <div className={styles.tier1}>
        <Card
          id="bi-sec-goals"
          title="目标进度"
          hint={`ERP净销售 · 截至 ${erp.periods.asOfDate}`}
          actions={
            <div className={styles.actionLinks}>
              {action("sales", "目标进度情况", "targets", undefined, true)}
              {currentUser?.role === "admin" && (
                <button type="button" className={styles.link} disabled={data.sources.targets.status !== "ready"} onClick={() => setEditing(true)}>
                  设置经营目标 ›
                </button>
              )}
            </div>
          }
        >
          <div className={styles.goals}>
            {data.goals.periods.map((goal) => {
              const compLabel = goal.completion === null
                ? goal.targetStatus === "not_set"
                  ? "未设目标"
                  : goal.targetStatus === "source_unavailable"
                    ? "目标未读取"
                    : goal.targetStatus === "zero_target"
                      ? "目标为0"
                      : "进度待核对"
                : percent(goal.completion);
              return (
                <BulletGoalBar
                  key={goal.kind}
                  label={goal.kind === "year" ? `${goal.period} 年目标` : `${goal.period} 月目标`}
                  actualText={moneyWithUnit(goal.actualCents)}
                  targetText={goal.targetCents !== null ? `/ 目标 ${moneyWithUnit(goal.targetCents)}` : "/ 尚未配置目标"}
                  completion={goal.completion}
                  completionLabel={compLabel}
                  pace={goal.pace}
                  paceLabel={`时间 ${percent(goal.pace)}`}
                  deficitHint={remainingDailyNeedHint(goal, erp.periods.asOfDate)}
                  tone={goal.kind === "year" ? "teal" : "brand"}
                  footerRight={
                    <span>
                      {goal.kind === "year" ? (
                        <>较上月末 {goal.progressChangePp === null ? "不可比" : `${goal.progressChangePp >= 0 ? "+" : ""}${goal.progressChangePp.toFixed(1)}pp`} · </>
                      ) : (
                        <>环比 <Trend value={goal.mom} /> · </>
                      )}
                      同比 <Trend value={goal.yoy} />
                    </span>
                  }
                  notes={
                    <>
                      {!goal.actualCoverageComplete && <small className={styles.muted}>已导入日期覆盖不足，暂不计算完成率</small>}
                      {goal.targetedShops > 0 && !goal.companyTarget && <small className={styles.muted}>仅 {goal.targetedShops} 个已配置目标店铺进入目标进度</small>}
                    </>
                  }
                />
              );
            })}
          </div>
          <details className={styles.explain}>
            <summary>目标口径说明</summary>
            {data.goals.disclosure}。时间进度竖线仅供对照。
          </details>
        </Card>

        <Card
          id="bi-sec-sales"
          title={apiRange === "month" && erp.periods.current.startDate.slice(0, 7) === data.goals.periods.find((row) => row.kind === "month")?.period ? "本月经营" : "本期经营"}
          hint="ERP日销售 · 金额单位：元"
          actions={
            <div className={styles.actionLinks}>
              {action("sales", "查看销售明细", "overview")}
              {action("sales", "财报分析", "finance", undefined, true)}
            </div>
          }
        >
          <div className={styles.metrics}>
            <article><span>净销售额（含配件）</span><strong>{compactMoney(current.netSalesCents)}</strong>{change("netSalesCents")}</article>
            <article><span>大毛利</span><strong>{compactMoney(current.grossProfitCents)}</strong>{change("grossProfitCents")}</article>
            <article><span>大毛利率</span><strong>{percent(current.grossMarginRate)}</strong><small>净销售额 − 销售成本</small></article>
            <article><span>客单价</span><strong>{money(current.averageOrderValueCents)}</strong>{change("averageOrderValueCents")}<small>净销售额（剔除配件）/ 净数量</small></article>
            <article><span>退款金额 / 比例</span><strong>{compactMoney(current.refundCents)}</strong><small>{percent(current.refundRate)} · 正向销售额为基数</small></article>
          </div>
          {current.missingOrderNoRows !== null && current.missingOrderNoRows > 0 && (
            <p className={styles.notice}>有 {count(current.missingOrderNoRows)} 行缺少可信原订单号，可信原订单组数暂不可用（不影响客单价）。</p>
          )}
          {dailyBarItems.length > 0 && (
            <div style={{ margin: "12px 0 8px" }}>
              <AnimatedBarTrendChart items={dailyBarItems} ariaLabel="ERP每日净销售趋势" seriesLabel="ERP净销售" height={172} formatAxisValue={(value) => compactMoney(value)} />
            </div>
          )}
          <small className={styles.muted}>
            环比：{erp.periods.previous.startDate} — {erp.periods.previous.endDate}；同比：{erp.periods.yearAgo.startDate} — {erp.periods.yearAgo.endDate}。已导入 {current.coverage.observedDays}/{current.coverage.expectedDays} 个经营日期。
          </small>
        </Card>
      </div>

      {/* 第二层：三联异常救火雷达（店铺同比下滑 + 广东仓异常 + 运营待处理） */}
      <div className={styles.tier2}>
        <Card
          id="bi-sec-shops"
          title="店铺净销售同比下滑"
          badge={declines.length > 0 ? <span className="ar-badge ar-badge-danger">{declines.length} 家下滑</span> : undefined}
          hint="严重 ≤−20% · 预警 ≤−10%"
          actions={action("sales", "查看店铺经营", "channel", { salesChannelDimension: "shop" })}
        >
          <div className={styles.table}>
            <table data-column-filter-scope={declines.length > 20 ? "none" : "full"}>
              <thead>
                <tr><th>店铺</th><th>本期净销售（含配件）</th><th>同比</th><th>级别</th></tr>
              </thead>
              <tbody>
                {declines.slice(0, 20).map((row) => {
                  const severe = row.yoy !== null && row.yoy <= -0.2;
                  const warn = row.yoy !== null && row.yoy <= -0.1 && !severe;
                  const barW = row.yoy !== null ? Math.min(100, Math.abs(row.yoy) * 260) : 0;
                  return (
                    <tr key={row.key} {...detailRowProps(() => setDetailTarget({ kind: "shop", platform: row.platform, shop: row.name }))}>
                      <td>{row.name}<span className="sales-detail-chevron" aria-hidden="true">›</span><small>{row.platform}</small></td>
                      <td>{compactMoney(row.current.netSalesCents)}</td>
                      <td>
                        <Trend value={row.yoy} />
                        <div className="ar-neg-bar"><i style={{ width: `${barW.toFixed(0)}%` }} /></div>
                      </td>
                      <td>
                        <span className={`ar-badge ${severe ? "ar-badge-danger" : warn ? "ar-badge-warn" : "ar-badge-neutral"}`}>
                          {severe ? "严重" : warn ? "预警" : "关注"}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {!declines.length && <Missing text={unknownShops ? "当前可比较店铺暂无下滑；仍有店铺待核对" : "当前可比较店铺暂无同比下滑"} />}
          <small className={styles.muted}>下滑 {declines.length} 家 · 不可比 {unknownShops} 家{declines.length > 20 ? "；显示下滑最明显的 20 家" : ""}</small>
        </Card>

        <Card
          id="bi-sec-guangdong"
          title="广东仓异常"
          hint="复用生产周期、安全天数及人工设置"
          actions={action("inventory", "进入广东仓监控", "guangdong")}
        >
          {!inventory ? (
            <Missing source={localInventorySource} />
          ) : (
            <>
              <div className={styles.gdFilterBar} role="group" aria-label="广东仓异常状态筛选">
                {GD_RISK_FILTER_OPTIONS.map(([key, label]) => {
                  const cnt = key === "all" ? gdAnomalyTotal : (inventory.guangdong.counts[key] ?? 0);
                  return (
                    <button
                      key={key}
                      type="button"
                      className={styles.gdFilterBtn}
                      aria-pressed={gdFilter === key}
                      onClick={() => setGdFilter(key)}
                    >
                      {label} {count(cnt)}
                    </button>
                  );
                })}
              </div>
              <div className={styles.table}>
                <table data-column-filter-scope={inventory.guangdong.truncated ? "none" : "full"}>
                  <thead>
                    <tr><th>货品</th><th>可用</th><th>覆盖/周期(天)</th><th>异常</th></tr>
                  </thead>
                  <tbody>
                    {visibleGdItems.map((row) => (
                      <tr key={row.productCode}>
                        <td>
                          {row.productName}
                          <small>{row.productCode}</small>
                          {row.unseenArrivalPlainNote && (
                            <small className="stock-wait" style={{ maxWidth: "240px", textAlign: "left", whiteSpace: "normal" }}>
                              {row.unseenArrivalPlainNote}
                            </small>
                          )}
                        </td>
                        <td>{count(row.availableQuantity)}</td>
                        <td>{row.turnoverDays === null ? "—" : row.turnoverDays.toFixed(1)} / {count(row.leadDays)}</td>
                        <td>
                          <span className={`ar-badge ${row.risk === "no_stock" || row.risk === "urgent" || (!row.risk && (row.riskLabel.includes("无库存") || row.riskLabel.includes("断货") || row.riskLabel.includes("紧急"))) ? "ar-badge-danger" : row.risk === "warning" || (!row.risk && row.riskLabel.includes("预警")) ? "ar-badge-warn" : "ar-badge-purple"}`}>
                            {row.riskLabel}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {inventory.guangdong.watchCount === 0 ? (
                <Missing text="尚未配置广东仓监控货品" />
              ) : visibleGdItems.length === 0 ? (
                <Missing text={inventory.guangdong.truncated && activeGdFilterTotal > 0 ? `风险优先前 ${count(gdReturned)} 项中暂无「${activeGdFilterLabel}」（全库共 ${count(activeGdFilterTotal)} 项），请进入广东仓监控查看完整列表` : `当前暂无「${activeGdFilterLabel}」货品`} />
              ) : null}
              <small className={styles.muted}>
                异常 {count(gdAnomalyTotal)} 项 / 监控 {inventory.guangdong.watchCount} 项 · 参数待核对 {inventory.guangdong.pendingCount} 项{inventory.guangdong.truncated ? `；下表仅展示风险优先前 ${count(gdReturned)} 项` : ""}{gdFilter !== "all" && visibleGdItems.length > 0 && visibleGdItems.length < activeGdFilterTotal ? ` · 当前「${activeGdFilterLabel}」展示 ${count(visibleGdItems.length)} / ${count(activeGdFilterTotal)} 项` : ""}
              </small>
            </>
          )}
        </Card>

        <Card
          id="bi-sec-ops"
          title="待处理"
          badge={ops && ops.uniqueAttentionCount > 0 ? <span className="ar-badge ar-badge-warn">关注 {count(ops.uniqueAttentionCount)} 项</span> : undefined}
          hint="公司工作计划 · 新品上架"
          actions={
            <button type="button" className={styles.link} aria-pressed={mine} onClick={() => { setMine(!mine); setGroup(""); }}>
              {mine ? "我的事项" : "全部事项"} ⇄
            </button>
          }
        >
          {!ops ? (
            <Missing source={data.sources.operations} />
          ) : (
            <>
              <div className={styles.pending}>
                {ops.groups.map((row) => (
                  <button
                    type="button"
                    key={row.key}
                    onClick={() => setGroup(row.key === group ? "" : row.key)}
                    aria-pressed={activeGroup?.key === row.key}
                  >
                    <span>{row.label}</span>
                    <strong className={row.total ? styles.risk : ""}>{count(row.total)}</strong>
                  </button>
                ))}
              </div>
              <small className={styles.muted}>关注事项去重 {count(ops.uniqueAttentionCount)} 项 · 7天无业务进展</small>
              {activeGroup && (
                <div className={styles.taskList}>
                  <strong>{activeGroup.label}</strong>
                  {activeGroup.items.length
                    ? activeGroup.items.slice(0, 6).map((item) => (
                        <p key={item.id}>
                          {item.title}
                          <small>{item.owner || "待分配"} · {item.dueDate ?? "待排期"}</small>
                        </p>
                      ))
                    : <p>暂无事项</p>}
                  {activeGroup.truncated && (
                    <small>这里只显示前项；更多请进入{activeGroup.kind === "launch" ? "新品上架" : "工作计划"}</small>
                  )}
                </div>
              )}
              <div className={styles.opsActions}>
                {activeGroup?.kind === "launch" ? (
                  <>
                    {action("workflow", "进入新品上架", "launch")}
                    {action("workflow", "进入工作计划", "plan", undefined, true)}
                  </>
                ) : (
                  <>
                    {action("workflow", "进入工作计划", "plan")}
                    {action("workflow", "进入新品上架", "launch", undefined, true)}
                  </>
                )}
              </div>
            </>
          )}
        </Card>
      </div>

      {/* 第三层：左 ERP 类目结构 + 公司库存健康，右 微绿底纯平台网店流量物理隔离 */}
      <div className={styles.tier3}>
        <div className={styles.tier3Left}>
          <Card
            id="bi-sec-categories"
            title="类目经营表现"
            hint="吉客云货品分类 · 净销售额（含配件，单位：元）"
            actions={action("sales", "查看品类分析", "category")}
          >
            <div className={styles.table}>
              <table>
                <thead>
                  <tr><th>类目与份额</th><th>本期净销售（含配件）</th><th>环比</th><th>同比</th><th>本期走势</th></tr>
                </thead>
                <tbody>
                  {erp.categories.map((row) => {
                    const netCents = row.current.netSalesCents;
                    const isPositive = netCents !== null && netCents > 0;
                    const rawSharePct = isPositive ? (netCents / totalCatSales) * 100 : null;
                    const barPct = rawSharePct !== null ? Math.max(2, Math.min(100, rawSharePct)) : 0;
                    return (
                      <tr key={row.name} {...detailRowProps(() => setDetailTarget({ kind: "category", category: row.name }))}>
                        <td>
                          {row.name}
                          <span className="sales-detail-chevron" aria-hidden="true">›</span>
                          <div className="ar-inline-bar"><i style={{ width: `${barPct.toFixed(0)}%` }} /></div>
                        </td>
                        <td>{compactMoney(netCents)}<small>{rawSharePct === null ? "—" : `${rawSharePct.toFixed(1)}%`}</small></td>
                        <td><Trend value={row.mom} /></td>
                        <td><Trend value={row.yoy} /></td>
                        <td><SalesSparkline points={row.daily} label="本期最近 30 天净销售走势" /></td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {!erp.categories.length && <Missing text="当前范围暂无已导入类目销售记录" />}
            <small className={styles.muted}>优先吉客云货品主数据类目，未匹配时保留销售源类目；“未分类”单独展示。</small>
          </Card>

          <Card
            id="bi-sec-inventory"
            title="库存健康"
            hint={`公司库存最新快照 ${inventory?.snapshotDate ?? "暂无"}`}
            actions={
              <div className={styles.actionLinks}>
                {action("inventory", "查看库存预警", "overview")}
                {action("inventory", "库龄分析", "age", undefined, true)}
                {action("inventory", "滞销清理", "stale", undefined, true)}
              </div>
            }
          >
            {!inventory || !inventory.hasInventory ? (
              <Missing source={localInventorySource} text={inventory ? "尚无库存快照" : undefined} />
            ) : (
              <>
                <div className={styles.stockStats}>
                  <article>
                    <span>已知成本库存货值</span>
                    <strong>{compactMoney(typeof inventory.metrics.knownStockValueCents === "number" ? inventory.metrics.knownStockValueCents : null)}<small>元</small></strong>
                  </article>
                  <article>
                    <span>已识别&gt;90天 / 无销量货值占比</span>
                    <strong>{percent(inventory.riskShareKnown)}</strong>
                  </article>
                </div>
                <CompositionStackBar segments={inventorySegments} compact ariaLabel="全司四大履约仓健康货值分布" />
                {inventory.stale && <p className={styles.notice}>库存快照超过3天，请先核对同步状态。</p>}
                <small className={styles.muted}>
                  成本覆盖 {percent(typeof inventory.metrics.costCoverageRate === "number" ? inventory.metrics.costCoverageRate : null)} · 销量匹配 {percent(typeof inventory.metrics.salesDemandMatchRate === "number" ? inventory.metrics.salesDemandMatchRate : null)}；原30日正向出库口径。
                </small>
              </>
            )}
          </Card>
        </div>

        <Card
          id="bi-sec-flow"
          title="网店流量与转化"
          badge={<span className="ar-badge ar-badge-brand">纯平台 SPU 口径 · 独立于 ERP</span>}
          hint="SPU商品日 · 平台成交口径 · 与经营选期一致"
          platformZone
          actions={
            <div className={styles.actionLinks}>
              {action("shop", "进入店铺分析", "analysis", activeFlowScope ? { shopScope: activeFlowScope } : undefined)}
              {dimension === "platform" && action("shop", "平台对比", "platforms", undefined, true)}
              {action("shop", "商品表现", "products", activeFlowScope ? { shopScope: activeFlowScope } : undefined, true)}
              {action("shop", "推广分析", "promotion", activeFlowScope ? { shopScope: activeFlowScope } : undefined, true)}
            </div>
          }
        >
          <div className={styles.flowControls}>
            <label>
              平台
              <select value={flowPlatform} onChange={(event) => { setFlowPlatform(event.target.value); setFlowShop(""); }}>
                <option value="">全部适用平台</option>
                {["京东", "天猫"].filter((value) => !platform || platform === value).map((value) => <option key={value}>{value}</option>)}
              </select>
            </label>
            <label>
              店铺
              <select value={flowShop} onChange={(event) => { const pair = event.target.value; setFlowShop(pair); if (pair) setFlowPlatform((JSON.parse(pair) as [string, string])[0]); }} disabled={!flow || flow.status !== "ready"}>
                <option value="">全部适用店铺</option>
                {flow?.options.map((row) => <option key={`${row.platform}:${row.shopName}`} value={JSON.stringify([row.platform, row.shopName])}>{row.platform} · {row.shopName}</option>)}
              </select>
            </label>
            <div className={styles.segment}>
              {(["platform", "shop"] as const).map((value) => (
                <button type="button" key={value} aria-pressed={dimension === value} onClick={() => setDimension(value)}>
                  按{value === "platform" ? "平台" : "店铺"}
                </button>
              ))}
            </div>
          </div>

          {!flow || flow.status !== "ready" ? (
            flowLoading ? (
              <SectionFlowSkeleton />
            ) : effectiveFlowError ? (
              <div className="ui-section-inline-error" role="alert">
                <div>
                  <strong>网店流量模块读取失败</strong>
                  <p>{effectiveFlowError}（上方经营、库存与待办不受影响）</p>
                </div>
                <button type="button" onClick={() => setFlowRetryNonce((n) => n + 1)}>重新加载网店流量</button>
              </div>
            ) : (
              <Missing
                source={localFlowSource}
                text={flow?.reasonCode === "erp_store_mapping_unverified" ? "ERP店铺与平台店铺映射尚未确认，请先核对映射" : flow?.reasonCode === "parent_platform_unmapped" ? "当前ERP平台尚未接入网店流量来源" : undefined}
              />
            )
          ) : (
            <div className="ui-reveal-section">
              <div className={styles.flowStats}>
                {[
                  ["访客累计", "visitors", false],
                  ["累计成交转化率", "conversion", true],
                  ["平台成交额（元）", "payment", false],
                  ["推广占比", "spendRate", true],
                ].map(([label, key, ratio]) => (
                  <article key={String(key)}>
                    <span>{label}</span>
                    <strong><FlowValue metric={flow.summary[String(key)]} ratio={Boolean(ratio)} /></strong>
                    <small>
                      环比 {flow.comparisons?.[String(key)]?.status === "available"
                        ? flow.comparisons[String(key)].method === "percentage_points"
                          ? `${flow.comparisons[String(key)].value?.toFixed(1)} 个百分点`
                          : rate(flow.comparisons[String(key)].value)
                        : "不可比"}
                    </small>
                  </article>
                ))}
              </div>
              <div className={styles.table}>
                <table>
                  <thead>
                    <tr><th>{dimension === "platform" ? "平台" : "店铺"}</th><th>访客累计</th><th>转化率</th><th>推广 ROI</th></tr>
                  </thead>
                  <tbody>
                    {flowRows?.map((row) => {
                      const validPlat = row.platform === "京东" || row.platform === "天猫" ? (row.platform as InsightPlatform) : null;
                      const rowScope: ShopDrillScope | undefined = validPlat
                        ? (dimension === "shop" ? { platforms: [validPlat], outlets: [netshopOutletKey(validPlat, row.name)] } : { platforms: [validPlat], outlets: [] })
                        : undefined;
                      const targetView: ModuleViewKey<"shop"> = dimension === "platform" ? "platforms" : "analysis";
                      return (
                        <tr
                          key={`${row.platform}:${row.name}`}
                          className={onNavigate && rowScope ? styles.flowRowAction : undefined}
                          tabIndex={onNavigate && rowScope ? 0 : undefined}
                          onClick={onNavigate && rowScope ? () => onNavigate("shop", undefined, targetView, { shopScope: rowScope }) : undefined}
                          onKeyDown={onNavigate && rowScope ? (event) => { if (event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); onNavigate("shop", undefined, targetView, { shopScope: rowScope }); } } : undefined}
                        >
                          <td>
                            {row.name}
                            {onNavigate && rowScope && <span className="sales-detail-chevron" aria-hidden="true">›</span>}
                            {dimension === "shop" && <small>{row.platform}</small>}
                          </td>
                          <td><FlowValue metric={row.metrics.visitors} /></td>
                          <td><FlowValue metric={row.metrics.conversion} ratio /></td>
                          <td><FlowValue metric={row.metrics.roas} /></td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          <details className={styles.explain}>
            <summary>流量指标口径</summary>
            京东、天猫各取SPU单一数据集，不叠加SKU。访客累计是商品×日累计，不是店铺去重UV；跨平台推广归因不同，不合并ROI。未覆盖的指标显示“—”。平台、店铺局部选择继承上方ERP范围。
          </details>
        </Card>
      </div>

      <p className={styles.sources}>各模块保留自己的更新时间与统计口径。缺少来源时不补零。</p>
      {detailTarget && <SalesDetailDrawer target={detailTarget} query={detailQuery.toString()} identity={identity} onClose={() => setDetailTarget(null)} />}
      {editing && <ErpTargetEditor data={data} close={() => setEditing(false)} saved={() => { setEditing(false); setRefresh((n) => n + 1); }} />}
    </div>
  );
}

function ErpTargetEditor({ data, close, saved }: { data: BiCockpit; close: () => void; saved: () => void }) {
  const [kind, setKind] = useState<"year" | "month">("month"), [scope, setScope] = useState(""), [amount, setAmount] = useState(""), [saving, setSaving] = useState(false), [error, setError] = useState("");
  const period = data.goals.periods.find((row) => row.kind === kind)!.period;
  const pair = scope ? JSON.parse(scope) as [string, string] : ["", ""];
  // A shop with a goal but no sales yet must still be selectable, so its goal is edited with id and version.
  const shopScopes = [...new Set([
    ...data.erp.options.map((row) => JSON.stringify([row.platform, row.shop])),
    ...data.goals.items.filter((row) => row.platform && row.shopName).map((row) => JSON.stringify([row.platform, row.shopName])),
  ])];
  const existing = data.goals.items.find((row) => row.periodType === kind && row.periodKey === period && row.platform === pair[0] && row.shopName === pair[1]);
  useEffect(() => { setAmount(existing ? (existing.salesTargetCents / 100).toFixed(2) : ""); setError(""); }, [existing, kind, scope]);
  const parsedWan = Number.isFinite(Number(amount)) && Number(amount) > 0 ? (Number(amount) / 10_000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : null;

  async function save() {
    if (!/^\d{1,11}(?:\.\d{1,2})?$/.test(amount)) { setError("请明确输入非负金额，最多两位小数（元）"); return; }
    const [whole, fraction = ""] = amount.split("."), cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
    if (!Number.isSafeInteger(cents) || cents > 10_000_000_000_000) { setError("目标金额超出允许范围"); return; }
    setSaving(true);
    setError("");
    try {
      await requestJson("/api/bi/erp-targets", {
        method: "POST",
        body: { periodType: kind, periodKey: period, platform: pair[0], shopName: pair[1], salesTargetCents: cents, ...(existing ? { id: existing.id, expectedVersion: existing.version } : {}) },
      });
      saved();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "目标保存失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open onClose={() => { if (!saving) close(); }} dialogId="bi-erp-target-dialog" ariaLabel="设置经营目标" className={styles.editor}>
      <h2 id="erp-target-title">设置经营目标</h2>
      <p>{TARGET_BASIS_NOTE}</p>
      <label>
        周期
        <select value={kind} onChange={(event) => setKind(event.target.value as "year" | "month")} disabled={saving}>
          <option value="month">{data.goals.periods.find((row) => row.kind === "month")!.period} 月目标</option>
          <option value="year">{data.goals.periods.find((row) => row.kind === "year")!.period} 年目标</option>
        </select>
      </label>
      <label>
        项目 / 店铺
        <select value={scope} onChange={(event) => setScope(event.target.value)} disabled={saving}>
          <option value="">公司整体</option>
          {shopScopes.map((value) => <option key={value} value={value}>{(JSON.parse(value) as [string, string]).join(" · ")}</option>)}
        </select>
      </label>
      <label>
        <span>净销售目标（元）{parsedWan && <> · <b className="ar-wan-hint">= {parsedWan} 万元</b></>}</span>
        <input value={amount} onChange={(event) => setAmount(event.target.value)} inputMode="decimal" disabled={saving} autoFocus />
      </label>
      {error && <p role="alert" className={styles.risk}>{error}</p>}
      <footer>
        <button type="button" onClick={close} disabled={saving}>取消</button>
        <button type="button" onClick={() => void save()} disabled={saving}>{saving ? "保存中…" : existing ? "保存调整" : "创建目标"}</button>
      </footer>
    </Dialog>
  );
}
