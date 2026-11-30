"use client";

import type { ReactNode } from "react";

export function SkeletonBlock({
  className = "",
  width,
  height,
}: {
  className?: string;
  width?: string | number;
  height?: string | number;
}) {
  return (
    <span
      className={`ui-skeleton-block ${className}`.trim()}
      style={{ width, height }}
      aria-hidden="true"
    />
  );
}

/** 通用数据模块同构骨架屏：含 4 张 KPI 卡片 + 图表/表格骨架，避免矮白框与大幅高度跳变。 */
export function DashboardGridSkeleton({
  title,
  note,
  kpiCount = 4,
  tableRows = 6,
  showChart = true,
  children,
}: {
  title: string;
  note?: string;
  kpiCount?: number;
  tableRows?: number;
  showChart?: boolean;
  children?: ReactNode;
}) {
  return (
    <section
      className="ui-skeleton-shell"
      role="status"
      aria-live="polite"
      aria-atomic="true"
      aria-busy="true"
    >
      <div className="ui-skeleton-banner">
        <span className="state-spinner ui-skeleton-spinner" aria-hidden="true" />
        <div className="ui-skeleton-banner-copy">
          <strong>{title}</strong>
          {note ? <p>{note}</p> : children ? <p>{children}</p> : null}
        </div>
      </div>

      {kpiCount > 0 && (
        <div className="ui-skeleton-kpi-grid" aria-hidden="true">
          {Array.from({ length: kpiCount }).map((_, index) => (
            <div key={index} className="ui-skeleton-card">
              <SkeletonBlock width="42%" height={13} />
              <SkeletonBlock width="68%" height={28} />
              <SkeletonBlock width="54%" height={12} />
            </div>
          ))}
        </div>
      )}

      {showChart && (
        <div className="ui-skeleton-split" aria-hidden="true">
          <div className="ui-skeleton-card ui-skeleton-panel">
            <SkeletonBlock width="28%" height={16} />
            <div className="ui-skeleton-bars">
              {[42, 68, 55, 82, 61, 74, 90, 58, 70, 64].map((pct, index) => (
                <span key={index} className="ui-skeleton-bar" style={{ height: `${pct}%` }} />
              ))}
            </div>
          </div>
          <div className="ui-skeleton-card ui-skeleton-panel">
            <SkeletonBlock width="34%" height={16} />
            <div className="ui-skeleton-list">
              {Array.from({ length: 5 }).map((_, index) => (
                <div key={index} className="ui-skeleton-list-row">
                  <SkeletonBlock width="32%" height={13} />
                  <SkeletonBlock width="24%" height={13} />
                  <SkeletonBlock width="18%" height={13} />
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {tableRows > 0 && (
        <div className="ui-skeleton-card ui-skeleton-table" aria-hidden="true">
          <div className="ui-skeleton-table-head">
            <SkeletonBlock width="18%" height={14} />
            <SkeletonBlock width="14%" height={14} />
            <SkeletonBlock width="14%" height={14} />
            <SkeletonBlock width="14%" height={14} />
            <SkeletonBlock width="12%" height={14} />
          </div>
          {Array.from({ length: tableRows }).map((_, index) => (
            <div key={index} className="ui-skeleton-table-row">
              <SkeletonBlock width={`${24 + (index % 3) * 6}%`} height={14} />
              <SkeletonBlock width="12%" height={14} />
              <SkeletonBlock width="14%" height={14} />
              <SkeletonBlock width="12%" height={14} />
              <SkeletonBlock width="10%" height={14} />
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

/** BI 驾驶舱专属 8 卡片同构骨架屏，与真实网格高度和节奏对齐。 */
export function BiCockpitSkeleton({
  stageText = "正在并行读取 ERP 销售、经营目标、库存健康、运营待办与网店流量…",
}: {
  stageText?: string;
}) {
  return (
    <section className="ui-skeleton-shell ui-skeleton-bi" role="status" aria-live="polite" aria-busy="true">
      <div className="ui-skeleton-banner">
        <span className="state-spinner ui-skeleton-spinner" aria-hidden="true" />
        <div className="ui-skeleton-banner-copy">
          <strong>正在读取经营驾驶舱</strong>
          <p>{stageText}</p>
        </div>
      </div>

      <div className="ui-skeleton-bi-grid" aria-hidden="true">
        <div className="ui-skeleton-card ui-skeleton-bi-wide">
          <SkeletonBlock width="22%" height={16} />
          <div className="ui-skeleton-bi-goals">
            {[0, 1].map((idx) => (
              <div key={idx} className="ui-skeleton-bi-sub">
                <SkeletonBlock width="38%" height={14} />
                <SkeletonBlock width="58%" height={24} />
                <SkeletonBlock width="100%" height={8} />
              </div>
            ))}
          </div>
        </div>

        <div className="ui-skeleton-card">
          <SkeletonBlock width="36%" height={16} />
          <div className="ui-skeleton-bi-pills">
            {Array.from({ length: 6 }).map((_, idx) => (
              <SkeletonBlock key={idx} width="100%" height={42} />
            ))}
          </div>
        </div>

        <div className="ui-skeleton-card ui-skeleton-bi-wide">
          <SkeletonBlock width="24%" height={16} />
          <div className="ui-skeleton-bi-metrics">
            {Array.from({ length: 5 }).map((_, idx) => (
              <div key={idx} className="ui-skeleton-bi-sub">
                <SkeletonBlock width="60%" height={12} />
                <SkeletonBlock width="80%" height={22} />
              </div>
            ))}
          </div>
          <div className="ui-skeleton-bars ui-skeleton-bars-compact">
            {[38, 62, 54, 78, 66, 86, 72, 60, 81, 68, 74, 56].map((pct, idx) => (
              <span key={idx} className="ui-skeleton-bar" style={{ height: `${pct}%` }} />
            ))}
          </div>
        </div>

        <div className="ui-skeleton-card">
          <SkeletonBlock width="46%" height={16} />
          <div className="ui-skeleton-list">
            {Array.from({ length: 5 }).map((_, idx) => (
              <div key={idx} className="ui-skeleton-list-row">
                <SkeletonBlock width="44%" height={13} />
                <SkeletonBlock width="24%" height={13} />
                <SkeletonBlock width="18%" height={13} />
              </div>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
}

/** 局部 KPI 卡片组骨架：用于汇总区独立加载时原地固定高度占位。 */
export function SectionKpiSkeleton({
  count = 4,
  title,
}: {
  count?: number;
  title?: string;
}) {
  return (
    <section className="ui-skeleton-inline" role="status" aria-live="polite" aria-busy="true">
      {title && (
        <div className="ui-skeleton-inline-head">
          <span className="state-spinner ui-skeleton-spinner" aria-hidden="true" />
          <strong>{title}</strong>
        </div>
      )}
      <div className="ui-skeleton-kpi-grid" aria-hidden="true">
        {Array.from({ length: count }).map((_, index) => (
          <div key={index} className="ui-skeleton-card">
            <SkeletonBlock width="46%" height={13} />
            <SkeletonBlock width="66%" height={26} />
            <SkeletonBlock width="52%" height={12} />
          </div>
        ))}
      </div>
    </section>
  );
}

/** 局部表格区骨架：用于大明细表晚于顶部汇总区到达时的原地占位。 */
export function SectionTableSkeleton({
  rows = 6,
  title = "正在读取明细数据…",
  note = "上方汇总结果已可用，当前明细表独立加载中。",
}: {
  rows?: number;
  title?: string;
  note?: string;
}) {
  return (
    <section className="ui-skeleton-card ui-skeleton-table ui-skeleton-inline" role="status" aria-live="polite" aria-busy="true">
      <div className="ui-skeleton-inline-head">
        <span className="state-spinner ui-skeleton-spinner" aria-hidden="true" />
        <div className="ui-skeleton-banner-copy">
          <strong>{title}</strong>
          <p>{note}</p>
        </div>
      </div>
      <div className="ui-skeleton-table-head" aria-hidden="true">
        <SkeletonBlock width="20%" height={14} />
        <SkeletonBlock width="14%" height={14} />
        <SkeletonBlock width="14%" height={14} />
        <SkeletonBlock width="14%" height={14} />
        <SkeletonBlock width="12%" height={14} />
      </div>
      {Array.from({ length: rows }).map((_, index) => (
        <div key={index} className="ui-skeleton-table-row" aria-hidden="true">
          <SkeletonBlock width={`${24 + (index % 3) * 6}%`} height={14} />
          <SkeletonBlock width="13%" height={14} />
          <SkeletonBlock width="14%" height={14} />
          <SkeletonBlock width="12%" height={14} />
          <SkeletonBlock width="10%" height={14} />
        </div>
      ))}
    </section>
  );
}

/** BI 网店流量卡片专属局部骨架：避免加载时显示空白文字占位。 */
export function SectionFlowSkeleton() {
  return (
    <div className="ui-skeleton-flow" role="status" aria-live="polite" aria-busy="true">
      <div className="ui-skeleton-kpi-grid" aria-hidden="true">
        {Array.from({ length: 4 }).map((_, index) => (
          <div key={index} className="ui-skeleton-bi-sub">
            <SkeletonBlock width="48%" height={12} />
            <SkeletonBlock width="72%" height={24} />
            <SkeletonBlock width="58%" height={11} />
          </div>
        ))}
      </div>
      <div className="ui-skeleton-list" aria-hidden="true">
        {Array.from({ length: 4 }).map((_, index) => (
          <div key={index} className="ui-skeleton-list-row">
            <SkeletonBlock width="34%" height={13} />
            <SkeletonBlock width="16%" height={13} />
            <SkeletonBlock width="16%" height={13} />
            <SkeletonBlock width="14%" height={13} />
          </div>
        ))}
      </div>
    </div>
  );
}
