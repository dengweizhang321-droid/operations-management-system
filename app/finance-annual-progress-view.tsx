"use client";

import { useEffect, useMemo, useState } from "react";
import { buildFinanceAnnualProgressAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "./ai-page-context-provider";
import type { FinanceTarget } from "./module-view-shared";
import { formatCurrencyFromCents, validateFinanceTargetDeletionReason } from "./module-view-shared";
import { TARGET_BASIS_NOTE } from "@/lib/finance/target-basis-note";
import {
  buildSelectedAnnualReportWorkbook,
  type AnnualReportRowExport,
} from "@/lib/finance/annual-progress-export";
import { validAnnualProgress } from "@/lib/sales/view-response";
import { MonthCoverageDots } from "./ui/analytics/analytics-primitives";
import { chartColorAt } from "./ui/charts/chart-utils";
import Dialog from "./ui/dialog";
import FinanceShopMonthlyDrawer, { type MonthlyDrillTarget } from "./finance-shop-monthly-drawer";

export type AnnualShop = {
  key: string;
  platform: string;
  shopName: string;
  manager: string;
  target: FinanceTarget | null;
  netSalesCents: number | null;
  profitCents: number | null;
  grossProfitCents?: number | null;
  grossMarginSalesCents?: number | null;
  promotionExpenseCents?: number | null;
  promotionSalesCents?: number | null;
  salesProgress: number | null;
  profitProgress: number | null;
  grossMarginBps: number | null;
  grossMarginGapBps: number | null;
  promotionFeeRatioBps: number | null;
  promotionFeeGapBps: number | null;
  availableMonths: string[];
  missingMonths: string[];
  missingGrossMarginMonths: string[];
};

type AnnualProgress = {
  year: string;
  cutoffMonth: string | null;
  missingMonths: string[];
  companyTarget?: FinanceTarget | null;
  items: AnnualShop[];
  pagination: { total: number; truncated: boolean };
};

export type ProjectTargetDefaults = {
  salesTargetCents: number;
  profitTargetCents: number;
  grossMarginBps: number;
  promotionFeeRatioBps: number;
};

export type TargetColumnKey =
  | "manager"
  | "salesProg"
  | "profitProg"
  | "profitRate"
  | "grossMargin"
  | "promoRate"
  | "coverage"
  | "smallMargin"
  | "inventoryCleanup"
  | "stagnantInventory";

export type BatchDeleteTargetsRequest =
  | {
      scope: "ids";
      targets: Array<{ id: string; expectedVersion: number }>;
      reason: string;
      label: string;
    }
  | {
      scope: "platform";
      periodType: "year" | "month";
      periodKey: string;
      platform: string;
      expectedRevision: string;
      reason: string;
      label: string;
    }
  | {
      scope: "all_period";
      periodType: "year" | "month";
      periodKey: string;
      confirmPhrase: string;
      expectedRevision: string;
      reason: string;
      label: string;
    };

export type BatchUpdateManagerRequest =
  | {
      scope: "ids";
      targets: Array<{ id: string; expectedVersion: number }>;
      manager: string;
      label: string;
    }
  | {
      scope: "by_manager";
      periodType: "year" | "month";
      periodKey: string;
      fromManager: string;
      toManager: string;
      expectedRevision: string;
      label: string;
    };

export type BatchMutationResult = { ok: boolean; error?: string };

type CustomGroupDef = {
  id: string;
  name: string;
  platforms: string[];
};

type StatusFilter = "all" | "lead" | "behind" | "rate_breach" | "missing";
type SortColumn = "salesTarget" | "salesProg" | "profitProg" | "gmGap" | "promoGap";

type AuditModalState = {
  title: string;
  scopeText: string;
  warningText: string;
  requirePhrase?: string;
  onConfirm: (reason: string) => Promise<BatchMutationResult>;
};

const COLUMNS_STORAGE_KEY = "teruisi.financeTargets.columns.v1";
const GROUPS_STORAGE_KEY = "teruisi.financeTargets.groups.v1";
const HIDDEN_SHOPS_STORAGE_KEY = "teruisi.financeTargets.hiddenShopsByYear.v2";
const REPORT_SECTIONS_STORAGE_KEY = "teruisi.financeTargets.reportSections.v1";

type ReportSectionsConfig = {
  kpiCards: boolean;
  platformMix: boolean;
  projectRow: boolean;
  groupSubtotals: boolean;
};

const DEFAULT_REPORT_SECTIONS: ReportSectionsConfig = {
  kpiCards: true,
  platformMix: true,
  projectRow: true,
  groupSubtotals: true,
};

const REPORT_PRESETS: Array<{
  id: string;
  label: string;
  desc: string;
  sections: ReportSectionsConfig;
  columns: TargetColumnKey[];
}> = [
  {
    id: "standard",
    label: "标准五维考核",
    desc: "计分板 + 平台分布 + 树状分组 + 7 项核心列",
    sections: { kpiCards: true, platformMix: true, projectRow: true, groupSubtotals: true },
    columns: ["manager", "salesProg", "profitProg", "profitRate", "grossMargin", "promoRate", "coverage"],
  },
  {
    id: "executive",
    label: "精简汇报版",
    desc: "聚焦销售、利润与纯利润率 4 项核心指标",
    sections: { kpiCards: true, platformMix: true, projectRow: true, groupSubtotals: true },
    columns: ["manager", "salesProg", "profitProg", "profitRate"],
  },
  {
    id: "full",
    label: "全量经营版",
    desc: "展示全部板块与全部 10 项核心及扩展目标列",
    sections: { kpiCards: true, platformMix: true, projectRow: true, groupSubtotals: true },
    columns: [
      "manager",
      "salesProg",
      "profitProg",
      "profitRate",
      "grossMargin",
      "promoRate",
      "coverage",
      "smallMargin",
      "inventoryCleanup",
      "stagnantInventory",
    ],
  },
  {
    id: "flat",
    label: "纯明细榜单",
    desc: "隐藏顶部卡片与分组小计，按店铺平铺排行",
    sections: { kpiCards: false, platformMix: false, projectRow: true, groupSubtotals: false },
    columns: ["manager", "salesProg", "profitProg", "profitRate", "grossMargin", "promoRate"],
  },
];

function readStoredReportSections(): ReportSectionsConfig {
  if (typeof window === "undefined") return DEFAULT_REPORT_SECTIONS;
  try {
    const raw = window.localStorage.getItem(REPORT_SECTIONS_STORAGE_KEY);
    if (!raw) return DEFAULT_REPORT_SECTIONS;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return DEFAULT_REPORT_SECTIONS;
    const obj = parsed as Record<string, unknown>;
    return {
      kpiCards: typeof obj.kpiCards === "boolean" ? obj.kpiCards : true,
      platformMix: typeof obj.platformMix === "boolean" ? obj.platformMix : true,
      projectRow: typeof obj.projectRow === "boolean" ? obj.projectRow : true,
      groupSubtotals: typeof obj.groupSubtotals === "boolean" ? obj.groupSubtotals : true,
    };
  } catch {
    return DEFAULT_REPORT_SECTIONS;
  }
}

const ALL_COLUMN_DEFS: Array<{ key: TargetColumnKey; label: string; extended?: boolean }> = [
  { key: "manager", label: "负责人" },
  { key: "salesProg", label: "销售目标进度" },
  { key: "profitProg", label: "利润目标进度" },
  { key: "profitRate", label: "纯利润率" },
  { key: "grossMargin", label: "大毛利率目标" },
  { key: "promoRate", label: "推广费目标" },
  { key: "coverage", label: "数据覆盖（1—12月）" },
  { key: "smallMargin", label: "小毛利率目标", extended: true },
  { key: "inventoryCleanup", label: "库存清理目标", extended: true },
  { key: "stagnantInventory", label: "呆滞库存目标", extended: true },
];

const DEFAULT_VISIBLE_COLUMNS: TargetColumnKey[] = [
  "manager",
  "salesProg",
  "profitProg",
  "profitRate",
  "grossMargin",
  "promoRate",
  "coverage",
];

const amount = (value: number | null) => (value === null ? "暂无财报" : formatCurrencyFromCents(value));
const rate = (value: number | null) => (value === null ? "暂无财报" : `${(value / 100).toFixed(2)}%`);
const gapText = (value: number | null) =>
  value === null ? "暂无对照" : `${value > 0 ? "+" : ""}${(value / 100).toFixed(2)}pp`;

function readStoredColumns(): TargetColumnKey[] {
  if (typeof window === "undefined") return DEFAULT_VISIBLE_COLUMNS;
  try {
    const raw = window.localStorage.getItem(COLUMNS_STORAGE_KEY);
    if (!raw) return DEFAULT_VISIBLE_COLUMNS;
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return DEFAULT_VISIBLE_COLUMNS;
    const valid = parsed.filter(
      (item): item is TargetColumnKey =>
        typeof item === "string" && ALL_COLUMN_DEFS.some((col) => col.key === item),
    );
    return valid.length > 0 ? Array.from(new Set(valid)) : DEFAULT_VISIBLE_COLUMNS;
  } catch {
    return DEFAULT_VISIBLE_COLUMNS;
  }
}

function readStoredGroups(): CustomGroupDef[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(GROUPS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const seenIds = new Set<string>();
    const seenPlatforms = new Set<string>();
    const result: CustomGroupDef[] = [];
    for (const entry of parsed) {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) continue;
      const obj = entry as Record<string, unknown>;
      if (typeof obj.id !== "string" || typeof obj.name !== "string" || !Array.isArray(obj.platforms)) continue;
      const id = obj.id.trim();
      const name = obj.name.trim();
      const platforms = obj.platforms.filter(
        (p): p is string => typeof p === "string" && p.trim().length > 0 && !seenPlatforms.has(p),
      );
      if (!id || seenIds.has(id) || !name || platforms.length === 0) continue;
      seenIds.add(id);
      for (const p of platforms) seenPlatforms.add(p);
      result.push({ id, name, platforms });
    }
    return result;
  } catch {
    return [];
  }
}

function readStoredHiddenByYear(): Record<string, string[]> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(HIDDEN_SHOPS_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, string[]> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (/^\d{4}$/.test(k) && Array.isArray(v)) {
        const clean = v.filter((item): item is string => typeof item === "string" && item.length > 0);
        if (clean.length > 0) out[k] = Array.from(new Set(clean));
      }
    }
    return out;
  } catch {
    return {};
  }
}

function writeStoredJson(key: string, value: unknown) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // ignore storage quota errors
  }
}

function MiniBullet({
  value,
  target,
  pace,
  tone = "brand",
  lowerIsBetter = false,
  pinLabel,
}: {
  value: number | null;
  target: number;
  pace: number | null;
  tone?: "brand" | "teal";
  lowerIsBetter?: boolean;
  pinLabel?: string;
}) {
  const pct = value === null ? 0 : Math.min(100, Math.max(0, value * 100));
  const pacePct = pace === null ? null : Math.min(100, Math.max(0, pace * 100));
  const unfavorable =
    target > 0 && value !== null && pace !== null && (lowerIsBetter ? value > pace : value < pace);
  const fillClass =
    value !== null && value < 0
      ? "ar-bullet-fill ar-bullet-fill-danger"
      : lowerIsBetter
        ? unfavorable
          ? "ar-bullet-fill ar-bullet-fill-danger"
          : "ar-bullet-fill ar-bullet-fill-teal"
        : tone === "teal"
          ? "ar-bullet-fill ar-bullet-fill-teal"
          : "ar-bullet-fill";

  return (
    <div className="ar-bullet-track" style={{ margin: "4px 0 2px", height: 8 }}>
      <div
        className={fillClass}
        style={{
          width: `${pct.toFixed(1)}%`,
          background: !lowerIsBetter && unfavorable && (value ?? 0) >= 0 ? "var(--chart-3)" : undefined,
        }}
      />
      {!lowerIsBetter && unfavorable && pacePct !== null && (
        <div
          className="ar-bullet-deficit"
          style={{ left: `${pct.toFixed(1)}%`, width: `${Math.max(0.5, pacePct - pct).toFixed(1)}%` }}
        />
      )}
      {target > 0 && pacePct !== null && (
        <div
          title={pinLabel ?? `时间进度 ${pacePct.toFixed(1)}%`}
          style={{
            position: "absolute",
            left: `${pacePct.toFixed(1)}%`,
            top: "-3px",
            bottom: "-3px",
            width: "2px",
            borderRadius: "2px",
            background: unfavorable ? "var(--color-warning)" : "var(--color-brand-hover)",
            pointerEvents: "none",
          }}
        />
      )}
    </div>
  );
}

function AmountMetric({
  target,
  actual,
  progress,
  pace,
  tone = "brand",
  missingNote,
}: {
  target: number;
  actual: number | null;
  progress: number | null;
  pace: number | null;
  tone?: "brand" | "teal";
  missingNote?: string;
}) {
  return (
    <div className="annual-target-metric">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 6 }}>
        <strong>{target > 0 ? amount(target) : "未设目标"}</strong>
        <span
          className={
            progress === null
              ? "ar-muted"
              : progress < 0
                ? "ar-up"
                : pace !== null && progress < pace
                  ? "ar-pace-warn"
                  : "ar-pace-ok"
          }
          style={{ fontSize: 11.5, fontVariantNumeric: "tabular-nums" }}
        >
          {target <= 0 ? "—" : progress === null ? "暂无财报" : `${(progress * 100).toFixed(1)}%`}
        </span>
      </div>
      <small>
        年累计 {amount(actual)}
        {missingNote ? ` · ${missingNote}` : ""}
      </small>
      {target > 0 && <MiniBullet value={progress} target={target} pace={pace} tone={tone} />}
    </div>
  );
}

function RateMetric({
  target,
  actual,
  difference,
  lowerIsBetter = false,
  actualEmptyLabel = "暂无财报",
}: {
  target: number;
  actual: number | null;
  difference: number | null;
  lowerIsBetter?: boolean;
  actualEmptyLabel?: string;
}) {
  const favorable = difference === null ? null : lowerIsBetter ? difference <= 0 : difference >= 0;
  return (
    <div className="annual-target-metric annual-rate-metric">
      <strong>{target > 0 ? `${lowerIsBetter ? "≤" : ""}${(target / 100).toFixed(2)}%` : "未设目标"}</strong>
      <small>年累计 {actual === null ? actualEmptyLabel : rate(actual)}</small>
      <em className={favorable === null ? "" : favorable ? "favorable" : "unfavorable"}>{gapText(difference)}</em>
    </div>
  );
}

function computeAggregate(rows: AnnualShop[]) {
  let salesTargetSum = 0;
  let salesReportingTargetSum = 0;
  let salesActualSum = 0;
  let salesShopCount = 0;
  let salesActualCount = 0;

  let profitTargetSum = 0;
  let profitReportingTargetSum = 0;
  let profitActualSum = 0;
  let profitShopCount = 0;
  let profitActualCount = 0;

  // Matched shop sets for pure profit rate (same inclusion: tSales > 0 && tProfit > 0; preserves negative netSales).
  let prTargetSalesSum = 0;
  let prTargetProfitSum = 0;
  let prMatchedTargetSalesSum = 0;
  let prMatchedTargetProfitSum = 0;
  let prActualSalesSum = 0;
  let prActualProfitSum = 0;
  let prMatchedCount = 0;
  let prTotalTargetCount = 0;

  // Gross margin: strict same-set inclusion (tSales > 0 && tGm > 0) and direct sum of server numerators/denominators (including negative netSales).
  let gmTargetWeighted = 0;
  let gmTargetWeight = 0;
  let gmMatchedTargetWeighted = 0;
  let gmMatchedTargetWeight = 0;
  let gmActualProfitSum = 0;
  let gmActualSalesSum = 0;
  let gmActualCount = 0;
  let gmPassCount = 0;
  let gmTotalCount = 0;

  // Promotion fee ratio: strict same-set inclusion (tSales > 0 && tPromo > 0) and direct sum of server numerators/denominators.
  let promoTargetWeighted = 0;
  let promoTargetWeight = 0;
  let promoMatchedTargetWeighted = 0;
  let promoMatchedTargetWeight = 0;
  let promoActualExpenseSum = 0;
  let promoActualSalesSum = 0;
  let promoActualCount = 0;
  let promoPassCount = 0;
  let promoTotalCount = 0;

  for (const row of rows) {
    const tSales = row.target?.salesTargetCents ?? 0;
    const tProfit = row.target?.profitTargetCents ?? 0;
    const tGm = row.target?.grossMarginBps ?? 0;
    const tPromo = row.target?.promotionFeeRatioBps ?? 0;

    if (tSales > 0) {
      salesTargetSum += tSales;
      salesShopCount += 1;
      if (row.netSalesCents !== null) {
        salesReportingTargetSum += tSales;
        salesActualSum += row.netSalesCents;
        salesActualCount += 1;
      }
    }
    if (tProfit > 0) {
      profitTargetSum += tProfit;
      profitShopCount += 1;
      if (row.profitCents !== null) {
        profitReportingTargetSum += tProfit;
        profitActualSum += row.profitCents;
        profitActualCount += 1;
      }
    }
    if (tSales > 0 && tProfit > 0) {
      prTotalTargetCount += 1;
      prTargetSalesSum += tSales;
      prTargetProfitSum += tProfit;
      if (row.netSalesCents !== null && row.profitCents !== null) {
        prMatchedCount += 1;
        prMatchedTargetSalesSum += tSales;
        prMatchedTargetProfitSum += tProfit;
        prActualSalesSum += row.netSalesCents;
        prActualProfitSum += row.profitCents;
      }
    }

    if (tGm > 0) {
      gmTotalCount += 1;
      if (row.grossMarginGapBps !== null && row.grossMarginGapBps >= 0) gmPassCount += 1;
      if (tSales > 0) {
        gmTargetWeighted += tSales * tGm;
        gmTargetWeight += tSales;
        if (
          row.grossProfitCents !== null &&
          row.grossProfitCents !== undefined &&
          row.grossMarginSalesCents !== null &&
          row.grossMarginSalesCents !== undefined
        ) {
          gmActualCount += 1;
          gmActualProfitSum += row.grossProfitCents;
          gmActualSalesSum += row.grossMarginSalesCents;
          gmMatchedTargetWeighted += tSales * tGm;
          gmMatchedTargetWeight += tSales;
        }
      }
    }

    if (tPromo > 0) {
      promoTotalCount += 1;
      if (row.promotionFeeGapBps !== null && row.promotionFeeGapBps <= 0) promoPassCount += 1;
      if (tSales > 0) {
        promoTargetWeighted += tSales * tPromo;
        promoTargetWeight += tSales;
        if (
          row.promotionExpenseCents !== null &&
          row.promotionExpenseCents !== undefined &&
          row.promotionSalesCents !== null &&
          row.promotionSalesCents !== undefined
        ) {
          promoActualCount += 1;
          promoActualExpenseSum += row.promotionExpenseCents;
          promoActualSalesSum += row.promotionSalesCents;
          promoMatchedTargetWeighted += tSales * tPromo;
          promoMatchedTargetWeight += tSales;
        }
      }
    }
  }

  // 当整组/整年均未设置单店目标（如 2025 历史财报年）时，仍汇总全部有财报店铺的实际经营数据，便于查看历史年度表现。
  if (salesShopCount === 0 && profitShopCount === 0 && gmTotalCount === 0 && promoTotalCount === 0) {
    for (const row of rows) {
      if (row.netSalesCents !== null) {
        salesActualSum += row.netSalesCents;
        salesActualCount += 1;
      }
      if (row.profitCents !== null) {
        profitActualSum += row.profitCents;
        profitActualCount += 1;
      }
      if (row.netSalesCents !== null && row.profitCents !== null) {
        prMatchedCount += 1;
        prActualSalesSum += row.netSalesCents;
        prActualProfitSum += row.profitCents;
      }
      if (
        row.grossProfitCents !== null &&
        row.grossProfitCents !== undefined &&
        row.grossMarginSalesCents !== null &&
        row.grossMarginSalesCents !== undefined
      ) {
        gmActualCount += 1;
        gmActualProfitSum += row.grossProfitCents;
        gmActualSalesSum += row.grossMarginSalesCents;
      }
      if (
        row.promotionExpenseCents !== null &&
        row.promotionExpenseCents !== undefined &&
        row.promotionSalesCents !== null &&
        row.promotionSalesCents !== undefined
      ) {
        promoActualCount += 1;
        promoActualExpenseSum += row.promotionExpenseCents;
        promoActualSalesSum += row.promotionSalesCents;
      }
    }
  }

  const targetProfitRateBps = prTargetSalesSum > 0 ? Math.round((prTargetProfitSum / prTargetSalesSum) * 10_000) : null;
  const matchedTargetProfitRateBps =
    prMatchedTargetSalesSum > 0 ? Math.round((prMatchedTargetProfitSum / prMatchedTargetSalesSum) * 10_000) : null;
  const comparableTargetProfitRateBps = prMatchedCount > 0 ? matchedTargetProfitRateBps : targetProfitRateBps;
  const prNonPositiveSales = prMatchedCount > 0 && prActualSalesSum <= 0;
  const actualProfitRateBps =
    prMatchedCount > 0 && prActualSalesSum > 0 ? Math.round((prActualProfitSum / prActualSalesSum) * 10_000) : null;
  const profitRateGapBps =
    actualProfitRateBps !== null && matchedTargetProfitRateBps !== null
      ? actualProfitRateBps - matchedTargetProfitRateBps
      : null;

  const targetGmBps = gmTargetWeight > 0 ? Math.round(gmTargetWeighted / gmTargetWeight) : null;
  const matchedTargetGmBps =
    gmMatchedTargetWeight > 0 ? Math.round(gmMatchedTargetWeighted / gmMatchedTargetWeight) : null;
  const comparableTargetGmBps = gmActualCount > 0 ? matchedTargetGmBps : targetGmBps;
  const gmNonPositiveSales = gmActualCount > 0 && gmActualSalesSum <= 0;
  const actualGmBps =
    gmActualCount > 0 && gmActualSalesSum > 0 ? Math.round((gmActualProfitSum / gmActualSalesSum) * 10_000) : null;
  const gmGapBps = actualGmBps !== null && matchedTargetGmBps !== null ? actualGmBps - matchedTargetGmBps : null;

  const targetPromoBps = promoTargetWeight > 0 ? Math.round(promoTargetWeighted / promoTargetWeight) : null;
  const matchedTargetPromoBps =
    promoMatchedTargetWeight > 0 ? Math.round(promoMatchedTargetWeighted / promoMatchedTargetWeight) : null;
  const comparableTargetPromoBps = promoActualCount > 0 ? matchedTargetPromoBps : targetPromoBps;
  const promoNonPositiveSales = promoActualCount > 0 && promoActualSalesSum <= 0;
  const actualPromoBps =
    promoActualCount > 0 && promoActualSalesSum > 0
      ? Math.round((promoActualExpenseSum / promoActualSalesSum) * 10_000)
      : null;
  const promoGapBps =
    actualPromoBps !== null && matchedTargetPromoBps !== null ? actualPromoBps - matchedTargetPromoBps : null;

  return {
    salesTargetSum,
    salesReportingTargetSum,
    salesActualSum,
    salesShopCount,
    salesActualCount,
    salesMissingCount: salesShopCount - salesActualCount,
    salesCompletion: salesReportingTargetSum > 0 && salesActualCount > 0 ? salesActualSum / salesReportingTargetSum : null,
    profitTargetSum,
    profitReportingTargetSum,
    profitActualSum,
    profitShopCount,
    profitActualCount,
    profitMissingCount: profitShopCount - profitActualCount,
    profitCompletion: profitReportingTargetSum > 0 && profitActualCount > 0 ? profitActualSum / profitReportingTargetSum : null,
    targetProfitRateBps,
    comparableTargetProfitRateBps,
    actualProfitRateBps,
    profitRateGapBps,
    prNonPositiveSales,
    prMatchedCount,
    prTotalTargetCount,
    targetGmBps,
    comparableTargetGmBps,
    actualGmBps,
    gmGapBps,
    gmNonPositiveSales,
    gmActualCount,
    gmPassCount,
    gmTotalCount,
    targetPromoBps,
    comparableTargetPromoBps,
    actualPromoBps,
    promoGapBps,
    promoNonPositiveSales,
    promoActualCount,
    promoPassCount,
    promoTotalCount,
  };
}

export default function FinanceAnnualProgressView({
  year,
  refreshKey,
  canManageTargets,
  busy = false,
  onYearChange,
  onEdit,
  onEditCompanyTarget,
  onDeleteCompanyTarget,
  onCreateForPlatform,
  onDelete,
  onBatchDeleteTargets,
  onBatchUpdateManager,
  onVisibleColumnsChange,
}: {
  year: string;
  refreshKey: number;
  canManageTargets: boolean;
  busy?: boolean;
  onYearChange?: (year: string) => void;
  onEdit: (row: AnnualShop) => void;
  onEditCompanyTarget?: (companyTarget: FinanceTarget | null, defaults: ProjectTargetDefaults) => void;
  onDeleteCompanyTarget?: (companyTarget: FinanceTarget) => void;
  onCreateForPlatform?: (platform: string) => void;
  onDelete: (row: AnnualShop) => void;
  onBatchDeleteTargets?: (request: BatchDeleteTargetsRequest) => Promise<BatchMutationResult>;
  onBatchUpdateManager?: (request: BatchUpdateManagerRequest) => Promise<BatchMutationResult>;
  onVisibleColumnsChange?: (columns: TargetColumnKey[]) => void;
}) {
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<{ key: string; payload: AnnualProgress; revision: string | null } | null>(null);
  const requestKey = `${year}:${page}`;
  const data = result?.key === requestKey ? result.payload : null;
  const financeRevision = result?.key === requestKey ? result.revision : null;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);

  // 模板 1 筛选 / 排序 / 树折叠 / 选中态
  const [groupFilter, setGroupFilter] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [searchText, setSearchText] = useState("");
  const [showUntargeted, setShowUntargeted] = useState(true);
  const [sortCol, setSortCol] = useState<SortColumn>("salesTarget");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [openDropdown, setOpenDropdown] = useState<string | null>(null);

  // 栏位 / 报表板块 / 自定义分组 / 按年份隐藏无目标财报店铺（首帧用 SSR 安全默认值，挂载后从 localStorage 水合）
  const [prefsHydrated, setPrefsHydrated] = useState(false);
  const [visibleColumns, setVisibleColumns] = useState<TargetColumnKey[]>(DEFAULT_VISIBLE_COLUMNS);
  const [reportSections, setReportSections] = useState<ReportSectionsConfig>(DEFAULT_REPORT_SECTIONS);
  const [customGroups, setCustomGroups] = useState<CustomGroupDef[]>([]);
  const [hiddenShopsByYear, setHiddenShopsByYear] = useState<Record<string, string[]>>({});
  const hiddenShopKeys = useMemo(() => hiddenShopsByYear[year] ?? [], [hiddenShopsByYear, year]);

  // 弹窗状态
  const [manageModalOpen, setManageModalOpen] = useState(false);
  const [newGroupName, setNewGroupName] = useState("");
  const [newGroupPlatforms, setNewGroupPlatforms] = useState<string[]>([]);
  const [managersModalOpen, setManagersModalOpen] = useState(false);
  const [handoverDraft, setHandoverDraft] = useState<{ from: string; to: string } | null>(null);
  const [clearManagerDraft, setClearManagerDraft] = useState<{ name: string; shops: string[] } | null>(null);
  const [managersModalError, setManagersModalError] = useState("");
  const [batchMgrModalOpen, setBatchMgrModalOpen] = useState(false);
  const [batchMgrInput, setBatchMgrInput] = useState("");
  const [batchMgrError, setBatchMgrError] = useState("");
  const [platformDeleteModalOpen, setPlatformDeleteModalOpen] = useState(false);
  const [platformDeleteChoice, setPlatformDeleteChoice] = useState("");
  const [auditModal, setAuditModal] = useState<AuditModalState | null>(null);
  const [auditReason, setAuditReason] = useState("");
  const [auditPhrase, setAuditPhrase] = useState("");
  const [auditError, setAuditError] = useState("");
  const [monthlyDrill, setMonthlyDrill] = useState<MonthlyDrillTarget | null>(null);

  useEffect(() => {
    setVisibleColumns(readStoredColumns());
    setReportSections(readStoredReportSections());
    setCustomGroups(readStoredGroups());
    setHiddenShopsByYear(readStoredHiddenByYear());
    setPrefsHydrated(true);
  }, []);

  useEffect(() => {
    if (!prefsHydrated) return;
    writeStoredJson(COLUMNS_STORAGE_KEY, visibleColumns);
    onVisibleColumnsChange?.(visibleColumns);
  }, [prefsHydrated, visibleColumns, onVisibleColumnsChange]);

  useEffect(() => {
    if (!prefsHydrated) return;
    writeStoredJson(REPORT_SECTIONS_STORAGE_KEY, reportSections);
  }, [prefsHydrated, reportSections]);

  useEffect(() => {
    if (!prefsHydrated) return;
    writeStoredJson(GROUPS_STORAGE_KEY, customGroups);
  }, [prefsHydrated, customGroups]);

  useEffect(() => {
    if (!prefsHydrated) return;
    writeStoredJson(HIDDEN_SHOPS_STORAGE_KEY, hiddenShopsByYear);
  }, [prefsHydrated, hiddenShopsByYear]);

  useEffect(() => {
    if (!openDropdown) return;
    const onDocClick = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target?.closest(".ar-t1-dd")) setOpenDropdown(null);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpenDropdown(null);
    };
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [openDropdown]);

  // 切页、切年或外部刷新时自动收起可能持有过期版本快照的操作弹窗
  useEffect(() => {
    setOpenDropdown(null);
    setAuditModal(null);
    setBatchMgrModalOpen(false);
    setPlatformDeleteModalOpen(false);
    setHandoverDraft(null);
    setClearManagerDraft(null);
    setManagersModalError("");
    setBatchMgrError("");
  }, [year, page, refreshKey]);

  const annualAiDetails = useMemo(
    () =>
      buildFinanceAnnualProgressAiPageDetails({
        year,
        cutoffMonth: data?.cutoffMonth ?? null,
        items: data?.items,
        page,
      }),
    [data?.cutoffMonth, data?.items, page, year],
  );
  useAiPageDetails("sales", annualAiDetails);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timeout = window.setTimeout(() => {
      if (active) {
        setError("年度进度读取超时，请重试。");
        setLoading(false);
        controller.abort();
      }
    }, 30_000);
    setLoading(true);
    setError("");
    void fetch(`/api/finance/targets?view=annual&year=${year}&page=${page}&pageSize=100`, {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (response) => {
        const payload = (await response.json().catch(() => null)) as (AnnualProgress & { error?: string }) | null;
        if (!response.ok) throw new Error(payload?.error || `年度进度读取失败（${response.status}）`);
        if (!validAnnualProgress(payload, year, page) || !payload) {
          throw new Error("年度进度响应格式不完整，请重试。");
        }
        const revision = response.headers.get("x-finance-data-revision")?.trim() || null;
        if (active && !controller.signal.aborted) {
          setResult({ key: requestKey, payload, revision });
          setSelectedKeys([]);
        }
      })
      .catch((reason) => {
        if (active && !controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : "年度进度读取失败。");
        }
      })
      .finally(() => {
        window.clearTimeout(timeout);
        if (active && !controller.signal.aborted) setLoading(false);
      });
    return () => {
      active = false;
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [year, page, refreshKey, retry, requestKey]);

  const [currentCalendarYear] = useState(() => new Date(Date.now() + 8 * 60 * 60 * 1000).getUTCFullYear());
  const isPastYear = Number(year) < currentCalendarYear;
  const cutoffMonthNum =
    data?.cutoffMonth && /^\d{4}-\d{2}$/.test(data.cutoffMonth) ? Number(data.cutoffMonth.slice(5)) : null;
  const timePace = isPastYear
    ? 1
    : cutoffMonthNum !== null && cutoffMonthNum >= 1 && cutoffMonthNum <= 12
      ? cutoffMonthNum / 12
      : null;
  const remainingMonths = isPastYear ? 0 : cutoffMonthNum !== null ? Math.max(0, 12 - cutoffMonthNum) : 12;
  const isPartialPage = Boolean(data && (page > 1 || data.pagination.truncated));

  const hiddenSet = useMemo(() => new Set(hiddenShopKeys), [hiddenShopKeys]);
  const visibleColumnSet = useMemo(() => new Set(visibleColumns), [visibleColumns]);
  const selectedSet = useMemo(() => new Set(selectedKeys), [selectedKeys]);

  // 过滤掉被用户手动隐藏的无目标财报店（有目标的店铺永不静默隐藏，防误遮考核项）
  const activeItems = useMemo(() => {
    if (!data) return [];
    return data.items.filter((row) => row.target !== null || !hiddenSet.has(row.key));
  }, [data, hiddenSet]);

  const hiddenActiveCount = useMemo(() => {
    if (!data) return 0;
    return data.items.filter((row) => row.target === null && hiddenSet.has(row.key)).length;
  }, [data, hiddenSet]);

  const summaryStats = useMemo(() => (data ? computeAggregate(activeItems) : null), [data, activeItems]);

  const allPlatforms = useMemo(() => {
    const set = new Set<string>();
    for (const row of activeItems) set.add(row.platform || "未分组");
    return Array.from(set).sort((a, b) => a.localeCompare(b, "zh-CN"));
  }, [activeItems]);

  const deletablePlatforms = useMemo(() => {
    const set = new Set<string>();
    for (const row of activeItems) {
      if (row.target && row.target.platform) set.add(row.target.platform);
    }
    return Array.from(set).sort((a, b) => a.localeCompare(b, "zh-CN"));
  }, [activeItems]);

  const assignedPlatformOwner = useMemo(() => {
    const map = new Map<string, string>();
    for (const cg of customGroups) {
      for (const p of cg.platforms) {
        if (!map.has(p)) map.set(p, cg.name);
      }
    }
    return map;
  }, [customGroups]);

  const addHiddenKeysForYear = (keys: string[]) => {
    if (keys.length === 0) return;
    setHiddenShopsByYear((prev) => ({
      ...prev,
      [year]: Array.from(new Set([...(prev[year] ?? []), ...keys])),
    }));
  };

  const clearHiddenKeysForYear = () => {
    setHiddenShopsByYear((prev) => {
      const next = { ...prev };
      delete next[year];
      return next;
    });
  };

  // 构建平台分组（优先匹配用户自定义分组，其余按真实 platform 自动归组）
  const groupedData = useMemo(() => {
    const platformToCustom = new Map<string, CustomGroupDef>();
    for (const cg of customGroups) {
      for (const p of cg.platforms) {
        if (!platformToCustom.has(p)) platformToCustom.set(p, cg);
      }
    }
    const bucket = new Map<string, { id: string; name: string; platforms: Set<string>; rows: AnnualShop[] }>();
    for (const cg of customGroups) {
      bucket.set(cg.id, { id: cg.id, name: cg.name, platforms: new Set(cg.platforms), rows: [] });
    }
    for (const row of activeItems) {
      const p = row.platform || "未分组";
      const cg = platformToCustom.get(p);
      const gid = cg ? cg.id : `platform:${p}`;
      const gname = cg ? cg.name : p;
      const existing = bucket.get(gid);
      if (existing) {
        existing.platforms.add(p);
        existing.rows.push(row);
      } else {
        bucket.set(gid, { id: gid, name: gname, platforms: new Set([p]), rows: [row] });
      }
    }
    return Array.from(bucket.values())
      .filter((g) => g.rows.length > 0 || customGroups.some((c) => c.id === g.id))
      .map((g, idx) => ({
        ...g,
        platformList: Array.from(g.platforms),
        color: chartColorAt(idx),
        agg: computeAggregate(g.rows),
      }))
      .sort((a, b) => b.agg.salesTargetSum - a.agg.salesTargetSum || a.name.localeCompare(b.name, "zh-CN"));
  }, [activeItems, customGroups]);

  // 负责人目录聚合
  const managerSummaries = useMemo(() => {
    const map = new Map<string, AnnualShop[]>();
    for (const row of activeItems) {
      const mgr = row.manager.trim();
      if (!mgr) continue;
      const list = map.get(mgr);
      if (list) list.push(row);
      else map.set(mgr, [row]);
    }
    return Array.from(map.entries())
      .map(([name, rows]) => ({ name, rows, agg: computeAggregate(rows) }))
      .sort((a, b) => b.agg.salesTargetSum - a.agg.salesTargetSum || a.name.localeCompare(b.name, "zh-CN"));
  }, [activeItems]);

  const classifyRow = (row: AnnualShop): "lead" | "behind" | "none" => {
    if (!row.target) return "none";
    const sBehind = timePace !== null && row.salesProgress !== null && row.salesProgress < timePace;
    const pBehind = timePace !== null && row.profitProgress !== null && row.profitProgress < timePace;
    const rateBreach =
      (row.grossMarginGapBps !== null && row.grossMarginGapBps < 0) ||
      (row.promotionFeeGapBps !== null && row.promotionFeeGapBps > 0);
    if (row.netSalesCents === null || sBehind || pBehind || rateBreach || (row.profitCents !== null && row.profitCents < 0)) {
      return "behind";
    }
    return "lead";
  };

  const kw = searchText.trim().toLocaleLowerCase("zh-CN");
  const filterRow = (row: AnnualShop) => {
    if (!showUntargeted && !row.target) return false;
    if (statusFilter === "lead" && classifyRow(row) !== "lead") return false;
    if (statusFilter === "behind" && classifyRow(row) !== "behind") return false;
    if (
      statusFilter === "rate_breach" &&
      !((row.grossMarginGapBps !== null && row.grossMarginGapBps < 0) || (row.promotionFeeGapBps !== null && row.promotionFeeGapBps > 0))
    ) {
      return false;
    }
    if (statusFilter === "missing" && row.missingMonths.length === 0 && row.missingGrossMarginMonths.length === 0) {
      return false;
    }
    if (kw && !`${row.shopName} ${row.platform} ${row.manager}`.toLocaleLowerCase("zh-CN").includes(kw)) {
      return false;
    }
    return true;
  };

  const sortRows = (rows: AnnualShop[]) => {
    const dir = sortDir === "asc" ? 1 : -1;
    return [...rows].sort((a, b) => {
      const valueOf = (row: AnnualShop): number | null => {
        switch (sortCol) {
          case "salesProg":
            return row.salesProgress;
          case "profitProg":
            return row.profitProgress;
          case "gmGap":
            return row.grossMarginGapBps;
          case "promoGap":
            return row.promotionFeeGapBps;
          default:
            return row.target && row.target.salesTargetCents > 0 ? row.target.salesTargetCents : null;
        }
      };
      const av = valueOf(a);
      const bv = valueOf(b);
      if (av === null && bv === null) return a.shopName.localeCompare(b.shopName, "zh-CN");
      if (av === null) return 1;
      if (bv === null) return -1;
      return (av - bv) * dir;
    });
  };

  const toggleSort = (col: SortColumn) => {
    if (sortCol === col) setSortDir((d) => (d === "desc" ? "asc" : "desc"));
    else {
      setSortCol(col);
      setSortDir("desc");
    }
  };
  const sortArrow = (col: SortColumn) => (sortCol === col ? (sortDir === "desc" ? " ↓" : " ↑") : " ↕");

  const visibleFilteredRows = useMemo(() => {
    const normalizedKw = searchText.trim().toLocaleLowerCase("zh-CN");
    const list: AnnualShop[] = [];
    for (const g of groupedData) {
      if (groupFilter !== "all" && g.id !== groupFilter) continue;
      for (const r of g.rows) {
        if (!showUntargeted && !r.target) continue;
        if (statusFilter === "lead" || statusFilter === "behind") {
          const sBehind = timePace !== null && r.salesProgress !== null && r.salesProgress < timePace;
          const pBehind = timePace !== null && r.profitProgress !== null && r.profitProgress < timePace;
          const rateBreach =
            (r.grossMarginGapBps !== null && r.grossMarginGapBps < 0) ||
            (r.promotionFeeGapBps !== null && r.promotionFeeGapBps > 0);
          const status = !r.target
            ? "none"
            : r.netSalesCents === null || sBehind || pBehind || rateBreach || (r.profitCents !== null && r.profitCents < 0)
              ? "behind"
              : "lead";
          if (status !== statusFilter) continue;
        }
        if (
          statusFilter === "rate_breach" &&
          !((r.grossMarginGapBps !== null && r.grossMarginGapBps < 0) || (r.promotionFeeGapBps !== null && r.promotionFeeGapBps > 0))
        ) {
          continue;
        }
        if (statusFilter === "missing" && r.missingMonths.length === 0 && r.missingGrossMarginMonths.length === 0) {
          continue;
        }
        if (normalizedKw && !`${r.shopName} ${r.platform} ${r.manager}`.toLocaleLowerCase("zh-CN").includes(normalizedKw)) {
          continue;
        }
        list.push(r);
      }
    }
    return list;
  }, [groupedData, groupFilter, showUntargeted, statusFilter, searchText, timePace]);

  // 筛选条件变化时自动剔除已不可见的勾选，防止误操作隐藏店铺
  useEffect(() => {
    const visibleKeySet = new Set(visibleFilteredRows.map((r) => r.key));
    setSelectedKeys((prev) => {
      const next = prev.filter((k) => visibleKeySet.has(k));
      return next.length === prev.length ? prev : next;
    });
  }, [visibleFilteredRows]);

  const allVisibleSelected =
    visibleFilteredRows.length > 0 && visibleFilteredRows.every((r) => selectedSet.has(r.key));

  const selectedRows = visibleFilteredRows.filter((r) => selectedSet.has(r.key));
  const selectedTargetedRows = selectedRows.filter((r) => r.target !== null);

  const openAuditConfirm = (cfg: AuditModalState) => {
    setAuditReason("");
    setAuditPhrase("");
    setAuditError("");
    setAuditModal(cfg);
  };

  const executeAuditConfirm = async () => {
    if (!auditModal || busy) return;
    const check = validateFinanceTargetDeletionReason(auditReason);
    if (check.status !== "accepted") {
      setAuditError("请填写 1—200 字的删除原因。");
      return;
    }
    if (auditModal.requirePhrase && auditPhrase.trim() !== auditModal.requirePhrase) {
      setAuditError(`请原样输入确认词「${auditModal.requirePhrase}」。`);
      return;
    }
    setAuditError("");
    const res = await auditModal.onConfirm(check.reason);
    if (res.ok) setAuditModal(null);
    else setAuditError(res.error || "删除失败，请重试。");
  };

  const handleDeleteShopRow = (row: AnnualShop, mode: "target_only" | "remove_row") => {
    setOpenDropdown(null);
    if (!canManageTargets || busy) return;
    if (mode === "target_only") {
      if (!row.target) return;
      onDelete(row);
      return;
    }
    // remove_row: 有目标先删目标，且若有财报事实则同时加入视图隐藏清单（绝不改底层财报）
    const hasFacts = row.availableMonths.length > 0;
    if (row.target && onBatchDeleteTargets) {
      openAuditConfirm({
        title: `移除店铺条目：${row.shopName}`,
        scopeText: `${row.platform} · ${row.shopName}（删除 ${year} 年度目标${hasFacts ? "并从进度视图隐藏" : ""}）`,
        warningText: hasFacts
          ? "该店铺存在已导入月度财报：确认后将删除年度目标并移出当前目标进度视图，底层财报事实保持只读不受篡改（可随时恢复显示）。"
          : "该店铺暂无财报记录，删除年度目标后将直接从列表移除。",
        async onConfirm(reason) {
          const res = await onBatchDeleteTargets({
            scope: "ids",
            targets: [{ id: row.target!.id, expectedVersion: row.target!.version }],
            reason,
            label: `移除店铺 ${row.shopName}`,
          });
          if (res.ok && hasFacts) addHiddenKeysForYear([row.key]);
          return res;
        },
      });
    } else if (!row.target) {
      addHiddenKeysForYear([row.key]);
    }
  };

  const handleClearGroupTargets = (groupName: string, visibleRows: AnnualShop[]) => {
    if (!canManageTargets || busy || !onBatchDeleteTargets) return;
    const targetedRows = visibleRows.filter((r) => r.target !== null);
    const targets = targetedRows.map((r) => ({ id: r.target!.id, expectedVersion: r.target!.version }));
    if (targets.length === 0) return;
    const previewNames = targetedRows.slice(0, 4).map((r) => r.shopName).join("、");
    const suffix = targetedRows.length > 4 ? ` 等共 ${targetedRows.length} 家` : "";
    openAuditConfirm({
      title: `批量清空分组目标：${groupName}`,
      scopeText: `当前筛选可见的 ${targets.length} 家设标店铺（${previewNames}${suffix}）的 ${year} 年度目标`,
      warningText: "仅删除当前列表可见的这批年度目标并逐条写入删除审计表；底层历史财报与未显示行不受影响。",
      async onConfirm(reason) {
        const res = await onBatchDeleteTargets({
          scope: "ids",
          targets,
          reason,
          label: `清空「${groupName}」${targets.length} 家可见目标`,
        });
        if (res.ok) setSelectedKeys([]);
        return res;
      },
    });
  };

  const handleBatchDeleteSelected = () => {
    if (!canManageTargets || busy || !onBatchDeleteTargets || selectedTargetedRows.length === 0) return;
    const targets = selectedTargetedRows.map((r) => ({ id: r.target!.id, expectedVersion: r.target!.version }));
    const previewNames = selectedTargetedRows.slice(0, 5).map((r) => r.shopName).join("、");
    const suffix = selectedTargetedRows.length > 5 ? ` 等共 ${selectedTargetedRows.length} 家` : "";
    openAuditConfirm({
      title: `批量删除选中目标（${targets.length} 家）`,
      scopeText: `已勾选的 ${targets.length} 家设标店铺（${previewNames}${suffix}）的 ${year} 年度目标`,
      warningText: "删除后保留店铺历史财报，每条删除均记入审计日志。",
      async onConfirm(reason) {
        const res = await onBatchDeleteTargets({
          scope: "ids",
          targets,
          reason,
          label: `批量删除 ${targets.length} 家店铺目标`,
        });
        if (res.ok) setSelectedKeys([]);
        return res;
      },
    });
  };

  const handleBatchHideSelectedUntargeted = () => {
    const keys = selectedRows.filter((r) => r.target === null).map((r) => r.key);
    if (keys.length === 0) return;
    addHiddenKeysForYear(keys);
    setSelectedKeys((prev) => prev.filter((k) => !keys.includes(k)));
  };

  const handleWipeAllYear = () => {
    setOpenDropdown(null);
    if (!canManageTargets || busy || !onBatchDeleteTargets || !financeRevision) return;
    openAuditConfirm({
      title: `⚠️ 高危操作：清空 ${year} 年全部年度整店目标`,
      scopeText: `${year} 年全系统所有年度整店目标（不含公司整体及品类目标）`,
      warningText: "此操作将基于当前数据版本原子清空该年份全部年度整店目标并逐条写入删除审计表；公司整体目标、品类目标及底层财报不受影响。",
      requirePhrase: `清空${year}全部目标`,
      async onConfirm(reason) {
        const res = await onBatchDeleteTargets({
          scope: "all_period",
          periodType: "year",
          periodKey: year,
          confirmPhrase: `清空${year}全部目标`,
          expectedRevision: financeRevision,
          reason,
          label: `清空 ${year} 年全部年度整店目标`,
        });
        if (res.ok) setSelectedKeys([]);
        return res;
      },
    });
  };

  const targetedCount = activeItems.filter((r) => r.target !== null).length;
  const untargetedCount = activeItems.length - targetedCount;
  const leadCount = activeItems.filter((r) => classifyRow(r) === "lead").length;
  const behindCount = activeItems.filter((r) => classifyRow(r) === "behind").length;
  const breachCount = activeItems.filter(
    (r) =>
      (r.grossMarginGapBps !== null && r.grossMarginGapBps < 0) ||
      (r.promotionFeeGapBps !== null && r.promotionFeeGapBps > 0),
  ).length;
  const missingCount = activeItems.filter(
    (r) => r.missingMonths.length > 0 || r.missingGrossMarginMonths.length > 0,
  ).length;

  const activeWeightGroups = groupedData.filter((g) => g.agg.salesTargetSum > 0);
  const companyTarget = data?.companyTarget ?? null;
  const useCompany = Boolean(companyTarget && !isPartialPage);
  const displayCompany = useCompany ? companyTarget : null;
  const scopePrefix = isPartialPage ? `本页（第 ${page} 页）` : "志高项目组";

  // 顶部「志高项目组目标」行与五维 KPI 计分板：单页完整且已设项目组独立目标（displayCompany）时，对应指标对齐 BI 全盘口径（基于 data.items 全部店铺实绩）；未设独立目标时沿用分店设标汇总口径。
  const projectSummary = useMemo(() => {
    if (!summaryStats || !data) return null;
    const hasCompanySales = Boolean(displayCompany && displayCompany.salesTargetCents > 0);
    const hasCompanyProfit = Boolean(displayCompany && displayCompany.profitTargetCents > 0);
    const hasCompanyProfitRate = hasCompanySales && hasCompanyProfit;
    const hasCompanyGm = Boolean(displayCompany && displayCompany.grossMarginBps > 0);
    const hasCompanyPromo = Boolean(displayCompany && displayCompany.promotionFeeRatioBps > 0);

    // 全盘实绩（含未设单店目标及视图隐藏店铺），对齐 backend/bi/cockpit.py 全盘口径。
    // 当年份尚无任何单店目标（与 computeAggregate 回退条件完全一致）时，同样基于全盘实绩展示年度销售与利润汇总。
    const fallbackToFullActuals =
      !isPartialPage &&
      !displayCompany &&
      summaryStats.salesShopCount === 0 &&
      summaryStats.profitShopCount === 0 &&
      summaryStats.gmTotalCount === 0 &&
      summaryStats.promoTotalCount === 0;
    let allSalesActualSum = 0;
    let allSalesActualCount = 0;
    let allProfitActualSum = 0;
    let allProfitActualCount = 0;
    let allPrSalesSum = 0;
    let allPrProfitSum = 0;
    let allPrCount = 0;
    let allGmProfitSum = 0;
    let allGmSalesSum = 0;
    let allGmCount = 0;
    let allPromoExpenseSum = 0;
    let allPromoSalesSum = 0;
    let allPromoCount = 0;

    if (displayCompany || fallbackToFullActuals) {
      for (const row of data.items) {
        if (row.netSalesCents !== null) {
          allSalesActualSum += row.netSalesCents;
          allSalesActualCount += 1;
        }
        if (row.profitCents !== null) {
          allProfitActualSum += row.profitCents;
          allProfitActualCount += 1;
        }
        if (row.netSalesCents !== null && row.profitCents !== null) {
          allPrSalesSum += row.netSalesCents;
          allPrProfitSum += row.profitCents;
          allPrCount += 1;
        }
        if (
          row.grossProfitCents !== null &&
          row.grossProfitCents !== undefined &&
          row.grossMarginSalesCents !== null &&
          row.grossMarginSalesCents !== undefined
        ) {
          allGmProfitSum += row.grossProfitCents;
          allGmSalesSum += row.grossMarginSalesCents;
          allGmCount += 1;
        }
        if (
          row.promotionExpenseCents !== null &&
          row.promotionExpenseCents !== undefined &&
          row.promotionSalesCents !== null &&
          row.promotionSalesCents !== undefined
        ) {
          allPromoExpenseSum += row.promotionExpenseCents;
          allPromoSalesSum += row.promotionSalesCents;
          allPromoCount += 1;
        }
      }
    }

    const totalShopUniverse = data.items.length;
    const useFullSales = hasCompanySales || fallbackToFullActuals;
    const useFullProfit = hasCompanyProfit || fallbackToFullActuals;
    const useFullProfitRate = hasCompanyProfitRate || fallbackToFullActuals;
    const useFullGm = hasCompanyGm || fallbackToFullActuals;
    const useFullPromo = hasCompanyPromo || fallbackToFullActuals;

    const salesTargetSum = hasCompanySales ? displayCompany!.salesTargetCents : summaryStats.salesTargetSum;
    const salesActualSum = useFullSales ? allSalesActualSum : summaryStats.salesActualSum;
    const salesActualCount = useFullSales ? allSalesActualCount : summaryStats.salesActualCount;
    const salesShopCount = useFullSales ? totalShopUniverse : summaryStats.salesShopCount;
    const salesMissingCount = useFullSales ? Math.max(0, totalShopUniverse - allSalesActualCount) : summaryStats.salesMissingCount;
    const salesCompletion = hasCompanySales
      ? allSalesActualCount > 0 && salesMissingCount === 0
        ? allSalesActualSum / displayCompany!.salesTargetCents
        : null
      : summaryStats.salesCompletion;

    const profitTargetSum = hasCompanyProfit ? displayCompany!.profitTargetCents : summaryStats.profitTargetSum;
    const profitActualSum = useFullProfit ? allProfitActualSum : summaryStats.profitActualSum;
    const profitActualCount = useFullProfit ? allProfitActualCount : summaryStats.profitActualCount;
    const profitShopCount = useFullProfit ? totalShopUniverse : summaryStats.profitShopCount;
    const profitMissingCount = useFullProfit ? Math.max(0, totalShopUniverse - allProfitActualCount) : summaryStats.profitMissingCount;
    const profitCompletion = hasCompanyProfit
      ? allProfitActualCount > 0 && profitMissingCount === 0
        ? allProfitActualSum / displayCompany!.profitTargetCents
        : null
      : summaryStats.profitCompletion;

    const comparableTargetProfitRateBps = hasCompanyProfitRate
      ? Math.round((displayCompany!.profitTargetCents / displayCompany!.salesTargetCents) * 10_000)
      : summaryStats.comparableTargetProfitRateBps;
    const actualProfitRateBps = useFullProfitRate
      ? allPrCount > 0 && allPrSalesSum > 0
        ? Math.round((allPrProfitSum / allPrSalesSum) * 10_000)
        : null
      : summaryStats.actualProfitRateBps;
    const prNonPositiveSales = useFullProfitRate ? allPrCount > 0 && allPrSalesSum <= 0 : summaryStats.prNonPositiveSales;
    const prMatchedCount = useFullProfitRate ? allPrCount : summaryStats.prMatchedCount;
    const prTotalTargetCount = useFullProfitRate ? totalShopUniverse : summaryStats.prTotalTargetCount;
    const profitRateGapBps =
      actualProfitRateBps !== null && comparableTargetProfitRateBps !== null
        ? actualProfitRateBps - comparableTargetProfitRateBps
        : null;

    const comparableTargetGmBps = hasCompanyGm ? displayCompany!.grossMarginBps : summaryStats.comparableTargetGmBps;
    const actualGmBps = useFullGm
      ? allGmCount > 0 && allGmSalesSum > 0
        ? Math.round((allGmProfitSum / allGmSalesSum) * 10_000)
        : null
      : summaryStats.actualGmBps;
    const gmNonPositiveSales = useFullGm ? allGmCount > 0 && allGmSalesSum <= 0 : summaryStats.gmNonPositiveSales;
    const gmActualCount = useFullGm ? allGmCount : summaryStats.gmActualCount;
    const gmTotalCount = useFullGm ? totalShopUniverse : summaryStats.gmTotalCount;
    const gmGapBps =
      actualGmBps !== null && comparableTargetGmBps !== null ? actualGmBps - comparableTargetGmBps : null;

    const comparableTargetPromoBps = hasCompanyPromo
      ? displayCompany!.promotionFeeRatioBps
      : summaryStats.comparableTargetPromoBps;
    const actualPromoBps = useFullPromo
      ? allPromoCount > 0 && allPromoSalesSum > 0
        ? Math.round((allPromoExpenseSum / allPromoSalesSum) * 10_000)
        : null
      : summaryStats.actualPromoBps;
    const promoNonPositiveSales = useFullPromo ? allPromoCount > 0 && allPromoSalesSum <= 0 : summaryStats.promoNonPositiveSales;
    const promoActualCount = useFullPromo ? allPromoCount : summaryStats.promoActualCount;
    const promoTotalCount = useFullPromo ? totalShopUniverse : summaryStats.promoTotalCount;
    const promoGapBps =
      actualPromoBps !== null && comparableTargetPromoBps !== null ? actualPromoBps - comparableTargetPromoBps : null;

    return {
      ...summaryStats,
      salesTargetSum,
      salesActualSum,
      salesActualCount,
      salesShopCount,
      salesMissingCount,
      salesCompletion,
      profitTargetSum,
      profitActualSum,
      profitActualCount,
      profitShopCount,
      profitMissingCount,
      profitCompletion,
      comparableTargetProfitRateBps,
      actualProfitRateBps,
      prNonPositiveSales,
      prMatchedCount,
      prTotalTargetCount,
      profitRateGapBps,
      comparableTargetGmBps,
      actualGmBps,
      gmNonPositiveSales,
      gmActualCount,
      gmTotalCount,
      gmGapBps,
      comparableTargetPromoBps,
      actualPromoBps,
      promoNonPositiveSales,
      promoActualCount,
      promoTotalCount,
      promoGapBps,
    };
  }, [summaryStats, displayCompany, data, isPartialPage]);

  const colCount =
    (canManageTargets ? 2 : 0) +
    1 +
    ALL_COLUMN_DEFS.filter((c) => visibleColumnSet.has(c.key)).length;

  const hasProjectRow = Boolean(
    reportSections.projectRow && projectSummary && (activeItems.length > 0 || displayCompany !== null),
  );
  const canExportReport = Boolean(data && (visibleFilteredRows.length > 0 || hasProjectRow));
  const activeGroupName =
    groupFilter === "all" ? null : (groupedData.find((g) => g.id === groupFilter)?.name ?? "已筛选分组");

  const handleExportSelectedAnnualReport = () => {
    if (!data || !canExportReport) return;
    const rowsToExport: AnnualReportRowExport[] = [];
    if (hasProjectRow && projectSummary) {
      rowsToExport.push({
        level: "项目组汇总",
        platform: isPartialPage ? `志高项目组（第 ${page} 页）` : "志高项目组",
        shopName: `志高项目组目标（${targetedCount}店铺）`,
        manager: displayCompany?.manager ?? "",
        salesTargetCents: projectSummary.salesTargetSum > 0 ? projectSummary.salesTargetSum : null,
        netSalesCents: projectSummary.salesActualCount > 0 ? projectSummary.salesActualSum : null,
        salesProgress: projectSummary.salesCompletion,
        profitTargetCents: projectSummary.profitTargetSum > 0 ? projectSummary.profitTargetSum : null,
        profitCents: projectSummary.profitActualCount > 0 ? projectSummary.profitActualSum : null,
        profitProgress: projectSummary.profitCompletion,
        targetProfitRateBps: projectSummary.comparableTargetProfitRateBps,
        actualProfitRateBps: projectSummary.actualProfitRateBps,
        profitRateGapBps: projectSummary.profitRateGapBps,
        targetGmBps: projectSummary.comparableTargetGmBps,
        actualGmBps: projectSummary.actualGmBps,
        gmGapBps: projectSummary.gmGapBps,
        targetPromoBps: projectSummary.comparableTargetPromoBps,
        actualPromoBps: projectSummary.actualPromoBps,
        promoGapBps: projectSummary.promoGapBps,
        coverageText: data.cutoffMonth ? `截至 ${data.cutoffMonth}` : "暂无财报",
        smallMarginBps: displayCompany && displayCompany.smallMarginBps > 0 ? displayCompany.smallMarginBps : null,
        inventoryCleanupTargetCents:
          displayCompany && displayCompany.inventoryCleanupTargetCents > 0
            ? displayCompany.inventoryCleanupTargetCents
            : null,
        stagnantInventoryTargetCents:
          displayCompany && displayCompany.stagnantInventoryTargetCents > 0
            ? displayCompany.stagnantInventoryTargetCents
            : null,
      });
    }

    const pushShopRow = (row: AnnualShop) => {
      const rowProfitRateBps =
        row.netSalesCents !== null && row.netSalesCents > 0 && row.profitCents !== null
          ? Math.round((row.profitCents / row.netSalesCents) * 10_000)
          : null;
      const rowTargetProfitRateBps =
        (row.target?.salesTargetCents ?? 0) > 0
          ? Math.round(((row.target?.profitTargetCents ?? 0) / row.target!.salesTargetCents) * 10_000)
          : null;
      const rowProfitRateGapBps =
        rowProfitRateBps !== null && rowTargetProfitRateBps !== null && rowTargetProfitRateBps > 0
          ? rowProfitRateBps - rowTargetProfitRateBps
          : null;
      const coverageLabel = row.availableMonths.length ? `已计 ${row.availableMonths.length} 个月` : "暂无财报";
      const missingLabel =
        row.missingMonths.length > 0 ? `缺 ${row.missingMonths.map((m) => Number(m.slice(5))).join("、")} 月` : "";
      rowsToExport.push({
        level: "店铺明细",
        platform: row.platform,
        shopName: row.shopName,
        manager: row.manager,
        salesTargetCents: row.target && row.target.salesTargetCents > 0 ? row.target.salesTargetCents : null,
        netSalesCents: row.netSalesCents,
        salesProgress: row.salesProgress,
        profitTargetCents: row.target && row.target.profitTargetCents > 0 ? row.target.profitTargetCents : null,
        profitCents: row.profitCents,
        profitProgress: row.profitProgress,
        targetProfitRateBps: rowTargetProfitRateBps,
        actualProfitRateBps: rowProfitRateBps,
        profitRateGapBps: rowProfitRateGapBps,
        targetGmBps: row.target && row.target.grossMarginBps > 0 ? row.target.grossMarginBps : null,
        actualGmBps: row.grossMarginBps,
        gmGapBps: row.grossMarginGapBps,
        targetPromoBps: row.target && row.target.promotionFeeRatioBps > 0 ? row.target.promotionFeeRatioBps : null,
        actualPromoBps: row.promotionFeeRatioBps,
        promoGapBps: row.promotionFeeGapBps,
        coverageText: [coverageLabel, missingLabel].filter(Boolean).join(" · "),
        smallMarginBps: row.target && row.target.smallMarginBps > 0 ? row.target.smallMarginBps : null,
        inventoryCleanupTargetCents:
          row.target && row.target.inventoryCleanupTargetCents > 0 ? row.target.inventoryCleanupTargetCents : null,
        stagnantInventoryTargetCents:
          row.target && row.target.stagnantInventoryTargetCents > 0 ? row.target.stagnantInventoryTargetCents : null,
      });
    };

    if (reportSections.groupSubtotals) {
      for (const g of groupedData) {
        if (groupFilter !== "all" && g.id !== groupFilter) continue;
        const children = sortRows(g.rows.filter(filterRow));
        if (children.length === 0 && (kw || statusFilter !== "all" || !showUntargeted)) continue;
        const gTargetCount = g.rows.filter((r) => r.target !== null).length;
        rowsToExport.push({
          level: "平台组小计",
          platform: g.name,
          shopName: `${g.name}（${gTargetCount}/${g.rows.length} 设标）`,
          manager: "组全口径小计",
          salesTargetCents: g.agg.salesTargetSum > 0 ? g.agg.salesTargetSum : null,
          netSalesCents: g.agg.salesActualCount > 0 ? g.agg.salesActualSum : null,
          salesProgress: g.agg.salesCompletion,
          profitTargetCents: g.agg.profitTargetSum > 0 ? g.agg.profitTargetSum : null,
          profitCents: g.agg.profitActualCount > 0 ? g.agg.profitActualSum : null,
          profitProgress: g.agg.profitCompletion,
          targetProfitRateBps: g.agg.comparableTargetProfitRateBps,
          actualProfitRateBps: g.agg.actualProfitRateBps,
          profitRateGapBps: g.agg.profitRateGapBps,
          targetGmBps: g.agg.comparableTargetGmBps,
          actualGmBps: g.agg.actualGmBps,
          gmGapBps: g.agg.gmGapBps,
          targetPromoBps: g.agg.comparableTargetPromoBps,
          actualPromoBps: g.agg.actualPromoBps,
          promoGapBps: g.agg.promoGapBps,
          coverageText: `${gTargetCount}/${g.rows.length} 设标`,
          smallMarginBps: null,
          inventoryCleanupTargetCents: null,
          stagnantInventoryTargetCents: null,
        });
        for (const child of children) pushShopRow(child);
      }
    } else {
      for (const row of sortRows(visibleFilteredRows)) pushShopRow(row);
    }

    const orderedColumns = ALL_COLUMN_DEFS.map((c) => c.key).filter((k) => visibleColumnSet.has(k));
    const scopeParts = [
      isPartialPage ? `第 ${page} 页（当前页）` : "全量页面",
      activeGroupName ? `平台组：${activeGroupName}` : "全部平台组",
      statusFilter === "all" ? "全部状态" : `状态筛选(${statusFilter})`,
      searchText.trim() ? `搜索词：${searchText.trim()}` : null,
      showUntargeted ? "含未设目标店" : "仅看已设目标店",
      reportSections.groupSubtotals ? "按平台组树状汇总（汇总与小计按全口径统计）" : "店铺平铺明细（汇总行按全口径统计）",
    ].filter(Boolean);
    const bytes = buildSelectedAnnualReportWorkbook({
      year,
      cutoffMonth: data.cutoffMonth,
      columns: orderedColumns,
      rows: rowsToExport,
      scopeNote: scopeParts.join(" · "),
    });
    const arrayBuffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    const blob = new Blob([arrayBuffer], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    const url = URL.createObjectURL(blob);
    try {
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = isPartialPage
        ? `${year}年度目标进度报表_第${page}页.xlsx`
        : `${year}年度目标进度报表.xlsx`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
    } finally {
      URL.revokeObjectURL(url);
    }
  };

  return (
    <section className="panel finance-shop-panel" aria-busy={loading}>
      <div className="finance-panel-heading">
        <div>
          <span className="eyebrow">ANNUAL SHOP TARGETS · FIVE-PILLAR COCKPIT</span>
          <h2>店铺年度目标进度</h2>
          <p>
            {year} 年累计财报对照全年目标；按平台组树状聚合，金额与比率均按已完成月份汇总后计算。{TARGET_BASIS_NOTE}
          </p>
        </div>
        <div className="ar-ctx-right">
          {onYearChange && (
            <div className="ar-year-switcher" role="group" aria-label="切换统计年份">
              <div className="ar-pills">
                {Array.from(new Set(["2025", "2026", "2027", "2028", year])).sort().map((y) => (
                  <button
                    key={y}
                    type="button"
                    className={year === y ? "active" : ""}
                    disabled={busy}
                    onClick={() => onYearChange(y)}
                  >
                    {y}年
                  </button>
                ))}
              </div>
              <select
                aria-label="切换年度报表年份"
                className="ar-year-select"
                value={year}
                disabled={busy}
                onChange={(event) => onYearChange(event.target.value)}
              >
                {Array.from(new Set([...Array.from({ length: 16 }, (_, i) => String(2020 + i)), year]))
                  .sort()
                  .map((y) => (
                    <option key={y} value={y}>{y} 年</option>
                  ))}
              </select>
            </div>
          )}
          <span className="soft-tag">
            {data?.cutoffMonth
              ? `财报截至 ${data.cutoffMonth}${timePace !== null ? `（${isPastYear ? "年度已结束 100.0%" : `时间进度 ${(timePace * 100).toFixed(1)}%`}）` : ""}`
              : "暂无财报截止月份"}
          </span>
          <button type="button" className="row-action" disabled={loading} onClick={() => setRetry((v) => v + 1)}>
            刷新年度进度
          </button>
        </div>
      </div>

      {/* 五维考核计分板 */}
      {data &&
        reportSections.kpiCards &&
        projectSummary &&
        (projectSummary.salesTargetSum > 0 ||
          projectSummary.profitTargetSum > 0 ||
          projectSummary.salesActualCount > 0 ||
          projectSummary.profitActualCount > 0 ||
          projectSummary.gmTotalCount > 0 ||
          projectSummary.promoTotalCount > 0 ||
          (displayCompany !== null && (displayCompany.grossMarginBps > 0 || displayCompany.promotionFeeRatioBps > 0))) && (
        <section className="ar-t1-kpi-grid" aria-label="五维年度考核总览">
          <article className="ar-t1-kpi-card">
            <div className="ar-t1-kpi-top">
              <span>① {scopePrefix}销售进度</span>
              <span
                className={`ar-badge ${
                  projectSummary.salesCompletion === null
                    ? "ar-badge-neutral"
                    : timePace !== null && projectSummary.salesCompletion < timePace
                      ? "ar-badge-warn"
                      : "ar-badge-ok"
                }`}
              >
                {projectSummary.salesCompletion === null
                  ? projectSummary.salesTargetSum <= 0
                    ? "未设目标"
                    : projectSummary.salesActualCount > 0
                      ? "缺店未算"
                      : "暂无财报"
                  : `${(projectSummary.salesCompletion * 100).toFixed(1)}%`}
              </span>
            </div>
            <div className="ar-t1-kpi-main">
              <strong className="ar-t1-kpi-val">
                {projectSummary.salesActualCount > 0 ? formatCurrencyFromCents(projectSummary.salesActualSum) : "暂无财报"}
              </strong>
              <span className="ar-t1-kpi-sub">
                / {projectSummary.salesTargetSum > 0 ? formatCurrencyFromCents(projectSummary.salesTargetSum) : "未设目标"}
              </span>
            </div>
            <MiniBullet value={projectSummary.salesCompletion} target={projectSummary.salesTargetSum} pace={timePace} tone="brand" />
            <div className="ar-t1-kpi-foot">
              <span
                className={
                  projectSummary.salesCompletion !== null && timePace !== null && projectSummary.salesCompletion < timePace
                    ? "ar-pace-warn"
                    : "ar-pace-ok"
                }
              >
                {projectSummary.salesTargetSum <= 0
                  ? "未设目标，仅展示实际"
                  : projectSummary.salesCompletion === null
                    ? "无财报不补零"
                    : timePace !== null
                      ? projectSummary.salesCompletion < timePace
                        ? `落后 ${((timePace - projectSummary.salesCompletion) * 100).toFixed(1)}pp`
                        : `领先 +${((projectSummary.salesCompletion - timePace) * 100).toFixed(1)}pp`
                      : `${projectSummary.salesShopCount} 家设标`}
              </span>
              <span>
                {projectSummary.salesTargetSum <= 0
                  ? `${projectSummary.salesActualCount}/${projectSummary.salesShopCount} 店有财报`
                  : projectSummary.salesMissingCount > 0
                    ? `${projectSummary.salesActualCount}/${projectSummary.salesShopCount} 店有财报（缺 ${projectSummary.salesMissingCount} 店不补零）`
                    : projectSummary.salesActualCount > 0 && remainingMonths > 0 && projectSummary.salesTargetSum > projectSummary.salesActualSum
                      ? `余需 ${formatCurrencyFromCents(Math.round((projectSummary.salesTargetSum - projectSummary.salesActualSum) / remainingMonths))}/月`
                      : `${projectSummary.salesShopCount} 家设标`}
              </span>
            </div>
          </article>

          <article className="ar-t1-kpi-card teal">
            <div className="ar-t1-kpi-top">
              <span>② {scopePrefix}纯利润进度</span>
              <span
                className={`ar-badge ${
                  projectSummary.profitCompletion === null
                    ? "ar-badge-neutral"
                    : projectSummary.profitCompletion < 0
                      ? "ar-badge-danger"
                      : timePace !== null && projectSummary.profitCompletion < timePace
                        ? "ar-badge-warn"
                        : "ar-badge-ok"
                }`}
              >
                {projectSummary.profitCompletion === null
                  ? projectSummary.profitTargetSum <= 0
                    ? "未设目标"
                    : projectSummary.profitActualCount > 0
                      ? "缺店未算"
                      : "暂无财报"
                  : `${(projectSummary.profitCompletion * 100).toFixed(1)}%`}
              </span>
            </div>
            <div className="ar-t1-kpi-main">
              <strong className="ar-t1-kpi-val">
                {projectSummary.profitActualCount > 0 ? formatCurrencyFromCents(projectSummary.profitActualSum) : "暂无财报"}
              </strong>
              <span className="ar-t1-kpi-sub">
                / {projectSummary.profitTargetSum > 0 ? formatCurrencyFromCents(projectSummary.profitTargetSum) : "未设目标"}
              </span>
            </div>
            <MiniBullet value={projectSummary.profitCompletion} target={projectSummary.profitTargetSum} pace={timePace} tone="teal" />
            <div className="ar-t1-kpi-foot">
              <span
                className={
                  projectSummary.profitCompletion !== null && (projectSummary.profitCompletion < 0 || (timePace !== null && projectSummary.profitCompletion < timePace))
                    ? "ar-pace-warn"
                    : "ar-pace-ok"
                }
              >
                {projectSummary.profitTargetSum <= 0
                  ? "未设目标，仅展示实际"
                  : projectSummary.profitCompletion === null
                    ? "无财报不补零"
                    : projectSummary.profitCompletion < 0
                      ? "当前累计亏损"
                      : timePace !== null
                        ? projectSummary.profitCompletion < timePace
                          ? `落后 ${((timePace - projectSummary.profitCompletion) * 100).toFixed(1)}pp`
                          : `领先 +${((projectSummary.profitCompletion - timePace) * 100).toFixed(1)}pp`
                        : `${projectSummary.profitShopCount} 家设标`}
              </span>
              <span>
                {projectSummary.profitTargetSum <= 0
                  ? `${projectSummary.profitActualCount}/${projectSummary.profitShopCount} 店有财报`
                  : projectSummary.profitMissingCount > 0
                    ? `${projectSummary.profitActualCount}/${projectSummary.profitShopCount} 店有财报（缺 ${projectSummary.profitMissingCount} 店不补零）`
                    : projectSummary.profitActualCount > 0 && remainingMonths > 0 && projectSummary.profitTargetSum > projectSummary.profitActualSum
                      ? `余需 ${formatCurrencyFromCents(Math.round((projectSummary.profitTargetSum - projectSummary.profitActualSum) / remainingMonths))}/月`
                      : `${projectSummary.profitShopCount} 家设标`}
              </span>
            </div>
          </article>

          <article className="ar-t1-kpi-card info">
            <div className="ar-t1-kpi-top">
              <span>③ 综合纯利润率</span>
              <span
                className={`ar-badge ${
                  projectSummary.profitRateGapBps === null
                    ? "ar-badge-neutral"
                    : projectSummary.profitRateGapBps >= 0
                      ? "ar-badge-ok"
                      : "ar-badge-warn"
                }`}
              >
                目标 {projectSummary.comparableTargetProfitRateBps !== null ? rate(projectSummary.comparableTargetProfitRateBps) : "未设"}
              </span>
            </div>
            <div className="ar-t1-kpi-main">
              <strong className="ar-t1-kpi-val">
                {projectSummary.prNonPositiveSales ? "净销售非正" : rate(projectSummary.actualProfitRateBps)}
              </strong>
              <span className="ar-t1-kpi-sub">{gapText(projectSummary.profitRateGapBps)}</span>
            </div>
            <MiniBullet
              value={projectSummary.actualProfitRateBps !== null ? Math.min(1, Math.max(0, projectSummary.actualProfitRateBps / 1500)) : null}
              target={projectSummary.comparableTargetProfitRateBps ?? 0}
              pace={projectSummary.comparableTargetProfitRateBps !== null ? Math.min(1, projectSummary.comparableTargetProfitRateBps / 1500) : null}
              pinLabel={projectSummary.comparableTargetProfitRateBps !== null ? `目标利润率 ${rate(projectSummary.comparableTargetProfitRateBps)}` : undefined}
            />
            <div className="ar-t1-kpi-foot">
              <span>同口径纯利润 ÷ 净销售</span>
              <span>
                {projectSummary.prMatchedCount < projectSummary.prTotalTargetCount
                  ? `同集 ${projectSummary.prMatchedCount}/${projectSummary.prTotalTargetCount} 店`
                  : "同集对齐"}
              </span>
            </div>
          </article>

          <article className={`ar-t1-kpi-card ${projectSummary.gmGapBps !== null && projectSummary.gmGapBps < 0 ? "warn" : ""}`}>
            <div className="ar-t1-kpi-top">
              <span>④ 大毛利率考核</span>
              <span
                className={`ar-badge ${
                  projectSummary.gmGapBps === null
                    ? "ar-badge-neutral"
                    : projectSummary.gmGapBps >= 0
                      ? "ar-badge-ok"
                      : "ar-badge-warn"
                }`}
              >
                目标 {projectSummary.comparableTargetGmBps !== null ? `${(projectSummary.comparableTargetGmBps / 100).toFixed(2)}%` : "未设"}
              </span>
            </div>
            <div className="ar-t1-kpi-main">
              <strong className="ar-t1-kpi-val">
                {projectSummary.gmNonPositiveSales ? "净销售非正" : rate(projectSummary.actualGmBps)}
              </strong>
              <span className="ar-t1-kpi-sub">{gapText(projectSummary.gmGapBps)}</span>
            </div>
            <MiniBullet
              value={projectSummary.actualGmBps !== null ? Math.min(1, Math.max(0, (projectSummary.actualGmBps - 2500) / 3500)) : null}
              target={projectSummary.comparableTargetGmBps ?? 0}
              pace={projectSummary.comparableTargetGmBps !== null ? Math.min(1, Math.max(0, (projectSummary.comparableTargetGmBps - 2500) / 3500)) : null}
              pinLabel={projectSummary.comparableTargetGmBps !== null ? `大毛利率目标 ${(projectSummary.comparableTargetGmBps / 100).toFixed(2)}%` : undefined}
            />
            <div className="ar-t1-kpi-foot">
              <span>
                {projectSummary.comparableTargetGmBps === null
                  ? "未设考核目标"
                  : `达标 ${projectSummary.gmPassCount}/${projectSummary.gmTotalCount} 店`}
              </span>
              <span>
                {projectSummary.gmActualCount < projectSummary.gmTotalCount
                  ? `同集 ${projectSummary.gmActualCount}/${projectSummary.gmTotalCount} 店`
                  : "大毛利÷大毛销售"}
              </span>
            </div>
          </article>

          <article className={`ar-t1-kpi-card ${projectSummary.promoGapBps !== null && projectSummary.promoGapBps > 0 ? "danger" : ""}`}>
            <div className="ar-t1-kpi-top">
              <span>⑤ 推广费率控费</span>
              <span
                className={`ar-badge ${
                  projectSummary.promoGapBps === null
                    ? "ar-badge-neutral"
                    : projectSummary.promoGapBps <= 0
                      ? "ar-badge-ok"
                      : "ar-badge-danger"
                }`}
              >
                ≤ {projectSummary.comparableTargetPromoBps !== null ? `${(projectSummary.comparableTargetPromoBps / 100).toFixed(2)}%` : "未设"}
              </span>
            </div>
            <div className="ar-t1-kpi-main">
              <strong className="ar-t1-kpi-val">
                {projectSummary.promoNonPositiveSales ? "净销售非正" : rate(projectSummary.actualPromoBps)}
              </strong>
              <span className="ar-t1-kpi-sub">{gapText(projectSummary.promoGapBps)}</span>
            </div>
            <MiniBullet
              value={projectSummary.actualPromoBps !== null ? Math.min(1, Math.max(0, projectSummary.actualPromoBps / 1200)) : null}
              target={projectSummary.comparableTargetPromoBps ?? 0}
              pace={projectSummary.comparableTargetPromoBps !== null ? Math.min(1, projectSummary.comparableTargetPromoBps / 1200) : null}
              lowerIsBetter
              pinLabel={projectSummary.comparableTargetPromoBps !== null ? `推广费率上限 ${(projectSummary.comparableTargetPromoBps / 100).toFixed(2)}%（越低越优）` : undefined}
            />
            <div className="ar-t1-kpi-foot">
              <span className={projectSummary.promoGapBps !== null && projectSummary.promoGapBps > 0 ? "ar-up" : "ar-pace-ok"}>
                {projectSummary.comparableTargetPromoBps === null
                  ? "未设考核目标"
                  : `控费达标 ${projectSummary.promoPassCount}/${projectSummary.promoTotalCount} 店`}
              </span>
              <span>
                {projectSummary.promoActualCount < projectSummary.promoTotalCount
                  ? `同集 ${projectSummary.promoActualCount}/${projectSummary.promoTotalCount} 店`
                  : "推广费÷同口径销售"}
              </span>
            </div>
          </article>
        </section>
      )}

      {/* 平台组盘子权重堆叠条（点击联动筛选） */}
      {data && reportSections.platformMix && activeWeightGroups.length > 0 && summaryStats && summaryStats.salesTargetSum > 0 && (
        <div className="ar-t1-mix-box">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, marginBottom: 7 }}>
            <strong style={{ fontSize: 13 }}>平台组盘子分布（点击任意组联动筛选下方矩阵）</strong>
            {groupFilter !== "all" ? (
              <button type="button" className="row-action" onClick={() => setGroupFilter("all")}>
                清除平台组筛选 ✕
              </button>
            ) : (
              <span className="ar-badge ar-badge-brand">
                分店设标合计 {formatCurrencyFromCents(summaryStats.salesTargetSum)}
              </span>
            )}
          </div>
          <div className="ar-stack-track" role="group" aria-label="平台组权重分布条">
            {activeWeightGroups.map((g) => {
              const pct = (g.agg.salesTargetSum / summaryStats.salesTargetSum) * 100;
              const dimmed = groupFilter !== "all" && groupFilter !== g.id;
              return (
                <button
                  type="button"
                  key={g.id}
                  className="ar-stack-seg"
                  style={{
                    width: `${Math.max(1, pct).toFixed(2)}%`,
                    background: g.color,
                    border: 0,
                    cursor: "pointer",
                    opacity: dimmed ? 0.35 : 1,
                  }}
                  title={`${g.name}：目标 ${formatCurrencyFromCents(g.agg.salesTargetSum)}（占 ${pct.toFixed(1)}%）`}
                  onClick={() => setGroupFilter((cur) => (cur === g.id ? "all" : g.id))}
                >
                  {pct >= 12 ? `${g.name} ${pct.toFixed(1)}%` : null}
                </button>
              );
            })}
          </div>
          <div className="ar-t1-mix-legend">
            {activeWeightGroups.map((g) => {
              const active = groupFilter === g.id;
              return (
                <button
                  type="button"
                  key={g.id}
                  className={`ar-t1-mix-card${active ? " active" : ""}`}
                  onClick={() => setGroupFilter((cur) => (cur === g.id ? "all" : g.id))}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 7, minWidth: 0 }}>
                    <span className="ar-stack-swatch" style={{ background: g.color }} />
                    <div style={{ minWidth: 0 }}>
                      <strong style={{ display: "block", fontSize: 12.5 }}>{g.name}</strong>
                      <small className="ar-muted">
                        销 {g.agg.salesCompletion === null ? "暂无" : `${(g.agg.salesCompletion * 100).toFixed(1)}%`} · 利{" "}
                        {g.agg.profitCompletion === null ? "暂无" : `${(g.agg.profitCompletion * 100).toFixed(1)}%`}
                      </small>
                    </div>
                  </div>
                  <span className="ar-badge ar-badge-neutral">{g.rows.length} 店</span>
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* 筛选与全维度管理工具栏 */}
      {data && (
        <div className="ar-t1-toolbar" aria-label="目标筛选与增删管理工具栏">
          <div className="ar-t1-toolbar-group">
            {onYearChange && (
              <select
                aria-label="工具栏切换年份"
                className="ar-year-select"
                value={year}
                disabled={busy}
                onChange={(event) => onYearChange(event.target.value)}
              >
                {Array.from(new Set([...Array.from({ length: 16 }, (_, i) => String(2020 + i)), year]))
                  .sort()
                  .map((y) => (
                    <option key={y} value={y}>{y} 年</option>
                  ))}
              </select>
            )}
            <div className="ar-pills" role="group" aria-label="状态快筛">
              <button type="button" className={statusFilter === "all" ? "active" : ""} onClick={() => setStatusFilter("all")}>
                全部 ({activeItems.length})
              </button>
              <button type="button" className={statusFilter === "lead" ? "active" : ""} onClick={() => setStatusFilter("lead")}>
                领跑/达标 ({leadCount})
              </button>
              <button type="button" className={statusFilter === "behind" ? "active" : ""} onClick={() => setStatusFilter("behind")}>
                滞后/预警 ({behindCount})
              </button>
              <button type="button" className={statusFilter === "rate_breach" ? "active" : ""} onClick={() => setStatusFilter("rate_breach")}>
                毛利/推广破线 ({breachCount})
              </button>
              <button type="button" className={statusFilter === "missing" ? "active" : ""} onClick={() => setStatusFilter("missing")}>
                缺月/缺口径 ({missingCount})
              </button>
            </div>
            <input
              type="search"
              className="ar-t1-search"
              value={searchText}
              onChange={(event) => setSearchText(event.target.value)}
              placeholder="搜索店铺 / 平台 / 负责人…"
              aria-label="搜索店铺、平台或负责人"
            />
            <label className="ar-t1-toggle">
              <input
                type="checkbox"
                checked={showUntargeted}
                onChange={(event) => setShowUntargeted(event.target.checked)}
              />
              显示未设目标店 ({untargetedCount})
            </label>
            {activeGroupName && (
              <button
                type="button"
                className="row-action"
                onClick={() => setGroupFilter("all")}
                title="清除当前平台组筛选"
              >
                平台组：{activeGroupName} ✕
              </button>
            )}
            {hiddenActiveCount > 0 && (
              <button
                type="button"
                className="row-action"
                onClick={clearHiddenKeysForYear}
                title="恢复已移出视图的无目标财报店铺"
              >
                恢复已隐藏店 ({hiddenActiveCount})
              </button>
            )}
          </div>

          <div className="ar-t1-toolbar-group">
            <button type="button" className="row-action" onClick={() => setManageModalOpen(true)}>
              报表内容选择 ({visibleColumns.length}/{ALL_COLUMN_DEFS.length})
            </button>
            <button
              type="button"
              className="row-action"
              disabled={!canExportReport}
              onClick={handleExportSelectedAnnualReport}
              title="按当前勾选的板块、层级与指标列导出年度进度 Excel 报表"
            >
              {isPartialPage ? "导出本页报表" : "导出所选报表"}
            </button>
            <button type="button" className="row-action" onClick={() => setManagersModalOpen(true)}>
              负责人管理 ({managerSummaries.length})
            </button>
            {reportSections.groupSubtotals && (
              <>
                <button type="button" className="row-action" onClick={() => setCollapsedGroups({})}>
                  全部展开
                </button>
                <button
                  type="button"
                  className="row-action"
                  onClick={() => {
                    const next: Record<string, boolean> = {};
                    for (const g of groupedData) next[g.id] = true;
                    setCollapsedGroups(next);
                  }}
                >
                  仅看分组
                </button>
              </>
            )}
            {canManageTargets && (
              <div className="ar-t1-dd">
                <button
                  type="button"
                  className="row-action"
                  style={{ color: "var(--color-danger)", borderColor: "var(--color-danger-border)" }}
                  disabled={busy}
                  aria-haspopup="menu"
                  aria-expanded={openDropdown === "global_del"}
                  onClick={(event) => {
                    event.stopPropagation();
                    setOpenDropdown((cur) => (cur === "global_del" ? null : "global_del"));
                  }}
                >
                  批量 / 全量删除 ▾
                </button>
                {openDropdown === "global_del" && (
                  <div className="ar-t1-dd-menu" role="menu">
                    <button
                      type="button"
                      className="ar-t1-dd-item"
                      disabled={deletablePlatforms.length === 0 || !financeRevision}
                      onClick={() => {
                        setOpenDropdown(null);
                        setPlatformDeleteChoice(deletablePlatforms[0] ?? "");
                        setPlatformDeleteModalOpen(true);
                      }}
                    >
                      <strong>按平台批量清空目标</strong>
                      <small>删除指定平台下 {year} 年全部整店目标</small>
                    </button>
                    <button
                      type="button"
                      className="ar-t1-dd-item"
                      onClick={() => {
                        setOpenDropdown(null);
                        setManagersModalOpen(true);
                      }}
                    >
                      <strong>按负责人清除 / 离职转交</strong>
                      <small>一键解除或批量转交负责人名下店铺</small>
                    </button>
                    <button
                      type="button"
                      className="ar-t1-dd-item danger"
                      disabled={!financeRevision}
                      onClick={handleWipeAllYear}
                    >
                      <strong>清空 {year} 年全部整店目标</strong>
                      <small>高危操作：不含公司整体与品类目标，需确认词与原因</small>
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 多选批量操作浮动条 */}
      {canManageTargets && selectedRows.length > 0 && (
        <div className="ar-t1-batch-bar" role="region" aria-label="批量操作栏">
          <div className="ar-t1-toolbar-group">
            <strong>
              已勾选 {selectedRows.length} 家店铺（其中 {selectedTargetedRows.length} 家有目标）
            </strong>
            <button type="button" onClick={() => setSelectedKeys([])}>
              取消勾选
            </button>
          </div>
          <div className="ar-t1-toolbar-group">
            {selectedTargetedRows.length > 0 && (
              <>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    setBatchMgrInput("");
                    setBatchMgrError("");
                    setBatchMgrModalOpen(true);
                  }}
                >
                  批量设置 / 清除负责人
                </button>
                <button type="button" className="danger" disabled={busy} onClick={handleBatchDeleteSelected}>
                  批量删除选中目标 ({selectedTargetedRows.length})
                </button>
              </>
            )}
            {selectedRows.length > selectedTargetedRows.length && (
              <button type="button" onClick={handleBatchHideSelectedUntargeted}>
                隐藏选中无目标店 ({selectedRows.length - selectedTargetedRows.length})
              </button>
            )}
          </div>
        </div>
      )}

      {data && data.missingMonths.length > 0 && (
        <p className="inline-feedback warning">
          缺少财报月份：{data.missingMonths.join("、")}。当前金额仅累计已导入月份。
        </p>
      )}
      {error && (
        <div className="inline-feedback error" role="alert">
          {error}
          <button type="button" className="row-action" onClick={() => setRetry((v) => v + 1)}>
            重试
          </button>
        </div>
      )}
      {loading && (
        <div className="table-state" role="status">
          {data ? "正在刷新年度进度，当前结果仍保留…" : "正在读取年累计进度…"}
        </div>
      )}

      {/* 树状进度主表 */}
      {data && (
        <>
          <div className="data-table-wrap">
            <table
              className="data-table finance-shop-table annual-target-progress-table"
              data-column-filter-scope="none"
            >
              <thead>
                <tr>
                  {canManageTargets && (
                    <th className="ar-t1-col-check" data-column-filter-disabled="true">
                      <input
                        type="checkbox"
                        checked={allVisibleSelected}
                        aria-label="全选当前列表店铺"
                        onChange={(event) => {
                          if (event.target.checked) setSelectedKeys(visibleFilteredRows.map((r) => r.key));
                          else setSelectedKeys([]);
                        }}
                      />
                    </th>
                  )}
                  <th className="ar-t1-col-shop">平台 / 店铺</th>
                  {visibleColumnSet.has("manager") && <th>负责人</th>}
                  {visibleColumnSet.has("salesProg") && (
                    <th aria-sort={sortCol === "salesProg" ? (sortDir === "asc" ? "ascending" : "descending") : "none"}>
                      <button type="button" className="ar-t1-sort-btn" onClick={() => toggleSort("salesProg")}>
                        销售目标进度{sortArrow("salesProg")}
                      </button>
                    </th>
                  )}
                  {visibleColumnSet.has("profitProg") && (
                    <th aria-sort={sortCol === "profitProg" ? (sortDir === "asc" ? "ascending" : "descending") : "none"}>
                      <button type="button" className="ar-t1-sort-btn" onClick={() => toggleSort("profitProg")}>
                        利润目标进度{sortArrow("profitProg")}
                      </button>
                    </th>
                  )}
                  {visibleColumnSet.has("profitRate") && <th>纯利润率</th>}
                  {visibleColumnSet.has("grossMargin") && (
                    <th aria-sort={sortCol === "gmGap" ? (sortDir === "asc" ? "ascending" : "descending") : "none"}>
                      <button type="button" className="ar-t1-sort-btn" onClick={() => toggleSort("gmGap")}>
                        大毛利率目标{sortArrow("gmGap")}
                      </button>
                    </th>
                  )}
                  {visibleColumnSet.has("promoRate") && (
                    <th aria-sort={sortCol === "promoGap" ? (sortDir === "asc" ? "ascending" : "descending") : "none"}>
                      <button type="button" className="ar-t1-sort-btn" onClick={() => toggleSort("promoGap")}>
                        推广费目标{sortArrow("promoGap")}
                      </button>
                    </th>
                  )}
                  {visibleColumnSet.has("coverage") && <th>数据覆盖（1—12月）</th>}
                  {visibleColumnSet.has("smallMargin") && <th>小毛利率目标</th>}
                  {visibleColumnSet.has("inventoryCleanup") && <th>库存清理目标</th>}
                  {visibleColumnSet.has("stagnantInventory") && <th>呆滞库存目标</th>}
                  {canManageTargets && <th data-column-filter-disabled="true">操作</th>}
                </tr>
              </thead>
              <tbody>
                {/* 志高项目组目标行（支持像店铺一样编辑/删除项目组独立目标，点击名称查看月度趋势） */}
                {hasProjectRow && projectSummary && (
                  <tr className="ar-t1-tree-total">
                    {canManageTargets && <td className="ar-t1-col-check" />}
                    <td className="ar-t1-col-shop">
                      <button
                        type="button"
                        className="ar-shop-drill-btn"
                        title="点击查看志高项目组 1—12 月销售与利润趋势及明细"
                        onClick={() =>
                          setMonthlyDrill({
                            scope: "project",
                            title: "志高项目组",
                            subtitle: `${targetedCount}店铺${activeItems.length > targetedCount ? ` / 共 ${activeItems.length} 家` : ""}`,
                            platform: "",
                            shopName: "",
                          })
                        }
                      >
                        <span>{isPartialPage ? `志高项目组目标（第 ${page} 页）` : "志高项目组目标"}</span>
                        <span className="ar-shop-drill-chevron" aria-hidden="true">›</span>
                      </button>
                      <small style={{ display: "block" }}>
                        {targetedCount}店铺{activeItems.length > targetedCount ? ` / 共 ${activeItems.length} 家` : ""}
                        {displayCompany ? " · 独立目标" : ""}
                      </small>
                    </td>
                    {visibleColumnSet.has("manager") && (
                      <td>
                        {displayCompany?.manager ? (
                          <span className="ar-t1-mgr-chip">{displayCompany.manager}</span>
                        ) : (
                          "—"
                        )}
                      </td>
                    )}
                    {visibleColumnSet.has("salesProg") && (
                      <td>
                        <AmountMetric
                          target={projectSummary.salesTargetSum}
                          actual={projectSummary.salesActualCount > 0 ? projectSummary.salesActualSum : null}
                          progress={projectSummary.salesCompletion}
                          pace={timePace}
                          missingNote={projectSummary.salesMissingCount > 0 ? `缺${projectSummary.salesMissingCount}店未补零` : undefined}
                        />
                      </td>
                    )}
                    {visibleColumnSet.has("profitProg") && (
                      <td>
                        <AmountMetric
                          target={projectSummary.profitTargetSum}
                          actual={projectSummary.profitActualCount > 0 ? projectSummary.profitActualSum : null}
                          progress={projectSummary.profitCompletion}
                          pace={timePace}
                          tone="teal"
                          missingNote={projectSummary.profitMissingCount > 0 ? `缺${projectSummary.profitMissingCount}店未补零` : undefined}
                        />
                      </td>
                    )}
                    {visibleColumnSet.has("profitRate") && (
                      <td>
                        <RateMetric
                          target={projectSummary.comparableTargetProfitRateBps ?? 0}
                          actual={projectSummary.actualProfitRateBps}
                          difference={projectSummary.profitRateGapBps}
                          actualEmptyLabel={projectSummary.prNonPositiveSales ? "净销售非正" : "暂无财报"}
                        />
                      </td>
                    )}
                    {visibleColumnSet.has("grossMargin") && (
                      <td>
                        <RateMetric
                          target={projectSummary.comparableTargetGmBps ?? 0}
                          actual={projectSummary.actualGmBps}
                          difference={projectSummary.gmGapBps}
                          actualEmptyLabel={projectSummary.gmNonPositiveSales ? "净销售非正" : "暂无财报"}
                        />
                      </td>
                    )}
                    {visibleColumnSet.has("promoRate") && (
                      <td>
                        <RateMetric
                          target={projectSummary.comparableTargetPromoBps ?? 0}
                          actual={projectSummary.actualPromoBps}
                          difference={projectSummary.promoGapBps}
                          lowerIsBetter
                          actualEmptyLabel={projectSummary.promoNonPositiveSales ? "净销售非正" : "暂无财报"}
                        />
                      </td>
                    )}
                    {visibleColumnSet.has("coverage") && (
                      <td>
                        <span className="ar-badge ar-badge-brand">
                          {data.cutoffMonth ? `截至 ${data.cutoffMonth}` : "暂无财报"}
                        </span>
                      </td>
                    )}
                    {visibleColumnSet.has("smallMargin") && (
                      <td className="ar-num">
                        {(displayCompany?.smallMarginBps ?? 0) > 0
                          ? `${(displayCompany!.smallMarginBps / 100).toFixed(2)}%`
                          : "—"}
                      </td>
                    )}
                    {visibleColumnSet.has("inventoryCleanup") && (
                      <td className="ar-num">
                        {(displayCompany?.inventoryCleanupTargetCents ?? 0) > 0
                          ? formatCurrencyFromCents(displayCompany!.inventoryCleanupTargetCents)
                          : "—"}
                      </td>
                    )}
                    {visibleColumnSet.has("stagnantInventory") && (
                      <td className="ar-num">
                        {(displayCompany?.stagnantInventoryTargetCents ?? 0) > 0
                          ? formatCurrencyFromCents(displayCompany!.stagnantInventoryTargetCents)
                          : "—"}
                      </td>
                    )}
                    {canManageTargets && (
                      <td>
                        <div className="finance-target-row-actions">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              onEditCompanyTarget?.(
                                companyTarget,
                                isPartialPage
                                  ? {
                                      salesTargetCents: 0,
                                      profitTargetCents: 0,
                                      grossMarginBps: 0,
                                      promotionFeeRatioBps: 0,
                                    }
                                  : {
                                      salesTargetCents: summaryStats?.salesTargetSum ?? 0,
                                      profitTargetCents: summaryStats?.profitTargetSum ?? 0,
                                      grossMarginBps: summaryStats?.targetGmBps ?? 0,
                                      promotionFeeRatioBps: summaryStats?.targetPromoBps ?? 0,
                                    },
                              )
                            }
                          >
                            编辑
                          </button>
                          {companyTarget && onDeleteCompanyTarget && (
                            <button
                              type="button"
                              className="danger"
                              disabled={busy}
                              onClick={() => onDeleteCompanyTarget(companyTarget)}
                            >
                              删除
                            </button>
                          )}
                        </div>
                      </td>
                    )}
                  </tr>
                )}

                {/* 平台组树状层级 或 店铺平铺榜单 */}
                {(reportSections.groupSubtotals
                  ? groupedData.flatMap((g) => {
                      if (groupFilter !== "all" && g.id !== groupFilter) return [];
                      const filteredChildren = sortRows(g.rows.filter(filterRow));
                      if (filteredChildren.length === 0 && (kw || statusFilter !== "all" || !showUntargeted)) return [];
                      const collapsed = Boolean(collapsedGroups[g.id]);
                      const groupSelected =
                        filteredChildren.length > 0 && filteredChildren.every((r) => selectedSet.has(r.key));
                      const groupTargetCount = g.rows.filter((r) => r.target !== null).length;
                      const visibleGroupTargetCount = filteredChildren.filter((r) => r.target !== null).length;
                      return [{ kind: "group" as const, g, filteredChildren, collapsed, groupSelected, groupTargetCount, visibleGroupTargetCount }];
                    })
                  : [{ kind: "flat" as const, rows: sortRows(visibleFilteredRows) }]
                ).flatMap((section) => {
                  const renderShopRow = (row: AnnualShop, indented: boolean) => {
                    const coverageLabel = row.availableMonths.length ? `已计 ${row.availableMonths.length} 个月` : "暂无财报";
                    const missingLabel =
                      row.missingMonths.length > 0
                        ? `缺 ${row.missingMonths.map((m) => Number(m.slice(5))).join("、")} 月`
                        : "";
                    const filterVal = [
                      coverageLabel,
                      missingLabel,
                      row.missingGrossMarginMonths.length > 0 ? "大毛利率口径不全" : "",
                    ]
                      .filter(Boolean)
                      .join(" · ");
                    const rowProfitRateBps =
                      row.netSalesCents !== null && row.netSalesCents > 0 && row.profitCents !== null
                        ? Math.round((row.profitCents / row.netSalesCents) * 10_000)
                        : null;
                    const rowTargetProfitRateBps =
                      (row.target?.salesTargetCents ?? 0) > 0
                        ? Math.round(((row.target?.profitTargetCents ?? 0) / row.target!.salesTargetCents) * 10_000)
                        : 0;
                    const rowProfitRateGapBps =
                      rowProfitRateBps !== null && rowTargetProfitRateBps > 0
                        ? rowProfitRateBps - rowTargetProfitRateBps
                        : null;
                    const ddKey = `row_${row.key}`;

                    return (
                      <tr
                        key={row.key}
                        className={selectedSet.has(row.key) ? "ar-t1-tree-selected" : undefined}
                      >
                        {canManageTargets && (
                          <td className="ar-t1-col-check">
                            <input
                              type="checkbox"
                              checked={selectedSet.has(row.key)}
                              aria-label={`选择${row.shopName}`}
                              onChange={(event) => {
                                setSelectedKeys((prev) =>
                                  event.target.checked
                                    ? Array.from(new Set([...prev, row.key]))
                                    : prev.filter((k) => k !== row.key),
                                );
                              }}
                            />
                          </td>
                        )}
                        <td className="ar-t1-col-shop" style={indented ? { paddingLeft: 22 } : undefined}>
                          <button
                            type="button"
                            className="ar-shop-drill-btn"
                            title={`点击查看「${row.shopName}」1—12 月销售与利润趋势及明细`}
                            onClick={() =>
                              setMonthlyDrill({
                                scope: "shop",
                                title: row.shopName,
                                subtitle: `${row.platform}${row.manager ? ` · 负责人 ${row.manager}` : ""}`,
                                platform: row.platform,
                                shopName: row.shopName,
                              })
                            }
                          >
                            <span>{row.shopName}</span>
                            <span className="ar-shop-drill-chevron" aria-hidden="true">›</span>
                          </button>
                          <small style={{ display: "block" }}>{row.platform}</small>
                        </td>
                        {visibleColumnSet.has("manager") && (
                          <td>
                            {row.manager ? (
                              <span className="ar-t1-mgr-chip">{row.manager}</span>
                            ) : (
                              "—"
                            )}
                          </td>
                        )}
                        {visibleColumnSet.has("salesProg") && (
                          <td>
                            <AmountMetric
                              target={row.target?.salesTargetCents ?? 0}
                              actual={row.netSalesCents}
                              progress={row.salesProgress}
                              pace={timePace}
                            />
                          </td>
                        )}
                        {visibleColumnSet.has("profitProg") && (
                          <td>
                            <AmountMetric
                              target={row.target?.profitTargetCents ?? 0}
                              actual={row.profitCents}
                              progress={row.profitProgress}
                              pace={timePace}
                              tone="teal"
                            />
                          </td>
                        )}
                        {visibleColumnSet.has("profitRate") && (
                          <td>
                            <RateMetric
                              target={rowTargetProfitRateBps}
                              actual={rowProfitRateBps}
                              difference={rowProfitRateGapBps}
                              actualEmptyLabel={row.netSalesCents !== null && row.netSalesCents <= 0 ? "净销售非正" : "暂无财报"}
                            />
                          </td>
                        )}
                        {visibleColumnSet.has("grossMargin") && (
                          <td>
                            <RateMetric
                              target={row.target?.grossMarginBps ?? 0}
                              actual={row.grossMarginBps}
                              difference={row.grossMarginGapBps}
                            />
                          </td>
                        )}
                        {visibleColumnSet.has("promoRate") && (
                          <td>
                            <RateMetric
                              target={row.target?.promotionFeeRatioBps ?? 0}
                              actual={row.promotionFeeRatioBps}
                              difference={row.promotionFeeGapBps}
                              lowerIsBetter
                            />
                          </td>
                        )}
                        {visibleColumnSet.has("coverage") && (
                          <td data-column-filter-values={filterVal}>
                            <MonthCoverageDots
                              year={year}
                              availableMonths={row.availableMonths}
                              missingMonths={row.missingMonths}
                              yearEnded={isPastYear}
                            />
                            <small style={{ display: "block", marginTop: 3 }}>
                              {coverageLabel}
                              {missingLabel ? ` · ${missingLabel}` : ""}
                            </small>
                            {row.missingGrossMarginMonths.length > 0 && (
                              <small title={row.missingGrossMarginMonths.join("、")} style={{ display: "block" }}>
                                大毛利率口径不全
                              </small>
                            )}
                          </td>
                        )}
                        {visibleColumnSet.has("smallMargin") && (
                          <td className="ar-num">
                            {(row.target?.smallMarginBps ?? 0) > 0
                              ? `${(row.target!.smallMarginBps / 100).toFixed(2)}%`
                              : "—"}
                          </td>
                        )}
                        {visibleColumnSet.has("inventoryCleanup") && (
                          <td className="ar-num">
                            {(row.target?.inventoryCleanupTargetCents ?? 0) > 0
                              ? formatCurrencyFromCents(row.target!.inventoryCleanupTargetCents)
                              : "—"}
                          </td>
                        )}
                        {visibleColumnSet.has("stagnantInventory") && (
                          <td className="ar-num">
                            {(row.target?.stagnantInventoryTargetCents ?? 0) > 0
                              ? formatCurrencyFromCents(row.target!.stagnantInventoryTargetCents)
                              : "—"}
                          </td>
                        )}
                        {canManageTargets && (
                          <td>
                            <div className="finance-target-row-actions">
                              <button type="button" disabled={busy} onClick={() => onEdit(row)}>
                                {row.target ? "编辑" : "填写目标"}
                              </button>
                              {row.target && <button type="button" className="danger" disabled={busy} onClick={() => onDelete(row)}>删除</button>}
                              <div className="ar-t1-dd">
                                <button
                                  type="button"
                                  disabled={busy}
                                  aria-haspopup="menu"
                                  aria-expanded={openDropdown === ddKey}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    setOpenDropdown((cur) => (cur === ddKey ? null : ddKey));
                                  }}
                                >
                                  更多 ▾
                                </button>
                                {openDropdown === ddKey && (
                                  <div className="ar-t1-dd-menu" role="menu">
                                    <button
                                      type="button"
                                      className="ar-t1-dd-item danger"
                                      onClick={() => handleDeleteShopRow(row, "remove_row")}
                                    >
                                      <strong>{row.availableMonths.length > 0 ? "删目标并移出视图" : "删除店铺条目"}</strong>
                                      <small>
                                        {row.availableMonths.length > 0
                                          ? "底层财报只读受保护，可随时恢复显示"
                                          : "无财报记录，删除后立即从列表移除"}
                                      </small>
                                    </button>
                                  </div>
                                )}
                              </div>
                            </div>
                          </td>
                        )}
                      </tr>
                    );
                  };

                  if (section.kind === "flat") {
                    return section.rows.map((row) => renderShopRow(row, false));
                  }

                  const { g, filteredChildren, collapsed, groupSelected, groupTargetCount, visibleGroupTargetCount } = section;
                  return [
                    <tr key={`grp-${g.id}`} className="ar-t1-tree-group">
                      {canManageTargets && (
                        <td className="ar-t1-col-check">
                          <input
                            type="checkbox"
                            checked={groupSelected}
                            aria-label={`全选${g.name}`}
                            onChange={(event) => {
                              const keys = filteredChildren.map((r) => r.key);
                              setSelectedKeys((prev) =>
                                event.target.checked
                                  ? Array.from(new Set([...prev, ...keys]))
                                  : prev.filter((k) => !keys.includes(k)),
                              );
                            }}
                          />
                        </td>
                      )}
                      <td className="ar-t1-col-shop">
                        <div style={{ display: "flex", alignItems: "center" }}>
                          <button
                            type="button"
                            className="ar-t1-tree-toggle"
                            aria-expanded={!collapsed}
                            aria-label={`${collapsed ? "展开" : "折叠"}${g.name}`}
                            onClick={() => setCollapsedGroups((prev) => ({ ...prev, [g.id]: !prev[g.id] }))}
                          >
                            {collapsed ? "+" : "−"}
                          </button>
                          <div>
                            {g.platformList.length === 1 ? (
                              <button
                                type="button"
                                className="ar-shop-drill-btn"
                                title={`点击查看「${g.name}」1—12 月销售与利润趋势及明细`}
                                onClick={() =>
                                  setMonthlyDrill({
                                    scope: "platform",
                                    title: g.name,
                                    subtitle: `${g.rows.length} 家店铺汇总`,
                                    platform: g.platformList[0],
                                    shopName: "",
                                  })
                                }
                              >
                                <span
                                  style={{
                                    display: "inline-block",
                                    width: 8,
                                    height: 8,
                                    borderRadius: "50%",
                                    background: g.color,
                                    flexShrink: 0,
                                  }}
                                />
                                <span>{g.name}</span>
                                <span className="ar-shop-drill-chevron" aria-hidden="true">›</span>
                              </button>
                            ) : (
                              <strong>
                                <span
                                  style={{
                                    display: "inline-block",
                                    width: 8,
                                    height: 8,
                                    borderRadius: "50%",
                                    background: g.color,
                                    marginRight: 6,
                                  }}
                                />
                                {g.name}
                              </strong>
                            )}
                            <small style={{ display: "block" }}>
                              {filteredChildren.length} 店显示 · {groupTargetCount} 店已设目标
                            </small>
                          </div>
                        </div>
                      </td>
                      {visibleColumnSet.has("manager") && <td className="ar-muted">组全口径小计</td>}
                      {visibleColumnSet.has("salesProg") && (
                        <td>
                          <AmountMetric
                            target={g.agg.salesTargetSum}
                            actual={g.agg.salesActualCount > 0 ? g.agg.salesActualSum : null}
                            progress={g.agg.salesCompletion}
                            pace={timePace}
                            missingNote={g.agg.salesMissingCount > 0 ? `缺${g.agg.salesMissingCount}店未补零` : undefined}
                          />
                        </td>
                      )}
                      {visibleColumnSet.has("profitProg") && (
                        <td>
                          <AmountMetric
                            target={g.agg.profitTargetSum}
                            actual={g.agg.profitActualCount > 0 ? g.agg.profitActualSum : null}
                            progress={g.agg.profitCompletion}
                            pace={timePace}
                            tone="teal"
                            missingNote={g.agg.profitMissingCount > 0 ? `缺${g.agg.profitMissingCount}店未补零` : undefined}
                          />
                        </td>
                      )}
                      {visibleColumnSet.has("profitRate") && (
                        <td>
                          <RateMetric
                            target={g.agg.comparableTargetProfitRateBps ?? 0}
                            actual={g.agg.actualProfitRateBps}
                            difference={g.agg.profitRateGapBps}
                            actualEmptyLabel={g.agg.prNonPositiveSales ? "净销售非正" : "暂无财报"}
                          />
                        </td>
                      )}
                      {visibleColumnSet.has("grossMargin") && (
                        <td>
                          <RateMetric
                            target={g.agg.comparableTargetGmBps ?? 0}
                            actual={g.agg.actualGmBps}
                            difference={g.agg.gmGapBps}
                            actualEmptyLabel={g.agg.gmNonPositiveSales ? "净销售非正" : "暂无财报"}
                          />
                        </td>
                      )}
                      {visibleColumnSet.has("promoRate") && (
                        <td>
                          <RateMetric
                            target={g.agg.comparableTargetPromoBps ?? 0}
                            actual={g.agg.actualPromoBps}
                            difference={g.agg.promoGapBps}
                            lowerIsBetter
                            actualEmptyLabel={g.agg.promoNonPositiveSales ? "净销售非正" : "暂无财报"}
                          />
                        </td>
                      )}
                      {visibleColumnSet.has("coverage") && (
                        <td>
                          <span className="ar-badge ar-badge-neutral">{groupTargetCount}/{g.rows.length} 设标</span>
                        </td>
                      )}
                      {visibleColumnSet.has("smallMargin") && <td>—</td>}
                      {visibleColumnSet.has("inventoryCleanup") && <td>—</td>}
                      {visibleColumnSet.has("stagnantInventory") && <td>—</td>}
                      {canManageTargets && (
                        <td>
                          <div className="finance-target-row-actions">
                            {onCreateForPlatform && (
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => onCreateForPlatform(g.platformList[0] ?? g.name)}
                              >
                                +目标
                              </button>
                            )}
                            {visibleGroupTargetCount > 0 && (
                              <button
                                type="button"
                                className="danger"
                                disabled={busy}
                                onClick={() => handleClearGroupTargets(g.name, filteredChildren)}
                              >
                                清组标
                              </button>
                            )}
                          </div>
                        </td>
                      )}
                    </tr>,
                    ...(!collapsed ? filteredChildren.map((row) => renderShopRow(row, true)) : []),
                  ];
                })}

                {visibleFilteredRows.length === 0 && (
                  <tr>
                    <td colSpan={colCount}>
                      <div className="table-state">当前筛选条件下暂无匹配的店铺或年度目标。</div>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          {(page > 1 || data.pagination.truncated) && (
            <div className="customer-service-pagination">
              <button type="button" className="row-action" disabled={page === 1} onClick={() => setPage((v) => v - 1)}>
                上一页
              </button>
              <span>
                第 {page} 页 · 共 {data.pagination.total} 家店铺
              </span>
              <button
                type="button"
                className="row-action"
                disabled={!data.pagination.truncated}
                onClick={() => setPage((v) => v + 1)}
              >
                下一页
              </button>
            </div>
          )}
        </>
      )}

      {/* 弹窗 1：年度报表内容选择与平台分组 */}
      <Dialog
        open={manageModalOpen}
        onClose={() => setManageModalOpen(false)}
        dialogId="finance-targets-cols-groups-dialog"
        ariaLabel="年度报表内容选择与平台分组"
        className="ar-dialog-card"
      >
        <div className="panel" style={{ width: "min(720px, 92vw)", maxHeight: "86vh", overflowY: "auto" }}>
          <div className="finance-panel-heading">
            <div>
              <span className="eyebrow">ANNUAL REPORT CONTENT SELECTOR</span>
              <h2>年度报表内容选择与分组管理</h2>
              <p>可自由勾选 {year} 年度报表展示板块、指标栏位与自定义分组，并按当前所选内容直接导出 Excel 报表。</p>
            </div>
            <div style={{ display: "flex", gap: 8 }}>
              <button
                type="button"
                className="secondary-button"
                disabled={!canExportReport}
                onClick={handleExportSelectedAnnualReport}
              >
                {isPartialPage ? "导出本页报表 (.xlsx)" : "导出所选报表 (.xlsx)"}
              </button>
              <button type="button" className="row-action" onClick={() => setManageModalOpen(false)}>
                关闭
              </button>
            </div>
          </div>

          <h3 style={{ fontSize: 13.5, margin: "8px 0" }}>一、快速报表方案（一键切换）</h3>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 8, marginBottom: 14 }}>
            {REPORT_PRESETS.map((preset) => (
              <button
                key={preset.id}
                type="button"
                className="ar-t1-mix-card"
                style={{ flexDirection: "column", alignItems: "flex-start", gap: 3, padding: "8px 10px" }}
                onClick={() => {
                  setReportSections(preset.sections);
                  setVisibleColumns(preset.columns);
                }}
              >
                <strong style={{ fontSize: 12.5 }}>{preset.label}</strong>
                <small className="ar-muted" style={{ fontSize: 11 }}>{preset.desc}</small>
              </button>
            ))}
          </div>

          <h3 style={{ fontSize: 13.5, margin: "10px 0 8px" }}>二、报表展示板块与层级</h3>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 14 }}>
            {(
              [
                { key: "kpiCards", label: "五维考核计分板" },
                { key: "platformMix", label: "平台组盘子分布" },
                { key: "projectRow", label: "志高项目组目标汇总行" },
                { key: "groupSubtotals", label: "平台组树状小计行" },
              ] as const
            ).map((sec) => {
              const checked = reportSections[sec.key];
              return (
                <label
                  key={sec.key}
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 6,
                    padding: "5px 10px",
                    borderRadius: 8,
                    border: "1px solid var(--color-border-strong)",
                    background: checked ? "var(--color-brand-soft)" : "var(--color-bg-surface)",
                    fontSize: 12.5,
                    cursor: "pointer",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={(event) =>
                      setReportSections((prev) => ({ ...prev, [sec.key]: event.target.checked }))
                    }
                  />
                  <span>{sec.label}</span>
                </label>
              );
            })}
          </div>

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", margin: "10px 0 8px" }}>
            <h3 style={{ fontSize: 13.5, margin: 0 }}>三、报表指标栏位（勾选即增删显示与导出）</h3>
            <div style={{ display: "flex", gap: 6 }}>
              <button
                type="button"
                className="row-action"
                onClick={() => setVisibleColumns(ALL_COLUMN_DEFS.map((c) => c.key))}
              >
                全选
              </button>
              <button
                type="button"
                className="row-action"
                onClick={() => setVisibleColumns(DEFAULT_VISIBLE_COLUMNS)}
              >
                仅核心 7 列
              </button>
            </div>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 14 }}>
            {ALL_COLUMN_DEFS.map((col) => {
              const checked = visibleColumnSet.has(col.key);
              return (
                <label
                  key={col.key}
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 6,
                    padding: "5px 10px",
                    borderRadius: 8,
                    border: "1px solid var(--color-border-strong)",
                    background: checked ? "var(--color-brand-soft)" : "var(--color-bg-surface)",
                    fontSize: 12.5,
                    cursor: "pointer",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={(event) => {
                      setVisibleColumns((prev) => {
                        if (event.target.checked) return Array.from(new Set([...prev, col.key]));
                        const next = prev.filter((k) => k !== col.key);
                        return next.length > 0 ? next : prev;
                      });
                    }}
                  />
                  <span>{col.label}</span>
                  {col.extended && <small className="ar-badge ar-badge-brand">扩展目标</small>}
                </label>
              );
            })}
          </div>

          <h3 style={{ fontSize: 13.5, margin: "10px 0 8px" }}>四、自定义展示分组（新增 / 删除）</h3>
          {customGroups.length > 0 && (
            <div style={{ display: "grid", gap: 6, marginBottom: 10 }}>
              {customGroups.map((cg) => (
                <div
                  key={cg.id}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    padding: "7px 10px",
                    border: "1px solid var(--color-border-default)",
                    borderRadius: 8,
                    background: "var(--color-bg-subtle)",
                  }}
                >
                  <div>
                    <strong>{cg.name}</strong>
                    <small style={{ display: "block" }} className="ar-muted">
                      包含平台：{cg.platforms.join("、") || "暂无"}
                    </small>
                  </div>
                  <button
                    type="button"
                    className="row-action"
                    style={{ color: "var(--color-danger)" }}
                    onClick={() => {
                      setCustomGroups((prev) => prev.filter((item) => item.id !== cg.id));
                      if (groupFilter === cg.id) setGroupFilter("all");
                    }}
                  >
                    删除分组
                  </button>
                </div>
              ))}
            </div>
          )}

          <div
            style={{
              padding: 10,
              border: "1px dashed var(--color-brand-border)",
              borderRadius: 8,
              background: "var(--color-bg-subtle)",
              display: "grid",
              gap: 8,
            }}
          >
            <input
              type="text"
              value={newGroupName}
              onChange={(event) => setNewGroupName(event.target.value)}
              placeholder="输入新分组名称（例如：志高其他组）"
              style={{ height: 34, padding: "0 10px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
            />
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              {allPlatforms.map((platform) => {
                const owner = assignedPlatformOwner.get(platform);
                const checked = newGroupPlatforms.includes(platform);
                return (
                  <label key={platform} className="ar-t1-toggle" style={owner ? { opacity: 0.55, cursor: "not-allowed" } : undefined}>
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={Boolean(owner)}
                      onChange={(event) => {
                        setNewGroupPlatforms((prev) =>
                          event.target.checked ? [...prev, platform] : prev.filter((p) => p !== platform),
                        );
                      }}
                    />
                    {platform}
                    {owner && <small className="ar-muted">（已归「{owner}」）</small>}
                  </label>
                );
              })}
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <button
                type="button"
                className="row-action"
                onClick={() => {
                  setReportSections(DEFAULT_REPORT_SECTIONS);
                  setVisibleColumns(DEFAULT_VISIBLE_COLUMNS);
                  setCustomGroups([]);
                  setGroupFilter("all");
                }}
              >
                恢复默认报表内容与分组
              </button>
              <button
                type="button"
                className="primary-button"
                disabled={!newGroupName.trim() || newGroupPlatforms.length === 0}
                onClick={() => {
                  const name = newGroupName.trim();
                  if (!name || newGroupPlatforms.length === 0) return;
                  setCustomGroups((prev) => [
                    ...prev,
                    { id: `custom:${Date.now()}`, name, platforms: [...newGroupPlatforms] },
                  ]);
                  setNewGroupName("");
                  setNewGroupPlatforms([]);
                }}
              >
                + 增加自定义分组
              </button>
            </div>
          </div>
        </div>
      </Dialog>

      {/* 弹窗 2：负责人管理（清除 / 离职转交） */}
      <Dialog
        open={managersModalOpen}
        onClose={() => {
          if (busy) return;
          setManagersModalOpen(false);
          setHandoverDraft(null);
          setClearManagerDraft(null);
          setManagersModalError("");
        }}
        dialogId="finance-targets-managers-dialog"
        ariaLabel="负责人批量管理"
        className="ar-dialog-card"
      >
        <div className="panel" style={{ width: "min(700px, 92vw)", maxHeight: "84vh", overflowY: "auto" }}>
          <div className="finance-panel-heading">
            <div>
              <span className="eyebrow">MANAGER DIRECTORY</span>
              <h2>负责人管理（清除与批量转交）</h2>
              <p>查看 {year} 年各位负责人管辖店铺合计；管理员可批量转交或清除该年份全部整店目标的负责人绑定（不含公司整体及品类目标）。</p>
            </div>
            <button
              type="button"
              className="row-action"
              disabled={busy}
              onClick={() => {
                setManagersModalOpen(false);
                setHandoverDraft(null);
                setClearManagerDraft(null);
                setManagersModalError("");
              }}
            >
              关闭
            </button>
          </div>
          {managersModalError && (
            <p className="inline-feedback error" role="alert" style={{ marginBottom: 12 }}>
              {managersModalError}
            </p>
          )}
          {handoverDraft && canManageTargets && onBatchUpdateManager && (
            <div className="inline-feedback" style={{ marginBottom: 12, display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
              <strong>将「{handoverDraft.from}」在 {year} 年全部整店目标（不含公司整体及品类目标）转交给：</strong>
              <input
                type="text"
                value={handoverDraft.to}
                onChange={(event) => setHandoverDraft((cur) => (cur ? { ...cur, to: event.target.value } : null))}
                placeholder="输入新负责人姓名"
                style={{ height: 32, padding: "0 8px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
              />
              <button
                type="button"
                className="primary-button"
                disabled={busy || !handoverDraft.to.trim() || !financeRevision}
                onClick={() => {
                  const from = handoverDraft.from;
                  const to = handoverDraft.to.trim();
                  if (!to || !financeRevision) return;
                  setManagersModalError("");
                  void onBatchUpdateManager({
                    scope: "by_manager",
                    periodType: "year",
                    periodKey: year,
                    fromManager: from,
                    toManager: to,
                    expectedRevision: financeRevision,
                    label: `负责人转交 ${from} → ${to}`,
                  }).then((res) => {
                    if (res.ok) setHandoverDraft(null);
                    else setManagersModalError(res.error || "负责人转交失败，请重试。");
                  });
                }}
              >
                确认转交
              </button>
              <button type="button" className="row-action" disabled={busy} onClick={() => { setHandoverDraft(null); setManagersModalError(""); }}>
                取消
              </button>
            </div>
          )}
          {clearManagerDraft && canManageTargets && onBatchUpdateManager && (
            <div className="inline-feedback error" style={{ marginBottom: 12, display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
              <strong>
                确认清除「{clearManagerDraft.name}」在 {year} 年全部整店目标的负责人绑定？
              </strong>
              <span>
                本页涉及 {clearManagerDraft.shops.length} 家（{clearManagerDraft.shops.slice(0, 4).join("、")}
                {clearManagerDraft.shops.length > 4 ? " 等" : ""}）；仅清理整店目标（不含公司整体及品类目标），目标数值保持不变。
              </span>
              <button
                type="button"
                className="primary-button"
                style={{ background: "var(--color-danger)", borderColor: "var(--color-danger)" }}
                disabled={busy || !financeRevision}
                onClick={() => {
                  if (!financeRevision) return;
                  const targetName = clearManagerDraft.name;
                  setManagersModalError("");
                  void onBatchUpdateManager({
                    scope: "by_manager",
                    periodType: "year",
                    periodKey: year,
                    fromManager: targetName,
                    toManager: "",
                    expectedRevision: financeRevision,
                    label: `清除负责人「${targetName}」名下全部整店绑定`,
                  }).then((res) => {
                    if (res.ok) setClearManagerDraft(null);
                    else setManagersModalError(res.error || "清除负责人失败，请重试。");
                  });
                }}
              >
                {busy ? "清除中…" : "确认清除"}
              </button>
              <button type="button" className="row-action" disabled={busy} onClick={() => { setClearManagerDraft(null); setManagersModalError(""); }}>
                取消
              </button>
            </div>
          )}
          <div className="data-table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>负责人</th>
                  <th>管辖店铺</th>
                  <th>销售目标合计</th>
                  <th>利润目标合计</th>
                  {canManageTargets && <th>操作</th>}
                </tr>
              </thead>
              <tbody>
                {managerSummaries.map((mgr) => (
                  <tr key={mgr.name}>
                    <td>
                      <strong>{mgr.name}</strong>
                    </td>
                    <td>{mgr.rows.map((r) => r.shopName).join("、")}</td>
                    <td>{formatCurrencyFromCents(mgr.agg.salesTargetSum)}</td>
                    <td>{formatCurrencyFromCents(mgr.agg.profitTargetSum)}</td>
                    {canManageTargets && (
                      <td>
                        <div className="finance-target-row-actions">
                          <button
                            type="button"
                            disabled={busy || !financeRevision}
                            onClick={() => {
                              setClearManagerDraft(null);
                              setHandoverDraft({ from: mgr.name, to: "" });
                            }}
                          >
                            转交
                          </button>
                          <button
                            type="button"
                            className="danger"
                            disabled={busy || !financeRevision}
                            onClick={() => {
                              setHandoverDraft(null);
                              setClearManagerDraft({ name: mgr.name, shops: mgr.rows.map((r) => r.shopName) });
                            }}
                          >
                            清除负责人
                          </button>
                        </div>
                      </td>
                    )}
                  </tr>
                ))}
                {managerSummaries.length === 0 && (
                  <tr>
                    <td colSpan={canManageTargets ? 5 : 4}>
                      <div className="table-state">当前页面暂无已指派负责人的目标记录。</div>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </Dialog>

      {/* 弹窗 3：批量设置 / 清除选中店铺负责人 */}
      <Dialog
        open={batchMgrModalOpen}
        onClose={() => {
          if (!busy) setBatchMgrModalOpen(false);
        }}
        dialogId="finance-targets-batch-manager-dialog"
        ariaLabel="批量设置或清除负责人"
        className="ar-dialog-card"
      >
        <div className="panel" style={{ width: "min(460px, 92vw)" }}>
          <div className="finance-panel-heading">
            <div>
              <span className="eyebrow">BATCH MANAGER</span>
              <h2>批量更新负责人（{selectedTargetedRows.length} 家设标店铺）</h2>
            </div>
            <button type="button" className="row-action" disabled={busy} onClick={() => setBatchMgrModalOpen(false)}>
              关闭
            </button>
          </div>
          <p className="ar-muted" style={{ fontSize: 12, margin: "0 0 10px" }}>
            目标店铺：{selectedTargetedRows.slice(0, 5).map((r) => r.shopName).join("、")}
            {selectedTargetedRows.length > 5 ? ` 等共 ${selectedTargetedRows.length} 家` : ""}
          </p>
          {batchMgrError && (
            <p className="inline-feedback error" role="alert" style={{ marginBottom: 10 }}>
              {batchMgrError}
            </p>
          )}
          <label style={{ display: "grid", gap: 6, marginBottom: 14 }}>
            <span>新负责人姓名（点「一键清除」则全部清空）</span>
            <input
              type="text"
              value={batchMgrInput}
              onChange={(event) => setBatchMgrInput(event.target.value)}
              placeholder="输入姓名"
              style={{ height: 36, padding: "0 10px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
            />
          </label>
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <button
              type="button"
              className="secondary-button"
              disabled={busy || !onBatchUpdateManager}
              onClick={() => {
                if (!onBatchUpdateManager) return;
                setBatchMgrError("");
                void onBatchUpdateManager({
                  scope: "ids",
                  targets: selectedTargetedRows.map((r) => ({ id: r.target!.id, expectedVersion: r.target!.version })),
                  manager: "",
                  label: `批量清除 ${selectedTargetedRows.length} 家店铺负责人`,
                }).then((res) => {
                  if (res.ok) {
                    setBatchMgrModalOpen(false);
                    setSelectedKeys([]);
                  } else {
                    setBatchMgrError(res.error || "批量清除负责人失败，请重试。");
                  }
                });
              }}
            >
              一键清除负责人
            </button>
            <button
              type="button"
              className="primary-button"
              disabled={busy || !batchMgrInput.trim() || !onBatchUpdateManager}
              onClick={() => {
                if (!onBatchUpdateManager) return;
                const manager = batchMgrInput.trim();
                setBatchMgrError("");
                void onBatchUpdateManager({
                  scope: "ids",
                  targets: selectedTargetedRows.map((r) => ({ id: r.target!.id, expectedVersion: r.target!.version })),
                  manager,
                  label: `批量指派 ${selectedTargetedRows.length} 家店铺负责人为「${manager}」`,
                }).then((res) => {
                  if (res.ok) {
                    setBatchMgrModalOpen(false);
                    setSelectedKeys([]);
                  } else {
                    setBatchMgrError(res.error || "批量更新负责人失败，请重试。");
                  }
                });
              }}
            >
              确认指派
            </button>
          </div>
        </div>
      </Dialog>

      {/* 弹窗 4：按平台批量清空目标选择 */}
      <Dialog
        open={platformDeleteModalOpen}
        onClose={() => {
          if (!busy) setPlatformDeleteModalOpen(false);
        }}
        dialogId="finance-targets-platform-delete-dialog"
        ariaLabel="按平台批量清空目标"
        className="ar-dialog-card"
      >
        <div className="panel" style={{ width: "min(460px, 92vw)" }}>
          <div className="finance-panel-heading">
            <div>
              <span className="eyebrow">DELETE BY PLATFORM</span>
              <h2>按平台批量清空 {year} 年度目标</h2>
            </div>
            <button type="button" className="row-action" disabled={busy} onClick={() => setPlatformDeleteModalOpen(false)}>
              关闭
            </button>
          </div>
          <label style={{ display: "grid", gap: 6, marginBottom: 14 }}>
            <span>选择平台（仅列当前已设目标的平台）</span>
            <select
              value={platformDeleteChoice}
              onChange={(event) => setPlatformDeleteChoice(event.target.value)}
              style={{ height: 36, padding: "0 10px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
            >
              {deletablePlatforms.map((platform) => (
                <option key={platform} value={platform}>
                  {platform}
                </option>
              ))}
            </select>
          </label>
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <button type="button" className="secondary-button" disabled={busy} onClick={() => setPlatformDeleteModalOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="primary-button"
              disabled={busy || !platformDeleteChoice || !financeRevision || !onBatchDeleteTargets}
              onClick={() => {
                const chosen = platformDeleteChoice;
                const rev = financeRevision;
                setPlatformDeleteModalOpen(false);
                if (!chosen || !rev || !onBatchDeleteTargets) return;
                openAuditConfirm({
                  title: `清空平台「${chosen}」${year} 年度目标`,
                  scopeText: `平台「${chosen}」下 ${year} 年所有整店年度目标（不含品类目标）`,
                  warningText: "将基于当前数据版本原子删除该平台该年份所有年度整店目标并逐条写入删除审计表，底层历史财报不受影响。",
                  async onConfirm(reason) {
                    const res = await onBatchDeleteTargets({
                      scope: "platform",
                      periodType: "year",
                      periodKey: year,
                      platform: chosen,
                      expectedRevision: rev,
                      reason,
                      label: `清空平台「${chosen}」${year} 年目标`,
                    });
                    if (res.ok) setSelectedKeys([]);
                    return res;
                  },
                });
              }}
            >
              下一步：填写审计原因
            </button>
          </div>
        </div>
      </Dialog>

      {/* 弹窗 5：统一删除审计确认弹窗 */}
      <Dialog
        open={Boolean(auditModal)}
        onClose={() => {
          if (!busy) setAuditModal(null);
        }}
        dialogId="finance-targets-delete-audit-dialog"
        ariaLabel="删除目标审计确认"
        className="ar-dialog-card"
      >
        {auditModal && (
          <div className="panel" style={{ width: "min(500px, 92vw)" }}>
            <div className="finance-panel-heading">
              <div>
                <span className="eyebrow">DELETION AUDIT CONFIRMATION</span>
                <h2>{auditModal.title}</h2>
              </div>
              <button type="button" className="row-action" disabled={busy} onClick={() => setAuditModal(null)}>
                取消
              </button>
            </div>
            <div className="inline-feedback error" style={{ marginBottom: 12 }}>
              <strong>影响范围：{auditModal.scopeText}</strong>
              <span>{auditModal.warningText}</span>
            </div>
            <label style={{ display: "grid", gap: 6, marginBottom: 12 }}>
              <span>删除原因（必填，1—200 字，将写入审计表）</span>
              <textarea
                rows={3}
                maxLength={200}
                value={auditReason}
                onChange={(event) => setAuditReason(event.target.value)}
                placeholder="例如：2027 考核口径调整 / 店铺关停迁出"
                style={{ padding: 8, border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
              />
            </label>
            {auditModal.requirePhrase && (
              <label style={{ display: "grid", gap: 6, marginBottom: 12 }}>
                <span>
                  高危二次确认：请输入「<strong>{auditModal.requirePhrase}</strong>」
                </span>
                <input
                  type="text"
                  value={auditPhrase}
                  onChange={(event) => setAuditPhrase(event.target.value)}
                  placeholder={`请输入 ${auditModal.requirePhrase}`}
                  style={{ height: 36, padding: "0 10px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
                />
              </label>
            )}
            {auditError && (
              <p className="inline-feedback error" role="alert" style={{ marginBottom: 10 }}>
                {auditError}
              </p>
            )}
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button type="button" className="secondary-button" disabled={busy} onClick={() => setAuditModal(null)}>
                取消
              </button>
              <button
                type="button"
                className="primary-button"
                style={{ background: "var(--color-danger)", borderColor: "var(--color-danger)" }}
                disabled={busy}
                onClick={() => void executeAuditConfirm()}
              >
                {busy ? "执行中…" : "确认删除并写入审计"}
              </button>
            </div>
          </div>
        )}
      </Dialog>
      {/* 抽屉：点击店铺/平台组/项目组查看 1—12 月销售与利润趋势及明细 */}
      <FinanceShopMonthlyDrawer
        key={monthlyDrill ? JSON.stringify([year, monthlyDrill.scope, monthlyDrill.platform, monthlyDrill.shopName]) : "closed"}
        target={monthlyDrill}
        initialYear={year}
        onClose={() => setMonthlyDrill(null)}
      />
    </section>
  );
}
