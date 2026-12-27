"""Regression tests for 2026-12-27 netshop data completeness, Tmall gross attribution, JD non-ad aggregation, and pure-platform fast paths."""
from __future__ import annotations

import hashlib
from urllib.parse import urlencode
from uuid import uuid4

from django.db.models import F
from django.http import QueryDict
from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from netshop import b2b_summary, keyword_ranks, store_overview, store_panorama
from netshop.import_service import import_netshop_payload
from netshop.insights_common import read_context, validate_context
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow, NetshopWriteAuthority
from netshop.promotion_insights import read_promotion_insights
from sales.auth import Principal

from .factories import netshop_row, prepared_payload
from .promotion_insights_fixtures import add_day


class Netshop20261227FixesTests(TestCase):
    def setUp(self):
        self.counter = 0
        NetshopDataRevision.objects.update_or_create(
            domain="netshop", defaults={"revision": 1, "source_digest": "a" * 64}
        )
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid4(),
            cutover_id="netshop-20261227-test",
            migration_verify_run_id="netshop-20261227-test",
            activated_at=timezone.now(),
        )
        self.principal = Principal("netshop-fix@example.test", "Admin", "admin", None)
        AppUser.objects.create(
            email=self.principal.email,
            display_name="Admin",
            role_id="admin",
            status="active",
            scope=None,
            version=1,
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )

    def tearDown(self):
        NetshopDataRevision.objects.filter(domain="netshop").update(
            revision=F("revision") + 1,
            source_digest=hashlib.sha256(self.id().encode()).hexdigest(),
        )

    def test_tmall_gross_transaction_fallback_in_promotion_and_store_overview(self):
        shop = "天猫-志高亿用专卖店"
        day = "2026-12-25"
        promo_row = netshop_row(
            source="tmall_promotion",
            dataset="promotion_daily",
            platform="天猫",
            shop_name=shop,
            business_date=day,
            sku_id="",
            spu_id="880001",
            product_code="",
            product_name="商用电磁炉",
            row_number=2,
            metrics={
                "spendCents": 10_000,
                "netTransactionAmountCents": None,
                "grossTransactionAmountCents": 120_000,
                "impressions": 1000,
                "clicks": 50,
                "netOrders": None,
                "grossOrders": 8,
            },
            raw={"日期": day, "主体ID": "880001", "主体类型": "商品", "主体名称": "商用电磁炉", "花费": 100},
        )
        import_netshop_payload(prepared_payload(promo_row, raw_seed="tmall-gross-1"), "actor@example.test")
        add_day(
            self,
            shop=shop,
            day=day,
            platform="天猫",
            promotion=False,
            rows=[{"id": "880001", "values": {"transactionAmountCents": 500_000, "visitors": 200, "transactionCustomers": 10}}],
        )

        res = read_promotion_insights(
            self.principal,
            QueryDict(urlencode({"platform": "天猫", "outlet": f"天猫\x1f{shop}", "startDate": day, "endDate": day})),
        )
        sec = res["sections"]
        self.assertEqual(sec["attribution"]["amountDefinition"], "tmall_gross_amount")
        self.assertEqual(sec["attribution"]["orderDefinition"], "tmall_gross_transactions")
        self.assertEqual(sec["summary"]["attributedPayment"]["status"], "available")
        self.assertEqual(sec["summary"]["attributedPayment"]["value"], 120_000)
        self.assertEqual(sec["summary"]["orders"]["status"], "available")
        self.assertEqual(sec["summary"]["orders"]["value"], 8)
        self.assertEqual(sec["summary"]["roas"]["status"], "available")
        self.assertAlmostEqual(sec["summary"]["roas"]["value"], 12.0)

        ov_spec = store_overview.validate(
            QueryDict(urlencode({"platform": "天猫", "startDate": day, "endDate": day, "periodKind": "custom"}))
        )
        ov = store_overview.read(self.principal, ov_spec)
        self.assertEqual(ov["promotionAttribution"], "tmall_gross_amount")
        self.assertEqual(ov["summary"]["promotionPayment"]["status"], "available")
        self.assertEqual(ov["summary"]["promotionPayment"]["value"], 120_000)
        self.assertEqual(ov["summary"]["roas"]["status"], "available")
        self.assertAlmostEqual(ov["summary"]["roas"]["value"], 12.0)

    def test_jd_b2b_only_shop_excluded_from_insights_but_kept_in_b2b_and_non_ad_pop_aggregated(self):
        day = "2026-12-25"
        active_shop = "志高商用设备旗舰店"
        non_ad_shop = "志高商用厨电旗舰店"
        selfop_b2b_shop = "志高商用厨电京东自营旗舰店"

        add_day(
            self,
            shop=active_shop,
            day=day,
            platform="京东",
            promotion=True,
            rows=[{
                "id": "SKU-1",
                "values": {
                    "spendCents": 10_000,
                    "netTransactionAmountCents": 80_000,
                    "impressions": 500,
                    "clicks": 25,
                    "netOrders": 4,
                },
            }],
        )
        add_day(
            self,
            shop=active_shop,
            day=day,
            platform="京东",
            promotion=False,
            rows=[{"id": "SKU-1", "values": {"transactionAmountCents": 300_000}}],
        )
        add_day(
            self,
            shop=non_ad_shop,
            day=day,
            platform="京东",
            promotion=False,
            rows=[{"id": "SKU-2", "values": {"transactionAmountCents": 200_000}}],
        )

        # Insert jd_b2b row on self-op shop (no sku_daily / promotion rows)
        b_id = "b2b-batch-1"
        NetshopImportBatch.objects.create(
            id=b_id,
            source="jd_b2b",
            dataset="b2b_daily",
            platform="京东",
            shop_name=selfop_b2b_shop,
            file_name="b2b.xlsx",
            file_size_bytes=10,
            file_hash="1" * 64,
            raw_file_hash="2" * 64,
            content_hash="3" * 64,
            scope_key="4" * 64,
            status="completed",
            row_count=1,
            created_at="2026-12-25T00:00:00Z",
            completed_at="2026-12-25T00:00:00Z",
        )
        NetshopRow.objects.create(
            source_row_key="b2b-row-1",
            source_row_hash="5" * 64,
            first_import_batch_id=b_id,
            last_import_batch_id=b_id,
            source_row_number=2,
            source="jd_b2b",
            dataset="b2b_daily",
            platform="京东",
            shop_name=selfop_b2b_shop,
            business_date=day,
            sku_id="100999",
            product_name="自营商用蒸饭柜",
            warehouse_type="企业业务",
            metrics_json={"transactionAmountCents": 150_000, "transactionOrders": 3, "transactionQuantity": 3, "transactionCustomers": 2},
            raw_json={"省份": "广东", "三级类目": "蒸柜"},
        )
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1)

        ctx = read_context(
            self.principal,
            validate_context(QueryDict(urlencode({"platform": "京东", "dimension": "sku", "startDate": day, "endDate": day}))),
        )
        self.assertEqual(
            ctx["effectiveScope"]["shopKeys"],
            [f"京东\x1f{non_ad_shop}", f"京东\x1f{active_shop}"],
        )

        promo_all = read_promotion_insights(
            self.principal,
            QueryDict(urlencode({"platform": "京东", "startDate": day, "endDate": day})),
        )["sections"]
        self.assertEqual(promo_all["summary"]["spend"]["status"], "available")
        self.assertEqual(promo_all["summary"]["spend"]["value"], 10_000)
        self.assertEqual(promo_all["summary"]["roas"]["status"], "available")
        self.assertAlmostEqual(promo_all["summary"]["roas"]["value"], 8.0)
        # Full-platform spendRate uses 10_000 / (300_000 + 200_000) = 2.0%
        self.assertEqual(promo_all["summary"]["spendRate"]["status"], "available")
        self.assertAlmostEqual(promo_all["summary"]["spendRate"]["value"], 0.02)

        b2b = b2b_summary.read_b2b_summary(
            self.principal,
            b2b_summary.validate_b2b_summary_query(QueryDict(urlencode({"startDate": day, "endDate": day}))),
        )
        b2b_shop_names = [s["shopName"] for s in b2b["shops"]]
        self.assertIn(selfop_b2b_shop, b2b_shop_names)
        selfop_entry = next(s for s in b2b["shops"] if s["shopName"] == selfop_b2b_shop)
        self.assertEqual(selfop_entry["b2b"]["paymentCents"], 150_000)

    def test_pure_platform_panorama_skips_cross_domain_and_maps_traffic_codes(self):
        day = "2026-12-25"
        shop = "志高切肉机旗舰店"
        add_day(
            self,
            shop=shop,
            day=day,
            platform="京东",
            promotion=False,
            rows=[{"id": "SKU-A", "spu": "SPU-A", "values": {"transactionAmountCents": 100_000, "visitors": 100, "transactionCustomers": 5}}],
        )
        b_id = "traffic-batch-1"
        NetshopImportBatch.objects.create(
            id=b_id,
            source="jd_traffic_source",
            dataset="traffic_source_daily",
            platform="京东",
            shop_name=shop,
            file_name="traffic.json",
            file_size_bytes=10,
            file_hash="6" * 64,
            raw_file_hash="7" * 64,
            content_hash="8" * 64,
            scope_key="9" * 64,
            status="completed",
            row_count=2,
            created_at="2026-12-25T00:00:00Z",
            completed_at="2026-12-25T00:00:00Z",
        )
        NetshopRow.objects.create(
            source_row_key="tr-1",
            source_row_hash="a" * 64,
            first_import_batch_id=b_id,
            last_import_batch_id=b_id,
            source_row_number=2,
            source="jd_traffic_source",
            dataset="traffic_source_daily",
            platform="京东",
            shop_name=shop,
            business_date=day,
            product_code="2008",
            product_name="2008",
            metrics_json={"visitors": 80, "transactionAmountCents": 60_000},
        )
        wb_id = "words-batch-1"
        NetshopImportBatch.objects.create(
            id=wb_id,
            source="jd_search_words",
            dataset="search_words_daily",
            platform="京东",
            shop_name=shop,
            file_name="words.json",
            file_size_bytes=10,
            file_hash="b" * 64,
            raw_file_hash="c" * 64,
            content_hash="d" * 64,
            scope_key="e" * 64,
            status="completed",
            row_count=2,
            created_at="2026-12-25T00:00:00Z",
            completed_at="2026-12-25T00:00:00Z",
        )
        NetshopRow.objects.create(
            source_row_key="wd-sentinel",
            source_row_hash="f" * 64,
            first_import_batch_id=wb_id,
            last_import_batch_id=wb_id,
            source_row_number=2,
            source="jd_search_words",
            dataset="search_words_daily",
            platform="京东",
            shop_name=shop,
            business_date=day,
            product_name="-100",
            product_code="-100",
            warehouse_type="店外搜索",
            metrics_json={"searchVisitors": 5},
        )
        NetshopRow.objects.create(
            source_row_key="wd-real",
            source_row_hash="0" * 64,
            first_import_batch_id=wb_id,
            last_import_batch_id=wb_id,
            source_row_number=3,
            source="jd_search_words",
            dataset="search_words_daily",
            platform="京东",
            shop_name=shop,
            business_date=day,
            product_name="商用切肉机",
            product_code="商用切肉机",
            warehouse_type="店外搜索",
            metrics_json={"searchVisitors": 50},
        )
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1)

        res = store_panorama.read_store_panorama(
            self.principal,
            QueryDict(
                urlencode({
                    "platform": "京东",
                    "outlet": f"京东\x1f{shop}",
                    "dimension": "sku",
                    "startDate": day,
                    "endDate": day,
                    "purePlatform": "1",
                })
            ),
        )
        self.assertEqual(res["sources"]["sales"]["state"], "unavailable")
        self.assertEqual(res["sources"]["sales"]["reasonCode"], "not_applicable")
        self.assertEqual(res["sources"]["finance"]["state"], "unavailable")
        self.assertEqual(res["sources"]["workflow"]["state"], "unavailable")
        channels = [item["channel"] for item in res["shopInsights"]["trafficSources"]["items"]]
        self.assertEqual(channels, ["京东主站自然搜索"])
        keywords = [item["keyword"] for item in res["shopInsights"]["searchWords"]["items"]]
        self.assertEqual(keywords, ["商用切肉机"])

        kw_dir = keyword_ranks.read_shop_keyword_ranks_directory("", day)
        self.assertEqual(kw_dir["shops"], [f"京东\x1f{shop}"])
