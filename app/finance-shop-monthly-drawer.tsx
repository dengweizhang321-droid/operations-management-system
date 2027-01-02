"use client";

import { useEffect, useId, useMemo, useState } from "react";
import { AnalyticsSlideDrawer } from "./ui/analytics/analytics-primitives";
import { buildSmoothPath } from "./ui/charts/chart-utils";
import { formatCurrencyFromCents } from "./module-view-shared";

export type MonthlyDrillTarget = {
  scope: "shop" | "platform" | "project";
  title: string;
  subtitle: string;
  platform: string;
  shopName: string;
};

type MonthlyPoint = {
  month: string;
  hasData: boolean;
  netSalesCents: number | null;
  profitCents: number | null;
  grossProfitCents: number | null;
  grossMarginBps: number | null;
  profitMarginBps: number | null;
  promotionExpenseCents: number | null;
  promotionFeeRatioBps: number | null;
  salesTargetCents: number | null;
  profitTargetCents: number | null;
};

type MonthlyTrendPayload = {
  year: string;
  scope: "shop" | "platform" | "project";
  platform: string;
  shopName: string;
  availableYears: string[];
  factYears: string[];
  annualTarget: {
    salesTargetCents?: number;
    profitTargetCents?: number;
    grossMarginBps?: number;
    promotionFeeRatioBps?: number;
  } | null;
  totals: {
    availableMonthCount: number;
    netSalesCents: number | null;
    profitCents: number | null;
    grossMarginBps: number | null;
    profitMarginBps: number | null;
    promotionExpenseCents: number | null;
    promotionFeeRatioBps: number | null;
  };
  months: MonthlyPoint[];
};

const fmtWan = (cents: number | null) => {
  if (cents === null || !Number.isFinite(cents)) return "—";
  const wan = cents / 1_000_000;
  return `${Math.abs(wan) < 0.05 ? "0.0" : wan.toFixed(1)}万`;
};

const fmtBps = (bps: number | null) =>
  bps === null ? "—" : `${(bps / 100).toFixed(2)}%`;

const fmtMoney = (cents: number | null) =>
  cents === null ? "暂无财报" : formatCurrencyFromCents(cents);

function MonthlySalesProfitChart({
  months,
  monthlySalesPaceCents,
}: {
  months: MonthlyPoint[];
  monthlySalesPaceCents: number | null;
}) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const width = 760;
  const height = 270;
  const pad = { left: 54, right: 48, top: 34, bottom: 38 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const slotW = plotW / 12;

  const salesValues = months.map((m) => (m.hasData && m.netSalesCents !== null ? m.netSalesCents : 0));
  const profitValues = months.map((m) => (m.hasData && m.profitCents !== null ? m.profitCents : 0));

  const salesMax = Math.max(
    1,
    ...salesValues.map((v) => Math.max(0, v)),
    monthlySalesPaceCents ?? 0,
  );
  const salesMin = Math.min(0, ...salesValues);
  const salesSpan = salesMax - salesMin || 1;
  const salesZeroY = pad.top + ((salesMax - 0) / salesSpan) * plotH;
  const salesY = (cents: number) => pad.top + ((salesMax - cents) / salesSpan) * plotH;

  const profitMax = Math.max(1, ...profitValues.map((v) => Math.max(0, v)));
  const profitMin = Math.min(0, ...profitValues);
  const profitSpan = profitMax - profitMin || 1;
  const profitY = (cents: number) => pad.top + ((profitMax - cents) / profitSpan) * plotH;

  const profitSegments = useMemo(() => {
    const segs: Array<Array<{ x: number; y: number; idx: number; val: number }>> = [];
    let current: Array<{ x: number; y: number; idx: number; val: number }> = [];
    months.forEach((m, idx) => {
      if (m.hasData && m.profitCents !== null) {
        current.push({
          x: pad.left + slotW * (idx + 0.5),
          y: profitY(m.profitCents),
          idx,
          val: m.profitCents,
        });
      } else if (current.length > 0) {
        segs.push(current);
        current = [];
      }
    });
    if (current.length > 0) segs.push(current);
    return segs;
  }, [months, slotW, profitMax, profitMin]); // eslint-disable-line react-hooks/exhaustive-deps

  const active = hoveredIdx !== null ? months[hoveredIdx] : null;
  const activeX = hoveredIdx !== null ? pad.left + slotW * (hoveredIdx + 0.5) : 0;
  const activePct = (activeX / width) * 100;

  return (
    <div className="ar-monthly-chart-wrap" onPointerLeave={() => setHoveredIdx(null)}>
      <div className="ar-monthly-legend">
        <span><i style={{ background: "#396149" }} />月度净销售额（柱状 · 左轴）</span>
        <span><i style={{ background: "#0ea5a0" }} />月度纯利润（折线 · 右轴）</span>
        {monthlySalesPaceCents !== null && monthlySalesPaceCents > 0 && (
          <span><i style={{ background: "#d97706" }} />月均销售目标 {fmtWan(monthlySalesPaceCents)}</span>
        )}
      </div>
      <div style={{ position: "relative" }}>
        <svg viewBox={`0 0 ${width} ${height}`} className="ar-monthly-svg" role="img" aria-label="1至12月净销售额与纯利润趋势图">
          <defs>
            <linearGradient id={`bar-grad-${uid}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#396149" stopOpacity="0.88" />
              <stop offset="100%" stopColor="#396149" stopOpacity="0.45" />
            </linearGradient>
          </defs>
          {/* Horizontal grid lines */}
          {[0, 0.25, 0.5, 0.75, 1].map((t) => {
            const y = pad.top + plotH * t;
            const leftVal = salesMax - salesSpan * t;
            const rightVal = profitMax - profitSpan * t;
            return (
              <g key={t}>
                <line x1={pad.left} x2={width - pad.right} y1={y} y2={y} stroke="#e7ece9" strokeWidth="1" />
                <text x={pad.left - 6} y={y + 3} textAnchor="end" fontSize="10" fill="#6b7a72">
                  {fmtWan(leftVal)}
                </text>
                <text x={width - pad.right + 6} y={y + 3} textAnchor="start" fontSize="10" fill="#0f766e">
                  {fmtWan(rightVal)}
                </text>
              </g>
            );
          })}
          {/* Zero baseline */}
          <line x1={pad.left} x2={width - pad.right} y1={salesZeroY} y2={salesZeroY} stroke="#b9c8bf" strokeWidth="1.2" />

          {/* Monthly target pace reference line */}
          {monthlySalesPaceCents !== null && monthlySalesPaceCents > 0 && (
            <line
              x1={pad.left}
              x2={width - pad.right}
              y1={salesY(monthlySalesPaceCents)}
              y2={salesY(monthlySalesPaceCents)}
              stroke="#d97706"
              strokeWidth="1.4"
              strokeDasharray="5 4"
            />
          )}

          {/* Hover band */}
          {hoveredIdx !== null && (
            <rect
              x={pad.left + slotW * hoveredIdx}
              y={pad.top}
              width={slotW}
              height={plotH}
              fill="rgba(57, 97, 73, 0.06)"
              rx="4"
            />
          )}

          {/* Sales bars */}
          {months.map((m, idx) => {
            const cx = pad.left + slotW * (idx + 0.5);
            const barW = Math.max(14, slotW * 0.44);
            const x = cx - barW / 2;
            if (!m.hasData || m.netSalesCents === null) {
              return (
                <g key={m.month}>
                  <rect
                    x={x}
                    y={salesZeroY - 10}
                    width={barW}
                    height={10}
                    rx="3"
                    fill="none"
                    stroke="#d3dcd7"
                    strokeDasharray="3 2"
                  />
                  <text x={cx} y={height - 14} textAnchor="middle" fontSize="11" fill="#6b7a72">
                    {idx + 1}月
                  </text>
                </g>
              );
            }
            const yVal = salesY(m.netSalesCents);
            const top = Math.min(yVal, salesZeroY);
            const h = Math.max(2, Math.abs(yVal - salesZeroY));
            const neg = m.netSalesCents < 0;
            return (
              <g key={m.month}>
                <rect
                  x={x}
                  y={top}
                  width={barW}
                  height={h}
                  rx="4"
                  fill={neg ? "#d45a64" : `url(#bar-grad-${uid})`}
                />
                <text
                  x={cx}
                  y={neg ? Math.min(height - 26, top + h + 11) : Math.max(14, top - 5)}
                  textAnchor="middle"
                  fontSize="9.5"
                  fontWeight="700"
                  fill={neg ? "#b8444e" : "#244332"}
                >
                  {fmtWan(m.netSalesCents)}
                </text>
                <text x={cx} y={height - 14} textAnchor="middle" fontSize="11" fontWeight={hoveredIdx === idx ? "700" : "500"} fill="#2c3e35">
                  {idx + 1}月
                </text>
              </g>
            );
          })}

          {/* Profit trend line segments */}
          {profitSegments.map((seg, sIdx) => {
            const path = seg.length >= 2 ? buildSmoothPath(seg) : "";
            return (
              <g key={sIdx}>
                {path && <path d={path} fill="none" stroke="#0ea5a0" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />}
                {seg.map((pt) => (
                  <circle
                    key={pt.idx}
                    cx={pt.x}
                    cy={pt.y}
                    r={hoveredIdx === pt.idx ? 5.5 : 3.8}
                    fill="#fff"
                    stroke={pt.val < 0 ? "#dc2626" : "#0ea5a0"}
                    strokeWidth="2.2"
                  />
                ))}
              </g>
            );
          })}

          {/* Interactive hit slots */}
          {months.map((m, idx) => (
            <rect
              key={`hit-${m.month}`}
              x={pad.left + slotW * idx}
              y={pad.top}
              width={slotW}
              height={plotH + 24}
              fill="transparent"
              style={{ cursor: "pointer" }}
              onPointerEnter={() => setHoveredIdx(idx)}
            />
          ))}
        </svg>

        {active && (
          <div
            className="ui-chart-tip"
            style={
              activePct > 60
                ? { left: `calc(${activePct.toFixed(1)}% - 12px)`, transform: "translateX(-100%)", top: 10 }
                : { left: `calc(${activePct.toFixed(1)}% + 12px)`, top: 10 }
            }
          >
            <span className="ui-chart-tip-title">{active.month}</span>
            {active.hasData ? (
              <>
                <div className="ui-chart-tip-row">
                  <span className="ui-chart-tip-label"><i className="ui-chart-tip-dot" style={{ background: "#396149" }} />净销售额</span>
                  <span className="ui-chart-tip-value">{fmtMoney(active.netSalesCents)}</span>
                </div>
                <div className="ui-chart-tip-row">
                  <span className="ui-chart-tip-label"><i className="ui-chart-tip-dot" style={{ background: "#0ea5a0" }} />纯利润</span>
                  <span className="ui-chart-tip-value">{fmtMoney(active.profitCents)}</span>
                </div>
                <div className="ui-chart-tip-note">
                  纯利润率 {fmtBps(active.profitMarginBps)} · 大毛利率 {fmtBps(active.grossMarginBps)} · 推广费率 {fmtBps(active.promotionFeeRatioBps)}
                </div>
              </>
            ) : (
              <div className="ui-chart-tip-note">该月份暂无已导入财报数据</div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default function FinanceShopMonthlyDrawer({
  target,
  initialYear,
  onClose,
}: {
  target: MonthlyDrillTarget | null;
  initialYear: string;
  onClose: () => void;
}) {
  const [drawerYear, setDrawerYear] = useState(initialYear);
  const [stored, setStored] = useState<{ key: string; data: MonthlyTrendPayload } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);

  const requestKey = target
    ? JSON.stringify([drawerYear, target.scope, target.platform, target.shopName])
    : "";
  const payload = stored && stored.key === requestKey ? stored.data : null;

  useEffect(() => {
    if (!target || !requestKey) return;
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setError("");
    const query = new URLSearchParams({ year: drawerYear });
    if (target.platform) query.set("platform", target.platform);
    if (target.shopName) query.set("shopName", target.shopName);
    const timeout = window.setTimeout(() => {
      if (active) {
        setError("月度销售与利润趋势读取超时，请重试。");
        setLoading(false);
        controller.abort();
      }
    }, 30_000);
    void fetch(`/api/finance/targets/monthly?${query.toString()}`, {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (res) => {
        const body = (await res.json().catch(() => null)) as (MonthlyTrendPayload & { error?: string }) | null;
        if (!res.ok || !body || !Array.isArray(body.months)) {
          throw new Error(body?.error || `月度趋势读取失败（${res.status}）`);
        }
        if (active && !controller.signal.aborted) setStored({ key: requestKey, data: body });
      })
      .catch((err) => {
        if (active && !controller.signal.aborted) {
          setError(err instanceof Error ? err.message : "月度趋势读取失败。");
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
  }, [target, drawerYear, requestKey, retry]);

  const yearChoices = useMemo(() => {
    const set = new Set<string>([drawerYear, initialYear, ...(payload?.availableYears ?? [])]);
    return Array.from(set).filter((y) => /^\d{4}$/.test(y)).sort((a, b) => b.localeCompare(a));
  }, [drawerYear, initialYear, payload?.availableYears]);

  const annualSalesTarget = payload?.annualTarget?.salesTargetCents ?? 0;
  const annualProfitTarget = payload?.annualTarget?.profitTargetCents ?? 0;
  const monthlySalesPaceCents = annualSalesTarget > 0 ? Math.round(annualSalesTarget / 12) : null;
  const latestFactYear = payload?.factYears.find((y) => y !== drawerYear) ?? null;

  return (
    <AnalyticsSlideDrawer
      open={Boolean(target)}
      title={target ? `${target.title} · 月度销售与利润趋势` : "月度趋势"}
      subtitle={target ? `${target.subtitle} · 1—12 月财报实际走势与明细` : ""}
      onClose={onClose}
    >
      {target && (
        <div className="ar-monthly-drawer-body">
          {/* 年份切换栏 */}
          <div className="ar-monthly-yearbar">
            <span className="ar-ctx-meta">查看年份：</span>
            <div className="ar-pills" role="group" aria-label="切换月度趋势年份">
              {yearChoices.slice(0, 6).map((y) => (
                <button
                  key={y}
                  type="button"
                  className={drawerYear === y ? "active" : ""}
                  onClick={() => setDrawerYear(y)}
                >
                  {y} 年
                </button>
              ))}
            </div>
            <select
              aria-label="选择趋势年份"
              value={drawerYear}
              onChange={(e) => setDrawerYear(e.target.value)}
              style={{ height: 30, padding: "0 8px", border: "1px solid var(--color-border-strong)", borderRadius: 6 }}
            >
              {Array.from({ length: 16 }, (_, i) => String(2020 + i)).map((y) => (
                <option key={y} value={y}>{y} 年</option>
              ))}
            </select>
            <button type="button" className="row-action" disabled={loading} onClick={() => setRetry((v) => v + 1)}>
              刷新
            </button>
          </div>

          {error && (
            <div className="inline-feedback error" role="alert">
              <span>{error}</span>
              <button type="button" className="row-action" onClick={() => setRetry((v) => v + 1)}>
                重试
              </button>
            </div>
          )}

          {loading && !payload && <div className="table-state" role="status">正在读取 {drawerYear} 年 1—12 月财报数据…</div>}

          {payload && (
            <>
              {payload.totals.availableMonthCount === 0 && (
                <div className="inline-feedback warning" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
                  <span>
                    <strong>{drawerYear} 年暂无已导入月度财报</strong>
                    {latestFactYear ? `（系统已有 ${latestFactYear} 年实际财报，可一键切换查看月度趋势）` : "。"}
                  </span>
                  {latestFactYear && (
                    <button type="button" className="primary-button" onClick={() => setDrawerYear(latestFactYear)}>
                      查看 {latestFactYear} 年趋势
                    </button>
                  )}
                </div>
              )}

              {/* 顶部 4 项年度汇总 KPI */}
              <div className="ar-monthly-kpi-strip">
                <article className="ar-monthly-kpi">
                  <span>{drawerYear} 年累计净销售</span>
                  <strong>{fmtMoney(payload.totals.netSalesCents)}</strong>
                  <small>
                    {annualSalesTarget > 0
                      ? `全年目标 ${formatCurrencyFromCents(annualSalesTarget)}${payload.totals.netSalesCents !== null ? ` · 完成 ${((payload.totals.netSalesCents / annualSalesTarget) * 100).toFixed(1)}%` : ""}`
                      : `已计 ${payload.totals.availableMonthCount} 个月`}
                  </small>
                </article>
                <article className="ar-monthly-kpi">
                  <span>{drawerYear} 年累计纯利润</span>
                  <strong style={payload.totals.profitCents !== null && payload.totals.profitCents < 0 ? { color: "var(--color-danger)" } : undefined}>
                    {fmtMoney(payload.totals.profitCents)}
                  </strong>
                  <small>
                    {annualProfitTarget > 0
                      ? `全年目标 ${formatCurrencyFromCents(annualProfitTarget)}${payload.totals.profitCents !== null ? ` · 完成 ${((payload.totals.profitCents / annualProfitTarget) * 100).toFixed(1)}%` : ""}`
                      : `纯利润率 ${fmtBps(payload.totals.profitMarginBps)}`}
                  </small>
                </article>
                <article className="ar-monthly-kpi">
                  <span>综合纯利润率 / 大毛利率</span>
                  <strong>{fmtBps(payload.totals.profitMarginBps)} / {fmtBps(payload.totals.grossMarginBps)}</strong>
                  <small>
                    大毛目标 {payload.annualTarget?.grossMarginBps ? fmtBps(payload.annualTarget.grossMarginBps) : "未设"}
                  </small>
                </article>
                <article className="ar-monthly-kpi">
                  <span>年累计推广费 / 费率</span>
                  <strong>{fmtMoney(payload.totals.promotionExpenseCents)}</strong>
                  <small>
                    推广费率 {fmtBps(payload.totals.promotionFeeRatioBps)}
                    {payload.annualTarget?.promotionFeeRatioBps ? ` · 上限 ≤${fmtBps(payload.annualTarget.promotionFeeRatioBps)}` : ""}
                  </small>
                </article>
              </div>

              {/* 1-12 月双指标趋势图 */}
              <MonthlySalesProfitChart months={payload.months} monthlySalesPaceCents={monthlySalesPaceCents} />

              {/* 1-12 月明细表 */}
              <div className="data-table-wrap">
                <table className="data-table ar-monthly-table" data-column-filter-scope="none">
                  <thead>
                    <tr>
                      <th>月份</th>
                      <th>净销售额</th>
                      <th>纯利润</th>
                      <th>纯利润率</th>
                      <th>大毛利率</th>
                      <th>推广费用</th>
                      <th>推广费率</th>
                      <th>占全年销售目标</th>
                    </tr>
                  </thead>
                  <tbody>
                    {payload.months.map((m) => (
                      <tr key={m.month} className={m.hasData ? undefined : "ar-muted"}>
                        <td><strong>{m.month}</strong></td>
                        <td className="ar-num">{fmtMoney(m.netSalesCents)}</td>
                        <td className="ar-num" style={m.profitCents !== null && m.profitCents < 0 ? { color: "var(--color-danger)" } : undefined}>
                          {fmtMoney(m.profitCents)}
                        </td>
                        <td className="ar-num">{fmtBps(m.profitMarginBps)}</td>
                        <td className="ar-num">{fmtBps(m.grossMarginBps)}</td>
                        <td className="ar-num">{fmtMoney(m.promotionExpenseCents)}</td>
                        <td className="ar-num">{fmtBps(m.promotionFeeRatioBps)}</td>
                        <td className="ar-num">
                          {m.hasData && m.netSalesCents !== null && annualSalesTarget > 0
                            ? `${((m.netSalesCents / annualSalesTarget) * 100).toFixed(1)}%`
                            : "—"}
                        </td>
                      </tr>
                    ))}
                    <tr className="ar-t1-tree-total">
                      <td><strong>{drawerYear} 合计（{payload.totals.availableMonthCount}月）</strong></td>
                      <td className="ar-num">{fmtMoney(payload.totals.netSalesCents)}</td>
                      <td className="ar-num" style={payload.totals.profitCents !== null && payload.totals.profitCents < 0 ? { color: "var(--color-danger)" } : undefined}>
                        {fmtMoney(payload.totals.profitCents)}
                      </td>
                      <td className="ar-num">{fmtBps(payload.totals.profitMarginBps)}</td>
                      <td className="ar-num">{fmtBps(payload.totals.grossMarginBps)}</td>
                      <td className="ar-num">{fmtMoney(payload.totals.promotionExpenseCents)}</td>
                      <td className="ar-num">{fmtBps(payload.totals.promotionFeeRatioBps)}</td>
                      <td className="ar-num">
                        {payload.totals.netSalesCents !== null && annualSalesTarget > 0
                          ? `${((payload.totals.netSalesCents / annualSalesTarget) * 100).toFixed(1)}%`
                          : "—"}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      )}
    </AnalyticsSlideDrawer>
  );
}
