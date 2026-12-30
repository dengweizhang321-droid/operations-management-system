from __future__ import annotations

from datetime import date, timedelta
import hashlib
import io
from pathlib import Path
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile

from django.db.models import F
from django.test import SimpleTestCase, TestCase, override_settings

from netshop import weekly_report as wr
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow


def _bump_netshop_revision(seed: str) -> None:
    NetshopDataRevision.objects.get_or_create(
        domain="netshop",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{uuid4().hex}".encode("utf-8")).hexdigest(),
    )


def _make_batch(batch_id: str, source: str, dataset: str, platform: str, shop: str) -> None:
    NetshopImportBatch.objects.create(
        id=batch_id,
        source=source,
        dataset=dataset,
        platform=platform,
        shop_name=shop,
        file_name=f"{batch_id}.xlsx",
        file_size_bytes=512,
        file_hash=f"fh-{batch_id}",
        raw_file_hash=f"rfh-{batch_id}",
        content_hash=f"ch-{batch_id}",
        scope_key=f"sk-{batch_id}",
        status="completed",
        row_count=1,
        created_at="2026-12-01 10:00:00",
        completed_at="2026-12-01 10:05:00",
    )
    _bump_netshop_revision(f"batch:{batch_id}")


def _add_product_row(
    *,
    batch_id: str,
    source: str,
    dataset: str,
    platform: str,
    shop: str,
    bdate: date,
    prod_id: str = "SKU-1",
    prod_name: str = "商用净水机",
    visitors: int = 100,
    buyers: int = 5,
    qty: int = 5,
    sales_cents: int = 100_000,
) -> None:
    NetshopRow.objects.create(
        source_row_key=f"{batch_id}:{shop}:{bdate.isoformat()}:{prod_id}",
        source_row_hash=f"rh-{batch_id}-{bdate.isoformat()}-{prod_id}",
        first_import_batch_id=batch_id,
        last_import_batch_id=batch_id,
        source_row_number=1,
        source=source,
        dataset=dataset,
        platform=platform,
        shop_name=shop,
        business_date=bdate.isoformat(),
        sku_id=prod_id if platform == "京东" else "",
        spu_id=prod_id,
        product_code=prod_id,
        product_name=prod_name,
        visitors=visitors,
        transaction_customers=buyers,
        transaction_orders=buyers,
        transaction_quantity=qty,
        transaction_amount_cents=sales_cents,
        created_at="2026-12-01 10:00:00",
        updated_at="2026-12-01 10:00:00",
    )
    _bump_netshop_revision(f"row:{batch_id}:{bdate.isoformat()}:{prod_id}")


class SafeCellTests(SimpleTestCase):
    def test_formula_injection_escaping(self) -> None:
        self.assertEqual(wr.safe_cell("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(wr.safe_cell("+SUM(A1:A5)"), "'+SUM(A1:A5)")
        self.assertEqual(wr.safe_cell("-1+1"), "'-1+1")
        self.assertEqual(wr.safe_cell("@SUM(1,2)"), "'@SUM(1,2)")
        self.assertEqual(wr.safe_cell("\t=1"), "'\t=1")
        self.assertEqual(wr.safe_cell("  =1+1"), "'  =1+1")
        self.assertEqual(wr.safe_cell(-123.45), -123.45)
        self.assertEqual(wr.safe_cell(100), 100)
        self.assertEqual(wr.safe_cell("正常商品名"), "正常商品名")


class WeeklyReportWorkbookTests(TestCase):
    def tearDown(self) -> None:
        _bump_netshop_revision(f"teardown:{self.id()}")
        super().tearDown()

    def setUp(self) -> None:
        _make_batch("b-jd", "jd_sku_daily", "sku_daily", "京东", "志高商用设备旗舰店")
        _make_batch("b-tm", "tmall_product_daily", "spu_daily", "天猫", "天猫-志高亿玖专卖店")

        # Week 1: 2026-11-30 (Mon) .. 2026-12-06 (Sun) — complete 7 days for JD
        # Week 2: 2026-12-07 (Mon) .. 2026-12-13 (Sun) — complete 7 days for JD
        # Week 3: 2026-12-14 (Mon) .. 2026-12-20 (Sun) — only 5 days for JD (missing Sat & Sun!)
        self.w1_mon = date(2026, 11, 30)
        self.w2_mon = date(2026, 12, 7)
        self.w3_mon = date(2026, 12, 14)

        # Shop-level visitors come from the trade overview, not from adding up SKU visitors.
        _make_batch("b-jd-ov", "jd_shop_overview", "trade_overview", "京东", "志高商用设备旗舰店")
        for monday, days, buyers in ((self.w1_mon, 7, 4), (self.w2_mon, 7, 6), (self.w3_mon, 5, 5)):
            for i in range(days):
                _add_product_row(
                    batch_id="b-jd-ov",
                    source="jd_shop_overview",
                    dataset="trade_overview",
                    platform="京东",
                    shop="志高商用设备旗舰店",
                    bdate=monday + timedelta(days=i),
                    prod_id="",
                    visitors=100,
                    buyers=buyers,
                    sales_cents=999_999,
                )

        for i in range(7):
            d1 = self.w1_mon + timedelta(days=i)
            _add_product_row(
                batch_id="b-jd",
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop="志高商用设备旗舰店",
                bdate=d1,
                prod_id="SKU-1",
                prod_name="=HYPERLINK(\"http://bad.test\",\"危险商品\")",
                visitors=100,
                buyers=4,
                sales_cents=80_000,
            )
            NetshopPromotionShopDaily.objects.create(
                platform="京东",
                shop_name="志高商用设备旗舰店",
                business_date=d1.isoformat(),
                source="jd_promotion",
                spend_cents=10_000,
                impressions=1000,
                clicks=50,
                net_orders=3,
                net_transaction_amount_cents=40_000,
                source_batch_id="p-jd",
                rebuilt_at="2026-12-21 10:00:00",
            )

            d2 = self.w2_mon + timedelta(days=i)
            _add_product_row(
                batch_id="b-jd",
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop="志高商用设备旗舰店",
                bdate=d2,
                prod_id="SKU-1",
                prod_name="=HYPERLINK(\"http://bad.test\",\"危险商品\")",
                visitors=100,
                buyers=6,
                sales_cents=120_000,
            )
            NetshopPromotionShopDaily.objects.create(
                platform="京东",
                shop_name="志高商用设备旗舰店",
                business_date=d2.isoformat(),
                source="jd_promotion",
                spend_cents=12_000,
                impressions=1200,
                clicks=60,
                net_orders=5,
                net_transaction_amount_cents=60_000,
                source_batch_id="p-jd",
                rebuilt_at="2026-12-21 10:00:00",
            )

        # Week 3 has only 5 days (missing 2 days)
        for i in range(5):
            d3 = self.w3_mon + timedelta(days=i)
            _add_product_row(
                batch_id="b-jd",
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop="志高商用设备旗舰店",
                bdate=d3,
                prod_id="SKU-1",
                prod_name="=HYPERLINK(\"http://bad.test\",\"危险商品\")",
                visitors=100,
                buyers=5,
                sales_cents=100_000,
            )

    def test_single_shop_missing_day_non_comparable_and_ooxml_charts(self) -> None:
        raw_bytes, meta = wr.build_bytes(
            "志高商用设备旗舰店",
            end=date(2026, 12, 20),
        )
        rows = meta["weeklyRows"]
        self.assertEqual(len(rows), 3)

        # Week 1: complete, no prior week
        self.assertTrue(rows[0]["dataComplete"])
        self.assertAlmostEqual(rows[0]["conv"], 0.04, places=6)
        self.assertIsNone(rows[0]["sales_wow"])

        # Week 2: complete, prior week complete -> comparable WoW = +50%, conv = 0.06
        self.assertTrue(rows[1]["dataComplete"])
        self.assertAlmostEqual(rows[1]["conv"], 0.06, places=6)
        self.assertAlmostEqual(rows[1]["sales_wow"], 0.5, places=6)

        # Week 3: missing 2 days -> non-comparable, blank conv & blank WoW
        self.assertFalse(rows[2]["dataComplete"])
        self.assertFalse(rows[2]["comparable"])
        self.assertIn("不可比", rows[2]["comparableNote"])
        self.assertIsNone(rows[2]["sales_wow"])
        self.assertIsNone(rows[2]["conv"])

        # Verify generated .xlsx ZIP structure, native charts, and formula escaping
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = set(zf.namelist())
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/charts/chart1.xml", names)
            self.assertIn("xl/charts/chart2.xml", names)
            self.assertIn("xl/drawings/drawing1.xml", names)

            wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
            self.assertIn("日周报表对比", wb_xml)
            self.assertIn("付费推广报表", wb_xml)
            self.assertIn("口径说明", wb_xml)

            c1_xml = zf.read("xl/charts/chart1.xml").decode("utf-8")
            c2_xml = zf.read("xl/charts/chart2.xml").decode("utf-8")
            self.assertIn("<c:lineChart>", c1_xml)
            self.assertIn("<c:barChart>", c2_xml)
            # Ensure XML parses cleanly
            ET.fromstring(c1_xml)
            ET.fromstring(c2_xml)

            # Verify formula injection escaping in 单品表现 sheet (sheet4)
            prod_xml = zf.read("xl/worksheets/sheet4.xml").decode("utf-8")
            self.assertIn("'=HYPERLINK(", prod_xml)
            self.assertNotIn(">\"=HYPERLINK", prod_xml)

    def test_jd_visitors_are_deduplicated_and_blank_without_trade_overview(self) -> None:
        # The same 100 visitors also viewed a second SKU every day of week 2.
        for i in range(7):
            _add_product_row(
                batch_id="b-jd",
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop="志高商用设备旗舰店",
                bdate=self.w2_mon + timedelta(days=i),
                prod_id="SKU-2",
                visitors=100,
                buyers=2,
                sales_cents=30_000,
            )
        NetshopRow.objects.filter(
            dataset="trade_overview", business_date=self.w1_mon.isoformat()
        ).delete()
        _bump_netshop_revision("drop-overview-day")
        data = wr.collect_weekly_report_data("志高商用设备旗舰店", end=date(2026, 12, 13))
        w1, w2 = data["weeklyRows"]

        self.assertEqual((w2["visitors"], w2["buyers"]), (700, 42))
        self.assertEqual(w2["sales"], 10_500.0)
        self.assertAlmostEqual(w2["conv"], 0.06, places=6)

        # One day without an overview: visitors and conversion are blank, sales stay comparable.
        self.assertIsNone(w1["visitors"])
        self.assertIsNone(w1["conv"])
        self.assertEqual(w1["buyers"], 28)
        self.assertTrue(w1["comparable"])
        self.assertIn("缺1店日交易概况", w1["comparableNote"])
        self.assertIsNone(w2["visitors_wow"])
        self.assertIsNotNone(w2["sales_wow"])
        self.assertEqual(data["dailyRows"][0]["dayNote"], "缺交易概况(访客与转化率置空)")
        self.assertIsNone(data["dailyRows"][0]["visitors"])
        self.assertEqual(data["dailyRows"][1]["visitors"], 100)

    def test_mixed_jd_tmall_blanks_conversion_rate(self) -> None:
        # Populate complete 7 days for Tmall on Week 2 as well
        for i in range(7):
            d2 = self.w2_mon + timedelta(days=i)
            _add_product_row(
                batch_id="b-tm",
                source="tmall_product_daily",
                dataset="spu_daily",
                platform="天猫",
                shop="天猫-志高亿玖专卖店",
                bdate=d2,
                prod_id="SPU-TM-1",
                prod_name="天猫饮水机",
                visitors=200,
                buyers=10,
                sales_cents=150_000,
            )

        raw_bytes, meta = wr.build_bytes(
            shops=["志高商用设备旗舰店", "天猫-志高亿玖专卖店"],
            end=date(2026, 12, 13),
        )
        self.assertTrue(meta["mixedJdTmall"])
        for row in meta["weeklyRows"]:
            self.assertIsNone(row["visitors"])
            self.assertIsNone(row["conv"])
            self.assertIsNone(row["visitors_wow"])
        self.assertTrue(raw_bytes.startswith(b"PK"))

    def test_archive_monday_weekly_report_dry_run_and_upload(self) -> None:
        res_dry = wr.archive_monday_weekly_report(
            "志高商用设备旗舰店",
            end=date(2026, 12, 13),
            dry_run=True,
        )
        self.assertEqual(res_dry["status"], "dry_run_ok")
        self.assertGreater(res_dry["sizeBytes"], 1000)

        uploaded_calls = []

        def fake_uploader(path: Path, *, file_name: str | None = None, folder_id: str | None = None):
            uploaded_calls.append((path.exists(), file_name, folder_id))
            return {"fileName": file_name, "receipt": {"dentryUuid": "node-123"}}

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "monday.xlsx"
            res_arch = wr.archive_monday_weekly_report(
                "志高商用设备旗舰店",
                end=date(2026, 12, 13),
                output_path=out_path,
                folder_id="folder-99",
                uploader=fake_uploader,
            )
            self.assertEqual(res_arch["status"], "archived")
            self.assertTrue(out_path.is_file())
            self.assertEqual(len(uploaded_calls), 1)
            self.assertEqual(uploaded_calls[0][1], res_arch["filename"])
            self.assertEqual(uploaded_calls[0][2], "folder-99")

    def test_openpyxl_chart_builder_path_with_stub(self) -> None:
        charts_added = []

        class FakeCell:
            def __init__(self, row, col, value=None):
                self.row, self.column, self.value = row, col, value
                self.font = self.fill = self.alignment = self.border = self.number_format = None

        class FakeDim:
            width = 12

        class FakeSheet:
            def __init__(self, title):
                self.title = title
                self.cells = {}
                self.charts = []
                self.freeze_panes = None
                self.sheet_state = "visible"
                self.column_dimensions = {}

            def cell(self, row, column, value=None):
                c = self.cells.get((row, column))
                if c is None:
                    c = FakeCell(row, column, value)
                    self.cells[(row, column)] = c
                elif value is not None:
                    c.value = value
                return c

            def add_chart(self, chart, anchor):
                self.charts.append((chart, anchor))
                charts_added.append((self.title, type(chart).__name__, anchor))

            def __setattr__(self, name, value):
                super().__setattr__(name, value)

        class FakeColDims(dict):
            def __missing__(self, key):
                d = FakeDim()
                self[key] = d
                return d

        class FakeWorkbook:
            def __init__(self):
                self.active = FakeSheet("Sheet")
                self.sheets = [self.active]

            def remove(self, ws):
                if ws in self.sheets:
                    self.sheets.remove(ws)

            def create_sheet(self, title):
                ws = FakeSheet(title)
                ws.column_dimensions = FakeColDims()
                self.sheets.append(ws)
                return ws

            def save(self, buf):
                buf.write(b"PK\x03\x04fake-openpyxl")

        class FakeChart:
            def __init__(self):
                self.title = ""
                self.height = self.width = 0
                self.data = []
                self.cats = None

            def add_data(self, ref, titles_from_data=False):
                self.data.append((ref, titles_from_data))

            def set_categories(self, ref):
                self.cats = ref

        class LineChart(FakeChart):
            pass

        class BarChart(FakeChart):
            pass

        class Reference:
            def __init__(self, ws, min_col, min_row, max_row):
                self.args = (ws.title, min_col, min_row, max_row)

        fake_openpyxl = ModuleType("openpyxl")
        fake_openpyxl.Workbook = FakeWorkbook
        fake_chart_mod = ModuleType("openpyxl.chart")
        fake_chart_mod.LineChart = LineChart
        fake_chart_mod.BarChart = BarChart
        fake_chart_mod.Reference = Reference
        fake_styles = ModuleType("openpyxl.styles")
        for cls_name in ("Alignment", "Border", "Font", "PatternFill", "Side"):
            setattr(fake_styles, cls_name, lambda *a, **kw: (a, kw))
        fake_utils = ModuleType("openpyxl.utils")
        fake_utils.get_column_letter = lambda idx: chr(64 + idx)

        old_modules = {k: sys.modules.get(k) for k in ("openpyxl", "openpyxl.chart", "openpyxl.styles", "openpyxl.utils")}
        sys.modules.update(
            {
                "openpyxl": fake_openpyxl,
                "openpyxl.chart": fake_chart_mod,
                "openpyxl.styles": fake_styles,
                "openpyxl.utils": fake_utils,
            }
        )
        try:
            raw_bytes, meta = wr.build_bytes("志高商用设备旗舰店", end=date(2026, 12, 13))
        finally:
            for k, v in old_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        self.assertEqual(meta["engine"], "openpyxl")
        self.assertTrue(raw_bytes.startswith(b"PK"))
        self.assertIn(("日周报表对比", "LineChart", "B6"), charts_added)
        self.assertIn(("日周报表对比", "BarChart", "I6"), charts_added)
        self.assertIn(("付费推广报表", "BarChart", "B5"), charts_added)

        # Verify > CHART_WEEKS (e.g. 10 weeks) slices BOTH data and categories to CHART_WEEKS (8 rows)
        extra_start = self.w1_mon - timedelta(days=7 * 8)
        for wk_i in range(8):
            mon_i = extra_start + timedelta(days=7 * wk_i)
            for d_off in range(7):
                _add_product_row(
                    batch_id="b-jd",
                    source="jd_sku_daily",
                    dataset="sku_daily",
                    platform="京东",
                    shop="志高商用设备旗舰店",
                    bdate=mon_i + timedelta(days=d_off),
                    prod_id="SKU-1",
                    visitors=100,
                    buyers=5,
                    sales_cents=90_000,
                )

        captured_refs = []

        class CapturingLineChart(LineChart):
            def add_data(self, ref, titles_from_data=False):
                captured_refs.append(("LineChart.data", ref.args, titles_from_data))
                super().add_data(ref, titles_from_data=titles_from_data)

            def set_categories(self, ref):
                captured_refs.append(("LineChart.cat", ref.args))
                super().set_categories(ref)

        class CapturingBarChart(BarChart):
            def add_data(self, ref, titles_from_data=False):
                captured_refs.append(("BarChart.data", ref.args, titles_from_data))
                super().add_data(ref, titles_from_data=titles_from_data)

            def set_categories(self, ref):
                captured_refs.append(("BarChart.cat", ref.args))
                super().set_categories(ref)

        fake_chart_mod.LineChart = CapturingLineChart
        fake_chart_mod.BarChart = CapturingBarChart
        sys.modules.update(
            {
                "openpyxl": fake_openpyxl,
                "openpyxl.chart": fake_chart_mod,
                "openpyxl.styles": fake_styles,
                "openpyxl.utils": fake_utils,
            }
        )
        try:
            _bytes10, meta10 = wr.build_bytes("志高商用设备旗舰店", end=date(2026, 12, 13))
        finally:
            for k, v in old_modules.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        self.assertEqual(meta10["weeks"], 10)
        # 日周报表对比: rows 3..12 -> last 8 weeks are rows 5..12
        self.assertIn(("LineChart.data", ("日周报表对比", 5, 5, 12), False), captured_refs)
        self.assertIn(("LineChart.cat", ("日周报表对比", 1, 5, 12)), captured_refs)
        self.assertIn(("BarChart.data", ("日周报表对比", 5, 5, 12), False), captured_refs)
        self.assertIn(("BarChart.data", ("日周报表对比", 10, 5, 12), False), captured_refs)
        self.assertIn(("BarChart.cat", ("日周报表对比", 1, 5, 12)), captured_refs)
        # 付费推广报表: rows 2..11 -> last 8 weeks are rows 4..11
        self.assertIn(("BarChart.data", ("付费推广报表", 2, 4, 11), False), captured_refs)
        self.assertIn(("BarChart.cat", ("付费推广报表", 1, 4, 11)), captured_refs)

    def test_jd_shop_overview_fallback_and_split_role_cs_http(self) -> None:
        _make_batch("b-ov", "jd_shop_overview", "trade_overview", "京东", "新自营店")
        mon = date(2026, 12, 7)
        for i in range(7):
            _add_product_row(
                batch_id="b-ov",
                source="jd_shop_overview",
                dataset="trade_overview",
                platform="京东",
                shop="新自营店",
                bdate=mon + timedelta(days=i),
                prod_id="",
                visitors=50,
                buyers=5,
                sales_cents=50_000,
            )

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return (
                    '{"title":"《24h 慢响应与未转化高频问题榜》",'
                    '"byGroup":{"all":{"sessions":12,"uniqueCustomers":10,'
                    '"avgFirstResponseSeconds":21.5,"slowCount":1,"slowRate":0.0833,'
                    '"convertedCount":4,"notConvertedCount":8}}}'
                ).encode("utf-8")

        seen_requests = []

        def fake_urlopen(req, timeout=8):
            seen_requests.append((req.full_url, req.get_method(), dict(req.header_items())))
            return FakeResp()

        with (
            override_settings(DJANGO_PROCESS_ROLE="netshop_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "x" * 40}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            data = wr.collect_weekly_report_data("新自营店", end=date(2026, 12, 13))

        self.assertEqual(len(data["weeklyRows"]), 1)
        self.assertEqual(data["weeklyRows"][0]["sales"], 3500.0)
        self.assertEqual(data["weeklyRows"][0]["visitors"], 350)
        self.assertAlmostEqual(data["weeklyRows"][0]["conv"], 0.1, places=6)
        self.assertEqual(len(seen_requests), 1)
        url, method, headers = seen_requests[0]
        self.assertEqual(method, "GET")
        self.assertIn("127.0.0.1:8071/api/customer-service/insights", url)
        self.assertIn("weeklyDigest=1", url)
        self.assertIn("X-teruisi-signature", {k.capitalize(): v for k, v in headers.items()})
        self.assertEqual(data["csInsights"]["byGroup"]["all"]["sessions"], 12)

    def test_pure_ooxml_iso29500_chart_axes_emu_styles_and_third_promo_chart(self) -> None:
        with patch.dict(sys.modules, {"openpyxl": None}):
            raw_bytes, meta = wr.build_bytes("志高商用设备旗舰店", end=date(2026, 12, 13))
        self.assertEqual(meta["engine"], "pure_ooxml")

        ns = {
            "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
            "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
            "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
            "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        }
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = set(zf.namelist())
            # Sheet 1 (drawing1: chart1 + chart2) and Sheet 3 付费推广报表 (drawing2: chart3)
            for required in (
                "xl/charts/chart1.xml",
                "xl/charts/chart2.xml",
                "xl/charts/chart3.xml",
                "xl/drawings/drawing1.xml",
                "xl/drawings/drawing2.xml",
                "xl/drawings/_rels/drawing1.xml.rels",
                "xl/drawings/_rels/drawing2.xml.rels",
                "xl/worksheets/_rels/sheet1.xml.rels",
                "xl/worksheets/_rels/sheet3.xml.rels",
            ):
                self.assertIn(required, names)

            sheet3_rels = zf.read("xl/worksheets/_rels/sheet3.xml.rels").decode("utf-8")
            self.assertIn("../drawings/drawing2.xml", sheet3_rels)

            # Every chart must satisfy ISO/IEC 29500 catAx & valAx required child elements
            for chart_path in ("xl/charts/chart1.xml", "xl/charts/chart2.xml", "xl/charts/chart3.xml"):
                root = ET.fromstring(zf.read(chart_path))
                cat_ax = root.find(".//c:catAx", ns)
                val_ax = root.find(".//c:valAx", ns)
                self.assertIsNotNone(cat_ax, chart_path)
                self.assertIsNotNone(val_ax, chart_path)
                for ax in (cat_ax, val_ax):
                    self.assertIsNotNone(ax.find("c:majorTickMark", ns), chart_path)
                    self.assertIsNotNone(ax.find("c:minorTickMark", ns), chart_path)
                    self.assertIsNotNone(ax.find("c:tickLblPos", ns), chart_path)
                    self.assertIsNotNone(ax.find("c:crossAx", ns), chart_path)
                    self.assertIsNotNone(ax.find("c:crosses", ns), chart_path)
                cross_between = val_ax.find("c:crossBetween", ns)
                self.assertIsNotNone(cross_between, chart_path)
                self.assertEqual(cross_between.attrib.get("val"), "between")

            # Every drawing anchor must have non-zero EMU extents (never cx="0" cy="0")
            for draw_path in ("xl/drawings/drawing1.xml", "xl/drawings/drawing2.xml"):
                d_root = ET.fromstring(zf.read(draw_path))
                exts = d_root.findall(".//xdr:ext", ns) + d_root.findall(".//a:ext", ns)
                self.assertGreaterEqual(len(exts), 1, draw_path)
                for ext_el in exts:
                    self.assertGreater(int(ext_el.attrib["cx"]), 0, draw_path)
                    self.assertGreater(int(ext_el.attrib["cy"]), 0, draw_path)

            # styles.xml must define #,##0, #,##0.00, and 0.00% number formats and apply them to cells
            styles_xml = zf.read("xl/styles.xml").decode("utf-8")
            self.assertIn('formatCode="#,##0"', styles_xml)
            self.assertIn('formatCode="#,##0.00"', styles_xml)
            self.assertIn('formatCode="0.00%"', styles_xml)
            s_root = ET.fromstring(styles_xml)
            self.assertGreaterEqual(len(s_root.findall(".//s:cellXfs/s:xf", ns)), 7)

            sheet1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            # Percentage style index s="8" and currency style index s="6" applied to data cells
            self.assertIn('s="6"', sheet1_xml)
            self.assertIn('s="8"', sheet1_xml)

    @patch.dict(
        "os.environ",
        {
            "TERUISI_DJANGO_INTERNAL_SECRET": "s" * 40,
            "TERUISI_DWS_BRIDGE_URL": "http://127.0.0.1:5792",
            "TERUISI_DWS_BRIDGE_SECRET": "b" * 32,
        },
    )
    def test_drive_upload_prefers_5792_dws_bridge_and_archive_view_maps_command_error(self) -> None:
        import json
        from django.core.management.base import CommandError
        from access_control.models import AppUser
        from netshop.models import NetshopWriteAuthority
        from django.utils import timezone
        from sales.tests.factories import TEST_SECRET, signed_headers

        bridge_calls = []

        class FakeBridgeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return json.dumps({"ok": True, "result": {"nodeId": "bridge-999"}}).encode("utf-8")

        def fake_urlopen(req, timeout=45):
            bridge_calls.append((req.full_url, req.get_method(), dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
            return FakeBridgeResp()

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "weekly.xlsx"
            sample.write_bytes(b"PK\x03\x04test")
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                receipt = wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld-1")

        self.assertEqual(receipt["receipt"]["nodeId"], "bridge-999")
        self.assertEqual(len(bridge_calls), 1)
        self.assertIn("127.0.0.1:5792/drive/upload", bridge_calls[0][0])
        self.assertIn("X-teruisi-signature", {k.capitalize(): v for k, v in bridge_calls[0][2].items()})
        self.assertEqual(bridge_calls[0][3]["folderId"], "fld-1")
        self.assertNotIn("filePath", bridge_calls[0][3])

        # Verify POST /api/netshop/weekly-report/archive catches CommandError into 502 JSON instead of 500
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid4(),
            cutover_id="wr-err-test",
            migration_verify_run_id="wr-err-test",
            activated_at=timezone.now(),
        )
        AppUser.objects.update_or_create(
            email="admin@example.test",
            defaults={
                "display_name": "Admin",
                "role_id": "admin",
                "status": "active",
                "scope": None,
                "version": 1,
                "created_at": timezone.now(),
                "updated_at": timezone.now(),
            },
        )
        body = json.dumps({"shop": "志高商用设备旗舰店", "end": "2026-12-13", "dryRun": False}).encode("utf-8")
        with (
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch(
                "netshop.weekly_report.archive_monday_weekly_report",
                side_effect=CommandError("上传周报到钉盘失败：DWS 未登录"),
            ),
        ):
            resp = self.client.post(
                "/api/netshop/weekly-report/archive",
                data=body,
                content_type="application/json; charset=utf-8",
                headers=signed_headers(
                    "/api/netshop/weekly-report/archive",
                    method="POST",
                    body=body,
                    email="admin@example.test",
                    secret=TEST_SECRET,
                    request_id="wr-cmd-err-502",
                ),
            )
        self.assertEqual(resp.status_code, 502, resp.content)
        self.assertEqual(resp.json()["code"], "drive_upload_failed")

    def test_weekly_report_includes_confirmed_excl_deductions_without_faking_day_coverage(self) -> None:
        from django.utils import timezone
        from netshop import exclusions
        from netshop.models import NetshopWriteAuthority

        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid4(),
            cutover_id="wr-excl-test",
            migration_verify_run_id="wr-excl-test",
            activated_at=timezone.now(),
        )
        # Seed a real promotion row on Week 2 Monday (2026-12-07) so EXCL| rebuilds NetshopPromotionShopDaily
        _make_batch("b-jd-promo", "jd_promotion", "ad", "京东", "志高商用设备旗舰店")
        NetshopRow.objects.create(
            source_row_key="b-jd-promo:志高商用设备旗舰店:2026-12-07:SKU-1",
            source_row_hash="rh-promo-w2-d0",
            first_import_batch_id="b-jd-promo",
            last_import_batch_id="b-jd-promo",
            source_row_number=1,
            source="jd_promotion",
            dataset="ad",
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date="2026-12-07",
            sku_id="SKU-1",
            spu_id="SKU-1",
            product_code="SKU-1",
            product_name="商用净水机",
            spend_cents=12_000,
            impressions=1200,
            clicks=60,
            net_orders=5,
            net_transaction_amount_cents=60_000,
            metrics_json={"spendCents": 12_000, "impressions": 1200, "clicks": 60, "netOrders": 5, "netTransactionAmountCents": 60_000},
            raw_json={},
            created_at="2026-12-21 10:00:00",
            updated_at="2026-12-21 10:00:00",
        )
        _bump_netshop_revision("wr-excl-seed-promo")

        # 1) Confirmed EXCL| on Week 2 Monday (2026-12-07): deduct 200元 sales, 10 UV, 1 buyer, 20元 ad spend!
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-12-07",
                "codeType": "sku",
                "code": "SKU-1",
                "salesDeductCents": 20_000,  # 200元
                "qtyDeduct": 1,
                "uvDeduct": 10,
                "buyersDeduct": 1,
                "adSpendDeductCents": 2_000,  # 20元
                "triggerSource": "jackyun_flag",
                "draftId": "wr-excl-w2",
            },
            actor_email="admin@example.test",
        )

        # 2) Confirmed EXCL| on Week 3 Saturday (2026-12-19) where NO real daily data exists!
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-12-19",
                "codeType": "sku",
                "code": "SKU-1",
                "salesDeductCents": 10_000,
                "qtyDeduct": 1,
                "triggerSource": "brush_warehouse",
                "warehouse": "刷刷仓",
                "draftId": "wr-excl-w3-missing-day",
            },
            actor_email="admin@example.test",
        )

        data = wr.collect_weekly_report_data("志高商用设备旗舰店", end=date(2026, 12, 20))
        by_mon = {row["monday"]: row for row in data["weeklyRows"]}

        # Week 2 originally: sales = 7 * 1200 = 8400, visitors = 700, buyers = 42, ad_spend = 7 * 120 = 840
        # After confirmed EXCL| (-200 sales, -10 UV, -1 buyer, -20 ad_spend):
        w2 = by_mon[self.w2_mon]
        self.assertTrue(w2["dataComplete"])
        self.assertAlmostEqual(w2["sales"], 8200.0, places=2)
        self.assertEqual(w2["visitors"], 690)
        self.assertEqual(w2["buyers"], 41)
        self.assertAlmostEqual(w2["ad_spend"], 820.0, places=2)
        self.assertAlmostEqual(w2["ad_ratio"], 820.0 / 8200.0, places=6)

        # Week 3 originally had ONLY 5 real days (Mon..Fri); EXCL| on Saturday (2026-12-19) MUST NOT fake coverage!
        w3 = by_mon[self.w3_mon]
        self.assertFalse(w3["dataComplete"])
        self.assertEqual(w3["coveredPairs"], 5)
        self.assertEqual(w3["missingDaysCount"], 2)
        self.assertIsNone(w3["conv"])

        # Top products for Week 2 also reflects the -200 sales deduction (8400 - 200 = 8200)
        top_w2 = wr._load_top_products([("志高商用设备旗舰店", "京东")], self.w2_mon, self.w2_mon + timedelta(days=6))
        self.assertEqual(len(top_w2), 1)
        self.assertAlmostEqual(top_w2[0]["sales"], 8200.0, places=2)
        self.assertEqual(top_w2[0]["visitors"], 690)

        # Top products for Week 3 still sees has_missing=True (5 real days < 7) -> conv stays None!
        top_w3 = wr._load_top_products([("志高商用设备旗舰店", "京东")], self.w3_mon, self.w3_mon + timedelta(days=6))
        self.assertIsNone(top_w3[0]["conv"])

    def test_resolve_report_shops_and_latest_week_exclude_auxiliary_and_fake_shops(self) -> None:
        # Seed a real Tmall shop on Week 2 so both real platforms are represented.
        _add_product_row(
            batch_id="b-tm",
            source="tmall_product_daily",
            dataset="spu_daily",
            platform="天猫",
            shop="天猫-志高亿玖专卖店",
            bdate=self.w2_mon,
            prod_id="SPU-TM-REAL",
            visitors=80,
            buyers=4,
            sales_cents=60_000,
        )

        # Seed auxiliary / non-storefront sources & fake shop name with a LATER business_date (Sunday 2026-12-27)
        later_sunday = date(2026, 12, 27)
        for batch_id, source, shop in (
            ("b-aux-b2b", "jd_b2b", "京东企业购伪店"),
            ("b-aux-selfop", "inv_selfop", "自营入仓监控伪店"),
            ("b-aux-jky", "jackyun_shop_goods", "吉客云网店商品"),
            ("b-fake-jky-name", "jd_sku_daily", "吉客云网店商品"),
        ):
            _make_batch(batch_id, source, "sku_daily", "京东", shop)
            _add_product_row(
                batch_id=batch_id,
                source=source,
                dataset="sku_daily",
                platform="京东",
                shop=shop,
                bdate=later_sunday,
                prod_id=f"AUX-{batch_id}",
                visitors=999,
                buyers=99,
                sales_cents=999_999,
            )

        # Seed a non-daily-dataset shop (product_master only, no sku_daily/spu_daily/trade_overview)
        _make_batch("b-master-only", "jd_product_master", "product_master", "京东", "仅有主数据伪店")
        _add_product_row(
            batch_id="b-master-only",
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop="仅有主数据伪店",
            bdate=self.w2_mon,
            prod_id="SKU-MASTER-ONLY",
            visitors=0,
            buyers=0,
            sales_cents=0,
        )

        # Seed an earlier jd_b2b row on a REAL shop so earliest_str must NOT be pulled earlier!
        _make_batch("b-real-shop-b2b", "jd_b2b", "sku_daily", "京东", "志高商用设备旗舰店")
        _add_product_row(
            batch_id="b-real-shop-b2b",
            source="jd_b2b",
            dataset="sku_daily",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=date(2026, 10, 5),
            prod_id="SKU-B2B-OLD",
            visitors=10,
            buyers=1,
            sales_cents=10_000,
        )

        resolved = wr.resolve_report_shops()
        self.assertEqual(
            resolved,
            [("志高商用设备旗舰店", "京东"), ("天猫-志高亿玖专卖店", "天猫")],
        )
        self.assertEqual(wr.resolve_report_shops(shop="仅有主数据伪店"), [])
        self.assertEqual(wr.resolve_report_shops(shop="吉客云网店商品"), [])
        self.assertEqual(wr.resolve_report_shops(shop="京东企业购伪店"), [])
        self.assertEqual(
            wr.resolve_report_shops(shops=["志高商用设备旗舰店", "吉客云网店商品", "自营入仓监控伪店"]),
            [("志高商用设备旗舰店", "京东")],
        )
        # Real shops' latest date is 2026-12-18 (Friday of W3) -> latest complete Sunday is 2026-12-13, NOT 2026-12-27!
        self.assertEqual(wr.latest_full_week_end(), date(2026, 12, 13))
        # Earlier jd_b2b row on 志高商用设备旗舰店 must NOT pull earliest_str earlier and create leading empty weeks!
        data = wr.collect_weekly_report_data("志高商用设备旗舰店", end=date(2026, 12, 13))
        self.assertEqual([row["monday"] for row in data["weeklyRows"]], [self.w1_mon, self.w2_mon])

    def test_extract_safe_drive_archive_info_and_archive_strip_signed_urls_and_local_paths(self) -> None:
        self.assertIsNone(wr.extract_safe_drive_archive_info(None))
        self.assertIsNone(wr.extract_safe_drive_archive_info("not-a-dict"))

        clean = wr.extract_safe_drive_archive_info(
            {
                "channel": "dws_bridge",
                "receipt": {
                    "result": {
                        "folderPath": "我的钉盘/网店周报",
                        "folderId": "fld_123",
                        "nodeId": "node_456",
                        "spaceId": "sp_789",
                    }
                },
            }
        )
        self.assertEqual(
            clean,
            {
                "folderPath": "我的钉盘/网店周报",
                "folderId": "fld_123",
                "nodeId": "node_456",
                "spaceId": "sp_789",
                "displayText": "我的钉盘/网店周报（目录ID: fld_123 | 节点ID: node_456 | 空间ID: sp_789）",
            },
        )

        # Signed URLs, OSSAccessKeyId/Signature/token params, and local temp paths must be stripped completely.
        dirty = wr.extract_safe_drive_archive_info(
            {
                "channel": "dws_bridge",
                "filePath": "/tmp/teruisi-netshop-weekly-abc/weekly.xlsx",
                "receipt": {
                    "folderPath": "/tmp/teruisi-netshop-weekly-abc/weekly.xlsx",
                    "directoryPath": "https://oss.example.invalid/weekly.xlsx?OSSAccessKeyId=LTAI99&Signature=secretSig&Expires=9999999",
                    "parentPath": "/Users/zhang/private/weekly.xlsx",
                    "dirPath": "我的钉盘/周报?token=secretToken",
                    "folderId": "https://evil.invalid?Signature=abc",
                    "nodeId": "node-bad?token=xyz",
                    "dentry": {
                        "dentryId": "node_safe_456",
                        "parentId": "-invalid-dash",
                    },
                },
            },
            requested_folder_id="fld_safe_123",
        )
        self.assertEqual(dirty["folderPath"], "")
        self.assertEqual(dirty["folderId"], "fld_safe_123")
        self.assertEqual(dirty["nodeId"], "node_safe_456")
        self.assertEqual(dirty["displayText"], "指定钉盘目录（目录ID: fld_safe_123 | 节点ID: node_safe_456）")
        for forbidden in ("http://", "https://", "OSSAccessKeyId", "Signature", "token", "/tmp/", "/Users/", "teruisi-netshop-weekly-"):
            self.assertNotIn(forbidden, str(dirty))

        # dry_run returns driveArchive=None
        res_dry = wr.archive_monday_weekly_report("志高商用设备旗舰店", end=date(2026, 12, 13), dry_run=True)
        self.assertIsNone(res_dry["driveArchive"])

        # archive_monday_weekly_report populates clean driveArchive even when uploader returns dirty fields
        def dirty_uploader(_path: Path, *, file_name: str | None = None, folder_id: str | None = None):
            return {
                "fileName": file_name,
                "downloadUrl": "https://dl.example.invalid/a.xlsx?OSSAccessKeyId=LTAI&Signature=topsecret&token=tok",
                "receipt": {
                    "folderPath": "/var/folders/xx/teruisi-dws-up-123/a.xlsx",
                    "data": {
                        "folderName": "网店周报归档",
                        "nodeId": "node_weekly_88",
                    },
                },
            }

        res_arch = wr.archive_monday_weekly_report(
            "志高商用设备旗舰店",
            end=date(2026, 12, 13),
            folder_id="fld_weekly_01",
            uploader=dirty_uploader,
        )
        self.assertEqual(
            res_arch["driveArchive"],
            {
                "folderPath": "网店周报归档",
                "folderId": "fld_weekly_01",
                "nodeId": "node_weekly_88",
                "spaceId": "",
                "displayText": "网店周报归档（目录ID: fld_weekly_01 | 节点ID: node_weekly_88）",
            },
        )
        for forbidden in ("http://", "https://", "OSSAccessKeyId", "Signature", "token", "/var/", "teruisi-dws-up-"):
            self.assertNotIn(forbidden, str(res_arch["driveArchive"]))

        # Real dws drive upload nesting (receipt.data.data.file) with Base64 == nodeId & int spaceId
        nested_file = wr.extract_safe_drive_archive_info(
            {
                "channel": "dws_bridge",
                "receipt": {
                    "data": {
                        "data": {
                            "file": {
                                "nodeId": "ZGVudHJ5MTIz==",
                                "parentId": "fld_nested_1",
                                "spaceId": 987654,
                            }
                        }
                    }
                },
            }
        )
        self.assertEqual(
            nested_file,
            {
                "folderPath": "",
                "folderId": "fld_nested_1",
                "nodeId": "ZGVudHJ5MTIz==",
                "spaceId": "987654",
                "displayText": "指定钉盘目录（目录ID: fld_nested_1 | 节点ID: ZGVudHJ5MTIz== | 空间ID: 987654）",
            },
        )

        # /v1/dws drive.archive_file nesting (receipt.result.upload.data.file) + folderName
        nested_v1 = wr.extract_safe_drive_archive_info(
            {
                "channel": "dws_bridge",
                "receipt": {
                    "result": {
                        "folderName": "网店周会归档",
                        "folderId": "fld_v1_9",
                        "upload": {
                            "data": {
                                "file": {
                                    "fileId": "file_b64_ok==",
                                    "spaceId": 123456,
                                }
                            }
                        },
                    }
                },
            }
        )
        self.assertEqual(
            nested_v1,
            {
                "folderPath": "网店周会归档",
                "folderId": "fld_v1_9",
                "nodeId": "file_b64_ok==",
                "spaceId": "123456",
                "displayText": "网店周会归档（目录ID: fld_v1_9 | 节点ID: file_b64_ok== | 空间ID: 123456）",
            },
        )

        # Reject file://, oss://, //share, #anchor, ~/home, teruisi-dws-upload- paths and bool/non-positive ints
        for bad_path in (
            "file:///tmp/weekly.xlsx",
            "oss://bucket/weekly.xlsx",
            "//internal-host/share/weekly",
            "#fragment-path",
            "~/Documents/weekly",
            "teruisi-dws-upload-xyz/weekly.xlsx",
        ):
            cleaned_bad = wr.extract_safe_drive_archive_info(
                {"receipt": {"folderPath": bad_path, "spaceId": True, "nodeId": 0}}
            )
            self.assertEqual(cleaned_bad["folderPath"], "", bad_path)
            self.assertEqual(cleaned_bad["spaceId"], "")
            self.assertEqual(cleaned_bad["nodeId"], "")
            self.assertEqual(cleaned_bad["displayText"], "钉盘默认归档目录")

    @patch.dict(
        "os.environ",
        {
            "TERUISI_DWS_BRIDGE_URL": "http://127.0.0.1:5792",
            "TERUISI_DWS_BRIDGE_SECRET": "b" * 32,
        },
    )
    def test_dws_bridge_loopback_uses_no_proxy_opener_when_urlopen_unpatched(self) -> None:
        import json

        opened_reqs = []

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return json.dumps({"ok": True, "result": {"nodeId": "n-noproxy"}}).encode("utf-8")

        class FakeOpener:
            def open(self, req, timeout=45):
                opened_reqs.append((req.full_url, timeout))
                return FakeResp()

        built_handlers = []

        def fake_build_opener(*handlers):
            built_handlers.extend(handlers)
            return FakeOpener()

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "weekly.xlsx"
            sample.write_bytes(b"PK\x03\x04test")
            with patch("urllib.request.build_opener", side_effect=fake_build_opener):
                receipt = wr._upload_via_dws_bridge(sample, file_name="weekly.xlsx", folder_id="fld_np")

        self.assertEqual(receipt["receipt"]["nodeId"], "n-noproxy")
        self.assertEqual(len(opened_reqs), 1)
        self.assertIn("127.0.0.1:5792/drive/upload", opened_reqs[0][0])
        self.assertEqual(opened_reqs[0][1], 65)
        self.assertEqual(len(built_handlers), 1)
        self.assertEqual(getattr(built_handlers[0], "proxies", None), {})

    @patch.dict(
        "os.environ",
        {
            "TERUISI_DWS_BRIDGE_URL": "http://127.0.0.1:5792",
            "TERUISI_DWS_BRIDGE_SECRET": "b" * 32,
        },
    )
    def test_dws_bridge_timeout_raises_504_without_fallback_while_connection_refused_falls_back(self) -> None:
        import http.client
        import json
        import urllib.error
        from netshop.errors import NetshopApiError

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "weekly.xlsx"
            sample.write_bytes(b"PK\x03\x04test")

            # 1) Direct TimeoutError and URLError(TimeoutError) must raise 504 dws_bridge_timeout
            #    and NEVER trigger upload_file_to_drive fallback (preventing duplicate upload).
            for exc in (TimeoutError("read timed out"), urllib.error.URLError(TimeoutError("connect timed out"))):
                seen_timeouts = []
                seen_payloads = []

                def _timeout_urlopen(req, timeout=0):
                    seen_timeouts.append(timeout)
                    seen_payloads.append(json.loads(req.data.decode("utf-8")))
                    raise exc

                with (
                    patch("urllib.request.urlopen", side_effect=_timeout_urlopen),
                    patch("netshop.weekly_report.upload_file_to_drive") as fallback_mock,
                ):
                    with self.assertRaises(NetshopApiError) as ctx:
                        wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_to")
                self.assertEqual(ctx.exception.code, "dws_bridge_timeout")
                self.assertEqual(ctx.exception.status, 504)
                self.assertEqual(seen_timeouts, [65])
                self.assertNotIn("filePath", seen_payloads[0])
                fallback_mock.assert_not_called()

            # 2) Mid-flight disconnects / protocol errors (RemoteDisconnected, ConnectionResetError,
            #    BrokenPipeError, ConnectionAbortedError, IncompleteRead, URLError(RemoteDisconnected))
            #    must fail closed with 504 dws_bridge_result_unknown and NEVER trigger fallback.
            for exc in (
                http.client.RemoteDisconnected("Remote end closed connection without response"),
                ConnectionResetError(54, "Connection reset by peer"),
                BrokenPipeError(32, "Broken pipe"),
                ConnectionAbortedError(53, "Software caused connection abort"),
                http.client.IncompleteRead(b"partial"),
                urllib.error.URLError(http.client.RemoteDisconnected("closed")),
            ):
                with (
                    patch("urllib.request.urlopen", side_effect=exc),
                    patch("netshop.weekly_report.upload_file_to_drive") as fallback_mock,
                ):
                    with self.assertRaises(NetshopApiError) as ctx_disc:
                        wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_disc")
                self.assertEqual(ctx_disc.exception.code, "dws_bridge_result_unknown", type(exc).__name__)
                self.assertEqual(ctx_disc.exception.status, 504, type(exc).__name__)
                fallback_mock.assert_not_called()

            # 3) 404 fallback to /v1/dws hitting TimeoutError or RemoteDisconnected must also fail closed with 504.
            for v1_exc, expected_code in (
                (urllib.error.URLError(TimeoutError("v1 timed out")), "dws_bridge_timeout"),
                (http.client.RemoteDisconnected("v1 closed"), "dws_bridge_result_unknown"),
            ):
                def _404_then_err(req, timeout=0, _err=v1_exc):
                    if req.full_url.endswith("/drive/upload"):
                        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found"))
                    raise _err

                with (
                    patch("urllib.request.urlopen", side_effect=_404_then_err),
                    patch("netshop.weekly_report.upload_file_to_drive") as fallback_mock,
                ):
                    with self.assertRaises(NetshopApiError) as ctx_v1:
                        wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_v1")
                self.assertEqual(ctx_v1.exception.code, expected_code)
                self.assertEqual(ctx_v1.exception.status, 504)
                fallback_mock.assert_not_called()

            # 4) Local dev role: ConnectionRefusedError falls back to upload_file_to_drive(..., allow_bridge=False)
            #    and never issues a second POST to 5792 even when TERUISI_DWS_BRIDGE_URL is configured.
            for exc in (
                ConnectionRefusedError(61, "Connection refused"),
                urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
            ):
                with (
                    patch("urllib.request.urlopen", side_effect=exc),
                    patch(
                        "netshop.weekly_report.upload_file_to_drive",
                        return_value={"fileName": "weekly.xlsx", "receipt": {"nodeId": "fallback-ok"}},
                    ) as fallback_mock,
                ):
                    receipt = wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_fb")
                self.assertEqual(receipt["receipt"]["nodeId"], "fallback-ok")
                fallback_mock.assert_called_once()
                self.assertIs(fallback_mock.call_args.kwargs.get("allow_bridge"), False)

            # End-to-end check: ConnectionRefusedError goes straight to local dws CLI without re-entering 5792.
            with (
                patch(
                    "urllib.request.urlopen",
                    side_effect=urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
                ) as urlopen_mock,
                patch(
                    "workflow.weekly_report_image._run_dws_json",
                    return_value={"nodeId": "cli-ok"},
                ) as cli_mock,
            ):
                receipt_cli = wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_cli")
            self.assertEqual(receipt_cli["receipt"]["nodeId"], "cli-ok")
            self.assertEqual(urlopen_mock.call_count, 1)
            cli_mock.assert_called_once()

            # 5) Production netshop_writer role: ConnectionRefusedError fails closed with 503 dws_bridge_unavailable.
            with (
                override_settings(DJANGO_PROCESS_ROLE="netshop_writer"),
                patch(
                    "urllib.request.urlopen",
                    side_effect=urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
                ),
                patch("netshop.weekly_report.upload_file_to_drive") as fallback_mock,
            ):
                with self.assertRaises(NetshopApiError) as ctx_prod:
                    wr._default_drive_uploader(sample, file_name="weekly.xlsx", folder_id="fld_prod")
            self.assertEqual(ctx_prod.exception.code, "dws_bridge_unavailable")
            self.assertEqual(ctx_prod.exception.status, 503)
            fallback_mock.assert_not_called()
