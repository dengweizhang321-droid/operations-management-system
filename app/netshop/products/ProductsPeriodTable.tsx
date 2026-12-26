"use client";

import { useEffect, useState } from "react";
import { requestJson } from "@/lib/http/api-client";
import { decodeStoreOverview, formatOverviewMetric, type StoreOverviewResponse } from "@/lib/netshop/store-overview-contract";
import type { NetshopColumnProps } from "../shared/module-slots";
import { NetshopDeltaPill } from "../shared/redesign-primitives";

const fmtCny = (cents: number | null) => {
  if (cents === null || !Number.isFinite(cents)) return "—";
  const yuan = cents / 100;
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

const fmtInt = (v: number | null) =>
  v === null || !Number.isFinite(v) ? "—" : Math.round(v).toLocaleString("zh-CN");

function fmtUvValue(
  uvMetric: StoreOverviewResponse["summary"]["uvValue"],
  payment: StoreOverviewResponse["summary"]["payment"],
  visitors: StoreOverviewResponse["summary"]["visitors"],
): string {
  if (uvMetric.value !== null && Number.isFinite(uvMetric.value)) {
    return `${formatOverviewMetric(uvMetric, "yuan")} 元`;
  }
  if (
    payment.status === "available" &&
    visitors.status === "available" &&
    payment.value !== null &&
    visitors.value !== null &&
    visitors.value > 0
  ) {
    return `¥${(payment.value / 100 / visitors.value).toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  }
  return "—";
}

/** On-demand period breakdown table for Red Box 1「表：分期」(reads existing /api/netshop/store-overview). */
export function ProductsPeriodTable({
  props,
  showBaselineValues,
}: {
  props: NetshopColumnProps;
  showBaselineValues: boolean;
}) {
  const [pickedPlatform, setPickedPlatform] = useState<"京东" | "天猫">("京东");
  const activePlatform: "京东" | "天猫" =
    props.context.platforms.length === 1 ? props.context.platforms[0] : pickedPlatform;
  const scopedOutlets = props.context.outlets.filter((k) => k.startsWith(`${activePlatform}\u001f`));

  const params = new URLSearchParams({
    platform: activePlatform,
    startDate: props.startDate,
    endDate: props.endDate,
    periodKind: props.periodKind,
    trendGrain: props.context.grain,
    detailGrain: "day",
    detailPage: "1",
    shopPage: "1",
    previous: props.context.previous ? "1" : "0",
    yearAgo: props.context.yearAgo ? "1" : "0",
  });
  scopedOutlets.forEach((o) => params.append("outlet", o));
  const query = params.toString();

  const [state, setState] = useState<{
    key: string;
    loading: boolean;
    error: string;
    data: StoreOverviewResponse | null;
  }>({ key: "", loading: false, error: "", data: null });

  useEffect(() => {
    const controller = new AbortController();
    setState({ key: query, loading: true, error: "", data: null });
    void requestJson<unknown>(`/api/netshop/store-overview?${query}`, { signal: controller.signal })
      .then((raw) => {
        if (controller.signal.aborted) return;
        setState({ key: query, loading: false, error: "", data: decodeStoreOverview(raw) });
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setState({
          key: query,
          loading: false,
          error: err instanceof Error ? err.message : "分期序列读取失败",
          data: null,
        });
      });
    return () => controller.abort();
  }, [query]);

  const data = state.key === query ? state.data : null;
  const loading = state.key === query ? state.loading : true;
  const error = state.key === query ? state.error : "";

  return (
    <div>
      {props.context.platforms.length !== 1 && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 8,
            padding: "10px 16px",
            borderBottom: "1px solid var(--nr-line)",
            background: "#fafcfb",
            fontSize: 12,
          }}
        >
          <span style={{ color: "#4e6456" }}>
            京东与天猫访客口径不同，分期表按单平台精确汇总：
          </span>
          <div className="nr-seg" role="group" aria-label="分期表平台切换">
            {(["京东", "天猫"] as const).map((p) => (
              <button
                key={p}
                type="button"
                aria-pressed={activePlatform === p}
                onClick={() => setPickedPlatform(p)}
              >
                {p}
              </button>
            ))}
          </div>
        </div>
      )}

      {error ? (
        <div className="nr-empty-box" role="alert">分期序列读取失败：{error}</div>
      ) : loading || !data ? (
        <div className="nr-empty-box" role="status">正在读取{activePlatform}按{props.context.grain === "day" ? "日" : props.context.grain === "week" ? "自然周" : "自然月"}分期明细…</div>
      ) : (
        <div className="nr-table-wrap">
          <table className="nr-table">
            <thead>
              <tr>
                <th className="left">分期（{props.context.grain === "day" ? "日" : props.context.grain === "week" ? "周" : "月"}）</th>
                <th>平台成交额</th>
                <th>商品访客累计</th>
                <th>成交客户累计</th>
                <th>累计转化率</th>
                <th>UV 价值</th>
                <th>推广花费</th>
                <th>推广 ROI</th>
                {props.context.previous && <th>成交环比</th>}
                {props.context.yearAgo && <th>成交同比</th>}
              </tr>
            </thead>
            <tbody>
              <tr className="total-row">
                <td className="left">周期汇总（{activePlatform}）</td>
                <td>{fmtCny(data.summary.payment.value)}</td>
                <td>{fmtInt(data.summary.visitors.value)}</td>
                <td>{fmtInt(data.summary.customers.value)}</td>
                <td>{formatOverviewMetric(data.summary.conversion)}</td>
                <td>{fmtUvValue(data.summary.uvValue, data.summary.payment, data.summary.visitors)}</td>
                <td>{fmtCny(data.summary.spend.value)}</td>
                <td>{formatOverviewMetric(data.summary.roas)}</td>
                {props.context.previous && (
                  <td>
                    <NetshopDeltaPill
                      value={data.comparisons.payment.previous.status === "available" ? data.comparisons.payment.previous.value : null}
                    />
                  </td>
                )}
                {props.context.yearAgo && (
                  <td>
                    <NetshopDeltaPill
                      value={data.comparisons.payment.yearAgo.status === "available" ? data.comparisons.payment.yearAgo.value : null}
                    />
                  </td>
                )}
              </tr>
              {data.trend.map((row) => (
                <tr key={row.startDate}>
                  <td className="left">
                    <strong>{row.startDate}</strong>
                    {row.endDate !== row.startDate && (
                      <small style={{ display: "block", color: "#6e7e74" }}>
                        至 {row.endDate} · {row.days}天
                      </small>
                    )}
                  </td>
                  <td>
                    <div className="nr-cell-stack">
                      <strong>{fmtCny(row.metrics.payment.value)}</strong>
                      {showBaselineValues && props.context.previous && (
                        <span className="nr-cell-baseline">
                          上期 {fmtCny(row.comparisonValues.previous.payment)}
                        </span>
                      )}
                      {showBaselineValues && props.context.yearAgo && (
                        <span className="nr-cell-baseline">
                          同期 {fmtCny(row.comparisonValues.yearAgo.payment)}
                        </span>
                      )}
                    </div>
                  </td>
                  <td>{fmtInt(row.metrics.visitors.value)}</td>
                  <td>{fmtInt(row.metrics.customers.value)}</td>
                  <td>{formatOverviewMetric(row.metrics.conversion)}</td>
                  <td>{fmtUvValue(row.metrics.uvValue, row.metrics.payment, row.metrics.visitors)}</td>
                  <td>
                    <div className="nr-cell-stack">
                      <span>{fmtCny(row.metrics.spend.value)}</span>
                      {showBaselineValues && props.context.previous && (
                        <span className="nr-cell-baseline">
                          上期 {fmtCny(row.comparisonValues.previous.spend)}
                        </span>
                      )}
                    </div>
                  </td>
                  <td>{formatOverviewMetric(row.metrics.roas)}</td>
                  {props.context.previous && (
                    <td>
                      <NetshopDeltaPill
                        value={row.comparisons.payment.previous.status === "available" ? row.comparisons.payment.previous.value : null}
                      />
                    </td>
                  )}
                  {props.context.yearAgo && (
                    <td>
                      <NetshopDeltaPill
                        value={row.comparisons.payment.yearAgo.status === "available" ? row.comparisons.payment.yearAgo.value : null}
                      />
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
