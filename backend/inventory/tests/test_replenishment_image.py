"""备货审批的附图：分页、合计、只有一个货品不出图。画图本身用假的渲染函数。"""
from __future__ import annotations

import re

from html.parser import HTMLParser

from django.core.management.base import CommandError
from django.test import SimpleTestCase

from inventory import replenishment_image as image
from inventory.errors import InventoryApiError


class Cells(HTMLParser):
    """把页面里的表格拆成行和格，顺便收集全部文字。"""

    def __init__(self, document: str):
        super().__init__()
        self.rows: list[tuple[str, list[str]]] = []
        self.text = ""
        self._cell = False
        self._skip = False
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag == "style":
            self._skip = True
        elif tag == "tr":
            self.rows.append((dict(attrs).get("class") or "", []))
        elif tag in ("td", "th"):
            self.rows[-1][1].append("")
            self._cell = True

    def handle_endtag(self, tag):
        if tag == "style":
            self._skip = False
        elif tag in ("td", "th"):
            self._cell = False

    def handle_data(self, data):
        if self._skip:
            return
        self.text += data
        if self._cell:
            self.rows[-1][1][-1] += data

    def body(self):
        return [cells for kind, cells in self.rows if kind.startswith("item")]


def item(index, **overrides):
    values = {
        "no": f"备货{3021 + index}", "productCode": f"DEMO-{index:02d}", "productName": f"示例净水器 {index}",
        "brand": "志高", "planType": "日常补货", "orderDate": "2026-12-26", "stock": index, "sales30d": 30 + index,
        "quantity": 10 + index, "coverageDays": 20.5, "arrivalDate": "2027-01-20", "notes": "",
    }
    values.update(overrides)
    return values


def snapshot(count=16, rows=None, **common):
    rows = rows if rows is not None else [item(index) for index in range(count)]
    values = {"buyer": "张示例", "operator": "李示例", "supplier": "示例工厂", "warehouse": "广东仓",
              "department": "示例运营组", "inspection": "否"}
    values.update(common)
    return {"mainNo": "备货3021", "common": values, "rows": rows}


class PagingTests(SimpleTestCase):
    def test_how_many_images_each_size_needs(self):
        for count, expected in ((1, 0), (2, 1), (15, 1), (16, 2), (20, 2)):
            with self.subTest(count=count):
                self.assertEqual(len(image.pages(snapshot(count), "2026-12-26 10:32")), expected)

    def test_every_row_appears_once_with_the_same_numbers_and_totals_add_up(self):
        data = snapshot(20)
        pages = image.pages(data, "2026-12-26 10:32")
        self.assertEqual([re.sub(r"_[0-9a-f]{8}_", "_", page.file_name) for page in pages],
                         ["备货3021_共20个货品_1of2.png", "备货3021_共20个货品_2of2.png"])
        shown = [cells for page in pages for cells in Cells(page.html).body()]
        self.assertEqual(len(shown), 20)
        total = sum(row["quantity"] for row in data["rows"])
        for index, (cells, row) in enumerate(zip(shown, data["rows"]), start=1):
            self.assertEqual(cells[0], str(index))
            self.assertEqual(cells[1], row["no"] + ("本单" if index == 1 else ""))
            self.assertEqual(cells[2:], [row["productCode"], row["productName"], row["planType"],
                                         str(row["stock"]), str(row["sales30d"]), str(row["quantity"]),
                                         "20.5", row["arrivalDate"], ""])
        first, second = (Cells(page.html).text for page in pages)
        for text in (first, second):
            self.assertIn(f"备货明细 · 备货3021 · 共 20 个货品，合计 {total} 件", text)
            self.assertIn("数量取自钉钉备货表", text)
            self.assertIn("2026-12-26 10:32 生成", text)
            self.assertIn(f"全部 20 个货品，合计{total}", text)
        first_page = sum(row["quantity"] for row in data["rows"][:15])
        self.assertIn(f"本页 15 个货品，小计{first_page}", first)
        self.assertIn(f"本页 5 个货品，小计{total - first_page}", second)
        self.assertIn("图 1/2", first)
        self.assertIn("图 2/2", second)

    def test_common_facts_are_written_once_and_one_page_has_no_subtotal(self):
        (page,) = image.pages(snapshot(3), "2026-12-26 10:32")
        text = Cells(page.html).text
        for label, value in (("采购", "张示例"), ("运营", "李示例"), ("供应商", "示例工厂"), ("仓库", "广东仓"),
                             ("部门", "示例运营组"), ("是否验货", "否"), ("下单日期", "2026-12-26")):
            self.assertIn(f"{label}：{value}", text)
        self.assertNotIn("小计", text)
        self.assertNotIn("品牌", text)

    def test_brand_and_order_date_get_a_column_only_when_they_differ(self):
        rows = [item(0), item(1, brand="特睿思", orderDate="2026-12-20")]
        (page,) = image.pages(snapshot(rows=rows), "2026-12-26 10:32")
        parsed = Cells(page.html)
        header = parsed.rows[0][1]
        self.assertIn("品牌", header)
        self.assertIn("下单日期", header)
        self.assertEqual([cells[header.index("品牌")] for cells in parsed.body()], ["志高", "特睿思"])
        self.assertEqual([cells[header.index("下单日期")] for cells in parsed.body()],
                         ["2026-12-26", "2026-12-20"])
        self.assertNotIn("下单日期：", parsed.text)

    def test_blanks_show_a_dash_and_zero_stays_zero(self):
        rows = [item(0, stock=0, sales30d=None, coverageDays=None, arrivalDate=""), item(1)]
        (page,) = image.pages(snapshot(rows=rows), "2026-12-26 10:32")
        cells = Cells(page.html).body()[0]
        self.assertEqual(cells[5:10], ["0", "—", "10", "—", "—"])

    def test_system_markers_are_not_shown_and_text_cannot_break_the_page(self):
        rows = [
            item(0, notes="本单共 2 个货品，合计 21 件，明细见附图。\n放假前送\n[运营管理系统备货计划ID:abc-1]"),
            item(1, productName="<script>x</script>&", notes="[TERUISI备货计划ID:abc-2]"),
        ]
        (page,) = image.pages(snapshot(rows=rows), "2026-12-26 10:32")
        self.assertNotIn("<script>", page.html)
        first, second = Cells(page.html).body()
        self.assertEqual(first[-1], "放假前送")
        self.assertEqual(second[-1], "")
        self.assertEqual(second[3], "<script>x</script>&")
        self.assertNotIn("abc-", page.html)


class RowHeightTests(SimpleTestCase):
    def test_long_notes_make_the_page_taller_instead_of_being_cut(self):
        short = image.pages(snapshot(2), "2026-12-26 10:32")[0]
        rows = [item(0), item(1, notes="放假前送到，外箱贴红色标签。" * 6)]
        long = image.pages(snapshot(rows=rows), "2026-12-26 10:32")[0]
        self.assertGreaterEqual(long.height - short.height, 5 * image.LINE_HEIGHT)
        self.assertIn("放假前送到，外箱贴红色标签。" * 6, Cells(long.html).body()[1][-1])

    def test_a_full_page_of_very_long_notes_stays_within_the_image_limit(self):
        rows = [item(index, notes="长" * 1000) for index in range(15)]
        (page,) = image.pages(snapshot(rows=rows), "2026-12-26 10:32")
        self.assertLess(page.height, 16_384 // 2)


class RenderTests(SimpleTestCase):
    def test_each_page_is_rendered_at_its_own_size(self):
        calls = []

        def renderer(document, *, width, height, **options):
            calls.append((width, height))
            return f"png-{len(calls)}".encode(), {}

        files = image.render(snapshot(16), "2026-12-26 10:32", renderer=renderer)
        self.assertEqual([(re.sub(r"_[0-9a-f]{8}_", "_", name), content) for name, content in files],
                         [("备货3021_共16个货品_1of2.png", b"png-1"), ("备货3021_共16个货品_2of2.png", b"png-2")])
        self.assertGreater(calls[0][1], calls[1][1])  # 第二页只有 1 行
        self.assertEqual(image.render(snapshot(1), "2026-12-26 10:32", renderer=renderer), [])
        self.assertEqual(len(calls), 2)

    def test_a_failed_render_is_an_inventory_error(self):
        def renderer(*args, **kwargs):
            raise CommandError("备货附图 生成失败或超时")

        with self.assertRaises(InventoryApiError) as context:
            image.render(snapshot(2), "2026-12-26 10:32", renderer=renderer)
        self.assertEqual(context.exception.status, 503)
