"""8 standard passive inline-SVG chart specs for long HTML reports.

Zero external scripts, zero network requests, finite-number validated.
Supported kinds:
  1. bar              - vertical bar chart
  2. line             - trend line chart
  3. horizontal_bar   - horizontal ranking bar chart (ideal for long Chinese SKU/shop names)
  4. stacked_bar      - stacked multi-series bar chart
  5. dual_axis        - bar + line dual-axis chart (e.g., GMV + margin/conversion rate)
  6. quadrant_scatter - 4-quadrant scatter / bubble matrix (e.g., spend vs ROI)
  7. price_heatmap    - 2D price-band / category matrix heatmap
  8. pie_donut        - donut share breakdown with legend
"""
from __future__ import annotations

from html import escape
import math
from typing import Any

SUPPORTED_CHART_KINDS = (
    "bar",
    "line",
    "horizontal_bar",
    "stacked_bar",
    "dual_axis",
    "quadrant_scatter",
    "price_heatmap",
    "pie_donut",
)

PALETTE = ("#12655d", "#2b8a78", "#e08e45", "#3b6ea5", "#c95b48", "#6c5fa7", "#7c9a3d", "#8d6e63")


def _is_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and abs(value) < 10**15


def _fmt_num(value: float | int) -> str:
    if isinstance(value, int) or abs(value - round(value)) < 1e-6:
        return f"{int(round(value)):,}"
    if abs(value) >= 100:
        return f"{value:,.1f}"
    return f"{value:,.2f}"


def _disp(value: Any, limit: int = 18) -> str:
    text = "—" if value is None else str(value).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_chart_svg(spec: dict[str, Any], columns: list[str], rows: list[list[Any]]) -> str:
    """Render one validated chart spec to a self-contained static inline SVG snippet."""
    if not isinstance(spec, dict) or not rows:
        return ""
    kind = spec.get("kind")
    if kind not in SUPPORTED_CHART_KINDS:
        return ""
    title = str(spec.get("title") or "").strip()

    if kind in ("bar", "line"):
        x_idx, y_idx = spec["x"], spec["y"]
        chart_title = title or columns[y_idx]
        values = [float(r[y_idx]) for r in rows]
        low, high = min(0.0, *values), max(0.0, *values)
        span = (high - low) or 1.0
        def y_pos(v: float) -> float:
            return 184.0 - 144.0 * (v - low) / span
        step = 640.0 / len(values)
        pts = [(68.0 + (i + 0.5) * step, y_pos(v)) for i, v in enumerate(values)]
        zero_y = y_pos(0.0)
        parts = [
            f'<line stroke="#cbd8d3" stroke-dasharray="3 3" x1="68" x2="708" y1="40" y2="40"/>',
            f'<line stroke="#cbd8d3" stroke-dasharray="3 3" x1="68" x2="708" y1="112" y2="112"/>',
            f'<line stroke="#647f77" x1="68" x2="708" y1="{zero_y:.1f}" y2="{zero_y:.1f}"/>',
            f'<text x="60" y="44" text-anchor="end" font-size="10.5" fill="#4f6b64">{escape(_fmt_num(high))}</text>',
            f'<text x="60" y="{zero_y + 4:.1f}" text-anchor="end" font-size="10.5" fill="#4f6b64">{escape(_fmt_num(0 if low <= 0 <= high else low))}</text>',
        ]
        if kind == "line":
            path = " ".join(f"{a:.1f},{b:.1f}" for a, b in pts)
            parts.append(f'<polyline fill="none" stroke="{PALETTE[0]}" stroke-width="2.4" points="{path}"/>')
        label_stride = max(1, math.ceil(len(pts) / 7))
        for i, (a, b) in enumerate(pts):
            lbl = escape(_disp(rows[i][x_idx], 10))
            val_txt = escape(_fmt_num(values[i]))
            if kind == "line":
                shape = f'<circle cx="{a:.1f}" cy="{b:.1f}" r="3.5" fill="{PALETTE[0]}"/>'
            else:
                bar_w = min(44.0, step * 0.58)
                shape = f'<rect x="{a - bar_w / 2:.1f}" y="{min(zero_y, b):.1f}" width="{bar_w:.1f}" height="{max(1.0, abs(zero_y - b)):.1f}" rx="3" fill="{PALETTE[0]}"/>'
            parts.append(f'<g><title>{escape(str(rows[i][x_idx]))}：{val_txt}</title>{shape}</g>')
            if i % label_stride == 0 or i == len(pts) - 1:
                parts.append(f'<text x="{a:.1f}" y="206" text-anchor="middle" font-size="10.5" fill="#35524b">{lbl}</text>')
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 224" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "horizontal_bar":
        x_idx, y_idx = spec["x"], spec["y"]
        chart_title = title or f"{columns[y_idx]} 排行"
        shown = rows[:20]
        values = [float(r[y_idx]) for r in shown]
        max_v = max(1e-9, *(abs(v) for v in values))
        row_h = 28
        height = 24 + len(shown) * row_h + 16
        parts = []
        for i, row in enumerate(shown):
            y0 = 18 + i * row_h
            val = values[i]
            bar_w = max(2.0, 420.0 * abs(val) / max_v)
            color = PALETTE[0] if val >= 0 else PALETTE[4]
            parts.append(
                f'<text x="198" y="{y0 + 16}" text-anchor="end" font-size="11.5" fill="#203936">{escape(_disp(row[x_idx], 16))}</text>'
                f'<rect x="208" y="{y0 + 3}" width="{bar_w:.1f}" height="18" rx="3" fill="{color}"><title>{escape(str(row[x_idx]))}：{_fmt_num(val)}</title></rect>'
                f'<text x="{216 + bar_w:.1f}" y="{y0 + 16}" font-size="11" fill="#35524b">{escape(_fmt_num(val))}</text>'
            )
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 {height}" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "stacked_bar":
        x_idx = spec["x"]
        series_cols: list[int] = spec["series"]
        chart_title = title or "结构堆叠对比"
        totals = [sum(max(0.0, float(r[c])) for c in series_cols) for r in rows]
        max_total = max(1e-9, *totals)
        step = 640.0 / len(rows)
        bar_w = min(46.0, step * 0.58)
        parts = [f'<line stroke="#647f77" x1="68" x2="708" y1="184" y2="184"/>']
        # Legend
        for s_i, c_idx in enumerate(series_cols):
            lx = 72 + s_i * 128
            parts.append(
                f'<rect x="{lx}" y="8" width="10" height="10" rx="2" fill="{PALETTE[s_i % len(PALETTE)]}"/>'
                f'<text x="{lx + 15}" y="17" font-size="11" fill="#203936">{escape(_disp(columns[c_idx], 10))}</text>'
            )
        stride = max(1, math.ceil(len(rows) / 7))
        for i, row in enumerate(rows):
            cx = 68.0 + (i + 0.5) * step
            acc_h = 0.0
            for s_i, c_idx in enumerate(series_cols):
                v = max(0.0, float(row[c_idx]))
                h = 144.0 * v / max_total
                y_top = 184.0 - acc_h - h
                acc_h += h
                parts.append(
                    f'<rect x="{cx - bar_w / 2:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" height="{max(0.5, h):.1f}" fill="{PALETTE[s_i % len(PALETTE)]}">'
                    f'<title>{escape(str(row[x_idx]))} · {escape(columns[c_idx])}：{_fmt_num(v)}</title></rect>'
                )
            if i % stride == 0 or i == len(rows) - 1:
                parts.append(f'<text x="{cx:.1f}" y="206" text-anchor="middle" font-size="10.5" fill="#35524b">{escape(_disp(row[x_idx], 9))}</text>')
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 224" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "dual_axis":
        x_idx, y_idx, y2_idx = spec["x"], spec["y"], spec["y2"]
        chart_title = title or f"{columns[y_idx]} vs {columns[y2_idx]}"
        v1 = [float(r[y_idx]) for r in rows]
        v2 = [float(r[y2_idx]) for r in rows]
        lo1, hi1 = min(0.0, *v1), max(0.0, *v1)
        lo2, hi2 = min(0.0, *v2), max(0.0, *v2)
        sp1, sp2 = (hi1 - lo1) or 1.0, (hi2 - lo2) or 1.0
        y1_fn = lambda v: 184.0 - 138.0 * (v - lo1) / sp1
        y2_fn = lambda v: 184.0 - 138.0 * (v - lo2) / sp2
        step = 612.0 / len(rows)
        bar_w = min(40.0, step * 0.5)
        parts = [
            f'<rect x="72" y="8" width="10" height="10" rx="2" fill="{PALETTE[0]}"/><text x="87" y="17" font-size="11" fill="#203936">{escape(columns[y_idx])}（左轴）</text>',
            f'<line x1="270" y1="13" x2="288" y2="13" stroke="{PALETTE[2]}" stroke-width="2.5"/><text x="294" y="17" font-size="11" fill="#203936">{escape(columns[y2_idx])}（右轴）</text>',
            f'<line stroke="#647f77" x1="72" x2="684" y1="184" y2="184"/>',
            f'<text x="64" y="48" text-anchor="end" font-size="10.5" fill="{PALETTE[0]}">{escape(_fmt_num(hi1))}</text>',
            f'<text x="692" y="48" text-anchor="start" font-size="10.5" fill="{PALETTE[2]}">{escape(_fmt_num(hi2))}</text>',
        ]
        line_pts = []
        stride = max(1, math.ceil(len(rows) / 7))
        for i, row in enumerate(rows):
            cx = 72.0 + (i + 0.5) * step
            b1 = y1_fn(v1[i])
            z1 = y1_fn(0.0)
            parts.append(
                f'<rect x="{cx - bar_w / 2:.1f}" y="{min(z1, b1):.1f}" width="{bar_w:.1f}" height="{max(1.0, abs(z1 - b1)):.1f}" rx="3" fill="{PALETTE[0]}" fill-opacity="0.78">'
                f'<title>{escape(str(row[x_idx]))} · {escape(columns[y_idx])}：{_fmt_num(v1[i])}</title></rect>'
            )
            line_pts.append((cx, y2_fn(v2[i])))
            if i % stride == 0 or i == len(rows) - 1:
                parts.append(f'<text x="{cx:.1f}" y="206" text-anchor="middle" font-size="10.5" fill="#35524b">{escape(_disp(row[x_idx], 9))}</text>')
        parts.append(f'<polyline fill="none" stroke="{PALETTE[2]}" stroke-width="2.4" points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in line_pts)}"/>')
        for i, (cx, cy) in enumerate(line_pts):
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.5" fill="{PALETTE[2]}"><title>{escape(str(rows[i][x_idx]))} · {escape(columns[y2_idx])}：{_fmt_num(v2[i])}</title></circle>')
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 224" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "quadrant_scatter":
        x_idx, y_idx = spec["x"], spec["y"]
        label_idx = spec.get("label")
        size_idx = spec.get("size")
        chart_title = title or f"{columns[x_idx]} × {columns[y_idx]} 四象限分布"
        xs = [float(r[x_idx]) for r in rows]
        ys = [float(r[y_idx]) for r in rows]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        xspan, yspan = (xmax - xmin) or 1.0, (ymax - ymin) or 1.0
        x_mid = float(spec["xMid"]) if _is_num(spec.get("xMid")) else sum(xs) / len(xs)
        y_mid = float(spec["yMid"]) if _is_num(spec.get("yMid")) else sum(ys) / len(ys)
        sx = lambda v: 78.0 + 610.0 * (v - xmin) / xspan
        sy = lambda v: 236.0 - 188.0 * (v - ymin) / yspan
        mx, my = sx(x_mid), sy(y_mid)
        parts = [
            f'<rect x="78" y="48" width="610" height="188" fill="#f8fbf9" stroke="#d5e2da"/>',
            f'<line x1="{mx:.1f}" x2="{mx:.1f}" y1="48" y2="236" stroke="#78948b" stroke-dasharray="4 3"/>',
            f'<line x1="78" x2="688" y1="{my:.1f}" y2="{my:.1f}" stroke="#78948b" stroke-dasharray="4 3"/>',
            f'<text x="682" y="64" text-anchor="end" font-size="11" fill="#1f4d36">高{escape(_disp(columns[x_idx], 6))} · 高{escape(_disp(columns[y_idx], 6))}</text>',
            f'<text x="84" y="64" text-anchor="start" font-size="11" fill="#3b6ea5">低{escape(_disp(columns[x_idx], 6))} · 高{escape(_disp(columns[y_idx], 6))}</text>',
            f'<text x="682" y="230" text-anchor="end" font-size="11" fill="#8c5500">高{escape(_disp(columns[x_idx], 6))} · 低{escape(_disp(columns[y_idx], 6))}</text>',
            f'<text x="84" y="230" text-anchor="start" font-size="11" fill="#6b7f74">低{escape(_disp(columns[x_idx], 6))} · 低{escape(_disp(columns[y_idx], 6))}</text>',
            f'<text x="383" y="258" text-anchor="middle" font-size="11" fill="#35524b">{escape(columns[x_idx])}（中位参考 {_fmt_num(x_mid)}）</text>',
        ]
        max_sz = max([abs(float(r[size_idx])) for r in rows], default=1.0) if size_idx is not None else 1.0
        for i, row in enumerate(rows[:60]):
            cx, cy = sx(xs[i]), sy(ys[i])
            rad = 6.0 if size_idx is None else 4.5 + 9.0 * math.sqrt(max(0.0, float(row[size_idx])) / (max_sz or 1.0))
            color = PALETTE[0] if (xs[i] >= x_mid and ys[i] >= y_mid) else PALETTE[3] if ys[i] >= y_mid else PALETTE[2] if xs[i] >= x_mid else PALETTE[4]
            name = _disp(row[label_idx], 10) if label_idx is not None else f"#{i + 1}"
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{rad:.1f}" fill="{color}" fill-opacity="0.72" stroke="#fff" stroke-width="1">'
                f'<title>{escape(name)}：{escape(columns[x_idx])}={_fmt_num(xs[i])}，{escape(columns[y_idx])}={_fmt_num(ys[i])}</title></circle>'
            )
            if i < 12 and label_idx is not None:
                parts.append(f'<text x="{cx + rad + 3:.1f}" y="{cy + 3.5:.1f}" font-size="10" fill="#203936">{escape(name)}</text>')
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 272" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "price_heatmap":
        x_idx, y_idx, val_idx = spec["x"], spec["y"], spec["value"]
        chart_title = title or f"{columns[y_idx]} × {columns[x_idx]} 热力矩阵（{columns[val_idx]}）"
        x_cats = list(dict.fromkeys(_disp(r[x_idx], 12) for r in rows))[:10]
        y_cats = list(dict.fromkeys(_disp(r[y_idx], 14) for r in rows))[:12]
        grid: dict[tuple[str, str], float] = {}
        for r in rows:
            key = (_disp(r[y_idx], 14), _disp(r[x_idx], 12))
            grid[key] = grid.get(key, 0.0) + float(r[val_idx])
        vals = list(grid.values())
        vmin, vmax = min(vals, default=0.0), max(vals, default=1.0)
        vspan = (vmax - vmin) or 1.0
        left_w, top_h = 148.0, 34.0
        cell_w = (740.0 - left_w) / max(1, len(x_cats))
        cell_h = 28.0
        height = int(top_h + len(y_cats) * cell_h + 16)
        parts = []
        for xi, xlbl in enumerate(x_cats):
            parts.append(f'<text x="{left_w + (xi + 0.5) * cell_w:.1f}" y="22" text-anchor="middle" font-size="11" fill="#203936">{escape(xlbl)}</text>')
        for yi, ylbl in enumerate(y_cats):
            y0 = top_h + yi * cell_h
            parts.append(f'<text x="{left_w - 8:.1f}" y="{y0 + 18:.1f}" text-anchor="end" font-size="11" fill="#203936">{escape(ylbl)}</text>')
            for xi, xlbl in enumerate(x_cats):
                x0 = left_w + xi * cell_w
                val = grid.get((ylbl, xlbl))
                if val is None:
                    parts.append(f'<rect x="{x0 + 1:.1f}" y="{y0 + 1:.1f}" width="{cell_w - 2:.1f}" height="{cell_h - 2:.1f}" rx="3" fill="#f3f6f4"/>')
                else:
                    ratio = (val - vmin) / vspan
                    alpha = 0.14 + 0.78 * ratio
                    txt_color = "#ffffff" if ratio >= 0.55 else "#172820"
                    parts.append(
                        f'<rect x="{x0 + 1:.1f}" y="{y0 + 1:.1f}" width="{cell_w - 2:.1f}" height="{cell_h - 2:.1f}" rx="3" fill="#12655d" fill-opacity="{alpha:.2f}">'
                        f'<title>{escape(ylbl)} · {escape(xlbl)}：{_fmt_num(val)}</title></rect>'
                        f'<text x="{x0 + cell_w / 2:.1f}" y="{y0 + 18:.1f}" text-anchor="middle" font-size="10.5" fill="{txt_color}">{escape(_fmt_num(val))}</text>'
                    )
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 760 {height}" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    if kind == "pie_donut":
        x_idx, y_idx = spec["x"], spec["y"]
        chart_title = title or f"{columns[y_idx]} 占比结构"
        pairs = [(str(r[x_idx]), max(0.0, float(r[y_idx]))) for r in rows if float(r[y_idx]) > 0]
        pairs.sort(key=lambda item: item[1], reverse=True)
        if len(pairs) > 7:
            other = sum(v for _, v in pairs[7:])
            pairs = pairs[:7] + [("其他", other)]
        total = sum(v for _, v in pairs) or 1.0
        cx, cy, r_out, r_in = 175.0, 120.0, 86.0, 48.0
        angle = -math.pi / 2
        parts = []
        for i, (name, val) in enumerate(pairs):
            frac = val / total
            sweep = frac * 2 * math.pi
            end_a = angle + sweep
            color = PALETTE[i % len(PALETTE)]
            if frac >= 0.9999:
                parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r_out}" fill="{color}"/><circle cx="{cx}" cy="{cy}" r="{r_in}" fill="#fff"/>')
            else:
                large = 1 if sweep > math.pi else 0
                x1, y1 = cx + r_out * math.cos(angle), cy + r_out * math.sin(angle)
                x2, y2 = cx + r_out * math.cos(end_a), cy + r_out * math.sin(end_a)
                x3, y3 = cx + r_in * math.cos(end_a), cy + r_in * math.sin(end_a)
                x4, y4 = cx + r_in * math.cos(angle), cy + r_in * math.sin(angle)
                d_path = f"M {x1:.1f} {y1:.1f} A {r_out} {r_out} 0 {large} 1 {x2:.1f} {y2:.1f} L {x3:.1f} {y3:.1f} A {r_in} {r_in} 0 {large} 0 {x4:.1f} {y4:.1f} Z"
                parts.append(f'<path d="{d_path}" fill="{color}" stroke="#fff" stroke-width="1.2"><title>{escape(name)}：{_fmt_num(val)}（{frac * 100:.1f}%）</title></path>')
            ly = 42 + i * 24
            parts.append(
                f'<rect x="315" y="{ly - 9}" width="11" height="11" rx="2" fill="{color}"/>'
                f'<text x="334" y="{ly}" font-size="12" fill="#203936">{escape(_disp(name, 16))}</text>'
                f'<text x="690" y="{ly}" text-anchor="end" font-size="11.5" fill="#405e57">{escape(_fmt_num(val))}（{frac * 100:.1f}%）</text>'
            )
            angle = end_a
        parts.append(f'<text x="{cx}" y="{cy - 4}" text-anchor="middle" font-size="11" fill="#5d6f64">合计</text>')
        parts.append(f'<text x="{cx}" y="{cy + 14}" text-anchor="middle" font-size="13" font-weight="700" fill="#12655d">{escape(_fmt_num(total))}</text>')
        return f'<figure class="report-chart"><figcaption>{escape(chart_title)}</figcaption><svg viewBox="0 0 740 240" role="img" aria-label="{escape(chart_title)}">{"".join(parts)}</svg></figure>'

    return ""
