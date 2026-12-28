"use client";

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import Dialog from "../dialog";
import "./analytics-redesign.css";

export function formatAxisMoneyCents(cents: number, referenceMaxAbsCents?: number): string {
  const ref = Math.max(Math.abs(cents), Math.abs(referenceMaxAbsCents ?? 0));
  if (ref >= 10_000_000) {
    return `${(cents / 1_000_000).toFixed(0)}万`;
  }
  if (ref >= 1_000_000) {
    return `${(cents / 1_000_000).toFixed(1)}万`;
  }
  return `${Math.round(cents / 100)}元`;
}

export function BulletGoalBar({
  label,
  actualText,
  targetText,
  completion,
  completionLabel,
  pace,
  paceLabel,
  deficitHint,
  tone = "brand",
  footerRight,
  notes,
}: {
  label: string;
  actualText: string;
  targetText: string;
  completion: number | null;
  completionLabel: string;
  pace: number | null;
  paceLabel?: string;
  deficitHint?: string | null;
  tone?: "brand" | "teal" | "danger";
  footerRight?: ReactNode;
  notes?: ReactNode;
}) {
  const fillPct = completion === null ? 0 : Math.max(0, Math.min(100, completion * 100));
  const pacePct = pace === null ? null : Math.max(0, Math.min(100, pace * 100));
  const hasDeficit = completion !== null && pacePct !== null && fillPct < pacePct;
  const fillClass =
    tone === "teal"
      ? "ar-bullet-fill ar-bullet-fill-teal"
      : tone === "danger"
        ? "ar-bullet-fill ar-bullet-fill-danger"
        : "ar-bullet-fill";

  return (
    <article className="ar-bullet-card">
      <div className="ar-bullet-head">
        <span className="ar-bullet-label">{label}</span>
        <strong className="ar-bullet-pct">{completionLabel}</strong>
      </div>
      <div className="ar-bullet-amounts">
        <strong>{actualText}</strong>
        <small>{targetText}</small>
      </div>
      <div className="ar-bullet-track" role="img" aria-label={`${label} ${completionLabel}`}>
        <div className={fillClass} style={{ width: `${fillPct.toFixed(1)}%` }} />
        {hasDeficit && pacePct !== null && (
          <div
            className="ar-bullet-deficit"
            style={{ left: `${fillPct.toFixed(1)}%`, width: `${Math.max(0.5, pacePct - fillPct).toFixed(1)}%` }}
            title={`滞后时间进度 ${(pacePct - fillPct).toFixed(1)} 个百分点`}
          />
        )}
        {pacePct !== null && (
          <div
            className={`ar-bullet-pace-pin${pacePct > 80 ? " ar-bullet-pace-pin-right" : pacePct < 18 ? " ar-bullet-pace-pin-left" : ""}`}
            style={{ left: `${pacePct.toFixed(1)}%` }}
            data-pace={paceLabel ?? `时间 ${pacePct.toFixed(1)}%`}
            title={paceLabel ?? `时间进度 ${pacePct.toFixed(1)}%`}
          />
        )}
      </div>
      <div className="ar-bullet-foot">
        {deficitHint ? (
          <span className={hasDeficit || tone === "danger" ? "ar-pace-warn" : "ar-pace-ok"}>{deficitHint}</span>
        ) : (
          <span />
        )}
        {footerRight}
      </div>
      {notes}
    </article>
  );
}

export type CompositionSegment = {
  key: string;
  label: string;
  value: number;
  shareRate: number;
  displayValue: string;
  subText?: string;
  color: string;
};

export function CompositionStackBar({
  segments,
  compact = false,
  showLegend = true,
  ariaLabel = "构成分布条",
}: {
  segments: CompositionSegment[];
  compact?: boolean;
  showLegend?: boolean;
  ariaLabel?: string;
}) {
  const positive = segments.filter((seg) => seg.shareRate > 0);
  return (
    <div className="ar-stack-wrap">
      <div className={`ar-stack-track${compact ? " compact" : ""}`} role="img" aria-label={ariaLabel}>
        {positive.map((seg) => {
          const pct = Math.max(0.5, Math.min(100, seg.shareRate * 100));
          return (
            <div
              key={seg.key}
              className="ar-stack-seg"
              style={{ width: `${pct.toFixed(2)}%`, background: seg.color }}
              title={`${seg.label}：${seg.displayValue}（${(seg.shareRate * 100).toFixed(1)}%${seg.subText ? ` · ${seg.subText}` : ""}）`}
            >
              {!compact && pct >= 15 ? `${seg.label} ${(seg.shareRate * 100).toFixed(1)}%` : null}
            </div>
          );
        })}
      </div>
      {showLegend && (
        <div className="ar-stack-legend">
          {segments.map((seg) => (
            <div className="ar-stack-legend-item" key={seg.key}>
              <span className="ar-stack-swatch" style={{ background: seg.color }} />
              <div>
                <small title={seg.label}>
                  {seg.label}
                  {seg.subText ? ` · ${seg.subText}` : ""}
                </small>
                <strong>{seg.displayValue}</strong>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export type QuadrantDatum = {
  key: string;
  label: string;
  subLabel?: string;
  xValue: number;
  yValue: number;
  sizeValue: number;
  xFormatted: string;
  yFormatted: string;
  sizeFormatted: string;
  status: "core" | "warn" | "steady";
  onClick?: () => void;
};

export function BcgQuadrantChart({
  items,
  yBenchmark,
  yBenchmarkLabel,
  ariaLabel = "渠道规模与大毛利率四象限图",
}: {
  items: QuadrantDatum[];
  yBenchmark: number;
  yBenchmarkLabel: string;
  xAxisUnitLabel?: string;
  ariaLabel?: string;
}) {
  const [hoveredKey, setHoveredKey] = useState<string | null>(null);
  const width = 640;
  const height = 274;
  const padL = 50;
  const padR = 24;
  const padT = 22;
  const padB = 38;
  const pw = width - padL - padR;
  const ph = height - padT - padB;

  if (!items.length) {
    return <div className="table-state">暂无可绘制四象限的数据。</div>;
  }

  const maxX = Math.max(1, ...items.map((item) => Math.max(0, item.xValue))) * 1.12;
  const xMedianValues = items.map((item) => Math.max(0, item.xValue)).sort((a, b) => a - b);
  const xBenchmark =
    xMedianValues.length > 0
      ? xMedianValues[Math.floor(xMedianValues.length / 2)] || maxX * 0.4
      : maxX * 0.4;

  const yVals = [...items.map((item) => item.yValue), yBenchmark];
  const rawMinY = Math.min(...yVals);
  const rawMaxY = Math.max(...yVals);
  const yPad = Math.max(0.04, (rawMaxY - rawMinY) * 0.2);
  const minY = Math.max(-0.5, rawMinY - yPad);
  const maxY = Math.min(1, rawMaxY + yPad);
  const ySpan = Math.max(0.05, maxY - minY);

  const mapX = (val: number) => padL + (Math.max(0, val) / maxX) * pw;
  const mapY = (val: number) => padT + ((maxY - val) / ySpan) * ph;
  const midX = Math.max(padL + 12, Math.min(padL + pw - 12, mapX(xBenchmark)));
  const midY = Math.max(padT + 26, Math.min(padT + ph - 26, mapY(yBenchmark)));
  const maxSize = Math.max(0.05, ...items.map((item) => Math.max(0, item.sizeValue)));

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => minY + ySpan * t);
  const xTicks = [0, 0.33, 0.66, 1].map((t) => maxX * t);

  const visibleItems = items.slice(0, 14).map((item, idx) => {
    const cx = Math.max(padL + 10, Math.min(padL + pw - 10, mapX(item.xValue)));
    const cy = Math.max(padT + 12, Math.min(padT + ph - 12, mapY(item.yValue)));
    // Area-proportional radius so bubble area maps faithfully to refund rate.
    const r = 6.5 + Math.sqrt(Math.max(0, item.sizeValue) / maxSize) * 10.5;
    const color = item.status === "warn" ? "#c43a49" : item.status === "core" ? "#396149" : "#2d8a7e";
    const shortName = item.label.length > 8 ? `${item.label.slice(0, 7)}…` : item.label;
    return { item, idx, cx, cy, r, color, shortName };
  });

  const hovered = hoveredKey ? (visibleItems.find((n) => n.item.key === hoveredKey)?.item ?? null) : null;

  const bubbleBoxes = visibleItems.map((n) => ({ x1: n.cx - n.r - 3, y1: n.cy - n.r - 3, x2: n.cx + n.r + 3, y2: n.cy + n.r + 3 }));
  const yBenchW = Math.min(126, Math.max(78, yBenchmarkLabel.length * 8.8));
  const yBenchCandidates: Array<{ x: number; y: number; anchor: "start" | "middle" | "end"; x1: number; y1: number; x2: number; y2: number }> = [
    { x: padL + pw - 6, y: Math.max(padT + 26, midY - 5), anchor: "end", x1: padL + pw - 6 - yBenchW, y1: Math.max(padT + 14, midY - 17), x2: padL + pw - 6, y2: Math.max(padT + 27, midY - 3) },
    { x: padL + pw - 6, y: Math.min(padT + ph - 20, midY + 13), anchor: "end", x1: padL + pw - 6 - yBenchW, y1: Math.min(padT + ph - 32, midY + 1), x2: padL + pw - 6, y2: Math.min(padT + ph - 18, midY + 15) },
    { x: padL + pw * 0.52, y: Math.max(padT + 26, midY - 5), anchor: "middle", x1: padL + pw * 0.52 - yBenchW / 2, y1: Math.max(padT + 14, midY - 17), x2: padL + pw * 0.52 + yBenchW / 2, y2: Math.max(padT + 27, midY - 3) },
    { x: padL + pw * 0.52, y: Math.min(padT + ph - 20, midY + 13), anchor: "middle", x1: padL + pw * 0.52 - yBenchW / 2, y1: Math.min(padT + ph - 32, midY + 1), x2: padL + pw * 0.52 + yBenchW / 2, y2: Math.min(padT + ph - 18, midY + 15) },
    { x: padL + 6, y: Math.max(padT + 26, midY - 5), anchor: "start", x1: padL + 6, y1: Math.max(padT + 14, midY - 17), x2: padL + 6 + yBenchW, y2: Math.max(padT + 27, midY - 3) },
  ];
  const overlapArea = (a: { x1: number; y1: number; x2: number; y2: number }, b: { x1: number; y1: number; x2: number; y2: number }) => {
    const ox = Math.max(0, Math.min(a.x2, b.x2) - Math.max(a.x1, b.x1));
    const oy = Math.max(0, Math.min(a.y2, b.y2) - Math.max(a.y1, b.y1));
    return ox * oy;
  };
  const yBenchPos = yBenchCandidates.reduce((best, cand) => {
    const score = bubbleBoxes.reduce((sum, b) => sum + overlapArea(cand, b), 0);
    return score < best.score ? { cand, score } : best;
  }, { cand: yBenchCandidates[0], score: Number.POSITIVE_INFINITY }).cand;

  // Pre-seed all bubble circles + quadrant labels + chosen benchmark label as obstacles so static labels have ZERO overlaps.
  const placedBoxes: Array<{ x1: number; y1: number; x2: number; y2: number }> = [
    ...bubbleBoxes,
    { x1: padL + pw - 135, y1: padT, x2: padL + pw, y2: padT + 20 },
    { x1: padL + pw - 120, y1: padT + ph - 20, x2: padL + pw, y2: padT + ph },
    { x1: padL, y1: padT, x2: padL + 84, y2: padT + 20 },
    { x1: padL, y1: padT + ph - 20, x2: padL + 102, y2: padT + ph },
    { x1: yBenchPos.x1 - 2, y1: yBenchPos.y1 - 2, x2: yBenchPos.x2 + 2, y2: yBenchPos.y2 + 2 },
  ];
  const labelPlacements = new Map<string, { x: number; y: number; anchor: "middle" | "start" }>();
  for (const node of visibleItems) {
    const labelW = Math.min(96, Math.max(40, node.shortName.length * 10.5));
    const labelH = 13;
    const candidates: Array<{ x: number; y: number; anchor: "middle" | "start"; x1: number; y1: number; x2: number; y2: number }> = [
      {
        x: Math.max(padL + labelW / 2, Math.min(padL + pw - labelW / 2, node.cx)),
        y: node.cy - node.r - 5,
        anchor: "middle",
        x1: Math.max(padL, Math.min(padL + pw - labelW, node.cx - labelW / 2)),
        y1: node.cy - node.r - 5 - labelH,
        x2: Math.max(padL + labelW, Math.min(padL + pw, node.cx + labelW / 2)),
        y2: node.cy - node.r - 3,
      },
      {
        x: Math.max(padL + labelW / 2, Math.min(padL + pw - labelW / 2, node.cx)),
        y: node.cy + node.r + 13,
        anchor: "middle",
        x1: Math.max(padL, Math.min(padL + pw - labelW, node.cx - labelW / 2)),
        y1: node.cy + node.r + 2,
        x2: Math.max(padL + labelW, Math.min(padL + pw, node.cx + labelW / 2)),
        y2: node.cy + node.r + 15,
      },
      {
        x: node.cx + node.r + 6,
        y: node.cy + 3.5,
        anchor: "start",
        x1: node.cx + node.r + 5,
        y1: node.cy - 7,
        x2: node.cx + node.r + 6 + labelW,
        y2: node.cy + 6,
      },
    ];
    for (const c of candidates) {
      if (c.y1 < padT + 4 || c.y2 > padT + ph - 4 || c.x2 > padL + pw - 2) continue;
      const collides = placedBoxes.some((b) => !(c.x2 + 2 < b.x1 || c.x1 - 2 > b.x2 || c.y2 + 2 < b.y1 || c.y1 - 2 > b.y2));
      if (!collides) {
        placedBoxes.push({ x1: c.x1, y1: c.y1, x2: c.x2, y2: c.y2 });
        labelPlacements.set(node.item.key, { x: c.x, y: c.y, anchor: c.anchor });
        break;
      }
    }
  }

  return (
    <div className="ar-chart-stage" onPointerLeave={() => setHoveredKey(null)}>
      <svg className="ar-chart-svg" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={ariaLabel}>
        <rect x={midX} y={padT} width={padL + pw - midX} height={midY - padT} fill="#eaf5ee" fillOpacity="0.65" />
        <rect x={midX} y={midY} width={padL + pw - midX} height={padT + ph - midY} fill="#fff4e6" fillOpacity="0.68" />
        <rect x={padL} y={padT} width={midX - padL} height={midY - padT} fill="#f4f8f5" fillOpacity="0.7" />
        <rect x={padL} y={midY} width={midX - padL} height={padT + ph - midY} fill="#fdf1f2" fillOpacity="0.58" />

        <line x1={padL} y1={midY} x2={padL + pw} y2={midY} stroke="#396149" strokeDasharray="4 3" strokeWidth="1.3" />
        <line x1={midX} y1={padT} x2={midX} y2={padT + ph} stroke="#8aa394" strokeDasharray="4 3" strokeWidth="1.2" />

        <text x={padL + pw - 6} y={padT + 14} textAnchor="end" fill="#235739" fontSize="10.5" fontWeight="700">
          主力高利区 (高销+高毛利)
        </text>
        <text x={padL + pw - 6} y={padT + ph - 8} textAnchor="end" fill="#a45f12" fontSize="10.5" fontWeight="700">
          规模大但毛利偏薄区
        </text>
        <text x={padL + 8} y={padT + 14} fill="#4e6456" fontSize="10.5">
          高毛利潜力区
        </text>
        <text x={padL + 8} y={padT + ph - 8} fill="#c43a49" fontSize="10.5">
          尾部低毛利关注区
        </text>
        <text x={yBenchPos.x} y={yBenchPos.y} textAnchor={yBenchPos.anchor} fill="#396149" stroke="#ffffff" strokeWidth="3" paintOrder="stroke" fontSize="10" fontWeight="700">
          {yBenchmarkLabel}
        </text>
        <text x={Math.min(padL + pw - 42, Math.max(padL + 42, midX))} y={padT - 6} textAnchor="middle" fill="#607569" fontSize="9.5">
          中位数 {formatAxisMoneyCents(xBenchmark, maxX)}
        </text>

        {yTicks.map((yv, idx) => (
          <text key={`y-${idx}`} x={padL - 6} y={mapY(yv) + 3.5} textAnchor="end" fill="#6e7e74" fontSize="10">
            {(yv * 100).toFixed(0)}%
          </text>
        ))}
        {xTicks.map((xv, idx) => (
          <text key={`x-${idx}`} x={mapX(xv)} y={height - 8} textAnchor="middle" fill="#6e7e74" fontSize="10">
            {formatAxisMoneyCents(xv, maxX)}
          </text>
        ))}

        {[...visibleItems].sort((a, b) => b.r - a.r).map((node) => {
          const placed = labelPlacements.get(node.item.key);
          const isHovered = hoveredKey === node.item.key;
          return (
            <g
              key={node.item.key}
              className="ar-chart-hit"
              tabIndex={0}
              role={node.item.onClick ? "button" : undefined}
              aria-label={`${node.item.label}：销售净额 ${node.item.xFormatted}，大毛利率 ${node.item.yFormatted}，退货率 ${node.item.sizeFormatted}`}
              onPointerEnter={() => setHoveredKey(node.item.key)}
              onFocus={() => setHoveredKey(node.item.key)}
              onBlur={() => setHoveredKey((cur) => (cur === node.item.key ? null : cur))}
              onClick={node.item.onClick}
              onKeyDown={(e) => {
                if (node.item.onClick && (e.key === "Enter" || e.key === " ")) {
                  e.preventDefault();
                  node.item.onClick();
                }
              }}
            >
              <title>{`${node.item.label} · 净销 ${node.item.xFormatted} · 毛利 ${node.item.yFormatted} · 退货 ${node.item.sizeFormatted}`}</title>
              <circle
                cx={node.cx}
                cy={node.cy}
                r={isHovered ? node.r + 2 : node.r}
                fill={node.color}
                fillOpacity={hoveredKey && !isHovered ? "0.45" : "0.8"}
                stroke="#ffffff"
                strokeWidth="1.8"
              />
              {placed && !isHovered && (
                <text x={placed.x} y={placed.y} textAnchor={placed.anchor} fill="#1e2d24" fontSize="10" fontWeight="600" pointerEvents="none">
                  {node.shortName}
                </text>
              )}
            </g>
          );
        })}

        {hovered && (() => {
          const node = visibleItems.find((n) => n.item.key === hovered.key);
          if (!node) return null;
          const lx = Math.max(padL + 46, Math.min(padL + pw - 46, node.cx));
          const ly = Math.max(padT + 14, node.cy - node.r - 7);
          return (
            <text
              x={lx}
              y={ly}
              textAnchor="middle"
              fill="#1b2a21"
              stroke="#ffffff"
              strokeWidth="3.5"
              paintOrder="stroke"
              fontSize="11"
              fontWeight="700"
              pointerEvents="none"
            >
              {node.shortName}
            </text>
          );
        })()}
      </svg>

      {hovered && (
        <div className="ar-chart-tooltip" style={{ right: 12, top: 12 }}>
          <strong>
            {hovered.subLabel ? `${hovered.subLabel} · ` : ""}
            {hovered.label}
          </strong>
          <div className="ar-chart-tooltip-row">
            <span>销售净额</span>
            <b>{hovered.xFormatted}</b>
          </div>
          <div className="ar-chart-tooltip-row">
            <span>大毛利率</span>
            <b>{hovered.yFormatted}</b>
          </div>
          <div className="ar-chart-tooltip-row">
            <span>退货率</span>
            <b>{hovered.sizeFormatted}</b>
          </div>
        </div>
      )}
    </div>
  );
}

export type WaterfallStep = {
  key: string;
  label: string;
  subLabel?: string;
  valueCents: number;
  kind: "total" | "subtotal" | "delta";
  tone?: "brand" | "teal" | "warn" | "danger" | "muted";
};

export function ProportionalWaterfallChart({
  steps,
  formatAmount,
  ariaLabel = "损益阶梯瀑布图",
}: {
  steps: WaterfallStep[];
  formatAmount: (cents: number) => string;
  ariaLabel?: string;
}) {
  const [hoveredKey, setHoveredKey] = useState<string | null>(null);
  const width = 760;
  const height = 244;
  const padL = 54;
  const padR = 16;
  const padT = 26;
  const padB = 50;
  const pw = width - padL - padR;
  const ph = height - padT - padB;

  if (!steps.length) return null;

  const computed = steps.reduce<Array<{ step: WaterfallStep; y0: number; y1: number; displayVal: number }>>((acc, step) => {
    const prevEnd = acc.length ? acc[acc.length - 1].y1 : 0;
    if (step.kind === "total" || step.kind === "subtotal") {
      acc.push({ step, y0: 0, y1: step.valueCents, displayVal: step.valueCents });
    } else {
      acc.push({ step, y0: prevEnd, y1: prevEnd + step.valueCents, displayVal: step.valueCents });
    }
    return acc;
  }, []);

  const rawMin = Math.min(0, ...computed.flatMap((c) => [c.y0, c.y1]));
  const rawMax = Math.max(0, ...computed.flatMap((c) => [c.y0, c.y1]));
  const minV = rawMin < 0 ? rawMin * 1.18 : 0;
  const maxV = Math.max(1, rawMax) * 1.14;
  const maxAbs = Math.max(Math.abs(minV), Math.abs(maxV));
  const span = Math.max(1, maxV - minV);
  const toY = (v: number) => padT + ((maxV - v) / span) * ph;
  const zeroY = toY(0);
  const slot = pw / computed.length;
  const bw = Math.min(54, slot * 0.58);
  const hovered = hoveredKey ? (computed.find((c) => c.step.key === hoveredKey) ?? null) : null;

  const toneColor = (tone: WaterfallStep["tone"]) => {
    switch (tone) {
      case "teal":
        return "#2d8a7e";
      case "warn":
        return "#d48a29";
      case "danger":
        return "#c43a49";
      case "muted":
        return "#6e7e74";
      default:
        return "#396149";
    }
  };

  return (
    <div className="ar-chart-stage" onPointerLeave={() => setHoveredKey(null)}>
      <svg className="ar-chart-svg" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={ariaLabel}>
        {[0, 1, 2, 3].map((idx) => {
          const val = maxV - (span * idx) / 3;
          const y = toY(val);
          return (
            <g key={idx}>
              <line x1={padL} y1={y} x2={width - padR} y2={y} stroke="#e4eae6" strokeDasharray="3 3" />
              <text x={padL - 6} y={y + 3.5} textAnchor="end" fill="#6e7e74" fontSize="10">
                {formatAxisMoneyCents(val, maxAbs)}
              </text>
            </g>
          );
        })}

        {minV < 0 && <line x1={padL} y1={zeroY} x2={width - padR} y2={zeroY} stroke="#8aa394" strokeWidth="1.2" />}

        {computed.map((item, idx) => {
          const cx = padL + slot * idx + slot / 2;
          const topY = toY(Math.max(item.y0, item.y1));
          const botY = toY(Math.min(item.y0, item.y1));
          const barH = Math.max(3, botY - topY);
          const prev = idx > 0 ? computed[idx - 1] : null;
          const prevRx = padL + slot * (idx - 1) + slot / 2 + bw / 2;
          const prevEndY = prev ? toY(prev.y1) : null;
          const fill = toneColor(item.step.tone);
          const formatted = formatAxisMoneyCents(item.displayVal, maxAbs);
          const shortVal = `${item.step.kind === "delta" && item.displayVal > 0 ? "+" : ""}${formatted}`;
          const placeBelow = item.step.kind !== "delta" && item.displayVal < 0;
          const labelY = placeBelow ? Math.min(height - 34, botY + 12) : Math.max(13, topY - 5);

          return (
            <g
              key={item.step.key}
              className="ar-chart-hit"
              onPointerEnter={() => setHoveredKey(item.step.key)}
            >
              {prevEndY !== null && (
                <line x1={prevRx} y1={prevEndY} x2={cx - bw / 2} y2={prevEndY} stroke="#a6b9ad" strokeDasharray="2 2" />
              )}
              <rect x={cx - bw / 2} y={topY} width={bw} height={barH} rx="4" fill={fill} fillOpacity="0.9" />
              <text x={cx} y={labelY} textAnchor="middle" fill="#1e2d24" fontSize="10" fontWeight="700">
                {shortVal}
              </text>
              <text x={cx} y={height - 20} textAnchor="middle" fill="#2a3b31" fontSize="10.2" fontWeight="600">
                {item.step.label}
              </text>
              {item.step.subLabel && (
                <text x={cx} y={height - 7} textAnchor="middle" fill="#6e7e74" fontSize="9.3">
                  {item.step.subLabel}
                </text>
              )}
            </g>
          );
        })}
      </svg>

      {hovered && (
        <div className="ar-chart-tooltip" style={{ right: 12, top: 10 }}>
          <strong>{hovered.step.label}</strong>
          <div className="ar-chart-tooltip-row">
            <span>金额</span>
            <b>{formatAmount(hovered.displayVal)}</b>
          </div>
          {hovered.step.subLabel && <div style={{ opacity: 0.85 }}>{hovered.step.subLabel}</div>}
        </div>
      )}
    </div>
  );
}

export function AnalyticsScopePopover({
  label = "口径与版本",
  title = "数据来源与统计口径",
  children,
}: {
  label?: string;
  title?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const dialogId = useId();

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
    <div className="ar-popover-wrap" ref={wrapRef}>
      <button
        type="button"
        className="ar-popover-trigger"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? dialogId : undefined}
        onClick={() => setOpen((v) => !v)}
      >
        <span aria-hidden="true">🛡</span>
        {label}
      </button>
      {open && (
        <div id={dialogId} className="ar-popover-panel" role="dialog" aria-label={title}>
          <div className="ar-popover-head">
            <strong>{title}</strong>
            <button type="button" className="ar-popover-close" aria-label="关闭口径说明" onClick={() => setOpen(false)}>
              ×
            </button>
          </div>
          {children}
        </div>
      )}
    </div>
  );
}

export function AnalyticsSlideDrawer({
  open,
  title,
  subtitle,
  narrow = false,
  onClose,
  footer,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  narrow?: boolean;
  onClose: () => void;
  footer?: ReactNode;
  children: ReactNode;
}) {
  const drawerId = useId();
  return (
    <Dialog
      open={open}
      onClose={onClose}
      dialogId={drawerId}
      ariaLabel={title}
      className={`ar-drawer${narrow ? " ar-drawer-narrow" : ""}`}
    >
      <header className="ar-drawer-head">
        <div>
          <h3>{title}</h3>
          {subtitle && <p>{subtitle}</p>}
        </div>
        <button type="button" className="ar-popover-close" aria-label="关闭抽屉" onClick={onClose}>
          ×
        </button>
      </header>
      <div className="ar-drawer-body">{children}</div>
      {footer && <footer className="ar-drawer-foot">{footer}</footer>}
    </Dialog>
  );
}

export function MonthCoverageDots({
  year,
  availableMonths,
  missingMonths,
  yearEnded = false,
}: {
  year: string;
  availableMonths: string[];
  missingMonths: string[];
  yearEnded?: boolean;
}) {
  const availSet = new Set(availableMonths);
  const missSet = new Set(missingMonths);
  return (
    <span className="ar-month-dots" aria-hidden="true">
      {Array.from({ length: 12 }, (_, i) => {
        const m = String(i + 1).padStart(2, "0");
        const key = `${year}-${m}`;
        const status = availSet.has(key) ? "ok" : missSet.has(key) || yearEnded ? "miss" : "future";
        const tip = status === "ok" ? `${i + 1}月财报已计入` : status === "miss" ? `${i + 1}月缺少财报` : `${i + 1}月尚未统计`;
        return (
          <i key={key} className={`ar-month-dot ar-month-dot-${status}`} title={tip}>
            {i + 1}
          </i>
        );
      })}
    </span>
  );
}
