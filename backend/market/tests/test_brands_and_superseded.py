"""Brands of boards without a brand column, and products listed in a replaced category too."""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase

from market.admin import brand_seed_workspace, execute_master_command
from market.brands import load_brand_seeds, match_title
from market.import_service import import_market_payload
from market.models import (
    MarketBrandSeed, MarketDataRevision, MarketMasterAuditLog, MarketMasterIdentity,
    MarketRankingEntry, MarketSkuGmvTotal,
)

from . import test_overview_single_source as single_source
from .factories import market_row, prepared_payload
from .test_query import PRINCIPAL

OLD, NEW = "商用净饮水设备", "商用净水设备"


class Fixture(TestCase):
    entry = single_source.OverviewSingleSourceTests.entry
    report = single_source.OverviewSingleSourceTests.report
    gmv = single_source.OverviewSingleSourceTests.gmv
    sku_total = single_source.OverviewSingleSourceTests.sku_total


class BrandTests(Fixture):
    def seed(self, text, brand="", **values):
        return MarketBrandSeed.objects.create(id=text, canonical_brand=brand or text, seed_text=text,
                                              normalized_seed=text.lower(), **values)

    def match(self, category=""):
        return execute_master_command({"action": "match_brand_seeds", "category": category, "afterId": 0}, PRINCIPAL)

    def brand(self, code):
        return set(MarketRankingEntry.objects.filter(sku_code=code).values_list("brand", flat=True))

    def test_title_rules(self):
        for text in ("德玛仕", "CK", "CK川可", "D", "其他"):
            self.seed(text)
        self.seed("美的", status="disabled")
        self.seed("Midea", "美的集团")
        self.entry("2026-08-01", "2026-08-01", 1, code="known", brand="美的")
        seeds = load_brand_seeds()
        self.assertEqual({brand for _n, _c, brand in seeds}, {"德玛仕", "CK", "CK川可", "美的集团"})
        for title, policy, brand in (
            ("【德玛仕】商用洗碗机", "title_prefix", "德玛仕"), ("商用洗碗机 德玛仕", "title_prefix", ""),
            ("商用洗碗机 德玛仕", "title_anywhere", "德玛仕"), ("BLACK切菜机", "title_anywhere", ""),
            ("CK 川可切菜机", "title_prefix", "CK川可"), ("D 型 其他 切菜机", "title_anywhere", ""),
            ("帅德玛仕切菜机", "title_anywhere", ""), ("SERVICE德玛仕切菜机", "title_anywhere", "德玛仕"),
            ("midea 德玛仕", "title_anywhere", "美的集团"),
        ):
            self.assertEqual(match_title(title, seeds, policy), brand, title)

    def test_backlog_is_filled_from_history_then_title_and_never_overwritten(self):
        self.seed("德玛仕")
        self.entry("2026-08-31", "2026-08-31", 1, code="a", brand="人工品牌", product_name="德玛仕切菜机")
        self.entry("2026-09-01", "2026-09-01", 1, code="a", product_name="德玛仕切菜机")
        self.entry("2026-09-01", "2026-09-01", 1, code="b", product_name="商用 德玛仕切菜机")
        self.entry("2026-09-02", "2026-09-02", 1, code="b", product_name="商用 德玛仕切菜机")
        self.entry("2026-09-02", "2026-09-02", 1, code="c", scope="self", product_name="商用 德玛仕切菜机")
        self.entry("2026-09-02", "2026-09-02", 1, code="d", category="洗碗机", product_name="德玛仕洗碗机")
        result = self.match("净水")
        self.assertEqual((result["scanned"], result["matchedSkuCount"], result["changedRows"], result["remainingSkuCount"],
                          result["inherited"], result["anywhereMatched"], result["nextAfterId"]), (3, 2, 3, 1, 1, 1, None))
        self.assertEqual([self.brand(code) for code in "abcd"], [{"人工品牌"}, {"德玛仕"}, {""}, {""}])
        self.assertEqual(self.match()["changedRows"], 1)
        self.assertEqual(MarketMasterAuditLog.objects.filter(action="match_market_brand_seeds").count(), 2)
        self.assertEqual(self.match()["changedRows"], 0)

    def test_backlog_is_read_in_pages(self):
        self.seed("德玛仕")
        for code in "abc":
            self.entry("2026-09-01", "2026-09-01", 1, code=code, product_name="德玛仕切菜机")
        with patch("market.brands.MATCH_LIMIT", 2):
            first = self.match()
            second = execute_master_command(
                {"action": "match_brand_seeds", "category": "", "afterId": first["nextAfterId"]}, PRINCIPAL)
        self.assertEqual((first["changedRows"], second["changedRows"], second["nextAfterId"]), (2, 1, None))


    @patch("market.analysis_options_projection.synchronize_import")
    @patch("market.import_service.assert_write_authority")
    def test_import_without_a_brand_column_fills_brands_and_keeps_the_source_blank(self, *_patched):
        MarketDataRevision.objects.get_or_create(domain="market", defaults={"revision": 1, "source_digest": "a" * 64})
        self.seed("德玛仕")

        def load(day, seed, **values):
            rows = [market_row(periodStart=day, periodEnd=day, brand="", skuCode=code, rank=rank, sourceRowNumber=rank + 1,
                               productName=title, **values)
                    for rank, (code, title) in enumerate((("a", "德玛仕切菜机"), ("b", "没有牌子的切菜机")), 1)]
            return import_market_payload(prepared_payload(*rows, raw_seed=seed), PRINCIPAL.email)["status"]

        self.assertEqual(load("2026-12-18", "f"), "imported")
        self.assertEqual((self.brand("a"), self.brand("b")), ({"德玛仕"}, {""}))
        self.assertEqual(set(MarketRankingEntry.objects.values_list("source_brand", flat=True)), {""})
        self.assertEqual(load("2026-12-18", "f"), "duplicate")
        MarketRankingEntry.objects.filter(sku_code="b").update(brand="人工品牌")
        self.assertEqual(load("2026-12-18", "g", quantity=51), "imported")
        self.assertEqual(load("2026-12-19", "h"), "imported")
        self.assertEqual(self.brand("b"), {"人工品牌"})

    def test_unknown_list_names_the_rule_that_applies(self):
        self.entry("2026-09-02", "2026-09-02", 1, code="a")
        self.entry("2026-09-02", "2026-09-02", 1, code="b", scope="self", operation_mode="自营")
        for row in MarketRankingEntry.objects.all():
            MarketMasterIdentity.objects.create(category=row.category, scope=row.scope, ranking_dimension="SKU",
                                                sku_code=row.sku_code, latest_entry_id=row.id)
        items = brand_seed_workspace({})["unknown"]["items"]
        self.assertEqual({row["skuCode"]: row["matchPolicy"] for row in items}, {"a": "title_anywhere", "b": "title_prefix"})


class SupersededCategoryTests(Fixture):
    def setUp(self):
        self.entry("2026-03-01", "2026-03-31", 1000, code="both", category=OLD)
        self.entry("2026-03-01", "2026-03-31", 400, code="old-only", category=OLD)
        self.entry("2026-03-02", "2026-03-02", 300, code="both", category=NEW)
        self.entry("2026-03-03", "2026-03-03", 300, code="both", category=NEW)
        self.entry("2026-04-01", "2026-04-30", 50, code="both", category=OLD)

    def test_a_product_counts_once_per_month_and_the_old_category_alone_is_unchanged(self):
        months = ("2026-03-01", "2026-04-30")
        self.assertEqual(self.gmv(*months), 600 + 400 + 50)
        self.assertEqual(self.gmv(*months, categories=[OLD]), 1450)
        self.assertEqual(self.gmv(*months, categories=[NEW]), 600)
        self.assertEqual(self.gmv(*months, categories=[OLD, NEW]), 1050)

    def test_other_scopes_and_unrelated_categories_are_not_compared(self):
        self.entry("2026-03-02", "2026-03-02", 9, code="old-only", category=NEW, scope="self")
        self.entry("2026-03-02", "2026-03-02", 9, code="old-only", category="洗碗机")
        self.assertEqual(self.gmv("2026-03-01", "2026-03-31"), 1018)

    def test_stored_sku_totals_follow_and_can_be_recalculated(self):
        self.assertEqual((self.sku_total("both"), self.sku_total("old-only")), (650, 400))
        MarketSkuGmvTotal.objects.filter(sku_code="both").update(gmv_total_cents=1650)
        command = {"action": "refresh_superseded_sku_totals"}
        preview = execute_master_command(command, PRINCIPAL)
        self.assertEqual((preview["dryRun"], preview["changed"], preview["beforeCents"], preview["afterCents"]), (True, 1, 2050, 1050))
        self.assertEqual(MarketSkuGmvTotal.objects.get(sku_code="both").gmv_total_cents, 1650)
        execute_master_command({**command, "dryRun": False}, PRINCIPAL)
        self.assertEqual(MarketSkuGmvTotal.objects.get(sku_code="both").gmv_total_cents, 650)
