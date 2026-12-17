"""Executive-grade DingTalk Markdown formatter & high-DPI chart card renderer.

Turns AI answers into leadership-ready DingTalk briefings:
1. Extracts optional ```analysis ... ``` JSON blocks (and falls back to parsing
   numeric Markdown pipe tables) so raw JSON / raw `|---|---|` pipes never leak.
2. Applies server-controlled executive typography, icons, and DingTalk-safe
   `<font color="#HEX">` hierarchy (strictly escaping all model-emitted HTML first).
3. Renders crisp Retina PNG visual cards (KPI strip + SVG bar/trend chart +
   aligned summary table) via Mac Chrome headless when quantitative breakdown
   or trend data is present; uses clean styled text-only Markdown otherwise.
"""
from __future__ import annotations

import html as html_lib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from .policy import AiError, text as validate_text

MAC_CHROME_BIN = os.environ.get(
    "TERUISI_DINGTALK_CHROME",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

_ANALYSIS_FENCE_RE = re.compile(r"```analysis\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")

_COLOR_NAVY = "#1E3A8A"
_COLOR_SECTION = "#0F4C81"
_COLOR_KPI = "#0F766E"
_COLOR_UP = "#15803D"
_COLOR_DOWN = "#DC2626"
_COLOR_MUTED = "#64748B"

_EXISTING_ICON_RE = re.compile(
    r"^[\u2600-\u27BF\U0001F300-\U0001FAFF]"
)


def _pick_headline_icon(title: str) -> str:
    if _EXISTING_ICON_RE.match(title.strip()):
        return ""
    rules = (
        (r"已确认|已执行|完成|成功", "✅ "),
        (r"待确认|确认码", "🔐 "),
        (r"异常|预警|风险|下滑|亏损|积压|失败", "⚠️ "),
        (r"库存|周转|库龄|备货|入仓|发货", "📦 "),
        (r"推广|投放|ROI|京准通|直通车|花费", "📣 "),
        (r"财务|利润|毛利|费用|税费|消费券", "💰 "),
        (r"日程|会议|待办|提醒|审批|邮件", "📋 "),
        (r"文档|周报|月报|报告|听记|文件", "📄 "),
        (r"销售|ERP|净额|GMV|成交|订单|平台|店铺|品类", "📊 "),
    )
    for pattern, icon in rules:
        if re.search(pattern, title, re.IGNORECASE):
            return icon
    return "📌 "


def _pick_section_icon(heading: str) -> str:
    if _EXISTING_ICON_RE.match(heading.strip()):
        return ""
    rules = (
        (r"核心|指标|总览|概览|摘要|结论", "📌 "),
        (r"对比|同比|环比|趋势|变化", "📈 "),
        (r"平台|店铺|分布|排行|TOP|品类|结构|明细", "🏆 "),
        (r"异常|风险|预警|问题|下滑|积压|退货", "⚠️ "),
        (r"建议|动作|下一步|方案|待办|跟进", "💡 "),
        (r"待确认|确认", "🔐 "),
        (r"来源|口径|说明|备注", "📎 "),
    )
    for pattern, icon in rules:
        if re.search(pattern, heading, re.IGNORECASE):
            return icon
    return "🔹 "


def _parse_number(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace(",", "")
    if not s:
        return None
    m = _NUM_RE.search(s)
    if not m:
        return None
    try:
        val = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    if "万" in s:
        val *= 10000.0
    return val


def _extract_analysis_fence(raw_text: str) -> tuple[str, dict[str, Any] | None]:
    found: dict[str, Any] | None = None

    def _replace(match: re.Match[str]) -> str:
        nonlocal found
        if found is None:
            try:
                parsed = json.loads(match.group(1).strip())
                if isinstance(parsed, dict):
                    found = parsed
            except ValueError:
                pass
        return ""

    cleaned = _ANALYSIS_FENCE_RE.sub(_replace, raw_text).strip()
    return cleaned, found


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _convert_pipe_tables(lines: list[str]) -> tuple[list[str], dict[str, Any] | None]:
    """Convert Markdown pipe tables into executive bullets and capture first numeric table for charting."""
    out: list[str] = []
    fallback_table: dict[str, Any] | None = None
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and "|" in lines[i]
            and _MD_TABLE_SEP_RE.match(lines[i + 1])
        ):
            headers = _split_pipe_row(lines[i])
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = _split_pipe_row(lines[i])
                if cells and any(c for c in cells):
                    rows.append(cells)
                i += 1
            if headers and rows:
                # Capture first quantitative table (at least 2 rows with a numeric column)
                if fallback_table is None and len(rows) >= 2:
                    num_col = -1
                    for col_idx in range(1, len(headers)):
                        vals = [_parse_number(r[col_idx]) for r in rows if col_idx < len(r)]
                        if sum(v is not None for v in vals) >= 2:
                            num_col = col_idx
                            break
                    if num_col >= 1:
                        fallback_table = {
                            "headers": headers,
                            "rows": rows[:15],
                            "valueCol": num_col,
                        }
                # Convert to clean executive bullet rows
                for r in rows[:20]:
                    lead = r[0] if r else ""
                    details = []
                    for idx in range(1, min(len(headers), len(r))):
                        cell = r[idx]
                        if not cell or cell == "-":
                            continue
                        hdr = headers[idx]
                        # Compact unit suffix if header has "(元)" etc.
                        unit_m = re.search(r"[（(]([^）)]+)[）)]", hdr)
                        hdr_clean = re.sub(r"[（(][^）)]+[）)]", "", hdr).strip()
                        if unit_m and unit_m.group(1) not in cell and _NUM_RE.fullmatch(cell.replace(",", "")):
                            cell_disp = f"{cell} {unit_m.group(1)}"
                        else:
                            cell_disp = cell
                        if idx == 1:
                            details.append(f"**{cell_disp}**")
                        else:
                            details.append(f"{hdr_clean} {cell_disp}")
                    joined = " ｜ ".join(details)
                    out.append(f"- **{lead}**：{joined}" if joined else f"- **{lead}**")
                continue
        out.append(lines[i])
        i += 1
    return out, fallback_table


def _sanitize_untrusted_text(raw: str) -> str:
    """Remove model-controlled images/links and escape any raw HTML tags before server styling."""
    s = raw.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"(?:https?://|www\.)\S+", "[链接未外发]", s, flags=re.IGNORECASE)
    s = s.replace("@", "＠")
    # Preserve leading blockquote `> ` only; escape all other `<` and `>`
    safe_lines = []
    for line in s.split("\n"):
        if re.match(r"^\s*>\s+", line):
            rest = re.sub(r"^\s*>\s+", "", line)
            safe_lines.append("> " + rest.replace("<", "＜").replace(">", "＞"))
        else:
            safe_lines.append(line.replace("<", "＜").replace(">", "＞"))
    return "\n".join(safe_lines)


def _colorize_inline(line: str) -> str:
    """Apply executive semantic colors to metrics and YoY/MoM deltas on an already-escaped line."""
    # Positive deltas (green)
    line = re.sub(
        r"((?:同比|环比)?(?:增长|上升|提升|增加)\s*[+]?\d[\d,]*(?:\.\d+)?(?:\s*[万元%件单笔]|个百分点)?|\+\d[\d,]*(?:\.\d+)?%)",
        rf'<font color="{_COLOR_UP}">**\1**</font>',
        line,
    )
    # Negative deltas & alerts (red)
    line = re.sub(
        r"((?:同比|环比)?(?:下降|减少|下滑|回落|降低|亏损)\s*[-]?\d[\d,]*(?:\.\d+)?(?:\s*[万元%件单笔]|个百分点)?|(?<![0-9A-Za-z])-\d[\d,]*(?:\.\d+)?%)",
        rf'<font color="{_COLOR_DOWN}">**\1**</font>',
        line,
    )
    # Highlight bolded numeric KPI values (teal), skipping ones already wrapped in <font>
    # and skipping bare numeric platform/brand labels like `**1688**` without a unit/decimal/comma.
    def _teal_kpi(match: re.Match[str]) -> str:
        inner = match.group(1)
        if not re.search(r"\d", inner):
            return match.group(0)
        if not re.search(r"[万元%件单笔.,]", inner):
            return match.group(0)
        if re.search(r"[+-]\d|增长|下降|下滑|减少|增加|上升", inner):
            return match.group(0)
        return f'<font color="{_COLOR_KPI}">**{inner}**</font>'

    # Split on existing <font ...>...</font> spans so we never nest <font> tags
    parts = re.split(r"(<font\s+color=\"#[0-9A-Fa-f]{6}\">.*?</font>)", line)
    for idx in range(0, len(parts), 2):
        parts[idx] = re.sub(r"\*\*([^*]{1,48})\*\*", _teal_kpi, parts[idx])
    return "".join(parts)


def _build_fallback_analysis(title: str, raw_text: str, table: dict[str, Any]) -> dict[str, Any]:
    headers = table["headers"]
    rows = table["rows"]
    val_col = table["valueCol"]
    val_hdr = headers[val_col]
    unit_m = re.search(r"[（(]([^）)]+)[）)]", val_hdr)
    unit = unit_m.group(1) if unit_m else ""
    points = []
    for r in rows[:10]:
        if val_col >= len(r):
            continue
        num = _parse_number(r[val_col])
        if num is None:
            continue
        label = str(r[0]).strip()[:18]
        extra = ""
        if len(r) > val_col + 1 and r[val_col + 1].strip():
            extra = r[val_col + 1].strip()
        points.append({"label": label, "value": num, "extra": extra})

    # Extract up to 4 headline metrics from the text
    metrics = []
    m_net = re.search(r"净销售额[^\d]{0,8}([\d,]+(?:\.\d+)?)\s*(万元|元)", raw_text)
    if m_net:
        metrics.append({"label": "净销售额", "value": m_net.group(1), "unit": m_net.group(2)})
    m_yoy = re.search(r"同比(?:增长|下降|上升|下滑)\s*([\d.]+%)", raw_text)
    if m_yoy:
        up = "增长" in m_yoy.group(0) or "上升" in m_yoy.group(0)
        metrics.append({"label": "同比变化", "value": ("+" if up else "-") + m_yoy.group(1), "unit": "", "trend": "up" if up else "down"})
    m_mom = re.search(r"较前(?:一日|日|一天|期)[^\n]{0,48}?(增长|上升|下降|减少|下滑)\s*([\d.]+%)", raw_text)
    if m_mom:
        up = m_mom.group(1) in ("增长", "上升")
        metrics.append({"label": "环比变化", "value": ("+" if up else "-") + m_mom.group(2), "unit": "", "trend": "up" if up else "down"})
    m_gm = re.search(r"大毛利率[^\d]{0,6}([\d.]+%)", raw_text)
    if m_gm:
        metrics.append({"label": "大毛利率", "value": m_gm.group(1), "unit": ""})
    m_ord = re.search(r"订单数[^\d]{0,6}([\d,]+)\s*单", raw_text)
    if m_ord and len(metrics) < 4:
        metrics.append({"label": "订单数", "value": m_ord.group(1), "unit": "单"})

    m_src = re.search(r"(?:数据源|来源)[：:]\s*([^）)\n]{2,60})", raw_text)
    source = m_src.group(1).strip() if m_src else "运营管理系统"
    m_date = re.search(r"截止\s*(20\d\d-\d\d-\d\d)", raw_text)
    as_of = m_date.group(1) if m_date else ""

    return {
        "metrics": metrics[:4],
        "chart": {
            "type": "rank",
            "title": re.sub(r"[（(][^）)]+[）)]", "", val_hdr).strip() + "分布",
            "unit": unit,
            "points": points,
        },
        "table": {"headers": headers[:6], "rows": [r[:6] for r in rows[:10]]},
        "source": source,
        "asOf": as_of,
        "headline": title,
    }


def _analysis_has_chart(analysis: dict[str, Any] | None) -> bool:
    if not isinstance(analysis, dict):
        return False
    chart = analysis.get("chart")
    if isinstance(chart, dict):
        pts = chart.get("points")
        if isinstance(pts, list):
            valid = [p for p in pts if isinstance(p, dict) and _parse_number(p.get("value")) is not None]
            if len(valid) >= 2:
                return True
    return False


def format_executive_markdown(raw_reply: str) -> dict[str, Any]:
    """Convert raw assistant reply into executive DingTalk Markdown + optional chart spec."""
    validated = validate_text(raw_reply, "回复", 48000)
    body_no_fence, analysis = _extract_analysis_fence(validated)
    safe = _sanitize_untrusted_text(body_no_fence)
    raw_lines = safe.split("\n")
    lines, fallback_table = _convert_pipe_tables(raw_lines)

    formatted_lines: list[str] = []
    headline_title = "志高助手经营汇报"
    headline_done = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if formatted_lines and formatted_lines[-1] != "":
                formatted_lines.append("")
            continue

        # Detect footnote / data-source line
        if re.match(r"^(?:数据源|来源|口径说明|口径|注|备注|统计口径)[：:]", stripped):
            formatted_lines.append(f'> <font color="{_COLOR_MUTED}">📎 {stripped}</font>')
            continue

        # First non-empty line -> Executive Title Banner
        if not headline_done:
            headline_done = True
            clean_h = re.sub(r"^#{1,4}\s+", "", stripped)
            clean_h = clean_h.replace("**", "").rstrip("。.！! ").strip()
            # Separate trailing parenthetical note if present on headline
            m_paren = re.match(r"^(.+?)\s*[（(]([^）)]{2,40})[）)]\s*$", clean_h)
            main_t = clean_h
            sub_note = ""
            if m_paren and len(m_paren.group(1)) >= 8:
                main_t = m_paren.group(1).strip()
                sub_note = m_paren.group(2).strip()
            headline_title = main_t[:80]
            icon = _pick_headline_icon(main_t)
            formatted_lines.append(f'### <font color="{_COLOR_NAVY}">{icon}{main_t}</font>')
            if sub_note:
                formatted_lines.append(f'> <font color="{_COLOR_MUTED}">{sub_note}</font>')
            continue

        # Section headers: `## ...`, `### ...`, `#### ...`, or standalone `**核心数据**` (with optional note)
        m_md_h = re.match(r"^#{1,4}\s+(.+)$", stripped)
        m_bold_h = re.match(r"^\*\*([^*]{2,26})\*\*(?:\s*[（(]([^）)]{2,80})[）)])?[:：]?\s*$", stripped)
        if m_md_h or m_bold_h:
            if m_md_h:
                sec_title = m_md_h.group(1).strip()
                sec_note = ""
            else:
                sec_title = m_bold_h.group(1).strip()
                sec_note = (m_bold_h.group(2) or "").strip()
            sec_icon = _pick_section_icon(sec_title)
            if formatted_lines and formatted_lines[-1] != "---":
                formatted_lines.append("")
                formatted_lines.append("---")
            formatted_lines.append(f'#### <font color="{_COLOR_SECTION}">{sec_icon}{sec_title}</font>')
            if sec_note:
                formatted_lines.append(f'> <font color="{_COLOR_MUTED}">{sec_note}</font>')
            continue

        # Pending confirmation header block from dingtalk.py
        if stripped.startswith("【待确认动作"):
            formatted_lines.append("")
            formatted_lines.append("---")
            formatted_lines.append(f'#### <font color="{_COLOR_NAVY}">🔐 {stripped.strip("【】")}</font>')
            continue

        # Blockquote line
        if stripped.startswith("> "):
            inner = _colorize_inline(stripped[2:].strip())
            formatted_lines.append(f"> {inner}")
            continue

        # Bullet or numbered list
        if re.match(r"^[-*•]\s+", stripped):
            item_body = re.sub(r"^[-*•]\s+", "", stripped)
            formatted_lines.append("- " + _colorize_inline(item_body))
            continue

        if re.match(r"^\d+[.、]\s+", stripped):
            formatted_lines.append(_colorize_inline(stripped))
            continue

        # Regular paragraph (highlight bottom-line takeaway nicely)
        formatted_lines.append(_colorize_inline(stripped))

    markdown_text = "\n".join(formatted_lines).strip()

    # Keep safely within DingTalk sampleMarkdown limits (5000 chars / 20KB, reserve ~400 bytes for image tag)
    if len(markdown_text) > 4200 or len(markdown_text.encode("utf-8")) > 16000:
        clipped = markdown_text[:3900]
        while len(clipped.encode("utf-8")) > 15200:
            clipped = clipped[:-100]
        # Avoid cutting inside an open <font ...> tag
        last_open = clipped.rfind("<font")
        last_close = clipped.rfind("</font>")
        if last_open > last_close:
            clipped = clipped[:last_open]
        markdown_text = clipped.rstrip() + f'\n\n> <font color="{_COLOR_MUTED}">（汇报内容较长已精简，如需细分明细可继续提问）</font>'

    if analysis is None and fallback_table is not None:
        analysis = _build_fallback_analysis(headline_title, body_no_fence, fallback_table)
    elif analysis is not None and fallback_table is not None and "table" not in analysis:
        analysis["table"] = {
            "headers": fallback_table["headers"][:6],
            "rows": [r[:6] for r in fallback_table["rows"][:10]],
        }

    return {
        "title": headline_title,
        "markdown": markdown_text,
        "analysis": analysis if _analysis_has_chart(analysis) else None,
        "hasChart": _analysis_has_chart(analysis),
    }


def _fmt_num(val: float, unit: str = "") -> str:
    if abs(val) >= 10000 and unit in ("元", ""):
        return f"{val / 10000:,.2f}万"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}{unit}"
    return f"{val:,.2f}{unit}"


def _build_svg_rank_chart(points: list[dict[str, Any]], unit: str) -> str:
    items = []
    for p in points[:10]:
        v = _parse_number(p.get("value"))
        if v is not None:
            items.append((str(p.get("label") or "")[:16], v, str(p.get("extra") or p.get("change") or "")))
    if not items:
        return ""
    max_v = max((abs(v) for _, v, _ in items), default=1.0) or 1.0
    row_h = 38
    top_pad = 10
    height = top_pad + len(items) * row_h + 12
    max_lbl_len = max((len(lbl) for lbl, _, _ in items), default=4)
    label_x = min(160, max(76, max_lbl_len * 16 + 16))
    bar_x = label_x + 14
    bar_max_w = 880 - bar_x - 190
    rows_svg = []
    palette = ["#1E3A8A", "#1D4ED8", "#0F766E", "#0284C7", "#4F46E5", "#64748B", "#64748B", "#64748B", "#64748B", "#64748B"]
    for idx, (lbl, val, extra) in enumerate(items):
        y = top_pad + idx * row_h
        w = max(8.0, (max(val, 0.0) / max_v) * bar_max_w)
        fill = palette[idx % len(palette)]
        val_txt = _fmt_num(val, unit)
        suffix = f" ({extra})" if extra else ""
        rows_svg.append(
            f'<text x="{label_x}" y="{y + 21}" text-anchor="end" font-size="14" font-weight="600" fill="#1E293B">{html_lib.escape(lbl)}</text>'
            f'<rect x="{bar_x}" y="{y + 6}" width="{bar_max_w}" height="22" rx="6" fill="#F1F5F9"/>'
            f'<rect x="{bar_x}" y="{y + 6}" width="{w:.1f}" height="22" rx="6" fill="{fill}"/>'
            f'<text x="{bar_x + w + 10:.1f}" y="{y + 21}" font-size="13.5" font-weight="700" fill="#0F172A">{html_lib.escape(val_txt + suffix)}</text>'
        )
    return f'<svg viewBox="0 0 880 {height}" width="100%" height="{height}" xmlns="http://www.w3.org/2000/svg">{"".join(rows_svg)}</svg>'


def _build_svg_trend_chart(points: list[dict[str, Any]], unit: str) -> str:
    items = []
    for p in points[:31]:
        v = _parse_number(p.get("value"))
        if v is not None:
            prev = _parse_number(p.get("previous"))
            items.append((str(p.get("label") or "")[:12], v, prev))
    if len(items) < 2:
        return ""
    w_total, h_total = 880, 260
    pad_l, pad_r, pad_t, pad_b = 72, 28, 26, 44
    plot_w = w_total - pad_l - pad_r
    plot_h = h_total - pad_t - pad_b
    all_vals = [v for _, v, _ in items] + [pr for _, _, pr in items if pr is not None]
    min_v = min(0.0, min(all_vals))
    max_v = max(all_vals) * 1.12 or 1.0
    span = (max_v - min_v) or 1.0

    def xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (idx / max(len(items) - 1, 1)) * plot_w
        y = pad_t + plot_h - ((val - min_v) / span) * plot_h
        return x, y

    grid = []
    for step in range(5):
        gv = min_v + (span * step / 4)
        gy = pad_t + plot_h - (step / 4) * plot_h
        grid.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w_total - pad_r}" y2="{gy:.1f}" stroke="#E2E8F0" stroke-dasharray="4 4"/>'
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" font-size="11.5" fill="#64748B">{html_lib.escape(_fmt_num(gv, unit))}</text>'
        )

    cur_pts = [xy(i, v) for i, (_, v, _) in enumerate(items)]
    cur_path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(cur_pts))
    area_path = f"{cur_path} L{cur_pts[-1][0]:.1f},{pad_t + plot_h:.1f} L{cur_pts[0][0]:.1f},{pad_t + plot_h:.1f} Z"

    prev_svg = ""
    prev_coords = [xy(i, pr) for i, (_, _, pr) in enumerate(items) if pr is not None]
    if len(prev_coords) >= 2:
        p_path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(prev_coords))
        prev_svg = f'<path d="{p_path}" fill="none" stroke="#94A3B8" stroke-width="2" stroke-dasharray="6 4"/>'

    dots = []
    step_lbl = max(1, len(items) // 8)
    for i, ((lbl, val, _), (x, y)) in enumerate(zip(items, cur_pts)):
        dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="#1E3A8A" stroke="#FFFFFF" stroke-width="2"/>')
        if len(items) <= 10 or i % step_lbl == 0 or i == len(items) - 1:
            dots.append(f'<text x="{x:.1f}" y="{h_total - 14}" text-anchor="middle" font-size="11.5" fill="#475569">{html_lib.escape(lbl)}</text>')
        if len(items) <= 8:
            dots.append(f'<text x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle" font-size="11.5" font-weight="600" fill="#0F172A">{html_lib.escape(_fmt_num(val, unit))}</text>')

    return (
        f'<svg viewBox="0 0 {w_total} {h_total}" width="100%" height="{h_total}" xmlns="http://www.w3.org/2000/svg">'
        f'<defs><linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="#1D4ED8" stop-opacity="0.22"/><stop offset="100%" stop-color="#1D4ED8" stop-opacity="0.02"/>'
        f'</linearGradient></defs>'
        f'{"".join(grid)}'
        f'<path d="{area_path}" fill="url(#areaGrad)"/>'
        f'{prev_svg}'
        f'<path d="{cur_path}" fill="none" stroke="#1E3A8A" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
        f'{"".join(dots)}'
        f'</svg>'
    )


def build_executive_card_html(title: str, analysis: dict[str, Any]) -> tuple[str, int]:
    """Build standalone executive briefing card HTML + estimated pixel height."""
    metrics = analysis.get("metrics") if isinstance(analysis.get("metrics"), list) else []
    chart = analysis.get("chart") if isinstance(analysis.get("chart"), dict) else {}
    points = chart.get("points") if isinstance(chart.get("points"), list) else []
    chart_type = str(chart.get("type") or "rank").lower()
    chart_title = str(chart.get("title") or "核心数据拆解")
    unit = str(chart.get("unit") or "")
    source = str(analysis.get("source") or "运营管理系统")
    as_of = str(analysis.get("asOf") or "")
    table = analysis.get("table") if isinstance(analysis.get("table"), dict) else None

    metric_cards = []
    for m_item in metrics[:4]:
        if not isinstance(m_item, dict):
            continue
        lbl = html_lib.escape(str(m_item.get("label") or ""))
        val = m_item.get("value")
        val_str = "-" if val is None else html_lib.escape(f"{val}{m_item.get('unit') or ''}")
        chg = str(m_item.get("change") or "")
        trend = str(m_item.get("trend") or "")
        val_cls = "kpi-val"
        if trend == "up" or (not chg and str(val).startswith("+")):
            val_cls += " up"
        elif trend == "down" or (not chg and str(val).startswith("-")):
            val_cls += " down"
        chg_html = ""
        if chg:
            c_cls = "pill up" if ("+" in chg or "增长" in chg or "上升" in chg) else "pill down" if ("-" in chg or "下降" in chg or "下滑" in chg) else "pill"
            chg_html = f'<div class="{c_cls}">{html_lib.escape(chg)}</div>'
        metric_cards.append(f'<div class="kpi-card"><div class="kpi-lbl">{lbl}</div><div class="{val_cls}">{val_str}</div>{chg_html}</div>')

    svg_html = _build_svg_trend_chart(points, unit) if chart_type == "trend" else _build_svg_rank_chart(points, unit)

    table_html = ""
    table_rows_count = 0
    if table and isinstance(table.get("headers"), list) and isinstance(table.get("rows"), list) and table["rows"]:
        table_rows_count = min(len(table["rows"]), 10)
        ths = "".join(f"<th>{html_lib.escape(str(h))}</th>" for h in table["headers"][:6])
        trs = []
        for r in table["rows"][:10]:
            tds = []
            for idx, cell in enumerate(r[:6]):
                cls = ' class="num"' if idx > 0 else ' class="lbl"'
                tds.append(f"<td{cls}>{html_lib.escape(str(cell))}</td>")
            trs.append(f"<tr>{''.join(tds)}</tr>")
        table_html = f'<div class="section-title">明细数据</div><table><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table>'

    # Calculate exact snug window height so screenshot has zero excessive blank space
    est_h = 115  # header + outer padding
    if metric_cards:
        est_h += 112
    if svg_html:
        est_h += 60 + (268 if chart_type == "trend" else (22 + min(len(points), 10) * 38))
    if table_rows_count:
        est_h += 76 + table_rows_count * 36
    est_h += 62  # footer
    est_h = max(360, min(est_h, 1600))

    meta_line = f"数据来源：{source}" + (f" · 截止 {as_of}" if as_of and as_of not in source else "")
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  font-family: "PingFang SC", -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif;
  background: #F1F5F9;
  color: #0F172A;
  width: 960px;
  padding: 20px;
}}
.card {{
  background: #FFFFFF;
  border-radius: 16px;
  overflow: hidden;
  box-shadow: 0 6px 24px rgba(15, 23, 42, 0.08);
  border: 1px solid #E2E8F0;
}}
.header {{
  background: linear-gradient(135deg, #0F2942 0%, #1E3A8A 100%);
  color: #FFFFFF;
  padding: 20px 26px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}}
.header h1 {{ font-size: 20px; font-weight: 700; letter-spacing: 0.3px; }}
.header .sub {{ font-size: 12.5px; color: #CBD5E1; margin-top: 5px; }}
.badge {{
  background: rgba(255,255,255,0.16);
  border: 1px solid rgba(255,255,255,0.28);
  color: #F8FAFC;
  font-size: 12px;
  font-weight: 600;
  padding: 5px 12px;
  border-radius: 999px;
  white-space: nowrap;
}}
.body {{ padding: 20px 26px 16px; }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat({max(1, min(len(metric_cards), 4))}, 1fr);
  gap: 12px;
  margin-bottom: 18px;
}}
.kpi-card {{
  background: #F8FAFC;
  border: 1px solid #E2E8F0;
  border-radius: 12px;
  padding: 13px 15px;
}}
.kpi-lbl {{ font-size: 12.5px; color: #64748B; font-weight: 500; }}
.kpi-val {{ font-size: 22px; font-weight: 700; color: #0F172A; margin-top: 4px; font-variant-numeric: tabular-nums; }}
.kpi-val.up {{ color: #15803D; }}
.kpi-val.down {{ color: #DC2626; }}
.pill {{ display: inline-block; margin-top: 5px; font-size: 11.5px; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: #E2E8F0; color: #334155; }}
.pill.up {{ background: #DCFCE7; color: #15803D; }}
.pill.down {{ background: #FEE2E2; color: #DC2626; }}
.section-title {{
  font-size: 14.5px;
  font-weight: 700;
  color: #0F4C81;
  margin: 4px 0 10px;
  padding-left: 10px;
  border-left: 4px solid #1E3A8A;
}}
.chart-box {{ margin-bottom: 14px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; }}
th {{ background: #F1F5F9; color: #334155; font-weight: 700; padding: 8px 10px; text-align: right; border-bottom: 2px solid #CBD5E1; }}
th:first-child {{ text-align: left; }}
td {{ padding: 8px 10px; border-bottom: 1px solid #E2E8F0; font-variant-numeric: tabular-nums; }}
td.lbl {{ font-weight: 600; color: #0F172A; text-align: left; }}
td.num {{ text-align: right; color: #1E293B; }}
tr:nth-child(even) td {{ background: #F8FAFC; }}
.footer {{
  background: #F8FAFC;
  border-top: 1px solid #E2E8F0;
  padding: 11px 26px;
  font-size: 12px;
  color: #64748B;
  display: flex;
  justify-content: space-between;
}}
</style>
</head>
<body>
<div class="card">
  <div class="header">
    <div>
      <h1>{html_lib.escape(title)}</h1>
      <div class="sub">{html_lib.escape(meta_line)}</div>
    </div>
    <div class="badge">志高助手 · 经营快报</div>
  </div>
  <div class="body">
    {f'<div class="kpi-grid">{"".join(metric_cards)}</div>' if metric_cards else ''}
    {f'<div class="section-title">{html_lib.escape(chart_title)}</div><div class="chart-box">{svg_html}</div>' if svg_html else ''}
    {table_html}
  </div>
  <div class="footer">
    <span>{html_lib.escape(meta_line)}</span>
    <span>由运营管理系统自动生成 · 仅供内部经营决策</span>
  </div>
</div>
</body>
</html>"""
    return doc, est_h


def render_executive_chart_png(title: str, analysis: dict[str, Any] | None) -> bytes | None:
    """Render Retina PNG chart card via Mac Chrome headless; returns None gracefully on fallback."""
    if not _analysis_has_chart(analysis):
        return None
    if not os.path.isfile(MAC_CHROME_BIN) or not os.access(MAC_CHROME_BIN, os.X_OK):
        return None
    html_str, est_h = build_executive_card_html(title, analysis)
    with tempfile.TemporaryDirectory(prefix="teruisi-dt-chart-") as tmpdir:
        html_path = Path(tmpdir) / "card.html"
        png_path = Path(tmpdir) / "card.png"
        html_path.write_text(html_str, encoding="utf-8")
        proc = subprocess.run(
            [
                MAC_CHROME_BIN,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--hide-scrollbars",
                "--force-device-scale-factor=2",
                f"--window-size=960,{est_h}",
                f"--screenshot={png_path}",
                html_path.as_uri(),
            ],
            capture_output=True,
            timeout=18,
            check=False,
        )
        if proc.returncode == 0 and png_path.is_file():
            raw = png_path.read_bytes()
            if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) <= 6 * 1024 * 1024:
                return raw
    return None
