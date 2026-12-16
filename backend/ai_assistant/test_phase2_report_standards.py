"""Tests for Phase 2 Batch 2 (2-D): 8 standard inline-SVG charts, SKU image hoisting, native numeric XLSX, and HTML visual audit."""
from __future__ import annotations

import base64
import io
import sys
import zipfile
from pathlib import Path
from unittest import TestCase

from . import report_charts, report_render, report_visual_audit

TINY_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class ReportChartsAndVisualAuditTests(TestCase):
    def test_all_eight_standard_svg_charts_render_and_pass_visual_audit(self):
        columns = ["商品", "价格带", "净销售额", "大毛利率", "推广花费", "ROI", "销量"]
        rows = [
            ["志高70L直饮机", "1000-1500", 128500, 42.3, 12000, 4.8, 110],
            ["志高40L开水器", "500-1000", 64200, 38.1, 8500, 3.2, 95],
            ["志高商用净水器", "1500-2500", 91000, 46.5, 9200, 5.1, 52],
            ["志高台式饮水机", "500-1000", 38400, 35.0, 6100, 2.4, 70],
        ]
        specs = [
            {"kind": "bar", "x": 0, "y": 2, "title": "垂直柱状图"},
            {"kind": "line", "x": 0, "y": 2, "title": "趋势折线图"},
            {"kind": "horizontal_bar", "x": 0, "y": 2, "title": "水平排行图"},
            {"kind": "stacked_bar", "x": 0, "series": [2, 4], "title": "堆叠结构图"},
            {"kind": "dual_axis", "x": 0, "y": 2, "y2": 3, "title": "双轴对比图"},
            {"kind": "quadrant_scatter", "x": 4, "y": 5, "label": 0, "size": 6, "title": "四象限机会矩阵"},
            {"kind": "price_heatmap", "x": 1, "y": 0, "value": 2, "title": "价格带热力矩阵"},
            {"kind": "pie_donut", "x": 0, "y": 2, "title": "销售额占比环形图"},
        ]
        svgs = [report_charts.render_chart_svg(s, columns, rows) for s in specs]
        for spec, snippet in zip(specs, svgs):
            self.assertIn("<svg ", snippet, spec["kind"])
            self.assertIn("viewBox=", snippet, spec["kind"])
        full_html = (
            "<!doctype html><html lang='zh-CN'><body><h1>合成图表测试</h1>"
            "<p>本段用于测试八类图表静态首屏渲染与看版自检全部通过。</p>"
            + "".join(svgs)
            + "</body></html>"
        )
        review = report_visual_audit.audit_html_report(full_html)
        self.assertTrue(review["passed"], review)
        self.assertEqual(review["stats"]["svgCharts"], 8)
        self.assertEqual(review["issues"], [])

    def test_visual_audit_catches_empty_svg_unsafe_img_and_placeholder_leaks(self):
        broken_html = (
            "<!doctype html><html><body>"
            "<h1>坏图与占位符测试报告正文长度达标</h1>"
            "<svg></svg>"
            '<img src="javascript:alert(1)" />'
            "<p>毛利率为 NaN，产品对象 [object Object] 出现 undefined。</p>"
            "</body></html>"
        )
        review = report_visual_audit.audit_html_report(broken_html)
        self.assertFalse(review["passed"])
        codes = {item["code"] for item in review["issues"]}
        self.assertIn("empty_svg_chart", codes)
        self.assertIn("broken_or_unsafe_img", codes)
        self.assertIn("raw_placeholder_leak", codes)

    def test_report_render_hoists_sku_thumbnail_maps_cn_headers_and_writes_numeric_xlsx(self):
        snapshot = {
            "template": {"name": "京东商品精排测试"},
            "scope": {"platform": "京东", "shop": "志高旗舰店", "startDate": "2026-11-01", "endDate": "2026-11-30"},
            "libraryVersion": 1,
            "libraryDigest": "abc123",
            "skills": [{"name": "销售复盘"}],
        }
        sections = [{"title": "核心结论", "body": "本月直饮机净销售额表现领先，主图与 SKU 编码已结构化核对。"}]
        sources = [
            {
                "tool": "get_product_performance",
                "arguments": {"platform": "京东"},
                "digest": "d1",
                "result": {
                    "items": [
                        {
                            "skuId": "100012345678",
                            "productName": "志高70L直饮机",
                            "netSalesYuan": 128500,
                            "grossMarginRate": 0.423,
                            "imageUrl": TINY_PNG_DATA_URI,
                        }
                    ]
                },
            }
        ]
        html_out = report_render.render("rep-1", snapshot, sections, sources, "html", True)
        decoded_html = base64.b64decode(html_out["base64"]).decode("utf-8")
        # imageUrl hoisted to column 1 and renamed to Chinese 商品图
        self.assertIn("<thead><tr><th>商品图</th><th>SKU编码</th><th>商品名称</th>", decoded_html)
        self.assertIn('object-fit:contain', decoded_html)
        self.assertIn("https://item.jd.com/100012345678.html", decoded_html)
        self.assertTrue(html_out["visualReview"]["passed"], html_out["visualReview"])

        xlsx_out = report_render.render("rep-1", snapshot, sections, sources, "xlsx", True)
        xlsx_bytes = base64.b64decode(xlsx_out["base64"])
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            detail_xml = zf.read("xl/worksheets/sheet5.xml").decode("utf-8")
            self.assertIn("商品图", detail_xml)
            self.assertIn("SKU编码", detail_xml)
            self.assertIn('<c t="n"', detail_xml)
            self.assertIn("<v>128500</v>", detail_xml)

    def test_office_py_supports_all_eight_charts_image_column_and_visual_review(self):
        containers_dir = Path(__file__).resolve().parents[2] / "containers" / "pi-agent"
        sys.path.insert(0, str(containers_dir))
        try:
            import office  # type: ignore

            recipe = {
                "version": 1,
                "title": "精排看板测试",
                "summary": "合成测试摘要：全部八类图表与商品图置顶核验。",
                "asOf": "2026-12-16",
                "scope": "京东 · 人民币元",
                "source": "合成测试",
                "columns": ["SKU编码", "商品名称", "价格带", "净销售额（元）", "大毛利率（%）", "商品图"],
                "rows": [
                    ["100012345678", "志高70L直饮机", "1000-1500", 128500, 42.3, TINY_PNG_DATA_URI],
                    ["100087654321", "志高40L开水器", "500-1000", 64200, 38.1, TINY_PNG_DATA_URI],
                ],
                "sumColumns": [3],
                "imageColumn": 5,
                "chart": {"kind": "dual_axis", "x": 1, "y": 3, "y2": 4, "title": "销售额与毛利率双轴"},
            }
            office.validate(recipe, "html")
            buf = io.BytesIO()
            office.html(recipe, buf)
            page = buf.getvalue().decode("utf-8")
            self.assertIn("<thead><tr><th>商品图</th><th>SKU编码</th>", page)
            self.assertIn("<svg viewBox=", page)
            summary = office.delivery_summary(recipe, "html")
            self.assertEqual(summary["visualReview"], "passed")
        finally:
            if str(containers_dir) in sys.path:
                sys.path.remove(str(containers_dir))
