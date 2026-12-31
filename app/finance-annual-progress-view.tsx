"use client";

import { useEffect, useMemo, useState } from "react";
import { buildFinanceAnnualProgressAiPageDetails } from "@/lib/ai/page-context";
import { useAiPageDetails } from "./ai-page-context-provider";
import type { FinanceTarget } from "./module-view-shared";
import { formatCurrencyFromCents } from "./module-view-shared";
import { requestJson } from "@/lib/http/api-client";
import { TARGET_BASIS_NOTE } from "@/lib/finance/target-basis-note";
import { validAnnualProgress } from "@/lib/sales/view-response";
import { BulletGoalBar, MonthCoverageDots } from "./ui/analytics/analytics-primitives";

type AnnualShop = {
  key: string; platform: string; shopName: string; manager: string; target: FinanceTarget | null;
  netSalesCents: number | null; profitCents: number | null; salesProgress: number | null; profitProgress: number | null;
  grossMarginBps: number | null; grossMarginGapBps: number | null;
  promotionFeeRatioBps: number | null; promotionFeeGapBps: number | null;
  availableMonths: string[]; missingMonths: string[]; missingGrossMarginMonths: string[];
};
type AnnualProgress = {
  year: string; cutoffMonth: string | null; missingMonths: string[]; items: AnnualShop[];
  pagination: { total: number; truncated: boolean };
};
const amount = (value: number | null) => value === null ? "暂无财报" : formatCurrencyFromCents(value);
const rate = (value: number | null) => value === null ? "暂无财报" : `${(value / 100).toFixed(1)}%`;
const gap = (value: number | null) => value === null ? "暂无对照" : `${value > 0 ? "+" : ""}${(value / 100).toFixed(1)} 个百分点`;
function Progress({ value, target, pace }: { value: number | null; target: number; pace: number | null }) {
  const pct = Math.min(100, Math.max(0, (value ?? 0) * 100));
  const pacePct = pace === null ? null : Math.min(100, Math.max(0, pace * 100));
  const behind = target > 0 && value !== null && pace !== null && value < pace;
  return (
    <div className="table-progress">
      <span style={{ position: "relative", overflow: "visible" }}>
        <i style={{ width: `${pct}%`, background: behind ? "var(--color-warning)" : undefined }} />
        {target > 0 && pacePct !== null && (
          <b
            aria-hidden="true"
            title={`时间进度 ${pacePct.toFixed(1)}%`}
            style={{
              position: "absolute",
              left: `${pacePct.toFixed(1)}%`,
              top: "-3px",
              bottom: "-3px",
              width: "2px",
              borderRadius: "2px",
              background: "var(--color-brand-hover)",
              pointerEvents: "none",
            }}
          />
        )}
      </span>
      <small>{target <= 0 ? "未设目标" : value === null ? "暂无财报" : `${(value * 100).toFixed(1)}%`}</small>
    </div>
  );
}

function AmountMetric({ target, actual, progress, pace }: { target: number; actual: number | null; progress: number | null; pace: number | null }) {
  return <div className="annual-target-metric"><strong>{target > 0 ? amount(target) : "未设目标"}</strong><small>年累计 {amount(actual)}</small><Progress value={progress} target={target} pace={pace} /></div>;
}

function RateMetric({ target, actual, difference, lowerIsBetter = false }: { target: number; actual: number | null; difference: number | null; lowerIsBetter?: boolean }) {
  const favorable = difference === null ? null : lowerIsBetter ? difference <= 0 : difference >= 0;
  return <div className="annual-target-metric annual-rate-metric"><strong>{target > 0 ? `${(target / 100).toFixed(1)}%` : "未设目标"}</strong><small>年累计 {rate(actual)}</small><em className={favorable === null ? "" : favorable ? "favorable" : "unfavorable"}>{gap(difference)}</em></div>;
}

export default function FinanceAnnualProgressView({ year, refreshKey, canManageTargets, busy = false, onEdit, onDelete }: {
  year: string; refreshKey: number; canManageTargets: boolean; busy?: boolean; onEdit: (row: AnnualShop) => void; onDelete: (row: AnnualShop) => void;
}) {
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<{ key: string; payload: AnnualProgress } | null>(null);
  const requestKey = `${year}:${page}`;
  const data = result?.key === requestKey ? result.payload : null;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const annualAiDetails = useMemo(
    () => buildFinanceAnnualProgressAiPageDetails({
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
    const timeout = window.setTimeout(() => { if (active) { setError("年度进度读取超时，请重试。"); setLoading(false); controller.abort(); } }, 30_000);
    setLoading(true); setError("");
    void requestJson<AnnualProgress>(`/api/finance/targets?view=annual&year=${year}&page=${page}&pageSize=100`, { signal: controller.signal })
      .then((result) => {
        if (!validAnnualProgress(result, year, page)) throw new Error("年度进度响应格式不完整，请重试。");
        if (active && !controller.signal.aborted) setResult({ key: requestKey, payload: result });
      })
      .catch((reason) => { if (active && !controller.signal.aborted) setError(reason instanceof Error ? reason.message : "年度进度读取失败。"); })
      .finally(() => { window.clearTimeout(timeout); if (active && !controller.signal.aborted) setLoading(false); });
    return () => { active = false; window.clearTimeout(timeout); controller.abort(); };
  }, [year, page, refreshKey, retry, requestKey]);
  const [currentCalendarYear] = useState(() => new Date(Date.now() + 8 * 60 * 60 * 1000).getUTCFullYear());
  const isPastYear = Number(year) < currentCalendarYear;
  const cutoffMonthNum = data?.cutoffMonth && /^\d{4}-\d{2}$/.test(data.cutoffMonth) ? Number(data.cutoffMonth.slice(5)) : null;
  const timePace = isPastYear
    ? 1
    : cutoffMonthNum !== null && cutoffMonthNum >= 1 && cutoffMonthNum <= 12
      ? cutoffMonthNum / 12
      : null;
  const isPartialPage = Boolean(data && (page > 1 || data.pagination.truncated));
  const summaryStats = data ? (() => {
    let salesTargetSum = 0;
    let salesActualSum = 0;
    let salesShopCount = 0;
    let salesActualCount = 0;
    let profitTargetSum = 0;
    let profitActualSum = 0;
    let profitShopCount = 0;
    let profitActualCount = 0;
    for (const row of data.items) {
      if ((row.target?.salesTargetCents ?? 0) > 0) {
        salesTargetSum += row.target!.salesTargetCents;
        salesShopCount += 1;
        if (row.netSalesCents !== null) {
          salesActualSum += row.netSalesCents;
          salesActualCount += 1;
        }
      }
      if ((row.target?.profitTargetCents ?? 0) > 0) {
        profitTargetSum += row.target!.profitTargetCents;
        profitShopCount += 1;
        if (row.profitCents !== null) {
          profitActualSum += row.profitCents;
          profitActualCount += 1;
        }
      }
    }
    return {
      salesTargetSum,
      salesActualSum,
      salesShopCount,
      salesActualCount,
      salesMissingCount: salesShopCount - salesActualCount,
      salesCompletion: salesTargetSum > 0 && salesActualCount > 0 ? salesActualSum / salesTargetSum : null,
      profitTargetSum,
      profitActualSum,
      profitShopCount,
      profitActualCount,
      profitMissingCount: profitShopCount - profitActualCount,
      profitCompletion: profitTargetSum > 0 && profitActualCount > 0 ? profitActualSum / profitTargetSum : null,
    };
  })() : null;

  return <section className="panel finance-shop-panel" aria-busy={loading}>
    <div className="finance-panel-heading">
      <div><span className="eyebrow">ANNUAL SHOP TARGETS</span><h2>店铺年度目标进度</h2><p>{year} 年累计财报对照全年目标；金额、比率均按已完成月份汇总后计算。{TARGET_BASIS_NOTE}</p></div>
      <div className="ar-ctx-right">
        <span className="soft-tag">{data?.cutoffMonth ? `财报截至 ${data.cutoffMonth}${timePace !== null ? `（${isPastYear ? "年度已结束 100.0%" : `时间进度 ${(timePace * 100).toFixed(1)}%`}）` : ""}` : "暂无财报截止月份"}</span>
        <button type="button" className="row-action" disabled={loading} onClick={() => setRetry((value) => value + 1)}>刷新年度进度</button>
      </div>
    </div>
    {data && summaryStats && (summaryStats.salesTargetSum > 0 || summaryStats.profitTargetSum > 0) && (
      <div className="ar-target-summary-grid" style={{ marginBottom: 14 }}>
        <BulletGoalBar
          label={`${isPartialPage ? `本页销售目标进度（第 ${page} 页，非全司合计 · ` : "全司销售目标进度（"}${summaryStats.salesShopCount} 家已设目标店铺）`}
          actualText={summaryStats.salesActualCount > 0 ? formatCurrencyFromCents(summaryStats.salesActualSum) : "暂无财报"}
          targetText={summaryStats.salesTargetSum > 0 ? `/ ${formatCurrencyFromCents(summaryStats.salesTargetSum)}` : "尚未设置销售目标"}
          completion={summaryStats.salesCompletion}
          completionLabel={summaryStats.salesCompletion === null ? (summaryStats.salesTargetSum > 0 ? "暂无财报" : "—") : `${(summaryStats.salesCompletion * 100).toFixed(1)}%`}
          pace={timePace}
          paceLabel={timePace !== null ? (isPastYear ? "全年 100%" : `时间 ${(timePace * 100).toFixed(1)}%`) : undefined}
          deficitHint={
            summaryStats.salesCompletion === null
              ? "已设目标店铺当前均无财报数据，不补零统计"
              : summaryStats.salesCompletion < 0
                ? "当前累计销售净额为负"
                : timePace !== null
                  ? summaryStats.salesCompletion < timePace
                    ? `落后时间进度 ${((timePace - summaryStats.salesCompletion) * 100).toFixed(1)} 个百分点`
                    : `领先时间进度 ${((summaryStats.salesCompletion - timePace) * 100).toFixed(1)} 个百分点`
                  : "仅统计已设销售目标店铺合计"
          }
          tone={summaryStats.salesCompletion !== null && summaryStats.salesCompletion < 0 ? "danger" : "brand"}
          notes={summaryStats.salesMissingCount > 0 && summaryStats.salesActualCount > 0 ? <small className="ar-muted">其中 {summaryStats.salesMissingCount} 家已设目标店铺暂无财报（目标已计入分母）</small> : undefined}
        />
        <BulletGoalBar
          label={`${isPartialPage ? `本页利润目标进度（第 ${page} 页，非全司合计 · ` : "全司利润目标进度（"}${summaryStats.profitShopCount} 家已设目标店铺）`}
          actualText={summaryStats.profitActualCount > 0 ? formatCurrencyFromCents(summaryStats.profitActualSum) : "暂无财报"}
          targetText={summaryStats.profitTargetSum > 0 ? `/ ${formatCurrencyFromCents(summaryStats.profitTargetSum)}` : "尚未设置利润目标"}
          completion={summaryStats.profitCompletion}
          completionLabel={summaryStats.profitCompletion === null ? (summaryStats.profitTargetSum > 0 ? "暂无财报" : "—") : `${(summaryStats.profitCompletion * 100).toFixed(1)}%`}
          pace={timePace}
          paceLabel={timePace !== null ? (isPastYear ? "全年 100%" : `时间 ${(timePace * 100).toFixed(1)}%`) : undefined}
          deficitHint={
            summaryStats.profitCompletion === null
              ? "已设目标店铺当前均无财报数据，不补零统计"
              : summaryStats.profitCompletion < 0
                ? "当前累计亏损，暂未产生正向利润进度"
                : timePace !== null
                  ? summaryStats.profitCompletion < timePace
                    ? `落后时间进度 ${((timePace - summaryStats.profitCompletion) * 100).toFixed(1)} 个百分点`
                    : `领先时间进度 ${((summaryStats.profitCompletion - timePace) * 100).toFixed(1)} 个百分点`
                  : "仅统计已设利润目标店铺合计"
          }
          tone={summaryStats.profitCompletion !== null && summaryStats.profitCompletion < 0 ? "danger" : "teal"}
          notes={summaryStats.profitMissingCount > 0 && summaryStats.profitActualCount > 0 ? <small className="ar-muted">其中 {summaryStats.profitMissingCount} 家已设目标店铺暂无财报（目标已计入分母）</small> : undefined}
        />
      </div>
    )}
    {data && data.missingMonths.length > 0 && <p className="inline-feedback warning">缺少财报月份：{data.missingMonths.join("、")}。当前金额仅累计已导入月份。</p>}
    {error && <div className="inline-feedback error" role="alert">{error}<button type="button" className="row-action" onClick={() => setRetry((value) => value + 1)}>重试</button></div>}
    {loading && <div className="table-state" role="status">{data ? "正在刷新年度进度，当前结果仍保留…" : "正在读取年累计进度…"}</div>}
    {data && <>
      <div className="data-table-wrap"><table className="data-table finance-shop-table annual-target-progress-table" data-column-filter-scope={page === 1 && !data.pagination.truncated ? "full" : "none"}><thead><tr><th>平台 / 店铺</th><th>负责人</th><th>销售目标进度</th><th>利润目标进度</th><th>大毛利率目标</th><th>推广费目标</th><th>数据覆盖（1—12月）</th>{canManageTargets && <th>操作</th>}</tr></thead><tbody>
        {data.items.map((row) => {
          const coverageLabel = row.availableMonths.length ? `已计 ${row.availableMonths.length} 个月` : "暂无财报";
          const missingLabel = row.missingMonths.length > 0 ? `缺 ${row.missingMonths.map((month) => Number(month.slice(5))).join("、")} 月` : "";
          const filterVal = [coverageLabel, missingLabel, row.missingGrossMarginMonths.length > 0 ? "大毛利率口径不全" : ""].filter(Boolean).join(" · ");
          return <tr key={row.key}><td><strong>{row.shopName}</strong><small>{row.platform}</small></td><td>{row.manager || "—"}</td><td><AmountMetric target={row.target?.salesTargetCents ?? 0} actual={row.netSalesCents} progress={row.salesProgress} pace={timePace} /></td><td><AmountMetric target={row.target?.profitTargetCents ?? 0} actual={row.profitCents} progress={row.profitProgress} pace={timePace} /></td><td><RateMetric target={row.target?.grossMarginBps ?? 0} actual={row.grossMarginBps} difference={row.grossMarginGapBps} /></td><td><RateMetric target={row.target?.promotionFeeRatioBps ?? 0} actual={row.promotionFeeRatioBps} difference={row.promotionFeeGapBps} lowerIsBetter /></td><td data-column-filter-values={filterVal}><MonthCoverageDots year={year} availableMonths={row.availableMonths} missingMonths={row.missingMonths} yearEnded={isPastYear} /><small style={{ display: "block", marginTop: 3 }}>{coverageLabel}{missingLabel ? ` · ${missingLabel}` : ""}</small>{row.missingGrossMarginMonths.length > 0 && <small title={row.missingGrossMarginMonths.join("、")} style={{ display: "block" }}>大毛利率口径不全</small>}</td>{canManageTargets && <td><div className="finance-target-row-actions"><button type="button" disabled={busy} onClick={() => onEdit(row)}>{row.target ? "编辑目标" : "填写目标"}</button>{row.target && <button type="button" className="danger" disabled={busy} onClick={() => onDelete(row)}>删除</button>}</div></td>}</tr>;
        })}
        {data.items.length === 0 && <tr><td colSpan={canManageTargets ? 8 : 7}><div className="table-state">该年份暂无店铺财报或年度目标。</div></td></tr>}
      </tbody></table></div>
      {(page > 1 || data.pagination.truncated) && <div className="customer-service-pagination"><button type="button" className="row-action" disabled={page === 1} onClick={() => setPage((value) => value - 1)}>上一页</button><span>第 {page} 页 · 共 {data.pagination.total} 家店铺</span><button type="button" className="row-action" disabled={!data.pagination.truncated} onClick={() => setPage((value) => value + 1)}>下一页</button></div>}
    </>}
  </section>;
}
