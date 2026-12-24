"""Coverage gating for multi-store CS Manager and 70-col JD promotion merge parity."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

from django.db.models import F
from django.http import QueryDict
from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from netshop import cs_manager
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow
from netshop.promotion_insights import read_promotion_insights, verify_jd_promotion_70col_parity
from netshop.tests.promotion_insights_fixtures import add_day
from sales.auth import Principal

_REVISION_SEQ = 0


def _bump_netshop_revision(seed: str) -> None:
    global _REVISION_SEQ
    _REVISION_SEQ += 1
    NetshopDataRevision.objects.get_or_create(
        domain="netshop",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{_REVISION_SEQ}".encode("utf-8")).hexdigest(),
    )


class CsManagerMultiStoreCoverageTests(TestCase):
    counter = 0

    def tearDown(self) -> None:
        _bump_netshop_revision(f"{self.id()}:teardown")

    def _add_total_row(self, shop: str, day: str, *, consult: int = 10) -> None:
        self.counter += 1
        batch_id = f"cs-cov-{self.counter}"
        NetshopImportBatch.objects.create(
            id=batch_id,
            source="jd_cs_reception",
            dataset="cs_reception_daily",
            platform="京东",
            shop_name=shop,
            file_name="synthetic.csv",
            file_size_bytes=1,
            file_hash=f"{self.counter:064x}",
            raw_file_hash="a" * 64,
            content_hash="b" * 64,
            scope_key="c" * 64,
            status="completed",
            row_count=1,
            created_at="2026-12-20T00:00:00Z",
            completed_at="2026-12-20T00:00:00Z",
        )
        NetshopRow.objects.create(
            source_row_key=f"cs-cov-k-{self.counter}",
            source_row_hash="d" * 64,
            first_import_batch_id=batch_id,
            last_import_batch_id=batch_id,
            source_row_number=2,
            source="jd_cs_reception",
            dataset="cs_reception_daily",
            platform="京东",
            shop_name=shop,
            business_date=day,
            product_code="店铺合计",
            product_name="店铺合计",
            warehouse_type="店铺合计",
            metrics_json={"consultCount": consult, "receptionCount": consult},
            raw_json={},
        )
        _bump_netshop_revision(batch_id)

    def test_all_configured_stores_required_for_covered_days_when_shop_empty(self) -> None:
        expected_stores = cs_manager._expected_cs_manager_stores()
        self.assertGreaterEqual(len(expected_stores), 3)

        # Seed all except the last expected store on 2026-12-19 -> coveredDays must stay 0.
        for shop in expected_stores[:-1]:
            self._add_total_row(shop, "2026-12-19", consult=15)

        # Seed ALL expected stores on 2026-12-20 -> coveredDays must become 1.
        for shop in expected_stores:
            self._add_total_row(shop, "2026-12-20", consult=20)

        spec = cs_manager.validate_cs_manager_query(
            QueryDict("startDate=2026-12-14&endDate=2026-12-20")
        )
        data = cs_manager.read_cs_manager(spec)
        self.assertEqual(data["coverage"]["coveredDays"], 1)
        self.assertEqual(data["coverage"]["latestDate"], "2026-12-20")
        daily = {row["date"]: row for row in data["daily"]}
        self.assertFalse(daily["2026-12-19"]["covered"])
        self.assertTrue(daily["2026-12-20"]["covered"])

        store_cov = data["storeCoverage"]
        self.assertEqual(store_cov, data["coverage"]["storeCoverage"])
        for shop in expected_stores[:-1]:
            self.assertEqual(store_cov[shop]["coveredDays"], 2)
            self.assertEqual(store_cov[shop]["missingDays"], 5)
            self.assertEqual(store_cov[shop]["latestDate"], "2026-12-20")
        missing_partial = expected_stores[-1]
        self.assertEqual(store_cov[missing_partial]["coveredDays"], 1)
        self.assertEqual(store_cov[missing_partial]["missingDays"], 6)
        self.assertEqual(store_cov[missing_partial]["latestDate"], "2026-12-20")

        # Single-store filter reports that store's own coveredDays (2).
        single_spec = cs_manager.validate_cs_manager_query(
            QueryDict(urlencode({"shop": expected_stores[0], "startDate": "2026-12-14", "endDate": "2026-12-20"}))
        )
        single_data = cs_manager.read_cs_manager(single_spec)
        self.assertEqual(single_data["coverage"]["coveredDays"], 2)
        self.assertEqual(list(single_data["storeCoverage"]), [expected_stores[0]])

    def test_all_store_wow_uses_complete_comparable_store_intersection_never_4_over_3(self) -> None:
        from datetime import date, timedelta

        expected_stores = cs_manager._expected_cs_manager_stores()
        self.assertGreaterEqual(len(expected_stores), 4)
        comparable_3 = expected_stores[:3]
        newly_recovered_store = expected_stores[3]

        # Previous period (2026-12-07..2026-12-13): only 3 stores have complete 7-day data;
        # the 4th store (e.g. 志高商用设备旗舰店) was missing in previous week.
        prev_start = date(2026, 12, 7)
        cur_start = date(2026, 12, 14)
        for offset in range(7):
            p_day = (prev_start + timedelta(days=offset)).isoformat()
            c_day = (cur_start + timedelta(days=offset)).isoformat()
            for shop in comparable_3:
                self._add_total_row(shop, p_day, consult=100)
                self._add_total_row(shop, c_day, consult=100)
            # Current period has ALL 4 stores (each 100/day -> 4-store sum = 2800 vs 3-store sum = 2100)
            self._add_total_row(newly_recovered_store, c_day, consult=100)

        spec = cs_manager.validate_cs_manager_query(
            QueryDict("startDate=2026-12-14&endDate=2026-12-20")
        )
        data = cs_manager.read_cs_manager(spec)
        # Current total reflects true 4-store sum (2800), while WoW delta uses ONLY the 3-store
        # full-coverage comparable intersection (2100 vs 2100 -> 0.0%, NEVER 2800/2100 = +33.33%!)
        self.assertEqual(data["kpis"]["consultCount"]["value"], 2800)
        self.assertEqual(data["kpis"]["consultCount"]["previous"], 2100)
        self.assertAlmostEqual(data["kpis"]["consultCount"]["changeRatio"], 0.0, places=6)
        self.assertEqual(data["comparability"]["comparableStores"], sorted(comparable_3))
        self.assertIn(newly_recovered_store, data["comparability"]["excludedStores"])
        self.assertFalse(data["comparability"]["comparable"])
        self.assertTrue(data["comparability"]["intersectionComparable"])
        self.assertTrue(bool(data["comparabilityNote"]))

    def test_all_store_wow_returns_none_when_no_store_has_full_coverage_in_both_periods(self) -> None:
        expected_stores = cs_manager._expected_cs_manager_stores()
        # Multi-store partial coverage with zero full-7-day store intersection
        self._add_total_row(expected_stores[0], "2026-12-10", consult=100)
        self._add_total_row(expected_stores[0], "2026-12-19", consult=120)
        self._add_total_row(expected_stores[1], "2026-12-20", consult=200)

        spec = cs_manager.validate_cs_manager_query(
            QueryDict("startDate=2026-12-14&endDate=2026-12-20")
        )
        data = cs_manager.read_cs_manager(spec)
        self.assertEqual(data["kpis"]["consultCount"]["value"], 320)
        self.assertIsNone(data["kpis"]["consultCount"]["previous"])
        self.assertIsNone(data["kpis"]["consultCount"]["changeRatio"])
        self.assertEqual(data["comparability"]["comparableStores"], [])
        self.assertTrue(bool(data["comparabilityNote"]))


class Promotion70ColMergeParityAndApplicabilityTests(TestCase):
    def setUp(self) -> None:
        self.counter = 0
        _bump_netshop_revision(f"{self.id()}:setup")
        self.principal = Principal("admin@example.test", "Admin", "admin", None)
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

    def tearDown(self) -> None:
        _bump_netshop_revision(f"{self.id()}:teardown")

    def test_70col_merge_five_parity_checks_and_multi_active_store_support(self) -> None:
        # Use second active JD store (志高切肉机旗舰店) to prove hardcoded SHOP_NAME removal works too.
        active_shop = "志高切肉机旗舰店"
        rows = [
            {
                "id": "SKU-SEARCH-1",
                "values": {
                    "spendCents": 300,
                    "netTransactionAmountCents": 1200,
                    "impressions": 100,
                    "clicks": 5,
                    "netOrders": 2,
                },
                "raw": {
                    "账户昵称": "志高迈德豪-超龙",
                    "计划ID": "PLAN-1",
                    "推广计划": "切肉机搜索计划",
                    "单元ID": "UNIT-1",
                    "单元名称": "核心词单元",
                    "关键词": "商用切肉机",
                    "搜索词": "电动商用切肉机",
                    "匹配方式": "精确",
                    "智能投放推广SKU ID": "AD-SKU-1",
                    "触发SKU ID": "TRIG-SKU-1",
                },
            },
            {
                "id": "SKU-NONSEARCH-2",
                "values": {
                    "spendCents": 200,
                    "netTransactionAmountCents": 400,
                    "impressions": 80,
                    "clicks": 2,
                    "netOrders": 1,
                },
                "raw": {
                    "账户昵称": "志高迈德豪-超龙",
                    "计划ID": "PLAN-2",
                    "推广计划": "全站智能推荐",
                    "单元ID": "UNIT-2",
                    "单元名称": "智能单元",
                    # No keyword or search term (non-search traffic row)
                    "智能投放推广SKU ID": "AD-SKU-2",
                    "触发SKU ID": "TRIG-SKU-2",
                },
            },
        ]
        add_day(self, shop=active_shop, day="2026-09-01", platform="京东", promotion=True, rows=rows)
        add_day(
            self,
            shop=active_shop,
            day="2026-09-01",
            platform="京东",
            promotion=False,
            rows=[
                {"id": "SKU-SEARCH-1", "values": {"transactionAmountCents": 2000}},
                {"id": "SKU-NONSEARCH-2", "values": {"transactionAmountCents": 1000}},
            ],
        )
        _bump_netshop_revision(f"{self.id()}:fixture")

        report = verify_jd_promotion_70col_parity(
            self.principal, shop_name=active_shop, start_date="2026-09-01", end_date="2026-09-01"
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["summarySpendCents"], 500)
        self.assertEqual(report["nonSearchRowCount"], 1)
        self.assertEqual(
            report["dimensionSpendCents"],
            {"product": 500, "plan": 500, "unit": 500, "keyword": 500, "search_term": 500},
        )
        self.assertEqual(
            report["checks"],
            {
                "totalSpendParity": True,
                "nonSearchRetention": True,
                "keywordSearchTermIndependence": True,
                "entityLinkageComplete": True,
                "dimensionSumParity": True,
            },
        )

    def test_not_applicable_stores_return_explicit_status_instead_of_zero_spend(self) -> None:
        registry = json.loads(
            (Path(__file__).resolve().parents[3] / "config" / "jd-store-accounts.json").read_text(encoding="utf-8")
        )
        statuses = {item["storeKey"]: item.get("promotionStatus") for item in registry["stores"]}
        self.assertEqual(statuses["jd-yiyong-director"], "active")
        self.assertEqual(statuses["jd-maidehao-operator1"], "active")
        self.assertEqual(statuses["jd-chudian-weizhang"], "not_applicable")
        self.assertEqual(statuses["jd-cuizhiwang-dengweizhang"], "not_applicable")

        for shop in ("志高商用厨电旗舰店", "志高商用洗碗机旗舰店"):
            params = QueryDict(
                urlencode(
                    {
                        "platform": "京东",
                        "outlet": f"京东\x1f{shop}",
                        "startDate": "2026-09-01",
                        "endDate": "2026-09-01",
                    }
                )
            )
            res = read_promotion_insights(self.principal, params)
            sec = res["sections"]
            self.assertIsNone(sec["summary"]["spend"]["value"])
            self.assertEqual(sec["summary"]["spend"]["status"], "unavailable")
            self.assertEqual(sec["summary"]["spend"]["reasonCode"], "not_applicable")
            self.assertEqual(sec["summary"]["spendRate"]["reasonCode"], "not_applicable")
            self.assertEqual(sec["shops"]["items"][0]["applicability"]["status"], "not_applicable")
            self.assertEqual(sec["shops"]["items"][0]["applicability"]["reasonCode"], "not_applicable")
            self.assertEqual(sec["diagnostic"]["status"], "unavailable")
            self.assertEqual(sec["diagnostic"]["reasonCode"], "not_applicable")
