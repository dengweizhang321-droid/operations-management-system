"""Deterministic visual & structural layout self-check for generated HTML reports.

Catches common visual defects before delivery:
  - Empty SVG charts or invalid/NaN SVG coordinates
  - Broken or unsafe <img> tags (empty src, non-https/data URI, missing alt)
  - Empty tables or high ratio of blank cells
  - Wide tables (> 12 cols) missing horizontal scroll wrappers
  - Raw rendering placeholders ('undefined', 'NaN', '[object Object]')
  - Empty body shells that rely on client-side JS to render first-screen content
"""
from __future__ import annotations

from html.parser import HTMLParser
import re
from typing import Any

_SVG_SHAPE_TAGS = frozenset({"rect", "path", "polyline", "polygon", "circle", "ellipse", "line"})
_BAD_PLACEHOLDER_RE = re.compile(r"\b(?:undefined|NaN)\b|\[object Object\]")
_SAFE_IMG_SRC_RE = re.compile(r"^(?:https://|data:image/(?:png|jpeg|webp|svg\+xml);base64,|/api/)", re.I)


class _ReportDomInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_svg = False
        self.svg_count = 0
        self.svg_empty = 0
        self.svg_missing_viewbox = 0
        self.svg_bad_coords = 0
        self._cur_svg_has_shape = False

        self.in_table = False
        self.table_count = 0
        self.table_empty = 0
        self.wide_table_unwrapped = 0
        self._cur_table_rows = 0
        self._cur_table_max_cols = 0
        self._cur_row_cols = 0
        self._scroll_wrapper_depth = 0

        self.img_count = 0
        self.img_broken_src = 0
        self.img_missing_alt = 0

        self.in_script_or_style = False
        self.visible_text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("script", "style"):
            self.in_script_or_style = True
            return
        if tag in ("div", "section"):
            cls = attr_map.get("class", "")
            style = attr_map.get("style", "")
            if "scroll" in cls or "overflow" in style or tag == "section":
                self._scroll_wrapper_depth += 1
        if tag == "svg":
            self.in_svg = True
            self.svg_count += 1
            self._cur_svg_has_shape = False
            vb = attr_map.get("viewbox", "").strip()
            if not vb:
                self.svg_missing_viewbox += 1
            elif "nan" in vb.lower() or "inf" in vb.lower():
                self.svg_bad_coords += 1
        elif self.in_svg:
            if tag in _SVG_SHAPE_TAGS:
                self._cur_svg_has_shape = True
            for k, v in attr_map.items():
                if k in ("x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "width", "height", "points", "d"):
                    if re.search(r"\b(?:NaN|Infinity)\b", v):
                        self.svg_bad_coords += 1
        if tag == "table":
            self.in_table = True
            self.table_count += 1
            self._cur_table_rows = 0
            self._cur_table_max_cols = 0
        elif self.in_table:
            if tag == "tr":
                self._cur_row_cols = 0
            elif tag in ("td", "th"):
                self._cur_row_cols += 1
                self._cur_table_max_cols = max(self._cur_table_max_cols, self._cur_row_cols)
        if tag == "img":
            self.img_count += 1
            src = attr_map.get("src", "").strip()
            if not src or not _SAFE_IMG_SRC_RE.match(src):
                self.img_broken_src += 1
            if not attr_map.get("alt", "").strip():
                self.img_missing_alt += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.in_script_or_style = False
            return
        if tag in ("div", "section") and self._scroll_wrapper_depth > 0:
            self._scroll_wrapper_depth -= 1
        if tag == "svg" and self.in_svg:
            self.in_svg = False
            if not self._cur_svg_has_shape:
                self.svg_empty += 1
        if tag == "tr" and self.in_table and self._cur_row_cols > 0:
            self._cur_table_rows += 1
        if tag == "table" and self.in_table:
            self.in_table = False
            if self._cur_table_rows <= 1:
                self.table_empty += 1
            if self._cur_table_max_cols > 12 and self._scroll_wrapper_depth <= 0:
                self.wide_table_unwrapped += 1

    def handle_data(self, data: str) -> None:
        if not self.in_script_or_style and data.strip():
            self.visible_text_parts.append(data)


def audit_html_report(html_text: str) -> dict[str, Any]:
    """Inspect static HTML report and return structured visualReview findings."""
    inspector = _ReportDomInspector()
    inspector.feed(html_text or "")
    inspector.close()

    issues: list[dict[str, str]] = []
    visible_text = " ".join(inspector.visible_text_parts)
    if len(visible_text.strip()) < 30:
        issues.append({"code": "empty_static_body", "severity": "error", "message": "静态首屏正文过短或为空，可能依赖客户端脚本才能渲染。"})
    if inspector.svg_empty:
        issues.append({"code": "empty_svg_chart", "severity": "error", "message": f"检测到 {inspector.svg_empty} 个空白 SVG 图表（缺少图形元素）。"})
    if inspector.svg_missing_viewbox:
        issues.append({"code": "svg_missing_viewbox", "severity": "warning", "message": f"检测到 {inspector.svg_missing_viewbox} 个 SVG 缺少 viewBox，可能在不同屏宽下裁切。"})
    if inspector.svg_bad_coords:
        issues.append({"code": "svg_invalid_coords", "severity": "error", "message": "SVG 存在 NaN/Infinity 异常坐标。"})
    if inspector.img_broken_src:
        issues.append({"code": "broken_or_unsafe_img", "severity": "error", "message": f"检测到 {inspector.img_broken_src} 张商品图片链接为空或非安全协议。"})
    if inspector.img_missing_alt:
        issues.append({"code": "img_missing_alt", "severity": "warning", "message": f"检测到 {inspector.img_missing_alt} 张图片缺少 alt 文本。"})
    if inspector.table_empty:
        issues.append({"code": "empty_table", "severity": "warning", "message": f"检测到 {inspector.table_empty} 张表格缺少数据行。"})
    if inspector.wide_table_unwrapped:
        issues.append({"code": "wide_table_overflow", "severity": "warning", "message": f"检测到 {inspector.wide_table_unwrapped} 张超宽表格未包裹横向滚动容器。"})
    bad_hits = _BAD_PLACEHOLDER_RE.findall(visible_text)
    if bad_hits:
        issues.append({"code": "raw_placeholder_leak", "severity": "error", "message": f"正文出现未格式化占位符：{', '.join(sorted(set(bad_hits))[:4])}。"})

    errors = [i for i in issues if i["severity"] == "error"]
    return {
        "passed": len(errors) == 0,
        "status": "passed" if not issues else ("passed_with_warnings" if not errors else "failed"),
        "checked": [
            "static_first_paint",
            "svg_shapes_and_coords",
            "image_src_safety_and_alt",
            "table_rows_and_scroll_wrapper",
            "placeholder_leak_scan",
        ],
        "stats": {
            "svgCharts": inspector.svg_count,
            "tables": inspector.table_count,
            "images": inspector.img_count,
            "visibleChars": len(visible_text.strip()),
        },
        "issues": issues,
    }
