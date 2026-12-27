"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "@/lib/http/api-error";
import { requestJson } from "@/lib/http/api-client";
import { formatSnapshotAge, readViewSnapshot, writeViewSnapshot } from "@/lib/http/view-cache";
import {
  decodeStoreOverview,
  formatOverviewMetric,
  overviewReasons,
  type OverviewComparisons,
  type OverviewMetric,
  type OverviewMetricKey,
  type OverviewRow,
  type StoreOverviewResponse,
} from "@/lib/netshop/store-overview-contract";
import { useAiPageDetails } from "../ai-page-context-provider";
import StatisticalPeriodPicker from "../statistical-period-picker";
import { shanghaiIsoToday, type CurrentUser } from "../module-view-shared";
import type { StoreOverviewLocation } from "../shell/navigation-contract";
import { DashboardGridSkeleton } from "../ui/skeleton";
import {
  NetshopDeltaPill,
  NetshopDualAxisChart,
  NetshopScopePopover,
  NetshopSlideDrawer,
  NetshopSparkline,
  type NetshopChartPoint,
} from "../netshop/shared/redesign-primitives";
import "./balanced-overview.css";

const labels: Record<OverviewMetricKey, string> = {
  payment: "平台成交额",
  visitors: "商品访客累计",
  customers: "成交客户累计",
  spend: "推广花费",
  promotionPayment: "推广归因成交",
  spendRate: "推广费率",
  conversion: "商品累计转化率",
  roas: "推广 ROI",
  averageOrder: "客单价",
  uvValue: "UV 价值",
  paidVisitors: "付费访客",
  freeVisitors: "免费访客",
  b2bRate: "企业购占比",
};

const sourceLabels: Record<string, string> = {
  tmall_product_daily: "生意参谋 SPU 日",
  jd_sku_daily: "京东商智 SKU 日",
  tmall_promotion: "天猫推广商品日报",
  jd_promotion: "京准通推广日报",
};

const mainKeys: OverviewMetricKey[] = ["payment", "visitors", "conversion", "spend", "roas"];

function reason(m: OverviewMetric) {
  return overviewReasons[m.reasonCode ?? ""] ?? m.reasonCode ?? "";
}

function unit(m: OverviewMetric, yuan = false) {
  return m.unit === "CNY_CENT" ? (yuan ? "元" : "万元") : m.unit === "COUNT" ? "人次" : "";
}

function fmtCnyCompact(cents: number | null) {
  if (cents === null || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) {
    return `¥${(yuan / 10000).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}万`;
  }
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtWanAxis(cents: number) {
  const yuan = cents / 100;
  if (Math.abs(yuan) >= 10000) return `${(yuan / 10000).toFixed(1)}万`;
  return yuan.toFixed(0);
}

function fmtInt(v: number | null) {
  return v === null || !Number.isFinite(v) ? "—" : Math.round(v).toLocaleString("zh-CN");
}

function MetricValue({ metric, yuan = false }: { metric: OverviewMetric; yuan?: boolean }) {
  return (
    <span title={reason(metric)}>
      {formatOverviewMetric(metric, yuan ? "yuan" : "wan")}
      {metric.value !== null && unit(metric, yuan) && <small> {unit(metric, yuan)}</small>}
      {metric.status === "partial" && (
        <small className="ov-partial">
          {" "}
          · 部分
          {metric.coverage && ` ${metric.coverage.coveredShopDatePairs}/${metric.coverage.expectedShopDatePairs}`}
        </small>
      )}
    </span>
  );
}

function DeltaPills({
  comparisons,
  metricKey,
  options,
}: {
  comparisons: OverviewComparisons;
  metricKey: OverviewMetricKey;
  options: StoreOverviewLocation;
}) {
  const prev = comparisons[metricKey].previous;
  const yoy = comparisons[metricKey].yearAgo;
  return (
    <div className="nr-kpi-foot">
      {options.previous && (
        <NetshopDeltaPill
          label="环比"
          value={prev.status === "available" ? prev.value : null}
          kind={prev.method === "percentage_points" ? "points" : "ratio"}
          title={prev.reasonCode ? overviewReasons[prev.reasonCode] ?? prev.reasonCode : undefined}
        />
      )}
      {options.yearAgo && (
        <NetshopDeltaPill
          label="同比"
          value={yoy.status === "available" ? yoy.value : null}
          kind={yoy.method === "percentage_points" ? "points" : "ratio"}
          title={yoy.reasonCode ? overviewReasons[yoy.reasonCode] ?? yoy.reasonCode : undefined}
        />
      )}
    </div>
  );
}

function ShopDetailDrawerBody({
  query,
  token,
  scopeKey,
  shopKey,
  options,
  onVersionChange,
}: {
  query: string;
  token: string;
  scopeKey: string;
  shopKey: string;
  options: StoreOverviewLocation;
  onVersionChange: () => void;
}) {
  const binding = `${query}|${token}|${scopeKey}|${shopKey}`;
  const [loaded, setLoaded] = useState<{ binding: string; data: StoreOverviewResponse } | null>(null);
  const [failed, setFailed] = useState<{ binding: string; message: string } | null>(null);
  const [retry, setRetry] = useState(0);
  const data = loaded?.binding === binding ? loaded.data : null;
  const error = failed?.binding === binding ? failed.message : "";

  useEffect(() => {
    const controller = new AbortController();
    setFailed(null);
    const params = new URLSearchParams(query);
    params.set("view", "shop");
    params.set("shopKey", shopKey);
    params.set("overviewToken", token);
    void requestJson<unknown>(`/api/netshop/store-overview?${params}`, { signal: controller.signal })
      .then((v) => {
        if (controller.signal.aborted) return;
        const decoded = decodeStoreOverview(v);
        if (decoded.overviewToken !== token || decoded.scopeKey !== scopeKey) {
          setFailed({ binding, message: "数据版本已变化，请刷新总览" });
          onVersionChange();
          return;
        }
        if (
          decoded.filters.shopKeys.length !== 1 ||
          decoded.filters.shopKeys[0] !== shopKey ||
          decoded.periods.current.startDate !== params.get("startDate") ||
          decoded.periods.current.endDate !== params.get("endDate")
        ) {
          throw new Error("店铺详情范围不一致");
        }
        setLoaded({ binding, data: decoded });
      })
      .catch((e) => {
        if (!controller.signal.aborted) {
          setFailed({ binding, message: e instanceof Error ? e.message : "店铺详情读取失败" });
          if (e instanceof ApiError && e.status === 409) onVersionChange();
        }
      });
    return () => controller.abort();
  }, [query, token, scopeKey, shopKey, binding, retry, onVersionChange]);

  if (error) {
    return (
      <div className="nr-alert-banner" role="alert">
        <span>{error}</span>
        <button type="button" className="nr-btn" onClick={() => setRetry((v) => v + 1)}>
          重试详情
        </button>
      </div>
    );
  }
  if (!data) {
    return <div className="nr-empty-box" role="status">正在读取同版本单店平台详情…</div>;
  }

  const dailyPoints: NetshopChartPoint[] = data.daily.map((row, idx) => ({
    key: row.startDate,
    label: row.startDate,
    shortLabel: row.startDate.slice(5),
    primary: row.metrics.payment.value,
    baseline: data.movingAverage[idx]?.paymentCents ?? null,
    note: `访客累计 ${fmtInt(row.metrics.visitors.value)} · 转化 ${formatOverviewMetric(row.metrics.conversion)}`,
  }));

  const detailKeys: Array<{ key: OverviewMetricKey; yuan?: boolean; sub?: string }> = [
    { key: "payment", sub: `所选 ${data.periods.current.days} 天平台商品日报` },
    { key: "visitors", sub: "商品×日累计，非去重 UV" },
    { key: "conversion", sub: "汇总客户 / 汇总访客" },
    { key: "uvValue", yuan: true, sub: "单访客成交价值" },
    { key: "spend", yuan: true, sub: "平台推广花费" },
    { key: "roas", sub: "平台归因 ROAS，非利润率" },
    { key: "spendRate", sub: "同店同日花费 / 成交额" },
    { key: "customers", sub: "成交客户累计" },
  ];

  return (
    <>
      <div className="nr-drawer-section">
        <h4>日成交额与 7 日均线（同版本快照）</h4>
        <NetshopDualAxisChart
          mode="area"
          points={dailyPoints}
          primaryLabel="日成交额"
          baselineLabel="7 日均线"
          primaryColor="#396149"
          formatPrimary={(v) => fmtCnyCompact(v)}
          formatPrimaryAxis={fmtWanAxis}
          height={180}
        />
      </div>

      <div className="nr-drawer-kpis">
        {detailKeys.map(({ key, yuan, sub }) => (
          <div className="nr-drawer-kpi" key={key}>
            <span>{labels[key]}</span>
            <strong>
              <MetricValue metric={data.summary[key]} yuan={yuan} />
            </strong>
            <small>{data.summary[key].value === null ? reason(data.summary[key]) : sub}</small>
            <DeltaPills comparisons={data.comparisons} metricKey={key} options={options} />
          </div>
        ))}
      </div>
    </>
  );
}

type ShopRowEntry = {
  platform: "京东" | "天猫";
  shopKey: string;
  shopName: string;
  metrics: StoreOverviewResponse["summary"];
  comparisons: OverviewComparisons;
  token: string;
  scopeKey: string;
  query: string;
};

export default function BalancedOverview({
  options,
  onChange,
  startDate,
  endDate,
  periodKind,
  onApplyPeriod,
  currentUser,
  onClassic,
  onOpenShopAnalysis,
}: {
  options: StoreOverviewLocation;
  onChange: (next: StoreOverviewLocation) => void;
  startDate: string;
  endDate: string;
  periodKind: string;
  onApplyPeriod?: (start: string, end: string, intent?: "rolling" | "quarter") => void;
  currentUser: CurrentUser | null;
  onClassic: () => void;
  onOpenShopAnalysis?: (platform: "京东" | "天猫", shopKey: string) => void;
}) {
  const filterScope = JSON.stringify({ options, startDate, endDate, periodKind, user: currentUser });
  const [paging, setPaging] = useState({ scope: "", page: 1, shopPage: 1 });
  const page = paging.scope === filterScope ? paging.page : 1;
  const shopPage = paging.scope === filterScope ? paging.shopPage : 1;
  const setPage = (value: number | ((current: number) => number)) =>
    setPaging((p) => ({
      scope: filterScope,
      page: typeof value === "function" ? value(p.scope === filterScope ? p.page : 1) : value,
      shopPage: p.scope === filterScope ? p.shopPage : 1,
    }));
  const setShopPage = (value: number | ((current: number) => number)) =>
    setPaging((p) => ({
      scope: filterScope,
      page: p.scope === filterScope ? p.page : 1,
      shopPage: typeof value === "function" ? value(p.scope === filterScope ? p.shopPage : 1) : value,
    }));

  const [retry, setRetry] = useState(0);
  const [picker, setPicker] = useState(false);
  const [drawerShop, setDrawerShop] = useState<ShopRowEntry | null>(null);
  const [promoLineMetric, setPromoLineMetric] = useState<"roas" | "promotionPayment">("roas");
  const [showAllPlatforms, setShowAllPlatforms] = useState(false);
  const [loaded, setLoaded] = useState<{ key: string; scope: string; data: StoreOverviewResponse } | null>(null);
  const [directoryLoaded, setDirectoryLoaded] = useState<{ key: string; data: StoreOverviewResponse } | null>(null);
  const [siblingLoaded, setSiblingLoaded] = useState<{ key: string; data: StoreOverviewResponse | null }>({
    key: "",
    data: null,
  });
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);
  const versionRecovery = useRef({ query: "", attempts: 0 });
  const generation = useRef(0);
  const pickerRef = useRef<HTMLDivElement>(null);

  const params = new URLSearchParams({
    platform: options.platform,
    startDate,
    endDate,
    periodKind,
    trendGrain: options.trend,
    detailGrain: options.detail,
    detailPage: String(page),
    shopPage: String(shopPage),
    previous: options.previous ? "1" : "0",
    yearAgo: options.yearAgo ? "1" : "0",
  });
  options.outlets.forEach((k) => params.append("outlet", k));

  const otherPlatform: "京东" | "天猫" = options.platform === "京东" ? "天猫" : "京东";
  const siblingParams = new URLSearchParams({
    platform: otherPlatform,
    startDate,
    endDate,
    periodKind,
    trendGrain: options.trend,
    detailGrain: options.detail,
    detailPage: "1",
    shopPage: "1",
    previous: options.previous ? "1" : "0",
    yearAgo: options.yearAgo ? "1" : "0",
  });
  const siblingQuery = siblingParams.toString();

  const directoryParams = new URLSearchParams({
    platform: options.platform,
    startDate,
    endDate,
    periodKind,
    trendGrain: options.trend,
    detailGrain: options.detail,
    detailPage: "1",
    shopPage: "1",
    previous: options.previous ? "1" : "0",
    yearAgo: options.yearAgo ? "1" : "0",
  });
  const directoryQuery = directoryParams.toString();
  const directoryKey = `${directoryQuery}|${retry}|${JSON.stringify(currentUser)}`;

  const principalKey = currentUser?.email
    ? JSON.stringify([currentUser.email, currentUser.role, currentUser.scopeRestricted, currentUser.displayName])
    : "";
  const query = params.toString();
  const requestKey = `${query}|${retry}|${JSON.stringify(currentUser)}`;
  const siblingKey = `${siblingQuery}|${retry}|${JSON.stringify(currentUser)}`;

  const cachedEntry = useMemo(
    () => (principalKey ? readViewSnapshot<StoreOverviewResponse>(principalKey, "netshop-balanced-overview", query) : null),
    [principalKey, query],
  );

  const refreshOverview = useCallback(() => {
    if (versionRecovery.current.query !== query) versionRecovery.current = { query, attempts: 0 };
    if (versionRecovery.current.attempts >= 1) {
      setLoaded(null);
      setFailure({ key: requestKey, message: "网店来源版本持续变化，请稍后重试总览" });
      return;
    }
    versionRecovery.current.attempts++;
    setRetry((v) => v + 1);
  }, [query, requestKey]);

  const exactData = loaded?.key === requestKey ? loaded.data : null;
  const sameScopeData = !failure && loaded?.scope === filterScope ? loaded.data : null;
  const data = exactData ?? sameScopeData ?? cachedEntry?.value ?? null;
  const pagingBusy = Boolean(sameScopeData && !exactData);
  const showingCached = !exactData && !sameScopeData && Boolean(cachedEntry);
  const error = failure?.key === requestKey ? failure.message : "";
  const siblingData = showAllPlatforms && options.outlets.length === 0 && siblingLoaded.key === siblingKey ? siblingLoaded.data : null;

  // Primary authoritative platform overview read (strict generation & abort cancellation)
  useEffect(() => {
    const id = ++generation.current;
    const controller = new AbortController();
    void requestJson<unknown>(`/api/netshop/store-overview?${query}`, { signal: controller.signal })
      .then((v) => {
        if (controller.signal.aborted || id !== generation.current) return;
        const decoded = decodeStoreOverview(v);
        if (
          decoded.filters.platform !== options.platform ||
          decoded.periods.current.startDate !== startDate ||
          decoded.periods.current.endDate !== endDate ||
          decoded.filters.trendGrain !== options.trend ||
          decoded.filters.detailGrain !== options.detail ||
          (options.outlets.length > 0 &&
            JSON.stringify([...decoded.filters.shopKeys].sort()) !== JSON.stringify([...options.outlets].sort()))
        ) {
          throw new Error("网店总览响应范围不一致");
        }
        if (principalKey) writeViewSnapshot(principalKey, "netshop-balanced-overview", query, decoded, 90_000);
        setLoaded({ key: requestKey, scope: filterScope, data: decoded });
        if (options.outlets.length === 0) {
          setDirectoryLoaded({ key: directoryKey, data: decoded });
        }
        setFailure(null);
      })
      .catch((e) => {
        if (!controller.signal.aborted && id === generation.current) {
          setFailure({ key: requestKey, message: e instanceof Error ? e.message : "读取失败" });
        }
      });
    return () => controller.abort();
  }, [query, requestKey, directoryKey, filterScope, principalKey, options.platform, options.trend, options.detail, options.outlets, startDate, endDate]);

  // Preserve full platform shop strip when focusing a single store so other shops never collapse
  useEffect(() => {
    if (options.outlets.length === 0) return;
    if (directoryLoaded?.key === directoryKey) return;
    const controller = new AbortController();
    void requestJson<unknown>(`/api/netshop/store-overview?${directoryQuery}`, { signal: controller.signal })
      .then((v) => {
        if (controller.signal.aborted) return;
        const decoded = decodeStoreOverview(v);
        setDirectoryLoaded({ key: directoryKey, data: decoded });
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [options.outlets.length, directoryKey, directoryQuery, directoryLoaded?.key]);

  // Optional best-effort sibling platform read ONLY when user toggles "全部平台" (restricted 403 silently skipped)
  useEffect(() => {
    if (!showAllPlatforms || options.outlets.length > 0) return;
    const controller = new AbortController();
    void requestJson<unknown>(`/api/netshop/store-overview?${siblingQuery}`, { signal: controller.signal })
      .then((v) => {
        if (controller.signal.aborted) return;
        const decoded = decodeStoreOverview(v);
        setSiblingLoaded({ key: siblingKey, data: decoded });
      })
      .catch(() => {
        if (!controller.signal.aborted) setSiblingLoaded({ key: siblingKey, data: null });
      });
    return () => controller.abort();
  }, [showAllPlatforms, options.outlets.length, siblingQuery, siblingKey]);

  useEffect(() => {
    if (!picker) return;
    const close = (e: PointerEvent) => {
      if (!pickerRef.current?.contains(e.target as Node)) setPicker(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") setPicker(false);
    };
    document.addEventListener("pointerdown", close);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("keydown", esc);
    };
  }, [picker]);

  useAiPageDetails("shop", {
    period: { startDate, endDate },
    filters: {
      platforms: showAllPlatforms && siblingData ? ["京东", "天猫"] : [options.platform],
      shops: options.outlets.map((k) => k.split("\u001f")[1]),
      dataset: [
        options.platform === "京东" ? "jd_sku_daily/sku_daily" : "tmall_product_daily/spu_daily",
        options.platform === "京东" ? "jd_promotion/ad" : "tmall_promotion/promotion_daily",
      ],
      scope: [
        "纯平台网店总览：商品×日累计，非ERP销售净额；费率同店同日对齐；ROI为平台归因ROAS；跨平台不合计访客与转化率",
        ...(data
          ? [
              `环比 ${data.periods.previous.startDate}至${data.periods.previous.endDate}；同比 ${data.periods.yearAgo.startDate}至${data.periods.yearAgo.endDate}`,
            ]
          : []),
      ],
      status: data
        ? Object.entries(data.summary)
            .filter(([, m]) => m.status !== "available")
            .map(([k, m]) => `${k}: ${m.status}, ${m.reasonCode}`)
        : ["尚未读取纯平台网店总览"],
    },
    blockedReason: error || (!data ? "网店总览尚未完成读取" : undefined),
  });

  const change = (next: Partial<StoreOverviewLocation>) => {
    setPage(1);
    setShopPage(1);
    setDrawerShop(null);
    onChange({ ...options, ...next });
  };

  // Combine shop rows across primary (+ optional sibling when viewing 全部平台)
  const combinedShops = useMemo<ShopRowEntry[]>(() => {
    const entries: ShopRowEntry[] = [];
    if (data) {
      data.shops.forEach((shop) =>
        entries.push({
          platform: data.filters.platform,
          shopKey: shop.shopKey,
          shopName: shop.shopName,
          metrics: shop.metrics,
          comparisons: shop.comparisons,
          token: data.overviewToken,
          scopeKey: data.scopeKey,
          query,
        }),
      );
    }
    if (siblingData) {
      siblingData.shops.forEach((shop) =>
        entries.push({
          platform: siblingData.filters.platform,
          shopKey: shop.shopKey,
          shopName: shop.shopName,
          metrics: shop.metrics,
          comparisons: shop.comparisons,
          token: siblingData.overviewToken,
          scopeKey: siblingData.scopeKey,
          query: siblingQuery,
        }),
      );
    }
    return entries.sort((a, b) => (b.metrics.payment.value ?? -1) - (a.metrics.payment.value ?? -1));
  }, [data, siblingData, query, siblingQuery]);

  const directoryData =
    options.outlets.length === 0
      ? data
      : directoryLoaded?.key === directoryKey
        ? directoryLoaded.data
        : null;

  // Full shop strip list: never collapses sibling shops when focusing a single store
  const stripShops = useMemo<ShopRowEntry[]>(() => {
    if (options.outlets.length > 0 && directoryData && directoryData.shops.length > 0) {
      return directoryData.shops
        .map((shop) => ({
          platform: directoryData.filters.platform,
          shopKey: shop.shopKey,
          shopName: shop.shopName,
          metrics: shop.metrics,
          comparisons: shop.comparisons,
          token: directoryData.overviewToken,
          scopeKey: directoryData.scopeKey,
          query: directoryQuery,
        }))
        .sort((a, b) => (b.metrics.payment.value ?? -1) - (a.metrics.payment.value ?? -1));
    }
    return combinedShops;
  }, [options.outlets.length, directoryData, directoryQuery, combinedShops]);

  const isMultiPlatformMerged = Boolean(showAllPlatforms && options.outlets.length === 0 && siblingData && data);

  // Additive cross-platform summary ONLY for safe money metrics (payment, spend, promotionPayment); UV/CVR stay platform-isolated!
  const totalSalesCents = useMemo(() => {
    if (!data) return null;
    if (!isMultiPlatformMerged) return data.summary.payment.value;
    const a = data.summary.payment.value;
    const b = siblingData?.summary.payment.value ?? null;
    if (a === null && b === null) return null;
    return (a ?? 0) + (b ?? 0);
  }, [data, siblingData, isMultiPlatformMerged]);

  const totalSpendCents = useMemo(() => {
    if (!data) return null;
    if (!isMultiPlatformMerged) return data.summary.spend.value;
    const a = data.summary.spend.value;
    const b = siblingData?.summary.spend.value ?? null;
    if (a === null && b === null) return null;
    return (a ?? 0) + (b ?? 0);
  }, [data, siblingData, isMultiPlatformMerged]);

  const totalPromoPayCents = useMemo(() => {
    if (!data) return null;
    if (!isMultiPlatformMerged) return data.summary.promotionPayment.value;
    const a = data.summary.promotionPayment.value;
    const b = siblingData?.summary.promotionPayment.value ?? null;
    if (a === null && b === null) return null;
    return (a ?? 0) + (b ?? 0);
  }, [data, siblingData, isMultiPlatformMerged]);

  const mergedRoas =
    isMultiPlatformMerged && totalSpendCents && totalSpendCents > 0 && totalPromoPayCents !== null
      ? totalPromoPayCents / totalSpendCents
      : data?.summary.roas.value ?? null;

  const mergedSpendRate =
    isMultiPlatformMerged && totalSalesCents && totalSalesCents > 0 && totalSpendCents !== null
      ? totalSpendCents / totalSalesCents
      : data?.summary.spendRate.value ?? null;

  // Build Chart 1 & Chart 2 points
  const chart1Points = useMemo<NetshopChartPoint[]>(() => {
    if (!data) return [];
    const sibByDate = new Map((siblingData?.trend ?? []).map((r) => [r.startDate, r]));
    return data.trend.map((row) => {
      const sib = isMultiPlatformMerged ? sibByDate.get(row.startDate) : undefined;
      const pay =
        row.metrics.payment.value === null && (sib?.metrics.payment.value ?? null) === null
          ? null
          : (row.metrics.payment.value ?? 0) + (sib?.metrics.payment.value ?? 0);
      const prevPay =
        row.comparisonValues.previous.payment === null && (sib?.comparisonValues.previous.payment ?? null) === null
          ? null
          : (row.comparisonValues.previous.payment ?? 0) + (sib?.comparisonValues.previous.payment ?? 0);
      return {
        key: row.startDate,
        label: row.endDate !== row.startDate ? `${row.startDate} — ${row.endDate}` : row.startDate,
        shortLabel: row.startDate.slice(5),
        primary: pay,
        secondary: isMultiPlatformMerged ? undefined : row.metrics.visitors.value,
        baseline: options.previous ? prevPay : undefined,
        baselineDate: row.comparisonDates.previous?.startDate.slice(5) ?? null,
      };
    });
  }, [data, siblingData, isMultiPlatformMerged, options.previous]);

  const chart2Points = useMemo<NetshopChartPoint[]>(() => {
    if (!data) return [];
    const sibByDate = new Map((siblingData?.trend ?? []).map((r) => [r.startDate, r]));
    return data.trend.map((row) => {
      const sib = isMultiPlatformMerged ? sibByDate.get(row.startDate) : undefined;
      const spend =
        row.metrics.spend.value === null && (sib?.metrics.spend.value ?? null) === null
          ? null
          : (row.metrics.spend.value ?? 0) + (sib?.metrics.spend.value ?? 0);
      const promoPay =
        row.metrics.promotionPayment.value === null && (sib?.metrics.promotionPayment.value ?? null) === null
          ? null
          : (row.metrics.promotionPayment.value ?? 0) + (sib?.metrics.promotionPayment.value ?? 0);
      const roas = isMultiPlatformMerged
        ? spend && spend > 0 && promoPay !== null
          ? promoPay / spend
          : null
        : row.metrics.roas.value;
      return {
        key: row.startDate,
        label: row.endDate !== row.startDate ? `${row.startDate} — ${row.endDate}` : row.startDate,
        shortLabel: row.startDate.slice(5),
        primary: spend,
        secondary: promoLineMetric === "roas" ? roas : promoPay,
        note: `归因成交 ${fmtCnyCompact(promoPay)} · 费率 ${
          spend !== null && row.metrics.payment.value
            ? `${((spend / row.metrics.payment.value) * 100).toFixed(1)}%`
            : "—"
        }`,
      };
    });
  }, [data, siblingData, isMultiPlatformMerged, promoLineMetric]);

  // Classify shop health transparently against the full platform directory benchmark (never distorted by single-shop selection)
  const benchmarkPlatformTotal = directoryData?.summary.payment.value ?? totalSalesCents;
  const getShopHealth = (shop: ShopRowEntry): { tone: "core" | "steady" | "watch"; label: string } => {
    const primaryPlatformRef = directoryData ?? data;
    const refData = shop.platform === primaryPlatformRef?.filters.platform ? primaryPlatformRef : siblingData;
    const avgCvr = refData?.summary.conversion.value ?? null;
    const avgRoas = refData?.summary.roas.value ?? null;
    const denomSales = isMultiPlatformMerged ? totalSalesCents : refData?.summary.payment.value ?? benchmarkPlatformTotal;
    const shopCvr = shop.metrics.conversion.value;
    const shopRoas = shop.metrics.roas.value;
    const prevPay = shop.comparisons.payment.previous.value;
    const lowCvr = avgCvr !== null && shopCvr !== null && shopCvr < avgCvr * 0.78;
    const lowRoas = avgRoas !== null && shopRoas !== null && shopRoas < avgRoas * 0.75;
    const sharpDrop = prevPay !== null && prevPay < -0.2;
    if (lowCvr || lowRoas || sharpDrop) return { tone: "watch", label: "需关注" };
    const share =
      denomSales && denomSales > 0 && shop.metrics.payment.value !== null
        ? shop.metrics.payment.value / denomSales
        : 0;
    if (share >= 0.25) return { tone: "core", label: "核心主力" };
    return { tone: "steady", label: "稳健运行" };
  };

  const selectedShopKey = options.outlets.length === 1 ? options.outlets[0] : null;
  const shopOptions = data?.shopOptions ?? [];
  const detailColumns: OverviewMetricKey[] = [
    "visitors",
    "payment",
    "customers",
    "conversion",
    "averageOrder",
    "uvValue",
    "spend",
    "spendRate",
    "roas",
  ];

  const selectShopCard = (platform: "京东" | "天猫", shopKey: string | null) => {
    if (!shopKey) {
      change({ outlets: [] });
      return;
    }
    setShowAllPlatforms(false);
    change({ platform, outlets: [shopKey] });
  };

  const watchCount = stripShops.filter((s) => getShopHealth(s).tone === "watch").length;

  return (
    <div className="balanced-overview nr-root" aria-label="纯平台网店总览">
      {/* 1. Single-row Top Context Bar */}
      <section className="nr-context-bar" aria-label="网店总览筛选条件">
        <div className="nr-context-title">
          <h1>网店总览</h1>
          <span className="nr-context-badge">纯平台口径</span>
        </div>

        <div className="nr-seg" role="tablist" aria-label="平台筛选切换">
          <button
            type="button"
            role="tab"
            aria-selected={showAllPlatforms && options.outlets.length === 0}
            onClick={() => {
              setShowAllPlatforms(true);
              if (options.outlets.length > 0) change({ outlets: [] });
            }}
          >
            全部平台
          </button>
          {(["京东", "天猫"] as const).map((p) => (
            <button
              key={p}
              type="button"
              role="tab"
              aria-selected={!showAllPlatforms && options.platform === p}
              onClick={() => {
                setShowAllPlatforms(false);
                change({ platform: p, outlets: [] });
              }}
            >
              {p}
            </button>
          ))}
        </div>

        <div className="nr-date-wrap date-selector" ref={pickerRef}>
          <button
            type="button"
            className="nr-date-btn"
            aria-label="选择总览日期"
            aria-expanded={picker}
            onClick={() => setPicker((v) => !v)}
          >
            {startDate} — {endDate} ▾
          </button>
          {picker && (
            <StatisticalPeriodPicker
              onCancel={() => setPicker(false)}
              periodIntent={
                periodKind === "quarter"
                  ? "quarter"
                  : ["rolling", "last7", "last15", "last30"].includes(periodKind)
                    ? "rolling"
                    : undefined
              }
              minDate={`${Number(shanghaiIsoToday().slice(0, 4)) - 1}-01-01`}
              maxDate={shanghaiIsoToday()}
              startDate={startDate}
              endDate={endDate}
              onApply={(s, e, intent) => {
                setPicker(false);
                setPage(1);
                setShopPage(1);
                setDrawerShop(null);
                onApplyPeriod?.(s, e, intent);
              }}
            />
          )}
        </div>

        <div className="nr-seg" role="group" aria-label="趋势时间粒度">
          {(
            [
              ["day", "按日"],
              ["week", "自然周"],
              ["month", "自然月"],
            ] as const
          ).map(([g, label]) => (
            <button
              key={g}
              type="button"
              aria-pressed={options.trend === g}
              onClick={() => change({ trend: g })}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="nr-control-group">
          <label className="nr-check-pill">
            <input
              type="checkbox"
              checked={options.previous}
              onChange={(e) => change({ previous: e.target.checked })}
            />
            <span>环比</span>
          </label>
          <label className="nr-check-pill">
            <input
              type="checkbox"
              checked={options.yearAgo}
              onChange={(e) => change({ yearAgo: e.target.checked })}
            />
            <span>同比</span>
          </label>
        </div>

        <div className="nr-context-spacer">
          {(() => {
            const latestCutoff = (data?.freshness ?? [])
              .map((f) => f.dataThrough)
              .filter((d): d is string => Boolean(d))
              .sort()
              .at(-1);
            return latestCutoff && endDate > latestCutoff && startDate <= latestCutoff && onApplyPeriod ? (
              <button
                type="button"
                className="nr-cutoff-chip"
                title={`当前所选截止日 ${endDate} 晚于最新数据日 ${latestCutoff}，对齐后可恢复完整转化率与环比`}
                onClick={() => onApplyPeriod(startDate, latestCutoff)}
              >
                数据截至 {latestCutoff.slice(5)} · 对齐
              </button>
            ) : null;
          })()}
          {watchCount > 0 && (
            <span className="nr-health-pill" data-tone="watch">
              ● {watchCount} 店需关注
            </span>
          )}
          {showingCached && (
            <span className="swr-refresh-pill" role="status">
              <i className="swr-refresh-dot" aria-hidden="true" />
              上次结果（{formatSnapshotAge(cachedEntry?.savedAt)}）· 校验中
            </span>
          )}
          <NetshopScopePopover label="平台口径" title="网店总览 · 纯平台口径与来源覆盖">
            {data ? (
              <>
                <div className="nr-popover-section">
                  <h4>比较窗口（{data.periods.timezone}）</h4>
                  <div className="nr-popover-kv">
                    <span>本期</span>
                    <strong>
                      {data.periods.current.startDate} — {data.periods.current.endDate} ({data.periods.current.days}天)
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>环比基期</span>
                    <strong>
                      {data.periods.previous.startDate} — {data.periods.previous.endDate}
                    </strong>
                  </div>
                  <div className="nr-popover-kv">
                    <span>同比基期</span>
                    <strong>
                      {data.periods.yearAgo.startDate} — {data.periods.yearAgo.endDate}
                    </strong>
                  </div>
                </div>
                <div className="nr-popover-section">
                  <h4>数据源截止日</h4>
                  {[...data.freshness, ...(siblingData?.freshness ?? [])].map((f, idx) => (
                    <div className="nr-popover-kv" key={`${f.sourceId}:${idx}`}>
                      <span>{sourceLabels[f.sourceId] ?? f.sourceId}</span>
                      <strong>{f.dataThrough ?? "未导入"}</strong>
                    </div>
                  ))}
                </div>
                <div className="nr-popover-section">
                  <h4>纯平台口径说明（不含财务 / ERP）</h4>
                  <ul className="nr-popover-list">
                    <li>成交金额来自京东 SKU 日或天猫 SPU 日商品报表；访客与客户为商品×日累计。</li>
                    <li>京东与天猫访客口径不同，全部平台时不合计跨平台访客与转化率。</li>
                    <li>推广 ROI 为平台归因成交 / 花费（ROAS），非 ERP 毛利或净利润率。</li>
                  </ul>
                </div>
                <div className="nr-popover-section">
                  <h4>店日覆盖核验</h4>
                  {Object.entries(data.coverageBySource).map(([src, cov]) => (
                    <div className="nr-popover-kv" key={src}>
                      <span>{sourceLabels[src] ?? src}</span>
                      <strong>
                        {cov.coveredShopDatePairs}/{cov.expectedShopDatePairs}
                        {cov.complete ? " · 完整" : " · 缺日"}
                      </strong>
                    </div>
                  ))}
                </div>
              </>
            ) : (
              <p style={{ fontSize: 12, color: "#6e7e74" }}>等待总览数据加载完成…</p>
            )}
          </NetshopScopePopover>
        </div>
      </section>

      {error ? (
        <section className="panel data-state data-state-error" role="alert">
          <strong>网店总览读取失败</strong>
          <p>{error}</p>
          <div style={{ display: "flex", gap: 8 }}>
            <button
              type="button"
              className="nr-btn nr-btn-primary"
              onClick={() => {
                versionRecovery.current = { query, attempts: 0 };
                setRetry((v) => v + 1);
              }}
            >
              重试读取
            </button>
            <button type="button" className="nr-btn" onClick={onClassic}>
              备用视图
            </button>
          </div>
        </section>
      ) : !data ? (
        <DashboardGridSkeleton
          title="正在读取纯平台网店总览"
          note="核验平台商品日报、推广归因及逐店逐日覆盖…"
          kpiCount={5}
          tableRows={5}
          showChart
        />
      ) : (
        <>
          {/* 2. Compact Single-Row Clickable Shop Selector Strip */}
          <section className="nr-shop-strip-wrap" aria-label="店铺快速切换卡条">
            <div className="nr-shop-strip">
              <button
                type="button"
                className={`nr-shop-card${selectedShopKey === null ? " active" : ""}`}
                onClick={() => selectShopCard(options.platform, null)}
              >
                <div className="nr-shop-card-top">
                  <span className="nr-platform-pill" data-platform={isMultiPlatformMerged ? "all" : options.platform}>
                    {isMultiPlatformMerged ? "全平台" : options.platform}
                  </span>
                  <span className="nr-shop-card-name">
                    看全部店 ({isMultiPlatformMerged ? combinedShops.length : directoryData?.shopOptions.length || shopOptions.length || data.shopPagination.total})
                  </span>
                </div>
                <div className="nr-shop-card-bottom">
                  <span className="nr-shop-card-val">
                    {fmtCnyCompact(
                      options.outlets.length > 0 && directoryData
                        ? directoryData.summary.payment.value
                        : totalSalesCents,
                    )}
                  </span>
                  {!isMultiPlatformMerged && options.previous && (
                    <NetshopDeltaPill
                      value={
                        (options.outlets.length > 0 && directoryData ? directoryData : data).comparisons.payment.previous.status === "available"
                          ? (options.outlets.length > 0 && directoryData ? directoryData : data).comparisons.payment.previous.value
                          : null
                      }
                    />
                  )}
                </div>
              </button>

              {stripShops.map((shop) => {
                const health = getShopHealth(shop);
                const isSelected = selectedShopKey === shop.shopKey;
                const prev = shop.comparisons.payment.previous;
                return (
                  <button
                    key={shop.shopKey}
                    type="button"
                    className={`nr-shop-card${isSelected ? " active" : ""}`}
                    onClick={() => selectShopCard(shop.platform, isSelected ? null : shop.shopKey)}
                  >
                    <div className="nr-shop-card-top">
                      <span className="nr-platform-pill" data-platform={shop.platform}>
                        {shop.platform}
                      </span>
                      <span className="nr-shop-card-name" title={shop.shopName}>
                        {shop.shopName}
                      </span>
                      {health.tone === "watch" && <span className="nr-alert-dot" title="指标低于平台均值或环比明显下滑" />}
                    </div>
                    <div className="nr-shop-card-bottom">
                      <span className="nr-shop-card-val">{fmtCnyCompact(shop.metrics.payment.value)}</span>
                      {options.previous && (
                        <NetshopDeltaPill value={prev.status === "available" ? prev.value : null} />
                      )}
                    </div>
                  </button>
                );
              })}
            </div>
            <div className="nr-shop-strip-note">
              <span>
                点击上方店铺卡快速聚焦单店趋势与汇总；点击下方排行矩阵任意行在右侧抽屉查看单店 7 日均线并直达「店铺分析」。
              </span>
              {isMultiPlatformMerged && (
                <span>提示：京东与天猫访客口径不同，全部平台时不合计跨平台访客与转化率。</span>
              )}
            </div>
          </section>

          {/* 3. Five Summary KPI Cards */}
          <section className="nr-kpi-grid" aria-label="平台核心汇总指标">
            <article className="nr-kpi-card active">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">平台成交额</span>
                <span className="nr-kpi-tag">
                  {selectedShopKey ? selectedShopKey.split("\u001f")[1] : isMultiPlatformMerged ? "全平台汇总" : `${options.platform}汇总`}
                </span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">{fmtCnyCompact(totalSalesCents)}</strong>
                <NetshopSparkline
                  values={chart1Points.map((p) => p.primary)}
                  color="#396149"
                  label="成交额走势"
                />
              </div>
              {!isMultiPlatformMerged ? (
                <DeltaPills comparisons={data.comparisons} metricKey="payment" options={options} />
              ) : (
                <div className="nr-kpi-foot">
                  <span>{data.filters.platform} {fmtCnyCompact(data.summary.payment.value)}</span>
                  <span>{siblingData?.filters.platform} {fmtCnyCompact(siblingData?.summary.payment.value ?? null)}</span>
                </div>
              )}
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">商品访客累计</span>
                <span className="nr-kpi-tag">{isMultiPlatformMerged ? "分平台口径" : "商品×日累计"}</span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">
                  {isMultiPlatformMerged ? "分平台查看" : fmtInt(data.summary.visitors.value)}
                </strong>
                {!isMultiPlatformMerged && (
                  <NetshopSparkline
                    values={data.trend.map((r) => r.metrics.visitors.value)}
                    color="#2d8a7e"
                    label="访客走势"
                  />
                )}
              </div>
              {isMultiPlatformMerged ? (
                <div className="nr-kpi-foot">
                  <span>京东/天猫访客口径不同，请点选单平台或单店</span>
                </div>
              ) : (
                <DeltaPills comparisons={data.comparisons} metricKey="visitors" options={options} />
              )}
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">商品累计转化率</span>
                <span className="nr-kpi-tag">{isMultiPlatformMerged ? "分平台口径" : "客户 / 访客"}</span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">
                  {isMultiPlatformMerged ? "分平台查看" : formatOverviewMetric(data.summary.conversion)}
                </strong>
                {!isMultiPlatformMerged && (
                  <NetshopSparkline
                    values={data.trend.map((r) => r.metrics.conversion.value)}
                    color="#d48a29"
                    label="转化率走势"
                  />
                )}
              </div>
              {isMultiPlatformMerged ? (
                <div className="nr-kpi-foot">
                  <span>UV价值与转化率见下方逐店矩阵</span>
                </div>
              ) : (
                <DeltaPills comparisons={data.comparisons} metricKey="conversion" options={options} />
              )}
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">推广花费</span>
                <span className="nr-kpi-tag">
                  费率 {mergedSpendRate !== null ? `${(mergedSpendRate * 100).toFixed(2)}%` : "—"}
                </span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">{fmtCnyCompact(totalSpendCents)}</strong>
                <NetshopSparkline
                  values={chart2Points.map((p) => p.primary)}
                  color="#7c6bb8"
                  label="推广花费走势"
                />
              </div>
              {!isMultiPlatformMerged ? (
                <DeltaPills comparisons={data.comparisons} metricKey="spend" options={options} />
              ) : (
                <div className="nr-kpi-foot">
                  <span>归因成交 {fmtCnyCompact(totalPromoPayCents)}</span>
                </div>
              )}
            </article>

            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">推广 ROI (ROAS)</span>
                <span className="nr-kpi-tag">
                  {data.promotionAttribution === "tmall_gross_amount" || siblingData?.promotionAttribution === "tmall_gross_amount"
                    ? "总成交归因（含退前）"
                    : "平台归因"}
                </span>
              </div>
              <div className="nr-kpi-main">
                <strong className="nr-kpi-value">
                  {mergedRoas !== null ? `${mergedRoas.toFixed(2)}x` : "—"}
                </strong>
                <NetshopSparkline
                  values={data.trend.map((r) => r.metrics.roas.value)}
                  color="#396149"
                  label="ROI走势"
                />
              </div>
              {!isMultiPlatformMerged ? (
                <DeltaPills comparisons={data.comparisons} metricKey="roas" options={options} />
              ) : (
                <div className="nr-kpi-foot">
                  <span>归因成交 / 推广花费</span>
                </div>
              )}
            </article>
          </section>

          {/* 4. TWO TREND CHARTS ABOVE THE RANKING MATRIX (Explicitly Swapped per User Directive #2) */}
          <div className="nr-grid-2">
            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>{isMultiPlatformMerged ? "全平台成交额走势" : "平台成交额（柱）× 访客累计（折线）"}</h2>
                  <p className="nr-card-sub">
                    按{options.trend === "day" ? "日" : options.trend === "week" ? "自然周" : "自然月"}汇总 ·{" "}
                    {options.previous ? "虚线为环比基期成交额" : "悬停查看单期明细"}
                  </p>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopDualAxisChart
                  mode="bar-line"
                  points={chart1Points}
                  primaryLabel="平台成交额"
                  secondaryLabel={isMultiPlatformMerged ? undefined : "商品访客累计"}
                  baselineLabel={options.previous ? "环比基期成交额" : undefined}
                  primaryColor="#396149"
                  secondaryColor="#2d8a7e"
                  formatPrimary={(v) => fmtCnyCompact(v)}
                  formatPrimaryAxis={fmtWanAxis}
                  formatSecondary={(v) => `${fmtInt(v)} 人次`}
                  formatSecondaryAxis={(v) => fmtInt(v)}
                />
              </div>
            </section>

            <section className="nr-card">
              <header className="nr-card-head">
                <div>
                  <h2>
                    推广花费（柱）× {promoLineMetric === "roas" ? "推广 ROI（折线）" : "推广归因成交（折线）"}
                  </h2>
                  <p className="nr-card-sub">
                    平台推广归因数据 · 同店同日口径（不与 ERP 销售净额混算）
                  </p>
                </div>
                <div className="nr-seg" role="group" aria-label="推广图右轴指标">
                  <button
                    type="button"
                    aria-pressed={promoLineMetric === "roas"}
                    onClick={() => setPromoLineMetric("roas")}
                  >
                    推广 ROI
                  </button>
                  <button
                    type="button"
                    aria-pressed={promoLineMetric === "promotionPayment"}
                    onClick={() => setPromoLineMetric("promotionPayment")}
                  >
                    归因成交
                  </button>
                </div>
              </header>
              <div className="nr-card-body">
                <NetshopDualAxisChart
                  mode="bar-line"
                  points={chart2Points}
                  primaryLabel="推广花费"
                  secondaryLabel={promoLineMetric === "roas" ? "推广 ROI (ROAS)" : "推广归因成交"}
                  primaryColor="#7c6bb8"
                  secondaryColor="#d48a29"
                  formatPrimary={(v) => fmtCnyCompact(v)}
                  formatPrimaryAxis={fmtWanAxis}
                  formatSecondary={(v) =>
                    promoLineMetric === "roas"
                      ? v === null
                        ? "—"
                        : `${v.toFixed(2)}x`
                      : fmtCnyCompact(v)
                  }
                  formatSecondaryAxis={(v) =>
                    promoLineMetric === "roas" ? `${v.toFixed(1)}x` : fmtWanAxis(v)
                  }
                />
              </div>
            </section>
          </div>

          {/* 5. ALL-STORE PLATFORM HEALTH RANKING MATRIX BELOW CHARTS (Swapped per User Directive #2) */}
          <section className="nr-card data-refresh-region" aria-busy={pagingBusy}>
            <header className="nr-card-head">
              <div>
                <h2>全部网店平台健康排行矩阵</h2>
                <p className="nr-card-sub">
                  共 {stripShops.length} 家授权网店 · {data.periods.current.days} 天 · 点击任意行在右侧抽屉查看 7 日均线与单店详情
                </p>
              </div>
              {selectedShopKey && (
                <button
                  type="button"
                  className="nr-btn"
                  onClick={() => selectShopCard(options.platform, null)}
                >
                  清除单店聚焦，恢复全店指标与走势
                </button>
              )}
            </header>

            {stripShops.length === 0 || (mainKeys.every((k) => data.summary[k].value === null) && (!directoryData || mainKeys.every((k) => directoryData.summary[k].value === null))) ? (
              <div className="nr-empty-box" role="status">
                {data.shopPagination.total === 0
                  ? "当前授权范围暂无已导入的商品或推广数据。"
                  : "所选范围暂无可信平台指标，请检查日期范围或数据导入状态。"}
              </div>
            ) : (
              <div className="nr-table-wrap">
                <table className="nr-table">
                  <thead>
                    <tr>
                      <th className="left">排名</th>
                      <th className="left">平台 / 店铺</th>
                      <th>平台成交额 & 占比</th>
                      {options.previous && <th>成交环比</th>}
                      <th>访客累计</th>
                      <th>累计转化率</th>
                      <th>UV 价值</th>
                      <th>推广花费 / 费率</th>
                      <th>推广 ROI</th>
                      <th className="left">健康状态</th>
                      <th>诊断</th>
                    </tr>
                  </thead>
                  <tbody>
                    {stripShops.map((shop, idx) => {
                      const health = getShopHealth(shop);
                      const payVal = shop.metrics.payment.value;
                      const matrixDenom = isMultiPlatformMerged ? totalSalesCents : benchmarkPlatformTotal;
                      const share =
                        matrixDenom && matrixDenom > 0 && payVal !== null
                          ? Math.max(0, Math.min(1, payVal / matrixDenom))
                          : null;
                      const prevPay = shop.comparisons.payment.previous;
                      const isRowSelected = selectedShopKey === shop.shopKey;
                      return (
                        <tr
                          key={shop.shopKey}
                          className={`clickable${isRowSelected ? " selected" : ""}`}
                          onClick={() => setDrawerShop(shop)}
                        >
                          <td className="left">
                            <span className={`nr-rank${idx < 3 ? ` top-${idx + 1}` : ""}`}>{idx + 1}</span>
                          </td>
                          <td className="left">
                            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                              <span className="nr-platform-pill" data-platform={shop.platform}>
                                {shop.platform}
                              </span>
                              <strong>{shop.shopName}</strong>
                              {isRowSelected && <span className="nr-kpi-tag">当前聚焦</span>}
                            </div>
                          </td>
                          <td>
                            <div className="nr-share-mini">
                              <div>
                                <strong>{fmtCnyCompact(payVal)}</strong>
                                {share !== null && (
                                  <small style={{ display: "block", color: "#6e7e74" }}>
                                    {(share * 100).toFixed(1)}%
                                  </small>
                                )}
                              </div>
                              {share !== null && (
                                <span className="nr-share-track" aria-hidden="true">
                                  <span style={{ width: `${Math.max(4, share * 100).toFixed(0)}%` }} />
                                </span>
                              )}
                            </div>
                          </td>
                          {options.previous && (
                            <td>
                              <NetshopDeltaPill
                                value={prevPay.status === "available" ? prevPay.value : null}
                              />
                            </td>
                          )}
                          <td>{fmtInt(shop.metrics.visitors.value)}</td>
                          <td>{formatOverviewMetric(shop.metrics.conversion)}</td>
                          <td>
                            <MetricValue metric={shop.metrics.uvValue} yuan />
                          </td>
                          <td>
                            <div>{fmtCnyCompact(shop.metrics.spend.value)}</div>
                            <small style={{ color: "#6e7e74" }}>
                              费率 {formatOverviewMetric(shop.metrics.spendRate)}
                            </small>
                          </td>
                          <td>
                            <strong>
                              {shop.metrics.roas.value !== null
                                ? `${shop.metrics.roas.value.toFixed(2)}x`
                                : "—"}
                            </strong>
                          </td>
                          <td className="left">
                            <span className="nr-health-pill" data-tone={health.tone}>
                              {health.label}
                            </span>
                          </td>
                          <td>
                            <button
                              type="button"
                              className="nr-btn-ghost"
                              onClick={(event) => {
                                event.stopPropagation();
                                setDrawerShop(shop);
                              }}
                            >
                              详情 →
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}

            {data.shopPagination.total > data.shopPagination.pageSize && (
              <footer className="nr-table-footer">
                <span>
                  第 {shopPage} 页 · 共 {data.shopPagination.total} 家店铺
                </span>
                <div className="nr-pager">
                  <button
                    type="button"
                    className="nr-btn"
                    disabled={shopPage === 1 || pagingBusy}
                    onClick={() => {
                      setDrawerShop(null);
                      setShopPage((v) => v - 1);
                    }}
                  >
                    上一页店铺
                  </button>
                  <button
                    type="button"
                    className="nr-btn"
                    disabled={!data.shopPagination.hasMore || pagingBusy}
                    onClick={() => {
                      setDrawerShop(null);
                      setShopPage((v) => v + 1);
                    }}
                  >
                    下一页店铺
                  </button>
                </div>
              </footer>
            )}
          </section>

          {/* 6. Period Detail Table (Day / 7-Day with server pagination & amber low-metric highlight) */}
          <section className="nr-card data-refresh-region" aria-busy={pagingBusy}>
            <header className="nr-card-head">
              <div>
                <h2>
                  分期成交明细 · {options.platform}
                  {selectedShopKey ? ` · ${selectedShopKey.split("\u001f")[1]}` : ""}
                </h2>
                <p className="nr-card-sub">
                  商品累计口径 · 成交额（万元）· 推广花费（元）· 转化率或 ROAS 低于本期汇总标琥珀色提示
                </p>
              </div>
              <div className="nr-seg" role="group" aria-label="明细分组粒度">
                {(
                  [
                    ["day", "按日"],
                    ["seven_days", "每 7 天"],
                  ] as const
                ).map(([g, label]) => (
                  <button
                    key={g}
                    type="button"
                    aria-pressed={g === options.detail}
                    onClick={() => change({ detail: g })}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </header>
            <div className="nr-table-wrap">
              <table className="nr-table">
                <thead>
                  <tr>
                    <th className="left">期间</th>
                    {detailColumns.map((k) => (
                      <th key={k}>
                        {labels[k]}
                        {k === "payment" ? "（万）" : k === "spend" ? "（元）" : ""}
                      </th>
                    ))}
                    {options.previous && <th>成交环比</th>}
                    {options.yearAgo && <th>成交同比</th>}
                  </tr>
                </thead>
                <tbody>
                  <tr className="total-row">
                    <td className="left">周期汇总</td>
                    {detailColumns.map((k) => (
                      <td key={k}>
                        <MetricValue
                          metric={data.summary[k]}
                          yuan={k === "spend" || k === "averageOrder" || k === "uvValue"}
                        />
                      </td>
                    ))}
                    {options.previous && (
                      <td>
                        <NetshopDeltaPill
                          value={
                            data.comparisons.payment.previous.status === "available"
                              ? data.comparisons.payment.previous.value
                              : null
                          }
                        />
                      </td>
                    )}
                    {options.yearAgo && (
                      <td>
                        <NetshopDeltaPill
                          value={
                            data.comparisons.payment.yearAgo.status === "available"
                              ? data.comparisons.payment.yearAgo.value
                              : null
                          }
                        />
                      </td>
                    )}
                  </tr>
                  {data.details.map((row: OverviewRow) => (
                    <tr key={row.startDate}>
                      <td className="left">
                        <strong>{row.startDate}</strong>
                        {row.startDate !== row.endDate && (
                          <small style={{ display: "block", color: "#6e7e74" }}>
                            至 {row.endDate} · {row.days} 天
                          </small>
                        )}
                      </td>
                      {detailColumns.map((k) => {
                        const isLow =
                          ["conversion", "roas"].includes(k) &&
                          row.metrics[k].status === "available" &&
                          data.summary[k].status === "available" &&
                          row.metrics[k].value! < data.summary[k].value!;
                        return (
                          <td key={k} className={isLow ? "warn-cell" : undefined}>
                            <MetricValue
                              metric={row.metrics[k]}
                              yuan={k === "spend" || k === "averageOrder" || k === "uvValue"}
                            />
                          </td>
                        );
                      })}
                      {options.previous && (
                        <td
                          title={
                            row.comparisonDates.previous
                              ? `${row.comparisonDates.previous.startDate} 至 ${row.comparisonDates.previous.endDate}`
                              : "无法一一对齐"
                          }
                        >
                          <NetshopDeltaPill
                            value={
                              row.comparisons.payment.previous.status === "available"
                                ? row.comparisons.payment.previous.value
                                : null
                            }
                          />
                        </td>
                      )}
                      {options.yearAgo && (
                        <td
                          title={
                            row.comparisonDates.yearAgo
                              ? `${row.comparisonDates.yearAgo.startDate} 至 ${row.comparisonDates.yearAgo.endDate}`
                              : "无法一一对齐"
                          }
                        >
                          <NetshopDeltaPill
                            value={
                              row.comparisons.payment.yearAgo.status === "available"
                                ? row.comparisons.payment.yearAgo.value
                                : null
                            }
                          />
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <footer className="nr-table-footer">
              <span>
                共 {data.periods.current.days} 天 / {data.detailPagination.total} 行 · 每页{" "}
                {data.detailPagination.pageSize} 行{pagingBusy ? " · 加载中…" : ""}
              </span>
              <div className="nr-pager">
                <button
                  type="button"
                  className="nr-btn"
                  disabled={page <= 1 || pagingBusy}
                  onClick={() => setPage((v) => v - 1)}
                >
                  上一页
                </button>
                <span>
                  {page} / {Math.max(1, Math.ceil(data.detailPagination.total / data.detailPagination.pageSize))}
                </span>
                <button
                  type="button"
                  className="nr-btn"
                  disabled={!data.detailPagination.hasMore || pagingBusy}
                  onClick={() => setPage((v) => v + 1)}
                >
                  下一页
                </button>
              </div>
            </footer>
          </section>

          {/* Right Slide-Over Single-Shop Detail Drawer */}
          <NetshopSlideDrawer
            open={drawerShop !== null}
            title={drawerShop ? drawerShop.shopName : ""}
            subtitle={
              drawerShop
                ? `${drawerShop.platform} · ${startDate} 至 ${endDate} · 纯平台同版本快照`
                : undefined
            }
            onClose={() => setDrawerShop(null)}
            footer={
              drawerShop ? (
                <>
                  <button
                    type="button"
                    className="nr-btn"
                    onClick={() => {
                      const target = drawerShop;
                      setDrawerShop(null);
                      selectShopCard(target.platform, target.shopKey);
                    }}
                  >
                    仅在总览看此店
                  </button>
                  {onOpenShopAnalysis && (
                    <button
                      type="button"
                      className="nr-btn nr-btn-primary"
                      onClick={() => {
                        const target = drawerShop;
                        setDrawerShop(null);
                        onOpenShopAnalysis(target.platform, target.shopKey);
                      }}
                    >
                      进入店铺分析 →
                    </button>
                  )}
                </>
              ) : undefined
            }
          >
            {drawerShop && (
              <ShopDetailDrawerBody
                query={drawerShop.query}
                token={drawerShop.token}
                scopeKey={drawerShop.scopeKey}
                shopKey={drawerShop.shopKey}
                options={options}
                onVersionChange={refreshOverview}
              />
            )}
          </NetshopSlideDrawer>
        </>
      )}
    </div>
  );
}
