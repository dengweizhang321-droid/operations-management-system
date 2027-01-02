from __future__ import annotations

from datetime import date, datetime
import hashlib
import http.client
import io
from io import StringIO
import json
from pathlib import Path
import struct
import subprocess
import tempfile
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db.models import F
from django.test import SimpleTestCase, TestCase, override_settings

from bi.cockpit import goals
from finance import erp_targets as finance_erp_targets
from finance.models import FinanceDataRevision, FinanceErpTarget, FinanceTarget
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow
from sales.models import SalesImportBatch, SalesOrderLine
from teruisi_backend.test_runner import real_chrome_asked_for
from workflow import autoimport, daily_sales_report as dsr
from workflow.automation_models import AutomationLogicalRun, AutomationModuleResult
from workflow.weekly_report_image import render_html_to_png, render_weekly_report_png, upload_file_to_drive


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _bump_netshop_revision(seed: str) -> None:
    NetshopDataRevision.objects.get_or_create(
        domain="netshop",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{uuid4().hex}".encode("utf-8")).hexdigest(),
    )


def _bump_finance_revision(seed: str) -> None:
    FinanceDataRevision.objects.get_or_create(
        domain="finance",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    FinanceDataRevision.objects.filter(domain="finance").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{uuid4().hex}".encode("utf-8")).hexdigest(),
    )


def _create_sales_batch(batch_id: str = "sales-b1") -> None:
    SalesImportBatch.objects.create(
        id=batch_id,
        source="jackyun",
        file_name="sales.xlsx",
        file_size_bytes=1024,
        file_hash=f"hash-{batch_id}",
        sheet_name="明细",
        status="completed",
        row_count=1,
        inserted_count=1,
        duplicate_count=0,
        warning_count=0,
        created_at="2026-12-01 10:00:00",
        completed_at="2026-12-01 10:05:00",
    )


def _add_sale(
    *,
    key: str,
    bdate: date,
    platform: str,
    shop: str,
    category: str = "商用净水机",
    qty: int = 2,
    amount_cents: int = 200_000,
    cost_cents: int = 120_000,
    warehouse: str = "主仓",
    batch_id: str = "sales-b1",
) -> None:
    SalesOrderLine.objects.create(
        source_line_key=key,
        source_row_hash=f"rh-{key}",
        first_import_batch_id=batch_id,
        last_import_batch_id=batch_id,
        source_row_number=1,
        order_no=f"ORD-{key}",
        online_order_no=f"ON-{key}",
        channel=shop,
        platform=platform,
        shop_name=shop,
        logistics_company="顺丰",
        warehouse=warehouse,
        product_code=f"P-{key}",
        product_name=f"产品-{key}",
        specification="标准",
        barcode="",
        supplier="",
        category=category,
        quantity=qty,
        list_unit_price_cents=100_000,
        cost_amount_cents=cost_cents,
        allocated_unit_price_cents=100_000,
        allocated_amount_cents=amount_cents,
        fee_allocation_cents=0,
        gross_profit_cents=amount_cents - cost_cents,
        gross_margin_bps=4000,
        untaxed_gross_profit_cents=amount_cents - cost_cents,
        untaxed_gross_margin_bps=4000,
        order_time=f"{bdate.isoformat()} 09:00:00",
        sales_time=f"{bdate.isoformat()} 09:05:00",
        ship_time=f"{bdate.isoformat()} 12:00:00",
        line_ship_time=f"{bdate.isoformat()} 12:00:00",
        business_type="销售",
        created_at="2026-12-01 10:00:00",
        updated_at="2026-12-01 10:00:00",
        business_date=bdate,
        platform_key=platform,
        channel_key=shop,
        shop_key=shop,
        resolved_category=category,
        order_identity=f"ORD-{key}",
        is_business_row=warehouse != "刷刷仓",
        is_net_sales_row=category not in {"配件", "赠品配件"},
        is_net_quantity_row=category not in {"配件", "赠品配件"},
    )


def _create_netshop_batch(batch_id: str, source: str, dataset: str, platform: str, shop: str) -> None:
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


def _add_netshop_product_day(
    *,
    batch_id: str,
    source: str,
    dataset: str,
    platform: str,
    shop: str,
    bdate: date,
    visitors: int,
    buyers: int,
) -> None:
    NetshopRow.objects.create(
        source_row_key=f"{batch_id}:{shop}:{bdate.isoformat()}",
        source_row_hash=f"h-{batch_id}-{bdate.isoformat()}",
        first_import_batch_id=batch_id,
        last_import_batch_id=batch_id,
        source_row_number=1,
        source=source,
        dataset=dataset,
        platform=platform,
        shop_name=shop,
        business_date=bdate.isoformat(),
        sku_id="SKU-1" if platform == "京东" else "",
        spu_id="SPU-1",
        product_code="P-1",
        product_name="测试商品",
        visitors=visitors,
        transaction_customers=buyers,
        transaction_quantity=buyers,
        transaction_amount_cents=buyers * 100_000,
        created_at="2026-12-01 10:00:00",
        updated_at="2026-12-01 10:00:00",
    )
    _bump_netshop_revision(f"row:{batch_id}:{bdate.isoformat()}")


def fake_screenshot(command, **_options):
    """Chrome's stand-in: a PNG header of the size the command asks for."""
    size = next(arg for arg in command if arg.startswith("--window-size=")).split("=", 1)[1]
    scale = int(next(arg for arg in command if arg.startswith("--force-device-scale-factor=")).split("=", 1)[1])
    width, height = (int(value) * scale for value in size.split(","))
    target = next(arg for arg in command if arg.startswith("--screenshot=")).split("=", 1)[1]
    Path(target).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", width, height) + b"\x00" * 2048)
    return subprocess.CompletedProcess(command, 0, b"", b"")


@skipUnless(real_chrome_asked_for(), "set TERUISI_TEST_REAL_CHROME=1 to render with the real Chrome")
class RealChromeRenderTests(SimpleTestCase):
    def test_the_2x_png_is_twice_the_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta = render_html_to_png("<p>出图</p>", Path(tmp).resolve() / "a.png", width=400, height=300,
                                      scale_factor=2)
        self.assertEqual((meta["pixelWidth"], meta["pixelHeight"]), (800, 600))


class DailySalesReportTests(TestCase):
    def tearDown(self) -> None:
        _bump_netshop_revision(f"teardown:{self.id()}")
        _bump_finance_revision(f"teardown:{self.id()}")
        super().tearDown()

    def setUp(self) -> None:
        self.day1 = date(2026, 12, 1)
        self.day2 = date(2026, 12, 2)
        _create_sales_batch("sales-b1")
        _create_netshop_batch("ns-jd-prod", "jd_sku_daily", "sku_daily", "京东", "志高商用设备旗舰店")
        _create_netshop_batch("ns-jd-ov", "jd_shop_overview", "trade_overview", "京东", "志高商用设备旗舰店")
        _create_netshop_batch("ns-tm-prod", "tmall_product_daily", "spu_daily", "天猫", "天猫-志高亿玖专卖店")

        FinanceTarget.objects.create(
            id="ft-jd-1",
            period_type="month",
            period_key="2026-12",
            platform="京东",
            shop_name="志高商用设备旗舰店",
            category="",
            manager="张三",
            sales_target_cents=50_000_000,
            promotion_fee_ratio_bps=600,
            created_at="2026-12-01 00:00:00",
            updated_at="2026-12-01 00:00:00",
        )
        FinanceErpTarget.objects.create(
            id="fet-jd-1",
            period_type="month",
            period_key="2026-12",
            platform="京东",
            shop_name="志高商用设备旗舰店",
            sales_target_cents=60_000_000,
            created_at=datetime(2026, 12, 1, 0, 0, tzinfo=SHANGHAI),
            updated_at=datetime(2026, 12, 1, 0, 0, tzinfo=SHANGHAI),
            updated_by="admin@test",
        )
        _bump_finance_revision("setup:fet-jd-1")

    def test_targets_come_only_from_the_master_table(self) -> None:
        # setUp also holds a 60M legacy ERP row, which must no longer override the master 50M.
        loaded = dsr._load_targets_orm("2026-12", [("志高商用设备旗舰店", "京东")])
        self.assertEqual(loaded["志高商用设备旗舰店"]["target_cents"], 50_000_000)

    @staticmethod
    def goal(platform, shop, cents, *, rate=0, manager=""):
        return {"platform": platform, "shop_name": shop, "manager": manager,
                "sales_target_cents": cents, "promotion_fee_ratio_bps": rate}

    def apply(self, sales_pairs, rows):
        platforms: dict[str, set[str]] = {}
        shops = dsr._merge_shop_platforms(sales_pairs, rows, platforms)
        return shops, dsr._apply_month_targets(shops, rows, platforms)

    def test_cross_platform_same_name_merges_goals_in_any_order(self) -> None:
        rows = [self.goal("京东", "甲店", 10_000, rate=500, manager="张三"),
                self.goal("天猫", "甲店", 20_000, rate=800, manager="李四")]
        sales = [("甲店", "京东"), ("甲店", "天猫")]
        results = [self.apply(pairs, ordered) for pairs in (sales, sales[::-1]) for ordered in (rows, rows[::-1])]
        self.assertTrue(all(result == results[0] for result in results), results)
        shops, loaded = results[0]
        self.assertEqual(shops, [("甲店", "京东")])
        entry = loaded["甲店"]
        self.assertEqual((entry["target_cents"], entry["manager"]), (30_000, "张三、李四"))
        self.assertAlmostEqual(entry["promo_ratio_target"], 0.07)

    def test_zero_sales_goal_never_overrides_and_goal_only_shop_is_kept(self) -> None:
        rows = [self.goal("京东", "甲店", 0, rate=900, manager="王五"), self.goal("天猫", "甲店", 20_000, rate=400, manager="李四")]
        _shops, loaded = self.apply([("甲店", "京东")], rows)
        self.assertEqual(loaded["甲店"], {"target_cents": 20_000, "promo_ratio_target": 0.04, "promo_weight_cents": 20_000, "manager": "李四"})
        shops, only = self.apply([], rows[:1])
        self.assertEqual(shops, [("甲店", "京东")])
        self.assertEqual(only["甲店"], {"target_cents": None, "promo_ratio_target": 0.09, "promo_weight_cents": 0, "manager": "王五"})

    def test_alias_goals_are_each_counted_once_and_never_become_a_second_shop(self) -> None:
        rows = [self.goal("天猫", "甲店", 10_000), self.goal("天猫", "天猫-甲店", 20_000)]
        for sales in ([("天猫-甲店", "天猫")], []):
            shops, loaded = self.apply(sales, rows)
            self.assertEqual(shops, [("天猫-甲店", "天猫")])
            self.assertEqual(loaded["天猫-甲店"]["target_cents"], 30_000)
        _shops, alias_only = self.apply([("天猫-甲店", "天猫")], rows[:1])
        self.assertEqual(alias_only["天猫-甲店"]["target_cents"], 10_000)

    def test_tmall_goal_goes_to_the_tmall_alias_shop_not_the_same_named_jd_shop(self) -> None:
        rows = [self.goal("京东", "甲店", 7), self.goal("天猫", "甲店", 100)]
        sales = [("天猫-甲店", "天猫"), ("甲店", "京东")]
        for pairs, ordered in ((sales, rows), (sales[::-1], rows[::-1])):
            _shops, loaded = self.apply(pairs, ordered)
            self.assertEqual((loaded["甲店"]["target_cents"], loaded["天猫-甲店"]["target_cents"]), (7, 100))
        shops, loaded = self.apply([], rows + [self.goal("天猫", "天猫-甲店", 100)])
        self.assertEqual(sorted((shop, loaded[shop]["target_cents"]) for shop, _p in shops), [("天猫-甲店", 200), ("甲店", 7)])

    def test_zero_exact_goal_does_not_drop_the_positive_alias_goal(self) -> None:
        rows = [self.goal("天猫", "甲店", 0), self.goal("天猫", "天猫-甲店", 100)]
        _shops, loaded = self.apply([("甲店", "天猫")], rows)
        self.assertEqual(loaded["甲店"]["target_cents"], 100)

    def test_rate_weight_excludes_goals_without_a_rate(self) -> None:
        rows = [self.goal("天猫", "甲店", 100, rate=1_000), self.goal("京东", "甲店", 900)]
        _shops, loaded = self.apply([("甲店", "京东"), ("甲店", "天猫")], rows)
        self.assertEqual((loaded["甲店"]["promo_ratio_target"], loaded["甲店"]["promo_weight_cents"]), (0.1, 100))

    def test_half_identified_history_rows_are_ignored_by_report_and_bi(self) -> None:
        FinanceTarget.objects.all().delete()
        for identifier, platform, shop in (("half-shop", "", "甲店"), ("half-platform", "京东", "")):
            FinanceTarget.objects.create(id=identifier, period_type="month", period_key="2026-12", platform=platform,
                shop_name=shop, category="", sales_target_cents=10_000, created_at="x", updated_at="x")
        for sales in ([("甲店", "京东")], []):
            platforms: dict[str, set[str]] = {}
            shops = dsr._merge_shop_platforms(sales, list(FinanceTarget.objects.values("platform", "shop_name")), platforms)
            self.assertEqual(shops, sales)
            self.assertIsNone(dsr._load_targets_orm("2026-12", [("甲店", "京东")], platforms=platforms)["甲店"]["target_cents"])
            self.assertIsNone(self.apply(sales, [self.goal("", "甲店", 10_000)])[1].get("甲店", {}).get("target_cents"))
        self.assertEqual(finance_erp_targets.read_targets("2026", "2026-12")["items"], [])

    def test_report_and_bi_agree_on_a_cross_platform_same_name_shop(self) -> None:
        FinanceTarget.objects.all().delete()
        for identifier, platform, cents in (("jd", "京东", 10_000), ("tm", "天猫", 20_000)):
            FinanceTarget.objects.create(id=identifier, period_type="month", period_key="2026-12", platform=platform,
                shop_name="甲店", category="", sales_target_cents=cents, created_at="x", updated_at="x")
        _add_sale(key="jd-sale", bdate=self.day1, platform="京东", shop="甲店", amount_cents=5_000)
        _add_sale(key="tm-sale", bdate=self.day1, platform="天猫", shop="甲店", amount_cents=10_000)
        data = dsr.build(self.day1, now=datetime(2026, 12, 2, 13, 0, tzinfo=SHANGHAI))
        shop = next(row for row in data["shops"] if row["shop"] == "甲店")
        self.assertEqual((shop["target"], shop["progress"]), (300.0, 0.5))
        self.assertEqual((data["total"]["target"], data["total"]["progress"]), (300.0, 0.5))

        window = {"startDate": "2026-12-01", "endDate": "2026-12-01", "days": 1}
        keys = ["annual", "annualPrevious", "annualYearAgo", "month", "monthPrevious", "monthYearAgo"]
        def entry(cents):
            return {"netSalesCents": cents, "coverage": {"dateComplete": True}}
        sales = {"filters": {"platform": "", "shop": ""}, "periods": {"goalWindows": {key: window for key in keys}},
            "goalActuals": {**{key: entry(15_000) for key in keys}, "shops": [
                {"platform": platform, "shop": "甲店", "periods": {key: entry(cents) for key in keys}}
                for platform, cents in (("京东", 5_000), ("天猫", 10_000))]}}
        source = {"status": "ready", "data": finance_erp_targets.read_targets("2026", "2026-12")}
        month = goals(sales, source)["periods"][1]
        self.assertEqual((month["targetCents"], month["completion"]), (30_000, 0.5))

    def test_same_platform_alias_goals_give_report_and_bi_one_denominator(self) -> None:
        rows = [self.goal("天猫", "甲店", 10_000), self.goal("天猫", "天猫-甲店", 20_000)]
        for sales in ([("甲店", "天猫")], [("天猫-甲店", "天猫")], [("甲店", "天猫"), ("天猫-甲店", "天猫")], []):
            for ordered in (rows, rows[::-1]):
                _shops, loaded = self.apply(sales, ordered)
                self.assertEqual(sum(entry["target_cents"] or 0 for entry in loaded.values()), 30_000, (sales, ordered))

    def _add_two_platform_shop(self) -> None:
        FinanceTarget.objects.all().delete()
        for identifier, platform, cents in (("jd", "京东", 10_000), ("tm", "天猫", 20_000)):
            FinanceTarget.objects.create(id=identifier, period_type="month", period_key="2026-12", platform=platform,
                shop_name="甲店", category="", sales_target_cents=cents, created_at="x", updated_at="x")
        _add_sale(key="jd-sale", bdate=self.day1, platform="京东", shop="甲店", amount_cents=5_000)
        _add_sale(key="tm-sale", bdate=self.day1, platform="天猫", shop="甲店", amount_cents=10_000)

    def test_merged_shop_collects_promotion_from_both_platforms(self) -> None:
        self._add_two_platform_shop()
        for platform, spend in (("京东", 1_000), ("天猫", 2_000)):
            NetshopPromotionShopDaily.objects.create(platform=platform, shop_name="甲店", business_date=self.day1.isoformat(),
                source="promo", spend_cents=spend, net_transaction_amount_cents=0, source_batch_id=f"p-{spend}", rebuilt_at="x")
        _bump_netshop_revision("two-platform-promo")
        data = dsr.build(self.day1, now=datetime(2026, 12, 2, 13, 0, tzinfo=SHANGHAI))
        self.assertEqual([row["shop"] for row in data["shops"]], ["甲店"])
        for row in (data["shops"][0], data["total"]):
            self.assertEqual((row["target"], row["progress"], row["ad_mtd"], row["ad_day"]), (300.0, 0.5, 30.0, 30.0))
            self.assertAlmostEqual(row["ad_ratio"], 0.2)
            self.assertIsNone(row["visitor_conversion_rate"])
            self.assertIsNone(row["visitors"])
        self.assertTrue(data["total"]["flags"]["mixed_jd_tmall"])
        self.assertEqual(data["shops"][0]["flags"]["conversion_blank_reason"], "mixed_jd_tmall")

    def test_http_raw_promotion_fallback_is_decided_per_platform(self) -> None:
        consumer_payload = {
            "promotionDaily": [
                {
                    "platform": "京东",
                    "shopName": "甲店",
                    "daySpendCents": 1_000,
                    "mtdSpendCents": 1_000,
                    "mtdOrderCents": 0,
                }
            ],
            "promotionRaw": [
                {
                    "platform": "京东",
                    "shopName": "甲店",
                    "daySpendCents": 1_000,
                    "mtdSpendCents": 1_000,
                    "mtdOrderCents": 0,
                },
                {
                    "platform": "天猫",
                    "shopName": "甲店",
                    "daySpendCents": 2_000,
                    "mtdSpendCents": 2_000,
                    "mtdOrderCents": 0,
                },
            ],
            "visitorDaily": [],
            "truncated": False,
        }
        with (
            patch.object(dsr, "_fetch_netshop_report_consumer_http", return_value=consumer_payload),
            patch.object(
                dsr,
                "_query_dataset_records_all",
                side_effect=AssertionError("promotion HTTP must not scan dataset-records"),
            ),
        ):
            out = dsr._load_promotion_metrics_http([("甲店", "京东"), ("甲店", "天猫")], self.day1, self.day1)
        self.assertEqual((out["甲店"]["mtd_spend_cents"], out["甲店"]["day_spend_cents"]), (3_000, 3_000))

    def test_unreadable_or_malformed_target_rows_are_unavailable(self) -> None:
        good = self.goal("京东", "甲店", 1)
        for rows in (["x"], [{**good, "sales_target_cents": "1"}], [{**good, "sales_target_cents": True}],
                     [{**good, "promotion_fee_ratio_bps": 10_001}], [{k: v for k, v in good.items() if k != "platform"}]):
            body = json.dumps({"rows": rows, "hasMore": False}).encode("utf-8")
            with self.subTest(rows=rows), patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}), \
                    patch("urllib.request.urlopen", return_value=io.BytesIO(body)), \
                    self.assertLogs("workflow.daily_sales_report", level="WARNING"):
                self.assertIsNone(dsr._fetch_month_targets_http("2026-12"))
        for error in (http.client.IncompleteRead(b""), http.client.BadStatusLine("x")):
            with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}), \
                    patch("urllib.request.urlopen", side_effect=error), \
                    self.assertLogs("workflow.daily_sales_report", level="WARNING"):
                self.assertIsNone(dsr._fetch_month_targets_http("2026-12"))

    def test_one_goal_is_never_counted_on_two_report_shops(self) -> None:
        row = self.goal("天猫", "甲店", 100)
        both = dsr._apply_month_targets([("天猫-甲店", "天猫"), ("甲店", "天猫")], [row])
        self.assertEqual([both["天猫-甲店"]["target_cents"], both["甲店"]["target_cents"]], [None, 100])
        shops, loaded = self.apply([("天猫-甲店", "天猫")], [row])
        self.assertEqual((shops, loaded["天猫-甲店"]["target_cents"]), ([("天猫-甲店", "天猫")], 100))

    def test_completeness_and_wait_window_gate(self) -> None:
        # Initially all 4 sources are missing
        comp = dsr.completeness(self.day2)
        self.assertEqual(
            comp,
            {"jackyun": "missing", "trade_summary": "missing", "jzt": "missing", "alimama_report": "missing"},
        )

        # Before 12:30 deadline -> wait status, refuses to publish partial garbage
        early = datetime(2026, 12, 3, 10, 30, tzinfo=SHANGHAI)
        res_wait = dsr.run_daily_sales_report(self.day2, now=early)
        self.assertEqual(res_wait["status"], "waiting")
        self.assertFalse(res_wait["sent"])
        self.assertEqual(len(res_wait["missingSources"]), 4)

        # Populate jackyun, trade_summary, jzt, and alimama via AutomationModuleResult
        _add_sale(key="k1", bdate=self.day2, platform="京东", shop="志高商用设备旗舰店")
        _add_netshop_product_day(
            batch_id="ns-jd-prod",
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day2,
            visitors=100,
            buyers=5,
        )
        NetshopPromotionShopDaily.objects.create(
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date=self.day2.isoformat(),
            source="jd_promotion",
            spend_cents=50_000,
            net_transaction_amount_cents=250_000,
            source_batch_id="promo-jd-1",
            rebuilt_at="2026-12-03 10:00:00",
        )
        # Isolate autoimport rules to the single JD + Tmall stores under test
        single_rules = {
            "rules": [
                {
                    "ruleKey": "jd-products-equipment-daily",
                    "chain": "jd_products",
                    "accountKey": "jd-yiyong-director",
                    "sources": ["sku_daily", "spu_daily"],
                    "enabled": True,
                },
                {
                    "ruleKey": "jd-promo-equipment-daily",
                    "chain": "jd_promotion",
                    "accountKey": "jd-yiyong-director",
                    "sources": ["ad"],
                    "enabled": True,
                },
                {
                    "ruleKey": "tmall-yijiu-daily",
                    "chain": "tmall_daily",
                    "accountKey": "tmall-yijiu",
                    "sources": ["promotion_daily"],
                    "enabled": True,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            rules_file = Path(tmpdir) / "rules.json"
            rules_file.write_text(json.dumps(single_rules, ensure_ascii=False), encoding="utf-8")
            with patch.object(autoimport, "_rules_path", return_value=rules_file):
                # Missing alimama_report only -> after deadline publishes with missing warning
                late = datetime(2026, 12, 3, 12, 35, tzinfo=SHANGHAI)
                gate_late = dsr.evaluate_readiness(self.day2, now=late)
                self.assertEqual(gate_late["action"], "publish_with_missing_warning")
                self.assertEqual(gate_late["missingSources"], ["alimama_report"])

                # Mark alimama_report verified via automation run
                run = AutomationLogicalRun.objects.create(
                    chain_key="tmall_daily",
                    subject_key="tmall-yijiu",
                    plan_date=date(2026, 12, 3),
                    trigger_source="schedule",
                    overall_status="finished",
                )
                AutomationModuleResult.objects.create(
                    logical_run=run,
                    module_key="tmall_daily.promotion_daily",
                    subject_key="tmall-yijiu",
                    dataset="promotion_daily",
                    date_range=self.day2.isoformat(),
                    business_state="verified",
                )
                comp_ok = dsr.completeness(self.day2)
                self.assertEqual(
                    comp_ok,
                    {"jackyun": "ok", "trade_summary": "ok", "jzt": "ok", "alimama_report": "ok"},
                )
                gate_ok = dsr.evaluate_readiness(self.day2, now=early)
                self.assertEqual(gate_ok["action"], "publish")

                # Adding a second enabled Tmall store must NOT be pierced by the first store
                two_rules = json.loads(json.dumps(single_rules))
                two_rules["rules"].append(
                    {
                        "ruleKey": "tmall-lili-daily",
                        "chain": "tmall_daily",
                        "accountKey": "tmall-lili",
                        "sources": ["promotion_daily"],
                        "enabled": True,
                    }
                )
                rules_file.write_text(json.dumps(two_rules, ensure_ascii=False), encoding="utf-8")
                self.assertEqual(dsr.completeness(self.day2)["alimama_report"], "missing")

    def test_single_platform_complete_vs_missing_days_and_mixed_jd_tmall_conversion(self) -> None:
        # 1. Single JD store with BOTH Dec 1 & Dec 2 covered -> non-null conversion rate
        _add_sale(key="jd-1", bdate=self.day1, platform="京东", shop="志高商用设备旗舰店", qty=2, amount_cents=200_000)
        _add_sale(key="jd-2", bdate=self.day2, platform="京东", shop="志高商用设备旗舰店", qty=3, amount_cents=300_000)
        # Excluded brush warehouse row must not enter net sales
        _add_sale(
            key="jd-brush",
            bdate=self.day2,
            platform="京东",
            shop="志高商用设备旗舰店",
            warehouse="刷刷仓",
            qty=10,
            amount_cents=999_900,
        )
        _add_netshop_product_day(
            batch_id="ns-jd-ov",
            source="jd_shop_overview",
            dataset="trade_overview",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day1,
            visitors=100,
            buyers=4,
        )
        _add_netshop_product_day(
            batch_id="ns-jd-ov",
            source="jd_shop_overview",
            dataset="trade_overview",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day2,
            visitors=100,
            buyers=6,
        )
        # SKU visitors count the same person once per SKU, so they must not enter the shop figures.
        _add_netshop_product_day(
            batch_id="ns-jd-prod",
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day2,
            visitors=900,
            buyers=9,
        )
        NetshopPromotionShopDaily.objects.create(
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date=self.day2.isoformat(),
            source="jd_promotion",
            spend_cents=25_000,
            net_transaction_amount_cents=150_000,
            source_batch_id="promo-jd-2",
            rebuilt_at="2026-12-03 10:00:00",
        )

        report_single = dsr.build(self.day2)
        self.assertEqual(len(report_single["shops"]), 1)
        jd_shop = report_single["shops"][0]
        self.assertEqual(jd_shop["manager"], "张三")
        self.assertEqual(jd_shop["target"], 500_000.0)
        self.assertEqual(jd_shop["groups"][-1]["mtd_amount"], 5000.0)
        self.assertEqual(jd_shop["groups"][-1]["mtd_qty"], 5)
        self.assertEqual((jd_shop["visitors"], jd_shop["buyers"]), (200, 10))
        self.assertAlmostEqual(jd_shop["visitor_conversion_rate"], 0.05, places=6)
        self.assertAlmostEqual(report_single["total"]["visitor_conversion_rate"], 0.05, places=6)

        # SKU data alone does not make up for a missing overview day
        NetshopRow.objects.filter(dataset="trade_overview", business_date=self.day2.isoformat()).delete()
        _bump_netshop_revision("drop-overview-day")
        self.assertIsNone(dsr.build(self.day2)["shops"][0]["visitor_conversion_rate"])

        # 2. Add Tmall store with ONLY Dec 2 covered (missing Dec 1!) ->
        #    Tmall store conversion is None (missing days), AND total is None (mixed JD + Tmall)
        _add_sale(key="tm-2", bdate=self.day2, platform="天猫", shop="天猫-志高亿玖专卖店", qty=1, amount_cents=100_000)
        _add_netshop_product_day(
            batch_id="ns-tm-prod",
            source="tmall_product_daily",
            dataset="spu_daily",
            platform="天猫",
            shop="天猫-志高亿玖专卖店",
            bdate=self.day2,
            visitors=200,
            buyers=10,
        )
        report_mixed = dsr.build(self.day2)
        tm_shop = next(s for s in report_mixed["shops"] if s["shop"] == "天猫-志高亿玖专卖店")
        self.assertEqual(tm_shop["missing_days"], 1)
        self.assertIsNone(tm_shop["visitor_conversion_rate"])
        self.assertEqual(tm_shop["flags"]["conversion_blank_reason"], "missing_days")
        self.assertIsNone(report_mixed["total"]["visitor_conversion_rate"])
        self.assertIsNone(report_mixed["total"]["visitors"])
        self.assertEqual(report_mixed["total"]["flags"]["conversion_blank_reason"], "mixed_jd_tmall")

    @patch("workflow.weekly_report_image.chrome_executable", return_value=Path("/fake/chrome"))
    @patch("workflow.weekly_report_image.subprocess.run", side_effect=fake_screenshot)
    def test_18_column_html_and_2x_png_rendering_and_cli(self, *_) -> None:
        _add_sale(key="jd-1", bdate=self.day1, platform="京东", shop="志高商用设备旗舰店", qty=2, amount_cents=200_000)
        _add_sale(key="tm-1", bdate=self.day1, platform="天猫", shop="天猫-志高亿玖专卖店", qty=1, amount_cents=100_000)

        data = dsr.build(self.day1, now=datetime(2026, 12, 2, 13, 0, tzinfo=SHANGHAI))
        self.assertEqual(len(dsr.COLUMNS), 18)
        self.assertEqual(dsr.COLUMNS[5][0], "月累计净销额\n(不含配件)")
        self.assertEqual(dsr.COLUMNS[10][0], "当天净销额\n(不含配件)")
        doc, width, height = dsr.render_html(data)
        self.assertIn("自品牌项目组 销售额日报表 2026-12-01", doc)
        self.assertIn("月累计净销额<br>(不含配件)", doc)
        self.assertIn("当天净销额<br>(不含配件)", doc)
        self.assertIn("口径：吉客云 ERP 净销量/净销售额（不含配件及赠品配件，剔除刷刷仓）· 京准通/阿里妈妈推广", doc)
        self.assertIn("#FCE4A6", doc)  # JD platform color
        self.assertIn("#F4CCCC", doc)  # Tmall platform color
        self.assertIn("<svg", doc)
        self.assertIn("混合汇总置空", doc)
        self.assertIn("数据未完整提示", doc)

        # The 2x size asked of Chrome (the real rendering is in RealChromeRenderTests)
        png = dsr.render_png(data, scale_factor=2)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        px_w = int.from_bytes(png[16:20], "big")
        px_h = int.from_bytes(png[20:24], "big")
        self.assertEqual(px_w, width * 2)
        self.assertEqual(px_h, height * 2)

        # Verify management command --dry-run --output
        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "daily_sales.png"
            stdout = StringIO()
            call_command(
                "run_daily_sales_report",
                "--date",
                "2026-12-01",
                "--dry-run",
                "--output",
                str(out_png),
                stdout=stdout,
            )
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "dry_run_ok")
            self.assertEqual(payload["pixelWidth"], width * 2)
            self.assertEqual(payload["pixelHeight"], height * 2)
            self.assertTrue(out_png.is_file())
            self.assertTrue(out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

            # Verify weekly_report_image shared helpers remain intact
            weekly_png = Path(tmp) / "weekly.png"
            weekly_meta = render_weekly_report_png(
                {
                    "timelineStart": "2026-08-03",
                    "dataCutoffDate": "2026-12-01",
                    "weeks": [{"label": "第1周", "dateRange": "11.24-11.30", "dataComplete": True}],
                    "items": [{"brand": "志高", "name": "测试新品", "weeklyNetQuantities": [12]}],
                },
                weekly_png,
            )
            self.assertTrue(weekly_png.is_file())
            self.assertEqual(weekly_meta["scaleFactor"], 1)

            drive_res = upload_file_to_drive(
                weekly_png,
                folder_id="fld-1",
                dws_runner=lambda args, timeout: {"ok": True, "dentryUuid": "u-1", "args": args},
            )
            self.assertEqual(drive_res["fileName"], "weekly.png")
            self.assertEqual(drive_res["receipt"]["dentryUuid"], "u-1")
            self.assertIn("--folder", drive_res["receipt"]["args"])
            self.assertNotIn("--parent", drive_res["receipt"]["args"])

    def test_tmall_prefix_normalization_and_jd_shop_overview_source(self) -> None:
        # Jackyun sales row uses unprefixed "志高亿玖专卖店", while Netshop uses "天猫-志高亿玖专卖店"
        _add_sale(key="tm-prefix-1", bdate=self.day1, platform="天猫", shop="志高亿玖专卖店", qty=2, amount_cents=200_000)
        _add_netshop_product_day(
            batch_id="ns-tm-prod",
            source="tmall_product_daily",
            dataset="spu_daily",
            platform="天猫",
            shop="天猫-志高亿玖专卖店",
            bdate=self.day1,
            visitors=100,
            buyers=5,
        )
        NetshopPromotionShopDaily.objects.create(
            platform="天猫",
            shop_name="天猫-志高亿玖专卖店",
            business_date=self.day1.isoformat(),
            source="tmall_promotion",
            spend_cents=10_000,
            net_transaction_amount_cents=100_000,
            source_batch_id="promo-tm-prefix",
            rebuilt_at="2026-12-02 10:00:00",
        )
        # Also test jd_shop_overview / trade_overview completeness recognition
        _add_netshop_product_day(
            batch_id="ns-jd-ov",
            source="jd_shop_overview",
            dataset="trade_overview",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day1,
            visitors=80,
            buyers=4,
        )
        single_jd_rules = {
            "rules": [
                {
                    "ruleKey": "jd-products-equipment-daily",
                    "chain": "jd_products",
                    "accountKey": "jd-yiyong-director",
                    "sources": ["trade_overview", "sku_daily", "spu_daily"],
                    "enabled": True,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            rules_file = Path(tmpdir) / "rules.json"
            rules_file.write_text(json.dumps(single_jd_rules, ensure_ascii=False), encoding="utf-8")
            with patch.object(autoimport, "_rules_path", return_value=rules_file):
                comp = dsr.completeness(self.day1)
        self.assertEqual(comp["trade_summary"], "ok")

        report = dsr.build(self.day1)
        tm_shop = next(s for s in report["shops"] if s["shop"] == "志高亿玖专卖店")
        self.assertEqual(tm_shop["ad_day"], 100.0)
        self.assertEqual(tm_shop["visitors"], 100)
        self.assertAlmostEqual(tm_shop["visitor_conversion_rate"], 0.05, places=6)

    def test_split_workflow_role_uses_hmac_loopback_dataset_records_http(self) -> None:
        calls = []
        targets_down: list[bool] = []

        class FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=15):
            url = req.full_url
            method = req.get_method()
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((method, url, body))
            if url.endswith("/api/sales/consumers/query"):
                self.assertEqual(body.get("operation"), "daily_sales_report")
                return FakeResp({
                    "data": {
                        "hasReportDateSales": True,
                        "shops": [{"shopKey": "志高商用设备旗舰店", "platformKey": "京东"}],
                        "shopCategoryRows": [{
                            "shopKey": "志高商用设备旗舰店",
                            "category": "净水设备",
                            "mtdAmtCents": 200_000,
                            "mtdCostCents": 100_000,
                            "mtdQty": 2,
                            "dayAmtCents": 200_000,
                            "dayCostCents": 100_000,
                            "dayQty": 2,
                        }],
                        "dailyTrendRows": [{
                            "shopKey": "志高商用设备旗舰店",
                            "businessDate": "2026-12-01",
                            "amtCents": 200_000,
                        }],
                        "truncated": False,
                    }
                })
            if url.endswith("/api/netshop/consumers/query"):
                self.assertEqual(body.get("operation"), "daily_sales_report")
                return FakeResp({
                    "data": {
                        "promotionDaily": [{
                            "platform": "京东",
                            "shopName": "志高商用设备旗舰店",
                            "daySpendCents": 15_000,
                            "mtdSpendCents": 15_000,
                            "mtdOrderCents": 90_000,
                        }],
                        "promotionRaw": [],
                        "visitorDaily": [{
                            "kind": "jd_overview",
                            "platform": "京东",
                            "shopName": "志高商用设备旗舰店",
                            "businessDate": "2026-12-01",
                            "visitors": 100,
                            "buyers": 5,
                            "hasRealDay": True,
                        }],
                        "truncated": False,
                    }
                })
            ds = (body or {}).get("dataset")
            if ds == "rows_sales_import_batches":
                return FakeResp({"rows": [{"id": "sb-1", "status": "completed"}], "hasMore": False})
            if ds == "rows_sales_order_lines":
                cols = body["query"]["columns"]
                if cols == ["last_import_batch_id"]:
                    return FakeResp({"rows": [{"last_import_batch_id": "sb-1"}], "hasMore": False})
                if cols == ["shop_key", "platform_key"]:
                    return FakeResp({"rows": [{"shop_key": "志高商用设备旗舰店", "platform_key": "京东"}], "hasMore": False})
                return FakeResp({
                    "rows": [{
                        "shop_key": "志高商用设备旗舰店",
                        "resolved_category": "净水设备",
                        "business_date": "2026-12-01",
                        "is_net_sales_row": True,
                        "is_net_quantity_row": True,
                        "allocated_amount_cents": 200_000,
                        "cost_amount_cents": 100_000,
                        "quantity": 2,
                    }],
                    "hasMore": False,
                })
            if ds == "rows_finance_targets_scoped":
                if targets_down:
                    raise OSError("finance reader down")
                return FakeResp({"rows": [{"shop_name": "志高商用设备旗舰店", "platform": "京东", "manager": "李四", "sales_target_cents": 50_000_000, "promotion_fee_ratio_bps": 600}], "hasMore": False})
            if ds == "rows_netshop_import_batches":
                return FakeResp({"rows": [{"id": "nb-1", "status": "completed"}], "hasMore": False})
            if ds == "rows_netshop_promotion_shop_daily":
                return FakeResp({"rows": [{"id": 1, "platform": "京东", "shop_name": "志高商用设备旗舰店", "business_date": "2026-12-01", "spend_cents": 15_000, "net_transaction_amount_cents": 90_000}], "hasMore": False})
            if ds == "rows_netshop_rows":
                return FakeResp({"rows": [{"last_import_batch_id": "nb-1", "platform": "京东", "shop_name": "志高商用设备旗舰店", "source": "jd_shop_overview", "dataset": "trade_overview", "business_date": "2026-12-01", "visitors": 100, "transaction_customers": 5}], "hasMore": False})
            raise AssertionError(f"Unexpected HTTP call: {method} {url} {body}")

        with (
            override_settings(DJANGO_PROCESS_ROLE="workflow_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            data = dsr.build(self.day1, now=datetime(2026, 12, 2, 13, 0, tzinfo=SHANGHAI))

        self.assertEqual(len(data["shops"]), 1)
        shop = data["shops"][0]
        self.assertEqual(shop["manager"], "李四")
        self.assertEqual(shop["target"], 500_000.0)
        self.assertEqual(shop["groups"][-1]["mtd_amount"], 2000.0)
        self.assertEqual(shop["ad_day"], 150.0)
        self.assertAlmostEqual(shop["visitor_conversion_rate"], 0.05, places=6)
        urls_hit = {u for _m, u, _b in calls}
        self.assertTrue(any("127.0.0.1:8001/api/sales/consumers/query" in u for u in urls_hit))
        self.assertTrue(any("127.0.0.1:8021/api/netshop/consumers/query" in u for u in urls_hit))
        self.assertTrue(any("127.0.0.1:8021/api/ai/dataset-records" in u for u in urls_hit))
        self.assertTrue(any("127.0.0.1:8011/api/ai/dataset-records" in u for u in urls_hit))
        self.assertFalse(any("/api/finance/erp-targets" in u for u in urls_hit))
        self.assertEqual(sum(1 for _m, _u, b in calls if (b or {}).get("dataset") == "rows_finance_targets_scoped"), 1)
        self.assertEqual(
            sum(1 for _m, u, _b in calls if u.endswith("/api/netshop/consumers/query")),
            1,
            "build() must reuse a single netshop consumer call for both promotion and visitor metrics",
        )

        self.assertFalse(data["total"]["flags"]["target_unavailable"])

        # An unreadable master target is reported as unavailable, not as "no target set"
        targets_down.append(True)
        with (
            override_settings(DJANGO_PROCESS_ROLE="workflow_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            self.assertLogs("workflow.daily_sales_report", level="WARNING"),
        ):
            degraded = dsr.build(self.day1, now=datetime(2026, 12, 2, 13, 0, tzinfo=SHANGHAI))
        self.assertIsNone(degraded["shops"][0]["target"])
        self.assertTrue(degraded["total"]["flags"]["target_unavailable"])
        self.assertIn("店铺月度目标读取失败", dsr.render_html(degraded)[0])

        # Truncated sales consumer payload must fail closed
        with (
            override_settings(DJANGO_PROCESS_ROLE="workflow_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}),
            patch(
                "urllib.request.urlopen",
                side_effect=lambda req, timeout=15: FakeResp({"data": {"truncated": True}}),
            ),
        ):
            with self.assertRaises(RuntimeError):
                dsr._fetch_sales_report_consumer_http(self.day1, self.day1)

    def _add_jd_equipment_netshop_data(self) -> None:
        _add_netshop_product_day(
            batch_id="ns-jd-ov",
            source="jd_shop_overview",
            dataset="trade_overview",
            platform="京东",
            shop="志高商用设备旗舰店",
            bdate=self.day1,
            visitors=100,
            buyers=5,
        )
        NetshopPromotionShopDaily.objects.create(
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date=self.day1.isoformat(),
            source="jd_promotion",
            spend_cents=10_000,
            net_transaction_amount_cents=100_000,
            source_batch_id="promo-jd-alias",
            rebuilt_at="2026-12-02 10:00:00",
        )

    def _assert_no_netshop_data(self, shop: dict) -> None:
        self.assertEqual((shop["ad_day"], shop["ad_mtd"], shop["flags"]["ad_source"]), (0.0, 0.0, "none"))
        self.assertIsNone(shop["visitors"])
        self.assertEqual(shop["missing_days"], 1)

    def test_bracketed_jd_store_keeps_its_data_from_same_name_pdd_store(self) -> None:
        erp_jd = "志高商用设备旗舰店（亿用）"
        _add_sale(key="pdd", bdate=self.day1, platform="拼多多", shop="志高商用设备旗舰店")
        _add_sale(key="jd", bdate=self.day1, platform="京东", shop=erp_jd)
        self._add_jd_equipment_netshop_data()

        shops = {s["shop"]: s for s in dsr.build(self.day1)["shops"]}
        self.assertEqual((shops[erp_jd]["ad_day"], shops[erp_jd]["visitors"]), (100.0, 100))
        self._assert_no_netshop_data(shops["志高商用设备旗舰店"])

        # The canonical name stays reserved for the JD store in a month where it sold nothing.
        SalesOrderLine.objects.filter(source_line_key="jd").delete()
        shops = {s["shop"]: s for s in dsr.build(self.day1)["shops"]}
        self.assertNotIn(erp_jd, shops)
        self._assert_no_netshop_data(shops["志高商用设备旗舰店"])

    def test_merged_tmall_store_kept_under_another_platform_still_finds_its_promotion(self) -> None:
        # Discovery keeps one platform for a name sold on both 天猫 and 抖音.
        index = dsr._netshop_shop_index([("志高炊之王专卖店", "抖音"), ("志高亿玖专卖店", "天猫")])
        self.assertEqual(index[("天猫", "天猫-志高炊之王专卖店")], "志高炊之王专卖店")
        self.assertEqual(index[("天猫", "天猫-志高亿玖专卖店")], "志高亿玖专卖店")
        both = dsr._netshop_shop_index([("甲店", "抖音"), ("天猫-甲店", "天猫")])
        self.assertEqual(both[("天猫", "天猫-甲店")], "天猫-甲店")

    def test_split_role_matches_stores_by_platform_and_name(self) -> None:
        erp_jd = "志高商用设备旗舰店（亿用）"
        shop_platforms = [(erp_jd, "京东"), ("志高商用设备旗舰店", "拼多多")]
        promotion_daily: list[dict] = [
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "daySpendCents": 15_000,
                "mtdSpendCents": 15_000,
                "mtdOrderCents": 90_000,
            }
        ]
        consumer_payload = {
            "promotionDaily": promotion_daily,
            "promotionRaw": [
                {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "daySpendCents": 7_000,
                    "mtdSpendCents": 7_000,
                    "mtdOrderCents": 20_000,
                }
            ],
            "visitorDaily": [
                {
                    "kind": "jd_overview",
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-12-01",
                    "visitors": 100,
                    "buyers": 5,
                    "hasRealDay": True,
                }
            ],
            "truncated": False,
        }

        with (
            patch.object(dsr, "_fetch_netshop_report_consumer_http", side_effect=lambda _ms, _rd: consumer_payload),
            patch.object(
                dsr,
                "_query_dataset_records_all",
                side_effect=AssertionError("must not paginate dataset-records for promotion or visitors"),
            ),
        ):
            ads = dsr._load_promotion_metrics_http(shop_platforms, self.day1, self.day1)
            visitors = dsr._load_visitor_conversion_http(shop_platforms, self.day1, self.day1)
            promotion_daily.clear()
            raw_ads = dsr._load_promotion_metrics_http(shop_platforms, self.day1, self.day1)

        self.assertEqual((ads[erp_jd]["day_spend_cents"], raw_ads[erp_jd]["day_spend_cents"]), (15_000, 7_000))
        self.assertEqual(visitors[erp_jd]["visitors"], 100)
        for result in (ads, raw_ads):
            self.assertFalse(result["志高商用设备旗舰店"]["has_source"])
        self.assertIsNone(visitors["志高商用设备旗舰店"]["visitors"])

    def test_month_end_uncovered_fallback_never_scans_netshop_dataset_records(self) -> None:
        month_start = date(2026, 12, 1)
        month_end = date(2026, 12, 31)
        shop_platforms = [
            ("志高商用设备旗舰店", "京东"),
            ("天猫-志高亿玖专卖店", "天猫"),
            ("拼多多无推广店", "拼多多"),
        ]
        seen_urls: list[str] = []

        class FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=20):
            seen_urls.append(req.full_url)
            if "/api/ai/dataset-records" in req.full_url:
                raise AssertionError(f"Month-end fallback must never hit {req.full_url}")
            self.assertTrue(req.full_url.endswith("/api/netshop/consumers/query"))
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(
                body,
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-12-01",
                    "reportDate": "2026-12-31",
                },
            )
            return FakeResp({
                "data": {
                    "promotionDaily": [],
                    "promotionRaw": [
                        {
                            "platform": "京东",
                            "shopName": "志高商用设备旗舰店",
                            "daySpendCents": 12_000,
                            "mtdSpendCents": 350_000,
                            "mtdOrderCents": 2_100_000,
                        },
                        {
                            "platform": "天猫",
                            "shopName": "天猫-志高亿玖专卖店",
                            "daySpendCents": 8_000,
                            "mtdSpendCents": 240_000,
                            "mtdOrderCents": 1_200_000,
                        },
                    ],
                    "visitorDaily": [
                        {
                            "kind": "jd_overview",
                            "platform": "京东",
                            "shopName": "志高商用设备旗舰店",
                            "businessDate": f"2026-12-{day_num:02d}",
                            "visitors": 100,
                            "buyers": 5,
                            "hasRealDay": True,
                        }
                        for day_num in range(1, 32)
                    ],
                    "truncated": False,
                }
            })

        with (
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            patch.object(
                dsr,
                "_query_dataset_records_all",
                side_effect=AssertionError("Must never call _query_dataset_records_all for netshop"),
            ),
        ):
            consumer_data = dsr._fetch_netshop_report_consumer_http(month_start, month_end)
            ads = dsr._load_promotion_metrics_http(
                shop_platforms, month_start, month_end, consumer_data=consumer_data
            )
            visitors = dsr._load_visitor_conversion_http(
                shop_platforms, month_start, month_end, consumer_data=consumer_data
            )

        self.assertEqual(len(seen_urls), 1)
        self.assertEqual(ads["志高商用设备旗舰店"]["day_spend_cents"], 12_000)
        self.assertEqual(ads["志高商用设备旗舰店"]["mtd_spend_cents"], 350_000)
        self.assertEqual(ads["天猫-志高亿玖专卖店"]["mtd_spend_cents"], 240_000)
        self.assertFalse(ads["拼多多无推广店"]["has_source"])
        self.assertEqual(visitors["志高商用设备旗舰店"]["covered_days"], 31)
        self.assertEqual(visitors["志高商用设备旗舰店"]["visitors"], 3_100)
        self.assertAlmostEqual(visitors["志高商用设备旗舰店"]["conversion_rate"], 0.05, places=6)

    def test_netshop_report_consumer_fails_closed_on_truncated_or_malformed_payload(self) -> None:
        class FakeResp:
            def __init__(self, payload: object):
                self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        for bad_payload in (
            {"data": {"truncated": True}},
            {
                "data": {
                    "promotionDaily": [],
                    "promotionRaw": [],
                    "visitorDaily": [],
                    "truncated": True,
                }
            },
            {"data": {"promotionDaily": [], "truncated": False}},
            {"data": None},
            [],
        ):
            with (
                self.subTest(bad_payload=bad_payload),
                patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "y" * 40}),
                patch("urllib.request.urlopen", return_value=FakeResp(bad_payload)),
            ):
                with self.assertRaises(RuntimeError):
                    dsr._fetch_netshop_report_consumer_http(self.day1, self.day2)

    def test_orm_vs_http_consumer_numerical_parity(self) -> None:
        from netshop.consumers import execute_consumer_query
        from sales.auth import Principal

        # Mix:
        # - JD shop A: covered by NetshopPromotionShopDaily + also has raw rows (must NOT double count)
        #              + JD trade_overview on day1 & day2 + JD EXCL| sku_daily on day1 (included) & day3 (outside range)
        #              + JD normal sku_daily (ignored for visitors)
        # - Tmall shop B (unprefixed sales name vs "天猫-" netshop name):
        #              NO NetshopPromotionShopDaily -> falls back to promotionRaw (completed only; processing ignored)
        #              + Tmall spu_daily real row on day1 + EXCL| on day1 + ONLY excl-batch: on day2 (missing real day -> conv None)
        # - JD shop C (bracketed ERP name): raw promotion fallback + partial overview (only day1 -> missing day2)
        erp_jd_c = "志高商用设备旗舰店（亿用）"
        shop_platforms = [
            ("志高商用厨电旗舰店", "京东"),
            ("志高亿玖专卖店", "天猫"),
            (erp_jd_c, "京东"),
        ]

        _create_netshop_batch("b-jd-a-ov", "jd_shop_overview", "trade_overview", "京东", "志高商用厨电旗舰店")
        _create_netshop_batch("b-jd-a-sku", "jd_sku_daily", "sku_daily", "京东", "志高商用厨电旗舰店")
        _create_netshop_batch("excl-batch:jd-a", "jd_sku_daily", "sku_daily", "京东", "志高商用厨电旗舰店")
        _create_netshop_batch("b-jd-a-promo", "jd_promotion", "ad", "京东", "志高商用厨电旗舰店")
        _create_netshop_batch("b-tm-b-promo", "tmall_promotion", "promotion_daily", "天猫", "天猫-志高亿玖专卖店")
        _create_netshop_batch("b-jd-c-promo", "jd_promotion", "ad", "京东", "志高商用设备旗舰店")
        _create_netshop_batch("excl-batch:tm-b", "tmall_product_daily", "spu_daily", "天猫", "天猫-志高亿玖专卖店")
        NetshopImportBatch.objects.create(
            id="b-tm-b-pending",
            source="tmall_promotion",
            dataset="promotion_daily",
            platform="天猫",
            shop_name="天猫-志高亿玖专卖店",
            file_name="pending.xlsx",
            file_size_bytes=128,
            file_hash="fh-pending",
            raw_file_hash="rfh-pending",
            content_hash="ch-pending",
            scope_key="sk-pending",
            status="processing",
            row_count=1,
            created_at="2026-12-01 10:00:00",
        )

        # Promotion daily for JD shop A (day1 + day2)
        NetshopPromotionShopDaily.objects.create(
            platform="京东",
            shop_name="志高商用厨电旗舰店",
            business_date=self.day1.isoformat(),
            source="jd_promotion",
            spend_cents=10_000,
            net_transaction_amount_cents=60_000,
            source_batch_id="p-jda-1",
            rebuilt_at="2026-12-02 00:00:00",
        )
        NetshopPromotionShopDaily.objects.create(
            platform="京东",
            shop_name="志高商用厨电旗舰店",
            business_date=self.day2.isoformat(),
            source="jd_promotion",
            spend_cents=15_000,
            net_transaction_amount_cents=90_000,
            source_batch_id="p-jda-2",
            rebuilt_at="2026-12-03 00:00:00",
        )
        # Raw promotion for JD shop A (should be ignored because promotionDaily already covers JD shop A)
        NetshopRow.objects.create(
            source_row_key="raw-jda-promo",
            source_row_hash="h-raw-jda-promo",
            first_import_batch_id="b-jd-a-promo",
            last_import_batch_id="b-jd-a-promo",
            source_row_number=1,
            source="jd_promotion",
            dataset="ad",
            platform="京东",
            shop_name="志高商用厨电旗舰店",
            business_date=self.day2.isoformat(),
            spend_cents=999_999,
            net_transaction_amount_cents=999_999,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )
        # Raw promotion for Tmall shop B (completed + pending)
        for key, batch, bdate, spend, order in (
            ("raw-tmb-1", "b-tm-b-promo", self.day1.isoformat(), 8_000, 40_000),
            ("raw-tmb-2", "b-tm-b-promo", self.day2.isoformat(), 12_000, 70_000),
            ("raw-tmb-pending", "b-tm-b-pending", self.day2.isoformat(), 777_777, 777_777),
        ):
            NetshopRow.objects.create(
                source_row_key=key,
                source_row_hash=f"h-{key}",
                first_import_batch_id=batch,
                last_import_batch_id=batch,
                source_row_number=1,
                source="tmall_promotion",
                dataset="promotion_daily",
                platform="天猫",
                shop_name="天猫-志高亿玖专卖店",
                business_date=bdate,
                spend_cents=spend,
                net_transaction_amount_cents=order,
                created_at="2026-12-02 00:00:00",
                updated_at="2026-12-02 00:00:00",
            )
        # Raw promotion for JD shop C (canonical netshop name)
        NetshopRow.objects.create(
            source_row_key="raw-jdc-1",
            source_row_hash="h-raw-jdc-1",
            first_import_batch_id="b-jd-c-promo",
            last_import_batch_id="b-jd-c-promo",
            source_row_number=1,
            source="jd_promotion",
            dataset="ad",
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date=self.day1.isoformat(),
            spend_cents=5_000,
            net_transaction_amount_cents=25_000,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )

        # Visitors for JD shop A: day1 & day2 overview + day1 EXCL| sku_daily + day2 normal sku_daily
        _add_netshop_product_day(
            batch_id="b-jd-a-ov", source="jd_shop_overview", dataset="trade_overview",
            platform="京东", shop="志高商用厨电旗舰店", bdate=self.day1, visitors=200, buyers=10,
        )
        _add_netshop_product_day(
            batch_id="b-jd-a-ov", source="jd_shop_overview", dataset="trade_overview",
            platform="京东", shop="志高商用厨电旗舰店", bdate=self.day2, visitors=300, buyers=15,
        )
        _add_netshop_product_day(
            batch_id="b-jd-a-sku", source="jd_sku_daily", dataset="sku_daily",
            platform="京东", shop="志高商用厨电旗舰店", bdate=self.day2, visitors=999, buyers=99,
        )
        NetshopRow.objects.create(
            source_row_key="EXCL|jd-a-day1",
            source_row_hash="h-excl-jda-1",
            first_import_batch_id="excl-batch:jd-a",
            last_import_batch_id="excl-batch:jd-a",
            source_row_number=1,
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop_name="志高商用厨电旗舰店",
            business_date=self.day1.isoformat(),
            visitors=-20,
            transaction_customers=-1,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )
        # Visitors for JD shop C: day1 overview only + EXCL| on uncovered day2 (must NOT apply to uncovered day!)
        _add_netshop_product_day(
            batch_id="ns-jd-ov", source="jd_shop_overview", dataset="trade_overview",
            platform="京东", shop="志高商用设备旗舰店", bdate=self.day1, visitors=120, buyers=6,
        )
        NetshopRow.objects.create(
            source_row_key="EXCL|jd-c-day2-uncovered",
            source_row_hash="h-excl-jdc-2",
            first_import_batch_id="ns-jd-prod",
            last_import_batch_id="ns-jd-prod",
            source_row_number=1,
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date=self.day2.isoformat(),
            visitors=-30,
            transaction_customers=-2,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )
        # Visitors for Tmall shop B: day1 real + day1 EXCL| + day2 ONLY excl-batch:
        _add_netshop_product_day(
            batch_id="ns-tm-prod", source="tmall_product_daily", dataset="spu_daily",
            platform="天猫", shop="天猫-志高亿玖专卖店", bdate=self.day1, visitors=180, buyers=9,
        )
        NetshopRow.objects.create(
            source_row_key="EXCL|tm-b-day1",
            source_row_hash="h-excl-tmb-1",
            first_import_batch_id="excl-batch:tm-b",
            last_import_batch_id="excl-batch:tm-b",
            source_row_number=1,
            source="tmall_product_daily",
            dataset="spu_daily",
            platform="天猫",
            shop_name="天猫-志高亿玖专卖店",
            business_date=self.day1.isoformat(),
            visitors=-10,
            transaction_customers=-1,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )
        NetshopRow.objects.create(
            source_row_key="tm-b-day2-excl-only",
            source_row_hash="h-excl-tmb-2",
            first_import_batch_id="excl-batch:tm-b",
            last_import_batch_id="excl-batch:tm-b",
            source_row_number=1,
            source="tmall_product_daily",
            dataset="spu_daily",
            platform="天猫",
            shop_name="天猫-志高亿玖专卖店",
            business_date=self.day2.isoformat(),
            visitors=-5,
            transaction_customers=0,
            created_at="2026-12-02 00:00:00",
            updated_at="2026-12-02 00:00:00",
        )
        _bump_netshop_revision("parity-test")

        principal = Principal(email="admin@test", display_name="Admin", role="admin", scope=None)
        consumer_data = execute_consumer_query(
            principal,
            {
                "operation": "daily_sales_report",
                "startDate": self.day1.isoformat(),
                "reportDate": self.day2.isoformat(),
            },
        )
        self.assertFalse(consumer_data["truncated"])

        orm_promo = dsr._load_promotion_metrics_orm(shop_platforms, self.day1, self.day2)
        http_promo = dsr._load_promotion_metrics_http(
            shop_platforms, self.day1, self.day2, consumer_data=consumer_data
        )
        self.assertEqual(http_promo, orm_promo)
        self.assertEqual(
            http_promo["志高商用厨电旗舰店"],
            {"day_spend_cents": 15_000, "mtd_spend_cents": 25_000, "mtd_order_cents": 150_000, "has_source": True},
        )
        self.assertEqual(
            http_promo["志高亿玖专卖店"],
            {"day_spend_cents": 12_000, "mtd_spend_cents": 20_000, "mtd_order_cents": 110_000, "has_source": True},
        )
        self.assertEqual(
            http_promo[erp_jd_c],
            {"day_spend_cents": 0, "mtd_spend_cents": 5_000, "mtd_order_cents": 25_000, "has_source": True},
        )

        orm_vis = dsr._load_visitor_conversion_orm(shop_platforms, self.day1, self.day2)
        http_vis = dsr._load_visitor_conversion_http(
            shop_platforms, self.day1, self.day2, consumer_data=consumer_data
        )
        self.assertEqual(http_vis, orm_vis)
        self.assertEqual(http_vis["志高商用厨电旗舰店"]["visitors"], 480)
        self.assertEqual(http_vis["志高商用厨电旗舰店"]["buyers"], 24)
        self.assertAlmostEqual(http_vis["志高商用厨电旗舰店"]["conversion_rate"], 0.05, places=6)
        self.assertEqual(http_vis[erp_jd_c]["visitors"], 120)
        self.assertEqual(http_vis[erp_jd_c]["missing_days"], 1)
        self.assertIsNone(http_vis[erp_jd_c]["conversion_rate"])
        self.assertEqual(http_vis["志高亿玖专卖店"]["visitors"], 165)
        self.assertEqual(http_vis["志高亿玖专卖店"]["buyers"], 8)
        self.assertEqual(http_vis["志高亿玖专卖店"]["missing_days"], 1)
        self.assertIsNone(http_vis["志高亿玖专卖店"]["conversion_rate"])

    def test_unbracketed_jd_and_unprefixed_tmall_stores_still_match(self) -> None:
        kitchen, tmall = "志高商用厨电旗舰店", "志高亿玖专卖店"
        _add_sale(key="jd", bdate=self.day1, platform="京东", shop=kitchen)
        _add_sale(key="tm", bdate=self.day1, platform="天猫", shop=tmall)
        for platform, shop, spend in (("京东", kitchen, 10_000), ("天猫", f"天猫-{tmall}", 20_000)):
            NetshopPromotionShopDaily.objects.create(
                platform=platform,
                shop_name=shop,
                business_date=self.day1.isoformat(),
                source="promo",
                spend_cents=spend,
                net_transaction_amount_cents=spend,
                source_batch_id=f"promo-{spend}",
                rebuilt_at="2026-12-02 10:00:00",
            )

        shops = {s["shop"]: s for s in dsr.build(self.day1)["shops"]}
        self.assertEqual((shops[kitchen]["ad_day"], shops[tmall]["ad_day"]), (100.0, 200.0))

    def test_render_html_compacts_long_tail_categories_within_safe_png_height(self) -> None:
        # 25 shops x 30 categories = 750+ rows would exceed 16384px without folding
        shops = []
        for s_idx in range(25):
            groups = []
            for c_idx in range(30):
                groups.append(
                    {
                        "key": f"cat-{c_idx}",
                        "name": f"品类{c_idx}",
                        "mtd_qty": 10,
                        "mtd_amount": float(1000 - c_idx * 10),
                        "mtd_margin_rate": 0.35,
                        "day_qty": 1,
                        "day_amount": 100.0,
                        "day_unit_price": 100.0,
                    }
                )
            groups.append(
                {
                    "key": "total",
                    "name": "合计",
                    "mtd_qty": 300,
                    "mtd_amount": sum(g["mtd_amount"] for g in groups),
                    "mtd_margin_rate": 0.35,
                    "day_qty": 30,
                    "day_amount": 3000.0,
                    "day_unit_price": 100.0,
                }
            )
            shops.append(
                {
                    "shop": f"测试店铺{s_idx}",
                    "platform": "京东",
                    "manager": "张三",
                    "target": 100000.0,
                    "promo_ratio_target": 0.1,
                    "groups": groups,
                    "progress": 0.5,
                    "ad_day": 100.0,
                    "ad_mtd": 1000.0,
                    "ad_order_mtd": 5000.0,
                    "ad_ratio": 0.05,
                    "ad_roi": 5.0,
                    "visitors": 100,
                    "buyers": 10,
                    "visitor_conversion_rate": 0.1,
                    "missing_days": [],
                    "trend": [100.0, 200.0],
                    "flags": {"ad_source": "jzt"},
                }
            )
        total_block = {**shops[0], "shop": "汇总", "platform": "", "manager": ""}
        doc, width, height = dsr.render_html(
            {
                "date": "2026-12-23",
                "time_progress": 0.74,
                "shops": shops,
                "total": total_block,
                "readiness": {"missingLabels": []},
            }
        )
        self.assertGreater(width, 0)
        self.assertLessEqual(height, 7600)
        self.assertIn("其他品类（", doc)
        self.assertIn("汇总", doc)
