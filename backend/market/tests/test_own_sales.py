from __future__ import annotations

import importlib
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase, TestCase

from market.models import MarketRankingEntry
from market.own_sales import OWN_IDENTITY_SOURCES, own_sales_revision, owned_codes
from market.own_sales_permissions import (NETSHOP_REVISION_COLUMNS, NETSHOP_ROW_COLUMNS, grant_own_sales_read,
                                          revoke_own_sales_read, validate_own_sales_read)
from market.overview_cache import cache, cached_market_overview
from market.query import overview
from netshop.models import NetshopDataRevision
from teruisi_backend import health

from .factories import netshop_row
from .test_query import PRINCIPAL

migration = importlib.import_module("market.migrations.0007_own_sales_reader_grants")


def sales(_principal, request):
    return {"rows": [{"productCode": code, "owned": False, "ownSalesCents": 0}
                     for code in request["productCodes"]]}, "11:7"


def entry(code, **values):
    values = {"natural_key": f"nk-{MarketRankingEntry.objects.count()}", "source_row_number": 1,
              "period_start": "2026-08-01", "period_end": "2026-08-31", "category": "净水", "scope": "全部",
              "sku_code": code, "ranking_dimension": "SKU", "rank": 1, "gmv_cents": 100, "quantity": 2,
              "last_import_batch_id": "fixture", **values}
    return MarketRankingEntry.objects.create(**values)


def items(view):
    result = overview(PRINCIPAL, {"operation": "overview", "view": view, "page": 1, "pageSize": 10,
                                  "filters": None, "includeFilterOptions": False}, sales_loader=sales)
    return {(item["rankingDimension"], item["skuCode"]): item for item in result["items"]}


def revision(number, digest="a" * 64):
    NetshopDataRevision.objects.update_or_create(domain="netshop",
                                                 defaults={"revision": number, "source_digest": digest})


class OwnedCodesTests(TestCase):
    def test_only_own_shop_product_sources_mark_a_code_as_owned(self):
        for source in OWN_IDENTITY_SOURCES:
            netshop_row(source=source, sku_id=f"sku-{source}", product_code=f"product-{source}",
                        spu_id=f"spu-{source}")
        for source in ("jd_rank_locate", "jd_hot_keywords", "jd_search_words"):
            netshop_row(source=source, sku_id=f"sku-{source}", product_code=f"product-{source}",
                        spu_id=f"spu-{source}")
        sources = (*OWN_IDENTITY_SOURCES, "jd_rank_locate", "jd_hot_keywords", "jd_search_words")
        sku_codes = [f"{kind}-{source}" for kind in ("sku", "product") for source in sources]
        spu_codes = [f"spu-{source}" for source in sources]
        self.assertEqual(owned_codes(sku_codes, []),
                         {f"{kind}-{source}" for kind in ("sku", "product") for source in OWN_IDENTITY_SOURCES})
        self.assertEqual(owned_codes([], spu_codes), {f"spu-{source}" for source in OWN_IDENTITY_SOURCES})
        # A SKU id is not an SPU id, and the other codes of a matched row are not added.
        self.assertEqual(owned_codes([spu_codes[0]], [sku_codes[0]]), set())
        self.assertEqual(owned_codes([sku_codes[0]], []), {sku_codes[0]})

    def test_more_than_one_chunk_and_empty_input(self):
        for code in ("code-0000", "code-0600", "code-1199"):
            netshop_row(sku_id=code, spu_id=code)
        netshop_row()
        codes = [f"code-{index:04d}" for index in range(1_200)]
        self.assertEqual(owned_codes(codes, []), {"code-0000", "code-0600", "code-1199"})
        self.assertEqual(owned_codes([], codes), {"code-0000", "code-0600", "code-1199"})
        with self.assertNumQueries(0):
            self.assertEqual(owned_codes([], []), set())
            self.assertEqual(owned_codes([""], [""]), set())


class OwnSalesReadThroughTests(TestCase):
    def test_new_netshop_rows_show_up_at_once_in_ranking_and_detail(self):
        entry("own")
        entry("own", ranking_dimension="SPU", rank=2)
        for view in ("ranking", "full"):
            self.assertFalse(items(view)[("SKU", "own")]["gmvIsReal"])
        netshop_row(sku_id="own", business_date="2026-08-01", transaction_amount_cents=700)
        for view in ("ranking", "full"):
            with self.subTest(view=view):
                found = items(view)
                self.assertEqual(found[("SKU", "own")]["gmvCents"], 700)
                self.assertTrue(found[("SKU", "own")]["isOwn"])
                self.assertEqual(found[("SPU", "own")]["gmvCents"], 100)
                self.assertFalse(found[("SPU", "own")]["isOwn"])

    def test_rows_outside_the_period_or_from_other_sources_are_excluded(self):
        entry("own")
        for business_date in ("2026-07-31", "2026-09-01"):
            netshop_row(sku_id="own", business_date=business_date, transaction_amount_cents=700)
        netshop_row(sku_id="own", business_date="2026-08-10", source="jd_promotion", dataset="ad",
                    transaction_amount_cents=900)
        for view in ("ranking", "full"):
            with self.subTest(view=view):
                self.assertEqual(items(view)[("SKU", "own")]["gmvCents"], 100)
                self.assertFalse(items(view)[("SKU", "own")]["gmvIsReal"])

    def test_netshop_reads_stay_inside_the_granted_columns(self):
        entry("own")
        entry("spu", ranking_dimension="SPU", rank=2)
        netshop_row(sku_id="own", business_date="2026-08-01", transaction_amount_cents=700)
        revision(3)
        allowed = {"netshop_rows": set(NETSHOP_ROW_COLUMNS),
                   "netshop_data_revisions": set(NETSHOP_REVISION_COLUMNS)}
        read = {table: set() for table in allowed}

        def authorize(action, table, column, _database, _source):
            # 20 is SQLITE_READ: every column any clause of a statement touches.
            if action == 20 and table in read and column:
                read[table].add(column)
            return 0

        if connection.vendor != "sqlite":
            self.skipTest("uses the SQLite authorizer")
        connection.ensure_connection()
        connection.connection.set_authorizer(authorize)
        try:
            items("ranking")
            items("full")
            own_sales_revision()
        finally:
            connection.connection.set_authorizer(lambda *_: 0)
        for table, columns in allowed.items():
            self.assertTrue(read[table], table)
            self.assertLessEqual(read[table], columns, table)


class OwnSalesCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.calls = 0

    def read(self):
        def loader():
            self.calls += 1
            return {"salesRevision": "1:1", "n": self.calls}

        with (
            patch("market.overview_cache._can_use_cache", return_value=True),
            patch("market.overview_cache._probe_sales_revision", return_value="1:1"),
        ):
            return cached_market_overview(PRINCIPAL, {"view": "ranking"}, loader)["n"]

    def test_netshop_revision_is_part_of_the_cache_key(self):
        revision(3)
        self.assertEqual(own_sales_revision(), "3:" + "a" * 12)
        self.assertEqual([self.read(), self.read()], [1, 1])
        revision(4, "b" * 64)
        self.assertEqual([self.read(), self.read()], [2, 2])

    def test_unavailable_netshop_revision_bypasses_the_cache(self):
        revision(3, "")
        self.assertIsNone(own_sales_revision())
        self.assertEqual([self.read(), self.read()], [1, 2])
        NetshopDataRevision.objects.filter(domain="netshop").delete()
        self.assertIsNone(own_sales_revision())
        self.assertEqual([self.read(), self.read()], [3, 4])


class OwnSalesPermissionTests(SimpleTestCase):
    def statements(self, cursor):
        return [call.args[0].as_string(None) for call in cursor.execute.call_args_list]

    def test_grant_and_revoke_name_only_the_needed_columns_for_the_reader(self):
        for function, verb, link in ((grant_own_sales_read, "GRANT", "TO"), (revoke_own_sales_read, "REVOKE", "FROM")):
            cursor = MagicMock()
            function(cursor)
            self.assertEqual(self.statements(cursor), [
                f'{verb} SELECT ("source","dataset","business_date","sku_id","spu_id","product_code",'
                f'"transaction_amount_cents") ON "netshop_rows" {link} "teruisi_market_reader"',
                f'{verb} SELECT ("domain","revision","source_digest") ON "netshop_data_revisions" '
                f'{link} "teruisi_market_reader"',
            ])

    def test_validation_checks_every_column(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = (True,)
        validate_own_sales_read(cursor)
        self.assertEqual(cursor.execute.call_count, len(NETSHOP_ROW_COLUMNS) + len(NETSHOP_REVISION_COLUMNS))
        cursor.fetchone.return_value = (False,)
        with self.assertRaises(ValueError):
            validate_own_sales_read(cursor)

    def test_migration_grants_the_same_columns_and_is_a_no_op_elsewhere(self):
        self.assertEqual(migration.GRANTS, (("netshop_rows", NETSHOP_ROW_COLUMNS),
                                            ("netshop_data_revisions", NETSHOP_REVISION_COLUMNS)))
        editor = MagicMock()
        editor.connection.vendor = "sqlite"
        migration.grant(None, editor)
        migration.revoke(None, editor)
        editor.connection.cursor.assert_not_called()
        editor.connection.vendor = "postgresql"
        cursor = editor.connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = None
        migration.grant(None, editor)
        self.assertEqual(cursor.execute.call_count, 1)
        cursor.reset_mock()
        cursor.fetchone.return_value = (1,)
        migration.grant(None, editor)
        self.assertEqual(cursor.execute.call_count, 3)

    def test_only_the_reader_health_check_requires_the_columns(self):
        postgres = MagicMock(vendor="postgresql")
        postgres.introspection.table_names.return_value = []
        cursor = MagicMock()
        cursor.fetchone.return_value = (True,)
        missing = patch("market.own_sales_permissions.validate_own_sales_read", side_effect=ValueError("missing"))
        with patch.object(health, "connection", postgres), missing:
            for writer, code in ((False, "market_reader_own_sales_columns_missing"),
                                 (True, "market_writer_schema_missing")):
                with self.subTest(writer=writer), self.assertRaises(health.ReadinessError) as raised:
                    health._validate_market_schema(cursor, writer=writer)
                self.assertEqual(raised.exception.code, code)
        with patch.object(health, "connection", postgres):
            with self.assertRaises(health.ReadinessError) as raised:
                health._validate_market_schema(cursor, writer=False)
            self.assertEqual(raised.exception.code, "market_reader_schema_missing")
