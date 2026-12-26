"use client";

import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import "./redesign.css";

export function NetshopDeltaPill({
  label,
  value,
  kind = "ratio",
  title,
}: {
  label?: string;
  value: number | null | undefined;
  kind?: "ratio" | "points";
  title?: string;
}) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return (
      <span className="nr-delta" data-dir="flat" title={title}>
        {label ? `${label} ` : ""}—
      </span>
    );
  }
  const dir = value > 0 ? "up" : value < 0 ? "down" : "flat";
  const arrow = value > 0 ? "↑" : value < 0 ? "↓" : "";
  const formatted =
    kind === "points"
      ? `${Math.abs(value).toFixed(2)}pp`
      : `${Math.abs(value * 100).toFixed(1)}%`;
  return (
    <span className="nr-delta" data-dir={dir} title={title}>
      {label ? `${label} ` : ""}
      {arrow}
      {value > 0 ? "+" : value < 0 ? "-" : ""}
      {formatted}
    </span>
  );
}

export function NetshopScopePopover({
  label = "平台口径",
  title = "纯平台数据口径与来源覆盖",
  children,
}: {
  label?: string;
  title?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!wrapRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div className="nr-popover-wrap" ref={wrapRef}>
      <button
        type="button"
        className="nr-popover-trigger"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <span aria-hidden="true">🛡</span>
        {label}
      </button>
      {open && (
        <div className="nr-popover-panel" role="dialog" aria-label={title}>
          <div className="nr-popover-head">
            <strong>{title}</strong>
            <button
              type="button"
              className="nr-popover-close"
              aria-label="关闭口径说明"
              onClick={() => setOpen(false)}
            >
              ×
            </button>
          </div>
          {children}
        </div>
      )}
    </div>
  );
}

export function NetshopSlideDrawer({
  open,
  title,
  subtitle,
  onClose,
  footer,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  footer?: ReactNode;
  children: ReactNode;
}) {
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      className="nr-drawer-backdrop"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <aside className="nr-drawer" role="dialog" aria-modal="true" aria-label={title}>
        <header className="nr-drawer-head">
          <div>
            <h3>{title}</h3>
            {subtitle && <p>{subtitle}</p>}
          </div>
          <button
            type="button"
            className="nr-popover-close"
            aria-label="关闭抽屉"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <div className="nr-drawer-body">{children}</div>
        {footer && <footer className="nr-drawer-foot">{footer}</footer>}
      </aside>
    </div>
  );
}

function shouldShowXTick(index: number, total: number, step: number): boolean {
  if (total <= 1) return true;
  if (index === total - 1) return true;
  if (index % step !== 0) return false;
  return total - 1 - index >= Math.max(1, Math.ceil(step * 0.65));
}

function buildSegmentedPath(
  values: Array<number | null | undefined>,
  xAt: (index: number) => number,
  yAt: (value: number) => number,
): string {
  const parts: string[] = [];
  let connected = false;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v === null || v === undefined || !Number.isFinite(v)) {
      connected = false;
      continue;
    }
    parts.push(`${connected ? "L" : "M"}${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`);
    connected = true;
  }
  return parts.join(" ");
}

export function NetshopSparkline({
  values,
  color = "#396149",
  width = 72,
  height = 24,
  label = "近期趋势",
}: {
  values: Array<number | null>;
  color?: string;
  width?: number;
  height?: number;
  label?: string;
}) {
  const valid = values.filter((v): v is number => v !== null && Number.isFinite(v));
  if (valid.length < 2) return null;
  const min = Math.min(...valid);
  const max = Math.max(...valid);
  const span = max - min || 1;
  const padX = 2;
  const padY = 3;
  const innerW = width - padX * 2;
  const innerH = height - padY * 2;
  const d = buildSegmentedPath(
    values,
    (i) => padX + (values.length <= 1 ? innerW / 2 : (i / (values.length - 1)) * innerW),
    (v) => padY + innerH - ((v - min) / span) * innerH,
  );

  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={label}
      style={{ flexShrink: 0, overflow: "visible" }}
    >
      <path d={d} fill="none" stroke={color} strokeWidth={1.75} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export type NetshopChartPoint = {
  key: string;
  label: string;
  shortLabel: string;
  primary: number | null;
  secondary?: number | null;
  baseline?: number | null;
  baselineDate?: string | null;
  note?: string;
};

export function NetshopDualAxisChart({
  mode = "bar-line",
  points,
  primaryLabel,
  secondaryLabel,
  baselineLabel,
  primaryColor = "#396149",
  secondaryColor = "#d48a29",
  formatPrimary,
  formatPrimaryAxis,
  formatSecondary,
  formatSecondaryAxis,
  height = 248,
  emptyText = "当前范围暂无可绘制的完整序列；缺日保持空态，不补零。",
  onSelectPoint,
}: {
  mode?: "bar-line" | "area";
  points: NetshopChartPoint[];
  primaryLabel: string;
  secondaryLabel?: string;
  baselineLabel?: string;
  primaryColor?: string;
  secondaryColor?: string;
  formatPrimary: (value: number | null) => string;
  formatPrimaryAxis?: (value: number) => string;
  formatSecondary?: (value: number | null) => string;
  formatSecondaryAxis?: (value: number) => string;
  height?: number;
  emptyText?: string;
  onSelectPoint?: (point: NetshopChartPoint, index: number) => void;
}) {
  const gradId = useId().replace(/:/g, "");
  const [stageEl, setStageEl] = useState<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(680);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const [pinnedIndex, setPinnedIndex] = useState<number | null>(null);

  useEffect(() => {
    if (!stageEl) return;
    const update = () => {
      const next = Math.max(320, Math.floor(stageEl.clientWidth));
      setWidth((prev) => (prev === next ? prev : next));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(stageEl);
    return () => ro.disconnect();
  }, [stageEl]);

  const hasPrimary = useMemo(
    () => points.some((p) => p.primary !== null && Number.isFinite(p.primary)),
    [points],
  );
  const hasSecondary = useMemo(
    () => mode === "bar-line" && Boolean(secondaryLabel) && points.some((p) => p.secondary !== null && p.secondary !== undefined && Number.isFinite(p.secondary)),
    [mode, points, secondaryLabel],
  );
  const hasBaseline = useMemo(
    () => Boolean(baselineLabel) && points.some((p) => p.baseline !== null && p.baseline !== undefined && Number.isFinite(p.baseline)),
    [baselineLabel, points],
  );

  if (!points.length || (!hasPrimary && !hasSecondary)) {
    return <div className="nr-empty-box">{emptyText}</div>;
  }

  const activeIdx =
    pinnedIndex !== null && pinnedIndex < points.length
      ? pinnedIndex
      : hoverIndex !== null && hoverIndex < points.length
        ? hoverIndex
        : null;
  const activePoint = activeIdx === null ? null : points[activeIdx];

  const padLeft = 56;
  const padRight = hasSecondary ? 54 : 18;
  const padTop = 18;
  const padBottom = 30;
  const plotW = Math.max(120, width - padLeft - padRight);
  const plotH = Math.max(120, height - padTop - padBottom);

  const primaryValues = [
    ...points.map((p) => p.primary),
    ...(hasBaseline ? points.map((p) => p.baseline ?? null) : []),
  ].filter((v): v is number => v !== null && Number.isFinite(v));
  const primaryMax = Math.max(1e-6, ...primaryValues.map((v) => Math.max(0, v))) * 1.12;

  const secondaryValues = hasSecondary
    ? points.map((p) => p.secondary ?? null).filter((v): v is number => v !== null && Number.isFinite(v))
    : [];
  const secondaryMax = Math.max(1e-6, ...secondaryValues.map((v) => Math.max(0, v))) * 1.15;

  const slotW = plotW / Math.max(1, points.length);
  const cx = (i: number) =>
    mode === "bar-line"
      ? padLeft + slotW * i + slotW / 2
      : points.length <= 1
        ? padLeft + plotW / 2
        : padLeft + (i / (points.length - 1)) * plotW;

  const yPrimary = (v: number) => padTop + plotH - (Math.max(0, v) / primaryMax) * plotH;
  const ySecondary = (v: number) => padTop + plotH - (Math.max(0, v) / secondaryMax) * plotH;

  const buildLinePath = (getter: (p: NetshopChartPoint) => number | null | undefined, yFn: (v: number) => number) =>
    buildSegmentedPath(points.map(getter), cx, yFn);

  const buildAreaPath = () => {
    const segments: string[] = [];
    let current: Array<{ x: number; y: number }> = [];
    const flush = () => {
      if (current.length >= 2) {
        const top = current.map((pt, idx) => `${idx === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
        const last = current[current.length - 1];
        const first = current[0];
        segments.push(`${top} L${last.x.toFixed(1)},${(padTop + plotH).toFixed(1)} L${first.x.toFixed(1)},${(padTop + plotH).toFixed(1)} Z`);
      }
      current = [];
    };
    points.forEach((p, i) => {
      if (p.primary === null || !Number.isFinite(p.primary)) {
        flush();
      } else {
        current.push({ x: cx(i), y: yPrimary(p.primary) });
      }
    });
    flush();
    return segments.join(" ");
  };

  const barW = Math.max(5, Math.min(28, slotW * 0.52));
  const xStep = Math.max(1, Math.ceil(points.length / Math.max(4, Math.floor(plotW / 76))));
  const gridTicks = [0, 1, 2, 3];
  const tooltipOnLeft = activeIdx !== null && cx(activeIdx) > padLeft + plotW * 0.56;

  return (
    <div className="nr-chart-shell">
      <div className="nr-chart-legend">
        <span className="nr-chart-legend-item">
          {mode === "bar-line" ? (
            <i className="nr-legend-bar" style={{ background: primaryColor }} />
          ) : (
            <i className="nr-legend-line" style={{ background: primaryColor }} />
          )}
          {primaryLabel}
        </span>
        {hasSecondary && secondaryLabel && (
          <span className="nr-chart-legend-item">
            <i className="nr-legend-line" style={{ background: secondaryColor }} />
            {secondaryLabel}
          </span>
        )}
        {hasBaseline && baselineLabel && (
          <span className="nr-chart-legend-item">
            <i className="nr-legend-dashed" />
            {baselineLabel}
          </span>
        )}
      </div>

      <div
        className="nr-chart-stage"
        ref={setStageEl}
        onPointerLeave={() => setHoverIndex(null)}
      >
        <svg
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`${primaryLabel}${secondaryLabel ? `与${secondaryLabel}` : ""}趋势图`}
        >
          <defs>
            <linearGradient id={`nr-bar-${gradId}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={primaryColor} stopOpacity="0.88" />
              <stop offset="100%" stopColor={primaryColor} stopOpacity="0.52" />
            </linearGradient>
            <linearGradient id={`nr-area-${gradId}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={primaryColor} stopOpacity="0.18" />
              <stop offset="100%" stopColor={primaryColor} stopOpacity="0.01" />
            </linearGradient>
          </defs>

          {/* Horizontal grid & axes */}
          {gridTicks.map((t) => {
            const ratio = 1 - t / 3;
            const y = padTop + (plotH * t) / 3;
            return (
              <g key={t}>
                <line
                  x1={padLeft}
                  x2={width - padRight}
                  y1={y}
                  y2={y}
                  stroke="#e8eeea"
                  strokeDasharray={t === 3 ? undefined : "3 3"}
                />
                {hasPrimary && (
                  <text x={padLeft - 8} y={y + 4} textAnchor="end">
                    {formatPrimaryAxis ? formatPrimaryAxis(primaryMax * ratio) : formatPrimary(primaryMax * ratio)}
                  </text>
                )}
                {hasSecondary && (
                  <text x={width - padRight + 8} y={y + 4} textAnchor="start">
                    {formatSecondaryAxis
                      ? formatSecondaryAxis(secondaryMax * ratio)
                      : formatSecondary
                        ? formatSecondary(secondaryMax * ratio)
                        : (secondaryMax * ratio).toFixed(1)}
                  </text>
                )}
              </g>
            );
          })}

          {/* Baseline dashed line */}
          {hasBaseline && (
            <path
              d={buildLinePath((p) => p.baseline, yPrimary)}
              fill="none"
              stroke="#93a39a"
              strokeWidth={1.6}
              strokeDasharray="5 4"
            />
          )}

          {/* Primary bars or area+line */}
          {mode === "bar-line" ? (
            points.map((p, i) => {
              if (p.primary === null || !Number.isFinite(p.primary)) return null;
              const y = yPrimary(p.primary);
              const h = Math.max(2, padTop + plotH - y);
              const isActive = activeIdx === i;
              return (
                <rect
                  key={p.key}
                  x={cx(i) - barW / 2}
                  y={y}
                  width={barW}
                  height={h}
                  rx={3}
                  fill={isActive ? primaryColor : `url(#nr-bar-${gradId})`}
                  opacity={activeIdx !== null && !isActive ? 0.52 : 1}
                />
              );
            })
          ) : (
            <>
              <path d={buildAreaPath()} fill={`url(#nr-area-${gradId})`} />
              <path
                d={buildLinePath((p) => p.primary, yPrimary)}
                fill="none"
                stroke={primaryColor}
                strokeWidth={2.2}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
              {points.length <= 35 &&
                points.map((p, i) =>
                  p.primary !== null && Number.isFinite(p.primary) ? (
                    <circle
                      key={p.key}
                      cx={cx(i)}
                      cy={yPrimary(p.primary)}
                      r={activeIdx === i ? 4.5 : 2.6}
                      fill="#ffffff"
                      stroke={primaryColor}
                      strokeWidth={2}
                    />
                  ) : null,
                )}
            </>
          )}

          {/* Secondary line (dual-axis) */}
          {hasSecondary && (
            <>
              <path
                d={buildLinePath((p) => p.secondary, ySecondary)}
                fill="none"
                stroke={secondaryColor}
                strokeWidth={2.2}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
              {points.length <= 45 &&
                points.map((p, i) =>
                  p.secondary !== null && p.secondary !== undefined && Number.isFinite(p.secondary) ? (
                    <circle
                      key={`${p.key}-s`}
                      cx={cx(i)}
                      cy={ySecondary(p.secondary)}
                      r={activeIdx === i ? 4.5 : 2.8}
                      fill="#ffffff"
                      stroke={secondaryColor}
                      strokeWidth={2}
                    />
                  ) : null,
                )}
            </>
          )}

          {/* Hover crosshair */}
          {activeIdx !== null && (
            <line
              x1={cx(activeIdx)}
              x2={cx(activeIdx)}
              y1={padTop}
              y2={padTop + plotH}
              stroke="#9eb0a5"
              strokeWidth={1}
              strokeDasharray="3 3"
            />
          )}

          {/* X-axis labels */}
          {points.map((p, i) =>
            shouldShowXTick(i, points.length, xStep) ? (
              <text key={`x-${p.key}`} x={cx(i)} y={height - 8} textAnchor="middle">
                {p.shortLabel}
              </text>
            ) : null,
          )}

          {/* Interactive hit targets */}
          {points.map((p, i) => (
            <rect
              key={`hit-${p.key}`}
              x={padLeft + i * slotW}
              y={padTop}
              width={Math.max(4, slotW)}
              height={plotH}
              fill="transparent"
              style={{ cursor: "pointer" }}
              onPointerEnter={() => setHoverIndex(i)}
              onClick={() => {
                setPinnedIndex((cur) => (cur === i ? null : i));
                onSelectPoint?.(p, i);
              }}
            />
          ))}
        </svg>

        {activePoint && (
          <div
            className="nr-chart-tooltip"
            style={tooltipOnLeft ? { left: padLeft + 10 } : { right: padRight + 10 }}
            role="status"
          >
            <div className="nr-chart-tooltip-title">
              {activePoint.label}
              {pinnedIndex !== null ? " · 已固定" : ""}
            </div>
            <div className="nr-chart-tooltip-row">
              <span>{primaryLabel}</span>
              <strong>{formatPrimary(activePoint.primary)}</strong>
            </div>
            {hasSecondary && secondaryLabel && (
              <div className="nr-chart-tooltip-row">
                <span>{secondaryLabel}</span>
                <strong>
                  {formatSecondary
                    ? formatSecondary(activePoint.secondary ?? null)
                    : activePoint.secondary ?? "—"}
                </strong>
              </div>
            )}
            {hasBaseline && baselineLabel && (
              <div className="nr-chart-tooltip-row">
                <span>
                  {baselineLabel}
                  {activePoint.baselineDate ? ` (${activePoint.baselineDate})` : ""}
                </span>
                <strong>{formatPrimary(activePoint.baseline ?? null)}</strong>
              </div>
            )}
            {activePoint.note && (
              <div style={{ fontSize: 11, color: "#6e7e74", marginTop: 2 }}>{activePoint.note}</div>
            )}
          </div>
        )}
      </div>

      <div className="nr-chart-foot">
        <span>悬停查看详情 · 点击柱/点可固定{onSelectPoint ? "并定位" : ""} · 缺日保持断点，不补零</span>
        {pinnedIndex !== null && (
          <button
            type="button"
            className="nr-btn-ghost"
            onClick={() => setPinnedIndex(null)}
          >
            取消固定
          </button>
        )}
      </div>
    </div>
  );
}

export type NetshopHBarItem = {
  key: string;
  label: string;
  sublabel?: string;
  value: number;
  primaryText: string;
  secondaryText?: string;
  tone?: "brand" | "amber" | "up" | "down";
  onClick?: () => void;
};

export function NetshopHorizontalBars({
  items,
  emptyText = "当前范围暂无明细数据",
}: {
  items: NetshopHBarItem[];
  emptyText?: string;
}) {
  if (!items.length) return <div className="nr-empty-box">{emptyText}</div>;
  const maxVal = Math.max(1e-6, ...items.map((item) => Math.abs(item.value)));

  return (
    <div className="nr-hbar-list">
      {items.map((item) => {
        const pct = Math.min(100, Math.max(3, (Math.abs(item.value) / maxVal) * 100));
        const fillCls =
          item.tone && item.tone !== "brand" ? `nr-hbar-fill ${item.tone}` : "nr-hbar-fill";
        return (
          <div
            key={item.key}
            className={`nr-hbar-row${item.onClick ? " clickable" : ""}`}
            onClick={item.onClick}
            role={item.onClick ? "button" : undefined}
            tabIndex={item.onClick ? 0 : undefined}
            onKeyDown={
              item.onClick
                ? (event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      item.onClick?.();
                    }
                  }
                : undefined
            }
          >
            <span className={fillCls} style={{ width: `${pct.toFixed(1)}%` }} aria-hidden="true" />
            <div className="nr-hbar-label">
              <strong title={item.label}>{item.label}</strong>
              {item.sublabel && <small>{item.sublabel}</small>}
            </div>
            <div className="nr-hbar-metrics">
              <span className="nr-hbar-primary">{item.primaryText}</span>
              {item.secondaryText && <span className="nr-hbar-secondary">{item.secondaryText}</span>}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export const NETSHOP_SERIES_PALETTE = ["#396149", "#d48a29", "#2d8a7e", "#7c6bb8", "#4b7399", "#c84b58"] as const;

export type NetshopShareSegment = {
  key: string;
  label: string;
  value: number;
  amountText: string;
  color?: string;
  onClick?: () => void;
};

export function NetshopStackedShareBar({
  segments,
  emptyText = "当前范围暂无构成占比数据",
}: {
  segments: NetshopShareSegment[];
  emptyText?: string;
}) {
  const valid = segments.filter((s) => Number.isFinite(s.value) && s.value > 0);
  const total = valid.reduce((acc, s) => acc + s.value, 0);
  if (!valid.length || total <= 0) return <div className="nr-empty-box">{emptyText}</div>;

  return (
    <div className="nr-sharebar-wrap">
      <div className="nr-sharebar-track" role="img" aria-label="渠道与对象成交占比构成条">
        {valid.map((seg, idx) => {
          const pct = (seg.value / total) * 100;
          const color = seg.color ?? NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
          return (
            <div
              key={seg.key}
              className="nr-sharebar-seg"
              style={{ width: `${pct.toFixed(2)}%`, background: color }}
              title={`${seg.label}：${seg.amountText}（${pct.toFixed(1)}%）`}
              onClick={seg.onClick}
            >
              {pct >= 14 ? `${seg.label} ${pct.toFixed(1)}%` : pct >= 7 ? `${pct.toFixed(0)}%` : ""}
            </div>
          );
        })}
      </div>
      <div className="nr-sharebar-legend">
        {valid.map((seg, idx) => {
          const pct = (seg.value / total) * 100;
          const color = seg.color ?? NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
          return (
            <span className="nr-sharebar-item" key={seg.key}>
              <i className="nr-sharebar-dot" style={{ background: color }} />
              <span>{seg.label}</span>
              <strong>{seg.amountText}</strong>
              <span style={{ color: "#6e7e74" }}>({pct.toFixed(1)}%)</span>
            </span>
          );
        })}
      </div>
    </div>
  );
}

export type NetshopMultiSeriesItem = {
  key: string;
  label: string;
  color?: string;
  dashed?: boolean;
  points: Array<{ label: string; value: number | null }>;
};

export function NetshopMultiSeriesChart({
  series,
  formatValue,
  formatAxis,
  height = 248,
  emptyText = "当前范围没有可绘制的多对象趋势。",
}: {
  series: NetshopMultiSeriesItem[];
  formatValue: (v: number | null) => string;
  formatAxis?: (v: number) => string;
  height?: number;
  emptyText?: string;
}) {
  const [stageEl, setStageEl] = useState<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(640);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  useEffect(() => {
    if (!stageEl) return;
    const update = () => {
      const next = Math.max(320, Math.floor(stageEl.clientWidth));
      setWidth((prev) => (prev === next ? prev : next));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(stageEl);
    return () => ro.disconnect();
  }, [stageEl]);

  const activeSeries = series.slice(0, 6);
  const allValues = activeSeries.flatMap((s) =>
    s.points.map((p) => p.value).filter((v): v is number => v !== null && Number.isFinite(v)),
  );
  const maxLen = Math.max(0, ...activeSeries.map((s) => s.points.length));

  if (!allValues.length || maxLen === 0) {
    return <div className="nr-empty-box">{emptyText}</div>;
  }

  const longest = activeSeries.reduce(
    (best, cur) => (cur.points.length > best.points.length ? cur : best),
    activeSeries[0],
  );
  const minVal = Math.min(0, ...allValues);
  const rawMax = Math.max(...allValues);
  const maxVal = rawMax === minVal ? minVal + 1 : rawMax * 1.1;

  const padLeft = 60;
  const padRight = 18;
  const padTop = 18;
  const padBottom = 30;
  const plotW = Math.max(120, width - padLeft - padRight);
  const plotH = Math.max(120, height - padTop - padBottom);
  const cx = (i: number) =>
    maxLen <= 1 ? padLeft + plotW / 2 : padLeft + (i / (maxLen - 1)) * plotW;
  const cy = (v: number) => padTop + plotH - ((v - minVal) / (maxVal - minVal)) * plotH;
  const slotW = plotW / Math.max(1, maxLen);
  const xStep = Math.max(1, Math.ceil(maxLen / Math.max(4, Math.floor(plotW / 76))));
  const tooltipOnLeft = hoverIdx !== null && cx(hoverIdx) > padLeft + plotW * 0.56;

  return (
    <div className="nr-chart-shell">
      <div className="nr-chart-legend">
        {activeSeries.map((item, idx) => {
          const color = item.color ?? NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
          return (
            <span className="nr-chart-legend-item" key={item.key}>
              {item.dashed ? (
                <i className="nr-legend-dashed" style={{ borderTopColor: color }} />
              ) : (
                <i className="nr-legend-line" style={{ background: color }} />
              )}
              {item.label}
            </span>
          );
        })}
      </div>

      <div className="nr-chart-stage" ref={setStageEl} onPointerLeave={() => setHoverIdx(null)}>
        <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label="多对象趋势对比图">
          {[0, 1, 2, 3].map((t) => {
            const val = maxVal - ((maxVal - minVal) * t) / 3;
            const y = padTop + (plotH * t) / 3;
            return (
              <g key={t}>
                <line
                  x1={padLeft}
                  x2={width - padRight}
                  y1={y}
                  y2={y}
                  stroke="#e8eeea"
                  strokeDasharray={t === 3 ? undefined : "3 3"}
                />
                <text x={padLeft - 8} y={y + 4} textAnchor="end">
                  {formatAxis ? formatAxis(val) : formatValue(val)}
                </text>
              </g>
            );
          })}

          {activeSeries.map((item, idx) => {
            const color = item.color ?? NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
            const d = buildSegmentedPath(
              item.points.map((p) => p.value),
              cx,
              cy,
            );
            return (
              <g key={item.key}>
                <path
                  d={d}
                  fill="none"
                  stroke={color}
                  strokeWidth={item.dashed ? 1.7 : 2.3}
                  strokeDasharray={item.dashed ? "5 4" : undefined}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
                {maxLen <= 35 &&
                  item.points.map((pt, i) =>
                    pt.value !== null && Number.isFinite(pt.value) ? (
                      <circle
                        key={`${item.key}-${i}`}
                        cx={cx(i)}
                        cy={cy(pt.value)}
                        r={hoverIdx === i ? 4.2 : 2.5}
                        fill="#ffffff"
                        stroke={color}
                        strokeWidth={2}
                      />
                    ) : null,
                  )}
              </g>
            );
          })}

          {hoverIdx !== null && (
            <line
              x1={cx(hoverIdx)}
              x2={cx(hoverIdx)}
              y1={padTop}
              y2={padTop + plotH}
              stroke="#9eb0a5"
              strokeWidth={1}
              strokeDasharray="3 3"
            />
          )}

          {longest.points.map((pt, i) =>
            shouldShowXTick(i, longest.points.length, xStep) ? (
              <text key={`x-${i}`} x={cx(i)} y={height - 8} textAnchor="middle">
                {pt.label.length > 5 ? pt.label.slice(5) : pt.label}
              </text>
            ) : null,
          )}

          {longest.points.map((pt, i) => (
            <rect
              key={`hit-${i}`}
              x={padLeft + i * slotW}
              y={padTop}
              width={Math.max(4, slotW)}
              height={plotH}
              fill="transparent"
              style={{ cursor: "crosshair" }}
              onPointerEnter={() => setHoverIdx(i)}
            />
          ))}
        </svg>

        {hoverIdx !== null && longest.points[hoverIdx] && (
          <div
            className="nr-chart-tooltip"
            style={tooltipOnLeft ? { left: padLeft + 10 } : { right: padRight + 10 }}
            role="status"
          >
            <div className="nr-chart-tooltip-title">{longest.points[hoverIdx].label}</div>
            {activeSeries.map((item, idx) => {
              const color = item.color ?? NETSHOP_SERIES_PALETTE[idx % NETSHOP_SERIES_PALETTE.length];
              const pt = item.points[hoverIdx];
              return (
                <div className="nr-chart-tooltip-row" key={item.key}>
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    <i className="nr-sharebar-dot" style={{ background: color }} />
                    {item.label}
                  </span>
                  <strong>{formatValue(pt?.value ?? null)}</strong>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="nr-chart-foot">
        <span>悬停对比各对象同桶数值 · 缺日保持断点不补零</span>
      </div>
    </div>
  );
}

export type NetshopScatterPoint = {
  key: string;
  title: string;
  subtitle: string;
  visitors: number;
  conversion: number;
  paymentCents: number;
  watch: boolean;
  onSelect: () => void;
};

export function NetshopQuadrantScatter({
  points,
  minVisitorsThreshold,
  maxConversionThreshold,
  height = 250,
  emptyText = "当前页暂无同时具备访客与转化率的商品样本。",
}: {
  points: NetshopScatterPoint[];
  minVisitorsThreshold: number;
  maxConversionThreshold: number;
  height?: number;
  emptyText?: string;
}) {
  const [stageEl, setStageEl] = useState<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(520);
  const [hovered, setHovered] = useState<NetshopScatterPoint | null>(null);

  useEffect(() => {
    if (!stageEl) return;
    const update = () => {
      const next = Math.max(300, Math.floor(stageEl.clientWidth));
      setWidth((prev) => (prev === next ? prev : next));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(stageEl);
    return () => ro.disconnect();
  }, [stageEl]);

  if (!points.length) return <div className="nr-empty-box">{emptyText}</div>;

  const padLeft = 48;
  const padRight = 22;
  const padTop = 22;
  const padBottom = 32;
  const plotW = Math.max(140, width - padLeft - padRight);
  const plotH = Math.max(120, height - padTop - padBottom);

  const maxX = Math.max(minVisitorsThreshold * 1.4, ...points.map((p) => p.visitors)) * 1.08;
  const maxY = Math.max(maxConversionThreshold * 1.8, ...points.map((p) => p.conversion), 0.01) * 1.1;
  const maxPay = Math.max(1, ...points.map((p) => Math.max(0, p.paymentCents)));

  const xPos = (v: number) => padLeft + (Math.max(0, v) / maxX) * plotW;
  const yPos = (v: number) => padTop + plotH - (Math.max(0, v) / maxY) * plotH;
  const radius = (cents: number) => 5 + Math.sqrt(Math.max(0, cents) / maxPay) * 11;

  const refX = xPos(Math.min(maxX, minVisitorsThreshold));
  const refY = yPos(Math.min(maxY, maxConversionThreshold));

  return (
    <div className="nr-chart-shell">
      <div className="nr-chart-legend">
        <span className="nr-chart-legend-item">
          <i className="nr-sharebar-dot" style={{ background: "#396149" }} />
          常规 / 主力款
        </span>
        <span className="nr-chart-legend-item">
          <i className="nr-sharebar-dot" style={{ background: "#d48a29" }} />
          高访客低转化关注（访客 ≥ {minVisitorsThreshold} 且转化 &lt; {(maxConversionThreshold * 100).toFixed(1)}%）
        </span>
        <span className="nr-chart-legend-item" style={{ color: "#6e7e74" }}>
          点大小 = 成交金额
        </span>
      </div>

      <div className="nr-chart-stage" ref={setStageEl} onPointerLeave={() => setHovered(null)}>
        <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label="流量与转化四象限散点图">
          {/* Quadrant subtle background for watch zone (high traffic, low conversion) */}
          <rect
            x={refX}
            y={refY}
            width={Math.max(0, padLeft + plotW - refX)}
            height={Math.max(0, padTop + plotH - refY)}
            fill="rgba(212, 138, 41, 0.07)"
          />
          <rect
            x={refX}
            y={padTop}
            width={Math.max(0, padLeft + plotW - refX)}
            height={Math.max(0, refY - padTop)}
            fill="rgba(57, 97, 73, 0.05)"
          />

          {/* Grid & axes */}
          <line x1={padLeft} x2={padLeft + plotW} y1={padTop + plotH} y2={padTop + plotH} stroke="#d5dfd9" />
          <line x1={padLeft} x2={padLeft} y1={padTop} y2={padTop + plotH} stroke="#d5dfd9" />

          {/* Threshold reference lines */}
          <line x1={refX} x2={refX} y1={padTop} y2={padTop + plotH} stroke="#b6c6bc" strokeDasharray="4 3" />
          <line x1={padLeft} x2={padLeft + plotW} y1={refY} y2={refY} stroke="#b6c6bc" strokeDasharray="4 3" />

          {/* Quadrant labels */}
          <text x={padLeft + plotW - 6} y={padTop + 13} textAnchor="end" style={{ fontSize: 10, fill: "#396149", fontWeight: 600 }}>
            高流高转 · 主力
          </text>
          <text x={padLeft + plotW - 6} y={padTop + plotH - 6} textAnchor="end" style={{ fontSize: 10, fill: "#a45f12", fontWeight: 600 }}>
            高流低转 · 待优化
          </text>
          <text x={padLeft + 6} y={padTop + 13} textAnchor="start" style={{ fontSize: 10, fill: "#6e7e74" }}>
            低流高转 · 潜力
          </text>

          {/* Axis ticks */}
          {[0, 0.5, 1].map((t) => (
            <g key={`y-${t}`}>
              <text x={padLeft - 6} y={yPos(maxY * t) + 4} textAnchor="end">
                {(maxY * t * 100).toFixed(1)}%
              </text>
            </g>
          ))}
          <text x={padLeft} y={height - 8} textAnchor="start">0 访客</text>
          <text x={padLeft + plotW} y={height - 8} textAnchor="end">
            {Math.round(maxX).toLocaleString("zh-CN")} 访客
          </text>

          {/* Bubbles */}
          {points.map((pt) => {
            const isHover = hovered?.key === pt.key;
            const fill = pt.watch ? "#d48a29" : "#396149";
            return (
              <circle
                key={pt.key}
                cx={xPos(pt.visitors)}
                cy={yPos(pt.conversion)}
                r={radius(pt.paymentCents)}
                fill={fill}
                fillOpacity={isHover ? 0.92 : 0.68}
                stroke={isHover ? "#1e2e24" : "#ffffff"}
                strokeWidth={isHover ? 2 : 1.2}
                style={{ cursor: "pointer" }}
                role="button"
                tabIndex={0}
                aria-label={`${pt.title}，访客 ${pt.visitors}，转化率 ${(pt.conversion * 100).toFixed(2)}%`}
                onPointerEnter={() => setHovered(pt)}
                onClick={pt.onSelect}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    pt.onSelect();
                  }
                }}
              />
            );
          })}
        </svg>

        {hovered && (
          <div className="nr-chart-tooltip" style={{ right: 10, top: 8 }} role="status">
            <div className="nr-chart-tooltip-title" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {hovered.title}
            </div>
            <div style={{ fontSize: 11, color: "#6e7e74" }}>{hovered.subtitle}</div>
            <div className="nr-chart-tooltip-row">
              <span>成交金额</span>
              <strong>¥{(hovered.paymentCents / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</strong>
            </div>
            <div className="nr-chart-tooltip-row">
              <span>访客累计</span>
              <strong>{hovered.visitors.toLocaleString("zh-CN")}</strong>
            </div>
            <div className="nr-chart-tooltip-row">
              <span>累计转化率</span>
              <strong>{(hovered.conversion * 100).toFixed(2)}%</strong>
            </div>
          </div>
        )}
      </div>

      <div className="nr-chart-foot">
        <span>当前页有效样本 {points.length} 款 · 点击气泡查看单品详情</span>
      </div>
    </div>
  );
}
